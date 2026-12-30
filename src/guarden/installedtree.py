"""guarden's own files under `/usr/lib/guarden`, against the source tree they come from."""

from __future__ import annotations

import os
from pathlib import Path

from guarden import hosttool as h
from guarden import packagelist, paths

_PROGRAMS = ("soil", "weedr", "loom", "roots", "twig", "furrow", "hose", "stakes",
             "cfranges")

SHEBANG = "#!/usr/bin/env python3"

BOOTSTRAP = (
    "import sys, pathlib\n"
    "_guarden_lib = pathlib.Path(__file__).resolve().parent.parent / 'lib'\n"
    "sys.path.insert(0, str(_guarden_lib if (_guarden_lib / 'guarden').is_dir()\n"
    "                      else pathlib.Path(__file__).resolve().parent.parent))\n"
)


def _with_bootstrap(body: str) -> str:
    """The module's own text, able to import the package it ships beside."""
    lines = body.split("\n")
    at = 0
    if lines and lines[0].startswith('"""'):
        at = 1
        while at < len(lines) and not lines[at].rstrip().endswith('"""'):
            at += 1
        at += 1
    while at < len(lines) and (
        not lines[at].strip() or lines[at].startswith(("from __future__", "#"))
    ):
        at += 1
    head, tail = "\n".join(lines[:at]), "\n".join(lines[at:])
    return f"{head}\n{BOOTSTRAP}\n{tail}"


def _checkout() -> Path | None:
    """The checkout's `src/`, or None when the installed tree is the only code.

    Reading the installed tree back as the source is what made a changed program
    or module invisible to `soil install`, so the checkout is preferred and an
    installed host with none has nothing to compare against (ticket 275).
    """
    running = Path(__file__).resolve().parent.parent
    if running != paths.LIBDIR.resolve():
        return running if (running / "guarden").is_dir() else None
    candidate = paths.CHECKOUT / "src"
    return candidate if (candidate / "guarden").is_dir() else None


def _source_tree() -> Path:
    """Where guarden's own files are read from: the checkout, else the installed tree."""
    return _checkout() or Path(__file__).resolve().parent.parent


def _program_bytes(program: str) -> str:
    """An installed program: the module, bootstrapped, with its interpreter line."""
    body = (_source_tree() / "guarden" / f"{program}.py").read_text(encoding="utf-8")
    return f"{SHEBANG}\n{_with_bootstrap(body)}"


RETIRED_INSTALLED = (
    paths.LIBDIR / "guarden" / "tunnel_dns.py",
    paths.MODULES / "cloudflared" / "cloudflared-production" / ".guarden" / "quadlet"
    / "cloudflared-dns.container",
)

INSTALLED_MANIFEST = paths.USR_LIB_GUARDEN / "installed-files"


def _ignored_owned(relative: Path) -> bool:
    return "__pycache__" in relative.parts or relative.suffix == ".pyc"


def _root_owned(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (info.st_uid, info.st_gid) == (0, 0)


def _owned_files(root: Path) -> dict[Path, Path]:
    out: dict[Path, Path] = {}
    if not root.is_dir():
        return out
    for current, directories, files in os.walk(root):
        base = Path(current)
        directories[:] = [name for name in directories if name != "__pycache__"]
        for name in files:
            path = base / name
            relative = path.relative_to(root)
            if _ignored_owned(relative):
                continue
            out[relative] = path
    return out


def _extras(source: Path, installed: Path) -> list[Path]:
    source_files = _owned_files(source)
    return sorted(
        path
        for relative, path in _owned_files(installed).items()
        if relative not in source_files
    )


def _manifest_entries() -> set[str] | None:
    try:
        text = INSTALLED_MANIFEST.read_text(encoding="utf-8")
    except OSError:
        return None
    return {
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def _manifest_expected(prefix: str, manifest: set[str]) -> set[Path]:
    marker = prefix.rstrip("/") + "/"
    return {
        Path(entry[len(marker):])
        for entry in manifest
        if entry.startswith(marker)
    }


def _manifest_for_tree(tree: str) -> set[Path] | None:
    manifest = _manifest_entries()
    if manifest is None:
        return None
    return _manifest_expected(tree, manifest)


def _write_installed_manifest() -> None:
    source = _checkout()
    if source is None:
        return
    entries: set[str] = {f"bin/{program}" for program in _PROGRAMS}
    for path in (source / "guarden").glob("*.py"):
        if paths.LIBDIR / "guarden" / path.name in RETIRED_INSTALLED:
            continue
        entries.add(f"lib/guarden/{path.name}")
    templates = source / "guarden" / "templates"
    if templates.is_dir():
        for path in sorted(templates.rglob("*")):
            if path.is_file():
                entries.add(f"templates/{path.relative_to(templates).as_posix()}")
    modules = _modules_source()
    for relative in sorted(_owned_files(modules)):
        if paths.MODULES / relative in RETIRED_INSTALLED:
            continue
        entries.add(f"modules/{relative.as_posix()}")
    package_list = _packagelist_source() / packagelist.LIST_NAME
    if package_list.is_file():
        entries.add(f"packages/{packagelist.LIST_NAME}")
    h.write_file(INSTALLED_MANIFEST, "\n".join(sorted(entries)) + "\n", 0o644)


def _remove_extras_expected(installed: Path, expected: set[Path]) -> None:
    for relative, path in _owned_files(installed).items():
        if relative not in expected and (path.is_symlink() or path.is_file()):
            path.unlink()
    _prune_empty_dirs(installed)


def _prune_empty_dirs(root: Path) -> None:
    if not root.is_dir():
        return
    for current, _directories, _files in os.walk(root, topdown=False):
        base = Path(current)
        if base == root:
            continue
        if base.name == "__pycache__":
            continue
        try:
            base.rmdir()
        except OSError:
            pass


def _remove_extras(source: Path, installed: Path) -> None:
    for path in _extras(source, installed):
        if path.is_symlink() or path.is_file():
            path.unlink()
    _prune_empty_dirs(installed)


def _remove_retired() -> None:
    for path in RETIRED_INSTALLED:
        if path.is_symlink() or path.is_file():
            path.unlink()
        _prune_empty_dirs(path.parent)


def _install_programs() -> None:
    source = _source_tree()
    _remove_retired()
    binaries = paths.BIN
    for program in _PROGRAMS:
        h.write_file(binaries / program, _program_bytes(program), 0o755)
    h.run_or_die("chown", "-R", "root:root", str(binaries))
    h.run_or_die("install", "-d", "-m", "0755", "-o", "root", "-g", "root",
                 str(paths.LIBDIR / "guarden"))
    for module in sorted((source / "guarden").glob("*.py")):
        target = paths.LIBDIR / "guarden" / module.name
        if target == module or target in RETIRED_INSTALLED:
            continue
        h.run_or_die("install", "-m", "0644", "-o", "root", "-g", "root",
                     str(module), str(target))
    if source.resolve() != paths.LIBDIR.resolve():
        _remove_extras(source / "guarden", paths.LIBDIR / "guarden")
    else:
        expected = _manifest_for_tree("lib/guarden")
        if expected is not None:
            _remove_extras_expected(paths.LIBDIR / "guarden", expected)
        else:
            _prune_empty_dirs(paths.LIBDIR / "guarden")
    templates = source / "guarden" / "templates"
    if templates.is_dir() and templates.resolve() != paths.TEMPLATES.resolve():
        h.run_or_die("cp", "-r", "-T", str(templates), str(paths.TEMPLATES))
    _write_installed_manifest()


def _programs_installed() -> bool:
    """Whether the installed programs and package are the source's, bytes and all.

    Contents, not existence: a program or a module that kept its name and changed
    its bytes was never re-installed, so the host kept running the old code. A
    host with no checkout reads the installed tree back, and has nothing to
    compare; retired installed files are still drift, and when an installed-files
    manifest exists its listed paths are the truth for extras in the no-checkout case.
    """
    if any(path.is_symlink() or path.exists() for path in RETIRED_INSTALLED):
        return False
    source = _checkout()
    if source is None:
        if not all((paths.BIN / program).is_file() for program in _PROGRAMS):
            return False
        expected = _manifest_for_tree("lib/guarden")
        if expected is not None:
            installed = _owned_files(paths.LIBDIR / "guarden")
            if any(relative not in expected for relative in installed):
                return False
            if any(relative not in installed for relative in expected):
                return False
        return True
    for program in _PROGRAMS:
        installed = paths.BIN / program
        if not installed.is_file():
            return False
        if installed.read_text(encoding="utf-8") != _program_bytes(program):
            return False
        if not _root_owned(installed):
            return False
    for module in sorted((source / "guarden").glob("*.py")):
        installed = paths.LIBDIR / "guarden" / module.name
        if installed in RETIRED_INSTALLED:
            continue
        if not installed.is_file():
            return False
        if installed.read_bytes() != module.read_bytes():
            return False
        if not _root_owned(installed):
            return False
    if _extras(source / "guarden", paths.LIBDIR / "guarden"):
        return False
    return True


def _programs_runnable() -> bool:
    """Whether each installed program starts with an interpreter line.

    A `/usr/bin/soil` symlink to a file that begins with a docstring is a link to
    something the kernel cannot execute: the shell that claims it runs the
    docstring and reports `command not found` for whatever arguments followed.
    The programs are modules (spec 11, no shell entry point), so they carry no
    shebang in the checkout; the installed copy is a *program* and needs one, and
    prepending it is what makes spec 2's symlink a working command rather than a
    file that exists.
    """
    binaries = paths.BIN
    return all(
        (binaries / program).is_file()
        and (binaries / program).read_text(encoding="utf-8").startswith("#!")
        for program in _PROGRAMS
    )


def _make_programs_runnable() -> None:
    """Prepend `#!/usr/bin/env python3` to each installed program.

    Written through the spec 3.5 protocol like every other file, and rebuilt from
    the checkout each time rather than edited in place: a second apply must be a
    no-op, and appending a second shebang to an already-prefixed file would not
    be one. The interpreter is the distribution's `python3`, which is what the
    runtime dependencies assume and what `python3-yaml` and `python3-jinja2` are
    installed for.
    """
    for program in _PROGRAMS:
        h.write_file(paths.BIN / program, _program_bytes(program), 0o755)
    h.run_or_die("chown", "-R", "root:root", str(paths.BIN))


def _templates_installed() -> bool:
    """Whether the installed templates are the checkout's, contents and all.

    Contents, not existence, for the reason `_modules_installed` gives — and
    **recursively**, because `convert/` is the first subdirectory `templates/`
    has ever had and a walker that skipped directories reported a host
    converged while the conversion machinery under it was stale or absent.
    """
    installed = paths.TEMPLATES
    source = _source_tree() / "guarden" / "templates"
    if not source.is_dir() or source.resolve() == installed.resolve():
        expected = _manifest_for_tree("templates")
        if expected is not None:
            held = _owned_files(installed)
            if any(relative not in expected for relative in held):
                return False
            if any(relative not in held for relative in expected):
                return False
        return True
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        target = installed / relative
        if path.is_dir():
            if not target.is_dir():
                return False
            continue
        if not target.is_file() or target.read_bytes() != path.read_bytes():
            return False
    if source.resolve() != installed.resolve() and _extras(source, installed):
        return False
    return True


def _link_target(program: str) -> str:
    """Where `/usr/bin/<program>` points, as a root-absolute path.

    Absolute rather than relative to the link so that `readlink` on the host
    answers the same thing an operator reading `/usr/bin/soil` would, and so a
    link is comparable as text in `--check` — a relative target would hold
    correctly while pointing somewhere the checker computed differently.
    """
    return str(paths.BIN / program)


def _program_linked(program: str) -> bool:
    """Whether `/usr/bin/<program>` is a symlink into the installed tree."""
    link = paths.USR_BIN / program
    if not link.is_symlink():
        return False
    return os.readlink(link) == _link_target(program)


def _link_programs() -> None:
    """One symlink per program in `/usr/bin`, pointing into `/usr/lib/guarden`.

    spec 2. Without this a program is installed and cannot be run by name: the
    programs are the interface, and a box where `loom` exists under
    `/usr/lib/guarden/bin` and not on `PATH` is a box whose interface is a
    directory listing.

    The link is replaced rather than followed: `ln -sfn` is idempotent, so a
    converged host re-links nothing, and a `/usr/bin/loom` that something else
    put there is corrected rather than silently kept.
    """
    paths.USR_BIN.mkdir(parents=True, exist_ok=True)
    for program in _PROGRAMS:
        h.run_or_die("ln", "-sfn", _link_target(program), str(paths.USR_BIN / program))


def _install_templates() -> None:
    """The templates tree, directories included.

    Same walk and the same shape as `_install_modules`, and for the reason the
    review measured: `install -m 0644 <directory> <dst>` prints "omitting
    directory" and exits 1, so a file-only walk fails on every host that has to
    install the templates at all (and the walk above would not notice the
    directory was never repaired). Modes follow the exec bit, `-D` makes the
    parent, and `convert/`'s shipped script keeps its 0755.
    """
    source = _source_tree() / "guarden" / "templates"
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        target = paths.TEMPLATES / relative
        if path.is_dir():
            h.run_or_die("install", "-d", "-m", "0755", "-o", "root", "-g", "root", str(target))
            continue
        mode = "0755" if os.access(path, os.X_OK) else "0644"
        h.run_or_die("install", "-D", "-m", mode, "-o", "root", "-g", "root",
                     str(path), str(target))
    if source.is_dir() and source.resolve() != paths.TEMPLATES.resolve():
        _remove_extras(source, paths.TEMPLATES)
    else:
        expected = _manifest_for_tree("templates")
        if expected is not None:
            _remove_extras_expected(paths.TEMPLATES, expected)
    _write_installed_manifest()


def _packagelist_source() -> Path:
    """The one package list: the checkout's `packages/`, or the installed copy.

    Same order and reason as `_modules_source`: a converge that read a stale
    installed list would be a different program on a developer's box than on a
    host.
    """
    beside = _source_tree().parent / "packages"
    return beside if beside.is_dir() else paths.PACKAGES


def _install_packagelist() -> None:
    source = _packagelist_source() / packagelist.LIST_NAME
    target = paths.PACKAGES / packagelist.LIST_NAME
    if source != target:
        h.run_or_die("install", "-d", "-m", "0755", "-o", "root", "-g", "root",
                     str(paths.PACKAGES))
        h.run_or_die("install", "-m", "0644", "-o", "root", "-g", "root",
                     str(source), str(target))
    _write_installed_manifest()


def _packagelist_installed() -> bool:
    """Whether the one package list is where the installed programs read it.

    Contents, not existence: an edited list keeps its name, so a host that
    never re-installed it answers for a different set of packages than the
    checkout's.
    """
    source = _packagelist_source() / packagelist.LIST_NAME
    target = paths.PACKAGES / packagelist.LIST_NAME
    if source == target:
        return target.is_file()
    if not target.is_file():
        return False
    return target.read_bytes() == source.read_bytes()


def _install_modules() -> None:
    source = _modules_source()
    _remove_retired()
    if source.resolve() != paths.MODULES.resolve():
        for module in sorted(path for path in source.iterdir() if path.is_dir()):
            target = paths.MODULES / module.name
            h.run_or_die("install", "-d", "-m", "0755", "-o", "root", "-g", "root", str(target))
            for path in sorted(module.rglob("*")):
                relative = path.relative_to(module)
                if paths.MODULES / module.name / relative in RETIRED_INSTALLED:
                    continue
                if path.is_dir():
                    h.run_or_die("install", "-d", "-m", "0755", "-o", "root", "-g", "root",
                                 str(paths.MODULES / module.name / relative))
                    continue
                mode = "0755" if os.access(path, os.X_OK) else "0644"
                h.run_or_die("install", "-D", "-m", mode, "-o", "root", "-g", "root",
                             str(path), str(paths.MODULES / module.name / relative))
        _remove_extras(source, paths.MODULES)
    else:
        expected = _manifest_for_tree("modules")
        if expected is not None:
            _remove_extras_expected(paths.MODULES, expected)
    h.run_or_die("chown", "-R", "root:root", str(paths.MODULES))
    _write_installed_manifest()


_MODULES_FALLBACK_WARNED = False


def _modules_source() -> Path:
    """The checkout's `modules/`, or the installed copy on a host that has one.

    Same shape as the template lookup: a development checkout is where the
    module being edited and the module being read are the same file, and a
    converge that read a stale installed copy would be a different program on a
    developer's box than on a host.
    """
    global _MODULES_FALLBACK_WARNED
    beside = _source_tree().parent / "modules"
    if beside.is_dir():
        return beside
    if not _MODULES_FALLBACK_WARNED:
        _MODULES_FALLBACK_WARNED = True
        if beside.resolve() == paths.MODULES.resolve():
            h.warn(
                f"no modules directory at {beside}, so this installation "
                "carries no module definitions"
            )
        else:
            h.warn(
                f"no modules directory beside the guarden source tree at {beside}; "
                f"using the installed modules at {paths.MODULES}"
            )
    return paths.MODULES


def _modules_installed() -> bool:
    """Whether the installed modules are the checkout's, contents and all.

    Contents, not existence: an edited file kept its name and was never
    re-installed, so the host kept the old bytes. With no checkout the installed
    manifest lists the owned files; without either, only the retired paths are checked.
    """
    if any(path.is_symlink() or path.exists() for path in RETIRED_INSTALLED):
        return False
    source = _modules_source()
    if source.resolve() == paths.MODULES.resolve():
        expected = _manifest_for_tree("modules")
        if expected is not None:
            held = _owned_files(paths.MODULES)
            if any(relative not in expected for relative in held):
                return False
            if any(relative not in held for relative in expected):
                return False
        return True
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        installed = paths.MODULES / path.relative_to(source)
        if installed in RETIRED_INSTALLED:
            continue
        if not installed.is_file():
            return False
        if installed.read_bytes() != path.read_bytes():
            return False
        if not _root_owned(installed):
            return False
    if _extras(source, paths.MODULES):
        return False
    return True
