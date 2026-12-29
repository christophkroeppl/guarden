#!/usr/bin/env bash
# Root acts inside a tree the service controls, and follows nothing planted there.
#
# The service user plants a link in its own tree, root's verb runs over it, and
# the thing the link points at is read back. Every target is a marker this suite
# makes under its own directory. A failed check is counted and the suite goes
# on, so one run says which of the cases hold.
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

svc=plant-staging
tree=/var/lib/guarden/services/$svc
home=$tree/home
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

# marker <case>: a root-owned directory holding what each case could damage.
marker() {
    mkdir -p "$markers/$1/scratch" "$markers/$1/x"
    printf 'marker %s\n' "$1" >"$markers/$1/keep"
    printf 'marker %s\n' "$1" >"$markers/$1/x/keep"
    chmod 0755 "$markers" "$markers/$1" "$markers/$1/scratch" "$markers/$1/x"
    chmod 0644 "$markers/$1/keep" "$markers/$1/x/keep"
    state_of "$1" >"$GUARDEN_FIXTURES/$1.before"
}

state_of() {
    find "$markers/$1" -printf '%P %y %m %U:%G\n' | sort
    find "$markers/$1" -type f -exec sha256sum {} + | sort
}

unchanged() {
    state_of "$1" >"$GUARDEN_FIXTURES/$1.after"
    diff "$GUARDEN_FIXTURES/$1.before" "$GUARDEN_FIXTURES/$1.after" >&2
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
points_at() { [ "$(readlink "$1")" = "$2" ]; }
is_plain() { [ -f "$1" ] && [ ! -L "$1" ]; }
owned_by() { [ "$(stat -c %U "$1")" = "$2" ]; }
missing() { [ ! -e "$1" ] && [ ! -L "$1" ]; }

# stage_revision <n>: the same project with one line changed, so that the ingest
# is never answered "converged".
stage_revision() {
    local staged=/var/lib/guarden/staging/plant/000000$1
    mkdir -p "$staged/docs/v1"
    seed "$staged/.guarden/service.yml" \
        "project: plant" "units: .guarden/quadlet/" \
        "state:" "  - data" "bulk:" "  - scratch" \
        "config_files:" "  - source: templates/app.conf.j2" "    target: /etc/plant/app.conf"
    cp "$staged/.guarden/service.yml" "$staged/.guarden/service.staging.yml"
    seed "$staged/.guarden/quadlet/web.container" \
        "[Unit]" "Description=the planted-link container" "" \
        "[Container]" "Image=localhost/plant:latest" \
        "Volume=data:/data" "Volume=scratch:/scratch"
    seed "$staged/templates/app.conf.j2" "revision = $1"
    seed "$staged/Containerfile" "FROM scratch" "COPY app.txt /app.txt"
    seed "$staged/app.txt" "revision $1"
    seed "$staged/docs/v1/page" "page $1"
}

ingest() {
    stage_revision "$1"
    run weedr service ingest "$svc" --from poke "plant@000000$1"
}

# purge <service>: with the terminal it asks for, its transcript left as stderr.
purge() {
    printf '%s\n' "$1" >"$GUARDEN_FIXTURES/no-answers"
    run python3 "$GUARDEN_ROOT/tests/pty-drive.py" "$GUARDEN_FIXTURES/no-answers" -- \
        python3 -m guarden.weedr service purge "$1"
    tr -d '\r' <"$GUARDEN_STDOUT" >"$GUARDEN_STDERR"
    if [ "$(head -n 1 "$GUARDEN_STDERR")" = "$1" ]; then
        tail -n +2 "$GUARDEN_STDERR" >"$GUARDEN_STDERR.cleaned"
        mv "$GUARDEN_STDERR.cleaned" "$GUARDEN_STDERR"
    fi
}

has_config() { snapper --config "$1" get-config >/dev/null 2>&1; }
failed_swap() { [ -s "$1" ] && [ "$(cat "$1")" != 0 ]; }
lost_config() { ! has_config "$1"; }

# --- ordinary ingests ----------------------------------------------------------

ingest 1
assert_exit 0
check "the config file is installed" holds "$home/etc/plant/app.conf" "revision = 1"

ingest 2
check "a second ingest succeeds" succeeded
check "a second ingest brings the new content" holds "$home/app.txt" "revision 2"
check "a second ingest brings the new config file" holds "$home/etc/plant/app.conf" "revision = 2"
assert_subvolume "$tree/state/data"
assert_subvolume "$tree/bulk/scratch"

# --- a: the source copy --------------------------------------------------------

marker copy-file
as_service "$svc" sh -c "rm '$home/app.txt'; ln -s '$markers/copy-file/keep' '$home/app.txt'"
ingest 3
check "a: a planted file link is replaced" succeeded
check "a: and what it pointed at is unchanged" unchanged copy-file
check "a: and the copy is a file of its own" is_plain "$home/app.txt"
rm -f "$home/app.txt"

marker copy-directory
as_service "$svc" sh -c "mv '$home/docs' '$home/docs.kept'; ln -s '$markers/copy-directory' '$home/docs'"
ingest 4
check "a: a planted directory link is refused by name" refused "$home/docs"
check "a: and what it pointed at is unchanged" unchanged copy-directory
rm -f "$home/docs"
rm -rf "$home/docs.kept"

marker home-manifest
as_service "$svc" sh -c "rm '$home/.guarden/service.yml'; \
    ln -s '$markers/home-manifest/keep' '$home/.guarden/service.yml'"
ingest 5
check "a: a link in the manifest's place is replaced" succeeded
check "a: and what it pointed at is unchanged" unchanged home-manifest
rm -f "$home/.guarden/service.yml"

# --- a hard link, where the kernel's own protection is off ---------------------

marker hard-link
hardlinks=$(cat /proc/sys/fs/protected_hardlinks)
printf 'MEASURE: fs.protected_hardlinks is %s\n' "$hardlinks"
printf '0\n' >/proc/sys/fs/protected_hardlinks
as_service "$svc" ln "$markers/hard-link/keep" "$home/planted"
printf '%s\n' "$hardlinks" >/proc/sys/fs/protected_hardlinks
ingest 6
check "a hard link to a file of root's is refused by name" refused "$home/planted"
check "and the file is unchanged" unchanged hard-link
rm -f "$home/planted"

# A file of a container's uid with its second name in podman's store: the walk
# passes over the store, and the store is the service's own all the same.
subuid=$(awk -F: -v user="$svc" '$1 == user { print $2; exit }' /etc/subuid)
store=$home/.local/share/containers/storage/t530
as_service "$svc" mkdir -p "$store"
printf 'layer\n' >"$home/layer"
chown "$((subuid + 1000)):$((subuid + 1000))" "$home/layer"
ln "$home/layer" "$store/layer"
stage_revision f
run weedr service ingest "$svc" --from poke plant@000000f
check "a file with a second name in podman's store is no refusal" succeeded
rm -rf "$home/layer" "$store"

# --- b: the rendered config file -----------------------------------------------

ingest 7
assert_exit 0
marker config-directory
as_service "$svc" sh -c "mv '$home/etc/plant' '$home/etc/kept'; \
    ln -s '$markers/config-directory' '$home/etc/plant'"
ingest 8
check "b: a planted config directory is refused by name" refused "$home/etc/plant"
check "b: and what it pointed at is unchanged" unchanged config-directory
rm -f "$home/etc/plant"

# --- c: the volumes ------------------------------------------------------------

marker volume
as_service "$svc" sh -c "mv '$tree/bulk/scratch' '$tree/bulk/kept'; \
    ln -s '$markers/volume' '$tree/bulk/scratch'"
ingest 9
check "c: a link in a volume's place is refused by name" refused "$tree/bulk/scratch"
check "c: and what it pointed at is unchanged" unchanged volume
rm -f "$tree/bulk/scratch"
mv "$tree/bulk/kept" "$tree/bulk/scratch"

marker volume-parent
as_service "$svc" sh -c "mv '$tree/bulk' '$tree/kept'; ln -s '$markers/volume-parent' '$tree/bulk'"
ingest a
check "c: a link above a volume is refused by name" refused "$tree/bulk"
check "c: and what it pointed at is unchanged" unchanged volume-parent
rm -f "$tree/bulk"
mv "$tree/kept" "$tree/bulk"

# --- a grant on a volume that is gone ------------------------------------------

ingest b
assert_exit 0
seed "/etc/guarden/services/$svc/overrides.toml" \
    "[ownership]" "volumes = { \"scratch\" = $(id -u nobody) }"
run weedr service ingest "$svc" --from poke plant@000000b
check "a granted volume is handed over" succeeded
check "and the granted uid owns it" owned_by "$tree/bulk/scratch" nobody
btrfs subvolume delete "$tree/bulk/scratch" >/dev/null
run weedr service ingest "$svc" --from poke plant@000000b
check "a grant on a volume that is gone is a failure by name" refused "$tree/bulk/scratch"
rm -f "/etc/guarden/services/$svc/overrides.toml"

# --- d: the build's ignore file ------------------------------------------------

ingest 0
assert_exit 0
run weedr service build "$svc"
check "an ordinary build succeeds" succeeded
rm -f "$home/.dockerignore" "$home/.containerignore"

marker ignore
chmod 0600 "$markers/ignore/keep"
state_of ignore >"$GUARDEN_FIXTURES/ignore.before"
as_service "$svc" ln -s "$markers/ignore/keep" "$home/.dockerignore"
run weedr service build "$svc"
check "d: a planted ignore file is refused by name" refused "$home/.dockerignore"
check "d: and what it pointed at is not copied" lacks "$home/.containerignore" "marker ignore"
check "d: and is unchanged" unchanged ignore
rm -f "$home/.dockerignore" "$home/.containerignore"

run weedr service build "$svc"
check "the build works again once the link is gone" succeeded

# --- e: an instance's removal --------------------------------------------------

preview=plant-preview
preview_tree=/var/lib/guarden/services/$preview
run weedr service ingest "$preview/x" --from poke plant@000000b
assert_exit 0

# A registry key that is an absolute path names a directory outside the home.
registry=/var/lib/guarden/registry/$preview.toml
cp "$registry" "$GUARDEN_FIXTURES/registry.toml"
marker absolute-ref
order=$markers/absolute-ref/.config/containers/systemd/web.container.d
mkdir -p "$order"
printf 'marker\n' >"$order/10-guarden-order.conf"
chmod -R a+rX "$markers/absolute-ref"
state_of absolute-ref >"$GUARDEN_FIXTURES/absolute-ref.before"
run python3 "$GUARDEN_ROOT/tests/registrykey.py" "$registry" x "$markers/absolute-ref"
assert_exit 0
run weedr service ingest "$preview/x" --from poke plant@000000b
check "a registry key that is an absolute path is passed over" succeeded
check "and the directory it names is unchanged" unchanged absolute-ref
stage_revision e
run weedr service ingest "$preview/x" --from poke plant@000000e
check "and an ingest that installs leaves it alone too" succeeded
check "and it is unchanged again" unchanged absolute-ref
cp "$GUARDEN_FIXTURES/registry.toml" "$registry"

marker instance-tree
as_service "$preview" sh -c "mv '$preview_tree/instances' '$preview_tree/kept'; \
    ln -s '$markers/instance-tree' '$preview_tree/instances'"
run weedr service remove "$preview/x"
check "e: a removal through a planted link is refused by name" refused "$preview_tree/instances"
check "e: and what it pointed at is unchanged" unchanged instance-tree
if [ -L "$preview_tree/instances" ]; then
    rm -f "$preview_tree/instances"
    mv "$preview_tree/kept" "$preview_tree/instances"
fi

marker instance-home
as_service "$preview" sh -c "mv '$preview_tree/home' '$preview_tree/kept'; \
    ln -s '$markers/instance-home' '$preview_tree/home'"
run weedr service remove "$preview/x"
check "e: nor is a planted link in the home's place" refused "$preview_tree/home"
check "e: and what it pointed at is unchanged" unchanged instance-home
rm -f "$preview_tree/home"
mv "$preview_tree/kept" "$preview_tree/home"

marker instance-leaf
as_service "$preview" sh -c "mv '$preview_tree/instances/x' '$preview_tree/instances/kept'; \
    ln -s '$markers/instance-leaf' '$preview_tree/instances/x'"
run weedr service remove "$preview/x"
check "e: a link in the instance tree's own place is refused" refused "$preview_tree/instances/x"
check "e: and what it pointed at is unchanged" unchanged instance-leaf
check "e: and the instance's snapshots still have their configuration" has_config "$preview-x-data"
rm -f "$preview_tree/instances/x"
mv "$preview_tree/instances/kept" "$preview_tree/instances/x"

run weedr service remove "$preview/x"
check "e: the removal works once the link is gone" succeeded
check "e: the instance's volumes are gone" missing "$preview_tree/instances/x"
check "e: the instance's home is gone" missing "$preview_tree/home/x"

# --- a source that carries links of its own -------------------------------------

# ingest_links <n>
ingest_links() {
    stage_revision "$1"
    ln -sfn v1 "/var/lib/guarden/staging/plant/000000$1/docs/latest"
    ln -sfn app.txt "/var/lib/guarden/staging/plant/000000$1/app.link"
    run weedr service ingest "$svc" --from poke "plant@000000$1"
}

ingest_links c
check "a source with links is ingested" succeeded
check "a link to a file is carried" points_at "$home/app.link" app.txt
check "a link to a directory is carried" points_at "$home/docs/latest" v1
check "a carried link is the service's own" owned_by "$home/app.link" "$svc"
ingest_links d
check "and ingested again over the links it left" succeeded
check "with the new content" holds "$home/app.txt" "revision d"
check "and the link still carried" points_at "$home/app.link" app.txt

# --- the purge: snapper is asked by name, and follows what the path says --------

victim=/var/lib/guarden/services/$preview/instances/y
run weedr service ingest "$preview/y" --from poke plant@000000b
assert_exit 0
snapper --config "$preview-y-data" create --description t530
snapshots() { find "$victim/state/data/.snapshots" -mindepth 1 -maxdepth 1 -printf '%f\n' | sort; }
taken=$(snapshots)
[ -n "$taken" ] || _fail "the other service has no snapshot to lose"
kept_snapshots() { [ "$(snapshots)" = "$taken" ]; }

as_service "$svc" sh -c "mv '$tree/state' '$tree/kept'; ln -s '$victim/state' '$tree/state'"
purge "$svc"
check "f: a purge through a planted link is refused by name" refused "$tree/state"
check "f: and another service's snapshots are still there" kept_snapshots
check "f: and nothing was destroyed" has_config "$svc-data"
check "f: nor was the bulk volume" test -d "$tree/bulk/scratch"
rm -f "$tree/state"
mv "$tree/kept" "$tree/state"

marker volume-leaf
as_service "$svc" sh -c "mv '$tree/bulk/scratch' '$tree/bulk/kept'; \
    ln -s '$markers/volume-leaf' '$tree/bulk/scratch'"
purge "$svc"
check "f: a link in a volume's place is refused, not reported destroyed" \
    refused "$tree/bulk/scratch"
check "f: and what it pointed at is unchanged" unchanged volume-leaf
check "f: and the state volume was not destroyed first" test -d "$tree/state/data"
check "f: nor was its configuration" has_config "$svc-data"
run weedr service remove "$svc"
check "f: a removal refuses it before it moves a volume" refused "$tree/bulk/scratch"
check "f: and the state volume is where it was" test -d "$tree/state/data"
rm -f "$tree/bulk/scratch"
mv "$tree/bulk/kept" "$tree/bulk/scratch"

# snapper's own directory is in the volume, so the service can put a link there too.
as_service "$svc" sh -c "mv '$tree/state/data/.snapshots' '$tree/state/data/kept'; \
    ln -s '$victim/state/data/.snapshots' '$tree/state/data/.snapshots'"
printf 'MEASURE: .snapshots before the purge: %s\n' "$(stat -c '%F %N' "$tree/state/data/.snapshots")"
purge "$svc"
check "f: a link in the place of snapper's directory is refused by name" \
    refused "$tree/state/data/.snapshots"
check "f: and another service's snapshots are still there" kept_snapshots
check "f: and nothing was destroyed" has_config "$svc-data"
rm -f "$tree/state/data/.snapshots"
mv "$tree/state/data/kept" "$tree/state/data/.snapshots"

# What a run killed while the path was root's leaves behind.
# leave_sealed <user> <directory>...
leave_sealed() {
    local user=$1
    shift
    chown "root:$(id -g "$user")" "$@"
    chmod 0710 "$@"
}
given_back() {
    local user=$1 level
    shift
    for level in "$@"; do
        [ "$(stat -c '%U %a' "$level")" = "$user 700" ] && continue
        stat -c '  %n is %U %a' "$level" >&2
        return 1
    done
}
leave_sealed "$svc" "$tree" "$tree/state" "$tree/state/data"
run weedr service ingest "$svc" --from poke plant@000000d
check "f: an ingest over what a killed run left succeeds" succeeded
check "f: and it is a converged one" holds "$GUARDEN_STDOUT" converged
check "f: and gives every directory back" \
    given_back "$svc" "$tree" "$tree/state" "$tree/state/data"

w=$preview_tree/instances/w
run weedr service ingest "$preview/w" --from poke plant@000000b
assert_exit 0
leave_sealed "$preview" "$preview_tree" "$preview_tree/instances" "$w" "$w/state" "$w/state/data"
run weedr service remove "$preview/w"
check "f: a removal repeated over what a killed run left succeeds" succeeded
check "f: and gives the service its directories back" \
    given_back "$preview" "$preview_tree" "$preview_tree/instances"

# The same link, planted by a live process after root's check and before snapper:
# first by a sibling of the instance that is removed, then by the purged service.
run weedr service ingest "$preview/z" --from poke plant@000000b
assert_exit 0
snapper --config "$svc-data" create --description t530
own_snapshots() { find "$tree/state/data/.snapshots" -mindepth 1 -maxdepth 1 -printf '%f\n' | sort; }
own_taken=$(own_snapshots)
[ -n "$own_taken" ] || _fail "the service has no snapshot to lose"
kept_own() { [ "$(own_snapshots)" = "$own_taken" ]; }
z=$preview_tree/instances/z
run python3 "$GUARDEN_ROOT/tests/swap-before.py" delete-config "$preview" \
    "mv '$z/state' '$z/kept' && ln -s '$tree/state' '$z/state'" "$GUARDEN_FIXTURES/swap-z" -- \
    service remove "$preview/z"
check "f: a removal is not turned aside by a swap before snapper" succeeded
check "f: the swap was tried and could not be made" failed_swap "$GUARDEN_FIXTURES/swap-z"
check "f: and another service's snapshots are still there" kept_own
check "f: and the instance's own configuration is gone" lost_config "$preview-z-data"
check "f: and the service has its tree back" owned_by "$preview_tree" "$preview"
check "f: with its own mode" test "$(stat -c %a "$preview_tree/instances")" = 700

printf '%s\n' "$svc" >"$GUARDEN_FIXTURES/no-answers"
run python3 "$GUARDEN_ROOT/tests/pty-drive.py" "$GUARDEN_FIXTURES/no-answers" -- \
    python3 "$GUARDEN_ROOT/tests/swap-before.py" delete-config "$svc" \
    "mv '$tree/state' '$tree/kept' && ln -s '$victim/state' '$tree/state'" \
    "$GUARDEN_FIXTURES/swap-purge" -- service purge "$svc"
check "f: a purge is not turned aside by a swap before snapper" succeeded
check "f: the swap was tried and could not be made" failed_swap "$GUARDEN_FIXTURES/swap-purge"
check "f: and another service's snapshots are still there" kept_snapshots
check "f: and the service has its tree back" owned_by "$tree/state" "$svc"
check "f: the state volume is gone" missing "$tree/state/data"
check "f: the bulk volume is gone" missing "$tree/bulk/scratch"
check "f: the snapper configuration is gone" lost_config "$svc-data"

# --- the whole service's removal, over links left in the tree ------------------

marker service-removal
as_service "$svc" ln -s "$markers/service-removal" "$home/planted"
run weedr service remove "$svc"
check "a service with a planted link in it is removed" succeeded
check "and what the link pointed at is unchanged" unchanged service-removal
check "and its tree is gone" missing "$tree"

[ "$failed" = 0 ] || _fail "$failed check(s) did not hold"
printf 'ok t530-service-tree-no-follow.sh\n'
