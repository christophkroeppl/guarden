#!/usr/bin/env bash
# Cuts throwaway LXD VMs from a golden snapshot, for tests/scenarios/driver.py and tools/warp-e2e.
#
# usage: tests/lxc.sh provision       build the golden, convert it to btrfs, snapshot it
#        tests/lxc.sh cut <name>      a fresh VM under a name nothing else has
#        tests/lxc.sh remove <name>   remove a VM this checkout cut, and no other
#        tests/lxc.sh shell           a shell in a fresh VM, removed on exit
#        tests/lxc.sh destroy         remove the golden
#        tests/lxc.sh clean           remove the golden, the shell VMs and the storage pool

set -uo pipefail

LXC=${GUARDEN_LXC:-/snap/bin/lxc}
GOLDEN=${GUARDEN_LXC_GOLDEN:-guarden-golden}
REPO=${GUARDEN_LXC_REPO:-$(dirname "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")")}
REPO_HASH=$(printf %s "$(readlink -f "$REPO")" | sha256sum | cut -c1-8)
# Every machine this checkout cuts carries its hash; `remove` touches no other.
OWNER_KEY=user.guarden-checkout
RUNNER=${GUARDEN_LXC_RUNNER:-guarden-run-$(basename "$REPO" | tr -cd 'A-Za-z0-9' | cut -c1-30)-$REPO_HASH-$$}
RUNNER_ROOT_SIZE=${GUARDEN_LXC_RUNNER_ROOT_SIZE:-20GiB}
RUNNER_MEMORY=${GUARDEN_LXC_RUNNER_MEMORY:-6GiB}
SNAPSHOT=${GUARDEN_LXC_SNAPSHOT:-base}
IMAGE=${GUARDEN_LXC_IMAGE:-ubuntu:26.04}
POOL=${GUARDEN_LXC_POOL:-guarden-btrfs}
POOL_SOURCE=${GUARDEN_LXC_POOL_SOURCE:-/media/data/guarden-lxd}
VM_REPO=${GUARDEN_LXC_VM_REPO:-/home/ubuntu/guarden}

APT_LOCK_SH=$REPO/tests/aptlock.sh
APT_LOCK_GUEST=''
[ -r "$APT_LOCK_SH" ] && APT_LOCK_GUEST=$(<"$APT_LOCK_SH")

PROBE_CUT=$REPO/tests/probecut.sh

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

[ -x "$LXC" ] || die "$LXC not found; the LXD snap is not installed at that path"

_state() { $LXC list "$1" -f csv -c s 2>/dev/null; }
_exists() { $LXC info "$1" >/dev/null 2>&1; }

# `lxc config get <instance> root.pool` answers an empty string on this LXD.
_pool_of() {
    $LXC config show "$1" 2>/dev/null \
        | sed -n '/^  root:/,/^[a-z]/p' \
        | awk '/^[[:space:]]+pool:/ {print $2; exit}'
}

_has_snapshot() {
    local listing
    listing=$($LXC info "$1" 2>/dev/null | sed -n '/^Snapshots:/,$p') || return 1
    # A pipe into `grep -q` would end the producer with SIGPIPE and read as "no snapshot".
    grep -qE "^\| +$SNAPSHOT +" <<<"$listing"
}

# -T: with a PTY, stdin is a terminal and a verb that asks before it deletes stops refusing.
vm_exec_t() {
    local instance=$1
    shift
    $LXC exec -T "$instance" -- bash -lc "$*"
}

APT_LOCK_WAIT=${GUARDEN_LXC_APT_LOCK_WAIT:-600}
GOLDEN_APT_LOCK_WAIT=${GUARDEN_LXC_GOLDEN_APT_LOCK_WAIT:-2400}

# LXD says RUNNING before the guest agent answers.
_wait_ready() {
    local instance=$1 i
    for ((i = 0; i < 160; i++)); do
        if $LXC exec -T "$instance" -- true >/dev/null 2>&1; then
            return 0
        fi
        sleep 3
    done
    return 1
}

# LXD can leave a VM RUNNING whose agent never registers; only a power cycle brings it up.
_wait_ready_or_cycle() {
    local instance=$1
    if _wait_ready "$instance"; then
        return 0
    fi
    printf 'the guest agent of %s did not answer; power-cycling it\n' "$instance" >&2
    $LXC stop "$instance" --force >/dev/null 2>&1 || true
    sleep 3
    $LXC start "$instance" >/dev/null 2>&1 || true
    _wait_ready "$instance"
}

_boot_id() {
    vm_exec_t "$1" 'cat /proc/sys/kernel/random/boot_id' 2>/dev/null | tr -d '\r\n'
}

# cloud-init reports done while apt still holds its locks, so both are waited for.
# With `installing` set, the caller is about to install the package that provides fuser.
# `timeout` needs --foreground: `lxc exec` hangs in a process group of its own.
_wait_cloud_init() {
    local instance=$1
    local budget=${2:-$APT_LOCK_WAIT}
    local installing=${3:-0}
    timeout --foreground --signal=KILL "$budget" \
        $LXC exec -T "$instance" -- cloud-init status --wait >/dev/null 2>&1 || :
    if ! $LXC exec -T "$instance" -- sh -c 'command -v fuser' >/dev/null 2>&1; then
        if [ "$installing" = 1 ]; then
            printf 'note: %s has no fuser yet and is about to install its package list, so the lock measurement is deferred to the assertion after the install\n' \
                "$instance" >&2
            return 0
        fi
        printf 'error: fuser is not on %s, so the apt lock wait cannot run; ' \
            "$instance" >&2
        printf 'psmisc provides fuser and is in the harness package list in ' >&2
        printf 'packages/packages.toml, but this image does not have it; ' >&2
        printf 'an early `soil packages` would lose the lock race\n' >&2
        return 1
    fi
    local lockword missing
    lockword=$(timeout --foreground --signal=KILL 20 $LXC exec -T "$instance" -- sh -c '
        for f in /var/lib/dpkg/lock-frontend /var/lib/apt/lists/lock; do
            [ -e "$f" ] || printf "missing:%s\n" "$f"
        done
        printf ok') || lockword=''
    case "$lockword" in
        ok) ;;
        missing:*)
            missing=${lockword#missing:}
            missing=${missing%%$'\n'*}
            printf 'error: %s is missing %s, so no check of the wait can come free\n' \
                "$instance" "$missing" >&2
            return 1 ;;
    esac
    local started=$SECONDS answer='' holder='' elapsed
    while [ $((SECONDS - started)) -lt "$budget" ]; do
        answer=$(timeout --foreground --signal=KILL 20 $LXC exec -T "$instance" \
            -- sh -c "$APT_LOCK_GUEST" aptlock probe 2>/dev/null)
        case $answer in
            free) return 0 ;;
            held:*) holder=${answer#held:} ;;
        esac
        sleep 5
    done
    elapsed=$((SECONDS - started))
    local evidence
    evidence=$(timeout --foreground --signal=KILL 30 $LXC exec -T "$instance" \
        -- sh -c "$APT_LOCK_GUEST" aptlock evidence 2>/dev/null) || evidence=''
    if [ -n "$evidence" ]; then
        printf 'note: apt lock evidence on %s, waited %ss:\n' "$instance" "$elapsed" >&2
        printf '%s\n' "$evidence" >&2
    else
        printf 'note: no apt lock evidence could be captured from %s (the exec did not answer)\n' \
            "$instance" >&2
    fi
    if [ -n "$holder" ]; then
        printf 'error: %s still holds the apt lock after %ss (held by %s; last answer: %s); ' \
            "$instance" "$elapsed" "$holder" "${answer:-no answer from the exec}" >&2
        printf 'the evidence above is fuser -v, systemctl status and cloud-init.log; `soil packages` may exit 100 now\n' >&2
    else
        printf 'error: the apt locks on %s could not be shown free after %ss (last answer: %s); ' \
            "$instance" "$elapsed" "${answer:-no answer from the exec}" >&2
        printf 'the evidence above is what the wait could see; `soil packages` may exit 100 now\n' >&2
    fi
    return 1
}

_conversion_state() {
    $LXC exec -T "$1" -- cat /var/lib/guarden/soil/state 2>/dev/null | tr -d '\r\n'
}

# A machine that has not gone down yet still answers, so the boot id decides.
_reboot() {
    local instance=$1 old new i
    old=$(_boot_id "$instance")
    vm_exec_t "$instance" 'sudo systemctl reboot' >/dev/null 2>&1 || true
    for ((i = 0; i < 240; i++)); do
        sleep 3
        new=$(_boot_id "$instance")
        if [ -n "$new" ] && [ "$new" != "$old" ]; then
            _wait_ready "$instance"
            return $?
        fi
    done
    return 1
}

# The guest's copy is replaced, so a file deleted here does not survive there. The .venv stays
# behind: the machine runs against its own packages.
_push() {
    local instance=$1 src=$2 dst=$3
    case "$dst" in
        ""|/) die "_push: refusing to replace guest path '$dst'" ;;
    esac
    tar -C "$src" --exclude=./.venv --hard-dereference -cf - . | vm_exec_t "$instance" \
        "sudo mkdir -p '$dst' && sudo find '$dst' -mindepth 1 -maxdepth 1 ! -name .venv -exec rm -rf {} + && sudo tar -C '$dst' -xf - && sudo find '$dst' -exec chown root:root {} +"
}

# Every cut runs this document again, because a copy is a new instance to cloud-init.
_provisioned_user_data() {
    cat <<'PROVISIONED'
#cloud-config
#
# This image is already provisioned.
#
# The golden was built by `tests/lxc.sh provision`: its package set was read
# from `packages/packages.toml` and installed once, the root was converted to
# btrfs, and the machine was snapshotted. A cut from that snapshot re-runs this
# document, and it has nothing to install — no index refresh, no package
# transaction, no apt lock taken during boot.
#
# The one package list is `packages/packages.toml`.
final_message: "the golden image is already provisioned; cloud-init installed no package for this boot"
PROVISIONED
}

_ensure_pool() {
    if $LXC storage show "$POOL" >/dev/null 2>&1; then
        return 0
    fi
    mkdir -p "$POOL_SOURCE" || die "cannot create $POOL_SOURCE"
    $LXC storage create "$POOL" btrfs source="$POOL_SOURCE" >/dev/null \
        || die "cannot create the btrfs pool $POOL; a dir pool makes a restore take 101s"
}

_convert() {
    local instance=$1 rc attempt i
    _wait_ready "$instance" || die "$instance is not answering"
    if ! _push "$instance" "$REPO" "$VM_REPO"; then
        die "cannot place the checkout on $instance"
    fi
    for ((attempt = 1; attempt <= 6; attempt++)); do
        rc=0
        vm_exec_t "$instance" "cd $VM_REPO && PYTHONPATH=src python3 -m guarden.soil storage --apply" || rc=$?
        # 255 is the LXD agent not answering.
        if [ "$rc" = 255 ]; then
            printf '  storage: agent did not answer (attempt %d), settling\n' "$attempt"
            _wait_ready_or_cycle "$instance" || die "$instance stopped answering"
            sleep 10
            continue
        fi
        if vm_exec_t "$instance" 'test -e /var/lib/guarden/soil/reboot-required'; then
            printf '  storage: a reboot is required (attempt %d)\n' "$attempt"
            _reboot "$instance" || die "the machine did not come back after a conversion reboot"
            for ((i = 0; i < 20; i++)); do
                if vm_exec_t "$instance" "findmnt -no OPTIONS / 2>/dev/null | grep -Eq 'subvol=/@([,[:space:]]|$)'"; then
                    break
                fi
                if [ "$(_conversion_state "$instance")" = done ]; then
                    break
                fi
                sleep 3
            done
            continue
        fi
        if vm_exec_t "$instance" "cd $VM_REPO && PYTHONPATH=src python3 -m guarden.soil storage --check"; then
            printf '  storage: the conversion converged\n'
            return 0
        fi
        die "storage did not converge and no reboot is outstanding (apply exited $rc)"
    done
    die "storage did not converge in six stages (last apply exited $rc)"
}

_prove() {
    local instance=$1
    vm_exec_t "$instance" 'python3 -c "import yaml, jinja2"' \
        || die "$instance lacks python3-yaml or python3-jinja2"
    vm_exec_t "$instance" 'btrfs subvolume show / >/dev/null &&
        btrfs subvolume list / | grep -q "path @var" &&
        btrfs subvolume list / | grep -q "path @tmp"' \
        || die "$instance has no btrfs root with @, @var and @tmp; soil storage will never converge on it"
    vm_exec_t "$instance" 'btrfs subvolume create /var/lib/guarden/.probe >/dev/null 2>&1 &&
        btrfs subvolume delete /var/lib/guarden/.probe >/dev/null 2>&1' \
        || die "$instance cannot create a btrfs subvolume under /var/lib/guarden"
    vm_exec_t "$instance" 'getent passwd nobody >/dev/null' \
        || die "$instance has no real user database"
    vm_exec_t "$instance" 'command -v iptables >/dev/null && command -v snapper >/dev/null' \
        || die "$instance lacks iptables or snapper"
}

cmd_provision() {
    [ -n "$APT_LOCK_GUEST" ] \
        || die "$APT_LOCK_SH is unreadable; a cut cannot wait for apt's locks without it"
    [ -x "$PROBE_CUT" ] \
        || die "$PROBE_CUT is missing, so provision cannot verify the probe cut's storage"
    _ensure_pool

    if _exists "$GOLDEN"; then
        local pool
        pool=$(_pool_of "$GOLDEN")
        if [ "$pool" != "$POOL" ]; then
            printf 'replacing %s: it is on pool %s, not %s\n' "$GOLDEN" "$pool" "$POOL"
            $LXC stop "$GOLDEN" --force >/dev/null 2>&1 || true
            $LXC delete "$GOLDEN" --force >/dev/null 2>&1 \
                || die "cannot delete $GOLDEN; remove it by hand"
        elif _has_snapshot "$GOLDEN"; then
            return 0
        fi
    fi

    if ! _exists "$GOLDEN"; then
        $LXC init "$IMAGE" "$GOLDEN" --vm --storage "$POOL" >/dev/null \
            || die "cannot create $GOLDEN from $IMAGE on pool $POOL"
        $LXC config set "$GOLDEN" limits.cpu 4
        $LXC config set "$GOLDEN" limits.memory 8GiB
        $LXC config set "$GOLDEN" boot.autostart false
        $LXC config device override "$GOLDEN" root size=32GiB >/dev/null 2>&1 || true
        _provisioned_user_data | $LXC config set "$GOLDEN" cloud-init.user-data -
        _needs_build=1
    fi

    [ "$(_state "$GOLDEN")" = RUNNING ] || $LXC start "$GOLDEN" >/dev/null
    _wait_ready_or_cycle "$GOLDEN" || die "$GOLDEN did not become ready"

    _wait_cloud_init "$GOLDEN" "$GOLDEN_APT_LOCK_WAIT" 1 || die "cannot wait for cloud-init on $GOLDEN"

    if [ "${_needs_build:-0}" = 0 ] && [ "$(_conversion_state "$GOLDEN")" != done ]; then
        printf 'replacing %s: no snapshot and its conversion state is not done\n' "$GOLDEN"
        $LXC stop "$GOLDEN" --force >/dev/null 2>&1 || true
        # LXD releases a stopped VM's volume asynchronously, so the first delete can fail.
        local attempt deleted=0
        for ((attempt = 1; attempt <= 10; attempt++)); do
            if $LXC delete "$GOLDEN" --force >/dev/null 2>&1; then
                deleted=1
                break
            fi
            sleep 3
        done
        [ "$deleted" = 1 ] || die "cannot delete $GOLDEN; remove it by hand"
        cmd_provision
        return 0
    fi

    _push "$GOLDEN" "$REPO" "$VM_REPO" \
        || die "cannot place the checkout on $GOLDEN, so its package list cannot be read"
    local golden_packages
    golden_packages=$(vm_exec_t "$GOLDEN" "cd $VM_REPO && python3 tests/packagelist.py" \
        | tr '\n' ' ') \
        || die "cannot read the golden's package list from packages/packages.toml in $GOLDEN"
    [ -n "${golden_packages//[[:space:]]/}" ] \
        || die "tests/packagelist.py named no package for $GOLDEN; the one list is empty"

    local install_attempt install_rc=0 install_err=/tmp/guarden-golden-install.$$.err
    for ((install_attempt = 1; install_attempt <= 5; install_attempt++)); do
        install_rc=0
        vm_exec_t "$GOLDEN" "export DEBIAN_FRONTEND=noninteractive
            apt-get update -qq
            apt-get install -y -qq $golden_packages" \
            2>"$install_err" >/dev/null || install_rc=$?
        [ "$install_rc" = 0 ] && break
        printf '  packages: install attempt %d failed (rc %d)\n' \
            "$install_attempt" "$install_rc" >&2
        grep -q 'Could not get lock' "$install_err" 2>/dev/null || break
        _wait_cloud_init "$GOLDEN" "$GOLDEN_APT_LOCK_WAIT" 1 \
            || die "cannot wait for apt's locks on $GOLDEN"
    done
    [ "$install_rc" = 0 ] \
        || die "$GOLDEN could not install its package list; apt's locks are held or the mirror is unreachable"
    vm_exec_t "$GOLDEN" 'command -v snapper >/dev/null' \
        || die "$GOLDEN has no snapper, and the root conversion cannot configure one"
    vm_exec_t "$GOLDEN" 'command -v fuser >/dev/null' \
        || die "$GOLDEN has no fuser after installing its package list; psmisc is in the golden role and the apt-lock wait cannot run without it"

    vm_exec_t "$GOLDEN" 'getent group guarden >/dev/null || groupadd -r guarden
        mkdir -p /etc/guarden /var/lib/guarden
        systemctl enable --now snapperd >/dev/null 2>&1 || true' >/dev/null 2>&1 || true

    local swap_table='^[[:space:]]*(\[\[[[:space:]]*swap[[:space:]]*\]\]|\[[[:space:]]*swap[[:space:]]*\])[[:space:]]*(#.*)?$'
    vm_exec_t "$GOLDEN" "cat $VM_REPO/src/guarden/templates/guarden.toml > /etc/guarden/guarden.toml
        if ! grep -qE '$swap_table' /etc/guarden/guarden.toml; then
            printf '\n[swap]\nmax_gib = 1\n' >> /etc/guarden/guarden.toml
        fi
        chmod 0640 /etc/guarden/guarden.toml
        chown root:guarden /etc/guarden/guarden.toml" \
        || die "cannot write /etc/guarden/guarden.toml on $GOLDEN"

    vm_exec_t "$GOLDEN" 'export DEBIAN_FRONTEND=noninteractive
        apt-get install -y -qq cloud-guest-utils >/dev/null 2>&1 || true
        growpart /dev/sda 1 >/dev/null 2>&1 || true
        resize2fs /dev/sda1 >/dev/null 2>&1 || true
        partprobe /dev/sda 2>/dev/null || true' >/dev/null 2>&1 || true
    vm_exec_t "$GOLDEN" 'avail=$(df -Pk / | awk "NR==2 {print \$4}")
        [ "${avail:-0}" -ge 4194304 ] || {
            echo "only ${avail}KB free on /; refusing to convert" >&2; exit 1; }' \
        || die "$GOLDEN has less than 4GiB free on /; btrfs-convert needs headroom"

    printf 'converting the golden root to btrfs (this reboots it twice)...\n'
    _convert "$GOLDEN"
    _prove "$GOLDEN"

    _provisioned_user_data | $LXC config set "$GOLDEN" cloud-init.user-data - \
        || die "cannot set the provisioned user-data on $GOLDEN"

    if _has_snapshot "$GOLDEN"; then
        $LXC delete "$GOLDEN/$SNAPSHOT" >/dev/null 2>&1 || true
    fi
    # A forced stop loses what btrfs has not committed, and the snapshot would carry the older state.
    vm_exec_t "$GOLDEN" "sync" >/dev/null 2>&1 || true
    $LXC stop "$GOLDEN" --timeout 60 >/dev/null 2>&1 \
        || $LXC stop "$GOLDEN" --force >/dev/null 2>&1 || true
    $LXC snapshot "$GOLDEN" "$SNAPSHOT" >/dev/null \
        || die "cannot snapshot $GOLDEN"

    # The running golden reads its page cache; only a machine cut from the snapshot shows what was saved.
    "$PROBE_CUT" "$LXC" "$GOLDEN/$SNAPSHOT" "${GOLDEN}-probe" || exit 1

    printf 'provisioned %s on pool %s (snapshot %s)\n' "$GOLDEN" "$POOL" "$SNAPSHOT"
}

_reset() {
    if _exists "$RUNNER"; then
        $LXC stop "$RUNNER" --force >/dev/null 2>&1 || true
        $LXC delete "$RUNNER" --force >/dev/null 2>&1 || true
    fi
    if _has_snapshot "$GOLDEN"; then
        # LXD cannot raise the memory of a running VM, so it is set here.
        $LXC copy "$GOLDEN/$SNAPSHOT" "$RUNNER" -c limits.memory="$RUNNER_MEMORY" -c "$OWNER_KEY=$REPO_HASH" \
            >/dev/null 2>&1 || return 1
    else
        $LXC copy "$GOLDEN" "$RUNNER" -c "$OWNER_KEY=$REPO_HASH" >/dev/null || return 1
    fi
    $LXC config device set "$RUNNER" root size="$RUNNER_ROOT_SIZE" >/dev/null 2>&1 || return 1
    $LXC start "$RUNNER" >/dev/null || return 1
    _wait_ready_or_cycle "$RUNNER" || return 1
    vm_exec_t "$RUNNER" 'growpart /dev/sda 1 >/dev/null 2>&1 || true; btrfs filesystem resize max / >/dev/null 2>&1 || true'
    _wait_cloud_init "$RUNNER" || return 1
    _push "$RUNNER" "$REPO" "$VM_REPO"
}

_arm_teardown() {
    trap '_teardown_runner' EXIT INT TERM
}

cmd_shell() {
    _arm_teardown
    cmd_provision || exit 1
    _reset || die "cannot cut a clean $RUNNER"
    $LXC exec "$RUNNER" --cwd / -- bash
}

cmd_cut() {
    local name=${1:-}
    [ -n "$name" ] || die "cut needs a unique runner instance name"
    case "$name" in
        *[!A-Za-z0-9-]*|'') die "invalid runner instance name: $name" ;;
    esac
    if _exists "$name"; then
        die "$name already exists; remove it or choose another name"
    fi
    RUNNER="$name"
    cmd_provision || exit 1
    _reset || die "cannot cut a clean $RUNNER"
    printf '%s\n' "$RUNNER"
}

cmd_remove() {
    local name=${1:-}
    [ -n "$name" ] || die "remove needs a runner instance name"
    case "$name" in
        *[!A-Za-z0-9-]*|'') die "invalid runner instance name: $name" ;;
    esac
    $LXC list >/dev/null 2>&1 || die "cannot reach LXD to remove $name"
    if _exists "$name"; then
        [ "$($LXC config get "$name" "$OWNER_KEY" 2>/dev/null)" = "$REPO_HASH" ] \
            || die "$name was not cut by the checkout $REPO; it stays"
        _teardown_named "$name"
    fi
    if _exists "$name"; then
        printf 'error: %s still exists after remove\n' "$name" >&2
        exit 1
    fi
    printf 'removed %s\n' "$name"
}

_teardown_named() {
    local name=$1 err
    if _exists "$name"; then
        err=$($LXC stop "$name" --force 2>&1 >/dev/null) || true
        [ -n "$err" ] && printf 'warning: stop %s: %s\n' "$name" "$err" >&2
        $LXC config set "$name" security.protection.delete false >/dev/null 2>&1 || true
        err=$($LXC delete "$name" --force 2>&1 >/dev/null) || true
        [ -n "$err" ] && printf 'error: delete %s: %s\n' "$name" "$err" >&2
    fi
}

_teardown_runner() {
    _teardown_named "$RUNNER"
}

cmd_clean() {
    local stale
    _teardown_runner
    while IFS= read -r stale; do
        [ -n "$stale" ] || continue
        _teardown_named "$stale"
    done < <($LXC list -f csv -c n 2>/dev/null | grep -E '^guarden-run(-|$)' || true)
    if _exists "$GOLDEN"; then
        $LXC stop "$GOLDEN" --force >/dev/null 2>&1 || true
        $LXC delete "$GOLDEN" --force >/dev/null 2>&1 \
            && printf 'deleted %s\n' "$GOLDEN"
    fi
    if $LXC storage show "$POOL" >/dev/null 2>&1; then
        $LXC storage delete "$POOL" >/dev/null 2>&1 \
            && printf 'deleted pool %s (%s)\n' "$POOL" "$POOL_SOURCE"
    fi
    printf 'clean. still present, not mine:\n'
    $LXC list 2>&1 | tail -n +2
}

cmd_destroy() {
    _teardown_runner
    if _exists "$GOLDEN"; then
        $LXC stop "$GOLDEN" --force >/dev/null 2>&1 || true
        $LXC delete "$GOLDEN" --force >/dev/null 2>&1 || true
    fi
    printf 'destroyed %s and %s\n' "$GOLDEN" "$RUNNER"
}

case "${1:-}" in
    provision) shift; cmd_provision "$@" ;;
    shell) shift; cmd_shell "$@" ;;
    cut) shift; cmd_cut "$@" ;;
    remove) shift; cmd_remove "$@" ;;
    destroy) shift; cmd_destroy "$@" ;;
    clean) shift; cmd_clean "$@" ;;
    *)
        printf 'usage: %s {provision|shell|cut <name>|remove <name>|destroy|clean}\n' \
            "$0" >&2
        exit 2
        ;;
esac
