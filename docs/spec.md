# guarden v1 — normative spec

Status: ready-for-agent. Branch: `develop`.

Companion documents: [`CONTEXT.md`](../CONTEXT.md) is the vocabulary and is not negotiable.
Why the system is shaped
this way is in [`docs/PRD.md`](./PRD.md). The security model and its limits are in
[`SECURITY.md`](../SECURITY.md). [`docs/sysadmin.md`](./sysadmin.md) is the 3am runbook.

This file is the contract: verbs, exit codes, file formats, and algorithms. Where this file
and a program disagree, the program is wrong. Where two documents disagree, the order of
authority is this file, then a ticket.

Conformance language: **must**, **must not**, **may**. Anything not required here is
implementation detail and may change without a decision.

---

## 1. Interface

### 1.1 How programs talk

Programs exchange files under `/etc/guarden` and `/var/lib/guarden` and are driven from a
command line. No program opens a socket or an HTTP endpoint to another program. A program's
contract is its verbs, flags, exit codes, diagnostic lines, and the files it writes.
Everything else about it is private.

### 1.2 Diagnostics and exit codes

| stream | content |
|---|---|
| stdout | results. On a verb with `--json`, one JSON object on one line and nothing else on stdout, so a caller may parse it without stripping prose |
| stderr | diagnostics, each line prefixed `warning:` or `error:` |
| exit `0` | the requested work happened, or the requested state is already true |
| exit `1` | the host is not in the state the request assumed |
| exit `2` | the input was rejected |

**The dividing line is input against host.** A manifest and a unit source are input; the
filesystem, the installed services and the remote are the host. So:

| situation | code |
|---|---|
| an unknown or malformed key, a name that breaks a rule, a port out of range, an ambiguous unit source, a `service:` where a `container:` belongs | `2` |
| a container named in `routes:`, `ports:` or `widgets:` that the unit source does not define | `2` — both are input |
| a volume named in `state:` or `bulk:` that the unit source does not mount, or a name in both | `2` — both are input |
| a manifest that provides the `db` kind and declares no volume at all, where the manifest is a repository's declaration | `2` — both are input, and the data would be ephemeral (§8.1) |
| a `needs:` entry whose provider does not exist, or exists and does not offer the `as:` kind, or — a `via: tunnel` entry — names a route that provider does not publish through the tunnel | `1` — the answer came from the host, read from the provider's registry |
| a requested port already held by another service | `1` |
| `weedr firewall open` for a rule the manifest did not request, or a `firewall:` entry outside the closed rule shape of §7.7 | `2` |
| a snapshot that is gone, or absent from one of the volumes a fork needs | `1` |
| `weedr service gate` on a gated track whose gate is blocked | `1`, naming the key. It changed nothing, so the code is the answer rather than a failure |
| `weedr service gate` on a track with `gated = false` | `0`, and it records `not-required` |
| `weedr service start` on a gated track whose gate is blocked | `1` — you asked to start it and it cannot |
| a deploy whose gate is blocked, the deploy itself | `0` — the service exists and is waiting (§6.6) |

Nothing else writes `2`. A diagnostic names the thing it is about: the service, the key, the
port, the file, the line. A deploy that succeeds with warnings exits `0`.

**A drift line carries the requirement and the fact, in that order.** An item describes the
state that holds once the phase has converged — `the ferm package is installed`, and also
`the SSH accept is first in its chain`, whose converged state is itself a negative — so
`error: drift: <that sentence>` reads as a claim about the present, and an operator cannot
tell from it whether the thing is fine or missing. The line is one line, prefixed, carries the
word `drift`, quotes the requirement whole and says the host does not meet it. The requirement
is the informative half and the clause is what makes it actionable; there is one producer of
the line and both `--check` and `--apply` go through it, so the two modes cannot differ.

`--json` is available on exactly these verbs, and on no other: `weedr service list`, `weedr
service status`, `weedr secret list`, `weedr port list`, `weedr tcp list`, `weedr firewall
list`, `weedr module list`, `weedr project list`, `weedr project keys`, `weedr share list`,
`weedr expose list`, `weedr basicauth list`, `stakes list`, `stakes query`, `furrow queue
list`, `furrow status`. `--json` on a write verb, and `--json` on a verb not in this list, is
exit `2`; `weedr service status` parses the flag but is not implemented and exits `1` (§6.2).

**Each `--json` output has a named field set, and an unknown field is never emitted and never
read.** The fields below are the whole of each object's shape, so adding one to a program is a
change to this table and not a compatible addition.

| verb | top-level fields |
|---|---|
|| `weedr service list` | `services` — one object per service, each with `name`, `workload`, `project`, `environment`, `uid`, `source`, `deployed_sha`, `publication`, `edges`, `ports`, `volumes`, `instances`, `gate`, `warnings`, `route_hosts`, `route_destinations`. The nested objects are specified too, because a top-level name whose contents are open is not a field set: `publication` is `{ container, port }` pairs plus `api`; `edges` is `{ service, port, as, auth, publications }` per declared edge; `ports` is `{ requested, granted, pending }`; `volumes` is `{ name, kind, config, snapshots: { total, marked, oldest, newest, limits }, removed }` per declared volume; `instances` is `{ ref, created, seed }` per instance; `gate` is the `[gate]` table verbatim — `{ state, reason?, checked? }` — or `null` when the gate has never been evaluated, and `null` is **not** the same as `state: "ready"`. This is the field the runbook's "blocked, never started, crashed" triage reads, so it is in the table rather than folded into a status string. And `warnings` is a list of one-line strings, **including the two host invariants and the two host-lock state reports**, because those are what §6.2 says this verb reports ||
|| `weedr secret list` | `secrets` — one object per key, each with `name`, `set` (bool), `source` (`planted` \\| `generated`), `example` (bool). **Never a value** ||
| `weedr port list` | `services` — one object per service, each with `name`, `requested`, `granted`, `pending` |
| `weedr tcp list` | `claims` — one object per claim with `service`, `label`, `entrypoint`, `port`, `destination`; `free` — the unclaimed slot entrypoints |
| `weedr firewall list` | `rules` — one object per **rule text after deduplication**, each with `rule`, `chain`, `file`, `granted` (bool), `requested_by` (a list of `{ service, name }`). One object per rule rather than one per service is the whole shape: deduplication is a property of the set (§7.7), and a per-service list would report the same line twice and imply two rules |
| `weedr module list` | `enabled`, `available` — each a list of module names |
| `weedr project list` | `projects` — one object per project, each with `name`, `repository`, `environments` |
| `weedr project keys` | `project`, `keys` — one object per key with `type`, `fingerprint`, `added` |
| `weedr share list` | `issuances` — one object per issuance with `id`, `service`, `ref` (null on a slot track), `hosts`, `email`, `state` (`live` \| `expired` \| `revoked`), `issued`, `deadline`, `revoked` (null unless revoked). The deadlines are **absolute**, and a state is derived from them and the clock rather than stored |
| `weedr expose list` | `services` — one object per service, each with `service`, `exposure`, `destination`, `tunnel_only`, `tunnel_only_ineffective`. `exposure` is the recorded value or `default`, `destination` is what it resolves to, `tunnel_only` is the granted tunnel-only route labels, and `tunnel_only_ineffective` is the subset that has a recorded route whose destination is not `tunnel`, so the setting changes nothing there |
| `weedr basicauth list` | `services` — one object per service, each with `service`, `middleware` (`on` \| `off`), `minted` (bool — whether the login was ever minted) and `opt_out` (bool — whether the operator's setting turned the middleware off). The two are separate facts and the table says so: a service that was never minted one has no middleware and no opt-out, and a service whose middleware is off by the operator's setting still holds its login |
| `stakes list` | `pins` — one object per pin with `id`, `service`, `volume`, `number`, `note`, `marked` |
| `stakes query` | one object: `id`, `service`, `volume`, `number`, `note`, `marked` — **and nothing snapper holds.** See below |
| `furrow queue list` | `requests` — one object per request with `service`, `ref`, `sha`, `state`, `lane`, `weight`, `queued_at` |
| `furrow status` | `lanes`, `in_flight`, `deployed`, `queued` |

**`stakes query` reads the pin file and the registry, and nothing else.** An earlier version of
this table listed `tag`, `description`, `important` and `userdata` for it, which is the same
contradiction §6.8 states a third time: those fields come from snapper, a service's
configurations are `0700` to that service, and `stakes` runs as `guarden` and cannot read them.
`stakes` cannot report the age of a snapshot, whether it exists, or whether the reconciler's mark
survived the number cleaner, and the field set says so rather than implying otherwise.

`marked` is a statement about **what `weedr pin sync` will write**, not about the filesystem: a
pin is a priority with a budget and not a promise (§8.5), and under real disk pressure a marked
snapshot can be reaped. A caller wanting the truth about the filesystem asks root for
`snapper --machine-readable json --config <config> list`, which is §8.2's read in full, where
`userdata` renders as an object and `important` is therefore a key rather than part of a
comma-joined CSV string. §8.2 is about that read, not about `stakes`.

### 1.3 Verb aliases

Every `remove` subcommand has exactly one alias, `rm`. No other verb has an alias and no
other alias will be added. `--help` lists the alias beside the long form. **The verb lists in
§6 print the long form, because that is what the sudoers grants name and what guarden's own
programs call** — a sudoers rule naming `weedr service rm` would not match it.

### 1.4 There are no privileged ports and no capabilities

No unprivileged process on the host may bind a port below 1024, and no process is granted a
capability. The kernel forwards 80/tcp, 443/tcp and 443/udp to the edge's published loopback
ports (§7.5). The edge is an ordinary service distinguished only by which ports are forwarded
to it.

---

## 2. Host layout

```
/usr/lib/guarden/  guarden's own files, root-owned, never written by a
  deploy
  bin/  soil weedr loom roots twig furrow hose stakes
  lib/  python packages: the manifest parser, the shared
  "what does this service declare" projection, the
  firewall renderer
  modules/<name>/module.toml  module definitions (§3.6)
  templates/  unit and configuration templates
  installed-files  manifest of the files soil install owns under this tree,
  used to detect stale extras when no checkout is available
/usr/bin/  symlinks to bin/, one per program
/etc/guarden/  configuration, root-owned
  guarden.toml  host configuration, including the environment table
  overrides.toml  the operator's edge overrides: logical provider -> concrete service.
  Root-owned 0640 root:guarden, seeded empty by `soil install` only when absent, and
  written by no program afterwards. See §3.1.
  projects.toml  project -> repository, ref -> allowed environments
  projects.d/<project>.toml  a per-project copy, which wins over the file above
  services/<name>/overrides.toml  admin grants; the closed table set is §3.3
  edge/auth-provider  the auth-authelia module's marker, read by roots
  firewall/00-ssh.conf  SSH accept: root:root 0600, seed-once, its own chain,
  first rule in INPUT after conntrack and lo. Written by soil.
  firewall/10-framework.conf  ferm skeleton, the interface's route_localnet. Written by soil.
  The policy baseline: no grant reaches this file and nothing in
  it is ever a service's
  firewall/20-ingress-nat.conf  the edge's three forwarding rules. Written by soil,
  and by nothing else -- a module change converges it by
  calling `soil firewall --apply`, not by writing it
  firewall/30-admin.conf  admin/module drop-in (optional). Written by soil.
  firewall/50-services.conf  the nat DNAT for every granted port, the INPUT
  accepts, the guarden-svc chain with one jump per service, the
  resolver and root accepts, any service's own granted firewall
  rules, and the default deny (§7.6, §7.7). Written by the mutator.
  firewall/services/<name>.conf  one service's own guarden-svc-<name>
  chain: its per-(publication, uid) accepts (§7.6). Written by
  the mutator.
  creds/<name>/<KEY>.cred  systemd-credential blobs, mode 0600
  allow-gated-drop  present only if a poke may drop a service in a
  gated track
/etc/containers/systemd/users/<uid>/  podman's uid-scoped rootless quadlet path: the admin
  injection point for a service's own units and drop-ins, and the ONLY path
  to them. There is no staging copy of them anywhere.
  <pod>.pod.d/  one directory per pod unit, holding the drop-ins
  that are merged into that pod's base file. **The mutator writes
  exactly one file in it** — `50-guarden-keepid.conf`, the keep-id
  pin the pod's containers share (§6.3, §7.1) — and **the admin's own
  `90-admin.conf` beside it is never written and never deleted by
  guarden**. The directory is searched AFTER the home's own directory,
  so a drop-in survives a regeneration of the unit (§6.3).
  <unit>.container.d/  the container's own drop-in directory, where the
  admin's own file lives; guarden writes no pin into it: a container in a
  pod cannot carry a `UserNS=` of its own.
/etc/ssh/authorized_keys.d/hose  the poke keys, one forced command per project
/etc/systemd/system/  soil's units and the units of the unprivileged programs
/usr/lib/systemd/user/  not used; it is not uid-scoped and is not a search path
/var/lib/guarden/  state. One btrfs subvolume. NOT snapshotted.
  soil/  the btrfs convert state and the reboot marker
  render/<service>[/<escaped-ref>]/  a `guarden`-writable staging directory `loom` renders
  into; the mutator copies from it and removes it
  services/<name>/home/  the service user's home: units, the rootless container
  image store, the per-user podman secret database
  services/<name>/home/<escaped-ref>/  one instance's unit directory, on an instance track
  services/<name>/state/<vol>/  a volume: a btrfs subvolume. A `state` volume has a
  snapper configuration named <service>-<vol>; a `bulk`
  volume has none. A `state` volume's DATA lives in
  `state/<vol>/data/`, and that is what the container mounts —
  see §8.1
  services/<name>/bulk/<vol>/  the same for a `bulk` volume, split out so the `state/`
  tree contains nothing but snapshotted subvolumes. A `bulk` volume is
  mounted from the subvolume itself: it has no snapper configuration and
  therefore no `.snapshots` subtree to keep out of the way
  services/<name>/clones/<name>/  a throwaway clone of one snapshot, made by
  `weedr clone snapshot`. It has no
  snapper configuration and is never snapshotted;
  it holds the clone's data and is owned by the
  service user, and a `weedr clone remove` deletes it
  services/<name>/instances/<escaped-ref>/  an instance's OWN tree, on an instance track.
  A sibling of `state/`, never a child of it — see below.
  Its `state/<vol>` has a snapper configuration named
  <service>-<escaped-ref>-<vol>; its `bulk/<vol>` none
  shared/<name>/  root-owned installed renderings: routes.toml, widgets/,
  schema.toml — the SERVICE's own render. Read by roots and twig
  shared/<name>/instances/<escaped-ref>/  one INSTANCE's rendered slices, installed
  instead of the service's own files whenever the
  render carries an instance: two instances of one
  service write here, so neither clobbers the
  other's routes nor the slot's file. `roots` reads
  both (§6.4); mode as the row above (§2.1)
  shared/dashboard/  the merged widget output, written by twig. This is the
  one place `twig` may write (§6.5)
  registry/<name>.toml  the service record
  stakes/<service>:<vol>@<num>  one file per pinned snapshot
  queue/<request>.json  deploy requests
  staging/<project>/<sha>/  a poke's unpacked source
  tunnel/config.yml  tunnel ingress rows, written and swept by roots
  tunnel/hosts  canonical `<ingress.alias> <host>` list of tunnel HTTP hosts,
  written and swept by roots, with no synthetic localhost entries;
  read by root `weedr hosts sync` and by furrow's bounded fence-convergence check
/var/lib/guarden/removed/<service>/<time>/<vol>/  volumes moved aside by a removal
/run/guarden/locks/  one flock file per resource. tmpfs, gone on reboot.
/run/guarden/tunnel-restart/  tunnel-config change marker written by roots. tmpfs, gone on reboot.
/etc/hosts  host resolver file; root `weedr hosts sync` writes exactly one fenced
  `# BEGIN guarden cloudflared (managed — do not edit)` / `# END guarden cloudflared`
  block from `/var/lib/guarden/tunnel/hosts` under the `hosts` lock, preserving
  every byte outside the fence; created `0644 root` when absent, symlinks and
  non-regular targets refused, identical bytes a no-op
/etc/resolv.conf  host resolver configuration; root `weedr hosts sync` requires
  it to name the systemd-resolved stub `127.0.0.53` when managed entries are
  active and probes that stub over raw UDP and TCP before and after writing
/etc/snapper/configs/<service>-<vol>  written by soil, converged to a fixed value set
```

**An instance's volumes are a sibling of the service's, never a child of them.** An earlier
version of this layout put them at `services/<name>/state/<vol>/<escaped-ref>/`, and that is
wrong in a way that fails silently: **btrfs does not recurse into nested subvolumes when it
snapshots.** A subvolume nested inside another is excluded from its parent's snapshot entirely,
so `state/data/` would have snapshotted cleanly, nightly, forever, while containing **no
instance data at all** — and the only symptom would be an empty restore. Every instance volume
therefore lives under `instances/<escaped-ref>/`, with its own snapper configuration, and
`state/` and `bulk/` contain nothing but the service's own subvolumes and no subvolume has
children.

The same reason splits `state/` from `bulk/`: they differ in whether a snapper configuration
exists, and keeping a snapshotted tree and an unsnapshotted one in one directory is how the
above happened in the first place.

Nothing root-owned lives inside a service's home, and **admin units are not copied into
one**: they are drop-ins in `/etc/containers/systemd/users/<uid>/<unit>.container.d/`, which
the generator reads for a unit whose base file lives in the home (§6.3). Generated units live
in the home's quadlet directory and are rewritten on regeneration.

**There is no staging copy of an admin's units, and there is no second path to them**. The admin path above is the whole of it: the admin writes the file where the
generator reads it, the renderer reads it back and merges it into the rendered unit, and the
mutator writes exactly one file beside it — `50-guarden-keepid.conf`, the keep-id pin
(§6.3) — in the POD's drop-in directory, `<pod>.pod.d/`, because the pin is the pod's. **A path a document names is a path a program implements**, so this paragraph is the
answer to the question §2.1's mode table asks: the promised
`/etc/guarden/services/<name>/units.d/` is not in the table because no program ever read or
wrote it, and adding the copy would give the admin's own configuration two ways to reach a
unit — the thing the one-writer-per-file model exists to prevent.

**An instance's units are installed in two places.** The declaration itself lives in the
instance's own quadlet directory (§5.2), and one entry named `<unit>-<escaped-ref>` is written
into the **service's own** quadlet directory, because
podman's generator searches `$XDG_CONFIG_HOME/containers/systemd` and the uid-scoped system
paths and nothing below them (podman-systemd.unit(5)): a declaration only in the instance's
directory is a declaration systemd never makes, and `systemctl start` answers "Unit not
found" for it. Start and stop translate the name between the two, and both entries go away
with the instance they name.

A service's home is **not** snapshotted and carries no snapper configuration. It holds the container image
store, the per-user podman secret database, and build staging — none of it precious, and the
secret database large and cleartext. Only declared state volumes are snapshotted.

There is no `/home` for services. `weedr service remove` deletes one directory under
`/var/lib/guarden/services/` and calls `userdel`; nothing else on the box is touched.

### 2.1 Modes

Every row below is a row an implementer must be able to point at. **A mode that denies a
program the access it is documented to need is a defect, not a tight default**, and the two that
did are fixed here: `queue/` and `stakes/` were `0750 root:guarden`, whose group bits are `r-x`,
so `furrow` could not enqueue a request and `stakes` could not create a pin file. A directory a
program writes into is `0770`; a directory it only reads is `0750`.

| path | mode | owner | who creates it |
|---|---|---|---|
| `/var/lib/guarden/` | `0751` | `root:guarden` | `soil storage` |
| `/var/lib/guarden/services/` | `0711` | `root:root` | `soil storage` |
| `/var/lib/guarden/services/<name>` and everything under it | `0700` | the service user | `weedr service add`. **One owner for the whole tree, including every instance's volumes** — a `kind = "instance"` track's instances are one trust domain (§5.2) and are not `0700` individually |
| `/var/lib/guarden/services/<name>/home/[<escaped-ref>/].config/systemd/user/*.{path,service}` | `0644` | the service user | `weedr`, installing module-generated user units from `loom`'s plan. **Exception to the `0700` unit-file rule**: systemd's user manager reads these as unit definitions and warns when they are executable |
| `/var/lib/guarden/registry/` | `0750` | `root:guarden` | `soil storage` |
| `/var/lib/guarden/registry/<name>.toml` | `0640` | `root:guarden` | `weedr`, by the write protocol |
| `/var/lib/guarden/render/` | `0770` | `guarden:guarden` | `soil install` |
| `/var/lib/guarden/render/<service>[/<ref>]/` | `0700` | `guarden` | `loom` |
| `/var/lib/guarden/shared/` | `0751` | `root:guarden` | `soil storage`. The dashboard reads `shared/dashboard` through a bind mount whose source resolves through this directory, and its user is in neither group — the same traverse grant as the row above, for the same measured reason |
| `/var/lib/guarden/shared/<name>/` | `0750` | `root:guarden` | the mutator, installing the render — and at `instances/<escaped-ref>/` beneath it, an instance's own slices |
| `/var/lib/guarden/shared/dashboard/` | `0755` | `guarden:guarden` | `weedr module add homepage`. **World-readable, and that is the point** — the dashboard is an ordinary service in neither group, and the design keeps two groups, so `2750 guarden:<reader-group>` is not available. The content is merged widget output: UI configuration, no secret, and it is the public face of the box anyway |
| `/var/lib/guarden/edge/dynamic/` | `2750` | `guarden:edge` | `weedr module add gate-traefik` — **not** `roots`, which cannot set a group it is not in |
| `/var/lib/guarden/stakes/` | `0770` | `root:guarden` | `soil storage` |
| `/var/lib/guarden/share/` | `0750` | `root:guarden` | `soil storage`. The issuance record: one file per issuance, and the rendered projection the reconciler copies to the vendor |
| `/var/lib/guarden/queue/` | `0770` | `root:guarden` | `soil storage` |
| `/var/lib/guarden/soil/` | `0750` | `root:guarden` | `soil storage` |
| `/var/lib/guarden/staging/` | `0755` | `root:root` | `soil storage`. **Nobody creates a subdirectory here at run time** |
| `/var/lib/guarden/staging/<project>/` | `0755` | the `hose` user | `weedr project grant`, and `weedr project revoke` removes it. Pre-created because `hose` is unprivileged and cannot `mkdir` under a `0755 root:root` parent |
| `/var/lib/guarden/staging/<project>/<sha>/` | `0755`, files `0644` | the `hose` user | `hose`, and **`hose` removes it** once the deploy returns |
| `/run/guarden/` | `0755` | `root:root` | `soil install`, via `tmpfiles.d` — it is tmpfs and must be recreated every boot |
| `/run/guarden/locks/` | `2770` | `root:guarden` | `soil install`, via `tmpfiles.d`, mode and owner from the row above; setgid so a lock file created by either caller is group `guarden`, and `conf.lock` states `0664` on it |
| `/run/guarden/tunnel-restart/` | `0755` | `guarden:guarden` | `soil install`, via `tmpfiles.d`; `weedr module add cloudflared` also creates it. It is runtime state on tmpfs, gone at boot and recreated by tmpfiles; the marker `generation` is written by `roots sync` as the `guarden` user. It lives under `/run` because the service user's path unit can watch a directory whose ancestors are readable, while `/var/lib/guarden` is `0751`; a boot with no marker needs no catch-up because the connector starts with the current config |
| `/etc/guarden/` | `0751` | `root:guarden` | `soil install`. **Stated in code, not inherited from the write protocol's `mkdir`** — that is `0777 & ~umask`, so an umask of `027` would silently produce the `0750` that locks `hose` and the service users out of the tree, the same defect `/var/lib/guarden` had |
| `/etc/guarden/services/`, `/etc/guarden/projects.d/` | `0755` | `root:root` | `soil install`. A service user reads its own configuration through the first and `hose` globs the second, and both are in neither group; a listing here is names, not secrets |
| `/etc/guarden/edge/`, `/etc/guarden/firewall/` | `0750` | `root:guarden` | `soil install`, stated in code. The firewall's seed states it too, softly, because the standalone firewall phase may run before `install` creates the `guarden` group; the edge's writer because the write protocol's `mkdir` is umask-dependent — the install rows converge the owner afterwards |
| `/etc/guarden/firewall/services/` | `0750` | `root:guarden` | `soil install`, stated in code. The mutator's first render creates it, and because that `mkdir` carries the mutator's umask the install row converges the mode and owner afterwards |
| `/etc/guarden/**` (files) | `0640` | `root:guarden` | the write protocol |
| `/etc/guarden/projects.toml`, the files under `/etc/guarden/projects.d/`, `/etc/guarden/allow-gated-drop` | `0444` | `root:root` | |
| `/etc/guarden/creds/` | `0700` | `root` | |
| `/etc/sudoers.d/guarden` | `0440` | `root:root` | `soil install`. **The capability split, as a file** — it grants the `hose` account the deploy verbs and nothing else (§5.1). The mode is part of the row: a grant the grantee can read is a grant the grantee can edit, and sudo refuses a world-writable sudoers file outright |
| `/etc/ssh/authorized_keys.d/hose` | `0644` | `root` | |
| `/etc/hosts` | `0644` when created; existing mode/owner preserved | `root:root` when created | root `weedr hosts sync`, under the `hosts` lock. Only the single fenced block changes; every byte outside it is preserved, symlinks and non-regular targets are refused, identical bytes are a no-op |
| `/etc/containers/`, `/etc/containers/systemd/`, `/etc/containers/systemd/users/` | `0755` | `root:root` | `weedr service add`/`ingest`, creating the uid-scoped search path. **Traversable by every uid, because the generator walks it as the service user** — a `0750` would refuse the service its own units, and the umask's answer is not a mode (the same defect `/var/lib/guarden` had) |
| `/etc/containers/systemd/users/<uid>/` | `0755` | `root:root` | `weedr service add`/`ingest`. The same traverse grant, one level down: the generator reads it as the service user |
| `/etc/containers/systemd/users/<uid>/<pod>.pod.d/` | `0755` | `root:root` | the mutator, installing the keep-id drop-in. One directory per pod, and the admin's own file in it is never touched |
| `/etc/containers/systemd/users/<uid>/<pod>.pod.d/50-guarden-keepid.conf` | `0644` | `root:root` | the mutator, on the install that renders the pin. **World-readable, and that is the point**: the generator reads this path as the service user, and a root-owned `0600` file there yields NO generated unit at all (measured). Nothing secret is in it — a `UserNS=` line names a uid and a gid — and root alone writes it |
| `/etc/containers/systemd/users/<uid>/<pod>.pod.d/90-admin.conf` | whatever the admin chose | `root:root` | **nobody but the admin.** guarden never writes it and never deletes it; the alphabetical order is what makes it override the pin (§6.3). **The renderer READS it** — `render._dropins` merges every `*.conf` in this directory into the unit before generation, which is what makes an operator's `MemoryMax=` survive a regeneration |
| `/etc/containers/systemd/users/<uid>/<container>.container.d/90-admin.conf` | whatever the admin chose | `root:root` | the admin's per-container file, the same rule one level down: guarden never writes it, the renderer merges it into that container's own unit, and a `UserNS=` line in it names a namespace a container in a pod cannot carry (§7.1) |
| `/tmp` | `1777` | `root:root` | **not the conversion's**: `systemd-tmpfiles`, through `q /tmp 1777 root root 10d` in the distribution's `/usr/lib/tmpfiles.d/tmp.conf`, applied to the `@tmp` subvolume the conversion mounts at it. `btrfs subvolume create` makes `@tmp` `0755` and nothing guarden does would change that, because the mode is the distribution's row and its owner is tmpfiles — the conversion that created the subvolume is not the thing that owns the mode on it |

`/run/guarden/locks/` is `2770 root:guarden` because `guarden` and root both take these locks
— `queue` and `deploy-*` are taken by `furrow` as the `guarden` user, and the remaining names
(`registry`, `firewall`, `ssh`, `snapshots`, `projects`, `overrides`, `modules`, `preview-cap`,
`swap-fstab`, `hosts`) by root-only callers. The setgid bit makes a newly created lock file group `guarden` whatever the
caller, and `conf.lock` states `0664` on creation because `open`'s mode is filtered by the
caller's umask: without both, a root-created `deploy-<service>.lock` under the usual `022` is
`0644 root:root` and the next `furrow deploy` of that service cannot open it for append. It is not
`0777`: a world-writable lock directory is a way for any process on the box to hold the
firewall render or a service's deploy open indefinitely, and `0777` buys nothing that `2770`
does not. The directory is tmpfs, so the row is incomplete without saying it is recreated at
boot — `soil install` writes a `tmpfiles.d` entry and nothing depends on the directory surviving.

**`/var/lib/guarden/services/` is `0711` rather than `0750` deliberately**: every service tree
under it is `0700`, so listing the directory would leak every workload name on the host and
which tracks exist, while `0711` still lets a program traverse to a service it legitimately
owns. **That grant only works because `/var/lib/guarden/` above it is `0751`** — the same
traverse-but-not-list mode, one level up, for the same users: a service user, `hose` and the
edge are in neither group and must pass through the parent to reach their own trees, and at
`0750` the child's `x` bit is unreachable. Measured, 2026-10-12, on the first golden whose
`soil storage` had actually converged: at `0750` every service user was locked out of its own
home and volumes — the defect this row corrects. `stakes` cannot use the traversal to read
anything — a `0700` tree stops it — which is
the same reason the pin store is separate from the state volumes in the first place.

The `0700` on a service's tree is load-bearing. Without it any service user can read every
other service's state volumes directly from the host filesystem, which would make every
per-consumer credential and every uid-matched firewall rule decorative.

**A quadlet unit file inside a service's tree is `0700`, the tree's own mode.** The install that writes
one and the walk that owns the tree state that one mode, so a file's mode cannot depend on which
operation ran last — which it did while a second constant said `0640`: a second instance's create
re-moded the first instance's units to `0700` without reinstalling them, and the first instance's
next deploy put them back. The service user, whose podman generator reads the file, holds read
and write either way; what two statements cost was a canonical answer, not an access. The one
exception is a module-generated systemd user unit under `.config/systemd/user/`, which is
`0644` as the mode table states: systemd parses those files as unit definitions and warns when
they are executable, and their directory remains the tree's `0700`.

Three carve-outs from `0640 root:guarden`, each for a specific reader:

- `projects.toml` and the files under `projects.d/` are `0444` because `hose` — the
  network-facing program — must read the ref allowlist, and a project name, a repository URL
  and a ref pattern are not secret. `projects.d/` itself is the `0755` directory the table
  states, because a glob that cannot enter the directory silently skips every entry. Nothing
  else in `/etc/guarden` is readable by `hose`. In particular `hose` never
  reads `allow-gated-drop`: the refusal is enforced root-side, in `weedr service remove`.
- `stakes/` is `0770 root:guarden` because `stakes` runs as `guarden`, **creates and removes**
  the pin files itself, and reads them back. `weedr pin sync` is root and reads them.
- `queue/` is `0770 root:guarden` because `furrow` runs as `guarden` and enqueues, dequeues and
  updates an in-flight request by creating, renaming and removing files there.

### 2.2 Groups

There are two groups and no per-object groups.

| group | members | why |
|---|---|---|
| `guarden` | the `guarden` user, and `weedr`'s reading of the state it owns | the unprivileged programs share the state they may read |
| `edge` | the edge's service user | the edge reads the one directory `roots` writes |

`edge` is created by `weedr module add gate-traefik`, and the edge's user is added to it there, not by
`soil install` — a host with no edge module has no `edge` group.

---

## 3. Configuration

Two formats, one audience each, deliberately: **YAML for anything a human writes inside a
project repository**, **TOML for anything guarden owns**. The manifest is YAML because a
developer editing their own infrastructure is better served by the format they know and by one
that allows comments in the obvious place. Guarden's own configuration is TOML read with the
standard library, so nothing on the host's critical path depends on a parser.

### 3.1 `/etc/guarden/guarden.toml`

```toml
[host]
domain = "example.com"  # the only substitution available to a manifest: a route base host may use ${domain}; must be non-empty when used
interface = ""  # empty: resolve the ingress interface from the default route
admin_user = ""  # empty: the invoking user at install time; the uid allowed to
  # reach the edge's API and the only uid with an interactive shell

[ingress]
alias = ""  # the address a rootless container can reach the host on. Empty until
  # `soil install` derives it from the pinned `-g` in `[network]`
  # pasta_options and writes it here, and the edge does not
  # start without it. Per §7.1 this is the gateway address pasta maps,
  # and it is a NAME the consumer resolves -- never a firewall
  # destination
tunnel_domain = ""  # the public zone used for the tunnel's compatibility
  # configuration and the dashboard host `traefik.<tunnel_domain>`. It does not
  # participate in route or preview host allocation: a route's final host is
  # always `<track host_prefix><base host>` (§4), recorded in `[route_hosts]`
  # (§3.4). Empty until the operator sets it, and `weedr` refuses to install
  # `cloudflared` without it
tunnel_id = ""  # optional: the Cloudflare tunnel id written into the generated
  # tunnel ingress as `tunnel:` when non-empty; empty when absent. Must be empty
  # when tunnel_auth = "token" (the token supplies the tunnel identity)
tunnel_auth = "file"  # credential form: "file" presents TUNNEL_CREDENTIAL as a
  # mounted credential file and writes credentials-file: into the config (for a
  # locally managed tunnel); "token" presents TUNNEL_TOKEN in the environment
  # for a remotely managed tunnel and omits tunnel: and credentials-file: from
  # the generated config
publication_range = [20000, 32767]  # loopback ports guarden may allocate
forwarded = [ "80/tcp", "443/tcp", "443/udp" ]  # what soil forwards to the edge

[network]
backend = "pasta"  # the only value v1 supports; slirp4netns is refused, not degraded to
pasta_options = [ "--map-gw", "--ipv4-only", "-a", "10.0.2.100", "-n", "24", "-g", "10.0.2.2" ]
  # the set guarden will run pasta with, and a PINNED one.
  # `--map-gw` is podman's token for the gateway mapping --
  # podman runs pasta with `--no-map-gw` by default, so without it
  # nothing reaches the host -- and `-g` is the constant `ingress.alias`
  # is derived from. The shape is validated: a set missing `--map-gw`,
  # `--ipv4-only`, `-a`, `-n` or `-g` is exit 2 naming this key, and
  # `--no-map-gw` is refused

[build]
lanes = 1  # concurrent builds; 1 is the default and the recommendation

[edge]  # host-level edge posture. Root-owned, and nothing in a manifest reaches it
dashboard = "off"  # "off": no dashboard route. "tunnel": the dashboard is served
  # on the TLS `warpsecure` tunnel-origin entrypoint only, through
  # `traefik.<tunnel_domain>`, and that host is reserved: no service route may
  # claim it and `roots sync` refuses a collision. guarden does NOT verify
  # Cloudflare-side protection: the dashboard is reachable by any WARP-enrolled
  # client unless the operator configures Access or a Gateway policy for that
  # host in the Cloudflare dashboard.
origin_allowlist = "off"  # "cloudflare": external traffic that dialled 443 or a
  # public TCP slot port is accepted only from the prefixes in
  # /etc/guarden/cloudflare-ips.conf, refreshed weekly by
  # guarden-cloudflare-ips.timer. Port 80 stays open for ACME HTTP-01.
  # A missing or empty ranges file is exit 1, not an empty allowlist:
  # `weedr firewall sync` refuses rather than locking the tunnel out of
  # its own origin

[share]  # the time-bounded grants that reach a tunnel route .
  # Root-owned, and no repository sets any of it.
max = "168h"  # the longest a `weedr share issue --until` may be. Guarden's own
  # duration syntax: <number><unit> terms, units s m h d w. There
  # is no spelling of "never", and a grant above this is refused.
  # It is also the `session_duration` on every projected vendor
  # policy, converted to the vendor's Go syntax (7d -> 168h) — a
  # second, shorter bound under guarden's own deadline.
account = ""  # the Cloudflare account id `weedr share` projects onto
app = ""  # the Access application id whose policies are the projection
token_name = "share"  # the API token's name, read from /etc/guarden/share.api-token,
  # 0600 root. The *value* is never in this file
scopes = [ "Access: Apps and Policies Write" ]  # what that token needs, recorded so an operator
  # can audit what a leaked one would reach

# [zram]  # a compressed swap device. ABSENT by default, and
  # its absence is the default rather than a value:
  # with no [zram] table, `soil packages` installs no
  # generator, `soil install` writes no configuration
  # and creates no device, and `soil sysctl` says
  # nothing about swappiness. An operator may ask for
  # one on a box where swapping to disk thrashes, and
  # the right compression is a machine-to-machine
  # tradeoff guarden cannot make for them.
# [zram]
# algorithm = "zstd"  # zstd is the only algorithm offered; the level
#  # trades CPU for ratio and 22 on a busy host costs
#  # more than the memory it saves
# level = 6  # zstd runs 1-22; guarden offers no named preset,
#  # because "high" is not a value
# size_percent = 50  # a percentage of this host's RAM, and never over
#  # 100: an absolute size is not portable and a
#  # percentage over 100 asks for a device larger than
#  # the memory backing it

# [swap]  # the swapfile size cap. ABSENT by default, and absent means the
  # RAM tier (<= 64 GiB: 2x; <= 128 GiB: 1x; > 128 GiB: 1/2x, rounded up,
  # whole GiB). max_gib caps the tier: size_gib = min(tier, max_gib). The
  # swapfile is provisioned on every host (8.7); this table only bounds it.
# [swap]
# max_gib = 1

[modules]
# homepage's shipped route uses ${domain}; set [host] domain before adding it
enabled = ["gate-traefik", "homepage"]

[[environments]]  # a track
name = "production"
host_prefix = ""  # prepended to every route's base host: `example.com`
gated = true  # refuses to start on a missing or placeholder credential
weight = 1000  # CPUWeight and IOWeight in generated units
free_limit = 0.10  # snapper FREE_LIMIT: the free-space floor (§8.1), and a TOML
  # float -- types are types, so a quoted "0.10" is a rejected row
  # and never a number read loosely. A FRACTION of the filesystem's
  # free space: this row a tenth, the rows below a fifth; a value
  # above 1 is an absolute size instead
keep_last = 7  # the daily bucket's maximum, NOT a total (§8.1)
kind = "slot"  # one service per workload
fork_from = ""  # the track this one forks from; empty starts empty (§8.3)

[[environments]]
name = "staging"
host_prefix = "staging."
gated = false
weight = 100
free_limit = 0.20
keep_last = 0  # daily bucket off; weekly/monthly/quarterly still apply
kind = "slot"
fork_from = "production"

[[environments]]
name = "preview"
host_prefix = "preview."
gated = false
weight = 10
free_limit = 0.20
keep_last = 0
kind = "instance"  # one service per workload, one instance per ref, under cap
fork_from = "staging"
cap = 3  # only meaningful on kind = "instance"
```

**The environment set is this table, not a code enum.** Adding `preprod` is appending a block;
it needs no code change, and nothing in guarden branches on a track's name. `weedr` reads this
file and **must not** rewrite it, with exactly one exception of its own: `weedr module add`
appends the module's
name to `[modules] enabled`, and rewrites nothing else in the file. That exception is why the
`modules` lock covers the write, and why the write protocol applies to this file like every
other.

A track's fields are `host_prefix` for route hosts, `gated` for the credential gate, `weight`
for resource priority, `free_limit` and `keep_last` as retention defaults, `fork_from` for
lineage (§8.3), `kind` to say
whether a track holds one service or one instance per ref, `cap` for the instance cap, and
`expose` for the environment's default exposure. `expose` is one of `loopback`, `tunnel` or
`edge` (§3.3), and **absent is the default**: a track that states nothing resolves from the
module set — the tunnel when the `cloudflared` module is enabled, loopback-only when it is
not (§10 "the module set"). Any other value is exit `2` naming the track, the way a
`kind`/`cap` mistake is refused.
A track with `kind = "slot"` **must not** carry `cap`, and a track with `kind = "instance"`
**must**; either mistake is exit `2` naming the track. `cap` appears nowhere else in this file
— there is no top-level `[preview]` table, because a second place to set it is a second place
for it to be wrong.

`fork_from` **must** name a track that exists in this same table, and must not name its own
track; either is exit `2` naming the track. An empty `fork_from` is a track that starts empty.
This is the one place a track refers to another track, and it is a field rather than a name guarden
recognises, so adding a track is appending a row and nothing else.

#### `[providers]` — environment-aware edge targets

A `needs:` entry names a logical provider (`service: postgres`). The host resolves it to a concrete service name per track, so one manifest deploys unchanged into staging and production while each environment dials its own provider:

```toml
[providers.staging]
postgres = "postgres-staging"

[providers.production]
postgres = "postgres-production"
```

Each `[providers.<track>]` table maps a logical provider name to the concrete service that serves it in that track. `Config.resolve_provider(track, logical)` returns the concrete name, or `logical` unchanged when there is no mapping — so a manifest that names a full service name (`postgres-production`) keeps working, and a host with no `[providers]` table behaves exactly as before. The resolution runs in the mutator and the renderer, at every point a `needs:` entry becomes a provider lookup, an edge key or a hostname; both sides resolve from the same table, so the key the mutator writes is the key the renderer reads.

**The two sides of a row are not held to the same rule.** The **concrete** name becomes a Linux user name, so it is a service name in full: the pattern, the 31-character limit and no `..`. The **logical** name is the manifest's own token and a lookup key that becomes nothing, so it is held to the pattern alone — the same rule the manifest's `needs:` entry is held to, and a forty-character logical name is legal in a manifest. A key that is not a name at all can never match a `needs:` entry, and a concrete name that is not one resolves to a service that does not exist — so the consumer is refused before anything is created, with a name no provider can be connected to, and the operator is hunting a line the diagnostic never describes. A name that breaks either rule is **exit `2`**, the same code the track table's own `kind`/`cap`/`fork_from` mistakes carry, and a value of the wrong type is exit `1`.

A `[providers.<track>]` for a track the host does not have is **exit `2`** and names the tracks the host does have: it is the same shape as a `fork_from` naming no track, which is a name in this file that names no track, and it is a rule this file states. A mapping nothing reads is a mapping an operator believes is in effect.

#### `[edge_overrides]` — the operator's pin

`/etc/guarden/overrides.toml` is the host-level exception to the per-track default. It holds one table:

```toml
[edge_overrides]
postgres = "postgres-staging"   # on this host, postgres always means staging
```

Precedence: **explicit override > `[providers]` environment default > literal name**. The override is host-wide and names no track — it applies to every service on the host that names the logical provider. The file is `0640 root:guarden` so that `loom`, running as `guarden`, can read it; it is seeded empty by `soil install` only when absent, and no program writes it afterwards. A pin that an operator has to re-ingest to apply is not a pin: the renderer reads the file on every render, so a pin is effective on the very next `loom render`.

**Both sides of an override row are service names in full** — the pattern, the 31-character limit and no `..` — which is a stricter rule than `[providers]` applies to its logical side (§3.1 above). The difference is deliberate and it is the override's own: the override is the one table an operator writes by hand to redirect a provider on one box, so its key is a service name in the operator's own vocabulary rather than a manifest's token. The cost is that a logical provider name long enough to be legal in a manifest cannot be pinned — and the refusal is exit `1` naming the file, because the override is read on every resolution and a bad one takes the host's edge resolution down. The override is read **first**, so this rule governs before `[providers]` is consulted at all.

The manifest refuses `environment:` and `track:` by name (spec 4): the host decides the environment. This table is where that decision is expressed — the repository names the logical provider, and the root-owned track table says which concrete service answers it per track.

`admin_user` is a login name, resolved to a uid. It is the only uid besides the service uids
and root that the firewall names, and it is the uid allowed to reach the edge's API. Root is
named because it holds the resolver's accepts (§7.6) and the operator's publication accept
(§7.6), and the two are the whole of uid 0's exceptions to the loopback deny.

The `[network]` table is load-bearing rather than a preference, because it decides whether a
container can reach the host at all (§7.1). **The set is pinned, and its shape is validated**:
a set missing `--map-gw`, `--ipv4-only`, `-a`, `-n` or `-g` is exit `2` naming the
key, because each of the five is load-bearing — `--map-gw` is podman's token for the gateway
mapping (podman runs pasta with `--no-map-gw` by default), `-g` is the constant `ingress.alias`
is derived from (§6.1), and `-a` and `-n` fix the container side of the range. An option that
removes the host mapping — `--no-map-gw`, or `--map-host-loopback none` — is exit `2` naming the
key: a container with no route to the host is not a degraded guarden, it is a box where nothing
can reach anything. `loom` writes `Network=pasta:<pasta_options>` into every generated unit,
from this table and nowhere else — with one correction podman 5.x forces: podman **prepends** a
`pasta_options` list from `containers.conf` to every container's argv, so the host-level file
does reach a guarden container; guarden owns its own half of the argv, and the validation is what holds that half to the pinned shape. `soil firewall
--check` re-renders the option set and reports drift against the installed units for the same
reason `soil storage --check` reports retention drift.

### 3.2 `/etc/guarden/projects.toml` and `projects.d/<project>.toml`

```toml
[projects.myapp]
repository = "git@github.com:you/myapp.git"
environments = { "main" = ["production"], "develop" = ["staging"], "*" = ["preview"] }
```

`environments` is an **allowlist**: it says which environments a ref may deploy to, not which
one it gets. The first matching pattern wins and `*` matches any ref; a ref matching nothing
is refused with exit `1` and the reason named.

**A pattern with more than one track in its list is legal, so the poke names the one it wants.**
`environments = { "release/*" = ["staging", "production"] }` grants two environments to a
release branch, and `hose poke <ref> <sha> [<environment>]` carries the choice. The environment
is validated against that ref's allowed set and refused with exit `2` naming the set if it is not
in it; a ref whose matching pattern grants several and which names none is refused with the set
**`[zram]` and `[swap]` are the two optional tables, and each is absent on a host that has not
asked for it.** `[zram]` is absent on every host that has not been asked for a compressed swap
device, and its absence is the default rather than a default value: `soil packages` converges no
zram package, `soil install` writes no configuration and creates no device, and `soil sysctl`
does not name `vm.swappiness`. `[swap]` is absent on every host that has not been given a
swapfile size cap, and its absence is the RAM tier rather than a value: the swapfile is
provisioned on every host (§8.7), and `max_gib` only bounds it. The implementation is
`systemd-zram-generator`, the distribution's own, on the same argument as every other runtime
dependency — no pip, no wheels, no third-party fetch — and `zram-tools` is not used. `algorithm`
is `zstd` and only `zstd`; `level` is an integer in zstd's own range of 1–22 and guarden offers
no named preset, because "high" is not a value; `size_percent` is a percentage of this host's
RAM and never over 100, since an absolute size is not portable and a percentage over 100 asks
for a device larger than the memory backing it — a value the generator itself only warns about,
which is not good enough for something guarden is about to write.

**The device is read back from the kernel and never from the file guarden wrote**:
`/sys/block/zram0/comp_algorithm` brackets the algorithm in force, `disksize` is the size, and
`swapon` reports the priority. The **level is the exception and the documents say so**: the driver declares `algorithm_params` write-only, so there is no
sysfs read-back for a level, and a check that claimed one would be checking the file. What
stands in for it is that the device exists at all, because a level the backend rejects fails
`disksize_store` and leaves nothing initialised. The expected size is computed the way
`systemd-zram-generator` computes it — `MemTotal` in MiB truncated, the percentage applied in
floating point, truncated again, then the driver page-aligns — because any other arithmetic is a
`--check` reporting drift forever against a device of exactly the right size.

**zram is swap, and that answers §8.** A zram device is RAM, so it does not move the free-space
floor `FREE_LIMIT` reads and the retention story is unaffected. It does change
`vm.swappiness`, which therefore joins §6.1's canonical sysctl set with the same "never from a
manifest" property — and only when the table is present, because absent means absent down to the
last sysctl.

**A converge that only ever creates cannot take down what it created**, so a marker under
`/var/lib/guarden/soil/` records that the device is guarden's. Removing the table and re-running
`--apply` swaps the device off, resets it, hot-removes it, removes the marker, and **replaces the
generator configuration with a sectionless one rather than deleting it** — the package ships
`/usr/lib/systemd/zram-generator.conf` with a `[zram0]` section at 50% of RAM, and the generator
falls back to that vendor file when the `/etc` file is absent, so a deleted configuration does not
take the device away; it reverts the host to the distribution's default device and the next
`daemon-reload` re-creates it. This is the converge-in-both-directions property `soil sysctl` has,
made true rather than assumed. **A `zram:` key in a manifest is refused
by name** in all three vocabularies a repository speaks — the manifest's own top level, a
Compose service's keys, and a hand-written quadlet file's `Sysctl=` line — because a repository
that could state a device would be a second place for it to be wrong.

printed. "First match wins" decides *which set applies*, and nothing inside the set is decided by
order — a rule that silently deployed the first track in a list would make a permission set
behave like an assignment, which is the confusion the allowlist exists to avoid.

This is a client-supplied argument and it is worth being explicit about why it is not the hole
`--project` was. The environment is a value from a closed set of track names the **operator**
wrote in a root-owned file, checked against the specific set that ref's pattern grants, before
it is used. It cannot name a project, a path, or anything outside that set, and the mutator
re-checks it — `furrow` proposing an environment the allowlist does not grant changes nothing.
A `--project` argument was a different animal entirely: it named a whole repository, and
`sshd` appends the client's own command, so it was never the operator's value to begin with. An entry in `projects.d/` overrides the same
project in the file above; `weedr project add` writes the `projects.d/` copy so a project can
be edited without touching the shared file.

### 3.3 `/etc/guarden/services/<name>/overrides.toml`

Created on first grant.

```toml
[ports]
open = [ "8080/tcp" ]  # public ports the admin grants this service. A grant
  # is a translation to a publication (§7.5), so the
  # registry must already name the container it goes to:
  # a port the registry cannot resolve is refused, not
  # half-rendered

[firewall]
allow = ["wireguard-peer"]  # requested `firewall:` rule names this service asked for and
  # the admin agreed to install (§7.7). Names, never rule text:
  # the rule lives in the manifest that asked for it, and the
  # file an operator reviews stays readable. A name no manifest
  # requested is refused, not installed

[retention]
keep_last = 7  # the DAILY bucket's maximum; overrides the track's default
free_limit = 0.08  # a percentage of free space; overrides the track's default
weekly = 4  # the ladder's other buckets, per-volume. `keep_last = 0` turns
monthly = 6  # off the daily bucket only, and these still keep twelve
quarterly = 2  # snapshots, so an operator who wants none sets them here

[groups]
add = ["video", "render"]  # supplementary groups for the service user

[mounts]
allow = ["/dev/dri"]  # host paths this service's units may bind-mount

[expose]
tunnel = ["web"]  # route labels published through the tunnel instead of the service's
  # resolved destination; a loopback record still wins (§3.3)
tunnel_only = ["api"]  # a subset of `tunnel`: these labels render on the
  # `cloudflared` entrypoint ONLY, so the edge never accepts them on
  # `web`/`websecure`. Off unless named. A label that names no route, a
  # route that also has `edge`, or a host without the cloudflared
  # module is warned about and the `tunnel_only` restriction is ignored
  # (the route stays on its normal tunnel entrypoints, never on
  # `websecure`) — never exit 2, because a root-owned file must not wedge
  # every later `roots sync`

[basicauth]
required = false  # the default basic-auth middleware (§6.2 `weedr basicauth off`)
  # is NOT attached to this service's edge routers. Absent is the
  # default: the middleware is on.

[ownership]
volumes = { "scratch" = 999 }  # the host uid that owns a bulk volume's tree
  # A uid `/etc/passwd` does not carry, a
  # name the manifest does not declare, and a `state`
  # volume are each refused

[tcp]
routes = { "socks" = "tcp0" }  # manifest route label -> edge TCP entrypoint
  # (ADR-0031). The claim is the slot reservation; the
  # route's recorded destination decides whether the slot
  # is publicly forwarded (`edge`) or carried only by
  # cloudflared (`tunnel`). Written by `weedr tcp open`.
```

`[expose] tunnel_only` is the obsolete legacy spelling from before the two TLS roles. Every tunnel
route already renders on `warpsecure` and never on `websecure`, so the label no longer selects an
entrypoint. `roots` keeps accepting existing root-owned labels without wedging a host or warning
when the configured tunnel entrypoint exists; it warns only when no tunnel entrypoint is enabled.
A label that names no route, a route whose destination includes `edge`, or a non-tunnel route is
still warned about and ignored, never exit 2.

**`[tcp] routes` is the admin's claim of an edge TCP slot for one TCP route** (ADR-0031). The
key is a manifest route label whose entry is `protocol: tcp`, and the value is an entrypoint the
enabled edge module declared in `tcp_ingress` (§3.6). One slot carries one upstream, so a slot
held by any other route is refused, including a second label of the same service. The claim is
inert when the route is gone, no longer TCP, on a preview instance, or loopback-only. The
route's recorded destination decides the posture: `edge` renders a public DNAT and accept on the
slot's port, `tunnel` renders no public translation and an accept for cloudflared to dial the
slot, and `loopback` is refused by `weedr tcp open`. A TCP route carries no edge login; the
container's own authentication is the protection.

`keep_last` and `free_limit` override the track's defaults. `groups.add` gives the service
user supplementary groups, which is how a hardware-transcoding service reaches `/dev/dri`
without the renderer having to know anything about video. `mounts.allow` is the only way a
host path outside the service's own volumes and `/etc/guarden` becomes bind-mountable: the
renderer refuses every other one, and an entry here is a grant in the same sense a port is.
`firewall.allow` is the same shape of grant in the same file and for the same reason: the
manifest asks, the admin decides, and the repository cannot widen it (§7.7).
`expose.tunnel` names route labels that are published through the tunnel instead of the
service's resolved destination: a labelled route resolves to the tunnel when the
`cloudflared` module is enabled and to loopback when it is not, and a service whose
**record** is `loopback` (§3.4 `[exposure]`) keeps it — the grant is a widening, and private
is the answer that loses nothing. The track's `expose` field (§3.1) states the
per-environment default — `loopback`, `tunnel` or `edge` — and **absent is the default**: an
unset `expose` resolves from the module set, the tunnel when `cloudflared` is enabled and
loopback-only when it is not, so no `[expose] edge` key is needed and no track has to state
a posture to be private. `edge` is a value a track states and `public` is the record's word
for the same position (§3.4, §6.2 `weedr expose set`).

Nothing else is overridable. Routes, edges, state volumes, the unit source and the credential
schema are the repository's, and this file does not touch them.

**`[ownership] volumes` names the host uid that owns a volume's tree**, and it is
the eighth table. The manifest names the volume and the admin names the uid, so a repository
cannot declare one (§7.7); a name the manifest does not declare is refused, because a grant on
no volume is a grant an operator would believe is in effect; a uid `/etc/passwd` does not carry
is refused, because a number nobody owns is not an owner; and a `state` volume is refused,
because its tree carries snapper's `.snapshots` and its image may chown its data,
and whether an image chowns is not knowable before it runs. The owner is applied by guarden's
own walk at the reconcile (§5.3), never by a chown the container performs, and the walk runs on
a converged reconcile too — the grant has no verb of its own, so writing the file and re-running
the reconcile is how an operator applies it. A grant REMOVED is the create path's walk — the
tree rule that owns every volume on a create that is not converged — so it takes effect on the
next deploy that is not converged, and the reconcile walks only the volumes a grant names.

**What the grant buys is host-side ownership, and nothing more.** The subtree is owned on the
host by the named uid, and a process running as that uid reads it — a backup agent run as that
user, another service's container whose own service uid is the granted one, an operator
inspecting as root. **A container cannot act as that uid**: a unit whose image declares a user
carries `UserNS=keep-id:uid=<image uid>,gid=<gid>`, which maps exactly one
image uid onto the service identity and leaves every other host uid unmapped inside the
container, so the granting service's own container does not read the subtree and
**cross-service volume sharing is not something this table provides** unless the admin names
the other service's own uid. The service user loses the volume's tree — it stays `0700` and it
is the granted uid's — and the tree above the volume is still the service's, so a process
running as the granted uid reaches the volume through a path the host allows it (a bind mount
guarden made, an operator's root shell); guarden does not widen the tree above a volume to make
one.

**`[basicauth] required = false` is the operator's per-service opt-out from the default
basic-auth middleware**, and it is a widening in the same sense: the service's
edge routers are served without the login every other service carries. It is root-owned, it
is written only by `weedr basicauth off <name>` and `weedr basicauth on <name>` (§6.2), and
**no manifest key reaches it** — a `basicauth:` key in a repository is refused by name (§4).
**The credential is not destroyed by it**: the blob and the htpasswd entry stay, and turning
the middleware back on re-attaches the same login, because the mint is a fact (§3.4) and the
opt-out is a setting. The setting takes effect where the middleware is attached: `roots` reads
it from this file each time it writes the edge's own configuration for the service (§6.4), so
`weedr basicauth off` writes it and syncs in the same act, and a later sync reaches the same
answer. The route slice carries the **mint** and never this setting.

### 3.4 `/var/lib/guarden/registry/<name>.toml`

Written only by the mutator.

```toml
service  = "myapp-production"
workload  = "myapp"  # the part of the service name before the environment
project  = "myapp"  # the manifest's project, or the project its --from source
  # belongs to. Never a path basename: under the new layout the
  # staging directory's basename is a sha
app  = ""  # the app's root as the source tree spells it — `apps/api` for a named app, and
  # the empty string for the tree root, which is every single-app service (§5.3).
  # Absent in a record written before a repository could hold several apps, which
  # reads back as the tree root and is therefore a state and not a gap. Refused
  # unless it is a path inside the tree, and it is what locates the manifest,
  # the schema and the unit source in the home
environment  = "production"
uid  = 1004
created  = "2026-09-29T10:12:00Z"
source  = "manual"  # or "gitops"; recorded, and it changes nothing
installed_by = "gate-traefik"  # the module that created this service, or absent for a service
  # created by a poke or by hand. This is what makes step 1 of
  # `weedr module remove` answerable, and it is the reason modules
  # record provenance at all: without it "a service the module
  # installed is not the module's own" has nothing to consult
deployed_sha = "9f2c1ab"  # the poke commit the service's own deploy came from — the
  # staged tree this record describes, as the caller names it. Written by the
  # ingest that installed it, beside the record's source hash. An instance's
  # deploy is the instance's and does not write it, and a service no poke has
  # deployed (`add`, `create`, a module) has none: absent is a state, not a gap.
  # It is a REPORT and never a decision. The sha is the caller's claim, nothing
  # checks the tree against it, and no program answers "has this changed" from
  # it (§6.6, §6.7)
basicauth = true  # the default edge login (basic auth) was minted for this service at
  # creation, while the gate module's policy was in force. Absent
  # is a service created before the policy — grandfathered, with
  # no middleware — and that absence is a state, exactly like
  # `[gate]` never having been evaluated. Written by the mutator
  # at creation and read by the renderer through the route slice;
  # no manifest key reaches it (§4's closed key sets). This is
  # the MINT, a fact about the past; whether the middleware is
  # attached is a SETTING in the root-owned overrides.toml,
  # and the two are separate on
  # purpose: the opt-out does not un-mint the login, and turning
  # it back on re-attaches the same one

[publication]
web = 20114  # container name -> allocated loopback port
api = 20007  # the edge's API publication, when it has one

[edges."postgres-production"]
port = 5432
as  = "db"
auth = "database"  # database | secret | none

[edges."orders:443:api"]  # a `via: tunnel` edge: the key is provider, port, `as:`
port = 443
as  = "api"
auth = "secret"
via  = "tunnel"  # absent is `pasta`. A pasta edge also carries
  # `publications`, the provider's own allocation copied in; a tunnel
  # edge carries none, because nothing on this host carries that
  # traffic and the consumer is a client of the other host's ingress
hostname = "orders.tunnel.example.net"  # the name the manifest stated, recorded
  # so the render answers from this record rather than from the manifest:
  # one value, one holder. `weedr service list`'s `edges` field set (§1.2)
  # carries the port, `as:` and `auth:` and does not carry this

[provides]
kinds = [ "db" ]  # what the manifest's provides: listed, and only that. Written by
  # the mutator at creation from the manifest, and this is the ONLY
  # copy a consumer can read: the provider's own tree is 0700 to
  # the provider and loom runs as guarden. Absent for a service
  # whose manifest declares none, which is not the same as empty

[route_hosts]
web = "web"  # route base host -> final allocated host: the track's root-owned
  # host_prefix in front of the manifest's base host (§4), with no domain or
  # tunnel suffix added. This record's route is on the production track, whose
  # prefix is empty, so a base host `web` allocates the bare `web`; a base host
  # `example.com` is `example.com` here, `staging.example.com` on staging, and
  # `preview.example.com` on preview. Every deployed service, including one on
  # an instance track, carries its final hosts here. A claim, like a
  # publication: allocated, refused when taken, released on remove

[route_destinations]
web = "loopback"  # manifest label -> where that route is published: `loopback`, `tunnel`
  # or `edge`. The mutator's resolution at creation (§3.3), stored
  # because the first answer stands: installing a module or editing
  # a track re-postures services that do not exist yet and never a
  # running fleet. `soil --check` reports a recorded destination
  # that no longer matches what it resolves to now, naming the
  # service, and never corrects it

[ports]
requested = ["8080/tcp"]  # what the manifest asked for, in manifest order
granted  = ["8080/tcp"]  # what an admin has granted; a subset of requested

[firewall]  # the manifest's `firewall:` entries (§7.7), written by the
  # mutator at creation exactly as [ports] is, and for the same
  # reason: the renderer has no business writing them and the
  # admin's decision needs somewhere to be read from
requested = [ { name = "wireguard-peer", chain = "guarden-svc",
  rule = "-p udp --dport 51820 -j ACCEPT" } ]
granted  = ["wireguard-peer"]  # a name an admin has agreed to install. overrides.toml is the
  # authority and this is its mirror, so a rule survives its
  # service's manifest until the admin closes it

[state.data]  # one table per declared volume, state and bulk alike
config  = "myapp-production-data"  # absent for a bulk volume
snapshots = 42  # newest snapshot number; absent for a bulk volume

[instances."feature\\x2dx"]  # instance tracks only: the escaped ref is the key
created = "2026-09-28T18:03:11Z"
publication = { web = 20120 }  # that instance's own publications, allocated per instance so two
  # instances of one service can both be routed at once
seed  = { data = 38 }  # per state volume, by configuration name

[gate]  # one per SERVICE, not per instance: every instance shares the
  # service's uid and therefore one secret store, so the
  # credential state is a property of the service. Omitted
  # entirely when the gate has never been evaluated, which is
  # NOT the same as state = "ready"
state  = "blocked"  # ready | blocked | not-required
reason  = "missing required key: DB_PASSWORD"  # present only when state = "blocked"
checked = "2026-09-29T10:12:03Z"  # when the verdict was last taken, by `weedr service gate`
  # or by `weedr service start` re-checking

[generated]
"API_KEY" = "2026-09-29T10:12:00Z"  # a value guarden minted, not one a human planted. Once
  # minted it is indistinguishable from a planted value, so
  # this is the only record that it was not one

[immutable]
"data" = "production rollback base, 2026-09-29"  # the chattr +i escalation, with its reason.
  # Written by `weedr service immutable`, which sets the
  # flag and this record together, and cleared by
  # `weedr service mutable`, which clears both.
  # revision had no writer for this table at all and the
  # runbook said to record the escalation with `stakes pin`,
  # which is a different thing: pinning also raises the
  # snapshot to important=yes under the number cleaner, so
  # it was a retention side effect presented as note-taking

[exposure]  # the operator's exposure record for this service in this environment,
  # and the only writers are `weedr expose set` and `weedr expose
  # unset` (§6.2). Absent means the default — the track's `expose`
  # (§3.1) or the derived posture — and the absence is a state,
  # like `[gate]` being absent. A service's name carries its
  # environment (§5.1), so this registry file IS the service ×
  # environment entry
value = "public"  # `loopback` | `tunnel` | `public`; `public` is the operator's word for
  # the `edge` destination, and `tunnel` resolves to `loopback`
  # when the `cloudflared` module is not enabled (fail-closed)
```

`workload` and `project` are different things and may differ. `workload` is the service name
without its environment segment. `project` is the manifest's `project` field, defaulting to
the project its `--from` source belongs to — the `<project>` of `--from poke <project>@<sha>`,
or the source service's project for `--from <service>`. The instance cap
counts per **preview service**, which is per workload and environment — never per project,
because two repositories may declare the same project name.

`app` is the app's root as the source tree spells it — `apps/api`, and the empty string for the
tree root — because a service's record has to say which app of a multi-app source it came from
(§5.3). It is a path and not a name: the app's name is the middle segment of the service name,
and the two agree by construction because the name is what the app was resolved from. A record
that predates apps reads back as the empty string, which is exactly the single-app service it is.

The registry is the single record of a service's identity, its edges, its publications, its
lineage and its ports. It is a **projection**: anything derivable from the manifest and the
host is recomputed, and only what cannot be — the uid, the sha, the allocated ports, the
snapshot numbers, the seeds — is stored. Three values are recorded **decisions** rather than
derivations, and their first answer stands: `route_destinations` (the exposure each route
resolved to when it was created, §3.3), `basicauth` (whether the default edge login was
minted at creation) and `[exposure]` (the operator's act, §6.2). Each was decided once, by
an act, and recomputing it from the current module set or track would re-posture a running
fleet behind its operator's back. They move only through the acts that write them — service
creation, `weedr expose set`/`unset` — and `soil --check` reports a recorded exposure that no
longer matches what it resolves to now rather than correcting it.

### 3.5 The write protocol

Every file more than one process may read while another writes is written like this, with no
exceptions: take `flock` on `/run/guarden/locks/<name>.lock`; write a temporary file **in the
same directory** as the target; `fsync`; `rename` over the target; release by exiting or
closing the descriptor.

A reader **must not** take a lock. Because writers rename, a reader sees file or the
new one, never a partial one, and a path that does not exist is absent rather than an error.

The lock names, and the composite operation each one covers:

| lock | held across |
|---|---|
| `registry` | a read of the registries, the change, and the write — for one service |
| `projects` | a project's allowlist edit. **Not** the dispatch decision: `projects.toml` is root-owned `0444` and only root writes it, so a reader of it has nothing to serialise — `hose` takes this lock never, and §3.5's rule that a reader takes no lock is what makes that true rather than accidental |
| `overrides` | a read of every service's overrides, the change, and the write |
| `firewall` | **the whole render, the diff, and the install of `50-services.conf` and every `services/<name>.conf`** — without it two concurrent grants each render and the stale one installs last, silently dropping the other's rule |
| `ssh` | a container-only SSH exposure or authorized-key edit: read, change, write |
| `snapshots` | the mark reconciler **and** the cleanup unit (§8.5) |
| `swap-fstab` | the swapfile's fstab entry: read, replace or append, write (§8.7) |
| `hosts` | the whole root-side `/etc/hosts` fence convergence: read `/var/lib/guarden/tunnel/hosts` and `/etc/hosts`, validate, compute the bytes, write, flush the resolver cache, and verify the first managed name through the raw DNS stub; never nested (§7.3) |
| `queue` | enqueue, dequeue, and the state of an in-flight request |
| `deploy-<service>` | one deploy of one **slot** service, end to end, so two deploys of the same service cannot overlap while different services proceed in parallel |
| `deploy-<service>-<escaped-ref>` | the same, for one **instance**'s deploy. On a `kind = "instance"` track every instance of a service is deployed separately and is forked and rolled back separately, so one shared `deploy-<service>` lock would serialise an entire track's previews behind each other. The two names cannot collide: a `-` in a service name is a legal character, but the slot lock carries no ref and this one always does, and `<escaped-ref>` never contains a raw `/` |
| `preview-cap` | counting instances and evicting, so two creates cannot both pass the cap |
| `modules` | installing or removing a module's services, groups and grants |

**Locks are taken in a fixed order, and the order is part of the contract.** Several of these
compose, and without an order two mutations can deadlock instead of serialising. The order is:

```
modules  >  projects  >  overrides  >  registry  >  preview-cap  >  queue  >  firewall  >  ssh  >  snapshots  >  swap-fstab  >  hosts  >  deploy-*
```

Each program takes what it needs and releases before taking the next, and **never two at once**
unless they are adjacent in that list and taken left to right. The compositions the order exists
for: `weedr module add` takes `modules`, releases it, then calls `soil firewall --apply` which
takes `firewall` — two locks, in sequence, never nested (§6.2). A preview create takes
`preview-cap`, releases, then `registry`, releases, then its `deploy-<service>-<escaped-ref>`.
`registry` is "for one service" and an add touches one service's registry plus possibly a
provider's, so it takes them **one at a time in lexical order of service name**, never two — that
is what "for one service" is for.

`hose` takes none of these. It is not a member of the `guarden` group, so it could not open them
even if it wanted to, and it needs none: it reads a root-owned `0444` allowlist to make a
dispatch decision and writes nothing that a lock protects.

`<escaped-ref>` in a lock name is the **same escaped form** as the registry's instance key
(`feature\x2dx`, §3.4) and the instance directory's, so one escaping rule governs every place a
ref becomes part of a path, a key or a filename. A raw ref is never used in any of the three,
because a ref taken raw may contain `/` and turn one lock file into a path that does not exist.

`guarden.toml` has **three writing verbs**, not one, and two of them share a key:
`soil install` writes the derived `ingress.alias` — from the pinned `-g` — `host.admin_user`,
and the initial `[modules] enabled` seed from cloud-init or the install script;
`weedr module add` appends to `[modules] enabled`; and `weedr module remove` takes an entry
back out. The statement that this file has a single writer was wrong twice over.

The rule for every one of them is the same, and it is the rule for adding a fourth: **a write
takes the `modules` lock, goes through this protocol, and rewrites only the keys it owns.** A
read-modify-write of `[modules] enabled` re-reads the file under the lock rather than trusting
what it saw before it, so `soil install` seeding the list and `weedr module add` appending to it
cannot lose one another. Two writers of one key is legal here because both take the lock; two
writers of one key with neither taking it would not be. The `hosts` lock is the last named lock
before `deploy-*`, and it covers the root-side read of `/var/lib/guarden/tunnel/hosts` and host
`/etc/hosts`, the validation, the fence computation, the atomic byte-preserving write, the
best-effort resolver cache flush, and the raw stub verification; never two locks nested (§7.3).
A service's name still goes into the consumer's own unit (§7.3); the canonical
`/var/lib/guarden/tunnel/hosts` list is written by `roots` and consumed by root
`weedr hosts sync`, which owns the active fenced block in host `/etc/hosts`. The pin store is
deliberately exempt from the protocol's locking: one file per snapshot, created and removed by
name, never aggregated, so there is no read-modify-write to lose.

### 3.6 `/usr/lib/guarden/modules/<name>/module.toml`

The module registry is this directory. There is no separate registry file, and
`weedr module list` reads the directory plus `guarden.toml`.

```toml
name = "gate-traefik"
requires = []  # modules that must be installed first

[[services]]
service = "traefik-production"  # created by weedr service add, from the shipped manifest
ingress = [ "web:80/tcp", "websecure:443/tcp", "websecure:443/udp" ]  # forwarded by soil firewall
tcp_ingress = [ "tcp0:1080/tcp" ]  # a TCP slot pool: allocated and bound, forwarded only by a claim
api = true  # the service publishes an API/dashboard, restricted to admin_user
tunnel_tls_entrypoint = "warpsecure"  # private TLS origin; default certificate, no redirect

[[switches]]
program = "roots"  # the shared program this module relies on
```

A module declares the services it installs, the shared programs it relies on, the ingress it
declares for forwarding, the TCP slot pool its routes may claim, whether the service has an API,
and the modules it requires. `ingress` is forwarded by `soil` unconditionally; `tcp_ingress` is
not: a slot is forwarded only when a service claims it with an `edge` destination (ADR-0031).
Each slot is still allocated a loopback publication and bound on the edge pod, like
`tunnel_tls_entrypoint`. A `tcp_ingress` entry is `tcp` only, may not share an entrypoint name or a
port with `ingress`, and is validated against the shipped unit source when the module is added.
`tunnel_tls_entrypoint` names the tunnel-origin TLS entrypoint; it must exist, terminate TLS, not
be a redirect, API or TCP-slot entrypoint, not be declared in `ingress`/`tcp_ingress` (and not be
the public `websecure` entrypoint), and bind a distinct container port. The legacy plaintext
`tunnel_entrypoint` spelling is accepted only as a transitional reservation during a two-phase
cutover; the renderer never attaches new routers to it.
It never declares a path, a mode, or a program that does not exist. A module contributes no
code: the programs are shared and ship with guarden.

---

## 4. The project manifest

`.guarden/service.yml` at the root of an **app**, and an app is a directory. A repository that
holds one app at its root — the shape every repository had before apps existed — has the file at
`<repository>/.guarden/service.yml`; a repository that ships several apps puts one such file in
each app's directory, at any depth (`apps/web/.guarden/service.yml`,
`services/api/.guarden/service.yml`).

An app is found by that file's location and by nothing else. There is no index and no `apps:`
list, because a list is a second declaration that goes stale: an app the tree ships and the list
forgets is an app that silently never deploys. The app's **name** is the last path component of
the directory holding the manifest, and the app at the repository root has the **empty** name.
The name is a path component and not a path, so the roots may sit at any depth and `apps/web` is
the app `web`.

**Per-environment manifests (Option B).** A repository may ship an environment-specific manifest
beside the base one: `.guarden/service.<environment>.yml` or `.guarden/<environment>.service.yml`,
where `<environment>` is a track name from the host's `[[environments]]` table. When a deploy is
made on that track, the environment-specific manifest is selected in preference to the base
`.guarden/service.yml`; on any other track the base manifest is used. The selected document is
copied into the service's home under the canonical `.guarden/service.yml` name, so everything
downstream reads one manifest regardless of which environment selected it. When both forms exist
for one app root, the environment-specific one wins; a duplicate app name across two different
roots is still refused.

Three rules follow, and each is a fact about the tree rather than a preference:

- **An app's name is the middle segment of its service's name** (§5.3), so it must match
  `^[a-z0-9][a-z0-9._-]*$`. A directory whose name cannot is refused, exit `2`, naming the
  directory.
- **Two apps in one repository may not share a name**, and the refusal names both directories.
  Two roots called `web` would name one service twice, and the second deploy would land on the
  first one's service carrying the other tree's manifest.
- **An app may sit inside another app's tree**, and the two are two services: the outer app's tree
  contains the inner one's files, which is a fact about the repository its build context has to
  live with rather than a second declaration.

```yaml
project: myapp  # optional; defaults to the project the --from source
  # belongs to, never to a path basename

units: compose.yaml  # or: units: .guarden/quadlet/ — exactly one

grouping: one-service-per-app  # how this app's containers become services (CONTEXT.md)
  # `one-service-per-app` is the default and the only value implemented: the app is
  # one service, one user, one home and one pod. `one-service` — several apps'
  # containers in one service — is in the vocabulary and REFUSED until a ticket
  # implements it: accepted and then rendered as the default, it would be a key that
  # silently does nothing, which is what the closed key set exists to prevent.

pod:  # the one network namespace this app's containers share (§7.1)
  name: myapp  # OPTIONAL. The pod's name, and the only name a `networks:` entry
  # in the unit source may carry. Defaults to the workload: `<project>` for the
  # app at the tree root, `<project>-<app>` for a named one (§5.3).

state:  # snapshotted: a btrfs subvolume with a snapper configuration
  - data
bulk:  # not snapshotted, and empty after a fork
  - chainstate

needs:  # declared edges to other services
  - service: postgres-production  # a guarden service
  as: db  # the prefix for this edge's generated variables
  port: 5432
  auth: database  # database | secret | none
  databases:  # OPTIONAL, `auth: database` only: the databases this edge owns
    - odoo  # each is `<consumer>-<name>`, owned by the edge's one role
    - btcpay
  - app: api  # the OTHER spelling: another app of THIS repository (§5.3)
    as: api  # its service is `<project>-api-<environment>`, and no host table moves it
    port: 3000  # the container port it serves inside its own unit
    auth: none  # a sibling app is reached, never provisioned
  # via : pasta | tunnel — how the provider is reached. Absent is `pasta`: the
  # provider is this host's, dialled on its allocated loopback publication.
  # `tunnel` is a provider on ANOTHER host, dialled at the route hostname that
  # host publishes; see the entry below.
  - service: orders  # another host's service; no registry entry here
  as: api
  auth: secret  # a tunnel route's credential is `secret` or `none`
  via: tunnel
  hostname: orders.tunnel.example.net  # that host's route hostname, and the
  # only name guarden cannot derive: it is a fact about the other machine.
  # `port:` is `443` when absent, and any other number is refused

provides:  # what this service can offer a consumer, as KINDS
  - db  # consumed as `as: db`, which also gives DB_HOST/DB_PORT
  - secret  # consumed as `as: secret`, verified with a shared credential
  - http  # what a sibling app offers: consumed as `needs: app:`, any `as:` (§7.3)

ports:  # public ports requested from outside the host
  - container: web  # a container in THIS service, exactly as under routes:
  port: 8080  # the container's own port; the loopback publication is guarden's

routes:  # published to the edge or carried by the tunnel
  - container: web  # a container in THIS service
  port: 3000  # the container's own port; the loopback publication is guarden's
  host: "example.com"  # a BASE host, not a label; it may write name.${domain}
  # for [host] domain. The allocated final host is the track's root-owned
  # host_prefix + the substituted base host: `example.com` on production,
  # `staging.example.com` on staging, `preview.example.com` on preview with
  # the ref as a path segment (§9); no domain or tunnel suffix is added
  auth: true
  - container: socks  # a TCP route: Traefik carries it on a claimed slot
    port: 1080
    host: "socks.example.com"
    protocol: tcp  # http (default) | tcp; tcp refuses auth: true (ADR-0031)

siblings:  # a container of THIS service another container may dial (§7.3)
  - container: api  # a container in THIS service
    port: 3000  # the container's own port; the publication to dial is guarden's

firewall:  # firewall rules this service ASKS for (§7.7). A request and
  - name: wireguard-peer  # nothing else: none is installed until an admin grants it
  chain: guarden-svc  # one of guarden's own chains; today the only value
  rule: "-p udp --dport 51820 -j ACCEPT"

widgets:
  - container: web
  file: .guarden/widgets/web.yml

schema: .guarden/.env.schema  # names, types, examples; never values

scrub:  # the operator's policy for a CLONED copy of this database.
  # `weedr clone transform` reads it and nothing else does. Every row of
  # a `tables:` entry goes; a `keys:` entry removes the rows whose named
  # column matches a prefix or one exact value. It is not SQL.
  tables:
    - name: ir_mail_server
  keys:
    - table: ir_config_parameter
      column: key
      prefix: "mail."

config_files:  # repository templates rendered into the service home (§6.3)
  - source: templates/odoo.conf.j2  # a path inside the repository
    target: /etc/odoo/odoo.conf  # an absolute path inside the container
```

`service:` names a guarden service; `container:` names a container inside this service; `app:`
names another app of the same repository (§5.3). A `service:` or `app:` key inside a `routes:`
or `widgets:` block is a validation error, because the manifest's whole point is that a developer
can tell which is which. `port:` under `routes:` is
the **container's** port and is required: guarden allocates the loopback publication that
Traefik dials, and the manifest never names it. `port:` under `siblings:` is the **container's**
port too, and it is required for the same reason (§7.3): it is what guarden translates into the
publication the sibling is dialled on, and the manifest never names that either.

`protocol:` on a `routes:` entry is `http` (absent is `http`) or `tcp`. A TCP route is carried
by Traefik as opaque bytes on one edge TCP slot the admin claims in the service's root-owned
`[tcp] routes` (§3.3, ADR-0031); it is never dialled directly. `auth: true` is refused on a TCP
route, because Traefik's TCP routers have no forward-auth or basic-auth middleware and dropping
the request silently would render an unprotected route that looked protected. The route's
destination still decides whether the slot is public (`edge`), carried by cloudflared
(`tunnel`), or unexposed (`loopback`). One container carries either HTTP or TCP routes, never both,
and one route port: a container has one publication, so two routes naming two ports of it would
both be forwarded to the first one. The edge's accept set is keyed by container, and the two
protocols need different accepts.

**A `needs:` entry names its provider with exactly one of `service:` or `app:`, and the two are
not the same question.** `service:` is a name the **host** resolves per track through
`[providers]` (§3.1); `app:` is another app of the same **repository**, and guarden resolves it
to `<project>-<app>-<environment>` — the consumer's own project and the track its own deploy is
on. Nothing on the host can move it, because there is nothing for a host to decide: the pair is
a fact about the repository. A `service:` entry's `as:` prefix is a **kind** and is compared
kind to kind against the provider's `provides:`; an `app:` entry's `as:` is only the prefix of
its generated variables, because the sibling's kind is `http` and one app may offer several
ports. `auth: database` and `databases:` are refused on an `app:` entry: a sibling app is
reached, and provisioning into another app's engine is a `db` provider's job.

`needs` and `provides` must agree, and they are compared **kind to kind**: a consumer's
`as: db` requires a provider whose `provides:` lists `db`, and its `as: secret` requires one
that lists `secret`. An edge's `auth:` is a second, separate matter — it says how the consumer
authenticates, not what the provider is — and it does not have to match anything in
`provides:`. The comparison is against the provider's **registry**, not its manifest, so there is
one input and one exit code: a disagreement is exit `1` with both kinds and both service names
named. 
because it required reading two manifests the renderer cannot reach.

Validation rules:

- Unknown top-level keys are refused, and so are unknown keys **inside** a known one. Each
  block has a closed key set: a `needs` entry takes `service`, `app`, `as`, `port`, `auth`,
  `databases`, `via` and `hostname` and nothing else, and exactly one of `service` and `app`; a
  `routes`, `ports` or `siblings` entry
  takes `container` and `port`; a `pod` block takes `name` and nothing else, and `name` is a name
  and not a path; a `firewall` entry
  takes `name`, `chain` and `rule` and nothing else; a
  `widgets` entry
  takes `container` and `file`; a `config_files` entry takes `source` and `target` and nothing
  else; a `scrub:` entry takes `tables` and `keys` and nothing else, a
  `tables` entry takes `name` and nothing else, and a `keys` entry takes `table`, `column` and
  **exactly one** of `prefix` and `equals` — a rule that named neither would match every row of
  the table, which is what a `tables` entry is for; a `provides` entry is a **single string naming a kind** — `db`,
  `secret`, `http` — and nothing else, because a `provides` entry carries no value and no structure; a
  `state`/`bulk` entry is a string. An unknown key inside one
  of them is refused **by name**, the same as an unknown top-level key. This was a gap: the
  rule covered only the top level, so a typo in a nested key was silently dropped and a
  manifest asking for `authentification: true` got a route with no auth on it and no diagnostic
  saying so.
- **Two apps of one repository may not name the same pod.** A pod is a per-user podman object, so
  it never spans two services (§7.1): two apps are two services, two Linux users and two pods, and
  a `[pod] name` two apps share is refused, exit `2`, naming both apps and the name. The default
  pod name cannot collide — it is the workload — so the rule is about a name written down. It is
  asked of a request that deploys the whole repository, which is the one place every app's
  manifest is in hand; a request naming a single app sees one manifest and does not ask it.
- `grouping` takes `one-service-per-app` or `one-service` and nothing else. `one-service-per-app`
  is the default and the only value implemented — one app, one service, one user, one home, one
  pod — and `one-service` is refused, exit `2`, naming the value, both spellings and the reason:
  accepting a key and then rendering the default would be a key that silently does nothing.
- An `environment` key is refused **specifically**, with a message saying the host decides the
  environment and where the decision is recorded.
- A `basicauth` key is refused **specifically**, with a message saying the host decides it and
  where the decision is recorded. The default basic-auth
  middleware is on for every service, and **no repository may turn it off** — the same rule
  that refuses `exposure:` and `public:`, and for the same reason: a repository that could
  remove the login in front of its own route would be publishing itself.
- `project` must match `^[a-z0-9][a-z0-9._-]*$`. It has no length limit of its own; the
  **resulting service name** must not exceed 31 characters, and that is what is checked.
- `state` and `bulk` entries must match `^[a-z0-9][a-z0-9._-]*$`, must name a volume the unit
  source mounts, and a name may not appear in both.
- `config_files` is a list of entries, each a mapping with the closed key set `source` and
  `target` and nothing else. `source` is a path inside the repository: not absolute, and with no
  empty, `.` or `..` component. `target` is an absolute path inside the container matching
  `^/[^/]+(/[^/]+)*$` with no empty, `.` or `..` component. Two entries may not name the same
  `target`, because the rendered file
  would be written twice. The check is on the manifest's own shape; whether `source` exists in
  the tree is the renderer's question (§6.3).
- **A manifest that provides the `db` kind must declare a volume.** It is refused, exit `2`,
  when it declares neither `state:` nor `bulk:`. The rule and its limits, stated once, because
  the failure it prevents is silent and the data is gone with nothing saying so:
  - **Where the rule fires, and where it does not.** It fires where a repository's
    **declaration** is accepted: `weedr service ingest`, `weedr service add`, and `loom check`.
    It does **not** fire when guarden reads back a document it already holds — the copy of a
    manifest in an installed service's home, which `weedr service start`, `gate`, `restart`,
    `build` and `secret list` all read, and which the firewall render reads. The reason is
    §1.2's own dividing line: §4 governs "`.guarden/service.yml` at the root of an app", and
    "the installed services" are on the **host** side of input against host. A rule that
    refused to read back the operator's own running service would make it unstartable and
    unmanageable — and the operator's staging postgres, the very service this rule is written
    for, is such an installed service. **What is refused is a new declaration; what is left
    alone is what is already installed.** The price is stated rather than hidden: an
    installed `db` provider with no volume keeps running and keeps losing its data on the
    next recreate, and no verb says so — the diagnostic belongs to the declaration that
    would fix it, which is the next `ingest` or `add`.
  - **Why `db` and not every kind.** Guarden writes into a `db` provider itself: §5.3 step 10
    creates the role and the database in the provider's own engine, and that is a write to a data
    directory. It happens when a consumer's `database` edge is provisioned, so a `db` provider
    nobody edges to has had no role created in it — but the kind is the one that means a
    database, and a database holds data. The other kinds (`bitcoin`, `nbxplorer`, `btcpay`,
    `nostr`) are reachability — an endpoint with no data of its own that guarden made — so a
    service that keeps files declares a volume for them whatever it provides.
  - **Why the data would be ephemeral without one.** A container that mounts no declared volume
    keeps its data in **podman's anonymous volume** for whatever path the image declares, and
    podman's garbage collector removes that volume when the container is recreated. The data
    does not survive a re-ingest, a restart or an image rebuild. A declared volume is a btrfs
    subvolume under the service's own tree (§8.1), which the collector never touches.
  - **What the rule cannot see, and says so.** The data path is often the **image's** own
    `VOLUME` and not anything the repository states — a compose that names no path at all is
    exactly the case that loses the data. Guarden cannot read it: the renderer is unprivileged
    and pure (§6.3) and the image is not pulled until a start. So this rule is on the
    **declaration** and not on the path, and a repository that names no path is refused by
    exactly the same one line as one that names a path it did not declare.
  - **What the rule does not cover.** A service whose data lives on a **host path** permitted by
    `[mounts] allow` in the root-owned `overrides.toml` is durable already, and this rule does
    not reach it — the mount is a host fact, not a manifest declaration.
  - **A `state:` volume and a `bulk:` volume both satisfy it.** What the rule protects is the
    data being *gone*; `state:` adds the rollback on top, and a provider that wants that
    declares `state:`.
- `needs` entries must name a service this host already has, carry an `as:` kind, and a port in
  range. **A provider has to exist before its consumer, and the edge is refused before anything is
  created.** An edge dials the provider's own allocated publication (§7.4), which lives in the
  provider's registry entry and nowhere else, so a consumer whose provider is absent, whose
  provider's manifest names no container on that port, or whose provider's registry entry
  allocates no publication for that container has no port to dial — and every creation path
  renders the consumer in the same command (`service.create`, and `module add` immediately after
  it), where that edge is refused. So the mutator makes the same refusal first, before the system
  user, the home and the volumes, and the refused service leaves nothing behind: no registry
  record, no units and no tree. A poke creates services in dependency order: the provider first.
  The one refusal that is `2` rather than `1` is a self-edge — a `needs:` entry that resolves to
  the service declaring it has no consumer, and the manifest named it itself.
- **None of that holds for `via: tunnel`, which is a service on another host.** There is no
  registry entry here to read, no container of the provider's on this host and no publication to
  copy, so the entry states what only the other machine knows — the route hostname its ingress
  publishes — and dials it on `443`. `hostname:` is required there and refused on every other
  edge, because a pasta edge's name is the provider's service name and the renderer writes it
  (§7.3); `port:` is optional and, when stated, must be `443`; `auth:` is `secret` or `none`,
  because a `database` edge creates its role *inside* the provider and the mutator that would is
  not on that machine. The provider **registered here** is checked rather than trusted: the
  hostname must be one of its `[route_hosts]` values and that route must be published `tunnel`, so
  a producer recorded `loopback` — which publishes no name a consumer could dial — is refused by
  name. A provider absent from this host's registry is another machine's, and nothing local is
  asked of it: exit `0` and an edge, not a guess. **And an `auth: secret` tunnel edge plants no
  credential**: the token is the vendor's Access service token, so the unit asks podman
  for `<AS>_SECRET` and the store holds nothing until an operator runs `weedr secret set` — a
  gated track's gate holds, and an ungated track's start refuses with the key and that command.
  A minted value here would satisfy the gate and authenticate nowhere, which is a green verdict
  about a credential that cannot work.
- **The provider's `provides:` is read from the provider's registry, never from its manifest.** A
  manifest that declared both sides of every edge would be one document the renderer cannot
  reach: the consumer's tree is `0700` to the consumer and `loom` runs as `guarden`, so the
  provider's `provides:` lives in a file the mutator wrote and the renderer can read. The
  consequence is that **every** disagreement has a single input, which is why there is one exit
  code for it rather than two: a provider with no registry entry, or one whose `[provides]
  kinds` does not include the consumer's `as:`, is **exit `1`** with the kind and both service
  names in the diagnostic. There is no case where the disagreement is visible from two manifests
  alone, so §1.2 has no `2` row for it — a check no program could have performed.
- **`as:` is the variable name, uppercased.** `as: db` gives the consumer `DB_HOST` and
  `DB_PORT`; `as: cache` gives `CACHE_HOST` and `CACHE_PORT`. There is no mapping table to keep in
  step, and no per-edge exception: the manifest names the prefix, so a service that wants
  `SEARCH_URL` writes `as: search`. For a `database` auth edge the credential additionally arrives
  as `/run/secrets/DB_PASSWORD` — the same uppercased prefix plus `_PASSWORD` — and for a `secret`
  edge as `/run/secrets/<KEY>` named in the manifest's schema.
- **A `database` edge also names its role and its databases, because neither is derivable
  from `as:`.** It adds `<AS>_USER` — the role — and `<AS>_DATABASE`, or one
  `<AS>_<NAME>_DATABASE` per entry in `databases:`. **The role is the consumer's own name, and
  there is one per consumer per provider**: the edge is the unit of authorization (§7.6), so a
  second database is a second object owned by that one role and not a second authority. The
  databases are `<consumer>` when the key is absent, and `<consumer>-<name>` per entry otherwise,
  so the half the manifest chooses is the suffix and the half that keeps two consumers of one
  shared provider apart is guarden's: a staging and a production service both asking for `odoo`
  are two databases. The mutator creates exactly these objects (§5.3 step 10) and the renderer
  emits these names from the same two functions, so the variable and the object cannot disagree.
  **One `<AS>_PASSWORD` covers all of them, deliberately**: a leak of the consumer's secret is a
  leak of every database the edge owns, and the manifest has no second edge to give it —
  a second `database` edge to one provider is refused, because `as:` must name a KIND and `db`
  is already the prefix of the first one. That refusal is why `databases:` is a list.
- **`databases:` is a list of names, and only on a `database` edge.** Each entry must match
  `^[a-z_][a-z0-9_]*$` — it is the suffix of a postgres identifier — and a name may not appear
  twice in one list. A `databases:` key on an edge of any other `auth:` kind is refused rather
  than carried, because that edge creates no database and the list would be a declaration that
  does nothing. A derived name over postgres's 63-byte identifier limit is refused rather than
  truncated: postgres truncates silently, and two names could be truncated into one.
- `ports` entries carry `container:` and `port:`, exactly as `routes` entries do, and `port:`
  is the **container's** port. A bare `"8080/tcp"` string is not a valid entry. This is a
  correction rather than a new requirement: a grant is a translation to a publication (§7.5),
  a publication is allocated per container, and an entry that named only a public port named no
  container, so there was nothing for the grant to translate to and `weedr port open` could not
  render a rule at all. A public port alone is not a destination. The manifest's whole position
  is that a developer can tell which is which, and `ports:` is the only place a public port
  appears — a `route` is reached from the edge over loopback and needs no public port at all.
- The protocol comes from the container port's declared protocol in the unit source, and a
  `ports:` entry **may not** disagree with it. `"8080/tcp"`-style protocol suffixes are
  therefore not used anywhere in a manifest entry; string form carried the protocol, and
  carrying it in two places is two places for it to be wrong.
- `routes` must name a container the unit source defines, and carry a container port.
- **A route's `host:` is a base host, not a label, and the allocated name is
  `<track host_prefix><base host>`, with `host_prefix` root-owned.** The repository states
  the base host — `example.com`, `test.guarden`, `api.klimatit`, `supplements` — and the
  host says what the final name is: with `host_prefix = "staging."` a manifest writing
  `example.com` claims `staging.example.com`, and with the production track's empty prefix
  it claims `example.com`. The destination adds no suffix: a route whose destination is
  `tunnel` is allocated the same `<track host_prefix><base host>` as one whose destination
  is `edge` or `loopback`, and `[ingress] tunnel_domain` does not participate in route or
  preview host allocation. **A final HTTP route host under `[ingress] tunnel_domain`
  cannot have the public `edge` destination**: `weedr service ingest`, `weedr expose set`/`unset`
  and `roots sync` refuse it, because a public edge router needs a Let's Encrypt certificate
  and the tunnel zone is not served on the public entrypoints. A `protocol: tcp` edge route
  is exempt: it renders on a public TCP slot entrypoint and never uses TLS on the edge path.
- **A base host that already starts with a configured track's non-empty `host_prefix` is
  refused.** With `preview.` configured, a manifest writing `preview.example.com` would
  allocate `preview.preview.example.com`; the allocator refuses the base host by name.
- **The repository states the base host, and guarden appends no domain.**
  A base host may be written literally or use the `${domain}` substitution from
  `host.domain` (the substitution rule below): for example `name.${domain}`
  becomes `name.example.com` with `[host] domain = "example.com"`. The
  substituted result is validated and is the base host the track's root-owned
  `host_prefix` is prepended to; `${domain}` is refused when `[host] domain` is
  empty, and every other placeholder is refused. `host.domain` is not appended
  to a route's base host and does not constrain which host a repository states.
  A repository that wants `app.example.net` writes that as its base host, and the
  track's root-owned `host_prefix` is the only thing guarden prepends.
- **The earlier revision combined the label and the domain and validated nothing.** It made the
  full name the label inside `host.domain`, and it validated neither the label nor the result — so
  any repository could claim any name in the operator's domain and two services claiming one was
  undefined. The name is now the base-host form above, and the second claimant is refused.
- `host:` must match `^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\Z` and must
  be at least one label. An uppercase character, an underscore, an empty label, a leading or
  trailing dot, a wildcard, a port, a control character or a Traefik matcher character such as a
  backtick is exit `2` naming the value. A wildcard was the shape that would have been dangerous
  and the reason the pattern is closed rather than a list of prohibitions.
- **A host is allocated, like a publication, and the allocator refuses the second claimant.** A
  second `weedr service ingest` whose final route host is already taken is exit `1` with the
  holder named, exactly as for a duplicate port (§1.2). The allocation lives in the host's
  `[route_hosts]` table, holding the final host for every deployed service and every
  instance-track service, so it survives regeneration. The collision set includes the final
  hosts of all deployed services, including instance-track preview hosts; two services cannot
  claim one final host. Multiple refs of one instance-track service share its final host and are
  separated by `/<ref>` (§9). Nothing about this is cooperative: a repository cannot take a name
  that is already serving, and a service that loses its host on removal has it released, so the
  name becomes available again.
- **Allocation and rendering come strictly from deployed service records.** No route, host or
  preview host is allocated or rendered for a track with no deployed service record: a
  preview-only deployment creates and allocates only the preview service's final host, and a
  production route does not appear until a production service is deployed.
- **A `zram:` key is refused specifically, in all three vocabularies a repository speaks.** It
  is host configuration, it is in the root-owned `/etc/guarden/guarden.toml` (§3.1), and the
  answer is never in a repository — the same shape and the same reason as `environment:` and
  `weight:`. The refusal covers the manifest's own top level (and any block nested inside it),
  a `zram:` or `swap:` key on a Compose service, and a `Sysctl=` line in a hand-written quadlet
  file, because those are three parsers on three inputs and a refusal in one of them would leave
  the door open in the vocabulary most developers write. `sysctls:` and `swappiness:` are refused
  with them: `vm.swappiness` is the one real sysctl this design adds to the set `soil sysctl`
  owns, and neither is a grant nor a request, so neither is anything a repository may state.
- A `ports:` entry names a container the unit source defines, exactly as `routes:` does. The
  container's port is also how its publication is found, so a container named only in `ports:`
  gets a publication like any other (§7.4). This is the case the whole grant model rests on: a
  peer-to-peer service with no route and no dependency exposes a public port and nothing else.
- A **`firewall:` entry is a request and installs nothing** (§7.7). `name` must match
  `^[a-z0-9][a-z0-9._-]*$` and be unique within the manifest, because it is what a grant names
  and two entries sharing a name would make that grant ambiguous. `chain` may be omitted and
  defaults to `guarden-svc`; naming a chain guarden does not render is exit `2` naming the chain
  and the rule. `rule` is one iptables-shaped line matching `^-` followed by option tokens and
  exactly one `-j` or `-g` target, and it may **not** open, close, rename, flush or set a policy
  on a chain or a table, nor jump to a chain guarden does not render — each is exit `2` naming
  the rule and the key. There is no position, priority or comment field, so nothing in a
  manifest says where in the chain a rule goes: that is guarden's, and it is why a grant cannot
  be rendered somewhere the default deny has already matched.
- `widgets` must name a container the unit source defines, and the file must exist.
- `as` must be unique within the manifest, because it is the prefix of generated variables.
- A self-edge is refused.
- Exactly one of `compose.yaml` at the app's root and that app's `.guarden/quadlet/` must exist.
  Both present is ambiguous; neither present names both accepted locations.
- The manifest may not contain a key that **records** a grant, nor one expressing a build
  priority, a snapshot priority, a resource cap or weight, or a data source. Each is refused by
  name. `ports:` is a request and is legitimate; a key that records an open host port is not.
  `firewall:` is the same shape of thing and for the same reason: it records nothing that is in
  force, and the only file that does is the root-owned `overrides.toml` (§7.7).

  The rule is not the manifest's own vocabulary's alone. A `compose.yaml` that states a resource
  cap or a weight — `mem_limit:`, `mem_reservation:`, `memswap_limit:`, `mem_swappiness:`,
  `cpus:`, `cpu_quota:`, `cpu_period:`, `cpu_rt_runtime:`, `cpu_rt_period:`, `cpuset:`,
  `pids_limit:`, `ulimits:`, `oom_kill_disable:`, `oom_score_adj:`, the `cpu_shares:` weight, or
  a non-empty `deploy.resources.limits` / `deploy.resources.reservations` — is refused by name
  with exit `2` before the converter is driven, because the two vocabularies state one thing and
  a rule that held only one of them would be a rule a repository says in the other. A cap an
  operator *grants* is written in the admin's own drop-in,
  `/etc/containers/systemd/users/<uid>/<unit>.container.d/`; a weight is the track's, in the
  root-owned `guarden.toml`.
- **There is no range form** for a port, in a manifest or in a grant: a service that wants a
  block of ports lists them. A range would make the manifest harder to read than the firewall it
  produces, and a service needing a hundred ports is a signal that it should be reached over an
  overlay rather than by publishing a hundred.

`${domain}` is the only substitution, from `host.domain`. It applies to a manifest route base
host before validation and allocation and to a rendered unit; a route host using `${domain}` with
an empty `[host] domain` is refused, and no other placeholder is accepted. No host environment
variable and no service name is substituted, because both would make a rendered unit depend on
when it was rendered.

`compose.yaml` must stay valid Compose and is converted by the renderer, never by the mutator.
A repository that ships quadlet units has them used as they are, after the checks in §6.3.

**The division of labour in that conversion is stated here because it was not.** The pinned
`podlet` does the mechanical Compose-to-quadlet translation, and `loom` drives it,
post-processes its output, and owns every field the design has an opinion about:

- **podlet owns**: container, image, command, entrypoint, environment, user, working
  directory, ports before stripping, volumes before rewriting, and the labels quadlet needs.
  Compose is a large and still-moving specification and reimplementing the translation is a
  project of its own with a long tail of edge cases; the renderer exists to make the
  *security* decisions unprivileged, not to re-derive a converter.
- **`loom` owns, on the output**: the refusal list (§6.3), the whole `PublishPort` set, the
  `Network=pasta:` line from `[network] pasta_options`, `AddHost=` per edge, the credential
  requests, the `Volume=` lines — podlet's `<name>.volume` suffix stripped, and each declared
  volume rewritten to the path the mutator made (§6.3). **Every one of those overwrites or
  removes something podlet emitted**, which is why running podlet is not the same as trusting
  it: it is a translator for the fields guarden has no opinion about, and not a security
  boundary for the fields it does.

So `loom` invoking `podlet` does not weaken the rule that the mutator never runs a program over repository input — the mutator runs no program at all over repository input, and podlet runs as the unprivileged renderer, which is exactly where that rule puts the conversion.

The secret schema is a **varlock schema**, `.guarden/.env.schema`, named by the manifest's
`schema:` as a path inside the app directory: not absolute, and with no empty, `.` or `..`
component. There is no
`.env.example` — the schema is the single source of truth and the two are never kept in step
because there is only one. guarden does **not** run varlock, does not depend on it, and is not
installed by `soil`; the annotations are read as text, which is why the four below are the only
ones that carry meaning and an unknown annotation is ignored rather than refused:

- `@required` — the key must be set, and a gated track refuses to start without it
- `@sensitive` — the key's value is a credential and is never printed, never listed by name
  with its value, and never rendered
- `@type` — informational for guarden, which stores every value as text
- `@example` — the example the gate rejects while it is still present

**The varlock defaults are part of the contract, because a project will not spell them out.**
`@defaultSensitive` is `true` unless the file says otherwise, so a bare `DB_PASSWORD=` is
already a credential and needs no decorator; `@defaultRequired` is `true` unless the file says
`infer`. guarden therefore treats **every key in the schema as a credential and every key as
required** unless the file's own root decorators say otherwise, and reads those two decorators
to find out. A project that writes `@defaultRequired=infer` gets "a key with a value in the
schema is required, a key without one is not", and a project that writes
`@defaultSensitive=false` gets "only keys marked `@sensitive` are credentials". Getting this
wrong fails closed: a key guarden believes is optional is not required, and a key guarden
believes is a credential when it is not is stored encrypted and injected as a file, which is
harmless.

Nothing is generated from the schema into the repository: a service's credentials exist only in
its own store.

---

## 5. Services, tracks, instances

### 5.1 Names

A service name is `<workload>-<environment>`, where the environment is the last
`-`-separated segment and must name a track in the environment table. The workload may
contain dashes, dots and digits. The whole name must match `^[a-z0-9][a-z0-9._-]*$`, must not
exceed 31 characters — the Linux user-name limit — and must not contain `..`. A workload
that comes from a repository's app is composed from the project and the app's name, and
§5.3 is the one statement of how.

`other-app-production` parses as workload `other-app` in `production`. There is no `--env`
flag on `ingest` or `add`: the name carries the environment, so a name and an environment
cannot disagree.

**A repository that ships several apps ships one service per app, and the app is a segment of
the name: `<project>-<app>-<environment>`** (§5.3). The tree-root app is the exception on the
evidence rather than on principle: `<project>-<environment>` is a service name with no app
segment, and `<project>--<environment>` is not a name at all. The **last** `-`-separated
segment is still the environment, so an app whose own name carries dashes is unambiguous —
`shop-api-production` is the app `api` of the project `shop`, or the tree-root app of
`shop-api`; which one it is is answered by the project the deploy came from, never by
counting segments. A name whose app segment is empty in the middle — `<project>--<environment>`
— is refused, because an empty middle is how the tree-root app is spelled and that spelling is
the one without a second hyphen.

`weedr service create` is the one verb that carries an `--env` flag, and it is
covered after this paragraph. A name with no recognised environment segment is exit `2` —
**except** that `weedr service add` with no environment in the name resolves a default and
prints the resolved name. The default is
**the first track in table order with `gated = false` and `kind = "slot"`**, which is `staging`
in the shipped table. It is resolved that way rather than hardcoded as the word `staging`
because the shipped table is a default and not a list in the code, and an operator who has
marked `staging` gated would otherwise have a documented default that creates a gated service —
exactly what this rule exists to prevent. **If no such track exists, the name is exit `1` naming
that fact**, not a silent choice of a gated track. An omitted environment segment on `add` can
never create a gated service.

`weedr service create <name> [--env <environments>]` is that exception. Its `--env` is a
comma-separated list, and with no flag it defaults to `production`. It may
default where `add` may not because of what the verb is: an operator at a terminal, asking by
hand for a service that does not exist, through a verb the mutator's own account may run but
that no poke reaches (§6.6). The name it created is printed with the uid
(`created myapp-production uid 123 from <template>`), so a default that resolved to a gated
track is seen in the output rather than inferred.

**"A service that does not exist" is enforced rather than assumed.** A name the registry
already holds is exit `1` naming that entry, asked for **every** environment in the list
*before* any of them is created, and `create` never overwrites a service: the record, the
volumes, the `provides` and the instances that name carries are not this verb's to discard.
`1` and not `2`, because the name is well-formed input and §1.2 writes `2` for nothing else,
and what refuses it is the host's own state — the entry that already exists — which is how
`weedr service remove` answers an instance list and `weedr service purge` an absent record.

**No verb on the privileged surface carries a flag that widens authority, and this is structural
rather than conventional.** A sudoers rule that names a command without an argument
specification matches *any* arguments, and sudoers has no negation, so a rule granting
`weedr service remove` also grants `weedr service remove --purge-state`: the prohibition could
never be expressed in the file, only described in prose. The three verbs that would need such a
flag therefore do not have one, and each capability is a separate verb instead:

| capability | verb | on the `guarden` sudoers rule? |
|---|---|---|
| deploy a poke's staged tree | `furrow deploy` | **yes** |
| drop a preview instance | `furrow preview drop` | **yes** |
| read the deploy queue | `furrow queue list` | **yes** |
| read the deploy lanes | `furrow status` | **yes** |
| read the projects | `weedr project list` | **yes** |
| create a service from another service's tree | `weedr service add` | **no** |
| create a new service from a template | `weedr service create` | **yes** |
| fork, with a chosen source | `weedr service fork` | **no** |
| grant a public port | `weedr port open` | **no** |
| install a requested firewall rule | `weedr firewall open` | **no** |
| drop the default basic-auth login from one service's routes | `weedr basicauth off` | **no** |
| destroy a service's volumes | `weedr service purge` | **no** |
| roll a service back to a snapshot | `weedr service rollback` | **no** |

The rule is written by `soil install --apply` as `/etc/sudoers.d/guarden`, `0440 root:root`. It
grants the `hose` account — the one a poke arrives as — the ability to run the listed verbs **as
`guarden`**, the mutator's own identity, and nothing else. A poke reaches a deploy, and the
deploy reaches `weedr service ingest` as `guarden`; that is how a service comes to exist, and
the capability it carries is the one the table says: create a service and nothing else.

**There is a SECOND rule in the same file, and it is the one that lets the deploy reach the
mutator at all:** `guarden ALL=(root) NOPASSWD: /usr/lib/guarden/bin/weedr`. It names the
PROGRAM and not the verbs, because a sudoers rule matches a command's arguments as written and
the real invocation carries a service name and a sha (§6.6). The verbs it carries are the
ones the mutator itself enforces, and the mutator's list is the spec's §6.6 list — so the
table above and that list are the same policy, read in the two places each can be read.

Every verb that *is* granted is granted whole. A caller that can run `furrow deploy` creates a
service and nothing else: it cannot grant a port, cannot destroy data, cannot roll anything
back, and cannot choose where a service's tree or data comes from, because none of those is a
flag on something it can run.

**A rule naming a program without its verb matches any arguments at all**, which is why every
entry names a verb and not a program — and why the argument is part of the grant rather than a
detail of it. Measured on a live host: a rule naming `furrow status` admits `furrow status` and
refuses `furrow deploy`; a rule naming the bare `furrow` admits `furrow deploy --from poke
<anything>` and everything else the program can do.

Names are service names everywhere. There is no separate host-name convention, no suffix, and
no alias: the name a consumer resolves is the service's own name, and the route target Traefik
receives is `<name>:<publication>`.

### 5.2 Instances

An instance is a preview of one service, named by the ref it tracks. **Every verb takes the
ref raw**, and escaping is internal: `weedr service ingest myapp-preview/feature-login --from poke <project>@<sha>`
and `furrow preview drop myapp-preview feature-login` both take `feature-login`, and the directory,
the registry key and the deploy lock are all `systemd-escape` of it, so `feature/x` and
`feature-x` can never collide. A name `[/<ref>]` whose ref is **empty** is exit `2`: a
trailing slash names no instance, and the empty string would otherwise be read as "no
instance" and render into the slot.

An instance's unit is `<unit>.container` inside the instance's own directory, and the name
systemd knows it by is the entry `<unit>-<escaped-ref>` in the service's own quadlet
directory (§2) — podman's generator reads only that directory — with start and stop
translating between the two, so two instances of one service never answer to one unit name.
**The container's own name is `<name>-<container>-<escaped-ref in hex>`**: podman accepts
`[a-zA-Z0-9][a-zA-Z0-9_.-]*` in a container name and nothing else, where systemd's `\xNN`
carries a backslash podman refuses and any dashed encoding is ambiguous at the component
container/ref boundary, while hex of the instance key is injective and always valid.
Container names, like publications (§7.4), are therefore distinct per instance, and two
previews of one service run at once.

Instances exist only for a track whose `kind` is `instance`; asking for one otherwise is exit
`2`. They live under the service's home and share its user, its image store, its publication
namespace and each other's directories.

**Instances of one service are one trust domain, and that is a decision rather than an omission.**
They share one uid, so a compromised instance can read every sibling instance's state volumes and
the service's secret database — all of it sits inside the service's single `0700` tree (§5.3),
owned by one user. **There is no per-instance user, no per-instance `0700` and no per-instance
subuid range, and an implementer shall not add one.** The alternative was considered and costs
a subuid range, a home and an image store per instance, which on a small host is more disk than
the isolation is worth.

The reasoning is that a preview is the operator's own fork of a project the operator already has
publish access to. An untrusted fork is a different problem, and the answer is not a per-instance
user: it is that the untrusted repository is its own **service** in its own track, and the
`projects.toml` ref allowlist is narrowed (§3.2) so only its own refs may deploy. A per-instance
user would give isolation between an operator's own branches and nothing against a contributor
who can push to the repository, which is the case that actually matters.

### 5.3 What a service owns

A service's tree comes from exactly one of three places, and never from a path an argument names.

```
  weedr service ingest <name[/ref]> --from poke <project>@<sha> [--check]  on the guarden rule
  └ CI's tree, already on the box. The system builds the path.

  weedr service add <name[/ref]> --from <service>  root only
  └ copy that service's manifest and unit source

  weedr service create <name> [--env <environments>] [--template <template>]  on the guarden rule
  └ manually create a new service from a template
```

**The name carries the app as well as the project.** An app is a directory holding
`.guarden/service.yml` (§4), and the service it deploys as is
`<project>-<app>-<environment>` — or `<project>-<environment>` for the tree-root app, whose name
is empty. The last `-` segment is the environment (§5.1) and the service name begins with the
project, so an app's service is the project and the app joined by `-`, exactly as a single-app
project's service is the project alone: `myapp` at the tree root deploys as `myapp-staging`, and
`apps/api` of the same repository deploys as `myapp-api-staging` from the same staged tree.

The app is **recovered from the name rather than passed beside it**. The name is the mutator's
whole interface for a poke — `weedr service ingest <name> --from poke <project>@<sha>` — so a
second argument naming the app would be a second way to say what the name already says, and the
two could disagree. On `ingest`, where the project is an argument of the same command, the prefix
is the project's and the suffix is the environment's, so nothing is guessed: a name that is
neither `<project>-<environment>` nor `<project>-<app>-<environment>` is exit `2`. The
`--from <service>` form of `add` is the other case and needs no such rule — it copies one app's
tree out of the source service, and the new name is the operator's (§5.1). The registry records
the app's **root** as the source tree spells it — `apps/api`, and the empty string for the tree
root — because a service's record has to say which app of a multi-app source it came from
(§3.4); the app's *name* is in the service name and is not stored twice.

A tree that ships an app the name does not match is refused, and the refusal names the apps the
tree does ship — "no app called `api`" without that list sends the operator to the wrong
directory: a poke for `myapp-api-staging` against a tree whose only app is at the root is a name
and a repository that disagree, and neither of the two is the host's state.

There is **no `--from <path>`**, and that is the whole security argument rather than a
convention. A path is the one argument in this interface that can
mean something other than what it says, and every mitigation for it was a check — staging
confinement, a `realpath` resolution, a symlink refusal, a uid-conditional allowance. A service
name and a `<project>@<sha>` pair are not paths. The system resolves them to locations it already
owns, and there is nothing left to confine.

**What an app adds to a service's record, and what a rename does.** The app's root is part of the
record (`app` in §3.4): it is a path inside the tree — the empty string for the tree root — and
the manifest, the schema, the unit source and the Containerfile are read from it, because the
home holds the **whole** tree (§6.6) and only the app root holds that service's declaration.
**Renaming an app directory renames its service**, so a deploy that asks for the old name is
refused with the apps the tree now ships (§4), and nothing is silently orphaned: the inventory is
`weedr service list`, and the old service is removed by `weedr service remove` if it is no longer
wanted.

Each verb accepts exactly one `--from` form, and the error names the alternatives. `ingest`
accepts only `poke <project>@<sha>`; `add` accepts only `<service>`; `create` takes no `--from`
at all and builds a service from a template installed root-owned in
`/usr/lib/guarden/templates/services/`.

**The rule is about the verb surface, not about every read.** A root-owned program reading a
root-owned path it shipped is not a caller naming a location, and one case depends on the
distinction: `weedr module add` creates the module's declared services from the unit source in
`/usr/lib/guarden/modules/<name>/`, which guarden shipped and root owns. It reads that path
itself, takes no `--from` form for it, and offers no way for anyone to name a different one. So
the rule above — a tree comes from exactly one of those three places, never from a path an
argument names — holds for every caller, operator, `furrow` and `hose` alike, without implying
that `weedr` may not read its own installation.

Two consequences, and they are the reason this is the shape rather than a preference:

- **The box never authenticates to a forge.** There is no git clone form, so a private repository
  is not a special case — CI holds the credential, pushes a tarball, and `hose` receives it. That
  removed the need for a deploy key, a token or an `.netrc` on the host, which was the reason
  `--from git` was awkward in the first place.
- **A poke cannot promote anything but itself.** `--from <service>` is root-only and `ingest` has
  no such form, so a branch can never create a service out of another service's tree. It ships
  its own tree, into a track the allowlist approves. A compromised `guarden` program cannot
  promote a staging manifest into production either, which was possible while `weedr service
  fork --from` was on the same rule as the verbs a deploy needs.

`ingest` requires its two arguments. `add` requires `--from`, and is also the reconcile command:
run either again to apply an edited manifest.

**A poke may create a service in a gated track, including `production`, and that is forced rather
than chosen.** With no `--from git` and no `add --from <service>` for CI, the staged tree a poke
carries is the only path in the system that brings code to a workload that does not exist yet. A
rule that only root could create a production service would make the first production deploy of
every new project impossible, not safer. So CI creates, and what stands between a push and a
running production container is not the creation but the gate: the service exists, builds and
installs, and **does not start** until an operator has planted its credentials and run
`weedr service start`, which needs root (§6.6). The gate is a mutator verdict precisely so that
the thing that starts a production service is never reachable from a workflow key.

In order:

1. The registry entry, if absent.
2. A system user of the same name, home `/var/lib/guarden/services/<name>/home`, no login
  shell, linger enabled, and a subuid/subgid range allocated by the system with
  `useradd --system --add-subuids-for-system`, falling back to `usermod --add-subuids`. The
  mutator reads `/etc/subuid` and `/etc/subgid` back and **fails loudly** if the range it
  asked for is absent. Every service user gets a distinct range; a shared range would map
  every container's root to the same host uid. The home is `0700`; the service tree is `0700`.
3. Supplementary groups named in `groups.add`.
4. The home's quadlet directory.
5. For each `state` and `bulk` entry, a btrfs subvolume owned by the service user, and for each
  `state` entry a snapper configuration named `<service>-<volume>` with soil's canonical value
  set (§8.1). A `bulk` volume gets a subvolume and no configuration.
6. An allocated publication for every container named in a `routes:` entry, a `ports:` entry or a
  `needs:` entry, for every edge entrypoint declared in `ingress` or `tcp_ingress`, and for the
  edge's API when the module declares one (§7.4). A `ports:` entry is
  here because a grant is a translation to a publication: without this a peer-to-peer service
  with no route and no dependency would be grantable in the manifest and unrenderable in the
  firewall.
7. A firewall accept rule per edge, and the drop rules for every publication (§7.6). Any
  `firewall:` entry the manifest declared is **recorded in the registry and left pending**
  (§7.7): creation records the request and installs none of it, which is the same answer a
  requested port gets.
8. A forwarded public port for every granted entry in `overrides.toml` (§7.5).
9. For a track with `gated = false`, a generated value for every `@sensitive` key the schema
  declares and no value has been planted for — minted once, stable until the service is
  removed, and visible in `weedr service list` as generated. A gated track gets no generated
  value: there, a missing key is a gate failure, and generating one would hide it. **A key a
  `via: tunnel` edge asks for is not minted here either**: its value is the vendor's,
  and a minted one would be the unusable placeholder the edge itself no longer plants.
10. For a `database` edge, **one role named after the consumer and one database per name the
  edge declares** — `<consumer>` when the manifest names none, `<consumer>-<name>` per entry in
  `databases:` — a minted password planted as a podman secret in the **consumer's** store, and
  nothing in the provider's. For a `secret` edge, a minted secret planted in both, because the
  provider has to be able to verify it. **A `via: tunnel` edge plants nothing**: its
  credential is the vendor's Access token, which guarden cannot mint into a value that
  authenticates, so the key stays a request nobody here satisfies and `weedr secret set` is the
  only way a value arrives — the condition §6.6 already answers for on either track. **A role
  and a database that exist are left as they are**: the creation is conditional on the name
  being absent, and only the password is set again, so a repeat converges. A database of this
  edge's own name that another role already owns is refused, with both names printed, rather
  than taken over — a database name is global inside the provider, and changing its owner would
  take the other consumer's data.

  **The provider is the concrete service the consumer's track resolves the manifest's
  logical name to** (§3.1): the role and the databases are created in *that* provider, and
  the edge's registry record is keyed by its name. A manifest that names no logical name
  names the service itself, and nothing changes.

  **This step is re-attempted by the command that starts the consumer, because it is the one
  step the deploy order makes too early.** A poke installs the provider and the consumer in
  dependency order and no ingest starts anything, so the provider's container is usually not
  running when step 10 runs: it warns, plants the credential, and creates no role — and the
  deploy that would re-run step 10 answers `converged` and installs nothing, so the credential
  and the role it names would stay parted forever. That was ticket 284's finding: **every
  `auth: database` edge on the measured host was decorative**, and the consumers that worked
  did so as the provider's superuser with a hand-written literal. So `weedr service start` —
  and `weedr service restart`, which is a stop and a start — runs step 10 for every `database`
  edge of the service it is starting, before the units are handed to systemd. The provider is
  up by then, the container that needs the role is about to run, and the creation is
  idempotent; a provider that is still down is the same warning and does not refuse the start.
  The one refusal remains the engine's own: a `psql` that answers wrongly, or a server older
  than 10, fails the command it ran under.
11. Units and config files, rendered by `loom` and installed by the mutator.
12. **A fork, when the track forks — as an internal step of this command, from the track's
  `fork_from` field and nothing else.** §8.3 has the rules; the two that matter here are that
  **`production` has `fork_from = ""` and therefore starts empty, and a production service
  never forks from staging**, and that the source is read from the field rather than from any
  argument. The fork is a step of creation rather than a verb a deployer invokes, precisely so
  that the override and the automatic path cannot be the same call: `weedr service fork` with
  its `--from` override is root-only and is *not* on the `guarden` rule (§5.1), so a poke
  cannot ask for a fork at all, let alone one out of staging into production. An operator
  wanting that does it deliberately, by hand, and it is the `weedr service fork` verb.
13. A re-render of the edge's routes and the dashboard, at the end of the command (§6.9).

Every step is idempotent. A second `ingest` or `add` of a converged service exits `0`, says it
converged, and changes nothing — except the one thing below, which is a mode and not a deploy.

**`weedr service ingest --check` asks that question without acting on the answer.** It runs the
comparison a converged `ingest` runs — the manifest, the project, the app root, the hosts, the
source hash — writes nothing at all, and answers with its exit code: `0` and `converged` when the
ingest would change nothing, `1` and one line naming the service when it would. It takes the same
`--from poke <project>@<sha>`, because the tree being asked about is the poke's, and it is the
**same** comparison rather than a second one: a caller that computed its own hash would be a
second answer to "did this tree change", and the two would disagree the first time either was
edited. `furrow` is that caller, and §6.6 step 0 is what it asks for.

**It widens nothing, and that is why a granted verb may carry it.** The rule `guarden` holds
names the program, so a flag on any verb is reachable through it; this one writes nothing, starts
nothing and reads only what the verb itself already reads, so a `guarden` caller holding `ingest`
gains no authority it did not have by calling `ingest`. The verbs whose authority is the point —
`purge`, `rollback`, `port open`, `firewall open` — are separate verbs, and the policy list inside
the mutator is what refuses them to a `guarden` caller (§6.6).

**The one thing a converged `ingest` or `add` does change is a mode.** The tree's rule is `0700`
to the service user (§2.1), and a host that ran an older guarden carries directories that do not
hold it — the unit directories an older installer made, root-owned with the mutator's umask.
**A converged create REPAIRS them**, and it is the only verb that does: a converged create is
exactly the one that installs nothing, so a repair placed anywhere else would never run on the
deploy it is for.

**What is repaired is the unit directories — the service's own and every instance's — and the
levels above them.** Those are the directories the INSTALLER made, by `mkdir(parents=True)`, and
every other directory in the tree is made and owned by the tree walk, which runs on every create
that is not converged. **The FILES are not repaired**: a unit file's mode is the tree's `0700`
(§2.1), and the install that writes one states it, so there is no second answer for a repair to
impose. A host that ran an older guarden keeps `0640` unit files until the next install rewrites
them, and the directory's `0700` is the boundary either way.

**Whose mode wins is the tree's**, and the spec is silent on a deliberate widening, so it says
so: the `0700` is not a convenience but the isolation boundary that stops one service user
reading another's volumes off the host filesystem, so an operator who widened a directory under
the home has widened that boundary and the repair puts it back. **The repair REPORTS what it
changed**, one line per directory on stdout, so an operator who meant the widening is told rather
than left to fight a correction that repeats on every deploy. A repair is the verb doing what it
says, so the deploy still exits `0`.

**The repair reaches nothing outside the service's own home.** The instance's directory name is
a registry key, and a registry is a root-owned file an operator can edit by hand, so the repair
resolves every path it would touch and refuses any that does not land inside the home. **A LINK
IS NOT FOLLOWED**: the service owns its home and can plant a link in it, and a root-run `chown`
that followed one would be an escalation — so a path that resolves outside the home is left
alone, and the link's target is the target's business.

**The owner of a repaired directory is ONE answer, and the host is asked for it.** The uid is
the one the record holds; the gid is the service user's primary gid, read from the host's own
passwd database, which is the same answer the tree walk and the installer use. A service user
the host no longer has is a **refusal naming the service** (exit `1`), and not a gid invented
from the uid: a gid is a property of the system, and a number nobody assigned is not one.

`weedr service remove <name>` removes a whole service: it reverses all of it, moves each state
and bulk subvolume to `/var/lib/guarden/removed/<service>/<time>/<vol>/` rather than deleting
it, and leaves the repository and the operator's offline copy of credentials alone. Its
`overrides.toml` goes with it, so every port grant and every firewall rule grant it held is
released and the firewall is re-rendered (§7.7). It is
**refused outright on a track with `gated = true`**, and refused while any instance of an
instance track still exists, with the instance names named — remove those first.

There is no flag that overrides the gated refusal. The only way to make it possible is for an
operator to create (touch) the root-owned `/etc/guarden/allow-gated-drop` marker, which is the
point: a refusal that a caller can switch off with an argument is not a refusal, and a sudoers
rule granting this verb cannot tell that argument from any other.

`weedr service remove <name>/<ref>` removes **one instance** of an instance track, and is the
verb the preview cap's eviction and `furrow preview drop` both call. It stops that instance's
units, deletes its directory, releases its `seed`, and releases its publication — and the
firewall is re-rendered (§7.7), so the released publication's accepts go with it — and it
leaves the service and its siblings alone. Refused if the ref names an instance that does not
exist.

**`weedr service purge <name>` is the only path in guarden that destroys data, and it is a
verb of its own rather than a flag.** It deletes the volumes instead of moving them, names every
volume it destroys before it does, requires a terminal to confirm at, and is refused for an
instance: an instance's volumes belong to the service, so purging one would destroy the
service's data. It is refused for a service on a gated track for the same reason `remove` is.
It is not on any sudoers rule, so no unprivileged program can reach it at all, and it exists so
that destruction is a word someone types at a terminal, not a consequence of a cleanup routine
and not something a compromised workflow key can ask for.

---

## 6. Programs

### 6.1 `soil` — the host converger

```
soil <phase> --check  # report drift, change nothing, exit 1 with the word "drift"
soil <phase> --apply  # converge
soil --check  # every phase
soil list  # the phases and what each owns
```

Phases in order: `packages`, `storage`, `sysctl`, `install`, `firewall`, `units`. `soil` is
the only program with two modes and the only other one with a `--check`. It **must not**
create a service user, a service directory, or any identity belonging to a service. There is
no `soil users` phase: the two program users are created by `install`.

**The index refresh is not an item, and it is not a step before the phase either.** The
`packages` phase runs the family's index refresh **once per run, inside the first install that
needs it** — immediately before that install resolves a version against the index — and never
per install, because one refresh serves every install in the run. It is not an item because the
index is not a declared piece of state — no file of guarden's says how fresh it is — so there is
nothing for `--check` to ask it and nothing for it to converge against. **`--check` does not
refresh the index and does not report it as drift**, and `--apply` refreshes it only when an
item it is about to converge actually installs. (
before the phase's items; that paid a refresh for applies that converged nothing about any
package.) Its failures surface from the install that triggered the refresh, classified as the
paragraph below says.

The refresh **exits `1`** when it runs and fails, because a host that cannot reach its own
mirror is the host and not the request (§1.2), and **`2`** when `packages.toml` carries no
`update` argv for the family, because a list nobody filled in is input. A failed refresh stops
that phase's installs and the run reports the packages it could not install; the other phases
still converge and the run still exits `1`.

- `packages` **disables the distribution's own apt timers — `apt-daily`,
  `apt-daily-upgrade` and `dpkg-db-backup` — then** installs the distribution packages, refreshing
  the package index from the family's own `update` argv in
  `packages/packages.toml` once per run, **immediately before the first install that needs it**:
  btrfs-progs, snapper,
  ferm, fail2ban, podman, `dracut` (the conversion machinery's initramfs hook runs under it —
  `dracut-core` on Debian — and a host without it refuses the conversion explicitly), and
  `python3-yaml` and `python3-jinja2`. It also removes the packages the family's
  `absent` row names, one item each: the item holds when the family's own `query` argv says the
  package is not installed, and it converges by running the family's own `remove` argv only when
  the query says it is. The removal argv removes **only the named package** -- no family uses a
  form that also takes dependencies nothing else needs, because that would let a forbidden
  package's removal take a tool the host requires. `--check` reports the item and changes
  nothing; a converged host pays nothing on a second `--apply`. `ufw` is **uninstalled** by
  installation and is **not** in any install list, on any family, for any reason. The host firewall
  is `ferm` and nothing else. It also fetches **pinned artefacts**
  from outside a distribution repository, and each one is an exception to "distribution packages
  only" that is deliberate: a **url** and **two SHA256s** — the artefact's, verified before
  anything is unpacked out of it, and the program's, re-read on every `--check` because the
  artefact is not kept. Today that is `podlet` and the tunnel's `cloudflared`.
  **A vendor repository is never one of these**: its contents move under the pin, so the version
  in force would be the vendor's to decide rather than recorded here. `soil packages --check`
  asserts the version in force.

  **A `conditional` role in `packages/packages.toml` is converged by this phase and by nothing
  else, and only when the operator's own configuration asks for the thing it provides.** The one
  role today is `zram`, which carries `systemd-zram-generator`, and it is conditional because
  §3.1's promise is "absent means absent — no package": a generator in the substrate list would
  make that false on every host the list was copied onto. The drift line names the package *and*
  the reason it is wanted, because on a host without the knob the same package is one nobody
  needs. `tools/render-user-data` renders the substrate and the harness roles only and **not**
  the conditional ones, because a machine being provisioned is not yet a configured host —
  baking the generator into every golden-VM image would make the absence untestable on the one
  machine whose job is to test it. The phase installs one the moment the knob is there, which is
  the same path a real host takes.

  **A `golden` role is not a host's, and no phase converges it.** It is what the LXD golden every
  suite is cut from needs on top of the substrate, and `tests/lxc.sh provision` installs it once,
  at build time, from this same file — so the image the suites ride is declared here rather than
  in a second list inside the runner. The document the image carries installs nothing: a copy of
  the golden is a new instance to cloud-init, and an install left to that document would be paid
  on every cut, holding apt's locks against the suite it was cut for. `tests/t15-golden-list.sh`
  holds the image to the role.

  **The timers are disabled for the same reason `storage` disables the packaged
  snapper cleanup timer, and it is the same overlap by another name**: a packaging
  timer running on its own schedule is another writer of the state this phase converges.
  Waiting for the lock instead is not available, because `apt-get` does not do it — two
  concurrent `apt-get update` runs give one exit `0` and one exit `100` with
  `E: Could not get lock`, both inside five seconds — so a refresh that met a timer
  would fail the run rather than queue behind it. `storage` installs a replacement oneshot
  because it has daily work of its own to schedule; `packages` installs nothing, because
  nothing in guarden installs packages on a schedule. "Disabled" means *not enabled*, for the
  reason and with the same answer `storage` uses: the `.service` names are `static`.
  **`unattended-upgrades.service` is deliberately not disabled** — it installs security
  updates unattended and switching it off is an operator's decision, not this phase's; the
  timer this removes is what triggers it on a schedule. Anything that starts that service
  deliberately can still meet a `packages` run, and the run reports it rather than retrying.
  The disable is this phase's **first item**, and the refresh runs inside the first install
  that needs it — after the disable — so the *first* `packages` run on a host whose timers are
  still armed meets them only in the window before its own first item: the disable is what
  closes that window.
- `storage` verifies btrfs with `@`, `@var` and `@tmp` subvolumes, installs
  `/etc/apt/apt.conf.d/80guarden-snapper` with a `DPkg::Pre-Invoke` that snapshots `root`
  before every package transaction, converges the canonical value set into every snapper
  configuration it can see — a service's configurations, and the host's own `root`,
  and nothing else (§8.1) — creates `root` where it is absent, and installs
  `/var/lib/guarden/soil/`. It creates **no** service volume, and **no configuration for
  `/tmp`**: the layout's third subvolume is the one with no ladder, because `/tmp` is volatile
  data that is not to be snapshotted, and the phase asks `snapper list-configs` for that
  rather than asserting it about itself (§8.1). **A root that is not yet btrfs,
  or that is btrfs without the subvolumes, is converted**: the phase drives a staged offline
  conversion — `--apply` schedules it, a reboot runs it in the initramfs, and the phase is run
  again after each reboot (twice in all: the conversion, then the `@`/`@var`/`@tmp` migration) — and
  while a reboot is outstanding it reports the marker it wrote at
  `/var/lib/guarden/soil/reboot-required` and stays unmet, which is the one drift a `storage`
  run is expected to carry between reboots. **A host already on `@` and `@var` with no `@tmp` is
  finished, not converted again**: the phase creates the missing subvolume at the top level and
  writes its `/tmp` fstab line, which is one subvolume and one line, then asks for the same
  reboot — re-running the `@` migration instead would rsync `/` onto itself. It also **disables the
  distribution's packaged snapper cleanup timer** and installs the replacement that takes the
  `snapshots` lock (§8.5). A snapper configuration belonging to a service is created by the mutator and is
  never recreated here.
- `sysctl` sets `net.ipv4.conf.<ingress-if>.route_localnet=1` on the ingress interface only,
  and `net.ipv6.conf.all.disable_ipv6=1` and `net.ipv6.conf.default.disable_ipv6=1`. It
  sets `net.ipv4.ip_unprivileged_port_start=1024` and owns that key — raising it to the kernel
  default establishes the invariant, and lowering it is the thing that is refused. **It also
  owns `vm.swappiness`, and only on a host whose `guarden.toml` carries a `[zram]` table
  (§3.1).** A zram device is faster than a disk swap, so the kernel's default of 60 would keep
  preferring the disk and leave the device idle — the one thing an operator who asked for it did
  not ask for. The key is in the canonical set rather than beside it and, like every other key
  here, is never from a manifest. It is **absent from the set on a host with no device**, because
  absent means absent down to the last sysctl and a knob nothing on the box needs is a value
  guarden should not be writing. It also **warns, rather than reporting drift**, when the host's
  own routing table carries an on-link route overlapping the pinned `10.0.2.0/24`: the
  alias is a constant and there is nothing about it for `--check` to compare, and the one host
  state that can collide with the pin is a route into the reserved range. The remedy is named in
  the warning — change the range in the one place it is written, `[network] pasta_options`.
  - `firewall` installs `guarden-firewall.service`, writes `00-ssh.conf` — the SSH accept rule,
  root:root 0600, seed-once, its own `guarden-ssh` chain with the accept as the first rule, and
  the INPUT jump as the first rule after conntrack and lo — writes `10-framework.conf`, writes
  `30-admin.conf` (optional), writes `20-ingress-nat.conf` from the enabled modules' declared
  ingress, converges this host's iptables variant, and enables and starts
  `guarden-firewall.service`. It owns the framework, the SSH accept, the admin drop-in and the
  edge's forwarding; the mutator owns `50-services.conf` and the per-service
  `services/<name>.conf` files: any service's own forwarding, the per-service accepts and any
  service's own granted firewall rules (§7.6, §7.7). The files are disjoint and each is written
  by exactly one program. **`soil install --apply` converges these same firewall items after its
  own install items**, so templates are installed before the unit is rendered and a host that has
  run `soil install --apply` has the unit enabled and running with the default rules;
  `soil firewall --check` and `soil firewall --apply` remain the standalone, idempotent phase.
  On a fresh bootstrap where the substrate packages are not installed yet, the install phase
  leaves firewall convergence to the `firewall` phase after `packages`.

  **`soil firewall --apply` refuses (exit 1, installs nothing) unless all of:** `00-ssh.conf` exists,
  is 0600 root:root, its accept is the first rule in `guarden-ssh`, and the INPUT jump to
  `guarden-ssh` is the first rule after conntrack and lo. This is the structural guarantee that
  replaces the dead-man timer: SSH access is guaranteed by the filesystem and rule order, not by a
  timer that opens the firewall.
- `install` copies guarden's programs, templates and units into `/usr/lib/guarden` root-owned,
  creates the `guarden` and `hose` users **and the `guarden` group** — which is load-bearing,
  because the registry, every `overrides.toml` and all of `/etc/guarden` are `root:guarden` and
  the unprivileged programs must read them — records `host.admin_user` from the invoking user if
  it is empty, **derives `ingress.alias` from the `-g` value in `[network] pasta_options` and
  writes it** , and installs the credential materialiser. It creates no group beyond
  `guarden`: the `edge` group belongs to `weedr module add gate-traefik`. It installs no service, so a
  fresh host has no ingress and no dashboard until a module is added, and it refuses to start the
  edge if `ingress.alias` is still empty. It **also converges the firewall phase after its own
  items** (when the substrate packages are present), installing and starting
  `guarden-firewall.service` with rendered default rules. It is the only phase that writes outside
  the host's own storage.

  **There is no alias probe, and `ingress.alias` is not a measurement.** An earlier revision of
  this section ran a throwaway rootless container and recorded four facts from it, and that
  mechanism could never run: `soil install` is root and runs before any service user exists, and
  podman 5.7 refuses `--network pasta:` as root — "pasta networking is only supported for
  rootless mode or when inside a nested userns" — while the image the probe needed,
  `localhost/guarden-probe`, is external to this repository and was never built. The four facts
  were established once, on a real machine, and are the pinned constant's basis : the
  container's default route is `via 10.0.2.2` on any host and network; a connection to
  `10.0.2.2` arrives at the host's `127.0.0.1` with the container-running uid as the socket
  owner; DNS and egress are unaffected; and nothing leaks to the host's route table.
  `ingress.alias` is a constant now and cannot drift, and the one host state that can collide
  with it — an on-link route overlapping the reserved `10.0.2.0/24` — is a warning in `sysctl
  --check` above, not a drift item here.
- `units` converges the system units of the unprivileged programs.

### 6.2 `weedr` — the privileged mutator

```
weedr service ingest <name[/ref]> --from poke <project>@<sha> [--check]
weedr service add <name[/ref]> --from <service>
weedr service remove <name[/ref]>
weedr service purge <name>  # the only destructive verb; not on any sudoers rule
weedr service gate <name>  # evaluate the credential gate; change nothing else.
  # No [/ref]: the verdict is per SERVICE, because
  # every instance shares the service's secret store
weedr service start|stop|restart <name[/ref]>  # start re-evaluates the gate
weedr service list [--json]
weedr service status <name[/ref]> [--json]  # not implemented yet (exits 1)
weedr service snapshot <name> [--all]
weedr service immutable <snapshot-id> <reason>  # the chattr +i escalation; sets the
  # flag AND records it, so the two cannot disagree
weedr service mutable <snapshot-id>  # clears the flag; the record goes with it
weedr service fork <target[/ref]> [--from <service[@<timestamp>]]  # the override; root only
weedr service rollback <name[/ref]> --to <timestamp>  # not on any sudoers rule
weedr service build <name>  # podman build, as the service user, from its own
  # home. It takes no --from: a build has exactly one
  # tree it is ever allowed to build, and it is the
  # service's

weedr secret set <name> <KEY>
weedr secret list <name> [--json]

weedr port list [--json]
weedr port open <name> <public-port>  # must match a ports: entry in the manifest
weedr port close <name> <public-port>

weedr tcp list [--json]
weedr tcp open <name> <label> <entrypoint>  # claim an edge TCP slot for a protocol: tcp route
weedr tcp close <name> <label>

weedr firewall list [--json]  # every rule, installed or pending, and which services
  # asked for it; deduplicated, so a rule two services
  # asked for appears once with both names
weedr firewall open <name> <rule-name>  # install one requested firewall rule; must match a
  # firewall: entry in the manifest
weedr firewall close <name> <rule-name>  # withdraw it; another service still asking for the same
  # rule keeps it in force

A `ports:` entry carries `container:` and `port:`, and **that `port:` is both the container's own
port and the public port requested for it** — one number, two meanings, because a grant is a
translation from the public port to the container's port and a peer-to-peer service exposes them
the same. So `ports: [{ container: web, port: 8080 }]` asks for public port 8080 to reach
container `web`, and `weedr port open <name> 8080` matches that entry by the number. The rule was
undefined and could not be: the manifest stopped naming a public port when `ports:` gained a
container key, and the verb's argument was left matching nothing. The registry's
`[ports] requested` carries the same numbers, not `"8080/tcp"` strings, so the grant resolves
against one shape.

weedr pin sync  # the privileged bridge into snapper 

weedr clone snapshot <service>:<volume>@<number> --as <name>  # a throwaway container cut from
  # a snapshot. It is NOT a service: no unit,
  # no publication, no registry entry and no
  # track, and it runs in the SOURCE service's
  # own podman store as that service's user
weedr clone dump <service> --db <database> --out <file> [--from <service>:<container>]
  # a plain SQL dump. Without `--from` it is the
  # service's own database container; the file is
  # written into the TARGET's bulk volume
weedr clone transform <service> --from <file> --out <file>  # the service's `scrub:` rule, and
  # what it removed
weedr clone load <service> --db <database> --from <file>  # a dump into a database that must
  # already exist
weedr clone remove <service> --as <name>  # the container and the clone's subvolume

weedr share issue <name[/ref]> <email> --until <duration>  # record a time-bounded grant to a
  # tunnel route. --until is required and there is no
  # spelling of "never"; a value above [share] max is
  # refused. A route whose destination is `edge` is exit 2
  # naming the route and its destination. Not on any
  # sudoers rule.
weedr share revoke <id>  # end one issuance immediately
weedr share list [--json]  # live, expired and revoked, with their deadlines
weedr share reconcile  # recompute the vendor's Access policies from the record

weedr expose set <name> <loopback|tunnel|public>  # record the service's exposure for its
  # environment (§3.4 `[exposure]`). `public` is refused off a
  # gated track, `tunnel` without the cloudflared module, and
  # anything else lists the three — each exit 2, one line, before
  # any record is written. Not on any sudoers rule.
  # `tunnel` on a service carrying the default edge login
  # ALSO prints one line naming what protects the route and
  # what does not: the tunnel is a different
  # terminator and carries no middleware at all.
weedr expose unset <name>  # return the service to its default exposure; already at
  # the default is exit 0 and changes nothing
weedr expose list [--json]  # every service's recorded exposure and what it resolves to

weedr basicauth off <name>  # the operator's per-service opt-out: this service's edge
  # routers carry NO basic-auth middleware. The credential is NOT
  # destroyed — the blob and the htpasswd entry stay — and the
  # setting takes effect at the edge's next `roots sync`, which
  # this act performs itself. A service that was never minted one
  # (grandfathered, or with no routes) is already in that state:
  # exit 0, and it says so. Not on any sudoers rule.
weedr basicauth on <name>  # the middleware back; the same login is re-attached
weedr basicauth list [--json]  # every service's basic-auth posture

weedr module list [--json]
weedr module add <name>
weedr module remove <name>

weedr hosts sync  # root-only: validate the canonical tunnel hosts list and converge the
  # single fenced /etc/hosts block; not on any sudoers rule

weedr project list [--json]
weedr project add <name> --repository <url> [--environments <mapping>]
weedr project remove <name>
weedr project keys <name> [--json]
weedr project grant <name> <pubkey>
  **It also converges the zram device, when the operator's `guarden.toml` carries a `[zram]`
  table, and builds no zram item at all when it does not** (§3.1). "No item" is the mechanism,
  not a conditional scattered through the phase: the device's configuration, its marker, and the
  predicate that asks the kernel whether it holds are three items appended by one call, so a host
  with no knob gets none of them and `--check` has nothing to say about zram. When the knob is
  present, `--apply` swaps any existing device off, reloads the manager so the generator runs and
  turns the configuration into `dev-zram0.swap`, and starts it — and it does so **without
  depending on what the device was**, because neither `disksize` nor `comp_algorithm` can be
  written to an initialised device, so a changed percentage converges only if one is torn
  down first. When the knob has been *removed* and the marker is present, one item converges the
  other direction: the device is swapped off, reset, hot-removed and both files deleted, which
  is the property `sysctl` has and a create-only converge never can. The marker is what makes
  that possible — nothing else on the box says which of two zram devices guarden made.

weedr project revoke <name> <pubkey>
```

There is no `weedr redeploy`: deploying is `furrow deploy`, and a mutator that also deploys is
two programs wearing one name. `remove` has the alias `rm`; nothing else does.

**`weedr clone` is the snapshot-clone chain, and it is a group because the chain crosses
services**. A `service` verb acts on a service; these act on a snapshot id, on a
database inside a service, and on a file in a service's bulk volume, and the four steps belong to
different services: the snapshot is the source's, the dump lands in the target's bulk volume, the
scrub rule is the target's manifest, and the load happens in the target. A service that does not
provide the `db` kind is refused. The chain is postgres's, and `ENGINE` names it in `clone` as it
does in `edges`.

**The tmp container is not a service and has no lifecycle guarden owns.** It has no unit, no
publication and no registry entry, and `weedr clone remove` is what ends it. A subvolume under
`services/<name>/clones/` is guarden's by construction; nothing else is deleted.

**The dump is written into the target's bulk volume and never into `/tmp`.** The operator's own
step was "staging pg (bulk volume)": a bulk volume is never snapshotted, so a dump in it enters
no snapshot and no fork. `--out` and `--from` are names inside that volume, and an absolute name
or one carrying `..` is refused.

**The load restores into a database that already exists and refuses one that does not.** The role
and the database are the edge's to create (`edges.provision`), and a load that created them would
make the dump's password the role's password. Re-provisioning an edge's credential after a
provider's data was recreated is a separate defect and not a verb here.

**A clone is root's and is on no sudoers rule.** It reads production data and a load writes it,
so neither is reachable from a poke.

`weedr service list` is the status command: name, track, uid, publications with their
allocated ports, granted public ports with anything pending marked `pending`, volumes with
their snapshot counts and effective retention, the deployed sha, the snapper configuration
names, and the instances for an instance track. It also reports the effective firewall state and
one host invariant guarden cannot enforce and one it can. Either puts the box outside this
design, and both are checked by `soil sysctl --check` and reported here:

- **IPv6 has been re-enabled.** Every rendered rule is IPv4 and the design has no IPv6 story.
  guarden disables it and an operator can undo that; all guarden can do is notice.
- **`net.ipv4.ip_unprivileged_port_start` is not `1024`.** The check is against the **value
  `1024`**, not against "the distribution's default", and that is a correction: a distribution
  or a base image that ships `0` — a common setting in container images and in anything
  tuned for convenience — would satisfy "the distribution's default" while every unprivileged
  process on the box could bind a privileged port. The predicate has to be the invariant, not
  the baseline.

  `soil sysctl` therefore **sets it to `1024`** and owns that key.
  guarden "must not set" it, on the reasoning that the setting is an operator's. That
  reasoning conflated two different acts: *lowering* the threshold grants every unprivileged
  uid the right to bind any privileged port, and is refused; *raising* it to the kernel default
  is a tightening that establishes §1.4 as a fact rather than a convention, and is exactly what
  guarden should do. The result is that "nothing unprivileged on the host binds below 1024" is
  a value guarden converges, like the snapshot retention values in §8.1, and `--check` reports
  drift against it.

`weedr secret set` writes nothing readable: it prompts with the terminal echo off and encrypts
into `/etc/guarden/creds/<name>/<KEY>.cred` mode `0600`, then asks the credential materialiser
to run. Which key that encryption uses is stated once, here, and nowhere else may imply
otherwise: `systemd-creds --with-key=host` against the host key at
`/var/lib/systemd/credential.secret`, which is the one mode. The `auto` setting is **not** used
precisely because its meaning varies with the hardware — it prefers a TPM2 key when it finds
one, so a box with a TPM would silently encrypt with a different key than the runbook describes.
`weedr secret list` prints key names and whether each is set, never a value.

**A credential may have an output besides its blob, and the verb writes every half of it.**
The basic-auth login is the one that exists today: the edge's `basicAuth` middleware reads the
htpasswd **file** the mutator wrote (`usersFile: /etc/guarden/basicauth/<service>.htpasswd`) and
never the podman secret, so the blob and the entry are two halves of one credential and the
entry is the half in front of the edge. A `weedr secret set` on that key therefore re-derives the
entry from the same value it encrypts into the blob, in the same act: **the halves are written
together or not at all.** The module that owns an output answers for itself — the credential
module knows only that a key may have an owner — and a key no owner claims is untouched, so the
verb behaves exactly as before for every ordinary credential.

A rotation that cannot write the output **is a failure, and it leaves the credential as it was.**
The blob is written first and the derived half second, so a refused write undoes the blob rather
than leaving one half advanced and the other behind, and the diagnostic names the service. The
operator is left holding the credential they had; the value they typed never reached the host.
**Nothing rotates on its own.** There is no expiry, no schedule and no policy that changes a
credential's value — the only rotation is the manual act an operator performs, and what this
paragraph says is that the act is consistent.

`weedr port open` takes a public port that the manifest must already have requested, and
refuses anything else with exit `2` naming the request it would have to be — an admin cannot
open a port the repository never asked for, because a grant with no manifest request has no
container to translate to (§4) and rendering it would be inventing a destination. It creates
the service's `overrides.toml` if absent, adds the public port,
renders the firewall set whole, prints the diff against what is installed, and installs it —
all under the `firewall` lock. A public port another service already forwards is refused with
exit `1` and the holder named.

**A public port no manifest requested may not be granted at all**, and this reverses the older
rule. A grant is a translation to a publication, a publication is allocated per container, and
a request naming only a public port names no container — so the grant had no destination and
the renderer had nothing to render. An operator who wants a port open is editing the
repository's `ports:` list, which is the request, and then running this. That is the same
direction of travel as every other grant in the system: the manifest asks, the admin decides,
and neither can do the other's job.

`weedr firewall open` is the same shape of act for the same reason, and §7.7 is its contract: it
installs a rule the manifest asked for by name, renders the firewall set whole, prints the
diff and installs, all under the `firewall` lock, and refuses with exit `2` anything the
manifest did not ask for. Two services asking for one rule is not a conflict — deduplication is
a property of the set (§7.7) — so there is no holder to name and no exit `1` case here. What
`weedr firewall list` reports, and its field set, is in §1.2 and §7.7.

There is no prune verb, by decision. Container and image reclamation is podman's own storage
management, run as the service user (`podman system prune`), and putting a destructive verb
behind the mutator would be a second way to delete something without the confirmation the
mutator asks for everywhere else.

`weedr pin sync` is the mark reconciler: root, under the `snapshots` lock, computing the
desired snapper marks from the pin files and the registries (§8.5). `stakes` owns the files and
the queries and runs unprivileged; the noun appears in both because it is one concept with two
sides, and these are the only two verbs on it.

`weedr project grant` appends to `/etc/ssh/authorized_keys.d/hose` a line of the form
`command="/usr/lib/guarden/bin/hose --project <name>",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty <type> <key>`, refusing a key that is not ed25519 and refusing a project that does not exist. `revoke` removes that project's lines and nothing else.

The forced command carries the project and the verb's own argument list does not, so a client
cannot name a different project even by asking (§6.7). `hose` **refuses an invocation carrying
`--project` at all** with exit `2`, because sshd appends the client's own command and a
client-supplied `--project` would be the last occurrence and therefore the one that won. The
forced command is the only source of the project name at runtime.

`weedr ssh` exposes one container over SSH under a declared scope, and nothing else. A service's
manifest carries `ssh:` entries (`container`, `user`, `key`, `scope` where scope is `tui` or `exec`);
each scope is a distinct grant with a distinct user. `weedr ssh enable --name <service>` writes a
root-owned helper at `/usr/local/sbin/guarden-ssh-<grant>-dispatch` with the service, container and
scope hardcoded into it, an `authorized_keys.d/<user>` file and `sshd_config.d/50-guarden-ssh.conf`
with `PermitUserEnvironment no` as a global directive (sshd refuses it inside a `Match` block)
followed by a `Match User <user>` block that disables password, keyboard, forwarding, agent, X11,
PermitOpen, PermitListen, tunnel and AcceptEnv. `weedr ssh authorize` appends a validated public key
to that user's file under a forced command pointing at the helper: `restrict,pty,command="..."` for
`tui` (no client argv), and `restrict,command="..."` carrying only `$SSH_ORIGINAL_COMMAND` for
`exec` (a single command run as the container's `hermes` user, no pty). `revoke` removes it.
`disable` removes the match block. `list` reports the exposures and authorized keys by scope.
`weedr service reprobe <name>` invalidates the probed image owner and re-probes/re-renders.

The request/grant model: a manifest *requests* an exposure (service+container+user),
and an admin *grants* it by enabling it and authorizing keys; a deploy or poke
can never mint, extend or revoke access, and every `weedr ssh` verb and
`weedr service reprobe` is root-only. An SSH login account name is refused when
it is reserved (`root`, `guarden`, `hose`) or is the service's own user; a
pre-existing system-uid account is not refused on that basis (guarden's own SSH
login accounts are created as system accounts).

`weedr module add <name>` appends the module's name to `[modules] enabled` in `guarden.toml`
and rewrites nothing else in the file, under the `modules` lock and through the §3.5 protocol.
It then, for the module's declared services, does everything a service needs: creates the
service from the module's own unit source, installs the units, creates any group the module owns
(`gate-traefik` owns `edge` and adds the edge's service user to it), and converges the edge's forwarding
by invoking `soil firewall --apply`.

**The mutator does not write `20-ingress-nat.conf`; it calls the program that does.** An
earlier revision had the mutator re-render the file itself, which put a second writer on a
file the layout table says has exactly one, and did it with no `firewall` lock — the precise
stale-render failure the lock exists to prevent. Calling `soil` is not a violation of the
renderer's separation either: the rule that the mutator never runs a program **over
repository input**, and `soil firewall` reads `guarden.toml` and the module directory, both
root-owned. The two steps that touch the module list and the ingress therefore do not nest: the
`modules` lock is released before the `firewall` lock is taken, and `soil firewall` re-reads
`guarden.toml` under that lock rather than trusting what `weedr module add` saw.

**A module grants no port, no firewall rule and no mount.** `module.toml` (§3.6) declares
`name`, `requires`,
`[[services]]` with `service`/`ingress`/`api`, and `[[switches]]` with `program` — there is no
port key, no rule key and no mount key, and a module
"grants the ports and mounts the module declares", which named two things the schema does not
have. A module ships services, and a service's ports and firewall rules come from its manifest
and an admin's `overrides.toml` like any other service's (§7.7). The
`ingress` a module declares is the module's **own** contribution
to the forwarded set, which is configuration rather than a grant, and it is the one ingress list
the design has: `[ingress] forwarded` in `guarden.toml` is validated but not currently consumed — the edge's forwarded ports come from the module's `[[services]]` ingress declaration.

`weedr module remove <name>` is the inverse, and its steps are stated because a half-removed
module is the failure this verb exists to prevent. In order, under the `modules` lock and the
`firewall` lock:

1. Refuse if any service the module installed is not the module's own — refused with exit `1`
  naming it. A module never removes a service it did not create.

  **This is the one caller exempt from the gated-drop refusal.** `weedr module add gate-traefik` installs
  `traefik-production` on a `gated = true` track, and `weedr service remove` is refused outright
  there, so removing the module that installed it would otherwise be impossible. The exemption is
  narrow and is not a flag: the module removes exactly the services in its own `[[services]]`
  list, it is a root action, and removal moves volumes aside rather than deleting them
  (§5.3). `weedr service purge` — the destructive verb — is not reachable from it, and the
  operator is told on stdout which gated services were removed, because a module removal is not
  something they did.
2. For each of the module's services, `weedr service remove` them. Volumes are **moved aside**,
  never deleted, so a module removal is reversible with `weedr service add`; nothing here
  destroys data, and `weedr service purge` is not reachable from a module removal.
3. Remove the module's name from `[modules] enabled` in `guarden.toml`, through the protocol.
4. Call `soil firewall --apply`, which re-renders `20-ingress-nat.conf` from the **remaining**
  enabled modules' declared ingress and installs it, so the ports this module declared stop
  being forwarded. The mutator does not write that file, because `soil` is its only writer.
  Without this step a removed module's ingress rules would outlive it, since the module removal
  is what changed the input and nothing else would notice.
5. Re-render the edge's routes and the dashboard from the remaining services (§6.9).
6. Remove the group the module owns **only** if no remaining service is in it, and report the
  group removal on stdout. A group in use is a `warning:` line and exit `0`, not a failure.
7. **`[[switches]]` is declarative metadata, and its only run-time effect is a warning.** It records the
  shared programs a module relies on; it switches nothing on and nothing off. The programs a
  module may name ship with guarden and are always available, because they are shared rather than owned by a
  module: `roots` renders routes for ordinary project services as well as for modules, and
  `weedr` invokes it directly, so there is no per-module on/off state to change. The count is by
  module name because two modules may rely on the same program — `gate-traefik` and
  `auth-authelia` both rely on `roots` — and removing one must not suggest the other's program
  went away. After step 6, for each program this module declared, if **another enabled module's
  `[[switches]]` names it**, report that with a `warning:` naming each module that still relies on
  it, and otherwise say nothing. There is no removal branch: nothing is removed and no program is
  ever switched off. `installed_by` remains the record of which module created a service, read by
  step 1.

A module that declares no services still converges the ingress and the route set, so removing
it is never a no-op.

### 6.3 `loom` — the renderer

```
loom render <source-dir> --service <name> --out <unit-dir> [--instance <escaped-ref>]
loom check <source-dir>
```

`loom check` renders leniently: it has no registry and therefore no edge variables, so an
undefined name is treated as empty. It proves the template parses and the file exists. `loom
render` renders strictly: it is the verb that proves the template renders against the host.

Unprivileged and pure: the same manifest, the same registry, the same overrides and the same
configuration always produce the same bytes. It reads the manifest, the registry, the
referenced overrides and the environment table, and writes quadlet units — each with the
`Volume=` line of every declared volume, `state` and `bulk` alike, since a container must be
able to mount either — an environment file, the host entries, the credential requests, and the
rendered slices that the mutator installs into `/var/lib/guarden/shared/<name>/` for `roots` and
`twig`.

**A declared volume is mounted by its own path, and there is no `.volume` unit.** The mutator
makes the subvolume before the unit is installed, so the `Volume=` line names the path the
mutator made and the container binds it directly; a `.volume` unit would be a second thing
saying the same fact, and the one that could go stale. A `state` volume's path is its payload
directory, `state/<vol>/data/`; a `bulk` volume's is the subvolume itself.
podlet's `<name>.volume` spelling is its name for a Compose volume, so the renderer strips the
suffix and matches what remains to a declared volume, while a `Mount=` source ending in
`.volume` — `.image` and `.network` likewise — is refused, because quadlet resolves such a name
to a podman object rather than a host path.

`loom` **must** refuse rather than guess, with the code §1.2 gives each case.

**`loom check` has no service, so it allows the service tree as a whole; `loom render`
narrows to one service's own.** A bind mount into another service's home is refused by
`render`, which knows the service name, while `check` — which renders for the whole tree —
allows the service tree itself, because that tree is a constant of the host layout rather
than a host answer. The bind mount this feature exists to make checkable lives under the
service's own home, so allowing the tree is what lets `check` prove the template parses.

**The renderer owns the network backend, and there is one backend per pod.** The pod's own unit
carries `Network=pasta:` followed by the `[network] pasta_options` from `guarden.toml`, verbatim
and in order, joined with commas — podman's documented separator: podman cuts the value at the
first colon and splits the remainder on commas — and every container unit of the app carries
`Pod=<pod>.pod` and no `Network=` line at all, because podman refuses the two together and the
namespace the containers share is the pod's (§7.1). The renderer
**replaces** any `Network=`, `Pod=`, `PodmanArgs=`-adjacent network option or
`network_mode` the unit source asked for rather than passing it through — the same treatment
`PublishPort` gets, and for the same reason: a Compose `network_mode: host` that survived
rendering would give a repository the host's whole network namespace, a `Pod=` that survived
would put a container in a namespace the repository chose, and a pasta option list
that survived would let a repository remove the host mapping the connectivity model rests on.
A unit source naming a backend other than `pasta` is refused with the key named, and so is a
`.pod` unit file in a repository's `.guarden/quadlet/`: the pod's name and its membership come
from the manifest and the source's own containers, so a repository that could ship the unit
could name a namespace and choose who is in it.

**A `networks:` declaration is pod membership, and it is checked rather than refused.** The
renderer replaces a backend and a published port because it can regenerate each from host state;
there is nothing to regenerate for a network, and there is no network to name: the one namespace
a container can be in is its own app's pod (§7.1). So the document-level `networks:` table is
accepted when its only key is the pod's name and it states no options, and a service's `networks:`
list is accepted when it names the pod — one entry, and the map form's value empty. Every other
name is refused by name with exit `2` on the repository's own declaration, before the converter is
driven — a service naming a network it did not declare would otherwise reach the converter and
come back as the converter's exit `1` for what is a rejected input (§1.2) — and so is an entry
that states options: `driver:`, `ipam:`, `external:`, `internal:`, `attachable:` and `labels:` each
describe a network, and there is none. The diagnostic names the pod, because a name that cannot be
granted must not silently do nothing.

**The renderer owns the published-port set completely, and the pod publishes it.** It strips every
`PublishPort` line found in the unit source, from Compose or from hand-written quadlet, and
regenerates the whole set from the grants and the allocations. Without this the grant model is
advisory, because a Compose `ports:` entry becomes a `PublishPort=` line verbatim. In a pod the
set is written into the pod's `[Pod]` table rather than into each member unit — podman binds a
pod's ports on the pod, so a member container carries none of its own — and nothing on the host's
side of that line changes: one publication per container, on `127.0.0.1`, with the same accept set
(§7.4).

The renderer refuses, with the directive named: `PodmanArgs=`, `--privileged`, `cap_add`,
`cap_drop`, `devices`, `network_mode: host`, `pid: host`, `userns_mode`,
`network_mode: container:`, `network_mode: service:`, and any host-path bind outside the
service's own volumes, `/etc/guarden`, and the paths the admin listed in `mounts.allow`.
`network_mode: service:` joins the list because a shared network namespace is what a pod is and
the pod is the renderer's: a repository that could name another container's namespace could put
its own container beside a service it does not own.

**The root-side render/install path converges a module's own host-path allows, and only a
module's.** `units.render_units` detects the root-owned shipped module source under
`/usr/lib/guarden/modules/<module>/<service>`, adds the host paths its unit files name to the
service's `[mounts] allow` under the `overrides` lock, and then invokes `loom`. This happens for
every caller that renders module units — `weedr module add`, an edge unit re-render, and a
module service's `weedr service reprobe`/start — not only module add, so an upgraded module's
new bind path heals an existing host on the next render without re-adding the module. A source
that is not a shipped module tree receives no such grant and is still refused by
`check_mount_paths`. For a service a module installed, `service._unit_source` renders from that
shipped module tree before the service-home copy, so an upgrade's new units reach the existing
service instead of rendering a stale copy. A matching keep-id drop-in alone does not suppress
that render: the start/reprobe path also renders when the shipped module source's wanted
container set, source fingerprint, or declared host-path allows differ from what is installed,
while the drop-in remains the pin-only condition for ordinary services.

The service tree is the one place `check` and `render` disagree, because `check` has no
service context and `render` does:

- `check` allows the service tree as a whole (no service context available)
- `render` narrows to one service's own home
- A config_files entry's bind mount lives under the service's own home — the mount that feature exists to make checkable
- `check` allows what the host layout fixes (`/var/lib/guarden/services/`)
- `render`, which knows the name, refuses a mount into another service's home

**A resource cap or a weight is refused in this vocabulary too, and §4 is the one statement of
the rule** (ticket 350). A repository that ships units rather than a `compose.yaml` writes
`[Container] Memory=`, `PidsLimit=` or `Ulimit=`, or `[Service] MemoryMax=`, `CPUQuota=`,
`TasksMax=`, `LimitNOFILE=` and their neighbours from `systemd.resource-control(5)` and
`systemd.exec(5)`; none of those is a key the renderer owns, so each reached the generated unit
verbatim and really capped the container. Each is refused by name on the repository's own unit
source, with exit `2`, before the unit is generated — and the list is measured against the
machine's own man pages and parser rather than remembered, because a name that is not a
per-unit setting refuses nothing while reading like a refusal. `[Service] CPUWeight=` and
`IOWeight=` are not refused: `_service_keys` overwrites both with the track's weight, so a
source's value never reaches the unit, and a key is refused where it would otherwise arrive.
**The admin's drop-in is not part of this refusal** — it is merged into the unit after the
source's refusals have run, and it is the only way an operator grants a cap.

**The user-namespace directive is refused as repository input, and it is guarden's own line
to write.** The refusal covers it in both vocabularies and in both of quadlet's spellings —
`userns_mode` above, `Userns=` and `UserNS=` for a hand-written quadlet file — and no
manifest, unit source or converter output ever reaches a generated unit carrying one. What
may carry one is the render itself: `UserNS=keep-id:uid=…,gid=…`,
emitted at the service's first start for **each unit, from the image that unit names** — every
distinct image the installed units carry is probed once, the user `podman image inspect`
reports for it resolved (a name, and a bare number's group) against that image's own
`/etc/passwd` and `/etc/group` — and recorded in the registry as `owner_uid` and `owner_gid`,
with a per-unit table beside them when the units name more than one image, so a service whose
units name two images renders two lines and no unit is pinned to an image it does not name: a
pin read from another image maps a uid that container never runs as, and that container's own
uid then lands in the subuid band. An image whose user is root — no `USER` at all, `USER 0` or `USER root`,
which are one declaration and take one path — is answered from the handoff its entrypoint
names, the `gosu` or `su-exec` user the entrypoint would switch to, never a passwd row chosen
by itself — and records root, and renders no line, when neither yields a user: the default map
already moves container root onto the service identity, and a line
carrying only the pinned pair would stop an entrypoint that drops privileges rather than
fix its owner. A unit source that sets `User=` on a service whose line is rendered is
refused with the key named, because an explicit `--user` beats the pin and would run the
container outside the mapping the line exists to create. That record is the line's only
source: a later start reads it instead of probing again, a record edited by hand renders
through instead of being probed over, and no file's ownership is ever changed to agree with
a container.

**A rebuild takes the record's answer away, so the next start probes again.** The record
names the image the pair was read from, and `weedr service build` re-tags that reference,
so the reference is not an anchor for the answer: after a successful build the record's
answer for the rebuilt reference is cleared — the scalar pair and its `owner_image` whole,
a per-unit entry only for the image it names — under the registry lock. The next start
therefore finds no answer and probes the image again, and the line is rendered from the new
answer. Before this, a rebuilt Containerfile that changed `USER` kept the old pin: the
container ran the new image user, the line mapped the old pair, and those writes landed in
the subuid band.

**The invalidation is one-sided: it clears the RECORD, not the installed pin.** The
drop-in guarden owns keeps the line it was written with until something re-writes it, and
the thing that re-writes it is `weedr service start` — the start path re-renders whenever
that file does not hold exactly what the record renders for the unit. A unit started by
anything else — a systemd `Restart=`, an operator's own `systemctl --user start` — comes up
under the OLD pin with the NEW image, which is the failure the invalidation exists to stop,
and nothing says so: the record holds no answer, so nothing contradicts the pin. The
operator's `weedr service start` is the supported way to start a service, and it re-renders
first; the gap is between a rebuild and a start through any other door.

**In a pod the pin is the pod's, and there is one pin per pod.** `UserNS=` describes a namespace,
a container in a pod cannot state one of its own (§7.1), and so the line is rendered on the pod's
unit rather than on each container's: the per-unit table collapses to one pair per pod, and
a member container carries no `UserNS=` line at all. **A service whose containers' images resolve
to different `(uid, gid)` pairs is refused**, naming both images and both pairs — one pin cannot
serve two users, the second container's uid would land in the subuid band, and its `0700` volume
would not be its own. That is the per-image table's old job and it is refused rather than absorbed,
because neither of the two answers it would otherwise give is true. A service with one container,
or with several whose images agree, is unaffected. An instance's pod is named for the entry, as
its units are (§5.2), so its pin is its own.

**The line is a DROP-IN, and the base unit carries no `UserNS=` line at all.** Three files,
three writers, and no file with two of them:

| file | who writes it | what it carries |
|---|---|---|
| the pod's base unit, in the service's own quadlet directory | the renderer, on every install | **no `UserNS=` line at all** — the pin is not in it |
| `/etc/containers/systemd/users/<uid>/<pod>.pod.d/50-guarden-keepid.conf` | the mutator, and nobody else | the `UserNS=keep-id:uid=…,gid=…` line |
| `/etc/containers/systemd/users/<uid>/<pod>.pod.d/90-admin.conf` | **the admin, and nobody else** | whatever the admin wants; a `UserNS=` line in it **overrides** guarden's pin |

**There is no fourth file, and no staging copy of the third**. The admin's
configuration reaches a unit by exactly one path — this directory — and the renderer reads
it there: `render._dropins` merges every `*.conf` in the unit's drop-in directory into the
unit before generation, so an operator's `[Service] MemoryMax=` lands in the rendered unit.
A copy of the admin's file staged elsewhere would give that configuration two ways to reach
a unit, two files that could disagree, and two answers to "which one is the record" — and
none of it buys anything the generator does not already do.

The reasons are measured, and they are the whole of the design. **The base unit carries no
line** because a base unit that carried it would carry it twice over once the generator
merged the drop-in in — the render's own merge and the generator's merge are two different
merges, and a key with two of them has two writers. **The pin is in a drop-in** because the
drop-in directory is searched after the home's own, so a regeneration of the unit cannot
disturb the pin — and because quadlet merges drop-ins **in alphabetical order by filename**,
not by mtime and not by directory of origin, so the alphabetically LAST file's value of a
scalar key is the one in force. **The admin's file is the admin's**: guarden writes exactly
one file in that directory, never writes `90-admin.conf`, and never deletes it — not on a
re-render, and not on a removal of the service, which takes guarden's own file and leaves the
admin's where it is.

**The admin's slot is power, and it is documented as power.** A `UserNS=` line in
`90-admin.conf` **overrides the pin guarden probed and recorded**: the container then runs
under the admin's mapping and not the one the image's own user asked for, and the registry
still records guarden's pair — the admin's file is not the record and does not become one. It
also **bypasses the refusal of a repository's own `Userns=`** — that refusal is about
repository input, and this is the admin's own file, root-owned and outside any repository's
reach. And **a change to it takes effect only after a daemon-reload**: a drop-in is read by
the generator, and the generator runs at reload, so a file edited while the unit is running
changes nothing until the user manager is reloaded and the unit is restarted.

**The instance's drop-in is named for the entry, not for the unit.** An instance's units are
given an entry in the service's own quadlet directory named `<unit>-<escaped-ref>` (§5.2), and its
pod an entry named `<pod>-<escaped-ref>.pod`, and the generator reads those names — so the
instance's keep-id drop-in is
`<pod>-<escaped-ref>.pod.d/50-guarden-keepid.conf`, beside the service's own
`<pod>.pod.d/`. **An instance OWNS its drop-in directory; it does not share the
service's.** Two instances of one service have two pins, neither lands in the other's, and
an instance that is removed takes its own directory with it — the admin's own file in it is
left alone, by the same rule the service's removal follows.


**A `firewall:` entry is validated here and installed nowhere.** The renderer checks the closed
shape of §4 and refuses the same malformed input it refuses everywhere else, and it writes the
entry into the registry as a *request* for the mutator to read — it renders no firewall rule,
because a renderer that emitted rules would be a second writer on the mutator's firewall files
with no `firewall` lock, which is the precise failure §3.5's lock exists to prevent.

**These refusals are guardrails against accidents, not a security boundary.** A unit source is
arbitrary configuration and a text check cannot be a boundary. The isolation boundary is the
per-service uid and the `0700` on its tree.

Repository YAML is parsed with `safe_load` only. The default loader constructs arbitrary
Python objects, and the mutator must never run anything over repository input.

For a `@sensitive` or `@required` key, `loom` emits a **credential request** and never a value:
`Secret=<KEY>,type=mount` in the `[Container]` table, and nothing else. Podman resolves `<KEY>`
from that service's own secret store and presents it inside the container at
`/run/secrets/<KEY>`. A key the manifest's schema marks as needing an environment variable gets
`type=env` instead, and the application reads the variable. No value ever passes through the
renderer, because the renderer has none.

**The generated unit carries no `LoadCredentialEncrypted=`,** and must not. These units run in
the *service user's* user manager, which cannot read the system host key: it is `0600 root`, and
a user manager has no business holding it. The decryption happens once, root-side, in the
credential materialiser, which is why that unit exists; by the time the renderer runs, the value
is already a podman secret and the renderer only names it.

Units are rendered from `templates/` with jinja2, not from heredocs, and a changed template
changes the output on the next run.

### 6.4 `roots` — the edge's routes

```
roots sync
```

Reads the rendered route slices of every service from `/var/lib/guarden/shared/<name>/` — the
service's own `routes.toml` plus every instance's at `instances/<escaped-ref>/routes.toml`
(§2) — and renders the edge's file-provider configuration into `/var/lib/guarden/edge/dynamic/`, which is
`guarden:edge 2750`. The edge's user is in `edge` and is not in `guarden`. `roots` **must not**
write outside that directory.

A service with no registry record is not deployed, so `roots` ignores its shared slice and
renders no route for it; only hosts allocated in the service's `[route_hosts]` are rendered.

The slice carries the routes; the service's **registry record** (§3.4 `route_destinations`)
carries each route's destination, and the record wins wherever the two disagree. The slice is
the *next render*'s (§6.2 `weedr expose set` moves the record and the firewall's accept set in
one act and touches no rendered slice), so between that act and the service's next render a
row the record no longer carries would be a dial to a publication the publishing uid is no
longer accepted on. `roots` renders from the record for the same reason the firewall installs
from it: one authority, read by both, and no window in which the two disagree. A label the
record does not name keeps the slice's answer — a service created before the field existed has
no entry, and its slice is the only answer there is.

**A `protocol: tcp` row is rendered in a `tcp:` section, never in `http:`.** Its entrypoint is
the slot claimed in the service's root-owned `[tcp] routes` (§3.3, ADR-0031), its rule is
`HostSNI(`*`)` (plain TCP has no SNI), and its service target is `<service>:<publication>`. It
carries no middleware and no basic-auth, whatever the service's mint says: Traefik's TCP routers
have no HTTP middleware. TCP slot entrypoints are excluded from the HTTP serving entrypoints, so
no HTTP router is ever attached to a SOCKS port. A claim with no matching TCP row is inert. A
slot claimed twice is refused before any file is written.

**The basic-auth middleware is attached here, from two facts that are asked separately.** The
slice's `basicauth` flag is the **mint** (§3.4) and never changes; whether the login is attached
is the operator's setting in the service's root-owned `overrides.toml`, read on every sync. So `weedr basicauth off` takes effect at the next `roots sync`
rather than at the service's next full render, and a slice that predates the table keeps the
middleware it was rendered with — absent is the default, which is *on*. A setting that cannot be
read is not guessed at and is not silently obeyed: the middleware stays and one `warning:` line
names the service, because the failure a malformed root-owned file must not produce is a route
that quietly lost its login.

With the auth-authelia module installed, a route declaring `auth: true` gets the forward-auth rule aimed
at the service named in `/etc/guarden/edge/auth-provider`, which must be the name of an
existing service in a gated track; anything else is exit `1` and no configuration is written.
The middleware is `guarden-forward-auth`, whose `forwardAuth` address is
`http://<provider>:<publication>/api/authz/forward-auth` with `trustForwardHeader: true` and
`authResponseHeaders` carrying `Remote-User`, `Remote-Groups`, `Remote-Email` and `Remote-Name`.
The former `X-Guarden-Authenticated-User` response header is not emitted or forwarded.
The `auth-authelia` module ships a real Authelia deployment:
`docker.io/authelia/authelia:4.39.28@sha256:bd97cff4fcbf715b5ff1f9ae286afbe6033afce385302520b0368122d43a6f54`,
listening on `9091`, with route host `authelia.${domain}`, a generated minimal configuration at
`/config/configuration.yml` (session cookie domain and `authelia_url` derived from the host domain
and the allocated portal route host, file authentication backend, SQLite local storage,
filesystem notifier, one-factor default access policy), and a snapshotted `authelia-data` state
volume mounted at `/data` holding the storage database and the operator-provided
`/data/users.yml`. A single-label `[host] domain` is refused at render time with a named error,
because Authelia rejects a dot-less session cookie domain. The edge's uid is accepted on the
provider publication independently of the
provider route's exposure. Its required credentials are `AUTHELIA_SESSION_SECRET`,
`AUTHELIA_STORAGE_ENCRYPTION_KEY` and
`AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET`, materialised as podman secrets and
referenced through the `_FILE` environment variables. The service's own liveness endpoint is
`/api/health`; sessions use Authelia's in-memory provider, so a restart resets sessions while the
state volume persists the database and users file. The auth service's own routes never carry the
forward-auth rule. With the module **not** installed, `roots`
emits the route without a middleware and writes a single `warning:` line naming the service and
the route, once, on every sync — so `auth: true` in a manifest is never silently ignored.

**A tunnel route is a different terminator, and it carries no edge middleware at all.**
`roots` renders tunnel HTTP routers on the TLS `warpsecure` entrypoint with the Traefik default
certificate and no public entrypoint, and writes the tunnel's own ingress
(`/var/lib/guarden/tunnel/config.yml`, §2) with `originRequest.noTLSVerify` and
`httpHostHeader` on every HTTPS row; cloudflared dials `https://<ingress.alias>:443`, which the
kernel `nat OUTPUT` DNAT translates to the registry-derived `warpsecure` publication. Every
tunnel host is an ordinary ingress row in a locally managed tunnel; under a remotely managed
one the ingress is Cloudflare's, and the generated hosts file is the resolver source (§7.3). The
tunnel router attaches no edge `basicAuth` or forward-auth middleware; the `auth:` field is
ignored for tunnel-only routes, preserving the rule. Explicit TCP tunnel routes remain the one
plaintext exception, using `tcp://<ingress.alias>:<slot publication>` on a `tcp0..tcp3` slot.

The cloudflared module has two mutually exclusive credential forms selected by root-owned
`[ingress] tunnel_auth`. With the default `"file"`, the schema's `TUNNEL_CREDENTIAL` is presented
as a podman mount secret at `/run/secrets/TUNNEL_CREDENTIAL` (`Secret=TUNNEL_CREDENTIAL,type=mount`)
and appears as `credentials-file:` in the generated config; this is the locally managed form and
retains the optional `tunnel:` row. With `"token"`, the schema's `TUNNEL_TOKEN` is presented as a
podman environment secret (`Secret=TUNNEL_TOKEN,type=env`), consumed by cloudflared's native
`TUNNEL_TOKEN` handling for a remotely managed tunnel, and the generated config omits both
`tunnel:` and `credentials-file:`. The renderer emits exactly one of the two `Secret=` requests,
the gate requires the selected one, and `tunnel_id` must be empty in token mode. Naming the
environment form is a deliberate exposure trade-off: the token is visible in the container
environment and `podman inspect` to the service user/root, unlike the mount form, and it is never
written into the unit, rendered config, or logs. Operators plant the selected key with
`weedr secret set cloudflared-production TUNNEL_TOKEN` or `TUNNEL_CREDENTIAL` as appropriate.

`roots` writes `config.yml` and the canonical `hosts` list atomically only when their rendered
bytes differ: an identical sync changes neither file nor its mtime, and a hosts-only change
leaves `config.yml` and the tunnel restart untouched. The active host `/etc/hosts` fence is
converged separately by root `weedr hosts sync`, triggered by `guarden-hosts.path` watching
`/var/lib/guarden/tunnel/`; `furrow._sync_roots` waits a bounded time for the canonical list and
the host fence to match and fails the deploy loudly if the watcher did not converge. When `config.yml` changes, `roots` runs as `guarden` and also
writes `/run/guarden/tunnel-restart/generation`. That directory is runtime state on tmpfs: it is
gone at boot and recreated by tmpfiles, and a boot with no marker needs no catch-up because the
connector starts with the current config. The `cloudflared` module ships
`cloudflared-production-restart.path` and `cloudflared-production-restart.service`; `loom`
renders them from the module's trusted source into the plan and `weedr` installs them into the
`cloudflared-production` service home's `.config/systemd/user/` directory. The generated
`cloudflared-production.service` (from `cloudflared-production.container`) carries
`Wants=cloudflared-production-restart.path`, and `weedr service start` starts the path unit
explicitly too, so an upgraded host does not leave the watcher dormant until the next connector
start. The path unit watches `/run/guarden/tunnel-restart`; it also names
`/var/lib/guarden/tunnel/config.yml`, but `/var/lib/guarden` is `0751` and systemd's path watcher
needs read permission on every ancestor, so the config path is not a working trigger for the
service user and the runtime marker is what activates the oneshot. The oneshot runs as the
`cloudflared-production` **user** and executes
`/usr/bin/systemctl --user restart cloudflared-pod.service`. The generated container unit
`BindsTo=cloudflared-pod.service`, so restarting the container unit alone stops the pod and
fails the start; restarting the pod starts the connector through the pod unit's generated
`Wants=cloudflared-production.service`. There is no root daemon and
no hand-written host unit: the generated user units restart the real connector only after a
config change, and the module install sweeps stale user `.path`/`.service` files it no longer
ships.

**So a tunnel route's protection is the vendor's Access policy, and the edge's default basic-auth
login does not follow the service there**. Guarden's own instrument for the vendor's
policy is `weedr share issue` — a time-bounded issuance projected onto the vendor's `Allow`
policy (§6.2). `weedr expose set <name> tunnel` says so on stdout, in one line, whenever the
service carries the default edge login: the act is the only place an operator decides the
posture, and the split between the two terminators is invisible from the guarden side otherwise.
A service with no login has no credential that could have followed it, and the act says nothing
about it.

`roots` has no intermediate route format. If the edge is ever replaced, `roots` is replaced.

### 6.5 `twig` — the dashboard

```
twig sync
```

Merges every service's widget files, copied through from the shared directory **unparsed**,
into `/var/lib/guarden/shared/dashboard/`, which `weedr module add homepage` creates
`guarden:guarden 0755` and the dashboard service reads. `twig` runs as `guarden` and the
shared directory is root-owned and read-only to it, so a *new* path was needed: there was
previously no directory `twig` could write to at all, and `twig sync` — a verb the `homepage`
module ships enabled by default — could not run. `twig` **must not** write outside that
directory. It parses no widget content: it validates the `widgets:` entries in the manifest
against the container set the shared parser produces, and copies the files the manifest names.
It generates only the grouping and the per-project links, from `projects.toml`.

This is a third `shared/` shape and it is stated rather than left implicit: `shared/<name>/` is
root-owned and read by the renderers, `shared/dashboard/` is `guarden`-owned and written by
`twig`, and the split is exactly the writer/reader line the edge's directory already draws.
Adding a second writer to `roots` would need a new group, and the design keeps two groups on
purpose.

### 6.6 `furrow` — the deploy queue

```
furrow deploy <name[/ref]> [--from poke <project>@<sha>] [--sha <sha>] [--now]
furrow preview drop <name> <ref>
furrow queue list [--json]
furrow queue show <service>
furrow status [--json]
```

One request at a time per build lane. Priority comes from the track's `weight`, and a manifest
**must not** be able to state a priority. Requests for the same service and sha collapse into
one. `--now` skips queue position for this request only. Queue state is a directory of files
under `/var/lib/guarden/queue`, so `ls` answers what is waiting and a reboot does not lose an
accepted request.

**One poke of a repository that ships several apps becomes one request per app.** The staged tree
is read for its apps (§5.3), each app's service name is `<project>-<app>-<environment>`, and the
requests are written providers-first, in the order the apps' own `needs: app:` graph gives; the
queue's sort keeps that order for requests that arrived together (`queued_at` has one-second
resolution and every app of one poke shares it). A request naming an app deploys that app; a
request naming the project — `<project>-<environment>`, which is what `hose` asks for — deploys
every app the tree ships. **A repository with one app at its root is the same rule and needs no
special case**: its one app is the tree root, the name carries no app, and the deploy is what it
always was.

**Every line the deploy writes about an app names the app root as well as the service** —
`shop-api-production (app apps/api)` — because the service name is what the queue and the registry
key on and the root is the directory an operator looking at the repository sees. The tree-root app
adds nothing, because its service name is the whole of it: a one-app repository's report is what it
has always been, and `weedr service ingest`'s own `created … uid …` line carries the same suffix
on the same rule.

**A refusal the tree itself produces refuses the whole poke, and a failure at deploy time does
not.** Two app directories with one last component, a `needs: app:` naming an app the tree does
not ship, and a service name longer than a name may be are all facts about the repository, and
they are exit `2` before any request is written — the apps that would have worked cannot deploy
into a repository that can never be whole, and a half of a poke that a re-poke would complete is
a state nobody asked for. A deploy that fails *after* that — a build, a gate that cannot be
evaluated, a start — is one app's: its request is kept with its message, the requests after it are
still drained, and the poke exits non-zero. `furrow queue list` is where the failure is read.

**`--from` is required when the service does not exist, and it never takes a path.** The only
form is `poke <project>@<sha>`, and the mutator builds
`/var/lib/guarden/staging/<project>/<sha>` itself. `<project>` is checked against the project's
`projects.toml` entry and `<sha>` must be hex, so **the path is assembled by the system from two
validated components and there is nothing for a caller to traverse out of.** This replaces a
staging-confinement design that was correct and needless: `--from <dir>` made the caller choose a
location, and the only question was how much checking to wrap around it.

Two rules follow from the type rather than from a check. **A `furrow deploy` with no `--from` and
no registry entry is exit `1` naming the service** — not a silent redeploy of whatever exists,
and not a path taken from the current directory. And **a hand-run `furrow deploy` names a
project and a sha, never a folder**, so an operator at a terminal uses the same two-argument form
CI does and there is no second, looser path for a human to take.

`--from` **may** be omitted when the registry already has an entry, in which case the render
uses the manifest and unit source already in the service's home and `--sha` records what is
being deployed. That is the re-deploy case.

The steps, in this order, and the order is the point :

0. **Ensure the service exists.** If the registry has no entry, call
  `weedr service ingest <name> --from poke <project>@<sha>` with the sha the poke carried.
  The mutator resolves that pair to `/var/lib/guarden/staging/<project>/<sha>` itself; `furrow`
  never names a path, and neither does any other caller. This is where a poke creates a service,
  which is why `hose` needs no `weedr` verb at all.

  **If it has one, ask whether this tree would change it**, with `weedr service ingest <name>
  --from poke <project>@<sha> --check` (§5.3): exit `0` is `converged`, and it means the render,
  the build and the stop have nothing to do and the install writes nothing. The app is still
  gated, and it is started if it is not running — a converged deploy of a stopped service is that
  — but an app already at this tree is **not stopped and not restarted**, which is what makes a
  poke of an unchanged tree a no-op for it. The question is asked here rather than at step 5
  because step 4 is the destructive one and the answer has to arrive before it. The answer is the
  whole tree's until ticket 307e narrows it to the app's own subtree, so an edit anywhere in a
  multi-app repository redeploys every app of it today.

  **This is the only answer to "is this poke a no-op", and `hose` asks nothing** (§6.7). One
  asker is what keeps the sha from being read as a change: `deployed_sha` is the caller's claim
  (§3.4), and a poke that stages an edited tree under a commit the record already names is a
  deploy and not a no-op. It is also the only place the question can be asked on a repository
  that ships several apps: the records are per app (`<project>-<app>-<environment>`, §5.3), and
  the `<project>-<environment>` a receiver derives from its own arguments is a name no record
  carries.
1. Render with `loom`.
2. Build, if the unit source has a build instruction: `weedr service build <name>`, which runs
  `podman build` **as the service user** on the service's own tree, tagged with the image
  reference the manifest names.

  **The build context is the service's own tree, and the tree is the whole staged source.**
  `podman build` reads the service's home directory as its context, and the home holds the
  staged source tree the service was created from — the unit source, the compose file, the
  Containerfile, the `.dockerignore`, and the application's own files. **The Containerfile is
  the APP's** (§5.3): a repository that ships several apps has one per app, and the verb reads
  it from the app root the record carries while the context stays the home — so a Containerfile
  that copies a path outside its own app still builds. A Containerfile that
  copies its source (`COPY Cargo.toml Cargo.lock ./`) needs those files **in the context**, and
  a context of four files cannot satisfy it: the build dies with `125` and a `COPY` of a
  file that is not there. So the staged tree is copied whole into the home, the source's own
  `.dockerignore` decides what the build does not see, and the home is unchanged for runtime.
  **A manifest that names what the build needs is NOT the mechanism**, because a `COPY`
  resolves against the context directory: no list expresses `COPY .`, a glob, a nested path
  or a multi-stage build, and a list would be a second answer to a question the
  Containerfile already states. The source's `.dockerignore` is the narrowing mechanism,
  and it is the source's own file, so the source owns what the build does not see.
  **What is never in the context** is the same two things that are never in the home: the
  rootless podman image store and the per-user secret database, because they are large, they
  are not the build's, and a context carrying the credential material is a context that
  leaks it into an image layer. **The exclusion is guarden's, not the repository's:** the
  repository's `.dockerignore` may be absent, so guarden writes the exclusion into the
  context itself, and a service that ships no `.dockerignore` still gets one. The home is
  the build's only tree, which is why the verb takes no `--from`; that confinement is the
  reason the verb has no argument, and it is not affected by what the context contains.
  **The convergence check must see the whole context.** A source file that is not one of
  the four inputs is still a build input, so the hash that decides whether a rebuild is
  needed covers the whole staged tree — otherwise an edited `Cargo.toml` changes the image
  while the hash says nothing changed, and the rebuild is skipped.

  **How the exclusion is written, and where, is measured rather than chosen.** `podman`
  reads a context's ignore rules from `.containerignore` **in preference to**
  `.dockerignore`, and `--ignorefile` **replaces** the context's own lookup rather than
  adding to it. So:

  - guarden writes the exclusion under **both** names, because a source that ships
    `.containerignore` would otherwise have guarden's `.dockerignore` ignored entirely and
    the store would go into the image;
  - **both names carry both halves** — the source's own patterns AND guarden's exclusion.
    A first implementation put guarden's block in the `.containerignore` and left the
    source's patterns in the `.dockerignore`, and the source's narrowing was then silently
    dropped, because podman never consults the second file. The source's patterns are
    therefore collected from both names and written to both, so a source that ships either
    one keeps its narrowing;
  - the exclusion is written **into the context's own ignore file** and not passed with
    `--ignorefile`, because that flag would silently drop the source's own narrowing —
    the thing this section says the source owns;
  - the source's patterns come **first** and guarden's **last**, because the last matching
    pattern wins, so a source-side `!` negation cannot re-include the store;
  - the exclusion is written at **build** time rather than at copy time, because the home's
    podman store grows after the copy and the store is what the exclusion is about.

  A `.dockerignore` that excludes the Containerfile itself does not stop the build: the
  ignore rules apply to `COPY` and `ADD` sources, not to the recipe `-f` names.

  **`weedr service build` takes no `--from`, and that is the fix rather than a restriction.** It
  takes no `--from` because the staging confinement written for `weedr service add --from` was
  never copied to it — a separate verb on the same sudoers rule, simply not mentioned, and
  `podman build` executes arbitrary `RUN` steps, so an unconfined `build --from <dir>` let a
  `guarden` program, or a poke key through the `(guarden)` hop, run code as any service uid from
  a tree it chose. A build has exactly one tree it is ever allowed to build and it is the
  service's own, so the argument is gone rather than confined. The build is a mutator verb
  because an unprivileged `furrow` cannot become the service user, and because the subuid range
  belongs to the service user and only it may map container-root into it. A failure exits `1`
  and the running container is still running.
3. **Gate, before the stop.** `weedr service gate <name>` evaluates the credential gate and
   changes nothing else: for a gated track, every key the schema requires exists in the service's
   own podman secret store with a value that is neither empty, nor prefixed `EXAMPLE-`, nor
   equal to `changeme`. It records the verdict in the registry and returns. It is a mutator verb
   because the store is inside the service's `0700` home and only root can read it
   — and `furrow` never evaluates the gate, which no permitted verb could support, since the only
   secret-reading verb on its rule returns booleans and never a value.

  **A blocked gate does not fail the deploy.** The deploy has done what it was asked: the
  service exists, the image is built, the units are installed, and the container is not started.
  So `furrow` reports `warning: deployed, waiting for the credential gate — reason: …` and
  **exits `0`**. A red X on every push until the operator plants credentials is noise, and noise
  teaches people to want the gate gone. The operator then plants the credentials and runs
  `weedr service start <name>`, which re-evaluates the gate, probes the image's declared
  user once when the registry holds no probed owner — rendering guarden's `UserNS=keep-id`
  line into the unit's own drop-in from it (§6.3) — and starts if the gate now passes. **No
  second push is needed**, and the gate's verdict — which until now existed only in the journal
  — is a field in the registry.

   **The gate's subject is the set of credential REQUESTS the service's units make, and not
   the set of keys its schema declares.** A unit carries `Secret=<KEY>` for every key the
   renderer asked for (§6.3), and a **service with no schema at all** — a template-created one,
   which ships quadlet files and nothing else — can carry a request nothing satisfies. The
   gate reads the service's own quadlet directory and asks podman the question the container
   would ask: does every `Secret=` line name a key that has a value? A key the units ask for
   and the schema does not declare is a request nobody can satisfy, and it is reported the way
   a schema's own missing required key is reported — one answer for one condition.


   **A start refuses on an unsatisfied credential request on BOTH tracks, and this is not a
   difference between them.** The gate's *state* is what the track decides: `blocked` on a
   gated track, `not-required` on an ungated one. But a container whose unit carries
   `Secret=<KEY>` and whose store has no `<KEY>` is refused by podman with a raw
   `125 no such secret` — a runtime error naming a podman message, where the operator needs
   the key. So `weedr service start` refuses with one line naming the keys and the command
   that plants them, and it does so on either track: the podman secret does not exist, which
   is the host not being in the state the request assumed, and so exit `1` (§1.2). The
   difference between the tracks is what the *deploy* does with it — a gated track's deploy
   stops at the gate and exits `0` (§6.6 step 5), while an ungated track's deploy reaches the
   start, and the start is the one that refuses.
4. Stop the units.
5. Install the rendered units, record the poke's sha in the service's record (§3.4), reload the
  user manager, and then **start only if
  step 3 recorded `ready` or `not-required`.** A blocked gate stops the sequence here: the units
  are installed, the user manager is reloaded, the container is not started, and `furrow`
  reports the `[gate] reason` and exits `0`. `furrow` does **not** call `weedr service start` on a
  blocked service and then convert its exit `1` into a `0` — it reads the verdict step 3 recorded
  and branches, so the verb that says `1` and the deploy that says `0` are never both spoken
  about the same attempt.

  The consequence for an existing service is the property §6.6 orders for: a blocked gate
  never reaches step 4, so the running container is untouched. For a service that is being
  created for the first time there is nothing to stop, and the same sequence leaves it installed
  and waiting.

Only builds are queued. A deploy that pulls a prebuilt image competes for no resource with
anything and does not go behind a build lane.

`furrow` is unprivileged and calls the mutator through a sudoers rule. **The rule is one
line, and the mutator enforces the verbs** — because a sudoers rule matches a command's
ARGUMENTS as written, and the real invocation carries a service name and a sha:

```
guarden ALL=(root) NOPASSWD: /usr/lib/guarden/bin/weedr
```

Measured, with the rule written by hand:

```
$ sudo -n -u guarden sudo -n -l /usr/lib/guarden/bin/weedr service ingest
/usr/lib/guarden/bin/weedr service ingest                              <- the rule matches
$ sudo -n -u guarden sudo -n /usr/lib/guarden/bin/weedr service ingest someapp --from poke someapp@9f2c1ab
sudo: I'm sorry guarden. I'm afraid I can't do that                    <- THE REAL CALL
```

So the rule cannot name the verbs, and the verbs are named by the mutator: `weedr` reads
`SUDO_UID` — the uid sudo ran as — and refuses every verb outside this list when the
caller is `guarden`:

```
weedr service create     weedr secret list        weedr firewall list
weedr service ingest     weedr port list          weedr firewall show
weedr service remove     weedr tcp list           weedr firewall sync
weedr service gate       weedr service list       weedr module list
weedr service start      weedr service status
weedr service stop       weedr service commit
weedr service restart    weedr service build
                         weedr service snapshot
```

`weedr service status` is in this list and in the parser, but it has no handler yet: it prints
`error: weedr service status is not implemented.` and exits `1`.

A call that did not come through sudo has no `SUDO_UID` and is root's own call, which is
unrestricted — that is the case the VM harness exercises, and the case the operator's own
`sudo weedr …` is not.

Note the `(root)`: `furrow` runs as `guarden` and the mutator runs as root. `weedr firewall
list` is here rather than absent because it reads the registries and the overrides, both
`root:guarden`, and needs nothing a `guarden` program cannot read — so a deploy can report a
pending rule request in the push's log the way it reports a pending port. The **writes** are
not here and never will be: `weedr firewall open` installs root firewall text, which is the same
authority class as `weedr port open` (§7.7), and neither is named.

**The list is a policy in the program, and a program is the only place that can say what a verb
means.** `purge` destroys data, `rollback` replaces it, `port open` publishes a port and
`firewall open` grants a rule — and a list of program names cannot say that, because a rule
that named a verb together with "any arguments" is not a thing sudoers can express. The rule
grants the capability; the program narrows it; and the narrowing is in the same place as the
refusal, so an operator who reaches the mutator the wrong way is told which verbs it may run.

**Every verb on that rule is granted whole, with no exceptions for particular arguments, and
that is the property the whole grants design rests on.** A sudoers command with no argument
specification matches any arguments, and sudoers has no negation, so `--grant-ports` and
`--purge-state` could not have been withheld on a verb that carried them: a rule permitting
`weedr service remove` would have permitted `weedr service remove --purge-state` and a rule
permitting `weedr service add` would have permitted `weedr service add --grant-ports`. The
resolution was to remove the flags rather than to try to constrain the arguments, and to make
each capability its own verb:

- **No flag on a granted verb widens authority.** `weedr service ingest` takes `--from poke
  <project>@<sha>` and nothing else; the grant is `weedr port open`, a different verb that is not
  on the rule. So a poke can create a service and leave its ports pending, which is §7.5's
  rule arriving through the mechanism that enforces it.
- **Nothing on the rule destroys data.** `weedr service remove` moves volumes aside; the verb
  that deletes them is `weedr service purge`, and it is not on the rule. No program that answers
  a poke can destroy data, and the sudoers file is where that is true rather than a sentence
  beside it.
- **`weedr service fork` and `weedr service add` are both off the rule, and that is what makes
  production's empty lineage structural.** Both carry a source, and the source is the only thing
  that can change where a service's tree or data comes from. The automatic fork on a
  `fork_from` track is a *step inside `weedr service ingest`*, not a verb the deployer calls, so
  there is no `fork --from` for a poke to reach — and `production` has `fork_from = ""`, so an
  ingest of a production service starts it empty and a poke cannot ask for anything else. An
  operator who wants to fork a staging database into production does it by hand with the root
  `weedr service fork <target> --from myapp-staging`, which is deliberate, recorded in the
  call log, and not something a workflow key can do.
- **`weedr service gate` is on the rule and that is safe**, because it *evaluates and changes
  nothing*: it reads the schema and the service's own secret store, records a verdict, and
  returns. The gate it records is re-evaluated by `weedr service start` every time, so a wrong
  verdict — the only thing a compromised `guarden` program could produce here — cannot start
  anything, and the worst case is a stale line in the registry.
- **`weedr service rollback` was removed from the rule**, and the operator keeps it as a root
  verb. It replaces a service's current volumes with a clone of an old snapshot, so it is
  destructive in the way `purge` is, and it used to be gated only by a `--yes` the rule could not
  distinguish from any other argument. `furrow` never rolls anything back — the deploy sequence in
  has no such step — so nothing needed it, and **rolling a production database back is
  an operator's deliberate act, made as root, with no program between the decision and the
  subvolume operations.** An indirection there would be a liability, not a convenience.

The verbs it may name are exactly the ones in the block. Never `weedr port open`, `weedr port
close`, `weedr firewall open`, `weedr firewall close`, `weedr service purge`, `weedr hosts
sync`, `weedr service rollback`, `weedr module add`, `weedr project add`, `weedr project
grant`, `weedr project revoke`. The rules name the long form of each verb, because a rule
naming `weedr service rm` would not match it.

### 6.7 `hose` — the gitops receiver

```
hose poke <ref> <sha> [<environment>]  # source tar archive on stdin. <environment>
  # only when the ref's allowlist grants more than one track
hose drop  <ref>
hose check  # verify this project's ability to deploy. Exits 0 or 1.
```

**There is no `<project>` argument, and its absence is the whole of the per-project binding.**
The project is a property of the key, not of the request: it arrives in the forced command
`weedr project grant` writes, and there is no way for a client to supply or override it. This

equivalent, and was not: sshd *appends* the client's command to the forced command, so a key
holder for project A could send `--project B …`, and every conventional argument parser takes
the **last** occurrence of a repeated option — the client would have won, and one repository's
CI key would have deployed another repository's project. Deleting the client-supplied project
removes the class of bug rather than one instance of it, and it is the reason the forced command
in `/etc/ssh/authorized_keys.d/hose` is the only place a project name appears at runtime.

The same reasoning fixes the second hole. `hose drop <ref>` **derives** the service name from
the project and the ref through the allowlist and never accepts one; it calls `furrow preview
drop <name> <ref>` with a name it computed. A free-form `<name>` would let a key for one project
drop any preview instance on the box.

The only network-facing program, holding no privilege beyond a sudoers rule naming exactly:
`furrow deploy`, `furrow preview drop`, `furrow queue list`, `furrow status`, `weedr project
list`.

**It cannot drop a service, cannot grant or revoke a port or a firewall rule, and cannot read a
service's status at all.** `weedr port open`, `weedr port close`, `weedr firewall open`,
`weedr firewall close` and `weedr service remove` are the verbs that could change something and
none is named.

`weedr service list` **was** on this rule, and it had to come off: this rule's runas target is
`(guarden)`, not root, so `weedr service list` invoked here ran with no read on a service's
`0700` tree and could not return the per-volume snapshot figures its contract promises. The same
verb is on the `guarden` rule with runas `(root)`, so it had two behaviours depending on which
rule reached it — a class of bug worth naming generally, because **a verb's output depends on
its runas target, and a verb that appears on two rules with different runas targets has two
contracts.** `weedr service list` is a root read, so it is root-only. `weedr project list` needs
nothing private and stays. A poke can therefore see which projects are registered and nothing
else about the box, which is less than it could and more than it needs. Its rule is

```
hose ALL=(guarden) NOPASSWD: /usr/lib/guarden/bin/furrow deploy *, \
  /usr/lib/guarden/bin/furrow preview drop *, /usr/lib/guarden/bin/furrow queue list *, \
  /usr/lib/guarden/bin/furrow status *, /usr/lib/guarden/bin/weedr project list *
```

**The trailing `*` is the arguments each verb may carry, and it is load-bearing.** A sudoers
command that carries an argument specification must match it EXACTLY, so a rule naming the bare
verb admits only the bare verb — and every real invocation carries arguments: the poke's is
`furrow deploy <service> --from poke <project>@<sha>`. A rule without the `*` refuses it, and
the whole gitops path is dead on every real host. The `*` grants the arguments and not the
project: the per-project binding is in the SSH forced command `hose` reads, and `furrow`
re-derives the project from the key file and refuses a project no key holds.

so a poke reaches a root program only by way of one that is itself unprivileged, and the
`(guarden)` is what makes that a property of the file rather than of a reader's assumption.
Installing a poke key is privileged — writing an `authorized_keys` line is a root action — so it
belongs to `weedr project grant`.

The ref maps to a track through the project's allowlist, read from `projects.toml`. A poke
unpacks the archive into `/var/lib/guarden/staging/<project>/<sha>/` and calls `furrow deploy
--from` that directory; `furrow` creates the service. Requested public ports stay pending and
are reported as a `warning:` line naming them and the exact command to run, which reaches the
workflow log.

**It unpacks unconditionally and asks no convergence question of its own.** There is nothing to
ask before the unpack — a poke is a tree and the tree is what the question is about — and one
asker is what keeps a sha from being read as a change (§6.6 step 0). `hose` reads the allowlist
and the track table and never the registry, so a poke of a deployed sha is a `furrow deploy` that
answers `unchanged` rather than a receiver that answers "already at" and skips the archive.

**The per-project directory is created when the key is installed, not when the poke arrives.**
`hose` is unprivileged and `staging/` is `0755 root:root`, so it cannot create a subdirectory
there at all; `weedr project grant` creates `/var/lib/guarden/staging/<project>/` owned by the
`hose` user, and `weedr project revoke` removes it. The staged tree is then `0755` with `0644`
files so that `guarden` can render it and root can read it, because `hose` is deliberately not a
member of the `guarden` group — it may read `projects.toml` and nothing else under
`/etc/guarden`, and the world bits on a transient source tree are the price of that. **A service
can read another project's staged source while a deploy is in flight**, which is stated rather
than hidden: the tree contains no secret, because a repository contains none.

**Whoever created the tree removes it, which for a poke means `hose` and not `furrow`.** The tree
is owned by the `hose` user, `furrow` runs as `guarden` and has no write on it, and a design in
which `furrow` deleted a tree it cannot write to was wrong in the same way the creation was.
`hose` removes `/var/lib/guarden/staging/<project>/<sha>/` after `furrow deploy` returns,
whatever that deploy exited with, so a failed deploy does not leave a tree behind either. The
per-project parent directory survives for the next poke and is removed by `weedr project revoke`.
A `furrow deploy --from` invoked by hand at a terminal leaves the tree, because the caller is a
human who chose the path, and `furrow` prints a `warning:` naming the path it did not remove.

Unpacking is hardened: extracted as the `hose` user under `umask 022`, with no absolute member
names, no `..` component, no preserved ownership, and no symlink followed. A member that
escapes the target directory is refused and the poke fails without touching a service. The
staged tree contains no secret, because a repository contains none, and it is removed after
the deploy.

`hose drop` removes an instance through `furrow preview drop`, and the refusal for a gated
track is enforced root-side in `weedr service remove` against
`/etc/guarden/allow-gated-drop` — `hose` never reads that file.

**`hose check` verifies rather than announces.** It was a verb that printed "not implemented"
and exited `0`, which is a stub, and a stub in a document set whose standard is that there are
none is worse than no verb. It now answers one question a workflow can use before it pushes:
**could a poke for this project deploy right now?** In order — the project is in
`projects.toml`; the key's forced command names this project and only this project; the
per-project staging directory exists and is writable by the `hose` user; the ref asked for maps
to a track through the allowlist; and the `guarden` group can read the files `furrow` needs. Each
check is a `warning:` line naming what failed, and the exit is `1` if any failed, `0` if all
passed. It reads nothing it is not already allowed to read and changes nothing, so it is safe for
CI to call on every push.

**`--project` must appear exactly once in `argv`, and that occurrence is the forced command's.**
This is the whole rule and it is the second time a client-controlled argument has been
load-bearing in this program. sshd builds the command line by concatenating the forced command
with whatever the client sent, so a legitimate invocation is exactly
`hose --project <name> poke <ref> <sha>` and a client that sends nothing adds nothing. A client
that sends `--project other` produces two occurrences, and **two is exit `2` naming the key** —
which is the answer, and it is not "refuse any `--project`", because the forced command supplies
one and refusing those would refuse every poke. Counting occurrences is what makes the forced
command's value unforgeable: whichever of the two a parser reads, both are the same string in the
legitimate case and the invocation is rejected in the illegitimate one. A parser that took the
last occurrence would be wrong here, which is why the count is checked before the value is used
and not instead of it.

### 6.8 `stakes` — pins

```
stakes pin <snapshot-id> [note]
stakes unpin <snapshot-id>
stakes list [--json]
stakes query <snapshot-id> [--json]
```

A snapshot id is `<service>:<volume>@<number>`, and nothing else. A colon cannot appear in a
service name or a volume name, so the id is unambiguous in a way a dash is not:
`other-app-production-pgdata-41` could be a service called `other-app` with a volume called
`production-pgdata`. `stakes pin` creates one file and is idempotent.

`stakes` runs as `guarden`, and a service's tree is `0700` to that service, so **`stakes` cannot
read a service's snapshots and does not pretend to.** It reports the pin files it owns and,
for each, which services name it as a seed — its own files and the registries, both readable.
Everything that requires reading a state volume comes from a root read instead: `weedr service
list --json` reports, per state volume, the total, the marked, the oldest, the newest, and the
effective `NUMBER_LIMIT` and `NUMBER_LIMIT_IMPORTANT` read back with `snapper get-config`. That
is the shape disk and snapshot-count monitoring consumes, and the division is stated here so it
is not a surprise in a monitoring script.

### 6.9 What triggers what

| trigger | runs |
|---|---|
| end of `weedr service ingest` / `add` / `remove` / `fork` / `rollback` | `roots sync` and `twig sync`, as the `guarden` user, then root `weedr hosts sync` synchronously for the fenced `/etc/hosts` block |
| `guarden-hosts.path` on `/var/lib/guarden/tunnel/`, and explicit root `weedr hosts sync` | `weedr hosts sync` under the `hosts` lock: validate the canonical hosts list, write the single fenced `/etc/hosts` block, flush caches, and verify the first managed hostname through the raw stub. `soil install` installs, enables and starts the `.path` unit; furrow waits a bounded time for the fence to match the canonical list after `roots sync` |
| `guarden-pins.path` on `/var/lib/guarden/stakes/` and `/var/lib/guarden/registry/` | `weedr pin sync`, under the `snapshots` lock |
| `guarden-pin-sync.timer`, hourly at `:45` | the same `weedr pin sync`: the path unit's safety net, so a missed change waits about an hour at most |
| `guarden-snapshot.timer`, daily at 03:15 | `guarden-snapshot.service`: `weedr service snapshot --all`, then `weedr pin sync` |
| `guarden-snapper-cleanup.timer`, daily at 04:30 | snapper's cleanup, under the `snapshots` lock, replacing the packaged unit |
| `guarden-share-reconcile.timer`, every 10 minutes (`soil units` enables it when the `cloudflared` module is enabled) | `weedr share reconcile`: recompute the vendor's Access policies from the issuance record, so an expiry is enforced near its deadline |
| `guarden-cloudflare-ips.timer`, weekly, enabled only with `[edge] origin_allowlist = "cloudflare"` | `cfranges`, then `weedr firewall sync`: refresh the origin ranges the allowlist renders |
| `guarden-creds.path` on `/etc/guarden/creds/`, and `guarden-creds-boot.service`, a boot-time oneshot | the credential materialiser. Both are named here because a runbook that told an operator to `systemctl start guarden-creds.service` would name a unit that does not exist, and this pair is the only place a blob is decrypted. **`soil install` starts the `.path` unit as well as enabling it**: an enabled `.path` unit watches nothing until it runs, so a box whose install only enabled it materialised nothing on its first plant and waited for the next boot |
| a poke | `furrow deploy` |

There is no long-running daemon. Every recurring job is a `.path` or a `.timer` unit running a
oneshot.

There is no `guarden-sync.path` on `/var/lib/guarden/shared/`. `shared/<name>/` is `root:guarden`
`0750` and the mutator is what writes it, while the one thing `guarden` may write beneath
`shared/` is `shared/dashboard/`, whose contents `twig sync` itself produces: a path unit on that tree
would retrigger on its own output. An operator who edits a rendered slice by hand runs the sync
themselves.

### 6.10 Start order

There is no start-order mechanism between services, and guarden installs none. A unit in one
service's user manager cannot require a unit in another's: the two are different dependency
graphs and systemd does not cross them. A target in the system manager does not stand in for
the provider's containers either, because it activates whether or not they run, so an order
target would sequence nothing.

What a manifest declares under `needs:` is connectivity and credentials — a host entry, a
publication, a credential request — and not a start dependency. The consumer starts anyway: its
first dial fails and it retries, and a hard requirement would let one dead database take down
everything that declares it. **No boot wave and no fixed delay**: services start independently,
and `needs:` confers no ordering on any of them. The deploy order in §6.6 is the binding decision.

An upgraded host may still carry the old order target and the drop-in that named it. They are
inert, and the next reconcile of a service retires them.

---

## 7. Connectivity, ports and ingress

**The host firewall is `ferm`, and the whole of it is `ferm`** (§6.1): no `ufw` rule, no firewalld
zone, no nftables table written by hand and kept in step, and nothing anywhere in this system
that writes, reads or reconciles a `ufw` rule. That has one consequence for this whole section,
which is worth stating once: **every service's rules come from the same render**, whether a module
installed it, a poke deployed it or an operator typed the command, so there is no per-service
firewall to keep in step with the host's. The rules are ferm stanzas in
`/etc/guarden/firewall/`, and ferm compiles them to iptables, so `iptables-save` reads the
running set and always has.

### 7.1 What pasta actually gives a container, and what the host firewall actually sees

A rootless container runs in a network namespace that is not the host's — its own, or the pod's it
belongs to (below) — so the host's `127.0.0.1` is not an address it can dial and a per-service
`127.x` scheme is unreachable from inside it by construction. What a container can dial is the
**default gateway address**, and guarden pins which address that is: the `[network] pasta_options`
set fixes the container side at
`10.0.2.100/24` with the gateway `10.0.2.2`, so the container's default route is `via 10.0.2.2`
on every host and every network. Pasta maps the gateway onto the host's loopback. From
`pasta(1)`:

> `--map-host-loopback addr` — Translate `addr` to refer to the host. Packets from the guest to
> `addr` will be redirected to the host. **On the host such packets will appear to have both
> source and destination of `127.0.0.1` or `::1`.** … *Default is to translate the guest's
> default gateway address, unless `--no-map-gw` is given.*

Podman runs pasta with `--no-map-gw` by default, so the pinned set carries podman's `--map-gw`
token — the only spelling that turns the mapping back on. So there is exactly one address a
consumer can reach the host on, it is the pinned gateway address the container already has a
route for, and **pasta performs the translation itself, in userspace, at layer 4** — before the
kernel's packet path and therefore before any firewall rule is consulted. guarden installs no
rule of any kind for this hop. The three consequences that shape the rest of this section:

- **The alias is a name, never a firewall destination.** It appears in `AddHost=` and in the
  generated tunnel hosts file and root-managed fenced host `/etc/hosts` block (§7.3). At the point
  the host's `OUTPUT` chain sees the connection it is already `127.0.0.1:<publication>`, so
  every rendered rule's destination is `127.0.0.1`. `ingress.alias` is a *name the consumer
  resolves*; it is never a firewall destination, and a rule that matches on it matches nothing.
- **The tunnel's 443 hop is a `nat OUTPUT` DNAT.** A connector uid dialling `127.0.0.1:443`
  (after pasta maps `ingress.alias`) is translated to the registry-derived `warpsecure`
  publication; port 80 is translated to `web`. The connector uid is accepted on those two
  publications and on its claimed TCP slots, never on `websecure` or an HTTP application
  container publication. Other local uids are not redirected and hit the loopback default deny.
- **The alias is pinned, not derived.** It is the `-g` value in `[network] pasta_options` —
  `10.0.2.2` — and `soil install` derives `ingress.alias` from it (§6.1). It does not come from
  the host's route and it cannot drift: the same address is the container's gateway on every
  host and every network. A host whose own routes overlap `10.0.2.0/24` is warned about by
  `soil sysctl --check`, and the remedy is to change the range in the one place it is written —
  the option set.

**The one namespace a service's containers share is its pod, and the pod is declared.** One pod
per app (§4), named by `[pod] name` or, with no such key, by the service's workload — so `myapp`
at a tree root gets the pod `myapp` and `apps/api` of the same repository gets `myapp-api`, and
Two apps of one repository cannot collide. The pod's unit is `<pod>.pod` in the service's own
quadlet directory, every container unit of the app carries `Pod=<pod>.pod`, and the pasta backend
belongs to the pod (§6.3), so every container of the app sees the same gateway at the same pinned
address and the name map resolves where it always did. A pod with one container is a pod,
because the unit source may grow a second one without the render changing shape.

**`AddHost=` is the pod's, and the measurement is why.** It was a container line — `/etc/hosts` is
the container's file and not the namespace's — and podman 5.7.0 refuses it on any container that
joins a pod: `Error: invalid config provided: extra host entries must be specified on the pod:
network cannot be configured when it is shared with a pod`, exit `125`. So the renderer writes the
union of its containers' names into the pod's `[Pod]` table, which podman applies to every member's
`/etc/hosts` — the same name, the same address, one table (measured in `t307c-pods`). A member
container carries no `AddHost=` line, and a repository's own is still replaced (§6.3).

**What the pod gives the containers of a service, and what it does not.** They share a loopback,
so one of them can dial another's port directly — and that is the isolation property this design
trades: before it, each container had a namespace of its own and reached a sibling only
by leaving through the gateway, arriving at the host's loopback, and coming back in through the
sibling's publication. It does **not** give them a name service: a name is still an `AddHost=`
entry the renderer writes, and the port a repository reads is still the publication (§7.3). And it
widens nothing between services: a pod carries one app's containers, its unit lives in that
service's own quadlet directory, and no manifest key, `overrides.toml`, module or poke adds a
member to it.

**The loopback controls are unchanged, and that is structural rather than a promise.** Pasta still
makes its sockets as the service user and the gateway still lands on the host's `127.0.0.1`, so
the uid-matched accept set and the default deny (§7.6) are what they were: the deny names no uid,
and every accept names a (publication, uid) pair whose uid is the service's own. A pod adds no
destination, no rule and no uid; it moves the namespace the service's own containers share, which
sits inside the boundary those rules were written about.

**What is still refused.** `network_mode: host` and `network_mode: container:`; `Pod=` and a
`.pod` unit file as repository input, because the pod's name and its members are the renderer's
(§6.3); a `networks:` name that is not this app's pod, and any option on one (§6.3); and a second
pod, because a container has one namespace and an app has one pod.

**An application inside a container must listen on `0.0.0.0`, not on `127.0.0.1`.** Pasta
rewrites a loopback destination to the guest's observed address before delivery, and
`--host-lo-to-ns-lo` — the option that would preserve it — is documented as usually undesirable
because it exposes namespace-local services to the host. An application bound only to its own
loopback inside a container is therefore reachable from nowhere, which reads as a firewall
problem and is not one.

The mapping was measured on a real machine before anything was built on it — the pinned
container's default route is `via 10.0.2.2` on any host and network, a connection to `10.0.2.2`
arrives at the host's `127.0.0.1` with the container-running uid as the socket owner, DNS and
egress are unaffected, and nothing leaks to the host's route table. There is no probe: the address is pinned, not measured, and §6.1 says how
`ingress.alias` is derived.

### 7.2 One namespace

All services share one loopback port namespace, and every publication is on `127.0.0.1`. Two
services **must not** be given the same publication, and the allocator refuses the second.

### 7.3 Names

There is no name map between services. For each edge, the renderer writes into the consumer's
pod — its `[Pod]` table, which every member inherits (see above):

```
AddHost=<provider-service>:<ingress.alias>
```

so the consumer resolves the provider's **service name** — the same string, with no suffix and
no alias — to the host's loopback alias. The edge's route target is
`<provider-service>:<publication>`, resolved the same way inside the edge's own units. A
generated environment variable per edge carries `DB_HOST` and `DB_PORT`, and for a database
edge the credential arrives as `/run/secrets/DB_PASSWORD`.

**The tunnel's private resolver is the root-managed fenced block in host `/etc/hosts`.**
`roots` writes `/var/lib/guarden/tunnel/hosts` as the canonical generated list: a header and
only one `<ingress.alias> <host>` line for every HTTP host the tunnel carries — the dashboard
when enabled and every tunnel-destination route, previews included — lowercased and
deduplicated with the first occurrence winning, with no synthetic localhost entries; no
entries sweeps the file. cloudflared `2026.11.0` has no hosts-file option and its virtual DNS
path dials only the configured resolver address, so the sidecar and
`--dns-resolver-addrs=127.0.0.1:5353` are gone; `cloudflared-production.container` runs
`tunnel --config /etc/cloudflared/config.yml run` and keeps
`/var/lib/guarden/tunnel:/etc/cloudflared:ro` as its configuration mount. The cloudflared
service is one pod (`cloudflared.pod`) with one pinned container
(`cloudflared-production.container`, `cloudflared-production.service`).

Root `weedr hosts sync` reads the canonical list under the `hosts` lock, validates aliases and
hostnames strictly (the alias must equal root-owned `[ingress] alias`; a managed hostname equal
to `localhost`, any `*.localhost`, `localhost.localdomain`, `ip6-localhost`, `ip6-loopback`, or
the host's own hostname or its short label when dotted is refused before any write, and
malformed input leaves the fence untouched), and merges exactly one fence
`# BEGIN guarden cloudflared (managed — do not edit)` / `# END guarden cloudflared` into
`/etc/hosts`. Every byte outside the fence is preserved (including trailing newlines and CRLF);
malformed fence markers fail safely; a missing canonical file is zero entries and removes the
fence; a missing `/etc/hosts` is created `0644 root`, symlinks and non-regular targets are
refused, and identical bytes are a no-op. When managed entries are non-empty the sync first
requires the first nameserver in `/etc/resolv.conf` to be the systemd-resolved stub
`127.0.0.53` and probes that stub over raw UDP and TCP for a candidate that actually exists in
the host `/etc/hosts` (the host hostname, `localhost`, or any hostname in the host file),
failing with the fence unchanged if the stub listens but does not answer. When the host hosts
file has no usable candidate the pre-probe is skipped safely, and the post-write verification of
the first managed hostname still decides success or restores the previous `/etc/hosts` bytes.
It writes the fence, runs `resolvectl flush-caches` best-effort (a visible warning on failure;
resolved re-checks `/etc/hosts` at most
every ~2 s, so a changed entry can be stale for up to that window), and then verifies the first
managed hostname over raw UDP and TCP against the stub returns the configured alias; on failure
it restores the previous `/etc/hosts` bytes and exits non-zero. Empty or missing canonical input
always removes the fence without the resolver precondition. Operator entries outside the fence
with a managed name produce a warning and are not touched; if both exist, systemd-resolved can
return multiple addresses rather than a first-match precedence. When several managed names share
the alias, systemd-resolved may answer a later name by synthesizing a CNAME to the first name for
that address, so the raw response can carry two answers (a CNAME and one address record) for the
one alias address. The generated
`guarden-hosts.path` watches `/var/lib/guarden/tunnel/` and triggers the oneshot
`guarden-hosts.service` (`ExecStart=/usr/lib/guarden/bin/weedr hosts sync`); both are installed,
enabled and the path unit started by `soil install`'s install phase. `guarden-hosts.service`
sets `StartLimitIntervalSec=0`, so rapid canonical writes do not disable the watcher with
systemd's start limit. There is no backup per
sync; `/var/lib/guarden/tunnel/hosts.pre-retirement.bak` is historical only. The fence is
resolution only: it adds no firewall rule and no publication.

A remotely managed tunnel applies Cloudflare's ingress, not this file. `--config` and the ingress rows in `/var/lib/guarden/tunnel/config.yml` are read by a locally managed connector only; when the tunnel is remotely managed, cloudflared applies the ingress stored in Cloudflare, and resetting that configuration leaves the tunnel remotely managed. Private-hostname traffic does not use ingress at all: with a hostname route in place, cloudflared resolves the requested HTTP host through the container resolver chain to the host's systemd-resolved stub, which answers from the fenced `/etc/hosts` block generated from `/var/lib/guarden/tunnel/hosts`. The file therefore carries one `<ingress.alias> <host>` line for every HTTP host the tunnel carries - the dashboard and every tunnel-destination route, previews included - because a name missing from it is a name cloudflared forwards upstream and cannot reach. TCP tunnel rows (`tcp://<alias>:<slot>`) are not carried: they are plaintext slot routes and need a locally managed tunnel. Ordinary ingress rows are inert while the tunnel is remotely managed; `roots` still renders them for a locally managed host (`tunnel_auth = "file"`). For a remotely managed tunnel using `tunnel_auth = "token"`, before starting install the token with `weedr secret set cloudflared-production TUNNEL_TOKEN`; the environment secret is injected into the connector, `tunnel_id` must be empty, and the config omits the credential-file and tunnel rows.

The connector reads `config.yml` only at start. The module therefore also ships the generated
user path unit `cloudflared-production-restart.path` and oneshot
`cloudflared-production-restart.service`; `cloudflared-production.service` has
`Wants=cloudflared-production-restart.path`, and `weedr service start` starts the path unit
explicitly. On a real config byte change, `roots sync` writes the runtime marker under
`/run/guarden/tunnel-restart` (tmpfs, reset at boot); the path unit in the
`cloudflared-production` user manager watches that marker directory and triggers the oneshot,
which runs as the `cloudflared-production` user and executes
`/usr/bin/systemctl --user restart cloudflared-pod.service`. The generated container unit
`BindsTo=cloudflared-pod.service`, so restarting the container unit alone stops the pod and
fails the start; restarting the pod starts the connector through the pod unit's generated
`Wants=cloudflared-production.service`. The unit also names
`/var/lib/guarden/tunnel/config.yml`, but that path is not a working service-user watch because
`/var/lib/guarden` is `0751`; the runtime marker is the trigger. An identical sync writes no
marker and starts no restart; a hosts-only change needs no connector restart because the root
`guarden-hosts.path` watcher converges host `/etc/hosts` from the canonical file (systemd-resolved
re-reads it within about 2 s). Three limits are part of the resolver mechanism:

- The generated canonical file is **generated and swept by roots**: an operator's own entries
  live in `/etc/hosts` outside the fence, not in this file or the fenced block.
- The address is **`ingress.alias`** read from `guarden.toml` and checked against every
  canonical line by `weedr hosts sync`, so the alias and the firewall analysis use one pinned
  value.
- It is **resolution, not reach**: it adds no firewall accept and no publication, and a
  container's service name still resolves through its pod's `AddHost=`.

**The name is the concrete one, and the concrete one is what the consumer's track resolves
the manifest's logical name to** (§3.1). A manifest that names `postgres` renders
`AddHost=postgres-staging:…` in a staging consumer and `AddHost=postgres-production:…` in a
production one, and the environment variable carries the same name. The manifest names one
logical provider and the host says which service answers it per track; the repository cannot
name the environment (§4), so the resolution is the host's and the host's alone. A name the
table does not map is the name as written, so a manifest that names a full service name keeps
working and a host with no `[providers]` table behaves exactly as it did before.

**A sibling app is the same mechanism with a name the repository decides.** `needs: app: api`
renders `AddHost=<project>-api-<environment>:<ingress.alias>` into the consumer's pod, and
its `<AS>_HOST` and `<AS>_PORT` carry that same name and the **publication** the mutator allocated
for the container of the sibling that serves `port:` — the same two keys and the same `AddHost=`
shape a `siblings:` entry gets, written by the same code, so a sibling inside a unit source and a
sibling app of the repository cannot disagree about what a name and a port mean. What differs is
only who resolves the name: `siblings:` names a container of the same unit source, and `app:`
names another **service** of the same repository, whose name is `<project>-<app>-<environment>`
and which no `[providers]` or `[edge_overrides]` entry can move (§5.3). Its `as:` is a variable
prefix and not a kind, so one provider app may be dialled by two consumers under two prefixes and
on two ports. An `app:` entry is on this host, so it carries no `via:` and no `hostname:`.

**A `needs:` entry may name a service on another host, and then the name is that host's.** With
`via: tunnel` the consumer dials the producer's **route hostname** through the cloudflared
ingress the producing host runs, on `443`: `<AS>_HOST` is the hostname the manifest stated,
`<AS>_PORT` is `443`, and there is no `AddHost=` entry, no publication and no accept in §7.6,
because none of those exist on this host. The peer's name is the one value here
that guarden cannot derive — it is a fact about the other machine — so the manifest states it and
the mutator records it; a name the producing host does not publish is a name nothing answers.
The consumer resolves it as any client resolves a public name, through pasta's DNS forward
(§7.1), and the request reaches the vendor's edge rather than a loopback publication.

**It is not a private link, and on one host it is the wrong answer.** The traffic leaves the host,
crosses the vendor's edge and comes back, so two services on one machine use the pasta edge and a
tunnel edge between them is a detour through the internet that no design here needs. What the
tunnel buys is reachability across hosts; what it costs is that the producer's route must be
exposed `tunnel` (§3.3), because a route recorded `loopback` publishes no name at all and a
`needs:` entry naming one is refused rather than left to time out.

**A name inside a unit source is a name — but only a declared one.** The containers of one service
share their pod's namespace (§7.1), so one of them can dial another's port on the pod's own
loopback — but a namespace carries addresses and no name service, so a *name* in a repository's
value reaches nothing on its own. The renderer makes it resolve the same way it makes an edge's
resolve:

```
AddHost=<container>:<ingress.alias>
```

The mechanism is the one an edge already uses with one field added. An edge's name map translates a
name to an **address**; a sibling's translates a name to an address **and a port**, because the host
binds each container's allocated **publication** (§7.4) and forwards the container's port to it — so
from inside another container of the same service, the address that answers is the publication, and
never the container port a value dials.

**So the port is what the repository reads rather than writes.** The renderer writes
`<NAME>_HOST` and `<NAME>_PORT` into the same environment file the edges' variables live in, and
the repository's own entrypoint composes its URL from them. A value that hard-codes the container's
port dials a port nothing binds, and that is a fact about the repository, visible in the
repository's own source.

`<NAME>` is the container's name with every dash replaced by an underscore and the whole upper-cased:
`api` gives `API_HOST` and `API_PORT`, `my-api` gives `MY_API_HOST` and `MY_API_PORT`. Two
containers whose names give the same variable are refused, because the environment file would carry
that variable twice and the second row would win — a silent failure with no diagnostic anywhere. A
container declared twice under `siblings:` is refused for the same reason and with the same shape.

**The manifest says which container and which port**, because the unit source declares neither
where guarden reads it:

```yaml
siblings:
  - container: api
    port: 3000
```

The port in the manifest is the container's **own** port — the one the application inside it serves.
The port in the environment file is the **publication**. The translation between them is guarden's,
and it is the only thing the renderer does with the entry. A sibling's publication is the service's
own allocation, in its own registry record, so a sibling needs no new grant and no new number
beyond the allocation the mutator already makes.

**What is still refused.** A container of this source that the manifest did not declare under
`siblings:` is refused, because guarden cannot allocate a publication for a container whose port it
was never told, so the name would still be dead; the diagnostic names the declaration that fixes
it. The repository's own host entry is refused: the key is the renderer's, and the renderer writes
these names itself. A value naming a container's **own** name is refused, as a self-edge is —
though a container *declared* under `siblings:` is not a self-reference, because the block names
the containers of this source that others may dial and a container that is both the dialer and the
dialled is a fact about the topology.

**A name that is not a container of this unit source is the repository's own business.** Guarden
resolves a service's providers and the containers of the source the unit came from; a value naming
an external host is neither, and refusing it would be guarden policing a name it cannot know and
does not resolve.

**Nothing is granted.** A sibling's publication is reachable by the service's own uid, which the
accept set (§7.6) already carries for every publication that service holds, and the name never
leaves the source: it is not a service name and never appears in another service's units.

**One app is one service.** An app is a directory holding `.guarden/service.yml` (§4), and the
service it deploys as is `<project>-<app>-<environment>` — `<project>-<environment>` for the app at
the tree root (§5.3). The manifest has no `services:` table: a repository that ships several apps
ships several manifests, one per app directory, and a poke stages the whole tree once and ingests
one app of it by name. So the migration "split it into a service of its own and name it under
`needs:`" is now reachable from one repository — a directory and a manifest — where it
once was not; the decision about the *sibling name* stands, and this narrows the sentence
about the repository it was argued against.

### 7.4 Publications

A **publication** is a loopback port allocated from `ingress.publication_range`. Publications
are the only ports anything in guarden binds. One is created for every container named in a
`routes:`, `ports:`, `siblings:` or `needs:` entry, for every entrypoint a module declares in
`ingress` or `tcp_ingress`, and for the edge's API when its module declares one. A
`ports:` entry is included because a grant is a translation to a publication: without it a
peer-to-peer service that exposes a public port and declares no route and no dependency would
have a requestable port and no destination to translate to.
The allocation is persisted in the registry, so it is stable across regenerations and unique
per service and instance — which is what lets several instances of one preview service be
routed at the same time.

The manifest never names a publication. It names a container and the container's port, and
guarden picks the loopback port.

**The pod publishes the set, and nothing else about it moves.** A container in a pod cannot carry
a `PublishPort=` of its own, so the renderer writes the whole set into the pod's `[Pod]` table
(§6.3) — and on the host's side of that line there is still one publication per container, on
`127.0.0.1`, allocated and persisted exactly as above, with the same uid-matched accept set (§7.6).

**A `via: tunnel` `needs:` entry allocates nothing.** Its provider is another host's container,
reached at that host's published route hostname on `443` (§7.3), so there is no loopback
publication on this side of the edge to allocate, nothing to forward and nothing for §7.6 to
accept: the consumer's traffic leaves the host as any client's does.

### 7.5 Public ports are forwarded, never bound

A public port is a port the outside world uses. It becomes reachable only through a grant, and
a grant produces an address translation rule from the public port to the service's
publication:

```
net.ipv4.conf.<ingress-if>.route_localnet = 1  # set by soil sysctl, per interface
nat PREROUTING  -i <ingress-if> -p tcp --dport 80  -j DNAT --to-destination 127.0.0.1:<pub>
nat PREROUTING  -i <ingress-if> -p tcp --dport 443 -j DNAT --to-destination 127.0.0.1:<pub>
nat PREROUTING  -i <ingress-if> -p udp --dport 443 -j DNAT --to-destination 127.0.0.1:<pub>
```

**A TCP slot is a grant of a different target, not a second forwarding model.** The public
port is the slot entrypoint's port and the DNAT target is the edge's publication for that slot,
never the service's. The edge's Traefik TCP router then dials the service publication, so the
path is client -> Traefik -> container (ADR-0031). A slot claimed by a `tunnel` route gets no
public DNAT and no INPUT accept; cloudflared dials the slot on loopback and the edge dials the
service. A direct `[ports] open` grant on a TCP route's container is refused by the granting
verb and dropped with a warning by the renderer, because the publication is per container and
any port of it would bypass Traefik.

**There is no `POSTROUTING` masquerade, and adding one does nothing.** After the `PREROUTING`
translation the packet's destination is a local address, so it is delivered to `INPUT` and never
reaches `POSTROUTING`. On the way back, connection tracking unwinds the destination translation
and rewrites the reply's source to the public address the client dialled, so the reply leaves
with the source the client expects and is accepted. A rule of the form
`-o <ingress-if> -d 127.0.0.1 --dport <pub> -j MASQUERADE` matches **no packet in either
direction**: the forwarded packet is local, and the reply's destination is the client. A
loopback source is acceptable to an external client — the requirement to the contrary was
removed because it was a superstition, not a constraint, and a rule that claims to be
load-bearing and is not is worse than no rule at all.

Two things about a loopback destination are worth stating because they surprise operators:

- **The service sees the client's real address, not `127.0.0.1`.** `PREROUTING` DNAT rewrites the
  destination only, so the socket's peer is the original client. The edge therefore logs real
  client addresses, and any application that requires a loopback peer — a socket that refuses a
  non-loopback remote — needs a per-application `nat INPUT -d 127.0.0.1 -m conntrack --ctstate
  DNAT -j SNAT --to-source 127.0.0.1`. That is an operator workaround for one application, not
  part of the design, and it collapses every client onto one source address, so the edge's logs
  stop identifying who called.
- **`route_localnet` is the whole requirement.** Without it the kernel treats a packet addressed
  to `127.0.0.1` arriving on a non-loopback interface as a martian and drops it. With it, the
  routing decision succeeds and the packet is delivered locally.

**No service ever binds a non-loopback address**, and there is no such thing as a "private"
versus "public" bind. A granted port that is not one of the edge's is forwarded by the mutator
in `50-services.conf`, under the `firewall` lock. A port the manifest requested and the admin
has not granted is simply not forwarded, which is what "pending" means.

`route_localnet` is scoped to the ingress interface, which resolves from
the default route and is overridable as `host.interface`.

**`REDIRECT` does not work here.** `redirect` rewrites the destination to the incoming
interface's own address, and the edge only listens on loopback, so nothing would be there.
Only `DNAT` with an explicit loopback destination is correct.

Those three are the **edge's** forwarded ports, and they are the only ports the edge's
entrypoint answers on: 80/tcp for the redirect and the ACME HTTP-01 challenge, 443/tcp for TLS,
and 443/udp for HTTP/3 from the same entrypoint, whose absence costs nothing. A granted port
belonging to another service is a fourth kind of rule, in a different file, and the long list of
"common ports" is almost entirely services reached from the inside, which is a publication and
needs no forwarding rule at all.

Two consequences an operator must know. Locally generated traffic does not traverse
`PREROUTING`, so a health check, a smoke test or the structural verification **must** target
`127.0.0.1:<publication>` and not the public name. And there is no hairpin translation, so
another machine on a local network cannot reach the box by its public name.

The edge's API and dashboard are a control surface, not ingress: published on loopback,
restricted in `OUTPUT` to `host.admin_user`, and never forwarded. The `api` publication is
recognised by the record's `control_surface` flag, not by the publication's name, so an
application whose own service is called `api` keeps the ordinary grants. (With
`[edge] dashboard = "tunnel"` the dashboard is exposed only on the TLS `warpsecure` entrypoint at
`traefik.<tunnel_domain>`, never on the forwarded `web`/`websecure` entrypoints, and
`traefik.<tunnel_domain>` is reserved: no service route may claim it, and `roots sync` refuses a
collision. guarden does not verify Cloudflare-side protection: any WARP-enrolled client reaches it
unless the operator configures Access or a Gateway policy for that host in the Cloudflare
dashboard. The default is `off`.) Under a remotely managed tunnel the ingress rows described here
are not applied; §7.3 states what carries private traffic instead.

**Cloudflare hostnames, routes and Access policies are the operator's.**
A route may still carry `cloudflare`/`access` for one compatibility cycle; the parser accepts
them, writes one `warning:`, and ignores them. Every tunnel route is rendered as a normal
cloudflared ingress row with `noTLSVerify` and `httpHostHeader`; guarden creates no DNS record,
hostname route or Access application and holds no Cloudflare API token for route exposure, so
cloudflared no longer validates an Access JWT at the origin. Private hostname protection is
configured in the Cloudflare dashboard (WARP baseline, or Access/Gateway policies), and
`weedr share` is a separate time-bounded-grant feature with its own `[share]` token.
The root-managed fenced `/etc/hosts` block is active private-name resolution, converged by
root `weedr hosts sync` (and by every `roots sync` caller and the `guarden-hosts.path` watcher).

### 7.6 Isolation between services

Two layers, and both are real, with their exact limits stated.

**The loopback is closed by default, and the publications are the only way in.** Because pasta
maps the gateway (§7.1), **any** container can otherwise reach **any** host loopback port
through the alias — `sshd` on 22, a database the operator runs by hand, anything. So the
rendered set in `OUTPUT` is a **default deny on the whole of loopback for every service uid**,
with the accept rules above it. Order is the whole of it: accepts first, then one drop.

```
filter OUTPUT
  -A OUTPUT -j guarden-svc

filter guarden-svc                                   # 50-services.conf
  ... bind policing: a squatter's reply on a publication is logged and dropped ...
  -A guarden-svc -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  -A guarden-svc -d 127.0.0.1 -p tcp -m owner --uid-owner 0 -j ACCEPT
  -A guarden-svc -d 127.0.0.53 -p udp --dport 53 -m owner --uid-owner <service-uid> -j ACCEPT
  -A guarden-svc -d 127.0.0.53 -p tcp --dport 53 -m owner --uid-owner <service-uid> -j ACCEPT
  ... one pair per service uid, plus root's pair ...
  -A guarden-svc -d 127.0.0.53 -p udp --dport 53 -m owner --uid-owner 0 -j ACCEPT
  -A guarden-svc -d 127.0.0.53 -p tcp --dport 53 -m owner --uid-owner 0 -j ACCEPT
  ... root's pair, for the host's own name lookups ...
  -A guarden-svc -s 127.0.0.53 -p udp --sport 53 -j ACCEPT
  -A guarden-svc -s 127.0.0.53 -p tcp --sport 53 -j ACCEPT
  ... the reply to those queries, source-address matched with NO owner match ...
  -A guarden-svc -j guarden-svc-<name>                # one per registered service
  ... tunnel accepts, then granted firewall rules ...
  -A guarden-svc -d 127.0.0.0/8 -j DROP               # always the last rule

filter guarden-svc-<name>                            # services/<name>.conf
  -A guarden-svc-<name> -d 127.0.0.1 -p tcp --dport <pub> -m owner --uid-owner <allowed-uid> -j ACCEPT
  ... one per (publication, allowed uid) ...
```

**The per-service chain is where the accepts live, and the deny is not in it.** `guarden-svc`
enters every service's chain with a jump above the single `DROP`; a jump that matches nothing
returns to the next rule, and an `ACCEPT` in the sub-chain ends the traversal as an accept. So
every accept is evaluated before the deny by the shape of the graph rather than by the renderer
keeping a line-ordering convention. The chain is `guarden-svc-<name>` unless that would exceed
iptables' 28-character chain-name limit, in which case it is a stable `gsvc-<sha256 prefix>`
alias, so render and reload agree on the name.

**A TCP slot adds accepts and no new chain.** For a `tunnel` TCP claim the cloudflared uid is accepted on the *edge's* slot publication (so it reaches Traefik) and the edge uid is accepted on the service publication (so Traefik reaches the container); the tunnel uid gets no direct accept on the service publication, unlike an HTTP tunnel route, because that would bypass Traefik. For an `edge` TCP claim the public DNAT and INPUT accept are the grant's, and the edge uid's accept on the service publication is the same one every edge route gets.

**There is no interface match, and `-o lo` was removed from this example as
redundant rather than as a decision.** The kernel routes the whole of
`127.0.0.0/8` locally — `ip route get 127.0.0.1` answers `local 127.0.0.1 dev lo` —
so a destination in that network is only ever reachable over loopback, and
naming the interface says the same thing twice. 
'o lo' -- src/guarden/firewall.py` returns nothing, and an assertion that `50-
services.conf` carries `-o lo` was checking a property the code has never had.

**The final rule matches no uid at all.**
`-m owner --uid-owner <every-service-uid>` on it, which meant a uid that is not a service user —
`guarden` itself, `hose`, an operator's own shell, a package's system user, anything on the box —
matched nothing and, under a default `ACCEPT` policy, reached every publication and `sshd`. A
default deny that enumerates who it applies to is not a default deny. The accepts carry the owner
match because they are the only place a uid is named; the deny carries none because it is the
rule that needs no exceptions.

The accept set is the same one each publication already had, unchanged: the edge's uid for every
route publication, a consumer's uid for each edge it declared, `host.admin_user` for the edge's
API, and for a granted public port the service itself, its declared consumers and the admin
(§7.4). The service's **own** publication is in the set, or a service could not be reached by
the edge that is supposed to reach it.

**The host's own stub resolver is the one destination that is not a publication, and it is
rendered as an accept like every other.** systemd-resolved's stub listens on `127.0.0.53`
port 53, over **both** protocols, so a service uid carries two accepts for it — `udp` and
`tcp` — exactly as it carries an accept per publication, with the same owner match and above
the same deny. **The address is `127.0.0.53` and never `127.0.0.0/8`**, and the port is 53 and
nothing else, so every other loopback destination and every other port on that one are still
refused. The uid set is the service uids **and root**, and nothing else: the rule cannot be
widened by a manifest, an `overrides.toml`, a module or a poke, and there is no key that adds
one. It is drawn from guarden's knowledge of what the host runs rather than from
configuration, so it is not the `[loopback] allow` table the firewall rules removed — see
§7.7 for that distinction, which is the whole of what makes this rule safe to render
unconditionally.

**Root is in that uid set, beside the service uids and not as one of them.** The uid set is
the registry's service uids plus **root**, and root's presence is decided rather than
incidental: it was a side effect of where the list came from until it was asked
directly. **Root receives the same two owner-matched accepts — `udp` and `tcp`, the same
address, the same port — and the deny no longer refuses root's query to the resolver.**

Three things carry the answer, and each is a fact about the design rather than a
preference.

- **The lookup is on the path, and the deny was on the path.** `/etc/resolv.conf` names
  `127.0.0.53`, so **every** name lookup on the host is a loopback packet *before* any
  outbound packet exists — the outbound packet is untouched by the deny, but the lookup
  that precedes it is not, and the stub is inside `127.0.0.0/8`. So `soil packages`'s
  `apt-get update` and `soil install`'s pinned-artefact fetch, both of which resolve a
  host name as root, met the deny.
- **And the refusal was invisible where it cost the most.** Measured on a converged host:
  root's `getent hosts <name>` exits 2, root's `curl <url>` exits 6, and
  `apt-get update` reports *"Temporary failure resolving archive.ubuntu.com"* **and
  still exits 0**. A host whose package index silently stopped refreshing reads as a host
  with an unreachable mirror, and the operator's next move is the wrong one.
- **Root already holds a broader exemption on this chain.** The operator's shell reaches
  every publication (`mod owner uid-owner 0 daddr 127.0.0.1 proto tcp jump ACCEPT;`), so
  uid 0 is not outside the loopback deny — it is inside it with a named exception. The
  question was therefore never "may root use the loopback" but "may root ask the stub a
  question", and the marginal fact of the resolver accept is **a second address and the udp
  half of a protocol pair**, for a uid that already holds every TCP port on `127.0.0.1`.
  **And because the deny names no uid, uid 0's accept list is the whole of root's loopback
  policy** — which is why it is short and enumerated rather than broad.

**The accept is drawn from the host's own knowledge and from no configuration, exactly as
the service set is.** No key adds one, no key removes one, and no address an operator may
substitute — so this is not a second way to grant a destination beside the publication
set.

**The reply carries no owner match, and that is not a widening.** The query leaves as the
service uid and is owner-matched; the answer is generated by systemd-resolved itself, so no
owner rule can fire on it — and because both endpoints are local the reply is locally
generated and crosses `OUTPUT` before delivery, where the same deny would drop it. So two
accepts with **no owner match**: source `127.0.0.53`, source port 53, both protocols, and
nothing else. Only the resolver holds that address and port, a loopback source is not
forgeable from a service uid, and neither accept names a uid, a port range, or a destination
beyond the resolver's own — the same closed shape the uid-matched accepts have.

**A creation reaches this render whenever the host holds a set at all.** The set is
`50-services.conf` plus the per-service files under `services/`, so a service that brings only
its uid still has to be in it before anything of it starts: `weedr service create` renders when
`50-services.conf` exists even if the firewall unit is not installed, because other verbs
(`weedr port open`, a granted rule) write that file unconditionally and the `soil firewall
--apply` which first installs the unit loads whatever the set holds — a uid absent from it
would meet the deny from the moment it does. While the host holds neither the file nor the
unit there is no set to be missing from, and the first render reads the whole registry anyway.

**This is what the deny must not be confused with.** The drop is on `-d 127.0.0.0/8`, and
it does not touch outbound traffic: a package update, a git fetch and a call to the outside
world leave on the real interface and are unaffected. **It did touch name resolution, and an
this document claimed it did not.** The claim rested on pasta's exclusion
of its DNS forward from the loopback mapping ("traffic identified as DNS, originally directed
to the `--map-host-loopback` address … is not translated to loopback, but rather handled in the
same way as if specified as `--dns-forward`"), and that is true — **of traffic from inside a
container.** `podman pull` is not inside a container: it runs on the host as the service user,
the packet leaves through `OUTPUT`, `OUTPUT` jumps to `guarden-svc`, and the deny is on
`127.0.0.0/8`, which contains the resolver. Measured on a real machine by reading the deny's
own packet counter across one UDP send from a service uid to `127.0.0.53:53`:

```
DENY_COUNTER_BEFORE=0
DENY_COUNTER_AFTER=1
```

So the resolver was unreachable from every service uid and **no first deploy of a new
workload could complete**, which is a much larger claim than the sentence it replaced was.
The blanket-drop justification — that it "would break name resolution and package updates" —
was right about name resolution and **wrong about package updates, in a way this
document itself got wrong afterwards**: package updates are outbound and the outbound
*packet* is untouched, but the **name lookup that precedes it** is a loopback packet to
the stub, so `apt-get update` as root could not resolve a mirror. Measured on a converged
host with the deny in force: `apt-get update` reports *"Temporary failure resolving
archive.ubuntu.com"* **and still exits 0** — a host whose package index silently stopped
refreshing reads as a host with an unreachable mirror. This was measured, and the
resolver's accept for root is the answer; the claim about the outbound packet surviving on
its own was the error, and it is the same error the blanket drop made one layer up. The
claim survived as long as it did because nobody ran `iptables -S`; `docs/sysadmin.md` used to say
the firewall files were ferm source and that `iptables -S` "shows you nothing", which is not
true.

**There is no `[loopback] allow` table, and the reason is the rule, not the name.** A key whose
whole content is "this destination" is a second way to grant a destination beside the publication
set, and two ways to grant one thing are two ways for it to be wrong. §7.7's `[firewall] allow`
is not that: it names rules a repository asked for by name and carries no destination of its own,
so it cannot become a way to reach a loopback port without somebody typing that rule in full.
**Nor is the stub resolver's accept above:** it is one destination guarden derives from the host
it is running on, and adding a second one is a change to the code and to this spec rather than a
key an admin fills in.

**A service that needs a host loopback port which is not a publication should make that daemon a
service**, and that stays the default answer. It is a default rather than a prohibition now,
because §7.7 exists: an admin may grant a service the rule text that opens one, and the rule it
grants is a grant of the same authority class as `weedr port open` — root, made by hand, on no
sudoers rule. The honest cost is one line, and it belongs here rather than in a footnote: a
granted rule is rendered above the default deny, so a rule that matches `-o lo` and accepts
**does** reopen loopback for exactly the match it names, and the default deny stays last rather
than stopping it. Nothing else about the loopback posture changes — the deny is still the last
line of the chain, the accepts are still the ones guarden renders from the registries, and the
renderer still owns all of them.

The owner match is **not** used in `INPUT`. A forwarded packet has no socket, so an owner
match there is unreliable and the edge's traffic would be dropped. `INPUT` accepts the
published ports plainly; the uid restriction happens in `OUTPUT`, where it works.

The rules are rendered in full from the union of all grants, all allocations and every granted
firewall rule (§7.7) — one set, so deduplication is a property of it and needs no mechanism —
written atomically, and the diff against the installed set is printed before installation, all
under the `firewall` lock.

Every rule is IPv4, because `soil` disables IPv6. An operator who re-enables it is outside the
design, and `weedr service list` says so.

### 7.7 A service may ask for a firewall rule, and only an admin may install one

Almost everything a service needs is the edge: `routes:` publish it over HTTPS and the kernel
forwards 80/tcp, 443/tcp and 443/udp to the edge, and a service whose whole outside life is HTTP
never touches this section. What is left is the service the edge cannot speak for — a WireGuard
endpoint, a full node's peer port, a protocol from a source range the operator wants to name
rather than imply. A manifest may **ask** for those rules and an admin may **install** them, and
that is the whole of the model: the request is repository input and has no effect at all, and the
grant is a root-owned verb on no sudoers rule.

**A request.** A `firewall:` block in the manifest (§4), one entry per rule, each with a `name`
that is unique within the manifest, a `chain`, and the `rule` line itself:

```yaml
firewall:  # firewall rules this service asks for; none is installed
  - name: wireguard-peer  # the grant names this, and it must be stable in the repo
  chain: guarden-svc  # one of guarden's own chains; the default, and today the only
  rule: "-p udp --dport 51820 -j ACCEPT"
```

The `rule` is **one iptables-shaped rule line**, which is the dialect ferm emits and the dialect
`iptables-save` prints back, so a request can be read against the running ruleset without knowing
ferm's stanza syntax. It matches `^-` followed by option tokens and exactly one `-j` or `-g`
target; the pattern is **closed** rather than a list of prohibitions, for the same reason
`host:` is (§4): an open rule shape is an open grant shape.

A request is **purely additive, and that is enforced by the shape and not by a rule that checks
for badness.** A request may add a rule to a chain guarden owns. It may not open, close, rename
or flush a chain or a table, may not set a policy on one, and may not jump to a chain guarden does
not render. Anything of that shape is exit `2` naming the rule and the key. The chains that may
be named are a **closed set** — `guarden-svc` today, the chain guarden owns and jumps to from
`filter OUTPUT` — and growing that set is a change to this spec rather than a configuration
change. So a repository can widen the rule set by one line and only by one line, and it can never
remove a rule guarden rendered, reorder one, or take the policy of a chain away from guarden.

**A grant.** `weedr firewall open <name> <rule-name>` adds the rule's name to
`/etc/guarden/services/<name>/overrides.toml`:

```toml
[firewall]
allow = ["wireguard-peer"]  # requested rule names the admin has agreed to install
```

and renders the firewall set whole, prints the diff, and installs it, all under the `firewall`
lock, exactly as `weedr port open` does. `weedr firewall close <name> <rule-name>` removes it and
re-renders the same way. A rule no manifest requested **may not be granted at all** — exit `2`
naming the `firewall:` entry it would have to be — because the manifest asks and the admin
decides, and a grant with no request behind it is an admin typing firewall text into a file
nobody will later find the counterpart of.

**A granted rule is a grant of root firewall authority, and it is priced like one.** It is not on
any sudoers rule, it is not a flag on a verb that is, and `weedr service ingest` cannot reach it,
so a poke leaves every requested rule pending and says so in the push's log the way it says so for
a pending port. What an admin is agreeing to is one rule line, not a service's intentions: the
grant is the rule, and a rule that matches more than its author expected matches more than they
expected. That is the honest limit and it is stated in `SECURITY.md` §2.5 and §7.7 rather
than discovered.

**Where it lands.** guarden's own accepts first — the per-publication accepts and the stub
resolver's (§7.6) — then the granted rules, then the single default deny — **last**, always.
Position is guarden's and not the request's: a request carries no
position field, so a grant can never be rendered into a part of the chain where the default deny
has already matched, and the invariant that every accept precedes the single deny survives a
grant. **A grant may not replace the resolver's accept either**, because the resolver's accepts
are rendered from the host rather than asked for and are in the set whatever any manifest says.

**Deduplication is by content, and the count is by name.** Two services whose manifests ask for
the same rule line produce **one** rule in `50-services.conf`, carrying the names of both, because
the render is a pure function of a set (§7.6) and a set has no duplicates. The two grants are
independent: `weedr firewall close` on one service leaves the rule while the other service still
asks for it, and the rule disappears when the last one closes. The count is by name, the same
shape as `[[switches]]`'s by module name (§6.2) — but a firewall grant is an installed rule and
its count decides whether the rule is removed, while a switch is metadata and its count decides
only whether a warning is printed. It is why `weedr firewall list` reports a rule once with every
service behind it rather than once per service.

**`weedr firewall list` is the inventory, and it answers two questions at once.**

```sh
weedr firewall list  # every rule, installed or pending, and who asked for it
weedr firewall list --json
```

```
RULE  CHAIN  STATE  SERVICES
-p udp --dport 51820 -j ACCEPT  guarden-svc  installed  wireguard-staging, wireguard-production
-p tcp --dport 22 -j ACCEPT  guarden-svc  pending  myapp-staging
```

`--json` reports `rules` — one object per **rule text after deduplication**, each with `rule`,
`chain`, `file` (the ferm file it is installed in), `granted` (bool), and `requested_by`, a list
of `{ service, name }`. It is a read of the registries and the overrides, both `root:guarden`, so
it needs no privilege a `guarden` program lacks and it **is** on the `guarden` sudoers rule
(§6.6) beside `weedr port list`; a deploy can therefore report a pending rule request the same way
it reports a pending port. It is not on `hose`'s rule, for the reason `weedr service list` is not:
a poke learns which projects exist and nothing about the host's rule set.

**Removal.** `weedr service remove <name>` drops that service's grants with its
`overrides.toml` and re-renders, so a rule it alone was holding leaves the ruleset. A removed
service's rule is neither orphaned nor silently kept: the grant file goes with the service
(§5.3), and the mutator is the only writer of the `[firewall]` table in it.

**A module grants nothing here either.** `module.toml` (§3.6) declares no rule, and `weedr
module add` installs a module's services with their requests **pending**, exactly as a poke's
services are. A module's service may ask for a rule in its shipped manifest; an admin installs it
with `weedr firewall open` like any other, and removing the module leaves nothing granted to
remove.

---

## 8. State, snapshots, lineage

### 8.1 Volumes and soil's canonical values

Every declared volume, `state` or `bulk`, is a btrfs subvolume owned by the service user. A
`state` volume also has a snapper configuration named `<service>-<volume>`; on an instance
track, `<service>-<escaped-ref>-<volume>`. A `bulk` volume
has none, is never snapshotted, is never a fork or rollback source, and is created empty by a
fork.

**A `state` volume's data lives one level down, in `state/<vol>/data/`, and that is what the
container mounts**. The subvolume is still the volume — it is what snapper snapshots
and what the configuration owns — and the payload directory is inside it.

**Why the data is not at the subvolume's root.** snapper puts its own `.snapshots` directory
**inside** the subvolume it owns, `0750 root:root`, and the container is rootless: its `uid 0`
is the *service* uid through `/etc/subuid`, so it cannot chown a directory owned by the real
host root. Every image whose entrypoint runs `chown -R` over its data directory therefore fails
against a `state` volume — the stock `postgres` image among them, and with it `mariadb`,
`mysql` and `elasticsearch` — and the failure is structural rather than a race, because the
volume always carries snapper's root-owned subtree.

**So the container never sees `.snapshots` at all**: what it mounts is the payload, and
`.snapshots` is the payload's *sibling*, not its child. The image's own data path lands inside
the payload, so **the image's convention wins and guarden's layout makes room for it**: the
repository's mount target is unchanged and no environment value has to be set.

**A `bulk` volume has no payload directory and is mounted from the subvolume itself**, because
it carries no snapper configuration and therefore no `.snapshots` subtree to keep out of the
way. The decision changes only `state` volumes, and a rule that changed every volume would be a
rule about a problem only `state` has.

**Guarden does not move the data down a level, and a volume whose data is at the root is
refused.** A move renames live data under a running process, it cannot skip `.snapshots`
without a second rule, and it is not atomic across a service's several volumes. So the mutator
refuses with one line, naming the service, the volume, the payload directory and the work,
and it changes nothing: **the volume starts EMPTY and the operator moves the data across
deliberately** — the same rule as for a newly declared volume, below. The refusal is exit `1`
(the host is not in the state the request assumed) and not `2`.

**`weedr service start` asks the same question and answers with the same line**, because a
service deployed before this change carries a volume with its data at the root and the start is
the operator's way out of that: without the check they meet the image's own chown error in a
container's log instead of a line naming the volume and the work. The check is the mutator's
own function, so the two answers cannot drift apart.

**A volume is what makes a service's data durable, and a service that keeps data declares
one.** A container that mounts no declared volume keeps its data in **podman's anonymous
volume** for whatever path the image declares, and podman's garbage collector removes that
volume when the container is recreated — so the data does not survive a re-ingest, a restart
or an image rebuild, and nothing on the box says so, because the volume was never a thing
anybody named. A declared volume is a subvolume under the service's own tree, and the
collector never touches it. The rule that follows from this is in §4: **a manifest that
provides the `db` kind declares a volume or is refused**, because guarden writes into a `db`
provider itself (§5.3 step 10) and that write is to a data directory. The refusal is on a
repository's **declaration** (§4's scope), so a service already installed keeps running and
keeps its data as it is until the next `ingest` or `add` declares the volume — which is the
point: the diagnostic belongs to the declaration that would fix it.

**A declared volume is a NEW, EMPTY subvolume, and a service that already had its data
somewhere else does not get that data moved.** The re-ingest that adds the declaration creates
the subvolume and mounts it; whatever was in the anonymous volume stays in the anonymous
volume, and podman's collector still takes it. So the operator moves the data across
deliberately — a dump and a restore, or a copy — and the declaration only makes the *next*
write durable. A refusal that names the declaration and says nothing about that is a
refusal that leaves the operator believing the data followed the change.

**A configuration's name is opaque, and nothing parses it.** Workload names and volume names may
both contain `-`, so `<service>-<volume>` cannot be decomposed back into its parts, and code
that tried would be wrong for any service named `my-app`. `soil storage` therefore never reads
the track out of the name: it reads `registry/<name>.toml`, which records the service's
`environment` as a field, and takes `free_limit` and `keep_last` from the environment table row
for that field.

**The skip rule is narrower than "a name I do not recognise".** It has exactly three cases and no
others, because a rule that skips whatever it does not recognise silently drops configurations the
operator owns:

- **A service's configuration** — the name matches a registry entry, so the track is read from the
  registry and the retention values come from that track.
- **`root`**, the host's own, and the only one. `/home` is **not** among them: it is a directory
  inside `@` rather than a subvolume of its own, and snapper snapshots a subvolume, so a
  configuration for `/home` could not be created on this layout at all. It is converged with the
  **fixed set only** — `EMPTY_PRE_POST_CLEANUP`, `NUMBER_MIN_AGE`, `NUMBER_CLEANUP`,
  `TIMELINE_CLEANUP` — and **no ladder value and no `FREE_LIMIT` is written for it**, because no
  track owns it and there is no track to read a default from. Its ladder is left as the
  distribution shipped it. Nothing snapshots it on a schedule, so its limits govern only what a
  human gets who runs `snapper` by hand there, and that is a human's own housekeeping rather than
  a policy guarden owns. An earlier revision applied the skip rule to the host's configurations
  as well, which meant every `soil storage --apply` emitted two warnings and never converged the
  host at all.
- **Anything else** is a configuration guarden did not create, so it is **skipped with a
  `warning:` line naming it** and left byte-for-byte alone. This is the "every configuration it
  can see" in the phase description, and "can see" is doing the work: seeing means a name that
  either matches a registry entry or is `root`.

**The layout's third subvolume is not a configuration case at all.** `/tmp` is mounted from
`@tmp` and carries **no snapper configuration**, because `/tmp` is volatile data that is not to
be snapshotted: there is no `TIMELINE_LIMIT_*` value that governs it, no cleanup algorithm, and
nothing that would roll it back. The phase verifies that rather than assuming it — `snapper
list-configs` names every configuration and the subvolume it is for, so a configuration whose
subvolume is `/tmp` is one that would give `/tmp` a ladder whatever the phase did or did not
write. guarden creates no configuration for `/tmp`, and a configuration that appeared there
anyway is not guarden's to remove.

A configuration for a **removed** service is the case that matters most, and it is the second
branch: `weedr service remove` deletes the service's `state` subvolumes, and `soil storage` is
what removes their snapper configurations. They are gone before the next `soil storage --apply`
runs, so there is no stale configuration to skip.

`soil storage` converges this fixed set of values into **every** configuration it can see and
rewrites nothing else in them — **and a configuration is created with the same set**:
`weedr service ingest` writes each state volume's configuration from the identical list
(`volumes.canonical_values`), so a service is never live with a value `soil storage` would have
to come along later and change. The two lists are held to each other by `t30-create`'s pins on
the create-time values and `t20-storage`'s on the converged ones:

| key | value | why |
|---|---|---|
| `EMPTY_PRE_POST_CLEANUP` | `no` | guarden only creates `single` snapshots, so the empty-pre/post cleaner has no pre/post pair to act on and disabling it costs nothing — which is the reason, and it holds whatever that cleaner does with marked snapshots |
| `NUMBER_MIN_AGE` | `3600` | in **seconds**, snapper's unit for this key, and the reason is so that a brand-new snapshot cannot be reaped before the reconciler has seen it |
| `NUMBER_CLEANUP` | `yes` | snapper prunes; guarden never deletes |
| `TIMELINE_CLEANUP` | `yes` | so the nightly schedule is snapper's own |
| `TIMELINE_CREATE` | `no` | snapper's default is `yes`, which lets the distribution's `snapper-timeline.timer` take snapshots **guarden never made** — hourly, on every configuration it can see. guarden's own snapshots are the only ones the design has, and one such uninvited snapshot is what turned a service-tree chown's walk into an EROFS (measured); the cleanup half of the timeline mechanism is wanted, the creation half is not |
| `TIMELINE_LIMIT_HOURLY` | `0` | guarden snapshots on a daily schedule, so an hourly bucket is the operator's to fill by hand |
| `TIMELINE_LIMIT_DAILY` | `0-<keep_last>` | from the track's `keep_last` |
| `TIMELINE_LIMIT_WEEKLY` | `0-4` | |
| `TIMELINE_LIMIT_MONTHLY` | `0-6` | |
| `TIMELINE_LIMIT_QUARTERLY` | `0-2` | |
| `TIMELINE_LIMIT_YEARLY` | `0` | |
| `NUMBER_LIMIT` | `2-10` | for the `number`-tagged snapshots only; a range, so the free-space pass has a floor |
| `NUMBER_LIMIT_IMPORTANT` | `8-12` | the **minimum** is what survives disk pressure; see §8.5 |
| `FREE_LIMIT` | from the volume's track `free_limit`, or its `overrides.toml` | snapper reads it as a **fraction of the whole filesystem** — a value above `1` is an absolute size instead, and snapper's own default is `0.2`, a fifth — and it is the free space that must **remain**: the number-cleaner starts deleting marked and unmarked snapshots when less than that much is free. The value is a TOML number and only a number: both readers refuse a quoted string rather than coercing it (§3.1), so the same value cannot be spelled two ways by two programs. So `0.10` means "prune once under a tenth of the filesystem remains free", which is the conservative end, and the shipped tracks put production tighter than staging |

The `TIMELINE_LIMIT_*` values are the volume's **ladder**: how many snapshots to keep per time
bucket, aged between buckets by snapper as they get older. A daily cadence fills the daily
bucket, and snapper moves those snapshots up into the weekly, monthly and quarterly buckets as
they age, so one nightly timer produces a full ladder rather than a flat window. A bare
`NUMBER_LIMIT` of ten, by contrast, keeps the newest ten whatever their age — about ten days
for a daily snapshotter, and no history at all beyond that.

`keep_last` and `free_limit` in a service's `overrides.toml` override the track's defaults.
Nothing in a manifest may set any of this. `soil storage --check` reports drift when any of
these values differs, which is the only way the retention policy is ever verified.

**`keep_last` is the daily bucket's maximum, and nothing else.** It is not a total, and setting
it to `0` does not mean "keep nothing": it makes `TIMELINE_LIMIT_DAILY` `0-0`, while the weekly,
monthly and quarterly buckets keep their shipped `0-4`, `0-6` and `0-2`. A staging or preview
volume with the shipped `keep_last = 0` therefore still retains up to **twelve** snapshots —
four weekly, six monthly, two quarterly — because those are the ones that have aged out of the
daily window. That is a defensible default for a low-priority track and a surprising one, so it
is stated here rather than left to be discovered: **an operator who wants a track to keep
nothing must set the weekly, monthly and quarterly limits as well, through `overrides.toml`, and
`soil storage --check` will then hold them there.** The alternative — making `keep_last = 0` a
shortcut for "no ladder" — would put a second way to express the same policy in the file, and
this document's whole position is that a second place to set a thing is a second place for it to
be wrong.

### 8.2 Snapshots

`weedr service snapshot <name>` creates, for each **state** volume, one snapper snapshot with
a timestamped description, and records the newest number per volume in the registry. `--all`
snapshots every service with a state volume, which is what the nightly timer uses. Bulk volumes
are skipped and the command says which ones.

There are two kinds of snapshot and they are tagged differently, because they are governed by
different mechanisms:

- **A routine snapshot** — what the nightly `--all` makes — is tagged `timeline`, and the
  volume's **ladder** decides how long it lives. These are the volume's history.
- **An on-demand snapshot** — a fork source, or an operator's "before the risky change" — is
  tagged `number`, and `NUMBER_LIMIT`, `NUMBER_LIMIT_IMPORTANT` and the marks decide. These are
  the ones a fork can be taken from, so they are the ones worth protecting.

**Snapper's subtree is snapper's, and every walk owes it an exception.** A snapshot is a
read-only btrfs subvolume, so any recursive operation over a path that can contain one —
`service._make_tree`'s chown walk over the service tree above all, and the removal paths that
follow it — skips any path with `.snapshots` among its parts (`paths.SNAPSHOTS`); a chown on a
snapshot is an EROFS and a `rmtree` cannot delete it, which is why the destructive paths delete
the snapper configuration first (`snapper delete-config` takes the subtree with it). Measured
2026-10-12, once in sixty runs, when the distribution's timeline timer had written a snapshot
no guarden path knew about.

`--tag` is not a flag. The kind follows from why the snapshot was taken, because that is what
determines who is allowed to delete it later.

It does **not** stop the service, does not lock, and does not wait. A btrfs subvolume snapshot
is atomic, so a clone is consistent as of that instant and the service's engine recovers from
it; nothing in guarden depends on which engine it is.

**`weedr service immutable <snapshot-id> <reason>` is the only way to escalate one snapshot, and
it does both halves in one call.** It sets `chattr +i` on the snapshot subvolume and writes
`[immutable]` in the provider's registry with the operator's reason. They have to be the same
verb: a flag set without a record is an escalation nobody can find later, and a record without a
flag is a lie. `weedr service mutable` clears the flag and the record together. The verb is
**root** and is not on any sudoers rule, because `chattr +i` needs `CAP_LINUX_IMMUTABLE` and
because this is an operator's decision about a production artifact.

**A pin is not the same thing, and conflating them was a defect.** `stakes pin` raises the
snapshot to `important=yes` under the number cleaner (§8.5), which is a *retention* effect the
cleaner respects up to a budget; `chattr +i` is a *deny* that no limit overrides and that aborts
the whole cleanup for its configuration. A runbook that told the operator to "record it as a pin"
was pointing at the weaker of the two and adding a side effect they had not asked for. The two
compose — pin a snapshot and make it immutable — but they are separate acts and each has its own
verb.

A service with several state volumes gets several snapshots in one operation. btrfs has no
atomic multi-subvolume primitive — one destination name and one source per ioctl — so the
volumes are individually consistent and may be microseconds apart. That is a cost the
particular service must judge: a configuration volume beside a bulk media library does not
care, two volumes that must agree byte for byte should not be snapshotted together.

Snapshot state is read with `snapper --machine-readable json --config <config> list`, because
JSON renders a snapshot's `userdata` as an object while CSV renders the whole map as one quoted
blob. The effective configuration is read back with `snapper get-config`, never by parsing the
file in `/etc/snapper/configs/`. Writes never use `--no-dbus`, because without the daemon there is
no inter-process coordination at all.

**Three facts about that read are normative, and all three are measured on snapper 0.10.6, the
version `soil packages` installs.** They are here because
an early implementation wrote the option after the command and expected a list, and every
reader written from it read nothing:

- **`--machine-readable` is a global option and precedes the command.** Written after `list` it
  is not an option of `list` at all, and the tool answers `Unknown option '--machine-readable'
  for command 'list'` and exits `1`. That is the shape behind a snapshot that was taken and
  cannot be read back, and nothing in the answer says which option was wrong.
- **The document is an object keyed by the configuration's name** — `{ "<config>": [ … ] }` — and
  not a list. A reader that expects a list has to treat the mismatch as a **failed** read rather
  than as an empty configuration, because §8.5 makes the two mean opposite things.
- **The first entry is `number 0`, and it is not a snapshot.** It is the live subvolume, described
  `current`, with an empty `date` and no `cleanup` tag; snapper issues snapshot numbers from `1`
  and its cleaners never consider `0`. Every figure computed from this read — total, marked,
  oldest, newest, the newest number, and every number a fork or a rollback addresses — is a figure
  about snapshots, so entry `0` is excluded. Counting it would report a configuration that has
  never been snapshotted as holding one, and one that holds one as holding two.

### 8.3 Lineage

Seeding is decided by the track and never by the manifest. Each track's environment table row
carries a `fork_from` field naming the track it forks from, and the shipped rows are:

| track | `fork_from` | meaning |
|---|---|---|
| `production` | `""` | starts empty |
| `staging` | `"production"` | the same workload's service in that track |
| `preview` | `"staging"` | the same workload's service in that track |

**A track is never recognised by its name.** `fork_from` is a field, so `preprod` forking from
`staging` is a row in `guarden.toml` and not a code change, and a track with a `fork_from` naming
a track that does not exist is exit `2` naming both. This table was previously keyed on
the literal words `production`, `staging` and `preview`, which contradicted §3.1's rule that
nothing in guarden branches on a track's name and meant the fourth track in the environment
table could not fork at all. A `fork_from` naming the track's own name is refused as a cycle.

`fork_from` may name a `kind = "slot"` or `kind = "instance"` track; the fork itself refuses an
instance source for a `state` volume, because an instance's volumes are not the service's (§8.4).

`--from` overrides, and names `<service>[@<timestamp>]`. There is no manifest key for this, and a
manifest containing one is refused by name.

Adding a service on a track that forks takes a snapshot of the source if it has none newer than
the target's recorded seed, then forks. The whole thing is one command, so a first `staging`
service does a fork and the call log shows it; a first `production` service does not, and the
call log shows no fork. A `preview` service forks from staging; the preview service itself is
created empty and its first instance does the fork, so the log shows the service created and
then the instance seeded.

### 8.4 Forks

`weedr service fork <target> [--from <source>[@<timestamp>]]`:

1. Validate the complete set: for every **state** volume of the target, resolve the source
  snapshot — the target's recorded `seed` for that volume, or the one at or before the
  `--from <service>@<timestamp>` time if one was given. **A number is never used to name a set,
  because a service with several state volumes has a different number in each configuration and
  no single number can mean the whole set.** If any volume resolves to nothing, exit `1` having
  changed nothing, naming that volume.
2. Pin the source snapshot for the duration, by creating its pin file.
3. Stop the target's units.
4. Move each target state subvolume aside to `<vol>.replaced.<timestamp>`.
5. For each state volume, create the clone: `btrfs subvolume snapshot <source-snapshot> <target>`,
  then clear the read-only flag, then set ownership to the target's user.
6. For each bulk volume, create an empty **subvolume** owned by the target's user, with no snapper
  configuration — a bulk volume is always a subvolume, in every path. A bulk volume is
  never cloned from a live volume: a copy as of an instant is not reproducible afterwards, and
  a fork that quietly produced different data on two targets would be worse than an empty one.
7. Record `seed` per state volume in the target's registry.
8. Start the target, and release the pin.
9. On any failure, move the replaced subvolumes back, start the target, release the pin, exit
  `1`. Nothing is left half-swapped.

The clone is copy-on-write, so the source is never written to and needs no writable buffer of
its own — the clone is the buffer. `btrfs property set <path> ro false` requires btrfs-progs
5.14 or later; the version is checked and reported, not worked around.

### 8.5 Retention

Pruning is snapper's. guarden never runs a delete loop and never calls `snapper delete`.

A snapshot that is still wanted is marked: `snapper -c <config> modify --cleanup-algorithm
number --userdata "important=yes, guarden=<referencing-service>" <number>`. Both halves matter
— the `number` cleaner reads only the `important` mark, and only snapshots tagged `number` are
its candidates.

`weedr pin sync` computes the desired mark for every snapshot from three sources and calls
`modify` only where reality differs:

1. every file in the pin directory is marked;
2. every snapshot named as a `seed` by any service's registry is marked;
3. nothing. The ladder governs routine snapshots and `keep_last` is its daily bucket, so the
  reconciler never marks one; a mark is only ever about an on-demand snapshot.

It adds before it removes, it is idempotent, and if its state cannot be read it stops rather
than clearing anything. A snapshot's `guarden=` key names the service that wants it, so a human
reading `snapper list` can see why, and a mark written by something else is distinguishable.

**A mark is a priority with a budget, not a promise.** `NUMBER_LIMIT_IMPORTANT` is a min-max
range, and the free-space pressure pass keeps up to the *minimum*. Under genuine disk pressure
marked snapshots are reaped, oldest first. This is accepted: it only happens when the disk is
nearly full, which is the signal worth having, and the floor is a number the operator chooses.

The mark governs the **number**-tagged snapshots. The routine history is governed by the
**ladder**, which is the right home for a retention count: `keep_last` is the daily bucket's
maximum, so `keep_last = 7` on a production volume means seven daily snapshots aged up into the
weekly, monthly and quarterly buckets — a bounded, spread-out history rather than a flat window
of the newest few. The ladder's ranges are likewise bounded by the same pressure pass, so no
retention promise here is absolute, and the runbook says so.

`weedr service snapshot` never marks a snapshot, because a routine snapshot is not a fork
source. A fork takes a snapshot if the source has none newer than the target's recorded seed,
and that snapshot is `number`-tagged precisely so the mark can protect it.

The lock exists because snapper takes none that `modify` participates in. Its per-config lock
lives in the daemon, is advisory, is released when a client disconnects, and is not checked by
the method behind `modify`; the cleaner takes one reference to the snapshot list and reuses it
across all three passes, so a mark written during a running cleanup is lost silently. And
`snapper list` holds the config lock for its whole duration, so a reconciler that lists in a
loop can stall cleanup. So `soil` disables the packaged cleanup timer and installs one that,
together with the reconciler, takes `/run/guarden/locks/snapshots.lock`.

The escalation, per snapshot, by operator decision, recorded with its reason in the registry:
`chattr +i` on the snapshot's subvolume. The btrfs delete ioctl checks the victim inode for
immutability and returns `EPERM`, which no snapper limit overrides, and btrfs does not inherit
immutability so a fork still works. It is an escalation rather than the default because
snapper's cleaner has no per-item error handling: the first candidate it cannot delete aborts
that configuration's whole cleanup for that run. It is a deny, not a keep-N. `chattr -i`
restores normal pruning.

Read-only is **not** a pin. The cleaners never consult it, and every snapper btrfs snapshot is
read-only by default. It is used after a fork to confirm the clone's flag was cleared.

### 8.6 Rollback

**`--to` takes a timestamp, not a snapshot number, and that is the fix rather than a
restriction.** A service with several `state` volumes has a *different* snapper number in each
of their configurations, so there is no single number that names a set — `--to 41` is 41 in
`data` and something else entirely in `cache`, and choosing which reading was intended was
guesswork. The volumes are snapshotted together, microseconds apart (§8.2), so **a time selects
a consistent set**: the mutator takes, for each `state` volume, the newest snapshot at or before
that time, and refuses the whole operation with exit `1` naming any volume that has none. That is
also the operator's actual mental model — "back to yesterday" — and it cannot be half-resolved.

A single snapshot is still individually addressable, and nothing is lost: the pin syntax
`myapp-production:data@41` names one snapshot of one volume exactly (§6.8), and an operator who
means a specific number reads it with `weedr service list --json` and rolls back to the
timestamp that snapshot carries.

`weedr service rollback <name[/ref]> --to <timestamp>` validates the complete set as in §8.4,
stops the service, replaces each state volume with a clone of that snapshot, and starts it.
Refused outright on a track with `gated = true`, with no flag that overrides it — the verb is not
on the `guarden` sudoers rule at all, so this is a refusal an operator can only lift by
conceding, in their own judgement, that rolling back production is the wrong next action.
Rollback restores data only: units, credentials and
configuration come from the manifest, so after rolling back a database, redeploy the service
too if the application schema also moved.

### 8.7 Swapfile

The host carries one swapfile on a dedicated btrfs subvolume at `/var/lib/guarden/swap`
(`paths.SWAP`), with compression disabled on the subvolume (`btrfs property set compression none`).
One inode cannot carry both `NOCOMPRESS` and `NOCOW` (the kernel refuses the combination), which is why compression lives on the subvolume and NOCOW on the file; a new file inherits the subvolume's no-compress flag (`m`), so `chattr -m` must clear it before `chattr +C`. `soil storage` provisions the subvolume and the swapfile idempotently: the size is tiered by RAM (≤ 64 GiB: 2×; ≤ 128 GiB: 1×; > 128 GiB: ½×, rounded up, whole GiB), capped by the root-owned `[swap] max_gib` when present (`size_gib = min(tier, max_gib)`; absent = RAM tier). The swapfile is created non-sparsely with
`fallocate`, gets `chattr -m` then `chattr +C` on the file before allocation (clearing the
inherited no-compress flag before setting NOCOW), is `chmod 0600`/`mkswap`/`swapon`, and `truncate`
is wrong because `swapon` refuses a sparse file. Its
fstab entry is written under the `swap-fstab` lock. An active swapfile is never overwritten on
size drift; an inactive or absent one is replaced in place. The harness sets a small test `max_gib` — `cmd_provision` adds it to the golden's `guarden.toml` unless the `[swap]` table is already present, and the harness's `seed` adds it to a suite's unless the `[swap]` table is already present — because its disk is smaller than the tier.

---

## 9. Previews

A track with `kind = "instance"` holds one service per workload and one instance per ref. Its
`cap` bounds concurrent instances **per service**, which is per workload and environment. When
a create would exceed it, the oldest instance is removed **before** the new one is created, so
the cap is never briefly exceeded and a failure during creation cannot leave the count above
it. The `preview-cap` lock is held across counting, the eviction **and the new instance's
registry entry**, so the count can never be observed mid-flight.

A manual redeploy does not make an instance newer; the ordering is a property of creation and
cannot be gamed by redeploying.

Route hosts for an instance are a **path prefix** on its service's final host:
`<track host_prefix><base host>/<ref>` (§4). For the preview track's `preview.` prefix and a
base host `example.com` that is `preview.example.com/<ref>`; a base host `web` is
`preview.web/<ref>`. All instances of one service share its final host, which means no
wildcard certificate, no per-ref DNS and no per-ref public port. `tunnel_domain` does not
participate in preview host allocation.

The service's own allocated host is `preview.example.com` (or `preview.web` for base host
`web`), recorded in `[route_hosts]`, and each instance adds its ref as a path prefix on that
one host.

---

## 10. Precedence

Exactly one rule, applied in this order, and nothing else overrides anything:

1. The manifest declares what a service is made of: its containers, its volumes, its edges, the
  public ports it *asks* for, the firewall rules it *asks* for, its routes, its widgets, the
  shape of its secrets.
2. `overrides.toml`, root-owned, is the admin's grant surface: it grants, widens or sets what
  the closed table set in §3.3 names, and nothing outside that set is overridable.
3. `guarden.toml`, root-owned, decides the environment set and the host's policy: route host
  prefixes, the credential gate, resource weights, retention defaults, ingress, the module
  set, the admin user.
4. `projects.toml`, root-owned, decides which tracks a ref may deploy to.

A repository cannot widen any of 2, 3 or 4. Routes, host entries, edge definitions, volumes and
the unit source are the repository's and no root-owned file overrides them.

---

## 11. Test seam

**Each program is a Python module with a `main`, exposed as a console script** — `soil =
"guarden.soil:main"`, `weedr = "guarden.weedr:main"`, and so on. There is no shell entry point
and no wrapper to keep in step: eight one-line shims are eight more files that must agree with
the spec, which is the drift this repository keeps fighting, and `shellcheck` on a shim that
contains no logic is checking the wrong language. `just lint` therefore runs `ruff` and nothing
else. Bash remains for scripts that only invoke and sequence.

Every test drives a command line and asserts on the exit code, the diagnostic lines, the files
that appeared or vanished, and the state the program left behind. No test imports a program's
internals. The one exception is the manifest and registry parsers, which are tested directly,
because their failure is invisible from outside until it silently drops a service's
configuration.

**One harness, and it is a real machine** (§11). `just test` cuts a throwaway LXD VM from a
golden snapshot and runs every suite in it with the real tools; `tests/lxc.sh run <pattern>` is
the same for one file. There is no second tier.

**Each suite declares whether it needs a machine of its own, in the suite itself.** One line —
`# machine: shared` or `# machine: fresh` — read by the runner, and **an absent declaration is
`fresh`**. The default is the safe answer: a suite that says nothing must never silently inherit
another suite's system users, deleted snapshots or installed packages. The declaration travels with
the suite, so a suite that forgets it gets isolation rather than a neighbour's machine. `just
test-fresh` cuts per file whatever any suite says, `just test-shared` cuts one machine for the
whole run, and either flag wins over a declaration because a declaration is a claim about a suite
and a flag is a decision about a run. Sharing is a claim and `just test-reverse` asks about it:
the same suites, the opposite order, and both runs green is the only evidence a shared suite does
not contaminate the next.

**A suite's result is cached, and an inherited result is never an observed one.** A suite passes or
fails as a function of two things — the golden it was cut from and the tree it read — so the key is
a hash of both, plus the machine it ran on: which shared group, and whether the run shared at all
and in which order. `just test` inherits every suite whose key is unchanged and prints
`inherit <suite> (green from the cache; not observed this run)`, which is not a line anyone can
read as a pass, and a summary that states how many suites ran and how many were inherited. **A
failure is never recorded**, so a suite that did not pass runs again rather than being inherited —
the property that makes a cached green worth having at all, and the reason this cache may only be
built on a suite that passes when run twice. **Nothing expires**: a result stays valid while the
golden and the tree do, so a run's meaning never depends on a clock, and a rebuilt golden — a
different `lxc info` creation time — invalidates every recorded result. `--no-cache` runs every
suite and inherits nothing; that is what a release gate uses, and its run still records, so the
next ordinary run can inherit what the gate observed. The cache lives outside the repository, under
`$XDG_CACHE_HOME/guarden/suite-results`, and `just test-cache-clear` removes it.

- **No fake exists, and `fixtures/bin` is never on `PATH`** — not in a test, not in a VM run, not
  in a developer's shell. The directory is retired. It was not a second opinion: `tests/lib.sh`
  put it first on `PATH` unconditionally and the VM runner never removed it, so the "real
  machine" tier executed against the fakes in 29 of 34 suites, and the failures that run produced
  were facts about the fake — an invented `loginctl show-user`, a group ownership no run had ever
  produced, a drift line the fake never emitted.
- **No test asserts on a call log.** A test asserts the state a call would have produced: the
  unit exists, the snapshot carries the mark, the rule is in the file, the package was not
  installed. An assertion about an argv that left no state is dropped rather than ported.
- **What the VM proves that nothing else could:** that a rootless container reaches a dependency
  by the pinned alias, and that the connection arrives on the host with the
  consumer's uid as the socket owner; that a non-member cannot connect to a declared port; that a
  clone of a live data volume starts and recovers; that **a forwarded port answers from a second
  machine**; that nothing unprivileged can bind below 1024; and that a lock is a file and a rename
  is a rename.

  The forwarded-port criterion is a test and not a proof. "A forwarded port answers from off the
  box" distinguishes one working forwarding path from none; it cannot distinguish a
  configuration that works because it is correct from one that works for a reason nobody
  intended, and the runbook says so where an operator will read it. What is asserted about the
  rule set is the thing that is actually checkable: the installed `nat PREROUTING` chain
  contains exactly one `DNAT` per forwarded port and **no** `POSTROUTING` masquerade, because
  such a rule matches no packet in either direction (§7.5) and its presence would mean the
  render carries a claim it cannot keep.

  **`GUARDEN_PREFIX` relocates guarden's own files and nothing else.** It is not a sandbox: a
  suite that runs `soil packages --apply` or `soil install --apply` under a prefix still reaches
  the machine's `apt`, its apt timers and its identity databases, because `apt-get`,
  `dpkg-query`, `systemctl`, `groupadd` and `useradd` take no prefix. Whether a suite needs a
  machine of its own is therefore a fact about which verbs it drives and not about whether it
  called `guarden_prefix`.

**A suite is `tests/t[0-9]*.sh`, and every one of them runs in a cut machine.** The runner
carries no allowlist that can skip one: a suite whose subject a machine cannot see fails
there rather than disappearing from a run, because an unrun check that the summary does not
mention reads as a green one. **A claim about the checkout itself is a unit
test** — `tests/test_*.py`, run by `just unit` on the checkout — and it exists for what a
machine cannot answer: a function's answer, and the checkout's own files. The root
`.env.schema` is tracked only as far as this repository's `.git` can say, and a cut carries
no repository metadata, so that claim is a unit test and not a suite. It executes no
guarden program, writes nothing, and drives a command line the way every other test does.
`just test` says nothing about those claims; `just ci` is the run that covers both tiers.

`just test` runs the whole suite in a throwaway VM and exits `0`; `just test-one <file>` runs one
suite in one VM, and that is the command for work in progress. There is no suite that runs
outside a machine (§11).
