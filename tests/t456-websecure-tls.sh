#!/usr/bin/env bash
# websecure TLS router: a Traefik v3 router on a plain entrypoint matches TLS
# only when it carries a "tls:" section. The renderer therefore emits a second
# router suffixed "-tls" on the websecure entrypoint with tls: {} (ticket 456).
#
# STATE only: no live HTTP. The assertions read the rendered edge file and the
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

run roots sync
assert_exit 0

edge=$GUARDEN_PREFIX/var/lib/guarden/edge/dynamic/test-tls.yml
assert_file_exists "$edge"
assert_file_has "$edge" "test-tls-test-tls:"
assert_file_has "$edge" "tls: {}"
[ "$(grep -c 'tls: {}' "$edge")" = 1 ] || _fail "expected exactly one tls: {} router"

tunnel=$GUARDEN_PREFIX/var/lib/guarden/tunnel/config.yml
assert_file_exists "$tunnel"
assert_file_has "$tunnel" 'hostname: "test.guarden"'

echo "ok t456-websecure-tls.sh"
