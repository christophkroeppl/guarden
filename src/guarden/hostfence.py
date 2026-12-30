"""The fenced host `/etc/hosts` block: its format, its write and the raw DNS probes that
say whether the resolver serves it."""

from __future__ import annotations

import ipaddress
import os
import random
import re
import shutil
import socket
import stat
import struct
import sys
import time
from pathlib import Path

from guarden import conf, errors, paths, tool
from guarden import config as config_mod

FENCE_BEGIN = "# BEGIN guarden cloudflared (managed — do not edit)"
FENCE_END = "# END guarden cloudflared"
BEGIN_BYTES = FENCE_BEGIN.encode("utf-8")
END_BYTES = FENCE_END.encode("utf-8")

STUB_RESOLVER = "127.0.0.53"
HOSTS_VERIFY_TIMEOUT = 6.0
HOSTS_VERIFY_POLL = 0.25

_DNS_HOST_RE = re.compile(
    r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\Z"
)
_RCODES = {
    0: "NOERROR",
    1: "FORMERR",
    2: "SERVFAIL",
    3: "NXDOMAIN",
    4: "NOTIMP",
    5: "REFUSED",
}


class HostsError(ValueError):
    @property
    def message(self) -> str:
        return str(self)


def _clean_line(raw: bytes) -> bytes:
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    if raw.endswith(b"\r"):
        raw = raw[:-1]
    return raw


def _validate_alias(alias: str) -> str:
    try:
        ipaddress.ip_address(alias)
    except ValueError:
        raise HostsError(f"the address {alias!r} is not an IP address") from None
    return alias


def _validate_hostname(hostname: str) -> str:
    if not hostname or len(hostname) > 253 or not _DNS_HOST_RE.fullmatch(hostname):
        raise HostsError(f"{hostname!r} is not a valid hostname")
    for char in hostname:
        if ord(char) < 0x21 or char in "#\r\n\t":
            raise HostsError(f"{hostname!r} contains whitespace, a comment or a control character")
    return hostname.lower()


def _validate_entry(alias: str, hostname: str) -> tuple[str, str]:
    return _validate_alias(alias), _validate_hostname(hostname)


def valid_hostname(hostname: str) -> bool:
    try:
        _validate_hostname(hostname)
    except HostsError:
        return False
    return True


def _lines(data: bytes) -> list[tuple[int, int, bytes]]:
    out: list[tuple[int, int, bytes]] = []
    start = 0
    while start < len(data):
        newline = data.find(b"\n", start)
        end = len(data) if newline == -1 else newline + 1
        out.append((start, end, data[start:end]))
        start = end
    return out


_UNICODE_SEPARATORS = frozenset({0x85, 0x2028, 0x2029})


def _reject_separators(text: str, number: int) -> None:
    for char in text:
        code = ord(char)
        if (
            code < 0x20
            or 0x7F <= code <= 0x9F
            or code in _UNICODE_SEPARATORS
        ):
            raise HostsError(
                f"line {number} contains the control or separator character U+{code:04X}"
            )


def parse_canonical(data: bytes, expected_alias: str | None = None) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    alias_checked = False
    parts = data.split(b"\n")
    for index, raw in enumerate(parts):
        number = index + 1
        terminated = index < len(parts) - 1
        if terminated and raw.endswith(b"\r"):
            raw = raw[:-1]
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HostsError(f"line {number} is not valid UTF-8: {exc}") from None
        _reject_separators(line, number)
        line = line.strip(" ")
        if not line:
            continue
        if line.startswith("#"):
            continue
        if any(ord(char) < 0x20 or ord(char) > 0x7E for char in line):
            raise HostsError(f"line {number} contains a non-ASCII or control character")
        fields = [field for field in line.split(" ") if field]
        if len(fields) != 2:
            raise HostsError(
                f"line {number} is not `<alias> <hostname>`: {line!r}"
            )
        alias, hostname = fields
        alias = _validate_alias(alias)
        if expected_alias is not None:
            if not alias_checked:
                _validate_alias(expected_alias)
                alias_checked = True
            if alias != expected_alias:
                raise HostsError(
                    f"line {number} maps {hostname!r} to {alias!r}, which is not the configured "
                    f"[ingress] alias {expected_alias!r}"
                )
        hostname = _validate_hostname(hostname)
        if hostname in seen:
            continue
        seen.add(hostname)
        entries.append((alias, hostname))
    return entries


def _find_fence(data: bytes):
    begins: list[tuple[int, int]] = []
    ends: list[tuple[int, int]] = []
    for start, end, raw in _lines(data):
        content = _clean_line(raw)
        if BEGIN_BYTES in content or END_BYTES in content:
            if content == BEGIN_BYTES:
                begins.append((start, end))
            elif content == END_BYTES:
                ends.append((start, end))
            else:
                raise HostsError("a guarden cloudflared fence marker is not alone on its line")
    if not begins and not ends:
        return None
    if ends and not begins:
        raise HostsError("the END guarden cloudflared marker appears without a BEGIN marker")
    if begins and not ends:
        raise HostsError("the BEGIN guarden cloudflared marker is unclosed")
    if len(begins) > 1 or len(ends) > 1:
        raise HostsError("there is more than one guarden cloudflared fence block")
    begin_start, begin_end = begins[0]
    end_start, end_end = ends[0]
    if end_start < begin_start:
        raise HostsError("the END guarden cloudflared marker appears before the BEGIN marker")
    entries: list[tuple[str, str]] = []
    for _start, _end, raw in _lines(data[begin_end:end_start]):
        content = _clean_line(raw).decode("utf-8", errors="replace").strip()
        if not content or content.startswith("#"):
            raise HostsError("the guarden cloudflared fence contains a line that is not an entry")
        fields = content.split()
        if len(fields) != 2:
            raise HostsError(
                f"the guarden cloudflared fence contains a malformed line: {content!r}"
            )
        entries.append(_validate_entry(fields[0], fields[1]))
    return begin_start, end_end, tuple(entries)


def parse_fence(data: bytes) -> list[tuple[str, str]] | None:
    fence = _find_fence(data)
    if fence is None:
        return None
    return list(fence[2])


def _newline_style(data: bytes) -> bytes:
    if not data:
        return b"\n"
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n") - crlf
    if crlf and not lf:
        return b"\r\n"
    return b"\n"


def _block(entries: list[tuple[str, str]], newline: bytes) -> bytes:
    parts = [BEGIN_BYTES, newline]
    for alias, hostname in entries:
        parts.append(f"{alias} {hostname}\n".encode().replace(b"\n", newline))
    parts.append(END_BYTES)
    parts.append(newline)
    return b"".join(parts)


def merge_hosts(data: bytes, entries: list[tuple[str, str]]) -> bytes:
    validated = [_validate_entry(alias, hostname) for alias, hostname in entries]
    fence = _find_fence(data)
    if not validated:
        if fence is None:
            return data
        return data[: fence[0]] + data[fence[1] :]
    newline = _newline_style(data)
    block = _block(validated, newline)
    if fence is not None:
        return data[: fence[0]] + block + data[fence[1] :]
    if not data or data.endswith(b"\n"):
        return data + block
    return block + data


def fence_matches(data: bytes, entries: list[tuple[str, str]]) -> bool:
    held = parse_fence(data) or []
    expected = [(_validate_alias(alias), _validate_hostname(host)) for alias, host in entries]
    return held == expected


def outside_hostnames(data: bytes) -> set[str]:
    fence = _find_fence(data)
    outside = data if fence is None else data[: fence[0]] + data[fence[1] :]
    names: set[str] = set()
    for raw in outside.splitlines():
        text = raw.decode("utf-8", errors="replace")
        line = text.split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) < 2:
            continue
        try:
            ipaddress.ip_address(fields[0])
        except ValueError:
            continue
        for name in fields[1:]:
            key = name.rstrip(".").lower()
            if key:
                names.add(key)
    return names


def _read_name(data: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    pos = offset
    end: int | None = None
    jumps = 0
    while True:
        if pos >= len(data):
            raise ValueError("truncated DNS name")
        length = data[pos]
        if length == 0:
            pos += 1
            return ".".join(labels).lower(), end if end is not None else pos
        if length & 0xC0 == 0xC0:
            if pos + 1 >= len(data):
                raise ValueError("truncated DNS pointer")
            pointer = ((length & 0x3F) << 8) | data[pos + 1]
            if pointer >= len(data):
                raise ValueError("DNS pointer out of range")
            if end is None:
                end = pos + 2
            pos = pointer
            jumps += 1
            if jumps > 20:
                raise ValueError("DNS pointer loop")
            continue
        if length & 0xC0:
            raise ValueError("bad DNS label")
        pos += 1
        if pos + length > len(data):
            raise ValueError("truncated DNS label")
        labels.append(data[pos : pos + length].decode("ascii", "replace"))
        pos += length


def _build_query(name: str, query_id: int) -> bytes:
    labels = [label for label in name.rstrip(".").split(".") if label]
    encoded = b"".join(bytes([len(label)]) + label.encode("ascii") for label in labels) + b"\x00"
    return (
        struct.pack("!HHHHHH", query_id, 0x0100, 1, 0, 0, 0)
        + encoded
        + struct.pack("!HH", 1, 1)
    )


def _parse_response(data: bytes, query_id: int) -> tuple[str, list[str]]:
    if len(data) < 12:
        raise HostsError("raw DNS response is shorter than a header")
    answer_id, flags, qdcount, ancount, _nscount, _arcount = struct.unpack("!HHHHHH", data[:12])
    if answer_id != query_id:
        raise HostsError("raw DNS response id does not match the query")
    if not flags & 0x8000:
        raise HostsError("raw DNS response is not a response")
    offset = 12
    for _ in range(qdcount):
        _name, offset = _read_name(data, offset)
        offset += 4
    addresses: list[str] = []
    for _ in range(ancount):
        _name, offset = _read_name(data, offset)
        if offset + 10 > len(data):
            raise HostsError("truncated DNS answer header")
        rtype, _rclass, _ttl, rdlength = struct.unpack("!HHIH", data[offset : offset + 10])
        offset += 10
        if offset + rdlength > len(data):
            raise HostsError("truncated DNS answer data")
        rdata = data[offset : offset + rdlength]
        offset += rdlength
        if rtype == 1 and len(rdata) == 4:
            addresses.append(str(ipaddress.IPv4Address(rdata)))
        elif rtype == 28 and len(rdata) == 16:
            addresses.append(str(ipaddress.IPv6Address(rdata)))
    return _RCODES.get(flags & 0x0F, str(flags & 0x0F)), addresses


def _udp_exchange(server: str, port: int, payload: bytes, timeout: float) -> bytes:
    family = socket.AF_INET6 if ipaddress.ip_address(server).version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(payload, (server, port))
        response, _address = sock.recvfrom(65535)
        return response


def _tcp_exchange(server: str, port: int, payload: bytes, timeout: float) -> bytes:
    family = socket.AF_INET6 if ipaddress.ip_address(server).version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect((server, port))
        sock.sendall(struct.pack("!H", len(payload)) + payload)
        header = b""
        while len(header) < 2:
            chunk = sock.recv(2 - len(header))
            if not chunk:
                raise OSError("short TCP DNS length")
            header += chunk
        length = struct.unpack("!H", header)[0]
        response = b""
        while len(response) < length:
            chunk = sock.recv(length - len(response))
            if not chunk:
                raise OSError("short TCP DNS response")
            response += chunk
        return response


def query_a(
    name: str,
    transport: str,
    server: str = STUB_RESOLVER,
    port: int = 53,
    timeout: float = 2.0,
) -> tuple[str, list[str]]:
    query_id = random.randrange(0, 65536)
    query = _build_query(name, query_id)
    try:
        if transport == "udp":
            response = _udp_exchange(server, port, query, timeout)
        elif transport == "tcp":
            response = _tcp_exchange(server, port, query, timeout)
        else:
            raise HostsError(f"unknown DNS transport {transport!r}")
        return _parse_response(response, query_id)
    except HostsError:
        raise
    except (OSError, ValueError) as exc:
        raise HostsError(
            f"raw DNS {transport} query for {name!r} at {server}:{port} failed: {exc}"
        ) from None


def probe_name(
    name: str,
    expected: str | None = None,
    server: str = STUB_RESOLVER,
    port: int = 53,
    timeout: float = 1.5,
) -> None:
    for transport in ("udp", "tcp"):
        status, addresses = query_a(name, transport, server, port, timeout)
        if status != "NOERROR":
            raise HostsError(
                f"raw DNS {transport} query for {name!r} at {server}:{port} returned {status}"
            )
        if expected is None:
            if not addresses:
                raise HostsError(
                    f"raw DNS {transport} query for {name!r} at {server}:{port} returned no "
                    f"addresses"
                )
        elif expected not in addresses:
            raise HostsError(
                f"raw DNS {transport} query for {name!r} at {server}:{port} returned "
                f"{', '.join(addresses) or 'no addresses'}, not {expected!r}"
            )


def _first_nameserver() -> str | None:
    try:
        text = paths.RESOLV_CONF.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if not fields or fields[0] != "nameserver":
            continue
        return fields[1] if len(fields) >= 2 else ""
    return None


def _flush_resolver_cache() -> None:
    if shutil.which("resolvectl") is None:
        sys.stderr.write(
            errors.warn(
                "resolvectl is not available, so systemd-resolved's cache was not flushed; "
                "systemd-resolved re-reads /etc/hosts within about 2 s"
            )
            + "\n"
        )
        return
    result = tool.call(["resolvectl", "flush-caches"])
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        sys.stderr.write(
            errors.warn(
                f"resolvectl flush-caches exited {result.returncode}: {detail}; "
                f"systemd-resolved re-reads /etc/hosts within about 2 s"
            )
            + "\n"
        )


def _read_hosts_file(path: Path) -> tuple[bool, bytes, int, tuple[int, int]]:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False, b"", 0o644, (0, 0)
    except OSError as exc:
        raise errors.GuardenError(
            f"{path} could not be inspected: {exc.strerror or exc}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise errors.GuardenError(
            f"{path} is a symlink, so the root-managed /etc/hosts fence will not write it",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if not stat.S_ISREG(info.st_mode):
        raise errors.GuardenError(
            f"{path} is not a regular file, so the root-managed /etc/hosts fence will not "
            f"write it",
            errors.HOST_NOT_AS_ASSUMED,
        )
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise errors.GuardenError(
            f"{path} could not be opened: {exc.strerror or exc}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    try:
        with os.fdopen(fd, "rb") as stream:
            data = stream.read()
    except OSError as exc:
        raise errors.GuardenError(
            f"{path} could not be read: {exc.strerror or exc}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    return True, data, stat.S_IMODE(info.st_mode), (info.st_uid, info.st_gid)


def _known_hosts_candidates(original: bytes) -> list[str]:
    names = outside_hostnames(original)
    try:
        fence = parse_fence(original) or []
    except HostsError:
        fence = []
    for _, host in fence:
        names.add(host)
    hostname = socket.gethostname().rstrip(".").lower()
    candidates: list[str] = []
    if hostname and hostname in names:
        candidates.append(hostname)
    if "localhost" in names:
        candidates.append("localhost")
    for name in sorted(names):
        if name not in candidates:
            candidates.append(name)
    return [name for name in candidates if valid_hostname(name)]


def _precondition_resolver(original: bytes, target: Path) -> None:
    first = _first_nameserver()
    if first != STUB_RESOLVER:
        seen = f"the first nameserver is {first!r}" if first else "there is no nameserver"
        raise errors.GuardenError(
            f"{paths.RESOLV_CONF} does not name the systemd-resolved stub {STUB_RESOLVER} as "
            f"its first nameserver ({seen}); {target} was left unchanged",
            errors.HOST_NOT_AS_ASSUMED,
        )
    candidates = _known_hosts_candidates(original)
    if not candidates:
        return
    candidate = candidates[0]
    try:
        probe_name(candidate)
    except HostsError as failure:
        raise errors.GuardenError(
            f"the systemd-resolved stub at {STUB_RESOLVER}:53 did not answer raw DNS UDP and "
            f"TCP for the hosts file name {candidate!r} ({failure.message}); "
            f"{target} was left unchanged",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None


def _verify_active_fence(hostname: str, alias: str) -> None:
    deadline = time.monotonic() + HOSTS_VERIFY_TIMEOUT
    last = ""
    while True:
        try:
            probe_name(hostname, expected=alias)
            return
        except HostsError as failure:
            last = failure.message
        if time.monotonic() >= deadline:
            raise errors.GuardenError(
                f"the systemd-resolved stub at {STUB_RESOLVER}:53 did not return {alias!r} "
                f"for the managed hostname {hostname!r} over raw UDP and TCP ({last})",
                errors.HOST_NOT_AS_ASSUMED,
            )
        time.sleep(HOSTS_VERIFY_POLL)


def sync() -> None:
    """Write the fence in `/etc/hosts` from the list `roots` generated, or leave the file as
    it was."""
    try:
        with conf.lock("hosts"):
            _sync_locked()
    except errors.GuardenError:
        raise
    except OSError as exc:
        detail = exc.strerror or str(exc)
        raise errors.GuardenError(
            f"the /etc/hosts fence sync failed: {detail}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None


def _reject_reserved_managed_hostname(hostname: str, canonical: Path) -> None:
    local = socket.gethostname().rstrip(".").lower()
    reserved = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
    if local:
        reserved.add(local)
        if "." in local:
            reserved.add(local.split(".", 1)[0])
    if hostname in reserved or hostname.endswith(".localhost"):
        raise errors.GuardenError(
            f"{canonical}: managed hostname {hostname!r} is host-local or reserved and cannot "
            f"be written to {paths.HOSTS}; {paths.HOSTS} was left unchanged",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _sync_locked() -> None:
    config = config_mod.load()
    canonical = paths.TUNNEL_HOSTS
    try:
        canonical_bytes = canonical.read_bytes()
    except FileNotFoundError:
        entries: list[tuple[str, str]] = []
    except OSError as exc:
        raise errors.GuardenError(
            f"{canonical} could not be read: {exc.strerror or exc}; "
            f"{paths.HOSTS} was left unchanged",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    else:
        try:
            entries = parse_canonical(canonical_bytes, config.alias)
        except HostsError as failure:
            raise errors.GuardenError(
                f"{canonical}: {failure.message}; {paths.HOSTS} was left unchanged",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
        for _alias, hostname in entries:
            _reject_reserved_managed_hostname(hostname, canonical)
    target = paths.HOSTS
    existed, original, mode, owner = _read_hosts_file(target)
    try:
        desired = merge_hosts(original, entries)
    except HostsError as failure:
        raise errors.GuardenError(
            f"{target}: {failure.message}; {target} was left unchanged",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    active = bool(entries)
    if active:
        _precondition_resolver(original, target)
    changed = desired != original
    if changed or not existed:
        try:
            conf.write_file(
                target,
                desired,
                mode if existed else 0o644,
                owner if existed else (0, 0),
            )
        except OSError as exc:
            raise errors.GuardenError(
                f"{target} could not be written: {exc.strerror or exc}",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
    if changed:
        _flush_resolver_cache()
    if active:
        try:
            _verify_active_fence(entries[0][1], config.alias)
        except errors.GuardenError as failure:
            restore_note = f"; {target} was left unchanged"
            if changed or not existed:
                try:
                    if existed:
                        conf.write_file(target, original, mode, owner)
                    else:
                        target.unlink(missing_ok=True)
                except Exception as restore_failure:  # noqa: BLE001
                    detail = getattr(restore_failure, "strerror", None) or str(restore_failure)
                    raise errors.GuardenError(
                        f"{failure.message}; restoring the previous {target} failed: "
                        f"{detail}",
                        errors.HOST_NOT_AS_ASSUMED,
                    ) from None
                restore_note = f"; restored the previous {target}"
                try:
                    _flush_resolver_cache()
                except Exception as flush_failure:  # noqa: BLE001
                    detail = getattr(flush_failure, "strerror", None) or str(flush_failure)
                    sys.stderr.write(
                        errors.warn(
                            f"the previous {target} was restored, but flushing the resolver "
                            f"cache failed: {detail}"
                        )
                        + "\n"
                    )
            raise errors.GuardenError(
                f"{failure.message}{restore_note}",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
    outside = outside_hostnames(original)
    for _, hostname in entries:
        if hostname in outside:
            sys.stderr.write(
                errors.warn(
                    f"operator entry outside the guarden /etc/hosts fence also maps "
                    f"{hostname!r}; it is left untouched and systemd-resolved may return "
                    f"both addresses"
                )
                + "\n"
            )
