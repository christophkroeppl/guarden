# tests/edge-url.sh — the host, the provider and the consumer t505 to t507 share.
# Sourced after lib.sh. One suite over all of it outruns the runner's clock.

export PATH="$GUARDEN_ROOT/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GUARDEN_PREFIX=/

registry=/var/lib/guarden/registry
creds=/etc/guarden/creds
services=/var/lib/guarden/services
staging=/var/lib/guarden/staging

ensure_accounts
stage_config guarden-measured.toml
stage_podlet_release
run soil packages --apply
assert_not_rejected
run soil install --apply
assert_not_rejected
run soil firewall --apply
assert_not_rejected

podman_as() {
    local service=$1 home uid
    shift
    home=$services/$service/home
    uid=$(id -u "$service")
    run_in "$home" setpriv --reuid="$service" --regid="$service" --clear-groups \
        env -u OLDPWD HOME="$home" PWD="$home" USER="$service" LOGNAME="$service" \
        XDG_RUNTIME_DIR="/run/user/$uid" podman "$@"
}

answer_as() {
    podman_as "$@"
    cat "$GUARDEN_STDOUT" "$GUARDEN_STDERR"
}

# provider <sha> <container> [<other container>]: pgbox's tree with its engine in
# <container>. A renamed container is a new publication, which is how one moves.
provider() {
    local tree=$staging/pgbox/$1 name=$2 other=${3:-}
    mkdir -p "$tree/.guarden/quadlet"
    seed "$tree/.guarden/service.yml" \
        "project: pgbox" "units: .guarden/quadlet/" "provides: [db]" "state: [pgdata]" \
        "ports:" "  - {container: $name, port: 5432}" \
        ${other:+"  - {container: $other, port: 80}"}
    seed "$tree/.guarden/quadlet/$name.container" \
        "[Container]" "Image=docker.io/library/postgres:17" \
        "Volume=pgdata:/var/lib/postgresql/data" \
        "Environment=PGDATA=/var/lib/postgresql/data/pgdata" \
        "Environment=POSTGRES_PASSWORD=superuser-probe"
    if [ -n "$other" ]; then
        seed "$tree/.guarden/quadlet/$other.container" \
            "[Container]" "Image=docker.io/library/postgres:17" "Exec=sh -c 'trap exit TERM; sleep infinity & wait'"
    fi
}

# deploy_provider <sha> <container>: stop, ingest, start, and wait for the engine.
deploy_provider() {
    if [ -f "$registry/pgbox-staging.toml" ]; then
        run weedr service stop pgbox-staging
        assert_exit 0
        rm -f "$services"/pgbox-staging/home/.config/containers/systemd/*.container
    fi
    run weedr service ingest pgbox-staging --from poke "pgbox@$1"
    assert_exit 0
    run weedr service start pgbox-staging
    assert_exit 0
    local _
    for _ in $(seq 1 90); do
        podman_as pgbox-staging exec "pgbox-staging-$2" pg_isready -q -h 127.0.0.1 -U postgres
        [ "$GUARDEN_EXIT" = 0 ] && break
        sleep 1
    done
    [ "$GUARDEN_EXIT" = 0 ] || _fail "the provider's postgres never answered pg_isready"
    publication=$(sed -n "s/^$2 = \([0-9]*\)$/\1/p" "$registry/pgbox-staging.toml")
    [ -n "$publication" ] || _fail "pgbox-staging holds no publication for $2"
    echo "MEASURE: pgbox-staging $2 is published at $publication"
}

# consumer <sha> <url line> [<extra manifest line>...]
consumer() {
    local tree=$staging/appbox/$1 url=$2
    shift 2
    mkdir -p "$tree/.guarden/quadlet"
    seed "$tree/.guarden/service.yml" \
        "project: appbox" "units: .guarden/quadlet/" "$@" \
        "needs:" "  - service: pgbox-staging" "    as: db" "    port: 5432" \
        "    auth: database" "    databases: [shop]" ${url:+"    $url"}
    # The image carries psql, and a PG_VERSION of its own for the URL to replace.
    seed "$tree/.guarden/quadlet/web.container" \
        "[Container]" "Image=docker.io/library/postgres:17" "Exec=sh -c 'trap exit TERM; sleep infinity & wait'" \
        "Environment=GREETING=hello"
}

# share_image <service>: the provider's postgres image, without a second download.
share_image() {
    local archive=$GUARDEN_FIXTURES/postgres.tar
    chmod 0711 "$GUARDEN_FIXTURES"
    if [ ! -f "$archive" ]; then
        install -m 0600 -o pgbox-staging -g pgbox-staging /dev/null "$archive.part"
        podman_as pgbox-staging save -o "$archive.part" docker.io/library/postgres:17
        assert_exit 0
        chmod 0644 "$archive.part"
        mv "$archive.part" "$archive"
    fi
    podman_as "$1" load -q -i "$archive"
    assert_exit 0
}

decrypted() {
    run systemd-creds decrypt "$creds/$1/$2.cred"
    assert_exit 0
    cat "$GUARDEN_STDOUT"
}

# connects <service> <container> <variable>: the container dials with that alone.
connects() {
    local who _
    for _ in $(seq 1 30); do
        who=$(answer_as "$1" exec "$2" sh -c "psql \"\$$3\" -Atc \"SELECT current_user || '@' || current_database()\"")
        [ "$who" = "$1@$1-shop" ] && return 0
        sleep 1
    done
    _fail "$2 dialled \$$3 and was answered '$who', not '$1@$1-shop'"
}

# leaks: where $password is written, as typed or as the URL encodes it.
leaks() {
    local uid encoded
    encoded=$(printf %s "$password" \
        | python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.stdin.read(), safe=""))')
    uid=$(id -u appbox-staging)
    grep -rlF -e "$password" -e "$encoded" -- /etc/guarden "$registry" /var/lib/guarden/shared \
        /var/lib/guarden/render /etc/containers "/run/user/$uid/systemd" \
        "$services/appbox-staging/home/.config" "$services/appbox-staging/home/.guarden" \
        2>/dev/null || true
    journalctl --no-pager -o cat | grep -F -e "$password" -e "$encoded" || true
}
