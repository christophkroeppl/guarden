"""Guarden's own state files: read TOML, write it with the spec 3.5 protocol.

Two formats, one audience each (spec 3): YAML for anything a human writes inside
a repository, TOML for anything guarden owns. Nothing on the host's critical
path depends on a parser, so the read side is the standard library's `tomllib`
and the write side is the small emitter below rather than a dependency.

The write protocol is not optional and has no exceptions: take `flock`, write a
temporary file **in the same directory** as the target, `fsync`, `rename` over
it, release. A reader takes no lock, because a reader that renamed never
existed sees the old file or the new one and never a partial one.

The lock order is part of the contract (spec 3.5), and it is enforced here
rather than documented and hoped for: taking a lock that sorts before one
already held is the deadlock, and an `AssertionError` naming both is a far
cheaper report than two hung mutators.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import threading
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from guarden import errors, paths
from guarden.hosttool import LOCK_GROUP, MODE_DIR_LOCKS

LOCK_ORDER = (
    "modules",
    "projects",
    "render-*",
    "deploy-*",
    "record-*",
    "overrides",
    "registry",
    "preview-cap",
    "queue",
    "firewall",
    "ssh",
    "snapshots",
    "swap-fstab",
    "creds",
    "hosts",
)


class _Held(threading.local):
    """The locks this thread holds: another thread waits for them on the flock."""

    def __init__(self) -> None:
        self.keys: list[tuple[int, str]] = []


_held = _Held()


def _rank(name: str) -> int:
    if name in LOCK_ORDER:
        return LOCK_ORDER.index(name)
    if name.startswith("render-"):
        return LOCK_ORDER.index("render-*")
    for family in ("deploy-", "record-"):
        if name.startswith(family):
            return LOCK_ORDER.index(f"{family}*")
    raise KeyError(f"unknown lock name: {name}")


@contextmanager
def lock(*names: str) -> Iterator[None]:
    """Take the named locks, left to right, and check the order as they are taken.

    Two locks of one family, the records of two services, are taken in the order of
    their names, so two verbs that name the same two services cannot each hold one.
    """
    keys = [(_rank(name), name) for name in names]
    if keys != sorted(set(keys)):
        raise AssertionError(f"locks taken out of order: {list(names)}")
    if _held.keys and keys and _held.keys[-1] >= keys[0]:
        raise AssertionError(f"lock {names[0]!r} taken while {_held.keys[-1][1]!r} is held")
    paths.LOCKS.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(paths.LOCKS, MODE_DIR_LOCKS)
    except OSError:
        pass
    try:
        shutil.chown(paths.LOCKS, group=LOCK_GROUP)
    except (OSError, LookupError):
        pass
    _held.keys.extend(keys)
    handles = []
    try:
        for name in names:
            handle = open(paths.lock_path(name), "a")  # noqa: SIM115 - closed below
            try:
                os.chmod(paths.lock_path(name), 0o664)
            except OSError:
                pass
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            handles.append(handle)
        yield
    finally:
        for handle in handles:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
        for _ in names:
            _held.keys.pop()


def read_toml(path: Path) -> dict[str, Any]:
    """Read a file guarden owns. A file that will not parse is the host, so `1`.

    **Only `FileNotFoundError` is an empty document.** A `PermissionError` is a
    failure and must not be, because the failure it hides is a specific one: a
    `0640 root:root` file that a program running as `guarden` cannot read would
    otherwise read as an absent file, and the program would resolve with no
    overrides at all — a pin silently doing nothing, on a host where the one
    thing the file exists for is to be in effect.
    """
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError as exc:
        raise errors.GuardenError(
            f"{path} could not be read: {errors.oneline(str(exc))}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise errors.GuardenError(
            f"{path} is not valid TOML: {exc}", errors.HOST_NOT_AS_ASSUMED
        ) from exc
    except OSError as exc:
        raise errors.GuardenError(
            f"{path} could not be read: {exc.strerror}", errors.HOST_NOT_AS_ASSUMED
        ) from exc


def set_owner(path, owner: tuple[int, int], follow: bool = True) -> None:
    """Give a file to the user and group that own it.

    Skipped when the process is not root. chown to another user is exactly the
    privilege the mutator has on a real host and exactly what an unprivileged
    fast harness does not, so the harness proves the **mode** and the golden VM
    proves the **owner**. Skipping it only when the euid is not 0 means a root
    run cannot quietly lose a `chown` that should have worked.

    `follow=False` owns the link itself rather than what it points at, which is
    the only answer for a link whose target is not in the tree at all.
    """
    if os.geteuid() != 0:
        return
    os.chown(path, owner[0], owner[1], follow_symlinks=follow)


def write_file(path: Path, text: str, mode: int, owner: tuple[int, int] | None = None) -> None:
    """Write `path` with the spec 3.5 protocol: temp in the same directory, fsync, rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(handle, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        os.unlink(temp)
        raise
    if owner is not None:
        set_owner(temp, owner)
    os.chmod(temp, mode)
    os.replace(temp, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def write_toml(path: Path, document: Mapping[str, Any], mode: int = 0o640, owner=None) -> None:
    write_file(path, toml_dumps(document), mode, owner)


_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def toml_key(name: str) -> str:
    """A TOML key, quoted when it is not a bare key. A service's instance key is
    `feature\\x2dx`, so quoting here is the difference between a key and a syntax error."""
    if _BARE_KEY.fullmatch(name):
        return name
    return toml_string(name)


def toml_string(value: str) -> str:
    """A TOML basic string. JSON's escapes are a subset of TOML's, and writing them
    rather than escaping by hand is the difference between correct and nearly correct."""
    return json.dumps(value, ensure_ascii=False)


def toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return toml_string(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, Mapping):
        inner = ", ".join(f"{toml_key(k)} = {toml_value(v)}" for k, v in value.items())
        return "{ " + inner + " }" if inner else "{}"
    if isinstance(value, Sequence):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    raise TypeError(f"no TOML representation for {type(value).__name__}")


def toml_dumps(document: Mapping[str, Any]) -> str:
    lines: list[str] = []
    _emit_table(document, [], lines)
    return "".join(f"{line}\n" for line in lines)


def _is_table(value: Any) -> bool:
    return isinstance(value, Mapping)


def _emit_table(table: Mapping[str, Any], prefix: list[str], lines: list[str]) -> None:
    for key, value in table.items():
        if value is None or _is_table(value):
            continue
        lines.append(f"{toml_key(key)} = {toml_value(value)}")
    for key, value in table.items():
        if not _is_table(value):
            continue
        path = [*prefix, key]
        has_scalars = any(not _is_table(item) and item is not None for item in value.values())
        if not value or has_scalars:
            if lines and lines[-1] != "":
                lines.append("")
            lines.append("[" + ".".join(toml_key(part) for part in path) + "]")
        _emit_table(value, path, lines)
