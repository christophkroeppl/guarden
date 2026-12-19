from __future__ import annotations

import argparse
import ipaddress
import socket
import socketserver
import struct
import sys
import threading
from pathlib import Path

TYPE_A = 1
TYPE_AAAA = 28
CLASS_IN = 1
TTL = 60
RCODE_NOERROR = 0
RCODE_FORMERR = 1
RCODE_SERVFAIL = 2
QR = 0x8000
RD = 0x0100
RA = 0x0080
TC = 0x0200


def _parse_ipv4(value: str) -> bytes | None:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if address.version != 4:
        return None
    return address.packed


def read_hosts(path: Path) -> dict[str, bytes]:
    entries: dict[str, bytes] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return entries
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        packed = _parse_ipv4(parts[0])
        if packed is None:
            continue
        for name in parts[1:]:
            key = name.rstrip(".").lower()
            if key:
                entries[key] = packed
    return entries


class HostsFile:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._stamp: tuple[int, int, int, int] | None = None
        self._loaded = False
        self._entries: dict[str, bytes] = {}

    def lookup(self) -> dict[str, bytes]:
        try:
            info = self.path.stat()
            stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
        except OSError:
            stamp = None
        with self._lock:
            if self._loaded and stamp == self._stamp:
                return self._entries
            entries = read_hosts(self.path) if stamp is not None else {}
            self._stamp = stamp
            self._loaded = True
            self._entries = entries
            return entries


def _read_name(data: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    pos = offset
    end: int | None = None
    jumps = 0
    while True:
        if pos >= len(data):
            raise ValueError("truncated name")
        length = data[pos]
        if length == 0:
            pos += 1
            if end is None:
                end = pos
            return ".".join(labels).rstrip(".").lower(), end
        if length & 0xC0 == 0xC0:
            if pos + 1 >= len(data):
                raise ValueError("truncated pointer")
            pointer = ((length & 0x3F) << 8) | data[pos + 1]
            if pointer >= len(data):
                raise ValueError("pointer out of range")
            if end is None:
                end = pos + 2
            pos = pointer
            jumps += 1
            if jumps > 20:
                raise ValueError("pointer loop")
            continue
        if length & 0xC0:
            raise ValueError("bad label")
        pos += 1
        if pos + length > len(data):
            raise ValueError("truncated label")
        labels.append(data[pos : pos + length].decode("ascii", "replace").lower())
        pos += length


def _header(
    query_id: int,
    request_flags: int,
    rcode: int = RCODE_NOERROR,
    questions: int = 1,
    answers: int = 0,
) -> bytes:
    flags = QR | (request_flags & 0x7800) | (request_flags & RD) | RA | (rcode & 0x0F)
    return struct.pack("!HHHHHH", query_id, flags, questions, answers, 0, 0)


def _error_response(query_id: int, request_flags: int, rcode: int) -> bytes:
    return _header(query_id, request_flags, rcode=rcode, questions=0)


def _nodata_response(query_id: int, request_flags: int, question: bytes) -> bytes:
    return _header(query_id, request_flags) + question


def _a_response(query_id: int, request_flags: int, question: bytes, packed: bytes) -> bytes:
    answer = b"\xc0\x0c" + struct.pack("!HHIH", TYPE_A, CLASS_IN, TTL, len(packed)) + packed
    return _header(query_id, request_flags, answers=1) + question + answer


def _parse_host_port(value: str, default_port: int = 53) -> tuple[str, int]:
    text = value.strip()
    if text.startswith("["):
        host, separator, rest = text[1:].partition("]")
        if not separator:
            raise ValueError(f"bad upstream {value!r}")
        if rest.startswith(":"):
            return host, int(rest[1:])
        if rest:
            raise ValueError(f"bad upstream {value!r}")
        return host, default_port
    try:
        ipaddress.ip_address(text)
        return text, default_port
    except ValueError:
        pass
    host, separator, port = text.rpartition(":")
    if not separator or not host:
        raise ValueError(f"bad upstream {value!r}")
    ipaddress.ip_address(host)
    return host, int(port)


def read_resolvers(path: Path = Path("/etc/resolv.conf")) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2 or parts[0] != "nameserver":
            continue
        try:
            address, port = _parse_host_port(parts[1])
            ipaddress.ip_address(address)
        except (ValueError, OSError):
            continue
        item = (address, port)
        if item not in out:
            out.append(item)
    return out


def _family(address: str) -> socket.AddressFamily:
    return socket.AF_INET6 if ipaddress.ip_address(address).version == 6 else socket.AF_INET


def _read_exact(stream: socket.socket, length: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < length:
        chunk = stream.recv(length - len(chunks))
        if not chunk:
            return b""
        chunks.extend(chunk)
    return bytes(chunks)


class Responder:
    def __init__(
        self,
        hosts: Path,
        upstreams: list[tuple[str, int]] | None = None,
        resolv_conf: Path = Path("/etc/resolv.conf"),
    ) -> None:
        self.hosts = HostsFile(hosts)
        self._configured_upstreams = list(upstreams or [])
        self._resolv_conf = resolv_conf
        self._resolv_lock = threading.Lock()
        self._resolv_stamp: tuple[int, int, int, int] | None = None
        self._resolv_loaded = False
        self._resolv_upstreams: list[tuple[str, int]] = []

    def _upstreams(self) -> list[tuple[str, int]]:
        if self._configured_upstreams:
            return self._configured_upstreams
        try:
            info = self._resolv_conf.stat()
            stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
        except OSError:
            stamp = None
        with self._resolv_lock:
            if not self._resolv_loaded or stamp != self._resolv_stamp:
                self._resolv_upstreams = read_resolvers(self._resolv_conf) if stamp else []
                self._resolv_stamp = stamp
                self._resolv_loaded = True
            return list(self._resolv_upstreams)

    def _forward_udp(self, query: bytes, address: str, port: int) -> bytes | None:
        family = _family(address)
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.settimeout(2.0)
            sock.connect((address, port))
            sock.send(query)
            response = sock.recv(65535)
        if len(response) < 12 or response[:2] != query[:2]:
            return None
        return response

    def _forward_tcp(self, query: bytes, address: str, port: int) -> bytes | None:
        family = _family(address)
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(2.0)
            sock.connect((address, port))
            sock.sendall(struct.pack("!H", len(query)) + query)
            length_bytes = _read_exact(sock, 2)
            if len(length_bytes) != 2:
                return None
            length = struct.unpack("!H", length_bytes)[0]
            response = _read_exact(sock, length)
        if len(response) < 12 or response[:2] != query[:2]:
            return None
        return response

    def _forward(self, query: bytes, tcp: bool) -> bytes | None:
        transports = (
            (self._forward_tcp, self._forward_udp)
            if tcp
            else (self._forward_udp, self._forward_tcp)
        )
        for address, port in self._upstreams():
            for transport in transports:
                try:
                    response = transport(query, address, port)
                except (OSError, ValueError):
                    response = None
                if response is None:
                    continue
                if not tcp and len(response) >= 4:
                    flags = struct.unpack("!H", response[2:4])[0]
                    if flags & TC:
                        try:
                            retried = self._forward_tcp(query, address, port)
                        except (OSError, ValueError):
                            retried = None
                        if retried is not None:
                            return retried
                return response
        return None

    def answer(self, query: bytes, tcp: bool = False) -> bytes | None:
        if len(query) < 12:
            return None
        query_id, flags, qdcount, _ancount, _nscount, _arcount = struct.unpack(
            "!HHHHHH", query[:12]
        )
        if qdcount != 1 or flags & QR:
            return _error_response(query_id, flags, RCODE_FORMERR)
        try:
            qname, question_end = _read_name(query, 12)
            if question_end + 4 > len(query):
                raise ValueError("truncated question")
            qtype, qclass = struct.unpack("!HH", query[question_end : question_end + 4])
        except ValueError:
            return _error_response(query_id, flags, RCODE_FORMERR)
        question = query[12 : question_end + 4]
        known = self.hosts.lookup()
        if qclass == CLASS_IN and qname in known:
            if qtype == TYPE_A:
                return _a_response(query_id, flags, question, known[qname])
            if qtype == TYPE_AAAA:
                return _nodata_response(query_id, flags, question)
        forwarded = self._forward(query, tcp)
        if forwarded is not None:
            return forwarded
        return _header(query_id, flags, rcode=RCODE_SERVFAIL) + question


class _UDPServer(socketserver.ThreadingMixIn, socketserver.UDPServer):
    daemon_threads = True
    allow_reuse_address = True
    max_packet_size = 65535


class _TCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


class _UDPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        data, sock = self.request
        response = self.server.responder.answer(data, tcp=False)
        if response is not None:
            sock.sendto(response, self.client_address)


class _TCPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(10.0)
        while True:
            header = _read_exact(self.request, 2)
            if len(header) != 2:
                return
            length = struct.unpack("!H", header)[0]
            if length == 0:
                return
            query = _read_exact(self.request, length)
            if len(query) != length:
                return
            response = self.server.responder.answer(query, tcp=True)
            if response is None:
                return
            self.request.sendall(struct.pack("!H", len(response)) + response)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tunnel-dns")
    parser.add_argument("--hosts", default="/var/lib/guarden/tunnel/hosts")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5353)
    parser.add_argument("--upstream", action="append", default=[])
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        upstreams = [_parse_host_port(value) for value in args.upstream]
        ipaddress.ip_address(args.bind)
    except ValueError as exc:
        sys.stderr.write(f"tunnel-dns: {exc}\n")
        return 2
    responder = Responder(Path(args.hosts), upstreams)
    family = socket.AF_INET6 if ipaddress.ip_address(args.bind).version == 6 else socket.AF_INET
    udp_class = type("_BoundUDPServer", (_UDPServer,), {"address_family": family})
    tcp_class = type("_BoundTCPServer", (_TCPServer,), {"address_family": family})
    udp = udp_class((args.bind, args.port), _UDPHandler)
    tcp = tcp_class((args.bind, args.port), _TCPHandler)
    udp.responder = responder
    tcp.responder = responder
    thread = threading.Thread(target=udp.serve_forever, daemon=True)
    thread.start()
    sys.stderr.write(f"tunnel-dns listening on {args.bind}:{args.port} hosts={args.hosts}\n")
    sys.stderr.flush()
    try:
        tcp.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        tcp.server_close()
        udp.shutdown()
        udp.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
