# Example service templates

`weedr service create <name> --template <template>` copies the files of one
directory out of the installed template set into the service's own quadlet
directory. The set is read from

```
$GUARDEN_TEMPLATES/services  when that is set
<prefix>/usr/lib/guarden/templates/services/      otherwise
```

which `soil install` creates from `src/guarden/templates/` — and that tree
**ships a `services/` subdirectory of templates** (`postgres`, `vaultwarden`,
`jellyfin`, `hermes`, `oxicloud`, `pgbouncer`, `umami`, `rustfs`, `dbx`,
`filestash` and `bitcoin-knots`), so a template set ships with guarden and
`weedr service create --template postgres` works on a fresh host:

```sh
weedr service create postgres-staging --env staging --template postgres
```

**And then check that it answers** — `weedr service start` returning
`started` is the mutator's word for it, not the service's.

`soil install` copies the checkout's `src/guarden/templates/` over the installed
tree and does not delete anything the checkout does not carry, and
`soil install --check` compares the other way — installed against the checkout —
so a `services/` set installed by hand is neither overwritten nor reported as
drift.

## What a template is

A template is a directory of quadlet files and nothing else. `create` walks it
and writes **every file in it** into `home/.config/containers/systemd/`, `0640`
owned by the service user, so a `.guarden/` or a `compose.yaml` dropped in here
would land in the unit directory rather than where the renderer looks for it.

A template is not a manifest, and it declares nothing guarden reads:

* no `state:` and no `bulk:` — no subvolume and no snapper configuration is
  created, so a `Volume=` in the template names a podman volume in the service's
  own store, and **no snapshot covers it**. `weedr service list` shows it as a
  `podman` volume, and on a gated track the nightly snapshot fails and names it;
* no `ports:` — no publication is allocated and no firewall rule is written, so
  a `PublishPort=` binds loopback;
* no `schema:` — the credential gate has nothing to check, so a `Secret=` line
  names a key that has to be planted by hand before the first start.

A manifest brings all of that, and the first `weedr service add` that copies one
in creates the volumes.

## The set

| template | image | what it shows |
|---|---|---|
| `postgres` | `docker.io/library/postgres:17-alpine` | the third-party database deployment from the app-VM runbook: loopback publication, a `Secret=` read as an environment variable, `PGDATA` a subdirectory of the mount |
|`vaultwarden` | `docker.io/vaultwarden/server:latest` | a self-hosted web service with one data volume and no credential line |
| `rustfs` | `docker.io/rustfs/rustfs:latest` | an S3-compatible object store, and a **provider of the `secret` kind**: a consumer edges to it with `auth: secret` and reads the minted value as `<AS>_SECRET` |
| `umami` | `ghcr.io/umami-software/umami:postgresql-latest` | web analytics: a loopback publication on 3000, and a `DATABASE_URL` secret the operator plants from a database edge's rendered credentials |
| `pgbouncer` | `docker.io/edoburu/pgbouncer:latest` | Postgres connection pooler: loopback publication on 6432, and a `DATABASE_URL` secret the operator plants to point it at a postgres instance |
| `oxicloud` | `docker.io/diocrafts/oxicloud:latest` | a WebDAV cloud / obsidian sync: loopback publication, a named data volume and vendor credentials (`OXICLOUD_JWT_SECRET`, `OXICLOUD_DB_CONNECTION_STRING`) planted by hand before the first start |
| `bitcoin-knots` | `docker.io/bitcoinknots/bitcoin:latest-alpine` | a pruned Bitcoin full node: loopback publication on the peer port 8333 (granted publicly by the admin, no edge, no routes), `-prune=20000`, `Restart=always`, and two volumes whose data a manifest should take over: `data`, the wallet, under `state:` and `chain` under `bulk:` |

Each is one `.container` file, which is all `create` needs. The file name is the
unit name in the service's own user manager, and the manager is per service uid,
so two services created from the same template do not share a unit.

**A template carries no `provides:`**, and the `rustfs` one is where that
matters: a consumer's edge to a provider is checked against the provider's
**registry** (spec 7.3), and the kinds reach the registry from the provider's
manifest — which a template does not ship. So the operator writes it, and
`weedr service add <name> --from <name>` reconciles it in:

```yaml
project: rustfs
units: .guarden/quadlet/
provides:
  - secret
ports:
  - container: rustfs
    port: 9000
```

## Moving a template service to a manifest

Until then its data is in a podman volume, which no snapshot covers. Write the
manifest and the unit source into the service's home, here for
`postgres-production` from the `postgres` template:

```yaml
# /var/lib/guarden/services/postgres-production/home/.guarden/service.yml
project: postgres
units: .guarden/quadlet/
schema: .guarden/.env.schema
env: [POSTGRES_PASSWORD]
state:
  - data
ports:
  - container: postgres
    port: 5432
```

```
# /var/lib/guarden/services/postgres-production/home/.guarden/.env.schema
# @defaultSensitive=true
# ---
# @required
POSTGRES_PASSWORD=
```

`.guarden/quadlet/postgres.container` is a copy of the installed unit with
`Volume=data:/var/lib/postgresql/data`.

* **Give the state volume another name than the podman volume.** The old volume
  then stays as it is, and is the way back.
* Put data that needs no history under `bulk:` instead of `state:`. It is copied
  to `bulk/<volume>` below, not to `state/<volume>/data`.
* Declare every `Secret=` of the installed unit in the schema, and under `env:`
  when the application reads a variable. `weedr service add` refuses a manifest
  that would drop one, and says when one arrives as another variable or file.
* The service gets a publication from `ingress.publication_range`, and the port
  the template published is closed. `weedr service add` prints both. Change
  whatever dials the old port.

Then stop the service, install the manifest, copy the data and start it. The
copy runs as the service user, never as root: the service can put a link anywhere
in these paths. Inside `podman unshare` root is the service user. The `chown` is
for an image that guarden pins with `UserNS=keep-id`, as it does `postgres`; leave
it out for one whose processes run as root or as several users:

```sh
service=postgres-production old=postgres-data new=data
tree=/var/lib/guarden/services/$service
as="env -i PATH=$PATH runuser -u $service -- env XDG_RUNTIME_DIR=/run/user/$(id -u $service)"
cd $tree/home &&
weedr service stop $service &&
weedr service add $service --from $service &&
$as podman unshare cp -a .local/share/containers/storage/volumes/$old/_data/. $tree/state/$new/data/ &&
$as podman unshare chown -R 0:0 $tree/state/$new/data &&
weedr service start $service
```

If the copy fails, the service stays down. Empty `state/<volume>/data` and copy
again before you start it: a database that starts on an empty directory makes a
new, empty database there.

`weedr service list` no longer shows a `podman` volume, and
`weedr service snapshot $service` takes the first snapshot of the data.

The way back is the template's unit, which mounts the old volume. What was
written since is not in it:

```sh
service=postgres-production
as="env -i PATH=$PATH runuser -u $service --"
cd /var/lib/guarden/services/$service/home &&
weedr service stop $service &&
$as install -m 0700 -t .config/containers/systemd \
  /usr/lib/guarden/templates/services/postgres/postgres.container &&
weedr service start $service
```

The record keeps the new publication, so a service that has an edge to this one
does not reach it until you move forward again, and the nightly snapshot fails
because no unit mounts the state volume.

To move forward again, stop the service, run `weedr service add` and start it.
Do not copy again: the state volume still has its data, and a copy over it mixes
two databases. To start from the old volume's data, declare a new volume.

When you no longer need it, remove the old volume with `podman volume rm` as the
service user.

A state volume that a later manifest no longer declares is not deleted: its
subvolume and its record stay, and the nightly run still snapshots it and says
that no unit mounts it.
