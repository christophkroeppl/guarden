"""The install phase: the program users, `/etc/guarden`, guarden's own files and units."""

from __future__ import annotations

import grp
import ipaddress
import os
import pwd
from pathlib import Path

from guarden import (
    basicauth,
    conf,
    config,
    errors,
    hostfirewall,
    hostpackages,
    installedtree,
    packagelist,
    paths,
    projects,
    registry,
    service,
    ssh,
    sudoers,
    users,
    zram,
)
from guarden import hosttool as h
from guarden.config import PASTA_OPTIONS
from guarden.hosttool import PROGRAM_GROUP, SYSTEMD_DIR, Item, hostpath, lock

INSTALL_DIRECTORIES = (
    (paths.USR_LIB_GUARDEN.relative_to(h.hostpath()).parts,
     0o755, "root", "root"),
    (paths.BIN.relative_to(h.hostpath()).parts, 0o755, "root", "root"),
    (paths.LIBDIR.relative_to(h.hostpath()).parts, 0o755, "root", "root"),
    (paths.MODULES.relative_to(h.hostpath()).parts, 0o755, "root", "root"),
    (paths.TEMPLATES.relative_to(h.hostpath()).parts, 0o755, "root", "root"),
    (("var", "lib", "guarden", "render"), 0o770, "guarden", "guarden"),
    (("run", "guarden"), 0o755, "root", "root"),
    (("run", "guarden", "locks"), 0o2770, "root", "guarden"),
    (("run", "guarden", "tunnel-restart"), 0o755, "guarden", "guarden"),
    (("etc", "guarden"), 0o751, "root", "guarden"),
    (("etc", "guarden", "creds"), 0o700, "root", "root"),
    (("etc", "guarden", "edge"), 0o750, "root", "guarden"),
    (("etc", "guarden", "firewall"), 0o750, "root", "guarden"),
    (("etc", "guarden", "firewall", "services"), 0o750, "root", "guarden"),
    (("etc", "guarden", "projects.d"), 0o755, "root", "root"),
    (("etc", "guarden", "services"), 0o755, "root", "root"),
    (("etc", "ssh", "authorized_keys.d"), 0o755, "root", "root"),
)

PROGRAM_USERS = ("guarden", "hose")

OVERRIDES_MODE = 0o640

TMPFILES_DIR = ("etc", "tmpfiles.d")

CREDS_DIR = ("etc", "guarden", "creds")


def _user_exists(name: str) -> bool:
    return h.run("getent", "passwd", name).ok


def _user_primary_group(name: str) -> str:
    """The account's PRIMARY group, which is what `useradd --gid` set.

    **It is checked, because a group membership that is wrong is a fact that
    does not hold.** `_user_exists` only asks whether the account is there, so
    a host where `hose` was created in the `guarden` group — which is what the
    install phase used to do — would converge to "the user exists" and keep the
    membership that gives the poke's account the host's configuration.
    """
    result = h.run("id", "-gn", name)
    return result.out.strip() if result.ok else ""


def _group_exists(name: str) -> bool:
    return h.run("getent", "group", name).ok


def _linger_holds(user: str) -> bool:
    """Whether linger is enabled for `user` and its user manager is running."""
    linger = h.run("loginctl", "show-user", user, "-p", "Linger", "--value")
    if not linger.ok or linger.line != "yes":
        return False
    state = h.run("loginctl", "show-user", user, "-p", "State", "--value")
    if not state.ok or state.line != "lingering":
        return False
    uid_result = h.run("id", "-u", user)
    if not uid_result.ok:
        return False
    uid = uid_result.line
    return h.run("systemctl", "is-active", f"user@{uid}.service").line == "active"


def _enable_linger_user(user: str) -> None:
    h.run_or_die("loginctl", "enable-linger", user)
    uid = h.run("id", "-u", user).line
    if uid:
        h.run_or_die("systemctl", "start", f"user@{uid}.service")


def _invoking_user() -> str:
    return os.environ.get("SUDO_USER") or os.environ.get("USER") or "root"


def _seed_config() -> None:
    with lock("modules"):
        gid = users.group_id(PROGRAM_GROUP)
        conf.write_file(h.config_path(), h.template("guarden.toml"), 0o640, (0, gid))
        _seed_overrides(gid)


def _seed_overrides(gid: int) -> None:
    """Write the empty override table once, `0640 root:guarden`.

    `soil install` is the file's only writer and it writes it **only when it is
    absent**. An operator's pin is what `overrides.toml` exists to hold, and a
    converge that rewrote the file would lose the one edit that matters — so
    the check is `exists()`, not "is it empty", and an empty file an operator
    left behind is left behind.

    The mode and the owner are stated rather than inherited from the write
    protocol's `mkdir`, for the reason the `/etc/guarden` rows in
    `install_items` state theirs: the unprivileged programs resolve provider
    names too, and `loom` runs as `guarden`, so a `0640 root:root` file would
    make every override the renderer reads unreadable.
    """
    path = paths.OVERRIDES_TOML
    if path.exists():
        return
    conf.write_toml(path, {"edge_overrides": {}}, OVERRIDES_MODE, (0, gid))
    try:
        os.chmod(path.parent, 0o751)
    except OSError:
        pass


def _overrides_moded(mode: int, owner: str, group: str) -> bool:
    """Whether the file carries the mode and the owner spec 2.1's row states.

    An absent file does not hold: the seed item above creates it, and a phase
    that reported it converged would be a phase that did not.
    """
    path = paths.OVERRIDES_TOML
    if not path.is_file():
        return False
    try:
        info = path.stat()
        wanted_owner = pwd.getpwnam(owner).pw_uid
        wanted_group = grp.getgrnam(group).gr_gid
    except KeyError:
        return False
    return (info.st_mode & 0o7777) == mode and (info.st_uid, info.st_gid) == (
        wanted_owner,
        wanted_group,
    )


def _converge_overrides_mode(mode: int, owner: str, group: str) -> None:
    """Set the mode and the owner, and nothing else — never the content.

    **Only the mode and the owner are touched, because the content is the
    operator's.** A converge that wrote the file would be a converge that
    erased a pin; the pin is the reason the file exists.
    """
    path = paths.OVERRIDES_TOML
    if not path.is_file():
        _seed_overrides(grp.getgrnam(PROGRAM_GROUP).gr_gid)
    try:
        os.chown(path, pwd.getpwnam(owner).pw_uid, grp.getgrnam(group).gr_gid)
    except (KeyError, OSError) as exc:
        h.error(f"{path} could not be owned by {owner}:{group}: {exc}")
        return
    try:
        os.chmod(path, mode)
    except OSError as exc:
        h.error(f"{path} could not be set to {mode:04o}: {exc.strerror}")


def _config_moded() -> bool:
    path = h.config_path()
    if not path.is_file():
        return False
    try:
        info = path.stat()
        wanted_group = grp.getgrnam(PROGRAM_GROUP).gr_gid
    except KeyError:
        return False
    return (info.st_mode & 0o7777) == 0o640 and (info.st_uid, info.st_gid) == (0, wanted_group)


def _converge_config_mode() -> None:
    path = h.config_path()
    if not path.is_file():
        _seed_config()
        return
    try:
        os.chown(path, 0, grp.getgrnam(PROGRAM_GROUP).gr_gid)
    except (KeyError, OSError) as exc:
        h.error(f"{path} could not be owned by root:{PROGRAM_GROUP}: {exc}")
        return
    try:
        os.chmod(path, 0o640)
    except OSError as exc:
        h.error(f"{path} could not be set to 0640: {exc.strerror}")


def _repair_autostart() -> None:
    for name in registry.names():
        try:
            service.autostart_repair(name)
        except errors.GuardenError as exc:
            h.error(f"the boot links of {name} were not repaired: {exc.message}")


def _enabled_modules() -> list[str]:
    """The modules `[modules] enabled` currently records, in file order."""
    enabled = h.read_config(h.config_path()).get("modules", {}).get("enabled", [])
    return [str(name) for name in enabled]


def _selection_recorded(selection: list[str]) -> bool:
    """Whether every module the caller named is already enabled.

    A subset test and not an equality one, and that is the whole claim: once a
    choice is recorded it is never narrowed, so a `weedr module add` that
    appended to `[modules] enabled` keeps what it appended and the next
    `soil install --apply` calls that drift-free rather than erasing it. Two
    writers share one key; this one seeds and then yields.
    """
    recorded = set(_enabled_modules())
    return all(module in recorded for module in selection)


def _seed_modules(selection: list[str]) -> None:
    """Record the selection under the `modules` lock, re-reading under it.

    spec 3.5: two writers share `[modules] enabled`, so the write takes the lock
    and re-reads the file under it rather than trusting what it saw before it. A
    `weedr module add` that appended while this waited for the lock is therefore
    still in the list, and this writer adds its selection alongside it rather
    than replacing the key — which is what makes the two writers compose instead
    of overwriting one another.
    """
    with lock("modules"):
        merged = list(dict.fromkeys([*_enabled_modules(), *selection]))
        gid = users.group_id(PROGRAM_GROUP)
        conf.write_file(
            h.config_path(),
            h.set_string_list(_read_text(h.config_path()), "modules", "enabled", merged),
            0o640,
            (0, gid),
        )


def _admin_user() -> str:
    return h.read_config(h.config_path()).get("host", {}).get("admin_user", "")


def _record_admin_user(user: str) -> None:
    with lock("modules"):
        gid = users.group_id(PROGRAM_GROUP)
        conf.write_file(
            h.config_path(),
            h.set_string_key(_read_text(h.config_path()), "host", "admin_user", user),
            0o640,
            (0, gid),
        )


def install_items(
    modules: list[str] | None = None, family: str | None = None
) -> list[Item]:
    modules = list(modules or [])
    config_path = h.config_path()

    if config_path.is_file():
        config.load(config_path)

    items: list[Item] = [
        Item(
            f"the {PROGRAM_GROUP} group exists, and it is the only group this phase makes",
            lambda: _group_exists(PROGRAM_GROUP),
            lambda: h.run_or_die("groupadd", "--system", PROGRAM_GROUP),
        ),
        Item(
            "the hose group exists, so the poke's account has one of its own",
            lambda: _group_exists("hose"),
            lambda: h.run_or_die("groupadd", "--system", "hose"),
        ),
        *[
            Item(
                f"the {user} user exists, and it is a program user rather than a service",
                lambda user=user: _user_exists(user),
                lambda user=user: h.run_or_die(
                    "useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin",
                    "--gid", user if user != "guarden" else PROGRAM_GROUP,
                    user,
                ),
            )
            for user in PROGRAM_USERS
        ],
        Item(
            "the hose account's primary group is its own, and not the mutator's",
            lambda: _user_primary_group("hose") == "hose",
            lambda: h.run_or_die("usermod", "--gid", "hose", "hose"),
        ),
        *[
            Item(
                f"linger is enabled for {user}, so its user manager runs without a login",
                lambda user=user: _linger_holds(user),
                lambda user=user: _enable_linger_user(user),
            )
            for user in PROGRAM_USERS
        ],
        *[
            h.directory_item(
                f"/{'/'.join(parts)} is {mode:04o} {owner}:{group}",
                hostpath(*parts), mode, owner, group,
            )
            for parts, mode, owner, group in INSTALL_DIRECTORIES
        ],
        h.sudoers_item(
            "the guarden sudoers rule grants the poke the deploy verbs and nothing else",
            sudoers.SUDOERS_FILE,
            sudoers.rule_text(),
        ),
        *ssh.poke_items(),
        ssh.leftover_item(),
    ]
    items += [
        Item("the host configuration exists", lambda: config_path.is_file(), _seed_config),
        Item(
            "guarden.toml is 0640 root:guarden, so the unprivileged programs "
            "read it and no service user does",
            _config_moded,
            _converge_config_mode,
        ),
        Item(
            "old autostart self-links are repaired or removed, so an upgrade "
            "fixes links an older start wrote wrong",
            lambda: all(service.autostart_links_right(name) for name in registry.names()),
            _repair_autostart,
        ),
        Item(
            "the operator's edge overrides are 0640 root:guarden, so `loom` running "
            "as guarden can read a pin",
            lambda: _overrides_moded(OVERRIDES_MODE, "root", PROGRAM_GROUP),
            lambda: _converge_overrides_mode(OVERRIDES_MODE, "root", PROGRAM_GROUP),
        ),
        Item(
            f"every per-project staging directory is "
            f"{projects.HOSE_USER}:{projects.GUARDEN_GROUP} "
            f"{projects.STAGING_MODE:04o}, so a poke's tree is readable by "
            f"guarden alone",
            projects.staging_converged,
            projects.converge_staging,
        ),
        Item("guarden's programs are installed root-owned", installedtree._programs_installed,
             installedtree._install_programs),
        Item(
            "every installed program starts with an interpreter line, so /usr/bin "
            "runs it rather than the shell quoting it",
            installedtree._programs_runnable,
            installedtree._make_programs_runnable,
        ),
        Item(
            "every program is on PATH as a symlink into /usr/lib/guarden/bin",
            lambda: all(installedtree._program_linked(program)
                        for program in installedtree._PROGRAMS),
            installedtree._link_programs,
        ),
        Item("guarden's templates are installed", installedtree._templates_installed,
             installedtree._install_templates),
        Item(
            "the edge's basic-auth directory exists at the path the edge unit mounts",
            lambda: basicauth.HTPASSWD_DIR.is_dir(),
            basicauth.ensure_directory,
        ),
        Item(
            "the package list is installed where the installed programs read it",
            installedtree._packagelist_installed,
            installedtree._install_packagelist,
        ),
        Item(
            "guarden's module definitions are installed, and a module can be added without "
            "re-running this phase",
            installedtree._modules_installed,
            installedtree._install_modules,
        ),
        *[
            Item(f"the pinned {name} record exists, and a missing digest means no fetch",
                 lambda name=name: hostpath(*hostpackages.artefact_record(name)).is_file(),
                 lambda name=name: h.write_file(
                     hostpath(*hostpackages.artefact_record(name)),
                     h.template(hostpackages.artefact_record_name(name)),
                     0o644))
            for name in hostpackages.PINNED_ARTEFACTS
        ],
        h.text_item("the tmpfiles entry recreates /run/guarden at every boot",
                    hostpath(*TMPFILES_DIR, "guarden-tmpfiles.conf"),
                    h.template("guarden-tmpfiles.conf")),
        h.text_item(
            "the credential materialiser unit is installed, and it decrypts once in the "
            "system manager",
            hostpath(*SYSTEMD_DIR, "guarden-credential-materialiser@.service"),
            h.template("guarden-credential-materialiser@.service"),
        ),
        h.text_item(
            "the credential materialiser's path unit is installed, and it watches "
            "/etc/guarden/creds/",
            hostpath(*SYSTEMD_DIR, "guarden-creds.path"),
            h.template("guarden-creds.path"),
            0o644,
        ),
        h.text_item(
            "the credential materialiser's boot oneshot is installed, and it "
            "re-materialises everything",
            hostpath(*SYSTEMD_DIR, "guarden-creds-boot.service"),
            h.template("guarden-creds-boot.service"),
            0o644,
        ),
        h.directory_item(
            "/etc/guarden/creds is 0700 root: every blob under it is 0600, and the "
            "directory is the reason",
            hostpath(*CREDS_DIR), 0o700, "root", "root",
        ),
        Item(
            "the credential materialiser's path unit is enabled, or a restored "
            "credential directory would sit there until the service starts",
            lambda: h.run("systemctl", "is-enabled", "guarden-creds.path").line == "enabled",
            lambda: h.run("systemctl", "enable", "guarden-creds.path"),
        ),
        Item(
            "the credential materialiser's path unit is running, or a restored "
            "credential directory is materialised when the service starts and not before",
            lambda: h.run("systemctl", "is-active", "guarden-creds.path").line == "active",
            lambda: h.run("systemctl", "start", "guarden-creds.path"),
        ),
        Item(
            "the credential materialiser's boot oneshot is enabled, or a reboot "
            "materialises nothing and every planted value stays unread",
            lambda: h.run("systemctl", "is-enabled", "guarden-creds-boot.service").line
            == "enabled",
            lambda: h.run("systemctl", "enable", "guarden-creds-boot.service"),
        ),
        h.text_item(
            "the hosts fence sync path unit is installed, and it watches "
            "/var/lib/guarden/tunnel/",
            hostpath(*SYSTEMD_DIR, "guarden-hosts.path"),
            h.template("guarden-hosts.path"),
            0o644,
        ),
        h.text_item(
            "the hosts fence sync oneshot is installed, and it writes the /etc/hosts fence",
            hostpath(*SYSTEMD_DIR, "guarden-hosts.service"),
            h.template("guarden-hosts.service"),
            0o644,
        ),
        Item(
            "the hosts fence sync path unit is enabled, or a changed tunnel hosts list "
            "waits for the next boot",
            lambda: h.run("systemctl", "is-enabled", "guarden-hosts.path").line == "enabled",
            lambda: h.run("systemctl", "enable", "guarden-hosts.path"),
        ),
        Item(
            "the hosts fence sync path unit is running, or a changed tunnel hosts list is "
            "not applied to /etc/hosts",
            lambda: h.run("systemctl", "is-active", "guarden-hosts.path").line == "active",
            lambda: h.run("systemctl", "start", "guarden-hosts.path"),
        ),
    ]

    if modules:
        items.append(
            Item(
                "[modules] enabled records a selection nobody has to choose twice",
                lambda: _selection_recorded(modules),
                lambda: _seed_modules(modules),
            )
        )

    items += [
        Item(
            "host.admin_user records the invoking user, so the edge's API has one uid",
            lambda: bool(_admin_user()),
            lambda: _record_admin_user(_invoking_user()),
        ),
    ]

    items += zram.items(h.read_config(h.config_path()))
    items.append(
        Item(
            "ingress.alias is the -g address [network] pasta_options pins; the edge does "
            "not start without it, and a wrong one answers every route with a 502",
            _alias_is_derived,
            _write_derived_alias,
        )
    )
    if hostpackages._installed("ferm", packagelist.family(family)):
        items.extend(hostfirewall.firewall_items(family))
    return items


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _alias() -> str:
    return h.read_config(h.config_path()).get("ingress", {}).get("alias", "")


def _pinned_options() -> tuple[str, ...]:
    """The effective configuration's pasta options, comma-flattened as podman runs them.

    The same flattening `config._pasta_options` refuses against, and for the
    same reason: podman cuts the `Network=` value at the first colon and splits
    the rest on commas, so an entry packed behind a comma has to be read
    piecewise here too.
    """
    config = h.read_config(h.config_path()) or h.shipped_config()
    raw = config.get("network", {}).get("pasta_options", list(PASTA_OPTIONS))
    if not isinstance(raw, list):
        return ()
    return tuple(piece for item in raw for piece in str(item).split(","))


def _option_value(options: tuple[str, ...], flag: str) -> str:
    """The value after `flag`, or nothing: the pair-check shape config uses."""
    for index, option in enumerate(options):
        if option == flag and index + 1 < len(options):
            return options[index + 1]
    return ""


def _derived_alias() -> str:
    """The alias, derived from `-g` in the pinned pasta options.

    `ingress.alias` is a function of `guarden.toml`'s `[network] pasta_options`
    rather than something measured: pasta maps the container's gateway onto the
    host's loopback, so the `-g` address is the one a consumer resolves the host
    at, and a set without it derives nothing.
    """
    return _option_value(_pinned_options(), "-g")


_OVERLAP_WARNED = False


def _warn_on_pinned_overlap() -> None:
    """A canary, not a refusal: the host's own routes against the pinned subnet.

    The pinned addressing is safe only while the host's own on-link routes do
    not overlap it. When one does, the host and every container disagree about
    what the range means, and the remedy is an operator's choice of another
    `-a`/`-g` range rather than a converge -- so this warns once and refuses
    nothing.
    """
    global _OVERLAP_WARNED
    if _OVERLAP_WARNED:
        return
    _OVERLAP_WARNED = True
    options = _pinned_options()
    address = _option_value(options, "-a")
    prefix = _option_value(options, "-n")
    if not address or not prefix:
        return
    try:
        pinned = ipaddress.ip_network(f"{address}/{prefix}", strict=False)
    except ValueError:
        return
    for line in h.run("ip", "-4", "route", "show").out.splitlines():
        fields = line.split()
        if "scope link" not in line or not fields or "/" not in fields[0]:
            continue
        try:
            route = ipaddress.ip_network(fields[0], strict=False)
        except ValueError:
            continue
        if route.overlaps(pinned):
            h.warn(
                f"the host's own route {route} is on-link and overlaps the pinned pasta "
                f"subnet {pinned}: choose another -a/-g range in [network] pasta_options"
            )
            return


def _alias_is_derived() -> bool:
    derived = _derived_alias()
    return bool(derived) and _alias() == derived


def _write_derived_alias() -> None:
    """Write the derived alias: one key, the `modules` lock, `0640` root:guarden.

    `guarden.toml` has three writers and two of them share a key, so the write
    re-reads under the lock rather than trusting what it saw before it (spec
    3.5). An empty derivation writes nothing: there is no address to record and
    the drift line stands.
    """
    derived = _derived_alias()
    if not derived:
        h.error("[network] pasta_options carries no -g value, so ingress.alias cannot "
                "be derived; the pinned set names the gateway the alias is")
        return
    with lock("modules"):
        gid = users.group_id(PROGRAM_GROUP)
        conf.write_file(
            h.config_path(),
            h.set_string_key(_read_text(h.config_path()), "ingress", "alias", derived),
            0o640,
            (0, gid),
        )
