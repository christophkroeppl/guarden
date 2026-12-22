#!/usr/bin/env bash
# t464-tunnel-restart.sh — a real tunnel config change restarts the connector;
# an identical sync and a hosts-only change do not.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

id -u operator >/dev/null 2>&1 || {
    getent group operator >/dev/null 2>&1 || groupadd --system operator
    useradd --system --no-create-home --gid operator --shell /usr/sbin/nologin operator
}
ensure_accounts

cat >"$GUARDEN_PREFIX/etc/guarden/guarden.toml" <<'TOML'
[host]
domain = "example.com"
interface = ""
admin_user = "operator"

[ingress]
alias = "10.0.2.2"
tunnel_domain = "tunnel.example.net"
tunnel_auth = "token"
publication_range = [20000, 32767]

[network]
backend = "pasta"
pasta_options = [ "--map-gw", "--ipv4-only", "-a", "10.0.2.100", "-n", "24", "-g", "10.0.2.2" ]

[build]
lanes = 1

[modules]
enabled = []

[[environments]]
name = "production"
host_prefix = ""
gated = true
weight = 1000
free_limit = 0.10
keep_last = 7
kind = "slot"
fork_from = ""
expose = "tunnel"

[[environments]]
name = "staging"
host_prefix = "staging."
gated = false
weight = 100
free_limit = 0.20
keep_last = 0
kind = "slot"
fork_from = "production"
expose = "tunnel"

[[environments]]
name = "preview"
host_prefix = "preview."
gated = false
weight = 10
free_limit = 0.20
keep_last = 0
kind = "instance"
fork_from = "staging"
cap = 3
TOML

stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected
run weedr module add cloudflared
assert_exit 0
run weedr module add gate-traefik
assert_exit 0

stage_poke routed 9f2c1ab
run weedr service ingest routed-staging --from poke routed@9f2c1ab
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0

tunnel_config=/var/lib/guarden/tunnel/config.yml
marker=/run/guarden/tunnel-restart/generation
assert_file_has "$tunnel_config" 'hostname: "staging.web"'
assert_file_lacks "$tunnel_config" "credentials-file:"
assert_file_lacks "$tunnel_config" "tunnel:"
assert_file_exists "$marker"

home=/var/lib/guarden/services/cloudflared-production/home
assert_file_has "$home/.config/containers/systemd/cloudflared-production.container" \
    "Secret=TUNNEL_TOKEN,type=env"
assert_file_lacks "$home/.config/containers/systemd/cloudflared-production.container" \
    "Secret=TUNNEL_CREDENTIAL"
user_units=$home/.config/systemd/user
path_unit=$user_units/cloudflared-production-restart.path
restart_unit=$user_units/cloudflared-production-restart.service
assert_file_exists "$path_unit"
assert_file_exists "$restart_unit"
assert_file_has "$path_unit" "PathChanged=/var/lib/guarden/tunnel/config.yml"
assert_file_has "$path_unit" "PathChanged=/run/guarden/tunnel-restart"
assert_file_has "$path_unit" "Unit=cloudflared-production-restart.service"
assert_mode "$path_unit" 644
assert_mode "$restart_unit" 644
assert_file_has "$restart_unit" "Type=oneshot"
assert_file_has "$restart_unit" \
    "ExecStart=/usr/bin/systemctl --user restart cloudflared-production.service"
assert_file_has "$home/.config/containers/systemd/cloudflared-production.container" \
    "Wants=cloudflared-production-restart.path"

expected_marker=$(sha256sum "$tunnel_config" | awk '{print $1}')
[ "$(cat "$marker")" = "$expected_marker" ] \
    || _fail "the tunnel change marker does not record the rendered config digest"

seed "$user_units/stale.path" "[Path]" "PathChanged=/tmp/stale-tunnel-unit"
seed "$user_units/stale.service" "[Service]" "Type=oneshot"
run weedr module add cloudflared
assert_exit 0
assert_file_missing "$user_units/stale.path"
assert_file_missing "$user_units/stale.service"
assert_file_exists "$path_unit"
assert_file_exists "$restart_unit"

secret='eyJhIjoiMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAiLCJ0IjoiMTExMTExMTEtMTExMS0xMTExLTExMTEtMTExMTExMTExMTExIiwicyI6IkFBRUNBd1FGQmdjSUNRb0xEQTBPRHhBUkVoTVVGUllYR0JrYUd4d2RIaDhnSVNJaiJ9'
run weedr secret set cloudflared-production TUNNEL_TOKEN <<<"$secret"
assert_exit 0
run weedr service start cloudflared-production
assert_exit 0

run systemctl --user --machine cloudflared-production@ is-active cloudflared-production-restart.path
assert_exit 0
assert_stdout_has "active"

start_ts() {
    run systemctl --user --machine cloudflared-production@ show \
        cloudflared-production.service --property=ExecMainStartTimestampMonotonic --value
    assert_exit 0
    cat "$GUARDEN_STDOUT"
}

restart_stamp() {
    run systemctl --user --machine cloudflared-production@ show \
        cloudflared-production-restart.service \
        --property=ExecMainStartTimestampMonotonic --value
    assert_exit 0
    cat "$GUARDEN_STDOUT"
}

marker_stamp() {
    stat -c '%i %y' "$marker"
}

before_ts=$(start_ts)
[ -n "$before_ts" ] || _fail "cloudflared-production.service has no start timestamp"
before_restart=$(restart_stamp)
before_stat=$(stat -c '%i %y' "$tunnel_config")
before_marker=$(marker_stamp)
before_marker_body=$(cat "$marker")

run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
same_stat=$(stat -c '%i %y' "$tunnel_config")
[ "$same_stat" = "$before_stat" ] \
    || _fail "an identical roots sync rewrote config.yml"
[ "$(marker_stamp)" = "$before_marker" ] \
    || _fail "an identical roots sync rewrote the tunnel change marker"
[ "$(cat "$marker")" = "$before_marker_body" ] \
    || _fail "an identical roots sync changed the tunnel change marker"
sleep 3
after_same=$(start_ts)
[ "$after_same" = "$before_ts" ] \
    || _fail "an identical roots sync restarted cloudflared-production.service"
[ "$(restart_stamp)" = "$before_restart" ] \
    || _fail "an identical roots sync ran cloudflared-production-restart.service"

python3 - /var/lib/guarden/tunnel/hosts <<'PY'
import os
import sys
import tempfile

path = sys.argv[1]
info = os.stat(path)
fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w", encoding="utf-8") as stream:
    stream.write(open(path, encoding="utf-8").read() + "10.0.2.2 staging.private.guarden\n")
os.chmod(temporary, 0o644)
os.chown(temporary, info.st_uid, info.st_gid)
os.replace(temporary, path)
PY
same_stat=$(stat -c '%i %y' "$tunnel_config")
[ "$same_stat" = "$before_stat" ] \
    || _fail "a hosts-only change rewrote config.yml"
[ "$(marker_stamp)" = "$before_marker" ] \
    || _fail "a hosts-only change rewrote the tunnel change marker"
[ "$(cat "$marker")" = "$before_marker_body" ] \
    || _fail "a hosts-only change changed the tunnel change marker"
sleep 3
after_hosts=$(start_ts)
[ "$after_hosts" = "$before_ts" ] \
    || _fail "a hosts-only change restarted cloudflared-production.service"
[ "$(restart_stamp)" = "$before_restart" ] \
    || _fail "a hosts-only change ran cloudflared-production-restart.service"

pub=/var/lib/guarden/staging/pubadd/9f2c1ab
mkdir -p "$pub/.guarden/quadlet"
seed "$pub/.guarden/service.yml" \
    "project: pubadd" "units: .guarden/quadlet/" \
    "routes:" "  - container: web" "    port: 8080" "    host: added.guarden"
seed "$pub/.guarden/quadlet/web.container" "[Container]" \
    "Image=docker.io/library/nginx:1.27"
run weedr service ingest pubadd-staging --from poke pubadd@9f2c1ab
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_has "$tunnel_config" 'hostname: "staging.added.guarden"'
expected_marker=$(sha256sum "$tunnel_config" | awk '{print $1}')
[ "$(cat "$marker")" = "$expected_marker" ] \
    || _fail "a changed config did not write the matching tunnel change marker"
[ "$(marker_stamp)" != "$before_marker" ] \
    || _fail "a changed config did not rewrite the tunnel change marker"

seen_ts=$before_ts
seen_restart=$before_restart
connector_starts=0
restart_runs=0
for _ in $(seq 1 120); do
    now_ts=$(start_ts)
    now_restart=$(restart_stamp)
    if [ "$now_ts" != "$seen_ts" ]; then
        connector_starts=$((connector_starts + 1))
        seen_ts=$now_ts
    fi
    if [ "$now_restart" != "$seen_restart" ]; then
        restart_runs=$((restart_runs + 1))
        seen_restart=$now_restart
    fi
    if [ "$connector_starts" -ge 1 ] && [ "$restart_runs" -ge 1 ]; then
        break
    fi
    sleep 0.25
done
if [ "$connector_starts" -ge 1 ] && [ "$restart_runs" -ge 1 ]; then
    sleep 1
    for _ in $(seq 1 24); do
        now_ts=$(start_ts)
        now_restart=$(restart_stamp)
        if [ "$now_ts" != "$seen_ts" ]; then
            connector_starts=$((connector_starts + 1))
            seen_ts=$now_ts
        fi
        if [ "$now_restart" != "$seen_restart" ]; then
            restart_runs=$((restart_runs + 1))
            seen_restart=$now_restart
        fi
        sleep 0.25
    done
fi
if [ "$connector_starts" != 1 ] || [ "$restart_runs" != 1 ]; then
    diag=$( {
        echo "--- restart observations: connector=$connector_starts restart-service=$restart_runs ---"
        echo '--- config stat ---'
        stat -c '%i %y' "$tunnel_config"
        echo '--- tunnel dir ---'
        ls -la /var/lib/guarden/tunnel
        echo '--- change marker ---'
        sha256sum "$tunnel_config"
        stat -c '%i %y' "$marker" 2>&1 || :
        cat "$marker" 2>&1 || :
        echo '--- installed path unit ---'
        cat "$path_unit"
        echo '--- path unit ---'
        systemctl --user --machine cloudflared-production@ status cloudflared-production-restart.path --no-pager 2>&1 || :
        echo '--- restart service ---'
        systemctl --user --machine cloudflared-production@ status cloudflared-production-restart.service --no-pager 2>&1 || :
        echo '--- connector ---'
        systemctl --user --machine cloudflared-production@ status cloudflared-production.service --no-pager 2>&1 || :
        echo '--- watch properties ---'
        systemctl --user --machine cloudflared-production@ show cloudflared-production-restart.path --no-pager 2>&1 || :
        systemctl --user --machine cloudflared-production@ show cloudflared-production-restart.service --no-pager 2>&1 || :
        echo '--- readable marker ---'
        runuser -u cloudflared-production -- cat "$marker" 2>&1 || :
        echo '--- system journal ---'
        journalctl -o short-precise -n 120 --no-pager 2>&1 | tail -120
    } 2>&1 )
    _fail "a changed tunnel config did not restart exactly once: $diag"
fi
final_ts=$(start_ts)
final_restart=$(restart_stamp)
sleep 3
[ "$(start_ts)" = "$final_ts" ] || _fail "the connector restarted again after settling"
[ "$(restart_stamp)" = "$final_restart" ] \
    || _fail "the restart oneshot ran again after settling"

run systemctl --user --machine cloudflared-production@ is-active cloudflared-production-restart.path
assert_exit 0
assert_stdout_has "active"

run systemctl --user --machine cloudflared-production@ stop cloudflared-production-restart.path
assert_exit 0
run systemctl --user --machine cloudflared-production@ is-active cloudflared-production-restart.path
[ "$GUARDEN_EXIT" != 0 ] || _fail "cloudflared-production-restart.path did not stop"
rm -rf /run/guarden/tunnel-restart
run weedr expose set pubadd-staging loopback
assert_exit 0
assert_one_diagnostic "warning:"
assert_stderr_has "/run/guarden/tunnel-restart"
assert_file_lacks "$tunnel_config" 'hostname: "staging.added.guarden"'
assert_file_missing "$marker"
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_lacks "$tunnel_config" 'hostname: "staging.added.guarden"'
sleep 2
[ "$(start_ts)" = "$final_ts" ] \
    || _fail "a missing marker directory still restarted cloudflared-production.service"

run install -d -m 755 -o guarden -g guarden /run/guarden/tunnel-restart
assert_exit 0
run weedr service start cloudflared-production
assert_exit 0
run systemctl --user --machine cloudflared-production@ is-active cloudflared-production-restart.path
assert_exit 0
assert_stdout_has "active"

run weedr service stop cloudflared-production
assert_exit 0
run systemctl --user --machine cloudflared-production@ show \
    cloudflared-production-restart.path --property=ActiveState --value
assert_exit 0
[ "$(cat "$GUARDEN_STDOUT")" = "inactive" ] \
    || _fail "service stop did not stop cloudflared-production-restart.path"
run systemctl --user --machine cloudflared-production@ show \
    cloudflared-production-restart.service --property=ActiveState --value
assert_exit 0
[ "$(cat "$GUARDEN_STDOUT")" = "inactive" ] \
    || _fail "service stop did not stop cloudflared-production-restart.service"

run systemctl --user --machine cloudflared-production@ start cloudflared-production-restart.path
assert_exit 0
touch /etc/guarden/allow-gated-drop
run weedr service remove cloudflared-production
assert_exit 0
assert_file_missing "$home"
run systemctl --user --machine cloudflared-production@ is-active \
    cloudflared-production-restart.path
[ "$GUARDEN_EXIT" != 0 ] \
    || _fail "service remove did not stop cloudflared-production-restart.path"

echo "ok t464-tunnel-restart.sh"
