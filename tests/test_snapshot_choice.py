"""Which snapshot a fork takes, and what `pin sync` does about one that is not there."""

from __future__ import annotations

import contextlib
import io
import unittest
from types import SimpleNamespace
from unittest import mock

from guarden import lineage, reconcile, registry, snapper


class SnapshotChoiceTest(unittest.TestCase):
    def test_a_volume_name_with_a_dash_is_compared_with_its_seed(self) -> None:
        seed = registry.Seed(service="app-production", volume="my-data", number=3)
        with (
            mock.patch.object(snapper, "newest_number", side_effect=[3, 4]),
            mock.patch.object(snapper, "create") as create,
        ):
            number = lineage._newest_or_take(
                "app-production-my-data", seed, "app-production", "my-data", "now", bool
            )
        create.assert_called_once()
        self.assertEqual(number, 4)

    def test_a_configuration_without_snapshots_is_a_warning(self) -> None:
        want = SimpleNamespace(
            config="app-data", number=3, snapshot="app:data@3", author="pin"
        )
        state = reconcile.Configuration(config="app-data", entries=[])
        said = io.StringIO()
        with mock.patch.object(snapper, "mark") as mark, contextlib.redirect_stderr(said):
            self.assertEqual(reconcile._add([want], {"app-data": state}), [])
        mark.assert_not_called()
        self.assertIn("holds no snapshot 3", said.getvalue())


if __name__ == "__main__":
    unittest.main()
