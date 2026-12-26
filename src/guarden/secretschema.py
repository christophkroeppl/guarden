"""`.guarden/.env.schema`: the shape of a service's credentials, read as text.

**The renderer reads annotations and never a value** (spec 6.3, 4). The schema is
a varlock schema, guarden does not run varlock and does not depend on it, and
the annotations are read as text: a document written by a stranger is read, not
executed, and a dependency would be a dependency `soil` has to install.

The four annotations that carry meaning, and what each one does here:

| annotation | effect |
|---|---|
| `@required` | the key is required, and a gated track refuses to start without it |
| `@sensitive` | the value is a credential: never printed with it, never rendered |
| `@type` | informational, except `@type env` |
| `@example` | the example the gate rejects while it is still present |

**`@type env` is how a key says its application needs a variable.** It is the one
place the renderer emits `Secret=<KEY>,type=env` instead of `type=mount`, and it
is read off the key's own annotation because the schema is the only document
either side of this that a project controls. Every other key is presented as a
file — podman's `type=mount`, the default and the safe one: a secret presented at
`/run/secrets/<KEY>` is readable only by the container, and one presented as a
variable is in its environment.

**The defaults fail closed, and getting them wrong fails in the harmless
direction** (spec 4). varlock's `@defaultSensitive` is true unless the file says
otherwise, and `@defaultRequired` is true unless the file says otherwise, so
guarden treats **every** key as a credential and **every** key as required
without reading a decorator. A key guarden believes is optional is not required,
which is the direction that fails a gate rather than opens one; a key guarden
believes is a credential when it is not is stored encrypted and presented as a
file, which is harmless. `@defaultRequired=infer` is the third spelling: a key
declared with a value is required, a key declared without one is not.

**A file is read in one of two forms, chosen once.** All of the above is the
comment dialect: a file whose keys are comments themselves. A file with a `KEY=`
line is a native varlock schema and `nativeschema` reads it; only there is
`@import` known. An imported file is reached from the source tree by its names
alone, no link followed, so the staged copy and the home give the same answer.
"""

from __future__ import annotations

import errno
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from guarden import errors, nativeschema, paths

COMMENT = re.compile(r"^\s*(?://|#)\s?(?P<body>.*)$")
ANNOTATION = re.compile(r"^@(?P<name>[A-Za-z][A-Za-z0-9]*)(?:[ \t]*=[ \t]*|[ \t]+)?(?P<value>.*)$")
NATIVE_KEY = re.compile(r"^[ \t]*(?:export [ \t]*)?[A-Za-z_][A-Za-z0-9_.-]*[ \t]*=", re.MULTILINE)
NATIVE_IMPORT = re.compile(r"^#[ \t]*@(?:[^\n]*[ \t]@)?import\(", re.MULTILINE)
COMMENT_BLOCK = re.compile(r"(?:^[ \t]*(?:#|//)[^\n]*(?:\n|\Z))+", re.MULTILINE)
DECLARATION = re.compile(r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)(=(?P<value>.*))?$")

TYPE_MOUNT = "mount"
TYPE_ENV = "env"

MAX_IMPORT_DEPTH = 8
MAX_IMPORT_FILES = 64
MAX_BYTES = 256 * 1024  # of one schema, everything it imports included


@dataclass(frozen=True)
class Key:
    name: str
    required: bool
    sensitive: bool
    injection: str = TYPE_MOUNT
    example: str | None = None

    @property
    def wanted(self) -> bool:
        """Whether a credential *request* is emitted for this key.

        A `@required` key and a `@sensitive` key both want one, and the renderer
        emits the request and never a value — it has none to emit.
        """
        return self.required or self.sensitive


@dataclass
class Schema:
    path: Path
    keys: tuple[Key, ...] = ()

    def requests(self) -> list[Key]:
        """The keys to ask podman for, in declaration order."""
        return [key for key in self.keys if key.wanted]


def read(path: Path, root: Path | None = None) -> Schema:
    """Read one schema. A file that is not there is not an error — no schema
    means no declared shape, and a project that ships no credentials declares
    none."""
    keys, _ = _read(path, root)
    return Schema(path=path, keys=keys)


def sources(path: Path, root: Path | None = None) -> dict[Path, str]:
    """The text of `path` and of every file it imports, as it was read and accepted.

    For a caller that copies the source: a second read could find another file.
    """
    return _read(path, root)[1]


def loads(text: str, path: Path, root: Path | None = None) -> Schema:
    place = Path(os.path.abspath(path))
    keys, _ = _load(text, place, _Imports(_tree(place, root)))
    return Schema(path=path, keys=keys)


def _read(path: Path, root: Path | None) -> tuple[tuple[Key, ...], dict[Path, str]]:
    place = Path(os.path.abspath(path))
    tree = _tree(place, root)
    text = _text(place, tree)
    if text is None:
        return (), {}
    keys, texts = _load(text, place, _Imports(tree))
    if not keys and text.strip():
        nativeschema.warn(f"the schema {path} declares no keys")
    return keys, texts


def _load(text: str, place: Path, imports: _Imports) -> tuple[tuple[Key, ...], dict[Path, str]]:
    imports.texts[place] = text
    if not _is_native(text, place):
        return tuple(_comment_keys(text, place)), imports.texts
    keys = []
    for name, said in imports.follow(text, place, (place,)).items():
        key = nativeschema.settle(said)
        injection = TYPE_ENV if key.injected_as_variable else TYPE_MOUNT
        keys.append(Key(name, key.required, key.sensitive, injection, key.example))
    return tuple(keys), imports.texts


def _is_native(text: str, path: Path) -> bool:
    lines = text.removeprefix("\ufeff").replace("\r", "\n")
    if NATIVE_KEY.search(lines):
        return True
    if not NATIVE_IMPORT.search(lines):
        return False
    if _comment_keys(text, path):
        raise errors.GuardenError(
            f"{path}: @import is read only in a schema that declares its keys as KEY= lines"
        )
    return True


def _warn_of_comment_keys(text: str, place: Path, declared: dict[str, object]) -> None:
    """Keys of the comment dialect, which one `KEY=` line turns into plain comments."""
    lost = [
        raw["name"]
        for block in COMMENT_BLOCK.finditer(text)
        for raw, *_ in _commented(block[0])
        if raw["name"] not in declared and any(raw[name] for name in raw.keys() - {"name", "value"})
    ]
    if lost:
        nativeschema.warn(
            f"{place}: the file has KEY= lines, so a key declared in a comment is not read: "
            f"{', '.join(dict.fromkeys(lost))}"
        )


# --- imports ------------------------------------------------------------------


@dataclass
class _Imports:
    """One schema's imports, confined to the source tree it sits in."""

    tree: Path
    texts: dict[Path, str] = field(default_factory=dict)
    count: int = 0
    size: int = 0

    def follow(
        self, text: str, place: Path, trail: tuple[Path, ...]
    ) -> dict[str, list[nativeschema.Declaration]]:
        """What every file says about each key, the nearest file last."""
        self.size += len(text)
        if self.size > MAX_BYTES:
            raise _unreadable(trail[0], f"larger than {MAX_BYTES} bytes with its imports")
        own, imports = nativeschema.declarations(text, place)
        _warn_of_comment_keys(text, place, own)
        said: dict[str, list[nativeschema.Declaration]] = {}
        for wanted in imports:
            where = f"{place}:{wanted.number}: @import"
            target = self._target(wanted.target, place, where)
            if target in trail:
                raise errors.GuardenError(f"{where} is a cycle back to {target}")
            self.count += 1
            if len(trail) > MAX_IMPORT_DEPTH or self.count > MAX_IMPORT_FILES:
                raise errors.GuardenError(f"{where} chain is too deep or too wide")
            body = self.texts.get(target)
            if body is None:
                body = _text(target, self.tree)
            if body is None:
                raise errors.GuardenError(f"{where} names {target}, which does not exist")
            if not _is_native(body, target) and _comment_keys(body, target):
                raise errors.GuardenError(
                    f"{where} names {target}, whose keys are comments and not KEY= lines"
                )
            self.texts[target] = body
            inner = self.follow(body, target, (*trail, target))
            picked = inner.keys() if wanted.pick is None else set(wanted.pick)
            for name in picked - inner.keys():
                raise errors.GuardenError(f"{where} picks {name}, which is not declared there")
            for name, declarations in inner.items():
                if name in picked:
                    said.setdefault(name, []).extend(declarations)
        for name, declaration in own.items():
            said.setdefault(name, []).append(declaration)
        return said

    def _target(self, raw: str, place: Path, where: str) -> Path:
        if raw.startswith(("/", "~", "\\")) or re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", raw):
            raise errors.GuardenError(f"{where} takes a path relative to the file it is in")
        if not raw.isprintable():
            raise errors.GuardenError(f"{where} names a path with a control character")
        if raw.endswith("/"):
            raise errors.GuardenError(f"{where} names a directory; name the file")
        return Path(os.path.normpath(place.parent / raw))


def _text(place: Path, tree: Path) -> str | None:
    """A file of the tree, or `None` when there is none: the one way a schema is reached."""
    if tree not in place.parents:
        raise errors.GuardenError(f"the schema {place} is outside the source tree {tree}")
    try:
        handle = _open(place, tree)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _unreadable(place, exc.strerror) from exc
    try:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise _unreadable(place, "not a regular file")
        with open(handle, "rb", closefd=False) as stream:
            body = stream.read(MAX_BYTES + 1)
    finally:
        os.close(handle)
    if len(body) > MAX_BYTES:
        raise _unreadable(place, f"larger than {MAX_BYTES} bytes")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _unreadable(place, "not UTF-8 text") from exc


def _open(place: Path, tree: Path) -> int:
    """Each level opened under the one held, so no name is looked up twice.

    It starts where only root can change the names: a service may replace its own
    `home`, so for its files that is the directory all services are in.
    """
    step = next((base for base in (paths.SERVICES, paths.STAGING) if base in place.parents), tree)
    held = os.open(step, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    for name in place.relative_to(step).parts:
        step /= name
        flags = os.O_RDONLY | os.O_NONBLOCK if step == place else os.O_PATH | os.O_DIRECTORY
        try:
            below = os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=held)
        except OSError as exc:
            if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                raise
            raise errors.GuardenError(
                f"the schema {place} is reached through {step}, which is a link or no directory"
            ) from exc
        finally:
            os.close(held)
        held = below
    return held


def _unreadable(place: Path, why: str | None) -> errors.GuardenError:
    return errors.GuardenError(f"the secret schema {place} could not be read: {why}")


def _tree(place: Path, root: Path | None) -> Path:
    """The source tree a schema sits in: the caller's, or the one its place names."""
    if root is not None:
        return Path(os.path.abspath(root))
    for base in (paths.SERVICES, paths.STAGING, paths.LIB / "render-source", paths.MODULES):
        if base in place.parents:
            names = place.relative_to(base).parts
            if len(names) > 2 and (base != paths.SERVICES or names[1] == "home"):
                return base.joinpath(*names[:2])
    return place.parent.parent if place.parent.name == ".guarden" else place.parent


# --- the comment dialect ------------------------------------------------------


def _comment_keys(text: str, path: Path) -> list[Key]:
    return [_key(*said, path, number) for *said, number in _commented(text)]


def _commented(text: str) -> Iterator[tuple[dict[str, str], str | None, str | None, int]]:
    """Each key's annotations, the file's defaults as they stand there, and the line."""
    default_sensitive: str | None = None
    default_required: str | None = None
    current: dict[str, str] | None = None
    number = 0

    for number, raw in enumerate(text.splitlines(), 1):
        comment = COMMENT.match(raw)
        if not comment:
            continue
        body = comment.group("body").strip()
        if not body:
            continue
        annotation = ANNOTATION.match(body)
        if annotation:
            name = annotation.group("name")
            value = annotation.group("value").strip()
            if name == "defaultSensitive":
                default_sensitive = value
            elif name == "defaultRequired":
                default_required = value
            elif current is not None:
                current[name] = value or "true"
            continue
        declaration = DECLARATION.match(body)
        if not declaration:
            continue
        if current is not None:
            yield current, default_sensitive, default_required, number
        current = {
            "name": declaration.group("name"),
            "value": (declaration.group("value") or "").strip(),
            "required": "",
            "sensitive": "",
            "type": "",
            "example": "",
        }
    if current is not None:
        yield current, default_sensitive, default_required, number


def _key(
    raw: dict[str, str],
    default_sensitive: str | None,
    default_required: str | None,
    path: Path,
    number: int,
) -> Key:
    sensitive = default_sensitive
    if raw["sensitive"] != "":
        sensitive = raw["sensitive"]
    is_sensitive = True if sensitive is None else _boolean(sensitive, path, number)

    if raw["required"] != "":
        required = _boolean(raw["required"], path, number)
    elif default_required == "infer":
        required = bool(raw["value"])
    elif default_required is not None:
        required = _boolean(default_required, path, number)
    else:
        required = True

    injection = TYPE_ENV if raw["type"].lower() == TYPE_ENV else TYPE_MOUNT
    return Key(
        name=raw["name"],
        required=required,
        sensitive=is_sensitive,
        injection=injection,
        example=raw["example"] or None,
    )


def _boolean(value: str, path: Path, number: int) -> bool:
    if value == "":
        return True
    lowered = value.lower()
    if lowered in ("true", "yes"):
        return True
    if lowered in ("false", "no"):
        return False
    raise errors.GuardenError(
        f"{path}:{number}: the annotation is {value!r}, which is neither true nor false"
    )
