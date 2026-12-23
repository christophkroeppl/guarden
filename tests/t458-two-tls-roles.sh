#!/usr/bin/env bash
# t458-two-tls-roles.sh — public websecure + tunnel warpsecure roles.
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

edge_reg=/var/lib/guarden/registry/traefik-production.toml
unit=/var/lib/guarden/services/traefik-production/home/.config/containers/systemd/traefik.container
tunnel=/var/lib/guarden/tunnel/config.yml
hosts=/var/lib/guarden/tunnel/hosts

assert_file_exists "$edge_reg"
assert_file_has "$unit" "--entrypoints.warpsecure.address=:8443"
assert_file_has "$unit" "--entrypoints.warpsecure.http.tls=true"
assert_file_has "$unit" "--entrypoints.websecure.http.tls=true"
assert_file_lacks "$unit" "--entrypoints.cloudflared.address"

warp_pub=$(sed -n 's/^warpsecure = \([0-9]*\)$/\1/p' "$edge_reg")
web_pub=$(sed -n 's/^web = \([0-9]*\)$/\1/p' "$edge_reg")
websec_pub=$(sed -n 's/^websecure = \([0-9]*\)$/\1/p' "$edge_reg")
[ -n "$warp_pub" ] || _fail "warpsecure has no publication"
[ -n "$web_pub" ] || _fail "web has no publication"
[ -n "$websec_pub" ] || _fail "websecure has no publication"

stage_poke routed 9f2c1ab
run weedr service ingest routed-production --from poke routed@9f2c1ab
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0

svc_slice=/var/lib/guarden/shared/routed-production/routes.toml
edge_yml=/var/lib/guarden/edge/dynamic/routed-production.yml
assert_file_exists "$edge_yml"
assert_file_has "$edge_yml" "- warpsecure"
assert_file_has "$edge_yml" "tls: {}"
assert_file_lacks "$edge_yml" "websecure"
assert_file_lacks "$edge_yml" "cloudflared"
assert_file_lacks "$edge_yml" "certResolver"

assert_file_exists "$tunnel"
assert_file_has "$tunnel" 'service: "https://10.0.2.2:443"'
assert_file_has "$tunnel" "noTLSVerify: true"
assert_file_has "$tunnel" 'httpHostHeader: "web"'
assert_file_has "$tunnel" "- service: http_status:404"

assert_file_exists "$hosts"
assert_file_has "$hosts" "10.0.2.2 web"
assert_file_lacks "$hosts" "127.0.0.1 localhost"
assert_file_lacks "$hosts" "::1 localhost"

cloudflared_units=/var/lib/guarden/services/cloudflared-production/home/.config/containers/systemd
cloudflared_unit=$cloudflared_units/cloudflared-production.container
assert_file_exists "$cloudflared_unit"
assert_file_has "$cloudflared_unit" "Image=docker.io/cloudflare/cloudflared:2026.11.0"
assert_file_has "$cloudflared_unit" "Exec=tunnel --config /etc/cloudflared/config.yml run"
assert_file_lacks "$cloudflared_unit" "--dns-resolver-addrs"
assert_file_lacks "$cloudflared_unit" "cloudflared-dns.service"
assert_file_has "$cloudflared_unit" "Volume=/var/lib/guarden/tunnel:/etc/cloudflared:ro"
assert_file_lacks "$cloudflared_unit" "/var/lib/guarden/tunnel/hosts:/etc/hosts:ro"
assert_file_missing "$cloudflared_units/cloudflared-dns.container"
assert_file_missing /usr/lib/guarden/lib/guarden/tunnel_dns.py
assert_file_exists "$cloudflared_units/cloudflared.pod"

tunnel_uid=$(getent passwd cloudflared-production | cut -d: -f3)
traefik_uid=$(getent passwd traefik-production | cut -d: -f3)
app_pub=$(sed -n 's/^web = \([0-9]*\)$/\1/p' /var/lib/guarden/registry/routed-production.toml)
[ -n "$app_pub" ] || _fail "routed-production has no application publication"

firewall=/etc/guarden/firewall/50-services.conf
assert_file_has "$firewall" "table nat"
assert_file_has "$firewall" "chain OUTPUT {"
assert_file_has "$firewall" "mod owner uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport 443 DNAT to 127.0.0.1:$warp_pub;"
assert_file_has "$firewall" "mod owner uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport 80 DNAT to 127.0.0.1:$web_pub;"
assert_file_lacks "$firewall" "uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport 443 jump ACCEPT;"
assert_file_lacks "$firewall" "uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport 80 jump ACCEPT;"
assert_file_lacks "$firewall" "proto udp dport 443 DNAT to 127.0.0.1:$warp_pub"

edge_svc=/etc/guarden/firewall/services/traefik-production.conf
app_svc=/etc/guarden/firewall/services/routed-production.conf
assert_file_has "$edge_svc" "mod owner uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport $warp_pub jump ACCEPT;"
assert_file_has "$edge_svc" "mod owner uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport $web_pub jump ACCEPT;"
assert_file_lacks "$edge_svc" "uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport $websec_pub"
assert_file_has "$app_svc" "mod owner uid-owner $traefik_uid daddr 127.0.0.1 proto tcp dport $app_pub jump ACCEPT;"
assert_file_lacks "$app_svc" "uid-owner $tunnel_uid daddr 127.0.0.1 proto tcp dport $app_pub"

run soil firewall --apply
assert_not_rejected
run soil firewall --check
assert_exit 0

run sh -c "iptables-legacy -t nat -S OUTPUT"
assert_exit 0
assert_stdout_has "--uid-owner $tunnel_uid"
assert_stdout_has "--dport 443"
assert_stdout_has "127.0.0.1:$warp_pub"
assert_stdout_has "--dport 80"
assert_stdout_has "127.0.0.1:$web_pub"
run sh -c "iptables-legacy -t nat -S OUTPUT"
assert_exit 0
assert_stdout_lacks "-p udp --dport 443"

run sh -c "iptables-legacy -S"
assert_exit 0
assert_stdout_has "dport $warp_pub"
assert_stdout_has "dport $web_pub"
assert_stdout_has "dport $app_pub"

run weedr hosts sync
assert_exit 0
assert_file_has /etc/hosts '# BEGIN guarden cloudflared (managed — do not edit)'
assert_file_has /etc/hosts '# END guarden cloudflared'
assert_file_has /etc/hosts '10.0.2.2 web'

cp /etc/hosts /tmp/t458-hosts-before
python3 - /etc/hosts <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
text = re.sub(
    r"(?ms)^# BEGIN guarden cloudflared[^\n]*\n.*?^# END guarden cloudflared\r?\n?",
    "",
    path.read_text(encoding="utf-8"),
)
path.write_text(
    text + "\n# BEGIN guarden cloudflared (managed — do not edit)\n"
    "10.0.2.2 old.example\n# END guarden cloudflared\n",
    encoding="utf-8",
)
PY
run weedr hosts sync
assert_exit 0
assert_file_lacks /etc/hosts 'old.example'
assert_file_has /etc/hosts '10.0.2.2 web'

echo "ok t458-two-tls-roles.sh"
