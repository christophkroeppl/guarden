#!/usr/bin/env python3
"""Print one step of the shipped poke workflow as the shell script CI would run.

usage: workflowstep.py <template> <step> <ref>

GitHub puts the `env:` values into the environment and never into the script, so
an expression left inside `run:` is refused here.
"""

from __future__ import annotations

import shlex
import sys

import yaml


def main(template: str, name: str, ref: str) -> int:
    with open(template, encoding="utf-8") as handle:
        steps = yaml.safe_load(handle)["jobs"]["poke"]["steps"]
    step = next(item for item in steps if item.get("name") == name)
    if "${{" in step["run"]:
        sys.stderr.write(f"error: the {name} step has an expression inside its script\n")
        return 1
    if step.get("shell") != "bash":
        sys.stderr.write(f"error: the {name} step does not ask for bash, so no pipefail\n")
        return 1
    known = {
        "${{ secrets.HOSE_POKE_KEY }}": None,
        "${{ github.ref_name }}": ref,
        "${{ github.event.ref }}": ref,
    }
    for key, expression in step["env"].items():
        value = known[expression]
        if value is not None:
            print(f"export {key}={shlex.quote(value)}")
    print(step["run"].replace("box.example.com", "127.0.0.1").replace("-p 2222", "-p 22"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
