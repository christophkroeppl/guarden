"""The pin store: one file per pinned snapshot, and the projection beside it.

spec 6.8, 8.5. Two things live here and they are kept apart:

- **A pin file**, `/var/lib/guarden/stakes/<service>:<volume>@<number>`, owned by
  `stakes` and written by it. One file per snapshot, created and removed by
  name, never aggregated — which is why it takes no lock and needs none: there is
  no read-modify-write to lose, and a program that maintained a shared index
  would be a program whose index could disagree with the files it indexes.
- **The seeds**, derived from the service registries. Nothing maintains them: a
  service records the snapshot it was forked from and that is the whole of it.
  A pin is a *priority with a budget*, so the projection is a recomputation and
  not an append, and a process that died midway leaves nothing to reconcile.

A pin protects nothing by itself. What protects a snapshot is the mark
`snapper modify` writes, and `weedr pin sync` — a separate root action, because
`stakes` runs as `guarden` and writing snapper's metadata is not something an
unprivileged program can do — recomputes those marks from both sources.
"""

from __future__ import annotations

import errno
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from guarden import errors, paths, registry, snapper, tool
from guarden import snapshotid as ids

PIN_MODE = 0o660

PIN_AUTHOR = "pin"


@dataclass(frozen=True)
class Want:
    """One snapshot that must carry the mark, and the configuration it lives in.

    The configuration comes from the service and volume **separately**, never
    from parsing either the id or a configuration name: a configuration's name
    is opaque and nothing parses it (spec 8.1), and the derivation runs the other
    way — a service name and a volume name, both known — which is
    `paths.snapper_config` and is the same call the mutator made when it created
    the configuration.
    """

    config: str
    number: int
    author: str
    snapshot: ids.SnapshotId


@dataclass
class Pin:
    """What `stakes` reports: a snapshot something wants, and why."""

    snapshot: ids.SnapshotId
    note: str = ""
    seeds: list[str] = field(default_factory=list)
    has_file: bool = False

    def to_json(self) -> dict:
        return {
            "id": str(self.snapshot),
            "service": self.snapshot.service,
            "volume": self.snapshot.volume,
            "number": self.snapshot.number,
            "note": self.note,
            "marked": True,
        }


def path_for(snapshot: ids.SnapshotId) -> Path:
    return paths.STAKES / str(snapshot)


def _refuse_unless_listed(snapshot: ids.SnapshotId, config: str) -> None:
    record = registry.load(snapshot.service)
    volume = None
    if record is not None:
        volume = next(
            (
                candidate
                for candidate in record.volume_list()
                if candidate.name == snapshot.volume and candidate.kind == paths.STATE
            ),
            None,
        )
    if volume is None:
        raise errors.GuardenError(
            f"there is no snapshot {snapshot} in the configuration {config}; "
            f"`stakes list` names the snapshots this host holds",
            errors.HOST_NOT_AS_ASSUMED,
        )
    result = tool.call(["sudo", "-n", str(paths.BIN / "weedr"), "service", "list", "--json"])
    if not result.ok:
        raise errors.GuardenError(
            f"the configuration {config} could not be read, so whether {snapshot} exists is "
            f"unknown; `weedr service list` names the services this host holds",
            errors.HOST_NOT_AS_ASSUMED,
        )
    try:
        document = json.loads(result.stdout)
    except ValueError:
        document = None
    services = document.get("services") if isinstance(document, dict) else None
    if not isinstance(services, list):
        raise errors.GuardenError(
            f"the configuration {config} could not be read, so whether {snapshot} exists is "
            f"unknown; `weedr service list` names the services this host holds",
            errors.HOST_NOT_AS_ASSUMED,
        )
    counts = None
    for entry in services:
        if not isinstance(entry, dict) or entry.get("name") != snapshot.service:
            continue
        for listed in entry.get("volumes", []):
            if isinstance(listed, dict) and listed.get("config") == config:
                counts = listed.get("snapshots")
    numbers = counts.get("numbers") if isinstance(counts, dict) else None
    if not isinstance(numbers, list):
        raise errors.GuardenError(
            f"the configuration {config} could not be read, so whether {snapshot} exists is "
            f"unknown; `weedr service list` names the services this host holds",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if snapshot.number not in numbers:
        raise errors.GuardenError(
            f"there is no snapshot {snapshot} in the configuration {config}; "
            f"`stakes list` names the snapshots this host holds",
            errors.HOST_NOT_AS_ASSUMED,
        )


def write(snapshot: ids.SnapshotId, note: str = "") -> bool:
    """Create the file. Idempotent: the same pin twice is one file, not two.

    **The snapshot is checked before the file is written, because a pin for a
    snapshot that does not exist breaks the whole host.** `weedr pin sync`
    recomputes every mark from the pin files; a configuration it cannot read is
    a reason to STOP rather than to clear marks (spec 8.5) — so one pin naming
    a service that was never created stops the retention ladder for every
    service on the box, and the operator's answer is a message from snapper
    about a configuration they have never heard of.

    Measured, before this check existed:

        $ stakes pin nosuch-service:nosuchvolume@999
        pinned nosuch-service:nosuchvolume@999
        $ weedr pin sync
        error: snapper would not list the configuration
        nosuch-service-nosuchvolume, so its marks cannot be recomputed; every
        existing mark is left in place rather than cleared from a state that
        could not be read

    So the pin is refused here, where the operator is, with a line that names
    the snapshot and what to check. The two refusals are different: a
    configuration that does not exist is the INPUT naming something the host
    does not have, and a configuration that exists but does not hold the
    snapshot is the same kind of answer.
    """
    _check_exists(snapshot)
    target = path_for(snapshot)
    existed = target.exists()
    _put(target, note, os.O_TRUNC)
    return not existed


def _put(target: Path, note: str, flag: int) -> None:
    """Root pins too, and `guarden` can write this directory: follow no link in it."""
    paths.STAKES.mkdir(parents=True, exist_ok=True)
    try:
        handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | flag, PIN_MODE)
    except OSError as exc:
        if exc.errno != errno.ELOOP:
            raise
        raise _not_a_pin(target) from None
    with os.fdopen(handle, "w") as stream:
        stream.write(note)
        os.fchmod(stream.fileno(), PIN_MODE)


def _not_a_pin(target: Path) -> errors.GuardenError:
    return errors.GuardenError(
        f"{target} is not a regular file, so it is not a pin; remove it and pin again",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _read(target: Path) -> str | None:
    """A pin file's note; `None` when no regular file is there. A link is not followed."""
    try:
        handle = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ELOOP, errno.ENXIO):
            return None
        raise
    if not stat.S_ISREG(os.fstat(handle).st_mode):
        os.close(handle)
        return None
    with os.fdopen(handle, encoding="utf-8") as stream:
        return stream.read().strip()


def _check_exists(snapshot: ids.SnapshotId) -> None:
    config = paths.snapper_config(snapshot.service, snapshot.volume)
    if os.geteuid() == 0:
        entries = snapper.entries_of(config)
        if entries is None:
            raise errors.GuardenError(
                f"the configuration {config} could not be read, so whether {snapshot} exists is "
                f"unknown; `weedr service list` names the services this host holds",
                errors.HOST_NOT_AS_ASSUMED,
            )
        if not any(entry.get("number") == snapshot.number for entry in entries):
            raise errors.GuardenError(
                f"there is no snapshot {snapshot} in the configuration {config}; "
                f"`stakes list` names the snapshots this host holds",
                errors.HOST_NOT_AS_ASSUMED,
            )
    else:
        _refuse_unless_listed(snapshot, config)


def write_new(snapshot: ids.SnapshotId, note: str = "") -> bool:
    """Pin unless a pin is there already; `False` leaves that one and its note alone."""
    _check_exists(snapshot)
    target = path_for(snapshot)
    try:
        _put(target, note, os.O_EXCL)
    except FileExistsError:
        if _read(target) is None:
            raise _not_a_pin(target) from None
        return False
    return True


def remove(snapshot: ids.SnapshotId) -> bool:
    try:
        path_for(snapshot).unlink()
    except (FileNotFoundError, IsADirectoryError):
        return False
    return True


def note_of(snapshot: ids.SnapshotId) -> str | None:
    """The note on a pin file, or `None` when there is no file at all.

    `None` and `""` are different answers: an absent file is a snapshot nothing
    wants, and a file with no note is a pin whose operator gave no reason.
    """
    return _read(path_for(snapshot))


def stored() -> tuple[dict[ids.SnapshotId, str], list[str]]:
    """Every pin file, and the names in the directory that are not ids.

    A name that will not parse is reported rather than skipped in silence: a pin
    file nothing can act on is a file an operator reads at three in the morning
    believing it protects something.
    """
    pins: dict[ids.SnapshotId, str] = {}
    stray: list[str] = []
    if not paths.STAKES.is_dir():
        return pins, stray
    for entry in sorted(paths.STAKES.iterdir()):
        note = _read(entry)
        if note is None:
            stray.append(entry.name)
            continue
        try:
            snapshot = ids.parse(entry.name, "pin file")
        except errors.GuardenError:
            stray.append(entry.name)
            continue
        pins[snapshot] = note
    return pins, stray


def seeds() -> dict[ids.SnapshotId, list[str]]:
    """Every snapshot a registry names as a seed, and the services naming it.

    The snapshot is the **source's**, because the source's is what has to
    survive: a preview is protected because something was forked from the
    production snapshot it came from, and evicting that preview must not release
    a snapshot another preview is still forked from.
    """
    wanted: dict[ids.SnapshotId, list[str]] = {}
    for service in registry.names():
        record = registry.load(service)
        if record is None:
            continue
        for seed in _seeds_of(record.seed):
            _want(wanted, record, seed)
        for _, instance in sorted(record.instances.items()):
            for seed in _seeds_of(instance.seed):
                _want(wanted, record, seed)
    return wanted


def _seeds_of(table: dict) -> list[registry.Seed]:
    return [seed for _, seed in sorted(table.items()) if seed is not None]


def _want(into: dict[ids.SnapshotId, list[str]], record, seed) -> None:
    snapshot = ids.SnapshotId(
        service=seed.service, volume=seed.volume, number=int(seed.number)
    )
    referring = into.setdefault(snapshot, [])
    if record.service not in referring:
        referring.append(record.service)


def collect() -> list[Pin]:
    """The union of what was pinned by hand and what a registry forks from.

    The union rather than the pin files alone, because `stakes list` is the
    command that answers "which snapshots are protected, and by whom" — and a
    snapshot a preview was forked from is protected whatever anybody pinned.
    """
    files, _ = stored()
    wanted = seeds()
    return [
        Pin(
            snapshot=snapshot,
            note=files.get(snapshot, ""),
            seeds=sorted(wanted.get(snapshot, [])),
            has_file=snapshot in files,
        )
        for snapshot in sorted(set(files) | set(wanted), key=str)
    ]


def configurations() -> list[str]:
    """Every configuration a registry knows, which is every configuration guarden made.

    The removal pass needs the configurations a pin **no longer** names, so the
    set cannot be built from the wants: a released pin's snapshot is marked and
    nothing wants it, and only a configuration that is read anyway can have that
    mark cleared. A snapshot list per configuration, one read each.
    """
    found: set[str] = set()
    for service in registry.names():
        record = registry.load(service)
        if record is None:
            continue
        for volume in record.volume_list():
            if volume.kind != paths.STATE:
                continue
            if volume.config is not None:
                found.add(volume.config)
        for escaped in record.instances:
            for volume in record.volume_list():
                if volume.kind == paths.STATE:
                    found.add(
                        paths.snapper_config(record.service, volume.name, escaped)
                    )
    return sorted(found)


def wants() -> list[Want]:
    """What `weedr pin sync` will mark, deduplicated and in a stable order.

    A pin file names a service's state volume and nothing else. A seed names the
    source it was forked from, and §8.3 refuses an **instance** source for a
    state volume — an instance's volumes are not the service's — so a seed's
    configuration is always the slot form and never carries an escaped ref.
    """
    files, _ = stored()
    wanted = seeds()
    out: list[Want] = []
    seen: set[tuple[str, int, str]] = set()
    for snapshot in sorted(set(files) | set(wanted), key=str):
        config = paths.snapper_config(snapshot.service, snapshot.volume)
        for author in sorted(wanted.get(snapshot, [])) or [PIN_AUTHOR]:
            key = (config, snapshot.number, author)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                Want(config=config, number=snapshot.number, author=author, snapshot=snapshot)
            )
    return out
