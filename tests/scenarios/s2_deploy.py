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
ADMIN_UNITS = "/etc/containers/systemd/users/"
PROD_CREDS = "/etc/guarden/creds/shop-production"
KEPT_CREDS = "/root/s2-kept-creds"
OVERLAPPING_ADDS = """
staged=/var/lib/guarden/render-source/shop-production
unit=/var/lib/guarden/services/shop-production/home/.guarden/quadlet/web.container
weedr service add shop-staging --from shop-production > /tmp/s2-first-add 2>&1 &
first=$!
trap 'kill -CONT $first 2>/dev/null' EXIT
held=
while [ -z "$held" ] && kill -0 $first 2>/dev/null; do
  sleep 0.01
  held=$(find $staged -name app.conf.j2 -size +0c 2>/dev/null | head -n 1)
done
kill -STOP $first && touch "$held.first" || { echo "no tree held"; cat /tmp/s2-first-add; exit 1; }
sed -i 's|services/shop-staging/home|services/twin-staging/home|g' $unit
weedr service add twin-staging --from shop-production; echo "second rc=$?"
[ -e "$held.first" ] && [ -s "$held" ] && echo "first tree kept"
kill -CONT $first
wait $first; echo "first rc=$?"
cat /tmp/s2-first-add; rm /tmp/s2-first-add
[ -z "$(ls -A $staged)" ] && echo "no tree left"
"""


def next_sha(c, ref, files):
    S["n"] += 1
    return poke(c, ref, files, f"{0xA1000 + S['n']:07x}")


def uid_of(c, svc):
    rc, out, err = c.vm.run(["id", "-u", svc], timeout=30)
    c.must(rc == 0 and out.strip().isdigit(), f"id -u {svc} rc={rc}: {ev(out, err)}")
    return out.strip()


def user_systemctl(c, svc, *args):
    return c.vm.run(["systemctl", "--user", "--machine", f"{svc}@", *args], timeout=60)[1].strip()


def web_after_boot(c, svc, want):
    uid = uid_of(c, svc)
    R(c, f"systemctl stop user@{uid}.service && systemctl start user@{uid}.service",
      f"restart the user manager of {svc}", timeout=300)
    booted = c.wait_for(lambda: user_systemctl(c, svc, "is-active", "default.target") == "active")
    c.must(booted, f"the user manager of {svc} never reached default.target")
    c.wait_for(lambda: user_systemctl(c, svc, "is-active", "web.service") == want, timeout=60)
    return user_systemctl(c, svc, "is-active", "web.service")


def staging_tree(worker=False):
    files = make_tree("shop-staging", "v2", plain="hello-1", cfg="cfg2", token=True, worker=worker)
    files[".guarden/quadlet/web.container"] += "\n[Service]\nRestart=always\n"
    return files


def first_poke(c):
    S["n"] += 1
    sha = f"{0xA1000 + S['n']:07x}"
    files = make_tree("shop-staging", "v1")
    tmpl = cat(c, "/home/ubuntu/guarden/src/guarden/templates/poke-workflow.yml.j2")
    line = re.search(r'"(poke \$REF [^"]+)"', tmpl)
    c.must(line, "the poke workflow template sends no poke command")
    remote = line.group(1).replace("$REF", "main").replace("$(git rev-parse HEAD)", sha)
    rc, out, err = local_run(c.vm.ssh_argv(c.vm.workdir / "poke_key", remote),
                             input=tree(files), timeout=2400)
    c.must(rc == 0, f"the poke command of the workflow template, {remote!r}, rc={rc}: "
                    f"{ev(out, err)}")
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
    edited = make_tree("shop-staging", "v1", plain="same-sha")
    rc, out, err, _ = poke(c, "main", edited, sha)
    unit = cat(c, HOME + "shop-staging/home/.guarden/quadlet/web.container")
    text = wait_body(c, "shop-staging", ["plain=same-sha"], timeout=120)
    c.check("an edited tree under the same sha is deployed",
            rc == 0 and "deployed shop-staging" in out and "PLAIN=same-sha" in unit
            and "plain=same-sha" in text, f"rc={rc} {ev(out, err, unit, text)}")
    rc, out, err, _ = poke(c, "main", edited, sha)
    c.check("the same sha and tree again says unchanged",
            rc == 0 and "unchanged shop-staging" in out, f"rc={rc} {ev(out, err)}")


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


def settled(c, *want):
    state = user_systemctl(c, "shop-staging", "is-active", "web.service")
    jobs = user_systemctl(c, "shop-staging", "list-jobs")
    c.check(f"the deploy returned when its unit was {' or '.join(want)}, with no job left (#44)",
            state in want and "web.service" not in jobs, f"state={state} jobs={ev(jobs)}")


def code_change(c):
    files = make_tree("shop-staging", "v2")
    files[".guarden/quadlet/web.container"] += "Exec=/no-such-program\n"
    rc, out, err, _ = next_sha(c, "main", files)
    settled(c, "failed", "inactive")
    c.check("a container that cannot start fails the deploy, which names it",
            rc == 1 and "web" in out + err, f"rc={rc} {ev(out, err)}")
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v2"))
    settled(c, "active")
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
    files = make_tree("shop-staging", "v2", template_root=True)
    files["templates/app.conf.j2"] = '{% include "templates/head.j2" %}domain={{ domain }}\n'
    files["templates/head.j2"] = "mode=cfg2 "
    rc, out, err, _ = next_sha(c, "main", files)
    c.check("config template at tree root renders at the deploy (#22)", rc == 0, ev(out, err))
    pin = f"{ADMIN_UNITS}{uid_of(c, 'shop-staging')}/shop.pod.d/50-guarden-keepid.conf"
    R(c, f"rm {pin}", "take away what a start writes", timeout=30)
    R(c, ["weedr", "service", "restart", "shop-staging"],
      "restart with an including config template at the tree root (#22)", timeout=300)
    text = wait_body(c, "shop-staging", ["config=mode=cfg2"], timeout=120)
    c.check("the restart wrote the keep-id line again and kept the config",
            cat(c, cfg).startswith("mode=cfg2") and "UserNS=keep-id" in cat(c, pin)
            and "config=mode=cfg2" in text, ev(text))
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
    files["Containerfile"] += "COPY . /all\n"
    files[".dockerignore"] = "old\n"
    files["extra/note.txt"] = "from the tree\n"
    files["old/deep/gone.txt"] = "from the tree\n"
    return files


def built_from_home(c):
    """The home holds the podman store beside the tree, a poke's staged tree does not."""
    R(c, ["weedr", "service", "build", "shop-staging"], "build from the home", timeout=900)
    rc, out, err = podman_as(c, "shop-staging", "run", "--rm", "--user", "root",
                             kit.image_ref(c, "shop-staging"), "find", "/all", "-maxdepth", "3")
    built = set(out.split())
    c.check("the image has the tree, without the podman store and what .dockerignore names",
            rc == 0 and {"/all/Containerfile", "/all/extra/note.txt"} <= built
            and not {"/all/old", "/all/.local/share/containers"} & built,
            f"rc={rc} {ev(' '.join(sorted(built)), err)}")


def linked_manifest(c):
    manifest, elsewhere = HOME + "shop-staging/home/.guarden/service.yml", "/root/s2-elsewhere.yml"
    R(c, f"install -m 0600 /dev/null {elsewhere} && echo '- [s2-marker' > {elsewhere} && "
         f"runuser -u shop-staging -- sh -c 'mv {manifest} {manifest}.kept && "
         f"ln -s {elsewhere} {manifest}'", "the service puts a link in place of its manifest",
      timeout=30)
    for verb in (["service", "gate"], ["secret", "list"], ["service", "build"]):
        rc, out, err = c.vm.run(["weedr", *verb, "shop-staging"], timeout=120)
        c.check(f"weedr {' '.join(verb)} reads no manifest through a link",
                rc == 1 and f"{manifest} is a symbolic link" in err
                and "s2-marker" not in out + err, f"rc={rc} {ev(out, err)}")
    R(c, f"mv -T {manifest}.kept {manifest} && rm {elsewhere}", "put the manifest back",
      timeout=30)
    planted = HOME + "shop-staging/home/.config/containers/systemd/-Hnowhere.container"
    R(c, ["runuser", "-u", "shop-staging", "--", "touch", planted],
      "the service puts a file of another name beside its units", timeout=30)
    rc, out, err = c.vm.run(["weedr", "service", "restart", "shop-staging"], timeout=300)
    text = wait_body(c, "shop-staging", ["version=v2"], timeout=120)
    c.check("a restart passes over a file whose name is no unit's, says so and leaves it",
            rc == 0 and "version=v2" in text and err.count("'-Hnowhere.container'") == 1
            and c.vm.run(["test", "-e", planted], timeout=30)[0] == 0,
            f"rc={rc} {ev(out, err, text)}")
    R(c, ["rm", planted], "take the file away", timeout=30)


def source_switch(c):
    home = HOME + "shop-staging/home"
    for round_ in (1, 2):
        rc, out, err, _ = next_sha(c, "main", compose_tree("vcompose"))
        text = wait_body(c, "shop-staging", ["version=vcompose", "marker=v1"], timeout=120)
        c.check(f"switch {round_}: quadlet to compose starts at the first poke",
                rc == 0 and "version=vcompose" in text and "marker=v1" in text,
                f"rc={rc} {ev(out, err, text)}")
        if round_ == 1:
            built_from_home(c)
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
    files = staging_tree()
    files[".guarden/service.yml"] += "pod:\n  name: shop-two\n"
    rc, out, err, _ = next_sha(c, "main", files)
    c.check("plain var poke rc", rc == 0, ev(out, err))
    units = HOME + "shop-staging/home/.config/containers/systemd"
    left = c.vm.run(["find", units, "-name", "*.pod", "-printf", "%f\n"], timeout=30)[1].split()
    pods = podman_as(c, "shop-staging", "pod", "ps", "--format", "{{.Name}}")[1].split()
    c.check("a renamed pod takes the old one's place",
            left == ["shop-two.pod"] and pods == ["systemd-shop-two"],
            f"units={left} pods={pods} {ev(out, err)}")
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


def unbuilt(c):
    """A first deploy whose build fails, twice: the tree is installed, the image is not there."""
    files = make_tree("shop-production", "vprod", db=True, template_root=True)
    files["Containerfile"] = BROKEN_FILE
    rc, out, err, sha = next_sha(c, "release", files)
    c.check("a first deploy with a broken build is refused", rc == 1
            and "podman build" in out + err, f"rc={rc} {ev(out, err)}")
    rc, out, err, _ = poke(c, "release", files, sha)
    c.check("the same commit after a failed build is built again (#82)", rc == 1
            and "podman build" in out + err, f"rc={rc} {ev(out, err)}")


def gate(c):
    unbuilt(c)
    rc, out, err, _ = next_sha(c, "release", make_tree("shop-production", "vprod", db=True,
                                                       template_root=True))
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
    for svc, weight in (("shop-production", 1000), ("shop-staging", 100)):
        lines = cat(c, f"{HOME}{svc}/home/.config/containers/systemd/web.container").splitlines()
        c.check(f"{svc} carries the weight of its track",
                f"CPUWeight={weight}" in lines and f"IOWeight={weight}" in lines,
                " ".join(ln for ln in lines if "Weight=" in ln))
    boot_links(c)


def self_links(c):
    """An old guarden linked `web -> web`. Both services run, and production's gate is closed."""
    wants = [f"{HOME}{svc}/home/.config/systemd/user/default.target.wants"
             for svc in ("shop-staging", "shop-production")]
    for directory in wants:
        R(c, f"rm -f {directory}/web.service && ln -s web {directory}/web",
          "plant an old boot link", timeout=30)
    R(c, ["soil", "install", "--apply"], "soil install over old boot links", timeout=900)
    left = [c.vm.run(["ls", directory], timeout=30)[1].split() for directory in wants]
    c.check("an old boot link becomes a right one, and none behind a closed gate",
            left == [["web.service"], []], str(left))


def boot_links(c):
    svc = "shop-production"
    link = f"{HOME}{svc}/home/.config/systemd/user/default.target.wants/web.service"

    def linked():
        return c.vm.run(["test", "-L", link], timeout=30)[0] == 0

    def plant(value):
        R(c, ["weedr", "secret", "set", svc, "DB_PASSWORD"], f"plant {value}",
          input=value + "\n", timeout=120)

    def verb(name, want=0):
        R(c, ["weedr", "service", name, svc], f"{name} answers {want}", want=want, timeout=300)

    c.check("a started service is linked for the boot", linked())
    plant("changeme")
    verb("start", want=1)
    state = user_systemctl(c, svc, "is-active", "web.service")
    c.check("a closed gate takes the boot link and leaves the running service",
            not linked() and state == "active", f"linked={linked()} web.service={state}")
    self_links(c)
    state = web_after_boot(c, svc, "inactive")
    c.check("a boot does not start a service behind a closed gate", state == "inactive", state)
    plant("prod-secret-1")
    verb("start")
    back = linked()
    state = web_after_boot(c, svc, "active")
    c.check("an open gate and a start bring it back at a boot", back and state == "active",
            f"linked={back} web.service={state}")
    verb("stop")
    back = linked()
    state = web_after_boot(c, svc, "inactive")
    c.check("a boot does not start a stopped service", not back and state == "inactive",
            f"linked={back} web.service={state}")
    verb("start")
    text = wait_body(c, svc, ["version=vprod"], timeout=120)
    c.check("started again it is linked and serves", linked() and "version=vprod" in text, ev(text))


def blobs_restored(c):
    R(c, f"rm -rf {PROD_CREDS} && mv {KEPT_CREDS}/old {PROD_CREDS}",
      "put a kept credential directory back without the verb", timeout=60)
    R(c, ["weedr", "service", "restart", "shop-production"],
      "restart production after the directory came back", timeout=300)
    text = wait_body(c, "shop-production", ["version=vprod3"], timeout=120)
    c.check("a restored credential directory is what the restarted service gets",
            fp_line(text, "dbfp") == fingerprint("prod-secret-1"), ev(text))
    R(c, f"cp -p {KEPT_CREDS}/new/DB_PASSWORD.cred {PROD_CREDS}/ && rm -r {KEPT_CREDS}",
      "put a kept blob back without the verb", timeout=60)
    unasked = f"{PROD_CREDS}/OLD_KEY.cred"
    R(c, ["install", "-m", "0600", "/dev/stdin", unasked], "a broken blob no unit asks for",
      input="not a credential\n", timeout=30)
    R(c, ["weedr", "service", "restart", "shop-production"],
      "restart production after the blob came back", timeout=300)
    R(c, ["rm", unasked], "take the broken blob away", timeout=30)
    text = wait_body(c, "shop-production", ["version=vprod3"], timeout=120)
    c.check("a restored blob is what the restarted service gets, and vprod3 is live",
            "version=vprod3" in text
            and fp_line(text, "dbfp") == fingerprint("prod-secret-2"), ev(text))


def rotate(c):
    R(c, f"install -d -m 0700 {KEPT_CREDS} && cp -a {PROD_CREDS} {KEPT_CREDS}/old",
      "keep the first credential blobs", timeout=60)
    R(c, ["weedr", "secret", "set", "shop-production", "DB_PASSWORD"], "rotate secret",
      input="prod-secret-2\n", timeout=120)
    R(c, ["weedr", "service", "restart", "shop-production"], "restart after rotate", timeout=300)
    text = wait_body(c, "shop-production", ["version=vprod"])
    store = secretsdata(c, "shop-production")
    c.check("rotation: exact new fingerprint, old value gone from store",
            fp_line(text, "dbfp") == fingerprint("prod-secret-2")
            and b64("prod-secret-2") in store and b64("prod-secret-1") not in store,
            ev(text, store))
    rc, out, err, _ = next_sha(c, "release", make_tree("shop-production", "vprod2", db=True,
                                                       template_root=True))
    c.check("gated redeploy poke rc", rc == 0, ev(out, err))
    text = wait_body(c, "shop-production", ["version=vprod2", "marker=vprod"], timeout=120)
    c.check("gated redeploy live, exact secret and marker kept",
            "version=vprod2" in text and "marker=vprod" in text
            and fp_line(text, "dbfp") == fingerprint("prod-secret-2"), ev(text))
    asks_more = make_tree("shop-production", "vprod3", db=True, template_root=True)
    asks_more[".guarden/.env.schema"] += (
        kit.SCHEMA_TOKEN.removeprefix(kit.SCHEMA_HEAD) + "//   @required\n")
    refused_deploy(c, "shop-production", "release", asks_more, ["version=vprod2"],
                   "weedr secret set shop-production API_TOKEN")
    rc, out, err = c.vm.run(["weedr", "service", "restart", "shop-production"], timeout=300)
    c.check("a restart is refused while the home asks for a missing credential",
            rc == 1 and "API_TOKEN" in out + err, f"rc={rc} {ev(out, err)}")
    state = web_after_boot(c, "shop-production", "active")
    text = wait_body(c, "shop-production", ["version=vprod2"], timeout=120)
    c.check("a boot after a deploy and a restart the gate refused runs the old version",
            state == "active" and "version=vprod2" in text, f"web.service={state} {ev(text)}")
    R(c, f"cp -a {PROD_CREDS} {KEPT_CREDS}/new && rm {PROD_CREDS}/DB_PASSWORD.cred",
      "remove prod db blob so the gate blocks again", timeout=60)
    rc, out, err, _ = next_sha(c, "release", make_tree("shop-production", "vprod3", db=True,
                                                       template_root=True))
    text = wait_body(c, "shop-production", ["version=vprod2"], timeout=90)
    c.check("blocked redeploy leaves running production on old version",
            rc == 0 and "version=vprod2" in text and "vprod3" not in text
            and 'state = "blocked"' in reg(c, "shop-production"),
            f"rc={rc} {ev(out, err, text)}")
    crashed(c, "shop-production", ["version=vprod2"], "a blocked gate")
    blobs_restored(c)


def admin_file(c):
    files = shlex.join(S["admin"])
    return c.vm.run(f"stat -c '%i %Y %a %u' {files}; sha256sum {files}", timeout=30)[1]


def worker_add(c):
    admin_units = ADMIN_UNITS + uid_of(c, "shop-staging")
    pin = f"{admin_units}/shop.pod.d/50-guarden-keepid.conf"
    pin_before = cat(c, pin)
    S["admin"] = [f"{admin_units}/{unit}.d/90-admin.conf" for unit in ("web.container", "shop.pod")]
    for path, text in zip(S["admin"], ("[Service]\nMemoryMax=512M\n",
                                       "[Pod]\nUserNS=keep-id:uid=10001,gid=10002\n"), strict=True):
        R(c, ["install", "-D", "-m", "0644", "/dev/stdin", path], f"the admin writes {path}",
          input=text, timeout=30)
    S["admin_before"] = admin_file(c)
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
    cap = user_systemctl(c, "shop-staging", "show", "-P", "MemoryMax", "web.service")
    c.check("the admin's cap is in effect", cap == str(512 << 20), f"MemoryMax={cap}")
    pid = info(c, "shop-staging")[1].split()[0]
    gid = c.vm.run(["id", "-g", "shop-staging"], timeout=30)[1].strip()
    mapped = c.vm.run(["cat", f"/proc/{pid}/gid_map"], timeout=30)[1]
    c.check("the admin's user namespace wins over guarden's pin",
            ["10002", gid, "1"] in [line.split() for line in mapped.splitlines()],
            f"gid={gid} {ev(mapped)}")
    c.check("a redeploy leaves the admin's files and guarden's pin alone",
            admin_file(c) == S["admin_before"] and cat(c, pin) == pin_before)


def worker_remove(c):
    units = HOME + "shop-staging/home/.config/containers/systemd"
    R(c, ["install", "-o", "shop-staging", "-m", "0600", "/dev/stdin", f"{units}/stray.container"],
      "a unit no manifest names", timeout=30,
      input=f"[Container]\nImage={kit.image_ref(c, 'shop-staging')}\n"
            "ContainerName=stray-own-name\nExec=sleep infinity\n")
    user_systemctl(c, "shop-staging", "daemon-reload")
    user_systemctl(c, "shop-staging", "start", "stray.service")
    names = podman_as(c, "shop-staging", "ps", "--format", "{{.Names}}")[1].split()
    c.must("stray-own-name" in names, f"the stray container does not run: {names}")
    rc, out, err, _ = next_sha(c, "main", staging_tree())
    c.check("remove worker poke rc", rc == 0, ev(out, err))
    rc1 = c.vm.run(f"test ! -e {units}/worker.container && test ! -e {units}/stray.container",
                   timeout=30)[0]
    _, listing, _ = c.vm.run(["ls", units], timeout=30)
    c.check("worker and stray unit files gone", rc1 == 0,
            f"test_rc={rc1} units dir: {' '.join(listing.split())}")
    rc2, out, err = podman_as(c, "shop-staging", "ps", "-a", "--format", "{{.Names}}")
    c.check("podman ps -a lists neither the worker nor the stray container",
            rc2 == 0 and "shop-staging-worker" not in out and "stray-own-name" not in out,
            ev(out, err))
    c.check("removing a container leaves the admin's files alone",
            admin_file(c) == S["admin_before"])
    text = wait_body(c, "shop-staging", ["version=v2"])
    c.check("web still serves after worker removal", "version=v2" in text, ev(text))
    _, before = info(c, "shop-staging")
    rc, out, err = podman_as(c, "shop-staging", "kill", "shop-staging-web")
    c.must(rc == 0, f"podman kill rc={rc}: {ev(out, err)}")
    text = wait_body(c, "shop-staging", ["version=v2"], timeout=60)
    ok, after = info(c, "shop-staging")
    c.check("the only container of a service restarts by itself after a kill (#88)",
            "version=v2" in text and ok and after != before, f"{before} -> {after} {ev(text)}")
    pause = user_systemctl(c, "shop-staging", "show", "-P", "RestartUSec", "web.service")
    c.check("it waits between two tries, so systemd does not give up on it (#88)",
            pause == "5s", pause)
    pod = ["pod", "ps", "-q"]
    kept = podman_as(c, "shop-staging", *pod)[1].strip()
    user_systemctl(c, "shop-staging", "stop", "web.service")
    c.check("the pod outlives its only container (#88)",
            bool(kept) and podman_as(c, "shop-staging", *pod)[1].strip() == kept, kept)
    R(c, ["weedr", "service", "start", "shop-staging"], "start it in a new pod", timeout=300)
    text = wait_body(c, "shop-staging", ["version=v2"], timeout=60)
    made = podman_as(c, "shop-staging", *pod)[1].strip()
    c.check("a start makes a pod that holds no container again (#88)",
            "version=v2" in text and made not in ("", kept), f"{kept} -> {made} {ev(text)}")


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
    unit = HOME + "shop-staging/home/.config/containers/systemd/web.container"
    for path, version in (("/usr/lib/guarden/modules/gate-traefik/module.toml", "vmodule"),
                          (unit, "v2")):
        R(c, f"cp -p {path} /root/s2-kept && sed -i '1i broken' {path}", f"break {path}",
          timeout=30)
        rc, out, err, _ = next_sha(c, "main", {**staging_tree(), "src/version.txt": f"{version}\n"})
        R(c, f"cp -p /root/s2-kept {path}", f"repair {path}", timeout=30)
        c.check(f"a deploy names the broken {path} (#38)",
                rc != 0 and path in out + err, f"rc={rc} {ev(out, err)}")
    text = wait_body(c, "shop-staging", ["version=v2", "marker=v1"], timeout=90)
    c.check("old version serving, data intact",
            "version=v2" in text and "marker=v1" in text, ev(text))
    after_sha = re.search(r'deployed_sha = "([^"]+)"', reg(c, "shop-staging"))
    after_sha = after_sha.group(1) if after_sha else "none"
    c.check("deployed_sha unchanged", after_sha == before_sha and bool(before_sha),
            f"before={before_sha} after={after_sha}")
    ok1, after_info = info(c, "shop-staging")
    oki1, after_img = image_id(c, "shop-staging")
    c.check("container and image unchanged by broken deploys",
            ok0 and ok1 and oki0 and oki1 and after_info == before_info
            and after_img == before_img,
            f"info ok={ok0}/{ok1} {before_info} -> {after_info}; image {before_img} -> {after_img}")
    named_volume(c)
    half_installed(c)


def named_volume(c):
    """Data of a time before the manifest declared the volume."""
    rc, out, err = podman_as(c, "shop-staging", "volume", "create", "legacy")
    c.must(rc == 0, f"podman volume create rc={rc}: {ev(out, err)}")
    kept = podman_as(c, "shop-staging", "volume", "inspect", "--format", "{{.Mountpoint}}",
                     "legacy")[1].strip() + "/kept"
    R(c, ["runuser", "-u", "shop-staging", "--", "tee", kept], "data in a podman volume",
      input="legacy-data\n", timeout=30)
    record = reg(c, "shop-staging")
    files = staging_tree()
    files[".guarden/service.yml"] = files[".guarden/service.yml"].replace(
        "state:\n  - data\n", "state:\n  - data\n  - legacy\n")
    files[".guarden/quadlet/web.container"] += "Volume=legacy:/legacy\n"
    rc, out, err, _ = next_sha(c, "main", files)
    c.check("a volume declared over a podman volume is refused, its data and the record kept",
            rc == 2 and "under another name" in out + err and reg(c, "shop-staging") == record
            and cat(c, kept) == "legacy-data\n", f"rc={rc} {ev(out, err)}")
    podman_as(c, "shop-staging", "volume", "rm", "legacy")


def crashed(c, svc, serves, after):
    """The container goes down, and systemd starts it again as it knows the unit."""
    _, before = info(c, svc)
    for verb in ("stop", "start"):
        R(c, ["systemctl", "--user", "--machine", f"{svc}@", verb, "web.service"],
          f"{verb} the unit of {svc} without guarden", timeout=120)
    text = wait_body(c, svc, serves, timeout=60)
    _, back = info(c, svc)
    c.check(f"a unit of {svc} that restarts after {after} runs the old image (#82)",
            all(line in text for line in serves) and back.split()[1:2] != before.split()[1:2]
            and back.split()[-1] == before.split()[-1], f"{before} -> {back} {ev(text)}")


def refused_deploy(c, svc, ref, files, serves, says):
    """A deploy the host refuses after the build: what ran is not touched, whatever failed."""
    _, before = info(c, svc)
    sha = re.search(r"deployed_sha = .*", reg(c, svc)).group(0)
    rc, out, err, _ = next_sha(c, ref, files)
    text = wait_body(c, svc, serves, timeout=60)
    ok, after = info(c, svc)
    record = reg(c, svc)
    c.check(f"a refused deploy of {svc} leaves the old container answering ({says}) (#78)",
            rc == 1 and ok and after == before and all(line in text for line in serves),
            f"rc={rc} {before} -> {after} {ev(out, err, text)}")
    c.check(f"it names the cause and the way out ({says}) (#78)",
            says in out + err and "what ran still runs" in out + err
            and "deploy again" in out + err and "restart it" not in out + err, ev(out, err))
    c.check(f"the record keeps the commit that runs, and says it is not done ({says}) (#78)",
            sha in record and "source_hash" not in record, ev(sha, record))
    crashed(c, svc, serves, f"a refused deploy ({says})")


def half_installed(c):
    c.check("a finished deploy records its source hash",
            "source_hash = " in reg(c, "shop-staging"), reg(c, "shop-staging"))
    blob = "/etc/guarden/creds/shop-staging/API_TOKEN.cred"
    R(c, f"cp -p {blob} /root/s2-token && echo 'not a credential' > {blob}", "break a credential",
      timeout=30)
    installed = re.compile(r"^(?:source_hash|deployed_sha|ingest) = .*$", re.M)
    before = installed.findall(reg(c, "shop-staging"))
    rc, out, err, _ = next_sha(c, "main", {**staging_tree(), "src/version.txt": "vblob\n"})
    text = wait_body(c, "shop-staging", ["version=v2", "marker=v1"], timeout=60)
    after = installed.findall(reg(c, "shop-staging"))
    c.check("a credential that does not decrypt stops the deploy, named, before the install",
            rc == 1 and "API_TOKEN" in out + err and "deploy again" in out + err
            and after == before and "version=v2" in text,
            f"{before} -> {after} rc={rc} {ev(out, err, text)}")
    R(c, f"mv /root/s2-token {blob}", "put the credential back", timeout=30)
    configs = HOME + "shop-staging/home/etc/app"
    R(c, ["chattr", "+i", configs], "make the install fail after it wrote the units", timeout=30)
    half = make_tree("shop-staging", "vhalf", plain="half", cfg="half", token=True)
    old = ["version=v2", "plain=hello-1", "config=mode=cfg2"]
    refused_deploy(c, "shop-staging", "main", half, old, "did not install")
    copied = cat(c, HOME + "shop-staging/home/src/version.txt").strip()
    c.check("the install failed half way, after the tree was copied", copied == "vhalf", copied)
    R(c, ["weedr", "service", "stop", "shop-staging"], "stop the service", timeout=300)
    pods = podman_as(c, "shop-staging", "pod", "ps", "-q")
    c.check("a stop leaves no pod (#88)", pods[0] == 0 and not pods[1].strip(), ev(*pods[1:]))
    rc, out, err, _ = next_sha(c, "main", half)
    state = user_systemctl(c, "shop-staging", "is-active", "web.service")
    c.check("a refused deploy of a stopped service leaves it stopped (#78)",
            rc == 1 and state != "active", f"rc={rc} web.service={state} {ev(out, err)}")
    R(c, ["chattr", "-i", configs], "let the install succeed again", timeout=30)
    for how, again in (
        ("start", lambda: R(c, ["weedr", "service", "start", "shop-staging"], "start it",
                            timeout=300)),
        ("restart", lambda: R(c, ["weedr", "service", "restart", "shop-staging"], "restart it",
                              timeout=300)),
        ("boot", lambda: web_after_boot(c, "shop-staging", "active")),
    ):
        again()
        text = wait_body(c, "shop-staging", old, timeout=120)
        c.check(f"a {how} after a refused deploy runs the old version (#82, #84)",
                all(line in text for line in old), ev(text))
    odd = HOME + "shop-staging/home/.guarden/quadlet/-odd.container"
    R(c, ["install", "-o", "shop-staging", "-m", "0600", "/dev/null", odd],
      "a unit file the install warns about", timeout=30)
    rc, out, err, _ = next_sha(c, "main", staging_tree())
    R(c, ["rm", odd], "take the odd unit file away", timeout=30)
    c.check("a deploy that succeeds shows what its install warned about (#79)",
            rc == 0 and "warning: skipping the unit entry '-odd.container'" in err, ev(out, err))
    text = wait_body(c, "shop-staging", ["version=v2", "marker=v1"], timeout=120)
    c.check("the last good tree is deployed again, not called unchanged",
            rc == 0 and "deployed shop-staging" in out and "version=v2" in text
            and "marker=v1" in text, f"rc={rc} {ev(out, err, text)}")
    tags = podman_as(c, "shop-staging", "images", "--format", "{{.Repository}}:{{.Tag}}")[1]
    c.check("no image of a refused deploy is left (#82)",
            [tag for tag in tags.split() if "/shop-web:" in tag]
            == [kit.image_ref(c, "shop-staging")], tags)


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
    R(c, f"sed -i 's|services/shop-production/home|services/shop-staging/home|g' "
         f"{home}/.guarden/quadlet/web.container && "
         f"printf '\\nEnvironment=PLAIN=edited-1\\n' >> {home}/.guarden/quadlet/web.container",
      "edit the source's environment only", timeout=60)
    ran = kit.image_ref(c, "shop-staging")
    R(c, ["weedr", "service", "add", "shop-staging", "--from", "shop-production"],
      "add the edited environment", timeout=600)
    R(c, ["weedr", "service", "restart", "shop-staging"], "restart it without a build",
      timeout=300)
    text = wait_body(c, "shop-staging", ["plain=edited-1", "version=v2"], timeout=120)
    c.check("an add that changes no image runs the one that is there",
            "plain=edited-1" in text and "version=v2" in text
            and kit.image_ref(c, "shop-staging") == ran, f"{ran} {ev(text)}")
    R(c, f"sed -i 's|localhost/shop-web:latest|localhost/shop-web:edited|g' "
         f"{home}/.guarden/service.yml {home}/.guarden/quadlet/web.container && "
         f"printf '\\nEnvironment=PLAIN=edited-2\\n' >> {home}/.guarden/quadlet/web.container",
      "edit source service tree", timeout=60)
    rc, out, err = c.vm.run(OVERLAPPING_ADDS, timeout=600)
    said = out.splitlines()
    c.check("two adds from one source at the same time both succeed (#22)",
            "first rc=0" in said and "second rc=0" in said, f"rc={rc} {ev(out, err)}")
    c.check("each add reads a tree of its own and leaves none",
            "first tree kept" in said and "no tree left" in said, ev(out, err))
    for svc in ("shop-staging", "twin-staging"):
        text = cat(c, f"{HOME}{svc}/home/.config/containers/systemd/web.container")
        conf = cat(c, f"{HOME}{svc}/home/etc/app/app.conf")
        c.check(f"{svc} has its own unit and the source's config from the root template",
                f"services/{svc}/home/etc/app:" in text and conf.startswith("mode=cfg1"),
                ev(text, conf))
    secret, homes = b64("prod-secret-2"), f"{HOME}shop-staging/home {HOME}twin-staging/home"
    rc, out, err = c.vm.run(f"grep -rlF {secret} {homes}", timeout=120)
    c.check("the source's secret is in its own store and in no copy",
            rc == 1 and not out and secret in secretsdata(c, "shop-production"), ev(out, err))
    R(c, ["weedr", "service", "remove", "twin-staging"], "remove the second copy", timeout=300)
    named = kit.image_ref(c, "shop-staging")
    c.check("edited image tag installed",
            re.fullmatch(r"localhost/shop-web:deploy-\w+-\w+-edited", named), named)
    R(c, ["weedr", "service", "build", "shop-staging"], "build edited image", timeout=900)
    R(c, ["weedr", "service", "restart", "shop-staging"], "restart staging on edited source",
      timeout=300)
    text = wait_body(c, "shop-staging", ["plain=edited-2", "config=mode=cfg1"], timeout=120)
    c.check("edited source serving", "plain=edited-2" in text and "config=mode=cfg1" in text,
            ev(text))
    restore_rcs = {p: c.vm.run(f"cat > {p}", input=t, timeout=60)[0] for p, t in saved.items()}
    c.check("production source files restored after add (all writes run)",
            all(rc == 0 for rc in restore_rcs.values()), str(restore_rcs))


def remove_readd(c):
    rc, out, err = c.vm.run(["weedr", "service", "remove", "shop-production"], timeout=120)
    text = wait_body(c, "shop-production", ["version=vprod3"], timeout=90)
    c.check("remove gated production refused naming gated track, still serving",
            rc == 1 and "gated" in out + err and "version=vprod3" in text,
            f"rc={rc} {ev(out, err, text)}")
    uid = uid_of(c, "shop-staging")
    accepts = "/etc/guarden/firewall/services/shop-staging.conf"

    def rules_of_uid():
        rules = kit.hashed(c, "iptables-legacy -S; iptables-legacy -t nat -S")
        return [ln for ln in rules.splitlines() if re.search(rf"--uid-owner {uid}\b", ln)]

    c.check("the running service has firewall rules", rules_of_uid()
            and c.vm.run(["test", "-f", accepts], timeout=30)[0] == 0, accepts)
    rc, out, err = c.vm.run(["weedr", "service", "remove", "shop-staging"], timeout=300)
    c.check("remove staging rc", rc == 0 and "removed shop-staging" in out, ev(out, err))
    left = rules_of_uid()
    c.check("no firewall rule is left for the uid", not left
            and c.vm.run(["test", "!", "-e", accepts], timeout=30)[0] == 0, "; ".join(left))
    _, kept, _ = c.vm.run(["find", ADMIN_UNITS + uid, "-type", "f"], timeout=30)
    c.check("only the admin's files outlive the service",
            admin_file(c) == S["admin_before"] and sorted(kept.split()) == sorted(S["admin"]), kept)
    parents = shlex.join(str(Path(path).parent) for path in S["admin"])
    R(c, f"rm {shlex.join(S['admin'])} && rmdir -p --ignore-fail-on-non-empty {parents}",
      "take the admin's files away", timeout=30)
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
    c.check("first poke after re-add works unaided (#23)", rc == 0, ev(out, err))
    text = wait_body(c, "shop-staging", ["version=v2", "plain=hello-1"], timeout=180)
    c.check("re-added is a new service: it serves v2 on data seeded from production",
            "version=v2" in text and "plain=hello-1" in text and "marker=vprod" in text, ev(text))
    c.check("secret survives re-add without replant (exact fingerprint)",
            fp_line(text, "tokfp") == fingerprint("tok-value-1"), ev(text))
    blob = "/etc/guarden/creds/shop-staging/API_TOKEN.cred"
    rc, out, err = c.vm.run(["systemd-creds", "decrypt", "--with-key=host", blob], timeout=60)
    c.check("staging secret blob intact", rc == 0 and out.strip() == "tok-value-1", ev(out, err))
    R(c, ["weedr", "service", "snapshot", "shop-staging"], "snapshot the new volume (#21)",
      timeout=120)
    numbers = [entry["number"] for entry in kit.snap_entries(c, "shop-staging-data")]
    c.must(numbers, "the snapshot of the new volume is not listed")
    marker = cat(c, f"{HOME}shop-staging/state/data/.snapshots/{numbers[-1]}/snapshot/data/marker")
    c.check("the snapshot holds the new volume's data", marker.strip() == "vprod", marker)
    snapshots, aside = f"{HOME}shop-staging/state/data/.snapshots", "/var/lib/guarden/s2-aside"
    R(c, ["mv", snapshots, aside], "a volume loses its snapshots directory", timeout=30)
    rc, out, err, _ = next_sha(c, "main", staging_tree())
    c.check("a poke of the same tree repairs the volume", rc == 0, f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "service", "snapshot", "shop-staging"], "snapshot the repaired volume",
      timeout=120)
    again = c.vm.run(["find", snapshots, "-mindepth", "1", "-maxdepth", "1"], timeout=30)[1].split()
    rc, out, err = c.vm.run(["cat", f"{aside}/{numbers[-1]}/snapshot/data/marker"], timeout=30)
    c.check("the repaired volume has one new snapshot, and the moved ones are untouched",
            len(again) == 1 and out.strip() == "vprod", f"new={again} {ev(out, err)}")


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
    rc, out, err = c.vm.run(
        ["script", "-qec", "weedr service purge shop-production", "/dev/null"],
        input="shop-production\n", timeout=300)
    kept = c.vm.run(["cat", HOME + "shop-production/state/data/data/marker"])[1].strip()
    c.check("purge of a gated service is refused before it asks, data kept",
            rc == 1 and "gated track" in out + err and "about to destroy" not in out + err
            and kept == "vprod", f"rc={rc} marker={kept} {ev(out, err)}")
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
    c.check("purge destroys volumes and snapper config (#21)", destroyed, ev(out, err, snap))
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
    ("2.4 manifest that is a link", linked_manifest),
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
