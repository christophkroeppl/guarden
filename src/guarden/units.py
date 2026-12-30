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
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from guarden import conf, errors, paths, registry, servicetree, tool, unitsource, users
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


def _record_source_hash(
    service: str, escaped_ref: str | None, digest: str | None, ingest: str | None = None
) -> None:
    """A hash is recorded only while no other ingest has begun: the home holds the files
    of the one that began last."""
    with conf.lock(f"record-{service}"):
        record = registry.load(service)
        held = record.deployment(escaped_ref) if record is not None else None
        if held is None or held.source_hash == digest or (digest and held.ingest != ingest):
            return
        held.source_hash = digest
        registry.save(record, (0, users.group_id(GUARDEN_GROUP)))


def render_units(
    source: Path,
    service: str,
    escaped_ref: str | None = None,
    unsaved: registry.Registry | None = None,
) -> Path:
    """Run `loom` as `guarden` and return the directory it rendered into.

    The out directory belongs to `guarden` and is emptied by the renderer: the
    mutator never writes into a tree the unprivileged renderer owns, and it
    cannot create it either — a directory root owns is a directory `guarden`
    cannot render into. `unsaved` is the record to render with in place of the
    registry's: what an ingest would save, for a check that saves nothing.
    """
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
    document = None
    if unsaved is not None:
        argv.append("--record-from-stdin")
        document = conf.toml_dumps(unsaved.to_document())
    result = tool.call(argv, cwd="/tmp", stdin=document)
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        raise errors.GuardenError(
            f"rendering {service}: loom exited {result.returncode}"
            + (f": {detail}" if detail else ""),
            errors.REJECTED_INPUT
            if result.returncode == errors.REJECTED_INPUT
            else errors.HOST_NOT_AS_ASSUMED,
        )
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
        wanted_set = set(wanted)
        pruned = [
            path for path in granted.mounts if path not in retired or path in wanted_set
        ]
        missing = [
            path for path in wanted if path not in pruned
        ]
        next_mounts = sorted([*pruned, *missing])
        if not missing and next_mounts == granted.mounts:
            return []
        granted.mounts = next_mounts
        overrides_mod.save(service, granted, (0, users.group_id(GUARDEN_GROUP)))
    return missing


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


def _unit_dirs(service: str, refs: list[str]) -> list[Path]:
    """The unit directories of a service and its instances that are inside its home.

    An instance's directory name is a registry key, and a registry is a file an
    operator can edit by hand, so a key can be an absolute path or climb with `..`.
    """
    home = paths.service_home(service)
    roots = [unit_dir(service), *(unit_dir(service, ref) for ref in refs)]
    return [root for root in roots if home in root.parents and ".." not in root.parts]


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
    is ticket 320's question — two writers disagree about it. A repair that
    re-moded the files would settle that question by side effect, and this is not that ticket.

    **A path that climbs out of the tree is passed over, and a planted link is
    refused** (`servicetree`).

    Returns the directories it changed, so a caller can say what it repaired.
    """
    home = paths.service_home(service)
    changed: list[Path] = []
    for root in _unit_dirs(service, refs):
        if not servicetree.is_directory(root):
            continue
        chain = [root, *root.parents]
        dropins = [
            root / name
            for name in servicetree.names(root)
            if name.endswith((".container.d", ".pod.d"))
        ]
        for path in [*chain[: chain.index(home)], *dropins]:
            if servicetree.is_directory(path) and servicetree.own(
                path, owner, paths.TREE_MODE
            ):
                changed.append(path)
    return changed


def drop_legacy_order(service: str, refs: list[str]) -> list[Path]:
    """The start-order mechanism's leftovers, removed where a reconcile finds them.

    They are inert guarden-owned files naming units nothing installs any
    more, and leaving them would keep claiming a dependency that never
    resolved. A link the service planted is passed over, because a service's
    removal comes through here. The now-empty drop-in directories are left in
    place for `repair_unit_dirs` to own.
    """
    removed: list[Path] = []
    for root in _unit_dirs(service, refs):
        with suppress(servicetree.Refused):
            for name in servicetree.names(root):
                path = root / name / LEGACY_ORDER_DROPIN
                if name.endswith(".container.d"):
                    with suppress(servicetree.Refused):
                        if servicetree.remove(path):
                            removed.append(path)
    target = paths.PREFIX / "etc" / "systemd" / "system" / LEGACY_ORDER_TARGET
    if target.is_symlink() or target.exists():
        target.unlink(missing_ok=True)
        removed.append(target)
    return removed


def install(
    source: Path,
    service: str,
    escaped_ref: str | None = None,
    source_hash: str | None = None,
    ingest: str | None = None,
    stop: Callable[[Collection[Path]], None] | None = None,
) -> list[str]:
    """Render and install. `stop` is a deploy's: it gets the unit files that are about to
    go and stops the units. It runs when every file is written and before the install is
    recorded as done, so an install that fails has stopped nothing, and one that is cut
    off is not taken for a finished one."""
    with conf.lock(f"render-{service}"):
        return _install(source, service, escaped_ref, source_hash, ingest, stop)


def _refuse_collisions(
    service: str,
    escaped_ref: str | None,
    record,
    rendered_container_names: set[str],
    rendered_pod_names: set[str],
) -> None:
    service_dir = unit_dir(service)
    for suffix, rendered in (
        (".container", rendered_container_names),
        (".pod", rendered_pod_names),
    ):
        rendered_stems = {name[: -len(suffix)] for name in rendered}
        owners: dict[str, str] = {}
        for ref in record.instances:
            if ref == escaped_ref:
                continue
            directory = unit_dir(service, ref)
            if paths.service_home(service) not in directory.parents or ".." in directory.parts:
                continue
            for stem in _unit_entry_stems(directory, suffix, service):
                owners[entry_stem(stem, ref)] = f"preview {ref}'s unit {stem}{suffix}"
        if escaped_ref:
            own_previous = {
                entry_stem(stem, escaped_ref)
                for stem in _unit_entry_stems(
                    unit_dir(service, escaped_ref), suffix, service
                )
            }
            for stem in _unit_entry_stems(service_dir, suffix, service):
                if stem not in owners and stem not in own_previous:
                    owners[stem] = f"the base service's unit {stem}{suffix}"
            for stem in sorted(rendered_stems):
                entry = entry_stem(stem, escaped_ref)
                if entry in owners:
                    raise errors.GuardenError(
                        f"{service}: preview {escaped_ref}'s unit {stem}{suffix} and "
                        f"{owners[entry]} both use the entry name {entry}{suffix}; "
                        f"rename one of them",
                        errors.REJECTED_INPUT,
                    )
        else:
            for stem in sorted(rendered_stems):
                if stem in owners:
                    raise errors.GuardenError(
                        f"{service}: the base unit {stem}{suffix} collides with "
                        f"{owners[stem]}, both named {stem}{suffix}; rename one of them",
                        errors.REJECTED_INPUT,
                    )


def _install(
    source: Path,
    service: str,
    escaped_ref: str | None,
    source_hash: str | None,
    ingest: str | None,
    stop: Callable[[Collection[Path]], None] | None,
) -> list[str]:
    """Render and install. What a module's own unit binds is granted first, at every
    install, so the mount an upgraded module gained heals with the next one."""
    if _module_source(source, service):
        for allowed in allow_mounts(source, service):
            sys.stdout.write(f"{service} may bind {allowed}\n")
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
    rendered_pod_names = {
        path.name
        for path in _files(out / "units")
        if path.name.endswith(".pod")
    }
    _refuse_collisions(
        service, escaped_ref, record, rendered_container_names, rendered_pod_names
    )
    digest = source_hash or (
        module_source_hash(source) if _module_source(source, service) else None
    )
    if digest:
        _record_source_hash(service, escaped_ref, None)

    for path in sorted(_files(out / "units")):
        relative = path.relative_to(out / "units")
        body = path.read_text(encoding="utf-8")
        target = unit_dir(service, escaped_ref) / relative
        servicetree.write(target, body, paths.TREE_MODE, owner)
        written.append(str(target))
        entry = search_entry(relative, escaped_ref)
        if entry is not None:
            mirror = unit_dir(service) / entry
            servicetree.write(mirror, body, paths.TREE_MODE, owner)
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
        servicetree.write(target, path.read_text(encoding="utf-8"), USER_UNIT_MODE, owner)
        written.append(str(target))

    written += _config_files(out, service, owner)
    drop_legacy_order(service, sorted(record.instances))

    _install_admin_dropins(out, service, escaped_ref, written)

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

    reload_system()
    record = registry.load(service) or record
    stale, stems_by_kind = _stale_units(
        service, escaped_ref, record, rendered_container_names, rendered_pod_names
    )
    if stop is not None:
        stop(set(stale))
    for name in servicetree.names(user_directory):
        if name.endswith((".path", ".service")) and Path(name) not in rendered_user_units:
            servicetree.remove(user_directory / name)
    if stale:
        _sweep_stale_units(service, escaped_ref, record, stale, stems_by_kind, written)
    if digest:
        _record_source_hash(service, escaped_ref, digest, ingest)
    return written


def _systemctl_user(service: str, *argv: str):
    return tool.call(
        ["systemctl", "--user", "--machine", f"{service}@", *argv],
        bounded=f"systemctl --user of {service}",
    )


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


def _remove_guarden_dropin(directory: Path) -> None:
    with suppress(servicetree.Refused):
        servicetree.remove(directory / paths.KEEPID_DROPIN)
        if servicetree.is_directory(directory) and not servicetree.names(directory):
            servicetree.remove(directory)


def _unit_entry_stems(directory: Path, suffix: str, service: str) -> list[str]:
    stems: list[str] = []
    for name in servicetree.names(directory):
        if not name.endswith(suffix):
            continue
        local = name[: -len(suffix)]
        if not local or local.startswith("-") or "\n" in name:
            sys.stderr.write(
                errors.warn(
                    f"{service}: skipping the unit entry {name!r} in {directory}, "
                    f"whose name guarden could not have written"
                )
                + "\n"
            )
            continue
        if servicetree.is_regular(directory / name):
            stems.append(local)
    return stems


def _labelled_ids(service: str, unit: str) -> list[str]:
    result = tool.call(
        tool.runuser_as(
            service,
            "podman",
            "ps",
            "-a",
            "--format",
            "{{.ID}}",
            "--filter",
            f"label=PODMAN_SYSTEMD_UNIT={unit}",
        ),
        cwd=paths.service_home(service),
        bounded=f"podman of {service}",
    )
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        raise errors.GuardenError(
            f"{service}: podman could not list the containers of {unit}: "
            f"{detail or result.returncode}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _remove_labelled(service: str, unit: str, pod: bool) -> None:
    ids = _labelled_ids(service, unit)
    if pod:
        pod_ids: list[str] = []
        for container_id in ids:
            inspected = tool.call(
                tool.runuser_as(
                    service, "podman", "inspect", container_id, "--format", "{{.Pod}}"
                ),
                cwd=paths.service_home(service),
                bounded=f"podman of {service}",
            )
            pod_id = inspected.stdout.strip()
            if pod_id and pod_id not in pod_ids:
                pod_ids.append(pod_id)
        for pod_id in pod_ids:
            tool.call(
                tool.runuser_as(service, "podman", "pod", "rm", "-f", pod_id),
                cwd=paths.service_home(service),
                bounded=f"podman of {service}",
            )
    else:
        for container_id in ids:
            tool.call(
                tool.runuser_as(service, "podman", "rm", "-f", container_id),
                cwd=paths.service_home(service),
                bounded=f"podman of {service}",
            )
    if ids and _labelled_ids(service, unit):
        raise errors.GuardenError(
            f"{service}: the stale unit {unit} still has containers after podman rm -f",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _stale_units(
    service: str,
    escaped_ref: str | None,
    record,
    rendered_container_names: set[str],
    rendered_pod_names: set[str],
) -> tuple[dict[Path, str], dict[str, list[str]]]:
    """The unit files this render dropped, each with its unit, and their stems by kind."""
    if not rendered_container_names and not rendered_pod_names:
        return {}, {}
    kinds = (
        (".container", rendered_container_names, ".service"),
        (".pod", rendered_pod_names, "-pod.service"),
    )
    target_dir = unit_dir(service, escaped_ref)
    service_dir = unit_dir(service)
    stale: dict[Path, str] = {}
    stems_by_kind: dict[str, list[str]] = {}
    for suffix, rendered, unit_suffix in kinds:
        rendered_stems = {name[: -len(suffix)] for name in rendered}
        expected = {entry_stem(stem, escaped_ref) for stem in rendered_stems}
        others: set[str] = set()
        for ref in record.instances:
            directory = unit_dir(service, ref)
            if paths.service_home(service) not in directory.parents or ".." in directory.parts:
                continue
            stems = {
                entry_stem(stem, ref)
                for stem in _unit_entry_stems(directory, suffix, service)
            }
            expected |= stems
            if ref != escaped_ref:
                others |= stems
        found: dict[str, None] = {}
        for local in _unit_entry_stems(target_dir, suffix, service):
            if f"{local}{suffix}" in rendered:
                continue
            stem = entry_stem(local, escaped_ref)
            if escaped_ref is None and stem in expected:
                continue
            found[stem] = None
            if escaped_ref:
                mirror = service_dir / f"{stem}{suffix}"
                if stem not in others and servicetree.is_regular(mirror):
                    stale[mirror] = f"{stem}{unit_suffix}"
            stale[target_dir / f"{local}{suffix}"] = f"{stem}{unit_suffix}"
        homes = (
            [paths.instance_home(service, escaped_ref)]
            if escaped_ref
            else [paths.service_home(service)]
        )
        for home in homes:
            quadlet = home / ".guarden" / "quadlet"
            for local in _unit_entry_stems(quadlet, suffix, service):
                if f"{local}{suffix}" in rendered:
                    continue
                stem = entry_stem(local, escaped_ref)
                if stem in (others if escaped_ref else expected):
                    continue
                found[stem] = None
                stale[quadlet / f"{local}{suffix}"] = f"{stem}{unit_suffix}"
        stems_by_kind[suffix] = list(found)
    return stale, stems_by_kind


def _sweep_stale_units(
    service: str,
    escaped_ref: str | None,
    record,
    stale: dict[Path, str],
    stems_by_kind: dict[str, list[str]],
    written: list[str],
) -> None:
    target_dir = unit_dir(service, escaped_ref)
    service_dir = unit_dir(service)
    container_stems = stems_by_kind[".container"]
    pod_stems = stems_by_kind[".pod"]

    for stem in container_stems:
        _stop_stale_unit(service, f"{stem}.service")
    ran = [stem for stem in pod_stems if _stop_stale_unit(service, f"{stem}-pod.service")]
    if ran:
        target = service
        if escaped_ref and escaped_ref in record.instances:
            target = f"{service}/{record.instances[escaped_ref].ref}"
        sys.stderr.write(
            errors.warn(
                f"{service}: stopping the stale pod unit(s) "
                f"{', '.join(f'{stem}-pod.service' for stem in ran)} also stopped "
                f"their containers; start them with `weedr service start {target}`"
            )
            + "\n"
        )

    for suffix, unit_suffix in (".container", ".service"), (".pod", "-pod.service"):
        for stem in stems_by_kind[suffix]:
            _remove_labelled(service, f"{stem}{unit_suffix}", pod=suffix == ".pod")

    wants_dirs = [user_unit_dir(service)]
    if escaped_ref:
        wants_dirs.append(user_unit_dir(service, escaped_ref))
    for wants_dir in wants_dirs:
        wants = wants_dir / "default.target.wants"
        if not servicetree.is_directory(wants):
            continue
        for stem in container_stems:
            for name in (f"{stem}.service", stem):
                link = wants / name
                if servicetree.remove(link):
                    written.append(f"removed {link}")
        for stem in pod_stems:
            for name in (f"{stem}-pod.service", f"{stem}-pod"):
                link = wants / name
                if servicetree.remove(link):
                    written.append(f"removed {link}")

    if record.uid:
        for stem in container_stems:
            _remove_guarden_dropin(paths.admin_dropin_dir(record.uid, stem))
        for stem in pod_stems:
            _remove_guarden_dropin(paths.admin_pod_dropin_dir(record.uid, stem))
    stale_dropin_names = {
        *(f"{stem}.container.d" for stem in container_stems),
        *(f"{stem}.pod.d" for stem in pod_stems),
    }
    for parent in (target_dir, service_dir):
        for name in servicetree.names(parent):
            if name in stale_dropin_names:
                _remove_guarden_dropin(parent / name)

    for path in stale:
        if servicetree.remove(path):
            written.append(f"removed {path}")

    reload_result = _systemctl_user(service, "daemon-reload")
    if not reload_result.ok:
        detail = errors.oneline(reload_result.stderr.strip() or reload_result.stdout.strip())
        raise errors.GuardenError(
            f"{service}: systemctl --user --machine {service}@ daemon-reload failed after "
            f"removing stale units: {detail or reload_result.returncode}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    for unit_name in [
        f"{stem}.service" for stem in container_stems
    ] + [f"{stem}-pod.service" for stem in pod_stems]:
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
        target = directory / path.name
        write_admin_dropin(target, path.read_text(encoding="utf-8"))
        written.append(str(target))
    _drop_stale_admin_dropins(record.uid, rendered, escaped_ref, pinned, ".container")
    _drop_stale_admin_dropins(record.uid, rendered_pods, escaped_ref, pinned_pods, ".pod")


def write_admin_dropin(target: Path, text: str) -> None:
    with _changing(target):
        for parent in [*paths.admin_parents(), target.parent]:
            parent.mkdir(parents=True, exist_ok=True)
            os.chmod(parent, ADMIN_DIR_MODE)
        conf.write_file(target, text, ADMIN_DROPIN_MODE)


def remove_admin_dropin(target: Path) -> None:
    with _changing(target):
        target.unlink(missing_ok=True)


@contextmanager
def _changing(target: Path) -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        raise errors.GuardenError(
            f"the unit drop-in {target} could not be changed: "
            f"{errors.oneline(str(exc.strerror or exc))}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from exc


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
        remove_admin_dropin(directory / paths.KEEPID_DROPIN)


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
    record = registry.load(service)
    protected: set[str] = set()
    if record is not None:
        for other in record.instances:
            if other == escaped_ref:
                continue
            directory = unit_dir(service, other)
            if paths.service_home(service) not in directory.parents or ".." in directory.parts:
                continue
            for suffix in (".container", ".pod"):
                protected |= {
                    f"{entry_stem(stem, other)}{suffix}"
                    for stem in _unit_entry_stems(directory, suffix, service)
                }
    own_dir = unit_dir(service, escaped_ref)
    for name in servicetree.names(own_dir):
        for kind in QUADLET_KINDS:
            if not name.endswith(kind):
                continue
            stem = entry_stem(name[: -len(kind)], escaped_ref)
            entry_name = f"{stem}{kind}"
            if entry_name in protected:
                break
            mirror = unit_dir(service) / entry_name
            servicetree.remove(mirror)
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
    for suffix, directory_for in (
        (".container", paths.admin_dropin_dir),
        (".pod", paths.admin_pod_dropin_dir),
    ):
        for stem in _unit_entry_stems(unit_dir(service, escaped_ref), suffix, service):
            _remove_guarden_dropin(
                directory_for(record.uid, entry_stem(stem, escaped_ref))
            )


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
        servicetree.write(target, path.read_text(encoding="utf-8"), SYSTEM_UNIT_MODE, owner)
        written.append(str(target))
    return written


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