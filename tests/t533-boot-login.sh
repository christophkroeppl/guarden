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
[ -e "$wants_dir/web.service" ] || _fail "web.service autostart link target does not exist"
[ ! -L "$wants_dir/routed-pod.service" ] || _fail "pod unit linked for boot; containers pull it in"
[ ! -L "$wants_dir/routed.service" ] || _fail "pod stem linked for boot under the wrong name"
[ ! -L "$wants_dir/web" ] || _fail "default.target.wants/web exists: the old self-loop link"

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
[ "$(cat "$GUARDEN_STDOUT")" = "active" ] || _fail "web.service is $(cat "$GUARDEN_STDOUT") after manager restart, want active"
for _ in $(seq 1 30); do
    run systemctl --user --machine traefik-production@ is-active traefik.service
    [ "$(cat "$GUARDEN_STDOUT")" = "active" ] && break
    sleep 2
done
[ "$(cat "$GUARDEN_STDOUT")" = "active" ] || _fail "traefik.service is $(cat "$GUARDEN_STDOUT") after manager restart, want active"
for _ in $(seq 1 15); do
    code=$(dial "$minted")
    [ "$code" = "200" ] && break
    sleep 2
done
[ "$code" = "200" ] || _fail "minted login dialled $code after manager restart, want 200"

# --- item 1 upgrade: links an older start wrote wrong are repaired ---------

rm -f "$wants_dir/web.service"
ln -s web "$wants_dir/web"
[ -L "$wants_dir/web" ] || _fail "could not plant the old self-loop link"
run soil install --apply
assert_exit 0
assert_link "$wants_dir/web.service" "/run/user/$routed_uid/systemd/generator/web.service"
[ -e "$wants_dir/web.service" ] || _fail "repaired web.service link target does not exist"
[ ! -L "$wants_dir/web" ] || _fail "old self-loop link survived the upgrade repair"
run systemctl stop "user@$routed_uid.service"
assert_exit 0
run systemctl start "user@$routed_uid.service"
assert_exit 0
for _ in $(seq 1 30); do
    run systemctl --user --machine routed-staging@ is-active web.service
    [ "$(cat "$GUARDEN_STDOUT")" = "active" ] && break
    sleep 2
done
[ "$(cat "$GUARDEN_STDOUT")" = "active" ] || _fail "web.service is $(cat "$GUARDEN_STDOUT") after manager restart, want active"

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

# --- item 1: stop means a reboot does not bring it back --------------------

run weedr service stop routed-staging
assert_exit 0
[ ! -L "$wants_dir/web.service" ] || _fail "stop left the web autostart link behind"
[ ! -L "$wants_dir/web" ] || _fail "stop left a suffix-less link behind"
run systemctl stop "user@$routed_uid.service"
assert_exit 0
run systemctl start "user@$routed_uid.service"
assert_exit 0
sleep 5
run systemctl --user --machine routed-staging@ is-active web.service
[ "$(cat "$GUARDEN_STDOUT")" = "inactive" ]     || _fail "web.service is $(cat "$GUARDEN_STDOUT") after stop + manager restart, want inactive"
run weedr service start routed-staging
assert_exit 0
[ -e "$wants_dir/web.service" ] || _fail "restarting did not recreate the web autostart link"

# --- item 1: a dropped preview takes its links with it ---------------------

stage_poke routed prev533
run weedr service ingest routed-preview/feat --from poke routed@prev533
assert_exit 0
run weedr service start routed-preview/feat
assert_exit 0
prev_wants=/var/lib/guarden/services/routed-preview/home/.config/systemd/user/default.target.wants
[ -e "$prev_wants/web-feat.service" ] || _fail "preview instance has no autostart link"
run weedr service ingest routed-preview/other --from poke routed@prev533
assert_exit 0
run weedr service start routed-preview/other
assert_exit 0
[ -e "$prev_wants/web-other.service" ] || _fail "second preview instance has no autostart link"
[ -e "$prev_wants/web-feat.service" ] || _fail "starting a second preview removed the first one's link"
run weedr service start routed-preview/feat
assert_exit 0
[ -e "$prev_wants/web-other.service" ] || _fail "starting one preview removed the other's link"
run weedr service remove routed-preview/feat
assert_exit 0
[ -e "$prev_wants/web-other.service" ] || _fail "dropping one preview removed the other's link"
[ ! -e "$prev_wants/web-feat.service" ] && [ ! -L "$prev_wants/web-feat.service" ]     || _fail "dropped preview left its autostart link behind"
[ ! -L "$prev_wants/web-feat" ] || _fail "dropped preview left a suffix-less link behind"

# --- item 1: a closed gate unlinks, so a reboot cannot start it ------------

stage_poke routed gate533
prod_staged=$GUARDEN_PREFIX/var/lib/guarden/staging/routed/gate533
seed "$prod_staged/.guarden/.env.schema" "// @defaultSensitive=false" "// @defaultRequired=infer" "" "// DB_PASSWORD=changeme" "//   @required" "//   @sensitive" "//   @example changeme"
printf '\nschema: .guarden/.env.schema\n' >>"$prod_staged/.guarden/service.yml"
run weedr service ingest routed-production --from poke routed@gate533
assert_exit 0
run weedr secret set routed-production DB_PASSWORD <<<"real-gate-pw-t533"
assert_exit 0
run weedr service start routed-production
assert_exit 0
prod_wants=/var/lib/guarden/services/routed-production/home/.config/systemd/user/default.target.wants
[ -e "$prod_wants/web.service" ] || _fail "started gated service has no autostart link"
run weedr secret set routed-production DB_PASSWORD <<<"changeme"
assert_exit 0
run weedr service start routed-production
assert_exit 1
assert_stderr_has "cannot start"
[ ! -L "$prod_wants/web.service" ] || _fail "gate-blocked start kept the web autostart link"
[ ! -L "$prod_wants/web" ] || _fail "gate-blocked start left a suffix-less link behind"
run systemctl --user --machine routed-production@ is-active web.service
[ "$(cat "$GUARDEN_STDOUT")" = "active" ] || _fail "blocked start stopped the running web.service ($(cat "$GUARDEN_STDOUT"))"
prod_uid=$(id -u routed-production)

# A deploy ingests while the gate is closed and starts nothing: the ingest unlinks too.
ln -s "/run/user/$prod_uid/systemd/generator/web.service" "$prod_wants/web.service"
run weedr service ingest routed-production --from poke routed@gate533
assert_exit 0
[ ! -L "$prod_wants/web.service" ] || _fail "an ingest behind a closed gate kept the web autostart link"

# Upgrade repair on the blocked, still-running service: an old self-link is
# removed and no correct link is added while the recorded gate is blocked.
ln -s web "$prod_wants/web"
run soil install --apply
assert_exit 0
[ ! -L "$prod_wants/web" ] || _fail "upgrade repair left the old self-link on a blocked service"
[ ! -L "$prod_wants/web.service" ] || _fail "upgrade repair linked a gate-blocked service"
run systemctl --user --machine routed-production@ is-active web.service
[ "$(cat "$GUARDEN_STDOUT")" = "active" ] || _fail "upgrade repair stopped the running web.service ($(cat "$GUARDEN_STDOUT"))"
run systemctl stop "user@$prod_uid.service"
assert_exit 0
run systemctl start "user@$prod_uid.service"
assert_exit 0
sleep 5
run systemctl --user --machine routed-production@ is-active web.service
[ "$(cat "$GUARDEN_STDOUT")" = "inactive" ] || _fail "blocked web.service is $(cat "$GUARDEN_STDOUT") after manager restart, want inactive"

# Upgrade repair on the now-stopped service: self-link removed, stays down.
ln -s web "$prod_wants/web"
run soil install --apply
assert_exit 0
[ ! -L "$prod_wants/web" ] || _fail "upgrade repair left the old self-link on a stopped service"
[ ! -L "$prod_wants/web.service" ] || _fail "upgrade repair linked a stopped service"
run systemctl stop "user@$prod_uid.service"
assert_exit 0
run systemctl start "user@$prod_uid.service"
assert_exit 0
sleep 5
run systemctl --user --machine routed-production@ is-active web.service
[ "$(cat "$GUARDEN_STDOUT")" = "inactive" ] || _fail "stopped web.service is $(cat "$GUARDEN_STDOUT") after manager restart, want inactive"

# --- item 2: a failed edge start in a rotation rolls back to the old login -

mkdir -p "/var/lib/guarden/services/traefik-production/home/.config/systemd/user/traefik.service.d"
seed "/var/lib/guarden/services/traefik-production/home/.config/systemd/user/traefik.service.d/90-t533-failonce.conf" "[Service]" "ExecStartPre=/bin/sh -c 'test -e /tmp/t533-failonce || { touch /tmp/t533-failonce; exit 1; }'"
run systemctl --user --machine traefik-production@ daemon-reload
assert_exit 0
ts_before=$(systemctl --user --machine traefik-production@ show traefik.service -p ExecMainStartTimestampMonotonic --value)
run weedr secret set routed-staging GUARDEN_BASICAUTH <<<"third-pw-t533"
assert_exit 1
assert_stderr_has "is down"
assert_stderr_has "weedr service start traefik-production"
rolled_back=$(systemd-creds decrypt --with-key=host /etc/guarden/creds/routed-staging/GUARDEN_BASICAUTH.cred)
[ "$rolled_back" = "rotated-login-t533" ] || _fail "blob after failed rotation is '$rolled_back', want rotated-login-t533"
expected_old=$(python3 -c "
import base64, hashlib, sys
print('{SHA}' + base64.b64encode(hashlib.sha1(sys.argv[1].encode()).digest()).decode())
" "rotated-login-t533")
entry=$(cat /var/lib/guarden/edge/basicauth/routed-staging.htpasswd)
[ "$entry" = "routed-staging:$expected_old" ] || _fail "htpasswd entry after rollback is '$entry', want the old login"
run systemctl --user --machine traefik-production@ is-active traefik.service
[ "$(cat "$GUARDEN_STDOUT")" = "active" ] || _fail "traefik.service is $(cat "$GUARDEN_STDOUT") after failed rotation, want active"
ts_after=$(systemctl --user --machine traefik-production@ show traefik.service -p ExecMainStartTimestampMonotonic --value)
[ -n "$ts_after" ] && [ "$ts_after" != "0" ] && [ "$ts_after" != "$ts_before" ] || _fail "traefik start time did not change across the failed rotation ($ts_before -> $ts_after)"
for _ in $(seq 1 15); do
    code=$(dial "rotated-login-t533")
    [ "$code" = "200" ] && break
    sleep 2
done
[ "$code" = "200" ] || _fail "old login dialled $code after failed rotation, want 200"
code=$(dial "third-pw-t533")
[ "$code" = "401" ] || _fail "typed login dialled $code after failed rotation, want 401"
rm -f "/var/lib/guarden/services/traefik-production/home/.config/systemd/user/traefik.service.d/90-t533-failonce.conf" /tmp/t533-failonce
run systemctl --user --machine traefik-production@ daemon-reload
assert_exit 0

# --- item 4b: newly declared volume over a podman named volume refuses -----

mkdir -p "$GUARDEN_PREFIX/var/lib/guarden/staging/legacy/legacy533"
cp -r "$GUARDEN_ROOT/fixtures/projects/routed/." "$GUARDEN_PREFIX/var/lib/guarden/staging/legacy/legacy533/"
legacy_staged=$GUARDEN_PREFIX/var/lib/guarden/staging/legacy/legacy533
sed -i 's/^project: routed/project: legacy/' "$legacy_staged/.guarden/service.yml"
sed -i 's/host: web/host: legacy/' "$legacy_staged/.guarden/service.yml"
printf '\nstate:\n  - legacydata\n' >>"$legacy_staged/.guarden/service.yml"
sed -i '/^\[Container\]/a Volume=legacydata:/data' "$legacy_staged/.guarden/quadlet/web.container"
run weedr service ingest legacy-staging --from poke legacy@legacy533
assert_exit 0
run weedr service start legacy-staging
assert_exit 0
run weedr service stop legacy-staging
assert_exit 0
legacy_uid=$(id -u legacy-staging)
legacy_home=/var/lib/guarden/services/legacy-staging/home
run_in "$legacy_home" runuser -u legacy-staging -- env HOME="$legacy_home" XDG_RUNTIME_DIR="/run/user/$legacy_uid" podman volume create legacydata
assert_exit 0
run_in "$legacy_home" runuser -u legacy-staging -- env HOME="$legacy_home" XDG_RUNTIME_DIR="/run/user/$legacy_uid" podman volume inspect -f '{{.Mountpoint}}' legacydata
mountpoint=$(cat "$GUARDEN_STDOUT")
printf 'legacy-data\n' >"$mountpoint/marker"
awk '/^\[state\.legacydata\]/{skip=1; next} /^\[/{skip=0} !skip' \
    /var/lib/guarden/registry/legacy-staging.toml > /tmp/legacy-registry.toml
cp /tmp/legacy-registry.toml /var/lib/guarden/registry/legacy-staging.toml
run btrfs subvolume delete /var/lib/guarden/services/legacy-staging/state/legacydata/.snapshots
assert_exit 0
run btrfs subvolume delete /var/lib/guarden/services/legacy-staging/state/legacydata
assert_exit 0
reg_before=$(sha256sum /var/lib/guarden/registry/legacy-staging.toml | cut -d' ' -f1)
run weedr service ingest legacy-staging --from poke legacy@legacy533
assert_exit 2
assert_stderr_has "legacydata"
assert_stderr_has "podman volume rm legacydata"
assert_stderr_has "/var/lib/guarden/services/legacy-staging/state/legacydata"
reg_after=$(sha256sum /var/lib/guarden/registry/legacy-staging.toml | cut -d' ' -f1)
[ "$reg_before" = "$reg_after" ] || _fail "refused ingest changed the registry"
assert_file_missing /var/lib/guarden/services/legacy-staging/state/legacydata
assert_file_has "$mountpoint/marker" "legacy-data"
# A snapperd that ends on its own writes its configurations back.
run systemctl stop snapperd.service
assert_exit 0
run rm -f /etc/snapper/configs/legacy-staging-legacydata
assert_exit 0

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

# --- item 7: a failed fork of a stopped service must not start it ----------

run weedr service ingest myapp-production --from poke myapp@9f2c1ab
assert_exit 0
run chattr +i /var/lib/guarden/registry
assert_exit 0
run weedr service fork myapp-staging
assert_exit 1
run systemctl --user --machine myapp-staging@ is-active web.service
[ "$(cat "$GUARDEN_STDOUT")" != "active" ] || _fail "failed fork started the previously stopped myapp-staging"
myapp_wants=/var/lib/guarden/services/myapp-staging/home/.config/systemd/user/default.target.wants
[ ! -L "$myapp_wants/web.service" ] || _fail "failed fork linked the previously stopped service"
[ ! -L "$myapp_wants/web" ] || _fail "failed fork left a suffix-less link for the stopped service"
run chattr -i /var/lib/guarden/registry
assert_exit 0

# The same failure of a running service puts it back, links included.
invocation() { systemctl --user --machine myapp-staging@ show web.service -p InvocationID --value; }
run weedr service start myapp-staging
assert_exit 0
invocation_before=$(invocation)
run chattr +i /var/lib/guarden/registry
assert_exit 0
run weedr service fork myapp-staging
assert_exit 1
fork_said=$(cat "$GUARDEN_STDERR")
run chattr -i /var/lib/guarden/registry
assert_exit 0
run systemctl --user --machine myapp-staging@ is-active web.service
[ "$(cat "$GUARDEN_STDOUT")" = "active" ] || {
    systemctl --user --machine myapp-staging@ list-units --all --no-pager '*.service' >&2 || true
    _fail "failed fork left the running myapp-staging down; it said: $fork_said"
}
[ "$(invocation)" != "$invocation_before" ] || _fail "the fork failed before it stopped anything, so this leg proves nothing"
[ -L "$myapp_wants/web.service" ] || _fail "failed fork removed the boot link of a running service"

# --- item 5: cleanup unit attempts every config and reports failure --------
#
# There is no space pass: snapper 0.10.6 has no space cleanup algorithm
# (number, timeline, empty-pre-post, all), and the unknown name crashes
# snapper (139), so a healthy host's run succeeds. A broken configuration fails the
# unit but does not stop the rest: the loop continues to the last config and
# exits nonzero. Timeline cleanup needs no quota, so reaping is observable
# there; staging's daily limit is 0-0 and root's is 0-7 by the shipped tracks,
# with every bucket set to 0-0 here so today-only snapshots are reapable.

tl_count() {
    snapper --machine-readable json -c "$1" list | python3 -c "
import json,sys
doc=json.load(sys.stdin)['$1']
print(sum(1 for e in doc if e.get('cleanup') == 'timeline'))"
}

dump_cleanup_journal() {
    journalctl -u guarden-snapper-cleanup -u guarden-pin-sync -u snapperd \
        --since "$cleanup_since" --no-pager >&2 || true
}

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
before_staging=$(tl_count myapp-staging-data)
before_root=$(tl_count root)
[ "$before_staging" -ge 6 ] || _fail "staging timeline setup made $before_staging snapshots"
[ "$before_root" -ge 9 ] || _fail "root timeline setup made $before_root snapshots"

sleep 3
cleanup_since=$(date -d '2 minutes ago' '+%Y-%m-%d %H:%M:%S')
since=$(date -d '10 minutes ago' '+%Y-%m-%d %H:%M:%S')
run systemctl start guarden-snapper-cleanup.service
if [ "$GUARDEN_EXIT" != 0 ]; then
    dump_cleanup_journal
    _fail "guarden-snapper-cleanup healthy start exited $GUARDEN_EXIT, want 0"
fi
run journalctl -u guarden-snapper-cleanup.service --since "$since" --no-pager
assert_stdout_has "guarden-snapper-cleanup: myapp-staging-data"
assert_stdout_has "guarden-snapper-cleanup: root"
after_staging=$(tl_count myapp-staging-data)
after_root=$(tl_count root)
[ "$after_staging" -lt "$before_staging" ] \
    || _fail "staging timeline snapshots $before_staging -> $after_staging: cleanup did not run"
[ "$after_root" -lt "$before_root" ] \
    || _fail "root timeline snapshots $before_root -> $after_root: cleanup did not run"

# Break myapp-staging-data's subvolume (a plain directory where snapper
# expects a subvolume): its cleanups now fail, and the unit must still clean
# root's snapshots and report failure.
run mv /var/lib/guarden/services/myapp-staging/state/data /var/lib/guarden/services/myapp-staging/state/data.aside
assert_exit 0
run mkdir /var/lib/guarden/services/myapp-staging/state/data
assert_exit 0
for i in 1 2 3 4 5 6; do
    snapper -c root create --cleanup-algorithm timeline --description "t533 reap probe 2" >/dev/null 2>&1 || true
done
before_root=$(tl_count root)
sleep 3
cleanup_since=$(date -d '2 minutes ago' '+%Y-%m-%d %H:%M:%S')
since=$(date -d '10 minutes ago' '+%Y-%m-%d %H:%M:%S')
run systemctl start guarden-snapper-cleanup.service
if [ "$GUARDEN_EXIT" != 1 ]; then
    dump_cleanup_journal
    _fail "guarden-snapper-cleanup broken-config start exited $GUARDEN_EXIT, want 1"
fi
dump_cleanup_journal
run journalctl -u guarden-snapper-cleanup.service --since "$since" --no-pager
assert_stdout_has "guarden-snapper-cleanup: myapp-staging-data"
assert_stdout_has "guarden-snapper-cleanup: myapp-staging-data number:"
assert_stdout_has "guarden-snapper-cleanup: root"
run systemctl show guarden-snapper-cleanup.service -p Result --value
assert_stdout_has "exit-code"
after_root=$(tl_count root)
[ "$after_root" -lt "$before_root" ] \
    || _fail "root timeline snapshots $before_root -> $after_root: cleanup stopped at the broken config"

run rmdir /var/lib/guarden/services/myapp-staging/state/data
run mv /var/lib/guarden/services/myapp-staging/state/data.aside /var/lib/guarden/services/myapp-staging/state/data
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

# --- item 17: a failed first plant leaves no entry behind ------------------

run rm -f /etc/guarden/creds/routed-staging/GUARDEN_BASICAUTH.cred
assert_exit 0
mkdir -p "/var/lib/guarden/services/traefik-production/home/.config/systemd/user/traefik.service.d"
seed "/var/lib/guarden/services/traefik-production/home/.config/systemd/user/traefik.service.d/90-t533-failonce.conf" "[Service]" "ExecStartPre=/bin/sh -c 'test -e /tmp/t533-failonce || { touch /tmp/t533-failonce; exit 1; }'"
run systemctl --user --machine traefik-production@ daemon-reload
assert_exit 0
run weedr secret set routed-staging GUARDEN_BASICAUTH <<<"first-pw-t533"
assert_exit 1
assert_stderr_has "is down"
assert_file_missing /etc/guarden/creds/routed-staging/GUARDEN_BASICAUTH.cred
assert_file_missing /var/lib/guarden/edge/basicauth/routed-staging.htpasswd
run systemctl --user --machine traefik-production@ is-active traefik.service
[ "$(cat "$GUARDEN_STDOUT")" = "active" ] || _fail "traefik.service is $(cat "$GUARDEN_STDOUT") after failed first plant, want active"
code=$(dial "first-pw-t533")
[ "$code" != "200" ] || _fail "typed login dialled 200 after failed first plant, want refused"
rm -f "/var/lib/guarden/services/traefik-production/home/.config/systemd/user/traefik.service.d/90-t533-failonce.conf" /tmp/t533-failonce
run systemctl --user --machine traefik-production@ daemon-reload
assert_exit 0

# --- item 16: remove takes the boot links with it ---------------------------

run weedr service start routed-staging
assert_exit 0
[ -e "$wants_dir/web.service" ] || _fail "restarted routed-staging has no autostart link"
run weedr service remove routed-staging
assert_exit 0
[ ! -L "$wants_dir/web.service" ] || _fail "remove left the web autostart link in the kept home"
[ ! -L "$wants_dir/web" ] || _fail "remove left a suffix-less link in the kept home"
[ ! -e /var/lib/guarden/services/routed-staging ] || _fail "removed service tree still exists"

echo "ok t533-boot-login.sh"
