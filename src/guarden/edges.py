"""The mutator's half of a declared edge: its publication and its credential.

spec 5.3 steps 6 and 10, spec 7.4 and §7.6. One `needs:` entry produces three
things: a loopback publication the provider binds and the consumer dials, a
record in the consumer's registry, and a credential scoped to that edge.

**The number is the provider's own allocation, copied into the consumer's edge.**
It cannot be a second allocation: the provider's container binds one
`PublishPort=127.0.0.1:<pub>:<port>` and the consumer's `<AS>_PORT` has to name
it, so two independent numbers are two ports where one is expected. The copy is
what `render.edge_publications` reads and what `firewall.consumer_uids` grants
against, so the variable, the rule and the bind cannot disagree.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Iterable
from urllib.parse import quote

from guarden import apps as apps_mod
from guarden import conf, credentials, edgeresolve, errors, exposure, gate, names, registry, tool
from guarden import config as config_mod
from guarden import manifest as manifest_mod

AUTH_DATABASE = "database"
AUTH_SECRET = "secret"
AUTH_NONE = "none"

VIA_TUNNEL = manifest_mod.VIA_TUNNEL
TUNNEL_PORT = manifest_mod.TUNNEL_PORT

ENGINE = "postgres"
PSQL_USER = "postgres"
MIN_VERSION = 100000
READY_WAIT = 60.0
READY_POLL = 0.5
NOT_READY = (1, 2)  # pg_isready: refuses connections, does not answer
SERVICE_CWD = "/tmp"
MAX_IDENTIFIER = 63


def credential_key(kind: str, edge: manifest_mod.Edge) -> str:
    """`<AS>_SECRET` for a secret edge, `<AS>_PASSWORD` for a database one.

    The name IS the schema's key, which is what the gate's `@required` check and the
    example-placeholder comparison both match on, so it carries no port. Two edges
    of one service that shared a prefix would share a value, and `as:` being the
    prefix is what makes that unexpressible: the schema declares one credential per
    prefix. The PORT and the AS distinguish two edges in the REGISTRY (see
    `edge_key`), which is where two edges of one provider are told apart.
    """
    return key_of(kind, edge.variable)


def key_of(kind: str, prefix: str) -> str:
    """The same key from the prefix alone, for a caller that holds no `Edge`.

    `weedr service start` re-attempts step 10 from the consumer's registry entry
    (`provision_pending`), and a registry record carries `as:` rather than a
    parsed `needs:` entry — so the one rule for the name lives here and both
    callers read it.
    """
    suffix = "SECRET" if kind == AUTH_SECRET else "PASSWORD"
    return f"{prefix.upper()}_{suffix}"


def role_name(consumer: str) -> str:
    """The role a `database` edge creates in its provider: the consumer's own name.

    **One role per consumer, per provider.** The edge is the unit of
    authorization (spec 7.6), so the role is the consumer's identity inside the
    provider, and a second database is a second database OWNED by that one role
    rather than a second authority to revoke. That is what makes `databases:` a
    list of objects under one credential instead of several, and it is why the
    role does not carry the database's name.
    """
    return consumer


def database_names(consumer: str, databases: tuple[str, ...] = ()) -> tuple[str, ...]:
    """The databases one `database` edge owns: the consumer's, or one per name.

    `<consumer>` alone when the manifest names none, so a consumer keeps the one
    database named after itself; `databases: [odoo, btcpay]` gives
    `<consumer>-odoo` and `<consumer>-btcpay`.

    **The consumer's name is the prefix because the provider is SHARED.** A
    staging and a production service of one workload both asking for `odoo` are
    two databases and not one, and a database name is a global name inside the
    provider's engine — so the half the manifest chooses is the suffix only, and
    the half that keeps two consumers apart is guarden's. The name is what the
    consumer is told to dial (`<AS>_DATABASE`), and the renderer derives it from
    this same function, so the two cannot disagree.
    """
    if not databases:
        return (consumer,)
    return tuple(f"{consumer}-{name}" for name in databases)


def variables(consumer: str, edge: manifest_mod.Edge, host: str = "",
              port: int = 0) -> dict[str, str]:
    """What the environment file says about one edge."""
    rows = {f"{edge.variable}_HOST": host, f"{edge.variable}_PORT": str(port)}
    if edge.auth == AUTH_DATABASE:
        rows[f"{edge.variable}_USER"] = role_name(consumer)
        names = database_names(consumer, edge.databases)
        for database, name in zip(edge.databases or ("",), names, strict=True):
            rows["_".join(filter(None, (edge.variable, database.upper(), "DATABASE")))] = name
    return rows


def edge_urls(consumer: str, edge: manifest_mod.Edge) -> dict[str, str]:
    """The credential a `url:` edge's connection URL is planted under, and its database.

    The key carries the database's name the way `<AS>_<NAME>_DATABASE` does: every
    preview of a service shares one credential store, so two refs that name
    different databases need two keys.
    """
    if not edge.url:
        return {}
    key = "_".join([edge.variable, *(name.upper() for name in edge.databases), "URL"])
    return {key: database_names(consumer, edge.databases)[0]}


def wanted_urls(consumer: str, document: manifest_mod.Manifest) -> set[str]:
    return {key for edge in document.needs for key in edge_urls(consumer, edge)}


def _wanted_edges(record: registry.Registry, document: manifest_mod.Manifest,
                  config: config_mod.Config) -> set[str]:
    return {
        edge_key(resolve_name(config, record.environment, edge, record.project),
                 TUNNEL_PORT if edge.tunnelled else edge.port, edge.prefix)
        for edge in document.needs
    }


def _edge_credentials(entries: Iterable[dict]) -> set[str]:
    """The credentials guarden planted for these edges; a tunnel's is the vendor's."""
    return {
        key_of(entry["auth"], entry["as"]) for entry in entries
        if entry.get("as") and entry.get("via") != VIA_TUNNEL
        and entry.get("auth") in (AUTH_DATABASE, AUTH_SECRET)
    }


def url_keys(record: registry.Registry) -> dict[str, str]:
    """Every composed credential of a service, and the password it is composed from."""
    return {
        key: key_of(AUTH_DATABASE, record.edges[claim["edge"]]["as"])
        for key, claim in record.urls.items()
    }


def password_keys(record: registry.Registry) -> set[str]:
    return {
        key_of(AUTH_DATABASE, entry["as"])
        for entry in record.edges.values()
        if entry.get("auth") == AUTH_DATABASE and entry.get("as")
    }


def unquotable(password: str) -> bool:
    return any(char in password for char in "\0\r\n")


def connection_url(role: str, password: str, host: str, port: int, database: str) -> str:
    user, secret, name = (quote(part, safe="") for part in (role, password, database))
    return f"postgres://{user}:{secret}@{host}:{port}/{name}"


def check_urls(document: manifest_mod.Manifest, schema: set[str],
               environment: dict[str, set[str]]) -> None:
    """Refuse a `url:` name, or the credential behind it, that something else holds.

    `environment` is what each container of the unit source sets itself. Every
    container of the service carries every edge, so a name one of them sets is
    taken for all of them.
    """
    taken = {name: f"the environment of the container {container!r} sets it"
             for container, names in environment.items() for name in names}
    taken |= {name: "the secret schema declares it" for name in schema}
    keys: set[str] = set()
    for edge in document.needs:
        generated = [*variables("", edge)]
        if edge.auth != AUTH_NONE:
            generated.append(credential_key(edge.auth, edge))
        taken |= {name: f"the edge `as: {edge.prefix}` generates it" for name in generated}
    taken |= {f"{sibling.variable}_{kind}": f"the sibling {sibling.container!r} generates it"
              for sibling in document.siblings for kind in ("HOST", "PORT")}
    for edge in document.needs:
        for key in edge_urls("", edge):
            if key in schema or key in keys:
                raise errors.GuardenError(
                    f"the manifest {document.source}: the edge `as: {edge.prefix}` has a `url:`, "
                    f"which guarden plants as the credential {key}, and "
                    + ("the secret schema declares that key" if key in schema
                       else "another edge plants that key")
                )
            keys.add(key)
        for name in edge.url:
            if name in taken:
                raise errors.GuardenError(
                    f"the manifest {document.source}: the edge `as: {edge.prefix}` names {name} "
                    f"in `url:`, and {taken[name]}"
                )
            taken[name] = f"the `url:` of the edge `as: {edge.prefix}` names it"


def resolve_name(config: config_mod.Config, environment: str, edge: manifest_mod.Edge,
                 project: str = "") -> str:
    """The concrete provider this edge dials: the host's pin, then the track's.

    The one consult point for a `needs:` entry's provider name, because the
    mutator writes the registry key from it and the renderer reads it back by
    the same name. See `edgeresolve` for the two tables and the order between
    them.

    **An `app:` entry never reaches either table.** It resolves to
    `<project>-<app>-<environment>` and nothing on the host can move it: a
    sibling is a fact about the repository, and an operator's pin that could
    point staging's `api` at production's would be the promotion this design
    refuses everywhere else (spec 4). `project` is the consumer's own, recorded
    in its registry, and `environment` is the track its deploy is on.
    """
    if edge.app is not None:
        return apps_mod.sibling(project, edge.app, environment)
    return edgeresolve.resolve(config, environment, str(edge.service))


def check(consumer: str, document: manifest_mod.Manifest, environment: str,
          config: config_mod.Config, project: str = "") -> None:
    """Refuse every edge the render would refuse, before anything is created.

    **The render runs in the same command that creates the service**, and it reads
    an edge's publication from the consumer's registry record: the provider's own
    allocation, copied in by `install`. It cannot invent one (§6.3), so an edge
    whose provider is absent, serves no container on that port, or allocates no
    publication for it has no unit the render can write. `service.create` renders
    after identity and after the volumes, so that refusal would land on a service
    that already exists on the box with a registry record and no units — hence this
    check, before identity and before the volumes, making the same answer first.

    This runs before identity and before the volumes, deliberately. `loom render`
    refuses the same edge and always will, but a mutator that discovered it at the end
    of its own ordering would leave a system user, a home and a subvolume behind on the
    way out — a service that exists on the box and in no registry.

    **The derived names are checked here too, and for the same reason.** A
    `database` edge's role and database names are the consumer's, and postgres
    truncates an identifier at 63 bytes — so a name that would be shortened is a
    rejected input, and it is refused before a user, a home and a subvolume exist
    for a service whose own edge could never be created.

    A self-edge and an edge to a preview are exit `2`: the resolved name alone says
    that they are wrong. Every other answer here came from the host's registry, so it
    is exit `1` (spec 1.2, spec 4).
    """
    for edge in document.needs:
        if edge.tunnelled:
            _tunnelled(consumer, edge, environment, config)
            continue
        _identifiers(consumer, edge)
        _installable(consumer, edge, environment, config, project)


def _identifiers(consumer: str, edge: manifest_mod.Edge) -> None:
    """Raise unless every name this edge derives is an identifier postgres keeps."""
    if edge.auth != AUTH_DATABASE:
        return
    for name in (role_name(consumer), *database_names(consumer, edge.databases)):
        if len(name.encode()) <= MAX_IDENTIFIER:
            continue
        raise errors.GuardenError(
            f"the manifest gives {consumer!r} a {ENGINE} name {name!r} that is "
            f"{len(name.encode())} bytes long, and {ENGINE} truncates an identifier at "
            f"{MAX_IDENTIFIER}; the name it kept would not be the name written here, so "
            f"it is refused rather than shortened",
            errors.REJECTED_INPUT,
        )


def edge_key(provider: str, port: int, as_: str = "") -> str:
    """The key one `needs:` entry is recorded under.

    Three entries may name ONE provider, on two ports and one of them twice: a
    provider with a database and a vault container offers two publications, and a
    consumer may ask it for a database twice under two `as:` prefixes. The
    provider and the port alone told apart only the first two, so a second edge
    that shared the port silently replaced the first, and the consumer lost the
    publication and the credential the overwritten entry had. The `as:` prefix
    is the third part: it is the variable name a `needs:` entry declares, it is
    unique per manifest, and it is in every caller's hands beside the provider
    and the port.

    A key written by an earlier guarden carries only provider and port, and is
    still read, so `provider_of` reads it back and an empty prefix keeps it.
    """
    return f"{provider}:{port}:{as_}"


def provider_of(key: str) -> str:
    """The provider name inside an edge key."""
    return key.rsplit(":", 2)[0]


def _not_a_preview(consumer: str, edge, name: str, config: config_mod.Config) -> None:
    track = config.track(names.environment_segment(name))
    if track is None or track.kind != config_mod.INSTANCE:
        return
    raise errors.GuardenError(
        f"{consumer} needs {edge.declared} as {edge.prefix!r}, which resolves to {name!r}, and "
        f"no service may depend on a preview: it can be removed at any time; name a service of "
        f"a track that has no previews, or leave the entry out"
        + (f"; for previews alone, do so in .guarden/service.{track.name}.yml"
           if edge.app is not None else "")
    )


def _offered(consumer: str, edge, provider) -> None:
    """Raise unless the provider offers the kind the consumer wants.

    **The diagnostic names the CONCRETE provider, because that is the service
    the operator has to fix.** The manifest's `needs:` entry may carry a
    logical name, and the host resolves it per track; a refusal that named the
    logical name would send the operator looking for a service that does not
    exist on this host.

    **An `app:` entry is checked against `http`, not against its `as:` prefix.**
    For a credential edge the prefix IS the kind (`as: db` wants `db`); for an
    app edge the prefix only names the variables, because two HTTP edges from one
    provider are two ports and not two kinds. So the provider declares `http`
    once and each consumer of it chooses its own prefix (spec 4).
    """
    kind = "http" if edge.app is not None else edge.prefix
    if kind in provider.provides:
        return
    raise errors.GuardenError(
        f"{consumer} needs {edge.declared} as {edge.prefix!r}, and {provider.service} offers "
        f"{', '.join(provider.provides) or 'nothing'}: the consumer wants the kind "
        f"{kind!r} and the provider does not list it",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _tunnelled(consumer: str, edge, environment: str, config: config_mod.Config) -> str:
    """The producer a `via: tunnel` edge names, or the refusal that says why not.

    **Nothing local is required.** The provider is another host's service: it has
    no registry entry here, names no container on a port here and holds no
    publication this host could copy, so none of that is asked. What this host
    can check it does — a self-edge is the same copy-paste as ever, and a
    provider of that name **registered here** has to publish the named route
    through its own tunnel. A producer recorded `loopback` has no name a
    consumer reaches through the tunnel, and the edge would leave the host and
    never come back.
    """
    name = resolve_name(config, environment, edge)
    if name == consumer:
        raise errors.GuardenError(
            f"{consumer} needs {edge.service!r} as {edge.prefix!r}, which resolves to "
            f"{name!r} — the service that declared it: a self-edge has no consumer "
            f"and is nearly always a copy-paste"
        )
    _not_a_preview(consumer, edge, name, config)
    provider = registry.load(name)
    if provider is not None:
        published_at(provider, edge, config)
    return name


def published_at(provider, edge: manifest_mod.Edge, config: config_mod.Config) -> str:
    """The route label of `provider` published at the edge's `hostname:`.

    The recorded destinations are the authority (spec 3.4) and the derived
    default answers a record an older guarden wrote, which carried none. Either
    way the answer is a destination the tunnel actually carries: a route on the
    edge or on loopback is refused and named, because that name is not reachable
    through the tunnel at all.
    """
    for label in sorted(provider.route_hosts):
        if provider.route_hosts[label] != edge.hostname:
            continue
        recorded = (provider.route_destinations or {}).get(label)
        if recorded is None:
            recorded = exposure.resolve(
                provider, config.track(provider.environment), config.modules
            )
        if recorded == exposure.TUNNEL:
            return label
        raise errors.GuardenError(
            f"{edge.hostname} is the route {label!r} of {provider.service}, and it is "
            f"published {recorded}: no tunnel carries it, so a `via: tunnel` edge naming "
            f"it would leave the host and never come back",
            errors.HOST_NOT_AS_ASSUMED,
        )
    routes = ", ".join(sorted(provider.route_hosts.values())) or "none"
    raise errors.GuardenError(
        f"{provider.service} publishes no route at {edge.hostname}, and a `via: {VIA_TUNNEL}` "
        f"edge dials a route the producer has; its routes are {routes}",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _installable(consumer: str, edge, environment: str, config: config_mod.Config,
                 project: str = "",
                 ) -> tuple[str, registry.Registry, str, int]:
    """The concrete provider, the container serving the edge's port, and the
    publication the consumer dials — or the refusal that says why it cannot.

    One answer for the two callers that need it: `check` asks before anything is
    created and discards it, `record` asks again because the answer is what the
    edge's record has to carry. They are the same question, and a second copy of it
    would be a second answer about which port an edge dials. The provider's own
    manifest is readable here and nowhere else: its tree is `0700` to the provider
    and the mutator is root.
    """
    name = resolve_name(config, environment, edge, project)
    if name == consumer:
        raise errors.GuardenError(
            f"{consumer} needs {edge.declared} as {edge.prefix!r} on port {edge.port}, which "
            f"resolves to {name!r} — the service that declared it: a self-edge has no consumer "
            f"and is nearly always a copy-paste"
        )
    _not_a_preview(consumer, edge, name, config)
    provider = registry.load(name)
    if provider is None:
        raise errors.GuardenError(
            f"{consumer} needs {edge.declared} as {edge.prefix!r} on port {edge.port}, and there "
            f"is no registry entry for {name}: an edge dials the provider's own allocated "
            f"publication, so {name} has to exist before the service that dials it — a poke "
            f"creates services in dependency order",
            errors.HOST_NOT_AS_ASSUMED,
        )
    _offered(consumer, edge, provider)
    container = _serving(provider, edge.port)
    if container is None:
        raise errors.GuardenError(
            f"the manifest of {provider.service} names no container on port {edge.port}, so "
            f"{consumer} has nothing to dial: a provider has to name the container that serves "
            f"that port before its consumer is created",
            errors.HOST_NOT_AS_ASSUMED,
        )
    publication = provider.publication.get(container)
    if not isinstance(publication, int) or isinstance(publication, bool):
        raise errors.GuardenError(
            f"the registry entry for {provider.service} allocates no publication for the "
            f"container {container!r} that serves port {edge.port}, so {consumer} has nothing to "
            f"dial: a deploy of {provider.service} gives it one, and the consumer is created "
            f"after that",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return name, provider, container, publication


def check_claims(record: registry.Registry, document: manifest_mod.Manifest,
                 config: config_mod.Config, ref: str) -> None:
    """Refuse a URL credential another ref holds for another provider.

    The refs of a service share one credential store, so composing it for this one
    would hand the other a login its own manifest does not name.
    """
    for edge in document.needs:
        name = resolve_name(config, record.environment, edge, record.project)
        for key in edge_urls(record.service, edge):
            claim = record.urls.get(key)
            if claim is None or claim["edge"] == edge_key(name, edge.port, edge.prefix):
                continue
            others = [
                repr(record.instances[held].ref if held in record.instances else held)
                if held else record.service
                for held in claim["refs"] if held != ref
            ]
            if others:
                raise errors.GuardenError(
                    f"{record.service} holds {key} for {claim['edge'].rpartition(':')[0]} on "
                    f"behalf of {', '.join(others)}, and the edge "
                    f"`as: {edge.prefix}` dials {name}:{edge.port}: one credential holds one "
                    f"URL, so give this edge another `as:`"
                )


def install(entry: registry.Registry, document: manifest_mod.Manifest,
            config: config_mod.Config, ref: str = "") -> list[str]:
    """Every `needs:` entry: its registry record and its credential. Returns the warnings.

    Edges and URLs are only claimed here. The caller saves the record before it
    composes a URL and after `release` took what is no longer declared, so a run that
    dies leaves a claim without a credential, which the next ingest or removal
    completes, and never the reverse.

    The warning is `_credential`'s: a provider whose container is not running gets a
    credential planted and its role deferred.
    """
    record(entry, document, config, ref)
    warnings: list[str] = []
    for edge in document.needs:
        provider = container = None
        if not edge.tunnelled:
            _, provider, container, _ = _installable(
                entry.service, edge, entry.environment, config, entry.project)
        warnings += _credential(entry, edge, provider, container)
    return warnings


def record(entry: registry.Registry, document: manifest_mod.Manifest,
           config: config_mod.Config, ref: str = "") -> None:
    """The publication each `needs:` entry dials and the edges and URLs this ref claims,
    in memory alone: `ingest --check` renders with them and saves nothing. What the ref
    no longer declares stays until `release`, because the version that is running uses it
    until the new one is installed.

    `check` has already refused every edge that cannot be installed, and this asks
    the same question again because its answer is what the record carries: the
    provider's own allocation, which its registry entry holds and no manifest does.
    """
    wanted: dict[str, dict[str, str]] = {}

    def claim_edge(key: str, dialled: dict) -> None:
        held = entry.holders(entry.edges[key].get("refs")) if key in entry.edges else []
        entry.edges[key] = {**dialled, "refs": sorted({*held, ref})}

    for edge in document.needs:
        if edge.tunnelled:
            name = _tunnelled(entry.service, edge, entry.environment, config)
            claim_edge(edge_key(name, TUNNEL_PORT, edge.prefix), {
                "port": TUNNEL_PORT,
                "as": edge.prefix,
                "auth": edge.auth,
                "databases": [],
                "via": VIA_TUNNEL,
                "hostname": edge.hostname,
            })
            continue
        name, _, _, publication = _installable(
            entry.service, edge, entry.environment, config, entry.project)
        claim_edge(edge_key(name, edge.port, edge.prefix), {
            "port": edge.port,
            "as": edge.prefix,
            "auth": edge.auth,
            "databases": list(edge.databases),
            "publications": [publication],
        })
        for key, database in edge_urls(entry.service, edge).items():
            wanted[key] = {"edge": edge_key(name, edge.port, edge.prefix), "database": database}
    for key, claim in wanted.items():
        refs = entry.urls.get(key, {}).get("refs", [])
        entry.urls[key] = {**claim, "refs": sorted({*refs, ref})}


def release(record: registry.Registry, ref: str,
            document: manifest_mod.Manifest | None = None,
            config: config_mod.Config | None = None) -> bool:
    """Take back every edge and URL one ref claims and `document` does not declare, and
    each credential nobody claims any more. Without a document the ref goes entirely.

    Whether the record changed; the caller saves it, after the credentials are gone. The
    role and the databases stay in the provider, as they do when a service is removed.
    """
    urls: set[str] = set()
    kept: set[str] = set()
    if document is not None and config is not None:
        urls = wanted_urls(record.service, document)
        kept = _wanted_edges(record, document, config)
    changed = False
    for key in sorted(set(record.urls) - urls):
        claim = record.urls[key]
        if ref not in claim["refs"]:
            continue
        claim["refs"] = [held for held in claim["refs"] if held != ref]
        if not claim["refs"]:
            credentials.drop(record.service, key)
            del record.urls[key]
        changed = True
    unclaimed = {}
    for key in sorted(set(record.edges) - kept):
        entry = record.edges[key]
        holders = record.holders(entry.get("refs"))
        if ref not in holders:
            continue
        entry["refs"] = [held for held in holders if held != ref]
        if not entry["refs"]:
            unclaimed[key] = entry
        changed = True
    _drop_passwords(record, ref, unclaimed)
    for key in unclaimed:
        del record.edges[key]
    return changed


def _drop_passwords(record: registry.Registry, ref: str, unclaimed: dict[str, dict]) -> None:
    """Drop what was planted for these edges alone. A key the schema declares is the
    service's own, and so is one minted for a schema while other refs live: the home
    holds the schema of the ref that deployed last."""
    dropped = _edge_credentials(unclaimed.values()) - _edge_credentials(
        entry for key, entry in record.edges.items() if key not in unclaimed)
    if set(record.instances) - {ref}:
        dropped -= set(record.generated)
    if not dropped:
        return
    try:
        dropped -= {key.name for key in gate.schema_for(record).keys}
    except errors.GuardenError as exc:
        sys.stderr.write(errors.warn(
            f"{record.service} keeps {', '.join(sorted(dropped))}: its schema does not say "
            f"whether it declares them: {exc}") + "\n")
        return
    for key in sorted(dropped):
        credentials.drop(record.service, key)
        record.generated.pop(key, None)


def follow_publications(record: registry.Registry) -> tuple[bool, list[str]]:
    """Point each recorded edge at what its provider publishes now: whether one moved, and
    a warning per provider that cannot be read, whose edge keeps the port it has.

    The registry says which edges there are. The consumer's own manifest is not
    asked: the service can write it, and only an ingest may grant an edge.
    """
    changed = False
    warnings: list[str] = []
    for key, entry in record.edges.items():
        if entry.get("via") == VIA_TUNNEL:
            continue
        try:
            provider = registry.load(provider_of(key))
            container = _serving(provider, entry["port"]) if provider else None
        except errors.GuardenError as exc:
            warnings.append(errors.warn(
                f"{record.service} keeps the port it has for {provider_of(key)}: {exc}"))
            continue
        publication = provider.publication.get(container) if container else None
        if publication is not None and entry.get("publications") != [publication]:
            entry["publications"] = [publication]
            changed = True
    return changed, warnings


def recorded_ports(record: registry.Registry, hosts: dict[str, str]) -> dict[str, str]:
    """The `<AS>_PORT` line of each edge the service itself holds to the provider that
    `hosts`, its installed `<AS>_HOST` lines, names. A record can hold two providers under
    one prefix: a preview's, or that of an ingest that was cut off. Where two still
    match, neither is taken and the installed line stays."""
    ports: dict[str, set[str]] = {}
    for key, entry in record.edges.items():
        prefix = entry["as"].upper()
        if (entry.get("publications") and "" in record.holders(entry.get("refs"))
                and hosts.get(f"{prefix}_HOST") == provider_of(key)):
            ports.setdefault(f"{prefix}_PORT", set()).add(str(entry["publications"][0]))
    return {variable: min(held) for variable, held in ports.items() if len(held) == 1}


def compose_urls(record: registry.Registry) -> None:
    """Plant every connection URL from the recorded edge and the planted password.

    One hold of `creds` covers the password read, the plant and the podman store,
    so a rotation cannot land between them and a start cannot be handed the URL
    before last. An edge with no password composes nothing, and the gate names it.
    """
    if record.urls:
        with conf.lock("creds"):
            compose_held(record)


def compose_held(record: registry.Registry) -> None:
    """`compose_urls` for a caller that holds `creds`."""
    for key, source in url_keys(record).items():
        claim = record.urls[key]
        password = credentials.value(record.service, source)
        if not password:
            continue
        url = connection_url(
            role_name(record.service), password, provider_of(claim["edge"]),
            min(record.edges[claim["edge"]]["publications"]), claim["database"],
        )
        if credentials.value(record.service, key) != url:
            credentials.plant(record.service, key, url)
        credentials.store(record.service, key)


def moved(record: registry.Registry, document: manifest_mod.Manifest,
          config: config_mod.Config, installed: str, ref: str = "") -> bool:
    """Whether an edge's installed units or its planted URL are out of date,
    or this ref still claims an edge or a URL its manifest no longer asks for.

    `installed` is the unit directory's own environment file: it is per instance
    where the edge record is per service, so it answers for the ref being asked
    about. A provider that cannot be dialled now has not moved; the verbs that
    need it refuse on their own.
    """
    asked = wanted_urls(record.service, document)
    if any(ref in claim["refs"] for key, claim in record.urls.items() if key not in asked):
        return True
    declared = _wanted_edges(record, document, config)
    if any(ref in record.holders(entry.get("refs"))
           for key, entry in record.edges.items() if key not in declared):
        return True
    lines = set(installed.splitlines())
    for edge in document.needs:
        if edge.tunnelled:
            continue
        try:
            name, _, _, publication = _installable(
                record.service, edge, record.environment, config, record.project)
        except errors.GuardenError:
            continue
        if not {f"{edge.variable}_HOST={name}", f"{edge.variable}_PORT={publication}"} <= lines:
            return True
        password = credentials.value(record.service, credential_key(edge.auth, edge))
        for key, database in edge_urls(record.service, edge).items():
            stored = credentials.value(record.service, key)
            if stored is None or password and stored != connection_url(
                role_name(record.service), password, name, publication, database
            ):
                return True
    return False


def _serving(provider: registry.Registry, port: int) -> str | None:
    """The container of the provider that serves `port`, from the provider's own
    manifest. The tree is `0700` to the provider and the mutator is root, so this is
    readable here and nowhere else — and it is read from the provider, never from the
    consumer, because a consumer cannot know which container answers a port it does
    not own."""
    document = manifest_mod.installed(provider)
    if document is None:
        return None
    for entry in [*document.routes, *document.ports]:
        if entry.port == port:
            return entry.container
    return None


def _credential(entry: registry.Registry, edge, provider, container) -> list[str]:
    """One minted value per LOCAL edge; `auth: none` and a tunnel edge plant nothing.

    A `secret` edge is planted in both stores because the provider has to be able to
    verify it. The provider's copy is planted only when nothing is there, so a second
    consumer of one provider never takes the first one's value away; the collision that
    leaves is two consumers of one provider sharing one `<AS>_SECRET`, and no document
    says how one provider names two of the same edge. A `database` edge plants in the
    consumer's store alone (spec 5.3 step 10) and the role it creates is the
    consumer's own, so no two consumers of one provider can collide there.

    **A tunnel edge is a request and not a plant**. Its credential is a
    vendor's Access token: guarden cannot mint one that authenticates, so a value
    planted here would be a value the gate counts as satisfied and the producer
    answers `401` to. The key therefore stays a request nothing satisfies — the
    state §6.6 already has an answer for — and `weedr secret set` is the only way a
    value arrives. The producer's half of the edge is the route's Access policy,
    which is the operator's (`weedr share`).
    """
    if edge.auth == AUTH_NONE or edge.tunnelled:
        return []
    key = credential_key(edge.auth, edge)
    if credentials.planted(entry.service, key):
        stored = credentials.value(entry.service, key) or ""
    else:
        stored = credentials.generated_value()
        credentials.plant(entry.service, key, stored)
    if edge.auth == AUTH_SECRET and not credentials.planted(provider.service, key):
        credentials.plant(provider.service, key, stored)
    if edge.auth == AUTH_DATABASE:
        return provision(entry.service, provider, container, stored, edge.databases, edge.port)
    return []


def provision(consumer: str, provider: registry.Registry, container: str,
              password: str, databases: tuple[str, ...], port: int) -> list[str]:
    """One role named after the consumer, and one database per name the edge declares.

    **One role, several databases** (spec 5.3 step 10). The role is the
    consumer's identity inside the provider and the databases are its objects, so
    every database is owned by the one role and reached with the one credential
    the edge minted. That is deliberate and it is not free: a leak of the
    consumer's secret is a leak of all its databases, and there is no per-database
    isolation. Nor is there a rotation path — `credentials.plant` plants only what
    is absent, so the value minted on the first ingest is the value until the
    service is removed. A deployment that needs isolation between its databases
    must mint its own credentials outside guarden; the manifest has no second edge
    to give it, because a second `database` edge to one provider is refused by the
    provider's own kind list (spec 4). Written down because the rendered
    variables — one `<AS>_PASSWORD` over several `<AS>_<DB>_DATABASE` names —
    would otherwise read like a per-database secret.

    **The engine-aware code of the EDGE, and it is this function.** `ENGINE` is a
    constant named here and in `clone`, the other module that speaks postgres,
    and a provider older than `MIN_VERSION` is refused rather than degraded to. A
    container which is not running is a warning and not a refusal: a poke installs the
    provider and the consumer in that order and the container starts after the command
    returns, so refusing here would make every edge a two-command deploy. The credential
    is planted either way, so what the warning costs is the role and nothing else — and
    `provision_pending` is the other half of that bargain: the command that starts the
    consumer creates what this one could not.
    """
    role = role_name(consumer)
    names = database_names(consumer, databases)
    container_name = f"{provider.service}-{container}"
    podman = tool.runuser_as(provider.service, "podman")
    listing = [*podman, "ps", "--filter", f"name=^{container_name}$", "--format", "{{.Names}}"]
    running = _ask(container_name, listing)
    if container_name not in running.stdout.split():
        return [
            errors.warn(
                f"the container {container_name} of {provider.service} is not running, "
                f"so no role and no "
                f"database were created for {consumer}; the credential is planted and a deploy "
                f"that starts {provider.service} creates them"
            )
        ]
    late = _wait_ready(
        container_name,
        [*podman, "exec", container_name, "pg_isready", "-q", "-h", "127.0.0.1", "-p", str(port)],
    )
    psql = [*podman, "exec", "-i", container_name, "psql", "-U", PSQL_USER, "-d", PSQL_USER]
    _check_version(container_name, [*psql, "-Atc", "SHOW server_version_num"])
    _refuse_foreign(container_name, psql, role, names)
    done = _ask(
        container_name, [*psql, "-v", "ON_ERROR_STOP=1", "-f", "-"],
        stdin=_ddl(role, password, names),
    )
    if not done.ok:
        raise errors.GuardenError(
            f"{container_name}: {ENGINE} refused the role and the databases for {consumer}: "
            f"{errors.oneline(done.stderr.strip() or done.stdout.strip())}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if late:
        return [
            errors.warn(
                f"{container_name} did not answer on port {port} in {READY_WAIT:.0f} s, so "
                f"{consumer} cannot reach its database there; the role was created all the same"
            )
        ]
    return []


def _ask(name: str, argv: list[str], stdin: str | None = None) -> tool.Result:
    return tool.call(argv, stdin=stdin, cwd=SERVICE_CWD, bounded=f"{name}: podman or {ENGINE}")


def provision_pending(record: registry.Registry) -> list[str]:
    """Step 10 again, for a service that is already installed (spec 5.3).

    A consumer's ingest normally runs before its provider's container is up — a
    poke installs the provider and the consumer in that order and neither ingest
    starts anything — so `provision` warns, creates no role, and is never asked
    again: the deploy that would re-run step 10 answers `converged` and installs
    nothing. What is left on the box is a credential naming a role nobody made,
    which is the state ticket 284 measured — every `auth: database` edge on the
    host decorative, and every working consumer talking to its provider as the
    superuser instead.

    **`weedr service start` is the later command**, and it is the right one: it
    is the moment the container that needs the role is about to run, the provider
    it dials is up by then, and `provision` is idempotent — a role and a database
    that exist are left as they are and the password is set to the value the edge
    already holds. Nothing here can create a second credential: the value is read
    from the consumer's own store, which is where the ingest planted it.
    """
    warnings: list[str] = []
    for key in sorted(record.edges):
        entry = record.edges[key] or {}
        if entry.get("auth") != AUTH_DATABASE:
            continue
        port = entry.get("port")
        try:
            provider = registry.load(provider_of(key))
            container = _serving(provider, port) if provider and isinstance(port, int) else None
        except errors.GuardenError as exc:
            warnings.append(errors.warn(
                f"the role of {record.service} in {provider_of(key)} was not created: {exc}"))
            continue
        if provider is None:
            warnings.append(
                errors.warn(
                    f"{record.service} has a database edge to {provider_of(key)} and there is "
                    f"no registry entry for it, so the role was not created; a deploy of "
                    f"{provider_of(key)} completes it"
                )
            )
            continue
        if container is None:
            warnings.append(
                errors.warn(
                    f"{record.service} has a database edge to {provider.service} on port "
                    f"{port}, and the manifest of {provider.service} names no container on "
                    f"it, so the role was not created"
                )
            )
            continue
        prefix = str(entry.get("as") or "")
        if not prefix:
            continue
        password = credentials.value(record.service, key_of(AUTH_DATABASE, prefix)) or ""
        if not password:
            warnings.append(
                errors.warn(
                    f"{record.service} has a database edge recorded with no planted "
                    f"{key_of(AUTH_DATABASE, prefix)}, so the role in {provider.service} was "
                    f"not created; `weedr service ingest` plants it"
                )
            )
            continue
        databases = tuple(str(name) for name in (entry.get("databases") or ()))
        warnings += provision(record.service, provider, container, password, databases, port)
    compose_urls(record)
    return warnings


def _refuse_foreign(name: str, psql: list[str], role: str, databases: tuple[str, ...]) -> None:
    """Refuse a database of this edge's own name that another role already owns.

    `CREATE DATABASE` is conditional on the name being ABSENT, so a database that
    already exists and belongs to somebody else is the one case the DDL passes
    over in silence — and the consumer would then hold a credential for a
    database it cannot write to, which is the failure mode ticket 284 is about.
    The alternative, `ALTER DATABASE ... OWNER TO`, would take the other
    consumer's data, so the name is refused and both names are printed.
    """
    listed = ", ".join(f"'{database}'" for database in databases)
    query = (
        "SELECT datname || ' (owner ' || pg_get_userbyid(datdba) || ')' FROM pg_database "
        f"WHERE datname IN ({listed}) AND pg_get_userbyid(datdba) <> '{role}'"
    )
    held = _ask(name, [*psql, "-Atc", query])
    if not held.ok:
        raise errors.GuardenError(
            f"{name}: {ENGINE} did not answer which role owns the databases of {role!r}: "
            f"{errors.oneline(held.stderr.strip() or held.stdout.strip())}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    foreign = "; ".join(
        errors.oneline(line) for line in held.stdout.splitlines() if line.strip()
    )
    if foreign:
        raise errors.GuardenError(
            f"{name}: the edge of {role!r} would own a database another role already has: "
            f"{foreign}; a database name is global inside the provider, so the edge refuses "
            f"it rather than taking it over",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _wait_ready(name: str, argv: list[str], *,
                clock: Callable[[], float] = time.monotonic,
                sleep: Callable[[float], None] = time.sleep) -> bool:
    """Wait while `pg_isready` answers that the server is not up yet.

    On its first start the postgres image sets the cluster up with a server on the
    unix socket alone and stops it again, and what is asked of that one is cut off.
    So the port is what is waited for. Any other answer, and one that stays away for
    `READY_WAIT` seconds, is left to the next question, which has the reason. Whether
    it stayed away.
    """
    deadline = clock() + READY_WAIT
    while _ask(name, argv).returncode in NOT_READY:
        if clock() >= deadline:
            return True
        sleep(READY_POLL)
    return False


def _check_version(name: str, argv: list[str]) -> None:
    """The one feature check. Refusing an older server is better than issuing a
    statement whose behaviour is not the one this was written against."""
    reported = _ask(name, argv)
    if not reported.ok:
        raise errors.GuardenError(
            f"{name}: {ENGINE} did not answer its version: "
            f"{errors.oneline(reported.stderr.strip() or reported.stdout.strip())}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    try:
        version = int(reported.stdout.strip())
    except ValueError:
        raise errors.GuardenError(
            f"{name}: {ENGINE} answered {reported.stdout.strip()!r} for its version",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    if version < MIN_VERSION:
        raise errors.GuardenError(
            f"{name} runs {ENGINE} {version // 10000} and guarden creates a role and a "
            f"database on {MIN_VERSION // 10000} and later only",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _ddl(role: str, password: str, databases: tuple[str, ...]) -> str:
    """Idempotent: each object is created only when absent, and the password is then
    set so a re-run converges.

    One role, and one `CREATE DATABASE ... OWNER` per name, so an edge's databases
    belong to the edge's role and to nothing else. The `\\gexec` form is what
    makes a create conditional — `CREATE DATABASE` has no `IF NOT EXISTS` — and
    each statement runs on its own, which is required: `CREATE DATABASE` cannot
    run inside a transaction block.

    The password goes on the pipe rather than in argv, where every process list on the
    box would show it. An operator may have set it, so it is any text on one line. It is
    an `E''` literal because that one reads a backslash the same way whatever
    `standard_conforming_strings` says; psql expands no `:variable` inside quotes.
    """
    if not password or unquotable(password):
        raise errors.GuardenError(
            f"the password for the role {role!r} is empty or has a line break or a NUL in it",
            errors.HOST_NOT_AS_ASSUMED,
        )
    literal = password.replace("\\", "\\\\").replace("'", "''")
    lines = [
        f"SELECT 'CREATE ROLE \"{role}\" LOGIN' WHERE NOT EXISTS"
        f" (SELECT 1 FROM pg_roles WHERE rolname = '{role}')\\gexec",
        f"ALTER ROLE \"{role}\" LOGIN PASSWORD E'{literal}';",
    ]
    for database in databases:
        lines.append(
            f"SELECT 'CREATE DATABASE \"{database}\" OWNER \"{role}\"' WHERE NOT EXISTS"
            f" (SELECT 1 FROM pg_database WHERE datname = '{database}')\\gexec"
        )
    return "\n".join(lines) + "\n"