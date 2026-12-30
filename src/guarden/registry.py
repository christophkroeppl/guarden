"""`/var/lib/guarden/registry/<name>.toml`: the record of a service's identity.

The registry is a **projection** (spec 3.4): anything derivable from the
manifest and the host is recomputed, and only what cannot be is stored — the
uid, the deployed sha, the allocated publications, the snapshot numbers and the
seeds. It is the single record of a service's identity, its edges, its
publications, its lineage and its ports, and it is `0640 root:guarden` because it
describes the whole topology: a service that can read it can read the map of the
box.

Written only by the mutator, and only through the spec 3.5 protocol. Read with
no lock, because a writer renames and a reader therefore sees the old file or
the new one and never a partial one.

A configuration's *name* is opaque and nothing parses it (spec 8.1): workload
and volume names may both contain `-`, so `<service>-<volume>` cannot be
decomposed. The service's `environment` is a field here precisely so that
anything needing the track reads it from this file rather than guessing from the
name.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from guarden import conf, errors, paths

REGISTRY_MODE = 0o640
SOURCE_MANUAL = "manual"
SOURCE_GITOPS = "gitops"


@dataclass
class Volume:
    name: str
    kind: str
    config: str | None = None
    snapshots: int | None = None

    def to_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {}
        if self.config is not None:
            document["config"] = self.config
        if self.snapshots is not None:
            document["snapshots"] = self.snapshots
        return document

    @classmethod
    def from_document(cls, kind: str, name: str, document: dict) -> Volume:
        return cls(
            name=name,
            kind=kind,
            config=document.get("config"),
            snapshots=document.get("snapshots"),
        )


@dataclass
class Seed:
    """The snapshot a service was forked from, per its own state volume.

    spec 3.4's example writes `seed = { data = 38 }`, and the value here is a
    table rather than a number because **the snapshot belongs to the source**:
    a preview is protected because something was forked from the production
    snapshot it came from, and a number with no service beside it names nothing
    that can be marked. §8.5 requires the reconciler to mark "every snapshot
    named as a `seed` by any service's registry", and a bare number cannot be
    named by anything.
    """

    service: str
    volume: str
    number: int

    def to_document(self) -> dict[str, Any]:
        return {"service": self.service, "volume": self.volume, "number": int(self.number)}

    @classmethod
    def from_document(cls, document: Any) -> Seed:
        """Three fields or a refusal, because a seed missing two of them is not one.

        The registry is guarden's own file and this is the only place a value in
        it can be checked against what it has to be, so a hand edit that dropped
        `service` is caught here rather than becoming a mark on `:@41` — a
        snapshot id with an empty service in it, which is not a snapshot anything
        holds.
        """
        if not isinstance(document, dict):
            raise errors.GuardenError(
                "a seed names the snapshot it was forked from, and a bare number names "
                "nothing that can be marked; it is a table of service, volume and number",
                errors.HOST_NOT_AS_ASSUMED,
            )
        missing = [
            key for key in ("service", "volume", "number") if not document.get(key)
        ]
        if missing:
            raise errors.GuardenError(
                f"a seed is missing {', '.join(missing)}; a seed names the snapshot it was "
                f"forked from, and a seed with no service and volume beside it names "
                f"nothing that can be marked",
                errors.HOST_NOT_AS_ASSUMED,
            )
        return cls(
            service=str(document["service"]),
            volume=str(document["volume"]),
            number=int(document["number"]),
        )


def _seeds(document: Any) -> dict[str, Seed]:
    return {
        name: Seed.from_document(entry)
        for name, entry in (document or {}).items()
    }


def _swap(document: dict) -> dict[str, str]:
    return {str(key): str(aside) for key, aside in (document.get("swap") or {}).items()}


@dataclass
class Instance:
    ref: str
    escaped_ref: str
    created: str
    publication: dict[str, int] = field(default_factory=dict)
    seed: dict[str, Seed] = field(default_factory=dict)
    source_hash: str | None = None
    ingest: str | None = None
    swap: dict[str, str] = field(default_factory=dict)
    unseeded: bool = False

    def to_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {"ref": self.ref, "created": self.created}
        if self.publication:
            document["publication"] = dict(self.publication)
        if self.seed:
            document["seed"] = {name: seed.to_document() for name, seed in self.seed.items()}
        if self.source_hash:
            document["source_hash"] = self.source_hash
        if self.ingest:
            document["ingest"] = self.ingest
        if self.swap:
            document["swap"] = dict(self.swap)
        if self.unseeded:
            document["unseeded"] = True
        return document

    @classmethod
    def from_document(cls, escaped_ref: str, document: dict) -> Instance:
        publication = document.get("publication", {})
        if not isinstance(publication, dict) or not all(
            isinstance(number, int) and not isinstance(number, bool)
            for number in publication.values()
        ):
            raise errors.GuardenError(
                f"registry: instance {escaped_ref!r} records publication {publication!r}, "
                f"and a publication is a table of whole port numbers",
                errors.HOST_NOT_AS_ASSUMED,
            )
        return cls(
            ref=document.get("ref", escaped_ref),
            escaped_ref=escaped_ref,
            created=document.get("created", ""),
            publication=dict(publication),
            seed=_seeds(document.get("seed")),
            source_hash=document.get("source_hash"),
            ingest=document.get("ingest"),
            swap=_swap(document),
            unseeded=bool(document.get("unseeded")),
        )


@dataclass
class RuleEntry:
    """One requested `firewall:` rule: the name a grant names, the chain, the text.

    The name is a request's stable identity and the text is its content, because
    deduplication is by content and the count of grants is by name (spec 7.7).
    A grant is `overrides.toml`'s answer and never enters here as text: this is
    what the manifest asked for, in manifest order, and it installs nothing.
    """

    name: str
    chain: str
    rule: str

    def to_document(self) -> dict[str, str]:
        return {"name": self.name, "chain": self.chain, "rule": self.rule}

    @classmethod
    def from_document(cls, document: Any) -> RuleEntry:
        """Three fields or a refusal, for the reason `Seed.from_document` gives.

        A request missing its `rule` is not a request, and a grant naming it
        would resolve to nothing to install.
        """
        if not isinstance(document, dict):
            raise errors.GuardenError(
                "a requested firewall rule names the rule it wants installed, and a bare "
                "value names no rule; it is a table of name, chain and rule",
                errors.HOST_NOT_AS_ASSUMED,
            )
        missing = [key for key in ("name", "chain", "rule") if not document.get(key)]
        if missing:
            raise errors.GuardenError(
                f"a requested firewall rule is missing {', '.join(missing)}; a request names "
                f"what it wants installed, and one with no rule behind it is nothing to grant",
                errors.HOST_NOT_AS_ASSUMED,
            )
        return cls(
            name=str(document["name"]),
            chain=str(document["chain"]),
            rule=str(document["rule"]),
        )


def _rule_entries(value: Any) -> list[RuleEntry]:
    return [RuleEntry.from_document(entry) for entry in (value or [])]


def _probe_number(value: Any) -> int | None:
    """One of the probe's two numbers as the document spells it, or `None`
    when the document does not carry one: a real `int`, or a decimal string.

    Every other scalar TOML can put in that key is refused by the caller
    instead of coerced, because each of them has its own silent damage:
    `4242.9` truncates to a pin nobody recorded, `true` is `True` and
    `int(True)` is 1, and `inf` raises **OverflowError** out of `int()` — a
    traceback out of `weedr service start` rather than the one line spec 1.2
    promises, which is the class the string case was fixed in (measured:
    `owner_uid = inf` came back as 21 traceback lines). The bool check
    comes before the int check for the same reason, and `OverflowError` is
    caught regardless: the one conversion left is a decimal string, which
    `int()` cannot overflow on, but a reader that lets that class escape is
    the defect this refuses to reintroduce.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdecimal():
        try:
            return int(value)
        except (ValueError, OverflowError):
            return None
    return None


@dataclass
class OwnerUnit:
    """One unit's own probe answer, for a service whose units name more than one
    image: the image the pair was read from, and the pair.

    The image is in the record because the pair is only true of the image it
    was read from — a unit whose `Image=` changes is the probe's condition
    again, and a record that could not say which image answered which unit
    could only answer every unit with ONE image's user, which is the failure
    this field exists to prevent.
    """

    image: str
    uid: int
    gid: int

    def to_document(self) -> dict[str, Any]:
        return {"image": self.image, "uid": self.uid, "gid": self.gid}

    @classmethod
    def from_document(cls, entry: Any, service: str = "", unit: str = "") -> OwnerUnit:
        """Three fields or a refusal, for the reason `RuleEntry.from_document`
        gives: an entry that does not name an image and two numbers is not an
        answer, and rendering it would pin a unit nobody probed.

        **The refusal names the service and the unit it is about.** The twin
        reader for the scalar keys (`_owner_id`) names both, and AGENTS.md asks
        a diagnostic to name the thing it is about: with several services on a
        host, a refusal that names neither leaves the operator with a broken
        record and no way to say which one.
        """
        if not isinstance(entry, dict):
            raise errors.GuardenError(
                f"{_whose(service, unit)}a per-unit image owner is a table of image, uid and "
                "gid, and this one is not",
                errors.HOST_NOT_AS_ASSUMED,
            )
        try:
            image = str(entry["image"])
            raw_uid = entry["uid"]
            raw_gid = entry["gid"]
        except KeyError:
            raise errors.GuardenError(
                f"{_whose(service, unit)}a per-unit image owner is a table of image, uid and "
                "gid, and this one does not carry all three",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
        uid = _probe_number(raw_uid)
        gid = _probe_number(raw_gid)
        if uid is None or gid is None:
            raise errors.GuardenError(
                f"{_whose(service, unit)}a per-unit image owner is a table of image, uid and "
                "gid, and this one's uid or gid is not a whole number",
                errors.HOST_NOT_AS_ASSUMED,
            )
        return cls(image=image, uid=uid, gid=gid)


def _whose(service: str, unit: str) -> str:
    """The subject of a per-unit diagnostic: the service, and the unit when
    the reader knows which one it is reading."""
    if service and unit:
        return f"{service}: the unit {unit}: "
    if service:
        return f"{service}: "
    if unit:
        return f"the unit {unit}: "
    return ""


def _owner_units(document: dict) -> dict[str, OwnerUnit]:
    """The per-unit table, and a refusal when the document's `owner_units` is
    not a table at all.

    The container's shape was the one thing the reader did not guard: a
    hand-edited `owner_units = 5` (or a list) raised `AttributeError` out of
    `weedr service start` — a traceback where spec 1.2 promises one line.
    The ENTRIES are guarded by `OwnerUnit.from_document` and the two scalars
    by `_probe_number`; the container itself was not, and a hand edit is
    exactly the input those guards exist for (measured: the same class
    was paid for twice on the scalar keys).
    """
    raw = document.get("owner_units")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise errors.GuardenError(
            f"{document.get('service', 'the service')}: the registry entry's owner_units is "
            "a table of per-unit image owners, and this one is not",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return {
        name: OwnerUnit.from_document(entry, str(document.get("service", "")), str(name))
        for name, entry in raw.items()
    }

def _exposure(value: Any) -> str | None:
    """Ticket 294's record: a `[exposure] value` table, or `None` for default.

    A table rather than a bare string so the registry's own key set says what
    it is (the `[gate]`, `[generated]` and `[immutable]` tables speak this way),
    and an empty table is the same as no record: an act that wrote nothing is
    not a posture.
    """
    if not isinstance(value, dict):
        return None
    found = value.get("value")
    if not isinstance(found, str) or not found:
        return None
    return found


@dataclass
class Registry:
    service: str
    workload: str
    project: str
    environment: str
    uid: int
    created: str
    owner_uid: int | None = None
    owner_gid: int | None = None
    owner_image: str | None = None
    owner_units: dict[str, OwnerUnit] = field(default_factory=dict)
    source: str = SOURCE_MANUAL
    installed_by: str | None = None
    control_surface: bool = False
    app: str = ""
    deployed_sha: str | None = None
    source_hash: str | None = None
    ingest: str | None = None
    publication: dict[str, int] = field(default_factory=dict)
    edges: dict[str, dict] = field(default_factory=dict)
    urls: dict[str, dict] = field(default_factory=dict)
    provides: list[str] = field(default_factory=list)
    route_hosts: dict[str, str] = field(default_factory=dict)
    route_destinations: dict[str, str] = field(default_factory=dict)
    route_refs: dict[str, list[str]] = field(default_factory=dict)
    ports_requested: list[int] = field(default_factory=list)
    ports_granted: list[int] = field(default_factory=list)
    firewall_requested: list[RuleEntry] = field(default_factory=list)
    firewall_granted: list[str] = field(default_factory=list)
    volumes: dict[str, Volume] = field(default_factory=dict)
    seed: dict[str, Seed] = field(default_factory=dict)
    instances: dict[str, Instance] = field(default_factory=dict)
    gate: dict[str, Any] | None = None
    generated: dict[str, str] = field(default_factory=dict)
    immutable: dict[str, str] = field(default_factory=dict)
    basicauth: bool = False
    exposure: str | None = None
    swap: dict[str, str] = field(default_factory=dict)
    unseeded: bool = False

    def half_swapped(self, escaped_ref: str | None = None) -> bool:
        """Whether a fork or rollback of this service, or of one instance, was cut off
        and its volumes may be of two different times."""
        holder = self.instances.get(escaped_ref) if escaped_ref else self
        return bool(holder and holder.swap)

    def deployment(self, escaped_ref: str | None) -> Registry | Instance | None:
        """What an ingest of this ref records about itself: `ingest` names the last one
        that began, and `source_hash` the tree of the last one that finished."""
        return self.instances.get(escaped_ref) if escaped_ref else self

    def holders(self, refs: list[str] | None) -> list[str]:
        """The refs that hold one recorded claim: an edge or a route host.

        An older guarden wrote none. Every ref the service has counts then, and each
        takes itself off at its own next ingest or removal.
        """
        return refs or sorted(self.instances) or [""]

    def hosts_of(self, ref: str) -> dict[str, str]:
        """The route hosts one ref holds; `route_hosts` is what all of them hold."""
        return {
            label: host for label, host in self.route_hosts.items()
            if ref in self.holders(self.route_refs.get(label))
        }

    def hold_routes(self, ref: str, labels: Iterable[str]) -> None:
        for label in labels:
            held = self.holders(self.route_refs.get(label)) if label in self.route_hosts else []
            self.route_refs[label] = sorted({*held, ref})

    def release_routes(self, ref: str, kept: Iterable[str] = ()) -> bool:
        """Take one ref off every route host but `kept`; a host nobody holds is free.
        Whether the record changed."""
        going = self.hosts_of(ref).keys() - set(kept)
        for label in going:
            left = [one for one in self.holders(self.route_refs.get(label)) if one != ref]
            if left:
                self.route_refs[label] = left
                continue
            for table in (self.route_hosts, self.route_destinations, self.route_refs):
                table.pop(label, None)
        return bool(going)

    def volume_list(self) -> list[Volume]:
        """`state` before `bulk`, then by name: a fixed order, so a regenerated
        registry and a rendered list agree byte for byte."""
        return sorted(self.volumes.values(), key=lambda v: (v.kind != "state", v.name))

    def answer_for(self, unit: str, image: str) -> tuple[int, int] | None:
        """The pair this record holds for THIS unit when it names THIS image,
        and `None` when what the record holds was read from another image or
        from no image at all — either of which makes the unit the probe's
        condition again.

        One predicate for the two halves that read it: the start path, which
        asks whether the record still answers a unit before deciding to probe,
        and the renderer, which asks whether it may write a line at all. They
        were two answers — the renderer took only the unit, so a record whose
        `owner_image` named one thing wrote that pair into a unit naming
        another (round-3 finding 4: the deploy path installs a line the start
        path would have probed first). A record with no `owner_image` — the
        shape written before that field existed — still answers every unit
        with its pair, which is the only case where the image is not part of
        the answer, and a record holding only one of the two numbers has no
        pair to give: unanswered like one never probed.
        """
        if self.owner_units:
            entry = self.owner_units.get(unit)
            if entry is None or entry.image != image:
                return None
            return (entry.uid, entry.gid)
        if self.owner_image and self.owner_image != image:
            return None
        if self.owner_uid is None or self.owner_gid is None:
            return None
        return (self.owner_uid, self.owner_gid)

    def to_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "service": self.service,
            "workload": self.workload,
            "project": self.project,
            "environment": self.environment,
            "uid": self.uid,
            "created": self.created,
            "source": self.source,
        }
        if self.installed_by:
            document["installed_by"] = self.installed_by
        if self.control_surface:
            document["control_surface"] = True
        if self.app:
            document["app"] = self.app
        if self.deployed_sha:
            document["deployed_sha"] = self.deployed_sha
        if self.source_hash:
            document["source_hash"] = self.source_hash
        if self.ingest:
            document["ingest"] = self.ingest
        if self.unseeded:
            document["unseeded"] = True
        if self.owner_uid is not None:
            document["owner_uid"] = self.owner_uid
        if self.owner_gid is not None:
            document["owner_gid"] = self.owner_gid
        if self.owner_image:
            document["owner_image"] = self.owner_image
        if self.owner_units:
            document["owner_units"] = {
                name: unit.to_document() for name, unit in sorted(self.owner_units.items())
            }
        if self.publication:
            document["publication"] = dict(self.publication)
        if self.edges:
            document["edges"] = {name: dict(edge) for name, edge in self.edges.items()}
        if self.urls:
            document["urls"] = {key: dict(claim) for key, claim in self.urls.items()}
        if self.provides:
            document["provides"] = {"kinds": list(self.provides)}
        if self.route_hosts:
            document["route_hosts"] = dict(self.route_hosts)
        if self.route_destinations:
            document["route_destinations"] = dict(self.route_destinations)
        if self.route_refs:
            document["route_refs"] = dict(self.route_refs)
        if self.ports_requested or self.ports_granted:
            document["ports"] = {
                "requested": list(self.ports_requested),
                "granted": list(self.ports_granted),
            }
        if self.firewall_requested or self.firewall_granted:
            firewall: dict[str, Any] = {
                "requested": [entry.to_document() for entry in self.firewall_requested]
            }
            if self.firewall_granted:
                firewall["granted"] = list(self.firewall_granted)
            document["firewall"] = firewall
        state = {v.name: v for v in self.volumes.values() if v.kind == "state"}
        bulk = {v.name: v for v in self.volumes.values() if v.kind == "bulk"}
        if state:
            document["state"] = {name: v.to_document() for name, v in sorted(state.items())}
        if bulk:
            document["bulk"] = {name: v.to_document() for name, v in sorted(bulk.items())}
        if self.seed:
            document["seed"] = {
                name: seed.to_document() for name, seed in sorted(self.seed.items())
            }
        if self.instances:
            document["instances"] = {
                key: instance.to_document() for key, instance in sorted(self.instances.items())
            }
        if self.gate is not None:
            document["gate"] = dict(self.gate)
        if self.generated:
            document["generated"] = dict(self.generated)
        if self.immutable:
            document["immutable"] = dict(self.immutable)
        if self.basicauth:
            document["basicauth"] = True
        if self.exposure:
            document["exposure"] = {"value": self.exposure}
        if self.swap:
            document["swap"] = dict(self.swap)
        return document

    @classmethod
    def from_document(cls, document: dict) -> Registry:
        service = document.get("service", "a service")
        uid = document.get("uid", 0)
        if isinstance(uid, bool) or not isinstance(uid, int):
            raise errors.GuardenError(
                f"registry: {service} records uid {uid!r}, and a uid is a whole number",
                errors.HOST_NOT_AS_ASSUMED,
            )
        publication = document.get("publication") or {}
        if not isinstance(publication, dict) or not all(
            isinstance(number, int) and not isinstance(number, bool)
            for number in publication.values()
        ):
            raise errors.GuardenError(
                f"registry: {service} records publication {publication!r}, and a "
                f"publication is a table of whole port numbers",
                errors.HOST_NOT_AS_ASSUMED,
            )
        volumes: dict[str, Volume] = {}
        for kind in ("state", "bulk"):
            for name, entry in (document.get(kind) or {}).items():
                volumes[name] = Volume.from_document(kind, name, entry or {})
        instances = {
            key: Instance.from_document(key, entry or {})
            for key, entry in (document.get("instances") or {}).items()
        }
        ports = document.get("ports") or {}
        firewall = document.get("firewall") or {}
        provides = (document.get("provides") or {}).get("kinds") or []
        return cls(
            service=document["service"],
            workload=document.get("workload", ""),
            project=document.get("project", ""),
            environment=document.get("environment", ""),
            uid=document.get("uid", 0),
            created=document.get("created", ""),
            source=document.get("source", SOURCE_MANUAL),
            installed_by=document.get("installed_by"),
            control_surface=_control_surface(document),
            app=_app_of_document(document),
            deployed_sha=document.get("deployed_sha"),
            source_hash=document.get("source_hash"),
            ingest=document.get("ingest"),
            owner_uid=_owner_id(document, "owner_uid"),
            owner_gid=_owner_id(document, "owner_gid"),
            owner_image=document.get("owner_image"),
            owner_units=_owner_units(document),
            publication=dict(publication),
            edges={name: dict(edge or {}) for name, edge in (document.get("edges") or {}).items()},
            urls={key: dict(claim or {}) for key, claim in (document.get("urls") or {}).items()},
            provides=list(provides),
            route_hosts=dict(document.get("route_hosts") or {}),
            route_destinations=dict(document.get("route_destinations") or {}),
            route_refs={
                label: list(refs) for label, refs in (document.get("route_refs") or {}).items()
            },
            ports_requested=list(ports.get("requested") or []),
            ports_granted=list(ports.get("granted") or []),
            firewall_requested=_rule_entries(firewall.get("requested")),
            firewall_granted=[str(name) for name in (firewall.get("granted") or [])],
            volumes=volumes,
            seed=_seeds(document.get("seed")),
            instances=instances,
            gate=document.get("gate"),
            generated=dict(document.get("generated") or {}),
            immutable=dict(document.get("immutable") or {}),
            basicauth=bool(document.get("basicauth")),
            exposure=_exposure(document.get("exposure")),
            swap=_swap(document),
            unseeded=bool(document.get("unseeded")),
        )


def _app_of_document(document: dict) -> str:
    """The recorded app root, refused unless it is a path inside a tree.

    An absent key is the tree root — the shape every record written before a
    repository could hold several apps has, and the shape a single-app
    repository still has — so absence is a state and not a gap. A value that is
    not a string, or a path that leaves the tree, is host state that does not
    hold what guarden wrote (spec 1.2, exit 1): the value is a directory the
    mutator reads with root's sight.
    """
    value = document.get("app", "")
    if not isinstance(value, str):
        raise errors.GuardenError(
            f"the registry entry for {document.get('service', 'a service')} records an app "
            f"root that is not a path inside its tree",
            errors.HOST_NOT_AS_ASSUMED,
        )
    from guarden import apps as apps_mod

    return apps_mod.clean(value)


def _owner_id(document: dict, key: str) -> int | None:
    """One of the probe's two numbers as the document spells it: converted,
    or refused.

    `owner_uid` is the field an operator edits BY HAND, so a quoted value
    reaches this reader as a string — and unconverted it walked into the
    renderer's `uid and uid > 0` and out of `weedr service start` as a
    TypeError (measured), a traceback instead of the one line spec 1.2
    promises. Converting is what `OwnerUnit.from_document` already does for
    the per-unit table, and every OTHER scalar a hand edit can put there — a
    float (which `int()` truncates into a pin nobody recorded), a bool (which
    `int()` makes 1), `inf` (which `int()` raises **OverflowError** on, the
    21-line traceback measured before this reader refused it) — is
    refused through the same helper, naming the service and the field: host
    state that does not hold what guarden wrote (spec 1.2, exit 1).
    """
    value = document.get(key)
    if value is None:
        return None
    found = _probe_number(value)
    if found is None:
        raise errors.GuardenError(
            f"{document.get('service', 'the service')}: the registry entry carries "
            f"{value!r} as {key}, and a uid or gid the probe recorded is a whole number",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    return found


def path_for(service: str) -> Path:
    return paths.registry(service)


def load(service: str) -> Registry | None:
    """A service's record, or `None` when it has none. Absent is not an error.

    A file that exists and is empty is a host fault: every writer renames a
    complete record into place.
    """
    target = path_for(service)
    document = conf.read_toml(target)
    if not document:
        try:
            empty = target.stat().st_size == 0
        except FileNotFoundError:
            empty = False
        if not empty:
            return None
        raise errors.GuardenError(
            f"{target} is empty, and a registry record is never empty",
            errors.HOST_NOT_AS_ASSUMED,
        )
    try:
        return Registry.from_document(document)
    except KeyError as exc:
        raise errors.GuardenError(
            f"{path_for(service)} has no {exc.args[0]!r}", errors.HOST_NOT_AS_ASSUMED
        ) from exc
    except (TypeError, ValueError, AttributeError) as exc:
        raise errors.GuardenError(
            f"{path_for(service)} is not a valid registry record: {errors.oneline(str(exc))}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from exc


def require(service: str) -> Registry:
    record = load(service)
    if record is None:
        raise errors.GuardenError(
            f"{service} has no registry entry, so there is nothing to ask about",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return record


def save(registry: Registry, owner: tuple[int, int]) -> None:
    conf.write_toml(path_for(registry.service), registry.to_document(), REGISTRY_MODE, owner)

def load_source(service: str) -> set[Path] | None:
    """The files the last deploy copied into the home, or `None` when none was recorded."""
    target = paths.registry_source(service)
    try:
        return {Path(entry) for entry in json.loads(target.read_text(encoding="utf-8"))}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as exc:
        raise errors.GuardenError(
            f"{target} could not be read: {errors.oneline(str(exc))}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None


def save_source(service: str, copied: set[Path]) -> None:
    text = json.dumps(sorted(str(relative) for relative in copied), indent=0) + "\n"
    conf.write_file(paths.registry_source(service), text, 0o600, (0, 0))


def delete(service: str) -> bool:
    paths.registry_source(service).unlink(missing_ok=True)
    target = path_for(service)
    if not target.exists():
        return False
    target.unlink()
    return True


def names() -> list[str]:
    """Every service with a record, in name order."""
    if not paths.REGISTRY.is_dir():
        return []
    return sorted(path.stem for path in paths.REGISTRY.glob("*.toml"))


def remove_report() -> list[tuple[str, str, str]]:
    """What `weedr service list` says about the removed directory: one
    `(service, when, volume)` per moved volume, in a stable order.

    A removed service has no registry entry — `remove` reverses all of it — so
    there is no `services` object to hang this on, and the human report is where
    it belongs. The JSON field set in spec 1.2 covers `weedr service list --json`
    only, and it is `services`.
    """
    if not paths.REMOVED.is_dir():
        return []
    out: list[tuple[str, str, str]] = []
    for service_dir in sorted(paths.REMOVED.iterdir()):
        if not service_dir.is_dir():
            continue
        for when_dir in sorted(service_dir.iterdir()):
            if not when_dir.is_dir():
                continue
            for volume_dir in sorted(when_dir.iterdir()):
                out.append((service_dir.name, when_dir.name, volume_dir.name))
    return out


def _control_surface(document: dict) -> bool:
    value = document.get("control_surface", False)
    if not isinstance(value, bool):
        raise errors.GuardenError(
            f"registry: control_surface must be a boolean, got {value!r}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return value


def is_control_surface(record) -> bool:
    """Whether this record is the edge's control surface.

    The flag is authoritative. Legacy records predate it, so an installed
    module is consulted; a module that can no longer be read is treated as the
    control surface (fail closed) rather than downgraded to a normal service.
    An app service has no `installed_by` and is never the control surface.
    """
    if record is None:
        return False
    if record.control_surface:
        return True
    if not record.installed_by:
        return False
    from guarden import modules as modules_mod

    try:
        module = modules_mod.read(record.installed_by)
    except (errors.GuardenError, OSError):
        return True
    entry = module.service(record.service)
    return bool(entry and entry.api)
