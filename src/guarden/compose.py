"""`compose.yaml`: the repository's declaration, and the converter that reads it.

**Two halves, and the split is the whole point of this module.**

The *declaration* is the repository's, so the refusal list (spec 6.3) is checked
on it in the vocabulary it was written in: a Compose file that asks for
`cap_add:` is a repository asking for a capability, and the answer is exit `2`
naming the key. The same key in a hand-written quadlet file has no spelling of
its own — it would arrive as a `PodmanArgs=` line, which is refused for the same
reason and named for what it is.

The *translation* is podlet's, and it is **untrusted input rather than a finished
unit** (spec 4). `loom` drives the pinned release, unprivileged, and then
overwrites or removes every field the design has an opinion about. The
`network_mode:` key is the one the spec says is replaced rather than refused —
"`network_mode: host` that survived rendering would give a repository the host's
whole network namespace" — so it is replaced with the `[network]` table's backend
and reported as a `warning:`. Replacing it is as safe as refusing it, and
refusing it would make a repository that asks for the host's network fail rather
than render without it.
"""

from __future__ import annotations

import os
import posixpath
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from guarden import errors, paths

COMPOSE_REL = Path("compose.yaml")

PODLET = paths.BIN / "podlet"

PODLET_RECORD = paths.ETC_GUARDEN / "podlet.release"

PODLET_ARGV = ("--file", "{outdir}", "compose")

ANSI = re.compile(r"\x1b\[[0-9;]*m")

REFUSED_COMPOSE_KEYS: dict[str, str] = {
    "cap_add": "any value",
    "cap_drop": "any value",
    "devices": "any value",
    "userns_mode": "any value",
    "privileged": "true",
    "pid": "any value",
    "podman_args": "any value",
    "security_opt": "any value",
    "tmpfs": "any value",
    "extends": "any value",
    "group_add": "any value",
    "annotations": "any value",
    "ipc": "any value",
    "uts": "any value",
    "cgroup": "any value",
    "device_cgroup_rules": "any value",
    "volumes_from": "any value",
    "use_api_socket": "any value",
    "storage_opt": "any value",
}

SCHEME_PREFIX = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")

MOUNT_OPTIONS = frozenset({"ro", "rw", "z", "Z", "noexec", "nosuid", "nodev"})

SERVICE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def mount_option_refusal(options: Any) -> str | None:
    """The first mount option outside the allowlist, or `None`.

    One helper for every spelling of a mount — quadlet short and long,
    Compose short and long, and what the converter emitted: `ro`, `rw`,
    `z`, `Z` are the whole vocabulary. Anything else (`O`, `U`, `idmap`,
    `upperdir=…`, a propagation word, an upper-case variant) reaches podman
    as an option the declaration never named, so it is refused rather
    than passed through.
    """
    for option in options:
        if option and option not in MOUNT_OPTIONS:
            return option
    return None

EDGE_MODULE = ("gate-traefik", "traefik-production")


def _is_edge_module_path(path: Path) -> bool:
    try:
        relative = path.resolve().relative_to(paths.MODULES.resolve())
    except (OSError, ValueError):
        return False
    return relative.parts[:2] == EDGE_MODULE

REFUSED_COMPOSE_HOST: dict[str, str] = {
    "zram": "a zram device is host configuration, in the root-owned "
            "/etc/guarden/guarden.toml, and it is the operator's",
    "swap": "a swap device is host configuration, and it is the operator's",
    "sysctls": "vm.swappiness and the rest of the host's kernel knobs are converged by "
               "`soil sysctl` from the root-owned guarden.toml",
}

CAP_OWNER = (
    "a resource cap is the operator's, in the admin's own drop-in "
    f"{paths.ADMIN_UNITS}/<uid>/<unit>.container.d/, and never the repository's"
)

WEIGHT_OWNER = (
    "a resource weight is the track's, from the root-owned " f"{paths.GUARDEN_TOML}"
)

OOM_OWNER = (
    "whether a container may outlive a host under memory pressure is the "
    "operator's, in the admin's own drop-in "
    f"{paths.ADMIN_UNITS}/<uid>/<unit>.container.d/"
)

REFUSED_COMPOSE_CAPS: dict[str, str] = {
    "mem_limit": CAP_OWNER,
    "mem_reservation": CAP_OWNER,
    "memswap_limit": CAP_OWNER,
    "mem_swappiness": CAP_OWNER,
    "cpus": CAP_OWNER,
    "cpu_quota": CAP_OWNER,
    "cpu_period": CAP_OWNER,
    "cpu_rt_runtime": CAP_OWNER,
    "cpu_rt_period": CAP_OWNER,
    "cpuset": CAP_OWNER,
    "pids_limit": CAP_OWNER,
    "ulimits": CAP_OWNER,
    "oom_kill_disable": OOM_OWNER,
    "oom_score_adj": OOM_OWNER,
    "cpu_shares": WEIGHT_OWNER,
}

NETWORK_NOT_POD = (
    "there is no shared podman network on a guarden host: the only namespace a "
    "name here can resolve to is the app's own pod {pod!r}"
)

NETWORK_SEVERAL = (
    "a pod is one network namespace, so a service may be on only one network: "
    "the networks here are {names!r} and the app's pod is {pod!r}"
)

NETWORK_OPTIONS = (
    "a `networks:` entry carries options ({keys!r}), and each describes a network "
    "that does not exist on a guarden host: the only namespace a name here can "
    "resolve to is the app's own pod {pod!r}"
)

REFUSED_COMPOSE_TABLES: dict[str, str] = {}


@dataclass(frozen=True)
class Mount:
    """One `volumes:` entry, resolved as far as the renderer needs it."""

    kind: str
    source: str
    target: str
    mode: str = ""

    @property
    def is_path(self) -> bool:
        return self.kind == "bind"


@dataclass
class Translation:
    """What the converter produced: a container and the unit's text.

    The text is read **inside** the converter's scratch directory rather than a
    path to it, because the directory is a temporary one and a path into it is
    gone before the caller could open it.
    """

    container: str
    text: str


def yaml_module():
    try:
        import yaml
    except ImportError:  # pragma: no cover - the same diagnostic as the manifest's
        raise errors.GuardenError(
            "python3-yaml is not importable; it is the distribution's package, "
            "installed by `soil packages`",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    return yaml


def document(path: Path) -> dict[str, Any]:
    """`safe_load` only. A repository is a stranger's document (spec 4)."""
    yaml = yaml_module()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise errors.GuardenError(f"the unit source {path} does not exist") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise errors.GuardenError(
            f"the unit source {path} could not be read: {getattr(exc, 'strerror', exc)}"
        ) from exc
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise errors.GuardenError(
            f"the unit source {path} is not valid YAML: {errors.oneline(str(exc))}"
        ) from exc
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise errors.GuardenError(f"the unit source {path} is not a mapping")
    _refuse_controls(loaded, path, ())
    _refuse_duplicates(yaml.compose(text), path, (), set())
    return loaded


def _refuse_duplicates(node: Any, path: Path, where: tuple, seen_nodes: set[int]) -> None:
    """A mapping key declared twice, refused before the converter runs.

    The converter is given this file's own path, not the document parsed
    above, so what it reads is the original text: a key `safe_load` kept
    only the last of would still be there for it to read first. Two
    parsers, two answers, one of them the host's — so a repeated key is
    rejected input here, where the path can be named.
    """
    yaml = yaml_module()
    if id(node) in seen_nodes:
        return
    if isinstance(node, yaml.MappingNode):
        seen_nodes.add(id(node))
        declared: set[tuple[str, str]] = set()
        for key_node, value_node in node.value:
            if isinstance(key_node, yaml.ScalarNode):
                identity = (key_node.tag, key_node.value)
                if identity in declared:
                    named = ".".join(
                        str(part) for part in where + (key_node.value,)
                    )
                    raise errors.GuardenError(
                        f"the unit source {path}: {named} is declared twice, and "
                        f"a duplicate key is read differently by different parsers"
                    )
                declared.add(identity)
                _refuse_duplicates(
                    value_node, path, where + (key_node.value,), seen_nodes
                )
            else:
                _refuse_duplicates(value_node, path, where, seen_nodes)
    elif isinstance(node, yaml.SequenceNode):
        seen_nodes.add(id(node))
        for index, item in enumerate(node.value):
            _refuse_duplicates(item, path, where + (index,), seen_nodes)


def _newline_safe(where: tuple) -> bool:
    return len(where) >= 3 and where[0] == "services" and (
        where[2] in ("command", "entrypoint", "environment")
        or (len(where) >= 4 and where[2:4] == ("healthcheck", "test"))
    )


def _refuse_controls(node: Any, path: Path, where: tuple) -> None:
    """A control character in any key or scalar, before the converter runs.

    Podlet emits most values quoted or escaped, so a newline there stays on
    one unit line; the fields it emits unescaped (measured: `runtime:` as a
    multi-line `GlobalArgs=`) would carry the rest of the string onto lines
    of its own — a new directive, a new section, a host command. The four
    fields with a legitimate multi-line spelling are exempted for `\n`
    only, because podlet was measured to keep those on one line: command
    and entrypoint arguments are re-quoted, environment and healthcheck
    values are escaped. Every other control character, everywhere, and a
    newline anywhere else, is refused naming the key path.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str):
                _check_control(key, path, where + (key,), allow_newline=False)
            _refuse_controls(value, path, where + (key,))
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _refuse_controls(item, path, where + (index,))
    elif isinstance(node, str):
        _check_control(node, path, where, allow_newline=_newline_safe(where))


def _check_control(value: str, path: Path, where: tuple, allow_newline: bool) -> None:
    for char in value:
        if char == "\n" and allow_newline:
            continue
        if ord(char) < 32 or ord(char) in (127, 133, 8232, 8233):
            named = ".".join(str(part) for part in where) or "the document"
            raise errors.GuardenError(
                f"the unit source {path}: {named} carries a control character "
                f"in {value!r}, and a string emitted unescaped would start "
                f"a new line in the unit"
            )


def services(doc: dict[str, Any], path: Path) -> dict[str, dict]:
    """The `services:` table, which is the container set (spec 6.3)."""
    table = doc.get("services")
    if table is None:
        raise errors.GuardenError(f"the unit source {path} has no `services:` mapping")
    if not isinstance(table, dict) or not table:
        raise errors.GuardenError(f"the unit source {path}: `services:` is empty or not a mapping")
    out: dict[str, dict] = {}
    for name, body in table.items():
        if not isinstance(name, str) or not SERVICE_NAME_RE.fullmatch(name):
            raise errors.GuardenError(
                f"the unit source {path}: the service name {name!r} is not one "
                f"alphanumerically-led word, and a name systemd would expand "
                f"as a variable would shift the generated unit's words"
            )
        if body is None:
            body = {}
        if not isinstance(body, dict):
            raise errors.GuardenError(
                f"the unit source {path}: the service {name!r} is not a mapping"
            )
        out[name] = body
    return out


def refuse_document(doc: dict[str, Any], path: Path, pod_name: str) -> None:
    """The document-level tables this host has no such thing for (spec 7.1).

    Checked on the repository's own declaration and before the converter is
    driven, so the diagnostic is guarden's and the exit is `2` (spec 1.2).

    A document-level `networks:` table is accepted when its only key is the
    pod's name and it states no options. Every other name is refused
    by name, with the pod named in the diagnostic.

    An `include:` pulls services from files this declaration does not state,
    so the refusals above would be asked of a document the converter then
    merges away; a file- or environment-backed `secrets:` entry and any
    `configs:` entry name a host file, which is a bind by another spelling.
    """
    if "include" in doc:
        raise errors.GuardenError(
            f"the unit source {path}: the document asks for include: "
            f"{_shown(doc['include'])}, and a guarden service does not get it: the "
            f"unit source is one file, read whole, and what it merges in is what "
            f"comes through"
        )
    for table_name in ("secrets", "configs"):
        table = doc.get(table_name)
        if table is None:
            continue
        if not isinstance(table, dict):
            raise errors.GuardenError(
                f"the unit source {path}: the top-level `{table_name}:` is not a mapping"
            )
        for entry_name, entry in table.items():
            if table_name == "configs":
                raise errors.GuardenError(
                    f"the unit source {path}: the top-level `configs:` entry "
                    f"{entry_name!r} asks for {_shown(entry)}, and a guarden service "
                    f"does not get it: a config file is a host path, and the only "
                    f"host paths a unit may name are a declared volume, "
                    f"/etc/guarden, and [mounts] allow"
                )
            if isinstance(entry, dict) and ("file" in entry or "environment" in entry):
                backing = "file" if "file" in entry else "environment"
                raise errors.GuardenError(
                    f"the unit source {path}: the top-level `secrets:` entry "
                    f"{entry_name!r} is backed by {backing}: {_shown(entry[backing])}, "
                    f"and a guarden service does not get it: a secret the manifest "
                    f"backs with a host file or a host variable is a second "
                    f"credential channel beside the schema's"
                )
    networks = doc.get("networks")
    if networks is None:
        return
    if not isinstance(networks, dict):
        raise errors.GuardenError(
            f"the unit source {path}: the top-level `networks:` is not a mapping, "
            f"and the only namespace a name here can resolve to is the app's pod "
            f"{pod_name!r}"
        )
    for name, config in networks.items():
        if name != pod_name:
            raise errors.GuardenError(
                f"the unit source {path}: the top-level `networks:` names {name!r}, "
                f"and the only network a name here can resolve to is the app's pod "
                f"{pod_name!r}"
            )
        if config:
            keys = ", ".join(sorted(config))
            raise errors.GuardenError(
                f"the unit source {path}: the top-level `networks:` entry for "
                f"{name!r} carries options {keys!r}, and each describes a network "
                f"that does not exist on a guarden host: the only namespace a name "
                f"here can resolve to is the app's pod {pod_name!r}"
            )


def refuse(body: dict[str, Any], container: str, path: Path, pod_name: str) -> None:
    """The refusal list, checked on the repository's own declaration.

    One diagnostic, one line, naming the container and the key: the two facts
    somebody needs to fix it, and nothing else.
    """
    for key, wanted in REFUSED_COMPOSE_KEYS.items():
        if key not in body:
            continue
        if key in ("group_add", "annotations") and _is_edge_module_path(path):
            continue
        value = body[key]
        if key == "privileged" and not value:
            continue
        if key == "pid" and not str(value).strip():
            continue
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} asks for {key}: "
            f"{_shown(value)}, and a guarden service does not get {key} ({wanted}); "
            f"the isolation boundary is the service's own uid and the 0700 on its tree"
        )
    for key, why in REFUSED_COMPOSE_HOST.items():
        if key in body:
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} asks for {key}: "
                f"{_shown(body[key])}, and {why}"
            )
    _refuse_caps(body, container, path)
    _check_networks(body, container, path, pod_name)
    _refuse_templated_ports(body, container, path)
    _refuse_paths_outside_tree(body, container, path)


def _refuse_caps(body: dict[str, Any], container: str, path: Path) -> None:
    """A resource cap or weight on a Compose service, refused by name (spec 4).

    **Both spellings, because they are one statement.** Compose writes a cap as
    `mem_limit:` or as `deploy.resources.limits.memory:`, and a rule that held
    only the short one would be the one-rule-two-spellings failure the `zram:`
    refusal exists to avoid. The path is named rather than the whole `deploy:`
    table, because `deploy.replicas` and `deploy.restart_policy` are not caps.
    """
    for key, why in REFUSED_COMPOSE_CAPS.items():
        if key in body:
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} asks for "
                f"{key}: {_shown(body[key])}, and {why}"
            )
    deploy = body.get("deploy")
    resources = deploy.get("resources") if isinstance(deploy, dict) else None
    if not isinstance(resources, dict):
        return
    for section in ("limits", "reservations"):
        table = resources.get(section)
        if not isinstance(table, dict) or not table:
            continue
        named = ", ".join(
            f"deploy.resources.{section}.{key}" for key in sorted(table)
        )
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} asks for "
            f"{named}: {_shown(table)}, and {CAP_OWNER}"
        )


def _check_networks(
    body: dict[str, Any], container: str, path: Path, pod_name: str
) -> None:
    """A `networks:` list on a Compose service, checked against the pod name.

    The consumer half of the membership claim: a service may be on only the
    app's own pod, and the implicit default network (no `networks:` key) is
    that pod. Every other name is refused by name, with the pod named in the
    diagnostic. Refused on the repository's own declaration, so the
    exit is `2` rather than the converter's `1` for what is rejected input
    (spec 1.2).
    """
    networks = body.get("networks")
    if networks is None:
        return
    if isinstance(networks, list):
        if not networks:
            return
        if len(networks) > 1:
            names = ", ".join(repr(name) for name in networks)
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} is on "
                f"{len(networks)} networks ({names}), and a pod is one namespace: "
                f"the app's pod is {pod_name!r}"
            )
        name = networks[0]
        if not isinstance(name, str):
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} has a `networks:` "
                f"entry that is not a string"
            )
        if name != pod_name:
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} asks for the "
                f"network {name!r}, and the only network a name here can resolve to "
                f"is the app's pod {pod_name!r}"
            )
        return
    if isinstance(networks, dict):
        if not networks:
            return
        if len(networks) > 1:
            names = ", ".join(repr(name) for name in networks)
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} is on "
                f"{len(networks)} networks ({names}), and a pod is one namespace: "
                f"the app's pod is {pod_name!r}"
            )
        name, config = next(iter(networks.items()))
        if name != pod_name:
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} asks for the "
                f"network {name!r}, and the only network a name here can resolve to "
                f"is the app's pod {pod_name!r}"
            )
        if config:
            keys = ", ".join(sorted(config))
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} asks for the "
                f"network {name!r} with options {keys!r}, and each describes a "
                f"network that does not exist on a guarden host: the only namespace "
                f"a name here can resolve to is the app's pod {pod_name!r}"
            )
        return
    raise errors.GuardenError(
        f"the unit source {path}: the service {container!r} has a `networks:` that "
        f"is not a list or a mapping"
    )


def _refuse_templated_ports(body: dict[str, Any], container: str, path: Path) -> None:
    """A `ports:` entry carrying a `$`, in either interpolation form, refused
    before the converter sees it.

    The converter parses the host-IP field before any substitution, so
    `127.0.0.1:${PORT:-19069}:8069` dies in *its* parser with "invalid IP address
    syntax" — a message about an IP address that is written correctly — and the
    reader is sent to the wrong line. The bare form is the same rule and was not
    covered: `127.0.0.1:$PORT:8069` reached the converter and died in it with
    "error parsing `$PORT` as an integer: invalid digit found in string"
    (measured, t431). So the rule is one line and holds for the whole dollar: a
    port entry carries no `$`, neither `${NAME}` nor `$NAME` nor the `$$` escape
    that becomes a literal one, because every one of them lands in a field that
    has to be a number. Guarden answers instead, naming the construct, and it
    does so before the converter runs: a guarden host allocates the loopback
    publication itself from the manifest's ingress, so a repository's published
    port is not the thing that decides where a service is reached.
    """
    entries = body.get("ports") or []
    if not isinstance(entries, list):
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} has a `ports:` that is not a list"
        )
    for entry in entries:
        if isinstance(entry, dict):
            shown = ", ".join(f"{key}={value}" for key, value in entry.items())
        else:
            shown = str(entry)
        if "$" in shown:
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} has a ports entry "
                f"{shown!r} carrying a $: no field of a ports entry may be templated — "
                f"not ${{NAME}}, not $NAME, and not the $$ escape that becomes a "
                f"literal one — because guarden allocates the loopback publication "
                f"from the manifest's ingress"
            )


def _leaves_tree(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return True
    parsed = PurePosixPath(value)
    return (
        parsed.is_absolute()
        or ".." in parsed.parts
        or value.startswith("~")
        or "$" in value
        or SCHEME_PREFIX.match(value) is not None
    )


def _refuse_paths_outside_tree(body: dict[str, Any], container: str, path: Path) -> None:
    """An `env_file:` or a `build:` context naming a file outside this tree.

    The converter is driven over the repository's own declaration, so a path
    it resolves is resolved by an unprivileged program against the host
    filesystem: an absolute or climbing `env_file:` is read and inlined, and
    a build context outside the tree is a recipe the host builds from
    somewhere the repository does not ship. A path inside the tree is the
    repository's own file, already trusted as code is.
    """
    env_file = body.get("env_file")
    if env_file is not None:
        entries = env_file if isinstance(env_file, list) else [env_file]
        for entry in entries:
            named = entry.get("path") if isinstance(entry, dict) else entry
            if _leaves_tree(named):
                raise errors.GuardenError(
                    f"the unit source {path}: the service {container!r} asks for "
                    f"env_file: {_shown(named)}, and it leaves the tree: an env_file "
                    f"is a file the converter reads, so it must be one the "
                    f"repository ships"
                )
    build = body.get("build")
    if build is None:
        return
    if isinstance(build, str):
        contexts: list[tuple[str, Any]] = [("context", build)]
    elif isinstance(build, dict):
        contexts = [
            ("context", build.get("context", ".")),
            ("dockerfile", build.get("dockerfile", "Dockerfile")),
        ]
        extra = build.get("additional_contexts")
        if isinstance(extra, dict):
            contexts += [(f"additional_contexts.{name}", target) for name, target in extra.items()]
        elif isinstance(extra, list):
            for entry in extra:
                if not isinstance(entry, str) or "=" not in entry:
                    raise errors.GuardenError(
                        f"the unit source {path}: the service {container!r} asks for build "
                        f"additional_contexts: {entry!r}, and it is not a name=value entry"
                    )
                name, target = entry.split("=", 1)
                contexts.append((f"additional_contexts.{name}", target))
        elif extra is not None:
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} asks for build "
                f"additional_contexts: {extra!r}, and it is neither a mapping nor a "
                f"list of name=value entries"
            )
    else:
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} has a `build:` that "
            f"is neither a path nor a mapping: {build!r}"
        )
    for where, named in contexts:
        if _leaves_tree(named):
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} asks for build "
                f"{where}: {_shown(named)}, and it leaves the tree: a build context "
                f"is inside the service's tree, and the manifest's `build:` entries "
                f"state the recipe guarden builds"
            )


def check_siblings(
    declared: dict[str, dict], path: Path, known: set[str] | None = None
) -> None:
    """A container of this source named as a host, and not declared as one.

    **Decision, ticket 316: a name inside one unit source resolves** (spec 7.3) — but only
    when the manifest says which container it is and what
    port that container serves, because the port is what guarden has to
    translate.

    **Why the port is the publication and not the container's port.** The host
    binds each container's allocated **publication** (§7.4) and forwards the
    container's port to it, so from inside another container of the same
    service the address that answers is the publication — never the container
    port a value dials. A name map that translated a name to an address *and*
    the right port is what makes this work, and it is the mechanism an edge
    already uses with one field added: `AddHost=<name>:<alias>` for the
    address, and the publication for the port.

    So the name resolves and the **port** is what the repository must read
    rather than write: the renderer writes `<NAME>_HOST` and `<NAME>_PORT` into
    the environment file, and the repository's own entrypoint composes its URL
    from them. A value that hard-codes the container's port dials a port
    nothing binds, and that is a fact about the repository, visible in the
    repository's own source.

    `known` is the set of container names the manifest declared under
    `siblings:`. A name in it resolves; a name outside it is a container whose
    port guarden was never told, so no publication is bound for it and the
    name would still be dead.

    **The repository's own host entry is refused**, because the key is the
    renderer's (spec 6.3): the renderer writes the sibling names itself, and a
    repository writing one would have it dropped — so the repository would
    believe in an address guarden does not carry.
    """
    resolved = set(known or ())
    for container in sorted(declared):
        for where, text, bare in _host_values(declared[container]):
            if _dials(text, container, bare):
                raise errors.GuardenError(
                    f"the unit source {path}: the service {container!r} names itself as a "
                    f"host in {where} ({text!r}), and a container dialling itself is a "
                    f"copy-paste: there is nothing to translate, because it is the one "
                    f"being addressed"
                )
            for sibling in sorted(declared):
                if sibling == container:
                    continue
                if not _dials(text, sibling, bare):
                    continue
                if where.startswith("extra_hosts"):
                    raise errors.GuardenError(
                        f"the unit source {path}: the service {container!r} writes {where} "
                        f"({text!r}), and the host entries are the renderer's: it writes "
                        f"AddHost= for the containers this manifest declares under "
                        f"`siblings:` and for the declared edges (spec 6.3, 7.3), so an "
                        f"entry written here is dropped and the name in it resolves to "
                        f"nothing"
                    )
                if sibling in resolved:
                    continue
                raise errors.GuardenError(
                    f"the unit source {path}: the service {container!r} names the "
                    f"container {sibling!r} as a host in {where} ({text!r}), and a "
                    f"container of this unit source is reached on its publication, "
                    f"which guarden cannot allocate without the port it serves: "
                    f"declare {sibling!r} under `siblings:` in the manifest with the "
                    f"port it serves, and the renderer writes the host entry and the "
                    f"publication to dial it on (spec 7.3, 7.4)"
                )


def _host_values(body: dict[str, Any]) -> list[tuple[str, str, bool]]:
    """Every value in which this service could name a host, as
    `(where, text, bare)`.

    `where` is what the diagnostic names — the key the value was written under —
    and `bare` is whether a text that *is* a sibling's name, with no port and no
    scheme, counts as a reference. It does for an environment value
    (`BITCOIN_HOST=bitcoind` is the shape a stack writes) and for an
    `extra_hosts` name, which is a hosts-file name by construction. It does not
    for a command argument, where an argument equal to a sibling's name
    (`command: [ "node", "worker.js" ]`) is this container's own program rather
    than something to dial.
    """
    out: list[tuple[str, str, bool]] = []
    environment = body.get("environment")
    if isinstance(environment, dict):
        for key, value in environment.items():
            out.append((f"environment {key}", _text_of(value), True))
    elif isinstance(environment, list):
        for entry in environment:
            if not isinstance(entry, str):
                continue
            key, separator, value = entry.partition("=")
            if separator:
                out.append((f"environment {key}", value, True))
    for key in ("command", "entrypoint"):
        for item in _arguments(body.get(key)):
            out.append((key, item, False))
    healthcheck = body.get("healthcheck")
    if isinstance(healthcheck, dict):
        for item in _arguments(healthcheck.get("test")):
            out.append(("healthcheck", item, False))
    extra = body.get("extra_hosts")
    if isinstance(extra, dict):
        for name in extra:
            out.append(("extra_hosts", _text_of(name), True))
    elif isinstance(extra, list):
        for entry in extra:
            out.append(("extra_hosts", _text_of(entry), True))
    return out


def _arguments(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [_text_of(item) for item in value]
    return []


def _text_of(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _dials(text: str, name: str, bare: bool) -> bool:
    """Whether `text` asks for `name` as a host.

    Three shapes and no substring search, because a check that fires on its own
    shadow refuses a file that never named anything: `<name>:<port>` anywhere a
    name may stand (the boundary excludes a longer name — `my-api:8080`,
    `notapi:8080`, `api.example.com:443` are other hosts), `<scheme>://<name>`
    up to the next delimiter of a hostname, and, where `bare` says so, the whole
    value being the name.
    """
    escaped = re.escape(name)
    if re.search(rf"(?<![\w.-]){escaped}:\d+", text):
        return True
    if re.search(rf"//{escaped}(?=[:/?#\s\"']|$)", text):
        return True
    return bare and text.strip() == name


def mounts(body: dict[str, Any], container: str, path: Path) -> list[Mount]:
    """`volumes:` entries, in either spelling.

    An entry with no source is refused rather than treated as anonymous: an
    anonymous volume lands in the service's rootless image store, where nothing
    snapshots it, nothing lists it, and removing the service discards it.
    """
    entries = body.get("volumes") or []
    if not isinstance(entries, list):
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} has a `volumes:` that is "
            f"not a list"
        )
    out: list[Mount] = []
    for entry in entries:
        if isinstance(entry, str):
            out.append(_short_mount(entry, container, path))
        elif isinstance(entry, dict):
            out.append(_long_mount(entry, container, path))
        else:
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} has a `volumes:` entry "
                f"that is neither a string nor a mapping: {entry!r}"
            )
    return out


def _short_mount(entry: str, container: str, path: Path) -> Mount:
    parts = entry.split(":")
    if len(parts) == 1:
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} mounts {entry!r} with no "
            f"source, which is an anonymous volume in the service's image store; declare it "
            f"under `state:` or `bulk:` and name it"
        )
    if len(parts) == 2:
        source, target, mode = parts[0], parts[1], ""
    else:
        source, target, mode = parts[0], parts[1], parts[2]
    if not source or not target:
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} mounts {entry!r}, which has "
            f"an empty source or an empty target"
        )
    return _mount(source, target, mode, container, path)


def _long_mount(entry: dict, container: str, path: Path) -> Mount:
    unknown = sorted(set(entry) - {"type", "source", "target", "read_only", "bind", "volume"})
    if unknown:
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} has a `volumes:` entry with "
            f"an unknown key {unknown[0]!r}"
        )
    target = entry.get("target")
    if not isinstance(target, str) or not target:
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} has a `volumes:` entry with "
            f"no target"
        )
    kind = entry.get("type") or ("bind" if "source" in entry else "volume")
    if kind == "tmpfs":
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} mounts a tmpfs at {target}; "
            f"a volume is declared in the manifest or it is not a volume"
        )
    if kind not in ("bind", "volume"):
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} mounts {target} with "
            f"type: {kind!r}, which is neither 'bind' nor 'volume'"
        )
    source = entry.get("source") or entry.get("volume")
    if not isinstance(source, str) or not source:
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} mounts {target} with no "
            f"source, which is an anonymous volume in the service's image store; declare it "
            f"under `state:` or `bulk:` and name it"
        )
    mode = "ro" if entry.get("read_only") else ""
    return _mount(source, target, mode, container, path)


def _mount(source: str, target: str, mode: str, container: str, path: Path) -> Mount:
    kind = "bind" if source.startswith(("/", "./", "../", "~")) else "volume"
    if kind == "bind" and not source.startswith("/"):
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} mounts {source!r} at "
            f"{target}, and a relative host path is not bindable by a guarden service; "
            f"use a named volume, an absolute path under the service's own volumes, or one "
            f"the admin allowed in [mounts] allow"
        )
    bad_option = mount_option_refusal(mode.split(","))
    if bad_option is not None:
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} mounts {source!r} at "
            f"{target}, and the mount option {bad_option!r} is not one a guarden "
            f"service gets (ro, rw, z, Z, noexec, nosuid, nodev)"
        )
    for named in (source, target, mode):
        if "%" in named or "$" in named:
            raise errors.GuardenError(
                f"the unit source {path}: the service {container!r} mounts {source!r} "
                f"at {target!r}, and {named!r} carries a systemd specifier or a "
                f"variable: a mount source, target and options are checked as "
                f"written, and what systemd expands them to is a host path this "
                f"check never saw"
            )
    if ".." in PurePosixPath(source).parts:
        raise errors.GuardenError(
            f"the unit source {path}: the service {container!r} mounts {source!r} at "
            f"{target}, and a mount source with a `..` component is refused rather "
            f"than resolved: name the declared volume, a path under it, or one the "
            f"admin allowed in [mounts] allow"
        )
    if kind == "bind":
        source = posixpath.normpath(source)
    return Mount(kind=kind, source=source, target=target, mode=mode)


def _shown(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return str(value)


def convert(path: Path) -> list[Translation]:
    """Drive the pinned `podlet` and read back what it wrote.

    **The converter's output is untrusted input.** It is returned as a list of
    files rather than as finished units precisely so that every field the design
    has an opinion about is still to be overwritten by the caller.

    The call is `podlet --file <dir> compose <file>`, the pinned release's
    translation entry point, and it runs as the unprivileged renderer, which is
    what this is about: who runs the converter, not whether the renderer
    writes the unit itself. A temporary directory is the converter's scratch
    space and is removed as soon as the files are read; nothing rendered is left
    outside `--out`.

    **A host with no converter says so in one line.** The pin ships filled in, so
    this is the state of a host that has not run `soil packages --apply` yet rather
    than a state no host could leave — and it is a fact about the host rather than
    about the repository's document, so exit `1`: not a traceback and not a `2` that
    would read as "your manifest is wrong" (spec 1.2). The message names the
    artefact, the path, and the phase that installs it, because those are the three
    facts somebody needs and none of them is a stack frame.
    """
    if not _converter_installed():
        raise errors.GuardenError(
            f"the pinned podlet is not installed at {PODLET}, so {path} cannot be "
            f"translated; it is fetched, digest-verified and unpacked by "
            f"`soil packages --apply` from the release, url and SHA256 in {PODLET_RECORD}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    with tempfile.TemporaryDirectory(prefix="loom-podlet.") as scratch:
        argv = [str(PODLET)]
        for token in PODLET_ARGV:
            argv.append(scratch if token == "{outdir}" else token)
        argv.append(str(path))
        try:
            result = subprocess.run(  # noqa: S603 - an argv, never a shell
                argv,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as failure:
            raise errors.GuardenError(
                f"the pinned podlet at {PODLET} could not be run: "
                f"{getattr(failure, 'strerror', failure)}; it is not an executable "
                f"program, so `soil packages --apply` did not install the pinned "
                f"release ({PODLET_RECORD} is what it installs from)",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
        if result.returncode != 0:
            detail = _detail(result.stderr or result.stdout)
            raise errors.GuardenError(
                f"podlet exited {result.returncode} translating {path}"
                + (f": {detail}" if detail else ""),
                errors.HOST_NOT_AS_ASSUMED,
            )
        produced = sorted(Path(scratch).glob("*.container"))
        translations = [
            Translation(container=unit.stem, text=unit.read_text(encoding="utf-8"))
            for unit in produced
        ]
    if not translations:
        raise errors.GuardenError(
            f"podlet produced no container unit from {path}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return translations


def _converter_installed() -> bool:
    """Whether the pinned artefact is where `soil packages` put it.

    Existence and the executable bit, and deliberately not the digest: re-verifying
    the pin on every render would make the renderer depend on `curl`'s network
    path and on root reading a root-owned record it is not going to re-fetch. The
    digest is the installer's claim and `soil packages --check` is the verb that
    asks about it.
    """
    return PODLET.is_file() and os.access(PODLET, os.X_OK)


def _detail(text: str) -> str:
    """One diagnostic line out of podlet's.

    podlet is a `color_eyre` program: it prints a numbered cause chain with ANSI
    colour, a source location and a suggestion, which is four lines and a control
    character or two. A guarden diagnostic is one line prefixed `error:` and names
    the thing it is about, so the chain is collapsed and the escapes dropped —
    the causes are all in there and the reader wanted the first one.
    """
    stripped = ANSI.sub("", text)
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    causes = [line for line in lines if not line.startswith(("Location:", "Backtrace"))]
    return errors.oneline(" ".join(causes))
