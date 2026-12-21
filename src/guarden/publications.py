"""Publication and route-host allocation, from the ranges the host declares.

**Decoupling from firewall rule emission.**  Allocation is persisted in the
registry (`record.publication`, `instance.publication`) by `allocate` and
`claim_host` and is the authority for which port a service owns.  Firewall
rule emission is a *consequence* of that allocation plus the registry's uids
and edges, and is re-derived on demand by `firewall.sync` / `weedr firewall
sync` (and incrementally by `weedr`'s `_filter_set`).  The two are therefore
deliberately independent: a firewall render failure cannot undo or fail an
allocation that has already been persisted, and `weedr firewall sync` can
repair a drifted ruleset without re-allocating anything.  `_filter_set` is
wrapped so that a render failure is reported and swallowed rather than
propagating into the allocating operation.

spec 7.2 and 7.4: one loopback namespace, one publication per container, and
the allocation persisted in the registry so it is stable across regenerations
and unique per service and per instance. The range is
`ingress.publication_range` and nothing here chooses a number of its own.

A host is allocated the same way (spec 4): `<track host_prefix><base host>`,
and the second claimant is refused with the holder named.
"""

from __future__ import annotations

from guarden import errors

API = "api"
CLOUDFLARED = "cloudflared"
DASHBOARD_HOST_HOLDER = "the tunnel dashboard"


def host_under_tunnel_domain(config, host: str) -> bool:
    """Whether a final route host sits under `[ingress] tunnel_domain`."""
    domain = str(getattr(config, "tunnel_domain", "") or "").strip().lower()
    if not domain:
        return False
    name = str(host or "").strip().lower()
    return name == domain or name.endswith("." + domain)


def dashboard_host(config) -> str:
    """The dashboard host reserved while `[edge] dashboard = "tunnel"`."""
    edge = getattr(config, "edge", None)
    if getattr(edge, "dashboard", "off") != "tunnel":
        return ""
    domain = str(getattr(config, "tunnel_domain", "") or "").strip().lower()
    if not domain:
        return ""
    return f"traefik.{domain}"


def held(records) -> set[int]:
    used: set[int] = set()
    for record in records:
        used.update(record.publication.values())
        for instance in record.instances.values():
            used.update(instance.publication.values())
    return used


def allocate(wanted, current: dict[str, int], used: set[int], span, what: str) -> dict[str, int]:
    """One publication per name in `wanted`, none of them held by anybody else.

    `current` is what this service already holds: every existing name's number
    is reserved for that name first, so a new name that sorts earlier can never
    take a port an existing service has already rendered into the firewall.
    Names without a reserved number are then taken in sorted order from the
    remaining free range, so the same input allocates the same numbers on every
    run.
    """
    first, last = span
    if not 1 <= first <= last <= 65535:
        raise errors.GuardenError(
            f"ingress.publication_range is {first}-{last}, and a publication is a TCP/UDP number",
            errors.HOST_NOT_AS_ASSUMED,
        )
    taken = set(used)
    names = sorted(set(wanted))
    reserved: dict[str, int] = {}
    for name in names:
        existing = current.get(name)
        if (
            isinstance(existing, int)
            and not isinstance(existing, bool)
            and first <= existing <= last
            and existing not in taken
        ):
            reserved[name] = existing
            taken.add(existing)
    out: dict[str, int] = {}
    for name in names:
        if name in reserved:
            out[name] = reserved[name]
            continue
        free = [port for port in range(first, last + 1) if port not in taken]
        if not free:
            raise errors.GuardenError(
                f"{what}: ingress.publication_range {first}-{last} has no free publication "
                f"left for {name!r}",
                errors.HOST_NOT_AS_ASSUMED,
            )
        out[name] = free[0]
        taken.add(free[0])
    return out


def claim_host(base_host: str, prefix: str, holders: dict[str, str], service: str) -> str:
    """`<host_prefix><base_host>`, refused when another service already holds it.

    `holders` maps a final host name to the service that claimed it and is read
    from every registry, so the refusal names the holder rather than a number.
    """
    full = f"{prefix}{base_host}"
    holder = holders.get(full)
    if holder is not None and holder != service:
        raise errors.GuardenError(
            f"{service} claims the route host {full!r}, and {holder} already holds it; a "
            f"route host is allocated and the allocator refuses the second claimant",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return full


def _filter_set(name: str) -> None:
    """Re-render the uid-matched firewall filter set for one service.

    Publication allocation is persisted in the registry before this runs and is
    independent of it: a firewall render failure must not undo or fail an
    allocation that already succeeded.  The render is therefore best-effort —
    errors are reported to stderr and swallowed.

    The firewall and registry modules are imported lazily: `firewall` imports
    this module, so a top-level import here would cycle.
    """
    import sys

    from guarden import config as config_mod
    from guarden import firewall
    from guarden import registry

    record = registry.load(name)
    if record is None:
        return
    if (
        not (record.publication or record.edges)
        and not firewall.unit_installed()
        and not firewall.SERVICES_CONF.exists()
    ):
        return
    try:
        firewall.print_diff(firewall.install(config_mod.load()))
        firewall.load_set()
    except Exception as exc:
        sys.stderr.write(f"warning: firewall render failed for {name}: {exc}\n")


def host_holders(records, config=None) -> dict[str, str]:
    out: dict[str, str] = {}
    for record in records:
        for full in record.route_hosts.values():
            out[full] = record.service
    reserved = dashboard_host(config)
    if reserved:
        out[reserved.lower()] = DASHBOARD_HOST_HOLDER
    return out
