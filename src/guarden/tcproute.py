"""`weedr tcp`: the edge TCP slot a service's TCP route is carried on.

A plain TCP route has no SNI, so one Traefik entrypoint carries one upstream.
The edge module declares a pool of TCP slots (`tcp_ingress`), and this file is
the admin's per-service claim of one: `[tcp] routes = { <label> = "<slot>" }` in
the root-owned overrides. The claim is persisted once and read by the two
programs that need it -- `roots` to render the Traefik router and the firewall
to render (or withhold) the public translation -- so neither derives the
assignment a second way.

The route's existing destination decides the posture: `edge` is publicly
forwarded on the slot's port, `tunnel` is carried by cloudflared with no public
translation, and `loopback` has no edge to route through and is refused.
"""

from __future__ import annotations

import json
import sys

from guarden import conf, errors, firewall, names, overrides, paths, registry, tcpslots
from guarden import config as config_mod
from guarden import manifest as manifest_mod


def _manifest_route(service: str, label: str):
    record = registry.load(service)
    if record is None:
        raise errors.GuardenError(
            f"{service} has no registry entry, so it has no TCP route to claim",
            errors.HOST_NOT_AS_ASSUMED,
        )
    path = paths.manifest_in_home(service, record.app)
    if not path.is_file():
        raise errors.GuardenError(
            f"{service} has no manifest in its home at {path}, so its routes cannot be read",
            errors.HOST_NOT_AS_ASSUMED,
        )
    document = manifest_mod.read(path)
    matches = [
        entry for entry in document.routes if entry.host == label and entry.protocol == "tcp"
    ]
    if not matches:
        raise errors.GuardenError(
            f"{service} declares no TCP route labelled {label!r}; a claim names a "
            f"`routes:` entry with `protocol: tcp`",
            errors.REJECTED_INPUT,
        )
    if len(matches) > 1:
        raise errors.GuardenError(
            f"{service} declares {len(matches)} TCP routes labelled {label!r}, and a claim "
            f"names one; the host label is the route's identity",
            errors.REJECTED_INPUT,
        )
    return record, matches[0], document


def open_route(service: str, label: str, entrypoint: str) -> int:
    names.validate(service)
    record, route, document = _manifest_route(service, label)
    config = config_mod.load()
    pool = tcpslots.slots_by_entrypoint(config)
    if entrypoint not in pool:
        raise errors.GuardenError(
            f"{entrypoint!r} is not a TCP slot the enabled edge modules declare; the slots "
            f"are {', '.join(sorted(pool)) or 'none'}",
            errors.REJECTED_INPUT,
        )
    facts = tcpslots.slice_facts(service)
    destination = record.route_destinations.get(label) or facts.get(label, ("", None))[1]
    if destination is None:
        raise errors.GuardenError(
            f"{service} route {label!r} has no recorded destination; re-deploy the service "
            f"so the record answers where it is published",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if destination == "loopback":
        raise errors.GuardenError(
            f"{service} route {label!r} is loopback-only, so there is no edge to carry a TCP "
            f"slot; `weedr expose set {service} ...` first",
            errors.REJECTED_INPUT,
        )
    if destination not in ("edge", "tunnel"):
        raise errors.GuardenError(
            f"{service} route {label!r} has destination {destination!r}, and a TCP slot is "
            f"carried for `edge` or `tunnel` only",
            errors.REJECTED_INPUT,
        )
    if facts.get(label, ("", None))[0] != "tcp":
        raise errors.GuardenError(
            f"{service} route {label!r} is not in the rendered route slice yet, so a claim "
            f"would be inert; run the service's render (a deploy) first",
            errors.HOST_NOT_AS_ASSUMED,
        )
    with conf.lock("overrides"):
        for other in tcpslots.claims(config):
            if other.entrypoint != entrypoint:
                continue
            if (other.service, other.label) == (service, label):
                continue
            raise errors.GuardenError(
                f"the TCP slot {entrypoint!r} is already held by {other.service} for "
                f"{other.label!r}",
                errors.HOST_NOT_AS_ASSUMED,
            )
        for name in registry.names():
            for other_label, other_entrypoint in overrides.load(name).tcp_routes.items():
                if other_entrypoint != entrypoint:
                    continue
                if (name, other_label) == (service, label):
                    continue
                raise errors.GuardenError(
                    f"the TCP slot {entrypoint!r} is named by {name} for {other_label!r}, "
                    f"even if that claim is currently inert; close it first",
                    errors.HOST_NOT_AS_ASSUMED,
                )
        held_port = firewall.holder(pool[entrypoint].port, "tcp", excluding="")
        if held_port is not None:
            raise errors.GuardenError(
                f"the TCP slot {entrypoint!r} uses public port {pool[entrypoint].port}/tcp, "
                f"which {held_port} already holds as a direct grant; close it first",
                errors.HOST_NOT_AS_ASSUMED,
            )
        granted = overrides.load(service)
        for entry in granted.open:
            number, _, _protocol = entry.partition("/")
            try:
                container = firewall.requested_container(record, int(number), document)
            except (errors.GuardenError, ValueError):
                continue
            if container == route.container:
                raise errors.GuardenError(
                    f"{service} has a direct public grant on {entry} for the container "
                    f"{route.container!r}, which would bypass Traefik; close it with "
                    f"`weedr port close {service} {entry}` first",
                    errors.REJECTED_INPUT,
                )
        granted.tcp_routes[label] = entrypoint
        overrides.save(service, granted, firewall.owner())
    sys.stdout.write(
        f"claimed {service} route {label} on {entrypoint} "
        f"(public port {pool[entrypoint].port})\n"
    )
    return 0


def close_route(service: str, label: str) -> int:
    names.validate(service)
    record = registry.load(service)
    if record is None:
        raise errors.GuardenError(
            f"{service} has no registry entry, so it has no TCP claim to release",
            errors.HOST_NOT_AS_ASSUMED,
        )
    with conf.lock("overrides"):
        granted = overrides.load(service)
        held = granted.tcp_routes.pop(label, None)
        overrides.save(service, granted, firewall.owner())
    if held is None:
        sys.stdout.write(f"{service} route {label} held no TCP slot\n")
    else:
        sys.stdout.write(f"released {service} route {label} from {held}\n")
    return 0


def restore_route(service: str, label: str, entrypoint: str | None) -> None:
    """Put a claim back exactly as it was, for a failed open that must roll back."""
    with conf.lock("overrides"):
        granted = overrides.load(service)
        if entrypoint:
            granted.tcp_routes[label] = entrypoint
        else:
            granted.tcp_routes.pop(label, None)
        overrides.save(service, granted, firewall.owner())


def list_routes(as_json: bool) -> int:
    config = config_mod.load()
    pool = tcpslots.slots_by_entrypoint(config)
    rows = [
        {
            "service": claim.service,
            "label": claim.label,
            "entrypoint": claim.entrypoint,
            "port": claim.port,
            "destination": claim.destination,
        }
        for claim in tcpslots.claims(config)
    ]
    reserved: set[str] = set()
    for name in registry.names():
        reserved.update(overrides.load(name).tcp_routes.values())
    free = [name for name in sorted(pool) if name not in reserved]
    if as_json:
        sys.stdout.write(
            json.dumps({"claims": rows, "free": free}, separators=(",", ":")) + "\n"
        )
        return 0
    if not rows:
        sys.stdout.write(f"no TCP slots claimed; free: {', '.join(free) or 'none'}\n")
        return 0
    width = max(len(row["service"]) for row in rows)
    for row in rows:
        sys.stdout.write(
            f"{row['service'].ljust(width)}  {row['label']:<20}  {row['entrypoint']:<8}  "
            f"{row['port']}/{row['destination']}\n"
        )
    sys.stdout.write(f"free: {', '.join(free) or 'none'}\n")
    return 0
