#!/usr/bin/env bash
# t463-tunnel-resolver.sh — the tunnel's private-resolver sidecar.
#
# The deployed cloudflared module renders a pod with two containers: the
# pinned cloudflared container and the pinned Python DNS responder. The
# responder shares the pod network namespace on 127.0.0.1:5353, reads
# /var/lib/guarden/tunnel/hosts from a directory mount, answers A with the
# generated ingress alias, returns NOERROR with zero answers for AAAA, forwards
# other names upstream, serves UDP and TCP, and observes atomic hosts rewrites
# live without restarting. cloudflared starts after the sidecar and dials it
# with --dns-resolver-addrs.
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
run weedr service ingest routed-production --from poke routed@9f2c1ab
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
hosts=/var/lib/guarden/tunnel/hosts
assert_file_has "$hosts" '10.0.2.2 test.guarden'

units=/var/lib/guarden/services/cloudflared-production/home/.config/containers/systemd
prod_unit=$units/cloudflared-production.container
dns_unit=$units/cloudflared-dns.container
pod_unit=$units/cloudflared.pod
assert_file_exists "$prod_unit"
assert_file_exists "$dns_unit"
assert_file_exists "$pod_unit"
assert_file_has "$prod_unit" "Pod=cloudflared.pod"
assert_file_has "$prod_unit" "Exec=tunnel --config /etc/cloudflared/config.yml run --dns-resolver-addrs=127.0.0.1:5353"
assert_file_has "$prod_unit" "Volume=/var/lib/guarden/tunnel:/etc/cloudflared:ro"
assert_file_lacks "$prod_unit" "/var/lib/guarden/tunnel/hosts:/etc/hosts:ro"
assert_file_has "$prod_unit" "After=cloudflared-dns.service"
assert_file_has "$prod_unit" "Requires=cloudflared-dns.service"
assert_file_has "$dns_unit" "Pod=cloudflared.pod"
assert_file_has "$dns_unit" "Image=docker.io/library/python:3.12.16-alpine3.23"
assert_file_has "$dns_unit" "Volume=/var/lib/guarden/tunnel:/var/lib/guarden/tunnel:ro"
assert_file_lacks "$dns_unit" "/var/lib/guarden/tunnel/hosts:"
assert_file_has "$dns_unit" "Exec=/usr/local/bin/python3 /tunnel_dns.py --hosts /var/lib/guarden/tunnel/hosts --bind 127.0.0.1 --port 5353"
assert_file_exists /usr/lib/guarden/lib/guarden/tunnel_dns.py
assert_owner /usr/lib/guarden/lib/guarden/tunnel_dns.py root:root
assert_mode /usr/lib/guarden/lib/guarden/tunnel_dns.py 644

# --- upgrade path -----------------------------------------------------------
#
# Simulate a host where cloudflared was installed before the sidecar existed:
# its overrides lack the sidecar script's mount allow, its service-home source
# copy predates the two-container module, and its installed unit set has no
# cloudflared-dns container. The normal root re-render path (`weedr service
# reprobe`, not `weedr module add`) must use the shipped module source, restore
# the mount allow before loom runs, and install the new sidecar unit.
overrides=/etc/guarden/services/cloudflared-production/overrides.toml
assert_file_has "$overrides" "/usr/lib/guarden/lib/guarden/tunnel_dns.py"
python3 - "$overrides" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
text = re.sub(
    r"(?m)^allow = \[[^\n]*\]$",
    'allow = ["/var/lib/guarden/tunnel"]',
    path.read_text(encoding="utf-8"),
    count=1,
)
path.write_text(text, encoding="utf-8")
PY
assert_file_lacks "$overrides" "/usr/lib/guarden/lib/guarden/tunnel_dns.py"

service_home=/var/lib/guarden/services/cloudflared-production/home
rm -f "$service_home/.guarden/quadlet/cloudflared-dns.container"
sed -i '/^After=cloudflared-dns.service$/d' \
    "$service_home/.guarden/quadlet/cloudflared-production.container"
sed -i '/^Requires=cloudflared-dns.service$/d' \
    "$service_home/.guarden/quadlet/cloudflared-production.container"
sed -i 's|run --dns-resolver-addrs=127.0.0.1:5353|run|' \
    "$service_home/.guarden/quadlet/cloudflared-production.container"
rm -f "$units/cloudflared-dns.container"

run weedr service reprobe cloudflared-production
assert_exit 0
assert_stdout_has "reprobed cloudflared-production"
assert_stdout_has "/usr/lib/guarden/lib/guarden/tunnel_dns.py"
assert_file_has "$overrides" "/usr/lib/guarden/lib/guarden/tunnel_dns.py"
assert_file_exists "$units/cloudflared-dns.container"
assert_file_has "$units/cloudflared-production.container" \
    "run --dns-resolver-addrs=127.0.0.1:5353"

tunnel_uid=$(getent passwd cloudflared-production | cut -d: -f3)
home=/var/lib/guarden/services/cloudflared-production/home
runtime=/run/user/"$tunnel_uid"
for _ in $(seq 1 30); do
    [ -d "$runtime" ] && break
    sleep 1
done
assert_dir_exists "$runtime"

podman_as() {
    run_in "$home" setpriv --reuid=cloudflared-production --regid=cloudflared-production --clear-groups \
        env -u OLDPWD HOME="$home" PWD="$home" USER=cloudflared-production LOGNAME=cloudflared-production \
        XDG_RUNTIME_DIR="$runtime" podman "$@"
}

podman_as pull docker.io/library/python:3.12.16-alpine3.23
assert_exit 0

run systemctl --user --machine cloudflared-production@ daemon-reload
assert_exit 0
run systemctl --user --machine cloudflared-production@ start cloudflared-dns.service
assert_exit 0

run systemctl --user --machine cloudflared-production@ show cloudflared-production.service --property=After --property=Requires
assert_exit 0
assert_stdout_has "cloudflared-dns.service"

run systemctl --user --machine cloudflared-production@ is-active cloudflared-dns.service
assert_exit 0
assert_stdout_has "active"

cp "$GUARDEN_ROOT/tests/tunnel_dns_probe.py" /tmp/tunnel_dns_probe.py
chmod 0644 /tmp/tunnel_dns_probe.py

podman_as pod ps --format '{{.Name}}'
assert_exit 0
podman_pod=$(sed -n '1p' "$GUARDEN_STDOUT")
[ "$podman_pod" = "systemd-cloudflared" ] \
    || _fail "the cloudflared pod is named ${podman_pod:-none}, not systemd-cloudflared"

probe() {
    podman_as run --rm --pod "$podman_pod" \
        -v /tmp/tunnel_dns_probe.py:/probe.py:ro \
        docker.io/library/python:3.12.16-alpine3.23 \
        python3 /probe.py --server 127.0.0.1 --port 5353 "$@"
}

probe_line() {
    local name=$1 type=$2 transport=$3
    grep -F -- "$name $type $transport " "$GUARDEN_STDOUT" | head -n 1
}

probe_ready=0
for _ in $(seq 1 30); do
    probe --query "test.guarden:A:udp"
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
              podman_as logs cloudflared-production-cloudflared-dns 2>&1 || :; \
              podman_as ps -a 2>&1 || :; } 2>&1 )
    _fail "the tunnel DNS sidecar never answered test.guarden: $diag"
fi

podman_as inspect --format '{{.Id}}' cloudflared-production-cloudflared-dns
assert_exit 0
sidecar_id=$(cat "$GUARDEN_STDOUT")

probe \
    --query "test.guarden:A:udp" \
    --query "test.guarden:AAAA:udp" \
    --query "test.guarden:A:tcp" \
    --query "test.guarden:AAAA:tcp" \
    --query "example.com:A:udp" \
    --query "example.com:A:tcp"
assert_exit 0

line=$(probe_line test.guarden A udp)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"
line=$(probe_line test.guarden AAAA udp)
assert_string_contains "$line" "status=NOERROR answers=0 addresses="
line=$(probe_line test.guarden A tcp)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"
line=$(probe_line test.guarden AAAA tcp)
assert_string_contains "$line" "status=NOERROR answers=0 addresses="

forwarded=$(probe_line example.com A udp)
[ -n "$forwarded" ] || _fail "the probe printed no line for example.com A udp"
assert_string_contains "$forwarded" "status=NOERROR"
case "$forwarded" in
    *"addresses=10.0.2.2"*) _fail "example.com forwarded to the tunnel alias: $forwarded" ;;
esac
addresses=${forwarded##*addresses=}
[ -n "$addresses" ] || _fail "example.com A udp returned no address: $forwarded"

forwarded=$(probe_line example.com A tcp)
[ -n "$forwarded" ] || _fail "the probe printed no line for example.com A tcp"
assert_string_contains "$forwarded" "status=NOERROR"
case "$forwarded" in
    *"addresses=10.0.2.2"*) _fail "example.com forwarded to the tunnel alias over TCP: $forwarded" ;;
esac
addresses=${forwarded##*addresses=}
[ -n "$addresses" ] || _fail "example.com A tcp returned no address: $forwarded"

ino_before=$(stat -c %i "$hosts")
added=/var/lib/guarden/staging/added/9f2c1ab
mkdir -p "$added/.guarden/quadlet"
seed "$added/.guarden/service.yml" \
    "project: added" "units: .guarden/quadlet/" \
    "routes:" "  - container: web" "    port: 8080" "    host: added.guarden" \
    "    cloudflare: private"
seed "$added/.guarden/quadlet/web.container" "[Container]" \
    "Image=docker.io/library/nginx:1.27"
run weedr service ingest added-staging --from poke added@9f2c1ab
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_has "$hosts" '10.0.2.2 staging.added.guarden'
ino_after=$(stat -c %i "$hosts")
[ "$ino_before" != "$ino_after" ] \
    || _fail "roots replaced the hosts content without changing the inode"

podman_as inspect --format '{{.Id}}' cloudflared-production-cloudflared-dns
assert_exit 0
[ "$(cat "$GUARDEN_STDOUT")" = "$sidecar_id" ] \
    || _fail "the sidecar restarted across a hosts rewrite"

probe --query "staging.added.guarden:A:udp" --query "test.guarden:A:udp"
assert_exit 0
line=$(probe_line staging.added.guarden A udp)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"
line=$(probe_line test.guarden A udp)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"

ino_before_remove=$(stat -c %i "$hosts")
run weedr service remove added-staging
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_lacks "$hosts" 'staging.added.guarden'
ino_after_remove=$(stat -c %i "$hosts")
[ "$ino_before_remove" != "$ino_after_remove" ] \
    || _fail "roots removal did not replace the hosts file"

probe --query "staging.added.guarden:A:udp" --query "test.guarden:A:udp"
assert_exit 0
line=$(probe_line staging.added.guarden A udp)
assert_string_contains "$line" "answers=0"
case "$line" in
    *"addresses=10.0.2.2"*) _fail "removed hostname still answered the tunnel alias: $line" ;;
esac
line=$(probe_line test.guarden A udp)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"

mv "$hosts" /tmp/tunnel-hosts-missing
probe --query "test.guarden:A:udp"
assert_exit 0
line=$(probe_line test.guarden A udp)
assert_string_contains "$line" "answers=0"
case "$line" in
    *"addresses=10.0.2.2"*) _fail "a missing hosts file still answered the tunnel alias: $line" ;;
esac
rm -f /tmp/tunnel-hosts-missing
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_exists "$hosts"
probe --query "test.guarden:A:udp"
assert_exit 0
line=$(probe_line test.guarden A udp)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"

: >"$hosts"
probe --query "test.guarden:A:udp"
assert_exit 0
line=$(probe_line test.guarden A udp)
assert_string_contains "$line" "answers=0"
case "$line" in
    *"addresses=10.0.2.2"*) _fail "an empty hosts file still answered the tunnel alias: $line" ;;
esac
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
probe --query "test.guarden:A:udp"
assert_exit 0
line=$(probe_line test.guarden A udp)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"

# --- started-host upgrade path ----------------------------------------------
#
# The service has now been started and has a keep-id drop-in matching the
# probed pin. Corrupt the mount allow, the service-home source copy, the
# installed sidecar unit, and the installed cloudflared unit's resolver flag.
# The normal root re-render path must still render even though the pin carries.
keepid=/etc/containers/systemd/users/"$tunnel_uid"/cloudflared.pod.d/50-guarden-keepid.conf
run weedr service reprobe cloudflared-production
assert_exit 0
assert_file_exists "$keepid"
keepid_before=$(cat "$keepid")

python3 - "$overrides" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
text = re.sub(
    r"(?m)^allow = \[[^\n]*\]$",
    'allow = ["/var/lib/guarden/tunnel"]',
    path.read_text(encoding="utf-8"),
    count=1,
)
path.write_text(text, encoding="utf-8")
PY
assert_file_lacks "$overrides" "/usr/lib/guarden/lib/guarden/tunnel_dns.py"
rm -f "$service_home/.guarden/quadlet/cloudflared-dns.container"
sed -i '/^After=cloudflared-dns.service$/d' \
    "$service_home/.guarden/quadlet/cloudflared-production.container"
sed -i '/^Requires=cloudflared-dns.service$/d' \
    "$service_home/.guarden/quadlet/cloudflared-production.container"
sed -i 's|run --dns-resolver-addrs=127.0.0.1:5353|run|' \
    "$service_home/.guarden/quadlet/cloudflared-production.container"
rm -f "$units/cloudflared-dns.container"
sed -i 's| --dns-resolver-addrs=127.0.0.1:5353||' "$units/cloudflared-production.container"
assert_file_lacks "$units/cloudflared-production.container" "--dns-resolver-addrs=127.0.0.1:5353"

run weedr service reprobe cloudflared-production
assert_exit 0
assert_stdout_has "reprobed cloudflared-production"
assert_stdout_has "/usr/lib/guarden/lib/guarden/tunnel_dns.py"
assert_file_has "$overrides" "/usr/lib/guarden/lib/guarden/tunnel_dns.py"
assert_file_exists "$units/cloudflared-dns.container"
assert_file_has "$units/cloudflared-production.container" \
    "run --dns-resolver-addrs=127.0.0.1:5353"
[ "$(cat "$keepid")" = "$keepid_before" ] \
    || _fail "the started host's keep-id drop-in changed across the upgrade render"

echo "ok t463-tunnel-resolver.sh"
