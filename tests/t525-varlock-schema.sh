#!/usr/bin/env bash
# A native varlock schema, an `@import` from the tree root, and the manifest
# `env:` list: the credential gate sees the imported key, and the container
# receives one key as a variable and the other as a file.
#
# The tree is a two-app poke. The web app's schema is the native varlock form
# (`KEY=` under a decorator block, header ending `# ---`) and imports
# `ROOT_SECRET` from the tree-root schema with a `pick=`. Nothing in the web
# app declares that key itself, so a gate that blocked on it read the import —
# the old comment-only parser yields zero keys for this tree and the gate
# would have reported nothing missing at all.
#
# `env: [APP_TOKEN]` in the web manifest is the native spelling of the
# comment dialect's `@type env`, which varlock refuses (`unknown data type:
# env`). The rendered unit is asserted, and then a real container is run under
# the service user with the store the plant materialised, carrying the exact
# `Secret=` specs the unit renders: the env key arrives as a variable and
# nowhere else, the mount key as `/run/secrets/ROOT_SECRET`.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

ROOT_VALUE=root-imported-value-525
APP_VALUE=app-token-value-525

cleanup() {
    local rc=0
    local home=/var/lib/guarden/services/shop-web-production/home
    if id shop-web-production >/dev/null 2>&1; then
        # The probe image and its storage go before the purge: a root `rm -rf`
        # over a rootless podman store can leave the overlay tree standing.
        runuser -u shop-web-production -- env -C "$home" podman rm -af >/dev/null 2>&1 || true
        runuser -u shop-web-production -- env -C "$home" podman rmi localhost/shop-web-probe:latest >/dev/null 2>&1 || true
        runuser -u shop-web-production -- env -C "$home" podman unshare rm -rf "$home/.local/share/containers/storage" >/dev/null 2>&1 || true
    fi
    for name in shop-web-staging shop-web-production; do
        purge "$name" || rc=1
        assert_no_service_left "$name" || rc=1
    done
    rm -rf /var/lib/guarden/staging/shop
    return "$rc"
}
trap cleanup EXIT
cleanup || true

stage_config guarden-measured.toml
stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected

# The materialiser's units are moved aside, as in t60-secrets: this golden has
# no service-user podman session to start them into, and `secret set` would
# report the unit instead of the plant. The materialise below is explicit.
for unit in guarden-creds.path guarden-creds-boot.service; do
    if [ -e "/etc/systemd/system/$unit" ]; then
        mv "/etc/systemd/system/$unit" "/etc/systemd/system/$unit.off"
    fi
done
systemctl daemon-reload

staged=/var/lib/guarden/staging/shop/9f2c1ab
seed "$staged/.env.schema" \
    '# The tree-root schema both apps import from.' \
    '# @defaultSensitive=true' \
    '# @defaultRequired=true' \
    '# ---' \
    '' \
    '# @example=EXAMPLE-root-secret' \
    'ROOT_SECRET=' \
    'ROOT_UNUSED='
seed "$staged/apps/web/.guarden/.env.schema" \
    '# @import(../../../.env.schema, pick=[ROOT_SECRET])' \
    '# @defaultSensitive=true' \
    '# @defaultRequired=true' \
    '# ---' \
    '' \
    '# @example=EXAMPLE-app-token' \
    'APP_TOKEN='
seed "$staged/apps/web/.guarden/service.yml" \
    'project: shop' \
    'units: .guarden/quadlet/' \
    'schema: .guarden/.env.schema' \
    'env:' \
    '  - APP_TOKEN'
seed "$staged/apps/web/.guarden/quadlet/web.container" \
    '[Unit]' \
    'Description=shop web' \
    '' \
    '[Container]' \
    'Image=docker.io/library/busybox:latest'
seed "$staged/apps/api/.guarden/.env.schema" \
    '# ---' \
    'API_KEY='
seed "$staged/apps/api/.guarden/service.yml" \
    'project: shop' \
    'units: .guarden/quadlet/' \
    'schema: .guarden/.env.schema'
seed "$staged/apps/api/.guarden/quadlet/api.container" \
    '[Unit]' \
    'Description=shop api' \
    '' \
    '[Container]' \
    'Image=docker.io/library/busybox:latest'
printf '%s\n' 'services: [shop-web-production]' >"$staged/guarden-poke.json"
mkdir -p /var/lib/guarden/staging/shop/HEAD
chmod -R a+rX "$staged"

run weedr service ingest shop-web-production --from poke shop@9f2c1ab
assert_exit 0

registry=/var/lib/guarden/registry
home=/var/lib/guarden/services/shop-web-production/home
unit=$home/.config/containers/systemd/web.container

# The rendered unit names both keys: the imported one as a mount, the `env:`
# one as a variable. `ROOT_UNUSED` is not picked, so it is never requested.
assert_file_has "$unit" "Secret=ROOT_SECRET,type=mount"
assert_file_has "$unit" "Secret=APP_TOKEN,type=env"
assert_file_lacks "$unit" "ROOT_UNUSED"

# The gate on the gated track blocks on the imported key before anything is
# planted. A schema read as zero keys would report ready here.
run weedr service gate shop-web-production
assert_exit 1
assert_stderr_has "missing required key: ROOT_SECRET"
assert_file_has "$registry/shop-web-production.toml" 'state = "blocked"'

run weedr secret set shop-web-production ROOT_SECRET <<<"$ROOT_VALUE"
assert_exit 0
run weedr service gate shop-web-production
assert_exit 1
assert_stderr_has "missing required key: APP_TOKEN"

run weedr secret set shop-web-production APP_TOKEN <<<"$APP_VALUE"
assert_exit 0
run weedr secret materialise shop-web-production
assert_exit 0
assert_stdout_has "ROOT_SECRET"
assert_stdout_has "APP_TOKEN"

run weedr service gate shop-web-production
assert_exit 0
assert_stdout_has "gate ready"
assert_file_has "$registry/shop-web-production.toml" 'state = "ready"'

# A render from the service's own home, which the renderer cannot enter: the
# staged copy has to carry the root schema the import names, or the new unit
# asks for nothing it should.
run weedr service add shop-web-staging --from shop-web-production
assert_exit 0
copied=/var/lib/guarden/services/shop-web-staging/home/.config/containers/systemd/web.container
assert_file_has "$copied" "Secret=ROOT_SECRET,type=mount"
assert_file_has "$copied" "Secret=APP_TOKEN,type=env"
assert_file_lacks "$copied" "ROOT_UNUSED"

# The container itself, run as the service user against the store the plant
# materialised, with the very `Secret=` specs asserted in the unit above.
apt_waits install -y busybox-static
assert_executable /bin/busybox
hop=/tmp/guarden-t525-hop
hop_tar=/tmp/guarden-t525-hop.tar
mkdir -p "$hop/bin"
cp /bin/busybox "$hop/bin/busybox"
tar -C "$hop" -cf "$hop_tar" .
chmod 644 "$hop_tar"
run_installed env -C "$home" runuser -u shop-web-production -- podman import \
    --change 'CMD ["/bin/busybox","sleep","3600"]' "$hop_tar" \
    localhost/shop-web-probe:latest
assert_exit 0
run_installed env -C "$home" runuser -u shop-web-production -- podman run --rm \
    --secret APP_TOKEN,type=env --secret ROOT_SECRET,type=mount \
    localhost/shop-web-probe:latest /bin/busybox sh -c \
    'printf "env=%s file=%s envfile=%s\n" "$APP_TOKEN" "$(cat /run/secrets/ROOT_SECRET)" "$(test -e /run/secrets/APP_TOKEN && echo present || echo absent)"'
assert_exit 0
assert_stdout_has "env=$APP_VALUE"
assert_stdout_has "file=$ROOT_VALUE"
assert_stdout_has "envfile=absent"
