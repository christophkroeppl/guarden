"""A second removal of one configuration finds it gone and asks snapper for nothing."""

from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from guarden import conf, paths, snapper, tool, volumes


class DeleteConfigTest(unittest.TestCase):
    def test_a_configuration_removed_while_this_one_waited_is_left_alone(self) -> None:
        present = [True]

        @contextmanager
        def another_removal_had_the_lock(*_names):
            present[0] = False
            yield

        with (
            tempfile.TemporaryDirectory() as held,
            mock.patch.object(paths, "SERVICES", Path(held)),
            mock.patch.object(conf, "lock", another_removal_had_the_lock),
            mock.patch.object(snapper, "configuration_exists", lambda _name: present[0]),
            mock.patch.object(tool, "run") as run,
        ):
            (Path(held) / "shop" / "state" / "data").mkdir(parents=True)
            volumes.delete_config("shop", "data", (os.getuid(), os.getgid()))
        run.assert_not_called()

    def test_what_a_killed_removal_left_sealed_is_given_back_on_the_next(self) -> None:
        with (
            mock.patch.object(conf, "lock"),
            mock.patch.object(snapper, "configuration_exists", return_value=False),
            mock.patch.object(volumes, "_give_back") as give_back,
        ):
            volumes.delete_config("shop", "data", (1000, 1000))
        give_back.assert_called_once()

    def test_snapper_makes_a_configuration_only_behind_a_sealed_path(self) -> None:
        sealed = [False]
        seen = []

        @contextmanager
        def seal(_path):
            sealed[0] = True
            yield
            sealed[0] = False

        with (
            mock.patch.object(conf, "lock"),
            mock.patch.object(volumes, "create_subvolume"),
            mock.patch.object(volumes, "_payload"),
            mock.patch.object(volumes, "_give_back"),
            mock.patch.object(volumes, "canonical_values", return_value=[]),
            mock.patch.object(snapper, "configuration_exists", return_value=False),
            mock.patch.object(volumes.servicetree, "sealed", seal),
            mock.patch.object(tool, "run", lambda argv: seen.append((argv[3], sealed[0]))),
        ):
            volumes.create_state("shop", "data", None, (1000, 1000))
        self.assertEqual(seen, [("create-config", True)])


if __name__ == "__main__":
    unittest.main()
