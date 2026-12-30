#!/bin/sh
# Asked in the guest by tests/probecut.sh: is the storage conversion complete?
# One line is always printed, and exit 0 means all three conditions hold.

state_file=/var/lib/guarden/soil/state
marker_file=/var/lib/guarden/soil/reboot-required

state=none
if [ -r "$state_file" ]; then
    recorded=$(cat "$state_file" 2>/dev/null) || recorded=''
    [ -z "$recorded" ] || state=$recorded
fi

marker=present
[ -e "$marker_file" ] || marker=absent

if snapper -c root get-config >/dev/null 2>&1; then
    snapper=ok
else
    snapper=rc=$?
fi

printf 'state=%s marker=%s snapper=%s\n' "$state" "$marker" "$snapper"

[ "$state" = done ] && [ "$marker" = absent ] && [ "$snapper" = ok ]
