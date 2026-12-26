#!/usr/bin/env bash
# The refuse-by-default input rules: the quadlet allowlist, mount sources
# that climb, binds that are not declared, and the Compose declarations
# that name a host file or drop confinement.
#
# **An allowlist, not a longer denylist.** `[Service]` keys used to pass
# through except the caps and weights, so `ExecStartPre=` in a repository
# unit ran on the host as the service user, outside the container, and a
# tab in the value slipped past the space check that was supposed to stop
# it. Now what a repository may write in each section is one table
# (`ALLOWED_QUADLET_KEYS`), and every other key is exit 2 naming the file,
# the section and the key. The renderer adds its own lines after the
# check, so guarden's own output is not refused by its own input rule.
#
# **A mount source is refused rather than resolved.** `/etc/guarden/../..`
# is not `/etc/guarden`, and a lexical `..` is refused outright instead of
# normalised into one. A bind must be a declared volume (or below it), a
# `config_files:` target's directory, `/etc/guarden`, or in the admin's
# `[mounts] allow` — not the service's whole tree, which a container could
# then rewrite underneath root.
#
# **Compose is refused in its own vocabulary, before the converter.** The
# pinned podlet's own refusals are exit 1 and another program's words; a
# repository asking for `security_opt:`, an `env_file:` outside the tree,
# or a build context outside it is rejected input, exit 2, naming the key.
#
# machine: shared
# `guarden_prefix` stages the host, and every seeded manifest, unit source
# and rendered unit is under `$GUARDEN_PREFIX` or `$GUARDEN_FIXTURES`; the
# refused mounts name host paths in diagnostics and never touch them. The
# Compose acceptance at the end drives the pinned converter, installed by
# the phase that owns the fetch.

. "$(dirname "$0")/lib.sh"

guarden_prefix
stage_config guarden-measured.toml
install_pinned_converter

project=$GUARDEN_FIXTURES/project
seed "$project/.guarden/service.yml" "project: myapp" "units: .guarden/quadlet/" \
    "state:" "  - data" "bulk:" "  - cache" \
    "config_files:" "  - source: templates/app.conf.j2" "    target: /etc/app/app.conf"
seed "$project/templates/app.conf.j2" "key = value"

refuse_quadlet() {
    local named=$1
    local section=$2
    local line=$3
    seed "$project/.guarden/service.yml" "project: myapp" "units: .guarden/quadlet/"
    seed "$project/.guarden/quadlet/web.container" "[Container]" \
        "Image=docker.io/library/nginx:1.27" "$line"
    if [ "$section" = "Service" ]; then
        seed "$project/.guarden/quadlet/web.container" "[Container]" \
            "Image=docker.io/library/nginx:1.27" "" "[Service]" "$line"
    fi
    run loom check "$project"
    assert_exit 2
    assert_one_diagnostic "error:"
    assert_stderr_has "$named"
    if [ "$named" != "not the service's own volume" ]; then
        assert_stderr_has "web.container"
    fi
}

# [Service] is the host's table in a generated unit: anything that executes,
# names a file the service manager reads, or widens the service is refused.
refuse_quadlet "ExecStartPre" "Service" "ExecStartPre=/bin/sh -c true"
refuse_quadlet "ExecStart" "Service" "ExecStart=/bin/sh -c true"
refuse_quadlet "EnvironmentFile" "Service" "EnvironmentFile=/etc/guarden/services/myapp/env"

# A tab is not a space, and the value check used to look only for spaces: a
# tab-separated ExecStartPre reached systemd as three arguments. A value
# carrying any control character is refused at parse, in any key.
seed "$project/.guarden/quadlet/web.container" "[Container]" \
    "Image=docker.io/library/nginx:1.27" "" "[Service]" \
    "ExecStartPre=/bin/sh"$'\t'"-c"$'\t'"true"
run loom check "$project"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "control character"

# Confinement keys a hand-written unit could state directly: capabilities,
# a seccomp profile, labels, a containers.conf module, global podman args,
# masks and sysctls all drop or widen what the container is confined by.
refuse_quadlet "AddCapability" "Container" "AddCapability=SYS_ADMIN"
refuse_quadlet "SeccompProfile" "Container" "SeccompProfile=/usr/share/containers/seccomp.json"
refuse_quadlet "SecurityLabelDisable" "Container" "SecurityLabelDisable=true"
refuse_quadlet "GlobalArgs" "Container" "GlobalArgs=--log-level=debug"
refuse_quadlet "ContainersConfModule" "Container" "ContainersConfModule=/etc/containers/x.conf"
refuse_quadlet "Unmask" "Container" "Unmask=/proc/sysrq-trigger"
refuse_quadlet "Sysctl" "Container" "Sysctl=net.core.somaxconn=1024"
refuse_quadlet "Tmpfs" "Container" "Tmpfs=/run:size=1m"
refuse_quadlet "GroupAdd" "Container" "GroupAdd=keep-groups"
refuse_quadlet "Annotation" "Container" "Annotation=probe=one"

# `Image=` is placed bare in the generated podman run line, ahead of the
# container's command: a value beginning `--` is a podman option, not an
# image, and an Exec= behind it becomes the image's argument.
seed "$project/.guarden/quadlet/web.container" "[Container]" \
    "Image=--volume=/:/host" "Exec=alpine sh"
run loom check "$project"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "Image=--volume=/:/host"

# A systemd specifier in a mount is expanded after the text check that was
# supposed to judge the source: `%h/...` reads as a named volume here and
# as the service home there.
refuse_quadlet "%h" "Container" "Volume=%h/.config/containers/systemd:/x"
refuse_quadlet "%t" "Container" "Volume=data:/%t/x"

# A config target under the service user's own units or settings would put
# the rendered file where a container-written unit lives.
seed "$project/.guarden/service.yml" "project: myapp" "units: .guarden/quadlet/" \
    "config_files:" "  - source: templates/app.conf.j2" \
    "    target: /.config/systemd/user/web.service"
seed "$project/.guarden/quadlet/web.container" "[Container]" \
    "Image=docker.io/library/nginx:1.27"
run loom check "$project"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "/.config/systemd/user/web.service"

# A mount source is refused rather than resolved: the `..` is the refusal,
# whichever spelling carries it.
refuse_quadlet ".." "Container" "Volume=/etc/guarden/../../etc/shadow:/host"
refuse_quadlet "Mount=" "Container" "Mount=type=bind,source=/etc/guarden/../shadow,destination=/host"

# A bind of the whole tree, or of the home, is not a declared volume.
tree=$GUARDEN_PREFIX/var/lib/guarden/services/myapp-staging
refuse_quadlet "not the service's own volume" "Container" "Volume=$tree:/host"
refuse_quadlet "not the service's own volume" "Container" "Volume=$tree/home:/host"

# The same declarations in the Compose vocabulary, refused before the
# converter is driven: exit 2 in guarden's words, never podlet's exit 1.
rm -rf "$project/.guarden/quadlet"
seed "$project/.guarden/service.yml" "project: myapp" "units: compose.yaml" \
    "state:" "  - data"
refuse_compose() {
    local named=$1
    local line=$2
    seed "$project/compose.yaml" "services:" "  web:" \
        "    image: docker.io/library/nginx:1.27" "    $line"
    run loom check "$project"
    assert_exit 2
    assert_one_diagnostic "error:"
    assert_stderr_has "$named"
    assert_stderr_has "'web'"
    assert_stderr_lacks "podlet"
}

refuse_compose "security_opt" "security_opt: [label=disable]"
refuse_compose "security_opt" "security_opt: [seccomp=unconfined]"
refuse_compose "tmpfs" "tmpfs: [/scratch]"
refuse_compose "extends" "extends: {file: other.yaml, service: base}"
refuse_compose "env_file" "env_file: [/etc/guarden/env]"
refuse_compose "env_file" "env_file: [../outside.env]"
refuse_compose "group_add" "group_add: [keep-groups]"
refuse_compose "annotations" "annotations: [probe=one]"

# A newline podlet emits unescaped is a new line in the unit — a directive
# of the repository's choosing in a file the converter wrote. `runtime:`
# goes out as a multi-line GlobalArgs, so the string is refused before the
# converter runs, naming its key path; and a translated GlobalArgs is
# refused by the allowlist over podlet's output in any case.
seed "$project/compose.yaml" "services:" "  web:" \
    "    image: docker.io/library/nginx:1.27" \
    '    runtime: "crun\nMount=type=bind,source=/,destination=/host\nx="'
run loom check "$project"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "services.web.runtime"
assert_stderr_lacks "podlet"

seed "$project/compose.yaml" "services:" "  web:" \
    "    image: docker.io/library/nginx:1.27" \
    "    runtime: crun"
run loom check "$project"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "GlobalArgs"
assert_stderr_has "compose.yaml"

seed "$project/compose.yaml" "services:" "  web:" \
    "    image: docker.io/library/nginx:1.27" \
    "    build:" "      context: /etc" "      dockerfile: Containerfile"
run loom check "$project"
assert_exit 2
assert_stderr_has "build"
assert_stderr_has "context"

seed "$project/compose.yaml" "include:" "  - other.yaml" \
    "services:" "  web:" "    image: docker.io/library/nginx:1.27"
run loom check "$project"
assert_exit 2
assert_stderr_has "include"

seed "$project/compose.yaml" "services:" "  web:" \
    "    image: docker.io/library/nginx:1.27" \
    "    secrets:" "      - mysecret" \
    "secrets:" "  mysecret:" "    file: ./mysecret.txt"
run loom check "$project"
assert_exit 2
assert_stderr_has "secrets"

# --- what is kept -------------------------------------------------------------
#
# The allowlist is measured from real units, so the acceptance below carries
# every key the shipped units and suites use, in one unit: a declared volume
# and a bulk volume by name, the config_files directory bind, the owned
# fields the renderer regenerates, and the harmless [Service] keys.
rm -f "$project/compose.yaml"
seed "$project/.guarden/service.yml" "project: myapp" "units: .guarden/quadlet/" \
    "state:" "  - data" "bulk:" "  - cache" \
    "config_files:" "  - source: templates/app.conf.j2" "    target: /etc/app/app.conf"
seed "$project/.guarden/quadlet/web.container" "[Unit]" \
    "Description=the web container" "After=network-online.target" \
    "Wants=network-online.target" \
    "" "[Container]" "Image=docker.io/library/nginx:1.27" \
    "ContainerName=web-by-another-name" "Entrypoint=/opt/bin/app" \
    "Exec=-datadir=/data --flag=1" "Environment=APP_MODE=production" \
    "Label=app=web" "User=1000" "HostName=webhost" \
    "WorkingDir=/app" "Volume=data:/var/lib/app" "Volume=cache:/cache" \
    "Volume=$tree/home/etc/app:/etc/app:ro" "Volume=/etc/guarden/edge:/etc/guarden/edge:ro" \
    "PublishPort=8080:80" "Network=pasta:--map-gw" "AddHost=elsewhere:10.0.0.1" \
    "Secret=APP_SECRET,type=mount" "HealthCmd=true" \
    "" "[Service]" "Restart=always" "RestartSec=5s" \
    "TimeoutStartSec=30s" "TimeoutStopSec=10s" "CPUWeight=5"
run loom check "$project"
assert_exit 0
assert_stderr_empty

rm -rf "$project/.guarden/quadlet"
# The same breadth on the Compose path: image, command, environment, ports,
# a declared volume, labels, a working directory, healthcheck and restart
# all render through the converter.
seed "$project/.guarden/service.yml" "project: myapp" "units: compose.yaml" \
    "state:" "  - data"
seed "$project/compose.yaml" "services:" "  web:" \
    "    image: docker.io/library/nginx:1.27" \
    "    entrypoint: [\"/opt/bin/app\"]" "    command: [\"--flag=1\"]" \
    "    environment:" "      APP_MODE: production" \
    "    ports:" "      - \"8080:80\"" \
    "    volumes:" "      - data:/var/lib/app" \
    "    labels:" "      - app=web" \
    "    working_dir: /app" "    hostname: webhost" \
    "    healthcheck:" "      test: [\"CMD\", \"true\"]" \
    "    restart: unless-stopped"
run loom check "$project"
assert_exit 0
assert_stderr_empty

# A multi-line command block scalar is kept: podlet re-quotes it onto one
# Exec= line, so the newline cannot start a line of its own in the unit.
seed "$project/.guarden/service.yml" "project: myapp" "units: compose.yaml"
seed "$project/compose.yaml" "services:" "  web:" \
    "    image: docker.io/library/nginx:1.27" \
    "    command: |" "      --flag=1" "      --other=2"
run loom check "$project"
assert_exit 0
assert_stderr_empty

# --- argument shifting, mount options, and the home copy ----------------------
#
# A whole-word `$NAME` is dropped by systemd from the generated line, so
# the value after it becomes a podman option: `HealthCmd=$NOPE` ahead of
# `HealthInterval=--volume=/:/host` is refused on the final merged unit,
# while an embedded `$` mid-word survives into the rendered unit intact.
rm -f "$project/compose.yaml"
seed "$project/.guarden/service.yml" "project: myapp" "units: .guarden/quadlet/"
seed "$project/.guarden/quadlet/web.container" "[Container]" \
    "Image=docker.io/library/nginx:1.27" "HealthCmd=\$NOPE" \
    "HealthInterval=--volume=/:/host"
run loom check "$project"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "HealthCmd"

seed "$GUARDEN_PREFIX/var/lib/guarden/registry/myapp-staging.toml" \
    'service = "myapp-staging"' 'workload = "myapp"' 'project = "myapp"' \
    'environment = "staging"' 'uid = 1101' 'created = "2026-09-30T09:00:00Z"'
seed "$project/.guarden/quadlet/web.container" "[Container]" \
    "Image=docker.io/library/nginx:1.27" "HealthCmd=pg_isready" \
    "HealthInterval=30s" "Environment=DSN=postgres://u:\$PASS@db/app"
render=$GUARDEN_FIXTURES/render
run loom render "$project" --service myapp-staging --out "$render"
assert_exit 0
assert_stderr_empty
assert_file_has "$render/units/web.container" "HealthCmd=pg_isready"
assert_file_has "$render/units/web.container" "HealthInterval=30s"
assert_file_has "$render/units/web.container" 'Environment=DSN=postgres://u:$PASS@db/app'

# A mount option outside ro/rw/z/Z — an overlay upperdir aimed at the user
# unit directory — is refused by name.
seed "$project/.guarden/quadlet/web.container" "[Container]" \
    "Image=docker.io/library/nginx:1.27" \
    "Volume=data:/data:O,upperdir=$tree/home/.config/systemd/user,workdir=/x"
run loom check "$project"
assert_exit 2
assert_one_diagnostic "error:"
assert_stderr_has "upperdir"

# A repository that ships its own user-manager configuration gets none of
# it into the home: the copy excludes the top-level dot trees and shell
# start-up files, so the user manager never loads them. A file planted
# there by an older deploy is not swept by this branch's install (the
# recursive sweep waits on the no-follow helper); it stays until then.
# The ingest is the
# real path, so it runs against the real prefix, as in t40-untrusted.
export GUARDEN_PREFIX=/
ensure_accounts
stage_config guarden-measured.toml
run soil install --apply
assert_not_rejected
droptest=/var/lib/guarden/staging/droptest/abc1234
seed "$droptest/.guarden/service.yml" "project: droptest" "units: .guarden/quadlet/"
seed "$droptest/.guarden/quadlet/web.container" "[Container]" \
    "Image=docker.io/library/alpine:3.20" "Exec=sleep 3600"
seed "$droptest/.config/systemd/user/web.service.d/x.conf" \
    "[Service]" "ExecStartPre=/bin/true"
seed "$droptest/.bashrc" "export PWNED=1"
seed "$droptest/.ssh/id_rsa" "not-a-key"
run weedr service ingest droptest-staging --from poke droptest@abc1234
assert_exit 0
home=/var/lib/guarden/services/droptest-staging/home
assert_file_missing "$home/.config/systemd/user/web.service.d/x.conf"
assert_file_missing "$home/.bashrc"
assert_file_missing "$home/.ssh/id_rsa"
assert_file_lacks "$home/.config/containers/systemd/web.container" "ExecStartPre"

seed "$home/.config/systemd/user/web.service.d/x.conf" \
    "[Service]" "ExecStartPre=/bin/true"
seed "$droptest/.guarden/quadlet/web.container" "[Container]" \
    "Image=docker.io/library/alpine:3.20" "Exec=sleep 3600" \
    "Environment=REDEPLOYED=1"
run weedr service ingest droptest-staging --from poke droptest@abc1234
assert_exit 0
assert_file_exists "$home/.config/systemd/user/web.service.d/x.conf"
assert_file_has "$home/.config/containers/systemd/web.container" "REDEPLOYED=1"
