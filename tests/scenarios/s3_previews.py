import contextlib
import json
import re
import tomllib

from driver import tree
from kit import (
    HOST_TOML,
    IMAGE,
    R,
    cat,
    ev,
    finish_thread,
    image_ref,
    local_run,
    make_tree,
    podman_as,
    poke,
    reg,
    setup_host,
    snap_entries,
    spawn,
    wait_body,
)

S = {"n": 0}
ENVS = "main=staging,release=production,*=preview"
INSTANCES = "/var/lib/guarden/services/shop-preview/instances"


def new_sha():
    S["n"] += 1
    return f"{0xB2000 + S['n']:07x}"


def next_sha(c, ref, files):
    return poke(c, ref, files, new_sha())


def setup(c):
    toml = HOST_TOML.replace('alias = ""', 'alias = ""\ntunnel_domain = "tunnel.example.com"\n'
                                 'tunnel_auth = "token"')
    toml += "[swap]\nmax_gib = 1\n"
    setup_host(c, environments=ENVS, toml=toml)
    R(c, ["weedr", "module", "add", "cloudflared"], "module add cloudflared", timeout=300)
    R(c, ["weedr", "module", "add", "homepage"], "module add homepage for links", timeout=300)


def instances(c):
    try:
        doc = tomllib.loads(reg(c, "shop-preview"))
    except Exception as exc:
        c.must(False, f"registry shop-preview does not parse: {exc}: "
                      f"{ev(reg(c, 'shop-preview'))}")
    return doc.get("instances", {})


def inst_refs(c):
    return sorted(v.get("ref", "?") for v in instances(c).values())


def inst_body(c, ref):
    for inst in instances(c).values():
        if inst.get("ref") == ref:
            pub = inst.get("publication", {}).get("web")
            if pub:
                rc, out, err = c.vm.run(["curl", "-fsS", "-m", "5", f"http://127.0.0.1:{pub}/"],
                                        timeout=30)
                return out if rc == 0 else f"error rc={rc} curl pub={pub}: {ev(err, out)}"
    return f"error: no publication for instance {ref}; refs={inst_refs(c)}"


def wait_inst(c, ref, needles, timeout=180):
    def probe():
        text = inst_body(c, ref)
        return text if all(n in text for n in needles) else None
    return c.wait_for(probe, timeout=timeout) or inst_body(c, ref)


def routed(files, host="shop.example.com"):
    files = dict(files)
    files[".guarden/service.yml"] += ("routes:\n  - container: web\n    port: 8080\n"
                                      f"    host: {host}\n")
    return files


def preview_edge_path(ref):
    return f"/{ref.replace('/', '-')}/"


ECHO_SERVE = """#!/bin/sh
[ -e /data/marker ] || cat /srv/version.txt > /data/marker
[ -e /bulk/bulkmarker ] || printf 'bulk-%s\\n' "$(cat /srv/version.txt)" > /bulk/bulkmarker
cat > /tmp/echo.sh <<'EOS'
#!/bin/sh
prefix=none
while IFS= read -r line; do
  line=$(printf '%s' "$line" | tr -d '\\r')
  case "$line" in
    X-Forwarded-Prefix:*) prefix=$(printf '%s' "${line#*:}" | tr -d ' ') ;;
  esac
  [ -z "$line" ] && break
done
body=$(printf 'version=%s\\nmarker=%s\\nprefix=%s\\n' \\
  "$(cat /srv/version.txt)" "$(cat /data/marker)" "$prefix")
printf 'HTTP/1.1 200 OK\\r\\nContent-Type: text/plain\\r\\nConnection: close\\r\\n\\r\\n%s' "$body"
EOS
chmod +x /tmp/echo.sh
exec nc -lk -p 8080 -e /tmp/echo.sh
"""


def echo_tree(svc, version, **kw):
    files = make_tree(svc, version, **kw)
    files["src/serve.sh"] = ECHO_SERVE
    return files


def inst_dir(c, escaped):
    rc, out, err = c.vm.run(["ls", "-1", INSTANCES], timeout=30)
    hits = [ln.strip() for ln in out.splitlines() if ln.strip() == escaped]
    if len(hits) == 1:
        return hits[0]
    return "" if not hits else f"AMBIGUOUS {escaped}"


def snapshot(c, svc="shop-staging"):
    rc, out, err = c.vm.run(["weedr", "service", "snapshot", svc], timeout=300)
    match = re.search(r"@(\d+)", out)
    c.must(rc == 0 and match, f"snapshot {svc} rc={rc}: {ev(out, err)}")
    return int(match.group(1))


def staging(c):
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v1"))
    c.must(rc == 0, f"staging poke rc={rc}: {ev(out, err)}")
    text = wait_body(c, "shop-staging", ["version=v1", "marker=v1"])
    c.check("staging serves v1 with marker", "version=v1" in text and "marker=v1" in text,
            ev(text))
    num = snapshot(c)
    entries = snap_entries(c, "shop-staging-data")
    entry = next((e for e in entries if e.get("number") == num), {})
    S["snapA"], S["snapA_date"] = num, entry.get("date", "")
    c.check("routine snapshot A captured with a time for rollback",
            bool(S["snapA_date"]), f"num={num} date={S['snapA_date']!r}")


def preview_x(c):
    ref = "feat/x-y"
    rc, out, err, _ = next_sha(c, ref, routed(echo_tree("shop-preview", "vx", config=False,
                                                       worker=True)))
    c.check("preview x poke rc", rc == 0, ev(out, err))
    text = wait_inst(c, ref, ["version=vx", "marker=v1"])
    c.check("preview x serves vx on forked staging data (marker=v1)",
            "version=vx" in text and "marker=v1" in text, ev(text))
    refs = inst_refs(c)
    c.check("preview x registered alone", refs == [ref], str(refs))
    rc, out, err, _ = next_sha(c, "feat-x/y",
                               routed(make_tree("shop-preview", "vcol", config=False)))
    c.check("colliding branch feat-x/y refused at the same /feat-x-y path",
            rc == 2 and ref in out + err and "feat-x/y" in out + err
            and "/feat-x-y" in out + err, f"rc={rc} {ev(out, err)}")
    c.check("refused colliding branch did not register", inst_refs(c) == [ref],
            str(inst_refs(c)))
    R(c, ["soil", "sysctl", "--apply"], "sysctl apply (route_localnet for DNAT)",
      timeout=300)
    R(c, ["runuser", "-u", "guarden", "--", "/usr/lib/guarden/bin/roots", "sync"],
      "roots sync for edge routes", timeout=300)
    R(c, ["weedr", "service", "start", "traefik-production"], "edge starts", timeout=300)
    blob = "/etc/guarden/creds/shop-preview/GUARDEN_BASICAUTH.cred"
    rc, pw, err = c.vm.run(["systemd-creds", "decrypt", "--with-key=host", blob], timeout=60)
    c.must(rc == 0 and pw.strip(), f"preview basicauth blob decrypt rc={rc}: {ev(err, pw)}")
    pw = pw.strip()

    seen_edge = {}

    def edge(path, auth=False, host="preview.shop.example.com"):
        argv = ["curl", "-sk", "-o", "-", "-w", "\n%{http_code}", "-m", "12",
                "--resolve", f"{host}:443:{c.vm.addr}", f"https://{host}{path}"]
        if auth:
            argv.insert(2, f"shop-preview:{pw}")
            argv.insert(2, "-u")
        rc2, out2, err2 = local_run(argv, timeout=60)
        body, _, code = out2.rpartition("\n")
        seen_edge.update(rc=rc2, code=code.strip(), err=err2.strip())
        return code.strip(), body, rc2

    def no_login_401():
        code, _body, _rc = edge(preview_edge_path(ref))
        return code == "401"

    c.check("preview via edge: 401 without login",
            bool(c.wait_for(no_login_401, timeout=120)), f"last={seen_edge}")

    def vx_via_edge():
        code, body, _rc = edge(preview_edge_path(ref), auth=True)
        return body if code == "200" and "version=vx" in body else None

    seen = c.wait_for(vx_via_edge, timeout=120)
    c.check("preview via edge with login serves vx", seen is not None,
            f"last={seen_edge} {ev(seen or '')}")
    code, body, _rc = edge(preview_edge_path(ref) + "cgi-bin/echo", auth=True)
    c.check("dashed preview receives X-Forwarded-Prefix /feat-x-y",
            code == "200" and "prefix=/feat-x-y" in body,
            f"code={code} {ev(body)}")
    code, body, _rc = edge("/feat/x-y/", auth=True)
    c.check("old raw path /feat/x-y/ is no longer served",
            code == "404" and "version=vx" not in body, f"code={code} {ev(body)}")
    code, body, _rc = edge("/feat-x-y2/", auth=True)
    c.check("sibling path /feat-x-y2/ not captured by preview x route",
            code == "404" and "version=vx" not in body, f"code={code} {ev(body)}")
    rc, out, err, sha = next_sha(c, "dot.x",
                                 routed(echo_tree("shop-preview", "vdot", config=False)))
    c.check("preview dot.x poke rc", rc == 0, ev(out, err))

    def dot_via_edge():
        code, body, _rc = edge("/dot.x/", auth=True)
        return code == "200" and "version=vdot" in body

    c.check("preview dot.x served under its own path", bool(c.wait_for(dot_via_edge, timeout=120)),
            f"last={seen_edge}")
    code, body, _rc = edge("/dotAx/", auth=True)
    c.check("the dot in the path is a dot: /dotAx/ answers 404", code == "404",
            f"code={code} {ev(body)}")
    rc, out, err = c.vm.run(["weedr", "service", "ingest", "shop-preview/bad`ref",
                             "--from", "poke", f"shop@{sha}"], timeout=300)
    c.check("a ref with a backtick is refused and not registered",
            rc == 2 and "backtick" in out + err and inst_refs(c) == ["dot.x", ref],
            f"rc={rc} refs={inst_refs(c)} {ev(out, err)}")
    R(c, ["runuser", "-u", "guarden", "--", "/usr/lib/guarden/bin/roots", "sync"],
      "roots sync after the refused ref", timeout=300)
    c.check("the other previews keep answering", bool(vx_via_edge()) and dot_via_edge(),
            f"last={seen_edge}")
    rc, out, err, _ = next_sha(c, "dot.x", routed(
        echo_tree("shop-preview", "vnext", config=False), host="next.example.com"))
    c.check("preview dot.x with a renamed route host: poke rc", rc == 0, ev(out, err))

    def renamed_via_edge():
        code, body, _rc = edge("/dot.x/", auth=True, host="preview.next.example.com")
        return code == "200" and "version=vnext" in body

    c.check("the renamed preview answers on its new host",
            bool(c.wait_for(renamed_via_edge, timeout=120)), f"last={seen_edge}")
    R(c, ["runuser", "-u", "guarden", "--", "/usr/lib/guarden/bin/roots", "sync"],
      "roots sync after the rename", timeout=300)
    c.check("the preview that kept its host still answers after roots sync",
            bool(c.wait_for(vx_via_edge, timeout=30)),
            f"last={seen_edge} {ev(cat(c, '/var/lib/guarden/edge/dynamic/shop-preview.yml'))}")
    code, body, _rc = edge("/dot.x/", auth=True)
    c.check("the renamed preview is gone from its old host", code == "404",
            f"code={code} {ev(body)}")
    rc, out, err = local_run(c.vm.ssh_argv(c.vm.workdir / "poke_key", "drop dot.x"), timeout=300)
    c.check("drop dot.x takes its own route host along and no other",
            rc == 0 and inst_refs(c) == [ref] and "next.example.com" not in reg(c, "shop-preview")
            and bool(vx_via_edge()),
            f"rc={rc} refs={inst_refs(c)} last={seen_edge} {ev(out, err, reg(c, 'shop-preview'))}")
    R(c, ["runuser", "-u", "guarden", "--", "/usr/lib/guarden/bin/twig", "sync"],
      "twig sync for dashboard links", timeout=300)
    links = cat(c, "/var/lib/guarden/shared/dashboard/links.yml")
    c.check("dashboard links show the dashed preview under the same slug",
            "preview.shop.example.com/feat-x-y" in links, ev(links))
    R(c, ["weedr", "expose", "set", "shop-preview", "tunnel"],
      "expose preview service to tunnel", timeout=300)
    R(c, ["runuser", "-u", "guarden", "--", "/usr/lib/guarden/bin/roots", "sync"],
      "roots sync after tunnel exposure", timeout=300)
    dyn = cat(c, "/var/lib/guarden/edge/dynamic/shop-preview.yml")
    c.check("dashed preview router on warpsecure carries the slug",
            "warpsecure" in dyn and "Path(`/feat-x-y`)" in dyn
            and "PathPrefix(`/feat-x-y/`)" in dyn and "/feat/x-y" not in dyn,
            ev(dyn))
    rc, out = over_tunnel(c, "feat-x-y")
    c.check("dashed preview works via warpsecure with X-Forwarded-Prefix",
            rc == 0 and "version=vx" in out and "prefix=/feat-x-y" in out,
            f"rc={rc} {ev(out)}")
    private_preview(c)


def private_preview(c):
    dynamic = "/var/lib/guarden/edge/dynamic/shop-preview.yml"
    R(c, ["weedr", "expose", "set", "shop-preview", "loopback"], "previews go private",
      timeout=300)
    rc, out, err, _ = next_sha(c, "late",
                               routed(echo_tree("shop-preview", "vlate", config=False)))
    c.check("a preview is deployed while its service is private", rc == 0, ev(out, err))
    c.check("no preview keeps its route when another one is deployed in private",
            c.vm.run(["test", "!", "-e", dynamic], timeout=30)[0] == 0)
    rc, out, err, _ = next_sha(c, "feat/x-y", routed(
        echo_tree("shop-preview", "vx", config=False, worker=True)))
    c.must(rc == 0, f"deploy preview x in private rc={rc}: {ev(out, err)}")
    R(c, ["weedr", "expose", "set", "shop-preview", "tunnel"], "previews are exposed again",
      timeout=300)
    answers = {}

    def both():
        answers.update({path: over_tunnel(c, path)[1] for path in ("feat-x-y", "late")})
        return "version=vx" in answers["feat-x-y"] and "version=vlate" in answers["late"]

    c.check("a preview deployed in private is reached as soon as it is exposed",
            bool(c.wait_for(both, timeout=120)), ev(str(answers)))
    rc, out, err = local_run(c.vm.ssh_argv(c.vm.workdir / "poke_key", "drop late"), timeout=300)
    c.must(rc == 0, f"drop late rc={rc}: {ev(out, err)}")


def over_tunnel(c, path):
    warp = re.search(r"^warpsecure = (\d+)$", reg(c, "traefik-production"), re.M)
    c.must(warp, f"edge registry has no warpsecure publication: {ev(reg(c, 'traefik-production'))}")
    rc, out, err = c.vm.run(["curl", "-sSk", "-m", "12", "-H", "Host: preview.shop.example.com",
                             f"https://127.0.0.1:{warp.group(1)}/{path}/cgi-bin/echo"],
                            timeout=60)
    return rc, out + err


def preview_y(c):
    files = make_tree("shop-preview", "vy", config=False)
    rc, out, err, sha = next_sha(c, "feature/y", files)
    c.check("preview y poke rc", rc == 0, ev(out, err))
    text = wait_inst(c, "feature/y", ["version=vy", "marker=v1"])
    c.check("preview y serves vy on forked staging data",
            "version=vy" in text and "marker=v1" in text, ev(text))
    rc, out, err = podman_as(c, "shop-preview", "ps", "--format", "{{.Names}}")

    def find_web(tail):
        for ln in out.splitlines():
            ln = ln.strip()
            if ln.startswith("shop-preview-web-"):
                try:
                    ref = bytes.fromhex(ln[len("shop-preview-web-"):]).decode()
                except ValueError:
                    continue
                if ref.endswith(tail):
                    return ln
        return ""
    xname = find_web("feat\\x2fx\\x2dy")
    c.check("preview x container discovered", rc == 0 and bool(xname), ev(out, err))
    mirror = ("/var/lib/guarden/services/shop-preview/home/.config/containers/systemd/"
              "worker-feat\\x2fx\\x2dy.container")
    c.check("a container only preview x has outlives the deploy of y",
            xname.replace("-web-", "-worker-") in out.split()
            and c.vm.run(["test", "-f", mirror], timeout=30)[0] == 0, ev(out))
    rc, out, err = podman_as(c, "shop-preview", "exec", xname, "sh", "-c",
                             "printf only-x > /data/only-x")
    xdir, ydir = inst_dir(c, "feat\\x2fx\\x2dy"), inst_dir(c, "feature\\x2fy")
    xpath = f"{INSTANCES}/{xdir}/state/data/data/only-x"
    ypath = f"{INSTANCES}/{ydir}/state/data/data/only-x"
    got = cat(c, xpath) if xdir else "no-x-dir"
    missing = c.vm.run(["test", "!", "-e", ypath], timeout=30)[0] if ydir else 1
    c.check("previews have separate data (only-x in x volume, absent in y)",
            rc == 0 and got.strip() == "only-x" and missing == 0,
            f"exec_rc={rc} {ev(out, err)} xdir={xdir} got={got!r} ydir={ydir} "
            f"missing_rc={missing}")
    R(c, ["weedr", "service", "restart", "shop-preview/feat/x-y"], "restart preview x", timeout=300)
    text = wait_inst(c, "feat/x-y", ["version=vx"], timeout=60)
    c.check("a restart of preview x after the deploy of y runs the image of x (#83)",
            "version=vx" in text, ev(text))
    before_own_names(c, files, sha)
    code, body = over_tunnel(c, "feat-x-y")
    c.check("preview x keeps its route beside a preview that declares none",
            code == 0 and "version=vx" in body, f"rc={code} {ev(body)}")
    tree = "/var/lib/guarden/services/shop-preview"
    rc, out, err = c.vm.run(["find", tree, "-xdev", "-uid", "0"], timeout=120)
    foreign = [p for p in out.splitlines() if ".snapshots" not in p.split("/")]
    c.check("root owns nothing but .snapshots in the preview service's tree",
            rc == 0 and not foreign, f"rc={rc} {ev(err)} root-owned={foreign[:10]}")


def before_own_names(c, files, sha):
    """Preview y as a guarden before #83 left it: its unit names the declared reference."""
    home = "/var/lib/guarden/services/shop-preview"
    units = [f"{home}/home/.config/containers/systemd/web-feature\\x2fy.container",
             f"{home}/home/feature\\x2fy/.config/containers/systemd/web.container"]
    own = image_ref(c, "shop-preview", "web-feature\\x2fy")
    rc, out, err = podman_as(c, "shop-preview", "tag", own, IMAGE)
    c.must(rc == 0, f"tag {IMAGE} rc={rc}: {ev(out, err)}")
    for unit in units:
        R(c, ["sed", "-i", f"s#^Image=.*#Image={IMAGE}#", unit], "the unit of an older guarden")
    R(c, ["weedr", "service", "restart", "shop-preview/feature/y"], "restart the old preview",
      timeout=300)
    text = wait_inst(c, "feature/y", ["version=vy"], timeout=60)
    c.check("a preview of an older guarden restarts before its next deploy (#83)",
            "version=vy" in text, ev(text))
    rc, out, err, _ = poke(c, "feature/y", files, sha)
    text = wait_inst(c, "feature/y", ["version=vy"], timeout=60)
    c.check("the next deploy, of the same commit even, gives it an image of its own (#83)",
            rc == 0 and "version=vy" in text
            and image_ref(c, "shop-preview", "web-feature\\x2fy") == own, ev(out, err, text))


def rollback(c):
    c.must(S.get("snapA_date"), "snapshot A date missing; staging step must capture it")
    rc, out, err = podman_as(c, "shop-staging", "exec", "shop-staging-web", "sh", "-c",
                             "printf rollback-proof > /data/proof2")
    c.check("write proof2 into staging data", rc == 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "rollback", "shop-staging", "--to",
                             S["snapA_date"]], timeout=600)
    c.check("rollback to snapshot A time rc=0", rc == 0, f"rc={rc} {ev(out, err)}")
    proof = "/var/lib/guarden/services/shop-staging/state/data/data/proof2"
    gone = c.vm.run(["test", "!", "-e", proof], timeout=30)[0]
    marker = cat(c, "/var/lib/guarden/services/shop-staging/state/data/data/marker")
    c.check("proof2 gone after rollback, marker back to v1",
            gone == 0 and marker.strip() == "v1", f"test_rc={gone} marker={marker!r}")
    R(c, ["weedr", "service", "start", "shop-staging"], "start staging after rollback",
      timeout=300)
    text = wait_body(c, "shop-staging", ["version=v1", "marker=v1"], timeout=120)
    c.check("staging serves v1 after rollback", "version=v1" in text and "marker=v1" in text,
            ev(text))
    ctext = inst_body(c, "c")
    c.check("preview c unaffected by staging rollback", "version=vc" in ctext, ev(ctext))
    rc, out, err, _ = next_sha(c, "r", make_tree("shop-preview", "vr", config=False))
    c.check("the next preview poke after a rollback rc=0 (#27)", rc == 0, f"rc={rc} {ev(out, err)}")
    text = wait_inst(c, "r", ["version=vr", "marker=v1"])
    absent = c.vm.run(["test", "!", "-e", f"{INSTANCES}/r/state/data/data/proof2"], timeout=30)[0]
    c.check("that preview is created from the rolled-back data",
            "version=vr" in text and "marker=v1" in text and absent == 0,
            f"absent_rc={absent} {ev(text)}")


def pin_cleanup(c):
    before = snap_entries(c, "shop-staging-data")
    base_nums = [e.get("number") for e in before]
    for i in range(12):
        R(c, ["snapper", "-c", "shop-staging-data", "create", "--cleanup-algorithm", "number",
              "--description", f"s3 pin probe {i}"], f"number snapshot {i}", timeout=300)
    entries = snap_entries(c, "shop-staging-data")
    new_nums = sorted(e.get("number") for e in entries if e.get("number") not in base_nums)
    c.must(len(new_nums) == 12, f"expected 12 new number snapshots, got {new_nums}")
    n1, n2, n3 = new_nums[0], new_nums[1], new_nums[-1]
    sid = f"shop-staging:data@{n1}"
    rc, out, err = c.vm.run(["stakes", "pin", sid, "pinned oldest for S3 cleanup"], timeout=120)
    c.check("stakes pin oldest number snapshot", rc == 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "pin", "sync"], timeout=300)
    c.check("pin sync marks snapshot", rc == 0, f"rc={rc} {ev(out, err)}")
    entries = snap_entries(c, "shop-staging-data")
    n1_entry = next((e for e in entries if e.get("number") == n1), {})
    marks = str((n1_entry.get("userdata") or {}).get("important", ""))
    c.check("pin sync marks pinned snapshot important=yes", marks == "yes",
            f"n1={n1_entry}")
    R(c, ["snapper", "--config", "shop-staging-data", "set-config", "NUMBER_MIN_AGE=0"],
      "set NUMBER_MIN_AGE=0 so fresh snapshots are reapable", timeout=120)
    R(c, ["snapper", "-c", "shop-staging-data", "cleanup", "number"], "snapper cleanup number",
      timeout=300)
    effective = c.vm.run(["snapper", "-c", "shop-staging-data", "get-config"], timeout=120)[1]
    entries = snap_entries(c, "shop-staging-data")
    nums = [e.get("number") for e in entries]
    n1_after = next((e for e in entries if e.get("number") == n1), {})
    important = str((n1_after.get("userdata") or {}).get("important", ""))
    c.check("pinned snapshot survives cleanup important after cleanup run",
            n1 in nums and important == "yes", f"nums={nums} n1={n1_after}")
    c.check("number cleanup reaps oldest unpinned snapshot", n2 not in nums and n3 in nums,
            f"nums={nums} get-config: "
            f"{[ln.strip() for ln in effective.splitlines() if 'NUMBER' in ln or 'CLEANUP' in ln]}")


def snapperd_forgets(c):
    R(c, ["systemctl", "stop", "snapperd"], "snapperd ends, as it does after a minute without work",
      timeout=60)


def name_as_before_59(c):
    """The configuration of feature/y as a guarden before #59 left it: snapper lost the name."""
    snapperd_forgets(c)
    script = (
        "cd /etc/snapper/configs && mv 'shop-preview-feature+2fy-data' "
        "'shop-preview-feature\\x2fy-data' && "
        "sed -i -E 's/ ?shop-preview-feature\\+2fy-data//' /etc/default/snapper && "
        "! grep -q feature /etc/default/snapper"
    )
    rc, out, err = c.vm.run(script, timeout=30)
    c.must(rc == 0, f"could not give feature/y its old configuration name: {ev(out, err)}")


def escaped_configs(c):
    return c.vm.run("ls /etc/snapper/configs | grep -F '\\' || true", timeout=30)[1].split()


def cap(c):
    rc, out, err, _ = next_sha(c, "b", make_tree("shop-preview", "vb", config=False))
    c.check("preview b poke rc", rc == 0, ev(out, err))
    snapperd_forgets(c)
    rc, out, err, _ = next_sha(c, "c", make_tree("shop-preview", "vc", config=False))
    c.check("preview c poke rc", rc == 0, ev(out, err))
    refs = inst_refs(c)
    c.check("cap=3 evicts oldest: refs are exactly y,b,c", refs == ["b", "c", "feature/y"],
            str(refs))
    xdir = inst_dir(c, "feat\\x2fx\\x2dy")
    c.check("evicted x instance dir gone", xdir == "", f"xdir={xdir!r}")
    for ref, ver in (("feature/y", "vy"), ("b", "vb"), ("c", "vc")):
        text = wait_inst(c, ref, [f"version={ver}"], timeout=120)
        c.check(f"preview {ref} still serves {ver}", f"version={ver}" in text, ev(text))


@contextlib.contextmanager
def held_lock(c, name):
    """One of guarden's locks, held by another process until the block ends."""
    lock, unit = f"/run/guarden/locks/{name}.lock", "guarden-s3-lockholder"
    rc, out, err = c.vm.run(["systemd-run", f"--unit={unit}", "--collect", "--uid=guarden",
                             "/usr/bin/flock", lock, "sleep", "900"], timeout=60)
    c.must(rc == 0, f"lock holder start rc={rc}: {ev(out, err)}")
    try:
        c.must(c.wait_for(lambda: c.vm.run(["flock", "-n", lock, "true"], timeout=30)[0] == 1,
                          timeout=60), f"{lock} never held")
        yield
    finally:
        c.vm.run(["systemctl", "stop", unit], timeout=60)


def queue_order(c):
    """One build lane, held by a deploy of preview c that waits on its deploy lock."""
    furrow = ["runuser", "-u", "guarden", "--", "/usr/lib/guarden/bin/furrow"]
    pokes, threads, seen = {}, [], {}

    def requests():
        rc, out, err = c.vm.run([*furrow, "queue", "list", "--json"], timeout=60)
        seen["last"] = f"rc={rc} {ev(out, err)}"
        return json.loads(out)["requests"] if rc == 0 else []

    def waiting():
        return [r["service"] for r in requests() if r["state"] == "queued"]

    def send(service, ref, files):
        sha = pokes[service] = new_sha()
        threads.append((f"{ref} poke", *spawn(lambda: poke(c, ref, files, sha))))

    with held_lock(c, "deploy-shop-preview-c"):
        send("lane", "c", make_tree("shop-preview", "vc", config=False))
        c.must(c.wait_for(lambda: any(r["sha"] == pokes["lane"] and r["state"] == "building"
                                      for r in requests()), timeout=120),
               f"preview c never took the build lane: {seen}")
        for service, ref, files in (
                ("shop-preview", "b", make_tree("shop-preview", "vb", config=False)),
                ("shop-staging", "main", make_tree("shop-staging", "v1")),
                ("shop-production", "release", make_tree("shop-production", "vp"))):
            send(service, ref, files)
            c.must(c.wait_for(lambda service=service: service in waiting(), timeout=120),
                   f"{service} never queued: {seen}")
        order = waiting()
        c.check("queued preview, staging, production; waiting by track weight",
                order == ["shop-production", "shop-staging", "shop-preview"], f"{order} {seen}")
        threads.append(("deploy --now", *spawn(lambda: c.vm.run(
            [*furrow, "deploy", "shop-preview/b", "--from", "poke",
             f"shop@{pokes['shop-preview']}", "--now"], timeout=900))))
        want = ["shop-preview", "shop-production", "shop-staging"]
        c.check("--now moves one request first and no other",
                bool(c.wait_for(lambda: waiting() == want, timeout=60)), f"want={want} {seen}")
    for what, thread, box in threads:
        rc, out, err, *_ = finish_thread(c, thread, box, 900, what)
        c.check(f"{what} finishes once the lane is free", rc == 0, f"rc={rc} {ev(out, err)}")
    left = [r for r in requests() if r["sha"] in pokes.values()]
    c.check("no request of the four is left in the queue",
            seen["last"].startswith("rc=0") and not left, f"{left} {seen}")
    for svc, needles in (("shop-production", ["version=vp"]),
                         ("shop-staging", ["version=v1", "marker=v1"])):
        text = wait_body(c, svc, needles)
        c.check(f"{svc} answers after the queue drained", all(n in text for n in needles),
                ev(text))


def drop(c):
    rc, out, err = c.vm.run(["weedr", "service", "remove", "shop-preview"], timeout=300)
    refs_now = inst_refs(c)
    c.check("remove service with live instances refused naming them, instances intact",
            rc == 1 and "feature" in out + err and refs_now == ["b", "c", "feature/y"],
            f"rc={rc} refs={refs_now} {ev(out, err)}")
    uid = c.vm.run(["id", "-u", "shop-preview"], timeout=30)[1].strip()
    dropins = f"/etc/containers/systemd/users/{uid}/shop-b.pod.d"
    admin_text = "[Unit]\nDescription=the admin's\n"
    R(c, ["install", "-m", "0644", "/dev/stdin", f"{dropins}/90-admin.conf"],
      "the admin's file for preview b", input=admin_text, timeout=30)
    cat(c, f"{dropins}/50-guarden-keepid.conf")
    rc, out, err = local_run(c.vm.ssh_argv(c.vm.workdir / "poke_key", "drop b"), timeout=300)
    c.check("hose drop b (deleted branch) over ssh rc=0", rc == 0, f"rc={rc} {ev(out, err)}")
    refs = inst_refs(c)
    c.check("refs after drop b are exactly c,feature/y", refs == ["c", "feature/y"], str(refs))
    bdir = inst_dir(c, "b")
    c.check("dropped b instance dir gone", bdir == "", f"bdir={bdir!r}")
    left = c.vm.run(["ls", dropins], timeout=30)[1].split()
    c.check("the drop takes guarden's drop-in of b and leaves the admin's",
            left == ["90-admin.conf"] and cat(c, f"{dropins}/90-admin.conf") == admin_text,
            str(left))
    name_as_before_59(c)
    R(c, ["soil", "storage", "--apply"], "soil storage gives an old configuration its new name",
      timeout=600)
    c.check("snapper answers for the renamed configuration",
            c.vm.run(["snapper", "-c", "shop-preview-feature+2fy-data", "get-config"],
                     timeout=120)[0] == 0 and escaped_configs(c) == [], str(escaped_configs(c)))
    name_as_before_59(c)
    rc, out, err = local_run(c.vm.ssh_argv(c.vm.workdir / "poke_key", "drop feature/y"),
                             timeout=300)
    c.check("hose drop escaped-ref feature/y over ssh rc=0", rc == 0, f"rc={rc} {ev(out, err)}")
    refs = inst_refs(c)
    c.check("feature/y ref gone after drop", "feature/y" not in refs, str(refs))
    ydir = inst_dir(c, "feature\\x2fy")
    c.check("feature/y dir gone after drop", ydir == "", f"ydir={ydir!r}")
    left = escaped_configs(c)
    c.check("no snapper configuration name has a backslash", left == [], str(left))
    text = wait_inst(c, "c", ["version=vc"], timeout=120)
    c.check("preview c still serves vc after drops", "version=vc" in text, ev(text))
    text = wait_body(c, "shop-staging", ["version=v1", "marker=v1"], timeout=120)
    c.check("staging untouched by preview churn", "version=v1" in text and "marker=v1" in text,
            ev(text))


def prebuilt(files, image):
    """The tree without its `build:`, so its deploy takes no lane."""
    files = dict(files)
    manifest = files[".guarden/service.yml"]
    start, stop = manifest.index("build:"), manifest.index("ports:")
    files[".guarden/service.yml"] = manifest[:start] + manifest[stop:]
    unit = files[".guarden/quadlet/web.container"]
    files[".guarden/quadlet/web.container"] = unit.replace(IMAGE, image)
    return files


def at_one_time(c, what, trees):
    """One poke for each (ref, files), all at once."""
    threads = [(ref, *spawn(lambda ref=ref, files=files, sha=sha: poke(c, ref, files, sha)))
               for ref, files, sha in [(*one, new_sha()) for one in trees]]
    for ref, thread, box in threads:
        rc, out, err, *_ = finish_thread(c, thread, box, 1800, f"{ref} poke")
        c.check(f"{what}: poke {ref} rc", rc == 0, f"rc={rc} {ev(out, err)}")


def same_time(c):
    """Two previews and the base, deployed at once with content of their own. A preview
    whose image the record does not know is the one whose start changes its units."""
    for n in range(1, 4):
        trees = [("main", make_tree("shop-staging", "v1", plain=f"base{n}"))]
        for ref in ("p", "q"):
            image = f"localhost/shop-race-{ref}:{n}"
            rc, out, err = podman_as(c, "shop-preview", "tag",
                                     image_ref(c, "shop-preview", "web-c"), image)
            c.must(rc == 0, f"tag {image} rc={rc}: {ev(out, err)}")
            trees.append((ref, prebuilt(
                make_tree("shop-preview", "vrace", plain=f"{ref}{n}", config=False), image)))
        at_one_time(c, f"round {n}", trees)
        for ref in ("p", "q"):
            text = wait_inst(c, ref, [f"plain={ref}{n}"], timeout=60)
            c.check(f"round {n}: preview {ref} answers with its own content",
                    f"plain={ref}{n}\n" in text and "uid=10001" in text, ev(text))
        text = wait_body(c, "shop-staging", [f"plain=base{n}"], timeout=60)
        c.check(f"round {n}: staging answers with its own content", f"plain=base{n}\n" in text,
                ev(text))
    toml = "/etc/guarden/guarden.toml"
    R(c, ["sed", "-i", "s/^lanes = 1$/lanes = 2/", toml], "two build lanes", timeout=30)
    at_one_time(c, "two lanes", [
        ("main", make_tree("shop-staging", "v1")),
        *((ref, make_tree("shop-preview", f"built-{ref}", config=False)) for ref in ("p", "q"))])
    R(c, ["sed", "-i", "s/^lanes = 2$/lanes = 1/", toml], "one build lane again", timeout=30)
    for ref in ("p", "q"):
        text = wait_inst(c, ref, [f"version=built-{ref}"], timeout=60)
        c.check(f"two lanes: preview {ref} runs the image of its own build",
                f"version=built-{ref}\n" in text, ev(text))
    text = inst_body(c, "c")
    c.check("preview c is untouched by the deploys beside it", "version=vc" in text, ev(text))
    for ref in ("p", "q"):
        rc, out, err = local_run(c.vm.ssh_argv(c.vm.workdir / "poke_key", f"drop {ref}"),
                                 timeout=300)
        c.check(f"drop {ref}", rc == 0, f"rc={rc} {ev(out, err)}")


def drop_running(c):
    """The branch is deleted while its first deploy runs: nothing is on record yet."""
    ref, seen = "late", {}
    drop_argv = c.vm.ssh_argv(c.vm.workdir / "poke_key", f"drop {ref}")

    def running():
        rc, out, err = c.vm.run(["furrow", "queue", "list", "--json"], timeout=60)
        seen["last"] = f"rc={rc} {ev(out, err)}"
        return rc == 0 and any(r["ref"] == ref and r["state"] == "building"
                               for r in json.loads(out)["requests"])

    with held_lock(c, f"deploy-shop-preview-{ref}"):
        files = make_tree("shop-preview", "vlate", config=False)
        deploy = spawn(lambda: poke(c, ref, files, new_sha()))
        c.must(c.wait_for(running, timeout=120),
               f"the deploy of {ref} never ran: {seen} {deploy[1]}")
        gone = spawn(lambda: local_run(drop_argv, timeout=900))
        c.wait_for(lambda: not gone[0].is_alive(), timeout=10, interval=1)
        c.check("a drop waits for the deploy that runs", gone[0].is_alive(),
                f"{gone[1].get('value')}")
    rc, out, err, *_ = finish_thread(c, *deploy, 900, "late poke")
    c.check("the deploy ends as if nobody waited", rc == 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = finish_thread(c, *gone, 900, "late drop")
    c.check("the drop takes the preview and is green", rc == 0 and inst_refs(c) == ["c"],
            f"rc={rc} refs={inst_refs(c)} {ev(out, err)}")


KILL_AT_STOP = """
import os, signal, sys
from guarden import runner, weedr
runner.stop_units = lambda *_: os.kill(os.getpid(), signal.SIGKILL)
sys.argv = ["weedr", *sys.argv[1:]]
raise SystemExit(weedr.main())
"""


def ingest_over_deploy(c):
    """Two ingests of one service overlap, and the one that began last is killed."""
    home = "/var/lib/guarden/services/shop-staging/home/src/version.txt"
    ingest = ["weedr", "service", "ingest", "shop-staging", "--from", "poke"]
    shas = {version: new_sha() for version in ("vfirst", "vsecond")}
    for version, sha in shas.items():
        staged = f"/var/lib/guarden/staging/shop/{sha}"
        rc, out, err = c.vm.run(f"mkdir -m 0755 {staged} && tar -x -C {staged}",
                                input=tree(make_tree("shop-staging", version)), timeout=60)
        c.must(rc == 0, f"stage {version} rc={rc}: {ev(out, err)}")

    def start(version):
        box = spawn(lambda: c.vm.run([*ingest, f"shop@{shas[version]}"], timeout=900))
        c.must(c.wait_for(lambda: cat(c, home).strip() == version, timeout=120, interval=1),
               f"{version} never reached the home: {box[1]}")
        return box

    with held_lock(c, "render-shop-staging"):
        first = start("vfirst")
        second = start("vsecond")
        R(c, ["pkill", "-KILL", "-f", f"shop@{shas['vsecond']}"], "kill the second ingest")
        finish_thread(c, *second, 60, "second ingest")
    rc, out, err = finish_thread(c, *first, 600, "first ingest")
    c.check("the first ingest ends", rc == 0, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run([*ingest, f"shop@{shas['vfirst']}", "--check"], timeout=300)
    c.check("the files of the second are never called converged as the first",
            cat(c, home).strip() == "vsecond" and rc == 1 and "would deploy" in out,
            f"rc={rc} home={cat(c, home)!r} {ev(out, err)}")
    for expected in ("deployed", "unchanged"):
        rc, out, err = c.vm.run(["furrow", "deploy", "shop-staging", "--from", "poke",
                                 f"shop@{shas['vfirst']}"], timeout=900)
        c.check(f"a deploy of the first answers {expected}", rc == 0 and expected in out
                and cat(c, home).strip() == "vfirst", f"rc={rc} {ev(out, err)}")
    second = f"shop@{shas['vsecond']}"
    R(c, ["weedr", "service", "build", "shop-staging", "--from", "poke", second],
      "build the second", timeout=900)
    rc, out, err = c.vm.run(["python3", "-c", KILL_AT_STOP, *ingest[1:], second, "--stop"],
                            timeout=900)
    text = wait_body(c, "shop-staging", ["version=vfirst"], timeout=60)
    c.check("a deploy that is killed right before its stop leaves the old version running (#84)",
            rc == 137 and "version=vfirst" in text, f"rc={rc} {ev(out, err, text)}")
    uid = c.vm.run(["id", "-u", "shop-staging"], timeout=30)[1].strip()
    pin = f"/etc/containers/systemd/users/{uid}/shop.pod.d/50-guarden-keepid.conf"
    R(c, f"test -s {pin} && systemctl --user --machine shop-staging@ daemon-reload && "
         "systemctl --user --machine shop-staging@ restart shop-pod.service web.service",
      "systemd restarts what the killed deploy left, with its pin", timeout=300)
    text = wait_body(c, "shop-staging", ["version=vsecond"], timeout=60)
    c.check("what it had written is the whole new version (#84)",
            "version=vsecond" in text and "uid=10001" in text, ev(text))
    rc, out, err = c.vm.run(["furrow", "deploy", "shop-staging", "--from", "poke", second],
                            timeout=900)
    text = wait_body(c, "shop-staging", ["version=vsecond"], timeout=60)
    c.check("and the next deploy finishes it (#84)", rc == 0 and "deployed" in out
            and "version=vsecond" in text, f"rc={rc} {ev(out, err, text)}")
    R(c, ["rm", "-r", *(f"/var/lib/guarden/staging/shop/{sha}" for sha in shas.values())],
      "remove the staged trees", timeout=60)
    old, young = (unnamed_image(c, *age) for age in (("--timestamp", "0"), ()))
    rc, out, err, _ = next_sha(c, "main", make_tree("shop-staging", "v1"))
    text = wait_body(c, "shop-staging", ["version=v1", "marker=v1"], timeout=120)
    c.check("staging is back at v1", rc == 0 and "version=v1" in text, ev(out, err, text))
    rc, out, err = podman_as(c, "shop-staging", "images", "--filter", "dangling=true",
                             "--no-trunc", "--format", "{{.ID}}")
    c.check("a deploy removes an old image that nothing names or runs (#83)",
            rc == 0 and old not in out, f"rc={rc} old={old} {ev(out, err)}")
    c.check("a deploy keeps what the next build can reuse", young in out,
            f"young={young} {ev(out, err)}")
    filler = "/var/lib/guarden/filler"
    R(c, "set -- $(df -B1 --output=size,avail /var/lib/guarden | tail -1); "
         f"fallocate -l $(($2 - $1 / 10)) {filler}", "nine tenths of the disk are full", timeout=60)
    started = c.vm.run(["weedr", "service", "start", "shop-staging"], timeout=300)
    R(c, ["rm", filler], "free the disk", timeout=60)
    rc, out, err = podman_as(c, "shop-staging", "images", "--filter", "dangling=true", "-q")
    c.check("a start removes the build cache too when the disk is short",
            started[0] == 0 and rc == 0 and not out.split(), f"{ev(*started[1:])} {ev(out, err)}")


def unnamed_image(c, *options):
    folder = "/tmp/unnamed-image"
    R(c, f"mkdir -p {folder} && printf 'FROM scratch\\nLABEL made={len(options)}\\n' "
         f"> {folder}/Containerfile && chmod -R a+rX {folder}", "an image to leave unnamed",
      timeout=30)
    rc, out, err = podman_as(c, "shop-staging", "build", "-q", *options, folder)
    c.must(rc == 0 and out.strip(), f"build an unnamed image rc={rc}: {ev(out, err)}")
    return out.strip()


HANG = """
from guarden import conf, errors, tool
try:
    with conf.lock("creds"):
        tool.run(tool.runuser_as("shop-staging", "sh", "-c", "sleep 4242 & sleep 4242"), limit=2)
except errors.GuardenError as exc:
    print(exc.message)
"""


def hang(c):
    rc, out, err = c.vm.run(["python3", "-c", HANG], timeout=60)
    c.check("a service's command that hangs is one error line",
            rc == 0 and "sleep 4242 did not answer within 2 s" in out
            and len(out.splitlines()) == 1 and not err, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["pgrep", "-af", "sleep 4242"], timeout=30)
    c.check("nothing the hanging command started is left", rc == 1, f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "secret", "set", "shop-staging", "AFTER_HANG"],
      "the lock is free: the next verb that takes it works", input="value\n", timeout=60)


STEPS = [
    ("setup install and grant", setup),
    ("3.1 staging poke and snapshot A", staging),
    ("3.4 preview feat/x-y forks staging", preview_x),
    ("3.4 preview feature/y separate data", preview_y),
    ("3.5 cap evicts oldest preview", cap),
    ("3.5 queue goes by track weight", queue_order),
    ("3.6 drop previews over ssh", drop),
    ("3.6 deploys at the same time keep their own content", same_time),
    ("3.6 drop of a branch whose deploy runs", drop_running),
    ("3.6 an ingest by hand over another one", ingest_over_deploy),
    ("3.5 pin A survives cleanup", pin_cleanup),
    ("3.5 rollback staging to snapshot A", rollback),
    ("3.7 a hanging command frees its lock", hang),
]
