"""The storage phase: the btrfs layout, the state directories, snapper and the swap file."""

from __future__ import annotations

from pathlib import Path

from guarden import config, installedtree, packagelist, paths, snapper, swap, tool, volumes
from guarden import hosttool as h
from guarden.config import TRACK_DEFAULTS, float_value, int_value
from guarden.hosttool import SYSTEMD_DIR, Item, hostpath, lock

STORAGE_DIRECTORIES = (
    (("var", "lib", "guarden"), 0o751, "root", "guarden"),
    (("var", "lib", "guarden", "services"), 0o711, "root", "root"),
    (("var", "lib", "guarden", "registry"), 0o750, "root", "guarden"),
    (("var", "lib", "guarden", "shared"), 0o751, "root", "guarden"),
    (("var", "lib", "guarden", "stakes"), 0o770, "root", "guarden"),
    (("var", "lib", "guarden", "share"), 0o750, "root", "guarden"),
    (("var", "lib", "guarden", "queue"), 0o770, "root", "guarden"),
    (("var", "lib", "guarden", "soil"), 0o750, "root", "guarden"),
    (("var", "lib", "guarden", "staging"), 0o755, "root", "root"),
)

SNAPPER_CONFIG_DIR = ("etc", "snapper", "configs")

HOST_CONFIGURATIONS = {"root": "/"}

CANONICAL: tuple[tuple[str, str | None], ...] = (
    ("EMPTY_PRE_POST_CLEANUP", "no"),
    ("NUMBER_MIN_AGE", "3600"),
    ("NUMBER_CLEANUP", "yes"),
    ("TIMELINE_CLEANUP", "yes"),
    ("TIMELINE_CREATE", "no"),
    ("TIMELINE_LIMIT_HOURLY", "0"),
    ("TIMELINE_LIMIT_DAILY", None),
    ("TIMELINE_LIMIT_WEEKLY", "0-4"),
    ("TIMELINE_LIMIT_MONTHLY", "0-6"),
    ("TIMELINE_LIMIT_QUARTERLY", "0-2"),
    ("TIMELINE_LIMIT_YEARLY", "0"),
    ("NUMBER_LIMIT", "2-10"),
    ("NUMBER_LIMIT_IMPORTANT", "8-12"),
    ("FREE_LIMIT", None),
)

HOST_FIXED = tuple(key for key, value in CANONICAL if value is not None)

PACKAGED_CLEANUP = ("snapper-cleanup.timer", "snapper-cleanup.service")

APT_DIR = ("etc", "apt", "apt.conf.d")

REGISTRY_DIR = ("var", "lib", "guarden", "registry")


def _subvolumes() -> list[str]:
    result = h.run("btrfs", "subvolume", "list", "/")
    if not result.ok:
        return []
    return [line.split()[-1] for line in result.out.splitlines() if line.strip()]


def _btrfs_layout_holds() -> bool:
    layout = _subvolumes()
    return "@" in layout and "@var" in layout and "@tmp" in layout


def _tmp_configuration() -> str | None:
    """The snapper configuration whose subvolume is /tmp, if one exists.

    "`/tmp` is volatile data and not to be snapshotted" is a property guarden
    holds by never creating the configuration, and this is what makes it a
    verified fact rather than an accident of nobody having added one:
    `snapper list-configs` names every configuration and the subvolume it is
    for, so a configuration whose subvolume is /tmp is one that would give
    /tmp a ladder whatever guarden did or did not write. The configuration is
    not guarden's to remove -- spec 8.1 leaves what guarden did not create
    alone -- so the item reports it and cannot correct it.
    """
    result = h.run("snapper", "list-configs")
    if not result.ok:
        return None
    for line in result.out.splitlines():
        name, separator, subvolume = line.partition("|")
        if separator and subvolume.strip() == "/tmp":
            return name.strip()
    return None


def _boot_is_ext4() -> bool:
    result = h.run("findmnt", "-no", "FSTYPE", "/boot")
    if not result.ok:
        return True
    return result.line == "ext4"


def _converged(values: dict[str, str], desired: dict[str, str]) -> bool:
    return all(values.get(key) == value for key, value in desired.items())


def _snapper_values(name: str) -> dict[str, str]:
    result = h.run("snapper", "-c", name, "get-config")
    values: dict[str, str] = {}
    for line in result.out.splitlines():
        key, sep, value = line.partition("|")
        key = key.strip()
        if not sep or not key or key == "Key" or set(key) == {"-"}:
            continue
        values[key] = value.strip()
    return values


def _write_snapper(name: str, values: dict[str, str]) -> None:
    """Hand back the converged set and let snapper merge it.

    spec 8.1: the effective configuration is read with `get-config` and never by
    parsing /etc/snapper/configs/<name>, and the converged set is applied to what
    is already there rather than replacing it.

    `set-config` merges: it rewrites the keys it is given and leaves every other
    key in the configuration alone. That is the property this depends on, and it
    is measured rather than assumed — one key set leaves the other twenty-four
    exactly as they were.

    **It is handed only the converged keys, never the whole configuration read
    back.** Two reasons, and the first is the tool's: snapper 0.10.6 **refuses**
    `SUBVOLUME` and `FSTYPE` with `Invalid configdata` and exit `1`, because those
    two are what `create-config` established and the daemon will not have them
    rewritten. A read-modify-write therefore hands back two keys that cannot be
    written and fails on every configuration it converges, whatever else is in the
    set — an empty `ALLOW_USERS=` beside them is accepted and is not the fault.
    The second is spec §8.1's own: the phase converges a fixed set of values and
    **rewrites nothing else**, so the keys it did not come for are not its to
    send back.

    `modify` is not the verb for a configuration at all — it modifies a
    *snapshot*, by number — and it has no `-f`.
    """
    h.run_or_die("snapper", "-c", name, "set-config",
                 *[f"{k}={v}" for k, v in sorted(values.items())])


def _registry_services() -> list[str]:
    registry = hostpath(*REGISTRY_DIR)
    if not registry.is_dir():
        return []
    return sorted(path.stem for path in registry.glob("*.toml"))


def _service_for_configuration(name: str, services: list[str]) -> str | None:
    """The registry entry a configuration belongs to, or None.

    A configuration's name is opaque and nothing parses it, so the match is
    made against the actual registry entries rather than by splitting on `-`:
    the longest service name the configuration starts with wins, which is
    unambiguous for `myapp` and `myapp-preview` both being services. An
    instance's configuration is `<service>-<escaped-ref>-<volume>` and matches the
    same way.
    """
    matches = [service for service in services if name.startswith(f"{service}-")]
    if not matches:
        return None
    return max(matches, key=len)


def _retention_for(service: str, config: dict) -> tuple[int, str, dict[str, str]]:
    """`keep_last`, `free_limit` and the other buckets for a service's volumes.

    The service's own overrides win over the track's defaults, spec 3.3, and the
    ladder's other buckets are per-volume for the same reason: `keep_last = 0`
    turns off the daily bucket only, and an operator who wants a track to keep
    nothing sets them here.
    """
    registry = h.read_config(hostpath(*REGISTRY_DIR, f"{service}.toml"))
    row = h.track(config, registry.get("environment", ""))
    where_row = f"the {registry.get('environment', '')} track"
    keep_last = int_value(row, "keep_last", where_row) if row else 0
    free_limit = volumes.percentage(
        float_value(row, "free_limit", where_row) if row else TRACK_DEFAULTS["free_limit"]
    )
    buckets = {"weekly": "4", "monthly": "6", "quarterly": "2"}

    overrides = h.read_config(hostpath("etc", "guarden", "services", service, "overrides.toml"))
    retention = overrides.get("retention", {})
    if retention:
        where_ov = f"{service} overrides"
        if "keep_last" in retention:
            keep_last = int_value(retention, "keep_last", where_ov)
        if "free_limit" in retention:
            free_limit = volumes.percentage(float_value(retention, "free_limit", where_ov))
        for bucket in buckets:
            if bucket in retention:
                buckets[bucket] = str(int_value(retention, bucket, where_ov))
    return keep_last, free_limit, buckets


def _desired_for(name: str, config: dict) -> dict[str, str]:
    service = _service_for_configuration(name, _registry_services())
    if service is None:
        return {key: value for key, value in CANONICAL if key in HOST_FIXED and value}

    keep_last, free_limit, buckets = _retention_for(service, config)
    derived = {
        "TIMELINE_LIMIT_HOURLY": "0",
        "TIMELINE_LIMIT_DAILY": f"0-{keep_last}",
        "TIMELINE_LIMIT_WEEKLY": f"0-{buckets['weekly']}",
        "TIMELINE_LIMIT_MONTHLY": f"0-{buckets['monthly']}",
        "TIMELINE_LIMIT_QUARTERLY": f"0-{buckets['quarterly']}",
        "TIMELINE_LIMIT_YEARLY": "0",
        "FREE_LIMIT": free_limit,
    }
    return {
        key: derived.get(key, value)
        for key, value in CANONICAL
        if value is not None or key in derived
    }


def _create_configuration(name: str) -> None:
    h.run_or_die("snapper", "-c", name, "create-config", "-f", "btrfs",
                 HOST_CONFIGURATIONS[name])


def _configuration_exists(name: str) -> bool:
    """Whether snapper holds a configuration, asked the way spec 8.1 reads one.

    `get-config` and never a stat of /etc/snapper/configs/<name>: the effective
    configuration is snapper's answer, and a converger that believed its own
    file was the configuration would converge a file nothing reads.
    """
    return h.run("snapper", "-c", name, "get-config").ok


def _configurations_on_disk() -> list[str]:
    """Every configuration name snapper's directory carries, guarden's or not.

    This is the only place soil looks inside that directory, and it looks at the
    names alone: the values come from `get-config` and the track comes from the
    registry, because a configuration's name is opaque and nothing parses it.
    """
    directory = hostpath(*SNAPPER_CONFIG_DIR)
    if not directory.is_dir():
        return []
    old = snapper.escaped_names()
    return sorted(
        paths.snapper_name(path.name) if path.name in old else path.name
        for path in directory.iterdir()
        if path.is_file()
    )


def _rename_escaped_configurations() -> None:
    with lock("snapshots"):
        snapper.rename_escaped()


def _visible_configurations() -> list[str]:
    return sorted(set(HOST_CONFIGURATIONS) | set(_configurations_on_disk()))


def _cleanup_unit_holds() -> bool:
    installed = hostpath(*SYSTEMD_DIR, "guarden-snapper-cleanup.service")
    return installed.is_file() and installed.read_text(encoding="utf-8") == _cleanup_unit()


def _cleanup_unit() -> str:
    """One shell loop over whatever snapper configurations exist at run time.

    The list is globbed when the unit runs, not rendered from the host's
    configurations when the unit is written, so a configuration created
    later needs no re-render to be cleaned. Each cleanup takes the snapshots
    lock and waits up to 900 s for it; `flock` then exits 75. A failure in one
    does not stop the rest and does not vanish: the loop names the
    configuration, the algorithm and the exit code, continues to the last
    configuration and exits nonzero. The time limit frees the lock when snapper
    hangs, because everything else that takes it waits without one. The lock is
    the reason the unit exists at all: spec 8.5, snapper takes none that `snapper
    modify` participates in and its cleaner reuses one reference to the
    snapshot list across its passes.
    """
    return "\n".join(
        [
            "[Unit]",
            "Description=guarden snapshot cleanup",
            "Documentation=file:///usr/share/doc/guarden/",
            "Requires=snapperd.service",
            "After=snapperd.service",
            "",
            "[Service]",
            "Type=oneshot",
            "TimeoutStartSec=2h",
            "Environment=HOME=/root",
            "# No space pass: snapper 0.10.6 has no space cleanup algorithm (number,",
            "# timeline, empty-pre-post, all); the unknown name crashes snapper (139).",
            "ExecStart=/bin/sh -c 'rc=0; for f in /etc/snapper/configs/*; do "
            "[ -f \"$$f\" ] || continue; cfg=\"$${f##*/}\"; "
            "echo \"guarden-snapper-cleanup: $$cfg\"; "
            "for algo in number timeline; do "
            "flock -w 900 -E 75 /run/guarden/locks/snapshots.lock "
            "/usr/bin/snapper -c \"$$cfg\" cleanup \"$$algo\" || { "
            "echo \"error: guarden-snapper-cleanup: $$cfg $$algo: exited $$? "
            "(75: no lock within 900s)\" >&2; rc=1; }; done; done; exit $$rc'",
        ]
    ) + "\n"


def _packaged_cleanup_disabled() -> bool:
    """The packaged cleaner must not be enabled.

    `snapper-cleanup.service` is a `static` unit: `systemctl is-enabled` answers
    "static" for it and `systemctl disable` refuses to act on it at all. Asking
    for the literal word "disabled" of every name in PACKAGED_CLEANUP is a check
    no real host can satisfy, so the phase reported the same drift forever. Any
    answer that is not enabled is fine — disabled, static and masked all mean the
    distribution's cleaner will not run.
    """
    for unit in PACKAGED_CLEANUP:
        if h.run("systemctl", "is-enabled", unit).line in ("enabled", "enabled-runtime"):
            return False
    return True


def _conversion_marker() -> Path:
    return h.hostpath("var", "lib", "guarden", "soil", "reboot-required")


def _conversion_script() -> Path:
    """The conversion machinery, from the source tree or the installed copy.

    Same order and the same reason as `h.template`: on a checkout — which is
    what the golden VM's pushed repository is — the file being run and the file
    being edited are the same one, and on an installed host it is the copy
    `soil install` put under `/usr/lib/guarden/templates/convert/`.
    """
    templates = installedtree._source_tree() / "guarden" / "templates"
    source = templates / "convert" / "soil-storage-convert"
    if source.is_file():
        return source
    return h.template_path("convert", "soil-storage-convert")


def _conversion_step() -> None:
    """Run the machinery's next stage, and say what a reboot means.

    The script is a state machine across reboots: on an ext4 root it schedules
    the offline conversion and asks for the first reboot; on a flat btrfs root
    it migrates into `@`, `@var` and `@tmp` and asks for the second. `75` is the
    machinery's "a reboot is required" — a state of the host, not a failure —
    and the phase reports it by naming the marker that `--check` reports too.
    Anything else is reported with the script's own first stderr line, because
    the script is where the reason is.

    The `/boot` guard comes first and is the phase's, not the script's: /boot
    sharing the filesystem that becomes btrfs is the one outcome the runbook
    promises cannot happen, and scheduling a conversion that cannot boot is not
    a step worth taking.
    """
    if not _boot_is_ext4():
        h.error("/boot is not on ext4: /boot shares the filesystem that becomes btrfs "
                "and the next boot would not find a kernel")
        return
    result = h.run(str(_conversion_script()), "--apply", "--yes", limit=tool.LONG_LIMIT)
    if result.code == 75:
        h.error("the root filesystem conversion is staged: reboot now and run "
                f"`soil storage --apply` again; the marker is {_conversion_marker()}")
        return
    if result.code == 0:
        return
    reason = result.err.strip().splitlines()
    h.error("the root filesystem conversion could not proceed: "
            + (reason[0] if reason else f"soil-storage-convert exited {result.code}"))


def _finish_conversion() -> None:
    """The post-reboot cleanup, and only when there is a conversion to finish.

    The marker is cleared by the machinery's last stage — verify the layout,
    delete the ext4 backup, remove the initramfs hook — and that stage needs the
    layout whose absence the reboots are still fixing. While the layout does not
    hold, the btrfs-layout item owns the machinery, and running the script here
    as well would drive its first stage twice in one apply.
    """
    if not _btrfs_layout_holds():
        return
    result = h.run(str(_conversion_script()), "--apply", "--yes", limit=tool.LONG_LIMIT)
    if result.code == 0:
        return
    reason = result.err.strip().splitlines()
    h.error("the root filesystem conversion could not be finished: "
            + (reason[0] if reason else f"soil-storage-convert exited {result.code}"))


def storage_items(family: str | None = None) -> list[Item]:
    raw_config = h.read_config(h.config_path()) or h.shipped_config()
    resolved_family = family
    if resolved_family is None:
        try:
            resolved_family = packagelist.resolve(None)[0]
        except packagelist.UnknownFamily:
            resolved_family = None
    items: list[Item] = [
        Item(
            "btrfs with the @, @var and @tmp subvolumes",
            _btrfs_layout_holds,
            _conversion_step,
        ),
        Item(
            "no snapper configuration exists for /tmp, so no ladder governs it",
            lambda: _tmp_configuration() is None,
            lambda: h.error(
                f"the snapper configuration {_tmp_configuration()} is for /tmp, and /tmp "
                "is volatile data that is not snapshotted: `snapper -c "
                f"{_tmp_configuration()} delete-config`, and remove any unit that "
                "references it"
            ),
            correctable=False,
        ),
        Item(
            "/boot is on ext4, so the kernel keeps booting after a btrfs conversion",
            _boot_is_ext4,
            lambda: h.error("/boot is not on ext4: /boot shares the filesystem that "
                            "becomes btrfs and the next boot would not find a kernel"),
        ),
        *[
            h.directory_item(
                f"/{'/'.join(parts)} is {mode:04o} {owner}:{group}",
                hostpath(*parts), mode, owner, group,
            )
            for parts, mode, owner, group in STORAGE_DIRECTORIES
        ],
        *(
            [h.text_item(
                "the package hook snapshots root before every transaction",
                hostpath(*APT_DIR, "80guarden-snapper"),
                h.template("80guarden-snapper"),
            )]
            if resolved_family == "debian"
            else []
        ),
        Item(
            "the distribution's snapper cleanup timer is disabled",
            _packaged_cleanup_disabled,
            lambda: [h.run("systemctl", "disable", "--now", unit) for unit in PACKAGED_CLEANUP],
        ),
        h.text_item(
            "the snapper cleanup timer is installed",
            hostpath(*SYSTEMD_DIR, "guarden-snapper-cleanup.timer"),
            h.template("guarden-snapper-cleanup.timer"),
        ),
        Item(
            "the snapper cleanup oneshot takes the snapshots lock, "
            "once per configuration and algorithm",
            lambda: _cleanup_unit_holds(),
            lambda: h.write_file(
                hostpath(*SYSTEMD_DIR, "guarden-snapper-cleanup.service"),
                _cleanup_unit(),
                0o644,
            ),
        ),
        Item(
            "the convert state and the reboot marker directory",
            lambda: hostpath("var", "lib", "guarden", "soil").is_dir(),
            lambda: h.install_directory(hostpath("var", "lib", "guarden", "soil"), 0o750,
                                        "root", "guarden"),
        ),
        Item(
            "no reboot is outstanding for the root filesystem conversion "
            "(reboot-required under /var/lib/guarden/soil/)",
            lambda: not _conversion_marker().exists(),
            _finish_conversion,
        ),
    ]

    for name in sorted(HOST_CONFIGURATIONS):
        items.append(
            Item(
                f"the {name} snapper configuration exists",
                lambda name=name: _configuration_exists(name),
                lambda name=name: _create_configuration(name),
            )
        )

    items.append(
        Item(
            "no snapper configuration of guarden has a name snapper forgets",
            lambda: not snapper.escaped_names(),
            _rename_escaped_configurations,
        )
    )
    for name in _visible_configurations():
        if name in HOST_CONFIGURATIONS:
            desired = {k: v for k, v in CANONICAL if k in HOST_FIXED}
        elif _service_for_configuration(name, _registry_services()) is None:
            h.warn(f"the snapper configuration {name} is not guarden's; left alone")
            continue
        else:
            desired = _desired_for(name, raw_config)
        items.append(
            Item(
                f"the snapper configuration {name} carries the canonical values",
                lambda name=name, desired=desired: _converged(_snapper_values(name), desired),
                lambda name=name, desired=desired: _converge_configuration(name, desired),
            )
        )
    try:
        items.extend(
            swap.storage_items(
                max_gib=config.swap_max_gib_from(
                    raw_config.get("swap", {}), h.config_path()
                )
            )
        )
    except swap.SwapError as exc:
        items.append(
            Item(
                f"swap provisioning: {exc}",
                lambda: False,
                lambda: None,
                correctable=False,
            )
        )
    return items


def _converge_configuration(name: str, desired: dict[str, str]) -> None:
    with lock("snapshots"):
        _write_snapper(name, desired)
