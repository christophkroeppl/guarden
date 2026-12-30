"""The packages phase: the distribution's packages, its index, and the pinned releases."""

from __future__ import annotations

import hashlib
import lzma
import os
import platform
import stat
import tarfile
import time
import zipfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from guarden import errors, packagelist, paths, tool, zram
from guarden import hosttool as h
from guarden.hosttool import Item, hostpath, lock


def distribution_packages(family: str | None = None) -> tuple[str, ...]:
    """The packages this host's family needs, and the only list of them."""
    return packagelist.package_names(family)


ARTEFACT_RECORD_SUFFIX = ".release"

ARTEFACT_FETCH_SUFFIX = ".fetch"

PODLET = "podlet"

_ARTEFACT_MACHINES = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
}

ARTEFACT_FORMATS = ("tar.xz", "zip", "raw")

ARTEFACT_FIELDS = ("format", "url", "sha256", "binary_sha256")

PINNED_ARTEFACTS = (PODLET,)

PACKAGED_APT = (
    "apt-daily.timer",
    "apt-daily.service",
    "apt-daily-upgrade.timer",
    "apt-daily-upgrade.service",
    "dpkg-db-backup.timer",
    "dpkg-db-backup.service",
)


def _installed(package: str, row: dict) -> bool:
    """Whether the family's own query says so, asked with the list's argv."""
    return packagelist.is_installed(package, row)


def artefact_record_name(name: str) -> str:
    """The pin file for one artefact: `<name>.release`, in `/etc/guarden`."""
    return f"{name}{ARTEFACT_RECORD_SUFFIX}"


def artefact_record(name: str) -> tuple[str, ...]:
    return ("etc", "guarden", artefact_record_name(name))


def _artefact_record(name: str) -> dict:
    """The pin, read as TOML because it is a TOML file and a digest is quoted.

    A hand-rolled line split would compare the digest against a string carrying
    the quotes that were never part of it, and would call a correct pin a
    mismatch.
    """
    return h.read_config(hostpath(*artefact_record(name)))


def _artefact_binary(name: str) -> Path:
    return paths.BIN / name


def _machine() -> str:
    """This host's architecture, in the spelling the record's table is keyed by.

    `platform.machine()` rather than a subprocess: it is the standard library's own
    answer and `uname -m` is a second program on the path of a root converge, run
    for a string the interpreter already holds.
    """
    reported = platform.machine().lower()
    return _ARTEFACT_MACHINES.get(reported, reported)


def _artefact_pin(name: str, record: dict, record_path: Path) -> tuple[str, dict[str, str]]:
    """The version and this host's row, or a rejection naming what is missing.

    Every one of these is about the **record**, and none of them is about the
    host, which is what keeps them exit 2: the record is a repository input, and a
    pin that is unfilled, half-filled or silent about this machine is not a host
    out of state -- it is a pin nobody filled in. Each message names the key, so
    one diagnostic says which field to edit rather than that a file is incomplete.
    """
    version = str(record.get("version", "")).strip()
    if not version:
        raise IncompleteRecord(
            f"the pinned {name} record is incomplete: it names no version: {record_path}"
        )
    rows = record.get("artefacts")
    if not isinstance(rows, dict) or not rows:
        raise IncompleteRecord(
            f"the pinned {name} record is incomplete: it carries no [artefacts] table: "
            f"{record_path}"
        )
    machine = _machine()
    if machine not in rows:
        raise IncompleteRecord(
            f"the pinned {name} record is incomplete: it has no artefact for this host's "
            f"architecture ({machine}); it carries {', '.join(sorted(rows))}: {record_path}"
        )
    row = rows[machine]
    if not isinstance(row, dict):
        raise IncompleteRecord(
            f"the pinned {name} record is incomplete: [artefacts.{machine}] is not a "
            f"table: {record_path}"
        )
    for key in ARTEFACT_FIELDS:
        if not str(row.get(key, "")).strip():
            raise IncompleteRecord(
                f"the pinned {name} record is incomplete: [artefacts.{machine}] has no "
                f"{key}: {record_path}"
            )
    pin = {key: str(row[key]).strip() for key in ARTEFACT_FIELDS}
    if pin["format"] not in ARTEFACT_FORMATS:
        raise IncompleteRecord(
            f"the pinned {name} record names format {pin['format']!r} for "
            f"[artefacts.{machine}], which is not one of {', '.join(ARTEFACT_FORMATS)}: "
            f"{record_path}"
        )
    return version, pin


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


_TRANSIENT_CURL_CODES = frozenset({6, 7, 28, 35})

_FETCH_ATTEMPTS = 3

_FETCH_RETRY_DELAY_SECONDS = 2


def _fetch_artefact(name: str, fetched: Path, version: str, pin: dict[str, str]) -> None:
    """curl into the temporary, and nothing else a second attempt cannot fix.

    A fetch that does not happen is a **host** that is not in the state the
    request assumed -- the network, the URL and the release server are all host,
    and spec 1.2's dividing line puts the remote on that side of it. So this says
    one line naming the artefact and returns; the phase's own `--apply` then
    reports the item as drift and exits 1. It is not a rejection: nothing about
    the record is wrong, and a caller who read 2 here would go looking for a typo
    in a file that is correct.

    **The transient half of that is retried, bounded and narrow.** A resolver
    that fails one lookup and answers the next is the ordinary weather of
    networks, and a host converging a whole phase should not lose it to a single
    blip. A network that is genuinely down still
    fails, after the attempts, with the same single line it always had; the line
    grows `, after N attempts` only when there was more than one, so a flaky
    mirror reads differently in the journal from a dead one.
    """
    argv = ["curl", "--fail", "--silent", "--show-error", "--location",
            "--output", str(fetched), pin["url"]]
    attempt = 0
    while True:
        attempt += 1
        result = h.run(*argv, limit=tool.LONG_LIMIT)
        if result.ok:
            return
        if result.code not in _TRANSIENT_CURL_CODES or attempt >= _FETCH_ATTEMPTS:
            break
        time.sleep(_FETCH_RETRY_DELAY_SECONDS)
    reason = errors.oneline(result.err.strip()) or str(result.code)
    aftermath = f", after {attempt} attempts" if attempt > 1 else ""
    h.error(f"fetching {name} {version} for this host: {pin['url']}: {reason}{aftermath}")


def _verify_artefact(name: str, fetched: Path, version: str, pin: dict[str, str],
                     record: Path) -> None:
    """The digest of the artefact as downloaded, before anything is unpacked.

    This is the whole of the pin. Nothing out of the archive is read into a file,
    renamed into place or run until it has matched, and the check is on the bytes
    that arrived rather than on anything derived from them.
    """
    found = _digest(fetched)
    if found == pin["sha256"]:
        return
    raise IncompleteRecord(
        f"{name} {version}: the SHA256 does not match {record}: the artefact fetched "
        f"from {pin['url']} is {found} and the record pins {pin['sha256']}"
    )


def _one_member(name: str, members: list, path_of, pin: dict[str, str], version: str,
                record: Path):
    """The single regular member named as the program, or a refusal naming the archive.

    Exactly one, because an archive with two members of that name is ambiguous and
    an archive with none is not the artefact the record pins. Both are one line
    naming the member that was wanted and the format the record says it is in; the
    ambiguous one names the **paths**, because two members whose basename is the
    same are not distinguishable by their basenames.
    """
    found = [
        member for member in members if PurePosixPath(path_of(member)).name == name
    ]
    if len(found) == 1:
        return found[0]
    if not found:
        raise IncompleteRecord(
            f"{name} {version}: the artefact {pin['url']} is a {pin['format']} archive "
            f"with no regular member named {name}, and {record} pins it as the "
            f"program this install puts in place"
        )
    names = ", ".join(sorted(path_of(member) for member in found))
    raise IncompleteRecord(
        f"{name} {version}: the artefact {pin['url']} is a {pin['format']} archive "
        f"with {len(found)} regular members named {name} ({names}), and {record} pins "
        f"it as the program this install puts in place"
    )


def _tar_xz_bytes(name: str, fetched: Path, pin: dict[str, str], version: str,
                  record: Path) -> bytes:
    with tarfile.open(fetched, "r:xz") as archive:
        regular = [member for member in archive.getmembers() if member.isfile()]
        member = _one_member(
            name, regular, lambda entry: entry.name, pin, version, record
        )
        stream = archive.extractfile(member)
        if stream is None:
            raise IncompleteRecord(
                f"{name} {version}: the artefact {pin['url']} carries no readable "
                f"contents for {name}, and {record} pins it as the program this "
                f"install puts in place"
            )
        with stream:
            return stream.read()


def _zip_regular(entry: zipfile.ZipInfo) -> bool:
    """Whether a zip member is a plain file carrying bytes.

    A zip says what a member **is** in the unix mode in the high half of
    `external_attr`, and that half is how a symlink is distinguishable at all:
    a zip stores a symlink as an ordinary file whose *content* is the target's
    name, so a reader that only asks `is_dir()` finds no directory, selects the
    member, and installs `/usr/lib/curl` as though it were the program. The
    record's comment says a symlink is not a candidate, and for the tar reader
    that is `isfile()` doing it; this is the zip half of the same claim.

    A zip written without unix modes leaves the high half zero, which is not a
    type anything claims, so it is a file. That is the honest default: the
    archive said nothing about the member, and refusing everything that said
    nothing would make a format guarden cannot read the one it refuses.
    """
    mode = entry.external_attr >> 16
    if mode == 0:
        return not entry.is_dir()
    return stat.S_ISREG(mode)


def _zip_bytes(name: str, fetched: Path, pin: dict[str, str], version: str,
               record: Path) -> bytes:
    with zipfile.ZipFile(fetched) as archive:
        regular = [entry for entry in archive.infolist() if _zip_regular(entry)]
        member = _one_member(
            name, regular, lambda entry: entry.filename, pin, version, record
        )
        return archive.read(member)


def _raw_bytes(name: str, fetched: Path, pin: dict[str, str], version: str,
               record: Path) -> bytes:
    return fetched.read_bytes()


ARTEFACT_UNPACK = {"tar.xz": _tar_xz_bytes, "zip": _zip_bytes, "raw": _raw_bytes}


def _unpacked_program(name: str, fetched: Path, pin: dict[str, str], version: str,
                      record: Path) -> bytes:
    """The program's bytes, and the program's bytes rather than the archive's.

    The archive is read into memory and the member is written out by `soil`, so
    **no member name is ever used as a path**: a name that is absolute and one
    that carries `..` are things this code cannot be asked about rather than
    things it checks.

    A member that is not a regular file is not a candidate, and each reader says
    so in its own vocabulary. The tar reader asks `isfile()`, which is false for a
    symlink, a hardlink, a directory, a fifo and a device alike. The zip reader
    cannot: a zip stores a symlink as an ordinary file whose content is the
    target's name, so it asks the unix mode (`_zip_regular`) — without that, an
    archive carrying a symlink named after the program installed the *path it
    pointed at* as the program, which is the exact state this install exists to
    prevent.

    A truncated or mislabelled archive is one diagnostic and not a traceback:
    every library that reads one raises its own error, and `curl` happily writes
    whatever the remote sent.
    """
    try:
        return ARTEFACT_UNPACK[pin["format"]](name, fetched, pin, version, record)
    except IncompleteRecord:
        raise
    except (OSError, EOFError, tarfile.TarError, zipfile.BadZipFile, lzma.LZMAError) as exc:
        raise IncompleteRecord(
            f"{name} {version}: the artefact fetched from {pin['url']} is not a "
            f"{pin['format']} archive this host can unpack: {errors.oneline(str(exc))}"
        ) from None


def _discard(path: Path) -> None:
    """Remove a temporary, and never raise: this runs where an install is failing.

    An exception here would replace the diagnostic that says what actually went
    wrong with an `OSError` about litter, and the exit code with it. A temporary
    that cannot be removed is worth one line and is not worth that.
    """
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        h.error(f"the temporary {path} could not be removed: {exc.strerror}")


def _packaged_apt_disabled() -> bool:
    """No distribution apt timer is enabled.

    The same predicate `_packaged_cleanup_disabled` uses and for the same reason:
    the `.service` names are `static`, so the literal word `disabled` is a
    requirement no real host can satisfy and the phase would report the same
    drift forever. Any answer that is not enabled means the timer will not fire.
    """
    for unit in PACKAGED_APT:
        if h.run("systemctl", "is-enabled", unit).line in ("enabled", "enabled-runtime"):
            return False
    return True


def packages_items(family: str | None = None) -> list[Item]:
    row = packagelist.family(family)
    items = [
        Item(
            f"the {package} package is installed",
            lambda package=package: _installed(package, row),
            lambda package=package: _install_packages([package], row),
        )
        for package in distribution_packages(family)
    ]

    for package in packagelist.absent_names(family):
        items.append(
            Item(
                f"the {package} package is not installed",
                lambda package=package: not _installed(package, row),
                lambda package=package: _remove_packages([package], row),
            )
        )

    if zram.knob(h.read_config(h.config_path())) is not None:
        for package in packagelist.conditional_names(zram.PACKAGE_ROLE, family):
            items.append(
                Item(
                    f"the {package} package is installed, because this host's configuration "
                    f"asks for a zram device",
                    lambda package=package: _installed(package, row),
                    lambda package=package: _install_packages([package], row),
                )
            )

    def artefact_installed(name: str) -> bool:
        """Whether the pinned release is on this host, and it is the pinned one.

        The digest compared is the **program's**, because the artefact is not
        kept: a host that installed the pin holds one file, and the claim
        `--check` makes is about that file. The artefact's own digest is checked
        once, by the install, before anything was unpacked out of it — so this is
        not a weaker check, it is the only one that can still be asked on a host
        that fetched it weeks ago.

        An absent or unfilled record is drift and not an error: `--check` reports
        what a host does not have yet and exits 1, and refusing to answer would
        make the phase's own reporting mode unusable on the host it is for.
        """
        record = _artefact_record(name)
        if not record:
            return False
        try:
            _, pin = _artefact_pin(name, record, hostpath(*artefact_record(name)))
        except IncompleteRecord:
            return False
        binary = _artefact_binary(name)
        if not binary.is_file() or not os.access(binary, os.X_OK):
            return False
        return _digest(binary) == pin["binary_sha256"]

    def install_artefact(name: str) -> None:
        record_path = hostpath(*artefact_record(name))
        record = _artefact_record(name)
        if not record_path.is_file():
            raise IncompleteRecord(
                f"the pinned {name} record is absent: {record_path}, and `soil install` "
                f"seeds it from the template"
            )
        version, pin = _artefact_pin(name, record, record_path)
        binary = _artefact_binary(name)
        binary.parent.mkdir(parents=True, exist_ok=True)
        fetched = binary.parent / f"{name}{ARTEFACT_FETCH_SUFFIX}"
        with lock(name):
            try:
                _fetch_artefact(name, fetched, version, pin)
                if not fetched.is_file():
                    return
                _verify_artefact(name, fetched, version, pin, record_path)
                h.write_bytes(binary,
                              _unpacked_program(name, fetched, pin, version, record_path),
                              0o755)
            finally:
                _discard(fetched)
                _discard(binary.parent / f".{binary.name}.new")

    return [
        *items,
        *(
            [Item(
                "the distribution's own apt timers are disabled, so nothing else "
                "mutates the package index underneath this phase",
                _packaged_apt_disabled,
                lambda: [h.run("systemctl", "disable", "--now", unit) for unit in PACKAGED_APT],
            )]
            if (family == "debian" or (family is None and packagelist.resolve(None)[0] == "debian"))
            else []
        ),
        *[
            Item(f"the pinned {name} is installed, and the SHA256 of the program "
                 f"on the host is the one the record pins",
                 lambda name=name: artefact_installed(name),
                 lambda name=name: install_artefact(name))
            for name in PINNED_ARTEFACTS
        ],
    ]


def _install_packages(packages: Iterable[str], row: dict | None = None) -> None:
    """Install with the family's tool, named in the list and nowhere else.

    One package at a time, because the item that failed is the item that has to
    be reported: a single `apt-get install` of the whole list fails as a unit and
    says which of seven packages was missing only by parsing the distribution's
    prose.

    The index refresh belongs here rather than to the phase: an install is what
    needs it, so a converge with nothing to install pays nothing for it, and two
    installs in one run pay for it once.
    """
    _ensure_index(row)
    for package in packages:
        h.run_or_die(*packagelist.install_argv([package], row), limit=tool.LONG_LIMIT,
                     locked=packagelist.locked(row))


def _remove_packages(packages: Iterable[str], row: dict) -> None:
    """Remove with the family's tool, named in the list and nowhere else.

    One package at a time for the reason `_install_packages` gives, and only one
    the family's own query says is installed: the item holds when the package is
    absent, so converging an absent one would be a command run to change nothing.
    """
    for package in packages:
        if _installed(package, row):
            h.run_or_die(*packagelist.remove_argv([package], row), limit=tool.LONG_LIMIT,
                         locked=packagelist.locked(row))


_INDEX_REFRESHED = False


class IndexUnavailable(Exception):
    """The packages phase's index refresh failed, classified for its catcher.

    A dedicated type and not a bare `GuardenError`, because `soil`'s apply loop
    must catch exactly this and nothing broader: the firewall phase's apply-time
    verification raises a `GuardenError` from an item that is not correctable,
    and that raise is the item's only channel to fail the run. A blanket
    `except GuardenError` around `item.converge()` swallowed it into a green
    exit 0. Carries the same message and code a `GuardenError` would, so the
    catcher's classification is unchanged.
    """

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def _ensure_index(row: dict | None) -> None:
    """Refresh the family's package index once per run, before the first install.

    **The two failures here are different things and carry different codes.** An
    argv the list does not carry is a repository input nobody filled in, and it is
    exit `2`; a refresh that runs and fails is a host that cannot reach its own
    mirror, and it is exit `1` (spec 1.2's dividing line: the list is input, the
    mirror is the host). Getting that backwards would tell an operator to edit a
    file in this repository when the thing to fix is the network.

    It ran as the phase's own step until 2026-10-12, before the phase's items
    were even evaluated: every apply with one unmet item paid a full refresh,
    most of them to change nothing about any package. The once-guard is a process-global
    because a run is a process and a process converges one family; `soil`'s
    apply loop catches both failures from the `converge` that triggered this
    with the same classification the step's old caller used.

    One timing moved with it: an argv-less family is refused when an install
    would run rather than at the phase's start, so a host with nothing to
    install reports green and the list's gap surfaces on the first run that
    needs to resolve a version against it — which is the run the gap is about.
    """
    global _INDEX_REFRESHED
    if _INDEX_REFRESHED:
        return
    argv = packagelist.update_argv(row)
    if not argv:
        raise IndexUnavailable(
            f"the package list at {packagelist.list_path()} carries no update argv for this "
            f"family, and an install is resolved against the distribution's index: an install "
            f"against an index nothing refreshed is a converge that fails on a version the "
            f"mirror has moved past",
            errors.REJECTED_INPUT,
        )
    result = h.run(*argv, limit=tool.LONG_LIMIT, locked=packagelist.locked(row))
    if result.ok:
        _INDEX_REFRESHED = True
        return
    reason = result.err.strip().splitlines()
    raise IndexUnavailable(
        f"the package index could not be refreshed: {argv[0]} {' '.join(argv[1:])}: "
        f"{reason[0] if reason else result.code}, so nothing is installed against it",
        errors.HOST_NOT_AS_ASSUMED,
    )


class IncompleteRecord(Exception):
    """A pinned artefact guarden cannot install because its record is not filled in."""
