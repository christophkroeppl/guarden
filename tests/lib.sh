# tests/lib.sh — the harness's shared helpers.
#
# Append to this file only when a helper is genuinely shared, and never
# restructure it: every later ticket's tests are written against what is here.
#
# The seam is the command line (spec 11), so every helper here either runs one
# command or asserts on what running it produced: the exit code, the diagnostic
# lines, and the files that appeared or vanished. No helper imports a program:
# VM suites test external behaviour, while the unit tests (`tests/test_*.py`)
# test functions directly.
#
# `run` drives a guarden program and `tool` drives a repo tool. Both capture
# stdout, stderr and the exit code, so an assertion never has to re-run the
# command.
#
# **There is no stand-in on `PATH` and there is no call log** (spec
# §11). A helper here that needs the machine's answer reads the machine: the
# "real-host state" section at the bottom is what replaced the call-log
# assertions, because a call log records an intent and these record an outcome.
#
# `set -e` is on so that a failed assertion ends the test file where it failed
# rather than being outvoted by the assertions after it.
#
# `set -E` (errtrace) makes the ERR trap fire inside function bodies. Without it,
# a failure in `run` or `_capture` ends the suite silently because the trap never
# runs there — exactly the symptom ticket 262 describes.
set -Eeuo pipefail

# A suite that dies on a command rather than on an assertion has said nothing at
# all, and the line it died on is the whole of what is missing. `set -e` is what
# stops a suite at its first failure rather than being outvoted by the assertions
# after it, and this is what turns its silence into a report: the same reason
# `tests/lxc.sh` gives a suite a wall clock.
#
# It does not fire inside a condition, so a helper that tests a command with `||`
# or `if` is not reported twice.
trap 'printf "error: failed at line %s: %s (exit %s)\n" "$LINENO" "$BASH_COMMAND" "$?" >&2' ERR

GUARDEN_ROOT=${GUARDEN_ROOT:-$(dirname "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")")}
source "$GUARDEN_ROOT/tests/swap-table-pattern.sh"
GUARDEN_FIXTURES=${GUARDEN_FIXTURES:-$(mktemp -d)}

# GUARDEN_FIXTURES is a scratch directory and nothing more: it is not a
# directory of stand-ins, and the tests that use it are staging a file a program
# then reads or writes.
#
# PYTHONPATH is the source tree so the programs run from a checkout with nothing
# installed. Nothing else goes on PATH ahead of the machine: a stand-in that
# wins over a real tool is a tool that lies, and this repository has paid for
# that twice. tests/t10-no-fakes.sh holds that line.
export GUARDEN_FIXTURES
export PYTHONPATH="$GUARDEN_ROOT/src"

# A checkout with no root and no distribution packages still needs pyyaml and
# jinja2, which are the *host's* dependencies (`soil packages` installs the
# distribution's python3-yaml and python3-jinja2, and nothing is fetched at
# deploy time). A local .venv supplies them for the harness; it is not on PATH
# for any host, and if it is absent the programs still answer --help, because
# neither import is at module scope.
if [ -d "$GUARDEN_ROOT/.venv/bin" ]; then
    PATH="$GUARDEN_ROOT/.venv/bin:$PATH"
    export PATH
fi

GUARDEN_STDOUT="$GUARDEN_FIXTURES/stdout"
GUARDEN_STDERR="$GUARDEN_FIXTURES/stderr"

GUARDEN_EXIT=0

_mkdir_guaranteen() {
    mkdir -p "$GUARDEN_FIXTURES"
}

# _capture <command...>: run one command, keep what it said and what it returned.
#
# `|| rc=$?` rather than `if ... then ... else rc=$?; fi`: a command killed by a
# signal does not return an exit status, so the `if` guard never runs and `set -e`
# ends the script on the spot — before any assertion can print. That is why a
# failure here is silent: no `error:` line, no captured output, just a stop.
_capture() {
    _mkdir_guaranteen
    local rc=0
    # A subshell isolates signals: if the command is killed by SIGPIPE (curl
    # getting its connection closed early), the subshell dies but the parent
    # shell survives to record the exit code and captured output.
    ("$@" >"$GUARDEN_STDOUT" 2>"$GUARDEN_STDERR") || rc=$?
    GUARDEN_EXIT=$rc
    # A pristine copy, because a helper that reads the captured output — `assert_json`
    # most of all — replaces it, and the next assertion about the same run needs
    # the document the program actually printed.
    cp "$GUARDEN_STDOUT" "$GUARDEN_FIXTURES/last-stdout"
}

GUARDEN_PROGRAMS="soil weedr loom roots twig furrow hose stakes"

# run <command> [args...]: run one command and capture what it said and returned.
#
# One of guarden's eight programs is run from the working tree as a module,
# which is the same `main` the console script calls. The working tree wins over
# an installed console script, because a test that ran a stale installed copy
# would report on code nobody just edited; set GUARDEN_TEST_INSTALLED=1 to drive
# the shipped entry points instead. Any other command runs as itself.
run() {
    local program=$1
    shift
    if [ "${GUARDEN_TEST_INSTALLED:-0}" = 1 ] && command -v "$program" >/dev/null 2>&1; then
        _capture "$program" "$@"
    elif [[ " $GUARDEN_PROGRAMS " == *" $program "* ]]; then
        _capture python3 -m "guarden.$program" "$@"
    else
        _capture "$program" "$@"
    fi
    # NOT $GUARDEN_EXIT. A suite that runs a verb expected to fail -- `run
    # weedr service build` then `assert_exit 1` -- dies here under `set -e`
    # before the assertion that was written to handle it. Measured: removing
    # this line is what keeps t10-help green. The status is read by assert_exit,
    # which is the right consumer; `run` reports only whether it ran.
}

# run_in <dir> <program> [args...]: run a command from a directory the target user
# can enter.
#
# A service-user command is refused by the harness, not by guarden: `run` executes
# from the suite's own GUARDEN_ROOT, which is a 0700 root tree, and podman chdirs
# there before it reads anything — so `runuser -u svc -- podman …` fails with
# "cannot chdir … Permission denied" before podman has done any work. `runuser`
# also rewrites HOME and PWD, so a `cd` inside a subshell is not enough either.
run_in() {
    local dir=$1
    shift
    _capture env -C "$dir" "$@"
}

# scratch_host: point soil at a directory of its own, and hand back the path.
#
# soil's paths are the absolute ones in spec 2, and the VM is a throwaway one
# that a test may write to. GUARDEN_PREFIX is the program's test seam, and a
# suite that needs a host of its own makes a fresh one.
scratch_host() {
    GUARDEN_HOST=$(mktemp -d)
    export GUARDEN_PREFIX="$GUARDEN_HOST"
    host() {
        printf '%s\n' "$GUARDEN_HOST/$1"
    }
}

# seed <path> <line>...: write a file the host is pretending to already have.
seed() {
    local target=$1
    shift
    mkdir -p "$(dirname "$target")"
    printf '%s\n' "$@" >"$target"
    case "$target" in
        */etc/guarden/guarden.toml)
            if ! grep -qE "$SWAP_TABLE_ERE" "$target"; then
                printf '\n[swap]\nmax_gib = 1\n' >>"$target"
            fi
            ;;
    esac
}

# say <path> <line>: append one line, for a host file a test is building up.
say() {
    printf '%s\n' "$2" >>"$1"
}

# tool <name> [args...]: run a repo tool.
tool() {
    _capture "$GUARDEN_ROOT/tools/$1" "${@:2}"
}

# run_installed <path> [args...]: run something at a path that is not one of
# guarden's own programs — the pinned `podlet` under `/usr/lib/guarden/bin`, an
# installed unit, a repository's script.
#
# Not `run`: that dispatches by program *name* through the wrapper and passes only
# the first argument through, so `run "$path" --version` runs the binary as a
# command named after itself and the wrapper answers "unknown run mode". This is
# the same capture, with the arguments intact.
run_installed() {
    _capture "$@"
}

_fail() {
    printf 'error: %s\n' "$*" >&2
    return 1
}

# The exit code alone is rarely the whole of what a program said, and a suite that
# stops on the code leaves the diagnostic inside a temporary the next run
# overwrites. So the failure names what the program wrote, which is the one thing
# the person reading the failure needs and cannot get any other way.
assert_exit() {
    if [ "$GUARDEN_EXIT" = "$1" ]; then
        return 0
    fi
    printf 'error: expected exit %s, got %s\n' "$1" "$GUARDEN_EXIT" >&2
    if [ -s "$GUARDEN_STDERR" ]; then
        sed 's/^/  stderr: /' "$GUARDEN_STDERR" >&2
    fi
    return 1
}

# assert_not_rejected: exit 0 (done or already true) or 1 (the host is not in
# the assumed state), never 2. 2 would mean the input was rejected, and a verb
# that exists cannot reject its own name.
assert_not_rejected() {
    case "$GUARDEN_EXIT" in
        0|1) return 0 ;;
        *) _fail "expected exit 0 or 1, got $GUARDEN_EXIT" ;;
    esac
}

assert_stdout_has() {
    grep -qF -- "$1" "$GUARDEN_STDOUT" || _fail "stdout does not name $1"
}

assert_stdout_lacks() {
    if grep -qF -- "$1" "$GUARDEN_STDOUT"; then
        _fail "stdout names $1 and should not"
    fi
}

assert_stderr_has() {
    grep -qF -- "$1" "$GUARDEN_STDERR" || _fail "stderr does not name $1"
}

assert_stderr_lacks() {
    if grep -qF -- "$1" "$GUARDEN_STDERR"; then
        _fail "stderr names $1 and should not"
    fi
}

# text_has <captured text> <literal>: whether an already-captured text names it.
#
# **This is the shape a suite must use instead of `printf '%s' "$text" | grep
# -q`.** `grep -q` exits at its first match, so the producer is still writing
# when the reader closes the pipe; it takes SIGPIPE, `pipefail` turns the
# pipeline into 141, and the caller reads "no match" for text that is right
# there. A here-string has no producer to signal.
#
# **0 and 1 are the only answers.** Anything else is `grep` failing to decide —
# a death by signal included — and it fails the suite rather than answering "no
# match". The pass arm of a negative assertion is exactly 1, so "I could not
# read it" must never land there: that is the direction in which this shape is
# silent.
text_has() {
    local rc=0
    grep -qF -- "$2" <<<"$1" || rc=$?
    case $rc in
        0 | 1) return "$rc" ;;
        *)
            _fail "grep exited $rc deciding whether the captured text names $2"
            return 1
            ;;
    esac
}

assert_stdout_empty() {
    if [ -s "$GUARDEN_STDOUT" ]; then
        _fail "stdout is not empty"
    fi
}

assert_stderr_empty() {
    if [ -s "$GUARDEN_STDERR" ]; then
        _fail "stderr is not empty: $(cat "$GUARDEN_STDERR")"
    fi
}

# assert_one_diagnostic <prefix>: a diagnostic is one line, prefixed, and names
# the thing it is about (AGENTS.md). Two lines is a defect on its own.
assert_one_diagnostic() {
    local prefix=$1
    local lines
    lines=$(wc -l <"$GUARDEN_STDERR")
    [ "$lines" = 1 ] || _fail "expected one diagnostic line, got $lines"
    grep -qE "^$prefix " "$GUARDEN_STDERR" || _fail "the diagnostic is not prefixed $prefix"
}

assert_stdout_lines() {
    local lines
    lines=$(wc -l <"$GUARDEN_STDOUT")
    [ "$lines" = "$1" ] || _fail "expected $1 lines on stdout, got $lines"
}

assert_file_exists() {
    [ -e "$1" ] || _fail "$1 did not appear"
}

# assert_dir_exists <dir>: the directory is there. The pair to
# `assert_file_exists` for a directory a program creates — the payload
# directory inside a `state` volume is one, and "the file exists"
# would answer a different question than "the directory is there".
assert_dir_exists() {
    [ -d "$1" ] || _fail "$1 is not a directory"
}

assert_file_missing() {
    if [ -e "$1" ]; then
        _fail "$1 is still there"
    fi
}

assert_file_has() {
    grep -qF -- "$2" "$1" || _fail "$1 does not name $2"
}

# assert_string_contains <text> <needle> and assert_string_lacks <text> <needle>:
# the same pair as assert_file_has / assert_file_lacks, for a STRING rather than
# a file.
#
# **A passage of a document is a subject an assertion can have.** A suite that
# wants to pin what a PARAGRAPH says cannot reach it with the file helpers:
# `assert_file_has` reads the whole file, so a string in a neighbouring
# paragraph satisfies it and the paragraph under test is not measured at all.
# So the text is passed in and searched as text.
#
# **And the negative one can fail.** `assert_file_lacks` had a defect here
# once — it filtered the file through a pipe into `grep -q`, and `grep -q`
# exits at its first match, so the producer got SIGPIPE and `pipefail` turned
# that into exit 141: on a file bigger than one pipe buffer the assertion
# could not fail at all (fixed in `e177cbe`). These two take a string and use
# a here-string, so there is no pipe and no producer to lose.
assert_string_contains() {
    case "$1" in
        *"$2"*) return 0 ;;
    esac
    _fail "the text does not contain $2"
}

assert_string_lacks() {
    case "$1" in
        *"$2"*) _fail "the text contains $2 and should not" ;;
    esac
}

# assert_dir_empty <dir>: the directory exists and holds nothing.
#
# The pair to `assert_file_exists` for a generator's output: a systemd generator
# directory that is present but empty says the generator ran and produced nothing,
# which is a different fact from one that was never created, and only one of them
# is a defect.
assert_dir_empty() {
    [ -d "$1" ] || _fail "$1 does not exist"
    local entries
    entries=$(ls -A "$1" 2>/dev/null | wc -l)
    [ "$entries" = 0 ] || _fail "$1 holds $entries entries and should hold none"
}

# A ferm rule is a line that starts with "[ ", so the count of rules is the count
# of such lines and the absence of a rule is not the absence of the word.
assert_no_firewall_rule() {
    if grep -qE '^\[ ' "$1"; then
        _fail "$1 carries a firewall rule and should not"
    fi
}

assert_rule_count() {
    local count
    # `grep -c` exits 1 when it counts ZERO, and a rules-less file is a real
    # state (a host with no service yet) rather than an error — so the count is
    # taken with the status ignored, and the comparison below is what decides.
    # Same shape as `assert_file_lacks`: an empty result is not a failure of
    # the helper, it is the answer.
    count=$(grep -vE '^[[:space:]]*(#|$)' "$1" | grep -cE '^[[:space:]]+(jump|proto|mod|ip|if|daddr|iif) ' || true)
    [ "$count" = "$2" ] || _fail "$1 carries $count rules, expected $2"
}

# assert_file_lacks <path> <text>: a key that must be absent, which is how
# "the gate table is omitted rather than written as a verdict" is checked.
# Comments are excluded: a unit explaining why it lacks a directive names it.
#
# **The producer is captured, and the reason is a measurement.** The filter was
# a pipeline into `grep -q`, and `grep -q` exits at its first match — so the
# producer got SIGPIPE while it was still writing, `pipefail` turned that into
# exit 141, and the pipeline's status was the SIGPIPE rather than the match.
# The consequence was silent and total: **the assertion could not fail on a
# file bigger than one pipe buffer.** Measured on a runbook in this tree
# (86,716 bytes, 1,497 filtered lines): the string was
# present at byte 1,156 and the helper reported it absent. A negative
# assertion that cannot fail is not a weak assertion, it is no assertion at
# all, and it was silent about that.
#
# **And `grep -v` exits 1 when it filters EVERYTHING out.** A file that is all
# comments — a rendered firewall file with no rules in it yet, which is exactly
# what a host with no grants and no services has — leaves the filter with
# nothing to print, so `grep -vE` exits 1, the assignment takes that status,
# and under `set -e` the whole SUITE dies on a file it was only inspecting.
# Measured: `t160-grants.sh` failed at this line with
# `error: failed at line 311: grep -vE … (exit 1)` and named no assertion at
# all, because the assertion never ran. **An empty filter is not an error and
# it is not a match**, so exit 1 is tolerated below and exit >1 is not.
#
# **A missing file fails.** Absence of the file itself is `assert_file_missing`'s
# claim; passing on a missing file hid suites asserting on files that were not
# there at all.
#
# `-a` into a scratch file: a binary's `grep -v` answer is stderr-only, so a
# captured filter passes vacuously; exit 2 means it could not be searched.
assert_file_lacks() {
    if [ ! -e "$1" ]; then
        _fail "$1 is not there, so it cannot be searched for $2"
        return 1
    fi
    if [ ! -f "$1" ]; then
        _fail "$1 is not a regular file, so it cannot be searched for $2"
        return 1
    fi
    local filtered status=0
    filtered=$(mktemp) || { _fail "mktemp failed, so $1 could not be searched"; return 1; }
    grep -a -vE '^[[:space:]]*(#|;)' -- "$1" >"$filtered" || status=$?
    if [ "$status" -gt 1 ]; then
        rm -f "$filtered"
        _fail "$1 could not be searched for $2 (grep exit $status)"
        return 1
    fi
    if grep -aqF -- "$2" "$filtered"; then
        rm -f "$filtered"
        _fail "$1 names $2 and should not"
        return 1
    fi
    rm -f "$filtered"
}

assert_executable() {
    [ -x "$1" ] || _fail "$1 is not executable"
}

# assert_elf <path>: the file is an ELF object, which is what separates a program
# from an archive that was installed under a program's name.
#
# The executable bit does not: an XZ file named `podlet` and made 0755 is
# present, is executable, and is not a program, and that is the state a fetch
# without an unpack step leaves behind. Four bytes at offset 0 is the whole
# distinction, so it is read with `od` rather than guessed at from a `file` that
# a minimal image may not carry.
assert_elf() {
    local magic
    magic=$(od -An -N4 -tx1 -- "$1" 2>/dev/null || true)
    [ "$magic" != "" ] || _fail "$1 is not there, so it is not an ELF object"
    magic=${magic//[[:space:]]/}
    [ "$magic" = "7f454c46" ] || _fail "$1 starts with 0x$magic, which is not an ELF header"
}

# assert_verbs <program> <expected...>: the verbs --help lists are the verbs the
# spec lists, and nothing else. assert_subcommands is the same assertion one
# level down, for `weedr service` and the rest.
assert_verbs() {
    _assert_verb_set "$1" "${@:2}"
}

assert_subcommands() {
    _assert_verb_set "$1 $2" "${@:3}"
}

_assert_verb_set() {
    local path=$1
    shift
    local found expected
    found=$(_verbs_of "$path")
    expected=$(printf '%s\n' "$@" | sort | tr '\n' ' ')
    [ "$found" = "$expected" ] || _fail "$path lists [$found], expected [$expected]"
}

# **The first `{verb list}` block is taken by capture, not by `grep -o | head`.**
# `head -n 1` exits after its first line, so `grep -o` is still writing when the
# pipe closes, takes SIGPIPE, and `pipefail` makes the whole assignment exit
# 141 — a false red that ends the suite on a help output that is perfectly
# readable. Captured first, the first block is a parameter expansion, and every
# reader left in the pipeline reads to the end of its input. A help that names
# no block fails here: an unreadable help is not a program with no verbs.
_verbs_of() {
    local path=$1
    set -- $path
    run "$@" --help
    [ "$GUARDEN_EXIT" = 0 ] || _fail "$path --help exited $GUARDEN_EXIT"
    local blocks first
    blocks=$(grep -o '{[^}]*}' "$GUARDEN_STDOUT" || true)
    first=${blocks%%$'\n'*}
    [ -n "$first" ] || {
        _fail "$path --help names no {verb list}"
        return 1
    }
    printf '%s\n' "$first" |
        tr -d '{}' |
        tr ',' '\n' |
        sed 's/ (.*//' |
        tr -d ' ' |
        grep -v '^$' |
        sort |
        tr '\n' ' '
}

# assert_only_alias_rm <program> [group...]: the only parenthesised token in any
# help is `(rm)`. Any second alias, on any verb, would render as its own
# parenthesised token, so this is the whole of "no other verb has one".
assert_only_alias_rm() {
    run "$@" --help
    [ "$GUARDEN_EXIT" = 0 ] || _fail "$* --help exited $GUARDEN_EXIT"
    local token
    # `|| true` because `grep -oE` exits 1 when it matches nothing, and the ERR
    # trap fires for it — measured, and the location is the part worth writing
    # down: the trap runs **inside the process substitution's own subshell**
    # (`BASHPID` differs from the parent's), because `set -E` makes ERR inherited
    # there. The suite still passed, since the substitution's status is discarded
    # — so a GREEN run printed `error: failed at line 363: sort -u (exit 1)` once
    # per call, thirteen times, which reads as thirteen failures.
    #
    # `|| true` is what stops it: a command followed by `||` is not the final
    # command in the list, so neither `set -e` nor the ERR trap fires for it.
    # Measured both ways — with the `|| true` there is no trap line, without it
    # there is. The assertion is unchanged: no parenthesised token means no
    # violation, which is what an empty input to the loop already expressed.
    while read -r token; do
        [ -n "$token" ] || continue
        [ "$token" = "(rm)" ] || _fail "$* --help shows the alias $token; only remove has one"
    done < <(grep -oE '\([A-Za-z][A-Za-z-]*\)' "$GUARDEN_STDOUT" | sort -u || true)
}

# --- the mutator's host, staged -----------------------------------------------
#
# `GUARDEN_PREFIX` relocates every path the programs use, and a suite that must
# not touch the VM's own /etc/guarden, /var/lib/guarden or /etc/snapper stages
# one instead. It does not relocate the host's *identity* databases, because it
# cannot: `useradd` writes the machine's /etc/passwd and a program reading
# `$GUARDEN_PREFIX/etc/passwd` is reading another database than the one it was
# promised. See guarden/paths.py for why a single prefix is a poor candidate for
# widening authority.

# guarden_prefix: stage a host and point the programs at it. A staged host is
# guarden's own tree and nothing else: `/etc/guarden`, `/var/lib/guarden`,
# `/etc/snapper`, `/etc/containers/systemd/users`, and the two sysctl values a
# host invariant is checked against.
#
# **No identity is staged, and that is the rule rather than an omission.** There is
# no `/etc/passwd`, `/etc/group`, `/etc/subuid` or `/etc/subgid` here, because a real
# `useradd` writes the machine's four and a program that reads `$GUARDEN_PREFIX/etc/passwd`
# is reading a different database from the one it just asked to be written to. A suite
# that stages those files *and* lets a real tool create a service user asserts against two
# databases and is about neither: `weedr service ingest` created `qapp-production` on the
# machine, read back the staged file, found nothing, and reported "qapp-production was
# created but is not in <staged>/etc/passwd" — which is a true sentence about two
# databases rather than a fact about a service.
#
# So a suite that needs real identity — a real `useradd`, a real uid, a real
# `/etc/subuid` range — sets `GUARDEN_PREFIX=/` and drives the machine's own tools, the
# way `t20-*`, `t30-*`, `t40-untrusted`, `t70-*` and `t130-*` do (ticket 35: "a suite
# that needed a staged host gets a real one"). A suite that stages one has no `useradd`
# in its path, so it is not testing identity and does not get a pretend database to make
# it look as though it were. `guarden/paths.py` is why one prefix is a poor candidate for
# widening authority.
guarden_prefix() {
    GUARDEN_HOST=${1:-$GUARDEN_FIXTURES/host}
    mkdir -p "$GUARDEN_HOST/etc/guarden/services" "$GUARDEN_HOST/etc/snapper/configs"
    mkdir -p "$GUARDEN_HOST/var/lib/guarden/services" "$GUARDEN_HOST/var/lib/guarden/registry"
    mkdir -p "$GUARDEN_HOST/var/lib/guarden/removed" "$GUARDEN_HOST/var/lib/guarden/staging"
    mkdir -p "$GUARDEN_HOST/var/lib/guarden/shared" "$GUARDEN_HOST/run/guarden/locks"
    mkdir -p "$GUARDEN_HOST/etc/containers/systemd/users" "$GUARDEN_HOST/proc/sys/net/ipv4"
    mkdir -p "$GUARDEN_HOST/proc/sys/net/ipv6/conf/all" "$GUARDEN_HOST/etc/snapper/configs"
    printf '%s\n' '1' >"$GUARDEN_HOST/proc/sys/net/ipv6/conf/all/disable_ipv6"
    printf '%s\n' '1024' >"$GUARDEN_HOST/proc/sys/net/ipv4/ip_unprivileged_port_start"
    chmod 0750 "$GUARDEN_HOST/var/lib/guarden/registry"
    export GUARDEN_PREFIX="$GUARDEN_HOST"
}

# stage_config <fixture>: the environment table under test.
stage_config() {
    cp "$GUARDEN_ROOT/fixtures/$1" "$GUARDEN_PREFIX/etc/guarden/guarden.toml"
    getent group guarden >/dev/null 2>&1 || groupadd --system guarden
    chmod 0640 "$GUARDEN_PREFIX/etc/guarden/guarden.toml"
    chown root:guarden "$GUARDEN_PREFIX/etc/guarden/guarden.toml"
}

# ensure_accounts: the guarden and operator accounts every suite that installs or
# renders needs. One helper rather than the nine copies this had, because a suite
# that creates only the GROUP dies on `KeyError: 'guarden'` (the renderer reads the
# user's uid) and one that omits the account entirely dies on the firewall refusing
# to render: "there is no 'operator' account, and it is the uid the edge's API accept
# set names". useradd exits 9 when the GROUP exists and -g was not given, so the
# group is created first — that mistake was in three suites at once.
# _ensure_account <name> <group> [useradd args]: the account, or a message that
# says which account and why.
#
# **Every account this helper claims to have made is then looked for.** The
# guard above each `useradd` asks `id`, and `useradd` asks `/etc/passwd` with its
# own duplicate check; the two can disagree, and this helper used to let them.
# Measured on a cut runner: `id -u guarden` said "no such user" while `useradd`
# exited 9 ("already exists"), so a suite died on its FIRST line with a bare
# exit code and no account, which reads as a suite defect and was not one.
# `purge` two hundred lines up asserts every promise it makes; this is the same
# promise and the same assertion.
#
# The useradd arguments are the caller's, not this helper's: `guarden` is a
# system account with no home, `operator` is a login account with one, and a
# helper that decided either would be wrong about the other.
_ensure_account() {
    local name=$1 group=$2
    shift 2
    getent group "$group" >/dev/null 2>&1 || groupadd --system "$group"
    id -u "$name" >/dev/null 2>&1 && return 0
    # Exit 9 is the NAME being taken while `id` could not resolve it — a
    # half-created account, or a passwd line glibc skips and useradd's own check
    # does not. Tolerating it here leaves that state to fail later as a KeyError
    # in the renderer, so it is named where it happened.
    if ! useradd "$@" --gid "$group" "$name" 2>/dev/null; then
        if ! id -u "$name" >/dev/null 2>&1; then
            _fail "ensure_accounts: cannot create the '$name' account — its name is taken but 'id -u $name' cannot resolve it"
            return 1
        fi
    fi
}

ensure_accounts() {
    _ensure_account guarden guarden --system --no-create-home --shell /usr/sbin/nologin
    _ensure_account operator operator --create-home --shell /bin/bash
}

# stage_poke <project> <sha>: a poke's staged tree, where guarden itself puts it.
stage_poke() {
    mkdir -p "$GUARDEN_PREFIX/var/lib/guarden/staging/$1/$2"
    cp -r "$GUARDEN_ROOT/fixtures/projects/$1/." "$GUARDEN_PREFIX/var/lib/guarden/staging/$1/$2/"
}

# install_pinned_converter: the pinned podlet release, installed into this suite's
# staged host by the phase that owns the fetch.
#
# A suite that feeds a `compose.yaml` to the renderer needs a converter, and the
# renderer resolves it at the pinned path under `GUARDEN_PREFIX` rather than on
# PATH — the fetch is digest-verified, and a PATH lookup would run whatever a
# repository put first on the renderer's path (spec 6.3). There is no
# second way to get one: no stand-in and nothing on `PATH`, no
# hand-copied binary, and no flag that skips the digest. So this seeds the record
# this repository ships and runs `soil packages --apply`, which fetches, compares
# the artefact's digest before it unpacks anything, and installs the one member
# named `podlet`.
#
# The phase is asked for the converter and not for a converged host, so the exit
# is 0 or 1 and only a 2 would be a refusal: a package that would not install is
# drift on a throwaway machine, and the item this suite needs is not that one. The
# ELF header and the answer are asserted because "the file exists" is the state the
# pin exists to prevent; `t20-podlet.sh` is where that claim is the whole subject.
install_pinned_converter() {
    install -D -m 0644 "$GUARDEN_ROOT/src/guarden/templates/podlet.release" \
        "$GUARDEN_PREFIX/etc/guarden/podlet.release"
    run soil packages --apply
    assert_not_rejected
    assert_elf "$GUARDEN_PREFIX/usr/lib/guarden/bin/podlet"
    run_installed "$GUARDEN_PREFIX/usr/lib/guarden/bin/podlet" --version
    assert_exit 0
    assert_stdout_has "podlet"
}

# assert_mode and assert_owner: the mode table in spec 2.1 is a set of claims a
# test has to be able to point at, and `stat` is how it is pointed at. The VM
# runs as root, so `chown` is a real one and the owner is a real fact.
assert_mode() {
    local actual
    actual=$(stat -c %a "$1")
    if [ "$actual" != "${2#0}" ]; then
        _fail "$1 is mode $actual, not $2"
    fi
}

assert_owner() {
    local actual
    actual=$(stat -c %U:%G "$1")
    if [ "$actual" != "$2" ]; then
        _fail "$1 is owned by $actual, not $2"
    fi
}

assert_link() {
    local found
    found=$(readlink "$1")
    if [ "$found" != "$2" ]; then
        _fail "$1 points at $found, not $2"
    fi
}

# ---- real-host state -------------------------------------------------------
#
# These assert what the machine actually holds. They replace the call-log
# helpers, which could only ask a fake what it had been asked to do: a call log
# records an intent, and these record an outcome. Every one of them runs inside
# the LXD VM against the real tool.

# assert_passwd <name> / assert_no_passwd <name>: a system account.
assert_passwd() {
    getent passwd "$1" >/dev/null 2>&1 || _fail "no passwd entry for $1"
}
assert_no_passwd() {
    if getent passwd "$1" >/dev/null 2>&1; then
        _fail "passwd entry for $1 exists: $(getent passwd "$1")"
    fi
}

# assert_passwd_field <name> <field> <expected>: 1-indexed colon field.
assert_passwd_field() {
    local actual
    actual=$(getent passwd "$1" | cut -d: -f"$2")
    if [ "$actual" != "$3" ]; then
        _fail "passwd field $2 of $1 is '$actual', not '$3'"
    fi
}

assert_group() {
    getent group "$1" >/dev/null 2>&1 || _fail "no group entry for $1"
}
assert_no_group() {
    if getent group "$1" >/dev/null 2>&1; then
        _fail "group entry for $1 exists"
    fi
}

# assert_subid <file> <user> <start> <count>: the delegated range is the fact,
# not the flag that was supposed to produce it.
assert_subid() {
    local line
    line=$(grep "^$2:" "$1" 2>/dev/null | tail -1)
    if [ "$line" != "$2:$3:$4" ]; then
        _fail "$1 has no line '$2:$3:$4' (found: ${line:-none})"
    fi
}

# assert_no_subid <file> <user>
assert_no_subid() {
    if grep -q "^$2:" "$1" 2>/dev/null; then
        _fail "$1 still carries a range for $2: $(grep "^$2:" "$1")"
    fi
}

# assert_subvolume <path> / assert_no_subvolume <path>
assert_subvolume() {
    btrfs subvolume show "$1" >/dev/null 2>&1 \
        || _fail "$1 is not a btrfs subvolume"
}
assert_no_subvolume() {
    if btrfs subvolume show "$1" >/dev/null 2>&1; then
        _fail "$1 is a btrfs subvolume and should not be"
    fi
}

# assert_property <path> <key> <value>: `btrfs property get` is how the box
# reports a subvolume's own properties, and `ro` is the one a clone has to have
# cleared. btrfs does not make a snapshot read-only, so asking is a real
# question with a real answer.
#
# The answer is `<key>=<value>` — `btrfs property get <path> ro` prints `ro=false`
# and not `false` — so the key is part of what is compared. Comparing the bare
# value asked a question the tool does not answer, and it failed on a machine that
# had done the right thing.
assert_property() {
    local actual
    actual=$(btrfs property get "$1" "$2" 2>/dev/null || true)
    if [ "$actual" != "$2=$3" ]; then
        _fail "$1 has $2='${actual:-unreadable}', not '$2=$3'"
    fi
}

# assert_unit_not_active <user> <unit>: the user manager's own answer. A unit
# that is not running is the outcome of a stop whatever order the stop and the
# start were issued in, so this is the form of "the units were stopped before the
# volumes moved" that a machine can report.
#
# A deleted user answers `unknown`, which is also not running, and that is
# correct rather than convenient: a unit belonging to a user the machine has never
# heard of cannot be running.
assert_unit_not_active() {
    local state
    state=$(systemctl --user --machine "$1@" is-active "$2" 2>/dev/null || true)
    [ "$state" != active ] || _fail "$2 is $state in $1's user manager"
}

# assert_snapper_config <config> <key> <value>
assert_snapper_config() {
    local actual
    actual=$(snapper -c "$1" get-config 2>/dev/null | awk -F'|' -v k="$2" '
        $1 ~ "^[[:space:]]*"k"[[:space:]]*$" {gsub(/[[:space:]]/,"",$2); print $2}')
    if [ "$actual" != "$3" ]; then
        _fail "snapper config $1: $2 is '$actual', not '$3'"
    fi
}

assert_no_snapper_config() {
    if snapper -c "$1" get-config >/dev/null 2>&1; then
        _fail "snapper configuration $1 exists and should not"
    fi
}

# snapper_configs_of <service>...: the configuration files whose SUBVOLUME is in
# those trees — `snapper list-configs` named none of them when they existed as files.
#
# **The moved volume counts too.** `weedr service remove` does not destroy a
# volume: it RENAMES it to `/var/lib/guarden/removed/<service>/<when>/<volume>`
# and leaves the configuration in place, for `soil storage` to remove. The
# configuration still records the OLD path — `os.rename` moves the directory
# entry and nothing rewrites the configuration's `SUBVOLUME` (snapper refuses
# that key outright), so this arm is not what finds the configuration; it is
# what finds a volume that a `remove` moved out of the tree this walk
# otherwise sees. A name that survived is the whole defect ticket 354
# measured.
snapper_configs_of() {
    local path name subvolume service
    for path in /etc/snapper/configs/*; do
        [ -f "$path" ] || continue
        name=${path##*/}
        if ! subvolume=$(snapper --no-dbus -c "$name" get-config 2>/dev/null \
            | awk -F'|' 'tolower($1) ~ /subvolume/ {gsub(/[[:space:]]/, "", $2); print $2}'); then
            return 1
        fi
        [ -n "$subvolume" ] || continue
        for service in "$@"; do
            case "$subvolume" in
                "/var/lib/guarden/services/$service/"*|\
                "/var/lib/guarden/removed/$service/"*)
                    printf '%s\n' "$name"
                    break
                    ;;
            esac
        done
    done
}

# _snapper_registry: the file carrying SNAPPER_CONFIGS, whichever path the
# distribution uses. Debian and Ubuntu keep it in /etc/default/snapper; Fedora
# and Arch in /etc/sysconfig/snapper.
_snapper_registry() {
    local path
    for path in /etc/default/snapper /etc/sysconfig/snapper; do
        [ -f "$path" ] && { printf '%s\n' "$path"; return 0; }
    done
    return 1
}

# _snapper_unregister <name>: take a name out of SNAPPER_CONFIGS.
#
# **The directory is not the whole of the state.** Measured on this golden: a
# name left in SNAPPER_CONFIGS with no file under /etc/snapper/configs is
# invisible to `snapper list-configs`, and the NEXT `create-config` answers
# "Creating config failed (config already exists)." — which is the exact failure
# this teardown exists to prevent. So a name is always removed from the registry,
# not merely from the directory.
_snapper_unregister() {
    local file kept name
    file=$(_snapper_registry) || return 1
    kept=''
    for name in $(
        sed -n 's/^SNAPPER_CONFIGS="\{0,1\}\([^"]*\)"\{0,1\}.*/\1/p' "$file"
    ); do
        [ "$name" = "$1" ] || kept="${kept:+$kept }$name"
    done
    sed -i "s|^SNAPPER_CONFIGS=.*|SNAPPER_CONFIGS=\"${kept}\"|" "$file"
}

# remove_snapper_configs <service>...: before the trees, because `delete-config`
# refuses once the subvolume is gone. It also stops at the file after a `set-config`
# (measured: rc=0, `.snapshots` and the daemon's entry gone, the file left), and
# removing the file alone leaves the daemon naming it — so both halves, in this order.
#
# **`delete-config` failing is not ignorable.** It fails when the subvolume is
# already gone, and swallowing that left the name registered while the file was
# removed — the divergence `assert_no_snapper_configs` could not see. The
# registry is cleared for the name either way, so the teardown leaves one state
# rather than two.
remove_snapper_configs() {
    local names config
    names=$(snapper_configs_of "$@") || return 1
    for config in $names; do
        snapper --config "$config" delete-config >/dev/null 2>&1 || :
        _snapper_unregister "$config" || :
        rm -f "/etc/snapper/configs/$config"
    done
}

# assert_no_snapper_configs <service>...: the teardown's promise.
#
# Two states, because one check cannot see the other. The directory walk catches
# a configuration file that survived; the registry check catches a NAME that
# survived with no file, which `list-configs` hides and `create-config` refuses.
#
# **It RETURNS non-zero when it reports a failure.** A helper that prints an
# error and returns 0 is a helper whose caller cannot act on it: `purge` calls
# this with `|| failed=1`, and a `return 0` there makes that line dead code --
# the promise is printed and nothing fails. Measured: the `_fail` calls are
# inside an `if` body and inside a `||` list, so neither one is the function's
# last command, and the function returned 0 with the error on stderr.
assert_no_snapper_configs() {
    local names file name orphan='' failed=0
    names=$(snapper_configs_of "$@") \
        || { _fail "snapper could not be asked, so no configuration can be ruled out for: $*"; failed=1; }
    if [ -n "$names" ]; then
        _fail "snapper configuration(s) left after the purge: $(printf '%s ' $names)"
        failed=1
    fi
    if file=$(_snapper_registry); then
        for name in $(
            sed -n 's/^SNAPPER_CONFIGS="\{0,1\}\([^"]*\)"\{0,1\}.*/\1/p' "$file"
        ); do
            [ -e "/etc/snapper/configs/$name" ] || orphan="${orphan:+$orphan }$name"
        done
        if [ -n "$orphan" ]; then
            _fail "snapper configuration name(s) still registered with no file, so a later create-config will refuse them: $orphan"
            failed=1
        fi
    fi
    [ "$failed" = 0 ] || return 1
    return 0
}

# _remove_service_tree <path>: a service's tree, gone -- subvolumes and all.
#
# **A btrfs subvolume is DELETED, not removed.** `rm -rf` on one leaves the
# subvolume itself behind and the filesystem's accounting of it wrong, and it
# fails outright on a subvolume carrying a read-only snapshot -- the
# `.snapshots` subtree snapper owns, which is inside every `state` volume.
# Measured: `rm: cannot remove '.../data/.snapshots/1/snapshot/file': Read-only
# file system`, rc=1, and the tree survives.
#
# The product deletes a subvolume with btrfs's own ioctl
# (`src/guarden/clone.py`, `_remove_clone`), and a teardown that cannot
# delete a service's volume leaves the whole service behind -- which is the
# defect this whole change exists to end.
#
# **The subvolumes are found by the LAYOUT, not by parsing a listing.** A
# service's tree holds its volumes at `<tree>/state/<vol>` and
# `<tree>/bulk/<vol>`, and an instance's at
# `<tree>/instances/<ref>/{state,bulk}/<vol>` (`src/guarden/paths.py`,
# `paths.volume`; the tree is built in `src/guarden/service.py`). The
# `state` and `bulk` directories are themselves plain directories, so the
# volumes under them are the subvolumes -- and the `.snapshots` subtree
# inside a `state` volume is snapper's, removed with it.
_remove_service_tree() {
    local root=$1 volume
    [ -e "$root" ] || return 0
    for volume in "$root"/state/* "$root"/bulk/* \
        "$root"/instances/*/state/* "$root"/instances/*/bulk/*
    do
        [ -e "$volume" ] || continue
        btrfs subvolume delete "$volume" >/dev/null 2>&1 || :
    done
    rm -rf "$root"
}

# purge <service>...: take a service off the machine, whole.
#
# **This is the ONE copy of the mechanism, lifted out of the suites that each
# carried their own (ticket 357).** Five suites held a local `purge()` and the
# copies had drifted into three variants; the full form is this one, and the
# weaker ones are superseded by it.
#
# The paths are inlined rather than taken from a suite-local `registry` or
# `creds` variable, because `lib.sh` defines neither and a helper that
# depended on one would only work in the suites that happened to set it.
#
# The order is load-bearing:
#
#   1. **The credential trigger is held while the trees are removed.** Deleting
#      a creds blob starts `guarden-creds.path`, which runs `podman secret
#      create` as every service that still has one, inside that service's own
#      `home` — the tree this loop is deleting. The collision is a race and
#      does not reproduce on demand, so the removal is retried. The unit is put
#      back only if this purge found it running.
#   2. **The snapper configurations go before the trees**, because
#      `snapper delete-config` refuses once the subvolume is gone.
#   3. **The registry entry goes with the tree**, because the route-host
#      allocator reads every registry to decide who holds a host: a leftover
#      registry entry keeps the host claimed and the next suite that wants it
#      is refused.
#
# A teardown that cannot remove the tree is a FAILURE, not a line in the log:
# a `home` left behind reached whoever got the machine next and failed an
# assertion there about something else (ticket 329).
purge() {
    local failed=0 service attempt path_was_active=0
    local -a paths
    if systemctl is-active --quiet guarden-creds.path; then
        path_was_active=1
    fi
    systemctl stop guarden-creds.path guarden-creds-boot.service >/dev/null 2>&1 || :
    remove_snapper_configs "$@" || failed=1
    for service in "$@"; do
        paths=(
            "/etc/guarden/services/$service"
            "/etc/guarden/creds/$service"
            "/var/lib/guarden/registry/$service.toml"
            "/var/lib/guarden/shared/$service"
            "/var/lib/guarden/edge/basicauth/$service.htpasswd"
            "/var/lib/guarden/edge/dynamic/$service.yml"
        )
        # **A btrfs subvolume is DELETED, not removed.** `rm -rf` on one leaves
        # the subvolume itself behind and the filesystem's accounting of it
        # wrong, and it fails outright on a subvolume carrying a read-only
        # snapshot (the `.snapshots` subtree snapper owns) -- measured: `rm:
        # cannot remove '.../data/.snapshots/1/snapshot/file': Read-only file
        # system`. The product deletes a subvolume with btrfs's own ioctl
        # (`src/guarden/clone.py`, `_remove_clone`), and a teardown that
        # cannot delete a service's volume leaves the whole service behind.
        _remove_service_tree "/var/lib/guarden/services/$service" || failed=1
        _remove_service_tree "/var/lib/guarden/removed/$service" || failed=1
        # A process may still be exiting (`podman` on its way out from a
        # materialise), so the removal is retried before it is called a
        # failure.
        attempt=0
        until rm -rf "${paths[@]}"; do
            attempt=$((attempt + 1))
            if [ "$attempt" -ge 3 ]; then
                failed=1
                break
            fi
            sleep 1
        done
        userdel "$service" >/dev/null 2>&1 || :
    done
    if [ "$path_was_active" = 1 ]; then
        systemctl start guarden-creds.path >/dev/null 2>&1 || :
    fi
    assert_no_snapper_configs "$@" || failed=1
    # **The promise is ASSERTED, not assumed.** A teardown that removes what it
    # knows about and says nothing about what it did not is the same shape as
    # the defect this helper exists to end: a service that survives the run
    # reaches whoever got the machine next and fails an assertion there about
    # something else. So each of this purge's own names is checked, in the
    # places a service of that name lives.
    #
    # **The check is per NAME and not per DIRECTORY.** A directory-wide check
    # would fail a suite that ran on a machine where another suite's service
    # was still there -- which is the very contamination this work ends, and
    # not a fact about this purge. A name that survives is this purge's
    # failure; a name this purge never touched is not.
    local service path
    for service in "$@"; do
        for path in \
            "/var/lib/guarden/services/$service" \
            "/etc/guarden/services/$service" \
            "/etc/guarden/creds/$service" \
            "/var/lib/guarden/registry/$service.toml" \
            "/var/lib/guarden/shared/$service" \
            "/var/lib/guarden/removed/$service" \
            "/var/lib/guarden/edge/basicauth/$service.htpasswd" \
            "/var/lib/guarden/edge/dynamic/$service.yml"
        do
            if [ -e "$path" ]; then
                _fail "$path survived the purge of $service"
                failed=1
            fi
        done
    done
    [ "$failed" = 0 ] || { _fail "purge could not remove every path of: $*"; return 1; }
}

# assert_no_service_left <service>...: the machine carries no service of these
# names.
#
# **It takes NAMES, and it is per name and not per directory.** A directory-wide
# check would fail a suite that ran on a machine where ANOTHER suite's service
# was still there -- which is the very contamination this work ends, and not a
# fact about this suite. A name that survives is this suite's failure; a name
# this suite never touched is not. Sixty other suites create services and have
# no teardown at all, so a machine-wide check would make these three fail
# before their own first assertion, for a leftover that is not theirs.
#
# `root` is snapper's own configuration and belongs to no service, so it
# stays; every other configuration is a service's.
assert_no_service_left() {
    local failed=0 service config
    for service in "$@"; do
        for config in "/var/lib/guarden/services/$service" \
            "/etc/guarden/services/$service" \
            "/etc/guarden/creds/$service" \
            "/var/lib/guarden/registry/$service.toml" \
            "/var/lib/guarden/shared/$service" \
            "/var/lib/guarden/removed/$service"
        do
            if [ -e "$config" ]; then
                _fail "$config survived the suite"
                failed=1
            fi
        done
    done
    # The snapper configuration of a name this suite created, and no other
    # name's: `snapper_configs_of` asks which configurations point into this
    # service's trees, so a configuration left under another service's name is
    # not this suite's business.
    assert_no_snapper_configs "$@" || failed=1
    [ "$failed" = 0 ] || return 1
    return 0
}

# assert_dpkg <pkg> / assert_no_dpkg <pkg>: what a converge actually installed.
assert_dpkg() {
    local state
    state=$(dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null || true)
    [ "$state" = installed ] || _fail "package $1 is '${state:-absent}', not installed"
}
assert_no_dpkg() {
    if [ "$(dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null || true)" = installed ]; then
        _fail "package $1 is installed and should not be"
    fi
}

# ---- the value is the answer, the exit code is the tool's convention ---------
#
# Every helper below asks a real system tool a question whose **answer is the
# stdout**, and the answer and the exit code disagree by design: `systemctl
# is-enabled` prints `disabled` and exits **1**, prints `static` and exits 0, and
# exits **4** for a unit that is not there; `dpkg-query -W` exits 1 for a package
# that is not installed, which is exactly the case `assert_dpkg` exists to report.
# So the substitution carries `|| true` and the *value* is compared.
#
# It is not a style choice. A suite runs `set -e`, and a command substitution
# whose command exits non-zero fails the assignment — and because the tool's own
# diagnostics are redirected into the substitution, the ERR trap fires inside the
# subshell where they are discarded, so the suite **dies with no message at all**.
# That is how `tests/t20-storage.sh` came to fail on a green assertion: the suite
# reached `assert_not_enabled snapper-cleanup.timer`, the assertion *passed*, and
# the shell died on the exit code of the very command that answered it.

# assert_enabled <unit> / assert_not_enabled <unit>
assert_enabled() {
    local state
    state=$(systemctl is-enabled "$1" 2>/dev/null || true)
    [ "$state" = enabled ] || _fail "unit $1 is '$state', not enabled"
}
assert_not_enabled() {
    local state
    state=$(systemctl is-enabled "$1" 2>/dev/null || true)
    case "$state" in
        enabled | enabled-runtime) _fail "unit $1 is $state and should not be" ;;
    esac
}
assert_active() {
    local state
    state=$(systemctl is-active "$1" 2>/dev/null || true)
    [ "$state" = active ] || _fail "unit $1 is '$state', not active"
}
assert_inactive() {
    local state
    state=$(systemctl is-active "$1" 2>/dev/null || true)
    [ "$state" != active ] || _fail "unit $1 is active and should not be"
}

# assert_linger <user>: loginctl, which only a real systemd answers.
assert_linger() {
    local state
    state=$(loginctl show-user "$1" -p Linger --value 2>/dev/null || true)
    [ "$state" = yes ] || _fail "linger for $1 is '$state', not yes"
}
assert_no_linger() {
    local state
    state=$(loginctl show-user "$1" -p Linger --value 2>/dev/null || true)
    [ "$state" != yes ] || _fail "linger for $1 is enabled and should not be"
}

# assert_supplementary_group <user> <group> / assert_no_supplementary_group
#
# **The group list is captured, and the match is a here-string.** `id -nG | tr |
# grep -qx` is the SIGPIPE shape: `grep -qx` exits at the first match, `id` is
# still writing when the pipe closes, and `pipefail` makes the pipeline 141
# instead of the answer. For the positive assertion that is a false red; for the
# negative one it is a **silent pass on the membership it exists to refuse**,
# because "the pipeline died" and "the group is absent" are the same exit status
# to an `if`. Captured first, there is no producer left to signal.
#
# **A group list that cannot be read is a failure, never an absence.** `id -nG`
# exiting non-zero — no such user, or a death by signal — prints and returns
# non-zero, which is the direction that matters here: an unreadable list is the
# one state in which the negative assertion knows nothing, so it must not answer
# "not a member". The `return` is not `_fail`'s alone on purpose: a caller that
# runs the helper inside an `if` or a `||` list has disabled `set -e` for it,
# and there it would otherwise fall through to the answer.
assert_supplementary_group() {
    local groups
    groups=$(id -nG "$1" | tr ' ' '\n') || {
        _fail "the group list of $1 could not be read"
        return 1
    }
    grep -qxF -- "$2" <<<"$groups" \
        || _fail "$1 is not a member of $2 (members: $(id -nG "$1"))"
}
assert_no_supplementary_group() {
    local groups
    groups=$(id -nG "$1" | tr ' ' '\n') || {
        _fail "the group list of $1 could not be read"
        return 1
    }
    if grep -qxF -- "$2" <<<"$groups"; then
        _fail "$1 is a member of $2 and should not be"
    fi
}

# hide_sysctl <path>: make a knob unreadable, so "could not read" is proven.
#
# The staged prefix holds a plain file, so removing it is safe. Under a real root
# it is a live sysfs knob, and unlinking it is not a thing to attempt as root:
# the stand-in could do it because the file was never a knob.
#
# A bind mount of a **directory** is what makes the read fail. A bind of
# /dev/null does not: reading it returns the empty string rather than raising,
# and an empty value is not "1" either, so the caller would report the knob as
# re-enabled instead of unreadable — a different diagnostic, and the wrong one.
# Reading a directory raises IsADirectoryError, which is an OSError, which is
# the branch this is here to reach.
#
# **The empty directory is bound over the directory that holds the knob, not over
# the knob.** Both other shapes are refused by this kernel, and one of them is
# refused in a way that looks like a pass:
#
# - a new entry inside a knob's own directory: `/proc/sys/net/ipv6/conf/all` is
#   `0555` and does not take one — `mkdir` there answers `No such file or
#   directory`, and the directory a bind mount needs never comes into being;
# - a directory bound onto the knob file itself: `mount: <knob>: mount point is
#   not a directory` — the source and the mountpoint must agree in kind.
#
# So the empty directory comes from the suite's own scratch and is bound over
# `dirname <knob>`; `cat <knob>` then answers `No such file or directory`, which
# is the ENOENT `weedr service list` reports as "could not read".
hide_sysctl() {
    if [ -n "${GUARDEN_PREFIX:-}" ] && [[ "$1" == "$GUARDEN_PREFIX"/* ]]; then
        rm -f "$1"
        return 0
    fi
    local dir knob_dir
    knob_dir=$(dirname "$1")
    dir=$(mktemp -d)
    if mount --bind "$dir" "$knob_dir" 2>/dev/null; then
        rmdir "$dir" 2>/dev/null || true
        return 0
    fi
    rmdir "$dir" 2>/dev/null || true
    return 1
}

# unhide_sysctl <path>: undo hide_sysctl, for the same path it was given.
unhide_sysctl() {
    umount "$(dirname "$1")" 2>/dev/null || true
}

# assert_json <dotted.path> <expected>: one field out of the captured stdout.
#
# The document is copied aside first, because the capture overwrites it. Assert
# the run's exit code before calling this: it replaces GUARDEN_STDOUT with the
# field's value.
assert_json() {
    local path=$1 expected=$2 found
    cp "$GUARDEN_FIXTURES/last-stdout" "$GUARDEN_FIXTURES/target.json"
    if python3 "$GUARDEN_ROOT/tests/jsonfield.py" "$path" <"$GUARDEN_FIXTURES/target.json" \
        >"$GUARDEN_STDOUT" 2>"$GUARDEN_STDERR"; then
        GUARDEN_EXIT=0
    else
        GUARDEN_EXIT=1
    fi
    found=$(cat "$GUARDEN_STDOUT")
    if [ "$found" != "$expected" ]; then
        _fail "$path is $found, expected $expected"
    fi
}

# assert_json_missing <dotted.path>: a field that must not be there, which is
# how "the field set is closed" is checked rather than assumed.
assert_json_missing() {
    local path=$1
    cp "$GUARDEN_FIXTURES/last-stdout" "$GUARDEN_FIXTURES/target.json"
    if python3 "$GUARDEN_ROOT/tests/jsonfield.py" "$path" <"$GUARDEN_FIXTURES/target.json" \
        >/dev/null 2>&1; then
        _fail "$path is a field of this document, and should not be"
    fi
}

# assert_immutable <path> / assert_mutable <path>: `chattr +i` is a filesystem
# attribute, so `lsattr` is what reports one. This is the whole replacement for
# reading `chattr +i <path>` out of a call log: the log recorded the intent, and
# the attribute is the outcome.
#
# The `i` flag is one character in `lsattr`'s output among others, so the first
# field is split and matched exactly rather than grepped for a substring — a
# substring test would read a neighbouring flag as the immutable one.
assert_immutable() {
    local flags
    flags=$(lsattr -d "$1" 2>/dev/null | awk '{print $1}')
    case "$flags" in
        *i*) return 0 ;;
    esac
    _fail "$1 is not immutable (lsattr: ${flags:-unreadable})"
}

assert_mutable() {
    local flags
    flags=$(lsattr -d "$1" 2>/dev/null | awk '{print $1}')
    case "$flags" in
        *i*) _fail "$1 is immutable and should not be" ;;
        *) return 0 ;;
    esac
}

# ---- snapshot state, read the way spec 8.2 says to read it --------------------
#
# `snapper --machine-readable json -c <config> list` renders a snapshot's
# `userdata` as an **object**, so `important` and `guarden` are keys of it. These
# are the replacements for the call-log assertions that asked a stand-in what it
# had been asked to write: a mark is asserted by reading the mark off the
# snapshot, and an unmark by reading its absence. Nothing here parses CSV, because
# the CSV rendering joins the whole map into one comma-joined quoted field and a
# consumer of it ends up string-matching a value it was told was structured.
#
# `--machine-readable` is a **global** option on snapper 0.10.6 and goes before
# the command. This helper and `guarden/snapper.py` are the only two readers in
# the tree, and they were written the same wrong way for the same reason: the
# retired `snapper` stand-in accepted the flag after `list` because the code used
# it, and answered a flat list because the code expected one. The real tool
# refuses the flag in that position and answers an object keyed by the
# configuration's name, so `tests/snapfield.py` is where both are handled.
#
# Every one of these takes the configuration's own name. A service with two
# state volumes has a different number in each, so the name is never derived
# from a service name and a volume name in a test.

# _snapentry <config>: the JSON document for one configuration, kept in a file
# so the assertions below read one list rather than re-asking `snapper` for it.
# Every caller refreshes it: a configuration's snapshot list changes under these
# tests on purpose, and a cached copy from before a `snapper create` would be a
# lie rather than a cache.
_snapentry() {
    mkdir -p "$GUARDEN_FIXTURES"
    if ! snapper --machine-readable json -c "$1" list \
        >"$GUARDEN_FIXTURES/snapper-$1.json" 2>/dev/null; then
        : >"$GUARDEN_FIXTURES/snapper-$1.json"
        return 1
    fi
    return 0
}

# _snapfield <config> <number> <field>: the value, or an empty string when the
# snapshot does not carry it. A missing field is an answer — "the mark is not
# there" — and a missing *snapshot* is a different claim, handled by
# assert_no_snapshot.
_snapfield() {
    _snapentry "$1" || true
    python3 "$GUARDEN_ROOT/tests/snapfield.py" "$1" "$2" "$3" \
        <"$GUARDEN_FIXTURES/snapper-$1.json" 2>/dev/null || true
}

# assert_snapshot_marked <config> <number> <yes|no>: `important` read as a key
# of the userdata object.
#
# **`yes` is exact and `no` means *not marked*, and those are not the same
# question.** `yes` is the value snapper's number cleaner counts, so it has to be
# the literal key. `no` is the absence of that value: the key unset, or set to
# `no`. The two are different on disk and the same to every consumer — the
# cleaner tests for `yes` and nothing else — and the distinction is the machine's:
#
#   - A snapshot `weedr service snapshot` took carries **no userdata at all**.
#     The mutator writes the cleanup tag and the description and stops, so snapper
#     renders `userdata: null` and `important` is unset rather than `no`. The
#     snapshot is unmarked, and it is unmarked by never having been marked.
#   - A snapshot `weedr pin sync` unmarked carries `important=no`, because the
#     reconciler's `modify` wrote it (`snapper unmark` in `guarden/snapper.py`).
#
# A helper that demanded the literal `no` in both places was asserting a value
# snapper only writes when something asks for it, and it read as a defect in the
# mutator. `no` also checks the snapshot is there at all: "unmarked" said of a
# number snapper never issued would be vacuously true, and the whole point of the
# assertion is that a snapshot which **is** wanted carries no mark.
assert_snapshot_marked() {
    local found number
    if [ "$3" = no ]; then
        number=$(_snapfield "$1" "$2" number)
        if [ -z "$number" ]; then
            _fail "configuration $1 has no snapshot numbered $2, so 'unmarked' would say nothing"
        fi
        found=$(_snapfield "$1" "$2" important)
        if [ "$found" = yes ]; then
            _fail "snapshot $1:$2 is marked important=yes and should not be"
        fi
        return 0
    fi
    found=$(_snapfield "$1" "$2" important)
    if [ "$found" != "$3" ]; then
        _fail "snapshot $1:$2 has important='${found:-unset}', not '$3'"
    fi
}

# assert_snapshot_userdata <config> <number> <key> <expected>: the provenance
# key, `guarden=`, which is what says which service wants a snapshot.
assert_snapshot_userdata() {
    local found
    found=$(_snapfield "$1" "$2" "$3")
    if [ "$found" != "$4" ]; then
        _fail "snapshot $1:$2 has $3='${found:-unset}', not '$4'"
    fi
}

# assert_snapshot_lacks_userdata <config> <number> <key>: no such key at all.
assert_snapshot_lacks_userdata() {
    local found
    found=$(_snapfield "$1" "$2" "$3")
    if [ -n "$found" ]; then
        _fail "snapshot $1:$2 has $3='$found' and should not"
    fi
}

# assert_snapshot_tag <config> <number> <cleanup-algorithm>: which of the two
# kinds of snapshot this is. A routine one is `timeline` and lives by the ladder;
# an on-demand one is `number` and is what the marks protect.
assert_snapshot_tag() {
    local found
    found=$(_snapfield "$1" "$2" cleanup)
    if [ "$found" != "$3" ]; then
        _fail "snapshot $1:$2 is tagged $found, not $3"
    fi
}

# assert_snapshot_count <config> <n>: how many snapshots the configuration
# holds, which is what "a routine snapshot was taken" and "no bulk volume was
# snapshotted" both reduce to.
assert_snapshot_count() {
    local found
    found=$(_snapfield "$1" - count)
    if [ "$found" != "$2" ]; then
        _fail "configuration $1 holds ${found:-?} snapshots, not $2"
    fi
}

# assert_newest_snapshot <config> <number>: the newest number snapper issued,
# which is what a fork clones and what the registry records.
assert_newest_snapshot() {
    local found
    found=$(_snapfield "$1" - newest)
    if [ "$found" != "$2" ]; then
        _fail "the newest snapshot in $1 is ${found:-none}, not $2"
    fi
}

# assert_no_snapshot <config> <number>: a number snapper has not issued. A
# record naming one is exactly as unfindable as a flag nobody wrote down.
assert_no_snapshot() {
    _snapentry "$1" || true
    if python3 "$GUARDEN_ROOT/tests/snapfield.py" "$1" "$2" number \
        <"$GUARDEN_FIXTURES/snapper-$1.json" >/dev/null 2>&1; then
        _fail "snapshot $1:$2 exists and should not"
    fi
}

# The pinned converter's release record, at the path `soil packages` reads. A
# suite that renders needs podlet, and podlet's fetch is refused without this
# file — one template in the checkout is the whole of it, so every suite that
# installs it stages the same bytes rather than each carrying a copy.
stage_podlet_release() {
    mkdir -p "${GUARDEN_PREFIX:-}/etc/guarden"
    install -D -m 0644 "$GUARDEN_ROOT/src/guarden/templates/podlet.release" \
        "${GUARDEN_PREFIX:-}/etc/guarden/podlet.release"
}

# The accounts every suite needs, created once at source time rather than by each
# suite that renders or installs. `units.render_units` reads the guarden user's uid
# out of /etc/passwd and the firewall refuses to render without an operator uid for
# the edge's API accept set, so a suite that runs a guarden program and has not
# created them dies on a KeyError that names neither the cause nor the fix. 38
# suites had their own copy of this; one call here is the whole of it.
ensure_accounts

# wait_settled <unit>: block until a unit is neither activating nor deactivating.
# guarden-firewall.service is Type=oneshot with RemainAfterExit=yes, and its
# ExecStop runs `ferm -F`, which blocks while it flushes the chains. A restart
# therefore spends real time in deactivating, and an assertion that reads the
# state the instant the call returns sees 'deactivating' rather than 'active'.
# That is a race in the caller, not a fault in the unit.
wait_settled() {
    local unit="$1" state i
    for i in $(seq 1 300); do
        state=$(systemctl show -p ActiveState --value "$unit" 2>/dev/null || true)
        case "$state" in
            activating | deactivating | reloading) ;;
            *) return 0 ;;
        esac
        sleep 0.1
    done
    _fail "unit $unit is still '$state' after 30s"
}

# apt_waits <args...>: apt-get on a machine whose background services may hold
# the dpkg lock. `apt-get` does not queue for a lock it cannot take -- it exits
# 100 with the lock's name -- and a cut machine can meet a boot-time
# `unattended-upgrades` between the reach of a drift report and the call; one
# did, in `t130-packages.sh`, on 2026-10-12. While another process holds the
# frontend lock this waits for it -- the runner waits for the same lock at boot
# with the same probe, though it reads two locks and does not trust fuser's exit
# alone, which in-guest as root collapses to "free" -- and a failure with the
# lock free is re-run once and its code returned: that is apt's own answer to
# the command.
# The waiting is bounded -- thirty sleeps of two seconds and a final attempt,
# past the runner's measured boot window -- and an upgrade run still in flight
# past that fails the suite, which is the honest report. Twelve seconds was the
# first bound and it was too short: a boot-time `unattended-upgrades` has a
# whole machine's package set to walk, and it reddened `t130-packages` twice in
# one day (rc 100 out of this helper's last call) before the bound was raised.
# `fuser` comes from `psmisc` via `ubuntu-standard`; without it the probe fails
# open and the command simply runs.
apt_waits() {
    local attempt
    for attempt in $(seq 1 30); do
        if apt-get "$@"; then
            return 0
        fi
        fuser -s /var/lib/dpkg/lock-frontend || {
            apt-get "$@"
            return $?
        }
        sleep 2
    done
    apt-get "$@"
}
# ---------------------------------------------------------------------------
# Convergence waits
# ---------------------------------------------------------------------------

# wait_for_firewall [timeout_seconds]
# Poll until `soil firewall --check` reports the rendered set is in force
# (exit 0). Default timeout 60s.
#
# Usage:
#   wait_for_firewall
#   wait_for_firewall 120
wait_for_firewall() {
    local timeout="${1:-60}" i
    for i in $(seq 1 "$timeout"); do
        if soil firewall --check >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    _fail "firewall did not converge after ${timeout}s"
}

# wait_for_port_listen <port> [timeout_seconds]
# Poll until something is listening on <port> (ss -tln). Default timeout 60s.
#
# Usage:
#   wait_for_port_listen "$publication"
#   wait_for_port_listen 20000 30
wait_for_port_listen() {
    local port="$1" timeout="${2:-60}" i
    for i in $(seq 1 "$timeout"); do
        if ss -tln 2>/dev/null | grep -qE "[:.]${port}\b"; then
            return 0
        fi
        sleep 1
    done
    _fail "port $port did not start listening after ${timeout}s"
}

# wait_for_accept_rule [port] [uid] [timeout_seconds]
#   or: wait_for_accept_rule <pattern> [timeout_seconds]
# Poll until the expected accept rule appears in the guarden-svc chain (live
# iptables) or in a rendered firewall file under /etc/guarden/firewall. When
# given a numeric port (and optional uid) it looks for that dport (and uid);
# otherwise the first argument is treated as a grep pattern.
#
# Usage:
#   wait_for_accept_rule "$publication"
#   wait_for_accept_rule "$publication" "$edge_uid"
#   wait_for_accept_rule "mod owner uid-owner 1001 daddr 127.0.0.1" 30
wait_for_accept_rule() {
    local port="" uid="" pattern="" timeout=60
    if [ $# -ge 1 ]; then
        case "$1" in
            ''|*[!0-9]*) pattern="$1"; shift ;;
            *) port="$1"; shift ;;
        esac
    fi
    if [ -n "$port" ] && [ $# -ge 1 ]; then
        case "$1" in
            ''|*[!0-9]*) ;;
            *) uid="$1"; shift ;;
        esac
    fi
    if [ $# -ge 1 ]; then
        timeout="$1"; shift
    fi
    local i dump ok f
    for i in $(seq 1 "$timeout"); do
        ok=0
        dump="$(iptables-legacy -S 2>/dev/null; iptables -S 2>/dev/null)"
        if [ -n "$pattern" ]; then
            if printf '%s\n' "$dump" | grep -q -- "$pattern"; then
                ok=1
            fi
        else
            if printf '%s\n' "$dump" | grep -q "dport ${port}"; then
                if [ -n "$uid" ]; then
                    if printf '%s\n' "$dump" | grep -q "uid-owner ${uid}"; then
                        ok=1
                    fi
                else
                    ok=1
                fi
            fi
        fi
        if [ "$ok" = 0 ]; then
            for f in /etc/guarden/firewall/services/*.conf /etc/guarden/firewall/50-services.conf; do
                [ -f "$f" ] || continue
                if [ -n "$pattern" ]; then
                    if grep -q -- "$pattern" "$f" 2>/dev/null; then
                        ok=1; break
                    fi
                elif grep -q "dport ${port}" "$f" 2>/dev/null; then
                    if [ -n "$uid" ]; then
                        if grep -q "uid-owner ${uid}" "$f" 2>/dev/null; then
                            ok=1; break
                        fi
                    else
                        ok=1; break
                    fi
                fi
            done
        fi
        if [ "$ok" = 1 ]; then
            return 0
        fi
        sleep 1
    done
    _fail "accept rule did not appear after ${timeout}s"
}
