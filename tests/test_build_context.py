"""The build's scratch copy is in the service's home, so it can be swapped at any moment."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import manifest, paths, servicetree, tool, users, weedr

ENTRY = manifest.Build(
    container="web", dockerfile="Containerfile", context="app", image="localhost/shop:latest"
)


class BuildContextTest(unittest.TestCase):
    def setUp(self) -> None:
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        root = Path(held.name)
        self.home = root / "services" / "shop" / "home"
        self.outside = root / "outside"
        for tree in (self.home, self.outside):
            (tree / "app").mkdir(parents=True)
            (tree / "app" / "Containerfile").write_text("FROM scratch\n")
        self.podman = mock.Mock(
            return_value=SimpleNamespace(ok=True, returncode=0, stdout="", stderr="")
        )
        for target, name, value in (
            (paths, "SERVICES", root / "services"),
            (users, "passwd_entries", lambda: {"shop": (os.getuid(), os.getgid())}),
            (tool, "call", self.podman),
        ):
            patched = mock.patch.object(target, name, value)
            patched.start()
            self.addCleanup(patched.stop)

    def build(self) -> list[str]:
        return weedr._build_declared(self.home, self.home, "shop", [ENTRY], lambda _: None)

    def test_a_scratch_swapped_for_a_link_after_the_copy_is_refused(self) -> None:
        real = servicetree.copy

        def copy_then_swap(source, target, *args, **kwargs):
            real(source, target, *args, **kwargs)
            target.rename(self.home / "kept")
            target.symlink_to(self.outside)

        with mock.patch.object(servicetree, "copy", copy_then_swap):
            with self.assertRaises(servicetree.Refused):
                self.build()
        self.assertEqual(os.listdir(self.outside / "app"), ["Containerfile"])
        self.assertFalse([call for call in self.podman.call_args_list if "build" in call.args[0]])

    def test_an_ordinary_context_is_built(self) -> None:
        with mock.patch.object(servicetree, "_give"):
            self.assertEqual(self.build(), [ENTRY.image])
        self.assertEqual(sorted(os.listdir(self.home)), ["app"])


if __name__ == "__main__":
    unittest.main()
