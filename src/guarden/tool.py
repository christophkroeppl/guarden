"""Running the external tools, in one place.

Every call out of guarden goes through here, so the argv a program built is the
argv that ran and there is exactly one place to look when a call does something
unexpected.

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
import signal
import subprocess
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from guarden import errors, paths

log = logging.getLogger("guarden")

# In seconds. A command nobody named a limit for has LIMIT, so none runs for ever.
# LONG_LIMIT is for what moves an operator's data or fetches over the network.
ANSWER_LIMIT = 60
LIMIT = 600
LONG_LIMIT = 6 * 60 * 60
KILL_AFTER = 5


@dataclass(frozen=True)
class Result:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def _asked(argv: Sequence[str]) -> str:
    """The command as a diagnostic names it, without the `runuser_as` around it."""
    words = list(argv)
    if words[0] == "runuser" and "env" in words:
        words = words[words.index("env"):]
        words = words[words.index("--") + 1:]
        while len(words) > 1 and "=" in words[0]:
            words.pop(0)
    return errors.oneline(" ".join(words))[:160]


@contextmanager
def _told_to_stop() -> Iterator[Callable[[], None]]:
    """A SIGTERM, a hangup or a Ctrl-C raises here: the command has a session of its own, so
    nothing else would end it with guarden. It raises only from the call of what this
    yields on: before, the command may run and no caller knows which process it is. It
    raises once: a second signal must not cut off the ending of the command."""
    told: list[int] = []
    known = raised = False

    def stop() -> None:
        nonlocal raised
        if not raised:
            raised = True
            raise KeyboardInterrupt if told[0] == signal.SIGINT else SystemExit(128 + told[0])

    def leave(number: int, _frame: Any) -> None:
        told.append(number)
        if known:
            stop()

    def process_known() -> None:
        nonlocal known
        known = True
        if told:
            stop()

    held = {}
    if threading.current_thread() is threading.main_thread():
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            if signal.getsignal(number) in (signal.SIG_DFL, signal.default_int_handler):
                held[number] = signal.signal(number, leave)
    try:
        yield process_known
    finally:
        for number, handler in held.items():
            signal.signal(number, handler)
        if told and not known:
            stop()


def _end(process: subprocess.Popen) -> None:
    """The whole process group, asked and then killed. What even that does not end, a
    process stuck in the kernel, is left behind: the caller's lock is worth more."""
    try:
        with suppress(OSError):
            os.killpg(process.pid, signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=KILL_AFTER)
    finally:
        with suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=KILL_AFTER)
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            with suppress(OSError):
                stream.close()


def execute(argv: Sequence[str], limit: float | None, send: Any = None, asked: str = "",
            **popen: Any) -> subprocess.CompletedProcess:
    """`subprocess.run` whose limit reaches every process the command started.

    `limit=None` is for a command that asks at the terminal and for guarden's own
    programs behind `sudo`: each of those limits what it runs, and only root could end
    it. It stays in this session, which is where sudo looks for its ticket.
    """
    log.debug("ran: %s", " ".join(argv))
    if argv[0] == "snapper":
        # In a locale the host lacks, snapper prints a warning before its real error.
        popen["env"] = {**os.environ, "LC_ALL": "C.UTF-8"}
    if limit is None:
        return subprocess.run(argv, input=send, check=False, **popen)
    if send is not None:
        popen["stdin"] = subprocess.PIPE
    with _told_to_stop() as process_known:
        process = subprocess.Popen(argv, start_new_session=True, **popen)
        try:
            process_known()
            out, err = process.communicate(send, timeout=limit)
        except subprocess.TimeoutExpired:
            _end(process)
            raise errors.GuardenError(
                f"{asked or _asked(argv)} did not answer within {limit:g} s and was ended",
                errors.HOST_NOT_AS_ASSUMED,
            ) from None
        except BaseException:
            if process.returncode is None:
                _end(process)
            raise
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def call(argv: list[str] | tuple[str, ...], stdin: str | None = None,
         cwd: str | Path | None = None, bounded: str = "",
         pass_fds: tuple[int, ...] = (), limit: float | None = LIMIT) -> Result:
    """Run a tool and hand back what it answered. No answer within `limit` is exit `1`.

    `bounded` names what is asked, for a call that is short on every host and is made
    while a lock is held: it has `ANSWER_LIMIT` seconds.
    """
    try:
        finished = execute(
            argv, ANSWER_LIMIT if bounded else limit, stdin, bounded,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            cwd=cwd, pass_fds=pass_fds,
        )
    except UnicodeDecodeError as exc:
        raise errors.GuardenError(
            f"{argv[0]} printed output that is not UTF-8: {errors.oneline(str(exc))}"
        ) from None
    if bounded and finished.returncode in (137, -9):
        raise errors.GuardenError(f"{bounded} was killed", errors.HOST_NOT_AS_ASSUMED)
    return Result(tuple(argv), finished.returncode, finished.stdout, finished.stderr)


def run(argv: list[str] | tuple[str, ...], stdin: str | None = None,
        cwd: str | Path | None = None, bounded: str = "",
        pass_fds: tuple[int, ...] = (), limit: float | None = LIMIT) -> Result:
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
    result = call(argv, stdin=stdin, cwd=cwd, bounded=bounded, pass_fds=pass_fds, limit=limit)
    if not result.ok:
        detail = result.stderr.strip() or result.stdout.strip()
        raise errors.GuardenError(
            f"{result.argv[0]} exited {result.returncode}" + (f": {detail}" if detail else ""),
            errors.HOST_NOT_AS_ASSUMED,
        )
    return result


def began(pid: int) -> int | None:
    """When the process `pid` began, in clock ticks since boot, or None when none runs.
    A pid is given out again; the pid and this name one process."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    state, *fields = stat.rpartition(")")[2].split()
    return None if state == "Z" else int(fields[18])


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
    golden VM: `ls -ld /home/guarden` answers "No such file or directory").

    **So the passwd home is NOT used here, and the reason is measured rather
    than tidy.** A `HOME` naming a directory that is not there is a `HOME`
    that a program can create: Python's `os.makedirs(os.path.expanduser("~/x"))`
    under `HOME=/home/guarden` answers "makedirs ok" — it CREATES the
    directory the install phase deliberately does not have. A `HOME` that exists is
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
    path `sourcetree`'s store walk and `paths.PODMAN_STORE` name, and every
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
    is not always there. `images.podman` has always set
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
    does any work, and a `0700` root directory is not one any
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
