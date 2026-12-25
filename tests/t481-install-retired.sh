#!/usr/bin/env bash
# soil install converges even when the checkout still carries a retired file,
# and --check still reports a tampered, extra or wrongly owned installed file.
#
# A retired installed path is one a past version shipped and the current one
# must not: `lib/guarden/tunnel_dns.py` and the cloudflared DNS sidecar's
# container. The predicates refuse them outright, so an installer that copied
# them from a checkout that still held them converged to a state its own
# check rejected, on every run. The copy loops therefore never install a
# retired path, whatever the checkout holds, and the comparison loops never
# expect one.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

rm -rf /usr/lib/guarden /usr/local/src/guarden
rm -f /etc/guarden/guarden.toml

run soil install --apply
assert_exit 0
run soil install --check
assert_exit 0
assert_stderr_empty

# The triggering condition: the checkout the programs run from still carries
# both retired files, as a checkout updated by overlay rather than by git
# does. The apply has to converge over them and install neither.
printf '# retired\n' >"$GUARDEN_ROOT/src/guarden/tunnel_dns.py"
mkdir -p "$GUARDEN_ROOT/modules/cloudflared/cloudflared-production/.guarden/quadlet"
printf '# retired\n' >"$GUARDEN_ROOT/modules/cloudflared/cloudflared-production/.guarden/quadlet/cloudflared-dns.container"

run soil install --apply
assert_exit 0
assert_file_missing /usr/lib/guarden/lib/guarden/tunnel_dns.py
assert_file_missing /usr/lib/guarden/modules/cloudflared/cloudflared-production/.guarden/quadlet/cloudflared-dns.container
run soil install --check
assert_exit 0
assert_stderr_empty

printf '\n# tampered\n' >>/usr/lib/guarden/lib/guarden/hostprep.py
run soil install --check
assert_exit 1
assert_stderr_has "drift: guarden's programs are installed root-owned"
run soil install --apply
assert_exit 0

printf 'extra\n' >/usr/lib/guarden/lib/guarden/extra_t481.py
run soil install --check
assert_exit 1
assert_stderr_has "drift: guarden's programs are installed root-owned"
run soil install --apply
assert_exit 0
assert_file_missing /usr/lib/guarden/lib/guarden/extra_t481.py

printf '\n# tampered\n' >>/usr/lib/guarden/modules/homepage/module.toml
run soil install --check
assert_exit 1
assert_stderr_has "drift: guarden's module definitions are installed"
run soil install --apply
assert_exit 0

printf 'extra\n' >/usr/lib/guarden/modules/homepage/extra_t481.toml
run soil install --check
assert_exit 1
assert_stderr_has "drift: guarden's module definitions are installed"
run soil install --apply
assert_exit 0
assert_file_missing /usr/lib/guarden/modules/homepage/extra_t481.toml

chown guarden:guarden /usr/lib/guarden/lib/guarden/hostprep.py
run soil install --check
assert_exit 1
assert_stderr_has "drift: guarden's programs are installed root-owned"
run soil install --apply
assert_exit 0

chown guarden:guarden /usr/lib/guarden/modules/homepage/module.toml
run soil install --check
assert_exit 1
assert_stderr_has "drift: guarden's module definitions are installed"
run soil install --apply
assert_exit 0

run soil install --check
assert_exit 0
assert_stderr_empty
