"""What the edge, the tunnel, `/etc/hosts` and the dashboard show after a change of services."""

from __future__ import annotations

import sys

from guarden import config as config_mod
from guarden import errors, hostfence, modules, paths, tool, units

OK = "ok"
ROOTS_FAILED = "roots_failed"
HOSTS_FAILED = "hosts_failed"

_REPEAT = {
    ROOTS_FAILED: (
        "the edge and the tunnel still carry the routes they had before; when the cause above "
        "is gone, `runuser -u guarden -- roots sync` repeats the sync"
    ),
    HOSTS_FAILED: (
        "/etc/hosts is behind the routes; when the cause above is gone, `weedr hosts sync` "
        "repeats the sync"
    ),
}

DASHBOARD_MODULE = "homepage"


def converge(what: str, tolerated: str = OK) -> bool:
    """Sync the routes and the dashboard, and say whether the verb may answer 0."""
    cause = sync_routes()
    sync_dashboard()
    return not failed(cause, what, tolerated)


def sync_routes() -> str:
    """`roots sync`, as `guarden`, followed by the root-side `/etc/hosts` fence sync.

    `roots` refuses a host without an edge. That host serves no route, so there is none to
    add or to take away.
    """
    result = tool.call(tool.runuser_as(units.GUARDEN_USER, str(paths.BIN / "roots"), "sync"),
                       cwd="/tmp")
    if not result.ok:
        if not _serves_routes():
            return OK
        detail = errors.oneline(result.stderr.strip() or result.stdout.strip())
        sys.stderr.write(
            errors.warn(f"roots sync exited {result.returncode}: {detail}") + "\n"
        )
        return ROOTS_FAILED
    if result.stderr:
        sys.stderr.write(result.stderr)
    try:
        hostfence.sync()
    except errors.GuardenError as failure:
        sys.stderr.write(
            errors.warn(f"hosts sync failed after roots sync: {failure.message}") + "\n"
        )
        return HOSTS_FAILED
    return OK


def failed(cause: str, what: str, tolerated: str = OK) -> bool:
    """Whether a verb must answer 1 because the routes on the host are not what it asked for.

    A verb that may take a route away tolerates nothing: a route that is still up is
    access its caller believes is gone. A verb that only prepares or adds one tolerates
    `roots_failed`, which `sync_routes` has warned about. For an ingest that also keeps
    the deploy going: it runs between the stop and the start, and `furrow` syncs the
    routes after the start and fails there.
    """
    if cause in (OK, tolerated):
        return False
    sys.stderr.write(errors.warn(f"{what} ({cause}): {_REPEAT[cause]}") + "\n")
    return True


def _serves_routes() -> bool:
    for name in config_mod.load().modules:
        try:
            if modules.read(name).edge() is not None:
                return True
        except errors.GuardenError:
            return True
    return False


def sync_dashboard() -> None:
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
