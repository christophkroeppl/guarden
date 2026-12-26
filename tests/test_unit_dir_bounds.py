"""A registry key is a name an operator can edit, and never a way out of the home."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from guarden import paths, units

ME = (os.getuid(), os.getgid())


class UnitDirBoundsTest(unittest.TestCase):
    def setUp(self) -> None:
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        root = Path(held.name)
        for name, value in (("SERVICES", root / "services"), ("PREFIX", root / "prefix")):
            patched = mock.patch.object(paths, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        self.outside = root / "outside"
        self.refs = [str(self.outside), "../../../outside", "x"]
        self.dropins = {}
        for ref in (None, *self.refs):
            dropin = units.unit_dir("shop", ref) / "web.container.d" / units.LEGACY_ORDER_DROPIN
            (paths.SERVICES / "shop" / "home" / (ref or "")).mkdir(parents=True, exist_ok=True)
            dropin.parent.mkdir(parents=True, exist_ok=True)
            dropin.write_text("marker")
            dropin.parent.chmod(0o755)
            self.dropins[ref] = dropin

    def test_the_repair_passes_over_a_key_that_leaves_the_home(self) -> None:
        changed = units.repair_unit_dirs("shop", ME, self.refs)
        self.assertEqual(self.dropins[self.refs[0]].parent.stat().st_mode & 0o777, 0o755)
        self.assertEqual(self.dropins[None].parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.dropins["x"].parent.stat().st_mode & 0o777, 0o700)
        self.assertFalse([path for path in changed if "outside" in str(path)])

    def test_the_legacy_order_sweep_passes_over_a_key_that_leaves_the_home(self) -> None:
        removed = units.drop_legacy_order("shop", self.refs)
        self.assertEqual(self.dropins[self.refs[0]].read_text(), "marker")
        self.assertEqual(removed, [self.dropins[None], self.dropins["x"]])


if __name__ == "__main__":
    unittest.main()
