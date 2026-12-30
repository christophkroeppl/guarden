"""`/usr/lib/guarden/modules/<name>/module.toml`: the module registry.

spec 3.6. There is no registry file: the directory is the
registry, and `weedr module list` reads that directory plus `[modules]
enabled` in `guarden.toml` and nothing else.

A module declares the services it installs, the shared programs it relies on,
the ingress it declares for forwarding, whether the service has an API, and the
modules it requires. It declares no path, no mode and no grant, and it
contributes no code.

`ingress` entries are `<entrypoint>:<port>/<proto>`. The name is an entrypoint
of the shipped unit source, the number is the port that entrypoint listens on
and the public port the kernel forwards to it, and the protocol is the one the
nat rule carries: `443/udp` is a different protocol and a different rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from guarden import conf, edgeconf, errors, names, paths

TOP_LEVEL_KEYS = {"name", "requires", "services", "switches"}
SERVICE_KEYS = {
    "service", "ingress", "tcp_ingress", "api", "tunnel_entrypoint", "tunnel_tls_entrypoint",
}
SWITCH_KEYS = {"program"}
PROGRAMS = ("soil", "weedr", "loom", "roots", "twig", "furrow", "hose", "stakes")

PORT_MIN = 1
PORT_MAX = 65535
PROTOCOLS = ("tcp", "udp")


@dataclass(frozen=True)
class Service:
    name: str
    ingress: tuple[str, ...]
    api: bool
    tunnel_entrypoint: str = ""
    tunnel_tls_entrypoint: str = ""
    tcp_ingress: tuple[str, ...] = ()


@dataclass(frozen=True)
class Module:
    name: str
    directory: Path
    requires: tuple[str, ...]
    services: tuple[Service, ...]
    switches: tuple[str, ...]

    def service(self, name: str) -> Service | None:
        return next((entry for entry in self.services if entry.name == name), None)

    def forwards(self) -> list[tuple[str, str, int, str]]:
        """One `(service, entrypoint, port, protocol)` per declared ingress.

        The order is the declaration's, and every reader sorts or counts on it,
        so a module's ingress list is the order its rules are written in.
        """
        out: list[tuple[str, str, int, str]] = []
        for entry in self.services:
            for value in entry.ingress:
                endpoint, _, number = value.partition(":")
                port, _, protocol = number.partition("/")
                out.append((entry.name, endpoint.strip(), int(port), protocol))
        return out

    def ingress_for(self, service: str) -> list[tuple[str, int, str]]:
        return [
            (endpoint, port, protocol)
            for name, endpoint, port, protocol in self.forwards()
            if name == service
        ]

    def tcp_forwards(self) -> list[tuple[str, str, int, str]]:
        """One `(service, entrypoint, port, protocol)` per declared TCP ingress.

        TCP ingress is the edge's slot pool: a service claims one slot in its
        root-owned overrides, and the slot is what Traefik listens on. The
        protocol is always `tcp`; `check_entrypoints` refuses anything else.
        """
        out: list[tuple[str, str, int, str]] = []
        for entry in self.services:
            for value in entry.tcp_ingress:
                endpoint, _, number = value.partition(":")
                port, _, protocol = number.partition("/")
                out.append((entry.name, endpoint.strip(), int(port), protocol))
        return out

    def tcp_ingress_for(self, service: str) -> list[tuple[str, int, str]]:
        return [
            (endpoint, port, protocol)
            for name, endpoint, port, protocol in self.tcp_forwards()
            if name == service
        ]

    def edge(self) -> Service | None:
        """The service this module declares an edge for, if it declares one."""
        return next(
            (entry for entry in self.services if entry.ingress or entry.tcp_ingress),
            None,
        )


def directory(name: str) -> Path:
    return paths.MODULES / name


def manifest_path(name: str) -> Path:
    return directory(name) / "module.toml"


def available() -> list[str]:
    """Every module the installation ships, in name order."""
    if not paths.MODULES.is_dir():
        return []
    return sorted(
        path.name for path in paths.MODULES.iterdir() if (path / "module.toml").is_file()
    )


def source_of(module: str, service: str) -> Path:
    """The shipped manifest and unit source for one of a module's services.

    Derived from the module and the service name, never declared: spec 5.3's
    rule is that no caller may name a location, and a root-owned program
    reading a root-owned path it shipped is not a caller naming one.
    """
    return directory(module) / service


def enabled(config) -> tuple[str, ...]:
    return tuple(config.modules)


def _type_error(where: Any, key: str, want: str) -> errors.GuardenError:
    return errors.GuardenError(f"{where}: {key} is not {want}", errors.HOST_NOT_AS_ASSUMED)


def _str(table: dict, key: str, where: Any, default: str = "") -> str:
    value = table.get(key, default)
    if not isinstance(value, str):
        raise _type_error(where, key, "a string")
    return value


def _bool(table: dict, key: str, where: Any) -> bool:
    value = table.get(key, False)
    if not isinstance(value, bool):
        raise _type_error(where, key, "a boolean")
    return value


def _string_list(table: dict, key: str, where: Any) -> list[str]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise _type_error(where, key, "a list of strings")
    return list(value)


def _closed(table: dict, allowed: set[str], where: Any) -> None:
    extra = sorted(set(table) - allowed)
    if extra:
        raise errors.GuardenError(
            f"{where}: unknown key {extra[0]!r}", errors.HOST_NOT_AS_ASSUMED
        )


def read(name: str) -> Module:
    """One module, from its own file. A name that ships nothing is exit `2`.

    The name is the caller's input and the directory is guarden's own
    installation, so a name naming no shipped module is a rejected input rather
    than a host that is out of state.
    """
    names.validate(name, "module name")
    where = manifest_path(name)
    if not where.is_file():
        raise errors.GuardenError(
            f"there is no module {name!r}: {where} does not exist, and the modules this "
            f"installation ships are: {', '.join(available()) or 'none'}"
        )
    document = conf.read_toml(where)
    _closed(document, TOP_LEVEL_KEYS, where)
    declared = _str(document, "name", where)
    if declared != name:
        raise errors.GuardenError(
            f"{where} declares name = {declared!r} and lives in the {name!r} directory; a "
            f"module's name is the directory it ships as"
        )
    services: list[Service] = []
    rows = document.get("services", [])
    if not isinstance(rows, list):
        raise _type_error(where, "services", "a list of [[services]] tables")
    for row in rows:
        if not isinstance(row, dict):
            raise _type_error(where, "services", "a list of [[services]] tables")
        _closed(row, SERVICE_KEYS, f"{where} a service")
        service = _str(row, "service", f"{where} a service")
        if not service:
            raise errors.GuardenError(f"{where}: a [[services]] entry names no service")
        names.validate(service, "module service name")
        services.append(
            Service(
                name=service,
                ingress=tuple(_ingress(row, service, where)),
                api=_bool(row, "api", f"{where} the service {service}"),
                tunnel_entrypoint=_str(
                    row, "tunnel_entrypoint", f"{where} the service {service}", ""
                ),
                tunnel_tls_entrypoint=_str(
                    row, "tunnel_tls_entrypoint", f"{where} the service {service}", ""
                ),
                tcp_ingress=tuple(_ingress(row, service, where, key="tcp_ingress")),
            )
        )
    seen = [entry.name for entry in services]
    if len(set(seen)) != len(seen):
        raise errors.GuardenError(
            f"{where}: the service {sorted({n for n in seen if seen.count(n) > 1})[0]!r} is "
            f"declared twice; a module installs a service once"
        )
    _check_tcp_ingress(services, where)
    programs = _switches(document, where)
    return Module(
        name=name,
        directory=directory(name),
        requires=tuple(dict.fromkeys(_string_list(document, "requires", where))),
        services=tuple(services),
        switches=programs,
    )


def _switches(document: dict, where: Any) -> tuple[str, ...]:
    switches = document.get("switches", [])
    if not isinstance(switches, list):
        raise _type_error(where, "switches", "a list of [[switches]] tables")
    programs: list[str] = []
    for row in switches:
        if not isinstance(row, dict):
            raise _type_error(where, "switches", "a list of [[switches]] tables")
        _closed(row, SWITCH_KEYS, f"{where} a switch")
        program = _str(row, "program", f"{where} a switch")
        if program not in PROGRAMS:
            raise errors.GuardenError(
                f"{where}: [[switches]] names the program {program!r}, and the programs are "
                f"{', '.join(PROGRAMS)}"
            )
        programs.append(program)
    return tuple(dict.fromkeys(programs))


def _ingress(row: dict, service: str, where: Any, key: str = "ingress") -> list[str]:
    """`<entrypoint>:<port>/<proto>` per forwarded port, every part checked."""
    out: list[str] = []
    for value in _string_list(row, key, f"{where} the service {service}"):
        endpoint, separator, number = value.partition(":")
        endpoint = endpoint.strip()
        port, slash, protocol = number.partition("/")
        if not separator or not endpoint or not slash:
            raise errors.GuardenError(
                f"{where}: the {key} entry {value!r} of {service} is not "
                f"`<entrypoint>:<port>/<proto>`; the entrypoint is one the shipped unit source "
                f"defines, the port is the one it listens on, and the protocol is the one the "
                f"nat rule carries"
            )
        try:
            number_value = int(port)
        except ValueError:
            number_value = 0
        if not PORT_MIN <= number_value <= PORT_MAX:
            raise errors.GuardenError(
                f"{where}: the ingress entry {value!r} of {service} carries port {port!r}, and "
                f"a port is {PORT_MIN}-{PORT_MAX}"
            )
        if protocol not in PROTOCOLS:
            raise errors.GuardenError(
                f"{where}: the ingress entry {value!r} of {service} carries the protocol "
                f"{protocol!r}, and the protocols are {', '.join(PROTOCOLS)}"
            )
        out.append(f"{endpoint}:{port}/{protocol}")
    if len(set(out)) != len(out):
        raise errors.GuardenError(
            f"{where}: the service {service} declares the same ingress entry twice"
        )
    return out


def _check_tcp_ingress(services: list[Service], where: Any) -> None:
    """TCP slots are tcp, unique by name and port, and disjoint from `ingress`.

    A slot and an ingress entry sharing a port would be two DNAT rules for one
    public port, and two slots sharing an entrypoint name would be two
    entrypoints the unit source declares once. Both are refused at read time,
    not only when `weedr module add` happens to validate the edge.
    """
    carriers = [entry.name for entry in services if entry.tcp_ingress]
    if len(carriers) > 1:
        raise errors.GuardenError(
            f"{where}: {carriers[0]!r} and {carriers[1]!r} both declare tcp_ingress, and the "
            f"edge is one service with one slot pool"
        )
    for entry in services:
        if entry.tcp_ingress and not entry.ingress:
            raise errors.GuardenError(
                f"{where}: the service {entry.name} declares tcp_ingress and no ingress, and "
                f"the TCP slot pool belongs to the edge, which declares ingress"
            )
    for entry in services:
        plain = {value.partition(":")[0]: value.partition(":")[2] for value in entry.ingress}
        plain_ports = {value.partition(":")[2] for value in entry.ingress}
        seen_names: set[str] = set()
        seen_ports: set[str] = set()
        for value in entry.tcp_ingress:
            endpoint, _, number = value.partition(":")
            if number.partition("/")[2] != "tcp":
                raise errors.GuardenError(
                    f"{where}: the service {entry.name} declares the TCP ingress {value!r}, "
                    f"and a TCP slot carries tcp only"
                )
            if endpoint in plain or number in plain_ports:
                raise errors.GuardenError(
                    f"{where}: the service {entry.name} declares {value!r} in tcp_ingress "
                    f"and the same entrypoint or port in ingress, and one entrypoint is one job"
                )
            if endpoint in seen_names:
                raise errors.GuardenError(
                    f"{where}: the service {entry.name} declares the TCP entrypoint "
                    f"{endpoint!r} twice"
                )
            if number in seen_ports:
                raise errors.GuardenError(
                    f"{where}: the service {entry.name} declares the TCP port {number!r} twice"
                )
            seen_names.add(endpoint)
            seen_ports.add(number)


def check_entrypoints(module: Module, service: str, found: dict[str, edgeconf.Entrypoint]) -> None:
    """Every ingress `service` declares is an entrypoint its own source has.

    A publication forwards to a loopback port a container is already listening
    on, so a module that named an entrypoint its own source does not have — or
    gave a port the entrypoint does not bind — forwards to nothing. Both are
    exit `2`, because the module's own files are input. `api = true` with no
    entrypoint serving the API is the same claim and is refused the same way.
    """
    for declared, endpoint, port, protocol in module.forwards():
        if declared != service:
            continue
        entry = found.get(endpoint)
        if entry is None:
            raise errors.GuardenError(
                f"the module {module.name!r} declares the ingress entrypoint {endpoint!r} for "
                f"{service}, and its shipped unit source declares "
                f"{', '.join(found) or 'no entrypoint'}"
            )
        if entry.port != port:
            raise errors.GuardenError(
                f"the module {module.name!r} forwards {port}/{protocol} to the entrypoint "
                f"{endpoint!r}, and that entrypoint binds :{entry.port}"
            )
    plain = {endpoint for name, endpoint, _, _ in module.forwards() if name == service}
    for declared, endpoint, port, protocol in module.tcp_forwards():
        if declared != service:
            continue
        if protocol != "tcp":
            raise errors.GuardenError(
                f"the module {module.name!r} declares the TCP ingress entry {endpoint}:"
                f"{port}/{protocol} for {service}, and a TCP slot carries tcp only"
            )
        if endpoint in plain:
            raise errors.GuardenError(
                f"the module {module.name!r} declares the entrypoint {endpoint!r} in both "
                f"ingress and tcp_ingress for {service}, and one entrypoint is one job"
            )
        entry = found.get(endpoint)
        if entry is None:
            raise errors.GuardenError(
                f"the module {module.name!r} declares the TCP ingress entrypoint {endpoint!r} "
                f"for {service}, and its shipped unit source declares "
                f"{', '.join(found) or 'no entrypoint'}"
            )
        if entry.port != port:
            raise errors.GuardenError(
                f"the module {module.name!r} forwards TCP {port}/{protocol} to the entrypoint "
                f"{endpoint!r}, and that entrypoint binds :{entry.port}"
            )
    declared = module.service(service)
    if declared is not None and declared.api and edgeconf.api_port(found, service) is None:
        raise errors.GuardenError(
            f"the module {module.name!r} declares api = true for {service} and its shipped unit "
            f"source enables the traefik API on no entrypoint, so the publication it allocates "
            f"would be accepted by the firewall and answered by nothing"
        )
    if declared is not None:
        for field, endpoint in (
            ("tunnel_entrypoint", declared.tunnel_entrypoint),
            ("tunnel_tls_entrypoint", declared.tunnel_tls_entrypoint),
        ):
            if endpoint:
                _check_tunnel_entrypoint(
                    module, service, field, endpoint, found, plain,
                    {item for name, item, _, _ in module.tcp_forwards() if name == service},
                )


def _check_tunnel_entrypoint(
    module: Module,
    service: str,
    field: str,
    endpoint: str,
    found: dict[str, edgeconf.Entrypoint],
    plain: set[str],
    tcp_endpoints: set[str],
) -> None:
    entry = found.get(endpoint)
    if entry is None:
        raise errors.GuardenError(
            f"the module {module.name!r} declares {field} = {endpoint!r} for {service}, and "
            f"its shipped unit source declares {', '.join(found) or 'no entrypoint'}"
        )
    if field == "tunnel_tls_entrypoint" and not entry.tls:
        raise errors.GuardenError(
            f"the module {module.name!r} declares {field} = {endpoint!r} for {service}, and "
            f"that entrypoint does not terminate TLS"
        )
    if entry.redirect:
        raise errors.GuardenError(
            f"the module {module.name!r} declares {field} = {endpoint!r} for {service}, and "
            f"that entrypoint is a redirect"
        )
    if entry.api:
        raise errors.GuardenError(
            f"the module {module.name!r} declares {field} = {endpoint!r} for {service}, and "
            f"that entrypoint serves the API"
        )
    if endpoint in plain or endpoint in tcp_endpoints:
        raise errors.GuardenError(
            f"the module {module.name!r} declares {field} = {endpoint!r} for {service}, and "
            f"that entrypoint is also declared in ingress or tcp_ingress"
        )
    if field == "tunnel_tls_entrypoint" and endpoint == "websecure":
        raise errors.GuardenError(
            f"the module {module.name!r} declares tunnel_tls_entrypoint = 'websecure' for "
            f"{service}, and the public entrypoint cannot also be the tunnel entrypoint"
        )
    if not entry.port:
        raise errors.GuardenError(
            f"the module {module.name!r} declares {field} = {endpoint!r} for {service}, and "
            f"that entrypoint binds no port"
        )
    for other_name, other in found.items():
        if other_name != endpoint and other.port == entry.port:
            raise errors.GuardenError(
                f"the module {module.name!r} declares {field} = {endpoint!r} for {service}, "
                f"and {other_name!r} binds the same container port :{entry.port}"
            )


def listing(config) -> dict[str, list[str]]:
    """`weedr module list`: the directory plus `[modules] enabled`, nothing else."""
    shipped = available()
    return {
        "enabled": [name for name in config.modules],
        "available": shipped,
    }


def enabled_modules(enabled) -> list[Module]:
    """The named modules, read. A module that cannot be read is exit `1`:
    the module files are guarden's own installation, not caller input."""
    modules: list[Module] = []
    for name in enabled:
        try:
            modules.append(read(str(name)))
        except errors.GuardenError as failure:
            raise errors.GuardenError(failure.message, errors.HOST_NOT_AS_ASSUMED) from failure
    return modules


def edge_services(enabled) -> list[tuple[Module, Service]]:
    """The named modules that declare an edge, each with the service that is it."""
    return [
        (module, entry)
        for module in enabled_modules(enabled)
        if (entry := module.edge()) is not None
    ]


def module_ingress(enabled, records) -> list[tuple[int, str, int]]:
    """The named modules' declared ingress, each with the publication it lands on.

    `(port, protocol, publication)`, in declaration order. The publication is
    read from the service's registry rather than assumed, because it is
    allocated from `ingress.publication_range` and no number in this design is
    fixed; the registry key is the **entrypoint**, so `80/tcp` and `443/tcp`
    land on two different entrypoints' publications and only `443/udp` shares
    `443/tcp`'s. `records` maps a service name to its record or `None`.

    A module whose service is not installed yet contributes nothing, which is
    what "a fresh host has no ingress" means, and a declared entrypoint with
    no allocated publication yet is the same case: the edge is being created
    and the nat rules arrive with the next converge.
    """
    found: list[tuple[int, str, int]] = []
    for module in enabled_modules(enabled):
        for entry in module.services:
            if not entry.ingress:
                continue
            record = records(entry.name)
            if record is None:
                continue
            for value in entry.ingress:
                endpoint, _, number = value.partition(":")
                port, _, protocol = number.partition("/")
                publication = record.publication.get(endpoint.strip())
                if publication is not None:
                    found.append((int(port), protocol, int(publication)))
    return found


@dataclass(frozen=True)
class TcpSlot:
    """One entrypoint in an edge module's TCP slot pool."""

    module: str
    service: str
    entrypoint: str
    port: int


def tcp_slots(config) -> list[TcpSlot]:
    """Every enabled module's TCP slots, in declaration order.

    The slot is the unit of per-service TCP ingress: plain TCP has no SNI, so
    one Traefik entrypoint carries one upstream. A service claims one in its
    root-owned overrides, and the claim is persisted there rather than derived
    twice by the two programs that read it (roots and the firewall).
    """
    out: list[TcpSlot] = []
    seen: dict[str, int] = {}
    plain_names: set[str] = set()
    plain_ports: set[int] = set()
    for module in enabled_modules(config.modules):
        name = module.name
        for entry in module.services:
            for endpoint, port, _protocol in module.ingress_for(entry.name):
                plain_names.add(endpoint)
                plain_ports.add(port)
            for endpoint, port, _protocol in module.tcp_ingress_for(entry.name):
                if endpoint in seen:
                    raise errors.GuardenError(
                        f"the enabled modules declare the TCP slot {endpoint!r} twice, and "
                        f"one slot is one entrypoint"
                    )
                if port in seen.values():
                    raise errors.GuardenError(
                        f"the enabled modules declare two TCP slots on port {port}, and one "
                        f"public port is one DNAT"
                    )
                if endpoint in plain_names or port in plain_ports:
                    raise errors.GuardenError(
                        f"the enabled modules declare {endpoint}:{port} as both ingress and "
                        f"TCP ingress, and one entrypoint is one job"
                    )
                seen[endpoint] = port
                out.append(TcpSlot(module=name, service=entry.name, entrypoint=endpoint, port=port))
    return out


AUTH_MODULE = "auth-authelia"


def auth_provider(module: Module) -> str | None:
    """The service a `auth: true` route is put behind, from this module's services.

    It is the module's own service and never a name in its file: a module
    declares services, and the marker names one of them, so the marker is
    derived rather than another value a module could state.
    """
    if module.name != AUTH_MODULE or not module.services:
        return None
    return module.services[0].name


def write_auth_provider(module: Module) -> str | None:
    """Write the marker, once, and only for the auth-authelia module.

    Called from `weedr module add` and from nothing else — not from a service
    install, not from a render, not from a sync. A module that is not `auth-authelia`
    returns without touching the file, so adding `gate-traefik` cannot overwrite it and
    a re-add of a module that has not changed rewrites nothing.
    """
    service = auth_provider(module)
    if service is None or edgeconf.marker_is_current(service):
        return None
    edgeconf.write_marker(service)
    return service
