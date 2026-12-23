"""Rendering a service's units and installing them, root-side.

`loom` renders and `weedr` installs (spec 5.3 step 11). The renderer is
unprivileged and writes only into `/var/lib/guarden/render/<service>/`; this
copies the result into the service's own quadlet directory and installs the
shared slice `roots` and `twig` read.

The renderer runs as `guarden` and never as root, including over a module's own
shipped source: this is about who runs the code that reads configuration,
and the mutator itself never runs a converter over anything.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path

from guarden import conf, errors, paths, registry, tool, unitsource, users
from guarden import overrides as overrides_mod

GUARDEN_USER = "guarden"
GUARDEN_GROUP = "guarden"
LOOM = paths.BIN / "loom"
SHARED_MODE = 0o750
SHARED_FILE_MODE = 0o640
SYSTEM_UNIT_MODE = 0o640
USER_UNIT_MODE = 0o644
ADMIN_DROPIN_MODE = 0o644
ADMIN_DIR_MODE = 0o755
LEGACY_ORDER_DROPIN = "10-guarden-order.conf"
LEGACY_ORDER_TARGET = "guarden-order.target"


def render_dir(service: str, escaped_ref: str | None = None) -> Path:
    base = paths.LIB / "render" / service
    return base / escaped_ref if escaped_ref else base


def unit_dir(service: str, escaped_ref: str | None = None) -> Path:
    home = paths.service_home(service)
    if escaped_ref:
        home = paths.instance_home(service, escaped_ref)
    return home / paths.QUADLET


def user_unit_dir(service: str, escaped_ref: str | None = None) -> Path:
    home = paths.service_home(service)
    if escaped_ref:
        home = paths.instance_home(service, escaped_ref)
    return home / ".config" / "systemd" / "user"


def _module_source(source: Path, service: str) -> bool:
    try:
        relative = source.resolve().relative_to(paths.MODULES.resolve())
    except (OSError, ValueError):
        return False
    if len(relative.parts) != 2 or relative.parts[1] != service:
        return False
    return (paths.MODULES / relative.parts[0] / "module.toml").is_file()


def module_source_hash(source: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        digest.update(path.relative_to(source).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _record_module_source(service: str, source: Path) -> None:
    digest = module_source_hash(source)
    with conf.lock("registry"):
        record = registry.load(service)
        if record is None or record.source_hash == digest:
            return
        record.source_hash = digest
        registry.save(record, (0, users.group_id(GUARDEN_GROUP)))


def render_units(source: Path, service: str, escaped_ref: str | None = None) -> Path:
    """Run `loom` as `guarden` and return the directory it rendered into.

    The out directory belongs to `guarden` and is emptied by the renderer: the
    mutator never writes into a tree the unprivileged renderer owns, and it
    cannot create it either — a directory root owns is a directory `guarden`
    cannot render into.

    A module's shipped source is root-owned in `/usr/lib/guarden/modules`, so
    the root-side render/install path converges the host paths that source
    names into the service's `[mounts] allow` before `loom` runs. This runs for
    every caller installing module units, not only `weedr module add`, so an
    upgraded module's new mount heals on the next render of an existing
    service. Repository-owned sources never take this path and remain subject
    to `check_mount_paths`.
    """
    if _module_source(source, service):
        for allowed in allow_mounts(source, service):
            sys.stdout.write(f"{service} may bind {allowed}\n")
    out = render_dir(service, escaped_ref)
    gid = users.group_id(GUARDEN_USER)
    uid = users.passwd_entries()[GUARDEN_USER][0]
    paths.LIB.mkdir(parents=True, exist_ok=True)
    staging = paths.LIB / "render"
    staging.mkdir(parents=True, exist_ok=True)
    conf.set_owner(staging, (uid, gid))
    os.chmod(staging, 0o770)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    conf.set_owner(out, (uid, gid))
    os.chmod(out, 0o700)

    argv = tool.runuser_as(
        GUARDEN_USER,
        str(LOOM),
        "render",
        str(source),
        "--service",
        service,
        "--out",
        str(out),
    )
    if escaped_ref:
        argv.extend(["--instance", escaped_ref])
    tool.run(argv, cwd="/tmp")
    if not out.is_dir():
        raise errors.GuardenError(
            f"{source} rendered nothing for {service}: {LOOM} wrote no units into {out}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return out


def host_mounts(source: Path) -> list[str]:
    """Every absolute host path the shipped unit source bind-mounts.

    Read from guarden's own file, so a module grants nothing by this: the paths
    are what its unit already names, and the renderer refuses anything outside
    the service's own volumes, `/etc/guarden` and this allow list (spec 6.3).
    The edge reads the directory `roots` writes, and that is the one mount it has.
    """
    out: list[str] = []
    if not source.is_dir():
        return out
    for path in sorted(source.rglob("*.container")):
        unit = unitsource.parse(path)
        for value in unit.get("Container", "Volume"):
            target = value.split(":")[0]
            if target.startswith("/") and target not in out:
                out.append(target)
    return sorted(out)


RETIRED_MOUNTS = {
    "cloudflared-production": ("/usr/lib/guarden/lib/guarden/tunnel_dns.py",),
}


def allow_mounts(source: Path, service: str) -> list[str]:
    """Record the source's own host paths in the service's root-owned allow list."""
    wanted = host_mounts(source)
    retired = set(RETIRED_MOUNTS.get(service, ()))
    if not wanted and not retired:
        return []
    with conf.lock("overrides"):
        granted = overrides_mod.load(service)
        pruned = [path for path in granted.mounts if path not in retired]
        missing = [
            path for path in wanted if path not in pruned and path not in granted.mounts
        ]
        if not missing and pruned == granted.mounts:
            return []
        granted.mounts = sorted([*pruned, *missing])
        overrides_mod.save(service, granted, (0, users.group_id(GUARDEN_GROUP)))
    return missing


def _converge(path: Path, owner: tuple[int, int], home: Path) -> bool:
    """One directory inside a service's home, converged to the tree's rule.

    The mode is `0700` and the owner is the service's own uid and gid. **The
    comparison is read from the host and not assumed**, so a directory that
    already holds the rule is not touched, and a repair can say what it
    actually changed instead of what it walked.

    **A LINK IS REFUSED, and neither the leaf nor anything above it is
    followed.** The service owns its home, so the service can plant a link
    there, and `conf.set_owner` and `os.chmod` both follow one by default: a
    service that replaced `home/.config` with a link to `/etc` would otherwise
    make this root-run call `chown` and `0700` `/etc/containers`, which is
    root-owned `0755` and read by every uid's podman generator (spec 2.1).

    **The test is the RESOLVED path against the home.** A leaf that is a link
    resolves elsewhere, and so does a leaf whose ANCESTOR is one — and the
    ancestor is the one that matters, because `home/.config` is where a
    service would put it. A path that resolves inside the home has no link on
    the way to it that leaves the tree.
    """
    if path.is_symlink():
        return False
    try:
        resolved = path.resolve()
        base = home.resolve()
        info = path.stat()
    except OSError:
        return False
    if resolved != base and base not in resolved.parents:
        return False
    if (info.st_uid, info.st_gid) == owner and (info.st_mode & 0o7777) == paths.TREE_MODE:
        return False
    try:
        conf.set_owner(path, owner)
        os.chmod(path, paths.TREE_MODE)
    except OSError as exc:
        raise errors.GuardenError(
            f"{path} could not be brought to the tree's own mode and owner: "
            f"{exc.strerror or exc}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from exc
    return True


def _chain_up(root: Path, home: Path) -> Iterator[Path]:
    """A directory and every level above it, up to the home and not past it.

    The chain is what the installer made: `conf.write_file`'s
    `mkdir(parents=True)` creates the leaf AND the levels above it, and every
    level it makes carries the mutator's umask and root's ownership. A repair
    that owned the leaf and left the levels above it root-owned inside a `0700`
    home would be the defect it exists to prevent, one level up.

    **The chain is built from the RESOLVED leaf and not from its spelling.**
    The leaf's name is a registry key, and a registry is a root-owned file an
    operator can edit by hand: a key naming `..` would otherwise make this
    walk step out of the home and `chown` `/var/lib/guarden` itself — which
    holds `registry/` and `creds/`. So the leaf is resolved first, and a leaf
    that does not resolve inside the home yields nothing at all.
    """
    try:
        leaf = root.resolve()
        base = home.resolve()
    except OSError:
        return
    if leaf != base and base not in leaf.parents:
        return
    parts = leaf.relative_to(base).parts
    for index in range(len(parts), 0, -1):
        yield base.joinpath(*parts[:index])


def own_directory(path: Path, owner: tuple[int, int], home: Path) -> None:
    """A directory inside a service's home, owned by that service's user.

    `conf.write_file` creates the parent with `mkdir(parents=True)` and
    nothing else, so a directory it creates is root-owned with the mutator's
    umask — and the mode depends on who invoked the mutator. That is wrong
    for a directory inside a service's home: the spec says nothing root-owned
    lives there, and the service cannot write its own quadlet tree without it.

    **Only a directory this call creates is touched.** The quadlet directory
    itself is made by `_make_tree` — `0700` to the service user, like the rest
    of the tree — and re-moding it here would be a second statement of that
    mode, and one that disagrees with the walk that owns it. What may be
    created here is a **missing parent directory a rendered file needs**;
    the call is also what refuses a parent reached through a link that
    resolves outside the home.

    The mode is `0700`, the tree's own mode, for a directory inside a
    directory only the service can enter.

    **Every directory this call creates is owned, and not only the leaf.** The
    leaf's own parent may be missing too — `home/.config/containers` is
    created by the same `mkdir` — and `mkdir(parents=True)` gives every level
    it makes the mutator's umask and root's ownership. A helper that owned
    the leaf and left the levels above it root-owned inside a `0700` home
    would be the defect it exists to prevent, one level up. So the chain is
    walked up to the first directory that already exists, and each level this
    call makes is created, owned and moded in turn.

    **A directory that already exists is left alone.** Not repaired and not
    re-moded: the walk that owns a service's tree is `_make_tree`'s, and a
    second statement of the same mode here would be two places to keep
    agreeing. **The repair of a directory an older guarden made wrong is
    `repair_unit_dirs`' and not this one** (ticket 334), and it is a separate
    call on purpose: this one runs on every install, where a root-run `chown`
    of a directory the SERVICE may have replaced with a link is an escalation
    waiting to happen, and the repair is a converged create's job.
    """
    base = home.resolve()
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if probe.is_symlink() or not probe.resolve().is_relative_to(base):
        raise errors.GuardenError(
            f"{path} resolves outside {home}, so no directory on the way to it is "
            f"created or owned",
            errors.HOST_NOT_AS_ASSUMED,
        )
    missing: list[Path] = []
    probe = path
    while not probe.exists():
        missing.append(probe)
        probe = probe.parent
    for directory in reversed(missing):
        directory.mkdir(parents=True, exist_ok=True)
        if directory.is_symlink() or not directory.resolve().is_relative_to(base):
            raise errors.GuardenError(
                f"{directory} is a link or resolves outside {home}, so it is not owned",
                errors.HOST_NOT_AS_ASSUMED,
            )
        conf.set_owner(directory, owner)
        os.chmod(directory, paths.TREE_MODE)


def owner_of(record) -> tuple[int, int]:
    """The uid and gid a service's TREE carries.

    **The pair the tree walk uses, and not the pair the installer writes
    files with.** `service._make_tree` owns the tree with the service user's
    PRIMARY gid — the one in the host's own passwd database — and the repair
    is about the tree, so the repair asks the same database.

    **And the installer asks the same one.** The installer used to build its
    pair from `users.group_id(service)`, which is the service's own GROUP gid
    where the host created one — a different number from the primary gid on a
    host where `useradd` made a group with another gid. Two writers disagreeing
    about who owns a directory is the drift this ticket exists to close, and it
    showed up as a repair that "repaired" the same directory on every deploy:
    the install chowned it one way and the repair chowned it back. So the
    installer asks the passwd database too, and the two answers are one.

    **The uid comes from the RECORD and not from the passwd database:** the
    record is what the service was created with, and a uid the host has since
    reused is the host's problem and not this repair's.

    **A service user the host no longer has is a refusal and not a guess.** The
    gid is a property of the system, and a gid invented from the uid is a
    number nobody assigned — so the pair is refused with the service named
    (spec 1.2: exit `1`, the host is not in the state the request assumed).
    """
    entries = users.passwd_entries()
    entry = entries.get(record.service)
    if entry is None:
        raise errors.GuardenError(
            f"{record.service} has no passwd entry on this host, so the owner of its "
            f"tree is not knowable and nothing can be repaired in it",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return (record.uid, entry[1])


def _inside(candidate: Path, root: Path) -> bool:
    """Whether a path is inside a root, by its resolved parts.

    **The check is on the RESOLVED path and not on the spelling**, because the
    spelling is what an attacker controls: a registry key is a root-owned
    file's content, and a key naming `..` or an absolute path would resolve
    outside the tree it is supposed to be in. A path that does not resolve is
    answered "not inside" — the repair is a correction and never a guess.
    """
    try:
        resolved = candidate.resolve()
        base = root.resolve()
    except OSError:
        return False
    return resolved == base or base in resolved.parents


def repair_unit_dirs(
    service: str, owner: tuple[int, int], refs: list[str]
) -> list[Path]:
    """The unit directories of a service and of every instance it holds,
    converged to the tree's rule (ticket 334).

    **What is repaired is the unit directories: the service's own and every
    instance's.** Those are the directories the INSTALLER made — the quadlet
    directory, the levels above it, and the drop-in directory under it — and
    it made them by `conf.write_file`'s `mkdir(parents=True)`, so they carry
    the mutator's umask and root's ownership. Every other directory in the
    tree was made by `_make_tree`'s walk, which owns it, and the walk runs on
    every create that is not converged.

    **The FILES are not repaired, and that is deliberate.** A unit file's mode
    is ticket 320's question — two writers disagree about it and suites pin
    the answer it has not yet been given. A repair that re-moded the files
    would settle that question by side effect, and this is not that ticket.

    **Every path is checked to be inside the service's own home.** The
    instance's directory name is a registry key, and a registry is a
    root-owned file whose content an operator can edit by hand: a key naming
    `..` would otherwise make this repair `chmod` and `chown` a directory
    outside the tree it belongs to. The check is on the resolved path, so a
    link is answered by where it lands and not by where it points.

    Returns the directories it changed, so a caller can say what it repaired.
    """
    home = paths.service_home(service)
    roots = [unit_dir(service)]
    roots += [unit_dir(service, ref) for ref in refs]
    changed: list[Path] = []
    for root in roots:
        if not root.is_dir() or not _inside(root, home):
            continue
        for path in _chain_up(root, home):
            if _inside(path, home) and _converge(path, owner, home):
                changed.append(path)
        for pattern in ("*.container.d", "*.pod.d"):
            for path in sorted(root.glob(pattern)):
                if path.is_dir() and _inside(path, home) and _converge(path, owner, home):
                    changed.append(path)
    return changed


def drop_legacy_order(service: str, refs: list[str]) -> list[Path]:
    """The start-order mechanism's leftovers, removed where a reconcile finds them.

    They are inert guarden-owned files naming units nothing installs any
    more, and leaving them would keep claiming a dependency that never
    resolved. A link the service planted is not followed out of its home.
    The now-empty drop-in directories are left in place for
    `repair_unit_dirs` to own.
    """
    home = paths.service_home(service)
    roots = [unit_dir(service)]
    roots += [unit_dir(service, ref) for ref in refs]
    removed: list[Path] = []
    for root in roots:
        if not root.is_dir() or not _inside(root, home):
            continue
        for directory in sorted(root.glob("*.container.d")):
            if directory.is_symlink() or not _inside(directory, home):
                continue
            path = directory / LEGACY_ORDER_DROPIN
            if path.is_file():
                path.unlink(missing_ok=True)
                removed.append(path)
    target = paths.PREFIX / "etc" / "systemd" / "system" / LEGACY_ORDER_TARGET
    if target.is_symlink() or target.exists():
        target.unlink(missing_ok=True)
        removed.append(target)
    return removed


def install(source: Path, service: str, escaped_ref: str | None = None) -> list[str]:
    """Render, then copy into place: units and the shared slice."""
    out = render_units(source, service, escaped_ref)
    record = registry.load(service)
    if record is None:
        raise errors.GuardenError(
            f"{service} has no registry entry, so there is nothing to install units into",
            errors.HOST_NOT_AS_ASSUMED,
        )
    owner = owner_of(record)
    written: list[str] = []
    rendered_container_names = {
        path.name
        for path in _files(out / "units")
        if path.name.endswith(".container")
    }

    for path in sorted(_files(out / "units")):
        relative = path.relative_to(out / "units")
        body = path.read_text(encoding="utf-8")
        target = unit_dir(service, escaped_ref) / relative
        own_directory(target.parent, owner, paths.service_home(service))
        conf.write_file(target, body, paths.TREE_MODE, owner)
        written.append(str(target))
        entry = search_entry(relative, escaped_ref)
        if entry is not None:
            mirror = unit_dir(service) / entry
            own_directory(mirror.parent, owner, paths.service_home(service))
            conf.write_file(mirror, body, paths.TREE_MODE, owner)
            written.append(str(mirror))

    user_units = out / "systemd"
    rendered_user_units = (
        {path.relative_to(user_units) for path in _files(user_units)}
        if user_units.is_dir()
        else set()
    )
    user_directory = user_unit_dir(service, escaped_ref)
    for relative in sorted(rendered_user_units):
        path = user_units / relative
        target = user_directory / relative
        own_directory(target.parent, owner, paths.service_home(service))
        conf.write_file(
            target,
            path.read_text(encoding="utf-8"),
            USER_UNIT_MODE,
            owner,
        )
        written.append(str(target))
    if user_directory.is_dir():
        for path in sorted(user_directory.iterdir()):
            if (
                path.is_file()
                and path.suffix in (".path", ".service")
                and path.relative_to(user_directory) not in rendered_user_units
            ):
                path.unlink()

    written += _config_files(out, service, owner)
    drop_legacy_order(service, sorted(record.instances))

    _install_admin_dropins(out, service, escaped_ref, written)
    if _module_source(source, service):
        _sweep_stale_module_units(
            source,
            service,
            escaped_ref,
            record,
            out,
            rendered_container_names,
            written,
        )

    shared = out / "shared"
    if shared.is_dir():
        gid = users.group_id(GUARDEN_GROUP)
        service_dir = paths.SHARED / service
        directories = [service_dir]
        if escaped_ref:
            directories.append(service_dir / "instances")
            directories.append(service_dir / "instances" / escaped_ref)
        for directory in directories:
            directory.mkdir(parents=True, exist_ok=True)
            conf.set_owner(directory, (0, gid))
            os.chmod(directory, SHARED_MODE)
        target_dir = directories[-1]
        for path in sorted(_files(shared)):
            target = target_dir / path.relative_to(shared)
            conf.write_file(target, path.read_text(encoding="utf-8"), SHARED_FILE_MODE,
                            (0, gid))
            written.append(str(target))

    if _module_source(source, service):
        _record_module_source(service, source)
    reload_system()
    return written


def _is_current_instance_mirror(stem: str, record) -> bool:
    return any(_is_instance_entry(stem, ref) for ref in record.instances)


def _systemctl_user(service: str, *argv: str):
    return tool.call(["systemctl", "--user", "--machine", f"{service}@", *argv])


def _stop_stale_unit(service: str, unit: str) -> bool:
    result = _systemctl_user(service, "is-active", unit)
    was_active = result.ok and result.stdout.strip() == "active"
    stop = _systemctl_user(service, "stop", unit)
    if stop.ok or stop.returncode == 5:
        return was_active
    stderr = stop.stderr.strip()
    if stop.returncode == 1 and "Transport endpoint is not connected" in stderr:
        return was_active
    detail = errors.oneline(stderr or stop.stdout.strip())
    raise errors.GuardenError(
        f"{service}: systemctl stop of the stale unit {unit} exited {stop.returncode}"
        + (f": {detail}" if detail else ""),
        errors.HOST_NOT_AS_ASSUMED,
    )


def _stale_container_name(path: Path, service: str, stem: str) -> str:
    try:
        parsed = unitsource.parse(path)
        named = parsed.one("Container", "ContainerName")
    except errors.GuardenError:
        named = ""
    return named or f"{service}-{stem}"


def _remove_guarden_dropin(directory: Path) -> None:
    if directory.is_symlink() or not directory.is_dir():
        return
    keepid = directory / paths.KEEPID_DROPIN
    if keepid.is_file() or keepid.is_symlink():
        keepid.unlink()
    try:
        if not any(directory.iterdir()):
            directory.rmdir()
    except OSError:
        pass


def _sweep_stale_module_units(
    source: Path,
    service: str,
    escaped_ref: str | None,
    record,
    out: Path,
    rendered_container_names: set[str],
    written: list[str],
) -> None:
    del out
    source_quadlet = source / ".guarden" / "quadlet"
    current_source = (
        {path.name for path in source_quadlet.glob("*.container")}
        if source_quadlet.is_dir()
        else set()
    )
    current_source_stems = {name[: -len(".container")] for name in current_source}
    target_dir = unit_dir(service, escaped_ref)
    service_dir = unit_dir(service)
    expected_mirrors = {
        f"{entry_stem(stem, ref)}.container"
        for stem in current_source_stems
        for ref in record.instances
    }
    stale_entries: list[tuple[Path, str]] = []

    if target_dir.is_dir():
        for path in sorted(target_dir.glob("*.container")):
            if path.name in rendered_container_names or path.is_symlink() or not path.is_file():
                continue
            local_stem = path.name[: -len(".container")]
            if escaped_ref is None:
                if path.name in expected_mirrors or path.name in current_source:
                    continue
                stale_entries.append((path, local_stem))
            else:
                if path.name in current_source:
                    continue
                systemd_stem = entry_stem(local_stem, escaped_ref)
                stale_entries.append((path, systemd_stem))
                mirror = service_dir / f"{systemd_stem}.container"
                if mirror.is_file() and not mirror.is_symlink():
                    stale_entries.append((mirror, systemd_stem))

    if escaped_ref is not None and service_dir.is_dir():
        current_mirrors = {
            f"{entry_stem(stem, escaped_ref)}.container" for stem in current_source_stems
        }
        for path in sorted(service_dir.glob("*.container")):
            if path.is_symlink() or not path.is_file():
                continue
            stem = path.name[: -len(".container")]
            if not _is_instance_entry(stem, escaped_ref):
                continue
            if path.name in rendered_container_names or path.name in current_mirrors:
                continue
            stale_entries.append((path, stem))

    stale_homes = [paths.service_home(service)]
    if escaped_ref:
        stale_homes.insert(0, paths.instance_home(service, escaped_ref))
    for home in stale_homes:
        quadlet = home / ".guarden" / "quadlet"
        if not quadlet.is_dir():
            continue
        for path in sorted(quadlet.glob("*.container")):
            if not path.is_file() or path.is_symlink() or path.name in current_source:
                continue
            local_stem = path.name[: -len(".container")]
            systemd_stem = (
                entry_stem(local_stem, escaped_ref) if escaped_ref else local_stem
            )
            stale_entries.append((path, systemd_stem))

    if not stale_entries:
        return

    unique_paths: dict[Path, str] = {}
    for path, systemd_stem in stale_entries:
        unique_paths.setdefault(path, systemd_stem)
    stale_stems = list(dict.fromkeys(unique_paths.values()))
    container_names = list(
        dict.fromkeys(
            _stale_container_name(path, service, systemd_stem)
            for path, systemd_stem in unique_paths.items()
        )
    )

    rendered_stems = [
        entry_stem(name[: -len(".container")], escaped_ref)
        for name in sorted(rendered_container_names)
    ]
    active_units: list[str] = []
    for unit_stem in rendered_stems:
        unit_name = f"{unit_stem}.service"
        state = _systemctl_user(service, "is-active", unit_name)
        if state.ok and state.stdout.strip() == "active" and unit_name not in active_units:
            active_units.append(unit_name)

    for unit_stem in stale_stems:
        _stop_stale_unit(service, f"{unit_stem}.service")

    for path in unique_paths:
        if path.is_symlink() or path.exists():
            path.unlink()
            written.append(f"removed {path}")

    wants_dirs = [user_unit_dir(service)]
    if escaped_ref:
        wants_dirs.append(user_unit_dir(service, escaped_ref))
    for wants_dir in wants_dirs:
        wants = wants_dir / "default.target.wants"
        if not wants.is_dir():
            continue
        for stem in stale_stems:
            for name in (f"{stem}.service", stem):
                link = wants / name
                if link.is_symlink() or link.is_file():
                    link.unlink()
                    written.append(f"removed {link}")

    if record.uid:
        for stem in stale_stems:
            for directory in (
                paths.admin_dropin_dir(record.uid, stem),
                paths.admin_pod_dropin_dir(record.uid, stem),
            ):
                _remove_guarden_dropin(directory)
    stale_dropin_names = {
        f"{stem}{kind}"
        for stem in stale_stems
        for kind in (".container.d", ".pod.d")
    }
    for parent in (target_dir, service_dir):
        if parent.is_dir():
            for directory in sorted(parent.iterdir()):
                if directory.name in stale_dropin_names:
                    _remove_guarden_dropin(directory)

    reload_result = _systemctl_user(service, "daemon-reload")
    if not reload_result.ok:
        detail = errors.oneline(reload_result.stderr.strip() or reload_result.stdout.strip())
        raise errors.GuardenError(
            f"{service}: systemctl --user --machine {service}@ daemon-reload failed after "
            f"removing stale units: {detail or reload_result.returncode}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    for stem in stale_stems:
        unit_name = f"{stem}.service"
        state = _systemctl_user(
            service, "show", unit_name, "--property=LoadState", "--value"
        )
        if not state.ok or state.stdout.strip() != "not-found":
            detail = errors.oneline(state.stderr.strip() or state.stdout.strip())
            raise errors.GuardenError(
                f"{service}: the stale unit {unit_name} is still known to the user manager "
                f"after daemon-reload: {detail or state.stdout.strip() or state.returncode}",
                errors.HOST_NOT_AS_ASSUMED,
            )

    for container_name in container_names:
        ps = tool.call(
            tool.runuser_as(service, "podman", "ps", "-a", "--format", "{{.Names}}"),
            cwd=paths.service_home(service),
        )
        if not ps.ok:
            detail = errors.oneline(ps.stderr.strip() or ps.stdout.strip())
            raise errors.GuardenError(
                f"{service}: podman could not verify that stale container {container_name} "
                f"is gone: {detail or ps.returncode}",
                errors.HOST_NOT_AS_ASSUMED,
            )
        names = {line.strip() for line in ps.stdout.splitlines() if line.strip()}
        if container_name in names:
            tool.call(
                tool.runuser_as(service, "podman", "rm", "-f", container_name),
                cwd=paths.service_home(service),
            )
            again = tool.call(
                tool.runuser_as(service, "podman", "ps", "-a", "--format", "{{.Names}}"),
                cwd=paths.service_home(service),
            )
            remaining = {line.strip() for line in again.stdout.splitlines() if line.strip()}
            if not again.ok or container_name in remaining:
                detail = errors.oneline(again.stderr.strip() or again.stdout.strip())
                raise errors.GuardenError(
                    f"{service}: stale container {container_name} is still present after "
                    f"podman rm -f" + (f": {detail}" if detail else ""),
                    errors.HOST_NOT_AS_ASSUMED,
                )

    for unit_name in active_units:
        result = _systemctl_user(service, "restart", unit_name)
        if not result.ok:
            detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
            raise errors.GuardenError(
                f"{service}: restarting {unit_name} after removing the stale sidecar failed: "
                f"{detail or result.returncode}",
                errors.HOST_NOT_AS_ASSUMED,
            )

QUADLET_KINDS = (".container.d", ".container", ".pod.d", ".pod")


def _install_admin_dropins(
    out: Path, service: str, escaped_ref: str | None, written: list[str]
) -> None:
    """Guarden's own drop-in, into podman's uid-scoped search path.

    **One file, one writer, one place.** The render's `admin/` directory
    holds `50-guarden-keepid.conf` and nothing else, and this writes it into
    `/etc/containers/systemd/users/<uid>/<unit>.container.d/` — the
    directory the generator reads for a unit whose base file lives in the
    service's home (measured, `probe-quadlet-dropins.md` row 8).

    **The admin's own `90-admin.conf` in that directory is never written and
    never deleted.** It is the human's file, and the alphabetical order is
    what makes it win: `50-` merges before `90-`, and the last value of a
    scalar key is the effective one. This function writes one named file and
    touches nothing else in the directory — it does not clear the directory,
    and it does not remove a file it did not write.

    **The instance's own unit is a separate file.** An instance's units are
    given an entry in the service's own quadlet directory named
    `<unit>-<escaped-ref>` (`entry_stem`), and the generator reads THAT
    name — so the instance's drop-in is named for the entry, not for the
    unit's own stem. A drop-in written under the plain stem would sit in a
    directory the generator never reads for an instance.

    The mode is `0644` and the owner root, because the generator reads this
    path as the service user and a root-owned `0600` file there yields no
    generated unit at all (measured: `probe-quadlet-dropins.md` row 10).
    """
    admin = out / "admin"
    record = registry.load(service)
    if record is None or not record.uid:
        return
    rendered = {
        path.name[: -len(".container")] for path in sorted(_files(out / "units"))
        if path.name.endswith(".container")
    }
    rendered_pods = {
        path.name[: -len(".pod")] for path in sorted(_files(out / "units"))
        if path.name.endswith(".pod")
    }
    pinned = {
        path.relative_to(admin).parts[0][: -len(".container.d")]
        for path in sorted(_files(admin))
        if path.relative_to(admin).parts[0].endswith(".container.d")
    }
    pinned_pods = {
        path.relative_to(admin).parts[0][: -len(".pod.d")]
        for path in sorted(_files(admin))
        if path.relative_to(admin).parts[0].endswith(".pod.d")
    }
    for parent in paths.admin_parents():
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, ADMIN_DIR_MODE)
    for path in sorted(_files(admin)):
        relative = path.relative_to(admin)
        stem = relative.parts[0]
        if stem.endswith(".container.d"):
            unit = stem[: -len(".container.d")]
            if escaped_ref:
                unit = entry_stem(unit, escaped_ref)
            directory = paths.admin_dropin_dir(record.uid, unit)
        elif stem.endswith(".pod.d"):
            unit = stem[: -len(".pod.d")]
            if escaped_ref:
                unit = entry_stem(unit, escaped_ref)
            directory = paths.admin_pod_dropin_dir(record.uid, unit)
        else:
            continue
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, ADMIN_DIR_MODE)
        target = directory / path.name
        conf.write_file(target, path.read_text(encoding="utf-8"), ADMIN_DROPIN_MODE)
        written.append(str(target))
    _drop_stale_admin_dropins(record.uid, rendered, escaped_ref, pinned, ".container")
    _drop_stale_admin_dropins(record.uid, rendered_pods, escaped_ref, pinned_pods, ".pod")


def _drop_stale_admin_dropins(
    uid: int,
    rendered: set[str],
    escaped_ref: str | None,
    pinned: set[str],
    kind: str = ".container",
) -> None:
    """Guarden's own file, gone for a unit the render gives no pin to.

    **A stale pin is worse than a missing one.** The record answers a unit
    with no pair — the image changed, or the record was edited to say the
    image declares no user — and the render then produces no drop-in for it.
    The file left behind would still carry a `UserNS=` line, the generator
    would still merge it, and the mapping it names would still be in force:
    the container would run under a pin the record no longer claims.

    So the file guarden owns is removed for every unit THIS render produced
    and gave **no** drop-in to. `pinned` is the set this render DID write, and
    a unit in it is left alone — which is what keeps this from deleting the
    file that was written a moment ago.

    The removal is narrow on purpose: another unit's directory — the
    service's own `<unit>.container.d` beside an instance's
    `<unit>-<ref>.container.d` — is not this render's business, and neither
    is the admin's own file, which is never touched at all.
    """
    root = paths.ADMIN_UNITS / str(uid)
    if not root.is_dir():
        return
    for stem in sorted(rendered - pinned):
        unit = entry_stem(stem, escaped_ref)
        directory = (
            paths.admin_pod_dropin_dir(uid, unit)
            if kind == ".pod"
            else paths.admin_dropin_dir(uid, unit)
        )
        stale = directory / paths.KEEPID_DROPIN
        if stale.is_file():
            stale.unlink()


def entry_stem(unit: str, escaped_ref: str | None) -> str:
    """The unit name podman's generator makes from an instance's unit — the
    ONE statement of that rule.

    An instance's units live in the instance's own quadlet directory (spec 2),
    which is a subdirectory of the service's home — and the generator reads
    `$XDG_CONFIG_HOME/containers/systemd` and the uid-scoped system paths and
    nothing below them (podman-systemd.unit(5)), so a declaration only there is
    a declaration systemd never makes: `systemctl start` answers
    "Unit <name> not found" (measured, ticket 295). So the instance's units are
    ALSO given an entry in the service's own quadlet directory, named after the
    unit and the instance's escaped ref — the same escaped form that names the
    instance's directory, its registry key and its deploy lock (spec 5.2) — and
    every reader and writer of that name goes through THIS function: install
    writes it, `weedr service start`/`stop` translate to it, and
    `drop_instance_entries` derives what to delete from it. Three expressions
    of one rule would be three things to keep agreeing, and the disagreement
    would surface as a start that fails silently in one direction.

    The unit itself when there is no instance: nothing is suffixed, and
    `search_entry` (which decides whether there is a second file to write at
    all) is the one caller that asks that separately.
    """
    if not escaped_ref:
        return unit
    return f"{unit}-{escaped_ref}"


def _is_instance_entry(unit: str, escaped_ref: str) -> bool:
    """Whether a unit name in the admin search path is THIS instance's.

    An instance's drop-in directory is named after the ENTRY STEM, so it is
    `<unit>-<escaped-ref>.container.d` — the service's own is
    `<unit>.container.d`, and another instance's is `<unit>-<other-ref>
    .container.d`. The question is therefore "does this name carry THIS
    instance's ref suffix?", which the suffix answers.

    The comparison this replaces asked the opposite question — "is this name
    the BASE unit?" — and `entry_stem` answers that with "no" for every
    instance, because it appends the ref to the name it is given. So the guard
    skipped every directory and the instance's own drop-in survived the
    instance (spec 5.3: an instance that is removed takes its own directory
    with it).

    The suffix is compared against the END of the name and the base unit must
    be non-empty, so a unit literally named `-<ref>` is not this instance's
    entry: there is no unit before the suffix.
    """
    if not escaped_ref:
        return False
    suffix = f"-{escaped_ref}"
    if not unit.endswith(suffix):
        return False
    return len(unit) > len(suffix)


def search_entry(relative: Path, escaped_ref: str | None) -> Path | None:
    """The same unit where podman's generator reads it, for an instance —
    built on `entry_stem`, the rule's one home.

    `None` for anything that is not a quadlet source: `guarden.env` is read by
    the path the unit carries, not found by search, and a ref is always present
    here or there is no instance at all.
    """
    if not escaped_ref:
        return None
    head = relative.parts[0]
    for kind in QUADLET_KINDS:
        if head.endswith(kind):
            stem = entry_stem(head[: -len(kind)], escaped_ref)
            return Path(f"{stem}{kind}", *relative.parts[1:])
    return None


def drop_instance_entries(service: str, escaped_ref: str) -> None:
    """Every search-path entry one instance's units were given, gone with it.

    Called from the one path that forgets an instance (spec 5.3), so a dropped
    preview does not leave a declaration behind for a container whose volumes,
    publications and registry entry are all gone — the generator would keep
    making a unit out of it.

    The entries are **derived from the instance's own quadlet directory**
    through `entry_stem` rather than matched by suffix in the shared directory:
    a suffix match is a second expression of the naming rule, and two
    expressions are two things that can drift (review finding 5). The caller
    therefore runs this while the instance's directory still exists.
    """
    own = unit_dir(service, escaped_ref)
    directory = unit_dir(service)
    if not own.is_dir() or not directory.is_dir():
        return
    for path in sorted(own.iterdir()):
        for kind in QUADLET_KINDS:
            if not path.name.endswith(kind):
                continue
            stem = entry_stem(path.name[: -len(kind)], escaped_ref)
            target = directory / f"{stem}{kind}"
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
            break
    _drop_instance_admin_dropins(service, escaped_ref)


def _drop_instance_admin_dropins(service: str, escaped_ref: str) -> None:
    """An instance's keep-id drop-in, gone with the instance.

    **An instance OWNS its drop-in directory, and the service's own is a
    different one.** The instance's units are given an entry in the service's
    own quadlet directory named `<unit>-<escaped-ref>`, and the generator
    reads that name — so the instance's drop-in lives in
    `<unit>-<escaped-ref>.container.d/` beside the service's own
    `<unit>.container.d/`, and the two are separate directories with
    separate pins. Two instances of one service therefore have two pins, and
    neither lands in the other's.

    So an instance that goes takes its own directory with it. **The admin's
    own file in it is left alone**, by the same rule the service's removal
    follows: guarden takes the file it wrote and nothing else. The instance's
    directory is only removed when the admin left nothing in it.
    """
    record = registry.load(service)
    if record is None or not record.uid:
        return
    root = paths.ADMIN_UNITS / str(record.uid)
    if not root.is_dir():
        return
    for path in sorted(root.iterdir()):
        if not path.is_dir() or not path.name.endswith((".container.d", ".pod.d")):
            continue
        unit = path.name
        for kind in (".container.d", ".pod.d"):
            if unit.endswith(kind):
                unit = unit[: -len(kind)]
                break
        if not _is_instance_entry(unit, escaped_ref):
            continue
        for dropin in sorted(path.iterdir()):
            if dropin.is_file() and dropin.name == paths.KEEPID_DROPIN:
                dropin.unlink()
        if not any(path.iterdir()):
            shutil.rmtree(path, ignore_errors=True)


def _files(directory: Path) -> list[Path]:
    return [path for path in sorted(directory.rglob("*")) if path.is_file()] if (
        directory.is_dir()
    ) else []


def _config_files(out: Path, service: str, owner: tuple[int, int]) -> list[str]:
    """The rendered config files, into the service home at each target's own path.

    The home is a mirror of the container's filesystem at the paths the service
    needs configured, so the unit source's bind mount is `<home>/<target>:<target>`
    and reads the same on every track. The file is the service user's own — a
    root-owned file inside a service's home is the one thing spec 2 forbids — and
    so is every directory its path needs.
    """
    source = out / "config"
    if not source.is_dir():
        return []
    home = paths.service_home(service)
    written: list[str] = []
    for path in sorted(_files(source)):
        target = home / path.relative_to(source)
        if not target.is_relative_to(home):
            raise errors.GuardenError(
                f"the rendered config file {target} is outside the service home {home}, "
                f"so it is refused rather than written"
            )
        _config_dirs(target, home, owner)
        conf.write_file(target, path.read_text(encoding="utf-8"), SYSTEM_UNIT_MODE, owner)
        written.append(str(target))
    return written


def _config_dirs(target: Path, home: Path, owner: tuple[int, int]) -> None:
    """The directories a config file's target needs, as the service user's own."""
    made: list[Path] = []
    directory = target.parent
    while directory != home and directory.is_relative_to(home):
        if not directory.exists():
            made.append(directory)
        directory = directory.parent
    for directory in made:
        directory.mkdir(parents=True, exist_ok=True)
        conf.set_owner(directory, owner)
        os.chmod(directory, paths.TREE_MODE)


def reload_system() -> None:
    result = tool.call(["systemctl", "daemon-reload"])
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        raise errors.GuardenError(
            f"systemctl daemon-reload did not succeed after writing units, so they are on disk "
            f"and unknown to systemd: {detail}",
            errors.HOST_NOT_AS_ASSUMED,
        )


def report(written: list[str]) -> None:
    for path in written:
        sys.stdout.write(f"installed {path}\n")