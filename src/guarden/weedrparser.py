"""The words `weedr` takes: every verb, its arguments and what `--help` says of it."""

from __future__ import annotations

import argparse

from guarden import cli

_SERVICE = (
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

_SECRET = (
    ("set", "plant a value, encrypted, with the terminal's echo off"),
    ("list", "the key names and whether each is set; never a value"),
    ("materialise", "decrypt the blobs into a service's podman store"),
)

_EXPOSE = (
    ("set", "record a service's exposure for its environment: loopback, tunnel or public"),
    ("unset", "return a service to its default exposure"),
    ("list", "every service's recorded exposure and what it resolves to"),
)

_BASICAUTH = (
    ("off", "turn the default basic-auth middleware off for one service"),
    ("on", "put the middleware back; the same login is re-attached"),
    ("list", "every service's basic-auth posture: the mint and the operator's setting"),
)

_SSH = (
    ("enable", "enable container-only SSH exposure for a manifest ssh entry"),
    ("disable", "disable container-only SSH exposure for a manifest ssh entry"),
    ("authorize", "authorize a public key for a manifest ssh user"),
    ("revoke", "revoke a public key for a manifest ssh user"),
    ("list", "list a service's manifest ssh exposures and authorized keys"),
)

_PORT = (
    ("list", "requested, granted and pending, per service"),
    ("open", "grant a public port the manifest requested"),
    ("close", "revoke a granted public port"),
)

_TCP = (
    ("list", "every service's TCP slot claims and the free slots"),
    ("open", "claim an edge TCP slot for one TCP route"),
    ("close", "release a TCP route's slot"),
)

_FIREWALL = (
    ("list", "every requested rule, deduplicated by content, with its services"),
    ("open", "install a requested rule the manifest asked for"),
    ("close", "revoke a granted rule"),
    ("show", "one service's dial-set and door-set"),
    ("check", "report squatted publications on the loopback"),
    ("sync", "re-render all firewall rules from current registry state"),
)

_PIN = (("sync", "recompute the snapper marks from the pin files and the registries"),)

_CLONE = (
    ("snapshot", "a throwaway container cut from a snapshot"),
    ("dump", "a dump out of a service's running database"),
    ("transform", "the scrub, and what it removed"),
    ("load", "a dump into a service's own database"),
    ("remove", "the throwaway container and the clone it runs against"),
)

_SHARE = (
    ("issue", "record a time-bounded grant to reach a tunnel route"),
    ("revoke", "end one issuance immediately"),
    ("list", "every issuance, live, expired and revoked, with its deadline"),
    ("reconcile", "recompute the vendor's Access policies from the record"),
)

_MODULE = (
    ("list", "the enabled modules and the available ones"),
    ("add", "install a module's services, groups and grants"),
    ("remove", "the inverse, in the order spec 6.2 states"),
)

_PROJECT = (
    ("list", "every project and the tracks its refs may deploy to"),
    ("add", "register a project and its repository"),
    ("remove", "forget a project; alias: rm"),
    ("keys", "the poke keys installed for a project"),
    ("grant", "install one poke key, bound to this project by a forced command"),
    ("revoke", "remove one poke key"),
)

_HOSTS = (
    ("sync", "write the fenced /etc/hosts resolution block from the generated tunnel hosts list"),
)

_GROUPS = (
    ("service", "identities, volumes, units, snapshots, forks and rollbacks", _SERVICE),
    ("secret", "the values a service's containers are given", _SECRET),
    ("port", "the public ports an admin has granted", _PORT),
    ("tcp", "the edge TCP slots a service's TCP routes are carried on", _TCP),
    ("pin", "the privileged bridge into snapper", _PIN),
    ("clone", "the snapshot-clone chain: a tmp container, a dump, a scrub and a load", _CLONE),
    ("share", "the time-bounded grants that reach a tunnel route", _SHARE),
    ("module", "the shipped bundles of services and shared programs", _MODULE),
    ("hosts", "the root-managed fenced host /etc/hosts resolution block", _HOSTS),
    ("firewall", "the firewall rules a service asks for", _FIREWALL),
    ("expose", "the per-service exposure record: loopback, tunnel or public", _EXPOSE),
    ("basicauth", "the per-service opt-out from the default basic-auth middleware",
     _BASICAUTH),
    ("project", "repositories, their refs and their poke keys", _PROJECT),
    ("ssh", "container-only SSH exposure and authorized keys", _SSH),
)

_EPILOG = """\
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="weedr",
        description="The privileged mutator.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    top = cli.add_groups(parser, "group", _GROUPS)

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
        cli.add_name(top["service"]["verbs"][verb], help_text)

    cli.add_json(top["service"]["verbs"]["list"])

    status = top["service"]["verbs"]["status"]
    cli.add_name(status, "the service to report on")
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
    cli.add_name(expose_set, "the service whose exposure is recorded")
    expose_set.add_argument(
        "value",
        metavar="VALUE",
        help="loopback, tunnel or public; public is refused off a gated track",
    )
    cli.add_name(
        top["expose"]["verbs"]["unset"], "the service returned to its default exposure"
    )
    cli.add_json(top["expose"]["verbs"]["list"])

    for verb, help_text in (
        ("off", "the service whose edge routers lose the middleware"),
        ("on", "the service whose middleware comes back"),
    ):
        cli.add_name(top["basicauth"]["verbs"][verb], help_text)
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
    cli.add_name(share_issue, "the service, or one instance, whose route is shared")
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
