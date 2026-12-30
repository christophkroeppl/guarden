import contextlib
import io
import os
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from guarden import (
    errors,
    lineage,
    paths,
    pins,
    reconcile,
    registry,
    routesync,
    runner,
    service,
    servicetree,
    snapper,
    units,
    users,
    volumes,
    weedr,
)
from guarden import snapshotid as ids

NAME = "app-staging"


def record_with(*names):
    return registry.Registry(
        service=NAME,
        workload="app",
        project="app",
        environment="staging",
        uid=990,
        created="2026-12-25T00:00:00Z",
        volumes={name: registry.Volume(name=name, kind="state") for name in names},
    )


class PurgeTest(unittest.TestCase):
    def run_purge(self, answer, *, held_records=None, gated=False, tty=True):
        resolved = SimpleNamespace(
            name=NAME, ref=None, escaped_ref=None,
            track=SimpleNamespace(gated=gated, name="production"))
        held = []

        @contextlib.contextmanager
        def lock(name):
            held.append(name)
            yield
            held.remove(name)

        self.locks_at_the_deletion = []

        def purge(*_args, **_options):
            self.locks_at_the_deletion.append(list(held))
            return [f"destroyed every volume of {NAME}"]

        records = list(held_records or [record_with("data")])
        at_prompt = []

        def ask(prompt=""):
            at_prompt.append(list(held))
            if isinstance(answer, BaseException):
                raise answer
            return answer

        stdin = SimpleNamespace(isatty=lambda: tty)
        outcome = io.StringIO()
        with mock.patch.object(weedr.config_mod, "load", return_value=SimpleNamespace(tracks={})), \
             mock.patch.object(weedr.names, "resolve", return_value=resolved), \
             mock.patch.object(
                 weedr.registry, "load",
                 side_effect=lambda name: records[-1 if at_prompt else 0]), \
             mock.patch.object(weedr.sys, "stdin", stdin), \
             mock.patch.object(weedr.conf, "lock", lock), \
             mock.patch.object(weedr.volumes, "refuse_planted"), \
             mock.patch.object(weedr.volumes, "replaced", return_value=[]), \
             mock.patch.object(
                 weedr.service, "purge", side_effect=purge) as deleted, \
             mock.patch.object(weedr.firewall, "install", return_value=[]), \
             mock.patch.object(routesync, "sync_routes", return_value=routesync.OK), \
             mock.patch.object(routesync, "sync_dashboard"), \
             mock.patch.object(
                 weedr.service, "_gated_refusal",
                 side_effect=errors.GuardenError(
                     "on the gated track 'production'")) as gated_refusal, \
             mock.patch("builtins.input", side_effect=ask), \
             contextlib.redirect_stdout(outcome):
            try:
                rc = weedr._purge(SimpleNamespace(name=NAME))
                error = None
            except errors.GuardenError as exc:
                rc, error = exc.code, exc
        return rc, error, deleted, at_prompt, outcome.getvalue(), gated_refusal

    def test_wrong_answers_destroy_nothing_and_exit_2(self):
        for answer in ("", "yes", "app", NAME + " "):
            with self.subTest(answer=answer):
                rc, error, deleted, at_prompt, _out, _gate = self.run_purge(answer)
                self.assertEqual(rc, 2)
                self.assertIsNotNone(error)
                self.assertNotIn("\n", error.message)
                deleted.assert_not_called()
                self.assertEqual(at_prompt, [[]])

    def test_eof_destroys_nothing_and_exits_2(self):
        rc, error, deleted, at_prompt, _out, _gate = self.run_purge(EOFError())
        self.assertEqual(rc, 2)
        self.assertIsNotNone(error)
        deleted.assert_not_called()
        self.assertEqual(at_prompt, [[]])

    def test_the_full_name_destroys_under_the_lock(self):
        rc, error, deleted, at_prompt, out, _gate = self.run_purge(NAME)
        self.assertEqual((rc, error), (0, None))
        deleted.assert_called_once()
        self.assertEqual(self.locks_at_the_deletion, [[f"record-{NAME}"]])
        self.assertEqual(at_prompt, [[]])
        self.assertIn("destroyed every volume", out)

    def test_no_terminal_still_refuses_before_asking(self):
        rc, error, deleted, at_prompt, out, _gate = self.run_purge(NAME, tty=False)
        self.assertEqual(rc, 1)
        self.assertIn("terminal", error.message)
        deleted.assert_not_called()
        self.assertEqual(at_prompt, [])
        self.assertIn("about to destroy", out)

    def test_gated_refusal_comes_before_asking(self):
        rc, error, deleted, at_prompt, out, gated_refusal = self.run_purge(NAME, gated=True)
        self.assertIsNotNone(error)
        gated_refusal.assert_called()
        deleted.assert_not_called()
        self.assertEqual(at_prompt, [])
        self.assertNotIn("about to destroy", out)

    def test_a_changed_volume_set_after_showing_refuses(self):
        rc, error, deleted, _at, _out, _gate = self.run_purge(
            NAME, held_records=[record_with("data"), record_with("data", "cache")])
        self.assertEqual(rc, 1)
        self.assertIn("changed", error.message)
        deleted.assert_not_called()

    def test_a_service_with_instances_is_not_purged(self):
        record = record_with("data")
        record.instances["x"] = registry.Instance(ref="x", escaped_ref="x", created="")
        rc, error, deleted, at_prompt, _out, _gate = self.run_purge(
            NAME, held_records=[record])
        self.assertEqual(rc, 1)
        self.assertIn("still has instances (x)", error.message)
        deleted.assert_not_called()
        self.assertEqual(at_prompt, [])

    def test_a_purge_cut_off_after_the_record_still_takes_the_rules_and_routes(self):
        with mock.patch.object(weedr, "_removed") as removed:
            rc, error, deleted, _at, _out, _gate = self.run_purge(NAME, held_records=[None])
        self.assertEqual(rc, 1)
        self.assertIn("nothing to destroy", error.message)
        removed.assert_called_once()
        deleted.assert_not_called()

    def test_volumes_whose_user_is_gone_are_not_destroyed_by_the_way(self):
        with mock.patch.object(users, "passwd_entries", return_value={}), \
             mock.patch.object(servicetree, "is_directory", return_value=True), \
             mock.patch.object(service, "_drop_identity") as dropped, \
             self.assertRaises(errors.GuardenError) as caught:
            service.purge(SimpleNamespace(name=NAME), record_with("data"), [])
        self.assertIn("no passwd entry", caught.exception.message)
        dropped.assert_not_called()


class PinSyncTest(unittest.TestCase):
    def test_a_configuration_that_cannot_be_listed_keeps_its_marks_and_the_rest_is_done(self):
        def want(service, number):
            snapshot = ids.SnapshotId(service, "data", number)
            return pins.Want(config=f"{service}-data", number=number, author="pin",
                             snapshot=snapshot)

        listed = {"a-staging-data": None, "b-staging-data": [{"number": 2}]}
        said = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(paths, "REGISTRY", pathlib.Path(directory)), \
             mock.patch.object(reconcile.conf, "lock", contextlib.nullcontext), \
             mock.patch.object(snapper, "rename_escaped"), \
             mock.patch.object(snapper, "configuration_exists", return_value=True), \
             mock.patch.object(snapper, "entries_of", side_effect=listed.get), \
             mock.patch.object(snapper, "mark") as mark, \
             mock.patch.object(snapper, "unmark") as unmark, \
             mock.patch.object(pins, "stored", return_value=({}, [])), \
             mock.patch.object(pins, "configurations", return_value=sorted(listed)), \
             mock.patch.object(
                 pins, "wants", return_value=[want("a-staging", 1), want("b-staging", 2)]), \
             contextlib.redirect_stderr(said):
            lines, failed = reconcile.run()
        self.assertTrue(failed)
        self.assertEqual(lines, ["marked b-staging:data@2 for pin"])
        mark.assert_called_once_with("b-staging-data", 2, "pin")
        unmark.assert_not_called()
        self.assertEqual(said.getvalue().count("\n"), 1)
        self.assertTrue(said.getvalue().startswith("error: "))
        self.assertIn("a-staging-data", said.getvalue())


def _range_file(directory, name, text):
    path = pathlib.Path(directory) / name
    path.write_text(text)
    return path


class OwnerMapTest(unittest.TestCase):
    def mapper(self, subuids="src-staging:100000:65536\ntgt-staging:200000:65536\n"):
        with tempfile.TemporaryDirectory() as directory:
            etc = pathlib.Path(directory) / "etc"
            etc.mkdir()
            (etc / "passwd").write_text(
                "src-staging:x:100:100::/none:/usr/sbin/nologin\n"
                "tgt-staging:x:200:200::/none:/usr/sbin/nologin\n")
            subuid = _range_file(
                directory, "subuid", subuids)
            subgid = _range_file(
                directory, "subgid", "src-staging:300000:65536\ntgt-staging:400000:65536\n")
            with mock.patch.object(paths, "PREFIX", pathlib.Path(directory)), \
                 mock.patch.object(paths, "SUBUID", subuid), \
                 mock.patch.object(paths, "SUBGID", subgid):
                return users.owner_map("src-staging", "tgt-staging")

    def test_service_ids_and_subid_offsets_map(self):
        mapped = self.mapper()
        self.assertEqual(mapped(100, 100), (200, 200))
        self.assertEqual(mapped(100042, 300042), (200042, 400042))

    def test_an_owner_that_is_not_the_sources_has_no_answer(self):
        mapped = self.mapper()
        for owner in ((100, 9999), (9999, 100), (7, 8), (200042, 400042)):
            with self.subTest(owner=owner):
                self.assertIsNone(mapped(*owner))

    def test_a_line_may_name_the_service_by_uid(self):
        mapped = self.mapper("100:100000:65536\n200:200000:65536\n")
        self.assertEqual(mapped(100042, 100), (200042, 200))

    def test_several_ranges_are_not_guessed(self):
        mapped = self.mapper("src-staging:100000:65536\nsrc-staging:500000:65536\n"
                             "tgt-staging:200000:65536\n")
        self.assertEqual(mapped(100, 100), (200, 200))
        self.assertIsNone(mapped(100042, 100))
        self.assertIsNone(mapped(500042, 100))


class RemapTreeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.base = self.root / "services" / "myapp-staging"
        self.vol = self.base / "state" / "data"
        (self.vol / "data").mkdir(parents=True)
        patched = mock.patch.object(paths, "SERVICES", self.root / "services")
        patched.start()
        self.addCleanup(patched.stop)

    def test_every_entry_but_snappers_own_is_mapped_once(self):
        data = self.vol / "data"
        (data / "file").write_text("x")
        os.chmod(data / "file", 0o4755)
        os.link(data / "file", data / "again")
        (data / "link").symlink_to("file")
        (data / ".snapshots").mkdir()
        (data / ".snapshots" / "the services own").write_text("x")
        (self.vol / "beside the payload").write_text("x")
        (self.vol / ".snapshots").mkdir()
        (self.vol / ".snapshots" / "snappers").write_text("x")
        names = {path.lstat().st_ino: path.name for path in sorted(self.vol.rglob("*"))}
        owners, modes = [], {}

        def chown(path, uid, gid, **how):
            info = os.stat(path, **how)
            owners.append((names[info.st_ino], uid, gid))

        def chmod(path, mode):
            modes[names[os.stat(path).st_ino]] = mode

        with mock.patch.object(servicetree.os, "geteuid", return_value=0), \
             mock.patch.object(servicetree.os, "chown", side_effect=chown), \
             mock.patch.object(servicetree.os, "chmod", side_effect=chmod), \
             mock.patch.object(volumes.users, "owner_map",
                               return_value=lambda uid, gid: (200, 201)):
            self.assertEqual(volumes.remap_tree(self.vol, "src-staging", "tgt-staging"), 0)
        self.assertEqual(sorted(owners), [
            (name, 200, 201) for name in
            sorted([".snapshots", "beside the payload", "data", "file", "link",
                    "the services own"])])
        self.assertEqual(modes["file"], 0o4755)

    def test_an_unknown_owner_stays_and_is_counted(self):
        (self.vol / "data" / "file").write_text("x")
        with mock.patch.object(servicetree.os, "geteuid", return_value=0), \
             mock.patch.object(servicetree.os, "chown") as chown, \
             mock.patch.object(volumes.users, "owner_map", return_value=lambda uid, gid: None):
            self.assertEqual(volumes.remap_tree(self.vol, "src-staging", "tgt-staging"), 2)
        chown.assert_not_called()


class SeedNewTest(unittest.TestCase):
    def seed(self, origin, fork_from="production", **swap):
        self.target = record_with("data", "new")
        self.target.unseeded = True
        resolved = SimpleNamespace(
            name=NAME, ref=None, escaped_ref=None,
            track=SimpleNamespace(name="staging", fork_from=fork_from, kind="slot"))
        with mock.patch.object(
                 lineage.conf, "lock", lambda *names: contextlib.nullcontext()), \
             mock.patch.object(lineage, "_target_of", return_value=self.target), \
             mock.patch.object(lineage, "_save"), \
             mock.patch.object(lineage.registry, "load", return_value=origin), \
             mock.patch.object(lineage, "_plan", return_value=[]), \
             mock.patch.object(lineage, "_swap", **(swap or {"return_value": []})) as swap:
            return lineage.seed_new(resolved, "2026-12-29T00:00:00Z"), swap.called

    def test_only_the_same_project_with_every_volume_seeds(self):
        self.assertEqual(
            self.seed(record_with("data", "new")), ([f"forked {NAME} from app-production"], True))
        self.assertFalse(self.target.unseeded)
        foreign = record_with("data", "new")
        foreign.project = "other"
        for origin, why in ((None, "no registry entry"), (foreign, "another project"),
                            (record_with("data"), "no state volume new")):
            with self.subTest(why=why):
                said, swapped = self.seed(origin)
                self.assertFalse(swapped)
                self.assertEqual(len(said), 1)
                self.assertIn(why, said[0])
                self.assertIn("starts empty", said[0])
                self.assertFalse(self.target.unseeded)

    def test_a_track_that_lost_its_fork_source_starts_empty_and_says_so(self):
        said, swapped = self.seed(record_with("data", "new"), fork_from="")
        self.assertFalse(swapped)
        self.assertIn("starts empty", said[0])
        self.assertFalse(self.target.unseeded)

    def test_a_service_that_was_not_seeded_waits_for_it_and_starts_nothing(self):
        with self.assertRaises(errors.GuardenError):
            self.seed(record_with("data", "new"), side_effect=errors.GuardenError("no space"))
        self.target.instances["x"] = registry.Instance(
            ref="b/x", escaped_ref="x", created="", unseeded=True)
        read = registry.Registry.from_document(self.target.to_document())
        for ref, label in ((None, NAME), ("x", f"{NAME}/b/x")):
            with self.subTest(ref=ref), \
                 mock.patch.object(service.registry, "load", return_value=read), \
                 mock.patch.object(service.tool, "call") as call, \
                 self.assertRaises(errors.GuardenError) as caught:
                runner.start_units(NAME, ref)
            call.assert_not_called()
            self.assertTrue(caught.exception.message.startswith(f"{label} was not seeded"))


class IncompleteSetTest(unittest.TestCase):
    def test_a_source_and_a_volume_with_a_dash_are_named_whole(self):
        origin = record_with("other")
        with mock.patch.object(lineage.registry, "load", return_value=origin):
            plan = lineage._plan(
                record_with("app-cache"), lineage.Source("app-production"),
                [registry.Volume(name="app-cache", kind="state")], {}, "now")
        with self.assertRaises(errors.GuardenError) as caught:
            lineage._validate(plan, NAME)
        self.assertIn("app-cache (not declared by 'app-production')", caught.exception.message)


class Killed(BaseException):
    pass


class TakeBackTest(unittest.TestCase):
    KEYS = ("state.cache", "state.data", "bulk.scratch", "bulk.new")
    SWAP = {"state.cache": "cache.replaced.1", "state.data": "data.replaced.1",
            "bulk.scratch": "scratch.replaced.1", "bulk.new": ""}

    def moves(self, limit):
        made, real = [], servicetree.move

        def move(source, target):
            if len(made) == limit:
                raise Killed
            made.append(target)
            return real(source, target)
        return made, mock.patch.object(servicetree, "move", side_effect=move)

    def run_to(self, killed_exchange, killed_undo):
        """Whether each run got to its end, and what is on the disk after a last, whole undo."""
        resolved = SimpleNamespace(name=NAME, escaped_ref=None)
        target = record_with("cache", "data")
        target.swap = dict(self.SWAP)
        with tempfile.TemporaryDirectory() as directory:
            services = pathlib.Path(directory) / "services"
            cloning = pathlib.Path(directory) / "cloning"
            live = {key: services / NAME / key.replace(".", "/") for key in self.KEYS}
            for key, path in live.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                (cloning / "a" / key).mkdir(parents=True)
                (cloning / "a" / key / "new").touch()
                (cloning / "a" / key / ".snapshots").mkdir()
                if self.SWAP[key]:
                    path.mkdir()
                    (path / "old").touch()
                    (path / ".snapshots" / "1").mkdir(parents=True)
            ended = []
            with mock.patch.object(paths, "SERVICES", services), \
                 mock.patch.object(paths, "CLONING", cloning), \
                 mock.patch.object(volumes, "holding", lambda *_: contextlib.nullcontext()), \
                 mock.patch.object(volumes, "refuse_planted_snapshots"), \
                 mock.patch.object(lineage.users, "service_owner", return_value=(1, 1)):
                for shop, limit, act in (
                    ("a", killed_exchange,
                     lambda shop: lineage._exchange(shop, live, target.swap)),
                    ("b", killed_undo, lambda shop: lineage._move_back(resolved, target, shop)),
                    ("c", None, lambda shop: lineage._move_back(resolved, target, shop)),
                ):
                    (cloning / shop).mkdir(exist_ok=True)
                    made, patched = self.moves(limit)
                    with patched, contextlib.suppress(Killed):
                        act(cloning / shop)
                        ended.append(shop)
            left = sorted(str(path.relative_to(services / NAME))
                          for path in (services / NAME).glob("*/*/**/*")
                          if path.name != ".snapshots")
            return ended, left

    def test_a_kill_at_any_rename_of_the_swap_or_of_its_undo_ends_with_the_old_volumes(self):
        old = [f"{volume}/{what}" for volume in ("bulk/scratch", "state/cache", "state/data")
               for what in (".snapshots/1", "old")]
        undone = set()
        for killed_exchange in range(10):
            for killed_undo in range(10):
                with self.subTest(exchange=killed_exchange, undo=killed_undo):
                    ended, left = self.run_to(killed_exchange, killed_undo)
                    self.assertEqual(left, old)
                    undone.add(tuple(ended))
        self.assertEqual(undone, {("c",), ("b", "c"), ("a", "c"), ("a", "b", "c")})

    def test_an_undo_destroys_no_snapshots_the_service_hid(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(paths, "SERVICES", pathlib.Path(directory)):
            new, old = (pathlib.Path(directory) / NAME / "state" / name for name in "no")
            (new / "hidden" / "1").mkdir(parents=True)
            old.mkdir()
            with self.assertRaises(errors.GuardenError) as caught:
                lineage._hand_back_snapshots(new, old)
            self.assertIn("neither", caught.exception.message)

    def test_a_whole_swap_hands_the_snapshots_of_the_state_volumes_over(self):
        with mock.patch.object(lineage, "_move_back"):
            self.assertEqual(self.run_to(None, None)[1], sorted([
                "bulk/new/new", "bulk/scratch/new", "bulk/scratch.replaced.1/old",
                "bulk/scratch.replaced.1/.snapshots/1", "state/cache.replaced.1/old",
                "state/cache/.snapshots/1", "state/cache/new", "state/data.replaced.1/old",
                "state/data/.snapshots/1", "state/data/new"]))

    def test_a_cut_off_swap_is_in_the_record_and_starts_nothing(self):
        record = record_with("data")
        record.instances["x"] = registry.Instance(
            ref="x", escaped_ref="x", created="", swap={"state.data": "data.replaced.1"})
        read = registry.Registry.from_document(record.to_document())
        self.assertFalse(read.half_swapped())
        self.assertTrue(read.half_swapped("x"))
        self.assertEqual(read.instances["x"].swap, {"state.data": "data.replaced.1"})
        with mock.patch.object(service.registry, "load", return_value=read), \
             mock.patch.object(service.tool, "call") as call, \
             self.assertRaises(errors.GuardenError) as caught:
            runner.start_units(NAME, "x")
        call.assert_not_called()
        self.assertIn("cut off", caught.exception.message)


class StartAgainTest(unittest.TestCase):
    def start_again(self, was_running, linked, broken=()):
        started = []

        def call(command, **how):
            unit = command[-1]
            if "start" in command:
                started.append(unit)
            return SimpleNamespace(
                returncode=int(unit in broken), ok=True, stdout="", stderr=f"{unit} timed out")

        held = lineage._Units(SimpleNamespace(name=NAME, ref=None, escaped_ref=None))
        held._was_running, held._linked = was_running, linked
        with mock.patch.object(service.registry, "load", return_value=None), \
             mock.patch.object(runner, "_user_units", return_value=[]), \
             mock.patch.object(runner, "autostart"), \
             mock.patch.object(units, "units_of",
                               return_value=["db", "node", "web"]), \
             mock.patch.object(service.tool, "call", side_effect=call):
            try:
                held.start_again()
                return started, held.said
            except errors.GuardenError as exc:
                return started, exc.message

    def test_a_unit_that_does_not_start_keeps_no_other_one_down(self):
        units = ["db.service", "node.service", "web.service"]
        started, said = self.start_again(units, units, broken=("db", "node"))
        self.assertEqual(started, ["db", "node", "web"])
        self.assertIn("unit db exited", said)
        self.assertIn("unit node exited", said)
        self.assertNotIn("unit web", said)
        self.assertTrue(said.endswith(f"start it with `weedr service start {NAME}`"))

    def test_a_unit_that_did_not_run_is_not_started_and_is_named(self):
        started, said = self.start_again(["web.service"], ["node.service", "web.service"])
        self.assertEqual(started, ["web"])
        self.assertIn("without node.service", said)
        started, said = self.start_again([], [])
        self.assertEqual(started, [])
        self.assertIn("stays stopped", said)


class SnapshotAllTest(unittest.TestCase):
    def test_a_failing_service_does_not_stop_the_rest_and_is_saved(self):
        records = {
            "a-staging": SimpleNamespace(service="a-staging",
                                         volumes={"data": SimpleNamespace(snapshots=None)}),
            "b-staging": SimpleNamespace(service="b-staging", volumes={}),
        }
        saved = []

        def load(name):
            if name == "a-full":
                raise OSError(28, "No space left on device")
            if name not in records:
                raise errors.GuardenError(f"{name} is not valid", errors.HOST_NOT_AS_ASSUMED)
            return records[name]

        def snapshot(record, now, into):
            if record.service == "a-staging":
                record.volumes["data"].snapshots = 7
                raise errors.GuardenError(
                    "a-staging:data has no volume", errors.HOST_NOT_AS_ASSUMED)
            into.append("snapshotted b-staging:data@3")

        @contextlib.contextmanager
        def lock(*names):
            yield

        err = io.StringIO()
        names = ["a-broken", "a-full", *records]
        with mock.patch.object(lineage.registry, "load", side_effect=load), \
             mock.patch.object(lineage.conf, "lock", lock), \
             mock.patch.object(lineage, "snapshot", side_effect=snapshot), \
             mock.patch.object(
                 lineage, "_save",
                 side_effect=lambda record: saved.append(record.service)), \
             contextlib.redirect_stderr(err):
            lines, failed = lineage.snapshot_services(names, "2026-12-25T00:00:00Z")
        self.assertTrue(failed)
        self.assertEqual(saved, ["a-staging", "b-staging"])
        self.assertEqual(records["a-staging"].volumes["data"].snapshots, 7)
        self.assertIn("snapshotted b-staging:data@3", lines)
        error_lines = [line for line in err.getvalue().splitlines() if line.startswith("error:")]
        self.assertEqual(len(error_lines), 3, err.getvalue())
        self.assertIn("a-broken", error_lines[0])
        self.assertIn("a-full: [Errno 28] No space left", error_lines[1])
        self.assertIn("a-staging", error_lines[2])


class PinsTest(unittest.TestCase):
    def test_a_pin_that_only_root_can_read_is_listed_with_the_command_that_repairs_it(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(paths, "STAKES", pathlib.Path(directory)), \
             mock.patch.object(pins.os, "open", side_effect=PermissionError(13, "denied")):
            (paths.STAKES / "app-staging:data@3").write_text("kept")
            found, stray = pins.stored()
        self.assertEqual(stray, [])
        self.assertIn("`stakes pin app-staging:data@3 <note>` as root",
                      found[ids.SnapshotId("app-staging", "data", 3)])

    def test_a_link_or_directory_in_a_pins_place_is_refused(self):
        snapshot = ids.SnapshotId("app-staging", "data", 3)
        with tempfile.TemporaryDirectory() as directory:
            stakes = pathlib.Path(directory) / "stakes"
            stakes.mkdir()
            other = pathlib.Path(directory) / "other"
            other.write_text("kept")
            other.chmod(0o600)
            (stakes / str(snapshot)).symlink_to(other)
            with mock.patch.object(paths, "STAKES", stakes), \
                 mock.patch.object(pins, "_numbers", return_value=[3, 4, 5]):
                with self.assertRaises(errors.GuardenError) as caught:
                    pins.write(snapshot, "note")
                self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
                in_the_way = ids.SnapshotId("app-staging", "data", 4)
                (stakes / str(in_the_way)).mkdir()
                with self.assertRaises(errors.GuardenError):
                    pins.write(in_the_way, "note")
                pipe = ids.SnapshotId("app-staging", "data", 5)
                os.mkfifo(stakes / str(pipe))
                reader = os.open(stakes / str(pipe), os.O_RDONLY | os.O_NONBLOCK)
                self.addCleanup(os.close, reader)
                with self.assertRaises(errors.GuardenError):
                    pins.write(pipe, "note")
                (stakes / str(pipe)).unlink()
                self.assertEqual(pins.stored(), ({}, [str(snapshot), "app-staging:data@4"]))
                self.assertIsNone(pins.note_of(snapshot))
            self.assertEqual(other.read_text(), "kept")
            self.assertEqual(other.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
