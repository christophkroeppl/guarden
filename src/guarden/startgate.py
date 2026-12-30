"""Whether a service may start: the gate's answer asked, recorded, and said in the words
that tell an operator what to plant."""

from __future__ import annotations

import sys

from guarden import (
    conf,
    credentials,
    edges,
    errors,
    gate,
    images,
    names,
    registry,
    runner,
    service,
    unitsource,
)


def check(resolved: names.Resolved, record: registry.Registry, now: str) -> str:
    """Record what the gate answers now and return its state; a blocked one is refused."""
    verdict = _verdict(resolved, record, now)
    _tell(record, verdict, now)
    if verdict.state == gate.BLOCKED:
        raise errors.GuardenError(
            f"{resolved.name} is on the gated track {resolved.track.name!r} and cannot start: "
            f"{verdict.reason}{_plant_tail(resolved.name, verdict)}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return verdict.state


def refuse_unstartable(
    resolved: names.Resolved, record: registry.Registry, now: str,
    requests: list[str] | None = None,
) -> None:
    """Record the gate's answer for a start, and refuse one whose credentials are not there.
    `requests` are those of units a deploy has not installed. While a deploy is not finished,
    the schema in the home is not that of what is installed, which still boots unless its own
    units ask for what is missing."""
    verdict = _start_verdict(resolved, record, now, requests)
    _tell(record, verdict, now)
    if verdict.state == gate.BLOCKED:
        held = record.deployment(resolved.escaped_ref)
        unfinished = held is not None and held.ingest and not held.source_hash
        refused = {*verdict.unsatisfied, *verdict.uncomposed}
        if not unfinished or any(
            key in refused or not credentials.planted(resolved.name, key)
            for key in gate.unit_requests(resolved.name, resolved.escaped_ref)
        ):
            runner.autostart(resolved.name, resolved.escaped_ref, [])
        raise errors.GuardenError(
            f"{resolved.name} cannot start: {verdict.reason}"
            f"{_plant_tail(resolved.name, verdict)}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    _refuse_unplanted(resolved.name, verdict)


def ready(resolved: names.Resolved, now: str, rendered: dict[str, unitsource.Unit] | None,
          outcome: service.Outcome) -> None:
    """Refuse, before a deploy changes anything, what the start would refuse after it."""
    unbuilt = outcome.builds - set(images.held(resolved.name)) if outcome.builds else ()
    if unbuilt:
        raise errors.GuardenError(
            f"{resolved.name}: {', '.join(sorted(map(images.declared, unbuilt)))} was not "
            f"built from this tree",
            errors.HOST_NOT_AS_ASSUMED,
        )
    refuse_unstartable(
        resolved, registry.require(resolved.name), now,
        None if rendered is None else gate.requests_of(rendered.values()),
    )
    service.refuse_legacy_volumes(resolved.name, resolved.escaped_ref)


def _verdict(resolved, record, now: str, requests: list[str] | None = None) -> gate.Verdict:
    return gate.evaluate(
        resolved.name, gate.schema_for(resolved.name, record.app), resolved.track.gated,
        now, edges.url_keys(record), requests,
    )


def _tell(record: registry.Registry, verdict: gate.Verdict, now: str) -> None:
    gate.write(record, verdict, now)
    for warning in verdict.warnings:
        sys.stderr.write(f"{warning}\n")


def _start_verdict(
    resolved, record, now: str, requests: list[str] | None = None
) -> gate.Verdict:
    """The gate's answer for a start, asked again once a missing URL is composed: the
    record and the planted password are all that takes.

    Every blob the units ask for goes into the service's podman store first, so the
    containers of this start are created with the values the gate has judged, however a
    blob got there. A blob no unit asks for cannot stop the start.
    """
    if requests is None:
        requests = gate.unit_requests(resolved.name, resolved.escaped_ref)
    for key in requests:
        with conf.lock("creds"):
            credentials.store(resolved.name, key)

    verdict = _verdict(resolved, record, now, requests)
    if not verdict.uncomposed:
        return verdict
    with conf.lock(f"record-{resolved.name}"):
        edges.compose_urls(registry.require(resolved.name))
    return _verdict(resolved, record, now, requests)


def _refuse_unplanted(name: str, verdict: gate.Verdict) -> None:
    """Refuse a start whose units ask for a credential nothing planted, on either track.

    The podman secret does not exist, so the container cannot be created: the host is
    not in the state the request assumed and the answer is exit `1` (spec 1.2, §6.6).
    One line, and it names every key and the command that plants each.
    """
    if not verdict.unsatisfied and not verdict.uncomposed:
        return
    keys = ", ".join([*verdict.unsatisfied, *verdict.uncomposed])
    raise errors.GuardenError(
        f"{name} cannot start: the unit asks for {keys} and no value is planted for it"
        f"{_plant_tail(name, verdict)}",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _plant_tail(name: str, verdict: gate.Verdict) -> str:
    """The sentence that tells an operator what to plant, or nothing to plant.

    One command per key, because `weedr secret set` takes one key and a comma-joined
    list would be a command that does not parse. A composed credential is guarden's
    to write, so it is the start that restores it.
    """
    tail = ""
    if verdict.unsatisfied:
        commands = " then ".join(
            f"`weedr secret set {name} {key}`" for key in verdict.unsatisfied)
        tail = f"; {commands} plants it, and this verb re-checks"
    if verdict.uncomposed:
        tail += f"; `weedr service start {name}` composes {', '.join(verdict.uncomposed)} again"
    return tail
