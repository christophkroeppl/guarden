#!/usr/bin/env bash
# usage: probecut.sh <lxc> <instance>/<snapshot> <probe>
# Cuts <probe> from a new golden snapshot and waits until its storage is the converted one.
# The probe is deleted on success and left running for a look on failure.
set -uo pipefail

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

[ "$#" -eq 3 ] || { printf 'usage: %s <lxc> <instance>/<snapshot> <probe>\n' "${0##*/}" >&2; exit 2; }
lxc=$1 source=$2 probe=$3
budget=${GUARDEN_LXC_PROBE_WAIT:-180}

here=$(dirname "$(readlink -f "$0")")
[ -r "$here/probestate.sh" ] \
    || die "$here/probestate.sh is missing, so there is no condition to wait on"
state_script=$(<"$here/probestate.sh")

"$lxc" delete "$probe" --force >/dev/null 2>&1 || true
"$lxc" copy "$source" "$probe" >/dev/null 2>&1 || die "cannot cut a probe from $source"
"$lxc" start "$probe" >/dev/null 2>&1 || die "the probe cut did not start"

evidence=''
SECONDS=0
while :; do
    # `lxc exec` can hang on a dead agent, and `timeout` breaks its session without --foreground.
    rc=0
    answer=$(timeout --foreground --signal=KILL 20 "$lxc" exec -T "$probe" \
        -- sh -c "$state_script" 2>/dev/null) || rc=$?
    # The exit code of a failed `lxc exec` looks like the script's, so the line decides.
    case $answer in
        state=*)
            [ "$rc" -ne 0 ] || break
            [ "$answer" = "$evidence" ] \
                || printf '  storage: the probe answered %s (%ss of %ss)\n' "$answer" "$SECONDS" "$budget"
            evidence=$answer
            ;;
    esac
    if [ "$SECONDS" -ge "$budget" ]; then
        [ -n "$evidence" ] \
            || die "the probe cut did not come up, so its storage state was never read (waited ${SECONDS}s on $source)"
        die "a cut from $source does not carry the converged storage state after ${SECONDS}s (last answer: $evidence)"
    fi
    sleep 3
done

"$lxc" delete "$probe" --force >/dev/null 2>&1 || true
printf '  the probe cut carries the converged state\n'
