#!/usr/bin/env bash
# The manifest's `build:` entries, built from the staged poke tree.
#
# The subject is the pair the verb had wrong: it must read each container's own
# dockerfile from the manifest instead of the app root's first Containerfile,
# and it must build the tree being deployed (`--from poke`) instead of the
# previous tree already installed in the service home. The fixture's root
# Containerfile is deliberately invalid, so a successful build proves the
# recipe was the one named by the manifest entry.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

ensure_accounts
stage_config guarden-measured.toml
stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_exit 0

run podman --version
assert_exit 0

cleanup() {
    runuser -u manifest-build-staging -- env -C /tmp podman rmi \
        localhost/manifest-build-web:latest >/dev/null 2>&1 || :
    purge manifest-build-staging
}
trap cleanup EXIT
cleanup

stage_poke manifest-build 9f2c1ab
run weedr service ingest manifest-build-staging --from poke manifest-build@9f2c1ab
assert_exit 0

run weedr service build manifest-build-staging --from poke manifest-build@9f2c1ab
assert_exit 0
assert_stdout_has "localhost/manifest-build-web:latest"

run runuser -u manifest-build-staging -- env -C /tmp podman image exists \
    localhost/manifest-build-web:latest
assert_exit 0

# A tree the verb is not allowed to name is refused, not half-built.
run weedr service build manifest-build-staging --from poke manifest-build@../../etc
assert_exit 1
assert_stderr_has "staged tree"
