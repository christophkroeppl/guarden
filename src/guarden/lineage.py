"""Snapshots, forks and rollbacks: the verbs that move a service's data around.

spec 8.2, 8.3, 8.4 and 8.6. Everything here is a deliberate act by
root, and the parts that are easy to get wrong are the parts that fail silently
otherwise.

**Two kinds of snapshot, and the tag is the whole difference.** A **routine**
one — what `weedr service snapshot` and the nightly `--all` make — is
`timeline`-tagged and lives by the volume's **ladder**. An **on-demand** one — a
fork source, or an operator's "before the risky change" — is `number`-tagged and
is what the marks protect. **There is no flag that chooses the kind**, because
the kind follows from why the snapshot was taken, and that is what decides who
may delete it later. A routine snapshot is **never** marked: a mark is only ever
about an on-demand snapshot.

**A snapshot is a complete set of per-volume numbers, and the set is validated
before anything is changed.** btrfs has no atomic multi-subvolume snapshot
primitive — one destination name and one source per ioctl — so the volumes in
one snapshot are each consistent and may be microseconds apart. That skew is a
cost the particular service judges; what a fork or a rollback must not do is
assemble a set from some volumes at one instant and the rest at another. A
volume with no snapshot is exit `1` naming it, with nothing moved.

**A time selects a set and a number never does.** `weedr service rollback --to`
and `weedr service fork --from <service>@<time>` both take a time, because a
service with several state volumes has a *different* number in each
configuration and no single number names the whole set.

**A fork pins nothing while it runs.** Each clone is made under the `snapshots` lock,
which snapper's cleanup takes too, and a snapshot that went before its clone was made
fails the fork with nothing changed. Afterwards the recorded seed is what protects it.

**A failed fork restores what it moved and starts the target.** A service left
holding half its old volumes and half its new ones is worse than a failed fork.
The new volumes are therefore finished in a directory no service reaches, before
the units stop, and the exchange itself is a set of renames that is taken back
on any error, and by the next command when the run was killed.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from guarden import (
    conf,
    errors,
    names,
    paths,
    registry,
    runner,
    servicetree,
    snapper,
    tool,
    units,
    unitsource,
    users,
    volumes,
)
from guarden import config as config_mod
from guarden import manifest as manifest_mod
from guarden import snapshotid as ids

ROUTINE = "timeline"
ON_DEMAND = "number"


@dataclass
class Plan:
    """One target state volume, where its source snapshot is, and whether it has one."""

    volume: str
    source_service: str
    available: bool
    number: int | None = None


def _stamp(now: str) -> str:
    return now.replace("-", "").replace(":", "").replace("T", "-")


def _moment() -> datetime:
    return datetime.now(UTC)


def _state(record) -> list[registry.Volume]:
    return [volume for volume in record.volume_list() if volume.kind == paths.STATE]


def _bulk(record) -> list[registry.Volume]:
    return [volume for volume in record.volume_list() if volume.kind == paths.BULK]


def _save(record) -> None:
    with conf.lock("registry"):
        registry.save(record, users.root_owner())


def snapshot(record, now: str, lines: list[str]) -> None:
    """One **routine** snapshot per state volume, taken while the service runs.

    It does not stop the service: a btrfs subvolume snapshot is atomic, so each volume
    is consistent as of that instant and the service's engine recovers from the clone.
    Every volume is tried before the failures are raised as one: a volume is not kept
    from its snapshot by another one's fault. Data in a podman volume is a failure on a
    gated track, and said on any other.
    """
    _refuse_half_swapped(record)
    state = _state(record)
    if not state:
        lines.append(f"skipped {record.service}: no state volume")
    failed: list[str] = []
    installed = None
    try:
        installed = units.installed(record.service)
        _say_podman_volumes(record, installed, lines, failed)
    except (errors.GuardenError, OSError) as exc:
        failed.append(errors.oneline(str(exc)))
    for volume in state:
        try:
            lines.append(_snapshot_volume(record, volume, now, installed))
        except (errors.GuardenError, OSError) as exc:
            failed.append(errors.oneline(str(exc)))
    for volume in _bulk(record):
        lines.append(f"skipped the bulk volume {volume.name} of {record.service}")
    if failed:
        raise errors.GuardenError("; ".join(failed), errors.HOST_NOT_AS_ASSUMED)


def _say_podman_volumes(
    record, installed: list[unitsource.Unit], lines: list[str], failed: list[str]
) -> None:
    names_found = volumes.podman_volumes(installed)
    if not names_found:
        return
    track = config_mod.load().track(record.environment)
    for name in names_found:
        if track is not None and track.gated:
            failed.append(
                f"the podman volume {name!r} is mounted and no snapshot covers it; declare a "
                f"volume for its data in a manifest, under `bulk:` if it needs no history"
            )
        else:
            lines.append(
                f"skipped the podman volume {name!r} of {record.service}: no snapshot covers it")


def _snapshot_volume(
    record, volume: registry.Volume, now: str, installed: list[unitsource.Unit] | None
) -> str:
    """The `snapshots` lock is held, because snapper finds the volume by its path
    and the path is held in place meanwhile. A volume a purge removed is skipped; one
    that is missing while its configuration stays is an error. A routine snapshot is
    never marked, and the number it produced is recorded so an operator can ask
    `weedr service list --json` what the newest one is.

    A volume that the manifest declares and no unit in `installed` mounts does not hold the
    service's data, and a snapshot of it would say that it does. One the manifest dropped is
    still snapshotted, and that is said: the service writes both files, and they must not
    end its history quietly. `None` is units that could not be read.
    """
    config = volume.config or paths.snapper_config(record.service, volume.name)
    if not servicetree.is_directory(paths.volume(record.service, volume.kind, volume.name)):
        if snapper.configuration_exists(config):
            raise errors.GuardenError(
                f"{record.service}:{volume.name} has the snapper configuration {config} and "
                f"no volume, so it was not snapshotted",
                errors.HOST_NOT_AS_ASSUMED,
            )
        return f"skipped the state volume {volume.name} of {record.service}: purged"
    retired = ""
    if installed and not volumes.is_mounted(record.service, volume.name, installed):
        document = manifest_mod.installed(record)
        if document is None or volume.name in document.state:
            raise errors.GuardenError(
                f"no installed unit mounts the state volume {volume.name}, so the service's "
                f"data is somewhere else and it was not snapshotted",
                errors.HOST_NOT_AS_ASSUMED,
            )
        retired = ", which no installed unit mounts and the manifest no longer declares"
    with volumes.holding_volume(record.service, volume.name):
        snapper.create(config, f"guarden routine {now}", ROUTINE)
        number = snapper.newest_number(config, _present(record.service, volume.name))
    if number is None:
        raise errors.GuardenError(
            f"snapper took a snapshot of {config} and will not list it, so the number "
            f"recorded for {record.service}:{volume.name} would be a guess",
            errors.HOST_NOT_AS_ASSUMED,
        )
    volume.snapshots = number
    return f"snapshotted {ids.format_id(record.service, volume.name, number)}{retired}"


def _refuse_half_swapped(record) -> None:
    if record.half_swapped():
        raise errors.GuardenError(
            f"a fork or rollback of {record.service} was cut off, so its volumes may be of "
            f"two different times; `weedr service start {record.service}` takes it back",
            errors.HOST_NOT_AS_ASSUMED,
        )


def snapshot_services(services: list[str], now: str) -> tuple[list[str], bool]:
    """A routine snapshot of each service, what it skipped, and whether one failed."""
    lines: list[str] = []
    failed = False
    for name in services:
        try:
            with conf.lock(f"record-{name}"):
                record = registry.load(name)
                if record is None:
                    continue
                try:
                    snapshot(record, now, lines)
                finally:
                    _save(record)
        except (errors.GuardenError, OSError) as exc:
            failed = True
            sys.stderr.write(f"error: {name}: {errors.oneline(str(exc))}\n")
    return lines, failed


@dataclass(frozen=True)
class Source:
    """Where a fork reads from, and up to when."""

    service: str
    when: datetime | None = None


def parse_source(value: str) -> Source:
    """`--from <service>[@<time>]`, and the `@<time>` is a **time**.

    spec 8.4 step 1: the source snapshot is "the one at or before the
    `--from <service>@<timestamp>` time", and §8.6 gives the reason a number is
    not accepted in its place — a service with several state volumes has a
    different number in each configuration, and no single number names the whole
    set. A bare number is therefore rejected rather than resolved to seconds
    since the epoch, which would answer `1970-01-01T00:00:41Z` with a confident
    and wrong set. (spec 8.4's own synopsis writes `@<number>`; this is the
    step-1 reading and the §8.6 rule, which agree with each other and not with
    the synopsis.)
    """
    service_name, at, part = value.partition("@")
    if not at:
        return Source(service=names.validate(service_name, "--from service"))
    if not part:
        raise errors.GuardenError(f"--from {value!r} has an '@' and nothing after it")
    when = snapper.moment_of(part)
    if when is None:
        raise errors.GuardenError(
            f"--from {value!r} names the moment {part!r}, which is not a time. A number "
            f"never names a set, because a service with several state volumes has a "
            f"different snapshot number in each configuration; write the time instead, "
            f"as 2026-09-29T18:03:11Z"
        )
    return Source(service=names.validate(service_name, "--from service"), when=when)


def lineage_of(resolved) -> Source:
    """The source a fork takes when `--from` is absent, from the track's row.

    spec 8.3: lineage is `fork_from`, a **field on the track**, and never the
    track's name. Nothing in guarden branches on the words `production`,
    `staging` and `preview`, so a fourth track forking from a fourth row is a
    configuration change and not a change to this file. A track with an empty
    `fork_from` starts empty, which is what makes a production service unable to
    fork from staging unless an operator types it.
    """
    fork_from = resolved.track.fork_from
    if not fork_from:
        raise errors.GuardenError(
            f"the {resolved.track.name!r} track has an empty fork_from, so it starts empty; "
            f"an operator who wants a fork anyway names the source with --from, which is "
            f"root only and off the guarden rule",
            errors.HOST_NOT_AS_ASSUMED,
        )
    workload = names.workload_of(resolved.name, resolved.track.name)
    return Source(service=f"{workload}-{fork_from}")




class _Units:
    """The units of the service or instance a fork or rollback works on."""

    def __init__(self, resolved) -> None:
        self._resolved = resolved
        self._was_running: list[str] | None = None
        self._linked: list[str] = []
        self.said = ""

    def stop(self) -> None:
        """Stop them, for a boot too: what comes next may be cut off."""
        name, ref = self._resolved.name, self._resolved.escaped_ref
        self._linked = runner.linked_units(name, ref)
        self._was_running = runner.running_units(name, ref)
        runner.stop_units(name, ref)
        runner.autostart(name, ref, [])

    def start_again(self) -> None:
        """Start what ran when it was stopped, and nothing that did not."""
        if self._was_running is None:
            return
        name, ref = self._resolved.name, self._resolved.escaped_ref
        label = _label(self._resolved)
        command = f"start it with `weedr service start {label}`"
        try:
            runner.autostart(name, ref, self._linked)
            if not self._was_running:
                self.said = f"{label} was stopped before and stays stopped; {command}"
                return
            runner.start_units(name, ref, only=self._was_running)
        except (errors.GuardenError, OSError) as exc:
            raise errors.GuardenError(
                f"{label} does not run as it did: {errors.oneline(str(exc))}; {command}",
                errors.HOST_NOT_AS_ASSUMED,
            ) from exc
        self.said = f"started {label} again"
        idle = sorted(set(self._linked) - set(self._was_running))
        if idle:
            self.said += f", without {', '.join(idle)}, which did not run before; {command}"


def _label(resolved) -> str:
    return f"{resolved.name}/{resolved.ref}" if resolved.ref else resolved.name


@contextmanager
def _acting(resolved, *sources: str) -> Iterator[_Units]:
    """The locks one fork or rollback holds, and the units it may stop.

    The units that ran are started again once the records are free, whether the block
    succeeded or not: a start probes images and writes the record itself. They stay
    stopped, for a boot too, when the exchange could not be taken back.
    """
    take_back(resolved)
    held = _Units(resolved)
    with conf.lock(resolved.deploy_lock):
        try:
            with _records(resolved.name, *sources):
                yield held
        except BaseException:
            if not runner.half_swapped(resolved.name, resolved.escaped_ref):
                try:
                    held.start_again()
                except errors.GuardenError as exc:
                    sys.stderr.write(errors.warn(exc.message) + "\n")
            raise
        held.start_again()


def _records(*services: str):
    return conf.lock(*(f"record-{name}" for name in sorted(set(services))))


def fork(resolved, source: Source, now: str) -> list[str]:
    with _acting(resolved, source.service) as held:
        target = _target_of(resolved)
        state = _state(target)
        if not state:
            raise errors.GuardenError(
                f"{resolved.name} declares no state volume, so there is nothing to fork; a "
                f"bulk volume is created empty and is never a fork source"
            )
        plan = _plan(target, source, state, _seeded(target, resolved.escaped_ref).seed, now)
        warnings = _swap(resolved, target, plan, now, held.stop, fork=True)
        _end_waiting(target, resolved.escaped_ref)
    return [
        f"forked {_label(resolved)} from {source.service}",
        *warnings,
        *_swap_lines(plan),
        held.said,
    ]


def _target_of(resolved):
    """The target's record, once its volumes are where the record says and are its own."""
    target = registry.load(resolved.name)
    if target is None:
        raise errors.GuardenError(
            f"{resolved.name} has no registry entry, so there is nothing to do",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if resolved.escaped_ref and resolved.escaped_ref not in target.instances:
        raise errors.GuardenError(
            f"{resolved.name} has no instance {resolved.ref!r}", errors.HOST_NOT_AS_ASSUMED
        )
    _refuse_planted(resolved, target)
    return target


def _refuse_planted(resolved, target) -> None:
    volumes.refuse_planted(resolved.name, target, resolved.escaped_ref)
    for volume in target.volume_list():
        path = paths.volume(resolved.name, volume.kind, volume.name, resolved.escaped_ref)
        if path.name in servicetree.names(path.parent) and not servicetree.is_directory(path):
            raise errors.GuardenError(
                f"{path} is not a directory, so it is not a volume and nothing was moved",
                errors.HOST_NOT_AS_ASSUMED,
            )


def _plan(
    target, source: Source, state: list[registry.Volume], seed: dict, now: str
) -> list[Plan]:
    """Resolve every target state volume against the source, or explain why not.

    The source's own registry decides which volumes it has, and a target volume
    the source does not declare resolves to nothing. A source with a volume but
    no snapshot gets **one taken** — an on-demand, `number`-tagged snapshot,
    which is what makes it protectable by a mark and is not a routine snapshot
    and does not go in the ladder.
    """
    source_record = registry.load(source.service)
    if source_record is None:
        raise errors.GuardenError(
            f"the fork source {source.service} has no registry entry",
            errors.HOST_NOT_AS_ASSUMED,
        )
    _refuse_half_swapped(source_record)
    runner.refuse_unseeded(source_record)
    available = {volume.name for volume in _state(source_record)}
    moment = source.when or _moment()
    plan: list[Plan] = []
    for volume in state:
        config = paths.snapper_config(source.service, volume.name)
        entry = Plan(
            volume=volume.name, source_service=source.service, available=volume.name in available
        )
        if not entry.available:
            plan.append(entry)
            continue
        recorded = seed.get(volume.name)
        with volumes.holding_volume(source.service, volume.name):
            if source.when is not None:
                entry.number = snapper.newest_at_or_before(
                    config, moment, _present(source.service, volume.name)
                )
            else:
                entry.number = _newest_or_take(
                    config, recorded, source.service, volume.name, now,
                    volumes.taken_of_live(source.service, volume.name),
                )
        plan.append(entry)
    return plan


def _present(service_name: str, volume: str) -> Callable[[int], bool]:
    return lambda number: servicetree.is_directory(paths.snapshot(service_name, volume, number))


def _newest_or_take(
    config: str, recorded, source: str, volume: str, now: str, present: Callable[[int], bool]
) -> int | None:
    """The source's newest snapshot, taking one first when it is not fresh enough.

    spec 8.5: a fork takes a snapshot when the source has none newer than the
    target's recorded seed, so the base is a fresh `number`-tagged one and the
    mark has something to protect. A service with no recorded seed takes the
    source's newest, and a source with no snapshots at all is the case that takes
    one.

    The comparison is only made against a seed of the **same** source and volume:
    a recorded seed names a snapshot in somebody else's configuration, and its
    number there says nothing about how fresh this one is.

    `present` leaves out what was taken before the source was last forked or rolled
    back: that is the data the source was made to give up.
    """
    newest = snapper.newest_number(config, present)
    stale = (
        recorded is not None
        and recorded.service == source
        and recorded.volume == volume
    )
    if newest is not None and (not stale or newest > recorded.number):
        return newest
    snapper.create(config, f"guarden fork source {now}", ON_DEMAND)
    return snapper.newest_number(config, present)


def _validate(plan: list[Plan], name: str) -> None:
    """The refusal that changes nothing, naming every volume without a snapshot."""
    missing = [entry.volume for entry in plan if not entry.number]
    if not missing:
        return
    absent = ", ".join(
        f"{entry.volume}"
        + (
            ""
            if entry.available
            else f" (not declared by {entry.source_service!r})"
        )
        for entry in plan
        if not entry.number
    )
    resolved = ", ".join(
        f"{entry.volume}@{entry.number}" for entry in plan if entry.number
    )
    raise errors.GuardenError(
        f"the snapshot set for {name} is incomplete: no snapshot for {absent}; the rest "
        f"resolved to [{resolved}] and nothing was changed",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _seeded(target, escaped: str | None):
    """What carries the seed: the service's own record, or one instance's entry in it."""
    return target.instances[escaped] if escaped else target


def _end_waiting(target, escaped: str | None) -> None:
    """The creation's seeding is settled, so its units may start and no deploy seeds again."""
    holder = _seeded(target, escaped)
    if holder.unseeded:
        holder.unseeded = False
        _save(target)


def _swap(
    resolved,
    target,
    plan: list[Plan],
    now: str,
    stop: Callable[[], None] | None = None,
    fork: bool = False,
) -> list[str]:
    """Every state volume of the target replaced by its clone.

    A fork also replaces every bulk volume by an empty one, because what those held
    belongs to the data that is gone. A rollback leaves them: they are the same
    service's, and a time does not select a state of them.

    With no `stop` the volumes are new: no unit has run on them, and what
    they held is dropped rather than kept beside them. The units are stopped **before**
    a subvolume is renamed, because a running container writing into a subvolume that is
    being moved is a data problem and not a cosmetic one.

    What the exchange is about to do is in the record before the first rename, and leaves
    it with the last: a run that is killed between the two is taken back by the next
    start, deploy, fork or rollback, and until then nothing starts the units.
    """
    _validate(plan, resolved.name)
    escaped = resolved.escaped_ref
    owner = users.service_owner(target.service)
    live = {
        f"{volume.kind}.{volume.name}": paths.volume(
            resolved.name, volume.kind, volume.name, escaped
        )
        for volume in [*_state(target), *(_bulk(target) if fork else [])]
    }
    parents = sorted({path.parent for path in live.values()})

    warnings: list[str] = []
    with volumes.workshop(resolved.name) as shop:
        for entry in plan:
            place = shop / f"{paths.STATE}.{entry.volume}"
            warnings.extend(_clone(entry, place, owner, resolved.name))
        for volume in _bulk(target) if fork else []:
            volumes.create_subvolume(shop / f"{paths.BULK}.{volume.name}", owner)
        if stop is not None:
            stop()
        holder = _seeded(target, escaped)
        holder.swap = {
            key: _free_aside(path, _stamp(now)) if servicetree.is_directory(path) else ""
            for key, path in live.items()
        }
        asides = [live[key].with_name(aside) for key, aside in holder.swap.items() if aside]
        _save(target)
        begun = done = False
        try:
            try:
                with volumes.holding(owner, *parents):
                    _refuse_planted(resolved, target)
                    _refuse_taken(asides)
                    begun = True
                    _exchange(shop, live, holder.swap)
                    done = True
            finally:
                if done:
                    _settle(target, holder, _seed_of(plan) if fork else holder.seed)
        except BaseException as failure:
            if holder.swap:
                try:
                    if begun:
                        _move_back(resolved, target, shop)
                    _settle(target, holder, holder.seed)
                except (errors.GuardenError, OSError) as exc:
                    raise errors.GuardenError(
                        f"{failure}; and it could not be taken back: "
                        f"{errors.oneline(str(exc))}; {_label(resolved)} stays stopped until "
                        f"`weedr service start {_label(resolved)}` takes it back",
                        errors.HOST_NOT_AS_ASSUMED,
                    ) from failure
            raise
    if stop is None:
        for aside in asides:
            volumes.discard(aside)
    return warnings


def _refuse_taken(asides: list[Path]) -> None:
    for aside in asides:
        if aside.name in servicetree.names(aside.parent):
            raise errors.GuardenError(
                f"{aside} is in the way, so nothing was moved", errors.HOST_NOT_AS_ASSUMED
            )


def _exchange(shop: Path, live: dict[str, Path], swap: dict[str, str]) -> None:
    """Every live volume renamed aside, then every new one renamed into its place.

    Moving them all aside **before** placing anything is what makes the failure path a
    restore rather than a merge: at no point are two different instants live under the
    same names. The snapshots follow last, and never pass through the shop, which is
    emptied by the next run.
    """
    for key, path in live.items():
        if swap[key]:
            servicetree.move(path, path.with_name(swap[key]))
    for key, path in live.items():
        servicetree.move(shop / key, path)
    for key, path in live.items():
        if swap[key] and _is_state(key):
            _hand_over_snapshots(path.with_name(swap[key]), path)


def _is_state(key: str) -> bool:
    return key.startswith(f"{paths.STATE}.")


def _hand_over_snapshots(old: Path, new: Path) -> None:
    """The snapshots of a volume, moved to the one that is in its place now.

    btrfs renames no subvolume over another one, so the clone's own empty one goes first.
    """
    if servicetree.is_directory(old / paths.SNAPSHOTS):
        servicetree.remove(new / paths.SNAPSHOTS)
        if not servicetree.move(old / paths.SNAPSHOTS, new / paths.SNAPSHOTS):
            raise errors.GuardenError(
                f"{old / paths.SNAPSHOTS} is gone", errors.HOST_NOT_AS_ASSUMED
            )


def _hand_back_snapshots(new: Path, old: Path) -> None:
    """Refused when neither volume has snapper's own directory: the service may have
    renamed it, and `new` is destroyed next."""
    volumes.refuse_planted_snapshots(new)
    volumes.refuse_planted_snapshots(old)
    if servicetree.is_directory(old / paths.SNAPSHOTS) or not servicetree.is_directory(new):
        return
    if not servicetree.move(new / paths.SNAPSHOTS, old / paths.SNAPSHOTS):
        raise errors.GuardenError(
            f"neither {new} nor {old} has a {paths.SNAPSHOTS}; put it back in {old}",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _move_back(resolved, target, shop: Path) -> None:
    """Every volume the record says was moved aside, back in its place.

    It can be cut off and run again. A volume that is still aside was moved, so what is
    in its place is the clone, or an empty one a later command made; a volume that is not
    aside was never moved or is back already. One that had nothing in its place before
    has nothing to come back. The snapshots go back first: what is moved to the shop is
    destroyed.
    """
    escaped = resolved.escaped_ref
    swap = {}
    for key, aside in _seeded(target, escaped).swap.items():
        kind, volume = key.split(".", 1)
        swap[paths.volume(resolved.name, kind, volume, escaped)] = (key, aside)
    parents = sorted({path.parent for path in swap})
    with volumes.holding(users.service_owner(target.service), *parents):
        for path, (key, aside) in swap.items():
            back = path.with_name(aside) if aside else None
            if back is not None and not servicetree.is_directory(back):
                if not servicetree.is_directory(path):
                    raise errors.GuardenError(
                        f"neither {path} nor {back} is there", errors.HOST_NOT_AS_ASSUMED
                    )
                continue
            if back is not None and _is_state(key):
                _hand_back_snapshots(path, back)
            servicetree.move(path, shop / key)
            if back is not None:
                servicetree.move(back, path)


def _settle(target, holder, seed: dict[str, registry.Seed]) -> None:
    """The record without the swap, once the renames are on the disk to stay.

    snapperd keeps a volume open by its inode, so until it ends it lists and snapshots
    the one that was moved aside.
    """
    swap, before = holder.swap, holder.seed
    tool.run(["btrfs", "filesystem", "sync", str(paths.SERVICES)])
    try:
        with conf.lock("snapshots"):
            snapper.end_daemon()
    except errors.GuardenError as exc:
        sys.stderr.write(errors.warn(exc.message) + "\n")
    holder.swap, holder.seed = {}, seed
    try:
        _save(target)
    except BaseException:
        holder.swap, holder.seed = swap, before
        raise


def take_back(resolved) -> None:
    """Undo the exchange a killed fork or rollback left half-made, if there is one."""
    name, escaped = resolved.name, resolved.escaped_ref
    if not runner.half_swapped(name, escaped):
        return
    with conf.lock(f"record-{name}"):
        target = registry.load(name)
        if target is None or not target.half_swapped(escaped):
            return
        runner.stop_units(name, escaped)
        with volumes.workshop(name) as shop:
            _move_back(resolved, target, shop)
            holder = _seeded(target, escaped)
            _settle(target, holder, holder.seed)
    sys.stderr.write(
        errors.warn(
            f"a fork or rollback of {_label(resolved)} was cut off; its volumes are what "
            f"they were before it"
        )
        + "\n"
    )


def _free_aside(live: Path, stamp: str) -> str:
    """`<volume>.replaced.<timestamp>`, and never a name already in the way: two
    forks in one second each keep what they replaced."""
    taken = servicetree.names(live.parent)
    name = f"{live.name}{volumes.REPLACED}{stamp}"
    counter = 0
    while name in taken:
        counter += 1
        name = f"{live.name}{volumes.REPLACED}{stamp}-{counter}"
    return name


def _clone(entry: Plan, place: Path, owner: tuple[int, int], target_name: str) -> list[str]:
    """The clone as a state volume: snapper's own subvolume in it, and the payload.

    **A btrfs subvolume snapshot does not carry a nested subvolume.** The clone
    therefore arrives holding an **empty plain directory** named `.snapshots`, and
    snapper refuses the configuration on the next command with `IO Error (.snapshots is
    not a btrfs subvolume).` — measured. This makes what `snapper create-config` makes: a
    subvolume, `root:root`, `0750`. Whatever else the name holds is not snapper's.

    **The payload directory exists and is owned**, because it is what the container
    mounts. A source whose data was at the root has no payload in its snapshot, and the
    empty one made here is the volume the operator has to move the data into.
    """
    volumes.clone(entry.source_service, entry.volume, entry.number, place, owner)
    unknown = volumes.remap_tree(place, entry.source_service, target_name)
    snapshots = place / paths.SNAPSHOTS
    servicetree.remove(snapshots)
    servicetree.create_subvolume(snapshots, (0, 0), snapper.SNAPSHOTS_MODE)
    payload = place / paths.DATA
    servicetree.make_directory(payload, owner)
    volumes.own(payload, owner)
    if unknown:
        return [
            errors.warn(
                f"{unknown} entries in the clone of {entry.source_service}:{entry.volume} "
                f"have an owner or group that is not {entry.source_service}'s, so {target_name} "
                f"gets them with the owner they had"
            )
        ]
    return []


def _seed_of(plan: list[Plan]) -> dict[str, registry.Seed]:
    """The seed, per state volume, from the source it was cloned from.

    The snapshot is the **source's** — that is the one that has to survive, and
    the one `stakes list` reports as protected because a service names it here.
    """
    return {
        entry.volume: registry.Seed(
            service=entry.source_service, volume=entry.volume, number=entry.number
        )
        for entry in plan
    }


def _swap_lines(plan: list[Plan]) -> list[str]:
    return [
        f"cloned {entry.source_service}:{entry.volume}@{entry.number}"
        for entry in plan
        if entry.number
    ]


def seed_new(resolved, now: str) -> list[str]:
    """The fork the creation of a service or an instance makes, from the track's
    `fork_from` row.

    spec 5.3 step 12. Not `fork()`: nothing it replaces is worth keeping and there is
    nothing to stop, because this command created the volumes and no unit has run on
    them. The caller says so: over a volume that was there before, this would destroy
    it. It takes no deploy lock, because whoever deploys already holds it in the process
    that called this one. A source that lacks a volume seeds none of them, because a
    snapshot set is never completed from another moment. A source of another project
    seeds nothing: a workload's name is free to whoever deploys it first on a track, and
    its data is not. A track that lost its `fork_from` since a seeding failed seeds nothing.
    """
    source = lineage_of(resolved) if resolved.track.fork_from else None
    with _records(resolved.name, *([source.service] if source else [])):
        target = _target_of(resolved)
        said = (
            _seed(resolved, target, source, now)
            if source
            else [
                f"the {resolved.track.name!r} track names no fork source any more, so "
                f"{_label(resolved)} starts empty"
            ]
        )
        _end_waiting(target, resolved.escaped_ref)
    return said


def _seed(resolved, target, source: Source, now: str) -> list[str]:
    state = _state(target)
    if not state:
        return []
    origin = registry.load(source.service)
    if origin is None:
        return [
            f"the fork source {source.service} has no registry entry, so "
            f"{_label(resolved)} starts empty"
        ]
    if origin.project != target.project:
        return [
            f"the fork source {source.service} belongs to another project, so "
            f"{_label(resolved)} starts empty"
        ]
    lacking = sorted({one.name for one in state} - {one.name for one in _state(origin)})
    if lacking:
        return [
            f"the fork source {source.service} declares no state volume "
            f"{', '.join(lacking)}, so {_label(resolved)} starts empty"
        ]
    plan = _plan(target, source, state, _seeded(target, resolved.escaped_ref).seed, now)
    warnings = _swap(resolved, target, plan, now, fork=True)
    return [
        f"forked {_label(resolved)} from {source.service}",
        *warnings,
        *_swap_lines(plan),
    ]


def rollback(resolved, when: datetime, now: str) -> list[str]:
    """A stop, a swap and a start. It restores **data** and nothing else.

    Refused for a preview: nothing snapshots an instance's own volumes, and the
    snapshots of the service are not its data.

    Refused outright on a track with `gated = true`, with no flag that overrides
    it: the verb is not on the `guarden` sudoers rule at all, so this is a
    refusal an operator can only lift by conceding, in their own judgement, that
    rolling back production is the wrong next action.
    """
    take_back(resolved)
    if resolved.track.kind == "instance":
        raise errors.GuardenError(
            f"{_label(resolved)} is on the instance track {resolved.track.name!r}, and the "
            f"volumes of an instance are not snapshotted, so there is nothing to roll back "
            f"to; remove the instance and deploy it again to seed it anew"
        )
    if resolved.track.gated:
        raise errors.GuardenError(
            f"{resolved.name} is on the gated track {resolved.track.name!r}, so a rollback "
            f"is refused; there is no flag that overrides it, and the verb is on no sudoers "
            f"rule. An operator who wants it does it by hand, deliberately.",
            errors.HOST_NOT_AS_ASSUMED,
        )
    with _acting(resolved) as held:
        target = _target_of(resolved)
        state = _state(target)
        if not state:
            raise errors.GuardenError(
                f"{resolved.name} declares no state volume, so there is nothing to roll back; "
                f"a bulk volume is never a rollback source"
            )
        plan = []
        for volume in state:
            config = volume.config or paths.snapper_config(resolved.name, volume.name)
            with volumes.holding_volume(resolved.name, volume.name):
                number = snapper.newest_at_or_before(
                    config, when, _present(resolved.name, volume.name)
                )
            plan.append(
                Plan(
                    volume=volume.name,
                    source_service=resolved.name,
                    available=True,
                    number=number,
                )
            )
        warnings = _swap(resolved, target, plan, now, held.stop)
    return [
        f"rolled {resolved.name} back to {_describe(plan)}",
        *warnings,
        *_swap_lines(plan),
        held.said,
    ]


def _describe(plan: list[Plan]) -> str:
    return ", ".join(
        f"{entry.volume}@{entry.number}" for entry in plan if entry.number
    ) or "nothing"




def immutable(snapshot: ids.SnapshotId, reason: str) -> str:
    """The escalation, and both halves in one call.

    `chattr +i` on the snapshot's subvolume makes the btrfs delete ioctl return
    `EPERM`, which no `NUMBER_LIMIT`, `FREE_LIMIT` or `SPACE_LIMIT` overrides,
    and btrfs does not inherit immutability into a new subvolume so a fork still
    works. It is **not** a pin: pinning is a *retention* act that raises the
    snapshot to `important=yes` under the number cleaner, which respects it up to
    a budget, while this is a *deny* that also aborts the whole cleanup for its
    configuration.

    **A flag without a record is an escalation nobody can find later and a record
    without a flag is a lie**, so the verb sets the flag and writes the record
    together and `mutable` clears both. One escalation per volume at a time: a
    second is refused rather than overwriting the first record, which would make
    `mutable` clear a snapshot nobody asked about.
    """
    with conf.lock(f"record-{snapshot.service}"):
        record = _for(snapshot)
        if snapshot.volume in record.immutable:
            raise errors.GuardenError(
                f"the {snapshot.volume} volume of {snapshot.service} is already immutable, "
                f"recorded as {record.immutable[snapshot.volume]!r}; the record is one per "
                f"volume, so a second escalation would make the first unfindable",
                errors.HOST_NOT_AS_ASSUMED,
            )
        _escalate(snapshot)
        record.immutable[snapshot.volume] = reason
        _save(record)
    return f"immutable {snapshot}: {reason}"


def mutable(snapshot: ids.SnapshotId) -> str:
    """Clear the flag and the record together, for the same reason."""
    with conf.lock(f"record-{snapshot.service}"):
        record = _for(snapshot)
        if snapshot.volume not in record.immutable:
            raise errors.GuardenError(
                f"{snapshot} is not recorded as immutable in {paths.registry(snapshot.service)}; "
                f"the flag and the record always agree, so there is nothing to clear",
                errors.HOST_NOT_AS_ASSUMED,
            )
        _withdraw(snapshot)
        record.immutable.pop(snapshot.volume, None)
        _save(record)
    return f"mutable {snapshot}"


def _escalate(snapshot: ids.SnapshotId) -> None:
    """`chattr +i`, and the read-only property cleared first because a flag is a
    write.

    **snapper marks every snapshot's own subvolume read-only** — measured.
    "btrfs does not make a snapshot read-only" is true of `btrfs subvolume
    snapshot`, not of snapper, which sets the property itself:
    `btrfs property get <volume>/.snapshots/1/snapshot ro` answers `ro=true`.
    `chattr +i` on a read-only subvolume answers `Read-only file system while
    setting flags` and exits 1, so the flag is cleared, the escalation is set, and
    the flag is what then makes `snapper -c <config> delete <number>` answer
    `Deleting snapshot failed.` — which is the whole of what the verb is for, and
    which no `NUMBER_LIMIT`, `FREE_LIMIT` or `SPACE_LIMIT` overrides.
    """
    with volumes.holding_volume(snapshot.service, snapshot.volume):
        subvolume = _the_subvolume(snapshot)
        tool.run(["btrfs", "property", "set", str(subvolume), "ro", "false"])
        tool.run(["chattr", "+i", str(subvolume)])


def _withdraw(snapshot: ids.SnapshotId) -> None:
    """The flag off and the read-only property back on, which is the state snapper
    made it in and the only state a snapshot is snapper's to be in."""
    with volumes.holding_volume(snapshot.service, snapshot.volume):
        subvolume = _the_subvolume(snapshot)
        tool.run(["chattr", "-i", str(subvolume)])
        tool.run(["btrfs", "property", "set", str(subvolume), "ro", "true"])


def _the_subvolume(snapshot: ids.SnapshotId) -> Path:
    """The snapshot's subvolume, and a refusal when it is not there.

    A record for a snapshot that does not exist is a lie in the direction the
    other half of this rule forbids: the flag and the record are set together, and
    a record naming a number snapper has never heard of is exactly as unfindable
    as a flag nobody wrote down.
    """
    target = paths.snapshot(snapshot.service, snapshot.volume, snapshot.number)
    if not servicetree.is_directory(target):
        raise errors.GuardenError(
            f"{snapshot} is not a subvolume on this host: {target} is not there, so there "
            f"is nothing to flag and nothing to record",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return target


def _for(snapshot: ids.SnapshotId):
    record = registry.load(snapshot.service)
    if record is None:
        raise errors.GuardenError(
            f"{snapshot.service} has no registry entry, so {snapshot} is not a snapshot this "
            f"host holds",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return record
