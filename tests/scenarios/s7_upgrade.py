import json
import re
import shlex
import subprocess
from pathlib import Path

from kit import (
    SCHEMA_DB,
    b64,
    boot_id,
    cat,
    ev,
    fingerprint,
    fp_line,
    grant_project,
    make_tree,
    operator_sshd,
    poke,
    ssh_hose,
    tree,
    wait_body,
    wait_new_boot,
    write_host_config,
)

OLD_REF = "11796f3"
ROOT = Path(__file__).resolve().parents[2]
SVC = "shop-staging"
HOME = "/var/lib/guarden/services/" + SVC
UNIT = HOME + "/home/.config/containers/systemd/web.container"
SECRET = "s7-secret-1"
PHASES = ("install", "packages", "storage", "sysctl", "firewall", "units")
RETIRED = ("guarden-order.target.j2", "quadlet-order-dropin.j2", "guarden-creds.path")
S = {}
CONFFILE = "/etc/fail2ban/fail2ban.conf"
# dpkg's record says the file came with an older package, so an install brings a new version.
OLDER_CONFFILE = (r"sed -i '/^Package: fail2ban$/,/^$/s|^\( " + CONFFILE + r"\) [0-9a-f]*|\1 "
                  + "0" * 32 + "|' /var/lib/dpkg/status")
HOLD_APT = """
import fcntl, os, subprocess, sys, time
held = [open(path, "a") for path in ("/var/lib/dpkg/lock-frontend",
                                     "/var/cache/apt/archives/lock", "/var/lib/apt/lists/lock")]
for lock in held:
    fcntl.lockf(lock, fcntl.LOCK_EX)
subprocess.run(sys.argv[1], shell=True, check=True, env={**os.environ, "DPKG_FRONTEND_LOCKED": "1"})
os.close(os.open("/run/s7-apt-held", os.O_CREAT))
while held:
    time.sleep(15)
    held.pop().close()
os.unlink("/run/s7-apt-held")
"""

def inst(c, argv, timeout=300):
    return c.vm.run("env -u PYTHONPATH -u GUARDEN_ROOT " + shlex.join(argv), timeout=timeout)

def catmust(c, path):
    rc, out, err = c.vm.run(["cat", path], timeout=30)
    c.must(rc == 0, f"cat {path} rc={rc}: {ev(out, err)}")
    return out

def old_tree():
    man = "\n".join(["project: shop", "units: .guarden/quadlet/", "state:", "  - data",
                     "schema: .guarden/.env.schema", "ports:", "  - container: web",
                     "    port: 80"]) + "\n"
    unit = ("[Container]\nImage=docker.io/library/nginx:1.27-alpine\n"
            "Volume=data:/usr/share/nginx/html\n")
    return {".guarden/service.yml": man, ".guarden/quadlet/web.container": unit,
            ".guarden/.env.schema": SCHEMA_DB}

def store_text(c):
    path = HOME + "/home/.local/share/containers/storage/secrets/filedriver/secretsdata.json"
    return cat(c, path)

def unit_re(c, pattern):
    match = re.search(pattern, catmust(c, UNIT), re.M)
    return match.group(1) if match else ""

def http(c):
    unit_dir = UNIT.rsplit("/", 1)[0]
    rc, out, err = c.vm.run(f"grep -h PublishPort= {unit_dir}/*.pod {unit_dir}/*.container "
                            f"2>/dev/null | sort -u", timeout=60)
    c.must(rc == 0, f"grep PublishPort rc={rc}: {ev(out, err)}")
    lines = out.splitlines()
    c.must(lines, f"no PublishPort in {unit_dir}: {ev(cat(c, UNIT))}")
    port = lines[0].split("=")[1].split(":")[-2]
    rc, out, err = c.vm.run(["curl", "-fsS", "-m", "5", f"http://127.0.0.1:{port}/"], timeout=30)
    return out if rc == 0 else f"error rc={rc} curl {port}: {ev(err, out)}"

def creds_watch(c):
    """What the machine holds of the unit HEAD retires: its state, its file and its boot link."""
    return c.vm.run("systemctl show -P LoadState -P ActiveState guarden-creds.path; "
                    "find /etc/systemd/system -name guarden-creds.path", timeout=60)[1].split()

def wait_http(c, needle, timeout=180):
    seen = {}

    def probe():
        seen["body"] = http(c)
        return seen["body"] if needle in seen["body"] else None

    return c.wait_for(probe, timeout=timeout) or seen.get("body") or http(c)

def pin_marked(c, number):
    rc, out, err = c.vm.run(["snapper", "--machine-readable", "json", "--config",
                             f"{SVC}-data", "list"], timeout=120)
    if rc != 0:
        return f"error rc={rc}: {ev(out, err)}"
    try:
        entries = json.loads(out)[f"{SVC}-data"]
    except Exception as exc:
        return f"error parse snapper json {exc}: {ev(out)}"
    for entry in entries:
        if str(entry.get("number")) == str(number):
            return "important" in (entry.get("userdata") or {})
    return f"error snapshot {number} absent from snapper list: {ev(out)}"

def intact(c, stage):
    payload = unit_re(c, r"^Volume=([^:\s]+/state/data/data):")
    marker = cat(c, payload + "/marker") if payload else "error: no data payload parsed"
    c.check(f"{stage}: state marker still v1", marker.strip() == "v1", ev(marker, payload))
    rc, out, err = c.vm.run(["systemd-creds", "decrypt", "--with-key=host",
                             f"/etc/guarden/creds/{SVC}/DB_PASSWORD.cred"], timeout=60)
    c.check(f"{stage}: secret blob still decrypts, never re-planted",
            rc == 0 and out.strip() == SECRET, f"rc={rc} {ev(out, err)}")
    marked = pin_marked(c, S.get("pin_number", ""))
    c.check(f"{stage}: pin mark still on snapshot", marked is True, str(marked))

def hold_apt(c, remove):
    """Another program holds apt's locks for 45 seconds, once it has removed something."""
    c.vm.run("cat > /root/hold-apt.py", input=HOLD_APT, timeout=60)
    rc, out, err = c.vm.run(["systemd-run", "--collect", "--unit=s7-hold-apt",
                             "python3", "/root/hold-apt.py", remove], timeout=60)
    c.must(rc == 0, f"systemd-run rc={rc}: {ev(out, err)}")
    if not c.wait_for(lambda: c.vm.run(["test", "-e", "/run/s7-apt-held"], timeout=30)[0] == 0,
                      timeout=600):
        said = c.vm.run("journalctl -u s7-hold-apt -n 20 --no-pager; fuser -v /var/lib/dpkg/lock* "
                        "/var/cache/apt/archives/lock /var/lib/apt/lists/lock 2>&1", timeout=60)
        c.must(False, f"apt's locks were not taken: {said[1][-1500:]}")

def old_install(c):
    listing = subprocess.run(["git", "-C", str(ROOT), "ls-tree", "-r", "--name-only", "v0.1.2"],
                             capture_output=True, text=True, timeout=60)
    c.must(listing.returncode == 0,
           f"git ls-tree v0.1.2 rc={listing.returncode}: {ev(listing.stderr)}")
    has_soil = "src/guarden/soil.py" in listing.stdout.splitlines()
    c.check("v0.1.2 carries no guarden (no src/guarden/soil.py); baseline 11796f3 "
            "v0.0.1-alpha.1 is the only guarden release", not has_soil,
            f"ls-tree rc={listing.returncode} soil_present={has_soil}")
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", OLD_REF],
                             capture_output=True, timeout=120)
    c.must(archive.returncode == 0, f"git archive {OLD_REF} rc={archive.returncode}")
    rc, out, err = c.vm.run("mkdir -p /opt/guarden-old && tar -xf - -C /opt/guarden-old",
                            input=archive.stdout, timeout=300)
    c.must(rc == 0, f"extract old archive rc={rc}: {ev(out, err)}")
    rc, out, err = c.vm.run("apt-get update -qq && apt-get install -y -qq --reinstall "
                            "-o DPkg::Lock::Timeout=300 --download-only "
                            "python3-jinja2 fail2ban", timeout=600)
    c.must(rc == 0, f"packages the upgrade installs are in apt's cache rc={rc}: {ev(out, err)}")
    write_host_config(c)
    for phase in PHASES:
        base = (f"cd /opt/guarden-old && env PYTHONPATH=src GUARDEN_ROOT=/opt/guarden-old "
                f"python3 -m guarden.soil {phase}")
        rc, out, err = c.vm.run(base + " --check", timeout=600)
        if rc == 0:
            c.check(f"old soil {phase} already converged", True, "")
            continue
        rc, out, err = c.vm.run(base + " --apply", timeout=1200)
        c.check(f"old soil {phase} --apply converges", rc == 0, f"rc={rc} {ev(out, err)}")
        c.must(rc == 0, f"old soil {phase} --apply failed, cannot build baseline")
    rc, out, err = inst(c, ["weedr", "module", "add", "gate-traefik"], timeout=600)
    c.check("old tree adds edge module", rc == 0 or "already" in out + err,
            f"rc={rc} {ev(out, err)}")
    stage = "/var/lib/guarden/staging/shop/a7a0001"
    rc, out, err = c.vm.run(f"mkdir -p {stage} && tar -xf - -C {stage}",
                            input=tree(old_tree()), timeout=120)
    c.must(rc == 0, f"stage old tree rc={rc}: {ev(out, err)}")
    rc, out, err = inst(c, ["weedr", "service", "ingest", SVC, "--from", "poke", "shop@a7a0001"],
                        timeout=600)
    c.check("old tree ingests staging from poke staging", rc == 0,
            f"rc={rc} {ev(out, err)}")
    payload = unit_re(c, r"^Volume=([^:\s]+/state/data/data):")
    c.must(bool(payload), f"no data payload in old unit: {ev(cat(c, UNIT))}")
    rc, out, err = c.vm.run(f"printf 'v1\\n' | install -D -m 0644 /dev/stdin "
                            f"{payload}/marker; printf 'v1\\n' | install -D -m 0644 "
                            f"/dev/stdin {payload}/index.html; chown {SVC}: "
                            f"{payload}/marker {payload}/index.html; chmod 0755 {payload}",
                            timeout=60)
    c.check("marker in state volume payload", rc == 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["script", "-qec", "env -u PYTHONPATH -u GUARDEN_ROOT "
                             f"weedr secret set {SVC} DB_PASSWORD", "/dev/null"],
                            input=SECRET + "\n", timeout=120)
    got = c.wait_for(lambda: b64(SECRET) in store_text(c), timeout=120)
    c.check("old tree plants secret, materialised in store", rc == 0 and bool(got),
            f"rc={rc} {ev(out, err)} store: {ev(store_text(c))}")
    rc, out, err = inst(c, ["weedr", "service", "start", SVC], timeout=600)
    c.check("old tree starts service", rc == 0 or "already" in (out + err).lower(),
            f"rc={rc} {ev(out, err)}")
    text = wait_http(c, "v1")
    c.check("old service answers v1 on publication", "v1" in text, ev(text))
    c.must("v1" in text, f"old service not answering: {ev(text)}")
    rc, out, err = inst(c, ["weedr", "service", "snapshot", SVC], timeout=300)
    match = re.search(rf"{SVC}:data@(\d+)", out + err)
    c.check("old tree snapshots state volume", rc == 0 and bool(match),
            f"rc={rc} {ev(out, err)}")
    c.must(match, f"no snapshot id: rc={rc} {ev(out, err)}")
    S["pin_number"] = match.group(1)
    sid = f"{SVC}:data@{S['pin_number']}"
    rc, out, err = inst(c, ["stakes", "pin", sid], timeout=120)
    rc2, out2, err2 = c.vm.run(f"find /var/lib/guarden/stakes -type f -name '*{sid}*' "
                              f"-exec chown guarden:guarden {{}} +", timeout=60)
    c.check("pin file written and handed to stakes user",
            rc == 0 and rc2 == 0 and "pinned" in out + err,
            f"rc={rc}/{rc2} {ev(out, err, out2, err2)}")
    rc, out, err = inst(c, ["weedr", "pin", "sync"], timeout=300)
    c.check("pin sync marks the snapshot", rc == 0 and pin_marked(c, S["pin_number"]) is True,
            f"rc={rc} mark={pin_marked(c, S['pin_number'])} {ev(out, err)}")
    rc, out, err = c.vm.run("find /usr/lib/guarden -type f | sort", timeout=120)
    S["before"] = set(out.splitlines())
    missing = [p for p in RETIRED if f"/usr/lib/guarden/templates/{p}" not in S["before"]]
    c.check("files HEAD drops are installed by the old tree", rc == 0 and not missing,
            f"absent after old install: {missing} {ev(err)}")
    held = creds_watch(c)
    c.check("the old tree runs the credential watch, enabled for the boot",
            held[:2] == ["loaded", "active"] and len(held) == 4, str(held))

def upgrade(c):
    rc, out, err = c.vm.run("rm -rf /usr/local/src/guarden && cp -a /home/ubuntu/guarden "
                            "/usr/local/src/guarden && rm -rf /usr/local/src/guarden/.git "
                            "&& git init -q /usr/local/src/guarden", timeout=600)
    c.must(rc == 0, f"stage current tree rc={rc}: {ev(out, err)}")
    rc, out, err = c.vm.run("printf '\\n[swap]\\nmax_gib = 1\\n' >> "
                            "/etc/guarden/guarden.toml", timeout=60)
    c.check("swap cap the existing swapfile was sized by is in the config", rc == 0,
            f"rc={rc} {ev(out, err)}")
    # install.sh itself asks apt for a missing jinja2, soil for a missing fail2ban.
    hold_apt(c, "dpkg --force-depends --purge python3-jinja2")
    rc, out, err = c.vm.run("cd /usr/local/src/guarden && env -u PYTHONPATH -u GUARDEN_ROOT "
                            "GUARDEN_REPO_DIR=/usr/local/src/guarden GUARDEN_REPO_BRANCH=develop "
                            "bash tools/install.sh", timeout=1800)
    c.check("tools/install.sh road converges the upgrade", rc == 0,
            f"rc={rc} tail: {(out + err)[-1800:]}")
    c.must(rc == 0, "install.sh failed; host is neither old nor new")
    hold_apt(c, f"dpkg --remove fail2ban && echo '# operator' >> {CONFFILE} && {OLDER_CONFFILE}")
    rc, out, err = inst(c, ["soil", "packages", "--apply"], timeout=1200)
    c.check("soil packages waits for apt's locks and installs", rc == 0, f"rc={rc} {ev(out, err)}")
    kept = cat(c, CONFFILE)
    c.check("a package's new version of a config file leaves the operator's in place",
            kept.endswith("# operator\n"), ev(kept[-200:]))
    rc, out, err = inst(c, ["soil", "install", "--apply"], timeout=1200)
    c.check("soil install --apply after install.sh", rc == 0, f"rc={rc} {ev(out, err)}")
    c.must(rc == 0, "soil install --apply failed")
    rc, out, err = c.vm.run("find /usr/lib/guarden/bin /usr/lib/guarden/lib "
                            "/usr/lib/guarden/templates /usr/lib/guarden/modules "
                            "/usr/lib/guarden/packages -type f | sort", timeout=300)
    actual = {p[len("/usr/lib/guarden/"):] for p in out.splitlines()
              if "__pycache__" not in p and not p.endswith(".pyc")}
    actual.discard("bin/podlet")
    expected = {ln.strip() for ln in catmust(c, "/usr/lib/guarden/installed-files").splitlines()
                if ln.strip() and not ln.lstrip().startswith("#")}
    c.check("installed tree is exactly what current tree ships, no extras survive",
            rc == 0 and not (actual - expected) and not (expected - actual),
            f"extra={sorted(actual - expected)[:5]} "
            f"missing={sorted(expected - actual)[:5]} {ev(err)}")
    still = [p for p in RETIRED if f"/usr/lib/guarden/templates/{p}" in S.get("before", set())
             and c.vm.run(["test", "-e", f"/usr/lib/guarden/templates/{p}"], timeout=30)[0] == 0]
    c.check("dropped files are gone after upgrade", not still, f"still present: {still}")
    held = creds_watch(c)
    c.check("the retired credential watch is stopped, disabled and deleted",
            held == ["not-found", "inactive"], str(held))

def after_upgrade(c):
    for phase in PHASES:
        rc, out, err = inst(c, ["soil", phase, "--check"], timeout=600)
        c.check(f"soil {phase} --check clean", rc == 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["runuser", "-u", "_apt", "--", "getent", "ahostsv4",
                             "archive.ubuntu.com"], timeout=60)
    c.check("the upgraded firewall is in force: apt's user resolves a name",
            rc == 0 and out.strip(), f"rc={rc} {ev(out, err)}")
    intact(c, "post-upgrade")
    text = wait_http(c, "v1", timeout=90)
    c.check("service still answers v1, no redeploy yet", "v1" in text, ev(text))
    grant_project(c)
    operator_sshd(c)
    rc, out, err, _ = poke(c, "main", make_tree(SVC, "v2", db=True), "b7a0002")
    c.check("v2 poke through new tree accepted", rc == 0, f"rc={rc} {ev(out, err)}")
    c.must(rc == 0, f"v2 poke failed: {ev(out, err)}")
    text = wait_body(c, SVC, ["version=v2", "marker=v1"])
    c.check("v2 answers, v1 marker kept, exact secret fingerprint kept",
            "version=v2" in text and "marker=v1" in text
            and fp_line(text, "dbfp") == fingerprint(SECRET), ev(text))

def after_reboot(c):
    before = boot_id(c)
    c.must(before, "boot_id unreadable before reboot")
    c.vm.run("nohup systemctl reboot >/dev/null 2>&1 & echo rebooting", timeout=30)
    wait_new_boot(c, before, timeout=600)
    live = c.wait_for(lambda: ssh_hose(c, "check")[0] == 0, timeout=180)
    c.check("ssh works after reboot", bool(live), "hose check never answered")
    rc, out, err = inst(c, ["soil", "--check"], timeout=600)
    c.check("soil --check clean after reboot", rc == 0, f"rc={rc} {ev(out, err)}")
    intact(c, "post-reboot")
    text = wait_body(c, SVC, ["version=v2"], timeout=90)
    uid = c.vm.run(["id", "-u", SVC], timeout=30)[1].strip()
    rc, names, err = c.vm.run(f"runuser -u {SVC} -- env HOME={HOME}/home "
                              f"XDG_RUNTIME_DIR=/run/user/{uid} podman ps "
                              f"--format {{{{.Names}}}}", timeout=120)
    unit_ac = c.vm.run(["systemctl", "--user", "--machine", f"{SVC}@", "is-active",
                        "web.service"], timeout=60)
    c.check("service answers v2 after reboot unaided (#24)", "version=v2" in text,
            f"{ev(text)} containers={ev(names, err)} "
            f"unit_active_rc={unit_ac[0]} out={unit_ac[1].strip()!r}")
    rc, out, err = c.vm.run("iptables-legacy-save 2>/dev/null || iptables-save", timeout=120)
    rules = [ln for ln in out.splitlines() if ln.startswith("-A guarden-svc ")]
    last = rules[-1] if rules else ""
    c.check("firewall guarden-svc chain still ends in loopback default deny",
            rc == 0 and "127.0.0.0/8" in last and ("DROP" in last or "REJECT" in last),
            f"last={last} {ev(err)}")


STEPS = [("7.1 old release installs, deploys and serves", old_install),
         ("7.2 upgrade to current tree via install.sh", upgrade),
         ("7.3 checks clean, service survives, v2 deploys", after_upgrade),
         ("7.4 reboot keeps checks, ssh and deny", after_reboot)]
