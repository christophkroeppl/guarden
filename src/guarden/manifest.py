"""The project manifest: `.guarden/service.yml`, read with `safe_load` and nothing else.

A repository is YAML because a developer editing their own infrastructure is
better served by the format they know and by one that allows comments in the
obvious place (spec 3). `safe_load` only, always: this is a document a stranger
wrote, and a loader that can construct an object is a loader that runs code.

**Every block has a closed key set, and an unknown key is refused by name**
(spec 4). The rule is stated twice in the spec because the first version covered
only the top level, so a typo in a nested key was silently dropped and a
manifest asking for `authentification: true` got a route with no auth on it and
no diagnostic saying so. A silent drop is the failure this parser exists to make
impossible, so the top-level check is here even for the keys this ticket does not
consume.

What this ticket consumes is the whole of it: `project`, `units`, `state`, `bulk`,
`provides`, `needs`, `ports`, `routes`, `widgets`, `firewall`, `schema` and `env`. The volumes are
what the mutator creates and what the registry records, the project is one of two
registry fields that may differ, and the remaining blocks are the renderer's
input — the edges it validates against the registry, the containers it looks up
in the unit source, and the keys whose credential *requests* it emits. A
`firewall:` block installs nothing and its three fields are recorded verbatim. The
deep shape of each block is validated here rather than in the renderer, because a
manifest is input and a manifest's failures are the ones nobody hears about.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from guarden import credentials, errors, images, names, paths, rules

MANIFEST_REL = Path(".guarden") / "service.yml"

TOP_LEVEL_KEYS = {
    "project",
    "units",
    "grouping",
    "pod",
    "state",
    "bulk",
    "needs",
    "provides",
    "ports",
    "routes",
    "build",
    "siblings",
    "widgets",
    "firewall",
    "schema",
    "scrub",
    "config_files",
    "entrypoint",
    "command",
    "ssh",
    "env",
}

CONTAINER_USER = re.compile(r"[a-z0-9_][a-z0-9_-]{0,31}")

BLOCK_KEYS = {
    "needs": {"service", "app", "as", "port", "auth", "databases", "url", "via", "hostname"},
    "ports": {"container", "port"},
    "routes": {"container", "port", "host", "auth", "protocol", "cloudflare", "access"},
    "build": {"container", "dockerfile", "context", "image", "args"},
    "siblings": {"container", "port"},
    "widgets": {"container", "file"},
    "firewall": {"name", "chain", "rule"},
    "config_files": {"source", "target"},
    "ssh": {"container", "user", "key", "scope", "container_user"},
}


POD_KEYS = {"name"}

GROUPING_ONE_SERVICE_PER_APP = "one-service-per-app"
GROUPING_ONE_SERVICE = "one-service"
GROUPING_VALUES = (GROUPING_ONE_SERVICE_PER_APP, GROUPING_ONE_SERVICE)
GROUPING_DEFAULT = GROUPING_ONE_SERVICE_PER_APP

SCRUB_TABLE_KEYS = {"name"}
SCRUB_KEYS = {"table", "column", "prefix", "equals"}

REFUSED_KEYS = {
    "environment": "the host decides the environment; it is recorded in /etc/guarden/guarden.toml",
    "track": "the host decides the track; it is a row in the [[environments]] table of "
    "/etc/guarden/guarden.toml",
    "fork_from": "lineage is a field on the track, and a repository cannot set it",
    "weight": "a resource weight is the track's, from /etc/guarden/guarden.toml",
    "cpu_weight": "a resource weight is the track's, from /etc/guarden/guarden.toml",
    "io_weight": "a resource weight is the track's, from /etc/guarden/guarden.toml",
    "memory": "a resource cap is the operator's, in a root-owned drop-in",
    "memory_max": "a resource cap is the operator's, in a root-owned drop-in",
    "memory_high": "a resource cap is the operator's, in a root-owned drop-in",
    "priority": "a build priority is the track's weight, which a manifest does not state",
    "build_priority": "a build priority is the track's weight, which a manifest does not state",
    "snapshot_priority": "a snapshot priority is an operator's, in overrides.toml or a pin",
    "retention": "retention is the track's default or the admin's override, not the manifest's",
    "keep_last": "retention is the track's default or the admin's override, not the manifest's",
    "free_limit": "retention is the track's default or the admin's override, not the manifest's",
    "data_source": "a data source is a path a container mounts, and the mounts are the admin's",
    "grants": "a grant is recorded in the root-owned overrides.toml, never in a repository",
    "open_ports": "a grant is recorded in the root-owned overrides.toml, never in a repository",
    "published_ports": "the published-port set is the renderer's, from the grants and the "
    "allocations",
    "mounts": "[mounts] allow in the root-owned overrides.toml is the only mount surface",
    "exposure": "exposure is an operator's act, recorded per service per "
                "environment with `weedr expose set` on the root-owned registry; "
                "the host decides it and a manifest cannot request it",
    "basicauth": "the default basic-auth middleware is on for every service, and turning it "
                 "off is the operator's per-service act: `weedr basicauth off <name>` records "
                 "it in the root-owned overrides.toml. A repository cannot remove the login in "
                 "front of its own route",
    "public": "public exposure is an operator's act recorded with `weedr expose "
              "set`, selectable only on a gated track; a manifest cannot place "
              "itself on the internet",
    "zram": "a zram device is host configuration, in the root-owned "
            "/etc/guarden/guarden.toml, and it is the operator's",
    "swap": "a swap device is host configuration, and it is the operator's",
    "swappiness": "vm.swappiness is a host kernel knob guarden converges from its own "
                  "configuration, never a manifest's",
}

VOLUME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
AS_RE = re.compile(r"^[a-z][a-z0-9_]*$")
DB_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\Z")
DOMAIN_PLACEHOLDER = "${domain}"
LOCAL_IMAGE_RE = re.compile(r"^localhost/[a-z0-9][a-z0-9._-]*:[^/@\s]+$")
CONFIG_TARGET_RE = re.compile(r"^/[^/]+(/[^/]+)*$")
PROVIDES_KINDS = ("db", "secret", "bitcoin", "nbxplorer", "btcpay", "nostr", "http")
AUTH_KINDS = ("database", "secret", "none")
ROUTE_PROTOCOLS = ("http", "tcp")

PORT_MIN = 1
PORT_MAX = 65535

VIA_PASTA = "pasta"
VIA_TUNNEL = "tunnel"
VIA_KINDS = (VIA_PASTA, VIA_TUNNEL)
TUNNEL_PORT = 443


@dataclass(frozen=True)
class Edge:
    """One `needs:` entry: an edge to another service, or to a sibling app.

    `service` is a logical provider name. The host resolves it to a concrete
    service name per track via `[providers]` in `guarden.toml` — a manifest
    that names `postgres` resolves to `postgres-staging` in staging and
    `postgres-production` in production. An unresolved name is used unchanged,
    so a manifest naming a full service name keeps working.

    **`app` is the other spelling, and the two are exclusive.** An `app:` entry
    names another app of the SAME repository, and guarden resolves it to
    `<project>-<app>-<environment>` — the consumer's own project and the track
    its deploy is on. Nothing on the host can move it: a sibling is a fact about
    the repository, so `[providers]` and `[edge_overrides]` are not consulted for
    it, and a staging deploy cannot dial a production sibling (spec 4, §6.3).

    `databases` names the databases this edge owns in the provider. The role is
    one per consumer, named after it; each entry here is a database owned by that
    role, named `<consumer>-<entry>`, and the credential is minted once per edge
    and reused for all of them. Empty means the one database named after the
    consumer.

    `url` names the environment variables that carry this edge's one database as
    a complete connection URL. The URL is a credential and never a rendered value.
    """

    prefix: str
    port: int
    auth: str
    service: str | None = None
    app: str | None = None
    databases: tuple[str, ...] = ()
    url: tuple[str, ...] = ()
    via: str = VIA_PASTA
    hostname: str = ""

    @property
    def variable(self) -> str:
        return self.prefix.upper()

    @property
    def declared(self) -> str:
        """What the manifest wrote, for a diagnostic to quote back at it."""
        return f"app {self.app!r}" if self.app is not None else repr(self.service)

    @property
    def logical(self) -> str:
        """The manifest's own spelling of the provider: what a render matches a
        row back to, because it is the half the manifest holds."""
        return str(self.service) if self.service is not None else str(self.app)

    @property
    def tunnelled(self) -> bool:
        """Whether this edge leaves the host, so nothing local is allocated for it."""
        return self.via == VIA_TUNNEL


@dataclass(frozen=True)
class Publication:
    """One `ports:` entry: a public port requested for a container of this service."""

    container: str
    port: int


@dataclass(frozen=True)
class Build:
    """One `build:` entry: a container's image, and where its recipe lives.

    `context` and `dockerfile` are relative to the service's tree; the build
    resolves them inside it and refuses an escape. `args` are the Containerfile's
    build arguments -- the market among them -- because a value baked at build
    time cannot be changed by the container environment. A context that is a link, or
    is reached through one, is refused.
    """

    container: str
    dockerfile: str
    context: str
    image: str
    args: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Route:
    """One `routes:` entry: a container of this service the edge dials.

    `host` is the BASE host the route is served on; the track's root-owned
    `host_prefix` is prepended once to allocate the final host. `protocol` is
    `http` (the default, and the only one the HTTP edge speaks) or `tcp`: an
    opaque TCP route carried on one of the edge's TCP slots. A TCP route cannot
    carry `auth` -- Traefik's TCP routers have no forward-auth or basic-auth
    middleware -- and the manifest refuses it rather than dropping it.
    """

    container: str
    port: int
    host: str
    auth: bool
    protocol: str = "http"


@dataclass(frozen=True)
class Sibling:
    """One `siblings:` entry: a container of THIS service another container may
    dial.

    `container` is a container key of this service's own unit source and `port`
    is the port it serves **inside** that container. Neither is the address the
    consumer dials: the renderer translates the pair into the sibling's
    **publication** — the loopback port guarden allocated for that container
    (spec 7.4) — and writes it into the environment file beside the edges'
    variables.
    """

    container: str
    port: int

    @property
    def variable(self) -> str:
        """The prefix of the generated variables: `api` gives `API_HOST` and
        `API_PORT`.

        The container's own name is the identity, the way it is for `routes:`
        and `ports:`, so there is no `as:` to write. A container name is not
        always a variable name, so the dashes become underscores and the rest
        is uppercased — the same shape `Edge.variable` gives an `as:` prefix.
        """
        return self.container.replace("-", "_").upper()


@dataclass(frozen=True)
class Widget:
    """One `widgets:` entry: a file the dashboard copies, unparsed."""

    container: str
    file: str


@dataclass(frozen=True)
class SshExposure:
    """One `ssh:` entry: a container exposed over SSH.

    `container` is a container of this service, `user` the SSH user, `key` the
    name of a credential, and `scope` is `tui` or `exec`. `container_user` is the
    account inside the container that the command runs as, for an image whose own
    configured user is the wrong one; without it the image's user runs it.
    """

    container: str
    user: str
    key: str
    scope: str
    container_user: str = ""


def _check_widget_file(value: str, path: Path, container: str) -> None:
    """A widget's file is a name INSIDE the tree, and not a path.

    **The renderer reads this file as the `guarden` account, which is in the
    `guarden` group and can therefore read the host's configuration.** So a
    `file:` that names a path outside the tree turns a repository — the
    untrusted actor — into a reader of `/etc/guarden/guarden.toml`, of every
    service's registry record, and of every overrides file, and the content
    lands where a service's container can read it.

    The escape is a Python fact, not a guess: **`Path("/a/b") / "/etc/x"` is
    `/etc/x`**, because an absolute right operand discards the left one. And a
    traversal does the same without being absolute:

        >>> Path("/tree") / "/etc/passwd"
        PosixPath('/etc/passwd')
        >>> (Path("/tree") / "../../etc/passwd").resolve()
        PosixPath('/etc/passwd')

    So both shapes are refused here, and the rule is the same one `hose`
    applies to a member path (`hose._member_path`): a RELATIVE path, with no
    leading `/` and no `..` component.

    The check is on the NAME, before anything is read, so a refused widget
    costs a manifest parse and not a read.
    """
    if value.startswith("/"):
        raise errors.GuardenError(
            f"the manifest {path}: the widgets entry for {container!r} names "
            f"{value!r}, which is an absolute path; a widget's file is a name "
            f"inside the tree, not a path on this host"
        )
    parts = PurePosixPath(value).parts
    if ".." in parts:
        raise errors.GuardenError(
            f"the manifest {path}: the widgets entry for {container!r} names "
            f"{value!r}, which climbs out of the tree; a widget's file is a "
            f"name inside the tree, not a path on this host"
        )


@dataclass(frozen=True)
class ConfigFile:
    """One `config_files:` entry: a repository template and where it lands.

    `source` is a path in the repository; `target` is an absolute path inside
    the container. The rendered bytes are written under the service home at the
    target's own path, so the home is a mirror of the container's filesystem at
    the paths the service needs configured and the unit source's bind mount is
    `<home>/<target>:<target>` — the same path on every track, because the
    target comes from the manifest and the home from the service's own name.
    """

    source: str
    target: str

    @property
    def home_relative(self) -> str:
        """Where the rendered file lands in the service home, `target` without its
        leading separator."""
        return self.target.lstrip("/")


@dataclass(frozen=True)
class RuleRequest:
    """One `firewall:` entry: the name a grant names, the chain, the rule text.

    `rule` is the line as the manifest wrote it, because that is the text a
    request is deduplicated by and the text `weedr firewall list` reports.
    """

    name: str
    chain: str
    rule: str


@dataclass(frozen=True)
class ScrubTable:
    """One `scrub: tables:` entry: a table whose every row goes."""

    name: str


@dataclass(frozen=True)
class ScrubKey:
    """One `scrub: keys:` entry: the rows of one table that go.

    **A prefix match and an equality match, and nothing else.** A rule that
    could name a row by an arbitrary predicate would be an arbitrary database
    write dressed as a policy, and the review a manifest block is for — a diff
    in a pull request — is worthless against arbitrary SQL. A prefix
    on a named column says exactly "the rows of this table whose column starts
    with this", which is the operator's own rule ("every `ir_config_parameter`
    row whose key begins with `mail.`").
    """

    table: str
    column: str
    prefix: str | None = None
    equals: str | None = None


@dataclass(frozen=True)
class Scrub:
    """The whole `scrub:` block: the operator's policy for a cloned database."""

    tables: tuple[ScrubTable, ...] = ()
    keys: tuple[ScrubKey, ...] = ()

    def empty(self) -> bool:
        return not self.tables and not self.keys


@dataclass
class Manifest:
    source: Path
    project: str | None
    units: str | None
    grouping: str = GROUPING_DEFAULT
    pod_name: str | None = None
    state: list[str] = field(default_factory=list)
    bulk: list[str] = field(default_factory=list)
    provides: list[str] = field(default_factory=list)
    needs: list[Edge] = field(default_factory=list)
    ports: list[Publication] = field(default_factory=list)
    routes: list[Route] = field(default_factory=list)
    build: list[Build] = field(default_factory=list)
    siblings: list[Sibling] = field(default_factory=list)
    widgets: list[Widget] = field(default_factory=list)
    ssh: list[SshExposure] = field(default_factory=list)
    firewall: list[RuleRequest] = field(default_factory=list)
    schema: str | None = None
    env: list[str] = field(default_factory=list)
    scrub: Scrub = field(default_factory=Scrub)
    config_files: list[ConfigFile] = field(default_factory=list)
    entrypoint: list[str] = field(default_factory=list)
    command: list[str] = field(default_factory=list)

    def volume_kind(self, name: str) -> str:
        return "state" if name in self.state else "bulk"

    def volumes(self) -> list[tuple[str, str]]:
        """Every declared volume with its kind: `state` first, then `bulk`, each
        by name. A fixed order, so two renders agree byte for byte."""
        return [
            *((name, "state") for name in sorted(self.state)),
            *((name, "bulk") for name in sorted(self.bulk)),
        ]


def _yaml():
    """`pyyaml`, imported here and not at module scope.

    `--help` has to answer on a host where a runtime dependency is not installed
    yet, and a program that cannot print its own usage because a library is
    missing is a bad thing to hand someone over ssh. The import failure is
    therefore a diagnostic naming the distribution's package, which is what
    `soil packages` installs.
    """
    try:
        import yaml
    except ImportError:
        raise errors.GuardenError(
            "python3-yaml is not importable; it is the distribution's package, "
            "installed by `soil packages`",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    return yaml


YAML_NODE_LIMIT = 100_000


def _check_yaml_nodes(node, yaml, where: str) -> None:
    memo: dict[int, int] = {}
    active: set[int] = set()

    def size(current) -> int:
        if isinstance(current, yaml.SequenceNode):
            children = list(current.value)
        elif isinstance(current, yaml.MappingNode):
            children = [part for pair in current.value for part in pair]
        else:
            return 1
        marker = id(current)
        if marker in active:
            raise errors.GuardenError(
                f"{where}: YAML aliases nest recursively", errors.REJECTED_INPUT
            )
        if marker in memo:
            return memo[marker]
        active.add(marker)
        total = 1
        for child in children:
            total += size(child)
            if total > YAML_NODE_LIMIT:
                raise errors.GuardenError(
                    f"{where}: YAML expands past {YAML_NODE_LIMIT} nodes",
                    errors.REJECTED_INPUT,
                )
        active.discard(marker)
        memo[marker] = total
        return total

    try:
        size(node)
    except RecursionError:
        raise errors.GuardenError(
            f"{where}: YAML is nested too deeply", errors.REJECTED_INPUT
        ) from None


def _checked_node(loader, yaml, where: str):
    try:
        node = loader.get_single_node()
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise errors.GuardenError(
            f"{where} is not valid YAML: {errors.oneline(str(exc))}"
        ) from exc
    if node is not None:
        _check_yaml_nodes(node, yaml, where)
    return node


def load_yaml(content, where: str):
    """`safe_load` for a repository document, bounded against alias expansion.

    Aliases are shared nodes, so a few hundred bytes can expand to gigabytes
    once constructed (merge keys included); the expanded node count is taken
    over the node graph before construction, with a memo keyed by identity,
    which keeps the check linear in the unique nodes.
    """
    yaml = _yaml()
    if isinstance(content, bytes):
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise errors.GuardenError(
                f"{where} is not UTF-8: {errors.oneline(str(exc))}"
            ) from exc
    else:
        text = content
    loader = yaml.SafeLoader(text)
    try:
        node = _checked_node(loader, yaml, where)
        try:
            return loader.construct_document(node) if node is not None else None
        except (yaml.YAMLError, ValueError, RecursionError, TypeError) as exc:
            raise errors.GuardenError(
                f"{where} is not valid YAML: {errors.oneline(str(exc))}"
            ) from exc
    finally:
        loader.dispose()


def read(path: Path, domain: str = "") -> Manifest:
    """Read one manifest. A repository that ships a broken one is rejected input.

    **This reads the DOCUMENT, and it does not judge the DECLARATION.** The
    document's own shape is validated here — the closed key sets, the volume
    names, the `provides:` kinds — and those are properties of the file, so
    they hold wherever the file is read from.

    The one rule that is about the *declaration* rather than the document — a
    `db` provider declares a volume or it is refused — is in `accept()`, and
    the two are different things: §4 governs "`.guarden/service.yml` at the
    repository root", and §1.2 puts "the installed services" on the **host**
    side of the dividing line. A rule that fired on every read would refuse to
    read back the operator's own running service — `start`, `gate`, `build`,
    `secret list` and the firewall render all read the manifest in a service's
    home — so it would break the box it was written to protect. The operator's
    staging postgres, the very service ticket 326 is about, is such an
    installed service.
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise errors.GuardenError(f"the manifest {path} does not exist") from None
    except OSError as exc:
        raise errors.GuardenError(f"the manifest {path} could not be read: {exc.strerror}") from exc
    return loads(raw, path, domain)


def loads(raw: bytes, path: Path, domain: str = "") -> Manifest:
    """The document `path` held, for a caller that opens the file itself."""
    document = load_yaml(raw, f"the manifest {path}")

    try:
        return _document(document, path, domain)
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError) as exc:
        raise errors.GuardenError(
            f"the manifest {path} is not a valid manifest document: {errors.oneline(str(exc))}"
        ) from exc


def _document(document, path, domain):
    if document is None:
        document = {}
    if not isinstance(document, dict):
        raise errors.GuardenError(f"the manifest {path} is not a mapping")

    for key in document:
        if key in REFUSED_KEYS:
            raise errors.GuardenError(f"the manifest {path} has a {key!r} key: {REFUSED_KEYS[key]}")
    unknown = sorted(set(document) - TOP_LEVEL_KEYS)
    if unknown:
        raise errors.GuardenError(
            f"the manifest {path} has an unknown key {unknown[0]!r}; "
            f"the keys are: {', '.join(sorted(TOP_LEVEL_KEYS))}"
        )
    _check_blocks(document, path)

    state = _volumes(document.get("state", []), "state", path)
    bulk = _volumes(document.get("bulk", []), "bulk", path)
    both = sorted(set(state) & set(bulk))
    if both:
        raise errors.GuardenError(
            f"the manifest {path} lists {both[0]!r} as both a state and a bulk volume"
        )

    provides = _provides(document.get("provides", []), path)

    entrypoint = _string_list(document.get("entrypoint", []), path)
    command = _string_list(document.get("command", []), path)

    return Manifest(
        source=path,
        project=_project(document.get("project"), path),
        units=_units(document.get("units"), path),
        grouping=_grouping(document.get("grouping"), path),
        pod_name=_pod(document.get("pod"), path),
        state=state,
        bulk=bulk,
        provides=provides,
        needs=_needs(document.get("needs", []), path),
        ports=_publications(document.get("ports", []), path),
        routes=_routes(document.get("routes", []), path, domain=domain),
        build=_builds(document.get("build", []), path),
        siblings=_siblings(document.get("siblings", []), path),
        widgets=_widgets(document.get("widgets", []), path),
        ssh=_ssh(document.get("ssh", []), path),
        firewall=_firewall(document.get("firewall", []), path),
        schema=_schema(document.get("schema"), path),
        env=_env_list(document.get("env", []), path),
        scrub=_scrub(document.get("scrub"), path),
        config_files=_config_files(document.get("config_files", []), path),
        entrypoint=entrypoint,
        command=command,
    )


def _is_declaration(path: Path) -> bool:
    """Whether this manifest is a repository's DECLARATION or a document guarden holds.

    **The two are different documents, and the difference is the whole scope of
    the `db`-provider rule.** A declaration is a manifest guarden is being asked
    to take as the shape of a service. A held document is the copy guarden keeps
    in an installed service's home — and the staged copy of one, which is the
    same document under another name.

    The rule is on the declaration, and the reason is the spec's own shape:
    §4 governs "`.guarden/service.yml` at the repository root", and §1.2 puts
    "the installed services" on the **host** side of the dividing line between
    input and host. A rule that fired on a held document would refuse to read
    back the operator's own running service — `start`, `gate`, `build`,
    `secret list` and the firewall render all read that copy — so it would
    break the box it was written to protect. The operator's staging postgres,
    the very service ticket 326 is about, is such an installed service.

    **The test is the tree the document is in**, and not the caller's intent,
    because the caller is not always able to say: the same read happens for a
    repository tree and for an installed service's home, and the two are told
    apart by where they live. `/var/lib/guarden/services/<name>/` is the
    installed services' tree, and everything under it is a document guarden
    holds. `/var/lib/guarden/staging/` is a poke's tree.

    **The staged copy of a held document is under `render-source/<service>/`,
    and the guided creator's staged DECLARATION is under `render-source/guided/`.**
    They are told apart by the directory under `render-source`, because they are
    different documents: one is the copy of a manifest guarden already holds,
    and the other is a tree the operator wrote and guarden is about to accept.
    A rule that reached the guided tree would never fire on it — the guided
    creator asks for the volumes separately from `provides:`, so a `db` service
    created that way is exactly the declaration the rule is for.

    A manifest anywhere else — a repository tree, an operator's own tree, a
    template — is a declaration.
    """
    try:
        resolved = path.resolve()
    except OSError:  # pragma: no cover - a resolve that cannot answer
        return True
    if _under(resolved, paths.SERVICES):
        return False
    if _under(resolved, paths.LIB / "render-source"):
        relative = resolved.relative_to(paths.LIB / "render-source")
        return bool(relative.parts) and relative.parts[0] == "guided"
    return True


def accept(path: Path, held: bool = False, domain: str = "") -> Manifest:
    """Read a manifest as a repository's DECLARATION, and refuse one that breaks the rule.

    **This is the acceptance, and it is the only place the `db`-provider rule
    fires for a document guarden already holds.** A caller that is taking a
    manifest as the shape of a service calls this; a caller that is reading
    back a document guarden already holds calls `read()`.

    The difference is not cosmetic, and the reason is the spec's own shape:
    §4 governs "`.guarden/service.yml` at the repository root", and §1.2 puts
    "the installed services" on the **host** side of the dividing line. A rule
    that fired on every read would refuse to read back the operator's own
    running service — `start`, `gate`, `build`, `secret list` and the firewall
    render all read the manifest in a service's home — so it would break the
    box it was written to protect. The operator's staging postgres, the very
    service ticket 326 is about, is such an installed service.

    **`held` says the document is a held one being taken as a declaration.**
    `weedr service add --from <service>` copies the source's manifest into a
    new service, and that copy IS the new service's declaration: a `db`
    provider that declares no volume is a new service with ephemeral data,
    which is the whole of what this rule is for. The path cannot say so — the
    source's home is under the installed services' tree, and so is the copy the
    new service gets — so the caller says it, because the caller knows which of
    the two it is doing.

    **The staged copy of a held document is not a declaration**, and the path
    says so: it is under `render-source/<service>/` and not
    `render-source/guided/`. A re-render of an installed service reads that
    copy, and it must keep working — or every re-render of every installed
    service would fail.
    """
    document = read(path, domain=domain)
    if held or _is_declaration(path):
        _check_provider_volume(document.provides, document.state, document.bulk, path)
    return document


def _under(path: Path, root: Path) -> bool:
    """Whether `path` is `root` or is under it."""
    try:
        return path == root or root in path.parents
    except OSError:  # pragma: no cover - a resolve that cannot answer
        return False


def _check_provider_volume(
    provides: list[str], state: list[str], bulk: list[str], path: Path
) -> None:
    """A `db` provider that declares no volume is refused (spec 4).

    The rule, its reasons and its limits are in the spec, and this is the
    check that carries it: **a manifest that provides the `db` kind declares
    a volume or it is refused.** The `db` kind is the one guarden writes into
    itself — the role and the database a consumer's edge asks for are created
    in the provider's own engine — and a container with no declared volume
    keeps its data in podman's anonymous volume, which podman's garbage
    collector removes when the container is recreated.

    The check is on the **declaration** and not on the path, because the path
    is often the image's own `VOLUME` and guarden cannot read an image: the
    renderer is unprivileged and pure, and the image is not pulled until a
    start. A repository that names no path at all is refused by this same
    line as one that names a path it did not declare.

    `state:` and `bulk:` both satisfy it: a `bulk` volume is a subvolume the
    collector never touches, and `state:` adds the rollback on top.

    **It runs on an ACCEPTANCE and not on every read.** `read()` calls it only
    when the caller says the document is being accepted, and the reason is the
    difference between a repository's declaration and the host: the copy of a
    manifest in an installed service's home is a document guarden has already
    accepted, and refusing to read it back would make the operator's own
    running service unstartable and unmanageable — which is a rule that breaks
    the box it was written to protect. The scope is in the spec (spec 4).
    """
    if "db" not in provides:
        return
    if state or bulk:
        return
    raise errors.GuardenError(
        f"the manifest {path} provides the kind 'db' and declares no volume: a container with no "
        f"volume keeps its data in an anonymous volume in the service's image store, which podman "
        f"removes when the container is recreated, so the data is gone after a re-ingest and "
        f"nothing says so. Declare a `state:` volume (snapshotted, and what `weedr service "
        f"rollback` restores from) or a `bulk:` volume (not snapshotted) and mount that name in "
        f"the unit source. The new volume starts EMPTY: move the data across yourself"
    )


def _check_blocks(document: dict, path: Path) -> None:
    """The closed key set of each list-of-entries block, refused by name.

    A `service:` key inside a `routes:`, `ports:` or `widgets:` block is checked
    **first** and gets its own message, because it is the one mistake the block
    structure exists to make impossible and an "unknown key" diagnostic would
    not say which of the two things a developer has to tell apart went wrong.

    A REFUSED_KEYS name (`environment`, `exposure`, …) is checked second and
    gets its own message for the same reason the top-level check gives it one:
    the generic "unknown key" line names the key but not who owns the decision,
    and a developer who reaches for `exposure:` inside a route entry is asking
    the question the refusal exists to answer.
    """
    for block in ("ports", "routes", "siblings", "widgets"):
        entries = document.get(block)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and "service" in entry:
                raise errors.GuardenError(
                    f"the manifest {path}: a {block} entry has a `service:` key; a {block} "
                    f"entry names a container inside this service, and `service:` is how you "
                    f"tell the two apart"
                )
    for block, allowed in BLOCK_KEYS.items():
        entries = document.get(block)
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise errors.GuardenError(f"the manifest {path}: {block} is not a list")
        for entry in entries:
            if not isinstance(entry, dict):
                raise errors.GuardenError(
                    f"the manifest {path}: a {block} entry is not a mapping; a bare "
                    f"string is not a valid entry"
                )
            refused = sorted(key for key in entry if key in REFUSED_KEYS)
            if refused:
                raise errors.GuardenError(
                    f"the manifest {path}: a {block} entry has a {refused[0]!r} key: "
                    f"{REFUSED_KEYS[refused[0]]}"
                )
            extra = sorted(set(entry) - allowed)
            if extra:
                raise errors.GuardenError(
                    f"the manifest {path}: a {block} entry has an unknown key "
                    f"{extra[0]!r}; the keys are: {', '.join(sorted(allowed))}"
                )


def _volumes(value: Any, key: str, path: Path) -> list[str]:
    if not isinstance(value, list):
        raise errors.GuardenError(f"the manifest {path}: {key} is not a list")
    out = []
    for item in value:
        if not isinstance(item, str) or not VOLUME_RE.match(item):
            raise errors.GuardenError(
                f"the manifest {path}: {key} entry {item!r} must be a name matching "
                f"{VOLUME_RE.pattern}"
            )
        out.append(item)
    return out


def _env_list(value: Any, path: Path) -> list[str]:
    """`env:` entries: the schema keys this application needs as variables.

    A name, never a value: the manifest cannot state a credential, only which
    of the schema's keys are presented as environment variables instead of
    files. Whether a name is in the schema is the renderer's question, asked
    where the two documents meet; the shape is this parser's.
    """
    if not isinstance(value, list):
        raise errors.GuardenError(f"the manifest {path}: env is not a list")
    out = []
    seen: set[str] = set()
    for number, item in enumerate(value, 1):
        if not isinstance(item, str) or not ENV_KEY_RE.match(item):
            raise errors.GuardenError(
                f"the manifest {path}: an env entry {number} must be a key name "
                f"matching {ENV_KEY_RE.pattern}"
            )
        if item in seen:
            raise errors.GuardenError(
                f"the manifest {path}: env lists {item!r} twice"
            )
        seen.add(item)
        out.append(item)
    return out


def _string_list(value: Any, path: Path) -> list[str]:
    """A list of plain strings, used for entrypoint/command overrides."""
    if not isinstance(value, list):
        raise errors.GuardenError(f"the manifest {path}: value is not a list")
    out = []
    for item in value:
        if not isinstance(item, str):
            raise errors.GuardenError(
                f"the manifest {path}: entry {item!r} must be a string"
            )
        out.append(item)
    return out


def _provides(value: Any, path: Path) -> list[str]:
    if not isinstance(value, list):
        raise errors.GuardenError(f"the manifest {path}: provides is not a list")
    out = []
    for item in value:
        if not isinstance(item, str):
            raise errors.GuardenError(
                f"the manifest {path}: a provides entry is a single string naming a kind, "
                f"and {item!r} is not a string"
            )
        if item not in PROVIDES_KINDS:
            raise errors.GuardenError(
                f"the manifest {path}: provides names the kind {item!r}, and the kinds are "
                f"{', '.join(PROVIDES_KINDS)}"
            )
        out.append(item)
    return out


def _project(value: Any, path: Path) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not names.NAME_RE.match(value):
        raise errors.GuardenError(
            f"the manifest {path}: project {value!r} must match {names.NAME_RE.pattern}"
        )
    return value


def _units(value: Any, path: Path) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise errors.GuardenError(f"the manifest {path}: units is not a path")
    return value


def _grouping(value: Any, path: Path) -> str:
    """How this app's containers become services.

    `one-service-per-app` is the default: each app deploys as its own service,
    user, home and pod. `one-service` puts every app of the repository into one
    service and one pod, and it is accepted here — the cross-app check (same
    grouping for every app, one pod name for a one-service repo) lives in
    `apps.order`, which is the one place that holds every manifest at once.
    """
    if value is None:
        return GROUPING_DEFAULT
    if value == GROUPING_ONE_SERVICE:
        raise errors.GuardenError(
            f"the manifest {path}: grouping {value!r} is not implemented; the "
            f"only value built is {GROUPING_ONE_SERVICE_PER_APP!r} "
            f"(one-service-per-app), and accepting {value!r} and then rendering "
            f"the default would be a key that silently does nothing"
        )
    if not isinstance(value, str) or value not in GROUPING_VALUES:
        raise errors.GuardenError(
            f"the manifest {path}: grouping {value!r} is not one of "
            f"{', '.join(GROUPING_VALUES)}"
        )
    return value


def _pod(value: Any, path: Path) -> str | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise errors.GuardenError(
            f"the manifest {path}: pod is not a mapping; it takes `name:` and nothing else"
        )
    extra = sorted(set(value) - POD_KEYS)
    if extra:
        raise errors.GuardenError(
            f"the manifest {path}: the pod block has an unknown key {extra[0]!r}; "
            f"the keys are: {', '.join(sorted(POD_KEYS))}"
        )
    name = value.get("name")
    if name is None:
        return None
    if not isinstance(name, str) or not names.NAME_RE.match(name):
        raise errors.GuardenError(
            f"the manifest {path}: pod name {name!r} must match {names.NAME_RE.pattern}"
        )
    return name


def _schema(value: Any, path: Path) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise errors.GuardenError(f"the manifest {path}: schema is not a path")
    parts = value.split("/")
    if value.startswith("/") or any(part in ("", ".", "..") for part in parts):
        raise errors.GuardenError(
            f"the manifest {path}: schema names {value!r}, and it is a path inside the app "
            f"directory — not absolute, and without an empty, `.` or `..` component"
        )
    return value


def _needs(value: Any, path: Path) -> list[Edge]:
    """`needs:` entries: a provider service, a prefix, a port and an auth kind.

    **The parser checks the shape and nothing about the host.** Whether the
    provider exists, names a container on the port and holds an allocation for it
    is the mutator's answer before it creates anything (`edges.check`) and the
    renderer's when a document is rendered directly — both against the provider's
    registry, and both exit `1` because the answer came from the host.

    **A `via: tunnel` entry names its own hostname and states no port.** The
    provider is another host's service, dialled through that host's cloudflared
    ingress: its route hostname is a fact about that host, so the manifest states
    it, and `443` is the only port such a route answers on. Everything else the
    entry would need from a provider is a local lookup, and a tunnel edge has
    none — no publication, no role, no name map.
    """
    entries = _entries(value, "needs", path)
    out: list[Edge] = []
    seen: dict[str, int] = {}
    for entry in entries:
        service = entry.get("service")
        app = entry.get("app")
        if (service is None) == (app is None):
            raise errors.GuardenError(
                f"the manifest {path}: a needs entry names a provider with `service:` (a "
                f"service on this host) or with `app:` (another app of this repository), and "
                f"this one names {'both' if service is not None else 'neither'}"
            )
        if app is not None:
            if not isinstance(app, str) or not names.NAME_RE.match(app):
                raise errors.GuardenError(
                    f"the manifest {path}: a needs entry names {app!r} as its app, and an app "
                    f"is named after its directory, so it must match {names.NAME_RE.pattern}"
                )
            subject = f"the app {app!r}"
        else:
            if not isinstance(service, str) or not names.NAME_RE.match(service):
                raise errors.GuardenError(
                    f"the manifest {path}: a needs entry names {service!r} as its service, and "
                    f"a service is a name matching {names.NAME_RE.pattern}"
                )
            subject = repr(service)
        prefix = entry.get("as")
        if not isinstance(prefix, str) or not AS_RE.match(prefix):
            raise errors.GuardenError(
                f"the manifest {path}: the needs entry for {subject} has `as: "
                f"{prefix!r}`, and it is the prefix of the generated variables, so it must "
                f"match {AS_RE.pattern}"
            )
        if prefix in seen:
            raise errors.GuardenError(
                f"the manifest {path}: two needs entries use `as: {prefix!r}`, and it is the "
                f"prefix of the generated variables, so it has to be unique"
            )
        seen[prefix] = 1
        auth = entry.get("auth")
        if auth not in AUTH_KINDS:
            raise errors.GuardenError(
                f"the manifest {path}: the needs entry for {subject} has `auth: {auth!r}`, "
                f"and there is no default: it is one of {', '.join(AUTH_KINDS)}"
            )
        if app is not None and auth == "database":
            raise errors.GuardenError(
                f"the manifest {path}: the needs entry for {subject} has `auth: database`, "
                f"and a sibling app is not a database; an app edge carries `auth: none`, or "
                f"`auth: secret` when the two share a token"
            )
        if app is not None and ("via" in entry or "hostname" in entry):
            raise errors.GuardenError(
                f"the manifest {path}: the needs entry for {subject} states `via:` or "
                f"`hostname:`, and an app edge is a sibling on this host — it is dialled at "
                f"<project>-<app>-<environment>, and a tunnel is a hostname, not an app"
            )
        databases = _databases(entry.get("databases"), subject, path)
        if app is not None and databases:
            raise errors.GuardenError(
                f"the manifest {path}: the needs entry for {subject} names `databases:`, and "
                f"a sibling app is reached over HTTP and provisions nothing"
            )
        via = entry.get("via", VIA_PASTA)
        if via not in VIA_KINDS:
            raise errors.GuardenError(
                f"the manifest {path}: the needs entry for {subject} has `via: {via!r}`, "
                f"and a transport is one of {', '.join(VIA_KINDS)}; a reachability kind "
                f"belongs in `as:`"
            )
        port = _needs_port(entry, subject, via, path)
        hostname = _needs_hostname(entry, subject, via, auth, path)
        if databases and auth != "database":
            raise errors.GuardenError(
                f"the manifest {path}: the needs entry for {subject} has `auth: {auth}` "
                f"and a `databases:` list, and a database is created by a `database` edge "
                f"alone: an edge of another kind would carry the list and create nothing"
            )
        url = _url(entry, subject, auth, databases, path)
        out.append(
            Edge(
                service=None if app is not None else service,
                app=app,
                prefix=prefix,
                port=port,
                auth=str(auth),
                databases=databases,
                url=url,
                via=str(via),
                hostname=hostname,
            )
        )
    return out


def _needs_port(entry: dict, subject: str, via: str, path: Path) -> int:
    """The port the edge dials: the container's, or `443` on a tunnel edge.

    A tunnel edge's number is not the repository's to choose — the ingress
    answers https on one port — so the key is a redundant spelling of the one
    value, and a different number is refused rather than quietly overridden.

    `subject` is how a diagnostic spells the provider — `repr(service)` for a
    `service:` entry, `app 'api'` for an `app:` one — because both spellings
    reach these keys and a message that read `None` would name nothing.
    """
    if via != VIA_TUNNEL:
        return _port(entry.get("port"), f"the needs entry for {subject}", path)
    if "port" not in entry:
        return TUNNEL_PORT
    named = _port(entry.get("port"), f"the needs entry for {subject}", path)
    if named != TUNNEL_PORT:
        raise errors.GuardenError(
            f"the manifest {path}: the needs entry for {subject} has `via: tunnel` and "
            f"`port: {named}`, and a tunnel route answers https on {TUNNEL_PORT}: the port "
            f"of a tunnel edge is not the repository's to choose"
        )
    return TUNNEL_PORT


def _needs_hostname(entry: dict, subject: str, via: str, auth, path: Path) -> str:
    """`hostname:` — required on a tunnel edge and refused on every other one.

    A pasta edge's name is the provider's service name, and the renderer writes
    it: a repository writing its own host entry would have it dropped, which is
    the same refusal `siblings:` carries. A tunnel edge is the one case where the
    name is not guarden's to derive, so there it is the manifest's and it is
    checked as a name.

    A tunnel edge creates no role in a provider on another host, so
    `auth: database` is refused here rather than at install: it is the manifest's
    own vocabulary and the answer is the same on every host.
    """
    named = entry.get("hostname")
    if via != VIA_TUNNEL:
        if named is not None:
            raise errors.GuardenError(
                f"the manifest {path}: the needs entry for {subject} states "
                f"`hostname: {named!r}`, and the name a pasta edge dials is the provider's "
                f"service name, which the renderer writes; a hostname here is `via: "
                f"{VIA_TUNNEL}`'s key"
            )
        return ""
    if not isinstance(named, str) or not HOST_RE.match(named):
        raise errors.GuardenError(
            f"the manifest {path}: the needs entry for {subject} has `via: {VIA_TUNNEL}` "
            f"and `hostname: {named!r}`, and it is the producer's route hostname — a name "
            f"another host publishes, which nothing here can derive, so it must match "
            f"{HOST_RE.pattern}"
        )
    if auth == "database":
        raise errors.GuardenError(
            f"the manifest {path}: the needs entry for {subject} has `via: {VIA_TUNNEL}` "
            f"and `auth: database`, and a database edge creates its role inside the "
            f"provider — a service on another host is not reachable by the mutator that "
            f"would create it; a tunnel edge is `auth: secret` or `auth: none`"
        )
    return named


def _databases(value: Any, subject: str, path: Path) -> tuple[str, ...]:
    """Parse the optional `databases:` key on a needs entry.

    Returns a tuple of database names (possibly empty), and each becomes one
    database in the provider, owned by the edge's single role and named
    `<consumer>-<name>`. A name must be a valid postgres identifier and must be
    unique within the edge; the consumer's half is guarden's and is not written
    here.
    """
    if value is None:
        return ()
    if not isinstance(value, list):
        raise errors.GuardenError(
            f"the manifest {path}: the needs entry for {subject} has a "
            f"`databases` key that is not a list"
        )
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not DB_NAME_RE.match(item):
            raise errors.GuardenError(
                f"the manifest {path}: a databases entry {item!r} for "
                f"{subject} must be a name matching {DB_NAME_RE.pattern}"
            )
        if item in seen:
            raise errors.GuardenError(
                f"the manifest {path}: the databases list for {subject} "
                f"contains {item!r} more than once"
            )
        seen.add(item)
        out.append(item)
    return tuple(out)


def _url(entry: dict, subject: str, auth, databases: tuple[str, ...],
         path: Path) -> tuple[str, ...]:
    """The variables that carry the edge's connection URL.

    One URL names one database, so an edge with several databases is refused: which
    of them a name in the list meant would be a guess.
    """
    if "url" not in entry:
        return ()
    where = f"the manifest {path}: the needs entry for {subject}"
    value = entry["url"]
    if auth != "database":
        raise errors.GuardenError(
            f"{where} has `auth: {auth}` and a `url:` list, and a connection URL is composed "
            f"for an `auth: database` edge alone"
        )
    if not isinstance(value, list) or not value:
        raise errors.GuardenError(
            f"{where} has a `url:` key that is not a list of variable names"
        )
    for name in value:
        if not isinstance(name, str) or not credentials.KEY_RE.fullmatch(name):
            raise errors.GuardenError(
                f"{where} has {name!r} in `url:`, and a variable name must match "
                f"{credentials.KEY_RE.pattern}"
            )
        if value.count(name) > 1:
            raise errors.GuardenError(f"{where} has {name!r} in `url:` more than once")
    if len(databases) > 1:
        raise errors.GuardenError(
            f"{where} has a `url:` list and {len(databases)} databases "
            f"({', '.join(databases)}), and one URL names one database: `url:` needs exactly "
            f"one entry in `databases:`, or none"
        )
    return tuple(value)


def _publications(value: Any, path: Path) -> list[Publication]:
    """`ports:` entries. A bare `"8080/tcp"` string is not a valid entry: a grant
    is a translation to a publication, and a publication is per container, so an
    entry that named only a public number named no destination."""
    out: list[Publication] = []
    for entry in _entries(value, "ports", path):
        container = entry.get("container")
        if not isinstance(container, str) or not container.strip():
            raise errors.GuardenError(
                f"the manifest {path}: a ports entry names {container!r} as its container"
            )
        out.append(
            Publication(
                container=container,
                port=_port(entry.get("port"), f"the ports entry for {container!r}", path),
            )
        )
    return out


def _builds(value: Any, path: Path) -> list[Build]:
    """`build:` entries: a container, its image, and the recipe inside the tree.

    Both paths are relative and confined here, at the manifest boundary: the
    build runs as the service user with the tree as its context, so an absolute
    path or a `..` component would be a repository naming something outside it.
    """
    out: list[Build] = []
    seen: set[str] = set()
    seen_images: set[str] = set()
    for entry in _entries(value, "build", path):
        container = entry.get("container")
        if not isinstance(container, str) or not container.strip():
            raise errors.GuardenError(
                f"the manifest {path}: a build entry names {container!r} as its container"
            )
        if container in seen:
            raise errors.GuardenError(
                f"the manifest {path}: the container {container!r} has two build entries, "
                f"and one container has one image"
            )
        seen.add(container)
        dockerfile = entry.get("dockerfile", "Containerfile")
        context = entry.get("context", ".")
        image = entry.get("image")
        for key, value in (("dockerfile", dockerfile), ("context", context)):
            relative = PurePosixPath(value) if isinstance(value, str) else None
            if (
                relative is None
                or not str(relative)
                or relative.is_absolute()
                or ".." in relative.parts
            ):
                raise errors.GuardenError(
                    f"the manifest {path}: the build entry for {container!r} has `{key}: "
                    f"{value!r}`, and it is a relative path inside the service's tree"
                )
        if not isinstance(image, str) or not image.strip():
            raise errors.GuardenError(
                f"the manifest {path}: the build entry for {container!r} has no image reference"
            )
        if image.strip() in seen_images:
            raise errors.GuardenError(
                f"the manifest {path}: the image {image.strip()!r} is declared by two build "
                f"entries, and a candidate tag would collide"
            )
        seen_images.add(image.strip())
        if not images.valid_reference(image.strip()) or not LOCAL_IMAGE_RE.match(
            image.strip()
        ):
            raise errors.GuardenError(
                f"the manifest {path}: the build image {image.strip()!r} is not a local "
                f"tagged reference (localhost/<name>:<tag>); a digest or a registry reference "
                f"is a pull, not a build"
            )
        args = entry.get("args", {})
        if not isinstance(args, dict) or not all(
            isinstance(key, str)
            and key
            and "=" not in key
            and isinstance(value, str)
            for key, value in args.items()
        ):
            raise errors.GuardenError(
                f"the manifest {path}: the build args for {container!r} are not a mapping of "
                f"non-empty names to strings"
            )
        out.append(
            Build(
                container=container,
                dockerfile=dockerfile,
                context=context,
                image=image.strip(),
                args=dict(args),
            )
        )
    return out


def resolve_route_hosts(text: str, path: Path, domain: str) -> str:
    yaml = _yaml()
    loader = yaml.SafeLoader(text)
    try:
        root = _checked_node(loader, yaml, f"the manifest {path}")
    finally:
        loader.dispose()
    if root is None:
        return text

    def value_of(node: Any, key: str) -> Any:
        if not isinstance(node, yaml.MappingNode):
            return None
        for key_node, value_node in node.value:
            if isinstance(key_node, yaml.ScalarNode) and key_node.value == key:
                return value_node
        return None

    routes = value_of(root, "routes")
    if not isinstance(routes, yaml.SequenceNode):
        return text
    replacements: list[tuple[int, int, str]] = []
    for entry in routes.value:
        host_node = value_of(entry, "host")
        if not isinstance(host_node, yaml.ScalarNode) or not isinstance(host_node.value, str):
            continue
        container_node = value_of(entry, "container")
        container = (
            container_node.value
            if isinstance(container_node, yaml.ScalarNode)
            and isinstance(container_node.value, str)
            else "?"
        )
        host = _route_host(host_node.value, container, domain, path)
        if host == host_node.value:
            continue
        start = host_node.start_mark.index
        end = host_node.end_mark.index
        segment = text[start:end]
        if DOMAIN_PLACEHOLDER not in segment:
            continue
        replacements.append(
            (start, end, segment.replace(DOMAIN_PLACEHOLDER, domain))
        )
    for start, end, replacement in sorted(replacements, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def has_domain_placeholder(text: str, path: Path) -> bool:
    yaml = _yaml()
    loader = yaml.SafeLoader(text)
    try:
        root = _checked_node(loader, yaml, f"the manifest {path}")
    except errors.GuardenError:
        return DOMAIN_PLACEHOLDER in text
    finally:
        loader.dispose()
    if root is None:
        return False
    stack = [root]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.ScalarNode):
            if isinstance(node.value, str) and DOMAIN_PLACEHOLDER in node.value:
                return True
        elif isinstance(node, (yaml.SequenceNode, yaml.MappingNode)):
            for item in node.value:
                if isinstance(item, tuple):
                    stack.extend(item)
                else:
                    stack.append(item)
    return False


def _route_host(value: Any, container: str, domain: str, path: Path) -> Any:
    if not isinstance(value, str):
        return value
    unknown = sorted(
        {
            token
            for token in re.findall(r"\$\{[^}]*\}", value)
            if token != DOMAIN_PLACEHOLDER
        }
    )
    if unknown:
        raise errors.GuardenError(
            f"the manifest {path}: route {container!r} host {value!r} uses the placeholder "
            f"{unknown[0]!r}; {DOMAIN_PLACEHOLDER} is the only placeholder a route host may use"
        )
    if DOMAIN_PLACEHOLDER not in value:
        return value
    if not domain:
        raise errors.GuardenError(
            f"the manifest {path}: route {container!r} host {value!r} uses "
            f"{DOMAIN_PLACEHOLDER}, and [host] domain in guarden.toml is empty; set "
            f"[host] domain before deploying this route"
        )
    return value.replace(DOMAIN_PLACEHOLDER, domain)


def _routes(value: Any, path: Path, domain: str = "") -> list[Route]:
    out: list[Route] = []
    for entry in _entries(value, "routes", path):
        container = entry.get("container")
        if not isinstance(container, str) or not container.strip():
            raise errors.GuardenError(
                f"the manifest {path}: a routes entry names {container!r} as its container"
            )
        host = _route_host(entry.get("host"), container, domain, path)
        if not isinstance(host, str) or not HOST_RE.match(host):
            raise errors.GuardenError(
                f"the manifest {path}: the routes entry for {container!r} has `host: "
                f"{host!r}`, and a route's host is a base host matching "
                f"{HOST_RE.pattern} — at least one label, and no wildcard, port, "
                f"empty label, leading or trailing dot, control character or Traefik "
                f"matcher character; the track's root-owned host_prefix is prepended "
                f"to allocate the final host"
            )
        port = _port(entry.get("port"), f"the routes entry for {container!r}", path)
        protocol = _route_protocol(entry, container, path)
        if "cloudflare" in entry or "access" in entry:
            _warn_retired_cloudflare(path)
        out.append(
            Route(
                container=container,
                port=port,
                host=host,
                auth=bool(entry.get("auth", False)),
                protocol=protocol,
            )
        )
    _check_route_set(out, path)
    return out


_RETIRED_WARNED: set[str] = set()


def _warn_retired_cloudflare(path: Path) -> None:
    if str(path) in _RETIRED_WARNED:
        return
    _RETIRED_WARNED.add(str(path))
    sys.stderr.write(
        errors.warn(
            f"the manifest {path}: `cloudflare`/`access` on a route are no longer used and "
            f"will be refused after the next release; every tunnel route is rendered as a "
            f"normal cloudflared ingress row"
        )
        + "\n"
    )


def _check_route_set(routes: list[Route], path: Path) -> None:
    """Hosts are unique and no container mixes HTTP and TCP.

    Run from the manifest reader and again from `combine`, because a
    one-service deploy concatenates several apps' routes and each app's file
    can be valid on its own while the merged set is not.
    """
    tcp_hosts = [route.host for route in routes if route.protocol == "tcp"]
    duplicated = sorted({host for host in tcp_hosts if tcp_hosts.count(host) > 1})
    if duplicated:
        raise errors.GuardenError(
            f"the manifest {path}: the TCP route base host {duplicated[0]!r} is declared twice, "
            f"and the base host is the route's identity"
        )
    protocols: dict[str, set[str]] = {}
    ports: dict[str, set[int]] = {}
    for route in routes:
        protocols.setdefault(route.container, set()).add(route.protocol)
        ports.setdefault(route.container, set()).add(route.port)
    mixed = sorted(container for container, kinds in protocols.items() if len(kinds) > 1)
    if mixed:
        raise errors.GuardenError(
            f"the manifest {path}: the container {mixed[0]!r} carries both an HTTP and a TCP "
            f"route, and the edge's accept set cannot tell the two apart by container"
        )
    several = sorted(container for container, numbers in ports.items() if len(numbers) > 1)
    if several:
        raise errors.GuardenError(
            f"the manifest {path}: the container {several[0]!r} carries routes to "
            f"{', '.join(str(n) for n in sorted(ports[several[0]]))}, and a container has one "
            f"publication: one route port per container"
        )


def _route_protocol(entry: dict, container: str, path: Path) -> str:
    """`protocol:` on a route: `http` when absent, `tcp` when the edge is a
    byte pipe. `tcp` with `auth: true` is refused: a TCP router has no
    middleware, so accepting the key would render an unprotected route that
    looked protected."""
    value = entry.get("protocol", "http")
    if not isinstance(value, str) or value not in ROUTE_PROTOCOLS:
        raise errors.GuardenError(
            f"the manifest {path}: the routes entry for {container!r} has `protocol: "
            f"{value!r}`, and the protocols are {', '.join(ROUTE_PROTOCOLS)}"
        )
    if value == "tcp" and entry.get("auth"):
        raise errors.GuardenError(
            f"the manifest {path}: the TCP route for {container!r} asks for `auth: true`, "
            f"and a Traefik TCP router carries no auth middleware -- the container must "
            f"authenticate, or the route is an open relay"
        )
    return value


def _siblings(value: Any, path: Path) -> list[Sibling]:
    """`siblings:` entries: a container of this service and the port it serves.

    The container is a NAME in this service's own vocabulary — the same one
    `routes:` and `ports:` use — and the port is the container's own port. The
    port is NOT the port the consumer dials: the renderer translates the pair
    into the sibling's publication, and the environment file carries
    the translation.
    """
    out: list[Sibling] = []
    for entry in _entries(value, "siblings", path):
        container = entry.get("container")
        if not isinstance(container, str) or not container.strip():
            raise errors.GuardenError(
                f"the manifest {path}: a siblings entry names {container!r} as its container"
            )
        out.append(
            Sibling(
                container=container,
                port=_port(entry.get("port"), f"the siblings entry for {container!r}", path),
            )
        )
    return out


def _widgets(value: Any, path: Path) -> list[Widget]:
    out: list[Widget] = []
    for entry in _entries(value, "widgets", path):
        container = entry.get("container")
        if not isinstance(container, str) or not container.strip():
            raise errors.GuardenError(
                f"the manifest {path}: a widgets entry names {container!r} as its container"
            )
        file = entry.get("file")
        if not isinstance(file, str) or not file.strip():
            raise errors.GuardenError(
                f"the manifest {path}: the widgets entry for {container!r} has no file"
            )
        _check_widget_file(file, path, container)
        out.append(Widget(container=container, file=file))
    return out


def _ssh(value: Any, path: Path) -> list[SshExposure]:
    out: list[SshExposure] = []
    for entry in _entries(value, "ssh", path):
        container = entry.get("container")
        if not isinstance(container, str) or not container.strip():
            raise errors.GuardenError(
                f"the manifest {path}: an ssh entry names {container!r} as its container"
            )
        names.validate(container, f"ssh container in {path}")
        user = entry.get("user")
        if not isinstance(user, str) or not user.strip():
            raise errors.GuardenError(
                f"the manifest {path}: the ssh entry for {container!r} names {user!r} as its user"
            )
        names.validate(user, f"ssh user in {path}")
        key = entry.get("key")
        if not isinstance(key, str) or not key.strip():
            raise errors.GuardenError(
                f"the manifest {path}: the ssh entry for {container!r} names {key!r} as its key"
            )
        scope = entry.get("scope", "tui")
        if not isinstance(scope, str) or scope not in {"tui", "exec"}:
            raise errors.GuardenError(
                f"the manifest {path}: the ssh entry for {container!r} has `scope: {scope!r}`, "
                f"and scope must be \"tui\" or \"exec\""
            )
        account = entry.get("container_user", "")
        if not isinstance(account, str) or (
            "container_user" in entry and not CONTAINER_USER.fullmatch(account)
        ):
            raise errors.GuardenError(
                f"the manifest {path}: the ssh entry for {container!r} names {account!r} as its "
                f"container_user, which must match {CONTAINER_USER.pattern}"
            )
        out.append(SshExposure(container=container, user=user, key=key, scope=scope,
                               container_user=account))
    return out


def _config_files(value: Any, path: Path) -> list[ConfigFile]:
    """`config_files:` entries: a repository template and the container path it
    lands at.

    The two fields are checked here because they are the manifest's own shape;
    whether the `source` exists is the renderer's question, asked against the
    tree the repository actually shipped (spec 4).

    `source` is a path *inside* the repository: an absolute path or one with a
    `..` component would name a file the repository does not own, and the home
    the render writes into is a mirror of the target rather than of the source.
    `target` is an absolute path inside the container, and it is unique because
    two entries naming one path would be two writes to one file.
    """
    out: list[ConfigFile] = []
    seen: set[str] = set()
    for entry in _entries(value, "config_files", path):
        source = entry.get("source")
        if not isinstance(source, str) or not source.strip():
            raise errors.GuardenError(
                f"the manifest {path}: a config_files entry names {source!r} as its source"
            )
        parts = source.split("/")
        if source.startswith("/") or any(part in ("", ".", "..") for part in parts):
            raise errors.GuardenError(
                f"the manifest {path}: the config_files entry names {source!r} as its "
                f"source, and it is a path inside the repository — not absolute, and "
                f"without an empty, `.` or `..` component"
            )
        target = entry.get("target")
        if not isinstance(target, str) or not CONFIG_TARGET_RE.match(target):
            raise errors.GuardenError(
                f"the manifest {path}: the config_files entry for {source!r} has "
                f"`target: {target!r}`, and it is an absolute path inside the container "
                f"matching {CONFIG_TARGET_RE.pattern}"
            )
        if any(part in ("", ".", "..") for part in target.split("/")[1:]):
            raise errors.GuardenError(
                f"the manifest {path}: the config_files entry for {source!r} has "
                f"`target: {target!r}`, and it carries an empty, `.` or `..` component; "
                f"the target is mirrored under the service home and must not escape it"
            )
        target_parts = target.split("/")[1:]
        if (
            target_parts[0].startswith(".")
            or ".guarden" in target_parts
            or target_parts[-1] in ("compose.yaml", "compose.yml")
        ):
            raise errors.GuardenError(
                f"the manifest {path}: the config_files entry for {source!r} has "
                f"`target: {target!r}`, and it begins with a dot component, "
                f"passes through .guarden, or names the unit source itself: "
                f"the top of the home mirror is the service user's own "
                f"configuration (.config, .ssh, .local, shell start-up "
                f"files), where a container-written file becomes a unit, a "
                f"key or a setting loom never rendered"
            )
        if target in seen:
            raise errors.GuardenError(
                f"the manifest {path}: two config_files entries both name the target "
                f"{target!r}, and the rendered file would be written twice"
            )
        seen.add(target)
        out.append(ConfigFile(source=source, target=target))
    return out


def _firewall(value: Any, path: Path) -> list[RuleRequest]:
    """`firewall:` entries: a name, a chain and one iptables-shaped rule line.

    **A request installs nothing.** The whole of what this block does is produce
    three fields the mutator records, and the closed shape is what makes that
    safe: `rules` admits only options that add a rule, so there is no key here
    that could flush a chain, set a policy or take a position. `chain` may be
    omitted and defaults to the chain guarden jumps to from `filter OUTPUT`, so
    a manifest that names no chain asks for a rule in guarden's own chain
    rather than having the entry refused for a key nobody had to write.

    `rules.parse` is where the line is checked, and it is called here rather
    than in the renderer because a manifest's failures are the ones nobody hears
    about (spec 4). The `Request` it returns is discarded: what a request is
    written down as is the text the manifest wrote, not the re-derived shape,
    because that text is the identity deduplication is by.
    """
    out: list[RuleRequest] = []
    seen: set[str] = set()
    if not isinstance(value, list):
        raise errors.GuardenError(f"the manifest {path}: firewall is not a list")
    for entry in value:
        name = rules.validate_name(entry.get("name"), f"the manifest {path}")
        if name in seen:
            raise errors.GuardenError(
                f"the manifest {path}: two firewall entries are both named {name!r}, and it is "
                f"what a grant names, so a grant would be ambiguous"
            )
        seen.add(name)
        where = f"the firewall entry {name!r} in the manifest {path}"
        chain = rules.validate_chain(entry.get("chain"), where)
        out.append(
            RuleRequest(
                name=name,
                chain=chain,
                rule=rules.parse(entry.get("rule"), where).rule,
            )
        )
    return out


def _entries(value: Any, block: str, path: Path) -> list[dict]:
    if not isinstance(value, list):
        raise errors.GuardenError(f"the manifest {path}: {block} is not a list")
    for entry in value:
        if isinstance(entry, dict) and "service" in entry and block != "needs":
            raise errors.GuardenError(
                f"the manifest {path}: a {block} entry has a `service:` key; a {block} entry "
                f"names a container inside this service, and `service:` is how you tell the "
                f"two apart"
            )
    return value




def _scrub(value: Any, path: Path) -> Scrub:
    """The `scrub:` block, and every way of writing one that is not one."""
    if value is None:
        return Scrub()
    if not isinstance(value, dict):
        raise errors.GuardenError(f"the manifest {path}: scrub is not a mapping")
    extra = sorted(set(value) - {"tables", "keys"})
    if extra:
        raise errors.GuardenError(
            f"the manifest {path}: scrub has an unknown key {extra[0]!r}; the keys are: "
            f"keys, tables"
        )
    tables = _scrub_tables(value.get("tables"), path)
    keys = _scrub_keys(value.get("keys"), path)
    return Scrub(tables=tuple(tables), keys=tuple(keys))


def _scrub_tables(value: Any, path: Path) -> list[ScrubTable]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise errors.GuardenError(f"the manifest {path}: scrub tables is not a list")
    out: list[ScrubTable] = []
    for entry in value:
        if not isinstance(entry, dict):
            raise errors.GuardenError(
                f"the manifest {path}: a scrub tables entry is not a mapping"
            )
        extra = sorted(set(entry) - SCRUB_TABLE_KEYS)
        if extra:
            raise errors.GuardenError(
                f"the manifest {path}: a scrub tables entry has an unknown key {extra[0]!r}; "
                f"the keys are: name"
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise errors.GuardenError(
                f"the manifest {path}: a scrub tables entry has no `name:`, and a table is "
                f"what the rule acts on"
            )
        out.append(ScrubTable(name=name))
    return out


def _scrub_keys(value: Any, path: Path) -> list[ScrubKey]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise errors.GuardenError(f"the manifest {path}: scrub keys is not a list")
    out: list[ScrubKey] = []
    for entry in value:
        if not isinstance(entry, dict):
            raise errors.GuardenError(f"the manifest {path}: a scrub keys entry is not a mapping")
        extra = sorted(set(entry) - SCRUB_KEYS)
        if extra:
            raise errors.GuardenError(
                f"the manifest {path}: a scrub keys entry has an unknown key {extra[0]!r}; the "
                f"keys are: column, equals, prefix, table"
            )
        table = entry.get("table")
        column = entry.get("column")
        if not isinstance(table, str) or not table.strip():
            raise errors.GuardenError(
                f"the manifest {path}: a scrub keys entry has no `table:`, and a table is what "
                f"the rule acts on"
            )
        if not isinstance(column, str) or not column.strip():
            raise errors.GuardenError(
                f"the manifest {path}: a scrub keys entry has no `column:`, and the column is "
                f"the one the rule matches on"
            )
        prefix = entry.get("prefix")
        equals = entry.get("equals")
        if prefix is None and equals is None:
            raise errors.GuardenError(
                f"the manifest {path}: the scrub keys entry for the table {table!r} names "
                f"neither a `prefix:` nor an `equals:`, so it matches every row of the table — "
                f"and a rule that empties a table is a `tables:` rule, not a `keys:` one"
            )
        if prefix is not None and equals is not None:
            raise errors.GuardenError(
                f"the manifest {path}: the scrub keys entry for the table {table!r} names both "
                f"a `prefix:` and an `equals:`, and a rule matches one way"
            )
        if prefix is not None and not isinstance(prefix, str):
            raise errors.GuardenError(
                f"the manifest {path}: the scrub keys entry for the table {table!r} has a "
                f"`prefix:` that is not a string"
            )
        if equals is not None and not isinstance(equals, str):
            raise errors.GuardenError(
                f"the manifest {path}: the scrub keys entry for the table {table!r} has an "
                f"`equals:` that is not a string"
            )
        out.append(
            ScrubKey(table=table, column=column, prefix=prefix, equals=equals)
        )
    return out


def _port(value: Any, where: str, path: Path) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise errors.GuardenError(
            f"the manifest {path}: {where} has `port: {value!r}`, which is not a number"
        )
    if not PORT_MIN <= value <= PORT_MAX:
        raise errors.GuardenError(
            f"the manifest {path}: {where} has port {value}, and a port is "
            f"{PORT_MIN}-{PORT_MAX}"
        )
    return value


def combine(documents: list[Manifest], root: Path) -> Manifest:
    """Merge several app manifests into one, for a `one-service` render.

    Every list-typed block is concatenated in manifest order. `project` and
    `units` come from the first manifest (they are the same for every app),
    `grouping` is set to `one-service`, and `pod_name` must already have been
    checked for agreement by the caller.
    """
    if not documents:
        raise errors.GuardenError("combine needs at least one manifest")
    first = documents[0]
    schema_path = None
    for doc in documents:
        if doc.schema:
            schema_path = doc.schema
    routes = [entry for doc in documents for entry in doc.routes]
    _check_route_set(routes, root / MANIFEST_REL)
    builds = [entry for doc in documents for entry in doc.build]
    containers = [entry.container for entry in builds]
    images = [entry.image for entry in builds]
    for values, what in ((containers, "container"), (images, "image")):
        repeated = sorted({value for value in values if values.count(value) > 1})
        if repeated:
            raise errors.GuardenError(
                f"the combined manifest {root / MANIFEST_REL} declares the build {what} "
                f"{repeated[0]!r} twice"
            )
    return Manifest(
        source=root / MANIFEST_REL,
        project=first.project,
        units=first.units,
        grouping=GROUPING_ONE_SERVICE,
        pod_name=first.pod_name,
        state=sorted({v for doc in documents for v in doc.state}),
        bulk=sorted({v for doc in documents for v in doc.bulk}),
        provides=sorted({v for doc in documents for v in doc.provides}),
        needs=[edge for doc in documents for edge in doc.needs],
        ports=[entry for doc in documents for entry in doc.ports],
        routes=[entry for doc in documents for entry in doc.routes],
        build=[entry for doc in documents for entry in doc.build],
        siblings=[entry for doc in documents for entry in doc.siblings],
        widgets=[entry for doc in documents for entry in doc.widgets],
        ssh=[entry for doc in documents for entry in doc.ssh],
        firewall=[entry for doc in documents for entry in doc.firewall],
        env=list(dict.fromkeys(name for doc in documents for name in doc.env)),
        schema=schema_path,
        scrub=Scrub(),
    )


def _dump(document: Manifest) -> str:
    """Serialize a Manifest back to YAML text."""
    yaml = _yaml()
    out: dict[str, Any] = {}
    if document.project:
        out["project"] = document.project
    if document.units:
        out["units"] = document.units
    out["grouping"] = document.grouping
    if document.pod_name:
        out["pod"] = {"name": document.pod_name}
    if document.state:
        out["state"] = document.state
    if document.bulk:
        out["bulk"] = document.bulk
    if document.provides:
        out["provides"] = document.provides
    if document.needs:
        out["needs"] = [
            {
                **({"service": edge.service} if edge.service else {"app": edge.app}),
                "as": edge.prefix,
                "port": edge.port,
                "auth": edge.auth,
                **({"databases": list(edge.databases)} if edge.databases else {}),
                **({"url": list(edge.url)} if edge.url else {}),
                **({"via": edge.via} if edge.via != VIA_PASTA else {}),
                **({"hostname": edge.hostname} if edge.hostname else {}),
            }
            for edge in document.needs
        ]
    if document.ports:
        out["ports"] = [
            {"container": entry.container, "port": entry.port} for entry in document.ports
        ]
    if document.build:
        out["build"] = [
            {
                "container": entry.container,
                "dockerfile": entry.dockerfile,
                "context": entry.context,
                "image": entry.image,
                **({"args": dict(entry.args)} if entry.args else {}),
            }
            for entry in document.build
        ]
    if document.routes:
        out["routes"] = [
            {
                "container": entry.container,
                "port": entry.port,
                "host": entry.host,
                "auth": entry.auth,
                **({"protocol": entry.protocol} if entry.protocol != "http" else {}),
            }
            for entry in document.routes
        ]
    if document.siblings:
        out["siblings"] = [
            {"container": entry.container, "port": entry.port} for entry in document.siblings
        ]
    if document.widgets:
        out["widgets"] = [
            {"container": entry.container, "file": entry.file} for entry in document.widgets
        ]
    if document.ssh:
        out["ssh"] = [
            {
                "container": entry.container,
                "user": entry.user,
                "key": entry.key,
                "scope": entry.scope,
                **({"container_user": entry.container_user} if entry.container_user else {}),
            }
            for entry in document.ssh
        ]
    if document.firewall:
        out["firewall"] = [
            {"name": entry.name, "chain": entry.chain, "rule": entry.rule}
            for entry in document.firewall
        ]
    if document.env:
        out["env"] = list(document.env)
    if document.schema:
        out["schema"] = document.schema
    return yaml.safe_dump(out, default_flow_style=False, sort_keys=False)
