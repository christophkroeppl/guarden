"""The edge TCP slot pool and the per-service claims on it.

Read by the three programs that must agree about one TCP route and written by
none of them: `weedr tcp` writes the claim through `overrides`, `roots` renders
the Traefik router, and `firewall` renders (or withholds) the public
translation. Keeping the reader here is what stops the two consumers deriving
the slot a second way.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

from guarden import conf, errors, modules, overrides, paths, registry
from guarden import config as config_mod


@dataclass(frozen=True)
class Claim:
    """One `[tcp] routes` row, resolved against the edge's slot pool."""

    service: str
    label: str
    entrypoint: str
    port: int
    destination: str
    edge_service: str


def slots(config=None) -> list[modules.TcpSlot]:
    return modules.tcp_slots(config if config is not None else config_mod.load())


def slots_by_entrypoint(config=None) -> dict[str, modules.TcpSlot]:
    return {slot.entrypoint: slot for slot in slots(config)}


def slice_facts(service: str) -> dict[str, tuple[str, str | None]]:
    """`label -> (protocol, destination)` from the rendered slice, when it exists."""
    path = paths.SHARED / service / "routes.toml"
    if not path.is_file():
        return {}
    raw = conf.read_toml(path)
    facts: dict[str, tuple[str, str | None]] = {}
    for section, fallback in (
        ("traefik", "edge"),
        ("cloudflared", "tunnel"),
        ("loopback", "loopback"),
    ):
        rows = raw.get(section, [])
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or row.get("ref"):
                continue
            label = row.get("label") or row.get("host") or ""
            if not label:
                continue
            facts[str(label)] = (
                str(row.get("protocol", "http")),
                str(row.get("destination", fallback)),
            )
    return facts


def claims(config=None) -> list[Claim]:
    """Every service's effective TCP claims, refusing a slot two routes hold.

    The overrides file is root-owned and admin-editable, so this reader cannot
    trust that the verb wrote it: a claim is effective only when the rendered
    slice still carries a `protocol: tcp` route with that label and the
    recorded destination is `edge` or `tunnel`. A stale claim is inert --
    never a DNAT and never a wedged render -- while a duplicate slot is
    refused, including two labels of one service. Only a claim naming a slot
    the edge no longer declares is warned about, because that is the one an
    operator can fix by editing the file.
    """
    config = config if config is not None else config_mod.load()
    pool = slots_by_entrypoint(config)
    held: dict[str, tuple[str, str]] = {}
    out: list[Claim] = []
    for name in registry.names():
        record = registry.load(name)
        granted = overrides.load(name)
        if not granted.tcp_routes:
            continue
        facts = slice_facts(name)
        for label, entrypoint in granted.tcp_routes.items():
            slot = pool.get(entrypoint)
            if slot is None:
                sys.stderr.write(
                    errors.warn(
                        f"{name}: [tcp] routes names {entrypoint!r} for {label!r}, and the "
                        f"edge declares no such TCP slot; the claim is ignored"
                    )
                    + "\n"
                )
                continue
            protocol, slice_destination = facts.get(label, ("", None))
            if protocol != "tcp":
                continue
            destination = (
                record.route_destinations.get(label) if record is not None else None
            ) or slice_destination
            if destination not in ("edge", "tunnel"):
                continue
            holder = held.get(entrypoint)
            if holder is not None:
                other_service, other_label = holder
                raise errors.GuardenError(
                    f"{name} claims the TCP slot {entrypoint!r} for {label!r}, and "
                    f"{other_service} already holds it for {other_label!r}; one slot carries "
                    f"one upstream",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            held[entrypoint] = (name, label)
            out.append(
                Claim(
                    service=name,
                    label=label,
                    entrypoint=entrypoint,
                    port=slot.port,
                    destination=destination,
                    edge_service=slot.service,
                )
            )
    return out


def edge_publication(claim: Claim) -> int:
    """The edge's loopback publication for the claimed slot."""
    record = registry.load(claim.edge_service)
    publication = record.publication.get(claim.entrypoint) if record is not None else None
    if publication is None:
        raise errors.GuardenError(
            f"the edge {claim.edge_service} holds no publication for the TCP slot "
            f"{claim.entrypoint!r}; re-add the edge module so the slot is allocated",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return publication
