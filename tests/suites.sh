#!/usr/bin/env bash
# tests/suites.sh — the runner of the old suites (tests/t[0-9]*.sh), sourced by
# `tests/lxc.sh run`, whose machine handling it uses. Nothing else needs it: it is
# deleted together with those suites.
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
