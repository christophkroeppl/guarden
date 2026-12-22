#!/usr/bin/env bash
# The hermes module: it requires cloudflared, and adding it installs the
# service without pulling the Hermes image.
#
# `hermes-production` is a private tunnel route, so `weedr module add hermes`
# must refuse before changing `[modules] enabled` when cloudflared is absent.
# With cloudflared enabled it installs the service, manifest and route slice;
# this suite never starts the container, so the external hermes-agent image is
# never pulled.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

cleanup() {
    local rc=0
    purge hermes-production traefik-production cloudflared-production || rc=1
    assert_no_service_left hermes-production traefik-production cloudflared-production || rc=1
    return "$rc"
}
trap cleanup EXIT
cleanup || true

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

config=/etc/guarden/guarden.toml
run weedr module add hermes
assert_exit 1
assert_one_diagnostic "error:"
assert_stderr_has "the module 'hermes' requires 'cloudflared'"
assert_stderr_has 'which is not enabled; `weedr module add cloudflared` first'
assert_file_has "$config" 'enabled = []'
assert_file_missing /var/lib/guarden/registry/hermes-production.toml
assert_file_missing /var/lib/guarden/services/hermes-production

run weedr module add cloudflared
assert_exit 0
run weedr module add gate-traefik
assert_exit 0
run weedr module add hermes
assert_exit 0
assert_file_has "$config" 'enabled = ["cloudflared", "gate-traefik", "hermes"]'

run weedr module list --json
assert_exit 0
assert_json enabled.2 '"hermes"'
assert_json available.3 '"hermes"'

assert_passwd hermes-production
registry=/var/lib/guarden/registry/hermes-production.toml
assert_file_exists "$registry"
assert_file_has "$registry" 'installed_by = "hermes"'

manifest=/var/lib/guarden/services/hermes-production/home/.guarden/service.yml
assert_file_exists "$manifest"
assert_file_lacks "$manifest" 'cloudflare:'
assert_file_lacks "$manifest" 'auth: true'

slice=/var/lib/guarden/shared/hermes-production/routes.toml
assert_file_exists "$slice"
assert_file_has "$slice" '[[cloudflared]]'
assert_file_has "$slice" 'destination = "tunnel"'
assert_file_lacks "$slice" 'cloudflare ='
assert_file_has "$slice" 'auth = false'
assert_file_exists /var/lib/guarden/edge/dynamic/hermes-production.yml
assert_file_has /var/lib/guarden/tunnel/hosts 'hermes.example.com'
assert_file_lacks /var/lib/guarden/tunnel/hosts "localhost"
run weedr hosts sync
assert_exit 0
assert_file_has /etc/hosts '10.0.2.2 hermes.example.com'
assert_file_missing /var/lib/guarden/services/cloudflared-production/home/.config/containers/systemd/cloudflared-dns.container
