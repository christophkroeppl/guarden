#!/usr/bin/env bash
# `url:` on a database edge: one connection URL, delivered as variables, with a
# real postgres on the other end.
#
#   * the consumer connects with nothing but $DATABASE_URL, through the firewall;
#   * the value is in no unit, environment file, registry file or journal line,
#     and `podman inspect` does not show it;
#   * it is derived: an operator is never asked for it, a copied service composes
#     its own, and a dropped `url:` or a removed service leaves none behind.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"
. "$(dirname "$0")/edge-url.sh"

# ---------------------------------------------------------------------------
# The consumer connects using only $DATABASE_URL
# ---------------------------------------------------------------------------

run podman --version
echo "MEASURE: $(cat "$GUARDEN_STDOUT")"

provider 1111111 db
deploy_provider 1111111 db
first=$publication

consumer aaaaaaa "url: [DATABASE_URL, NUXT_DATABASE_URL, PG_VERSION]"
run weedr service ingest appbox-staging --from poke appbox@aaaaaaa
assert_exit 0
run weedr secret materialise appbox-staging
assert_exit 0
share_image appbox-staging
run weedr service start appbox-staging
assert_exit 0
for variable in DATABASE_URL NUXT_DATABASE_URL PG_VERSION; do
    connects appbox-staging appbox-staging-web "$variable"
done
password=$(decrypted appbox-staging DB_PASSWORD)
url=$(decrypted appbox-staging DB_SHOP_URL)
[ "$url" = "postgres://appbox-staging:$password@pgbox-staging:$first/appbox-staging-shop" ] \
    || _fail "the composed URL does not name this edge"
assert_mode "$creds/appbox-staging/DB_SHOP_URL.cred" 600
unit=$services/appbox-staging/home/.config/containers/systemd/web.container
assert_file_has "$unit" "Secret=DB_SHOP_URL,type=env,target=DATABASE_URL"

run weedr service ingest appbox-staging --from poke appbox@aaaaaaa
assert_exit 0
assert_stdout_has "converged"

# ---------------------------------------------------------------------------
# The value is written down nowhere
# ---------------------------------------------------------------------------

found=$(leaks)
[ -z "$found" ] || _fail "the credential is written in the clear: $found"
inspected=$(answer_as appbox-staging inspect appbox-staging-web)
text_has "$inspected" "DB_SHOP_URL" || _fail "podman inspect does not list the secret at all"
case $inspected in *"$password"*) _fail "podman inspect shows the value" ;; esac
echo "MEASURE: inspect shows: $(printf '%s\n' "$inspected" | grep -c 'DATABASE_URL=' || true) lines naming DATABASE_URL="

# ---------------------------------------------------------------------------
# It is derived: listed as such, never planted by hand, and restored by an ingest
# ---------------------------------------------------------------------------

run weedr secret list appbox-staging
assert_exit 0
grep -qP '^DB_SHOP_URL\tset\tderived$' "$GUARDEN_STDOUT" || _fail "secret list does not say derived"
run weedr secret set appbox-staging DB_SHOP_URL <<<"typed"
assert_exit 2
assert_stderr_has "set DB_PASSWORD instead"

rm "$creds/appbox-staging/DB_SHOP_URL.cred"
run weedr service start appbox-staging
assert_exit 1
assert_stderr_has "DB_SHOP_URL"
assert_stderr_has "weedr service ingest"
assert_stderr_lacks "weedr secret set"
run weedr service ingest appbox-staging --from poke appbox@aaaaaaa
assert_exit 0
[ "$(decrypted appbox-staging DB_SHOP_URL)" = "$url" ] || _fail "the ingest did not compose it again"

mv "$creds/appbox-staging/DB_PASSWORD.cred" "$GUARDEN_FIXTURES/held.cred"
run weedr service start appbox-staging
assert_exit 1
assert_stderr_has "weedr secret set appbox-staging DB_PASSWORD"
assert_stderr_lacks "DB_SHOP_URL"
mv "$GUARDEN_FIXTURES/held.cred" "$creds/appbox-staging/DB_PASSWORD.cred"

# ---------------------------------------------------------------------------
# A copied service composes its own URL, never the source's
# ---------------------------------------------------------------------------

run weedr service add appbox-production --from appbox-staging
assert_exit 0
copied=$(decrypted appbox-production DB_SHOP_URL)
copied_password=$(decrypted appbox-production DB_PASSWORD)
[ "$copied" = "postgres://appbox-production:$copied_password@pgbox-staging:$first/appbox-production-shop" ] \
    || _fail "the copied service does not hold a URL of its own"
[ "$copied_password" != "$password" ] || _fail "the copied service holds the source's password"

# ---------------------------------------------------------------------------
# A dropped `url:` and a removed service leave no URL behind
# ---------------------------------------------------------------------------

consumer bbbbbbb ""
run weedr service ingest appbox-staging --from poke appbox@bbbbbbb
assert_exit 0
assert_file_missing "$creds/appbox-staging/DB_SHOP_URL.cred"
assert_file_lacks "$unit" "DB_SHOP_URL"
secrets=$(answer_as appbox-staging secret ls --format '{{.Name}}')
case $secrets in *DB_SHOP_URL*) _fail "the podman secret outlived the edge's url:" ;; esac

run weedr service ingest appbox-staging --from poke appbox@aaaaaaa
assert_exit 0
assert_file_exists "$creds/appbox-staging/DB_SHOP_URL.cred"
run weedr service remove appbox-staging
assert_exit 0
assert_file_missing "$creds/appbox-staging/DB_SHOP_URL.cred"

# ---------------------------------------------------------------------------
# A taken name is refused before anything is created
# ---------------------------------------------------------------------------

refused() {
    run weedr service ingest appbox-staging --from poke "appbox@$1"
    assert_exit 2
    assert_stderr_has "$2"
    assert_file_missing "$registry/appbox-staging.toml"
    assert_no_passwd appbox-staging
}
consumer ccccccc "url: [GREETING]"
refused ccccccc "the container 'web' sets it"
consumer ddddddd "url: [DB_HOST]"
refused ddddddd "generates it"
consumer eeeeeee "url: [DATABASE_URL]" "schema: .guarden/.env.schema"
seed "$staging/appbox/eeeeeee/.guarden/.env.schema" "# DATABASE_URL="
refused eeeeeee "the secret schema declares it"
