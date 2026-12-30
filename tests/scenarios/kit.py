import base64
import hashlib
import json
import re
import shlex
import subprocess
import threading
from pathlib import Path

from driver import local_run, tree

IMAGE = "localhost/shop-web:latest"
SERVE = """#!/bin/sh
[ -e /data/marker ] || cat /srv/version.txt > /data/marker
[ -e /bulk/bulkmarker ] || printf 'bulk-%s\\n' "$(cat /srv/version.txt)" > /bulk/bulkmarker
fp() { [ -f "/run/secrets/$1" ] && sha256sum "/run/secrets/$1" | cut -d' ' -f1 | sed "s/^/$2=/"; }
while true; do
{ printf 'HTTP/1.1 200 OK\\r\\nContent-Type: text/plain\\r\\nConnection: close\\r\\n\\r\\n'
printf 'version=%s\\nuid=%s\\nplain=%s\\nmarker=%s\\nbulk=%s\\n' "$(cat /srv/version.txt)" \\
  "$(id -u)" "${PLAIN:-none}" "$(cat /data/marker)" "$(cat /bulk/bulkmarker)"
[ -f /etc/app/app.conf ] && printf 'config=%s\\n' "$(head -n1 /etc/app/app.conf)"
fp DB_PASSWORD dbfp; fp API_TOKEN tokfp
} | nc -l -p 8080
done
"""
CONTAINERFILE = """FROM docker.io/library/alpine:3.20
RUN adduser -D -u 10001 appuser
COPY src/version.txt /srv/version.txt
COPY src/serve.sh /srv/serve.sh
USER 10001
CMD ["/bin/sh", "/srv/serve.sh"]
"""
SCHEMA_HEAD = "// @defaultSensitive=false\n// @defaultRequired=infer\n\n"
SCHEMA_DB = SCHEMA_HEAD + "// DB_PASSWORD=EXAMPLE-not-real\n//   @required\n"
SCHEMA_DB += "//   @sensitive\n//   @example changeme\n"
SCHEMA_TOKEN = SCHEMA_HEAD + "// API_TOKEN=\n//   @sensitive\n//   @example example-token\n"


def _env(name, prefix, gated, weight, keep, kind, fork, cap=None):
    rows = [f'name = "{name}"', 'expose = "edge"', f'host_prefix = "{prefix}"',
            f"gated = {str(gated).lower()}", f"weight = {weight}", "free_limit = 0.10",
            f"keep_last = {keep}", f'kind = "{kind}"', f'fork_from = "{fork}"']
    return "[[environments]]\n" + "\n".join(rows + ([f"cap = {cap}"] if cap else [])) + "\n"


HOST_TOML = """[host]
domain = "example.com"
interface = ""
admin_user = "operator"
[ingress]
alias = ""
publication_range = [20000, 32767]
[network]
backend = "pasta"
pasta_options = [ "--map-gw", "--ipv4-only", "-a", "10.0.2.100", "-n", "24", "-g", "10.0.2.2" ]
[build]
lanes = 1
[modules]
enabled = []
""" + _env("production", "", True, 1000, 7, "slot", "") \
    + _env("staging", "staging.", False, 100, 0, "slot", "production") \
    + _env("preview", "preview.", False, 10, 0, "instance", "staging", cap=3)
SETUP_HEAD = """set -e
getent group guarden >/dev/null || groupadd --system guarden
getent group operator >/dev/null || groupadd --system operator
id -u operator >/dev/null 2>&1 || useradd --system --create-home --gid operator \\
  --shell /bin/bash operator
install -d -m 0755 /etc/guarden
cat > /etc/guarden/guarden.toml <<'TOML'
"""
SETUP_TAIL = """TOML
chown root:guarden /etc/guarden/guarden.toml
chmod 0640 /etc/guarden/guarden.toml
install -D -m 0644 /home/ubuntu/guarden/src/guarden/templates/podlet.release \\
  /etc/guarden/podlet.release
"""
def ev(*parts):
    def clip(p):
        p = p.strip()
        return p[:350] + " ... " + p[-350:] if len(p) > 700 else p
    return " | ".join(clip(p) for p in parts if p and p.strip())


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def b64(value):
    return base64.b64encode(value.encode()).decode()


def R(c, argv, name=None, want=0, input=None, timeout=180):
    rc, out, err = c.vm.run(argv, input=input, timeout=timeout)
    if name:
        c.check(name, rc == want, f"rc={rc} {ev(out, err)}")
    return rc, out, err


def _cat_raw(c, path):
    rc, out, err = c.vm.run(["cat", path], timeout=30)
    return out if rc == 0 else f"error rc={rc} cat {path}: {ev(err, out)}"


def cat(c, path):
    rc, out, err = c.vm.run(["cat", path], timeout=30)
    c.must(rc == 0, f"cat {path} rc={rc}: {ev(err, out)}")
    return out


def make_tree(svc, version, plain=None, cfg="cfg1", db=False, token=False, worker=False,
              project="shop", broken_manifest=False, template_root=False, config=True):
    home = f"/var/lib/guarden/services/{svc}/home"
    web = ["[Unit]", "Description=shop web", "", "[Container]", f"Image={IMAGE}",
           "Volume=data:/data", "Volume=chainstate:/bulk"]
    if config:
        web.append(f"Volume={home}/etc/app:/etc/app:ro")
    if plain is not None:
        web.append(f"Environment=PLAIN={plain}")
    man = ["project: " + project, "units: .guarden/quadlet/", "state:", "  - data",
           "bulk:", "  - chainstate", "build:", "  - container: web",
           f"    image: {IMAGE}", "    context: .",
           "    dockerfile: Containerfile",
           "ports:", "  - container: web", "    port: 8080"]
    if config:
        man += ["config_files:",
                "  - source: " + ("templates/app.conf.j2" if template_root
                                  else ".guarden/templates/app.conf.j2"),
                "    target: /etc/app/app.conf"]
    if db or token:
        man.append("schema: .guarden/.env.schema")
    if broken_manifest:
        man.append("boguskey: true")
    files = {".guarden/service.yml": "\n".join(man) + "\n",
             ".guarden/quadlet/web.container": "\n".join(web) + "\n",
             "Containerfile": CONTAINERFILE, "src/version.txt": version + "\n",
             "src/serve.sh": SERVE,
             ("templates/app.conf.j2" if template_root else ".guarden/templates/app.conf.j2"):
                 f"mode={cfg} domain=" + "{{ domain }}\n"}
    if worker:
        files[".guarden/quadlet/worker.container"] = \
            f"[Container]\nImage={IMAGE}\nExec=sleep infinity\n"
    if db or token:
        files[".guarden/.env.schema"] = (SCHEMA_DB if db else "") + (SCHEMA_TOKEN if token else "")
    return files


def poke(c, ref, files, sha):
    return (*c.vm.poke(c.vm.workdir / "poke_key", ref, sha, tree(files)), sha)


def reg(c, svc):
    return _cat_raw(c, f"/var/lib/guarden/registry/{svc}.toml")


def body(c, svc):
    match = re.search(r"\[publication\]\nweb = (\d+)", reg(c, svc))
    if not match:
        return f"error: no [publication] web for {svc}; registry: {ev(reg(c, svc))}"
    url = f"http://127.0.0.1:{match.group(1)}/"
    rc, out, err = c.vm.run(["curl", "-fsS", "-m", "5", url], timeout=30)
    return out if rc == 0 else f"error rc={rc} curl {url}: {ev(err, out)}"


def wait_body(c, svc, needles, timeout=180):
    def probe():
        text = body(c, svc)
        return text if all(n in text for n in needles) else None
    return c.wait_for(probe, timeout=timeout) or body(c, svc)


def fp_line(text, name):
    match = re.search(rf"^{name}=([0-9a-f]+)", text, re.M)
    return match.group(1) if match else ""


def snap_entries(c, cfg):
    rc, out, err = c.vm.run(["snapper", "--machine-readable", "json", "--config", cfg, "list"],
                            timeout=120)
    c.must(rc == 0, f"snapper list {cfg} rc={rc}: {ev(out, err)}")
    return sorted((e for e in json.loads(out)[cfg] if e.get("number", 0) > 0),
                  key=lambda e: e["number"])


def hashed(c, shell_cmd):
    rc, out, err = c.vm.run(["bash", "-c", f"set -o pipefail; {shell_cmd}"], timeout=600)
    c.must(rc == 0 and out.strip(), f"hash command rc={rc}: {ev(out, err)}")
    return out


def boot_id(c):
    rc, out, _ = c.vm.run(["cat", "/proc/sys/kernel/random/boot_id"], timeout=20)
    return out.strip() if rc == 0 else ""


def wait_new_boot(c, before, timeout=900):
    def changed():
        cur = boot_id(c)
        return cur if cur and cur != before else None
    c.must(c.wait_for(changed, timeout=timeout), f"boot id never changed from {before!r}")


def spawn(fn):
    box = {}

    def wrap():
        try:
            box["value"] = fn()
        except BaseException as exc:
            box["error"] = exc
    thread = threading.Thread(target=wrap)
    thread.start()
    return thread, box


def finish_thread(c, thread, box, timeout, what):
    thread.join(timeout)
    c.must(not thread.is_alive(), f"{what} thread still alive after {timeout}s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def podman_as(c, svc, *args):
    rc, out, err = c.vm.run(["id", "-u", svc], timeout=30)
    uid = out.strip()
    c.must(rc == 0 and uid.isdigit(), f"id -u {svc} rc={rc}: {ev(out, err)}")
    home = f"/var/lib/guarden/services/{svc}/home"
    shell = (f"cd {home} && runuser -u {svc} -- env HOME={home} "
             f"XDG_RUNTIME_DIR=/run/user/{uid} podman {shlex.join(args)}")
    return c.vm.run(shell, timeout=120)


def info(c, svc, container="web"):
    rc, out, err = podman_as(c, svc, "inspect", "--format",
                             "{{.State.Pid}} {{.Id}} {{.Image}}", f"{svc}-{container}")
    return (rc == 0, out.strip() if rc == 0 else f"rc={rc} {ev(out, err)}")


def image_ref(c, svc, unit="web"):
    """The image an installed unit names: a deploy gives each version a name of its own."""
    text = cat(c, f"/var/lib/guarden/services/{svc}/home/.config/containers/systemd/"
                  f"{unit}.container")
    found = re.search(r"^Image=(.+)$", text, re.M)
    return found.group(1) if found else f"no Image= in {ev(text)}"


def image_id(c, svc):
    rc, out, err = podman_as(c, svc, "image", "inspect", "--format", "{{.Id}}", image_ref(c, svc))
    return (rc == 0, out.strip() if rc == 0 else f"rc={rc} {ev(out, err)}")


def ssh_hose(c, command=None, opts=(), key=None, input=None, timeout=60):
    base = c.vm.ssh_argv(key or c.vm.workdir / "poke_key", command or "")
    argv = base[:-2] + list(opts) + [base[-2]] + ([command] if command else [])
    return local_run(argv, input=input, timeout=timeout)


def forward_refusal(c, argv, trigger, needle, err_path, timeout=60):
    err_path = Path(err_path)
    with open(err_path, "w") as err_file:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=err_file, text=True)
        try:
            def refused():
                local_run(trigger, timeout=10)
                text = err_path.read_text(errors="replace") if err_path.exists() else ""
                return text if needle in text else None

            c.wait_for(refused, timeout=timeout)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate(timeout=15)
    return err_path.read_text(errors="replace") if err_path.exists() else ""


def write_host_config(c, toml=None):
    rc, out, err = c.vm.run(SETUP_HEAD + (toml or HOST_TOML) + SETUP_TAIL, timeout=300)
    c.must(rc == 0, f"host config setup rc={rc}: {ev(out, err)}")


def soil_phases(c, phases=("packages", "install")):
    for phase in phases:
        rc, out, err = c.vm.run("cd /home/ubuntu/guarden && PYTHONPATH=src GUARDEN_PREFIX=/ "
                                f"python3 -m guarden.soil {phase} --apply", timeout=1200)
        c.must(rc == 0, f"soil {phase} --apply rc={rc}: {ev(out, err)}")


def grant_project(c, project="shop", environments="main=staging,release=production",
                  repository="https://example.invalid/shop.git"):
    rc, out, err = R(c, ["weedr", "project", "add", project, "--repository", repository,
                         "--environments", environments], timeout=120)
    c.must(rc == 0 or "already" in out + err, f"project add rc={rc}: {ev(out, err)}")
    key = c.vm.workdir / "poke_key"
    if not key.exists():
        rc, out, err = local_run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                                  "-C", "shop-ci", "-f", str(key)])
        c.must(rc == 0, f"ssh-keygen rc={rc}: {ev(out, err)}")
    c.pubkey = Path(str(key) + ".pub").read_text().strip()
    rc, out, err = R(c, ["weedr", "project", "grant", project, c.pubkey], timeout=120)
    c.must(rc == 0 and ("granted" in out or "already" in out),
           f"project grant rc={rc}: {ev(out, err)}")
    return c.pubkey


def operator_sshd(c):
    seen = []

    def listen():
        text = c.vm.run(["ss", "-ltn"], timeout=30)[1]
        seen.append(text)
        return text if ":22 " in text or text.rstrip().endswith(":22") else None

    def wait22():
        got = c.wait_for(listen, timeout=120)
        c.must(got, f"sshd never listened on 22; last listeners: {ev(seen[-1] if seen else '')}")

    wait22()
    rc, out, err = ssh_hose(c, "check")
    c.must(rc == 0, f"ssh hose check rc={rc}: {ev(out, err)}")


def setup_host(c, project="shop", environments="main=staging,release=production",
               repository="https://example.invalid/shop.git", toml=None):
    write_host_config(c, toml)
    soil_phases(c)
    rc, out, err = R(c, ["weedr", "module", "add", "gate-traefik"], timeout=300)
    c.must(rc == 0 or "already" in out + err, f"module add gate-traefik rc={rc}: {ev(out, err)}")
    pubkey = grant_project(c, project, environments, repository)
    operator_sshd(c)
    return pubkey
