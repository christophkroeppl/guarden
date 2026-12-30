"""`/etc/guarden/services/<name>/overrides.toml`: the admin's grant surface, and
the whole of it (spec 3.3).

Nine tables and nothing else. `[ports] open` is a public port the admin granted;
`[retention] keep_last` and `[retention] free_limit` override the track's
defaults; `[groups] add` gives the service user supplementary groups, which is
how a hardware-transcoding service reaches `/dev/dri` without the renderer
knowing anything about video; `[mounts] allow` is the only way a host path
outside the service's own volumes and `/etc/guarden` becomes bind-mountable;
`[firewall] allow` names the requested firewall rules the admin agreed to
install; `[expose] tunnel` names route LABELS published through the tunnel
INSTEAD of the edge, and `[expose] tunnel_only` names a subset of them that
renders on the `cloudflared` entrypoint alone; `[basicauth] required` is the
operator's per-service
opt-out from the default basic-auth middleware; and `[ownership]
volumes` names the host uid that owns a volume's tree ON THE HOST;
`[tcp] routes` claims an edge TCP slot for one TCP route.
There is deliberately no `[expose] edge` because
"not through the tunnel" is what the track's `expose` already says.

`[basicauth] required` is the one table here that takes a default AWAY rather
than granting more of one, and it is in this file for the same reason the rest
are: the file an operator reads to know every way the host has been widened is
the file that has to name the way it was narrowed. `required` absent is the
default and means the middleware is ON, so a service whose file says nothing
renders exactly what it rendered before the table existed.

**Nothing else is overridable.** Routes, edges, state volumes, the unit source
and the credential schema are the repository's, and this file does not touch
them — so a key here that is not one of the nine tables is refused by name
rather than ignored, because a silently ignored grant is a grant an operator
believes is in effect.

**`[ownership] volumes = { "<vol>" = <uid> }` is the eighth table**.
The manifest names the volume and this file names the uid, so a repository
cannot declare one; a name the manifest does not declare is refused, because a
grant on no volume is a grant an operator would believe is in effect; a uid the
host does not have is refused, because a number nobody owns is not an owner; and
a `state` volume is refused, because its tree carries snapper's `.snapshots` and
its image may chown its data — whether an image chowns is not knowable
before it runs. The owner is applied by guarden's own walk at the reconcile,
never by a chown a container performs.

`keep_last` is the ladder's **daily bucket maximum** and nothing else (spec 8.1):
it is not a mark count, and it does not move `NUMBER_LIMIT_IMPORTANT`. The other
buckets live beside it so an operator who wants a track to keep nothing can say
so, because `keep_last = 0` only turns the daily bucket off.

Seeded from the track on creation and never rewritten by anything but an admin's
own verb.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any

from guarden import conf, errors, manifest, paths, users

OVERRIDES_MODE = 0o640

KEYS = {
    "ports",
    "retention",
    "groups",
    "mounts",
    "firewall",
    "expose",
    "basicauth",
    "ownership",
    "tcp",
}
PORT_KEYS = {"open"}
RETENTION_KEYS = {"keep_last", "free_limit", "weekly", "monthly", "quarterly"}
GROUP_KEYS = {"add"}
MOUNT_KEYS = {"allow"}
FIREWALL_KEYS = {"allow"}
EXPOSE_KEYS = {"tunnel", "tunnel_only"}
BASICAUTH_KEYS = {"required"}
OWNERSHIP_KEYS = {"volumes"}
TCP_KEYS = {"routes"}

WEEKLY = 4
MONTHLY = 6
QUARTERLY = 2
TCP_ENTRYPOINT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\Z")


@dataclass
class Overrides:
    open: list[str] = field(default_factory=list)
    keep_last: int | None = None
    free_limit: float | None = None
    weekly: int | None = None
    monthly: int | None = None
    quarterly: int | None = None
    groups: list[str] = field(default_factory=list)
    mounts: list[str] = field(default_factory=list)
    firewall: list[str] = field(default_factory=list)
    expose_tunnel: list[str] = field(default_factory=list)
    expose_tunnel_only: list[str] = field(default_factory=list)
    basicauth_required: bool | None = None
    volume_owners: dict[str, int] = field(default_factory=dict)
    tcp_routes: dict[str, str] = field(default_factory=dict)

    def to_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {}
        if self.open:
            document["ports"] = {"open": list(self.open)}
        retention: dict[str, Any] = {}
        if self.keep_last is not None:
            retention["keep_last"] = self.keep_last
        if self.free_limit is not None:
            retention["free_limit"] = self.free_limit
        if self.weekly is not None:
            retention["weekly"] = self.weekly
        if self.monthly is not None:
            retention["monthly"] = self.monthly
        if self.quarterly is not None:
            retention["quarterly"] = self.quarterly
        if retention:
            document["retention"] = retention
        if self.groups:
            document["groups"] = {"add": list(self.groups)}
        if self.mounts:
            document["mounts"] = {"allow": list(self.mounts)}
        if self.firewall:
            document["firewall"] = {"allow": list(self.firewall)}
        expose: dict[str, Any] = {}
        if self.expose_tunnel:
            expose["tunnel"] = list(self.expose_tunnel)
        if self.expose_tunnel_only:
            expose["tunnel_only"] = list(self.expose_tunnel_only)
        if expose:
            document["expose"] = expose
        if self.basicauth_required is not None:
            document["basicauth"] = {"required": self.basicauth_required}
        if self.volume_owners:
            document["ownership"] = {
                "volumes": {name: self.volume_owners[name] for name in sorted(self.volume_owners)}
            }
        if self.tcp_routes:
            document["tcp"] = {
                "routes": {label: self.tcp_routes[label] for label in sorted(self.tcp_routes)}
            }
        return document

    def keep_last_or(self, track_default: int) -> int:
        return track_default if self.keep_last is None else self.keep_last

    def free_limit_or(self, track_default: float) -> float:
        return track_default if self.free_limit is None else self.free_limit

    def granted_numbers(self) -> list[int]:
        """The public ports granted, as numbers.

        The stored form is a `PORT/PROTO` string, which is what spec 3.3 shows and
        what the protocol belongs to; the registry's `requested`/`granted` are
        bare numbers (spec 6.2), so the grant resolves against one shape and this
        is where the string becomes a number.
        """
        return [_port_number(grant) for grant in self.open]


def _port_number(grant: str) -> int:
    return int(grant.split("/", 1)[0])


def _port_grants(table: dict, where: str) -> list[str]:
    entries = _string_list(table, "open", PORT_KEYS, where)
    for entry in entries:
        number, separator, protocol = entry.partition("/")
        if (
            not separator
            or not (number.isascii() and number.isdigit())
            or not 1 <= int(number) <= 65535
            or protocol not in ("tcp", "udp")
        ):
            raise errors.GuardenError(
                f"{where}: [ports] open entry {entry!r} is not PORT/PROTO with a port "
                f"between 1 and 65535 and protocol tcp or udp",
                errors.HOST_NOT_AS_ASSUMED,
            )
    return entries


def _string_list(table: dict, key: str, allowed: set[str], where: str) -> list[str]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise errors.GuardenError(
            f"{where}: {key} is not a list of strings", errors.HOST_NOT_AS_ASSUMED
        )
    return list(value)


def _int(table: dict, key: str, where: str) -> int | None:
    if key not in table:
        return None
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise errors.GuardenError(f"{where}: {key} is not an integer", errors.HOST_NOT_AS_ASSUMED)
    return value


def _float(table: dict, key: str, where: str) -> float | None:
    if key not in table:
        return None
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise errors.GuardenError(f"{where}: {key} is not a number", errors.HOST_NOT_AS_ASSUMED)
    return float(value)


def _bool(table: dict, key: str, where: str) -> bool | None:
    """A boolean setting, and `None` when the key is absent.

    **Absent is a value here and a different one from `false`.** `[basicauth]
    required` is the only key that uses this, and its absence is the default
    (the middleware is on) while `false` is the operator's opt-out. A truthy
    string is not a boolean: the file is root-owned and read by unprivileged
    programs, so a `required = "no"` is a host that is not in the state the
    reader assumed rather than an opt-out nobody can see.
    """
    if key not in table:
        return None
    value = table[key]
    if not isinstance(value, bool):
        raise errors.GuardenError(f"{where}: {key} is not a boolean", errors.HOST_NOT_AS_ASSUMED)
    return value


def _volume_owners(table: dict, where: str) -> dict[str, int]:
    """`[ownership] volumes`: a volume name to the host uid that owns its tree."""
    value = table.get("volumes", {})
    if not isinstance(value, dict):
        raise errors.GuardenError(f"{where}: volumes is not a table", errors.HOST_NOT_AS_ASSUMED)
    owners: dict[str, int] = {}
    for volume in sorted(value):
        if not isinstance(volume, str) or not manifest.VOLUME_RE.match(volume):
            raise errors.GuardenError(
                f"{where}: {volume!r} is not a volume name", errors.HOST_NOT_AS_ASSUMED
            )
        uid = value[volume]
        if isinstance(uid, bool) or not isinstance(uid, int):
            raise errors.GuardenError(
                f"{where}: volumes[{volume!r}] is not a uid", errors.HOST_NOT_AS_ASSUMED
            )
        if users.owner_pair(uid) is None:
            raise errors.GuardenError(
                f"{where}: volumes[{volume!r}] names uid {uid}, which this host does not "
                f"have; an owner is a uid in /etc/passwd and not any number",
                errors.HOST_NOT_AS_ASSUMED,
            )
        owners[volume] = uid
    return owners


def _tcp_routes(value: Any, where: str) -> dict[str, str]:
    """`[tcp] routes`: a route label to the edge TCP entrypoint that carries it."""
    if not isinstance(value, dict):
        raise errors.GuardenError(f"{where}: routes is not a table", errors.HOST_NOT_AS_ASSUMED)
    out: dict[str, str] = {}
    for label, entrypoint in value.items():
        if not isinstance(label, str) or not manifest.HOST_RE.match(label):
            raise errors.GuardenError(
                f"{where}: {label!r} is not a route label", errors.HOST_NOT_AS_ASSUMED
            )
        if not isinstance(entrypoint, str) or not TCP_ENTRYPOINT_RE.match(entrypoint):
            raise errors.GuardenError(
                f"{where}: routes[{label!r}] is {entrypoint!r}, and a TCP slot is an "
                f"entrypoint name",
                errors.HOST_NOT_AS_ASSUMED,
            )
        out[label] = entrypoint
    return out


def load(service: str) -> Overrides:
    """An absent file is an empty grant surface: nothing has been granted yet."""
    where = paths.overrides(service)
    document = conf.read_toml(where)
    for key in sorted(set(document) - KEYS):
        raise errors.GuardenError(f"{where}: unknown key {key!r}", errors.HOST_NOT_AS_ASSUMED)

    ports = document.get("ports", {})
    if not isinstance(ports, dict):
        raise errors.GuardenError(f"{where}: [ports] is not a table", errors.HOST_NOT_AS_ASSUMED)
    extra = sorted(set(ports) - PORT_KEYS)
    if extra:
        raise errors.GuardenError(
            f"{where}: [ports] has an unknown key {extra[0]!r}", errors.HOST_NOT_AS_ASSUMED
        )

    retention = document.get("retention", {})
    if not isinstance(retention, dict):
        raise errors.GuardenError(
            f"{where}: [retention] is not a table", errors.HOST_NOT_AS_ASSUMED
        )
    extra = sorted(set(retention) - RETENTION_KEYS)
    if extra:
        raise errors.GuardenError(
            f"{where}: [retention] has an unknown key {extra[0]!r}", errors.HOST_NOT_AS_ASSUMED
        )

    for table, allowed in (
        ("groups", GROUP_KEYS),
        ("mounts", MOUNT_KEYS),
        ("firewall", FIREWALL_KEYS),
        ("expose", EXPOSE_KEYS),
        ("basicauth", BASICAUTH_KEYS),
        ("ownership", OWNERSHIP_KEYS),
        ("tcp", TCP_KEYS),
    ):
        section = document.get(table, {})
        if not isinstance(section, dict):
            raise errors.GuardenError(
                f"{where}: [{table}] is not a table", errors.HOST_NOT_AS_ASSUMED
            )
        extra = sorted(set(section) - allowed)
        if extra:
            raise errors.GuardenError(
                f"{where}: [{table}] has an unknown key {extra[0]!r}", errors.HOST_NOT_AS_ASSUMED
            )

    return Overrides(
        open=_port_grants(ports, f"{where} [ports]"),
        keep_last=_int(retention, "keep_last", f"{where} [retention]"),
        free_limit=_float(retention, "free_limit", f"{where} [retention]"),
        weekly=_int(retention, "weekly", f"{where} [retention]"),
        monthly=_int(retention, "monthly", f"{where} [retention]"),
        quarterly=_int(retention, "quarterly", f"{where} [retention]"),
        groups=_string_list(document.get("groups", {}), "add", GROUP_KEYS, f"{where} [groups]"),
        mounts=_string_list(document.get("mounts", {}), "allow", MOUNT_KEYS, f"{where} [mounts]"),
        firewall=_string_list(
            document.get("firewall", {}), "allow", FIREWALL_KEYS, f"{where} [firewall]"
        ),
        expose_tunnel=_string_list(
            document.get("expose", {}), "tunnel", EXPOSE_KEYS, f"{where} [expose]"
        ),
        expose_tunnel_only=_string_list(
            document.get("expose", {}), "tunnel_only", EXPOSE_KEYS, f"{where} [expose]"
        ),
        basicauth_required=_bool(
            document.get("basicauth", {}), "required", f"{where} [basicauth]"
        ),
        volume_owners=_volume_owners(
            document.get("ownership", {}), f"{where} [ownership]"
        ),
        tcp_routes=_tcp_routes(
            document.get("tcp", {}).get("routes", {}), f"{where} [tcp]"
        ),
    )


def seeded(track, overrides: Overrides | None = None) -> Overrides:
    """A new service's overrides: the track's retention defaults, and nothing else.

    The track's `free_limit` and `keep_last` are written rather than left to be
    defaulted at read time, so `weedr service list` reports a value an operator
    can find and change in the one file that is the admin's to change.
    """
    if overrides is None:
        return Overrides(
            keep_last=track.keep_last,
            free_limit=track.free_limit,
            weekly=WEEKLY,
            monthly=MONTHLY,
            quarterly=QUARTERLY,
        )
    if overrides.keep_last is None:
        overrides.keep_last = track.keep_last
    if overrides.free_limit is None:
        overrides.free_limit = track.free_limit
    if overrides.weekly is None:
        overrides.weekly = WEEKLY
    if overrides.monthly is None:
        overrides.monthly = MONTHLY
    if overrides.quarterly is None:
        overrides.quarterly = QUARTERLY
    return overrides


def save(service: str, overrides: Overrides, owner: tuple[int, int]) -> None:
    conf.write_toml(paths.overrides(service), overrides.to_document(), OVERRIDES_MODE, owner)
    try:
        os.chmod(paths.overrides(service).parent, 0o755)
    except OSError:
        pass
