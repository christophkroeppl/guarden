#!/usr/bin/env python3
"""Run a weedr verb, and act as a service user at the moment before one command.

usage: swap-before.py <word> <user> <shell> <log> -- <weedr args...>

A service's own processes run while root works, and what they do between two of
root's steps is a matter of luck. This puts it at the worst moment every time:
the first command that carries <word> is held back until <shell> has run as
<user>, and its exit code is written to <log>. Every command is the real one.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from guarden import tool, weedr


def main(argv: list[str]) -> int:
    word, user, shell, log = argv[:4]
    real = tool.call

    def swap_then_run(command, *args, **kwargs):
        if word in command and not Path(log).exists():
            swap = subprocess.run(["runuser", "-u", user, "--", "sh", "-c", shell],
                                  cwd="/", capture_output=True, check=False)
            Path(log).write_text(f"{swap.returncode}\n", encoding="utf-8")
        return real(command, *args, **kwargs)

    tool.call = swap_then_run
    sys.argv = ["weedr", *argv[5:]]
    return weedr.main()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
