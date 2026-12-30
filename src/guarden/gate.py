"""The credential gate: a state, and the two tracks it has one for.

A **gate** is not a moment and not a refusal of a deploy (CONTEXT.md, spec 6.6).
A poke to a gated track with a missing credential creates the service, builds it,
installs its units and does **not** start the container; the deploy exits `0`,
because it did everything it was asked to, and `[gate] reason` in the registry says
why. An operator plants the credential and runs `weedr service start`, which
re-evaluates here every time.

**There are exactly two outcomes and no third.** On a track with `gated = true` a
required key that is missing, empty, still prefixed `EXAMPLE-` or still `changeme`
blocks: the verdict is `blocked` and the verb exits `1` naming the key, because it
was asked whether it could start and it cannot. On a track with `gated = false` the
same condition is one `warning:` line naming the key, the verdict is
`not-required`, and the start proceeds. There is no preview with an override and
nothing in guarden produces a fourth outcome.

**A service with no `[gate]` table has never been evaluated**, and that is `null`
in JSON rather than `ready`: a verdict nobody took is not a passing one.

The three states are the ones spec 3.4 records, and the two paths into them are the
two tracks. A gated track mints no value (spec 5.3 step 9) because a generated
value would hide exactly the condition this exists to catch — and a `via: tunnel`
edge plants nothing on either track for the same reason.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from guarden import (
    conf,
    credentials,
    errors,
    paths,
    registry,
    secretschema,
    servicetree,
    units,
    unitsource,
    users,
)
from guarden import manifest as manifest_mod

READY = "ready"
BLOCKED = "blocked"
NOT_REQUIRED = "not-required"

GUARDEN_GROUP = "guarden"

ABSENT = Path("/nonexistent/guarden/nothing")


@dataclass(frozen=True)
class Verdict:
    state: str
    reason: str | None
    warnings: tuple[str, ...] = ()
    unsatisfied: tuple[str, ...] = ()
    uncomposed: tuple[str, ...] = ()


def unit_requests(service: str, escaped_ref: str | None = None) -> list[str]:
    """Every credential the service's own units ask podman for.

    **The unit is the request, and the schema is not the only thing that can
    make one.** The renderer emits `Secret=<KEY>` for a `@sensitive` or
    `@required` key (spec 6.3), and a **template-created service has no schema
    at all** — a template ships quadlet files and nothing else — so its unit can
    name a key the manifest never declared. Nothing plants that key, podman
    refuses the start with a raw `125 no such secret`, and the operator gets a
    runtime error where spec 6.6 promises a gate state.

    So the gate's subject is the **set of requests the service's units make**,
    not the set of keys its schema declares. A key the units ask for and the
    schema does not declare is a request nobody can satisfy, and it is reported
    as one — the same "missing required key" the schema's own required key
    produces, so there is one answer and not two.

    The units are read from the service's own quadlet directory, which is
    where the install put them and where the start reads them from, so the
    gate and the start are asking the same question of the same files. A start of one
    preview asks for the units of that preview alone, its `escaped_ref`: what another
    one lacks does not keep it down.

    A unit that cannot be read is an error that names it: which credentials it
    asks for is unknown, and unknown is not none. A unit that another preview's
    drop took away meanwhile asks for nothing.
    """
    found: list[unitsource.Unit] = []
    directory = units.unit_dir(service, escaped_ref)
    for name in unitsource.installed(directory, ".container"):
        path = directory / name
        body = servicetree.read(path)
        if body is None:
            if name not in servicetree.names(directory):
                continue
            raise errors.GuardenError(
                f"the unit source {path} could not be read: it is not a regular file",
                errors.HOST_NOT_AS_ASSUMED,
            )
        found.append(unitsource.decode(body, path))
    return requests_of(found)


def is_blocked(record: registry.Registry | None) -> bool:
    """Whether the gate's recorded answer holds this service back."""
    return bool(record and record.gate and record.gate.get("state") == BLOCKED)


def requests_of(declared: Iterable[unitsource.Unit]) -> list[str]:
    """The credentials these units ask for, before or after they are installed."""
    wanted: list[str] = []
    for unit in declared:
        for value in unit.get("Container", "Secret"):
            key = value.split(",", 1)[0].strip()
            if not key:
                continue
            credentials.validate_key(key)
            if key not in wanted:
                wanted.append(key)
    return wanted


def evaluate(service: str, schema: secretschema.Schema, gated: bool, now: str,
             derived: Mapping[str, str] | None = None,
             requests: list[str] | None = None) -> Verdict:
    """The verdict for one service, and the lines a caller should print for it.

    `derived` maps each credential guarden composes to the key it is composed from
    (`edges.url_keys`). No operator can plant one, so a missing one is reported as
    its source when that is what is missing, and as uncomposed otherwise. `requests` is
    what the units of a deploy ask for while the installed ones are still the old version's.
    """
    derived = derived or {}
    uncomposed: list[str] = []
    blocked: list[str] = []
    declared = {key.name: key for key in schema.keys}
    asked: list[str] = []
    requested: set[str] = set()
    for key in unit_requests(service) if requests is None else requests:
        requested.add(key)
        if key not in asked:
            asked.append(key)
    for key in schema.keys:
        if key.name not in asked:
            asked.append(key.name)
    for name, source in derived.items():
        wanted = name in requested or (name in declared and declared[name].required)
        if wanted and credentials.value(service, name) is None:
            requested.add(source)
            if source not in asked:
                asked.append(source)
    unsatisfied: list[str] = []
    for name in asked:
        key = declared.get(name)
        if key is not None and not key.required and name not in requested:
            continue
        stored = credentials.value(service, name)
        if stored is None and name in derived:
            if credentials.value(service, derived[name]) is not None:
                blocked.append(f"{name}, which guarden composes from {derived[name]}, is missing")
                uncomposed.append(name)
            continue
        if stored is None:
            blocked.append(f"missing required key: {name}")
            unsatisfied.append(name)
            continue
        if key is None:
            continue
        why = credentials.placeholder(key, stored)
        if why:
            blocked.append(f"required key {name} {why}")
            unsatisfied.append(name)
    if not gated:
        return Verdict(
            state=NOT_REQUIRED,
            reason=None,
            warnings=tuple(
                errors.warn(f"{service}: {reason}, and the track is not gated")
                for reason in blocked
            ),
            unsatisfied=tuple(unsatisfied),
            uncomposed=tuple(uncomposed),
        )
    if blocked:
        return Verdict(
            state=BLOCKED, reason="; ".join(blocked), unsatisfied=tuple(unsatisfied),
            uncomposed=tuple(uncomposed),
        )
    return Verdict(state=READY, reason=None)


def document(verdict: Verdict, now: str) -> dict:
    """The `[gate]` table, which is the whole of what a gate is allowed to write."""
    table: dict = {"state": verdict.state}
    if verdict.state == BLOCKED and verdict.reason:
        table["reason"] = verdict.reason
    table["checked"] = now
    return table


def write(entry: registry.Registry, verdict: Verdict, now: str) -> None:
    """Write the verdict, and nothing else, under the registry lock."""
    entry.gate = document(verdict, now)
    with conf.lock(f"record-{entry.service}", "registry"):
        held = registry.load(entry.service)
        if held is not None:
            held.gate = entry.gate
            registry.save(held, (0, users.group_id(GUARDEN_GROUP)))


def schema_for(record: registry.Registry) -> secretschema.Schema:
    """The service's own schema, from the copy in its home.

    A poke's staging tree is removed once the deploy returns, so the home is the
    only place the shape of a service's credentials outlives the deploy that
    carried it, and it is the same file the renderer reads. The record carries the
    app root (spec 5.3): a repository that ships several apps holds one
    manifest per app, so the home's root holds no manifest at all for one of
    them.
    """
    manifest = manifest_mod.installed(record)
    if manifest is None or not manifest.schema:
        return secretschema.Schema(path=ABSENT)
    return secretschema.read(
        paths.app_home(record.service, record.app) / manifest.schema,
        root=paths.service_home(record.service),
    )


def mint_generated(entry: registry.Registry, schema: secretschema.Schema, now: str,
                   external: tuple[str, ...] = ()) -> list[str]:
    """A value for every `@sensitive` key nothing has been planted for.

    spec 5.3 step 9, and only on a track with `gated = false`: a gated track gets
    none, because there a missing key is a gate failure and generating one would
    hide it. Minted once and stable until the service is removed — the registry's
    `[generated]` table is what makes that stable, and it is also the only record
    that the value was minted rather than planted.

    **`external` names the keys whose value is issued somewhere else** — a `via:
    tunnel` edge's vendor token. Minting one here would plant exactly
    the unusable value the edge stopped planting, reached through the schema
    instead of the edge, so those keys are left unsatisfied for an operator.
    """
    minted: list[str] = []
    issued = set(external)
    for key in schema.keys:
        if not key.sensitive or key.name in entry.generated or key.name in issued:
            continue
        if credentials.planted(entry.service, key.name):
            continue
        credentials.plant(entry.service, key.name, credentials.generated_value())
        entry.generated[key.name] = now
        minted.append(key.name)
    return minted