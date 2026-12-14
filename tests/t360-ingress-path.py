#!/usr/bin/env python3
r"""Preview ingress, read back the way `cloudflared` and Traefik read it.

A preview instance is reached on the service's own route host with the ref as a
path prefix. The tunnel therefore carries one row per preview host, all dialling
the edge (Traefik), and never an instance publication. The path boundary is
Traefik's rule, so it is checked in the edge file: `Path(/<ref>)` or
`PathPrefix(/<ref>/)`, never a bare prefix that would also match `/<ref>other`.

Run by tests/t360-ingress-path.sh with the tunnel config, the edge file and the
edge's cloudflared publication.
"""

from __future__ import annotations

import sys

import yaml

FAILURES: list[str] = []


def check(condition: bool, what: str) -> None:
    if not condition:
        FAILURES.append(what)


def main() -> int:
    if len(sys.argv) != 4:
        sys.stderr.write(
            "usage: t360-ingress-path.py TUNNEL-CONFIG EDGE-FILE EDGE-PUBLICATION\n"
        )
        return 2
    with open(sys.argv[1], encoding="utf-8") as handle:
        tunnel = yaml.safe_load(handle)
    if not isinstance(tunnel, dict) or "ingress" not in tunnel:
        sys.stderr.write("error: the tunnel config is not a document with an ingress list\n")
        return 1
    edge_target = f"http://10.0.2.2:{sys.argv[3]}"
    hosts = {
        "dot.tunnel.example.net",
        "abc.tunnel.example.net",
        "fx.tunnel.example.net",
    }
    rows = {
        str(rule.get("hostname")): rule
        for rule in tunnel["ingress"]
        if isinstance(rule, dict) and rule.get("hostname") in hosts
    }
    check(len(rows) == 3, f"expected one ingress row per preview host, got {sorted(rows)}")
    for hostname, rule in rows.items():
        check(
            str(rule.get("service")) == edge_target,
            f"{hostname} dials {rule.get('service')!r}, not Traefik at {edge_target!r}",
        )
        check(
            "path" not in rule,
            f"{hostname} still carries a path; the ref boundary belongs to Traefik",
        )

    with open(sys.argv[2], encoding="utf-8") as handle:
        edge = yaml.safe_load(handle)
    routers = (edge or {}).get("http", {}).get("routers", {})
    rules = [str(router.get("rule", "")) for router in routers.values()]
    for ref in (".", "abc", "feature-x"):
        matching = [rule for rule in rules if f"Path(`/{ref}`)" in rule]
        check(len(matching) >= 1, f"no router carries Path(`/{ref}`): {matching}")
        for rule in matching:
            check(
                f"PathPrefix(`/{ref}/`)" in rule,
                f"the rule for {ref!r} has no /-boundary: {rule!r}",
            )
            check(
                "Host(`" in rule,
                f"the rule for {ref!r} has no Host matcher: {rule!r}",
            )
    hosts_in_rules = set()
    for rule in rules:
        if "Host(`" in rule:
            hosts_in_rules.add(rule.split("Host(`", 1)[1].split("`)", 1)[0])
    check(
        len(hosts_in_rules) == 3,
        f"preview routers do not have one host each: {sorted(hosts_in_rules)}",
    )

    for failure in FAILURES:
        sys.stderr.write(f"error: {failure}\n")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
