"""Cloudflare reconciliation for deployed tunnel routes.

A manifest's `cloudflare` class drives desired resources: `private` gets one
Cloudflare One hostname route per final host and no Access application, while
`published` gets the proxied CNAME and Access application. The derived service
registry records a root-owned `published-public` exception for the access-free
published case only; `private` and normal `published` need no per-route grant.
The root-owned `[cloudflare]` table decides account, zone, Access policy and
attestations. The reconciler records every resource it creates in state, writes
state after every mutation, refuses unowned conflicts, and only deletes
state-owned ids.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from guarden import conf, durations, errors, names, paths, registry, tool, users
from guarden import config as config_mod
from guarden import manifest as manifest_mod

API_BASE = "https://api.cloudflare.com/client/v4"

APPROVED_CLASSES = registry.CLOUDFLARE_CLASSES
GRANTABLE_CLASSES = ("published-public",)
CLOUDFLARE_REQUESTS = ("private", "published")


def effective_class(request: str | None, approved: str | None = None) -> str:
    """The deployed class a route's manifest request and root exception resolve to."""
    if request in (None, "", "none"):
        return "none"
    if request == "private":
        return "private"
    if request == "published":
        return "published-public" if approved == "published-public" else "published"
    return str(request)

HOSTNAME_ROUTE = "hostname_route"
DNS_RECORD = "dns_record"
ACCESS_APP = "access_app"
KINDS = (HOSTNAME_ROUTE, DNS_RECORD, ACCESS_APP)
CREATE_ORDER = (ACCESS_APP, HOSTNAME_ROUTE, DNS_RECORD)
DELETE_ORDER = (DNS_RECORD, ACCESS_APP, HOSTNAME_ROUTE)

STATE_MODE = 0o640
STATE_VERSION = 1
MARKER_PREFIX = "guarden cloudflare "

APPLIED = "applied"
PLANNED = "planned"
CLEAN = "clean"
DRIFT = "drift"
UNCONFIGURED = "unconfigured"
FAILED = "failed"

CHECKLIST = (
    "checklist: Gateway proxy TCP/UDP is enabled on the Cloudflare account",
    "checklist: WARP split tunnel forwards 172.64.128.0/20 and the IPv6 range",
    "checklist: Local Domain Fallback removes every private hostname TLD",
    "checklist: cloudflared is pinned at or above 2025.7.0",
    "checklist: published hosts are in the active Cloudflare zone and ACME HTTP-01 is not "
    "intercepted",
)


class Unconfigured(errors.GuardenError):
    """A host configuration value the reconciler needs is empty."""


class _ApiFailure(Exception):
    def __init__(self, url: str, detail: str) -> None:
        super().__init__(detail)
        self.url = url
        self.detail = detail


@dataclass(frozen=True)
class Resource:
    kind: str
    host: str
    service: str
    label: str
    marker: str
    tunnel_id: str = ""
    route_class: str = ""
    access_required: bool = False

    @property
    def key(self) -> str:
        return resource_key(self.kind, self.host)


def resource_key(kind: str, host: str) -> str:
    return f"{kind}:{host.lower()}"


def ownership_marker(host: str) -> str:
    return f"{MARKER_PREFIX}{host}"


def marker_owned(value: Any, host: str) -> bool:
    return isinstance(value, str) and value == ownership_marker(host)


def _owner() -> tuple[int, int]:
    return (0, users.group_id("guarden"))


@dataclass
class State:
    resources: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {"version": STATE_VERSION}
        if self.resources:
            document["resources"] = {
                key: dict(self.resources[key]) for key in sorted(self.resources)
            }
        return document

    @classmethod
    def from_document(cls, document: Any) -> State:
        if not isinstance(document, dict):
            raise errors.GuardenError(
                f"{paths.CLOUDFLARE_STATE} is not a TOML document", errors.HOST_NOT_AS_ASSUMED
            )
        if not document:
            return cls()
        version = document.get("version", STATE_VERSION)
        if version != STATE_VERSION:
            raise errors.GuardenError(
                f"{paths.CLOUDFLARE_STATE} has state version {version!r}, not {STATE_VERSION}",
                errors.HOST_NOT_AS_ASSUMED,
            )
        raw = document.get("resources")
        if raw is None:
            return cls()
        if isinstance(raw, list):
            raw = {str(index): entry for index, entry in enumerate(raw)}
        if not isinstance(raw, dict):
            raise errors.GuardenError(
                f"{paths.CLOUDFLARE_STATE}: resources is a table of recorded resources",
                errors.HOST_NOT_AS_ASSUMED,
            )
        resources: dict[str, dict[str, Any]] = {}
        for key, entry in raw.items():
            if not isinstance(entry, dict):
                raise errors.GuardenError(
                    f"{paths.CLOUDFLARE_STATE}: resource {key!r} is not a table",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            kind = entry.get("kind")
            host = entry.get("host")
            if kind not in KINDS or not isinstance(host, str) or not host:
                raise errors.GuardenError(
                    f"{paths.CLOUDFLARE_STATE}: resource {key!r} does not name a known "
                    f"kind and host",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            resource_id = entry.get("id")
            if not isinstance(resource_id, str) or not resource_id:
                raise errors.GuardenError(
                    f"{paths.CLOUDFLARE_STATE}: resource {key!r} does not record an id",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            resources[resource_key(str(kind), str(host))] = dict(entry)
        return cls(resources=resources)


def load_state() -> State:
    return State.from_document(conf.read_toml(paths.CLOUDFLARE_STATE))


def save_state(state: State) -> None:
    conf.write_toml(paths.CLOUDFLARE_STATE, state.to_document(), STATE_MODE, _owner())


def read_state() -> State:
    return load_state()


def write_state(state: State) -> None:
    save_state(state)


def access_aud(host: str, state: State | None = None) -> str | None:
    current = load_state() if state is None else state
    for entry in current.resources.values():
        if entry.get("kind") == ACCESS_APP and str(entry.get("host", "")).lower() == host.lower():
            aud = entry.get("aud")
            if isinstance(aud, str) and aud:
                return aud
    return None


def access_entry(host: str, state: State | None = None) -> dict[str, Any] | None:
    current = load_state() if state is None else state
    for entry in current.resources.values():
        if entry.get("kind") == ACCESS_APP and str(entry.get("host", "")).lower() == host.lower():
            return dict(entry)
    return None


def validate_request(
    service: str,
    label: str,
    request: str,
    approved: str | None,
    destination: str | None,
    protocol: str = "http",
    access: bool | None = None,
) -> str:
    if protocol == "tcp":
        raise errors.GuardenError(
            f"{service}: the route {label!r} requests cloudflare {request!r} on protocol tcp, "
            f"and a Cloudflare route is HTTP/TCP TLS on 443 only; protocol tcp is refused"
        )
    if request not in CLOUDFLARE_REQUESTS:
        raise errors.GuardenError(
            f"{service}: the route {label!r} requests cloudflare {request!r}, and a request "
            f"is one of {', '.join(CLOUDFLARE_REQUESTS)}"
        )
    if request == "private" and access is True:
        raise errors.GuardenError(
            f"{service}: route {label!r} sets `access: true` on a `cloudflare: private` route; "
            f"private routes use the Cloudflare One/WARP baseline and create no Access "
            f"application, so remove `access` or use `cloudflare: published`"
        )
    if approved is not None and approved not in APPROVED_CLASSES:
        raise errors.GuardenError(
            f"{service}: the route {label!r} has approved class {approved!r}, and an approved "
            f"class is one of {', '.join(APPROVED_CLASSES)}"
        )
    if destination != "tunnel":
        raise errors.GuardenError(
            f"{service}: the route {label!r} requests cloudflare {request!r}, but its "
            f"destination is {destination!r}; a Cloudflare route must have destination tunnel"
        )
    return effective_class(request, approved)


def resolve_class(
    service: str,
    label: str,
    request: str,
    approved: str | None,
    destination: str | None,
    protocol: str = "http",
    access: bool | None = None,
) -> str:
    if request in (None, "", "none"):
        return "none"
    return validate_request(
        service, label, request, approved, destination, protocol, access=access
    )


def _pending_document() -> dict[str, dict[str, str]]:
    try:
        raw = conf.read_toml(paths.CLOUDFLARE_GRANTS)
    except errors.GuardenError:
        return {}
    grants: dict[str, dict[str, str]] = {}
    for service, rows in (raw.get("services") or {}).items():
        if not isinstance(rows, dict):
            continue
        grants[str(service)] = {
            str(label): str(klass)
            for label, klass in rows.items()
            if isinstance(label, str) and klass in GRANTABLE_CLASSES
        }
    return grants


def _save_pending(grants: dict[str, dict[str, str]]) -> None:
    if grants:
        conf.write_toml(
            paths.CLOUDFLARE_GRANTS,
            {
                "services": {
                    service: dict(rows)
                    for service, rows in sorted(grants.items())
                    if rows
                }
            },
            0o600,
            _owner(),
        )
    else:
        try:
            paths.CLOUDFLARE_GRANTS.unlink()
        except OSError:
            pass


def pending_approvals(service: str) -> dict[str, str]:
    return dict(_pending_document().get(service, {}))


def clear_pending(service: str) -> None:
    grants = _pending_document()
    if service not in grants:
        return
    grants.pop(service, None)
    _save_pending(grants)


def grant(service: str, label: str, klass: str) -> registry.Registry | None:
    if not isinstance(klass, str) or klass not in GRANTABLE_CLASSES:
        raise errors.GuardenError(
            f"{klass!r} is not a grantable Cloudflare exception; the only root-owned "
            f"exception is {', '.join(GRANTABLE_CLASSES)}, because private and normal "
            f"published routes are manifest-driven",
            errors.REJECTED_INPUT,
        )
    if not isinstance(label, str) or not label:
        raise errors.GuardenError("a Cloudflare grant names a route label", errors.REJECTED_INPUT)
    names.validate(service, "service name")
    with conf.lock("registry"):
        record = registry.load(service)
        if record is None:
            grants = _pending_document()
            grants.setdefault(service, {})[label] = klass
            _save_pending(grants)
            return None
        hosts = getattr(record, "route_hosts", {}) or {}
        destinations = getattr(record, "route_destinations", {}) or {}
        if label not in hosts and label not in destinations:
            raise errors.GuardenError(
                f"{service} has no route labelled {label!r}; the routes are: "
                f"{', '.join(sorted(set(hosts) | set(destinations))) or 'none'}",
                errors.HOST_NOT_AS_ASSUMED,
            )
        if not hasattr(record, "cloudflare_routes"):
            record.cloudflare_routes = {}
        record.cloudflare_routes[label] = klass
        registry.save(record, _owner())
        grants = _pending_document()
        if service in grants and label in grants[service]:
            grants[service].pop(label, None)
            if not grants[service]:
                grants.pop(service, None)
            _save_pending(grants)
        return record


def revoke(service: str, label: str) -> bool:
    if not isinstance(label, str) or not label:
        raise errors.GuardenError("a Cloudflare revoke names a route label", errors.REJECTED_INPUT)
    names.validate(service, "service name")
    with conf.lock("registry"):
        changed = False
        grants = _pending_document()
        if service in grants and label in grants[service]:
            grants[service].pop(label, None)
            if not grants[service]:
                grants.pop(service, None)
            _save_pending(grants)
            changed = True
        record = registry.load(service)
        if record is None:
            if changed:
                return True
            raise errors.GuardenError(
                f"{service} has no registry entry, so it has no route to revoke",
                errors.HOST_NOT_AS_ASSUMED,
            )
        approvals = getattr(record, "cloudflare_routes", {}) or {}
        if label in approvals:
            del record.cloudflare_routes[label]
            registry.save(record, _owner())
            return True
        hosts = getattr(record, "route_hosts", {}) or {}
        destinations = getattr(record, "route_destinations", {}) or {}
        if label not in hosts and label not in destinations:
            raise errors.GuardenError(
                f"{service} has no route labelled {label!r}; the routes are: "
                f"{', '.join(sorted(set(hosts) | set(destinations))) or 'none'}",
                errors.HOST_NOT_AS_ASSUMED,
            )
        return changed

def token() -> str | None:
    path = paths.CLOUDFLARE_TOKEN
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise errors.GuardenError(
            f"{path} must be a regular file, not a symlink or special file",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise errors.GuardenError(
            f"{path} has mode {stat.S_IMODE(info.st_mode):04o}; the Cloudflare API token "
            f"file must be 0600",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if os.geteuid() == 0 and info.st_uid != 0:
        raise errors.GuardenError(
            f"{path} is owned by uid {info.st_uid}; the Cloudflare API token file must be "
            f"root-owned",
            errors.HOST_NOT_AS_ASSUMED,
        )
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if any(character in value for character in "\r\n"):
        raise errors.GuardenError(
            f"{path} contains a newline in the token value", errors.HOST_NOT_AS_ASSUMED
        )
    return value or None


def _curl(url: str, method: str, body: str | None) -> tool.Result:
    config_file = (
        f"header = {json.dumps('Authorization: Bearer ' + (token() or ''))}\n"
        'header = "Content-Type: application/json"\n'
        f"url = {json.dumps(url)}\n"
        f"request = {json.dumps(method)}\n"
    )
    if body is not None:
        config_file += f"data = {json.dumps(body)}\n"
    return tool.call(
        ["curl", "--silent", "--show-error", "--fail", "--config", "-"], stdin=config_file
    )


def _error_detail(document: dict) -> str:
    messages = []
    for item in document.get("errors") or []:
        if isinstance(item, dict):
            message = item.get("message")
            if isinstance(message, str) and message:
                messages.append(message)
    if messages:
        return "; ".join(messages)
    return errors.oneline(json.dumps(document.get("errors") or document))


def _call_document(method: str, path: str, body: dict | None = None) -> Any:
    url = f"{API_BASE}{path}"
    payload = None if body is None else json.dumps(body, separators=(",", ":"))
    result = _curl(url, method, payload)
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip()) or str(
            result.returncode
        )
        raise _ApiFailure(url, detail)
    raw = result.stdout.strip()
    if not raw:
        return None
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _ApiFailure(url, f"the response was not JSON: {errors.oneline(str(exc))}") from None
    if isinstance(document, dict) and document.get("success") is False:
        raise _ApiFailure(url, _error_detail(document))
    return document


def _call(method: str, path: str, body: dict | None = None) -> Any:
    document = _call_document(method, path, body)
    if isinstance(document, dict) and "result" in document:
        return document["result"]
    return document


def _failure_warning(what: str, failure: _ApiFailure) -> str:
    return errors.warn(
        f"the vendor would not {what} at {failure.url}: {failure.detail}; local state for "
        f"that resource is unchanged and the next run will retry"
    )


def _items(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, list):
        return [item for item in result if isinstance(item, dict)]
    if isinstance(result, dict):
        items = result.get("items")
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
        if result:
            return [result]
    return []


def _result_id(result: Any) -> str | None:
    if isinstance(result, dict):
        for key in ("id", "app_id", "record_id", "route_id"):
            value = result.get(key)
            if isinstance(value, str) and value:
                return value
    if isinstance(result, str) and result:
        return result
    return None


def _result_aud(result: Any) -> str:
    if isinstance(result, dict):
        value = result.get("aud")
        if isinstance(value, str):
            return value
    return ""


def _list_pages(path: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while page <= 1000:
        separator = "&" if "?" in path else "?"
        document = _call_document(
            "GET", f"{path}{separator}page={page}&per_page=100"
        )
        if not isinstance(document, dict):
            return items
        items.extend(_items(document.get("result")))
        info = document.get("result_info") or {}
        total = info.get("total_pages") or info.get("totalPages") or 1
        if not isinstance(total, int) or total <= page:
            break
        page += 1
    return items


def _list_hostname_routes(account: str) -> list[dict[str, Any]]:
    return _list_pages(f"/accounts/{account}/zerotrust/routes/hostname")


def _list_dns_records(zone: str) -> list[dict[str, Any]]:
    return _list_pages(f"/zones/{zone}/dns_records")


def _list_access_apps(account: str) -> list[dict[str, Any]]:
    return _list_pages(f"/accounts/{account}/access/apps")


def _get_hostname_route(account: str, route_id: str) -> Any:
    return _call("GET", f"/accounts/{account}/zerotrust/routes/hostname/{route_id}")


def _get_access_policy(account: str, policy_id: str) -> Any:
    url = f"/accounts/{account}/access/policies/{policy_id}"
    result = _call("GET", url)
    if not result:
        raise _ApiFailure(f"{API_BASE}{url}", f"reusable policy {policy_id!r} was not found")
    return result


def _hostname_body(resource: Resource) -> dict[str, Any]:
    return {
        "hostname": resource.host,
        "tunnel_id": resource.tunnel_id,
        "comment": resource.marker,
    }


def _dns_body(resource: Resource) -> dict[str, Any]:
    return {
        "type": "CNAME",
        "name": resource.host,
        "content": f"{resource.tunnel_id}.cfargotunnel.com",
        "proxied": True,
        "comment": resource.marker,
    }


def _session_duration(config) -> str:
    raw = getattr(config.cloudflare, "session_duration", "24h") or "24h"
    return durations.go(durations.parse(raw, "[cloudflare] session_duration"))


def _access_app_body(config, resource: Resource) -> dict[str, Any]:
    """Self-hosted published app body using the API reference's required `domain`.

    Private hostname routes do not create Access applications; `_remote_host_entry`
    still accepts a `destinations` array if the API returns that shape.
    """
    cf = config.cloudflare
    body: dict[str, Any] = {
        "name": resource.marker,
        "domain": resource.host,
        "type": "self_hosted",
        "session_duration": _session_duration(config),
    }
    policy = getattr(cf, "access_policy", "")
    if policy:
        body["policies"] = [{"id": policy}]
    return body


def _create_hostname_route(account: str, resource: Resource) -> str:
    url = f"/accounts/{account}/zerotrust/routes/hostname"
    result = _call("POST", url, _hostname_body(resource))
    identifier = _result_id(result)
    if identifier is None:
        raise _ApiFailure(f"{API_BASE}{url}", "the response carried no route id")
    return identifier


def _update_hostname_route(account: str, route_id: str, resource: Resource) -> Any:
    return _call(
        "PATCH",
        f"/accounts/{account}/zerotrust/routes/hostname/{route_id}",
        _hostname_body(resource),
    )


def _delete_hostname_route(account: str, route_id: str) -> Any:
    return _call("DELETE", f"/accounts/{account}/zerotrust/routes/hostname/{route_id}")


def _create_dns_record(zone: str, resource: Resource) -> str:
    url = f"/zones/{zone}/dns_records"
    result = _call("POST", url, _dns_body(resource))
    identifier = _result_id(result)
    if identifier is None:
        raise _ApiFailure(f"{API_BASE}{url}", "the response carried no DNS record id")
    return identifier


def _update_dns_record(zone: str, record_id: str, resource: Resource) -> Any:
    return _call("PUT", f"/zones/{zone}/dns_records/{record_id}", _dns_body(resource))


def _delete_dns_record(zone: str, record_id: str) -> Any:
    return _call("DELETE", f"/zones/{zone}/dns_records/{record_id}")


def _create_access_app(account: str, config, resource: Resource) -> tuple[str, str]:
    url = f"/accounts/{account}/access/apps"
    result = _call("POST", url, _access_app_body(config, resource))
    identifier = _result_id(result)
    if identifier is None:
        raise _ApiFailure(f"{API_BASE}{url}", "the response carried no Access application id")
    return identifier, _result_aud(result)


def _update_access_app(account: str, app_id: str, config, resource: Resource) -> Any:
    return _call(
        "PUT", f"/accounts/{account}/access/apps/{app_id}", _access_app_body(config, resource)
    )


def _delete_access_app(account: str, app_id: str) -> Any:
    return _call("DELETE", f"/accounts/{account}/access/apps/{app_id}")


def _remote_id(item: dict[str, Any]) -> str:
    value = item.get("id") or item.get("app_id") or item.get("record_id") or item.get("route_id")
    return str(value) if value is not None else ""


def _remote_host_entry(item: dict[str, Any], kind: str | None = None) -> str:
    if kind == ACCESS_APP:
        value = item.get("domain")
        if isinstance(value, str) and value:
            return value.lower()
        destinations = item.get("destinations")
        if isinstance(destinations, list):
            for destination in destinations:
                if not isinstance(destination, dict):
                    continue
                for key in ("uri", "domain", "hostname"):
                    uri = destination.get(key)
                    if isinstance(uri, str) and uri:
                        return uri.lower()
        return ""
    if kind == DNS_RECORD:
        keys = ("name",)
    elif kind == HOSTNAME_ROUTE:
        keys = ("hostname", "host")
    else:
        keys = ("hostname", "domain", "name")
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value:
            return value.lower()
    return ""


def _record_routes(record) -> dict[str, manifest_mod.Route]:
    path = paths.manifest_in_home(record.service, getattr(record, "app", "") or "")
    document = manifest_mod.read(path)
    return {route.host: route for route in document.routes}


def _desired(
    config, strict: bool, protected: set[str] | None = None
) -> tuple[list[Resource], list[str], list[str]]:
    desired: dict[str, Resource] = {}
    issues: list[str] = []
    config_issues: list[str] = []
    cf = getattr(config, "cloudflare", None)
    tunnel_id = getattr(config, "tunnel_id", "") or ""
    zone = getattr(cf, "zone", "") or ""
    edge = getattr(config, "edge", None)
    dashboard = getattr(edge, "dashboard", "off") if edge is not None else "off"
    tunnel_domain = getattr(config, "tunnel_domain", "") or ""
    dashboard_host = f"traefik.{tunnel_domain}" if tunnel_domain else ""

    def add(resource: Resource) -> None:
        desired[resource.key] = resource

    def fail(exc: errors.GuardenError, service: str | None = None) -> None:
        if strict:
            raise exc
        issues.append(exc.message)
        if isinstance(exc, Unconfigured):
            config_issues.append(exc.message)
        if protected is not None and service is not None:
            protected.add(service)

    for service in registry.names():
        record = registry.load(service)
        if record is None:
            continue
        if not getattr(record, "route_hosts", None):
            continue
        approvals = dict(getattr(record, "cloudflare_routes", {}) or {})
        try:
            routes = _record_routes(record)
        except errors.GuardenError as exc:
            fail(exc, service)
            continue
        for label, host in sorted((getattr(record, "route_hosts", {}) or {}).items()):
            route = routes.get(label)
            if route is None:
                fail(
                    errors.GuardenError(
                        f"{service}: the registry route_hosts names route {label!r}, but the "
                        f"manifest has no route with that label; cannot compute Cloudflare "
                        f"desired state for this service",
                        errors.HOST_NOT_AS_ASSUMED,
                    ),
                    service,
                )
                continue
            request = getattr(route, "cloudflare", "none") or "none"
            if request == "none":
                continue
            try:
                approved = approvals.get(label)
                access = getattr(route, "access", None)
                if access is False:
                    raise errors.GuardenError(
                        f"{service}: route {label!r} carries access = false, and a repository "
                        f"cannot opt out of a Cloudflare Access barrier"
                    )
                destination = (getattr(record, "route_destinations", {}) or {}).get(label)
                protocol = getattr(route, "protocol", "http")
                klass = validate_request(
                    service,
                    label,
                    request,
                    approved,
                    destination,
                    protocol,
                    access=access,
                )
                if access is True and klass == "published-public":
                    raise errors.GuardenError(
                        f"{service}: route {label!r} requests Access but has the root-owned "
                        f"published-public exception"
                    )
                if not isinstance(host, str) or not host or not manifest_mod.HOST_RE.match(host):
                    raise errors.GuardenError(
                        f"{service}: the route {label!r} names host {host!r}, which is not a "
                        f"hostname matching {manifest_mod.HOST_RE.pattern}"
                    )
                if dashboard_host and host.lower() == dashboard_host.lower():
                    raise errors.GuardenError(
                        f"{service}: route {label!r} host {host!r} collides with the reserved "
                        f"tunnel dashboard host {dashboard_host!r}; choose another base host",
                        errors.HOST_NOT_AS_ASSUMED,
                    )
                if not tunnel_id:
                    raise Unconfigured(
                        "[ingress] tunnel_id is empty, so the Cloudflare route for "
                        f"{host} cannot name a tunnel",
                        errors.HOST_NOT_AS_ASSUMED,
                    )
                if klass in ("published", "published-public"):
                    zone_name = (getattr(cf, "zone_name", "") or "").lower()
                    if not zone:
                        raise Unconfigured(
                            f"{service}: the route {label!r} is published ({klass}), and "
                            f"[cloudflare] zone is empty; a published host needs the active "
                            f"zone id",
                            errors.HOST_NOT_AS_ASSUMED,
                        )
                    if not zone_name:
                        raise Unconfigured(
                            f"{service}: the route {label!r} is published ({klass}), and "
                            f"[cloudflare] zone_name is empty; a published host must be "
                            f"matched against the public zone name",
                            errors.HOST_NOT_AS_ASSUMED,
                        )
                    host_lower = host.lower()
                    if host_lower != zone_name and not host_lower.endswith("." + zone_name):
                        raise errors.GuardenError(
                            f"{service}: route {label!r} host {host!r} is outside the "
                            f"configured Cloudflare zone {zone_name!r}"
                        )
                marker = ownership_marker(host)
                if klass == "private":
                    add(
                        Resource(
                            kind=HOSTNAME_ROUTE,
                            host=host,
                            service=service,
                            label=label,
                            marker=marker,
                            tunnel_id=tunnel_id,
                            route_class=klass,
                        )
                    )
                if klass in ("published", "published-public"):
                    add(
                        Resource(
                            kind=DNS_RECORD,
                            host=host,
                            service=service,
                            label=label,
                            marker=marker,
                            tunnel_id=tunnel_id,
                            route_class=klass,
                        )
                    )
                if klass == "published":
                    add(
                        Resource(
                            kind=ACCESS_APP,
                            host=host,
                            service=service,
                            label=label,
                            marker=marker,
                            tunnel_id=tunnel_id,
                            route_class=klass,
                            access_required=True,
                        )
                    )
            except errors.GuardenError as exc:
                fail(exc, service)

    if dashboard == "tunnel":
        try:
            if not tunnel_domain or not manifest_mod.HOST_RE.match(f"traefik.{tunnel_domain}"):
                raise errors.GuardenError(
                    f"[edge] dashboard is 'tunnel' and [ingress] tunnel_domain is "
                    f"{tunnel_domain!r}, so the dashboard hostname cannot be formed",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            if not tunnel_id:
                raise Unconfigured(
                    "[ingress] tunnel_id is empty, so the Cloudflare dashboard route "
                    "cannot name a tunnel",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            host = f"traefik.{tunnel_domain}"
            marker = ownership_marker(host)
            add(
                Resource(
                    kind=HOSTNAME_ROUTE,
                    host=host,
                    service="guarden",
                    label="dashboard",
                    marker=marker,
                    tunnel_id=tunnel_id,
                    route_class="private",
                )
            )
            if not bool(getattr(cf, "dashboard_gateway_policy", False)):
                add(
                    Resource(
                        kind=ACCESS_APP,
                        host=host,
                        service="guarden",
                        label="dashboard",
                        marker=marker,
                        tunnel_id=tunnel_id,
                        route_class="private",
                        access_required=True,
                    )
                )
        except errors.GuardenError as exc:
            fail(exc, "guarden")

    return (
        sorted(desired.values(), key=lambda resource: (resource.kind, resource.host)),
        issues,
        config_issues,
    )


def desired(config) -> list[Resource]:
    resources, _issues, _config_issues = _desired(config, strict=True)
    return resources


def _load(config):
    return config_mod.load() if config is None else config


def _missing_config_warning(config, desired_resources: list[Resource]) -> str | None:
    cf = getattr(config, "cloudflare", None)
    if cf is None or not getattr(cf, "account", ""):
        return errors.warn(
            "cloudflare.account is empty in [cloudflare], so nothing was sent to the vendor and "
            "nothing local has changed"
        )
    if token() is None:
        name = getattr(cf, "token_name", "cloudflare")
        return errors.warn(
            f"no API token is planted for {name!r} at {paths.CLOUDFLARE_TOKEN}, so nothing was "
            f"sent to the vendor and nothing local has changed"
        )
    return None


def _policy_precheck(config, desired_resources: list[Resource]) -> tuple[str | None, str | None]:
    if not any(resource.kind == ACCESS_APP for resource in desired_resources):
        return None, None
    cf = config.cloudflare
    policy = getattr(cf, "access_policy", "")
    if not policy:
        return UNCONFIGURED, errors.warn(
            "[cloudflare] access_policy is empty, and a published route requires an Access "
            "application; nothing was changed"
        )
    try:
        _get_access_policy(cf.account, policy)
    except _ApiFailure as exc:
        return FAILED, _failure_warning(f"verify the reusable Access policy {policy!r}", exc)
    return None, None


def _dns_zones(config, desired_resources: list[Resource], state: State) -> list[str]:
    zones: set[str] = set()
    for resource in desired_resources:
        if resource.kind == DNS_RECORD:
            zone = getattr(config.cloudflare, "zone", "")
            if zone:
                zones.add(zone)
    for entry in state.resources.values():
        if entry.get("kind") == DNS_RECORD:
            zone = str(entry.get("zone") or getattr(config.cloudflare, "zone", ""))
            if zone:
                zones.add(zone)
    return sorted(zones)


def _needs_zone(config, desired_resources: list[Resource], state: State) -> bool:
    if any(resource.kind == DNS_RECORD for resource in desired_resources):
        if not getattr(config.cloudflare, "zone", ""):
            return True
    for entry in state.resources.values():
        if entry.get("kind") == DNS_RECORD:
            if not entry.get("zone") and not getattr(config.cloudflare, "zone", ""):
                return True
    return False


def _fetch_remote(config, zones: list[str]) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    account = config.cloudflare.account
    remote: dict[str, list[dict[str, Any]]] = {
        HOSTNAME_ROUTE: [],
        DNS_RECORD: [],
        ACCESS_APP: [],
    }
    lines: list[str] = []
    try:
        remote[HOSTNAME_ROUTE] = _list_hostname_routes(account)
    except _ApiFailure as exc:
        lines.append(_failure_warning("list hostname routes", exc))
    try:
        remote[ACCESS_APP] = _list_access_apps(account)
    except _ApiFailure as exc:
        lines.append(_failure_warning("list Access applications", exc))
    for zone in zones:
        try:
            remote[DNS_RECORD].extend(_list_dns_records(zone))
        except _ApiFailure as exc:
            lines.append(_failure_warning(f"list DNS records for zone {zone}", exc))
    return remote, lines


def _drift_reason(resource: Resource, config, remote: dict[str, Any]) -> str | None:
    if resource.kind == HOSTNAME_ROUTE:
        remote_host = _remote_host_entry(remote, resource.kind)
        if remote_host != resource.host.lower():
            return f"hostname is {remote_host!r}, not {resource.host.lower()!r}"
        if str(remote.get("tunnel_id", "")) != resource.tunnel_id:
            return f"tunnel_id is {remote.get('tunnel_id')!r}, not {resource.tunnel_id!r}"
        if remote.get("comment") != resource.marker:
            return f"comment is {remote.get('comment')!r}, not {resource.marker!r}"
    elif resource.kind == DNS_RECORD:
        if str(remote.get("type", "")).upper() != "CNAME":
            return f"record type is {remote.get('type')!r}, not 'CNAME'"
        remote_host = _remote_host_entry(remote, resource.kind)
        if remote_host != resource.host.lower():
            return f"name is {remote_host!r}, not {resource.host.lower()!r}"
        expected = f"{resource.tunnel_id}.cfargotunnel.com"
        if str(remote.get("content", "")) != expected:
            return f"content is {remote.get('content')!r}, not {expected!r}"
        if remote.get("proxied") is not True:
            return "the CNAME is not proxied"
        if remote.get("comment") != resource.marker:
            return f"comment is {remote.get('comment')!r}, not {resource.marker!r}"
    elif resource.kind == ACCESS_APP:
        if remote.get("name") != resource.marker:
            return f"name is {remote.get('name')!r}, not {resource.marker!r}"
        remote_host = _remote_host_entry(remote, resource.kind)
        if remote_host != resource.host.lower():
            return f"domain is {remote_host!r}, not {resource.host.lower()!r}"
        if "type" in remote and remote.get("type") not in (None, "self_hosted"):
            return f"type is {remote.get('type')!r}, not 'self_hosted'"
        session = _session_duration(config)
        if "session_duration" in remote and remote.get("session_duration") != session:
            return f"session_duration is {remote.get('session_duration')!r}, not {session!r}"
        policy = getattr(config.cloudflare, "access_policy", "")
        policies = remote.get("policies")
        if policy and isinstance(policies, list):
            ids = {
                str(item.get("id"))
                for item in policies
                if isinstance(item, dict) and item.get("id") is not None
            }
            if ids and policy not in ids:
                return f"policies are {sorted(ids)!r}, not including {policy!r}"
    return None


@dataclass
class Diff:
    creates: list[Resource] = field(default_factory=list)
    updates: list[tuple[Resource, dict[str, Any], str]] = field(default_factory=list)
    deletes: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    conflicts: list[tuple[Resource, dict[str, Any]]] = field(default_factory=list)
    state_missing: list[tuple[Resource, dict[str, Any]]] = field(default_factory=list)


def _diff(
    desired_resources: list[Resource],
    state: State,
    remote: dict[str, list[dict[str, Any]]],
    config,
) -> Diff:
    desired_by_key = {resource.key: resource for resource in desired_resources}
    remote_by_id: dict[str, dict[str, dict[str, Any]]] = {}
    remote_by_host: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for kind, items in remote.items():
        by_id: dict[str, dict[str, Any]] = {}
        by_host: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            identifier = _remote_id(item)
            if identifier:
                by_id[identifier] = item
            host = _remote_host_entry(item, kind)
            if host:
                by_host.setdefault(host, []).append(item)
        remote_by_id[kind] = by_id
        remote_by_host[kind] = by_host

    diff = Diff()
    for resource in desired_resources:
        entry = state.resources.get(resource.key)
        state_id = str(entry.get("id", "")) if entry else ""
        matches = remote_by_host.get(resource.kind, {}).get(resource.host.lower(), [])
        for item in matches:
            if not state_id or _remote_id(item) != state_id:
                diff.conflicts.append((resource, item))
        remote_item = None
        if state_id:
            remote_item = remote_by_id.get(resource.kind, {}).get(state_id)
        if state_id and remote_item is None and entry is not None:
            diff.state_missing.append((resource, entry))
        if remote_item is not None:
            reason = _drift_reason(resource, config, remote_item)
            if (
                reason is None
                and resource.kind == ACCESS_APP
                and entry is not None
                and getattr(config.cloudflare, "access_policy", "")
                and str(entry.get("policy_id", ""))
                != str(getattr(config.cloudflare, "access_policy", ""))
            ):
                reason = (
                    f"policy_id is {entry.get('policy_id')!r}, not "
                    f"{config.cloudflare.access_policy!r}"
                )
            if reason:
                diff.updates.append((resource, remote_item, reason))
        else:
            diff.creates.append(resource)
    for key, entry in sorted(state.resources.items()):
        if key not in desired_by_key:
            diff.deletes.append((key, entry))
    return diff


def _conflict_lines(diff: Diff) -> list[str]:
    lines = []
    for resource, item in diff.conflicts:
        lines.append(
            errors.warn(
                f"conflict: an unowned Cloudflare {resource.kind} for {resource.host} already "
                f"exists (id {_remote_id(item)!r}); guarden will not overwrite or delete it"
            )
        )
    return lines


def _zone_check(config, desired_resources: list[Resource]) -> tuple[str | None, str | None]:
    if not any(resource.kind == DNS_RECORD for resource in desired_resources):
        return None, None
    cf = config.cloudflare
    zone = getattr(cf, "zone", "")
    if not zone:
        return UNCONFIGURED, errors.warn(
            "[cloudflare] zone is empty, so published DNS ownership cannot be verified"
        )
    try:
        metadata = _call("GET", f"/zones/{zone}")
    except _ApiFailure as exc:
        return FAILED, _failure_warning("verify the active Cloudflare zone", exc)
    if not isinstance(metadata, dict):
        return FAILED, errors.warn(
            f"the Cloudflare API returned no active zone metadata for {zone!r}"
        )
    status = str(metadata.get("status", "")).lower()
    if status and status != "active":
        return FAILED, errors.warn(
            f"the Cloudflare zone {zone!r} has status {status!r}, not active; no published "
            f"host can be reconciled"
        )
    name = str(metadata.get("name") or "").lower()
    configured = str(getattr(cf, "zone_name", "") or "").lower()
    if configured and name and configured != name:
        return FAILED, errors.warn(
            f"[cloudflare] zone_name {configured!r} does not match the API zone name {name!r}"
        )
    zone_name = name or configured
    if not zone_name:
        return FAILED, errors.warn(
            f"the Cloudflare zone {zone!r} returned no name and [cloudflare] zone_name is empty"
        )
    for resource in desired_resources:
        if resource.kind != DNS_RECORD:
            continue
        host = resource.host.lower()
        if host != zone_name and not host.endswith("." + zone_name):
            return FAILED, errors.warn(
                f"published host {resource.host!r} is outside the active Cloudflare zone "
                f"{zone_name!r}"
            )
    return None, None


def _virtual_network_refusal(config, desired_resources: list[Resource], state=None):
    vnet = getattr(config.cloudflare, "virtual_network", "") or ""
    if not vnet:
        return None, None
    uses_hostname_route = any(
        resource.kind == HOSTNAME_ROUTE for resource in desired_resources
    )
    if state is not None:
        uses_hostname_route = uses_hostname_route or any(
            entry.get("kind") == HOSTNAME_ROUTE for entry in state.resources.values()
        )
    if not uses_hostname_route:
        return None, None
    return FAILED, errors.warn(
        f"[cloudflare] virtual_network is {vnet!r}; this reconciler uses the account's "
        f"default virtual network and refuses a non-default virtual network"
    )


def _team_name_refusal(config, desired_resources: list[Resource]) -> str | None:
    needs_team = any(
        resource.kind == ACCESS_APP
        and resource.route_class in ("published", "published-public")
        for resource in desired_resources
    )
    if needs_team and not getattr(config.cloudflare, "team_name", ""):
        return errors.warn(
            "[cloudflare] team_name is empty, and a published Access route needs origin "
            "Access JWT validation; apply refuses before creating any resource"
        )
    return None


def _prereq_lines(config, desired_resources: list[Resource]) -> list[str]:
    lines: list[str] = []
    cf = config.cloudflare
    if any(resource.kind == ACCESS_APP for resource in desired_resources):
        if not getattr(cf, "team_name", ""):
            lines.append(
                errors.warn(
                    "[cloudflare] team_name is empty, so origin Access JWT validation has no team"
                )
            )
    if getattr(cf, "virtual_network", "") and any(
        resource.kind == HOSTNAME_ROUTE for resource in desired_resources
    ):
        lines.append(
            errors.warn(
                f"[cloudflare] virtual_network is {cf.virtual_network!r}; non-default virtual "
                f"networks are out of scope and apply refuses them"
            )
        )
    return lines


def plan(config=None) -> tuple[str, list[str]]:
    config = _load(config)
    try:
        desired_resources = desired(config)
    except Unconfigured as exc:
        return UNCONFIGURED, [errors.warn(exc.message)]
    warning = _missing_config_warning(config, desired_resources)
    if warning is not None:
        return UNCONFIGURED, [warning]
    state = load_state()
    if _needs_zone(config, desired_resources, state) and not getattr(config.cloudflare, "zone", ""):
        return UNCONFIGURED, [
            errors.warn(
                "[cloudflare] zone is empty, so published DNS resources cannot be reconciled; "
                "nothing local has changed"
            )
        ]
    policy_status, policy_line = _policy_precheck(config, desired_resources)
    if policy_status is not None:
        return policy_status, [policy_line]
    zone_status, zone_line = _zone_check(config, desired_resources)
    if zone_status is not None:
        return zone_status, [zone_line]
    vnet_status, vnet_line = _virtual_network_refusal(config, desired_resources, state)
    if vnet_status is not None:
        return vnet_status, [vnet_line]
    zones = _dns_zones(config, desired_resources, state)
    remote, failures = _fetch_remote(config, zones)
    if failures:
        return FAILED, failures
    diff = _diff(desired_resources, state, remote, config)
    lines: list[str] = list(CHECKLIST)
    lines.extend(_prereq_lines(config, desired_resources))
    lines.extend(_conflict_lines(diff))
    for _key, entry in sorted(
        diff.deletes, key=lambda item: (item[1].get("kind", ""), item[1].get("host", ""))
    ):
        lines.append(
            f"delete {entry.get('kind')} {entry.get('host')} (state id {entry.get('id')})"
        )
    for resource, _remote, reason in sorted(
        diff.updates, key=lambda item: (item[0].kind, item[0].host)
    ):
        lines.append(f"update {resource.kind} {resource.host}: {reason}")
    for resource in sorted(diff.creates, key=lambda item: (item.kind, item.host)):
        suffix = ""
        if any(resource.key == missing.key for missing, _entry in diff.state_missing):
            suffix = " (recorded id is absent from the API)"
        lines.append(f"create {resource.kind} {resource.host}{suffix}")
    if not diff.creates and not diff.updates and not diff.deletes and not diff.conflicts:
        lines.append("no Cloudflare changes")
    if diff.conflicts:
        return FAILED, lines
    return PLANNED, lines


def check(config=None) -> tuple[str, list[str]]:
    config = _load(config)
    desired_resources, issues, config_issues = _desired(config, strict=False)
    lines = [errors.warn(issue) for issue in issues]
    only_config_issues = bool(config_issues) and len(config_issues) == len(issues)
    drift = bool(issues) and not only_config_issues
    warning = _missing_config_warning(config, desired_resources)
    if warning is not None:
        if only_config_issues:
            lines.append(warning)
            return UNCONFIGURED, lines
        if not drift:
            return UNCONFIGURED, [warning]
        lines.append(warning)
        return DRIFT, lines
    if only_config_issues:
        return UNCONFIGURED, lines
    state = load_state()
    if _needs_zone(config, desired_resources, state) and not getattr(config.cloudflare, "zone", ""):
        lines.append(
            errors.warn("[cloudflare] zone is empty, so published DNS drift cannot be checked")
        )
        return UNCONFIGURED, lines
    policy_status, policy_line = _policy_precheck(config, desired_resources)
    if policy_status is not None:
        lines.append(policy_line)
        drift = True
    zone_status, zone_line = _zone_check(config, desired_resources)
    if zone_status is not None:
        lines.append(zone_line)
        if zone_status == FAILED:
            return FAILED, lines
        drift = True
    vnet_status, vnet_line = _virtual_network_refusal(config, desired_resources, state)
    if vnet_status is not None:
        lines.append(vnet_line)
        drift = True
    prereq_lines = _prereq_lines(config, desired_resources)
    if prereq_lines:
        lines.extend(prereq_lines)
        drift = True
    zones = _dns_zones(config, desired_resources, state)
    remote, failures = _fetch_remote(config, zones)
    if failures:
        lines.extend(failures)
        return FAILED, lines
    diff = _diff(desired_resources, state, remote, config)
    for line in _conflict_lines(diff):
        lines.append(line)
        drift = True
    for resource, entry in diff.state_missing:
        lines.append(
            errors.warn(
                f"drift: state records {resource.kind} {resource.host} id {entry.get('id')!r}, "
                f"and the API has no such resource"
            )
        )
        drift = True
    for resource, _remote, reason in sorted(
        diff.updates, key=lambda item: (item[0].kind, item[0].host)
    ):
        lines.append(errors.warn(f"drift: {resource.kind} {resource.host}: {reason}"))
        drift = True
    for resource in sorted(diff.creates, key=lambda item: (item.kind, item.host)):
        if not any(resource.key == missing.key for missing, _entry in diff.state_missing):
            lines.append(errors.warn(f"missing: {resource.kind} {resource.host} is not created"))
        drift = True
    for _key, entry in sorted(
        diff.deletes, key=lambda item: (item[1].get("kind", ""), item[1].get("host", ""))
    ):
        lines.append(
            errors.warn(
                f"stale: state records {entry.get('kind')} {entry.get('host')} id "
                f"{entry.get('id')!r}, which is no longer desired"
            )
        )
        drift = True
    for resource in desired_resources:
        if resource.kind != ACCESS_APP:
            continue
        entry = state.resources.get(resource.key)
        if entry is not None and not entry.get("aud"):
            lines.append(
                errors.warn(f"drift: Access application state for {resource.host} has no aud tag")
            )
            drift = True
    if drift:
        return DRIFT, lines
    return CLEAN, lines


def _state_entry(
    resource: Resource, identifier: str, config, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": identifier,
        "kind": resource.kind,
        "host": resource.host,
        "service": resource.service,
        "label": resource.label,
        "marker": resource.marker,
        "owned": True,
        "tunnel_id": resource.tunnel_id,
        "route_class": resource.route_class,
    }
    if resource.kind == ACCESS_APP:
        entry["app_id"] = identifier
        entry["aud"] = (extra or {}).get("aud", "")
        policy = getattr(config.cloudflare, "access_policy", "")
        if policy:
            entry["policy_id"] = policy
    elif resource.kind == DNS_RECORD:
        zone = getattr(config.cloudflare, "zone", "")
        if zone:
            entry["zone"] = zone
    return entry


def _delete_remote(config, entry: dict[str, Any]) -> None:
    kind = entry.get("kind")
    identifier = str(entry.get("id", ""))
    account = config.cloudflare.account
    if kind == HOSTNAME_ROUTE:
        _delete_hostname_route(account, identifier)
    elif kind == DNS_RECORD:
        zone = str(entry.get("zone") or getattr(config.cloudflare, "zone", ""))
        _delete_dns_record(zone, identifier)
    elif kind == ACCESS_APP:
        _delete_access_app(account, identifier)
    else:
        raise errors.GuardenError(
            f"cloudflare state names an unknown resource kind {kind!r}",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _create_remote(config, resource: Resource) -> tuple[str, str]:
    account = config.cloudflare.account
    zone = getattr(config.cloudflare, "zone", "")
    if resource.kind == HOSTNAME_ROUTE:
        return _create_hostname_route(account, resource), ""
    if resource.kind == DNS_RECORD:
        return _create_dns_record(zone, resource), ""
    if resource.kind == ACCESS_APP:
        return _create_access_app(account, config, resource)
    raise errors.GuardenError(
        f"unknown Cloudflare resource kind {resource.kind!r}", errors.HOST_NOT_AS_ASSUMED
    )


def _update_remote(config, resource: Resource, identifier: str) -> Any:
    account = config.cloudflare.account
    zone = getattr(config.cloudflare, "zone", "")
    if resource.kind == HOSTNAME_ROUTE:
        return _update_hostname_route(account, identifier, resource)
    if resource.kind == DNS_RECORD:
        return _update_dns_record(zone, identifier, resource)
    if resource.kind == ACCESS_APP:
        return _update_access_app(account, identifier, config, resource)
    raise errors.GuardenError(
        f"unknown Cloudflare resource kind {resource.kind!r}", errors.HOST_NOT_AS_ASSUMED
    )


@contextmanager
def _cloudflare_lock():
    with conf.lock("cloudflare"):
        yield


def _prune_stale_for_issues(
    config,
    desired_resources: list[Resource],
    state: State,
    protected: set[str] | None = None,
) -> list[str]:
    keys = {resource.key for resource in desired_resources}
    protected = protected or set()
    stale = [
        (key, entry)
        for key, entry in state.resources.items()
        if key not in keys and entry.get("service") not in protected
    ]
    if not stale:
        return []
    if _needs_zone(config, [], state) and not getattr(config.cloudflare, "zone", ""):
        return [
            errors.warn(
                "[cloudflare] zone is empty, so stale published DNS resources cannot be pruned"
            )
        ]
    zones = _dns_zones(config, [], state)
    remote, failures = _fetch_remote(config, zones)
    if failures:
        return failures
    remote_by_id: dict[str, dict[str, dict[str, Any]]] = {}
    for kind, items in remote.items():
        remote_by_id[kind] = {
            _remote_id(item): item for item in items if _remote_id(item)
        }
    lines: list[str] = []
    for kind in DELETE_ORDER:
        entries = sorted(
            [(key, entry) for key, entry in stale if entry.get("kind") == kind],
            key=lambda item: str(item[1].get("host", "")),
        )
        for key, entry in entries:
            identifier = str(entry.get("id", ""))
            if remote_by_id.get(kind, {}).get(identifier) is not None:
                try:
                    _delete_remote(config, entry)
                except _ApiFailure as exc:
                    lines.append(
                        _failure_warning(f"delete {kind} {entry.get('host')}", exc)
                    )
                    return lines
                lines.append(f"deleted stale {kind} {entry.get('host')}")
            else:
                lines.append(
                    f"removed state record for absent stale {kind} {entry.get('host')}"
                )
            state.resources.pop(key, None)
            save_state(state)
    return lines


def apply(config=None) -> tuple[str, list[str]]:
    config = _load(config)
    protected: set[str] = set()
    desired_resources, desired_issues, config_issues = _desired(
        config, strict=False, protected=protected
    )
    if desired_issues:
        lines = [errors.warn(issue) for issue in desired_issues]
        warning = _missing_config_warning(config, desired_resources)
        if warning is not None:
            lines.append(warning)
        if warning is not None or config_issues:
            return UNCONFIGURED, lines
        pruned: list[str] = []
        with _cloudflare_lock():
            state = load_state()
            pruned = _prune_stale_for_issues(
                config, desired_resources, state, protected=protected
            )
        message = "; ".join([*desired_issues, *pruned])
        raise errors.GuardenError(message, errors.REJECTED_INPUT)
    warning = _missing_config_warning(config, desired_resources)
    if warning is not None:
        return UNCONFIGURED, [warning]
    team_refusal = _team_name_refusal(config, desired_resources)
    if team_refusal is not None:
        return FAILED, [team_refusal]
    with _cloudflare_lock():
        policy_status, policy_line = _policy_precheck(config, desired_resources)
        if policy_status is not None:
            return policy_status, [policy_line]
        state = load_state()
        vnet_status, vnet_line = _virtual_network_refusal(config, desired_resources, state)
        if vnet_status is not None:
            return vnet_status, [vnet_line]
        zone_status, zone_line = _zone_check(config, desired_resources)
        if zone_status is not None:
            return zone_status, [zone_line]
        if _needs_zone(config, desired_resources, state) and not getattr(
            config.cloudflare, "zone", ""
        ):
            return UNCONFIGURED, [
                errors.warn(
                    "[cloudflare] zone is empty, so published DNS resources cannot be reconciled; "
                    "nothing local has changed"
                )
            ]
        zones = _dns_zones(config, desired_resources, state)
        remote, failures = _fetch_remote(config, zones)
        if failures:
            return FAILED, failures
        diff = _diff(desired_resources, state, remote, config)
        if diff.conflicts:
            return FAILED, _conflict_lines(diff)
        lines: list[str] = []
        remote_by_id: dict[str, dict[str, dict[str, Any]]] = {}
        for kind, items in remote.items():
            remote_by_id[kind] = {
                _remote_id(item): item for item in items if _remote_id(item)
            }
        for kind in DELETE_ORDER:
            stale = [
                (key, entry)
                for key, entry in diff.deletes
                if entry.get("kind") == kind
            ]
            for key, entry in sorted(stale, key=lambda item: str(item[1].get("host", ""))):
                identifier = str(entry.get("id", ""))
                if remote_by_id.get(kind, {}).get(identifier) is not None:
                    try:
                        _delete_remote(config, entry)
                    except _ApiFailure as exc:
                        lines.append(
                            _failure_warning(f"delete {kind} {entry.get('host')}", exc)
                        )
                        return FAILED, lines
                    lines.append(f"deleted {kind} {entry.get('host')}")
                else:
                    lines.append(
                        f"removed state record for absent {kind} {entry.get('host')}"
                    )
                state.resources.pop(key, None)
                save_state(state)
        updates = {
            resource.key: (resource, remote_item, reason)
            for resource, remote_item, reason in diff.updates
        }
        creates = {resource.key for resource in diff.creates}
        for kind in CREATE_ORDER:
            for resource in sorted(
                [item for item in desired_resources if item.kind == kind],
                key=lambda item: item.host,
            ):
                if resource.key in updates:
                    entry = state.resources.get(resource.key)
                    if entry is None:
                        continue
                    identifier = str(entry.get("id", ""))
                    reason = updates[resource.key][2]
                    try:
                        result = _update_remote(config, resource, identifier)
                    except _ApiFailure as exc:
                        lines.append(
                            _failure_warning(f"update {kind} {resource.host}", exc)
                        )
                        return FAILED, lines
                    merged = _state_entry(resource, identifier, config)
                    if resource.kind == ACCESS_APP:
                        existing = state.resources.get(resource.key, {})
                        aud = _result_aud(result) or existing.get("aud", "")
                        merged = _state_entry(resource, identifier, config, {"aud": aud})
                        merged["app_id"] = identifier
                        if existing.get("policy_id") and not merged.get("policy_id"):
                            merged["policy_id"] = existing["policy_id"]
                    state.resources[resource.key] = merged
                    save_state(state)
                    lines.append(f"updated {kind} {resource.host}: {reason}")
                elif resource.key in creates:
                    try:
                        identifier, aud = _create_remote(config, resource)
                    except _ApiFailure as exc:
                        lines.append(
                            _failure_warning(f"create {kind} {resource.host}", exc)
                        )
                        return FAILED, lines
                    state.resources[resource.key] = _state_entry(
                        resource, identifier, config, {"aud": aud}
                    )
                    save_state(state)
                    lines.append(f"created {kind} {resource.host}")
                elif resource.kind == ACCESS_APP:
                    entry = state.resources.get(resource.key)
                    if entry is not None:
                        remote_item = None
                        identifier = str(entry.get("id", ""))
                        remote_item = remote_by_id.get(kind, {}).get(identifier)
                        if (
                            remote_item is not None
                            and not entry.get("aud")
                            and _result_aud(remote_item)
                        ):
                            entry["aud"] = _result_aud(remote_item)
                            save_state(state)
                            lines.append(f"recorded aud for {kind} {resource.host}")
        if not lines:
            lines.append("Cloudflare resources are already converged")
        return APPLIED, lines


def destroy(config=None) -> tuple[str, list[str]]:
    config = _load(config)
    warning = _missing_config_warning(config, [])
    if warning is not None:
        return UNCONFIGURED, [warning]
    with _cloudflare_lock():
        state = load_state()
        if not state.resources:
            return APPLIED, ["no Cloudflare resources are recorded in state"]
        if _needs_zone(config, [], state) and not getattr(config.cloudflare, "zone", ""):
            return UNCONFIGURED, [
                errors.warn(
                    "[cloudflare] zone is empty, so recorded DNS records cannot be deleted; "
                    "nothing local has changed"
                )
            ]
        zones = _dns_zones(config, [], state)
        remote, failures = _fetch_remote(config, zones)
        if failures:
            return FAILED, failures
        remote_by_id: dict[str, dict[str, dict[str, Any]]] = {}
        for kind, items in remote.items():
            remote_by_id[kind] = {_remote_id(item): item for item in items if _remote_id(item)}
        lines: list[str] = []
        for kind in DELETE_ORDER:
            entries = [
                (key, entry)
                for key, entry in state.resources.items()
                if entry.get("kind") == kind
            ]
            for key, entry in sorted(entries, key=lambda item: str(item[1].get("host", ""))):
                identifier = str(entry.get("id", ""))
                if remote_by_id.get(kind, {}).get(identifier) is None:
                    state.resources.pop(key, None)
                    save_state(state)
                    lines.append(
                        f"{kind} {entry.get('host')} was already absent; removed state record"
                    )
                    continue
                try:
                    _delete_remote(config, entry)
                except _ApiFailure as exc:
                    lines.append(
                        _failure_warning(f"delete {kind} {entry.get('host')}", exc)
                    )
                    return FAILED, lines
                state.resources.pop(key, None)
                save_state(state)
                lines.append(f"deleted {kind} {entry.get('host')}")
        return APPLIED, lines
