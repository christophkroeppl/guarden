#!/usr/bin/env bash
# Fork, rollback, preview seed, clone and `immutable` follow nothing a service planted.
#
# The service user plants a link in its own tree, or keeps swapping a directory for one
# while the verb runs, and what the link points at is read back. Every target is a marker
# this suite makes under its own directory, or a snapshot of a service it created. A failed
# check is counted and the suite goes on, so one run says which of the cases hold.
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

services=/var/lib/guarden/services
prod=plant-production
svc=plant-staging
tree=$services/$svc
markers=/var/lib/guarden/nofollow-markers
failed=0

check() {
    local what=$1
    shift
    if "$@"; then
        printf 'ok: %s\n' "$what"
    else
        printf 'NOT OK: %s\n' "$what" >&2
        failed=$((failed + 1))
    fi
}

as_service() {
    local user=$1
    shift
    runuser -u "$user" -- env -C /tmp "$@"
}

state_of() {
    find "$markers" -printf '%P %y %m %U:%G\n' | sort
    find "$markers" -type f -exec sha256sum {} + | sort
}
unchanged() {
    state_of >"$GUARDEN_FIXTURES/after"
    diff "$GUARDEN_FIXTURES/before" "$GUARDEN_FIXTURES/after" >&2
}

# refused <path>: exit 1 and one line, which names the path.
refused() {
    if [ "$GUARDEN_EXIT" = 1 ] && [ "$(wc -l <"$GUARDEN_STDERR")" = 1 ] \
        && grep -q '^error: ' "$GUARDEN_STDERR" && grep -qF -- "$1" "$GUARDEN_STDERR"; then
        return 0
    fi
    printf '  exit %s; stderr: %s\n' "$GUARDEN_EXIT" "$(tail -n 3 "$GUARDEN_STDERR")" >&2
    return 1
}
succeeded() {
    [ "$GUARDEN_EXIT" = 0 ] && return 0
    printf '  exit %s; stderr: %s\n' "$GUARDEN_EXIT" "$(tail -n 3 "$GUARDEN_STDERR")" >&2
    return 1
}
holds() { grep -qF -- "$2" "$1"; }
lacks() { ! grep -qsF -- "$2" "$1"; }
missing() { [ ! -e "$1" ] && [ ! -L "$1" ]; }
owned_by() { [ "$(stat -c '%U %a' "$1")" = "$2 700" ]; }
nothing_aside() { [ -z "$(find "$tree" -name '*.replaced.*' -print -quit)" ]; }
workshop_empty() { [ -z "$(ls -A /var/lib/guarden/cloning 2>/dev/null)" ]; }
failed_swap() { [ -s "$1" ] && [ "$(cat "$1")" != 0 ]; }
numbers() { find "$1/.snapshots" -mindepth 1 -maxdepth 1 -printf '%f\n' | sort -n; }

seed_of() {
    python3 -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["seed"])' \
        "/var/lib/guarden/registry/$svc.toml"
}

# plant <user> <path> <points at>, and unplant <path>
plant() { as_service "$1" sh -c "mv '$2' '$2.kept' && ln -s '$3' '$2'" || _fail "no link at $2"; }
unplant() {
    rm -f "$1"
    mv "$1.kept" "$1"
}

# before <word> <user> <shell> <log> <weedr args...>
before() {
    local word=$1 user=$2 shell=$3 log=$4
    shift 4
    run python3 "$GUARDEN_ROOT/tests/swap-before.py" "$word" "$user" "$shell" "$log" -- "$@"
}

staged=/var/lib/guarden/staging/plant/0000001
seed "$staged/.guarden/service.yml" \
    "project: plant" "units: .guarden/quadlet/" "provides:" "  - db" \
    "state:" "  - data" "bulk:" "  - scratch" \
    "scrub:" "  tables:" "    - name: mail"
seed "$staged/.guarden/quadlet/web.container" \
    "[Unit]" "Description=the planted-link container" "" \
    "[Container]" "Image=localhost/plant:latest" \
    "Volume=data:/data" "Volume=scratch:/scratch"
for name in "$prod" "$svc"; do
    run weedr service ingest "$name" --from poke plant@0000001
    assert_exit 0
    as_service "$name" sh -c "echo 'data of $name' >'$services/$name/state/data/data/file'"
done

mkdir -p "$markers/data/.snapshots/1/snapshot/data" "$markers/scratch" "$markers/clone"
for at in "$markers" "$markers/data" "$markers/data/.snapshots/1/snapshot/data" \
    "$markers/scratch" "$markers/clone"; do
    printf 'marker\n' >"$at/file"
done
cp "$markers/file" "$markers/web.container"
chmod -R a+rX "$markers"
state_of >"$GUARDEN_FIXTURES/before"

# --- fork: the target's tree ----------------------------------------------------

file=$tree/state/data/data/file
taken=$(numbers "$services/$prod/state/data")
before_seed=$(seed_of)
for planted in "$tree/state" "$tree/bulk"; do
    plant "$svc" "$planted" "$markers"
    run weedr service fork "$svc"
    check "fork: a link above a volume is refused by name: $planted" refused "$planted"
    check "fork: and what it pointed at is unchanged" unchanged
    unplant "$planted"
done
check "fork: and no snapshot of the source was taken for it" \
    test "$(numbers "$services/$prod/state/data")" = "$taken"
plant "$svc" "$tree/bulk/scratch" "$markers/scratch"
run weedr service fork "$svc"
check "fork: a link in a volume's place is refused by name" refused "$tree/bulk/scratch"
check "fork: and the other volume was not moved" holds "$file" "data of $svc"
unplant "$tree/bulk/scratch"
as_service "$svc" sh -c "mv '$tree/bulk/scratch' '$tree/bulk/scratch.kept'; touch '$tree/bulk/scratch'"
run weedr service fork "$svc"
check "fork: nor is a file in a volume's place" refused "$tree/bulk/scratch"
unplant "$tree/bulk/scratch"

# A rename that fails after the first volume was moved.
chattr +i "$tree/bulk/scratch"
run weedr service fork "$svc"
chattr -i "$tree/bulk/scratch"
check "fork: a volume that cannot be moved is exit 1" test "$GUARDEN_EXIT" = 1
check "fork: and is named" holds "$GUARDEN_STDERR" "$tree/bulk/scratch"
check "fork: and the volume that was moved is back" holds "$file" "data of $svc"
check "fork: and nothing is left aside" nothing_aside
check "fork: and no clone is left behind" workshop_empty
check "fork: and the seed is the old one" test "$(seed_of)" = "$before_seed"
check "fork: and the service has its tree back" owned_by "$tree/state" "$svc"

# --- fork: the source's tree ----------------------------------------------------

source=$services/$prod/state
plant "$prod" "$source" "$tree/state"
run weedr service fork "$svc"
check "fork: a link above the source's volume is refused by name" refused "$source"
unplant "$source"
plant "$prod" "$source/data/.snapshots" "$markers/data/.snapshots"
run weedr service fork "$svc"
check "fork: a link in the place of the source's snapshots is refused" refused \
    "$source/data/.snapshots"
check "fork: and the target is as it was" holds "$file" "data of $svc"
unplant "$source/data/.snapshots"

before snapshot "$prod" "mv '$source' '$source.kept' && ln -s '$markers' '$source'" \
    "$GUARDEN_FIXTURES/swap-fork" service fork "$svc"
check "fork: a swap before btrfs does not turn it aside" succeeded
check "fork: the swap was tried and could not be made" failed_swap "$GUARDEN_FIXTURES/swap-fork"
check "fork: the target has the source's data" holds "$file" "data of $prod"
check "fork: and the source has its tree back" owned_by "$source" "$prod"

# --- a service that never stops swapping ----------------------------------------

swapper='
import os, sys
tree, target = sys.argv[1:]
def attempt(step, *args):
    try:
        step(*args)
    except OSError:
        pass
while True:
    for name in ("state", "bulk"):
        at = os.path.join(tree, name)
        attempt(os.rename, at, at + ".kept")
        attempt(os.symlink, target, at)
        attempt(os.unlink, at)
        attempt(os.rename, at + ".kept", at)
'
as_service "$svc" python3 -c "$swapper" "$tree" "$markers" || true &
swapping=$!
refusals=0
for _ in $(seq 1 12); do
    run weedr service fork "$svc"
    case $GUARDEN_EXIT in
        0) ;;
        1) refusals=$((refusals + 1)) ;;
        *) check "loop: a fork is done or refused" false ;;
    esac
    check "loop: with no traceback" lacks "$GUARDEN_STDERR" Traceback
done
pkill -U "$svc" python3
wait "$swapping"
printf 'MEASURE: %s of 12 forks were refused\n' "$refusals"
for at in "$tree/state" "$tree/bulk"; do
    if [ -e "$at.kept" ]; then
        rm -rf "$at"
        mv "$at.kept" "$at"
    fi
done
check "loop: what the links pointed at is unchanged" unchanged
check "loop: no clone is left behind" workshop_empty
check "loop: the volume was never lost" holds "$file" "data of $prod"
run weedr service fork "$svc"
check "loop: a fork works once it stops" succeeded

# --- a snapshot selected by a time ----------------------------------------------

moment=$(date -u +%Y-%m-%dT%H:%M:%SZ)
plant "$prod" "$source/data/.snapshots" "$markers/data/.snapshots"
run weedr service fork "$svc" --from "$prod@2001-01-01T00:00:00Z"
check "time: a link in the snapshots' place is refused before the list is read" refused \
    "$source/data/.snapshots"
unplant "$source/data/.snapshots"
swap="mv '$source/data/.snapshots' '$source/data/.snapshots.kept' && ln -s '$markers' '$source/data/.snapshots'"
before list "$prod" "$swap" "$GUARDEN_FIXTURES/swap-list" service fork "$svc" --from "$prod@$moment"
check "time: a swap while the list is read does not turn it aside" succeeded
check "time: the swap could not be made" failed_swap "$GUARDEN_FIXTURES/swap-list"

# --- an exchange that cannot be taken back --------------------------------------

# flagging <pattern> <path> <weedr args...>: the volume or directory at <path> cannot be
# changed from the moment a rename to <pattern> was made. {} is what was renamed. Each
# start of a unit is noted.
flagger='
import fnmatch, subprocess, sys
from guarden import service, servicetree, tool, weedr
pattern, path, log = sys.argv[1:4]
move, call = servicetree.move, tool.call
def flag(source, target):
    done = move(source, target)
    if fnmatch.fnmatch(str(target), pattern):
        subprocess.run(["chattr", "+i", path.replace("{}", str(target))], check=True)
    return done
def note(command, *args, **kwargs):
    if "start" in command:
        with open(log, "a") as out:
            print(*command, file=out)
    return call(command, *args, **kwargs)
servicetree.move, tool.call = flag, note
service.running_units = lambda *_: ["web.service"]
sys.argv = ["weedr", *sys.argv[4:]]
raise SystemExit(weedr.main())
'
starts=$GUARDEN_FIXTURES/starts
flagging() {
    local pattern=$1 path=$2
    shift 2
    : >"$starts"
    run python3 -c "$flagger" "$pattern" "$path" "$starts" "$@"
}

find "$tree/state" "$tree/bulk" -mindepth 1 -maxdepth 1 -name '*.replaced.*' -exec rm -rf {} +
before_seed=$(seed_of)
chattr +i "$tree/bulk/scratch"
flagging "/no-such-rename" "{}" service fork "$svc"
check "stuck: a fork that is taken back starts the units that ran again" test -s "$starts"
flagging "$tree/state/data.replaced.*" "{}" service fork "$svc"
chattr -i "$tree/bulk/scratch"
aside=$(find "$tree/state" -maxdepth 1 -name 'data.replaced.*' -print -quit)
check "stuck: a volume that cannot be moved back is named" refused "$tree/state/data"
check "stuck: and no unit is started" test ! -s "$starts"
check "stuck: and the seed is the old one" test "$(seed_of)" = "$before_seed"
chattr -i "$aside"
run weedr service start "$svc"
check "stuck: a start takes the exchange back" holds "$GUARDEN_STDERR" "was cut off"
check "stuck: with the old data" holds "$file" "data of $prod"
check "stuck: and nothing is left aside" nothing_aside

flagging "$tree/bulk/scratch" "$tree/bulk" service fork "$svc"
chattr -i "$tree/bulk"
check "unsealed: a tree that cannot be given back is exit 1" test "$GUARDEN_EXIT" = 1
check "unsealed: and is named" holds "$GUARDEN_STDERR" "error: $tree/bulk could not be given back"
check "unsealed: and the seed is that of the new volumes" test "$(seed_of)" != "$before_seed"
run weedr service fork "$svc"
check "unsealed: and the next fork works" succeeded
check "unsealed: and gives the tree back" owned_by "$tree/bulk" "$svc"

# --- snapshot and rollback ------------------------------------------------------

plant "$svc" "$tree/state" "$source"
taken=$(numbers "$source/data")
run weedr service snapshot "$svc"
check "snapshot: a link above the volume is refused by name" refused "$tree/state"
check "snapshot: and none was taken of another service" \
    test "$(numbers "$source/data")" = "$taken"
unplant "$tree/state"
run weedr service snapshot "$svc"
check "snapshot: it works once the link is gone" succeeded
sleep 1
moment=$(date -u +%Y-%m-%dT%H:%M:%SZ)
echo later >"$file"
echo bulk >"$tree/bulk/scratch/kept"

plant "$svc" "$tree/state/data/.snapshots" "$markers/data/.snapshots"
run weedr service rollback "$svc" --to "$moment"
check "rollback: a link in the snapshots' place is refused" refused "$tree/state/data/.snapshots"
check "rollback: and nothing was rolled back" holds "$file" later
unplant "$tree/state/data/.snapshots"
before snapshot "$svc" "mv '$tree/state' '$tree/state.kept' && ln -s '$markers' '$tree/state'" \
    "$GUARDEN_FIXTURES/swap-rollback" service rollback "$svc" --to "$moment"
check "rollback: a swap before btrfs does not turn it aside" succeeded
check "rollback: the swap could not be made" failed_swap "$GUARDEN_FIXTURES/swap-rollback"
check "rollback: the old data is back" holds "$file" "data of $prod"
check "rollback: and the markers are unchanged" unchanged
check "rollback: the bulk volume is as it was" holds "$tree/bulk/scratch/kept" bulk

# snapperd still lists the snapshots of the volume the rollback replaced.
preview=plant-preview
ptree=$services/$preview
run weedr service ingest "$preview/a" --from poke plant@0000001
check "seed: a preview is seeded" succeeded
check "seed: from its source" holds "$ptree/instances/a/state/data/data/file" "data of $prod"
check "seed: and what it replaced is gone" \
    test -z "$(find "$ptree" -name '*.replaced.*' -print -quit)"

# --- immutable ------------------------------------------------------------------

run weedr service snapshot "$svc"
assert_exit 0
number=$(numbers "$tree/state/data" | tail -n 1)
check "snapshot: the number recorded is one on the disk" \
    grep -qE "^snapshots = $number\$" "/var/lib/guarden/registry/$svc.toml"
flagged() { [ "$(lsattr -d "$1" | cut -c5)" = i ]; }
other=$source/data/.snapshots/1/snapshot
plant "$svc" "$tree/state/data/.snapshots" "$source/data/.snapshots"
run weedr service immutable "$svc:data@1" t532
check "immutable: a link in the snapshots' place is refused" refused "$tree/state/data/.snapshots"
unplant "$tree/state/data/.snapshots"
before chattr "$svc" "mv '$tree/state' '$tree/state.kept' && ln -s '$source' '$tree/state'" \
    "$GUARDEN_FIXTURES/swap-chattr" service immutable "$svc:data@$number" t532
check "immutable: a swap before chattr does not turn it aside" succeeded
check "immutable: the swap could not be made" failed_swap "$GUARDEN_FIXTURES/swap-chattr"
check "immutable: the snapshot has the flag" \
    flagged "$tree/state/data/.snapshots/$number/snapshot"
if flagged "$other"; then
    check "immutable: another service's snapshot has no flag" false
    chattr -i "$other"
fi
run weedr service mutable "$svc:data@$number"
check "immutable: and it is cleared again" succeeded

# --- the preview seed -----------------------------------------------------------

before snapshot "$preview" \
    "mv '$ptree/instances/b/state' '$ptree/instances/b/state.kept' && ln -s '$markers' '$ptree/instances/b/state'" \
    "$GUARDEN_FIXTURES/swap-seed" service ingest "$preview/b" --from poke plant@0000001
check "seed: the swap before the clone was made" holds "$GUARDEN_FIXTURES/swap-seed" 0
check "seed: a link in the instance's tree is refused" refused "$ptree/instances/b/state"
check "seed: and what it pointed at is unchanged" unchanged
unplant "$ptree/instances/b/state"
plant "$svc" "$tree/state" "$markers"
run weedr service ingest "$preview/c" --from poke plant@0000001
check "seed: so is one in the source's tree" refused "$tree/state"
unplant "$tree/state"

# --- clone ----------------------------------------------------------------------

run weedr clone snapshot "$svc:data@$number" --as copy
check "clone: a container that cannot run leaves no clone" missing "$tree/clones/copy"
before run root "flock -n '/run/guarden/locks/record-$svc.lock' true" \
    "$GUARDEN_FIXTURES/clone-lock" clone snapshot "$svc:data@$number" --as copy
check "clone: the record is held until the container runs" failed_swap "$GUARDEN_FIXTURES/clone-lock"
rm -rf "$tree/clones"
as_service "$svc" ln -s "$markers" "$tree/clones"
run weedr clone snapshot "$svc:data@$number" --as copy
check "clone: a link in the clones' place is refused" refused "$tree/clones"
run weedr clone remove "$svc" --as clone
check "clone: nor is one followed for a removal" refused "$tree/clones"
rm -f "$tree/clones"
unit=$tree/home/.config/containers/systemd/web.container
plant "$svc" "$unit" "$markers/web.container"
run weedr clone snapshot "$svc:data@$number" --as copy
check "clone: a link in a unit's place is not read" refused "$unit"
unplant "$unit"

dumps=$tree/bulk/scratch
as_service "$svc" sh -c "printf 'COPY public.mail (id, host) FROM stdin;\n1\tsecret\n\\\\.\nkept\n' >'$dumps/raw.sql'"
as_service "$svc" ln -s "$markers/file" "$dumps/linked.sql"
run weedr clone transform "$svc" --from linked.sql --out out.sql
check "clone: a dump that is a link is not read" refused "$dumps/linked.sql"
check "clone: and nothing was written" missing "$dumps/out.sql"
run weedr clone load "$svc" --db postgres --from linked.sql
check "clone: nor is it loaded" refused "$dumps/linked.sql"
run weedr clone transform "$svc" --from raw.sql --out linked.sql
check "clone: a link in the new dump's place is replaced" succeeded
check "clone: with the scrubbed dump" holds "$dumps/linked.sql" kept
check "clone: which lacks the row" lacks "$dumps/linked.sql" secret
as_service "$svc" ln -s "$markers" "$dumps/sub"
run weedr clone transform "$svc" --from raw.sql --out sub/file
check "clone: a link above the new dump is refused" refused "$dumps/sub"
check "clone: and the markers are unchanged" unchanged

# --- what a fork replaced goes with its service ---------------------------------

other=other-staging
run weedr service ingest "$other" --from poke plant@0000001
assert_exit 0
run weedr service snapshot "$other"
assert_exit 0
run weedr service fork "$other" --from "$prod"
assert_exit 0
printf '%s\n' "$other" >"$GUARDEN_FIXTURES/no-answers"
run python3 "$GUARDEN_ROOT/tests/pty-drive.py" "$GUARDEN_FIXTURES/no-answers" -- \
    python3 -m guarden.weedr service purge "$other"
check "purge: it succeeds after a fork" succeeded
check "purge: and leaves no volume, replaced or not" missing "$services/$other"
run weedr service snapshot --all
check "purge: the other services can still be snapshotted" succeeded
run weedr pin sync
check "purge: and their marks recomputed" succeeded

run weedr service remove "$svc"
check "remove: it succeeds after a fork and a rollback" succeeded
check "remove: and keeps what they replaced" \
    test -n "$(find "/var/lib/guarden/removed/$svc" -maxdepth 2 -name '*.replaced.*' -print -quit)"
check "remove: and the tree is gone" missing "$tree"

[ "$failed" = 0 ] || _fail "$failed check(s) did not hold"
printf 'ok t532-lineage-no-follow.sh\n'
