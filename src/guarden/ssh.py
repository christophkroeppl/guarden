"""Container-only SSH exposure: a forced command into one container.

spec: a service's manifest may declare `ssh:` entries, each naming a container,
an SSH user, a credential, and a scope. `weedr ssh enable` writes the root-owned
sshd config that exposes exactly that container over SSH: `tui` opens the
container's TUI with no client argv, `exec` runs one client command with the
container's own `sh`, as the entry's `container_user` or else as the image's
configured user. The helper that runs is root-owned with the service, the
container and that user hardcoded into it. The container is the boundary: podman
exec inherits its secrets and its volumes, and the host does not re-parse the
client command.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
import tempfile
from builtins import list as _list
from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from guarden import conf, errors, names, paths, registry, servicetree, tool, users
from guarden import hosttool as h
from guarden import manifest as manifest_mod

SCOPES = {"tui", "exec"}


def _validate_scope(scope: str) -> str:
    if scope not in SCOPES:
        raise errors.GuardenError(
            f"scope must be \"tui\" or \"exec\", not {scope!r}", errors.REJECTED_INPUT
        )
    return scope


def _normalise_scope(scope=None, **kwargs):
    if scope is None:
        scope = kwargs.get("scope")
    if scope is None:
        return "tui"
    return _validate_scope(scope)


def _grant_id(service: str, user: str, container: str, scope: str) -> str:
    """An unambiguous id for a grant; hyphens in names cannot collide."""
    names.validate(service, "ssh service")
    names.validate(user, "ssh user")
    names.validate(container, "ssh container")
    _validate_scope(scope)
    raw = f"{service}\0{user}\0{container}\0{scope}".encode()
    return hashlib.sha256(raw).hexdigest()[:12]


def _legacy_tui_grant_id(service: str, user: str, container: str) -> str:
    names.validate(service, "ssh service")
    names.validate(user, "ssh user")
    names.validate(container, "ssh container")
    raw = f"{service}\0{user}\0{container}".encode()
    return hashlib.sha256(raw).hexdigest()[:12]


def _helper_path(service: str, user: str, container: str, scope: str) -> Path:
    names.validate(service, "ssh service")
    names.validate(user, "ssh user")
    names.validate(container, "ssh container")
    grant = _grant_id(service, user, container, scope)
    return paths.PREFIX / "usr" / "local" / "sbin" / f"guarden-ssh-{grant}-dispatch"


def _legacy_tui_helper_path(service: str, user: str, container: str) -> Path:
    names.validate(service, "ssh service")
    names.validate(user, "ssh user")
    names.validate(container, "ssh container")
    grant = _legacy_tui_grant_id(service, user, container)
    return paths.PREFIX / "usr" / "local" / "sbin" / f"guarden-ssh-{grant}-dispatch"


def _ssh_shell_path(user: str) -> Path:
    names.validate(user, "ssh user")
    return paths.PREFIX / "usr" / "local" / "sbin" / f"guarden-ssh-shell-{user}"


def _ssh_allow_path(user: str) -> Path:
    names.validate(user, "ssh user")
    return paths.ETC / "guarden" / "ssh" / "shells" / f"{user}.allow"


def _ssh_shell_content(user: str) -> str:
    """A login shell that runs only root-allow-listed forced commands.

    sshd invokes the login shell with `-c <forced command>`, so `/usr/sbin/nologin`
    refuses even a valid forced command. This shell accepts an exact line from
    a root-owned allow file and executes nothing else.
    """
    allow = _ssh_allow_path(user)
    return (
        '#!/bin/sh\n'
        f'allow="{allow}"\n'
        '[ -n "$2" ] || exit 1\n'
        '[ "$(printf \'%s\' "$2" | /usr/bin/wc -l)" -eq 0 ] || exit 1\n'
        '/usr/bin/grep -qxF -- "$2" "$allow" || exit 1\n'
        'exec /bin/sh -c "$2"\n'
    )


def _ssh_allow_command(user: str, command: str, remove: bool = False) -> None:
    path = _ssh_allow_path(user)
    try:
        lines = [line for line in path.read_text().splitlines() if line.strip()]
    except FileNotFoundError:
        lines = []
    if remove:
        lines = [line for line in lines if line != command]
    elif command not in lines:
        lines.append(command)
    shell = _ssh_shell_path(user)
    changed = _write_if_changed(shell, _ssh_shell_content(user), 0o755, (0, 0))
    changed |= _write_if_changed(
        path, "".join(f"{line}\n" for line in lines), 0o440, _key_file_owner(user)
    )
    return changed


def _sudoers_path(service: str, user: str, container: str, scope: str) -> Path:
    names.validate(service, "ssh service")
    names.validate(user, "ssh user")
    names.validate(container, "ssh container")
    grant = _grant_id(service, user, container, scope)
    return paths.ETC / "sudoers.d" / f"guarden-ssh-{grant}"


def _legacy_tui_sudoers_path(service: str, user: str, container: str) -> Path:
    names.validate(service, "ssh service")
    names.validate(user, "ssh user")
    names.validate(container, "ssh container")
    grant = _legacy_tui_grant_id(service, user, container)
    return paths.ETC / "sudoers.d" / f"guarden-ssh-{grant}"


def _sudoers_content(helper: Path, user: str) -> str:
    return f"{user} ALL=(root) NOPASSWD: {helper}\n"


def _allow_command(helper: Path, scope: str) -> str:
    _validate_scope(scope)
    if scope == "exec":
        return f'sudo -n {helper} "$SSH_ORIGINAL_COMMAND"'
    return f"sudo -n {helper}"


def _forced_command(helper: Path, scope: str) -> str:
    _validate_scope(scope)
    allow = _allow_command(helper, scope)
    if scope == "exec":
        inner = allow.replace('"', '\\"')
        return f'restrict,command="{inner}"'
    return f'restrict,pty,command="{allow}"'


def _remove_legacy_tui_files(service: str, user: str, container: str) -> bool:
    changed = False
    for path in (
        _legacy_tui_helper_path(service, user, container),
        _legacy_tui_sudoers_path(service, user, container),
    ):
        if path.exists():
            path.unlink()
            changed = True
    return changed


KEY_TYPES = ("ssh-", "ecdsa-", "sk-")


def entries(name: str, escaped_ref=None):
    """Every `ssh:` entry in a service's installed manifest."""
    record = registry.load(name)
    path = paths.app_home(name, record.app if record else "") / manifest_mod.MANIFEST_REL
    raw = servicetree.read(path)
    return [] if raw is None else _list(manifest_mod.loads(raw, path).ssh)


@dataclass(frozen=True)
class _Grant:
    """One exposure as it is on the host. The helper carries the service, the container
    and the scope, the sudoers rule the user, so guarden keeps no second list of them.
    `container_user` is None in a helper of a version that chose the account itself."""

    service: str
    container: str
    user: str
    scope: str
    container_user: str | None
    helper: Path
    sudoers: Path

    def __str__(self) -> str:
        return (f"the ssh access of {self.user or 'an unknown user'} to the container "
                f"{self.container} of {self.service} ({self.scope})")

    def declared(self, entries_list) -> bool:
        return any(
            (entry.container, entry.user, entry.scope) == (self.container, self.user, self.scope)
            and self.container_user in (None, entry.container_user)
            for entry in entries_list
        )


_HELPER_COMMAND = re.compile(
    r" runuser -u (?P<service>\S+) -- .*\bpodman exec (?:--user (?P<account>\S+) )?"
    r"(?P<fixed>-e .*)?-(?:i|it) (?P<container>\S+) (?P<run>sh -c|bash -c|hermes --tui)"
)


def _installed(name: str | None = None) -> _list[_Grant]:
    """Every exposure on the host, or one service's, whatever a manifest says of it."""
    found = []
    for helper in sorted((paths.PREFIX / "usr/local/sbin").glob("guarden-ssh-*-dispatch")):
        command = _HELPER_COMMAND.search(helper.read_text(errors="replace"))
        if command is None or not command["container"].startswith(f"{command['service']}-"):
            continue
        if name is not None and command["service"] != name:
            continue
        sudoers = paths.ETC / "sudoers.d" / helper.name.removesuffix("-dispatch")
        found.append(_Grant(
            service=command["service"],
            container=command["container"].removeprefix(f"{command['service']}-"),
            user=_grant_user(helper, sudoers),
            scope="tui" if command["run"] == "hermes --tui" else "exec",
            container_user=None if command["fixed"] else command["account"] or "",
            helper=helper,
            sudoers=sudoers,
        ))
    return found


def _grant_user(helper: Path, sudoers: Path) -> str:
    """The user of a helper. A run that was cut off may have left it without its rule, and
    then the keys and the allow list still name it."""
    if sudoers.is_file():
        return sudoers.read_text().partition(" ")[0]
    for path in (*(paths.ETC / "ssh" / "authorized_keys.d").glob("*"),
                 *(paths.ETC / "guarden" / "ssh" / "shells").glob("*.allow")):
        if path.is_file() and str(helper) in path.read_text(errors="replace"):
            return path.name.removesuffix(".allow")
    return ""


def _named_by(name: str, entry) -> _list[_Grant]:
    """The files `enable` writes for a manifest entry, the ones of an older version too."""
    grant = (name, entry.container, entry.user, entry.scope, None)
    where = (name, entry.user, entry.container)
    found = [_Grant(*grant, _helper_path(*where, entry.scope), _sudoers_path(*where, entry.scope))]
    if entry.scope == "tui":
        found.append(_Grant(
            *grant, _legacy_tui_helper_path(*where), _legacy_tui_sudoers_path(*where)))
    return found


def _withdrawable(name, container, user, scope, escaped_ref=None) -> _list[_Grant]:
    """What is installed and what the manifest declares: an operator can withdraw access
    after the manifest dropped it, and with a manifest that cannot be read."""
    found = _filter(_installed(name), container, user, scope)
    try:
        declared = _filter(entries(name, escaped_ref), container, user, scope)
    except errors.GuardenError:
        if not found:
            raise
        declared = []
    held = {grant.helper for grant in found}
    return found + [grant for entry in declared for grant in _named_by(name, entry)
                    if grant.helper not in held]


def _only_scope(name, container, user, escaped_ref=None) -> str:
    """The scope of the one exposure there is: an installed one, or else a declared one."""
    found = _filter(_installed(name), container, user) or _withdrawable(
        name, container, user, None, escaped_ref)
    exposures = {(one.user, one.container, one.scope) for one in found}
    if not exposures:
        raise errors.GuardenError(
            f"{name} has no ssh exposure to disable", errors.HOST_NOT_AS_ASSUMED
        )
    scopes = sorted({scope for _, _, scope in exposures})
    if len(exposures) > 1:
        raise errors.GuardenError(
            f"{name} has {len(exposures)} ssh exposures to disable; name one with --scope "
            f"({' or '.join(scopes)}), --container and --user",
            errors.REJECTED_INPUT,
        )
    return scopes[0]


def _without(path: Path, text: str) -> bool:
    """Take the lines that carry `text` out of a file, and leave every other byte."""
    try:
        lines = path.read_text().splitlines(keepends=True)
    except FileNotFoundError:
        return False
    kept = [line for line in lines if text not in line]
    if kept == lines:
        return False
    info = path.stat()
    conf.write_file(path, "".join(kept), stat.S_IMODE(info.st_mode), (info.st_uid, info.st_gid))
    return True


def _take(grants: _list[_Grant]) -> bool:
    """Remove grants from the host. The keys go first and the helper last, so a run that
    was cut off leaves the helper, and with it the next run finds the rest."""
    changed = False
    for grant in grants:
        if grant.user:
            changed |= _without(_user_file(grant.user), str(grant.helper))
            changed |= _without(_ssh_allow_path(grant.user), str(grant.helper))
    going = {grant.helper for grant in grants}
    needed = {grant.user for grant in _installed() if grant.helper not in going}
    path = _sshd_config_path()
    text = path.read_text() if path.is_file() else ""
    kept = text
    for user in {grant.user for grant in grants if grant.user} - needed:
        allow = _ssh_allow_path(user)
        if not (allow.is_file() and allow.read_text().strip()):
            kept = _remove_match_block(kept, user)
    if kept != text:
        changed |= _write_if_changed(path, _render_dropin(kept), 0o644, (0, 0))
    for grant in grants:
        for file in (grant.sudoers, grant.helper):
            changed |= file.exists()
            file.unlink(missing_ok=True)
    return changed


def _withdraw(grants: _list[_Grant]) -> _list[str]:
    """Take access away and name it. The keys are gone when sshd is asked to read its
    configuration again, so an sshd that refuses is a warning and fails no deploy."""
    if not _take(grants):
        return []
    try:
        _reload_if(True)
    except errors.GuardenError as exc:
        h.warn(exc.message)
    return [f"withdrew {grant}; a session that is open runs until it ends" for grant in grants]


def withdraw_undeclared(name: str, declared=()) -> _list[str]:
    """The exposures of a service that `declared`, its manifest's `ssh:`, does not carry."""
    with conf.lock("ssh"):
        return _withdraw([one for one in _installed(name) if not one.declared(declared)])


def _leftovers() -> _list[_Grant]:
    """Access no installed version declares: of a service that is gone, or of one deployed
    before a deploy withdrew it. A service whose last ingest did not finish is left to the
    next one, because its manifest may be the one that failed."""
    declared: dict[str, _list] = {}
    grants = _installed()
    for name in {grant.service for grant in grants}:
        try:
            record = registry.load(name)
            path = paths.app_home(name, record.app if record else "") / manifest_mod.MANIFEST_REL
            if record is None:
                declared[name] = []
            elif record.source_hash and servicetree.read(path) is not None:
                declared[name] = entries(name)
        except (errors.GuardenError, OSError) as exc:
            h.warn(f"the ssh entries of {name} could not be read: {errors.oneline(str(exc))}")
    return [one for one in grants
            if one.service in declared and not one.declared(declared[one.service])]


def _withdraw_leftovers() -> None:
    with conf.lock("ssh"):
        for line in _withdraw(_leftovers()):
            sys.stdout.write(f"{line}\n")


def leftover_item() -> _Finding:
    return _Finding(
        lambda: [f"{one} must be declared in a manifest (it is not)" for one in _leftovers()],
        _withdraw_leftovers,
    )


def _filter(entries_list, container=None, user=None, scope=None):
    out = []
    for entry in entries_list:
        if container is not None and entry.container != container:
            continue
        if user is not None and entry.user != user:
            continue
        if scope is not None and entry.scope != scope:
            continue
        out.append(entry)
    return out


def _normalise_name(name=None, **kwargs):
    if name is None:
        name = kwargs.get("name") or kwargs.get("service")
    return name


def _normalise_container(container=None, **kwargs):
    if container is None:
        container = kwargs.get("container")
    return container


def _normalise_user(user=None, **kwargs):
    if user is None:
        user = kwargs.get("user") or kwargs.get("username")
    return user


def _normalise_key(key=None, **kwargs):
    if key is None:
        key = (
            kwargs.get("key")
            or kwargs.get("pubkey")
            or kwargs.get("public_key")
            or kwargs.get("pub")
        )
    return key


def _key_file_owner(user: str) -> tuple[int, int]:
    """Root owns the grant file; the user's group may only read it.

    sshd opens authorized_keys as the authenticating user, so a root-only 0600
    file cannot be read and every key is refused. Giving the user's group read
    access fixes that without letting the user rewrite its forced command.
    """
    pair = users.passwd_entries().get(user)
    if pair is None:
        raise errors.GuardenError(
            f"cannot write SSH keys for unknown account {user}", errors.HOST_NOT_AS_ASSUMED
        )
    return (0, pair[1])


def _user_file(user: str) -> Path:
    return paths.ETC / "ssh" / "authorized_keys.d" / user


def _sshd_config_path() -> Path:
    return paths.ETC / "ssh" / "sshd_config.d" / "50-guarden-ssh.conf"


def _ensure_empty_home() -> None:
    """sshd's StrictModes needs the locked account's home to exist.

    `/var/empty` is not present on every base image. A root-owned, non-writable
    directory passes StrictModes and gives the forced-command account nowhere
    to write.
    """
    home = paths.PREFIX / "var" / "empty"
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o755)


_RESERVED_USERS = {"root", "guarden", "hose"}


def _use_shell(user: str) -> None:
    wanted = str(_ssh_shell_path(user))
    if _login_shell(user) == wanted:
        return
    changed = tool.call(["usermod", "--shell", wanted, user])
    if not changed.ok:
        detail = changed.stderr.strip() or changed.stdout.strip()
        raise errors.GuardenError(
            f"could not lock the shell of {user}: {detail}", errors.HOST_NOT_AS_ASSUMED
        )


def _login_shell(user: str) -> str:
    passwd = paths.PREFIX / "etc" / "passwd"
    for line in passwd.read_text().splitlines() if passwd.is_file() else []:
        fields = line.split(":")
        if fields[0] == user and len(fields) >= 7:
            return fields[6]
    return ""


def _ensure_user(user: str, service: str | None = None) -> None:
    """Create the login identity as a locked system account.

    The forced command is the only thing this account may do, so it gets no
    shell, no home of its own and no password. `weedr` is root-only, which is
    the authority `useradd` and `passwd -l` need; the read-back uses the same
    passwd table the host's sshd will use.
    """
    if user in _RESERVED_USERS or (service is not None and user == service):
        raise errors.GuardenError(
            f"refusing to use {user!r} as an SSH login account: that name is reserved",
            errors.REJECTED_INPUT,
        )
    existing = users.passwd_entries().get(user)
    _ensure_empty_home()
    if existing is not None:
        _use_shell(user)
        locked = tool.call(["passwd", "--lock", user])
        if not locked.ok:
            detail = locked.stderr.strip() or locked.stdout.strip()
            raise errors.GuardenError(
                f"could not lock the SSH account {user}: {detail}", errors.HOST_NOT_AS_ASSUMED
            )
        return
    result = tool.call(
        [
            "useradd",
            "--system",
            "--shell",
            str(_ssh_shell_path(user)),
            "--home-dir",
            "/var/empty",
            "--no-create-home",
            user,
        ]
    )
    if not result.ok:
        detail = result.stderr.strip() or result.stdout.strip()
        raise errors.GuardenError(
            f"could not create the SSH account {user}: {detail}", errors.HOST_NOT_AS_ASSUMED
        )
    locked = tool.call(["passwd", "--lock", user])
    if not locked.ok:
        detail = locked.stderr.strip() or locked.stdout.strip()
        raise errors.GuardenError(
            f"could not lock the SSH account {user}: {detail}", errors.HOST_NOT_AS_ASSUMED
        )


def _write_if_changed(path: Path, text: str, mode: int, owner) -> bool:
    try:
        if path.read_text() == text:
            return False
    except FileNotFoundError:
        pass
    conf.write_file(path, text, mode, owner)
    return True


def validate_key(pubkey: str):
    """Validate a public key with ``ssh-keygen -l -f``.

    Returns ``(kind, blob)``. Refuses anything that is not exactly two
    tokens, anything with a newline or option, and anything ssh-keygen will
    not accept as a public key.
    """
    if not isinstance(pubkey, str):
        raise errors.GuardenError("a public key must be text", errors.REJECTED_INPUT)
    pubkey = pubkey.strip()
    if "\n" in pubkey or "\r" in pubkey:
        raise errors.GuardenError(
            "a public key must be one line, and this one is not", errors.REJECTED_INPUT
        )
    tokens = pubkey.split()
    if len(tokens) != 2:
        raise errors.GuardenError(
            "a public key is `<type> <base64>` with exactly two tokens, and "
            f"this one has {len(tokens)}",
            errors.REJECTED_INPUT,
        )
    kind, blob = tokens
    if not any(kind.startswith(prefix) for prefix in KEY_TYPES):
        raise errors.GuardenError(
            f"{kind!r} is not a public key type", errors.REJECTED_INPUT
        )
    if "PRIVATE KEY" in pubkey:
        raise errors.GuardenError(
            "a private key is not a public key", errors.REJECTED_INPUT
        )
    handle = tempfile.NamedTemporaryFile(mode="w", delete=False)
    try:
        handle.write(pubkey + "\n")
        handle.close()
        result = tool.call(["ssh-keygen", "-l", "-f", handle.name])
    finally:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        raise errors.GuardenError(
            f"ssh-keygen refused the public key: {detail or result.returncode}",
            errors.REJECTED_INPUT,
        )
    return kind, blob



def _helper_content(
    service: str, container: str, user: str, scope: str, container_user: str = ""
) -> str:
    """A fixed command: service, container, user and runtime dir are baked in at write time.

    Guarden names the podman container `<service>-<container>`, and the service
    user's podman socket lives in its own runtime dir. `env -i` clears both PATH
    and XDG_RUNTIME_DIR, so the helper has to supply them explicitly.
    """
    names.validate(service, "ssh service")
    names.validate(container, "ssh container")
    names.validate(user, "ssh user")
    _validate_scope(scope)
    if container_user and not manifest_mod.CONTAINER_USER.fullmatch(container_user):
        raise errors.GuardenError(
            f"{container_user!r} is not a container user", errors.REJECTED_INPUT
        )
    pair = users.passwd_entries().get(service)
    if pair is None:
        raise errors.GuardenError(
            f"cannot write the SSH helper: no account for service {service}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    full_container = f"{service}-{container}"
    as_user = f"--user {container_user} " if container_user else ""
    path = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    if scope == "exec":
        return (
            "#!/bin/sh\n"
            "cmd=$1\n"
            f"exec env -i PATH={path} runuser -u {service} -- "
            f"env PATH={path} XDG_RUNTIME_DIR=/run/user/{pair[0]} "
            f"podman exec {as_user}-i {full_container} sh -c \"$cmd\"\n"
        )
    return (
        "#!/bin/sh\n"
        f"exec env -i PATH={path} runuser -u {service} -- "
        f"env PATH={path} XDG_RUNTIME_DIR=/run/user/{pair[0]} "
        f"podman exec {as_user}-it {full_container} hermes --tui\n"
    )


_GLOBAL_DROPIN_DIRECTIVE = "PermitUserEnvironment no"


def _render_dropin(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip() != _GLOBAL_DROPIN_DIRECTIVE]
    body = "\n".join(lines).strip("\n")
    has_match = any(line.strip().startswith("Match ") for line in body.splitlines())
    if not body or not has_match:
        return ""
    return _GLOBAL_DROPIN_DIRECTIVE + "\n" + body + "\n"


def _match_block(user: str) -> str:
    return (
        f"Match User {user}\n"
        "    AuthorizedKeysFile /etc/ssh/authorized_keys.d/%u\n"
        "    PasswordAuthentication no\n"
        "    KbdInteractiveAuthentication no\n"
        "    X11Forwarding no\n"
        "    AllowAgentForwarding no\n"
        "    AllowTcpForwarding no\n"
        "    PermitOpen none\n"
        "    PermitListen none\n"
        "    PermitTunnel no\n"
        "    AcceptEnv none\n"
    )


def _remove_match_block(text: str, user: str) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        if lines[i].strip() == f"Match User {user}":
            i += 1
            while i < n and not lines[i].strip().startswith("Match "):
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return "".join(out)


def _check_sudoers(path: Path) -> None:
    result = tool.call(["visudo", "-cf", str(path)])
    if not result.ok:
        detail = result.stderr.strip() or result.stdout.strip()
        raise errors.GuardenError(
            f"sudoers rule {path} is invalid: {detail}", errors.HOST_NOT_AS_ASSUMED
        )


def _reload_if(changed: bool) -> None:
    if not changed:
        return
    unit = next(
        (name for name in ("ssh.service", "sshd.service")
         if tool.check(["systemctl", "is-active", "--quiet", name])),
        None,
    )
    if unit is None:
        return
    result = tool.call(["systemctl", "reload", unit])
    if not result.ok:
        detail = result.stderr.strip() or result.stdout.strip()
        raise errors.GuardenError(
            f"sshd refused the new SSH configuration: {detail}", errors.HOST_NOT_AS_ASSUMED
        )


HOSE_USER = "hose"
OPTIONS = "no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty"
SSHD = Path("/usr/sbin/sshd")
_POKE_COMMAND = f"{paths.BIN / 'hose'} --project "
_NAME = "[a-z0-9._-]"


def forced_command(project: str) -> str:
    return f'command="{_POKE_COMMAND}{project}",{OPTIONS}'


_POKE_LINE = re.compile(re.escape(forced_command("@")).replace("@", f"{_NAME}+") + "[ \t]")


def _poke_fragment_path() -> Path:
    # sshd keeps the first value it reads, so this sorts before an operator's drop-ins.
    return paths.ETC / "ssh" / "sshd_config.d" / "00-guarden-hose.conf"


def _poke_settings() -> dict[str, str]:
    """What sshd must answer for `hose`, and the whole of its `Match` block.

    The keys come through grep and not through AuthorizedKeysFile: sshd is handed
    only the lines `weedr project grant` wrote, so a bare key in the file cannot log
    in even where `internal-sftp` would never reach the login shell. The pattern has
    no quote and no space because sshd splits this line itself.
    """
    line = forced_command("@").replace('"', ".").replace(" ", ".").replace("@", f"{_NAME}{_NAME}*")
    return {
        "AuthenticationMethods": "publickey",
        "PubkeyAuthentication": "yes",
        "PasswordAuthentication": "no",
        "KbdInteractiveAuthentication": "no",
        "AuthorizedKeysFile": "none",
        "AuthorizedKeysCommand": f"/usr/bin/grep ^{line}[[:blank:]] {_user_file(HOSE_USER)}",
        "AuthorizedKeysCommandUser": "nobody",
        "AuthorizedPrincipalsFile": "none",
        "AuthorizedPrincipalsCommand": "none",
        "TrustedUserCAKeys": "none",
        "ForceCommand": "none",
        "ChrootDirectory": "none",
        "DisableForwarding": "yes",
        "X11Forwarding": "no",
        "AllowAgentForwarding": "no",
        "AllowTcpForwarding": "no",
        "AllowStreamLocalForwarding": "no",
        "PermitTunnel": "no",
        "PermitTTY": "no",
        "PermitUserRC": "no",
        "AcceptEnv": "none",
    }


def _poke_fragment() -> str:
    lines = "".join(f"    {key} {value}\n" for key, value in _poke_settings().items())
    return f"Match User {HOSE_USER}\n{lines}"


def is_poke_line(line: str) -> bool:
    """Whether sshd is handed this line: the filter in `_poke_settings` asks the same."""
    return _POKE_LINE.match(line) is not None


def _poke_shell() -> str:
    """The login shell of `hose`: one program, with a project name and nothing else.

    sshd sets SSH_ORIGINAL_COMMAND only when a forced command replaced the client's
    own, so a login without a command, or one that sends this command itself, runs
    nothing. The letters are spelled out because a range depends on the locale.
    """
    first = "abcdefghijklmnopqrstuvwxyz0123456789"
    return (
        "#!/bin/sh\n"
        '[ "$1" = -c ] && [ -n "$SSH_ORIGINAL_COMMAND" ] || exit 1\n'
        f"prefix='{_POKE_COMMAND}'\n"
        'project=${2#"$prefix"}\n'
        '[ "$prefix$project" = "$2" ] || exit 1\n'
        f"case $project in '' | [!{first}]* | *[!{first}._-]*) exit 1 ;; esac\n"
        f'exec {paths.BIN / "hose"} --project "$project"\n'
    )


def _in_place(path: Path, text: str, mode: int) -> bool:
    try:
        info = path.lstat()
        return (
            stat.S_ISREG(info.st_mode)
            and stat.S_IMODE(info.st_mode) == mode
            and (info.st_uid, info.st_gid) == (0, 0)
            and path.read_bytes() == text.encode()
        )
    except FileNotFoundError:
        return False


def _poke_shell_wrong() -> _list[str]:
    shell = _ssh_shell_path(HOSE_USER)
    current = _login_shell(HOSE_USER)
    if current != str(shell):
        return [f"the login shell of {HOSE_USER} must be {shell} (it is {current or 'not set'})"]
    if not _in_place(shell, _poke_shell(), 0o755):
        return [f"the login shell {shell} must be as guarden writes it (it is missing or changed)"]
    return []


def _converge_poke_shell() -> None:
    conf.write_file(_ssh_shell_path(HOSE_USER), _poke_shell(), 0o755, (0, 0))
    _use_shell(HOSE_USER)


def _run_sshd(*arguments: str, prepare: bool = False) -> tool.Result:
    """One question to sshd. It refuses every one while its privilege separation
    directory is missing, and where that is under /run only a started sshd makes it."""
    result = tool.call([str(SSHD), *arguments])
    missing = re.search(r"Missing privilege separation directory: (/run/\S+)", result.stderr)
    if prepare and missing:
        Path(missing[1]).mkdir(mode=0o755, exist_ok=True)
        result = tool.call([str(SSHD), *arguments])
    return result


def _reason(result: tool.Result) -> str:
    return errors.oneline(result.stderr.strip()) or f"exit {result.returncode}"


def _sshd_answer(prepare: bool = False) -> tuple[dict[str, list[str]], str]:
    """What sshd applies to `hose`, or why it could not be asked."""
    asked = _run_sshd(
        "-T", "-C", f"user={HOSE_USER},host=localhost,addr=127.0.0.1,laddr=127.0.0.1,lport=22",
        prepare=prepare,
    )
    if not asked.ok:
        return {}, _reason(asked)
    answer: dict[str, list[str]] = {}
    for line in asked.stdout.splitlines():
        key, _, value = line.partition(" ")
        answer.setdefault(key.lower(), []).append(value)
    return answer, ""


def _poke_sshd_wrong(prepare: bool = False) -> _list[str]:
    if not SSHD.exists():
        return []
    path = _poke_fragment_path()
    if not _in_place(path, _poke_fragment(), 0o644):
        return [f"{path} must be as guarden writes it (it is missing or changed), or "
                f"{HOSE_USER} cannot log in with its poke keys and nothing else"]
    answer, unasked = _sshd_answer(prepare)
    if unasked:
        return [f"sshd must say what it applies to {HOSE_USER} (it could not be asked: {unasked})"]
    wrong = [
        f"{key} is {', '.join(answer.get(key.lower(), ['unset']))}"
        for key, value in _poke_settings().items()
        if answer.get(key.lower()) != [value]
    ]
    if not wrong:
        return []
    return [f"sshd must apply {path} to {HOSE_USER} ({', '.join(wrong)}): put `Include "
            f"/etc/ssh/sshd_config.d/*.conf` first in /etc/ssh/sshd_config, and take "
            f"{HOSE_USER} out of any Match block above it"]


def _converge_poke_sshd() -> None:
    path = _poke_fragment_path()
    if not _in_place(path, _poke_fragment(), 0o644):
        refusal = _sshd_refuses(_poke_fragment())
        if refusal:
            h.error(f"{path} is not written, because `sshd -t` refuses the "
                    f"configuration with it: {refusal}")
            return
        conf.write_file(path, _poke_fragment(), 0o644, (0, 0))
    _poke_sshd_wrong(prepare=True)


def reload_poke_sshd() -> None:
    """Every apply and not only the one that wrote the file: that one may have been
    killed before sshd read it, and nothing on disk would say so."""
    try:
        _reload_if(_in_place(_poke_fragment_path(), _poke_fragment(), 0o644))
    except (errors.GuardenError, OSError) as exc:
        h.warn(str(exc))


def _sshd_refuses(fragment: str) -> str:
    with tempfile.TemporaryDirectory() as directory:
        candidate = Path(directory) / "fragment"
        candidate.write_text(fragment)
        whole = Path(directory) / "sshd_config"
        whole.write_text(f"Include {candidate}\nInclude {paths.ETC / 'ssh' / 'sshd_config'}\n")
        result = _run_sshd("-t", "-f", str(whole), prepare=True)
    return "" if result.ok else _reason(result)


def _named(patterns: _list[str], wanted: set[str]) -> bool:
    return any(fnmatchcase(name, pattern) for pattern in patterns for name in wanted)


def _places(patterns: _list[str]) -> _list[str]:
    """From where these `user@host` patterns name `hose`; `*` is everywhere."""
    split = [pattern.partition("@") for pattern in patterns]
    places = [host or "*" for user, _, host in split if _named([user], {HOSE_USER})]
    return ["*"] if "*" in places else places


def _operator_refusals() -> _list[str]:
    """The operator's own login rules that keep `hose` out. guarden reports them and
    never overrides them."""
    if not SSHD.exists():
        return []
    answer, _ = _sshd_answer()
    groups = set(tool.call(["id", "-Gn", HOSE_USER]).stdout.split()) or {HOSE_USER}
    found = []
    allowed = _places(answer.get("allowusers", []))
    if "allowusers" in answer and allowed != ["*"]:
        only = f"does so only from {', '.join(allowed)}" if allowed else "does not"
        found.append(f"sshd's AllowUsers must let {HOSE_USER} in (it {only}): add "
                     f"`{HOSE_USER}` to it")
    denied = _places(answer.get("denyusers", []))
    if denied:
        where = "" if denied == ["*"] else f" from {', '.join(denied)}"
        found.append(f"sshd's DenyUsers must not keep {HOSE_USER} out (it does{where}): take "
                     f"it out of that list")
    if "allowgroups" in answer and not _named(answer["allowgroups"], groups):
        found.append(f"sshd's AllowGroups must let {HOSE_USER} in (it does not): add the group "
                     f"`{HOSE_USER}` to it")
    if _named(answer.get("denygroups", []), groups):
        found.append(f"sshd's DenyGroups must not keep {HOSE_USER} out (it does): take its "
                     f"group out of that list")
    if answer.get("usepam") == ["no"] and _password_locked():
        found.append(f"the account {HOSE_USER} must not be locked while sshd has `UsePAM no` (it "
                     f"is): run `usermod -p '*' {HOSE_USER}`, which still sets no password")
    return found


def _password_locked() -> bool:
    """sshd's own test on Linux; `passwd -S` calls `*` locked too, and sshd does not."""
    for line in (paths.ETC / "shadow").read_text().splitlines():
        name, _, rest = line.partition(":")
        if name == HOSE_USER:
            return rest.startswith("!")
    return False


def _keys_wrong() -> _list[str]:
    path = _user_file(HOSE_USER)
    try:
        info = path.stat()
    except FileNotFoundError:
        return []
    mode = stat.S_IMODE(info.st_mode)
    if mode == 0o644 and info.st_uid == 0:
        return []
    return [f"{path} must be 0644 and root's, so sshd can read the poke keys (it is {mode:04o} "
            f"and uid {info.st_uid}'s)"]


def _converge_keys_readable() -> None:
    os.chown(_user_file(HOSE_USER), 0, 0)
    os.chmod(_user_file(HOSE_USER), 0o644)


def _foreign_lines() -> list[str]:
    path = _user_file(HOSE_USER)
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return []
    return [
        f"line {number} of {path} must be as `weedr project grant` writes it (it is not, and "
        f"sshd ignores it): grant that key again or take the line out"
        for number, line in enumerate(lines, 1)
        if line.strip() and not line.lstrip().startswith("#") and not is_poke_line(line)
    ]


@dataclass(frozen=True)
class _Finding:
    """An `Item` whose sentence is what it found when asked, so one line says what is
    wrong and what to change. What cannot be read does not hold."""

    find: Callable[[], _list[str]]
    repair: Callable[[], None] | None = None

    @property
    def correctable(self) -> bool:
        return self.repair is not None

    @property
    def what(self) -> str:
        try:
            return "; ".join(self.find())
        except OSError as exc:
            return f"{exc.filename} must be readable ({exc.strerror})"

    def holds(self) -> bool:
        return not self.what

    def converge(self) -> None:
        if self.repair is not None:
            self.repair()
        else:
            h.warn(f"{self.what} — does not hold on this host")


def poke_items() -> _list[_Finding]:
    """What a CI key needs to reach `hose` over ssh, and to reach nothing else."""
    return [
        _Finding(_poke_shell_wrong, _converge_poke_shell),
        _Finding(_keys_wrong, _converge_keys_readable),
        _Finding(_poke_sshd_wrong, _converge_poke_sshd),
        _Finding(_operator_refusals),
        _Finding(_foreign_lines),
    ]


def enable(name=None, container=None, user=None, scope=None, escaped_ref=None, **kwargs):
    name = _normalise_name(name, **kwargs)
    container = _normalise_container(container, **kwargs)
    user = _normalise_user(user, **kwargs)
    scope = _normalise_scope(scope, **kwargs)
    if name is None:
        raise errors.GuardenError("a service name is required", errors.REJECTED_INPUT)
    with conf.lock("ssh"):
        all_entries = entries(name, escaped_ref)
        selected = _filter(all_entries, container, user, scope)
        if not selected:
            raise errors.GuardenError(
                f"{name} has no ssh exposure to enable", errors.HOST_NOT_AS_ASSUMED
            )
        changed = False
        path = _sshd_config_path()
        try:
            current = path.read_text()
        except FileNotFoundError:
            current = ""
        new_text = current
        for entry in selected:
            _ensure_user(entry.user, service=name)
            helper = _helper_path(name, entry.user, entry.container, entry.scope)
            changed |= _write_if_changed(
                helper,
                _helper_content(
                    name, entry.container, entry.user, entry.scope, entry.container_user
                ),
                0o755,
                (0, 0),
            )
            changed |= _remove_legacy_tui_files(name, entry.user, entry.container)
            legacy_helper = _legacy_tui_helper_path(name, entry.user, entry.container)
            changed |= _ssh_allow_command(entry.user, f"sudo -n {legacy_helper}", remove=True)
            sudoers = _sudoers_path(name, entry.user, entry.container, entry.scope)
            changed |= _write_if_changed(
                sudoers, _sudoers_content(helper, entry.user), 0o440, (0, 0)
            )
            _check_sudoers(sudoers)
            changed |= _ssh_allow_command(entry.user, _allow_command(helper, entry.scope))
            new_text = _remove_match_block(new_text, entry.user)
            new_text = new_text.rstrip("\n")
            if new_text:
                new_text += "\n"
            new_text += _match_block(entry.user)
            user_file = _user_file(entry.user)
            if not user_file.exists():
                changed |= _write_if_changed(user_file, "", 0o640, _key_file_owner(entry.user))
        new_text = _render_dropin(new_text)
        changed |= _write_if_changed(path, new_text, 0o644, (0, 0))
        _reload_if(changed)
        return "enabled"


def disable(name=None, container=None, user=None, scope=None, escaped_ref=None, **kwargs):
    name = _normalise_name(name, **kwargs)
    container = _normalise_container(container, **kwargs)
    user = _normalise_user(user, **kwargs)
    if name is None:
        raise errors.GuardenError("a service name is required", errors.REJECTED_INPUT)
    with conf.lock("ssh"):
        if scope is None:
            scope = _only_scope(name, container, user, escaped_ref)
        grants = _withdrawable(name, container, user, _validate_scope(scope), escaped_ref)
        if not grants:
            raise errors.GuardenError(
                f"{name} has no ssh exposure to disable", errors.HOST_NOT_AS_ASSUMED
            )
        _reload_if(_take(grants))
        return "disabled"


def authorize(
    name=None, container=None, user=None, key=None, scope=None, escaped_ref=None, **kwargs
):
    name = _normalise_name(name, **kwargs)
    container = _normalise_container(container, **kwargs)
    user = _normalise_user(user, **kwargs)
    key = _normalise_key(key, **kwargs)
    scope = _normalise_scope(scope, **kwargs)
    if name is None:
        raise errors.GuardenError("a service name is required", errors.REJECTED_INPUT)
    if key is None:
        raise errors.GuardenError("a public key is required", errors.REJECTED_INPUT)
    with conf.lock("ssh"):
        kind, blob = validate_key(key)
        all_entries = entries(name, escaped_ref)
        if user is None:
            candidates = all_entries
        else:
            candidates = [e for e in all_entries if e.user == user]
        if container is not None:
            candidates = [e for e in candidates if e.container == container]
        candidates = [e for e in candidates if e.scope == scope]
        if not candidates:
            raise errors.GuardenError(
                f"{name} has no ssh exposure for user={user!r} "
                f"container={container!r} scope={scope!r}",
                errors.HOST_NOT_AS_ASSUMED,
            )
        if container is None and len({(e.user, e.container) for e in candidates}) > 1:
            raise errors.GuardenError(
                f"{name} has several ssh grants for this user; name --container",
                errors.REJECTED_INPUT,
            )
        entry = candidates[0]
        if user is None:
            user = entry.user
        _ensure_user(user, service=name)
        changed = False
        helper = _helper_path(name, user, entry.container, entry.scope)
        changed |= _write_if_changed(
            helper,
            _helper_content(name, entry.container, user, entry.scope, entry.container_user),
            0o755,
            (0, 0),
        )
        changed |= _remove_legacy_tui_files(name, user, entry.container)
        legacy_helper = _legacy_tui_helper_path(name, user, entry.container)
        changed |= _ssh_allow_command(user, f"sudo -n {legacy_helper}", remove=True)
        sudoers = _sudoers_path(name, user, entry.container, entry.scope)
        changed |= _write_if_changed(sudoers, _sudoers_content(helper, user), 0o440, (0, 0))
        _check_sudoers(sudoers)
        changed |= _ssh_allow_command(user, _allow_command(helper, entry.scope))
        path = _sshd_config_path()
        try:
            current = path.read_text()
        except FileNotFoundError:
            current = ""
        if f"Match User {user}" not in current:
            new_text = current.rstrip("\n")
            if new_text:
                new_text += "\n"
            new_text += _match_block(user)
            new_text = _render_dropin(new_text)
            changed |= _write_if_changed(path, new_text, 0o644, (0, 0))
        user_file = _user_file(user)
        if not user_file.exists():
            changed |= _write_if_changed(user_file, "", 0o640, _key_file_owner(user))
        existing_lines = []
        try:
            existing_lines = [line for line in user_file.read_text().splitlines() if line.strip()]
        except FileNotFoundError:
            existing_lines = []
        forced = _forced_command(helper, entry.scope)
        new_line = f"{forced} {kind} {blob}"
        already = any(line == new_line for line in existing_lines)
        if not already:
            content = "".join(f"{line}\n" for line in existing_lines) + new_line + "\n"
            changed |= _write_if_changed(user_file, content, 0o640, _key_file_owner(user))
            result = "authorized"
        else:
            result = "already"
        _reload_if(changed)
        return result


def revoke(name=None, container=None, user=None, key=None, scope=None, escaped_ref=None, **kwargs):
    name = _normalise_name(name, **kwargs)
    container = _normalise_container(container, **kwargs)
    user = _normalise_user(user, **kwargs)
    key = _normalise_key(key, **kwargs)
    scope = _normalise_scope(scope, **kwargs)
    if name is None:
        raise errors.GuardenError("a service name is required", errors.REJECTED_INPUT)
    if key is None:
        raise errors.GuardenError("a public key is required", errors.REJECTED_INPUT)
    with conf.lock("ssh"):
        kind, blob = validate_key(key)
        if user is None:
            users_found = {
                grant.user
                for grant in _withdrawable(name, container, None, scope, escaped_ref)
                if grant.user
            }
            if len(users_found) == 1:
                user = next(iter(users_found))
            elif len(users_found) == 0:
                raise errors.GuardenError(
                    f"{name} has no ssh exposure", errors.HOST_NOT_AS_ASSUMED
                )
            else:
                raise errors.GuardenError(
                    "name the --user to revoke from", errors.REJECTED_INPUT
                )
        user_file = _user_file(user)
        try:
            existing_lines = [line for line in user_file.read_text().splitlines() if line.strip()]
        except FileNotFoundError:
            existing_lines = []
        kept = [line for line in existing_lines if line.split()[-1] != blob]
        taken = len(existing_lines) - len(kept)
        changed = False
        if taken:
            content = "".join(f"{line}\n" for line in kept)
            changed |= _write_if_changed(user_file, content, 0o640, _key_file_owner(user))
        _reload_if(changed)
        return "revoked" if taken else "absent"


def list_entries(name=None, scope=None, escaped_ref=None, **kwargs):
    name = _normalise_name(name, **kwargs)
    scope = _normalise_scope(scope, **kwargs)
    if name is None:
        result = []
        for svc in registry.names():
            try:
                svc_entries = entries(svc, escaped_ref)
            except (errors.GuardenError, OSError) as exc:
                sys.stderr.write(errors.warn(
                    f"the ssh entries of {svc} could not be read: {errors.oneline(str(exc))}"
                ) + "\n")
                continue
            for e in svc_entries:
                if e.scope != scope:
                    continue
                result.append(_entry_status(svc, e))
        return result
    result = []
    for e in entries(name, escaped_ref):
        if e.scope != scope:
            continue
        result.append(_entry_status(name, e))
    return result


def _entry_status(name, entry):
    user_file = _user_file(entry.user)
    keys = []
    try:
        for line in user_file.read_text().splitlines():
            if line.strip():
                keys.append(line.strip())
    except FileNotFoundError:
        keys = []
    return {
        "service": name,
        "container": entry.container,
        "user": entry.user,
        "key": entry.key,
        "scope": entry.scope,
        "container_user": entry.container_user,
        "authorized_keys": keys,
    }
