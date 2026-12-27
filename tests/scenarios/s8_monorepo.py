import re
from pathlib import Path

from driver import local_run, tree
from kit import (
    IMAGE,
    R,
    ev,
    fingerprint,
    podman_as,
    reg,
    setup_host,
    wait_body,
)

S = {"n": 0}
PG_KEY = "pg_key"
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


def next_sha():
    S["n"] += 1
    return f"{0xB8000 + S['n']:07x}"


def pg_tree():
    return {
        ".guarden/service.yml": (
            "project: postgres\nunits: .guarden/quadlet/\nprovides:\n  - db\nstate:\n"
            "  - pgdata\nports:\n  - container: db\n    port: 5432\n"),
        ".guarden/quadlet/db.container": (
            "[Container]\nImage=docker.io/library/postgres:17-alpine\n"
            "Volume=pgdata:/var/lib/postgresql/data\n"
            "Environment=PGDATA=/var/lib/postgresql/data/pgdata\n"
            "Environment=POSTGRES_PASSWORD=pg-super-fixture\n"),
    }


def shop_tree(version, track="staging", missing=False):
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


def twoapp_tree():
    db_manifest = ("project: shop\nunits: .guarden/quadlet/\nprovides:\n  - db\nstate:\n"
                   "  - pgdata\nports:\n  - container: db\n    port: 5432\n")
    web_manifest = ("project: shop\nunits: .guarden/quadlet/\nstate:\n  - data\n"
                    "build:\n  - container: web\n    image: localhost/shop2-web:latest\n"
                    "    context: .\n    dockerfile: Containerfile.api\n"
                    "needs:\n  - service: shop-db-staging\n    as: db\n    port: 5432\n"
                    "    auth: database\n    url: [DATABASE_URL]\n"
                    "ports:\n  - container: web\n    port: 8080\n")
    return {
        "apps/db/.guarden/service.yml": db_manifest,
        "apps/db/.guarden/quadlet/db.container": (
            "[Container]\nImage=docker.io/library/postgres:17-alpine\n"
            "Volume=pgdata:/var/lib/postgresql/data\n"
            "Environment=PGDATA=/var/lib/postgresql/data/pgdata\n"
            "Environment=POSTGRES_PASSWORD=pg-super-fixture\n"),
        "apps/web/.guarden/service.yml": web_manifest,
        "apps/web/Containerfile.api": APIFILE,
        "apps/web/.guarden/quadlet/web.container": (
            "[Container]\nImage=localhost/shop2-web:latest\nVolume=data:/data\n"),
    }


def poke_key(c, keyname, ref, files):
    sha = next_sha()
    rc, out, err = c.vm.poke(c.vm.workdir / keyname, ref, sha, tree(files))
    return rc, out, err, sha


def env_fp(c, svc, container, var):
    script = f'printf %s "${var}" | sha256sum | cut -d" " -f1'
    rc, out, err = podman_as(c, svc, "exec", container, "sh", "-c", script)
    return out.strip() if rc == 0 else f"rc={rc} {ev(out, err)}"


def psql(c, svc, container, sql, urlvar=True):
    script = f'psql "$DATABASE_URL" -Atc "{sql}"' if urlvar else sql
    args = (["exec", container, "sh", "-c", script] if urlvar
            else ["exec", container, "psql", "-Atc", sql])
    return podman_as(c, svc, *args)


def setup(c):
    setup_host(c)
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

    def ready():
        rc2, _, _ = podman_as(c, "postgres-staging", "exec", "postgres-staging-db",
                              "pg_isready", "-q", "-U", "postgres")
        return rc2 == 0
    if not c.wait_for(ready, timeout=300):
        rcp, ps, errp = podman_as(c, "postgres-staging", "ps", "-a")
        rcl, logs, errl = podman_as(c, "postgres-staging", "logs", "--tail", "30",
                                    "postgres-staging-db")
        rcu, unit, erru = c.vm.run(
            ["systemctl", "--user", "--machine", "postgres-staging@", "status", "db.service",
             "--no-pager"], timeout=60)
        c.must(False, f"provider never ready ps_rc={rcp} {ev(ps, errp)} logs_rc={rcl} "
                      f"{ev(logs, errl)} unit_rc={rcu} {ev(unit, erru)}")


def pubs(c, svc):
    sec = reg(c, svc).split("[publication]")[-1].split("[")[0]
    return dict(re.findall(r"^(\w+) = (\d+)$", sec, re.M))


def expected_url_fp(c, pw):
    port = pubs(c, "postgres-staging")["db"]
    url = f"postgres://shop-staging:{pw}@postgres-staging:{port}/shop-staging"
    return fingerprint(url)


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


def rotation(c):
    R(c, ["weedr", "secret", "set", "shop-staging", "DB_PASSWORD"], "rotate DB password",
      input="rotated-pw-8\n", timeout=120)
    R(c, ["weedr", "secret", "materialise", "shop-staging"], "materialise rotated", timeout=300)
    R(c, ["weedr", "service", "restart", "shop-staging"], "restart after rotation", timeout=600)
    rc, out, err = psql(c, "shop-staging", "shop-staging-api", "select 1")
    new_fp = expected_url_fp(c, "rotated-pw-8")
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


def prod_ready(c):
    def ready():
        rc2, _, _ = podman_as(c, "postgres-production", "exec", "postgres-production-db",
                              "pg_isready", "-q", "-U", "postgres")
        return rc2 == 0
    c.must(c.wait_for(ready, timeout=300), "prod provider postgres never ready")


def production(c):
    rc, out, err, _ = poke_key(c, PG_KEY, "release", pg_tree())
    c.check("prod provider poke rc=0", rc == 0, ev(out, err))
    prod_ready(c)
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


def missing_key(c):
    rc, out, err, _ = poke_key(c, "poke_key", "main", shop_tree("v1s8", missing=True))
    c.check("pick of key absent from root schema refused rc=2 naming it",
            rc == 2 and "MISSING_KEY" in out + err, f"rc={rc} {ev(out, err)}")
    text = wait_body(c, "shop-staging", ["version=v2s8"], timeout=120)
    c.check("staging unchanged after missing-key refusal", "version=v2s8" in text, ev(text))
    rc, out, err, _ = poke_key(c, "poke_key", "main", twoapp_tree())
    uid_db = c.vm.run(["id", "-u", "shop-db-staging"], timeout=30)[1].strip()
    uid_web = c.vm.run(["id", "-u", "shop-web-staging"], timeout=30)[1].strip()
    symptom_race = rc != 0 and "did not answer its version" in out + err
    race_defect = ("#new: same-poke database provisioning races provider initdb "
                   "(edges.py:694 _check_version has no readiness wait; provision "
                   "defers only when the container is absent from ps, not while "
                   "postgres is still initialising)") if symptom_race else None
    c.check("two-app poke rc=0: two services, different uids",
            rc == 0 and uid_db.isdigit() and uid_web.isdigit() and uid_db != uid_web,
            f"rc={rc} uid_db={uid_db} uid_web={uid_web} {ev(out, err)}",
            defect=race_defect)

    def select_one():
        rc2, out2, err2 = psql(c, "shop-web-staging", "shop-web-staging-web", "select 1")
        return out2 if rc2 == 0 and out2.strip() == "1" else None

    seen = None if symptom_race else c.wait_for(select_one, timeout=300)
    c.check("web SELECT 1 via DATABASE_URL from the same poke (db never started by hand)",
            seen is not None, ev(seen or ""), defect=race_defect)


STEPS = [
    ("setup grants shop+pg", setup),
    ("3.2 provider staging up", provider),
    ("3.1 shop first poke, plant, start, assert four", shop_first),
    ("3.2 rotate db password and redeploy", rotation),
    ("3.3 production empty + own secrets", production),
    ("3.7 missing schema key refused", missing_key),
]
