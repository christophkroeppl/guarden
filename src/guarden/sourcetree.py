"""A service's source tree: what of it is the source's, its copy in the home, its hash, and
the readable stage a render reads."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

import yaml

from guarden import compose, errors, paths, registry, render, secretschema, servicetree, volumes
from guarden import manifest as manifest_mod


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


_BUILD_INPUTS = (Path("Containerfile"), Path(".dockerignore"))

_BUILD_EXCLUSIONS = (
    ".local/share/containers",
    ".config/containers",
)

_BUILD_IGNORE_NAMES = (".containerignore", ".dockerignore")

_BUILD_MARKER = "# guarden: the podman store and the rendered units are never in the build context"

_IGNORE_MODE = 0o644

_SOURCE_DIRECTORY_MODE = 0o755


def check_config_sources(
    directory: Path, manifest: manifest_mod.Manifest, tree: Path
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
    app_relative = directory.relative_to(tree)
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


def make_tree(name: str, owner: tuple[int, int], escaped_ref: str | None = None) -> None:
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

    servicetree.own_tree(tree, owner, paths.TREE_MODE, excluded)


def source_hash(directory: Path) -> str:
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
    h = hashlib.sha256()
    for path in sorted(_tree_paths(directory)):
        if not path.is_file():
            continue
        h.update(path.relative_to(directory).as_posix().encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def copy_into_home(
    tree: Path, name: str, owner: tuple[int, int], *,
    was_app: str = "", track_manifest: Path | None = None, domain: str = "",
) -> None:
    """Make the home hold this tree and nothing an earlier deploy copied from another.

    `was_app` is the app root of that earlier deploy. A track's own manifest is copied
    a second time, as the base one, and every manifest in the home gets its domain.
    """
    home = paths.service_home(name)
    copied = servicetree.files(tree, _excluded_from_source)
    if track_manifest:
        copied.add(manifest_mod.MANIFEST_REL)
    own_home = tree == home
    if not own_home:
        _drop_stale_source(name, was_app, copied)
    _copy_source(tree, name, owner)
    if track_manifest:
        servicetree.copy(
            track_manifest, home / manifest_mod.MANIFEST_REL, owner, from_anywhere=True
        )
    if not own_home:
        registry.save_source(name, copied)
    _resolve_home_manifests(home, domain)


def _drop_stale_source(name: str, app: str, copied: set[Path]) -> None:
    """Take out of the home what an earlier deploy copied and this tree no longer ships.

    What was copied is read from the root-owned list beside the registry entry, so a
    file the service wrote itself stays. A home without a list was last deployed by a
    guarden that kept none: there, only the unit source and the manifests count. An
    ignore file a build wrote goes too: it repeats the patterns of an earlier tree.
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
    held |= {Path(ignore) for ignore in _BUILD_IGNORE_NAMES if _wrote_ignore(home / ignore)}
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
    (`weedr._build_declared`), because the home's store grows after this copy and a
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
        directory_mode=_SOURCE_DIRECTORY_MODE,
        from_anywhere=True,
    )


_PODMAN_STORE_PARTS = paths.PODMAN_STORE.parts

_PODMAN_CONFIG_PARTS = paths.QUADLET.parts[:2]


def _tree_paths(directory: Path) -> Iterator[Path]:
    """Every path under `directory` that is the source's, pruning the rest.

    The podman store and the snapper subtree are pruned at the directory
    before they are walked: a home can hold millions of overlay entries, and
    materialising them just to skip each one is how an ingest ran out of
    memory.
    """
    for root, directories, files in os.walk(directory):
        relative = Path(root).relative_to(directory)
        directories[:] = [
            name
            for name in directories
            if not _excluded_from_source(relative / name if relative.parts else Path(name))
        ]
        yield Path(root)
        for name in files:
            entry = relative / name if relative.parts else Path(name)
            if _excluded_from_source(entry):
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
    guarden_lines = [_BUILD_MARKER, *_BUILD_EXCLUSIONS]
    source_lines: list[str] = []
    seen: set[str] = set()
    for name in _BUILD_IGNORE_NAMES:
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
    for name in _BUILD_IGNORE_NAMES:
        body = "\n".join([*source_lines, *guarden_lines]) + "\n"
        servicetree.write(home / name, body, _IGNORE_MODE, owner)


def _wrote_ignore(path: Path) -> bool:
    """Whether a build wrote this ignore file (`write_build_exclusions`)."""
    try:
        content = servicetree.read(path)
    except servicetree.Refused:
        return False
    return content is not None and _BUILD_MARKER.encode() in content


def _source_ignore_lines(body: str) -> list[str]:
    """The source's own patterns, with guarden's previous block removed.

    The marker is where guarden's part begins, so a file that already carries
    one is truncated there and the source's part is kept — which is what makes
    the merge idempotent and what keeps a service that edits its own home's
    ignore file from accumulating guarden's block on every build.
    """
    lines: list[str] = []
    for line in body.splitlines():
        if line.strip() == _BUILD_MARKER:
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


def refuse_symlinked_manifests(root: Path) -> None:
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


def refuse_links(paths_read: Iterable[Path]) -> None:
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
def render_source(
    directory: Path, environment: str | None, config_files=()
) -> Iterator[Path]:
    """The render inputs where `loom` — running as `guarden` — can read them.

    `units.install` hands its source to `loom` through `runuser -u guarden`,
    and a source inside a service's own tree is `0700` to that
    service (`TREE_MODE`, spec 2.1): the renderer got `EACCES`, `Path.is_file()`
    swallowed it as "not there", and `render` answered that a manifest which is
    present "does not exist" (measured 2026-10-18, `weedr service add
    myapp-staging --from myapp-production`, whose source is production's home —
    and the same failure waits behind the home-fallback in `service._deploy_tree`,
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
    nothing after it. `source_hash` hashes the **original** directory (a poke's
    staging tree or the source's own home, by design — 00d0150), never this
    copy; `manifest.in_tree` resolves a manifest from the source directory or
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
        for relative_input in (".guarden", "compose.yaml", *map(str, _BUILD_INPUTS)):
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
        refuse_links([stage, *sorted(stage.rglob("*"))])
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
    path = manifest_mod.in_tree(directory, environment)
    try:
        document = yaml.safe_load(_read_manifest_text(path))
    except (errors.GuardenError, UnicodeDecodeError, yaml.YAMLError):
        return None
    if not isinstance(document, dict):
        return None
    named = manifest_mod._schema(document.get("schema"), path)
    return directory / named if named and (directory / named).is_file() else None
