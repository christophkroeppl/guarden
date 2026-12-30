"""Building a service's images and the names they get in its own store.

`images` says what an image is called; this module makes the images, moves the names and
takes away what nothing needs any longer.
"""

from __future__ import annotations

import fcntl
import os
import re
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from guarden import (
    conf,
    errors,
    images,
    names,
    paths,
    registry,
    render,
    servicetree,
    tool,
    units,
    users,
)
from guarden import config as config_mod
from guarden import manifest as manifest_mod
from guarden import service as service_mod


def build(resolved: names.Resolved, config: config_mod.Config,
          from_arg: list[str] | None = None) -> list[str]:
    """`podman build` as the service user, from a confined source tree.

    The image references and recipes are the manifest's `build:` entries: a
    container, its `image:`, the Containerfile and context inside the service's
    tree, and the build args (the market among them). The tree is the service's
    home by default, or -- for a deploy -- the poke tree named by
    `--from poke <project>@<sha>`, which is confined to `paths.STAGING` and to
    the service's own project. `furrow` passes it because it builds BEFORE it
    installs the new tree into the home; building the home would build the
    previous deploy.

    The build runs on a copy of the tree under the service's home, never on the
    staged tree itself: guarden writes its ignore exclusion into the context,
    and the staged tree belongs to `hose`. Every image is built to a candidate
    tag first, so a failure on the third image leaves all images in use and running
    containers as they were. Once every build succeeded and every image's user could be
    read, a deploy's images get the names its units will carry (`images.deploy_tag`),
    and those of a build by hand the names the installed units carry.
    """
    record = registry.load(resolved.name)
    if record is None:
        raise errors.GuardenError(
            f"{resolved.name} has no registry entry, so there is nothing to build",
            errors.HOST_NOT_AS_ASSUMED,
        )

    home = paths.service_home(resolved.name)
    if not home.is_dir():
        raise errors.GuardenError(
            f"{resolved.name} has no home at {home}, so there is no tree to build",
            errors.HOST_NOT_AS_ASSUMED,
        )

    tree = _staged_tree(record, from_arg) if from_arg else home
    base = tree.joinpath(*record.app.split("/")) if record.app else tree
    manifest_path = service_mod._manifest_in(base, record.environment)
    manifest = manifest_mod.read(manifest_path, domain=config.domain)
    source = render.declared_source(base, manifest)
    render.check_containers(manifest, source)

    ref = resolved.escaped_ref
    named = {
        container: images.declared_or_built(base, resolved.name, container)
        for container in source.containers()
    }

    def accept(candidates: dict[str, str]) -> None:
        service_mod.refuse_image_users(resolved.name, record, source.units, named, candidates)

    def take(candidates: dict[str, str]) -> None:
        if from_arg:
            built_from = service_mod._source_hash(tree, tuple(manifest.config_files))
            names_of = {images.full(image): images.deploy_tag(image, ref, built_from)
                        for image in candidates}
        else:
            installed = service_mod.installed_images(resolved.name, ref)
            names_of = {images.declared(name): name for name in installed.values()}
        tags = {names_of.get(images.full(image), image): tag
                for image, tag in candidates.items()}
        with conf.lock(f"record-{resolved.name}"):
            _retag(resolved.name, tags)
        invalidate_owner(resolved.name, list(tags))

    entries = manifest.build
    if not entries:
        recipe = next(
            (name for name in ("Containerfile", "Dockerfile") if (base / name).is_file()), None
        )
        asked = images.built(base, manifest, resolved.name)
        entries = [
            manifest_mod.Build(container=container, dockerfile=recipe, context=".", image=image)
            for container, image in named.items()
            if images.full(image) in asked or not (asked or from_arg)
        ] if recipe else []
    built = []
    if entries:
        with conf.lock(f"build-{resolved.name}", how=fcntl.LOCK_SH):
            built = _build_declared(base, home, resolved.name, entries, accept, take,
                                    images.deployment_key(ref) if from_arg else None)

    if not built:
        raise errors.GuardenError(
            f"{resolved.name} has no unit source with a build instruction, so there is "
            f"nothing to build",
            errors.HOST_NOT_AS_ASSUMED,
        )

    return built


def _staged_tree(record: registry.Registry, from_arg: list[str]) -> Path:
    kind, source = from_arg
    if kind != "poke":
        raise errors.GuardenError(
            f"build --from takes `poke`, not {kind!r}; a build has one confined source",
            errors.REJECTED_INPUT,
        )
    project, separator, sha = source.partition("@")
    if not separator or not sha:
        raise errors.GuardenError(
            f"build --from poke needs <project>@<sha>, not {source!r}",
            errors.REJECTED_INPUT,
        )
    if project != record.project:
        raise errors.GuardenError(
            f"{record.service} belongs to project {record.project!r}, and the staged "
            f"tree names {project!r}",
            errors.REJECTED_INPUT,
        )
    root = paths.STAGING.resolve()
    candidate = paths.STAGING / project / sha
    try:
        tree = candidate.resolve(strict=True)
    except FileNotFoundError:
        raise errors.GuardenError(
            f"the staged tree {candidate} does not exist",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    if root not in tree.parents or tree.parent != (paths.STAGING / project).resolve():
        raise errors.GuardenError(
            f"the staged tree {tree} is not one project's own staging directory under "
            f"{root}",
            errors.HOST_NOT_AS_ASSUMED,
        )

    # The path as root names it, so that every level under STAGING is opened as itself.
    return paths.STAGING / tree.relative_to(root)


CANDIDATE_TAG = re.compile(r":candidate-(\d+)(?:-(\d+)(?:-.+)?)?\Z")


def _candidate(reference: str) -> str:
    name, _, tag = images.full(reference).rpartition(":")
    return f"{name}:candidate-{os.getpid()}-{tool.began(os.getpid())}-{tag}"


def _drop_leftover_tags(service_name: str, deploying: str | None) -> None:
    """The names nothing needs any longer, before a build adds its own: those of builds that
    were killed (the process each one names is gone; a tag from before the start time was part
    of it names its process by the pid alone), of older or refused deploys of the deployment
    that `deploying` is the key of, of previews that are gone, and the declared name a
    deploy's own name has taken over from.
    What an installed unit names or a container was made from stays, and so do the images
    a deployment has built and not installed yet: only its own deploy, one at a time, knows
    that it needs them no longer."""

    def runs(pid: str, began: str | None) -> bool:
        now = tool.began(int(pid))
        return now is not None and began in (None, str(now))

    refs = [None, *registry.require(service_name).instances]
    installed = {
        images.full(image)
        for ref in refs for image in service_mod.installed_images(service_name, ref).values()
    }
    used = installed | set(images.in_containers(service_name))
    replaced = {images.declared(image) for image in installed}
    others = {images.deployment_key(ref) for ref in refs} - {deploying}

    def left_over(tag: str) -> bool:
        if tag in used:
            return False
        if found := images.DEPLOY_TAG.match(tag):
            return found[2] not in others
        found = CANDIDATE_TAG.search(tag)
        return not runs(*found.groups()) if found else tag in replaced

    _drop_candidates(
        service_name, [tag for tag in images.held(service_name) if left_over(tag)])


def prune(service_name: str) -> None:
    """Remove every image that has no name and no container. A running build of the service
    has such images of its own, so it holds the lock and the next start does this."""
    try:
        with conf.lock(f"build-{service_name}", how=fcntl.LOCK_EX | fcntl.LOCK_NB):
            tool.run(
                tool.runuser_as(service_name, "podman", "image", "prune", "--force"),
                cwd=paths.service_home(service_name), limit=tool.LONG_LIMIT,
            )
    except BlockingIOError:
        return
    except (errors.GuardenError, OSError) as exc:
        sys.stderr.write(errors.warn(
            f"{service_name}: old images stay: {errors.oneline(str(exc))}") + "\n")


def _drop_candidates(service: str, tags: list[str]) -> None:
    """Untagged and not removed: a container may still run what a tag names."""
    home = paths.service_home(service)
    for tag in tags:
        result = tool.call(tool.runuser_as(service, "podman", "untag", tag, tag), cwd=home)
        if not result.ok:
            detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
            sys.stderr.write(errors.warn(f"build {service}: {tag} stays: {detail}") + "\n")


def _image_id(service: str, reference: str, home: Path) -> str:
    """The image ID a reference holds now, or "" when nothing holds it."""
    result = tool.call(
        tool.runuser_as(
            service, "podman", "image", "inspect", "--format", "{{.ID}}", reference
        ),
        cwd=home,
    )
    return result.stdout.strip() if result.ok else ""


def _build_declared(
    tree: Path,
    home: Path,
    service: str,
    entries: list[manifest_mod.Build],
    accept: Callable[[dict[str, str]], None],
    take: Callable[[dict[str, str]], None],
    deploying: str | None,
) -> list[str]:
    """Build each manifest `build:` entry from a scratch copy of the tree.

    `accept` is given each image and its candidate, and raises to keep the old images.
    `take` is given the same next: the candidate tags go when it returns.
    """
    scratch = home / f".build-context-{os.getpid()}"

    def host_owned(relative: Path) -> bool:
        return len(relative.parts) == 1 and (
            relative.name in (".local", ".config") or relative.name.startswith(".build-context")
        )

    def drop_scratch() -> None:
        with suppress(errors.GuardenError):
            servicetree.remove(scratch)

    try:
        _drop_leftover_tags(service, deploying)
    except (errors.GuardenError, OSError) as exc:
        sys.stderr.write(errors.warn(
            f"{service}: old image names stay: {errors.oneline(str(exc))}") + "\n")
    servicetree.remove(scratch)
    try:
        servicetree.copy(tree, scratch, users.passwd_entries()[service], skip=host_owned)
        confined = scratch.resolve()
        for root, directories, files in os.walk(scratch):
            for name in directories + files:
                item = Path(root) / name
                if item.is_symlink():
                    try:
                        target = item.resolve()
                    except (OSError, RuntimeError):
                        raise errors.GuardenError(
                            f"build {service}: the link {item} cannot be resolved",
                            errors.HOST_NOT_AS_ASSUMED,
                        ) from None
                    if target != confined and confined not in target.parents:
                        raise errors.GuardenError(
                            f"build {service}: the link {item} points outside the build context",
                            errors.HOST_NOT_AS_ASSUMED,
                        )
    except BaseException:
        drop_scratch()
        raise
    built: list[tuple[str, str]] = []
    try:
        for entry in entries:
            context = scratch / entry.context
            dockerfile = (context / entry.dockerfile).resolve()
            if context.resolve() not in dockerfile.parents or not dockerfile.is_file():
                raise errors.GuardenError(
                    f"build {service}: {entry.dockerfile!r} is not a file inside "
                    f"{entry.context!r}",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            service_mod.write_build_exclusions(context, (0, 0))
            candidate = _candidate(entry.image)
            argv = ["build", "--tag", candidate, "-f", str(dockerfile)]
            for key, value in sorted(entry.args.items()):
                argv += ["--build-arg", f"{key}={value}"]
            argv.append(".")
            with servicetree.directory(context) as held:
                result = tool.call(
                    tool.runuser_as(service, "podman", *argv), cwd=held, limit=tool.LONG_LIMIT
                )
            if not result.ok:
                detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
                raise errors.GuardenError(
                    f"build {service}: podman build exited {result.returncode}: {detail}",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            built.append((entry.image, candidate))
        accept(dict(built))
        take(dict(built))
    finally:
        drop_scratch()
        _drop_candidates(service, [candidate for _, candidate in built])
    return [image for image, _ in built]


def _retag(service: str, images: dict[str, str]) -> None:
    """Give each reference the image that its candidate tag holds, or change none."""
    home = paths.service_home(service)
    previous = {image: _image_id(service, image, home) for image in images}
    retagged: list[str] = []
    try:
        for image, candidate in images.items():
            result = tool.call(
                tool.runuser_as(service, "podman", "tag", candidate, image), cwd=home
            )
            if not result.ok:
                detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
                raise errors.GuardenError(
                    f"{service}: podman tag exited {result.returncode}: {detail}",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            retagged.append(image)
    except errors.GuardenError:
        for image in retagged:
            before = previous.get(image)
            undo = ("tag", before, image) if before else ("untag", image, image)
            try:
                tool.run(tool.runuser_as(service, "podman", *undo), cwd=home)
            except (errors.GuardenError, OSError) as exc:
                sys.stderr.write(errors.warn(
                    f"{service}: {image} could not be put back: {errors.oneline(str(exc))}"
                ) + "\n")
        raise


def invalidate_owner(name: str, references: list[str]) -> None:
    """Take the probe's answer away from a rebuilt image, so the next start is
    the probe's condition again for the units that name it.

    `owner_image` records the REFERENCE and the build re-tags it, which is
    why the reference is not an anchor: whatever the record holds for one of
    `references` was read from the image that tag used to point at. Under the
    registry lock and re-read inside it, the way every other registry writer
    does it (spec 3.5) — a start probing this record must not have its answer
    overwritten by a copy read before the build finished.

    Two shapes, matching what the record holds. The scalar anchor goes whole:
    `owner_uid`, `owner_gid` and `owner_image` are ONE answer, and a record
    missing the uid is the probe's condition for every image. A per-unit entry
    goes only for the image it names, so a service whose other unit names an
    untouched image keeps that pair — and the probe's plan then asks for the
    rebuilt one alone.
    """
    with conf.lock(f"record-{name}", "registry"):
        record = registry.load(name)
        if record is None:
            return
        stale = {images.full(reference) for reference in references}
        touched = False
        if record.owner_image and images.full(record.owner_image) in stale:
            record.owner_uid = None
            record.owner_gid = None
            record.owner_image = None
            touched = True
        for stem, entry in list(record.owner_units.items()):
            if images.full(entry.image) in stale:
                del record.owner_units[stem]
                touched = True
        if touched:
            registry.save(record, (0, users.group_id(units.GUARDEN_GROUP)))
