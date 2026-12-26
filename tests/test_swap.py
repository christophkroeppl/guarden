"""Unit tests for ``guarden.swap`` — swapfile provisioning on a dedicated,
uncompressed btrfs subvolume (spec 8.7).

All host tool calls go through `hosttool.run`, which is mocked, and every
filesystem path is staged under a scratch directory, so nothing real is
touched.
"""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr
from pathlib import Path
from unittest import mock

import guarden.swap as swap_mod
from guarden import hosttool as h
from guarden import soil as soil_mod
from guarden.swap import (
    SwapError,
    activate_swapfile,
    create_swapfile,
    provision_swap_subvolume,
    provision_swapfile,
    read_memtotal_gib,
    storage_items,
    swap_size_gib,
)


@contextmanager
def _noop_lock(_name):
    yield

GiB = 1024 * 1024 * 1024


def _result(out="", code=0, err=""):
    return h.Result(("btrfs",), code, out, err)


class SwapSizingTest(unittest.TestCase):
    def test_at_or_below_64_is_double(self):
        self.assertEqual(swap_size_gib(1), 2)
        self.assertEqual(swap_size_gib(32), 64)
        self.assertEqual(swap_size_gib(64), 128)

    def test_65_to_128_is_one_to_one(self):
        self.assertEqual(swap_size_gib(65), 65)
        self.assertEqual(swap_size_gib(100), 100)
        self.assertEqual(swap_size_gib(128), 128)

    def test_above_128_is_half_rounded_up(self):
        self.assertEqual(swap_size_gib(129), 65)
        self.assertEqual(swap_size_gib(200), 100)
        self.assertEqual(swap_size_gib(201), 101)

    def test_nonpositive_ram_raises(self):
        with self.assertRaises(SwapError):
            swap_size_gib(0)
        with self.assertRaises(SwapError):
            swap_size_gib(-5)


class SwapMemTotalTest(unittest.TestCase):
    def test_reads_memtotal_and_rounds_up(self):
        with tempfile.TemporaryDirectory() as td:
            meminfo = Path(td) / "meminfo"
            meminfo.write_text("MemTotal:       33554432 kB\n")
            self.assertEqual(read_memtotal_gib(meminfo), 32)
            meminfo.write_text("MemTotal:       34603009 kB\n")
            self.assertEqual(read_memtotal_gib(meminfo), 34)

    def test_unreadable_ram_raises(self):
        with self.assertRaises(SwapError):
            read_memtotal_gib(Path("/nonexistent/meminfo"))

    def test_no_memtotal_line_raises(self):
        with tempfile.TemporaryDirectory() as td:
            meminfo = Path(td) / "meminfo"
            meminfo.write_text("SwapTotal:       0 kB\n")
            with self.assertRaises(SwapError):
                read_memtotal_gib(meminfo)

    def test_malformed_memtotal_value_raises_swap_error(self):
        with tempfile.TemporaryDirectory() as td:
            meminfo = Path(td) / "meminfo"
            meminfo.write_text("MemTotal:       banana kB\n")
            with self.assertRaises(SwapError):
                read_memtotal_gib(meminfo)


class SwapSubvolumeTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.subvolume = Path(self.td.name) / "swap"

    def tearDown(self):
        self.td.cleanup()

    def test_exists_when_btrfs_show_succeeds(self):
        with mock.patch.object(swap_mod.h, "run", return_value=_result()):
            self.assertTrue(swap_mod._swap_subvolume_exists(self.subvolume))

    def test_exists_false_when_btrfs_show_fails(self):
        with mock.patch.object(swap_mod.h, "run", return_value=_result(code=1)):
            self.assertFalse(swap_mod._swap_subvolume_exists(self.subvolume))

    def test_compression_disabled_true(self):
        with mock.patch.object(
            swap_mod.h, "run", return_value=_result(out="compression=none")
        ):
            self.assertTrue(swap_mod._swap_compression_disabled(self.subvolume))

    def test_compression_disabled_false(self):
        with mock.patch.object(
            swap_mod.h, "run", return_value=_result(out="compression=zstd")
        ):
            self.assertFalse(swap_mod._swap_compression_disabled(self.subvolume))

    def test_provision_creates_when_missing(self):
        calls = []

        def fake_run(*argv):
            calls.append(argv)
            if argv[:3] == ("btrfs", "subvolume", "show"):
                return _result(code=1)
            return _result()

        with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
            provision_swap_subvolume(self.subvolume)
        self.assertEqual(
            calls,
            [
                ("btrfs", "subvolume", "show", str(self.subvolume)),
                ("btrfs", "subvolume", "create", str(self.subvolume)),
                ("btrfs", "property", "set", str(self.subvolume), "compression", "none"),
            ],
        )

    def test_provision_noop_when_exists_and_compressed_off(self):
        calls = []

        def fake_run(*argv):
            calls.append(argv)
            return _result()

        with (
            mock.patch.object(swap_mod, "_swap_subvolume_exists", return_value=True),
            mock.patch.object(swap_mod, "_swap_compression_disabled", return_value=True),
            mock.patch.object(swap_mod.h, "run", side_effect=fake_run),
        ):
            provision_swap_subvolume(self.subvolume)
        self.assertEqual(calls, [])

    def test_provision_sets_compression_when_missing(self):
        calls = []

        def fake_run(*argv):
            calls.append(argv)
            if argv[:3] == ("btrfs", "subvolume", "show"):
                return _result()
            if argv[:5] == ("btrfs", "property", "get", str(self.subvolume), "compression"):
                return _result(out="compression=zstd")
            return _result()

        with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
            provision_swap_subvolume(self.subvolume)
        self.assertEqual(
            calls,
            [
                ("btrfs", "subvolume", "show", str(self.subvolume)),
                ("btrfs", "property", "get", str(self.subvolume), "compression"),
                ("btrfs", "property", "get", str(self.subvolume), "compression"),
                ("btrfs", "property", "set", str(self.subvolume), "compression", "none"),
            ],
        )


class SwapSubvolumeNocowTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.subvolume = Path(self.td.name) / "swap"

    def tearDown(self):
        self.td.cleanup()

    def test_create_sets_compression_property_only(self):
        calls = []

        def fake_run(*argv):
            calls.append(argv)
            if argv[:3] == ("btrfs", "subvolume", "show"):
                return _result(code=1)
            return _result()

        with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
            provision_swap_subvolume(self.subvolume)
        self.assertNotIn(("chattr", "+C", str(self.subvolume)), calls)
        self.assertEqual(
            calls,
            [
                ("btrfs", "subvolume", "show", str(self.subvolume)),
                ("btrfs", "subvolume", "create", str(self.subvolume)),
                ("btrfs", "property", "set", str(self.subvolume), "compression", "none"),
            ],
        )

    def test_existing_subvolume_sets_compression_property_only(self):
        calls = []

        def fake_run(*argv):
            calls.append(argv)
            if argv[:3] == ("btrfs", "subvolume", "show"):
                return _result()
            if argv[:5] == ("btrfs", "property", "get", str(self.subvolume), "compression"):
                return _result(out="compression=zstd")
            return _result()

        with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
            provision_swap_subvolume(self.subvolume)
        self.assertNotIn(("chattr", "+C", str(self.subvolume)), calls)
        self.assertIn(
            ("btrfs", "property", "set", str(self.subvolume), "compression", "none"),
            calls,
        )

    def test_set_compression_disabled_noop_when_already_none(self):
        calls = []

        def fake_run(*argv):
            calls.append(argv)
            if argv[:5] == ("btrfs", "property", "get", str(self.subvolume), "compression"):
                return _result(out="compression=none")
            return _result()

        with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
            swap_mod._set_compression_disabled(self.subvolume)
        self.assertEqual(
            calls,
            [("btrfs", "property", "get", str(self.subvolume), "compression")],
        )

    def test_set_compression_disabled_sets_property_when_not_none(self):
        calls = []

        def fake_run(*argv):
            calls.append(argv)
            if argv[:5] == ("btrfs", "property", "get", str(self.subvolume), "compression"):
                return _result(out="compression=zstd")
            return _result()

        with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
            swap_mod._set_compression_disabled(self.subvolume)
        self.assertNotIn(("chattr", "+C", str(self.subvolume)), calls)
        self.assertEqual(
            calls,
            [
                ("btrfs", "property", "get", str(self.subvolume), "compression"),
                ("btrfs", "property", "set", str(self.subvolume), "compression", "none"),
            ],
        )


class SwapfileCreateTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.swapfile = Path(self.td.name) / "swapfile"

    def tearDown(self):
        self.td.cleanup()

    def test_creates_new_swapfile(self):
        with mock.patch.object(swap_mod.h, "run", return_value=_result()) as run:
            create_swapfile(self.swapfile, 2)
        called = [c.args for c in run.call_args_list]
        self.assertIn(("chattr", "-m", str(self.swapfile)), called)
        self.assertIn(("chattr", "+C", str(self.swapfile)), called)
        self.assertIn(("fallocate", "-l", str(2 * GiB), str(self.swapfile)), called)
        self.assertIn(("chmod", "600", str(self.swapfile)), called)
        self.assertIn(("mkswap", str(self.swapfile)), called)
        self.assertNotIn(("truncate", "-s", str(2 * GiB), str(self.swapfile)), called)
        self.assertLess(
            called.index(("chattr", "-m", str(self.swapfile))),
            called.index(("chattr", "+C", str(self.swapfile))),
        )
        self.assertLess(
            called.index(("chattr", "+C", str(self.swapfile))),
            called.index(("fallocate", "-l", str(2 * GiB), str(self.swapfile))),
        )

    def test_active_correct_size_is_noop(self):
        self.swapfile.touch()
        os.truncate(self.swapfile, 4 * GiB)
        with mock.patch.object(
            swap_mod.h, "run", return_value=_result(out=str(self.swapfile))
        ) as run:
            create_swapfile(self.swapfile, 4)
        called = [c.args for c in run.call_args_list]
        self.assertIn(("swapon", "--show=NAME", "--noheadings"), called)
        self.assertNotIn(("swapon", str(self.swapfile)), called)
        self.assertNotIn(("truncate", "-s", str(4 * GiB), str(self.swapfile)), called)
        self.assertNotIn(("mkswap", str(self.swapfile)), called)

    def test_active_size_drift_refused(self):
        self.swapfile.touch()
        os.truncate(self.swapfile, 2 * GiB)
        with mock.patch.object(
            swap_mod.h, "run", return_value=_result(out=str(self.swapfile))
        ):
            with self.assertRaises(SwapError):
                create_swapfile(self.swapfile, 4)

    def test_inactive_replaced_in_place(self):
        self.swapfile.touch()
        os.truncate(self.swapfile, 2 * GiB)
        calls = []

        def fake_run(*argv):
            calls.append(argv)
            if argv[:1] == ("swapon",) and len(argv) == 2 and argv[1] == "--show=NAME":
                return _result()
            return _result()

        with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
            create_swapfile(self.swapfile, 4)
        self.assertNotIn(("swapoff", str(self.swapfile)), calls)
        self.assertTrue(self.swapfile.exists())
        self.assertIn(("chattr", "-m", str(self.swapfile)), calls)
        self.assertIn(("chattr", "+C", str(self.swapfile)), calls)
        self.assertIn(("fallocate", "-l", str(4 * GiB), str(self.swapfile)), calls)
        self.assertIn(("chmod", "600", str(self.swapfile)), calls)
        self.assertIn(("mkswap", str(self.swapfile)), calls)
        self.assertNotIn(("truncate", "-s", str(4 * GiB), str(self.swapfile)), calls)
        self.assertLess(
            calls.index(("chattr", "-m", str(self.swapfile))),
            calls.index(("chattr", "+C", str(self.swapfile))),
        )

    def test_invalid_size_raises(self):
        with self.assertRaises(SwapError):
            create_swapfile(self.swapfile, 0)

    def test_missing_subvolume_raises_swap_error(self):
        with mock.patch.object(swap_mod.h, "run", return_value=_result(out="")):
            with self.assertRaises(SwapError):
                create_swapfile(Path(self.td.name) / "missing" / "swapfile", 1)

    def test_failed_chattr_or_fallocate_raises_swap_error(self):
        for failing in (
            ("chattr", "-m", str(self.swapfile)),
            ("chattr", "+C", str(self.swapfile)),
            ("fallocate", "-l", str(1 * GiB), str(self.swapfile)),
        ):
            with self.subTest(failing=failing[0:2]):
                calls = []

                def fake_run(*argv, _failing=failing, _calls=calls):
                    _calls.append(argv)
                    if argv[:1] == ("swapon",) and len(argv) == 2 and argv[1] == "--show=NAME":
                        return _result()
                    if argv == _failing:
                        return _result(code=1, err="Operation not permitted")
                    return _result()

                with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
                    with self.assertRaises(SwapError):
                        create_swapfile(self.swapfile, 1)
                cmds = [c[:2] for c in calls]
                self.assertNotIn(("mkswap", str(self.swapfile)), calls)
                if failing[:2] == ("fallocate", "-l"):
                    self.assertNotIn(("chmod", "600"), cmds)


class SwapfileActivateTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.swapfile = Path(self.td.name) / "swapfile"

    def tearDown(self):
        self.td.cleanup()

    def test_activates_when_inactive(self):
        with mock.patch.object(
            swap_mod.h, "run", return_value=_result()
        ) as run:
            activate_swapfile(self.swapfile)
        run.assert_any_call("swapon", str(self.swapfile))

    def test_noop_when_active(self):
        with mock.patch.object(
            swap_mod.h, "run", return_value=_result(out=str(self.swapfile))
        ) as run:
            activate_swapfile(self.swapfile)
        called = [c.args for c in run.call_args_list]
        self.assertIn(("swapon", "--show=NAME", "--noheadings"), called)
        self.assertNotIn(("swapon", str(self.swapfile)), called)

    def test_exact_active_path_matching(self):
        with mock.patch.object(
            swap_mod.h,
            "run",
            return_value=_result(out="/var/swap/swapfile\n"),
        ):
            self.assertFalse(swap_mod._swapfile_active(Path("/swap/swapfile")))


class SwapfileProvisionTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.subvolume = Path(self.td.name) / "swap"
        self.swapfile = Path(self.td.name) / "swapfile"
        self.fstab = Path(self.td.name) / "fstab"

    def tearDown(self):
        self.td.cleanup()

    def test_refuses_missing_subvolume(self):
        with mock.patch.object(swap_mod.h, "run", return_value=_result(code=1)):
            with self.assertRaises(SwapError):
                provision_swapfile(self.swapfile, 2, self.subvolume, self.fstab)

    def test_refuses_uncompressed_subvolume(self):
        def fake_run(*argv):
            if argv[:3] == ("btrfs", "subvolume", "show"):
                return _result()
            if argv[:5] == ("btrfs", "property", "get", str(self.subvolume), "compression"):
                return _result(out="compression=zstd")
            return _result()
        with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
            with self.assertRaises(SwapError):
                provision_swapfile(self.swapfile, 2, self.subvolume, self.fstab)

    def test_unreadable_ram_refuses_on_provisioning_path(self):
        with self.assertRaises(SwapError):
            provision_swapfile(
                self.swapfile,
                size_gib=None,
                subvolume=self.subvolume,
                fstab=self.fstab,
                meminfo_path=Path(self.td.name) / "no-meminfo",
            )

    def test_provisions_activates_and_persists(self):
        def fake_run(*argv):
            if argv[:3] == ("btrfs", "subvolume", "show"):
                return _result()
            if argv[:5] == ("btrfs", "property", "get", str(self.subvolume), "compression"):
                return _result(out="compression=none")
            if argv[:1] == ("swapon",) and len(argv) == 2 and argv[1] == "--show=NAME":
                return _result()
            return _result()
        with (
            mock.patch.object(swap_mod.h, "run", side_effect=fake_run),
            mock.patch.object(swap_mod.h, "lock", side_effect=_noop_lock),
        ):
            provision_swapfile(self.swapfile, 2, self.subvolume, self.fstab)
        self.assertTrue(self.fstab.is_file())
        self.assertIn(
            f"{self.swapfile} none swap defaults,noatime,nofail 0 0",
            self.fstab.read_text(encoding="utf-8"),
        )

    def test_fstab_written_atomically_with_mode_0644(self):
        with (
            mock.patch.object(swap_mod.h, "lock", side_effect=_noop_lock) as lock,
            mock.patch.object(swap_mod.h, "write_file", wraps=swap_mod.h.write_file) as write,
        ):
            swap_mod._persist_fstab(self.swapfile, self.fstab)
        lock.assert_called_once_with("swap-fstab")
        write.assert_called_once()
        self.assertEqual(write.call_args.args[2], 0o644)
        self.assertEqual(self.fstab.stat().st_mode & 0o777, 0o644)
        self.assertEqual(
            self.fstab.read_text(encoding="utf-8"),
            f"{self.swapfile} none swap defaults,noatime,nofail 0 0\n",
        )

    def test_fstab_preserves_existing_mode(self):
        self.fstab.write_text("/dev/sda1 / ext4 defaults 0 1\n", encoding="utf-8")
        self.fstab.chmod(0o640)
        with (
            mock.patch.object(swap_mod.h, "lock", side_effect=_noop_lock),
            mock.patch.object(swap_mod.h, "write_file", wraps=swap_mod.h.write_file) as write,
        ):
            swap_mod._persist_fstab(self.swapfile, self.fstab)
        write.assert_called_once()
        self.assertEqual(write.call_args.args[2], 0o640)
        self.assertEqual(self.fstab.stat().st_mode & 0o777, 0o640)

    def test_fstab_append_preserves_missing_trailing_newline(self):
        self.fstab.write_text("/dev/sda1 / ext4 defaults 0 1", encoding="utf-8")
        with mock.patch.object(swap_mod.h, "lock", side_effect=_noop_lock):
            swap_mod._persist_fstab(self.swapfile, self.fstab)
        self.assertEqual(
            self.fstab.read_text(encoding="utf-8"),
            "/dev/sda1 / ext4 defaults 0 1\n"
            f"{self.swapfile} none swap defaults,noatime,nofail 0 0\n",
        )

    def test_fstab_commented_out_entry_still_writes(self):
        line = f"{self.swapfile} none swap defaults,noatime,nofail 0 0\n"
        self.fstab.write_text(f"# {line}", encoding="utf-8")
        with mock.patch.object(swap_mod.h, "lock", side_effect=_noop_lock):
            swap_mod._persist_fstab(self.swapfile, self.fstab)
        content = self.fstab.read_text(encoding="utf-8")
        self.assertEqual(
            sum(
                1
                for existing in content.splitlines()
                if not existing.lstrip().startswith("#")
                and existing == line.rstrip("\n")
            ),
            1,
        )

    def test_fstab_differing_options_replaced_not_duplicated(self):
        self.fstab.write_text(
            f"{self.swapfile} none swap defaults 0 0\n",
            encoding="utf-8",
        )
        with mock.patch.object(swap_mod.h, "lock", side_effect=_noop_lock):
            swap_mod._persist_fstab(self.swapfile, self.fstab)
        self.assertEqual(
            self.fstab.read_text(encoding="utf-8"),
            f"{self.swapfile} none swap defaults,noatime,nofail 0 0\n",
        )


class HostprepWiringTest(unittest.TestCase):
    def test_storage_items_merges_swap(self):
        try:
            import guarden.hostprep as hostprep_mod
        except Exception as exc:
            self.skipTest(f"hostprep deps unavailable: {exc}")
        sentinel = h.Item("swap sentinel", lambda: True, lambda: None)
        with (
            mock.patch.object(hostprep_mod.swap, "storage_items", return_value=[sentinel]),
            mock.patch.object(hostprep_mod.h, "read_config", return_value={}),
            mock.patch.object(hostprep_mod.h, "config_path", return_value=Path("/dev/null")),
            mock.patch.object(hostprep_mod.h, "shipped_config", return_value={}),
            mock.patch.object(hostprep_mod.packagelist, "resolve", return_value=("debian",)),
            mock.patch.object(hostprep_mod, "_visible_configurations", return_value=[]),
        ):
            items = hostprep_mod.storage_items()
        self.assertIn(sentinel, items)

    def test_storage_items_passes_swap_max_gib(self):
        try:
            import guarden.hostprep as hostprep_mod
        except Exception as exc:
            self.skipTest(f"hostprep deps unavailable: {exc}")
        sentinel = h.Item("swap sentinel", lambda: True, lambda: None)
        with (
            mock.patch.object(
                hostprep_mod.swap, "storage_items", return_value=[sentinel]
            ) as swap_items,
            mock.patch.object(
                hostprep_mod.h, "read_config", return_value={"swap": {"max_gib": 1}}
            ),
            mock.patch.object(hostprep_mod.h, "config_path", return_value=Path("/dev/null")),
            mock.patch.object(hostprep_mod.h, "shipped_config", return_value={}),
            mock.patch.object(hostprep_mod.packagelist, "resolve", return_value=("debian",)),
            mock.patch.object(hostprep_mod, "_visible_configurations", return_value=[]),
        ):
            hostprep_mod.storage_items()
        swap_items.assert_called_once_with(max_gib=1)

    def test_storage_items_refuses_invalid_swap_max_gib(self):
        try:
            import guarden.hostprep as hostprep_mod
        except Exception as exc:
            self.skipTest(f"hostprep deps unavailable: {exc}")
        from guarden import errors

        cases = [
            ('"16"', errors.HOST_NOT_AS_ASSUMED),
            ("0", errors.REJECTED_INPUT),
            ("-1", errors.REJECTED_INPUT),
            ("true", errors.HOST_NOT_AS_ASSUMED),
            ("1.5", errors.HOST_NOT_AS_ASSUMED),
        ]
        for value, code in cases:
            raw = {"swap": {"max_gib": __import__("tomllib").loads(f"v={value}")["v"]}}
            with self.subTest(value=value):
                with (
                    mock.patch.object(hostprep_mod.h, "read_config", return_value=raw),
                    mock.patch.object(
                        hostprep_mod.h,
                        "config_path",
                        return_value=Path("/etc/guarden/guarden.toml"),
                    ),
                    mock.patch.object(hostprep_mod.h, "shipped_config", return_value={}),
                    mock.patch.object(
                        hostprep_mod.packagelist, "resolve", return_value=("debian",)
                    ),
                    mock.patch.object(
                        hostprep_mod, "_visible_configurations", return_value=[]
                    ),
                ):
                    with self.assertRaises(errors.GuardenError) as caught:
                        hostprep_mod.storage_items()
                self.assertEqual(caught.exception.code, code)
                self.assertIn("max_gib", caught.exception.message)

    def test_storage_items_refuses_non_dict_swap(self):
        try:
            import guarden.hostprep as hostprep_mod
        except Exception as exc:
            self.skipTest(f"hostprep deps unavailable: {exc}")
        from guarden import errors

        with (
            mock.patch.object(hostprep_mod.h, "read_config", return_value={"swap": 1}),
            mock.patch.object(
                hostprep_mod.h, "config_path", return_value=Path("/etc/guarden/guarden.toml")
            ),
            mock.patch.object(hostprep_mod.h, "shipped_config", return_value={}),
            mock.patch.object(hostprep_mod.packagelist, "resolve", return_value=("debian",)),
            mock.patch.object(hostprep_mod, "_visible_configurations", return_value=[]),
        ):
            with self.assertRaises(errors.GuardenError) as caught:
                hostprep_mod.storage_items()
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)

    def test_storage_items_swap_error_is_uncorrectable(self):
        try:
            import guarden.hostprep as hostprep_mod
        except Exception as exc:
            self.skipTest(f"hostprep deps unavailable: {exc}")
        with (
            mock.patch.object(
                hostprep_mod.swap, "storage_items", side_effect=swap_mod.SwapError("nope")
            ),
            mock.patch.object(hostprep_mod.h, "read_config", return_value={}),
            mock.patch.object(hostprep_mod.h, "config_path", return_value=Path("/dev/null")),
            mock.patch.object(hostprep_mod.h, "shipped_config", return_value={}),
            mock.patch.object(hostprep_mod.packagelist, "resolve", return_value=("debian",)),
            mock.patch.object(hostprep_mod, "_visible_configurations", return_value=[]),
        ):
            items = hostprep_mod.storage_items()
        matches = [i for i in items if "swap provisioning: nope" in i.what]
        self.assertEqual(len(matches), 1)
        self.assertFalse(matches[0].correctable)
        self.assertFalse(matches[0].holds())


class SwapStorageItemsTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.subvolume = Path(self.td.name) / "swap"
        self.swapfile = Path(self.td.name) / "swapfile"
        self.fstab = Path(self.td.name) / "fstab"

    def tearDown(self):
        self.td.cleanup()

    def test_items_count_and_names(self):
        items = storage_items(self.swapfile, 2, self.subvolume, self.fstab)
        self.assertEqual(len(items), 6)
        names = [item.what for item in items]
        self.assertIn("swap subvolume exists", names)
        self.assertIn("swap subvolume compression disabled", names)
        self.assertIn("swap subvolume provisioned", names)
        self.assertIn(f"swapfile {self.swapfile} exists-sized-initialized", names)
        self.assertIn(f"swapfile {self.swapfile} active", names)
        self.assertIn(f"swapfile {self.swapfile} fstab persisted", names)

    def test_subvolume_items_hold_when_provisioned(self):
        def fake_run(*argv):
            if argv[:3] == ("btrfs", "subvolume", "show"):
                return _result()
            if argv[:5] == ("btrfs", "property", "get", str(self.subvolume), "compression"):
                return _result(out="compression=none")
            return _result()
        with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
            items = storage_items(self.swapfile, 2, self.subvolume, self.fstab)
            names = {item.what: item for item in items}
            self.assertTrue(names["swap subvolume exists"].holds())
            self.assertTrue(names["swap subvolume compression disabled"].holds())
            self.assertTrue(names["swap subvolume provisioned"].holds())

    def test_swapfile_and_fstab_items_before_and_after_converge(self):
        def fake_run(*argv):
            if argv[:3] == ("btrfs", "subvolume", "show"):
                return _result()
            if argv[:5] == ("btrfs", "property", "get", str(self.subvolume), "compression"):
                return _result(out="compression=none")
            if argv[:1] == ("swapon",) and len(argv) == 2 and argv[1] == "--show=NAME":
                return _result(out=str(self.swapfile))
            return _result()
        with (
            mock.patch.object(swap_mod.h, "run", side_effect=fake_run),
            mock.patch.object(swap_mod.h, "lock", side_effect=_noop_lock),
        ):
            items = storage_items(self.swapfile, 2, self.subvolume, self.fstab)
            names = {item.what: item for item in items}
            self.assertFalse(
                names[f"swapfile {self.swapfile} exists-sized-initialized"].holds()
            )
            self.assertFalse(names[f"swapfile {self.swapfile} fstab persisted"].holds())
            for item in items:
                item.converge()
            self.assertTrue(self.fstab.is_file())
            self.assertIn(
                f"{self.swapfile} none swap defaults,noatime,nofail 0 0",
                self.fstab.read_text(encoding="utf-8"),
            )
            self.assertTrue(names[f"swapfile {self.swapfile} fstab persisted"].holds())


class SwapCapTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.subvolume = Path(self.td.name) / "swap"
        self.swapfile = Path(self.td.name) / "swapfile"
        self.fstab = Path(self.td.name) / "fstab"

    def tearDown(self):
        self.td.cleanup()

    def _storage_items(self, max_gib=None):
        with mock.patch.object(swap_mod, "recommended_swap_size_gib", return_value=8):
            return storage_items(self.swapfile, None, self.subvolume, self.fstab, max_gib=max_gib)

    def _wanted_bytes(self, items):
        names = {item.what: item for item in items}
        item = names[f"swapfile {self.swapfile} exists-sized-initialized"]
        calls = []

        def fake_run(*argv):
            calls.append(argv)
            return _result()

        with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
            item.converge()
        for argv in calls:
            if argv[:2] == ("fallocate", "-l"):
                return int(argv[2])
        self.fail("fallocate call not found")

    def test_cap_limits_ram_tier(self):
        items = self._storage_items(max_gib=1)
        self.assertEqual(self._wanted_bytes(items), 1 * GiB)

    def test_cap_larger_than_tier_uses_tier(self):
        items = self._storage_items(max_gib=16)
        self.assertEqual(self._wanted_bytes(items), 8 * GiB)

    def test_absent_cap_uses_tier(self):
        items = self._storage_items(max_gib=None)
        self.assertEqual(self._wanted_bytes(items), 8 * GiB)

    def test_cap_applies_when_ram_unreadable(self):
        with mock.patch.object(
            swap_mod, "recommended_swap_size_gib", side_effect=SwapError("no meminfo")
        ):
            items = storage_items(self.swapfile, None, self.subvolume, self.fstab, max_gib=1)
        self.assertEqual(self._wanted_bytes(items), 1 * GiB)


class SwapAllocationTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.swapfile = Path(self.td.name) / "swapfile"

    def tearDown(self):
        self.td.cleanup()

    def test_create_uses_fallocate_chattr_and_no_truncate(self):
        with mock.patch.object(swap_mod.h, "run", return_value=_result()) as run:
            create_swapfile(self.swapfile, 1)
        called = [c.args for c in run.call_args_list]
        self.assertIn(("chattr", "-m", str(self.swapfile)), called)
        self.assertIn(("chattr", "+C", str(self.swapfile)), called)
        self.assertIn(("fallocate", "-l", str(1 * GiB), str(self.swapfile)), called)
        self.assertIn(("chmod", "600", str(self.swapfile)), called)
        self.assertIn(("mkswap", str(self.swapfile)), called)
        self.assertFalse(any(c[0] == "truncate" for c in called))
        self.assertLess(
            called.index(("chattr", "-m", str(self.swapfile))),
            called.index(("chattr", "+C", str(self.swapfile))),
        )
        self.assertLess(
            called.index(("chattr", "+C", str(self.swapfile))),
            called.index(("fallocate", "-l", str(1 * GiB), str(self.swapfile))),
        )

    def test_subvolume_converge_sets_compression_property_only(self):
        calls = []

        def fake_run(*argv):
            calls.append(argv)
            if argv[:3] == ("btrfs", "subvolume", "show"):
                return _result(code=1)
            return _result()

        with mock.patch.object(swap_mod.h, "run", side_effect=fake_run):
            provision_swap_subvolume(self.swapfile.parent)
        self.assertNotIn(("chattr", "+C", str(self.swapfile.parent)), calls)
        self.assertIn(
            ("btrfs", "property", "set", str(self.swapfile.parent), "compression", "none"),
            calls,
        )


class SwapConfigTest(unittest.TestCase):
    def _write(self, text):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        path = Path(td.name) / "guarden.toml"
        path.write_text(text, encoding="utf-8")
        return path

    def _base(self):
        return "[[environments]]\nname = \"staging\"\nkind = \"slot\"\n"

    def test_swap_max_gib_accepted(self):
        import guarden.config as config_mod

        config_mod.load(self._write(self._base() + "[swap]\nmax_gib = 1\n"))

    def test_swap_absent_accepted(self):
        import guarden.config as config_mod

        config_mod.load(self._write(self._base()))

    def test_swap_max_gib_zero_refused(self):
        import guarden.config as config_mod
        from guarden import errors

        with self.assertRaises(errors.GuardenError) as caught:
            config_mod.load(self._write(self._base() + "[swap]\nmax_gib = 0\n"))
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("[swap] max_gib must be an integer >= 1", caught.exception.message)

    def test_swap_max_gib_negative_refused(self):
        import guarden.config as config_mod
        from guarden import errors

        with self.assertRaises(errors.GuardenError) as caught:
            config_mod.load(self._write(self._base() + "[swap]\nmax_gib = -1\n"))
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)

    def test_swap_max_gib_string_refused(self):
        import guarden.config as config_mod
        from guarden import errors

        with self.assertRaises(errors.GuardenError) as caught:
            config_mod.load(self._write(self._base() + '[swap]\nmax_gib = "16"\n'))
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)

    def test_swap_max_gib_bool_refused(self):
        import guarden.config as config_mod
        from guarden import errors

        with self.assertRaises(errors.GuardenError) as caught:
            config_mod.load(self._write(self._base() + "[swap]\nmax_gib = true\n"))
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)

    def test_swap_max_gib_float_refused(self):
        import guarden.config as config_mod
        from guarden import errors

        with self.assertRaises(errors.GuardenError) as caught:
            config_mod.load(self._write(self._base() + "[swap]\nmax_gib = 1.5\n"))
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)

    def test_swap_max_gib_inf_refused(self):
        import guarden.config as config_mod
        from guarden import errors

        with self.assertRaises(errors.GuardenError) as caught:
            config_mod.load(self._write(self._base() + "[swap]\nmax_gib = inf\n"))
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)

    def test_swap_table_not_dict_refused(self):
        import guarden.config as config_mod
        from guarden import errors

        with self.assertRaises(errors.GuardenError) as caught:
            config_mod.load(self._write("swap = 1\n" + self._base()))
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn("swap is not a table", caught.exception.message)

    def test_swap_unknown_key_refused(self):
        import guarden.config as config_mod
        from guarden import errors

        with self.assertRaises(errors.GuardenError):
            config_mod.load(self._write(self._base() + "[swap]\nmax_gib = 1\nbogus = 2\n"))


class SoilApplySwapTest(unittest.TestCase):
    def test_converge_swap_refusal_is_reported_not_raised(self):
        def refuse():
            raise swap_mod.SwapError(
                "active swapfile /swap/swapfile is 8589934592 bytes, wanted 1073741824; "
                "refusing to overwrite"
            )

        item = h.Item(
            "swapfile /swap/swapfile exists-sized-initialized", lambda: False, refuse
        )
        with (
            mock.patch.object(soil_mod.hostprep, "prepare_for", return_value=None),
            mock.patch.object(soil_mod.hostprep, "items_for", return_value=[item]),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            rc = soil_mod._apply(["storage"])
        self.assertEqual(rc, soil_mod.EXIT_NOT_CONVERGED)
        self.assertIn("refusing to overwrite", stderr.getvalue())

    def test_converge_oserror_is_reported_not_raised(self):
        def fail():
            raise OSError(13, "Permission denied", "/var/lib/guarden/staging/solo")

        item = h.Item(
            "every per-project staging directory is hose:guarden 2750",
            lambda: False,
            fail,
        )
        with (
            mock.patch.object(soil_mod.hostprep, "prepare_for", return_value=None),
            mock.patch.object(soil_mod.hostprep, "items_for", return_value=[item]),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            rc = soil_mod._apply(["install"])
        self.assertEqual(rc, soil_mod.EXIT_NOT_CONVERGED)
        self.assertIn("cannot read /var/lib/guarden/staging/solo", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
