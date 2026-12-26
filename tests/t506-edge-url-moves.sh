#!/usr/bin/env bash
# A `url:` edge whose provider's publication moves: the next ingest delivers the
# new URL, and so does the next start alone, for a slot and for a preview.
#
# machine: fresh

. "$(dirname "$0")/lib.sh"
. "$(dirname "$0")/edge-url.sh"

provider 1111111 db
deploy_provider 1111111 db
first=$publication
consumer aaaaaaa "url: [DATABASE_URL]"
run weedr service ingest appbox-staging --from poke appbox@aaaaaaa
assert_exit 0
run weedr secret materialise appbox-staging
assert_exit 0
share_image appbox-staging
run weedr service start appbox-staging
assert_exit 0
connects appbox-staging appbox-staging-web DATABASE_URL
password=$(decrypted appbox-staging DB_PASSWORD)

# ---------------------------------------------------------------------------
# A preview's own role, database and URL
# ---------------------------------------------------------------------------

run weedr service ingest appbox-preview/one --from poke appbox@aaaaaaa
assert_exit 0
run weedr secret materialise appbox-preview
assert_exit 0
share_image appbox-preview
run weedr service start appbox-preview/one
assert_exit 0
preview=appbox-preview-web-$(printf one | od -An -tx1 | tr -d ' \n')
connects appbox-preview "$preview" DATABASE_URL

# ---------------------------------------------------------------------------
# The provider's publication moves, and the next ingest delivers the new URL
# ---------------------------------------------------------------------------

provider 2222222 pg aaa
deploy_provider 2222222 pg
second=$publication
[ "$second" != "$first" ] || _fail "the publication did not move, so this proves nothing"

run weedr service ingest appbox-staging --check --from poke appbox@aaaaaaa
assert_exit 1
run weedr service stop appbox-staging
assert_exit 0
run weedr service ingest appbox-staging --from poke appbox@aaaaaaa
assert_exit 0
moved="postgres://appbox-staging:$password@pgbox-staging:$second/appbox-staging-shop"
[ "$(decrypted appbox-staging DB_SHOP_URL)" = "$moved" ] || _fail "the ingest left the old URL"
run weedr service start appbox-staging
assert_exit 0
connects appbox-staging appbox-staging-web DATABASE_URL
[ "$(answer_as appbox-staging exec appbox-staging-web printenv DATABASE_URL)" = "$moved" ] \
    || _fail "the container holds another URL than the one composed"

# An instance is followed by its start: the URL and the accept, with no ingest.
run weedr service restart appbox-preview/one
assert_exit 0
connects appbox-preview "$preview" DATABASE_URL
# Its rendered variables still name the old port, so the same tree is not converged.
run weedr service ingest appbox-preview/one --check --from poke appbox@aaaaaaa
assert_exit 1

# ---------------------------------------------------------------------------
# It moves again, and a restart alone is enough; so is an operator's password
# ---------------------------------------------------------------------------

provider 3333333 db
deploy_provider 3333333 db
third=$publication
[ "$third" != "$second" ] || _fail "the publication did not move back, so this proves nothing"
run weedr service restart appbox-staging
assert_exit 0
connects appbox-staging appbox-staging-web DATABASE_URL
assert_file_has "$services/appbox-staging/home/.config/containers/systemd/guarden.env" "DB_PORT=$third"

password="operator'typed\\this:@"
run weedr secret set appbox-staging DB_PASSWORD <<<"$password"
assert_exit 0
[ "$(decrypted appbox-staging DB_SHOP_URL)" \
    = "postgres://appbox-staging:operator%27typed%5Cthis%3A%40@pgbox-staging:$third/appbox-staging-shop" ] \
    || _fail "the URL was not composed from the operator's password"
run weedr service restart appbox-staging
assert_exit 0
connects appbox-staging appbox-staging-web DATABASE_URL
found=$(leaks)
[ -z "$found" ] || _fail "the credential is written in the clear: $found"
