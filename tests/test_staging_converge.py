"""Staging directories old and new: convergence refuses a link."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import errors, hose, projects


class StagingConvergeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name) / "staging"
        self.root.mkdir()
        self.target = self.root / "solo"
        self.target.mkdir()
        os.chmod(self.target, 0o755)
        uid, gid = os.getuid(), os.getgid()
        patches = [
            mock.patch.object(projects.paths, "STAGING", self.root),
            mock.patch.object(projects, "load", return_value={"solo": object()}),
            mock.patch.object(
                projects.pwd,
                "getpwnam",
                return_value=SimpleNamespace(pw_uid=uid),
            ),
            mock.patch.object(
                projects.grp,
                "getgrnam",
                return_value=SimpleNamespace(gr_gid=gid),
            ),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self) -> None:
        self._directory.cleanup()

    def test_an_old_style_directory_is_drift_until_converged(self) -> None:
        self.assertFalse(projects.staging_converged())
        projects.converge_staging()
        self.assertTrue(projects.staging_converged())
        info = self.target.stat()
        self.assertEqual(stat.S_IMODE(info.st_mode), projects.STAGING_MODE)
        self.assertEqual(info.st_uid, os.getuid())

    def test_a_chown_failure_is_one_named_host_error(self) -> None:
        with mock.patch.object(
            os, "fchown", side_effect=OSError(1, "Operation not permitted")
        ):
            with self.assertRaises(errors.GuardenError) as raised:
                projects.converge_staging()
        self.assertEqual(raised.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn(str(self.target), raised.exception.message)

    def test_a_mkdir_failure_is_one_named_host_error(self) -> None:
        with mock.patch.object(
            Path, "mkdir", side_effect=OSError(13, "Permission denied")
        ):
            with self.assertRaises(errors.GuardenError) as raised:
                projects._make_staging("solo")
        self.assertEqual(raised.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn(str(self.target), raised.exception.message)

    def test_a_linked_directory_is_not_followed(self) -> None:
        outside = Path(self._directory.name) / "outside"
        outside.mkdir()
        os.chmod(outside, 0o755)
        self.target.rmdir()
        self.target.symlink_to(outside, target_is_directory=True)
        self.assertFalse(projects.staging_converged())
        with self.assertRaises(errors.GuardenError):
            projects.converge_staging()
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o755)

    def test_hose_refuses_before_unpacking_an_old_style_directory(self) -> None:
        project = SimpleNamespace(name="solo")
        with mock.patch.object(
            projects, "staging_dir_ready", return_value=False
        ):
            with self.assertRaises(errors.GuardenError) as raised:
                hose._staging_ready(project)
        self.assertEqual(raised.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn("soil install --apply", raised.exception.message)

    def test_hose_accepts_a_converged_directory(self) -> None:
        project = SimpleNamespace(name="solo")
        with mock.patch.object(
            projects, "staging_dir_ready", return_value=True
        ):
            hose._staging_ready(project)

    def test_staging_dir_ready_is_the_shared_check(self) -> None:
        self.assertFalse(projects.staging_dir_ready("solo"))
        os.chmod(self.target, projects.STAGING_MODE)
        self.assertTrue(projects.staging_dir_ready("solo"))


if __name__ == "__main__":
    unittest.main()
