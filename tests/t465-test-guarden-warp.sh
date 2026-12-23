#!/usr/bin/env bash
# t465-test-guarden-warp.sh — the local half of WARP private-hostname routing.
#
# There is no Cloudflare tunnel and no WARP client in this VM, so the vendor hop
# and remotely managed ingress cannot be proven here. What this suite proves is
# the local half: `roots` writes every tunnel HTTP host to the canonical list,
# root `weedr hosts sync` installs the fenced /etc/hosts block, a throwaway
# container's default resolver resolves them through the host stub to the
# ingress alias, and the connector uid reaches the app through pasta -> DNAT ->
# warpsecure -> the service with no sidecar.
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
domain = "test.guarden"
interface = ""
admin_user = "operator"

[ingress]
alias = "10.0.2.2"
tunnel_domain = "test.guarden"
tunnel_id = "test-tunnel-id"
publication_range = [20000, 32767]

[network]
backend = "pasta"
pasta_options = [ "--map-gw", "--ipv4-only", "-a", "10.0.2.100", "-n", "24", "-g", "10.0.2.2" ]

[edge]
dashboard = "tunnel"
origin_allowlist = "off"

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
host_prefix = ""
gated = false
weight = 100
free_limit = 0.20
keep_last = 0
kind = "slot"
fork_from = "production"
expose = "edge"

[[environments]]
name = "preview"
host_prefix = "preview."
gated = false
weight = 10
free_limit = 0.20
keep_last = 0
kind = "instance"
fork_from = "staging"
expose = "tunnel"
cap = 3
TOML

stage_service() {
    local project=$1 sha=$2 host=$3 protocol=${4:-}
    local tree="$GUARDEN_PREFIX/var/lib/guarden/staging/$project/$sha"
    mkdir -p "$tree/.guarden/quadlet"
    cp "$GUARDEN_ROOT/fixtures/projects/routed/.guarden/quadlet/web.container" \
        "$tree/.guarden/quadlet/web.container"
    {
        printf 'project: %s\n' "$project"
        printf 'units: .guarden/quadlet/\n'
        printf 'routes:\n'
        printf '  - container: web\n'
        printf '    port: 80\n'
        printf '    host: %s\n' "$host"
        if [ -n "$protocol" ]; then
            printf '    protocol: %s\n' "$protocol"
        fi
    } >"$tree/.guarden/service.yml"
}

wait_code() {
    local url=$1 expected=$2 code='' i
    for i in $(seq 1 40); do
        run curl -s -o /dev/null -w '%{http_code}' "$url" || true
        code=$(cat "$GUARDEN_STDOUT")
        if [ "$code" = "$expected" ]; then
            return 0
        fi
        sleep 1
    done
    _fail "$url did not answer $expected (last: ${code:-none})"
}

stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected
run weedr module add cloudflared
assert_exit 0
run weedr module add gate-traefik
assert_exit 0

stage_service app 1a2b3c4d 'app.${domain}'
run weedr service ingest app-production --from poke app@1a2b3c4d
assert_exit 0
run weedr service ingest app-preview/alpha --from poke app@1a2b3c4d
assert_exit 0
run weedr service ingest app-preview/beta --from poke app@1a2b3c4d
assert_exit 0

stage_service edge 2b3c4d5e 'edge.example.com'
run weedr service ingest edge-staging --from poke edge@2b3c4d5e
assert_exit 0

stage_service tcp 3c4d5e6f 'tcp.${domain}' tcp
run weedr service ingest tcp-production --from poke tcp@3c4d5e6f
assert_exit 0
run weedr tcp open tcp-production tcp.test.guarden tcp0
assert_exit 0

stage_service denied 4d5e6f70 'denied.${domain}'
run weedr service ingest denied-staging --from poke denied@4d5e6f70
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "denied-staging"
assert_stderr_has "denied.test.guarden"
assert_stderr_has "tunnel_domain"
assert_file_missing /var/lib/guarden/registry/denied-staging.toml
assert_no_passwd denied-staging

stage_service dash 5e6f7081 'traefik.${domain}'
run weedr service ingest dash-staging --from poke dash@5e6f7081
assert_exit 1
assert_one_diagnostic "error:"
assert_stderr_has "dash-staging"
assert_stderr_has "traefik.test.guarden"
assert_stderr_has "dashboard"
assert_file_missing /var/lib/guarden/registry/dash-staging.toml
assert_no_passwd dash-staging

run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
run weedr hosts sync
assert_exit 0

hosts=/var/lib/guarden/tunnel/hosts
tunnel=/var/lib/guarden/tunnel/config.yml
assert_file_exists "$hosts"
assert_file_exists "$tunnel"
assert_file_lacks "$hosts" "localhost"
assert_file_exists /etc/hosts
assert_file_has /etc/hosts '# BEGIN guarden cloudflared (managed — do not edit)'
assert_file_has /etc/hosts '# END guarden cloudflared'
assert_file_has /etc/hosts '10.0.2.2 app.test.guarden'
assert_file_has /etc/hosts '10.0.2.2 preview.app.test.guarden'
assert_file_has /etc/hosts '10.0.2.2 traefik.test.guarden'
assert_file_missing /var/lib/guarden/services/cloudflared-production/home/.config/containers/systemd/cloudflared-dns.container
assert_file_has /var/lib/guarden/services/cloudflared-production/home/.config/containers/systemd/cloudflared-production.container \
    "Exec=tunnel --config /etc/cloudflared/config.yml run"
assert_file_lacks /var/lib/guarden/services/cloudflared-production/home/.config/containers/systemd/cloudflared-production.container \
    "--dns-resolver-addrs"

run grep -qxF -- "10.0.2.2 app.test.guarden" "$hosts"
assert_exit 0
run grep -qxF -- "10.0.2.2 traefik.test.guarden" "$hosts"
assert_exit 0
preview_lines=$(grep -cxF -- "10.0.2.2 preview.app.test.guarden" "$hosts" || true)
[ "$preview_lines" = 1 ] \
    || _fail "the hosts file carries $preview_lines preview.app.test.guarden lines, expected 1"
if grep -qF -- "edge.example.com" "$hosts"; then
    _fail "the hosts file carries the edge route host edge.example.com"
fi
if grep -qF -- "tcp.test.guarden" "$hosts"; then
    _fail "the hosts file carries the TCP route host tcp.test.guarden"
fi

edge_reg=/var/lib/guarden/registry/traefik-production.toml
warp_pub=$(sed -n 's/^warpsecure = \([0-9]*\)$/\1/p' "$edge_reg")
web_pub=$(sed -n 's/^web = \([0-9]*\)$/\1/p' "$edge_reg")
api_pub=$(sed -n 's/^api = \([0-9]*\)$/\1/p' "$edge_reg")
slot_pub=$(sed -n 's/^tcp0 = \([0-9]*\)$/\1/p' "$edge_reg")
[ -n "$warp_pub" ] || _fail "warpsecure has no publication"
[ -n "$web_pub" ] || _fail "web has no publication"
[ -n "$api_pub" ] || _fail "api has no publication"
[ -n "$slot_pub" ] || _fail "tcp0 has no publication"

app_reg=/var/lib/guarden/registry/app-production.toml
app_pub=$(sed -n 's/^web = \([0-9]*\)$/\1/p' "$app_reg")
[ -n "$app_pub" ] || _fail "app-production has no publication"
preview_reg=/var/lib/guarden/registry/app-preview.toml
run python3 "$GUARDEN_ROOT/tests/registryfield.py" "$preview_reg" alpha web
assert_exit 0
preview_pub_alpha=$(cat "$GUARDEN_STDOUT")
run python3 "$GUARDEN_ROOT/tests/registryfield.py" "$preview_reg" beta web
assert_exit 0
preview_pub_beta=$(cat "$GUARDEN_STDOUT")

assert_file_has "$tunnel" "tunnel: test-tunnel-id"
assert_file_has "$tunnel" 'hostname: "app.test.guarden"'
assert_file_has "$tunnel" 'hostname: "preview.app.test.guarden"'
assert_file_has "$tunnel" 'hostname: "tcp.test.guarden"'
assert_file_has "$tunnel" "service: \"tcp://10.0.2.2:$slot_pub\""
assert_file_lacks "$tunnel" "edge.example.com"

assert_file_has /var/lib/guarden/edge/dynamic/app-production.yml 'Host(`app.test.guarden`)'
assert_file_has /var/lib/guarden/edge/dynamic/app-production.yml '- warpsecure'
preview_edge=/var/lib/guarden/edge/dynamic/app-preview.yml
assert_file_exists "$preview_edge"
assert_file_has "$preview_edge" 'Host(`preview.app.test.guarden`)'
assert_file_has "$preview_edge" 'Path(`/alpha`)'
assert_file_has "$preview_edge" 'Path(`/beta`)'
assert_file_has "$preview_edge" "http://app-preview:$preview_pub_alpha"
assert_file_has "$preview_edge" "http://app-preview:$preview_pub_beta"
assert_file_has /var/lib/guarden/edge/dynamic/edge-staging.yml 'Host(`edge.example.com`)'
assert_file_has /var/lib/guarden/edge/dynamic/edge-staging.yml '- websecure'
assert_file_has /var/lib/guarden/edge/dynamic/edge-staging.yml 'certResolver: le'
dashboard_file=/var/lib/guarden/edge/dynamic/traefik-dashboard.yml
assert_file_exists "$dashboard_file"
assert_file_has "$dashboard_file" 'Host(`traefik.test.guarden`)'
assert_file_has "$dashboard_file" '- warpsecure'

run soil firewall --apply
assert_not_rejected
run soil firewall --check
assert_exit 0

tunnel_uid=$(getent passwd cloudflared-production | cut -d: -f3)
traefik_uid=$(getent passwd traefik-production | cut -d: -f3)
firewall=/etc/guarden/firewall/50-services.conf
assert_file_has "$firewall" "table nat"
assert_file_has "$firewall" "chain OUTPUT {"
assert_file_has "$firewall" \
    "mod owner uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport 443 DNAT to 127.0.0.1:$warp_pub;"
assert_file_has "$firewall" \
    "mod owner uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport 80 DNAT to 127.0.0.1:$web_pub;"
assert_file_has "$firewall" \
    "mod owner uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport $slot_pub jump ACCEPT;"
assert_file_has /etc/guarden/firewall/services/traefik-production.conf \
    "mod owner uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport $warp_pub jump ACCEPT;"
assert_file_has /etc/guarden/firewall/services/app-production.conf \
    "mod owner uid-owner $traefik_uid daddr 127.0.0.1 proto tcp dport $app_pub jump ACCEPT;"
assert_file_lacks /etc/guarden/firewall/services/app-production.conf \
    "uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport $app_pub"

run sh -c "iptables-legacy -t nat -S OUTPUT"
assert_exit 0
assert_stdout_has "--uid-owner $tunnel_uid"
assert_stdout_has "--dport 443"
assert_stdout_has "127.0.0.1:$warp_pub"
assert_stdout_has "--dport 80"
assert_stdout_has "127.0.0.1:$web_pub"

run weedr service start app-production
assert_exit 0
run weedr service start app-preview/alpha
assert_exit 0
run weedr service start app-preview/beta
assert_exit 0
run weedr service start traefik-production
assert_exit 0

wait_code "http://127.0.0.1:$app_pub/" 200
wait_code "http://127.0.0.1:$preview_pub_alpha/" 200
wait_code "http://127.0.0.1:$preview_pub_beta/" 200
wait_code "http://127.0.0.1:$api_pub/api/http/routers" 200

runtime=/run/user/"$tunnel_uid"
for _ in $(seq 1 30); do
    if [ -d "$runtime" ]; then
        break
    fi
    sleep 1
done
assert_dir_exists "$runtime"
mkdir -p "$runtime"
chown "$tunnel_uid:$tunnel_uid" "$runtime"
chmod 700 "$runtime"

home=/var/lib/guarden/services/cloudflared-production/home
podman_as() {
    run_in "$home" setpriv --reuid=cloudflared-production --regid=cloudflared-production --clear-groups \
        env -u OLDPWD HOME="$home" PWD="$home" USER=cloudflared-production LOGNAME=cloudflared-production \
        XDG_RUNTIME_DIR="$runtime" podman "$@"
}

podman_as pull docker.io/library/python:3.12.16-alpine3.23
assert_exit 0

cp "$GUARDEN_ROOT/tests/tunnel_dns_probe.py" /tmp/tunnel_dns_probe.py
chmod 0644 /tmp/tunnel_dns_probe.py

probe() {
    podman_as run --rm \
        --network 'pasta:--map-gw,--ipv4-only,-a,10.0.2.100,-n,24,-g,10.0.2.2' \
        -v /tmp/tunnel_dns_probe.py:/probe.py:ro \
        docker.io/library/python:3.12.16-alpine3.23 \
        python3 /probe.py "$@"
}

probe_line() {
    local name=$1 type=$2 transport=$3
    grep -F -- "$name $type $transport " "$GUARDEN_STDOUT" | head -n 1
}

probe_ready=0
for _ in $(seq 1 30); do
    probe --query "app.test.guarden:A:udp"
    if [ "$GUARDEN_EXIT" = 0 ] \
        && grep -qF "addresses=10.0.2.2" "$GUARDEN_STDOUT"; then
        probe_ready=1
        break
    fi
    sleep 1
done
if [ "$probe_ready" != 1 ]; then
    diag=$( { echo '--- probe stdout ---'; cat "$GUARDEN_STDOUT" 2>/dev/null || :; \
              echo '--- probe stderr ---'; cat "$GUARDEN_STDERR" 2>/dev/null || :; \
              echo '--- resolv.conf ---'; cat /etc/resolv.conf 2>&1 || :; \
              echo '--- hosts fence ---'; sed -n '/# BEGIN guarden cloudflared/,/# END guarden cloudflared/p' /etc/hosts 2>&1 || :; \
              podman_as ps -a 2>&1 || :; } 2>&1 )
    _fail "the container resolver did not resolve app.test.guarden to the alias: $diag"
fi

probe \
    --query "app.test.guarden:A:udp" \
    --query "app.test.guarden:A:tcp" \
    --query "app.test.guarden:AAAA:udp" \
    --query "app.test.guarden:AAAA:tcp" \
    --query "preview.app.test.guarden:A:udp" \
    --query "example.com:A:udp" \
    --query "example.com:A:tcp"
assert_exit 0

line=$(probe_line app.test.guarden A udp)
assert_string_contains "$line" "status=NOERROR"
assert_string_contains "$line" "addresses=10.0.2.2"
line=$(probe_line app.test.guarden A tcp)
assert_string_contains "$line" "status=NOERROR"
assert_string_contains "$line" "addresses=10.0.2.2"
line=$(probe_line app.test.guarden AAAA udp)
printf 'MEASURE: container app.test.guarden AAAA udp: %s\n' "$line" >&2
assert_string_contains "$line" "answers=0"
case "$line" in
    *"addresses="?*) _fail "the tunnel alias or another AAAA leaked for app.test.guarden: $line" ;;
esac
line=$(probe_line app.test.guarden AAAA tcp)
printf 'MEASURE: container app.test.guarden AAAA tcp: %s\n' "$line" >&2
assert_string_contains "$line" "answers=0"
line=$(probe_line preview.app.test.guarden A udp)
assert_string_contains "$line" "status=NOERROR"
assert_string_contains "$line" "addresses=10.0.2.2"

forwarded=$(probe_line example.com A udp)
[ -n "$forwarded" ] || _fail "the probe printed no line for example.com A udp"
assert_string_contains "$forwarded" "status=NOERROR"
case "$forwarded" in
    *"addresses=10.0.2.2"*) _fail "example.com resolved to the tunnel alias: $forwarded" ;;
esac
addresses=${forwarded##*addresses=}
[ -n "$addresses" ] || _fail "example.com A udp returned no address: $forwarded"

forwarded=$(probe_line example.com A tcp)
[ -n "$forwarded" ] || _fail "the probe printed no line for example.com A tcp"
assert_string_contains "$forwarded" "status=NOERROR"
case "$forwarded" in
    *"addresses=10.0.2.2"*) _fail "example.com resolved to the tunnel alias over TCP: $forwarded" ;;
esac
addresses=${forwarded##*addresses=}
[ -n "$addresses" ] || _fail "example.com A tcp returned no address: $forwarded"

# Full path with no --resolve or --add-host: container resolver -> pasta DNS ->
# host systemd-resolved stub -> fenced /etc/hosts -> 10.0.2.2 -> pasta mapping ->
# 127.0.0.1:443 -> nat OUTPUT DNAT -> warpsecure -> Traefik -> app container.
run_in /tmp runuser -u cloudflared-production -- env XDG_RUNTIME_DIR="$runtime" \
    podman run --rm --network 'pasta:--map-gw,--ipv4-only,-a,10.0.2.100,-n,24,-g,10.0.2.2' \
    docker.io/curlimages/curl:8.12.1 \
    curl -sk -o /dev/null -w '%{http_code}' https://app.test.guarden/
assert_exit 0
assert_stdout_has "200"

run_in /tmp runuser -u cloudflared-production -- env XDG_RUNTIME_DIR="$runtime" \
    podman run --rm --network 'pasta:--map-gw,--ipv4-only,-a,10.0.2.100,-n,24,-g,10.0.2.2' \
    docker.io/curlimages/curl:8.12.1 \
    curl -sk -o /dev/null -w '%{http_code}' --resolve app.test.guarden:443:10.0.2.2 https://app.test.guarden/
assert_exit 0
assert_stdout_has "200"

run runuser -u cloudflared-production -- curl -sk -o /dev/null -w '%{http_code}' \
    --resolve preview.app.test.guarden:443:127.0.0.1 \
    https://preview.app.test.guarden/alpha/
assert_exit 0
assert_stdout_has "200"
run runuser -u cloudflared-production -- curl -sk -o /dev/null -w '%{http_code}' \
    --resolve preview.app.test.guarden:443:127.0.0.1 \
    https://preview.app.test.guarden/beta/
assert_exit 0
assert_stdout_has "200"
run runuser -u cloudflared-production -- curl -sk -o /dev/null -w '%{http_code}' \
    --resolve preview.app.test.guarden:443:127.0.0.1 \
    https://preview.app.test.guarden/gamma/
assert_exit 0
assert_stdout_has "404"

run runuser -u cloudflared-production -- curl -sk -o /dev/null -w '%{http_code}' \
    --resolve traefik.test.guarden:443:127.0.0.1 \
    https://traefik.test.guarden/
assert_exit 0
assert_stdout_has "302"

run timeout 3 runuser -u cloudflared-production -- \
    curl -s -o /dev/null "http://127.0.0.1:$app_pub/"
[ "$GUARDEN_EXIT" != 0 ] || _fail "connector uid reached the app publication directly"

run timeout 3 runuser -u operator -- \
    curl -s -o /dev/null --resolve app.test.guarden:80:127.0.0.1 \
    http://app.test.guarden/
[ "$GUARDEN_EXIT" != 0 ] || _fail "non-connector uid reached 127.0.0.1:80"

run timeout 3 runuser -u operator -- \
    curl -sk -o /dev/null --resolve app.test.guarden:443:127.0.0.1 \
    https://app.test.guarden/
[ "$GUARDEN_EXIT" != 0 ] || _fail "non-connector uid reached 127.0.0.1:443"

run weedr expose set app-production public
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "app.test.guarden"
assert_stderr_has "tunnel_domain"
assert_file_lacks "$app_reg" "exposure"

echo "ok t465-test-guarden-warp.sh"
