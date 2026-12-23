#!/usr/bin/env python3
"""Minimal raw DNS client for VM resolver probes.

usage: tunnel_dns_probe.py [--server ADDR] [--port PORT] \
    --query NAME:TYPE:udp ...

Without --server it uses the first nameserver in /etc/resolv.conf (port 53).

Prints one line per query:
    NAME TYPE TRANSPORT status=STATUS answers=N addresses=ADDR,ADDR
"""

from __future__ import annotations

import argparse
import ipaddress
import random
import socket
import struct
import sys

RCODES = {
    0: "NOERROR",
    1: "FORMERR",
    2: "SERVFAIL",
    3: "NXDOMAIN",
    4: "NOTIMP",
    5: "REFUSED",
}
QTYPES = {"A": 1, "AAAA": 28}


def build_query(name: str, qtype: int, query_id: int) -> bytes:
    labels = name.rstrip(".").split(".")
    encoded = b"".join(bytes([len(label)]) + label.encode("ascii") for label in labels) + b"\x00"
    return (
        struct.pack("!HHHHHH", query_id, 0x0100, 1, 0, 0, 0)
        + encoded
        + struct.pack("!HH", qtype, 1)
    )


def read_name(data: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    pos = offset
    end: int | None = None
    jumps = 0
    while True:
        length = data[pos]
        if length == 0:
            pos += 1
            return ".".join(labels), end if end is not None else pos
        if length & 0xC0 == 0xC0:
            pointer = ((length & 0x3F) << 8) | data[pos + 1]
            if end is None:
                end = pos + 2
            pos = pointer
            jumps += 1
            if jumps > 20:
                raise ValueError("pointer loop")
            continue
        pos += 1
        labels.append(data[pos : pos + length].decode("ascii", "replace"))
        pos += length


def parse_response(data: bytes) -> tuple[str, int, list[str]]:
    if len(data) < 12:
        raise ValueError("short DNS response")
    _query_id, flags, qdcount, ancount, _nscount, _arcount = struct.unpack("!HHHHHH", data[:12])
    offset = 12
    for _ in range(qdcount):
        _name, offset = read_name(data, offset)
        offset += 4
    addresses: list[str] = []
    for _ in range(ancount):
        _name, offset = read_name(data, offset)
        rtype, _rclass, _ttl, rdlength = struct.unpack("!HHIH", data[offset : offset + 10])
        offset += 10
        rdata = data[offset : offset + rdlength]
        offset += rdlength
        if rtype == 1 and len(rdata) == 4:
            addresses.append(str(ipaddress.IPv4Address(rdata)))
        elif rtype == 28 and len(rdata) == 16:
            addresses.append(str(ipaddress.IPv6Address(rdata)))
    return RCODES.get(flags & 0x0F, str(flags & 0x0F)), ancount, addresses


def exchange_udp(server: str, port: int, payload: bytes) -> bytes:
    family = socket.AF_INET6 if ipaddress.ip_address(server).version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(10.0)
        sock.sendto(payload, (server, port))
        response, _address = sock.recvfrom(65535)
        return response


def exchange_tcp(server: str, port: int, payload: bytes) -> bytes:
    family = socket.AF_INET6 if ipaddress.ip_address(server).version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(10.0)
        sock.connect((server, port))
        sock.sendall(struct.pack("!H", len(payload)) + payload)
        header = b""
        while len(header) < 2:
            chunk = sock.recv(2 - len(header))
            if not chunk:
                raise OSError("short TCP length header")
            header += chunk
        length = struct.unpack("!H", header)[0]
        response = b""
        while len(response) < length:
            chunk = sock.recv(length - len(response))
            if not chunk:
                raise OSError("short TCP DNS response")
            response += chunk
        return response


def parse_query(value: str) -> tuple[str, str, str]:
    parts = value.split(":")
    if len(parts) != 3:
        raise ValueError(f"bad query {value!r}; expected NAME:TYPE:udp or NAME:TYPE:tcp")
    name, qtype, transport = parts
    if qtype.upper() not in QTYPES:
        raise ValueError(f"bad query type {qtype!r}")
    if transport.lower() not in ("udp", "tcp"):
        raise ValueError(f"bad transport {transport!r}")
    return name, qtype.upper(), transport.lower()


def resolver_from_resolv_conf(path: str = "/etc/resolv.conf") -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                line = raw.split("#", 1)[0].strip()
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver":
                    address = parts[1]
                    ipaddress.ip_address(address)
                    return address
    except (OSError, ValueError):
        pass
    raise ValueError("no nameserver in /etc/resolv.conf")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--query", action="append", default=[])
    args = parser.parse_args(argv)
    if not args.query:
        sys.stderr.write("error: no --query given\n")
        return 2
    try:
        server = args.server or resolver_from_resolv_conf()
    except ValueError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    port = args.port if args.port is not None else 53
    failed = False
    for spec in args.query:
        name, qtype_name, transport = parse_query(spec)
        query_id = random.randrange(0, 65536)
        query = build_query(name, QTYPES[qtype_name], query_id)
        try:
            if transport == "udp":
                response = exchange_udp(server, port, query)
            else:
                response = exchange_tcp(server, port, query)
            if response[:2] != query[:2]:
                raise ValueError("response id mismatch")
            status, answers, addresses = parse_response(response)
            print(
                f"{name} {qtype_name} {transport} status={status} "
                f"answers={answers} addresses={','.join(addresses)}"
            )
        except Exception as exc:
            print(
                f"{name} {qtype_name} {transport} error={exc}",
                file=sys.stderr,
            )
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
