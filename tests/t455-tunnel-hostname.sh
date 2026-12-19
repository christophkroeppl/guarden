#!/usr/bin/env bash
# t455-tunnel-hostname.sh — the mutator allocates the base host plus the track
# prefix, and the record holds the final name.
#
# A route's `host:` is a base host; the track's `host_prefix` is prepended once
# and `tunnel_domain` does not add a suffix. The record is the authority
# (spec 3.4), and it is what `roots` renders, what `weedr share issue` grants a
# customer access to, what `weedr service list` reports and what `twig` links to.
#
# What is asserted is STATE: the registry's `[route_hosts]`, the rendered
# tunnel ingress file read back as YAML, and the grant's own record. Never a
# record of what a program said it was about to do.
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

# The shipped table with the tunnel's zone set, so the tunnel is configured
# (`weedr module add cloudflared` refuses without it) and the module set makes
# the DERIVED default resolve to `tunnel` — which is the posture under test.
#
# `[ingress] tunnel_domain` is root-owned and no repository can write it, and
# it is the zone the tunnel serves.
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

[share]
max = "2d"
account = ""
app = ""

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

[[environments]]
name = "testing"
host_prefix = "testing."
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

registry=/var/lib/guarden/registry
tunnel=/var/lib/guarden/tunnel/config.yml

# --- a production service behind the tunnel ---------------------------------
#
# The derived default is the tunnel, because the cloudflared module is
# installed and the track states no `expose` of its own (ticket 293).
stage_poke routed 9f2c1ab
run weedr service ingest routed-production --from poke routed@9f2c1ab
assert_exit 0

prodreg=$registry/routed-production.toml
assert_file_exists "$prodreg"

# **The record carries the base host plus the track prefix.** Read with a TOML
# parser rather than with `sed`: the registry writes a table of base host ->
# final host, and the assertion is about the VALUE under the `web` key.
run python3 "$GUARDEN_ROOT/tests/registryhost.py" "$prodreg" web
assert_exit 0
prodhost=$(cat "$GUARDEN_STDOUT")
[ "$prodhost" = "web" ] \
    || _fail "the production service claims the route host ${prodhost:-none}, expected web"

# `tunnel_domain` does not add a suffix to the allocated name.
[ "$prodhost" != "web.tunnel.example.net" ] \
    || _fail "the tunnel route added a tunnel_domain suffix to the base host"

# --- the tunnel ingress file carries that name, asserted in full -----------
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_exists "$tunnel"

# **A WHOLE LINE, not a substring.** The whole line is matched, so the value
# is measured exactly.
run grep -qxF '  - hostname: "web"' "$tunnel"
assert_exit 0
assert_file_lacks "$tunnel" 'hostname: "web.tunnel.example.net"'

# A tunnel route now also renders into the edge's directory,
# because cloudflared dials Traefik and Traefik routes by Host header. The
# edge answers this name, but attaches no middleware.
assert_file_exists /var/lib/guarden/edge/dynamic/routed-production.yml
run grep -qxF '      rule: "Host(`web`)"' \
    /var/lib/guarden/edge/dynamic/routed-production.yml
assert_exit 0

# The name is read back as the YAML cloudflared will parse it, and it is the
# name in the ingress list — not a line that happens to contain it.
run python3 "$GUARDEN_ROOT/tests/t455-tunnel-hostname.py" "$tunnel" "web"
assert_exit 0
assert_stdout_empty
assert_stderr_empty

# --- a staging service takes the track's prefix with it ---------------------
#
# The prefix is the track's own: the name is `<prefix><base host>`, so a
# staging service is `staging.web` with no tunnel zone suffix.
run weedr service ingest routed-staging --from poke routed@9f2c1ab
assert_exit 0
run python3 "$GUARDEN_ROOT/tests/registryhost.py" "$registry/routed-staging.toml" web
assert_exit 0
stagehost=$(cat "$GUARDEN_STDOUT")
[ "$stagehost" = "staging.web" ] \
    || _fail "the staging service claims the route host ${stagehost:-none}, expected staging.web"

# --- a grant names the name the tunnel serves --------------------------------
#
# `weedr share issue` writes a Cloudflare Access policy keyed on the route's
# recorded final host. A grant that named another name would grant access to a
# hostname the tunnel does not answer, and the customer would be refused for a
# reason nobody can see.
run weedr share issue routed-production alice@example.com --until 2d
assert_exit 0
first=$(sed -n 's/^issued \([0-9a-f]*\) .*/\1/p' "$GUARDEN_STDOUT")
[ -n "$first" ] || _fail "the issue printed no id"
assert_file_has "/var/lib/guarden/share/$first.toml" 'hosts = ["web"]'

# --- a preview keeps the ONE host of its service ------------------------------
#
# All instances of one preview service share its final host and the ref is a
# path on it (spec 9).
run weedr service ingest routed-preview/alpha --from poke routed@9f2c1ab
assert_exit 0
run python3 "$GUARDEN_ROOT/tests/registryhost.py" "$registry/routed-preview.toml" web
assert_exit 0
previewhost=$(cat "$GUARDEN_STDOUT")
[ "$previewhost" = "preview.web" ] \
    || _fail "the preview service claims the route host ${previewhost:-none}, expected preview.web"

# The preview's own slice carries the ref, and the tunnel's ingress uses the
# service's recorded `preview.web` host with no tunnel zone rewrite.
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_has "$tunnel" 'hostname: "preview.web"'
assert_file_lacks "$tunnel" "preview.tunnel.example.net"
assert_file_lacks "$tunnel" "preview.web.tunnel.example.net"

# --- a non-preview instance track uses the same generic route model ---------
run weedr service ingest routed-testing/alpha --from poke routed@9f2c1ab
assert_exit 0
run python3 "$GUARDEN_ROOT/tests/registryhost.py" "$registry/routed-testing.toml" web
assert_exit 0
testinghost=$(cat "$GUARDEN_STDOUT")
[ "$testinghost" = "testing.web" ] \
    || _fail "the testing instance claims the route host ${testinghost:-none}, expected testing.web"
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_has "$tunnel" 'hostname: "testing.web"'
testing_edge=/var/lib/guarden/edge/dynamic/routed-testing.yml
assert_file_exists "$testing_edge"
assert_file_has "$testing_edge" 'Host(`testing.web`)'
assert_file_has "$testing_edge" 'Path(`/alpha`)'

# A prefixed track must keep its derived name across an exposure round trip.
run weedr expose set routed-staging loopback
assert_exit 0
run weedr expose set routed-staging tunnel
assert_exit 0
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_has "$tunnel" 'hostname: "staging.web"'

# --- the destination does not move a route's allocated host ------------------
run weedr expose set routed-production loopback
assert_exit 0
run python3 "$GUARDEN_ROOT/tests/registryhost.py" "$prodreg" web
assert_exit 0
demoted=$(cat "$GUARDEN_STDOUT")
[ "$demoted" = "web" ] \
    || _fail "a demoted route claims the host ${demoted:-none}, expected web"
run weedr expose set routed-production tunnel
assert_exit 0
run python3 "$GUARDEN_ROOT/tests/registryhost.py" "$prodreg" web
assert_exit 0
promoted=$(cat "$GUARDEN_STDOUT")
[ "$promoted" = "web" ] \
    || _fail "a re-promoted route claims the host ${promoted:-none}, expected web"
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
run grep -qxF '  - hostname: "web"' "$tunnel"
assert_exit 0

# --- a base host carrying a track prefix is refused, and says why ------------
other=/var/lib/guarden/staging/other/9f2c1ab
mkdir -p "$other/.guarden/quadlet"
seed "$other/.guarden/service.yml" "project: other" "units: .guarden/quadlet/" \
    "routes:" "  - container: web" "    port: 8080" "    host: preview.example.com"
seed "$other/.guarden/quadlet/web.container" "[Container]" \
    "Image=docker.io/library/nginx:1.27"
run weedr service ingest other-production --from poke other@9f2c1ab
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "preview.example.com"
assert_stderr_has "host_prefix"
assert_file_missing "$registry/other-production.toml"
assert_no_passwd other-production

# --- tunnel_domain does not participate in route allocation ------------------
seed "$other/.guarden/service.yml" "project: other" "units: .guarden/quadlet/" \
    "routes:" "  - container: web" "    port: 8080" "    host: api.example.com"
sed -i '/^tunnel_domain = "tunnel.example.net"$/s/.*/tunnel_domain = ""/' \
    "$GUARDEN_PREFIX/etc/guarden/guarden.toml"
run weedr service ingest other-production --from poke other@9f2c1ab
assert_exit 0
run python3 "$GUARDEN_ROOT/tests/registryhost.py" "$registry/other-production.toml" \
    api.example.com
assert_exit 0
assert_stdout_has "api.example.com"
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_has "$tunnel" 'hostname: "api.example.com"'

# --- a route base host may write ${domain}, substituted before allocation ----
seed "$other/.guarden/service.yml" "project: other" "units: .guarden/quadlet/" \
    "routes:" "  - container: web" "    port: 8080" '    host: dyn.${domain}'
seed "$other/.guarden/service.preview.yml" "project: other" "units: .guarden/quadlet/" \
    "routes:" "  - container: web" "    port: 8080" '    host: pv.${domain}'
run weedr service ingest other-production --from poke other@9f2c1ab
assert_exit 0
run python3 "$GUARDEN_ROOT/tests/registryhost.py" "$registry/other-production.toml" \
    dyn.example.com
assert_exit 0
assert_stdout_has "dyn.example.com"
assert_file_lacks "$registry/other-production.toml" '${domain}'
assert_file_lacks \
    /var/lib/guarden/services/other-production/home/.guarden/service.yml '${domain}'
assert_file_has \
    /var/lib/guarden/services/other-production/home/.guarden/service.preview.yml \
    'host: pv.example.com'
assert_file_lacks \
    /var/lib/guarden/services/other-production/home/.guarden/service.preview.yml \
    '${domain}'
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_has "$tunnel" 'hostname: "dyn.example.com"'
assert_file_lacks "$tunnel" '${domain}'
assert_file_has /var/lib/guarden/edge/dynamic/other-production.yml \
    'Host(`dyn.example.com`)'
assert_file_lacks /var/lib/guarden/edge/dynamic/other-production.yml '${domain}'

# --- an empty [host] domain refuses a ${domain} route base host --------------
sed -i 's/^domain = .*/domain = ""/' "$GUARDEN_PREFIX/etc/guarden/guarden.toml"
seed "$other/.guarden/service.yml" "project: other" "units: .guarden/quadlet/" \
    "routes:" "  - container: web" "    port: 8080" '    host: empty.${domain}'
run weedr service ingest other-staging --from poke other@9f2c1ab
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has 'empty.${domain}'
assert_stderr_has '[host] domain'
assert_file_missing "$registry/other-staging.toml"
assert_no_passwd other-staging
