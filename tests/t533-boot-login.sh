#!/usr/bin/env bash
# machine: fresh
# Boot autostart, basicauth rotation, stakes as guarden, module volumes,
# snapper cleanup reporting, and soil --check after a boot, in sequence.
#
# A suite cannot reboot its own machine and continue (the exec session dies
# with init), so "after a reboot" here is the honest in-suite equivalent the
# S4 scenario could not use either: the service user managers are stopped
# and started again (that is exactly the transaction linger runs at boot,
# generators included), and the sysctl/firewall/creds units are restarted.
# What a real reboot adds beyond that is the subject of the route_localnet
# leg below: a live sysctl value reset to its kernel default, then the boot
# unit putting it back.

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

id -u operator >/dev/null 2>&1 || {
    getent group operator >/dev/null 2>&1 || groupadd --system operator
    useradd --system --no-create-home --gid operator --shell /usr/sbin/nologin operator
}
ensure_accounts
stage_config guarden-measured.toml
stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil storage --apply
assert_not_rejected
run soil sysctl --apply
assert_not_rejected
run soil install --apply
assert_not_rejected
run soil firewall --apply
assert_not_rejected
run soil units --apply
assert_not_rejected

# --- item 4: the two modules whose manifests mounted undeclared volumes ----

sed -i '/^alias = /a tunnel_domain = "tunnel.example.com"' /etc/guarden/guarden.toml
run weedr module add cloudflared
assert_exit 0
run soil units --apply
assert_exit 0
for mod in oxicloud vaultwarden; do
    run weedr module add "$mod"
    assert_exit 0
done
assert_file_exists /var/lib/guarden/registry/oxicloud-production.toml
assert_file_exists /var/lib/guarden/registry/vaultwarden-production.toml
assert_subvolume /var/lib/guarden/services/oxicloud-production/state/oxicloud-data
assert_subvolume /var/lib/guarden/services/vaultwarden-production/state/vaultwarden-data
assert_snapper_config oxicloud-production-oxicloud-data NUMBER_CLEANUP yes
assert_snapper_config vaultwarden-production-vaultwarden-data NUMBER_CLEANUP yes

# --- items 1+2 setup: gate, a routed service with a minted login -----------

run weedr module add gate-traefik
assert_exit 0
staged=$GUARDEN_PREFIX/var/lib/guarden/staging/routed/9f2c1ab
mkdir -p "$staged"
cp -r "$GUARDEN_ROOT/fixtures/projects/routed/." "$staged/"
run weedr service ingest routed-staging --from poke routed@9f2c1ab
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
run weedr service start traefik-production
assert_exit 0
run weedr service start routed-staging
assert_exit 0

edge_registry=/var/lib/guarden/registry/traefik-production.toml
ws_pub=$(sed -n 's/^websecure = \([0-9]*\)$/\1/p' "$edge_registry")
[ -n "$ws_pub" ] || _fail "the edge allocated no websecure publication"

minted=$(systemd-creds decrypt --with-key=host /etc/guarden/creds/routed-staging/GUARDEN_BASICAUTH.cred)
[ -n "$minted" ] || _fail "no minted basicauth login to dial with"

dial() {
    curl -sk -m 10 -o /dev/null -w '%{http_code}' -u "routed-staging:$1" \
        --resolve "staging.web:$ws_pub:127.0.0.1" "https://staging.web:$ws_pub/" || true
}

code=$(dial "$minted")
[ "$code" = "200" ] || _fail "minted login dialled $code before rotation, want 200"
code=$(dial wrong-password)
[ "$code" = "401" ] || _fail "wrong login dialled $code before rotation, want 401"

# --- item 1: autostart after the user managers come back -------------------
#
# The wants links are the mechanism: generated units refuse `systemctl
# enable`, so guarden links them into default.target.wants itself, named by
# unit and pointing at the generator's output. A link named for the stem and
# pointing at the stem is a self-loop no manager will ever follow.

routed_uid=$(id -u routed-staging)
edge_uid=$(id -u traefik-production)
wants_dir=/var/lib/guarden/services/routed-staging/home/.config/systemd/user/default.target.wants
assert_link "$wants_dir/web.service" "/run/user/$routed_uid/systemd/generator/web.service"
assert_link "$wants_dir/routed.service" "/run/user/$routed_uid/systemd/generator/routed.service"
[ ! -e "$wants_dir/web" ] || _fail "default.target.wants/web exists: the old self-loop link"

run systemctl stop "user@$routed_uid.service"
assert_exit 0
run systemctl stop "user@$edge_uid.service"
assert_exit 0
run systemctl start "user@$routed_uid.service"
assert_exit 0
run systemctl start "user@$edge_uid.service"
assert_exit 0

for _ in $(seq 1 30); do
    run systemctl --user --machine routed-staging@ is-active web.service
    [ "$(cat "$GUARDEN_STDOUT")" = "active" ] && break
    sleep 2
done
assert_stdout_has "active"
for _ in $(seq 1 30); do
    run systemctl --user --machine traefik-production@ is-active traefik.service
    [ "$(cat "$GUARDEN_STDOUT")" = "active" ] && break
    sleep 2
done
assert_stdout_has "active"
for _ in $(seq 1 15); do
    code=$(dial "$minted")
    [ "$code" = "200" ] && break
    sleep 2
done
[ "$code" = "200" ] || _fail "minted login dialled $code after manager restart, want 200"

# --- item 2: rotation takes effect at the edge -----------------------------

newpw='rotated-login-t533'
run weedr secret set routed-staging GUARDEN_BASICAUTH <<<"$newpw"
assert_exit 0
assert_stdout_has "planted GUARDEN_BASICAUTH"
assert_stdout_lacks "$newpw"
expected=$(python3 -c "
import base64, hashlib, sys
print('{SHA}' + base64.b64encode(hashlib.sha1(sys.argv[1].encode()).digest()).decode())
" "$newpw")
entry=$(cat /var/lib/guarden/edge/basicauth/routed-staging.htpasswd)
[ "$entry" = "routed-staging:$expected" ] \
    || _fail "htpasswd entry is '$entry', want routed-staging:$expected"

for _ in $(seq 1 15); do
    code=$(dial "$newpw")
    [ "$code" = "200" ] && break
    sleep 2
done
[ "$code" = "200" ] || _fail "rotated login dialled $code after rotation, want 200"
code=$(dial "$minted")
[ "$code" = "401" ] || _fail "old login dialled $code after rotation, want 401"

# --- item 3: stakes pin as the guarden user --------------------------------

stage_poke myapp 9f2c1ab
run weedr service ingest myapp-staging --from poke myapp@9f2c1ab
assert_exit 0
run soil storage --apply
assert_exit 0
run snapper -c myapp-staging-data create --cleanup-algorithm number --description "pin probe"
assert_exit 0

run runuser -u guarden -- stakes pin "myapp-staging:data@1" "t533 pin probe"
assert_exit 0
assert_stdout_has "pinned myapp-staging:data@1"
assert_file_exists "/var/lib/guarden/stakes/myapp-staging:data@1"
assert_owner "/var/lib/guarden/stakes/myapp-staging:data@1" guarden:guarden
assert_snapshot_marked myapp-staging-data 1 no

run runuser -u guarden -- stakes pin "myapp-staging:data@9999" "never taken"
assert_exit 1
assert_stderr_has "myapp-staging:data@9999"
assert_file_missing "/var/lib/guarden/stakes/myapp-staging:data@9999"

run runuser -u guarden -- stakes pin "nosuchservice-production:data@1" "no such service"
assert_exit 1
assert_stderr_has "nosuchservice-production"

run weedr pin sync
assert_exit 0
assert_snapshot_marked myapp-staging-data 1 yes

# --- item 5: cleanup unit attempts every config and reports failure --------
#
# `snapper cleanup space` segfaults (139) in this snapper on a qgroup-less
# filesystem, qgroups enabled or not (measured). The unit must still clean
# every other configuration and algorithm, and must end failed rather than
# success. Timeline cleanup needs no quota, so reaping is observable there:
# staging's daily limit is 0-0 and root's is 0-7 by the shipped tracks.

for cfg in myapp-staging-data root; do
    snapper -c "$cfg" set-config TIMELINE_MIN_AGE=0
    snapper -c "$cfg" set-config TIMELINE_LIMIT_DAILY=0-0
    snapper -c "$cfg" set-config TIMELINE_LIMIT_WEEKLY=0-0
    snapper -c "$cfg" set-config TIMELINE_LIMIT_MONTHLY=0-0
    snapper -c "$cfg" set-config TIMELINE_LIMIT_QUARTERLY=0-0
done
for i in 1 2 3 4 5 6; do
    snapper -c myapp-staging-data create --cleanup-algorithm timeline --description "t533 reap probe" >/dev/null 2>&1 || true
done
for i in 1 2 3 4 5 6 7 8 9; do
    snapper -c root create --cleanup-algorithm timeline --description "t533 reap probe" >/dev/null 2>&1 || true
done
before_staging=$(snapper --machine-readable json -c myapp-staging-data list | python3 -c "
import json,sys
doc=json.load(sys.stdin)['myapp-staging-data']
print(sum(1 for e in doc if e.get('cleanup') == 'timeline'))")
before_root=$(snapper --machine-readable json -c root list | python3 -c "
import json,sys
doc=json.load(sys.stdin)['root']
print(sum(1 for e in doc if e.get('cleanup') == 'timeline'))")
[ "$before_staging" -ge 6 ] || _fail "staging timeline setup made $before_staging snapshots"
[ "$before_root" -ge 9 ] || _fail "root timeline setup made $before_root snapshots"

sleep 3
since=$(date '+%Y-%m-%d %H:%M:%S')
run systemctl start guarden-snapper-cleanup.service
assert_exit 1
run journalctl -u guarden-snapper-cleanup.service --since "$since" --no-pager
assert_stdout_has "myapp-staging-data timeline"
assert_stdout_has "root timeline"
run systemctl show guarden-snapper-cleanup.service -p Result --value
assert_stdout_has "exit-code"

after_staging=$(snapper --machine-readable json -c myapp-staging-data list | python3 -c "
import json,sys
doc=json.load(sys.stdin)['myapp-staging-data']
print(sum(1 for e in doc if e.get('cleanup') == 'timeline'))")
after_root=$(snapper --machine-readable json -c root list | python3 -c "
import json,sys
doc=json.load(sys.stdin)['root']
print(sum(1 for e in doc if e.get('cleanup') == 'timeline'))")
[ "$after_staging" -lt "$before_staging" ] \
    || _fail "staging timeline snapshots $before_staging -> $after_staging: cleanup did not run"
[ "$after_root" -lt "$before_root" ] \
    || _fail "root timeline snapshots $before_root -> $after_root: cleanup stopped at the first config"

snapper -c root set-config TIMELINE_LIMIT_DAILY=0-7
snapper -c root set-config TIMELINE_LIMIT_WEEKLY=0-4
snapper -c root set-config TIMELINE_LIMIT_MONTHLY=0-6
snapper -c root set-config TIMELINE_LIMIT_QUARTERLY=0-2
snapper -c myapp-staging-data set-config TIMELINE_LIMIT_WEEKLY=0-4
snapper -c myapp-staging-data set-config TIMELINE_LIMIT_MONTHLY=0-6
snapper -c myapp-staging-data set-config TIMELINE_LIMIT_QUARTERLY=0-2

# --- item 6: soil --check with nothing changed, and the mode ----------------

run soil --check
assert_exit 0

sum_before=$(sha256sum /etc/guarden/guarden.toml | cut -d' ' -f1)
run chmod 0644 /etc/guarden/guarden.toml
run soil install --check
assert_exit 1
assert_stderr_has "guarden.toml"
run soil install --apply
assert_exit 0
mode=$(stat -c %a /etc/guarden/guarden.toml)
[ "$mode" = "640" ] || _fail "guarden.toml mode after apply is $mode, want 640"
sum_after=$(sha256sum /etc/guarden/guarden.toml | cut -d' ' -f1)
[ "$sum_before" = "$sum_after" ] || _fail "apply rewrote guarden.toml content while fixing its mode"

# A per-interface sysctl dropped at boot (interface not there when the boot
# sysctl pass ran) is drift; the boot unit puts it back.
iface=$(ip -4 route show default | awk '{print $5; exit}')
sysctl -w "net.ipv4.conf.$iface.route_localnet=0" >/dev/null
run soil sysctl --check
assert_exit 1
assert_stderr_has "route_localnet"
run systemctl restart guarden-sysctl.service
assert_exit 0
value=$(sysctl -n "net.ipv4.conf.$iface.route_localnet")
[ "$value" = "1" ] || _fail "route_localnet is $value after guarden-sysctl restart, want 1"
run soil sysctl --check
assert_exit 0

# The rest of the boot-entered units, restarted as a boot restarts them:
# nothing about the host changed, so --check must stay clean.
run timeout 90 systemctl restart guarden-firewall.service guarden-creds.path guarden-hosts.path
assert_exit 0
sleep 3
run soil --check
assert_exit 0

echo "ok t533-boot-login.sh"
