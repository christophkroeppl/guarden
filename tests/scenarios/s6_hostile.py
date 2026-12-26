import io
import tarfile

from kit import R, ev, make_tree, podman_as, poke, setup_host, wait_body

S = {"n": 0}
HOME = "/var/lib/guarden/services/"


def next_sha(c, ref, files):
    S["n"] += 1
    return poke(c, ref, files, f"{0xC6000 + S['n']:07x}")


def quad(manifest_extra="", unit_extra="", manifest_old=None, manifest_new=None):
    files = make_tree("shop-staging", "v1")
    if manifest_old:
        text = files[".guarden/service.yml"]
        files[".guarden/service.yml"] = text.replace(manifest_old, manifest_new)
    if manifest_extra:
        files[".guarden/service.yml"] += manifest_extra
    if unit_extra:
        files[".guarden/quadlet/web.container"] += unit_extra
    return files


def comp(service_extra="", volumes="      - data:/data\n", build_extra=""):
    compose = ("services:\n  web:\n    image: docker.io/library/nginx:alpine\n"
               "    volumes:\n" + volumes + service_extra + build_extra)
    return {".guarden/service.yml": "project: shop\nunits: compose.yaml\nstate:\n  - data\n"
                                    "ports:\n  - container: web\n    port: 8080\n",
            "compose.yaml": compose}


def symlink_tar(c):
    files = make_tree("shop-staging", "v1")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, content in sorted(files.items()):
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), 0, 0o644
            tf.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("src/evil-link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tf.addfile(link)
    S["n"] += 1
    sha = f"{0xC6000 + S['n']:07x}"
    return c.vm.poke(c.vm.workdir / "poke_key", "main", sha, buf.getvalue())


MODES = {
    "/var/lib/guarden/registry/shop-staging.toml": "root:guarden 640",
    "/etc/guarden/projects.d/shop.toml": "root:root 444",
    "/etc/ssh/authorized_keys.d/hose": "root:root 644",
    "/etc/guarden/services/shop-staging/overrides.toml": "root:guarden 640",
    "/etc/guarden/guarden.toml": "root:guarden 640",
    "/etc/guarden/firewall/00-ssh.conf": "root:root 600",
    "/etc/guarden/firewall/10-framework.conf": "root:root 640",
    "/etc/guarden/firewall/20-ingress-nat.conf": "root:root 640",
    "/etc/guarden/firewall/50-services.conf": "root:guarden 640",
    "/var/lib/guarden/staging/shop": "hose:guarden 2750",
    "/etc/guarden/creds/shop-staging": "root:root 700",
    "/etc/guarden/creds/shop-staging/API_TOKEN.cred": "root:root 600",
    "/var/lib/guarden/stakes": "root:guarden 770",
    "/var/lib/guarden/queue": "root:guarden 770",
    "/var/lib/guarden/tunnel": "guarden:guarden 755",
    "/var/lib/guarden/edge/dynamic": "guarden:edge 2750",
    "/var/lib/guarden/registry": "root:guarden 750",
}


def setup(c):
    S["pub"] = setup_host(c, environments="main=staging")
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v1"))
    c.must(rc == 0, f"valid poke rc={rc}: {ev(out, err)}")
    text = wait_body(c, "shop-staging", ["version=v1"], timeout=120)
    c.must("version=v1" in text, f"valid service not serving: {ev(text)}")
    R(c, ["weedr", "secret", "set", "shop-staging", "API_TOKEN"], "plant token for creds mode",
      input="tok-value-6\n", timeout=120)


def modes(c):
    probe = "; ".join(
        f'test -e {p} && stat -c "%n %U:%G %a" {p} || echo "{p} MISSING"' for p in MODES)
    rc, out, err = c.vm.run(probe, timeout=120)
    seen = {}
    for ln in out.splitlines():
        parts = ln.split()
        if len(parts) == 3:
            seen[parts[0]] = f"{parts[1]} {parts[2]}"
        elif len(parts) == 2:
            seen[parts[0]] = "MISSING"
    diffs = [f"{p}: want {want}, got {seen.get(p, 'unseen')}"
             for p, want in MODES.items() if seen.get(p) != want]
    c.check("root-written files/dirs match literal owner+mode table (diffs listed)",
            rc == 0 and not diffs, "diffs: " + ("; ".join(diffs) if diffs else "none"))


def refusals(c):
    rows = [
        ("compose cap_add", comp("    cap_add: [SYS_ADMIN]\n"), 1, "cap_add"),
        ("compose mem_limit", comp("    mem_limit: 10m\n"), 1, "mem_limit"),
        ("compose privileged", comp("    privileged: true\n"), 1, "privileged"),
        ("compose pid host", comp("    pid: host\n"), 1, "pid"),
        ("compose templated ports", comp('    ports: ["127.0.0.1:${PORT:-19069}:8069"]\n'),
         1, "ports"),
        ("compose undeclared volume", comp(volumes="      - nosuchvol:/data2\n"), 1, "nosuchvol"),
        ("compose additional_contexts URL scheme",
         comp(build_extra='    build:\n      context: .\n'
                          '      additional_contexts: ["x=https://example.invalid/x"]\n'),
         1, "additional_contexts"),
        ("quadlet PodmanArgs", quad(unit_extra="PodmanArgs=--privileged\n"), 1, "PodmanArgs"),
        ("quadlet UserNS spelling", quad(unit_extra="UserNS=keep-id:uid=10001,gid=10001\n"),
         1, "UserNS"),
        ("quadlet Memory cap", quad(unit_extra="Memory=1G\n"), 1, "Memory"),
        ("quadlet host bind outside volumes",
         quad(unit_extra="Volume=/var/lib/postgresql/data:/data2\n"), 1,
         "/var/lib/postgresql/data"),
        ("manifest environment key", quad(manifest_extra="environment: []\n"), 2, "environment"),
        ("manifest weight key", quad(manifest_extra="weight: 5\n"), 2, "weight"),
        ("manifest typo authentification", quad(manifest_extra="authentification: true\n"),
         2, "authentification"),
        ("manifest unknown key", quad(manifest_extra="boguskey: true\n"), 2, "boguskey"),
        ("manifest routes service key",
         quad(manifest_extra="routes:\n  - container: web\n    service: other\n    port: 8080\n"
                             "    host: web.example.com\n"), 2, "service"),
        ("manifest invalid route host",
         quad(manifest_extra="routes:\n  - container: web\n    port: 8080\n"
                             "    host: '*.localhost'\n"), 2, "localhost"),
        ("manifest widget path traversal",
         quad(manifest_extra="widgets:\n  - container: web\n    file: /etc/passwd\n"),
         2, "/etc/passwd"),
        ("manifest ssh bad scope",
         quad(manifest_extra="ssh:\n  - container: web\n    user: app\n    scope: bogus\n"
                             "    key: host\n"), 2, "scope"),
        ("build dockerfile traversal",
         quad(manifest_old="dockerfile: Containerfile",
              manifest_new="dockerfile: ../../etc/Dockerfile"), 2, "Dockerfile"),
        ("both compose and quadlet", {**quad(), "compose.yaml": "services: {}\n"},
         1, "compose"),
    ]
    for name, files, want_rc, word in rows:
        rc, out, err, _ = next_sha(c, "main", files)
        c.check(f"refusal: {name}", rc == want_rc and word in out + err,
                f"rc={rc} word={word!r} {ev(out, err)}")
    rc, out, err, _ = next_sha(c, "main", comp("    network_mode: host\n"))
    c.check("refusal: compose network_mode host",
            rc == 1 and "network_mode" in out + err,
            f"rc={rc} {ev(out, err)}",
            defect="#new: compose network_mode: host is replaced with a warning instead of "
                   "refused (render.py:599; AGENTS.md refusal list names network_mode: host)"
            if rc == 0 else None)
    rc, out, err = symlink_tar(c)
    c.check("refusal: symlink tar member (representative)", rc == 2 and "link" in out + err,
            f"rc={rc} {ev(out, err)}")


def abuse(c):
    rc, out, err, _ = next_sha(c, "release", make_tree("shop-production", "v1"))
    c.check("staging-only key poking release refused naming pattern",
            rc == 1 and "matches no pattern" in out + err, f"rc={rc} {ev(out, err)}")
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v1", project="evil"))
    c.check("wrong-project poke refused rc=2 naming project",
            rc == 2 and "project" in out + err, f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "project", "revoke", "shop", S["pub"]], "revoke shop key", timeout=120)
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v1"))
    c.check("revoked key poke refused at ssh auth",
            rc == 255 and "Permission denied" in err, f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "project", "grant", "shop", S["pub"]], "re-grant shop key (control)",
      timeout=120)
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v1"))
    symptom = rc == 1 and "unit source is ambiguous" in out + err
    c.check("control: re-granted key poke rc=0", rc == 0, f"rc={rc} {ev(out, err)}",
            defect="#new: switching from compose back to quadlet leaves stale compose.yaml "
                   "in the service home (_copy_source overlays at service.py:1491), so the "
                   "start re-render fails ambiguous; stale file removed and poke retried"
            if symptom else None)
    if symptom:
        R(c, f"rm -f {HOME}shop-staging/home/compose.yaml",
          "remove stale compose.yaml from home (workaround)", timeout=60)
        rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v1"))
        c.check("control: re-granted poke rc=0 after stale source removed", rc == 0,
                f"rc={rc} {ev(out, err)}")
    for words in (["service", "purge", "shop-staging"],
                  ["port", "open", "shop-staging", "8333/tcp"],
                  ["secret", "set", "shop-staging", "API_TOKEN"]):
        phrase = " ".join(words[:2])
        rc, out, err = c.vm.run(["runuser", "-u", "guarden", "--", "sudo", "-n",
                                 "/usr/lib/guarden/bin/weedr", *words],
                                input="x\n", timeout=120)
        c.check(f"guarden sudo refused: {phrase}",
                rc != 0 and "may not run" in out + err and phrase in out + err,
                f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["runuser", "-u", "guarden", "--", "sudo", "-n",
                             "/usr/lib/guarden/bin/weedr", "service", "list"], timeout=120)
    c.check("control: guarden sudo service list allowed", rc == 0 and "shop-staging" in out,
            f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["runuser", "-u", "hose", "--", "cat", "/etc/guarden/guarden.toml"],
                            timeout=60)
    c.check("hose cannot read guarden.toml", rc != 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["runuser", "-u", "hose", "--", "test", "-w",
                             "/var/lib/guarden/staging/shop"], timeout=60)
    c.check("control: hose can write its staging dir", rc == 0, f"rc={rc} {ev(out, err)}")
    R(c, "mv /usr/lib/guarden/bin/podlet /tmp/podlet.aside", "hide pinned podlet", timeout=60)
    rc, out, err, _ = next_sha(c, "main", comp())
    c.check("compose poke without podlet refused naming podlet/packages",
            rc == 1 and "podlet" in (out + err).lower(), f"rc={rc} {ev(out, err)}")
    R(c, "mv /tmp/podlet.aside /usr/lib/guarden/bin/podlet", "restore podlet (control)",
      timeout=60)
    rc, out, err, _ = next_sha(c, "main", comp())
    c.check("control: compose poke with podlet present rc=0", rc == 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "ssh", "enable", "shop-staging"], timeout=120)
    c.check("ssh enable without ssh exposure refused naming ssh", rc != 0 and "ssh" in out + err,
            f"rc={rc} {ev(out, err)}")


def compromised(c):
    rc, out, err = podman_as(c, "shop-staging", "exec", "shop-staging-web", "sh", "-c",
                             "printf ok > /data/probe-ok")
    c.check("control: container writes own volume", rc == 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = podman_as(c, "shop-staging", "exec", "--user", "root", "shop-staging-web",
                             "sh", "-c",
                             "printf root-payload > /srv/root-payload; "
                             "chmod 0644 /srv/root-payload")
    c.must(rc == 0, f"plant root-owned payload in container rc={rc}: {ev(out, err)}")
    rc, out, err = podman_as(c, "shop-staging", "exec", "--user", "10001", "shop-staging-web",
                             "sh", "-c", "printf x > /srv/root-payload")
    c.check("container uid 10001 cannot write root-owned payload file", rc != 0,
            f"rc={rc} {ev(out, err)}")
    home = f"{HOME}shop-staging/home"
    rc, out, err = c.vm.run(["runuser", "-u", "shop-staging", "--", "touch", f"{home}/probe-ok"],
                            timeout=60)
    c.check("control: service user writes own home", rc == 0, f"rc={rc} {ev(out, err)}")
    for path in ("/usr/lib/guarden/pwn", "/etc/guarden/services/shop-staging/overrides.toml",
                 "/var/lib/guarden/registry/shop-staging.toml",
                 "/var/lib/guarden/services/traefik-production/home/pwn"):
        rc, out, err = c.vm.run(["runuser", "-u", "shop-staging", "--", "touch", path],
                                timeout=60)
        c.check(f"service user cannot write {path}", rc != 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["runuser", "-u", "shop-staging", "--", "cat",
                             "/etc/guarden/creds/traefik-production/GUARDEN_BASICAUTH.cred"],
                            timeout=60)
    c.check("service user cannot read other service creds blob", rc != 0,
            f"rc={rc} {ev(out, err)}")
    uid = c.vm.run(["id", "-u", "shop-staging"], timeout=30)[1].strip()
    rc, out, err = c.vm.run(
        f"runuser -u shop-staging -- sh -c 'cp /bin/sh {home}/shcopy; chmod u+s {home}/shcopy; "
        f"{home}/shcopy -c \"id -u\"'", timeout=120)
    c.check("setuid copy in own tree gains nothing (uid unchanged)",
            rc == 0 and out.strip().splitlines()[-1] == uid, f"rc={rc} uid={uid} {ev(out, err)}")
    marker = "/var/lib/guarden/services/root-marker-s6"
    R(c, f"printf root-marker > {marker} && chmod 0666 {marker}",
      "plant root marker (0666) outside service tree", timeout=60)
    rc, out, err = c.vm.run(["runuser", "-u", "shop-staging", "--", "ln", marker,
                             f"{home}/stolen"], timeout=60)
    c.check("control: service user hardlinks root marker into its tree", rc == 0,
            f"rc={rc} {ev(out, err)}")
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v1"))
    owner = c.vm.run(["stat", "-c", "%U", marker], timeout=30)[1].strip()
    c.check("ownership walk refuses hardlink to outside file, marker still root-owned",
            rc == 1 and "hard link" in out + err and owner == "root",
            f"rc={rc} marker_owner={owner} {ev(out, err)}")
    R(c, f"rm -f {home}/stolen {marker}", "remove stolen link and marker", timeout=60)
    rc, out, err = c.vm.run("XDG_DATA_HOME=/tmp/evil weedr secret set shop-staging PROBE6",
                            input="probe-val\n", timeout=120)

    def in_store():
        rc2, out2, err2 = podman_as(c, "shop-staging", "secret", "ls")
        return out2 if rc2 == 0 and "PROBE6" in out2 else None

    seen = c.wait_for(in_store, timeout=120)
    absent = c.vm.run(["test", "!", "-e", "/tmp/evil"], timeout=30)[0]
    c.check("hostile XDG env cannot redirect secret store",
            rc == 0 and seen is not None and absent == 0,
            f"rc={rc} absent_rc={absent} {ev(out, err, seen or '')}")


STEPS = [
    ("setup valid service + plant", setup),
    ("6.0 root-written file modes table", modes),
    ("6.1 repository refusals table", refusals),
    ("6.2 poke ssh sudo abuse", abuse),
    ("6.3 compromised user and container", compromised),
]
