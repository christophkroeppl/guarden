import json
import re
import time
from pathlib import Path
from urllib.parse import quote

from driver import local_run, tree
from kit import (
    IMAGE,
    R,
    ev,
    fingerprint,
    info,
    podman_as,
    reg,
    setup_host,
    wait_body,
)

S = {"n": 0}
PG_KEY = "pg_key"
ROTATED = "rotated'pw\\8:@"
SHOP_CREDS = "/etc/guarden/creds/shop-staging"
HELD_BLOB = "/root/held-db-password.cred"
UMAMI_DEFAULT, UMAMI_PASSWORD = "umami", "umami-admin-8"
UMAMI_WEBSITE = "5f0f1d0e-8a51-4c62-9d2c-3f1f6f0a7b18"
ROOT_SCHEMA = """# @defaultSensitive=false
# @defaultRequired=false
# ---
# @required
# @sensitive
AUTH_SECRET=
# @required
# @sensitive
ADMIN_TOKEN=
"""
SERVE8 = """#!/bin/sh
[ -e /data/marker ] || cat /srv/version.txt > /data/marker
while true; do
{ printf 'HTTP/1.1 200 OK\\r\\nContent-Type: text/plain\\r\\nConnection: close\\r\\n\\r\\n'
printf 'version=%s\\nuid=%s\\nmarker=%s\\n' "$(cat /srv/version.txt)" "$(id -u)" \\
  "$(cat /data/marker)"
fp() { printf '%s=%s\\n' "$1" "$(printf %s "$2" | sha256sum | cut -d' ' -f1)"; }
fp authfp "${AUTH_SECRET:-}"; fp adminfp "${ADMIN_TOKEN:-}"; fp dburlfp "${DATABASE_URL:-}"
} | nc -l -p 8080
done
"""
CONTAINERFILE8 = """FROM docker.io/library/alpine:3.20
RUN adduser -D -u 10001 appuser
COPY src/version.txt /srv/version.txt
COPY src/serve8.sh /srv/serve8.sh
USER 10001
CMD ["/bin/sh", "/srv/serve8.sh"]
"""
APIFILE = """FROM docker.io/library/postgres:17-alpine
RUN adduser -D -u 10001 appuser
USER 10001
ENTRYPOINT []
CMD ["sleep", "infinity"]
"""
SLEEPER = ("[Container]\nImage=docker.io/library/postgres:17-alpine\n"
           "Exec=sh -c 'trap exit TERM; sleep infinity & wait'\n")


def next_sha():
    S["n"] += 1
    return f"{0xB8000 + S['n']:07x}"


def pg_tree(engine="db", other=""):
    files = {
        ".guarden/service.yml": (
            "project: postgres\nunits: .guarden/quadlet/\nprovides:\n  - db\nstate:\n"
            f"  - pgdata\nports:\n  - container: {engine}\n    port: 5432\n"
            + (f"  - container: {other}\n    port: 80\n" if other else "")),
        f".guarden/quadlet/{engine}.container": (
            "[Container]\nImage=docker.io/library/postgres:17-alpine\n"
            "Volume=pgdata:/var/lib/postgresql/data\n"
            "Environment=PGDATA=/var/lib/postgresql/data/pgdata\n"
            "Environment=POSTGRES_PASSWORD=pg-super-fixture\n"),
    }
    if other:
        files[f".guarden/quadlet/{other}.container"] = SLEEPER
    return files


def preview_tree(provider=None, url="    url: [DATABASE_URL]\n"):
    needs = (f"needs:\n  - service: {provider}\n    as: db\n    port: 5432\n"
             f"    auth: database\n{url}") if provider else ""
    return {
        ".guarden/service.yml": f"project: shop\nunits: .guarden/quadlet/\n{needs}",
        ".guarden/quadlet/app.container": SLEEPER,
    }


def shop_tree(version, track="staging", missing=False, counted=False):
    pick = '["AUTH_SECRET", "ADMIN_TOKEN", "MISSING_KEY"]' if missing else \
        '["AUTH_SECRET", "ADMIN_TOKEN"]'
    manifest = (
        "project: shop\nunits: .guarden/quadlet/\nstate:\n  - data\nbulk:\n  - chainstate\n"
        "build:\n  - container: web\n    image: localhost/shop-web:latest\n    context: .\n"
        "    dockerfile: Containerfile\n"
        "  - container: api\n    image: localhost/shop-api:latest\n    context: .\n"
        "    dockerfile: Containerfile.api\n"
        "needs:\n  - service: postgres-" + track + "\n    as: db\n    port: 5432\n"
        "    auth: database\n    url: [DATABASE_URL]\n"
        + (f"  - service: umami-{track}\n    as: http\n    port: 3000\n    auth: none\n"
           if counted else "") +
        "env: [AUTH_SECRET, ADMIN_TOKEN]\n"
        "ports:\n  - container: web\n    port: 8080\nschema: .guarden/.env.schema\n")
    quad = ".guarden/quadlet/"
    return {
        ".guarden/service.yml": manifest,
        ".env.schema": ROOT_SCHEMA,
        ".guarden/.env.schema": f'# @import("../.env.schema", pick={pick})\n# ---\n',
        "Containerfile": CONTAINERFILE8, "Containerfile.api": APIFILE,
        "src/version.txt": version + "\n", "src/serve8.sh": SERVE8,
        quad + "web.container": (
            "[Container]\nImage=localhost/shop-web:latest\nVolume=data:/data\n"
            "Volume=chainstate:/bulk\n"),
        quad + "worker.container": f"[Container]\nImage={IMAGE}\nExec=sleep infinity\n",
        quad + "api.container": "[Container]\nImage=localhost/shop-api:latest\n",
        quad + "sidecar.container": "[Container]\nImage=localhost/shop-api:latest\n",
    }


def twoapp_tree(needs_unshipped=False, failing_build=False):
    broken = {"apps/db/Containerfile": "FROM scratch\nCOPY not-here /not-here\n"}
    db_manifest = ("project: shop\nunits: .guarden/quadlet/\nprovides:\n  - db\nstate:\n"
                   "  - pgdata\nports:\n  - container: db\n    port: 5432\n")
    db_image = "docker.io/library/postgres:17-alpine"
    if failing_build:
        db_image = "localhost/shop2-db:latest"
        db_manifest += (f"build:\n  - container: db\n    image: {db_image}\n"
                        "    context: .\n    dockerfile: Containerfile\n")
    web_manifest = ("project: shop\nunits: .guarden/quadlet/\nstate:\n  - data\n"
                    "build:\n  - container: web\n    image: localhost/shop2-web:latest\n"
                    "    context: .\n    dockerfile: Containerfile.api\n"
                    "needs:\n  - service: shop-db-staging\n    as: db\n    port: 5432\n"
                    "    auth: database\n    databases: [odoo, btcpay]\n"
                    + ("  - app: worker\n    as: worker\n    port: 3000\n    auth: none\n"
                       if needs_unshipped else "") +
                    "ports:\n  - container: web\n    port: 8080\n")
    return (broken if failing_build else {}) | {
        "apps/db/.guarden/service.yml": db_manifest,
        "apps/db/.guarden/quadlet/db.container": (
            f"[Container]\nImage={db_image}\n"
            "Volume=pgdata:/var/lib/postgresql/data\n"
            "Environment=PGDATA=/var/lib/postgresql/data/pgdata\n"
            "Environment=POSTGRES_PASSWORD=pg-super-fixture\n"),
        "apps/web/.guarden/service.staging.yml": web_manifest,
        "apps/web/.guarden/service.yml": web_manifest.replace(
            "state:\n", "state:\n  - basedata\n"),
        "apps/web/Containerfile.api": APIFILE,
        "apps/web/.guarden/quadlet/web.container": (
            "[Container]\nImage=localhost/shop2-web:latest\nVolume=data:/data\n"
            f"Environment=RELEASE={'second' if failing_build else 'first'}\n"),
    }


def poke_key(c, keyname, ref, files):
    sha = next_sha()
    rc, out, err = c.vm.poke(c.vm.workdir / keyname, ref, sha, tree(files))
    return rc, out, err, sha


def env_fp(c, svc, container, var):
    script = f'printf %s "${var}" | sha256sum | cut -d" " -f1'
    rc, out, err = podman_as(c, svc, "exec", container, "sh", "-c", script)
    return out.strip() if rc == 0 else f"rc={rc} {ev(out, err)}"


def psql(c, svc, container, sql):
    return podman_as(c, svc, "exec", container, "sh", "-c", f'psql "$DATABASE_URL" -Atc "{sql}"')


def pg_admin(c, svc, sql, engine="db"):
    rc, out, err = podman_as(c, svc, "exec", f"{svc}-{engine}", "psql", "-U", "postgres",
                             "-Atc", sql)
    return out.strip() if rc == 0 else f"rc={rc} {ev(out, err)}"


def pg_ready(c, svc, engine="db"):
    def ready():
        return podman_as(c, svc, "exec", f"{svc}-{engine}", "pg_isready", "-q",
                         "-h", "127.0.0.1", "-U", "postgres")[0] == 0
    return c.wait_for(ready, timeout=300)


def preview_container(ref):
    return "shop-preview-app-" + ref.replace("/", "\\x2f").encode().hex()


def dials(c, svc, container, url):
    """Whether the container holds exactly this URL and logs in with it as its own role."""
    seen = []

    def connected():
        held = env_fp(c, svc, container, "DATABASE_URL")
        rc, out, err = psql(c, svc, container,
                            "SELECT current_user || '@' || current_database()")
        seen[:] = [f"urlfp={held} expected={fingerprint(url)} rc={rc} {ev(out, err)}"]
        return held == fingerprint(url) and rc == 0 and out.strip() == f"{svc}@{svc}"
    return c.wait_for(connected, timeout=90), seen[0]


def setup(c):
    setup_host(c, environments="main=staging,release=production,*=preview")
    R(c, ["weedr", "project", "add", "postgres", "--repository",
          "https://example.invalid/pg.git", "--environments",
          "main=staging,release=production"], "project add postgres", timeout=120)
    key = c.vm.workdir / PG_KEY
    if not key.exists():
        local_run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "pg-ci", "-f", str(key)])
    pub = Path(str(key) + ".pub").read_text().strip()
    rc, out, err = R(c, ["weedr", "project", "grant", "postgres", pub], timeout=120)
    c.must(rc == 0 and "granted" in out, f"grant pg rc={rc}: {ev(out, err)}")


def provider(c):
    rc, out, err, _ = poke_key(c, PG_KEY, "main", pg_tree())
    c.check("provider poke rc=0", rc == 0, ev(out, err))

    if not pg_ready(c, "postgres-staging"):
        rcp, ps, errp = podman_as(c, "postgres-staging", "ps", "-a")
        rcl, logs, errl = podman_as(c, "postgres-staging", "logs", "--tail", "30",
                                    "postgres-staging-db")
        rcu, unit, erru = c.vm.run(
            ["systemctl", "--user", "--machine", "postgres-staging@", "status", "db.service",
             "--no-pager"], timeout=60)
        c.must(False, f"provider never ready ps_rc={rcp} {ev(ps, errp)} logs_rc={rcl} "
                      f"{ev(logs, errl)} unit_rc={rcu} {ev(unit, erru)}")
    foreign_database(c)


def foreign_database(c):
    made = pg_admin(c, "postgres-staging", 'CREATE DATABASE "shop-staging" OWNER postgres')
    c.must(made == "CREATE DATABASE", f"plant a foreign database: {made}")
    rc, out, err, _ = poke_key(c, "poke_key", "main", shop_tree("v1s8"))
    c.check("poke whose database name another role owns refused rc=1 naming the owner",
            rc == 1 and "shop-staging (owner postgres)" in out + err
            and "refuses it rather than taking it over" in out + err, f"rc={rc} {ev(out, err)}")
    owner = pg_admin(c, "postgres-staging", "SELECT pg_get_userbyid(datdba) FROM pg_database "
                                            "WHERE datname = 'shop-staging'")
    roles = pg_admin(c, "postgres-staging",
                     "SELECT count(*) FROM pg_roles WHERE rolname = 'shop-staging'")
    c.check("refused database still owned by postgres, no role made for the consumer",
            owner == "postgres" and roles == "0", f"owner={owner} roles={roles}")
    dropped = pg_admin(c, "postgres-staging", 'DROP DATABASE "shop-staging"')
    c.must(dropped == "DROP DATABASE", f"drop the foreign database: {dropped}")


def pubs(c, svc):
    sec = reg(c, svc).split("[publication]")[-1].split("[")[0]
    return dict(re.findall(r"^(\w+) = (\d+)$", sec, re.M))


def edge_url(c, pw, svc="shop-staging", provider="postgres-staging", engine="db"):
    port = pubs(c, provider)[engine]
    return f"postgres://{svc}:{quote(pw, safe='')}@{provider}:{port}/{svc}"


def expected_url_fp(c, pw):
    return fingerprint(edge_url(c, pw))


def decrypt_cred(c, svc, key):
    blob = f"/etc/guarden/creds/{svc}/{key}.cred"
    rc, out, err = c.vm.run(["systemd-creds", "decrypt", "--with-key=host", blob], timeout=60)
    c.must(rc == 0, f"decrypt {key} rc={rc}: {ev(out, err)}")
    return out.strip()


def shop_first(c):
    rc, out, err, _ = poke_key(c, "poke_key", "main", shop_tree("v1s8"))
    c.check("first shop poke rc=0 (ungated track mints sensitive keys at ingest)",
            rc == 0, f"rc={rc} {ev(out, err)}")
    mint_auth = decrypt_cred(c, "shop-staging", "AUTH_SECRET")
    mint_db = decrypt_cred(c, "shop-staging", "DB_PASSWORD")
    S["mint_db_pw"] = mint_db
    text = wait_body(c, "shop-staging", ["version=v1s8", "marker=v1s8"], timeout=180)
    c.check("web serves minted (not planted) auth secret before plant",
            f"authfp={fingerprint(mint_auth)}" in text
            and f"authfp={fingerprint('auth-secret-8')}" not in text
            and f"dburlfp={expected_url_fp(c, mint_db)}" in text, ev(text))
    for key, val in (("AUTH_SECRET", "auth-secret-8"), ("ADMIN_TOKEN", "admin-token-8")):
        R(c, ["weedr", "secret", "set", "shop-staging", key], f"plant {key}",
          input=val + "\n", timeout=120)
    R(c, ["weedr", "secret", "materialise", "shop-staging"], "materialise consumer secrets",
      timeout=300)
    R(c, ["weedr", "service", "restart", "shop-staging"], "restart shop-staging after plant",
      timeout=600)
    planted = [f"authfp={fingerprint('auth-secret-8')}"]
    text = wait_body(c, "shop-staging", ["version=v1s8", "marker=v1s8"] + planted, timeout=180)
    ok = ("version=v1s8" in text and f"authfp={fingerprint('auth-secret-8')}" in text
          and f"adminfp={fingerprint('admin-token-8')}" in text
          and f"dburlfp={expected_url_fp(c, mint_db)}" in text)
    c.check("web container env fingerprints exact after plant (auth/admin/dburl)", ok, ev(text))
    S["url_fp"] = expected_url_fp(c, mint_db)
    rc, out, err = psql(c, "shop-staging", "shop-staging-api", "select 1")
    c.check("api psql SELECT 1 via DATABASE_URL as-is", rc == 0 and out.strip() == "1",
            f"rc={rc} {ev(out, err)}")
    for cont in ("shop-staging-worker", "shop-staging-sidecar", "shop-staging-api"):
        got = env_fp(c, "shop-staging", cont, "DATABASE_URL")
        auth = env_fp(c, "shop-staging", cont, "AUTH_SECRET")
        c.check(f"{cont} env fingerprints exact",
                got == S["url_fp"] and auth == fingerprint("auth-secret-8"),
                f"dburl={got} auth={auth}")
    rc, out, err = psql(c, "shop-staging", "shop-staging-api",
                        "CREATE TABLE marker8 (x int)")
    c.check("create marker table in staging db", rc == 0, f"rc={rc} {ev(out, err)}")


def starts_while_materialised(c):
    blob, flag, unit = f"{SHOP_CREDS}/ADMIN_TOKEN.cred", "/run/s8-materialising", "s8-materialising"
    turns = []
    for value in ("admin-other-8", "admin-token-8"):
        held = f"/root/s8-{value}.cred"
        R(c, ["weedr", "secret", "set", "shop-staging", "ADMIN_TOKEN"], f"plant {value}",
          input=value + "\n", timeout=120)
        R(c, ["cp", "-p", blob, held], f"hold the blob of {value}", timeout=30)
        turns.append(f"cp -p {held} {blob}.new && mv {blob}.new {blob} && "
                     "/usr/lib/guarden/bin/weedr secret materialise shop-staging || exit 1")
    loop = f"while [ -e {flag} ]; do {'; '.join(turns)}; done"
    def unchanged():
        return podman_as(c, "shop-staging", "secret", "inspect", "--format", "{{.ID}}",
                         "AUTH_SECRET")[:2]

    before = unchanged()
    R(c, ["touch", flag], "hold the materialise loop open", timeout=30)
    R(c, ["systemd-run", f"--unit={unit}", "sh", "-c", loop], "materialise in a loop", timeout=30)
    uid = c.vm.run(["id", "-u", "shop-staging"], timeout=30)[1].strip()
    for turn in (1, 2, 3):
        since = c.vm.run(["date", "+%s"], timeout=30)[1].strip()
        rc, out, err = c.vm.run(["weedr", "service", "restart", "shop-staging"], timeout=600)
        missed = c.vm.run(["journalctl", "--no-pager", "-o", "cat", "--since", f"@{since}",
                           f"_UID={uid}", "-g", "no secret with name or id"], timeout=120)[1]
        c.check(f"restart {turn} while the credentials are materialised over and over",
                rc == 0 and "no secret with" not in missed, f"rc={rc} {ev(out, err, missed)}")
    looping = c.vm.run(["systemctl", "is-active", unit], timeout=30)[1].strip()
    R(c, ["rm", flag], "end the materialise loop", timeout=30)
    ended = c.wait_for(lambda: c.vm.run(["systemctl", "is-active", unit], timeout=30)[1].strip()
                       == "inactive", timeout=120)
    c.check("a secret whose value is already right is left alone",
            before[0] == 0 and unchanged() == before, f"{before} -> {unchanged()}")
    c.check("the credentials were materialised all the while and never failed",
            looping == "active" and ended,
            f"during={looping} {ev(c.vm.run(['journalctl', '-u', unit, '-n', '8'])[1])}")


def rotation(c):
    blob = f"{SHOP_CREDS}/DB_PASSWORD.cred"
    rc, out, err = c.vm.run(["cp", "-p", blob, HELD_BLOB], timeout=30)
    c.must(rc == 0, f"hold the minted password blob rc={rc}: {ev(out, err)}")
    R(c, ["weedr", "secret", "set", "shop-staging", "DB_PASSWORD"], "rotate DB password",
      input=ROTATED + "\n", timeout=120)
    R(c, ["weedr", "secret", "materialise", "shop-staging"], "materialise rotated", timeout=300)
    R(c, ["weedr", "service", "restart", "shop-staging"], "restart after rotation", timeout=600)
    rc, out, err = psql(c, "shop-staging", "shop-staging-api", "select 1")
    new_fp = expected_url_fp(c, ROTATED)
    worker_fp = env_fp(c, "shop-staging", "shop-staging-worker", "DATABASE_URL")
    c.check("SELECT 1 works with rotated DATABASE_URL (exact constructed fp)",
            rc == 0 and out.strip() == "1" and worker_fp == new_fp
            and new_fp != S["url_fp"],
            f"rc={rc} workerfp={worker_fp} expected={new_fp} {ev(out, err)}")
    S["url_fp"] = new_fp
    rc, out, err, _ = poke_key(c, "poke_key", "main", shop_tree("v2s8"))
    c.check("second deploy poke rc=0", rc == 0, ev(out, err))
    text = wait_body(c, "shop-staging", ["version=v2s8"], timeout=180)
    c.check("web serves v2 after redeploy", "version=v2s8" in text, ev(text))
    rc, out, err = psql(c, "shop-staging", "shop-staging-api", "select 1")
    got = env_fp(c, "shop-staging", "shop-staging-worker", "DATABASE_URL")
    c.check("all four still work after redeploy (api select, worker env)",
            rc == 0 and out.strip() == "1" and got == S["url_fp"],
            f"rc={rc} worker_dburlfp={got} {ev(out, err)}")
    provider_moves(c)
    password_restored(c, blob)


def edge_address(c, svc, container):
    rc, out, err = podman_as(c, svc, "exec", container, "sh", "-c", 'echo "$DB_HOST:$DB_PORT"')
    return out.strip() if rc == 0 else f"rc={rc} {ev(out, err)}"


def rename_engine(c, files, engine):
    rc, out, err, _ = poke_key(c, PG_KEY, "main", files)
    c.check(f"poke that publishes the new container {engine} of an installed service rc=0",
            rc == 0, f"rc={rc} {ev(out, err)}")
    c.must(pg_ready(c, "postgres-staging", engine), f"provider engine {engine} never ready")


def provider_moves(c):
    first = pubs(c, "postgres-staging")["db"]
    preview, container = "shop-preview/feature/x", preview_container("feature/x")
    rc, out, err, _ = poke_key(c, "poke_key", "feature/x", preview_tree())
    c.check("preview with a slash in its ref deploys without an edge", rc == 0,
            f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "service", "stop", "postgres-staging"], "stop provider", timeout=300)
    rc, out, err, _ = poke_key(c, "poke_key", "feature/x", preview_tree("postgres-staging"))
    c.check("poke adds a needs entry to the installed preview while its provider is down", rc == 0,
            f"rc={rc} {ev(out, err)}")
    seen = c.wait_for(lambda: edge_address(c, "shop-preview", container)
                      == f"postgres-staging:{first}", timeout=60)
    c.check("preview container reads the edge's environment file", seen,
            edge_address(c, "shop-preview", container))

    rename_engine(c, pg_tree(engine="pg", other="aaa"), "pg")
    second = pubs(c, "postgres-staging")["pg"]
    c.must(second != first, f"the publication did not move from {first}")
    roles = pg_admin(c, "postgres-staging",
                     "SELECT count(*) FROM pg_roles WHERE rolname = 'shop-preview'", "pg")
    c.check("no role for the preview before its next start", roles == "0", roles)

    rc, out, err, _ = poke_key(c, "poke_key", "main", shop_tree("v2s8"))
    c.check("poke of an unchanged tree after the move rc=0", rc == 0,
            f"rc={rc} {ev(out, err)}")
    ok, seen = dials(c, "shop-staging", "shop-staging-api", edge_url(c, ROTATED, engine="pg"))
    c.check("poke of an unchanged tree follows the moved provider", ok, seen)
    R(c, ["weedr", "service", "restart", preview],
      "restart preview after the move", timeout=300)
    pw = decrypt_cred(c, "shop-preview", "DB_PASSWORD")
    ok, seen = dials(c, "shop-preview", container, edge_url(c, pw, "shop-preview", engine="pg"))
    c.check("restart alone makes the preview's role and follows the moved provider", ok, seen)
    credential_in_no_file(c)

    plain = preview_tree("postgres-staging", url="")
    rc, out, err, _ = poke_key(c, "poke_key", "feature/x", plain)
    c.check("preview keeps its needs entry without a url", rc == 0, f"rc={rc} {ev(out, err)}")
    rename_engine(c, pg_tree(), "db")
    third = pubs(c, "postgres-staging")["db"]
    c.must(third != second, f"the publication did not move from {second}")
    rc, out, err, _ = poke_key(c, "poke_key", "feature/x", plain)
    seen = c.wait_for(lambda: edge_address(c, "shop-preview", container)
                      == f"postgres-staging:{third}", timeout=60)
    c.check("poke of an unchanged preview without a url follows the moved provider",
            rc == 0 and seen,
            f"rc={rc} {edge_address(c, 'shop-preview', container)} {ev(out, err)}")
    rc, out, err, _ = poke_key(c, "poke_key", "feature/x", preview_tree("postgres-staging"))
    c.check("preview asks for its url again", rc == 0, f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "service", "restart", "shop-staging"],
      "restart after the return", timeout=600)
    ok, seen = dials(c, "shop-staging", "shop-staging-api", edge_url(c, ROTATED))
    address = edge_address(c, "shop-staging", "shop-staging-api")
    c.check("restart alone follows the provider back, URL and DB_PORT",
            ok and address == f"postgres-staging:{third}", f"address={address} {seen}")


def credential_in_no_file(c):
    uid = c.vm.run(["id", "-u", "shop-staging"], timeout=30)[1].strip()
    home = "/var/lib/guarden/services/shop-staging/home"
    registry, generated = "/var/lib/guarden/registry", f"/run/user/{uid}/systemd"
    where = ["/etc/guarden", "/etc/containers", registry, "/var/lib/guarden/shared",
             "/var/lib/guarden/render", generated, f"{home}/.config", f"{home}/.guarden"]
    named = c.vm.run(["grep", "-rlsF", "-e", "DB_URL", "--", *where], timeout=60)[1]
    c.must(all(root in named for root in (registry, generated, f"{home}/.config")),
           f"the search does not reach the files that name DB_URL: {ev(named)}")
    secret = ["-e", ROTATED, "-e", quote(ROTATED, safe="")]
    found = c.vm.run(["grep", "-rlsF", *secret, "--", *where], timeout=60)[1]
    rc, journal, err = c.vm.run(["journalctl", "--no-pager", "-o", "cat"], timeout=120)
    c.must(rc == 0 and "shop-staging" in journal, f"journal rc={rc} {ev(err)}")
    logged = [line for line in journal.splitlines()
              if ROTATED in line or quote(ROTATED, safe="") in line]
    c.check("database password in no unit, registry, configuration or journal line",
            not found.strip() and not logged, f"files={ev(found)} journal_lines={len(logged)}")


def password_restored(c, blob):
    rc, out, err = c.vm.run(["mv", HELD_BLOB, blob], timeout=30)
    c.must(rc == 0, f"put the minted password blob back rc={rc}: {ev(out, err)}")
    rc, out, err, _ = poke_key(c, "poke_key", "main", shop_tree("v2s8"))
    c.check("poke of an unchanged tree after the blob came back rc=0", rc == 0,
            f"rc={rc} {ev(out, err)}")
    ok, seen = dials(c, "shop-staging", "shop-staging-api", edge_url(c, S["mint_db_pw"]))
    c.check("poke of an unchanged tree follows a password blob put back by hand", ok, seen)


def previews_share_url(c):
    record, url = reg(c, "shop-preview"), decrypt_cred(c, "shop-preview", "DB_URL")
    rc, out, err, _ = poke_key(c, "poke_key", "feature/y", preview_tree("postgres-production"))
    c.check("second preview dialling another provider refused rc=2 naming both",
            rc == 2 and all(word in out + err for word in (
                "DB_URL", "postgres-staging:5432", "postgres-production:5432", "another `as:`")),
            f"rc={rc} {ev(out, err)}")
    made = c.vm.run(["ls", "-1", "/var/lib/guarden/services/shop-preview/instances"],
                    timeout=30)[1]
    c.check("refused preview changed neither the record, the instances nor the shared URL",
            reg(c, "shop-preview") == record and "feature\\x2fy" not in made
            and decrypt_cred(c, "shop-preview", "DB_URL") == url,
            ev(made, reg(c, "shop-preview")))

    for provider in ("postgres-preview", "shop-preview/feature/x"):
        rc, out, err, _ = poke_key(c, "poke_key", "feature/y", preview_tree(provider))
        c.check(f"needs entry on the preview {provider} refused rc=2 with the reason",
                rc == 2 and "may depend on" in out + err and provider in out + err,
                f"rc={rc} {ev(out, err)}")

    rc, out, err, _ = poke_key(c, "poke_key", "feature/y", preview_tree("postgres-staging"))
    c.check("second preview with the same provider rc=0", rc == 0,
            f"rc={rc} {ev(out, err)}")
    pw = decrypt_cred(c, "shop-preview", "DB_PASSWORD")
    ok, seen = dials(c, "shop-preview", preview_container("feature/y"),
                     edge_url(c, pw, "shop-preview"))
    c.check("second preview with the same provider shares the URL", ok, seen)
    rc, out, err, _ = poke_key(c, "poke_key", "feature/y", preview_tree())
    held = env_fp(c, "shop-preview", preview_container("feature/y"), "DATABASE_URL")
    c.check("poke that takes the needs entry away again deploys without the URL",
            rc == 0 and held == fingerprint(""), f"rc={rc} urlfp={held} {ev(out, err)}")
    R(c, ["weedr", "service", "remove", "shop-preview/feature/y"], "remove second preview",
      timeout=300)
    c.check("shared URL outlives one of its previews",
            decrypt_cred(c, "shop-preview", "DB_URL") == edge_url(c, pw, "shop-preview"))
    container, staging = preview_container("feature/x"), pubs(c, "postgres-staging")["db"]
    c.check("shared edge outlives one of its previews",
            staging in accepted_ports(c, "shop-preview"), accepted_ports(c, "shop-preview"))
    address = podman_as(c, "shop-preview", "exec", container, "getent", "ahostsv4",
                        "postgres-staging")[1].split(" ")[0]
    c.must(reaches(c, container, address, staging), f"no provider at {address}:{staging}")

    rc, out, err, _ = poke_key(c, "poke_key", "feature/x", preview_tree("postgres-production"))
    c.check("only preview left deploys with another provider rc=0", rc == 0,
            f"rc={rc} {ev(out, err)}")
    ok, seen = dials(c, "shop-preview", preview_container("feature/x"),
                     edge_url(c, pw, "shop-preview", "postgres-production"))
    c.check("only preview left may change its provider", ok, seen)
    dialled = accepted_ports(c, "shop-preview")
    c.check("the provider the preview left no longer accepts it",
            pubs(c, "postgres-production")["db"] in dialled and staging not in dialled,
            f"accepted={dialled} left={staging}")

    production = pubs(c, "postgres-production")["db"]
    c.must(reaches(c, container, address, production), "the preview's provider does not answer")
    rc, out, err, _ = poke_key(c, "poke_key", "feature/x", preview_tree())
    c.check("only preview left deploys without the edge rc=0", rc == 0,
            f"rc={rc} {ev(out, err)}")
    dialled, blobs, secrets = held_access(c)
    c.check("a needs entry that leaves the manifest takes its accepts with it",
            production not in dialled and staging not in dialled
            and not reaches(c, container, address, production)
            and not reaches(c, container, address, staging), f"accepted={dialled}")
    c.check("a needs entry that leaves the manifest takes its credentials with it",
            "DB_" not in blobs + secrets, ev(blobs, secrets))
    shop_pw = decrypt_cred(c, "shop-staging", "DB_PASSWORD")
    ok, seen = dials(c, "shop-staging", "shop-staging-api", edge_url(c, shop_pw))
    c.check("the provider still serves its other consumer", ok, seen)

    rc, out, err, _ = poke_key(c, "poke_key", "feature/x", preview_tree("postgres-production"))
    c.check("preview takes the edge back rc=0", rc == 0, f"rc={rc} {ev(out, err)}")
    fresh = decrypt_cred(c, "shop-preview", "DB_PASSWORD")
    ok, seen = dials(c, "shop-preview", container,
                     edge_url(c, fresh, "shop-preview", "postgres-production"))
    c.check("the edge comes back with a new password the provider knows", ok and fresh != pw, seen)
    R(c, ["weedr", "service", "remove", "shop-preview/feature/x"], "remove last preview",
      timeout=300)
    dialled, blobs, secrets = held_access(c)
    c.check("last preview takes its accepts and credentials along",
            production not in dialled and "DB_" not in blobs + secrets,
            f"accepted={dialled} {ev(blobs, secrets)}")


def accepted_ports(c, svc):
    uid = c.vm.run(["id", "-u", svc], timeout=30)[1].strip()
    rc, rules, err = c.vm.run(["iptables-legacy", "-S"], timeout=60)
    c.must(rc == 0 and uid.isdigit(), f"rules of {svc} uid={uid} rc={rc} {ev(err)}")
    return [port for line in rules.splitlines() if re.search(rf"--uid-owner {uid}\b", line)
            for port in re.findall(r"--dport (\d+) .*-j ACCEPT", line)]


def reaches(c, container, address, port):
    return podman_as(c, "shop-preview", "exec", container, "pg_isready", "-q", "-t", "5",
                     "-h", address, "-p", port)[0] == 0


def held_access(c):
    rc, secrets, err = podman_as(c, "shop-preview", "secret", "ls", "--format", "{{.Name}}")
    c.must(rc == 0, f"secrets of shop-preview rc={rc} {ev(err)}")
    blobs = c.vm.run("ls -1 /etc/guarden/creds/shop-preview 2>/dev/null", timeout=30)[1]
    return accepted_ports(c, "shop-preview"), blobs, secrets


def production(c):
    rc, out, err, _ = poke_key(c, PG_KEY, "release", pg_tree())
    c.check("prod provider poke rc=0", rc == 0, ev(out, err))
    c.must(pg_ready(c, "postgres-production"), "prod provider postgres never ready")
    rc, out, err, _ = poke_key(c, "poke_key", "release", shop_tree("vprod8", track="production"))
    text = reg(c, "shop-production")
    c.check("prod poke rc=0 but gate blocked naming AUTH_SECRET",
            rc == 0 and 'state = "blocked"' in text and "AUTH_SECRET" in text,
            f"rc={rc} {ev(out, err, text)}")
    rc, out, err = c.vm.run(["weedr", "service", "start", "shop-production"], timeout=120)
    c.check("prod start refuses naming AUTH_SECRET", rc == 1 and "AUTH_SECRET" in out + err,
            f"rc={rc} {ev(out, err)}")
    for key, val in (("AUTH_SECRET", "prod-auth-8"), ("ADMIN_TOKEN", "prod-admin-8"),
                     ("DB_PASSWORD", "prod-db-pw-8")):
        R(c, ["weedr", "secret", "set", "shop-production", key], f"plant prod {key}",
          input=val + "\n", timeout=120)
    R(c, ["weedr", "secret", "materialise", "shop-production"], "materialise prod", timeout=300)
    R(c, ["weedr", "service", "start", "shop-production"], "start prod shop", timeout=600)
    text = wait_body(c, "shop-production", ["version=vprod8"], timeout=180)
    c.check("prod web serves with its own secrets (not staging's)",
            "version=vprod8" in text
            and f"authfp={fingerprint('prod-auth-8')}" in text
            and f"authfp={fingerprint('auth-secret-8')}" not in text, ev(text))
    rc, out, err = psql(c, "shop-production", "shop-production-api",
                        "SELECT count(*) FROM information_schema.tables "
                        "WHERE table_name='marker8'")
    c.check("prod db starts empty (no staging marker table)",
            rc == 0 and out.strip() == "0", f"rc={rc} {ev(out, err)}")
    previews_share_url(c)


def umami_api(c, svc, path, body=None, token=""):
    argv = ["curl", "-sS", "-m", "20", "-w", "\\n%{http_code}",
            f"http://127.0.0.1:{pubs(c, svc)['umami']}/api/{path}"]
    if token:
        argv += ["-H", f"Authorization: Bearer {token}"]
    if body is not None:
        argv += ["-H", "Content-Type: application/json", "-d", json.dumps(body)]
    rc, out, err = c.vm.run(argv, timeout=60)
    answer, _, status = out.rpartition("\n")
    return status, json.loads(answer) if answer.startswith("{") else ev(answer, err, f"rc={rc}")


def umami_login(c, svc, password):
    return umami_api(c, svc, "auth/login", {"username": "admin", "password": password})


def umami_healthy(c, svc):
    def healthy():
        return podman_as(c, svc, "inspect", "--format", "{{.State.Health.Status}}",
                         f"{svc}-umami")[1].strip() == "healthy"
    ok = c.wait_for(healthy, timeout=300)
    c.check(f"{svc} is healthy", ok,
            "" if ok else ev(*podman_as(c, svc, "logs", "--tail", "30", f"{svc}-umami")[1:]))
    held = pg_admin(c, svc.replace("umami", "postgres"),
                    f"SELECT count(*) FROM pg_database WHERE datname = '{svc}'")
    c.check(f"{svc} has its database in the postgres of its own track", held == "1", held)


def umami_website(c, svc):
    """What the operator does before anything else may reach the instance."""
    status, first = umami_login(c, svc, UMAMI_DEFAULT)
    c.must(status == "200", f"first login of {svc}: {status} {first}")
    status, changed = umami_api(c, svc, "me/password", {
        "currentPassword": UMAMI_DEFAULT, "newPassword": UMAMI_PASSWORD}, first["token"])
    c.check(f"{svc} takes a new admin password and refuses the default one",
            status == "200" and umami_login(c, svc, UMAMI_DEFAULT)[0] == "401",
            f"{status} {changed}")
    token = umami_login(c, svc, UMAMI_PASSWORD)[1]["token"]
    status, website = umami_api(c, svc, "websites", {
        "id": UMAMI_WEBSITE, "name": "shop", "domain": "shop.example.com"}, token)
    c.must(status == "200", f"create a website in {svc}: {status} {website}")
    return token


def umami_answers(c, port):
    return podman_as(c, "shop-staging", "exec", "shop-staging-web", "sh", "-c",
                     f'wget -q -T 5 -O - "http://$HTTP_HOST:{port}/api/heartbeat"')[0] == 0


def post_event(c):
    event = json.dumps({"type": "event", "payload": {
        "website": UMAMI_WEBSITE, "hostname": "shop.example.com", "url": "/cart"}})
    script = ('wget -q -T 10 -O - -U "$1" --header "Content-Type: application/json" '
              '--post-data "$2" "http://$HTTP_HOST:$HTTP_PORT/api/send"')
    return podman_as(c, "shop-staging", "exec", "shop-staging-web", "sh", "-c", script, "sh",
                     "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0",
                     event)


def web_analytics(c):
    services = ("umami-staging", "umami-production")
    for module in services:
        R(c, ["weedr", "module", "add", module], f"module add {module}", timeout=600)
        rc, out, err = podman_as(c, module, "ps", "-q")
        c.check(f"module add starts nothing of {module}, whose login is still the default",
                rc == 0 and not out.strip(), f"rc={rc} {ev(out, err)}")
    routed = ["grep", "-rl", "umami", "/var/lib/guarden/edge/dynamic"]
    c.must(c.vm.run(routed, timeout=60)[0] == 0, "the tracks of this host route no dashboard")
    for svc in services:
        R(c, ["weedr", "expose", "set", svc, "loopback"], f"keep {svc} private", timeout=300)
    rc, out, err = c.vm.run(routed, timeout=60)
    c.check("no route leads to a dashboard kept private", rc == 1, f"rc={rc} {ev(out, err)}")
    rc, out, err = c.vm.run(["weedr", "service", "start", "umami-production"], timeout=600)
    c.check("umami-production waits for its APP_SECRET", rc == 1 and "APP_SECRET" in out + err,
            f"rc={rc} {ev(out, err)}")
    R(c, ["weedr", "secret", "set", "umami-production", "APP_SECRET"], "plant APP_SECRET",
      input="umami-app-secret-8\n", timeout=120)
    for svc in services:
        R(c, ["weedr", "service", "start", svc], f"start {svc}", timeout=900)
        umami_healthy(c, svc)
    token = umami_website(c, "umami-staging")
    status, script = umami_api(c, "umami-staging", "scripts/telemetry")
    c.check("umami reports nothing to its vendor", status == "200" and "disabled" in script,
            f"{status} {script}")

    rc, out, err, _ = poke_key(c, "poke_key", "main", shop_tree("v2s8", counted=True))
    c.check("shop poke that needs umami-staging rc=0", rc == 0, f"rc={rc} {ev(out, err)}")
    wait_body(c, "shop-staging", ["version=v2s8"], timeout=180)
    rc, out, err = post_event(c)
    end = int(time.time() * 1000) + 3_600_000
    status, stats = umami_api(c, "umami-staging", f"websites/{UMAMI_WEBSITE}/stats"
                              f"?startAt={end - 86_400_000}&endAt={end}", token=token)
    c.check("an event posted from the consumer's container is counted once",
            rc == 0 and status == "200" and int(stats["pageviews"]) == 1,
            f"rc={rc} {ev(out, err)} {status} {stats}")
    own, other = (umami_answers(c, pubs(c, f"umami-{track}")["umami"])
                  for track in ("staging", "production"))
    c.check("the consumer reaches the umami of its own track and not the other one",
            own and not other, f"staging={own} production={other}")


def cloud_api(c, path, body=None):
    argv = ["curl", "-sS", "-m", "20", "-o", "/dev/null", "-w", "%{http_code}",
            f"http://127.0.0.1:{pubs(c, 'oxicloud-production')['oxicloud']}/{path}"]
    if body is not None:
        argv += ["-H", "Content-Type: application/json", "-d", json.dumps(body)]
    return c.vm.run(argv, timeout=60)[1]


def cloud(c):
    svc = "oxicloud-production"
    R(c, ["weedr", "module", "add", "oxicloud"], "module add oxicloud", timeout=600)
    R(c, ["weedr", "expose", "set", svc, "loopback"], f"keep {svc} private", timeout=300)
    R(c, ["weedr", "secret", "set", svc, "OXICLOUD_JWT_SECRET"], "plant OXICLOUD_JWT_SECRET",
      input="oxicloud-jwt-secret-of-scenario-8\n", timeout=120)
    R(c, ["weedr", "service", "start", svc], f"start {svc}", timeout=900)
    ready = c.wait_for(lambda: cloud_api(c, "ready") == "200", timeout=300)
    c.check("oxicloud reaches its database with nothing but its own secret planted", ready,
            "" if ready else ev(*podman_as(c, svc, "logs", "--tail", "30", f"{svc}-oxicloud")[1:]))
    login = {"username": "admin", "password": "oxicloud-admin-8"}
    made = cloud_api(c, "api/setup", {**login, "email": "admin@shop.example.com"})
    c.check("the first oxicloud account is made on the loopback and logs in",
            made == "201" and cloud_api(c, "api/auth/login", login) == "200", f"setup={made}")
    stranger = {"username": "stranger", "password": "oxicloud-stranger-8",
                "email": "stranger@shop.example.com"}
    refused = [cloud_api(c, path, stranger) for path in ("api/auth/register", "api/setup")]
    c.check("nobody else can sign up to oxicloud", refused == ["403", "403"], f"{refused}")
    url = podman_as(c, svc, "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}",
                    f"{svc}-oxicloud")[1]
    c.check("oxicloud links to its name on the host's own domain",
            "OXICLOUD_BASE_URL=https://oxicloud.example.com" in url.split(), ev(url))
    rc, out, err = podman_as(c, svc, "stop", f"{svc}-oxicloud")
    c.must(rc == 0, f"stop the oxicloud container rc={rc}: {ev(out, err)}")
    back = c.wait_for(lambda: cloud_api(c, "api/auth/login", login) == "200", timeout=180)
    c.check("oxicloud comes back by itself with its accounts", back)
    volume = f"/var/lib/guarden/services/{svc}/state/oxicloud-data"
    c.check("oxicloud keeps its files in a snapshotted volume",
            c.vm.run(["btrfs", "subvolume", "show", volume], timeout=30)[0] == 0
            and f"{svc}-oxicloud-data" in c.vm.run(["snapper", "list-configs"], timeout=60)[1])


def missing_key(c):
    rc, out, err, _ = poke_key(c, "poke_key", "main", shop_tree("v1s8", missing=True))
    c.check("pick of key absent from root schema refused rc=2 naming it",
            rc == 2 and "MISSING_KEY" in out + err, f"rc={rc} {ev(out, err)}")
    text = wait_body(c, "shop-staging", ["version=v2s8"], timeout=120)
    c.check("staging unchanged after missing-key refusal", "version=v2s8" in text, ev(text))
    two_apps(c)


def two_apps(c):
    services = ("shop-db-staging", "shop-web-staging")
    rc, out, err, _ = poke_key(c, "poke_key", "main", twoapp_tree(needs_unshipped=True))
    made = [svc for svc in services
            if c.vm.run(["id", "-u", svc], timeout=30)[0] == 0
            or c.vm.run(["test", "-e", f"/var/lib/guarden/registry/{svc}.toml"], timeout=30)[0]
            == 0]
    c.check("one app needing an unshipped app refuses the whole poke rc=2, neither app made",
            rc == 2 and "needs the app 'worker'" in out + err and not made,
            f"rc={rc} made={made} {ev(out, err)}")
    rc, out, err, _ = poke_key(c, "poke_key", "main", twoapp_tree())
    uid_db = c.vm.run(["id", "-u", "shop-db-staging"], timeout=30)[1].strip()
    uid_web = c.vm.run(["id", "-u", "shop-web-staging"], timeout=30)[1].strip()
    c.check("two-app poke rc=0 first try: two services, different uids",
            rc == 0 and uid_db.isdigit() and uid_web.isdigit() and uid_db != uid_web,
            f"rc={rc} uid_db={uid_db} uid_web={uid_web} {ev(out, err)}")

    def web_sees():
        script = ('for name in "$DB_ODOO_DATABASE" "$DB_BTCPAY_DATABASE"; do '
                  'PGPASSWORD=$(cat /run/secrets/DB_PASSWORD) psql -h "$DB_HOST" -p "$DB_PORT" '
                  '-U "$DB_USER" -d "$name" -Atc '
                  '"SELECT current_user || \'@\' || current_database()"; done; echo "$RELEASE"')
        _, out2, err2 = podman_as(c, "shop-web-staging", "exec", "shop-web-staging-web", "sh",
                                  "-c", script)
        seen[:] = [ev(out2, err2)]
        return out2.split()

    seen = []
    logins = ["shop-web-staging@shop-web-staging-odoo", "shop-web-staging@shop-web-staging-btcpay"]
    ok = c.wait_for(lambda: web_sees() == [*logins, "first"], timeout=300)
    c.check("web logs in to both its databases from the same poke (db never started by hand)",
            ok, *seen)
    roles = pg_admin(c, "shop-db-staging", "SELECT string_agg(rolname, ',') FROM pg_roles "
                                           "WHERE rolname LIKE 'shop-web-staging%'")
    owners = pg_admin(c, "shop-db-staging", "SELECT datname || ':' || pg_get_userbyid(datdba) "
                      "FROM pg_database WHERE datname LIKE 'shop-web-staging%' ORDER BY datname")
    c.check("both databases belong to one role named after the consumer",
            roles == "shop-web-staging" and owners.split() == [
                "shop-web-staging-btcpay:shop-web-staging",
                "shop-web-staging-odoo:shop-web-staging"], f"roles={roles} owners={owners}")

    for verb in ("stop", "start"):
        R(c, ["weedr", "service", verb, "shop-web-staging"], f"{verb} the web app", timeout=600)
    rc, out, err = c.vm.run(
        ["sh", "-c", "cd /var/lib/guarden/services/shop-web-staging && "
         "ls state && find home -path 'home/.guarden/*.yml'"], timeout=30)
    c.check("an app below the root is held to its track's own manifest, not to its base one",
            rc == 0 and out.split() == ["data"], f"rc={rc} {ev(out, err)}")
    ok = c.wait_for(lambda: web_sees() == [*logins, "first"], timeout=300)
    c.must(ok, f"web after its restart: {seen}")

    running = [info(c, "shop-db-staging", "db"), info(c, "shop-web-staging")]
    c.must(all(ok for ok, _ in running), f"inspect both apps: {running}")
    rc, out, err, _ = poke_key(c, "poke_key", "main", twoapp_tree())
    after = [info(c, "shop-db-staging", "db"), info(c, "shop-web-staging")]
    c.check("poke of an unchanged two-app tree rc=0 restarts neither container",
            rc == 0 and after == running, f"rc={rc} {running} -> {after} {ev(out, err)}")

    ok, before = info(c, "shop-db-staging", "db")
    c.must(ok, f"inspect db: {before}")
    rc, out, err, _ = poke_key(c, "poke_key", "main", twoapp_tree(failing_build=True))
    c.check("one app's failed build is rc=1 and named",
            rc == 1 and "the build of shop-db-staging failed" in out + err,
            f"rc={rc} {ev(out, err)}")
    ok = c.wait_for(lambda: web_sees() == [*logins, "second"], timeout=120)
    c.check("the app after the failed one deployed and still reaches its provider", ok, *seen)
    _, after = info(c, "shop-db-staging", "db")
    c.check("the app whose build failed kept its container", after == before,
            f"{before} -> {after}")


STEPS = [
    ("setup grants shop+pg", setup),
    ("3.2 provider staging up", provider),
    ("3.1 shop first poke, plant, start, assert four", shop_first),
    ("3.1 restart while the credentials are materialised", starts_while_materialised),
    ("3.2 rotate db password and redeploy", rotation),
    ("3.3 production empty + own secrets", production),
    ("3.4 umami counts the consumer's events", web_analytics),
    ("3.5 oxicloud with a database of its own", cloud),
    ("3.7 missing schema key refused", missing_key),
]
