#!/usr/bin/env bash
# t462-transitional-cutover.sh — phase 1 keeps legacy publication, phase 3 drops it.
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

module_toml=/usr/lib/guarden/modules/gate-traefik/module.toml
unit_source=/usr/lib/guarden/modules/gate-traefik/traefik-production/.guarden/quadlet/traefik.container
sed -i '/^tunnel_tls_entrypoint = "warpsecure"$/a tunnel_entrypoint = "cloudflared"' "$module_toml"
sed -i 's/--entrypoints.traefik.address=:8080/--entrypoints.cloudflared.address=:8081 --entrypoints.traefik.address=:8080/' "$unit_source"

run weedr module add cloudflared
assert_exit 0
run weedr module add gate-traefik
assert_exit 0

edge_reg=/var/lib/guarden/registry/traefik-production.toml
web_pub=$(sed -n 's/^web = \([0-9]*\)$/\1/p' "$edge_reg")
websec_pub=$(sed -n 's/^websecure = \([0-9]*\)$/\1/p' "$edge_reg")
warp_pub=$(sed -n 's/^warpsecure = \([0-9]*\)$/\1/p' "$edge_reg")
legacy_pub=$(sed -n 's/^cloudflared = \([0-9]*\)$/\1/p' "$edge_reg")
for p in "$web_pub" "$websec_pub" "$warp_pub" "$legacy_pub"; do
    [ -n "$p" ] || _fail "phase 1 did not allocate four publications"
done
[ "$warp_pub" != "$legacy_pub" ] || _fail "phase 1 gave warpsecure and cloudflared one publication"

pod=/var/lib/guarden/services/traefik-production/home/.config/containers/systemd/traefik.pod
assert_file_has "$pod" "PublishPort=127.0.0.1:$warp_pub:8443"
assert_file_has "$pod" "PublishPort=127.0.0.1:$legacy_pub:8081"

stage_poke routed 9f2c1ab
run weedr service ingest routed-production --from poke routed@9f2c1ab
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
edge=/var/lib/guarden/edge/dynamic/routed-production.yml
assert_file_exists "$edge"
assert_file_has "$edge" "- warpsecure"
assert_file_lacks "$edge" "cloudflared"
assert_file_lacks "$edge" "websecure"

firewall=/etc/guarden/firewall/50-services.conf
tunnel_uid=$(getent passwd cloudflared-production | cut -d: -f3)
assert_file_has "$firewall" "mod owner uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport 443 DNAT to 127.0.0.1:$warp_pub;"

# Phase 3: drop the legacy field/entrypoint and re-converge.
sed -i '/^tunnel_entrypoint = "cloudflared"$/d' "$module_toml"
sed -i 's/--entrypoints.cloudflared.address=:8081 //' "$unit_source"
run weedr module add gate-traefik
assert_exit 0
web_pub2=$(sed -n 's/^web = \([0-9]*\)$/\1/p' "$edge_reg")
websec_pub2=$(sed -n 's/^websecure = \([0-9]*\)$/\1/p' "$edge_reg")
warp_pub2=$(sed -n 's/^warpsecure = \([0-9]*\)$/\1/p' "$edge_reg")
[ "$web_pub2" = "$web_pub" ] || _fail "phase 3 moved the web publication"
[ "$websec_pub2" = "$websec_pub" ] || _fail "phase 3 moved the websecure publication"
[ "$warp_pub2" = "$warp_pub" ] || _fail "phase 3 moved the warpsecure publication"
if grep -q '^cloudflared = ' "$edge_reg"; then _fail "phase 3 kept the cloudflared publication"; fi
assert_file_lacks "$pod" "127.0.0.1:$legacy_pub:8081"
assert_file_lacks "$firewall" "127.0.0.1:$legacy_pub"

firewall=/etc/guarden/firewall/50-services.conf
if grep -qE "uid-owner $tunnel_uid daddr 127\\.0\\.0\\.1 proto tcp dport $legacy_pub" "$firewall"; then
    _fail "phase 3 kept a legacy cloudflared accept"
fi
assert_file_has "$edge" "- warpsecure"
assert_file_lacks "$edge" "cloudflared"

echo "ok t462-transitional-cutover.sh"
