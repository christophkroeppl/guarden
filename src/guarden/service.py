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

import os
import shutil
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from guarden import apps as apps_mod
from guarden import basicauth as basicauth_mod
from guarden import (
    conf,
    edges,
    errors,
    exposure,
    gate,
    images,
    imageusers,
    names,
    paths,
    pins,
    previews,
    projects,
    publications,
    registry,
    render,
    runner,
    secretschema,
    servicetree,
    sourcetree,
    ssh,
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

ADMIN_UNITS_MODE = 0o755
MOVING = "examples/README.md (Moving a template service to a manifest)"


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
    source_hash: str = ""
    builds: frozenset[str] = frozenset()
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    finish: Callable[[], list[str]] = list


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


def _app_name(source: Source, resolved, shipped: list[apps_mod.App]) -> str:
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
    """
    if len(shipped) == 1 and not shipped[0].name:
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


def _deploy_root(source: Source, resolved, tree: Path, shipped: list[apps_mod.App]) -> str:
    """The app root inside the tree, refused unless that tree ships the app.

    Discovery is by the manifest's location (spec 5.3), so the refusal names the
    apps the tree does ship: renaming an app directory renames its service, and
    a deploy that asked for the old name meets the list rather than a service
    nobody deployed.
    """
    return apps_mod.resolve(tree, shipped, _app_name(source, resolved, shipped)).relative(tree)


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
    resolved: names.Resolved, source: Source, config, now: str, check: bool = False,
    ready: Callable[[dict[str, unitsource.Unit] | None, Outcome], None] | None = None,
) -> Outcome:
    """Create or converge a service, or answer `check` and change nothing.

    The instances of a service share its record, its home and its credentials, and
    each deploys under a lock of its own. `record-<service>` is what keeps one from
    saving over another's record: it is held from the read to the last save, and
    the render, the builds and the starts are outside it.

    `ready` is given by a deploy that starts the units next. It refuses what could not
    start, told the units that are about to be installed, or `None` when the installed ones
    stay; only then are the new files written and the units stopped: all that can refuse
    comes first, and what ran runs on. Such a caller runs `finish` itself, because the start
    must follow whether that succeeds or not.
    """
    if check:
        return _create(resolved, source, config, now, check)[0]
    stopping = False

    def stop() -> None:
        nonlocal stopping
        stopping = True
        runner.stop_units(resolved.name, resolved.escaped_ref)
        runner.autostart(resolved.name, resolved.escaped_ref, [])

    try:
        with conf.lock(f"record-{resolved.name}"):
            outcome, install = _create(resolved, source, config, now, check)
        if install is not None:
            install(units.Deploy(
                ready=lambda rendered: ready(_units_in(rendered), outcome), stop=stop,
            ) if ready else None)
        elif ready:
            ready(None, outcome)
            stop()
    except (errors.GuardenError, OSError) as exc:
        if ready is None:
            raise
        raise errors.GuardenError(
            f"{errors.oneline(str(exc))}; {_after_refusal(stopping)}",
            getattr(exc, "code", errors.HOST_NOT_AS_ASSUMED),
        ) from exc
    if ready:
        return outcome
    outcome.notes += outcome.finish()
    record = registry.load(resolved.name)
    if gate.is_blocked(record):
        runner.autostart(resolved.name, resolved.escaped_ref, [])
    return outcome


def _after_refusal(stopping: bool) -> str:
    if stopping:
        return (
            "the units were being stopped, so the service may be down, and its files are the "
            "new version's; repair this and deploy again to start it"
        )
    return "nothing was stopped, so what ran still runs; repair this and deploy again"


def _create(
    resolved: names.Resolved, source: Source, config, now: str, check: bool
) -> tuple[Outcome, Callable[..., None] | None]:
    existing = registry.load(resolved.name)
    tree = _deploy_tree(source, resolved.name)
    sourcetree.refuse_symlinked_manifests(tree)
    shipped = apps_mod.discover(tree, resolved.track.name, config.domain)
    app = _deploy_root(source, resolved, tree, shipped)
    directory = tree.joinpath(*app.split("/")) if app else tree
    held = source.kind == "service"
    if not app or len(shipped) <= 1:
        apps_mod.order(shipped, resolved.track.name, config.domain)
    manifest_path = manifest_mod.in_tree(directory, resolved.track.name)
    manifest = manifest_mod.accept(manifest_path, held=held, domain=config.domain)
    apps_mod.check(manifest, shipped, manifest_path)
    sourcetree.check_config_sources(directory, manifest, tree)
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
    _check_url_names(manifest, directory, resolved.track.name)
    if existing is not None:
        edges.check_claims(existing, manifest, config, resolved.escaped_ref or "")
    destinations = _destinations(
        existing, resolved.track, manifest, config, resolved.name, resolved.escaped_ref)
    hosts = check_hosts(resolved.name, manifest, resolved.track, config, destinations)
    source_hash = (
        sourcetree.source_hash(tree)
        if source.kind in ("poke", "service", "tree")
        else ""
    )
    outcome.source_hash = source_hash
    built = images.built(directory, manifest, resolved.name)
    if source.kind == "poke":
        outcome.builds = frozenset(
            images.deploy_tag(image, resolved.escaped_ref, source_hash) for image in built
        )
    granted = overrides_mod.load(resolved.name)
    _check_volume_owners(manifest, resolved.name, granted)
    written = _unrendered(resolved) if existing is not None else []
    if written:
        schema = (secretschema.read(directory / manifest.schema, root=tree)
                  if manifest.schema else secretschema.Schema(path=directory))
        outcome.warnings += _check_secrets(resolved.name, written, manifest, schema)
    converged = existing is not None and not written and _converged(
        existing, resolved, manifest, project, source_hash, hosts, app
    ) and not edges.moved(
        existing, manifest, config, _installed_environment(resolved.name, resolved.escaped_ref),
        resolved.escaped_ref or "",
    ) and outcome.builds <= _named_images(resolved.name, resolved.escaped_ref)
    # A module's source is guarden's own and unhashed, so a module that grew or
    # dropped an entrypoint would otherwise answer `converged` and never move
    # its publications. The publication set is what the module declares: a
    # name the record lacks is a slot the edge would listen on and bind
    # nothing, and a name the module no longer declares is a reserved port
    # that has to be released. A host path its unit newly binds is granted by
    # the install, so until then a render would refuse it.
    if converged and existing is not None and source.kind == "module":
        converged = (
            set(_wanted(manifest, source)) == set(existing.publication)
            and set(units.host_mounts(directory)) <= set(granted.mounts)
        )
    if check:
        if converged and outcome.builds:
            converged = outcome.builds <= set(images.held(resolved.name))
        if not converged and existing is not None and source.kind != "module":
            existing.project = project
            _allocate(resolved, existing, manifest, config, source, destinations)
            edges.record(existing, manifest, config, resolved.escaped_ref or "")
            with conf.lock(f"render-{resolved.name}"), sourcetree.render_source(
                directory,
                resolved.track.name,
                [entry.source for entry in manifest.config_files],
            ) as staged:
                out = units.render_units(
                    staged, resolved.name, resolved.escaped_ref, existing, source_hash
                )
                units._refuse_collisions(
                    resolved.name,
                    resolved.escaped_ref,
                    existing,
                    {path.name for path in (out / "units").glob("*.container")},
                    {path.name for path in (out / "units").glob("*.pod")},
                )
                rendered = _units_in(out / "units")
            images_named = imageusers.images_of(resolved.name, rendered)
            imageusers.refuse_image_users(
                resolved.name,
                existing,
                rendered,
                {stem: image for stem, image in images_named.items()
                 if images.declared(image) not in built},
            )
        outcome.converged = converged
        outcome.uid = existing.uid if existing is not None else 0
        return outcome, None
    if converged and existing is not None:
        outcome.converged = True
        outcome.uid = existing.uid
        outcome.notes += _repair(existing, resolved)
        if not resolved.escaped_ref:
            outcome.notes += ssh.withdraw_undeclared(resolved.name, manifest.ssh)
        outcome.notes += _apply_volume_owners(
            manifest, resolved.name, granted, resolved.escaped_ref
        )
        if source.kind == "poke" and source.sha and not resolved.escaped_ref:
            existing.deployed_sha = source.sha
        with conf.lock("registry"):
            registry.save(existing, (0, users.group_id(units.GUARDEN_GROUP)))
        return outcome, None

    fresh = bool(resolved.escaped_ref) and (
        existing is None or resolved.escaped_ref not in existing.instances
    )
    if fresh:
        names.path_slug(str(resolved.ref))
    if fresh and existing is not None:
        outcome.notes += previews.admit(resolved, existing, now)
    held = existing.deployment(resolved.escaped_ref) if existing is not None else None
    outcome.fresh_volumes = bool(held and held.unseeded) or (
        bool(resolved.track.fork_from)
        and (fresh or (existing is None and resolved.track.kind == "slot"))
        and not _holds_volumes(resolved, manifest)
    )

    label, label_warnings = _source_label(source) if existing is None else (
        registry.SOURCE_MANUAL,
        [],
    )
    outcome.warnings += label_warnings

    if existing is None:
        outcome.notes += ssh.withdraw_undeclared(resolved.name)

    ingest = uuid.uuid4().hex if source_hash else None
    if existing is not None:
        _begin(existing, resolved.escaped_ref, ingest)
        with conf.lock("registry"):
            registry.save(existing, (0, users.group_id(units.GUARDEN_GROUP)))

    identity = users.ensure(resolved.name, paths.service_home(resolved.name))
    outcome.uid = identity.uid
    owner = users.tree_owner(identity)
    root_owner = (0, users.group_id(units.GUARDEN_GROUP))

    sourcetree.make_tree(resolved.name, owner, resolved.escaped_ref)
    sourcetree.copy_into_home(
        tree, resolved.name, owner,
        was_app=existing.app if existing is not None else "",
        domain=config.domain,
    )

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
    record.provides = list(manifest.provides)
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
    _begin(record, resolved.escaped_ref, ingest)

    _allocate(resolved, record, manifest, config, source, destinations)
    outcome.warnings += _left_behind(resolved.name, written, record.publication)

    if not resolved.track.gated:
        external = tuple(
            edges.credential_key(edge.auth, edge)
            for edge in manifest.needs
            if edge.tunnelled and edge.auth != edges.AUTH_NONE
        )
        gate.mint_generated(record, gate.schema_for(record), now, external)

    if outcome.fresh_volumes:
        record.deployment(resolved.escaped_ref).unseeded = True
        with conf.lock("registry"):
            registry.save(record, root_owner)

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
    _save_urls(record)

    def install(deploy: units.Deploy | None) -> None:
        if source.kind == "module":
            return
        with sourcetree.render_source(
            directory, resolved.track.name, [entry.source for entry in manifest.config_files]
        ) as staged:
            outcome.notes += units.install(
                staged, resolved.name, resolved.escaped_ref, source_hash or None, ingest, deploy,
                _tree_of_images(resolved, built, outcome.builds, source_hash or None),
            )

    outcome.finish = lambda: _finish(resolved, manifest, config, ingest, source.sha)
    return outcome, install


def _holds_volumes(resolved: names.Resolved, manifest: manifest_mod.Manifest) -> bool:
    """Whether a declared volume is on the disk already, as when only the record was lost."""
    return any(
        servicetree.is_directory(paths.volume(resolved.name, kind, vol, resolved.escaped_ref))
        for kind, declared in ((paths.STATE, manifest.state), (paths.BULK, manifest.bulk))
        for vol in declared
    )


def _begin(record, escaped_ref: str | None, ingest: str | None) -> None:
    held = record.deployment(escaped_ref)
    held.source_hash, held.ingest = None, ingest


def _save_urls(record) -> None:
    """Save the record, then make its URL credentials what it claims (`edges.install`)."""
    with conf.lock("registry"):
        registry.save(record, (0, users.group_id(units.GUARDEN_GROUP)))
    edges.compose_urls(record)


def _finish(resolved: names.Resolved, manifest: manifest_mod.Manifest, config,
            ingest: str | None, sha: str | None = None) -> list[str]:
    """Record the commit that is installed now and take the access it no longer declares;
    an ingest that failed before this leaves it all. One that another ingest of the ref
    has overtaken leaves it to that one."""
    ref = resolved.escaped_ref
    with conf.lock(f"record-{resolved.name}"):
        record = registry.load(resolved.name)
        held = record.deployment(ref) if record is not None else None
        if held is None or held.ingest != ingest:
            return []
        edges_gone = edges.release(record, ref or "", manifest, config)
        routes_gone = record.release_routes(ref or "", [route.host for route in manifest.routes])
        deployed = sha if sha and not ref else record.deployed_sha
        if edges_gone or routes_gone or deployed != record.deployed_sha:
            record.deployed_sha = deployed
            with conf.lock("registry"):
                registry.save(record, (0, users.group_id(units.GUARDEN_GROUP)))
        return [] if ref else ssh.withdraw_undeclared(resolved.name, manifest.ssh)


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
    answer the same-shaped `add --from /tmp` gives. An answer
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

    nonroot = imageusers.template_nonroot_uid(template_dir)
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
        root_owner = (0, users.group_id(units.GUARDEN_GROUP))

        sourcetree.make_tree(resolved.name, owner, resolved.escaped_ref)

        quadlet_dir = units.unit_dir(resolved.name, resolved.escaped_ref)
        servicetree.make_directory(quadlet_dir, owner)
        for path in sorted(template_dir.rglob("*")):
            if path.is_file():
                target = quadlet_dir / path.relative_to(template_dir)
                servicetree.write(target, path.read_text(encoding="utf-8"), paths.TREE_MODE, owner)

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
    record.hold_routes(resolved.escaped_ref or "", destinations)
    claim_route_hosts(
        record, resolved.track, destinations,
        holders=publications.host_holders(records, config),
        config=config,
    )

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
    record, track, manifest: manifest_mod.Manifest, config, name: str, ref: str | None = None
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

    A preview that is on record is asked about the private routes it held itself; a new one
    about every private route of the service, whose branch it may have renamed.
    """
    granted = overrides_mod.load(name)
    resolved = exposure.destinations(
        record,
        track,
        config.modules,
        set(granted.expose_tunnel),
        [route.host for route in manifest.routes],
    )
    recorded = getattr(record, "route_destinations", None) or {}
    on_record = record is not None and bool(ref) and ref in record.instances
    held = record.hosts_of(ref) if on_record else recorded
    known = {*recorded, *(record.route_hosts if record is not None else ())}
    _refuse_public_rename(
        name,
        gone={
            *granted.expose_tunnel,
            *granted.expose_tunnel_only,
            *(host for host in held if recorded.get(host, exposure.EDGE) != exposure.EDGE),
        } - resolved.keys(),
        public={
            route.host
            for route in manifest.routes
            if route.protocol != "tcp"
            and route.host not in known
            and resolved[route.host] == exposure.EDGE
        },
    )
    return {host: recorded.get(host, destination) for host, destination in resolved.items()}


def _refuse_public_rename(name: str, gone: set[str], public: set[str]) -> None:
    """A private route that is gone beside a new public one may be the same route under
    a new name, and a push must not publish it: the operator says which it is.

    A new TCP route is not asked about: it is public only once `weedr tcp open` names it.
    """
    if not gone or not public:
        return
    old, new = (", ".join(repr(label) for label in sorted(labels)) for labels in (gone, public))
    raise errors.GuardenError(
        f"{name}: the private route {old} is not in the manifest, and the new route {new} would "
        f"be public on the edge; if it was renamed, write the new name into [expose] tunnel of "
        f"{paths.overrides(name)}, and in place of the old one wherever that file has it; if the "
        f"new route is meant to be public, take the old name out of that file and deploy once "
        f"without either route",
        errors.HOST_NOT_AS_ASSUMED,
    )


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
    """Allocate the route host of every label in `destinations`, in place.

    **One writer for the name.** The record is the authority (spec 3.4): it is
    what `roots` renders, what `weedr share issue` grants, what `weedr service
    list` reports and what `twig` links to. A name derived at render time would
    be a second answer, and a grant could name a hostname the tunnel does not
    serve.

    What the record holds beside them stays: another preview may serve it, and the
    version that is running uses it until the new one is installed. The ref that no
    longer declares a host gives it back then (`_finish`).

    `weedr expose set` calls this too, so a destination change and any host
    recalculation stay in one act.
    """
    if holders is None:
        holders = publications.host_holders(_others(record.service), config)
    record.route_hosts |= {
        label: publications.claim_host(
            label,
            track.host_prefix,
            holders,
            record.service,
        )
        for label in destinations
    }
    record.route_destinations |= destinations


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


def _check_url_names(manifest: manifest_mod.Manifest, root: Path, environment: str) -> None:
    """The render's refusal of a taken `url:` name, made before anything is created."""
    if not any(edge.url for edge in manifest.needs):
        return
    schema: set[str] = set()
    with sourcetree.render_source(
        root, environment, [entry.source for entry in manifest.config_files]
    ) as staged:
        inputs = [staged / ".guarden", staged / "compose.yaml"]
        inputs += [staged / manifest.schema] if manifest.schema else []
        for source in inputs:
            within = [parent for parent in source.parents if staged in parent.parents]
            sourcetree.refuse_links([*within, source])
            sourcetree.refuse_links(source.rglob("*"))
        if manifest.schema:
            schema = {key.name for key in secretschema.read(staged / manifest.schema).keys}
        variables = render.declared_environment(staged)
    edges.check_urls(manifest, schema, variables)


def _installed_environment(name: str, escaped_ref: str | None = None) -> str:
    """The rendered variables, or nothing where the service put something else."""
    try:
        content = servicetree.read(units.unit_dir(name, escaped_ref) / render.ENV_FILE)
        return (content or b"").decode("utf-8")
    except (errors.GuardenError, UnicodeDecodeError):
        return ""


def converge_edges(name: str, escaped_ref: str | None = None) -> list[str]:
    """The consumer's edges, made ready for a start: each edge follows a provider
    whose publication moved, and each database edge gets the role its ingest could not
    create.

    An instance's own variables stay as they are, because the edge record is per
    service: its URL and its firewall accept follow, and its next ingest renders the rest.
    """
    with conf.lock(f"record-{name}"):
        record = registry.load(name)
        if record is None:
            return []
        moved, warnings = edges.follow_publications(record)
        if moved:
            with conf.lock("registry"):
                registry.save(record, (0, users.group_id(units.GUARDEN_GROUP)))
        if not escaped_ref:
            _follow_ports(name, record)
    if moved:
        try:
            firewall_mod.sync()
            firewall_mod.load_set()
        except errors.GuardenError as exc:
            sys.stderr.write(
                errors.warn(f"{name}: the firewall does not follow the moved port yet: {exc}")
                + "\n"
            )
    with conf.lock(f"record-{name}"):
        record = registry.load(name)
        return warnings + (edges.provision_pending(record) if record else [])


def _follow_ports(name: str, record) -> None:
    """The recorded ports in the slot's environment file, and no other line of it."""
    installed = _installed_environment(name)
    ports = edges.recorded_ports(
        record, dict(line.split("=", 1) for line in installed.split("\n") if "=" in line))
    lines = []
    for line in installed.split("\n"):
        variable = line.partition("=")[0]
        lines.append(f"{variable}={ports[variable]}" if variable in ports else line)
    if "\n".join(lines) == installed:
        return
    path, owner = units.unit_dir(name) / render.ENV_FILE, units.owner_of(record)
    servicetree.write(path, "\n".join(lines), paths.TREE_MODE, owner)


def _deployed_hash(record, escaped_ref: str | None) -> str:
    """What THIS ref last deployed from: the instance's own tree under its
    ref, the service's own tree otherwise.

    The registry is one file per service and an instance's `create()` saves
    the service's record, so the hash has to be read where the deploy that
    wrote it recorded it — a single top-level field was answered by whichever
    deploy ran last, service or instance, and the loser re-deployed a tree
    nothing had changed (review finding 1, spec 5.3's idempotency).
    """
    held = record.deployment(escaped_ref)
    return (held.source_hash if held is not None else "") or ""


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
    held = record.deployment(resolved.escaped_ref)
    if held is None or held.unseeded:
        return False
    if hosts is not None and record.hosts_of(resolved.escaped_ref or "") != hosts:
        return False
    declared = dict.fromkeys(manifest.state, "state")
    declared.update(dict.fromkeys(manifest.bulk, "bulk"))
    recorded = {volume.name: volume.kind for volume in record.volumes.values()}
    if not declared.items() <= recorded.items():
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
    carries them that way, and nothing else repairs them: `sourcetree.make_tree`'s walk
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
    service's own, and it is the CREATE path's walk (`sourcetree.make_tree`, and the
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
    manifest = manifest_mod.installed(record)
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


def _units_in(directory: Path) -> dict[str, unitsource.Unit]:
    return {
        path.stem: unitsource.parse(path) for path in sorted(directory.glob("*.container"))
    }


def _named_images(name: str, escaped_ref: str | None) -> set[str]:
    return {images.full(image) for image in imageusers.installed_images(name, escaped_ref).values()}


def _tree_of_images(
    resolved: names.Resolved, built: set[str], builds: frozenset[str], source_hash: str | None
) -> str | None:
    """The tree in the image names of an install: its own when its images (`builds`) are there,
    or no image is. Any other install keeps the one the installed units name, so they run the
    image that is there until a build replaces it."""
    kept = [image for image in _named_images(resolved.name, resolved.escaped_ref)
            if images.declared(image) in built]
    if not kept or (builds and builds <= set(images.held(resolved.name))):
        return source_hash
    trees = [found[3] for image in kept if (found := images.DEPLOY_TAG.match(image))]
    return next(iter(trees), None)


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
            new_path = paths.mount_source(resolved.name, kind, vol, resolved.escaped_ref)
            raise errors.GuardenError(
                f"{resolved.name}: volume {vol} is newly declared at {new_path}, but podman "
                f"already holds a named volume {vol} with this service's data; declare it "
                f"under another name and copy the data as {MOVING} says; to keep the name, save "
                f"it with `podman volume export {vol}`, run `podman volume rm {vol}`, both as "
                f"the user {resolved.name}, deploy, and unpack it into {new_path}",
                errors.REJECTED_INPUT,
            )
        if result.returncode != 1:
            detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
            raise errors.GuardenError(
                f"{resolved.name}: whether podman holds a named volume {vol} could not be "
                f"told: {detail}",
                errors.HOST_NOT_AS_ASSUMED,
            )


def _unrendered(resolved) -> list[unitsource.Unit]:
    """The installed units that no render wrote, as a template's: a rendered one has a pod
    and mounts no podman volume."""
    return [unit for unit in units.installed(resolved.name, resolved.escaped_ref)
            if not unit.get("Container", "Pod") or volumes.podman_volumes([unit])]


def _check_secrets(name: str, written: list[unitsource.Unit], manifest: manifest_mod.Manifest,
                   schema: secretschema.Schema) -> list[str]:
    """Refuse a manifest whose units would not ask for a credential the hand-written ones do:
    what fails after the deploy would not name the cause. One that arrives as another
    variable or file than before is said."""
    requests = render.secret_requests(manifest, schema)
    arrives = {_arrival(line) for line in requests}
    asked = {known: line for line in requests
             for known in (line.partition(",")[0], _arrival(line)[1])}
    changed = {line.partition(",")[0].strip(): line for unit in written
               for line in unit.get("Container", "Secret") if _arrival(line) not in arrives}
    lost = [key for key in gate.requests_of(written) if key not in asked]
    if lost:
        raise errors.GuardenError(
            f"{name}: the installed unit asks for the secret {', '.join(lost)}, and the units "
            f"of this manifest would not; declare it in the manifest's `schema:` file, and "
            f"under `env:` if the application reads a variable, or take its Secret= line out of "
            f"{units.unit_dir(name)}; nothing was changed",
            errors.REJECTED_INPUT,
        )
    return [
        f"{name}: the installed unit has Secret={line!r}, and from its next start on it is "
        f"{asked[key]!r}; the application has to read the credential there"
        for key, line in sorted(changed.items()) if key in asked
    ]


def _arrival(line: str) -> tuple[str, str]:
    """How a `Secret=` line reaches the container: the type and the variable or the file."""
    key, *options = line.split(",")
    given = dict(option.strip().partition("=")[::2] for option in options)
    return given.get("type", secretschema.TYPE_MOUNT), given.get("target", key.strip())


def _left_behind(name: str, written: list[unitsource.Unit],
                 publication: dict[str, int]) -> list[str]:
    """The ports and the podman volumes of hand-written units that a render does not keep."""
    said = []
    for unit in written:
        now = publication.get(unit.stem())
        said += [
            f"{name}: from its next start on, port {port} is closed; the manifest "
            + (f"publishes the container {unit.stem()} at {now}" if now
               else f"names no port of the container {unit.stem()}")
            for port in _published(unit) if port != str(now)
        ]
    return said + [
        f"{name}: the podman volume {volume!r} is not mounted from the next start on, and its "
        f"data stays there; {MOVING} says how to copy it"
        for volume in volumes.podman_volumes(written)
    ]


def _published(unit: unitsource.Unit) -> list[str]:
    """The host ports of a unit's `PublishPort=[[ip:]host:]container[/protocol]` lines."""
    values = [value.partition("/")[0].split(":") for value in unit.get("Container", "PublishPort")]
    return [parts[-2] for parts in values
            if len(parts) > 1 and parts[-2].replace("-", "").isdigit()]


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
    runner.stop_units(resolved.name)
    runner.autostart(resolved.name, None, [])
    for ref in record.instances:
        runner.autostart(resolved.name, ref, [])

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
    printed += ssh.withdraw_undeclared(name)
    if edges.release(record, ""):
        with conf.lock("registry"):
            registry.save(record, (0, users.group_id(units.GUARDEN_GROUP)))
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
        runner.stop_units(name)
        runner.autostart(name, None, [])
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
        registry.save(record, (0, users.group_id(units.GUARDEN_GROUP)))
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
