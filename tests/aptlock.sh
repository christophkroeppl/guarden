#!/bin/sh
# The guest half of the apt-lock wait in tests/lxc.sh, which ships these bytes with `sh -c`.
#
#   probe      free | held:<who>(<pid>),... | unmeasured
#   evidence   what holds the locks, the state of the units that use apt, and cloud-init's log

set -u

locks="/var/lib/dpkg/lock-frontend /var/lib/apt/lists/lock"

# fuser exits 1 both for "nobody" and for a fatal error; only its stderr tells them apart.
probe() {
    err=$(fuser $locks 2>&1 >/dev/null)
    rc=$?
    case $rc in
        0)
            who=''
            for pid in $(fuser $locks 2>/dev/null); do
                comm=$(cat "/proc/$pid/comm" 2>/dev/null) || comm='?'
                who="${who:+$who,}$comm($pid)"
            done
            printf 'held:%s' "$who"
            ;;
        1)
            if [ -n "$err" ]; then
                printf 'unmeasured'
            else
                printf 'free'
            fi
            ;;
        *)
            printf 'unmeasured'
            ;;
    esac
}

# The cloud-init units have other names in each Ubuntu release, so systemd is asked for them.
evidence() {
    printf 'fuser -v %s\n' "$locks"
    holders=$(fuser -v $locks 2>&1)
    if [ -n "$holders" ]; then
        printf '%s\n' "$holders"
    else
        printf 'held by: nobody\n'
    fi
    cloud=$(systemctl list-unit-files --no-legend --plain 'cloud-init*.service' 2>/dev/null \
        | awk '{print $1}' | tr '\n' ' ')
    cloud=${cloud% }
    units="${cloud:+$cloud }apt-daily.service unattended-upgrades.service"
    printf 'systemctl status %s\n' "$units"
    systemctl status --no-pager $units 2>&1
    printf 'tail -n 40 /var/log/cloud-init.log\n'
    if [ -r /var/log/cloud-init.log ]; then
        tail -n 40 /var/log/cloud-init.log
    else
        printf 'absent\n'
    fi
    return 0
}

case ${1:-} in
    probe) probe ;;
    evidence) evidence ;;
    *)
        printf 'usage: aptlock {probe|evidence}\n' >&2
        exit 2
        ;;
esac
