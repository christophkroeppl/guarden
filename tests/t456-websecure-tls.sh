#!/usr/bin/env bash
# Two TLS roles: public edge routers on websecure use the ACME resolver; tunnel
# HTTP routers on warpsecure use the default certificate and no public
# entrypoint. The old websecure TLS twin is gone.
#
# STATE only: no live HTTP. The assertions read the rendered edge files and the
# tunnel ingress.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

ensure_accounts

cat >"$GUARDEN_PREFIX/etc/guarden/guarden.toml" <<'TOML'
[host]
domain = "example.com"
interface = ""
admin_user = "operator"

[ingress]
alias = "10.0.2.2"
tunnel_domain = "tunnel.example.net"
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

seed "$GUARDEN_PREFIX/var/lib/guarden/registry/test-tls.toml" \
    'service = "test-tls"' 'workload = "test-tls"' 'project = "test"' \
    'environment = "production"' 'uid = 1101' 'created = "2026-12-18T00:00:00Z"' \
    '[route_hosts]' 'test = "test.guarden"'

seed "$GUARDEN_PREFIX/var/lib/guarden/shared/test-tls/routes.toml" \
    'service = "test-tls"' \
    'project = "test"' \
    'track = "production"' \
    '' \
    '[[routes]]' \
    'container = "web"' \
    'port = 8080' \
    'publication = 32001' \
    'host = "test.guarden"' \
    'label = "test"' \
    'auth = false' \
    'target = "test-tls:32001"' \
    'destination = "tunnel"'

seed "$GUARDEN_PREFIX/var/lib/guarden/registry/test-edge.toml" \
    'service = "test-edge"' 'workload = "test-edge"' 'project = "test"' \
    'environment = "production"' 'uid = 1102' 'created = "2026-12-18T00:00:00Z"' \
    '[route_hosts]' 'public = "public.example.com"'

seed "$GUARDEN_PREFIX/var/lib/guarden/shared/test-edge/routes.toml" \
    'service = "test-edge"' \
    'project = "test"' \
    'track = "production"' \
    '' \
    '[[routes]]' \
    'container = "web"' \
    'port = 8080' \
    'publication = 32002' \
    'host = "public.example.com"' \
    'label = "public"' \
    'auth = false' \
    'target = "test-edge:32002"' \
    'destination = "edge"'

run roots sync
assert_exit 0

edge=$GUARDEN_PREFIX/var/lib/guarden/edge/dynamic/test-tls.yml
assert_file_exists "$edge"
assert_file_has "$edge" "test-tls-test:"
assert_file_has "$edge" "- warpsecure"
assert_file_has "$edge" "tls: {}"
assert_file_lacks "$edge" "websecure"
assert_file_lacks "$edge" "cloudflared"
assert_file_lacks "$edge" "certResolver"
[ "$(grep -c 'tls: {}' "$edge")" = 1 ] || _fail "expected exactly one tls: {} router"

edge_public=$GUARDEN_PREFIX/var/lib/guarden/edge/dynamic/test-edge.yml
assert_file_exists "$edge_public"
assert_file_has "$edge_public" "- websecure"
assert_file_has "$edge_public" "certResolver: le"
assert_file_lacks "$edge_public" "warpsecure"

tunnel=$GUARDEN_PREFIX/var/lib/guarden/tunnel/config.yml
assert_file_exists "$tunnel"
assert_file_has "$tunnel" 'hostname: "test.guarden"'
assert_file_has "$tunnel" 'service: "https://10.0.2.2:443"'
assert_file_has "$tunnel" "noTLSVerify: true"
assert_file_has "$tunnel" 'httpHostHeader: "test.guarden"'

echo "ok t456-websecure-tls.sh"
