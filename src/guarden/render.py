"""`loom`'s render: a manifest, a registry and the host's own files become bytes,
or nothing at all.

**Pure, and the purity is why this is one function.** The same manifest, the same
registry, the same overrides and the same configuration produce the same bytes,
every run: no timestamp, no set iteration, no ordering that depends on what the
filesystem happened to hand back first. The plan is built entirely in memory and
is written only once every check has passed, so a refused render leaves nothing
behind — which is what makes "it refuses to render what it cannot resolve" mean
something rather than mean "it wrote half of it".

**The renderer owns every field the design has an opinion about** (spec 4, 6.3),
and the order is the argument: the opinionated pass runs *after* the source is
read and *before* anything is emitted, so a converter that passes a field through
and a repository that writes one by hand are treated identically. The owned fields
are the refusal list, the whole `PublishPort` set, `Network=pasta:`, `AddHost=`
and the credential requests. What is left — image, command, entrypoint,
environment, user, working directory, labels — belongs to the repository, and
podlet owns the translation of those.

The plan has five directories rather than one flat pile, and each names who
installs it:

    <out>/units/     the quadlet files the mutator copies into the service's home
    <out>/systemd/   module-generated user path/service units for the home's
                     `.config/systemd/user/`
    <out>/config/    files the mutator writes into the service home at their
                     own paths
    <out>/shared/    the slices `roots` and `twig` read (spec 2)
    <out>/admin/     guarden's own drop-in, in podman's uid-scoped search path

**`admin/` holds the one file the mutator writes in
podman's uid-scoped search path**: the keep-id pin's
`50-guarden-keepid.conf`. It is not in the service's home — nothing
root-owned lives there — and the mutator installs it into
`/etc/containers/systemd/users/<uid>/<unit>.container.d/`, where the
generator reads it and where the admin's own `90-admin.conf` sits beside it.

`--out` is the render directory the mutator copies from and removes (spec 2), and
`loom` writes nothing outside it: the converter's scratch space is a temporary
directory that is gone before this returns.
"""

from __future__ import annotations

import os
import posixpath
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from guarden import apps as apps_mod
from guarden import (
    compose,
    conf,
    edgeconf,
    edgeresolve,
    edges,
    errors,
    exposure,
    images,
    names,
    paths,
    registry,
    secretschema,
    units,
    unitsource,
)
from guarden import config as config_mod
from guarden import manifest as manifest_mod
from guarden import modules as modules_mod
from guarden import overrides as overrides_mod
from guarden import publications as publications_mod
from guarden.compose import Mount
from guarden.config import Config, Track
from guarden.overrides import Overrides
from guarden.registry import Registry
from guarden.unitsource import Unit

QUADLET_DIR = Path(".guarden") / "quadlet"
ENV_FILE = "guarden.env"
DROPDIN_SECTION = "Service"
RESTART_PAUSE = 5

OWNED_KEYS = (
    "AddHost",
    "PodmanArgs",
    "Pod",
    "PublishPort",
    "Network",
    "Secret",
    "Volume",
    "EnvironmentFile",
    "LoadCredentialEncrypted",
    "Device",
    "AddDevice",
    "HostUsers",
    "Rootfs",
    "UserNS",
)

ALLOWED_QUADLET_KEYS: dict[str, tuple[str, ...]] = {
    "Unit": (
        "Description",
        "Documentation",
        "After",
        "Before",
        "Wants",
        "Requires",
        "Requisite",
        "BindsTo",
        "PartOf",
        "Conflicts",
        "StartLimitIntervalSec",
        "StartLimitBurst",
    ),
    "Container": (
        "Image",
        "ContainerName",
        "Entrypoint",
        "Exec",
        "Environment",
        "EnvironmentFile",
        "Label",
        "User",
        "Group",
        "HostName",
        "WorkingDir",
        "Volume",
        "PublishPort",
        "ExposeHostPort",
        "DNS",
        "DNSSearch",
        "Pull",
        "RunInit",
        "Network",
        "AddHost",
        "Secret",
        "Pod",
        "HealthCmd",
        "HealthInterval",
        "HealthTimeout",
        "HealthRetries",
        "HealthStartPeriod",
        "HealthOnFailure",
        "StopSignal",
        "StopTimeout",
        "ReadOnly",
    ),
    "Service": (
        "Restart",
        "RestartSec",
        "TimeoutStartSec",
        "TimeoutStopSec",
        "CPUWeight",
        "IOWeight",
    ),
}

CONTAINER_CAPS = ("Memory", "PidsLimit", "Ulimit")

SERVICE_CAPS = (
    "CPUQuota",
    "CPUQuotaPeriodSec",
    "AllowedCPUs",
    "StartupAllowedCPUs",
    "AllowedMemoryNodes",
    "StartupAllowedMemoryNodes",
    "IODeviceWeight",
    "IODeviceLatencyTargetSec",
    "IOReadBandwidthMax",
    "IOWriteBandwidthMax",
    "IOReadIOPSMax",
    "IOWriteIOPSMax",
    "MemoryMin",
    "MemoryLow",
    "StartupMemoryLow",
    "MemoryHigh",
    "StartupMemoryHigh",
    "MemoryMax",
    "StartupMemoryMax",
    "MemorySwapMax",
    "StartupMemorySwapMax",
    "MemoryZSwapMax",
    "StartupMemoryZSwapMax",
    "MemoryZSwapWriteback",
    "TasksMax",
    "LimitAS",
    "LimitCORE",
    "LimitCPU",
    "LimitDATA",
    "LimitFSIZE",
    "LimitLOCKS",
    "LimitMEMLOCK",
    "LimitMSGQUEUE",
    "LimitNICE",
    "LimitNOFILE",
    "LimitNPROC",
    "LimitRSS",
    "LimitRTPRIO",
    "LimitRTTIME",
    "LimitSIGPENDING",
    "LimitSTACK",
)

SERVICE_WEIGHTS = ("StartupCPUWeight", "StartupIOWeight")

SERVICE_OOM = ("OOMScoreAdjust",)

LOOPBACK = "127.0.0.1"
ALLOWED_ROOT = "/etc/guarden"
SUBSTITUTION = "${domain}"
BACKEND = "pasta"
ABSENT = Path("/nonexistent/guarden/nothing")

GUARDEN_OWNED_ORDER = (
    "ContainerName",
    "Pod",
    "Network",
    "AddHost",
    "EnvironmentFile",
    "Volume",
    "PublishPort",
    "Secret",
)


def owner_line(record: Registry, unit: str, image: str) -> str | None:
    """The `UserNS=` value the renderer writes for THIS unit, and `None` when it
    writes none — the one spelling of the line, answered per unit.

    `image` is the reference THIS unit names, and it is part of the answer:
    the pair is only true of the image it was read from, so a unit naming
    another one is the probe's condition again and renders no line rather than
    another image's pin — the failure the per-unit map exists to prevent, and
    the same question `_owner_plan` asks before the start path probes. The
    start path reads this to decide whether the installed units already hold
    what the record renders for each of them, so the check and the render
    cannot drift apart; what is left once the record answers is `owner_uid`:
    `None` is "not probed yet" and renders nothing (nothing has been
    measured), and `0` is an image that declares no user, whose container root
    the default map already moves onto the service identity — the line would
    name a mapping already in effect and move the rest of the map to get
    there.
    """
    pair = record.answer_for(unit, image)
    if pair is None:
        return None
    uid, gid = pair
    if uid and uid > 0 and gid is not None:
        return f"keep-id:uid={uid},gid={gid}"
    return None


def pin_of(answers: list[tuple[str, str, tuple[int, int] | None]]) -> str | None:
    """The pod's one `keep-id` line, or the refusal of a service its images split."""
    pins: dict[tuple[int, int], list[str]] = {}
    for container, image, pair in answers:
        if pair is None:
            continue
        uid, gid = pair
        if uid == 0 or gid is None:
            continue
        pins.setdefault((uid, gid), []).append(f"{container} ({image})")
    if len(pins) > 1:
        described = " and ".join(
            f"{uid}:{gid} for {', '.join(members)}"
            for (uid, gid), members in sorted(pins.items())
        )
        raise errors.GuardenError(
            f"the pod's containers run as different users: {described}. A pod shares one user "
            f"namespace, so its keep-id pin puts exactly one image uid on the service user and "
            f"every other uid lands in the subuid band; apps that need different uids are "
            f"separate services, so declare one app per service",
            errors.REJECTED_INPUT,
        )
    if not pins:
        return None
    (uid, gid), _ = next(iter(pins.items()))
    return f"keep-id:uid={uid},gid={gid}"


def pod_name(
    document: manifest_mod.Manifest, context: Context | None, directory: Path
) -> str:
    """The pod's name: the manifest's, else the workload, else what `check` can know."""
    if document.pod_name:
        return document.pod_name
    if context is not None:
        return names.workload_of(context.service, context.track.name)
    return document.project or directory.name


def _unit_image(source: Source, container: str, context: Context) -> str:
    """The reference this unit names, resolved the way the probe resolves it:
    the declared `Image=`, or the reference this service's build tags when the
    unit declares none.

    The same two spellings `installed_images` answers with, because the
    record's `owner_image` holds one of them and comparing a unit against any
    third spelling would read "not this image" for a unit the record does
    answer.
    """
    declared = source.units[container].one("Container", "Image")
    if declared and declared.strip():
        return declared.strip()
    return images.reference_for(context.service)


def refuse_pinned_user(unit: Unit, pinned: str, origin: str) -> None:
    """A source's own `User=` refused while a keep-id pin is in force.

    The line maps exactly ONE uid — the probed pair — onto the service
    identity, and `User=` decides the uid the container actually runs as: any
    other uid runs where the line maps nothing, so its writes land in the
    service's subuid band (ticket 277), with nothing about the run saying the
    line named a uid the container never ran as. That is the whole rationale,
    and it does not rest on who pid 1 is, which is measured two ways and
    differs by spelling: an image that names a `USER` runs it (`USER root`
    under a pin has pid 1 = 0) and an image with no `USER` line
    runs the pinned pair. What never differs is where
    each uid LANDS, and two owners of one container's user is one too many —
    the repository is not one of them. Refused only when a pin is being
    rendered: with no pin,
    `User=` is the repository's own field and passes through as it always has,
    which is what keeps this off every deployment that has no non-root image
    user to map. Called from the render and from the start path, so the
    sentence the diagnostic speaks is one sentence.
    """
    value = unit.one("Container", "User")
    if value:
        raise errors.GuardenError(
            f"{origin} sets User={value!r}, and a service whose image user is pinned by "
            f"guarden's {pinned} line does not get a User= of its own",
            errors.REJECTED_INPUT,
        )


@dataclass
class Context:
    """Everything a `render` reads from the host.

    `check` has none of it, and that is the whole difference between the two
    verbs: whether an edge's provider exists, and what publication it was
    allocated, are answers from the host that a manifest alone cannot give.
    """

    service: str
    instance: str | None
    record: Registry
    config: Config
    granted: Overrides
    track: Track
    tree: str | None = None

    def publications(self) -> dict[str, int]:
        """This unit directory's publications: an instance's own, or the
        service's. Allocated per instance so two previews of one service can both
        be routed at once (spec 7.4)."""
        if self.instance:
            instance = self.record.instances.get(self.instance)
            if instance is not None and instance.publication:
                return dict(instance.publication)
        return dict(self.record.publication)

    def provider(self, edge: manifest_mod.Edge) -> str:
        """The concrete service this `needs:` entry names on this host and track.

        The renderer's half of the one consult point: the mutator resolved the
        same name when it wrote the edge's registry key, so `edge_publications`
        below looks the key up by the answer this returns. Reading the override
        file here is what makes a pin effective on the very next render, which
        is the property the file exists for — a pin an operator has to re-ingest
        to apply is not a pin.

        **An `app:` entry names a sibling of this repository and no table is
        consulted**, because there is nothing for a host to move: the name is
        the consumer's own project, the app the manifest wrote, and the track
        this render is on (spec 4, §7.3).
        """
        if edge.app is not None:
            return apps_mod.sibling(self.record.project, edge.app, self.track.name)
        return edgeresolve.resolve(self.config, self.track.name, str(edge.service))

    def instance_ref(self) -> str:
        """This render's instance, as the ref the operator typed.

        `--instance` carries the **escaped** key (spec 5.2: a verb takes the ref
        raw and the escaping is internal), and the slice's `ref` is the raw
        ref `roots` turns into its path slug (`names.path_slug`) for Traefik's
        `Path`/`PathPrefix` rules — the escaped key here would be used as the
        path and match no request.
        """
        if not self.instance:
            return ""
        instance = self.record.instances.get(self.instance)
        return instance.ref if instance is not None else ""

    def unit_dir(self) -> Path:
        return units.unit_dir(self.service, self.instance)

    def volume_path(self, kind: str, volume: str) -> Path:
        """The host path a declared volume is mounted from.

        **A `state` volume is mounted from its PAYLOAD, one level down inside
        the subvolume**, so the container never sees snapper's
        `.snapshots` subtree and the image's own recursive chown never reaches
        it. A `bulk` volume is mounted from the subvolume itself, because it
        carries no snapper configuration and therefore no such subtree.
        """
        return paths.mount_source(self.service, kind, volume, self.instance)

    def volume_root(self) -> Path:
        """The tree `volume_root()` paths live under, for this unit.

        An instance's own tree when there is one, else the service's: an instance's
        tree is a SIBLING of the service's volumes rather than a child, so the
        service tree alone would not cover a preview.
        """
        return paths.volume_root(self.service, self.instance)


@dataclass
class Source:
    """The unit source, resolved: the container set, and what each one declares."""

    kind: str
    origin: Path
    units: dict[str, Unit]
    mounts: dict[str, list[Mount]]
    warnings: list[str] = field(default_factory=list)
    container_names: dict[str, str] = field(default_factory=dict)

    def containers(self) -> list[str]:
        return sorted(self.units)


@dataclass
class Plan:
    """The whole render, in memory: relative path -> text, plus the warnings."""

    files: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def add(self, path: str, text: str) -> None:
        self.files[path] = text

    def sorted_paths(self) -> list[str]:
        return sorted(self.files)




def template_dir() -> Path:
    """Where the templates are, and why the checkout comes before the install.

    A checkout is where the template being edited and the render being tested are
    the same file, and the installed copy under `/usr/lib/guarden/templates` is
    the fallback for a host that runs from there. A changed template changes the
    next render, which is the property a test can only check if the two are the
    same file.
    """
    override = os.environ.get("GUARDEN_TEMPLATES")
    if override:
        return Path(override)
    beside = Path(__file__).parent / "templates"
    return beside if beside.is_dir() else paths.TEMPLATES


def render_template(name: str, **fields) -> str:
    """Units are rendered from `templates/` with jinja2 and not from heredocs
    (spec 6.3). `--help` has to answer on a host where a runtime dependency is
    not installed yet, so the import is here rather than at module scope."""
    try:
        import jinja2
    except ImportError:
        raise errors.GuardenError(
            "python3-jinja2 is not importable; it is the distribution's package, "
            "installed by `soil packages`",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    directory = template_dir()
    if not directory.is_dir():
        raise errors.GuardenError(
            f"the template directory {directory} does not exist; units are rendered from "
            f"templates/ and not from strings built in the program",
            errors.HOST_NOT_AS_ASSUMED,
        )
    environment = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(directory)),
        undefined=jinja2.StrictUndefined,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
        autoescape=False,
    )
    try:
        template = environment.get_template(name)
    except jinja2.TemplateNotFound:
        raise errors.GuardenError(
            f"the template {name} is missing from {directory}", errors.HOST_NOT_AS_ASSUMED
        ) from None
    return template.render(**fields)




def resolve_unit_source(directory: Path, document: manifest_mod.Manifest) -> Source:
    """The unit source as the renderer needs it: a Compose file's units are the converter's."""
    source = declared_source(directory, document)
    if source.kind == "compose":
        source.units = _converted_units(source.origin, source.containers())
    return source


def declared_source(directory: Path, document: manifest_mod.Manifest) -> Source:
    """`compose.yaml` at the root or `.guarden/quadlet/`, exactly one, read without a converter.

    A Compose container's unit holds only the image and the user it declares.

    Both present is ambiguous and neither is incomplete, and both are refused
    naming both accepted locations rather than picking one: a renderer that
    quietly preferred one would make the repository's real behaviour depend on
    which file happened to exist.
    """
    compose_file = directory / compose.COMPOSE_REL
    quadlet_dir = directory / QUADLET_DIR
    has_compose = compose_file.is_file()
    has_quadlet = quadlet_dir.is_dir()

    if has_compose and has_quadlet:
        raise errors.GuardenError(
            f"the unit source is ambiguous: both {compose_file} and {quadlet_dir} are present, "
            f"and a project ships exactly one of them"
        )
    if not has_compose and not has_quadlet:
        raise errors.GuardenError(
            f"the unit source is missing: this project ships neither {compose_file} nor "
            f"{quadlet_dir}"
        )
    _check_declared(document, compose.COMPOSE_REL if has_compose else QUADLET_DIR)
    if has_compose:
        pod = document.pod_name or document.project or directory.name
        return _compose_source(compose_file, _known_siblings(document), pod)
    return _quadlet_source(quadlet_dir, _known_siblings(document))


def declared_environment(directory: Path) -> dict[str, set[str]]:
    """The variables each container of a unit source sets, read without a converter.

    The mutator asks this before it creates anything, and it never runs podlet.
    """
    compose_file = directory / compose.COMPOSE_REL
    if not compose_file.is_file():
        return {
            path.stem: _declared_names(unitsource.parse(path))
            for path in sorted((directory / QUADLET_DIR).glob("*.container"))
        }
    declared = compose.services(compose.document(compose_file), compose_file)
    return {
        container: {str(entry).partition("=")[0] for entry in body.get("environment") or ()}
        for container, body in declared.items()
    }


def _known_siblings(document: manifest_mod.Manifest) -> set[str]:
    """The container names the manifest declared under `siblings:`.

    The set the sibling rule reads: a name in it resolves to that container,
    and a name outside it is a container whose port guarden was never told.
    """
    return {sibling.container for sibling in document.siblings}


def _check_declared(document: manifest_mod.Manifest, present: Path) -> None:
    """`units:` names which of the two accepted locations this project ships.

    It is checked rather than believed, because a manifest that says one thing
    and a repository that ships another is a case where the developer is looking
    at a file guarden is not going to read.
    """
    declared = document.units
    if declared is None:
        return
    if Path(declared) not in (compose.COMPOSE_REL, QUADLET_DIR):
        raise errors.GuardenError(
            f"the manifest {document.source} names units: {declared!r}, and the accepted "
            f"locations are {compose.COMPOSE_REL} and {QUADLET_DIR}"
        )
    if Path(declared) != present:
        raise errors.GuardenError(
            f"the manifest {document.source} names units: {declared}, and the unit source this "
            f"project ships is {present}"
        )


def _compose_source(path: Path, known: set[str] | None = None, pod_name: str = "") -> Source:
    document = compose.document(path)
    compose.refuse_document(document, path, pod_name)
    declared = compose.services(document, path)
    warnings: list[str] = []
    mounts: dict[str, list[Mount]] = {}
    for container, body in sorted(declared.items()):
        compose.refuse(body, container, path, pod_name)
        wanted = body.get("network_mode")
        if wanted is not None:
            warnings.append(
                f"the unit source {path} asks for network_mode: {wanted} on the service "
                f"{container!r}, and it is replaced rather than passed through: a guarden unit "
                f"always carries the host's own [network] backend"
            )
        mounts[container] = compose.mounts(body, container, path)

    compose.check_siblings(declared, path, known)

    container_names = {
        name: body.get("container_name", name)
        for name, body in declared.items()
        if isinstance(body, dict) and "container_name" in body
    }
    return Source(
        kind="compose",
        origin=path,
        units={
            container: _declared_unit(body, path / f"{container}.container")
            for container, body in declared.items()
        },
        mounts=mounts,
        warnings=warnings,
        container_names=container_names,
    )


def _declared_unit(body: dict, path: Path) -> Unit:
    unit = Unit(path=path)
    for compose_key, unit_key in (("image", "Image"), ("user", "User")):
        value = body.get(compose_key)
        if value is not None:
            unit.put("Container", unit_key, [str(value)])
    return unit


def _converted_units(path: Path, containers: list[str]) -> dict[str, Unit]:
    units: dict[str, Unit] = {}
    for translation in compose.convert(path):
        if translation.container in units:
            raise errors.GuardenError(
                f"podlet produced two units for the service {translation.container!r} when it "
                f"translated {path}"
            )
        units[translation.container] = unitsource.loads(
            translation.text, path / f"{translation.container}.container"
        )
    for container in containers:
        if container not in units:
            raise errors.GuardenError(
                f"podlet translated {path} without producing a unit for the service "
                f"{container!r}, and the render would have no container to give it to",
                errors.HOST_NOT_AS_ASSUMED,
            )
    for container in units:
        units[container].path = path / f"{container}.container"
    return units


def _quadlet_source(directory: Path, known: set[str] | None = None) -> Source:
    shipped = sorted(directory.glob("*.pod"))
    if shipped:
        raise errors.GuardenError(
            f"the unit source {directory} ships the pod unit {shipped[0].name}, and the pod is "
            f"the renderer's: its name comes from the manifest's `[pod] name` and its members "
            f"from the containers this source declares, so a repository that could ship the "
            f"unit could put a container in a namespace it does not own"
        )
    files = sorted(directory.glob("*.container"))
    if not files:
        raise errors.GuardenError(f"the unit source {directory} has no .container unit in it")
    units: dict[str, Unit] = {}
    for path in files:
        unit = unitsource.parse(path)
        if not CONTAINER_NAME_RE.match(unit.stem()):
            raise errors.GuardenError(
                f"the unit source {path}: the container name {unit.stem()!r} is "
                f"not one alphanumerically-led word, and a name systemd would "
                f"expand as a variable would shift the generated unit's words"
            )
        units[unit.stem()] = unit
    mounts = {name: _mounts_of_unit(unit) for name, unit in units.items()}
    compose.check_siblings(
        {name: _unit_body(unit) for name, unit in units.items()}, directory, known
    )
    return Source(kind="quadlet", origin=directory, units=units, mounts=mounts)


def _unit_body(unit: Unit, domain: str = "") -> dict:
    """The unit's host-naming values in the vocabulary `check_siblings` reads.

    The refusal is one rule and must have one reader: spec 7.3 names the
    container, the sibling, the key and the value for "a unit source", and the
    keys a hand-written unit writes those facts in are `Environment=`, `Exec=`,
    `HealthCmd=` and `AddHost=` where a Compose file writes `environment`,
    `command`, `healthcheck` and `extra_hosts`. The values are mapped here
    rather than the check growing a second reader that could disagree with the
    first about what counts as dialling a host.

    `domain` is the render's own `${domain}` substitution (spec 4), and the
    values are substituted here before they are mapped: a value is not final
    until the marker is replaced, and the rule has to read what the unit will
    carry — `Environment=APP_HOST=${domain}` beside a `domain.container`
    renders `APP_HOST=<domain>`, the same dead dial as the literal form.
    `_quadlet_source` maps with the default (no domain) because the literal
    forms are refused there, before the host is asked anything; `build` passes
    the domain once the host has answered.
    """
    environment: dict[str, str] = {}
    for line in unit.get("Container", "Environment"):
        for assignment in _assignments(_substitute(line, domain)):
            key, separator, value = assignment.partition("=")
            if separator:
                environment[key] = value
    body: dict = {"environment": environment}
    command = unit.one("Container", "Exec")
    if command is not None:
        body["command"] = _substitute(command, domain)
    health = unit.one("Container", "HealthCmd")
    if health is not None:
        body["healthcheck"] = {"test": _substitute(health, domain)}
    hosts = [_substitute(host, domain) for host in unit.get("Container", "AddHost")]
    if hosts:
        body["extra_hosts"] = hosts
    return body


def _declared_names(unit: Unit, domain: str = "") -> set[str]:
    """Every variable a unit sets, a bare `Environment=NAME` included."""
    return {
        assignment.partition("=")[0]
        for line in unit.get("Container", "Environment")
        for assignment in _assignments(_substitute(line, domain))
    }


def _assignments(line: str) -> list[str]:
    """One `Environment=` value as systemd reads it: whitespace separates the
    assignments and a double-quoted stretch is ONE of them, quotes dropped
    because the check reads the values the container will see.

    Only double quotes group, because that is all systemd.syntax gives one —
    an apostrophe is a character like any other, which is why `shlex` is not
    the reader here (it would refuse `Environment=WHO=alice's` outright).
    """
    out: list[str] = []
    token = ""
    quoted = False
    for char in line:
        if char == '"':
            quoted = not quoted
            continue
        if char.isspace() and not quoted:
            if token:
                out.append(token)
                token = ""
            continue
        token += char
    if token:
        out.append(token)
    return out


def _mounts_of_unit(unit: Unit) -> list[Mount]:
    return [_quadlet_mount(value, unit) for value in unit.get("Container", "Volume")]


def _quadlet_mount(value: str, unit: Unit) -> Mount:
    parts = value.split(":")
    if len(parts) == 1:
        raise errors.GuardenError(
            f"the unit source {unit.path}: a mount of {value!r} has no source, so it names "
            f"no volume and no host path"
        )
    source, target = parts[0], parts[1]
    mode = parts[2] if len(parts) > 2 else ""
    if source.endswith(".volume"):
        source = source[: -len(".volume")]
    if source.startswith(("./", "../", "~")):
        raise errors.GuardenError(
            f"the unit source {unit.path}: Volume={value!r} names the relative host path "
            f"{source!r}, and a relative path resolves against whatever directory podman is "
            f"started in; use a declared volume, an absolute path under the service's own "
            f"volumes, or one the admin allowed in [mounts] allow"
        )
    source = _normalised_mount_source(source, unit, value)
    _refuse_mount_specifier(target, unit, value)
    _refuse_mount_specifier(mode, unit, value)
    _refuse_mount_options(
        [option for field in parts[2:] for option in field.split(",")], unit, value
    )
    kind = "bind" if source.startswith("/") else "volume"
    return Mount(kind=kind, source=source, target=target, mode=mode)


def _refuse_mount_options(options: list[str], unit: Unit, shown: str) -> None:
    bad = compose.mount_option_refusal(options)
    if bad is not None:
        raise errors.GuardenError(
            f"the unit source {unit.path}: the mount {shown!r} carries the mount "
            f"option {bad!r}, and a guarden service gets only ro, rw, z, Z, "
            f"noexec, nosuid, nodev"
        )


def _refuse_mount_specifier(value: str, unit: Unit, shown: str) -> None:
    if "%" in value or "$" in value:
        raise errors.GuardenError(
            f"the unit source {unit.path}: the mount {shown!r} carries a systemd "
            f"specifier or a variable in {value!r}, and a mount source, target "
            f"and options are checked as written: what systemd expands them to "
            f"is a host path this check never saw"
        )


def _normalised_mount_source(source: str, unit: Unit, value: str) -> str:
    _refuse_mount_specifier(source, unit, value)
    if ".." in PurePosixPath(source).parts:
        raise errors.GuardenError(
            f"the unit source {unit.path}: the mount {value!r} names the host path "
            f"{source!r} with a `..` component, and a mount source is refused rather "
            f"than resolved: name the declared volume, a path under it, or one the "
            f"admin allowed in [mounts] allow"
        )
    if source.startswith("/"):
        return posixpath.normpath(source)
    return source




CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*\Z")

EDGE_MODULE = ("gate-traefik", "traefik-production")
EDGE_ONLY_KEYS = ("GroupAdd", "Annotation")


def _is_edge_module_origin(origin: Path) -> bool:
    try:
        relative = origin.resolve().relative_to(paths.MODULES.resolve())
    except (OSError, ValueError):
        return False
    return relative.parts[:2] == EDGE_MODULE


def _refuse_caps_and_network(unit: Unit, container: str) -> None:
    for key in CONTAINER_CAPS:
        for value in unit.get("Container", key):
            raise errors.GuardenError(
                f"the unit source {unit.path}: the container {container!r} sets "
                f"{key}={value!r}, and {compose.CAP_OWNER}"
            )
    for keys, why in (
        (SERVICE_CAPS, compose.CAP_OWNER),
        (SERVICE_WEIGHTS, compose.WEIGHT_OWNER),
        (SERVICE_OOM, compose.OOM_OWNER),
    ):
        for key in keys:
            for value in unit.get("Service", key):
                raise errors.GuardenError(
                    f"the unit source {unit.path}: the container {container!r} sets "
                    f"{key}={value!r}, and {why}"
                )
    for value in unit.get("Container", "Network"):
        if not value.startswith(BACKEND):
            raise errors.GuardenError(
                f"the unit source {unit.path}: the container {container!r} asks for "
                f"Network={value!r}, and the only backend the renderer writes is "
                f"{BACKEND}, from the [network] table in {paths.GUARDEN_TOML}"
            )


def refuse_directives(source: Source) -> None:
    """The allowlist, on a hand-written unit, named as it was written.

    **An allowlist, not a longer denylist.** What a repository may write in
    each section is `ALLOWED_QUADLET_KEYS`, measured from the units this
    repository ships; every other key or section is
    refused in one line naming the file, the section and the key. The keys
    guarden owns (`OWNED_KEYS`) stay in the tables because a source carrying
    them renders with the host's values instead — they are dropped, never
    carried — and the renderer's own lines are added after this runs, so
    guarden's output is not subject to its own input rule.

    These are guardrails against accidents and not a boundary against a hostile
    repository: the repository's code runs as the service user, which can write
    files in its own home. What actually holds is the per-service uid and the
    `0700` on its tree.

    **A resource cap or a weight is refused here as well as in the Compose
    vocabulary** (spec 4's one statement, ticket 350), which is why
    `CONTAINER_CAPS` and `SERVICE_CAPS` are checked before the allowlist, with
    their owner's message, beside it:
    `[Container] Memory=` and `[Service] MemoryMax=` state the same thing as
    `mem_limit:` and `deploy.resources.limits.memory:`, and a rule that held
    only one vocabulary would be a rule the repository states in the other.

    **The admin's drop-in is not refused, and the ORDER is load-bearing.**
    `_dropins` merges `/etc/containers/systemd/users/<uid>/<unit>.container.d/`
    into the unit *after* this runs, and on the copy, so a `[Service]
    MemoryMax=` there reaches the generated unit — that drop-in is the only way
    an operator grants a cap (spec 6.3). This function reads the repository's
    own source and nothing else; a refusal that walked the drop-in too would
    take away the answer it points at.

    **A translated Compose file is refused here too.** The converter's output
    is untrusted input (spec 4): a newline in a Compose string that podlet
    emits unescaped arrives as extra quadlet lines, and only this check
    stands between that file and the generator. The owned keys are skipped
    because the opinionated pass drops or replaces them anyway, and everything
    else outside the tables is refused naming the Compose file and the key.
    The caps and the `Network=` backend keep their quadlet-only messages,
    because a translated unit states neither in its own vocabulary.

    **`GroupAdd=` and `Annotation=` are the shipped edge module's alone.**
    The edge is the one unit that carries `GroupAdd=keep-groups`, because it
    alone reads a directory its uid does not own. The exception is decided
    by where the source came from — under the installed modules tree, in
    the edge module's own directory — never by a service name a repository
    could choose for itself.
    """
    for container in source.containers():
        unit = source.units[container]
        if source.kind == "quadlet":
            _refuse_caps_and_network(unit, container)
        for value in unit.get("Container", "ContainerName"):
            if not CONTAINER_NAME_RE.match(value.strip()):
                raise errors.GuardenError(
                    f"the unit source {unit.path}: the container {container!r} sets "
                    f"[Container] ContainerName={value!r}, and a container name is "
                    f"one alphanumerically-led word"
                )
        for section in unit.order:
            allowed = ALLOWED_QUADLET_KEYS.get(section)
            if allowed is None:
                keys = unit.keys(section)
                named = f"{keys[0]}=" if keys else ""
                raise errors.GuardenError(
                    f"the unit source {unit.path}: the container {container!r} sets "
                    f"[{section}] {named}and a guarden service does not get a "
                    f"[{section}] table in a unit source"
                )
            for key in unit.keys(section):
                if key in allowed:
                    continue
                if key in EDGE_ONLY_KEYS and _is_edge_module_origin(source.origin):
                    continue
                if source.kind == "compose" and key in OWNED_KEYS:
                    continue
                value = unit.one(section, key) or ""
                raise errors.GuardenError(
                    f"the unit source {unit.path}: the container {container!r} sets "
                    f"[{section}] {key}={value!r}, and a guarden service does not get it"
                )


def check_exec(unit: unitsource.Unit, origin: str) -> None:
    """Refuse a `.container` that sets `Exec=` more than once.

    **Quadlet keeps only the last `Exec=` line.** The accumulating form has never
    been implemented upstream — podman#24901 is an open feature request for it —
    so several lines collapse to one in silence: the container starts on fewer
    arguments than the source asked for and looks misconfigured.

    **One line carrying a space-separated list is the supported form, and this
    does not refuse it.** The generator splits an unquoted value on whitespace and
    the process receives one argv token per argument; measured by running the
    generator by hand on both shapes. An earlier version of this check refused that
    shape too, from a reading of `\\x20` that mistook systemd's *quoting* marker for
    an inability to split, and it would have refused every working unit here.

    What the emitter must not do is quote the value: `format_line` emits `Exec=`
    unquoted for this reason, because a quoted list arrives as ONE token that the
    process discards whole.
    """
    values = unit.get("Container", "Exec")
    if len(values) > 1:
        raise errors.GuardenError(
            f"{origin} sets `Exec=` {len(values)} times, and quadlet keeps only the "
            f"last one (podman#24901): the container would run on fewer arguments "
            f"than this file asks for, without a word. Put the arguments on one "
            f"line, space-separated."
        )


def check_containers(document: manifest_mod.Manifest, source: Source) -> None:
    """`routes:`, `ports:`, `siblings:` and `widgets:` name a container the unit
    source defines. Both sides are input, so this is exit `2` naming the manifest
    and the key (spec 1.2)."""
    defined = source.containers()
    for block, entries in (
        ("routes", [(route.container, "routes") for route in document.routes]),
        ("ports", [(entry.container, "ports") for entry in document.ports]),
        ("build", [(entry.container, "build") for entry in document.build]),
        ("siblings", [(entry.container, "siblings") for entry in document.siblings]),
        ("widgets", [(widget.container, "widgets") for widget in document.widgets]),
    ):
        for container, _ in entries:
            if container not in source.units:
                raise errors.GuardenError(
                    f"the manifest {document.source}: the {block} entry names the container "
                    f"{container!r}, and the unit source {source.origin} defines "
                    f"{', '.join(defined)}"
                )
    for entry in document.build:
        unit = source.units.get(entry.container)
        declared = unit.one("Container", "Image") if unit is not None else None
        if declared and declared.strip() != entry.image:
            raise errors.GuardenError(
                f"the manifest {document.source}: the build entry for {entry.container!r} "
                f"tags {entry.image!r}, and its unit declares Image={declared.strip()!r}; "
                f"the two halves of one image must agree"
            )
    _check_siblings(document, source)


def _check_siblings(document: manifest_mod.Manifest, source: Source) -> None:
    """A sibling named twice, or colliding on its variable, is refused.

    **Two entries naming one container are refused**, because the generated
    variables would collide — `API_HOST` and `API_PORT` would be written twice
    with two different ports, and the second would silently win.

    **Two containers whose names give the same variable are refused**, and this
    is not the same check: `my-api` and `my_api` are two containers and one
    variable, because a variable name cannot carry a dash. The environment file
    would carry `MY_API_HOST` twice, and the second row would win — a silent
    failure with no diagnostic anywhere.

    **A container declaring itself is not refused**, because it is not a
    self-reference: the block names the containers of this source that OTHER
    containers may dial, and a container that is both the dialer and the dialled
    is a fact about the topology, not a copy-paste. The value that names a
    container's OWN name is the copy-paste, and the sibling rule is where that
    is caught.
    """
    seen: dict[str, int] = {}
    variables: dict[str, str] = {}
    for sibling in document.siblings:
        if sibling.container in seen:
            raise errors.GuardenError(
                f"the manifest {document.source}: the siblings entry for the container "
                f"{sibling.container!r} is declared twice, and the generated variables "
                f"would be written twice with two different ports"
            )
        seen[sibling.container] = sibling.port
        variable = sibling.variable
        for other, other_variable in variables.items():
            if other_variable != variable:
                continue
            raise errors.GuardenError(
                f"the manifest {document.source}: the containers {other!r} and "
                f"{sibling.container!r} both give the variable {variable}, because a "
                f"variable name cannot carry a dash; the environment file would carry "
                f"{variable}_HOST twice and the second row would win"
            )
        variables[sibling.container] = variable


def check_volumes(document: manifest_mod.Manifest, source: Source) -> list[Mount]:
    """The mounts, the declared volumes, and the two ways they can disagree.

    **A mounted named volume in neither `state:` nor `bulk:` is refused, naming
    the volume.** It would land in the service's rootless image store, where
    nothing snapshots it, nothing lists it, and removing the service discards it.
    The manifest is not allowed to make that mistake, and it is the single most
    expensive one available.

    The other direction is refused too: a volume the manifest declares and the
    unit source does not mount is a declaration that does nothing, and a subvolume
    nobody mounts is not what the manifest said.
    """
    declared = dict(document.volumes())
    for container in source.containers():
        for mount in source.mounts.get(container, []):
            if mount.is_path or mount.source in declared:
                continue
            raise errors.GuardenError(
                f"the unit source {source.origin}: the container {container!r} mounts the named "
                f"volume {mount.source!r}, which the manifest {document.source} declares in "
                f"neither `state:` nor `bulk:`; an undeclared volume lands in the service's "
                f"image store, where nothing snapshots it, nothing lists it, and removing the "
                f"service discards it"
            )
    mounted = {
        mount.source
        for container in source.containers()
        for mount in source.mounts.get(container, [])
        if not mount.is_path
    }
    for name in sorted(set(declared) - mounted):
        raise errors.GuardenError(
            f"the manifest {document.source} declares the volume {name!r}, and the unit source "
            f"{source.origin} does not mount it"
        )
    return [mount for container in source.containers() for mount in source.mounts[container]]


def check_mount_paths(
    mounts: list[Mount],
    source: Source,
    context: Context | None,
    document: manifest_mod.Manifest | None = None,
) -> None:
    """A host-path bind outside the declared binds is refused, naming the path.

    The declared binds are a declared volume's own mount source exactly —
    a path below it may be a link the container made, and podman follows
    it — a `config_files:` target's directory in the service home (or the
    file itself), `/etc/guarden`, and the admin's `[mounts] allow`, whose
    entries grant the path and what is below it. The service's whole tree
    and its home are not declared binds: a container that could bind
    either could rewrite the units root later reads.

    A repository cannot widen its own mounts: `overrides.toml` is root-owned and
    outside the service's tree, and an entry in `[mounts] allow` is a grant in the
    same sense a port is.

    `check` has no service, so it cannot narrow a bind to this service's
    tree; it holds the same shapes against any service's tree, which is
    what `render` then narrows (spec 6.3).
    """
    where = paths.overrides(context.service) if context else "the root-owned overrides.toml"
    for mount in mounts:
        if not mount.is_path:
            continue
        if _under(mount.source, ALLOWED_ROOT):
            continue
        if context is not None:
            exact = [
                str(context.volume_path(kind, name))
                for name, kind in _declared_volumes(document)
            ]
            if any(
                posixpath.normpath(mount.source) == posixpath.normpath(root)
                for root in exact
            ):
                continue
            roots = list(context.granted.mounts) + _config_roots(document, context)
            if any(_under(mount.source, root) for root in roots if root):
                continue
        elif document is not None and _declared_shape(mount.source, document):
            continue
        raise errors.GuardenError(
            f"the unit source {source.origin}: a container mounts the host path "
            f"{mount.source!r}, which is not the service's own volume, is not {ALLOWED_ROOT}, "
            f"and is not in [mounts] allow in {where}"
        )


def _declared_volumes(document: manifest_mod.Manifest | None) -> list[tuple[str, str]]:
    return document.volumes() if document is not None else []


def _config_roots(document: manifest_mod.Manifest | None, context: Context) -> list[str]:
    if document is None:
        return []
    home = (
        paths.instance_home(context.service, context.instance)
        if context.instance
        else paths.service_home(context.service)
    )
    roots: list[str] = []
    for entry in document.config_files:
        target = PurePosixPath(posixpath.normpath(entry.target))
        roots.append(str(home.joinpath(*target.parts[1:])))
        parent = target.parent
        if str(parent) != "/":
            roots.append(str(home.joinpath(*parent.parts[1:])))
    return roots


def _declared_shape(source: str, document: manifest_mod.Manifest) -> bool:
    normalised = posixpath.normpath(source)
    try:
        relative = Path(normalised).relative_to(paths.SERVICES)
    except ValueError:
        return False
    parts = relative.parts
    if len(parts) < 2:
        return False
    rest = parts[1:]
    if rest[:1] == ("instances",) and len(rest) >= 3:
        rest = rest[2:]
    state = {name for name, kind in document.volumes() if kind == "state"}
    bulk = {name for name, kind in document.volumes() if kind == "bulk"}
    if len(rest) == 3 and rest[0] == "state" and rest[1] in state and rest[2] == "data":
        return True
    if len(rest) == 2 and rest[0] == "bulk" and rest[1] in bulk:
        return True
    return _config_shape(normalised, document)


def _config_shape(source: str, document: manifest_mod.Manifest) -> bool:
    normalised = posixpath.normpath(source)
    try:
        relative = Path(normalised).relative_to(paths.SERVICES)
    except ValueError:
        return False
    parts = relative.parts
    if len(parts) < 3 or parts[1] != "home":
        return False
    home_rest = parts[2:]
    shapes: list[tuple[str, ...]] = []
    for entry in document.config_files:
        target = PurePosixPath(posixpath.normpath(entry.target))
        shapes.append(target.parts[1:])
        if str(target.parent) != "/":
            shapes.append(target.parent.parts[1:])
    for shape in shapes:
        if home_rest[: len(shape)] == shape:
            return True
        if len(home_rest) >= 2 and home_rest[1 : 1 + len(shape)] == shape:
            return True
    return False


def _is_config_bind(
    source: str, document: manifest_mod.Manifest, context: Context | None
) -> bool:
    if not document.config_files:
        return False
    if context is not None:
        return any(
            _under(source, root) for root in _config_roots(document, context)
        )
    return _config_shape(source, document)


def _under(path: str, root: str) -> bool:
    if not root:
        return False
    normalised = posixpath.normpath(path)
    base = posixpath.normpath(root)
    return normalised == base or normalised.startswith(base.rstrip("/") + "/")




def check_edges(document: manifest_mod.Manifest, context: Context) -> None:
    """`needs:` against the **registry**, and `provides:` kind to kind.

    The provider's `provides:` is read from its registry rather than from its
    manifest, because the provider's tree is `0700` to the provider and `loom`
    runs as `guarden`: the registry is the only copy of it a consumer can read.
    That is also why there is one exit code for a disagreement rather than two —
    a provider with no registry entry and a provider whose kinds do not include
    the consumer's `as:` are both answers that came from the host, and both are
    exit `1` naming both services and both kinds.
    """
    for edge in document.needs:
        concrete = context.provider(edge)
        if concrete == context.service:
            raise errors.GuardenError(
                f"the manifest {document.source} needs {edge.declared}, which resolves to "
                f"{concrete!r} — the service that declared it: a self-edge has no consumer "
                f"and is nearly always a copy-paste"
            )
        if edge.tunnelled:
            continue
        provider = registry.load(concrete)
        if provider is None:
            raise errors.GuardenError(
                f"{context.service} needs {edge.declared} as {edge.prefix!r}, and there is "
                f"no registry entry for {concrete}; a service that does not exist yet is "
                f"created by a later deploy, and one that never is names a service this host "
                f"has never heard of",
                errors.HOST_NOT_AS_ASSUMED,
            )
        kind = "http" if edge.app is not None else edge.prefix
        if kind not in provider.provides:
            raise errors.GuardenError(
                f"{context.service} needs {edge.declared} as {edge.prefix!r}, and "
                f"{concrete} offers {', '.join(provider.provides) or 'nothing'}: the "
                f"consumer wants the kind {kind!r} and the provider does not list it",
                errors.HOST_NOT_AS_ASSUMED,
            )


def edge_publications(
    document: manifest_mod.Manifest, context: Context
) -> list[tuple[str, str, int]]:
    """`<AS>_PORT` for every edge, from the consumer's own registry.

    A publication is an allocation, so it is in the registry and not in either
    manifest: the consumer's tree is the only one `loom` can read, and the
    mutator records the edge's publications when it installs the edge. An edge
    with no allocated publication is exit `1` — the host has not been asked yet —
    rather than a loopback port the renderer invented.

    Each row is `(logical, concrete, port)`: the logical name the manifest wrote,
    the concrete provider name the host resolved it to, and the publication. The
    caller uses the concrete name for `AddHost=` and the environment file's
    `_HOST`, and the logical name to match the row back to its `needs:` entry.

    **The lookup falls back to the old two-part key.** A registry written by an
    earlier guarden carries only `provider:port`, and the three-part key
    `provider:port:as` was introduced to disambiguate two edges on one provider
    and port. The old key is still read so that an upgrade does not break existing
    edges — the `as:` prefix is unique per manifest, so the three-part key
    cannot collide with the old one.

    **And a pin written after the install does not orphan the allocation.** The
    record's key names the provider **the mutator resolved when it wrote it**
    (`edges.record` keys it by `resolve_name`), while this lookup resolves
    again — so `[edge_overrides]` moving the resolution leaves the only
    allocation the box has under the old name, and reading only today's key
    would answer "never installed" for an edge that was. `_recorded` reads the
    resolved keys first and then any entry carrying this edge's `port` and
    `as`, which is this `needs:` entry's record under whatever provider name it
    was written and nothing else's. What it never does is invent a port: a
    record with no allocation is still exit `1`.
    """
    out: list[tuple[str, str, int]] = []
    for edge in document.needs:
        if edge.tunnelled:
            continue
        concrete = context.provider(edge)
        stored = _recorded(context.record, concrete, edge)
        numbers = [
            value for value in (stored.get("publications") or [])
            if isinstance(value, int) and not isinstance(value, bool)
        ]
        if not numbers:
            raise errors.GuardenError(
                f"{context.service} needs {edge.declared} on port {edge.port}, which "
                f"resolves to {concrete!r}, and that provider's registry entry names no "
                f"allocated publication for the edge; the mutator allocates one when it "
                f"installs the edge, and the renderer does not guess a loopback port",
                errors.HOST_NOT_AS_ASSUMED,
            )
        out.append((edge.logical, concrete, min(numbers)))
    return out


def _recorded(record, concrete: str, edge) -> dict:
    """The registry entry the mutator wrote for this `needs:` entry.

    The resolved name's own keys come first — the three-part key, then the old
    two-part one — so a record written under today's resolution is what answers,
    and only an edge whose resolution has moved since the install falls through
    to the entries keyed by another provider name.
    """
    keys = [
        edges.edge_key(concrete, edge.port, edge.prefix),
        edges.edge_key(concrete, edge.port, ""),
    ]
    keys += [
        key
        for key in sorted(record.edges)
        if key not in keys and _is_this_edge(record.edges.get(key), edge)
    ]
    for key in keys:
        stored = record.edges.get(key) or {}
        if stored.get("publications"):
            return stored
    return record.edges.get(keys[0]) or {}


def tunnel_hosts(
    document: manifest_mod.Manifest, context: Context
) -> list[tuple[manifest_mod.Edge, str]]:
    """`<AS>_HOST` for every `via: tunnel` edge, from the consumer's own registry.

    The hostname was the **manifest's** — the producer is another host's service,
    so nothing here can derive it — and the mutator recorded it when it installed
    the edge. The record is the authority (spec 3.4) and the render reads it, for
    the same reason it reads a publication rather than deriving one: a value with
    one holder is a value with one answer.

    A tunnel edge with no recorded hostname is exit `1` — the host has not been
    asked yet — rather than a name the renderer invented and nobody else holds.
    """
    out: list[tuple[manifest_mod.Edge, str]] = []
    for edge in document.needs:
        if not edge.tunnelled:
            continue
        concrete = context.provider(edge)
        stored = _recorded(context.record, concrete, edge)
        hostname = stored.get("hostname")
        if not isinstance(hostname, str) or not hostname:
            raise errors.GuardenError(
                f"{context.service} needs {edge.declared} as {edge.prefix!r} over the "
                f"tunnel, and its registry entry names no hostname for the edge; the "
                f"mutator records the route hostname the entry states when it installs "
                f"the edge, and the renderer does not invent one",
                errors.HOST_NOT_AS_ASSUMED,
            )
        out.append((edge, hostname))
    return out


def _is_this_edge(stored, edge) -> bool:
    """Whether a registry entry is this `needs:` entry under some provider name.

    `as:` is unique per manifest and the port is the one the entry declares, so
    the pair names one `needs:` entry and no other.
    """
    return (
        isinstance(stored, dict)
        and stored.get("port") == edge.port
        and stored.get("as") == edge.prefix
    )


def check_ingress(document: manifest_mod.Manifest, context: Context) -> str:
    """The alias, and only where it is needed.

    `AddHost=<name>:<alias>` is the whole of the name resolution there is, so a
    service that needs a name and an empty `ingress.alias` would render host
    entries that resolve to nothing. Empty is what the key is until `soil
    install` derives it from the pinned `-g`, so this is exit `1` — the host is
    not in the state the render assumed. A service that needs no name is not
    refused for a missing alias.

    **A service with a `siblings:` entry needs a name** — the sibling's own —
    so the alias is required for it too. A `via: tunnel` edge needs
    none: the name it dials is in public DNS.
    """
    local = any(not edge.tunnelled for edge in document.needs)
    if not local and not document.siblings and not routed_names(context.service):
        return context.config.alias
    if not context.config.alias:
        raise errors.GuardenError(
            f"{context.config.path}: ingress.alias is empty and {context.service} renders host "
            f"entries, so every rendered AddHost= would resolve to nothing; `soil install` "
            f"derives the alias from the pinned -g and writes it there.",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return context.config.alias


def is_edge(service: str) -> bool:
    """Whether an enabled module installed this service as the edge."""
    found = modules_mod.edge_services(config_mod.load().modules)
    return any(entry.name == service for _, entry in found)


def routed_names(service: str) -> list[str]:
    """Every service this render's consumer may have to name: the routed ones.

    The edge resolves the service name of every route it proxies, so those names
    go into the **edge's** own units as `AddHost=` entries pointing at the alias.
    Without them the edge cannot resolve its own configuration, which is a 502
    on every route and the first thing to check when one appears.
    """
    if service is None or not is_edge(service):
        return []
    out = []
    for name in registry.names():
        record = registry.load(name)
        if record is not None and record.route_hosts and record.service != service:
            out.append(record.service)
    return sorted(out)


def ingress_ports(service: str) -> list[str]:
    """Every loopback `PublishPort` the edge's declared ingress binds on.

    `127.0.0.1:<publication>:<container port>` per declared ingress entry, and
    the renderer owns the whole set like every other port: the module's file is
    guarden's own and the allocation is the registry's, and nothing else may
    write a `PublishPort` line. `/udp` rides on the line because a forwarded udp
    port is a different protocol from the same number over tcp.

    The API publication rides here too, on the entrypoint the edge's own source
    serves it from: it is a control surface rather than ingress, so it is never
    forwarded, but a publication nothing binds is a port the firewall admits and
    nothing answers.
    """
    record = registry.load(service) if service else None
    if record is None or not is_edge(service):
        return []
    out: list[str] = []
    for module, entry in modules_mod.edge_services(config_mod.load().modules):
        if entry.name != service:
            continue
        source = modules_mod.source_of(module.name, entry.name)
        for endpoint, port, protocol in module.ingress_for(service):
            publication = record.publication.get(endpoint)
            if publication is None:
                continue
            suffix = "/udp" if protocol == "udp" else ""
            out.append(f"{LOOPBACK}:{publication}:{port}{suffix}")
        for endpoint, _port, _protocol in module.tcp_ingress_for(service):
            publication = record.publication.get(endpoint)
            if publication is None:
                sys.stderr.write(
                    errors.warn(
                        f"{service}: the TCP slot {endpoint!r} has no allocated publication, "
                        f"so nothing binds it; re-add the edge module"
                    )
                    + "\n"
                )
                continue
            found = edgeconf.of_source(source, entry.name)
            declared = found.get(endpoint)
            if declared is None or not declared.port:
                sys.stderr.write(
                    errors.warn(
                        f"{service}: the TCP slot {endpoint!r} is not declared by the shipped "
                        f"unit source, so nothing binds it"
                    )
                    + "\n"
                )
                continue
            out.append(f"{LOOPBACK}:{publication}:{declared.port}")
        if entry.api:
            publication = record.publication.get(publications_mod.API)
            port = edgeconf.api_port(
                edgeconf.of_source(source, entry.name),
                entry.name,
            )
            if publication is not None and port:
                out.append(f"{LOOPBACK}:{publication}:{port}")
        for endpoint in (entry.tunnel_entrypoint, entry.tunnel_tls_entrypoint):
            if not endpoint:
                continue
            found = edgeconf.of_source(source, entry.name)
            publication = record.publication.get(endpoint)
            ep = found.get(endpoint)
            port = ep.port if ep is not None else 0
            if publication is not None and port:
                out.append(f"{LOOPBACK}:{publication}:{port}")
    return out




def check_publish_ports(lines: list[str]) -> None:
    """Refuse a `PublishPort` set that names one host port twice on one protocol.

    A publication names a **host-side** socket. `pasta` has one listener per
    protocol, `--tcp-ports` and `--udp-ports`, so the same host port on both
    protocols is a **valid** request -- verified, with the edge's own list of four
    publishes including `443` and `443/udp` on one host port, which starts and
    serves. What pasta cannot do is bind the *same* host port twice *on one
    protocol*, and that is what this refuses.

    **Measured, after I got it wrong.** I first believed a host port could not be
    published for both protocols, from `Listen failed for HOST TCP port
    127.0.0.1/20002: Address already in use`. That error was from a *reproduction*
    in which the second publish had lost its `/udp` suffix, not from guarden's
    output. Keying this on (host, protocol) rather than on host alone is the whole
    difference between refusing a working configuration and catching a real one.
    """
    seen: dict[str, str] = {}
    for line in lines:
        parts = line.split(":")
        if len(parts) < 3:
            continue
        host = ":".join(parts[:2])
        protocol = "udp" if parts[-1].endswith("/udp") else "tcp"
        previous = seen.get(f"{host}/{protocol}")
        if previous is not None:
            raise errors.GuardenError(
                f"{host} is published twice over {protocol} ({previous} and "
                f"{line}), and pasta binds one listener per protocol per port: "
                f"the pod would not start. Publishing one host port on both "
                f"tcp and udp is fine; publishing it twice on one protocol is not.",
                errors.REJECTED_INPUT,
            )
        seen[f"{host}/{protocol}"] = line


def build(
    directory: Path, document: manifest_mod.Manifest, source: Source, context: Context | None
) -> Plan:
    """The whole render, in memory."""
    plan = Plan(warnings=list(source.warnings))
    refuse_directives(source)
    check_containers(document, source)
    if context is not None and context.tree:
        _name_built_images(directory, document, source, context, context.tree)
    for container, unit in source.units.items():
        check_exec(unit, f"{source.origin}: {container}")
    mounts = check_volumes(document, source)
    check_mount_paths(mounts, source, context, document)
    if source.kind == "compose":
        translated = [
            mount
            for unit in source.units.values()
            for mount in _mounts_of_unit(unit)
        ]
        check_mount_paths(translated, source, context, document)

    edge_ports: list[tuple[str, str, int]] = []
    routed: list[str] = []
    sibling_ports: list[tuple[str, str, int]] = []
    tunnelled: list[tuple[manifest_mod.Edge, str]] = []
    if context is not None:
        check_edges(document, context)
        check_ingress(document, context)
        edge_ports = edge_publications(document, context)
        tunnelled = tunnel_hosts(document, context)
        routed = routed_names(context.service)
        sibling_ports = sibling_publications(document, context, source)

    schema = secretschema.read(directory / document.schema if document.schema else ABSENT)
    check_env_keys(document, schema, context)
    plan.warnings.extend(_image_warnings(source, context))
    domain = context.config.domain if context else ""
    edges.check_urls(
        document,
        {key.name for key in schema.keys},
        {name: _declared_names(unit, domain) for name, unit in source.units.items()},
    )
    containers = source.containers()
    if not containers:
        raise errors.GuardenError(
            f"the unit source {source.origin} declares no container, and a pod with no "
            f"container is not a namespace anything runs in",
            errors.REJECTED_INPUT,
        )
    hosts: list[str] = []
    if context is not None:
        hosts = [concrete for _, concrete, _ in sorted(edge_ports)]
        for host in [host for _, host, _ in sibling_ports] + list(routed):
            if host not in hosts:
                hosts.append(host)
    pod = pod_name(document, context, directory)
    instance = context.instance if context is not None else None
    pod_entry = units.entry_stem(pod, instance)
    podman_name = f"{pod}-{instance.encode().hex()}" if instance else pod
    pin = _pod_pin(context, source)
    dropins = _dropins(context, source)
    pod_dropin = _pod_dropin(context, pod_entry)
    ports = _publications(document, context)
    if context is not None:
        compose.check_siblings(
            {name: _unit_body(unit, domain) for name, unit in source.units.items()},
            source.origin,
            _known_siblings(document),
        )

    for container in source.containers():
        plan.add(
            f"units/{container}.container",
            _container_unit(
                document=document,
                source=source,
                container=container,
                context=context,
                merged=dropins.get(container),
                edge_ports=edge_ports,
                schema=schema,
                domain=domain,
                siblings=[name for name, _, _ in sibling_ports],
                pod=pod_entry,
                tunnelled=tunnelled,
            ),
        )
    plan.add(
        f"units/{pod}.pod",
        _pod_unit(source, context, pod, podman_name, ports, hosts, pod_dropin, domain),
    )
    service = context.service if context is not None else ""
    for name, text in _module_user_units(directory, source, domain, service):
        plan.add(f"systemd/{name}", text)
    if pin is not None:
        plan.add(
            f"admin/{pod}.pod.d/{paths.KEEPID_DROPIN}",
            pin_dropin(context.service if context else "", pin),
        )

    if (edge_ports or sibling_ports or tunnelled) and context is not None:
        plan.add(
            f"units/{ENV_FILE}",
            _environment_file(
                document, edge_ports, context.service, sibling_ports, tunnelled
            ),
        )
    plan.add("shared/routes.toml", _routes(document, context, ports))
    plan.add("shared/schema.toml", _schema_slice(document, schema, context))
    plan.add("shared/widgets.toml", _widget_slice(document, source, context))
    for widget in document.widgets:
        plan.add(f"shared/widgets/{Path(widget.file).name}", _widget_file(directory, widget.file))
    for relative, text in _config_files(
        directory, document, _edge_rows(document, edge_ports), context
    ):
        plan.add(relative, text)
    return plan


def _name_built_images(
    directory: Path, document: manifest_mod.Manifest, source: Source, context: Context, tree: str
) -> None:
    built = images.built(directory, document, context.service)
    for container, unit in source.units.items():
        image = _unit_image(source, container, context)
        if images.full(image) in built:
            unit.put(
                "Container", "Image", [images.deploy_tag(image, context.instance, tree)]
            )


def pin_dropin(service: str, pin: str) -> str:
    return render_template("quadlet-keepid-dropin.j2", service=service, owner=pin)


def _module_user_units(
    directory: Path, source: Source, domain: str, service: str
) -> list[tuple[str, str]]:
    if (
        source.kind != "quadlet"
        or not service
        or not units._module_source(directory, service)
    ):
        return []
    out: list[tuple[str, str]] = []
    for path in sorted(source.origin.iterdir()):
        if not path.is_file() or path.suffix not in (".path", ".service"):
            continue
        out.append((path.name, _substitute(path.read_text(encoding="utf-8"), domain)))
    return out


def _dropins(context: Context | None, source: Source) -> dict[str, Unit]:
    """The admin's drop-in, merged into the source before generation (spec 6.3).

    `/etc/containers/systemd/users/<uid>/<unit>.container.d/` is the injection
    point, and it is searched *after* the home's own directory precisely so that a
    regenerated unit does not clobber it — which is only true if the renderer
    reads it and puts it back. A drop-in's `[Service]` keys land in the generated
    scope, because quadlet's own `[Container]` table has only `Memory=` and the
    systemd keys are the only way to express a soft and a hard limit together.

    **Guarden's own file is NOT merged, and the base unit carries no
    `UserNS=` line**. Merging it would put the pin into the base
    unit, and the base unit would then carry the line twice over — once from
    the admin merge and once from the drop-in the generator reads — which is
    the two-writers-one-key shape the whole drop-in model exists to avoid.
    The pin's own file is written by the mutator, into the same directory, and
    read by the generator; the renderer's business with it ends here, where it
    is named and skipped.

    The skip is by NAME and not by content: the file is identified by the name
    the mutator writes it under, so a hand-written drop-in that happens to
    carry a `UserNS=` line is refused by the base unit's own filter instead
    (the `UserNS` entry in `OWNED_KEYS`).

    **This directory is the only path to the admin's own configuration**.
    There is no staging copy of it anywhere: guarden never
    stages the admin's file and never copies it in, so what the admin writes
    here is what the generator reads, and what this merge reads.
    """
    out: dict[str, Unit] = {}
    if context is None or not context.record.uid:
        return out
    for container in source.containers():
        directory = paths.ADMIN_UNITS / str(context.record.uid) / f"{container}.container.d"
        if not directory.is_dir():
            continue
        merged = _merged(source.units[container])
        for path in sorted(directory.glob("*.conf")):
            if path.name == paths.KEEPID_DROPIN:
                continue
            dropin = unitsource.parse(path)
            for section in dropin.order:
                for key, values in dropin.sections[section].items():
                    merged.put(section, key, values)
        out[container] = merged
    return out


def _merged(unit: Unit) -> Unit:
    merged = Unit(path=unit.path)
    for section in unit.order:
        for key, values in unit.sections[section].items():
            merged.put(section, key, values)
    return merged


def _publications(
    document: manifest_mod.Manifest, context: Context | None
) -> dict[str, tuple[int, int]]:
    """The rendered publication set: container -> (publication, container port).

    **The renderer owns the published-port set completely.** Every `PublishPort`
    in the unit source was removed before this ran, and the whole set comes from
    the allocations and the grants: a `ports:` entry in a Compose file would
    otherwise become a `PublishPort=` line verbatim, and the grant ceiling would
    be advisory.

    Every one is a **loopback** publication, written `PublishPort=<address>:<pub>:<port>`.
    A granted public port never appears here at all — it becomes a `PREROUTING`
    DNAT onto one of these, written by the mutator into `50-services.conf` — so
    nothing in a rendered unit binds a non-loopback address (spec 7.5).
    """
    wanted: dict[str, int] = {}
    for route in document.routes:
        wanted.setdefault(route.container, route.port)
    for entry in document.ports:
        wanted.setdefault(entry.container, entry.port)
    for entry in document.siblings:
        wanted.setdefault(entry.container, entry.port)
    out: dict[str, tuple[int, int]] = {}
    if context is None:
        return out
    allocated = context.publications()
    for container, port in sorted(wanted.items()):
        publication = allocated.get(container)
        if publication is None:
            raise errors.GuardenError(
                f"{context.service} names the container {container!r} in its routes or its "
                f"ports, and its registry entry allocates no publication for it; a grant is a "
                f"translation to a publication, so there is nothing to translate to",
                errors.HOST_NOT_AS_ASSUMED,
            )
        out[container] = (publication, port)
    return out


def _pod_pin(context: Context | None, source: Source) -> str | None:
    """The pod's one pin, or `None`; a source's own `User=` is refused under it."""
    if context is None:
        return None
    pin = pin_of(
        [
            (container, image, context.record.answer_for(container, image))
            for container in source.containers()
            for image in [_unit_image(source, container, context)]
        ]
    )
    if pin is None:
        return None
    for container in source.containers():
        refuse_pinned_user(
            source.units[container],
            pin,
            f"the unit source {source.origin}: the container {container!r}",
        )
    return pin


def _pod_dropin(context: Context | None, pod_entry: str) -> Unit | None:
    """The admin's drop-in on the pod unit, merged before generation."""
    if context is None or not context.record.uid:
        return None
    directory = paths.admin_pod_dropin_dir(context.record.uid, pod_entry)
    if not directory.is_dir():
        return None
    merged = Unit(path=directory)
    for path in sorted(directory.glob("*.conf")):
        if path.name == paths.KEEPID_DROPIN:
            continue
        dropin = unitsource.parse(path)
        for section in dropin.order:
            for key, values in dropin.sections[section].items():
                merged.put(section, key, values)
    return merged


def _pod_unit(
    source: Source,
    context: Context | None,
    pod: str,
    podman_name: str,
    ports: dict[str, tuple[int, int]],
    hosts: list[str],
    merged: Unit | None,
    domain: str,
) -> str:
    """The `.pod` unit: the host's backend, the whole published set, and the admin's keys.

    The pod outlives its last container: podman stops it otherwise, and systemd then takes
    the container's unit down with it instead of restarting it.
    """
    service = context.service if context else ""
    unit = merged if merged is not None else Unit(path=source.origin)
    unit_keys = _lines(unit, "Unit", domain, drop=("Description",))
    description = (unit.one("Unit", "Description") or "").strip() or f"{service} pod".strip()
    unit_keys.insert(0, f"Description={description}")
    pod_keys = ["ExitPolicy=continue"]
    if pod != podman_name:
        pod_keys.append(f"PodName={podman_name}")
        # The podman name carries the instance ref in hex and can exceed the
        # kernel's 64-byte hostname limit; the kernel-visible name stays short.
        pod_keys.append(f"HostName={pod}")
    if context is not None:
        pod_keys.append(f"Network={context.config.network}")
        pod_keys.extend(f"AddHost={name}:{context.config.alias}" for name in hosts)
    pod_keys.extend(
        _lines(
            unit,
            "Pod",
            domain,
            drop=("Network", "PublishPort", "UserNS", "Userns", "HostName"),
        )
    )
    published = [
        f"{LOOPBACK}:{publication}:{port}"
        for _, (publication, port) in sorted(ports.items())
    ]
    if context is not None:
        for line in ingress_ports(context.service):
            if line not in published:
                published.append(line)
    check_publish_ports(published)
    pod_keys.extend(f"PublishPort={line}" for line in published)
    return render_template(
        "quadlet-pod.j2",
        service=service,
        pod=pod,
        origin=str(source.origin),
        unit_keys=unit_keys,
        pod_keys=pod_keys,
        service_keys=[
            f"WorkingDirectory={paths.service_home(service)}",
            f"Environment=HOME={paths.service_home(service)}",
        ]
        + _lines(unit, "Service", domain),
    )


def _container_unit(
    document: manifest_mod.Manifest,
    source: Source,
    container: str,
    context: Context | None,
    merged: Unit | None,
    edge_ports: list[tuple[str, str, int]],
    schema: secretschema.Schema,
    domain: str,
    siblings: list[str] | None = None,
    pod: str = "",
    tunnelled: list[tuple[manifest_mod.Edge, str]] | None = None,
) -> str:
    """One container unit: the source's own fields, then every field guarden owns.

    The container carries `Pod=`, no `Network=`, no `PublishPort=` and no
    `UserNS=`: the namespace, the backend, the published set and the pin are the
    pod unit's (§7.1).
    """
    unit = merged if merged is not None else _merged(source.units[container])
    service = context.service if context else ""
    sibling_names = list(siblings or [])
    tunnelled_edges = list(tunnelled or [])
    for key in OWNED_KEYS:
        unit.drop("Container", key)

    if document.entrypoint:
        unit.put("Container", "Entrypoint", document.entrypoint)
    if document.command:
        unit.put("Container", "Exec", document.command)

    unit_keys = _lines(unit, "Unit", domain, drop=("Description",))
    description = source.units[container].one("Unit", "Description")
    unit_keys.insert(0, f"Description={description or f'{service} {container}'.strip()}")
    _home = paths.service_home(service)

    container_keys = _lines(unit, "Container", domain)

    if not unit.one("Container", "ContainerName"):
        unit.put("Container", "ContainerName", [f"{service}-{container}".lstrip("-")])
    if context is not None and context.instance:
        named = unit.one("Container", "ContainerName")
        unit.put(
            "Container",
            "ContainerName",
            [f"{named}-{context.instance.encode().hex()}"],
        )
    unit.put("Container", "Pod", [f"{pod}.pod"])
    if context is not None:
        if edge_ports or sibling_names or tunnelled_edges:
            unit.put(
                "Container",
                "EnvironmentFile",
                [unitsource.escape_path(str(context.unit_dir() / ENV_FILE))],
            )
    volume_keys = _volume_lines(document, source, container, context)
    if volume_keys:
        unit.put("Container", "Volume", volume_keys)
    requests = secret_requests(document, schema, context)
    if requests:
        unit.put("Container", "Secret", requests)
    container_keys.extend(_lines(unit, "Container", domain, only=GUARDEN_OWNED_ORDER))
    for line in container_keys:
        if line.startswith("Image=") and not images.valid_reference(
            line[len("Image=") :].strip()
        ):
            raise errors.GuardenError(
                f"the unit source {unit.path}: the container {container!r} sets "
                f"[Container] {line!r}, and quadlet places it bare in the "
                f"podman run line, ahead of the container's command: a value "
                f"that is not an image reference would be read as a podman "
                f"option"
            )
    _refuse_shifting_lines(container_keys)

    return render_template(
        "quadlet-container.j2",
        service=service,
        container=container,
        origin=str(source.origin),
        unit_keys=unit_keys,
        container_keys=container_keys,
        service_keys=[f"WorkingDirectory={_home}", f"Environment=HOME={_home}"]
        + _service_keys(context, unit),
    )


WORD_SPLIT_KEYS = ("Environment", "Label")


def _c_unescape_at(text: str, index: int) -> tuple[str, int]:
    """One systemd C-escape at `index`, ported from `cunescape_one`.

    Unknown escapes, short or non-hex numbers and a trailing backslash are
    rejected (`ValueError`): a reader that disagrees with systemd about
    what a word is cannot be the reader that judges it.
    """
    if index + 1 >= len(text):
        raise ValueError("trailing backslash")
    nxt = text[index + 1]
    simple = {
        "a": "\a",
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "v": "\v",
        "s": " ",
        "\\": "\\",
        '"': '"',
        "'": "'",
    }
    if nxt in simple:
        return simple[nxt], 2
    if nxt == "x":
        digits = text[index + 2 : index + 4]
        if len(digits) != 2 or any(c not in "0123456789abcdefABCDEF" for c in digits):
            raise ValueError("bad \\x escape")
        return chr(int(digits, 16)), 4
    if nxt in ("u", "U"):
        width = 4 if nxt == "u" else 8
        digits = text[index + 2 : index + 2 + width]
        if len(digits) != width or any(
            c not in "0123456789abcdefABCDEF" for c in digits
        ):
            raise ValueError("bad \\u escape")
        codepoint = int(digits, 16)
        if codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
            raise ValueError("codepoint out of range")
        return chr(codepoint), 2 + width
    if nxt in "01234567":
        digits = nxt
        consumed = 2
        while (
            consumed < 4
            and index + consumed < len(text)
            and text[index + consumed] in "01234567"
        ):
            digits += text[index + consumed]
            consumed += 1
        value = int(digits, 8)
        if value > 0xFF:
            raise ValueError("octal escape out of range")
        return chr(value), consumed
    raise ValueError(f"unknown escape \\{nxt}")


def _quadlet_words(value: str) -> list[str]:
    """One value split the way quadlet splits it: whitespace separates,
    single and double quotes group, backslash C-unescapes."""
    words: list[str] = []
    current = ""
    active = False
    quote: str | None = None
    index = 0
    while index < len(value):
        char = value[index]
        if quote is not None:
            if char == quote:
                quote = None
            elif char == "\\":
                decoded, consumed = _c_unescape_at(value, index)
                current += decoded
                index += consumed - 1
            else:
                current += char
        elif char in ("'", '"'):
            quote = char
            active = True
        elif char == "\\":
            decoded, consumed = _c_unescape_at(value, index)
            current += decoded
            active = True
            index += consumed - 1
        elif char in (" ", "\t"):
            if active:
                words.append(current)
                current = ""
                active = False
        else:
            current += char
            active = True
        index += 1
    if active:
        words.append(current)
    return words


def _after_specifiers(word: str) -> str:
    rest = word
    while (
        len(rest) >= 2
        and rest[0] == "%"
        and (rest[1] == "%" or (rest[1].isascii() and rest[1].isalpha()))
    ):
        rest = rest[2:]
    return rest


def _shifts(word: str) -> bool:
    rest = _after_specifiers(word)
    return rest.startswith("$") and not rest.startswith(("${", "$$"))


PLAIN_NUMBER_RE = re.compile(r"-?\d+(\.\d+)?")


def _refuse_shifting_lines(lines: list[str]) -> None:
    """A droppable word in a final `[Container]` line, after substitution.

    Quadlet writes each value as words in the generated `podman run` line,
    and systemd drops a word that is exactly `$NAME` (once any leading
    `%`-specifiers have expanded, possibly to nothing) when the variable
    is unset: the value after it slides into its place and is read as a
    podman option. The check runs on the formatted line — after
    `${domain}` substitution and `format_line` quoting — because those
    are what the generator reads. `Exec=` is the container's own command
    line and is exempt. `${…}` is substituted, never dropped; `$$` is a
    literal dollar. Quadlet strips the `"` around a single value and
    unescapes nothing in it, so it is judged as written. A `$` embedded in
    the middle of a word is not expanded by systemd and stays accepted.
    """
    for line in lines:
        key, separator, value = line.partition("=")
        if not separator or key == "Exec":
            continue
        try:
            if key in WORD_SPLIT_KEYS:
                words = _quadlet_words(value)
            else:
                words = [value.strip().strip('"')]
        except ValueError as exc:
            raise errors.GuardenError(
                f"the unit source: [Container] {line!r} carries an escape "
                f"systemd rejects ({exc}), and a reader that disagrees with "
                f"systemd about what a word is cannot judge it"
            ) from None
        for word in words:
            if key in WORD_SPLIT_KEYS:
                name = word.split("=", 1)[0]
                if not name or not (
                    name[0].isascii() and (name[0].isalnum() or name[0] == "_")
                ):
                    raise errors.GuardenError(
                        f"the unit source: [Container] {line!r} carries the "
                        f"assignment {word!r}, whose name does not start with "
                        f"a letter, digit or underscore"
                    )
                if _shifts(word):
                    raise errors.GuardenError(
                        f"the unit source: [Container] {line!r} carries a word "
                        f"starting with $, and systemd drops such a word when "
                        f"the variable is unset, sliding the next value into "
                        f"a podman option's place"
                    )
            else:
                rest = _after_specifiers(word)
                if _shifts(word):
                    raise errors.GuardenError(
                        f"the unit source: [Container] {line!r} carries a word "
                        f"starting with $, and systemd drops such a word when "
                        f"the variable is unset, sliding the next value into "
                        f"a podman option's place"
                    )
                if rest.startswith("-") and not PLAIN_NUMBER_RE.fullmatch(rest):
                    raise errors.GuardenError(
                        f"the unit source: [Container] {line!r} carries a value "
                        f"starting with -, and a bare value quadlet places "
                        f"after its flag may be read by podman as an option "
                        f"of its own"
                    )


def _lines(unit: Unit, section: str, domain: str, drop: tuple[str, ...] = (),
           only: tuple[str, ...] = ()) -> list[str]:
    out: list[str] = []
    for key, value in unit.lines(section):
        if drop and key in drop:
            continue
        if only and key not in only:
            continue
        out.append(unitsource.format_line(key, _substitute(value, domain), unit.path))
    return out


def _substitute(value: str, domain: str) -> str:
    """`${domain}` is the only substitution, from `host.domain` (spec 4).

    No host environment variable and no service name: a rendered unit that
    depended on either would depend on when it was rendered, and the render is
    byte-identical or it is wrong.
    """
    if not domain:
        return value.replace(SUBSTITUTION, "")
    return value.replace(SUBSTITUTION, domain)


def _service_keys(context: Context | None, unit: Unit) -> list[str]:
    """`CPUWeight=` and `IOWeight=` from the track's `weight`, then the `[Service]`
    keys the unit source and the admin's drop-in wrote between them.

    The weight comes from the root-owned environment table and never from a
    manifest (spec 10), and the manifest key for one is refused by name. A
    drop-in's `CPUWeight` does not override the track's: the track is what the
    box orders services by, and a per-service drop-in is a cap rather than a
    priority.

    A unit source with `Restart=` and no pause of its own gets `RESTART_PAUSE`: with
    systemd's own 100 ms, a container whose database is late uses up its five starts in ten
    seconds and stays down.
    """
    out: list[str] = []
    if context is not None:
        out.append(f"CPUWeight={context.track.weight}")
        out.append(f"IOWeight={context.track.weight}")
    if (unit.one(DROPDIN_SECTION, "Restart") or "no") != "no" and not unit.one(
            DROPDIN_SECTION, "RestartSec"):
        out.append(f"RestartSec={RESTART_PAUSE}")
    for key, value in unit.lines(DROPDIN_SECTION):
        if key in ("CPUWeight", "IOWeight") and context is not None:
            continue
        out.append(unitsource.format_line(key, value, unit.path))
    return out


def _volume_lines(
    document: manifest_mod.Manifest, source: Source, container: str, context: Context | None
) -> list[str]:
    """A declared volume becomes the subvolume's own path; an admin-allowed host
    path is passed through as it was written.

    A bind of a `config_files:` file or its directory is forced read-only:
    the renderer writes those files, root installs them on later deploys,
    and a writable bind would let the container rewrite what root writes
    next.

    The values carry no `Volume=` prefix: the key is the key, and a value that
    repeated it would render a line no parser could read.
    """
    declared = dict(document.volumes())
    out: list[str] = []
    for mount in source.mounts.get(container, []):
        mount_mode = mount.mode
        if mount.is_path and _is_config_bind(mount.source, document, context):
            options = [
                option
                for option in mount_mode.split(",")
                if option and option != "rw"
            ]
            if "ro" not in options:
                options.insert(0, "ro")
            mount_mode = ",".join(options)
        mode = f":{mount_mode}" if mount_mode else ""
        if mount.is_path:
            out.append(f"{mount.source}:{mount.target}{mode}")
        elif mount.source in declared:
            if context is not None:
                path = context.volume_path(declared[mount.source], mount.source)
            else:
                path = paths.mount_source_at(
                    ABSENT, declared[mount.source], mount.source
                )
            out.append(f"{path}:{mount.target}{mode}")
    return out


TUNNEL_SECRET_MODES = {
    "TUNNEL_CREDENTIAL": "file",
    "TUNNEL_TOKEN": "token",
}


def check_env_keys(
    document: manifest_mod.Manifest,
    schema: secretschema.Schema,
    context: Context | None = None,
) -> None:
    """Every `env:` name is a key the schema declares and the render delivers.

    Judged against the delivered list itself (`_schema_requests`), so a key
    filtered out for this configuration — a tunnel key the selected mode does
    not request — is refused here rather than dropped at the `Secret=` line.
    """
    supplied = _supplied_variables(document)
    declared = {key.name for key in schema.keys}
    delivered = {key.name for key in _schema_requests(schema, context)}
    for name in document.env:
        if name in supplied:
            raise errors.GuardenError(
                f"the manifest {document.source}: env names {name!r}, which "
                f"{supplied[name]} already delivers; drop the name"
            )
        if name not in declared:
            raise errors.GuardenError(
                f"the manifest {document.source}: env names {name!r}, which is "
                f"not a key in the schema {schema.path}"
            )
        if name not in delivered:
            raise errors.GuardenError(
                f"the manifest {document.source}: env names {name!r}, which the "
                f"schema declares but this render never delivers (it is neither "
                f"required nor sensitive, or the selected mode does not request "
                f"it), so no credential is ever presented for it; make the key "
                f"@required or @sensitive in {schema.path}, or drop the name"
            )


def _supplied_variables(document: manifest_mod.Manifest) -> dict[str, str]:
    """The names an edge or a sibling presents to the container, and which one does."""
    out: dict[str, str] = {}
    for edge in document.needs:
        names = [f"{edge.variable}_HOST", f"{edge.variable}_PORT"]
        if edge.auth in (edges.AUTH_DATABASE, edges.AUTH_SECRET):
            names.append(edges.credential_key(edge.auth, edge))
        if edge.auth == edges.AUTH_DATABASE:
            databases = [f"_{name.upper()}" for name in edge.databases] or [""]
            names.append(f"{edge.variable}_USER")
            names += [f"{edge.variable}{name}_DATABASE" for name in databases]
        out.update(dict.fromkeys(names, f"the edge to {edge.declared}"))
    for sibling in document.siblings:
        names = [f"{sibling.variable}_HOST", f"{sibling.variable}_PORT"]
        out.update(dict.fromkeys(names, f"the sibling {sibling.container!r}"))
    return out


def _schema_requests(
    schema: secretschema.Schema, context: Context | None
) -> list[secretschema.Key]:
    mode = getattr(context.config, "tunnel_auth", "file") if context is not None else "file"
    return [
        key
        for key in schema.requests()
        if TUNNEL_SECRET_MODES.get(key.name, mode) == mode
    ]


def _injection(document: manifest_mod.Manifest, key: secretschema.Key) -> str:
    return secretschema.TYPE_ENV if key.name in document.env else key.injection


def secret_requests(
    document: manifest_mod.Manifest,
    schema: secretschema.Schema,
    context: Context | None = None,
) -> list[str]:
    """A credential *request* and never a value (spec 6.3).

    `Secret=<KEY>,type=mount` in `[Container]` and nothing else: podman resolves
    `<KEY>` from that service's own secret store and presents it at
    `/run/secrets/<KEY>`. A key whose application needs a variable gets
    `type=env`, which is what the schema's `@type env` means. An edge adds its
    own key under the `as` prefix — `<AS>_PASSWORD` for `auth: database`,
    `<AS>_SECRET` for `auth: secret` — so the credential the mutator plants is
    a credential the unit actually asks for. **A `via: tunnel` edge is the one
    edge whose plant never happens**: its token is the vendor's, so
    the request is written and nothing satisfies it until an operator plants it.
    A `url:` list adds one `type=env` request per name for the connection URL the
    mutator composes; `target=` is the variable, and the value is never seen here.

    **There is no `LoadCredentialEncrypted=`**, and a test asserts the absence.
    These units run in the *service user's* user manager, which cannot read the
    `0600 root` system host key and has no business holding it. The credential
    materialiser decrypts once, root-side, which is why that unit exists; by the
    time the renderer runs the value is already a podman secret and the renderer
    only names it. A renderer that emitted the directive would produce a unit
    systemd cannot start, and the error would name quadlet rather than the cause.
    """
    out: list[str] = [
        f"{key.name},type={_injection(document, key)}"
        for key in _schema_requests(schema, context)
    ]
    out.extend(
        f"{edges.credential_key(edge.auth, edge)},type={secretschema.TYPE_MOUNT}"
        for edge in document.needs
        if edge.auth in (edges.AUTH_DATABASE, edges.AUTH_SECRET)
    )
    out.extend(
        f"{key},type={secretschema.TYPE_ENV},target={name}"
        for edge in document.needs
        for key in edges.edge_urls("", edge)
        for name in edge.url
    )
    ordered: list[str] = []
    for line in out:
        if line not in ordered:
            ordered.append(line)
    return ordered


def _environment_file(
    document: manifest_mod.Manifest,
    edge_ports: list[tuple[str, str, int]],
    consumer: str,
    siblings: list[tuple[str, str, int]] | None = None,
    tunnelled: list[tuple[manifest_mod.Edge, str]] | None = None,
) -> str:
    """`<AS>_HOST` and `<AS>_PORT` for every edge, plus what a database edge adds.

    A `database` edge also tells the consumer **which role it is and which
    database to dial**, because neither can be derived from `as:`: the role is
    `<consumer>` and the databases are `<consumer>` or `<consumer>-<name>` (spec
    4). So the edge adds `<AS>_USER` and either `<AS>_DATABASE` for its one
    database or `<AS>_<NAME>_DATABASE` per name in `databases:`. The names come
    from `edges.role_name` and `edges.database_names` — the same functions the
    mutator creates the objects with, so the variable and the object cannot
    disagree.

    The host is the concrete provider service name the host resolved the
    logical name to, with no suffix and no alias, and there is no name map
    and no `/etc/hosts` (spec 7.3). The password is not written here: it
    arrives as the `<AS>_PASSWORD` secret.

    **A sibling's rows are `<NAME>_HOST` and `<NAME>_PORT`** — the same two
    keys an edge gets, from a different source. The host is the container's own
    name, which the unit resolves through the `AddHost=` the renderer writes,
    and the port is the **publication**, so the pair is the address
    another container of this source dials.

    **A tunnel edge's port is `443` and is not an allocation.** The consumer
    dials the producer's public route hostname through that host's cloudflared
    ingress, so there is no publication on either end and nothing for the
    firewall to accept (spec 7.6): the traffic leaves as an ordinary client's
    does. `tunnelled` is `(edge, hostname)` from `tunnel_hosts`.
    """
    rows: list[tuple[str, str]] = []
    for edge in document.needs:
        if edge.tunnelled:
            continue
        for logical, concrete, publication in edge_ports:
            if logical != edge.logical:
                continue
            rows += edges.variables(consumer, edge, concrete, publication).items()
    for edge, hostname in tunnelled or ():
        rows += edges.variables(consumer, edge, hostname, manifest_mod.TUNNEL_PORT).items()
    variables = {sibling.container: sibling.variable for sibling in document.siblings}
    for container, host, publication in siblings or ():
        rows.append((f"{variables[container]}_HOST", host))
        rows.append((f"{variables[container]}_PORT", str(publication)))
    return render_template("guarden.env.j2", rows=rows)


def sibling_publications(
    document: manifest_mod.Manifest, context: Context, source: Source
) -> list[tuple[str, str, int]]:
    """`<NAME>_HOST` and `<NAME>_PORT` for every sibling, from the service's own
    registry.

    Each row is `(container, host, publication)`: the manifest container name —
    the key the sibling entry wrote — and the **publication** guarden allocated
    for that container (spec 7.4). The hostname is the container's own
    `ContainerName=` from the unit source, which is the name the container is
    actually reach by inside the pod; a container's own name is not added,
    because it resolves to itself.

    **The port is the publication and not the container's own port.** The host
    binds each container's publication and forwards the container's port to it,
    so from inside another container of the same service the address that
    answers is the publication. The container's own port is what the
    application listens on, and the sibling's entry in the manifest says so —
    the port the application inside it serves.

    **The publication is the same service's own allocation**, so a sibling
    needs no new number and no new grant: it is in the service's own record,
    where every other publication of that service is. A sibling with no
    allocated publication is exit `1` — the host has not been asked yet —
    rather than a loopback port the renderer invented.
    """
    out: list[tuple[str, str, int]] = []
    allocated = context.publications()
    for sibling in document.siblings:
        publication = allocated.get(sibling.container)
        if publication is None:
            raise errors.GuardenError(
                f"{context.service} names the container {sibling.container!r} as a sibling, "
                f"and its registry entry allocates no publication for it; a sibling is "
                f"reached on a publication, and the mutator allocates one when it "
                f"installs the service",
                errors.HOST_NOT_AS_ASSUMED,
            )
        container_name = source.container_names.get(sibling.container)
        host = container_name if container_name else sibling.container
        out.append((sibling.container, host, publication))
    return out



def _edge_rows(
    document: manifest_mod.Manifest, edge_ports: list[tuple[str, str, int]]
) -> list[tuple[str, str, int, str | None]]:
    """`<AS>_HOST` / `<AS>_PORT` / `<AS>_USER` rows, shared by the environment file
    and the config files.

    One place rather than two, because a config file rendered with a second
    derivation of the same names would be a second place for them to be wrong.
    """
    rows = []
    for edge in document.needs:
        for logical, concrete, publication in edge_ports:
            if logical != edge.service:
                continue
            if edge.databases:
                for db_name in edge.databases:
                    user = f"{concrete}-{db_name}"
                    name = f"{edge.variable}_{db_name.upper()}"
                    rows.append((name, concrete, publication, user))
            else:
                rows.append((edge.variable, concrete, publication, None))
    return rows


def _config_variables(rows: list[tuple[str, str, int, str | None]]) -> dict[str, object]:
    """The edge rows as a flat namespace a config template can name.

    `{{ DB_HOST }}`, `{{ DB_PORT }}` and, for a multi-database edge,
    `{{ DB_ODOO_HOST }}` — the same names the environment file carries, so a
    config file and a unit never disagree about what an edge is called. They are
    passed as the template's own context rather than under a `vars` key, because
    a config file is written the way the application reads it.
    """
    out: dict[str, object] = {}
    for variable, host, port, user in rows:
        out[f"{variable}_HOST"] = host
        out[f"{variable}_PORT"] = port
        if user:
            out[f"{variable}_USER"] = user
    return out


def _config_files(
    directory: Path,
    document: manifest_mod.Manifest,
    rows: list[tuple[str, str, int, str | None]],
    context: Context | None,
) -> list[tuple[str, str]]:
    """Each `config_files:` entry, rendered and keyed by where it lands in the home.

    The key is `config/<target>` rather than the source's own path: the home is a
    mirror of the container's filesystem at the paths the service needs
    configured, so the unit source's bind mount is `<home>/<target>:<target>` and
    reads the same on every track (spec 4).
    """
    return [
        (
            f"config/{entry.home_relative}",
            _render_config_file(directory, document, entry, rows, context),
        )
        for entry in document.config_files
    ]


def _render_config_file(
    directory: Path,
    document: manifest_mod.Manifest,
    entry: manifest_mod.ConfigFile,
    rows: list[tuple[str, str, int, str | None]],
    context: Context | None,
) -> str:
    """One config file, rendered with jinja2 out of the repository's own template.

    The loader is rooted at the repository root, so `{% include %}` inside a
    template resolves against the repository and not against guarden's own
    `templates/`. `check` has no registry and therefore no edge variables, so its
    environment is lenient: it proves the template *parses* and the file exists,
    and `render` is the verb that proves it renders against the host.
    """
    try:
        import jinja2
    except ImportError:
        raise errors.GuardenError(
            "python3-jinja2 is not importable; it is the distribution's package, "
            "installed by `soil packages`",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    environment = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(directory)),
        undefined=jinja2.StrictUndefined if context is not None else jinja2.Undefined,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
        autoescape=False,
    )

    def refuse(message: str) -> str:
        raise errors.GuardenError(
            f"the config file {entry.source!r} declared by the manifest {document.source}: "
            f"{message}"
        )

    environment.globals["refuse"] = refuse
    try:
        template = environment.get_template(entry.source)
    except jinja2.TemplateNotFound:
        raise errors.GuardenError(
            f"the manifest {document.source} declares the config file {entry.source!r}, "
            f"and it does not exist in {directory}"
        ) from None
    except jinja2.TemplateError as exc:
        raise errors.GuardenError(
            f"the config file {entry.source!r} declared by the manifest {document.source} "
            f"is not a template: {errors.oneline(str(exc))}"
        ) from exc
    try:
        fields = _config_variables(rows)
        fields["rows"] = rows
        fields["service"] = context.service if context else ""
        fields["domain"] = context.config.domain if context else ""
        fields["routes"] = [
            {
                "container": route.container,
                "port": route.port,
                "host": (
                    context.record.route_hosts.get(route.host, route.host)
                    if context is not None
                    else route.host
                ),
                "base_host": route.host,
            }
            for route in document.routes
        ]
        return template.render(**fields)
    except jinja2.TemplateError as exc:
        detail = errors.oneline(str(exc))
        if "No template named" in detail or "not found in search path" in detail:
            detail += (
                "; a config template may include only regular files in its own directory"
            )
        raise errors.GuardenError(
            f"the config file {entry.source!r} declared by the manifest {document.source} "
            f"did not render: {detail}"
        ) from exc


def _routes(
    document: manifest_mod.Manifest, context: Context | None, ports: dict[str, tuple[int, int]]
) -> str:
    """The route slice `roots` reads. The target is `<name>:<publication>` — the
    service's own name, with no suffix and no alias — and the full host is the
    one the mutator allocated and recorded in `route_hosts`."""
    hosts = [route.host for route in document.routes]
    recorded = context.record.route_destinations if context else {}
    fallback = (
        exposure.resolve(context.record, context.track, context.config.modules)
        if context else exposure.LOOPBACK
    )
    dests = {host: recorded.get(host, fallback) for host in hosts}
    allocated: dict[str, str] = {}
    for route in document.routes:
        if context is None:
            allocated[route.host] = route.host
            continue
        host = context.record.route_hosts.get(route.host)
        if not host:
            raise errors.GuardenError(
                f"{context.service} route {route.host!r} has no allocated host in its "
                f"registry record; redeploy the service so its route host is allocated",
                errors.HOST_NOT_AS_ASSUMED,
            )
        allocated[route.host] = host

    rows = [
        {
            "container": route.container,
            "port": route.port,
            "publication": ports.get(route.container, (0, route.port))[0],
            "host": allocated[route.host],
            "label": route.host,
            "auth": route.auth,
            "target": f"{context.service}:{ports[route.container][0]}" if context and
            route.container in ports else "",
            "destination": dests.get(route.host, exposure.EDGE),
            "protocol": route.protocol,
            "ref": context.instance_ref() if context else "",
        }
        for route in document.routes
    ]
    return render_template(
        "shared-routes.toml.j2",
        service=context.service if context else "",
        project=context.record.project if context else "",
        track=context.track.name if context else "",
        basicauth=bool(context.record.basicauth) if context else False,
        rows=rows,
    )


def _schema_slice(
    document: manifest_mod.Manifest,
    schema: secretschema.Schema,
    context: Context | None,
) -> str:
    """The shape of the credentials and never a value: names, whether each is
    required, whether it is sensitive, and how the container is given it."""
    return render_template(
        "shared-schema.toml.j2",
        service=context.service if context else "",
        rows=[
            {
                "name": key.name,
                "required": key.required,
                "sensitive": key.sensitive,
                "injection": _injection(document, key),
                "example": key.example or "",
            }
            for key in _schema_requests(schema, context)
        ],
    )


def _widget_slice(
    document: manifest_mod.Manifest, source: Source, context: Context | None
) -> str:
    """The widget slice `twig` reads: which card is which container, and the
    container set the unit source defined.

    The files themselves are copied beside it unparsed; this is the only part
    `loom` generates, and it is generated because `twig` runs as `guarden` and
    cannot read the unit source to check an entry against.
    """
    seen: dict[str, str] = {}
    rows = []
    for widget in document.widgets:
        first = seen.get(widget.container)
        if first is not None:
            raise errors.GuardenError(
                f"the manifest {document.source}: the container {widget.container!r} has a "
                f"widget in {first!r} and another in {widget.file!r}, and one card is one "
                f"container"
            )
        seen[widget.container] = widget.file
        rows.append({"container": widget.container, "file": Path(widget.file).name})
    return render_template(
        "shared-widgets.toml.j2",
        service=context.service if context else "",
        containers=source.containers(),
        rows=rows,
    )


def _widget_file(directory: Path, relative: str) -> str:
    """Widget files are copied through **unparsed** (spec 6.5): dashboard UI
    configuration, and a renderer that parsed it would be a second thing to keep
    in step with the dashboard.

    **The read is contained, and the containment is asserted here rather than
    assumed.** `Path(directory) / relative` escapes the tree two ways — an
    absolute right operand discards the left one (`Path("/a") / "/etc/x"` is
    `/etc/x`), and a `..` component climbs out — and the file is read as the
    `guarden` account, which is in the `guarden` group and can read the host's
    configuration. So the resolved path is checked against the tree BEFORE the
    read.

    The manifest check (`manifest._check_widget_file`) refuses the same two
    shapes at parse time, and this is the belt: the renderer is the thing that
    opens the file, so the renderer is the thing that checks where the file is.
    A manifest that reaches the renderer by another road is still contained.
    """
    path = directory / relative
    try:
        resolved = path.resolve()
    except OSError as exc:  # pragma: no cover - a resolve that cannot answer
        raise errors.GuardenError(
            f"the manifest declares the widget file {relative}, and its path "
            f"could not be read: {exc}"
        ) from exc
    root = directory.resolve()
    if resolved != root and root not in resolved.parents:
        raise errors.GuardenError(
            f"the manifest declares the widget file {relative}, which is outside "
            f"the tree it belongs to"
        )
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise errors.GuardenError(
            f"the manifest declares the widget file {relative}, and it does not exist"
        ) from None
    except PermissionError:
        raise errors.GuardenError(
            f"the manifest declares the widget file {relative}, and it cannot be read"
        ) from None


def _image_warnings(source: Source, context: Context | None) -> list[str]:
    """An untagged or `latest` image is a `warning:` naming the service and the
    container, and it does not stop the render: a moving tag is a thing an
    operator decides about, and a render that stopped would take a service down
    over a tag."""
    service = context.service if context else "this service"
    out: list[str] = []
    for container in source.containers():
        image = source.units[container].one("Container", "Image")
        if not image:
            out.append(
                f"{service}: the unit source {source.origin} gives the container {container!r} "
                f"no Image=, and a unit with no image is not one podman can start"
            )
            continue
        reference = image.split()[-1]
        if "@" in reference:
            continue
        _, separator, tag = reference.rpartition(":")
        if not separator or "/" in tag:
            out.append(
                f"{service}: the container {container!r} uses the image {reference}, which "
                f"carries no tag, so two pulls can be two different images"
            )
        elif tag == "latest":
            out.append(
                f"{service}: the container {container!r} uses the image {reference}, which is "
                f"a moving tag rather than a version"
            )
    return out




def load_manifest(
    directory: Path, environment: str | None = None, domain: str = ""
) -> manifest_mod.Manifest:
    """The repository's manifest, preferring the track's own file.

    `service.<environment>.yml` (or `<environment>.service.yml`) is the same
    per-track selection the mutator makes, and the render has to make it too:
    a preview's unit source is `service.preview.yml`, and rendering the base
    file would allocate one host set and render another.
    """
    path = manifest_mod.in_tree(directory, environment)
    if not path.is_file():
        raise errors.GuardenError(
            f"the manifest {path} does not exist; a project's manifest is "
            f"{manifest_mod.MANIFEST_REL} at its root"
        )
    return manifest_mod.accept(path, domain=domain)


def resolve_context(
    service: str, instance: str | None, record: registry.Registry | None,
    tree: str | None = None,
) -> Context:
    """The host's half of a `render`: the service's record, the configuration, the
    overrides and the track. A file that will not parse is the host, so it is
    exit `1` (spec 1.2)."""
    names.validate(service)
    if record is None:
        raise errors.GuardenError(
            f"there is no registry entry for {service}, so there is nothing to render its "
            f"units for; a service is created before it is rendered",
            errors.HOST_NOT_AS_ASSUMED,
        )
    config = config_mod.load()
    track = config.track(record.environment)
    if track is None:
        raise errors.GuardenError(
            f"{record.environment!r} is the environment of {service} and it names no track in "
            f"{config.path}; the environment set is that file's [[environments]] table",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if instance and instance not in record.instances:
        raise errors.GuardenError(
            f"{service} has no instance {instance!r}", errors.HOST_NOT_AS_ASSUMED
        )
    return Context(
        service=service,
        instance=instance,
        record=record,
        config=config,
        granted=overrides_mod.load(service),
        track=track,
        tree=tree,
    )


def write(plan: Plan, out: Path) -> None:
    """Write the plan, once, having emptied `--out` first.

    Nothing outside `out` is touched: the render directory is the only thing the
    renderer writes, and the mutator copies out of it and removes it (spec 2).
    """
    if len(out.parts) < 3:
        raise errors.GuardenError(
            f"--out is {out}, which is not a directory a render may be written into"
        )
    if out.exists():
        for child in sorted(out.iterdir()):
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
    for relative in plan.sorted_paths():
        conf.write_file(out / relative, plan.files[relative], 0o640)
