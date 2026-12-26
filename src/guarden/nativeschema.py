"""A native varlock `.env.schema`, read as text and never executed.

`_Reader` is varlock's published grammar (@env-spec) and nothing else. The
functions above it say what a decorator means to guarden. Two rules hold for
both: what cannot be placed with certainty is exit 2, naming file and line and
never the text itself, and what only varlock could evaluate counts as required
and sensitive.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NoReturn, TypeVar

from guarden import errors

ENV_TYPE = "env"
DEFAULTS = ("defaultSensitive", "defaultRequired")
FILE_DECORATORS = {*DEFAULTS, "import", "disable", "setValuesBulk"}
WEAK = {"optional": "required", "public": "sensitive"}
KEY_DECORATORS = {*WEAK, *WEAK.values()}
SPELLINGS = {name.lower(): name for name in FILE_DECORATORS | KEY_DECORATORS}
# A plugin's type may be sensitive by itself, so a type not listed here is.
TYPES = {
    "string", "number", "boolean", "url", "domain", "enum", "email", "port", "ip", "semver",
    "isoDate", "timeZone", "uuid", "md5", "simpleObject", "duration", "array", "record",
}  # fmt: skip
PLAIN = ("text", "quoted")
KEY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
MAX_NESTING = 20

_T = TypeVar("_T")
_warned: set[str] = set()


def warn(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        sys.stderr.write(errors.warn(message) + "\n")


@dataclass(frozen=True)
class Value:
    """`kind` is `text`, `quoted`, or the bracket that opens a call, list or object."""

    kind: str
    text: str
    items: tuple[tuple[str | None, Value], ...] = ()


@dataclass(frozen=True)
class Decorator:
    name: str
    value: Value | None
    number: int
    tail: str = ""  # loose words between it and the next decorator
    stray: bool = False  # loose words anywhere in its comment


@dataclass(frozen=True)
class Import:
    target: str
    pick: tuple[str, ...] | None
    number: int


@dataclass(frozen=True)
class Declaration:
    """What one file says about one key. `None` is silence, which another file may fill."""

    required: bool | None = None
    sensitive: bool | None = None
    default_required: bool | None = None
    default_sensitive: bool | None = None
    secret_type: bool | None = None
    injected_as_variable: bool | None = None
    example: str | None = None


# --- what the decorators mean -------------------------------------------------


def declarations(text: str, path: Path) -> tuple[dict[str, Declaration], list[Import]]:
    """The keys one file declares, and the files it imports."""
    reader = _Reader(text, path)
    reader.read()
    header: dict[str, Decorator] = {}
    imports = []
    for decorator in reader.header:
        if decorator.name == "import":
            imports.append(_import(decorator, path))
        elif decorator.name == "disable" and _switch(decorator, path):
            _refuse(path, decorator.number, "@disable is not supported")
        elif decorator.name == "setValuesBulk" and _creates_keys(decorator):
            _refuse(path, decorator.number, "@setValuesBulk with createMissing is not supported")
        elif decorator.name in DEFAULTS:
            if decorator.name in header:
                _refuse(path, decorator.number, f"@{decorator.name} is given twice")
            header[decorator.name] = decorator
    infer, required = _default_required(header.get("defaultRequired"), path)
    sensitive = _default(header.get("defaultSensitive"), path)
    keys = {}
    for name, (value, decorators) in reader.keys.items():
        has_value = value not in (None, Value("text", "undefined"), Value("quoted", ""))
        keys[name] = replace(
            _declaration(name, decorators, path),
            default_required=has_value if infer else required,
            default_sensitive=sensitive,
        )
    return keys, imports


def settle(said: list[Declaration]) -> Declaration:
    """One key from every file that declares it, the importing file last.

    varlock's order: a decorator on the key wins over any file's default, and
    among equals the importing file wins over the imported one.
    """

    def first(answers: Iterable[_T | None]) -> _T | None:
        return next((answer for answer in answers if answer is not None), None)

    nearest = said[::-1]
    required = first(one.required for one in nearest)
    if required is None:
        required = first(one.default_required for one in nearest)
    sensitive = first(one.sensitive for one in nearest)
    if sensitive is None:
        sensitive = first(one.secret_type for one in nearest)
    if sensitive is None:
        sensitive = first(one.default_sensitive for one in nearest)
    return Declaration(
        required=required is not False,
        sensitive=sensitive is not False,
        injected_as_variable=bool(first(one.injected_as_variable for one in nearest)),
        example=first(one.example for one in nearest),
    )


def _declaration(name: str, decorators: list[Decorator], path: Path) -> Declaration:
    given = {decorator.name: decorator for decorator in decorators}
    kind = given.get("type")
    as_variable = secret_type = None
    if kind is not None:
        # `@type env` is guarden's own; varlock knows no type without a `=`.
        as_variable = (kind.value.text if kind.value else kind.tail.strip()) == ENV_TYPE
        known = as_variable or (kind.value is not None and kind.value.text in TYPES)
        secret_type = None if known else True
    return Declaration(
        required=_decided(name, decorators, "required", "optional", path),
        sensitive=_decided(name, decorators, "sensitive", "public", path),
        secret_type=secret_type,
        injected_as_variable=as_variable,
        example=_example(given.get("example")),
    )


def _example(decorator: Decorator | None) -> str | None:
    """Unquoted words are kept, although varlock drops them: the gate compares them all."""
    if decorator is None or decorator.value is None:
        return None
    more = decorator.tail if decorator.value.kind == "text" else ""
    return decorator.value.text + more or None


def _creates_keys(decorator: Decorator) -> bool:
    items = decorator.value.items if decorator.value else ()
    return any(name == "createMissing" and one != Value("text", "false") for name, one in items)


def _decided(
    name: str, decorators: list[Decorator], strong: str, weak: str, path: Path
) -> bool | None:
    said = {
        _switch(decorator, path)
        if decorator.name == strong
        else not _switch(decorator, path)
        for decorator in decorators
        if decorator.name in (strong, weak)
    }
    if len(said) == 2:
        warn(f"{path}: {name} is both {strong} and {weak}; treating it as {strong}")
    return True in said if said else None


def _switch(decorator: Decorator, path: Path) -> bool:
    """A decorator's boolean. Only an exact one may ask less of the operator."""
    value = decorator.value
    strict = decorator.name not in WEAK
    if value is None or value == Value("text", "true"):
        answer = True
    elif value == Value("text", "false"):
        answer = False
    elif value.kind == "(":
        meant = str(strict).lower()
        warn(f"{path}:{decorator.number}: @{decorator.name} is computed; treating it as {meant}")
        return strict
    elif value.kind in "[{" or value == Value("text", "undefined"):
        return strict
    else:
        _refuse(path, decorator.number, f"@{decorator.name} is neither true nor false")
    if answer is not strict:
        _exact(decorator, path)
    return answer


def _exact(decorator: Decorator, path: Path) -> None:
    if decorator.stray:
        _refuse(
            path, decorator.number,
            f"@{decorator.name} shares its line with other text; put a `#` before a comment",
        )


def _default(decorator: Decorator | None, path: Path) -> bool | None:
    return None if decorator is None else _switch(decorator, path)


def _default_required(decorator: Decorator | None, path: Path) -> tuple[bool, bool | None]:
    if decorator is not None and decorator.value == Value("text", "infer"):
        _exact(decorator, path)
        return True, None
    return False, _default(decorator, path)


def _import(decorator: Decorator, path: Path) -> Import:
    call = decorator.value
    items = call.items if call is not None and call.kind == "(" and not call.text else ()
    if not items or items[0][0] is not None or items[0][1].kind not in PLAIN:
        _refuse(path, decorator.number, "@import takes a path: @import(./file)")
    pick = None
    for option, value in items[1:]:
        if option != "pick" or pick is not None or value.kind != "[":
            _refuse(path, decorator.number, "@import takes one option, pick=[KEY, ...]")
        entries = [one for _, one in value.items]
        pick = tuple(one.text for one in entries)
        plain = all(one.kind in PLAIN and KEY_NAME.fullmatch(one.text) for one in entries)
        if not pick or not plain:
            _refuse(path, decorator.number, "@import pick takes key names, no patterns or tags")
    return Import(items[0][1].text, pick, decorator.number)


def _refuse(path: Path, number: int, message: str) -> NoReturn:
    raise errors.GuardenError(f"{path}:{number}: {message}")


# --- the grammar ---------------------------------------------------------------


def _quoted(quote: str, inside: str) -> re.Pattern[str]:
    # Possessive: the grammar never gives a `\"` back to close the string with.
    return re.compile(rf"{quote}(?:\\{quote}|(?!{quote}){inside})*+{quote}")


SPACES = re.compile(r"[ \t]*")
REST = re.compile(r"[^\n]*")
END = re.compile(r"[ \t]*(?:\n|\Z)")
DIVIDER = re.compile(r"#[ \t]*[-=*#]{3}[^\n]*(?:\n|\Z)")
KEY = re.compile(r"[ \t]*(?:export [ \t]*)?([A-Za-z_][A-Za-z0-9_.-]*)[ \t]*=[ \t]*")
DECORATOR = re.compile(r"@([A-Za-z][A-Za-z0-9_]*)(?=[ \t\n=(#]|\Z)")
WORD = re.compile(r"[^ \t@#\n][^ \t@\n]*")
CALL = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?=\()")
COMMA = re.compile(",")
CLOSING = {"(": ")", "[": "]", "{": "}"}
# What names an entry, and an unquoted entry, inside each kind of bracket.
OPTION = {
    "(": re.compile(r"([A-Za-z][A-Za-z0-9_]*)="),
    "[": re.compile(r"(?!)"),
    "{": re.compile(r"([A-Za-z][A-Za-z0-9_]*)[ \t]*=[ \t]*"),
}
_ELEMENT = re.compile(r"(?:\$\{[^}\n]*\}|(?!\$\{)[^ \n,)}\]])+")
ENTRY = {"(": re.compile(r"[^ \n,)]+"), "[": _ELEMENT, "{": _ELEMENT}
# An unquoted value: of a decorator, where a tab would silently join two; of a key.
DECORATOR_TEXT = re.compile(r"[^# \t\n]++(?!\t)")
KEY_TEXT = re.compile(r"[^#\n]+")
QUOTED = {quote: _quoted(quote, r"[^\n]") for quote in "\"'`"}
QUOTED_LINES = {
    '"""': _quoted('"""', r"[\s\S]"),
    "```": _quoted("```", r"[\s\S]"),
    '"': _quoted('"', r"[\s\S]"),
    "'": _quoted("'", r"[\s\S]"),
    "`": QUOTED["`"],
}
# The space between entries. A decorator goes on over a line end only behind a `#`.
KEY_GAP = re.compile(r"(?:[ \t\n]|#[^\n]*)*")
DECORATOR_GAP = re.compile(r"(?:[ \t]|(?:#(?![A-Za-z0-9])[^\n]*)?\n[ \t]*#[ \t]*)*")


@dataclass
class _Reader:
    text: str
    path: Path
    at: int = 0
    counted: tuple[int, int] = (0, 1)
    header: list[Decorator] = field(default_factory=list)
    keys: dict[str, tuple[Value | None, list[Decorator]]] = field(default_factory=dict)

    def read(self) -> None:
        """A comment belongs to the key directly below it; a blank line or a
        divider ends the block, and blocks before the first key are the header."""
        self.text = self.text.removeprefix("\ufeff").replace("\r\n", "\n")
        if "\r" in self.text:
            self.at = self.text.index("\r")
            self.refuse("a carriage return that ends no line")
        block: list[Decorator] = []
        while self.at < len(self.text):
            if self.take(END) or self.take(DIVIDER):
                self.detached(block)
                block = []
            elif self.sees("#"):
                block += self.comment()
                self.end_line()
            else:
                self.key(block)
                block = []
        self.detached(block)

    def detached(self, block: list[Decorator]) -> None:
        for decorator in block:
            if decorator.name in KEY_DECORATORS:
                _refuse(self.path, decorator.number, f"@{decorator.name} is attached to no key")
            if decorator.name in FILE_DECORATORS and self.keys:
                _refuse(
                    self.path, decorator.number,
                    f"@{decorator.name} belongs in the header, before the first key",
                )
        if not self.keys:
            self.header += block

    def key(self, above: list[Decorator]) -> None:
        match = KEY.match(self.text, self.at)
        if match is None:
            self.refuse("neither a comment nor KEY=")
        name = match[1]
        if not KEY_NAME.fullmatch(name):
            self.refuse("the key has a character no environment variable has")
        self.at = match.end()
        value = self.key_value()
        self.take(SPACES)
        beside = self.comment() if self.sees("#") else []
        self.end_line()
        for decorator in above + beside:
            if decorator.name in FILE_DECORATORS:
                _refuse(
                    self.path, decorator.number,
                    f"@{decorator.name} is attached to a key; end the header with `# ---`",
                )
        self.keys[name] = (value, above + beside)

    def key_value(self) -> Value | None:
        if self.at == len(self.text) or self.sees("#", "\n"):
            return None
        for quote, pattern in QUOTED_LINES.items():
            if self.sees(quote):
                return self.quoted(quote, pattern)
        if self.sees("[", "{"):
            start = self.at
            try:
                return self.bracketed("", KEY_GAP)
            except errors.GuardenError:
                # JSON and the like is an ordinary text. Over a line end it is
                # refused: each line would be read again for every one above it.
                if "\n" in self.text[start : self.at]:
                    raise
                self.at = start
        elif call := self.take(CALL):
            return self.bracketed(call, KEY_GAP)
        return Value("text", (self.take(KEY_TEXT) or "").rstrip())

    def comment(self) -> list[Decorator]:
        """The decorators of one comment. Only a comment that starts with one has any."""
        if DIVIDER.match(self.text, self.at):
            self.refuse("a divider needs a line of its own")
        self.at += 1
        self.take(SPACES)
        if not self.sees("@"):
            self.take(REST)
            return []
        found: list[Decorator] = []
        tails: list[tuple[int, int]] = []
        while True:
            if self.sees("@"):
                found.append(self.decorator())
                tails.append((self.at, self.at))
            elif self.take(WORD):
                tails[-1] = (tails[-1][0], self.at)
            spaced = self.take(SPACES)
            if self.at == len(self.text) or self.sees("\n"):
                break
            if self.sees("#"):
                self.take(REST)
                break
            if not spaced:
                self.refuse("a decorator is followed directly by other text")
        stray = any(start != end for start, end in tails)
        return [
            replace(decorator, tail=self.text[start:end], stray=stray)
            for decorator, (start, end) in zip(found, tails, strict=True)
        ]

    def decorator(self) -> Decorator:
        number = self.number()
        match = DECORATOR.match(self.text, self.at)
        if match is None:
            self.refuse("an unreadable decorator name")
        known = SPELLINGS.get(match[1].lower(), match[1])
        if known != match[1]:
            self.refuse(f"@{match[1]} is spelled @{known}")
        self.at = match.end()
        value = None
        if self.sees("("):
            value = self.bracketed("", DECORATOR_GAP)
        elif self.sees("="):
            self.at += 1
            value = self.value(DECORATOR_GAP, DECORATOR_TEXT)
        return Decorator(match[1], value, number)

    def value(self, gap: re.Pattern[str], text: re.Pattern[str], depth: int = 0) -> Value:
        for quote, pattern in QUOTED.items():
            if self.sees(quote):
                return self.quoted(quote, pattern)
        if self.sees("[", "{"):
            return self.bracketed("", gap, depth)
        if call := self.take(CALL):
            return self.bracketed(call, gap, depth)
        if not (taken := self.take(text)):
            self.refuse("a value is missing or unreadable")
        return Value("text", taken)

    def quoted(self, quote: str, pattern: re.Pattern[str]) -> Value:
        taken = self.take(pattern)
        if not taken:
            self.refuse("a quote is not closed")
        inside = taken[len(quote) : -len(quote)]
        return Value("quoted", inside.replace("\\" + quote, quote))

    def bracketed(self, name: str, gap: re.Pattern[str], depth: int = 0) -> Value:
        opening, number = self.text[self.at], self.number()
        if depth == MAX_NESTING:
            self.refuse("brackets are nested too deeply")
        self.at += 1
        self.take(gap)
        items = []
        while not self.sees(CLOSING[opening]):
            option = OPTION[opening].match(self.text, self.at)
            if option is not None:
                self.at = option.end()
            elif opening == "{":
                self.refuse("an object entry without a name")
            entry = self.value(gap, ENTRY[opening], depth + 1)
            items.append((option[1] if option else None, entry))
            self.take(gap)
            if not self.take(COMMA):
                break
            self.take(gap)
        if not self.sees(CLOSING[opening]):
            _refuse(
                self.path, number, f"a `{opening}` is not closed, or holds what cannot be read"
            )
        self.at += 1
        return Value(opening, name, tuple(items))

    def take(self, pattern: re.Pattern[str]) -> str | None:
        match = pattern.match(self.text, self.at)
        if match is None:
            return None
        self.at = match.end()
        return match[0]

    def sees(self, *starts: str) -> bool:
        return self.text.startswith(starts, self.at)

    def end_line(self) -> None:
        if self.take(END) is None:
            self.refuse("a value is followed by other text")

    def number(self) -> int:
        """The line it is at, counted from where it was last asked."""
        at, line = self.counted
        if self.at >= at:
            line += self.text.count("\n", at, self.at)
        else:
            line -= self.text.count("\n", self.at, at)
        self.counted = (self.at, line)
        return line

    def refuse(self, message: str) -> NoReturn:
        _refuse(self.path, self.number(), message)
