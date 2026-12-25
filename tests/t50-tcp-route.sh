#!/usr/bin/env bash
# A TCP route through the edge: the slot claim, the Traefik TCP router, and the
# one public DNAT (ADR-0031).
#
# The subject is the split between the three numbers: the slot's public port,
# the edge's loopback publication for it, and the container's port. A public
# grant translates the slot port onto the EDGE publication, never the
# container's, and a route with no claim renders no router at all.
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
stage_config guarden-nomodules.toml
stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected
run weedr module add gate-traefik
assert_exit 0

staged=$GUARDEN_PREFIX/var/lib/guarden/staging/tcp-routed/9f2c1ab
mkdir -p "$staged"
cp -r "$GUARDEN_ROOT/fixtures/projects/tcp-routed/." "$staged/"

run weedr service ingest tcp-routed-staging --from poke tcp-routed@9f2c1ab
assert_exit 0
registry=$GUARDEN_PREFIX/var/lib/guarden/registry/tcp-routed-staging.toml
assert_file_exists "$registry"
service_publication=$(sed -n 's/^proxy = \([0-9]*\)$/\1/p' "$registry")
admin_publication=$(sed -n 's/^admin = \([0-9]*\)$/\1/p' "$registry")
[ -n "$service_publication" ] || _fail "the TCP route's container got no publication"
[ -n "$admin_publication" ] || _fail "the second TCP route's container got no publication"

edge_registry=$GUARDEN_PREFIX/var/lib/guarden/registry/traefik-production.toml
slot_publication=$(sed -n 's/^tcp0 = \([0-9]*\)$/\1/p' "$edge_registry")
slot1_publication=$(sed -n 's/^tcp1 = \([0-9]*\)$/\1/p' "$edge_registry")
[ -n "$slot_publication" ] || _fail "the edge allocated no publication for TCP slot tcp0"
[ -n "$slot1_publication" ] || _fail "the edge allocated no publication for TCP slot tcp1"
[ "$slot_publication" != "$service_publication" ] \
    || _fail "the slot and the service share a publication"

# The slot is allocated and bound on the edge pod, not only in the registry.
edge_pod=$GUARDEN_PREFIX/var/lib/guarden/services/traefik-production/home/.config/containers/systemd/traefik.pod
assert_file_has "$edge_pod" "PublishPort=127.0.0.1:$slot_publication:1080"

# Nothing is public before the claim. The set itself exists — the module
# add and the ingest rendered it — so assert its existence before its
# contents: a missing file must not satisfy the absence below.
conf=$GUARDEN_PREFIX/etc/guarden/firewall/50-services.conf
assert_file_exists "$conf"
assert_file_lacks "$conf" "proto tcp dport 1080 DNAT"

# The claim is the admin's act, and it is recorded once in the root-owned file.
run weedr tcp open tcp-routed-staging socks tcp0
assert_exit 0
overrides=$GUARDEN_PREFIX/etc/guarden/services/tcp-routed-staging/overrides.toml
assert_file_has "$overrides" "[tcp.routes]"
assert_file_has "$overrides" 'socks = "tcp0"'

# The public port is the slot's, and it DNATs to the EDGE, not the container.
assert_file_has "$conf" \
    "proto tcp dport 1080 DNAT to 127.0.0.1:$slot_publication;"
assert_file_lacks "$conf" \
    "proto tcp dport 1080 DNAT to 127.0.0.1:$service_publication;"
# The forwarded port is accepted at INPUT on the publication, or the DNAT
# delivers a packet nothing answers.
assert_file_has "$conf" "proto tcp dport $slot_publication jump ACCEPT;"

# A second route cannot claim a held slot, and a different slot is free.
run weedr tcp open tcp-routed-staging admin tcp0
assert_exit 1
run weedr tcp open tcp-routed-staging admin tcp1
assert_exit 0
assert_file_has "$conf" "proto tcp dport 1081 DNAT to 127.0.0.1:$slot1_publication;"
run weedr tcp close tcp-routed-staging socks

# A direct public grant on the TCP route's container is refused: the
# publication is per container, so any port of it would bypass Traefik.
run weedr port open tcp-routed-staging 8080/tcp
assert_exit 2

# roots renders the router on the slot, and no HTTP router for the TCP row.
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
edge_file=$GUARDEN_PREFIX/var/lib/guarden/edge/dynamic/tcp-routed-staging.yml
assert_file_exists "$edge_file"
assert_file_has "$edge_file" 'tcp:'
assert_file_has "$edge_file" '- tcp1'
assert_file_has "$edge_file" 'HostSNI(`*`)'
assert_file_has "$edge_file" "address: \"tcp-routed-staging:$admin_publication\""
assert_file_lacks "$edge_file" 'Host(`'

# Closing the claim removes the DNAT and the router on the next sync. This
# fixture's only route was the TCP one, so the sync deletes the service's
# edge file outright — absence of the file is the claim, asserted as such.
run weedr tcp close tcp-routed-staging admin
assert_exit 0
assert_file_lacks "$conf" "proto tcp dport 1081 DNAT"
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_missing "$edge_file"
