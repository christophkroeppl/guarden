"""Root acting inside a tree a service controls.

A service's uid owns everything below `services/<name>`, so at any moment it can
put a link, or another directory, at any name there. A path checked and then used
is therefore two questions with two answers. Nothing here asks twice: every
operation starts at a directory only root can change, opens each level under it
with `O_NOFOLLOW`, and acts on what it holds open.

**A caller names a path and this module decides how to reach it.** The rules are
the same for every operation:

- a link on the way to the path is refused, exit `1`, naming the link;
- a link AT the path is refused where a directory is wanted, and replaced or
  removed, never followed, where a file or a link is;
- a file is written beside its target and renamed over it, so an existing entry's
  own bytes, its other hard links included, are never touched;
- a missing directory on the way is made only by an operation that is given an
  owner, and is that owner's own, `0700`.
"""

from __future__ import annotations

import functools
import os
import secrets
import shutil
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from guarden import errors, paths, tool

Owner = tuple[int, int]
Skip = Callable[[Path], bool]

MAX_READ = 1024 * 1024

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_ENTRY = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC
_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


class Refused(errors.GuardenError):
    """Something planted in the tree, which root does not act through."""

    def __init__(self, message: str) -> None:
        super().__init__(message, errors.HOST_NOT_AS_ASSUMED)


def _one_line(operation):
    """An `OSError` becomes the one diagnostic line, naming the path asked for."""

    @functools.wraps(operation)
    def wrapped(path: Path, *args, **kwargs):
        try:
            return operation(path, *args, **kwargs)
        except OSError as exc:
            raise errors.GuardenError(
                f"{path} could not be used: {errors.oneline(str(exc.strerror or exc))}",
                errors.HOST_NOT_AS_ASSUMED,
            ) from exc

    return wrapped


# --- the operations -----------------------------------------------------------


@_one_line
def make_directory(path: Path, owner: Owner, mode: int = paths.TREE_MODE) -> None:
    """The directory, made with its missing parents. One already there is left as it is."""
    with _parent(path, owner) as (parent, name):
        os.close(_enter(parent, name, path, owner, mode))


@_one_line
def create_subvolume(path: Path, owner: Owner, mode: int = paths.TREE_MODE) -> None:
    """A btrfs subvolume, or the directory already there, brought to its owner and mode."""
    with _parent(path, owner) as (parent, name):
        if _stat(parent, name) is None:
            tool.run(
                ["btrfs", "subvolume", "create", f"{_held(parent)}/{name}"], pass_fds=(parent,)
            )
        with _closing(_open_directory(parent, name, path)) as directory:
            _give(directory, owner, mode)


@_one_line
def own(path: Path, owner: Owner, mode: int | None = None) -> bool:
    """One directory's owner and mode. Whether anything had to change."""
    with _parent(path) as (parent, name):
        with _closing(_open_directory(parent, name, path)) as directory:
            return _give(directory, owner, mode)


@_one_line
def own_tree(
    path: Path, owner: Owner, mode: int | None = None, skip: Skip | None = None
) -> None:
    """A directory and everything under it, given to one owner; a link itself, never its target.

    `skip` is asked about each entry by its path under `path`. The top is
    given last, so a walk that failed halfway does not look finished.

    A hard link to somebody else's file is somebody else's file. It is given away
    only when every name it has is inside this tree, what `skip` passes over included.
    """
    with _parent(path) as (parent, name):
        top = _open_directory(parent, name, path)
    with _closing(top):
        names: dict[tuple[int, int], int] | None = None
        for entry in _walk(top, path, skip):
            with suppress(FileNotFoundError):
                if stat.S_ISLNK(entry.info.st_mode):
                    _give_link(entry.parent, entry.name, owner)
                    continue
                with _closing(os.open(entry.name, _ENTRY, dir_fd=entry.parent)) as held:
                    info = os.fstat(held)
                    if stat.S_ISLNK(info.st_mode):
                        raise _planted(entry.path)
                    if _shared(info) and info.st_uid != owner[0]:
                        if names is None:
                            names = _names_in(top, path)
                        if names.get((info.st_dev, info.st_ino), 0) < info.st_nlink:
                            raise _foreign(entry.path, info)
                    _give(held, owner, mode)
        _give(top, owner, mode)


@_one_line
def remap_tree(
    path: Path,
    mapper: Callable[[int, int], Owner | None],
    skip: Skip | None = None,
) -> int:
    """Every entry under a directory given the owner `mapper` answers for its own.

    An entry it has no answer for stays as it is, and the number of those is
    returned. Changing an owner clears setuid and setgid, so the mode is set again.
    """
    with _parent(path) as (parent, name):
        top = _open_directory(parent, name, path)
    with _closing(top):
        seen: set[tuple[int, int]] = set()
        unmapped = 0
        for entry in _walk(top, path, skip):
            if _shared(entry.info):
                key = (entry.info.st_dev, entry.info.st_ino)
                if key in seen:
                    continue
                seen.add(key)
            owner = mapper(entry.info.st_uid, entry.info.st_gid)
            if owner is None:
                unmapped += 1
                continue
            if stat.S_ISLNK(entry.info.st_mode):
                _give_link(entry.parent, entry.name, owner)
                continue
            with _closing(os.open(entry.name, _ENTRY, dir_fd=entry.parent)) as held:
                info = os.fstat(held)
                if stat.S_ISLNK(info.st_mode):
                    raise _planted(entry.path)
                if os.geteuid() == 0:
                    os.chown(_held(held), *owner)
                    os.chmod(_held(held), stat.S_IMODE(info.st_mode))
        return unmapped


@_one_line
def write(path: Path, text: str | bytes, mode: int, owner: Owner) -> None:
    """A file with the spec 3.5 protocol, its missing parents made."""
    body = text.encode("utf-8") if isinstance(text, str) else text
    fill(path, lambda stream: stream.write(body), mode, owner)


def fill(path: Path, content: Callable[[BinaryIO], object], mode: int, owner: Owner) -> None:
    """`write` for content too large to hold: `content` puts it into the stream it is given.

    What `content` raises leaves the path as it was.
    """
    _replace(path, owner, mode, content, durable=True)


@_one_line
def link(path: Path, points_at: str, owner: Owner) -> None:
    """A symbolic link, in the place of whatever file or link was there."""
    with _parent(path, owner) as (parent, name):
        temp = _temp_name()
        os.symlink(points_at, temp, dir_fd=parent)
        try:
            _give_link(parent, temp, owner)
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            with suppress(OSError):
                os.unlink(temp, dir_fd=parent)
            raise


@_one_line
def read(path: Path) -> bytes | None:
    """A small regular file's bytes, or `None` when there is no regular file there."""
    with reading(path) as stream:
        body = stream.read(MAX_READ + 1) if stream is not None else None
    if body is not None and len(body) > MAX_READ:
        raise Refused(f"{path} is larger than {MAX_READ} bytes, so root does not read it")
    return body


def document(path: Path) -> bytes | None:
    """The bytes of a manifest or a unit source, or `None` when there is none.

    One in a service's tree or in the staging area is read as everything there is, and
    what is there and is no regular file is refused. One in another source tree or a
    render stage is root's own and is read as the reader's account may.
    """
    if not {paths.SERVICES, paths.STAGING} & {*path.parents}:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
    body = read(path)
    if body is None and path.name in names(path.parent):
        raise Refused(f"{path} is not a regular file, so root does not read it")
    return body


@contextmanager
def reading(path: Path) -> Iterator[BinaryIO | None]:
    """A regular file open for reading, or `None` when there is no regular file there."""
    handle = _hold_file(path)
    if handle is None:
        yield None
        return
    with os.fdopen(handle, "rb") as stream:
        yield stream


@_one_line
def copy(
    source: Path,
    target: Path,
    owner: Owner,
    *,
    skip: Skip | None = None,
    directory_mode: int | None = None,
    from_anywhere: bool = False,
) -> None:
    """A file, a link or a whole tree, given to one owner. A link is carried as a link.

    A directory made here has `directory_mode`, or its source's own mode and time.
    A file keeps its permission bits and its time, and never a set-user-id bit. A
    device, a socket and a fifo are not copied.

    `from_anywhere` is the caller saying that a source in none of guarden's trees is
    one root chose: a module, a template, or the directory an operator named.
    """
    with _parent(source, from_anywhere=from_anywhere) as (parent, name):
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            _copy_entry(_Entry(source, Path(), parent, name, info), target, owner)
            return
        top = _open_directory(parent, name, source)
    with _closing(top):
        made = [(target, info)]
        make_directory(target, owner, _mode_of(info, directory_mode))
        for entry in _walk(top, source, skip):
            place = target / entry.relative
            if stat.S_ISDIR(entry.info.st_mode):
                make_directory(place, owner, _mode_of(entry.info, directory_mode))
                made.append((place, entry.info))
            else:
                _copy_entry(entry, place, owner)
    if directory_mode is None:
        for place, info in reversed(made):
            _give_times(place, info)


@_one_line
def is_directory(path: Path) -> bool:
    """Whether a directory is there. A path that climbs with `..` is in no tree at all."""
    if ".." in path.parts:
        return False
    try:
        with _parent(path) as (parent, name):
            os.close(_open_directory(parent, name, path))
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


@_one_line
def is_regular(path: Path) -> bool:
    """Whether a regular file is there, asked without following anything."""
    if ".." in path.parts:
        return False
    try:
        with _parent(path) as (parent, name):
            info = _stat(parent, name)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return info is not None and stat.S_ISREG(info.st_mode)


@_one_line
def names(path: Path) -> list[str]:
    """A directory's entries, sorted; none when there is no directory there."""
    if not is_directory(path):
        return []
    with _parent(path) as (parent, name):
        with _closing(_open_directory(parent, name, path)) as directory:
            return sorted(os.listdir(directory))


@_one_line
def remove(path: Path) -> bool:
    """An entry and everything under it, gone. Whether there was one. A link goes alone."""
    try:
        with _parent(path) as (parent, name):
            info = _stat(parent, name)
            if info is None:
                return False
            if stat.S_ISDIR(info.st_mode):
                shutil.rmtree(name, dir_fd=parent)
            else:
                os.unlink(name, dir_fd=parent)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


@_one_line
def files(path: Path, skip: Skip | None = None) -> set[Path]:
    """Every file and link under a directory, by its path under it. `skip` is `copy`'s."""
    with _parent(path, from_anywhere=True) as (parent, name):
        top = _open_directory(parent, name, path)
    with _closing(top):
        return {
            entry.relative
            for entry in _walk(top, path, skip)
            if stat.S_ISREG(entry.info.st_mode) or stat.S_ISLNK(entry.info.st_mode)
        }


@_one_line
def remove_file(path: Path, top: Path) -> None:
    """A file or a link, gone, with every directory below `top` that this leaves empty.

    A directory at the path, or a link on the way to it, is the service's own doing:
    the file is no longer there, and nothing is touched.
    """
    with suppress(FileNotFoundError, NotADirectoryError, Refused):
        with _parent(path) as (parent, name):
            info = _stat(parent, name)
            if info is not None:
                if stat.S_ISDIR(info.st_mode):
                    return
                os.unlink(name, dir_fd=parent)
        for above in path.parents[: path.parents.index(top)]:
            with _parent(above) as (parent, name):
                try:
                    os.rmdir(name, dir_fd=parent)
                except OSError:
                    return


@_one_line
def move(source: Path, target: Path) -> bool:
    """A directory renamed to a place whose parent exists. Whether there was one."""
    if not is_directory(source):
        return False
    with _parent(source) as (old, old_name):
        _rename_into(target, old, old_name)
    return True


@contextmanager
def directory(path: Path) -> Iterator[Path]:
    """A path that names this very directory while the block runs, whatever is
    put at `path` meanwhile. It is this process's, and a child's `cwd=`."""
    with _closing(_hold(path)) as handle:
        yield Path(_held(handle))


@contextmanager
def sealed(path: Path) -> Iterator[None]:
    """A directory that stays at its path while the block runs, for a program that
    takes a path and follows links above it.

    Every directory from the service's own down to this one is root's meanwhile, so
    the service passes through them and can rename nothing in them. A run killed
    inside the block leaves them root's, which `left_sealed` finds.
    """
    held: list[tuple[int, os.stat_result]] = []
    try:
        _seal(path, held)
        yield
    except BaseException:
        _unseal(held)
        raise
    failed = _unseal(held)
    if failed is not None:
        raise errors.GuardenError(
            f"{path} could not be given back to its service with every directory above it: "
            f"{errors.oneline(str(failed.strerror or failed))}",
            errors.HOST_NOT_AS_ASSUMED,
        )


@_one_line
def left_sealed(path: Path) -> list[Path]:
    """The directories from the service's own down to this one that are root's."""
    shown, parts = _anchor(path)
    found = []
    for part in parts:
        shown = shown / part
        with _parent(shown) as (parent, name):
            info = _stat(parent, name)
        if info is None or not stat.S_ISDIR(info.st_mode):
            break
        if info.st_uid == 0:
            found.append(shown)
    return found


# --- how a path is reached ----------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    path: Path
    relative: Path
    parent: int
    name: str
    info: os.stat_result


@_one_line
def _hold(path: Path) -> int:
    with _parent(path) as (parent, name):
        return _open_directory(parent, name, path)


@_one_line
def _hold_file(path: Path) -> int | None:
    try:
        with _parent(path) as (parent, name):
            return _open_file(parent, name, path)
    except FileNotFoundError:
        return None


@_one_line
def _seal(path: Path, held: list[tuple[int, os.stat_result]]) -> None:
    shown, parts = _anchor(path)
    with _closing(os.open(shown, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)) as top:
        above = top
        for part in parts:
            shown = shown / part
            above = _open_directory(above, part, shown)
            try:
                info = os.fstat(above)
            except BaseException:
                os.close(above)
                raise
            held.append((above, info))
            mode = info.st_mode & 0o755 | 0o010
            os.fchmod(above, mode)
            if os.geteuid() == 0:
                os.fchown(above, 0, info.st_gid)
                # Until the line above, the service could still set a mode of its own.
                os.fchmod(above, mode)


def _unseal(held: list[tuple[int, os.stat_result]]) -> OSError | None:
    """Every level tried and closed, whichever fails. The first failure."""
    failed = None
    for handle, info in reversed(held):
        with _closing(handle):
            try:
                if os.geteuid() == 0:
                    os.fchown(handle, info.st_uid, info.st_gid)
                os.fchmod(handle, stat.S_IMODE(info.st_mode))
            except OSError as exc:
                failed = failed or exc
    return failed


def _anchor(path: Path, from_anywhere: bool = False) -> tuple[Path, tuple[str, ...]]:
    """The directory only root can change that `path` is reached from, and the rest."""
    if ".." in path.parts:
        raise Refused(f"{path} climbs out of the tree it names, so root does not follow it")
    for root in (
        paths.SERVICES,
        paths.STAGING,
        paths.REMOVED,
        paths.RENDER_SOURCE,
        paths.CLONING,
        paths.ADMIN_UNITS,
    ):
        if root in path.parents:
            return root, path.relative_to(root).parts
    if from_anywhere:
        return path.parent, (path.name,)
    raise Refused(f"{path} is in none of guarden's own trees, so root does not act on it")


@contextmanager
def _parent(
    path: Path, owner: Owner | None = None, *, from_anywhere: bool = False
) -> Iterator[tuple[int, str]]:
    """The held directory `path` is an entry of, and the entry's name."""
    shown, parts = _anchor(path, from_anywhere)
    if owner is not None:
        shown.mkdir(parents=True, exist_ok=True)
    handle = os.open(shown, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            shown = shown / part
            if owner is None:
                below = _open_directory(handle, part, shown)
            else:
                below = _enter(handle, part, shown, owner, paths.TREE_MODE)
            os.close(handle)
            handle = below
        yield handle, parts[-1]
    finally:
        os.close(handle)


def _enter(parent: int, name: str, path: Path, owner: Owner, mode: int) -> int:
    """The directory opened, made first when it is missing."""
    with suppress(FileNotFoundError):
        return _open_directory(parent, name, path)
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        return _open_directory(parent, name, path)
    handle = _open_directory(parent, name, path)
    try:
        _give(handle, owner, mode)
    except BaseException:
        os.close(handle)
        raise
    return handle


def _open_directory(parent: int, name: str, path: Path) -> int:
    try:
        return os.open(name, _DIRECTORY, dir_fd=parent)
    except OSError:
        info = _stat(parent, name)
        if info is not None and stat.S_ISLNK(info.st_mode):
            raise _planted(path) from None
        raise


def _open_file(parent: int, name: str, path: Path) -> int | None:
    """A regular file opened for reading, or `None` for any other kind."""
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISLNK(info.st_mode):
        raise _planted(path)
    if not stat.S_ISREG(info.st_mode):
        return None
    handle = os.open(name, _FILE, dir_fd=parent)
    try:
        info = os.fstat(handle)
        if _shared(info) and _holder(path) not in (None, info.st_uid):
            raise _foreign(path, info)
        if stat.S_ISREG(info.st_mode):
            return handle
    except BaseException:
        os.close(handle)
        raise
    os.close(handle)
    return None


def _walk(top: int, path: Path, skip: Skip | None) -> Iterator[_Entry]:
    """Every entry under a held directory, a directory before what is in it.

    An entry that goes while the walk runs is passed over.
    """
    stack = [(os.dup(top), path, Path(), iter(sorted(os.listdir(top))))]
    try:
        while stack:
            handle, shown, base, remaining = stack[-1]
            name = next(remaining, None)
            if name is None:
                os.close(handle)
                stack.pop()
                continue
            info = _stat(handle, name)
            if info is None:
                continue
            relative = base / name
            is_dir = stat.S_ISDIR(info.st_mode)
            if skip is not None and skip(relative):
                continue
            entry = _Entry(shown / name, relative, handle, name, info)
            yield entry
            if not is_dir:
                continue
            with suppress(FileNotFoundError):
                below = _open_directory(handle, name, shown / name)
                stack.append((below, shown / name, relative, iter(sorted(os.listdir(below)))))
    finally:
        for handle, *_ in stack:
            os.close(handle)


def _copy_entry(entry: _Entry, target: Path, owner: Owner) -> None:
    if stat.S_ISLNK(entry.info.st_mode):
        link(target, os.readlink(entry.name, dir_fd=entry.parent), owner)
        return
    handle = _open_file(entry.parent, entry.name, entry.path)
    if handle is None:
        return
    with os.fdopen(handle, "rb") as source:
        info = os.fstat(handle)
        _replace(
            target,
            owner,
            info.st_mode & 0o777,
            lambda stream: _pour(entry.path, source, stream),
            times=(info.st_atime_ns, info.st_mtime_ns),
        )


def _pour(path: Path, source: BinaryIO, stream: BinaryIO) -> None:
    while block := _read_block(path, source):
        stream.write(block)


@_one_line
def _read_block(path: Path, source: BinaryIO) -> bytes:
    return source.read(1024 * 1024)


@_one_line
def _give_times(path: Path, info: os.stat_result) -> None:
    with _parent(path) as (parent, name):
        with _closing(_open_directory(parent, name, path)) as directory:
            os.utime(directory, ns=(info.st_atime_ns, info.st_mtime_ns))


@_one_line
def _rename_into(path: Path, old: int, old_name: str) -> None:
    with _parent(path) as (parent, name):
        os.rename(old_name, name, src_dir_fd=old, dst_dir_fd=parent)


@_one_line
def _replace(
    path: Path,
    owner: Owner,
    mode: int,
    fill: Callable[[BinaryIO], object],
    *,
    durable: bool = False,
    times: tuple[int, int] | None = None,
) -> None:
    with _parent(path, owner) as (parent, name):
        temp = _temp_name()
        handle = os.open(temp, _NEW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(handle, "wb") as stream:
                fill(stream)
                stream.flush()
                _give(handle, owner, mode)
                if times is not None:
                    os.utime(handle, ns=times)
                if durable:
                    os.fsync(handle)
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            with suppress(OSError):
                os.unlink(temp, dir_fd=parent)
            raise
        if durable:
            os.fsync(parent)


def _give(handle: int, owner: Owner, mode: int | None) -> bool:
    """The held entry's owner and mode. The owner is root's to set, as in `conf.set_owner`."""
    info = os.fstat(handle)
    changed = False
    if os.geteuid() == 0 and (info.st_uid, info.st_gid) != owner:
        os.chown(_held(handle), *owner)
        changed = True
    if mode is not None and stat.S_IMODE(info.st_mode) != mode:
        os.chmod(_held(handle), mode)
        changed = True
    return changed


def _give_link(parent: int, name: str, owner: Owner) -> None:
    if os.geteuid() == 0:
        os.chown(name, *owner, dir_fd=parent, follow_symlinks=False)


def _names_in(top: int, path: Path) -> dict[tuple[int, int], int]:
    """How many names each hard-linked file has under a directory."""
    found: dict[tuple[int, int], int] = {}
    for entry in _walk(top, path, None):
        if _shared(entry.info):
            key = (entry.info.st_dev, entry.info.st_ino)
            found[key] = found.get(key, 0) + 1
    return found


def _holder(path: Path) -> int | None:
    """The uid that holds the service tree `path` is in, or `None` outside one."""
    if paths.SERVICES not in path.parents:
        return None
    return os.stat(paths.SERVICES / path.relative_to(paths.SERVICES).parts[0]).st_uid


def _shared(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink > 1


def _stat(parent: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


@contextmanager
def _closing(handle: int) -> Iterator[int]:
    try:
        yield handle
    finally:
        os.close(handle)


def _held(handle: int) -> str:
    return f"/proc/self/fd/{handle}"


def _temp_name() -> str:
    return f".guarden.{secrets.token_hex(8)}.tmp"


def _mode_of(info: os.stat_result, stated: int | None) -> int:
    return stat.S_IMODE(info.st_mode) & 0o777 if stated is None else stated


def _planted(path: Path) -> Refused:
    return Refused(
        f"{path} is a symbolic link where root acts for a service, so it is refused "
        f"rather than followed; with the service stopped, remove the link, restore what "
        f"it replaced and run the command again"
    )


def _foreign(path: Path, info: os.stat_result) -> Refused:
    return Refused(
        f"{path} is a hard link to a file that uid {info.st_uid} owns and that may have "
        f"names outside the tree, so it is refused; with the service stopped, remove it or "
        f"put a copy in its place and run the command again"
    )
