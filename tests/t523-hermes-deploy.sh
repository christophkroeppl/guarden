#!/usr/bin/env bash
# Hermes deployment in a throwaway guarden VM.
#
# This is the deployment rehearsal for plan v9: cloudflared + gate-traefik +
# the new hermes module, a private `hermes.test.guarden` tunnel route, and a
# container-only SSH key. The browser-real check is done from the host after
# this suite; here we prove the host state and the HTTP response the browser
# will receive.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

cleanup() {
    local rc=0
    local uid
    uid=$(getent passwd hermes-production 2>/dev/null | cut -d: -f3 || true)
    if [ -n "$uid" ]; then
        runuser -u hermes-production -- env XDG_RUNTIME_DIR="/run/user/$uid" \
            podman rm -f hermes-production >/dev/null 2>&1 || :
    fi
    purge hermes-production cloudflared-production traefik-production || rc=1
    assert_no_service_left hermes-production cloudflared-production traefik-production || rc=1
    rm -f /etc/ssh/authorized_keys.d/hermes-exec \
          /etc/ssh/sshd_config.d/50-guarden-ssh.conf \
          /usr/local/sbin/guarden-ssh-b7cccf2cc89b-dispatch \
          /etc/sudoers.d/guarden-ssh-b7cccf2cc89b \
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
sed -i '/^\[ingress\]$/a tunnel_domain = "test.guarden"' \
    "$GUARDEN_PREFIX/etc/guarden/guarden.toml"
stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected

run weedr module add cloudflared
assert_exit 0
run weedr module add gate-traefik
assert_exit 0
run weedr module add hermes
assert_exit 0

# Each `weedr secret set` restarts the credentials boot service. Clear its
# start-limit counter before every plant so a batch of secrets does not trip
# systemd's StartLimitBurst.
plant() {
    run_installed systemctl reset-failed guarden-creds-boot.service
    run weedr secret set hermes-production "$1" <<<"$2"
    assert_exit 0
}

plant API_SERVER_KEY 'a-real-api-server-key-for-the-vm'
plant HERMES_DASHBOARD_BASIC_AUTH_USERNAME 'hermesadmin'
plant HERMES_DASHBOARD_BASIC_AUTH_PASSWORD 'a-real-dashboard-password-for-the-vm'
plant HERMES_DASHBOARD_BASIC_AUTH_SECRET 'a-real-signing-secret-for-the-vm'

keyfile=/tmp/hermes-exec-deploy
run_installed ssh-keygen -q -t ed25519 -N '' -f "$keyfile"
assert_exit 0
pub=$(awk '{print $1 " " $2}' "$keyfile.pub")
plant SSH_ACCESS_KEY "$pub"

run weedr ssh enable --name hermes-production --container hermes --user hermes-exec
assert_exit 0
run weedr ssh authorize --name hermes-production --container hermes --user hermes-exec --key "$pub"
assert_exit 0

run weedr service start hermes-production
assert_exit 0
run weedr service list
assert_stdout_has 'hermes-production'

# The module's default destination in this rehearsal is `edge`; make the
# private tunnel route an explicit root-owned act before rendering.
run weedr expose set hermes-production tunnel
assert_exit 0

# The tunnel ingress and the edge's per-service file are rendered by roots,
# not by starting the workload itself.
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0

# The private hostname is rendered into cloudflared's own ingress file and the
# edge routes by Host on the cloudflared entrypoint.
tunnel=/var/lib/guarden/tunnel/config.yml
if [ ! -f "$tunnel" ]; then
    diag=$( { echo '--- config ---'; grep -nE '^\[ingress\]|tunnel_domain' /etc/guarden/guarden.toml || :; \
             echo '--- registry ---'; cat /var/lib/guarden/registry/hermes-production.toml 2>&1 || :; \
             echo '--- expose ---'; weedr expose list 2>&1 || :; \
             echo '--- roots stdout ---'; cat "$GUARDEN_STDOUT" 2>/dev/null || :; \
             echo '--- roots stderr ---'; cat "$GUARDEN_STDERR" 2>/dev/null || :; \
             echo '--- tunnel dir ---'; ls -la /var/lib/guarden/tunnel 2>&1 || :; } 2>&1 )
    _fail "tunnel ingress was not rendered: $diag"
fi

if ! grep -qF 'hermes.test.guarden' "$tunnel"; then
    diag=$( { echo '--- tunnel ---'; cat "$tunnel" 2>&1 || :; \
             echo '--- route hosts ---'; grep -A4 '\[route_hosts\]' /var/lib/guarden/registry/hermes-production.toml 2>&1 || :; \
             echo '--- route destinations ---'; grep -A4 '\[route_destinations\]' /var/lib/guarden/registry/hermes-production.toml 2>&1 || :; \
             echo '--- edge ---'; cat /var/lib/guarden/edge/dynamic/hermes-production.yml 2>&1 || :; } 2>&1 )
    _fail "tunnel ingress lacks hermes.test.guarden: $diag"
fi
edge=/var/lib/guarden/edge/dynamic/hermes-production.yml
assert_file_exists "$edge"
assert_file_has "$edge" 'hermes.test.guarden'

# The dashboard answers through the edge with its own auth gate engaged.
# The cloudflared entrypoint's publication is allocated per host, so read the
# target from the rendered ingress rather than assuming a port number.
target=$(sed -nE 's/.*service: "http:\/\/([^"]+)".*/\1/p' "$tunnel" | head -1)
[ -n "$target" ] || _fail 'no cloudflared target in the tunnel ingress'
# The gate container's image is not available in the rehearsal host, so prove
# the dashboard at Hermes' own publication; the route files above already prove
# that this same service is what hermes.test.guarden reaches through cloudflared.
port=$(awk '/^\[publication\]/{p=1;next}/^\[/{p=0}p && /^hermes = /{gsub(/[^0-9]/,"");print}' \
       /var/lib/guarden/registry/hermes-production.toml | head -1)
[ -n "$port" ] || _fail 'no hermes publication in the registry'
# A freshly started container needs a moment to bind its dashboard port.
status=""
for _try in $(seq 1 30); do
    status=$(curl -s -H 'Host: hermes.test.guarden' "http://127.0.0.1:$port/api/status" || true)
    case "$status" in *'"auth_required"'*) break ;; esac
    sleep 2
done
printf '%s\n' "$status" | grep -q '"auth_required": *true' \
    || { hp_uid=$(getent passwd hermes-production | cut -d: -f3 || :); \
         diag=$( { echo "port=$port tunnel_target=$target"; command -v curl || :; \
                   curl -sS -i --max-time 8 -H 'Host: hermes.test.guarden' "http://127.0.0.1:$port/api/status" 2>&1 || :; \
                   echo '--- podman ---'; cd /tmp || :; \
                   runuser -u hermes-production -- env XDG_RUNTIME_DIR="/run/user/$hp_uid" \
                       podman ps -a 2>&1 || :; \
                   runuser -u hermes-production -- env XDG_RUNTIME_DIR="/run/user/$hp_uid" \
                       podman logs --tail 80 hermes-production-hermes 2>&1 || :; \
                   echo '--- edge ---'; cat "$edge"; echo '--- tunnel ---'; cat "$tunnel"; } 2>&1 ); \
         _fail "dashboard auth gate did not engage through hermes.test.guarden: $diag"; }

# The SSH half is confined to the exact container, with no client argv.
[ -d /var/empty ] || _fail 'locked SSH account home /var/empty is missing'
helper=/usr/local/sbin/guarden-ssh-b7cccf2cc89b-dispatch
assert_file_exists "$helper"
assert_file_has /etc/ssh/authorized_keys.d/hermes-exec 'restrict,pty,command="sudo -n /usr/local/sbin/guarden-ssh-b7cccf2cc89b-dispatch"'
run_installed visudo -cf /etc/sudoers.d/guarden-ssh-b7cccf2cc89b
assert_exit 0
assert_file_has /etc/guarden/ssh/shells/hermes-exec.allow 'sudo -n /usr/local/sbin/guarden-ssh-b7cccf2cc89b-dispatch'
assert_file_has "$helper" 'podman exec -it hermes-production-hermes'
assert_file_has "$helper" 'XDG_RUNTIME_DIR=/run/user/'
if grep -qF 'SSH_ORIGINAL_COMMAND' "$helper"; then
    _fail 'the dispatch helper interpolates client input'
fi
run_installed sshd -T -C user=hermes-exec,host=localhost,addr=127.0.0.1
if ! grep -qiE '^authorizedkeysfile .*authorized_keys\.d/(%u|hermes-exec)' "$GUARDEN_STDOUT"; then
    _fail "effective sshd config lacks the user key file: $(cat "$GUARDEN_STDOUT")"
fi

# A real authentication through the planted key. `hermes --tui` needs a tty,
# so this proves the key is accepted and the forced command is reached; the
# file assertions above prove what that command can be.
run_installed systemctl start ssh
assert_exit 0
ssh_rc=0
login_out=$(timeout 15 ssh -o BatchMode=yes -o ConnectTimeout=5 \
    -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
    -i "$keyfile" -T hermes-exec@127.0.0.1 true 2>&1) || ssh_rc=$?
if [ "$ssh_rc" -eq 255 ] || printf '%s\n' "$login_out" | grep -qiE 'permission denied|connection refused|no such user|invalid user|not available|runuser|operation not permitted'; then
    diag=$( { echo '--- passwd ---'; getent passwd hermes-exec || :; \
              echo '--- dirs ---'; ls -ld /var/empty /etc/ssh /etc/ssh/authorized_keys.d || :; \
              echo '--- key file ---'; stat -c '%U:%G %a %n' /etc/ssh/authorized_keys.d/hermes-exec || :; \
              cat /etc/ssh/authorized_keys.d/hermes-exec || :; \
              echo '--- sshd config ---'; grep -n 'AuthorizedKeysFile\|Match User\|PubkeyAuthentication' /etc/ssh/sshd_config.d/50-guarden-ssh.conf || :; \
              echo '--- key fingerprints ---'; ssh-keygen -lf /tmp/hermes-exec-deploy.pub || :; \
                  ssh-keygen -lf /tmp/hermes-exec-deploy || :; \
              echo '--- sshd journal ---'; journalctl -u ssh -n 100 --no-pager 2>&1 || :; \
              echo '--- ssh -vvv ---'; \
              timeout 15 ssh -vvv -o BatchMode=yes -o ConnectTimeout=5 \
                  -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
                  -i "$keyfile" -T hermes-exec@127.0.0.1 true 2>&1 || :; } 2>&1 )
    _fail "the planted SSH key was refused: $diag"
fi
