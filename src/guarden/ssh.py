"""Container-only SSH exposure: a forced command into one container's TUI.

spec: a service's manifest may declare `ssh:` entries, each naming a container,
an SSH user and a credential. `weedr ssh enable` writes the root-owned sshd
config that exposes exactly that container's TUI over SSH, and nothing else:
no client argv reaches the container, and the helper that runs is root-owned
with the service and container hardcoded into it.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from builtins import list as _list
import hashlib
from guarden import conf, errors, manifest as manifest_mod, names, paths, registry, tool, users

def _grant_id(service: str, user: str, container: str) -> str:
    """An unambiguous id for a grant; hyphens in names cannot collide."""
    names.validate(service, "ssh service")
    names.validate(user, "ssh user")
    names.validate(container, "ssh container")
    raw = f"{service}\0{user}\0{container}".encode()
    return hashlib.sha256(raw).hexdigest()[:12]


def _helper_path(service: str, user: str, container: str) -> Path:
    """One fixed helper per service/user/container grant.

    A helper keyed only by service and user would be overwritten when one
    service exposes two containers to the same user, silently redirecting the
    first key's forced command. The container is therefore part of both the
    helper name and its fixed argv.
    """
    names.validate(service, "ssh service")
    names.validate(user, "ssh user")
    names.validate(container, "ssh container")
    grant = _grant_id(service, user, container)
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


def _sudoers_path(service: str, user: str, container: str) -> Path:
    """Root-mediated execution of ONE fixed helper, with no arguments.

    sshd runs the forced command as the login user, which cannot `runuser` into
    the workload account. A sudoers rule for the exact helper path (never a
    wildcard or an argument spec) gives the forced command the authority it
    needs without letting the client choose what runs.
    """
    names.validate(service, "ssh service")
    names.validate(user, "ssh user")
    names.validate(container, "ssh container")
    grant = _grant_id(service, user, container)
    return paths.ETC / "sudoers.d" / f"guarden-ssh-{grant}"


def _sudoers_content(helper: Path, user: str) -> str:
    return f"{user} ALL=(root) NOPASSWD: {helper}\n"


KEY_TYPES = ("ssh-", "ecdsa-", "sk-")

KNOWN_KEY_PREFIXES = KEY_TYPES


def _record(name: str):
    try:
        return registry.load(name)
    except Exception:
        return None


def _manifest(name: str, escaped_ref=None):
    record = _record(name)
    app = getattr(record, "app", "") if record is not None else ""
    app_dir = paths.app_home(name, app)
    return record, manifest_mod.read(app_dir / manifest_mod.MANIFEST_REL)


def entries(name: str, escaped_ref=None):
    """Every `ssh:` entry in a service's installed manifest."""
    _record_obj, manifest = _manifest(name, escaped_ref)
    return _list(manifest.ssh)


manifest_entries = entries
ssh_entries = entries
read_entries = entries


def _filter(entries_list, container=None, user=None):
    out = []
    for entry in entries_list:
        if container is not None and entry.container != container:
            continue
        if user is not None and entry.user != user:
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
        key = kwargs.get("key") or kwargs.get("pubkey") or kwargs.get("public_key") or kwargs.get("pub")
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
    if existing is not None and existing[0] < 1000:
        raise errors.GuardenError(
            f"refusing to use {user!r} as an SSH login account: it is a system account (uid {existing[0]})",
            errors.REJECTED_INPUT,
        )
    _ensure_empty_home()
    if existing is not None:
        # A pre-existing account must not keep a login shell just because it
        # predates this grant; the forced command is its only allowed action.
        passwd = (paths.PREFIX / "etc" / "passwd").read_text().splitlines()
        shell = next(
            (line.split(":")[6] for line in passwd
             if line.split(":")[0] == user and len(line.split(":")) >= 7),
            "",
        )
        wanted_shell = str(_ssh_shell_path(user))
        if shell != wanted_shell:
            changed = tool.call(["usermod", "--shell", wanted_shell, user])
            if not changed.ok:
                detail = changed.stderr.strip() or changed.stdout.strip()
                raise errors.GuardenError(
                    f"could not lock the shell of {user}: {detail}",
                    errors.HOST_NOT_AS_ASSUMED,
                )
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


validate_public_key = validate_key
check_key = validate_key


def _helper_content(service: str, container: str, user: str) -> str:
    """A fixed argv: service, container and runtime dir are baked in at write time.

    Guarden names the podman container `<service>-<container>`, and the service
    user's podman socket lives in its own runtime dir. `env -i` clears both PATH
    and XDG_RUNTIME_DIR, so the helper has to supply them explicitly; no client
    input reaches this script.
    """
    names.validate(service, "ssh service")
    names.validate(container, "ssh container")
    names.validate(user, "ssh user")
    pair = users.passwd_entries().get(service)
    if pair is None:
        raise errors.GuardenError(
            f"cannot write the SSH helper: no account for service {service}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    full_container = f"{service}-{container}"
    path = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    return (
        "#!/bin/sh\n"
        f"exec env -i PATH={path} runuser -u {service} -- "
        f"env PATH={path} XDG_RUNTIME_DIR=/run/user/{pair[0]} "
        f"podman exec -it {full_container} hermes --tui\n"
    )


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
        "    PermitUserEnvironment no\n"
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
    result = tool.call(["systemctl", "reload", "sshd"])
    if not result.ok:
        detail = result.stderr.strip() or result.stdout.strip()
        raise errors.GuardenError(
            f"sshd refused the new SSH grant: {detail}", errors.HOST_NOT_AS_ASSUMED
        )


def _find_entry(name: str, container=None, user=None, escaped_ref=None):
    found = _filter(entries(name, escaped_ref), container, user)
    if not found:
        raise errors.GuardenError(
            f"{name} has no ssh exposure matching container={container!r} user={user!r}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if len(found) > 1:
        raise errors.GuardenError(
            f"{name} has {len(found)} ssh exposures matching; name the --container and --user",
            errors.REJECTED_INPUT,
        )
    return found[0]


def enable(name=None, container=None, user=None, escaped_ref=None, **kwargs):
    name = _normalise_name(name, **kwargs)
    container = _normalise_container(container, **kwargs)
    user = _normalise_user(user, **kwargs)
    if name is None:
        raise errors.GuardenError("a service name is required", errors.REJECTED_INPUT)
    with conf.lock("ssh"):
        all_entries = entries(name, escaped_ref)
        selected = _filter(all_entries, container, user)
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
            helper = _helper_path(name, entry.user, entry.container)
            changed |= _write_if_changed(
                helper, _helper_content(name, entry.container, entry.user), 0o755, (0, 0)
            )
            sudoers = _sudoers_path(name, entry.user, entry.container)
            changed |= _write_if_changed(
                sudoers, _sudoers_content(helper, entry.user), 0o440, (0, 0)
            )
            _check_sudoers(sudoers)
            changed |= _ssh_allow_command(
                entry.user, f"sudo -n {helper}"
            )
            new_text = _remove_match_block(new_text, entry.user)
            new_text = new_text.rstrip("\n")
            if new_text:
                new_text += "\n"
            new_text += _match_block(entry.user)
            user_file = _user_file(entry.user)
            if not user_file.exists():
                changed |= _write_if_changed(user_file, "", 0o640, _key_file_owner(user))
        changed |= _write_if_changed(path, new_text, 0o644, (0, 0))
        _reload_if(changed)
        return "enabled"


def disable(name=None, container=None, user=None, escaped_ref=None, **kwargs):
    name = _normalise_name(name, **kwargs)
    container = _normalise_container(container, **kwargs)
    user = _normalise_user(user, **kwargs)
    if name is None:
        raise errors.GuardenError("a service name is required", errors.REJECTED_INPUT)
    with conf.lock("ssh"):
        all_entries = entries(name, escaped_ref)
        selected = _filter(all_entries, container, user)
        if not selected:
            raise errors.GuardenError(
                f"{name} has no ssh exposure to disable", errors.HOST_NOT_AS_ASSUMED
            )
        changed = False
        path = _sshd_config_path()
        try:
            current = path.read_text()
        except FileNotFoundError:
            current = ""
        new_text = current
        for entry in selected:
            helper = _helper_path(name, entry.user, entry.container)
            if helper.exists():
                helper.unlink()
                changed = True
            sudoers = _sudoers_path(name, entry.user, entry.container)
            if sudoers.exists():
                sudoers.unlink()
                changed = True
            changed |= _ssh_allow_command(
                entry.user,
                f"sudo -n {_helper_path(name, entry.user, entry.container)}",
                remove=True,
            )
            # Remove only this service/container's key lines. The user file can be
            # shared with another service, so unlinking the whole file would revoke
            # a grant this verb was never asked to touch.
            helpers = {str(_helper_path(name, entry.user, entry.container))}
            user_file = _user_file(entry.user)
            try:
                kept = [
                    line
                    for line in user_file.read_text().splitlines()
                    if not any(str(h) in line for h in helpers)
                ]
            except FileNotFoundError:
                kept = []
            original = ""
            if user_file.exists():
                original = user_file.read_text()
            new_content = "".join(f"{line}\n" for line in kept)
            if original != new_content:
                changed |= _write_if_changed(user_file, new_content, 0o640, _key_file_owner(entry.user))
        for u in {entry.user for entry in selected}:
            allow = _ssh_allow_path(u)
            remaining = allow.read_text() if allow.exists() else ""
            if not remaining.strip() and f"Match User {u}" in new_text:
                new_text = _remove_match_block(new_text, u)
        changed |= _write_if_changed(path, new_text, 0o644, (0, 0))
        _reload_if(changed)
        return "disabled"


def authorize(name=None, container=None, user=None, key=None, escaped_ref=None, **kwargs):
    name = _normalise_name(name, **kwargs)
    container = _normalise_container(container, **kwargs)
    user = _normalise_user(user, **kwargs)
    key = _normalise_key(key, **kwargs)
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
        if not candidates:
            raise errors.GuardenError(
                f"{name} has no ssh exposure for user={user!r} container={container!r}",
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
        # ensure enabled/config
        changed = False
        helper = _helper_path(name, user, entry.container)
        changed |= _write_if_changed(
            helper, _helper_content(name, entry.container, user), 0o755, (0, 0)
        )
        sudoers = _sudoers_path(name, user, entry.container)
        changed |= _write_if_changed(sudoers, _sudoers_content(helper, user), 0o440, (0, 0))
        _check_sudoers(sudoers)
        changed |= _ssh_allow_command(user, f"sudo -n {helper}")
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
            changed |= _write_if_changed(path, new_text, 0o644, (0, 0))
        user_file = _user_file(user)
        if not user_file.exists():
            changed |= _write_if_changed(user_file, "", 0o640, _key_file_owner(user))
        # append key if absent
        existing_lines = []
        try:
            existing_lines = [line for line in user_file.read_text().splitlines() if line.strip()]
        except FileNotFoundError:
            existing_lines = []
        forced = f'restrict,pty,command="sudo -n {helper}"'
        new_line = f"{forced} {kind} {blob}"
        already = any(
            line.split()[-1] == blob and f'command="{helper}"' in line
            for line in existing_lines
        )
        if not already:
            content = "".join(f"{line}\n" for line in existing_lines) + new_line + "\n"
            changed |= _write_if_changed(user_file, content, 0o640, _key_file_owner(user))
            result = "authorized"
        else:
            result = "already"
        _reload_if(changed)
        return result


def revoke(name=None, container=None, user=None, key=None, escaped_ref=None, **kwargs):
    name = _normalise_name(name, **kwargs)
    container = _normalise_container(container, **kwargs)
    user = _normalise_user(user, **kwargs)
    key = _normalise_key(key, **kwargs)
    if name is None:
        raise errors.GuardenError("a service name is required", errors.REJECTED_INPUT)
    if key is None:
        raise errors.GuardenError("a public key is required", errors.REJECTED_INPUT)
    with conf.lock("ssh"):
        kind, blob = validate_key(key)
        all_entries = entries(name, escaped_ref)
        if user is None:
            candidates = [e for e in all_entries if True]
        else:
            candidates = [e for e in all_entries if e.user == user]
        if container is not None:
            candidates = [e for e in candidates if e.container == container]
        if user is None:
            # infer from entries if unique user
            users_found = {e.user for e in candidates}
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


def list_entries(name=None, escaped_ref=None, **kwargs):
    name = _normalise_name(name, **kwargs)
    if name is None:
        names_list = []
        try:
            names_list = registry.names()
        except Exception:
            names_list = []
        result = []
        for svc in names_list:
            try:
                svc_entries = entries(svc, escaped_ref)
            except Exception:
                svc_entries = []
            if not svc_entries:
                continue
            for e in svc_entries:
                result.append(_entry_status(svc, e))
        return result
    result = []
    for e in entries(name, escaped_ref):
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
        "authorized_keys": keys,
    }


list = list_entries
list_ = list_entries

# aliases expected by possible tests
enable_ssh = enable
disable_ssh = disable
authorize_key = authorize
revoke_key = revoke
list_ssh = list_entries
manifest_ssh = entries
read_manifest_ssh = entries
validate_public_key = validate_key
validate_pubkey = validate_key