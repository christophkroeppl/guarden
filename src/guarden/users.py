"""The service user: one per service, allocated by the system, read back loudly.

spec 4 step 2. A service owns a Linux user of the same name, a home
under the service tree, linger enabled, and a subuid/subgid range the **system**
allocates rather than guarden inventing.

Two rules that look like belt and braces and are not:

- **The read-back is the point.** `useradd --add-subuids-for-system` succeeding
  is the tool's word for it; `/etc/subuid` holding the range is the fact. An
  unallocated range is a container that starts and then cannot map its own root,
  which is a long way from the cause, so a missing range is exit `1` naming the
  service.
- **One hardcoded range for every service is not a fallback, it is
  unacceptable.** `100000:65536` for everyone maps every container's root to the
  same host uid, and the moment two services share a directory the ownership is
  ambiguous and the firewall's uid matching stops meaning what it says. So the
  fallback path picks the first *free* block, and every service's range is
  checked against every other line in the file: a range another user already
  holds is exit `1`, not a silent collision.

Supplementary groups are reconciled, never created: a group that exists is
added, one that does not is reported and skipped, because the groups a service
may need belong to the system and the distribution rather than to guarden.
"""

from __future__ import annotations

import grp
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from guarden import errors, paths, tool

SUBUID_BASE = 100000
SUBUID_SIZE = 65536


@dataclass(frozen=True)
class Identity:
    uid: int
    gid: int
    subuid: str
    subgid: str


def passwd_entries() -> dict[str, tuple[int, int]]:
    """`name:uid:gid` from /etc/passwd. A file read, not a tool call, so it
    costs nothing in the call log and cannot be a stale process's idea."""
    entries: dict[str, tuple[int, int]] = {}
    for line in _read(paths.PREFIX / "etc" / "passwd"):
        parts = line.split(":")
        if len(parts) >= 4 and parts[0]:
            try:
                entries[parts[0]] = (int(parts[2]), int(parts[3]))
            except ValueError:
                continue
    return entries


def owner_pair(uid: int) -> tuple[int, int] | None:
    """The pair an account with this uid carries, or `None` when the host has none."""
    for entry_uid, gid in passwd_entries().values():
        if entry_uid == uid:
            return (uid, gid)
    return None


def service_owner(name: str) -> tuple[int, int]:
    entry = passwd_entries().get(name)
    if entry is None:
        raise errors.GuardenError(
            f"{name} has no passwd entry, so its volumes have nobody to own them",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return entry


def root_owner() -> tuple[int, int]:
    return (0, group_id("guarden"))


def group_names() -> set[str]:
    out: set[str] = set()
    for line in _read(paths.GROUP):
        parts = line.split(":")
        if parts and parts[0]:
            out.add(parts[0])
    return out


def group_id(name: str) -> int:
    """The gid a group-owned file needs. The `guarden` group is created by
    `soil install` and is load-bearing rather than tidiness: the registry, every
    `overrides.toml` and all of `/etc/guarden` are `root:guarden` and the
    unprivileged programs read them through it.

    **Asked of the host, not of `paths.GROUP`.** `groupadd` writes the real
    `/etc/group` and cannot be staged, so a `GUARDEN_PREFIX` that points
    elsewhere has a staged `etc/group` that nothing maintains. Asking the kernel
    is the only question with a truthful answer under any prefix — and a gid is a
    property of the system, not of a tree a test stages.
    """
    try:
        return grp.getgrnam(name).gr_gid
    except KeyError:
        raise errors.GuardenError(
            f"the {name} group does not exist on this host; `soil install` creates it",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None


def _read(path: Path) -> list[str]:
    try:
        return [line.rstrip("\n") for line in path.read_text().splitlines() if line.strip()]
    except OSError:
        return []


def _subid_ranges(path: Path) -> list[tuple[str, int, int]]:
    """Every `(user, first, count)` line that holds an id. A user may have several."""
    out: list[tuple[str, int, int]] = []
    for line in _read(path):
        parts = line.split(":")
        if len(parts) != 3 or not parts[0]:
            continue
        try:
            first, count = int(parts[1]), int(parts[2])
        except ValueError:
            continue
        if count > 0:
            out.append((parts[0], first, count))
    return out


def _ranges_of(name: str, uid: int, path: Path) -> list[tuple[int, int]]:
    """The user's own ranges. `subuid(5)` lets a line name its user by login or by uid."""
    itself = (name, str(uid))
    return [(first, count) for user, first, count in _subid_ranges(path) if user in itself]


def owner_map(source: str, target: str) -> Callable[[int, int], tuple[int, int, bool]]:
    """Answer `(uid, gid, known)` for a file that moves from one service to another.

    An id inside the source's range goes to the same place in the target's. A
    service with several ranges gets no answer for them: how they line up inside
    its containers is podman's choice, and a guess would hand files to the wrong id.
    """
    source_uid, source_gid = service_owner(source)
    target_uid, target_gid = service_owner(target)

    def pair(path: Path) -> tuple[tuple[int, int], tuple[int, int]] | None:
        old, new = _ranges_of(source, source_uid, path), _ranges_of(target, target_uid, path)
        return (old[0], new[0]) if len(old) == len(new) == 1 else None

    subuids, subgids = pair(paths.SUBUID), pair(paths.SUBGID)

    def one(value, own, new_own, spans):
        if value == own:
            return new_own, True
        if spans is not None:
            (first, count), (new_first, new_count) = spans
            if 0 <= value - first < min(count, new_count):
                return new_first + value - first, True
        return value, False

    def mapper(uid: int, gid: int) -> tuple[int, int, bool]:
        new_uid, uid_known = one(uid, source_uid, target_uid, subuids)
        new_gid, gid_known = one(gid, source_gid, target_gid, subgids)
        return new_uid, new_gid, uid_known and gid_known

    return mapper


def _overlaps(start: int, size: int, first: int, count: int) -> bool:
    """Whether two ranges claim an id in common, wherever either of them begins."""
    return start < first + count and first < start + size


def free_block(*files: Path) -> str:
    """The first `<first>-<last>` at the system's base that is free in every file.

    **The bound is the files.** A candidate overlaps a line in them only while the
    candidate starts below that line's end, and the lines are finite, so the walk
    stops at the latest the first slot past the highest end in the file — it is a
    walk, not a search that can come back. The staged harness empties
    `/etc/subuid`, so its `taken` is empty and this loop has never run there; a
    host whose `/etc/subuid` holds one range at the system's base has always run
    it, which is why the defect that lived here could only be seen on a machine.
    """
    taken = [entry for path in files for entry in _subid_ranges(path)]
    start = SUBUID_BASE
    while any(_overlaps(start, SUBUID_SIZE, first, count) for _, first, count in taken):
        start += SUBUID_SIZE
    return f"{start}-{start + SUBUID_SIZE - 1}"


def ensure(name: str, home: Path, home_mode: int = 0o700) -> Identity:
    """Create the user if it is absent, and return its identity, allocated and read back."""
    existing = passwd_entries()
    if name not in existing:
        _create(name, home, home_mode)
        existing = passwd_entries()
    if name not in existing:
        raise errors.GuardenError(
            f"{name} was created but is not in {paths.PREFIX / 'etc' / 'passwd'}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    uid, gid = existing[name]
    _enable_linger(name, uid)
    return Identity(
        uid=uid,
        gid=gid,
        subuid=_require_range(name, uid, paths.SUBUID),
        subgid=_require_range(name, uid, paths.SUBGID),
    )


def _create(name: str, home: Path, home_mode: int) -> None:
    base = [
        "useradd",
        "--system",
        "--no-create-home",
        "--home-dir",
        str(home),
        "--shell",
        paths.NO_LOGIN_SHELL,
    ]
    if tool.check([*base, "--add-subuids-for-system", name]):
        return
    tool.run([*base, name])
    span = free_block(paths.SUBUID, paths.SUBGID)
    tool.run(["usermod", "--add-subuids", span, name])
    tool.run(["usermod", "--add-subgids", span, name])


def _runtime_dir(uid: int) -> Path:
    return paths.PREFIX / "run" / "user" / str(uid)


def _wait_for(test: Callable[[], bool], failure: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if test():
            return
        if time.monotonic() >= deadline:
            raise errors.GuardenError(failure, errors.HOST_NOT_AS_ASSUMED)
        time.sleep(0.1)


def _enable_linger(name: str, uid: int) -> None:
    tool.run(["loginctl", "enable-linger", name])
    result = tool.call(
        ["systemctl", "start", f"user@{uid}.service"], bounded=f"systemctl of {name}"
    )
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        raise errors.GuardenError(
            f"{name}: systemctl start of user@{uid}.service exited {result.returncode}"
            + (f": {detail}" if detail else ""),
            errors.HOST_NOT_AS_ASSUMED,
        )
    bus = _runtime_dir(uid) / "bus"

    def answering() -> bool:
        if not bus.is_socket():
            return False
        active = tool.call(
            ["systemctl", "is-active", f"user@{uid}.service"],
            bounded=f"systemctl of {name}",
        )
        return active.stdout.strip() == "active"

    _wait_for(
        answering,
        f"{name}: user@{uid}.service did not come up within 30 seconds "
        f"({bus} never answered), so the service's units cannot be reached",
    )


def _require_range(name: str, uid: int, path: Path) -> str:
    """The range for this user, or exit `1` naming the service.

    `subuid(5)` lets a line name its user by login or by uid, and both count.
    """
    own = _ranges_of(name, uid, path)
    if not own:
        raise errors.GuardenError(
            f"{name} has no subid range in {path}, so a container of its service could "
            f"not map its own root",
            errors.HOST_NOT_AS_ASSUMED,
        )
    for other, first, count in _subid_ranges(path):
        if other in (name, str(uid)):
            continue
        for start, size in own:
            if _overlaps(start, size, first, count):
                raise errors.GuardenError(
                    f"{name} ({start}:{size}) and {other} ({first}:{count}) overlap in {path}, so "
                    f"a container of one could own files of the other; give {name} its own range",
                    errors.HOST_NOT_AS_ASSUMED,
                )
    first, count = own[-1]
    return f"{first}:{count}"


def reconcile_groups(name: str, wanted: list[str]) -> list[str]:
    """Add the supplementary groups that exist; return a `warning:` line for each
    one that does not.

    No group is ever created. The groups a service needs belong to the system and
    the distribution — `video` for a transcoder — and a mutator that could create
    one could grant a service a group the operator never meant to hand out. A
    missing group is a warning and not a failure, because it is a host
    configuration fact rather than a rejected input.
    """
    known = group_names()
    missing: list[str] = []
    present: list[str] = []
    for group in wanted:
        (present if group in known else missing).append(group)
    if present:
        tool.run(["usermod", "--append", "--groups", ",".join(present), name])
    return [
        errors.warn(
            f"the supplementary group {group!r} is not on the host; {name} was not added to it"
        )
        for group in missing
    ]


def destroy(name: str, uid: int) -> None:
    """Take the account away, and the user manager that is holding it.

    Every service's user has linger enabled (spec 5.3, and a service's units have
    to run without anybody logging in), and **a lingering user has a
    `systemd --user` running for its uid** — measured on the machine: right after
    an ingest, `user@<uid>.service` is active, `loginctl show-user` says
    `State=lingering`, and `userdel <name>` answers `user <name> is currently used
    by process <pid>` and exits 8. So the manager is stopped first, which is what
    takes the process away; `userdel` then does its work.
    """
    tool.run(["loginctl", "disable-linger", name])
    stopped = tool.call(
        ["systemctl", "stop", f"user@{uid}.service"], bounded=f"systemctl of {name}"
    )
    if not stopped.ok and stopped.returncode != 5:
        detail = errors.oneline(stopped.stderr.strip() or stopped.stdout.strip())
        raise errors.GuardenError(
            f"{name}: systemctl stop of user@{uid}.service exited {stopped.returncode}"
            + (f": {detail}" if detail else ""),
            errors.HOST_NOT_AS_ASSUMED,
        )
    runtime = _runtime_dir(uid)
    _wait_for(
        lambda: not runtime.exists(),
        f"{name}: {runtime} did not go away within 60 seconds of user@{uid}.service "
        f"stopping, so the account was not removed",
        timeout=60.0,
    )
    tool.run(["userdel", name])


def tree_owner(identity: Identity) -> tuple[int, int]:
    return (identity.uid, identity.gid)
