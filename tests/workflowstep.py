#!/usr/bin/env python3
"""Print the shell script CI would run from the shipped poke workflow for one event.

usage: workflowstep.py <template> <push|delete> <branch|tag> <ref>

It knows the `on:`, `if:` and `env:` forms the template uses and fails on any other.
A workflow the event does not start prints nothing. GitHub never expands an `env:`
value into the script, so an expression left inside `run:` is refused.
"""

from __future__ import annotations

import re
import shlex
import sys

import yaml

DEFAULT_BRANCH = "develop"


def contexts(event: str, kind: str, ref: str) -> dict[str, str]:
    known = {"github.event_name": event, "secrets.HOSE_POKE_KEY": ""}
    if event == "push":
        prefix = "refs/heads/" if kind == "branch" else "refs/tags/"
        return known | {"github.ref_name": ref, "github.event.ref": prefix + ref,
                        "github.event.ref_type": ""}
    return known | {"github.ref_name": DEFAULT_BRANCH, "github.event.ref": ref,
                    "github.event.ref_type": kind}


def value(expression: str, known: dict[str, str]) -> str:
    return known[re.fullmatch(r"\$\{\{ (\S+) \}\}", expression)[1]]


def holds(condition: str, known: dict[str, str]) -> bool:
    body = re.fullmatch(r"\$\{\{ (.+) \}\}", condition)[1]
    terms = [re.fullmatch(r"(\S+) == '([^']*)'", term) for term in body.split(" && ")]
    return all(known[term[1]] == term[2] for term in terms)


def starts(triggers: dict, event: str, kind: str) -> bool:
    if event not in triggers:
        return False
    rules = triggers[event]
    if rules is None:
        return True
    if rules != {"branches": ["**"]}:
        raise SystemExit(f"error: this reader does not know the trigger {rules}")
    return kind == "branch"


def main(template: str, event: str, kind: str, ref: str) -> int:
    with open(template, encoding="utf-8") as handle:
        workflow = yaml.safe_load(handle)
    known = contexts(event, kind, ref)
    # YAML 1.1 reads the key `on` as true.
    if not starts(workflow[True], event, kind):
        return 0
    for step in workflow["jobs"]["poke"]["steps"]:
        if "run" not in step or not holds(step["if"], known):
            continue
        if "${{" in step["run"] or step.get("shell") != "bash":
            sys.stderr.write(f"error: the {step['name']} step has an expression in its "
                             f"script, or does not ask for bash and its pipefail\n")
            return 1
        for key, expression in step["env"].items():
            if "secrets." not in expression:
                print(f"export {key}={shlex.quote(value(expression, known))}")
        print(step["run"].replace("box.example.com", "127.0.0.1").replace("-p 2222", "-p 22"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
