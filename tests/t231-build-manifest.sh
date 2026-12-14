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
# The second half is the failure contract: one broken entry must leave the
# already-built `:latest` tags untouched. The web image is built and recorded
# first, the api recipe is broken, and the id is compared after the failure.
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
        localhost/manifest-build-web:latest localhost/manifest-build-api:latest \
        >/dev/null 2>&1 || :
    purge manifest-build-staging
}
trap cleanup EXIT
cleanup

stage_poke manifest-build 9f2c1ab
run weedr service ingest manifest-build-staging --from poke manifest-build@9f2c1ab
assert_exit 0

home=/var/lib/guarden/services/manifest-build-staging/home
staged=/var/lib/guarden/staging/manifest-build/9f2c1ab
image_id() {
    runuser -u manifest-build-staging -- env -C /tmp podman image inspect \
        --format '{{.Id}}' "$1" 2>/dev/null || true
}

# An image that predates the failing build.
runuser -u manifest-build-staging -- env -C "$home" podman build -q \
    -f recipes/web/Containerfile -t localhost/manifest-build-web:latest . >/dev/null
before=$(image_id localhost/manifest-build-web:latest)
[ -n "$before" ] || _fail "the pre-build image was not created"

# api's recipe fails, so the retag of web's candidate must not happen.
run weedr service build manifest-build-staging --from poke manifest-build@9f2c1ab
assert_exit 1
assert_stderr_has "podman build exited"
[ "$(image_id localhost/manifest-build-web:latest)" = "$before" ] \
    || _fail "a failed second build retagged the first image"

# The same tree, with the broken recipe repaired, builds every entry.
printf 'FROM scratch\nCOPY marker /marker\n' >"$staged/recipes/broken/Containerfile"
run weedr service build manifest-build-staging --from poke manifest-build@9f2c1ab
assert_exit 0
assert_stdout_has "localhost/manifest-build-web:latest"
assert_stdout_has "localhost/manifest-build-api:latest"

run runuser -u manifest-build-staging -- env -C /tmp podman image exists \
    localhost/manifest-build-web:latest
assert_exit 0
run runuser -u manifest-build-staging -- env -C /tmp podman image exists \
    localhost/manifest-build-api:latest
assert_exit 0

# A tree the verb is not allowed to name is refused, not half-built.
run weedr service build manifest-build-staging --from poke manifest-build@../../etc
assert_exit 1
assert_stderr_has "staged tree"
