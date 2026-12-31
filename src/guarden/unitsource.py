"""A quadlet unit file, read the way systemd reads one and no further.

**A unit source is input** (spec 1.2), so everything this parser refuses is exit
`2` and names the file and the line. There is no "best effort" here: a unit
`loom` misreads is a unit that binds something the design says nothing binds.

Three things about the format are load-bearing and are therefore in the parser
rather than in the caller:

- **A section header opens a table and a key belongs to the table above it.** The
  renderer rewrites keys by name, so a key read into the wrong table is a key
  guarden has an opinion about that silently survives.
- **Repeated keys are meaningful.** `AddHost=`, `Volume=`, `PublishPort=` and
  `Secret=` are all repeated, and the opinionated pass removes or replaces
  *every* occurrence, so the values are kept in order rather than collapsed into
  a set or a dict lookup.
- **A line ending in `\\` continues.** podlet emits them, and a joined value read
  as two keys is a unit that systemd would refuse to start.

The parser keeps order everywhere — sections in file order, keys in first-set
order — because the render has to be byte-identical on every run (spec 6.3) and
a set's iteration order is not a thing to hang that on.
"""

from __future__ import annotations

import functools
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

from guarden import errors, servicetree

QUOTABLE = frozenset(
    {
        "Description",
        "Environment",
        "EnvironmentFile",
        "Label",
        "Exec",
        "NotifyAccess",
        "SyslogIdentifier",
    }
)

CONTINUATION = "\\"

_INSTALLABLE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9:_.\\-]*\Z")


def installed(directory: Path, *suffixes: str) -> list[str]:
    """The unit files in a service's directory, by name: the one listing of them.

    The service can put any file there. A name guarden could not have written, one that
    a command would take for an option among them, is no unit of guarden's: it is said
    once, left where it is and passed to nothing.
    """
    found = [name for name in servicetree.names(directory) if name.endswith(suffixes)]
    for name in found:
        if not _INSTALLABLE.match(name):
            _say_skipped(directory, name)
    return [name for name in found if _INSTALLABLE.match(name)]


@functools.cache
def _say_skipped(directory: Path, name: str) -> None:
    sys.stderr.write(errors.warn(
        f"skipping the unit entry {name!r} in {directory}, whose name guarden could not "
        f"have written") + "\n")


def escape_path(value: str) -> str:
    """A path, escaped for a key whose value quadlet C-unescapes.

    **Quadlet reads some keys by C-unescaping their value, and a path that
    holds a backslash is rewritten before anything else sees it.** The keys it
    reads that way are the ones it takes with `LookupAllArgs` —
    `EnvironmentFile=`, `Secret=`, `Mount=`, `Mask=`, `Unmask=`, `Exec=`,
    `PodmanArgs=` and `ReloadCmd=` — and the value guarden writes for an
    instance carries the instance's **escaped ref** — `feature/x` is
    `feature\\x2fx` — so the backslash is in the path by design.

    **`Volume=` is not one of them.** It is read with `LookupAll`, which does
    not unescape, so a volume's path reaches podman with its one backslash
    intact and must not be escaped here — a second escape would point the
    mount at a directory that is not there. The rule is about the KEY, and
    this function is only for the keys that are read the other way.

    **What the chain does, measured on podman 5.7.0 and systemd 259.** The
    file on disk is `<instance home>/feature\\x2fx/guarden.env`, and the
    **directory** in that path holds one literal backslash — that is what
    `systemd_escape` produces for `feature/x`, and the instance's directory is
    named by it (spec 5.2). Two unescapes stand between the unit's value and
    the program:

    - **quadlet** C-unescapes the value of the key it reads that way, and
      writes the result into the generated `ExecStart` **quoted**;
    - **systemd** C-unescapes a *quoted* argument of `ExecStart` when it
      parses it (measured: an unquoted `/tmp/a\\x2fb` reaches the program with
      its backslash intact, and a quoted `"/tmp/a\\x2fb"` reaches it as
      `/tmp/a/b`).

    So the value the unit carries has to survive BOTH, and the backslash it
    carries has to arrive at podman as the ONE the file's name has. A single
    backslash does not: quadlet turns it into `/`, systemd finds nothing left
    to unescape, and podman is handed `.../feature/x/guarden.env` — a path
    that names a **directory** — and refuses the container with
    `parsing file "...": open ...: no such file or directory`, exit 125.

    **A doubled backslash is what survives both.** Quadlet halves it to one,
    systemd halves it to one, and podman is handed the path that IS on disk.
    That is the whole of the rule, and it is why the file is not renamed: the
    escaped ref is a fact about the instance's directory, and the directory is
    not renamed to suit a value the renderer writes.
    """
    return value.replace("\\", "\\\\")


@dataclass
class Unit:
    """One parsed `.container` or `.volume` file."""

    path: Path
    sections: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)

    def keys(self, section: str) -> list[str]:
        table = self.sections.get(section)
        return list(table) if table else []

    def get(self, section: str, key: str) -> list[str]:
        table = self.sections.get(section) or {}
        return list(table.get(key, []))

    def one(self, section: str, key: str) -> str | None:
        """The last value, which is the one systemd would apply last."""
        values = self.get(section, key)
        return values[-1] if values else None

    def put(self, section: str, key: str, values: list[str]) -> None:
        """Set a key to exactly these values, in this order, creating the table."""
        if section not in self.sections:
            self.sections[section] = {}
            self.order.append(section)
        self.sections[section][key] = list(values)

    def overlay(self, other: Unit) -> None:
        """Add another file's lines as systemd adds a drop-in's: after this unit's own,
        where an empty value clears the ones before it and a single-value key takes the last."""
        for section in other.order:
            for key, values in other.sections[section].items():
                kept = [] if "" in values else self.get(section, key)
                self.put(section, key, [*kept, *values])

    def drop(self, section: str, key: str) -> list[str]:
        table = self.sections.get(section) or {}
        return table.pop(key, [])

    def lines(self, section: str) -> list[tuple[str, str]]:
        """The section as `(key, value)` pairs, in the order they are written."""
        table = self.sections.get(section) or {}
        return [(key, value) for key in table for value in table[key]]

    def stem(self) -> str:
        return self.path.name.split(".", 1)[0]


def parse(path: Path) -> Unit:
    """Read one unit file. A unit source is input, so a broken one is exit 2."""
    try:
        body = servicetree.document(path)
    except OSError as exc:
        raise errors.GuardenError(
            f"the unit source {path} could not be read: {exc.strerror}"
        ) from exc
    if body is None:
        raise errors.GuardenError(f"the unit source {path} does not exist")
    return decode(body, path)


def decode(body: bytes, path: Path) -> Unit:
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise errors.GuardenError(f"the unit source {path} could not be read: {exc}") from exc
    return loads(text, path)


def loads(text: str, path: Path) -> Unit:
    unit = Unit(path=path)
    table: str | None = None
    for number, line in _logical(text):
        stripped = line.strip()
        if not stripped or stripped[0] in "#;":
            continue
        if stripped.startswith("["):
            if not stripped.endswith("]") or len(stripped) < 3:
                raise _bad(path, number, stripped, "a section header is `[Name]`")
            table = stripped[1:-1]
            if table not in unit.sections:
                unit.sections[table] = {}
                unit.order.append(table)
            continue
        if table is None:
            raise _bad(path, number, stripped, "it is a key before any section header")
        key_raw, separator, value_raw = line.partition("=")
        if not separator or not key_raw.strip(" \t"):
            raise _bad(path, number, stripped, "it is neither a section header nor `Key=value`")
        key = key_raw.strip(" \t")
        if _has_control(key_raw.strip(" \t")):
            raise _bad(
                path,
                number,
                stripped,
                f"the key {key!r} carries a control character, and a unit "
                "value is one whitespace-separated line at most",
            )
        if _has_control(value_raw.strip(" \t")):
            raise _bad(
                path,
                number,
                stripped,
                f"the value of {key}= carries a control character, and a unit "
                "value is one whitespace-separated line at most",
            )
        unit.sections[table].setdefault(key, []).append(value_raw.strip(" \t"))
    return unit


def _has_control(value: str) -> bool:
    return any(
        ord(char) < 32 or 127 <= ord(char) <= 159 or ord(char) in (8232, 8233) for char in value)


def _bad(path: Path, number: int, line: str, why: str) -> errors.GuardenError:
    return errors.GuardenError(f"{path}:{number}: {why}: {line!r}")


def _logical(text: str) -> list[tuple[int, str]]:
    """Lines with the continuations joined, and the line each one started on.

    Split on `\\n` only: `str.splitlines` also breaks on `\\v`, `\\f`, the
    file separators, NEL, LS/PS and a lone `\\r`, which would hide those
    characters from the control check in `loads` by turning each into a
    line boundary. One trailing `\\r` per line is the CRLF half accepted
    here; every other such character stays in the line for the check.
    """
    out: list[tuple[int, str]] = []
    pending: list[str] = []
    start = 0
    for number, raw in enumerate(text.split("\n"), 1):
        line = raw[:-1] if raw.endswith("\r") else raw
        if pending:
            line = line.lstrip(" \t")
        trimmed = line.rstrip(" \t")
        if trimmed.endswith(CONTINUATION):
            pending.append(trimmed[:-1].rstrip(" \t") + " ")
            start = number
            continue
        out.append((start or number, "".join([*pending, line])))
        pending = []
    if pending:
        out.append((start, "".join(pending)))
    return out


def format_line(key: str, value: str, path: Path) -> str:
    """One unit line, quoted only where systemd accepts a quoted value.

    A value with a space in a key that cannot be quoted is refused rather than
    written, because the alternative is a unit file that means one thing and
    parses as another.

    **`Exec=` is never quoted.** It is in `QUOTABLE` because systemd *accepts* a
    quoted `Exec=`, not because quoting means the same thing there -- and for
    `Exec=` it does not. Quadlet splits an unquoted `Exec=` value on whitespace,
    so

        Exec=--a=1 --b=2

    becomes two arguments, while

        Exec="--a=1 --b=2"

    becomes ONE argument holding both, which the process receives as a single
    unrecognised flag and discards with everything after it. Measured by running
    the quadlet generator by hand: the quoted form emits
    `"--a=1\\x20--b=2"` as a single token, and the unquoted form emits two.

    **A quoted value is delivered as ONE argument, and that is the syntax working
    as written.** `Exec="--flag=a b"` really does pass one argument holding a
    space, so this is not a parse error -- it is refused because `Exec=` is a
    command line and the author who writes

        Exec="--a=1 --b=2"

    has almost always written several flags and will get one argument, which the
    process receives as a single unrecognised flag and discards -- **silently**,
    which is how this repository lost a whole entrypoint set to it. The form is
    refused rather than guessed at, and the message names the spelling for each
    intent: several arguments are written unquoted and space-separated, and one
    argument holding a space is written by quoting *that argument*
    (`Exec=--flag="a b"`), which this leaves alone.
    """
    if _has_control(value):
        raise errors.GuardenError(
            f"{path}: the value of {key}= carries a control character, and a unit "
            f"value is one whitespace-separated line at most: {value!r}"
        )
    if value.endswith("\\"):
        raise errors.GuardenError(
            f"{path}: the value of {key}= ends in a backslash, and a unit line "
            f"ending in one continues onto the next: {value!r}"
        )
    if " " in value and key not in QUOTABLE:
        raise errors.GuardenError(
            f"{path}: the value of {key}= has a space in it and {key} does not take a "
            f"quoted value: {value!r}"
        )
    if key in ("Exec", "Environment"):
        try:
            arguments = shlex.split(value)
        except ValueError as exc:
            raise errors.GuardenError(
                f"{path}: the value of {key}= cannot be read as arguments: {exc}"
            ) from None
        if len(arguments) == 1 and " " in arguments[0] and value.strip()[:1] in ('"', "'"):
            raise errors.GuardenError(
                f"{path}: {key}= is one quoted argument holding {arguments[0].count(' ') + 1} "
                f"words, and quadlet passes a quoted value through as a SINGLE argv token: "
                f"the process would receive one flag it does not recognise and discard it. "
                f"Write the arguments unquoted and space-separated."
            )
        return f"{key}={value}"
    if key in QUOTABLE and (" " in value or '"' in value):
        if key == "Label" and ('"' in value or "'" in value):
            return f"{key}={value}"
        return f'{key}="{value}"'
    return f"{key}={value}"
