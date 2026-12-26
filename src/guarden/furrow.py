"""furrow — the build queue and the deploy order.

spec 6.6. Unprivileged, and the only program that calls weedr on a schedule.
The order is the point: ensure, render, build, gate, stop, install,
start, with the build and the gate both landing before the stop so a failed
either leaves the running container running. It never touches podman.

A request is a service, a ref and a sha and never a path. A lane claimed in the
queue directory bounds BUILDS; `deploy-<service>`, held from the first step to
the last, bounds DEPLOYS. They are different hazards with different mechanisms
and `build.lanes` is the first and never the second.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import sys
import time
from pathlib import Path

from guarden import (
    apps,
    cli,
    compose,
    conf,
    errors,
    hostfence,
    names,
    paths,
    projects,
    registry,
    sudoers,
    tool,
)
from guarden import config as config_mod
from guarden import manifest as manifest_mod

QUEUE = paths.LIB / "queue"
WEEDR = paths.BIN / "weedr"
LOOM = paths.BIN / "loom"

REQUEST_MODE = 0o640
POKE_SHA = re.compile(r"[0-9a-f]{7,64}")
REPORTED = ("service", "ref", "sha", "state", "lane", "weight", "queued_at")

QUEUED = "queued"
BUILDING = "building"
DEPLOYING = "deploying"
FAILED = "failed"
RUNNING = (BUILDING, DEPLOYING)
POLL = 0.2

GROUPS = (
    ("deploy", "queue a deploy: ensure, render, build, gate, stop, install, start", None),
    ("preview", "drop a preview instance", (("drop", "remove one instance of a preview"),)),
    ("queue", "what is waiting", (("list", "the waiting requests, in order"),
                                  ("show", "one service's requests and their last failure"))),
    ("status", "lanes, in flight, deployed and queued", None),
)

EPILOG = """\
`--from` is `poke <project>@<sha>` and never a folder: the mutator resolves that
pair to /var/lib/guarden/staging/<project>/<sha> itself, so a caller chooses no
location, and it is required.

Only builds take a lane. A deploy that pulls a prebuilt image waits for no lane
and still holds `deploy-<service>`, and `--now` moves one request to the front
without moving anybody else.
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="furrow",
        description="The deploy queue.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    top = cli.add_groups(parser, "group", GROUPS)

    deploy = top["deploy"]["parser"]
    cli.add_name(deploy, "the service, or one instance with /<ref>")
    deploy.add_argument(
        "--from",
        dest="from_values",
        nargs="+",
        metavar="POKE",
        help="`poke <project>@<sha>`, never a path",
    )
    deploy.add_argument("--sha", metavar="SHA", help="what is being deployed")
    deploy.add_argument(
        "--now", action="store_true", help="skip queue position for this request only"
    )

    drop = top["preview"]["verbs"]["drop"]
    drop.add_argument("name", metavar="NAME", help="the preview service")
    drop.add_argument("--project", metavar="PROJECT",
                      help="every instance of the ref this project has on NAME's track, and "
                           "exit 0 when it has none; what `hose drop` asks")
    drop.add_argument("ref", metavar="REF", help="the ref, taken raw")

    cli.add_json(top["queue"]["verbs"]["list"])
    top["queue"]["verbs"]["show"].add_argument(
        "service", metavar="SERVICE", help="the service to report on"
    )

    cli.add_json(top["status"]["parser"])
    return parser


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _lanes() -> int:
    """`build.lanes`, read at every claim so lowering it lands between builds."""
    lanes = config_mod.load().lanes
    if lanes < 1:
        raise errors.GuardenError(
            f"[build] lanes is {lanes} in {paths.GUARDEN_TOML}; a lane is one concurrent "
            f"build and the table carries no value below one",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return lanes


def _root(*words: str) -> list[str]:
    """The mutator, through the guarden sudoers rule and by nothing else.

    `sudo -n` and never `sudo`: a program that could prompt is a program that
    could leave a CI run waiting on a human. Every verb is granted whole, so the
    rule cannot narrow an argument and this must not try to (spec 6.6).
    """
    if os.geteuid() == 0:
        return [_installed(WEEDR, "soil install --apply", "the mutator"), *words]
    return ["sudo", "-n", str(WEEDR), *words]


def _installed(program: Path, phase: str, role: str) -> str:
    """A guarden program this one runs, or one line naming the phase.

    A box where `soil install --apply` has never run has no mutator for the
    deploy to reach and no renderer for it to call, and a raw errno out of a
    subprocess is a stack frame rather than the two facts somebody needs.
    """
    if not program.is_file():
        raise errors.GuardenError(
            f"{role} is not installed at {program}, and this deploy cannot reach it; "
            f"`{phase}` installs it",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return str(program)




def _require_queue() -> None:
    if not QUEUE.is_dir():
        raise errors.GuardenError(
            f"{QUEUE} does not exist; `soil storage` creates it 0770 root:guarden and "
            f"guarden does not create it, because a directory guarden created it would own",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _path(name: str) -> Path:
    return QUEUE / f"{name}.json"


def _read(name: str) -> dict:
    try:
        entry = json.loads(_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise errors.GuardenError(
            f"{_path(name)} is not a request {QUEUE} wrote: {exc}", errors.HOST_NOT_AS_ASSUMED
        ) from exc
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
        raise errors.GuardenError(
            f"{_path(name)} is not a request {QUEUE} wrote", errors.HOST_NOT_AS_ASSUMED
        )
    return entry


def _write(entry: dict) -> None:
    conf.write_file(
        _path(str(entry["name"])), json.dumps(entry, sort_keys=True) + "\n", REQUEST_MODE
    )


def _entries() -> list[dict]:
    _require_queue()
    return [_read(path.stem) for path in sorted(QUEUE.glob("*.json"))]


def _reclaim(entries: list[dict]) -> list[dict]:
    """Every claim whose process is gone is queued again, and written down.

    The flock is released by the kernel when a process dies, so a dead drainer
    holds no lock; only the file's claim survives, and a lane held by a claim
    with nobody behind it is a lane nothing will ever free.
    """
    for entry in entries:
        if entry.get("state") in RUNNING and not _alive(entry.get("pid")):
            entry["state"] = QUEUED
            entry["lane"] = None
            entry["pid"] = None
            _write(entry)
    return entries


def _alive(pid: object) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _ordered(entries: list[dict]) -> list[dict]:
    """`--now` first, then the track's weight, then arrival.

    A `--now` request is lifted to the front and everybody else keeps the order
    they arrived in, which is the whole of "skips queue position for this
    request and changes nobody else's".
    """
    return sorted(
        entries,
        key=lambda entry: (
            0 if entry.get("now") else 1,
            -int(entry.get("weight") or 0),
            str(entry.get("queued_at") or ""),
            int(entry.get("order") or 0),
            str(entry.get("name") or ""),
        ),
    )


def _waiting(entries: list[dict]) -> list[dict]:
    return _ordered([entry for entry in entries if entry.get("state") == QUEUED])


def _builders(entries: list[dict]) -> list[dict]:
    return [entry for entry in entries if entry.get("state") == BUILDING]


def _in_flight(entries: list[dict]) -> int:
    return sum(1 for entry in entries if entry.get("state") in RUNNING)


def _claim() -> dict | None:
    """Take the next request the lanes allow. The queue lock covers it, alone.

    A request that needs a build waits for a free lane; one that pulls a
    prebuilt image never does, because it competes for no resource with anything
    and putting it behind a lane would make the box feel broken for no reason.
    The claim and the lane are one act because both are the state of
    the queue directory and nothing else takes this lock.
    """
    with conf.lock("queue"):
        entries = _reclaim(_entries())
        lanes = _lanes()
        builders = _builders(entries)
        for entry in _waiting(entries):
            if not entry.get("build"):
                entry["state"] = DEPLOYING
                entry["lane"] = None
                entry["pid"] = os.getpid()
                _write(entry)
                return entry
            if len(builders) >= lanes:
                continue
            taken = {row.get("lane") for row in builders}
            entry["state"] = BUILDING
            entry["lane"] = next(
                (number for number in range(1, lanes + 1) if number not in taken), None
            )
            entry["pid"] = os.getpid()
            _write(entry)
            return entry
    return None


def _retire(entry: dict) -> None:
    """A finished request leaves no file, unless it failed and must be read.

    A request file left behind after a success is a file on the directory
    `guarden-queue.path` watches, re-triggering the drain for ever; a failed one
    is kept, because `furrow queue list` reports its message and a failure that
    leaves nothing behind is a failure nobody hears about.
    """
    name = str(entry["name"])
    with conf.lock("queue"):
        if entry.get("outcome") == 0:
            _path(name).unlink(missing_ok=True)
            return
        entry["state"] = FAILED
        entry["lane"] = None
        entry["pid"] = None
        entry["finished_at"] = _now()
        _write(entry)


def _reported(entry: dict) -> dict:
    return {field: entry.get(field) for field in REPORTED}


def _request_name(resolved: names.Resolved, sha: str) -> str:
    """The file one request is, so N identical requests are one build.

    The ref is the escaped form — the one rule for every place a ref becomes
    part of a path, a key or a filename — because a raw ref may carry a `/` and
    a queue file named after one is a path that does not exist.
    """
    if resolved.escaped_ref:
        return f"{resolved.name}-{resolved.escaped_ref}@{sha}"
    return f"{resolved.name}@{sha}"




def _poke(values: list[str] | None, sha_argument: str | None, known: bool, name: str
          ) -> tuple[str, str]:
    """`--from poke <project>@<sha>`, and nothing that could be a path.

    Two refusals, and they are different codes because they are different
    facts (spec 1.2): no `--from` and no registry entry is the host not being in
    the state the request assumed — exit `1`, naming the service — while no
    `--from` on a service that does exist is rejected input, exit `2`.
    """
    if not values:
        if not known:
            raise errors.GuardenError(
                f"{name} has no registry entry and no `--from` was given, so there is "
                f"nothing to deploy and nothing to redeploy; `--from poke <project>@<sha>` "
                f"names the commit to install",
                errors.HOST_NOT_AS_ASSUMED,
            )
        raise errors.GuardenError(
            "`--from` is required on a redeploy too: a deploy renders a staged tree, and "
            "the service's own home is 0700 to the service user, so guarden reads no tree "
            "of its own choosing; the form is `poke <project>@<sha>`",
            errors.REJECTED_INPUT,
        )
    if len(values) != 2 or values[0] != "poke":
        raise errors.GuardenError(
            "`--from` takes `poke <project>@<sha>` and never a path, and "
            + " ".join(repr(value) for value in values)
            + " is not that",
            errors.REJECTED_INPUT,
        )
    project, at, sha = values[1].partition("@")
    if not project or not at or not POKE_SHA.fullmatch(sha):
        raise errors.GuardenError(
            f"`--from poke` takes <project>@<sha> with a hexadecimal sha, and "
            f"{values[1]!r} is not that; the staging directory is assembled by the system "
            f"from two validated components",
            errors.REJECTED_INPUT,
        )
    if not names.NAME_RE.match(project):
        raise errors.GuardenError(
            f"`--from poke` takes a project that is a name, and {project!r} is not "
            f"one; the staging directory is assembled by the system from two "
            f"validated components",
            errors.REJECTED_INPUT,
        )
    if sha_argument and sha_argument != sha:
        raise errors.GuardenError(
            f"--sha {sha_argument} and --from poke {values[1]} name two different commits"
        )
    return project, sha


def _wants_build(source: Path, domain: str = "") -> bool:
    """Whether the staged tree asks for an image to be built.

    Read from the repository's own declaration rather than from a render,
    because the answer decides whether the request takes a build lane and that
    is settled at enqueue time, before anything is rendered. A Compose service
    carrying a `build:` key is the second spelling; a quadlet unit has none —
    its build is the manifest's `build:` entry, read above.
    """
    guarden_dir = source / manifest_mod.MANIFEST_REL.parent
    candidates = sorted(guarden_dir.glob("service*.yml")) + sorted(
        guarden_dir.glob("*.service.yml")
    )
    for path in candidates:
        try:
            declared = manifest_mod.read(path, domain=domain)
        except errors.GuardenError:
            continue
        if declared.build:
            return True
    compose_file = source / compose.COMPOSE_REL
    if compose_file.is_file():
        document = compose.document(compose_file)
        return any(
            "build" in body for body in compose.services(document, compose_file).values()
        )
    return False


def _enqueue(args) -> list[dict]:
    config = config_mod.load()
    resolved = names.resolve(args.name, list(config.tracks), allow_default=False)
    if resolved.track.kind == "instance" and not resolved.ref:
        raise errors.GuardenError(
            f"the track {resolved.track.name!r} is kind = \"instance\", so every deploy names "
            f"one instance: {resolved.name}/<ref>",
            errors.REJECTED_INPUT,
        )
    if resolved.ref and resolved.track.kind != "instance":
        raise errors.GuardenError(
            f"the track {resolved.track.name!r} is kind = \"slot\" and holds one service per "
            f"workload, so {resolved.name} takes no /<ref>",
            errors.REJECTED_INPUT,
        )

    known = registry.load(resolved.name) is not None
    project, sha = _poke(args.from_values, args.sha, known, resolved.name)
    _require_granted_project(project)
    source = paths.STAGING / project / sha
    shipped = apps.discover(source, resolved.track.name, config.domain)
    if not shipped:
        raise errors.GuardenError(
            f"the staged tree {source} carries no {manifest_mod.MANIFEST_REL}, so there is "
            f"nothing to deploy; `weedr service ingest` resolves the same pair and would "
            f"say the same",
            errors.HOST_NOT_AS_ASSUMED,
        )

    grouping = shipped[0].grouping if shipped else manifest_mod.GROUPING_DEFAULT
    one_service = len(shipped) > 1 and grouping == manifest_mod.GROUPING_ONE_SERVICE

    if one_service:
        build = any(_wants_build(app.root, config.domain) for app in shipped)
        entries = [
            _write_request(
                resolved, project, sha, 0, build, bool(args.now)
            )
        ]
        return entries

    entries: list[dict] = []
    for position, app in enumerate(_wanted(shipped, resolved, project, config.domain)):
        entry_resolved = _resolved_for(resolved, app, shipped, project, list(config.tracks))
        entries.append(
            _write_request(
                entry_resolved,
                project,
                sha,
                position,
                _wants_build(app.root, config.domain),
                bool(args.now),
            )
        )
    return entries


def _resolved_for(resolved: names.Resolved, app, shipped: list, project: str, tracks: list):
    """The service name one app of the request deploys as.

    **A repository with one app at its root keeps the name it was asked for**,
    because that name is the service's whole identity and nothing about it
    selects an app — every request that was correct before this exists is still
    the same request, which is the regression this change is judged by. A
    repository that ships its apps in subdirectories has one service per app, so
    each app's name is built from the project, the app and the track.
    """
    if len(shipped) == 1 and not shipped[0].name:
        return resolved
    name = apps.sibling(project, app.name, resolved.track.name)
    try:
        return names.resolve(
            f"{name}/{resolved.ref}" if resolved.ref else name, tracks, allow_default=False
        )
    except errors.GuardenError as failure:
        raise errors.GuardenError(
            f"{failure.message}; the app {app.name or '<the repository root>'!r} of "
            f"{project} deploys as {name}, and a service name is at most 31 characters",
            failure.code,
        ) from None


def _wanted(shipped: list, resolved: names.Resolved, project: str, domain: str = "") -> list:
    """The apps one request deploys, providers before consumers.

    **A repository that ships one app at its root answers that app whatever the
    request is called**, which is every repository that is a single service: the
    name is the service's whole identity and nothing about it selects an app
    (spec 5.1). A repository that ships its apps in subdirectories has one
    service per app, so the name selects: `<project>-<app>-<environment>` names
    one app, and the bare `<project>-<environment>` names the project, which is
    all of them.
    """
    if len(shipped) == 1 and not shipped[0].name:
        return list(shipped)
    app = apps.of(resolved.name, project, resolved.track.name)
    if app:
        return [_named(shipped, app, resolved.name)]
    return apps.order(shipped, domain=domain)


def _named(shipped: list, app: str, service: str):
    for item in shipped:
        if item.name == app:
            return item
    raise errors.GuardenError(
        f"the staged tree ships no app called {app!r}, and {service} names it; the apps it "
        f"ships are: {apps.shipped(shipped)}",
        errors.REJECTED_INPUT,
    )


def _write_request(resolved: names.Resolved, project: str, sha: str, position: int,
                   build: bool, now: bool) -> dict:
    """One queue file per app, written under the `queue` lock."""
    name = _request_name(resolved, sha)
    with conf.lock("queue"):
        _require_queue()
        entry = _read(name) if _path(name).is_file() else {
            "name": name,
            "service": resolved.name,
            "ref": resolved.ref,
            "escaped_ref": resolved.escaped_ref,
            "queued_at": _now(),
        }
        if entry.get("state") in RUNNING and _alive(entry.get("pid")):
            return entry
        entry["sha"] = sha
        entry["project"] = project
        entry["weight"] = resolved.track.weight
        entry["order"] = position
        entry["now"] = now
        entry["build"] = build
        entry["state"] = QUEUED
        entry["lane"] = None
        entry["pid"] = None
        entry["error"] = None
        _write(entry)
    return entry




def _step(name: str, detail: str) -> None:
    sys.stdout.write(f"{name:<7} {detail}\n")


def _weedr(verb: str, target: str, doing: str, *extra: str) -> int:
    """One mutator verb, and the exit code it answered with.

    The return code is returned rather than thrown away because `gate` is the
    one verb whose non-zero answer is an answer: it is `1` on a blocked gate and
    the deploy branches on the verdict it recorded instead (spec 6.6).
    """
    argv = _root("service", verb, target, *extra)
    result = tool.call(argv)
    detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
    if result.returncode not in (0, 1) or (verb != "gate" and not result.ok):
        raise errors.GuardenError(
            f"{doing}: weedr service {verb} {target} exited {result.returncode}"
            + (f": {detail}" if detail else ""),
            errors.REJECTED_INPUT
            if verb != "gate" and result.returncode == 2
            else errors.HOST_NOT_AS_ASSUMED,
        )
    return result.returncode


def _ingest_argv(entry: dict) -> tuple[str, ...]:
    """The `--from` the mutator resolves to a staging tree, never a path.

    `weedr service ingest` requires `--from`, so a call without it is argparse's
    exit `2` and no service is ever created — the deploy would fail at step zero
    on every box. The pair the poke carried is what it is given, because the
    mutator builds `/var/lib/guarden/staging/<project>/<sha>` from it itself and
    a caller that could name a directory would be the traversal this form
    removed.
    """
    return ("--from", "poke", f"{entry['project']}@{entry['sha']}")


def _preview_drop(args) -> int:
    """`furrow preview drop <name> <ref>`, by the one verb a removal has."""
    target = f"{args.name}/{args.ref}"
    resolved = names.resolve(
        target, list(config_mod.load().tracks), allow_default=False
    )
    if args.project:
        return _project_drop(args.project, resolved)
    with conf.lock(_deploy_lock(resolved)):
        _weedr("remove", target, f"dropping the preview instance {target}")
        _sync_roots()
    sys.stdout.write(f"dropped the instance {args.ref} of {args.name}\n")
    return 0


def _project_drop(project: str, asked: names.Resolved) -> int:
    """The ref's instance of every app of one project, on the track `asked` names.

    The queue is read before the registry: a request that has left the queue by then
    has its instance on record, so a deploy cannot slip between the two answers.
    """
    _require_granted_project(project)
    failed: dict[str, int] = {}
    dropped = False
    while True:
        waiting = any(
            entry.get("project") == project and entry.get("ref") == asked.ref
            and entry.get("state") in (QUEUED, *RUNNING)
            for entry in _entries_fresh()
        )
        services = _services_with_ref(project, asked, failed)
        if not services:
            break
        for service in services:
            try:
                _weedr_drop(names.resolve(
                    f"{service}/{asked.ref}", list(config_mod.load().tracks), allow_default=False
                ))
                dropped = True
            except errors.GuardenError as failure:
                _drop_failed(failed, service, failure)
    _sync_roots()
    if waiting:
        raise errors.GuardenError(
            f"a deploy of {asked.ref} for {project} is still queued or running and would "
            f"create its instance after this drop; run the drop again when it is done",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if not dropped and not failed:
        sys.stdout.write(
            f"{project} has no instance of {asked.ref} on {asked.track.name} to drop\n"
        )
    return max(failed.values(), default=0)


def _services_with_ref(project: str, asked: names.Resolved, failed: dict[str, int]) -> list[str]:
    found = []
    for service in registry.names():
        if service in failed:
            continue
        try:
            record = registry.load(service)
        except errors.GuardenError as failure:
            _drop_failed(failed, service, failure)
            continue
        if record is not None and record.project == project \
                and record.environment == asked.track.name \
                and asked.escaped_ref in record.instances:
            found.append(service)
    return found


def _weedr_drop(resolved: names.Resolved) -> None:
    """A second drop, or the cap that makes room for another preview, may have taken the
    instance since it was listed. The cap does not hold this lock, so the record is
    read after a removal that failed and not before it."""
    target = f"{resolved.name}/{resolved.ref}"
    with conf.lock(_deploy_lock(resolved)):
        try:
            _weedr("remove", target, f"dropping the preview instance {target}")
        except errors.GuardenError:
            record = registry.load(resolved.name)
            if record is not None and resolved.escaped_ref in record.instances:
                raise
            sys.stdout.write(f"the instance {resolved.ref} of {resolved.name} was already gone\n")
            return
    sys.stdout.write(f"dropped the instance {resolved.ref} of {resolved.name}\n")


def _drop_failed(failed: dict[str, int], service: str, failure: errors.GuardenError) -> None:
    failed[service] = failure.code
    sys.stderr.write(failure.report("furrow preview drop") + "\n")


def _images_missing(resolved: names.Resolved, app: str) -> bool:
    """Whether a declared build image is absent from the service's store.

    A previously failed build has already copied the tree and recorded its
    source hash, so a same-sha retry converges and would skip the build while
    the units start an image that was never produced. The store is the fact,
    not the hash.
    """
    home = paths.service_home(resolved.name)
    base = home.joinpath(*app.split("/")) if app else home
    from guarden import service as service_mod

    path = service_mod._manifest_in(base, resolved.track.name)
    if not path.is_file():
        return False
    try:
        document = manifest_mod.read(path)
    except errors.GuardenError:
        return False
    for entry in document.build:
        result = tool.call(
            tool.runuser_as(resolved.name, "podman", "image", "exists", entry.image),
            cwd="/tmp",
        )
        if not result.ok:
            return True
    return False


HOSTS_FENCE_TIMEOUT = 10.0
HOSTS_FENCE_POLL = 0.2


def _expected_hosts_entries() -> list[tuple[str, str]]:
    try:
        data = paths.TUNNEL_HOSTS.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise errors.GuardenError(
            f"{paths.TUNNEL_HOSTS} could not be read: {exc.strerror or exc}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    config = config_mod.load()
    try:
        return hostfence.parse_canonical(data, config.alias)
    except hostfence.HostsError as failure:
        raise errors.GuardenError(
            f"{paths.TUNNEL_HOSTS}: {failure.message}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None


def _await_hosts_fence(entries: list[tuple[str, str]]) -> None:
    deadline = time.monotonic() + HOSTS_FENCE_TIMEOUT
    while True:
        try:
            held = paths.HOSTS.read_bytes()
        except FileNotFoundError:
            held = b""
        except OSError as exc:
            raise errors.GuardenError(
                f"{paths.HOSTS} could not be read while waiting for the hosts fence: "
                f"{exc.strerror or exc}",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
        try:
            matched = hostfence.fence_matches(held, entries)
        except hostfence.HostsError as failure:
            raise errors.GuardenError(
                f"{paths.HOSTS} has a malformed guarden cloudflared fence: {failure.message}",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
        if matched:
            return
        if time.monotonic() >= deadline:
            raise errors.GuardenError(
                f"the host /etc/hosts fence at {paths.HOSTS} did not converge to "
                f"{paths.TUNNEL_HOSTS} within {HOSTS_FENCE_TIMEOUT:.0f}s; the root "
                f"guarden-hosts.path watcher may not be running",
                errors.HOST_NOT_AS_ASSUMED,
            )
        time.sleep(HOSTS_FENCE_POLL)


def _sync_roots() -> None:
    """`roots sync` as the same guarden user, then wait for the root hosts watcher.

    The edge watches its dynamic directory, so this is what makes a new or
    removed router visible without an edge restart. The tunnel's
    `/var/lib/guarden/tunnel/config.yml` ingress file is also written here,
    and a byte change writes the runtime marker the generated user path unit
    watches. That unit triggers the oneshot that restarts
    `cloudflared-production.service` in the tunnel's user manager, as the
    `cloudflared-production` user. The canonical `/var/lib/guarden/tunnel/hosts`
    list is consumed by the root `guarden-hosts.path` watcher; this deploy waits
    a bounded time for the host `/etc/hosts` fence to match it and fails loudly
    rather than reporting a deploy whose private names do not resolve.
    """
    roots = paths.BIN / "roots"
    if not roots.is_file():
        return
    result = tool.call([str(roots), "sync"], cwd="/tmp")
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        raise errors.GuardenError(
            f"roots sync exited {result.returncode}"
            + (f": {detail}" if detail else ""),
            errors.HOST_NOT_AS_ASSUMED,
        )
    _await_hosts_fence(_expected_hosts_entries())


def _render(entry: dict, resolved: names.Resolved, app: str) -> Path:
    """`loom` as `guarden`, into the directory the mutator installs from."""
    source = paths.STAGING / str(entry["project"]) / str(entry["sha"])
    if app:
        source = source.joinpath(*app.split("/"))
    if not paths.LIB.is_dir():
        raise errors.GuardenError(
            f"{paths.LIB} does not exist; `soil install` creates the render directory "
            f"guarden renders into",
            errors.HOST_NOT_AS_ASSUMED,
        )
    out = paths.LIB / "render" / resolved.name
    if resolved.escaped_ref:
        out = out / str(resolved.escaped_ref)
    argv = [_installed(LOOM, "soil install --apply", "the renderer"),
            "render", str(source), "--service", resolved.name, "--out", str(out)]
    if resolved.escaped_ref:
        argv.extend(["--instance", str(resolved.escaped_ref)])
    result = tool.call(argv)
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        raise errors.GuardenError(
            f"rendering {source} for {resolved.name}: loom exited {result.returncode}"
            + (f": {detail}" if detail else ""),
            errors.HOST_NOT_AS_ASSUMED,
        )
    if not out.is_dir():
        raise errors.GuardenError(
            f"loom wrote no units into {out} for {resolved.name}", errors.HOST_NOT_AS_ASSUMED
        )
    return out


def _gate(resolved: names.Resolved) -> tuple[str, str]:
    """`weedr service gate`, then the verdict it recorded.

    The verb answers `1` on a blocked gate because that is what it was asked and
    it changed nothing; the deploy reads the verdict back and branches, so the
    verb that says `1` and the deploy that says `0` are never both spoken about
    the same attempt (spec 6.6).
    """
    result = tool.call(_root("service", "gate", resolved.name))
    if result.returncode not in (0, 1):
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        raise errors.GuardenError(
            f"the credential gate of {resolved.name}: weedr service gate exited "
            f"{result.returncode}" + (f": {detail}" if detail else ""),
            errors.HOST_NOT_AS_ASSUMED,
        )
    record = registry.load(resolved.name)
    verdict = (record.gate if record else None) or {}
    state = str(verdict.get("state") or "")
    if state not in ("ready", "blocked", "not-required"):
        raise errors.GuardenError(
            f"weedr service gate recorded no verdict for {resolved.name}, so the deploy "
            f"cannot tell whether to start it",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return state, str(verdict.get("reason") or "the gate recorded no reason")


def _is_root_call() -> bool:
    """Whether this call is ROOT'S OWN.

    **The two facts the caller cannot forge:** the real uid the process runs
    as, and the uid sudo says ran it (`SUDO_UID`). A call is root's own when
    the real uid is 0 AND sudo did not name another user.

    This is the same shape `weedr._guarden_may` uses, and it is INVERTED on
    purpose: the question is not "is the caller `guarden`?" — the environment
    carries no proof of who called, and `weedr` is `0755 root:root` so any
    account can run a verb with `SUDO_UID` unset — but "is this root's own
    call?", which the uid answers and the environment cannot.

    So an operator's own `furrow deploy` (root, no sudo) is root's own, and a
    call that arrived through the poke's account (`sudo -u guarden`) is not.
    """
    if os.geteuid() != 0:
        return False
    sudo_uid = os.environ.get("SUDO_UID")
    try:
        guarden_uid = pwd.getpwnam(sudoers.GUARDEN_USER).pw_uid
    except KeyError:
        guarden_uid = None
    sudo_uid_int = None
    if sudo_uid is not None:
        try:
            sudo_uid_int = int(sudo_uid)
        except (ValueError, TypeError):
            sudo_uid_int = None
    if sudo_uid_int is not None and guarden_uid is not None and sudo_uid_int == guarden_uid:
        return False
    return True


def _require_granted_project(project: str) -> None:
    """The project named in the request is one the KEY FILE grants.

    **The per-project binding is checked HERE, in the privileged program, and
    not in the sudoers rule.** The rule grants a VERB to the `hose` account
    with `*` for the arguments — because a sudoers command with arguments must
    match them EXACTLY, and the poke's real invocation carries a service name,
    a `--from` and a sha, so a rule naming the bare verb was INERT and no poke
    could deploy anything at all.

    A `*` is safe here because **the binding was never in the rule**. It is in
    the SSH forced command that `weedr project grant` wrote
    (`command="…/hose --project <name>"`), and the key file that carries it is
    `0644` and world-readable — so the privileged program can read the binding
    and check the request against it.

    **And the check applies to a NARROWED caller only.** An operator's own
    `furrow deploy` — root's own call, with no SSH and no key — is not
    narrowed by anything, and the operator may deploy any project they have
    registered. What is narrowed is the call that arrives THROUGH the poke's
    account, because that is the one whose project comes from a key.

    So: a call that is root's own is unrestricted; a call that came through
    the poke's account is held to the key file's binding, and a project no
    key holds is refused with the granted projects named.
    """
    if _is_root_call():
        return
    try:
        granted = projects.key_projects()
    except OSError as exc:  # pragma: no cover - the key file is readable
        raise errors.GuardenError(
            f"the key file could not be read, so the per-project binding could not be "
            f"checked: {exc}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    if project in granted:
        return
    known = ", ".join(sorted(granted)) or "none"
    raise errors.GuardenError(
        f"the project {project!r} is not one any key is granted, and the granted "
        f"projects are {known}; a deploy names a project its key holds",
        errors.REJECTED_INPUT,
    )


def _deploy_lock(resolved: names.Resolved) -> str:
    """`deploy-<service>`, or `deploy-<service>-<escaped-ref>` for one instance.

    One deploy of one service holds this from its first step to its last, so two
    deploys of the same service cannot interleave their unit writes while
    different services proceed in parallel. An instance takes its own because a
    `kind = "instance"` track deploys every instance separately, and one lock
    per service would serialise the whole track's previews behind each other.
    """
    if resolved.escaped_ref:
        return f"deploy-{resolved.name}-{resolved.escaped_ref}"
    return f"deploy-{resolved.name}"


def _deploy(entry: dict) -> int:
    """One deploy, in the spec's order, and the exit code it earned.

    Nothing here takes the `queue` lock: spec 3.5 puts `queue` before
    `deploy-*`, and taking a lower lock inside a higher one is the deadlock the
    order exists to prevent. The claim was taken before this was called and is
    retired by the caller, so a request that fails in here has already stopped
    holding its lane the moment the caller hears about it.
    """
    resolved = names.resolve(
        str(entry["service"]) if not entry.get("ref") else f"{entry['service']}/{entry['ref']}",
        list(config_mod.load().tracks),
        allow_default=False,
    )
    target = (
        resolved.name if not resolved.ref else f"{resolved.name}/{resolved.ref}"
    )
    try:
        with conf.lock(_deploy_lock(resolved)):
            return _sequence(entry, resolved, target)
    except errors.GuardenError as failure:
        entry["outcome"] = failure.code
        entry["error"] = failure.message
        return failure.code


def _sequence(entry: dict, resolved: names.Resolved, target: str) -> int:
    """ensure, render, build, gate, stop, install, start — in that order.

    A step that raises ends the sequence there, and the build and the gate both
    land before the stop, so a failed either leaves the running container
    running.

    An app already at this tree is not stopped: the convergence question is
    asked before the stop, not after it (§6.6 step 0), so a poke of an unchanged
    tree restarts nothing. The install still runs, because that is where a
    converged create repairs the tree, and the start is idempotent.
    """
    existing = registry.load(resolved.name)
    missing = existing is None or (
        resolved.escaped_ref is not None and resolved.escaped_ref not in existing.instances
    )
    if missing:
        _weedr(
            "ingest", target, f"{resolved.name} could not be created from its staged tree",
            *_ingest_argv(entry),
        )
        unchanged = False
    else:
        unchanged = not _would_change(entry, target)
        if unchanged and entry.get("build") and _images_missing(resolved, existing.app):
            unchanged = False

    record = registry.load(resolved.name)
    app = record.app if record is not None else ""

    label = apps.label(target, app)
    _step("ensure", f"{label}: " + (
        "weedr service ingest --from poke" if missing else "the registry already has an entry"
    ))
    if unchanged:
        _step("render", f"{label}: nothing changed, so nothing to render")
    else:
        out = _render(entry, resolved, app)
        _step("render", f"{label}: {sum(1 for _ in out.rglob('*'))} files")

        if entry.get("build"):
            _step("build", f"{label}: weedr service build")
            _weedr(
                "build",
                target,
                f"the build of {resolved.name} failed",
                *_ingest_argv(entry),
            )
        else:
            _step("build", f"{label}: no build instruction, so no build call")

    state, reason = _gate(resolved)
    _step("gate", f"{label}: {state}")

    if state == "blocked":
        _install(entry, resolved, target, app)
        message = (
            f"{label} deployed, waiting for the credential gate — reason: {reason}"
        )
        sys.stderr.write(errors.warn(message) + "\n")
        entry["outcome"] = 0
        entry["error"] = message
        return 0

    if not unchanged:
        _step("stop", f"{label}: weedr service stop")
        _weedr("stop", target, f"the units of {target} did not stop")

    _install(entry, resolved, target, app)

    _step("start", f"{label}: weedr service start")
    _weedr("start", target, f"{target} did not start")
    _sync_roots()
    entry["outcome"] = 0
    entry["error"] = None
    sys.stdout.write(
        f"{'unchanged' if unchanged else 'deployed'} {label} at {entry['sha']}\n"
    )
    return 0


def _would_change(entry: dict, target: str) -> bool:
    """Whether the ingest of this tree would change the app.

    The mutator's own convergence answer, asked before the stop rather than
    after it: a hash computed here would be a second answer to the question.
    Exit `0` is converged, `1` is not, and anything else is a refusal.
    """
    result = tool.call(
        _root("service", "ingest", target, "--check", *_ingest_argv(entry))
    )
    if result.returncode == 0:
        return False
    if result.returncode == 1:
        return True
    detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
    raise errors.GuardenError(
        f"asking whether {target} would change: weedr service ingest --check exited "
        f"{result.returncode}" + (f": {detail}" if detail else ""),
        errors.REJECTED_INPUT
        if result.returncode == 2
        else errors.HOST_NOT_AS_ASSUMED,
    )


def _install(entry: dict, resolved: names.Resolved, target: str, app: str) -> None:
    """The mutator verb that installs the rendered units and records the sha.

    `weedr service ingest` is the reconcile verb on the grant and it re-renders
    the service's own tree through `units.install`, so it is both the install and
    the record in one call. Calling it a second time for the install is what the
    order has: the units on disk come from the mutator's own render of the
    service's home, not from the unprivileged render this program held.

    **Option B:** `deployed_sha` is committed by `weedr service commit`, a
    separate subprocess call that runs after the build and the gate have both
    succeeded. A failed build never reaches this call, so the record never
    claims a sha that did not run. The commit runs in its own process so it
    takes the `registry` lock without holding `deploy-<service>`, avoiding the
    rank-order check that the in-process save tripped.
    """
    _step("install", f"{apps.label(target, app)}: weedr service ingest --from poke")
    _weedr(
        "ingest", target, f"the rendered units of {target} did not install",
        *_ingest_argv(entry),
    )
    if entry.get("sha") and not resolved.escaped_ref:
        _step("commit", f"{apps.label(target, app)}: {entry['sha']}")
        _weedr(
            "commit", target,
            f"the deployed_sha of {target} was not recorded",
            entry["sha"],
        )


def _drain(mine: str) -> int:
    """Run what the queue allows, in order, and answer for the caller's request.

    One deploy at a time in this process and `build.lanes` claims in the queue
    directory, so the lane count bounds builds across every furrow on the box
    rather than inside this one — and `deploy-<service>` is what lets two
    furrows run two different services at the same moment. A request enqueued
    while this box was busy is on disk and survives this process, so whichever
    drain reaches it builds it.
    """
    while True:
        settled = _settled(mine)
        if settled is not None:
            return settled
        entry = _claim()
        if entry is None:
            if not _busy():
                break
            time.sleep(POLL)
            continue
        try:
            _deploy(entry)
        except Exception as failure:  # noqa: BLE001 - one line is the whole report
            entry["outcome"] = errors.HOST_NOT_AS_ASSUMED
            entry["error"] = f"the deploy of {entry['service']} failed: {failure}"
        _retire(entry)
    settled = _settled(mine)
    if settled is None:
        raise errors.GuardenError(
            f"{mine} is still queued on disk and no lane freed up for it; it is built by the "
            f"next drain, and the queue outlives a reboot",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return settled


def _busy() -> bool:
    """Whether anything on this box is still queued or in flight.

    A deploy running in another furrow is a claim with a live pid behind it, and
    two pokes of one sha collapse into one request, so the wait is on the claim
    and not on this process alone.
    """
    return any(entry.get("state") in (QUEUED,) + RUNNING for entry in _entries())


def _entries_fresh() -> list[dict]:
    """Every request, with a claim whose process is gone released first.

    A claim nobody holds is a lane nothing will ever free, and releasing it is
    part of the state of an in-flight request, which is what the `queue` lock
    covers (spec 3.5). A reader takes the lock for this and for nothing else.
    """
    with conf.lock("queue"):
        return _reclaim(_entries())


def _settled(mine: str) -> int | None:
    """The caller's outcome: `0` deployed, `1` failed, `None` not yet."""
    if not _path(mine).is_file():
        return 0
    entry = _read(mine)
    if entry.get("state") != FAILED:
        return None
    sys.stderr.write(
        errors.GuardenError(str(entry.get("error") or "the deploy failed")).report(
            f"furrow deploy {entry.get('service')}") + "\n"
    )
    return int(entry.get("outcome") or 1)




def _visible(entries: list[dict]) -> list[dict]:
    """What is waiting, then what is running, then what failed — and why.

    A failure is reported rather than dropped: a request file left behind after a
    failure is the only record of it, and `queue list` is the verb an operator
    reads when a deploy went red.
    """
    rank = {QUEUED: 0, BUILDING: 1, DEPLOYING: 1, FAILED: 2}
    return sorted(
        entries,
        key=lambda entry: (rank.get(str(entry.get("state")), 3),
                           0 if entry.get("now") else 1,
                           -int(entry.get("weight") or 0),
                           str(entry.get("queued_at") or ""),
                           str(entry.get("name") or "")),
    )


def _lines(entries: list[dict]) -> list[str]:
    out: list[str] = []
    for position, entry in enumerate(entries, 1):
        lane = entry.get("lane")
        out.append(
            f"{position} {entry.get('service', '')}\t{entry.get('ref') or '-'}\t"
            f"{entry.get('sha') or '-'}\t{entry.get('state')}\tlane {lane if lane else '-'}\t"
            f"weight {entry.get('weight')}\t{entry.get('queued_at')}"
        )
        if entry.get("error"):
            out.append(f"  last failure: {entry['error']}")
    return out


def _list(args) -> int:
    waiting = _visible(_entries_fresh())
    if args.json:
        sys.stdout.write(
            json.dumps({"requests": [_reported(entry) for entry in waiting]},
                       separators=(",", ":")) + "\n"
        )
        return 0
    if not waiting:
        sys.stdout.write("nothing is waiting\n")
        return 0
    sys.stdout.write("\n".join(_lines(waiting)) + "\n")
    return 0


def _show(args) -> int:
    names.validate(args.service, "service")
    mine = [entry for entry in _visible(_entries_fresh()) if entry.get("service") == args.service]
    if not mine:
        sys.stdout.write(f"{args.service} has nothing waiting\n")
        return 0
    sys.stdout.write("\n".join(_lines(mine)) + "\n")
    return 0


def _status(args) -> int:
    entries = _entries_fresh()
    listing = {
        "lanes": _lanes(),
        "in_flight": _in_flight(entries),
        "deployed": len(registry.names()),
        "queued": len(_waiting(entries)),
    }
    if args.json:
        sys.stdout.write(json.dumps(listing, separators=(",", ":")) + "\n")
        return 0
    sys.stdout.write(
        f"lanes     {listing['lanes']}\n"
        f"in flight {listing['in_flight']}\n"
        f"deployed  {listing['deployed']}\n"
        f"queued    {listing['queued']}\n"
    )
    return 0


def _deploy_all(args) -> int:
    """Every request one poke enqueues, drained in the order it was written.

    One request is one app, and a repository may ship several (spec 5.3): the
    enqueue has already ordered them providers-first, and `order` is what keeps
    that order in the queue, because the track's weight and the second-resolution
    `queued_at` are the same for all of them.
    """
    entries = _enqueue(args)
    outcomes = [_drain(str(entry["name"])) for entry in entries]
    for code in outcomes:
        if code:
            return code
    return 0


HANDLERS = {
    "furrow deploy": _deploy_all,
    "furrow preview drop": _preview_drop,
    "furrow queue list": _list,
    "furrow queue show": _show,
    "furrow status": _status,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    verb = args.verb if args.verb and args.verb != args.group else None
    call = cli.invocation("furrow", args.group, verb)
    handler = HANDLERS.get(call)
    if handler is None:
        return cli.pending(call)
    try:
        return handler(args)
    except errors.GuardenError as failure:
        sys.stderr.write(failure.report(call) + "\n")
        return failure.code


if __name__ == "__main__":
    raise SystemExit(main())