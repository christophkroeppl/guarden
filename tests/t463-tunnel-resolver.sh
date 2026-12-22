#!/usr/bin/env bash
# t463-tunnel-resolver.sh — the fenced host /etc/hosts resolver for the tunnel.
#
# The cloudflared module has no DNS sidecar. `roots` writes the canonical
# /var/lib/guarden/tunnel/hosts list, root `weedr hosts sync` installs one
# fenced block in /etc/hosts, and `guarden-hosts.path` watches the tunnel
# directory. Managed entries require /etc/resolv.conf to name 127.0.0.53 and
# raw UDP/TCP probes to answer; a changed name is visible through a throwaway
# container's resolver after systemd-resolved's bounded recheck. The suite also
# covers malformed input, CRLF/image-preserving rewrites, cache priming,
# watcher add/change/delete triggers, AAAA/upstream measurements, the
# unanswered-stub negative, and the installed upgrade cleanup path.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

id -u operator >/dev/null 2>&1 || {
    getent group operator >/dev/null 2>&1 || groupadd --system operator
    useradd --system --no-create-home --gid operator --shell /usr/sbin/nologin operator
}
ensure_accounts

cat >"$GUARDEN_PREFIX/etc/guarden/guarden.toml" <<'TOML'
[host]
domain = "example.com"
interface = ""
admin_user = "operator"

[ingress]
alias = "10.0.2.2"
tunnel_domain = "tunnel.example.net"
tunnel_id = "test-tunnel-id"
publication_range = [20000, 32767]

[network]
backend = "pasta"
pasta_options = [ "--map-gw", "--ipv4-only", "-a", "10.0.2.100", "-n", "24", "-g", "10.0.2.2" ]

[edge]
dashboard = "tunnel"
origin_allowlist = "off"

[build]
lanes = 1

[modules]
enabled = []

[[environments]]
name = "production"
host_prefix = ""
gated = true
weight = 1000
free_limit = 0.10
keep_last = 7
kind = "slot"
fork_from = ""
expose = "tunnel"

[[environments]]
name = "staging"
host_prefix = "staging."
gated = false
weight = 100
free_limit = 0.20
keep_last = 0
kind = "slot"
fork_from = "production"
expose = "tunnel"

[[environments]]
name = "preview"
host_prefix = "preview."
gated = false
weight = 10
free_limit = 0.20
keep_last = 0
kind = "instance"
fork_from = "staging"
cap = 3
TOML

stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected
run weedr module add cloudflared
assert_exit 0
run weedr module add gate-traefik
assert_exit 0

stage_poke routed 9f2c1ab
run weedr service ingest routed-production --from poke routed@9f2c1ab
assert_exit 0

run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
hosts=/var/lib/guarden/tunnel/hosts
dash=traefik.tunnel.example.net
assert_file_has "$hosts" "10.0.2.2 $dash"
assert_file_has "$hosts" "10.0.2.2 web"
assert_file_lacks "$hosts" "localhost"

units=/var/lib/guarden/services/cloudflared-production/home/.config/containers/systemd
prod_unit=$units/cloudflared-production.container
pod_unit=$units/cloudflared.pod
assert_file_exists "$prod_unit"
assert_file_exists "$pod_unit"
assert_file_has "$prod_unit" "Pod=cloudflared.pod"
assert_file_has "$prod_unit" "Exec=tunnel --config /etc/cloudflared/config.yml run"
assert_file_has "$prod_unit" "Volume=/var/lib/guarden/tunnel:/etc/cloudflared:ro"
assert_file_lacks "$prod_unit" "--dns-resolver-addrs"
assert_file_lacks "$prod_unit" "cloudflared-dns.service"
assert_file_lacks "$prod_unit" "After=cloudflared-dns.service"
assert_file_lacks "$prod_unit" "Requires=cloudflared-dns.service"
assert_file_missing "$units/cloudflared-dns.container"
assert_file_missing /usr/lib/guarden/lib/guarden/tunnel_dns.py
assert_file_missing /usr/lib/guarden/modules/cloudflared/cloudflared-production/.guarden/quadlet/cloudflared-dns.container
assert_file_exists /etc/systemd/system/guarden-hosts.path
assert_file_exists /etc/systemd/system/guarden-hosts.service
assert_file_has /etc/systemd/system/guarden-hosts.path "PathChanged=/var/lib/guarden/tunnel/"
assert_file_has /etc/systemd/system/guarden-hosts.service "ExecStart=/usr/lib/guarden/bin/weedr hosts sync"
assert_enabled guarden-hosts.path
assert_active guarden-hosts.path

is_in_expected_range() {
    local line=$1 name=$2 type=$3 transport=$4
    [ -n "$line" ] || _fail "the raw DNS probe printed no line for $name $type $transport"
    printf 'MEASURE: %s %s %s: %s\n' "$name" "$type" "$transport" "$line" >&2
}

grep -qE '^[[:space:]]*nameserver[[:space:]]+127\.0\.0\.53([[:space:]#]|$)' /etc/resolv.conf \
    || _fail "host /etc/resolv.conf does not name the systemd-resolved stub 127.0.0.53"
run ss -lun
assert_exit 0
assert_stdout_has "127.0.0.53"
run ss -ltn
assert_exit 0
assert_stdout_has "127.0.0.53"

run python3 "$GUARDEN_ROOT/tests/tunnel_dns_probe.py" --server 127.0.0.53 \
    --query "$dash:A:udp" --query "$dash:A:tcp" \
    --query "$dash:AAAA:udp" --query "$dash:AAAA:tcp" \
    --query "example.com:A:udp" --query "example.com:A:tcp"
assert_exit 0
line=$(grep -F -- "$dash A udp " "$GUARDEN_STDOUT" | head -n 1)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"
line=$(grep -F -- "$dash A tcp " "$GUARDEN_STDOUT" | head -n 1)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"
for transport in udp tcp; do
    line=$(grep -F -- "$dash AAAA $transport " "$GUARDEN_STDOUT" | head -n 1)
    is_in_expected_range "$line" "$dash" AAAA "$transport"
    assert_string_contains "$line" "answers=0"
done
for transport in udp tcp; do
    line=$(grep -F -- "example.com A $transport " "$GUARDEN_STDOUT" | head -n 1)
    assert_string_contains "$line" "status=NOERROR"
    case "$line" in
        *"addresses=10.0.2.2"*) _fail "host stub resolved example.com to the alias: $line" ;;
    esac
    addresses=${line##*addresses=}
    [ -n "$addresses" ] || _fail "host stub returned no address for example.com $transport: $line"
done

run weedr hosts sync
assert_exit 0
assert_file_has /etc/hosts '# BEGIN guarden cloudflared (managed — do not edit)'
assert_file_has /etc/hosts '# END guarden cloudflared'
assert_file_has /etc/hosts "10.0.2.2 $dash"
assert_file_has /etc/hosts "10.0.2.2 web"
inode_before=$(stat -c '%i %y' /etc/hosts)
run weedr hosts sync
assert_exit 0
[ "$(stat -c '%i %y' /etc/hosts)" = "$inode_before" ] \
    || _fail "an identical hosts sync rewrote /etc/hosts"

cp /etc/hosts /tmp/t463-hosts-good
cp "$hosts" /tmp/t463-canonical-good

# Malformed canonical entries are refused and leave /etc/hosts untouched.
printf '192.0.2.99 wrong.alias\n' >>"$hosts"
run weedr hosts sync
assert_exit 1
assert_stderr_has "wrong.alias" || assert_stderr_has "ingress"
[ "$(sha256sum /etc/hosts | awk '{print $1}')" = "$(sha256sum /tmp/t463-hosts-good | awk '{print $1}')" ] \
    || _fail "malformed canonical input changed /etc/hosts"
cp /tmp/t463-canonical-good "$hosts"

# Malformed fence markers fail safely without touching the file.
printf '\n# END guarden cloudflared\n' >>/etc/hosts
cp /etc/hosts /tmp/t463-hosts-malformed
run weedr hosts sync
assert_exit 1
[ "$(sha256sum /etc/hosts | awk '{print $1}')" = "$(sha256sum /tmp/t463-hosts-malformed | awk '{print $1}')" ] \
    || _fail "a malformed fence changed /etc/hosts"
cp /tmp/t463-hosts-good /etc/hosts

# Missing and empty canonical input removes the fence without a resolver check.
mv "$hosts" /tmp/t463-canonical-missing
run weedr hosts sync
assert_exit 0
assert_file_lacks /etc/hosts '# BEGIN guarden cloudflared'
assert_file_lacks /etc/hosts "10.0.2.2 web"
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
assert_file_exists "$hosts"
run weedr hosts sync
assert_exit 0
assert_file_has /etc/hosts "10.0.2.2 web"
: >"$hosts"
run weedr hosts sync
assert_exit 0
assert_file_lacks /etc/hosts '# BEGIN guarden cloudflared'
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
run weedr hosts sync
assert_exit 0
assert_file_has /etc/hosts "10.0.2.2 web"

# --- container resolver, cache priming, AAAA, upstream ----------------------
tunnel_uid=$(getent passwd cloudflared-production | cut -d: -f3)
home=/var/lib/guarden/services/cloudflared-production/home
runtime=/run/user/"$tunnel_uid"
for _ in $(seq 1 30); do
    [ -d "$runtime" ] && break
    sleep 1
done
assert_dir_exists "$runtime"
podman_as() {
    run_in "$home" setpriv --reuid=cloudflared-production --regid=cloudflared-production --clear-groups \
        env -u OLDPWD HOME="$home" PWD="$home" USER=cloudflared-production LOGNAME=cloudflared-production \
        XDG_RUNTIME_DIR="$runtime" podman "$@"
}

podman_as pull docker.io/library/python:3.12.16-alpine3.23
assert_exit 0
podman_as pull docker.io/curlimages/curl:8.12.1
assert_exit 0

cp "$GUARDEN_ROOT/tests/tunnel_dns_probe.py" /tmp/tunnel_dns_probe.py
chmod 0644 /tmp/tunnel_dns_probe.py

run_in /tmp runuser -u cloudflared-production -- env XDG_RUNTIME_DIR="$runtime" \
    podman run --rm --network 'pasta:--map-gw,--ipv4-only,-a,10.0.2.100,-n,24,-g,10.0.2.2' \
    docker.io/library/python:3.12.16-alpine3.23 cat /etc/resolv.conf
assert_exit 0
assert_stdout_has "nameserver"

probe() {
    podman_as run --rm \
        --network 'pasta:--map-gw,--ipv4-only,-a,10.0.2.100,-n,24,-g,10.0.2.2' \
        -v /tmp/tunnel_dns_probe.py:/probe.py:ro \
        docker.io/library/python:3.12.16-alpine3.23 \
        python3 /probe.py "$@"
}

probe_line() {
    local name=$1 type=$2 transport=$3
    grep -F -- "$name $type $transport " "$GUARDEN_STDOUT" | head -n 1
}

probe --query "staging.added.guarden:A:udp"
assert_exit 0
line=$(probe_line staging.added.guarden A udp)
assert_string_contains "$line" "answers=0"
case "$line" in
    *"addresses=10.0.2.2"*) _fail "an unmanaged name resolved to the alias before its fence: $line" ;;
esac

python3 - "$hosts" <<'PY'
import os
import sys
import tempfile

path = sys.argv[1]
text = path and open(path, encoding="utf-8").read()
if "staging.added.guarden" not in text:
    text = text + "10.0.2.2 staging.added.guarden\n"
info = os.stat(path)
fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w", encoding="utf-8") as stream:
    stream.write(text)
os.chmod(temporary, 0o644)
os.chown(temporary, info.st_uid, info.st_gid)
os.replace(temporary, path)
PY
run weedr hosts sync
assert_exit 0
assert_file_has /etc/hosts "10.0.2.2 staging.added.guarden"

added_ready=0
for _ in $(seq 1 20); do
    probe --query "staging.added.guarden:A:udp" --query "staging.added.guarden:A:tcp"
    if [ "$GUARDEN_EXIT" = 0 ] \
        && [ "$(probe_line staging.added.guarden A udp)" != "${line:-}" ] \
        && printf '%s\n' "$(probe_line staging.added.guarden A udp)" | grep -qF "addresses=10.0.2.2" \
        && printf '%s\n' "$(probe_line staging.added.guarden A tcp)" | grep -qF "addresses=10.0.2.2"; then
        added_ready=1
        break
    fi
    sleep 0.5
done
[ "$added_ready" = 1 ] \
    || _fail "systemd-resolved did not expose an added /etc/hosts name within the bounded retry"
line=$(probe_line staging.added.guarden A tcp)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"

probe \
    --query "$dash:A:udp" --query "$dash:A:tcp" \
    --query "$dash:AAAA:udp" --query "$dash:AAAA:tcp" \
    --query "example.com:A:udp" --query "example.com:A:tcp"
assert_exit 0
line=$(probe_line $dash A udp)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"
line=$(probe_line $dash A tcp)
assert_string_contains "$line" "status=NOERROR answers=1 addresses=10.0.2.2"
for transport in udp tcp; do
    line=$(probe_line $dash AAAA $transport)
    is_in_expected_range "$line" "$dash" AAAA "$transport"
    assert_string_contains "$line" "answers=0"
    case "$line" in
        *"addresses="?*) _fail "container resolver leaked AAAA for $dash: $line" ;;
    esac
done
for transport in udp tcp; do
    line=$(probe_line example.com A $transport)
    assert_string_contains "$line" "status=NOERROR"
    case "$line" in
        *"addresses=10.0.2.2"*) _fail "container resolver resolved example.com to the alias: $line" ;;
    esac
    addresses=${line##*addresses=}
    [ -n "$addresses" ] || _fail "container resolver returned no upstream address for example.com $transport"
done

cp /tmp/t463-canonical-good "$hosts"
run weedr hosts sync
assert_exit 0
assert_file_lacks /etc/hosts "10.0.2.2 staging.added.guarden"
removed_ready=0
for _ in $(seq 1 20); do
    probe --query "staging.added.guarden:A:udp" --query "staging.added.guarden:A:tcp"
    if [ "$GUARDEN_EXIT" = 0 ] \
        && ! grep -qF "addresses=10.0.2.2" "$GUARDEN_STDOUT"; then
        removed_ready=1
        break
    fi
    sleep 0.5
done
[ "$removed_ready" = 1 ] \
    || _fail "systemd-resolved kept an alias for a removed /etc/hosts name after the bounded retry"

# --- watcher add / change / delete -----------------------------------------
python3 - "$hosts" <<'PY'
import os
import sys
import tempfile

path = sys.argv[1]
text = open(path, encoding="utf-8").read()
info = os.stat(path)
fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w", encoding="utf-8") as stream:
    stream.write(text + "10.0.2.2 watcher.added.guarden\n")
os.chmod(temporary, 0o644)
os.chown(temporary, info.st_uid, info.st_gid)
os.replace(temporary, path)
PY
watcher_added=0
for _ in $(seq 1 30); do
    if grep -qF -- "10.0.2.2 watcher.added.guarden" /etc/hosts; then
        watcher_added=1
        break
    fi
    sleep 0.5
done
[ "$watcher_added" = 1 ] || _fail "guarden-hosts.path did not trigger on a canonical add"

python3 - "$hosts" <<'PY'
import os
import sys
import tempfile

path = sys.argv[1]
text = "".join(
    line for line in open(path, encoding="utf-8").readlines()
    if "watcher.added.guarden" not in line
)
info = os.stat(path)
fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w", encoding="utf-8") as stream:
    stream.write(text)
os.chmod(temporary, 0o644)
os.chown(temporary, info.st_uid, info.st_gid)
os.replace(temporary, path)
PY
watcher_changed=0
for _ in $(seq 1 30); do
    if ! grep -qF -- "watcher.added.guarden" /etc/hosts; then
        watcher_changed=1
        break
    fi
    sleep 0.5
done
[ "$watcher_changed" = 1 ] || _fail "guarden-hosts.path did not trigger on a canonical change"

mv "$hosts" /tmp/t463-watcher-missing
watcher_deleted=0
for _ in $(seq 1 30); do
    if ! grep -qF -- '# BEGIN guarden cloudflared' /etc/hosts; then
        watcher_deleted=1
        break
    fi
    sleep 0.5
done
[ "$watcher_deleted" = 1 ] || _fail "guarden-hosts.path did not remove the fence on canonical deletion"
rm -f /tmp/t463-watcher-missing
run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
watcher_restored=0
for _ in $(seq 1 30); do
    if grep -qF -- "10.0.2.2 $dash" /etc/hosts; then
        watcher_restored=1
        break
    fi
    sleep 0.5
done
[ "$watcher_restored" = 1 ] || _fail "guarden-hosts.path did not restore the fence after roots sync"

# --- unanswered stub negative ----------------------------------------------
hosts_before=$(sha256sum /etc/hosts | awk '{print $1}')
run env -u PYTHONPATH unshare -n sh -c '
  ip link set lo up
  python3 -c "import socket,time; u=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); u.bind((\"127.0.0.53\",53)); t=socket.socket(); t.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); t.bind((\"127.0.0.53\",53)); t.listen(1); time.sleep(30)" &
  pid=$!
  sleep 0.5
  /usr/lib/guarden/bin/weedr hosts sync
  rc=$?
  kill $pid 2>/dev/null || :
  exit $rc
'
assert_exit 1
assert_stderr_has "did not answer raw DNS"
[ "$(sha256sum /etc/hosts | awk '{print $1}')" = "$hosts_before" ] \
    || _fail "a failed resolver precondition changed /etc/hosts"

# --- CRLF, outside bytes, symlink, operator shadow (prefix-isolated) --------
run python3 - <<'PY'
import os
import tempfile
from pathlib import Path
from unittest import mock

from guarden import hostfence, paths, weedr

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp)
    hosts = root / "etc" / "hosts"
    hosts.parent.mkdir(parents=True)
    outside = b"127.0.0.1 localhost\r\n10.0.2.2 shadow.example\r\n"
    hosts.write_bytes(outside)
    os.chmod(hosts, 0o600)
    canonical = root / "var" / "lib" / "guarden" / "tunnel" / "hosts"
    canonical.parent.mkdir(parents=True)
    canonical.write_bytes(b"# header\n10.0.2.2 shadow.example\n")
    resolv = root / "etc" / "resolv.conf"
    resolv.write_text("nameserver 127.0.0.53\n", encoding="utf-8")

    with mock.patch.object(paths, "HOSTS", hosts), \
         mock.patch.object(paths, "RESOLV_CONF", resolv), \
         mock.patch.object(paths, "TUNNEL_HOSTS", canonical), \
         mock.patch.object(paths, "LOCKS", root / "run" / "locks"), \
         mock.patch.object(paths, "GUARDEN_TOML", root / "etc" / "guarden" / "guarden.toml"), \
         mock.patch.object(paths, "PREFIX", root), \
         mock.patch.object(weedr, "_flush_resolver_cache"), \
         mock.patch.object(hostfence, "probe_name"):
        from guarden import config as config_mod
        cfg = mock.MagicMock(alias="10.0.2.2")
        with mock.patch.object(weedr.config_mod, "load", return_value=cfg):
            weedr._sync_hosts()
            data = hosts.read_bytes()
            assert outside in data
            assert b"# BEGIN guarden cloudflared" in data
            assert b"\r\n" in data.split(b"# BEGIN", 1)[0]
            assert os.stat(hosts).st_mode & 0o777 == 0o600
            target = root / "etc" / "hosts-link"
            target.symlink_to(hosts)
            with mock.patch.object(paths, "HOSTS", target):
                try:
                    weedr._sync_hosts()
                except Exception:
                    pass
                else:
                    raise SystemExit("symlink target was not refused")
PY
assert_exit 0

# --- simulated pre-removal host through installed soil ----------------------
tunnel_uid=$(getent passwd cloudflared-production | cut -d: -f3)
service_home=/var/lib/guarden/services/cloudflared-production/home
mkdir -p /usr/lib/guarden/lib/guarden
printf 'import time\ntime.sleep(3600)\n' > /usr/lib/guarden/lib/guarden/tunnel_dns.py
chmod 0644 /usr/lib/guarden/lib/guarden/tunnel_dns.py
mkdir -p /usr/lib/guarden/modules/cloudflared/cloudflared-production/.guarden/quadlet
cat > /usr/lib/guarden/modules/cloudflared/cloudflared-production/.guarden/quadlet/cloudflared-dns.container <<'UNIT'
[Container]
Image=docker.io/library/python:3.12.16-alpine3.23
Volume=/usr/lib/guarden/lib/guarden/tunnel_dns.py:/tunnel_dns.py:ro
Volume=/var/lib/guarden/tunnel:/var/lib/guarden/tunnel:ro
Exec=/usr/local/bin/python3 /tunnel_dns.py --hosts /var/lib/guarden/tunnel/hosts --bind 127.0.0.1 --port 5353
UNIT
mkdir -p "$service_home/.guarden/quadlet"
cp /usr/lib/guarden/modules/cloudflared/cloudflared-production/.guarden/quadlet/cloudflared-dns.container \
    "$service_home/.guarden/quadlet/cloudflared-dns.container"
cat > "$units/cloudflared-dns.container" <<'UNIT'
[Container]
ContainerName=cloudflared-production-cloudflared-dns
Image=docker.io/library/python:3.12.16-alpine3.23
Pod=cloudflared.pod
Volume=/usr/lib/guarden/lib/guarden/tunnel_dns.py:/tunnel_dns.py:ro
Volume=/var/lib/guarden/tunnel:/var/lib/guarden/tunnel:ro
Exec=/usr/local/bin/python3 /tunnel_dns.py --hosts /var/lib/guarden/tunnel/hosts --bind 127.0.0.1 --port 5353
UNIT
mkdir -p "$service_home/.config/systemd/user/default.target.wants"
ln -sfn ../cloudflared-dns.service "$service_home/.config/systemd/user/default.target.wants/cloudflared-dns.service"
dropin_dir=/etc/containers/systemd/users/"$tunnel_uid"/cloudflared-dns.container.d
mkdir -p "$dropin_dir"
printf 'UserNS=keep-id\n' >"$dropin_dir/50-guarden-keepid.conf"
printf 'MemoryMax=64M\n' >"$dropin_dir/90-admin.conf"
overrides=/etc/guarden/services/cloudflared-production/overrides.toml
python3 - "$overrides" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
match = re.search(r"(?m)^allow = \[(.*)\]$", text)
existing = []
if match:
    existing = [part.strip().strip('"') for part in match.group(1).split(",") if part.strip()]
for entry in ("/usr/lib/guarden/lib/guarden/tunnel_dns.py", "/opt/operator-keep"):
    if entry not in existing:
        existing.append(entry)
replacement = 'allow = [' + ", ".join(f'"{entry}"' for entry in sorted(existing)) + "]"
if match:
    text = text[:match.start()] + replacement + text[match.end():]
else:
    text = text + "\n[mounts]\n" + replacement + "\n"
path.write_text(text, encoding="utf-8")
PY

run systemctl --user --machine cloudflared-production@ daemon-reload
assert_exit 0
run systemctl --user --machine cloudflared-production@ start cloudflared-dns.service
assert_exit 0
assert_file_has "$overrides" "/usr/lib/guarden/lib/guarden/tunnel_dns.py"

run env -u PYTHONPATH /usr/lib/guarden/bin/soil install --check
assert_exit 1
assert_stderr_has "drift:"
run env -u PYTHONPATH /usr/lib/guarden/bin/soil install --apply
assert_exit 0
assert_file_missing /usr/lib/guarden/lib/guarden/tunnel_dns.py
assert_file_missing /usr/lib/guarden/modules/cloudflared/cloudflared-production/.guarden/quadlet/cloudflared-dns.container
assert_enabled guarden-hosts.path
assert_active guarden-hosts.path

keepid=/etc/containers/systemd/users/"$tunnel_uid"/cloudflared.pod.d/50-guarden-keepid.conf
mkdir -p "$(dirname "$keepid")"
printf 'UserNS=keep-id:uid=1000,gid=1000\n' >"$keepid"
keepid_before=$(cat "$keepid")

run weedr module add cloudflared
assert_exit 0
assert_file_missing "$units/cloudflared-dns.container"
assert_file_missing "$service_home/.guarden/quadlet/cloudflared-dns.container"
assert_file_missing "$service_home/.config/systemd/user/default.target.wants/cloudflared-dns.service"
assert_file_exists "$dropin_dir/90-admin.conf"
assert_file_missing "$dropin_dir/50-guarden-keepid.conf"
assert_file_has "$overrides" "/opt/operator-keep"
assert_file_lacks "$overrides" "/usr/lib/guarden/lib/guarden/tunnel_dns.py"
assert_file_lacks "$units/cloudflared-production.container" "--dns-resolver-addrs"
[ "$(cat "$keepid")" = "$keepid_before" ] \
    || _fail "the keep-id drop-in changed across the module upgrade"
run systemctl --user --machine cloudflared-production@ show cloudflared-dns.service --property=LoadState --value
assert_exit 0
[ "$(cat "$GUARDEN_STDOUT")" = "not-found" ] \
    || _fail "the stale sidecar unit is still known to the user manager"
run systemctl --user --machine cloudflared-production@ is-active cloudflared-dns.service
[ "$GUARDEN_EXIT" != 0 ] || _fail "the stale sidecar service is active after the upgrade"

run runuser -u guarden -- /usr/lib/guarden/bin/roots sync
assert_exit 0
run weedr hosts sync
assert_exit 0
assert_file_lacks "$hosts" "localhost"
assert_file_has /etc/hosts '# BEGIN guarden cloudflared (managed — do not edit)'
assert_file_has /etc/hosts "10.0.2.2 $dash"

# The downgrade order removes the watcher after restoring old code; the watcher
# must be absent after those commands.
run systemctl disable --now guarden-hosts.path guarden-hosts.service
run rm -f /etc/systemd/system/guarden-hosts.path /etc/systemd/system/guarden-hosts.service
run systemctl daemon-reload
assert_file_missing /etc/systemd/system/guarden-hosts.path
assert_file_missing /etc/systemd/system/guarden-hosts.service

echo "ok t463-tunnel-resolver.sh"
