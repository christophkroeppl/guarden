import base64
import hashlib
import json
import re
import time
from pathlib import Path

import kit
from kit import HOST_TOML, cat, ev, local_run, poke, reg, tree, wait_body

R, setup_host = kit.R, kit.setup_host
HOME = "/var/lib/guarden/services/"
SHOP, TUN, TCP, PROT = "shop-staging", "tunapp-staging", "tcpapp-staging", "protapp-staging"
EDGE = "traefik-production"
S = {"n": 0}


def serve(port):
    return ("#!/bin/sh\n"
            "cat > /tmp/handle.sh <<'EOS'\n"
            "#!/bin/sh\n"
            ": > /tmp/last-request.txt\n"
            "cr=$(printf '\\r')\n"
            "while IFS= read -r line; do\n"
            "  printf '%s\\n' \"$line\" >> /tmp/last-request.txt\n"
            "  [ \"$line\" = \"\" ] || [ \"$line\" = \"$cr\" ] && break\n"
            "done\n"
            "user=$(sed -n 's/^[Rr]emote-[Uu]ser:[[:space:]]*//p' /tmp/last-request.txt "
            "| head -n 1 | tr -d '\\r')\n"
            "[ -e /data/marker ] || printf '%s\\n' \"$(cat /srv/version.txt)\" > /data/marker\n"
            "[ -e /bulk/bulkmarker ] || printf 'bulk-%s\\n' \"$(cat /srv/version.txt)\" "
            "> /bulk/bulkmarker\n"
            "printf 'HTTP/1.1 200 OK\\r\\nContent-Type: text/plain\\r\\n"
            "Connection: close\\r\\n\\r\\n'\n"
            "printf 'version=%s\\nmarker=%s\\nbulk=%s\\nremote-user=%s\\n' "
            "\"$(cat /srv/version.txt)\" \"$(cat /data/marker)\" "
            "\"$(cat /bulk/bulkmarker)\" \"$user\"\n"
            "EOS\n"
            "chmod +x /tmp/handle.sh\n"
            f"while true; do nc -l -p {port} -e /tmp/handle.sh; done\n")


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


def shop_tree(version, host="web", **kw):
    return app_tree("shop", version, port=8333, routes=[{"host": host}],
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

    seen_stable = c.wait_for(stable, timeout=180)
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
    rc2, out2, err2 = c.vm.run(["runuser", "-u", TUN, "--", "curl", "-sk", "-m", "5",
                                "--resolve", "staging.tun:443:127.0.0.1",
                                "https://staging.tun/"], timeout=60)
    websecure_pub = pubs(c, EDGE)["websecure"]
    rc3, out3, err3 = c.vm.run(["runuser", "-u", "cloudflared-production",
                                "--", "curl", "-s", "-m", "5",
                                f"http://127.0.0.1:{tunpub}/"], timeout=60)
    rc4, out4, err4 = c.vm.run(
        ["runuser", "-u", "cloudflared-production", "--", "curl", "-sk",
         "-m", "5", "--resolve", f"staging.tun:{websecure_pub}:127.0.0.1",
         f"https://staging.tun:{websecure_pub}/"], timeout=60)
    c.check("connector uid dials warpsecure to app 200, app and websecure publications "
            "directly both fail; non-connector uid refused",
            rc == 0 and "version=vtun1" in out and rc2 != 0 and rc3 != 0 and rc4 != 0,
            f"rc={rc}/{rc2}/{rc3}/{rc4} {ev(out, err, out2, err2, out3, err3, out4, err4)}")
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
    rc, out, err = c.vm.run(["weedr", "share", "issue", TUN, "bob@example.com", "--until",
                             "2d"], timeout=120)
    issued_bob = re.search(r"issued ([0-9a-f]+)", out)
    c.must(rc == 0 and issued_bob, f"bob share issue rc={rc}: {ev(out, err)}")
    if issued:
        R(c, ["weedr", "share", "revoke", issued.group(1)], "share revoke", timeout=120)
    R(c, ["weedr", "share", "reconcile"], "share reconcile after revoke", timeout=300)
    proj_after = cat(c, "/var/lib/guarden/share/projection.json")
    c.check("revoked share gone from projection; surviving grant still there",
            "alice@example.com" not in proj_after and "bob@example.com" in proj_after
            and "staging.tun" in proj_after,
            ev(proj_after))
    rc, out, err = c.vm.run(["weedr", "share", "issue", TUN, "carol@example.com", "--until",
                             "1s"], timeout=120)
    c.must(rc == 0, f"1s share issue rc={rc}: {ev(out, err)}")

    def carol_expired():
        _, list_out, _ = c.vm.run(["weedr", "share", "list"], timeout=60)
        return list_out if "carol@example.com" in list_out and "expired" in list_out \
            else None

    c.must(c.wait_for(carol_expired, timeout=60), "1s share grant never listed expired")
    R(c, ["weedr", "share", "reconcile"], "share reconcile after 1s grant expiry", timeout=300)
    proj_after = cat(c, "/var/lib/guarden/share/projection.json")
    c.check("expired 1s share gone from projection; surviving grant still there",
            "carol@example.com" not in proj_after and "bob@example.com" in proj_after,
            ev(proj_after))
    issued2 = issued_bob
    R(c, ["weedr", "share", "reconcile"], "share reconcile with live grant", timeout=300)
    proj_before = cat(c, "/var/lib/guarden/share/projection.json")
    record_path = f"/var/lib/guarden/share/{issued2.group(1)}.toml"
    R(c, ["truncate", "-s", "0", record_path], "truncate issuance record", timeout=60)
    rc, out, err = c.vm.run(["weedr", "share", "reconcile"], timeout=300)
    c.check("unreadable issuance record: reconcile rc=1, projection byte-identical",
            rc == 1 and "issuance" in out + err
            and cat(c, "/var/lib/guarden/share/projection.json") == proj_before,
            f"rc={rc} {ev(out, err)}")
    R(c, ["rm", "-f", record_path], "remove truncated issuance record", timeout=60)
    R(c, ["weedr", "share", "reconcile"], "share reconcile after record cleanup", timeout=300)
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
    shop_reg = cat(c, f"/var/lib/guarden/registry/{SHOP}.toml")
    rc, out, err = c.vm.run(["weedr", "expose", "set", SHOP, "public"], timeout=120)
    c.check("expose staging service public refused rc=2 naming gated, record unchanged",
            rc == 2 and "gated" in out + err
            and cat(c, f"/var/lib/guarden/registry/{SHOP}.toml") == shop_reg,
            f"rc={rc} {ev(out, err)}")
    edge_uid = c.vm.run(["id", "-u", EDGE], timeout=30)[1].strip()
    provider = "/etc/guarden/edge/auth-provider"
    marker = cat(c, provider)
    R(c, f"echo nosuchservice-production > {provider}", "the route sync fails", timeout=30)
    rc, out, err = c.vm.run(["weedr", "expose", "set", TUN, "loopback"], timeout=300)
    c.check("a withdrawal that did not reach the router says so, names the repeat and fails",
            rc == 1 and "still" in err and "roots sync" in err and "exposure loopback" not in out
            and 'hostname: "staging.tun"' in cat(c, "/var/lib/guarden/tunnel/config.yml"),
            f"rc={rc} {ev(out, err)}")
    R(c, ["tee", provider], "the route sync works again", input=marker, timeout=30)
    R(c, ["weedr", "expose", "set", TUN, "loopback"], "expose tunnel service loopback",
      timeout=300)
    roots_sync(c, "roots sync after loopback demotion")
    tconf_after = cat(c, "/var/lib/guarden/tunnel/config.yml")
    edge_file_gone = c.vm.run(
        ["test", "!", "-e", f"/var/lib/guarden/edge/dynamic/{TUN}.yml"], timeout=30)[0] == 0
    svc_conf = cat(c, f"/etc/guarden/firewall/services/{TUN}.conf")
    accept_gone = (f"uid-owner {edge_uid} daddr 127.0.0.1 proto tcp dport {tunpub}"
                   not in svc_conf)
    code_after = c.wait_for(lambda: client_code(c, "staging.tun") == "404" and "404",
                            timeout=120)
    c.check("loopback demotion+sync removes tunnel ingress row, edge file and edge "
            "accept; host answers 404",
            'hostname: "staging.tun"' not in tconf_after and edge_file_gone
            and accept_gone and code_after == "404",
            f"edge_file_gone={edge_file_gone} accept_gone={accept_gone} "
            f"code={code_after} {ev(tconf_after, svc_conf)}")
    private_deploy(c)


def private_deploy(c):
    uid = c.vm.run(["id", "-u", TUN], timeout=30)[1].strip()
    dropin = f"/etc/containers/systemd/users/{uid}/web.container.d/90-admin.conf"
    R(c, ["install", "-D", "-m", "0644", "/dev/stdin", dropin], "admin drop-in for tunapp",
      input="[Container]\nEnvironment=FROM_ADMIN=1\n", timeout=30)
    files = app_tree("tunapp", "vtun2", routes=[{"host": "tun"}], firewall=["wg-peer2"])
    files[".guarden/quadlet/web.container"] += "Environment=FROM_APP=1\nEnvironment=ALSO_APP=1\n"
    rc, out, err, _ = next_poke(c, "main", files, key=S["keys"]["tunapp"])
    c.must(rc == 0, f"deploy tunapp on loopback rc={rc}: {ev(out, err)}")
    env = kit.podman_as(c, TUN, "exec", f"{TUN}-web", "env")[1].split()
    c.check("an admin's drop-in adds to the environment of the app",
            {"FROM_ADMIN=1", "FROM_APP=1", "ALSO_APP=1"} <= set(env), ev("\n".join(env)))
    R(c, ["weedr", "expose", "set", TUN, "tunnel"], "expose tunapp again", timeout=300)
    reached = c.wait_for(lambda: c.vm.run(
        ["runuser", "-u", "cloudflared-production", "--", "curl", "-sk", "-m", "10",
         "--resolve", "staging.tun:443:127.0.0.1", "https://staging.tun/"],
        timeout=30)[1].find("version=vtun2") >= 0, timeout=90)
    c.check("a service deployed on loopback is reached as soon as it is exposed", bool(reached))
    R(c, ["rm", "-r", str(Path(dropin).parent)], "remove the drop-in", timeout=30)
    R(c, ["weedr", "expose", "set", TUN, "loopback"], "tunapp back to loopback", timeout=300)


def failed_rotation(c):
    dropin, fail_once = "/etc/systemd/user/traefik.service.d/50-s4.conf", "/tmp/s4-fail-once"
    R(c, ["install", "-D", "-m", "0644", "/dev/stdin", dropin], "the edge's next start fails",
      input=f"[Service]\nExecStartPre=/bin/sh -c '! rm {fail_once}'\n", timeout=30)
    R(c, ["install", "-o", EDGE, "/dev/null", fail_once], "once", timeout=30)
    rc, out, err = c.vm.run(["weedr", "secret", "set", SHOP, "GUARDEN_BASICAUTH"],
                            input="s4-third-pw\n", timeout=300)
    entry = cat(c, f"/var/lib/guarden/edge/basicauth/{SHOP}.htpasswd").strip()
    old_works = c.wait_for(lambda: client_code(c, "staging.web", creds=f"{SHOP}:s4-rotated-pw")
                           == "200", timeout=90)
    typed = client_code(c, "staging.web", creds=f"{SHOP}:s4-third-pw")
    c.check("a rotation the edge does not start with is taken back: the old login works",
            rc == 1 and "was not rotated" in out + err and decrypt(c, SHOP) == "s4-rotated-pw"
            and entry == f"{SHOP}:{sha1_entry('s4-rotated-pw')}" and old_works and typed == "401",
            f"rc={rc} old_works={old_works} typed={typed} {ev(out, err)}")
    R(c, ["rm", "-f", dropin, fail_once], "the edge starts again", timeout=30)


def auth(c):
    pw = decrypt(c, SHOP)
    entry = cat(c, f"/var/lib/guarden/edge/basicauth/{SHOP}.htpasswd").strip()
    store = cat(c, f"{HOME}{SHOP}/home/.local/share/containers/storage/secrets/filedriver/"
                   "secretsdata.json")
    stat = c.vm.run(["stat", "-c", "%a %U:%G", f"/var/lib/guarden/edge/basicauth/{SHOP}.htpasswd"],
                    timeout=30)[1]
    entry_ok = entry == f"{SHOP}:{sha1_entry(pw)}"
    c.check("mint synchronous: store holds login, htpasswd entry verifies against blob",
            entry_ok and base64.b64encode(pw.encode()).decode() in store
            and stat.strip() == "640 root:edge",
            f"entry_matches={entry_ok} stat={stat.strip()}")
    codes = [client_code(c, "staging.web"), client_code(c, "staging.web", creds=f"{SHOP}:wrong")]
    code, body, _ = client(c, "staging.web", creds=f"{SHOP}:{pw}")
    c.check("no creds 401, wrong creds 401, right creds 200 marker",
            codes == ["401", "401"] and code == "200" and "version=v1" in body,
            f"codes={codes} code={code}")
    R(c, ["weedr", "secret", "set", SHOP, "GUARDEN_BASICAUTH"], "rotate basicauth",
      input="s4-rotated-pw\n", timeout=120)
    entry2 = cat(c, f"/var/lib/guarden/edge/basicauth/{SHOP}.htpasswd").strip()
    rotated_ok = entry2 == f"{SHOP}:{sha1_entry('s4-rotated-pw')}"
    c.check("rotation rewrites htpasswd entry to new value, one line",
            rotated_ok and "rotated" not in entry2,
            f"entry_matches={rotated_ok} lines={len(entry2.splitlines())}")

    seen_new = {}

    def new_works():
        seen_new["code"] = client_code(c, "staging.web", creds=f"{SHOP}:s4-rotated-pw")
        return seen_new["code"] == "200"

    ok = c.wait_for(new_works, timeout=90)
    old_code = client_code(c, "staging.web", creds=f"{SHOP}:{pw}")
    c.check("rotated login works at edge",
            bool(ok), f"new_code={seen_new.get('code')} old_code={old_code}")
    c.check("old login refused after rotation", old_code == "401",
            f"old_code={old_code}")
    failed_rotation(c)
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
    edge_pw = decrypt(c, "authelia-production")

    def firstfactor(password, jar=None):
        argv = ["curl", "-sk", "-m", "12", "-u", f"authelia-production:{edge_pw}",
                "--resolve", f"authelia.example.com:443:{c.vm.addr}",
                "-H", "Content-Type: application/json", "-w", "\nCODE:%{http_code}",
                "-o", "/dev/null", "-d",
                json.dumps({"username": "guarden", "password": password,
                            "keepMeLoggedIn": False}),
                "https://authelia.example.com/api/firstfactor"]
        if jar:
            argv[1:1] = ["-c", jar]
        rc, out, err = local_run(argv, timeout=60)
        return out.rpartition("\nCODE:")[2].strip(), f"rc={rc} {ev(out, err)}"

    wrong_code, wrong_ev = firstfactor("wrong-password")
    c.check("authelia firstfactor wrong password answers 401", wrong_code == "401",
            f"code={wrong_code} {wrong_ev}")
    jar_path = str(c.vm.workdir / "authelia-cookies.txt")

    def login():
        code_try, _ = firstfactor("authelia-pw-s4", jar_path)
        return code_try if code_try == "200" else None

    ok_code = c.wait_for(login, timeout=90)
    jar_text = Path(jar_path).read_text() if Path(jar_path).exists() else ""
    c.check("authelia firstfactor right password answers 200 with session cookie",
            ok_code == "200" and "authelia_session" in jar_text,
            f"code={ok_code} jar_has_session={'authelia_session' in jar_text}")
    del_rc, del_out, del_err = kit.podman_as(
        c, PROT, "exec", f"{PROT}-web", "rm", "-f", "/tmp/last-request.txt")
    c.must(del_rc == 0, f"delete last-request before spoof rc={del_rc}: {ev(del_out, del_err)}")
    rc, out, err = local_run(
        ["curl", "-sk", "-m", "12", "-H", "Remote-User: spoofed-d1-user", "--resolve",
         f"staging.web.example.com:443:{c.vm.addr}", "-w", "\nCODE:%{http_code}",
         "https://staging.web.example.com/"], timeout=60)
    spoof_code = out.rpartition("\nCODE:")[2].strip()
    cat_rc, last_req, cat_err = kit.podman_as(c, PROT, "exec", f"{PROT}-web", "cat",
                                              "/tmp/last-request.txt")
    c.check("client-sent Remote-User without session does not reach the app",
            spoof_code in ("302", "401")
            and (cat_rc != 0 or "spoofed-d1-user" not in last_req)
            and "version=" not in out,
            f"code={spoof_code} request_file_rc={cat_rc} {ev(out, err, cat_err)}")
    def session_body():
        _, body_try, _ = local_run(
            ["curl", "-sk", "-m", "12", "-b", jar_path, "--resolve",
             f"staging.web.example.com:443:{c.vm.addr}", "-w", "\nCODE:%{http_code}",
             "https://staging.web.example.com/"], timeout=60)
        return body_try if "remote-user=guarden" in body_try else None

    seen_body = c.wait_for(session_body, timeout=60)
    c.check("session cookie reaches protected route 200; app sees Remote-User guarden",
            seen_body is not None and "version=vprot1" in seen_body
            and "\nCODE:200" in seen_body, ev(seen_body or ""))
    def dyn_hashes():
        rc_h, out_h, err_h = c.vm.run("sha256sum /var/lib/guarden/edge/dynamic/*.yml",
                                      timeout=60)
        c.must(rc_h == 0 and out_h.strip(),
               f"edge dynamic hashes unreadable rc={rc_h}: {ev(out_h, err_h)}")
        return out_h

    dyn_before = dyn_hashes()
    R(c, "printf 'nosuchservice-production\\n' > /etc/guarden/edge/auth-provider",
      "marker names missing service", timeout=60)
    rc, out, err = c.vm.run(["runuser", "-u", "guarden", "--",
                             "/usr/lib/guarden/bin/roots", "sync"], timeout=300)
    dyn_after = dyn_hashes()
    c.check("auth marker naming missing service: roots sync rc=1, edge files byte-identical",
            rc == 1 and "nosuchservice-production" in out + err and dyn_after == dyn_before,
            f"rc={rc} {ev(out, err)}")
    R(c, "printf 'authelia-production\\n' > /etc/guarden/edge/auth-provider",
      "restore auth provider marker", timeout=60)
    roots_sync(c, "roots sync with restored marker")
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
    provider = "/etc/guarden/edge/auth-provider"
    R(c, f"echo nosuchservice-production > {provider}", "the route sync fails", timeout=30)
    rc, out, err = c.vm.run(["weedr", "tcp", "close", TCP, "socks"], timeout=300)
    c.check("tcp close with a failing route sync closes the port and does not answer success",
            rc == 1 and "was released" in err
            and "dport 1080 DNAT" not in cat(c, "/etc/guarden/firewall/50-services.conf"),
            f"rc={rc} {ev(out, err)}")
    R(c, f"echo authelia-production > {provider}", "the route sync works again", timeout=30)
    R(c, ["weedr", "tcp", "open", TCP, "socks", "tcp0"], "tcp claim tcp0 again", timeout=300)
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
    conf = cat(c, "/etc/guarden/firewall/50-services.conf")
    shop_overrides = cat(c, f"/etc/guarden/services/{SHOP}/overrides.toml")
    rc, out, err = c.vm.run(["weedr", "port", "open", SHOP, "9999/tcp"], timeout=120)
    c.check("port open of unrequested port refused rc=2, conf and overrides unchanged",
            rc == 2 and cat(c, "/etc/guarden/firewall/50-services.conf") == conf
            and cat(c, f"/etc/guarden/services/{SHOP}/overrides.toml") == shop_overrides,
            f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "port", "open", TUN, "8080/tcp"], "grant tunapp 8080", timeout=300)
    conf = cat(c, "/etc/guarden/firewall/50-services.conf")
    prot_overrides = cat(c, f"/etc/guarden/services/{PROT}/overrides.toml")
    rc, out, err = c.vm.run(["weedr", "port", "open", PROT, "8080/tcp"], timeout=120)
    c.check("port held by another service refused rc=1 naming holder, conf+overrides same",
            rc == 1 and TUN in out + err
            and cat(c, "/etc/guarden/firewall/50-services.conf") == conf
            and cat(c, f"/etc/guarden/services/{PROT}/overrides.toml") == prot_overrides,
            f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "port", "close", TUN, "8080/tcp"], "close tunapp 8080 grant", timeout=300)


LISTENER = ("import socket\n"
            "s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
            "s.bind(('127.0.0.1', 51820)); s.settimeout(10)\n"
            "open('/tmp/fwprobe.ready','w').write('ready')\n"
            "try:\n d,_=s.recvfrom(64); open('/tmp/fwprobe.out','w').write(d.decode())\n"
            "except socket.timeout:\n pass\n")


def udp_probe(c, svc):
    script = (f'rm -f /tmp/fwprobe.out /tmp/fwprobe.ready; '
              f'python3 -c "{LISTENER}" & pid=$!; '
              'for i in $(seq 1 100); do [ -e /tmp/fwprobe.ready ] && break; '
              'sleep 0.1; done; '
              f'printf fwprobe | runuser -u {svc} -- nc -u -w2 127.0.0.1 51820; '
              'for i in $(seq 1 50); do [ -e /tmp/fwprobe.out ] && break; '
              'sleep 0.1; done; '
              'kill $pid 2>/dev/null; wait $pid 2>/dev/null; '
              'cat /tmp/fwprobe.out 2>/dev/null')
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
    unloadable = "/etc/guarden/firewall/40-s4.conf"
    c.vm.run(["cp", "/dev/stdin", unloadable], input="no ferm rule;\n", timeout=30)
    rules = cat(c, conf_path)
    rc, out, err = c.vm.run(["weedr", "firewall", "open", SHOP, "wg-peer"], timeout=300)
    c.check("rules that do not load are taken back",
            rc == 1 and "did not load" in err and cat(c, conf_path) == rules,
            f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["soil", "firewall", "--check"], timeout=300)
    c.check("soil reports the rules that are not in force",
            rc == 1 and "50-services.conf" in out + err, f"rc={rc} {ev(out, err)}")
    R(c, ["rm", unloadable], "remove the file ferm cannot read", timeout=30)
    R(c, ["soil", "firewall", "--apply"], "soil firewall --apply repairs the rules", timeout=300)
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
    posture = ("sed -i 's/^origin_allowlist = .*/origin_allowlist = \"%s\"/' "
               "/etc/guarden/guarden.toml")
    R(c, "rm -f /etc/guarden/cloudflare-ips.conf; " + posture % "cloudflare",
      "ask for the Cloudflare allowlist", timeout=30)
    rc, out, err = c.vm.run(["soil", "firewall", "--apply"], timeout=600)
    c.check("the allowlist comes into force without a list of addresses before",
            rc == 0 and "ctorigdstport 443 jump DROP" in cat(c, conf_path),
            f"rc={rc} {ev(out, err)}")
    R(c, posture % "off", "take the allowlist back", timeout=30)
    rc, out, err = c.vm.run(["soil", "firewall", "--apply"], timeout=600)
    c.check("the allowlist taken back is out of force",
            rc == 0 and "ctorigdstport 443" not in cat(c, conf_path), f"rc={rc} {ev(out, err)}")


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
    for user in ("root", "_apt", "ubuntu", SHOP):
        rc, out, err = c.vm.run(["runuser", "-u", user, "--", "getent", "ahostsv4",
                                 "example.com"], timeout=60)
        c.check(f"{user} resolves a name on the host", rc == 0 and out.strip(),
                f"rc={rc} {ev(out, err)}")
    rc2, out2, err2 = c.vm.run(["runuser", "-u", SHOP, "--", "cat",
                                f"{HOME}{TUN}/state/data/data/marker"], timeout=30)
    rc3, out3, err3 = c.vm.run(["runuser", "-u", SHOP, "--", "cat",
                                f"{HOME}{SHOP}/state/data/data/marker"], timeout=30)
    c.check("service user reads own state, cannot read other service state",
            rc3 == 0 and out3.strip() and rc2 != 0,
            f"own rc={rc3} {ev(out3)} other rc={rc2} {ev(err2)}")


def renamed_route(c):
    login = f"{SHOP}:{decrypt(c, SHOP)}"

    def answers(host):
        return client(c, host, creds=login)[:2]

    def state():
        return reg(c, SHOP), kit.info(c, SHOP), answers("staging.web")

    def refused(files, want, why, name):
        before = state()
        rc, out, err, _ = next_poke(c, "main", files)
        roots_sync(c)
        after, new_code = state(), answers("staging.shop")[0]
        c.check(f"{name}: old record, container and host stay",
                rc == want and why in out + err and before == after
                and after[1][0] and after[2][0] == "200" and new_code == "404",
                f"rc={rc} record_same={before[0] == after[0]} containers={before[1]}/{after[1]} "
                f"old={before[2]}/{after[2]} new={new_code} {ev(out, err)}")

    unbuildable = shop_tree("vunbuilt", host="shop")
    unbuildable["Containerfile"] += "RUN false\n"
    refused(unbuildable, 1, "podman build", "renamed route host with a failing build")
    refused(shop_tree("vheld", host="web.example.com"), 1, f"{PROT} already holds it",
            "route host renamed to one another service holds")
    private = f"/etc/guarden/services/{SHOP}/overrides.toml"
    granted = cat(c, private)
    R(c, ["tee", "-a", private], "the old route is private", timeout=30,
      input='\n[expose]\ntunnel = ["web"]\n')
    refused(shop_tree("vpublic", host="shop"), 1, private,
            "private route renamed to a public one")
    R(c, ["tee", private], "the old route is public again", timeout=30, input=granted)

    manifest = ".guarden/service.yml"
    files = shop_tree("vrenamed")
    files[".guarden/service.staging.yml"] = shop_tree("vrenamed", host="shop")[manifest]
    rc, out, err, _ = next_poke(c, "main", files)
    moved = c.wait_for(lambda: "version=vrenamed" in answers("staging.shop")[1]
                       and answers("staging.web")[0] == "404", timeout=90)
    c.check("poke that renames the route host deploys: new host serves it, old host 404",
            rc == 0 and moved, f"rc={rc} new={answers('staging.shop')} "
            f"old={answers('staging.web')} {ev(out, err)}")
    rc, out, err, _ = next_poke(c, "main", shop_tree("vback"))
    back = c.wait_for(lambda: "version=vback" in answers("staging.web")[1]
                      and answers("staging.shop")[0] == "404", timeout=90)
    c.check("rename back by dropping the track's own manifest deploys",
            rc == 0 and back, f"rc={rc} new={answers('staging.web')} "
            f"old={answers('staging.shop')} {ev(out, err)}")


def broken(c):
    conf = "/etc/guarden/firewall/50-services.conf"
    rc, out, err, _ = next_poke(c, "main", shop_tree("vfinal"))
    c.must(rc == 0, f"redeploy before broken poke rc={rc}: {ev(out, err)}")
    entry = cat(c, f"/var/lib/guarden/edge/basicauth/{SHOP}.htpasswd").strip()
    kept_ok = entry == f"{SHOP}:{sha1_entry('s4-rotated-pw')}"
    c.check("redeploy keeps rotated basicauth login (blob and htpasswd)",
            decrypt(c, SHOP) == "s4-rotated-pw" and kept_ok,
            f"blob_rotated={decrypt(c, SHOP) == 's4-rotated-pw'} entry_matches={kept_ok}")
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

    def fw_hashes():
        text = kit.hashed(c, "find /etc/guarden/firewall -type f -print0 | sort -z "
                             "| xargs -0 sha256sum")
        return dict(re.findall(r"^(\S+) .*/firewall/(.+)$", text, re.M))

    fw_before = fw_hashes()
    c.must(fw_before, "firewall tree hash empty before garbage manifest")
    manifest_path = f"{HOME}{SHOP}/home/.guarden/service.yml"
    manifest_before = cat(c, manifest_path)
    plant_rc, plant_out, plant_err = c.vm.run(
        ["runuser", "-u", SHOP, "--", "tee", manifest_path], input="garbage: [\n",
        timeout=60)
    c.must(plant_rc == 0
           and cat(c, manifest_path).strip() == "garbage: [",
           f"plant garbage manifest rc={plant_rc}: {ev(plant_out, plant_err)}")
    rc, out, err = c.vm.run(["weedr", "firewall", "sync"], timeout=300)
    fw_after = fw_hashes()
    c.must(fw_after, "firewall tree hash empty after garbage manifest")
    changed = [k for k, v in fw_before.items() if fw_after.get(k) != v]
    other_bad = [k for k in changed if k.startswith("services/")
                 and k != f"services/{SHOP}.conf"]
    shop_uid = c.vm.run(["id", "-u", SHOP], timeout=30)[1].strip()
    edge_uid = c.vm.run(["id", "-u", EDGE], timeout=30)[1].strip()
    shop_pub = pubs(c, SHOP)["web"]
    shop_firewall = cat(c, f"/etc/guarden/firewall/services/{SHOP}.conf")
    own_kept = (f"uid-owner {shop_uid} daddr 127.0.0.1 proto tcp dport {shop_pub} "
                f"jump ACCEPT" in shop_firewall)
    edge_gone = (f"uid-owner {edge_uid} daddr 127.0.0.1 proto tcp dport {shop_pub}"
                 not in shop_firewall)
    main_conf = cat(c, conf)
    jumps = [ln for ln in main_conf.splitlines() if "jump" in ln]
    c.check("garbage home manifest (service user): firewall sync rc=0, other services "
            "unchanged, own accept kept and edge accept gone, deny still last",
            rc == 0 and not other_bad and own_kept and edge_gone and jumps
            and "DROP" in jumps[-1],
            f"rc={rc} changed={changed} own_kept={own_kept} edge_gone={edge_gone} "
            f"{ev(out, err)}")
    restore_rc, restore_out, restore_err = c.vm.run(
        ["runuser", "-u", SHOP, "--", "tee", manifest_path], input=manifest_before,
        timeout=60)
    c.must(restore_rc == 0 and cat(c, manifest_path) == manifest_before,
           f"restore manifest rc={restore_rc}: {ev(restore_out, restore_err)}")
    reg_path = f"/var/lib/guarden/registry/{TUN}.toml"
    reg_before = cat(c, reg_path)
    fw_before = fw_hashes()
    R(c, f"printf 'uid = [\\n' > {reg_path}", "garbage registry record", timeout=60)
    rc, out, err = c.vm.run(["weedr", "firewall", "sync"], timeout=300)
    c.check("garbage registry record: firewall sync rc=1, installed files byte-identical",
            rc == 1 and fw_hashes() == fw_before, f"rc={rc} {ev(out, err)}")
    reg_rc, reg_out, reg_err = c.vm.run(f"cat > {reg_path}", input=reg_before, timeout=60)
    c.must(reg_rc == 0 and cat(c, reg_path) == reg_before,
           f"restore registry rc={reg_rc}: {ev(reg_out, reg_err)}")
    R(c, ["weedr", "firewall", "sync"], "firewall sync after registry restore", timeout=300)


def reboot(c):
    before = kit.boot_id(c)
    c.vm.run("nohup systemctl reboot >/dev/null 2>&1 & echo rebooting", timeout=30)
    kit.wait_new_boot(c, before)
    c.must(c.wait_for(lambda: kit.ssh_hose(c, "check")[0] == 0, timeout=180),
           "ssh hose check never worked after reboot")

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
    c.check("after reboot: http redirect via DNAT answers from client", bool(ok1),
            f"curl={seen_http}")
    ok2 = c.wait_for(tcp_ok, timeout=120)
    c.check("after reboot: tcp slot dial answers from client", bool(ok2),
            f"curl={seen_tcp}")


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
    ("4.9 renamed route host", renamed_route),
    ("4.10 broken manifest never installed", broken),
    ("4.11 reboot keeps forwarding and ssh", reboot),
]
