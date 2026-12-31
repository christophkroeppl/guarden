import contextlib
import json
import re
import shlex
import time
from pathlib import Path

import kit
from kit import cat, ev, info, podman_as, poke, reg, snap_entries, tree, wait_body

R, setup_host = kit.R, kit.setup_host
HOME, PROD, STG = "/var/lib/guarden/services/", "dataapp-production", "dataapp-staging"
PG, PGSTG = "postgres-production", "pgdual-staging"
REPO = Path(__file__).resolve().parents[2]
S = {"n": 0}
SERVE = ("#!/bin/sh\n"
         "[ -e /data/marker ] || printf '%s\\n' \"$(cat /srv/version.txt)\" > /data/marker\n"
         "[ -e /cache/marker ] || printf '%s\\n' \"$(cat /srv/version.txt)\" > /cache/marker\n"
         "[ -e /bulk/bulkmarker ] || printf 'bulk-%s\n' \"$(cat /srv/version.txt)\" "
         "> /bulk/bulkmarker\n"
         "while true; do { printf 'HTTP/1.1 200 OK\\r\\nContent-Type: text/plain\\r\\n"
         "Connection: close\\r\\n\\r\\n'; printf 'version=%s\\ndata=%s\\ncache=%s\\nbulk=%s\\n' "
         "\"$(cat /srv/version.txt)\" \"$(cat /data/marker)\" \"$(cat /cache/marker)\" "
         "\"$(cat /bulk/bulkmarker)\"; } | nc -l -p 8080; done\n")


KILL_AFTER = """
import os, signal, sys
from guarden import servicetree, weedr
left, real = int(sys.argv[1]), servicetree.move
def move(source, target):
    global left
    done = real(source, target)
    left -= 1
    if left == 0:
        os.kill(os.getpid(), signal.SIGKILL)
    return done
servicetree.move = move
sys.argv = ["weedr", *sys.argv[2:]]
raise SystemExit(weedr.main())
"""

KILL_BEFORE = """
import os, signal, sys
from guarden import lineage, volumes, weedr
module, name = sys.argv[1].split(".")
setattr({"lineage": lineage, "volumes": volumes}[module], name,
        lambda *_: os.kill(os.getpid(), signal.SIGKILL))
sys.argv = ["weedr", *sys.argv[2:]]
raise SystemExit(weedr.main())
"""


def data_tree(version):
    man = ("project: dataapp\nunits: .guarden/quadlet/\nstate:\n  - data\n  - app-cache\n"
           "bulk:\n  - chainstate\nbuild:\n  - container: web\n"
           "    image: localhost/dataapp-web:latest\n    context: .\n"
           "    dockerfile: Containerfile\nports:\n  - container: web\n    port: 8080\n")
    web = ("[Container]\nImage=localhost/dataapp-web:latest\nVolume=data:/data\n"
           "Volume=app-cache:/cache\nVolume=chainstate:/bulk\n")
    return {".guarden/service.yml": man, ".guarden/quadlet/web.container": web,
            "Containerfile": kit.CONTAINERFILE, "src/version.txt": version + "\n",
            "src/serve.sh": SERVE}


def next_poke(c, ref, files):
    S["n"] += 1
    return poke(c, ref, files, f"{0xB1000 + S['n']:07x}")


def vol_path(svc, vol):
    return f"{HOME}{svc}/{'bulk' if vol == 'chainstate' else 'state'}/{vol}"


def host_read(c, path):
    rc, out, err = c.vm.run(["cat", "--", path], timeout=30)
    return out.strip() if rc == 0 else f"error rc={rc}: {ev(err, out)}"


def owner_of(c, path):
    rc, out, err = c.vm.run(["stat", "-c", "%U", path], timeout=30)
    return out.strip() if rc == 0 else f"error rc={rc}: {ev(err, out)}"


def exec_write(c, svc, data, cache, bulk):
    script = "; ".join(f'printf "%s\\n" {shlex.quote(v)} > {shlex.quote(p)}' for v, p in
                       ((data, "/data/marker"), (cache, "/cache/marker"),
                        (bulk, "/bulk/bulkmarker")))
    rc, out, err = podman_as(c, svc, "exec", f"{svc}-web", "sh", "-c", script)
    c.must(rc == 0, f"exec write markers in {svc} rc={rc}: {ev(out, err)}")


def entry(c, cfg, n):
    return next((e for e in snap_entries(c, cfg) if e["number"] == n), {})


def marked(e):
    return isinstance(e.get("userdata"), dict) and e["userdata"].get("important") == "yes"


def setup(c):
    setup_host(c, project="dataapp", environments="main=staging,release=production,*=preview",
               repository="https://example.invalid/dataapp.git",
               toml=kit.HOST_TOML + "[swap]\nmax_gib = 1\n")
    rc, out, err, _ = next_poke(c, "release", data_tree("v1"))
    c.must(rc == 0, f"production poke rc={rc}: {ev(out, err)}")
    text = wait_body(c, PROD, ["version=v1", "data=v1", "cache=v1"])
    c.must("data=v1" in text and "cache=v1" in text, f"production not serving v1: {ev(text)}")
    rc, out, err, _ = next_poke(c, "main", data_tree("vstage1"))
    c.must(rc == 0, f"staging poke rc={rc}: {ev(out, err)}")
    stg_text = wait_body(c, STG, ["version=vstage1"])
    c.check("staging is seeded from production at its first ingest, bulk is not",
            all(m in stg_text for m in ("version=vstage1", "data=v1", "cache=v1",
                                        "bulk=bulk-vstage1")), ev(stg_text))
    S["seeded"] = {e["number"] for e in snap_entries(c, f"{PROD}-data")}
    c.check("the seed is one snapshot of production and is recorded",
            len(S["seeded"]) == 1 and f'service = "{PROD}"' in reg(c, STG)
            and ".replaced." not in c.vm.run(["ls", f"{HOME}{STG}/state"], timeout=30)[1],
            f"seeded={S['seeded']} {ev(reg(c, STG))}")
    for vol in ("data", "app-cache", "chainstate"):
        path = vol_path(PROD, vol)
        rc, show, serr = c.vm.run(["btrfs", "subvolume", "show", path], timeout=60)
        cfg = c.vm.run(["test", "-f", f"/etc/snapper/configs/{PROD}-{vol}"], timeout=30)[0]
        c.check(f"{vol} subvolume, snapper cfg",
                rc == 0 and cfg == (0 if vol != "chainstate" else 1), ev(show, serr))


def snapshot(c):
    exec_write(c, PROD, "v1", "v1", "bulk-v1")
    own = owner_of(c, vol_path(PROD, "data") + "/data/marker")
    c.check("container-written marker is service-owned", own == PROD, own)
    found = {}
    for i in range(5):
        rc, out, err = c.vm.run(["weedr", "service", "snapshot", PROD], timeout=300)
        found = {k: int(v) for k, v in re.findall(rf"snapshotted {PROD}:([\w-]+)@(\d+)", out)}
        c.must(rc == 0 and found.get("data") and found.get("app-cache"),
               f"snapshot ids missing rc={rc} found={found} {ev(out, err)}")
        if i == 0:
            c.check("ids are <svc>:<vol>@<n> per state volume, bulk named skipped",
                    rc == 0 and set(found) == {"data", "app-cache"}
                    and f"skipped the bulk volume chainstate of {PROD}" in out,
                    f"rc={rc} {ev(out, err)}")
            S["n1"] = found["data"]
        else:
            c.check(f"routine snapshot {i + 1}", rc == 0 and found, ev(out, err))
    S["last"] = found["data"]
    S["n1_date"] = str(entry(c, f"{PROD}-data", S["n1"]).get("date", "")).strip()
    rows = snap_entries(c, f"{PROD}-data")
    routine = [e for e in rows if e.get("cleanup") == "timeline"]
    c.check("routine snapshots timeline-tagged unmarked, registry counts newest",
            len(routine) >= 3 and not any(marked(e) for e in routine)
            and f"snapshots = {S['last']}" in reg(c, PROD),
            f"routine={[e['number'] for e in routine]} {ev(reg(c, PROD))}")
    unmounted(c)
    rc, out, err = c.vm.run(["weedr", "service", "snapshot", PROD, "--all"], timeout=300)
    c.check("service plus --all refused rc=2 naming flag", rc == 2 and "--all" in out + err,
            f"rc={rc} {ev(out, err)}")



def unmounted(c):
    """`app-cache` is taken out of the installed unit, and then out of the manifest too."""
    home, cfg = f"{HOME}{PROD}/home", f"{PROD}-app-cache"
    unit = f"{home}/.config/containers/systemd/web.container"
    manifest, held = f"{home}/.guarden/service.yml", len(snap_entries(c, cfg))
    R(c, f"cp -a {unit} /root/kept.container && cp -a {manifest} /root/kept.yml && "
         f"sed -i '/^Volume=.*app-cache/d' {unit}", "no unit mounts app-cache")
    for declared in (True, False):
        rc, out, err = c.vm.run(["weedr", "service", "snapshot", PROD], timeout=300)
        said = (rc == 1 and "mounts the state volume app-cache" in err if declared
                else rc == 0 and "which no installed unit mounts" in out)
        c.check("a state volume no unit mounts is "
                + ("a failure" if declared else "kept and said once the manifest drops it"),
                said and f"snapshotted {PROD}:data@" in out
                and len(snap_entries(c, cfg)) == held + (not declared), f"rc={rc} {ev(out, err)}")
        R(c, f"sed -i '/- app-cache/d' {manifest}", "the manifest drops app-cache")
    R(c, f"mv /root/kept.container {unit} && mv /root/kept.yml {manifest}", "both are back")


def as_guarden(c, *argv):
    return c.vm.run(["stakes", *argv], user="guarden", timeout=120)


def pins(c):
    cfg, n1, sid = f"{PROD}-data", S["n1"], f"{PROD}:data@{S['n1']}"
    pin = f"/var/lib/guarden/stakes/{sid}"
    rc, out, err = as_guarden(c, "pin", sid, "a mistake")
    c.check("stakes pin as guarden: guarden-owned file, snapshot still unmarked",
            rc == 0 and out == f"pinned {sid}\n" and owner_of(c, pin) == "guarden"
            and not marked(entry(c, cfg, n1)), f"rc={rc} {ev(out, err)}")
    rc, out, err = as_guarden(c, "unpin", sid)
    c.check("stakes unpin as guarden removes the file",
            rc == 0 and out == f"unpinned {sid}\n"
            and c.vm.run(["test", "!", "-e", pin], timeout=30)[0] == 0, f"rc={rc} {ev(out, err)}")
    R(c, ["stakes", "pin", sid, "restore point"], "root pins the snapshot", timeout=120)
    rc, out, err = as_guarden(c, "pin", sid, "restore point")
    c.check("a pin root made is guarden's to read and to write",
            rc == 0 and owner_of(c, pin) == "guarden" and "restore point" in
            as_guarden(c, "list")[1], f"rc={rc} {ev(out, err)}")
    R(c, f"chown root:root {pin} && chmod 0600 {pin}", "a pin file that is root's", timeout=30)
    rc, out, err = as_guarden(c, "pin", sid, "mine")
    c.check("a pin file of root is refused in one line that says what to do (#81)",
            rc == 1 and err.count("\n") == 1 and f"`stakes pin {sid} <note>` as root" in err,
            f"rc={rc} {ev(out, err)}")
    R(c, ["stakes", "pin", sid, "restore point"], "root repairs it", timeout=120)
    rc, out, err = as_guarden(c, "pin", sid, "restore point")
    c.check("and then guarden writes it again", rc == 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = as_guarden(c, "pin", f"nosuch-production:data@{n1}")
    c.check("a pin for a service that is not there is refused by name",
            rc == 1 and err.startswith("error: there is no snapshot nosuch-production"),
            f"rc={rc} {ev(out, err)}")
    rc, out, err = as_guarden(c, "pin", f"{PROD}:data@9999")
    gone = c.vm.run(["test", "!", "-e", f"/var/lib/guarden/stakes/{PROD}:data@9999"], timeout=30)[0]
    c.check("pin of nonexistent snapshot refused rc=1 naming it, no file",
            rc == 1 and "@9999" in out + err and gone == 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "pin", "sync"], timeout=300)
    e1, rows = entry(c, cfg, n1), snap_entries(c, cfg)
    c.check("pin sync marks only pinned and seed, retagged number, guarden=pin",
            rc == 0 and marked(e1) and e1.get("cleanup") == "number"
            and e1.get("userdata", {}).get("guarden") == "pin"
            and all(marked(e) == (e["number"] in {n1} | S["seeded"]) for e in rows),
            f"rc={rc} pinned={e1} {ev(out, err)}")
    before = rows
    rc, out, err = c.vm.run(["weedr", "pin", "sync"], timeout=300)
    c.check("second sync: nothing to reconcile, marks unchanged",
            rc == 0 and "nothing to reconcile" in out and snap_entries(c, cfg) == before,
            f"rc={rc} {ev(out, err)}")


def retention(c):
    cfg = f"{PROD}-data"
    timeline = [e["number"] for e in snap_entries(c, cfg) if e.get("cleanup") == "timeline"]
    c.must(timeline, f"no timeline snapshots in snapper config {cfg} for retention step")
    victim = timeline[0]
    for key, val in (("TIMELINE_LIMIT_DAILY", "0-0"), ("TIMELINE_LIMIT_WEEKLY", "0-0"),
                     ("TIMELINE_LIMIT_MONTHLY", "0-0"), ("TIMELINE_LIMIT_QUARTERLY", "0-0"),
                     ("TIMELINE_MIN_AGE", "0")):
        c.vm.run(["snapper", "-c", cfg, "set-config", f"{key}={val}"], timeout=120)
    sid, sub = f"{PROD}:data@{victim}", vol_path(PROD, "data") + f"/.snapshots/{victim}/snapshot"
    rc, out, err = c.vm.run(["weedr", "service", "immutable", sid, "retention probe"], timeout=180)
    attrs = c.vm.run(["lsattr", "-d", sub], timeout=30)[1].split()[0]
    c.check("immutable sets i flag and registry record together",
            rc == 0 and "i" in attrs and "retention probe" in reg(c, PROD),
            f"rc={rc} attrs={attrs} {ev(out, err)}")
    rc, out, err = c.vm.run(["snapper", "-c", cfg, "cleanup", "timeline"], timeout=600)
    alive = [e["number"] for e in snap_entries(c, cfg)]
    aborted = (rc == 1 and "Deleting snapshot failed." in out + err
               and victim in alive and S["n1"] in alive)
    c.check("cleanup aborts on immutable snapshot; victim and pinned survive",
            aborted,
            f"rc={rc} alive={alive} victim={victim} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "mutable", sid], timeout=180)
    attrs = c.vm.run(["lsattr", "-d", sub], timeout=30)[1].split()[0]
    c.check("mutable clears flag and record",
            rc == 0 and "i" not in attrs and "retention probe" not in reg(c, PROD),
            f"rc={rc} attrs={attrs} {ev(out, err)}")
    rc, out, err = c.vm.run(["snapper", "-c", cfg, "cleanup", "timeline"], timeout=600)
    rows = snap_entries(c, cfg)
    kept = [e["number"] for e in rows if e.get("cleanup") == "timeline"]
    c.check("cleanup proceeds: victim reaped, pinned survives, timeline count shrank",
            rc == 0 and victim not in [e["number"] for e in rows]
            and marked(entry(c, cfg, S["n1"])) and len(kept) < len(timeline),
            f"rc={rc} kept={kept} {ev(out, err)}")
    rc, out, err = c.vm.run(["snapper", "-c", cfg, "cleanup", "number"], timeout=600)
    c.check("number cleanup keeps marked snapshot",
            rc == 0 and marked(entry(c, cfg, S["n1"])), f"rc={rc} {ev(out, err)}")


def lockwait(c):
    rc, out, err = c.vm.run(["soil", "storage", "--apply"], timeout=600)
    c.must(rc == 0, f"soil storage --apply rc={rc}: {ev(out, err)}")
    rc, out, err = c.vm.run(["systemctl", "daemon-reload"], timeout=120)
    c.must(rc == 0, f"daemon-reload rc={rc}: {ev(out, err)}")
    unit = host_read(c, "/etc/systemd/system/guarden-snapper-cleanup.service")
    c.must("flock -w 900 -E 75" in unit and "TimeoutStartSec=2h" in unit,
           f"installed cleanup unit is not the converged one: {ev(unit)}")
    cfg = f"{PROD}-data"
    for key, val in (("TIMELINE_LIMIT_DAILY", "0-0"), ("TIMELINE_LIMIT_WEEKLY", "0-0"),
                     ("TIMELINE_LIMIT_MONTHLY", "0-0"), ("TIMELINE_LIMIT_QUARTERLY", "0-0"),
                     ("TIMELINE_MIN_AGE", "0")):
        c.vm.run(["snapper", "-c", cfg, "set-config", f"{key}={val}"], timeout=120)
    before = {e["number"] for e in snap_entries(c, cfg) if e.get("cleanup") == "timeline"}
    rc, out, err = c.vm.run(["snapper", "-c", cfg, "create", "--cleanup-algorithm", "timeline",
                             "--description", "s5 lock wait probe"], timeout=300)
    c.must(rc == 0, f"lock wait probe snapshot rc={rc}: {ev(out, err)}")
    created = {e["number"] for e in snap_entries(c, cfg) if e.get("cleanup") == "timeline"}
    probe = max(created - before, default=0)
    c.must(probe and probe in created, f"no new timeline probe snapshot: {sorted(created)}")
    src, since_out, serr = c.vm.run(["date", "-d", "2 minutes ago", "+%Y-%m-%d %H:%M:%S"],
                                    timeout=30)
    since = since_out.strip()
    c.must(src == 0 and since, f"journal since stamp rc={src}: {ev(since_out, serr)}")
    holder, cleanup = "guarden-s5-lockholder.service", "guarden-snapper-cleanup.service"
    rc, out, err = c.vm.run(["systemd-run", f"--unit={holder}", "--collect",
                             "/usr/bin/flock", "/run/guarden/locks/snapshots.lock",
                             "/usr/bin/sleep", "infinity"], timeout=60)
    c.must(rc == 0, f"lock holder start rc={rc}: {ev(out, err)}")

    def journal():
        return c.vm.run(["journalctl", "-u", cleanup, "--since", since, "--no-pager"],
                        timeout=120)[1]

    def state():
        return c.vm.run(["systemctl", "show", cleanup, "-p", "ActiveState", "--value"],
                        timeout=60)[1].strip()

    c.must(c.wait_for(lambda: c.vm.run(["flock", "-n", "/run/guarden/locks/snapshots.lock",
                                        "/usr/bin/true"], timeout=60)[0] == 1, timeout=60),
           "the background holder never got snapshots.lock")
    c.vm.run(["systemctl", "start", "--no-block", cleanup], timeout=60)
    c.must(c.wait_for(lambda: "guarden-snapper-cleanup: " in journal(), timeout=300),
           f"the cleanup never reached a configuration: {ev(journal())}")
    time.sleep(40)
    waiting, said = state(), journal()
    c.vm.run(["systemctl", "stop", holder], timeout=60)
    c.check("cleanup still waits 40 s after it met the held lock",
            waiting == "activating" and "error:" not in said, f"{waiting} {ev(said)}")
    ended = c.wait_for(lambda: state() in ("inactive", "failed"), timeout=900)
    result = c.vm.run(["systemctl", "show", cleanup, "-p", "Result", "--value"],
                      timeout=60)[1].strip()
    alive = [e["number"] for e in snap_entries(c, cfg)]
    c.check("cleanup goes on when the lock is free and reaps the expired snapshot",
            ended and result == "success" and probe not in alive,
            f"result={result} probe={probe} alive={alive} {ev(journal())}")


def snapperd_reads(c, command):
    """Change a configuration while snapperd is down: it reads the file when it starts."""
    R(c, f"systemctl stop snapperd.service && {command}", f"snapperd down: {command}")


def unreadable(c):
    cfg, other, sid = f"{PROD}-data", f"{STG}-data", f"{PROD}:data@{S['n1']}"
    R(c, ["soil", "units", "--apply"], "soil units --apply", timeout=600)
    for unit in ("guarden-pin-sync", "guarden-snapshot"):
        R(c, ["systemctl", "start", f"{unit}.service"], f"{unit} runs", timeout=300)
    newest = snap_entries(c, cfg)[-1]["number"]
    for verb, want in (("pin", True), ("unpin", False)):
        rc, out, err = as_guarden(c, verb, f"{PROD}:data@{newest}")
        c.check(f"stakes {verb} as guarden changes the mark with no other command",
                rc == 0 and c.wait_for(lambda want=want: marked(entry(c, cfg, newest)) == want,
                                       timeout=60), f"rc={rc} {ev(out, err)}")
    marks = {e["number"]: marked(e) for e in snap_entries(c, cfg)}
    c.must(marks.get(S["n1"]), f"the pinned snapshot has no mark: {marks}")

    record = f"/var/lib/guarden/registry/{STG}.toml"
    R(c, f"cp -a {record} /root/kept.toml && echo 'not toml [' >> {record}", "a corrupt record")
    rc, out, err = c.vm.run(["weedr", "pin", "sync"], timeout=300)
    R(c, ["mv", "/root/kept.toml", record], "the record is back")
    c.check("pin sync over a corrupt record stops, and every mark stays",
            rc == 1 and STG in err
            and {e["number"]: marked(e) for e in snap_entries(c, cfg)} == marks,
            f"rc={rc} {ev(out, err)}")

    for key in ("DAILY", "WEEKLY", "MONTHLY", "QUARTERLY"):
        R(c, ["snapper", "-c", other, "set-config", f"TIMELINE_LIMIT_{key}=0-0"], f"no {key}")
    R(c, ["snapper", "-c", other, "set-config", "TIMELINE_MIN_AGE=0"], "no minimum age")
    R(c, ["snapper", "-c", other, "create", "--cleanup-algorithm", "timeline"], "expired snapshot")
    expired = snap_entries(c, other)[-1]["number"]
    config = f"/etc/snapper/configs/{cfg}"
    snapperd_reads(c, f"cp -a {config} /root/kept.config && "
                      f"sed -i 's#^SUBVOLUME=.*#SUBVOLUME=\"/etc/guarden\"#' {config}")
    for who, pinned in (("guarden", as_guarden(c, "pin", sid)),
                        ("root", c.vm.run(["stakes", "pin", sid], timeout=120))):
        rc, out, err = pinned
        c.check(f"stakes pin as {who} names the configuration that could not be read",
                rc == 1 and err.count("\n") == 1 and "could not be read" in err and cfg in err,
                f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "list", "--json"], timeout=300)
    c.must(rc == 0, f"service list rc={rc}: {ev(out, err)}")
    listed = {v["config"]: v["snapshots"] for svc in json.loads(out)["services"]
              for v in svc["volumes"]}
    c.check("service list says which snapshots it could not read",
            listed.get(cfg, "") is None and listed.get(other)
            and f"{cfg}  could not be read" in c.vm.run(["weedr", "service", "list"],
                                                        timeout=300)[1], ev(out, err))
    rc, out, err = c.vm.run(["weedr", "pin", "sync"], timeout=300)
    c.check("pin sync names the configuration and fails", rc == 1 and cfg in err,
            f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["systemctl", "start", "guarden-snapper-cleanup.service"], timeout=600)
    c.check("the cleanup fails at the broken configuration and still cleans the ones after it",
            rc != 0 and expired not in [e["number"] for e in snap_entries(c, other)],
            f"rc={rc} expired={expired} {ev(out, err)}")
    snapperd_reads(c, f"mv /root/kept.config {config}")
    c.check("no mark was lost while the configuration could not be read",
            {e["number"]: marked(e) for e in snap_entries(c, cfg)} == marks, str(marks))


def ladder(c):
    R(c, "btrfs subvolume create /srv/foreign && snapper -c foreign create-config /srv/foreign && "
         "snapper -c foreign set-config TIMELINE_LIMIT_DAILY=0-99", "a configuration of the admin")
    rc, out, err = c.vm.run(["soil", "storage", "--apply"], timeout=600)
    daily = {cfg: c.vm.run(f"snapper -c {cfg} get-config | grep '^TIMELINE_LIMIT_DAILY'",
                           timeout=60)[1].split()[-1:] for cfg in (f"{PROD}-data", "foreign")}
    c.check("soil storage puts the shipped limits back and leaves a foreign configuration alone",
            rc == 0 and daily == {f"{PROD}-data": ["0-7"], "foreign": ["0-99"]}
            and "configuration foreign is not guarden's" in out + err,
            f"rc={rc} {daily} {ev(out, err)}")
    rc, out, err = c.vm.run(["systemctl", "is-enabled", "snapper-cleanup.timer"], timeout=60)
    c.check("the distribution's own cleanup timer is disabled", out.strip() == "disabled",
            ev(out, err))
    R(c, "snapper -c foreign delete-config && btrfs subvolume delete /srv/foreign", "it is gone")


def failed_fork(c):
    registry = "/var/lib/guarden/registry"
    for stopped in (True, False):
        R(c, ["weedr", "service", "stop" if stopped else "start", STG], "staging before the fork",
          timeout=300)
        before = info(c, STG)
        R(c, ["chattr", "+i", registry], "no record can be written")
        rc, out, err = c.vm.run(["weedr", "service", "fork", STG], timeout=600)
        R(c, ["chattr", "-i", registry], "records can be written")
        after = info(c, STG)
        c.check(f"a fork that fails leaves a {'stopped' if stopped else 'running'} service so",
                rc == 1 and (running(c) == [] if stopped else after[0] and after != before),
                f"rc={rc} {before} {after} {running(c)} {ev(out, err)}")


def fork(c):
    rc, out, err = podman_as(c, PROD, "exec", f"{PROD}-web", "sh", "-c",
                             "printf 'shared\\n' > /data/shared.txt")
    c.must(rc == 0, f"production container writes shared.txt rc={rc}: {ev(out, err)}")
    R(c, ["weedr", "service", "snapshot", PROD], "production snapshot carrying shared.txt",
      timeout=300)
    pinned = {}
    for vol in ("data", "app-cache"):
        rows = snap_entries(c, f"{PROD}-{vol}")
        c.must(rows, f"no production {vol} snapshot to pin before fork")
        sid = f"{PROD}:{vol}@{rows[-1]['number']}"
        pinned[vol] = sid
        R(c, ["stakes", "pin", sid, "operator keep"], f"operator pin {sid} before fork",
          timeout=120)
    exec_write(c, STG, "vstage1", "vstage1", "bulk-before")
    rc, out, err = c.vm.run(["weedr", "service", "fork", STG], timeout=600)
    cloned = {k: int(v) for k, v in re.findall(rf"cloned {PROD}:([\w-]+)@(\d+)", out)}
    c.check("fork names cloned set and says it started staging again",
            rc == 0 and f"forked {STG} from {PROD}" in out and set(cloned) == {"data", "app-cache"}
            and f"started {STG} again" in out, f"rc={rc} {ev(out, err)}")
    got = {v: host_read(c, vol_path(STG, v) + "/data/marker") for v in ("data", "app-cache")}
    c.check("both state volumes carry production v1, not staging vstage1",
            got == {"data": "v1", "app-cache": "v1"}, str(got))
    ro = c.vm.run(["btrfs", "property", "get", vol_path(STG, "data"), "ro"], timeout=30)[1]
    c.check("staging data writable subvolume owned by staging, seed recorded",
            "false" in ro and owner_of(c, vol_path(STG, "data")) == STG
            and f'service = "{PROD}"' in reg(c, STG), ev(ro, reg(c, STG)))
    rc, out, err = c.vm.run(["weedr", "pin", "sync"], timeout=300)
    c.check("fork source snapshot wanted by staging, marked after sync",
            rc == 0 and marked(entry(c, f"{PROD}-data", cloned.get("data", -1))),
            f"rc={rc} cloned={cloned} {ev(out, err)}")
    text = wait_body(c, STG, ["data=v1", "cache=v1"])
    c.check("staging ran before the fork and serves forked v1 after it, on an empty bulk volume",
            "data=v1" in text and "cache=v1" in text and "bulk=bulk-vstage1" in text, ev(text))
    notes = {vol: host_read(c, f"/var/lib/guarden/stakes/{sid}")
             for vol, sid in pinned.items()}
    shared_owner = owner_of(c, vol_path(STG, "data") + "/data/shared.txt")
    rc, out, err = podman_as(c, STG, "exec", f"{STG}-web", "sh", "-c",
                             "printf 'more\\n' >> /data/shared.txt")
    shared = host_read(c, vol_path(STG, "data") + "/data/shared.txt")
    c.check("operator pins on the fork source survive the fork with their note",
            notes == {"data": "operator keep", "app-cache": "operator keep"}, str(notes))
    c.check("file written by a non-root container user in production is staging-owned "
            "in the fork and writable from the staging container",
            shared_owner == STG and rc == 0 and shared == "shared\nmore",
            f"owner={shared_owner} rc={rc} shared={shared!r} {ev(out, err)}")
    before_all = {(svc, vol): max((e["number"] for e in snap_entries(c, f"{svc}-{vol}")),
                                  default=0)
                  for svc in (PROD, STG) for vol in ("data", "app-cache")}
    rc, out, err = c.vm.run(["weedr", "service", "snapshot", "--all"], timeout=600)
    made = {(s, v): int(n) for s, v, n in re.findall(r"snapshotted ([\w-]+):([\w-]+)@(\d+)", out)}
    c.check("snapshot --all makes a new id for both services, every state volume",
            rc == 0
            and set(made) == {(s, v) for s in (PROD, STG) for v in ("data", "app-cache")}
            and all(made[k] > before_all[k] for k in made),
            f"rc={rc} made={made} before={before_all} {ev(out, err)}")
    data_before = max(e["number"] for e in snap_entries(c, f"{PROD}-data"))
    R(c, ["weedr", "service", "stop", PROD], "production stopped to break its first volume",
      timeout=300)
    broken = vol_path(PROD, "app-cache") + ".broken34"
    c.vm.run(["mv", vol_path(PROD, "app-cache"), broken], timeout=30)
    rc, out, err = c.vm.run(["weedr", "service", "snapshot", "--all"], timeout=600)
    one = c.vm.run(["weedr", "service", "snapshot", PROD], timeout=300)
    c.vm.run(["mv", broken, vol_path(PROD, "app-cache")], timeout=30)
    R(c, ["weedr", "service", "start", PROD], "production restarted after snapshot --all",
      timeout=300)
    made = {(s, v): int(n) for s, v, n in re.findall(r"snapshotted ([\w-]+):([\w-]+)@(\d+)", out)}
    data_new = max((e["number"] for e in snap_entries(c, f"{PROD}-data")), default=0)
    errors_out = [ln for ln in (out + err).splitlines() if ln.startswith("error:")]
    c.check("snapshot --all continues past a broken first volume, exits 1 and names it, and "
            "the second volume gets its snapshot",
            rc == 1 and len(errors_out) == 1 and f"{PROD}:app-cache" in errors_out[0]
            and (STG, "data") in made and (STG, "app-cache") in made
            and (PROD, "app-cache") not in made and made.get((PROD, "data"), 0) > data_before,
            f"rc={rc} made={made} errors={errors_out} {ev(out, err)}")
    c.check("so does the snapshot of that one service, and the record has the number",
            one[0] == 1 and f"{PROD}:app-cache" in one[2] and data_new == made[PROD, "data"] + 1
            and f"snapshotted {PROD}:data@{data_new}" in one[1]
            and f"snapshots = {data_new}" in reg(c, PROD), ev(*one[1:], reg(c, PROD)))
    failed_fork(c)


def numbers(c, svc):
    return {vol: [e["number"] for e in snap_entries(c, f"{svc}-{vol}")]
            for vol in ("data", "app-cache")}


def on_disk(c, svc):
    return {vol: sorted(int(n) for n in c.vm.run(["ls", vol_path(svc, vol) + "/.snapshots"],
                                                 timeout=30)[1].split())
            for vol in ("data", "app-cache")}


def rollback(c):
    first = snapshot_moment(c)
    time.sleep(1)
    exec_write(c, STG, "v2", "v2", "bulk-v2")
    rc, out, err = c.vm.run(["weedr", "service", "snapshot", STG], timeout=300)
    c.must(rc == 0, f"staging snapshot rc={rc}: {ev(out, err)}")
    data_snaps = snap_entries(c, f"{STG}-data")
    cache_snaps = snap_entries(c, f"{STG}-app-cache")
    c.must(data_snaps, f"no snapshots in snapper config {STG}-data for rollback step")
    c.must(cache_snaps, f"no snapshots in snapper config {STG}-cache for rollback step")
    s1, s2 = data_snaps[-1], cache_snaps[-1]
    when, number = max(str(s1["date"]), str(s2["date"])).strip(), s1["number"]
    exec_write(c, STG, "v3", "v3", "bulk-v3")
    before = numbers(c, STG)
    rc, out, err = c.vm.run(["weedr", "service", "rollback", STG, "--to", "41"], timeout=120)
    c.check("rollback --to a number refused rc=2 naming time",
            rc == 2 and "time" in out + err, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "rollback", STG, "--to", when], timeout=600)
    got = {v: host_read(c, vol_path(STG, v) + "/data/marker") for v in ("data", "app-cache")}
    bulk = host_read(c, vol_path(STG, "chainstate") + "/bulkmarker")
    c.check("rollback restores state volumes to v2",
            rc == 0 and f"rolled {STG} back to" in out and f"data@{number}" in out
            and got == {"data": "v2", "app-cache": "v2"},
            f"rc={rc} got={got} {ev(out, err)}")
    c.check("the snapshots are those of before the rollback, listed and on the disk",
            numbers(c, STG) == before == on_disk(c, STG),
            f"before={before} listed={numbers(c, STG)} there={on_disk(c, STG)}")
    c.check("bulk marker still bulk-v3 after rollback (bulk untouched)",
            bulk == "bulk-v3", f"bulk={bulk}")
    rc, out, err = c.vm.run(["weedr", "service", "rollback", PROD, "--to", when], timeout=120)
    c.check("rollback on gated production refused rc=1, production untouched",
            rc == 1 and "gated" in out + err
            and host_read(c, vol_path(PROD, "data") + "/data/marker") == "v1",
            f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "rollback", STG, "--to", first], timeout=600)
    text = wait_body(c, STG, ["data=v1", "bulk=bulk-v3"], timeout=120)
    c.check("a second rollback reaches a snapshot older than the first one, and staging serves it",
            rc == 0 and "data=v1" in text and "cache=v1" in text
            and f"started {STG} again" in out, f"rc={rc} {ev(out, err, text)}")


def running(c):
    return podman_as(c, STG, "ps", "--format", "{{.Names}}")[1].split()


def snapshot_moment(c):
    rc, out, err = c.vm.run(["weedr", "service", "snapshot", STG], timeout=300)
    c.must(rc == 0, f"staging snapshot rc={rc}: {ev(out, err)}")
    newest = [snap_entries(c, f"{STG}-{vol}")[-1] for vol in ("data", "app-cache")]
    return max(str(e["date"]) for e in newest).strip()


def undone(c):
    when = snapshot_moment(c)
    exec_write(c, STG, "v4", "v4", "bulk-v4")
    held = vol_path(STG, "data")
    R(c, ["mount", "--bind", held, held], "a mount holds the data volume in its place")
    before = info(c, STG)[1]
    rc, out, err = c.vm.run(["weedr", "service", "rollback", STG, "--to", when], timeout=600)
    text = wait_body(c, STG, ["data=v4", "cache=v4"], timeout=120)
    asides = c.vm.run(["ls", "-A", f"{HOME}{STG}/state"], timeout=30)[1].split()
    c.check("a rollback that cannot move the second volume is undone and staging runs again",
            rc == 1 and err.count("error:") == 1 and held in err and "warning:" not in err
            and "data=v4" in text and "cache=v4" in text and info(c, STG)[1] != before,
            f"rc={rc} {ev(out, err, text)} state={asides}")
    unit = f"{HOME}{STG}/home/.config/containers/systemd/web.container"
    named = kit.image_ref(c, STG)
    R(c, ["sed", "-i", "s#^Image=.*#Image=localhost/no-such-image:latest#", unit],
      "staging can no longer start")
    rc, out, err = c.vm.run(["weedr", "service", "rollback", STG, "--to", when], timeout=600)
    said = [ln for ln in err.splitlines() if ln.startswith(("warning:", "error:"))]
    c.check("a failed restart of the undo is one warning with the start command, and the "
            "first error stays the error",
            rc == 1 and len(said) == 2 and said[0].startswith(f"warning: {STG} does not run")
            and f"weedr service start {STG}" in said[0] and said[1].startswith("error:")
            and held in said[1], f"rc={rc} {ev(out, err)}")
    R(c, ["umount", "-l", held], "the mount is gone")
    R(c, ["sed", "-i", f"s#^Image=.*#Image={named}#", unit],
      "staging can start again")
    got = {v: host_read(c, vol_path(STG, v) + "/data/marker") for v in ("data", "app-cache")}
    c.check("both volumes hold what they held", got == {"data": "v4", "app-cache": "v4"}, str(got))
    R(c, ["weedr", "service", "stop", STG], "staging is stopped by the operator", timeout=300)
    rc, out, err = c.vm.run(["weedr", "service", "rollback", STG, "--to", when], timeout=600)
    c.check("a rollback of a stopped service leaves it stopped and says how to start it",
            rc == 0 and running(c) == [] and "stays stopped" in out
            and f"weedr service start {STG}" in out, f"rc={rc} {ev(out, err)} {running(c)}")
    R(c, ["weedr", "service", "start", STG], "staging starts", timeout=300)
    text = wait_body(c, STG, ["data=v1", "cache=v1"])
    c.check("and serves the rolled-back data", "data=v1" in text and "cache=v1" in text, ev(text))


def killed(c):
    when = snapshot_moment(c)
    back = ["weedr", "service", "rollback", STG, "--to", when]
    for renames in range(1, 7):
        now, verb = f"k{renames}", ["service", "fork", STG] if renames == 1 else back[1:]
        exec_write(c, STG, now, now, f"bulk-{now}")
        before, pinned = numbers(c, STG), as_guarden(c, "list")[1].count("a pin file")
        rc, out, err = c.vm.run(["python3", "-c", KILL_AFTER, str(renames), *verb], timeout=600)
        c.check(f"a {verb[1]} that is killed leaves no pin",
                as_guarden(c, "list")[1].count("a pin file") == pinned, as_guarden(c, "list")[1])
        c.check(f"{verb[1]} killed after rename {renames}: the swap is on record, nothing runs",
                rc == 137 and "[swap]" in reg(c, STG) and running(c) == [],
                f"rc={rc} {ev(out, err, reg(c, STG))} {running(c)}")
        want = [f"data={now}", f"cache={now}", f"bulk=bulk-{now}"]
        if renames == 3:
            rc, out, err = c.vm.run(["weedr", "service", "snapshot", STG], timeout=300)
            c.check("a half-swapped service is not snapshotted",
                    rc == 1 and "cut off" in err, f"rc={rc} {ev(out, err)}")
            boot = kit.boot_id(c)
            c.vm.run("nohup systemctl reboot >/dev/null 2>&1 & echo rebooting", timeout=30)
            kit.wait_new_boot(c, boot)
            c.must(c.vm.wait_ready(deadline=600), "VM never came back after reboot")
            text = wait_body(c, PROD, ["data=v1"], timeout=300)
            c.check("a reboot starts production and not the half-swapped staging",
                    "data=v1" in text and running(c) == [], f"{ev(text)} {running(c)}")
        if renames == 2:
            rc, out, err, _ = next_poke(c, "main", data_tree("vstage2"))
            want.append("version=vstage2")
        elif renames == 4:
            rc, out, err = c.vm.run(back, timeout=600)
            c.check("the next rollback takes the killed one back, and then rolls back",
                    rc == 0 and "was cut off" in err and "stays stopped" in out
                    and "[swap]" not in reg(c, STG), f"rc={rc} {ev(out, err)}")
            want = ["data=v1", "cache=v1", "bulk=bulk-k4"]
            rc, out, err = c.vm.run(["weedr", "service", "start", STG], timeout=300)
        else:
            rc, out, err = c.vm.run(["weedr", "service", "start", STG], timeout=300)
            c.check(f"killed after rename {renames}: the start says what it took back",
                    "was cut off" in err, ev(out, err))
        text = wait_body(c, STG, want)
        c.check(f"killed after rename {renames}: one command brings back data of one time",
                rc == 0 and all(m in text for m in want) and "[swap]" not in reg(c, STG),
                f"rc={rc} want={want} {ev(out, err, text)}")
        c.check(f"killed after rename {renames}: and every snapshot is there",
                numbers(c, STG) == before == on_disk(c, STG),
                f"before={before} listed={numbers(c, STG)} there={on_disk(c, STG)}")
    wants = f"{HOME}{STG}/home/.config/systemd/user/default.target.wants"
    c.check("and staging starts at boot again",
            "web.service" in c.vm.run(["ls", wants], timeout=30)[1],
            ev(*c.vm.run(["ls", "-l", wants], timeout=30)[1:]))


def missing(c):
    before = sorted(x for x in c.vm.run(["ls", "-A", f"{HOME}{STG}/state"], timeout=30)[1].split()
                    if ".replaced." in x)
    for e in snap_entries(c, f"{PROD}-app-cache"):
        c.vm.run(["snapper", "-c", f"{PROD}-app-cache", "delete", str(e["number"])], timeout=300)
    rc, out, err = c.vm.run(["weedr", "service", "fork", STG, "--from",
                             f"{PROD}@{S['n1_date']}"], timeout=300)
    after = sorted(x for x in c.vm.run(["ls", "-A", f"{HOME}{STG}/state"], timeout=30)[1].split()
                   if ".replaced." in x)
    got = {v: host_read(c, vol_path(STG, v) + "/data/marker") for v in ("data", "app-cache")}
    c.check("fork to time with cache snapshots deleted refused naming cache, nothing moved",
            rc == 1 and "app-cache" in out + err and snap_entries(c, f"{PROD}-app-cache") == []
            and got == {"data": "k6", "app-cache": "k6"} and after == before,
            f"rc={rc} got={got} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "snapshot", STG], timeout=300)
    c.must(rc == 0, f"staging snapshot for rollback refusal rc={rc}: {ev(out, err)}")
    data_entries = snap_entries(c, f"{STG}-data")
    cache_entries = snap_entries(c, f"{STG}-app-cache")
    when = str(data_entries[-1].get("date", "")).strip() if data_entries else ""
    if not when and cache_entries:
        when = str(cache_entries[-1].get("date", "")).strip()
    c.must(when, f"no staging snapshot dates for rollback refusal: "
                 f"data={len(data_entries)} cache={len(cache_entries)}")
    marks_before = {v: host_read(c, vol_path(STG, v) + "/data/marker")
                    for v in ("data", "app-cache")}
    for e in cache_entries:
        c.vm.run(["snapper", "-c", f"{STG}-app-cache", "delete", str(e["number"])], timeout=300)
    rc, out, err = c.vm.run(["weedr", "service", "rollback", STG, "--to", when],
                            timeout=300)
    marks_after = {v: host_read(c, vol_path(STG, v) + "/data/marker")
                   for v in ("data", "app-cache")}
    c.check("rollback to time with no cache snapshot refused naming cache, markers unchanged",
            rc == 1 and "app-cache" in out + err and marks_after == marks_before,
            f"rc={rc} before={marks_before} after={marks_after} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "fork", STG], timeout=600)
    c.check("plain fork afterwards takes fresh prod snapshots and re-seeds",
            rc == 0 and f"forked {STG} from {PROD}" in out, f"rc={rc} {ev(out, err)}")


def named_volume(c):
    """A volume the manifest starts to declare, while podman holds the data under its name."""
    c.must(podman_as(c, STG, "volume", "create", "legacy")[0] == 0, "no podman volume")
    at = podman_as(c, STG, "volume", "inspect", "-f", "{{.Mountpoint}}", "legacy")[1].strip()
    R(c, f"echo kept > {at}/marker", "the podman volume holds data")
    files = data_tree("vlegacy")
    files[".guarden/service.yml"] = files[".guarden/service.yml"].replace(
        "  - app-cache\n", "  - app-cache\n  - legacy\n")
    files[".guarden/quadlet/web.container"] += "Volume=legacy:/legacy\n"
    before = reg(c, STG)
    rc, out, err, _ = next_poke(c, "main", files)
    c.check("a declared volume does not take the place of podman's volume of that name",
            rc == 2 and "under another name" in out + err and reg(c, STG) == before
            and host_read(c, f"{at}/marker") == "kept", f"rc={rc} {ev(out, err)}")
    podman_as(c, STG, "volume", "rm", "legacy")


def killed_before_volumes(c):
    name = "dataapp-preview/feature/w"
    rc, out, err = c.vm.run(["python3", "-c", KILL_BEFORE, "volumes.create_state", "service",
                             "add", name, "--from", STG], timeout=600)
    record = reg(c, "dataapp-preview")
    c.must(rc == 137 and "unseeded" in record and "[state" not in record,
           f"the creation was not killed before its volumes: rc={rc} {ev(out, err, record)}")
    rc, out, err, _ = next_poke(c, "feature/w", data_tree("vprev"))
    record, root = reg(c, "dataapp-preview"), HOME + "dataapp-preview/instances"
    data = c.vm.run(f"cat {root}/*/state/data/data/marker", timeout=30)[1].strip()
    c.check("the next deploy gives a creation killed before its volumes all of them, seeded (#81)",
            rc == 0 and data == "v1" and "unseeded" not in record
            and all(f"[{vol}]" in record
                    for vol in ("state.data", "state.app-cache", "bulk.chainstate")),
            f"rc={rc} data={data} {ev(out, err, record)}")
    R(c, ["weedr", "service", "remove", name], "remove that preview", timeout=300)


def preview(c):
    named_volume(c)
    killed_before_volumes(c)
    name = "dataapp-preview/feature/x"
    rc, out, err = c.vm.run(["python3", "-c", KILL_BEFORE, "lineage.seed_new", "service", "add",
                             name, "--from", STG], timeout=600)
    c.must(rc == 137, f"the creation was not killed before its seeding: rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "start", name], timeout=300)
    c.check("a preview whose creation was killed before its seeding does not start empty",
            rc == 1 and "was not seeded" in err, f"rc={rc} {ev(out, err)}")
    stg_bulk = host_read(c, vol_path(STG, "chainstate") + "/bulkmarker")
    rc, out, err, _ = next_poke(c, "feature/x", data_tree("vprev"))
    c.must(rc == 0, f"preview poke rc={rc}: {ev(out, err)}")
    root = HOME + "dataapp-preview/instances"
    names = c.vm.run(["ls", "-A", root], timeout=30)[1].split()
    inst = f"{root}/{names[0]}" if names else root + "/missing"
    got = {v: host_read(c, f"{inst}/state/{v}/data/marker") for v in ("data", "app-cache")}
    rc_b, _, _ = c.vm.run(["btrfs", "subvolume", "show", inst + "/bulk/chainstate"], timeout=60)
    bulk = host_read(c, inst + "/bulk/chainstate/bulkmarker")
    c.check("the next deploy seeds it from what staging holds since its rollback; "
            "bulk empty subvolume, preview-owned",
            len(names) == 1 and got == {"data": "v1", "app-cache": "v1"} and rc_b == 0
            and bulk == "bulk-vprev" and bulk != stg_bulk
            and owner_of(c, inst + "/state/data") == "dataapp-preview",
            f"names={names} got={got} bulk={bulk} stg_bulk={stg_bulk} rc_b={rc_b}")
    rc, out, err = c.vm.run(["weedr", "service", "rollback", name, "--to",
                             "2099-01-01T00:00:00Z"], timeout=120)
    kept = {v: host_read(c, f"{inst}/state/{v}/data/marker") for v in ("data", "app-cache")}
    c.check("rollback of a preview refused rc=2, nothing moved",
            rc == 2 and "not snapshotted" in err and kept == got
            and ".replaced." not in c.vm.run(["ls", inst + "/state"], timeout=30)[1],
            f"rc={rc} kept={kept} {ev(out, err)}")
    for source, extra, want in ((PROD, ["--from", PROD], "shared"), (STG, [], "shared\nmore")):
        rc, out, err = c.vm.run(["weedr", "service", "fork", name, *extra], timeout=600)
        shared = host_read(c, f"{inst}/state/data/data/shared.txt")
        c.check(f"fork of a preview {' '.join(extra)} takes the data of {source}",
                rc == 0 and f"forked {name} from {source}" in out and shared == want,
                f"rc={rc} shared={shared!r} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "remove", name],
                            timeout=300)
    gone = c.vm.run(["test", "!", "-e", inst], timeout=30)[0]
    text = wait_body(c, STG, ["data=v1"], timeout=90)
    c.check("instance removed, staging untouched and serving",
            rc == 0 and gone == 0 and "data=v1" in text, f"rc={rc} {ev(out, err, text)}")


def fixture_tree(name):
    root = REPO / "fixtures" / "projects" / name
    return {str(p.relative_to(root)): p.read_text().replace("postgres:17", "postgres:17-alpine")
            for p in sorted(root.rglob("*")) if p.is_file()}


def pg_ready(c, svc):
    def probe():
        return podman_as(c, svc, "exec", f"{svc}-db", "pg_isready", "-U", "postgres")[0] == 0
    return c.wait_for(probe, timeout=240)


def pg_sql(c, svc, db, sql):
    return podman_as(c, svc, "exec", f"{svc}-db", "psql", "-U", "postgres", "-d", db,
                     "-v", "ON_ERROR_STOP=1", "-c", sql)


def grant_key(c, project):
    key = c.vm.workdir / f"{project}_key"
    if not key.exists():
        rc, out, err = kit.local_run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                                      "-C", project, "-f", str(key)])
        c.must(rc == 0, f"ssh-keygen {project} rc={rc}: {ev(out, err)}")
    pub = Path(str(key) + ".pub").read_text().strip()
    R(c, ["weedr", "project", "add", project, "--repository",
          f"https://example.invalid/{project}.git", "--environments",
          "main=staging,release=production"], f"project add {project}", timeout=120)
    R(c, ["weedr", "project", "grant", project, pub], f"project grant {project}", timeout=120)
    return key


@contextlib.contextmanager
def planted(c, svc, path, target):
    """The service puts a link to `target` in the place of a directory of its own."""
    R(c, ["runuser", "-u", svc, "--", "sh", "-c",
          f"mv {path} {path}.kept && ln -s {target} {path}"], f"a link at {path}")
    yield
    R(c, ["runuser", "-u", svc, "--", "sh", "-c", f"rm {path} && mv {path}.kept {path}"],
      f"no link at {path}")


def clone(c):
    pgkey = grant_key(c, "postgres")
    pgdkey = grant_key(c, "pgdual")
    rc, out, err, _ = (*c.vm.poke(pgkey, "release", f"{0xB2001:07x}",
                                  tree(fixture_tree("postgres"))), "x")
    c.must(rc == 0, f"postgres poke rc={rc}: {ev(out, err)}")
    c.must(pg_ready(c, PG), "postgres production never ready")
    sql = ("CREATE TABLE ir_mail_server (id serial primary key, smtp_host text, smtp_pass text); "
           "CREATE TABLE ir_config_parameter (id serial primary key, key text, value text); "
           "INSERT INTO ir_mail_server (smtp_host, smtp_pass) "
           "VALUES ('smtp.prod.example.com', 'ProdSmtpSecret'); "
           "INSERT INTO ir_config_parameter (key, value) VALUES "
           "('mail.default.from', 'prod-mailer@example.com'), "
           "('ir.config_parameter', 'kept-value')")
    rc, out, err = pg_sql(c, PG, "postgres", sql)
    c.must(rc == 0, f"plant rows rc={rc}: {ev(out, err)}")
    rc, out, err, _ = (*c.vm.poke(pgdkey, "main", f"{0xB2002:07x}",
                                  tree(fixture_tree("pgdual"))), "x")
    c.must(rc == 0, f"pgdual poke rc={rc}: {ev(out, err)}")
    c.must(pg_ready(c, PGSTG), "pgdual staging never ready")
    cfg = f"{PG}-pgdata"
    rc, out, err = c.vm.run(["snapper", "-c", cfg, "create", "--cleanup-algorithm", "number",
                             "--description", "the clone source"], timeout=300)
    c.must(rc == 0, f"snapper create clone source rc={rc}: {ev(out, err)}")
    rows = snap_entries(c, cfg)
    c.must(rows, "no snapshots listed after create for clone source")
    n = rows[-1]["number"]
    rc, out, err = c.vm.run(["stakes", "pin", f"{PG}:pgdata@{n}", "clone source"], timeout=120)
    c.must(rc == 0, f"stakes pin clone source rc={rc}: {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "pin", "sync"], timeout=300)
    c.check("clone source number snapshot pinned and marked",
            rc == 0 and marked(entry(c, cfg, n)), f"n={n} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "clone", "snapshot", f"{PG}:pgdata@{n}", "--as",
                             "../escape"], timeout=600)
    c.check("a clone name that is a path is refused rc=2 and nothing is made",
            rc == 2 and c.vm.run(["test", "!", "-e", f"{HOME}{PG}/escape"], timeout=30)[0] == 0,
            f"rc={rc} {ev(out, err)}")
    state = f"{HOME}{PG}/state"
    for path in (state, f"{state}/pgdata", f"{state}/pgdata/.snapshots"):
        with planted(c, PG, path, path.replace(PG, PROD).replace("pgdata", "data")):
            rc, out, err = c.vm.run(["weedr", "clone", "snapshot", f"{PG}:pgdata@{n}", "--as",
                                     "planted"], timeout=600)
        c.check(f"clone snapshot refuses a link at {path}", rc == 1 and path in err,
                f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "clone", "snapshot", f"{PG}:pgdata@{n}", "--as",
                             "pgclone"], timeout=600)
    clone_dir = f"{HOME}{PG}/clones/pgclone"
    ro = c.vm.run(["btrfs", "property", "get", clone_dir, "ro"], timeout=30)[1]
    mode = c.vm.run(["stat", "-c", "%a", clone_dir], timeout=30)[1].strip()
    _, names, _ = podman_as(c, PG, "ps", "--format", "{{.Names}}")
    no_reg = c.vm.run(["test", "!", "-e", "/var/lib/guarden/registry/pgclone.toml"], timeout=30)[0]
    c.check("clone writable 0700 subvolume in prod clones/, container running, no service",
            rc == 0 and "false" in ro and mode == "700" and "pgclone" in names and no_reg == 0
            and owner_of(c, clone_dir) == PG, f"rc={rc} ro={ro.strip()} mode={mode} {ev(out, err)}")
    dump = f"{HOME}{PGSTG}/bulk/bulk/clone.sql"
    rc, out, err = c.vm.run(["weedr", "clone", "dump", PGSTG, "--db", "postgres", "--out",
                             "clone.sql", "--from", f"{PG}:pgclone"], timeout=600)
    c.check("dump from clone container lands in staging bulk, secret present",
            rc == 0 and "ProdSmtpSecret" in cat(c, dump), f"rc={rc} {ev(out, err)}")
    raw = kit.hashed(c, f"sha256sum {dump}")
    rc, out, err = c.vm.run(["weedr", "clone", "transform", PGSTG, "--from", "clone.sql",
                             "--out", "clone.sql"], timeout=600)
    c.check("a transform onto its own source is refused rc=2 and the dump is unchanged",
            rc == 2 and kit.hashed(c, f"sha256sum {dump}") == raw, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "clone", "transform", PGSTG, "--from", "clone.sql",
                             "--out", "scrubbed.sql"], timeout=600)
    scrubbed = cat(c, f"{HOME}{PGSTG}/bulk/bulk/scrubbed.sql")
    c.check("transform reports removals; scrubbed loses secret+mail row, keeps kept row",
            rc == 0 and "ir_mail_server" in out and "ProdSmtpSecret" not in scrubbed
            and "mail.default.from" not in scrubbed and "kept-value" in scrubbed
            and "ProdSmtpSecret" in cat(c, dump), f"rc={rc} {ev(out, err)}")
    rc, out, err = pg_sql(c, PGSTG, "postgres", "CREATE DATABASE restored")
    c.must(rc == 0, f"create restored rc={rc}: {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "clone", "load", PGSTG, "--db", "restored", "--from",
                             "scrubbed.sql"], timeout=600)
    def count(q):
        rc3, out3, err3 = podman_as(c, PGSTG, "exec", f"{PGSTG}-db", "psql", "-U", "postgres",
                                   "-d", "restored", "-tAc", q)
        return out3.strip() if rc3 == 0 else f"error rc={rc3}: {ev(out3, err3)}"
    counts = tuple(count(q) for q in (
        "select count(*) from ir_mail_server",
        "select count(*) from ir_config_parameter where key='mail.default.from'",
        "select count(*) from ir_config_parameter where key='ir.config_parameter'"))
    c.check("staging restored db answers: scrubbed empty, kept row intact",
            rc == 0 and counts == ("0", "0", "1"), f"rc={rc} counts={counts} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "clone", "remove", PG, "--as", "pgclone"], timeout=600)
    _, names, _ = podman_as(c, PG, "ps", "--format", "{{.Names}}")
    snap_ro = c.vm.run(["btrfs", "property", "get",
                        f"{HOME}{PG}/state/pgdata/.snapshots/{n}/snapshot", "ro"], timeout=30)[1]
    gone = c.vm.run(["test", "!", "-e", clone_dir], timeout=30)[0]
    c.check("clone remove deletes clone+container; source snapshot still ro and marked",
            rc == 0 and gone == 0 and "pgclone" not in names and "true" in snap_ro
            and marked(entry(c, cfg, n)), f"rc={rc} {ev(out, err)}")
    stray = f"{HOME}{PG}/state/pgdata/PG_VERSION"
    R(c, ["runuser", "-u", PG, "--", "sh", "-c", f"echo kept > {stray}"],
      "data at the root of the volume, where an older guarden had it")
    files = fixture_tree("postgres")
    files["README.md"] = "a second revision\n"
    rc, out, err = c.vm.poke(pgkey, "release", f"{0xB2003:07x}", tree(files))
    c.check("a deploy over data at the root of a volume is refused by name and moves nothing",
            rc == 1 and "state volume pgdata" in out + err and host_read(c, stray) == "kept",
            f"rc={rc} {ev(out, err)}")
    R(c, ["rm", stray], "the stray data is gone")


def lost_record(c):
    exec_write(c, STG, "v6", "v6", "bulk-v6")
    record = f"/var/lib/guarden/registry/{STG}.toml"
    R(c, ["mv", record, "/root/lost-record.toml"], "the record of staging is lost")
    rc, out, err, _ = next_poke(c, "main", data_tree("vstage6"))
    text = wait_body(c, STG, ["version=vstage6"])
    c.check("a deploy that finds volumes and no record never seeds over them",
            rc == 0 and f"forked {STG}" not in out
            and all(m in text for m in ("data=v6", "cache=v6", "bulk=bulk-v6")),
            f"rc={rc} {ev(out, err, text)}")


def scripted_purge(c, answer):
    return c.vm.run(["script", "-qec", shlex.join(["weedr", "service", "purge", STG]),
                     "/dev/null"], input=answer, timeout=300)


def planted_links(c):
    when = snapshot_moment(c)
    state = f"{HOME}{STG}/state"

    def production():
        return (host_read(c, vol_path(PROD, "data") + "/data/marker"),
                [snap_entries(c, f"{PROD}-{vol}") for vol in ("data", "app-cache")],
                c.vm.run(["snapper", "-c", f"{PROD}-data", "get-config"], timeout=60)[1],
                c.vm.run(["snapper", "list-configs"], timeout=60)[1])

    before = production()
    verbs = {
        "snapshot": ["service", "snapshot", STG], "fork": ["service", "fork", STG],
        "rollback": ["service", "rollback", STG, "--to", when],
        "remove": ["service", "remove", STG],
    }
    for path in (f"{state}/data", state, f"{state}/data/.snapshots"):
        with planted(c, STG, path, path.replace(STG, PROD)):
            for verb, argv in verbs.items():
                rc, out, err = c.vm.run(["weedr", *argv], timeout=600)
                c.check(f"{verb} refuses a link at {path}", rc == 1 and path in err,
                        f"rc={rc} {ev(out, err)}")
            rc, out, err = scripted_purge(c, STG + "\n")
            c.check(f"purge refuses a link at {path}", rc == 1 and path in out + err,
                    f"rc={rc} {ev(out, err)}")
    c.check("nothing of production changed", production() == before, str(before))
    R(c, ["weedr", "service", "fork", STG], "a fork works once the links are gone", timeout=600)


def purge(c):
    snapshot_moment(c)
    pin = f"{STG}:data@{snap_entries(c, f'{STG}-data')[-1]['number']}"
    R(c, ["stakes", "pin", pin], "a snapshot of staging is pinned before the purge", timeout=120)
    payload = vol_path(STG, "data") + "/data/payload.bin"
    rc, out, err = c.vm.run(["runuser", "-u", STG, "--", "dd", "if=/dev/urandom", f"of={payload}",
                             "bs=1M", "count=8"], timeout=120)
    c.must(rc == 0, f"dd payload rc={rc}: {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "purge", STG], input="", timeout=120)
    alive = c.vm.run(["test", "-e", vol_path(STG, "data")], timeout=30)[0]
    c.check("purge without terminal refused, volumes survive",
            rc == 1 and "terminal" in out + err and alive == 0, f"rc={rc} {ev(out, err)}")

    for answer, label in (("", "end of input"), ("\n", "an empty line"),
                          ("yes\n", "yes"), ("dataapp\n", "a wrong name")):
        rc_a, out_a, err_a = scripted_purge(c, answer)
        alive = c.vm.run(["test", "-e", vol_path(STG, "data")], timeout=30)[0]
        c.check(f"purge answered with {label} refused rc=2, volumes survive",
                rc_a == 2 and "error:" in out_a + err_a and alive == 0,
                f"rc={rc_a} {ev(out_a, err_a)}")
    rc, out, err = c.vm.run(["python3", "-c", KILL_AFTER, "1", "service", "rollback", STG,
                             "--to", snapshot_moment(c)], timeout=600)
    c.must(rc == 137, f"the rollback before the purge was not killed: rc={rc} {ev(out, err)}")
    rc, out, err = scripted_purge(c, STG + "\n")
    gone = all(c.vm.run(["test", "!", "-e", p], timeout=30)[0] == 0 for p in
               (vol_path(STG, "data"), vol_path(STG, "app-cache"), vol_path(STG, "chainstate"),
                payload))
    rc_cfgs, cfgs, err_cfgs = c.vm.run(["snapper", "list-configs"], timeout=120)
    c.must(rc_cfgs == 0, f"snapper list-configs rc={rc_cfgs}: {ev(cfgs, err_cfgs)}")
    left = [p for p in (f"{HOME}{STG}", f"/var/lib/guarden/cloning/{STG}",
                        f"/var/lib/guarden/registry/{STG}.toml",
                        f"/etc/guarden/services/{STG}", f"/etc/guarden/creds/{STG}",
                        f"/var/lib/guarden/stakes/{pin}")
            if c.vm.run(["test", "!", "-e", p], timeout=30)[0] != 0]
    user = c.vm.run(["id", "-u", STG], timeout=30)[0]
    c.check("purge after a killed rollback leaves no tree, clone, record, grant, pin or user",
            not left and user != 0, f"left={left} id_rc={user}")
    rc_sync, out_sync, err_sync = c.vm.run(["weedr", "pin", "sync"], timeout=300)
    rc_again, out_again, err_again = c.vm.run(["weedr", "pin", "sync"], timeout=300)
    c.check("pin sync after the purge releases the marks of its seeds, then never names it",
            rc_sync == 0 and STG not in err_sync
            and rc_again == 0 and STG not in out_again + err_again,
            f"rc={rc_sync},{rc_again} {ev(out_sync, err_sync, out_again, err_again)}")
    c.check("purge destroys staging volumes (with payload) and snapper configs",
            rc == 0 and gone and f"{STG}-data" not in cfgs and f"{STG}-app-cache" not in cfgs
            and "destroyed every volume" in out,
            f"rc={rc} gone={gone} {ev(out, err)}")
    layout = c.vm.run(["btrfs", "subvolume", "list", "/"], timeout=120)[1]
    names = {ln.rsplit(" ", 1)[-1] for ln in layout.splitlines() if ln.strip()}
    text = wait_body(c, PROD, ["data=v1"], timeout=90)
    c.check("@/@var/@tmp intact, production serving v1, pinned snapshot still exists",
            {"@", "@var", "@tmp"} <= names and "data=v1" in text
            and entry(c, f"{PROD}-data", S["n1"]).get("number") == S["n1"],
            f"names={sorted(n for n in names if n.startswith('@') and '/' not in n)} {ev(text)}")


STEPS = [
    ("setup two-volume service", setup),
    ("5.1 routine snapshots per state volume", snapshot),
    ("5.2 pin sync marks only pinned", pins),
    ("5.3 retention reaps unmarked, immutable aborts", retention),
    ("5.3b cleanup waits out a held snapshots lock", lockwait),
    ("5.3c units run, unreadable state costs no mark", unreadable),
    ("5.3d soil storage restores the ladder", ladder),
    ("5.4 fork staging from production", fork),
    ("5.5 rollback staging to snapshot time", rollback),
    ("5.5b preview instance seeded from staging", preview),
    ("5.5 rollback undone, and of a stopped service", undone),
    ("5.5 rollback killed at every rename", killed),
    ("5.6 fork with missing volume snapshot refused", missing),
    ("5.7 clone chain postgres to staging", clone),
    ("5.7 deploy without a record keeps the volumes", lost_record),
    ("5.7b links planted into production are refused", planted_links),
    ("5.8 purge staging, production intact", purge),
]
