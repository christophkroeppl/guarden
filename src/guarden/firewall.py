"""`/etc/guarden/firewall/50-services.conf` and `services/<name>.conf`: the
mutator's half, and its only writer.

`50-services.conf` carries the nat rules that forward a granted public port
onto a service's loopback publication, the `guarden-in` INPUT accepts, the
root and resolver accepts in `guarden-svc`, one `jump guarden-svc-<name>;`
per registered service, granted rules, and the default deny.

Each `services/<name>.conf` carries that service's own per-(publication, uid)
accept rules in its dedicated `guarden-svc-<name>` chain.
"""

from __future__ import annotations

import difflib
import hashlib
import ipaddress
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from guarden import (
    conf,
    edgeconf,
    edges,
    errors,
    hosttool,
    paths,
    publications,
    registry,
    rules,
    tcpslots,
    tool,
    users,
)
from guarden import config as config_mod
from guarden import manifest as manifest_mod
from guarden import modules as modules_mod
from guarden import overrides as overrides_mod
from guarden.hosttool import warn

SERVICES_CONF = paths.FIREWALL / "50-services.conf"
SERVICES_DIR = paths.FIREWALL_SERVICES
SERVICES_MODE = 0o640
UNIT = "guarden-firewall.service"
UNIT_PATH = ("etc", "systemd", "system", UNIT)
INPUT_CHAIN = "guarden-in"
OUTPUT_CHAIN = "guarden-svc"
LOOPBACK = "127.0.0.1"
LOOPBACK_NETWORK = "127.0.0.0/8"
PROTOCOLS = ("tcp", "udp")
MIN_PORT = 1
MAX_PORT = 65535
REFUSED_PREFIXES = ("private:", "public:")


@dataclass(frozen=True)
class Grant:
    service: str
    port: int
    protocol: str
    publication: int

    @property
    def selector(self) -> str:
        return f"{self.port}/{self.protocol}"


@dataclass(frozen=True)
class _Service:
    record: Any
    manifest: Any | None
    overrides: Any
    manifest_fault: bool = False


def _load_services(manifests: bool = True, warn: bool = True) -> list[_Service]:
    loaded: list[_Service] = []
    for name in registry.names():
        record = registry.load(name)
        if record is None:
            continue
        manifest = None
        manifest_fault = False
        if manifests:
            path = paths.manifest_in_home(record.service, getattr(record, "app", ""))
            # The service user owns this file; any fault in it costs only its route and grant rules.
            try:
                if path.is_file():
                    manifest = manifest_mod.read(path)
            except Exception as failure:
                manifest_fault = True
                if warn:
                    sys.stderr.write(
                        errors.warn(
                            f"{name}: {errors.oneline(str(failure))}; "
                            f"its route and grant rules are not rendered"
                        )
                        + "\n"
                    )
        loaded.append(
            _Service(record, manifest, overrides_mod.load(name), manifest_fault)
        )
    return loaded


def _by_name(services: list[_Service]) -> dict[str, Any]:
    return {service.record.service: service.record for service in services}


def owner() -> tuple[int, int]:
    return users.root_owner()


def config():
    return config_mod.load()


def parse_selector(value: str) -> tuple[int, str]:
    if value.startswith(REFUSED_PREFIXES):
        raise errors.GuardenError(
            f"{value!r} names a private or public grant, and there is no such distinction: a "
            f"grant is a translation from a public port to the service's loopback "
            f"publication, and no service ever binds a non-loopback address",
            errors.REJECTED_INPUT,
        )
    number, separator, protocol = value.partition("/")
    if not separator:
        raise errors.GuardenError(
            f"{value!r} is a bare port. The argument is PORT/PROTO, as in 8080/tcp: the "
            f"protocol belongs to the rule, and a grant never means both at once",
            errors.REJECTED_INPUT,
        )
    if not number.isdigit() or not MIN_PORT <= int(number) <= MAX_PORT:
        raise errors.GuardenError(
            f"{number!r} is not a port number between {MIN_PORT} and {MAX_PORT}",
            errors.REJECTED_INPUT,
        )
    if protocol not in PROTOCOLS:
        raise errors.GuardenError(
            f"{protocol!r} is not a protocol; a grant names tcp or udp", errors.REJECTED_INPUT
        )
    return int(number), protocol


def requested_container(record, number: int, manifest) -> str:
    if manifest is None:
        raise errors.GuardenError(
            f"{record.service} has no manifest in its home, so the container behind "
            f"a requested port cannot be resolved",
            errors.HOST_NOT_AS_ASSUMED,
        )
    for entry in manifest.ports:
        if entry.port == number:
            return entry.container
    raise errors.GuardenError(
        f"{record.service} requests port {number}, and its manifest holds no ports: entry with "
        f"that number, so there is no container for the grant to translate onto",
        errors.HOST_NOT_AS_ASSUMED,
    )


def resolve(record, number: int, protocol: str, manifest) -> Grant:
    container = requested_container(record, number, manifest)
    publication = record.publication.get(container)
    if publication is None:
        raise errors.GuardenError(
            f"{record.service} names the container {container!r} in ports: and its registry "
            f"entry allocates no publication for it, so there is nothing to translate the "
            f"public port onto",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return Grant(record.service, number, protocol, publication)


def holder(number: int, protocol: str, excluding: str) -> str | None:
    for name in registry.names():
        if name == excluding:
            continue
        if f"{number}/{protocol}" in overrides_mod.load(name).open:
            return name
    return None


def is_tcp_container(record, container: str, manifest) -> bool:
    """Whether `container` carries a TCP route.

    The publication is per container, not per port, so a grant on any requested
    port of that container would DNAT to the same publication and bypass
    Traefik. This is the check the port number alone cannot make.
    """
    if manifest is None:
        return False
    return any(
        route.protocol == "tcp" and route.container == container
        for route in manifest.routes
    )


def collect(services, tcp_claims) -> list[Grant]:
    found: list[Grant] = []
    slot_ports: set[tuple[int, str]] | None = None
    for loaded in services:
        if loaded.manifest_fault:
            continue
        record = loaded.record
        for entry in loaded.overrides.open:
            number, _, protocol = entry.partition("/")
            try:
                grant = resolve(
                    record, int(number), protocol or "tcp", manifest=loaded.manifest
                )
            except errors.GuardenError as failure:
                detail = failure.message
                sys.stderr.write(
                    errors.warn(
                        f"{record.service}: the public grant {entry} was not rendered: {detail}"
                    )
                    + "\n"
                )
                continue
            if slot_ports is None:
                slot_ports = {(slot.port, "tcp") for slot in tcpslots.slots()}
            if (grant.port, grant.protocol) in slot_ports:
                sys.stderr.write(
                    errors.warn(
                        f"{record.service}: the public grant {entry} uses a port the edge's "
                        f"TCP slot pool owns, and a direct DNAT would bypass Traefik; close "
                        f"it with `weedr port close {record.service} {entry}`"
                    )
                    + "\n"
                )
                continue
            if grant.protocol == "tcp" and is_tcp_container(
                record,
                requested_container(record, grant.port, manifest=loaded.manifest),
                manifest=loaded.manifest,
            ):
                sys.stderr.write(
                    errors.warn(
                        f"{record.service}: the public grant {entry} names a TCP route's "
                        f"container port, and a direct DNAT would bypass Traefik; close it "
                        f"with `weedr port close {record.service} {entry}` and use "
                        f"`weedr tcp open`"
                    )
                    + "\n"
                )
                continue
            found.append(grant)
    # A TCP slot is a different grant shape: the public port is the edge
    # entrypoint's port and the DNAT target is the edge's loopback publication,
    # never the service's. Only an `edge` destination is publicly translated;
    # a tunnel claim is carried by cloudflared and gets no DNAT and no INPUT
    # accept. The claim table is the one record, so a duplicate slot is refused
    # here rather than silently rendered twice.
    for claim in tcp_claims:
        if claim.destination != "edge":
            continue
        try:
            publication = tcpslots.edge_publication(claim)
        except errors.GuardenError as failure:
            sys.stderr.write(
                errors.warn(f"{claim.service} {claim.label}: {failure.message}") + "\n"
            )
            continue
        if any(g.port == claim.port and g.protocol == "tcp" for g in found):
            sys.stderr.write(
                errors.warn(
                    f"{claim.service}: the TCP slot {claim.entrypoint} uses {claim.port}/tcp, "
                    f"which a direct grant already holds; the slot is not translated"
                )
                + "\n"
            )
            continue
        found.append(
            Grant(
                service=claim.edge_service,
                port=claim.port,
                protocol="tcp",
                publication=publication,
            )
        )
    return sorted(found, key=lambda grant: (grant.port, grant.protocol, grant.service))


def admin_uid(config) -> int:
    """`host.admin_user`'s uid: the one uid the edge's API answers to.

    The API is a control surface rather than ingress (spec 7.5), so its
    accept set is this uid alone and it is never forwarded.
    """
    if not config.admin_user:
        raise errors.GuardenError(
            f"{config.path}: [host] admin_user is empty, and the edge's API accept set names "
            f"one uid; `soil install --apply` records the invoking user there",
            errors.HOST_NOT_AS_ASSUMED,
        )
    accounts = users.passwd_entries()
    if config.admin_user not in accounts:
        raise errors.GuardenError(
            f"there is no {config.admin_user!r} account on this host, and it is the uid the "
            f"edge's API accept set names",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return accounts[config.admin_user][0]


def edge_uids(services) -> set[int]:
    """Every service an enabled module declares ingress for, by uid.

    Read from `[modules] enabled` and the module files, so what is "the edge"
    is what the configuration says rather than a name written in this program.
    """
    records = _by_name(services)
    host = config_mod.load()
    found: set[int] = set()
    for module in modules_mod.enabled_modules(host.modules):
        entry = module.edge()
        record = records.get(entry.name) if entry is not None else None
        if record is not None:
            found.add(record.uid)
    return found


@dataclass(frozen=True)
class _Route:
    host: str
    container: str
    protocol: str


def _routes(loaded) -> list[_Route]:
    """The routes of a service: its manifest's, or for previews each one's own.

    Previews share one home, whose manifest is the one that deployed last, so each is
    asked for the slice its own render installed and the hosts it holds.
    """
    record = loaded.record
    if not record.instances:
        declared = loaded.manifest.routes if loaded.manifest is not None else []
        return [_Route(route.host, route.container, route.protocol) for route in declared]
    found = []
    for ref in record.instances:
        rendered = conf.read_toml(
            paths.SHARED / record.service / "instances" / ref / "routes.toml")
        held = record.hosts_of(ref)
        found += [
            _Route(row["label"], row["container"], row.get("protocol", "http"))
            for section in ("traefik", "cloudflared") for row in rendered.get(section, [])
            if row.get("label") in held and row.get("container")
        ]
    return found


def route_publications(loaded, destination: str | None = None) -> set[str]:
    """The publication names this service's own manifest gives a route.

    A service's are read from the manifest in its home, which is `0700` to the
    service: the firewall has to converge whether or not anybody has rendered
    the units, and a rendered file is not the input it is derived from. Previews
    are the exception (`_routes`).

    With `destination`, only the routes whose **recorded** destination is that
    one (ticket 293): the edge is granted what it serves, a `tunnel` route is
    dialled by cloudflared and a `loopback` route is served by nobody outside
    the box. A host the record says nothing about is an edge route — the same
    pre-293 reading `tunnel_publications` gives it.
    """
    record = loaded.record
    claimed = set(loaded.overrides.tcp_routes)
    routes = [
        route
        for route in _routes(loaded)
        if route.protocol != "tcp" or route.host in claimed
    ]
    if destination is not None:
        routes = [
            route
            for route in routes
            if record.route_destinations.get(route.host, "edge") == destination
        ]
    return {route.container for route in routes}


TUNNEL_MODULE = "cloudflared"


@dataclass(frozen=True)
class TunnelTlsTargets:
    module: str
    service: str
    entrypoint: str
    warpsecure: int | None
    web: int | None


def _enabled_module_names(config) -> tuple[str, ...]:
    if config is not None and hasattr(config, "modules"):
        return tuple(str(name) for name in (config.modules or ()))
    loaded = config_mod.load()
    return tuple(str(name) for name in (getattr(loaded, "modules", ()) or ()))


def tunnel_connector_uids(config, services) -> set[int]:
    """The uids of services declared by the enabled `cloudflared` module.

    Only that module's services are tunnel connectors. Another module's
    ingress-less service is an ordinary service and must not receive the
    connector's nat OUTPUT DNAT or accepts.
    """
    if TUNNEL_MODULE not in _enabled_module_names(config):
        return set()
    records = _by_name(services)
    shipped = modules_mod.enabled_modules((TUNNEL_MODULE,))[0]
    found: set[int] = set()
    for entry in shipped.services:
        record = records.get(entry.name)
        if record is not None:
            found.add(record.uid)
    return found


def _edge_tunnel_targets(
    config, *, warn: bool = False, services
) -> TunnelTlsTargets | None:
    records = _by_name(services)
    for module in modules_mod.enabled_modules(_enabled_module_names(config)):
        module_name = module.name
        for entry in module.services:
            entrypoint = getattr(entry, "tunnel_tls_entrypoint", "") or ""
            if not entrypoint:
                continue
            record = records.get(entry.name)
            warpsecure = None
            web = None
            if record is not None:
                warpsecure = record.publication.get(entrypoint)
                web = record.publication.get("web")
            if warpsecure is None and warn:
                sys.stderr.write(
                    errors.warn(
                        f"{module_name}: the edge service {entry.name} declares "
                        f"tunnel_tls_entrypoint {entrypoint!r} and its registry record has no "
                        f"publication for it; no nat OUTPUT DNAT or connector accept is "
                        f"rendered for it"
                    )
                    + "\n"
                )
            return TunnelTlsTargets(
                module=module_name,
                service=entry.name,
                entrypoint=entrypoint,
                warpsecure=warpsecure,
                web=web,
            )
    return None


def tunnel_nat_rules(
    config=None, *, warn: bool = False, services=None
) -> list[tuple[int, int, int]]:
    """`(uid, dport, target publication)` for the connector's nat OUTPUT pair."""
    if services is None:
        services = _load_services()
    connector = tunnel_connector_uids(config, services)
    if not connector:
        return []
    targets = _edge_tunnel_targets(config, warn=warn, services=services)
    if targets is None or targets.warpsecure is None:
        return []
    rules: list[tuple[int, int, int]] = []
    for uid in sorted(connector):
        rules.append((uid, 443, targets.warpsecure))
        if targets.web is not None:
            rules.append((uid, 80, targets.web))
    return rules


def tunnel_publications(loaded) -> set[str]:
    """The publication names of this service's routes the tunnel carries.

    A route's destination is a track's `expose` and a service's root-owned
    `[expose] tunnel`, and the mutator recorded it per route host, so the answer
    is the registry's rather than a second reading of the track here. A route the
    registry says nothing about is an edge route: it was ingested before the
    field existed, and the edge's own accept already covers it.

    **The answer is the SERVICE's container names, and an instance's publication
    carries the same names.** The accept set below is keyed by that name, so one
    answer serves every publication. What distinguishes them is the port, and the
    port is the instance's own.
    """
    claimed = set(loaded.overrides.tcp_routes)
    record = loaded.record
    return {
        route.container
        for route in _routes(loaded)
        if record.route_destinations.get(route.host) == "tunnel"
        and (route.protocol != "tcp" or route.host in claimed)
    }


def tcp_route_containers(loaded) -> set[str]:
    """Containers behind this service's TCP routes, from its manifest.

    Read here for the same reason `route_publications` reads it: the firewall
    converges whether or not a slice was rendered, and a TCP route's tunnel
    accept is different from an HTTP route's -- cloudflared must reach Traefik,
    never the container.
    """
    return {route.container for route in _routes(loaded) if route.protocol == "tcp"}


def _service_accept_map(
    config, services=None
) -> dict[str, dict[int, dict[int, str]]]:
    """One accept per (service, publication, uid), grouped by service and port,
    with a human-readable reason for each uid's presence.

    Returns ``{service: {port: {uid: reason}}}``.  The reason is one of
    ``own``, ``admin``, ``consumer:<name>``, ``edge:<name>``,
    ``auth-provider:<name>`` or ``tunnel:<name>``.
    """
    if services is None:
        services = _load_services()
    edge = edge_uids(services)
    connector = tunnel_connector_uids(config, services)
    tunnel_tls = _edge_tunnel_targets(config, services=services)
    auth_provider = edgeconf.read_marker()
    everything = [loaded.record for loaded in services]
    routed = {
        loaded.record.service: route_publications(loaded, "edge") for loaded in services
    }
    tunnelled = {
        loaded.record.service: tunnel_publications(loaded) for loaded in services
    }
    consumers = consumer_uids(everything)
    admin: int | None = None

    uid_to_name: dict[int, str] = {}
    for record in everything:
        if record.uid:
            uid_to_name[record.uid] = record.service

    result: dict[str, dict[int, dict[int, str]]] = {}
    for loaded in services:
        record = loaded.record
        allowed: dict[int, dict[int, str]] = {}
        claimants = consumers.get(record.service, {})
        edge_names = routed.get(record.service, set())
        provider_names = (
            route_publications(loaded) if record.service == auth_provider else set()
        )
        tunnel_names = tunnelled.get(record.service, set())
        tcp_names = tcp_route_containers(loaded)

        def _add(port: int, uid: int, reason: str, allowed=allowed) -> None:
            allowed.setdefault(port, {})[uid] = reason

        for name, port in sorted(record.publication.items()):
            if registry.is_control_surface(record) and name == publications.API:
                if admin is None:
                    admin = admin_uid(config)
                _add(port, admin, "admin")
            else:
                _add(port, record.uid, "own")
                for c_uid in sorted(claimants.get(port, set())):
                    c_name = uid_to_name.get(c_uid, str(c_uid))
                    _add(port, c_uid, f"consumer:{c_name}")
                provider_edge = name in provider_names
                if record.uid in edge or name in edge_names or provider_edge:
                    for e_uid in sorted(edge):
                        e_name = uid_to_name.get(e_uid, str(e_uid))
                        reason = f"auth-provider:{e_name}" if provider_edge else f"edge:{e_name}"
                        _add(port, e_uid, reason)
                if name in tunnel_names and (name not in edge_names or name in tcp_names):
                    for e_uid in sorted(edge):
                        e_name = uid_to_name.get(e_uid, str(e_uid))
                        _add(port, e_uid, f"cloudflared:{e_name}")
                if (
                    tunnel_tls is not None
                    and tunnel_tls.warpsecure is not None
                    and (record.service == tunnel_tls.service or record.uid in edge)
                    and name in (tunnel_tls.entrypoint, "web")
                ):
                    for c_uid in sorted(connector):
                        c_name = uid_to_name.get(c_uid, str(c_uid))
                        _add(port, c_uid, f"cloudflared:{c_name}")
                if (
                    name == "cloudflared"
                    and tunnel_tls is not None
                    and tunnel_tls.warpsecure is not None
                    and (record.uid in edge or record.service == tunnel_tls.service)
                ):
                    for c_uid in sorted(connector):
                        c_name = uid_to_name.get(c_uid, str(c_uid))
                        _add(port, c_uid, f"tunnel:{c_name}")
        for instance in record.instances.values():
            for name, port in sorted(instance.publication.items()):
                if registry.is_control_surface(record) and name == publications.API:
                    continue
                _add(port, record.uid, "own")
                provider_edge = name in provider_names
                if record.uid in edge or name in edge_names or provider_edge:
                    for e_uid in sorted(edge):
                        e_name = uid_to_name.get(e_uid, str(e_uid))
                        reason = f"auth-provider:{e_name}" if provider_edge else f"edge:{e_name}"
                        _add(port, e_uid, reason)
                if name in tunnel_names and name not in edge_names:
                    for e_uid in sorted(edge):
                        e_name = uid_to_name.get(e_uid, str(e_uid))
                        _add(port, e_uid, f"cloudflared:{e_name}")
        result[record.service] = allowed
    return result


def service_chain_name(name: str) -> str:
    """The per-service chain name used in ferm and iptables.

    iptables limits a chain name to 29 characters, so a service whose name
    would push `guarden-svc-<name>` past that is given a short, deterministic
    alias instead. The alias is stable for a given name, so render and reload
    agree.
    """
    full = f"{OUTPUT_CHAIN}-{name}"
    if len(full) <= 28:
        return full
    return f"gsvc-{hashlib.sha256(name.encode()).hexdigest()[:23]}"


def _service_file_lines(
    service: str,
    port_accepts: dict[int, dict[int, str]],
) -> list[str]:
    """The ferm lines for one service's dedicated chain."""
    lines = ["table filter", f"chain {service_chain_name(service)} {{"]
    for port in sorted(port_accepts):
        for uid in sorted(port_accepts[port]):
            reason = port_accepts[port][uid]
            comment = f"  # {reason}" if reason else ""
            lines.append(
                f"    mod owner uid-owner {uid} daddr {LOOPBACK} "
                f"proto tcp dport {port} jump ACCEPT;{comment}"
            )
    lines.append("}")
    return lines


def consumer_uids(everything) -> dict[str, dict[int, set[int]]]:
    """Service -> publication -> the uids of the consumers that dial that
    publication. Read from the consumers' own registries, never from a
    provider's manifest: the mutator allocated those numbers when it installed
    the edges and this is where they were recorded.

    `min` is the reader's convention for an edge that carries more than one
    publication, so the accept set and `<AS>_PORT` name the same port.
    """
    found: dict[str, dict[int, set[int]]] = {}
    for record in everything:
        for provider, entry in sorted(record.edges.items()):
            numbers = [n for n in (entry.get("publications") or []) if isinstance(n, int)]
            if not numbers:
                continue
            name = edges.provider_of(provider)
            found.setdefault(name, {}).setdefault(min(numbers), set()).add(record.uid)
    return found


def render(config, grants: list[Grant], services, tcp_claims) -> tuple[str, dict[str, str]]:
    """Render the firewall configuration.

    Returns ``(main_body, service_bodies)`` where ``main_body`` is the content
    of ``50-services.conf`` and ``service_bodies`` maps each registered service
    name to the content of its ``services/<name>.conf`` file.
    """
    interface = config.interface or hosttool.default_route_device()
    lines = [
        "# Written by weedr, and by nothing else. soil firewall owns",
        "# 10-framework.conf and 20-ingress-nat.conf; those files are disjoint",
        "# from this one and from services/*.conf, and each has exactly one",
        "# writer. The directory holds two more that weedr does not write",
        "# (8c78126) — 00-ssh.conf, seed-once, and 30-admin.conf, admin-edited.",
        "#",
        "# A granted port is a PREROUTING DNAT onto the service's own loopback",
        "# publication. No POSTROUTING masquerade is written here: the destination",
        "# is local after the translation, so the packet is delivered to INPUT and",
        "# never reaches POSTROUTING, and conntrack rewrites the reply's source to",
        "# the public address the client dialled.",
        "",
        "table nat",
        "chain PREROUTING {",
    ]
    for grant in grants:
        lines.append(
            f"    if {interface} proto {grant.protocol} dport {grant.port} "
            f"DNAT to 127.0.0.1:{grant.publication};"
        )
    lines += [
        "}",
        "",
    ]
    nat_rules = tunnel_nat_rules(config, warn=True, services=services)
    if nat_rules:
        lines += [
            "table nat",
            "chain OUTPUT {",
        ]
        for uid, dport, target in nat_rules:
            lines.append(
                f"    mod owner uid-owner {uid} daddr {LOOPBACK} proto tcp dport {dport} "
                f"DNAT to {LOOPBACK}:{target};"
            )
        lines += [
            "}",
            "",
        ]
    allowlist = getattr(getattr(config, "edge", None), "origin_allowlist", "off")
    if allowlist == "cloudflare":
        ranges = _cloudflare_ranges()
        slot_ports = {
            claim.port for claim in tcp_claims if claim.destination == "edge"
        }
        policed_tcp = [443, *sorted(slot_ports - {443})]
        lines += [
            "# The origin allowlist: external traffic that dialled 443 or a public",
            "# TCP slot is accepted only from Cloudflare. The test is the ORIGINAL",
            "# destination port, because 20-ingress-nat.conf has already rewritten",
            "# the packet to the publication.",
            "table filter",
            "chain guarden-edge-in {",
        ]
        for cidr in ranges:
            for port in policed_tcp:
                lines.append(
                    f"    proto tcp mod conntrack ctorigdstport {port} saddr {cidr} jump ACCEPT;"
                )
        for port in policed_tcp:
            lines.append(f"    proto tcp mod conntrack ctorigdstport {port} jump DROP;")
        lines += [
            "}",
            "",
        ]
    lines += [
        "table filter",
        f"chain {INPUT_CHAIN} {{",
        "",
        "# 10-framework.conf jumps to this chain from INPUT above its own drop, so",
        "# these accepts are reachable. INPUT takes a forwarded port plainly: the",
        "# packet has no socket there, so an owner match would be unreliable, and",
        "# the uid restriction belongs in OUTPUT.",
        "#",
        "# **The port here is the PUBLICATION, not the public port.** PREROUTING",
        "# DNAT rewrites the destination port as well as the address, so a packet",
        "# that dialled the public port arrives at INPUT carrying the publication's",
        "# number. An accept on the public port matches no packet in either",
        "# direction and the grant delivers nothing from off the box.",
    ]
    publications: set[tuple[str, str | int]] = {
        (g.protocol, g.publication) for g in grants
    }
    for _, protocol, publication in modules_mod.module_ingress(
        getattr(config, "modules", ()), _by_name(services).get
    ):
        publications.add((protocol, publication))
    if allowlist == "cloudflare":
        lines += [
            "    # Before the publication accepts: otherwise the generic edge accept",
            "    # matches an external packet from any source and the check is a no-op.",
            *(
                f"    proto tcp mod conntrack ctorigdstport {port} jump guarden-edge-in;"
                for port in policed_tcp
            ),
            "    proto udp mod conntrack ctorigdstport 443 jump DROP;",
            "",
        ]
    for protocol, publication in sorted(publications, key=lambda p: (p[0], str(p[1]))):
        lines.append(f"    proto {protocol} dport {publication} jump ACCEPT;")
    lines += [
        "}",
    ]
    lines += [
        "",
        "# The uid-matched OUTPUT set, and the order is the whole of it: every",
        "# accept above the drop, and the drop carries no -m owner. A default deny",
        "# that names the uids it applies to leaves every uid outside that set with",
        "# the box's own default policy, which is how guarden itself, an operator's",
        "# shell and sshd all reach every publication.",
        "#",
        "# Every destination is 127.0.0.1 and never ingress.alias: pasta maps a",
        "# container's gateway onto the host's loopback in userspace, before the",
        "# kernel's packet path, so a rule naming the alias matches nothing.",
        "",
        "chain OUTPUT {",
        f"    jump {OUTPUT_CHAIN};",
        "}",
        "",
        f"chain {OUTPUT_CHAIN} {{",
        *bind_policing_lines(services),
        "    mod conntrack ctstate (ESTABLISHED RELATED) jump ACCEPT;",
        f"    mod owner uid-owner 0 daddr {LOOPBACK} proto tcp jump ACCEPT;",
        *rules.resolver_lines(),
        *(
            f"    jump {service_chain_name(loaded.record.service)};"
            for loaded in services
        ),
        *tunnel_slot_accept_lines(config, services, tcp_claims),
        *granted_rule_lines(services),
        f"    daddr {LOOPBACK_NETWORK} jump DROP;",
        "}",
    ]
    main_body = "\n".join(lines) + "\n"

    accept_map = _service_accept_map(config, services)
    service_bodies: dict[str, str] = {}
    for name in sorted(accept_map):
        service_lines = _service_file_lines(name, accept_map[name])
        service_bodies[name] = "\n".join(service_lines) + "\n"

    return main_body, service_bodies


def bind_policing_lines(services) -> list[str]:
    """Ferm lines that police binds on this host's publication ports (gap G3).

    A socket answering on a publication port must be owned by that
    publication's service uid.  A squatter's reply carries the publication
    as its source port and a uid that is not the owner's, so it is logged
    and dropped here.  Rules are emitted once per publication port.
    """
    out: list[str] = []
    seen: set[int] = set()
    for loaded in services:
        record = loaded.record
        ports: set[int] = set(record.publication.values())
        for instance in record.instances.values():
            ports.update(instance.publication.values())
        for port in sorted(ports):
            if port in seen:
                continue
            seen.add(port)
            uid = record.uid
            out.append(
                f"    mod owner ! uid-owner {uid} proto tcp sport {port} "
                f"daddr {LOOPBACK_NETWORK} LOG log-prefix \"guarden-squat: \" "
                f"log-level warning;"
            )
            out.append(
                f"    mod owner ! uid-owner {uid} proto tcp sport {port} "
                f"daddr {LOOPBACK_NETWORK} DROP;"
            )
    return out

def tunnel_slot_accept_lines(config, services, tcp_claims) -> list[str]:
    """OUTPUT accepts for the edge TCP slots a tunnel TCP route dials.

    Cloudflared reaches the edge's slot publication, never the container's. The
    line is keyed on a claimed slot, so an unclaimed or edge-only slot gets
    nothing from this function.
    """
    out: list[str] = []
    seen: set[tuple[int, int]] = set()
    tunnel = sorted(tunnel_connector_uids(config, services))
    for claim in tcp_claims:
        if claim.destination != "tunnel":
            continue
        try:
            publication = tcpslots.edge_publication(claim)
        except errors.GuardenError as failure:
            sys.stderr.write(
                errors.warn(f"{claim.service} {claim.label}: {failure.message}") + "\n"
            )
            continue
        for uid in tunnel:
            if (uid, publication) in seen:
                continue
            seen.add((uid, publication))
            out.append(
                f"    mod owner uid-owner {uid} daddr {LOOPBACK} proto tcp "
                f"dport {publication} jump ACCEPT;"
            )
    return out


def granted_rule_lines(services) -> list[str]:
    """One ferm line per GRANTED requested rule, deduplicated by content.

    Ungranted requests render nothing: a request installs no rule, and a rule
    nobody granted is the one thing this design refuses to do on a repository's
    word alone.
    """
    out: list[str] = []
    for rule in granted_rules(services):
        granted_by = ", ".join(f"{s} {n}" for s, n in sorted(rule.granted_names))
        out.append(f"# {rule.rule} — granted by {granted_by}")
        out.append(f"    {rules.parse(rule.rule, 'a granted rule').ferm_line()}")
    return out


def _cloudflare_ranges() -> list[str]:
    """The Cloudflare CIDRs the origin allowlist accepts, or a refusal."""
    path = paths.CLOUDFLARE_IPS
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise errors.GuardenError(
            f"{path} cannot be read ({errors.oneline(str(exc))}), and [edge] "
            f"origin_allowlist is cloudflare; write the ranges or set "
            f"origin_allowlist back to off",
            errors.HOST_NOT_AS_ASSUMED,
        ) from exc
    except OSError as exc:
        raise errors.GuardenError(
            f"{path} cannot be read, and [edge] origin_allowlist is cloudflare; "
            f"write the ranges or set origin_allowlist back to off",
            errors.HOST_NOT_AS_ASSUMED,
        ) from exc
    ranges: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            network = ipaddress.ip_network(line, strict=False)
        except ValueError as exc:
            raise errors.GuardenError(
                f"{path}: {line!r} is not a CIDR prefix",
                errors.HOST_NOT_AS_ASSUMED,
            ) from exc
        if network.version != 4:
            continue
        ranges.append(str(network))
    if not ranges:
        raise errors.GuardenError(
            f"{path} names no IPv4 CIDR prefix, and [edge] origin_allowlist is cloudflare",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return sorted(set(ranges), key=ipaddress.ip_network)


def installed() -> str:
    """Read the root-owned .conf files in the firewall directory and in its
    services/ subdirectory, in lexical order over full paths. Non-root-owned
    files are skipped with a warning.
    """
    firewall_dir = paths.FIREWALL
    if not firewall_dir.is_dir():
        return ""
    out = []
    files = sorted([
        *firewall_dir.glob("*.conf"),
        *SERVICES_DIR.glob("*.conf"),
    ], key=str)
    for conf_file in files:
        try:
            stat = conf_file.stat()
            if stat.st_uid != 0:
                warn(f"skipping non-root-owned firewall file: {conf_file.name} (uid={stat.st_uid})")
                continue
            out.append(conf_file.read_text(encoding="utf-8"))
        except OSError as exc:
            raise errors.GuardenError(
                f"{conf_file} could not be read: {exc.strerror}", errors.HOST_NOT_AS_ASSUMED
            ) from exc
    return "\n".join(out)


def _read_file(path: Path) -> str:
    """Read a single config file, returning empty string if absent."""
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def unit_installed() -> bool:
    """Whether this host has guarden's firewall to load a render into.

    `load_set` reads this, and so does the mutator before it renders on a
    service's behalf: `soil firewall --apply` is what installs the unit, and a
    host that has never run it has no `50-services.conf` loaded — so its loopback
    deny is not in force and no service uid is missing from a ruleset. Once the
    unit is there, every render has to carry every uid in the registry (spec 7.6)
    and a creation has to reach it (ticket 296).
    """
    return paths.PREFIX.joinpath(*UNIT_PATH).is_file()


def load_set() -> None:
    """Put the rendered set in force, or say that it is not in force yet."""
    if not unit_installed():
        sys.stderr.write(
            errors.warn(
                f"{SERVICES_CONF} is written and is what guarden intends, but {UNIT} is not "
                f"installed on this host, so nothing has loaded it into the running ruleset"
            )
        )
        return
    result = tool.call(["systemctl", "reload-or-restart", UNIT])
    if result.ok:
        return
    detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
    raise errors.GuardenError(
        f"{UNIT} did not load the new rules, so the old ones stay: "
        f"{detail or result.returncode}. Run `weedr firewall sync` once it can",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _wanted(config) -> dict[Path, str]:
    """Every file weedr owns here, as the registry and the grants render it now."""
    services = _load_services()
    tcp_claims = tcpslots.claims()
    main_body, service_bodies = render(
        config, collect(services, tcp_claims), services, tcp_claims
    )
    return {
        SERVICES_CONF: main_body,
        **{SERVICES_DIR / f"{name}.conf": body for name, body in service_bodies.items()},
    }


def _installed_files() -> dict[Path, str]:
    return {
        path: _read_file(path)
        for path in (SERVICES_CONF, *SERVICES_DIR.glob("*.conf"))
        if path.is_file()
    }


def _write_files(files: dict[Path, str]) -> None:
    SERVICES_DIR.mkdir(parents=True, exist_ok=True)
    before = _installed_files()
    for path in before.keys() - files.keys():
        path.unlink()
    for path, body in files.items():
        if before.get(path) != body:
            conf.write_file(path, body, SERVICES_MODE, owner=owner())


def matches_registry() -> bool:
    """Whether the installed files are what `sync` would write. An upgrade changes the
    render, and nothing else on a quiet host asks for one."""
    with conf.lock("firewall"):
        try:
            return _wanted(config_mod.load()) == _installed_files()
        except errors.GuardenError as failure:
            warn(f"the firewall rules cannot be rendered: {failure}")
            return False


def install(config) -> str:
    """Render, write and load the rules. The files are the loaded rules: a set that does
    not load is taken back, so a boot loads the old one and the next sync tries again."""
    with conf.lock("firewall"):
        wanted, before = _wanted(config), _installed_files()
        if wanted == before:
            return ""
        _write_files(wanted)
        try:
            load_set()
        except errors.GuardenError:
            _write_files(before)
            raise
    return "".join(
        _diff(before.get(path, ""), wanted.get(path, ""), path)
        for path in sorted(before.keys() | wanted.keys())
    )


def _diff(before: str, after: str, path) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"{path} (installed)",
            tofile=f"{path} (rendered)",
        )
    )


def sync() -> str:
    """Idempotent re-render of all firewall rules from current registry state.

    Re-renders ``50-services.conf`` and ``services/*.conf`` from the registry
    and the overrides, writing them only when they changed, and returns the
    unified diff of every file it changed.  A host whose on-disk rules have drifted
    from the registry can be brought back into agreement without re-running
    each granting operation; allocation is untouched.
    """
    config = config_mod.load()
    return install(config)


def print_diff(diff: str) -> None:
    if diff:
        sys.stdout.write(diff if diff.endswith("\n") else diff + "\n")


def _distinct(numbers: list[int]) -> list[int]:
    """`granted` is a set of port numbers: tcp and udp on one number are two grants
    and one port, and reporting it twice would name a port granted once."""
    return list(dict.fromkeys(numbers))


def listing() -> list[dict]:
    out: list[dict] = []
    for loaded in _load_services(manifests=False):
        record = loaded.record
        granted = _distinct(loaded.overrides.granted_numbers())
        requested = list(record.ports_requested)
        out.append(
            {
                "name": record.service,
                "requested": requested,
                "granted": granted,
                "pending": [port for port in requested if port not in granted],
            }
        )
    return out


def as_text(services: list[dict]) -> str:
    width = max((len(entry["name"]) for entry in services), default=0)
    lines = [f"{'SERVICE'.ljust(width)}  {'REQUESTED':<20}  {'GRANTED':<20}  PENDING"]
    for entry in services:
        lines.append(
            f"{entry['name'].ljust(width)}  {_ports(entry['requested']):<20}  "
            f"{_ports(entry['granted']):<20}  {_ports(entry['pending'])}"
        )
        api = _api_publication(entry["name"])
        if api:
            lines.append(
                f"{''.ljust(width)}  api {api} on loopback, host.admin_user only, "
                f"never forwarded"
            )
    return "\n".join(lines) + "\n"


def _api_publication(service: str) -> int | None:
    record = registry.load(service)
    if record is None or not registry.is_control_surface(record):
        return None
    return record.publication.get("api")


def _ports(numbers: list[int]) -> str:
    return ", ".join(str(number) for number in numbers) or "none"


@dataclass
class GrantedRule:
    """One requested rule, keyed by its text, with everyone behind it.

    **`holders` is who asked and `granted_names` is who was granted.** Conflating
    them made `weedr firewall list` — the command for "which service opened this"
    — list no service at all for every pending rule, because a request has no
    grant yet and the listing was built from grants alone.
    """

    chain: str
    rule: str
    holders: list[tuple[str, str]] = field(default_factory=list)
    granted_names: list[tuple[str, str]] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str]:
        return (self.chain, self.rule)

    @property
    def granted(self) -> bool:
        return bool(self.granted_names)

    def object(self) -> dict:
        return {
            "rule": self.rule,
            "chain": self.chain,
            "file": str(SERVICES_CONF),
            "granted": self.granted,
            "requested_by": [
                {"service": service, "name": name}
                for service, name in sorted(self.holders)
            ],
        }


def collect_rules(services) -> list[GrantedRule]:
    """Every requested rule on the box, keyed by its text, with every asker.

    `overrides.toml` is the authority; the registry's granted mirror is not
    consulted, so an admin's file and the rendered ruleset cannot disagree.
    """
    found: dict[tuple[str, str], GrantedRule] = {}
    for loaded in services:
        record = loaded.record
        service = record.service
        allowed = loaded.overrides.firewall
        for entry in record.firewall_requested:
            rule = found.setdefault(
                (entry.chain, entry.rule), GrantedRule(entry.chain, entry.rule)
            )
            if (service, entry.name) not in rule.holders:
                rule.holders.append((service, entry.name))
                if entry.name in allowed:
                    rule.granted_names.append((service, entry.name))
    return [found[key] for key in sorted(found)]


def granted_rules(services) -> list[GrantedRule]:
    return [rule for rule in collect_rules(services) if rule.granted]


def rules_listing() -> list[dict]:
    return [rule.object() for rule in collect_rules(_load_services(manifests=False))]


def rules_as_text(entries: list[dict]) -> str:
    """One line per rule text after deduplication, with every service behind it.

    A rule asked for by two services appears once with both names, because two
    lines for one rule would report the ruleset as being larger than it is.
    """
    if not entries:
        return "no service asks for a firewall rule\n"
    width = max(len(entry["rule"]) for entry in entries)
    chain = max(len(entry["chain"]) for entry in entries)
    lines = [f"{'RULE'.ljust(width)}  {'CHAIN'.ljust(chain)}  {'STATE':<9}  SERVICES"]
    for entry in entries:
        services = ", ".join(
            f"{ask['service']} {ask['name']}" for ask in entry["requested_by"]
        )
        state = "installed" if entry["granted"] else "pending"
        lines.append(
            f"{entry['rule'].ljust(width)}  {entry['chain'].ljust(chain)}  "
            f"{state:<9}  {services}"
        )
    return "\n".join(lines) + "\n"


def requested_rule(record, name: str):
    """The requested rule called `name`, or exit 2 naming what was asked for.

    A grant with no request behind it is an admin typing a rule into a file that
    no manifest will ever fill in, so the answer is a rejected input and it names
    the entries that do exist — otherwise the operator is left guessing which
    spelling was meant.
    """
    for entry in record.firewall_requested:
        if entry.name == name:
            return entry
    asked = ", ".join(sorted({e.name for e in record.firewall_requested})) or "none"
    raise errors.GuardenError(
        f"{record.service!r} asked for no firewall rule named {name!r}; the rules its "
        f"manifest's `firewall:` block names are: {asked}",
        errors.REJECTED_INPUT,
    )

