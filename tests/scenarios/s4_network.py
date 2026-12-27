import base64
import hashlib
import json
import re
import time

import kit
from kit import HOST_TOML, cat, ev, local_run, poke, reg, tree, wait_body

R, setup_host = kit.R, kit.setup_host
HOME = "/var/lib/guarden/services/"
SHOP, TUN, TCP, PROT = "shop-staging", "tunapp-staging", "tcpapp-staging", "protapp-staging"
EDGE = "traefik-production"
S = {"n": 0}


def serve(port):
    return ("#!/bin/sh\n"
            "[ -e /data/marker ] || printf '%s\\n' \"$(cat /srv/version.txt)\" > /data/marker\n"
            "[ -e /bulk/bulkmarker ] || printf 'bulk-%s\\n' \"$(cat /srv/version.txt)\" "
            "> /bulk/bulkmarker\n"
            f"while true; do {{ printf 'HTTP/1.1 200 OK\\r\\nContent-Type: text/plain\\r\\n"
            "Connection: close\\r\\n\\r\\n'; printf 'version=%s\\nmarker=%s\\nbulk=%s\\n' "
            "\"$(cat /srv/version.txt)\" \"$(cat /data/marker)\" \"$(cat /bulk/bulkmarker)\"; "
            f"}} | nc -l -p {port}; done\n")


def app_tree(project, version, port=8080, routes=(), firewall=(), ports=True, extra=""):
    man = [f"project: {project}", "units: .guarden/quadlet/", "state:", "  - data",
           "bulk:", "  - chainstate", "build:", "  - container: web",
           f"    image: localhost/{project}-web:latest", "    context: .",
           "    dockerfile: Containerfile"]
    if ports:
        man += ["ports:", "  - container: web", f"    port: {port}"]
    if routes:
        man.append("routes:")
        for r in routes:
            man += ["  - container: web", f"    port: {port}", f"    host: {r['host']}"]
            if r.get("tcp"):
                man.append("    protocol: tcp")
            if r.get("auth"):
                man.append("    auth: true")
    if firewall:
        man.append("firewall:")
        for name in firewall:
            man += [f"  - name: {name}", '    rule: "-p udp --dport 51820 -j ACCEPT"']
    if extra:
        man += extra.splitlines()
    unit = "\n".join(["[Container]", f"Image=localhost/{project}-web:latest",
                      "Volume=data:/data", "Volume=chainstate:/bulk"]) + "\n"
    return {".guarden/service.yml": "\n".join(man) + "\n",
            ".guarden/quadlet/web.container": unit,
            "Containerfile": kit.CONTAINERFILE, "src/version.txt": version + "\n",
            "src/serve.sh": serve(port)}


def shop_tree(version, **kw):
    return app_tree("shop", version, port=8333, routes=[{"host": "web"}],
                    firewall=["wg-peer"], **kw)


def next_poke(c, ref, files, key=None):
    S["n"] += 1
    sha = f"{0xC1000 + S['n']:07x}"
    if key is None:
        return poke(c, ref, files, sha)
    return (*c.vm.poke(key, ref, sha, tree(files)), sha)


def grant_key(c, project):
    key = c.vm.workdir / f"{project}_key"
    if not key.exists():
        rc, out, err = local_run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                                  "-C", project, "-f", str(key)])
        c.must(rc == 0, f"ssh-keygen {project} rc={rc}: {ev(out, err)}")
    pub = open(str(key) + ".pub").read().strip()
    R(c, ["weedr", "project", "add", project, "--repository",
          f"https://example.invalid/{project}.git", "--environments",
          "main=staging,release=production"], f"project add {project}", timeout=120)
    R(c, ["weedr", "project", "grant", project, pub], f"project grant {project}", timeout=120)
    return key


def client(c, host, port=443, creds=None, path="/"):
    argv = ["curl", "-sk", "-m", "12", "--resolve", f"{host}:{port}:{c.vm.addr}",
            "-w", "\nCODE:%{http_code}"]
    if creds:
        argv += ["-u", creds]
    scheme = "https" if port == 443 else "http"
    argv.append(f"{scheme}://{host}:{port}{path}")
    rc, out, err = local_run(argv, timeout=60)
    body, _, code = out.rpartition("\nCODE:")
    return code.strip(), body, f"rc={rc} {ev(out, err)}"


def client_code(c, host, **kw):
    return client(c, host, **kw)[0]


def decrypt(c, svc, key="GUARDEN_BASICAUTH"):
    blob = f"/etc/guarden/creds/{svc}/{key}.cred"
    rc, out, err = c.vm.run(["systemd-creds", "decrypt", "--with-key=host", blob], timeout=60)
    c.must(rc == 0 and out.strip(), f"decrypt {key} rc={rc}: {ev(out, err)}")
    return out.strip()


def sha1_entry(pw):
    return "{SHA}" + base64.b64encode(hashlib.sha1(pw.encode()).digest()).decode()


def pubs(c, svc):
    return {k: int(v) for k, v in re.findall(r"^(\w+) = (\d+)$", reg(c, svc), re.M)}


def roots_sync(c, name="roots sync"):
    R(c, ["runuser", "-u", "guarden", "--", "/usr/lib/guarden/bin/roots", "sync"], name,
      timeout=300)


def nat_count(c, dport, pub):
    out = c.vm.run("iptables-legacy-save -c -t nat", timeout=60)[1]
    total = 0
    for ln in out.splitlines():
        m = re.search(r"\[(\d+):\d+\].*--dport (\d+) .*DNAT.*127\.0\.0\.1:(\d+)", ln)
        if m and (m.group(2), m.group(3)) == (str(dport), str(pub)):
            total += int(m.group(1))
    return total


def setup(c):
    toml = HOST_TOML.replace('alias = ""', 'alias = ""\ntunnel_domain = "tunnel.example.com"\n'
                              'tunnel_auth = "token"')
    setup_host(c, toml=toml)
    R(c, ["soil", "sysctl", "--apply"], "sysctl apply (route_localnet for DNAT)", timeout=300)
    S["keys"] = {proj: grant_key(c, proj) for proj in ("tunapp", "tcpapp", "protapp")}
    absent = c.vm.run(["test", "!", "-e", "/var/lib/guarden/tunnel/config.yml"], timeout=30)[0]
    c.check("no tunnel config while cloudflared module disabled", absent == 0,
            f"test_rc={absent}")
    R(c, ["weedr", "module", "add", "cloudflared"], "module add cloudflared", timeout=300)
    R(c, ["weedr", "module", "add", "auth-authelia"], "module add auth-authelia", timeout=300)
    R(c, ["weedr", "module", "add", "homepage"], "module add homepage (state only)", timeout=300)
    marker = cat(c, "/etc/guarden/edge/auth-provider")
    st = c.vm.run(["stat", "-c", "%a %U:%G", "/etc/guarden/edge/auth-provider"], timeout=30)
    c.check("auth provider marker root:guarden 0640 naming authelia-production",
            marker.strip() == "authelia-production" and st[1].strip() == "640 root:guarden",
            f"marker={marker.strip()!r} stat={st[1].strip()} {ev(st[2])}")
    trees = [(SHOP, "main", shop_tree("v1")),
             (TUN, "main", app_tree("tunapp", "vtun1", routes=[{"host": "tun"}],
                                     firewall=["wg-peer2"])),
             (TCP, "main", app_tree("tcpapp", "vtcp1",
                                     routes=[{"host": "socks", "tcp": True}])),
             (PROT, "main", app_tree("protapp", "vprot1",
                                      routes=[{"host": "web.example.com", "auth": True}]))]
    for svc, ref, files in trees:
        proj = files[".guarden/service.yml"].splitlines()[0].split(": ")[1]
        rc, out, err, _ = next_poke(c, ref, files, key=S["keys"].get(proj))
        c.must(rc == 0, f"poke {svc} rc={rc}: {ev(out, err)}")
    roots_sync(c)
    R(c, ["weedr", "service", "start", EDGE], "edge starts", timeout=300)
    authelia_up(c)
    R(c, ["weedr", "basicauth", "off", PROT], "basicauth off protected app", timeout=120)
    roots_sync(c, "roots sync after basicauth off")
    R(c, ["weedr", "service", "restart", EDGE], "edge restart with auth provider", timeout=300)
    token = ("eyJhIjoiMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAiLCJ0IjoiMTExMTExMTEtMTExMS"
             "0xMTExLTExMTEtMTExMTExMTExMTExIiwicyI6IkFBRUNBd1FGQmdjSUNRb0xEQTBPRHhBUkVoTVV"
             "GUllYR0JrYUd4d2RIaDhnSVNJaiJ9")
    R(c, ["weedr", "secret", "set", "cloudflared-production", "TUNNEL_TOKEN"],
      "plant tunnel token", input=token + "\n", timeout=120)
    R(c, ["weedr", "service", "start", "cloudflared-production"], "cloudflared starts",
      timeout=600)
    wait_body(c, SHOP, ["version=v1"])
    wait_body(c, TUN, ["version=vtun1"])
    wait_body(c, TCP, ["version=vtcp1"])

    def ready():
        return client_code(c, "staging.web") in ("401", "200")
    c.must(c.wait_for(ready, timeout=180), "edge never answered for staging.web")


def authelia_up(c):
    secrets = {"AUTHELIA_SESSION_SECRET": "a1" * 48, "AUTHELIA_STORAGE_ENCRYPTION_KEY": "b1" * 48,
               "AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET": "c1" * 48}
    for key, val in secrets.items():
        R(c, ["weedr", "secret", "set", "authelia-production", key], f"plant {key}",
          input=val + "\n", timeout=120)
    R(c, ["weedr", "secret", "materialise", "authelia-production"], "materialise authelia",
      timeout=180)
    rc, hashed, err = c.vm.run(["openssl", "passwd", "-6", "authelia-pw-s4"], timeout=60)
    c.must(rc == 0 and hashed.strip(), f"openssl passwd rc={rc}: {ev(hashed, err)}")
    path = f"{HOME}authelia-production/state/authelia-data/data/users.yml"
    yaml = ("users:\n  guarden:\n    disabled: false\n    displayname: 'Guarden Test'\n"
            f"    password: '{hashed.strip()}'\n    email: 'guarden@example.com'\n"
            "    groups: []\n")
    rc, out, err = c.vm.run(f"cat > {path}", input=yaml, timeout=60)
    c.must(rc == 0, f"write users.yml rc={rc}: {ev(out, err)}")
    c.vm.run(["chown", "authelia-production:authelia-production", path], timeout=30)
    c.vm.run(["chmod", "0640", path], timeout=30)
    c.vm.run(["soil", "firewall", "--apply"], timeout=300)
    R(c, ["weedr", "service", "start", "authelia-production"], "authelia starts", timeout=600)
    pub = pubs(c, "authelia-production").get("authelia")

    def healthy():
        return c.vm.run(["curl", "-s", "-m", "5", "-o", "/dev/null", "-w", "%{http_code}",
                         f"http://127.0.0.1:{pub}/api/health"], timeout=30)[1].strip() == "200"
    c.must(pub and c.wait_for(healthy, timeout=240), f"authelia health never 200 pub={pub}")


def edge_http(c):
    ep = pubs(c, EDGE)
    rc, out, err = c.vm.run(["ss", "-ltn"], timeout=60)
    bound = {int(m) for m in re.findall(r"127\.0\.0\.1:(\d+)", out)}
    bad = re.findall(r":(80|443)\s", out)
    c.check("edge binds loopback publications only, nothing on 80/443",
            rc == 0 and {ep["web"], ep["websecure"], ep["api"]} <= bound and not bad,
            f"pubs={ep} bound={sorted(bound)} bad={bad} {ev(err)}")
    dyn = c.vm.run(["stat", "-c", "%a %U:%G", "/var/lib/guarden/edge/dynamic"], timeout=30)[1]
    _, mounts, _ = kit.podman_as(c, EDGE, "inspect", "--format",
                                 "{{range .Mounts}}{{.Source}} {{.Destination}} rw={{.RW}}{{end}}",
                                 "traefik-production-traefik")
    c.check("dynamic dir guarden:edge 2750, edge mount read-only",
            dyn.strip() == "2750 guarden:edge"
            and "/var/lib/guarden/edge/dynamic /etc/guarden/edge rw=false" in mounts,
            f"stat={dyn.strip()} mounts={mounts.strip()}")
    euid = c.vm.run(["id", "-u", EDGE], timeout=30)[1].strip()
    gid = c.vm.run(["getent", "group", "edge"], timeout=30)[1].split(":")[2]
    pid = c.vm.run(["systemctl", "show", f"user@{euid}.service", "--property=MainPID",
                    "--value"], timeout=60)[1].strip()
    groups = c.vm.run(["grep", "^Groups", f"/proc/{pid}/status"], timeout=30)[1] if pid else ""
    c.check("edge user manager carries edge group (not just user database)",
            gid in groups.split(), f"gid={gid} pid={pid} groups={groups.strip()}")
    before = nat_count(c, 80, ep["web"])
    rc, out, err = local_run(["curl", "-s", "-i", "-m", "12", "--resolve",
                              f"staging.web:80:{c.vm.addr}", "http://staging.web/"], timeout=60)
    after = nat_count(c, 80, ep["web"])
    first = out.splitlines()[0] if out.splitlines() else ""
    code301 = first.split()[1] if len(first.split()) > 1 else ""
    c.check("off-box http reaches edge via PREROUTING DNAT (counter moves), 301 to https",
            rc == 0 and code301 == "301" and "https://staging.web/" in out
            and after > before, f"rc={rc} dnat80 {before}->{after} {ev(out, err)}")
    rc, out, err = local_run(["curl", "-s", "-i", "-m", "12", "--resolve",
                              f"nosuchhost.invalid:80:{c.vm.addr}", "http://nosuchhost.invalid/"],
                             timeout=60)
    first2 = out.splitlines()[0] if out.splitlines() else ""
    code301b = first2.split()[1] if len(first2.split()) > 1 else ""
    c.check("unclaimed host on http entrypoint redirects to its own name (no route match claimed)",
            code301b == "301" and "https://nosuchhost.invalid/" in out, ev(out, err))


def tls(c):
    rc, out, err = local_run(["curl", "-vk", "-m", "12", "-o", "/dev/null", "--resolve",
                              f"staging.web:443:{c.vm.addr}", "https://staging.web/"], timeout=60)
    code, body, _ = client(c, "staging.web")
    c.check("TLS completes with traefik default cert; no-creds websecure route answers 401",
            "TRAEFIK DEFAULT CERT" in err.upper() and code == "401",
            f"curl_rc={rc} code={code} {ev(err)}")
    pw = decrypt(c, SHOP)
    code, body, evd = client(c, "staging.web", creds=f"{SHOP}:{pw}")
    wrong, _, _ = client(c, "staging.web", creds=f"{SHOP}:wrong")
    badhost, _, _ = client(c, "nosuchhost.invalid", creds=f"{SHOP}:{pw}")
    c.check("right login 200+marker, wrong login 401, wrong host 404 on TLS",
            code == "200" and "version=v1" in body and wrong == "401" and badhost == "404",
            f"code={code} wrong={wrong} badhost={badhost} {evd} {ev(body)}")
    dyn = cat(c, f"/var/lib/guarden/edge/dynamic/{SHOP}.yml")
    unit = cat(c, f"{HOME}{EDGE}/home/.config/containers/systemd/traefik.container")
    nat = cat(c, "/etc/guarden/firewall/20-ingress-nat.conf")
    http3_supported = "nghttp3" in local_run(["curl", "--version"], timeout=30)[1]
    c.check("websecure router carries ACME resolver, no warpsecure in public file"
            + ("; http3 wired" if http3_supported else ""),
            "certResolver: le" in dyn and "warpsecure" not in dyn
            and "--entrypoints.websecure.http3" in unit
            and "proto udp dport 443 DNAT" in nat, ev(dyn, unit, nat))
    if http3_supported:
        rc3, out3, err3 = local_run(
            ["curl", "--http3-only", "-sk", "-o", "/dev/null", "-w", "%{http_code}",
             "-m", "12", "--resolve", f"staging.web:443:{c.vm.addr}",
             "https://staging.web/"], timeout=60)
        c.check("http3 probe reaches websecure route without creds (401)",
                rc3 == 0 and out3.strip() == "401", f"rc={rc3} code={out3.strip()} "
                f"{ev(err3)}")


def tunnel(c):
    def guard():
        return (cat(c, "/etc/guarden/firewall/00-ssh.conf")
                + c.vm.run("iptables-legacy -S guarden-ssh; iptables-legacy -S INPUT",
                           timeout=60)[1])
    ssh_before = guard()
    natfile = cat(c, "/etc/guarden/firewall/20-ingress-nat.conf")
    def ts():
        return c.vm.run(["systemctl", "--user", "--machine", "cloudflared-production@",
                         "show", "cloudflared-production-restart.service",
                         "--property=ExecMainStartTimestampMonotonic", "--value"],
                        timeout=60)[1].strip()

    def conn_ts():
        return c.vm.run(["systemctl", "--user", "--machine", "cloudflared-production@",
                         "show", "cloudflared-production.service",
                         "--property=ExecMainStartTimestampMonotonic", "--value"],
                        timeout=60)[1].strip()

    def stable_ts():
        seen = []

        def probe():
            v = ts()
            if seen and v == seen[-1]:
                return v
            seen.append(v)
            return None

        return c.wait_for(probe, timeout=120)

    c.must(ts(), "cloudflared restart unit has no start timestamp")
    roots_sync(c, "identical roots sync")
    same = stable_ts()
    c.must(same, "cloudflared restart timestamp never settled after identical sync")
    rc, out, err = c.vm.run(["weedr", "expose", "set", TUN, "tunnel"], timeout=300)
    c.check("expose to tunnel warns basic auth is not on this path, names share verb",
            rc == 0 and "basic auth" in out and "weedr share issue" in out and TUN in out
            and "tunnel" in out, f"rc={rc} {ev(out, err)}")
    rc, out, err, _ = next_poke(c, "main", app_tree("tunapp", "vtun1",
                                                    routes=[{"host": "tun"}],
                                                    firewall=["wg-peer2"]),
                                key=S["keys"]["tunapp"])
    c.must(rc == 0, f"tunnel app repoke rc={rc}: {ev(out, err)}")
    changed = c.wait_for(lambda: ts() != same, timeout=120)
    settled_ts = stable_ts()
    c.check("changed tunnel config triggered connector restart, then settled",
            changed is not None and settled_ts and settled_ts != same,
            f"before={same} after={settled_ts} now={ts()}")
    settled = settled_ts
    arc, aout, aerr = c.vm.run("printf '10.0.2.2 junk.invalid\\n' >> "
                               "/var/lib/guarden/tunnel/hosts", timeout=30)
    c.must(arc == 0, f"append junk tunnel host rc={arc}: {ev(aout, aerr)}")
    conn_before = conn_ts()
    roots_sync(c, "hosts-only roots sync")
    stable_from = [None]

    def stable():
        if ts() == settled and conn_ts() == conn_before:
            if stable_from[0] is None:
                stable_from[0] = time.time()
            if time.time() - stable_from[0] >= 10:
                return settled
        else:
            stable_from[0] = None
        return None

    seen_stable = c.wait_for(stable, timeout=60)
    c.check("identical/hosts-only sync does not trigger connector restart",
            seen_stable is not None and ts() == settled and conn_ts() == conn_before,
            f"settled={settled} now={ts()} connector_before={conn_before} "
            f"connector_now={conn_ts()}")
    tconf = cat(c, "/var/lib/guarden/tunnel/config.yml")
    dyn = cat(c, f"/var/lib/guarden/edge/dynamic/{TUN}.yml")
    tunpub = pubs(c, TUN)["web"]
    now_nat = cat(c, "/etc/guarden/firewall/20-ingress-nat.conf")
    code, body, _ = client(c, "staging.tun")
    c.check("tunnel ingress has host via 443 warpsecure; edge file warpsecure-only, no middleware",
            'hostname: "staging.tun"' in tconf and 'service: "https://10.0.2.2:443"' in tconf
            and "Host(`staging.tun`)" in dyn and "warpsecure" in dyn and "tls: {}" in dyn
            and "certResolver" not in dyn and "basicAuth" not in dyn, ev(tconf, dyn))
    c.check("no DNAT for tunnel route; public edge answers 404 for its host",
            now_nat == natfile and f"DNAT to 127.0.0.1:{tunpub}" not in now_nat
            and code == "404", f"code={code} tunpub={tunpub}")
    rc, out, err = c.vm.run(["runuser", "-u", "cloudflared-production", "--", "curl", "-sk",
                             "-m", "10", "--resolve", "staging.tun:443:127.0.0.1",
                             "https://staging.tun/"], timeout=60)
    rc2, out2, err2 = c.vm.run(["timeout", "4", "runuser", "-u", TUN, "--", "curl", "-sk",
                                "--resolve", "staging.tun:443:127.0.0.1",
                                "https://staging.tun/"], timeout=60)
    c.check("connector uid dials warpsecure to app 200; non-connector uid refused",
            rc == 0 and "version=vtun1" in out and rc2 != 0,
            f"rc={rc}/{rc2} {ev(out, err, out2, err2)}")
    def fence_parts(text):
        lines = text.splitlines()
        begin = next((i for i, ln in enumerate(lines) if ln.startswith("# BEGIN guarden")), None)
        end = next((i for i, ln in enumerate(lines) if ln.startswith("# END guarden")), None)
        if begin is None or end is None:
            return lines, []
        return lines[:begin] + lines[end + 1:], lines[begin + 1:end]

    c.vm.run("printf '# operator-marker-s4\\n' >> /etc/hosts", timeout=30)
    outside_before, _ = fence_parts(cat(c, "/etc/hosts"))
    rc, out, err = c.vm.run(["weedr", "hosts", "sync"], timeout=300)
    outside_after, inside = fence_parts(cat(c, "/etc/hosts"))
    c.check("hosts sync installs fence with tunnel host, bytes outside fence untouched",
            rc == 0 and "10.0.2.2 staging.tun" in inside and "# operator-marker-s4" in outside_after
            and "10.0.2.2 staging.tun" in cat(c, "/var/lib/guarden/tunnel/hosts")
            and outside_after == outside_before,
            f"rc={rc} {ev(out, err)} inside={inside}")
    rc, out, err = kit.podman_as(c, TUN, "exec", f"{TUN}-web", "nslookup", "staging.tun")
    c.check("app container resolves tunnel host to alias via stub",
            rc == 0 and "10.0.2.2" in out, f"rc={rc} {ev(out, err)}")
    fence = cat(c, "/etc/hosts")
    rc, out, err = c.vm.run(["unshare", "-n", "weedr", "hosts", "sync"], timeout=300)
    c.check("hosts sync with unanswered stub refused rc=1, fence byte-identical",
            rc == 1 and "did not answer" in out + err and cat(c, "/etc/hosts") == fence,
            f"rc={rc} {ev(out, err)}")
    for argv, want_rc, needle in (
            (["weedr", "share", "issue", TUN, "alice@example.com", "--until", "3650d"], 2,
             "maximum"),
            (["weedr", "share", "issue", TUN, "alice@example.com"], 2, "--until"),
            (["weedr", "share", "issue", SHOP, "alice@example.com", "--until", "1d"], 2, "edge")):
        rc, out, err = c.vm.run(argv, timeout=120)
        c.check(f"share {' '.join(argv[3:5])} refused rc={want_rc} naming {needle}",
                rc == want_rc and needle in out + err, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "share", "issue", TUN, "alice@example.com", "--until",
                             "2d"], timeout=120)
    issued = re.search(r"issued ([0-9a-f]+)", out)
    c.vm.run(["weedr", "share", "reconcile"], timeout=300)
    proj = json.loads(cat(c, "/var/lib/guarden/share/projection.json"))
    pol = proj["policies"][0] if proj.get("policies") else {}
    c.check("share issue names tunnel host; projection is vendor policy union for it",
            rc == 0 and issued and "staging.tun" in out
            and pol.get("hostname") == "staging.tun"
            and "alice@example.com" in pol.get("include_emails", []), f"{ev(out, err)} {pol}")
    if issued:
        R(c, ["weedr", "share", "revoke", issued.group(1)], "share revoke", timeout=120)
    guard_after = guard()
    guard_diff = ([f"+{ln}" for ln in guard_after.splitlines()
                   if ln not in ssh_before.splitlines()]
                  + [f"-{ln}" for ln in ssh_before.splitlines()
                     if ln not in guard_after.splitlines()])
    c.check("share issue/revoke left ssh guard byte-identical",
            guard_after == ssh_before, f"changed={guard_diff[:6]}")
    slice_text = cat(c, f"/var/lib/guarden/shared/{SHOP}/routes.toml")
    c.check("edge app keeps edge posture after tunnel promotion beside it",
            'destination = "edge"' in slice_text, ev(slice_text))


def auth(c):
    pw = decrypt(c, SHOP)
    entry = cat(c, f"/var/lib/guarden/edge/basicauth/{SHOP}.htpasswd").strip()
    store = cat(c, f"{HOME}{SHOP}/home/.local/share/containers/storage/secrets/filedriver/"
                   "secretsdata.json")
    stat = c.vm.run(["stat", "-c", "%a %U:%G", f"/var/lib/guarden/edge/basicauth/{SHOP}.htpasswd"],
                    timeout=30)[1]
    c.check("mint synchronous: store holds login, htpasswd entry verifies against blob",
            entry == f"{SHOP}:{sha1_entry(pw)}" and base64.b64encode(pw.encode()).decode() in store
            and stat.strip() == "640 root:edge", f"entry={entry} stat={stat.strip()}")
    codes = [client_code(c, "staging.web"), client_code(c, "staging.web", creds=f"{SHOP}:wrong")]
    code, body, _ = client(c, "staging.web", creds=f"{SHOP}:{pw}")
    c.check("no creds 401, wrong creds 401, right creds 200 marker",
            codes == ["401", "401"] and code == "200" and "version=v1" in body,
            f"codes={codes} code={code}")
    R(c, ["weedr", "secret", "set", SHOP, "GUARDEN_BASICAUTH"], "rotate basicauth",
      input="s4-rotated-pw\n", timeout=120)
    entry2 = cat(c, f"/var/lib/guarden/edge/basicauth/{SHOP}.htpasswd").strip()
    c.check("rotation rewrites htpasswd entry to new value, one line",
            entry2 == f"{SHOP}:{sha1_entry('s4-rotated-pw')}" and "rotated" not in entry2, entry2)

    seen_new = {}

    def new_works():
        seen_new["code"] = client_code(c, "staging.web", creds=f"{SHOP}:s4-rotated-pw")
        return seen_new["code"] == "200"

    ok = c.wait_for(new_works, timeout=90)
    old_code = client_code(c, "staging.web", creds=f"{SHOP}:{pw}")
    c.check("rotated login works at edge",
            bool(ok), f"new_code={seen_new.get('code')} old_code={old_code}",
            defect="rotated basic-auth login is rejected at the edge although blob and "
                   "htpasswd entry agree on the new value (see report)"
            if not ok else None)
    c.check("old login refused after rotation", old_code == "401",
            f"old_code={old_code}")
    R(c, ["weedr", "basicauth", "off", SHOP], "basicauth off", timeout=120)
    roots_sync(c, "roots sync after basicauth off")
    seen_off = {}

    def off_ok():
        seen_off["code"] = client_code(c, "staging.web")
        return seen_off["code"] == "200"

    ok = c.wait_for(off_ok, timeout=90)
    dyn = cat(c, f"/var/lib/guarden/edge/dynamic/{SHOP}.yml")
    c.check("opt-out removes middleware: no-creds 200, blob remains",
            bool(ok) and "basicAuth" not in dyn
            and cat(c, f"/etc/guarden/creds/{SHOP}/GUARDEN_BASICAUTH.cred") != "",
            f"no-creds code={seen_off.get('code')} dyn[:200]={dyn[:200]}")
    rc, out, err, _ = next_poke(c, "main", shop_tree("v1", extra="basicauth: false"))
    c.check("manifest attempting basicauth opt-out refused rc=2 naming basicauth",
            rc == 2 and "basicauth" in out + err, f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "basicauth", "on", SHOP], "basicauth back on", timeout=120)
    roots_sync(c, "roots sync after basicauth on")
    seen_on = {}

    def on_401():
        seen_on["code"] = client_code(c, "staging.web")
        return seen_on["code"] == "401"

    c.check("basicauth restored: no-creds 401 again",
            bool(c.wait_for(on_401, timeout=90)), f"no-creds code={seen_on.get('code')}")
    dyn = cat(c, f"/var/lib/guarden/edge/dynamic/{PROT}.yml")
    authfile = cat(c, "/var/lib/guarden/edge/dynamic/_guarden-forward-auth.yml")
    code, body, _ = client(c, "staging.web.example.com")
    c.check("authelia forward-auth on protected route only; no-session does not reach app",
            dyn.count("- guarden-forward-auth") == 1 and "basicAuth" not in dyn
            and "authelia-production" in authfile and "/api/authz/forward-auth" in authfile
            and code in ("302", "401") and "version=" not in body,
            f"count={dyn.count('- guarden-forward-auth')} code={code} {ev(authfile, body)}")
    for argv in (["weedr", "expose", "set", "ghost-staging", "tunnel"],
                 ["weedr", "basicauth", "off", "ghost-staging"]):
        rc, out, err = c.vm.run(argv, timeout=120)
        c.check(f"unknown service refused: {' '.join(argv[1:3])}",
                rc != 0 and "ghost" in out + err, f"rc={rc} {ev(out, err)}")


def tcp(c):
    ep = pubs(c, EDGE)
    slot = ep.get("tcp0")
    app = pubs(c, TCP)["web"]
    c.must(slot, f"edge registry allocates no tcp0 slot publication: {ev(reg(c, EDGE))}")
    rc, out, err = local_run(["curl", "-s", "-m", "6", f"http://{c.vm.addr}:1080/"], timeout=60)
    c.check("unclaimed slot port from client refused (curl 28, firewall drops)", rc == 28,
            f"rc={rc} slotpub={slot} {ev(out, err)}")
    R(c, ["weedr", "tcp", "open", TCP, "socks", "tcp0"], "tcp claim tcp0", timeout=300)
    conf = cat(c, "/etc/guarden/firewall/50-services.conf")
    roots_sync(c, "roots sync after tcp claim")
    dyn = cat(c, f"/var/lib/guarden/edge/dynamic/{TCP}.yml")
    def dial():
        rc2, out2, _ = local_run(["curl", "-s", "-m", "10", f"http://{c.vm.addr}:1080/"],
                                timeout=60)
        return out2 if rc2 == 0 and "version=vtcp1" in out2 else None
    banner = c.wait_for(dial, timeout=120)
    c.check("slot DNATs to edge publication never container port; client dial gets app banner",
            f"dport 1080 DNAT to 127.0.0.1:{slot}" in conf
            and f"dport 1080 DNAT to 127.0.0.1:{app}" not in conf
            and f"dport {slot} jump ACCEPT" in conf and bool(banner),
            f"slot={slot} app={app} banner={ev(banner or '')}")
    c.check("tcp router rendered on slot, no HTTP router in tcp file",
            "tcp:" in dyn and "tcp0" in dyn and "HostSNI" in dyn
            and f"{TCP}:{app}" in dyn and "Host(`" not in dyn, ev(dyn))
    rc, out, err = local_run(["curl", "-s", "-m", "6", f"http://{c.vm.addr}:1081/"], timeout=60)
    c.check("second slot stays unclaimed and refused (curl 28)", rc == 28,
            f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "port", "open", TCP, "8080/tcp"], timeout=120)
    c.check("direct port grant on tcp-routed container refused rc=2",
            rc == 2, f"rc={rc} {ev(out, err)}")


def port_grant(c):
    pub = pubs(c, SHOP)["web"]
    conf = cat(c, "/etc/guarden/firewall/50-services.conf")
    rc, out, err = local_run(["curl", "-s", "-m", "6", f"http://{c.vm.addr}:8333/"], timeout=60)
    c.check("pending port request installs nothing: client refused (curl 28), no DNAT",
            rc == 28 and "dport 8333 DNAT" not in conf, f"rc={rc} {ev(out, err)}")
    thread, box = kit.spawn(lambda: next_poke(c, "main", shop_tree("v2g")))
    rc, out, err = c.vm.run(["weedr", "port", "open", SHOP, "8333/tcp"], timeout=300)
    poke_result = kit.finish_thread(c, thread, box, 900, "concurrent deploy")
    poke_rc = poke_result[0] if poke_result else None
    overrides = cat(c, f"/etc/guarden/services/{SHOP}/overrides.toml")
    conf = cat(c, "/etc/guarden/firewall/50-services.conf")
    c.check("port open during concurrent deploy survives: grant and retention seed present",
            rc == 0 and poke_rc == 0 and "8333" in overrides and "keep_last" in overrides
            and f"dport 8333 DNAT to 127.0.0.1:{pub}" in conf,
            f"open_rc={rc} poke_rc={poke_rc} {ev(out, err)} "
            f"poke={ev(poke_result[1], poke_result[2]) if poke_result else 'none'} "
            f"{ev(overrides)}")
    code, body, _ = client(c, "bogus.invalid", port=8333)
    c.check("granted port dials service directly bypassing edge (bogus host still 200)",
            code == "200" and "version=v2g" in body, f"code={code} {ev(body)}")
    R(c, ["weedr", "port", "close", SHOP, "8333/tcp"], "port close", timeout=300)
    rc, out, err = local_run(["curl", "-s", "-m", "6", f"http://{c.vm.addr}:8333/"], timeout=60)
    conf = cat(c, "/etc/guarden/firewall/50-services.conf")
    c.check("port close removes DNAT, client refused again",
            rc != 0 and "dport 8333 DNAT" not in conf, f"rc={rc} {ev(out, err)}")


LISTENER = ("import socket\n"
            "s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
            "s.bind(('127.0.0.1', 51820)); s.settimeout(10)\n"
            "try:\n d,_=s.recvfrom(64); open('/tmp/fwprobe.out','w').write(d.decode())\n"
            "except socket.timeout:\n pass\n")


def udp_probe(c, svc):
    script = (f'rm -f /tmp/fwprobe.out; python3 -c "{LISTENER}" & sleep 1; '
              f'printf fwprobe | runuser -u {svc} -- nc -u -w2 127.0.0.1 51820; '
              'sleep 1; cat /tmp/fwprobe.out 2>/dev/null')
    rc, out, err = c.vm.run(script, timeout=60)
    return "fwprobe" in out, f"rc={rc} {ev(out, err)}"


def firewall(c):
    conf_path = "/etc/guarden/firewall/50-services.conf"
    got, evd = udp_probe(c, SHOP)
    c.check("requested rule pending: service udp to loopback listener not delivered",
            "51820" not in cat(c, conf_path) and not got, evd)
    for argv, want, needle in (
            (["weedr", "firewall", "open", SHOP, "invented-rule"], 2, "invented-rule"),
            (["weedr", "firewall", "open", "ghost-staging", "wg-peer"], 1, "ghost")):
        rc, out, err = c.vm.run(argv, timeout=300)
        c.check(f"firewall open refused rc={want} ({' '.join(argv[2:])})",
                rc == want and needle in out + err, f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "firewall", "open", SHOP, "wg-peer"], "open wg-peer shop", timeout=300)
    R(c, ["weedr", "firewall", "open", TUN, "wg-peer2"], "open wg-peer2 tunapp", timeout=300)
    conf = cat(c, conf_path)
    lines = [ln for ln in conf.splitlines() if "51820" in ln and not ln.strip().startswith("#")]
    listing = c.vm.run(["weedr", "firewall", "list"], timeout=120)[1]
    deny = max((i for i, ln in enumerate(conf.splitlines()) if "jump DROP" in ln), default=-1)
    grant = max((i for i, ln in enumerate(conf.splitlines())
                 if "51820" in ln and not ln.strip().startswith("#")), default=-1)
    c.check("two names one rule: single 51820 line above deny, list carries both names once",
            len(lines) == 1 and grant < deny and SHOP in listing and TUN in listing
            and listing.count("51820") == 1, f"lines={lines} grant@{grant} deny@{deny}")
    got, evd = udp_probe(c, SHOP)
    c.check("granted rule delivers packet to loopback listener past the deny",
            got, evd)
    R(c, ["weedr", "firewall", "close", SHOP, "wg-peer"], "close shop wg-peer", timeout=300)
    got, evd = udp_probe(c, SHOP)
    c.check("closing one name leaves rule (other service still asks)", got, evd)
    R(c, ["weedr", "firewall", "close", TUN, "wg-peer2"], "close tunapp wg-peer2", timeout=300)
    got, evd = udp_probe(c, SHOP)
    conf = cat(c, conf_path)
    jumps = [ln for ln in conf.splitlines() if "jump" in ln]
    last_jump = jumps[-1] if jumps else ""
    c.check("last close removes rule; deny still last jump line",
            not got and "51820" not in conf and "DROP" in last_jump,
            f"delivered={got} last={last_jump.strip()} conf_tail={ev(conf)}")


def isolation(c):
    def exec_sh(args, script):
        return kit.podman_as(c, SHOP, "exec", *args, f"{SHOP}-web", "sh", "-c", script)
    rc, out, err = exec_sh([], "wget -qO- http://127.0.0.1:8333/")
    c.check("control: container reaches own service on pod port", rc == 0 and "version=v2g" in out,
            f"rc={rc} {ev(out, err)}")
    rc, out, err = exec_sh([], "wget -T 5 -qO- http://10.0.2.2:22/")
    c.check("container cannot dial host sshd via gateway (dropped, wget timed out)",
            rc == 1 and "timed out" in out + err, f"rc={rc} {ev(out, err)}")
    tunpub = pubs(c, TUN)["web"]
    rc, out, err = exec_sh([], f"wget -T 5 -qO- http://10.0.2.2:{tunpub}/")
    c.check("container cannot dial other service publication directly (timed out)",
            rc == 1 and "timed out" in out + err,
            f"rc={rc} tunpub={tunpub} {ev(out, err)}")
    rc, out, err = exec_sh([], "wget -qO- http://example.com/ | head -c 200")
    c.check("container DNS works (example.com fetched)", rc == 0 and "Example Domain" in out,
            f"rc={rc} {ev(out, err)}")
    rc, out, err = exec_sh(["-u", "0"], "wget -qO- http://example.com/ | head -c 200")
    c.check("uid 0 in container resolves (stub accept)",
            rc == 0 and "Example Domain" in out, f"rc={rc} {ev(out, err)}")
    uid = c.vm.run(["id", "-u", SHOP], timeout=30)[1].strip()
    conf = cat(c, "/etc/guarden/firewall/50-services.conf")
    c.check("stub resolver accepts udp+tcp rendered for shop uid above deny",
            f"uid-owner {uid}" in conf and "127.0.0.53" in conf and "proto udp" in conf
            and "proto tcp" in conf, f"uid={uid}")
    rc2, out2, err2 = c.vm.run(["runuser", "-u", SHOP, "--", "cat",
                                f"{HOME}{TUN}/state/data/data/marker"], timeout=30)
    rc3, out3, err3 = c.vm.run(["runuser", "-u", SHOP, "--", "cat",
                                f"{HOME}{SHOP}/state/data/data/marker"], timeout=30)
    c.check("service user reads own state, cannot read other service state",
            rc3 == 0 and out3.strip() and rc2 != 0,
            f"own rc={rc3} {ev(out3)} other rc={rc2} {ev(err2)}")


def broken(c):
    conf = "/etc/guarden/firewall/50-services.conf"
    before = c.vm.run(["sha256sum", conf], timeout=30)[1]
    pw = decrypt(c, SHOP)
    def ok():
        return client(c, "staging.web", creds=f"{SHOP}:{pw}")
    code0, body0, _ = ok()
    rc, out, err, _ = next_poke(c, "main", shop_tree("vbroken", extra="boguskey: true"))
    code1, body1, _ = ok()
    after = c.vm.run(["sha256sum", conf], timeout=30)[1]
    c.check("broken manifest poke rc=2 naming key; firewall hash and edge answer unchanged",
            rc == 2 and "boguskey" in out + err and before == after
            and (code0, body0) == (code1, body1) and code1 == "200",
            f"rc={rc} codes={code0}/{code1} {ev(out, err)}")


def reboot(c):
    before = kit.boot_id(c)
    c.vm.run("nohup systemctl reboot >/dev/null 2>&1 & echo rebooting", timeout=30)
    kit.wait_new_boot(c, before)
    c.must(c.wait_for(lambda: kit.ssh_hose(c, "check")[0] == 0, timeout=180),
           "ssh hose check never worked after reboot")

    def unit_state(svc, unit):
        en = c.vm.run(["systemctl", "--user", "--machine", f"{svc}@", "is-enabled", unit],
                      timeout=60)
        ac = c.vm.run(["systemctl", "--user", "--machine", f"{svc}@", "is-active", unit],
                      timeout=60)
        st = c.vm.run(["loginctl", "show-user", svc, "-p", "Linger", "-p", "State"], timeout=60)
        return en, ac, st

    def unit_symptom(svc, unit):
        en, ac, st = unit_state(svc, unit)
        enabled_dead = en[1].strip() in ("enabled", "generated") and ac[1].strip() != "active"
        return enabled_dead or "State=lingering" not in st[1], (en, ac, st)

    seen_http, seen_tcp = {}, {}

    def http_ok():
        rc, out, _ = local_run(["curl", "-s", "-i", "-m", "10", "--resolve",
                                f"staging.web:80:{c.vm.addr}", "http://staging.web/"], timeout=60)
        first = out.splitlines()[0] if out.splitlines() else ""
        seen_http.update(rc=rc, first=first)
        parts = first.split()
        return len(parts) > 1 and parts[1] == "301"

    def tcp_ok():
        rc, out, _ = local_run(["curl", "-s", "-m", "10", f"http://{c.vm.addr}:1080/"], timeout=60)
        seen_tcp.update(rc=rc, out=out[:80])
        return rc == 0 and "version=vtcp1" in out

    ok1 = c.wait_for(http_ok, timeout=180)
    symptom1, state1 = unit_symptom(EDGE, "traefik.service") if not ok1 else (False, None)
    c.check("after reboot: http redirect via DNAT answers from client", bool(ok1),
            f"curl={seen_http} unit={state1}",
            defect="#new: edge quadlet unit generated but inactive in its user manager after reboot"
            if symptom1 else None)
    ok2 = c.wait_for(tcp_ok, timeout=120)
    symptom2, state2 = unit_symptom(TCP, "web.service") if not ok2 else (False, None)
    c.check("after reboot: tcp slot dial answers from client", bool(ok2),
            f"curl={seen_tcp} unit={state2}",
            defect="#new: tcp-routed service quadlet unit generated but inactive in its "
                   "user manager after reboot" if symptom2 else None)


STEPS = [
    ("setup edge, apps, auth providers", setup),
    ("4.1 off-box http via DNAT to edge", edge_http),
    ("4.2 tls default cert and ACME websecure", tls),
    ("4.3 tunnel route, hosts fence, warp dial, share", tunnel),
    ("4.4 basicauth mint rotate optout, authelia", auth),
    ("4.5 tcp route through edge slot", tcp),
    ("4.6 port grant survives concurrent deploy", port_grant),
    ("4.7 firewall rule dedupe by name", firewall),
    ("4.8 container and service isolation probes", isolation),
    ("4.9 broken manifest never installed", broken),
    ("4.10 reboot keeps forwarding and ssh", reboot),
]
