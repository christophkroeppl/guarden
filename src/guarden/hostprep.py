"""The six phases, as lists of `Item`s.

A phase is a list of facts about the host, each of which can say whether it
already holds and can make itself hold. `--check` asks the first question of
every item, `--apply` asks the second. Nothing else decides what a phase means,
so the two modes cannot drift apart, and `--check` changing nothing is a
property of the shape rather than of care in each phase.

**A phase may also have one step that runs before any of its items, and only
`--apply` runs it.** That is `prepare_for`, and no phase populates it today:
the one thing in the whole set that is not a fact about the host — the
distribution's package index — moved into the install that needs it
(`hostpackages._ensure_index`), because a step before the items refreshed for applies that
were converging nothing about any package. A step with nothing to converge it
against cannot be an `Item` — asking whether a stale index holds would report
drift on every host forever — and a check that ran one would be a check that
changed something.

The order the phases run in is the order in spec 6.1, and it is not
interchangeable: `storage` creates the directories `install` writes into and the
registry `install` reads a track from.
"""

from __future__ import annotations

import pwd
import time
from collections.abc import Callable
from contextlib import suppress

from guarden import errors, hostfirewall, hostinstall, hostpackages, hoststorage, ssh, zram
from guarden import hosttool as h
from guarden.hosttool import SYSTEMD_DIR, Item, hostpath

IP_UNPRIVILEGED_PORT_START = "1024"

SYSCTL_FILE = ("etc", "sysctl.d", "90-guarden.conf")

UNITS = (
    "guarden-snapshot.service",
    "guarden-snapshot.timer",
    "guarden-pin-sync.service",
    "guarden-pin-sync.timer",
    "guarden-pins.path",
    "guarden-share-reconcile.service",
    "guarden-share-reconcile.timer",
)

RECURRING_JOBS = (
    "guarden-snapshot.timer",
    "guarden-pin-sync.timer",
    "guarden-snapper-cleanup.timer",
    "guarden-share-reconcile.timer",
)

# What a boot starts and an item reads: the units, and every swap device.
BOOT_UNITS = (
    "systemd-tmpfiles-setup.service",
    "systemd-logind.service",
    "guarden-sysctl.service",
    "guarden-firewall.service",
    "guarden-creds.path",
    "guarden-hosts.path",
    "guarden-pins.path",
)

BOOT_WAIT = 300

BOOT_ANSWER = 10


def prepare_for(phase: str, family: str | None = None) -> Callable[[], None] | None:
    """The step a phase runs before any of its items, or nothing at all.

    No phase has one. The packages phase's index refresh used to live here and
    did not belong: it ran before the phase's items were evaluated at all, so an
    apply whose only unmet items were timers or files still paid a full mirror
    refresh. It is now `hostpackages._ensure_index`, called by the install that needs it, and
    `soil`'s apply loop catches its two failures with the same classification
    this step's caller used. The function stays because the caller's contract is
    per-phase and a future phase may genuinely need a step.
    """
    return None


UNIT_PHASES = ("units", "storage", "sysctl")


def finish_for(phase: str) -> Callable[[], None] | None:
    """The step a phase runs after its items, or nothing at all.

    **`--apply` only, for the same reason `prepare_for` is: a check that
    reloaded would be a check that changed something.** A reload is not an item
    because there is no file of guarden's to compare against — "the manager has
    read the units on disk now" has no declared state behind it, and an item
    asking it would answer `false` on every host forever and never hold, so
    `--check` would report drift no apply could clear.

    It runs *after* the items rather than before, and that ordering is the whole
    of it: a reload before the phase writes its units reloads the state that
    existed before, and the units just written stay unread.
    """
    if phase == "install":
        return _finish_install
    if phase in UNIT_PHASES:
        return _reload_system_manager
    return None


def _finish_install() -> None:
    _reload_system_manager()
    ssh.reload_poke_sshd()


def _reload_system_manager() -> None:
    """`systemctl daemon-reload`, once, after a phase wrote system units.

    A unit file systemd has not read is not a unit: the manager answers
    `not-found` for it, so the oneshot the path unit triggers never appears and
    a boot-time materialisation silently does not happen. The reload is what
    makes the converge mean what it says.

    Not fatal, and the reason is the host. A manager that cannot be reached is
    not a reason to refuse a converged install, and the items above it already
    reported whatever they could not converge; this one line says the reload
    did not happen so an operator is not told a unit is wanted when the manager
    has never heard of it.
    """
    try:
        result = h.run("systemctl", "daemon-reload")
        if result.ok:
            return
        why = errors.oneline(result.err.strip()) or f"exit {result.code}"
    except errors.GuardenError as exc:
        why = exc.message
    h.warn(
        "systemctl daemon-reload did not succeed, so the units this phase "
        f"wrote are not read by the system manager: {why}"
    )


def _sysctl_value(key: str) -> str:
    return h.run("sysctl", "-n", key).line


def sysctl_items() -> list[Item]:
    config = h.read_config(h.config_path()) or h.shipped_config()
    interface = h.ingress_interface(config)
    wanted: list[tuple[str, str]] = [
        ("net.ipv4.ip_unprivileged_port_start", IP_UNPRIVILEGED_PORT_START),
        ("net.ipv6.conf.all.disable_ipv6", "1"),
        ("net.ipv6.conf.default.disable_ipv6", "1"),
        # Root's walk over a service's tree relies on it (`servicetree.own_tree`).
        ("fs.protected_hardlinks", "1"),
    ]
    if zram.knob(config) is not None:
        wanted.append(("vm.swappiness", zram.SWAPPINESS))
    if interface:
        wanted.insert(0, (f"net.ipv4.conf.{interface}.route_localnet", "1"))

    items = []
    for key, desired in wanted:
        items.append(
            h.value_item(
                f"{key} is {desired}",
                lambda key=key: _sysctl_value(key),
                desired,
                lambda key=key, desired=desired: _set_sysctl(key, desired),
            )
        )

    persisted = _sysctl_file_content(wanted)
    items.append(
        h.text_item(
            f"{'/' + '/'.join(SYSCTL_FILE)} persists soil's keys and nothing else",
            hostpath(*SYSCTL_FILE),
            persisted,
        )
    )
    items.append(
        h.text_item(
            f"{'/' + '/'.join(SYSTEMD_DIR)}/guarden-sysctl.service re-applies soil's keys "
            "at boot, before the firewall loads",
            hostpath(*SYSTEMD_DIR, "guarden-sysctl.service"),
            _sysctl_unit(wanted),
        )
    )
    items.append(
        Item(
            "the sysctl boot unit is enabled and running, so a per-interface key "
            "the boot-time sysctl pass dropped is set again",
            lambda: h.run("systemctl", "is-enabled", "guarden-sysctl.service").line
            == "enabled"
            and h.run("systemctl", "is-active", "guarden-sysctl.service").line == "active",
            lambda: h.run_or_die("systemctl", "enable", "--now", "guarden-sysctl.service"),
        )
    )
    hostinstall.warn_on_pinned_overlap()
    return items


def _set_sysctl(key: str, value: str) -> None:
    h.run_or_die("sysctl", "-w", f"{key}={value}")


def _sysctl_unit(wanted: list[tuple[str, str]]) -> str:
    lines = [
        "[Unit]",
        "Description=guarden sysctl (re-applies soil's keys at boot)",
        "Documentation=file:///usr/share/doc/guarden/",
        "After=systemd-sysctl.service",
        "Before=guarden-firewall.service",
        "",
        "[Service]",
        "Type=oneshot",
        "RemainAfterExit=yes",
    ]
    ordered = [(k, v) for k, v in wanted if not k.startswith("net.ipv4.conf.")]
    ordered += [(k, v) for k, v in wanted if k.startswith("net.ipv4.conf.")]
    for key, value in ordered:
        prefix = "-" if key.startswith("net.ipv4.conf.") else ""
        lines.append(f"ExecStart={prefix}/usr/sbin/sysctl -w {key}={value}")
    lines += ["", "[Install]", "WantedBy=multi-user.target"]
    return "\n".join(lines) + "\n"


def _sysctl_file_content(wanted: list[tuple[str, str]]) -> str:
    lines = [
        "# Written by soil sysctl. Every key here is one soil converges, and a",
        "# key in this file that soil does not own is a key soil will delete.",
    ]
    lines.extend(f"{key} = {value}" for key, value in wanted)
    return "\n".join(lines) + "\n"


def _start_pin_watch() -> None:
    """Reloads first: on an upgrade the unit is enabled already, so nothing has made systemd
    read the file this phase just replaced."""
    _reload_system_manager()
    h.run_or_die("systemctl", "start", "guarden-pins.path")


def units_items() -> list[Item]:
    items = [
        h.text_item(f"/{unit} is installed", hostpath(*SYSTEMD_DIR, unit), h.template(unit), 0o644)
        for unit in UNITS
    ]
    items += [
        Item(
            "the pin path unit is enabled, or a changed pin waits for the hourly timer "
            "after the next boot",
            lambda: h.run("systemctl", "is-enabled", "guarden-pins.path").line == "enabled",
            lambda: h.run("systemctl", "enable", "guarden-pins.path"),
        ),
        Item(
            "the pin path unit is running, or a changed pin waits for the hourly timer",
            lambda: h.run("systemctl", "is-active", "guarden-pins.path").line == "active",
            _start_pin_watch,
        ),
    ]
    items += [
        Item(
            f"the recurring job {timer} is enabled",
            lambda timer=timer: h.run("systemctl", "is-enabled", timer).line == "enabled",
            lambda timer=timer: h.run_or_die("systemctl", "enable", "--now", timer),
        )
        for timer in RECURRING_JOBS
    ]
    return items


def wait_for_boot() -> None:
    """Wait while the system manager is still starting something an item reads.

    A unit that failed or that nothing starts has no job, so its item reports it at once.
    """
    deadline = time.monotonic() + BOOT_WAIT
    while starting := _still_starting():
        if time.monotonic() > deadline:
            h.warn(f"not started after {BOOT_WAIT} s of waiting: {', '.join(starting)}")
            return
        time.sleep(1)


def _still_starting() -> list[str]:
    managers = []
    for user in hostinstall.PROGRAM_USERS:
        with suppress(KeyError):
            managers.append(f"user@{pwd.getpwnam(user).pw_uid}.service")
    try:
        listed = h.run("systemctl", "list-jobs", "--no-legend", "--plain", limit=BOOT_ANSWER)
    except errors.GuardenError:
        return ["the system manager"]
    if not listed.ok:
        return ["the system manager"]
    jobs = [job.split() for job in listed.out.splitlines()]
    return [job[1] for job in jobs if job[2:3] in (["start"], ["restart"])
            and (job[1] in BOOT_UNITS or job[1] in managers or job[1].endswith(".swap"))]


PHASES = ("packages", "storage", "sysctl", "install", "firewall", "units")


def items_for(
    phase: str, family: str | None = None,
    modules: list[str] | None = None,
) -> list[Item]:
    if phase == "packages":
        return hostpackages.packages_items(family)
    if phase == "storage":
        return hoststorage.storage_items(family)
    if phase == "sysctl":
        return sysctl_items()
    if phase == "firewall":
        return hostfirewall.firewall_items(family)
    if phase == "install":
        return hostinstall.install_items(modules, family)
    if phase == "units":
        return units_items()
    h.error(f"unknown phase: {phase}")
    return []


def what_for(phase: str) -> str:
    return {
        "packages": "the distribution's apt timers, the package index, the distribution "
                    "packages, the packages the host must not carry, and the pinned releases",
        "storage": "btrfs layout, the snapper value set, the root configuration, the cleanup timer",
        "sysctl": "route_localnet on the ingress interface, IPv6 off, the port threshold, "
                  "fs.protected_hardlinks, and vm.swappiness when this host asked for a zram "
                  "device",
        "firewall": "ferm, fail2ban, 10-framework.conf, 20-ingress-nat.conf",
        "install": "guarden into /usr/lib/guarden, the two program users, the derived "
                   "ingress alias, and the zram device when this host asked for one, then "
                   "the firewall files, unit and running service after the templates exist",
        "units": "the system units of the unprivileged programs",
    }[phase]
