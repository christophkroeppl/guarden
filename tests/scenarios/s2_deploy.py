import re
import shlex
from pathlib import Path

import kit
from kit import (
    R,
    b64,
    body,
    cat,
    ev,
    fingerprint,
    fp_line,
    image_id,
    info,
    local_run,
    make_tree,
    podman_as,
    poke,
    reg,
    setup_host,
    tree,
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


def first_poke(c):
    S["n"] += 1
    sha = f"{0xA1000 + S['n']:07x}"
    files = make_tree("shop-staging", "v1")
    tmpl = cat(c, "/home/ubuntu/guarden/src/guarden/templates/poke-workflow.yml.j2")
    line = next((ln.strip() for ln in tmpl.splitlines() if '"poke $REF' in ln), "")
    remote = f"hose poke main {sha}" if "hose poke" in line else "poke main " + sha
    rc, out, err = local_run(c.vm.ssh_argv(c.vm.workdir / "poke_key", remote),
                             input=tree(files), timeout=900)
    symptom19 = rc == 2 and "invalid choice" in err
    c.check("ssh command from rendered poke-workflow works (#19)",
            rc == 0 and '"poke $REF' in line,
            ev(line, out, err),
            defect="#19: rendered workflow sends `hose poke ...` but hose refuses the program "
                   "name in client words; direct poke shape used instead" if symptom19 else None)
    if rc != 0:
        rc, out, err, sha = poke(c, "main", files, sha)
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
    rc1, owner, err1 = c.vm.run(["stat", "-c", "%U", base + "state/data/data/marker"], timeout=30)
    rc2, bulk, err2 = c.vm.run(["cat", base + "bulk/chainstate/bulkmarker"], timeout=30)
    c.check("marker service-owned, bulk marker written",
            rc1 == 0 and owner.strip() == "shop-staging" and rc2 == 0
            and bulk.strip() == "bulk-v1", ev(owner, bulk, err1, err2))
    uid = c.vm.run(["id", "-u", "shop-staging"], timeout=30)[1].strip()
    unit = cat(c, base + "home/.config/containers/systemd/web.container")
    dropin_path = f"/etc/containers/systemd/users/{uid}/shop.pod.d/50-guarden-keepid.conf"
    pin = cat(c, dropin_path)
    c.check("base unit no UserNS, exact keep-id drop-in pair",
            "UserNS=" not in unit and "UserNS=keep-id:uid=10001,gid=" in pin, ev(unit, pin))
    rc_s, show_s, err_s = c.vm.run(["btrfs", "subvolume", "show", base + "state/data"], timeout=60)
    rc_b, show_b, err_b = c.vm.run(["btrfs", "subvolume", "show", base + "bulk/chainstate"],
                                   timeout=60)
    snap_state = c.vm.run(["test", "-f", "/etc/snapper/configs/shop-staging-data"], timeout=30)[0]
    snap_bulk = c.vm.run(["test", "!", "-e", "/etc/snapper/configs/shop-staging-chainstate"],
                         timeout=30)[0]
    c.check("state+bulk are subvolumes, snapper config for state only",
            rc_s == 0 and rc_b == 0 and snap_state == 0 and snap_bulk == 0,
            ev(show_s, show_b, err_s, err_b))


def noop(c):
    ok1, before = info(c, "shop-staging")
    rc, out, err, sha = next_sha(c, "main", make_tree("shop-staging", "v1"))
    c.check("no-op says unchanged", rc == 0 and "unchanged shop-staging" in out, ev(out, err))
    regline = re.search(r'deployed_sha = "[^"]+"', reg(c, "shop-staging"))
    want_line = f'deployed_sha = "{sha}"'
    c.check("deployed_sha advances", bool(regline) and regline.group(0) == want_line,
            f"expected {want_line} got {regline.group(0) if regline else 'none'}")
    ok2, after = info(c, "shop-staging")
    c.check("container and image unchanged (no restart)", ok1 and ok2 and after == before,
            f"before ok={ok1} {before} after ok={ok2} {after}")


def concurrent(c):
    versions = {}
    results = {}

    def run(tag, sha, version):
        versions[tag] = (sha, version)
        results[tag] = poke(c, "main", make_tree("shop-staging", version), sha)

    S["n"] += 2
    shas = [f"{0xA1000 + S['n'] - 1:07x}", f"{0xA1000 + S['n']:07x}"]
    spawned = [(tag, *kit.spawn(lambda tag=tag, sha=sha, ver=ver: run(tag, sha, ver)))
               for tag, sha, ver in zip(("a", "b"), shas, ("vc1", "vc2"), strict=True)]
    for tag, thread, box in spawned:
        kit.finish_thread(c, thread, box, 900, f"poke {tag}")
    rcs = {tag: results[tag][0] for tag in results}
    match = re.search(r'deployed_sha = "([^"]+)"', reg(c, "shop-staging"))
    winner = next((ver for sha, ver in versions.values() if match and sha == match.group(1)), "")
    text = (wait_body(c, "shop-staging", [f"version={winner}"], timeout=120)
            if winner else body(c, "shop-staging"))
    c.check("both concurrent pokes answered true, later commit serves",
            rcs == {"a": 0, "b": 0} and winner and f"version={winner}" in text,
            f"rcs={rcs} winner={winner} sha={match.group(1) if match else 'none'} {ev(text)}")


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
    symptom22 = rc != 0 and "app.conf.j2" in out + err and "does not exist" in out + err
    c.check("config template at tree root renders at start (#22)", rc == 0, ev(out, err),
            defect="#22: _render_source does not stage templates/ outside .guarden, so a "
                   "start re-render from home fails for the root templates/ layout"
            if symptom22 else None)
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v2", cfg="cfg2"))
    text = wait_body(c, "shop-staging", ["config=mode=cfg2"], timeout=120)
    c.check("restored .guarden template layout serves", rc == 0 and "config=mode=cfg2" in text,
            ev(out, err, text))


def compose_tree(version):
    files = make_tree("shop-staging", version, config=False)
    del files[".guarden/quadlet/web.container"]
    files[".guarden/service.yml"] = files[".guarden/service.yml"].replace(
        "units: .guarden/quadlet/", "units: compose.yaml")
    files["compose.yaml"] = (f"services:\n  web:\n    image: {kit.IMAGE}\n    volumes:\n"
                             "      - data:/data\n      - chainstate:/bulk\n")
    files["extra/note.txt"] = "from the tree\n"
    files["old/deep/gone.txt"] = "from the tree\n"
    return files


def source_switch(c):
    home = HOME + "shop-staging/home"
    for round_ in (1, 2):
        rc, out, err, _ = next_sha(c, "main", compose_tree("vcompose"))
        text = wait_body(c, "shop-staging", ["version=vcompose", "marker=v1"], timeout=120)
        c.check(f"switch {round_}: quadlet to compose starts at the first poke",
                rc == 0 and "version=vcompose" in text and "marker=v1" in text,
                f"rc={rc} {ev(out, err, text)}")
        outside = "/srv/s2-outside"
        rc, out, err = c.vm.run(
            f"install -d -m 0777 {outside} && echo keep > {outside}/note.txt && "
            f"chmod 0666 {outside}/note.txt && runuser -u shop-staging -- sh -c "
            f"'echo own > {home}/own.txt && rm -rf {home}/extra && ln -sfn {outside} {home}/extra'",
            timeout=60)
        c.must(rc == 0, f"service writes in its home rc={rc}: {ev(out, err)}")
        if round_ == 2:
            R(c, "rm /var/lib/guarden/registry/shop-staging.source; "
                 f"echo 'project: old' > {home}/.guarden/service.staging.yml",
              "forget the copied files, as after an upgrade", timeout=30)
        rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v2", cfg="cfg2"))
        text = wait_body(c, "shop-staging", ["version=v2", "config=mode=cfg2"], timeout=120)
        c.check(f"switch {round_}: compose to quadlet starts at the first poke",
                rc == 0 and "version=v2" in text and "config=mode=cfg2" in text,
                f"rc={rc} {ev(out, err, text)}")
        old = "-e" if round_ == 2 else "! -e"
        rc, out, err = c.vm.run(
            f"test ! -e {home}/compose.yaml && test {old} {home}/old && "
            f"test ! -e {home}/.guarden/service.staging.yml && "
            f"grep -qx own {home}/own.txt && grep -qx keep {outside}/note.txt", timeout=30)
        c.check(f"switch {round_}: the dropped files known to be copied are gone, the service's "
                "own and a planted link's target stay", rc == 0, f"rc={rc} {ev(out, err)}")
        R(c, f"rm -f {home}/extra", "remove the planted link", timeout=30)


def plain_var(c):
    R(c, ["weedr", "secret", "set", "shop-staging", "API_TOKEN"], "plant staging token",
      input="tok-value-1\n", timeout=120)
    rc, out, err, _ = next_sha(c, "main", staging_tree())
    c.check("plain var poke rc", rc == 0, ev(out, err))
    text = wait_body(c, "shop-staging", ["plain=hello-1"])
    c.check("container plain var and exact token fingerprint",
            "plain=hello-1" in text and fp_line(text, "tokfp") == fingerprint("tok-value-1"),
            ev(text))


def plain_remove(c):
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v2", cfg="cfg2"))
    c.check("remove-var poke rc", rc == 0, ev(out, err))
    text = wait_body(c, "shop-staging", ["version=v2", "plain=none"], timeout=120)
    unit = cat(c, HOME + "shop-staging/home/.config/containers/systemd/web.container")
    blob = "/etc/guarden/creds/shop-staging/API_TOKEN.cred"
    rc2, out2, err2 = c.vm.run(["systemd-creds", "decrypt", "--with-key=host", blob], timeout=60)
    c.check("plain var and token request gone from unit, still serving; blob remains in creds",
            "plain=none" in text and not fp_line(text, "tokfp")
            and "Secret=API_TOKEN" not in unit and "Environment=PLAIN" not in unit
            and rc2 == 0 and out2.strip() == "tok-value-1", ev(text, unit, out2, err2))


def gate(c):
    rc, out, err, _ = next_sha(c, "release", make_tree("shop-production", "vprod", db=True))
    c.check("gated poke rc 0, gate explains waiting", rc == 0
            and ("credential gate" in out + err or "waiting" in out + err), ev(out, err))
    text = reg(c, "shop-production")
    c.check("gate blocked naming key",
            'state = "blocked"' in text and "DB_PASSWORD" in text, ev(text))
    rc, out, err = c.vm.run(["weedr", "service", "start", "shop-production"], timeout=120)
    exact = "weedr secret set shop-production DB_PASSWORD"
    c.check("start refuses gated naming key+exact plant command", rc == 1 and exact in out + err
            and "125" not in out + err and "Traceback" not in out + err, ev(out, err))
    R(c, ["weedr", "secret", "set", "shop-production", "DB_PASSWORD"], "plant example value",
      input="changeme\n", timeout=120)
    rc, out, err = c.vm.run(["weedr", "service", "start", "shop-production"], timeout=120)
    reason = re.search(r'reason = "[^"]*"', reg(c, "shop-production"))
    example_named = "changeme" in (out + err) or "example" in (out + err).lower()
    c.check("example value still blocked naming the example cause",
            rc == 1 and example_named and "125" not in out + err and "Traceback" not in out + err
            and reason and ("changeme" in reason.group(0) or "example" in reason.group(0).lower()),
            ev(out, err, reason.group(0) if reason else "no gate reason"))
    match = re.search(r"\[publication\]\nweb = (\d+)", reg(c, "shop-production"))
    rc = 1
    if match:
        rc, out, err = c.vm.run(["curl", "-fsS", "-m", "3",
                                 f"http://127.0.0.1:{match.group(1)}/"], timeout=30)
    c.check("publication known and production not serving while gated",
            bool(match) and rc != 0, f"publication={match.group(1) if match else 'MISSING'}")


def secretsdata(c, svc):
    path = HOME + f"{svc}/home/.local/share/containers/storage/secrets/filedriver/secretsdata.json"
    return cat(c, path)


def plant_start(c):
    rc, out, err = c.vm.run(["weedr", "secret", "set", "shop-production", "DB_PASSWORD"],
                            input="prod-secret-1\n", timeout=120)
    c.check("plant real secret", rc == 0 and "planted DB_PASSWORD" in out, ev(out, err))
    store = secretsdata(c, "shop-production")
    c.check("materialised synchronously on plant return (new value in, example out)",
            rc == 0 and b64("prod-secret-1") in store and b64("changeme") not in store,
            ev(store))
    blob = "/etc/guarden/creds/shop-production/DB_PASSWORD.cred"
    rc, out, err = c.vm.run(["stat", "-c", "%a", blob, "/etc/guarden/creds/shop-production"],
                            timeout=60)
    c.check("blob 0600 dir 0700", rc == 0 and out.split() == ["600", "700"], ev(out, err))
    rc, out, err = c.vm.run(["systemd-creds", "decrypt", "--with-key=host", blob], timeout=60)
    c.check("blob decrypts with host key to planted value",
            rc == 0 and out.strip() == "prod-secret-1", ev(out, err))
    rc, out, err = c.vm.run(["grep", "-rl", "prod-secret-1", "/etc/guarden", "/var/lib/guarden",
                             "/usr/lib/guarden"], timeout=300)
    c.check("no plaintext under guarden roots outside credential store",
            rc == 1 and not out.strip(), ev(out, err))
    R(c, ["weedr", "service", "start", "shop-production"], "production starts after plant",
      timeout=300)
    text = wait_body(c, "shop-production", ["version=vprod"])
    c.must("version=vprod" in text and fp_line(text, "dbfp") == fingerprint("prod-secret-1"),
           f"baseline fingerprint wrong, rotation has no known baseline: {ev(text)}")
    c.check("production serves exact secret fingerprint (baseline for rotation)",
            fp_line(text, "dbfp") == fingerprint("prod-secret-1"), ev(text))


def rotate(c):
    R(c, ["weedr", "secret", "set", "shop-production", "DB_PASSWORD"], "rotate secret",
      input="prod-secret-2\n", timeout=120)
    R(c, ["weedr", "service", "restart", "shop-production"], "restart after rotate", timeout=300)
    text = wait_body(c, "shop-production", ["version=vprod"])
    store = secretsdata(c, "shop-production")
    c.check("rotation: exact new fingerprint, old value gone from store",
            fp_line(text, "dbfp") == fingerprint("prod-secret-2")
            and b64("prod-secret-2") in store and b64("prod-secret-1") not in store,
            ev(text, store))
    rc, out, err, _ = next_sha(c, "release", make_tree("shop-production", "vprod2", db=True))
    c.check("gated redeploy poke rc", rc == 0, ev(out, err))
    text = wait_body(c, "shop-production", ["version=vprod2", "marker=vprod"], timeout=120)
    c.check("gated redeploy live, exact secret and marker kept",
            "version=vprod2" in text and "marker=vprod" in text
            and fp_line(text, "dbfp") == fingerprint("prod-secret-2"), ev(text))
    R(c, "rm -f /etc/guarden/creds/shop-production/DB_PASSWORD.cred",
      "remove prod db blob so the gate blocks again", timeout=60)
    rc, out, err, _ = next_sha(c, "release", make_tree("shop-production", "vprod3", db=True))
    text = wait_body(c, "shop-production", ["version=vprod2"], timeout=90)
    c.check("blocked redeploy leaves running production on old version",
            rc == 0 and "version=vprod2" in text and "vprod3" not in text
            and 'state = "blocked"' in reg(c, "shop-production"),
            f"rc={rc} {ev(out, err, text)}")
    R(c, ["weedr", "secret", "set", "shop-production", "DB_PASSWORD"],
      "restore prod db secret", input="prod-secret-2\n", timeout=120)
    R(c, ["weedr", "service", "restart", "shop-production"],
      "restart production after restore", timeout=300)
    text = wait_body(c, "shop-production", ["version=vprod3"], timeout=120)
    c.check("restored production serves vprod3 with exact secret",
            "version=vprod3" in text
            and fp_line(text, "dbfp") == fingerprint("prod-secret-2"), ev(text))


def worker_add(c):
    rc, out, err, _ = next_sha(c, "main", staging_tree(worker=True))
    c.check("worker poke rc", rc == 0, ev(out, err))
    units = HOME + "shop-staging/home/.config/containers/systemd"
    rc, out, err = c.vm.run(["find", units, "-maxdepth", "1", "-name", "shop.pod"], timeout=30)
    c.check("exactly the shop.pod unit", rc == 0 and len(out.splitlines()) == 1, ev(out, err))
    for name in ("web", "worker"):
        unit = cat(c, f"{units}/{name}.container")
        c.check(f"{name} in shop pod only", "Pod=shop.pod" in unit
                and "Network=" not in unit and "PublishPort=" not in unit, ev(unit))
    last = []

    def dial():
        rc2, out2, err2 = podman_as(c, "shop-staging", "exec", "shop-staging-worker",
                                    "wget", "-qO-", "http://127.0.0.1:8080/")
        last.append((rc2, out2, err2))
        return out2 if rc2 == 0 and "version=v2" in out2 else None
    text = c.wait_for(dial, timeout=120) or ""
    rc2, out2, err2 = last[-1] if last else (None, "", "")
    c.check("worker dials web in pod", "version=v2" in text,
            f"last rc={rc2} {ev(out2, err2, text)}")


def worker_remove(c):
    rc, out, err, _ = next_sha(c, "main", staging_tree())
    c.check("remove worker poke rc", rc == 0, ev(out, err))
    units = HOME + "shop-staging/home/.config/containers/systemd"
    rc1 = c.vm.run(["test", "!", "-e", f"{units}/worker.container"], timeout=30)[0]
    _, listing, _ = c.vm.run(["ls", units], timeout=30)
    c.check("worker unit file gone", rc1 == 0,
            f"test_rc={rc1} units dir: {' '.join(listing.split())}",
            defect="#20: removing a container does not prune its unit file" if rc1 != 0 else None)
    rc2, out, err = podman_as(c, "shop-staging", "ps", "-a", "--format", "{{.Names}}")
    listed = "shop-staging-worker" in out
    c.check("podman ps -a does not list the worker", rc2 == 0 and not listed, ev(out, err),
            defect="#20: removing a container from the source prunes its unit but leaves the "
                   "container listed (running) in the pod" if listed and rc2 == 0 else None)
    text = wait_body(c, "shop-staging", ["version=v2"])
    c.check("web still serves after worker removal", "version=v2" in text, ev(text))


def broken(c):
    ok0, before_info = info(c, "shop-staging")
    oki0, before_img = image_id(c, "shop-staging")
    match = re.search(r'deployed_sha = "([^"]+)"', reg(c, "shop-staging"))
    before_sha = match.group(1) if match else ""
    files = dict(staging_tree())
    files["Containerfile"] = BROKEN_FILE
    rc, out, err, _ = next_sha(c, "main", files)
    c.check("broken Containerfile poke refused rc=1 naming podman build",
            rc == 1 and "podman build" in out + err, f"rc={rc} {ev(out, err)}")
    rc, out, err, _ = next_sha(c, "main", make_tree(
        "shop-staging", "v2", plain="hello-1", cfg="cfg2", token=True, broken_manifest=True))
    c.check("broken manifest poke refused rc=2 naming boguskey",
            rc == 2 and "boguskey" in out + err, f"rc={rc} {ev(out, err)}")
    text = wait_body(c, "shop-staging", ["version=v2", "marker=v1"], timeout=90)
    c.check("old version serving, data intact",
            "version=v2" in text and "marker=v1" in text, ev(text))
    after_sha = re.search(r'deployed_sha = "([^"]+)"', reg(c, "shop-staging"))
    after_sha = after_sha.group(1) if after_sha else "none"
    c.check("deployed_sha unchanged", after_sha == before_sha and bool(before_sha),
            f"before={before_sha} after={after_sha}")
    ok1, after_info = info(c, "shop-staging")
    oki1, after_img = image_id(c, "shop-staging")
    c.check("container and :latest image unchanged by broken deploys",
            ok0 and ok1 and oki0 and oki1 and after_info == before_info
            and after_img == before_img,
            f"info ok={ok0}/{ok1} {before_info} -> {after_info}; image {before_img} -> {after_img}")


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
    saved = {f"{home}/.guarden/service.yml": cat(c, f"{home}/.guarden/service.yml"),
             f"{home}/.guarden/quadlet/web.container":
                 cat(c, f"{home}/.guarden/quadlet/web.container")}
    S["prod_hashes"] = {p: fingerprint(t) for p, t in saved.items()}
    wants = ".config/systemd/user/default.target.wants"
    R(c, f"sed -i 's|localhost/shop-web:latest|localhost/shop-web:edited|g' "
         f"{home}/.guarden/service.yml {home}/.guarden/quadlet/web.container && "
         f"sed -i 's|services/shop-production/home|services/shop-staging/home|g' "
         f"{home}/.guarden/quadlet/web.container && "
         f"sed -i '/^Environment=PLAIN=/d' {home}/.guarden/quadlet/web.container && "
         f"printf '\\nEnvironment=PLAIN=edited-2\\n' >> {home}/.guarden/quadlet/web.container && "
         f"rm -rf {home}/{wants} {HOME}shop-staging/home/{wants}",
      "edit source service tree", timeout=60)
    R(c, ["weedr", "service", "add", "shop-staging", "--from", "shop-production"],
      "service add rc", timeout=300)
    unit = HOME + "shop-staging/home/.config/containers/systemd/web.container"
    unit_text = cat(c, unit)
    image_line = next((ln for ln in unit_text.splitlines() if ln.startswith("Image=")), "none")
    c.check("edited image tag installed", "Image=localhost/shop-web:edited" in unit_text,
            f"unit Image line: {image_line}; expected Image=localhost/shop-web:edited")
    R(c, ["weedr", "service", "build", "shop-staging"], "build edited image", timeout=900)
    R(c, ["weedr", "service", "restart", "shop-staging"], "restart staging on edited source",
      timeout=300)
    text = wait_body(c, "shop-staging", ["plain=edited-2"], timeout=120)
    c.check("edited source serving", "plain=edited-2" in text, ev(text))
    restore_rcs = {p: c.vm.run(f"cat > {p}", input=t, timeout=60)[0] for p, t in saved.items()}
    c.check("production source files restored after add (all writes run)",
            all(rc == 0 for rc in restore_rcs.values()), str(restore_rcs))


def remove_readd(c):
    rc, out, err = c.vm.run(["weedr", "service", "remove", "shop-production"], timeout=120)
    text = wait_body(c, "shop-production", ["version=vprod3"], timeout=90)
    c.check("remove gated production refused naming gated track, still serving",
            rc == 1 and "gated" in out + err and "version=vprod3" in text,
            f"rc={rc} {ev(out, err, text)}")
    rc, out, err = c.vm.run(["weedr", "service", "remove", "shop-staging"], timeout=300)
    c.check("remove staging rc", rc == 0 and "removed shop-staging" in out, ev(out, err))
    rc_id = c.vm.run(["id", "-u", "shop-staging"], timeout=30)[0]
    rc_home = c.vm.run(["test", "!", "-e", HOME + "shop-staging"], timeout=30)[0]
    rc_reg = c.vm.run(["test", "!", "-e", "/var/lib/guarden/registry/shop-staging.toml"],
                      timeout=30)[0]
    gone = rc_id != 0 and rc_home == 0 and rc_reg == 0
    c.check("user, home, registry gone", gone,
            f"id_rc={rc_id} home_absent_rc={rc_home} registry_absent_rc={rc_reg}")
    rc, out, err = c.vm.run("find /var/lib/guarden/removed/shop-staging -name marker "
                            "-exec cat {} \\;", timeout=60)
    c.check("data set aside intact (v1)", rc == 0 and out.strip() == "v1", ev(out, err))
    rc, out, err = c.vm.run(["weedr", "service", "list"], timeout=120)
    aside_named = "removed:" in out and "shop-staging" in out.split("removed:")[-1]
    c.check("service list names the set-aside copy", rc == 0 and aside_named, ev(out, err))
    rc, out, err, _ = next_sha(c, "main", staging_tree())
    first = (rc, ev(out, err))
    symptom23 = rc != 0 and "sd-bus" in out + err
    c.check("first poke after re-add works unaided (#23)", rc == 0, ev(out, err),
            defect="#23: first poke after re-adding a removed service fails (recreated user's "
                   "manager not restarted by enable-linger, build sd-bus denied; planted "
                   "secret not materialised into the new store before start)"
            if symptom23 else None)
    if rc != 0:
        uid = c.vm.run(["id", "-u", "shop-staging"], timeout=30)[1].strip()
        c.vm.run(f"loginctl enable-linger shop-staging; systemctl start user@{uid}.service",
                 timeout=180)
        bus = c.wait_for(
            lambda: c.vm.run(["test", "-S", f"/run/user/{uid}/bus"], timeout=10)[0] == 0,
            timeout=120)
        brc, bout, berr = c.vm.run(["weedr", "service", "build", "shop-staging"], timeout=900)
        c.vm.run(["systemctl", "start", "guarden-creds-boot.service"], timeout=180)
        rc, out, err, _ = next_sha(c, "main", staging_tree())
        note = f"manual repair (manager start+build+creds-boot): bus={bool(bus)} build_rc={brc}"
        out, err = out + f" {note} {ev(bout, berr)}", err
    c.check("re-add poke rc after manual repair retry (#23 workaround)", rc == 0,
            ev(first[1] if first[0] else "", out, err))
    text = wait_body(c, "shop-staging", ["version=v2", "plain=hello-1"], timeout=180)
    c.check("re-added is a new service: it serves v2 on data seeded from production",
            "version=v2" in text and "plain=hello-1" in text and "marker=vprod" in text, ev(text))
    c.check("secret survives re-add without replant (exact fingerprint)",
            fp_line(text, "tokfp") == fingerprint("tok-value-1"), ev(text))
    blob = "/etc/guarden/creds/shop-staging/API_TOKEN.cred"
    rc, out, err = c.vm.run(["systemd-creds", "decrypt", "--with-key=host", blob], timeout=60)
    c.check("staging secret blob intact", rc == 0 and out.strip() == "tok-value-1", ev(out, err))


def revoke(c):
    unit = HOME + "shop-staging/home/.config/containers/systemd/web.container"
    paths = ["/var/lib/guarden/registry/shop-staging.toml", unit]
    def hash_paths():
        text = kit.hashed(c, "sha256sum " + " ".join(paths))
        return {ln.split()[-1]: ln.split()[0] for ln in text.splitlines() if ln.split()}

    before_h = hash_paths()
    pub = getattr(c, "pubkey", None) or Path(c.vm.workdir / "poke_key.pub").read_text().strip()
    rc, out, err = c.vm.run(["weedr", "project", "revoke", "shop", pub], timeout=120)
    c.check("revoke removes exactly one key line", rc == 0 and "revoked one key" in out,
            f"rc={rc} {ev(out, err)}")
    rc, out, err, _ = next_sha(c, "main", staging_tree())
    c.check("poke with revoked key refused at ssh auth (255, no unpack)",
            rc == 255 and "Permission denied" in err and "unpacked" not in out,
            f"rc={rc} {ev(out, err)}")
    after_h = hash_paths()
    c.check("registry and unit hashes untouched by revoked poke",
            after_h == before_h, f"before={before_h} after={after_h}")
    text = wait_body(c, "shop-staging", ["version=v2"], timeout=60)
    c.check("still serving after revoke", "version=v2" in text, ev(text))


def purge(c):
    rc, out, err = c.vm.run(["weedr", "service", "purge", "shop-staging"], input="", timeout=120)
    c.check("purge without terminal refused", rc == 1 and "needs a terminal" in out + err,
            ev(out, err))
    live = HOME + "shop-staging/state/data"
    rc_live, lst, lst_err = c.vm.run(["ls", "-a", live], timeout=30)
    c.check("volumes survive refused purge", rc_live == 0,
            f"ls {live} rc={rc_live}: {ev(lst, lst_err)}")
    for answer, label in (("", "end of input"), ("yes\n", "yes")):
        rc_a, out_a, err_a = c.vm.run(
            ["script", "-qec", shlex.join(["weedr", "service", "purge", "shop-staging"]),
             "/dev/null"], input=answer, timeout=300)
        alive = c.vm.run(["test", "-e", live], timeout=30)[0]
        c.check(f"purge answered with {label} refused rc=2, volumes survive",
                rc_a == 2 and "error:" in out_a + err_a and alive == 0,
                f"rc={rc_a} {ev(out_a, err_a)}")
    snap = c.vm.run("snapper --config shop-staging-data list 2>&1 | tail -n 8; "
                    "snapper list-configs 2>&1 | tail -n 8; "
                    f"ls -a {live}; test -d {live}/.snapshots && echo snapshots-present "
                    "|| echo snapshots-MISSING", timeout=120)[1]
    rc, out, err = c.vm.run(["script", "-qec", shlex.join(
        ["weedr", "service", "purge", "shop-staging"]), "/dev/null"],
        input="shop-staging\n", timeout=300)
    paths = (live, HOME + "shop-staging/bulk/chainstate", "/etc/snapper/configs/shop-staging-data")
    gone = all(c.vm.run(["test", "!", "-e", p], timeout=30)[0] == 0 for p in paths)
    destroyed = rc == 0 and "destroyed every volume" in out + err and gone
    symptom21 = (rc != 0 and "Deleting config failed" in out + err
                 and "snapshots-MISSING" in snap)
    c.check("purge destroys volumes and snapper config", destroyed, ev(out, err, snap),
            defect="#21: purge fails at snapper delete-config after remove+re-add: the reused "
                   "snapper config's recreated subvolume has no .snapshots directory"
            if symptom21 else None)
    text = wait_body(c, "shop-production", ["version=vprod3"], timeout=90)
    c.check("production untouched by purge (still serving)", "version=vprod3" in text, ev(text))
    if S.get("prod_hashes"):
        now = {p: fingerprint(cat(c, p)) for p in S["prod_hashes"]}
        c.check("production source hashes unchanged since before add_edit",
                now == S["prod_hashes"], f"before={S['prod_hashes']} now={now}")


STEPS = [
    ("setup install and grant", setup_host),
    ("2.2 first poke serves v1", first_poke),
    ("2.3 no-op redeploy unchanged", noop),
    ("2.3 concurrent pokes one waits", concurrent),
    ("2.4 code change serves v2", code_change),
    ("2.4 config change rendered and served", config_change),
    ("2.4 switch between quadlet and compose", source_switch),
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
