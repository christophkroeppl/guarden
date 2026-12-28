#!/usr/bin/env bash
# ticket 264: a preview ref rendered into cloudflared's ingress `path:` — the
# path is a regex matched first-match-wins with the `http_status:404` catch-all
# last, so an unquoted ref (`.` is a metacharacter that `systemd_escape` passes
# through raw) and an unanchored one (`/abc` matching `/abcd`) let one preview
# capture another's traffic. The template's scalar is double-quoted YAML, and
# `\x2d` is an escape that decodes in transit, undoing the escaping the ref
# validation depends on (ticket 264, spec 5.2, 6.4).
#
# Real host, real uids: `GUARDEN_PREFIX=/` and the machine's own tools, as
# `t50-route` and `t220-tendril` do. What is asserted is state — the rendered
# tunnel ingress, parsed back as the YAML `cloudflared` will parse it — and
# never a record of what a program said it was about to do.
#
# The ref-bearing route slice is where the ticket 295 fix put it: an instance's
# render installs at `shared/<service>/instances/<escaped-ref>/routes.toml` and
# the service's own `shared/<service>/routes.toml` is the slot's file — both are
# read by `roots.slices()` (spec 2 and §6.4). This suite seeds its previews'
# inputs directly rather than deploying them, because its subject is how the
# path renders from the ref, not how an instance gets created; two of the three
# are seeded at the slot path and one at its instance's own, so the walk
# `roots` takes to an instance's slice is exercised by the route count below —
# that route is read from nowhere else.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

ensure_accounts

# The shipped table with the tunnel's root-owned ingress keys. `tunnel_domain`
# is in `[ingress]` and no repository can write it; when the cloudflared module
# is installed it configures the tunnel, while preview and route hosts come from
# each manifest's base host plus the track's `host_prefix`.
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

# Three previews of one service, each ref chosen for the hole it exercises:
# `dot.x` carries the metacharacter, `abc` is the prefix an unanchored path
# would match `/abcd` with, `feature-x` carries `\x2d` through `systemd_escape`
# and is the byte a double-quoted YAML scalar decodes back to `-`. The routes are tunnel
# routes, which is what puts them on the tunnel. Two are seeded in the service's
# own slice and the third in its instance's own directory — the path an
# instance's render installs to (spec 2) — so `roots sync` has to walk to it,
# and the route count below is where a walk that does not read it shows.
seed "$GUARDEN_PREFIX/var/lib/guarden/registry/routed-preview.toml" \
    'service = "routed-preview"' 'workload = "routed"' 'project = "routed"' \
    'environment = "preview"' 'uid = 1101' 'created = "2026-12-18T00:00:00Z"' \
    '[route_hosts]' \
    'dot = "dot.tunnel.example.net"' \
    'abc = "abc.tunnel.example.net"' \
    'fx = "fx.tunnel.example.net"'

slice=$GUARDEN_PREFIX/var/lib/guarden/shared/routed-preview/routes.toml
seed "$slice" \
    'service = "routed-preview"' \
    'project = "routed"' \
    'track = "preview"' \
    '' \
    '[[routes]]' \
    'container = "web"' \
    'port = 8080' \
    'publication = 32001' \
    'host = "dot.tunnel.example.net"' \
    'label = "dot"' \
    'auth = false' \
    'target = "routed-preview:32001"' \
    'destination = "tunnel"' \
    'ref = "dot.x"' \
    '' \
    '[[routes]]' \
    'container = "web"' \
    'port = 8080' \
    'publication = 32002' \
    'host = "abc.tunnel.example.net"' \
    'label = "abc"' \
    'auth = false' \
    'target = "routed-preview:32002"' \
    'destination = "tunnel"' \
    'ref = "abc"'

seed "$GUARDEN_PREFIX/var/lib/guarden/shared/routed-preview/instances/feature\\x2dx/routes.toml" \
    'service = "routed-preview"' \
    'project = "routed"' \
    'track = "preview"' \
    '' \
    '[[routes]]' \
    'container = "web"' \
    'port = 8080' \
    'publication = 32003' \
    'host = "fx.tunnel.example.net"' \
    'label = "fx"' \
    'auth = false' \
    'target = "routed-preview:32003"' \
    'destination = "tunnel"' \
    'ref = "feature-x"'

# The render under test, driven from the working tree: the failure being
# hunted is in `roots`, and `run` executes the checkout's own module precisely
# so a stale installed copy cannot answer for it.
run roots sync
assert_exit 0

tunnel=$GUARDEN_PREFIX/var/lib/guarden/tunnel/config.yml
assert_file_exists "$tunnel"
assert_file_has "$tunnel" "ingress:"
# The tunnel carries hosts, not paths: the ref boundary is Traefik's rule.
[ "$(grep -c 'path:' "$tunnel")" = 0 ] \
    || _fail "the tunnel still carries path rules; the boundary belongs to Traefik"

# The assertions live in the .py beside this file: the path is a regex, and
# whether one preview captures another's traffic is asked with the engine the
# pattern is written for, against the file re-read as YAML. Every preview row
# targets Traefik over the tunnel's warpsecure entrypoint, never an instance
# publication.
edge_file=$GUARDEN_PREFIX/var/lib/guarden/edge/dynamic/routed-preview.yml
assert_file_exists "$edge_file"
run python3 "$GUARDEN_ROOT/tests/t360-ingress-path.py" "$tunnel" "$edge_file"
assert_exit 0
assert_stdout_empty
assert_stderr_empty

# A ref carrying a character that can break the Traefik matcher rule is refused
# by roots sync, naming the ref and the character.
seed "$GUARDEN_PREFIX/var/lib/guarden/registry/routed-badref.toml" \
    'service = "routed-badref"' 'workload = "routed"' 'project = "routed"' \
    'environment = "preview"' 'uid = 1102' 'created = "2026-12-18T00:00:00Z"' \
    '[route_hosts]' 'bad = "bad.tunnel.example.net"'
seed "$GUARDEN_PREFIX/var/lib/guarden/shared/routed-badref/routes.toml" \
    'service = "routed-badref"' \
    'project = "routed"' \
    'track = "preview"' \
    '' \
    '[[routes]]' \
    'container = "web"' \
    'port = 8080' \
    'publication = 32004' \
    'host = "bad.tunnel.example.net"' \
    'label = "bad"' \
    'auth = false' \
    'target = "routed-badref:32004"' \
    'destination = "tunnel"' \
    'ref = "bad`ref"'
run roots sync
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has 'bad`ref'
assert_stderr_has "backtick"
