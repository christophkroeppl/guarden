#!/usr/bin/env bash
# tests/lxc.sh — the real-host harness. A throwaway LXD **VM**, cut from a
# golden snapshot, with the real tools and nothing standing in for them.
#
# Why this exists: fixtures/bin stood in for the host — every fake was a claim
# about what guarden would do on a machine that has the real tool.
# Here the machine has it — real useradd with real /etc/subuid arithmetic, real
# iptables, real btrfs subvolumes, real snapper, real systemd — so the assertion
# is about guarden and not about a stand-in for guarden's environment.
#
# The mechanics come from the retired `next` branch, which had a working LXD
# harness: a golden instance provisioned by cloud-init, readiness proven by
# `lxc exec <n> -- true` rather than by reading instance state, the exit-75
# "reboot required" contract for the btrfs conversion, and a boot-id poll
# because the LXD agent is absent for the whole of an initramfs conversion.
#
# Three things this file exists to get right, each of them learned the hard way:
#
#   * `lxc exec` runs with **-T**. Without it LXD allocates a PTY, stdin is a
#     tty, and `weedr service purge` — which refuses when stdin is not a
#     terminal — stops refusing and deletes real volumes.
#   * The storage pool is **btrfs**, not `dir`. On `dir` a snapshot copies the
#     whole disk and a restore measured 101 s, which is ~44 minutes for one
#     restore per test file. On btrfs a snapshot is a subvolume and the same
#     restore is seconds.
#   * The golden is **converted to btrfs before it is snapshotted**, because the
#     conversion is an offline, reboot-crossing operation and the harness drives
#     it the way an operator does — `soil storage` asks for each reboot. A cut
#     therefore arrives with the storage phase already converged, which is why a
#     suite whose subject is storage must stage its own unconverged state rather
#     than assert the golden's build history.
#
# Usage:
#   tests/lxc.sh provision   build the golden, convert it to btrfs, snapshot it
#   tests/lxc.sh run [pat] [opts]   run the suites, honouring what each says
#   tests/lxc.sh shell       a fresh VM you can poke at
#   tests/lxc.sh destroy     remove the golden
#
# run's options:
#   --fresh    cut a machine per file whatever any suite asks. The default was
#              this and it is the answer `--fresh` still gives; `just test-fresh`
#              is the recipe that says it out loud.
#   --shared   cut one machine for the whole run, ignoring every declaration.
#   --reverse  run the selected suites in the opposite order.
#   --no-cache run every selected suite and record the result. A release gate
#              uses this, because an inherited green is not an observed one.
#
# `--reverse` exists because sharing is a claim and a claim needs proving: the
# suites that share a machine are run in one order and then in the other, and
# both runs have to be green. It is the second half of that and nothing else.
#
# Everything else in a run is cached by default (ticket 210). A suite's result
# is a function of the golden it was cut from and the tree it read, so an
# unchanged suite is **inherited** and says so on its own line. The line does not
# read as a pass: `inherit t30-create.sh (green from the cache; not observed this
# run)`. A cache that could be read as a verification would be worse than none.
#
# lxc is the LXD snap. It is not on PATH for a non-interactive shell, so it is
# resolved by absolute path rather than hoped for.

set -uo pipefail

LXC=${GUARDEN_LXC:-/snap/bin/lxc}
GOLDEN=${GUARDEN_LXC_GOLDEN:-guarden-golden}
REPO=${GUARDEN_LXC_REPO:-$(dirname "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")")}
REPO_HASH=$(printf %s "$(readlink -f "$REPO")" | sha256sum | cut -c1-8)
RUNNER=${GUARDEN_LXC_RUNNER:-guarden-run-$(basename "$REPO" | tr -cd 'A-Za-z0-9' | cut -c1-30)-$REPO_HASH-$$}
RUNNER_ROOT_SIZE=${GUARDEN_LXC_RUNNER_ROOT_SIZE:-20GiB}
RUNNER_MEMORY=${GUARDEN_LXC_RUNNER_MEMORY:-6GiB}
SNAPSHOT=${GUARDEN_LXC_SNAPSHOT:-base}
IMAGE=${GUARDEN_LXC_IMAGE:-ubuntu:26.04}
POOL=${GUARDEN_LXC_POOL:-guarden-btrfs}
POOL_SOURCE=${GUARDEN_LXC_POOL_SOURCE:-/media/data/guarden-lxd}
VM_REPO=${GUARDEN_LXC_VM_REPO:-/home/ubuntu/guarden}
CACHE_TOOL=${GUARDEN_LXC_CACHE_TOOL:-$REPO/tests/suitecache.py}

# **The run's own state, and the ledger inside it** (ticket 328). The ledger used
# to be `$(mktemp -d)/ledger`, which resolves under `TMPDIR` — and on the
# 2026-10-21 gate the host pruned that directory out from under a live run, so
# every append failed and the run reached its summary holding a record nobody
# could read. Not under `TMPDIR`, then; and not in `$REPO` either, because
# `_push` copies the checkout into every cut and a file the run is writing must
# not travel with it. It is the suite cache's sibling — both are the harness's
# own bookkeeping, outside the checkout and outside anything a distribution
# cleans — created by the run that needs it, so a fresh clone needs nothing.
# `$RUNNER` is in the path because three parallel streams is the supported shape,
# and one shared ledger would have them tallying each other's suites.
RUN_STATE=${GUARDEN_LXC_RUN_STATE:-${XDG_CACHE_HOME:-$HOME/.cache}/guarden/lxc-runs}

# The guest half of the apt-lock wait (ticket 271), read once at load. These
# bytes travel with the exec because `_wait_cloud_init` runs *before* the
# checkout is pushed into the cut, and `tests/t370-apt-lock-wait.sh` runs this
# same file in the machine — so what a suite asserts about the measurement is
# what a cut runs, not a copy of it. An absent file is caught before a machine
# is cut, the way a missing failure_messages.sh is caught before a run starts.
APT_LOCK_SH=$REPO/tests/aptlock.sh
APT_LOCK_GUEST=''
[ -r "$APT_LOCK_SH" ] && APT_LOCK_GUEST=$(<"$APT_LOCK_SH")

# The host half of the probe cut's storage check (ticket 352), named here for the
# reason `tests/aptlock.sh` is: a checkout without it is refused before a machine
# is cut, and not after a conversion has already spent forty-five minutes. The
# wait itself, and why it is a wait, are in that file's header.
PROBE_CUT=$REPO/tests/probecut.sh

# **Every suite in the selection runs in a cut machine, and there is no list
# that can skip one**. A suite whose subject a machine cannot see
# fails there rather than vanishing from a run: the host-only allowlist this
# used to carry made an unrun check read as a green one, and a check that
# cannot fail is not a check. A claim about the checkout is a unit test under
# `tests/test_*.py`, selected by `just unit` and never by this runner.

# A suite says whether it needs a machine of its own, in the suite itself:
#
#     # machine: shared
#     # machine: fresh
#
# The declaration is in the file rather than in a list here for the reason the
# ticket gives — it travels with the suite, and a suite that forgets it is the
# safe answer rather than a silent inheritor of another suite's system users.
#
# **An absent declaration is `fresh`, and that is the whole of the safety
# argument.** `sed -n 's/^# machine: //p'` reads one line, the value is checked
# against the two words, and anything else is refused by name rather than
# treated as a near miss. A typo that read as "share" would put a suite that
# writes real `/etc/guarden`, real users and real btrfs subvolumes on a machine
# another suite already changed, and the run would be green about a host nobody
# set up.
#
# `sed -n` with one substitution rather than `grep` because the first match is
# the answer: a second declaration in the same suite is a contradiction rather
# than a refinement, and reading the last one would let a file carry both
# answers and depend on which line came last.
_declaration_of() {
    sed -n 's/^# machine: //p' "$1" | head -n 1
}

_shares_machine() {
    local path=$1 declared
    declared=$(_declaration_of "$path")
    case "$declared" in
        '') return 1 ;;
        fresh) return 1 ;;
        shared) return 0 ;;
        *)
            die "${path##*/} declares '# machine: $declared'; it is 'fresh' or 'shared', and a suite that says neither gets a machine of its own"
            ;;
    esac
}

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

# **A run's ledger is its only record of what it did, so an append that fails is
# the end of the run** (ticket 328). The alternative was measured on 2026-10-21:
# the ledger's directory was pruned mid-run, every write failed, the per-suite
# lines still printed, and the run exited 0 on a counter in memory while its
# summary could not be computed at all. Stopping at the write that failed puts
# the diagnostic where the damage is, instead of at the end of a long run whose
# record stopped being its own hours earlier.
_ledger_lost() {
    die "the run's ledger $1 could not be written, so the run cannot name what it did: $2"
}

[ -x "$LXC" ] || die "$LXC not found; the LXD snap is not installed at that path"

# **The failure lines are a function in their own file, and this is its only
# caller in the runner.** A suite cannot drive this script — it runs inside
# the machine, where `lxc` does not exist — so the part of the runner whose
# whole value is its text is kept where `tests/t10-failure-messages.sh` can
# assert it: name, code and the guest's status word in, one diagnostic out.
# The path goes through `$REPO` — resolved by `readlink -f` above — because
# `$0` under a symlinked or PATH invocation points at the link, the `.` fails,
# and with no `set -e` every failure line then degrades to a command-not-found
# while the run looks normal: the silent diagnostic loss this file exists to
# remove. The hard stop for a missing file lives in `cmd_run`, not at this
# line: the cleanup verbs (`clean`, `destroy`, `shell`) must stay reachable in
# the one situation where the diagnostic file is absent — a broken checkout
# must not keep its 8 GiB machine because the thing that names failures is
# missing.
[ -r "$REPO/tests/failure_messages.sh" ] && . "$REPO/tests/failure_messages.sh"
[ -r "$REPO/tests/run_plan.sh" ] && . "$REPO/tests/run_plan.sh"

# `lxc list -c s` prints the whole table, not the state, so the comparison
# against RUNNING never matched and every provision tried to start a machine
# that was already up. `-f csv` gives the bare value.
_state() { $LXC list "$1" -f csv -c s 2>/dev/null; }
_exists() { $LXC info "$1" >/dev/null 2>&1; }

# `lxc config get <instance> root.pool` answers with an empty string and exit 0
# on this LXD, so reading the pool that way reported every machine as being on
# no pool at all — which sent provision down the rebuild path every run. The
# value is in `config show`, under the root device.
_pool_of() {
    $LXC config show "$1" 2>/dev/null \
        | sed -n '/^  root:/,/^[a-z]/p' \
        | awk '/^[[:space:]]+pool:/ {print $2; exit}'
}

# This LXD build has no `lxc snapshot list`: `lxc snapshot` only creates, and
# `lxc snapshot list foo` parses "list" as an instance name. Snapshots are read
# out of `lxc info` and deleted as `<instance>/<snapshot>`.
_has_snapshot() {
    # `grep -q` exits at the first match and leaves `sed` with SIGPIPE, which
    # `set -o pipefail` then reports as the pipeline failing — so a snapshot that
    # demonstrably exists reads as absent, and every run rebuilt the golden for
    # ten minutes. Capture first, then match with a here-string: there is no
    # producer left to signal.
    #
    # **An unreadable listing answers "no snapshot".** That direction is
    # deliberate: the caller rebuilds the golden, which costs ten minutes and is
    # correct, where claiming a snapshot that could not be read would hand a
    # suite a machine cut from a state nobody verified. A death by signal in the
    # capture is the same case — it returns 1 below.
    local listing
    listing=$($LXC info "$1" 2>/dev/null | sed -n '/^Snapshots:/,$p') || return 1
    grep -qE "^\| +$SNAPSHOT +" <<<"$listing"
}

# The golden's identity, and the only half of the cache key the harness does not
# choose itself (ticket 210). Everything here is asked of LXD and hashed as read:
# which instance, which pool, which snapshot, and when LXD says that snapshot was
# created.
#
# **The creation time is the field that makes a rebuild visible**, and it has to
# come from LXD rather than from this file. A golden identified by what the
# harness put in it — the image, the user-data, the conversion state — is
# identical before and after a rebuild, because those inputs are identical, so
# every cached result would answer from a machine that no longer exists.
# `lxc info` reports each snapshot with its own creation time, and re-snapshotting
# a rebuilt golden gives a new one.
#
# The timestamp is found by its **shape** on the snapshot's own row rather than by
# its column. LXD's table carries a description column whose width follows the
# text in it, so a fixed field number reads a different column on a golden that
# happened to take a description, and reads the ETag on one that did not — either
# of which is an identity that changes for no reason. A row's first timestamp is
# the snapshot's creation, and there is nothing else on the row that has one.
#
# `--no-cache` is *not* an answer to an unreadable identity: it runs everything
# and inherits nothing, which is the honest response to a golden that may have
# been rebuilt and the only answer available without rebuilding it by hand.
_snapshot_created() {
    $LXC info "$1" 2>/dev/null | awk -v want="$SNAPSHOT" '{
        n = split($0, cell, "|")
        for (i = 1; i <= n; i++) {
            key = cell[i]
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", key)
            if (key != want) continue
            for (j = i + 1; j <= n; j++) {
                value = cell[j]
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
                if (value ~ /^[0-9]{4}[-/][0-9]{2}[-/][0-9]{2} [0-9]{2}:[0-9]{2}/) {
                    print value
                    exit
                }
            }
        }
    }'
}
_golden_identity() {
    printf 'instance=%s\n' "$GOLDEN"
    printf 'pool=%s\n' "$(_pool_of "$GOLDEN")"
    printf 'snapshot=%s\n' "$SNAPSHOT"
    printf 'created=%s\n' "$(_snapshot_created "$GOLDEN")"
}

# _golden_digest: the identity, hashed. Empty output means the identity could not
# be read, and a run with no golden identity inherits nothing and says so —
# a cache keyed on nothing answers for a machine it cannot name.
_golden_digest() {
    printf '%s\n' "$(_golden_identity)" | python3 "$CACHE_TOOL" golden 2>/dev/null
}

vm_exec_t() {
    local instance=$1
    shift
    # stdin is inherited, and that is deliberate: `_push` pipes a tarball through
    # this helper, and a `</dev/null` here would hand the guest an empty archive.
    # The suite exec closes its own stdin at its own call site, which is the only
    # place a suite's stdin is a question rather than an input.
    $LXC exec -T "$instance" -- bash -lc "$*"
}

# A suite gets a wall clock. The VM is a real machine and a real tool can wedge,
# and a run that wedges reports nothing at all: the guest process is gone, the
# harness is waiting on `lxc exec`, and no line is ever printed. That is the one
# failure mode with no diagnostic, and this is the diagnostic.
# `GUARDEN_LXC_SUITE_TIMEOUT` is in seconds. Eight minutes, and the number is
# measured rather than preferred: the preamble every machine suite runs
# (`stage_podlet_release`, `soil packages --apply`, `soil install --apply`) is
# network-bound — the family's package index refresh and the pinned podlet
# fetch — and two back-to-back `--no-cache` runs of t250-verb-split.sh on this
# host measured that same preamble at 71 s and at 167 s. At the 180 s this used
# to be, the second run left the suite 13 s for its own work and `timeout` killed
# it with 124 before its first assertion — a false failure of a suite that had
# done nothing wrong, which is the opposite of what this clock is for. 480 s is
# the wall the reviewer's own measurement needed to pass the same suite, it still
# costs a genuinely wedged suite eight minutes rather than ten, and
# `GUARDEN_LXC_SUITE_TIMEOUT` still overrides it for a run that wants tighter.
SUITE_TIMEOUT=${GUARDEN_LXC_SUITE_TIMEOUT:-480}

# Two more wall clocks, both on the way to handing a machine to a suite
# (ticket 271).
#
# `APT_LOCK_WAIT` is how long a cut waits for apt's locks to come free, in
# seconds. It replaces a count of 60 checks — each of which could spend 20s in
# `lxc exec` before its 5s sleep, so the budget was somewhere between 300s and
# 25 minutes and the failure message had to say "at least 300s" because it did
# not know. 600s is twice what the three occurrences of 2026-10-13 burned; each
# one expired while a transient holder was still working (every suite skipped
# for one was green on a later re-run and green in the other pass), and this
# repository has already widened a bound against the same kind of holder —
# `apt_waits` in tests/lib.sh went from 12s to 60s when a boot-time
# `unattended-upgrades` proved it walks a whole machine's package set. No bound
# wins against every holder, so the budget is the guard and the evidence the
# failure prints is the answer when it does not.
APT_LOCK_WAIT=${GUARDEN_LXC_APT_LOCK_WAIT:-600}
# **And the budget has to be long enough for the machine's own boot.** Measured
# 2026-10-21: on a FRESH golden, cloud-init's `packages:` install was twenty-four
# packages -- podman, dracut-core, fail2ban, ferm among them -- and it was still
# running at 40s of its own clock, past the point where the harness's own
# `apt-get install` had already given up and collided with it on `lock-frontend`.
#
# **Since ticket 200 no document installs anything, on a golden or on a cut**:
# `cmd_provision` installs the golden's set after this wait, so the long budget
# guards a boot that does not finish, not an install.
#
# The value is overridable, because a bound is a policy and the operator may
# have a reason for a different one.
GOLDEN_APT_LOCK_WAIT=${GUARDEN_LXC_GOLDEN_APT_LOCK_WAIT:-2400}

# Ready means the agent answers, not that the state says RUNNING.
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

# **A VM that is RUNNING but whose guest agent never registered is WEDGED, not
# slow.** Measured 2026-10-21: a freshly provisioned golden answered
# "Context ID not set in volatile.vsock_id" for 40+ minutes and LXD's journal
# repeated "Could not get VM state from agent" every few seconds. The guest had
# never actually booted -- LXD's power state said RUNNING while the guest sat
# at the firmware prompt. A `lxc stop` + `lxc start` cycle brought the agent
# up in 20 seconds, and the same image, launched as a bare probe with no
# cloud-init and no conversion, had a working agent in 30 seconds. So the
# image was fine and the machine was wedged.
#
# **The symptom is silent and the cost is the whole fleet.** LXD reports the
# instance as RUNNING, so anything that checks the state sees "up" -- and the
# suites that cut from it inherit a machine with no agent and no packages.
# `_wait_ready`'s 8-minute budget is then spent on a machine that will never
# answer, and the failure surfaces much later as "the golden never finished
# installing python3-yaml".
#
# **So the wait power-cycles before it gives up.** One cycle, after the first
# budget is spent, is enough to tell "slow" from "wedged": a slow machine
# answers within the budget, and a wedged one answers right after a cycle.
# The cycle is a power operation on the runner's own machine, so it is safe.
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

# cloud-init reports done, and it is the only thing that knows when apt is no
# longer holding the dpkg lock.
_wait_cloud_init() {
    local instance=$1
    # **The budget is the caller's, because the two callers need different
    # ones.** A cut's document installs nothing (ticket 200) so its wait is short;
    # a golden's first boot is a real boot, and its budget is the long one.
    local budget=${2:-$APT_LOCK_WAIT}
    # **`installing` is set only by `cmd_provision`, and it exists because the
    # guard below cannot be its premise** (ticket 309). Provisioning calls this
    # wait BEFORE it installs the golden's package list, and `psmisc` — which is
    # what provides `fuser` — is in that list. So on an image without psmisc the
    # guard fired, the install that would have provided it never ran, and
    # provision died naming the very package it was about to install.
    local installing=${3:-0}
    # **Wait on apt's locks as well as on cloud-init, and this is the whole fix.**
    # `cloud-init status --wait` returns as soon as cloud-init reports done, but
    # cloud-init's own `package_update` can still be holding
    # `/var/lib/apt/lists/lock` at that moment. Measured on a cut machine before
    # ticket 200 — when a cut still re-ran the build document — the lists lock
    # was held from 12.5s of uptime to 23.5s, and `_wait_ready` has already
    # returned by 12s, so a suite that called `soil packages --apply` in its
    # first seconds lost the race: `apt-get` exits 100 with `Could not get lock`.
    #
    # **A cut's document installs nothing now, and the wait stays anyway.** It is
    # the runner's only answer to "may this machine be handed to a suite", and the
    # distribution's own `unattended-upgrades` and `apt-daily` are timer-driven on
    # this image and were measured holding apt's locks.
    #
    # **What was observed is a `FAIL` with no `error:` line under it**, which is
    # how t20-podlet and t90-projects failed in a full gate while passing alone.
    # An earlier version of this comment said "nothing on stderr", and that is a
    # stronger claim than the evidence: `hosttool.run` uses `capture_output=True`
    # and `run_or_die` re-reports the first line as `error: apt-get ...`, so an
    # apt-lock failure should print. The mechanism above is measured; the silence
    # is not fully explained by it, and that gap is recorded rather than papered
    # over.
    #
    # Both locks are asked about, and the lists one first: `package_update` holds
    # the lists lock on its own and the `packages:` install holds `lock-frontend`
    # afterwards, and the lock that lost the race was the lists one.
    # The cloud-init wait is kept because it is the honest signal when it works,
    # and its result is deliberately not used to skip the lock wait: `status
    # --wait` can return before `package_update` has released the lists lock,
    # which is the race this function exists to close. It is bounded by the
    # caller's `budget` because `status --wait` has no end of its own; the lock
    # wait below is what decides readiness, so past the bound the only thing
    # lost is that signal.
    timeout --foreground --signal=KILL "$budget" \
        $LXC exec -T "$instance" -- cloud-init status --wait >/dev/null 2>&1 || :
    # **`fuser` may be absent, and its absence would make this a silent no-op.**
    # It comes from `psmisc`, which the package list's harness role and this
    # file's cut list both install — it was present on the golden only
    # because `ubuntu-standard` pulls it in (measured: `apt-cache rdepends
    # --installed psmisc` lists ubuntu-standard; `procps` only Recommends
    # it), and a minimal image that drops that metapackage would lose it,
    # and the wait below would then spend its whole budget answering
    # `unmeasured` before failing: a slow failure where an immediate, named
    # one is what a host this broken deserves. That is why the check exists,
    # and why it is checked rather than assumed.
    #
    # **`sh -c` is load-bearing.** `command -v` is a shell BUILTIN, not a binary,
    # so `lxc exec … -- command -v fuser` tries to exec a file called `command`
    # and fails with `Error: Command not found` — which this guard then read as
    # "fuser is absent" and returned early on EVERY machine. Measured: it fired
    # 52 times in one gate and disabled the very wait it was added to protect.
    # Running it through `sh -c` is what makes the builtin resolve.
    # **The wait's own outcome is reported, and the loop's timeout is a failure.**
    # `return 0` on every path means a caller under `set -euo pipefail` cannot
    # tell "waited and the locks came free" from "waited 300s and gave up", from
    # "`lxc exec` was dead", or from "fuser was never there". The first is the
    # purpose of this function and the other three are all the same thing: no
    # wait happened and the race is wide open. Adversarial review named this the
    # strongest remaining defect, so every path that did not wait now says so
    # with its exit status rather than only on stderr.
    # **`fuser` absent is exit 1, not a warning-and-continue.** An earlier version
    # of this returned 0 after printing a warning, and adversarial review caught
    # that it contradicted its own commit message: "a warning rather than a
    # silent success" is false, because the exit code IS the contract and 0 says
    # the wait succeeded. A caller cannot see stderr and a code at once. Every
    # path that did not wait must say so with its status, or the caller proceeds
    # into the race believing it is protected.
    if ! $LXC exec -T "$instance" -- sh -c 'command -v fuser' >/dev/null 2>&1; then
        # **Provisioning is the one caller whose guard is inverted, and it says so
        # explicitly** (ticket 309). The wait above has already done its job:
        # cloud-init answered. What is skipped here is the LOCK MEASUREMENT, which
        # needs `fuser` — and `cmd_provision` installs that from the one list
        # moments later, retries a held lock five times, and asserts `fuser` after
        # the install. So this path is not "no wait happened"; it is "the wait that
        # could happen did, and the one that cannot is the next step's job".
        #
        # Measured 2026-10-22: `ubuntu:26.04` ships psmisc, so the failure this
        # prevents needed a slimmer image to appear — and a full gate cannot see it
        # in either direction, because a gate cuts from a golden that already has
        # the package. That is why this is asserted here rather than left to the
        # gate: the gate is structurally blind to the provisioning path.
        if [ "$installing" = 1 ]; then
            printf 'note: %s has no fuser yet and is about to install its package list, so the lock measurement is deferred to the assertion after the install\n' \
                "$instance" >&2
            return 0
        fi
        printf 'error: fuser is not on %s, so the apt lock wait cannot run; ' \
            "$instance" >&2
        printf 'psmisc provides fuser and is in the harness package list in ' >&2
        printf 'packages/packages.toml, but this image does not have it; ' >&2
        printf 'a suite that calls `soil packages` early will lose the ' >&2
        printf 'lock race\n' >&2
        return 1
    fi
    # **The lock files themselves are checked for the same reason `fuser` is,
    # and the check answers in a word for the same reason too.** A missing
    # file is the second measured fatal cause (`Specified filename … does not
    # exist.`) and the loop reads it as `unmeasured`: correct, and slow. But
    # a bare `lxc exec` status cannot carry the answer — a transport blip
    # exits 1 as well, and reading that as "missing" would fail a cut with a
    # wrong cause, which is worse than the slow honest path. The guest prints
    # which of the files is absent; no word at all means the exec could not be
    # reached, and the loop below then measures it honestly instead.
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
    # **The guest answers one word, because every exit code the local side can
    # read is ambiguous.** Measured: `fuser` exits 1 both for "none of the
    # specified files is accessed" (empty stderr) and for a fatal error that
    # measured nothing — `Specified filename … does not exist.` and `Cannot
    # stat …: Permission denied` say so on stderr and exit 1 — and an `lxc
    # exec` that cannot reach the instance exits 1 as well. The man page says
    # it outright: non-zero covers "none accessed **or a fatal error**". So
    # the guest decides — `free`, `held:<who>(<pid>),…` or `unmeasured` — and a
    # transport failure produces no word at all, which is a fourth way of not
    # having measured and is treated as such. The held word now carries the
    # holder because ticket 271's message could not say who: `last answer: held`
    # told a run that a lock existed and nothing about whether it was
    # cloud-init's apt, `unattended-upgrades`, or the measurement itself.
    # **The loop runs to a wall clock and not to a count of checks** (see
    # `APT_LOCK_WAIT`): a count whose every iteration may cost 20s of `lxc exec`
    # before its sleep is a budget nobody can state, which is why the old
    # message had to print "at least 300s" — the loop did not know its own
    # elapsed time. `SECONDS` is the shell's own clock and the elapsed time it
    # gives back is what the failure below prints.
    local started=$SECONDS answer='' holder='' elapsed
    while [ $((SECONDS - started)) -lt "$budget" ]; do
        # The poll itself is bounded, so a wedged `lxc exec` cannot hold the
        # loop past a single pass: a 124 from `timeout` leaves the word empty and
        # is retried like any other failed measurement. `--foreground` is as
        # load-bearing here as it is on the suite exec below — without it
        # `timeout` puts the child in a new process group, and `lxc exec`'s
        # session does not survive that: the client then waits on a session
        # nobody will close, so the bound would reintroduce the wedge it is
        # here to cap.
        answer=$(timeout --foreground --signal=KILL 20 $LXC exec -T "$instance" \
            -- sh -c "$APT_LOCK_GUEST" aptlock probe 2>/dev/null)
        # Only `free` — measured with an empty stderr — is the answer being
        # waited for. A `held:` word keeps the last holder it named, and
        # `unmeasured` and the empty word both want another pass, so anything
        # but `free` falls through to the sleep.
        case $answer in
            free) return 0 ;;
            held:*) holder=${answer#held:} ;;
        esac
        sleep 5
    done
    # **Held after the whole budget, or not askable at all — and ticket 271 says
    # printing those as one line is the defect.** The old message read
    # "still holds the apt lock after …, or the wait could not measure it (last
    # answer: held)": two diagnoses and the evidence for neither, so the next
    # occurrence was a re-run rather than a fact. So the expiry prints what was
    # seen first — `fuser -v` naming whoever has the locks open, the
    # `systemctl status` of cloud-init.service, apt-daily.service and
    # unattended-upgrades.service, and the tail of cloud-init's own log, which
    # is the ticket's list in the ticket's order — and then one of two lines:
    # the holder, if one was ever named, or the plain fact that nothing could be
    # measured. A silent success here is the failure mode this function exists
    # to prevent: the caller proceeds, loses the race, and the suite dies with
    # no diagnostic.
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
        printf 'the evidence above is fuser -v, systemctl status and cloud-init.log; a suite that runs `soil packages` now may exit 100\n' >&2
    else
        printf 'error: the apt locks on %s could not be shown free after %ss (last answer: %s); ' \
            "$instance" "$elapsed" "${answer:-no answer from the exec}" >&2
        printf 'the evidence above is what the wait could see; a suite that runs `soil packages` now may exit 100\n' >&2
    fi
    return 1
}

_conversion_state() {
    $LXC exec -T "$1" -- cat /var/lib/guarden/soil/state 2>/dev/null | tr -d '\r\n'
}

# _reboot <instance>: reboot and come back. The boot id is the only honest
# signal, because a machine still up from before the reboot answers `lxc exec`
# perfectly well for the first few seconds.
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

# _push <instance> <local-path> <guest-path>: tar over stdin rather than a disk
# device. A mounted host tree would let the harness's state land back on the
# developer's checkout, which is the one leak this design must not have.
#
# **The destination is replaced, not overlaid.** Tar extraction overwrites the
# files it carries and leaves everything else, so a file deleted from the local
# checkout since the guest's copy was made survives every later push — measured:
# a cut's checkout still held `src/guarden/tunnel_dns.py` weeks after the commit
# that deleted it, and suites ran code nobody had. So the destination's contents
# go first, except `.venv`, the one thing the guest itself owns there (the
# developer's never travels, below), and the pushed tree then equals the local
# one. An empty or root guest path is refused: the clean before the tar is an
# `rm -rf`, and it must never be able to name the guest's filesystem.
#
# **The developer's `.venv` does not travel.** It is the checkout's own
# interpreter and the two libraries the renderer needs, so it can change what
# a suite runs against — but a suite in the machine must run against the
# machine's `python3-yaml` and `python3-jinja2`, which the golden carries, and
# not against whatever the developer last installed. Shipping the venv would
# put a host's `pip install` in the middle of a machine's result: a suite
# could pass on one checkout and fail on another for a reason the tree does
# not hold. The guest's packages are the substrate; the venv is the
# developer's.
_push() {
    local instance=$1 src=$2 dst=$3
    case "$dst" in
        ""|/) die "_push: refusing to replace guest path '$dst'" ;;
    esac
    tar -C "$src" --exclude=./.venv --hard-dereference -cf - . | vm_exec_t "$instance" \
        "sudo mkdir -p '$dst' && sudo find '$dst' -mindepth 1 -maxdepth 1 ! -name .venv -exec rm -rf {} + && sudo tar -C '$dst' -xf - && sudo find '$dst' -exec chown root:root {} +"
}

# The document the golden carries, and the only one: a cut re-runs it, because a
# copy of the golden is a new instance to cloud-init. It installs nothing —
# `cmd_provision` installs the image's packages from the one list before the
# snapshot — where the document a cut used to re-run refreshed the package index
# and named 23 packages: measured 2026-10-22 at 18.5 s of `apt-get update` with
# apt's locks held from ~20 s of uptime to ~40 s.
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
# The one package list is `packages/packages.toml`; `tests/t15-golden-list.sh`
# holds the image to it.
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

# _convert <instance>: converge the root filesystem with the product's own
# machinery, across the reboots it asks for.
#
# **This drives `soil storage`, not a copy of it.** The conversion script is
# shipped under `src/guarden/templates/convert/` and the phase is what runs it
# and reports a staged reboot, so the harness pushes the checkout and does what
# an operator does — apply, reboot when the marker says so, apply again. There
# used to be a second copy of the script under `tests/` for this function; it
# was the same file kept in two places, and it is gone.
_convert() {
    local instance=$1 rc attempt i
    _wait_ready "$instance" || die "$instance is not answering"
    if ! _push "$instance" "$REPO" "$VM_REPO"; then
        die "cannot place the checkout on $instance"
    fi
    for ((attempt = 1; attempt <= 6; attempt++)); do
        rc=0
        vm_exec_t "$instance" "cd $VM_REPO && PYTHONPATH=src python3 -m guarden.soil storage --apply" || rc=$?
        # 255 is the LXD agent not answering, which right after a boot is a
        # transient rather than a conversion failure. Re-prove the machine is
        # alive and try the same stage again before giving up on it.
        if [ "$rc" = 255 ]; then
            printf '  storage: agent did not answer (attempt %d), settling\n' "$attempt"
            # **The settle waits AND cycles, because the reboot that staged the
            # conversion is exactly when a machine wedges.** Measured
            # 2026-10-21: a golden that had just been through a conversion
            # reboot reported "Context ID not set in volatile.vsock_id" for
            # 40+ minutes while LXD's state said RUNNING, and a power cycle
            # brought the agent up in 20 seconds. A plain wait would have
            # spent the whole budget on a machine that was never coming back.
            _wait_ready_or_cycle "$instance" || die "$instance stopped answering"
            sleep 10
            continue
        fi
        # **A reboot is the marker's question, not an exit code's.** `soil`
        # exits 0/1/2 and never 75 (spec 1.2), and an armed machine is a 1 with
        # the marker set: the marker is the thing that survives the reboot, and
        # it is the file `soil storage --check` reports by name.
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

# _prove <instance>: the capabilities the suite depends on, checked before any
# test runs. A missing capability is a harness finding, reported as one, rather
# than surfacing later as a guarden defect.
_prove() {
    local instance=$1
    vm_exec_t "$instance" 'python3 -c "import yaml, jinja2"' \
        || die "$instance lacks python3-yaml or python3-jinja2"
    # `@tmp` is named here as well: the gate is what proves the machine the
    # suites ride was built by a conversion that produced all three subvolumes,
    # and a golden whose conversion predates the third one would otherwise be
    # snapshotted and served to the suites with the layout check failing on it.
    # It runs at provisioning, which is the only moment the answer can change.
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
    # A missing guest half of the wait is a broken checkout, not a machine's
    # problem, so it stops the run here — before a machine is cut — the way a
    # missing failure_messages.sh stops `cmd_run`. Waiting without it would
    # spend the whole budget answering nothing and report the wrong cause; and
    # `die` rather than a returned 1, because every caller of the wait treats a
    # failure as that one machine's and would skip suites instead of the run.
    [ -n "$APT_LOCK_GUEST" ] \
        || die "$APT_LOCK_SH is unreadable; a cut cannot wait for apt's locks without it"
    # The probe cut's check, refused the same way and for the same reason: it is
    # the last step of a rebuild, and a checkout that cannot perform it should
    # say so before the golden is deleted rather than after the conversion.
    [ -x "$PROBE_CUT" ] \
        || die "$PROBE_CUT is missing, so provision cannot verify the probe cut's storage"
    _ensure_pool

    # The rebuild decision needs the machine's own conversion state, which needs
    # it running. So the existence check comes first, the start happens, and only
    # then can the state be asked — otherwise a stopped golden reads as "no
    # state" and every run rebuilds for ten minutes.
    if _exists "$GOLDEN"; then
        local pool
        pool=$(_pool_of "$GOLDEN")
        if [ "$pool" != "$POOL" ]; then
            printf 'replacing %s: it is on pool %s, not %s\n' "$GOLDEN" "$pool" "$POOL"
            $LXC stop "$GOLDEN" --force >/dev/null 2>&1 || true
            $LXC delete "$GOLDEN" --force >/dev/null 2>&1 \
                || die "cannot delete $GOLDEN; remove it by hand"
        elif _has_snapshot "$GOLDEN"; then
            # Nothing to do, and nothing needs the machine booted to say so:
            # `lxc info` lists a stopped instance's snapshots. Booting it just to
            # ask costs 45 seconds on every invocation.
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
        # Piped on stdin, as `next` did: no temporary file, no `lxc config edit`.
        # A document whose first line is not `#cloud-config` is ignored in
        # silence, and this one has to be READ: it is the document every cut
        # re-runs, and the packages it no longer installs are installed below.
        _provisioned_user_data | $LXC config set "$GOLDEN" cloud-init.user-data -
        _needs_build=1
    fi

    [ "$(_state "$GOLDEN")" = RUNNING ] || $LXC start "$GOLDEN" >/dev/null
    _wait_ready_or_cycle "$GOLDEN" || die "$GOLDEN did not become ready"

    # **cloud-init answers before it has finished, so the wait is the honest
    # signal.** The exit status is checked because `tests/lxc.sh` runs under
    # `set -uo pipefail` and NOT `set -e`: an unchecked non-zero return is
    # silently ignored and the run continues into whatever the boot was doing.
    # **The third argument is `1`: provisioning installs the package list a few
    # lines below, so this wait cannot require what that install provides**
    # (ticket 309). The assertion after the install is where `fuser` is required.
    _wait_cloud_init "$GOLDEN" "$GOLDEN_APT_LOCK_WAIT" 1 || die "cannot wait for cloud-init on $GOLDEN"

    if [ "${_needs_build:-0}" = 0 ] && [ "$(_conversion_state "$GOLDEN")" != done ]; then
        printf 'replacing %s: no snapshot and its conversion state is not done\n' "$GOLDEN"
        $LXC stop "$GOLDEN" --force >/dev/null 2>&1 || true
        # **The delete is retried, because a stopped machine's volume can still
        # be busy.** Measured 2026-10-21: `lxc delete --force` on a machine that
        # had just been stopped answered with a non-zero and the provision
        # died with "cannot delete guarden-golden; remove it by hand" -- while
        # the SAME command, issued again a moment later, succeeded. The
        # difference was the volume release, which LXD finishes asynchronously
        # after the stop returns. So the delete is asked again, with a pause
        # between the asks, and only a delete that fails EVERY time is fatal.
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

    # **The golden's package set is installed here, from the one list, in the
    # machine.** `tests/packagelist.py` composes it from `packages/packages.toml`,
    # so the image is declared once. It is installed here rather than by the
    # document the image boots because a cut re-runs that document: an install
    # left to it is paid on every cut, with apt's locks held against the suite.
    _push "$GOLDEN" "$REPO" "$VM_REPO" \
        || die "cannot place the checkout on $GOLDEN, so its package list cannot be read"
    local golden_packages
    # One line, space-separated: the names go into a shell command, where a
    # newline would end it and make every name after the first a command.
    golden_packages=$(vm_exec_t "$GOLDEN" "cd $VM_REPO && python3 tests/packagelist.py" \
        | tr '\n' ' ') \
        || die "cannot read the golden's package list from packages/packages.toml in $GOLDEN"
    [ -n "${golden_packages//[[:space:]]/}" ] \
        || die "tests/packagelist.py named no package for $GOLDEN; the one list is empty"

    # **Retry a lock collision and nothing else.** apt exits 100 with `Could not
    # get lock` for a held lock and with the same code for an unreachable mirror,
    # so the message decides. Nothing else in this build asks apt for anything.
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
    # apt silently skips a package whose install fails, and snapper is the one
    # the conversion needs; without this the build dies three steps later.
    vm_exec_t "$GOLDEN" 'command -v snapper >/dev/null' \
        || die "$GOLDEN has no snapper, and the root conversion cannot configure one"
    # **The guard the provisioning path deferred is required HERE** (ticket 309).
    # `_wait_cloud_init` above was called with `installing=1`, which skips the
    # `fuser` check because this install is what provides it. If the install
    # silently skipped psmisc, every cut would inherit a machine that cannot
    # measure apt's locks, and the suite that loses the race is not the suite that
    # caused it — the same shape as the snapper assertion above, for the same
    # reason. A cut never reaches this line: its machine comes from the snapshot,
    # and the snapshot is only taken after this passes.
    vm_exec_t "$GOLDEN" 'command -v fuser >/dev/null' \
        || die "$GOLDEN has no fuser after installing its package list; psmisc is in the golden role and the apt-lock wait cannot run without it"

    # Preconditions the real-host tests plant for themselves today. They are
    # planted here instead so a green run does not depend on one test having run
    # first: `users.group_id` raises without the group, and `snapper
    # create-config` fails if snapperd is not answering over dbus.
    vm_exec_t "$GOLDEN" 'getent group guarden >/dev/null || groupadd -r guarden
        mkdir -p /etc/guarden /var/lib/guarden
        systemctl enable --now snapperd >/dev/null 2>&1 || true' >/dev/null 2>&1 || true

    if [ -r "$REPO/tests/swap-table-pattern.sh" ]; then
        source "$REPO/tests/swap-table-pattern.sh"
    else
        SWAP_TABLE_ERE='^[[:space:]]*(\[\[[[:space:]]*swap[[:space:]]*\]\]|\[[[:space:]]*swap[[:space:]]*\])[[:space:]]*(#.*)?$'
    fi
    vm_exec_t "$GOLDEN" "cat $VM_REPO/src/guarden/templates/guarden.toml > /etc/guarden/guarden.toml
        if ! grep -qE '$SWAP_TABLE_ERE' /etc/guarden/guarden.toml; then
            printf '\n[swap]\nmax_gib = 1\n' >> /etc/guarden/guarden.toml
        fi
        chmod 0640 /etc/guarden/guarden.toml
        chown root:guarden /etc/guarden/guarden.toml" \
        || die "cannot write /etc/guarden/guarden.toml on $GOLDEN"

    # LXD grows the block device; the guest has to grow the partition and the
    # filesystem. Left undone, btrfs-convert refuses for want of headroom and
    # the refusal reads as a conversion problem rather than a disk-size one.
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

    # The snapshot must carry the provisioned document; a resume can land on a
    # machine an older checkout created, whose config installs on every cut.
    _provisioned_user_data | $LXC config set "$GOLDEN" cloud-init.user-data - \
        || die "cannot set the provisioned user-data on $GOLDEN"

    if _has_snapshot "$GOLDEN"; then
        $LXC delete "$GOLDEN/$SNAPSHOT" >/dev/null 2>&1 || true
    fi
    # **A graceful stop, and the sync before it, because the snapshot is the
    # artifact.** A forced stop kills the guest within seconds of the phase's
    # last convergence, and btrfs commits roughly every 30s: the final
    # transaction -- `state=done`, the marker cleared, the root snapper
    # configuration -- was still in the page cache, and the snapshot carried
    # the state before it (`migrated`, marker present, no configurations). The
    # build's own `--check` had passed because it read the same page cache;
    # only a rebooted cut could see the rollback, which is how `t130-packages`
    # found it through the apt hook. The sync commits what the phase wrote;
    # systemd's own shutdown then unmounts cleanly. Force is the fallback, not
    # the first choice, and it exists for a guest that will not shut down.
    vm_exec_t "$GOLDEN" "sync" >/dev/null 2>&1 || true
    $LXC stop "$GOLDEN" --timeout 60 >/dev/null 2>&1 \
        || $LXC stop "$GOLDEN" --force >/dev/null 2>&1 || true
    $LXC snapshot "$GOLDEN" "$SNAPSHOT" >/dev/null \
        || die "cannot snapshot $GOLDEN"

    # **The snapshot is verified from a machine that reboots from it, because
    # the builder's own session cannot see what a stop rolls back.** Every
    # check above reads the running machine, and the running machine's page
    # cache is exactly what an uncommitted transaction lives in: on
    # 2026-10-12 `soil storage --check` passed on a golden whose snapshot
    # carried the state before its final apply, and only a cut could tell.
    # This cut reads the premises the suites ride: the conversion state, the
    # marker, and the snapper configuration the apt hook needs.
    #
    # **The check is a file of its own because the condition test is the wait**
    # (ticket 352). It used to be `lxc exec … true` as a gate and one test behind
    # it; `true` answers as soon as the guest agent is up, while the three
    # conditions settle after that, so a machine that was merely still booting
    # was reported as a snapshot with drifted storage. `tests/probecut.sh` cuts
    # the probe, retries the conditions on a bounded loop, and keeps "never
    # answered" apart from "answered and wrong" — its header carries the
    # measurement — and `tests/probestate.sh` is the three conditions themselves,
    # shipped into the machine so the host's question and a suite's are one file.
    "$PROBE_CUT" cut "$LXC" "$GOLDEN/$SNAPSHOT" "${GOLDEN}-probe" || exit 1

    printf 'provisioned %s on pool %s (snapshot %s)\n' "$GOLDEN" "$POOL" "$SNAPSHOT"
}

# _reset: cut a fresh machine from the golden. A test that leaks is a test that
# passes for the wrong reason, and the next test is the one that reports it.
_reset() {
    if _exists "$RUNNER"; then
        $LXC stop "$RUNNER" --force >/dev/null 2>&1 || true
        $LXC delete "$RUNNER" --force >/dev/null 2>&1 || true
    fi
    if _has_snapshot "$GOLDEN"; then
        # Copying *from the snapshot* is the documented form and the cheap one:
        # on a btrfs pool it is a subvolume snapshot, not a disk copy.
        # 6GiB per runner, not the golden's 8GiB: measured, a booted-but-idle
        # guest costs ~1.1GB of HOST memory and dpkg peaked at 1.4GB. Six is
        # headroom for two parallel runners on this host, and
        # GUARDEN_LXC_RUNNER_MEMORY overrides it. Set at CUT time because LXD
        # refuses to RAISE memory on a running instance ("Cannot increase memory
        # size beyond boot time size"), and lowering it live works but then the
        # boot-time size and the limit disagree.
        $LXC copy "$GOLDEN/$SNAPSHOT" "$RUNNER" -c limits.memory="$RUNNER_MEMORY" \
            >/dev/null 2>&1 || return 1
    else
        $LXC copy "$GOLDEN" "$RUNNER" >/dev/null || return 1
    fi
    $LXC config device set "$RUNNER" root size="$RUNNER_ROOT_SIZE" >/dev/null 2>&1 || return 1
    $LXC start "$RUNNER" >/dev/null || return 1
    _wait_ready_or_cycle "$RUNNER" || return 1
    # growpart/cloud-guest-utils is on the golden; the root is btrfs after the
    # conversion. The device size was raised before start, so the guest sees the
    # larger disk now — grow the partition and then the filesystem to fill it.
    # Best-effort: a partition already at the end, or a filesystem already at
    # max, is not a failure (and growpart exits non-zero in that case).
    vm_exec_t "$RUNNER" 'growpart /dev/sda 1 >/dev/null 2>&1 || true; btrfs filesystem resize max / >/dev/null 2>&1 || true'
    # **cloud-init, before the suite.** A cut re-runs the document the image
    # carries; since ticket 200 that installs nothing, so the wait is not for
    # cloud-init's apt. It stays because it is the runner's only answer to "may
    # this machine be handed to a suite" and because `unattended-upgrades` and
    # `apt-daily` are timer-driven on this image. Measured on a cut of 2026-10-22
    # with the old document: `apt-get update` of 18.5 s, apt's locks held from
    # ~20 s of uptime to ~40 s.
    # **A non-zero return here is the caller's to handle, not this function's to
    # act on.** `_reset`'s callers already branch on it: the per-suite cut prints
    # `error: cannot cut a clean <name>` and CONTINUES to the next suite, and the
    # shared cut dies. Calling `die` from in here would abort the whole gate for
    # one machine's problem, which is the opposite of what the caller wants.
    _wait_cloud_init "$RUNNER" || return 1
    _push "$RUNNER" "$REPO" "$VM_REPO"
}

_run_suite() {
    local name=$1 rc=0 marker
    # -T always, and with stdin closed and a wall clock. A command that reads
    # stdin — an echo-off prompt, a tool that asks a question — otherwise
    # blocks forever on a stream nobody is feeding, and the run stops with no
    # failure anywhere. A suite that needs input must be given it the way
    # `lib.sh` gives a value to `systemd-creds` — on a pipe, in the test.
    #
    # `--foreground` is load-bearing and was not optional. `timeout` otherwise
    # puts its child in a **new process group**, and `lxc exec` talks to the
    # guest agent over a session that does not survive that: the guest ran the
    # suite to completion, exited, and the client waited on a session nobody
    # would ever close again. The symptom was a wedge with no test process in
    # the guest and nothing printed, which is the failure this timeout exists
    # to report — so the timeout was causing the thing it was added to catch.
    #
    # **The exit code is returned rather than reduced to a boolean.** A failure
    # must reach the ledger and must not be recorded, and the one thing that
    # decides both is whether this suite actually passed.
    # **The guest writes its own word before it exits, and the runner reads it
    # when the code alone is ambiguous.** The wrapper below puts `<name> <rc>`
    # in a file inside the machine; if the file says `<name> 1`, the suite
    # itself stopped with 1 and its own line is the diagnostic; if it does not,
    # the exec never confirmed the suite ran. Measured: `lxc exec` itself exits
    # 1 when it cannot reach the instance, so rc=1 is the one code an assertion
    # and a lost transport share.
    timeout --foreground --signal=KILL "$SUITE_TIMEOUT" \
        $LXC exec -T "$RUNNER" --cwd "$VM_REPO" \
        --env "PYTHONPATH=$VM_REPO/src" \
        --env "GUARDEN_ROOT=$VM_REPO" \
        -- bash -c "cd '$VM_REPO' || exit 97; rm -f /tmp/guarden-suite-status; \
bash tests/$name; rc=\$?; printf '%s %s' \"$name\" \"\$rc\" >/tmp/guarden-suite-status; exit \$rc" \
        </dev/null || rc=$?
    if [ "$rc" -eq 0 ]; then
        python3 "$CACHE_TOOL" line pass "$name"
        return 0
    fi
    python3 "$CACHE_TOOL" line fail "$name"
    if [ "$rc" -eq 1 ] || [ "$rc" -eq 124 ]; then
        # rc=1 and rc=124 are the two codes an assertion and a lost transport
        # (or the wall clock) share — measured: `timeout` passes a child's own
        # 124 through, so 124 alone is as ambiguous as 1 — and the guest's own
        # word is read back for both before the line is chosen; the choice
        # itself is `_failure_message`, where a suite can assert it.
        marker=$(timeout --foreground --signal=KILL 20 $LXC exec -T "$RUNNER" -- cat /tmp/guarden-suite-status 2>/dev/null) \
            || marker=''
        _failure_message "$name" "$rc" "$marker"
    else
        _failure_message "$name" "$rc"
    fi
    return "$rc"
}

cmd_run() {
    local pat=${1:-}
    [ "$#" -gt 0 ] && shift

    # **The one hard stop for a missing failure_messages.sh, scoped to the verb
    # that needs it.** The source line above is tolerant on purpose, so `clean`,
    # `destroy` and `shell` still work in a checkout where the diagnostic file
    # is gone; a run without it could not name a single failure, so this is
    # where the die belongs.
    command -v _failure_message >/dev/null 2>&1 \
        || die "$REPO/tests/failure_messages.sh is unreadable; a run cannot name a failure without it"

    # **The same stop for the plan's file, and for the same reason.** `die` is
    # still here, but `_plan` is not: without the file a run could not select a
    # suite or say which machine one is on, and the loop below would fall
    # through to a machine cut with no plan at all. This is before the flags so
    # that a checkout missing either file answers about the file rather than
    # about whatever the flags said.
    command -v _plan >/dev/null 2>&1 \
        || die "$REPO/tests/run_plan.sh is unreadable; a run cannot decide a plan without it"

    # Four flags and none of them about the suites: what a run shares is decided
    # by each suite, and the flags decide what happens to a suite that says
    # nothing.
    local fresh=0 shared=0 reverse=0 no_cache=0
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --fresh) fresh=1 ;;
            --shared) shared=1 ;;
            --reverse) reverse=1 ;;
            --no-cache) no_cache=1 ;;
            *) die "unknown option for run: $1" ;;
        esac
        shift
    done
    if [ "$fresh" = 1 ] && [ "$shared" = 1 ]; then
        die "--fresh and --shared are opposites; pass one"
    fi

    # **The plan, decided before anything is cut** — `tests/run_plan.sh`, where
    # a suite can drive it: which suites the pattern selects, the machine group
    # each one is on, and the run's mode. It used to sit *after* provisioning,
    # so a suite carrying a bad `# machine:` declaration was refused only after
    # a machine had been cut for it; the declaration is input and the cut is
    # the host, so the refusal comes first. What each answer means — the
    # pattern, the groups, the reversal, and why the cache must not be able to
    # move any of them — is stated where the function is.
    local files=() groups=() frishes=() mode overridden
    local file name i group want_fresh
    _plan "$REPO/tests" "$pat" "$fresh" "$shared" "$reverse"
    files=("${PLAN_FILES[@]}")
    groups=("${PLAN_GROUPS[@]}")
    frishes=("${PLAN_FRESH[@]}")
    mode=$PLAN_MODE
    overridden=$PLAN_OVERRIDDEN

    cmd_provision || exit 1

    # A run that is interrupted must not leave a running VM behind holding 8 GiB
    # of the host's memory until someone notices. The golden survives; the
    # runner does not.
    _arm_teardown

    local total=0 failures=0 cuts=0

    # What this run may inherit is decided once, before the first suite. It is
    # the golden's identity and nothing else: the tree is read per suite, by the
    # key, from the checkout the suite is about to run against.
    #
    # `--no-cache` does not skip the identity, because it still records: a release
    # gate's run is an observation like any other, and the results it observed are
    # the best thing to leave behind. It is the consulting that is suppressed.
    local golden_digest
    golden_digest=$(_golden_digest)
    if [ -z "$golden_digest" ]; then
        printf 'note: the golden at %s carries no readable snapshot identity, so\n' "$GOLDEN"
        printf 'note: nothing can be inherited and nothing can be recorded\n'
    else
        python3 "$CACHE_TOOL" prune "$golden_digest"
    fi

    # The ledger: one line per selected suite, `verdict<TAB>name`. It is the run's
    # own record of what happened, and the summary is computed from it rather
    # than from counters that a caller could set to anything.
    #
    # **It is created where the harness owns it, and its directory is created
    # with it**, so a fresh clone needs no directory and no host pruner owns the
    # path (`RUN_STATE` above has the measured reason). A ledger that cannot be
    # created, or written, is the end of the run: the record is what the verdict
    # is computed from, and a run that has lost it has nothing to report with.
    local ledger
    ledger=$RUN_STATE/$RUNNER/ledger
    mkdir -p "${ledger%/*}" || die "cannot create the run's state directory ${ledger%/*}"
    : >"$ledger" || die "cannot write the run's ledger $ledger"

    # The mode is part of the key, not a run-wide annotation, and it carries two
    # things a run decides.
    #
    # **The policy**, because `--shared` and `--fresh` put a suite on a machine
    # another suite changed, and a green observed that way is a claim about a
    # different machine than a green observed on one of its own.
    #
    # **The order**, because a shared suite's machine carries the history of
    # whatever shared suites ran on it before, and `just test-reverse` runs the
    # same suites in the opposite order. Without the order in the key, a green
    # observed in a reversed run would answer for the forward run's machine —
    # the one contamination claim this repository cares most about not making,
    # because `--reverse` exists to ask exactly that question.
    # One machine for the shared suites, cut once before the first of them and
    # kept for the rest. A suite that needs one of its own closes the group: the
    # next shared suite gets a clean machine rather than the one the fresh suite
    # just changed.
    local shared_open=0

    for ((i = 0; i < ${#files[@]}; i++)); do
        file=${files[$i]}
        name=${file##*/}
        total=$((total + 1))
        group=${groups[$i]}
        want_fresh=${frishes[$i]}

        # A hit costs nothing: no machine is cut and no suite is executed. What it
        # costs is the claim, so the line printed is the ticket's central
        # requirement — an inherited suite announces itself as inherited, and a
        # line that could be read as a pass is not acceptable here.
        #
        # A hit does not open a shared group either. The suite it stands for did
        # not run, so the machine the next shared suite gets is the one its group
        # was cut as, which was decided from the selection above.
        #
        # **The key's status is checked, and a key that was not computed is
        # never used.** `key=$(python3 ...)` leaves the variable EMPTY when the
        # computation fails, and the empty key is the same for every suite and
        # every tree — so a run that carried on with it would consult a record
        # filed under nothing and file its own green under nothing, and a later
        # run would inherit that green whatever the tree did. That is ticket
        # 309's shape reached through a different door: a green inherited over
        # code nothing re-ran.
        #
        # A failed computation is not a reason to die: the suite has not run, so
        # it has no key, and the honest answer is that it RUNS and nothing is
        # recorded for it. The helper refuses a malformed key as well, so this
        # is the second of the two refusals and not the only one.
        local key=''
        if [ -n "$golden_digest" ]; then
            if ! key=$(python3 "$CACHE_TOOL" key "$golden_digest" "$file" "$mode" "$group"); then
                printf 'error: cannot compute the cache key for %s; it runs and nothing is recorded for it\n' \
                    "$name" >&2
                key=''
            fi
        fi
        if [ -n "$key" ] && [ "$no_cache" = 0 ] \
            && python3 "$CACHE_TOOL" get "$golden_digest" "$key" "$name"; then
            printf 'inherit\t%s\n' "$name" >>"$ledger" \
                || _ledger_lost "$ledger" "$name"
            python3 "$CACHE_TOOL" line inherited "$name"
            continue
        fi

        if [ "$want_fresh" = 1 ]; then
            if ! _reset; then
                printf 'fail\t%s\n' "$name" >>"$ledger" \
                    || _ledger_lost "$ledger" "$name"
                printf 'error: cannot cut a clean %s\n' "$RUNNER" >&2
                failures=$((failures + 1))
                shared_open=0
                continue
            fi
            cuts=$((cuts + 1))
            shared_open=0
        elif [ "$shared_open" = 0 ]; then
            _reset || die "cannot cut a clean $RUNNER"
            cuts=$((cuts + 1))
            shared_open=1
        fi

        local rc=0
        _run_suite "$name" || rc=$?
        if [ "$rc" -eq 0 ]; then
            printf 'pass\t%s\n' "$name" >>"$ledger" \
                || _ledger_lost "$ledger" "$name"
        else
            printf 'fail\t%s\n' "$name" >>"$ledger" \
                || _ledger_lost "$ledger" "$name"
            failures=$((failures + 1))
            continue
        fi

        # Reached only for exit 0, and `put` refuses anything else a second time.
        # A failure has no record, so the next run runs the suite rather than
        # inheriting it — the whole of what makes a cached green worth anything.
        #
        # **A key that was never computed records nothing.** The suite ran and
        # passed, but there is no key to file the result under, and a result
        # filed under nothing would be inherited by a run that never ran the
        # suite. So the result is observed by this run and simply not kept.
        if [ -n "$golden_digest" ] && [ -n "$key" ]; then
            python3 "$CACHE_TOOL" put "$golden_digest" "$key" "$name" "$mode" "$group" 0 \
                || die "cannot record the result of $name; the cache is not writable"
        fi
    done

    if [ "$fresh" = 1 ] && [ "$overridden" -gt 0 ]; then
        printf 'note: --fresh cuts a machine per file and overrode the shared declaration of %d suite(s)\n' \
            "$overridden"
    fi
    # **The summary is the run's verdict, and it is refused rather than
    # approximated.** The count it is checked against is the run's own selection
    # (`$total`), never the file's, so a ledger that lost lines — the pruned
    # directory of ticket 328 — cannot be summarised as a smaller run that
    # passed. And a refusal has to END the run: the exit test below reads a
    # counter in memory, so falling through printed an error where the summary
    # belonged and then exited 0, which is the silent zero the ticket measured.
    local report_args=(--ledger "$ledger" --selected "$total" --golden "$golden_digest" --cuts "$cuts")
    [ "$no_cache" = 1 ] && report_args+=(--no-cache)
    python3 "$CACHE_TOOL" report "${report_args[@]}" || die "no summary: the run's ledger $ledger could not certify the $total suite(s) this run selected"
    [ "$failures" -eq 0 ]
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
    _teardown_named "$name"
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
    # Everything this harness made, and nothing else. `infra-test-golden` is the
    # maintainer's own fixture and is never touched here; `probe-c1` is a
    # leftover from an earlier session whose snapshot holds a read-only /etc,
    # which needs root to remove.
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

case "${1:-run}" in
    provision) shift; cmd_provision "$@" ;;
    run) shift; cmd_run "$@" ;;
    shell) shift; cmd_shell "$@" ;;
    cut) shift; cmd_cut "$@" ;;
    remove) shift; cmd_remove "$@" ;;
    destroy) shift; cmd_destroy "$@" ;;
    clean) shift; cmd_clean "$@" ;;
    *)
        printf 'usage: %s {provision|run [pat] [--fresh|--shared|--reverse|--no-cache]|shell|cut <name>|remove <name>|destroy|clean}\n' \
            "$0" >&2
        exit 2
        ;;
esac
