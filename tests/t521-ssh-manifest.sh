#!/usr/bin/env bash
# The generic `ssh:` manifest block: a request, with a closed scope vocabulary.
#
# A bad scope is REFUSED INPUT, not a silently dropped line: guarden's closed
# key sets exist so a typo cannot turn into a different authorization shape.
# The valid `tui` shape must ingest through the real mutator, on a real VM,
# with a real service user and a real btrfs state subvolume.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

cleanup() {
    local rc=0
    purge sshapp-staging || rc=1
    assert_no_service_left sshapp-staging || rc=1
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

stage_one() {
    local ref=$1 scope=$2
    local staged=$GUARDEN_PREFIX/var/lib/guarden/staging/sshapp/$ref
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
        "    scope: $scope" \
        'schema: .guarden/.env.schema'
    seed "$staged/.guarden/.env.schema" \
        '# @type env' \
        'SSH_ACCESS_KEY=EXAMPLE-put-a-public-key-here'
    seed "$staged/.guarden/quadlet/web.container" \
        '[Unit]' \
        'Description=ssh manifest probe' \
        '[Container]' \
        'Image=docker.io/library/nginx:1.27' \
        'Volume=data:/data'
}

# An unknown scope is rejected by the manifest parser before a service exists.
stage_one bad1 exec
run weedr service ingest sshapp-staging --from poke sshapp@bad1
assert_exit 2
assert_stderr_has 'scope must be exactly'
assert_no_service_left sshapp-staging || :

# The supported shape ingests. This proves the parser and the closed key set
# agree on the same document the mutator will later consume.
stage_one good1 tui
run weedr service ingest sshapp-staging --from poke sshapp@good1
assert_exit 0
run weedr service list
assert_stdout_has 'sshapp-staging'

# The installed tree keeps the declaration; a re-render must not lose it.
manifest=$GUARDEN_PREFIX/var/lib/guarden/services/sshapp-staging/home/.guarden/service.yml
assert_file_exists "$manifest"
assert_file_has "$manifest" 'scope: tui'
assert_file_has "$manifest" 'user: hermes-exec'
