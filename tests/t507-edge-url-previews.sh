#!/usr/bin/env bash
# Previews of one service share one URL credential, so it names one provider: a
# second preview that dials another is refused before anything is written, the only
# preview may change its provider, and the last one to go takes the URL along.
# And a password blob put back by hand makes the URL stale, which an ingest says.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"
. "$(dirname "$0")/edge-url.sh"

# Nothing is started: a URL is composed from the registry and the credential store.
provider 1111111 db
run weedr service ingest pgbox-staging --from poke pgbox@1111111
assert_exit 0
consumer aaaaaaa "url: [DATABASE_URL]"

run weedr service ingest appbox-staging --from poke appbox@aaaaaaa
assert_exit 0
minted=$(decrypted appbox-staging DB_SHOP_URL)
cp -p "$creds/appbox-staging/DB_PASSWORD.cred" "$GUARDEN_FIXTURES/held.cred"
run weedr secret set appbox-staging DB_PASSWORD <<<"operator-typed-this"
assert_exit 0
[ "$(decrypted appbox-staging DB_SHOP_URL)" != "$minted" ] || _fail "the new password was not composed"
cp -p "$GUARDEN_FIXTURES/held.cred" "$creds/appbox-staging/DB_PASSWORD.cred"
run weedr service ingest appbox-staging --check --from poke appbox@aaaaaaa
assert_exit 1
run weedr service ingest appbox-staging --from poke appbox@aaaaaaa
assert_exit 0
[ "$(decrypted appbox-staging DB_SHOP_URL)" = "$minted" ] \
    || _fail "the ingest left the URL of the password before the restore"
run weedr service ingest appbox-staging --check --from poke appbox@aaaaaaa
assert_exit 0

run weedr service ingest otherbox-staging --from poke pgbox@1111111
assert_exit 0
consumer bbbbbbb "url: [DATABASE_URL]"
sed -i 's/pgbox-staging/otherbox-staging/' "$staging/appbox/bbbbbbb/.guarden/service.yml"
run weedr service ingest appbox-preview/one --from poke appbox@aaaaaaa
assert_exit 0
held=$(decrypted appbox-preview DB_SHOP_URL)
record=$(cat "$registry/appbox-preview.toml")
run weedr service ingest appbox-preview/two --from poke appbox@bbbbbbb
assert_exit 2
for word in DB_SHOP_URL pgbox-staging:5432 otherbox-staging:5432 "another \`as:\`"; do
    assert_stderr_has "$word"
done
[ "$(cat "$registry/appbox-preview.toml")" = "$record" ] || _fail "the refusal wrote the registry"
assert_file_missing "$services/appbox-preview/instances/two"
[ "$(decrypted appbox-preview DB_SHOP_URL)" = "$held" ] || _fail "the refusal replaced the URL"

run weedr service ingest appbox-preview/two --from poke appbox@aaaaaaa
assert_exit 0
run weedr service remove appbox-preview/two
assert_exit 0
assert_file_exists "$creds/appbox-preview/DB_SHOP_URL.cred"

# The only preview left may change its provider, and the last one takes the URL along.
run weedr service ingest appbox-preview/one --from poke appbox@bbbbbbb
assert_exit 0
case $(decrypted appbox-preview DB_SHOP_URL) in
    *@otherbox-staging:*) ;;
    *) _fail "the only preview did not follow its own manifest" ;;
esac
run weedr service remove appbox-preview/one
assert_exit 0
assert_file_missing "$creds/appbox-preview/DB_SHOP_URL.cred"
secrets=$(answer_as appbox-preview secret ls --format '{{.Name}}')
case $secrets in *DB_SHOP_URL*) _fail "the podman secret outlived the last preview" ;; esac

# ---------------------------------------------------------------------------
# A linked unit source is refused by its own name, and its target is not quoted
# ---------------------------------------------------------------------------

(umask 077 && echo "root-only-marker" >"$GUARDEN_FIXTURES/root-only")
consumer ccccccc "url: [DATABASE_URL]"
ln -sf "$GUARDEN_FIXTURES/root-only" "$staging/appbox/ccccccc/.guarden/quadlet/web.container"
run weedr service ingest linkbox-staging --from poke appbox@ccccccc
assert_exit 2
assert_stderr_has ".guarden/quadlet/web.container"
assert_stderr_lacks "root-only-marker"
assert_stdout_lacks "root-only-marker"
assert_file_missing "$registry/linkbox-staging.toml"
assert_no_passwd linkbox-staging
