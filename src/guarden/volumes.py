"""A service's volumes: a subvolume each, and a snapper configuration for the
state ones only.

spec 8.1. A `state` volume is snapshotted, a `bulk` volume is not,
and the difference is the whole reason they are **separate directories**
(`state/` and `bulk/`) rather than one list: a snapshotted tree and an
unsnapshotted one in the same directory is how an instance's volumes came to be
nested inside a snapshotted subvolume, which btrfs excludes from the parent
snapshot entirely — so the parent snapshotted cleanly, nightly, forever, while
containing no instance data at all, and the only symptom was an empty restore.

A `bulk` volume is a subvolume on **every** path, including a fork, and never an
empty directory: a container mounts it by a `Volume=` line naming that path —
there is no `.volume` unit (spec 6.3) — and the path has to resolve to the same
kind of thing on the create path and the fork path or a mounted bulk volume is
a mount of something else afterwards. The fork is ticket 70's; what belongs here
is that creation and creation-as-a-fork are the same call, so a later ticket
cannot get it wrong by writing a different one.

A configuration's name is opaque and nothing parses it (spec 8.1), because
workload and volume names may both contain `-`.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from guarden import conf, errors, paths, servicetree, snapper, tool, unitsource, users

SUBVOLUME = paths.STATE
BULK = paths.BULK

REPLACED = ".replaced."

EMPTY_PRE_POST_CLEANUP = "no"
NUMBER_MIN_AGE = "3600"
NUMBER_LIMIT = "2-10"
NUMBER_LIMIT_IMPORTANT = "8-12"
WEEKLY = 4
MONTHLY = 6
QUARTERLY = 2


@dataclass(frozen=True)
class Retention:
    """The two values that come from the track or the overrides, and the three
    buckets beside them that only the overrides can change."""

    keep_last: int
    free_limit: float
    weekly: int = WEEKLY
    monthly: int = MONTHLY
    quarterly: int = QUARTERLY


def canonical_values(retention: Retention) -> list[tuple[str, str]]:
    """The value set a state volume's configuration carries at creation.

    `TIMELINE_LIMIT_DAILY` and `FREE_LIMIT` come from the track or the service's
    `overrides.toml`; the rest is the fixed set `soil storage` converges into
    every configuration it can see (spec 8.1). `EMPTY_PRE_POST_CLEANUP=no` is in
    here because guarden only ever creates `single` snapshots and never a
    pre/post pair, so switching that cleaner off costs nothing.
    """
    return [
        ("EMPTY_PRE_POST_CLEANUP", EMPTY_PRE_POST_CLEANUP),
        ("NUMBER_MIN_AGE", NUMBER_MIN_AGE),
        ("NUMBER_CLEANUP", "yes"),
        ("TIMELINE_CLEANUP", "yes"),
        ("TIMELINE_CREATE", "no"),
        ("TIMELINE_LIMIT_HOURLY", "0"),
        ("TIMELINE_LIMIT_DAILY", f"0-{retention.keep_last}"),
        ("TIMELINE_LIMIT_WEEKLY", f"0-{retention.weekly}"),
        ("TIMELINE_LIMIT_MONTHLY", f"0-{retention.monthly}"),
        ("TIMELINE_LIMIT_QUARTERLY", f"0-{retention.quarterly}"),
        ("TIMELINE_LIMIT_YEARLY", "0"),
        ("NUMBER_LIMIT", NUMBER_LIMIT),
        ("NUMBER_LIMIT_IMPORTANT", NUMBER_LIMIT_IMPORTANT),
        ("FREE_LIMIT", percentage(retention.free_limit)),
    ]


def percentage(value: float) -> str:
    """One spelling for a percentage, whichever writer reaches it.

    `snapper set-config` compares strings, so `0.20` and `0.2` are different
    values to it -- and `soil storage --check` would report a staging volume
    it had converged itself as drifted, because the create path normalised
    through this function while the converge path read the row raw (measured
    and fixed 2026-10-12; the template's rows are plain TOML floats now, and
    both paths call this).
    """
    return repr(float(value)) if not float(value).is_integer() else str(int(value))


def create_subvolume(target, owner: tuple[int, int]) -> None:
    """One btrfs subvolume, owned by the service user. Never a plain directory.

    Idempotent, because ingest is a reconcile verb: the second ingest of a service
    whose volumes exist is the ordinary case, and `btrfs subvolume create` on a
    path that is already a subvolume answers "File exists" and exits 1. Ownership
    is still applied, so a re-ingest converges the owner too.
    """
    servicetree.create_subvolume(target, owner)


def create_state(
    name: str,
    vol: str,
    retention: Retention,
    owner: tuple[int, int],
    escaped_ref: str | None = None,
) -> str:
    """A subvolume and a snapper configuration of its own, named for this service.

    **The subvolume carries a payload directory, and the container mounts that
    rather than the subvolume**. The payload is where the data
    lives, one level down, so the container never sees snapper's `.snapshots`
    subtree and the image's own recursive chown never reaches it.

    The payload is a plain directory inside the subvolume, and it is created
    here rather than by the container: the container's root is the service uid
    through `/etc/subuid`, so a directory the container has to create is a
    directory it may not be able to create.
    """
    target = paths.volume(name, SUBVOLUME, vol, escaped_ref)
    config = paths.snapper_config(name, vol, escaped_ref)
    with conf.lock("snapshots"):
        snapper.rename_escaped()
        _give_back(target, owner)
        create_subvolume(target, owner)
        if servicetree.is_directory(target / paths.SNAPSHOTS):
            refuse_planted_snapshots(target)
        if not snapper.configuration_exists(config):
            with servicetree.sealed(target):
                tool.run(["snapper", "--config", config, "create-config", str(target)])
        elif not servicetree.is_directory(target / paths.SNAPSHOTS):
            with servicetree.sealed(target):
                servicetree.create_subvolume(
                    target / paths.SNAPSHOTS, (0, 0), snapper.SNAPSHOTS_MODE
                )
                _delete_configuration(config)
                tool.run(["snapper", "--config", config, "create-config", str(target)])
    for key, value in canonical_values(retention):
        tool.run(["snapper", "--config", config, "set-config", f"{key}={value}"])
    _payload(name, vol, owner, escaped_ref)
    return config


def _payload(
    name: str, vol: str, owner: tuple[int, int], escaped_ref: str | None
) -> None:
    """The payload directory inside a `state` volume, and the one refusal that
    says the data is somewhere else.

    **Three shapes, and only three.** A payload directory that is already
    there is the ordinary case -- the second ingest of a service whose volumes
    exist is the ordinary case, and the payload is what the first ingest
    created. A subvolume whose root holds nothing but snapper's own subtree is
    a volume that has never had data in it, and the payload is created empty.
    A subvolume whose root holds anything else is a volume whose data is at
    the ROOT, and that is the case the refusal is for.

    **The check comes before the payload is created**, and it comes whether or
    not a payload is already there: a volume with a payload AND something at
    its root has its data in two places, and only the payload is mounted.
    """
    payload = paths.mount_source(name, SUBVOLUME, vol, escaped_ref)
    refuse_root_data(name, vol, escaped_ref)
    servicetree.make_directory(payload, owner)
    own(payload, owner)


def refuse_root_data(name: str, vol: str, escaped_ref: str | None = None) -> None:
    """Refuse a `state` volume whose data is at the root, and say what to do.

    **The refusal is one line and it moves nothing.** Guarden does not move
    the data down a level: a move renames live data under a running process, it
    cannot skip `.snapshots` without a second rule, and it is not atomic
    across a service's several volumes. The rule the spec already states for
    a newly declared volume is the same one here -- **the volume starts EMPTY
    and the operator moves the data across deliberately** -- and the refusal
    says so, because a refusal that names the volume and not the work leaves
    the operator believing the data followed the change.

    The exit is `1` and not `2`: the host is not in the state the request
    assumed (spec 1.2), and it is the same shape as every other "the host is
    not what you expected" answer.

    **The check is "is there data at the root", and not "is the payload
    there".** A volume with a payload and something else at its root is still a
    volume whose data is in two places, and the container would mount only the
    payload — so the data at the root would be invisible to the service and
    would still be walked by anything that chowns the whole volume. A volume
    whose root holds nothing but snapper's own subtree is the ordinary case
    and is silent.
    """
    subvolume = paths.volume(name, SUBVOLUME, vol, escaped_ref)
    payload = paths.mount_source(name, SUBVOLUME, vol, escaped_ref)
    for entry in servicetree.names(subvolume):
        if entry in (paths.SNAPSHOTS, payload.name):
            continue
        raise errors.GuardenError(
            f"the state volume {vol} of {name} holds data at the root of "
            f"{subvolume}, and guarden mounts the data one level down in "
            f"{payload} so that the container never sees snapper's "
            f"{paths.SNAPSHOTS} subtree; stop the service and move "
            f"everything except {paths.SNAPSHOTS} into {payload} yourself -- the "
            f"volume starts EMPTY and the data does not follow the change",
            errors.HOST_NOT_AS_ASSUMED,
        )


def create_bulk(
    name: str, vol: str, owner: tuple[int, int], escaped_ref: str | None = None
) -> None:
    """A subvolume and **no** configuration: not snapshotted, not a fork source,
    and an empty subvolume after a fork."""
    create_subvolume(paths.volume(name, BULK, vol, escaped_ref), owner)


def own(target, owner: tuple[int, int]) -> None:
    """A clone or a subvolume handed to the service's user, `0700` to it.

    The `0700` is the isolation boundary rather than tidiness: a service's tree
    is not readable by any other unprivileged uid, which is why `stakes` cannot
    read a volume's size and asks `weedr service list --json` instead.
    """
    servicetree.own(target, owner, paths.TREE_MODE)


def refuse_planted(name: str, record, escaped_ref: str | None = None) -> None:
    """Refuse a link at or above any volume of a service.

    Asked before the first of several volumes is destroyed or moved, and before
    snapper, which finds a volume by its path and follows a link in it.
    """
    for volume in record.volume_list():
        target = paths.volume(name, volume.kind, volume.name, escaped_ref)
        if servicetree.is_directory(target) and volume.kind == SUBVOLUME:
            refuse_planted_snapshots(target)


def _planted_snapshots(target) -> bool:
    snapshots = target / paths.SNAPSHOTS
    if not servicetree.is_directory(snapshots):
        return False
    with servicetree.directory(snapshots) as held:
        return held.stat().st_uid != 0


def snapshots_planted(name: str, vol: str, escaped_ref: str | None = None) -> bool:
    return _planted_snapshots(paths.volume(name, SUBVOLUME, vol, escaped_ref))


def refuse_planted_snapshots(target) -> None:
    """Refuse a `.snapshots` that is not the directory snapper made in a volume.

    The volume is the service's, so it can rename that directory and put a link, or
    a directory of its own with links in it, in its place. It cannot make one that
    is root's.
    """
    snapshots = target / paths.SNAPSHOTS
    if not servicetree.is_directory(snapshots):
        return
    with servicetree.directory(snapshots) as held:
        uid = held.stat().st_uid
    if uid != 0:
        raise errors.GuardenError(
            f"{snapshots} belongs to uid {uid} and snapper's own belongs to root, so it is "
            f"refused; with the service stopped, put the one it replaced back and run the "
            f"command again",
            errors.HOST_NOT_AS_ASSUMED,
        )


def give_back(name: str, record, owner: tuple[int, int]) -> list:
    """The directories a killed `delete_config` left to root, the service's again."""
    tree = paths.service_tree(name)
    targets = [
        target
        for ref in (None, *sorted(record.instances))
        for volume in record.volume_list()
        if volume.kind == SUBVOLUME
        and tree in (target := paths.volume(name, SUBVOLUME, volume.name, ref)).parents
        and ".." not in target.parts
    ]
    if not any(servicetree.left_sealed(target) for target in targets):
        return []
    with conf.lock("snapshots"):
        return [path for target in targets for path in _give_back(target, owner)]


def _give_back(target, owner: tuple[int, int]) -> list:
    return [
        path
        for path in servicetree.left_sealed(target)
        if servicetree.own(path, owner, paths.TREE_MODE)
    ]


def _delete_configuration(config: str) -> None:
    tool.run(["snapper", "--config", config, "delete-config"], limit=tool.LONG_LIMIT)
    leftover = paths.SNAPPER_CONFIGS / config
    if leftover.exists():
        try:
            leftover.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise errors.GuardenError(
                f"{leftover} could not be removed: {errors.oneline(str(exc.strerror or exc))}",
                errors.HOST_NOT_AS_ASSUMED,
            ) from exc
@contextmanager
def holding(owner: tuple[int, int], *directories: Path) -> Iterator[None]:
    """Directories of one service that stay at their paths while the block runs.

    For what btrfs, snapper and chattr do by path, and for a set of renames that has to
    be undone if one of them fails. The lock keeps two seals of one tree apart.
    """
    with conf.lock("snapshots"), ExitStack() as seals:
        for directory in directories:
            _give_back(directory, owner)
        for directory in directories:
            seals.enter_context(servicetree.sealed(directory))
        yield


@contextmanager
def holding_volume(name: str, vol: str) -> Iterator[None]:
    """A service's state volume, and snapper's own directory in it, held in place."""
    target = paths.volume(name, SUBVOLUME, vol)
    with holding(users.service_owner(name), target):
        refuse_planted_snapshots(target)
        yield


def taken_of_live(name: str, vol: str) -> Callable[[int], bool]:
    """Whether a snapshot is one of the subvolume that is in the volume's place now, and
    not of one that a fork or rollback replaced. The caller holds the volume."""
    live = _identity(paths.volume(name, SUBVOLUME, vol))["UUID"]

    def taken(number: int) -> bool:
        snapshot = paths.snapshot(name, vol, number)
        return servicetree.is_directory(snapshot) and _identity(snapshot)["Parent UUID"] == live

    return taken


def _identity(subvolume: Path) -> dict[str, str]:
    shown = tool.run(["btrfs", "subvolume", "show", str(subvolume)]).stdout
    pairs = (line.partition(":") for line in shown.splitlines())
    return {key.strip(): value.strip() for key, _, value in pairs}


@contextmanager
def workshop(name: str) -> Iterator[Path]:
    """A directory no service can reach, where volumes for `name` are made ready.

    The caller holds `record-<name>`, so what is already here was left by a killed run.
    """
    place = paths.CLONING / name
    servicetree.remove(place)
    servicetree.make_directory(place, (0, 0))
    try:
        yield place
    finally:
        discard(place)


def discard(path: Path) -> None:
    """A directory whose content is wanted no more. One that stays is a warning."""
    try:
        servicetree.remove(path)
    except errors.GuardenError as exc:
        sys.stderr.write(errors.warn(f"{path} was not removed: {exc}") + "\n")


def replaced(name: str, record, escaped_ref: str | None = None) -> list[Path]:
    """The volumes earlier forks and rollbacks moved aside. A link among them is refused."""
    found = []
    for volume in record.volume_list():
        live = paths.volume(name, volume.kind, volume.name, escaped_ref)
        for entry in servicetree.names(live.parent):
            aside = live.with_name(entry)
            if entry.startswith(live.name + REPLACED) and servicetree.is_directory(aside):
                found.append(aside)
    return found


def destroy(path: Path, owner: tuple[int, int]) -> None:
    """A volume no configuration names, gone with the snapshots in it.

    A snapshot is a read-only subvolume, which only btrfs can delete.
    """
    with holding(owner, path):
        refuse_planted_snapshots(path)
        for number in servicetree.names(path / paths.SNAPSHOTS):
            snapshot = path / paths.SNAPSHOTS / number / "snapshot"
            if servicetree.is_directory(snapshot):
                tool.run(["btrfs", "subvolume", "delete", str(snapshot)], limit=tool.LONG_LIMIT)
    servicetree.remove(path)


def clone(name: str, vol: str, number: int, place: Path, owner: tuple[int, int]) -> None:
    """A writable copy-on-write clone of a snapshot, in a `workshop`, for its new owner.

    The snapshot itself is never written to, and the clone costs nothing until it is.
    """
    source = paths.snapshot(name, vol, number)
    with holding_volume(name, vol):
        if not servicetree.is_directory(source):
            raise errors.GuardenError(
                f"there is no snapshot {name}:{vol}@{number}: {source} is not there; "
                f"`stakes list` names the snapshots this host holds",
                errors.HOST_NOT_AS_ASSUMED,
            )
        servicetree.is_directory(source / paths.DATA)  # refuses a link in the payload's place
        tool.run(["btrfs", "subvolume", "snapshot", str(source), str(place)], limit=tool.LONG_LIMIT)
    own(place, owner)


def delete_config(
    name: str, vol: str, owner: tuple[int, int], escaped_ref: str | None = None
) -> None:
    """A state volume's snapper configuration and every snapshot under it, gone.

    snapperd reaches the volume by its path and follows a link above it, so the
    path is sealed until snapper is done. The lock keeps two seals of one tree
    apart, so a directory that is root's before this one was left by a killed run.
    """
    config = paths.snapper_config(name, vol, escaped_ref)
    target = paths.volume(name, SUBVOLUME, vol, escaped_ref)
    with conf.lock("snapshots"):
        snapper.rename_escaped()
        _give_back(target, owner)
        if not snapper.configuration_exists(config):
            return
        with servicetree.sealed(target):
            refuse_planted_snapshots(target)
            if not servicetree.is_directory(target / paths.SNAPSHOTS):
                servicetree.create_subvolume(
                    target / paths.SNAPSHOTS, (0, 0), snapper.SNAPSHOTS_MODE
                )
            _delete_configuration(config)


def own_tree(target, owner: tuple[int, int]) -> list[str]:
    """A volume's whole tree handed to one owner, and only when its root is not already.

    The grant decided is applied here: the admin names a uid, and the
    mutator walks the volume the manifest declared and gives every entry to it.
    The walk is guarden's own -- a container never chowns its tree to a host uid
    -- and the entries keep the tree's `0700`, so the granted uid is the one that
    reads them.

    **The root is the check, and the walk runs only when it disagrees.** A
    reconcile reads this on every deploy, so a volume whose root already carries
    the granted pair must cost a `stat` rather than a walk of its data. Only a
    granted volume reaches this: a volume with no grant is the create path's to
    own (`volumes.own` and the service tree's walk).
    """
    if not servicetree.is_directory(target):
        raise errors.GuardenError(
            f"{target} is granted to {owner[0]}:{owner[1]} and there is no directory there "
            f"to hand over",
            errors.HOST_NOT_AS_ASSUMED,
        )
    with servicetree.directory(target) as held:
        info = held.stat()
    if (info.st_uid, info.st_gid) == owner:
        return []
    servicetree.own_tree(target, owner)
    return [f"handed {target} to {owner[0]}:{owner[1]}"]


def remap_tree(target, source_name: str, target_name: str) -> int:
    """A clone's files given from the source's ids to the target's, snapper's own left out."""
    if source_name == target_name:
        return 0
    mapper = users.owner_map(source_name, target_name)
    return servicetree.remap_tree(
        target, mapper, skip=lambda relative: relative.parts[:1] == (paths.SNAPSHOTS,)
    )


def _mount_sources(declared: Iterable[unitsource.Unit]) -> set[str]:
    sources = set()
    for unit in declared:
        sources |= {value.partition(":")[0]
                    for value in unit.get("Container", "Volume") if ":" in value}
        for value in unit.get("Container", "Mount"):
            fields = dict(part.partition("=")[::2] for part in value.split(","))
            if fields.get("type") in ("volume", "bind"):
                sources.add(fields.get("source") or fields.get("src") or "")
    return sources - {""}


def podman_volumes(declared: Iterable[unitsource.Unit]) -> list[str]:
    """The podman volumes these units mount by name. A render writes a path for every volume
    a manifest declares, so no snapshot covers one of these."""
    return sorted(source for source in _mount_sources(declared) if "/" not in source)


def unmounted(name: str, vols: Iterable[str], declared: list[unitsource.Unit]) -> list[str]:
    """The state volumes that none of these units mounts. With nothing installed no data is
    anywhere else, so it is none of them."""
    if not declared:
        return []
    sources = _mount_sources(declared)
    roots = {vol: str(paths.volume(name, SUBVOLUME, vol)) for vol in vols}
    return [vol for vol, root in roots.items()
            if not any(source == root or source.startswith(f"{root}/") for source in sources)]


def retention_from(track, overrides) -> Retention:
    return Retention(
        keep_last=overrides.keep_last_or(track.keep_last),
        free_limit=overrides.free_limit_or(track.free_limit),
        weekly=WEEKLY if overrides.weekly is None else overrides.weekly,
        monthly=MONTHLY if overrides.monthly is None else overrides.monthly,
        quarterly=QUARTERLY if overrides.quarterly is None else overrides.quarterly,
    )
