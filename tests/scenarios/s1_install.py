import re
from pathlib import Path

import kit
from kit import HOST_TOML

R, cat, ev = kit.R, kit.cat, kit.ev
soil_phases, write_host_config = kit.soil_phases, kit.write_host_config
grant_project, operator_sshd, ssh_hose = kit.grant_project, kit.operator_sshd, kit.ssh_hose

ALL_PHASES = ("packages", "storage", "sysctl", "install", "firewall", "units")
TOML1 = HOST_TOML.replace("enabled = []", 'enabled = ["gate-traefik", "homepage"]')
TOML1 = TOML1.replace('alias = ""', 'alias = ""\ntunnel_domain = "tunnel.example.com"')
TOML1 += "[swap]\nmax_gib = 1\n"
REPO = Path(__file__).resolve().parents[2]
HOME_UNIT = "/var/lib/guarden/services/{svc}/home/.config/containers/systemd/web.container"
MODULES = ("gate-traefik", "homepage", "cloudflared", "auth-authelia",
           "hermes", "jellyfin", "oxicloud", "vaultwarden")
SERVICES = ("traefik-production", "homepage-production", "cloudflared-production",
            "authelia-production", "hermes-production", "jellyfin-production",
            "oxicloud-production", "vaultwarden-production")


def install(c):
    write_host_config(c, TOML1)
    soil_phases(c, ALL_PHASES)
    grant_project(c)
    operator_sshd(c)
    rc, out, err = c.vm.run("id guarden; id hose; echo groups: $(id -nG hose); "
                            "id shop-staging 2>&1", timeout=60)
    groups = re.search(r"groups: (.*)", out)
    c.check("guarden+hose exist, hose not in guarden group, no service user yet",
            rc != 0 and "guarden" in out and "hose" in out and groups
            and "guarden" not in groups.group(1).split(), ev(out, err))
    for prog in ("soil", "weedr", "loom", "roots", "twig", "furrow", "hose", "stakes"):
        c.check(f"{prog} runnable by name", c.vm.run([prog, "--help"], timeout=60)[0] == 0, "")
    cfg = cat(c, "/etc/guarden/guarden.toml")
    c.check("alias derived, lanes=1, three tracks",
            'alias = "10.0.2.2"' in cfg and "lanes = 1" in cfg
            and cfg.count("[[environments]]") == 3, ev(cfg))
    rc, out, err = c.vm.run(
        "cat /proc/sys/net/ipv4/ip_unprivileged_port_start "
        "/proc/sys/net/ipv6/conf/all/disable_ipv6", timeout=60)
    c.check("ip_unprivileged_port_start is exactly 1024, IPv6 disabled reads 1",
            rc == 0 and out.split() == ["1024", "1"], f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["swapon", "--show", "--bytes"], timeout=60)
    swap_match = re.search(r"^/\S+\s+file\s+(\d+)", out, re.M)
    c.check("swapfile active capped at 1GiB by config",
            rc == 0 and swap_match and int(swap_match.group(1)) <= 1073741824 + 1048576,
            f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["test", "!", "-e", "/dev/zram0"], timeout=30)
    c.check("no zram device (absent [zram] knob installs nothing)", rc == 0, f"rc={rc} {ev(err)}")
    for pkg in ("systemd-zram-generator", "ufw"):
        rc, out, err = c.vm.run(["dpkg-query", "-W", "-f=${db:Status-Status}", pkg], timeout=30)
        c.check(f"{pkg} not installed", not (rc == 0 and out.strip() == "installed"),
                f"rc={rc} status={out.strip()!r} {ev(err)}")
    rc, out, err = c.vm.run("iptables-legacy-save 2>/dev/null || iptables-save", timeout=60)
    ssh_ok = "guarden-ssh" in out and "--dport 22" in out and "-j guarden-ssh" in out
    c.check("ferm ssh chain jumps first with dport 22 accept, no masquerade anywhere",
            rc == 0 and ssh_ok and "MASQUERADE" not in out,
            ev("\n".join(ln for ln in out.splitlines() if "ssh" in ln or "MASQUERADE" in ln)))


def hash_tree(c):
    return kit.hashed(c, "find /usr/lib/guarden /etc/guarden -type f -print0 | sort -z "
                         "| xargs -0 sha256sum")


def second_install(c):
    before = hash_tree(c)
    rc, out, err = c.vm.run(["soil", "install", "--apply"], timeout=600)
    after = hash_tree(c)
    changed = [ln for ln in set(after.splitlines()) - set(before.splitlines())][:5]
    c.check("second soil install --apply rc=0", rc == 0, ev(out, err))
    c.check("second install changes no installed file content", before == after,
            "\n".join(changed))


def drift(c):
    R(c, ["soil", "--check"], "check clean before tamper", timeout=600)
    zeros = "0" * 64
    tamper = ("mkdir -p /usr/local/src && cp -a /home/ubuntu/guarden /usr/local/src/guarden && "
              "printf '\\nMARKER_S1 = 1\\n' >> /usr/local/src/guarden/src/guarden/soil.py && "
              f"sed -i 's/^binary_sha256 = .*/binary_sha256 = \"{zeros}\"/' "
              "/etc/guarden/podlet.release && chmod 0644 /etc/guarden/guarden.toml")
    R(c, tamper, "tamper: checkout soil byte, podlet pin, config mode", timeout=120)
    rc, out, err = c.vm.run(["soil", "packages", "--check"], timeout=600)
    c.check("packages check reports corrupt podlet pin",
            rc != 0 and "podlet" in (out + err).lower(), f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run("env -u PYTHONPATH /usr/bin/soil install --check", timeout=600)
    c.check("install check reports programs-not-installed drift (soil.py byte)",
            rc != 0 and "programs are installed" in (out + err).lower(),
            f"rc={rc} {ev(out, err)}")
    R(c, "sed -i '/MARKER_S1/d' /usr/local/src/guarden/src/guarden/soil.py; "
         "rm -f /etc/guarden/podlet.release", "unmark checkout, drop corrupt pin", timeout=60)
    R(c, "env -u PYTHONPATH /usr/bin/soil install --apply", "apply repairs programs+podlet",
      timeout=900)
    R(c, ["chmod", "0644", "/etc/guarden/guarden.toml"], "re-tamper config mode only", timeout=60)
    mode = c.vm.run(["stat", "-c", "%a", "/etc/guarden/guarden.toml"], timeout=30)[1].strip()
    rc, out, err = c.vm.run("env -u PYTHONPATH /usr/bin/soil install --check", timeout=600)
    symptom = rc == 0 and mode == "644"
    c.check("install check reports guarden.toml mode drift",
            rc != 0 and "guarden.toml" in (out + err).lower(),
            f"rc={rc} mode={mode} {ev(out, err)}",
            defect="#new: soil --check does not report guarden.toml mode drift "
                   "(config is seed-only; 0644 passes clean)" if symptom else None)
    R(c, "mv /etc/systemd/system/guarden-firewall.service /tmp/guarden-firewall.service.aside",
      "remove firewall unit", timeout=60)
    rc, out, err = c.vm.run(["soil", "firewall", "--check"], timeout=300)
    c.check("firewall check reports missing unit as drift",
            rc != 0 and "guarden-firewall" in out + err, f"rc={rc} {ev(out, err)}")
    R(c, ["soil", "firewall", "--apply"], "firewall apply repairs missing unit", timeout=300)
    c.check("firewall unit restored by apply",
            c.vm.run(["test", "-f", "/etc/systemd/system/guarden-firewall.service"],
                     timeout=30)[0] == 0, "")
    R(c, "mv /etc/guarden/firewall/00-ssh.conf /tmp/00-ssh.conf.aside", "remove ssh accept file",
      timeout=60)
    rc, out, err = c.vm.run(["soil", "firewall", "--apply"], timeout=300)
    c.check("firewall refuses ruleset without structural ssh accept",
            rc == 1 and "ssh" in (out + err).lower(), f"rc={rc} {ev(out, err)}")
    rc, out, err = ssh_hose(c, "check")
    c.check("ssh still reachable while ssh accept file is absent (old ruleset loaded)",
            rc == 0, ev(out, err))
    R(c, "mv /tmp/00-ssh.conf.aside /etc/guarden/firewall/00-ssh.conf; "
         "sed -i '/MARKER_S1/d' /usr/local/src/guarden/src/guarden/soil.py; "
         "rm -f /etc/guarden/podlet.release", "restore ssh file, unmark checkout, drop pin",
      timeout=60)
    R(c, "env -u PYTHONPATH /usr/bin/soil install --apply", "re-apply repairs all drift",
      timeout=900)
    rc, out, err = ssh_hose(c, "check")
    c.check("ssh reachable after repair", rc == 0, ev(out, err))
    R(c, ["soil", "--check"], "check clean after repair", timeout=600)


def swap_zram(c):
    R(c, "cat >> /etc/guarden/guarden.toml <<'EOF'\n[zram]\n"
         "algorithm = \"zstd\"\nlevel = 6\nsize_percent = 50\nEOF", "add zram knobs",
      timeout=60)
    soil_phases(c, ("packages", "sysctl", "install"))
    rc, out, err = c.vm.run(
        "swapon --show --bytes; grep -E 'swap' /etc/fstab; "
        "cat /sys/block/zram0/comp_algorithm 2>&1; sysctl -n vm.swappiness", timeout=120)
    swap_match = re.search(r"^/\S+\s+file\s+(\d+)", out, re.M)
    size_ok = bool(swap_match) and int(swap_match.group(1)) <= 1073741824 + 1048576
    c.check("swapfile active at capped size with fstab line",
            rc == 0 and size_ok and "swap" in out, ev(out, err))
    c.check("zram0 zstd active, swappiness 180 as configured for zram hosts",
            "[zstd]" in out and out.rstrip().endswith("180"), ev(out, err))
    R(c, "sed -i 's/^size_percent = 50/size_percent = 200/' /etc/guarden/guarden.toml",
      "set bad size_percent", timeout=60)
    rc, out, err = c.vm.run(["soil", "sysctl", "--apply"], timeout=300)
    c.check("bad size_percent refused naming the key", rc == 2 and "size_percent" in out + err,
            f"rc={rc} {ev(out, err)}")
    algo = c.vm.run(["cat", "/sys/block/zram0/comp_algorithm"], timeout=30)[1]
    c.check("device unchanged by refused knob", "[zstd]" in algo, ev(algo))
    R(c, "sed -i 's/^size_percent = 200/size_percent = 50/' /etc/guarden/guarden.toml && "
         "soil sysctl --apply", "restore good knob and converge", timeout=300)


def modules_templates(c):
    broken_mods = {"oxicloud": "oxicloud-data", "vaultwarden": "vaultwarden-data"}
    for mod in MODULES:
        if mod in broken_mods:
            rc, out, err = c.vm.run(["weedr", "module", "add", mod], timeout=600)
            symptom = rc != 0 and broken_mods[mod] in out + err and "neither" in out + err
            c.check(f"module add {mod}", rc == 0, f"rc={rc} {ev(out, err)}",
                    defect=f"{mod} module cannot be added: its unit mounts {broken_mods[mod]} "
                           "which its shipped manifest declares in neither state nor bulk"
                    if symptom else None)
            continue
        R(c, ["weedr", "module", "add", mod], f"module add {mod}", timeout=600)
    cfg = cat(c, "/etc/guarden/guarden.toml")
    section = cfg.split("[modules]")[-1]
    match = re.search(r"enabled = \[(.*?)\]", section, re.S)
    enabled = re.findall(r'"([^"]+)"', match.group(1)) if match else []
    core = [m for m in MODULES if m not in broken_mods]
    c.check("enabled list composes all working modules (none clobbered another)",
            all(m in enabled for m in core), f"enabled={enabled}")
    probe = "; ".join(
        f"id -u {s} >/dev/null && test -f /var/lib/guarden/registry/{s}.toml && echo ok-{s} "
        f"|| echo MISSING-{s}; "
        f"echo img-{s}=$(runuser -u {s} -- env HOME=/var/lib/guarden/services/{s}/home "
        f"XDG_RUNTIME_DIR=/run/user/$(id -u {s}) podman images -q 2>/dev/null | wc -l)"
        for s in SERVICES)
    rc, out, err = c.vm.run(probe, timeout=300)
    required = [s for s in SERVICES if not s.startswith(("oxicloud", "vaultwarden"))]
    c.check("module service users+registries exist (broken two per defects above)",
            rc == 0 and all(f"ok-{s}" in out for s in required), ev(out, err))
    c.check("no module image pulled at add time",
            rc == 0 and all(f"img-{s}=0" in out for s in SERVICES), ev(out, err))
    R(c, ["soil", "firewall", "--apply"], "firewall apply after modules", timeout=300)
    reg = cat(c, "/var/lib/guarden/registry/traefik-production.toml")
    pubs = dict(re.findall(r"^(\w+) = (\d+)$", reg, re.M))
    route = c.vm.run("ip -4 route show default", timeout=30)[1]
    iface = route.split("dev ")[1].split()[0] if "dev " in route else "?"
    conf = cat(c, "/etc/guarden/firewall/20-ingress-nat.conf")
    want = [f"dport 80 DNAT to 127.0.0.1:{pubs.get('web')}",
            f"dport 443 DNAT to 127.0.0.1:{pubs.get('websecure')}"]
    c.check("three ingress DNATs to edge publications, no masquerade",
            iface in conf and all(w in conf for w in want)
            and conf.count("DNAT") >= 3 and "MASQUERADE" not in conf,
            ev(conf, str(pubs), iface))
    rc, out, err = c.vm.run(["ls", "-1", "/usr/lib/guarden/templates/services"], timeout=60)
    names = out.split()
    c.check("shipped template set present on host", rc == 0 and len(names) >= 11, ev(out, err))
    for name in names:
        tdir = REPO / "src/guarden/templates/services" / name
        text = "\n".join(p.read_text() for p in sorted(tdir.rglob("*.container")))
        volumes = {v for v in re.findall(r"^Volume=([^:\s]+)", text, re.M)
                   if not v.startswith(("/", ".", "$", "%"))}
        manifest = f"project: {name}\nunits: .guarden/quadlet/\n"
        if volumes:
            manifest += "state:\n" + "".join(f"  - {v}\n" for v in sorted(volumes))
        c.vm.run("rm -rf /tmp/tplcheck; mkdir -p /tmp/tplcheck/.guarden/quadlet; "
                 f"cp -r /usr/lib/guarden/templates/services/{name}/. "
                 "/tmp/tplcheck/.guarden/quadlet/; cat > /tmp/tplcheck/.guarden/service.yml",
                 input=manifest, timeout=120)
        rc, out, err = c.vm.run(["loom", "check", "/tmp/tplcheck"], timeout=180)
        c.check(f"template {name} renders (loom check, volumes {sorted(volumes)})",
                rc == 0, ev(out, err))


def guided(c):
    tree = "/tmp/guided-tree"
    rc, out, err = c.vm.run(
        ["weedr", "service", "create", "guidedprobe", "--env", "staging", "--guided",
         "--tree", tree], input="", timeout=120)
    c.check("guided create refuses non-terminal before writing",
            rc == 1 and "terminal" in out + err
            and c.vm.run(["test", "!", "-e", tree + "/.guarden/service.yml"], timeout=30)[0] == 0,
            f"rc={rc} {ev(out, err)}")
    answers = ("docker.io/library/postgres\n17-alpine\ndb\nweb:8080\nnone\n"
               "data:state\nnone\nnone\nnone\nn\n")
    rc, out, err = c.vm.run(
        ["script", "-qec",
         f"weedr service create guidedprobe --env staging --guided --tree {tree}", "/dev/null"],
        input=answers, timeout=600)
    c.check("guided create over pty rc=0", rc == 0, ev(out, err))
    manifest = cat(c, tree + "/.guarden/service.yml")
    user = c.vm.run(["id", "-u", "guidedprobe-staging"], timeout=30)
    unit = HOME_UNIT.format(svc="guidedprobe-staging")
    owner = c.vm.run(["stat", "-c", "%U", unit], timeout=30)
    c.check("guided tree+manifest+unit service-owned, registry+user exist",
            "provides:" in manifest and "- db" in manifest and "port: 8080" in manifest
            and user[0] == 0 and owner[0] == 0
            and owner[1].strip() == "guidedprobe-staging"
            and c.vm.run(["test", "-f", "/var/lib/guarden/registry/guidedprobe-staging.toml"],
                         timeout=30)[0] == 0,
            ev(manifest, owner[1], user[1], owner[2], user[2]))


def reboot(c):
    before = hash_tree(c)
    boot_before = kit.boot_id(c)
    c.vm.run("nohup systemctl reboot >/dev/null 2>&1 & echo rebooting", timeout=30)
    kit.wait_new_boot(c, boot_before)
    c.must(c.vm.wait_ready(deadline=600), "VM never came back after reboot")

    def probe():
        return ssh_hose(c, "check")[0] == 0
    c.must(c.wait_for(probe, timeout=180), "ssh hose check never worked after reboot")
    after = hash_tree(c)
    changed = [ln for ln in set(after.splitlines()) - set(before.splitlines())][:5]
    c.check("installed tree content unchanged across reboot", before == after,
            "\n".join(changed))
    for unit in ("guarden-firewall.service", "guarden-creds.path", "guarden-hosts.path",
                 "guarden-snapshot.timer", "guarden-pin-sync.timer"):
        rc, out, err = c.vm.run(["systemctl", "is-active", unit], timeout=60)
        c.check(f"{unit} active after boot", rc == 0 and out.strip() == "active", ev(out, err))
    rc, out, err = c.vm.run("swapon --show; test -e /dev/zram0 && echo zram-present; "
                            "test -d /run/guarden/locks && echo locks-present", timeout=120)
    c.check("swap, zram and /run/guarden/locks back after boot",
            "zram-present" in out and "locks-present" in out and "swap" in out.lower(),
            ev(out, err))


STEPS = [
    ("1.1 soil install shipped config", install),
    ("1.2 second install changes nothing", second_install),
    ("1.3 drift reported and repaired", drift),
    ("1.4 swap and zram", swap_zram),
    ("1.5 modules and templates", modules_templates),
    ("1.6 guided create over pty", guided),
    ("1.7 reboot converges", reboot),
]
