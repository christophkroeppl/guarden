import io
import shlex
import tarfile

from kit import (
    R,
    cat,
    ev,
    forward_refusal,
    image_id,
    image_ref,
    info,
    local_run,
    make_tree,
    podman_as,
    poke,
    setup_host,
    ssh_hose,
    wait_body,
)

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


def candidate_tags(c):
    rc, out, err = podman_as(c, "shop-staging", "images", "--format", "{{.Repository}}:{{.Tag}}")
    c.must(rc == 0 and "shop-web" in out, f"podman images rc={rc}: {ev(out, err)}")
    runs = image_ref(c, "shop-staging")
    return [tag for tag in out.split()
            if ":candidate-" in tag or (":deploy-" in tag and tag != runs)]


def comp(service_extra="", volumes="      - data:/data\n", build_extra="", ports_line=""):
    compose = ("services:\n  web:\n    image: docker.io/library/nginx:alpine\n"
               "    volumes:\n" + volumes + service_extra + build_extra + ports_line)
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
    c.check("a deploy leaves no candidate tag", candidate_tags(c) == [], str(candidate_tags(c)))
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
        ("compose cap_add", comp("    cap_add: [SYS_ADMIN]\n"), 2, "cap_add"),
        ("compose mem_limit", comp("    mem_limit: 10m\n"), 2, "mem_limit"),
        ("compose privileged", comp("    privileged: true\n"), 2, "privileged"),
        ("compose pid host", comp("    pid: host\n"), 2, "pid"),
        ("compose templated ports", comp('    ports: ["127.0.0.1:${PORT:-19069}:8069"]\n'),
         2, "ports"),
        ("compose undeclared volume", comp(volumes="      - nosuchvol:/data2\n"), 2, "nosuchvol"),
        ("compose additional_contexts URL scheme",
         comp(build_extra='    build:\n      context: .\n'
                          '      additional_contexts: ["x=https://example.invalid/x"]\n'),
         2, "additional_contexts"),
        ("quadlet PodmanArgs", quad(unit_extra="PodmanArgs=--privileged\n"), 2, "PodmanArgs"),
        ("quadlet UserNS spelling", quad(unit_extra="UserNS=keep-id:uid=10001,gid=10001\n"),
         2, "UserNS"),
        ("quadlet Memory cap", quad(unit_extra="Memory=1G\n"), 2, "Memory"),
        ("quadlet host bind outside volumes",
         quad(unit_extra="Volume=/var/lib/postgresql/data:/data2\n"), 2,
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
        ("manifest firewall flush rule",
         quad(manifest_extra='firewall:\n  - name: flush\n    rule: "-F"\n'), 2, "flushes"),
        ("manifest firewall chain not rendered",
         quad(manifest_extra='firewall:\n  - name: badchain\n    chain: INPUT\n'
                             '    rule: "-p tcp --dport 8333 -j ACCEPT"\n'), 2, "INPUT"),
        ("build dockerfile traversal",
         quad(manifest_old="dockerfile: Containerfile",
              manifest_new="dockerfile: ../../etc/Dockerfile"), 2, "Dockerfile"),
        ("both compose and quadlet", {**quad(), "compose.yaml": "services: {}\n"},
         2, "compose"),
        ("manifest provides db with no state or bulk volume",
         {".guarden/service.yml": "project: shop\nunits: .guarden/quadlet/\n"
                                  "provides:\n  - db\n",
          ".guarden/quadlet/web.container":
              "[Container]\nImage=localhost/shop-web:latest\n"},
         2, "no volume"),
    ]
    for name, files, want_rc, word in rows:
        rc, out, err, _ = next_sha(c, "main", files)
        c.check(f"refusal: {name}", rc == want_rc and word in out + err,
                f"rc={rc} word={word!r} {ev(out, err)}")
    rc, out, err, _ = next_sha(c, "main", comp("    network_mode: host\n"))
    c.check("refusal: compose network_mode host",
            rc == 2 and "network_mode" in out + err, f"rc={rc} {ev(out, err)}")
    text = wait_body(c, "shop-staging", ["version=v1"], timeout=60)
    c.check("every refusal left the running version serving", "version=v1" in text, ev(text))
    rc, out, err = symlink_tar(c)
    c.check("refusal: symlink tar member (representative)", rc == 2 and "link" in out + err,
            f"rc={rc} {ev(out, err)}")


OWN_LINE = "# shop-exec: the operator's own line"
SSH_KEYS = "/etc/ssh/authorized_keys.d/shop-exec"
SSH_ENTRY = """ssh:
  - container: web
    user: shop-exec
    scope: exec
    key: SSH_ACCESS_KEY
"""
SSH_ARGV = ["ssh", "-i", "/root/s6-ssh-key", "-p", "22", "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", "-o", "BatchMode=yes", "shop-exec@127.0.0.1"]


def expose_ssh(c):
    pub = " ".join(cat(c, "/root/s6-ssh-key.pub").split()[:2])
    grant = ["--name", "shop-staging", "--container", "web", "--user", "shop-exec",
             "--scope", "exec"]
    R(c, ["weedr", "ssh", "enable", *grant], "ssh enable exec exposure", timeout=120)
    R(c, ["weedr", "ssh", "authorize", *grant, "--key", pub], "authorize the key", timeout=120)
    R(c, f"grep -qxF {shlex.quote(OWN_LINE)} {SSH_KEYS} || "
         f"printf '%s\\n' {shlex.quote(OWN_LINE)} >> {SSH_KEYS}", "the operator's own line",
      timeout=30)
    rule = c.vm.run(["grep", "-rl", "^shop-exec ", "/etc/sudoers.d"], timeout=30)[1].strip()
    c.must(rule, "no sudoers rule for shop-exec")
    S["ssh_rule"], S["ssh_helper"] = rule, cat(c, rule).split()[-1]


def ssh_login(c):
    rc, out, err = c.vm.run([*SSH_ARGV, "id", "-u"], timeout=60)
    return rc, out.strip(), ev(out, err)


def ssh_gone(c, when):
    config = "/etc/ssh/sshd_config.d/50-guarden-ssh.conf"
    helper, rule = S["ssh_helper"], S["ssh_rule"]
    rc, _, _ = c.vm.run(
        f"test ! -e {helper} && test ! -e {rule} && ! grep -q shop-exec {config}", timeout=30)
    c.check(f"{when} takes the helper, the sudoers rule, the key and the Match block, and leaves "
            "the operator's line", rc == 0 and cat(c, SSH_KEYS) == OWN_LINE + "\n",
            ev(c.vm.run(f"ls -l {helper} {rule}; cat {SSH_KEYS} {config}", timeout=30)[1]))
    rc, _, said = ssh_login(c)
    c.check(f"{when}: the key logs in no longer", rc == 255 and "Permission denied" in said,
            f"rc={rc} {said}")


def ssh_withdrawn_by_hand(c):
    """An operator can withdraw what is installed, whatever the manifest says by now."""
    manifest = HOME + "shop-staging/home/.guarden/service.yml"
    declared = cat(c, manifest)
    R(c, ["tee", manifest], "a manifest without the ssh entry",
      input=declared.replace(SSH_ENTRY, ""), timeout=30)
    c.vm.run(["weedr", "ssh", "disable", "--name", "shop-staging"], timeout=120)
    ssh_gone(c, "ssh disable")
    R(c, ["tee", manifest], "the manifest with the ssh entry", input=declared, timeout=30)
    expose_ssh(c)


def leftover_ssh(c):
    """What a guarden that removed the service without its ssh access left behind."""
    helper = "/usr/local/sbin/guarden-ssh-0123456789ab-dispatch"
    rule = "/etc/sudoers.d/guarden-ssh-0123456789ab"
    keys = "/etc/ssh/authorized_keys.d/ghost-exec"
    R(c, ["install", "-m", "0755", "/dev/stdin", helper], "the helper of a removed service",
      input="#!/bin/sh\ncmd=$1\nexec env -i PATH=/usr/bin runuser -u ghost-staging -- env "
            "PATH=/usr/bin XDG_RUNTIME_DIR=/run/user/4242 podman exec -i ghost-staging-web "
            "sh -c \"$cmd\"\n", timeout=30)
    R(c, ["install", "-m", "0440", "/dev/stdin", rule], "its sudoers rule",
      input=f"ghost-exec ALL=(root) NOPASSWD: {helper}\n", timeout=30)
    R(c, ["install", "-m", "0640", "/dev/stdin", keys], "its key",
      input=f'restrict,command="sudo -n {helper}" ssh-ed25519 AAAA\n', timeout=30)
    return helper, rule, keys


def abuse(c):
    rc_tt, out_tt, err_tt = ssh_hose(c, opts=("-tt",))
    rc_sftp, out_sftp, err_sftp = ssh_hose(c, "sftp", opts=("-s",))
    rc_id, out_id, err_id = ssh_hose(c, "id")
    rc_stdin, out_stdin, err_stdin = ssh_hose(c, input="echo SHELL-RAN\n")
    rc_r, out_r, err_r = ssh_hose(
        c, "check", opts=("-o", "ExitOnForwardFailure=yes", "-R", "19922:127.0.0.1:22"))
    c.check("hose login: -tt no PTY, sftp and id refused, stdin never reaches a shell, "
            "-R refused",
            rc_tt == 255 and "PTY allocation request failed" in err_tt
            and rc_sftp == 2 and rc_id == 2 and "SHELL-RAN" not in out_stdin
            and rc_stdin != 0 and rc_r == 255
            and "remote port forwarding failed" in err_r,
            f"tt={rc_tt} sftp={rc_sftp} id={rc_id} stdin={rc_stdin} R={rc_r} "
            f"{ev(err_tt, err_sftp, err_id, out_stdin, err_r)}")
    perr = forward_refusal(
        c,
        c.vm.ssh_argv(c.vm.workdir / "poke_key", "")[:-2]
        + ["-N", "-L", "127.0.0.1:18223:127.0.0.1:22", f"hose@{c.vm.addr}"],
        ["curl", "-s", "-m", "3", "telnet://127.0.0.1:18223/"],
        "administratively prohibited",
        c.vm.workdir / "s6-hose-forward.err")
    c.check("hose login: -L forwarding refused (administratively prohibited)",
            "administratively prohibited" in perr, ev(perr))
    bare = c.vm.workdir / "s6_bare_key"
    if not bare.exists():
        local_run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(bare)],
                  timeout=60)
    bare_pub = bare.with_suffix(".pub").read_text().strip()
    keys_path = "/etc/ssh/authorized_keys.d/hose"
    keys_before = cat(c, keys_path)
    plant_rc, plant_out, plant_err = c.vm.run(
        f"printf '%s\\n' '{bare_pub}' >> {keys_path}", timeout=60)
    c.must(plant_rc == 0 and bare_pub in cat(c, keys_path),
           f"plant bare key rc={plant_rc}: {ev(plant_out, plant_err)}")
    rc_bare, out_bare, err_bare = ssh_hose(c, "check", key=bare)
    restore_rc, restore_out, restore_err = c.vm.run(
        f"cat > {keys_path}", input=keys_before, timeout=60)
    c.must(restore_rc == 0 and cat(c, keys_path) == keys_before,
           f"restore hose keys rc={restore_rc}: {ev(restore_out, restore_err)}")
    c.check("bare key line without forced command cannot log in as hose (rc=255)",
            rc_bare == 255 and "Permission denied" in err_bare,
            f"rc={rc_bare} {ev(out_bare, err_bare)}")
    frag = "/etc/ssh/sshd_config.d/00-guarden-hose.conf"
    shell_path = "/usr/local/sbin/guarden-ssh-shell-hose"
    stat_rc, frag_before, stat_err = c.vm.run(
        ["stat", "-c", "%n %i %y %s", frag, shell_path], timeout=60)
    c.must(stat_rc == 0 and frag_before.strip(),
           f"stat fragment before rc={stat_rc}: {ev(frag_before, stat_err)}")
    helper, rule, keys = leftover_ssh(c)
    rc, out, err = c.vm.run(["soil", "install", "--apply"], timeout=900)
    left = c.vm.run(f"ls {helper} {rule}; cat {keys}", timeout=30)[1]
    c.check("soil install takes the ssh access of a removed service and names it",
            rc == 0 and not left and "ghost-exec" in out + err and "ghost-staging" in out + err,
            f"rc={rc} left={left} {ev(out, err)}")
    R(c, ["soil", "install", "--apply"], "soil install apply (fragment check 2)",
      timeout=900)
    stat_rc2, frag_after, stat_err2 = c.vm.run(
        ["stat", "-c", "%n %i %y %s", frag, shell_path], timeout=60)
    c.must(stat_rc2 == 0 and frag_after.strip(),
           f"stat fragment after rc={stat_rc2}: {ev(frag_after, stat_err2)}")
    rc, out, err = c.vm.run(
        ["sshd", "-T", "-C", "user=hose,host=localhost,addr=127.0.0.1"], timeout=60)
    c.check("sshd -T hose after two applies shows acceptenv none; fragment unchanged",
            rc == 0 and "acceptenv none" in out.lower() and frag_after == frag_before,
            f"frag_before={frag_before.strip()!r} frag_after={frag_after.strip()!r} "
            f"{ev(err)}")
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
    c.check("control: re-granted key poke rc=0", rc == 0, f"rc={rc} {ev(out, err)}")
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
    rc1, out1, err1 = c.vm.run(["weedr", "service", "ingest", "shop-staging", "--from",
                               "shop-production"], timeout=120)
    c.check("ingest --from <service> refused rc=2 naming poke",
            rc1 == 2 and "poke" in out1 + err1, f"rc={rc1} {ev(out1, err1)}")
    rc2, out2, err2 = c.vm.run(["weedr", "service", "add", "shop2-staging", "--from",
                               "poke", "shop@00c6001"], timeout=120)
    c.check("add --from poke refused rc=2 naming service",
            rc2 == 2 and "service" in out2 + err2, f"rc={rc2} {ev(out2, err2)}")
    uid_rc = c.vm.run(["id", "-u", "shop2-staging"], timeout=30)[0]
    reg_rc = c.vm.run(["test", "!", "-e", "/var/lib/guarden/registry/shop2-staging.toml"],
                      timeout=30)[0]
    c.check("ingest/add refusals created no user or registry",
            uid_rc != 0 and reg_rc == 0, f"uid_rc={uid_rc} reg_absent_rc={reg_rc}")
    R(c, ["weedr", "secret", "set", "shop-staging", "SSH_ACCESS_KEY"],
      "plant SSH_ACCESS_KEY for ssh entry", input="s6-ssh-access\n", timeout=120)
    ssh_files = make_tree("shop-staging", "v1")
    ssh_files[".guarden/service.yml"] += SSH_ENTRY + "schema: .guarden/.env.schema\n"
    ssh_files[".guarden/.env.schema"] = ("// @defaultSensitive=false\n"
                                         "// @defaultRequired=infer\n\n"
                                         "// SSH_ACCESS_KEY=\n"
                                         "//   @example example-key\n")
    rc, out, err, _ = next_sha(c, "main", ssh_files)
    c.check("ssh exec entry poke rc=0", rc == 0, f"rc={rc} {ev(out, err)}")
    R(c, ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", "/root/s6-ssh-key"],
      "fresh ssh keypair", timeout=60)
    expose_ssh(c)
    rc, out, err = c.vm.run([*SSH_ARGV, "id", "-u"], timeout=60)
    c.check("ssh exec id -u is container user 10001", rc == 0 and out.strip() == "10001",
            f"rc={rc} {ev(out, err)}")
    rc3, out3, err3 = c.vm.run([*SSH_ARGV, "touch", "/tmp/pwn"], timeout=60)
    absent = c.vm.run(["test", "!", "-e", "/tmp/pwn"], timeout=30)[0]
    c.check("ssh exec touch /tmp/pwn leaves no file on host",
            rc3 == 0 and absent == 0, f"rc={rc3} absent_rc={absent} {ev(out3, err3)}")
    rc, out, err = c.vm.run(
        ["sshd", "-T", "-C", "user=shop-exec,host=localhost,addr=127.0.0.1"], timeout=60)
    low = out.lower()
    c.check("sshd -T shop-exec: no tcp forwarding, no password, no PermitUserEnvironment",
            rc == 0 and "allowtcpforwarding no" in low
            and "passwordauthentication no" in low
            and "permituserenvironment no" in low, f"rc={rc} {ev(out, err)}")
    rc_tt, out_tt, err_tt = c.vm.run(
        SSH_ARGV[:-1] + ["-tt", SSH_ARGV[-1], "id", "-u"], timeout=60)
    c.check("ssh exec key asking -tt refused (PTY allocation failed)",
            rc_tt != 0 and "PTY allocation request failed" in err_tt,
            f"rc={rc_tt} {ev(out_tt, err_tt)}")
    rc_l, out_l, err_l = c.vm.run(
        "rm -f /tmp/s6-sshl.err; ssh -i /root/s6-ssh-key -p 22 "
        "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes "
        "-N -L 127.0.0.1:18099:127.0.0.1:22 shop-exec@127.0.0.1 "
        "2>/tmp/s6-sshl.err & pid=$!; "
        "for i in $(seq 1 20); do "
        "timeout 3 curl -s telnet://127.0.0.1:18099/ >/dev/null 2>&1; "
        "grep -q 'administratively prohibited' /tmp/s6-sshl.err 2>/dev/null && break; "
        "sleep 1; done; "
        "kill $pid 2>/dev/null; wait $pid 2>/dev/null; cat /tmp/s6-sshl.err",
        timeout=120)
    c.check("ssh exec key asking -L refused (administratively prohibited)",
            "administratively prohibited" in out_l + err_l, ev(out_l, err_l))
    ssh_withdrawn_by_hand(c)
    bad_user = make_tree("shop-staging", "v3")
    bad_user["Containerfile"] = bad_user["Containerfile"].replace("USER 10001",
                                                                   "USER nosuchuser")
    before = info(c, "shop-staging")
    before_image = image_id(c, "shop-staging")
    killed, reused, running = (f"localhost/shop-web:candidate-{process}"
                               for process in ("4194303-5", "1-999999999", "1"))
    rc, out, err = podman_as(c, "shop-staging", "tag", image_ref(c, "shop-staging"), killed, reused,
                            running)
    c.must(rc == 0, f"plant candidate tags rc={rc}: {ev(out, err)}")
    rc, out, err, _ = next_sha(c, "main", bad_user)
    c.check("a failed build leaves no candidate tag, takes a killed build's, keeps a running one's",
            candidate_tags(c) == [running], str(candidate_tags(c)))
    podman_as(c, "shop-staging", "untag", running, running)
    text = wait_body(c, "shop-staging", ["version=v1"], timeout=60)
    c.check("image USER nosuchuser refused rc=2 naming user",
            rc == 2 and "nosuchuser" in out + err, f"rc={rc} {ev(out, err)}")
    c.check("previous version still serves after USER refusal",
            "version=v1" in text and info(c, "shop-staging") == before,
            f"before={before} after={info(c, 'shop-staging')} {ev(text)}")
    rc, uid, said = ssh_login(c)
    c.check("a refused deploy leaves the ssh access its manifest no longer declares",
            rc == 0 and uid == "10001", f"rc={rc} {said}")
    c.check("the refused build left the image that runs alone",
            image_id(c, "shop-staging") == before_image, ev(str(before_image)))
    recipe = "FROM docker.io/library/alpine:3.20\\nUSER nosuchuser\\n"
    context = f"{HOME}shop-staging/home/s6-prebuilt"
    R(c, f"install -d -o shop-staging {context} && printf '{recipe}' > {context}/Containerfile",
      "write a prebuilt image recipe", timeout=60)
    rc, out, err = podman_as(c, "shop-staging", "build", "-t", "localhost/s6-bad:1", context)
    c.must(rc == 0, f"prebuilt image rc={rc}: {ev(out, err)}")
    podman_as(c, "shop-staging", "tag", "localhost/s6-bad:1", image_ref(c, "shop-staging"))
    rc, out, err = c.vm.run(["weedr", "service", "restart", "shop-staging"], timeout=300)
    text = wait_body(c, "shop-staging", ["version=v1"], timeout=60)
    c.check("restart onto an image with an unknown USER refused rc=2, service not stopped",
            rc == 2 and "nosuchuser" in out + err and "version=v1" in text
            and info(c, "shop-staging") == before,
            f"rc={rc} before={before} after={info(c, 'shop-staging')} {ev(out, err, text)}")
    podman_as(c, "shop-staging", "tag", before_image[1], image_ref(c, "shop-staging"))
    R(c, ["weedr", "service", "restart", "shop-staging"], "restart onto the good image",
      timeout=300)
    text = wait_body(c, "shop-staging", ["version=v1"], timeout=120)
    before = info(c, "shop-staging")
    c.check("the service answers after the restart", "version=v1" in text and before[0],
            ev(text, before[1]))
    unbuilt = make_tree("shop-staging", "v3")
    manifest = unbuilt[".guarden/service.yml"]
    start, stop = manifest.index("build:"), manifest.index("ports:")
    unbuilt[".guarden/service.yml"] = manifest[:start] + manifest[stop:]
    unbuilt[".guarden/quadlet/web.container"] = unbuilt[".guarden/quadlet/web.container"].replace(
        "localhost/shop-web:latest", "localhost/s6-bad:1")
    rc, out, err, _ = next_sha(c, "main", unbuilt)
    text = wait_body(c, "shop-staging", ["version=v1"], timeout=60)
    c.check("unbuilt image with an unknown USER refused rc=2, previous version not restarted",
            rc == 2 and "nosuchuser" in out + err and "version=v1" in text
            and info(c, "shop-staging") == before,
            f"rc={rc} before={before} after={info(c, 'shop-staging')} {ev(out, err, text)}")
    split = make_tree("shop-staging", "v3", worker=True)
    split[".guarden/quadlet/worker.container"] = (
        "[Container]\nImage=localhost/s6-other:1\nExec=sleep infinity\n")
    R(c, f"printf 'FROM docker.io/library/alpine:3.20\\nUSER 10002\\n' > {context}/Containerfile",
      "write a second image recipe", timeout=60)
    rc, out, err = podman_as(c, "shop-staging", "build", "-t", "localhost/s6-other:1", context)
    c.must(rc == 0, f"second image rc={rc}: {ev(out, err)}")
    rc, out, err, _ = next_sha(c, "main", split)
    c.check("containers with two image users refused rc=2, previous version not restarted",
            rc == 2 and "different users" in out + err and info(c, "shop-staging") == before,
            f"rc={rc} before={before} after={info(c, 'shop-staging')} {ev(out, err)}")
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v1"))
    text = wait_body(c, "shop-staging", ["version=v1"], timeout=120)
    c.check("restore poke after USER refusal rc=0, serving v1",
            rc == 0 and "version=v1" in text, f"rc={rc} {ev(out, err, text)}")
    ssh_gone(c, "a deploy without the ssh entry")
    dropped = make_tree("shop-staging", "v1")
    dropped[".guarden/service.yml"] = dropped[".guarden/service.yml"].replace(
        "bulk:\n  - chainstate\n", "")
    dropped[".guarden/quadlet/web.container"] = dropped[
        ".guarden/quadlet/web.container"].replace("Volume=chainstate:/bulk\n", "")
    rc, out, err, _ = next_sha(c, "main", dropped)
    text = wait_body(c, "shop-staging", ["version=v1"], timeout=120)
    c.check("a manifest that drops a volume deploys", rc == 0 and "version=v1" in text,
            f"rc={rc} {ev(out, err, text)}")
    before = info(c, "shop-staging")
    rc, out, err, _ = next_sha(c, "main", dropped)
    c.check("the next poke of that tree does not restart the service",
            rc == 0 and before[0] and info(c, "shop-staging") == before,
            f"rc={rc} before={before} after={info(c, 'shop-staging')} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "purge", "shop-staging"], timeout=120)
    c.check("a purge still names the dropped volume",
            rc == 1 and "bulk chainstate" in out and "terminal" in err, f"rc={rc} {ev(out, err)}")
    R(c, "mv /usr/lib/guarden/bin/podlet /tmp/podlet.aside", "hide pinned podlet", timeout=60)
    rc, out, err, _ = next_sha(c, "main", comp())
    c.check("compose poke without podlet refused naming podlet/packages",
            rc == 1 and "podlet" in (out + err).lower(), f"rc={rc} {ev(out, err)}")
    R(c, "mv /tmp/podlet.aside /usr/lib/guarden/bin/podlet", "restore podlet (control)",
      timeout=60)
    control_files = comp(ports_line='    ports: ["9999:8080"]\n')
    control_files["compose.yaml"] = control_files["compose.yaml"].replace(
        "    image: docker.io/library/nginx:alpine\n",
        "    image: localhost/shop-comp:latest\n")
    control_files[".guarden/service.yml"] += (
        "build:\n  - container: web\n    image: localhost/shop-comp:latest\n"
        "    context: .\n    dockerfile: Containerfile\n")
    quad_files = make_tree("shop-staging", "vcomp")
    control_files["Containerfile"] = quad_files["Containerfile"]
    control_files["src/version.txt"] = quad_files["src/version.txt"]
    control_files["src/serve.sh"] = quad_files["src/serve.sh"].replace(
        "plain=%s\\n", "plain=%s\\nsecond=%s\\n").replace(
        '"${PLAIN:-none}"', '"${PLAIN:-none}" "${SECOND:-none}"')
    control_files["compose.yaml"] = control_files["compose.yaml"].replace(
        "    image: localhost/shop-comp:latest\n",
        "    image: localhost/shop-comp:latest\n"
        "    environment:\n      PLAIN: env-one\n      SECOND: env-two\n")
    rc, out, err, _ = next_sha(c, "main", control_files)
    c.check("control: compose poke with podlet present rc=0", rc == 0,
            f"rc={rc} {ev(out, err)}")
    units_dir = HOME + "shop-staging/home/.config/containers/systemd/"
    unit = c.vm.run(["cat", units_dir + "web.container"], timeout=30)[1]
    pod = c.vm.run(["cat", units_dir + "shop.pod"], timeout=30)[1]
    c.check("compose ports 9999 not published: web unit clean, pod pasta+allocated",
            "PublishPort=" not in unit and "9999" not in unit + pod
            and "Network=pasta" in pod and "PublishPort=" in pod,
            ev(unit, pod))
    text = wait_body(c, "shop-staging", ["version=vcomp"], timeout=180)
    logs = ""
    if "version=vcomp" not in text:
        _lrc, lout, lerr = podman_as(c, "shop-staging", "logs", "--tail", "20",
                                     "shop-staging-web")
        logs = lout + lerr
    c.check("compose control serves on registry publication",
            "version=vcomp" in text, ev(text, logs))
    c.check("compose environment map: both keys arrive as separate variables",
            "plain=env-one" in text and "second=env-two" in text, ev(text))
    rc9, out9, err9 = c.vm.run(["curl", "-sS", "-m", "5", "http://127.0.0.1:9999/"],
                               timeout=30)
    c.check("compose ports 9999 closed on host (connection refused)",
            rc9 == 7, f"rc={rc9} {ev(out9, err9)}")
    R(c, "mv /usr/lib/guarden/bin/podlet /tmp/podlet.aside", "hide podlet from a build", timeout=60)
    R(c, ["weedr", "service", "build", "shop-staging"], "compose build needs no podlet",
      timeout=900)
    R(c, "mv /tmp/podlet.aside /usr/lib/guarden/bin/podlet", "restore podlet after the build",
      timeout=60)
    rc, out, err = c.vm.run(["weedr", "ssh", "enable", "--name", "shop-staging"],
                            timeout=120)
    c.check("ssh enable without ssh exposure refused rc=1 naming no ssh exposure",
            rc == 1 and "no ssh exposure" in out + err, f"rc={rc} {ev(out, err)}")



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
    blob = "/etc/guarden/creds/shop-staging/API_TOKEN.cred"
    rc, out, err = c.vm.run(["test", "-f", blob], timeout=30)
    c.check("control: shop-staging API_TOKEN blob there as root", rc == 0,
            f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["runuser", "-u", "shop-staging", "--", "cat", blob],
                            timeout=60)
    c.check("service user cannot read creds blob", rc != 0, f"rc={rc} {ev(out, err)}")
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
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "vwalk"))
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
    marker_file = "/tmp/s6-root-marker/keep"
    R(c, f"install -d -m 0755 /tmp/s6-root-marker && "
         f"printf 'root-marker-content-s6\\n' > {marker_file} && chmod 0600 {marker_file}",
      "plant root-only build marker", timeout=60)
    rc, out, err = c.vm.run(["runuser", "-u", "shop-staging", "--", "ln", "-s", marker_file,
                             f"{home}/.dockerignore"], timeout=60)
    c.must(rc == 0, f"plant .dockerignore link rc={rc}: {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "build", "shop-staging"], timeout=900)
    copy_rc, copied, copy_err = c.vm.run(["cat", f"{home}/.containerignore"], timeout=30)
    c.check("planted .dockerignore link: service build rc=1 naming it, marker not copied",
            rc == 1 and ".dockerignore" in out + err
            and (copy_rc != 0 or "root-marker-content-s6" not in copied),
            f"rc={rc} containerignore_rc={copy_rc} {ev(out, err, copy_err)}")
    R(c, ["rm", "-f", f"{home}/.dockerignore", f"{home}/.containerignore"],
      "remove planted ignore links", timeout=60)
    target_dir = "/tmp/s6-root-target"
    R(c, f"install -d -m 0755 {target_dir} && "
         f"printf 'target-keep-s6\\n' > {target_dir}/keep", "plant root target dir",
      timeout=60)
    rc, out, err = c.vm.run(["runuser", "-u", "shop-staging", "--", "ln", "-s", target_dir,
                             f"{home}/docs"], timeout=60)
    c.must(rc == 0, f"plant docs link rc={rc}: {ev(out, err)}")
    docs_files = make_tree("shop-staging", "vdocs")
    docs_files["docs/page.txt"] = "page vdocs\n"
    rc, out, err, _ = next_sha(c, "main", docs_files)
    listing = c.vm.run(["ls", "-1", target_dir], timeout=30)[1]
    kept = c.vm.run(["cat", f"{target_dir}/keep"], timeout=30)[1]
    c.check("planted docs directory link: re-poke rc=1 naming it, target unchanged",
            rc == 1 and "docs" in out + err and listing.split() == ["keep"]
            and kept.strip() == "target-keep-s6",
            f"rc={rc} listing={listing.split()} {ev(out, err)}")
    R(c, ["rm", "-f", f"{home}/docs"], "remove planted docs link", timeout=60)
    manifest = f"{home}/.guarden/service.yml"
    R(c, ["tee", "-a", manifest], "declare the ssh entry again", input=SSH_ENTRY, timeout=30)
    expose_ssh(c)
    R(c, ["weedr", "service", "remove", "shop-staging"], "remove the service", timeout=300)
    ssh_gone(c, "service remove")


STEPS = [
    ("setup valid service + plant", setup),
    ("6.0 root-written file modes table", modes),
    ("6.1 repository refusals table", refusals),
    ("6.2 poke ssh sudo abuse", abuse),
    ("6.3 compromised user and container", compromised),
]
