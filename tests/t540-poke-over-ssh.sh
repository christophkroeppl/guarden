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

# ci_script <push|delete> <branch|tag> <ref>: what the workflow runs for that event.
ci_script() {
    run python3 "$GUARDEN_ROOT/tests/workflowstep.py" "$template" "$@"
    assert_exit 0
}

# ci <push|delete> <branch> [repository] [key]: the workflow for that event, as the runner's bash runs it.
ci() {
    ci_script "$1" branch "$2"
    cp "$GUARDEN_STDOUT" "$work/step.sh"
    [ -s "$work/step.sh" ] || _fail "the workflow runs nothing for a $1 of a branch"
    run env -C "$work/${3:-repo}" HOSE_KEY="$(cat "$work/${4:-key}")" RUNNER_TEMP="$work" \
        bash -eo pipefail "$work/step.sh"
}

stage_config guarden-measured.toml
stage_podlet_release
run soil packages --apply
assert_not_rejected
systemctl start ssh
grep -q '^AcceptEnv LANG LC_' /etc/ssh/sshd_config || _fail "the distribution sets no AcceptEnv"
effective root >"$work/root-before"

# --- the install, and a second one that changes nothing ----------------------

run soil install --apply
assert_exit 0
assert_stderr_empty
effective root >"$work/root-after"
run diff "$work/root-before" "$work/root-after"
assert_exit 0
# The block replaces the distribution's `AcceptEnv LANG LC_*` and does not add to it.
effective hose | grep -i '^acceptenv' >"$work/acceptenv"
[ "$(cat "$work/acceptenv")" = "acceptenv none" ] ||
    _fail "sshd accepts from hose: $(cat "$work/acceptenv")"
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

# Deleting a branch with nothing to drop is no failure: before the first deploy, on
# a slot track, and a second time. A tag runs nothing.
ci delete feature/login
assert_exit 0
assert_stdout_has "shop has no instance of feature/login on preview to drop"
ci push develop
assert_exit 0
assert_file_has /var/lib/guarden/registry/shop-staging.toml "deployed_sha = \"$sha\""

ci push feature/login
assert_exit 0
ls /var/lib/guarden/services/shop-preview/instances >"$work/instances"
[ "$(wc -l <"$work/instances")" = 1 ] || _fail "no preview: $(cat "$work/instances")"
ci delete feature/login
assert_exit 0
assert_dir_empty /var/lib/guarden/services/shop-preview/instances
assert_stdout_has "dropped the instance feature/login of shop-preview"
# With nothing left to drop, the drop still takes away a route that was left behind.
stale=/var/lib/guarden/edge/dynamic/gone-preview.yml
install -d -o guarden -g guarden /var/lib/guarden/edge "${stale%/*}"
seed "$stale" "http: {}"
ci delete feature/login
assert_exit 0
assert_file_missing "$stale"
assert_stdout_has "shop has no instance of feature/login on preview to drop"
ci delete develop
assert_exit 0
assert_stdout_has "shop has no instance of develop on staging to drop"
assert_file_exists /var/lib/guarden/registry/shop-staging.toml
ci_script push tag v1
assert_stdout_empty
ci_script delete tag v1
assert_stdout_empty

# A repository with two apps has one preview per app, and deleting the branch takes
# both. `shop` and `shop-extra` share a prefix and nothing else.
for app in web api; do
    seed "$work/extra/apps/$app/.guarden/service.yml" "project: shop-extra" "units: .guarden/quadlet/"
    seed "$work/extra/apps/$app/.guarden/quadlet/$app.container" \
        "[Container]" "Image=docker.io/library/alpine:3.20" "Exec=sleep 3600"
done
git -C "$work/extra" init -q
git -C "$work/extra" add -A
git -C "$work/extra" -c user.name=ci -c user.email=ci@example.invalid commit -qm one
run_installed ssh-keygen -q -t ed25519 -N '' -f "$work/extra-key"
run weedr project add shop-extra --repository https://example.invalid/extra.git \
    --environments 'develop=staging,*=preview'
assert_exit 0
run weedr project grant shop-extra "$(cut -d' ' -f1,2 "$work/extra-key.pub")"
assert_exit 0

# previews <count> <service>...: how many instances each service has on disk.
previews() {
    local want=$1 service
    shift
    for service in "$@"; do
        ls "/var/lib/guarden/services/$service/instances" >"$work/instances"
        [ "$(wc -l <"$work/instances")" = "$want" ] ||
            _fail "$service does not have $want previews: $(cat "$work/instances")"
    done
}
ci push develop extra extra-key
assert_exit 0
ci push feature/login extra extra-key
assert_exit 0
ci push feature/login
assert_exit 0
previews 1 shop-preview shop-extra-web-preview shop-extra-api-preview
ci delete feature/login
assert_exit 0
previews 0 shop-preview
previews 1 shop-extra-web-preview shop-extra-api-preview
ci push feature/login
assert_exit 0
ci delete feature/login extra extra-key
assert_exit 0
previews 0 shop-extra-web-preview shop-extra-api-preview
previews 1 shop-preview

# The preview goes between the moment the drop lists it and the moment it removes it.
deploying='/run/guarden/locks/deploy-shop-preview-feature\x2flogin.lock'
waiter="-> FLOCK .*:$(stat -c %i "$deploying") "
flock -o "$deploying" timeout 120 bash -c \
    'touch "$1/held"; until grep -q -e "$2" /proc/locks; do sleep 0.1; done
     weedr service remove shop-preview/feature/login' - "$work" "$waiter" >"$work/first-drop" 2>&1 &
first=$!
until [ -e "$work/held" ]; do sleep 0.1; done
ci delete feature/login
assert_exit 0
assert_stdout_has "the instance feature/login of shop-preview was already gone"
wait "$first" || _fail "the first drop failed: $(cat "$work/first-drop")"
previews 0 shop-preview

# A deploy of the branch that has not run yet would bring the preview back.
seed /var/lib/guarden/queue/late.json "{\"name\": \"late\", \"service\": \"shop-extra-web-preview\",
    \"project\": \"shop-extra\", \"ref\": \"feature/login\", \"state\": \"queued\"}"
ci delete feature/login
assert_exit 0
ci delete feature/login extra extra-key
assert_exit 1
assert_stderr_has "a deploy of feature/login for shop-extra is still queued"
rm /var/lib/guarden/queue/late.json
run weedr project revoke shop-extra "$(cut -d' ' -f1,2 "$work/extra-key.pub")"
assert_exit 0

# A ref the project may not use stays refused.
run weedr project add narrow --repository https://example.invalid/n.git --environments develop=staging
assert_exit 0
run hose --project narrow drop feature/login
assert_exit 1
assert_stderr_has "matches no pattern"

# A branch name is data on the runner and on the box.
ci push 'x$(touch${IFS}/tmp/branch-ran)'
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
run_installed ssh-keygen -q -t ed25519 -N '' -f "$work/more"
sed "s|,no-pty .*|,no-pty,environment=\"A=1\" $(cut -d' ' -f1,2 "$work/more.pub")|" "$work/keys" >>"$keys"
sed -i '/^Subsystem/d' /etc/ssh/sshd_config
seed /etc/ssh/sshd_config.d/70-sftp.conf "Subsystem sftp internal-sftp"
systemctl reload ssh
as_hose "$work/bare" hose@127.0.0.1 "$forced check"
assert_exit 255
assert_stderr_has "Permission denied"
as_hose "$work/bare" -s hose@127.0.0.1 sftp
assert_exit 255
as_hose "$work/more" hose@127.0.0.1 check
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
assert_stderr_has "line 3 of $keys"

# A line with its options first worked by hand and is not passed by the filter, and
# a file only root reads passes nothing: a grant repairs both.
sed 's/^command=\("[^"]*"\),[^ ]*/restrict,command=\1/' "$work/keys" >"$work/by-hand"
sed 's/^restrict/from="203.0.113.0\/24"/' "$work/by-hand" >"$keys"
cp "$keys" "$work/narrowed"
run weedr project grant shop "$(cut -d' ' -f1,2 "$work/key.pub")"
assert_exit 1
assert_one_diagnostic "error:"
assert_stderr_has 'from="203.0.113.0/24"'
run diff "$work/narrowed" "$keys"
assert_exit 0
cp "$work/by-hand" "$keys"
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
assert_stderr_has "$keys must be 0644 and root's, so sshd can read the poke keys (it is 0600"
run soil install --apply
assert_exit 0
assert_stderr_empty

# A global ForceCommand would replace the key's, and internal-sftp skips the shell.
seed /etc/ssh/sshd_config.d/71-force.conf "ForceCommand internal-sftp"
systemctl reload ssh
as_hose "$work/key" -s hose@127.0.0.1 sftp
assert_exit 2
ci push develop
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
assert_stderr_has "the login shell of hose must be $shell (it is /usr/local/sbin/by-hand)"
assert_stderr_has "$fragment must be as guarden writes it (it is missing or changed)"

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

# An install killed between writing the file and the reload left an sshd that never
# read it. Every check of the file is green, and the next install still repairs it.
cp -p "$fragment" "$work/fragment"
rm "$fragment" /etc/ssh/sshd_config.d/60-by-hand.conf
systemctl restart ssh
cp -p "$work/fragment" "$fragment"
as_hose "$work/key" hose@127.0.0.1 check
assert_exit 255
run soil install --apply
assert_exit 0
assert_stderr_empty
as_hose "$work/key" hose@127.0.0.1 check
assert_exit 0

# --- the operator's own login rules are reported and never overridden --------

# refused <directive line> <what the report says> [exit of a login from here]: the check
# and the grant say it.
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
    assert_exit "${3:-255}"
}
passwd --lock hose
refused "UsePAM no" "usermod -p '*' hose"
# What cannot be read is a warning of the grant and never the end of it.
mv /etc/shadow "$work/shadow"
run weedr project grant shop "$(cut -d' ' -f1,2 "$work/key.pub")"
mv "$work/shadow" /etc/shadow
assert_exit 0
assert_one_diagnostic "warning:"
assert_stderr_has "/etc/shadow must be readable (No such file or directory)"
usermod -p '*' hose
run soil install --check
assert_exit 0
as_hose "$work/key" hose@127.0.0.1 check
assert_exit 0
refused "DenyUsers ho*" "DenyUsers"
refused "AllowGroups root" "AllowGroups"
refused "DenyGroups hose" "DenyGroups"
refused "AllowUsers root" "add \`hose\` to it"
# A rule for some addresses only is reported too, although a login from here works.
refused "AllowUsers root hose@127.0.0.0/8" "only from 127.0.0.0/8" 0
refused "DenyUsers hose@203.0.113.0/24" "(it does from 203.0.113.0/24)" 0
seed /etc/ssh/sshd_config.d/05-admin.conf "AllowUsers root hose"
systemctl reload ssh
run soil install --check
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

# --- a host without sshd, and one that gets it later -------------------------

mv /usr/sbin/sshd /usr/sbin/sshd-away
rm "$fragment"
run soil install --apply
assert_exit 0
assert_stderr_empty
assert_file_missing "$fragment"
run weedr project grant shop "$(cut -d' ' -f1,2 "$work/key.pub")"
assert_exit 0
assert_one_diagnostic "warning:"
assert_stderr_has "no sshd is installed"
mv /usr/sbin/sshd-away /usr/sbin/sshd
run soil install --apply
assert_exit 0
assert_stderr_empty
assert_file_exists "$fragment"

# --- a revoked key is out ----------------------------------------------------

run weedr project revoke shop "$(cut -d' ' -f1,2 "$work/key.pub")"
assert_exit 0
as_hose "$work/key" hose@127.0.0.1 check
assert_exit 255

echo "ok   t540-poke-over-ssh.sh"
