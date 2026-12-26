"""Running the external tools, in one place.

Every call out of guarden goes through here, so the argv a program built is the
argv that ran and there is exactly one place to look when a fake's call log says
something unexpected.

The mutator runs these as root and the unprivileged programs run their own; a
non-zero exit is the host not being in the state the request assumed, so it is
exit `1` and the diagnostic names the tool. Nothing here is a shell: the tools
are invoked with an argv, never through a shell, and the only strings guarden
interpolates into a command are a system user's own name.

**`runuser_as` is here for the same reason: it is where a `runuser -u` command
is BUILT, and there is one of them.** Seven call sites ran a command as another
account, and each spelled the argv itself, so an environment a second site
forgot was invisible — a grep for `runuser` showed every site and none of them
said what environment the command would land in.
"""

from __future__ import annotations

import logging
import os
import pwd
import subprocess
from dataclasses import dataclass
from pathlib import Path

from guarden import errors, paths

log = logging.getLogger("guarden")

ANSWER_LIMIT = 60


@dataclass(frozen=True)
class Result:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def _unanswered(asked: str) -> errors.GuardenError:
    return errors.GuardenError(
        f"{asked} did not answer within {ANSWER_LIMIT} s, or was killed",
        errors.HOST_NOT_AS_ASSUMED,
    )


def call(argv: list[str] | tuple[str, ...], stdin: str | None = None,
         cwd: str | Path | None = None, bounded: str = "",
         pass_fds: tuple[int, ...] = ()) -> Result:
    """Run a tool and hand back what it answered.

    `bounded` names what is asked, for a call made while a lock is held: one that
    does not answer in `ANSWER_LIMIT` seconds is exit `1` instead of a lock nobody
    gets. coreutils' `timeout` and not `subprocess`' own: that one kills `runuser`
    alone, and the command it started would live on. `subprocess`' own comes after it,
    for a child that left the process group and still holds the output open.
    """
    log.debug("ran: %s", " ".join(argv))
    limit = ["timeout", "--kill-after=5", str(ANSWER_LIMIT)] if bounded else []
    try:
        finished = subprocess.run(
            [*limit, *argv],
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            cwd=cwd,
            timeout=ANSWER_LIMIT + 15 if bounded else None,
            pass_fds=pass_fds,
        )
    except subprocess.TimeoutExpired:
        raise _unanswered(bounded) from None
    except UnicodeDecodeError as exc:
        raise errors.GuardenError(
            f"{argv[0]} printed output that is not UTF-8: {errors.oneline(str(exc))}"
        ) from None
    if bounded and finished.returncode in (124, 137, -9):
        raise _unanswered(bounded)
    return Result(tuple(argv), finished.returncode, finished.stdout, finished.stderr)


def run(argv: list[str] | tuple[str, ...], stdin: str | None = None,
        cwd: str | Path | None = None, bounded: str = "",
        pass_fds: tuple[int, ...] = ()) -> Result:
    """Run a tool whose success the caller assumes. A failure is exit `1`.

    `stdin` is for the one tool that takes a value on a pipe rather than an
    argument: `systemd-creds encrypt` and `podman secret create`. It is not
    accepted as an argv element, so a value can never become a command-line
    argument that a process list would show.

    `cwd` is for the one call whose child must not inherit this process's working
    directory, and it is a directory the child's own uid can enter — see
    `credentials.materialise`, which is why it exists.

    `pass_fds` is for a tool given a `/proc/self/fd/<n>` path (`servicetree`).
    """
    result = call(argv, stdin=stdin, cwd=cwd, bounded=bounded, pass_fds=pass_fds)
    if not result.ok:
        detail = result.stderr.strip() or result.stdout.strip()
        raise errors.GuardenError(
            f"{result.argv[0]} exited {result.returncode}" + (f": {detail}" if detail else ""),
            errors.HOST_NOT_AS_ASSUMED,
        )
    return result


def check(argv: list[str] | tuple[str, ...]) -> bool:
    """Run a tool and report whether it worked, for the feature-probe paths.

    `useradd --add-subuids-for-system` needs shadow-utils 4.11 or later, and
    "is this option supported" is answered by running it, not by parsing a
    version string out of a distribution's changelog.
    """
    return call(argv).ok


def lines(result: Result) -> list[str]:
    return [line for line in result.stdout.splitlines() if line.strip()]


SCRUB_REMOVE = (
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "DBUS_SESSION_BUS_ADDRESS",
    "CONTAINERS_STORAGE_CONF",
    "CONTAINERS_CONF",
    "CONTAINERS_REGISTRIES_CONF",
    "CONTAINERS_POLICY_JSON",
    "PWD",
    "OLDPWD",
    "XDG_RUNTIME_DIR",
)


def _home_for(account: str) -> Path:
    """The home an account's commands run in.

    **A service's home is its own tree**, `/var/lib/guarden/services/<name>/home`
    (`paths.service_home`), and it is where podman's rootless store lives — the
    `0700` that `credentials.materialise` names as the limit on the
    materialised secret.

    **The `guarden` account is not a service** and has no home under
    `/var/lib/guarden/services`: it is one of the two program users `soil
    install` creates, and `useradd --system --no-create-home` gives it the
    passwd home `/home/guarden` — **which is never created** (measured on the
    golden VM: `ls -ld /home/guarden` answers "No such file or directory",
    and `tests/t20-install.sh:92` asserts the absence).

    **So the passwd home is NOT used here, and the reason is measured rather
    than tidy.** A `HOME` naming a directory that is not there is a `HOME`
    that a program can create: Python's `os.makedirs(os.path.expanduser("~/x"))`
    under `HOME=/home/guarden` answers "makedirs ok" — it CREATES the
    directory the install phase deliberately does not have, and the absence
    `t20-install.sh` asserts stops being true. A `HOME` that exists is
    therefore the honest answer, and the one that exists and belongs to the
    account is **`/var/lib/guarden/render`** (`0770 guarden:guarden`, spec
    2.1's table, created by the install phase) — the tree the mutator hands
    the renderer and the one the `guarden` programs' own output is written
    through.

    `loom render`, `roots sync` and `twig sync` write only into
    `/var/lib/guarden`, and none of them reads `HOME` — so this is not a
    change in where their output lands. It is the choice of a directory that
    exists and is the account's own, over one that does not exist and that
    something might create.
    """
    if account == "guarden":
        return paths.LIB / "render"
    return paths.service_home(account)


def _data_home(account: str) -> Path:
    """Where podman's store — and the secret database inside it — belongs.

    **`XDG_DATA_HOME` is the XDG DATA DIRECTORY, not the home**, and podman
    puts its store under `<XDG_DATA_HOME>/containers/storage`. Measured on the
    golden VM, with the service's home as the only variable:

    ```
    XDG_DATA_HOME unset   -> <home>/.local/share/containers/storage
    XDG_DATA_HOME=<home>  -> <home>/containers/storage
    XDG_DATA_HOME=<home>/.local/share
                           -> <home>/.local/share/containers/storage
    XDG_DATA_HOME=/tmp/hostile
                           -> /tmp/hostile/containers/storage
    ```

    **So the value that keeps the store where the repository already says it
    is — `paths.PODMAN_STORE`, `<home>/.local/share/containers` — is
    `<home>/.local/share`, and that is what this returns.** Setting it to the
    home itself would move the store to `<home>/containers`, which is not the
    path `service.py`'s store walk and `paths.PODMAN_STORE` name, and every
    assertion about the store would then be about a tree that is not there.

    **And the hostile case is the one this exists for**: with the caller's own
    `XDG_DATA_HOME` inherited, the whole store — and with it
    `containers/storage/secrets/secrets.json` and
    `containers/storage/secrets/filedriver/secretsdata.json`, which hold the
    materialised credential values — lands OUTSIDE the service's `0700` home.
    The files stay `0600` to the service uid; the DIRECTORY is what leaves.
    """
    return _home_for(account) / ".local" / "share"


def _runtime_dir(account: str) -> Path:
    """The service's own `/run/user/<uid>`, when the manager has made it.

    The user manager comes up asynchronously after an ingest, so the directory
    is not always there. `service.py`'s probe has always set
    `XDG_RUNTIME_DIR` only when it exists, and that condition is kept: a
    `XDG_RUNTIME_DIR` naming a directory that is not there is worse than none,
    because podman fails on the missing path rather than falling back.
    """
    try:
        uid = pwd.getpwnam(account).pw_uid
    except KeyError:
        return Path(f"/run/user/{os.getuid()}")
    return Path(f"/run/user/{uid}")


def runuser_as(account: str, *argv: str) -> list[str]:
    """The argv that runs a command as another account, in a scrubbed environment.

    **`runuser -u <account> --` plus an `env` that sets the account's own
    variables and removes the ones that must not be inherited.** The `env` is
    INSIDE the `runuser`, so it is the environment of the command that runs as
    the account and not of the caller's.

    **The variables that are SET are the account's own**, and every one of them
    is set whether or not the caller had it:

      * `HOME` — the account's home (`_home_for`).
      * `XDG_DATA_HOME` — the account's XDG data directory (`_data_home`), so
        podman's store and the secret database inside it land inside the
        service's `0700` home rather than wherever the caller's pointed. This
        is the one that matters: without it the materialised credential leaves
        the home that is its documented limit.
      * `XDG_RUNTIME_DIR` — the account's own `/run/user/<uid>`, **only when
        that directory exists** (see `_runtime_dir`).
      * `USER` and `LOGNAME` — the account's name.

    **The variables that are REMOVED are the ones the caller must not pass
    on**: `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, `DBUS_SESSION_BUS_ADDRESS`,
    every `CONTAINERS_*` this module names, `PWD` and `OLDPWD`.

    **`USER` and `LOGNAME` are set although `runuser` already sets them.** That
    is defence in depth and not a measured fix: `runuser` sets both for a
    non-root target (measured above), so setting them costs nothing and the
    decision was to set them. What the measurement DID find is that `USER` is
    what podman's keep-id mapping is keyed by, so a caller that reaches podman
    by another route must not be able to put `USER=root` into it.

    **This builds the argv and nothing else.** The working directory belongs
    to the CALL — `tool.call(argv, cwd=...)` — because a rootless podman
    enters the working directory as the service's uid and is refused before it
    does any work, and the suite's own `0700` root tree is not a directory any
    service uid can enter.
    """
    home = _home_for(account)
    runtime = _runtime_dir(account)
    env = [
        "env",
        *(item for name in SCRUB_REMOVE for item in ("-u", name)),
        "--",
        f"HOME={home}",
        f"USER={account}",
        f"LOGNAME={account}",
        f"XDG_DATA_HOME={_data_home(account)}",
    ]
    if runtime.is_dir():
        env.append(f"XDG_RUNTIME_DIR={runtime}")
    return ["runuser", "-u", account, "--", *env, *argv]
