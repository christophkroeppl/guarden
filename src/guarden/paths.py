"""Every absolute path guarden uses, in one place.

spec 2 and 2.1 are the table; this module is that table as code, so a path is
written once and the two can be checked against each other.

`GUARDEN_PREFIX` relocates the whole tree. It exists because the fast harness
has to run the mutator on a machine that is not a guarden host: the programs
write `/etc/guarden`, `/var/lib/guarden`, `/run/guarden` and `/etc/snapper`,
none of which a test may touch, and a bind mount needs privileges the harness
does not have and would not be a "fast" harness if it had them. Every root goes
through it, `/proc/sys` included, so that a test can stage the value a host
invariant is checked against. With it unset — which is how the box runs it —
every path is the real one.

It is a poor candidate for widening authority. `sudo` resets the environment by
default, so a value arriving down the poke path cannot be set by a workflow key;
and a program not reached through sudo was already running with whatever
authority its caller held, because a caller who can set an environment variable
for a root process has already had the root process.
"""

from __future__ import annotations

import os
from pathlib import Path

PREFIX = Path(os.environ.get("GUARDEN_PREFIX") or "/")

ETC = PREFIX / "etc"
ETC_GUARDEN = ETC / "guarden"
GUARDEN_TOML = ETC_GUARDEN / "guarden.toml"
CLOUDFLARE_IPS = ETC_GUARDEN / "cloudflare-ips.conf"
OVERRIDES_TOML = ETC_GUARDEN / "overrides.toml"
ETC_SERVICES = ETC_GUARDEN / "services"
PROJECTS_TOML = ETC_GUARDEN / "projects.toml"
FIREWALL = ETC_GUARDEN / "firewall"
FIREWALL_SERVICES = FIREWALL / "services"
CREDS = ETC_GUARDEN / "creds"
ALLOW_GATED_DROP = ETC_GUARDEN / "allow-gated-drop"
SNAPPER_CONFIGS = ETC / "snapper" / "configs"
SUBUID = ETC / "subuid"
SUBGID = ETC / "subgid"
GROUP = ETC / "group"
ADMIN_UNITS = ETC / "containers" / "systemd" / "users"
KEEPID_DROPIN = "50-guarden-keepid.conf"

LIB = PREFIX / "var" / "lib" / "guarden"
SERVICES = LIB / "services"
REGISTRY = LIB / "registry"
REMOVED = LIB / "removed"
STAGING = LIB / "staging"
SHARED = LIB / "shared"
STAKES = LIB / "stakes"
EDGE_DYNAMIC = LIB / "edge" / "dynamic"
# `guarden`-owned rather than root-owned like every other `shared/` directory,
# because `twig` runs as `guarden` and `shared/<name>/` is read-only to it.
DASHBOARD = SHARED / "dashboard"

TUNNEL = LIB / "tunnel"
TUNNEL_CONFIG = TUNNEL / "config.yml"

# the vendor is recomputed from it on every run. The store is `0750 root:guarden`
# like the registry, because it describes who may reach what and only root writes
SHARE = LIB / "share"

# The Cloudflare API token the share reconciler holds, root-owned and unreadable
# by any service user. The value is never in `guarden.toml`; that file records the
SHARE_TOKEN = ETC_GUARDEN / "share.api-token"

# Guarden's own files live under /usr/lib/guarden, which is root-owned and never
# written by a deploy; /usr/bin carries one symlink per program so each is
USR_LIB = PREFIX / "usr" / "lib"
USR_LIB_GUARDEN = USR_LIB / "guarden"
BIN = USR_LIB_GUARDEN / "bin"
LIBDIR = USR_LIB_GUARDEN / "lib"
MODULES = USR_LIB_GUARDEN / "modules"
PACKAGES = USR_LIB_GUARDEN / "packages"
USR_BIN = PREFIX / "usr" / "bin"

LOCKS = PREFIX / "run" / "guarden" / "locks"
PROC_SYS = PREFIX / "proc" / "sys"

# **It is the ONLY path to an admin's own configuration**. There is
# no staging copy of it: no program reads an admin's file from somewhere else
QUADLET = Path(".config/containers/systemd")
# podman's own store inside a service's home. Root-relative, the way QUADLET is:
# a walk of the service tree must leave it exactly as podman made it.
PODMAN_STORE = Path(".local/share/containers")

TEMPLATES = Path(os.environ.get("GUARDEN_TEMPLATES") or (PREFIX / "usr/lib/guarden/templates"))

CHECKOUT = Path(os.environ.get("GUARDEN_REPO_DIR") or (PREFIX / "usr/local/src/guarden"))


def overrides(service: str) -> Path:
    return ETC_SERVICES / service / "overrides.toml"


def admin_parents() -> list[Path]:
    """Every directory of the uid-scoped search path, outermost first.

    The generator reads through all of them as the service user, so each one
    has to be traversable by a uid that is neither root nor in the `guarden`
    group — which is a stated mode and not the umask's answer (spec 2.1).
    """
    return [
        ETC / "containers",
        ETC / "containers" / "systemd",
        ADMIN_UNITS,
    ]


def admin_dropin_dir(uid: int, unit: str) -> Path:
    """One unit's drop-in directory in podman's uid-scoped search path.

    `unit` is the unit's NAME as the generator sees it — the entry stem, so
    an instance's own `<unit>-<escaped-ref>` and not the `<unit>` its
    directory holds.
    """
    return ADMIN_UNITS / str(uid) / f"{unit}.container.d"


def admin_pod_dropin_dir(uid: int, pod: str) -> Path:
    """The pod unit's drop-in directory; `pod` is the entry stem, as above."""
    return ADMIN_UNITS / str(uid) / f"{pod}.pod.d"


def creds(service: str) -> Path:
    """One service's blobs, root-owned and unreadable by any service user."""
    return CREDS / service


def cred_blob(service: str, key: str) -> Path:
    """`<KEY>.cred`, mode `0600`. The key is a name from the project's own schema
    and is validated before it reaches this function, so it is never a path."""
    return CREDS / service / f"{key}.cred"


def registry(service: str) -> Path:
    return REGISTRY / f"{service}.toml"


def service_tree(name: str) -> Path:
    return SERVICES / name


def service_home(name: str) -> Path:
    return service_tree(name) / "home"


def unit_dir(name: str) -> Path:
    return service_home(name) / QUADLET


def app_root(home: Path, app: str = "") -> Path:
    """The app root inside a service's — or an instance's — home.

    The home holds the WHOLE tree, because the home is the build context (§6.6),
    so an app's root is a path inside it and not a copy of it. `app` is the root
    as the tree spells it (`apps/web`), and the empty string is the tree root,
    which is the shape every single-app repository has.

    **One definition, because a reader that spelled this itself got it wrong.**
    `_unit_source` looked for `<home>/.guarden/service.yml` and nothing else, so a
    multi-app service — manifest at `home/apps/web/.guarden/service.yml` — had no
    unit source at all, and its first `start` failed in `ensure_owner_line` with
    "no manifest in <home> and no module source".
    """
    return home.joinpath(*app.split("/")) if app else home


def app_home(name: str, app: str = "") -> Path:
    """A service's app root: the tree's root, or the app's directory inside it."""
    return app_root(service_home(name), app)


def manifest_in_home(name: str, app: str = "") -> Path:
    """The service's own copy of its manifest, which is where it lives (spec 6.6)."""
    return app_home(name, app) / ".guarden" / "service.yml"


def instance_home(name: str, escaped_ref: str) -> Path:
    return service_home(name) / escaped_ref


def instance_tree(name: str, escaped_ref: str) -> Path:
    """An instance's own tree: a sibling of the service's volumes, never a child (spec 2)."""
    return service_tree(name) / "instances" / escaped_ref


def volume_root(name: str, escaped_ref: str | None = None) -> Path:
    """The tree every one of this unit's volumes lives under.

    An instance's own tree when there is one, else the service's.
    """
    return instance_tree(name, escaped_ref) if escaped_ref else service_tree(name)


def volume(name: str, kind: str, vol: str, escaped_ref: str | None = None) -> Path:
    """A volume's host path, always derived and never written by a manifest (spec 4)."""
    base = instance_tree(name, escaped_ref) if escaped_ref else service_tree(name)
    return base / kind / vol


def snapper_config(name: str, vol: str, escaped_ref: str | None = None) -> str:
    """`<service>-<volume>`, or `<service>-<escaped-ref>-<volume>` on an instance track.

    spec 8.1: the name is opaque and nothing parses it, because workload and
    volume names may both contain `-`.
    """
    if escaped_ref:
        return f"{name}-{escaped_ref}-{vol}"
    return f"{name}-{vol}"


def removed(service: str, when: str, vol: str) -> Path:
    return REMOVED / service / when / vol


SNAPSHOTS = ".snapshots"

# container is rootless: its `uid 0` is the *service* uid through
# `/etc/subuid`, so it cannot chown a directory owned by the real host root.
# **So the container never sees `.snapshots` at all**, because what it mounts is
# the payload directory and `.snapshots` is its SIBLING, not its child. The
# Its mount source is the subvolume itself. says so, and the rule
# that changed every volume would be a rule about a problem only `state` has.
DATA = "data"


def payload_at(tree: Path, kind: str) -> Path:
    """The path inside a volume's own tree that its container mounts.

    **A `state` volume is mounted from its PAYLOAD, one level down inside the
    subvolume.** The subvolume is snapper's volume and it carries snapper's
    `.snapshots` subtree, which is root-owned and which the container's root
    cannot chown; the payload is the subvolume's data without that subtree, and
    it is what the container sees. A `bulk` volume is mounted from the tree
    itself, because it carries no snapper configuration and therefore no such
    subtree.

    **The rule is stated once and asked from two places.** The renderer writes
    this path into every `Volume=` line, and `weedr clone` mounts a clone of one
    volume root at the same point in the container; a caller that derived the
    path itself would be a second statement of, which is how `clone`
    fell behind the render in the first place.
    """
    return tree / DATA if kind == STATE else tree


def mount_source_at(base: Path, kind: str, vol: str) -> Path:
    """The path a declared volume is mounted from, under `base`."""
    return payload_at(base / kind / vol, kind)


def mount_base(name: str, escaped_ref: str | None = None) -> Path:
    """The tree a declared volume's mount source sits in.

    **One definition, because two readers of it must not disagree.** `mount_source`
    builds the path from it, and the `[ownership]` walk uses it as the bound a
    granted volume has to stay inside: that walk chowns as root, so a link
    anywhere between the tree and the volume would hand something outside the
    service's own tree to the granted uid.
    """
    return instance_tree(name, escaped_ref) if escaped_ref else service_tree(name)


def mount_source(
    name: str, kind: str, vol: str, escaped_ref: str | None = None
) -> Path:
    """The host path a declared volume is mounted from."""
    return mount_source_at(mount_base(name, escaped_ref), kind, vol)


def snapshot(name: str, vol: str, number: int, escaped_ref: str | None = None) -> Path:
    """The subvolume a snapshot is, inside the configuration's own layout.

    snapper's own convention, `.snapshots/<number>/snapshot` under the volume, and
    it is the path `weedr service immutable` sets `chattr +i` on (spec 8.2). The
    runbook quotes it because a hand-rolled `chattr` leaves no record, and the
    verb is here so that nobody has to.
    """
    return volume(name, STATE, vol, escaped_ref) / SNAPSHOTS / str(number) / "snapshot"


def lock_path(name: str) -> Path:
    return LOCKS / f"{name}.lock"


def sysctl(name: str) -> Path:
    return PROC_SYS / Path(name)


NO_LOGIN_SHELL = "/usr/sbin/nologin"

TREE_MODE = 0o700

STATE = "state"
BULK = "bulk"

CLONES = "clones"

SWAP = LIB / "swap"
