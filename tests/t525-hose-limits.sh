#!/usr/bin/env bash
# The poke archive is bounded, and the tree it stages is the hose and guarden
# accounts' alone.
#
# `hose` is the one network-facing program, and what it unpacks is whatever a
# poke key sends: before this, a small sparse or repetitive archive could
# expand without limit into the filesystem every service shares, and the tree
# it wrote was reachable by any service uid. The refusals are exit `2` naming
# the limit and leave nothing in the staging directory. The per-project
# staging directory is `2750 hose:guarden`, which is the gate: no other uid
# can traverse it, however ordinary the modes inside are. Inside, modes are
# normalised (`0755`/`0644`, `0755` when executable, no special bits), because
# the tree is copied into homes and build contexts whose files must stay
# readable by the service's own container user.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

assert_path_group() {
    local actual
    actual=$(stat -c %G "$1")
    if [ "$actual" != "$2" ]; then
        _fail "$1 is group $actual, not $2"
    fi
}

staging_solo=/var/lib/guarden/staging/solo

mkdir -p /etc/guarden/projects.d /etc/ssh/authorized_keys.d /var/lib/guarden/staging
ensure_accounts
id -u hose >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin \
    --home-dir /var/lib/guarden hose
stage_config guarden-measured.toml

run weedr project add solo --repository 'git@github.com:you/solo.git' \
    --environments 'main=production'
assert_exit 0

ssh-keygen -q -t ed25519 -N '' -C solo-ci -f "$GUARDEN_FIXTURES/solo"
pubkey=$(cat "$GUARDEN_FIXTURES/solo.pub")

run weedr project grant solo "$pubkey"
assert_exit 0
assert_mode "$staging_solo" 2750
assert_owner "$staging_solo" "hose:guarden"

# A directory staged by the old grant is converged by granting again, because
# `hose` cannot re-group a directory it owns to a group it is not a member of.
chmod 0755 "$staging_solo"
chgrp root "$staging_solo"
run weedr project grant solo "$pubkey"
assert_exit 0
assert_stdout_has "already"
assert_mode "$staging_solo" 2750
assert_owner "$staging_solo" "hose:guarden"

stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected

# `hose check` is where a workflow learns the staging directory is not in the
# shape a poke needs, before it pushes.
run hose --project solo check
assert_exit 0
assert_stdout_has "could deploy"

chmod 0755 "$staging_solo"
chgrp root "$staging_solo"
run hose --project solo check
assert_exit 1
assert_stderr_has "2750"
assert_stderr_has "guarden"
run weedr project grant solo "$pubkey"
assert_exit 0
assert_mode "$staging_solo" 2750
assert_owner "$staging_solo" "hose:guarden"
run hose --project solo check
assert_exit 0

# --- an ordinary poke still deploys -------------------------------------------

build=$GUARDEN_FIXTURES/tree
mkdir -p "$build"
cp -r "$GUARDEN_ROOT/fixtures/projects/solo/." "$build/"
mkdir -p "$build/private/deep"
printf 'marker-secret\n' >"$build/private/secret.txt"
printf 'nested-marker\n' >"$build/private/deep/nested.txt"
printf '#!/bin/sh\ntrue\n' >"$build/run.sh"
chmod 0755 "$build/run.sh"
ordinary_tar=$GUARDEN_FIXTURES/ordinary.tar
tar -C "$build" -cf "$ordinary_tar" .

# --- an old-style staging directory is refused before unpacking ----------------
#
# The shape every installed host had before this change: `0755 hose:root`. A
# tree unpacked there now would be group `hose` and unreadable to `furrow`, so
# the poke is refused before anything is unpacked, naming the command that
# converges the directory; `soil install --check` reports the same drift.
chmod 0755 "$staging_solo"
chgrp root "$staging_solo"
run hose --project solo poke main 9f2c1ab <"$ordinary_tar"
assert_exit 1
assert_one_diagnostic "error:"
assert_stderr_has "soil install --apply"
assert_file_missing "$staging_solo/9f2c1ab"
run soil install --check
assert_exit 1
assert_stderr_has "staging"
run soil install --apply
assert_not_rejected
assert_mode "$staging_solo" 2750
assert_owner "$staging_solo" "hose:guarden"

run hose --project solo poke main 9f2c1ab <"$ordinary_tar"
assert_exit 0
assert_stdout_has "unpacked"
assert_passwd solo-production
assert_file_exists /var/lib/guarden/registry/solo-production.toml
assert_file_missing "$staging_solo/9f2c1ab"
assert_mode /var/lib/guarden/services/solo-production/home/run.sh 755

# --- a staged tree is unreadable to another service uid ------------------------
#
# The poke is frozen after its unpack, the way t460 freezes a staging run: the
# tree is on disk, the deploy behind it has not finished, and `hose` cannot
# remove the tree until it is thawed. What is read here is read AS the other
# accounts, because a mode asserted from root proves the mode and nothing about
# who it admits.

poke_job=
thaw() {
    if [ -n "$poke_job" ]; then
        kill -CONT "$poke_job" 2>/dev/null || true
    fi
    return 0
}
trap thaw EXIT

python3 -m guarden.hose --project solo poke main 8a1d2f0 <"$ordinary_tar" \
    >"$GUARDEN_FIXTURES/poke.out" 2>"$GUARDEN_FIXTURES/poke.err" &
poke_job=$!

staged=$staging_solo/8a1d2f0
for ((i = 0; i < 3000; i++)); do
    [ -f "$staged/private/secret.txt" ] \
        && [ -f "$staged/private/deep/nested.txt" ] \
        && [ -f "$staged/run.sh" ] && break
    sleep 0.01
done
[ -f "$staged/private/secret.txt" ] \
    && [ -f "$staged/private/deep/nested.txt" ] \
    && [ -f "$staged/run.sh" ] || _fail \
    "the frozen poke staged not every asserted file: $(cat "$GUARDEN_FIXTURES/poke.err")"
kill -STOP "$poke_job" 2>/dev/null \
    || _fail "the poke ended before it could be frozen: $(cat "$GUARDEN_FIXTURES/poke.err")"

assert_mode "$staged" 755
assert_mode "$staged/private" 755
assert_mode "$staged/private/secret.txt" 644
assert_mode "$staged/private/deep/nested.txt" 644
assert_mode "$staged/run.sh" 755
assert_path_group "$staging_solo" guarden

run runuser -u guarden -- cat "$staged/private/secret.txt"
assert_exit 0
assert_stdout_has "marker-secret"

run runuser -u guarden -- cat "$staged/private/deep/nested.txt"
assert_exit 0
assert_stdout_has "nested-marker"

run runuser -u solo-production -- cat "$staged/private/secret.txt"
assert_exit 1
assert_stderr_has "Permission denied"

run runuser -u solo-production -- cat "$staged/private/deep/nested.txt"
assert_exit 1
assert_stderr_has "Permission denied"

thaw
for ((i = 0; i < 600; i++)); do
    kill -0 "$poke_job" 2>/dev/null || break
    sleep 0.1
done
if kill -0 "$poke_job" 2>/dev/null; then
    _fail "the frozen poke did not finish within 60s of the thaw: $(cat "$GUARDEN_FIXTURES/poke.err")"
fi
poke_rc=0
wait "$poke_job" || poke_rc=$?
poke_job=
trap - EXIT
cp "$GUARDEN_FIXTURES/poke.out" "$GUARDEN_STDOUT"
cp "$GUARDEN_FIXTURES/poke.err" "$GUARDEN_STDERR"
GUARDEN_EXIT=$poke_rc
assert_exit 0
assert_stdout_has "unpacked"
assert_file_missing "$staged"

# --- a corrupt or truncated stream is refused and leaves nothing behind -------
#
# Each shape tarfile or the stream itself can fail in a different dialect;
# every one is rejected input, exit 2, one line, and the tree the unpack had
# started is gone. A compressed stream is refused by its magic before any
# of it is read: only an uncompressed tar is accepted.

printf 'this is not a tar archive at all\n' >"$GUARDEN_FIXTURES/random.bin"
for ((i = 0; i < 200; i++)); do
    printf 'this is not a tar archive at all\n' >>"$GUARDEN_FIXTURES/random.bin"
done
: >"$GUARDEN_FIXTURES/empty.bin"
head -c 600 "$ordinary_tar" >"$GUARDEN_FIXTURES/truncated.tar"
gzip -c "$ordinary_tar" >"$GUARDEN_FIXTURES/ordinary.tar.gz"
head -c 100 "$GUARDEN_FIXTURES/ordinary.tar.gz" >"$GUARDEN_FIXTURES/truncated.tar.gz"
cp "$GUARDEN_FIXTURES/ordinary.tar.gz" "$GUARDEN_FIXTURES/badsum.tar.gz"
gz_size=$(stat -c %s "$GUARDEN_FIXTURES/badsum.tar.gz")
printf '\xff' | dd of="$GUARDEN_FIXTURES/badsum.tar.gz" bs=1 \
    seek=$((gz_size - 5)) conv=notrunc 2>/dev/null

for case in "c001001 random.bin could" "e001001 empty.bin could" \
        "7007001 truncated.tar could" "9eed001 truncated.tar.gz git" \
        "badc0de badsum.tar.gz git" "d00d001 ordinary.tar.gz git"; do
    set -- $case
    run hose --project solo poke main "$1" <"$GUARDEN_FIXTURES/$2"
    assert_exit 2
    assert_one_diagnostic "error:"
    if [ "$3" = "git" ]; then
        assert_stderr_has "git archive --format=tar"
    else
        assert_stderr_has "could not be read"
    fi
    assert_file_missing "$staging_solo/$1"
done
run find "$staging_solo" -mindepth 1
assert_exit 0
assert_stdout_empty

# --- a sparse archive is refused and leaves nothing behind ---------------------
#
# `big.bin` is 300 MiB of mostly hole: the archive carrying it is small, and a
# receiver that trusted the stream would write the whole expansion out.

sparse_dir=$GUARDEN_FIXTURES/sparse
mkdir -p "$sparse_dir"
truncate -s 300M "$sparse_dir/big.bin"
sparse_tar=$GUARDEN_FIXTURES/sparse.tar
tar --sparse -cf "$sparse_tar" -C "$sparse_dir" big.bin
[ "$(stat -c %s "$sparse_tar")" -lt 1048576 ] || _fail "the sparse archive is not small"

run hose --project solo poke main 51a25e5 <"$sparse_tar"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "sparse"
assert_file_missing "$staging_solo/51a25e5"
run find "$staging_solo" -mindepth 1
assert_exit 0
assert_stdout_empty

# --- an archive of too many members is refused the same way --------------------

many_tar=$GUARDEN_FIXTURES/many.tar
python3 "$GUARDEN_ROOT/tests/t525-many-members.py" 100001 "$many_tar"
run hose --project solo poke main a100001 <"$many_tar"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "100000"
assert_file_missing "$staging_solo/a100001"
run find "$staging_solo" -mindepth 1
assert_exit 0
assert_stdout_empty
