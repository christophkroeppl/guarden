#!/usr/bin/env bash
# Generic container-only SSH exposure and moving-tag reprobe.
#
# The request is in the manifest; the grant is a root-only verb. What is
# asserted is the HOST STATE the grant writes: the key line, the fixed-argv
# helper with the service and container hardcoded, and the refusal of the
# narrowed guarden account. A key that is not an OpenSSH public key is refused
# input, and reprobe is a real verb against the registry.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

cleanup() {
    local rc=0
    purge sshapp-staging || rc=1
    assert_no_service_left sshapp-staging || rc=1
    rm -f /etc/ssh/authorized_keys.d/hermes-exec \
          /etc/ssh/sshd_config.d/50-guarden-ssh.conf \
          /usr/local/sbin/guarden-ssh-2b2be0ec8f7a-dispatch \
          /etc/sudoers.d/guarden-ssh-2b2be0ec8f7a \
          /usr/local/sbin/guarden-ssh-e31fc157f0a9-dispatch \
          /etc/sudoers.d/guarden-ssh-e31fc157f0a9 \
          /etc/guarden/ssh/shells/hermes-exec.allow \
          /usr/local/sbin/guarden-ssh-shell-hermes-exec
    return "$rc"
}
trap cleanup EXIT
cleanup || true

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

ensure_accounts
stage_config guarden-measured.toml
stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected

staged=$GUARDEN_PREFIX/var/lib/guarden/staging/sshapp/good2
mkdir -p "$staged/.guarden/quadlet"
seed "$staged/guarden-poke.json" 'services: [sshapp-staging]'
seed "$staged/.guarden/service.yml" \
    'project: sshapp' \
    'units: .guarden/quadlet/' \
    'state:' \
    '  - data' \
    'ssh:' \
    '  - container: web' \
    '    user: hermes-exec' \
    '    key: SSH_ACCESS_KEY' \
    '    scope: tui' \
    'schema: .guarden/.env.schema'
seed "$staged/.guarden/.env.schema" \
    '# @type env' \
    'SSH_ACCESS_KEY=EXAMPLE-public-key'
seed "$staged/.guarden/quadlet/web.container" \
    '[Unit]' \
    'Description=ssh control probe' \
    '[Container]' \
    'Image=docker.io/library/nginx:1.27' \
    'Volume=data:/data'

run weedr service ingest sshapp-staging --from poke sshapp@good2
assert_exit 0

# The verbs must be root-only: the guarden account may deploy, not grant.
run runuser -u guarden -- /usr/lib/guarden/bin/weedr ssh enable --name sshapp-staging
assert_exit 2
assert_stderr_has 'may not run'

# Enable writes the host half: a Match block and a fixed helper.
run weedr ssh enable --name sshapp-staging --container web --user hermes-exec
assert_exit 0
assert_stdout_has 'ssh exposure'
sshd_dropin=/etc/ssh/sshd_config.d/50-guarden-ssh.conf
helper=/usr/local/sbin/guarden-ssh-2b2be0ec8f7a-dispatch
assert_file_exists "$sshd_dropin"
assert_file_has "$sshd_dropin" 'PermitUserEnvironment no'
permit_line=$(grep -n '^PermitUserEnvironment no$' "$sshd_dropin" | head -n 1 | cut -d: -f1)
match_line=$(grep -n '^Match User hermes-exec$' "$sshd_dropin" | head -n 1 | cut -d: -f1)
[ -n "$permit_line" ] && [ -n "$match_line" ] && [ "$permit_line" -lt "$match_line" ] \
    || _fail "PermitUserEnvironment no must be global (before Match User)"
assert_file_has "$sshd_dropin" 'Match User hermes-exec'
assert_file_has "$sshd_dropin" 'PasswordAuthentication no'
assert_file_has "$sshd_dropin" 'AllowTcpForwarding no'
getent passwd hermes-exec | grep -q 'guarden-ssh-shell-hermes-exec' || _fail 'hermes-exec has no restricted shell'
[ -d /var/empty ] || _fail 'locked SSH account home /var/empty is missing'
assert_file_exists "$helper"
if [ -e /usr/local/sbin/guarden-ssh-e31fc157f0a9-dispatch ]; then _fail 'legacy tui helper still present'; fi
if [ -e /etc/sudoers.d/guarden-ssh-e31fc157f0a9 ]; then _fail 'legacy tui sudoers still present'; fi
assert_file_has "$helper" 'env -i'
assert_file_has "$helper" 'podman exec -it sshapp-staging-web'
assert_file_has "$helper" 'XDG_RUNTIME_DIR=/run/user/'
if grep -qF 'SSH_ORIGINAL_COMMAND' "$helper"; then _fail 'helper interpolates client argv'; fi
run_installed stat -c '%U:%G %a' "$helper"
assert_stdout_has 'root:root 755'
run_installed stat -c '%U:%G %a' /etc/ssh/authorized_keys.d/hermes-exec
assert_stdout_has 'root:hermes-exec 640'
run runuser -u hermes-exec -- test -r /etc/ssh/authorized_keys.d/hermes-exec
assert_exit 0
run_installed sshd -T -C user=hermes-exec,host=localhost,addr=127.0.0.1
if ! grep -qiE '^authorizedkeysfile .*authorized_keys\.d/(%u|hermes-exec)' "$GUARDEN_STDOUT"; then
    _fail "effective sshd config lacks the user key file: $(cat "$GUARDEN_STDOUT") stderr=$(cat "$GUARDEN_STDERR")"
fi
assert_stdout_has 'allowtcpforwarding no'

# A real key is accepted; an option-bearing or private key is not.
keyfile=/tmp/hermes-exec-ed25519
run_installed ssh-keygen -q -t ed25519 -N '' -f "$keyfile"
assert_exit 0
pub=$(awk '{print $1 " " $2}' "$keyfile.pub")
run weedr ssh authorize --name sshapp-staging --container web --user hermes-exec --key "$pub"
assert_exit 0
key_path=/etc/ssh/authorized_keys.d/hermes-exec
assert_file_exists "$key_path"
assert_file_has "$key_path" 'restrict,pty,command="sudo -n /usr/local/sbin/guarden-ssh-2b2be0ec8f7a-dispatch"'
if grep -qF 'command="ssh' "$key_path"; then _fail 'key line contains a naked command option'; fi
key_count=$(grep -cF 'ssh-ed25519' "$key_path" || true)
[ "$key_count" -eq 1 ] || _fail "expected one key line, got $key_count"
run_installed visudo -cf /etc/sudoers.d/guarden-ssh-2b2be0ec8f7a
assert_exit 0
assert_file_has /etc/guarden/ssh/shells/hermes-exec.allow 'sudo -n /usr/local/sbin/guarden-ssh-2b2be0ec8f7a-dispatch'

run weedr ssh authorize --name sshapp-staging --container web --user hermes-exec --key 'option="x" ssh-ed25519 AAAA'
assert_exit 2

run weedr ssh list --name sshapp-staging
assert_exit 0
assert_stdout_has 'hermes-exec'

# A moving-tag service can be explicitly reprobed and re-rendered.
run weedr service reprobe sshapp-staging
assert_exit 0
assert_stdout_has 'reprobed sshapp-staging'

# Every grant verb is root-only, not just enable.
run runuser -u guarden -- /usr/lib/guarden/bin/weedr ssh disable --name sshapp-staging
assert_exit 2
assert_stderr_has 'may not run'
run runuser -u guarden -- /usr/lib/guarden/bin/weedr ssh revoke --name sshapp-staging --container web --user hermes-exec --key "$pub"
assert_exit 2
assert_stderr_has 'may not run'
run runuser -u guarden -- /usr/lib/guarden/bin/weedr service reprobe sshapp-staging
assert_exit 2
assert_stderr_has 'may not run'

run weedr ssh revoke --name sshapp-staging --container web --user hermes-exec --key "$pub"
assert_exit 0
if grep -qF 'ssh-ed25519' "$key_path"; then _fail 'revoked key still present'; fi
