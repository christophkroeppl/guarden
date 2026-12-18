#!/usr/bin/env bash
# t459-cloudflare-private.sh — root-approved private hostname routes.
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

[cloudflare]
account = "account-id"
zone = "zone-id"
team_name = "team-name"
gateway_passthrough = true
gateway_policy = true

[edge]
dashboard = "off"
origin_allowlist = "off"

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
sed -i '/    host: web/a\    cloudflare: private' "$manifest"

run weedr service ingest routed-staging --from poke routed@9f2c1ab
assert_exit 2
assert_stderr_has "root-owned approval"
assert_file_missing /var/lib/guarden/registry/routed-staging.toml

run weedr cloudflare grant routed-staging web private
assert_exit 0
assert_stdout_has "routed-staging web cloudflare private"
assert_file_exists /etc/guarden/cloudflare-grants.toml

run weedr service ingest routed-staging --from poke routed@9f2c1ab
assert_exit 0
assert_file_has /var/lib/guarden/registry/routed-staging.toml 'web = "private"' 
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0

host=staging.web.tunnel.example.net
tunnel=/var/lib/guarden/tunnel/config.yml
hosts=/var/lib/guarden/tunnel/hosts
edge=/var/lib/guarden/edge/dynamic/routed-staging.yml
assert_file_exists "$tunnel"
assert_file_lacks "$tunnel" "$host"
assert_file_has "$tunnel" "- service: http_status:404"
assert_file_exists "$hosts"
assert_file_has "$hosts" "10.0.2.2 $host"
assert_file_exists "$edge"
assert_file_has "$edge" "- warpsecure"
assert_file_lacks "$edge" "websecure"

run weedr expose set routed-staging loopback
assert_exit 2
assert_stderr_has "Cloudflare approval"

run weedr cloudflare revoke routed-staging web
assert_exit 0
assert_stdout_has "cloudflare approval removed"
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 2
assert_stderr_has "root-owned approval"
assert_file_has /var/lib/guarden/tunnel/config.yml "- service: http_status:404"

run weedr cloudflare grant routed-staging web private
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0

run weedr cloudflare plan
assert_exit 1
assert_stderr_has "no API token is planted"

echo "ok t459-cloudflare-private.sh"
