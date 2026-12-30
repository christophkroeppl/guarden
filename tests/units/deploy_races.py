"""Two deploys, ingests or drops that overlap: each keeps to its own files and answers."""

from __future__ import annotations

import contextlib
import io
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import errors, furrow, names, paths, registry, service, tool, units, weedr

NAME = "shop-preview"


def record(**fields) -> registry.Registry:
    return registry.Registry(
        service=NAME, workload="shop", project="shop", environment="preview", uid=990,
        created="2026-12-29T00:00:00Z", **fields,
    )


class Host(unittest.TestCase):
    def setUp(self) -> None:
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name)
        for target, name, value in (
            (paths, "LOCKS", self.root / "locks"),
            (paths, "REGISTRY", self.root / "registry"),
            (paths, "SERVICES", self.root / "services"),
            (paths, "ETC", self.root / "etc"),
            (paths, "ADMIN_UNITS", self.root / "etc/containers/systemd/users"),
            (furrow, "QUEUE", self.root / "queue"),
            (units.users, "group_id", lambda _name: 0),
        ):
            self.enterContext(mock.patch.object(target, name, value))
        (self.root / "registry").mkdir()
        (self.root / "queue").mkdir()


class HashTest(Host):
    def finish(self, held: registry.Registry, ingest: str, ref: str | None = None) -> str | None:
        registry.save(held, (0, 0))
        units._record_source_hash(NAME, ref, "tree", ingest)
        return registry.load(NAME).deployment(ref).source_hash

    def test_only_the_ingest_that_began_last_records_its_hash(self) -> None:
        self.assertEqual(self.finish(record(ingest="mine"), "mine"), "tree")
        self.assertIsNone(self.finish(record(ingest="later"), "mine"))

    def test_a_preview_is_not_disturbed_by_the_ingest_of_another(self) -> None:
        held = record(ingest="base", instances={
            ref: registry.Instance(ref=ref, escaped_ref=ref, created="", ingest=ref)
            for ref in ("one", "two")
        })
        self.assertEqual(self.finish(held, "one", "one"), "tree")
        self.assertIsNone(registry.load(NAME).instances["two"].source_hash)

    def test_a_record_from_before_the_field_loads_and_a_module_records_its_hash(self) -> None:
        self.assertEqual(self.finish(record(source_hash="old"), None), "tree")


class PinTest(Host):
    def pin_file(self, ref: str) -> Path:
        return paths.admin_pod_dropin_dir(990, units.entry_stem("shop", ref)) / paths.KEEPID_DROPIN

    def test_a_start_writes_its_own_images_line_and_renders_nothing(self) -> None:
        held = record(instances={
            ref: registry.Instance(ref=ref, escaped_ref=ref, created="") for ref in ("one", "two")
        })
        registry.save(held, (0, 0))
        for ref in ("one", "two"):
            directory = service.units_dir(NAME, ref)
            directory.mkdir(parents=True)
            (directory / "web.container").write_text(f"[Container]\nImage=localhost/{ref}:1\n")
            (directory / "shop.pod").write_text("[Pod]\n")
        users = {"localhost/one:1": (1001, 1001), "localhost/two:1": (1002, 1002)}

        def probe(_name, _record, reference):
            if reference == "localhost/one:1":
                service.ensure_owner_line(NAME, "two")
            return users[reference]

        with mock.patch.object(service, "probe_image", side_effect=probe), \
             mock.patch.object(units, "install", side_effect=AssertionError("rendered")):
            service.ensure_owner_line(NAME, "one")
        self.assertIn("UserNS=keep-id:uid=1001,gid=1001\n", self.pin_file("one").read_text())
        self.assertIn("UserNS=keep-id:uid=1002,gid=1002\n", self.pin_file("two").read_text())

    def test_no_pin_takes_the_file_away_and_a_pin_needs_a_pod(self) -> None:
        directory = service.units_dir(NAME, "one")
        directory.mkdir(parents=True)
        with self.assertRaises(errors.GuardenError):
            service._pin_pods(record(), "one", "keep-id:uid=1,gid=1")
        (directory / "shop.pod").write_text("[Pod]\n")
        service._pin_pods(record(), "one", "keep-id:uid=1,gid=1")
        self.assertTrue(self.pin_file("one").exists())
        service._pin_pods(record(), "one", None)
        self.assertFalse(self.pin_file("one").exists())


class DeployTest(Host):
    def test_a_deploy_leaves_the_stop_to_the_install_and_shows_its_warnings(self) -> None:
        registry.save(record(), (0, 0))
        ran: list[tuple[str, ...]] = []

        def call(argv, **_options):
            words = argv[argv.index("service") + 1:]
            ran.append((words[0], *(word for word in words if word.startswith("--"))))
            if "--check" in words:
                return tool.Result((), 1, f"{NAME} would deploy\n", "")
            return tool.Result((), 0, "", f"warning: from the {words[0]}\n")

        with (
            mock.patch.object(furrow.tool, "call", call),
            mock.patch.object(furrow, "_gate", return_value=("not-required", "")),
            mock.patch.object(furrow, "_sync_roots"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as said,
        ):
            furrow._sequence({"project": "shop", "sha": "9f2c1ab"},
                             SimpleNamespace(name=NAME, escaped_ref=None), NAME)
        self.assertEqual(ran, [("ingest", "--check", "--from"), ("ingest", "--from", "--stop"),
                               ("start",)])
        self.assertEqual(said.getvalue(), "warning: from the ingest\n")

    def test_what_cannot_start_is_refused_before_the_stop(self) -> None:
        resolved = SimpleNamespace(name=NAME, escaped_ref=None)
        refusal = errors.GuardenError("no value is planted", errors.HOST_NOT_AS_ASSUMED)
        for ready, stop, words, left in (
            (refusal, None, "no value is planted; nothing was stopped, so what ran still runs", []),
            (None, errors.GuardenError("no answer", 1), "no answer; the units were being stopped",
             ["stop"]),
        ):
            done: list[str] = []

            def stop_units(*_args, done=done, stop=stop):
                done.append("stop")
                raise stop

            with (
                self.subTest(words=words),
                mock.patch.object(service, "_create", return_value=(
                    service.Outcome(resolved=resolved, app=""), lambda stop: stop(()))),
                mock.patch.object(service, "stop_units", stop_units),
                self.assertRaises(errors.GuardenError) as caught,
            ):
                service.create(resolved, None, None, "", ready=mock.Mock(side_effect=ready))
            self.assertIn(words, caught.exception.message)
            self.assertEqual(done, left)

    def test_a_host_that_does_not_follow_a_finished_install_still_gets_it_started(self) -> None:
        args = SimpleNamespace(name=f"{NAME}/one", source=["poke", "shop@9f2c1ab"], stop=True)
        for follow in ({"return_value": 1}, {"side_effect": errors.GuardenError("no edge", 1)},
                       {"return_value": 0}):
            with (
                self.subTest(follow=follow),
                mock.patch.object(weedr.config_mod, "load", return_value=SimpleNamespace(
                    tracks=[SimpleNamespace(name="preview", kind="instance")])),
                mock.patch.object(weedr.lineage, "take_back"),
                mock.patch.object(weedr.service, "create"),
                mock.patch.object(weedr, "_follow", **follow),
                mock.patch.object(weedr, "_start") as start,
                contextlib.redirect_stderr(io.StringIO()),
                contextlib.suppress(errors.GuardenError),
            ):
                weedr._create(args, allow_default=False, verb="ingest")
            self.assertEqual(start.call_count, 0 if follow == {"return_value": 0} else 1)


class QueueTest(Host):
    def put(self, service_name: str, ref: str, state: str = furrow.QUEUED) -> None:
        furrow._write({
            "name": f"{service_name}-{ref}@1", "service": service_name, "ref": ref,
            "project": "shop", "state": state, "build": True, "order": 0,
            "pid": None if state == furrow.QUEUED else 1,
        })

    def test_previews_of_one_service_never_build_at_one_time(self) -> None:
        self.put(NAME, "one", furrow.BUILDING)
        self.put(NAME, "two")
        with mock.patch.object(furrow, "_lanes", return_value=2):
            self.assertIsNone(furrow._claim())
            self.put("shop-staging", "")
            self.assertEqual(furrow._claim()["service"], "shop-staging")

    def test_a_claim_whose_pid_is_another_process_by_now_is_queued_again(self) -> None:
        self.put(NAME, "one")
        with mock.patch.object(furrow, "_lanes", return_value=1):
            claimed = furrow._claim()
        self.assertEqual(furrow._entries_fresh()[0]["state"], furrow.BUILDING)
        furrow._write({**claimed, "pid_began": claimed["pid_began"] - 1})
        self.assertEqual(furrow._entries_fresh()[0]["state"], furrow.QUEUED)

    def test_a_waiting_deploy_reads_no_request_that_another_one_takes_away(self) -> None:
        read, finishing = furrow._read, []

        def read_while_it_finishes(name):
            done = {**read(name), "outcome": 0}
            finishing.append(threading.Thread(target=furrow._retire, args=(done,)))
            finishing[-1].start()
            finishing[-1].join(timeout=0.2)
            return read(name)

        for look, seen, after in (
            (furrow._busy, True, False),
            (lambda: furrow._settled(f"{NAME}-one@1"), None, 0),
        ):
            self.put(NAME, "one")
            with mock.patch.object(furrow, "_read", side_effect=read_while_it_finishes):
                self.assertEqual(look(), seen)
            finishing[-1].join()
            self.assertEqual(look(), after)

    def drop(self, states: list[str | None]) -> tuple[int | None, str]:
        """Drop the ref while its request goes through `states`, one for each look."""
        track = SimpleNamespace(name="preview", kind="instance")
        asked = names.resolve(f"{NAME}/x", [track], allow_default=False)
        held = record()
        looks = iter(states)

        def entries():
            state = next(looks)
            if state == "deployed":
                held.instances["x"] = None
            if state in ("deployed", None):
                return []
            return [{"project": "shop", "ref": "x", "state": state}]

        def services(*_args):
            return [NAME] if "x" in held.instances else []

        with (
            mock.patch.object(furrow, "_require_granted_project"),
            mock.patch.object(furrow, "_sync_roots"),
            mock.patch.object(furrow, "_entries_fresh", side_effect=entries),
            mock.patch.object(furrow, "_services_with_ref", side_effect=services),
            mock.patch.object(
                furrow, "_weedr_drop", side_effect=lambda _one: held.instances.clear()) as drop,
            mock.patch.object(furrow.config_mod, "load",
                              return_value=SimpleNamespace(tracks=[track])),
            mock.patch.object(furrow.time, "sleep"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            try:
                code, said = furrow._project_drop("shop", asked), ""
            except errors.GuardenError as failure:
                code, said = failure.code, failure.message
        self.dropped = drop.call_count
        return code, said

    def test_a_drop_waits_for_a_deploy_that_runs(self) -> None:
        self.assertEqual(self.drop([furrow.BUILDING, furrow.DEPLOYING, "deployed", None]), (0, ""))
        self.assertEqual(self.dropped, 1)

    def test_a_drop_does_not_wait_for_a_deploy_nobody_runs(self) -> None:
        code, said = self.drop([furrow.QUEUED])
        self.assertEqual(code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn("still queued", said)


if __name__ == "__main__":
    unittest.main()
