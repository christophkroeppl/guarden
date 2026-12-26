import hashlib
import re
import shlex
from pathlib import Path

from kit import (
    K,
    R,
    cat,
    ev,
    fp_line,
    info,
    make_tree,
    podman_as,
    poke,
    reg,
    setup_host,
    wait_body,
)

S = {"n": 0}
BROKEN_FILE = "FROM docker.io/library/alpine:3.20\nBOGUSINSTRUCTION nope\nUSER 10001\n"
HOME = "/var/lib/guarden/services/"


def next_sha(c, ref, files):
    S["n"] += 1
    return poke(c, ref, files, f"{0xA1000 + S['n']:07x}")


def staging_tree(worker=False):
    return make_tree("shop-staging", "v2", plain="hello-1", cfg="cfg2", token=True, worker=worker)


def setup(c):
    setup_host(c)


def first_poke(c):
    rc, out, err, sha = next_sha(c, "main", make_tree("shop-staging", "v1"))
    c.must(rc == 0, f"first poke rc={rc}: {ev(out, err)}")
    text = reg(c, "shop-staging")
    c.check("deployed, source gitops, sha recorded", "deployed shop-staging" in out
            and 'source = "gitops"' in text and f'deployed_sha = "{sha}"' in text, ev(out, text))
    needles = ["version=v1", "uid=10001", "marker=v1", "config=mode=cfg1"]
    text = wait_body(c, "shop-staging", needles)
    for needle in needles + ["config=mode=cfg1 domain=example.com"]:
        c.check(f"serves {needle}", needle in text, ev(text))
    c.must("version=v1" in text, f"not serving v1: {ev(text)}")
    base = HOME + "shop-staging/"
    rc, out, err = c.vm.run(f"stat -c %U {base}state/data/data/marker; "
                            f"cat {base}bulk/chainstate/bulkmarker", timeout=30)
    c.check("marker service-owned, bulk marker written",
            rc == 0 and out.split()[:2] == ["shop-staging", "bulk-v1"], ev(out, err))
    uid = c.vm.run(["id", "-u", "shop-staging"], timeout=30)[1].strip()
    unit = base + "home/.config/containers/systemd/web.container"
    script = (f"! grep -q '^UserNS=' {unit} && "
              f"grep -rl 'UserNS=keep-id:uid=10001' /etc/containers/systemd/users/{uid}")
    rc, out, err = c.vm.run(script, timeout=30)
    c.check("base unit no UserNS, keep-id drop-in rendered", rc == 0, ev(out, err))


def noop(c):
    before = info(c, "shop-staging")
    rc, out, err, sha = next_sha(c, "main", make_tree("shop-staging", "v1"))
    c.check("no-op says unchanged", rc == 0 and "unchanged shop-staging" in out, ev(out, err))
    c.check("deployed_sha advances", f'deployed_sha = "{sha}"' in reg(c, "shop-staging"), "")
    c.check("container and image unchanged (no restart)", info(c, "shop-staging") == before,
            f"before={before} after={info(c, 'shop-staging')}")


def code_change(c):
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v2"))
    c.check("code change poke rc", rc == 0, ev(out, err))
    text = wait_body(c, "shop-staging", ["version=v2", "marker=v1"])
    c.check("serves v2, data marker survives",
            "version=v2" in text and "marker=v1" in text, ev(text))


def config_change(c):
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v2", cfg="cfg2"))
    c.check("config poke rc", rc == 0, ev(out, err))
    cfg = HOME + "shop-staging/home/etc/app/app.conf"
    rc, out, err = c.vm.run(f"stat -c %U {cfg}; head -n1 {cfg}", timeout=30)
    lines = out.splitlines()
    ok = len(lines) > 1 and lines[0] == "shop-staging" and lines[1].startswith("mode=cfg2")
    c.check("config re-rendered service-owned in home", rc == 0 and ok, ev(out, err))
    text = wait_body(c, "shop-staging", ["config=mode=cfg2"])
    c.check("container serves new config", "config=mode=cfg2" in text, ev(text))
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v2", cfg="cfg2",
                                                    template_root=True))
    c.check("config template at tree root renders at start (#22)", rc == 0, ev(out, err),
            defect="#22: _render_source does not stage templates/ outside .guarden, so a "
                   "start re-render from home fails for the root templates/ layout")
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v2", cfg="cfg2"))
    text = wait_body(c, "shop-staging", ["config=mode=cfg2"], timeout=120)
    c.check("restored .guarden template layout serves", rc == 0 and "config=mode=cfg2" in text,
            ev(out, err, text))


def plain_var(c):
    R(c, ["weedr", "secret", "set", "shop-staging", "API_TOKEN"], "plant staging token",
      input="tok-value-1\n", timeout=120)
    rc, out, err, _ = next_sha(c, "main", staging_tree())
    c.check("plain var poke rc", rc == 0, ev(out, err))
    text = wait_body(c, "shop-staging", ["plain=hello-1"])
    S["tokfp"] = fp_line(text, "tokfp")
    c.check("container plain var and token fingerprint",
            "plain=hello-1" in text and bool(S["tokfp"]), ev(text))


def plain_remove(c):
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v2", cfg="cfg2"))
    c.check("remove-var poke rc", rc == 0, ev(out, err))
    text = wait_body(c, "shop-staging", ["version=v2", "plain=none"], timeout=120)
    blob = "/etc/guarden/creds/shop-staging/API_TOKEN.cred"
    rc2, out2, err2 = c.vm.run(["systemd-creds", "decrypt", "--with-key=host", blob], timeout=60)
    c.check("plain var and token request gone, still serving; planted blob remains in creds",
            "plain=none" in text and not fp_line(text, "tokfp")
            and rc2 == 0 and out2.strip() == "tok-value-1", ev(text, out2, err2))


def gate(c):
    rc, out, err, _ = next_sha(c, "release", make_tree("shop-production", "vprod", db=True))
    c.check("gated poke rc 0, gate explains waiting", rc == 0
            and ("credential gate" in out + err or "waiting" in out + err), ev(out, err))
    text = reg(c, "shop-production")
    c.check("gate blocked naming key",
            'state = "blocked"' in text and "DB_PASSWORD" in text, ev(text))
    rc, out, err = c.vm.run(["weedr", "service", "start", "shop-production"], timeout=120)
    c.check("start refuses gated naming key+command", rc == 1 and "DB_PASSWORD" in out + err
            and "weedr secret set" in out + err and "125" not in out + err
            and "Traceback" not in out + err, ev(out, err))
    R(c, ["weedr", "secret", "set", "shop-production", "DB_PASSWORD"], "plant example value",
      input="changeme\n", timeout=120)
    rc, out, err = c.vm.run(["weedr", "service", "start", "shop-production"], timeout=120)
    c.check("example value still blocked", rc == 1, ev(out, err))
    match = re.search(r"\[publication\]\nweb = (\d+)", reg(c, "shop-production"))
    rc = 1
    if match:
        rc, out, err = c.vm.run(["curl", "-fsS", "-m", "3",
                                 f"http://127.0.0.1:{match.group(1)}/"], timeout=30)
    c.check("publication known and production not serving while gated",
            bool(match) and rc != 0, f"publication={match.group(1) if match else 'MISSING'}")


def plant_start(c):
    rc, out, err = c.vm.run(["weedr", "secret", "set", "shop-production", "DB_PASSWORD"],
                            input="prod-secret-1\n", timeout=120)
    c.check("plant real secret", rc == 0 and "planted DB_PASSWORD" in out, ev(out, err))
    blob = "/etc/guarden/creds/shop-production/DB_PASSWORD.cred"
    rc, out, err = c.vm.run(f"stat -c '%a' {blob} /etc/guarden/creds/shop-production; "
                            f"systemd-creds decrypt --with-key=host {blob}", timeout=60)
    words = out.split()
    c.check("blob 0600 dir 0700 decrypts with host key",
            rc == 0 and words[:2] == ["600", "700"] and "".join(words[2:]) == "prod-secret-1",
            ev(out, err))
    rc, out, err = c.vm.run(["grep", "-rl", "prod-secret-1", "/etc/guarden/services",
                             HOME + "shop-production/home/etc",
                             HOME + "shop-production/home/.config",
                             "/var/lib/guarden/registry"], timeout=120)
    c.check("no plaintext outside credential store", rc == 1, ev(out, err))
    rc, out, err = podman_as(c, "shop-production", "secret", "ls")
    c.check("secret materialised synchronously", rc == 0 and "DB_PASSWORD" in out, ev(out, err))
    R(c, ["weedr", "service", "start", "shop-production"], "production starts after plant",
      timeout=300)
    text = wait_body(c, "shop-production", ["version=vprod"])
    S["dbfp"] = fp_line(text, "dbfp")
    c.check("production serves with fingerprint",
            "version=vprod" in text and bool(S["dbfp"]), ev(text))


def rotate(c):
    R(c, ["weedr", "secret", "set", "shop-production", "DB_PASSWORD"], "rotate secret",
      input="prod-secret-2\n", timeout=120)
    R(c, ["weedr", "service", "restart", "shop-production"], "restart after rotate", timeout=300)
    text = wait_body(c, "shop-production", ["version=vprod"])
    new = fp_line(text, "dbfp")
    c.check("fingerprint changed on rotation", bool(new) and new != S["dbfp"],
            f"old={S['dbfp']} new={new} {ev(text)}")
    S["dbfp"] = new
    rc, out, err, _ = next_sha(c, "release", make_tree("shop-production", "vprod2", db=True))
    c.check("gated redeploy poke rc", rc == 0, ev(out, err))
    text = wait_body(c, "shop-production", ["version=vprod2", "marker=vprod"], timeout=120)
    c.check("gated redeploy live, secret and marker kept",
            "version=vprod2" in text and "marker=vprod" in text
            and fp_line(text, "dbfp") == S["dbfp"], ev(text))


def worker_add(c):
    rc, out, err, _ = next_sha(c, "main", staging_tree(worker=True))
    c.check("worker poke rc", rc == 0, ev(out, err))
    units = HOME + "shop-staging/home/.config/containers/systemd"
    rc, out, err = c.vm.run(["find", units, "-maxdepth", "1", "-name", "*.pod"], timeout=30)
    c.check("exactly one pod unit", rc == 0 and len(out.splitlines()) == 1, ev(out, err))
    for name in ("web", "worker"):
        unit = cat(c, f"{units}/{name}.container")
        c.check(f"{name} in pod only", "Pod=" in unit
                and "Network=" not in unit and "PublishPort=" not in unit, ev(unit))

    def dial():
        rc2, out2, _ = podman_as(c, "shop-staging", "exec", "shop-staging-worker",
                                 "wget", "-qO-", "http://127.0.0.1:8080/")
        return out2 if rc2 == 0 and "version=v2" in out2 else None
    text = c.wait_for(dial, timeout=120) or ""
    c.check("worker dials web in pod", "version=v2" in text, ev(text))


def worker_remove(c):
    rc, out, err, _ = next_sha(c, "main", staging_tree())
    c.check("remove worker poke rc", rc == 0, ev(out, err))
    units = HOME + "shop-staging/home/.config/containers/systemd"
    rc1 = c.vm.run(["test", "!", "-e", f"{units}/worker.container"], timeout=30)[0]
    rc2, out, err = podman_as(c, "shop-staging", "ps", "-a", "--format", "{{.Names}} {{.State}}")
    worker_states = [ln.split()[-1] for ln in out.splitlines() if "worker" in ln]
    c.check("worker unit gone and container not running", rc1 == 0 and rc2 == 0
            and all(s != "running" for s in worker_states), ev(out, err),
            defect="#20: removing a container from the source prunes its unit but leaves the "
                   "container running in the pod")
    text = wait_body(c, "shop-staging", ["version=v2"])
    c.check("web still serves after worker removal", "version=v2" in text, ev(text))


def broken(c):
    before_info = info(c, "shop-staging")
    match = re.search(r'deployed_sha = "([^"]+)"', reg(c, "shop-staging"))
    before_sha = match.group(1) if match else ""
    files = dict(staging_tree())
    files["Containerfile"] = BROKEN_FILE
    rc, out, err, _ = next_sha(c, "main", files)
    c.check("broken Containerfile poke refused", rc != 0, f"rc={rc} {ev(out, err)}")
    rc, out, err, _ = next_sha(c, "main", make_tree(
        "shop-staging", "v2", plain="hello-1", cfg="cfg2", token=True, broken_manifest=True))
    c.check("broken manifest poke refused", rc != 0, f"rc={rc} {ev(out, err)}")
    text = wait_body(c, "shop-staging", ["version=v2", "marker=v1"], timeout=90)
    c.check("old version serving, data intact",
            "version=v2" in text and "marker=v1" in text, ev(text))
    match = re.search(r'deployed_sha = "([^"]+)"', reg(c, "shop-staging"))
    c.check("deployed_sha unchanged", bool(match) and match.group(1) == before_sha, before_sha)
    c.check("container and image unchanged by broken deploys",
            info(c, "shop-staging") == before_info, before_info)


def ownership(c):
    rc, out, err, _ = next_sha(c, "main", make_tree(
        "shop-staging", "vevil", plain="hello-1", cfg="cfg2", token=True, project="evil"))
    c.check("foreign project poke exits 2", rc == 2, f"rc={rc} {ev(out, err)}")
    text = wait_body(c, "shop-staging", ["version=v2"], timeout=60)
    c.check("serving unchanged, registry project shop",
            "version=v2" in text and 'project = "shop"' in reg(c, "shop-staging"), ev(text))


def add_edit(c):
    R(c, ["weedr", "secret", "set", "shop-staging", "DB_PASSWORD"],
      "plant staging db for add source", input="prod-secret-1\n", timeout=120)
    home = HOME + "shop-production/home"
    wants = "home/.config/systemd/user/default.target.wants"
    R(c, f"sed -i 's|localhost/shop-web:latest|localhost/shop-web:edited|g' "
         f"{home}/.guarden/service.yml {home}/.guarden/quadlet/web.container && "
         f"sed -i 's|services/shop-production/home|services/shop-staging/home|g' "
         f"{home}/.guarden/quadlet/web.container && "
         f"sed -i '/^Environment=PLAIN=/d' {home}/.guarden/quadlet/web.container && "
         f"printf '\\nEnvironment=PLAIN=edited-2\\n' >> {home}/.guarden/quadlet/web.container && "
         f"rm -rf {home}/{wants} /var/lib/guarden/services/shop-staging/{wants}",
      "edit source service tree", timeout=60)
    R(c, ["weedr", "service", "add", "shop-staging", "--from", "shop-production"],
      "service add rc", timeout=300)
    unit = HOME + "shop-staging/home/.config/containers/systemd/web.container"
    c.check("edited image tag installed", "localhost/shop-web:edited" in cat(c, unit), "")
    R(c, ["weedr", "service", "build", "shop-staging"], "build edited image", timeout=900)
    R(c, ["weedr", "service", "restart", "shop-staging"], "restart staging on edited source",
      timeout=300)
    text = wait_body(c, "shop-staging", ["plain=edited-2"], timeout=120)
    c.check("edited source serving", "plain=edited-2" in text, ev(text))


def remove_readd(c):
    rc, out, err = c.vm.run(["weedr", "service", "remove", "shop-staging"], timeout=300)
    c.check("remove staging rc", rc == 0 and "removed shop-staging" in out, ev(out, err))
    user_gone = c.vm.run(["id", "-u", "shop-staging"], timeout=30)[0] != 0
    gone = user_gone and all(c.vm.run(["test", "!", "-e", p], timeout=30)[0] == 0 for p in (
        HOME + "shop-staging", "/var/lib/guarden/registry/shop-staging.toml"))
    c.check("user, home, registry gone", gone, "")
    rc, out, err = c.vm.run("find /var/lib/guarden/removed/shop-staging -name marker "
                            "-exec cat {} \\;", timeout=60)
    c.check("data set aside intact (v1)", rc == 0 and out.strip() == "v1", ev(out, err))
    rc, out, err = c.vm.run(["weedr", "service", "list"], timeout=120)
    aside_named = "removed:" in out and "shop-staging" in out.split("removed:")[-1]
    c.check("service list names the set-aside copy", rc == 0 and aside_named, ev(out, err))
    rc, out, err, _ = next_sha(c, "main", staging_tree())
    first = (rc, ev(out, err))
    c.check("first poke after re-add works unaided (#23)", rc == 0, ev(out, err),
            defect="#23: first poke after re-adding a removed service fails (recreated user's "
                   "manager not restarted by enable-linger, build sd-bus denied; planted "
                   "secret not materialised into the new store before start)")
    if rc != 0:
        uid = c.vm.run(["id", "-u", "shop-staging"], timeout=30)[1].strip()
        c.vm.run(f"loginctl enable-linger shop-staging; systemctl start user@{uid}.service",
                 timeout=180)
        bus = c.wait_for(
            lambda: c.vm.run(["test", "-S", f"/run/user/{uid}/bus"], timeout=10)[0] == 0,
            timeout=120)
        brc, bout, berr = 1, "", ""
        for _ in range(6):
            brc, bout, berr = c.vm.run(["weedr", "service", "build", "shop-staging"], timeout=900)
            if brc == 0:
                break
            c.vm.run(["sleep", "15"], timeout=60)
        c.vm.run(["systemctl", "start", "guarden-creds-boot.service"], timeout=180)
        rc, out, err, _ = next_sha(c, "main", staging_tree())
        out, err = out + f" bus={bus} build_rc={brc} {ev(bout, berr)}", err
    c.check("re-add poke rc", rc == 0, ev(first[1] if first[0] else "", out, err))
    if rc != 0:
        c.vm.run(["systemctl", "start", "guarden-creds-boot.service"], timeout=180)
        R(c, ["weedr", "service", "start", "shop-staging"], "staging starts after materialiser",
          timeout=300)
    text = wait_body(c, "shop-staging", ["version=v2", "plain=hello-1"], timeout=180)
    c.check("re-added serves with new data (marker is current version)",
            "version=v2" in text and "plain=hello-1" in text and "marker=v2" in text, ev(text))
    if not S.get("tokfp"):
        blob0 = "/etc/guarden/creds/shop-staging/API_TOKEN.cred"
        rc0, out0, _ = c.vm.run(["systemd-creds", "decrypt", "--with-key=host", blob0], timeout=60)
        if rc0 == 0:
            S["tokfp"] = hashlib.sha256(out0.strip().encode()).hexdigest()
    newfp = fp_line(text, "tokfp")
    c.check("secret survives re-add without replant", bool(newfp) and newfp == S.get("tokfp", ""),
            f"before={S.get('tokfp')} after={newfp}")
    blob = "/etc/guarden/creds/shop-staging/API_TOKEN.cred"
    rc, out, err = c.vm.run(["systemd-creds", "decrypt", "--with-key=host", blob], timeout=60)
    c.check("staging secret blob intact", rc == 0 and out.strip() == "tok-value-1", ev(out, err))


def revoke(c):
    path = "/var/lib/guarden/registry/shop-staging.toml"
    before = c.vm.run(["stat", "-c", "%Y", path], timeout=30)[1].strip()
    pub = K.get("pubkey") or Path(c.vm.workdir / "poke_key.pub").read_text().strip()
    R(c, ["weedr", "project", "revoke", "shop", pub], "revoke key rc", timeout=120)
    rc, out, err, _ = next_sha(c, "main", staging_tree())
    c.check("poke with revoked key refused", rc != 0, f"rc={rc} {ev(out, err)}")
    after = c.vm.run(["stat", "-c", "%Y", path], timeout=30)[1].strip()
    c.check("registry untouched by revoked poke", after == before, f"{before} -> {after}")
    text = wait_body(c, "shop-staging", ["version=v2"], timeout=60)
    c.check("still serving after revoke", "version=v2" in text, ev(text))


def purge(c):
    rc, out, err = c.vm.run(["weedr", "service", "purge", "shop-staging"], timeout=120)
    c.check("purge without terminal refused", rc == 1 and "needs a terminal" in out + err,
            ev(out, err))
    live = HOME + "shop-staging/state/data"
    c.check("volumes survive refused purge",
            c.vm.run(["test", "-e", live], timeout=30)[0] == 0, "")
    snap = c.vm.run("snapper --config shop-staging-data list 2>&1 | tail -n 8; "
                    "snapper list-configs 2>&1 | tail -n 8; "
                    f"ls -a {live}; test -d {live}/.snapshots && echo snapshots-present "
                    "|| echo snapshots-MISSING", timeout=120)[1]
    rc, out, err = c.vm.run(["script", "-qec", shlex.join(
        ["weedr", "service", "purge", "shop-staging"]), "/dev/null"], timeout=300)
    paths = (live, HOME + "shop-staging/bulk/chainstate", "/etc/snapper/configs/shop-staging-data")
    gone = all(c.vm.run(["test", "!", "-e", p], timeout=30)[0] == 0 for p in paths)
    destroyed = rc == 0 and "destroyed every volume" in out + err and gone
    c.check("purge destroys volumes and snapper config", destroyed, ev(out, err, snap),
            defect="#21: purge fails at snapper delete-config after remove+re-add: the reused "
                   "snapper config's recreated subvolume has no .snapshots directory")
    text = wait_body(c, "shop-production", ["version=vprod2"], timeout=90)
    c.check("production untouched by purge", "version=vprod2" in text, ev(text))


STEPS = [
    ("setup install and grant", setup),
    ("2.2 first poke serves v1", first_poke),
    ("2.3 no-op redeploy unchanged", noop),
    ("2.4 code change serves v2", code_change),
    ("2.4 config change rendered and served", config_change),
    ("2.5 plain variable and staging secret", plain_var),
    ("2.5 remove plain variable and token", plain_remove),
    ("2.6 production gate blocks missing secret", gate),
    ("2.7 plant secret materialises prod starts", plant_start),
    ("2.8 rotate secret and gated redeploy", rotate),
    ("2.9 second container joins pod", worker_add),
    ("2.10 worker removed pod survives", worker_remove),
    ("2.11 broken deploys leave serving version", broken),
    ("2.11 project ownership poke refused", ownership),
    ("2.12 service add applies source edit", add_edit),
    ("2.12 remove and re-add staging", remove_readd),
    ("2.13 revoke key poke refused", revoke),
    ("2.14 purge staging prod untouched", purge),
]
