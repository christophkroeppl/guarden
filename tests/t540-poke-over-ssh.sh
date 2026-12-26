#!/usr/bin/env bash
# A CI key pokes a host that only `soil install` and `weedr project grant` set
# up, over real ssh and with the command of the shipped workflow. The same key,
# and every other way in as `hose`, gets nothing else.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

fragment=/etc/ssh/sshd_config.d/00-guarden-hose.conf
shell=/usr/local/sbin/guarden-ssh-shell-hose
keys=/etc/ssh/authorized_keys.d/hose
template=$GUARDEN_ROOT/src/guarden/templates/poke-workflow.yml.j2
forced='/usr/lib/guarden/bin/hose --project shop'
work=$GUARDEN_FIXTURES/work
mkdir -p "$work"

effective() {
    sshd -T -C "user=$1,host=localhost,addr=127.0.0.1"
}

# as_hose <key> [ssh options and command]: one login, with stdin a shell would run.
as_hose() {
    local key=$1
    shift
    run timeout 60 ssh -i "$key" -o IdentitiesOnly=yes -o BatchMode=yes \
        -o StrictHostKeyChecking=accept-new "$@" <<<'echo SHELL-RAN'
    assert_stdout_lacks "SHELL-RAN"
}

# ci <poke|drop> <ref>: that step of the workflow, as the runner's bash runs it.
ci() {
    run python3 "$GUARDEN_ROOT/tests/workflowstep.py" "$template" "$1" "$2"
    assert_exit 0
    cp "$GUARDEN_STDOUT" "$work/step.sh"
    run env -C "$work/repo" HOSE_KEY="$(cat "$work/key")" RUNNER_TEMP="$work" \
        bash -eo pipefail "$work/step.sh"
}

stage_config guarden-measured.toml
stage_podlet_release
run soil packages --apply
assert_not_rejected
systemctl start ssh
effective root >"$work/root-before"

# --- the install, and a second one that changes nothing ----------------------

run soil install --apply
assert_exit 0
assert_stderr_empty
effective root >"$work/root-after"
run diff "$work/root-before" "$work/root-after"
assert_exit 0
before=$(stat -c '%n %i %y' "$fragment" "$shell" /etc/passwd)
run soil install --apply
assert_exit 0
assert_stderr_empty
[ "$(stat -c '%n %i %y' "$fragment" "$shell" /etc/passwd)" = "$before" ] ||
    _fail "a second install rewrote the hose login"

run_installed ssh-keygen -q -t ed25519 -N '' -f "$work/key"
run_installed ssh-keygen -q -t ed25519 -N '' -f "$work/bare"
run weedr project add shop --repository https://example.invalid/shop.git \
    --environments 'develop=staging,*=preview'
assert_exit 0
run weedr project grant shop "$(cut -d' ' -f1,2 "$work/key.pub")"
assert_exit 0
assert_stderr_empty

# --- the workflow deploys, previews and drops --------------------------------

mkdir -p "$work/repo/.guarden/quadlet"
seed "$work/repo/.guarden/service.yml" "project: shop" "units: .guarden/quadlet/"
seed "$work/repo/.guarden/quadlet/app.container" \
    "[Container]" "Image=docker.io/library/alpine:3.20" "Exec=sleep 3600"
git -C "$work/repo" init -q
git -C "$work/repo" add -A
git -C "$work/repo" -c user.name=ci -c user.email=ci@example.invalid commit -qm one
sha=$(git -C "$work/repo" rev-parse HEAD)

ci poke develop
assert_exit 0
assert_file_has /var/lib/guarden/registry/shop-staging.toml "deployed_sha = \"$sha\""

ci poke feature/login
assert_exit 0
ls /var/lib/guarden/services/shop-preview/instances >"$work/instances"
[ "$(wc -l <"$work/instances")" = 1 ] || _fail "no preview: $(cat "$work/instances")"
ci drop feature/login
assert_exit 0
assert_dir_empty /var/lib/guarden/services/shop-preview/instances

# A branch name is data on the runner and on the box.
ci poke 'x$(touch${IFS}/tmp/branch-ran)'
assert_exit 2
assert_stderr_has "a character a ref may not"
assert_file_missing /tmp/branch-ran

# --- and nothing else gets in ------------------------------------------------

as_hose "$work/key" hose@127.0.0.1
assert_exit 1
as_hose "$work/key" hose@127.0.0.1 id
assert_exit 2
assert_stderr_has "invalid choice: 'id'"
as_hose "$work/key" hose@127.0.0.1 "$forced check"
assert_exit 2
as_hose "$work/key" -s hose@127.0.0.1 sftp
assert_exit 2
as_hose "$work/key" -tt hose@127.0.0.1
assert_exit 255
assert_stderr_has "PTY allocation request failed"
as_hose "$work/key" -W 127.0.0.1:22 hose@127.0.0.1
[ "$GUARDEN_EXIT" -ne 0 ] || _fail "a port was forwarded"
assert_stderr_has "administratively prohibited"
as_hose "$work/key" -o ExitOnForwardFailure=yes -R 19922:127.0.0.1:22 hose@127.0.0.1 check
assert_exit 255
assert_stderr_has "remote port forwarding failed"

# A password that works is still not a way in: sshd offers the key and no more.
echo 'hose:a-real-password' | chpasswd
as_hose "$work/bare" -o PubkeyAuthentication=no hose@127.0.0.1 check
assert_exit 255
assert_stderr_has "Permission denied (publickey)."

# A key without a forced command does not log in, not even to an sftp server that
# runs inside sshd or with the one command the shell allows.
cp "$keys" "$work/keys"
cut -d' ' -f1,2 "$work/bare.pub" >>"$keys"
sed -i '/^Subsystem/d' /etc/ssh/sshd_config
seed /etc/ssh/sshd_config.d/70-sftp.conf "Subsystem sftp internal-sftp"
systemctl reload ssh
as_hose "$work/bare" hose@127.0.0.1 "$forced check"
assert_exit 255
assert_stderr_has "Permission denied"
as_hose "$work/bare" -s hose@127.0.0.1 sftp
assert_exit 255
run runuser -u hose -- "$shell" -c "$forced"
assert_exit 1
for command in "$forced check" "$forced;id" "$forced"$'\nid' '/usr/lib/guarden/bin/hose --project ' id; do
    run runuser -u hose -- env SSH_ORIGINAL_COMMAND=check "$shell" -c "$command"
    assert_exit 1
    assert_stdout_empty
done
run soil install --check
assert_exit 1
assert_one_diagnostic "error:"
assert_stderr_has "line 2 of $keys"
run soil install --apply
assert_exit 0
assert_one_diagnostic "warning:"
assert_stderr_has "line 2 of $keys"

# A line with its options first worked by hand and is not passed by the filter, and
# a file only root reads passes nothing: a grant repairs both.
sed 's/^command=\("[^"]*"\),/restrict,command=\1,/' "$work/keys" >"$keys"
chmod 0600 "$keys"
as_hose "$work/key" hose@127.0.0.1 check
assert_exit 255
run weedr project grant shop "$(cut -d' ' -f1,2 "$work/key.pub")"
assert_exit 0
assert_stdout_has "granted"
assert_stderr_empty
[ "$(wc -l <"$keys")" = 1 ] || _fail "the grant kept the old line: $(cat "$keys")"
chmod 0600 "$keys"
run soil install --check
assert_exit 1
assert_one_diagnostic "error:"
assert_stderr_has "$keys is 0644"
run soil install --apply
assert_exit 0
assert_stderr_empty

# A global ForceCommand would replace the key's, and internal-sftp skips the shell.
seed /etc/ssh/sshd_config.d/71-force.conf "ForceCommand internal-sftp"
systemctl reload ssh
as_hose "$work/key" -s hose@127.0.0.1 sftp
assert_exit 2
ci poke develop
assert_exit 0
rm /etc/ssh/sshd_config.d/71-force.conf

# --- a host set up by hand -------------------------------------------------

printf '%s\n' '#!/bin/sh' 'exec /bin/sh "$@"' >/usr/local/sbin/by-hand
chmod 0755 /usr/local/sbin/by-hand
usermod --shell /usr/local/sbin/by-hand hose
seed /etc/ssh/sshd_config.d/60-by-hand.conf "Match User hose" \
    "    AuthorizedKeysFile /etc/ssh/authorized_keys.d/%u" "    PermitTTY yes"
rm "$fragment"
run soil install --check
assert_exit 1
assert_stderr_has "the login shell of hose"
assert_stderr_has "$fragment is in place"

# A configuration sshd refuses is never put in place, and the running one stays.
seed /etc/ssh/sshd_config.d/90-broken.conf "NoSuchKeyword yes"
run soil install --apply
assert_exit 1
assert_stderr_has "NoSuchKeyword"
assert_file_missing "$fragment"
assert_active ssh
rm /etc/ssh/sshd_config.d/90-broken.conf

run soil install --apply
assert_exit 0
assert_stderr_empty
as_hose "$work/key" hose@127.0.0.1 check
assert_exit 0
as_hose "$work/key" -tt hose@127.0.0.1
assert_exit 255
assert_stderr_has "PTY allocation request failed"

# --- the operator's own login rules are reported and never overridden --------

# refused <directive line> <what the report says>: the check and the grant say it.
refused() {
    seed /etc/ssh/sshd_config.d/05-admin.conf "$1"
    systemctl reload ssh
    run soil install --check
    assert_exit 1
    assert_one_diagnostic "error:"
    assert_stderr_has "$2"
    run weedr project grant shop "$(cut -d' ' -f1,2 "$work/key.pub")"
    assert_exit 0
    assert_one_diagnostic "warning:"
    assert_stderr_has "$2"
    as_hose "$work/key" hose@127.0.0.1 check
    assert_exit 255
}
passwd --lock hose
refused "UsePAM no" "usermod -p '*' hose"
refused "DenyUsers ho*" "DenyUsers"
refused "AllowGroups root" "AllowGroups"
refused "DenyGroups hose" "DenyGroups"
refused "AllowUsers root" "add \`hose\` to it"
seed /etc/ssh/sshd_config.d/05-admin.conf "AllowUsers root hose@127.0.0.0/8"
systemctl reload ssh
run soil install --check
assert_exit 0
as_hose "$work/key" hose@127.0.0.1 check
assert_exit 0

# An sshd that cannot be asked is never a pass.
systemctl stop ssh.socket ssh.service
rm -rf /run/sshd
run soil install --check
assert_exit 1
assert_one_diagnostic "error:"
assert_stderr_has "could not be asked"
run soil install --apply
assert_exit 0
assert_stderr_empty
systemctl start ssh

# --- a revoked key is out ----------------------------------------------------

run weedr project revoke shop "$(cut -d' ' -f1,2 "$work/key.pub")"
assert_exit 0
as_hose "$work/key" hose@127.0.0.1 check
assert_exit 255

echo "ok   t540-poke-over-ssh.sh"
