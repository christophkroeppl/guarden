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

from guarden import (
    errors,
    furrow,
    images,
    imageusers,
    manifest,
    names,
    paths,
    publications,
    registry,
    runner,
    service,
    share,
    tool,
    twig,
    units,
    weedr,
)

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


class RouteClaimTest(Host):
    """The refs of a service share its record, and each keeps the route hosts it declares."""

    TRACK = SimpleNamespace(name="preview", kind="instance", host_prefix="preview.")
    CONFIG = SimpleNamespace(tunnel_domain="", publication_range=(20000, 20100),
                             edge=SimpleNamespace(dashboard="off"))

    def previews(self, **fields) -> registry.Registry:
        return record(instances={
            ref: registry.Instance(ref=ref, escaped_ref=ref, created="") for ref in ("one", "two")
        }, **fields)

    def ingest(self, ref: str, *hosts: str, fails: bool = False) -> registry.Registry:
        document = manifest.Manifest(Path("s.yml"), "shop", None, routes=[
            manifest.Route(container="web", port=80, auth=False, host=host) for host in hosts])
        asked = SimpleNamespace(name=NAME, ref=ref, escaped_ref=ref, track=self.TRACK)
        held = registry.load(NAME)
        service._allocate(asked, held, document, self.CONFIG, service.Source(kind="poke"),
                          dict.fromkeys(hosts, "tunnel"))
        registry.save(held, (0, 0))
        if not fails:
            service._finish(asked, document, self.CONFIG, None)
        return registry.load(NAME)

    def test_a_renamed_host_leaves_the_other_previews_theirs(self) -> None:
        registry.save(self.previews(), (0, 0))
        for ref in ("one", "two"):
            self.ingest(ref, "shop")
        held = self.ingest("one", "next", fails=True)
        self.assertEqual(held.hosts_of("one"), {"shop": "preview.shop", "next": "preview.next"})
        held = self.ingest("one", "next")
        self.assertEqual(held.hosts_of("one"), {"next": "preview.next"})
        self.assertEqual(held.hosts_of("two"), {"shop": "preview.shop"})
        self.assertEqual(held.route_destinations, {"shop": "tunnel", "next": "tunnel"})
        self.assertEqual(twig._addresses(held), ["preview.next/one", "preview.shop/two"])
        self.assertEqual(share.destinations(held, "one"), [("next", "tunnel")])

    def test_a_preview_is_not_asked_about_a_private_route_only_another_holds(self) -> None:
        registry.save(self.previews(), (0, 0))
        self.ingest("one", "old")
        held = self.ingest("two")
        document = manifest.Manifest(Path("s.yml"), "shop", None, routes=[
            manifest.Route(container="web", port=80, auth=False, host="new")])
        track = SimpleNamespace(expose="edge")

        def ask(ref: str) -> dict[str, str]:
            with mock.patch.object(service.overrides_mod, "load",
                                   return_value=service.overrides_mod.Overrides()):
                return service._destinations(
                    held, track, document, SimpleNamespace(modules=["cloudflared"]), NAME, ref)

        self.assertEqual(ask("two"), {"new": "edge"})
        for ref in ("one", "fresh"):
            with self.subTest(ref=ref), self.assertRaisesRegex(errors.GuardenError, "'old'"):
                ask(ref)

    def test_a_host_is_free_once_no_preview_holds_it(self) -> None:
        registry.save(self.previews(), (0, 0))
        self.ingest("one", "shop")
        self.ingest("two", "shop", "next")
        held = registry.load(NAME)
        self.assertTrue(held.release_routes("two"))
        self.assertEqual(held.route_hosts, {"shop": "preview.shop"})
        self.assertTrue(held.release_routes("one"))
        self.assertFalse(held.release_routes("one"))
        self.assertEqual(
            (held.route_hosts, held.route_destinations, held.route_refs), ({}, {}, {}))
        self.assertEqual(publications.host_holders([held], self.CONFIG), {})

    def test_a_record_of_an_older_version_is_every_previews_until_each_deploys(self) -> None:
        old = {"route_hosts": {"shop": "preview.shop"}, "route_destinations": {"shop": "tunnel"}}
        registry.save(self.previews(**old), (0, 0))
        self.assertNotIn("route_refs", registry.load(NAME).to_document())
        for ref in ("one", "two"):
            self.assertEqual(registry.load(NAME).hosts_of(ref), old["route_hosts"])
        self.assertEqual(self.ingest("one", "next").hosts_of("two"), old["route_hosts"])
        held = self.ingest("two", "next")
        self.assertEqual(held.route_hosts, {"next": "preview.next"})
        slot = record(**old)
        self.assertEqual(slot.hosts_of(""), old["route_hosts"])
        slot.release_routes("", ["next"])
        self.assertEqual(slot.route_hosts, {})


    def test_a_share_ends_for_a_host_its_service_gave_back(self) -> None:
        registry.save(self.previews(), (0, 0))
        held = self.ingest("one", "shop", "next")
        issued = share.Issuance(id="a", service=NAME, ref="one", email="a@example.com", issued=0,
                                deadline=9, hosts=list(held.route_hosts.values()))
        self.assertEqual(share._still_held(issued), issued)
        self.ingest("two", "next")
        self.ingest("one", "shop")
        self.assertEqual(share._still_held(issued).hosts, ["preview.shop"])
        registry.delete(NAME)
        self.assertEqual(share._still_held(issued).hosts, [])


class PinTest(Host):
    def pin_file(self, ref: str) -> Path:
        return paths.admin_pod_dropin_dir(990, units.entry_stem("shop", ref)) / paths.KEEPID_DROPIN

    def test_a_drop_in_that_cannot_be_changed_is_one_error_and_exit_1(self) -> None:
        directory = units.unit_dir(NAME, "one")
        directory.mkdir(parents=True)
        (directory / "shop.pod").write_text("[Pod]\n")
        blocked = self.pin_file("one").parent
        blocked.parent.mkdir(parents=True)
        blocked.write_text("a file where the directory goes")
        for pin in ("keep-id:uid=1001,gid=1001", None):
            with self.subTest(pin=pin), self.assertRaises(errors.GuardenError) as caught:
                imageusers._pin_pods(record(), "one", pin)
            self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
            self.assertIn(str(self.pin_file("one")), caught.exception.message)

    def test_a_start_writes_its_own_images_line_and_renders_nothing(self) -> None:
        held = record(instances={
            ref: registry.Instance(ref=ref, escaped_ref=ref, created="") for ref in ("one", "two")
        })
        registry.save(held, (0, 0))
        for ref in ("one", "two"):
            directory = units.unit_dir(NAME, ref)
            directory.mkdir(parents=True)
            (directory / "web.container").write_text(f"[Container]\nImage=localhost/{ref}:1\n")
            (directory / "shop.pod").write_text("[Pod]\n")
        users = {"localhost/one:1": (1001, 1001), "localhost/two:1": (1002, 1002)}

        def probe(_name, reference):
            if reference == "localhost/one:1":
                imageusers.ensure_owner_line(NAME, "two")
            return users[reference]

        with mock.patch.object(imageusers, "_probe_image", side_effect=probe), \
             mock.patch.object(units, "install", side_effect=AssertionError("rendered")):
            imageusers.ensure_owner_line(NAME, "one")
        self.assertIn("UserNS=keep-id:uid=1001,gid=1001\n", self.pin_file("one").read_text())
        self.assertIn("UserNS=keep-id:uid=1002,gid=1002\n", self.pin_file("two").read_text())

    def test_an_image_that_does_not_run_is_one_line_with_podmans_reason(self) -> None:
        inspected = '[{"Config": {"Entrypoint": ["/x\\n\\u001b[31merror: forged.sh"]}}]'
        answers = {"image": tool.Result((), 0, inspected, ""),
                   "run": tool.Result((), 127, "root:x:0:0", "no\ncontainer \x1b[31m")}
        with mock.patch.object(images, "podman", side_effect=lambda _, verb, *__: answers[verb]), \
             self.assertRaises(errors.GuardenError) as caught:
            imageusers._probe_image(NAME, "localhost/one:1")
        self.assertIn("podman exited 127: no container ?[31m", caught.exception.message)
        self.assertNotIn("root:x", caught.exception.message)
        self.assertTrue(caught.exception.message.isprintable())

    def test_no_pin_takes_the_file_away_and_a_pin_needs_a_pod(self) -> None:
        directory = units.unit_dir(NAME, "one")
        directory.mkdir(parents=True)
        with self.assertRaises(errors.GuardenError):
            imageusers._pin_pods(record(), "one", "keep-id:uid=1,gid=1")
        (directory / "shop.pod").write_text("[Pod]\n")
        imageusers._pin_pods(record(), "one", "keep-id:uid=1,gid=1")
        self.assertTrue(self.pin_file("one").exists())
        imageusers._pin_pods(record(), "one", None)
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

        def install(deploy):
            deploy.ready(self.root)
            deploy.stop()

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
                    service.Outcome(resolved=resolved, app=""), install)),
                mock.patch.object(runner, "stop_units", stop_units),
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
