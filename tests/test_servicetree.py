"""Root's operations inside a tree the service controls follow nothing in it."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from guarden import errors, paths, servicetree

ME = (os.getuid(), os.getgid())


class ServiceTreeTest(unittest.TestCase):
    def setUp(self) -> None:
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        root = Path(held.name)
        for name in ("SERVICES", "STAGING"):
            patched = mock.patch.object(paths, name, root / name.lower())
            patched.start()
            self.addCleanup(patched.stop)
        self.home = root / "services" / "shop" / "home"
        self.home.mkdir(parents=True)
        self.outside = root / "outside"
        (self.outside / "sub").mkdir(parents=True)
        (self.outside / "keep").write_text("marker")
        (self.outside / "sub" / "keep").write_text("marker")
        self.outside.chmod(0o755)
        self.source = root / "staging" / "source"
        self.source.mkdir(parents=True)
        self.before = self.state()

    def state(self) -> list[tuple]:
        return [
            (str(path), path.lstat().st_mode, path.is_file() and path.read_text())
            for path in [self.outside, *sorted(self.outside.rglob("*"))]
        ]

    def tearDown(self) -> None:
        self.assertEqual(self.state(), self.before, "something outside the tree changed")

    def refuses(self, named: Path, operation, *args, **kwargs) -> None:
        with self.assertRaises(servicetree.Refused) as caught:
            operation(*args, **kwargs)
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn(str(named), caught.exception.message)
        self.assertNotIn("\n", caught.exception.message)

    # --- a link above the path ------------------------------------------------

    def test_every_operation_refuses_a_link_above_its_path(self) -> None:
        planted = self.home / "planted"
        planted.symlink_to(self.outside)
        below = planted / "sub"
        (self.source / "file").write_text("new")
        for operation, args in (
            (servicetree.make_directory, (below / "new", ME)),
            (servicetree.create_subvolume, (below, ME)),
            (servicetree.own, (below, ME, 0o700)),
            (servicetree.own_tree, (below, ME, 0o700)),
            (servicetree.write, (planted / "keep", "new", 0o600, ME)),
            (servicetree.link, (planted / "keep", "elsewhere", ME)),
            (servicetree.read, (planted / "keep",)),
            (servicetree.copy, (self.source, below, ME)),
            (servicetree.copy, (planted / "keep", self.home / "copied", ME)),
            (servicetree.is_directory, (below,)),
            (servicetree.names, (below,)),
            (servicetree.remove, (below,)),
            (servicetree.move, (below, self.home / "moved")),
        ):
            with self.subTest(operation=operation.__name__):
                self.refuses(planted, operation, *args)
        with self.subTest(operation="directory"):
            with self.assertRaises(servicetree.Refused), servicetree.directory(below):
                self.fail("the block must not run")

    # --- a link at the path ---------------------------------------------------

    def test_a_link_where_a_directory_is_wanted_is_refused(self) -> None:
        planted = self.home / "planted"
        planted.symlink_to(self.outside)
        for operation, args in (
            (servicetree.make_directory, (planted, ME)),
            (servicetree.create_subvolume, (planted, ME)),
            (servicetree.own, (planted, ME, 0o700)),
            (servicetree.own_tree, (planted, ME, 0o700)),
            (servicetree.copy, (self.source, planted, ME)),
            (servicetree.names, (planted,)),
            (servicetree.move, (planted, self.home / "moved")),
        ):
            with self.subTest(operation=operation.__name__):
                self.refuses(planted, operation, *args)

    def test_a_link_where_a_file_goes_is_replaced(self) -> None:
        (self.source / "file").write_text("copied")
        for operation, args, content in (
            (servicetree.write, ("written", 0o640, ME), "written"),
            (None, (), "copied"),
        ):
            target = self.home / "target"
            target.unlink(missing_ok=True)
            target.symlink_to(self.outside / "keep")
            if operation is None:
                servicetree.copy(self.source / "file", target, ME)
            else:
                operation(target, *args)
            self.assertFalse(target.is_symlink())
            self.assertEqual(target.read_text(), content)

    def test_a_link_is_read_as_a_refusal_and_removed_as_a_link(self) -> None:
        planted = self.home / "planted"
        planted.symlink_to(self.outside / "keep")
        self.refuses(planted, servicetree.read, planted)
        self.assertTrue(servicetree.remove(planted))
        self.assertFalse(planted.is_symlink())

        planted.symlink_to(self.outside)
        self.assertTrue(servicetree.remove(planted))
        self.assertFalse(planted.is_symlink())

    def test_removing_a_tree_leaves_what_its_links_point_at(self) -> None:
        tree = self.home / "tree"
        (tree / "deep").mkdir(parents=True)
        (tree / "deep" / "link").symlink_to(self.outside)
        self.assertTrue(servicetree.remove(tree))
        self.assertFalse(tree.exists())
        self.assertFalse(servicetree.remove(tree))

    # --- a directory swapped while root works -----------------------------------

    def test_an_ancestor_swapped_after_it_was_opened_is_not_followed(self) -> None:
        """The swap lands between two levels, where a checked path would be stale."""
        (self.home / "a" / "sub").mkdir(parents=True)
        real = servicetree._open_directory

        def swap_then_open(parent, name, path):
            handle = real(parent, name, path)
            if path == self.home / "a" and not (self.home / "a").is_symlink():
                (self.home / "a").rename(self.home / "real")
                (self.home / "a").symlink_to(self.outside)
            return handle

        with mock.patch.object(servicetree, "_open_directory", swap_then_open):
            servicetree.write(self.home / "a" / "sub" / "keep", "new", 0o600, ME)
        self.assertEqual((self.home / "real" / "sub" / "keep").read_text(), "new")

    def test_a_directory_swapped_during_a_walk_is_refused(self) -> None:
        (self.home / "a" / "sub").mkdir(parents=True)
        swapped = self.home / "a"

        walk = servicetree._walk(servicetree._hold(self.home), self.home, None)
        self.assertEqual(next(walk).path, swapped)
        swapped.rename(self.home / "real")
        swapped.symlink_to(self.outside)
        self.refuses(swapped, lambda: list(walk))

    def test_a_held_directory_is_the_one_that_was_opened(self) -> None:
        (self.home / "a").mkdir()
        (self.home / "a" / "mine").write_text("mine")
        with servicetree.directory(self.home / "a") as held:
            (self.home / "a").rename(self.home / "real")
            (self.home / "a").symlink_to(self.outside)
            self.assertEqual(os.listdir(held), ["mine"])

    def test_a_sealed_path_is_roots_until_the_block_ends(self) -> None:
        volume = self.home / "state" / "data"
        volume.mkdir(parents=True, mode=0o700)
        levels = [paths.SERVICES / "shop", self.home, self.home / "state", volume]
        for level in levels:
            level.chmod(0o700)
        given: list[tuple[str, int]] = []
        real = os.path.realpath

        def chown(handle, uid, gid):
            given.append((real(f"/proc/self/fd/{handle}"), uid))

        with mock.patch.object(os, "geteuid", lambda: 0), mock.patch.object(os, "fchown", chown):
            with servicetree.sealed(volume):
                self.assertEqual(given, [(str(level), 0) for level in levels])
                for level in levels:
                    self.assertEqual(stat.S_IMODE(level.stat().st_mode), 0o710)
                given.clear()
        self.assertEqual(given, [(str(level), ME[0]) for level in reversed(levels)])
        for level in levels:
            self.assertEqual(stat.S_IMODE(level.stat().st_mode), 0o700)

    def test_a_link_met_while_sealing_undoes_what_was_sealed(self) -> None:
        self.home.chmod(0o700)
        planted = self.home / "state"
        planted.symlink_to(self.outside)
        with self.assertRaises(servicetree.Refused), servicetree.sealed(planted / "sub"):
            self.fail("the block must not run")
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)

    def test_a_failed_restore_leaves_no_level_behind_and_hides_no_error(self) -> None:
        volume = self.home / "state"
        volume.mkdir()
        levels = [paths.SERVICES / "shop", self.home, volume]
        for level in levels:
            level.chmod(0o700)
        real = os.fchmod

        def fail_on_the_home(handle, mode):
            if mode == 0o700 and os.path.realpath(f"/proc/self/fd/{handle}") == str(self.home):
                raise PermissionError(1, "Operation not permitted")
            real(handle, mode)

        before = len(os.listdir("/proc/self/fd"))
        for raised, expected in ((KeyError("the block's"), KeyError), (None, errors.GuardenError)):
            with self.subTest(expected=expected.__name__):
                with mock.patch.object(os, "fchmod", fail_on_the_home):
                    with self.assertRaises(expected), servicetree.sealed(volume):
                        if raised:
                            raise raised
                modes = [stat.S_IMODE(level.stat().st_mode) for level in levels]
                self.assertEqual(modes, [0o700, 0o710, 0o700])
                self.assertEqual(len(os.listdir("/proc/self/fd")), before)
                self.home.chmod(0o700)

    def test_a_seal_that_cannot_read_a_level_leaves_no_descriptor_open(self) -> None:
        before = len(os.listdir("/proc/self/fd"))
        with mock.patch.object(os, "fstat", side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(errors.GuardenError), servicetree.sealed(self.home):
                self.fail("the block must not run")
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_a_path_in_no_known_tree_is_refused_unless_the_caller_vouches(self) -> None:
        self.refuses(self.outside, servicetree.write, self.outside / "new", "x", 0o600, ME)
        self.refuses(self.outside, servicetree.copy, self.outside, self.home / "app", ME)
        servicetree.copy(self.outside, self.home / "app", ME, from_anywhere=True)
        self.assertEqual((self.home / "app" / "keep").read_text(), "marker")

    # --- hard links -----------------------------------------------------------

    def test_a_write_leaves_the_other_names_of_a_hard_link_alone(self) -> None:
        elsewhere = self.home / "elsewhere"
        elsewhere.write_text("old")
        elsewhere.chmod(0o644)
        os.link(elsewhere, self.home / "target")
        servicetree.write(self.home / "target", "new", 0o600, ME)
        self.assertEqual(elsewhere.read_text(), "old")
        self.assertEqual(stat.S_IMODE(elsewhere.stat().st_mode), 0o644)

    def test_a_foreign_hard_link_with_a_name_outside_is_refused(self) -> None:
        tree = self.home / "tree"
        tree.mkdir()
        (self.home / "original").write_text("theirs")
        os.link(self.home / "original", tree / "planted")
        somebody_else = (ME[0] + 1, ME[1])
        with mock.patch.object(servicetree, "_give") as give:
            self.refuses(tree / "planted", servicetree.own_tree, tree, somebody_else)
        give.assert_not_called()

    def test_a_foreign_hard_link_whole_inside_the_tree_is_owned(self) -> None:
        tree = self.home / "tree"
        (tree / "sub").mkdir(parents=True)
        (tree / "one").write_text("ours")
        os.link(tree / "one", tree / "sub" / "two")
        with mock.patch.object(servicetree, "_give") as give:
            servicetree.own_tree(tree, (ME[0] + 1, ME[1]))
        self.assertEqual(give.call_count, 4)

    def test_a_name_in_a_skipped_directory_counts_as_inside_the_tree(self) -> None:
        tree = self.home / "tree"
        (tree / "skipped").mkdir(parents=True)
        (tree / "one").write_text("ours")
        os.link(tree / "one", tree / "skipped" / "two")
        with mock.patch.object(servicetree, "_give") as give:
            servicetree.own_tree(
                tree, (ME[0] + 1, ME[1]), skip=lambda path: path == Path("skipped")
            )
        self.assertEqual(give.call_count, 2)

    # --- what a failure says ---------------------------------------------------

    def test_a_refusal_says_how_to_recover(self) -> None:
        planted = self.home / "planted"
        planted.symlink_to(self.outside)
        with self.assertRaises(servicetree.Refused) as caught:
            servicetree.own(planted, ME)
        for step in ("remove the link", "restore what it replaced", "service stopped", "again"):
            self.assertIn(step, caught.exception.message)

    def test_a_failure_names_the_side_it_happened_on(self) -> None:
        (self.source / "file").write_text("new")
        (self.home / "taken" / "file").mkdir(parents=True)
        (self.home / "real").mkdir()
        nowhere = self.home / "no" / "x"
        taken, absent = self.home / "taken", self.source / "absent"
        for operation, args, named in (
            (servicetree.copy, (self.source, taken, ME), taken / "file"),
            (servicetree.copy, (absent, self.home / "new", ME), absent),
            (servicetree.move, (self.home / "real", taken), taken),
            (servicetree.move, (self.home / "real", nowhere), nowhere),
        ):
            with self.subTest(operation=operation.__name__, named=named.name):
                with self.assertRaises(errors.GuardenError) as caught:
                    operation(*args)
                self.assertTrue(
                    caught.exception.message.startswith(f"{named} could not"),
                    caught.exception.message,
                )

    def test_an_unreadable_source_is_not_blamed_on_the_target(self) -> None:
        (self.source / "file").write_text("new")
        with mock.patch.object(servicetree, "_open_file", self.write_only):
            with self.assertRaises(errors.GuardenError) as caught:
                servicetree.copy(self.source, self.home / "app", ME)
        self.assertIn(str(self.source / "file"), caught.exception.message)

    def write_only(self, parent: int, name: str, path: Path) -> int:
        return os.open(name, os.O_WRONLY, dir_fd=parent)

    # --- the ordinary work ----------------------------------------------------

    def test_a_tree_is_copied_with_its_links_and_copied_again(self) -> None:
        (self.source / "docs" / "v1").mkdir(parents=True)
        (self.source / "docs" / "v1" / "page").write_text("page")
        (self.source / "docs" / "latest").symlink_to("v1")
        (self.source / "tool").write_text("one")
        (self.source / "tool").chmod(0o4755)
        os.utime(self.source / "tool", (1000, 1000))
        (self.source / "tool.link").symlink_to("tool")
        (self.source / "dangling").symlink_to("/nowhere")
        os.mkfifo(self.source / "fifo")
        (self.source / "skipped").mkdir()
        (self.source / "skipped" / "file").write_text("no")

        target = self.home / "app"
        for content in ("one", "two"):
            (self.source / "tool").write_text(content)
            (self.source / "tool").chmod(0o4755)
            os.utime(self.source / "tool", (1000, 1000))
            servicetree.copy(
                self.source, target, ME, skip=lambda path: path == Path("skipped"),
                directory_mode=0o750,
            )
            self.assertEqual((target / "tool").read_text(), content)
            self.assertEqual((target / "tool").stat().st_mode & 0o7777, 0o755)
            self.assertEqual((target / "tool").stat().st_mtime, 1000)
            self.assertEqual(os.readlink(target / "docs" / "latest"), "v1")
            self.assertEqual(os.readlink(target / "tool.link"), "tool")
            self.assertEqual(os.readlink(target / "dangling"), "/nowhere")
            self.assertEqual((target / "docs" / "v1" / "page").read_text(), "page")
            self.assertEqual(stat.S_IMODE((target / "docs").stat().st_mode), 0o750)
            self.assertEqual(
                sorted(os.listdir(target)), ["dangling", "docs", "tool", "tool.link"]
            )

    def test_a_copy_can_keep_the_directories_own_mode_and_time(self) -> None:
        (self.source / "sub").mkdir(mode=0o711)
        (self.source / "sub" / "file").write_text("x")
        os.utime(self.source / "sub", (2000, 2000))
        servicetree.copy(self.source, self.home / "app", ME)
        copied = (self.home / "app" / "sub").stat()
        self.assertEqual((stat.S_IMODE(copied.st_mode), copied.st_mtime), (0o711, 2000))

    def test_a_write_makes_its_parents_and_leaves_no_temporary(self) -> None:
        servicetree.write(self.home / "a" / "b" / "file", "text", 0o640, ME)
        self.assertEqual(os.listdir(self.home / "a" / "b"), ["file"])
        self.assertEqual(stat.S_IMODE((self.home / "a").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.home / "a/b/file").stat().st_mode), 0o640)

    def test_a_write_over_a_directory_is_one_line_and_leaves_no_temporary(self) -> None:
        (self.home / "taken").mkdir()
        with self.assertRaises(errors.GuardenError) as caught:
            servicetree.write(self.home / "taken", "text", 0o600, ME)
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn(str(self.home / "taken"), caught.exception.message)
        self.assertEqual(os.listdir(self.home), ["taken"])

    def test_an_existing_directory_keeps_its_mode(self) -> None:
        (self.home / "a").mkdir()
        (self.home / "a").chmod(0o711)
        servicetree.make_directory(self.home / "a", ME)
        self.assertEqual(stat.S_IMODE((self.home / "a").stat().st_mode), 0o711)
        self.assertTrue(servicetree.own(self.home / "a", ME, 0o700))
        self.assertFalse(servicetree.own(self.home / "a", ME, 0o700))

    def test_what_is_not_there_is_not_a_failure_to_ask_about(self) -> None:
        self.assertIsNone(servicetree.read(self.home / "absent" / "file"))
        self.assertEqual(servicetree.names(self.home / "absent"), [])
        self.assertFalse(servicetree.is_directory(self.home / "absent" / "sub"))
        self.assertFalse(servicetree.move(self.home / "absent", self.home / "moved"))
        self.assertFalse(servicetree.remove(self.home / "absent" / "sub"))

    def test_a_path_that_climbs_is_refused(self) -> None:
        climbing = self.home / ".." / ".." / ".." / "outside"
        self.assertFalse(servicetree.is_directory(climbing))
        self.refuses(climbing, servicetree.own, climbing, ME, 0o700)
        self.refuses(climbing, servicetree.remove, climbing)

    def test_a_walk_closes_every_directory_it_opened(self) -> None:
        for index in range(20):
            (self.home / "a" / str(index) / "b").mkdir(parents=True)
        before = len(os.listdir("/proc/self/fd"))
        servicetree.own_tree(self.home, ME, 0o700)
        (self.home / "a" / "5").rename(self.home / "real")
        (self.home / "a" / "5").symlink_to(self.outside)
        with self.assertRaises(servicetree.Refused):
            servicetree.write(self.home / "a" / "5" / "file", "x", 0o600, ME)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)


if __name__ == "__main__":
    unittest.main()
