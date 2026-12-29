"""A service's lifecycle: create it, and take it away again.

A service's tree comes from exactly one of three places (spec 5.3). `ingest`
takes `poke <project>@<sha>` and the system resolves that pair to
`/var/lib/guarden/staging/<project>/<sha>` itself; `add` takes a service name
and copies that service's own manifest and unit source out of its home; and
`create` takes a name and a template and no `--from` at all. None of the three
takes a location: a service name is `^[a-z0-9][a-z0-9._-]*$`, a poke carries a
`<project>@<sha>` pair, and the system resolves both to directories it already
owns — so nothing here distinguishes a path from a name, because no caller can
name a path.

The rest is identity and roots — the registry record, the system user, the home,
the quadlet directory, and the subvolumes and snapper configurations for the
declared volumes. Everything downstream (the firewall, the credentials, the
rendered units, the fork) is a later ticket. Every step here is idempotent, so a
second `ingest` or `add` of a converged service exits `0`, says it converged, and
makes no call at all.

The ordering is deliberate in one place: the units are stopped **before** the
volumes move, because a running container writing into a subvolume that is being
renamed is a data problem and not a cosmetic one.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from guarden import apps as apps_mod
from guarden import basicauth as basicauth_mod
from guarden import (
    compose,
    conf,
    edges,
    errors,
    exposure,
    gate,
    images,
    names,
    paths,
    pins,
    previews,
    projects,
    publications,
    registry,
    render,
    secretschema,
    servicetree,
    tool,
    units,
    unitsource,
    users,
    volumes,
)
from guarden import config as config_mod
from guarden import credentials as credentials_mod
from guarden import firewall as firewall_mod
from guarden import hosttool as hosttool_mod
from guarden import manifest as manifest_mod
from guarden import modules as modules_mod
from guarden import overrides as overrides_mod

TREE_MODE = paths.TREE_MODE


def _in_podman_store(path: Path, root: Path) -> bool:
    """Whether `path` sits under podman's own store inside a service tree.

    The store is not guarden's to mode or to own: its overlay carries the
    image's own permissions, and a walk that imposed the tree's `0700` on it
    left the container unable to read its own entrypoint, because a container's
    root is subuid-mapped and not the service uid (measured 2026-10-18,
    `postgres:17-alpine` on app-vm, dying on
    `/usr/local/bin/docker-entrypoint.sh`). The store is podman's; the tree
    around it is guarden's.
    """
    store = root / paths.PODMAN_STORE
    return path == store or store in path.parents
ADMIN_UNITS_MODE = 0o755
GUARDEN_GROUP = "guarden"

BUILD_INPUTS = (Path("Containerfile"), Path(".dockerignore"))

BUILD_EXCLUSIONS = (
    ".local/share/containers",
    ".config/containers",
)
BUILD_IGNORE_NAMES = (".containerignore", ".dockerignore")
BUILD_MARKER = "# guarden: the podman store and the rendered units are never in the build context"
IGNORE_MODE = 0o644
SOURCE_DIRECTORY_MODE = 0o755


@dataclass(frozen=True)
class Source:
    """`--from`, resolved to something guarden owns rather than to a location."""

    kind: str
    project: str | None = None
    sha: str | None = None
    service: str | None = None
    module: str | None = None
    tree: Path | None = None

    def directory(self) -> Path:
        if self.kind == "poke":
            path = paths.STAGING / str(self.project) / str(self.sha)
            root = paths.STAGING.resolve()
            try:
                resolved = path.resolve()
            except OSError:  # pragma: no cover - a resolve that cannot answer
                raise errors.GuardenError(
                    f"the poke's staging path {path} could not be read",
                    errors.HOST_NOT_AS_ASSUMED,
                ) from None
            if root not in resolved.parents and resolved != root:
                raise errors.GuardenError(
                    f"the poke's staging path {path} is outside the staging area "
                    f"{root}; a poke names a project and a commit and not a place",
                    errors.REJECTED_INPUT,
                )
            return path
        if self.kind == "module":
            return modules_mod.source_of(str(self.module), str(self.service))
        if self.kind == "tree":
            return Path(str(self.tree))
        return paths.service_home(str(self.service))


@dataclass
class Outcome:
    resolved: names.Resolved
    converged: bool = False
    uid: int = 0
    app: str = ""
    fresh_volumes: bool = False
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def parse_from(values: list[str], verb: str) -> Source:
    """`--from` for a specific verb, with verb-specific validation.

    `ingest` accepts only `poke <project>@<sha>` — a poke carries its own tree,
    and a poke that could promote another service's tree would be a poke
    choosing a track (spec 5.3).

    `add` accepts only `<service>` — a service name, not a path and not a poke.
    A path is the one argument in this interface that can mean something other
    than what it says, and the whole security argument is that no caller can
    name a location (spec 5.3).

    `create` takes no `--from` at all; it builds a service from a template.
    """
    if verb == "ingest":
        if len(values) == 2 and values[0] == "poke":
            project, at, sha = values[1].partition("@")
            if not project or not at or not sha or "/" in sha or ".." in sha:
                raise errors.GuardenError(
                    f"--from poke takes <project>@<sha>, and {values[1]!r} is not that"
                )
            if not names.NAME_RE.match(project):
                raise errors.GuardenError(
                    f"--from poke takes <project>@<sha>, and the project {project!r} "
                    f"is not a name; a project is a name and not a path"
                )
            return Source(kind="poke", project=project, sha=sha)
        if len(values) == 1 and names.NAME_RE.match(values[0]):
            raise errors.GuardenError(
                "ingest takes a poke; to create a service from another service, "
                "use weedr service add (root)"
            )
        raise errors.GuardenError(
            "ingest takes a poke; to create a service from a directory, "
            "use weedr service create (root)"
        )
    if verb == "add":
        if len(values) == 2 and values[0] == "poke":
            raise errors.GuardenError(
                "add takes a service; to deploy from a poke, use weedr service ingest"
            )
        if len(values) == 1 and values[0] == "poke":
            raise errors.GuardenError(
                "add takes a service; to deploy from a poke, use weedr service ingest"
            )
        if len(values) == 1 and names.NAME_RE.match(values[0]):
            return Source(kind="service", service=names.validate(values[0], "--from service"))
        if len(values) == 1:
            raise errors.GuardenError(
                "add takes a service; to create a service from a directory, "
                "use weedr service create (root)"
            )
        raise errors.GuardenError(
            "add takes a service name, and "
            + (" ".join(repr(value) for value in values) or "nothing")
            + " is not one"
        )
    raise errors.GuardenError(f"unknown verb {verb!r}")


def _manifest_in(directory: Path, environment: str | None = None) -> Path:
    if environment:
        guarden = directory / ".guarden"
        for candidate in (f"service.{environment}.yml", f"{environment}.service.yml"):
            path = guarden / candidate
            if path.is_file():
                return path
    return directory / manifest_mod.MANIFEST_REL


def _deploy_tree(source: Source, name: str) -> Path:
    """The tree a deploy reads: the source's own if it ships an app, its home otherwise.

    A poke's staging tree is removed once the deploy returns, so a second
    `ingest` of a converged service has to be able to read its manifest with the
    staging directory gone (spec 5.3's idempotency) — and the home holds the
    whole copied tree, so it is the same tree a poke carried.
    """
    tree = source.directory()
    if tree.is_dir():
        return tree
    return paths.service_home(name)


def _app_name(source: Source, resolved, tree: Path, domain: str = "") -> str:
    """The app this deploy is of, by name, from the one thing that says it.

    **A repository that ships one app at its root answers that app whatever the
    service is called.** That is every repository that is one service: the name
    is the service's whole identity, nothing about it selects an app, and a
    deploy has always been allowed to name a service whose project half is not
    the poke's project — `weedr service add` in its poke spelling. The
    tree-root app's name is empty and the tree-root app is the only one there
    is.

    A repository that ships its apps in subdirectories has one service per app,
    so the **service name** says which (spec 5.1: the name carries the
    environment, and `<project>-<app>-<environment>` carries the app). The
    project half comes from the poke's own `--from` pair, because that is the
    name `furrow` and `hose` built the service name from.

    `add --from <service>` copies a service's tree, so it copies that service's
    app root, and the new name must carry the same app: a name that did not
    would be a service whose own later `ingest` resolves an app it does not
    hold.

    **A `one-service` repository ships every app in one service**, so the
    service name carries no app segment and the app is the tree root.
    """
    shipped = apps_mod.discover(tree, domain=domain)
    if len(shipped) == 1 and not shipped[0].name:
        return apps_mod.ROOT_APP
    if len(shipped) > 1 and shipped[0].grouping == manifest_mod.GROUPING_ONE_SERVICE:
        return apps_mod.ROOT_APP
    if source.kind == "service":
        origin = registry.load(str(source.service))
        if origin is None:
            raise errors.GuardenError(
                f"--from {source.service} has no registry entry, so there is no app root "
                f"to copy",
                errors.HOST_NOT_AS_ASSUMED,
            )
        name = origin.app.rsplit("/", 1)[-1] if origin.app else apps_mod.ROOT_APP
        if origin.project:
            wanted = apps_mod.of(resolved.name, origin.project, resolved.track.name)
            if wanted != name:
                raise errors.GuardenError(
                    f"--from {source.service} deploys the app {name or '<the repository root>'!r} "
                    f"of the project {origin.project!r}, and {resolved.name} names the app "
                    f"{wanted or '<the repository root>'!r} on the track "
                    f"{resolved.track.name!r}: a copied service carries the app it was copied "
                    f"from, so its name must carry it too",
                    errors.REJECTED_INPUT,
                )
        return name
    if source.kind == "poke":
        return apps_mod.of(resolved.name, str(source.project), resolved.track.name)
    return apps_mod.ROOT_APP


def _deploy_root(source: Source, resolved, tree: Path, domain: str = "") -> str:
    """The app root inside the tree, refused unless that tree ships the app.

    Discovery is by the manifest's location (spec 5.3), so the refusal names the
    apps the tree does ship: renaming an app directory renames its service, and
    a deploy that asked for the old name meets the list rather than a service
    nobody deployed.
    """
    return apps_mod.resolve(
        tree, _app_name(source, resolved, tree, domain), domain=domain
    ).relative(tree)


def _source_label(source: Source) -> tuple[str, list[str]]:
    """What the registry may claim about where this tree came from.

    spec 3.4 records `source` as `manual` or `gitops` and says it changes
    nothing, so the field's whole job is to be true — and `gitops` names one
    path: the receiver (spec 6.7), which refuses a project this host has never
    registered (`hose` -> `projects.get`) and can only stage into a directory
    `weedr project grant` created for a registered project. A poke naming no
    registered project cannot have come through it, so it records `manual`:
    seven records on one box claimed a gitops deploy that never ran because the
    label came from the `--from` shape alone (ticket 291).

    The alternative — refusing the poke — would give the label a force the
    spec denies it and add a precondition spec 5.3's step list does not carry;
    the registration check belongs to `hose` and to `furrow` (spec 6.6), and
    what the mutator owes here is an honest record.

    **The read is TOTAL, and that is what keeps the field a record.** A
    malformed `projects.toml` or a malformed file under `projects.d/` raises out
    of `projects.load()`, and the raise happened AFTER the system user, the
    home and the copied tree existed — so a broken root-owned configuration
    failed the ingest and left a service on the box that no registry entry
    named. That gave the label a veto it must not have (spec 3.4: "recorded,
    and it changes nothing"), and it made a provenance field decide whether a
    deploy succeeds.

    So the failure is absorbed here: the label falls back to `manual` — the
    direction that never claims a receiver path that may not have run — and
    the fault is REPORTED as a warning naming the file. The warning is not
    swallowed: a broken projects configuration is a host fact an operator has
    to fix, and `hose` (spec 6.7) and `weedr project list` refuse on it in
    their own right.

    The answer is a pair because the two halves travel apart: the label is
    written into the record, and the warning is written to stderr by the verb.
    """
    if source.kind != "poke":
        return (registry.SOURCE_MANUAL, [])
    try:
        registered = projects.load()
    except errors.GuardenError as exc:
        return (
            registry.SOURCE_MANUAL,
            [
                f"the projects configuration could not be read, so the source of this "
                f"service is recorded as {registry.SOURCE_MANUAL} rather than "
                f"{registry.SOURCE_GITOPS}: {exc.message}"
            ],
        )
    if str(source.project) in registered:
        return (registry.SOURCE_GITOPS, [])
    return (registry.SOURCE_MANUAL, [])


def refuse_foreign_project(
    service_name: str,
    existing_project: str,
    pushing_project: str,
    project: str,
    registered=None,
) -> None:
    """A poke that is not this name's project, refused before anything is written.

    A claimed record is its owner's alone. An unclaimed name — no record, or
    an empty project as a template-created service carries — belongs to the
    longest registered project that prefixes it, and a first manifest naming
    any other project than the poke's would record that other name. An
    unreadable projects configuration skips only the prefix rule —
    `_source_label` already reports it — never the comparisons above. A
    non-poke source passes an empty pushing project: `add`, module install
    and guided create are operator acts, not pokes.
    """
    if not pushing_project:
        return
    if existing_project:
        if existing_project == pushing_project == project:
            return
        raise errors.GuardenError(
            f"{service_name} belongs to project {existing_project!r}, and the poke names "
            f"project {pushing_project!r} (manifest project {project!r}); deploy under "
            f"project {existing_project!r} with its manifest `project:` set to "
            f"{existing_project!r}, and the ingest is refused and nothing was changed",
            errors.REJECTED_INPUT,
        )
    if project != pushing_project:
        raise errors.GuardenError(
            f"{service_name} would be recorded under project {project!r}, and the poke "
            f"names project {pushing_project!r}; set the manifest's `project:` to "
            f"{pushing_project!r} or register and poke as {project!r}, and the ingest is "
            f"refused and nothing was changed",
            errors.REJECTED_INPUT,
        )
    if registered is None:
        try:
            registered = projects.load()
        except (errors.GuardenError, OSError):
            return
    owner = projects.owning_project(service_name, registered)
    if owner is not None and owner != pushing_project:
        raise errors.GuardenError(
            f"{service_name} belongs to project {owner!r}, and the poke names "
            f"project {pushing_project!r}; deploy it as project {owner!r} or rename "
            f"the app so it is not {service_name!r}, and the ingest is refused and "
            f"nothing was changed",
            errors.REJECTED_INPUT,
        )


def create(
    resolved: names.Resolved, source: Source, config, now: str, check: bool = False
) -> Outcome:
    """Create or converge a service, or answer `check` and change nothing.

    The instances of a service share its record, its home and its credentials, and
    each deploys under a lock of its own. `record-<service>` is what keeps one from
    saving over another's record: it is held from the read to the last save, and
    the render, the builds and the starts are outside it.
    """
    if check:
        return _create(resolved, source, config, now, check)[0]
    with conf.lock(f"record-{resolved.name}"):
        outcome, install = _create(resolved, source, config, now, check)
    if install is not None:
        outcome.notes += install()
    record = registry.load(resolved.name)
    if record is not None and _gate_blocked(record):
        autostart(resolved.name, resolved.escaped_ref, [])
    return outcome


def _create(
    resolved: names.Resolved, source: Source, config, now: str, check: bool
) -> tuple[Outcome, Callable[[], list[str]] | None]:
    existing = registry.load(resolved.name)
    tree = _deploy_tree(source, resolved.name)
    _refuse_symlinked_manifests(tree)
    app = _deploy_root(source, resolved, tree, config.domain)
    directory = tree.joinpath(*app.split("/")) if app else tree
    held = source.kind == "service"
    shipped = apps_mod.discover(tree, resolved.track.name, config.domain)
    if not app or len(shipped) <= 1:
        apps_mod.order(shipped, domain=config.domain)
    one_service = len(shipped) > 1 and shipped[0].grouping == manifest_mod.GROUPING_ONE_SERVICE
    manifest_path = _manifest_in(directory, resolved.track.name)
    if one_service:
        documents = [
            manifest_mod.read(
                _manifest_in(app.root, resolved.track.name), domain=config.domain
            )
            for app in shipped
        ]
        manifest = manifest_mod.combine(documents, tree)
    else:
        manifest = manifest_mod.accept(manifest_path, held=held, domain=config.domain)
    apps_mod.check(
        manifest,
        shipped,
        manifest_path if not one_service else manifest.source,
    )
    _check_config_sources(directory, manifest, tree)
    project = manifest.project or _project_from(source)
    refuse_foreign_project(
        resolved.name,
        existing.project if existing is not None else "",
        str(source.project) if source.kind == "poke" else "",
        project,
    )
    _refuse_named_volume_switch(resolved, existing, manifest)
    outcome = Outcome(resolved=resolved, app=app)

    edges.check(resolved.name, manifest, resolved.track.name, config, project)
    _check_url_names(manifest, [one.root for one in shipped] if one_service else [directory],
                     documents if one_service else [manifest], resolved.track.name)
    if existing is not None:
        edges.check_claims(existing, manifest, config, resolved.escaped_ref or "")
    destinations = _destinations(existing, resolved.track, manifest, config, resolved.name)
    hosts = check_hosts(resolved.name, manifest, resolved.track, config, destinations)
    source_hash = (
        _source_hash(tree, tuple(manifest.config_files))
        if source.kind in ("poke", "service", "tree")
        else ""
    )
    granted = overrides_mod.load(resolved.name)
    _check_volume_owners(manifest, resolved.name, granted)
    converged = existing is not None and _converged(
        existing, resolved, manifest, project, source_hash, hosts, app
    ) and not edges.moved(
        existing, manifest, config, _installed_environment(resolved.name, resolved.escaped_ref),
        resolved.escaped_ref or "",
    )
    # A module's source is guarden's own and unhashed, so a module that grew or
    # dropped an entrypoint would otherwise answer `converged` and never move
    # its publications. The publication set is what the module declares: a
    # name the record lacks is a slot the edge would listen on and bind
    # nothing, and a name the module no longer declares is a reserved port
    # that has to be released.
    if converged and existing is not None and source.kind == "module":
        if set(_wanted(manifest, source)) != set(existing.publication):
            converged = False
    if check:
        if not converged and existing is not None:
            with conf.lock(f"render-{resolved.name}"), _render_source(
                directory,
                resolved.track.name,
                [entry.source for entry in manifest.config_files],
            ) as staged:
                if one_service:
                    _flatten_one_service(
                        staged, tree, shipped, resolved.track.name, domain=config.domain
                    )
                out = units.render_units(staged, resolved.name, resolved.escaped_ref)
                units._refuse_collisions(
                    resolved.name,
                    resolved.escaped_ref,
                    existing,
                    {path.name for path in (out / "units").glob("*.container")},
                    {path.name for path in (out / "units").glob("*.pod")},
                )
                rendered = _units_in(out / "units")
            images_named = _images_of(resolved.name, rendered)
            built = _built_images(directory, manifest, images_named)
            refuse_image_users(
                resolved.name,
                existing,
                rendered,
                {stem: image for stem, image in images_named.items() if image not in built},
            )
        outcome.converged = converged
        outcome.uid = existing.uid if existing is not None else 0
        return outcome, None
    if converged and existing is not None:
        outcome.converged = True
        outcome.uid = existing.uid
        outcome.notes += _repair(existing, resolved)
        outcome.notes += _apply_volume_owners(
            manifest, resolved.name, granted, resolved.escaped_ref
        )
        if source.kind == "poke" and source.sha and not resolved.escaped_ref:
            existing.deployed_sha = source.sha
        with conf.lock("registry"):
            registry.save(existing, (0, users.group_id(GUARDEN_GROUP)))
        return outcome, None

    fresh = bool(resolved.escaped_ref) and (
        existing is None or resolved.escaped_ref not in existing.instances
    )
    if fresh:
        names.path_slug(str(resolved.ref))
    if fresh and existing is not None:
        outcome.notes += previews.admit(resolved, existing, now)
    outcome.fresh_volumes = (
        fresh or (existing is None and resolved.track.kind == "slot")
    ) and not _holds_volumes(resolved, manifest)

    label, label_warnings = _source_label(source) if existing is None else (
        registry.SOURCE_MANUAL,
        [],
    )
    outcome.warnings += label_warnings

    if existing is not None:
        cleared = False
        if resolved.escaped_ref:
            instance = existing.instances.get(resolved.escaped_ref)
            if instance is not None and instance.source_hash is not None:
                instance.source_hash = None
                cleared = True
        elif existing.source_hash is not None:
            existing.source_hash = None
            cleared = True
        if cleared:
            with conf.lock("registry"):
                registry.save(existing, (0, users.group_id(GUARDEN_GROUP)))

    identity = users.ensure(resolved.name, paths.service_home(resolved.name))
    outcome.uid = identity.uid
    owner = users.tree_owner(identity)
    root_owner = (0, users.group_id(GUARDEN_GROUP))

    _make_tree(resolved.name, owner, resolved.escaped_ref)
    base_manifest_path = directory / manifest_mod.MANIFEST_REL
    track_manifest = manifest_path != base_manifest_path and manifest_path.is_file()
    copied = servicetree.files(tree, _excluded_from_source)
    if track_manifest:
        copied.add(manifest_mod.MANIFEST_REL)
    own_home = tree == paths.service_home(resolved.name)
    if not own_home:
        _drop_stale_source(resolved.name, existing.app if existing is not None else "", copied)
    _copy_source(tree, resolved.name, owner)

    if track_manifest:
        home_manifest = paths.service_home(resolved.name) / ".guarden" / "service.yml"
        servicetree.copy(manifest_path, home_manifest, owner, from_anywhere=True)
    if not own_home:
        registry.save_source(resolved.name, copied)
    _resolve_home_manifests(paths.service_home(resolved.name), config.domain)

    with conf.lock("overrides"):
        granted = overrides_mod.seeded(resolved.track, overrides_mod.load(resolved.name))
        overrides_mod.save(resolved.name, granted, root_owner)
    outcome.warnings += users.reconcile_groups(resolved.name, granted.groups)

    record = existing or registry.Registry(
        service=resolved.name,
        workload=names.workload_of(resolved.name, resolved.track.name),
        project=project,
        environment=resolved.track.name,
        uid=identity.uid,
        created=now,
        source=label,
    )
    record.project = project
    record.environment = resolved.track.name
    record.uid = identity.uid
    record.app = app
    if source.kind == "poke" and source.sha and not resolved.escaped_ref:
        record.deployed_sha = source.sha
    record.provides = list(manifest.provides)
    if not resolved.escaped_ref:
        record.source_hash = None
    record.ports_requested = [entry.port for entry in manifest.ports]
    record.firewall_requested = [
        registry.RuleEntry(name=entry.name, chain=entry.chain, rule=entry.rule)
        for entry in manifest.firewall
    ]
    control_entry = None
    if source.kind == "module":
        module = modules_mod.read(str(source.module))
        control_entry = module.service(str(source.service))
        record.installed_by = str(source.module)
    else:
        record.installed_by = None
    record.control_surface = bool(control_entry and control_entry.api)
    if existing is None and manifest.routes and basicauth_mod.in_force():
        basicauth_mod.mint(record, now)
    _ensure_admin_units(identity.uid)

    if resolved.escaped_ref and resolved.escaped_ref not in record.instances:
        previews.register(resolved, record, now)
    if resolved.escaped_ref and resolved.escaped_ref in record.instances:
        record.instances[resolved.escaped_ref].source_hash = None

    _allocate(resolved, record, manifest, config, source, destinations)

    if not resolved.track.gated:
        external = tuple(
            edges.credential_key(edge.auth, edge)
            for edge in manifest.needs
            if edge.tunnelled and edge.auth != edges.AUTH_NONE
        )
        gate.mint_generated(record, gate.schema_for(resolved.name, app), now, external)

    retention = volumes.retention_from(resolved.track, granted)
    for vol in manifest.state:
        volumes.create_state(resolved.name, vol, retention, owner, resolved.escaped_ref)
        if not resolved.escaped_ref or vol not in record.volumes:
            _record(
                record,
                vol,
                "state",
                None if resolved.escaped_ref else paths.snapper_config(resolved.name, vol),
            )
    for vol in manifest.bulk:
        volumes.create_bulk(resolved.name, vol, owner, resolved.escaped_ref)
        _record(record, vol, "bulk", None)

    outcome.notes += _apply_volume_owners(
        manifest, resolved.name, granted, resolved.escaped_ref
    )

    outcome.warnings += edges.install(record, manifest, config, resolved.escaped_ref or "")
    credentials_mod.materialise(resolved.name)
    _save_urls(record, manifest, resolved.escaped_ref or "")

    def install() -> list[str]:
        with _render_source(
            directory, resolved.track.name, [entry.source for entry in manifest.config_files]
        ) as staged:
            if one_service:
                _flatten_one_service(
                    staged, tree, shipped, resolved.track.name, domain=config.domain
                )
            return units.install(
                staged, resolved.name, resolved.escaped_ref, source_hash or None
            )

    return outcome, install if source.kind != "module" else None


def _holds_volumes(resolved: names.Resolved, manifest: manifest_mod.Manifest) -> bool:
    """Whether a declared volume is on the disk already, as when only the record was lost."""
    return any(
        servicetree.is_directory(paths.volume(resolved.name, kind, vol, resolved.escaped_ref))
        for kind, declared in ((paths.STATE, manifest.state), (paths.BULK, manifest.bulk))
        for vol in declared
    )


def _save_urls(record, manifest: manifest_mod.Manifest, ref: str) -> None:
    """Save the record, then make its URL credentials what it claims (`edges.install`)."""
    owner = (0, users.group_id(GUARDEN_GROUP))
    with conf.lock("registry"):
        registry.save(record, owner)
    edges.compose_urls(record)
    if edges.release_urls(record, ref, edges.wanted_urls(record.service, manifest)):
        with conf.lock("registry"):
            registry.save(record, owner)


def require_template(template_name: str | None) -> Path:
    """The installed template's directory, or the one refusal that names one.

    Raised here and nowhere else, so the verb that validates its answer before
    it asks for anything and the mutator that is about to copy the template
    answer with the same line and the same code. Either way the refusal stops
    before it can name a directory outside the template set.

    **Two codes on spec 1.2's one line — "The dividing line is input against
    host" — and which one is asked is which thing is at fault.**

    `2`, the input rejected, when the argument itself breaks a rule: a value
    that does not match `names.NAME_RE` — `^[a-z0-9][a-z0-9._-]*$`, the whole
    of "a template name" — is not a template name at all and is §1.2's row
    "a name that breaks a rule"; it is `2` whatever the host holds, the same
    answer the same-shaped `add --from /tmp` gives (pinned by t250). An answer
    that names nothing where the installed set offered a choice is input too,
    so it is `2` as well.

    `1`, the host not in the state the request assumed, when the name breaks no
    rule and the host is what says no: a set that does not hold the name, and a
    set that is empty at all. §1.2 puts "the filesystem, the installed services
    and the remote" on the host's side, which is the same reason its `needs:`
    row answers `1` for a provider that does not exist.
    """
    templates = paths.TEMPLATES / "services"
    directory = None
    if template_name is not None and names.NAME_RE.match(template_name):
        directory = templates / template_name
    if directory is not None and directory.is_dir():
        return directory

    if template_name is not None and "/" in template_name:
        candidate = Path(template_name)
        if candidate.is_dir():
            return candidate
    available = (
        sorted(entry.name for entry in templates.iterdir() if entry.is_dir())
        if templates.is_dir()
        else []
    )
    if not template_name:
        problem = "no template was chosen"
        code = errors.HOST_NOT_AS_ASSUMED if not available else errors.REJECTED_INPUT
    elif directory is None:
        problem = f"the template {template_name!r} is not a template name"
        code = errors.REJECTED_INPUT
    else:
        problem = f"the template {template_name!r} does not exist at {directory}"
        code = errors.HOST_NOT_AS_ASSUMED
    raise errors.GuardenError(
        problem
        + (
            f"; available templates: {', '.join(available)}"
            if available
            else f"; {templates} holds none"
        ),
        code,
    )


def refuse_existing(candidates: list[str]) -> None:
    """`create`'s one line when a name it was asked to create already is one.

    Asked for **every** name the request carries before any of them is created,
    so a `--env` list naming one service that exists refuses whole instead of
    creating the others and stopping; `create_service` asks again for its own
    name, because it is the mutator and this is the line it must not cross.

    Exit `1`, not `2` and not `0`. `2` is the input rejected and spec 1.2 writes
    it for nothing else — the name here is well formed — and `0` would report
    work that did not happen. What refuses it is the host's own state, the
    registry entry that already exists, which is how `weedr service remove`
    answers an instance list and `weedr service purge` an absent record: both
    `1`, the host is not in the state the request assumed.
    """
    taken = [name for name in candidates if registry.load(name) is not None]
    if not taken:
        return
    raise errors.GuardenError(
        f"{', '.join(taken)} already has a registry entry, and creating over it "
        f"would discard that service's volumes, provides and instances; remove it "
        f"first if replacing it is what you meant",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _template_nonroot_uid(template_dir: Path) -> tuple[int, int] | None:
    """Whether the template ships an image that runs as a non-root user.

    Inspects each ``.container`` file's ``Image=`` as root, pulling once if the
    image is not present locally. Returns the first non-root ``(uid, gid)``
    found, or ``None`` when every image is root-like, not declared, or could
    not be inspected.
    """
    for path in sorted(template_dir.rglob("*.container")):
        unit = unitsource.parse(path)
        image = unit.one("Container", "Image")
        if not image or not image.strip():
            continue
        reference = image.strip()
        result = tool.call(["podman", "image", "inspect", reference])
        if not result.ok:
            result = tool.call(["podman", "pull", reference], limit=tool.LONG_LIMIT)
            if not result.ok:
                continue
            result = tool.call(["podman", "image", "inspect", reference])
            if not result.ok:
                continue
        try:
            document = json.loads(result.stdout)
        except ValueError:
            continue
        items = document if isinstance(document, list) else [document]
        for item in items:
            if not isinstance(item, dict):
                continue
            config = item.get("Config") or {}
            if not isinstance(config, dict):
                continue
            user = config.get("User")
            if isinstance(user, int):
                if user == 0:
                    continue
                return (user, 0)
            if not isinstance(user, str):
                user = ""
            user = user.strip()
            if not user or _is_root_declaration(user):
                continue
            uid_text, _, gid_text = user.partition(":")
            if not _is_number(uid_text):
                continue
            uid = int(uid_text)
            if uid == 0:
                continue
            if _is_number(gid_text):
                return (uid, int(gid_text))
            return (uid, 0)
    return None


def create_service(
    resolved: names.Resolved,
    config,
    now: str,
    template_name: str,
) -> Outcome:
    """Create a new service from a template (spec 5.3, the `create` verb).

    Unlike `create` (which is called by `ingest` and `add`), this builds a
    service from scratch: no poke, no source service, just a name and a
    template. What it creates is the identity, the tree, a copy of the
    template's quadlet files in the service's own unit directory, the admin
    unit directory and the registry record. It creates **no manifest and no
    volume**: a template ships neither, so the declared volumes a manifest asks
    for are created by `create` when a poke or an `add` brings a manifest in.

    Requires root. The caller is responsible for sudo.

    **It refuses a name the registry already holds** (spec 5.1): a second
    `create` over a service would discard the record that name carries — its
    volumes, its `provides`, its instances — and copy the template's units into
    a live home, which is a data loss rather than a no-op.
    """
    refuse_existing([resolved.name])
    template_dir = require_template(template_name)

    nonroot = _template_nonroot_uid(template_dir)
    if nonroot is not None:
        uid, gid = nonroot
        raise errors.GuardenError(
            f"template {template_name!r} runs as uid {uid} (gid {gid}), but a "
            f"template-created service cannot carry a keep-id pin because it ships "
            f"no manifest and its units cannot be re-rendered with the probed line; "
            f"use a root-running template or create the service from a manifest "
            f"via `weedr service add`",
            errors.REJECTED_INPUT,
        )

    with conf.lock(f"record-{resolved.name}"):
        refuse_existing([resolved.name])
        outcome = Outcome(resolved=resolved)

        identity = users.ensure(resolved.name, paths.service_home(resolved.name))
        outcome.uid = identity.uid
        owner = users.tree_owner(identity)
        root_owner = (0, users.group_id(GUARDEN_GROUP))

        _make_tree(resolved.name, owner, resolved.escaped_ref)

        quadlet_dir = units_dir(resolved.name, resolved.escaped_ref)
        servicetree.make_directory(quadlet_dir, owner)
        for path in sorted(template_dir.rglob("*")):
            if path.is_file():
                target = quadlet_dir / path.relative_to(template_dir)
                servicetree.write(target, path.read_text(encoding="utf-8"), TREE_MODE, owner)

        record = registry.Registry(
            service=resolved.name,
            workload=names.workload_of(resolved.name, resolved.track.name),
            project="",
            environment=resolved.track.name,
            uid=identity.uid,
            created=now,
            source=registry.SOURCE_MANUAL,
        )
        _ensure_admin_units(identity.uid)

        credentials_mod.materialise(resolved.name)
        with conf.lock("registry"):
            registry.save(record, root_owner)

    return outcome


def _record(record, vol: str, kind: str, config_name: str | None) -> None:
    record.volumes[vol] = registry.Volume(name=vol, kind=kind, config=config_name)


def _wanted(manifest: manifest_mod.Manifest, source: Source) -> list[str]:
    """The containers that get a publication, in a fixed order.

    Every container named in a `routes:` or `ports:` entry, because a grant is
    a translation to a publication and a request naming no container names no
    destination. A module's service adds the entrypoints its own file declares
    and, when it declares an API, the API — which is a control surface on its own
    publication and is never forwarded.

    **A `siblings:` entry's container gets one too**: a sibling is
    reached on its publication, because the host binds each container's
    publication and forwards the container's port to it — so a sibling with no
    publication has no address to answer on.
    """
    out: list[str] = []
    for entry in [*manifest.routes, *manifest.ports]:
        if entry.container not in out:
            out.append(entry.container)
    for entry in manifest.siblings:
        if entry.container not in out:
            out.append(entry.container)
    if source.kind == "module":
        module = modules_mod.read(str(source.module))
        entry = module.service(str(source.service))
        if entry is not None:
            for endpoint, _, _ in module.ingress_for(entry.name):
                if endpoint not in out:
                    out.append(endpoint)
            for endpoint, _, _ in module.tcp_ingress_for(entry.name):
                if endpoint not in out:
                    out.append(endpoint)
            if entry.api and publications.API not in out:
                out.append(publications.API)
            for endpoint in (
                getattr(entry, "tunnel_tls_entrypoint", ""),
                getattr(entry, "tunnel_entrypoint", ""),
            ):
                if endpoint and endpoint not in out:
                    out.append(endpoint)
    return out


def _allocate(resolved, record, manifest, config, source: Source,
              destinations: dict[str, str]) -> None:
    """Publications and route hosts, from the ranges the host declares.

    spec 7.4 and 4. One publication per container that gets one, allocated
    from `ingress.publication_range` and refused rather than shared, and one
    full host name per route base host with the track's own prefix in front of
    it. An instance's publications are its own, so two previews of one service
    are both routable at once.

    `destinations` is what `check_hosts` resolved before identity was touched:
    the same answer, asked once, so the name a route is allocated cannot
    disagree with the posture the record carries.
    """
    records = _others(record.service)
    wanted = _wanted(manifest, source)
    others = publications.held(records)
    instance_pubs = _instance_publications(record)
    owned_current = {port for port in record.publication.values() if port not in others}
    taken = (others | instance_pubs) - owned_current

    record.publication = publications.allocate(
        wanted, record.publication, taken, config.publication_range, record.service,
    )
    claim_route_hosts(
        record, resolved.track, destinations,
        holders=publications.host_holders(records, config),
        config=config,
    )
    record.route_destinations = dict(destinations)

    if resolved.escaped_ref:
        instance = record.instances.get(resolved.escaped_ref)
        if instance is not None:
            others = publications.held(records)
            other_instance_pubs = {
                port
                for name, inst in record.instances.items()
                if name != resolved.escaped_ref
                for port in inst.publication.values()
            }
            foreign = others | other_instance_pubs
            owned_current = {port for port in instance.publication.values() if port not in foreign}
            taken_instance = (taken | set(record.publication.values())) - owned_current
            instance.publication = publications.allocate(
                wanted, instance.publication,
                taken_instance,
                config.publication_range, f"{record.service}/{resolved.ref}",
            )


def _others(service: str) -> list:
    return [
        entry
        for entry in (registry.load(name) for name in registry.names())
        if entry is not None and entry.service != service
    ]


def _instance_publications(record) -> set[int]:
    return {
        port for instance in record.instances.values() for port in instance.publication.values()
    }


def _destinations(
    record, track, manifest: manifest_mod.Manifest, config, name: str
) -> dict[str, str]:
    """Every route label's destination, resolved once, by the resolver.

    `exposure.destinations` is the one function the mutator, the renderer's
    slice, the firewall's accept set and `soil --check`'s drift item ask, so the
    name a route is allocated and the posture the record carries cannot be two
    answers. `record` may be `None` — a service that does not exist yet has no
    record, and the derived default is the answer there.

    **The first answer STANDS** (tickets 293/294): a label the record already
    carries keeps the destination it was created under, so installing a module
    or editing a track re-postures services that do not exist yet and never a
    running fleet.
    """
    granted = overrides_mod.load(name)
    resolved = exposure.destinations(
        record,
        track,
        config.modules,
        set(granted.expose_tunnel) if granted else set(),
        [route.host for route in manifest.routes],
    )
    recorded = getattr(record, "route_destinations", None) or {}
    return {host: recorded.get(host, destination) for host, destination in resolved.items()}



def _check_base_host_prefixes(
    name: str, manifest: manifest_mod.Manifest, config
) -> None:
    prefixes = sorted(
        {
            track.host_prefix
            for track in (getattr(config, "tracks", ()) or ())
            if getattr(track, "host_prefix", "")
        }
    )
    for route in manifest.routes:
        for prefix in prefixes:
            if route.host.startswith(prefix):
                raise errors.GuardenError(
                    f"{name}: route base host {route.host!r} already starts with a "
                    f"configured track's non-empty host_prefix {prefix!r}; the final host "
                    f"is allocated as <host_prefix><base host>, so a base host must not "
                    f"carry a track prefix"
                )


def check_hosts(
    name: str, manifest: manifest_mod.Manifest, track, config, destinations: dict[str, str]
) -> dict[str, str]:
    """Every route host this manifest would claim, checked before identity.

    Same reason `edges.check` runs where it does: a claim refused after the user
    and the tree exist leaves a system account and a home behind on the way out,
    and the diagnostic the caller gets is the same either way.

    The names are RETURNED, not merely tried: `_converged` compares the record
    against them, so a record whose route host an older guarden allocated is
    repaired by the next ingest rather than left stale.
    """
    _check_base_host_prefixes(name, manifest, config)
    holders = publications.host_holders(_others(name), config)
    hosts: dict[str, str] = {}
    for route in manifest.routes:
        final = publications.claim_host(
            route.host,
            track.host_prefix,
            holders,
            name,
        )
        if (
            route.protocol != "tcp"
            and destinations.get(route.host) == exposure.EDGE
            and publications.host_under_tunnel_domain(config, final)
        ):
            raise errors.GuardenError(
                f"{name}: route host {final!r} is under tunnel_domain "
                f"{getattr(config, 'tunnel_domain', '')!r} and cannot be published on "
                f"the edge with a Let's Encrypt certificate"
            )
        hosts[route.host] = final
    return hosts


def claim_route_hosts(
    record, track, destinations: dict[str, str], holders: dict[str, str] | None = None,
    *, config,
) -> None:
    """Allocate every route host the record's routes imply, in place.

    **One writer for the name.** The record is the authority (spec 3.4): it is
    what `roots` renders, what `weedr share issue` grants, what `weedr service
    list` reports and what `twig` links to. A name derived at render time would
    be a second answer, and a grant could name a hostname the tunnel does not
    serve.

    The table is REPLACED rather than merged, because `destinations` is keyed to
    the manifest's routes: a base host the manifest dropped stops being claimed
    and stops being carried, so the record, the expose verbs and the drift item
    compute over one host set rather than an accumulating one (tickets
    293/294).

    `weedr expose set` calls this too, so a destination change and any host
    recalculation stay in one act.
    """
    if holders is None:
        holders = publications.host_holders(_others(record.service), config)
    record.route_hosts = {
        label: publications.claim_host(
            label,
            track.host_prefix,
            holders,
            record.service,
        )
        for label in destinations
    }


def _project_from(source: Source) -> str:
    """The project the `--from` source belongs to, never a path basename: under
    the new layout the staging directory's basename is a sha.

    **A tree names no project.** A tree the operator built — by hand or with
    the guided creator — is not a poke and belongs to no registered project,
    so the project's name is empty and the manifest's own `project:` is what
    the record carries. A tree that named a project would claim one the host
    has never registered.
    """
    if source.kind == "poke":
        return str(source.project)
    if source.kind == "tree":
        return ""
    record = registry.load(str(source.service))
    if record is None or not record.project:
        raise errors.GuardenError(
            f"--from {source.service} has no registry entry naming a project",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return record.project


def _check_url_names(manifest: manifest_mod.Manifest, roots: list[Path],
                     documents: list[manifest_mod.Manifest], environment: str) -> None:
    """The render's refusal of a taken `url:` name, made before anything is created."""
    if not any(edge.url for edge in manifest.needs):
        return
    schema: set[str] = set()
    variables: dict[str, set[str]] = {}
    for root, document in zip(roots, documents, strict=True):
        with _render_source(
            root, environment, [entry.source for entry in document.config_files]
        ) as staged:
            inputs = [staged / ".guarden", staged / "compose.yaml"]
            inputs += [staged / document.schema] if document.schema else []
            for source in inputs:
                within = [parent for parent in source.parents if staged in parent.parents]
                _refuse_links([*within, source])
                _refuse_links(source.rglob("*"))
            if document.schema:
                schema |= {key.name for key in secretschema.read(staged / document.schema).keys}
            for container, declared in render.declared_environment(staged).items():
                variables.setdefault(container, set()).update(declared)
    edges.check_urls(manifest, schema, variables)


def _installed_environment(name: str, escaped_ref: str | None = None) -> str:
    """The rendered variables, or nothing where the service put something else."""
    try:
        content = servicetree.read(units_dir(name, escaped_ref) / render.ENV_FILE)
        return (content or b"").decode("utf-8")
    except (errors.GuardenError, UnicodeDecodeError):
        return ""


def converge_edges(name: str, escaped_ref: str | None = None) -> list[str]:
    """The consumer's edges, made ready for a start: each `url:` edge follows a provider
    whose publication moved, and each database edge gets the role its ingest could not
    create.

    An instance's own variables stay as they are, because the edge record is per
    service: its URL and its firewall accept follow, and its next ingest renders the rest.
    """
    with conf.lock(f"record-{name}"):
        record = registry.load(name)
        if record is None:
            return []
        moved = edges.follow_publications(record)
        if moved:
            with conf.lock("registry"):
                registry.save(record, (0, users.group_id(GUARDEN_GROUP)))
        if not escaped_ref:
            _follow_ports(name, record)
        warnings = edges.provision_pending(record)
    if moved:
        try:
            firewall_mod.sync()
            firewall_mod.load_set()
        except errors.GuardenError as exc:
            warnings.append(
                errors.warn(f"{name}: the firewall does not follow the moved port yet: {exc}")
            )
    return warnings


def _follow_ports(name: str, record) -> None:
    """The recorded ports in the slot's environment file, and no other line of it."""
    ports = edges.recorded_ports(record)
    installed = _installed_environment(name)
    lines = []
    for line in installed.split("\n"):
        variable = line.partition("=")[0]
        lines.append(f"{variable}={ports[variable]}" if variable in ports else line)
    if "\n".join(lines) == installed:
        return
    path, owner = units_dir(name) / render.ENV_FILE, units.owner_of(record)
    servicetree.write(path, "\n".join(lines), TREE_MODE, owner)


def _deployed_hash(record, escaped_ref: str | None) -> str:
    """What THIS ref last deployed from: the instance's own tree under its
    ref, the service's own tree otherwise.

    The registry is one file per service and an instance's `create()` saves
    the service's record, so the hash has to be read where the deploy that
    wrote it recorded it — a single top-level field was answered by whichever
    deploy ran last, service or instance, and the loser re-deployed a tree
    nothing had changed (review finding 1, spec 5.3's idempotency).
    """
    if escaped_ref:
        instance = record.instances.get(escaped_ref)
        return (instance.source_hash if instance is not None else "") or ""
    return record.source_hash or ""


def _converged(
    record,
    resolved,
    manifest: manifest_mod.Manifest,
    project: str,
    source_hash: str = "",
    hosts: dict[str, str] | None = None,
    app: str = "",
) -> bool:
    if record.project != project or record.environment != resolved.track.name:
        return False
    if record.app != app:
        return False
    if source_hash and _deployed_hash(record, resolved.escaped_ref) != source_hash:
        return False
    if resolved.escaped_ref and resolved.escaped_ref not in record.instances:
        return False
    if hosts is not None and dict(record.route_hosts) != hosts:
        return False
    declared = dict.fromkeys(manifest.state, "state")
    declared.update(dict.fromkeys(manifest.bulk, "bulk"))
    if declared != {volume.name: volume.kind for volume in record.volumes.values()}:
        return False
    if any(
        not servicetree.is_directory(
            paths.volume(record.service, volumes.SUBVOLUME, volume, resolved.escaped_ref)
            / paths.SNAPSHOTS
        )
        or volumes.snapshots_planted(record.service, volume, resolved.escaped_ref)
        for volume in manifest.state
    ):
        return False
    return all(
        record.volumes[vol].config == paths.snapper_config(resolved.name, vol, resolved.escaped_ref)
        for vol in manifest.state
    )


def _repair(record, resolved) -> list[str]:
    """The tree of a service that is already converged, converged to the
    tree's rule (ticket 334).

    **What is repaired is the UNIT DIRECTORIES: the service's own and every
    instance's.** Those are the directories the INSTALLER made — the quadlet
    directory, the levels above it, and the drop-in directory an older guarden
    made under it — and it made them by `conf.write_file`'s
    `mkdir(parents=True)`, so they carry the
    mutator's umask and root's ownership. A host that ran an older guarden
    carries them that way, and nothing else repairs them: `_make_tree`'s walk
    owns the rest of the tree, and it runs on a create that is not converged.

    **Why not the whole tree.** The walk already owns the whole tree, and it
    reaches the unit directories too — so a repair that walked the whole tree
    would be a second statement of the tree's rule in a second place, and the
    two would drift. The repair is narrow because the INSTALLER is the only
    writer that made a directory wrong.

    **Why not the files.** A unit file's mode is the tree's `0700` like every
    other file under it (spec 2.1, ticket 320), and the one writer that makes a
    unit states it. What a converged create repairs is the thing the service
    cannot make for itself: a directory in its own home.

    **Whose mode wins: the tree's.** The tree's rule is `0700` to the service
    user (spec 2.1), and it is a rule about the ISOLATION BOUNDARY rather than
    about a convenience: `0700` on the service's tree is what stops every
    service user reading every other service's state volumes off the host
    filesystem. An operator who widened a directory under the home has widened
    the boundary, and a repair that did not put it back would leave the hole
    open — so the tree's rule wins, and the repair says what it changed so an
    operator who meant it can say so in a place guarden reads.

    The lines are NOTES and not warnings: a repair is the verb doing what it
    says, so the deploy exits `0` and the operator sees what was corrected.
    """
    owner = units.owner_of(record)
    repaired = volumes.give_back(record.service, record, owner)
    repaired += units.repair_unit_dirs(record.service, owner, sorted(record.instances))
    removed = units.drop_legacy_order(record.service, sorted(record.instances))
    lines = [f"repaired {path} to the service's own" for path in repaired]
    lines += [f"removed {path}" for path in removed]
    return lines


def _check_config_sources(
    directory: Path, manifest: manifest_mod.Manifest, tree: Path | None = None
) -> None:
    """A declared config template that is not in the tree is refused before identity.

    The same reason `edges.check` and `check_hosts` run where they do: a refusal
    after the user and the home exist leaves a system account behind on the way
    out. The renderer refuses the same file by name when it renders; this is the
    earlier and cheaper answer for a file that is not there at all, and it is the
    one that keeps a bad manifest from creating a service.

    The exclusion is judged tree-relative, as the copy judges it: `directory`
    is the app's own directory, so an app at `apps/web` whose source is
    `.config/app.yml` is copied (it is not at the tree's top level) and is
    accepted here; the same source at the tree root is dropped by the copy
    and refused here.
    """
    root = tree if tree is not None else directory
    try:
        app_relative = directory.relative_to(root)
    except ValueError:
        app_relative = Path(".")
    for entry in manifest.config_files:
        tree_relative = app_relative / entry.source
        if _excluded_from_source(tree_relative):
            raise errors.GuardenError(
                f"the manifest {manifest.source} declares the config file "
                f"{entry.source!r}, and it is one the copy into the home drops "
                f"(.config, .local, .ssh, .docker/config.json or a start-up "
                f"file at the tree's top level), so it would never be rendered "
                f"from the tree it was declared in"
            )
        if not (directory / entry.source).is_file():
            raise errors.GuardenError(
                f"the manifest {manifest.source} declares the config file {entry.source!r}, "
                f"and it does not exist in {directory}"
            )


def _make_tree(name: str, owner: tuple[int, int], escaped_ref: str | None = None) -> None:
    """The whole tree, `0700` to the service user, with no carve-out for the home.

    The `0700` is what the scheme rests on: without it every service user reads
    every other service's state volumes straight off the host filesystem, and the
    per-consumer credentials and the uid-matched firewall rules stop being
    controls and become decoration. A service is `0700` as a unit — home, state,
    bulk and every instance's volumes, unit files included — and **no config
    subvolume is ever created**, for any track, including a gitops-created
    production service.
    """
    tree = paths.service_tree(name)
    directories = [
        paths.service_home(name),
        paths.unit_dir(name),
        tree / volumes.SUBVOLUME,
        tree / volumes.BULK,
    ]
    if escaped_ref:
        directories += [
            paths.instance_home(name, escaped_ref),
            paths.instance_home(name, escaped_ref) / paths.QUADLET,
            paths.instance_tree(name, escaped_ref) / volumes.SUBVOLUME,
            paths.instance_tree(name, escaped_ref) / volumes.BULK,
        ]
    for directory in directories:
        servicetree.make_directory(directory, owner)
    home = paths.service_home(name)

    def excluded(relative: Path) -> bool:
        absolute = tree / relative
        return paths.SNAPSHOTS in absolute.parts or _in_podman_store(absolute, home)

    servicetree.own_tree(tree, owner, TREE_MODE, excluded)


def _check_volume_owners(manifest, name: str, granted) -> None:
    """The `[ownership]` grants a service's manifest cannot host, refused by name.

    A `state` volume is refused — its tree carries snapper's `.snapshots` and its
    image may chown its data, and whether an image chowns is not
    knowable before it runs — and so is a name the manifest does not declare,
    because a grant on no volume is a grant that does nothing.

    Asked before the identity and the volumes, so the exit leaves no system user
    and no subvolume behind on the way out.
    """
    declared = {volume: paths.STATE for volume in manifest.state}
    declared.update({volume: paths.BULK for volume in manifest.bulk})
    for volume in sorted(granted.volume_owners):
        if volume not in declared:
            raise errors.GuardenError(
                f"{name}: overrides.toml grants [ownership] on the volume {volume!r}, "
                f"which the manifest does not declare; the manifest names the volume and "
                f"the admin names the owner, and a grant on no volume is a grant the "
                f"operator would believe is in effect",
                errors.HOST_NOT_AS_ASSUMED,
            )
        if declared[volume] == paths.STATE:
            raise errors.GuardenError(
                f"{name}: overrides.toml grants [ownership] on the state volume "
                f"{volume!r}; a state volume is refused, because its tree carries "
                f"snapper's {paths.SNAPSHOTS} and its image may chown its data, "
                f"so an owner the service user does not hold is a chown that fails",
                errors.HOST_NOT_AS_ASSUMED,
            )


def _apply_volume_owners(manifest, name: str, granted,
                         escaped_ref: str | None) -> list[str]:
    """The `[ownership]` walk: a granted volume's tree handed to the admin's uid.

    Only the volumes a grant names are walked. A volume with no grant is the
    service's own, and it is the CREATE path's walk (`_make_tree`, and the
    volume's create) that puts it back — so a grant removed takes effect on the
    next deploy that is not converged. Walking every volume here would be a
    second statement of the tree's rule on the converged path, which is the
    thing `_repair` is narrow to avoid.

    `volumes.own_tree` walks only a tree whose root does not already carry the
    pair, which is what makes this cheap on a converged deploy.
    """
    declared = {volume: paths.STATE for volume in manifest.state}
    declared.update({volume: paths.BULK for volume in manifest.bulk})
    notes: list[str] = []
    for volume in sorted(granted.volume_owners):
        pair = users.owner_pair(granted.volume_owners[volume])
        if pair is None:
            raise errors.GuardenError(
                f"{name}: overrides.toml grants [ownership] on the volume {volume!r} "
                f"to uid {granted.volume_owners[volume]}, which /etc/passwd no longer "
                f"carries",
                errors.HOST_NOT_AS_ASSUMED,
            )
        notes += volumes.own_tree(
            paths.mount_source(name, declared[volume], volume, escaped_ref),
            pair,
        )
    return notes



def _source_hash(directory: Path, config_files=()) -> str:
    """The content hash of everything that determines the render, for the
    convergence check.

    **The whole staged tree, because the whole staged tree is the build's
    context.** `_copy_source` copies the tree into the home and `podman build`
    reads the home, so every file in the tree is a build input and not only
    the four the renderer reads: a Containerfile that COPYs `Cargo.toml` is
    changed by an edit to `Cargo.toml`, and a hash that did not see it would
    answer "converged" and skip the rebuild — the image would go on being the
    old one while the source had moved.

    Compare **source, not output**: a Containerfile build produces an image —
    hash the source files, not the built image. A compose render produces
    quadlets — hash the compose content, not the rendered quadlets.

    `deployed_sha` (the poke commit) is not: re-ingesting the same commit
    after editing the compose file is a change the operator made and the
    convergence check must see it.

    **The hash walks the tree the way the copy walks it**, and it skips the
    same things the copy skips: the podman store (which is in the home of a
    service the tree was read from, and is podman's rather than the source's),
    the snapper subtree, and the secret database the store holds.
    """
    import hashlib

    h = hashlib.sha256()
    for path in sorted(_tree_paths(directory)):
        if not path.is_file():
            continue
        h.update(path.relative_to(directory).as_posix().encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def _drop_stale_source(name: str, app: str, copied: set[Path]) -> None:
    """Take out of the home what an earlier deploy copied and this tree no longer ships.

    What was copied is read from the root-owned list beside the registry entry, so a
    file the service wrote itself stays. A home without a list was last deployed by a
    guarden that kept none: there, only the unit source and the manifests count.
    """
    home = paths.service_home(name)
    held = registry.load_source(name)
    if held is None:
        root = paths.app_root(home, app)
        quadlet = root / render.QUADLET_DIR
        places = {root / compose.COMPOSE_REL, *_manifest_yml_files(home)}
        if servicetree.is_directory(quadlet):
            places |= {quadlet / relative for relative in servicetree.files(quadlet)}
        held = {place.relative_to(home) for place in places}
    registry.save_source(name, held | copied)
    for relative in sorted(held - copied):
        servicetree.remove_file(home / relative, home)


def _copy_source(directory: Path, name: str, owner: tuple[int, int]) -> None:
    """The repository's whole staged tree into a home.

    A repository ships either `compose.yaml` at its root or `.guarden/quadlet/`
    and exactly one of them, and this is the copy that makes
    `add --from <service>` a copy of that service's manifest and unit source
    rather than a re-derivation of them.

    **The whole tree, not four files, because the build verb reads it.** The
    home is `podman build`'s context (spec 6.6), and a `COPY` resolves
    against the context directory: a Containerfile that says
    `COPY Cargo.toml Cargo.lock ./` needs those files IN the context, and a
    context of four files cannot satisfy it — the build died with `125` and
    `"/Cargo.toml": no such file or directory` (measured, ticket 317). So the
    tree is copied whole, and the tree's own layout is unchanged.

    **What is not copied: the podman store, the podman configuration directory
    and the snapper subtree.** The store is podman's — it holds the image
    layers and the per-user secret database in cleartext, and a source read
    from another service's home (`add --from <service>`) carries that
    service's store, so copying it whole would copy another service's
    credential material into the new one. The configuration directory holds
    the RENDERED units of the service the tree was read from, which are that
    service's own and not its source's. The guard below walks the same
    `.snapshots` the service walk skips, because the home is not snapshotted
    today and a build context that carried snapper's read-only subvolume
    would be a context `podman build` cannot copy.

    **A file that is not copied is not in the context, and that is not the
    same as being excluded from it.** The exclusion in the context's own
    ignore file is a second thing and is written at BUILD time
    (`weedr._build`), because the home's store grows after this copy and a
    copy-time exclusion would be a statement about the past.

    **A link is carried and never followed**, on either side: the source is a
    tree a POKE brought in or another service's home, and the target is the
    service's own.
    """
    servicetree.copy(
        directory,
        paths.service_home(name),
        owner,
        skip=_excluded_from_source,
        directory_mode=SOURCE_DIRECTORY_MODE,
        from_anywhere=True,
    )


_PODMAN_STORE_PARTS = paths.PODMAN_STORE.parts
_PODMAN_CONFIG_PARTS = paths.QUADLET.parts[:2]


def _tree_paths(directory: Path, excluded=None):
    """Every path under `directory` that is the source's, pruning the rest.

    The podman store and the snapper subtree are pruned at the directory
    before they are walked: a home can hold millions of overlay entries, and
    materialising them just to skip each one is how an ingest ran out of
    memory.

    `excluded` maps a path RELATIVE to `directory` to whether it is the host's;
    the default is `_excluded_from_source`, which is right when `directory` is
    a service home. A caller walking a tree ABOVE the home passes its own.
    """
    check = excluded or _excluded_from_source
    for root, directories, files in os.walk(directory):
        relative = Path(root).relative_to(directory)
        directories[:] = [
            name
            for name in directories
            if not check(relative / name if relative.parts else Path(name))
        ]
        yield Path(root)
        for name in files:
            entry = relative / name if relative.parts else Path(name)
            if check(entry):
                continue
            yield Path(root) / name


_HOME_TOP_LEVEL = frozenset({".config", ".local", ".ssh"})
_HOME_STARTUP_FILES = frozenset(
    {
        ".profile",
        ".bash_profile",
        ".bash_login",
        ".bashrc",
        ".bash_logout",
        ".pam_environment",
    }
)


def _excluded_from_source(relative: Path) -> bool:
    """Whether a path in the source tree is the host's and not the source's.

    The podman store holds the image layers and the per-user secret database
    in cleartext, and the podman configuration directory holds the RENDERED
    units of the service the tree was read from. Neither is the source's, and
    a tree read from a service's own home carries both.

    **At the home's top level only**, the user's own configuration trees and
    start-up files are excluded too: `.config`, `.local` and `.ssh` hold
    what the service user's manager, shell and tools load from the home,
    and a repository that ships them there would have the host run its
    files without loom ever seeing them. Of `.docker` only `config.json`
    is excluded — a build without `--from` reads the home, and the rest of
    that tree is build input. The exclusion is at copy time into the home;
    the build context is a separate copy of the staged tree and keeps
    whatever a Containerfile actually copies.
    """
    parts = relative.parts
    if paths.SNAPSHOTS in parts:
        return True
    if parts[: len(_PODMAN_STORE_PARTS)] == _PODMAN_STORE_PARTS:
        return True
    if parts[: len(_PODMAN_CONFIG_PARTS)] == _PODMAN_CONFIG_PARTS:
        return True
    if parts and parts[0] in _HOME_TOP_LEVEL:
        return True
    if parts[:2] == (".docker", "config.json"):
        return True
    if len(parts) == 1 and parts[0] in _HOME_STARTUP_FILES:
        return True
    return False


def write_build_exclusions(home: Path, owner: tuple[int, int]) -> None:
    """Guarden's exclusion into the context's own ignore file, for both of the
    names podman reads.

    **The exclusion is written at BUILD time and not at copy time**, because
    the home's podman store grows after the copy — the store is podman's, it
    holds the image layers, and a copy-time statement about it would be a
    statement about the past. The build is the moment the context is read.

    **The source's own patterns are kept, and guarden's come after them.**
    The source owns what the build does not see (spec 6.6), so its patterns
    are the context's own; and the LAST matching pattern wins (measured on
    podman 5.7.0: `*.txt` then `!plain.txt` re-includes the file), so guarden's
    lines last means a source-side `!` negation cannot re-include the store.

    **Both names carry BOTH halves, and that is the whole subtlety.** Podman
    reads `.containerignore` in preference to `.dockerignore` and never
    consults the second when the first is present (measured). So:

    - guarden writes **both** names, because a source that ships only
      `.containerignore` would otherwise have guarden's `.dockerignore`
      ignored entirely, and the store would go into the image;
    - and **the source's patterns go into BOTH**, because writing guarden's
      block alone into `.containerignore` would silently DROP the source's
      narrowing — the `.dockerignore` would never be read at all, and the
      source's own exclusion would stop holding. Measured: a context whose
      `.dockerignore` excluded `Cargo.toml` and whose `.containerignore` held
      only guarden's block built the image WITH `Cargo.toml` in it.

    So each name is written with the source's patterns of BOTH names first and
    guarden's block last. A source that ships one of them therefore keeps its
    narrowing under either name, and the union of the two is what the build
    sees.

    **The merge is idempotent.** A build that runs twice, or a home that was
    copied from another service's home, must not accumulate guarden's block
    twice: the marker line is where guarden's part begins, and everything from
    there on is replaced.

    **The file is written by root and made readable by the service user**,
    which is the uid the build runs as. The home is `0700` to that user, so
    the mode that matters is the file's own.
    """
    guarden_lines = [BUILD_MARKER, *BUILD_EXCLUSIONS]
    source_lines: list[str] = []
    seen: set[str] = set()
    for name in BUILD_IGNORE_NAMES:
        content = servicetree.read(home / name)
        if content is None:
            continue
        try:
            body = content.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for line in _source_ignore_lines(body):
            if line not in seen:
                seen.add(line)
                source_lines.append(line)
    for name in BUILD_IGNORE_NAMES:
        body = "\n".join([*source_lines, *guarden_lines]) + "\n"
        servicetree.write(home / name, body, IGNORE_MODE, owner)


def _source_ignore_lines(body: str) -> list[str]:
    """The source's own patterns, with guarden's previous block removed.

    The marker is where guarden's part begins, so a file that already carries
    one is truncated there and the source's part is kept — which is what makes
    the merge idempotent and what keeps a service that edits its own home's
    ignore file from accumulating guarden's block on every build.
    """
    lines: list[str] = []
    for line in body.splitlines():
        if line.strip() == BUILD_MARKER:
            break
        lines.append(line)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _reap_staging(parent: Path) -> None:
    """Take the staging trees whose creator run no longer answers — best effort.

    The `rmtree` this replaces deleted `render-source/<source>` whatever another
    run was doing with it — the whole of the race — and this keeps only trees
    whose named creator is gone: a run's tree is named after the pid that staged
    it, so while that pid answers, its tree is never a candidate (`kill(pid, 0)`
    answers across uids, so `EPERM` means alive too), and an entry that is not
    `<pid>-<random>` at all is a leftover of the shared layout this replaces
    (where `render-source/<source>` *was* the tree).

    **The pid check is about the creator and proves nothing about who is reading
    the tree.** The reader is not the run: `units.render_units` runs `loom` under
    `runuser`, in a session of its own and with nothing tying its life to a
    parent that cannot end it any more — so a mutator
    SIGKILLed mid-render (the OOM killer is the realistic one; it takes the
    parent and leaves the child) leaves that `loom` orphaned and still reading a
    tree whose creator pid no longer answers, and the next run to stage from
    this source takes the tree from under it. The per-invocation tree closes the
    race ticket 301 names — one live run `rmtree`ing the tree another live run
    holds — and this is what remains after it: an unclean parent death first,
    never a concurrent run.

    The reap is deliberately one-sided when it cannot decide either way, which
    makes it best effort in both: a creator pid the kernel has handed to some
    long-lived process since keeps its dead run's tree here for good (nothing
    else bounds this directory) — the better of the two failures, because the
    other one is deleting a tree someone is reading.
    """
    for entry in list(parent.iterdir()):
        creator, sep, _rest = entry.name.partition("-")
        if sep and creator.isdigit():
            try:
                pid = int(creator)
                if pid == os.getpid():
                    continue
                os.kill(pid, 0)
                continue
            except ProcessLookupError:
                pass
            except PermissionError:
                continue
            except (OverflowError, ValueError):
                pass
            except OSError:
                continue
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)


def _manifest_yml_files(root: Path) -> list[Path]:
    if root.is_symlink():
        raise errors.GuardenError(
            f"the manifest tree {root} is a symbolic link; manifests must be regular files"
        )
    if not root.is_dir():
        return []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        relative = base.relative_to(root)
        for directory in list(dirnames):
            if directory == ".guarden" and (base / directory).is_symlink():
                raise errors.GuardenError(
                    f"the manifest directory {base / directory} is a symbolic link; "
                    f"manifests must be regular files"
                )
        dirnames[:] = sorted(
            directory
            for directory in dirnames
            if not _excluded_from_source(
                relative / directory if relative.parts else Path(directory)
            )
        )
        for name in sorted(filenames):
            path = base / name
            if (
                ".guarden" in path.relative_to(root).parts
                and (
                    (name.startswith("service.") and name.endswith(".yml"))
                    or name.endswith(".service.yml")
                )
            ):
                found.append(path)
    return found


def _manifest_file_stat(path: Path) -> os.stat_result | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise errors.GuardenError(
            f"the manifest {path} could not be inspected: {exc.strerror}"
        ) from exc
    if stat.S_ISLNK(info.st_mode):
        raise errors.GuardenError(
            f"the manifest {path} is a symbolic link; a manifest must be a regular file"
        )
    if not stat.S_ISREG(info.st_mode):
        raise errors.GuardenError(
            f"the manifest {path} is not a regular file; a manifest must be a regular file"
        )
    return info


def _read_manifest_text(path: Path) -> str:
    content = servicetree.read(path)
    if content is None:
        raise errors.GuardenError(
            f"the manifest {path} is gone or not a regular file", errors.HOST_NOT_AS_ASSUMED
        )
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise errors.GuardenError(
            f"the manifest {path} is not UTF-8: {errors.oneline(str(exc))}"
        ) from exc


def _resolve_manifest_domain(path: Path, domain: str) -> None:
    info = _manifest_file_stat(path)
    if info is None:
        return
    text = _read_manifest_text(path)
    updated = manifest_mod.resolve_route_hosts(text, path, domain)
    if updated == text:
        return
    servicetree.write(path, updated, stat.S_IMODE(info.st_mode), (info.st_uid, info.st_gid))


def _refuse_symlinked_manifests(root: Path) -> None:
    for path in _manifest_yml_files(root):
        _manifest_file_stat(path)


def _resolve_home_manifests(home: Path, domain: str) -> None:
    manifest_paths = _manifest_yml_files(home)
    for path in manifest_paths:
        _resolve_manifest_domain(path, domain)
    for path in manifest_paths:
        if manifest_mod.has_domain_placeholder(_read_manifest_text(path), path):
            raise errors.GuardenError(
                f"the manifest {path} still contains {manifest_mod.DOMAIN_PLACEHOLDER} "
                f"after [host] domain substitution; set [host] domain in guarden.toml and "
                f"resolve every manifest placeholder before deploying"
            )


def _flatten_one_service(
    staged: Path,
    tree: Path,
    shipped: list[apps_mod.App],
    environment: str | None = None,
    domain: str = "",
) -> None:
    """Flatten all apps' containers into the root quadlet dir and write the combined manifest.

    A `one-service` tree ships each app's containers in its own `.guarden/quadlet/`
    and its own manifest in its own `.guarden/service.yml`. The renderer reads
    one manifest and one quadlet directory, so this function copies every
    `.container` and `.pod` file from every app into the root's `.guarden/quadlet/`
    and writes a combined manifest at the root's `.guarden/service.yml`.
    """
    quadlet = staged / ".guarden" / "quadlet"
    quadlet.mkdir(parents=True, exist_ok=True)
    seen: dict[str, Path] = {}
    for app in shipped:
        app_quadlet = tree / app.root.relative_to(tree) / ".guarden" / "quadlet"
        if not app_quadlet.is_dir():
            continue
        for src in sorted(app_quadlet.glob("*.container")):
            dst = quadlet / src.name
            if dst.name in seen and seen[dst.name] != src:
                raise errors.GuardenError(
                    f"the apps {apps_mod._app_or_root(app.name)} and "
                    f"{apps_mod._app_or_root(seen[dst.name].parent.parent.name)} "
                    f"both ship a container called {src.name!r}, and a container name "
                    f"must be unique within a service",
                    errors.REJECTED_INPUT,
                )
            seen[dst.name] = app.root
            shutil.copy2(src, dst, follow_symlinks=False)
        for src in sorted(app_quadlet.glob("*.pod")):
            dst = quadlet / src.name
            if dst.name in seen and seen[dst.name] != src:
                raise errors.GuardenError(
                    f"the apps {apps_mod._app_or_root(app.name)} and "
                    f"{apps_mod._app_or_root(seen[dst.name].parent.parent.name)} "
                    f"both ship a pod unit called {src.name!r}",
                    errors.REJECTED_INPUT,
                )
            seen[dst.name] = app.root
            shutil.copy2(src, dst, follow_symlinks=False)
    documents = [
        manifest_mod.read(_manifest_in(app.root, environment), domain=domain)
        for app in shipped
    ]
    combined = manifest_mod.combine(documents, staged)
    manifest_path = staged / manifest_mod.MANIFEST_REL
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(manifest_mod._dump(combined), encoding="utf-8")


def _refuse_links(paths_read: Iterable[Path]) -> None:
    """Refuse a render input that is not a file or a directory of the source's own.

    A refusal names the path alone: what a link points at is not the source's to read.
    """
    for path in paths_read:
        if path.is_symlink() or (path.exists() and not path.is_file() and not path.is_dir()):
            raise errors.GuardenError(
                f"the render source carries a symlink or a special file at {path}, and root "
                f"reads and stages it, so only regular files and directories are accepted",
                errors.REJECTED_INPUT,
            )


@contextmanager
def _render_source(
    directory: Path, environment: str | None, config_files=()
) -> Iterator[Path]:
    """The render inputs where `loom` — running as `guarden` — can read them.

    `units.install` hands its source to `loom` through `runuser -u guarden`,
    and a source inside a service's own tree is `0700` to that
    service (`TREE_MODE`, spec 2.1): the renderer got `EACCES`, `Path.is_file()`
    swallowed it as "not there", and `render` answered that a manifest which is
    present "does not exist" (measured 2026-10-18, `weedr service add
    myapp-staging --from myapp-production`, whose source is production's home —
    and the same failure waits behind the home-fallback in `_manifest_directory`,
    a second `ingest` whose staging tree has already been removed).

    So a source a renderer cannot enter is staged first, exactly as a poke's
    staging tree has always been: the app's inputs, its schema and what that imports,
    root-owned and `0755`, where the renderer is only a reader. Only a source
    under `services/` is staged — a staging tree, a module's shipped source and
    a template are root-owned and readable already.

    `environment` is the track being rendered and not the source's own: `add
    <x>-staging --from <x>-production` renders the staging manifest, and it is
    that manifest's schema which has to be here.

    **The stage mirrors the home's layout, and yields the app's directory
    inside it.** A schema `@import` resolves against the tree the schema sits
    in, and an app in `apps/web/` importing the tree-root schema reaches
    outside the app's own `.guarden/` — the one directory this staging used to
    copy. Mirroring the home keeps every imported file at the relative path the
    import names, so the confinement the parser applies at the staged path is
    the confinement it applied in the home.

    **The tree belongs to the invocation that staged it and is gone when that
    invocation ends**, because nothing that reads it needs the path to be
    stable. There is one consumer: `units.install` → `render_units` → `loom
    render <source>`, reading this tree for the length of one render, and
    nothing after it. `_source_hash` hashes the **original** directory (a poke's
    staging tree or the source's own home, by design — 00d0150), never this
    copy; `_manifest_directory` resolves a manifest from the source directory or
    the service's home, also never this copy; and no registry field, diagnostic
    or printed line names where the inputs were staged from. So two runs from
    one source have no reason to see the same path, and the way they stop
    deleting each other's tree out from under a read is to not share one:
    `render-source/<source>/<pid>-<random>`, created by `mkdtemp` (which cannot
    hand the same name to two runs) and removed in this function's `finally`,
    including when the copy it was staging failed.

    A lock keyed on the source was the other shape and is the wrong one. spec
    3.5 enumerates the lock names and their order, and `conf._rank` refuses a
    name outside that table, so it would be a spec change to the contract; it
    would serialise two independent adds behind one whole render to protect a
    tree nothing keeps; and it would still leave a killed run's tree behind,
    which is what `_reap_staging` takes over — best effort, and on the terms
    its own docstring states.
    """
    sources = [Path(source) for source in config_files]
    if paths.SERVICES in directory.parents:
        relative = directory.relative_to(paths.SERVICES)
        parent = paths.RENDER_SOURCE / relative.parts[0]
        home = paths.SERVICES / relative.parts[0] / "home"
        try:
            app_relative = directory.relative_to(home)
        except ValueError:
            home = directory
            app_relative = Path(".")
    elif paths.STAGING in directory.parents:
        parent = paths.RENDER_SOURCE / "staged"
        home = secretschema._tree(directory / ".guarden" / "service.yml", None)
        app_relative = directory.relative_to(home)
    else:
        yield directory
        return
    schema_texts: dict[Path, str] = {}
    schema = _schema_in(directory, environment)
    if schema is not None:
        schema_texts = {
            source.relative_to(home): text
            for source, text in secretschema.sources(schema, root=home).items()
        }
    parent.mkdir(parents=True, exist_ok=True)
    os.chmod(parent, 0o755)
    _reap_staging(parent)
    stage = Path(tempfile.mkdtemp(prefix=f"{os.getpid()}-", dir=parent))
    try:
        (stage / app_relative).mkdir(parents=True, exist_ok=True)
        present = servicetree.names(directory)
        for relative_input in (".guarden", "compose.yaml", *map(str, BUILD_INPUTS)):
            if relative_input in present:
                servicetree.copy(
                    directory / relative_input, stage / app_relative / relative_input, (0, 0)
                )
        staged_dirs: set[Path] = set()
        for source in sources:
            if source.parent in staged_dirs:
                continue
            staged_dirs.add(source.parent)
            for name in servicetree.names(directory / source.parent):
                candidate = source.parent / name
                if servicetree.is_regular(directory / candidate):
                    servicetree.copy(
                        directory / candidate, stage / app_relative / candidate, (0, 0)
                    )
        _refuse_links([stage, *sorted(stage.rglob("*"))])
        for relative_source, text in schema_texts.items():
            target = stage / relative_source
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode())
        for path in [stage, *stage.rglob("*")]:
            os.chmod(path, 0o755 if path.is_dir() else 0o644)
        yield stage / app_relative
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _schema_in(directory: Path, environment: str | None) -> Path | None:
    """The schema file the manifest of this render names, if it is there.

    Only the one key is read: a route host may still carry the domain placeholder
    that the whole parser refuses, and a manifest that is wrong is the renderer's
    to refuse.
    """
    path = _manifest_in(directory, environment)
    try:
        document = yaml.safe_load(_read_manifest_text(path))
    except (errors.GuardenError, UnicodeDecodeError, yaml.YAMLError):
        return None
    if not isinstance(document, dict):
        return None
    named = manifest_mod._schema(document.get("schema"), path)
    return directory / named if named and (directory / named).is_file() else None


def _ensure_admin_units(uid: int) -> None:
    """Reconcile the existence of podman's uid-scoped search path and create
    nothing in it: a regenerated unit must not clobber a root-owned drop-in, which is
    what that path being searched after the home's own directory buys.

    **The path's own directories are created with a stated mode**, because the
    generator walks them as the service user: a directory the umask made
    `0700` would be invisible to the very uid the units are for, and a
    `0750` one would refuse the edge and every other uid the generator may
    run as. `0755` on the way down and `0644` on the file inside is what the
    probe measured (`probe-quadlet-dropins.md` rows 8 and 10).

    Nothing inside the uid's own directory is created, read or removed here:
    the admin's own `90-admin.conf` is the human's file, and the one file
    guarden writes in there is written where it is written — by the install,
    with the name it has.

    **This is the mutator's half of the admin path, and the renderer reads
    the directory too**. `render._dropins` merges every `*.conf`
    in a unit's drop-in directory into the unit before generation, so an
    operator's `MemoryMax=` reaches the rendered unit. That read is the
    renderer's and not this function's: the mutator reconciles the EXISTENCE
    of the path and writes the one file it owns, and it neither copies the
    admin's file in from somewhere else nor stages a copy of it anywhere.
    The admin path is the only path to an admin's unit, and there is no
    staging copy of it.
    """
    for parent in paths.admin_parents():
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, ADMIN_UNITS_MODE)
    target = paths.ADMIN_UNITS / str(uid)
    if not target.exists():
        target.mkdir(parents=True, exist_ok=True)
        os.chmod(target, ADMIN_UNITS_MODE)


def units_dir(name: str, escaped_ref: str | None = None) -> Path:
    home = paths.service_home(name)
    if escaped_ref:
        home = home / escaped_ref
    return home / paths.QUADLET


def units_of(name: str, escaped_ref: str | None = None) -> list[str]:
    directory = units_dir(name, escaped_ref)
    if not directory.is_dir():
        return []
    return sorted(path.stem for path in directory.glob("*.container"))


def pods_of(name: str, escaped_ref: str | None = None) -> list[str]:
    """The pod units this service's own directory declares."""
    directory = units_dir(name, escaped_ref)
    if not directory.is_dir():
        return []
    return sorted(path.stem for path in directory.glob("*.pod"))


def refuse_legacy_volumes(name: str, escaped_ref: str | None = None) -> None:
    """Refuse a `state` volume whose data is at the root, at the START and not
    only at the ingest.

    **Why the start needs it too.** The mutator refuses at ingest, so a fresh
    deployment never carries the wrong shape. But a service deployed before
    this change has a volume with its data at the root, and the operator who
    re-runs `weedr service start` on it gets the container's own answer: the
    image's chown error, in a container's log, naming nothing that can be
    acted on. The refusal here is the same one the mutator makes, and it
    names the volume, the payload directory and the work.

    **The volumes are the service's own, read from its registry.** A service
    that declares no `state` volume has nothing to refuse, and a service whose
    registry entry is gone has nothing to read and nothing to refuse.
    """
    record = registry.load(name)
    if record is None:
        return
    for vol in record.volumes.values():
        if vol.kind != "state":
            continue
        volumes.refuse_root_data(name, vol.name, escaped_ref)


def ensure_volumes(
    name: str,
    record,
    track,
    escaped_ref: str | None = None,
) -> None:
    """Ensure declared volume directories exist for template-created services
    that never went through ingest's volume provisioning.

    Idempotent: volumes that already exist are left alone. State volumes get
    btrfs subvolumes + snapper configs; bulk volumes get plain subvolumes.
    They belong to the service user, and retention comes from the track's
    defaults.
    """
    homes = [paths.service_home(name)]
    if escaped_ref:
        homes.insert(0, paths.instance_home(name, escaped_ref))
    manifest = None
    for home in homes:
        root = paths.app_root(home, record.app)
        mp = _manifest_in(root)
        if mp.is_file():
            with _render_source(root, record.environment) as staged:
                manifest = manifest_mod.read(staged / mp.relative_to(root))
            break
    if manifest is None:
        return

    retention = volumes.retention_from(track, overrides_mod.Overrides())
    owner = units.owner_of(record)

    for vol in manifest.state:
        target = paths.volume(name, volumes.SUBVOLUME, vol, escaped_ref)
        if not target.exists():
            volumes.create_state(name, vol, retention, owner, escaped_ref)
    for vol in manifest.bulk:
        target = paths.volume(name, volumes.BULK, vol, escaped_ref)
        if not target.exists():
            volumes.create_bulk(name, vol, owner, escaped_ref)


def ensure_owner_line(name: str, escaped_ref: str | None = None) -> None:
    """Probe what the record does not answer yet, record it, and put guarden's
    `UserNS=` line where the generator reads it, before the units are started.

    `weedr service start` calls this in front of `start_units`. A first start
    probes each DISTINCT image the installed units name, as the service user,
    writes the answers into the registry — `owner_uid`/`owner_gid` for a
    service whose units name one image, those plus a per-unit `owner_units` map
    when they name several — and re-renders so the POD's drop-in carries the
    `UserNS=keep-id:uid=...,gid=...` of the one pair its containers agree on
    before the containers are started. A service whose images disagree is
    refused, because a pod shares one user namespace. The line is rendered,
    never hand-written, so the refusal of a repository's own `Userns=` is
    untouched (spec 6.3), and a unit whose image cannot be read or resolved
    raises the probe's one line rather than being skipped.

    **The line is a DROP-IN on the pod, and not a line in either base unit**
    (`<pod>.pod.d/50-guarden-keepid.conf` in the uid-scoped search path). The
    pod's base unit carries no `UserNS=` line at all, which is what makes the
    pin survive a regeneration of the unit and lets an admin's own
    `90-admin.conf` override it by name order alone.

    A later start finds every unit answered and does not probe again, and
    re-renders when the drop-in guarden owns does not hold exactly the line the
    record renders for that unit — so the line is stable across starts,
    re-renders and re-ingests, an edited record is rendered through rather than
    overwritten by a second probe, a unit a re-ingest added (or an image that
    changed) is the probe's condition again, and a record with the probe
    removed is probed again.

    A matching drop-in does not suppress a module upgrade: a module-installed
    service also re-renders when the shipped module source's wanted container
    set, source fingerprint, or host-path mount allows differ from what is
    installed. The drop-in remains the pin-only condition for ordinary services.
    """
    record = registry.load(name)
    if record is None:
        raise errors.GuardenError(
            f"{name} has no registry entry, so there is nothing to start",
            errors.HOST_NOT_AS_ASSUMED,
        )
    plan = _owner_plan(name, record, escaped_ref)
    if plan:
        probed = {reference: probe_image(name, record, reference) for reference in plan}
        with conf.lock(f"record-{name}", "registry"):
            current = registry.load(name)
            if current is None:
                raise errors.GuardenError(
                    f"{name} lost its registry entry while its image user was being probed",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            _record_owners(current, name, escaped_ref, probed)
            registry.save(current, (0, users.group_id(GUARDEN_GROUP)))
        record = current
    unit_images = _installed_images(name, escaped_ref)
    pin = render.pin_of(
        [
            (stem, image, record.answer_for(stem, image))
            for stem, image in sorted(unit_images.items())
        ]
    )
    if pin is not None:
        for path in sorted(units_dir(name, escaped_ref).glob("*.container")):
            unit = unitsource.parse(path)
            render.refuse_pinned_user(unit, pin, f"{name}: the unit {path.name}")
    if (
        not _carries_pod_pin(name, escaped_ref, record)
        or _module_render_needed(name, record, escaped_ref)
    ):
        with _unit_source(name, record, escaped_ref) as source:
            units.install(source, name, escaped_ref)


def _module_render_needed(name: str, record, escaped_ref: str | None) -> bool:
    if not record.installed_by:
        return False
    shipped = modules_mod.source_of(record.installed_by, name)
    if not _manifest_in(shipped).is_file():
        return False
    quadlet = shipped / ".guarden" / "quadlet"
    if quadlet.is_dir():
        wanted = sorted(path.stem for path in quadlet.glob("*.container"))
        directory = units_dir(name, escaped_ref)
        installed = (
            sorted(path.stem for path in directory.glob("*.container"))
            if directory.is_dir()
            else []
        )
        if wanted != installed:
            return True
    granted = overrides_mod.load(name).mounts
    if any(mount not in granted for mount in units.host_mounts(shipped)):
        return True
    if any(mount in units.RETIRED_MOUNTS.get(name, ()) for mount in granted):
        return True
    return record.source_hash != units.module_source_hash(shipped)


ROOT_DECLARATIONS = frozenset({"", "0", "root"})


def _units_in(directory: Path) -> dict[str, unitsource.Unit]:
    return {
        path.stem: unitsource.parse(path) for path in sorted(directory.glob("*.container"))
    }


def _images_of(name: str, declared: dict[str, unitsource.Unit]) -> dict[str, str]:
    """The image each unit names, or the reference this service's build tags."""
    return {
        stem: (unit.one("Container", "Image") or "").strip() or images.reference_for(name)
        for stem, unit in declared.items()
    }


def _built_images(
    directory: Path, manifest: manifest_mod.Manifest, images_named: dict[str, str]
) -> set[str]:
    """The images this tree builds, which are not there to be read before the build."""
    built = {entry.image for entry in manifest.build}
    compose_file = directory / compose.COMPOSE_REL
    if compose_file.is_file():
        declared = compose.services(compose.document(compose_file), compose_file)
        built |= {
            images_named[stem]
            for stem, body in declared.items()
            if "build" in body and stem in images_named
        }
    return built


def refuse_image_users(
    name: str,
    record,
    declared: dict[str, unitsource.Unit],
    images_named: dict[str, str],
    candidates: dict[str, str] | None = None,
) -> None:
    """What a start would refuse about the images' users, asked while the old version runs.

    `candidates` maps an image to the tag its build has just made. The answers are not
    recorded: the start reads them from the image it runs.
    """
    candidates = candidates or {}
    probed: dict[str, tuple[int, int]] = {}
    answers = []
    for stem, image in sorted(images_named.items()):
        pair = None if image in candidates else record.answer_for(stem, image)
        if pair is None:
            if image not in probed:
                tag = candidates.get(image, image)
                try:
                    probed[image] = probe_image(name, record, tag)
                except errors.GuardenError as exc:
                    raise errors.GuardenError(
                        exc.message.replace(tag, image), exc.code
                    ) from None
            pair = probed[image]
        answers.append((stem, image, pair))
    pin = render.pin_of(answers)
    if pin is not None:
        for stem, unit in sorted(declared.items()):
            render.refuse_pinned_user(unit, pin, f"{name}: the unit {stem}.container")


def _is_root_declaration(declared: str) -> bool:
    """Whether `Config.User` declares container root, in any of its spellings."""
    return declared.partition(":")[0] in ROOT_DECLARATIONS


def _installed_images(name: str, escaped_ref: str | None) -> dict[str, str]:
    """Every installed unit and the image it names, keyed by unit.

    The probe's question is per unit: two units of one service may
    name two images, and each image's user is its own answer, so this is the
    lookup the plan and the record are both built from — not the first file the
    directory hands back. A unit that names no image is answered the reference
    its own build tags (images.reference_for), which is the fallback the
    single-image probe gave the whole directory.
    """
    return _images_of(name, _units_in(units_dir(name, escaped_ref)))


def _owner_plan(name: str, record, escaped_ref: str | None) -> list[str]:
    """The images a probe still owes this record, and `[]` when it owes none.

    Not probed at all (`owner_uid is None`) is every distinct image in the
    directory; after that, only the units the record does not answer: one it
    holds no entry for, or one whose `Image=` has changed since its pair was
    read from that image.
    """
    unit_images = _installed_images(name, escaped_ref)
    if record.owner_uid is None or record.owner_gid is None:
        return sorted(set(unit_images.values())) or [images.reference_for(name)]
    return sorted(
        {image for stem, image in unit_images.items() if record.answer_for(stem, image) is None}
    )


def _record_owners(current, name: str, escaped_ref: str | None,
                   probed: dict[str, tuple[int, int]]) -> None:
    """Write the probe's answers into the record: the service-level anchor and,
    when the units name more than one image, the per-unit map the renderer
    answers each unit from.

    Two shapes on purpose. A service whose units name one image keeps exactly
    the record it has always had — `owner_uid`/`owner_gid`, the drift anchor
    (ticket 277) and the field an operator edits by hand — plus `owner_image`,
    so a unit that later names another image is the probe's condition again
    rather than a unit that pair answers. Only a service whose units DISAGREE
    grows `owner_units`, and its anchor stays the first unit's pair, so the
    single-number fields never disappear and never change meaning.
    """
    unit_images = _installed_images(name, escaped_ref)
    pairs: dict[str, tuple[str, int, int]] = {}
    for stem, image in sorted(unit_images.items()):
        if image in probed:
            uid, gid = probed[image]
        else:
            held = current.answer_for(stem, image)
            if held is None:
                raise errors.GuardenError(
                    f"{name}: the registry entry holds no probed image user for the unit "
                    f"{stem} after the probe, so that unit's line has no source",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            uid, gid = held
        pairs[stem] = (image, uid, gid)
    render.pin_of(
        [(stem, image, (uid, gid)) for stem, (image, uid, gid) in pairs.items()]
    )
    if pairs and len({image for image, _, _ in pairs.values()}) > 1:
        image, uid, gid = pairs[sorted(pairs)[0]]
        current.owner_uid, current.owner_gid = uid, gid
        current.owner_image = image
        current.owner_units = {
            stem: registry.OwnerUnit(image=owned, uid=owned_uid, gid=owned_gid)
            for stem, (owned, owned_uid, owned_gid) in sorted(pairs.items())
        }
        return
    if pairs:
        image, uid, gid = next(iter(pairs.values()))
    else:
        image = images.reference_for(name)
        uid, gid = probed[image]
    current.owner_uid, current.owner_gid = uid, gid
    current.owner_image = image
    current.owner_units = {}


def probe_image(name: str, record, reference: str) -> tuple[int, int]:
    """The uid and gid THIS image declares, read at first start — one image at
    a time, because a service's units may name several.

    `podman image inspect` gives `Config.User` — a number, a `uid:gid`, a name,
    or nothing — and every shape is resolved by ONE table:

        `Config.User`     the answer
        ----------------  --------------------------------------------------
        empty             the entrypoint's handoff, else (0, 0)
        `0`, `root`       the same row: one declaration, one path
        a number          that uid; its gid from `:gid`, its passwd row, or 0
        a name            that passwd row, then `:group` or the row's own gid

    The last two rows read the image's OWN `/etc/passwd` and `/etc/group`, by
    running the image as container root: a probe that started the container as
    the declared user could not answer the one case that matters, an image
    whose declared user does not exist in it. A missing image is pulled first,
    once, because the start that asked for it needs the image either way.

    Exit `1` when the image is not on the host and cannot be pulled — the
    filesystem — and `2` when the image names a user or group it does not
    carry, or a uid or gid field of those files is not the number it has to
    be: the declaration is the input, and it is rejected where it is
    visible. Every one of these is one line naming the service (spec 1.2).
    """
    user, entrypoint, command = _image_config(name, record, reference)
    declared = user
    if _is_root_declaration(declared):
        handoff = _entrypoint_user(name, record, reference, [*entrypoint, *command])
        if handoff is None:
            return (0, 0)
        declared = handoff
    uid_text, separator, gid_text = declared.partition(":")
    if _is_number(uid_text):
        uid = int(uid_text)
        if separator:
            if _is_number(gid_text):
                return (uid, int(gid_text))
            group = _image_file(name, record, reference, "/etc/group")
            if group is None:
                raise _cannot_run(name, record, reference, gid_text)
            found = _named(group, gid_text)
            if found is None:
                raise _no_such_group(name, reference, gid_text)
            where = f"the gid of the group {gid_text!r} in /etc/group"
            return (uid, _number(name, reference, found[2], where))
        passwd = _image_file(name, record, reference, "/etc/passwd")
        if passwd is None:
            raise _cannot_run(name, record, reference, declared)
        entry = _uid_entry(passwd, uid)
        if entry is not None:
            where = f"the gid of uid {uid} in /etc/passwd"
            return (uid, _number(name, reference, entry[3], where))
        return (uid, 0)
    passwd = _image_file(name, record, reference, "/etc/passwd")
    if passwd is None:
        raise _cannot_run(name, record, reference, declared)
    entry = _named(passwd, uid_text)
    if entry is None:
        raise errors.GuardenError(
            f"{name}: the image {reference} declares the user {declared!r}, which its "
            "/etc/passwd does not name",
            errors.REJECTED_INPUT,
        )
    uid_where = f"the uid of the user {uid_text!r} in /etc/passwd"
    uid_text_read = _row_field(name, reference, entry, 2, "uid", "/etc/passwd", uid_text)
    if not separator:
        gid_where = f"the gid of the user {uid_text!r} in /etc/passwd"
        gid_text_read = _row_field(name, reference, entry, 3, "gid", "/etc/passwd", uid_text)
        return (_number(name, reference, uid_text_read, uid_where),
                _number(name, reference, gid_text_read, gid_where))
    uid = _number(name, reference, uid_text_read, uid_where)
    if _is_number(gid_text):
        return (uid, int(gid_text))
    group = _image_file(name, record, reference, "/etc/group")
    if group is None:
        raise _cannot_run(name, record, reference, gid_text)
    found = _named(group, gid_text)
    if found is None:
        raise _no_such_group(name, reference, gid_text)
    where = f"the gid of the group {gid_text!r} in /etc/group"
    return (uid, _number(name, reference, found[2], where))


def warn_root_magic(name: str, record, reference: str) -> None:
    """Warn if the image's entrypoint uses su-exec/gosu to drop privileges.

    Under rootless podman, setgroups() is rejected (EPERM), so the container
    exits immediately. The warning tells the operator to use an entrypoint
    override in their manifest instead.

    Called from `weedr service start` after `ensure_owner_line`. Never fails
    the start — a warning only.
    """
    try:
        user, entrypoint, command = _image_config(name, record, reference)
        handoff = _entrypoint_user(name, record, reference, [*entrypoint, *command])
        if handoff:
            sys.stderr.write(
                f"warning: {name}'s image {reference} uses su-exec/gosu to drop "
                f"to {handoff}; this fails under rootless podman "
                f"(setgroups: EPERM). Add an `entrypoint:` override to "
                f".guarden/service.yml to bypass it.\n"
            )
    except errors.GuardenError:
        pass


def _row_field(name: str, reference: str, row: list[str], index: int, field: str,
               database: str, subject: str) -> str:
    """One field of a passwd or group row, or a refusal when the row does not
    carry it.

    A row is a list of fields, and the resolver reads the uid at index 2 and
    the gid at index 3 of a passwd row. A row that stops short of them —
    `app:x:1000` names a user and a uid and no gid — says nothing about the
    gid the container would run with, so it is the image's own declaration and
    it is incomplete.

    **A missing field is the same class as a field that is not a number**, and
    the refusal is the same refusal: one line naming the service, the
    database and the field, exit `2` (spec 1.2). The difference is only that
    the missing one was an `IndexError` out of the probe — a traceback where
    the spec promises one line — while the other was already refused
    (measured, t352: `app:x:1000` came back as `IndexError: list index out of
    range` from `entry[3]`).
    """
    if len(row) > index:
        return row[index]
    raise errors.GuardenError(
        f"{name}: the image {reference} carries {subject!r} in its {database} without "
        f"a {field}, and a uid or a gid is a field of that row",
        errors.REJECTED_INPUT,
    )


def _cannot_run(name: str, record, reference: str, declared: str) -> errors.GuardenError:
    """The image could not be run to resolve the name it declares: the host
    cannot execute what it is being asked about (spec 1.2, exit 1)."""
    return errors.GuardenError(
        f"{name}: the image {reference} declares {declared!r} and could not be run to "
        f"resolve it",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _no_such_group(name: str, reference: str, group: str) -> errors.GuardenError:
    return errors.GuardenError(
        f"{name}: the image {reference} declares the group {group!r}, which its "
        "/etc/group does not name",
        errors.REJECTED_INPUT,
    )


def _is_number(value: str) -> bool:
    """Whether a uid or gid field is a number — THE predicate, the one every
    field the resolver reads goes through: both halves of `Config.User` and
    every uid/gid field of the image's own `/etc/passwd` and `/etc/group`.

    `isdecimal`, not `isdigit`: every decimal digit is one `int()` accepts
    (`int('٣')` is 3), while `isdigit` also counts the superscripts and
    fractions `int()` refuses — `'²'.isdigit()` is True and `int('²')`
    raises ValueError. A guard that is a strict superset of the `int()` behind
    it lets a field through the guard and kills it in the conversion, which is
    what an image-controlled field did: a passwd uid of `²` walked out of
    `weedr service start` as a traceback instead of the refusal it is
    (measured, t352).
    """
    return value.isdecimal()


def _number(name: str, reference: str, value: str, where: str) -> int:
    """One uid or gid field read out of the image's OWN passwd or group.

    Every one of them is a field of a file the image wrote, so a field that is
    not a number is the image's declaration rejected where it is visible: an
    `int()` allowed to raise instead walks out of the probe as a traceback, and
    the probe promises one line naming the service (spec 1.2). The check is
    `_is_number` and not a `try`, because the same predicate decides which
    fields the resolver treats as numbers at all — and while that predicate
    was `isdigit` the equivalence was false, `isdigit` being a superset of
    what `int()` takes (see `_is_number`).
    """
    if not _is_number(value):
        raise errors.GuardenError(
            f"{name}: the image {reference} carries {value!r} as {where}, and a uid "
            "or a gid is a number",
            errors.REJECTED_INPUT,
        )
    return int(value)


def _named(document: str, name: str) -> list[str] | None:
    """A passwd or group record by its name, or `None` when the databases do
    not carry one.

    **A row is only a row for the fields it carries.** The passwd row
    `app:x:1000` names a user and a uid and stops: the gid the container
    would run with is a field of that row which the row does not carry, and
    the caller read it out of the row unguarded — so the short row came back
    as an `IndexError` out of `weedr service start` (measured, t352), a
    traceback where spec 1.2 promises one line.

    A missing field is the same class of the image's own declaration as a
    field that is not a number, and the refusal is the same refusal.
    So the reader answers with the row it found and the CALLER
    checks that the row carries the fields it is about to read, naming the
    service and the field when it does not.
    """
    for line in document.splitlines():
        fields = line.split(":")
        if len(fields) >= 3 and fields[0] == name:
            return fields
    return None


def _uid_entry(passwd: str, uid: int) -> list[str] | None:
    for line in passwd.splitlines():
        fields = line.split(":")
        if len(fields) >= 4 and fields[2] == str(uid):
            return fields
    return None


def _image_config(name: str, record, reference: str) -> tuple[str, list[str], list[str]]:
    """`Config.User`, `Config.Entrypoint` and `Config.Cmd` from the service
    user's own store, pulling once if the image is not there yet.

    The whole `inspect` document rather than a `--format` template: the three
    fields are three shapes (a string and two lists) and JSON is the one
    spelling that carries all three without the template's own escaping
    standing between the value and the reader. All three from one call because
    the empty-user case needs the other two."""
    result = _podman(name, record, "image", "inspect", reference)
    if not result.ok:
        pull = _podman(name, record, "pull", reference)
        if not pull.ok:
            raise errors.GuardenError(
                f"{name}: the image {reference} is not in {name}'s podman store and podman "
                f"pull failed: {_detail(pull)}",
                errors.HOST_NOT_AS_ASSUMED,
            )
        result = _podman(name, record, "image", "inspect", reference)
        if not result.ok:
            raise errors.GuardenError(
                f"{name}: podman could not read {reference} after pulling it: {_detail(result)}",
                errors.HOST_NOT_AS_ASSUMED,
            )
    try:
        document = json.loads(result.stdout)
    except ValueError as exc:
        raise errors.GuardenError(
            f"{name}: podman image inspect {reference} answered a document that is not JSON: "
            f"{errors.oneline(str(exc))}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    items = document if isinstance(document, list) else [document]
    for item in items:
        if not isinstance(item, dict):
            continue
        config = item.get("Config") or {}
        if not isinstance(config, dict):
            continue
        user = config.get("User")
        return (
            user.strip() if isinstance(user, str) else "",
            _strlist(config.get("Entrypoint")),
            _strlist(config.get("Cmd")),
        )
    raise errors.GuardenError(
        f"{name}: podman image inspect {reference} carries no Config to read a user from",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _strlist(value) -> list[str]:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    return []


HANDOFF_TARGET = r"(?:[A-Za-z_][A-Za-z0-9_.\-]*|\d+)(?::(?:[A-Za-z_][A-Za-z0-9_.\-]*|\d+))?"
HANDOFF = re.compile(r"(?:^|[\s;|&])(?:gosu|su-exec)\s+(" + HANDOFF_TARGET + ")")

HANDOFF_COMMANDS = frozenset({"gosu", "su-exec"})
HANDOFF_USER = re.compile(HANDOFF_TARGET)


def _entrypoint_user(name: str, record, reference: str, argv: list[str]) -> str | None:
    """The user the entrypoint hands execution to, and only that.

    Asked of the words of `Entrypoint`/`Cmd` first — `sh -c 'exec gosu app …'`
    carries the name inside one element, and the exec form
    `["su-exec", "app", …]` carries it as the word after a bare handoff
    command, with or without a `user:group` spec — and then of every `.sh`
    script ANY of those words names, at whatever position it sits: the stock
    supervisor shape
    `["/sbin/tini", "--", "/docker-entrypoint.sh"]` names its script second,
    and a read gated on `argv[0].endswith(".sh")` never opened it, so the
    probe answered "no handoff" from having looked at nothing. **Only a `.sh`
    name is read**: a word naming a script that does not end in `.sh` is not
    opened, because reading every argv element as a script would refuse every
    image — the gate is the code's narrowing, and it is the narrowing this
    docstring states. A passwd row
    alone is never the answer: an entrypoint that is the application itself
    declares nothing to hand off to, and choosing a row would pin the line
    onto a uid nobody asked for. None means "no defensible user", which the
    caller records as root — a script that could not be READ raises instead,
    because that is the host failing to answer and not an answer of "nobody".
    """
    for index, word in enumerate(argv):
        if word in HANDOFF_COMMANDS:
            if index + 1 < len(argv) and HANDOFF_USER.fullmatch(argv[index + 1]):
                return argv[index + 1]
            continue
        found = HANDOFF.search(word)
        if found:
            return found.group(1)
    for word in argv:
        if not word.endswith(".sh"):
            continue
        script = _image_file(name, record, reference, word)
        if script is None:
            raise _cannot_run(name, record, reference, word)
        found = HANDOFF.search(script)
        if found:
            return found.group(1)
    return None


RESOLVE_THEN_CAT = """found=$(command -v "$1")
if [ -n "$found" ]; then
    target=$found
else
    target=$1
fi
cat -- "$target"
"""


def _image_file(name: str, record, reference: str, path: str) -> str | None:
    """The image's own file, read by running the image as container root —
    `--user 0` and not the declared user, for the reason probe_image gives.

    `None` is a read that FAILED and never an answer: podman could not run,
    the file is not there, the name resolves to nothing. Every caller turns it
    into `_cannot_run`'s one line (spec 1.2), because reading it as "no such
    row / no handoff" is what settled the record on root while the host had
    simply not been able to look.

    A name with no slash goes through the shell above; a path — `/etc/passwd`,
    `/etc/group`, an entrypoint the image names absolutely — goes to `cat`
    verbatim, exactly as it always did.
    """
    if "/" in path:
        result = _podman(
            name, record, "run", "--rm", "--user", "0", "--entrypoint", "cat", reference, path
        )
    else:
        result = _podman(
            name,
            record,
            "run",
            "--rm",
            "--user",
            "0",
            "--entrypoint",
            "sh",
            reference,
            "-c",
            RESOLVE_THEN_CAT,
            "sh",
            path,
        )
    if not result.ok:
        return None
    return result.stdout


def _detail(result) -> str:
    text = result.stderr.strip() or result.stdout.strip()
    return errors.oneline(text) or f"{result.argv[0]} exited {result.returncode}"


def _podman(name: str, record, *argv: str):
    """podman as the service user, from the service's own home.

    The probe runs unprivileged as the service identity; the mutator's own hand
    stays on the unit write.

    **`USER` and `LOGNAME` are named for the service, and that is measured
    rather than decoration — but the reason is NOT the one this file used to
    give.** The old text said "`runuser -u` swaps the uid but keeps the
    caller's environment, and the caller is root — so podman saw `USER=root`".
    **That was REFUTED by measurement on the golden VM** (util-linux 2.41.3,
    podman 5.7.0), and the refutation is recorded in `tool.py` where the
    scrub lives:

    ```
    $ runuser -u probe-svc -- env | grep -E '^(HOME|USER|LOGNAME)='
    HOME=/var/lib/guarden/services/probe-svc/home
    LOGNAME=probe-svc
    USER=probe-svc
    ```

    **`runuser` SETS `HOME`, `USER`, `LOGNAME`, `SHELL` and `PATH` for a
    non-root target and inherits everything ELSE verbatim.** The measurement
    that produced the refuted claim was `setpriv`, which this repository's own
    `tests/t350-keepid.sh` uses and which genuinely keeps the caller's
    environment — the comment named both tools and only the second behaved
    that way.

    **The mechanism it described is still true**, and that is what the scrub is
    for: podman's keep-id mapping reads the subid files keyed by `$USER`, and
    forcing `USER=root` into podman answers `cannot find UID/GID for user
    root: no subuid ranges found for user "root" in /etc/subuid` — measured.
    With `USER` named for the service the map is complete — measured on the
    golden: init uid/gid 10001/10001 under `keep-id:uid=10001,gid=10001`,
    three-row maps. A systemd user manager sets both for the service already;
    this is the same shape for the calls this program makes itself, and
    naming them is defence in depth against a caller that reaches podman by
    another route.

    **The environment the scrub actually changes is the one `runuser` really
    does inherit**: `XDG_RUNTIME_DIR`, `XDG_DATA_HOME`, `XDG_CONFIG_HOME`,
    `XDG_CACHE_HOME`, `DBUS_SESSION_BUS_ADDRESS`, `CONTAINERS_*`, `PWD` and
    `OLDPWD`. `tool.runuser_as` is where that is decided, and this call goes
    through it — so there is one place a `runuser -u` command is built and a
    second call site cannot miss the scrub."""
    home = paths.service_home(name)
    try:
        return tool.call(
            tool.runuser_as(name, "podman", *argv), cwd=home,
            limit=tool.LONG_LIMIT if argv[0] == "pull" else tool.LIMIT,
        )
    except errors.GuardenError as exc:
        raise errors.GuardenError(f"{name}: {exc.message}", exc.code) from None


def _carries_pod_pin(name: str, escaped_ref: str | None, record) -> bool:
    """Whether the installed pod's own drop-in holds exactly the line the record
    renders — or the record renders no line and guarden's drop-in is not there.

    **A service with no `.pod` of its own is answered on the PIN and not on the
    file.** A template-created service ships the template's own `.container`
    files and no manifest, so nothing can re-render it: a record that owes no
    line is a state an install would not change, and asking for a pod file it can
    never have made every start of one try to re-render and fail on the missing
    manifest. A record that DOES owe a line and has no pod to carry it is a
    render that has not happened yet, and the install that follows is what
    renders it.

    A stale line is as wrong as a missing one (`_installed_pod_pin` returns it,
    the record's is `None`, and they disagree), so the drop-in is compared rather
    than merely looked for.
    """
    directory = units_dir(name, escaped_ref)
    if not directory.is_dir():
        return False
    if not sorted(directory.glob("*.container")):
        return False
    unit_images = _installed_images(name, escaped_ref)
    want = render.pin_of(
        [
            (stem, image, record.answer_for(stem, image))
            for stem, image in sorted(unit_images.items())
        ]
    )
    pods = sorted(directory.glob("*.pod"))
    if not pods:
        return want is None
    return _installed_pod_pin(record, pods[0].stem, escaped_ref) == want


def _installed_pod_pin(record, pod: str, escaped_ref: str | None) -> str | None:
    """The `[Pod] UserNS=` line guarden's own drop-in carries, or `None`."""
    if not record.uid:
        return None
    entry = units.entry_stem(pod, escaped_ref)
    dropin = paths.admin_pod_dropin_dir(record.uid, entry) / paths.KEEPID_DROPIN
    if not dropin.is_file():
        return None
    try:
        parsed = unitsource.parse(dropin)
    except errors.GuardenError:
        return None
    return parsed.one("Pod", "UserNS")


@contextmanager
def _unit_source(name: str, record, escaped_ref: str | None = None) -> Iterator[Path]:
    """Where `units.install` gets its source for this service: the module's
    shipped tree first for a service a module created, so a guarden upgrade's
    changed unit source and mount allows reach the existing service without
    re-adding the module; otherwise the tree the units were installed from —
    an instance's own home first when this start is an instance's, then the
    service's home.

    A CONTEXT MANAGER, because the service's own home is not readable by the
    renderer (it is `0700` to that service) and has to be staged for it
    (ticket 301): the staged tree must exist for the whole install
    and go away with it. Handing the caller the staged PATH without staging it
    would read a tree that is not there, and handing over the manager object
    instead of entering it would read a path named
    "<contextlib._GeneratorContextManager object at 0x…>" — a manifest that
    "does not exist" for a reason that has nothing to do with the manifest.
    """
    if record.installed_by:
        shipped = modules_mod.source_of(record.installed_by, name)
        if _manifest_in(shipped).is_file():
            yield shipped
            return
    homes = [paths.service_home(name)]
    if escaped_ref:
        homes.insert(0, paths.instance_home(name, escaped_ref))
    for home in homes:
        root = paths.app_root(home, record.app)
        if _manifest_in(root).is_file():
            try:
                entries = [
                    entry.source
                    for entry in manifest_mod.read(
                        _manifest_in(root, record.environment)
                    ).config_files
                ]
            except errors.GuardenError:
                entries = []
            with _render_source(root, record.environment, entries) as staged:
                yield staged
            return
    raise errors.GuardenError(
        f"{name}: no manifest in {homes[-1]} and no module source, so its units cannot be "
        "re-rendered with the probed line",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _user_units(
    name: str, suffix: str, escaped_ref: str | None = None
) -> list[str]:
    directory = units.user_unit_dir(name, escaped_ref)
    if not directory.is_dir():
        return []
    return sorted(
        path.name
        for path in directory.iterdir()
        if path.is_file() and path.name.endswith(suffix)
    )


def stop_units(name: str, escaped_ref: str | None = None) -> None:
    for suffix in (".path", ".service"):
        for unit in _user_units(name, suffix, escaped_ref):
            _unit(name, "stop", unit)
    for unit in units_of(name, escaped_ref):
        _unit(name, "stop", units.entry_stem(unit, escaped_ref))
    for pod in pods_of(name, escaped_ref):
        _unit(name, "stop", f"{units.entry_stem(pod, escaped_ref)}-pod")


def _refuse_named_volume_switch(resolved, existing, manifest) -> None:
    """A newly declared volume must not silently replace a podman named volume.

    A service made before its volumes were declared (from a template, by
    hand) keeps its data in podman's named volume of the volume's name.
    Declaring the volume now would mount a new empty subvolume there on the
    next converge and orphan that data without a word. Refuse before anything
    is changed, naming the old volume, the new path and the copy first.
    """
    if existing is None:
        return
    declared = [(vol, "state") for vol in manifest.state]
    declared += [(vol, "bulk") for vol in manifest.bulk]
    for vol, kind in declared:
        held = existing.volumes.get(vol)
        if held is not None and held.kind != kind:
            old_path = paths.volume(resolved.name, held.kind, vol, resolved.escaped_ref)
            raise errors.GuardenError(
                f"{resolved.name}: volume {vol} changes kind from {held.kind} at {old_path} "
                f"to {kind}; declare a volume under a new name instead, deploy, and copy the "
                f"data from {old_path} into it",
                errors.REJECTED_INPUT,
            )
        if held is not None:
            continue
        result = tool.call(
            tool.runuser_as(resolved.name, "podman", "volume", "exists", vol),
            cwd=paths.service_home(resolved.name),
        )
        if result.returncode == 0:
            new_path = paths.volume(resolved.name, kind, vol, resolved.escaped_ref)
            raise errors.GuardenError(
                f"{resolved.name}: volume {vol} is newly declared at {new_path}, but podman "
                f"already holds a named volume {vol} with this service's data; save it "
                f"with `podman volume export {vol}`, run `podman volume rm {vol}`, both as the "
                f"user {resolved.name}, deploy, and unpack it into {new_path}",
                errors.REJECTED_INPUT,
            )
        if result.returncode != 1:
            detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
            raise errors.GuardenError(
                f"{resolved.name}: whether podman holds a named volume {vol} could not be "
                f"told: {detail}",
                errors.HOST_NOT_AS_ASSUMED,
            )


def _gate_blocked(record) -> bool:
    return bool(record and record.gate and record.gate.get("state") == "blocked")


def _identity_stems(name: str, escaped_ref: str | None, record) -> set[str]:
    """The entered stems that belong to this identity: the slot's own units
    for a base service, or one instance's entered units for a preview.

    Mirrors the sweep's model: a preview's stems are derived from its own
    directory through `entry_stem`, and the base identity is what is left in
    the slot directory once every instance's stems are taken out. Previews
    share one wants directory, so pruning must never reach another
    identity's names — pointing into the generator directory alone does not
    make a link this identity's.
    """
    def stems(directory: Path) -> set[str]:
        found: set[str] = set()
        for entry in servicetree.names(directory):
            for suffix in (".container", ".pod"):
                if entry.endswith(suffix):
                    found.add(entry[: -len(suffix)])
        return found

    if escaped_ref:
        return {
            units.entry_stem(stem, escaped_ref)
            for stem in stems(units_dir(name, escaped_ref))
        }
    others: set[str] = set()
    if record is not None:
        for ref in record.instances:
            others |= {
                units.entry_stem(stem, ref) for stem in stems(units_dir(name, ref))
            }
    return stems(units_dir(name, None)) - others


def _identity_link_names(name: str, escaped_ref: str | None, record) -> set[str]:
    names: set[str] = set()
    for stem in _identity_stems(name, escaped_ref, record):
        names |= {stem, f"{stem}.service", f"{stem}-pod.service"}
    names.update(
        entry
        for entry in servicetree.names(units.user_unit_dir(name, escaped_ref))
        if entry.endswith(".path")
    )
    return names


def autostart(name: str, escaped_ref: str | None, wanted: Iterable[str]) -> None:
    """Make this identity's boot links equal `wanted`, and no others.

    A unit is linked for boot exactly while guarden wants it to run: `start`
    links what it started, `stop` links nothing, and an ingest or a start whose
    gate is closed unlinks what is there. Containers pull their pod in
    (`BindsTo=` in the generated unit), so pods are never linked themselves.
    A recorded blocked gate adds no links: the next start that passes the
    gate links them again. Nor does a swap that was cut off, so no boot starts
    a service on volumes of two different times.

    Generated units refuse `systemctl enable` ("transient or generated") and
    the generator makes no wants links, so the link is made by hand: named by
    unit, pointing at the generator's output for `.service` units (recreated
    at every manager start) and at the unit file for `.path` units. Only
    names belonging to this identity are ever pruned — previews share one
    wants directory, and another instance's links are not this identity's to
    remove. The old suffix-less self-links (`web -> web`) belong to the
    identity that owns the stem and are removed like any other managed link.
    """
    owner = users.service_owner(name)
    record = registry.load(name)
    wants_dir = units.user_unit_dir(name) / "default.target.wants"
    servicetree.make_directory(wants_dir, owner)
    servicetree.own(wants_dir, owner)
    generator = f"/run/user/{owner[0]}/systemd/generator"
    links: dict[str, str] = {}
    if not _gate_blocked(record) and not half_swapped(name, escaped_ref):
        for unit in wanted:
            if unit.endswith(".path"):
                links[unit] = str(units.user_unit_dir(name, escaped_ref) / unit)
            else:
                links[unit] = f"{generator}/{unit}"
    known = _identity_link_names(name, escaped_ref, record)
    for entry_name in servicetree.names(wants_dir):
        if entry_name in links or entry_name not in known:
            continue
        entry = wants_dir / entry_name
        if entry.is_symlink():
            servicetree.remove(entry)
    for unit, target in links.items():
        servicetree.link(wants_dir / unit, target, owner)


def linked_units(name: str, escaped_ref: str | None = None) -> list[str]:
    """The units of this identity that a boot starts."""
    known = _identity_link_names(name, escaped_ref, registry.load(name))
    return [
        entry
        for entry in servicetree.names(units.user_unit_dir(name) / "default.target.wants")
        if entry in known and entry.endswith((".service", ".path"))
    ]


def half_swapped(name: str, escaped_ref: str | None = None) -> bool:
    record = registry.load(name)
    return record is not None and record.half_swapped(escaped_ref)


def _active_units(name: str) -> set[str] | None:
    """Every active unit name in this service's manager, or None when the
    manager could not be asked (reported, never guessed)."""
    result = units._systemctl_user(
        name, "list-units", "--state=active,activating,reloading", "--no-legend", "--plain",
        "--no-pager",
    )
    if result.returncode == 1 and "Transport endpoint is not connected" in result.stderr:
        return set()
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        sys.stderr.write(
            errors.warn(f"{name}: whether its units run could not be told: {detail}\n")
        )
        return None
    return {
        line.split()[0]
        for line in result.stdout.splitlines()
        if line.split()
    }


def running_units(name: str, escaped_ref: str | None = None) -> list[str]:
    """The full unit names of this identity that run, or are about to."""
    active = _active_units(name)
    if active is None:
        raise errors.GuardenError(
            f"{name}: its user manager does not say which units run, so nothing was stopped",
            errors.HOST_NOT_AS_ASSUMED,
        )
    running = [
        path_unit
        for path_unit in _user_units(name, ".path", escaped_ref)
        if path_unit in active
    ]
    for unit in units_of(name, escaped_ref):
        entered = units.entry_stem(unit, escaped_ref)
        if f"{entered}.service" in active:
            running.append(f"{entered}.service")
    return running


def _self_links(name: str) -> list[str]:
    """The old suffix-less self-links (`web -> web`) in the wants directory."""
    wants_dir = units.user_unit_dir(name) / "default.target.wants"
    return [
        entry
        for entry in servicetree.names(wants_dir)
        if (wants_dir / entry).is_symlink() and os.readlink(wants_dir / entry) == entry
    ]


def autostart_links_right(name: str) -> bool:
    """Whether no old self-link survives for this service."""
    return not _self_links(name)


def autostart_repair(name: str) -> None:
    """Repair old self-links for one service; the install phase's upgrade path.

    Only the old broken form is handled: remove every self-link, and put the
    right link in its place for a unit that is active while the recorded gate
    is not blocked. Nothing else is derived from live state — a correct link
    is never removed here, and a service whose manager does not answer is
    reported and left as it is, so the check keeps naming it.
    """
    if not _self_links(name):
        return
    with conf.lock(f"record-{name}"):
        links = _self_links(name)
        record = registry.load(name)
        active = _active_units(name)
        if active is None:
            return
        owner = users.service_owner(name)
        wants_dir = units.user_unit_dir(name) / "default.target.wants"
        for entry in links:
            servicetree.remove(wants_dir / entry)
        if not _gate_blocked(record):
            generator = f"/run/user/{owner[0]}/systemd/generator"
            for stem in links:
                unit = stem if stem.endswith(".path") else f"{stem}.service"
                if unit not in active:
                    continue
                if unit.endswith(".path"):
                    target = str(units.user_unit_dir(name) / unit)
                else:
                    target = f"{generator}/{unit}"
                servicetree.link(wants_dir / unit, target, owner)


def start_units(
    name: str,
    escaped_ref: str | None = None,
    only: Collection[str] | None = None,
) -> None:
    """The other half of `stop_units`, and in the same user's manager.

    A fork and a rollback are stop/swap/start, so something has to start the
    units again on the way out, and a verb that started them through a different
    mechanism would be a second way to start a service. This starts what the home
    declares and says nothing about a service that declares nothing: whether an
    empty unit directory is a failure is a question for the verb that promises a
    start, and `weedr service start` is the only one. `only` (full unit names)
    restricts the start to that subset — the rollback of a failed fork, which
    must not start units that were not running when it stopped them, and leaves
    the boot links as they are. Every unit is tried before the failures are raised as
    one: a unit is not kept down by another one's.
    """
    if half_swapped(name, escaped_ref):
        raise errors.GuardenError(
            f"{name}: a fork or rollback was cut off, so its volumes may be of two different "
            f"times and nothing starts them; `weedr service start <name>[/<ref>]` takes it back",
            errors.HOST_NOT_AS_ASSUMED,
        )
    tool.call(["systemctl", "--user", "--machine", f"{name}@", "daemon-reload"])
    declared = {path_unit: path_unit for path_unit in _user_units(name, ".path", escaped_ref)}
    for unit in units_of(name, escaped_ref):
        entered = units.entry_stem(unit, escaped_ref)
        declared[f"{entered}.service"] = entered
    wanted = [unit for unit in declared if only is None or unit in only]
    failed = []
    for unit in wanted:
        try:
            _unit(name, "start", declared[unit])
        except errors.GuardenError as exc:
            failed.append(exc.message)
    if failed:
        raise errors.GuardenError("; ".join(failed), errors.HOST_NOT_AS_ASSUMED)
    if only is None:
        autostart(name, escaped_ref, wanted)


def _unit(name: str, verb: str, unit: str) -> None:
    """One unit in the service's own manager, and exit 5 means one thing per verb.

    A `.container` file in the home is a declaration, not a systemd unit: the unit
    exists once the generator has made one, and until then `systemctl ... stop
    <unit>` answers `Failed to stop <unit>: Unit <unit> not loaded.` and exits 5.
    **For a stop that is the state the verb asked for** — not running is what a
    stop is for — so 5 is not a failure, it is measured, and a fork that refused
    would refuse to clone a volume because of a unit that was never there.

    **For a start the same answer is the opposite of what was asked.** Nothing is
    running and the caller asked for something running, so exit `0` here reports
    work that did not happen, which is the one thing `0` may not mean (spec 1.2).
    The declaration is in the service's own home, so this is not a unit nobody ever
    wrote: either the manager has not reloaded since the units were installed and
    the generator has not run, or the unit is there and the manager will not load
    it. Both are the host not being in the state the request assumed, both are `1`,
    and neither is distinguished from the other by anything guarden can see — so the
    line names the unit and quotes what systemd said rather than guessing which.

    A manager that cannot be reached (exit 1 with "Transport endpoint is not
    connected") means the user's systemd manager is not running — the service was
    never started, so the units are effectively already stopped. For a stop this is
    the desired state. For a start it would be a failure, but start reloads the
    manager first, so this case does not occur there.
    """
    result = tool.call(
        ["systemctl", "--user", "--machine", f"{name}@", verb, unit], limit=tool.LONG_LIMIT
    )
    if result.returncode == 0:
        return
    if result.returncode == 5 and verb == "stop":
        return
    if result.returncode == 1 and verb == "stop":
        stderr = result.stderr.strip()
        if "Transport endpoint is not connected" in stderr:
            return
    detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
    raise errors.GuardenError(
        f"{name}: systemctl {verb} of the unit {unit} exited {result.returncode}"
        + (f": {detail}" if detail else ""),
        errors.HOST_NOT_AS_ASSUMED,
    )


def remove(resolved, config, now: str) -> list[str]:
    """Take a service, or one instance of one, away. Returns the lines to print."""
    with conf.lock(f"record-{resolved.name}"):
        return _remove(resolved, now)


def _remove(resolved, now: str) -> list[str]:
    record = registry.load(resolved.name)
    if record is None:
        raise errors.GuardenError(
            f"{resolved.name} has no registry entry, so there is nothing to remove",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if resolved.ref:
        return _remove_instance(resolved, record)
    return _remove_service(resolved, record, now)


def _gated_refusal(name: str, track_name: str) -> None:
    """A refusal no caller can switch off with an argument.

    spec 5.3: there is no flag that overrides this, because a sudoers rule
    granting the verb cannot tell that flag from any other argument. The only way
    to make it possible is for the operator to create the root-owned marker, and
    `hose` never reads it: the refusal is enforced here, root-side.
    """
    if not paths.ALLOW_GATED_DROP.exists():
        raise errors.GuardenError(
            f"{name} is on the gated track {track_name!r}, so removing it is refused; the "
            f"only way to allow it is for the operator to create {paths.ALLOW_GATED_DROP}",
            errors.HOST_NOT_AS_ASSUMED,
        )


def refuse_removal(resolved, record) -> None:
    if resolved.track.gated:
        _gated_refusal(resolved.name, resolved.track.name)
    if record.instances:
        live = ", ".join(sorted(record.instances))
        raise errors.GuardenError(
            f"{resolved.name} still has instances ({live}); remove them first, one at a "
            f"time, with `weedr service remove <name>/<ref>`",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _remove_service(resolved, record, now: str) -> list[str]:
    refuse_removal(resolved, record)
    volumes.refuse_planted(resolved.name, record)
    asides = volumes.replaced(resolved.name, record)
    printed = [f"removed {resolved.name}"]
    stop_units(resolved.name)
    autostart(resolved.name, None, [])
    for ref in record.instances:
        autostart(resolved.name, ref, [])

    when = _stamp(now)
    for volume in record.volume_list():
        source = paths.volume(resolved.name, volume.kind, volume.name)
        if not servicetree.is_directory(source):
            continue
        target = paths.removed(resolved.name, when, volume.name)
        target.parent.mkdir(parents=True, exist_ok=True)
        servicetree.move(source, target)
        printed.append(f"moved the {volume.kind} volume {volume.name} to {target}")
    for aside in asides:
        target = paths.removed(resolved.name, when, aside.name)
        target.parent.mkdir(parents=True, exist_ok=True)
        servicetree.move(aside, target)
        printed.append(f"moved the replaced volume {aside.name} to {target}")

    _drop_identity(record, printed)
    with conf.lock("registry"):
        registry.delete(resolved.name)
    printed.append("its snapper configurations are left for `soil storage` to remove")
    return printed


def _drop_identity(record, printed: list[str]) -> None:
    """What a service has beside its volumes and its record. It can be run again after a
    run that was cut off: the uid's own files go while the uid is still the service's."""
    name = record.service
    edges.release_urls(record, "")
    if name in users.passwd_entries():
        _drop_admin_units(record.uid, printed)
        users.destroy(name, record.uid)
    printed += [f"removed {path}" for path in units.drop_legacy_order(name, [])]
    servicetree.remove(paths.service_tree(name))
    volumes.discard(paths.CLONING / name)
    _drop(paths.ETC_SERVICES / name)
    _drop(paths.SHARED / name)
    basicauth_mod.drop(name)


def purge(resolved, record, asides: list[Path]) -> list[str]:
    """Destroy a service, its data included. The caller holds its record.

    The record goes last, so a purge that was cut off is finished by the next one. The
    user goes after the volumes, so volumes without a user are refused: something else
    took the user, and the snapshots in them cannot be deleted without the owner.
    """
    name = resolved.name
    printed = [f"destroyed every volume of {name}"]
    left = asides or any(
        servicetree.is_directory(paths.volume(name, volume.kind, volume.name))
        for volume in record.volume_list()
    )
    if left or name in users.passwd_entries():
        owner = units.owner_of(record)
        stop_units(name)
        autostart(name, None, [])
        for volume in record.volume_list():
            if volume.kind == paths.STATE:
                volumes.delete_config(name, volume.name, owner)
            servicetree.remove(paths.volume(name, volume.kind, volume.name))
        for aside in asides:
            volumes.destroy(aside, owner)
    _drop_identity(record, printed)
    _drop(paths.creds(name))
    for snapshot in pins.stored()[0]:
        if snapshot.service == name:
            pins.remove(snapshot)
    with conf.lock("registry"):
        registry.delete(name)
    printed.append(f"purged {name}")
    return printed


def _remove_instance(resolved, record) -> list[str]:
    printed = previews.forget(resolved, record)
    with conf.lock("registry"):
        registry.save(record, (0, users.group_id(GUARDEN_GROUP)))
    return printed


def _drop(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _drop_admin_units(uid: int, printed: list[str]) -> None:
    """The uid's admin path, with the human's own files left in it.

    **The removal takes guarden's own file and leaves the admin's.** A
    `rmtree` of `/etc/containers/systemd/users/<uid>/` would delete the
    operator's `90-admin.conf` — a file guarden never wrote, never reads and
    never promised to keep, and the one place the admin's own decision
    about a container's user lives. Deleting it would make the admin's
    override vanish the moment the service was removed and come back, and
    there is no way to tell "the admin had nothing there" from "the admin
    had something there" afterwards.

    So the directory is emptied of what guarden wrote — the
    `50-guarden-keepid.conf` files, and the drop-in directories guarden
    created for them — and **every other file in it is left exactly where
    it is**. An empty directory guarden created and an empty directory the
    admin had are the same state, so the directory itself is removed only
    when nothing of the admin's is left in it.

    The instances' directories are the same: an instance's drop-in
    directory is named for the entry stem, and it is guarden's own file in
    it, so the same rule applies to them.
    """
    root = paths.ADMIN_UNITS / str(uid)
    if not root.is_dir():
        return
    kept = 0
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name != paths.KEEPID_DROPIN:
            kept += 1
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name == paths.KEEPID_DROPIN:
            path.unlink()
    for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_dir() and not any(path.iterdir()):
            shutil.rmtree(path, ignore_errors=True)
    if kept == 0 and root.is_dir() and not any(root.iterdir()):
        shutil.rmtree(root, ignore_errors=True)
    if kept:
        printed.append(
            f"left the admin's own drop-ins in {root} alone ({kept} file(s))"
        )


def _stamp(now: str) -> str:
    return now.replace("-", "").replace(":", "")


def ensure_firewall_convergence(name: str, escaped_ref: str | None = None) -> None:
    """Wait for the service's publication firewall rules to be in place before start.

    `weedr service start` calls this after `ensure_owner_line` and before
    `start_units`. It checks that the rendered files and the running ruleset
    carry the publication's accept rule, and a loopback DNAT in PREROUTING
    when the service holds granted ports. It waits briefly for convergence and
    refuses with a clear error naming what is missing if the rules never
    appear.

    The expected uid set for a publication is taken from the firewall's own
    accept map (which knows that an API publication is owned by the admin uid,
    not the service uid), so the check does not false-positive on publications
    whose accept set does not include the service's own uid.
    """
    record = registry.load(name)
    if record is None:
        raise errors.GuardenError(
            f"{name} has no registry entry, so there is nothing to start",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if escaped_ref:
        instance = record.instances.get(escaped_ref)
        pub_dict = instance.publication if instance is not None else {}
    else:
        pub_dict = record.publication
    publications_list = list(pub_dict.values())
    uid = record.uid
    chain = firewall_mod.service_chain_name(name)
    granted_ports: list[int] = []
    granted_overrides = overrides_mod.load(name)
    for entry in granted_overrides.open:
        number = entry.split("/", 1)[0]
        if number.isdigit():
            granted_ports.append(int(number))
    services_file = firewall_mod.SERVICES_DIR / f"{name}.conf"
    main_file = firewall_mod.SERVICES_CONF

    pub_expected: dict[int, set[int]] = {}
    try:
        config = config_mod.load()
    except Exception as exc:
        raise errors.GuardenError(
            f"{name}: firewall convergence could not read the host configuration: "
            f"{errors.oneline(str(exc))}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from exc
    try:
        services = firewall_mod._load_services(warn=False)
        accept_map = firewall_mod._service_accept_map(config, services)
    except Exception as exc:
        raise errors.GuardenError(
            f"{name}: firewall convergence could not derive the accept map: "
            f"{errors.oneline(str(exc))}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from exc
    service_map: dict[int, dict[int, str]] = accept_map.get(record.service, {})
    try:
        nat_rules = firewall_mod.tunnel_nat_rules(config, services=services)
    except Exception as exc:
        raise errors.GuardenError(
            f"{name}: firewall convergence could not derive the nat OUTPUT targets: "
            f"{errors.oneline(str(exc))}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from exc
    for _pub_name, port in pub_dict.items():
        uids = set(service_map.get(port, {}).keys())
        if not uids:
            uids = {uid}
        pub_expected[port] = uids

    def _missing() -> list[str]:
        missing: list[str] = []
        try:
            main_text = main_file.read_text(encoding="utf-8") if main_file.is_file() else ""
        except OSError:
            main_text = ""
        if publications_list:
            try:
                file_text = (
                    services_file.read_text(encoding="utf-8")
                    if services_file.is_file()
                    else ""
                )
            except OSError:
                file_text = ""
            for pub in publications_list:
                for expected_uid in sorted(pub_expected.get(pub, {uid})):
                    if not any(
                        f"uid-owner {expected_uid}" in line
                        and f"dport {pub}" in line
                        and "ACCEPT" in line
                        for line in file_text.splitlines()
                    ):
                        missing.append(
                            f"publication {pub} accept rule (uid-owner {expected_uid}) "
                            f"in {services_file}"
                        )
        if granted_ports:
            for port in granted_ports:
                if not any(
                    "DNAT" in line
                    and "127.0.0.1" in line
                    and f"dport {port}" in line
                    and "uid-owner" not in line
                    for line in main_text.splitlines()
                ):
                    missing.append(f"loopback DNAT rule for port {port} in {main_file} PREROUTING")
        for connector_uid, dport, target in nat_rules:
            if not any(
                "DNAT" in line
                and f"uid-owner {connector_uid}" in line
                and f"dport {dport}" in line
                and f"127.0.0.1:{target}" in line
                for line in main_text.splitlines()
            ):
                missing.append(
                    f"nat OUTPUT DNAT rule for uid-owner {connector_uid} dport {dport} "
                    f"to 127.0.0.1:{target} in {main_file}"
                )

        if not firewall_mod.unit_installed():
            missing.append("guarden-firewall.service is not installed")
            return missing
        accept_output = hosttool_mod.run("iptables-legacy", "-S", chain)
        if accept_output.code != 127:
            if not accept_output.ok:
                missing.append(f"{chain} chain not present in the running ruleset")
            else:
                text = accept_output.out
                for pub in publications_list:
                    for expected_uid in sorted(pub_expected.get(pub, {uid})):
                        if not any(
                            f"--uid-owner {expected_uid}" in line
                            and f"--dport {pub}" in line
                            and "ACCEPT" in line
                            for line in text.splitlines()
                        ):
                            missing.append(
                                f"publication {pub} accept rule (uid-owner {expected_uid}) "
                                f"in running {chain}"
                            )
        if granted_ports:
            nat_output = hosttool_mod.run(
                "iptables-legacy", "-t", "nat", "-S", "PREROUTING"
            )
            if nat_output.code != 127:
                if not nat_output.ok:
                    missing.append("PREROUTING chain not present in the running ruleset")
                else:
                    text = nat_output.out
                    for port in granted_ports:
                        if not any(
                            "DNAT" in line
                            and "127.0.0.1" in line
                            and f"--dport {port}" in line
                            and "--uid-owner" not in line
                            for line in text.splitlines()
                        ):
                            missing.append(
                                f"loopback DNAT rule for port {port} in running PREROUTING"
                            )
        if nat_rules:
            nat_output = hosttool_mod.run("iptables-legacy", "-t", "nat", "-S", "OUTPUT")
            if nat_output.code != 127:
                if not nat_output.ok:
                    missing.append("nat OUTPUT chain not present in the running ruleset")
                else:
                    text = nat_output.out
                    for connector_uid, dport, target in nat_rules:
                        if not any(
                            "DNAT" in line
                            and f"--uid-owner {connector_uid}" in line
                            and f"--dport {dport}" in line
                            and f"127.0.0.1:{target}" in line
                            for line in text.splitlines()
                        ):
                            missing.append(
                                f"nat OUTPUT DNAT rule for uid-owner {connector_uid} "
                                f"dport {dport} to 127.0.0.1:{target} in running OUTPUT"
                            )
        if publications_list:
            main_chain_output = hosttool_mod.run("iptables-legacy", "-S", "guarden-svc")
            if main_chain_output.code != 127 and main_chain_output.ok:
                if (
                    f"jump {chain}" not in main_chain_output.out
                    and f"-j {chain}" not in main_chain_output.out
                ):
                    missing.append(
                        f"{chain} is not jumped from guarden-svc in the running ruleset"
                    )
        return missing

    try:
        firewall_mod.sync()
    except Exception as exc:
        raise errors.GuardenError(
            f"{name}: firewall convergence could not render or load the ruleset: "
            f"{errors.oneline(str(exc))}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from exc

    if not firewall_mod.unit_installed():
        raise errors.GuardenError(
            f"{name}: firewall convergence failed: guarden-firewall.service is not installed",
            errors.HOST_NOT_AS_ASSUMED,
        )

    deadline = time.monotonic() + 10.0
    while True:
        missing = _missing()
        if not missing:
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    raise errors.GuardenError(
        f"{name}: firewall convergence failed: missing " + "; ".join(missing),
        errors.HOST_NOT_AS_ASSUMED,
    )
