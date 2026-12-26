#!/usr/bin/env bash
# The operator documents agree with the code they describe.
#
# (tickets 310, 311, 312, 358)
#
# This suite asserts on the surviving documents as text — README.md,
# CONTEXT.md, AGENTS.md, SECURITY.md and examples/README.md — and on the
# templates and installer the documents describe. The assertions about the
# spec, the runbook, the PRD and the phase-0 note went with those files in
# 8c55475; what remains here is every claim about the surviving documents
# and the code that is still checkable.
#
# **The comparison is against the program's own answer wherever one exists.**
# `soil packages --list` prints the packages, so they are not transcribed
# here a second time.
#
# machine: shared
# it reads files and drives two read-only commands; it converges nothing and
# starts no machine.

# reads: README.md examples/README.md tools/install.sh
# reads: src/guarden/templates/cloud-init/template.yaml
# reads: src/guarden/templates/cloud-init/provision.sh
# reads: src/guarden/templates/guarden.toml
# reads: packages/packages.toml
# reads: CONTEXT.md AGENTS.md SECURITY.md
# reads: tests/docfragments.py

. "$(dirname "$0")/lib.sh"

README=$GUARDEN_ROOT/README.md
EXAMPLES=$GUARDEN_ROOT/examples/README.md
INSTALL=$GUARDEN_ROOT/tools/install.sh
TEMPLATE=$GUARDEN_ROOT/src/guarden/templates/cloud-init/template.yaml
PROVISION=$GUARDEN_ROOT/src/guarden/templates/cloud-init/provision.sh
GUARDEN_TEMPLATE=$GUARDEN_ROOT/src/guarden/templates/guarden.toml
PACKAGES=$GUARDEN_ROOT/packages/packages.toml
CONTEXT=$GUARDEN_ROOT/CONTEXT.md
AGENTS=$GUARDEN_ROOT/AGENTS.md
SECURITY=$GUARDEN_ROOT/SECURITY.md

# The one checkout location, read out of the installer rather than written
# here: a document that names a different one sends an operator to a path
# that is not there.
REPO_DIR=$(sed -n 's/^REPO_DIR="\${GUARDEN_REPO_DIR:-\(.*\)}"$/\1/p' "$INSTALL")
[ -n "$REPO_DIR" ] || _fail "install.sh states no REPO_DIR"
[ "$REPO_DIR" = "/usr/local/src/guarden" ] \
    || _fail "install.sh's REPO_DIR is $REPO_DIR, and the checkout is /usr/local/src/guarden"

# The installer's bootstrap order, read out of the installer.
install_order=$(sed -n 's/^PHASE_ORDER=(\(.*\))$/\1/p' "$INSTALL" \
    | tr -d '"' | tr ' ' '\n' | tr '\n' ' ')
[ -n "$install_order" ] || _fail "install.sh states no PHASE_ORDER"

# --- the update path and the bootstrap order, as README states them --------
#
# `/usr/lib/guarden` is where the programs are installed — never a git
# checkout — so the installed tree must not be named as one. And the
# bootstrap order puts `install` first, because `install` seeds the file
# `packages` resolves its fetch against; README must say so, in that order.
assert_file_lacks "$README" "git -C /usr/lib/guarden pull"
assert_file_has "$README" "seeds the file"
assert_file_has "$README" "soil install  --apply"
assert_file_has "$README" "soil packages --apply"
bootstrap_line=$(grep -n 'soil install  --apply' "$README" | head -1 | cut -d: -f1)
packages_line=$(grep -n 'soil packages --apply' "$README" | head -1 | cut -d: -f1)
[ -n "$bootstrap_line" ] || _fail "README states no bootstrap order"
[ "$bootstrap_line" -lt "$packages_line" ] \
    || _fail "README's bootstrap order puts packages before install"
expected_bootstrap="install packages storage sysctl firewall units "
[ "$install_order" = "$expected_bootstrap" ] \
    || _fail "install.sh runs [$install_order], the bootstrap order is [$expected_bootstrap]"

# --- the fresh-install command and the two-cycle cloud-init contract -------
#
# The canonical command is in README, and so is the reason a correct
# cloud-init run ends `cloud-init status: error` twice: install.sh exits
# 75 at each of the two staged btrfs reboots, so three runs converge the
# host — 75, 75, 0. The re-run command is the same one the first run used.
assert_file_has "$README" "curl -fsSL"
assert_file_has "$README" "tools/install.sh"
assert_file_has "$README" "sudo bash"
assert_file_has "$README" "cloud-init"
assert_file_has "$README" "75"
assert_file_has "$README" "cloud-init status"
assert_file_has "$README" "three"

# --- the template's own header, and the git it clones with -----------------
#
# The template is editable, so the contract is in the document the operator
# reads. The vps document's runcmd runs provision.sh, which does
# `git clone`, so the rendered packages block must install git — checked
# against the rendered document and the one package list it comes from.
assert_file_has "$TEMPLATE" "cloud-init status"
assert_file_has "$TEMPLATE" "75"
assert_file_has "$TEMPLATE" "re-run"
run soil packages --render-user-data "$GUARDEN_FIXTURES/user-data.vps.yaml" --profile vps
assert_exit 0
assert_file_has "$GUARDEN_FIXTURES/user-data.vps.yaml" "cloud-init status"
assert_file_has "$PROVISION" "git clone"
assert_file_has "$GUARDEN_FIXTURES/user-data.vps.yaml" "git"
assert_file_has "$PACKAGES" '"git"'
run soil packages --list
assert_exit 0
assert_stdout_has "git"

# --- no sentence with no subject -------------------------------------------
#
# A paragraph whose opening was rewritten and whose tail was left behind
# reads as a fragment with no subject. `tests/docfragments.py` asks about
# the SHAPE of a document — a sentence beginning lowercase where the
# previous line ended a complete sentence — over every surviving document.
run python3 "$GUARDEN_ROOT/tests/docfragments.py" \
    "$README" "$EXAMPLES" "$CONTEXT" "$AGENTS" "$SECURITY"
assert_exit 0

# --- base host, tunnel hosts and the retired DNS sidecar -------------------
#
# The surviving documents state the route-host model, the tunnel hosts file
# and the fenced /etc/hosts sync the same way, and the guarden.toml
# template carries the tunnel keys they describe.
assert_file_lacks "$README" "the tunnel's own zone"
assert_file_has "$README" "base host"
assert_file_has "$AGENTS" "/run/guarden/tunnel-restart"
assert_file_has "$SECURITY" "/var/lib/guarden/tunnel/hosts"
assert_file_lacks "$SECURITY" "root mutator also rewrites"
assert_file_has "$GUARDEN_TEMPLATE" 'tunnel_id = ""'
assert_file_has "$GUARDEN_TEMPLATE" 'tunnel_auth = "file"'
assert_file_has "$GUARDEN_TEMPLATE" 'and that host is reserved: no service route may'
assert_file_has "$CONTEXT" 'for every HTTP host the tunnel carries'
assert_file_has "$AGENTS" 'for every HTTP host the tunnel carries'
assert_file_has "$SECURITY" "resolves the tunnel's HTTP hostnames"
assert_file_has "$README" 'every tunnel-destination HTTP'
assert_file_has "$README" 'remotely managed tunnel'
assert_file_lacks "$CONTEXT" 'for the dashboard hostname (service routes'
assert_file_lacks "$SECURITY" 'answers the dashboard name'
assert_file_has "$CONTEXT" 'root `weedr hosts sync`'
assert_file_has "$CONTEXT" 'guarden-hosts.path'
assert_file_has "$CONTEXT" 'raw UDP and TCP'
assert_file_has "$AGENTS" '`hosts` lock'
assert_file_lacks "$AGENTS" 'There is no `hosts` lock'
assert_file_lacks "$AGENTS" 'library/python:3.12.16-alpine3.23'
assert_file_has "$AGENTS" 'guarden-hosts.path'
assert_file_has "$README" 'weedr hosts sync'
assert_file_has "$README" 'guarden-hosts.path'
assert_file_has "$SECURITY" 'weedr hosts sync'
assert_file_has "$SECURITY" '127.0.0.53'

echo "t480-doc-claims: ok"
