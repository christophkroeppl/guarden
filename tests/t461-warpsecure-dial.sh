#!/usr/bin/env bash
# t461-warpsecure-dial.sh — real dial through nat OUTPUT to warpsecure TLS.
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
tunnel_id = "test-tunnel-id"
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
manifest=/var/lib/guarden/staging/routed/9f2c1ab/.guarden/service.yml
sed -i 's/^    host: web$/    host: "test.guarden"/' "$manifest"
sed -i '/    host: "test.guarden"/a\    cloudflare: private' "$manifest"
run weedr cloudflare grant routed-production test.guarden private
assert_exit 0
run weedr service ingest routed-production --from poke routed@9f2c1ab
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_has /var/lib/guarden/tunnel/hosts '10.0.2.2 test.guarden'
assert_file_lacks /var/lib/guarden/tunnel/config.yml 'test.guarden'
assert_file_has /var/lib/guarden/edge/dynamic/routed-production.yml 'Host(`test.guarden`)'
run soil firewall --apply
assert_not_rejected

run weedr service start routed-production
assert_exit 0
run weedr service start traefik-production
assert_exit 0

edge_reg=/var/lib/guarden/registry/traefik-production.toml
web_pub=$(sed -n 's/^web = \([0-9]*\)$/\1/p' "$edge_reg")
websecure_pub=$(sed -n 's/^websecure = \([0-9]*\)$/\1/p' "$edge_reg")
warp_pub=$(sed -n 's/^warpsecure = \([0-9]*\)$/\1/p' "$edge_reg")
api_pub=$(sed -n 's/^api = \([0-9]*\)$/\1/p' "$edge_reg")
tunnel_uid=$(getent passwd cloudflared-production | cut -d: -f3)
app_pub=$(sed -n 's/^web = \([0-9]*\)$/\1/p' /var/lib/guarden/registry/routed-production.toml)
[ -n "$web_pub" ] && [ -n "$websecure_pub" ] && [ -n "$warp_pub" ] && [ -n "$api_pub" ] && [ -n "$app_pub" ] \
    || _fail "missing publications"

# Wait for the edge API and the app to answer before dialling.
code=''
for _ in $(seq 1 30); do
    code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$api_pub/api/http/routers" || true)
    [ "$code" = 200 ] && break
    sleep 1
done
[ "$code" = 200 ] || _fail "edge API did not answer (got $code)"
code=''
for _ in $(seq 1 30); do
    code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$app_pub/" || true)
    [ "$code" = 200 ] && break
    sleep 1
done
[ "$code" = 200 ] || _fail "app did not answer (got $code)"

# Connector uid -> host loopback 443 -> nat OUTPUT -> warpsecure publication ->
# Traefik default cert -> warpsecure router -> app container.
run runuser -u cloudflared-production -- curl -sk -o /dev/null -w '%{http_code}' \
    --resolve test.guarden:443:127.0.0.1 https://test.guarden/
assert_exit 0
assert_stdout_has "200"

# The cable presents a TLS certificate, and it is Traefik's default cert (no LE
# possible for the private name on a throwaway machine), not plaintext.
run runuser -u cloudflared-production -- sh -c \
    "echo | openssl s_client -connect 127.0.0.1:443 -servername test.guarden 2>/dev/null | grep -m1 'subject='"
assert_exit 0
assert_stdout_has "TRAEFIK DEFAULT CERT"

# Negative: the connector uid dialling the public websecure publication is
# dropped by the OUTPUT deny; the process is not accepted there.
run timeout 3 runuser -u cloudflared-production -- \
    curl -sk -o /dev/null --resolve test.guarden:$websecure_pub:127.0.0.1 \
    "https://test.guarden:$websecure_pub/"
[ "$GUARDEN_EXIT" != 0 ] || _fail "connector uid reached the websecure publication"

# Negative: the connector uid dialling an HTTP app publication directly is
# dropped; only Traefik's edge uid is accepted there.
run timeout 3 runuser -u cloudflared-production -- \
    curl -s -o /dev/null "http://127.0.0.1:$app_pub/"
[ "$GUARDEN_EXIT" != 0 ] || _fail "connector uid reached the HTTP application publication directly"

# Negative: a non-connector uid dialling 127.0.0.1:443 is not DNATed and finds
# no listener.
run timeout 3 runuser -u operator -- \
    curl -sk -o /dev/null --resolve test.guarden:443:127.0.0.1 \
    https://test.guarden/
[ "$GUARDEN_EXIT" != 0 ] || _fail "non-connector uid reached 127.0.0.1:443"

# Real pasta-container dial as the connector uid: the mounted hosts file
# resolves the private name to 10.0.2.2, pasta maps that to host loopback 443,
# and nat OUTPUT reaches warpsecure.
mkdir -p "/run/user/$tunnel_uid"
chown "$tunnel_uid:$tunnel_uid" "/run/user/$tunnel_uid"
chmod 700 "/run/user/$tunnel_uid"
run_in /tmp runuser -u cloudflared-production -- env XDG_RUNTIME_DIR="/run/user/$tunnel_uid" \
    podman run --rm --network 'pasta:--map-gw,--ipv4-only,-a,10.0.2.100,-n,24,-g,10.0.2.2' \
    -v /var/lib/guarden/tunnel/hosts:/etc/hosts:ro \
    docker.io/curlimages/curl:8.12.1 \
    curl -sk -o /dev/null -w '%{http_code}' https://test.guarden/
assert_exit 0
assert_stdout_has "200"

echo "ok t461-warpsecure-dial.sh"
