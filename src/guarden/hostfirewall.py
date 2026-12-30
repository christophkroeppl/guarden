"""The firewall phase: guarden's own ferm files, the unit that loads them, the edge posture."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from guarden import (
    conf,
    config,
    errors,
    exposure,
    modules,
    overrides,
    packagelist,
    paths,
    registry,
    users,
)
from guarden import firewall as firewall_mod
from guarden import hosttool as h
from guarden.hosttool import PROGRAM_GROUP, SYSTEMD_DIR, Item, hostpath

FIREWALL_DIR = ("etc", "guarden", "firewall")


def _template_item(what: str, path: Path, name: str, mode: int = 0o640) -> Item:
    def content() -> str:
        return h.template(name)

    return Item(
        what,
        lambda: path.is_file() and path.read_text(encoding="utf-8") == content(),
        lambda: h.write_file(path, content(), mode),
    )


FRAMEWORK_CHAIN = "guarden-in"

SSH_CHAIN = "guarden-ssh"

_VARIANT_MARKERS = {"legacy": "(legacy)", "nft": "(nf_tables)"}


def _host_variant(family: str | None = None) -> str:
    """Which variant the host's own iptables is, or its raw version line."""
    result = h.run(*packagelist.variant_argv("report", family))
    if not result.ok:
        return ""
    reported = result.line.lower()
    for variant_name, marker in _VARIANT_MARKERS.items():
        if marker in reported:
            return variant_name
    return result.line


def _variant_selected(family: str | None = None) -> bool:
    return _host_variant(family) == packagelist.variant_name(family)


def _select_variant(family: str | None = None) -> None:
    """Point the host's own iptables at the variant the list states.

    Necessary but NOT sufficient, which is the whole of this note's finding: ferm
    2.7 does not use the alternatives system. `find_tool` in the ferm binary
       matches `^(.*tables)(.*)$` and prefers `$1-legacy$2` across `/usr/sbin`,
       `/sbin` and `$PATH`, so the list states the variant ferm WRITES rather than
       the one an operator is used to. `_rendered_rules_readable` is what proves the
       two agree.
    """
    argv = packagelist.variant_argv("set", family)
    if not argv:
        h.error("the package list states no argv that selects the iptables variant, so "
                "nothing was selected")
        return
    result = h.run(*argv)
    if result.ok:
        return
    reason = result.err.strip().splitlines()
    h.error(f"{argv[0]} {' '.join(argv[1:])}: "
            f"{reason[0] if reason else result.code}, so this host still names an iptables "
            f"variant guarden did not choose")


def _rendered_rules_readable() -> bool:
    """Whether `iptables` names guarden's own chain on this host.

    Asked of the rules and never of the alternatives: alternatives records which
    variant `/usr/sbin/iptables` NAMES, ferm decides which one it WRITES, and
    only this answers "where is the firewall".

    An absent chain is not claimed as a mismatch — the unit may simply never have
    run — so this holds only on a positive answer and the unit item reports the
    rest.
    """
    return h.run("iptables", "-S", "guarden-in").ok


def _firewall_applied() -> bool:
    """The unit is holding the box AND the chain is readable. One item, both halves.

    An `active (exited)` unit over an absent chain is a converge that reported
    success and stopped nothing. The unit is asked first because the chain cannot
    exist without it, so a stopped unit reads as "nothing to judge" rather than
    as a mismatch.
    """
    if h.run("systemctl", "is-active", "guarden-firewall.service").line != "active":
        return False
    return _rendered_rules_readable()


def _ssh_conf_path() -> Path:
    return hostpath(*FIREWALL_DIR, "00-ssh.conf")


def _ssh_conf_exists() -> bool:
    """Check that 00-ssh.conf exists, is mode 0600, and owned root:root."""
    path = _ssh_conf_path()
    if not path.is_file():
        return False
    try:
        stat = path.stat()
        if (stat.st_mode & 0o777) != 0o600:
            return False
        if stat.st_uid != 0 or stat.st_gid != 0:
            return False
    except OSError:
        return False
    return True


def _seed_ssh_conf() -> None:
    """Seed 00-ssh.conf only on first-ever apply. Never recreate if deleted later."""
    path = _ssh_conf_path()
    if path.is_file():
        return

    framework_path = hostpath(*FIREWALL_DIR, "10-framework.conf")
    if framework_path.is_file():
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o750)
    except OSError:
        pass
    try:
        shutil.chown(path.parent, group=PROGRAM_GROUP)
    except (OSError, LookupError):
        pass
    conf.write_file(path, _ssh_conf(), 0o600, (0, 0))


def _verify_ssh_accept_position() -> bool:
    """
    Verify at apply time that:
    1. 00-ssh.conf exists, mode 0600, owned root:root
    2. The first rule of INPUT after conntrack+lo is 'jump guarden-ssh'
    3. The first rule of guarden-ssh is 'proto tcp dport XXXX jump ACCEPT;' (any port)

    This is the whole point: do not trust position, verify it as root at apply time.
    A missing, mis-owned, or reordered file must fail loudly.
    """
    if not _ssh_conf_exists():
        return False

    path = _ssh_conf_path()
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return False

    lines = content.splitlines()
    in_ssh_chain = False
    first_rule_in_ssh_chain = None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("chain guarden-ssh {"):
            in_ssh_chain = True
            continue
        if in_ssh_chain:
            if stripped == "}":
                break
            if stripped and not stripped.startswith("#"):
                first_rule_in_ssh_chain = stripped
                break

    if (
        not first_rule_in_ssh_chain
        or not first_rule_in_ssh_chain.startswith("proto tcp dport ")
        or not first_rule_in_ssh_chain.endswith(" jump ACCEPT;")
    ):
        return False

    framework_path = hostpath(*FIREWALL_DIR, "10-framework.conf")
    if not framework_path.is_file():
        return False

    try:
        framework_content = framework_path.read_text(encoding="utf-8")
    except OSError:
        return False

    lines = framework_content.splitlines()
    in_input = False
    found_conntrack = False
    found_lo = False
    found_ssh_jump = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("chain INPUT {"):
            in_input = True
            continue
        if in_input:
            if stripped == "}":
                break
            if stripped and not stripped.startswith("#"):
                if not found_conntrack:
                    if stripped.startswith("mod conntrack ctstate"):
                        found_conntrack = True
                        continue
                    return False
                if not found_lo:
                    if stripped.startswith("if lo"):
                        found_lo = True
                        continue
                    return False
                if not found_ssh_jump:
                    if stripped == f"jump {SSH_CHAIN};":
                        found_ssh_jump = True
                        continue
                    return False
                break

    if not (found_conntrack and found_lo and found_ssh_jump):
        return False

    return True


def module_ingress() -> list[tuple[str, str, str]]:
    config = h.read_config(h.config_path()) or h.shipped_config()
    enabled = [
        str(name)
        for name in config.get("modules", {}).get("enabled", [])
        if (paths.MODULES / str(name) / "module.toml").is_file()
    ]
    return [
        (str(port), protocol, str(publication))
        for port, protocol, publication in modules.module_ingress(enabled, registry.load)
    ]


def _ingress_nat(interface: str, ingress: list[tuple[str, str, str]]) -> str:
    """The edge's forwarding rules, and nothing else.

    Three of them, because `443/udp` is a different protocol and a different
    nat rule. There is no POSTROUTING masquerade here and there must never be
    one: after the PREROUTING translation the destination is local, so the
    packet goes to INPUT and never reaches POSTROUTING, and a masquerade
    written as `-d 127.0.0.1 --dport <pub>` matches no packet in either
    direction. The whole requirement is route_localnet on the ingress interface.
    """
    lines = [
        "# Written by soil firewall, and by nothing else. A module change converges",
        "# this by calling `soil firewall --apply`, never by writing the file.",
        "#",
        "# A forwarded port is a PREROUTING DNAT and nothing else. There is no",
        "# POSTROUTING masquerade: the destination is local after the translation,",
        "# so the packet is delivered to INPUT and never reaches POSTROUTING, and",
        "# conntrack rewrites the reply's source to the public address dialled.",
        "#",
        "# Only DNAT, never REDIRECT: redirect rewrites the destination to the",
        "# incoming interface's own address, and the edge listens on loopback only.",
        "",
        "table nat",
        "chain PREROUTING {",
        "",
    ]
    for port, protocol, publication in ingress:
        lines.append(
            f"    if {interface} proto {protocol} dport {port} "
            f"DNAT to 127.0.0.1:{publication};")
    lines.append("}")
    return "\n".join(lines) + "\n"


def _ssh_conf() -> str:
    """The SSH accept chain in its own file, seed-once, mode 0600 root:root."""
    return "\n".join([
        "# Written by soil firewall. The SSH accept chain, separate from the",
        "# framework so the operator can edit the port without it being overwritten.",
        "#",
        "# This file is SEED-ONCE: soil install writes it only if absent. It must",
        "# NEVER overwrite an existing file, because the operator may have edited",
        "# the port to a non-standard one. Re-running soil install must not wipe",
        "# that edit.",
        "#",
        "# Mode 0600, owner root:root. ferm loads it as root, and",
        "# firewall.installed() reads every root-owned *.conf, this one included",
        "# (8c78126). It is deliberately tighter than every other config file in",
        "# the tree (which are root:guarden 0640). 0600 is an existing convention",
        "# here -- see credentials.py BLOB_MODE.",
        "",
        "table filter",
        f"chain {SSH_CHAIN} {{",
        "    proto tcp dport 22 jump ACCEPT;",
        "}",
        "",
    ]) + "\n"


def _framework(interface: str) -> str:
    return "\n".join(
        [
            "# Written by soil firewall. The ferm skeleton: the policy baseline and",
            "# the ingress interface's route_localnet.",
            "#",
            "# The per-service filter set is in services/<name>.conf and any",
            "# service's own forwarding is in 50-services.conf, both written by the",
            "# mutator and disjoint from this file and from 20-ingress-nat.conf,",
            "# each with exactly one writer.",
            "#",
            "# guarden-in is declared here and jumped to above INPUT's own drop, and",
            "# 50-services.conf fills it. The chain and the jump are skeleton: no",
            "# port, no protocol and no grant appears in this file, and a grant",
            "# cannot reach anything here.",
            "#",
            f"# route_localnet is scoped to {interface} alone, and is persisted in",
            "# /etc/sysctl.d/90-guarden.conf. Without it the kernel treats a packet",
            "# addressed to 127.0.0.1 that arrived on a non-loopback interface as a",
            "# martian and drops it, which is the whole reason the forwarding works.",
            "#",
            "# SSH access is guaranteed structurally: 00-ssh.conf is root-owned and",
            "# seed-once, its accept is the first rule of its own chain, and",
            "# `soil firewall --apply` refuses to load a ruleset in which that is not",
            "# true. There is no lockout failsafe and no timer; this is the guarantee.",
            "#",
            "# The edge is a control surface on loopback, restricted in OUTPUT to",
            "# host.admin_user and never forwarded. Its publications are accepted in",
            "# 50-services.conf (mutator-owned). No 443 accept here: PREROUTING DNAT",
            "# rewrites the destination port to the publication before INPUT.",
            "",
            "table filter",
            f"chain {FRAMEWORK_CHAIN} {{",
            "}",
            "",
            "table filter",
            "chain INPUT {",
            "    mod conntrack ctstate (ESTABLISHED RELATED) jump ACCEPT;",
            "    if lo jump ACCEPT;",
            f"    jump {SSH_CHAIN};",
            f"    jump {FRAMEWORK_CHAIN};",
            "    jump DROP;",
            "}",
            "",
        ]
    ) + "\n"


def _admin_dropin() -> str:
    """The admin/module drop-in file for extra firewall rules.

    This file is managed by soil when firewall.admin_dropin is enabled.
    Admins and modules may add rules here that will be loaded by ferm.
    """
    return "\n".join(
        [
            "# Written by soil firewall. Admin/module drop-in for extra firewall rules.",
            "#",
            "# This file is installed when [firewall] admin_dropin = true (the default).",
            "# An admin may edit this file directly, or a module may add rules during install.",
            "# Rules in this file are loaded by ferm between 20-ingress-nat.conf and "
            "50-services.conf.",
            "#",
            "# The file is owned by root:guarden with mode 0640. Edit with care --",
            "# changes here take effect on the next `soil firewall --apply` or when",
            "# guarden-firewall.service reloads.",
            "",
            "# Example rule (uncomment and modify):",
            "# table filter",
            "# chain guarden-svc {",
            "#     mod owner uid-owner 1001 daddr 127.0.0.1 proto tcp dport 20123 jump ACCEPT;",
            "# }",
        ]
    ) + "\n"


def _exposure_offenders() -> list[str]:
    """Services whose recorded exposure no longer matches what it resolves to.

    Ticket 293's drift: the record was made against one configuration — the
    track's `expose`, the enabled module set — and a track edited or a module
    removed afterwards moves the default underneath it. The record still
    governs the slice and the firewall (a running fleet does not re-posture
    itself), so this is reported and never corrected: the way back is the act,
    `weedr expose set`, or a deploy that re-records. A host whose
    configuration will not parse is some other phase's drift, not this item's,
    so it reports nothing here.
    """
    try:
        host = config.load()
    except errors.GuardenError:
        return []
    found: list[str] = []
    for name in registry.names():
        record = registry.load(name)
        if record is None or not record.route_destinations:
            continue
        track = host.track(record.environment)
        granted = overrides.load(record.service)
        expected = exposure.destinations(
            record,
            track,
            host.modules,
            set(granted.expose_tunnel) if granted else set(),
            list(record.route_hosts),
        )
        if expected != record.route_destinations:
            found.append(record.service)
    return sorted(found)


def _edge_declared() -> bool:
    """`guarden.toml` names its `[edge]` table explicitly.

    The table's keys have defaults, so a file that omits it behaves the same and
    `config.load` cannot tell the two apart. That is exactly why it needs its own
    item: an operator who believes the allowlist is on cannot see that the
    table never existed, and a default that changed later would change the host
    silently.
    """
    path = h.config_path()
    if not path.is_file():
        return True
    return re.search(r"(?m)^\s*\[edge\]\s*$", path.read_text(encoding="utf-8")) is not None


def _seed_edge() -> None:
    path = h.config_path()
    body = path.read_text(encoding="utf-8")
    if not body.endswith("\n"):
        body += "\n"
    body += '\n[edge]\ndashboard = "off"\norigin_allowlist = "off"\n'
    conf.write_file(path, body, 0o640, (0, users.group_id(PROGRAM_GROUP)))


def _ranges_readable() -> bool:
    """The allowlist can be rendered: the file exists and names an IPv4 prefix."""

    try:
        firewall_mod._cloudflare_ranges()
    except errors.GuardenError:
        return False
    return True


def firewall_items(family: str | None = None) -> list[Item]:
    config = h.read_config(h.config_path()) or h.shipped_config()
    interface = h.ingress_interface(config)
    items: list[Item] = [
        *[
            _template_item(f"/{unit} is installed", hostpath(*SYSTEMD_DIR, unit), unit, 0o644)
            for unit in ("guarden-firewall.service",)
        ],
        Item(
            "00-ssh.conf exists and is mode 0600 root:root",
            lambda: _ssh_conf_exists(),
            lambda: _seed_ssh_conf(),
            correctable=False,
        ),
        h.text_item(
            "10-framework.conf carries the skeleton and the ingress interface's "
            "route_localnet",
            hostpath(*FIREWALL_DIR, "10-framework.conf"),
            _framework(interface),
        ),
        h.text_item(
            "20-ingress-nat.conf carries one PREROUTING DNAT per forwarded port and "
            "no POSTROUTING masquerade",
            hostpath(*FIREWALL_DIR, "20-ingress-nat.conf"),
            _ingress_nat(interface, module_ingress()),
        ),
    ]

    if config.get("firewall", {}).get("admin_dropin", True):
        items.append(
            h.text_item(
                "30-admin.conf carries admin/module firewall drop-in rules",
                hostpath(*FIREWALL_DIR, "30-admin.conf"),
                _admin_dropin(),
            )
        )
    items.append(
        Item(
            f"this host's own iptables is the {packagelist.variant_name(family)} variant "
            f"guarden converges, so an operator's `iptables -S` reads the rules ferm writes",
            lambda: _variant_selected(family),
            lambda: _select_variant(family),
        )
    )
    items.append(
        Item(
            "guarden-firewall.service is enabled, and is running with guarden's rules "
            "readable through this host's own iptables rather than in another table",
            _firewall_applied,
            lambda: h.run_or_die("systemctl", "enable", "--now",
                                 "guarden-firewall.service") and None,
        ),
    )

    def _verify_and_raise() -> None:
        if not _verify_ssh_accept_position():
            raise errors.GuardenError(
                "apply-time verification failed: 00-ssh.conf position check failed",
                errors.HOST_NOT_AS_ASSUMED,
            )

    items.append(
        Item(
            "00-ssh.conf is first in INPUT and its accept is first in guarden-ssh",
            lambda: _verify_ssh_accept_position(),
            _verify_and_raise,
            correctable=False,
        )
    )
    offenders = _exposure_offenders()
    items.append(
        Item(
            "every service's recorded exposure matches what it resolves to now"
            + (f" (off: {', '.join(offenders)})" if offenders else ""),
            lambda: not offenders,
            lambda: None,
            correctable=False,
        )
    )
    items.append(
        Item(
            "guarden.toml declares the [edge] posture",
            _edge_declared,
            _seed_edge,
        )
    )
    allowlist = (config.get("edge", {}) or {}).get("origin_allowlist", "off")
    items.append(
        _template_item(
            "guarden-cloudflare-ips.service is installed",
            hostpath(*SYSTEMD_DIR, "guarden-cloudflare-ips.service"),
            "guarden-cloudflare-ips.service",
            0o644,
        )
    )
    items.append(
        _template_item(
            "guarden-cloudflare-ips.timer is installed",
            hostpath(*SYSTEMD_DIR, "guarden-cloudflare-ips.timer"),
            "guarden-cloudflare-ips.timer",
            0o644,
        )
    )
    if allowlist == "cloudflare":
        items.append(
            Item(
                "the Cloudflare origin range refresh timer is enabled",
                lambda: h.run(
                    "systemctl", "is-enabled", "guarden-cloudflare-ips.timer"
                ).line
                in ("enabled", "enabled-runtime"),
                lambda: h.run_or_die(
                    "systemctl", "enable", "--now", "guarden-cloudflare-ips.timer"
                )
                and None,
            )
        )
        items.append(
            Item(
                "the origin ranges file names at least one IPv4 prefix",
                _ranges_readable,
                lambda: h.run_or_die(
                    "systemctl", "start", "guarden-cloudflare-ips.service"
                )
                and None,
            )
        )
    else:
        items.append(
            Item(
                "the Cloudflare origin range refresh timer is disabled",
                lambda: h.run(
                    "systemctl", "is-enabled", "guarden-cloudflare-ips.timer"
                ).line
                not in ("enabled", "enabled-runtime"),
                lambda: h.run(
                    "systemctl", "disable", "--now", "guarden-cloudflare-ips.timer"
                )
                and None,
            )
        )
    if registry.names():
        items.append(
            Item(
                "50-services.conf and services/*.conf are what this version renders "
                "for the registered services",
                firewall_mod.matches_registry,
                firewall_mod.sync,
            )
        )
    return items
