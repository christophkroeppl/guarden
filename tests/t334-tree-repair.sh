#!/usr/bin/env bash
# A tree an OLDER guarden made wrong is repaired by the create that reconciles
# the service (ticket 334).
#
# Ticket 333 made the CREATION path right: an instance's own quadlet directory
# is now made by `_make_tree`'s walk, `0700` to the service user. A host that
# ran guarden BEFORE that fix carries the directory the older installer made —
# `conf.write_file`'s `path.parent.mkdir`, so root-owned with the mutator's
# umask — and NOTHING repaired it:
#
#   * a CONVERGED create returns at `_converged` before the walk, so it walks
#     nothing;
#   * `weedr service start` walks nothing at all.
#
# **The measurement is a create of the SAME source.** A re-ingest of a
# DIFFERENT source is not converged, so the walk runs and repairs the tree —
# which is why ticket 333's own second-install block is GREEN today and
# proves nothing about this. The converged create is the case that repairs
# nothing, and it is the case a host upgrade runs every time.
#
# What is asserted is state on a real machine: `stat` on a directory the
# mutator really made. Nothing here reads the source.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

ensure_accounts
stage_config guarden-nomodules.toml
stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected

# The preview track is `kind = "instance"`, so this ref is an instance and not
# a slot. The service has one route, which is what makes it need a unit
# directory at all.
stage_poke routed 9f2c1ab

escaped='feature\x2fx'
home=/var/lib/guarden/services/routed-preview/home
instance_home="$home/$escaped"
instance_quadlet="$instance_home/.config/containers/systemd"
slot_quadlet="$home/.config/containers/systemd"
legacy_dropin="$instance_quadlet/web.container.d"
mirror_legacy_dropin="$slot_quadlet/web-$escaped.container.d"

run weedr service ingest routed-preview/feature/x --from poke routed@9f2c1ab
assert_exit 0
assert_stdout_has "created routed-preview"

group=$(id -gn routed-preview)

# The shape an older guarden left behind: root-owned, with the mutator's
# umask. The pre-fix mutator created the whole chain that way — the quadlet
# directory itself and the levels above it — and the drop-in directory
# under it. That directory is the older guarden's leftover from the
# start-order mechanism: it held the order drop-in, and the global order
# target it named is installed nowhere any more. The same file in the
# mirror drop-in directory in the service's own quadlet directory (the
# instance's entry is named `web-$escaped` there) is the same leftover.
# The converged create below repairs the directory and retires all of
# the files in the same reconcile, leaving the directories in place.
mkdir -p "$legacy_dropin"
seed "$legacy_dropin/10-guarden-order.conf" "[Unit]" "Wants=guarden-order.target"
mkdir -p "$mirror_legacy_dropin"
seed "$mirror_legacy_dropin/10-guarden-order.conf" "[Unit]" \
    "Wants=guarden-order.target"
seed /etc/systemd/system/guarden-order.target "[Unit]" "Wants=postgres-staging.target"

break_it() {
    chmod 0755 "$1"
    chown 0:0 "$1"
}

break_it "$instance_quadlet"
break_it "$instance_home/.config"
break_it "$instance_home/.config/containers"
break_it "$slot_quadlet"
break_it "$home/.config"
break_it "$home/.config/containers"
break_it "$legacy_dropin"

# The SAME source again. The deploy is converged, so the create returns before
# anything walks the tree — and that is the case this ticket is about.
run weedr service ingest routed-preview/feature/x --from poke routed@9f2c1ab
assert_exit 0
assert_stdout_has "converged"

# **The tree is the service's own again, and the tree's mode.** Every level of
# the chain, and the older guarden's leftover drop-in directory under the
# instance's quadlet directory, because the older mutator created every
# level of it.
#
# **This is the MEASUREMENT, and it comes first.** The mode and the owner are
# what the defect is — a directory the older installer made wrong — so the
# assertion that names the defect is the one that has to fire. The "the
# repair says what it repaired" assertion below is a SECOND property, and a
# suite that stopped on the second one would report a missing report line
# where the tree is still root-owned and `0755` — a diagnostic about the
# wrong thing.
for path in "$instance_quadlet" "$instance_home/.config" \
    "$instance_home/.config/containers" "$slot_quadlet" \
    "$home/.config" "$home/.config/containers" "$legacy_dropin"; do
    assert_mode "$path" 700
    assert_owner "$path" "routed-preview:$group"
done

# **And the legacy start-order files are retired by the same reconcile.**
# The directory they lived in is repaired above and stays; the files naming
# an order target nothing installs are gone.
assert_file_missing "$legacy_dropin/10-guarden-order.conf"
assert_file_missing "$mirror_legacy_dropin/10-guarden-order.conf"
assert_file_missing /etc/systemd/system/guarden-order.target

# **And the repair SAYS what it repaired.** A correction an operator cannot
# see is a correction an operator cannot consent to, and this is the line
# that makes the tree's rule the tree's rule rather than a fight.
assert_stdout_has "repaired"
assert_stdout_has "$instance_quadlet"

# The deploy is still converged: the repair is not a redeploy, and a verb that
# re-rendered the units on every converge would not be a converge.
assert_file_exists "$instance_quadlet/web.container"
assert_file_has "$instance_quadlet/web.container" "Image=docker.io/library/nginx:1.27"

# --- and the install funnel retires them too ----------------------------------
# A changed source is not converged, so the create takes the install
# branch — the path the converged repair above never runs. Retirement
# has to happen there as well, or a service that is only ever redeployed
# keeps its leftovers.
mkdir -p "$GUARDEN_PREFIX/var/lib/guarden/staging/routed/second"
cp -r "$GUARDEN_ROOT/fixtures/projects/routed/." \
    "$GUARDEN_PREFIX/var/lib/guarden/staging/routed/second/"
# A different unit source, so the source hash differs and the ingest is
# not converged, as in t333.
seed "$GUARDEN_PREFIX/var/lib/guarden/staging/routed/second/.guarden/quadlet/web.container" \
    "[Unit]" "Description=the routed container, second revision" \
    "" "[Container]" "Image=docker.io/library/nginx:1.27"
seed "$legacy_dropin/10-guarden-order.conf" "[Unit]" "Wants=guarden-order.target"
seed /etc/systemd/system/guarden-order.target "[Unit]" "Wants=postgres-staging.target"
run weedr service ingest routed-preview/feature/x --from poke routed@second
assert_exit 0
assert_file_missing "$legacy_dropin/10-guarden-order.conf"
assert_file_missing /etc/systemd/system/guarden-order.target

# The original source goes back on, so the block below measures the
# converged create it claims to measure: the deployed hash is the
# original source's again.
run weedr service ingest routed-preview/feature/x --from poke routed@9f2c1ab
assert_exit 0

# --- and the repair stays inside the service's own home ----------------------
# The instance's directory name is a REGISTRY KEY, and a registry is a
# root-owned file an operator can edit by hand. A key naming `..` would make
# the repair chmod and chown a directory OUTSIDE the tree it belongs to — so
# the repair refuses every path that does not resolve inside the home, and
# this is where that is measured rather than assumed.
#
# **The key is ADDED beside the real one**, and that is the whole subtlety:
# `_converged` asks whether the ref being deployed is in the registry's
# instances, so a registry whose only instance carries a different key is NOT
# converged — the create would take the other branch and the repair would
# never run at all, and the assertion below would be about nothing. So the
# registry holds BOTH keys: the real one, so the deploy stays converged, and
# the hostile one, so the repair has something to walk.
registry=/var/lib/guarden/registry/routed-preview.toml
cp "$registry" "$GUARDEN_FIXTURES/registry.toml"

# A directory OUTSIDE the service's home, with a mode and an owner the repair
# would have to change if it reached it.
outside=/var/lib/guarden/outside-the-tree
mkdir -p "$outside"
chmod 0755 "$outside"
chown 0:0 "$outside"

# The instance's key names the tree above the service's own, so the repair's
# path for it resolves outside the home. The key is planted by a TOML PARSER
# and not by `sed`, because the key's own spelling carries two escapes.
run python3 "$GUARDEN_ROOT/tests/registrykey.py" "$registry" \
    'feature\x2fx' '../../../../outside-the-tree'
assert_exit 0

run weedr service ingest routed-preview/feature/x --from poke routed@9f2c1ab
assert_exit 0
assert_stdout_has "converged"

# The directory outside the tree was NOT touched: the repair never reached it.
assert_mode "$outside" 755
assert_owner "$outside" "root:root"

# And the registry is put back, so the rest of the machine is the one this
# suite leaves behind.
cp "$GUARDEN_FIXTURES/registry.toml" "$registry"
