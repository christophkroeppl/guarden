"""A service's units in its own user manager: stop, start, what runs, and what a boot starts."""

from __future__ import annotations

import os
import sys
from collections.abc import Collection, Iterable

from guarden import conf, errors, gate, registry, servicetree, tool, units, unitsource, users


def _user_units(
    name: str, suffix: str, escaped_ref: str | None = None
) -> list[str]:
    directory = units.user_unit_dir(name, escaped_ref)
    return [
        unit
        for unit in unitsource.installed(directory, suffix)
        if servicetree.is_regular(directory / unit)
    ]


def stop_units(name: str, escaped_ref: str | None = None) -> None:
    for suffix in (".path", ".service"):
        for unit in _user_units(name, suffix, escaped_ref):
            _unit(name, "stop", unit)
    for unit in units.units_of(name, escaped_ref):
        _unit(name, "stop", units.entry_stem(unit, escaped_ref))
    for pod in units.pods_of(name, escaped_ref):
        _unit(name, "stop", f"{units.entry_stem(pod, escaped_ref)}-pod")


def _identity_stems(name: str, escaped_ref: str | None, record) -> set[str]:
    """The entered stems that belong to this identity: the slot's own units
    for a base service, or one instance's entered units for a preview.

    Mirrors the sweep's model: a preview's stems are derived from its own
    directory through `entry_stem`, and the base identity is what is left in
    the slot directory once every instance's stems are taken out. Previews
    share one wants directory, so pruning must never reach another
    identity's names — pointing into the generator directory alone does not
    make a link this identity's.
    """
    def stems(ref: str | None) -> set[str]:
        return {*units.units_of(name, ref), *units.pods_of(name, ref)}

    if escaped_ref:
        return {
            units.entry_stem(stem, escaped_ref)
            for stem in stems(escaped_ref)
        }
    others: set[str] = set()
    if record is not None:
        for ref in record.instances:
            others |= {
                units.entry_stem(stem, ref) for stem in stems(ref)
            }
    return stems(None) - others


def _identity_link_names(name: str, escaped_ref: str | None, record) -> set[str]:
    names: set[str] = set()
    for stem in _identity_stems(name, escaped_ref, record):
        names |= {stem, f"{stem}.service", f"{stem}-pod.service"}
    names.update(unitsource.installed(units.user_unit_dir(name, escaped_ref), ".path"))
    return names


def autostart(name: str, escaped_ref: str | None, wanted: Iterable[str]) -> None:
    """Make this identity's boot links equal `wanted`, and no others.

    A unit is linked for boot exactly while guarden wants it to run: `start`
    links what it started, `stop` links nothing, and an ingest or a start whose
    gate is closed unlinks what is there. Containers pull their pod in
    (`BindsTo=` in the generated unit), so pods are never linked themselves.
    A recorded blocked gate adds no links: the next start that passes the
    gate links them again. Nor does a swap that was cut off, so no boot starts
    a service on volumes of two different times.

    Generated units refuse `systemctl enable` ("transient or generated") and
    the generator makes no wants links, so the link is made by hand: named by
    unit, pointing at the generator's output for `.service` units (recreated
    at every manager start) and at the unit file for `.path` units. Only
    names belonging to this identity are ever pruned — previews share one
    wants directory, and another instance's links are not this identity's to
    remove. The old suffix-less self-links (`web -> web`) belong to the
    identity that owns the stem and are removed like any other managed link.
    """
    owner = users.service_owner(name)
    record = registry.load(name)
    wants_dir = units.user_unit_dir(name) / "default.target.wants"
    servicetree.make_directory(wants_dir, owner)
    servicetree.own(wants_dir, owner)
    generator = f"/run/user/{owner[0]}/systemd/generator"
    links: dict[str, str] = {}
    if not gate.is_blocked(record) and not half_swapped(name, escaped_ref):
        for unit in wanted:
            if unit.endswith(".path"):
                links[unit] = str(units.user_unit_dir(name, escaped_ref) / unit)
            else:
                links[unit] = f"{generator}/{unit}"
    known = _identity_link_names(name, escaped_ref, record)
    for entry_name in servicetree.names(wants_dir):
        if entry_name in links or entry_name not in known:
            continue
        entry = wants_dir / entry_name
        if entry.is_symlink():
            servicetree.remove(entry)
    for unit, target in links.items():
        servicetree.link(wants_dir / unit, target, owner)


def linked_units(name: str, escaped_ref: str | None = None) -> list[str]:
    """The units of this identity that a boot starts."""
    known = _identity_link_names(name, escaped_ref, registry.load(name))
    return [
        entry
        for entry in servicetree.names(units.user_unit_dir(name) / "default.target.wants")
        if entry in known and entry.endswith((".service", ".path"))
    ]


def half_swapped(name: str, escaped_ref: str | None = None) -> bool:
    record = registry.load(name)
    return record is not None and record.half_swapped(escaped_ref)


def refuse_unseeded(record, escaped_ref: str | None = None) -> None:
    """Refuse volumes a creation left empty because it did not get to their seeding. No unit
    has run on them, so the next deploy can still seed them."""
    held = record.deployment(escaped_ref)
    if held is None or not held.unseeded:
        return
    label = f"{record.service}/{held.ref}" if escaped_ref else record.service
    raise errors.GuardenError(
        f"{label} was not seeded when it was created, so its volumes are empty and nothing "
        f"starts it; deploy it again to seed it",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _active_units(name: str) -> set[str] | None:
    """Every active unit name in this service's manager, or None when the
    manager could not be asked (reported, never guessed)."""
    result = units.systemctl_user(
        name, "list-units", "--state=active,activating,reloading", "--no-legend", "--plain",
        "--no-pager",
    )
    if result.returncode == 1 and "Transport endpoint is not connected" in result.stderr:
        return set()
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        sys.stderr.write(
            errors.warn(f"{name}: whether its units run could not be told: {detail}\n")
        )
        return None
    return {
        line.split()[0]
        for line in result.stdout.splitlines()
        if line.split()
    }


def running_units(name: str, escaped_ref: str | None = None) -> list[str]:
    """The full unit names of this identity that run, or are about to."""
    active = _active_units(name)
    if active is None:
        raise errors.GuardenError(
            f"{name}: its user manager does not say which units run, so nothing was stopped",
            errors.HOST_NOT_AS_ASSUMED,
        )
    running = [
        path_unit
        for path_unit in _user_units(name, ".path", escaped_ref)
        if path_unit in active
    ]
    for unit in units.units_of(name, escaped_ref):
        entered = units.entry_stem(unit, escaped_ref)
        if f"{entered}.service" in active:
            running.append(f"{entered}.service")
    return running


def _self_links(name: str) -> list[str]:
    """The old suffix-less self-links (`web -> web`) in the wants directory."""
    wants_dir = units.user_unit_dir(name) / "default.target.wants"
    return [
        entry
        for entry in servicetree.names(wants_dir)
        if (wants_dir / entry).is_symlink() and os.readlink(wants_dir / entry) == entry
    ]


def autostart_links_right(name: str) -> bool:
    """Whether no old self-link survives for this service."""
    return not _self_links(name)


def autostart_repair(name: str) -> None:
    """Repair old self-links for one service; the install phase's upgrade path.

    Only the old broken form is handled: remove every self-link, and put the
    right link in its place for a unit that is active while the recorded gate
    is not blocked. Nothing else is derived from live state — a correct link
    is never removed here, and a service whose manager does not answer is
    reported and left as it is, so the check keeps naming it.
    """
    if not _self_links(name):
        return
    with conf.lock(f"record-{name}"):
        links = _self_links(name)
        record = registry.load(name)
        active = _active_units(name)
        if active is None:
            return
        owner = users.service_owner(name)
        wants_dir = units.user_unit_dir(name) / "default.target.wants"
        for entry in links:
            servicetree.remove(wants_dir / entry)
        if not gate.is_blocked(record):
            generator = f"/run/user/{owner[0]}/systemd/generator"
            for stem in links:
                unit = stem if stem.endswith(".path") else f"{stem}.service"
                if unit not in active:
                    continue
                if unit.endswith(".path"):
                    target = str(units.user_unit_dir(name) / unit)
                else:
                    target = f"{generator}/{unit}"
                servicetree.link(wants_dir / unit, target, owner)


def start_units(
    name: str,
    escaped_ref: str | None = None,
    only: Collection[str] | None = None,
) -> None:
    """The other half of `stop_units`, and in the same user's manager.

    A fork and a rollback are stop/swap/start, so something has to start the
    units again on the way out, and a verb that started them through a different
    mechanism would be a second way to start a service. This starts what the home
    declares and says nothing about a service that declares nothing: whether an
    empty unit directory is a failure is a question for the verb that promises a
    start, and `weedr service start` is the only one. `only` (full unit names)
    restricts the start to that subset — the rollback of a failed fork, which
    must not start units that were not running when it stopped them, and leaves
    the boot links as they are. Every unit is tried before the failures are raised as
    one: a unit is not kept down by another one's.
    """
    record = registry.load(name)
    if record is not None:
        refuse_unseeded(record, escaped_ref)
    if record is not None and record.half_swapped(escaped_ref):
        raise errors.GuardenError(
            f"{name}: a fork or rollback was cut off, so its volumes may be of two different "
            f"times and nothing starts them; `weedr service start <name>[/<ref>]` takes it back",
            errors.HOST_NOT_AS_ASSUMED,
        )
    tool.call(["systemctl", "--user", "--machine", f"{name}@", "daemon-reload"])
    declared = {path_unit: path_unit for path_unit in _user_units(name, ".path", escaped_ref)}
    for unit in units.units_of(name, escaped_ref):
        entered = units.entry_stem(unit, escaped_ref)
        declared[f"{entered}.service"] = entered
    wanted = [unit for unit in declared if only is None or unit in only]
    if only is None:
        _stop_empty_pods(name, escaped_ref)
    failed = []
    for unit in wanted:
        try:
            _unit(name, "start", declared[unit])
        except errors.GuardenError as exc:
            failed.append(exc.message)
    if failed:
        raise errors.GuardenError("; ".join(failed), errors.HOST_NOT_AS_ASSUMED)
    if only is None:
        autostart(name, escaped_ref, wanted)


def _stop_empty_pods(name: str, escaped_ref: str | None) -> None:
    """A pod outlives its containers and keeps the ports, hosts and uids it was made with,
    so one that none of them runs in is made again from the files of today."""
    active = _active_units(name)
    if active is None or any(f"{units.entry_stem(unit, escaped_ref)}.service" in active
                             for unit in units.units_of(name, escaped_ref)):
        return
    for pod in units.pods_of(name, escaped_ref):
        entered = f"{units.entry_stem(pod, escaped_ref)}-pod"
        if f"{entered}.service" in active:
            _unit(name, "stop", entered)


def _unit(name: str, verb: str, unit: str) -> None:
    """One unit in the service's own manager, and exit 5 means one thing per verb.

    A `.container` file in the home is a declaration, not a systemd unit: the unit
    exists once the generator has made one, and until then `systemctl ... stop
    <unit>` answers `Failed to stop <unit>: Unit <unit> not loaded.` and exits 5.
    **For a stop that is the state the verb asked for** — not running is what a
    stop is for — so 5 is not a failure, it is measured, and a fork that refused
    would refuse to clone a volume because of a unit that was never there.

    **For a start the same answer is the opposite of what was asked.** Nothing is
    running and the caller asked for something running, so exit `0` here reports
    work that did not happen, which is the one thing `0` may not mean (spec 1.2).
    The declaration is in the service's own home, so this is not a unit nobody ever
    wrote: either the manager has not reloaded since the units were installed and
    the generator has not run, or the unit is there and the manager will not load
    it. Both are the host not being in the state the request assumed, both are `1`,
    and neither is distinguished from the other by anything guarden can see — so the
    line names the unit and quotes what systemd said rather than guessing which.

    A manager that cannot be reached (exit 1 with "Transport endpoint is not
    connected") means the user's systemd manager is not running — the service was
    never started, so the units are effectively already stopped. For a stop this is
    the desired state. For a start it would be a failure, but start reloads the
    manager first, so this case does not occur there.
    """
    result = tool.call(
        ["systemctl", "--user", "--machine", f"{name}@", verb, "--", unit], limit=tool.LONG_LIMIT
    )
    if result.returncode == 0:
        return
    if result.returncode == 5 and verb == "stop":
        return
    if result.returncode == 1 and verb == "stop":
        stderr = result.stderr.strip()
        if "Transport endpoint is not connected" in stderr:
            return
    detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
    raise errors.GuardenError(
        f"{name}: systemctl {verb} of the unit {unit} exited {result.returncode}"
        + (f": {detail}" if detail else ""),
        errors.HOST_NOT_AS_ASSUMED,
    )
