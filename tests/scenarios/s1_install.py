import json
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
DROPPED = "s1-dropped-by-the-next-release.j2"
OLDER = "S1_OLDER_RELEASE = 1"
DB = "t1-production"
SWAP = "/var/lib/guarden/swap"
REPO = Path(__file__).resolve().parents[2]
HOME_UNIT = "/var/lib/guarden/services/{svc}/home/.config/containers/systemd/web.container"
MODULES = ("gate-traefik", "homepage", "cloudflared", "auth-authelia",
           "hermes", "jellyfin", "oxicloud", "vaultwarden")
SERVICES = ("traefik-production", "homepage-production", "cloudflared-production",
            "authelia-production", "hermes-production", "jellyfin-production",
            "oxicloud-production", "vaultwarden-production")


def install_package(c, version, change="true"):
    release = "/root/release"
    rc, out, err = c.vm.run(
        f"rm -rf {release} && cp -a /home/ubuntu/guarden {release} && cd {release} && "
        f"rm -rf dist && {change} && env -u PYTHONPATH -u GUARDEN_ROOT -u GUARDEN_PREFIX "
        f"GUARDEN_VERSION={version} packaging/build-deb.sh", timeout=300)
    c.must(rc == 0, f"build package {version} rc={rc}: {ev(out, err)}")
    R(c, f"cd {release}/dist && sha256sum --check *.deb.sha256",
      f"package {version} matches the checksum beside it", timeout=60)
    rc, out, err = c.vm.run("DEBIAN_FRONTEND=noninteractive apt-get install -y "
                            "-o DPkg::Lock::Timeout=300 "
                            f"{release}/dist/*.deb", timeout=600)
    c.must(rc == 0, f"apt installs package {version} rc={rc}: {ev(out, err)}")


def installed_soil(c, *args):
    rc, out, err = c.vm.run(["env", "-u", "PYTHONPATH", "-u", "GUARDEN_ROOT", "soil", *args],
                            timeout=1200)
    c.must(rc == 0, f"packaged soil {' '.join(args)} rc={rc}: {ev(out, err)}")


def check_swap_volume(c, when):
    rc, out, err = c.vm.run(
        f"swapon --show=NAME --noheadings | grep -v zram; "
        f"btrfs subvolume show {SWAP} >/dev/null && btrfs property get {SWAP} compression; "
        f"lsattr {SWAP}/swapfile", timeout=60)
    lines = out.splitlines()
    c.check(f"{when}: the only swapfile is on its own uncompressed btrfs subvolume",
            rc == 0 and lines[:2] == [f"{SWAP}/swapfile", "compression=none"]
            and "C" in lines[-1].split()[0], ev(out, err))
    rc, out, err = c.vm.run(["snapper", "-c", "root", "create", "-c", "number",
                             "-d", f"s1 {when}"], timeout=120)
    c.check(f"{when}: root is snapshotted while swap is active", rc == 0, ev(out, err))


def install(c):
    write_host_config(c, TOML1)
    install_package(c, "9.0.0-alpha.1", f"touch src/guarden/templates/{DROPPED} && "
                                        f"echo '{OLDER}' >> src/guarden/soil.py")
    for phase in ALL_PHASES:
        installed_soil(c, phase, "--apply")
    rc, out, err = c.vm.run(["systemctl", "is-active", "guarden-pins.path"], timeout=60)
    c.check("the watch for pins runs before any reboot", out.strip() == "active", ev(out, err))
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
    rc, out, err = c.vm.run(
        "ip -4 route show default; sysctl -n fs.protected_hardlinks "
        "net.ipv4.conf.all.route_localnet", timeout=60)
    route = re.search(r"default .* dev (\S+)", out)
    iface = route.group(1) if route else ""
    rc2, out2, err2 = c.vm.run(
        ["sysctl", "-n", f"net.ipv4.conf.{iface}.route_localnet"], timeout=60)
    persisted = cat(c, "/etc/sysctl.d/90-guarden.conf")
    c.check("fs.protected_hardlinks=1, route_localnet=1 on ingress interface only, 0 on all",
            rc == 0 and iface and out.split()[-2:] == ["1", "0"]
            and out2.strip() == "1"
            and f"net.ipv4.conf.{iface}.route_localnet = 1" in persisted
            and "fs.protected_hardlinks = 1" in persisted
            and "conf.all.route_localnet" not in persisted,
            f"iface={iface} tail={out.split()[-2:]} {ev(out2, err2, err, persisted)}")
    rc, out, err = c.vm.run(["swapon", "--show", "--bytes"], timeout=60)
    swap_match = re.search(r"^/\S+\s+file\s+(\d+)", out, re.M)
    c.check("swapfile active capped at 1GiB by config",
            rc == 0 and swap_match and int(swap_match.group(1)) <= 1073741824 + 1048576,
            f"rc={rc} {ev(out, err)}")
    check_swap_volume(c, "installed")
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


def upgrade_package(c):
    lib = "/usr/lib/guarden"
    R(c, f"test -e {lib}/templates/{DROPPED} && grep -qxF '{OLDER}' {lib}/lib/guarden/soil.py "
         f"&& grep -qxF '{OLDER}' {lib}/bin/soil", "the host runs the older package", timeout=30)
    install_package(c, "9.0.0")
    installed_soil(c, "install", "--apply")
    installed_soil(c, "--check")
    R(c, f"test ! -e {lib}/templates/{DROPPED} && ! grep -rqxF '{OLDER}' {lib}/lib {lib}/bin",
      "the newer package replaced the older one's files", timeout=30)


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
    R(c, "systemd-run --quiet --collect --unit=hose-session -p User=hose -p PAMName=login "
         "sleep 600", "open a login session of hose", timeout=30)
    logged_in = c.wait_for(lambda: c.vm.run(
        ["loginctl", "show-user", "hose", "-p", "State", "--value"],
        timeout=30)[1].strip() not in ("", "lingering"), timeout=60, interval=1)
    c.must(logged_in, "hose has no open session after 60 s")
    rc, out, err = c.vm.run(["soil", "install", "--check"], timeout=600)
    c.check("the install check holds while hose is logged in", rc == 0, ev(out, err))
    R(c, "systemctl stop hose-session.service", "close the session of hose", timeout=60)


def drift(c):
    R(c, ["soil", "--check"], "check clean before tamper", timeout=600)
    zeros = "0" * 64
    tamper = ("mkdir -p /usr/local/src && cp -a /home/ubuntu/guarden /usr/local/src/guarden && "
              "echo 'MARKER_S1 = 1' >> /usr/local/src/guarden/src/guarden/soil.py && "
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
    config = "/etc/guarden/guarden.toml"
    R(c, f"echo '# the operator wrote this' >> {config}", "operator edits the config", timeout=60)
    for tamper in ("chmod 0644", "chown operator", "chgrp operator"):
        R(c, f"{tamper} {config}", f"config: {tamper}", timeout=60)
        rc, out, err = c.vm.run("env -u PYTHONPATH /usr/bin/soil install --check", timeout=600)
        c.check(f"install check reports guarden.toml after {tamper}, and nothing else",
                rc == 1 and (out + err).count("drift:") == 1
                and "guarden.toml is 0640 root:guarden" in out + err, f"rc={rc} {ev(out, err)}")
        R(c, "env -u PYTHONPATH /usr/bin/soil install --apply", f"apply after {tamper}",
          timeout=900)
    rc, out, err = c.vm.run(f"stat -c '%a %U:%G' {config}; tail -n 1 {config}", timeout=30)
    c.check("owner and mode of guarden.toml are back, the operator's edit is still there",
            out.splitlines() == ["640 root:guarden", "# the operator wrote this"], ev(out, err))
    R(c, "env -u PYTHONPATH /usr/bin/soil install --check",
      "the operator's edit of the config is not drift", timeout=600)
    R(c, "mv /etc/systemd/system/guarden-firewall.service /tmp/guarden-firewall.service.aside",
      "remove firewall unit", timeout=60)
    rc, out, err = c.vm.run(["soil", "firewall", "--check"], timeout=300)
    c.check("firewall check reports missing unit as drift",
            rc != 0 and "guarden-firewall" in out + err, f"rc={rc} {ev(out, err)}")
    R(c, ["soil", "firewall", "--apply"], "firewall apply repairs missing unit", timeout=300)
    c.check("firewall unit restored by apply",
            c.vm.run(["test", "-f", "/etc/systemd/system/guarden-firewall.service"],
                     timeout=30)[0] == 0, "")
    R(c, ["update-alternatives", "--set", "iptables", "/usr/sbin/iptables-nft"],
      "switch iptables alternative to nft", timeout=60)
    rc, out, err = c.vm.run(["soil", "firewall", "--check"], timeout=300)
    c.check("nft alternative reported as firewall drift rc=1 naming the legacy variant",
            rc == 1 and "iptables is the legacy variant" in out + err,
            f"rc={rc} {ev(out, err)}")
    R(c, ["soil", "firewall", "--apply"], "firewall apply restores legacy variant",
      timeout=300)
    rc, out, err = c.vm.run("iptables --version; iptables -S guarden-in; "
                            "iptables -S INPUT", timeout=60)
    input_lines = [ln for ln in out.splitlines() if ln.startswith("-A INPUT")]
    c.check("legacy restored: host iptables sees guarden-in, INPUT ends in DROP",
            rc == 0 and "legacy" in out and "-N guarden-in" in out and input_lines
            and "DROP" in input_lines[-1],
            f"rc={rc} last={input_lines[-1] if input_lines else ''!r} {ev(out, err)}")
    R(c, "sysctl -w net.ipv6.conf.all.disable_ipv6=0 "
         "net.ipv4.ip_unprivileged_port_start=0", "re-enable IPv6, drop port threshold",
      timeout=60)
    rc, out, err = c.vm.run(["soil", "sysctl", "--check"], timeout=300)
    c.check("sysctl check reports re-enabled IPv6 and changed port threshold rc=1",
            rc == 1 and "net.ipv6.conf.all.disable_ipv6 is 1" in out + err
            and "net.ipv4.ip_unprivileged_port_start is 1024" in out + err,
            f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "list"], timeout=120)
    c.check("service list warns on both host invariants",
            rc == 0 and "IPv6 has been re-enabled" in out + err
            and "ip_unprivileged_port_start is 0, not 1024" in out + err,
            f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["soil", "sysctl", "--apply"], timeout=300)
    c.must(rc == 0, f"sysctl apply repairs both invariants rc={rc}: {ev(out, err)}")
    rc, out, err = c.vm.run(
        "sysctl -n net.ipv6.conf.all.disable_ipv6 "
        "net.ipv4.ip_unprivileged_port_start", timeout=60)
    c.check("invariants repaired: IPv6 disabled, threshold 1024",
            rc == 0 and out.split() == ["1", "1024"], f"rc={rc} {ev(out, err)}")
    ssh_conf = "/etc/guarden/firewall/00-ssh.conf"

    def loaded():
        rc, text, err = c.vm.run(["iptables-legacy-save"], timeout=60)
        lines = [re.sub(r" \[\d+:\d+\]", "", ln) for ln in text.splitlines()
                 if not ln.startswith("#")]
        c.must(rc == 0 and lines, f"loaded ruleset unreadable rc={rc}: {ev(text, err)}")
        return "\n".join(lines)

    def loaded_diff():
        now = loaded()
        mine = set(now.splitlines())
        other = set(rules_before.splitlines())
        return "; ".join(sorted(mine ^ other)[:4])

    rules_before = loaded()
    R(c, f"sed -i '/dport 22 jump ACCEPT/i\\    proto tcp dport 80 jump DROP;' {ssh_conf}",
      "plant DROP above ssh accept", timeout=60)
    rc, out, err = c.vm.run(["soil", "firewall", "--apply"], timeout=300)
    c.check("DROP above accept in 00-ssh.conf: firewall apply rc=1, loaded ruleset unchanged",
            rc == 1 and loaded() == rules_before,
            f"rc={rc} diff={loaded_diff()} {ev(out, err)}")
    R(c, f"sed -i '/proto tcp dport 80 jump DROP;/d' {ssh_conf}; "
         f"chmod 0644 {ssh_conf}", "remove planted DROP, set wrong ssh file mode", timeout=60)
    rc, out, err = c.vm.run(["soil", "firewall", "--apply"], timeout=300)
    c.check("wrong mode on 00-ssh.conf: firewall apply rc=1, loaded ruleset unchanged",
            rc == 1 and loaded() == rules_before,
            f"rc={rc} diff={loaded_diff()} {ev(out, err)}")
    R(c, f"chmod 0600 {ssh_conf}; chown operator:operator {ssh_conf}",
      "restore mode, set wrong ssh file owner", timeout=60)
    rc, out, err = c.vm.run(["soil", "firewall", "--apply"], timeout=300)
    c.check("wrong owner on 00-ssh.conf: firewall apply rc=1, loaded ruleset unchanged",
            rc == 1 and loaded() == rules_before,
            f"rc={rc} diff={loaded_diff()} {ev(out, err)}")
    R(c, f"chown root:root {ssh_conf}; sed -i 's/proto tcp dport 22 jump/"
         f"proto tcp dport 2222 jump/' {ssh_conf}", "restore owner, edit ssh port to 2222",
      timeout=60)
    R(c, "env -u PYTHONPATH /usr/bin/soil install --apply",
      "soil install apply over edited ssh port", timeout=900)
    edited = kit.cat(c, ssh_conf)
    c.check("operator-edited ssh port survives soil install --apply",
            "proto tcp dport 2222 jump ACCEPT;" in edited
            and "proto tcp dport 22 jump" not in edited, ev(edited))
    R(c, f"sed -i 's/proto tcp dport 2222 jump/proto tcp dport 22 jump/' {ssh_conf}",
      "restore ssh port 22", timeout=60)
    R(c, ["soil", "firewall", "--apply"], "firewall apply with restored ssh accept",
      timeout=300)
    c.check("loaded ruleset restored after ssh accept repairs",
            loaded() == rules_before, loaded_diff())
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
    for mod in MODULES:
        R(c, ["weedr", "module", "add", mod], f"module add {mod}", timeout=600)
    cfg = cat(c, "/etc/guarden/guarden.toml")
    section = cfg.split("[modules]")[-1]
    match = re.search(r"enabled = \[(.*?)\]", section, re.S)
    enabled = re.findall(r'"([^"]+)"', match.group(1)) if match else []
    c.check("enabled list contains every module (none clobbered another)",
            all(m in enabled for m in MODULES), f"enabled={enabled}")
    probe = "; ".join(
        f"id -u {s} >/dev/null && test -f /var/lib/guarden/registry/{s}.toml && echo ok-{s} "
        f"|| echo MISSING-{s}; "
        f"echo img-{s}=$(runuser -u {s} -- env HOME=/var/lib/guarden/services/{s}/home "
        f"XDG_RUNTIME_DIR=/run/user/$(id -u {s}) podman images -q 2>/dev/null | wc -l)"
        for s in SERVICES)
    rc, out, err = c.vm.run(probe, timeout=300)
    c.check("module service users+registries exist",
            rc == 0 and all(f"ok-{s}" in out for s in SERVICES), ev(out, err))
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
    c.check("shipped template set present on host", rc == 0 and len(names) >= 10, ev(out, err))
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
    pubs_before = dict(re.findall(r"^(\w+) = (\d+)$",
                                  kit.cat(c, "/var/lib/guarden/registry/traefik-production.toml"),
                                  re.M))
    R(c, ["touch", "/etc/guarden/allow-gated-drop"], "allow gated drop for homepage removal",
      timeout=30)
    rc, out, err = c.vm.run(["weedr", "module", "remove", "homepage"], timeout=600)
    c.check("module remove homepage rc=0", rc == 0, f"rc={rc} {ev(out, err)}")
    gone_user = c.vm.run(["id", "homepage-production"], timeout=30)[0] != 0
    gone_reg = c.vm.run(["test", "!", "-e", "/var/lib/guarden/registry/homepage-production.toml"],
                        timeout=30)[0] == 0
    gone_dash = c.vm.run(["test", "!", "-e", "/var/lib/guarden/shared/dashboard"],
                         timeout=30)[0] == 0
    cfg = kit.cat(c, "/etc/guarden/guarden.toml")
    section = cfg.split("[modules]")[-1]
    match = re.search(r"enabled = \[(.*?)\]", section, re.S)
    enabled = re.findall(r'"([^"]+)"', match.group(1)) if match else []
    pubs_after = dict(re.findall(r"^(\w+) = (\d+)$",
                                 kit.cat(c, "/var/lib/guarden/registry/traefik-production.toml"),
                                 re.M))
    c.check("homepage user, registry and shared/dashboard gone; other modules and "
            "traefik publications intact",
            gone_user and gone_reg and gone_dash and "homepage" not in enabled
            and all(m in enabled for m in MODULES if m != "homepage")
            and pubs_after == pubs_before and bool(pubs_before),
            f"enabled={enabled} pubs_before={pubs_before} pubs_after={pubs_after}")
    R(c, ["rm", "-f", "/etc/guarden/allow-gated-drop"], "drop gated-drop marker", timeout=30)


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
    rc, out, err = c.vm.run(
        ["sudo", "-n", "-u", "guarden", "sudo", "-n", "/usr/lib/guarden/bin/weedr", "service",
         "create", "guidedfork", "--env", "staging", "--guided", "--start", "--tree", tree],
        input="", timeout=120)
    c.check("guarden may not create a service whose track forks another one's data",
            rc == 2 and "a fork is root's" in err
            and c.vm.run(["id", "guidedfork-staging"], timeout=30)[0] != 0,
            f"rc={rc} {ev(out, err)}")
    routed = "/tmp/routed-tree"
    R(c, f"cp -r {tree} {routed} && printf 'routes:\\n  - container: web\\n    port: 8080\\n"
         f"    host: routed.example.com\\n    auth: true\\n' >> {routed}/.guarden/service.yml",
      "tree with a route", timeout=30)
    rc, out, err = c.vm.run(
        ["weedr", "service", "create", "routed", "--env", "production", "--guided",
         "--tree", routed, "--plant", "ROUTED_KEY"], input="", timeout=600)
    c.check("a secret that cannot be read fails the create after the service is made",
            rc != 0 and "created routed-production" in out, f"rc={rc} {ev(out, err)}")
    c.check("the edge can resolve a service created from a tree",
            c.vm.run("grep -q AddHost=routed-production: /var/lib/guarden/services/"
                     "traefik-production/home/.config/containers/systemd/traefik.pod "
                     "/var/lib/guarden/services/traefik-production/home/.config/containers/"
                     "systemd/traefik.container", timeout=30)[0] == 0)
    dynamic = "/var/lib/guarden/edge/dynamic"
    c.check("the edge has the route of a service whose create failed later",
            c.vm.run(["test", "-f", f"{dynamic}/routed-production.yml"], timeout=30)[0] == 0)
    R(c, ["weedr", "expose", "set", "routed-production", "public"], "routed is public", timeout=300)
    R(c, ["weedr", "basicauth", "off", "routed-production"], "only authelia protects routed",
      timeout=300)
    marker = "/etc/guarden/edge/auth-provider"
    remove = ("touch /etc/guarden/allow-gated-drop && weedr module remove auth-authelia; "
              "rc=$?; rm -f /etc/guarden/allow-gated-drop; exit $rc")
    rc, out, err = c.vm.run(remove, timeout=600)
    c.check("a login service is not removed while it is a public route's only login",
            rc == 2 and "routed.example.com" in err
            and c.vm.run(["id", "authelia-production"], timeout=30)[0] == 0
            and c.vm.run(["test", "-f", marker], timeout=30)[0] == 0
            and c.vm.run(["grep", "-q", "guarden-forward-auth",
                          f"{dynamic}/routed-production.yml"], timeout=30)[0] == 0,
            f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "basicauth", "on", "routed-production"], "routed has a login of its own",
      timeout=300)
    R(c, remove, "module remove auth-authelia", timeout=600)
    c.check("no route is sent to a login service that was removed",
            c.vm.run(["test", "!", "-e", marker], timeout=30)[0] == 0
            and c.vm.run(["grep", "-rq", "guarden-forward-auth", dynamic], timeout=30)[0] == 1
            and c.vm.run(["grep", "-q", "routed-production-basicauth",
                          f"{dynamic}/routed-production.yml"], timeout=30)[0] == 0)
    rc, out, err = c.vm.run(
        ["weedr", "service", "create", "t2", "--env", "staging", "--template", "../x"],
        timeout=120)
    c.check("--template ../x refused rc=2, no user or registry created",
            rc == 2 and c.vm.run(["id", "t2-staging"], timeout=30)[0] != 0
            and c.vm.run(["test", "!", "-e", "/var/lib/guarden/registry/t2-staging.toml"],
                         timeout=30)[0] == 0,
            f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(
        ["weedr", "service", "create", "t1", "--env", "staging", "--template", "postgres"],
        timeout=600)
    record = kit.cat(c, "/var/lib/guarden/registry/t1-staging.toml") \
        if c.vm.run(["test", "-f", "/var/lib/guarden/registry/t1-staging.toml"],
                    timeout=30)[0] == 0 else ""
    units = c.vm.run("find /var/lib/guarden/services/t1-staging/home/.config/containers/"
                     "systemd -name '*.container' 2>/dev/null | wc -l", timeout=60)[1]
    c.check("create --template postgres: user, manual registry and unit created",
            rc == 0 and c.vm.run(["id", "t1-staging"], timeout=30)[0] == 0
            and 'source = "manual"' in record and units.strip().isdigit()
            and int(units.strip() or 0) >= 1,
            f"rc={rc} units={units.strip()} {ev(out, err, record)}")
    before = record
    rc, out, err = c.vm.run(
        ["weedr", "service", "create", "t1", "--env", "staging", "--template", "postgres"],
        timeout=120)
    after = kit.cat(c, "/var/lib/guarden/registry/t1-staging.toml")
    c.check("second create refused, record byte-identical",
            rc != 0 and "already has a registry entry" in out + err and after == before,
            f"rc={rc} {ev(out, err)}")


def readme_commands():
    text = (REPO / "examples/README.md").read_text()
    section = text[text.index("## Moving a template service to a manifest"):]
    return [block.replace("postgres-production", DB) for block in
            re.findall(r"```sh\n(.*?)```", section, re.S)]


def db_volumes(c):
    rc, out, err = c.vm.run(["weedr", "service", "list", "--json"], timeout=300)
    c.must(rc == 0, f"service list rc={rc}: {ev(out, err)}")
    entry = next(e for e in json.loads(out)["services"] if e["name"] == DB)
    return {(v["kind"], v["name"]) for v in entry["volumes"]}, "\n".join(entry["warnings"])


def sql(c, container, query):
    def asked():
        rc, out, err = kit.podman_as(c, DB, "exec", container, "psql", "-U", "postgres",
                                     "-h", "127.0.0.1", "-Atc", query)
        seen[:] = [out.strip() if rc == 0 else f"rc={rc} {ev(out, err)}"]
        return rc == 0
    seen = ["never asked"]
    c.wait_for(asked, timeout=120)
    return seen[0]


def nightly(c):
    return c.vm.run(["weedr", "service", "snapshot", "--all"], timeout=600)


def template_to_manifest(c):
    home, record = f"/var/lib/guarden/services/{DB}/home", f"/var/lib/guarden/registry/{DB}.toml"
    unit = f"{home}/.config/containers/systemd/postgres.container"
    R(c, ["weedr", "service", "create", "t1", "--env", "production", "--template", "postgres"],
      "a production database from the template", timeout=600)
    R(c, ["weedr", "secret", "set", DB, "POSTGRES_PASSWORD"], "plant its password",
      input="s1-db-password\n", timeout=120)
    rc, out, err = kit.podman_as(c, DB, "pull", "-q", kit.image_ref(c, DB, "postgres"))
    c.must(rc == 0, f"pull rc={rc}: {ev(out, err)}")
    R(c, f"systemctl --user --machine {DB}@ daemon-reload && "
         f"systemctl --user --machine {DB}@ start postgres.service",
      "its own user manager starts the template unit, as at boot", timeout=300)
    wrote = sql(c, "systemd-postgres", "CREATE TABLE kept (word text)")
    wrote += sql(c, "systemd-postgres", "INSERT INTO kept VALUES ('before')")
    c.must(wrote == "CREATE TABLEINSERT 0 1", f"no row written: {wrote}")

    held, _ = db_volumes(c)
    text = c.vm.run(["weedr", "service", "list"], timeout=300)[1]
    c.check("service list names the podman volume that no snapshot covers",
            held == {("podman", "postgres-data")}
            and "podman 'postgres-data'  no snapshot covers it" in text, f"{held} {ev(text)}")
    rc, out, err = nightly(c)
    c.check("the nightly run fails for the gated database alone and snapshots the rest",
            rc == 1 and err.count("error:") == 1 and f"error: {DB}: the podman volume "
            "'postgres-data'" in err and "snapshotted guidedprobe-staging:data@" in out
            and "skipped the podman volume 'postgres-data' of t1-staging" in out,
            f"rc={rc} {ev(out, err)}")

    source = {
        ".guarden/service.yml": "project: t1\nunits: .guarden/quadlet/\nstate:\n  - data\n"
                                "ports:\n  - container: postgres\n    port: 5432\n",
        ".guarden/.env.schema": "# @defaultSensitive=true\n# ---\n# @required\n"
                                "POSTGRES_PASSWORD=\n",
        ".guarden/quadlet/postgres.container": cat(c, unit).replace("postgres-data:", "data:"),
    }
    bare = source[".guarden/service.yml"]
    source[".guarden/service.yml"] = bare + ("schema: .guarden/.env.schema\n"
                                             "env: [POSTGRES_PASSWORD]\n")

    def write(**changed):
        for name, content in {**source, **changed}.items():
            R(c, f"install -D -o {DB} -g {DB} -m 0600 /dev/stdin {home}/{name}", input=content)

    add = ["weedr", "service", "add", DB, "--from", DB]
    before = cat(c, record), cat(c, unit)
    refusals = {
        "drops a secret": (bare, "POSTGRES_PASSWORD"),
        "takes the podman volume's name": (
            source[".guarden/service.yml"].replace("- data", "- postgres-data"),
            "under another name"),
    }
    for what, (manifest, said) in refusals.items():
        write(**{".guarden/service.yml": manifest, ".guarden/quadlet/postgres.container":
                 cat(c, unit) if "- postgres-data" in manifest
                 else source[".guarden/quadlet/postgres.container"]})
        rc, out, err = c.vm.run(add, timeout=300)
        c.check(f"a manifest that {what} is refused before anything changes",
                rc == 2 and said in err and (cat(c, record), cat(c, unit)) == before,
                f"rc={rc} {ev(out, err)}")

    write()
    move, back = readme_commands()
    rc, out, err = c.vm.run(move, timeout=900)
    port = re.search(r"^postgres = (\d+)$", cat(c, record), re.M)
    c.check("the documented move says which port is closed and where the old data stays",
            rc == 0 and port and "5432 is closed; the manifest publishes the container postgres "
            f"at {port[1]}" in err
            and "the podman volume 'postgres-data'" in err, f"rc={rc} {ev(out, err)}")
    new = f"{DB}-postgres"
    c.check("the row survives the move", sql(c, new, "SELECT word FROM kept") == "before",
            sql(c, new, "SELECT word FROM kept"))
    held, warned = db_volumes(c)
    c.check("service list shows the state volume alone", held == {("state", "data")}
            and "mounts" not in warned, f"{held} {warned}")
    rc, out, err = nightly(c)
    taken = re.search(rf"snapshotted {DB}:data@(\d+)", out)
    c.check("the nightly run succeeds, with the data in the snapshot",
            rc == 0 and taken and c.vm.run(
                ["test", "-s", f"/var/lib/guarden/services/{DB}/state/data/.snapshots/"
                 f"{taken[1]}/snapshot/data/pgdata/PG_VERSION"], timeout=30)[0] == 0,
            f"rc={rc} {ev(out, err)}")

    sql(c, new, "INSERT INTO kept VALUES ('after')")
    R(c, back, "the documented way back", timeout=600)
    c.check("the old volume has the row from before the move and no other",
            sql(c, "systemd-postgres", "SELECT word FROM kept") == "before",
            sql(c, "systemd-postgres", "SELECT word FROM kept"))
    held, warned = db_volumes(c)
    rc, out, err = nightly(c)
    c.check("a state volume that no unit mounts is a failure and is not snapshotted",
            rc == 1 and "mounts the state volume data" in err and f"{DB}:data@" not in out
            and "snapshotted guidedprobe-staging:data@" in out
            and ("podman", "postgres-data") in held and "mounts the state volume data" in warned,
            f"rc={rc} {held} {warned} {ev(out, err)}")
    R(c, f"weedr service stop {DB} && {' '.join(add)} && weedr service start {DB}",
      "move forward again without the copy", timeout=900)
    rc, out, err = nightly(c)
    c.check("a second move mounts the state volume again, with what was written into it",
            sql(c, new, "SELECT word FROM kept") == "before\nafter"
            and rc == 0 and f"snapshotted {DB}:data@" in out, f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "service", "stop", DB], "stop the database", timeout=300)


def reboot(c):
    R(c, ["soil", "--check"], "soil --check clean before the reboot", timeout=600)
    before = hash_tree(c)
    boot_before = kit.boot_id(c)
    c.vm.run("nohup systemctl reboot >/dev/null 2>&1 & echo rebooting", timeout=30)
    kit.wait_new_boot(c, boot_before)
    R(c, ["soil", "--check"], "soil --check clean as soon as the machine answers", timeout=600)
    rc, out, err = c.vm.run("systemctl start guarden-share-reconcile.service; "
                            "systemctl show -P ConditionResult -P Result "
                            "guarden-share-reconcile.service", timeout=60)
    c.check("the share job is skipped on a host that shares nothing",
            sorted(out.split()) == ["no", "success"], ev(out, err))
    R(c, ["systemctl", "stop", "guarden-hosts.path"], "stop a unit the boot started")
    rc, out, err = c.vm.run(["soil", "install", "--check"], timeout=600)
    c.check("a unit that does not run after the boot is reported",
            rc == 1 and (out + err).count("drift:") == 1
            and "the hosts fence sync path unit is running" in out + err, f"rc={rc} {ev(out, err)}")
    R(c, ["systemctl", "start", "guarden-hosts.path"], "start it again")
    c.must(c.vm.wait_ready(deadline=600), "VM never came back after reboot")

    def probe():
        return ssh_hose(c, "check")[0] == 0
    c.must(c.wait_for(probe, timeout=180), "ssh hose check never worked after reboot")
    after = hash_tree(c)
    changed = [ln for ln in set(after.splitlines()) - set(before.splitlines())][:5]
    c.check("installed tree content unchanged across reboot", before == after,
            "\n".join(changed))
    for unit in ("guarden-firewall.service", "guarden-hosts.path", "guarden-pins.path",
                 "guarden-snapshot.timer", "guarden-pin-sync.timer"):
        rc, out, err = c.vm.run(["systemctl", "is-active", unit], timeout=60)
        c.check(f"{unit} active after boot", rc == 0 and out.strip() == "active", ev(out, err))
    rc, out, err = c.vm.run("swapon --show; test -e /dev/zram0 && echo zram-present; "
                            "test -d /run/guarden/locks && echo locks-present", timeout=120)
    c.check("swap, zram and /run/guarden/locks back after boot",
            "zram-present" in out and "locks-present" in out and "swap" in out.lower(),
            ev(out, err))
    check_swap_volume(c, "rebooted")


STEPS = [
    ("1.1 the release package installs the shipped config", install),
    ("1.2 a newer release package upgrades the host", upgrade_package),
    ("1.3 second install changes nothing", second_install),
    ("1.4 drift reported and repaired", drift),
    ("1.5 swap and zram", swap_zram),
    ("1.6 modules and templates", modules_templates),
    ("1.7 guided create over pty", guided),
    ("1.8 a template's data moves into a state volume", template_to_manifest),
    ("1.9 reboot converges", reboot),
]
