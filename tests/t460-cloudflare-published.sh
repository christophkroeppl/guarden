#!/usr/bin/env bash
# t460-cloudflare-published.sh — published app Access origin config and dashboard gate.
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
zone_name = "web"
access_policy = "policy-id"
team_name = "team-name"
gateway_passthrough = true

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
run weedr service ingest routed-staging --from poke routed@9f2c1ab
assert_exit 0

manifest=/var/lib/guarden/staging/routed/9f2c1ab/.guarden/service.yml
sed -i '/    host: web/a\    cloudflare: published\n    access: true' "$manifest"
run weedr service ingest routed-staging --from poke routed@9f2c1ab
assert_exit 0

run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 2
assert_stderr_has "records no Access audience"

mkdir -p /var/lib/guarden/cloudflare
cat >/var/lib/guarden/cloudflare/state.toml <<'TOML'
version = 1

[resources."access_app:staging.web"]
id = "app-id"
kind = "access_app"
host = "staging.web"
service = "routed-staging"
label = "web"
marker = "guarden cloudflare staging.web"
owned = true
tunnel_id = "test-tunnel-id"
route_class = "published"
app_id = "app-id"
aud = "aud-123"
policy_id = "policy-id"

[resources."access_app:preview.web"]
id = "preview-app-id"
kind = "access_app"
host = "preview.web"
service = "routed-preview"
label = "web"
marker = "guarden cloudflare preview.web"
owned = true
tunnel_id = "test-tunnel-id"
route_class = "published"
app_id = "preview-app-id"
aud = "aud-preview-123"
policy_id = "policy-id"
TOML
chown root:guarden /var/lib/guarden/cloudflare/state.toml
chmod 0640 /var/lib/guarden/cloudflare/state.toml

run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
tunnel=/var/lib/guarden/tunnel/config.yml
assert_file_has "$tunnel" 'hostname: "staging.web"'
assert_file_has "$tunnel" 'service: "https://10.0.2.2:443"'
assert_file_has "$tunnel" "noTLSVerify: true"
assert_file_has "$tunnel" 'httpHostHeader: "staging.web"'
assert_file_has "$tunnel" "access:"
assert_file_has "$tunnel" "required: true"
assert_file_has "$tunnel" 'teamName: "team-name"'
assert_file_has "$tunnel" '- "aud-123"'
hosts=/var/lib/guarden/tunnel/hosts
assert_file_exists "$hosts"
assert_file_lacks "$hosts" "staging.web"

# A preview instance of a published route inherits the published class: it
# gets a published ingress row with Access and no private hosts-file entry.
run weedr service ingest routed-preview/alpha --from poke routed@9f2c1ab
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_has "$tunnel" 'hostname: "preview.web"'
assert_file_has "$tunnel" 'httpHostHeader: "preview.web"'
assert_file_has "$tunnel" '- "aud-preview-123"'
assert_file_lacks "$hosts" "10.0.2.2 preview.web"

sed -i 's/^dashboard = "off"$/dashboard = "tunnel"/' /etc/guarden/guarden.toml
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 2
assert_stderr_has "dashboard_gateway_policy is false"

sed -i '/^\[cloudflare\]$/a dashboard_gateway_policy = true' /etc/guarden/guarden.toml
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
dashboard=/var/lib/guarden/edge/dynamic/traefik-dashboard.yml
assert_file_exists "$dashboard"
assert_file_has "$dashboard" "- warpsecure"
assert_file_lacks "$dashboard" "websecure"
assert_file_lacks "$dashboard" "cloudflared"
assert_file_has /var/lib/guarden/tunnel/hosts "10.0.2.2 traefik.tunnel.example.net"

echo "ok t460-cloudflare-published.sh"
