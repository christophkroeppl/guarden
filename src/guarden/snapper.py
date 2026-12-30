"""Reading and writing snapshot state, the one way it is done.

spec 8.2, 8.5 and 8.6, and AGENTS.md. Two rules, both about the same read:

- **Snapshot state is read with `snapper --machine-readable json --config
  <config> list`**, because JSON renders a snapshot's `userdata` as an object and
  `important` is therefore a key. CSV renders the whole map as one comma-joined
  quoted field, so a consumer of CSV has to string-match a value it was told was
  structured.
- **The effective configuration is read with `snapper get-config`**, never by
  parsing `/etc/snapper/configs/<name>`. A configuration's name is opaque
  (spec 8.1) and its file belongs to snapper.

Both of those are measured facts about snapper 0.10.6, the version `soil packages`
installs, and both were wrong in the documents until the read was run against the
real tool. `--machine-readable` is a **global** option: written after the command
it is refused with `Unknown option '--machine-readable' for command 'list'` and
exit `1`, which is the shape behind a snapshot that was taken and cannot be read
back. And the JSON document is an **object keyed by the configuration's name**,
whose first entry is `number 0` — the live subvolume, described `current`, with no
date and no cleanup tag. Entry `0` is not a snapshot: nothing snapper's cleaners
count it, and counting it would report a configuration that has never been
snapshotted as holding one.

**No write here passes `--no-dbus`.** Without the snapperd daemon there is no
inter-process coordination at all, so a mark written that way can be lost with
no error anywhere — which is why the whole of this is one lock
(`/run/guarden/locks/snapshots.lock`) around the reconciler and the cleanup.

`marked` here is the truth on the filesystem, not a promise: under real disk
pressure a marked snapshot can be reaped, and spec 1.2 says so. What
`weedr pin sync` *will* write is a separate statement, made by `stakes`.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from guarden import conf, errors, paths, tool

SNAPSHOTS_MODE = 0o750

CONFIG_MODE = 0o640
LIST_MODE = 0o644

DAEMON = "snapperd.service"
DAEMON_STOP_WAIT = 30
NO_DAEMON = "0"

_LIST_LINE = re.compile(r'^SNAPPER_CONFIGS="?([^"\n]*)"?', re.MULTILINE)

LIMIT_KEYS = (
    "NUMBER_LIMIT",
    "NUMBER_LIMIT_IMPORTANT",
    "TIMELINE_LIMIT_DAILY",
    "TIMELINE_LIMIT_WEEKLY",
    "TIMELINE_LIMIT_MONTHLY",
    "TIMELINE_LIMIT_QUARTERLY",
    "EMPTY_PRE_POST_CLEANUP",
    "NUMBER_MIN_AGE",
    "FREE_LIMIT",
)


@dataclass
class Counts:
    total: int = 0
    marked: int = 0
    oldest: str | None = None
    newest: str | None = None
    numbers: list[int] = field(default_factory=list)
    limits: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "total": self.total,
            "marked": self.marked,
            "oldest": self.oldest,
            "newest": self.newest,
            "numbers": list(self.numbers),
            "limits": dict(self.limits),
        }


def read(config: str) -> Counts | None:
    """A configuration's snapshot counts and effective limits, or `None` when snapper
    would not list it. A configuration that is gone is not unreadable: it holds none."""
    entries = entries_of(config)
    if entries is None and configuration_exists(config):
        return None
    counts = Counts()
    dates = []
    for entry in entries or []:
        counts.total += 1
        if isinstance(entry.get("number"), int):
            counts.numbers.append(entry["number"])
        if is_marked(entry):
            counts.marked += 1
        date = entry.get("date")
        if isinstance(date, str):
            dates.append(date)
    counts.oldest = min(dates) if dates else None
    counts.newest = max(dates) if dates else None
    counts.limits = limits_of(get_config(config))
    return counts


def limits_of(values: dict[str, str]) -> dict[str, str]:
    """The limit keys out of an effective configuration.

    `SUBVOLUME` and `FSTYPE` are snapper's own settings rather than limits, and a
    field called `limits` that carried a filesystem path would be read as one.
    """
    return {key: values[key] for key in LIMIT_KEYS if key in values}


def get_config(config: str) -> dict[str, str]:
    """The effective values, read back rather than believed: `weedr service list`
    reports what snapper holds, not what guarden thinks it wrote.

    snapper renders `get-config` as a **two-column table**, not as `KEY=value`:

    ```
    Key                    | Value
    -----------------------+------
    EMPTY_PRE_POST_CLEANUP | no
    ```

    with a header row, a rule row, and padded empty values. Parsing `KEY=value`
    here would read nothing at all from the real tool and would report an empty
    configuration for a perfectly converged one — which reads as "no limits" and
    is the answer an operator is most likely to act on.
    """
    result = tool.call(["snapper", "--config", config, "get-config"])
    values: dict[str, str] = {}
    if not result.ok:
        return values
    for line in tool.lines(result):
        key, sep, value = line.partition("|")
        key = key.strip()
        if not sep or not key or key == "Key" or set(key) == {"-"}:
            continue
        values[key] = value.strip()
    return values


def _anything(number: int) -> bool:
    return True


def newest_number(config: str, present: Callable[[int], bool] = _anything) -> int | None:
    """The newest snapshot number, which the registry records for a state volume.

    snapperd keeps the list it once read, so after a volume was replaced it goes on
    naming the snapshots of the old one. `present` is asked whether a number is there.
    """
    entries = entries_of(config) or []
    numbers = [entry["number"] for entry in entries if present(entry["number"])]
    return max(numbers) if numbers else None


def entries_of(config: str) -> list[dict] | None:
    """One `--machine-readable json` read, and nothing else.

    Three things about the answer, all measured on snapper 0.10.6:

    - **`--machine-readable` is a global option and precedes the command.** After
      `list` it is not an option of `list` at all, and the tool answers
      `Unknown option '--machine-readable' for command 'list'` with exit `1`. The
      shape that produces is a snapshot that was taken and cannot be listed back.
    - **The document is an object keyed by the configuration's name**,
      `{ "<config>": [ ... ] }`, not a list. A reader that expects a list gets a
      type it did not ask for, and the honest answer to that is a failed read.
    - **Entry `number: 0` is the live subvolume**, described `current`, with an
      empty `date` and no `cleanup` tag. It is not a snapshot: snapper issues
      numbers from `1`, its cleaners never consider `0`, and every figure computed
      here is a figure about snapshots. It is dropped, and so is every entry
      without an integer number, because the reconciler and the fork both index
      these by number.

    `None` means the read **failed**, and `[]` means the configuration has no
    snapshots. The reconciler treats those two differently — an unreadable
    configuration is a reason to stop rather than to clear marks (spec 8.5) —
    so this is not collapsed into one empty answer.
    """
    result = tool.call(
        ["snapper", "--machine-readable", "json", "--config", config, "list"]
    )
    if not result.ok:
        return None
    try:
        parsed = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    entries = parsed.get(config)
    if not isinstance(entries, list):
        return None
    return [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(entry.get("number"), int)
        and entry["number"] > 0
    ]


def exists(config: str) -> bool:
    """Whether snapper holds a configuration, asked the way spec 8.1 reads one."""
    return tool.call(["snapper", "--config", config, "get-config"]).ok


def is_marked(entry: dict) -> bool:
    """`important=yes` read as a **key** of the userdata object.

    This is the whole reason nothing in guarden parses CSV: the CSV rendering
    joins the whole map into one comma-joined quoted field, so a consumer of it
    ends up string-matching a value it was told was structured.
    """
    userdata = entry.get("userdata")
    return isinstance(userdata, dict) and userdata.get("important") == "yes"


def referencing(entry: dict) -> str:
    userdata = entry.get("userdata")
    if isinstance(userdata, dict):
        value = userdata.get("guarden")
        if isinstance(value, str):
            return value
    return ""


def create(config: str, description: str, algorithm: str) -> None:
    """One snapshot, in the configuration, tagged by its cleanup algorithm.

    **`--no-dbus` is never passed.** Without the snapperd daemon there is no
    inter-process coordination at all, so a write made that way can be lost with
    nothing reporting an error anywhere (spec 8.2).

    `algorithm` is the whole difference between the two kinds of snapshot: a
    routine one is `timeline` and lives by the ladder, an on-demand one is
    `number` and is what the marks protect. There is no flag that chooses the
    kind, because the kind follows from why the snapshot was taken.

    **A refusal is reported against the configuration and not against the tool.**
    `tool.run` names the program it ran, which for this call is always the same
    string — `snapper exited 1: …` — whether the volume that would not snapshot
    is this service's or the next one's, and `--all` walks every service on the
    host. A diagnostic that cannot say which volume it is about is not one
    (spec 1.3), and the configuration is what `snapper` was working on.

    This is the failure a configuration whose subvolume is not a subvolume any
    more produces: `snapper create` refuses it on its own, before guarden has a
    number to record or a list to read back.
    """
    result = tool.call(["snapper", "--config", config, "create", "--cleanup-algorithm", algorithm,
                        "--description", description], limit=tool.LONG_LIMIT)
    if result.ok:
        return
    detail = (result.stderr or result.stdout).strip().splitlines()
    raise errors.GuardenError(
        f"snapper would not take a {algorithm} snapshot of {config}: "
        + (detail[-1] if detail else f"exit {result.returncode}"),
        errors.HOST_NOT_AS_ASSUMED,
    )


def mark(config: str, number: int, service: str) -> None:
    """`important=yes` **and** the `number` cleanup tag, in one call.

    Both halves are load-bearing: `important` is read only by the `number`
    cleaner, and a snapshot is a candidate for that cleaner only when its
    cleanup tag is `number`. `guarden=` is this project's provenance key, so a
    mark written by something else is distinguishable and a human reading
    `snapper list` can see which service wants the snapshot.
    """
    tool.run(["snapper", "--config", config, "modify", "--cleanup-algorithm", "number",
              "--userdata", f"important=yes, guarden={service}", str(number)])


def unmark(config: str, number: int) -> None:
    tool.run(["snapper", "--config", config, "modify", "--cleanup-algorithm", "number",
              "--userdata", "important=no", str(number)])


def newest_at_or_before(
    config: str, when: datetime, present: Callable[[int], bool] = _anything
) -> int | None:
    """The newest snapshot at or before a moment, which is what a time selects.

    spec 8.6: `--to` is a **time** and never a number, because a service with
    several state volumes has a different number in each configuration and no
    single number can mean the whole set. A time does mean one, because the
    volumes are snapshotted together — each consistently, and possibly
    microseconds apart.

    One list read for the whole search, never one per candidate: `snapper list`
    holds the configuration lock for its whole duration, so a reconciler or a
    rollback that lists in a loop can stall cleanup (spec 8.5).
    """
    best: tuple[datetime, int] | None = None
    for entry in entries_of(config) or []:
        number = entry.get("number")
        date = moment_of(entry.get("date"))
        if not isinstance(number, int) or date is None or date > when:
            continue
        if (best is None or (date, number) > best) and present(number):
            best = (date, number)
    return best[1] if best else None


_DATE_SHAPES = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M",
)


def moment_of(value) -> datetime | None:
    """A snapper `date`, or an operator's `--to`, as one comparable instant.

    snapper renders `date` as `%c` in local time, so an entry with no zone is
    local; a `--to` with no zone is local for the same reason. A value that
    carries a zone is honoured as written, so an operator who says `Z` means it.

    A **bare number is refused**, and that is the point of the function being
    strict here. `--to 41` is overwhelmingly likely to be a snapshot number, and
    reading it as seconds since the epoch would resolve it to a moment in 1970
    and answer with a confident, wrong set. spec 8.6: a number never names a set.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.isdigit():
        return None
    for shape in _DATE_SHAPES:
        try:
            naive = datetime.strptime(text, shape)
        except ValueError:
            continue
        return naive.astimezone()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def configuration_exists(config: str) -> bool:
    return (paths.SNAPPER_CONFIGS / config).exists()


def escaped_names() -> list[str]:
    """guarden's configurations whose name has a backslash, as guarden once wrote them."""
    if not paths.SNAPPER_CONFIGS.is_dir():
        return []
    ours = f'SUBVOLUME="{paths.SERVICES}/'
    return sorted(
        path.name
        for path in paths.SNAPPER_CONFIGS.iterdir()
        if path.name != paths.snapper_name(path.name)
        and path.is_file()
        and ours in path.read_text(encoding="utf-8", errors="replace")
    )


def rename_escaped() -> None:
    """Give every instance configuration of an older guarden a name snapper can hold.

    Call it with the `snapshots` lock held. snapper forgets a name with a backslash once
    another configuration is created: the instance can then be neither deployed nor
    removed, and neither the pin sync nor the cleanup finishes. A run that was cut off
    is finished by the next one, because the old files go last.
    """
    old = escaped_names()
    if not old:
        return
    for name in old:
        text = (paths.SNAPPER_CONFIGS / name).read_text(encoding="utf-8")
        conf.write_file(paths.SNAPPER_CONFIGS / paths.snapper_name(name), text, CONFIG_MODE)
    _list_instead(old)
    end_daemon()
    for name in old:
        (paths.SNAPPER_CONFIGS / name).unlink()


def _list_instead(old: list[str]) -> None:
    """Put the new names first: snapper reads the list up to the first lone backslash."""
    where = next((path for path in paths.SNAPPER_LISTS if path.is_file()), paths.SNAPPER_LISTS[0])
    text = where.read_text(encoding="utf-8") if where.is_file() else ""
    found = _LIST_LINE.search(text)
    if found is None:
        raise errors.GuardenError(
            f"{where} has no line SNAPPER_CONFIGS=\"...\", so snapper's configurations "
            f"cannot be renamed; add it with the names in {paths.SNAPPER_CONFIGS} that have "
            f"no backslash, and run the command again",
            errors.HOST_NOT_AS_ASSUMED,
        )
    gone = {*old, *(name.replace("\\", "\\\\") for name in old)}
    new = [paths.snapper_name(name) for name in old]
    names = new + [name for name in found[1].split() if name not in {*gone, *new}]
    line = f'SNAPPER_CONFIGS="{" ".join(names)}"'
    conf.write_file(where, text[: found.start()] + line + text[found.end():], LIST_MODE)


def end_daemon() -> None:
    """Make snapperd read its list and open the volumes again: it does so when it starts,
    and D-Bus starts it. The caller holds the snapshots lock.

    It is sent a signal and not stopped, because a stop also stops the units that
    require it, and the pin sync that called this may be one of them.
    """
    before = _daemon()
    if before == NO_DAEMON:
        return
    tool.run(["systemctl", "kill", DAEMON])
    deadline = time.monotonic() + DAEMON_STOP_WAIT
    while _daemon() == before:
        if time.monotonic() > deadline:
            raise errors.GuardenError(
                f"{DAEMON} did not end within {DAEMON_STOP_WAIT} s and still uses what "
                f"it read before; run `systemctl restart {DAEMON}`",
                errors.HOST_NOT_AS_ASSUMED,
            )
        time.sleep(0.2)


def _daemon() -> str:
    asked = ["systemctl", "show", DAEMON, "--property=MainPID", "--value"]
    return tool.run(asked).stdout.strip()
