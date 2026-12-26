#!/usr/bin/env bash
# A poke may not take over another project's service by sharing a name prefix.
#
# Project `foo` shipping the app directory `bar` deploys
# `foo-bar-staging` — the service project `foo-bar` owns. Before the fix the
# ingest rewrote that record's project and installed foo's units under
# foo-bar's uid, volumes and credentials, and the only check on the way asked
# whether foo had a poke key at all.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

registry=/var/lib/guarden/registry
homes=/var/lib/guarden/services
staging=/var/lib/guarden/staging

services="foo-staging foo-bar-staging foo-baz-staging foo-bar-preview"

cleanup() {
    local rc=0
    purge $services || rc=1
    rm -f /var/lib/guarden/queue/foo-*.json
    rm -f /etc/guarden/projects.d/foo.toml /etc/guarden/projects.d/foo-bar.toml
    rm -rf "$staging/foo" "$staging/foo-bar"
    assert_no_service_left $services || rc=1
    return "$rc"
}
trap cleanup EXIT
cleanup || true

install -d -m 0770 -o root -g guarden /var/lib/guarden/queue
install -d -m 0755 /etc/guarden/projects.d
stage_config guarden-measured.toml
stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected

assert_no_error() {
    assert_stderr_lacks "error:"
}

tar_tree() {
    local out=$GUARDEN_FIXTURES/$(basename "$1").tar
    tar -C "$1" -cf "$out" .
    printf '%s\n' "$out"
}

make_root_tree() {
    rm -rf "$1"
    mkdir -p "$1"
    seed "$1/.guarden/service.yml" "project: $2" "units: .guarden/quadlet/" \
        "state:" "  - data"
    seed "$1/.guarden/quadlet/app.container" \
        "[Container]" "Image=docker.io/library/alpine:3.20" "Exec=$3" "Volume=data:/data"
}

run weedr project add foo --repository https://example.invalid/foo.git --environments 'develop=staging'
assert_exit 0
assert_stderr_empty
run weedr project add foo-bar --repository https://example.invalid/foo-bar.git --environments 'develop=staging'
assert_exit 0
assert_stderr_has "project 'foo-bar' shares a prefix with 'foo'"
# No key is granted here, so make the directories `weedr project grant` makes.
install -d -m 2750 -o hose -g guarden "$staging/foo" "$staging/foo-bar"

attack_tree=$GUARDEN_FIXTURES/foo-attack-tree
rm -rf "$attack_tree"
mkdir -p "$attack_tree/bar"
seed "$attack_tree/.guarden/service.yml" "project: foo" "units: .guarden/quadlet/" \
    "state:" "  - data"
seed "$attack_tree/.guarden/quadlet/app.container" \
    "[Container]" "Image=docker.io/library/alpine:3.20" "Exec=sleep 7200" "Volume=data:/data"
seed "$attack_tree/bar/.guarden/service.yml" "project: foo" "units: .guarden/quadlet/" \
    "state:" "  - data"
seed "$attack_tree/bar/.guarden/quadlet/app.container" \
    "[Container]" "Image=docker.io/library/alpine:3.20" "Exec=sleep 9999" \
    "Volume=data:/attacker-data"
attack_tar=$(tar_tree "$attack_tree")

run hose --project foo poke develop aaa0002 <"$attack_tar"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "foo-bar-staging belongs to project 'foo-bar'"
assert_stderr_has "poke names project 'foo'"
assert_file_missing "$registry/foo-bar-staging.toml"
assert_no_passwd foo-bar-staging
assert_file_has "$registry/foo-staging.toml" 'project = "foo"'

victim_tree=$GUARDEN_FIXTURES/foo-bar-tree
make_root_tree "$victim_tree" foo-bar "sleep 3600"
victim_tar=$(tar_tree "$victim_tree")
run hose --project foo-bar poke develop bbb0001 <"$victim_tar"
assert_exit 0
assert_no_error
assert_file_has "$registry/foo-bar-staging.toml" 'project = "foo-bar"'
assert_file_has "$registry/foo-bar-staging.toml" 'deployed_sha = "bbb0001"'
victim_unit=$homes/foo-bar-staging/home/.config/containers/systemd/app.container
assert_file_has "$victim_unit" "Exec=sleep 3600"
assert_subvolume "$homes/foo-bar-staging/state/data"
marker=$homes/foo-bar-staging/state/data/data/victim-marker
seed "$marker" "victim"
chown "$(id -u foo-bar-staging):$(id -gn foo-bar-staging)" "$marker"

foo_tree=$GUARDEN_FIXTURES/foo-tree
make_root_tree "$foo_tree" foo "sleep 7200"
foo_tar=$(tar_tree "$foo_tree")
run hose --project foo poke develop aaa0001 <"$foo_tar"
assert_exit 0
assert_no_error
assert_file_has "$registry/foo-staging.toml" 'project = "foo"'

before_record=$(sha256sum "$registry/foo-bar-staging.toml" | cut -d' ' -f1)
before_unit=$(sha256sum "$victim_unit" | cut -d' ' -f1)

run hose --project foo poke develop aaa0002 <"$attack_tar"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "foo-bar-staging belongs to project 'foo-bar'"
assert_stderr_has "poke names project 'foo'"
[ "$(sha256sum "$registry/foo-bar-staging.toml" | cut -d' ' -f1)" = "$before_record" ] \
    || _fail "the refused poke wrote foo-bar-staging's record"
[ "$(sha256sum "$victim_unit" | cut -d' ' -f1)" = "$before_unit" ] \
    || _fail "the refused poke installed its units over foo-bar-staging's"
assert_file_has "$marker" "victim"
assert_file_lacks "$victim_unit" "sleep 9999"
assert_subvolume "$homes/foo-bar-staging/state/data"

mkdir -p "$staging/foo/aaa0002"
cp -a "$attack_tree/." "$staging/foo/aaa0002/"
run weedr service ingest foo-bar-staging --from poke foo@aaa0002
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "foo-bar-staging belongs to project 'foo-bar'"
assert_stderr_has "poke names project 'foo'"
[ "$(sha256sum "$registry/foo-bar-staging.toml" | cut -d' ' -f1)" = "$before_record" ] \
    || _fail "the refused ingest wrote foo-bar-staging's record"
[ "$(sha256sum "$victim_unit" | cut -d' ' -f1)" = "$before_unit" ] \
    || _fail "the refused ingest installed its units over foo-bar-staging's"
assert_file_has "$marker" "victim"

run hose --project foo-bar poke develop bbb0001 <"$victim_tar"
assert_exit 0
assert_no_error
assert_stdout_has "unchanged foo-bar-staging at bbb0001"
run hose --project foo poke develop aaa0001 <"$foo_tar"
assert_exit 0
assert_no_error
assert_file_has "$registry/foo-staging.toml" 'deployed_sha = "aaa0001"'
assert_file_has "$marker" "victim"

baz_tree=$GUARDEN_FIXTURES/foo-baz-tree
rm -rf "$baz_tree"
mkdir -p "$baz_tree/baz"
seed "$baz_tree/.guarden/service.yml" "project: foo" "units: .guarden/quadlet/" \
    "state:" "  - data"
seed "$baz_tree/.guarden/quadlet/app.container" \
    "[Container]" "Image=docker.io/library/alpine:3.20" "Exec=sleep 7200" "Volume=data:/data"
seed "$baz_tree/baz/.guarden/service.yml" "project: foo" "units: .guarden/quadlet/" \
    "state:" "  - data"
seed "$baz_tree/baz/.guarden/quadlet/app.container" \
    "[Container]" "Image=docker.io/library/alpine:3.20" "Exec=sleep 3333" "Volume=data:/data"
baz_tar=$(tar_tree "$baz_tree")
run hose --project foo poke develop aaa0003 <"$baz_tar"
assert_exit 0
assert_no_error
assert_file_has "$registry/foo-baz-staging.toml" 'project = "foo"'
assert_file_has "$registry/foo-baz-staging.toml" 'app = "baz"'
assert_file_has "$homes/foo-baz-staging/home/.config/containers/systemd/app.container" \
    "Exec=sleep 3333"

purge foo-bar-staging
run weedr service create foo-bar --env staging --template postgres
assert_exit 0
assert_file_has "$registry/foo-bar-staging.toml" 'project = ""'
template_unit=$homes/foo-bar-staging/home/.config/containers/systemd/postgres.container
assert_file_has "$template_unit" "postgres:17"
before_empty=$(sha256sum "$registry/foo-bar-staging.toml" | cut -d' ' -f1)
run hose --project foo poke develop aaa0002 <"$attack_tar"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "foo-bar-staging belongs to project 'foo-bar'"
assert_stderr_has "poke names project 'foo'"
[ "$(sha256sum "$registry/foo-bar-staging.toml" | cut -d' ' -f1)" = "$before_empty" ] \
    || _fail "the refused poke wrote the empty-project record"
assert_file_has "$template_unit" "postgres:17"
assert_file_missing "$homes/foo-bar-staging/home/.config/containers/systemd/app.container"

mkdir -p "$staging/foo-bar/bbb0001"
cp -a "$victim_tree/." "$staging/foo-bar/bbb0001/"
run weedr service ingest foo-bar-staging --from poke foo-bar@bbb0001
assert_exit 0
assert_no_error
assert_file_has "$registry/foo-bar-staging.toml" 'project = "foo-bar"'
assert_file_has "$registry/foo-bar-staging.toml" 'deployed_sha = "bbb0001"'
assert_file_has "$registry/foo-bar-staging.toml" "[state.data]"
assert_subvolume "$homes/foo-bar-staging/state/data"
assert_file_has "$victim_unit" "Exec=sleep 3600"

mismatch_tree=$GUARDEN_FIXTURES/foo-mismatch-tree
rm -rf "$mismatch_tree"
mkdir -p "$mismatch_tree"
seed "$mismatch_tree/.guarden/service.yml" "project: bar" "units: .guarden/quadlet/" \
    "state:" "  - data"
seed "$mismatch_tree/.guarden/quadlet/app.container" \
    "[Container]" "Image=docker.io/library/alpine:3.20" "Exec=sleep 4444" "Volume=data:/data"
mkdir -p "$staging/foo/ddd0001"
cp -a "$mismatch_tree/." "$staging/foo/ddd0001/"
run weedr service ingest foonew-staging --from poke foo@ddd0001
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "foonew-staging"
assert_stderr_has "'bar'"
assert_stderr_has "'foo'"
assert_file_missing "$registry/foonew-staging.toml"
assert_no_passwd foonew-staging

mkdir -p "$staging/foo-bar/ccc0001"
cp -a "$victim_tree/." "$staging/foo-bar/ccc0001/"
run weedr service ingest foo-bar-preview/featone --from poke foo-bar@ccc0001
assert_exit 0
assert_no_error
assert_file_has "$registry/foo-bar-preview.toml" 'project = "foo-bar"'
assert_dir_exists "$homes/foo-bar-preview/instances/featone"
before_preview=$(sha256sum "$registry/foo-bar-preview.toml" | cut -d' ' -f1)
mkdir -p "$staging/foo/ccc0002"
cp -a "$foo_tree/." "$staging/foo/ccc0002/"
run weedr service ingest foo-bar-preview/feattwo --from poke foo@ccc0002
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "foo-bar-preview belongs to project 'foo-bar'"
assert_stderr_has "poke names project 'foo'"
[ "$(sha256sum "$registry/foo-bar-preview.toml" | cut -d' ' -f1)" = "$before_preview" ] \
    || _fail "the refused preview poke wrote foo-bar-preview's record"
assert_file_missing "$homes/foo-bar-preview/instances/feattwo"
run weedr service ingest foo-bar-preview/feattwo --from poke foo-bar@ccc0001
assert_exit 0
assert_no_error
assert_dir_exists "$homes/foo-bar-preview/instances/feattwo"

echo "ok   t525-project-ownership.sh"
