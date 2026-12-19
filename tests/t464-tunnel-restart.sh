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
tunnel_id = "11111111-1111-1111-1111-111111111111"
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
assert_file_has "$tunnel_config" 'hostname: "staging.web"'

home=/var/lib/guarden/services/cloudflared-production/home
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

secret='{"AccountTag":"00000000000000000000000000000000","TunnelSecret":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=","TunnelID":"11111111-1111-1111-1111-111111111111","Endpoint":""}'
run weedr secret set cloudflared-production TUNNEL_CREDENTIAL <<<"$secret"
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

before_ts=$(start_ts)
[ -n "$before_ts" ] || _fail "cloudflared-production.service has no start timestamp"

before_stat=$(stat -c '%i %y' "$tunnel_config")

run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
same_stat=$(stat -c '%i %y' "$tunnel_config")
[ "$same_stat" = "$before_stat" ] \
    || _fail "an identical roots sync rewrote config.yml"
sleep 3
after_same=$(start_ts)
[ "$after_same" = "$before_ts" ] \
    || _fail "an identical roots sync restarted cloudflared-production.service"

priv=/var/lib/guarden/staging/privadd/9f2c1ab
mkdir -p "$priv/.guarden/quadlet"
seed "$priv/.guarden/service.yml" \
    "project: privadd" "units: .guarden/quadlet/" \
    "routes:" "  - container: web" "    port: 8080" "    host: private.guarden" \
    "    cloudflare: private"
seed "$priv/.guarden/quadlet/web.container" "[Container]" \
    "Image=docker.io/library/nginx:1.27"
run weedr service ingest privadd-staging --from poke privadd@9f2c1ab
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_has /var/lib/guarden/tunnel/hosts '10.0.2.2 staging.private.guarden'
same_stat=$(stat -c '%i %y' "$tunnel_config")
[ "$same_stat" = "$before_stat" ] \
    || _fail "a hosts-only roots sync rewrote config.yml"
sleep 3
after_hosts=$(start_ts)
[ "$after_hosts" = "$before_ts" ] \
    || _fail "a hosts-only roots sync restarted cloudflared-production.service"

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

restarted=0
for _ in $(seq 1 30); do
    now_ts=$(start_ts)
    if [ "$now_ts" != "$before_ts" ]; then
        restarted=1
        break
    fi
    sleep 1
done
if [ "$restarted" != 1 ]; then
    diag=$( {
        echo '--- config stat ---'
        stat -c '%i %y' "$tunnel_config"
        echo '--- tunnel dir ---'
        ls -la /var/lib/guarden/tunnel
        echo '--- change marker ---'
        sha256sum "$tunnel_config"
        stat -c '%i %y' /run/guarden/tunnel-restart/generation
        cat /run/guarden/tunnel-restart/generation 2>&1 || :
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
        runuser -u cloudflared-production -- cat /run/guarden/tunnel-restart/generation 2>&1 || :
        echo '--- system journal ---'
        journalctl -o short-precise -n 120 --no-pager 2>&1 | tail -120
    } 2>&1 )
    _fail "a changed tunnel config did not restart cloudflared-production.service: $diag"
fi

run systemctl --user --machine cloudflared-production@ is-active cloudflared-production-restart.path
assert_exit 0
assert_stdout_has "active"

echo "ok t464-tunnel-restart.sh"
