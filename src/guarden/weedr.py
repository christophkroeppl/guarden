"""weedr — the privileged mutator.

spec 6.2, and the only program that mutates anything as root. Every verb named
here is written whole or not at all: the grants in spec 5.1 are verbs because a
sudoers rule cannot tell one argument from another, so a flag on a granted verb
would grant the capability with it. There is no `weedr redeploy` — deploying is
`furrow deploy` — and `remove` is the only verb with an alias.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import shutil
import socket
import stat
import sys
import time
from collections.abc import Callable, Collection
from contextlib import suppress
from pathlib import Path

from guarden import (
    apps,
    basicauth,
    cli,
    clone,
    conf,
    creator,
    credentials,
    edgeconf,
    edges,
    errors,
    exposure,
    firewall,
    firewallrules,
    gate,
    hostfence,
    lineage,
    modules,
    names,
    overrides,
    paths,
    ports,
    previews,
    projects,
    publications,
    reconcile,
    registry,
    render,
    report,
    service,
    servicetree,
    snapper,
    snapshotid,
    ssh,
    sudoers,
    tcproute,
    tool,
    units,
    users,
    volumes,
)
from guarden import config as config_mod
from guarden import hosttool as h
from guarden import images as images_mod
from guarden import (
    manifest as manifest_mod,
)
from guarden import (
    share as share_mod,
)

EDGE_GROUP = "edge"
EDGE_MODE = 0o2750
GATE_MODULE = "gate-traefik"

DASHBOARD_MODE = 0o755
DASHBOARD_MODULE = "homepage"

LOCAL_REFERENCE = "localhost"
BUILD_TAG = "latest"

SERVICE = (
    ("ingest", "create or reconcile a service from a poke's staged tree"),
    ("add", "create or reconcile a service from another service's tree"),
    ("create", "manually create a new service from a template"),
    ("remove", "remove a service, or one instance of one; alias: rm"),
    ("purge", "delete a service and its volumes; the only path in guarden that destroys data"),
    ("gate", "evaluate the credential gate; change nothing else, and take no /<ref>"),
    ("start", "start a service or one instance; re-evaluates the gate"),
    ("stop", "stop a service or one instance"),
    ("restart", "restart a service or one instance"),
    ("list", "every service, its identity, its ports, its volumes and its instances"),
    ("status", "one service, its unit state, its publications and its snapshots"),
    ("snapshot", "take a routine snapshot of every state volume, without stopping anything"),
    ("fork", "replace a service's state volumes with clones of a snapshot"),
    ("rollback", "replace a service's state volumes with clones of a snapshot"),
    ("immutable", "set chattr +i on a snapshot and record it, in one act"),
    ("mutable", "clear chattr +i on a snapshot and its record, in one act"),
    ("build", "podman build, as the service user"),
    ("reprobe", "re-probe a service's image owner and write its keep-id line"),
)

PROGRAM_GROUP = "guarden"

SECRET = (
    ("set", "plant a value, encrypted, with the terminal's echo off"),
    ("list", "the key names and whether each is set; never a value"),
    ("materialise", "decrypt the blobs into a service's podman store"),
)

EXPOSE = (
    ("set", "record a service's exposure for its environment: loopback, tunnel or public"),
    ("unset", "return a service to its default exposure"),
    ("list", "every service's recorded exposure and what it resolves to"),
)

BASICAUTH = (
    ("off", "turn the default basic-auth middleware off for one service"),
    ("on", "put the middleware back; the same login is re-attached"),
    ("list", "every service's basic-auth posture: the mint and the operator's setting"),
)

SSH = (
    ("enable", "enable container-only SSH exposure for a manifest ssh entry"),
    ("disable", "disable container-only SSH exposure for a manifest ssh entry"),
    ("authorize", "authorize a public key for a manifest ssh user"),
    ("revoke", "revoke a public key for a manifest ssh user"),
    ("list", "list a service's manifest ssh exposures and authorized keys"),
)

PORT = (
    ("list", "requested, granted and pending, per service"),
    ("open", "grant a public port the manifest requested"),
    ("close", "revoke a granted public port"),
)

TCP = (
    ("list", "every service's TCP slot claims and the free slots"),
    ("open", "claim an edge TCP slot for one TCP route"),
    ("close", "release a TCP route's slot"),
)

FIREWALL = (
    ("list", "every requested rule, deduplicated by content, with its services"),
    ("open", "install a requested rule the manifest asked for"),
    ("close", "revoke a granted rule"),
    ("show", "one service's dial-set and door-set"),
    ("check", "report squatted publications on the loopback"),
    ("sync", "re-render all firewall rules from current registry state"),
)

PIN = (("sync", "recompute the snapper marks from the pin files and the registries"),)

CLONE = (
    ("snapshot", "a throwaway container cut from a snapshot"),
    ("dump", "a dump out of a service's running database"),
    ("transform", "the scrub, and what it removed"),
    ("load", "a dump into a service's own database"),
    ("remove", "the throwaway container and the clone it runs against"),
)

SHARE = (
    ("issue", "record a time-bounded grant to reach a tunnel route"),
    ("revoke", "end one issuance immediately"),
    ("list", "every issuance, live, expired and revoked, with its deadline"),
    ("reconcile", "recompute the vendor's Access policies from the record"),
)

MODULE = (
    ("list", "the enabled modules and the available ones"),
    ("add", "install a module's services, groups and grants"),
    ("remove", "the inverse, in the order spec 6.2 states"),
)

PROJECT = (
    ("list", "every project and the tracks its refs may deploy to"),
    ("add", "register a project and its repository"),
    ("remove", "forget a project; alias: rm"),
    ("keys", "the poke keys installed for a project"),
    ("grant", "install one poke key, bound to this project by a forced command"),
    ("revoke", "remove one poke key"),
)

HOSTS = (
    ("sync", "write the fenced /etc/hosts resolution block from the generated tunnel hosts list"),
)

GROUPS = (
    ("service", "identities, volumes, units, snapshots, forks and rollbacks", SERVICE),
    ("secret", "the values a service's containers are given", SECRET),
    ("port", "the public ports an admin has granted", PORT),
    ("tcp", "the edge TCP slots a service's TCP routes are carried on", TCP),
    ("pin", "the privileged bridge into snapper", PIN),
    ("clone", "the snapshot-clone chain: a tmp container, a dump, a scrub and a load", CLONE),
    ("share", "the time-bounded grants that reach a tunnel route", SHARE),
    ("module", "the shipped bundles of services and shared programs", MODULE),
    ("hosts", "the root-managed fenced host /etc/hosts resolution block", HOSTS),
    ("firewall", "the firewall rules a service asks for", FIREWALL),
    ("expose", "the per-service exposure record: loopback, tunnel or public", EXPOSE),
    ("basicauth", "the per-service opt-out from the default basic-auth middleware",
     BASICAUTH),
    ("project", "repositories, their refs and their poke keys", PROJECT),
    ("ssh", "container-only SSH exposure and authorized keys", SSH),
)

EPILOG = """\
`remove` is the only verb with an alias, and it is `rm`: weedr service rm,
weedr project rm. Nothing else in guarden has one, and nothing else will.

Not on the guarden sudoers rule, and not reachable from a deploy:
`weedr port open`, `weedr port close`, `weedr tcp open`, `weedr tcp close`,
`weedr firewall open`,
`weedr firewall close`, `weedr service purge`,
`weedr hosts sync`, `weedr service rollback`, `weedr service add`,
`weedr module add`, `weedr expose set`, `weedr expose unset`,
`weedr basicauth off`, `weedr basicauth on`,
`weedr ssh enable`, `weedr ssh disable`, `weedr ssh authorize`,
`weedr ssh revoke`, `weedr ssh list`, `weedr service reprobe`,
`weedr project add`,
`weedr project grant`, `weedr project revoke`, every `weedr share` verb,
and every `weedr clone` verb: a clone reads production data and a load
writes it, so neither is reachable from a poke. `weedr service create` is on
the mutator's list, but no deploy reaches it either. A customer-facing grant is
safe to have precisely because a poke can deploy to a preview and cannot
mint, extend or revoke access to one.
"""


def _add_service_name(parser: argparse.ArgumentParser, help_text: str) -> None:
    cli.add_name(parser, help_text)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="weedr",
        description="The privileged mutator.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    top = cli.add_groups(parser, "group", GROUPS)

    for verb, help_text in (
        ("ingest", "the service to create, with a ref on an instance track"),
        ("add", "the service to create; a name with no environment resolves a default"),
    ):
        creator = top["service"]["verbs"][verb]
        cli.add_name(creator, help_text)
        from_help = (
            "`poke <project>@<sha>`"
            if verb == "ingest"
            else "the service to copy from"
        )
        creator.add_argument(
            "--from",
            dest="source",
            metavar="SOURCE",
            nargs="+",
            required=True,
            help=from_help,
        )
        if verb == "ingest":
            creator.add_argument(
                "--check",
                action="store_true",
                help="answer whether this ingest would change anything, and change nothing",
            )
            creator.add_argument(
                "--stop",
                action="store_true",
                help="for a deploy that starts the units next: stop them once nothing can "
                "refuse the new version any more",
            )

    create = top["service"]["verbs"]["create"]
    cli.add_name(create, "the service to create; a name with no environment resolves a default")
    create.add_argument(
        "--env",
        dest="environments",
        metavar="ENVIRONMENTS",
        default="production",
        help="comma-separated environments to create the service in (default: production)",
    )
    create.add_argument(
        "--template",
        dest="template",
        metavar="TEMPLATE",
        default=None,
        help="the template to create from; asked for at a terminal when omitted",
    )
    create.add_argument(
        "--guided",
        dest="guided",
        action="store_true",
        help="ask the operator the questions and build the tree (ticket 328)",
    )
    create.add_argument(
        "--tree",
        dest="tree",
        metavar="TREE",
        default=None,
        help="the tree the guided mode writes; a directory of the operator's own",
    )
    create.add_argument(
        "--plant",
        dest="plant",
        metavar="KEY",
        nargs="*",
        default=None,
        help="the credential keys to plant; the values are read at the terminal",
    )
    create.add_argument(
        "--start",
        dest="start",
        action="store_true",
        help="start the service after it is created, and verify it",
    )

    for verb, help_text in (
        ("remove", "a whole service, or one instance with /<ref>"),
        ("purge", "the service that is destroyed, volumes included"),
        ("gate", "the service whose credential gate is evaluated"),
        ("start", "the service, or one instance"),
        ("stop", "the service, or one instance"),
        ("restart", "the service, or one instance"),
    ):
        _add_service_name(top["service"]["verbs"][verb], help_text)

    cli.add_json(top["service"]["verbs"]["list"])

    status = top["service"]["verbs"]["status"]
    _add_service_name(status, "the service to report on")
    cli.add_json(status)

    snapshot = top["service"]["verbs"]["snapshot"]
    snapshot.add_argument(
        "name",
        metavar="NAME",
        nargs="?",
        help="the service to snapshot; or --all for every service with a state volume",
    )
    snapshot.add_argument(
        "--all",
        action="store_true",
        help="every service with a state volume, which is what the nightly timer uses",
    )

    fork = top["service"]["verbs"]["fork"]
    cli.add_name(fork, "the service that receives the clone")
    fork.add_argument(
        "--from",
        dest="from_service",
        metavar="SERVICE[@TIME]",
        help="the service to clone from, and optionally the moment to clone as of",
    )

    rollback = top["service"]["verbs"]["rollback"]
    cli.add_name(rollback, "the service to roll back")
    rollback.add_argument(
        "--to",
        dest="when",
        metavar="TIME",
        required=True,
        help="the moment to restore, never a number: a number cannot name a set",
    )

    immutable = top["service"]["verbs"]["immutable"]
    immutable.add_argument("id", metavar="SNAPSHOT", help="<service>:<volume>@<number>")
    immutable.add_argument("reason", metavar="REASON", help="why, in the operator's words")
    top["service"]["verbs"]["mutable"].add_argument(
        "id", metavar="SNAPSHOT", help="<service>:<volume>@<number>"
    )

    build = top["service"]["verbs"]["build"]
    cli.add_name(build, "the service whose own tree the build runs on")
    build.add_argument(
        "--from",
        dest="from_",
        nargs=2,
        metavar=("KIND", "SOURCE"),
        help="build a confined staged tree instead of the home: poke <project>@<sha>",
    )

    top["service"]["verbs"]["reprobe"].add_argument("name", metavar="NAME", help="the service")

    secret_set = top["secret"]["verbs"]["set"]
    secret_set.add_argument("name", metavar="NAME", help="the service that owns the value")
    secret_set.add_argument("key", metavar="KEY", help="the schema's key")
    secret_list = top["secret"]["verbs"]["list"]
    secret_list.add_argument("name", metavar="NAME", help="the service")
    cli.add_json(secret_list)
    top["secret"]["verbs"]["materialise"].add_argument(
        "name",
        metavar="NAME",
        nargs="?",
        help="one service, or every service that has a blob; the units pass none",
    )

    cli.add_json(top["port"]["verbs"]["list"])
    for verb in ("open", "close"):
        verb_parser = top["port"]["verbs"][verb]
        verb_parser.add_argument("name", metavar="NAME", help="the service")
        verb_parser.add_argument("public_port", metavar="PUBLIC_PORT", help="the public port")

    cli.add_json(top["tcp"]["verbs"]["list"])
    tcp_open = top["tcp"]["verbs"]["open"]
    tcp_open.add_argument("name", metavar="NAME", help="the service")
    tcp_open.add_argument("label", metavar="LABEL", help="the TCP route's host label")
    tcp_open.add_argument("entrypoint", metavar="ENTRYPOINT", help="the edge TCP slot, e.g. tcp0")
    tcp_close = top["tcp"]["verbs"]["close"]
    tcp_close.add_argument("name", metavar="NAME", help="the service")
    tcp_close.add_argument("label", metavar="LABEL", help="the TCP route's host label")

    # --- the snapshot-clone chain (ticket 327, ADR-0025) --------------------
    clone_snapshot = top["clone"]["verbs"]["snapshot"]
    clone_snapshot.add_argument(
        "id", metavar="SNAPSHOT", help="<service>:<volume>@<number>, the clone's source"
    )
    clone_snapshot.add_argument(
        "--as",
        dest="as_name",
        metavar="NAME",
        required=True,
        help="the throwaway container's name, and the clone's directory below the service",
    )

    clone_remove = top["clone"]["verbs"]["remove"]
    cli.add_name(clone_remove, "the service whose clone is removed")
    clone_remove.add_argument(
        "--as",
        dest="as_name",
        metavar="NAME",
        required=True,
        help="the clone's name, as `weedr clone snapshot --as` gave it",
    )

    for verb, help_text in (
        ("dump", "the service whose database is dumped"),
        ("load", "the service whose database is loaded"),
    ):
        verb_parser = top["clone"]["verbs"][verb]
        cli.add_name(verb_parser, help_text)
        verb_parser.add_argument(
            "--db",
            dest="database",
            metavar="DATABASE",
            required=True,
            help="the database inside the service",
        )

    top["clone"]["verbs"]["dump"].add_argument(
        "--out",
        dest="out",
        metavar="FILE",
        required=True,
        help="the dump's name, inside the service's own bulk volume",
    )
    top["clone"]["verbs"]["dump"].add_argument(
        "--from",
        dest="source",
        metavar="SERVICE:CONTAINER",
        default=None,
        help="the source service and container to dump from, as `<service>:<container>`; the "
        "service's own database container when omitted, and the throwaway clone as "
        "`<source-service>:<as-name>` in the chain's own first step. The container runs in the "
        "SOURCE service's podman store, so the service it belongs to is part of the name",
    )

    clone_transform = top["clone"]["verbs"]["transform"]
    cli.add_name(clone_transform, "the service whose `scrub:` rule is applied")
    clone_transform.add_argument(
        "--from",
        dest="source",
        metavar="FILE",
        required=True,
        help="the dump to transform, inside the service's own bulk volume",
    )
    clone_transform.add_argument(
        "--out",
        dest="out",
        metavar="FILE",
        required=True,
        help="the scrubbed dump's name, inside the service's own bulk volume",
    )

    top["clone"]["verbs"]["load"].add_argument(
        "--from",
        dest="source",
        metavar="FILE",
        required=True,
        help="the dump to load, inside the service's own bulk volume",
    )

    cli.add_json(top["firewall"]["verbs"]["list"])
    for verb in ("open", "close"):
        verb_parser = top["firewall"]["verbs"][verb]
        verb_parser.add_argument("name", metavar="NAME", help="the service")
        verb_parser.add_argument("rule", metavar="RULE", help="the name it asked for")

    show_parser = top["firewall"]["verbs"]["show"]
    show_parser.add_argument("name", metavar="NAME", help="the service")

    expose_set = top["expose"]["verbs"]["set"]
    _add_service_name(expose_set, "the service whose exposure is recorded")
    expose_set.add_argument(
        "value",
        metavar="VALUE",
        help="loopback, tunnel or public; public is refused off a gated track",
    )
    _add_service_name(
        top["expose"]["verbs"]["unset"], "the service returned to its default exposure"
    )
    cli.add_json(top["expose"]["verbs"]["list"])

    for verb, help_text in (
        ("off", "the service whose edge routers lose the middleware"),
        ("on", "the service whose middleware comes back"),
    ):
        _add_service_name(top["basicauth"]["verbs"][verb], help_text)
    cli.add_json(top["basicauth"]["verbs"]["list"])

    ssh_enable = top["ssh"]["verbs"]["enable"]
    ssh_disable = top["ssh"]["verbs"]["disable"]
    ssh_authorize = top["ssh"]["verbs"]["authorize"]
    ssh_revoke = top["ssh"]["verbs"]["revoke"]
    ssh_list = top["ssh"]["verbs"]["list"]
    for verb_parser in (ssh_enable, ssh_disable, ssh_authorize, ssh_revoke, ssh_list):
        verb_parser.add_argument("--name", metavar="NAME", help="the service")
        verb_parser.add_argument(
            "--scope", metavar="SCOPE", default="tui", help="the ssh scope (tui or exec)"
        )
    ssh_disable.set_defaults(scope=None)
    for verb_parser in (ssh_enable, ssh_disable, ssh_authorize, ssh_revoke):
        verb_parser.add_argument("--container", metavar="CONTAINER", help="the container")
        verb_parser.add_argument("--user", metavar="USER", help="the SSH user")
    ssh_authorize.add_argument("--key", metavar="KEY", help="an ed25519 public key")
    ssh_revoke.add_argument("--key", metavar="KEY", help="an ed25519 public key")

    cli.add_json(top["module"]["verbs"]["list"])
    for verb in ("add", "remove"):
        top["module"]["verbs"][verb].add_argument("name", metavar="NAME", help="the module")

    share_issue = top["share"]["verbs"]["issue"]
    _add_service_name(share_issue, "the service, or one instance, whose route is shared")
    share_issue.add_argument(
        "email", metavar="EMAIL", help="the address the customer signs in with"
    )
    share_issue.add_argument(
        "--until",
        metavar="DURATION",
        required=True,
        help="how long the grant lasts, as `<number><unit>` (`7d`, `12h30m`); there is no "
        "spelling of \"never\"",
    )
    top["share"]["verbs"]["revoke"].add_argument(
        "id", metavar="ID", help="the issuance to end, as `weedr share list` prints it"
    )
    cli.add_json(top["share"]["verbs"]["list"])

    cli.add_json(top["project"]["verbs"]["list"])
    project_add = top["project"]["verbs"]["add"]
    project_add.add_argument("name", metavar="NAME", help="the project")
    project_add.add_argument(
        "--repository",
        required=True,
        metavar="URL",
        help="the repository a poke's source comes from",
    )
    project_add.add_argument(
        "--environments",
        metavar="MAPPING",
        help="which tracks a ref may deploy to, as `ref=track` pairs",
    )

    for verb, help_text in (("remove", "the project"), ("keys", "the project to list keys for")):
        top["project"]["verbs"][verb].add_argument("name", metavar="NAME", help=help_text)
    cli.add_json(top["project"]["verbs"]["keys"])

    for verb in ("grant", "revoke"):
        verb_parser = top["project"]["verbs"][verb]
        verb_parser.add_argument("name", metavar="NAME", help="the project")
        verb_parser.add_argument("pubkey", metavar="PUBKEY", help="an ed25519 public key")

    return parser


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _emit(outcome: service.Outcome, verb: str) -> int:
    """What a create verb says, on stdout, and what it does not.

    A default environment is **printed**, because the caller asked for a service
    and got one under a name it did not type, and an operator who cannot see that
    has been given a name by something other than themselves.

    **The notes are printed BEFORE the `converged` line, and not after it.**
    A converged create can still REPAIR the tree (ticket 334), and a repair
    that is not said is a repair the operator cannot see — so the lines that
    report it have to be on stdout even when the verb's answer is `converged`.
    The order is the notes first and the verdict last, because the verdict is
    the verb's answer and a caller reads the last line as the answer.
    """
    for note in outcome.notes:
        sys.stdout.write(f"{note}\n")
    for message in outcome.warnings:
        sys.stderr.write(f"{errors.warn(message)}\n")
    if outcome.converged:
        sys.stdout.write("converged\n")
        return 0
    if outcome.resolved.defaulted:
        sys.stdout.write(f"{outcome.resolved.name}\n")
    named = apps.label(outcome.resolved.name, outcome.app)
    sys.stdout.write(f"{verb} {named} uid {outcome.uid}\n")
    return 0


def _create_seeded(resolved, source, config, now: str) -> service.Outcome:
    outcome = service.create(resolved, source, config, now)
    _seed_fresh(outcome, now)
    return outcome


def _seed_fresh(outcome: service.Outcome, now: str) -> None:
    if not outcome.fresh_volumes:
        return
    try:
        outcome.notes += lineage.seed_new(outcome.resolved, now)
    except errors.GuardenError as exc:
        raise errors.GuardenError(
            f"{exc.message}; {outcome.resolved.name} was created and not seeded, so it does "
            f"not start until a deploy seeds it",
            exc.code,
        ) from exc


def _create(args, allow_default: bool, verb: str) -> int:
    config = config_mod.load()
    source = service.parse_from(args.source, verb)
    resolved = names.resolve(args.name, list(config.tracks), allow_default)
    now = _now()
    check = bool(getattr(args, "check", False))
    if check:
        return _checked(service.create(resolved, source, config, now, check=True))
    lineage.take_back(resolved)
    if not getattr(args, "stop", False):
        return _follow(service.create(resolved, source, config, now), verb, now)
    outcome = service.create(
        resolved, source, config, now, ready=lambda *ending: _ready(resolved, *ending))
    code = 1
    try:
        code = _follow(outcome, verb, now, stopped=True)
    finally:
        if code:
            _start_installed(args)
    return code


def _ready(resolved, leaving: Collection[Path], outcome: service.Outcome) -> None:
    """Refuse, before a deploy stops anything, what the start would refuse after it, and put
    the images of its build in place once nothing does."""
    waiting = images_mod.waiting(
        images_mod.held(resolved.name), resolved.escaped_ref, outcome.source_hash
    )
    unbuilt = sorted(outcome.builds - waiting.keys())
    if unbuilt and not outcome.converged:
        raise errors.GuardenError(
            f"{resolved.name}: {', '.join(unbuilt)} was not built from this tree",
            errors.HOST_NOT_AS_ASSUMED,
        )
    _refuse_unstartable(resolved, _record_for(resolved.name), leaving)
    service.refuse_legacy_volumes(resolved.name, resolved.escaped_ref)
    _adopt(resolved.name, resolved.escaped_ref, waiting)


def _start_installed(args) -> None:
    """The start of a deploy that ends here: the new version is installed and its units
    are stopped, and only what follows a service on the host failed."""
    try:
        _start(args)
    except (errors.GuardenError, OSError) as exc:
        said = f"{args.name} is installed and does not run: {errors.oneline(str(exc))}"
    else:
        said = f"{args.name} is installed and started; repair what failed and deploy it again"
    sys.stderr.write(errors.warn(said) + "\n")


def _follow(outcome: service.Outcome, verb: str, now: str, stopped: bool = False) -> int:
    """Bring the host in line with a service that was just written, and say what was done."""
    resolved = outcome.resolved
    if stopped:
        outcome.notes += outcome.finish()
    _seed_fresh(outcome, now)
    _filter_set(resolved.name)
    _edge_units(resolved.name)
    cause = _sync_routes()
    _sync_dashboard()
    if _route_sync_failed(
        cause,
        f"{resolved.name}: the service was written, but the route and /etc/hosts sync did "
        f"not converge",
        tolerated=ROUTE_SYNC_ROOTS_FAILED,
    ):
        return 1
    return _emit(outcome, "created" if not outcome.converged else "converged")


def _checked(outcome: service.Outcome) -> int:
    """What `--check` answers: `converged` and exit 0, or the app and exit 1."""
    label = apps.label(outcome.resolved.name, outcome.app)
    if outcome.converged:
        sys.stdout.write("converged\n")
        return 0
    sys.stdout.write(f"{label} would deploy\n")
    return 1


def _render_edge_units() -> None:
    """Re-render every enabled edge module's units from the current registry."""
    for module, entry in modules.edge_services(config_mod.load().modules):
        if registry.load(entry.name) is None:
            continue
        units.report(units.install(modules.source_of(module.name, entry.name), entry.name))
        return


def _edge_units(name: str) -> None:
    """Re-render the edge's own units when this service gave it something to name.

    A route target is `<service>:<publication>`, so a service that gains a route
    is a new name the edge has to resolve — an `AddHost=` line in the edge's
    units. Nothing else re-renders it: the deploy path renders the service
    being deployed, and this is the one file that changes because of another
    service.
    """
    record = registry.load(name)
    if record is None or not record.route_hosts:
        return
    _render_edge_units()


def _filter_set(name: str) -> None:
    """Re-render the uid-matched filter set for a service the registry holds.

    The set is not only publications and edges: every registry uid also carries
    the two owner-matched `127.0.0.53:53` accepts for the host's stub resolver,
    above the loopback deny (spec 7.6) — without them that uid's first
    `podman pull` meets the deny and no first deploy of a new workload can
    complete. So a service with neither a publication nor an edge still
    changes the set, and creation has to reach this render: a service created
    from a template asks for nothing at all, and before ticket 296 its uid
    had no accept.

    An edge counts on its own account as well: the publication it dials belongs
    to the provider, but the consumer's **uid** joins that publication's accept
    set, so a consumer with no publication of its own still changes the set.

    A service that brings only its uid renders whenever the host holds a
    rendered set — the firewall installed **or** `50-services.conf` already
    written by another verb — because that is when there is a set to be
    missing from: the deny and every accept are files, and whatever exists is
    what the first `soil firewall --apply` loads, so a uid absent from an
    existing file meets the deny from the moment it does (spec 7.6).

    Publication allocation is persisted in the registry before this runs and
    is independent of it: a firewall render failure must not undo or fail an
    allocation that already succeeded. The render is therefore best-effort —
    any failure is reported to stderr and the verb carries on;
    `weedr firewall sync` can repair the ruleset afterwards.
    """
    record = registry.load(name)
    if record is None:
        return
    if (
        not (record.publication or record.edges)
        and not firewall.unit_installed()
        and not firewall.SERVICES_CONF.exists()
    ):
        return
    try:
        firewall.print_diff(firewall.install(config_mod.load()))
        firewall.load_set()
    except Exception as exc:
        sys.stderr.write(
            errors.warn(f"firewall render failed for {name}: {errors.oneline(str(exc))}") + "\n"
        )


def _ingest(args) -> int:
    return _create(args, allow_default=False, verb="ingest")


def _add(args) -> int:
    config = config_mod.load()
    service.parse_from(args.source, "add")
    names.resolve(args.name, list(config.tracks), allow_default=True)
    if os.geteuid() != 0:
        _become_root("add", ["service", "add", args.name, "--from", *args.source])
    return _create(args, allow_default=True, verb="add")


def _become_root(verb: str, words: list[str]) -> None:
    """Ask for root here, then re-exec as root to apply what has been gathered.

    Configuration and the operator's own answers come before this is called, so
    what sudo grants is a request already known to be well-formed, and it grants
    it just before the change and nothing before that. `sudo -v` refreshes a
    cached credential or asks for one — at a terminal, and only when stdin is
    one, so nothing ever waits on a pipe that cannot answer; `sudo -n` afterwards
    cannot prompt at all, which is why a non-root caller used to get sudo's own
    words printed over a process guarden no longer controlled. `sudo -n -l` then
    proves that **this** command is one the caller may run: `add` and `create`
    are on no sudoers rule, and without that proof `os.execvp` would replace this
    process and the diagnostic would be sudo's (spec 1.2: one line, prefixed,
    naming what it is about).
    """
    command = [str(paths.BIN / "weedr"), *words]
    refresh = ["sudo", "-v"] if sys.stdin.isatty() else ["sudo", "-n", "-v"]
    for argv in (refresh, ["sudo", "-n", "-l", "--", *command]):
        try:
            result = tool.call(argv, limit=None)
        except OSError as exc:
            raise errors.GuardenError(
                f"{verb} requires root: {argv[0]} could not be run: {exc.strerror}",
                errors.HOST_NOT_AS_ASSUMED,
            ) from exc
        if not result.ok:
            detail = errors.oneline((result.stderr or result.stdout).strip()) or (
                f"{argv[0]} exited {result.returncode}"
            )
            raise errors.GuardenError(
                f"{verb} requires root: {detail}", errors.HOST_NOT_AS_ASSUMED
            )
    os.execvp("sudo", ["sudo", "-n", "--", *command])


def _create_service(args) -> int:
    """`weedr service create` — manually create a new service from a template.

    A narrowed caller (the `guarden` account) may run this verb but may not
    plant credentials through it: `--plant` is refused there, because planting
    is `weedr secret set`'s capability and that verb is not on the mutator's
    list.

    Everything is gathered and validated before root is asked for: the
    configuration, the environments, the names they resolve to, and the
    template the operator chooses here. Root is obtained after all of that, so
    sudo grants a request that is already well-formed and the answer given at
    this terminal is the one applied — the chosen template travels with the
    re-exec rather than being asked a second time.

    **The guided mode is a mode of this verb, and it is the same shape.**
    `--guided` asks the operator the questions HERE — at this terminal, by this
    unprivileged process — and the answers travel with the re-exec as
    arguments, so the root half receives a request that is already
    well-formed. `create` is on the mutator's list but no poke reaches it.
    `--guided` asks the questions at the terminal and passes the answers to
    the same re-exec; in the root half it also plants the keys named by
    `--plant` and starts the service when `--start` is given. `--plant` is
    refused for a narrowed caller (see the first paragraph); `--start` is
    already `weedr service start`, which is on the list.

    What it creates is the identity, the service tree, a copy of the template's
    quadlet files and the registry record. It creates **no manifest and no
    volume**: a template ships neither, and the volumes a manifest declares are
    created by `create` when a poke or an `add` brings a manifest in. The
    template itself is installed root-owned in
    `/usr/lib/guarden/templates/services/`.

    It creates a name that does not exist yet, and refuses one that does
    (`service.refuse_existing`, exit 1): `create` is the verb that makes a
    service, never the verb that overwrites one.

    Two refusals of the **input** come first -- before the template is chosen,
    before root is asked for and before anything is written, so each is exit 2
    with one line (spec 1.2) and neither can reach a machine. A name carrying
    a `/<ref>` is one, asked before the configuration is read: spec 5.1 and
    the verb table in 5.3 give the ref to `ingest` and `add`, and
    `create <name>` takes a plain name -- accepting one appended `-ENV` to the
    whole argument, so the suffix landed in the ref, `--env` was ignored for
    the track before the slash, the ref was rewritten and the template's units
    were copied into `home/<ref>/` while the parent's record was saved. An
    `--env` naming one service twice is the other, and it is asked of the
    **resolved** names because that is where the collision lives: two
    different values can resolve to one name -- `svc-foo-staging` ends in both
    `-foo-staging` and `-staging`, so neither value appends a suffix and both
    leave the same name -- and counting the raw strings cannot see that.
    Left uncaught, one name resolved twice passed the whole-list check that
    saw no entry yet: the first create succeeded and printed, and the second
    refused the record it had just written -- a run exiting 1 for work it
    reported as done.
    """
    if "/" in args.name:
        raise errors.GuardenError(
            f"create takes a plain service name, so {args.name!r} takes no /<ref>",
            errors.REJECTED_INPUT,
        )
    if getattr(args, "guided", False):
        # The guided mode has two halves, and the split is by ROLE and not by
        # privilege: this half asks the questions and writes the tree, the root
        # half creates the service from it.
        #
        # **The questions are asked BEFORE root is asked for**, which is the
        # whole of the security argument — and it holds whether the operator
        # was already root or not. `create` is on the mutator's list but no
        # poke reaches it. `--guided` passes the answers to the same re-exec,
        # and `--plant` is refused for a narrowed caller: planting is
        # `weedr secret set`'s capability, and that verb is not on the list.
        # `--start` is `weedr service start`, which is.
        #
        # **The root half is recognised by `--plant` or `--start`, and not by
        # the tree's existing.** A tree directory that exists says nothing
        # about whether the questions were asked — the creator makes the
        # directory itself — so keying the dispatch on it would skip the
        # questions entirely and read an empty tree. The two flags are the
        # root half's own: they carry the answers that the re-exec brought.
        if os.geteuid() == 0 and (
            getattr(args, "plant", None) is not None or getattr(args, "start", False)
        ):
            return _create_guided_root(args)
        return _create_guided(args)
    envs = [env.strip() for env in args.environments.split(",") if env.strip()] or ["production"]
    config = config_mod.load()
    resolved = [
        names.resolve(
            f"{args.name}-{env}" if not args.name.endswith(f"-{env}") else args.name,
            list(config.tracks),
            allow_default=False,
        )
        for env in envs
    ]
    resolved_names = [entry.name for entry in resolved]
    repeated = sorted({name for name in resolved_names if resolved_names.count(name) > 1})
    if repeated:
        raise errors.GuardenError(
            f"--env names {', '.join(repr(name) for name in repeated)} for more than one "
            "environment; a create request names each environment once",
            errors.REJECTED_INPUT,
        )
    template = service.require_template(
        args.template if args.template is not None else _choose_template()
    ).name
    if os.geteuid() != 0:
        _become_root(
            "create",
            ["service", "create", args.name, "--env", args.environments, "--template", template],
        )
    now = _now()
    service.refuse_existing([entry.name for entry in resolved])
    for entry in resolved:
        outcome = service.create_service(entry, config, now, template)
        _filter_set(entry.name)
        sys.stdout.write(f"created {entry.name} uid {outcome.uid} from {template}\n")
    return 0


def _create_guided(args) -> int:
    """`weedr service create --guided`: ask the operator, then build the tree.

    **The questions are asked by the UNPRIVILEGED process, before root is
    asked for.** That is the whole of the security argument: the answers are
    gathered and validated here, at the operator's terminal, and the root half
    receives an already-well-formed request. The flow is the same one
    `create` already keeps — gather, then `_become_root`, then apply — and the
    design's earlier draft inverted it, so the order here is deliberate.

    **What the creator RECORDS is what the service ASKS for.** A manifest asks
    for a public port and for a firewall rule; it does not grant either. The
    creator prints the commands the operator has to run and never runs them:
    `weedr port open` and `weedr firewall open` are root and on no sudoers
    rule, so nothing that answers a push can reach them, and a creator that
    granted in the same breath would collapse the request/grant split.

    **A secret is read at a terminal, with the echo off, through the existing
    `credentials.prompt()`** — never from a command line, a flag or a file, and
    never written into the tree. The value is planted with the existing
    `credentials.plant()` into the root-owned blob, and the tree carries the
    credential's NAME and nothing else.

    **The network is not asked.** The renderer owns `Network=` and refuses
    anything that is not `pasta:`, so there is exactly one legal answer and a
    question would offer a choice that does not exist. The creator states it.

    The tree the creator writes is a tree like any other: `.guarden/service.yml`
    and `.guarden/quadlet/*.container`, which is what `weedr service add
    --from <tree>` consumes. The quadlet is a STARTING POINT — the renderer
    owns `PublishPort=`, `Network=` and `Volume=` and overwrites them.
    """
    if "/" in args.name:
        raise errors.GuardenError(
            f"create takes a plain service name, so {args.name!r} takes no /<ref>",
            errors.REJECTED_INPUT,
        )
    creator.require_terminal("the guided creator")
    tree = Path(args.tree).expanduser() if args.tree else Path.cwd() / args.name
    if tree.exists() and any(tree.iterdir()):
        raise errors.GuardenError(
            f"the tree {tree} is not empty, and the creator writes into it; a tree that holds "
            "something already is not a tree the creator may take over",
            errors.REJECTED_INPUT,
        )

    name = creator.validate_name(args.name)
    environment = args.environments.split(",")[0].strip() or "production"
    creator.validate_name(environment, "environment")

    image = creator.ask_validated("image", creator.validate_image, "", "the image")
    tag = creator.ask_validated("tag", creator.validate_tag, "latest", "the tag")
    pull = creator.pull_background(f"{image}:{tag}")
    sys.stdout.write(f"pulling {image}:{tag} in the background\n")
    try:
        answers = creator.Answers(
            name=name,
            environment=environment,
            image=image,
            tag=tag,
        )
        answers.provides = creator.ask_provides()
        answers.ports = creator.ask_ports()
        answers.volumes = creator.ask_volumes()
        answers.firewall = creator.ask_firewall()
        answers.secrets = creator.ask_secrets()
        answers.start = creator.ask_start()
        creator.write_tree(tree, answers)
    except BaseException:
        creator.abort_pull(pull)
        raise
    creator.abort_pull(pull)

    creator.report_grants(name, answers)

    words = [
        "service",
        "create",
        args.name,
        "--env",
        args.environments,
        "--guided",
        "--tree",
        str(tree),
    ]
    if answers.start:
        words.append("--start")
    words.append("--plant")
    words.extend(secret.key for secret in answers.secrets)
    if os.geteuid() == 0:
        args.tree = str(tree)
        args.start = answers.start
        args.plant = [secret.key for secret in answers.secrets]
        return _create_guided_root(args)
    _become_root("create", words)
    return 0


def _create_guided_root(args) -> int:
    """The ROOT half of the guided mode: the tree is built, the service is made.

    **This half receives an already-validated request.** The questions were
    asked by the unprivileged process before `_become_root` was called, and the
    answers travel with the re-exec. Nothing is asked here except the SECRET
    VALUES, which are read at this terminal with the echo off, through the
    existing `credentials.prompt()` — never from an argument, a flag or a
    file.

    **The creator does not grant a port and does not grant a firewall rule.**
    The manifest RECORDS the request; the operator's `weedr port open` and
    `weedr firewall open` are the grant, and they are a separate act that this
    verb does not perform.

    **A narrowed caller may not plant credentials here.** `--plant` reaches
    the root-owned secret store, and `weedr secret set` is not one of the
    verbs the `guarden` account may run; refusing it here keeps the list
    whole rather than letting a flag on a granted verb grant it.
    """
    if getattr(args, "plant", None) and _caller_is_narrowed():
        raise errors.GuardenError(
            f"the {sudoers.GUARDEN_USER} account may not plant credentials through "
            f"`weedr service create --guided`; `weedr secret set` is not one of its verbs",
            errors.REJECTED_INPUT,
        )
    tree = Path(args.tree)
    if not tree.is_dir():
        raise errors.GuardenError(
            f"the tree {tree} does not exist, so there is nothing to create the service from",
            errors.HOST_NOT_AS_ASSUMED,
        )
    manifest_path = tree / manifest_mod.MANIFEST_REL
    if not manifest_path.is_file():
        env_manifests = list(tree.rglob(".guarden/service.*.yml")) + list(
            tree.rglob(".guarden/*.service.yml")
        )
        if not env_manifests:
            raise errors.GuardenError(
                f"the tree {tree} carries no {manifest_mod.MANIFEST_REL}, so there is nothing to "
                "create the service from",
                errors.HOST_NOT_AS_ASSUMED,
            )
    validation_manifest = manifest_path
    if not manifest_path.is_file():
        _envs = list(tree.rglob(".guarden/service.*.yml")) + list(
            tree.rglob(".guarden/*.service.yml")
        )
        if _envs:
            validation_manifest = _envs[0]
    config = config_mod.load()
    manifest_mod.read(validation_manifest, domain=config.domain)

    envs = [env.strip() for env in args.environments.split(",") if env.strip()] or ["production"]
    resolved = [
        names.resolve(
            f"{args.name}-{env}" if not args.name.endswith(f"-{env}") else args.name,
            list(config.tracks),
            allow_default=False,
        )
        for env in envs
    ]
    forking = [entry.name for entry in resolved if entry.track.fork_from]
    if forking and _caller_is_narrowed():
        raise errors.GuardenError(
            f"the {sudoers.GUARDEN_USER} account may not create {', '.join(forking)} from a tree: "
            f"its track forks another service's data, and a fork is root's; run this as root",
            errors.REJECTED_INPUT,
        )
    service.refuse_existing([entry.name for entry in resolved])
    now = _now()
    stage = creator.stage_tree(tree)
    try:
        source = service.Source(kind="tree", tree=stage)
        for entry in resolved:
            outcome = _create_seeded(entry, source, config, now)
            for note in outcome.notes:
                sys.stdout.write(f"{note}\n")
            sys.stdout.write(f"created {entry.name} uid {outcome.uid} from {tree}\n")
            _filter_set(entry.name)

            for key in args.plant or []:
                creator.plant_secret(entry.name, key)

            if not args.start:
                continue
            _start_guided(entry.name)
    finally:
        creator.drop_tree(stage)
    return 0


def _start_guided(name: str) -> None:
    """Start the service and run the three checks, and report them."""
    record = registry.load(name)
    if record is None:
        raise errors.GuardenError(
            f"there is no registry entry for {name}, so there is nothing to start",
            errors.HOST_NOT_AS_ASSUMED,
        )
    units_of = service.units_of(name)
    if not units_of:
        raise errors.GuardenError(
            f"{name} has no unit to start: its quadlet directory declares no container",
            errors.HOST_NOT_AS_ASSUMED,
        )
    service.ensure_owner_line(name)
    service.ensure_firewall_convergence(name)
    service.start_units(name)
    sys.stdout.write(f"started {name}\n")
    unit = units_of[0]
    container = f"{name}-{units_of[0]}"
    port = sorted(record.publication.values())
    checks = creator.verify(
        name, unit, container, port[0] if port else None, record
    )
    creator.report_checks(checks)


def _choose_template() -> str | None:
    """The template the operator picks from the installed set; `None` is an empty set.

    `None` rather than a refusal: `service.require_template` is where the
    missing-template line lives, so the verb validating its answer before it
    asks for anything and the mutator about to copy it answer the same question
    with one line and one code.
    """
    templates_dir = paths.TEMPLATES / "services"
    available = (
        sorted(entry.name for entry in templates_dir.iterdir() if entry.is_dir())
        if templates_dir.is_dir()
        else []
    )
    if not available:
        return None
    if len(available) == 1:
        return available[0]
    if not sys.stdin.isatty():
        raise errors.GuardenError(
            "create needs a terminal to answer its prompts; run it interactively",
            errors.HOST_NOT_AS_ASSUMED,
        )
    sys.stdout.write("available templates:\n")
    for i, name in enumerate(available, 1):
        sys.stdout.write(f"  {i}. {name}\n")
    try:
        choice = input("template (name or number): ").strip()
    except EOFError:
        raise errors.GuardenError(
            "create needs a terminal to answer its prompts; stdin ended before one",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    if choice.isdigit() and 1 <= int(choice) <= len(available):
        return available[int(choice) - 1]
    return choice or None


def _remove(args) -> int:
    config = config_mod.load()
    resolved = names.resolve(args.name, list(config.tracks), allow_default=False)
    lineage.take_back(resolved)
    return _removed(resolved, config, service.remove(resolved, config, _now()))


def _removed(resolved, config, lines: list[str]) -> int:
    for line in lines:
        sys.stdout.write(f"{line}\n")
    firewall.print_diff(firewall.install(config))
    cause = _sync_routes()
    _sync_dashboard()
    if _route_sync_failed(
        cause,
        f"{resolved.name} is removed, but the route and /etc/hosts sync did not converge",
    ):
        return 1
    return 0


def _purge_record(resolved):
    record = registry.load(resolved.name)
    if record is None:
        raise errors.GuardenError(
            f"{resolved.name} has no registry entry, so there is nothing to destroy",
            errors.HOST_NOT_AS_ASSUMED,
        )
    service.refuse_removal(resolved, record)
    volumes.refuse_planted(resolved.name, record)
    for volume in record.volume_list():
        where = paths.volume(resolved.name, volume.kind, volume.name)
        if where.name in servicetree.names(where.parent) and not servicetree.is_directory(where):
            raise errors.GuardenError(
                f"{where} is not a directory, so it is not a volume and nothing was destroyed",
                errors.HOST_NOT_AS_ASSUMED,
            )
    return record


def _purge_shown(resolved) -> tuple[frozenset, tuple]:
    record = _purge_record(resolved)
    sys.stdout.write(
        f"about to destroy every volume of {resolved.name}, its user, its home, its "
        f"credentials and its pins:\n"
    )
    for volume in record.volume_list():
        where = paths.volume(resolved.name, volume.kind, volume.name)
        sys.stdout.write(f"  {volume.kind} {volume.name} {where}\n")
    asides = volumes.replaced(resolved.name, record)
    for aside in asides:
        sys.stdout.write(f"  replaced earlier {aside}\n")
    if not sys.stdin.isatty():
        raise errors.GuardenError(
            "weedr service purge needs a terminal to confirm at, and stdin is not one",
            errors.HOST_NOT_AS_ASSUMED,
        )
    shown = frozenset((volume.kind, volume.name) for volume in record.volume_list())
    return shown, tuple(asides)


def _purge_service(resolved, shown) -> list[str]:
    record = _purge_record(resolved)
    asides = volumes.replaced(resolved.name, record)
    current = frozenset((volume.kind, volume.name) for volume in record.volume_list())
    if current != shown[0] or tuple(asides) != shown[1]:
        raise errors.GuardenError(
            f"the volumes of {resolved.name} changed since they were shown, so nothing was "
            f"destroyed; run the purge again",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return service.purge(resolved, record, asides)


def _purge(args) -> int:
    config = config_mod.load()
    resolved = names.resolve(args.name, list(config.tracks), allow_default=False)
    if resolved.ref:
        raise errors.GuardenError(
            f"{resolved.name}/{resolved.ref} is an instance, and an instance's volumes are "
            f"the service's data, so purging one would destroy it"
        )
    if registry.load(resolved.name) is None:
        _removed(resolved, config, [])
    lineage.take_back(resolved)
    shown = _purge_shown(resolved)
    try:
        answer = input(f"type {resolved.name} to destroy every volume of it: ")
    except EOFError:
        raise errors.GuardenError(
            f"purge of {resolved.name} was not confirmed: stdin ended before the service "
            f"name was typed",
            errors.REJECTED_INPUT,
        ) from None
    if answer != resolved.name:
        raise errors.GuardenError(
            f"purge of {resolved.name} was not confirmed: type the full service name "
            f"exactly to destroy its volumes",
            errors.REJECTED_INPUT,
        )
    with conf.lock(f"record-{resolved.name}"):
        lines = _purge_service(resolved, shown)
    return _removed(resolved, config, lines)


def _list(args) -> int:
    listing = report.build()
    sys.stdout.write(report.as_json(listing) + "\n" if args.json else report.as_text(listing))
    return 0


def _record_for(name: str):
    record = registry.load(name)
    if record is None:
        raise errors.GuardenError(
            f"{name} has no registry entry, so there is nothing to ask about",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return record


def _plant_tail(name: str, verdict: gate.Verdict) -> str:
    """The sentence that tells an operator what to plant, or nothing to plant.

    One command per key, because `weedr secret set` takes one key and a comma-joined
    list would be a command that does not parse. A composed credential is guarden's
    to write, so it is the start that restores it.
    """
    tail = ""
    if verdict.unsatisfied:
        commands = " then ".join(
            f"`weedr secret set {name} {key}`" for key in verdict.unsatisfied)
        tail = f"; {commands} plants it, and this verb re-checks"
    if verdict.uncomposed:
        tail += f"; `weedr service start {name}` composes {', '.join(verdict.uncomposed)} again"
    return tail


def _refuse_unplanted(name: str, verdict: gate.Verdict) -> None:
    """Refuse a start whose units ask for a credential nothing planted, on either track.

    The podman secret does not exist, so the container cannot be created: the host is
    not in the state the request assumed and the answer is exit `1` (spec 1.2, §6.6).
    One line, and it names every key and the command that plants each.
    """
    if not verdict.unsatisfied and not verdict.uncomposed:
        return
    keys = ", ".join([*verdict.unsatisfied, *verdict.uncomposed])
    raise errors.GuardenError(
        f"{name} cannot start: the unit asks for {keys} and no value is planted for it"
        f"{_plant_tail(name, verdict)}",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _gate(args) -> int:
    """Evaluate and record, and change nothing else (spec 6.6 step 3).

    It is a mutator verb because the blobs and the store are inside `0700` trees
    only root can read, and it is on the `guarden` sudoers rule precisely because
    it is safe: a wrong verdict recorded here cannot start anything, because
    `weedr service start` re-evaluates every time.
    """
    config = config_mod.load()
    resolved = names.resolve(args.name, list(config.tracks), allow_default=False)
    if resolved.ref:
        raise errors.GuardenError(
            f"the gate verdict is per SERVICE, because every instance of {resolved.name} shares "
            f"the service's one secret store; weedr service gate takes no /<ref>"
        )
    record = _record_for(resolved.name)
    now = _now()
    verdict = gate.evaluate(
        resolved.name, gate.schema_for(resolved.name, record.app), resolved.track.gated, now,
        edges.url_keys(record),
    )
    gate.write(record, verdict, now)
    for warning in verdict.warnings:
        sys.stderr.write(f"{warning}\n")
    if verdict.state == gate.BLOCKED:
        raise errors.GuardenError(
            f"{resolved.name} is on the gated track {resolved.track.name!r} and cannot start: "
            f"{verdict.reason}{_plant_tail(resolved.name, verdict)}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    sys.stdout.write(f"{resolved.name} gate {verdict.state}\n")
    return 0


def _start_verdict(
    resolved, record, now: str, leaving: Collection[Path] = ()
) -> gate.Verdict:
    """The gate's answer for a start, asked again once a missing URL is composed: the
    record and the planted password are all that takes.

    Every blob the units ask for goes into the service's podman store first, so the
    containers of this start are created with the values the gate has judged, however a
    blob got there. A blob no unit asks for cannot stop the start.
    """
    for key in gate.unit_requests(resolved.name, leaving):
        with conf.lock("creds"):
            credentials.store(resolved.name, key)

    def ask() -> gate.Verdict:
        return gate.evaluate(
            resolved.name, gate.schema_for(resolved.name, record.app), resolved.track.gated,
            now, edges.url_keys(record), leaving,
        )

    verdict = ask()
    if not verdict.uncomposed:
        return verdict
    with conf.lock(f"record-{resolved.name}"):
        edges.compose_urls(_record_for(resolved.name))
    return ask()


def _refuse_unstartable(resolved, record, leaving: Collection[Path] = ()) -> None:
    """Record the gate's answer for a start, and refuse one whose credentials are not there."""
    now = _now()
    verdict = _start_verdict(resolved, record, now, leaving)
    gate.write(record, verdict, now)
    for warning in verdict.warnings:
        sys.stderr.write(f"{warning}\n")
    if verdict.state == gate.BLOCKED:
        service.autostart(resolved.name, resolved.escaped_ref, [])
        raise errors.GuardenError(
            f"{resolved.name} cannot start: {verdict.reason}"
            f"{_plant_tail(resolved.name, verdict)}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    _refuse_unplanted(resolved.name, verdict)


def _start(args) -> int:
    """The gate is re-evaluated here every time, so an operator who planted the
    credential and ran this starts the service with no second push (spec 6.6)."""
    config = config_mod.load()
    resolved = names.resolve(args.name, list(config.tracks), allow_default=False)
    lineage.take_back(resolved)
    record = _record_for(resolved.name)
    service.refuse_unseeded(record, resolved.escaped_ref)
    _refuse_slot_start(resolved, record)
    _refuse_unstartable(resolved, record)
    if not service.units_of(resolved.name, resolved.escaped_ref):
        directory = service.units_dir(resolved.name, resolved.escaped_ref)
        raise errors.GuardenError(
            f"{resolved.name} has no unit to start: {directory} declares no container, so "
            "nothing was installed for it and there is nothing that could be running",
            errors.HOST_NOT_AS_ASSUMED,
        )
    service.refuse_legacy_volumes(resolved.name, resolved.escaped_ref)
    with conf.lock(f"record-{resolved.name}"):
        current = _record_for(resolved.name)
        if resolved.ref:
            previews.instance_of(resolved, current)
        service.ensure_volumes(resolved.name, current, resolved.track, resolved.escaped_ref)
    _adopt(resolved.name, resolved.escaped_ref, _waiting(resolved, current))
    for warning in service.converge_edges(resolved.name, resolved.escaped_ref):
        sys.stderr.write(f"{warning}\n")
    service.ensure_owner_line(resolved.name, resolved.escaped_ref)
    service.ensure_firewall_convergence(resolved.name, resolved.escaped_ref)
    if record.owner_image:
        service.warn_root_magic(resolved.name, record, record.owner_image)
    service.start_units(resolved.name, resolved.escaped_ref)
    sys.stdout.write(f"started {resolved.name}\n")
    return 0


def _refuse_slot_start(resolved, record, verb: str = "start") -> None:
    """A bare `<name>` on an instance track names no instance, and is refused.

    An instance track holds one service per workload and one INSTANCE per ref
    (spec 5.2). A name with no `/<ref>` therefore names the SLOT — and the slot
    of an instance track holds no unit of its own: every render on that track
    is an instance's, and the slot's own quadlet directory holds only the
    entries the search path needs (`<unit>-<escaped-ref>`, one per instance).

    So a bare start on such a track had two ways to go wrong, and both were
    live at once (review r2, finding F3):

    - the "has no unit to start" guard read the SLOT's directory, which holds
      those per-instance entries, so it passed and the start went on;
    - `start_units(name, None)` then iterated that same directory and started
      **every instance**, and keep-id's `ensure_owner_line` first re-rendered
      the SLOT — a render that has no business existing on an instance track —
      into it as `web.container`, which the start then started too.

    A fan-out that starts every preview, plus a phantom unit nobody declared,
    is not a start. The refusal names the instances, so the operator is told
    which ones to name — the same shape as the refusal `weedr service remove
    <name>` gives while instances exist (spec 5.3).

    Exit `2`: the argument named something the track does not have, and it is
    rejected input rather than a host that is not in the expected state
    (spec 1.2).
    """
    if resolved.ref or resolved.track.kind != "instance":
        return
    live = ", ".join(
        instance.ref for _, instance in sorted(record.instances.items())
    )
    raise errors.GuardenError(
        f"the track {resolved.track.name!r} is kind = \"instance\", so every {verb} names "
        f"one instance: {resolved.name}/<ref>"
        + (f" (the instances are: {live})" if live else ""),
        errors.REJECTED_INPUT,
    )


def _restart(args) -> int:
    """Stop a service's units and start them again.

    **A restart is a stop and a start, and it is BOTH of them.** The two
    refusals the halves make are the restart's refusals: a bare `<name>` on an
    instance track names the SLOT, and the slot holds no unit of its own — so
    the refusal that stops the start from fanning out to every instance also
    stops the restart from stopping every instance, and every refusal runs
    before the stop so a restart never leaves a service down when it was refused.

    The gate is re-evaluated on the way in, exactly as `start` does, because a
    restart after planting a credential is the operator's way of saying "now it
    can start" — and a restart that re-evaluated nothing would refuse a
    service whose credential has since been planted. It is asked **before** the
    stop for the same reason `start` asks: a blocked gate leaves a running
    container untouched (spec 6.6), and a restart that stopped first and refused
    after would take the service down on its way to saying no.

    The verb was advertised in the table, in `--help` and in the spec, and had
    no handler at all: every invocation fell to `cli.pending` and answered
    "not implemented". An advertised verb that does not exist is worse than an
    absent one, because the operator is told it exists.
    """
    config = config_mod.load()
    resolved = names.resolve(args.name, list(config.tracks), allow_default=False)
    lineage.take_back(resolved)
    record = _record_for(resolved.name)
    _refuse_slot_start(resolved, record, "restart")
    service.refuse_unseeded(record, resolved.escaped_ref)
    _refuse_unstartable(resolved, record)
    waiting = _waiting(resolved, record)
    service.refuse_installed_users(resolved.name, record, resolved.escaped_ref, waiting)
    _adopt(resolved.name, resolved.escaped_ref, waiting)
    service.stop_units(resolved.name, resolved.escaped_ref)
    for warning in service.converge_edges(resolved.name, resolved.escaped_ref):
        sys.stderr.write(f"{warning}\n")
    service.ensure_owner_line(resolved.name, resolved.escaped_ref)
    if record.owner_image:
        service.warn_root_magic(resolved.name, record, record.owner_image)
    service.start_units(resolved.name, resolved.escaped_ref)
    sys.stdout.write(f"restarted {resolved.name}\n")
    return 0


def _stop(args) -> int:
    """Stop a service's units, and say what it was asked to stop.

    The deploy order stops between the gate and the install, so this
    is the verb that half of it calls; `service.remove` and the fork reach the
    same function rather than a second stop path.

    A bare `<name>` on an instance track names the SLOT, and the slot holds no
    unit of its own — so a stop that went on would iterate the slot's quadlet
    directory and stop EVERY instance, which is a fan-out, not a stop. The
    same refusal the start gives (spec 5.2) applies here.
    """
    config = config_mod.load()
    resolved = names.resolve(args.name, list(config.tracks), allow_default=False)
    record = registry.load(resolved.name)
    if record is not None:
        _refuse_slot_start(resolved, record, "stop")
    service.stop_units(resolved.name, resolved.escaped_ref)
    service.autostart(resolved.name, resolved.escaped_ref, [])
    sys.stdout.write(f"stopped {resolved.name}\n")
    return 0


def _build(args) -> int:
    """`podman build` as the service user, from a confined source tree.

    The image references and recipes are the manifest's `build:` entries: a
    container, its `image:`, the Containerfile and context inside the service's
    tree, and the build args (the market among them). The tree is the service's
    home by default, or -- for a deploy -- the poke tree named by
    `--from poke <project>@<sha>`, which is confined to `paths.STAGING` and to
    the service's own project. `furrow` passes it because it builds BEFORE it
    installs the new tree into the home; building the home would build the
    previous deploy.

    The build runs on a copy of the tree under the service's home, never on the
    staged tree itself: guarden writes its ignore exclusion into the context,
    and the staged tree belongs to `hose`. Every image is built to a candidate
    tag first, so a failure on the third image leaves all `:latest` tags and running
    containers as they were. A build by hand gives the declared references their new
    images once every build succeeded and every image's user could be read. A
    deploy's images wait under `images.deploy_tag` for the install that stops the
    units, or for the first start of one that was installed behind a blocked gate.
    """
    config = config_mod.load()
    resolved = names.resolve(args.name, list(config.tracks), allow_default=False)
    record = registry.load(resolved.name)
    if record is None:
        raise errors.GuardenError(
            f"{resolved.name} has no registry entry, so there is nothing to build",
            errors.HOST_NOT_AS_ASSUMED,
        )

    home = paths.service_home(resolved.name)
    if not home.is_dir():
        raise errors.GuardenError(
            f"{resolved.name} has no home at {home}, so there is no tree to build",
            errors.HOST_NOT_AS_ASSUMED,
        )

    tree = home
    from_arg = getattr(args, "from_", None)
    if from_arg:
        kind, source = from_arg
        if kind != "poke":
            raise errors.GuardenError(
                f"build --from takes `poke`, not {kind!r}; a build has one confined source",
                errors.REJECTED_INPUT,
            )
        project, separator, sha = source.partition("@")
        if not separator or not sha:
            raise errors.GuardenError(
                f"build --from poke needs <project>@<sha>, not {source!r}",
                errors.REJECTED_INPUT,
            )
        if project != record.project:
            raise errors.GuardenError(
                f"{resolved.name} belongs to project {record.project!r}, and the staged "
                f"tree names {project!r}",
                errors.REJECTED_INPUT,
            )
        root = paths.STAGING.resolve()
        candidate = paths.STAGING / project / sha
        try:
            tree = candidate.resolve(strict=True)
        except FileNotFoundError:
            raise errors.GuardenError(
                f"the staged tree {candidate} does not exist",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
        if root not in tree.parents or tree.parent != (paths.STAGING / project).resolve():
            raise errors.GuardenError(
                f"the staged tree {tree} is not one project's own staging directory under "
                f"{root}",
                errors.HOST_NOT_AS_ASSUMED,
            )

        # The path as root names it, so that every level under STAGING is opened as itself.
        tree = paths.STAGING / tree.relative_to(root)

    from guarden import service as _service_mod

    base = tree.joinpath(*record.app.split("/")) if record.app else tree
    manifest_path = _service_mod._manifest_in(base, record.environment)
    manifest = manifest_mod.read(manifest_path, domain=config.domain)
    source = render.declared_source(base, manifest)
    render.check_containers(manifest, source)

    def accept(candidates: dict[str, str]) -> None:
        named = {
            container: images_mod.declared_or_built(base, resolved.name, container)
            for container in source.containers()
        }
        _service_mod.refuse_image_users(resolved.name, record, source.units, named, candidates)

    ref = resolved.escaped_ref

    def take(candidates: dict[str, str]) -> None:
        if not from_arg:
            _adopt(resolved.name, ref, candidates)
            return
        built_from = _service_mod._source_hash(tree, tuple(manifest.config_files))
        _retag(resolved.name, {
            images_mod.deploy_tag(image, ref, built_from): candidate
            for image, candidate in candidates.items()
        })

    if manifest.build:
        built = _build_declared(base, home, resolved.name, manifest.build, accept, take, ref)
    elif from_arg:
        root_recipe = base / "Containerfile"
        if not root_recipe.is_file():
            raise errors.GuardenError(
                "the staged tree declares no build: entries and no Containerfile, so there "
                "is nothing to build from it",
                errors.HOST_NOT_AS_ASSUMED,
            )
        entries = [
            manifest_mod.Build(
                container=container,
                dockerfile="Containerfile",
                context=".",
                image=images_mod.declared_or_built(base, resolved.name, container),
            )
            for container in source.containers()
        ]
        built = _build_declared(base, home, resolved.name, entries, accept, take, ref)
    else:
        built = []
        app_dir = paths.app_home(resolved.name, record.app)
        for container in source.containers():
            built.extend(_build_container(home, app_dir, resolved.name, container))
        _took_effect(resolved.name, ref, built)

    if not built:
        raise errors.GuardenError(
            f"{resolved.name} has no unit source with a build instruction, so there is "
            f"nothing to build",
            errors.HOST_NOT_AS_ASSUMED,
        )

    for ref in built:
        sys.stdout.write(f"{ref}\n")
    return 0


CANDIDATE_TAG = re.compile(r":candidate-(\d+)(?:-(\d+)(?:-.+)?)?$")


def _candidate(reference: str) -> str:
    name, _, tag = images_mod.full(reference).rpartition(":")
    return f"{name}:candidate-{os.getpid()}-{tool.began(os.getpid())}-{tag}"


def _drop_leftover_candidates(service: str, escaped_ref: str | None) -> None:
    """The tags of builds that were killed: the process each one names is gone. A tag
    from before the start time was part of it names its process by the pid alone. And
    those of deploys that were refused or cut off, and of previews that are gone; what
    this deployment has installed keeps the images it waits to start with."""

    def runs(pid: str, began: str | None) -> bool:
        now = tool.began(int(pid))
        return now is not None and began in (None, str(now))

    tags = images_mod.held(service)
    record = _record_for(service)
    installed = {
        images_mod.deployment_key(ref): record.deployment(ref)
        for ref in (None, *record.instances)
    }
    own = images_mod.deployment_key(escaped_ref)

    def left_over(tag: str) -> bool:
        if found := images_mod.DEPLOY_TAG.match(tag):
            held = installed.get(found[2])
            return held is None or (
                found[2] == own and (held.source_hash or "")[:16] != found[3]
            )
        found = CANDIDATE_TAG.search(tag)
        return bool(found) and not runs(*found.groups())

    _drop_candidates(service, [tag for tag in tags if left_over(tag)])


def _drop_candidates(service: str, tags: list[str]) -> None:
    """Untagged and not removed: a container may still run what a tag names."""
    home = paths.service_home(service)
    for tag in tags:
        result = tool.call(tool.runuser_as(service, "podman", "untag", tag, tag), cwd=home)
        if not result.ok:
            detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
            sys.stderr.write(errors.warn(f"build {service}: {tag} stays: {detail}") + "\n")


def _image_id(service: str, reference: str, home: Path) -> str:
    """The image ID a reference holds now, or "" when nothing holds it."""
    result = tool.call(
        tool.runuser_as(
            service, "podman", "image", "inspect", "--format", "{{.ID}}", reference
        ),
        cwd=home,
    )
    return result.stdout.strip() if result.ok else ""


def _build_declared(
    tree: Path,
    home: Path,
    service: str,
    entries: list[manifest_mod.Build],
    accept: Callable[[dict[str, str]], None],
    take: Callable[[dict[str, str]], None],
    escaped_ref: str | None,
) -> list[str]:
    """Build each manifest `build:` entry from a scratch copy of the tree.

    `accept` is given each image and its candidate, and raises to keep the old images.
    `take` is given the same next: the candidate tags go when it returns.
    """
    from guarden import service as _service_mod

    scratch = home / f".build-context-{os.getpid()}"

    def host_owned(relative: Path) -> bool:
        return len(relative.parts) == 1 and (
            relative.name in (".local", ".config") or relative.name.startswith(".build-context")
        )

    def drop_scratch() -> None:
        with suppress(errors.GuardenError):
            servicetree.remove(scratch)

    _drop_leftover_candidates(service, escaped_ref)
    servicetree.remove(scratch)
    try:
        servicetree.copy(tree, scratch, users.passwd_entries()[service], skip=host_owned)
        confined = scratch.resolve()
        for root, directories, files in os.walk(scratch):
            for name in directories + files:
                item = Path(root) / name
                if item.is_symlink():
                    try:
                        target = item.resolve()
                    except (OSError, RuntimeError):
                        raise errors.GuardenError(
                            f"build {service}: the link {item} cannot be resolved",
                            errors.HOST_NOT_AS_ASSUMED,
                        ) from None
                    if target != confined and confined not in target.parents:
                        raise errors.GuardenError(
                            f"build {service}: the link {item} points outside the build context",
                            errors.HOST_NOT_AS_ASSUMED,
                        )
    except BaseException:
        drop_scratch()
        raise
    built: list[tuple[str, str]] = []
    try:
        for entry in entries:
            context = scratch / entry.context
            dockerfile = (context / entry.dockerfile).resolve()
            if context.resolve() not in dockerfile.parents or not dockerfile.is_file():
                raise errors.GuardenError(
                    f"build {service}: {entry.dockerfile!r} is not a file inside "
                    f"{entry.context!r}",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            _service_mod.write_build_exclusions(context, (0, 0))
            candidate = _candidate(entry.image)
            argv = ["build", "--tag", candidate, "-f", str(dockerfile)]
            for key, value in sorted(entry.args.items()):
                argv += ["--build-arg", f"{key}={value}"]
            argv.append(".")
            with servicetree.directory(context) as held:
                result = tool.call(
                    tool.runuser_as(service, "podman", *argv), cwd=held, limit=tool.LONG_LIMIT
                )
            if not result.ok:
                detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
                raise errors.GuardenError(
                    f"build {service}: podman build exited {result.returncode}: {detail}",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            built.append((entry.image, candidate))
        accept(dict(built))
        take(dict(built))
    finally:
        drop_scratch()
        _drop_candidates(service, [candidate for _, candidate in built])
    return [image for image, _ in built]


def _retag(service: str, images: dict[str, str]) -> None:
    """Give each reference the image that its candidate tag holds, or change none."""
    home = paths.service_home(service)
    previous = {image: _image_id(service, image, home) for image in images}
    retagged: list[str] = []
    try:
        for image, candidate in images.items():
            result = tool.call(
                tool.runuser_as(service, "podman", "tag", candidate, image), cwd=home
            )
            if not result.ok:
                detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
                raise errors.GuardenError(
                    f"{service}: podman tag exited {result.returncode}: {detail}",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            retagged.append(image)
    except errors.GuardenError:
        for image in retagged:
            before = previous.get(image)
            undo = ("tag", before, image) if before else ("untag", image, image)
            try:
                tool.run(tool.runuser_as(service, "podman", *undo), cwd=home)
            except (errors.GuardenError, OSError) as exc:
                sys.stderr.write(errors.warn(
                    f"{service}: {image} could not be put back: {errors.oneline(str(exc))}"
                ) + "\n")
        raise


def _adopt(service: str, escaped_ref: str | None, images: dict[str, str]) -> None:
    """Let new images take effect: the references name them from here on."""
    if not images:
        return
    with conf.lock(f"record-{service}"):
        _retag(service, images)
    _took_effect(service, escaped_ref, list(images))


def _took_effect(service: str, escaped_ref: str | None, references: list[str]) -> None:
    """The references name new images: what was read from the old ones goes, and so does
    what still waits for this deployment, which is older."""
    _invalidate_owner(service, references)
    own = images_mod.deployment_key(escaped_ref)
    _drop_candidates(service, [
        tag for tag in images_mod.held(service)
        if (found := images_mod.DEPLOY_TAG.match(tag)) and found[2] == own
    ])


def _waiting(resolved, record) -> dict[str, str]:
    """The images of the installed version that wait for its first start. An install that
    was refused has recorded no tree, so its images are never among them."""
    held = record.deployment(resolved.escaped_ref)
    if held is None or not held.source_hash:
        return {}
    return images_mod.waiting(
        images_mod.held(resolved.name), resolved.escaped_ref, held.source_hash
    )


def _build_container(home: Path, app_dir: Path, service: str, container: str) -> list[str]:
    """Build one container's image, returning the tagged references."""
    context_file = next(
        (
            app_dir / name
            for name in ("Containerfile", "Dockerfile")
            if (app_dir / name).is_file()
        ),
        None,
    )
    if context_file is None:
        return []
    image_ref = images_mod.declared_or_built(app_dir, service, container)
    from guarden import service as _service_mod
    _service_mod.write_build_exclusions(home, (0, 0))
    podman = tool.runuser_as(
        service,
        "podman",
        "build",
        "--tag",
        image_ref,
        "-f",
        str(context_file),
        ".",
    )
    with servicetree.directory(home) as held:
        result = tool.call(podman, cwd=held, limit=tool.LONG_LIMIT)
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        raise errors.GuardenError(
            f"build {service}: podman build exited {result.returncode}: {detail}",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return [image_ref]


def _invalidate_owner(name: str, references: list[str]) -> None:
    """Take the probe's answer away from a rebuilt image, so the next start is
    the probe's condition again for the units that name it.

    `owner_image` records the REFERENCE and the build re-tags it, which is
    why the reference is not an anchor: whatever the record holds for one of
    `references` was read from the image that tag used to point at. Under the
    registry lock and re-read inside it, the way every other registry writer
    does it (spec 3.5) — a start probing this record must not have its answer
    overwritten by a copy read before the build finished.

    Two shapes, matching what the record holds. The scalar anchor goes whole:
    `owner_uid`, `owner_gid` and `owner_image` are ONE answer, and a record
    missing the uid is the probe's condition for every image. A per-unit entry
    goes only for the image it names, so a service whose other unit names an
    untouched image keeps that pair — and the probe's plan then asks for the
    rebuilt one alone.
    """
    with conf.lock(f"record-{name}", "registry"):
        record = registry.load(name)
        if record is None:
            return
        stale = {images_mod.full(reference) for reference in references}
        touched = False
        if record.owner_image and images_mod.full(record.owner_image) in stale:
            record.owner_uid = None
            record.owner_gid = None
            record.owner_image = None
            touched = True
        for stem, entry in list(record.owner_units.items()):
            if images_mod.full(entry.image) in stale:
                del record.owner_units[stem]
                touched = True
        if touched:
            registry.save(record, (0, users.group_id(service.GUARDEN_GROUP)))


def _refuse_composed(record, key: str) -> None:
    derived = edges.url_keys(record)
    if key in derived:
        raise errors.GuardenError(
            f"{key} of {record.service} is composed by guarden from {derived[key]} and the "
            f"edge's publication, so a value set here would be replaced; set {derived[key]} "
            f"instead"
        )


def _secret_set(args) -> int:
    key = credentials.validate_key(args.key)
    names.validate(args.name)
    _refuse_composed(_record_for(args.name), key)
    stored = credentials.prompt(f"{args.name} {key}")
    if not stored:
        raise errors.GuardenError(
            f"nothing was typed for {key} of {args.name}, so there is nothing to encrypt"
        )
    with conf.lock(f"record-{args.name}", "creds"):
        record = _record_for(args.name)
        _refuse_composed(record, key)
        if key in edges.password_keys(record) and edges.unquotable(stored):
            raise errors.GuardenError(
                f"{key} of {args.name} is a database password, and what was typed has a line "
                f"break or a NUL in it"
            )
        blob = credentials.plant(args.name, key, stored)
        if key in edges.url_keys(record).values():
            edges.compose_held(record)
    sys.stdout.write(f"planted {key} of {args.name} in {blob}\n")
    credentials.ask_materialiser(args.name, key, blob)
    return 0


def _secret_list(args) -> int:
    """Names and booleans, and never a value (spec 1.2, 6.2)."""
    names.validate(args.name)
    record = _record_for(args.name)
    schema = gate.schema_for(args.name, record.app)
    declared = {key.name: key for key in schema.keys}
    derived = edges.url_keys(record)
    wanted = list(dict.fromkeys([*declared, *credentials.keys(args.name)]))
    secrets = []
    for key_name in sorted(wanted):
        stored = credentials.value(args.name, key_name)
        key = declared.get(key_name)
        is_example = bool(
            stored is not None
            and key is not None
            and credentials.placeholder(key, stored)
        )
        secrets.append(
            {
                "name": key_name,
                "set": stored is not None,
                "source": (
                    "derived" if key_name in derived
                    else "generated" if key_name in record.generated
                    else "planted"
                ),
                "example": is_example,
            }
        )
    if args.json:
        sys.stdout.write(json.dumps({"secrets": secrets}, separators=(",", ":")) + "\n")
        return 0
    if not secrets:
        sys.stdout.write("no credentials declared\n")
        return 0
    for entry in secrets:
        state = "set" if entry["set"] else "not set"
        marks = [entry["source"]]
        if entry["example"]:
            marks.append("still the example")
        sys.stdout.write(f"{entry['name']}\t{state}\t{', '.join(marks)}\n")
    return 0


def _secret_materialise(args) -> int:
    for line in credentials.materialise(args.name):
        sys.stdout.write(f"{line}\n")
    return 0


def _port_open(args) -> int:
    return ports.open_port(args.name, args.public_port)


def _port_close(args) -> int:
    return ports.close_port(args.name, args.public_port)


def _port_list(args) -> int:
    return ports.list_ports(args.json)


def _tcp_open(args) -> int:
    previous = overrides.load(args.name).tcp_routes.get(args.label)
    rc = tcproute.open_route(args.name, args.label, args.entrypoint)
    if rc != 0:
        return rc
    cause = _sync_routes()
    if cause == ROUTE_SYNC_ROOTS_FAILED:
        tcproute.restore_route(args.name, args.label, previous)
        firewall.print_diff(firewall.install(config_mod.load()))
        sys.stderr.write(
            errors.warn(
                f"roots sync failed, so the TCP claim for {args.name} {args.label} was "
                f"rolled back rather than leaving a public DNAT with no matching router"
            )
            + "\n"
        )
        return 1
    if cause == ROUTE_SYNC_HOSTS_FAILED:
        firewall.print_diff(firewall.install(config_mod.load()))
        sys.stderr.write(
            errors.warn(
                f"hosts sync failed, so the TCP claim for {args.name} {args.label} is kept "
                f"and the host /etc/hosts fence is stale"
            )
            + "\n"
        )
        return 1
    firewall.print_diff(firewall.install(config_mod.load()))
    return 0


def _tcp_close(args) -> int:
    rc = tcproute.close_route(args.name, args.label)
    if rc == 0:
        firewall.print_diff(firewall.install(config_mod.load()))
        cause = _sync_routes()
        if _route_sync_failed(
            cause,
            f"{args.name} {args.label}: the TCP claim was released but the route and "
            f"/etc/hosts sync did not converge",
        ):
            return 1
    return rc


def _tcp_list(args) -> int:
    return tcproute.list_routes(args.json)


def _snapshot(args) -> int:
    now = _now()
    if args.all and args.name:
        raise errors.GuardenError(
            "`weedr service snapshot` takes a service or `--all`, and not both: `--all` is "
            "every service, so naming one of them would be a service the caller has to "
            "believe was excluded"
        )
    if args.all:
        services = registry.names()
    elif args.name:
        resolved = names.resolve(
            args.name, list(config_mod.load().tracks), allow_default=False
        )
        if registry.load(resolved.name) is None:
            raise errors.GuardenError(
                f"{resolved.name} has no registry entry, so there is nothing to snapshot",
                errors.HOST_NOT_AS_ASSUMED,
            )
        services = [resolved.name]
    else:
        raise errors.GuardenError(
            "`weedr service snapshot` takes a service or `--all`; the nightly timer uses "
            "`--all` and a script that means one service should name it"
        )
    lines, failed = lineage.snapshot_services(services, now)
    for line in lines:
        sys.stdout.write(f"{line}\n")
    return 1 if failed else 0


def _fork(args) -> int:
    config = config_mod.load()
    resolved = names.resolve(args.name, list(config.tracks), allow_default=False)
    if args.from_service:
        source = lineage.parse_source(args.from_service)
    else:
        source = lineage.lineage_of(resolved)
    for line in lineage.fork(resolved, source, _now()):
        sys.stdout.write(f"{line}\n")
    cause = _sync_routes()
    _sync_dashboard()
    if _route_sync_failed(
        cause,
        f"{resolved.name}: the route and /etc/hosts sync did not converge",
        tolerated=ROUTE_SYNC_ROOTS_FAILED,
    ):
        return 1
    return 0


def _rollback(args) -> int:
    config = config_mod.load()
    resolved = names.resolve(args.name, list(config.tracks), allow_default=False)
    when = snapper.moment_of(args.when)
    if when is None:
        raise errors.GuardenError(
            f"--to {args.when!r} is not a time. A snapshot number never names a set, because "
            f"a service with several state volumes has a different number in each "
            f"configuration; a time does."
        )
    for line in lineage.rollback(resolved, when, _now()):
        sys.stdout.write(f"{line}\n")
    cause = _sync_routes()
    _sync_dashboard()
    if _route_sync_failed(
        cause,
        f"{resolved.name}: the route and /etc/hosts sync did not converge",
        tolerated=ROUTE_SYNC_ROOTS_FAILED,
    ):
        return 1
    return 0


def _immutable(args) -> int:
    snapshot = snapshotid.parse(args.id)
    if not args.reason.strip():
        raise errors.GuardenError(
            "the reason is what makes an escalation findable a year later, and an empty one "
            "is not a reason"
        )
    sys.stdout.write(f"{lineage.immutable(snapshot, args.reason)}\n")
    return 0


def _mutable(args) -> int:
    snapshot = snapshotid.parse(args.id)
    sys.stdout.write(f"{lineage.mutable(snapshot)}\n")
    return 0


def _pin_sync(args) -> int:
    lines, failed = reconcile.run()
    for line in lines:
        sys.stdout.write(f"{line}\n")
    return 1 if failed else 0




def _clone_snapshot(args) -> int:
    snapshot = snapshotid.parse(args.id)
    config = config_mod.load()
    for line in clone.snapshot(snapshot, args.as_name, list(config.tracks)):
        sys.stdout.write(f"{line}\n")
    return 0


def _clone_remove(args) -> int:
    config = config_mod.load()
    for line in clone.remove(args.name, args.as_name, list(config.tracks)):
        sys.stdout.write(f"{line}\n")
    return 0


def _clone_dump(args) -> int:
    config = config_mod.load()
    source = None
    if args.source is not None:
        name, separator, container = args.source.partition(":")
        if not separator or not name.strip() or not container.strip():
            raise errors.GuardenError(
                f"--from is {args.source!r}, and it is `<service>:<container>`: the service whose "
                f"podman store the container lives in, and the container's name",
                errors.REJECTED_INPUT,
            )
        source = (name.strip(), container.strip())
    for line in clone.dump(args.name, args.database, args.out, source, list(config.tracks)):
        sys.stdout.write(f"{line}\n")
    return 0


def _clone_transform(args) -> int:
    config = config_mod.load()
    for line in clone.transform(args.name, args.source, args.out, list(config.tracks)):
        sys.stdout.write(f"{line}\n")
    return 0


def _clone_load(args) -> int:
    config = config_mod.load()
    for line in clone.load(args.name, args.database, args.source, list(config.tracks)):
        sys.stdout.write(f"{line}\n")
    return 0


def _share_issue(args) -> int:
    """Record one issuance. Every refusal happens before anything is written."""
    config = config_mod.load()
    now = int(time.time())
    issuance = share_mod.issue(args.name, args.email, args.until, config, now)
    sys.stdout.write(
        f"issued {issuance.id} for {issuance.email} until "
        f"{share_mod.rfc3339(issuance.deadline)}\n"
    )
    for host in issuance.hosts:
        sys.stdout.write(f"  {host}\n")
    sys.stdout.write(
        "the vendor's policy is a projection of this record; `weedr share reconcile` puts it "
        "in force\n"
    )
    return 0


def _share_revoke(args) -> int:
    issuance, changed = share_mod.revoke(args.id, int(time.time()))
    if issuance is None:
        raise errors.GuardenError(
            f"there is no issuance {args.id!r}; `weedr share list` names the ones this host holds",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if not changed:
        sys.stdout.write(f"{issuance.id} was already revoked\n")
        return 0
    sys.stdout.write(f"revoked {issuance.id} for {issuance.email}\n")
    sys.stdout.write("`weedr share reconcile` removes the address from the vendor's policy\n")
    return 0


def _share_list(args) -> int:
    now = int(time.time())
    entries = share_mod.listing(share_mod.load_all(), now)
    if args.json:
        sys.stdout.write(json.dumps({"issuances": entries}, separators=(",", ":")) + "\n")
        return 0
    if not entries:
        sys.stdout.write("no issuances; nothing has been granted access to a tunnel route\n")
        return 0
    for entry in entries:
        hosts = ", ".join(entry["hosts"])
        sys.stdout.write(
            f"{entry['id']}  {entry['state']}  {entry['email']}  {hosts}  "
            f"until {entry['deadline']}\n"
        )
    return 0


def _share_reconcile(args) -> int:
    del args
    config = config_mod.load()
    code, out, warnings = share_mod.reconcile(config, int(time.time()))
    for line in out:
        sys.stdout.write(f"{line}\n")
    for line in warnings:
        sys.stderr.write(f"{line}\n")
    return code


def _module_list(args) -> int:
    config = config_mod.load()
    listing = modules.listing(config)
    if args.json:
        sys.stdout.write(json.dumps(listing, separators=(",", ":")) + "\n")
        return 0
    sys.stdout.write(f"enabled   {', '.join(listing['enabled']) or 'none'}\n")
    sys.stdout.write(f"available {', '.join(listing['available']) or 'none'}\n")
    return 0


def _module_add(args) -> int:
    config = config_mod.load()
    module = modules.read(args.name)
    _requirements(module, config)
    if module.name == "cloudflared" and not config.tunnel_domain:
        raise errors.GuardenError(
            "tunnel_domain is empty in [ingress], so the tunnel is not configured; "
            "set it to the zone delegated to the tunnel's provider before adding "
            "the cloudflared module",
            errors.REJECTED_INPUT,
        )
    with conf.lock("modules"):
        merged = list(dict.fromkeys([*config.modules, module.name]))
        if merged != list(config.modules):
            gid = users.group_id(PROGRAM_GROUP)
            conf.write_file(
                paths.GUARDEN_TOML,
                h.set_string_list(paths.GUARDEN_TOML.read_text(encoding="utf-8"), "modules",
                                  "enabled", merged),
                0o640,
                (0, gid),
            )
        config = config_mod.load()
        if module.name not in config.modules:
            raise errors.GuardenError(
                f"{paths.GUARDEN_TOML} does not record the module {module.name!r} after the "
                f"write, so the module's services would exist with nothing forwarding them",
                errors.HOST_NOT_AS_ASSUMED,
            )
    return _install_module(module, config)


def _requirements(module: modules.Module, config) -> None:
    missing = [name for name in module.requires if name not in config.modules]
    if missing:
        raise errors.GuardenError(
            f"the module {module.name!r} requires {', '.join(repr(name) for name in missing)}, "
            f"which is not enabled; `weedr module add {' '.join(missing)}` first",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _install_module(module: modules.Module, config) -> int:
    if module.name == GATE_MODULE:
        basicauth.ensure_directory()
        if not basicauth.in_force():
            sys.stdout.write(f"basic auth policy in {basicauth.POLICY}\n")
            basicauth.write_policy()
        for name in registry.names():
            record = registry.load(name)
            if record is not None and basicauth.restore(record):
                sys.stdout.write(f"restored the basic-auth login for {record.service}\n")
    found: dict[str, dict] = {}
    for entry in module.services:
        source = modules.source_of(module.name, entry.name)
        # Only the service that declares ingress has traefik entrypoints to check:
        # a module that ships a service which is not the edge must not have to
        # declare one for `module add` to succeed.
        if entry.ingress or entry.tcp_ingress:
            found[entry.name] = edgeconf.of_source(source, entry.name)
            modules.check_entrypoints(module, entry.name, found[entry.name])
        resolved = names.resolve(entry.name, list(config.tracks), allow_default=False)
        outcome = _create_seeded(
            resolved,
            service.Source(kind="module", module=module.name, service=entry.name),
            config,
            _now(),
        )
        sys.stdout.write(f"{entry.name} uid {outcome.uid}\n")
        units.report(units.install(source, entry.name))
        _edge_units(entry.name)
        if module.name == GATE_MODULE:
            acme_dir = paths.service_tree(entry.name) / "volume" / "acme"
            _acme_owner = users.passwd_entries()[entry.name]
            servicetree.make_directory(acme_dir, _acme_owner)
            servicetree.own(acme_dir, _acme_owner, paths.TREE_MODE)
    _edge_group(module)
    provider = modules.write_auth_provider(module)
    if provider:
        sys.stdout.write(f"auth provider {provider} in {edgeconf.MARKER}\n")
    firewall.print_diff(firewall.install(config))
    for entry in module.services:
        record = registry.load(entry.name)
        if record is not None:
            for request in record.firewall_requested:
                firewallrules.open_rule(entry.name, request.name)
    firewall.load_set()
    _edge_directory(module)
    _dashboard_directory(module)
    _tunnel_directory(module)
    _converge_ingress()
    cause = _sync_routes()
    _sync_dashboard()
    if _route_sync_failed(
        cause,
        f"the module {module.name} is recorded but the route and /etc/hosts sync did "
        f"not converge",
        tolerated=ROUTE_SYNC_ROOTS_FAILED,
    ):
        return 1
    return 0


def _dashboard_directory(module: modules.Module) -> None:
    """`/var/lib/guarden/shared/dashboard`, `guarden:guarden 0755`.

    The one directory `twig` may write, and this verb is what creates it: the
    shared directory is root-owned and read-only to `guarden`, so before this
    existed `twig sync` could not run at all. Only the `homepage` module's add
    creates it, and only that module's remove takes it away, so a host with no
    dashboard module has no dashboard directory either.
    """
    if module.name != DASHBOARD_MODULE:
        return
    path = paths.DASHBOARD
    path.mkdir(parents=True, exist_ok=True)
    gid = users.group_id(units.GUARDEN_GROUP)
    conf.set_owner(path, (users.passwd_entries()[units.GUARDEN_USER][0], gid))
    os.chmod(path, DASHBOARD_MODE)
    sys.stdout.write(f"{path} is guarden:guarden {DASHBOARD_MODE:04o}\n")


def _edge_group(module: modules.Module) -> None:
    """The `edge` group, and the edge's own user in it.

    Created here and not by `soil install`, which creates the `guarden` group
    and no other: a host with no edge module has no `edge` group, because
    nothing on it has anything to read.
    """
    if not tool.check(["getent", "group", EDGE_GROUP]):
        tool.run(["groupadd", "--system", EDGE_GROUP])
        sys.stdout.write(f"created the {EDGE_GROUP} group\n")
    for entry in module.services:
        if not entry.ingress:
            continue
        if registry.load(entry.name) is None:
            continue
        tool.run(["usermod", "--append", "--groups", EDGE_GROUP, entry.name])
        sys.stdout.write(f"added {entry.name} to the {EDGE_GROUP} group\n")
        _restart_user_manager(entry.name)


def _restart_user_manager(name: str) -> None:
    """Restart the user manager when it is missing a group its user now holds.

    A systemd user manager inherits its supplementary groups from the session
    that started it and never updates them. After `usermod --append --groups
    edge <user>`, the manager still has its old set, so a container launched
    with `--group-add keep-groups` inherits no `edge` and is denied a read on
    `/var/lib/guarden/edge/dynamic`.

    Restarting `user@<uid>.service` makes the manager re-read `/etc/group`.
    The restart is skipped when the manager already carries the group, so a
    converged host is not disturbed.

    **When no manager is running this STARTS one**, and that is deliberate
    rather than incidental: `systemctl restart` starts a unit that is not
    running. Starting it with the current group set is what the service needs
    anyway — a manager that does not exist cannot carry `edge` either — so the
    two cases want the same action and no branch is needed. An earlier version
    of this docstring claimed the opposite ("a no-op when no manager is
    running"), which is false of `systemctl restart` and would have misled
    anyone who relied on it.
    """
    uid = users.passwd_entries()[name][0]
    wanted = users.group_id(EDGE_GROUP)
    if _manager_has_group(uid, wanted):
        return
    tool.run(["systemctl", "restart", f"user@{uid}.service"])
    sys.stdout.write(f"restarted user@{uid}.service to pick up the {EDGE_GROUP} group\n")


def _manager_has_group(uid: int, gid: int) -> bool:
    """Whether the running user manager for `uid` carries `gid`.

    The manager's PID comes from systemd itself, and its groups come from
    `/proc/<pid>/status`, which is the process's own word for them. `id -nG
    <user>` asks the user database and cannot answer this: the user is in the
    group there while the manager is not.

    A manager that is not running has no groups to carry, so the answer is
    `False` and the caller restarts — which starts it with the current group
    set, which is what the service needs anyway.
    """
    result = tool.call(
        ["systemctl", "show", f"user@{uid}.service", "--property=MainPID", "--value"]
    )
    if not result.ok or not result.stdout.strip().isdigit():
        return False
    pid = result.stdout.strip()
    if pid == "0":
        return False
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as handle:
            status = handle.read()
    except OSError:
        return False
    for line in status.splitlines():
        if line.startswith("Groups:"):
            return str(gid) in line.split()[1:]
    return False


def _edge_directory(module: modules.Module) -> None:
    """`/var/lib/guarden/edge/dynamic`, `guarden:edge 2750`.

    `roots` runs as `guarden` and writes it; the edge's user is in `edge` and
    reads it. Neither can write where the other writes, which is the whole of
    the writer/reader split this directory draws.

    The owner is the `guarden` **user**, so the owner bits carry the write:
    `roots` writes through §3.5's protocol, which makes its temporary file in
    this directory, and a setgid directory the owner cannot write is one whose
    temp file cannot be created.
    """
    del module
    path = paths.EDGE_DYNAMIC
    path.mkdir(parents=True, exist_ok=True)
    uid = users.passwd_entries()[units.GUARDEN_USER][0]
    conf.set_owner(path, (uid, users.group_id(EDGE_GROUP)))
    os.chmod(path, EDGE_MODE)
    sys.stdout.write(f"{path} is guarden:{EDGE_GROUP} {EDGE_MODE:04o}\n")


def _tunnel_directory(module: modules.Module) -> None:
    """`/var/lib/guarden/tunnel`, `guarden:guarden 0755`.

    `roots` runs as `guarden` and writes the tunnel's config into it; the tunnel
    service's own unit mounts it read-only. It is not the edge's directory and
    does not share its group: the reader here is a container mount, not a service
    user that needs the write bit's neighbour.

    The runtime signal directory is also created here so `roots` can mark the
    change before the next reboot's tmpfiles entry exists.
    """
    del module
    path = paths.TUNNEL
    path.mkdir(parents=True, exist_ok=True)
    uid = users.passwd_entries()[units.GUARDEN_USER][0]
    conf.set_owner(path, (uid, users.group_id(units.GUARDEN_USER)))
    os.chmod(path, DASHBOARD_MODE)
    sys.stdout.write(f"{path} is {units.GUARDEN_USER}:{units.GUARDEN_USER} {DASHBOARD_MODE:04o}\n")
    restart = paths.TUNNEL_RESTART
    restart.mkdir(parents=True, exist_ok=True)
    conf.set_owner(restart, (uid, users.group_id(units.GUARDEN_USER)))
    os.chmod(restart, DASHBOARD_MODE)
    sys.stdout.write(
        f"{restart} is {units.GUARDEN_USER}:{units.GUARDEN_USER} {DASHBOARD_MODE:04o}\n"
    )


def _converge_ingress() -> None:
    """`soil firewall --apply`, because `soil` is the only writer of the nat file.

    The mutator never writes `20-ingress-nat.conf`: the module change is what
    makes the rules stale, and `soil` re-reads `guarden.toml` and the module
    directory itself rather than trusting what this verb saw.
    """
    result = tool.call([str(paths.BIN / "soil"), "firewall", "--apply"], limit=tool.LONG_LIMIT)
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        sys.stderr.write(
            errors.warn(
                f"soil firewall --apply exited {result.returncode} and the edge's forwarding "
                f"rules are stale: {detail}"
            ) + "\n"
        )


ROUTE_SYNC_OK = "ok"
ROUTE_SYNC_ROOTS_FAILED = "roots_failed"
ROUTE_SYNC_HOSTS_FAILED = "hosts_failed"


ROUTE_SYNC_REPEAT = {
    ROUTE_SYNC_ROOTS_FAILED: (
        "the edge and the tunnel still carry the routes they had before; when the cause above "
        "is gone, `runuser -u guarden -- roots sync` repeats the sync"
    ),
    ROUTE_SYNC_HOSTS_FAILED: (
        "/etc/hosts is behind the routes; when the cause above is gone, `weedr hosts sync` "
        "repeats the sync"
    ),
}


def _route_sync_failed(cause: str, what: str, tolerated: str = ROUTE_SYNC_OK) -> bool:
    """Whether a verb must answer 1 because the routes on the host are not what it asked for.

    A verb that may take a route away tolerates nothing: a route that is still up is
    access its caller believes is gone. A verb that only prepares or adds one tolerates
    `roots_failed`, which `_sync_routes` has warned about. For an ingest that also keeps
    the deploy going: it runs between the stop and the start, and `furrow` syncs the
    routes after the start and fails there.
    """
    if cause in (ROUTE_SYNC_OK, tolerated):
        return False
    sys.stderr.write(errors.warn(f"{what} ({cause}): {ROUTE_SYNC_REPEAT[cause]}") + "\n")
    return True


def _serves_routes() -> bool:
    for name in config_mod.load().modules:
        try:
            if modules.read(name).edge() is not None:
                return True
        except errors.GuardenError:
            return True
    return False


STUB_RESOLVER = "127.0.0.53"
HOSTS_VERIFY_TIMEOUT = 6.0
HOSTS_VERIFY_POLL = 0.25


def _first_nameserver() -> str | None:
    try:
        text = paths.RESOLV_CONF.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if not fields or fields[0] != "nameserver":
            continue
        return fields[1] if len(fields) >= 2 else ""
    return None


def _resolver_names_stub() -> bool:
    return _first_nameserver() == STUB_RESOLVER


def _flush_resolver_cache() -> None:
    if shutil.which("resolvectl") is None:
        sys.stderr.write(
            errors.warn(
                "resolvectl is not available, so systemd-resolved's cache was not flushed; "
                "systemd-resolved re-reads /etc/hosts within about 2 s"
            )
            + "\n"
        )
        return
    result = tool.call(["resolvectl", "flush-caches"])
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        sys.stderr.write(
            errors.warn(
                f"resolvectl flush-caches exited {result.returncode}: {detail}; "
                f"systemd-resolved re-reads /etc/hosts within about 2 s"
            )
            + "\n"
        )


def _read_hosts_file(path: Path) -> tuple[bool, bytes, int, tuple[int, int]]:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False, b"", 0o644, (0, 0)
    except OSError as exc:
        raise errors.GuardenError(
            f"{path} could not be inspected: {exc.strerror or exc}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise errors.GuardenError(
            f"{path} is a symlink, so the root-managed /etc/hosts fence will not write it",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if not stat.S_ISREG(info.st_mode):
        raise errors.GuardenError(
            f"{path} is not a regular file, so the root-managed /etc/hosts fence will not "
            f"write it",
            errors.HOST_NOT_AS_ASSUMED,
        )
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise errors.GuardenError(
            f"{path} could not be opened: {exc.strerror or exc}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    try:
        with os.fdopen(fd, "rb") as stream:
            data = stream.read()
    except OSError as exc:
        raise errors.GuardenError(
            f"{path} could not be read: {exc.strerror or exc}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    return True, data, stat.S_IMODE(info.st_mode), (info.st_uid, info.st_gid)


def _known_hosts_candidates(original: bytes) -> list[str]:
    names = hostfence.outside_hostnames(original)
    try:
        fence = hostfence.parse_fence(original) or []
    except hostfence.HostsError:
        fence = []
    for _, host in fence:
        names.add(host)
    hostname = socket.gethostname().rstrip(".").lower()
    candidates: list[str] = []
    if hostname and hostname in names:
        candidates.append(hostname)
    if "localhost" in names:
        candidates.append("localhost")
    for name in sorted(names):
        if name not in candidates:
            candidates.append(name)
    return [name for name in candidates if hostfence.valid_hostname(name)]


def _precondition_resolver(
    original: bytes, canonical_names: list[str], target: Path
) -> str | None:
    del canonical_names
    if not _resolver_names_stub():
        first = _first_nameserver()
        seen = f"the first nameserver is {first!r}" if first else "there is no nameserver"
        raise errors.GuardenError(
            f"{paths.RESOLV_CONF} does not name the systemd-resolved stub {STUB_RESOLVER} as "
            f"its first nameserver ({seen}); {target} was left unchanged",
            errors.HOST_NOT_AS_ASSUMED,
        )
    candidates = _known_hosts_candidates(original)
    if not candidates:
        return None
    candidate = candidates[0]
    try:
        hostfence.probe_name(candidate, expected=None, server=STUB_RESOLVER)
    except hostfence.HostsError as failure:
        raise errors.GuardenError(
            f"the systemd-resolved stub at {STUB_RESOLVER}:53 did not answer raw DNS UDP and "
            f"TCP for the hosts file name {candidate!r} ({failure.message}); "
            f"{target} was left unchanged",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    return candidate


def _verify_active_fence(
    hostname: str, alias: str, target: Path
) -> None:
    del target
    deadline = time.monotonic() + HOSTS_VERIFY_TIMEOUT
    last = ""
    while True:
        try:
            hostfence.probe_name(hostname, expected=alias, server=STUB_RESOLVER)
            return
        except hostfence.HostsError as failure:
            last = failure.message
        if time.monotonic() >= deadline:
            raise errors.GuardenError(
                f"the systemd-resolved stub at {STUB_RESOLVER}:53 did not return {alias!r} "
                f"for the managed hostname {hostname!r} over raw UDP and TCP ({last})",
                errors.HOST_NOT_AS_ASSUMED,
            )
        time.sleep(HOSTS_VERIFY_POLL)


def _sync_hosts() -> None:
    try:
        with conf.lock("hosts"):
            _sync_hosts_locked()
    except errors.GuardenError:
        raise
    except OSError as exc:
        detail = exc.strerror or str(exc)
        raise errors.GuardenError(
            f"the /etc/hosts fence sync failed: {detail}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None


def _reject_reserved_managed_hostname(hostname: str, canonical: Path) -> None:
    local = socket.gethostname().rstrip(".").lower()
    reserved = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
    if local:
        reserved.add(local)
        if "." in local:
            reserved.add(local.split(".", 1)[0])
    if hostname in reserved or hostname.endswith(".localhost"):
        raise errors.GuardenError(
            f"{canonical}: managed hostname {hostname!r} is host-local or reserved and cannot "
            f"be written to {paths.HOSTS}; {paths.HOSTS} was left unchanged",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _sync_hosts_locked() -> None:
    config = config_mod.load()
    canonical = paths.TUNNEL_HOSTS
    try:
        canonical_bytes = canonical.read_bytes()
    except FileNotFoundError:
        entries: list[tuple[str, str]] = []
    except OSError as exc:
        raise errors.GuardenError(
            f"{canonical} could not be read: {exc.strerror or exc}; "
            f"{paths.HOSTS} was left unchanged",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    else:
        try:
            entries = hostfence.parse_canonical(canonical_bytes, config.alias)
        except hostfence.HostsError as failure:
            raise errors.GuardenError(
                f"{canonical}: {failure.message}; {paths.HOSTS} was left unchanged",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
        for _alias, hostname in entries:
            _reject_reserved_managed_hostname(hostname, canonical)
    target = paths.HOSTS
    existed, original, mode, owner = _read_hosts_file(target)
    try:
        desired = hostfence.merge_hosts(original, entries)
    except hostfence.HostsError as failure:
        raise errors.GuardenError(
            f"{target}: {failure.message}; {target} was left unchanged",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    active = bool(entries)
    if active:
        _precondition_resolver(
            original,
            [hostname for _, hostname in entries],
            target,
        )
    changed = desired != original
    if changed or not existed:
        try:
            conf.write_file(
                target,
                desired,
                mode if existed else 0o644,
                owner if existed else (0, 0),
            )
        except OSError as exc:
            raise errors.GuardenError(
                f"{target} could not be written: {exc.strerror or exc}",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
    if changed:
        _flush_resolver_cache()
    if active:
        first_host = entries[0][1]
        try:
            _verify_active_fence(first_host, config.alias, target)
        except errors.GuardenError as failure:
            restore_note = f"; {target} was left unchanged"
            if changed or not existed:
                try:
                    if existed:
                        conf.write_file(target, original, mode, owner)
                    else:
                        target.unlink(missing_ok=True)
                except Exception as restore_failure:  # noqa: BLE001
                    detail = getattr(restore_failure, "strerror", None) or str(restore_failure)
                    raise errors.GuardenError(
                        f"{failure.message}; restoring the previous {target} failed: "
                        f"{detail}",
                        errors.HOST_NOT_AS_ASSUMED,
                    ) from None
                restore_note = f"; restored the previous {target}"
                try:
                    _flush_resolver_cache()
                except Exception as flush_failure:  # noqa: BLE001
                    detail = getattr(flush_failure, "strerror", None) or str(flush_failure)
                    sys.stderr.write(
                        errors.warn(
                            f"the previous {target} was restored, but flushing the resolver "
                            f"cache failed: {detail}"
                        )
                        + "\n"
                    )
            raise errors.GuardenError(
                f"{failure.message}{restore_note}",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
    outside = hostfence.outside_hostnames(original)
    for _, hostname in entries:
        if hostname in outside:
            sys.stderr.write(
                errors.warn(
                    f"operator entry outside the guarden /etc/hosts fence also maps "
                    f"{hostname!r}; it is left untouched and systemd-resolved may return "
                    f"both addresses"
                )
                + "\n"
            )


def _sync_routes() -> str:
    """`roots sync`, as `guarden`, followed by the root-side `/etc/hosts` fence sync.

    `roots` refuses a host without an edge. That host serves no route, so there is none to
    add or to take away.
    """
    result = tool.call(tool.runuser_as(units.GUARDEN_USER, str(paths.BIN / "roots"), "sync"),
                       cwd="/tmp")
    if not result.ok:
        if not _serves_routes():
            return ROUTE_SYNC_OK
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        sys.stderr.write(
            errors.warn(f"roots sync exited {result.returncode}: {detail}") + "\n"
        )
        return ROUTE_SYNC_ROOTS_FAILED
    if result.stderr:
        sys.stderr.write(result.stderr)
    try:
        _sync_hosts()
    except errors.GuardenError as failure:
        sys.stderr.write(
            errors.warn(f"hosts sync failed after roots sync: {failure.message}") + "\n"
        )
        return ROUTE_SYNC_HOSTS_FAILED
    return ROUTE_SYNC_OK


def _sync_dashboard() -> None:
    """`twig sync`, as `guarden`, and only when the dashboard module is on.

    A card appears and disappears with its service with no manual step and no
    restart of the dashboard (spec 6.9), so this runs at the end of every verb
    that changes which services exist. On a host with no dashboard module there
    is no directory to write and nothing to warn about.
    """
    config = config_mod.load()
    if DASHBOARD_MODULE not in config.modules or not paths.DASHBOARD.is_dir():
        return
    result = tool.call(tool.runuser_as(units.GUARDEN_USER, str(paths.BIN / "twig"), "sync"),
                       cwd="/tmp")
    if not result.ok:
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        sys.stderr.write(
            errors.warn(f"twig sync exited {result.returncode}: {detail}") + "\n"
        )


def _remove_module(config, module: modules.Module) -> None:
    """Take the module out of `[modules] enabled`, through the protocol.

    The `modules` lock is released before `soil firewall --apply` takes the
    `firewall` lock: two locks in sequence and never nested (spec 6.2).
    """
    remaining = [name for name in config.modules if name != module.name]
    with conf.lock("modules"):
        gid = users.group_id(PROGRAM_GROUP)
        conf.write_file(
            paths.GUARDEN_TOML,
            h.set_string_list(paths.GUARDEN_TOML.read_text(encoding="utf-8"), "modules",
                              "enabled", remaining),
            0o640,
            (0, gid),
        )
    if module.name in config_mod.load().modules:
        raise errors.GuardenError(
            f"{paths.GUARDEN_TOML} still records the module {module.name!r} after the write, so "
            f"the module would be removed with its ingress still configured",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _owned_by(module: modules.Module) -> list[modules.Service]:
    """The module's services, and a refusal naming one that is not its own.

    spec 6.2 step 1: a module never removes a service it did not create, and
    `installed_by` is the record of what did.
    """
    out: list[modules.Service] = []
    for entry in module.services:
        record = registry.load(entry.name)
        if record is None:
            continue
        if record.installed_by != module.name:
            raise errors.GuardenError(
                f"the module {module.name!r} declares the service {entry.name!r}, and its "
                f"registry says installed_by = {record.installed_by!r}; a module removes "
                f"exactly the services it installed",
                errors.HOST_NOT_AS_ASSUMED,
            )
        out.append(entry)
    return out


def _refuse_unreadable_modules(config) -> None:
    """The routes and the firewall are written from every enabled module once the services
    are gone, so one that cannot be read is found before the first is removed."""
    modules.enabled_modules(config.modules)


def _module_remove(args) -> int:
    config = config_mod.load()
    module = modules.read(args.name)
    if module.name not in config.modules:
        sys.stdout.write(f"{module.name} is not enabled; nothing to remove\n")
        return 0
    _refuse_unreadable_modules(config)
    removed = _owned_by(module)
    now = _now()
    for entry in removed:
        resolved = names.resolve(entry.name, list(config.tracks), allow_default=False)
        try:
            lineage.take_back(resolved)
            for line in service.remove(resolved, config, now):
                sys.stdout.write(f"{line}\n")
            if resolved.track.gated:
                sys.stdout.write(
                    f"{entry.name} was on the gated track {resolved.track.name!r} and was "
                    f"removed because the module that installed it is being removed\n"
                )
        except errors.GuardenError as failure:
            sys.stderr.write(failure.report("weedr") + "\n")
            return failure.code

    _remove_module(config, module)
    _render_edge_units()
    if module.name == GATE_MODULE:
        basicauth.drop_policy()
        sys.stdout.write(f"removed the basic auth policy from {basicauth.POLICY}\n")
    remaining = config_mod.load()
    firewall.print_diff(firewall.install(remaining))
    firewall.load_set()
    _converge_ingress()
    cause = _sync_routes()
    if module.name == DASHBOARD_MODULE:
        _drop_dashboard()
    _sync_dashboard()
    _switches(module, remaining)
    if _route_sync_failed(
        cause,
        f"the module {module.name} is removed but the route and /etc/hosts sync did "
        f"not converge",
    ):
        return 1
    sys.stdout.write(f"removed the module {module.name}\n")
    return 0


def _drop_dashboard() -> None:
    """The dashboard's configuration directory, and nothing outside it.

    It is guarden's own and `twig` regenerates every byte of it from the
    installed tree, so removing it removes no card that a later `twig sync`
    would not write again.
    """
    if paths.DASHBOARD.is_dir():
        shutil.rmtree(paths.DASHBOARD)
        sys.stdout.write(f"removed {paths.DASHBOARD}\n")


def _switches(module: modules.Module, config) -> None:
    """Report the shared programs a removed module declared (spec 6.2 step 7).

    `[[switches]]` is declarative metadata: the programs ship with guarden and are
    never switched on or off. Two modules may rely on the same program --
    `gate-traefik` and `auth-authelia` both rely on `roots` -- so the count is by
    module name, and a program another enabled module still names is reported with
    a `warning:` naming it.
    """
    if not module.switches:
        return
    wanted: dict[str, list[str]] = {}
    for other in modules.enabled_modules(config.modules):
        if other.name == module.name:
            continue
        for program in other.switches:
            wanted.setdefault(program, []).append(other.name)
    for program in module.switches:
        holders = wanted.get(program, [])
        if holders:
            sys.stderr.write(
                errors.warn(
                    f"the program {program} is still named by "
                    f"{', '.join(repr(name) for name in holders)}"
                ) + "\n"
            )


def _firewall_open(args) -> int:
    return firewallrules.open_rule(args.name, args.rule)


def _firewall_close(args) -> int:
    return firewallrules.close_rule(args.name, args.rule)


def _firewall_list(args) -> int:
    return firewallrules.list_rules(args.json)


def _firewall_show(args) -> int:
    return firewallrules.show(args.name)


def _firewall_check(args) -> int:
    return firewallrules.check()


def _firewall_sync(args) -> int:
    firewall.print_diff(firewall.sync())
    firewall.load_set()
    return 0


def _exposure_record(config, name: str):
    """The service's record and its track, or the refusal that names one."""
    record = registry.load(name)
    if record is None:
        raise errors.GuardenError(
            f"{name} has no registry entry, so it has no environment to record an "
            f"exposure against; `weedr service list` reports the services that exist",
            errors.HOST_NOT_AS_ASSUMED,
        )
    track = config.track(record.environment)
    if track is None:
        raise errors.GuardenError(
            f"{record.service} is in the environment {record.environment!r}, which names "
            f"no track in {paths.GUARDEN_TOML}; the tracks are what the "
            f"[[environments]] table holds",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return record, track


def _tcp_route_labels(record) -> set[str]:
    path = paths.manifest_in_home(record.service, getattr(record, "app", ""))
    if not path.is_file():
        return set()
    try:
        document = manifest_mod.read(path)
    except errors.GuardenError:
        return set()
    return {route.host for route in document.routes if route.protocol == "tcp"}


def _write_exposure(config, record, track, value: str | None) -> str:
    """One record written, and every decision it makes re-resolved with it.

    The destinations and route hosts are re-resolved in the same act so the
    registry never carries a record and a stale answer beside it. The firewall
    re-renders because the accept set is a consequence of the record, and a
    consequence that lags is drift the check would then report. The rendered
    slice is the *next render*'s (ticket 294): this verb changes one record and
    nothing a repository owns.
    """
    with conf.lock(f"record-{record.service}"):
        _save_exposure(config, registry.load(record.service) or record, track, value)
    firewall.print_diff(firewall.install(config))
    firewall.load_set()
    return _sync_routes()


def _save_exposure(config, record, track, value: str | None) -> None:
    record.exposure = value
    granted = overrides.load(record.service)
    destinations = exposure.destinations(
        record,
        track,
        config.modules,
        set(granted.expose_tunnel) if granted else set(),
        list(record.route_hosts),
    )
    service.claim_route_hosts(record, track, destinations, config=config)
    tcp_labels = _tcp_route_labels(record)
    for label, destination in record.route_destinations.items():
        if label in tcp_labels:
            continue
        host = record.route_hosts.get(label, "")
        if destination != exposure.EDGE:
            continue
        if not publications.host_under_tunnel_domain(config, host):
            continue
        raise errors.GuardenError(
            f"{record.service}: route host {host!r} is under tunnel_domain "
            f"{getattr(config, 'tunnel_domain', '')!r} and cannot be published on the "
            f"edge with a Let's Encrypt certificate"
        )
    with conf.lock("registry"):
        registry.save(record, (0, users.group_id(PROGRAM_GROUP)))


def _expose_set(args) -> int:
    config = config_mod.load()
    record, track = _exposure_record(config, args.name)
    if args.value not in exposure.RECORD_VALUES:
        raise errors.GuardenError(
            f"{args.value!r} is not an exposure; the values are "
            f"{', '.join(exposure.RECORD_VALUES)}",
            errors.REJECTED_INPUT,
        )
    if args.value == "public" and not track.gated:
        raise errors.GuardenError(
            f"{record.service} is on the track {track.name!r}, and public exposure is "
            f"selectable only on a gated track; {track.name} stays loopback or tunnel",
            errors.REJECTED_INPUT,
        )
    if args.value == "tunnel" and not exposure.tunnel_enabled(config.modules):
        raise errors.GuardenError(
            f"the {exposure.CF_MODULE} module is not enabled, so a tunnel route would "
            f"have nothing to carry it; `weedr module add {exposure.CF_MODULE}` first",
            errors.REJECTED_INPUT,
        )
    cause = _write_exposure(config, record, track, args.value)
    if _route_sync_failed(
        cause,
        f"{record.service}: exposure was recorded but the route and /etc/hosts sync "
        f"did not converge",
    ):
        return 1
    sys.stdout.write(f"{record.service} exposure {args.value}\n")
    if args.value == exposure.TUNNEL and record.basicauth:
        sys.stdout.write(exposure.tunnel_credential_note(record.service) + "\n")
    return 0


def _expose_unset(args) -> int:
    config = config_mod.load()
    record, track = _exposure_record(config, args.name)
    already = record.exposure is None
    cause = _sync_routes() if already else _write_exposure(config, record, track, None)
    if _route_sync_failed(
        cause,
        f"{record.service}: exposure was recorded but the route and /etc/hosts sync "
        f"did not converge",
    ):
        return 1
    if already:
        sys.stdout.write(f"{record.service} is already at its default exposure\n")
        return 0
    sys.stdout.write(f"{record.service} exposure default\n")
    return 0


def _expose_list(args) -> int:
    config = config_mod.load()
    services = []
    for name in registry.names():
        record = registry.load(name)
        if record is None:
            continue
        track = config.track(record.environment)
        granted = overrides.load(record.service)
        tunnel_only = list(granted.expose_tunnel_only)
        ineffective = [
            label
            for label in tunnel_only
            if label in record.route_destinations
            and record.route_destinations.get(label) != "tunnel"
        ]
        services.append(
            {
                "service": record.service,
                "exposure": record.exposure or "default",
                "destination": exposure.resolve(record, track, config.modules),
                "tunnel_only": tunnel_only,
                "tunnel_only_ineffective": ineffective,
            }
        )
    if args.json:
        sys.stdout.write(json.dumps({"services": services}) + "\n")
        return 0
    for row in services:
        line = f"{row['service']} {row['exposure']} {row['destination']}"
        if row["tunnel_only"]:
            line += f" tunnel_only={','.join(row['tunnel_only'])}"
            if row["tunnel_only_ineffective"]:
                line += f" (ineffective: {','.join(row['tunnel_only_ineffective'])})"
        sys.stdout.write(line + "\n")
    return 0


def _basicauth_record(name: str):
    """The service's registry record, or the refusal naming what is missing.

    A name with no record has no posture to report and no middleware to turn
    off: the record IS the mint (spec 3.4), so an absent one is the host not
    being in the state the verb assumed rather than a service awaiting a
    setting.
    """
    record = registry.load(name)
    if record is None:
        raise errors.GuardenError(
            f"{name} has no registry entry, so it has no basic-auth posture to report; "
            f"`weedr service list` reports the services that exist",
            errors.HOST_NOT_AS_ASSUMED,
        )
    return record


def _basicauth_set(args, required: bool) -> int:
    """`weedr basicauth off|on`: one setting, into the root-owned file.

    **The setting goes into `overrides.toml` and nothing else is written.** The
    credential is not un-minted and no htpasswd entry is touched: the mint is a
    fact about the past (spec 3.4) and the opt-out is a decision about the
    present, so turning the middleware off leaves the operator's
    login where it is and turning it back on re-attaches the same one.

    **A service that was never minted one is already in the requested state.**
    It was created before the policy was in force, or it declares no routes, so
    there is no middleware to switch — exit `0`, and nothing is written. A file
    that gained a setting would be a file claiming a posture the service never
    had.

    **The edge is synced in the same act**, because the setting is read where
    the edge's own file is written (`roots`, spec 6.4): a verb that wrote the
    file and left the edge serving the old one would report a change it had not
    made yet.
    """
    record = _basicauth_record(args.name)
    posture = "on" if required else "off"
    if not record.basicauth:
        sys.stdout.write(
            f"{record.service} has no basic-auth login: it was created before the policy was "
            f"in force, or it declares no routes, so there is no middleware to turn "
            f"{posture}; the state is already the requested one\n"
        )
        return 0

    path = paths.overrides(record.service)
    with conf.lock("overrides"):
        granted = overrides.load(record.service)
        opted_out = granted.basicauth_required is False
        already = opted_out if not required else not opted_out
        if not already:
            granted.basicauth_required = required
            overrides.save(record.service, granted, (0, users.group_id(PROGRAM_GROUP)))

    cause = _sync_routes()
    if _route_sync_failed(
        cause,
        f"{record.service}: basic-auth middleware setting is in {path}, but the route "
        f"and /etc/hosts sync did not converge",
    ):
        return 1
    if already:
        sys.stdout.write(f"{record.service} basic-auth middleware is already {posture}\n")
        return 0
    sys.stdout.write(
        f"{record.service} basic-auth middleware {posture}; the setting is in {path}, and the "
        f"edge has been asked to re-sync\n"
    )
    return 0


def _basicauth_off(args) -> int:
    return _basicauth_set(args, False)


def _basicauth_on(args) -> int:
    return _basicauth_set(args, True)


def _basicauth_list(args) -> int:
    """The two facts, reported separately because they are separate.

    `minted` is the record's (was a login ever minted here) and `opt_out` is the
    operator's setting. A service that was never minted one has no middleware
    and no opt-out, and a service whose middleware is off by the setting still
    holds its login — so `middleware` is derived from both, and neither fact is
    folded into the other.
    """
    rows = []
    for name in registry.names():
        record = registry.load(name)
        if record is None:
            continue
        minted = bool(record.basicauth)
        opted_out = minted and basicauth.opted_out(record.service)
        rows.append(
            {
                "service": record.service,
                "middleware": "off" if not minted or opted_out else "on",
                "minted": minted,
                "opt_out": opted_out,
            }
        )
    if args.json:
        sys.stdout.write(json.dumps({"services": rows}) + "\n")
        return 0
    for row in rows:
        note = ""
        if not row["minted"]:
            note = " (no login minted)"
        elif row["opt_out"]:
            note = " (opted out; the login is still there)"
        sys.stdout.write(f"{row['service']} {row['middleware']}{note}\n")
    return 0



def _ssh_enable(args) -> int:
    result = ssh.enable(
        name=getattr(args, "name", None),
        container=getattr(args, "container", None),
        user=getattr(args, "user", None),
        scope=getattr(args, "scope", None),
    )
    sys.stdout.write(f"ssh exposure {result}\n")
    return 0


def _ssh_disable(args) -> int:
    result = ssh.disable(
        name=getattr(args, "name", None),
        container=getattr(args, "container", None),
        user=getattr(args, "user", None),
        scope=getattr(args, "scope", None),
    )
    sys.stdout.write(f"ssh exposure {result}\n")
    return 0


def _ssh_authorize(args) -> int:
    result = ssh.authorize(
        name=getattr(args, "name", None),
        container=getattr(args, "container", None),
        user=getattr(args, "user", None),
        key=getattr(args, "key", None),
        scope=getattr(args, "scope", None),
    )
    sys.stdout.write(f"ssh key {result}\n")
    return 0


def _ssh_revoke(args) -> int:
    result = ssh.revoke(
        name=getattr(args, "name", None),
        container=getattr(args, "container", None),
        user=getattr(args, "user", None),
        key=getattr(args, "key", None),
        scope=getattr(args, "scope", None),
    )
    sys.stdout.write(f"ssh key {result}\n")
    return 0


def _ssh_list(args) -> int:
    rows = ssh.list_entries(name=getattr(args, "name", None), scope=getattr(args, "scope", None))
    for row in rows:
        keys = row.get("authorized_keys", [])
        sys.stdout.write(
            f"{row['service']} {row['container']} {row['user']} "
            f"{row.get('scope', 'tui')} keys={len(keys)}"
            + (f" container_user={row['container_user']}" if row["container_user"] else "") + "\n"
        )
    return 0


def _reprobe(args) -> int:
    config = config_mod.load()
    resolved = names.resolve(args.name, list(config.tracks), allow_default=False)
    record = registry.load(resolved.name)
    if record is None:
        raise errors.GuardenError(
            f"{resolved.name} has no registry entry, so there is nothing to reprobe",
            errors.HOST_NOT_AS_ASSUMED,
        )
    images = list(service._installed_images(resolved.name, resolved.escaped_ref).values())
    _invalidate_owner(resolved.name, list(dict.fromkeys(images)))
    service.ensure_owner_line(resolved.name, resolved.escaped_ref)
    sys.stdout.write(f"reprobed {resolved.name}\n")
    return 0


def _hosts_sync(args) -> int:
    del args
    _sync_hosts()
    sys.stdout.write("synchronized the guarden cloudflared /etc/hosts fence\n")
    return 0


HANDLERS = {
    "weedr project list": projects.list_json,
    "weedr project add": projects.do_add,
    "weedr project remove": projects.do_remove,
    "weedr project keys": projects.list_keys,
    "weedr project grant": projects.do_grant,
    "weedr project revoke": projects.do_revoke,
    "weedr firewall open": _firewall_open,
    "weedr firewall close": _firewall_close,
    "weedr firewall list": _firewall_list,
    "weedr firewall show": _firewall_show,
    "weedr firewall check": _firewall_check,
    "weedr firewall sync": _firewall_sync,
    "weedr expose set": _expose_set,
    "weedr expose unset": _expose_unset,
    "weedr expose list": _expose_list,
    "weedr basicauth off": _basicauth_off,
    "weedr basicauth on": _basicauth_on,
    "weedr basicauth list": _basicauth_list,
    "weedr ssh enable": _ssh_enable,
    "weedr ssh disable": _ssh_disable,
    "weedr ssh authorize": _ssh_authorize,
    "weedr ssh revoke": _ssh_revoke,
    "weedr ssh list": _ssh_list,
    "weedr service ingest": _ingest,
    "weedr service add": _add,
    "weedr service create": _create_service,
    "weedr service remove": _remove,
    "weedr service purge": _purge,
    "weedr service gate": _gate,
    "weedr service start": _start,
    "weedr service stop": _stop,
    "weedr service restart": _restart,
    "weedr service build": _build,
    "weedr service reprobe": _reprobe,
    "weedr service list": _list,
    "weedr service snapshot": _snapshot,
    "weedr service fork": _fork,
    "weedr service rollback": _rollback,
    "weedr service immutable": _immutable,
    "weedr service mutable": _mutable,
    "weedr secret set": _secret_set,
    "weedr secret list": _secret_list,
    "weedr secret materialise": _secret_materialise,
    "weedr port list": _port_list,
    "weedr port open": _port_open,
    "weedr port close": _port_close,
    "weedr tcp list": _tcp_list,
    "weedr tcp open": _tcp_open,
    "weedr tcp close": _tcp_close,
    "weedr module list": _module_list,
    "weedr module add": _module_add,
    "weedr module remove": _module_remove,
    "weedr pin sync": _pin_sync,
    "weedr clone snapshot": _clone_snapshot,
    "weedr clone remove": _clone_remove,
    "weedr clone dump": _clone_dump,
    "weedr clone transform": _clone_transform,
    "weedr clone load": _clone_load,
    "weedr share issue": _share_issue,
    "weedr share revoke": _share_revoke,
    "weedr share list": _share_list,
    "weedr share reconcile": _share_reconcile,
    "weedr hosts sync": _hosts_sync,
}


def _caller_is_narrowed() -> bool:
    """Whether this invocation reached the mutator through a restricted account.

    It mirrors the decision `_guarden_may` makes: root's own call (real uid 0
    with no sudo, or sudo by root or an admin) is unrestricted; anything else
    is narrowed, including the `guarden` account running the mutator as root.
    """
    if os.geteuid() != 0:
        return True
    try:
        guarden_uid = pwd.getpwnam(sudoers.GUARDEN_USER).pw_uid
    except KeyError:
        return False
    try:
        return int(os.environ.get("SUDO_UID", "")) == guarden_uid
    except ValueError:
        return False


def _guarden_may(call: str) -> None:
    """Whether the `guarden` account may run this verb, when it is the caller.

    **The second sudoers rule grants the mutator WHOLE, and the mutator
    decides.** The rule has to be one line — `guarden ALL=(root) NOPASSWD:
    /usr/lib/guarden/bin/weedr` — because sudoers matches a command's ARGUMENTS
    as written, and the real invocation carries a service name and a sha:

        $ sudo -n -u guarden sudo -n -l …/weedr service ingest
        …/weedr service ingest                              <- the rule matches
        $ sudo -n -u guarden sudo -n …/weedr service ingest someapp --from poke p@s
        sudo: I'm sorry guarden. I'm afraid I can't do that  <- THE REAL CALL

    So the rule cannot name the verbs, and the verbs have to be named HERE —
    in the one program that knows what a verb means. `purge` destroys data and
    `port open` publishes a port; a list of program names cannot say that, and a
    program can.

    **The caller is read from `SUDO_UID` AND from the real uid**, and the
    check is INVERTED: a call is unrestricted when it is ROOT'S OWN, and
    narrowed when it is anything else.

    The earlier shape asked "is the caller `guarden`?" and returned
    unrestricted when the answer was no. **That is fail-open**, and a review
    named it: `weedr` is `0755 root:root`, so ANY account can run a verb with
    `SUDO_UID` unset — the environment carries no proof of who called, and a
    program that runs as root because its CALLER had root is not the same as a
    program whose caller is root.

    So the narrowness is decided by the two facts that cannot be forged by
    the caller: **the real uid the process runs as**, and **the uid sudo
    says ran it** (`SUDO_UID`). A call is root's own when the real uid is 0
    AND sudo did not name another user; anything else is a narrowed caller
    and is held to the list.

    What that changes: `sudo -u guarden weedr …` (the mutator's own rule) is
    narrowed, and `sudo weedr …` by the operator is root's own and is
    unrestricted. And a service user running `weedr` directly — which is
    already refused by the filesystem's modes — is narrowed rather than
    waved through.
    """
    real_uid = os.geteuid()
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
    if (
        real_uid == 0
        and sudo_uid_int is not None
        and guarden_uid is not None
        and sudo_uid_int == guarden_uid
    ):
        if call in sudoers.GUARDEN_MAY:
            return
        raise errors.GuardenError(
            f"the {sudoers.GUARDEN_USER} account may not run {call}; the verbs it may run are "
            + ", ".join(sorted(sudoers.GUARDEN_MAY)),
            errors.REJECTED_INPUT,
        )
    if real_uid == 0:
        return
    if real_uid == guarden_uid and guarden_uid is not None and call in sudoers.GUARDEN_MAY:
        return
    raise errors.GuardenError(
        f"the {sudoers.GUARDEN_USER} account may not run {call}; the verbs it may run are "
        + ", ".join(sorted(sudoers.GUARDEN_MAY)),
        errors.REJECTED_INPUT,
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    call = " ".join(part for part in ("weedr", args.group, args.verb) if part)
    handler = HANDLERS.get(call)
    if handler is None:
        return cli.pending(call)
    try:
        _guarden_may(call)
        return handler(args)
    except errors.GuardenError as exc:
        sys.stderr.write(f"{exc.report(call)}\n")
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
