"""A guarden host in a temporary directory: real files, records and locks.

Only commands are answered here; each test says what they answer.
"""

from __future__ import annotations

import fcntl
import importlib
import os
import pkgutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import guarden
from guarden import config, errors, manifest, paths, registry, tool, users

MODULES = [importlib.import_module(f"guarden.{found.name}")
           for found in pkgutil.iter_modules(guarden.__path__)]
SHIPPED = Path(__file__).resolve().parents[2]

ME = (os.getuid(), os.getgid())
ADMIN = 1777
NOW = "2026-12-30T00:00:00Z"


def record(service: str, **fields) -> registry.Registry:
    workload, _, environment = service.rpartition("-")
    base = {"service": service, "workload": workload, "project": workload,
            "environment": environment, "uid": ME[0], "created": NOW}
    return registry.Registry(**{**base, **fields})


def instance(ref: str) -> registry.Instance:
    return registry.Instance(ref=ref, escaped_ref=ref, created=NOW)


def answer(stdout: str = "", code: int = 0, stderr: str = "") -> tool.Result:
    return tool.Result(argv=(), returncode=code, stdout=stdout, stderr=stderr)


class TempHost(unittest.TestCase):
    def setUp(self) -> None:
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name).resolve()
        for module in MODULES:
            for name, value in list(vars(module).items()):
                if isinstance(value, Path):
                    self.replace(module, name, self.inside(value))
                elif isinstance(value, tuple) and any(isinstance(one, Path) for one in value):
                    self.replace(module, name, tuple(map(self.inside, value)))
        self.replace(users, "group_id", lambda _name: ME[1])
        self.replace(users, "passwd_entries", lambda: {
            "operator": (ADMIN, ADMIN), **dict.fromkeys(registry.names(), ME)})
        self.replace(tool, "call", self.command)
        self.replace(tool, "run", self.command)
        self.replace(tool, "runuser_as", lambda account, *argv: ["as", account, *argv])
        self.commands: list[list[str]] = []
        for path in (paths.REGISTRY, paths.SERVICES, paths.ETC_GUARDEN):
            path.mkdir(parents=True)

    def inside(self, path: Path) -> Path:
        if not path.is_absolute() or path.is_relative_to(SHIPPED):
            return path
        return self.root / path.relative_to("/")

    def replace(self, target, name: str, value) -> None:
        self.enterContext(mock.patch.object(target, name, value))

    def command(self, argv, stdin=None, **_options) -> tool.Result:
        self.commands.append([str(word) for word in argv])
        return self.answers(self.commands[-1], stdin)

    def answers(self, argv: list[str], stdin: str | None) -> tool.Result:
        return answer()

    def locked(self, name: str) -> bool:
        paths.LOCKS.mkdir(parents=True, exist_ok=True)
        with open(paths.lock_path(name), "a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def put(self, path: Path, content: str | bytes = "") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        return path

    def config(self, *modules: str, ingress: str = "") -> config.Config:
        enabled = ", ".join(f'"{module}"' for module in modules)
        self.put(paths.GUARDEN_TOML, f"""
[host]
interface = "eth0"
admin_user = "operator"
[ingress]
alias = "10.0.2.2"
publication_range = [20000, 32767]
{ingress}
[modules]
enabled = [{enabled}]
[[environments]]
name = "production"
kind = "slot"
[[environments]]
name = "staging"
kind = "slot"
[[environments]]
name = "preview"
kind = "instance"
cap = 9
""")
        return config.load()

    def manifest(self, text: str) -> manifest.Manifest:
        return manifest.read(self.put(self.root / "parsed" / "service.yml", text))

    def refused(self, code: int, *words: str):
        return _Refused(self, code, words)


class _Refused:
    def __init__(self, case: unittest.TestCase, code: int, words: tuple[str, ...]) -> None:
        self.case, self.code, self.words = case, code, words
        self.message = ""

    def __enter__(self) -> _Refused:
        return self

    def __exit__(self, kind, error, _trace) -> bool:
        if not isinstance(error, errors.GuardenError):
            if kind is None:
                self.case.fail("nothing was refused")
            return False
        self.message = error.message
        self.case.assertEqual(error.code, self.code, error.message)
        self.case.assertNotIn("\n", error.message)
        for word in self.words:
            self.case.assertIn(str(word), error.message)
        return True
