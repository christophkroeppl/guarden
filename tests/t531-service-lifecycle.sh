#!/usr/bin/env bash
# The service lifecycle around removal: a template outside .guarden, a
# container dropped from the manifest, and a service removed and re-added
# (#20, #21, #22, #23). One sequence, because each step is the precondition
# the next one is about: the worker is running in the pod when it is dropped,
# the secret is planted before the removal, and the snapshot is taken before
# the volume is set aside.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

svc=life-staging
home=/var/lib/guarden/services/$svc/home
quadlet=$home/.config/containers/systemd
volume=/var/lib/guarden/services/$svc/state/data

stage_config guarden.toml
stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected

# A poke tree: two quadlet containers in the renderer's pod, a state volume,
# one required secret, and the config template at the tree root's templates/
# rather than inside .guarden/ (#22).
stage_life() {
    local sha=$1 worker=$2
    local staged=/var/lib/guarden/staging/life/$sha
    mkdir -p "$staged/.guarden/quadlet" "$staged/templates"
    seed "$staged/.guarden/service.yml" \
        "project: life" "units: .guarden/quadlet/" "state:" "  - data" \
        "build:" "  - container: web" "    image: localhost/life-web:latest" \
        "    context: ." "    dockerfile: Containerfile" \
        "config_files:" "  - source: templates/app.conf.j2" \
        "    target: /etc/app/app.conf" "schema: .guarden/.env.schema"
    seed "$staged/Containerfile" \
        "FROM docker.io/library/alpine:3.20" "USER 10001" \
        'CMD ["sleep", "infinity"]'
    seed "$staged/.guarden/quadlet/web.container" \
        "[Container]" "Image=localhost/life-web:latest" \
        "Exec=sleep infinity" "Volume=data:/data" \
        "Volume=$home/etc/app:/etc/app:ro"
    if [ "$worker" = 1 ]; then
        seed "$staged/.guarden/quadlet/worker.container" \
            "[Container]" "Image=localhost/life-web:latest" \
            "Exec=sleep infinity"
    fi
    seed "$staged/templates/app.conf.j2" \
        '{% include "templates/head.j2" %}mode=cfg1 domain={{ domain }}'
    seed "$staged/templates/head.j2" "head=included"
    seed "$staged/.guarden/.env.schema" \
        "// @defaultSensitive=false" "// @defaultRequired=infer" "" \
        "// API_TOKEN=" "//   @sensitive" "//   @example example-token"
    chmod -R a+rX "$staged"
}

podman_ps() {
    local name=$1
    local uid
    uid=$(id -u "$name")
    run_in "/var/lib/guarden/services/$name/home" runuser -u "$name" -- env \
        "HOME=/var/lib/guarden/services/$name/home" \
        "XDG_RUNTIME_DIR=/run/user/$uid" \
        podman ps -a --format '{{.Names}} {{.Status}}'
}

stage_life aaaa001 1
run weedr service ingest $svc --from poke life@aaaa001
assert_exit 0
run weedr secret set $svc API_TOKEN <<<"token-value-1"
assert_exit 0
run weedr service build $svc
assert_exit 0
run weedr service start $svc
assert_exit 0
podman_ps $svc
assert_exit 0
assert_stdout_has "$svc-web"
assert_stdout_has "$svc-worker"
assert_file_has "$home/etc/app/app.conf" "mode=cfg1"
assert_file_has "$home/etc/app/app.conf" "head=included"

printf 'marker-v1\n' >"$volume/data/marker"
run weedr service snapshot $svc
assert_exit 0
assert_snapshot_count ${svc}-data 1

# #22: a restart re-renders from the home, where the template lives at
# templates/app.conf.j2 — outside .guarden/, compose.yaml and the build inputs
# the staging copies.
run weedr service restart $svc
assert_exit 0
assert_file_has "$home/etc/app/app.conf" "mode=cfg1"
podman_ps $svc
assert_stdout_has "$svc-worker"

# #20: the next ingest drops the worker. No stop verb runs first, so the
# installer itself has to stop the worker's unit before its file goes, and
# the web container in the same pod has to keep running.
stage_life bbbb002 0
run weedr service ingest $svc --from poke life@bbbb002
assert_exit 0
assert_file_missing "$quadlet/worker.container"
podman_ps $svc
assert_exit 0
assert_stdout_has "$svc-web"
assert_stdout_lacks "$svc-worker"

# A stale unit that is there — file and running container, under an explicit
# name no derivation would give it — is finished by the next ingest: found by
# its systemd unit label, stopped and removed before its file goes.
seed "$quadlet/ghost.container" \
    "[Container]" "Image=localhost/life-web:latest" \
    "ContainerName=ghostexplicit" "Exec=sleep infinity"
run systemctl --user --machine ${svc}@ daemon-reload
assert_exit 0
run systemctl --user --machine ${svc}@ start ghost
assert_exit 0
podman_ps $svc
assert_stdout_has "ghostexplicit"
stage_life bbbb003 0
sed -i 's/cfg1/cfg9/g' /var/lib/guarden/staging/life/bbbb003/templates/app.conf.j2
run weedr service ingest $svc --from poke life@bbbb003
assert_exit 0
assert_file_missing "$quadlet/ghost.container"
podman_ps $svc
assert_stdout_has "$svc-web"
assert_stdout_lacks "ghostexplicit"

# A renamed pod: the old pod unit is stopped (its members with it, said in
# one line), its file goes, and a plain ingest leaves the service to be
# started again by hand.
assert_file_exists "$quadlet/life.pod"
stage_life bbbb004 0
printf '%s\n' "pod:" "  name: life2" >>/var/lib/guarden/staging/life/bbbb004/.guarden/service.yml
run weedr service ingest $svc --from poke life@bbbb004
assert_exit 0
assert_stderr_has "stale pod"
assert_file_missing "$quadlet/life.pod"
run_in "$home" runuser -u "$svc" -- env HOME="$home" \
    "XDG_RUNTIME_DIR=/run/user/$(id -u "$svc")" podman pod ps --format '{{.Name}}'
assert_exit 0
assert_stdout_lacks "systemd-life"
run weedr service start $svc
assert_exit 0
podman_ps $svc
assert_stdout_has "$svc-web"

# A failed ingest between copying the tree and saving must not leave the
# previous hash on disk: the cleared hash is saved before the tree is copied,
# so going back to the previous commit installs again instead of answering
# converged over the new tree.
cp /etc/guarden/creds/$svc/API_TOKEN.cred /tmp/life-api-token.cred.bak2
printf 'not a credential blob\n' > /etc/guarden/creds/$svc/API_TOKEN.cred
run weedr service ingest $svc --from poke life@cccc003
assert_exit 1
assert_file_lacks "/var/lib/guarden/registry/$svc.toml" "source_hash"
cp /tmp/life-api-token.cred.bak2 /etc/guarden/creds/$svc/API_TOKEN.cred
run weedr service ingest $svc --from poke life@bbbb004
assert_exit 0
assert_file_has "$home/.guarden/service.yml" "life2"
run weedr service start $svc
assert_exit 0
podman_ps $svc
assert_stdout_has "$svc-web"

# An install that fails after the record is saved leaves the deployed hash
# empty, so the next ingest — even of the previous commit — repairs it.
stage_life cccc999 0
printf '%s\n' '{% if %}' >/var/lib/guarden/staging/life/cccc999/templates/app.conf.j2
run weedr service ingest $svc --from poke life@cccc999
assert_exit 1
assert_stderr_has "is not a template"
assert_file_exists "/var/lib/guarden/registry/$svc.toml"
assert_file_lacks "/var/lib/guarden/registry/$svc.toml" "source_hash"
run weedr service ingest $svc --from poke life@bbbb004
assert_exit 0
run weedr service start $svc
assert_exit 0
podman_ps $svc
assert_stdout_has "$svc-web"

# The removal sets the volume aside, snapshots and all, and stops the user
# manager (#21, #23).
old_uid=$(id -u "$svc")
run weedr service remove $svc
assert_exit 0
assert_stdout_has "removed $svc"
assert_no_passwd "$svc"
assert_file_missing "/var/lib/guarden/services/$svc"
assert_file_missing "/var/lib/guarden/registry/$svc.toml"
[ ! -e "/run/user/$old_uid" ] || _fail "/run/user/$old_uid survived the removal"
aside=$(find /var/lib/guarden/removed/$svc -name marker -print -quit)
assert_file_has "$aside" "marker-v1"
aside_snap=$(find /var/lib/guarden/removed/$svc -path '*/1/snapshot' -print -quit)
[ -n "$aside_snap" ] || _fail "the set-aside volume holds no snapshot 1"
assert_file_exists /etc/snapper/configs/${svc}-data

# The re-add: the new user manager has to answer unaided, the planted secret
# has to be in the new store before the first start, and the stale snapper
# configuration has to be repaired against the new subvolume (#21, #23).
stage_life cccc003 0
cp /etc/guarden/creds/$svc/API_TOKEN.cred /tmp/life-api-token.cred.bak
printf 'not a credential blob\n' > /etc/guarden/creds/$svc/API_TOKEN.cred
run weedr service ingest $svc --from poke life@cccc003
assert_exit 1
assert_stderr_has "API_TOKEN"
assert_file_missing "/var/lib/guarden/registry/$svc.toml"
cp /tmp/life-api-token.cred.bak /etc/guarden/creds/$svc/API_TOKEN.cred
run weedr service ingest $svc --from poke life@cccc003
assert_exit 0
new_uid=$(id -u "$svc")
[ -S "/run/user/$new_uid/bus" ] || _fail "/run/user/$new_uid/bus is not there after the re-add"
run weedr service build $svc
assert_exit 0
run_in "$home" runuser -u "$svc" -- env HOME="$home" \
    "XDG_RUNTIME_DIR=/run/user/$new_uid" podman secret ls --format '{{.Name}}'
assert_exit 0
assert_stdout_has "API_TOKEN"
run weedr service start $svc
assert_exit 0
podman_ps $svc
assert_stdout_has "$svc-web"
assert_stdout_lacks "$svc-worker"
run weedr service snapshot $svc
assert_exit 0
assert_snapshot_count ${svc}-data 1
assert_dir_exists "$volume/.snapshots"

# A host already in the broken state — a converged service whose volume lost
# its .snapshots — is repaired by the next ingest of the same tree, and the
# snapshots that were moved aside are left where they are.
run weedr service stop $svc
assert_exit 0
mv "$volume/.snapshots" /var/lib/guarden/life-snapshots-aside
run weedr service ingest $svc --from poke life@cccc003
assert_exit 0
run weedr service start $svc
assert_exit 0
run weedr service snapshot $svc
assert_exit 0
assert_snapshot_count ${svc}-data 1
assert_dir_exists /var/lib/guarden/life-snapshots-aside/1/snapshot/data
run weedr service restart $svc
assert_exit 0

# A container only a preview has is not the base sweep's to stop: the bare
# preview ingest leaves the instance's extra container and mirror alone.
prev=life-preview
prev_home=/var/lib/guarden/services/$prev/home
stage_prev() {
    local sha=$1 extra=$2
    local staged=/var/lib/guarden/staging/life/$sha
    mkdir -p "$staged/.guarden/quadlet"
    seed "$staged/.guarden/service.yml" \
        "project: life" "units: .guarden/quadlet/" "state:" "  - data"
    seed "$staged/.guarden/quadlet/web.container" \
        "[Container]" "Image=docker.io/library/alpine:3.20" \
        "Exec=sleep infinity" "Volume=data:/data"
    seed "$staged/.guarden/quadlet/worker-r1.container" \
        "[Container]" "Image=docker.io/library/alpine:3.20" \
        "Exec=sleep infinity"
    if [ "$extra" = 1 ]; then
        seed "$staged/.guarden/quadlet/extra.container" \
            "[Container]" "Image=docker.io/library/alpine:3.20" \
            "Exec=sleep infinity"
    fi
    chmod -R a+rX "$staged"
}
sstaged=/var/lib/guarden/staging/life/dddd003
mkdir -p "$sstaged/.guarden/quadlet"
seed "$sstaged/.guarden/service.yml" \
    "project: life" "units: .guarden/quadlet/" "state:" "  - data"
seed "$sstaged/.guarden/quadlet/web.container" \
    "[Container]" "Image=docker.io/library/alpine:3.20" \
    "Exec=sleep infinity" "Volume=data:/data"
seed "$sstaged/.guarden/quadlet/worker-r1.container" \
    "[Container]" "Image=docker.io/library/alpine:3.20" \
    "Exec=sleep infinity"
chmod -R a+rX "$sstaged"
run weedr service ingest $prev --from poke life@dddd003
assert_exit 0
run systemctl --user --machine ${prev}@ daemon-reload
assert_exit 0
run systemctl --user --machine ${prev}@ start worker-r1
assert_exit 0
podman_ps $prev
assert_stdout_has "$prev-worker-r1 "
stage_prev dddd004 1
run weedr service ingest ${prev}/r1 --from poke life@dddd004
assert_exit 0
run weedr service start ${prev}/r1
assert_exit 0
podman_ps $prev
assert_stdout_has "$prev-extra-7231"
assert_stdout_has "$prev-worker-r1 "
stage_prev eeee005 0
run weedr service ingest $prev --from poke life@eeee005
assert_exit 0
assert_file_exists "$prev_home/.config/containers/systemd/extra-r1.container"
podman_ps $prev
assert_stdout_has "$prev-extra-7231"
assert_stdout_has "$prev-worker-r1 "
cstaged=/var/lib/guarden/staging/life/eeee006
mkdir -p "$cstaged/.guarden/quadlet"
seed "$cstaged/.guarden/service.yml" \
    "project: life" "units: .guarden/quadlet/" "state:" "  - data"
seed "$cstaged/.guarden/quadlet/web.container" \
    "[Container]" "Image=docker.io/library/alpine:3.20" \
    "Exec=sleep infinity" "Volume=data:/data"
seed "$cstaged/.guarden/quadlet/web-r1.container" \
    "[Container]" "Image=docker.io/library/alpine:3.20" \
    "Exec=sleep infinity"
chmod -R a+rX "$cstaged"
run weedr service ingest $prev --check --from poke life@eeee006
assert_exit 2
assert_stderr_has "web-r1"
podman_ps $prev
assert_stdout_has "$prev-worker-r1 "
stage_prev ffff007 0
run weedr service ingest ${prev}/r1 --from poke life@ffff007
assert_exit 0
assert_file_missing "$prev_home/.config/containers/systemd/extra-r1.container"
podman_ps $prev
assert_stdout_has "$prev-worker-r1 "
assert_stdout_lacks "extra-7231"
run weedr service remove ${prev}/r1
assert_exit 0
assert_file_exists "$prev_home/.config/containers/systemd/worker-r1.container"
podman_ps $prev
assert_stdout_has "$prev-worker-r1 "
run weedr service remove $prev
assert_exit 0

# A multi-app poke: the app's schema imports the tree-root schema with a
# pick, and its config template lives in the app. The deploy stages from the
# poke tree root, the restart from the home — both render the same.
multi=life-web-staging
multi_home=/var/lib/guarden/services/$multi/home
mstaged=/var/lib/guarden/staging/life/ffff006
mkdir -p "$mstaged/apps/web/.guarden/quadlet" "$mstaged/apps/web/templates"
seed "$mstaged/.env.schema" \
    '# @defaultSensitive=true' '# @defaultRequired=true' '# ---' '' \
    '# @example=example-token' 'API_TOKEN='
seed "$mstaged/apps/web/.guarden/.env.schema" \
    '# @import(../../../.env.schema, pick=[API_TOKEN])' \
    '# @defaultSensitive=false' '# ---' '' 'WEB_TOKEN='
seed "$mstaged/apps/web/.guarden/service.yml" \
    "project: life" "units: .guarden/quadlet/" "state:" "  - data" \
    "build:" "  - container: web" "    image: localhost/life-web:latest" \
    "    context: ." "    dockerfile: Containerfile" \
    "config_files:" "  - source: templates/app.conf.j2" \
    "    target: /etc/app/app.conf" "schema: .guarden/.env.schema"
seed "$mstaged/apps/web/Containerfile" \
    "FROM docker.io/library/alpine:3.20" "USER 10001" \
    'CMD ["sleep", "infinity"]'
seed "$mstaged/apps/web/.guarden/quadlet/web.container" \
    "[Container]" "Image=localhost/life-web:latest" \
    "Exec=sleep infinity" "Volume=data:/data" \
    "Volume=$multi_home/etc/app:/etc/app:ro"
seed "$mstaged/apps/web/templates/app.conf.j2" \
    '{% include "templates/head.j2" %}mode=multi domain={{ domain }}'
seed "$mstaged/apps/web/templates/head.j2" "head=multi"
chmod -R a+rX "$mstaged"
run weedr service ingest $multi --from poke life@ffff006
assert_exit 0
assert_file_has "$multi_home/etc/app/app.conf" "mode=multi"
run weedr secret set $multi API_TOKEN <<<"token-value-1"
assert_exit 0
run weedr secret set $multi WEB_TOKEN <<<"token-value-1"
assert_exit 0
run weedr service build $multi
assert_exit 0
run weedr service start $multi
assert_exit 0
assert_file_has "$multi_home/etc/app/app.conf" "head=multi"
run weedr service restart $multi
assert_exit 0
assert_file_has "$multi_home/etc/app/app.conf" "mode=multi"
run weedr service remove $multi
assert_exit 0

# And the repaired service purges: volumes and configuration gone (#21).
printf '%s\n' "$svc" >"$GUARDEN_FIXTURES/purge-answers"
run python3 "$GUARDEN_ROOT/tests/pty-drive.py" "$GUARDEN_FIXTURES/purge-answers" -- \
    python3 -m guarden.weedr service purge "$svc"
assert_exit 0
assert_stdout_has "destroyed every volume of $svc"
assert_file_missing "$volume"
assert_file_missing /etc/snapper/configs/${svc}-data
