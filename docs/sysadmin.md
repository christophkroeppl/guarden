# guarden — sysadmin runbook

Every command here is for the operator at three in the morning. Nothing in this file is
required reading before the work; it is the opposite.

---

## The five questions

```sh
soil --check                    # has the host drifted?
weedr service list              # what does guarden think is running?
weedr port list                 # what is open, and what is still pending
weedr firewall list             # every firewall rule, and which service asked for it
furrow queue list               # what is waiting, and what failed
stakes list                     # which snapshots are protected, and by whom
```

If a service is not behaving, start with its units:

```sh
systemctl --user -M myapp-production@ list-units
systemctl --user -M myapp-production@ status web
journalctl --user -M myapp-production@ -u web -n 200
```

`-M <service>@` is the syntax that works for a service whose home is under
`/var/lib/guarden` and whose units are in a user manager that may not be running under your
login session. `runuser -l <service> -c 'systemctl --user status web'` works too.

---

## Installing a fresh host

**One command, and the host converges by itself.**

```sh
curl -fsSL https://raw.githubusercontent.com/christophkroeppl/guarden/main/tools/install.sh | sudo bash
```

It clones the repository to `/usr/local/src/guarden`, converges every phase, and **reboots the
machine itself** when the btrfs root conversion needs it. Nothing else is asked of you: the
command returns when the host has converged, and the box reboots under it twice on the way there.

### what actually happens

The installer does not run the phases itself. It writes a **temporary systemd service**,
`guarden-install.service`, and starts it:

```
/etc/systemd/system/guarden-install.service   the unit, enabled, and removed when the install converges
/var/lib/guarden/install/install.sh             the copy the service runs
/var/lib/guarden/install/runs                   how many times it has run
```

The service runs the installer again after every boot, and the installer — when it is the
service talking — **reboots the machine instead of stopping and waiting for an admin**. The
btrfs conversion is a staged offline operation that crosses two reboots, and this is what carries
the run across them:

| run | what it does | what you do |
|---|---|---|
| 1 | converges `install` and `packages`, stages the conversion | nothing — the box reboots |
| 2 | runs the conversion in the initramfs, stages the `@`/`@var` migration | nothing — the box reboots |
| 3 | finishes the migration and converges the rest | nothing — it prints `guarden host converged` |

**The service is taken away when the install has finished.** The last thing the service's run
does is ask every phase whether it has converged; a clean answer is what makes it disable the
unit, delete the unit file and delete the state beside it. A host that has converged has no
installer left to re-run, and a unit left behind would re-run it at every boot for ever.

**The branch is set once.** The installer asks the repository for its own default branch, or
takes the one you name with `--branch`:

```sh
curl -fsSL …/tools/install.sh | sudo bash -s -- --branch develop
```

Whatever it resolves to is written into the unit's environment, so the run after the first
reboot uses **the same branch** as the run that staged the reboot. You never name it twice.

**The state is under `/var` on purpose.** The conversion rsyncs `/var` into the `@var` subvolume,
so the persisted script and the run counter come back after the reboot. A state directory under
`/tmp` would not survive at all.

**If the conversion does not progress, the install stops rather than looping.** The run counter
is the bound: past six runs the service stops and names the marker and the state file to look
at. A host that rebooted for ever would need a human to break the loop.

Watch it with `journalctl -fu guarden-install.service`.

### the same thing through cloud-init

If the host boots from a cloud-init document — the `vps` profile, which
`tools/render-user-data --profile vps` renders — the document installs the substrate, clones the
repository and calls the same installer, so the same service carries the same reboots. The
document names the branch it renders from, and the installer uses that one.

**A boot's `cloud-init status` is not the host's convergence.** cloud-init's `runcmd` runs once
per instance, so the document is read on the first boot and never again; the status it writes
says whether *the document* ran, not whether the host converged. The service carries the rest,
and the host's own answer is `soil --check`. The installer exit 75 at each of the two staged
reboots, so a cloud-init run that stops at `error` twice is expected, not a failure.

### the phases, by hand

The installer is a convenience, not a requirement. The phases run by hand, in the order a fresh
host needs them — `install` first, because it is what seeds the file `packages` resolves its
fetch against and puts the programs on `PATH`:

```sh
soil install  --apply   # the programs, the groups, the files every phase reads; converges firewall once substrate packages exist
soil packages --apply   # the distribution packages and the pinned podlet release
soil storage  --apply   # schedules the btrfs conversion; run it again after each reboot
soil sysctl   --apply
soil firewall --apply
soil units    --apply
soil --check            # nothing drifted
```

Two reboots, and the second pair of commands is the whole of the recovery: `soil storage
--apply` says so, and names the marker it wrote under `/var/lib/guarden/soil/`.

## Updating an installed host

```sh
git -C /usr/local/src/guarden pull   # the checkout the installer made
soil install --apply                 # re-copy the programs, reinstall the units
weedr service list                   # confirm nothing changed underneath you
```

`/usr/lib/guarden` is where the programs live, root-owned; it is not a checkout and there
is no `.git` in it. The checkout is `/usr/local/src/guarden`.

`soil install` is the only phase that writes outside the host's own storage. It converges the
firewall phase after its own items when the substrate packages are installed, including the
enabled and running `guarden-firewall.service` with rendered default rules; the standalone
`soil firewall --check` and `soil firewall --apply` remain idempotent. It never stops a running
service.

**The checkout is `/usr/local/src/guarden`, and `/usr/lib/guarden` is not one.**
`/usr/lib/guarden` holds guarden's own files — the programs, the templates, the
modules, the package list — installed there root-owned by `soil install` and
never written by a deploy. There is no `.git` in it, so `git -C
/usr/lib/guarden pull` answers `fatal: not a git repository`. The clone the
installer made is the git repository, and it is the one to pull.

---

## soil phases

```
soil <phase> --check      # report drift, change nothing, exit 1 with the word "drift"
soil <phase> --apply      # converge
soil --check              # every phase
soil list                 # what each phase owns
```

Phases in order: `packages`, `storage`, `sysctl`, `install`, `firewall`, `units`.

**`soil list` prints that order, and it is the order the phases are
described in — not the order a fresh host runs them.** On a host that is
already installed the order does not matter: every phase is check-then-apply,
so each one is skipped when it has already converged. On a **fresh** host the
bootstrap order is different, and it is `install` first:

```sh
soil install  --apply   # the programs, the groups, the files every phase reads; converges firewall once substrate packages exist
soil packages --apply   # the distribution packages and the pinned podlet release
soil storage  --apply
soil sysctl   --apply
soil firewall --apply
soil units    --apply
```

`install` goes first because `packages` needs what it seeds: `soil packages`
resolves the pinned `podlet` release against a record that `soil install`
writes, and `soil install` is what puts the programs on `PATH` at all. Run
`packages` first on a bare host and it refuses with *the pinned podlet record
is absent* — by design, and the fix is to run `install` first. The installer
runs the phases in exactly this order, and
[README.md](../README.md) under **Install** has the same list with each
command's effect annotated.

### btrfs conversion (once, on a fresh box)

```
soil storage --check     # ok when converged; reports the reboot marker and names it
soil storage --apply     # schedules the offline conversion -- or migrates, after the first reboot
soil storage --check     # ok when converged
reboot                   # only if --check asked for it
```

State lives in `/var/lib/guarden/soil/`. **Two reboots**: the first converts the root offline in
the initramfs, the second boots into the migrated `@`/`@var`/`@tmp` layout; `--check` names the marker
while either is outstanding, and a run after the second reports no drift. `/boot` stays on ext4. The same phase installs
`/etc/apt/apt.conf.d/80guarden-snapper`, whose `DPkg::Pre-Invoke` snapshots `root` before every
package transaction, creates the `root` configuration, and installs the replacement
cleanup timer. It creates **no** service volume, and a snapper configuration belonging to a service is created by
the mutator and never recreated here. Never hand-edit a snapper configuration — change the
canonical values in the phase and re-apply.

**`/tmp` gets its own subvolume, and the two facts that follow from it are worth knowing before
you rely on it.** The layout is three subvolumes, not two: `@` for `/`, `@var` for `/var` and
`@tmp` for `/tmp`, the third at the btrfs top level. `/tmp` is volatile data and is **not
snapshotted** — it has no snapper configuration and no ladder, so nothing rolls it back and no
`TIMELINE_LIMIT_*` value governs it; the phase checks that no configuration for it exists rather
than assuming it. What that costs:

- **The tmpfs's size cap is gone.** `/tmp` used to be bounded by the tmpfs mount, roughly half
  of RAM; now it is bounded by the filesystem. A process that fills `/tmp` fills the root
  filesystem. A bound, if you want one, is a btrfs qgroup limit, which guarden does not manage.
- **`/tmp` survives a reboot.** A tmpfs is empty at every boot; a subvolume is not. Nothing
  clears it at boot — the distribution's `q /tmp 1777 root root 10d` still ages its contents out
  after ten days, and that is the only thing that does. If you need `/tmp` gone at every boot,
  say so and guarden will give it a clearing entry rather than leaving it to you.

`/tmp` keeps the `nosuid` and `nodev` the tmpfs it replaces carried, and its mode is `1777`, set
by tmpfiles and not by the conversion.

**A host converted before `@tmp` existed takes one extra stage, and it is not a re-conversion.**
Its layout is `@` and `@var` with the state file saying `done`, so the ordinary conversion will
never look at it again. `soil storage --apply` recognises that layout, creates `@tmp` at the
top level, writes the `/tmp` fstab line and asks for a reboot; the run after the reboot reports
no drift. Nothing is copied and the `@`/`@var` migration is not re-run — `@` is the running
system, and rsyncing `/` into it would copy the system onto itself. The one reboot is needed
because `/tmp` holds live files on a running host, and mounting a new subvolume over them would
orphan them under processes that are not going away.

### the values `soil storage` owns

The storage phase converges one fixed set of canonical values into every snapper configuration it
finds, a service's state volumes as much as the host's own, and rewrites nothing else in them.
`soil storage --check` reports drift when any of them differs, which is the only way the retention
policy is ever verified.

| value | why |
|---|---|
| `EMPTY_PRE_POST_CLEANUP=no` | guarden only ever creates `single` snapshots, never a pre/post pair, so switching the empty-pair cleaner off costs nothing. How the cleaner treats the cleanup tag and the `important` mark is not something these documents can confirm |
| `NUMBER_MIN_AGE=3600` | a brand-new snapshot must not be reaped before the reconciler has seen it |
| `NUMBER_CLEANUP=yes` | snapper prunes; guarden never deletes |
| `TIMELINE_CLEANUP=yes` | the nightly schedule is snapper's own |
| `TIMELINE_LIMIT_HOURLY=0` | guarden snapshots daily, so an hourly bucket is yours to fill by hand |
| `TIMELINE_LIMIT_DAILY=0-<keep_last>` | the daily bucket, from the track's `keep_last` or the service's `overrides.toml`. **This row is the volume's ladder**, and `keep_last` is its daily maximum — a retention count, not a mark count |
| `TIMELINE_LIMIT_WEEKLY=0-4` | snapper ages daily snapshots up into this bucket as they get older |
| `TIMELINE_LIMIT_MONTHLY=0-6` | |
| `TIMELINE_LIMIT_QUARTERLY=0-2` | |
| `TIMELINE_LIMIT_YEARLY=0` | |
| `NUMBER_LIMIT=2-10` | for the `number`-tagged snapshots — the fork sources and the operator's own — and a range, so the free-space pass has a floor |
| `NUMBER_LIMIT_IMPORTANT=8-12` | how many marked snapshots survive disk pressure; the low end, eight, is the floor, and it is one number `soil` owns. `keep_last` does not raise it |
| `FREE_LIMIT` | the disk pressure at which pruning starts early, from the track or the service's `overrides.toml` |
| the packaged snapper cleanup timer disabled, guarden's oneshot installed | the reason is a lost mark, not a preference — see **Pins** |

None of these is a manifest key and none is settable by a repository. Read the effective
configuration back from snapper rather than from the file:

```sh
snapper -c myapp-production-pgdata get-config
```

`stakes list --json` reports the pin files it owns and the services naming each as a seed.
It cannot report the per-volume figures: `stakes` runs as `guarden` and a service's tree is
`0700` to that service, so it cannot read a service's snapshots and does not pretend to. The
totals, the marked, the oldest, the newest, and the effective `NUMBER_LIMIT` and
`NUMBER_LIMIT_IMPORTANT` come from `weedr service list --json`, which is a root read. Poll that
one for disk and snapshot counts; poll `stakes` for what is pinned and why.

### structural SSH guarantee

SSH access is guaranteed structurally: `00-ssh.conf` in `/etc/guarden/firewall/` is root-owned
and seed-once (written only if absent, so an operator's port edit survives reinstall). Its
accept is the first rule of its own `guarden-ssh` chain, and `INPUT`'s first rule after
conntrack and lo is `jump guarden-ssh;`. `soil firewall --apply` **refuses** (exit 1, installs
nothing) unless all of: the file exists, is 0600 root:root, its accept is first in
`guarden-ssh`, and the INPUT jump is first.

If you are editing a rule and want to verify the guarantee holds, run `soil firewall --check`.
It reports drift against the requirement and changes nothing.

The firewall file layout is now:

```
00-ssh.conf         root:root 0600, seed-once, the SSH accept
10-framework.conf   soil's skeleton
20-ingress-nat.conf soil's PREROUTING DNAT per forwarded port
30-admin.conf       admin/module drop-in (new, optional)
50-services.conf    the mutator's set: DNAT, INPUT accepts, guarden-svc jumps,
                    resolver/root accepts, granted rules, the default deny
services/<name>.conf  one service's guarden-svc-<name> chain: its
                    per-(publication, uid) accepts
```

Every root-owned `.conf` under `/etc/guarden/firewall/` and its `services/` subdirectory is
loaded in lexical order. Non-root files are skipped with a warning.
`0640` is the default mode for config files under `/etc/guarden`; `00-ssh.conf` stays `0600`.

### compressed swap, if you asked for it

**There is none unless your `guarden.toml` says so.** No `[zram]` table means no generator
package, no `/etc/systemd/zram-generator.conf`, no `/dev/zram0`, and `soil sysctl` does not
touch `vm.swappiness`. That is the default on every host.

To ask for one, add the table to `/etc/guarden/guarden.toml` and run `soil packages --apply`
(it installs `systemd-zram-generator`, which is why it is not on a host that did not ask) and
then `soil install --apply` and `soil sysctl --apply`.

```toml
[zram]
algorithm = "zstd"
level = 6
size_percent = 50
```

| field | what it means |
|---|---|
| `algorithm` | `zstd`, and only `zstd`. Which compressor suits a given box's memory is a measurement guarden cannot make for you, so the set is short and closed rather than the kernel's |
| `level` | zstd runs 1–22, and this is an integer rather than a preset because "high" is not a value. Level 22 on a busy host costs more CPU than the memory it saves |
| `size_percent` | a percentage of this host's RAM, never over 100. An absolute size is not portable, and over 100 asks for a device larger than the memory behind it |

Ask the machine what it actually ended up with, rather than reading the file `soil` wrote:

```sh
cat /sys/block/zram0/comp_algorithm     # the algorithm in force, in brackets
cat /sys/block/zram0/disksize           # the size in bytes
swapon --show                            # the device and its priority
zramctl                                 # disksize, data, compratio
```

**The level cannot be read back.** The kernel exposes `algorithm_params` as write-only, so
there is no way to ask the device what level it is compressing at. What a bad level does is
leave no device at all — the backend rejects it and the device never initialises — and
`soil install --check` reports that.

Removing the table and running `soil install --apply` again **takes the device down** rather
than leaving it enabled: swapped off, reset, hot-removed, and both files deleted. To do that by
hand:

```sh
systemctl stop dev-zram0.swap
systemctl stop systemd-zram-setup@zram0.service
swapoff /dev/zram0
zramctl --reset /dev/zram0
printf '0\n' >/sys/class/zram-control/hot_remove
rm -f /etc/systemd/zram-generator.conf /var/lib/guarden/soil/zram
systemctl daemon-reload
sysctl -q -w vm.swappiness=60
```

`vm.swappiness` goes back out of `/etc/sysctl.d/90-guarden.conf` with it, and the next
`soil sysctl --apply` stops converging the knob — a device-less host has no business having a
swappiness value that soil put there.

---

## Verb aliases

`remove` is typed often and is the one verb an operator never wants to type, so `remove` has
exactly one alias: `rm`. It is the only alias in guarden, no other verb has one, and none will be
added. It is not derived from the long form; it is simply the one.

| long form | alias |
|---|---|
| `weedr service remove` | `weedr service rm` |
| `weedr module remove` | `weedr module rm` |
| `weedr project remove` | `weedr project rm` |

Every program's `--help` lists the alias beside the long form. A verb with an abbreviation is a
second name to keep in step. `snapper` is not one of guarden's programs and none of its verbs
gains an alias.

**The alias is for a human at a terminal.** The sudoers grants name the long form, and guarden's
own programs call it, so `rm` is not something a script, a unit, or anything running under
`sudo` should reach for. See **gitops** below for the sudoers surface.

---

## Services

```sh
weedr service ingest <name[/ref]> --from poke <project>@<sha>
weedr service add <name[/ref]> --from <service>
weedr service create <name> [--env <environments>] [--template <template>]
weedr service remove <name[/ref]>      # alias: rm
weedr service purge <name>             # the only destructive verb
weedr service start|stop|restart <name[/ref]>
weedr service list [--json]
weedr service status <name[/ref]> [--json]  # not implemented yet (exits 1)
```

`--from` is **required** on `ingest` and `add`, and each verb accepts exactly one form.
`ingest` accepts only `poke <project>@<sha>`; `add` accepts only `<service>`. `create` takes no
`--from` at all — it builds a service from a template installed root-owned in
`/usr/lib/guarden/templates/services/`. A service is created from a manifest — under `create`,
from a template's quadlet files and no manifest at all — and guarden never infers where one is.

### Deploying a service by hand

`weedr service create <name>` is the path a third-party image takes: the images you do not
build, and the ones no repository pokes. It takes no `--from` — it builds a service from a
template named by `--template`, or picked at a terminal when the flag is omitted, in the
installed set at `/usr/lib/guarden/templates/services/`. The template provides the quadlet
files; guarden provides the identity, the tree and the registry record.

#### templates

A template is one directory in that set, holding quadlet files and nothing else: `create`
walks it and writes **every file in it** into the service's own unit directory
(`home/.config/containers/systemd/`), `0640` under the service uid, which is where a rendered
unit lands. A `.guarden/` or a `compose.yaml` put in here would land beside the units rather
than where the renderer reads, and nothing would look at it. The file name is the unit's name,
and the user manager is per service uid, so two services created from one template do not
share a unit.

**The template set ships with guarden.** `soil install` copies
`src/guarden/templates/` to `/usr/lib/guarden/templates/`, and that tree carries a `services/`
subdirectory with one directory per shipped template, so a host that has just been installed
already holds a set:

```
$ ls /usr/lib/guarden/templates/services/
bitcoin-knots  dbx  filestash  hermes  jellyfin  oxicloud
pgbouncer      postgres  rustfs  umami  vaultwarden
```

**The set is empty only on a host whose templates were taken away**, and then `create` is
refused before anything else is asked of it:

```
weedr service create myapp --env staging --template postgres
error: the template 'postgres' does not exist at /usr/lib/guarden/templates/services/postgres; /usr/lib/guarden/templates/services holds none

weedr service create myapp --env staging
error: no template was chosen; /usr/lib/guarden/templates/services holds none
```

Both are exit `1`: neither name breaks a rule, so the input is fine and what is missing is on
the host — spec 1.2 draws one line, "The dividing line is input against host", and the
filesystem is the host's half of it. The argument is what fails when the value breaks the name
rule, and then it is exit `2` whatever the host holds:

```
weedr service create myapp --env staging --template ../x
error: the template '../x' is not a template name; available templates: postgres, vaultwarden
```

The same line with templates installed: a name that breaks no rule and a set that does not hold
it is still `1`, while an empty answer at a prompt that had a set to offer — or an explicitly
empty `--template`, an answer that reaches the same refusal without asking — is `2`, because
there the input itself named nothing. With templates installed and `--template` omitted, the
verb takes the set's only entry without asking, asks at a terminal when there is more than one,
and when stdin is not a terminal says so rather than reading an answer from it:

```
error: create needs a terminal to answer its prompts; run it interactively
```



A template declares nothing guarden reads: no `state:` and no `bulk:`, no `ports:`, no
`schema:`. The consequences are the bullets below — no volume, no publication, no firewall
rule, and a credential the gate has nothing to check against.

It makes a name that does not exist yet. A name the registry already holds is refused with
exit `1` naming the entry, **before** anything is created and for every environment in an
`--env` list at once, so a second `create` can never overwrite the record, the volumes, the
`provides` or the instances that name carries. Replacing a service is `weedr service remove
<name>` first, and bringing it a manifest is `weedr service add <name> --from <service>` —
which copies **that service's whole staged tree** out of its home and reconciles from it — the
`.guarden/`, the compose file, the Containerfile and the application's own files, minus the
podman store and the rendered units (which are that service's own, not its source's). The
whole tree is copied because the home is `podman build`'s context and a `COPY` resolves against
it (ticket 317). That is the whole of what `add`
copies, and no verb reads a directory you wrote: `ingest` takes a poke, `add` takes a service,
`create` takes a template name resolved inside the template set — the three forms and nothing
else. **A manifest you wrote for a third-party image therefore has nowhere to land.** Until one
arrives from another service, the template's quadlet files are what runs, and the service has
no `state:` and no `bulk:` volumes at all.

* **A declared volume is mounted by name, never by path.** `state:` and `bulk:` declare volumes
  by name, and the unit source has to mount that name:
  `Volume=data:/var/lib/postgresql/data`, not
  `Volume=/var/lib/guarden/services/<svc>/state/data:...`. A host path is a *path* mount and
  satisfies nothing, so the **render** refuses
  `the manifest <path> declares the volume 'data', and the unit source <path> does not mount
  it` — the renderer raises it, over a manifest, and guarden resolves the name to the real path
  when it renders. `weedr service create` never meets that refusal: it reads no manifest, and a
  template ships no `state:` and no `bulk:`. The volumes arrive with the first `ingest` or `add`
  that brings a manifest in, and the unit source has to mount them by then.

The credential keys a manifest needs are declared in `.guarden/.env.schema` with the varlock
syntax (`@required`, `@sensitive`, `@type env`) — see §6.5. A key with `@type env` reaches the
container as a variable, which is what an image like postgres reads; a key without it arrives as
a file the image will not look at.

Three things that bite on a first hand deployment, none of them a bug in the manifest:

* **Plant a credential before you start.** `weedr secret set` encrypts into
  `/etc/guarden/creds/<svc>/<KEY>.cred` and asks the credential materialiser to run, which is
  only possible while the service user's manager is alive. If the service has never started, or
  its user manager died, `systemctl start guarden-creds-boot.service` fills podman's store from
  what is planted. This is the one that bites hardest on a template-created service, which has
  no `.guarden/.env.schema` for the gate to read: `weedr service start` evaluates an empty
  schema and answers `not-required` on an ungated track and `ready` on a gated one, so a
  `Secret=` naming a key nobody planted is refused by podman when the container starts and not
  by `[gate] reason`. There is no blocked state to look at — plant first, then start.
* **Do not chown a volume to the image's uid.** A volume is created `0700` under the service
  uid, and that is the right owner: guarden renders `UserNS=keep-id:uid=…,gid=…` for a unit
  whose image declares a user, and the line maps that uid **onto the service
  identity** — so the container's uid 10001 *is* the service user on the host, and it writes
  the 0700 volume with no chown anywhere. Chowning the volume's tree to the image's uid
  instead — through the container's namespace, as the service user — moves the tree onto a
  uid the container does not own under that mapping (the image's uid lands in the service's
  subuid band), and the container loses the write it had. On a `state` volume it is worse
  than that: the walk reaches snapper's root-owned `.snapshots` and fails, **having already
  moved the volume's own owner**, so a command that reports failure leaves a broken
  deployment behind it.
  **Nothing to do here** — if a service's image cannot write its volume, the answer is the pair
  the probe recorded, `owner_uid` and `owner_gid` in
  `/var/lib/guarden/registry/<name>.toml`, and the `UserNS=keep-id:uid=…,gid=…` line
  `weedr service start` writes into
  `/etc/containers/systemd/users/<uid>/<unit>.container.d/50-guarden-keepid.conf`. It is not a
  chown. The one manual step that remains is pointing the image's data directory at a
  *subdirectory* of the mount, so its entrypoint's recursive chown never reaches snapper's
  root-owned `.snapshots`.
* **A re-ingest after an edit redeploys** (ticket 275). `source_hash` covers the whole staged
  tree — the unit source, the compose file, the Containerfile and the application's own files
  — because the whole tree is the build's context and every file in it is a build input (spec
  6.6). So an
  edited manifest, compose file, Containerfile or source file hashes differently and re-ingests
  as **not** `converged`: the units are re-rendered and installed, and there is nothing to
  delete first —
  no `rm /var/lib/guarden/registry/<svc>.toml`, and no second ingest after it. The note below
  about `weedr service add` being the reconcile command holds for this case exactly as it
  holds for a poke.

### verifying a service answers

`weedr service start` returning `started <name>` is the mutator's word for it: the
units are installed and the start was requested. It is **not** the service
answering, and nothing on the host prints the difference. A container that
crashed on its first instruction, or an image that refused to start for want of
a credential, leaves a started service and no container. So ask the service.

Two things first, and both are about the box rather than about guarden:

```sh
systemctl --user -M postgres-staging@ is-active postgres.service   # active
weedr service list                                                  # the service is there
```

`active` means the unit is up; it does not mean the application inside it is
serving. For that, ask the application.

**postgres.** The publication is on loopback — a template declares no `ports:`,
so no publication is allocated and no firewall rule is written, and the
`PublishPort=` in the template binds `127.0.0.1` — so you ask it on
`127.0.0.1`, not on the public name. The client is **not** on the host by
default; it is a distribution package:

```sh
apt-get install -y postgresql-client      # pg_isready and psql
pg_isready -h 127.0.0.1 -p 5432            # 127.0.0.1:5432 - accepting connections
```

`pg_isready` needs no password and no database: it says whether the server is
answering, and it exits `0` when it is. **A healthy answer is
`accepting connections`** and exit `0`; `no response` means the container is
not serving and the journal is where the reason is.

To ask the server a question as well, you need the password you planted:

```sh
PGPASSWORD='<the value you planted>' psql -h 127.0.0.1 -U postgres -d postgres -tAc 'select version()'
# PostgreSQL 17.11 on x86_64-pc-linux-musl, compiled by gcc (Alpine 15.2.0) 15.2.0, 64-bit
```

`psql` without the password answers `fe_sendauth: no password supplied` and
exits `2` — that is the **client** refusing, not the server, and it is what a
planted-but-unmaterialised credential looks like from the host. The `select
version()` line is the proof that the database itself answers.

The same two answers are available from inside the container, which needs no
client package on the host at all:

```sh
cd /tmp                                  # a service user's podman cannot chdir into /root
runuser -u postgres-staging -- podman exec systemd-postgres pg_isready -U postgres
# /var/run/postgresql:5432 - accepting connections
```

The container's name is the unit's name, so it is `systemd-postgres` for the
`postgres` example — not `postgres`.

**vaultwarden.** The web port is `127.0.0.1:8082` (the template's
`PublishPort=127.0.0.1:8082:80`), and `curl` is on every host:

```sh
curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8082/alive
# 200
```

**`200` is the healthy answer.** `/alive` is the vendor's own health endpoint
and it answers `200` as soon as the server is serving. The root path answers
`200` too, and is the weaker check: it tells you the server is up, not that
it is well.

The one thing that bites here is the volume. vaultwarden refuses to start
without one and says so in its log:

```
[ERROR] No persistent volume!
```

The template mounts a named podman volume (`Volume=vaultwarden-data:/data`),
which is what the example expects, so this is what you see when the volume is
missing or was removed underneath the service.

**What a healthy answer is not.** A `200` or an `accepting connections` from
the box proves the service is serving **on the box**. It does not prove that
anything outside the box can reach it: locally generated traffic never
traverses `PREROUTING`, so a loopback check passes on a host whose forwarding
is broken. See **there is no masquerade, and there never was** below for the
one check that tells the two apart.

Names carry the environment: `myapp-production`, `other-app-staging`, `postgres-production`,
`traefik-production`. The name is the service name everywhere — no suffix, no alias. A consumer
resolves it as it stands. `weedr service add myapp` with no environment defaults to **the first
track in table order with `gated = false` and `kind = "slot"`** — `staging` in the shipped
table, and never a gated one — and prints the resolved name; if no such track exists the name
is exit `1` naming that fact rather than a silent choice of a gated track. The environments
that exist are the `[[environments]]` entries in `/etc/guarden/guarden.toml`; a name whose last
segment is not one of them is refused. **Two** operations on a track with `gated = true` are
refused outright with no flag that overrides them — `weedr service remove` and `weedr service
purge` — and the only way to allow either is for you to create (touch) the root-owned
`/etc/guarden/allow-gated-drop` marker yourself. Nothing else about a gated track is refused:
creating one, deploying to it, building it and snapshotting it are ordinary work, and the
credential gate is what stands between a push and a running container.

`weedr service add` is idempotent and it is the reconcile command. Running it against a converged
service prints `converged` and changes nothing; running it after editing a manifest re-renders
the units, the host entries and the routes, and installs the result. There is no documented path
that deletes the generated units to force a rebuild, and if you find yourself doing that you are
one step from deleting a home.

`weedr service purge <name>` is the only path in guarden that destroys data, and it is a verb of
its own rather than a flag on `remove`, so that no sudoers rule granting `remove` can also grant
destruction. It deletes the volumes instead of moving them, it asks at a terminal, it names
every volume it is about to destroy before it does, and it is refused for an instance. Everything
else moves data aside.

### where a service lives

```
/var/lib/guarden/services/<name>/home/          its home; units, image store, instances
/var/lib/guarden/services/<name>/state/<vol>/   a subvolume, with snapper config <name>-<vol>
/var/lib/guarden/services/<name>/state/<vol>/data/
                                             the volume's data, one level down inside
                                             the subvolume, and what the container
                                             mounts: snapper's .snapshots/ is the
                                             payload's sibling, so a container never
                                             sees it
/var/lib/guarden/registry/<name>.toml           the record
/etc/guarden/services/<name>/overrides.toml     admin grants
/etc/containers/systemd/users/<uid>/            admin units and drop-ins, uid-scoped
/etc/containers/systemd/users/<uid>/<unit>.container.d/
    the drop-ins merged into that unit: guarden's `50-guarden-keepid.conf`
    and your own `90-admin.conf`
/var/lib/guarden/removed/<service>/<time>/<vol>/   moved, not deleted, by service remove
```

**A `state` volume's data is one level down, and an existing volume whose data is at the
root is refused rather than moved.** A `state` volume is a btrfs subvolume and snapper puts
its own root-owned `0750` `.snapshots/` inside it; the container is rootless, so its `uid 0`
is the service uid and it cannot chown a directory owned by the real host root. Every image
whose entrypoint chowns its data directory — `postgres`, `mariadb`, `mysql`,
`elasticsearch` — therefore fails against a `state` volume whose data is at the root, with

    chown: changing ownership of '/var/lib/postgresql/data/.snapshots': Operation not permitted

**The payload directory is the fix**: the container mounts `state/<vol>/data/`, the payload's
sibling is `.snapshots/`, and the image's chown walks the payload only.

**Guarden does not migrate a volume that already has its data at the root.** The mutator and
`weedr service start` both refuse with one line naming the service, the volume, the payload
directory and the work, and they change nothing. To move the data across:

    weedr service stop <service>
    mkdir -p /var/lib/guarden/services/<svc>/state/<vol>/data
    find /var/lib/guarden/services/<svc>/state/<vol> -mindepth 1 -maxdepth 1 \
        ! -name .snapshots -exec mv -t /var/lib/guarden/services/<svc>/state/<vol>/data {} +
    chown -R <svc>:<svc> /var/lib/guarden/services/<svc>/state/<vol>/data
    weedr service start <service>

**The start asks the same question again**, so a move that missed something is refused rather
than started against a half-moved volume.

**The move is the operator's, deliberately**, and it is the same rule guarden already states
for a newly declared volume: the volume starts EMPTY and the data does not follow the change.

Nothing root-owned lives under `home`. If a file you expected to be protected is inside `home`,
it is not — that is the rule, and the fix is to move it.

### the drop-in directory, and the one file in it that is yours

`/etc/containers/systemd/users/<uid>/<unit>.container.d/` is podman's rootless quadlet
search path for that service's units, and it is where your own drop-ins go. Guarden reads
the files in it and puts them back into the rendered unit — that is what makes a cap survive
a regeneration — and it writes **exactly one** file there itself:

```
50-guarden-keepid.conf    the keep-id pin, root:root 0644, written by the mutator
```

**`90-admin.conf` is yours, and it wins.** Drop-ins merge in alphabetical order by
filename — not by mtime, not by which directory they are in — and the last value of a
scalar key is the one that runs. So a file named `90-` overrides guarden's `50-`:

```sh
# /etc/containers/systemd/users/<uid>/web.container.d/90-admin.conf
[Container]
UserNS=keep-id:uid=2002,gid=2002
```

What that line does, and what it costs:

- **It overrides the pin guarden probed and recorded.** The container then runs under your
  mapping and not the one the image's own user asked for. The registry still holds
  guarden's pair — your file is not the record and does not become one, so `weedr service
  list` will not show your value.
- **It bypasses the refusal of a repository's own `Userns=`.** That refusal is about
  repository input. This file is root-owned and no repository can reach it.
- **It takes effect only after a daemon-reload.** A drop-in is read by the generator, and
  the generator runs at reload. Edit the file, reload the service user's manager, restart
  the unit:

  ```sh
  systemctl --user --machine <service>@ daemon-reload
  weedr service stop <service>
  weedr service start <service>
  ```

- **Guarden never writes that file and never deletes it.** Not on a re-render, and not when
  the service is removed: the removal takes guarden's own `50-guarden-keepid.conf` and
  leaves yours where it is. If you want the override gone, delete it yourself.

**The file must be readable by the service user.** The generator reads this path as the
service's own uid, and a root-owned `0600` file there yields no generated unit at all — the
unit simply does not exist. `0644` is what guarden's own file carries, and it is the mode to
use.

**There is no other place to put a drop-in.** This directory is the whole of the admin's
path to a unit, and there is **no staging copy of it anywhere** on the host: guarden never
stages your file and never copies it in from somewhere else, so what you write here is what
the generator reads. A file dropped into `/etc/guarden/services/<name>/units.d/`
is a file nothing reads — that path is not created by any program and is not a second way in.

### what an override can grant

`/etc/guarden/services/<name>/overrides.toml` is the whole of what an admin can decide, it is
`0640 root:guarden`, and it is created on first grant. A repository can widen none of it. Its
closed table set, with an example of every table, is spec §3.3; what follows explains the tables
an operator most often has to reason about.

`[groups] add` is how a hardware-transcoding service reaches `/dev/dri`: the group is added to
the service user and the renderer learns nothing about video. `[mounts] allow` is the only way a
host path outside the service's own volumes and `/etc/guarden` becomes bind-mountable at all —
the renderer refuses every other one, and an entry here is a grant in exactly the sense a port is.
`[firewall] allow` holds **names**, never rule text: the rule lives in the manifest that asked
for it, so the file an operator reviews stays short, and an entry naming a rule no manifest
requested is refused rather than installed.

Routes, edges, siblings, state volumes, the unit source and the credential schema are the
repository's, and this file does not touch them.

One of them is worth naming here anyway, because it is the one that looks like a grant and is
not. **A `siblings:` entry is not a grant.** It names a container of the *same* unit source and
the port it serves, and the renderer answers it with the container's own **publication** — a
loopback number the service's own uid already holds and the firewall's accept set already carries
(§7.6). So a sibling dials a sibling without anything in `overrides.toml` changing, and the only
thing the manifest is asked for is the fact guarden cannot read anywhere else: which port the
application inside that container serves.

```yaml
# in the app's .guarden/service.yml
siblings:
  - container: api
    port: 3000
```

The consumer reads `API_HOST` and `API_PORT` from the service's own environment file, and
`API_PORT` is the **publication** — not the `3000` the manifest names. A value that hard-codes the
container's own port dials a port nothing binds, and that is visible in the repository's own
source.

One thing it deliberately does not hold is the provenance of a secret value. `overrides.toml`
grants ports and sets retention; it says nothing about which keys are planted and which are
minted. The registry's `[generated]` table does, because once a value is minted into the podman
secret store it is indistinguishable from one a human planted:

```toml
# /var/lib/guarden/registry/myapp-staging.toml
[generated]
"API_KEY" = "2026-09-29T10:12:00Z"
```

A gated track gets no generated value at all. There a missing key is a gate failure, and
generating one would hide it.

### what the host should look like

Three in the morning is when somebody asks why a file is not readable, and the answer is almost
always one of these numbers.

| path | mode | owner | who creates it |
|---|---|---|---|
| `/var/lib/guarden/services/<name>/` and everything under it | `0700` | the service user |
| `/var/lib/guarden/registry/<name>.toml` | `0640` | `root:guarden` |
| `/var/lib/guarden/shared/<name>/` | `0750` | `root:guarden` |
| `/var/lib/guarden/edge/dynamic/` | `2750` | `guarden:edge` |
| `/var/lib/guarden/stakes/` | `0770` | `root:guarden` |
| `/var/lib/guarden/queue/` | `0770` | `root:guarden` |
| `/var/lib/guarden/soil/` | `0750` | `root:guarden` |
| `/var/lib/guarden/staging/` | `0755` | `root:root`. Nobody creates a subdirectory here at run time |
| `/var/lib/guarden/staging/<project>/` | `0755` | the `hose` user. Created by `weedr project grant`, removed by `weedr project revoke` — `hose` is unprivileged and cannot `mkdir` here itself |
| `/var/lib/guarden/staging/<project>/<sha>/` | `0755`, files `0644` | the `hose` user, which also removes the tree after the deploy |
| `/etc/guarden/` | `0751` | `root:guarden` | `soil install`, stated in code |
| `/etc/guarden/` (below), files | `0640` | `root:guarden` | the write protocol |
| `/etc/guarden/services/`, `/etc/guarden/projects.d/` | `0755` | `root:root` | `soil install` |
| `/etc/guarden/edge/`, `/etc/guarden/firewall/` | `0750` | `root:guarden` | `soil install`, stated in code; each seeding writer states its own softly — the firewall's because the standalone firewall phase may run before `install` creates the `guarden` group, the edge's because the write protocol's `mkdir` is umask-dependent |
| `/etc/guarden/projects.toml`, the files under `/etc/guarden/projects.d/`, `/etc/guarden/allow-gated-drop` | `0444` | `root:root` | |
| `/etc/guarden/creds/` | `0700` | `root` |
| `/etc/guarden/edge/auth-provider` | `0640` | `root:guarden` |
| `/etc/ssh/authorized_keys.d/hose` | `0644` | `root` |
| `/run/guarden/locks/` | `2770`, gone on reboot | `root:guarden` — recreated by `/etc/tmpfiles.d/guarden-tmpfiles.conf` |
| `/run/guarden/tunnel-restart/` | `0755`, gone on reboot | `guarden:guarden` — recreated by `/etc/tmpfiles.d/guarden-tmpfiles.conf`, written by `roots sync` as the marker the tunnel restart path unit watches |

The `0700` on the service tree is the whole isolation scheme, and there is no carve-out for the
home. Without it every service user can read every other service's state volumes straight off the
host filesystem, and the uid-matched firewall rules and per-consumer credentials stop being
controls. The registry and the overrides are `0640 root:guarden` rather than world-readable,
because the registry describes the whole topology: every uid, every edge, every port, every
snapshot seed.

Four of those numbers are not the default; each is there for one reader:

- **`projects.toml` and the files under `projects.d/` are `0444`** because `hose` — the only network-facing
  program — reads the ref allowlist, and a project name, a repository URL and a ref pattern are
  not secret. `projects.d/` itself is the `0755` directory the table states, because a glob that
  cannot enter the directory silently skips every entry. **Nothing else in `/etc/guarden` is
  readable by `hose`,** and in particular it never
  reads `allow-gated-drop`: the refusal is enforced root-side, inside `weedr service remove`.
- **`stakes/` and `queue/` are `0770 root:guarden`** because `stakes` and `furrow` run as `guarden`
  and *create and remove* the files in them. `0750` is a defect here, not a tightening: group bits
  of `r-x` would let `furrow` read the queue and not write to it.
  `weedr pin sync` is root and reads them.
- **`queue/` and `stakes/`** were both `0750`, which is why the rule above is worth stating: a
  directory a program writes into needs `w` on the directory, and `r-x` does not give it.
- **Everything else in `/etc/guarden`, and the registry, is `0640 root:guarden`** because the
  unprivileged programs are the readers, and the group is what they read it as. That is why
  `soil install` creates the `guarden` group: without it every one of those paths belongs to a
  group no program on the box is in.

The rest of the host, and where to look when a path is not what you expected:

| path | what it is |
|---|---|
| `/usr/lib/guarden/` | guarden's own files, root-owned, never written by a deploy |
| `/etc/guarden/guarden.toml` | the environment, network, ingress and module tables. Three writing verbs, all under the `modules` lock and all through the spec §3.5 protocol: `soil install` writes the derived `ingress.alias` (from the pinned `-g`), seeds `[modules] enabled` from cloud-init, and writes `host.admin_user`; `weedr module add` appends to `[modules] enabled`; `weedr module remove` takes an entry back out. Three share `[modules] enabled`, so a write re-reads the file under the lock rather than trusting what it saw before it |
| `/etc/guarden/services/<name>/overrides.toml` | admin grants; the closed table set is spec §3.3 |
| `/etc/guarden/firewall/00-ssh.conf` | SSH accept: root:root 0600, seed-once, its own `guarden-ssh` chain, first rule in INPUT after conntrack and lo — written by `soil firewall` |
| `/etc/guarden/firewall/10-framework.conf` | ferm skeleton, the interface's `route_localnet` — written by `soil firewall`. No grant reaches this file |
| `/etc/guarden/firewall/20-ingress-nat.conf` | the edge's three forwarding rules, from the enabled modules' declared ingress — written by `soil firewall`. Each is a `PREROUTING` DNAT and nothing else |
| `/etc/guarden/firewall/30-admin.conf` | admin/module drop-in (optional) — written by `soil firewall` |
| `/etc/guarden/firewall/50-services.conf` | the nat DNAT for every granted port, the INPUT accepts, the `guarden-svc` chain and its per-service jumps, the resolver/root accepts, any service's own granted firewall rules, and the default deny — written by the mutator, under the `firewall` lock |
| `/etc/guarden/firewall/services/<name>.conf` | one service's own `guarden-svc-<name>` chain: its per-(publication, uid) accepts — written by the mutator, under the `firewall` lock |
| `/etc/guarden/creds/<name>/<KEY>.cred` | one systemd-credential blob per key, `0600 root` |
| `/etc/apt/apt.conf.d/80guarden-snapper` | the `DPkg::Pre-Invoke` hook that snapshots `root` before every package transaction |
| `/etc/snapper/configs/<service>-<vol>` | written by soil and converged to the fixed value set |
| `/var/lib/guarden/soil/` | the btrfs convert state and the reboot marker |
| `/var/lib/systemd/credential.secret` | the encryption key: `weedr secret set` encrypts with `systemd-creds --with-key=host` |
| `/etc/ssh/authorized_keys.d/hose` | the poke keys, one forced command per project |
| `guarden-firewall.service` | the unit `soil firewall` and `soil install --apply` install and enable to load the set |
| `/etc/containers/systemd/users/<uid>/` | where admin units and drop-ins go, and the only place — there is no staging copy of them |
| `/var/lib/guarden/removed/<service>/<time>/<vol>/` | volumes a removal moved aside |

There are two groups and no per-object groups. **`soil install` creates the `guarden` group**, and
that group is load-bearing rather than tidiness: the registry, every `overrides.toml` and all of
`/etc/guarden` are `root:guarden`, and the unprivileged programs read them through it. A file
with no group to read it by is a file no unprivileged program can open. The other group, `edge`,
is only ever created by `weedr module add gate-traefik`, which also adds the edge's service user to it
— a host with no edge module has no `edge` group, and `soil install` never creates one.

The fact that surprises people, and is correct: **a service cannot read another service's
files, and cannot see its neighbours' secrets.** As root, `cat` a manifest, read the unit, and
the connection string is a variable name. That is the design working, not a permissions bug. If
a service genuinely needs something from another service, it declares an edge and gets a
credential scoped to that edge.

### previews

```sh
weedr service add myapp-preview/feature-login --from myapp-staging
furrow preview drop myapp-preview feature-login
weedr service remove myapp-preview/feature-login               # alias: rm
```

Every verb takes the ref **raw** — `feature-login`, `feature/x`, anything a poke names. The
escaping to a directory name, a unit name and a registry key is internal, which is why
`feature/x` and `feature-x` can never collide.

`weedr service remove <name>/<ref>` removes **one instance**: it stops that instance's units,
deletes its directory, releases its `seed`, and frees its publications. The service and every
sibling instance are left alone, and a ref that names no instance is refused. This is the verb
the cap's eviction and `furrow preview drop` both call, so there is one removal path rather than
two.

Removing the whole service — `weedr service remove myapp-preview` — is **refused while any
instance exists**, and the refusal names them. Remove those first. `weedr service purge` is
refused for an instance, and the reason is not politeness: an instance's volumes are the
service's data, so purging one would destroy the service's.

Instances live in the service's home, one directory each, named by the escaped ref. The cap is
the `cap` on the `preview` track in `/etc/guarden/guarden.toml`, and it is counted **per
service** — per workload and environment — never per project, because two repositories may
declare the same project name. When a create would exceed it, the oldest instance is removed
first, so the cap is never briefly exceeded.

`cap` lives only on an instance track's `[[environments]]` block. A `kind = "slot"` track must
not carry one and a `kind = "instance"` track must; either mistake is exit 2 naming the track,
and there is no top-level `[preview]` table to disagree with it.

A preview appears at a **path** on one host, not at a host of its own:
`preview.<base host>/<ref>`. A manifest's route `host:` is the full base host (for example
`example.com`), and the track's `host_prefix` is prepended once: `example.com` on production,
`staging.example.com` on staging, and `preview.example.com/<ref>` on preview. The ref is a path
segment, which is why previews need no wildcard certificate and no per-ref DNS. No tunnel zone
or other domain is appended to a route name.

Every instance of one preview service shares the service's uid, home, image store, podman secret
store and the other instances' directories. An allowlist of `*` will build an instance for any
ref a poke names, including a fork from outside your own repositories, and that instance can
read the others' credentials. If a repository has outside contributors, narrow the allowlist or
make the fork its own service.

---

## Deploying

```sh
furrow deploy <name[/ref]> --from poke <project>@<sha>
furrow deploy <name> --now               # skip queue position for this request
furrow queue list                        # what is waiting, in what order, and any failure
furrow status
```

The order is fixed, and the order is the point: ensure the service exists, render, build, gate,
stop, install and start. The build and the gate both land **before** the stop, so a broken
Dockerfile or a missing credential on a gated track fails without taking anything down. The
failure message names the reason and the key. On a track with `gated = false` a missing key is
one `warning:` line and the start proceeds.

The build step is a mutator verb:

```sh
weedr service build <name>
```

It runs `podman build` **as the service user**, tagged with the image reference the manifest
names. It is a `weedr` verb rather than something `furrow` does itself for two reasons: an
unprivileged `furrow` cannot become the service user, and the subuid range belongs to the service
user and only it may map container-root into it. `furrow` never touches podman.

The first step is how a poke creates a service: if there is no registry entry, `furrow` calls
`weedr service ingest <name> --from poke <project>@<sha>`, naming the project and sha it received
and never a path, since the mutator builds the staging location itself. `ingest` has no flag that
could grant a port, because the grant is
the separate verb `weedr port open`, which `furrow` may not run.

Only builds are queued, and lanes bound builds only. `build.lanes` in `guarden.toml` is how many
builds may be in flight; the `queue` lock covers enqueue and dequeue. Deploys are bounded
separately: one deploy of one service holds `deploy-<service>` from its first step to its last, so
two deploys of the same service cannot overlap and write its units over each other, while
different services proceed in parallel. That lock is what delivers "a deploy racing another
deploy leaves half-written units" — the queue serialises builds, not deploys, so raising
`build.lanes` retires build serialisation and never had deploy serialisation to retire. A deploy
that pulls a prebuilt image competes for no resource with anything and does not go behind a build
lane; it still takes `deploy-<service>`.

`furrow queue list` keeps the last failure's message. That is usually all you need.

Queue state lives in `/var/lib/guarden/queue`, on disk. The locks that protect it are tmpfs under
`/run/guarden/locks`, which is the right split: a request that was acknowledged must not be
lost because the box rebooted, and a lock that outlives a reboot would only be a stale lock.

`--json` is available on the read verbs spec 1.2 lists, and 1.2 gives each verb's field set.
When you are writing a check, use the JSON.

---

## Ports and the firewall

**The firewall on this box is `ferm`.** guarden does not use `ufw` and `ufw` is not installed on
a guarden host. `soil packages` installs `ferm`; `ufw` is uninstalled. No `ufw` rule is ever
written or reconciled. If you find a `ufw` rule, something outside guarden put it there.

```sh
ferm --version
```

SSH access is guaranteed structurally: `00-ssh.conf` in `/etc/guarden/firewall/` is root-owned
and seed-once (written only if absent, so an operator's port edit survives reinstall). Its
accept is the first rule of its own `guarden-ssh` chain, and `INPUT`'s first rule after
conntrack and lo is `jump guarden-ssh;`. `soil firewall --apply` **refuses** (exit 1, installs
nothing) unless all of: the file exists, is 0600 root:root, its accept is first in
`guarden-ssh`, and the INPUT jump is first.

```sh
weedr port list
weedr port open <name> 8080/tcp
weedr port close <name> 8080/tcp

weedr tcp list                       # claimed slots and the free ones
weedr tcp open <name> <label> tcp0    # carry one protocol: tcp route on an edge slot
weedr tcp close <name> <label>

weedr firewall list                                  # every rule, installed or pending, and who asked
weedr firewall open <name> <rule-name>               # install one a manifest asked for
weedr firewall close <name> <rule-name>              # withdraw it
```

Everything `weedr` renders is derived from the union of the grants in every
`/etc/guarden/services/*/overrides.toml`, and every change prints the diff before installing it.
Render, diff and install happen under one `firewall` lock, so two grants in a row cannot install
out of order. If a port is open and should not be, find the grant:

```sh
grep -A3 '\[ports\]' /etc/guarden/services/*/overrides.toml
```

To see what guarden *intends*, read the files the two programs write:

```sh
cat /etc/guarden/firewall/50-services.conf
cat /etc/guarden/firewall/services/*.conf
```

`soil firewall` writes `10-framework.conf` and `20-ingress-nat.conf`; the mutator writes
`50-services.conf` and `services/<name>.conf`. The two programs' files are disjoint and each
has exactly one writer, so a rule that appears in both is a defect. `50-services.conf` is the
only file a granted firewall rule can reach: `10-framework.conf` is the policy baseline and no
grant touches it.

To see what the host is *actually running*, read the ruleset. These are ferm files, and ferm
compiles them to iptables, so the live rules are directly visible — an earlier version of this
runbook said otherwise and that error is what let a wrong claim about the masquerade survive:

```sh
iptables-save                 # filter: the uid-matched accept/drop set, and any granted rules
iptables-save -t nat          # nat: the DNAT rules, and nothing that should masquerade
```

The two can legitimately differ — an edit to a `.conf` that has not been converged yet, or a
rule another tool added — and that difference is the thing worth finding. If the live set does
not match the file, the fix is `soil firewall --apply` or a `weedr port`/`weedr firewall`
mutation, not editing either by hand.

`weedr port list` is the human-readable inventory of ports: every service, its requested ports,
its granted ports, and what is pending. `weedr firewall list` is the same idea for rules, and
neither one of them replaces the other.

**A grant is never a bind.** No service ever binds a non-loopback address, and there is no such
thing as a private grant versus a public one. A granted public port becomes a `DNAT` from that
port on the ingress interface to the service's own loopback publication. **A port the manifest
did not request cannot be granted** — the command refuses with exit `2` and names the `ports:`
entry it would have to be, because a grant is a translation to a publication and an entry
naming only a public port names no container. The manifest asks, the admin decides.

**A granted port is not proof that anything can reach it.** The grant is a rule; reachability is
a property of the whole path, and only a request from a second machine demonstrates it (see
"there is no masquerade, and there never was" below).

The firewall's job inside the host is to stop a service *connecting* to a publication it did not
declare an edge for, not to stop a service *listening* on a port of its own choosing — nothing
polices that at runtime. Public access for HTTP is the edge's job, and it is a grant like any
other. `soil firewall` owns the rest: ssh, fail2ban.

### a service asking for a rule of its own

Most traffic goes through the edge, so most manifests never mention a firewall. Some services
cannot be reached through it — a WireGuard endpoint, a full node's peer port — and those
services **ask**:

```yaml
# .guarden/service.yml
firewall:
  - name: wireguard-peer        # a stable name; the grant names this
    rule: "-p udp --dport 51820 -j ACCEPT"
```

The ask installs nothing. It is recorded and stays pending until you grant it:

```sh
weedr firewall list
weedr firewall open wg-production wireguard-peer
weedr firewall close wg-production wireguard-peer
```

`weedr firewall list` is the command you want when something is open and you do not know why:

```
RULE                                  CHAIN         STATE      SERVICES
-p udp --dport 51820 -j ACCEPT       guarden-svc   installed  wg-production wireguard-peer, wg-staging wireguard-peer
-p tcp --dport 22 -j ACCEPT          guarden-svc   pending    myapp-staging admin-ssh
```

Every rule is listed **once**, with every service that asked for it behind it — each entry
written `<service> <the name the manifest gave the rule>` — because two
services asking for the same line get one rule. `weedr firewall close` on one of them leaves
the rule in force while the other still asks; the rule goes when the last one closes. The grant
lives in `[firewall] allow` in that service's `overrides.toml`, and it is removed with the
service.

Three things to know before you grant one:

- **You are agreeing to a line of firewall text, not to a service's intentions.** A rule whose
  match is broader than its author expected reaches everything the match covers. Read the
  `rule:` in the manifest; that is the whole of what is being installed.
- **A granted rule is rendered above the default deny.** That is deliberate — a grant that could
  never match would be useless — and it means a rule matching `-o lo` and accepting really does
  reopen loopback for exactly that match. Nothing else about the deny changes, and the deny is
  still the last line of the chain.
- **A request can only add.** It may not flush a chain, set a policy, reorder guarden's own
  rules or name a chain guarden does not render, so a manifest cannot undo the baseline and
  cannot install its own policy.

A poke leaves these pending exactly as it leaves a port pending, and says so in the push's log
with the command to run. `weedr firewall open` is root and on no sudoers rule, so no deploy path
can reach it.

Every rule guarden writes is IPv4 only, because `soil` disables IPv6. There is no ip6tables set
to go looking for, and if you re-enable IPv6 you are outside what this was designed or tested
for.

**Two host invariants guarden depends on and cannot enforce are detected, not merely refused.**
`soil sysctl --check` and `weedr service list` both report:

- IPv6 has been re-enabled. Every rule in the mutator's firewall files is IPv4.
- `net.ipv4.ip_unprivileged_port_start` is not `1024`. `soil sysctl` **sets** it and owns the
  key, so this is drift against a value guarden converges rather than against a convention
  somebody has to honour. If it has been lowered — and a base image that ships `0` is the
  ordinary way that happens — unprivileged processes can bind ports below 1024 and the edge's
  public ports are no longer exclusively the kernel's. The check is against `1024`, not against
  "the distribution's default", precisely so that such a host is reported.

Either one puts the box outside this design. Both are reported, not corrected — guarden will not
change a sysctl an operator set on purpose.

### how 80 and 443 get here

The kernel holds the public ports and forwards them. `soil sysctl` sets
`net.ipv4.conf.<ingress-if>.route_localnet=1` on the ingress interface and nowhere else — without
it the kernel drops packets DNATed to `127.0.0.1` that arrived on a non-loopback interface as
martians — and `soil firewall` writes the three edge forwarding rules into
`20-ingress-nat.conf` from the enabled modules' declared ingress:

| arriving on | protocol | forwarded to | serves |
|---|---|---|---|
| the ingress interface | `tcp/80` | the edge's publication | the HTTP-to-HTTPS redirect |
| the ingress interface | `tcp/443` | the edge's TLS publication | TLS termination |
| the ingress interface | `udp/443` | the edge's TLS publication | HTTP/3, additive |

The edge's publications are allocated from `ingress.publication_range`, so read them rather than
assuming a number:

```sh
weedr service list
```

There is a second address in this design and it is easy to confuse with the publications, so it
is worth naming here. A rootless **container** cannot dial `127.0.0.1` on the host; it can dial
the address pasta maps, which is the container's **default gateway** — pinned to `10.0.2.2` by
the `[network] pasta_options` set and recorded in `guarden.toml` as `ingress.alias`:

```sh
grep -A3 '^\[ingress\]' /etc/guarden/guarden.toml   # alias = "10.0.2.2"
grep -A4 '^\[network\]' /etc/guarden/guarden.toml   # the pinned set the alias is derived from
```

`ingress.alias` appears in the `AddHost=` line `loom` writes into a consumer's units, so
`<provider>` resolves, and in the generated `/var/lib/guarden/tunnel/hosts` list and the
root-managed fenced host `/etc/hosts` block (below) — and in **no firewall rule**, because pasta
has already translated the address to `127.0.0.1` by the time the kernel's packet path sees the
connection. It is a constant and it cannot drift: it does not come from the host's route, and a
new gateway, a VPS migration or a VPN changes nothing about it. The one host state that can
collide with it is a route of your own inside the reserved `10.0.2.0/24`; `soil sysctl --check`
warns when one exists, and the remedy is the range change below — not an edit to the alias.

The tunnel hosts list is generated by `roots`:

```sh
sed -n '1,40p' /var/lib/guarden/tunnel/hosts
```

```
# Generated by roots. Cloudflared private hostname resolution.
<ingress.alias> <the dashboard hostname when enabled>
<ingress.alias> <each tunnel-destination HTTP route host, previews included>
```

`roots` writes the configured `ingress.alias` with no synthetic localhost entries. The list
carries one `<ingress.alias> <host>` line for the dashboard when `[edge] dashboard = "tunnel"`
and every tunnel-destination HTTP route host, previews included, lowercased and deduplicated
with the first occurrence winning. TCP tunnel routes (`protocol: tcp`) are excluded: they are
plaintext slot routes and need a locally managed tunnel. Under a remotely managed tunnel the ingress rows are inert and this list is the private-hostname source; a locally managed connector
reads the ingress rows as well.

The active resolver is the **root-managed fenced block in host `/etc/hosts`**, written from that
list by `weedr hosts sync`:

```sh
sed -n '/# BEGIN guarden cloudflared/,/# END guarden cloudflared/p' /etc/hosts
```

`guarden-hosts.path` (installed, enabled and started by `soil install`) watches the directory
with `PathChanged=/var/lib/guarden/tunnel/` and triggers `guarden-hosts.service`, whose
`ExecStart=/usr/lib/guarden/bin/weedr hosts sync` is absolute and the unit sets
`StartLimitIntervalSec=0` so rapid canonical writes do not disable the watcher with systemd's
start limit. The sync runs as root under the `hosts` lock (last in
`conf.LOCK_ORDER`), validates every canonical alias and hostname strictly, refuses host-local
or reserved managed names (`localhost`, `*.localhost`, `localhost.localdomain`, `ip6-localhost`,
`ip6-loopback`, or the host's own hostname and dotted short label) before writing anything,
preserves every byte outside the fence exactly (including trailing newlines and CRLF), refuses
malformed input or malformed fence markers without touching `/etc/hosts`, treats a missing
canonical file as zero entries and removes the fence, creates a missing `/etc/hosts` as
`0644 root`, refuses symlinks
and non-regular targets, and is a no-op when the bytes are already identical. There is no backup
per sync; `/var/lib/guarden/tunnel/hosts.pre-retirement.bak` is historical and not a rollback
source.

**Resolver precondition.** When managed entries are non-empty, `weedr hosts sync` requires
the first nameserver in `/etc/resolv.conf` to be the systemd-resolved stub `127.0.0.53` and
probes it over raw UDP and TCP for a candidate that actually exists in the host `/etc/hosts`
(the host hostname, `localhost`, or any hostname in the host file); a stub that listens but
does not answer fails with the fence untouched. When the host hosts file has no usable
candidate the pre-probe is skipped safely, and the post-write verification still decides the
outcome. After writing the fence it verifies the first managed hostname over raw UDP and
TCP against `127.0.0.53` returns the configured alias, with bounded retries for
systemd-resolved's at-most-~2 s `/etc/hosts` recheck; on failure it restores the previous
`/etc/hosts` bytes and exits non-zero. `resolvectl flush-caches` is best-effort with a visible
warning, but it alone does not refresh resolved's `/etc/hosts` snapshot, so allow up to about 2 s
for a changed name. If the canonical list is missing or empty the fence is always removed
without requiring the stub. An operator entry outside the fence with the same name is warned
about and left untouched; when both exist, systemd-resolved can return multiple addresses.
When several managed names share the alias, systemd-resolved may answer a later name by
synthesizing a CNAME to the first name for that address, so the raw response can carry two
answers (a CNAME and one address record) for the one alias address. Cloudflared resolves private
names through its default resolver path: container
`/etc/resolv.conf` -> pasta DNS -> host systemd-resolved stub -> `/etc/hosts`. Before any deploy
that relies on this, run the same raw UDP and TCP probe on the VPS: the historical
`BACKLOG-server-dns-systemd-resolved.md` incident had the stub listening but not answering raw
DNS, and that condition blocks deployment.

`cloudflared-production.container` runs `tunnel --config /etc/cloudflared/config.yml run` with
`/var/lib/guarden/tunnel:/etc/cloudflared:ro` as its configuration mount; the retired sidecar and
`--dns-resolver-addrs` are gone. The fence is resolution only: it adds no firewall rule and no
publication.

### upgrading from the DNS sidecar (approval-gated)

Snapshot `/etc/hosts` manually first; there is no per-sync backup:

```sh
sudo cp -a /etc/hosts /root/hosts.before-retire-sidecar
git -C /usr/local/src/guarden pull
sudo /usr/lib/guarden/bin/soil install --apply   # old installed binary: installs the new code
sudo /usr/lib/guarden/bin/soil install --apply   # new binary: sweeps retired files and the watcher
sudo /usr/lib/guarden/bin/soil install --check
sudo weedr module add cloudflared                # or: sudo weedr service reprobe cloudflared-production
sudo -u guarden /usr/lib/guarden/bin/roots sync
sudo systemctl --user --machine cloudflared-production@ stop cloudflared-dns.service 2>/dev/null || :
sudo weedr service restart cloudflared-production
sudo weedr hosts sync
```

The two `soil install --apply` passes are required because the first runs the old installed soil
(before the new sweep exists) and the second runs the new binary; alternatively run
`sudo PYTHONPATH=/usr/local/src/guarden/src python3 -m guarden.soil install --apply` from the
checkout. `module add`/`reprobe` renders no sidecar, stops/removes the stale unit, runtime and
guarden-owned drop-ins while preserving the operator's `90-admin.conf` and keep-id pin, and
prunes `/usr/lib/guarden/lib/guarden/tunnel_dns.py` from `cloudflared-production`'s
`[mounts] allow`. `roots sync` regenerates the canonical list; the running connector's argv is
only replaced by `weedr service restart cloudflared-production` (module add/reprobe does not
replace a running argv). Then verify:

```sh
sudo sed -n '/# BEGIN guarden cloudflared/,/# END guarden cloudflared/p' /etc/hosts
systemctl is-enabled guarden-hosts.path && systemctl is-active guarden-hosts.path
systemctl --user --machine cloudflared-production@ is-active cloudflared-production.service
systemctl --user --machine cloudflared-production@ show cloudflared-production.service --property=ExecStart
```

There must be no `cloudflared-dns` service/container and no `--dns-resolver-addrs` in argv, and
`/usr/lib/guarden/lib/guarden/tunnel_dns.py` and the module sidecar source must be gone.

### downgrading to the DNS sidecar

Roll back in this order so the new installed soil does not reinstall the watcher: check out the
prior commit; restore the old programs and modules from the old checkout **before** removing the
watcher; then remove the watcher and restore the sidecar module:

```sh
git -C /usr/local/src/guarden checkout <prior-commit>
sudo PYTHONPATH=/usr/local/src/guarden/src python3 -m guarden.soil install --apply
sudo rm -f /usr/lib/guarden/installed-files
sudo systemctl disable --now guarden-hosts.path guarden-hosts.service
sudo rm -f /etc/systemd/system/guarden-hosts.path /etc/systemd/system/guarden-hosts.service
sudo systemctl daemon-reload
sudo weedr module add cloudflared
sudo weedr service restart cloudflared-production
# the restored old unit's Requires= starts cloudflared-dns.service with the connector
# optional: old weedr hosts retire
```

A leftover host fence is benign under the old static-resolver code;
`hosts.pre-retirement.bak` is not a current rollback snapshot.

The connector credential has two root-owned forms selected by `[ingress] tunnel_auth`:

```toml
[ingress]
tunnel_auth = "file"   # default: TUNNEL_CREDENTIAL mounted at /run/secrets/TUNNEL_CREDENTIAL
# tunnel_auth = "token"  # TUNNEL_TOKEN in the container environment (remote-managed tunnel)
```

With the default `"file"`, cloudflared's config carries `credentials-file:
/run/secrets/TUNNEL_CREDENTIAL`; plant the Cloudflare tunnel credential JSON with:

```sh
sudo weedr secret set cloudflared-production TUNNEL_CREDENTIAL
```

For a remotely managed tunnel using `tunnel_auth = "token"`, keep `tunnel_id` empty and plant the
tunnel token (from the Cloudflare dashboard or `cf tunnels token get <id>`) on stdin:

```sh
sudo weedr secret set cloudflared-production TUNNEL_TOKEN
```

The rendered unit then asks for `Secret=TUNNEL_TOKEN,type=env` and no credential file; the generated
config omits `tunnel:` and `credentials-file:`. The gated track refuses to start until the selected
secret exists; restart `cloudflared-production` after planting or rotating it. Environment
injection exposes the token to the service user/root through the container environment and
`podman inspect` (unlike the mount form); it is never written to the unit/config/rendered files.

**A mapping that stops working has no host-side check.** The trade is stated plainly: with
the alias derived from configuration, nothing on the host can tell a working mapping from a broken
one — the first symptom is a 502 at the edge, or a refused connection inside a container, and
nothing in guarden's reporting says why. What catches a podman or pasta change before your users
do is the golden VM's hop suite (`tests/t130-alias.sh`), which runs the real container against the
real listener.

Those are the edge's three ingress ports and there are no others. Every other number in
`weedr port list` — 8096, 32400, 5001, 20000 and the rest — is a publication a service exposes
on loopback for the edge to dial. Those get no forwarding rule and need none.

That is **three forwarding rules, not two**: a forwarded udp port is a different protocol and a
different nat rule, and anything that counts the edge's rules counts three. `443/udp` is HTTP/3,
which the edge serves from the same TLS publication as `443/tcp`. It is an additive optimisation
and nothing else depends on it: a browser, a proxy or a network that cannot use HTTP/3 loses
nothing, and removing the rule breaks nothing. A service's own granted port adds one more rule,
in the other file, on the same shape.

### moving an existing host onto the pinned alias

A host installed before the pin keeps the `pasta_options` it was installed with, and the new
validation **refuses it** — exit `2` naming `[network] pasta_options` — until you replace the
set with the pinned one:

```toml
[network]
pasta_options = [ "--map-gw", "--ipv4-only", "-a", "10.0.2.100", "-n", "24", "-g", "10.0.2.2" ]
```

Then `soil install --apply` derives `ingress.alias` from the `-g` value and writes it, and the
alias is a constant from then on. But the units already on the box were rendered with the
**old** alias, and nothing re-renders them on its own: **every service must be re-deployed
once** (or its consumers re-rendered), or its containers resolve their dependencies to the old
gateway and fail. One service at a time, through whatever re-renders it — `weedr service add`'s
reconcile or the next `furrow deploy` — and every preview instance with it.

The check that says it is done — no rendered consumer unit names anything but the alias your
config pins. It reads the alias out of `guarden.toml` rather than hardcoding the default, so it
stays true on the range-change path below:

```sh
alias=$(sed -n 's/^alias = "\(.*\)"$/\1/p' /etc/guarden/guarden.toml | head -1)
grep -rI 'AddHost=' /var/lib/guarden/services/*/home/ | grep -v ":$alias$"
# nothing printed: every consumer unit resolves its providers through the pinned alias
```

Any line it prints is a service that has not been re-deployed yet. And if your own LAN uses
`10.0.2.0/24`, do not live with the overlap: change the range in the one place it is written —
the three values `-a`, `-n` and `-g` in `[network] pasta_options` — re-run `soil install
--apply`, which derives the new alias, and re-deploy as above.

### there is no masquerade, and there never was

```
net.ipv4.conf.<ingress-if>.route_localnet = 1        # soil sysctl, per interface
nat PREROUTING  -i <ingress-if> -p tcp --dport 80  -j DNAT --to-destination 127.0.0.1:<pub>
nat PREROUTING  -i <ingress-if> -p tcp --dport 443 -j DNAT --to-destination 127.0.0.1:<pub>
nat PREROUTING  -i <ingress-if> -p udp --dport 443 -j DNAT --to-destination 127.0.0.1:<pub>
```

That is the complete forwarding set. **There is no fourth line.** An earlier version of this
runbook claimed a `nat POSTROUTING … -d 127.0.0.1 --dport <pub> -j MASQUERADE` was mandatory
and that omitting it produced a box that looked healthy from the inside and was unreachable from
outside. That was wrong, and it survived a long time because this document told you the
firewall files were ferm source and that `iptables -S` "shows you nothing" — which is not true,
ferm compiles to iptables, and that command is the one that would have shown the rule was
absent. **The live ruleset is always inspectable:**

```sh
iptables-save -t nat          # the running DNAT set, not the rendered source
```

If you see a `MASQUERADE` in there, it is not part of this design. It cannot be doing anything:
after the DNAT the packet is local and never reaches `POSTROUTING`, and on the reply the
destination is the client, so a rule matching `-d 127.0.0.1` in `POSTROUTING` matches no packet
in either direction.

What *is* load-bearing is `route_localnet`. Without it the kernel treats a packet addressed to
`127.0.0.1` arriving on a non-loopback interface as a martian and drops it silently:

```sh
sysctl net.ipv4.conf.<ingress-if>.route_localnet      # must read 1
```

**A forwarded port still cannot be tested from the box.** A health check, a smoke test and a
`curl` to the public name all pass on a box where nothing outside can connect, because locally
generated traffic never traverses `PREROUTING`. The only diagnostic that distinguishes working
forwarding from none is a request from a second machine, and that is what the golden-VM check is
for.

A service's own granted port gets the same single DNAT in `50-services.conf`.

`REDIRECT` is not used anywhere, deliberately: it rewrites the destination to the incoming
interface's own address, and the edge listens on loopback only, so nothing would be listening
there.

Two consequences that look like faults:

- **Check the edge on its publication, not on the public host name.** Locally generated traffic
  does not traverse PREROUTING, so a request the box makes to its own public address never
  reaches the forwarding rules. A health check, a smoke test and the structural verification all need the
  loopback address, and the only hairpin there is not.
- **There is no hairpin NAT.** A laptop on the same local network cannot reach the box by its
  public name. That is expected, and reaching the box from there is an ssh port, not 443.

### the edge's API and dashboard

Traefik's own API and dashboard are a control surface, not ingress, and they are not forwarded.
On this box the API is published on a loopback high port with its grant restricted to the
operator's uid, so it is reachable from an ssh session and from nowhere else:

```sh
weedr port list | grep -i traefik
```

Disabling it instead — removing `api.dashboard` and `api.insecure` from the edge's static
configuration — is the other acceptable answer, and the module owns the choice: no manifest can
turn it on and no grant can forward it.

**A tunnel-only dashboard is opt-in and off by default.** `[edge] dashboard = "tunnel"` in
`/etc/guarden/guarden.toml` renders the dashboard only on the TLS `warpsecure` entrypoint at
`traefik.<tunnel_domain>`. It never reaches `web` or `websecure`, so a direct dial to the box's
443 cannot serve it:

```sh
grep -A3 '^\[edge\]' /etc/guarden/guarden.toml
sudo -u guarden roots sync
sudo grep -A4 'traefik-dashboard' /var/lib/guarden/edge/dynamic/traefik-dashboard.yml
```

The barrier for `tunnel` is **not** something guarden can check, and guarden no longer tries.
The hostname is not public DNS, so only a client with the tunnel's DNS reaches it, but any such
client reaches the dashboard without a login. Protection is yours to configure in the Cloudflare
dashboard (Access or a Gateway policy for the host). `off` renders no file and no ingress row,
and `roots sync` sweeps the old ones.

### private hostname routes and the WARP boundary

Hostname routes, Access applications and DNS records for private or published names are
created by the operator in the Cloudflare dashboard. guarden renders the tunnel ingress rows and
holds no Cloudflare API token for route exposure; a manifest's `cloudflare`/`access` keys are
accepted for one compatibility cycle with a warning and ignored. Root `weedr hosts sync` is the
host-level action that converges the fenced `/etc/hosts` resolution block (and is triggered by
`guarden-hosts.path`); `weedr hosts retire` no longer exists.

**The baseline is open to every device enrolled in the Cloudflare Zero Trust organization.**
A WARP client that is enrolled can reach private hostname routes by default; Access
applications and Gateway policies are optional later security layers you configure yourself.
Per-ref isolation is not available on one shared preview hostname.

Split-tunnel and Local Domain Fallback behavior is a **manual client-side prerequisite**, and
Cloudflare's own documentation conflicts on it: the 2026-10-12 page says the default
initial-resolved ranges are managed automatically, while the 2026-10-20 private-hostname page
still instructs an explicit include/exclude split tunnel. The conservative operator check is
that WARP split tunnel forwards `172.64.128.0/20` and the IPv6 range and that Local Domain
Fallback excludes every private hostname TLD; custom ranges remain a manual client setup, and
Chrome 142+ Local Network Access affects legacy or custom CGNAT ranges. `cloudflared` is pinned
at `2026.11.0` in the shipped module; there is no sidecar image or responder script.

The repeatable live acceptance harness is `tools/warp-e2e` on the operator's laptop. It needs an
authenticated `cf` CLI and a connected WARP client; it creates a temporary remotely-managed test
tunnel and exact `e2e-<nonce>.test.guarden` hostname routes, cuts a throwaway VM, plants the test
token via stdin, probes every row from WARP, and removes the VM, routes and tunnel on exit. It
never changes the live tunnel or its routes.

### after a tunnel route change, the tunnel restarts itself

`roots sync` runs as `guarden` and writes `/var/lib/guarden/tunnel/config.yml` (and the canonical
`/var/lib/guarden/tunnel/hosts` list) through the atomic write protocol only when the rendered
bytes differ. An identical sync leaves the file untouched, mtime and inode included. A hosts-only
change rewrites `hosts` only; the root `guarden-hosts.path` watcher then converges `/etc/hosts`,
so the connector needs no restart, and systemd-resolved can lag up to about 2 s.

When `config.yml` bytes do change, `roots sync` also rewrites the marker
`/run/guarden/tunnel-restart/generation`. That directory is runtime state on tmpfs: it is gone
at boot and recreated by tmpfiles, and the connector starts with the current config, so no
marker is needed after a reboot. The `cloudflared` module ships
`cloudflared-production-restart.path` and `cloudflared-production-restart.service`; `loom`
renders them from the module's trusted source and `weedr` installs them into the
`cloudflared-production` service home at `.config/systemd/user/`. The generated connector unit
`cloudflared-production.service` (from `cloudflared-production.container`) carries
`Wants=cloudflared-production-restart.path`, and `weedr service start` also starts the path unit
explicitly so an upgraded host does not leave the watcher dormant. The watcher runs in the
**`cloudflared-production` user manager**, not in root's system manager.

The path unit watches `/run/guarden/tunnel-restart`; it also names
`/var/lib/guarden/tunnel/config.yml`, but `/var/lib/guarden` is `0751` and systemd's path
watcher requires read permission on every ancestor, so the runtime marker is the working
trigger and the config path is not. The marker activates the oneshot, which runs as the
**`cloudflared-production` user**:

```sh
/usr/bin/systemctl --user restart cloudflared-pod.service
```

The generated container unit `BindsTo=cloudflared-pod.service`, so restarting
`cloudflared-production.service` alone stops the pod and fails the dependency; restarting the
pod starts the connector through the pod unit's generated
`Wants=cloudflared-production.service`. No root daemon and no operator restart are involved.
To inspect the watcher and connector, use
the same user manager:

```sh
user=$(id -u cloudflared-production)
sudo -u "#$user" env XDG_RUNTIME_DIR="/run/user/$user" \
  systemctl --user status cloudflared-production-restart.path
sudo -u "#$user" env XDG_RUNTIME_DIR="/run/user/$user" \
  systemctl --user status cloudflared-production-restart.service
sudo -u "#$user" env XDG_RUNTIME_DIR="/run/user/$user" \
  systemctl --user status cloudflared-production.service
```

The module renders the pod file `cloudflared.pod` with one container unit:
`cloudflared-production.container` (`cloudflared-production.service`). There is no sidecar unit
and no `After=`/`Requires=` on a DNS service; an ingress change restarts the connector by
restarting `cloudflared-pod.service`. A module upgrade sweeps stale module-rendered `.container` units (stopping the
stale user service, removing the unit, instance mirror, wants link, service-home source copy and
only guarden-owned drop-ins/empty directories, never an operator file such as `90-admin.conf`),
runs the service user manager's `daemon-reload`, and verifies the stale unit and container are
gone. The sweep does not restart active rendered connectors; a running connector picks up a new
argv only through the tunnel-config path and oneshot or an explicit `weedr service restart
cloudflared-production`. Stopping or removing the service stops both the `.path`
unit and its triggered `.service` oneshot before the connector units.

Traefik does watch its own dynamic directory, so a route change that stays on an existing
entrypoint needs no restart of the edge.

### the origin allowlist

`[edge] origin_allowlist = "cloudflare"` restricts **external 443** to Cloudflare's published
ranges. It is off by default and it only narrows the edge: loopback traffic (cloudflared's own
dial, WARP through the connector, health checks) is accepted before the check, and port 80 is
untouched because ACME HTTP-01 needs it.

```sh
grep -A2 '^\[edge\]' /etc/guarden/guarden.toml
cat /etc/guarden/cloudflare-ips.conf          # IPv4 lines are what the firewall renders
systemctl status guarden-cloudflare-ips.timer # weekly refresh, Persistent=true
sudo weedr firewall check                     # names the range count, or refuses
sudo weedr firewall sync                      # re-render after editing the file
```

The ranges file is owned by `guarden-cloudflare-ips.timer`, which runs `cfranges` and then
`weedr firewall sync`. A refresh that cannot reach Cloudflare, or whose body names no IPv4
prefix, leaves the previous file in place and exits non-zero: an empty allowlist would lock the
tunnel out of 443. Editing the file by hand is supported — the timer's next successful run
replaces it — but a malformed line or a missing file makes `weedr firewall sync` and
`weedr port open` fail with exit 1 rather than load a ruleset with an empty allowlist.

Two limits are worth knowing. The host's firewall is `iptables-legacy` and IPv6 is pinned off,
so only IPv4 prefixes are rendered; the file may carry v6 lines and they are ignored. And the
deny is on the **original destination port** (`ctorigdstport 443`), because DNAT has already
rewritten the packet to the edge's publication by the time `guarden-in` sees it.

---

## Credentials

```sh
weedr secret set <name> <KEY>      # prompted, with echo off
weedr secret list <name>           # names and whether they are set; never values
```

A value is encrypted with `systemd-creds` into `/etc/guarden/creds/<name>/<KEY>.cred`, and
materialised into a podman secret of the same name in that service's store. Inside the container
it arrives **as a file** under that name; an environment variable is available for a manifest
that genuinely needs one, but it is not the default because `/proc/<pid>/environ` and stack
traces leak it and every child process inherits it.

The trust boundary is worth stating because the mechanism is easy to overclaim, and an earlier
version of this runbook overclaimed it. **A credential is protected from every other service,
and it is not protected from the host's storage or from a backup of it.** The encrypted blob in
`/etc/guarden/creds/` is unreadable at rest by anything but the one service that owns it — it is
in no snapshot of a service's state and in nothing a filesystem backup of `/var/lib` carries.
But the materialised podman secret store is **cleartext inside the service's own `0700` home**
(`podman secrets` keeps them in the clear; the file mode is the protection), so a stolen disk,
a stolen `/var/lib` backup or a snapshot of anything containing that home yields every
credential in the clear. The correct statement is the narrow one: `systemd-creds` protects the
value on the host filesystem, and it deliberately does not protect it from the service that
owns it, because a rootless container shares that service's uid and the secret database lives
in that service's own home. If you are deciding what may leave this host, a backup carries the
credentials and the blobs. Scoping and rotation are the real
controls: one credential per declared edge, and rotation is `weedr secret set` followed by a
restart.

To materialise everything by hand after touching the blobs:

```sh
systemctl enable guarden-creds.path      # watch /etc/guarden/creds/ and materialise what changed
systemctl start guarden-creds-boot.service   # or materialise everything, once
```

Those two units are the only place a blob is decrypted, and they are root because the key is.
There is no `guarden-creds.service`; a runbook that named one would send an operator to start a
unit that does not exist and conclude the blobs had been re-materialised. The renderer
emits a *credential request* and never a value, because it has none. For a key the
manifest's schema marks `@required` or `@sensitive`, the generated unit carries
`Secret=<KEY>,type=mount` in the `[Container]` table **and nothing else**, and podman resolves
`<KEY>` from that service's own secret store and presents it at `/run/secrets/<KEY>`. A key
whose application needs a variable gets `type=env` instead, and it is the application that
decides, not the repository.

### if the encryption key is lost

**The key is stated once and nowhere else may imply otherwise.** `weedr secret set` encrypts with
`systemd-creds --with-key=host`, against the host key at
`/var/lib/systemd/credential.secret`. That is the one mode, and there is one key.

**`auto` is not used**, deliberately. Its meaning varies with the hardware: it prefers a TPM2 key
when it finds one. A host set up with `--with-key=auto` on a box that happened to have a TPM
would encrypt with a different key from the one this runbook describes, and nothing would say so
at the time. If you find `--with-key=auto` in a wrapper, that is the wrapper to fix, and the
blobs it wrote are encrypted with a key this runbook cannot tell you about.

**Lose the key and every credential on the host is unrecoverable.** Not weakened — unreadable.
Re-plant each one from the operator's own copy:

```sh
weedr secret set myapp-production STRIPE_KEY
```

There is no other consequence. Services, volumes, snapshots, publications and the firewall are
untouched; the materialiser will run again on the next `weedr secret set` and the next reboot. It
is the same single point as losing the values themselves, which is the deal for one operator and
one box.

The key is a single file at `/var/lib/systemd/credential.secret`, with no second copy anywhere.
Losing the VPS or the box itself therefore leaves every credential unreadable, and the operator
re-plants them from their own copy. Re-encrypting an existing blob is a `systemd-creds` operation
on the `.cred` file; re-planting with `weedr secret set` is simpler and is what the rest of this
section describes.

A service in a gated track that is missing a required key will not start. The message names it:

```sh
furrow deploy myapp-production --from poke myapp@9f2c1ab   # warning: waiting for the gate
```

The same condition on a track with `gated = false` is a single `warning:` line and the start
proceeds.

---

## State, snapshots, forks, rollbacks

```sh
weedr service snapshot <name>                       # does not stop anything
weedr service fork <target[/ref]> --from <service>[@<timestamp>]
weedr service rollback <name[/ref]> --to <timestamp>   # refused outright on a gated track
```

The `@` suffix on `--from` is a **time**, not a snapshot number: `2026-09-29T18:03:11Z`. A bare
number is refused with exit `2`, because one service with several state volumes has a different
number in each configuration and no single number names the set (spec §8.6).

There are two kinds of snapshot and they are governed differently, so read which one you have
before you trust it. A **routine** snapshot, made by the nightly `--all`, is tagged `timeline`
and lives by the volume's ladder. An **on-demand** snapshot — a fork source, or your own "before
the risky change" — is tagged `number`, and is what the pins below protect. `weedr service
snapshot` makes a routine one; a fork makes an on-demand one. There is no flag to choose.

A state volume's snapshots are listed by snapper, which owns them:

```sh
snapper --machine-readable json -c myapp-production-pgdata list
snapper -c myapp-production-pgdata diff 40..41
```

Read them as JSON. It renders a snapshot's `userdata` as a real object, so `important` is a key to
look up; the CSV output renders the whole map as one comma-joined quoted field, so a CSV consumer
ends up string-matching a blob. The fields that matter are `number`, `cleanup`, `date`, `userdata`
and `description`. Anything that parses snapper output — a check, a script, a program's own
`--json` — uses `--machine-readable json` and does not fall back to CSV.

**`--machine-readable` is a global option, so it goes before the command**, as above. Written after
`list` it is refused with `Unknown option '--machine-readable' for command 'list'`, and if you are
looking for a snapshot that is very much there, that error is the whole of what you will see. Two
other things about the document: it is an **object keyed by the configuration's name**, not a list,
so `jq '.[].number'` reads nothing and `jq '.["myapp-production-pgdata"][].number'` reads the
snapshots; and its first entry is **`number 0`**, which is the live subvolume rather than a
snapshot — it is described `current`, has no date and no cleanup tag, and the count you want is
one less than the length of that array.

A service's home is **not** snapshotted and carries no snapper configuration of its own: it
holds generated units, the image store, the podman secret database and build staging, none of it
worth keeping a moment of. A snapshot list for a service therefore only ever shows its `state`
volumes, and a `bulk` volume never appears at all — that is what "bulk" means, not a setting
somebody forgot.

A service may declare as many `state` volumes as it needs, and one snapshot covers all of them.
Each is a subvolume with its own snapper configuration named `<service>-<volume>`.

A `bulk` volume is a btrfs subvolume like any other and a container mounts it by its own path —
the subvolume itself — in a `Volume=` line, not a `.volume` unit (spec §6.3). It has no snapper
configuration, is never a fork or rollback source, and **is an empty subvolume after a fork**. It
is a subvolume on every path, the fork included — never a plain directory, because the path the
`Volume=` line names has to resolve to the same kind of thing on a fresh deployment and after a
fork. It is never cloned from a live volume: a copy as of an instant is not reproducible
afterwards, and a fork that quietly produced different data on two targets would be worse than an
empty one. Rebuild it instead, which is what the declaration promises.

btrfs has no atomic multi-subvolume snapshot primitive, so the volumes in one snapshot are each
internally consistent and may be microseconds apart from each other. A fork or a rollback
addresses the snapshot as a complete set of per-volume numbers and validates the whole set
before it moves anything; if one volume does not have that number, the command exits 1 having
changed nothing and names the volume. What the skew costs depends on the pair: a configuration
volume beside a media library does not notice it, and two volumes that had to agree
byte-for-byte would — which is a property the service records in its own documentation, not
something guarden can tell from a volume name.

Cloning a snapshot is a copy-on-write subvolume, so a fork costs no space and no time, and the
target's engine recovers it on start. The source snapshot is pinned for the duration of the
clone, by creating its pin file, and the pin is released when the clone is done — a failure
releases it too, so nothing is pinned forever. After a failed fork the target's previous
subvolumes are put back and it is started again; nothing is left half-swapped.

Rollback is a stop, a swap, and a start. It restores data only. Units, credentials and
configuration come from the manifest, so after rolling back a database, redeploy the service
too if the application schema also moved.

```sh
weedr service rollback myapp-production --to 2026-09-27T03:00:00Z
weedr service start myapp-production
```

---

## Pins

```sh
stakes pin myapp-production:pgdata@41 "before the risky change"
stakes unpin myapp-production:pgdata@41
stakes list                              # the pin files it owns, and which services name each as a seed
stakes query myapp-production:pgdata@41

weedr service list --json                # per state volume: totals, marked, oldest, newest, limits
```

A snapshot id is `<service>:<volume>@<number>`, and nothing else. A colon cannot appear in a
service name or a volume name, so the id is unambiguous: `other-app-production-pgdata-41` could
be a service called `other-app` with a volume called `production-pgdata`, and that is why the
dash form is not used.

**`stakes list` cannot report the per-volume figures, and does not pretend to.** `stakes` runs as
`guarden`; a service's tree is `0700` to that service. It reads the pin files it owns and the
registries, both `root:guarden` and both readable, and that is exactly what it reports. Anything
that requires reading a state volume is a root read, so it comes from `weedr service list
--json`: per state volume the total, the marked, the oldest, the newest, and the effective
`NUMBER_LIMIT` and `NUMBER_LIMIT_IMPORTANT` read back with `snapper get-config`. A monitoring job
polls the second for disk and snapshot counts and the first for what is pinned and who wants it.

A snapshot is marked as protected while any service was forked from it, or while you have pinned
it. The first is derived from the registries, so it needs no maintenance: evicting one preview
does not release a snapshot another preview is still using. Marking is a priority with a budget
rather than a promise — see below. To clear a pin you forgot about, unpin it.

### how a pin actually protects a snapshot

Retention belongs to snapper, not to guarden. There is no delete loop to find and no ledger to
reconcile: snapper's own cleanup algorithms do the deleting, on the `number`, `timeline` and
`space` algorithms the distribution ships. Nothing in guarden blocks snapper — a pin that
outlives its reason keeps one snapshot inside the archive window and nothing else.

What guarden does is mark. A root oneshot, `weedr pin sync`, reads the service registries and the
pin files, recomputes which snapshots must survive, and writes each one with `snapper modify` as
`userdata important=yes` with the `number` cleanup tag. It is a separate root action from
`stakes` because `stakes` runs unprivileged and writing snapper's metadata does not. Both halves
matter: `important` is read only by the `number` cleaner, and a snapshot is a candidate for that
cleaner only when its cleanup tag is `number`. It is idempotent, it adds before it removes, and if
its own state is unreadable it stops rather than clearing marks it cannot justify — a missing
registry directory means every existing mark stays.

Five units keep this moving, and a runbook should use these names: `guarden-pins.path` watches
the pin store and the registry and runs `weedr pin sync`; `guarden-pin-sync.timer` runs the same
reconciler hourly at `:45` as the safety net; and `guarden-snapshot.timer` at 03:15 daily starts
`guarden-snapshot.service`, which runs `weedr service snapshot --all` and then `weedr pin sync`. Snapper's own cleanup is
`guarden-snapper-cleanup.timer` at 04:30 daily, under the same lock. The whole trigger table is
spec §6.9.

**Writes never use `--no-dbus`.** Without the snapperd daemon there is no inter-process
coordination at all, so a write made that way can be lost with nothing reporting an error
anywhere. **If a mark or a snapshot does not appear to have landed, look for `--no-dbus` in a
wrapper before anything else** — the write did not fail, it was never coordinated.

**A pin is a priority with a budget, not a promise.** `NUMBER_LIMIT_IMPORTANT` is a min-max
range, and snapper's free-space pass uses the minimum. When the disk is genuinely filling,
snapper will reap a marked snapshot, oldest first. That is accepted: it only happens when the disk
is nearly full, which is itself the signal worth having.

**The reading that matters at three in the morning: a preview that cannot be re-forked from an
old snapshot means the disk is filling, not that something is broken.** Check `df` before you
check anything else.

The dial for that is one number: the low end of `NUMBER_LIMIT_IMPORTANT`, which is how many marked
snapshots the free-space pass keeps. The shipped default keeps eight. It is one of the values
`soil storage` owns in the state volume's snapper configuration, so raise it in the phase's
canonical values and re-apply — it is not a manifest key, and no repository can set it. Read the
effective value back with:

```sh
snapper -c myapp-production-pgdata get-config
```

### why the packaged cleanup timer is off

The reconciler and the cleanup must never run at the same time, and snapper will not enforce that
for us. Its per-configuration lock lives in the daemon, is advisory, and is released when a client
disconnects; the method behind `snapper modify` does not check it at all. The cleaner takes one
reference to the snapshot list and reuses it across all three of its passes, so a mark written
while a cleanup is running is silently lost, with no error anywhere.

So `soil storage` disables the distribution's packaged snapper cleanup timer and installs
guarden's own oneshot, and both it and the reconciler take one lock at
`/run/guarden/locks/snapshots.lock`. `snapper list` holds that configuration lock for its whole
duration, so a loop that lists repeatedly can stall cleanup; do not leave one running.

The second consequence of the same race is a value rather than a lock: `NUMBER_MIN_AGE` is set on
every configuration, so a brand-new snapshot is not a cleanup candidate until the reconciler has
had a chance to see it.

If you re-enable the packaged timer, you have put a second cleaner back on the box, outside
guarden's lock. Two cleaners can then run at once, and any mark written in that window is lost
without an error. If a marked snapshot is unexpectedly unmarked, check that the timer is still
disabled:

```sh
systemctl status snapper-cleanup.timer        # must be inactive
```

Every state volume's snapper configuration also sets `EMPTY_PRE_POST_CLEANUP=no`, and the
distribution's own default template enables it. guarden only ever creates `single` snapshots and
never a pre/post pair, so switching the empty-pair cleaner off costs nothing. How that cleaner
treats the cleanup tag and the `important` mark is not something these documents can confirm, and
the value stands on the `single`-only fact alone. It is one of the values `soil storage` owns,
listed under **the values `soil storage` owns** above.

```sh
weedr service list --json     # per volume: totals, marked, oldest, newest, effective limits
stakes list --json            # the pin files, and which services name each as a seed
```

Those limits are read back with `snapper get-config` rather than from the configuration guarden
believes it wrote, and the snapshot lists behind the counts are read with
`snapper --machine-readable json --config <config> list`, which makes them the input monitoring
will consume. That is the read **Pins** above spells out, including the `0` entry that is not a
snapshot. The counts come from the root read, not from `stakes`, for the reason given under **Pins**
above. Alerting on disk usage and snapshot counts is backlog, not v1, so on this box nothing will
tell you the disk is filling until you look.

### one snapshot that cannot be reaped

`chattr +i` on a snapshot's subvolume is the escalation. The btrfs delete ioctl checks the victim
inode for immutability and returns `EPERM`, which no `NUMBER_LIMIT`, `FREE_LIMIT` or
`SPACE_LIMIT` can override; btrfs does not inherit immutability into a new subvolume, so a fork
from it still works; and it survives `snapper cleanup all`.

The cost is stated here because it is the reason this is not the default. snapper's cleaner
deletes candidates one at a time with no per-item error handling, so the first candidate it
cannot delete aborts the whole cleanup for that configuration for that run. It is a deny, not a
keep-N, and there is no dial that makes it one.

So it is a per-snapshot decision an operator makes, records and can undo, and **one verb does
both halves** — the flag and the record — so they cannot disagree:

```sh
weedr service immutable myapp-production:data@41 "production rollback base"
lsattr /var/lib/guarden/services/<name>/state/<vol>/.snapshots/<n>/snapshot
weedr service mutable myapp-production:data@41          # back to normal, record and all
```

**This is not a pin, and the runbook used to say it was.** `stakes pin` is a *retention* act: it
raises the snapshot to `important=yes` under the number cleaner, which respects it up to a
budget. `chattr +i` is a *deny*: no limit overrides it and the whole cleanup for that
configuration aborts. Pinning when you meant immutability gives you the weaker of the two plus a
side effect you did not ask for. They compose — pin it *and* make it immutable — but each has its
own verb.

Production rollback bases are what it is worth spending on. If you need the flag without the verb,
snapper's own layout puts the snapshot subvolume at `.snapshots/<number>/snapshot`:

```sh
chattr +i /var/lib/guarden/services/<name>/state/<vol>/.snapshots/<n>/snapshot
chattr -i /var/lib/guarden/services/<name>/state/<vol>/.snapshots/<n>/snapshot   # back to normal
```

Doing it by hand is possible and leaves no record, which is why the verb exists.

While it is set, and while that snapshot is among the candidates, every cleanup for that configuration
aborts — so the configuration accumulates snapshots rather than pruning them. That is usually the intent, and it is not
the same thing as a keep-N. If it is not the trade you meant to make, unset it and let the marks
and the limits do their work.

### a pin that points at nothing

`stakes list` prints what you asked it to protect; it does not check that the snapshot still
exists. A pin whose id no longer names a real snapshot — the volume was purged, the service was
purged, the service was dropped, the number was never real — protects nothing, and the file just
sits there being a lie you read at three in the morning.

Check it against snapper, which is the thing that knows:

```sh
snapper --machine-readable json -c myapp-production-pgdata list
```

No entry whose `number` is 41 means the id is stale. The fix is to unpin it:

```sh
stakes unpin myapp-production:pgdata@41
```

`stakes` deliberately does not decide this for you and does not clean up after you. A pin is a
statement the operator made; the operator removes it, because the whole design refuses to keep
a ledger that has to be reconciled.

`overrides.toml` also has `retention.keep_last`, which is **the daily bucket's maximum** — a
retention count, not a mark count. `7` means seven daily snapshots, and snapper ages them up into
the weekly, monthly and quarterly buckets as they get older, so a production volume keeps a
spread-out history rather than a flat window of the newest few. It does **not** mark seven
snapshots, and it does **not** raise the floor of `NUMBER_LIMIT_IMPORTANT`; those are the
`number`-tagged snapshots' business and one number soil owns. The ladder's own values are ranges,
so the free-space pass keeps only their minimum and no retention promise here is absolute.
`retention.free_limit` is the disk pressure at which pruning starts early.

---

## gitops

```sh
hose poke <ref> <sha>               # what a project's CI sends; tar archive on stdin
hose drop <ref>                      # remove a preview instance
hose check                          # could a poke deploy? verifies and exits 0 or 1
```

There is no drift correction. If a deploy was missed, push an empty commit.

A poke unpacks into `/var/lib/guarden/staging/<project>/<sha>/` — the path is keyed by project,
so it exists before any service does — and the tree is removed after the deploy.

**A poke may never remove a service in a gated track.** The refusal is enforced root-side, in
`weedr service remove`, and the only override is a root-owned file:

```sh
touch /etc/guarden/allow-gated-drop
```

`hose` never reads that file and is never permitted the verb that enforces it. The file is
present, or it is not; a poke can neither create it nor be affected by it directly.

Creating a poke key, when you add a project:

```sh
weedr project add myapp --repository git@github.com:you/myapp.git
weedr project grant myapp "$(cat ci-poke.pub)"   # weedr, not hose: writing authorized_keys is root
weedr project keys myapp                         # what is installed, per project
weedr project revoke myapp "$(cat ci-poke.pub)"  # removes that project's lines and nothing else
cat /etc/guarden/projects.d/myapp.toml           # the ref -> track allowlist
```

The keys live in `/etc/ssh/authorized_keys.d/hose`, one forced command per project:

```
command="/usr/lib/guarden/bin/hose --project myapp",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA...
```

`weedr project grant` refuses anything that is not ed25519 and refuses a project that does not
exist. A forced command naming a different project is refused, so one repository's workflow can
only ever reach its own services.

The allowlist is the reason a feature branch cannot create a production service: it names which
tracks a ref *may* deploy to, not the one it gets, the first matching pattern wins, and a ref
matching nothing is refused with exit 1 and the reason named. To change where a branch deploys,
edit that file. To take a project's key away, `weedr project revoke <name> <pubkey>` — it
removes that project's lines from the file and touches nothing else, and a poke cannot name the
verb.

### the sudoers surface

Both rules are written out in full, once, in `docs/spec.md` §6.6 and §6.7 with their runas
targets. They are not repeated here, because a rule duplicated across documents is a rule that
drifts and this one has changed four times. What an operator needs from them:

- **`guarden ALL=(root)`** — the mutator verbs, run as root. `furrow` runs as `guarden` and
  reaches root through exactly that list. It does **not** name `weedr port open`,
  `weedr port close`, `weedr service purge`, `weedr service rollback`, `weedr service fork`,
  `weedr service add`, `weedr module add`, or any `weedr project` verb, so a workflow can create
  a service and nothing else.
- **`hose ALL=(guarden)`** — the deploy queue, run as `guarden`. A poke reaches the mutator only
  through `furrow deploy` and `furrow preview drop`, and its only `weedr` verb is
  `weedr project list`.

Read them before you change either program. A verb added to a program that is on a rule is a
grant, and a grant added to reach one new capability is a grant to everything that verb can do.
`guarden`'s rule is the mutator, and `weedr service build` is on it: the build has to happen as
the service user, and an unprivileged `furrow` cannot become the service user. It is never
`weedr port open`, `weedr port close`, `weedr service purge`, `weedr service rollback`,
`weedr module add`, `weedr project add`, `weedr project grant`, `weedr project revoke` — and
that list is exhaustive because **no verb it may run carries a flag that widens authority**. A
sudoers rule naming a command without an argument specification matches any arguments and
sudoers has no negation, so a flag could never have been withheld here; each of those
capabilities had to become a verb it does not name.

`hose`'s rule is the deploy queue, **not** `weedr` — and its removal verb is `furrow preview
drop`, not a direct `weedr service remove`, so a workflow cannot name the removal path at all. It
holds no `weedr` verb that creates, grants or removes anything, and a poke reaches a root program
only by way of a program that is itself unprivileged. That is what makes "cannot reach a shell" a
property of this file rather than of an assumption.

**Those grants name the canonical long form, and every program inside guarden calls it that way.
`rm` is a human abbreviation and nothing else may use it.** A program that invoked the alias
would not match its own sudoers rule, and sudo would deny it — a confusing failure that looks like
a permissions problem. If you are editing a call site, a unit, or a sudoers file, use the long
form.

---

## Modules

```sh
weedr module list
weedr module add homepage
weedr module remove homepage                  # alias: rm
```

`gate-traefik` and `homepage` are on by default in `/etc/guarden/guarden.toml`. Adding a module creates
its services and grants what it declares; it does not re-run soil and does not touch other
modules. `weedr module add` appends the module's name to `[modules] enabled` and rewrites
nothing else in the file, under the `modules` lock and by the same write protocol as every
other shared file. It is one of four writers — `soil install` seeds the table, writes
the derived `ingress.alias`, and writes `host.admin_user` — and the only one that changes which modules are on.

**`weedr module add gate-traefik` is also what creates the `edge` group** and adds the edge's user to it.
`soil install` creates the `guarden` group and no other, and never an `edge` — the `guarden`
group is what makes every `root:guarden` path readable to the unprivileged programs, and `edge`
is only ever created here. A host with no edge module has no `edge` group, and
`/var/lib/guarden/edge/dynamic/` does not exist.

Upgrading a module's unit changes on an existing host does not require re-adding the module.
A service a module installed re-renders from the root-owned shipped tree under
`/usr/lib/guarden/modules/` on the root render/install path (`weedr service reprobe`, the start
path, and edge re-renders), and that path converges the host paths the shipped unit source names
into the service's `[mounts] allow` before `loom` runs. On an already-started host an existing
keep-id drop-in does not suppress this: a different shipped unit set, source fingerprint, or
missing module mount allow triggers the re-render. Repository-owned unit sources get no such
automatic entry and remain subject to `[mounts] allow` and `check_mount_paths`.

### Auth provider: Authelia

`auth-authelia` ships a real Authelia deployment (`authelia-production`, listening on 9091) and
`roots`'s `guarden-forward-auth` middleware points at
`http://authelia-production:<publication>/api/authz/forward-auth` with `trustForwardHeader: true`
and `authResponseHeaders` carrying `Remote-User`, `Remote-Groups`, `Remote-Email` and
`Remote-Name`. The old `docker.io/traefik/forward-auth:v2.7.1` image no longer exists, and the
old `X-Guarden-Authenticated-User` header is no longer emitted or forwarded; backends must read
the `Remote-*` headers instead. The module pins
`docker.io/authelia/authelia:4.39.28@sha256:bd97cff4fcbf715b5ff1f9ae286afbe6033afce385302520b0368122d43a6f54`
and listens on 9091.

The generated session cookie domain is `[host] domain` when that domain contains a dot; when a
single-label domain is configured, the configuration render refuses with a named error because
Authelia rejects a dot-less session cookie domain before `/api/health` can answer. The portal
URL (`authelia_url`) is derived from the allocated route host of the `authelia` container
(`authelia.<domain>` plus the track's host prefix), not written by hand.

**Upgrading an existing host.** An existing host whose old pod published `20000:9000` must not be
migrated by `weedr service stop` and `weedr service start` alone: the home manifest and credential
schema are stale, so the new `authelia-data` state volume is never created and the gate evaluates
the old units. The migration order is:

```sh
soil install --apply                       # install updated programs and shipped module source
weedr module add auth-authelia             # refresh home manifest/schema, create volume, re-render
# create users.yml in the new payload, as below
weedr secret set authelia-production AUTHELIA_SESSION_SECRET
weedr secret set authelia-production AUTHELIA_STORAGE_ENCRYPTION_KEY
weedr secret set authelia-production AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET
weedr service reprobe authelia-production  # re-probe image owner and install unit/drop-in changes
weedr service restart authelia-production  # recreate the pod on <publication>:9091
weedr service restart traefik-production   # running edge reloads AddHost /etc/hosts
weedr basicauth off authelia-production    # optional: portal behind Authelia alone
```

The last command removes the edge's basic-auth gate in front of the portal (the double gate
described below); for an `auth: true` route where only Authelia should prompt, use
`weedr basicauth off <service>`.

`weedr module add auth-authelia` re-renders the edge pod unit's `AddHost=` entry, but a running
edge container keeps its old `/etc/hosts` until restarted; the last command makes the running
edge resolve `authelia-production`.

The service is on the gated production track and its three required credentials block
`weedr service start` and `weedr service restart` until planted. Generate each with
`openssl rand -hex 32` (64 alphanumeric characters): Authelia recommends 64 or more random
characters for the session secret and storage encryption key, and the storage key has a hard
minimum of 20. Each is planted with `weedr secret set`, materialised into a podman secret, and
referenced by the unit through the `..._FILE=/run/secrets/...` environment variables; no secret
value is written into the generated configuration. **`AUTHELIA_STORAGE_ENCRYPTION_KEY` must not
be rotated after the database exists:** it encrypts sensitive columns in `/data/db.sqlite3`, and
changing it makes existing encrypted rows unreadable (changing it requires Authelia's CLI
migration and a backup). Rotating the reset-password JWT secret only invalidates outstanding
reset tokens; rotating the session secret ends Redis sessions, while this module's memory
provider ends sessions on any restart.

The operator-provided users file must exist before the first start at
`/var/lib/guarden/services/authelia-production/state/authelia-data/data/users.yml`, owned by the
service user and readable only by it. Its extension selects the format (`.yml`/`.yaml`, `.toml`
or `.json`); a YAML example is:

```yaml
users:
  alice:
    disabled: false
    displayname: 'Alice'
    password: '$argon2id$v=19$m=65536,t=3,p=4$...'
    email: 'alice@example.com'
    groups: []
```

Generate the hashed password with the pinned image's own CLI, and install the file with the
service's ownership and mode:

```sh
podman run --rm docker.io/authelia/authelia:4.39.28@sha256:bd97cff4fcbf715b5ff1f9ae286afbe6033afce385302520b0368122d43a6f54 \
  authelia crypto hash generate argon2 --password 'the password'
install -o authelia-production -g authelia-production -m 0640 users.yml \
  /var/lib/guarden/services/authelia-production/state/authelia-data/data/users.yml
```

The generated configuration does not enable the file backend's watch option, so `users.yml` is
read only at startup; restart `authelia-production` after editing it.

**The portal double gate.** The gate mints the default edge basic-auth login for services created
while its policy is in force. That login sits ahead of forward-auth on every `auth: true` route,
and it also sits on the provider's own route (which never carries forward-auth). To reach the
Authelia portal through Authelia alone rather than edge basic auth plus Authelia, turn the edge
login off for the provider with `weedr basicauth off authelia-production`; do the same for any
protected service with `weedr basicauth off <service>` where only Authelia is wanted. Each act
writes the service's root-owned `overrides.toml` and re-syncs the edge.

The module renders a minimal configuration to
`/var/lib/guarden/services/authelia-production/home/config/configuration.yml` (mounted read-only
at `/config/configuration.yml`): domain-scoped session cookie and portal URL, the file
authentication backend at `/data/users.yml`, SQLite storage at `/data/db.sqlite3`, filesystem
notifications at `/data/notification.txt`, and a one-factor default access policy. The users file
and SQLite database sit in the snapshotted `authelia-data` state volume (`/data` inside the
container), while the configuration is re-rendered into the service home from the module template;
sessions use Authelia's in-memory provider, so restarting the container resets sessions and users
sign in again while storage and the users file persist.

After planting the credentials and creating the users file:

```sh
weedr service start authelia-production
curl -fsS "http://127.0.0.1:$(sed -n 's/^authelia = \([0-9]*\)$/\1/p' \
  /var/lib/guarden/registry/authelia-production.toml)/api/health"
```

The health probe answers `200` from `/api/health`; the sign-in portal is reached through the
edge at `authelia.<domain>` and the forward-auth challenge is `302` to that portal or `200` from
the protected backend once authenticated.

---

## Reaching a tunnel route: `weedr share`

A route on a track whose `expose` is `tunnel` is reached through the tunnel and
is not public on the edge. Getting somebody to it is a **grant**, and a grant is
an issuance that always expires.

**A tunnel route carries no middleware, and the edge's basic-auth login does not follow it
there.** The tunnel is a *different terminator*: cloudflared dials `https://<ingress.alias>:443`
from `/var/lib/guarden/tunnel/config.yml`, which the kernel `nat OUTPUT` translates to the
registry-derived `warpsecure` publication. Traefik terminates that hop with its default
certificate and its tunnel router dials the service's publication over loopback, but the route
is rendered with no edge `basicAuth` or forward-auth middleware. The connector uid is accepted on
the edge's `warpsecure` and `web` entryports and never directly on the application publication;
the edge uid is the one accepted on that publication. The protection on a tunnel route is
**Cloudflare's Access policy** (or the private WARP/Cloudflare One baseline), and `weedr share
issue` is guarden's own instrument for it.

`weedr expose set <name> tunnel` says so on stdout, in one line, whenever the service carries
the default edge login:

```sh
weedr expose set myapp-staging tunnel
myapp-staging exposure tunnel
myapp-staging is reached through the tunnel, and the tunnel is a different terminator: its
route carries no middleware at all — the edge's basic auth login and its forward-auth are
both in front of the edge's own routes. A tunnel route is protected by the vendor's Access
policy, and `weedr share issue` is guarden's own instrument for that policy.
```

**Read that line as the answer to "what is in front of this route".** A service with no
login — one created before the gate module's policy was in force — prints no such line,
because there is no credential that could have followed it. Promoting a service to the
tunnel and reading nothing is not a contradiction: the service has no login to lose.

```sh
weedr share issue routed-staging alice@example.com --until 7d
weedr share list [--json]
weedr share revoke <id>
weedr share reconcile
```

`--until` is required and there is no spelling of "never": a grant that cannot be
time-bounded is a grant whose expiry is somebody's memory. The value is
`<number><unit>` terms — `12h30m`, `7d` — and a value above the root-owned
`[share] max` in `guarden.toml` is refused. `weedr share issue` against a route
whose destination is `edge` is exit 2 naming the route: the edge is public
already, and there is deliberately no `--via` flag, because which terminator
carries a route is configuration.

**The record is guarden's, and the vendor's Access policy is a projection of it.**
One file per issuance lives in `/var/lib/guarden/share/`, holding an **absolute**
deadline computed at issue time. `weedr share reconcile` recomputes the union of
the live issuances per hostname into one `Allow` policy, writes it to
`/var/lib/guarden/share/projection.json`, and copies it to Cloudflare. It runs on
`guarden-share-reconcile.timer`, every ten minutes; `soil units` enables it
when the `cloudflared` module is enabled.

**If that timer stops, a grant outlives its deadline.** The vendor has no expiry
field, so removing the address from the policy is the act that ends a grant and it
is this reconciler that removes it. A live session still ends when
`session_duration` expires — guarden sets it to `[share] max` — but the customer
can sign in again while the email is still in the policy. Check the timer first
when a revoked grant still works:

```sh
systemctl is-enabled guarden-share-reconcile.timer
systemctl is-active guarden-share-reconcile.timer
weedr share list                 # is the record what you expect?
```

**What a leaked API token would allow.** The reconciler holds one token, read
from `/etc/guarden/share.api-token` (`0600 root`), and it is the only thing that
calls the vendor. `guarden.toml`'s `[share] scopes` records what that token
needs — `Access: Apps and Policies Write` — so an operator can see what a leaked
one would reach. It can rewrite the Access policies of the one application named
by `[share] app`, and nothing else. It cannot mint, extend or revoke a grant on
its own: those are `weedr share` verbs, on no sudoers rule, and `hose` cannot
reach them.

**A failed vendor call changes nothing locally.** The record and the projection
stay where they are and one `warning:` names the endpoint and the vendor's error;
the reconciler exits `1` and the next tick retries. A host with no `[share]
account`/`app` or no token is a **state**, not a failure: it warns and exits `0`.

The live path — a browser on a phone with no client reaching the route, a second
browser without the grant refused, and the grant still refused after `weedr share
revoke` — needs a real Cloudflare account and a delegated zone, and is an
operator acceptance step. `just test` does not depend on it.

---

## When nothing makes sense

1. `weedr service list` for the service's identity, ports and volumes. `weedr service status <name>`
   is not implemented yet (exits 1): read the registry record at
   `/var/lib/guarden/registry/<name>.toml`, and the snapshots with
   `snapper --machine-readable json --config <config> list` as root.
2. `journalctl --user -M <name>@ -u <unit> -n 200` for the failing unit.
3. `loom check <source-dir>` — validate a manifest without writing anything. Most "it worked
   yesterday" reports are a manifest that no longer renders.
4. `soil --check` — if the host drifted, nothing above it means much.
5. The call log. Every program logs each external tool it invokes, so the exact commands that
   produced the current state are in the journal, not reconstructed.

### a service that deployed but did not start

A push to a gated track with an unplanted credential **succeeds**: the service exists, the image
is built, the units are installed, and the container is not started. The workflow is green. This
is deliberate — a red build on every push until you plant credentials is noise, and noise makes
people want the gate gone.

So a service can sit waiting, and that is a state you can see:

```sh
weedr service list                 # blocked services say so, and give the reason
```

Three different things look alike from a distance, and the listing tells them apart:

- **blocked** — `[gate] reason` names the missing or still-example key
- **never started** — no `[gate]` table at all, because the gate has never been evaluated
- **crashed** — the gate passed and the unit went down on its own

The way out of blocked is not a re-push. Plant the credential, then start the service:

```sh
weedr secret set myapp-production DB_PASSWORD   # prompts, echo off
weedr service start myapp-production           # re-evaluates the gate, then starts
```

**Do not reach for `systemctl --user disable` or `mask` instead.** Those are not the control, and
they hide the reason: the gate is credential-shaped, a service has N units rather than one, and
`disable` does not stop an explicit start anyway. A masked unit looks disabled whether it is
waiting for a password or broken, which is exactly the confusion the registry field exists to
remove.

A raw `systemctl --user start` bypasses the gate entirely. That is true of every guarden rule on
the box and it is a deliberate act by someone who already has those powers — but nothing CI can
reach can do it.

### a database edge that created no role

An `auth: database` edge creates **one role named after the consumer** and one database per name
in the edge's `databases:` list — `<consumer>` when the list is absent, `<consumer>-<name>`
otherwise. It can only do that while the provider's container is **running**, and at a consumer's
ingest it usually is not: a poke installs the provider and the consumer in that order, and no
ingest starts anything. So the ingest says

```
warning: the container postgres-production-db of postgres-production is not running, so no
role and no database were created for myapp-production; the credential is planted and a deploy
that starts postgres-production creates them
```

and the credential it planted names an object that does not exist yet. **A later command creates
it.** `weedr service start` re-runs the creation for every `database` edge of the service it
starts, before the unit is handed to systemd, so once the provider is up one start is enough:

```sh
weedr service start postgres-production   # if it is not already up
weedr service start myapp-production      # creates the role and its databases
```

The start does not refuse when the provider is still down; it repeats the warning and starts
anyway, because a provider that is down fails the consumer's connection and not its process. And
a database of the edge's own name that another role already owns is refused at the ingest, with
both names printed, rather than taken over — `ALTER DATABASE … OWNER TO` would move somebody
else's data.
