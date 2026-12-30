"""`url:` on a database edge: what it parses to, what it refuses and what it composes.

The machine half (podman hands the value over, nothing on disk shows it, a moved
provider is followed) is `tests/t505-edge-url.sh`.
"""

import contextlib
import io
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import edges, errors, gate, lineage, manifest, registry, render, secretschema, service

CONSUMER = "app-staging"
PROVIDER = "postgres-staging"
NOW = "2026-12-25T00:00:00Z"


def entry(**changes) -> dict:
    base = {"service": "postgres", "as": "db", "port": 5432, "auth": "database",
            "url": ["DATABASE_URL"]}
    base.update(changes)
    return {key: value for key, value in base.items() if value is not None}


def parse(*needs: dict, **top) -> manifest.Manifest:
    import yaml

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "service.yml"
        path.write_text(yaml.safe_dump({"project": "app", "needs": list(needs), **top}))
        return manifest.read(path)


def record(**changes) -> registry.Registry:
    fields = {"service": CONSUMER, "workload": "app", "project": "app",
              "environment": "staging", "uid": 990, "created": NOW}
    return registry.Registry(**{**fields, **changes})


class ParseTest(unittest.TestCase):
    def refused(self, needs: dict, *words: str) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            parse(needs)
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        for word in words:
            self.assertIn(word, caught.exception.message)

    def test_the_names_are_kept_in_order(self):
        document = parse(entry(url=["DATABASE_URL", "NUXT_DATABASE_URL"], databases=["shop"]))
        self.assertEqual(document.needs[0].url, ("DATABASE_URL", "NUXT_DATABASE_URL"))

    def test_an_edge_without_it_has_none(self):
        self.assertEqual(parse(entry(url=None)).needs[0].url, ())

    def test_a_dump_reads_back(self):
        document = parse(entry(databases=["shop"]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "service.yml"
            path.write_text(manifest._dump(document))
            self.assertEqual(manifest.read(path).needs, document.needs)

    def test_another_auth_kind_is_refused(self):
        for auth in ("secret", "none"):
            with self.subTest(auth=auth):
                self.refused(entry(auth=auth), "url:", f"auth: {auth}")

    def test_a_tunnel_edge_is_refused(self):
        for auth in ("secret", "none", "database"):
            with self.subTest(auth=auth):
                self.refused(
                    entry(auth=auth, via="tunnel", hostname="db.example.com", port=None),
                    "auth: database",
                )

    def test_an_app_edge_is_refused(self):
        self.refused(entry(service=None, app="api", auth="none"), "url:")

    def test_several_databases_are_refused(self):
        self.refused(entry(databases=["a", "b"]), "exactly one", "a, b")

    def test_only_a_list_of_variable_names(self):
        for value in ("DATABASE_URL", [], {"a": ["X"]}, ["1X"], ["A-B"], ["A B"], ["X\n"],
                      ["X,type=mount"], [7], [""]):
            with self.subTest(value=value):
                self.refused(entry(url=value), "url:")

    def test_a_name_twice_is_refused(self):
        self.refused(entry(url=["X", "X"]), "more than once")


class NamesTest(unittest.TestCase):
    def check(self, *needs, schema=(), environment=None, **top):
        edges.check_urls(parse(*needs, **top), set(schema), environment or {})

    def refused(self, *args, word: str, **kwargs):
        with self.assertRaises(errors.GuardenError) as caught:
            self.check(*args, **kwargs)
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn(word, caught.exception.message)

    def test_a_free_name_passes(self):
        self.check(entry(), schema=["TOKEN"], environment={"web": {"LANG"}})

    def test_the_edges_own_url_name_is_free(self):
        self.check(entry(url=["DB_URL"]))

    def test_a_schema_key(self):
        self.refused(entry(), schema=["DATABASE_URL"], word="secret schema")

    def test_a_schema_key_under_the_planted_credential(self):
        self.refused(entry(), schema=["DB_URL"], word="DB_URL")

    def test_a_container_variable(self):
        self.refused(entry(), environment={"web": {"DATABASE_URL"}}, word="'web'")

    def test_a_generated_name_of_any_edge(self):
        for name in ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_DATABASE"):
            with self.subTest(name=name):
                self.refused(entry(url=[name]), word="generates it")
        self.refused(entry(url=["DB_SHOP_DATABASE"], databases=["shop"]), word="generates it")
        other = entry(**{"as": "api"}, auth="secret", url=None)
        self.refused(entry(url=["API_SECRET"]), other, word="as: api")

    def test_a_sibling_name(self):
        self.refused(entry(url=["WEB_PORT"]), siblings=[{"container": "web", "port": 80}],
                     word="sibling")

    def test_another_edges_url_name(self):
        self.refused(entry(), entry(**{"as": "db2"}), word="as: db`")

    def test_two_edges_that_would_share_one_credential(self):
        self.refused(entry(databases=["x"]), entry(**{"as": "db_x"}, url=["OTHER"]),
                     word="DB_X_URL")

    def test_two_apps_with_one_container_name_keep_both_sets(self):
        with tempfile.TemporaryDirectory() as directory:
            roots = [Path(directory) / name for name in ("a", "b")]
            for root, variable in zip(roots, ("DATABASE_URL", "OTHER"), strict=True):
                (root / ".guarden" / "quadlet").mkdir(parents=True)
                (root / ".guarden" / "quadlet" / "web.container").write_text(
                    f"[Container]\nImage=x\nEnvironment={variable}=1\n")
            document = parse(entry())
            with self.assertRaises(errors.GuardenError) as caught:
                service._check_url_names(document, roots, [document, document], "staging")
            self.assertIn("'web'", caught.exception.message)

    def test_a_bare_name_is_seen_by_the_render_too(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".guarden" / "quadlet").mkdir(parents=True)
            (root / ".guarden" / "quadlet" / "web.container").write_text(
                "[Container]\nImage=docker.io/library/x:1\nEnvironment=DATABASE_URL\n")
            document = parse(entry())
            source = render.resolve_unit_source(root, document)
            self.assertEqual(render._unit_body(source.units["web"])["environment"], {})
            with self.assertRaises(errors.GuardenError) as caught:
                render.build(root, document, source, None)
            self.assertIn("'web'", caught.exception.message)

    def test_the_unit_source_is_read_for_its_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "compose.yaml").write_text(
                "services:\n  a:\n    image: x\n    environment: {ONE: '1'}\n"
                "  b:\n    image: x\n    environment: [TWO=2, THREE]\n  c:\n    image: x\n"
            )
            self.assertEqual(render.declared_environment(root),
                             {"a": {"ONE"}, "b": {"TWO", "THREE"}, "c": set()})
            (root / "compose.yaml").unlink()
            quadlet = root / ".guarden" / "quadlet"
            quadlet.mkdir(parents=True)
            (quadlet / "web.container").write_text(
                "[Container]\nImage=x\nEnvironment=ONE=1 \"TWO=a b\" THREE\n"
            )
            self.assertEqual(render.declared_environment(root), {"web": {"ONE", "TWO", "THREE"}})


class RequestTest(unittest.TestCase):
    def test_one_request_per_name_and_no_value(self):
        document = parse(entry(url=["DATABASE_URL", "OTHER_URL"], databases=["shop"]))
        self.assertEqual(
            render._secret_requests(document, secretschema.Schema(path=Path("/none"))),
            ["DB_PASSWORD,type=mount",
             "DB_SHOP_URL,type=env,target=DATABASE_URL",
             "DB_SHOP_URL,type=env,target=OTHER_URL"],
        )


class ComposeTest(unittest.TestCase):
    def test_a_plain_url(self):
        self.assertEqual(
            edges.connection_url("app-staging", "s3-_x", PROVIDER, 20001, "app-staging-shop"),
            "postgres://app-staging:s3-_x@postgres-staging:20001/app-staging-shop",
        )

    def test_the_user_the_password_and_the_name_are_percent_encoded(self):
        self.assertEqual(
            edges.connection_url("a@b", "p:/@?#% é", "h", 1, "d/b"),
            "postgres://a%40b:p%3A%2F%40%3F%23%25%20%C3%A9@h:1/d%2Fb",
        )


class PlantTest(unittest.TestCase):
    """The credential store as a dict; everything that decides is the real code."""

    def setUp(self):
        self.store: dict[str, str] = {}
        self.providers = {
            name: record(service=name, publication={"db": port}, provides=["db", "main"])
            for name, port in ((PROVIDER, 20001), ("other-staging", 20009))
        }
        self.pin = PROVIDER
        credentials = edges.credentials
        for target, name, replacement in (
            (credentials, "value", lambda service, key: self.store.get(key)),
            (credentials, "planted", lambda service, key: key in self.store),
            (credentials, "plant", self.plant),
            (credentials, "drop", self.drop),
            (credentials, "store", lambda service, key: self.stored.append(key)),
            (edges.conf, "lock", self.lock),
            (service.registry, "save", self.save),
            (service.users, "group_id", lambda name: 0),
            (edges, "provision", lambda *args: []),
            (edges, "_serving", lambda provider, port: "db"),
            (edges, "resolve_name", lambda *args: self.pin),
            (edges.registry, "load", self.providers.get),
            (gate, "schema_for", self.schema_for),
        ):
            patch = mock.patch.object(target, name, side_effect=replacement)
            patch.start()
            self.addCleanup(patch.stop)
        self.stored: list = []
        self.saved: dict = {}
        self.locks: list[str] = []
        self.declared: tuple[str, ...] = ()

    @contextlib.contextmanager
    def lock(self, *names):
        self.assertFalse(set(names) & set(self.locks), "flock deadlocks on a second hold")
        self.locks += names
        try:
            yield
        finally:
            del self.locks[-len(names):]

    def save(self, held, owner):
        self.saved = held.to_document()

    def schema_for(self, name, app=""):
        return SimpleNamespace(keys=[SimpleNamespace(name=key) for key in self.declared])

    def plant(self, consumer, key, value):
        if key.endswith("_URL"):
            self.assertIn(key, self.saved["urls"], "planted before its claim was saved")
            self.assertIn("creds", self.locks)
        self.store[key] = value

    def drop(self, consumer, key):
        claimed = {*self.saved.get("urls", {}), *(
            f"{edge['as'].upper()}_{kind}" for edge in self.saved["edges"].values()
            for kind in ("PASSWORD", "SECRET"))}
        self.assertIn(key, claimed, "the claim was saved away before the credential")
        self.store.pop(key, None)

    def install(self, held, *needs, ref=""):
        document = parse(*needs)
        edges.install(held, document, SimpleNamespace(), ref)
        service._save_urls(held)
        if edges.release(held, ref, document, SimpleNamespace()):
            self.save(held, None)
        self.assertEqual(self.saved, held.to_document())
        return registry.Registry.from_document(held.to_document())

    def installed(self, held):
        (claim,) = held.urls.values()
        publication, = held.edges[claim["edge"]]["publications"]
        return f"DB_HOST={edges.provider_of(claim['edge'])}\nDB_PORT={publication}\n"

    def preview(self, held, ref):
        held.instances[ref] = registry.Instance(ref=ref, escaped_ref=ref, created=NOW)
        return held

    def test_install_composes_from_the_minted_password(self):
        held = self.install(record(), entry())
        self.assertEqual(
            self.store["DB_URL"],
            f"postgres://{CONSUMER}:{self.store['DB_PASSWORD']}@{PROVIDER}:20001/{CONSUMER}",
        )
        self.assertEqual(self.stored, ["DB_URL"])
        self.assertNotIn(self.store["DB_PASSWORD"], repr(held.to_document()))

    def test_a_check_records_the_edge_an_install_would_and_plants_nothing(self):
        checked = record()
        edges.record(checked, parse(entry()), SimpleNamespace())
        self.assertEqual(self.store, {})
        installed = self.install(record(), entry())
        self.assertEqual((checked.edges, checked.urls), (installed.edges, installed.urls))

    def test_install_composes_from_an_operators_password(self):
        self.store["DB_PASSWORD"] = "p@ss/word"
        self.install(record(), entry())
        self.assertIn(":p%40ss%2Fword@", self.store["DB_URL"])
        self.assertEqual(self.store["DB_PASSWORD"], "p@ss/word")

    def test_an_edge_without_url_plants_none(self):
        held = self.install(record(), entry(url=None))
        self.assertEqual(set(self.store), {"DB_PASSWORD"})
        self.assertEqual(edges.url_keys(held), {})

    def test_a_dropped_url_takes_its_credential_away(self):
        held = self.install(record(), entry())
        held = self.install(held, entry(url=None))
        self.assertEqual(held.urls, {})
        self.assertEqual(set(self.store), {"DB_PASSWORD"})

    def test_a_dropped_edge_takes_its_credential_away(self):
        held = self.install(record(), entry())
        held = self.install(held)
        self.assertEqual((held.edges, held.urls, self.store), ({}, {}, {}))

    def test_a_moved_publication_is_noticed_and_recomposed(self):
        held = self.install(record(), entry())
        before = self.installed(held)
        self.assertFalse(edges.moved(held, parse(entry()), SimpleNamespace(), before))
        self.providers[PROVIDER].publication["db"] = 20002
        self.assertTrue(edges.moved(held, parse(entry()), SimpleNamespace(), before))
        self.assertFalse(
            edges.moved(record(), parse(entry(url=None)), SimpleNamespace(), before),
            "an edge with no url keeps the convergence answer it always had",
        )
        held = self.install(held, entry())
        self.assertIn(f"@{PROVIDER}:20002/", self.store["DB_URL"])

    def test_a_moved_provider_leaves_no_second_claim(self):
        held = self.install(record(), entry())
        before = self.installed(held)
        self.pin = "other-staging"
        self.assertTrue(edges.moved(held, parse(entry()), SimpleNamespace(), before))
        self.install(held, entry())
        self.assertIn("@other-staging:20009/", self.store["DB_URL"])
        held = self.install(held, entry())
        edges.compose_urls(held)
        self.assertIn("@other-staging:20009/", self.store["DB_URL"])

    def test_a_missing_url_makes_the_ingest_run_again(self):
        held = self.install(record(), entry())
        del self.store["DB_URL"]
        self.assertTrue(edges.moved(held, parse(entry()), SimpleNamespace(), self.installed(held)))

    def test_an_absent_provider_has_not_moved(self):
        held = self.install(record(), entry())
        self.providers.clear()
        self.assertFalse(edges.moved(held, parse(entry()), SimpleNamespace(), ""))

    def test_a_new_password_is_composed_at_the_start(self):
        held = self.install(record(), entry())
        self.store["DB_PASSWORD"] = "rotated"
        edges.provision_pending(held)
        self.assertIn(":rotated@", self.store["DB_URL"])

    def test_a_restored_password_is_not_converged(self):
        held = self.install(record(), entry())
        self.store["DB_PASSWORD"] = "restored"
        self.assertTrue(edges.moved(held, parse(entry()), SimpleNamespace(), self.installed(held)))
        held = self.install(held, entry())
        self.assertIn(":restored@", self.store["DB_URL"])
        self.assertFalse(edges.moved(held, parse(entry()), SimpleNamespace(), self.installed(held)))

    def test_an_instances_start_follows_the_publication(self):
        held = self.install(self.preview(record(service="app-preview"), "one"), entry(), ref="one")
        self.providers["app-preview"] = held
        with mock.patch.object(service.firewall_mod, "sync"), \
             mock.patch.object(service.firewall_mod, "load_set") as filtered:
            service.converge_edges("app-preview", "one")
            filtered.assert_not_called()
            self.providers[PROVIDER].publication["db"] = 20002
            service.converge_edges("app-preview", "one")
            filtered.assert_called_once()
        self.assertIn(":20002/", self.store["DB_URL"])

    def start_from_home(self, held, *needs, installed):
        """A slot's start with these `needs:` in its home; the environment file after it."""
        self.providers[CONSUMER] = held
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(service.paths, "manifest_in_home",
                               return_value=Path(directory) / "service.yml"), \
             mock.patch.object(service, "units_dir", return_value=Path(directory)), \
             mock.patch.object(service.paths, "SERVICES", Path(directory)), \
             mock.patch.object(service.paths, "service_home", return_value=Path(directory)), \
             mock.patch.object(service.units, "owner_of",
                               return_value=(os.getuid(), os.getgid())), \
             mock.patch.object(service.units, "install") as rendered, \
             mock.patch.object(service.firewall_mod, "sync"), \
             mock.patch.object(service.firewall_mod, "load_set") as self.filtered:
            (Path(directory) / "service.yml").write_text(manifest._dump(parse(*needs)))
            environment = Path(directory) / render.ENV_FILE
            environment.write_text(installed)
            service.converge_edges(CONSUMER)
            self.assertEqual(rendered.call_count, 0, "rendered from the home")
            return environment.read_text()

    def test_a_start_grants_nothing_the_home_asks_for(self):
        held = self.install(record(), entry())
        before, store = held.to_document(), dict(self.store)
        edges.provision.reset_mock()
        try:
            self.start_from_home(
                held, entry(databases=["stolen"], url=["OTHER_URL"]),
                entry(**{"as": "extra", "url": ["EXTRA_URL"]}), installed=self.installed(held))
        finally:
            self.assertEqual(held.to_document(), before)
            self.assertEqual(self.store, store)
        self.assertEqual([call.args[4] for call in edges.provision.call_args_list], [()])
        self.filtered.assert_not_called()

    def test_a_slots_start_follows_the_publication(self):
        held = self.install(record(), entry())
        installed = "A=1\n" + self.installed(held) + "OTHER_DB_PORT=20001\n"
        self.providers[PROVIDER].publication["db"] = 20002
        after = self.start_from_home(held, entry(), installed=installed)
        self.assertEqual(after, installed.replace("\nDB_PORT=20001", "\nDB_PORT=20002"))
        self.assertIn(":20002/", self.store["DB_URL"])
        self.assertEqual(self.saved["edges"], held.to_document()["edges"])
        self.filtered.assert_called_once()
        self.assertFalse(edges.moved(held, parse(entry()), SimpleNamespace(), after))

    def test_two_previews_with_different_databases_keep_their_own_url(self):
        held = self.preview(record(service="app-preview"), "one")
        held = self.install(held, entry(databases=["old"]), ref="one")
        held = self.install(self.preview(held, "two"), entry(databases=["new"]), ref="two")
        self.assertTrue(self.store["DB_OLD_URL"].endswith("/app-preview-old"))
        self.assertTrue(self.store["DB_NEW_URL"].endswith("/app-preview-new"))

    def refused(self, held, ref, *words, **changes):
        with self.assertRaises(errors.GuardenError) as caught:
            edges.check_claims(held, parse(entry(**changes)), SimpleNamespace(), ref)
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertNotIn("\n", caught.exception.message)
        for word in words:
            self.assertIn(word, caught.exception.message)

    def test_a_url_another_preview_holds_for_another_provider_is_refused(self):
        held = self.install(self.preview(record(service="app-preview"), "one"), entry(), ref="one")
        edges.check_claims(held, parse(entry()), SimpleNamespace(), "two")
        self.pin = "other-staging"
        self.refused(held, "two", "DB_URL", f"{PROVIDER}:5432", "other-staging:5432", "'one'",
                     "another `as:`")
        edges.check_claims(held, parse(entry(url=None)), SimpleNamespace(), "two")
        edges.check_claims(held, parse(entry(**{"as": "db2"})), SimpleNamespace(), "two")

    def test_the_only_preview_may_change_its_provider(self):
        held = self.install(self.preview(record(service="app-preview"), "one"), entry(), ref="one")
        self.pin = "other-staging"
        edges.check_claims(held, parse(entry()), SimpleNamespace(), "one")
        held = self.install(held, entry(), ref="one")
        self.assertIn("@other-staging:20009/", self.store["DB_URL"])
        self.pin = PROVIDER
        self.refused(held, "two", "other-staging")

    def test_a_claim_with_no_live_ref_is_still_named(self):
        for ref, said in (("", "app-preview"), ("gone", "'gone'")):
            with self.subTest(ref=ref):
                self.pin = PROVIDER
                held = self.install(record(service="app-preview"), entry(), ref=ref)
                self.pin = "other-staging"
                self.refused(held, "two", f"on behalf of {said}")

    def test_a_password_no_statement_can_carry_is_refused_before_it_is_planted(self):
        from guarden import weedr

        self.providers[CONSUMER] = self.install(record(), entry())
        before = dict(self.store)
        for bad in ("a\0b", "a\rb", "a\nb"):
            with self.subTest(bad=bad), \
                 mock.patch.object(weedr.credentials, "prompt", return_value=bad), \
                 mock.patch.object(weedr.credentials, "ask_materialiser"), \
                 contextlib.redirect_stdout(io.StringIO()), \
                 self.assertRaises(errors.GuardenError) as caught:
                weedr._secret_set(SimpleNamespace(name=CONSUMER, key="DB_PASSWORD"))
            self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
            self.assertEqual(self.store, before)

    def test_a_slot_may_change_its_provider(self):
        held = self.install(record(), entry())
        self.pin = "other-staging"
        edges.check_claims(held, parse(entry()), SimpleNamespace(), "")

    def test_a_claim_a_dead_run_left_is_released_by_the_next_ingest(self):
        held = self.install(record(), entry())
        self.assertTrue(
            edges.moved(held, parse(entry(url=None)), SimpleNamespace(), self.installed(held)))
        held = self.install(held, entry(url=None))
        self.assertFalse(edges.moved(held, parse(entry(url=None)), SimpleNamespace(), ""))

    def test_removing_the_ref_that_was_named_frees_its_claim(self):
        held = self.install(self.preview(record(service="app-preview"), "one"), entry(), ref="one")
        self.pin = "other-staging"
        self.refused(held, "two", "'one'")
        edges.release(held, "one")
        edges.check_claims(held, parse(entry()), SimpleNamespace(), "two")

    def test_a_rotation_plants_and_composes_under_one_hold(self):
        from guarden import weedr

        held = self.install(record(), entry())
        self.providers[CONSUMER] = held
        with mock.patch.object(weedr.credentials, "prompt", return_value="rotated"), \
             mock.patch.object(weedr.credentials, "ask_materialiser") as asked, \
             contextlib.redirect_stdout(io.StringIO()):
            asked.side_effect = lambda *args: self.assertEqual(self.locks, [])
            weedr._secret_set(SimpleNamespace(name=CONSUMER, key="DB_PASSWORD"))
        asked.assert_called_once()
        self.assertIn(":rotated@", self.store["DB_URL"])

    def test_a_url_claimed_while_the_prompt_was_open_is_not_overwritten(self):
        from guarden import weedr

        def prompt(label):
            self.providers[CONSUMER] = self.install(record(), entry())
            return "typed"

        self.providers[CONSUMER] = record()
        with mock.patch.object(weedr.credentials, "prompt", side_effect=prompt), \
             mock.patch.object(weedr.credentials, "ask_materialiser"), \
             contextlib.redirect_stdout(io.StringIO()), \
             self.assertRaises(errors.GuardenError) as caught:
            weedr._secret_set(SimpleNamespace(name=CONSUMER, key="DB_URL"))
        self.assertIn("set DB_PASSWORD instead", caught.exception.message)
        self.assertTrue(self.store["DB_URL"].startswith("postgres://"))

    def test_a_start_composes_a_missing_url_before_the_gate_asks_for_it(self):
        from guarden import weedr

        resolved = SimpleNamespace(
            name=CONSUMER, ref=None, escaped_ref=None, track=SimpleNamespace(gated=True))
        self.providers[CONSUMER] = self.install(record(), entry())
        url = self.store["DB_URL"]
        passed = errors.GuardenError("past the gate")
        for verb in (weedr._start, weedr._restart):
            del self.store["DB_URL"]
            with self.subTest(verb=verb.__name__), \
                 mock.patch.object(weedr.config_mod, "load",
                                   return_value=SimpleNamespace(tracks={})), \
                 mock.patch.object(weedr.names, "resolve", return_value=resolved), \
                 mock.patch.object(weedr, "_refuse_slot_start"), \
                 mock.patch.object(gate, "schema_for",
                                   return_value=secretschema.Schema(path=gate.ABSENT)), \
                 mock.patch.object(gate, "unit_requests",
                                   return_value=["DB_PASSWORD", "DB_URL"]), \
                 mock.patch.object(gate, "write"), \
                 mock.patch.object(service, "units_of", side_effect=passed), \
                 mock.patch.object(service, "stop_units", side_effect=passed), \
                 self.assertRaises(errors.GuardenError) as caught:
                verb(SimpleNamespace(name=CONSUMER))
            self.assertEqual(caught.exception.message, passed.message)
            self.assertEqual(self.store["DB_URL"], url)

    def test_the_last_claim_takes_the_url_away(self):
        held = self.install(self.preview(record(service="app-preview"), "one"), entry(), ref="one")
        held = self.install(self.preview(held, "two"), entry(), ref="two")
        edges.release(held, "one")
        self.assertIn("DB_URL", self.store)
        edges.release(held, "two")
        self.assertEqual(held.urls, {})
        self.assertNotIn("DB_URL", self.store)

    def previews(self, *needs, **changes):
        held = self.preview(record(service="app-preview", **changes), "one")
        held = self.install(held, *needs, ref="one")
        return self.install(self.preview(held, "two"), *needs, ref="two")

    def test_an_edge_that_moves_leaves_only_the_new_one(self):
        for change, needs, left in (
            ("provider", entry(url=None), {"DB_PASSWORD"}),
            ("port", entry(url=None, port=5433), {"DB_PASSWORD"}),
            ("prefix", entry(url=None, **{"as": "main"}), {"MAIN_PASSWORD"}),
        ):
            with self.subTest(change=change):
                self.store.clear()
                self.pin = PROVIDER
                held = self.install(record(), entry(url=None))
                self.pin = "other-staging" if change == "provider" else PROVIDER
                self.assertTrue(edges.moved(held, parse(needs), SimpleNamespace(), ""))
                held = self.install(held, needs)
                self.assertEqual(
                    list(held.edges),
                    [edges.edge_key(self.pin, needs["port"], needs["as"])])
                self.assertEqual(set(self.store), left)
                self.assertFalse(edges.moved(held, parse(needs), SimpleNamespace(), ""))

    def test_nothing_is_taken_before_the_new_version_is_installed(self):
        held = self.install(record(), entry())
        before = dict(self.store)
        edges.install(held, parse(), SimpleNamespace())
        service._save_urls(held)
        self.assertEqual(self.store, before)
        self.assertEqual(len(held.edges), 1)
        self.assertEqual(self.install(held).edges, {})

    def test_an_edge_stays_while_a_sibling_declares_it(self):
        held = self.previews(entry())
        before, kept = dict(self.store), dict(held.edges)
        held = self.install(held, ref="one")
        self.assertEqual((self.store, list(held.edges)), (before, list(kept)))
        edges.release(held, "two")
        self.assertEqual((held.edges, held.urls, self.store), ({}, {}, {}))

    def test_an_edge_recorded_without_refs_is_held_by_every_preview(self):
        held = self.previews(entry(url=None))
        for dialled in held.edges.values():
            del dialled["refs"]
        self.assertTrue(edges.moved(held, parse(), SimpleNamespace(), "", "one"))
        held = self.install(held, ref="one")
        self.assertEqual([dialled["refs"] for dialled in held.edges.values()], [["two"]])
        self.assertIn("DB_PASSWORD", self.store)
        held = self.install(held, ref="two")
        self.assertEqual((held.edges, self.store), ({}, {}))

    def test_a_password_the_schema_declares_outlives_its_edge(self):
        self.declared = ("DB_PASSWORD",)
        held = self.install(self.install(record(), entry()))
        self.assertEqual((held.edges, set(self.store)), ({}, {"DB_PASSWORD"}))

    def test_a_password_minted_for_a_schema_stays_while_a_sibling_lives(self):
        held = self.previews(generated={"DB_PASSWORD": NOW})
        held = self.install(held, entry(url=None), ref="one")
        held = self.install(held, ref="one")
        self.assertIn("DB_PASSWORD", self.store)
        self.assertIn("DB_PASSWORD", held.generated)

        alone = self.install(record(generated={"DB_PASSWORD": NOW}), entry(url=None))
        alone = self.install(alone)
        self.assertNotIn("DB_PASSWORD", self.store)
        self.assertEqual(alone.generated, {}, "a later schema could never mint it again")

    def test_a_vendor_token_outlives_its_tunnel_edge(self):
        self.store["API_SECRET"] = "issued elsewhere"
        needs = {"service": "api", "as": "api", "auth": "secret", "via": "tunnel",
                 "hostname": "api.example.org"}
        with mock.patch.object(edges, "_tunnelled", return_value="api-staging"):
            held = self.install(self.install(record(), needs))
        self.assertEqual((held.edges, set(self.store)), ({}, {"API_SECRET"}))


class ProvisionTest(unittest.TestCase):
    def test_any_password_is_one_literal(self):
        for password, literal in (
            ("plain-_1", "E'plain-_1'"),
            ("a'b", "E'a''b'"),
            ("a\\'; DROP ROLE x; --", "E'a\\\\''; DROP ROLE x; --'"),
            (":var :'var' `id` \\gexec é", "E':var :''var'' `id` \\\\gexec é'"),
        ):
            with self.subTest(password=password):
                self.assertIn(f"LOGIN PASSWORD {literal};\n", edges._ddl("r", password, ("d",)))

    def test_a_password_that_ends_a_line_is_refused_and_not_quoted(self):
        for password in ("", "a\nb", "a\rb", "a\0b"):
            with self.subTest(password=password), \
                 self.assertRaises(errors.GuardenError) as caught:
                edges._ddl("r", password, ("d",))
            self.assertNotIn("a\n", caught.exception.message)

    def test_an_engine_that_never_answers_is_one_error(self):
        with mock.patch.object(edges.tool, "ANSWER_LIMIT", 1), \
             mock.patch.object(edges.tool, "runuser_as",
                               return_value=["sh", "-c", "sleep 20 & wait"]), \
             self.assertRaises(errors.GuardenError) as caught:
            edges.provision(CONSUMER, record(service=PROVIDER), "db", "secret", (), 5432)
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn(f"{PROVIDER}-db", caught.exception.message)
        self.assertNotIn("\n", caught.exception.message)


class RecordLockTest(unittest.TestCase):
    """What runs while `record-<service>` is held, with the lock itself recorded."""

    def setUp(self):
        self.held: list[str] = []

        @contextlib.contextmanager
        def lock(*names):
            self.held += names
            try:
                yield
            finally:
                del self.held[-len(names):]

        patch = mock.patch.object(service.conf, "lock", side_effect=lock)
        patch.start()
        self.addCleanup(patch.stop)

    def assert_held(self, answer=None):
        def called(*args, **kwargs):
            self.assertIn(f"record-{CONSUMER}", self.held)
            return answer
        return called

    def test_a_template_create_asks_again_under_the_lock(self):
        def load(name):
            return record() if self.held else None

        with mock.patch.object(service.registry, "load", side_effect=load), \
             mock.patch.object(service, "require_template", return_value=Path("/nowhere")), \
             mock.patch.object(service, "_template_nonroot_uid", return_value=None), \
             mock.patch.object(service.users, "ensure", side_effect=AssertionError("created")), \
             self.assertRaises(errors.GuardenError) as caught:
            service.create_service(SimpleNamespace(name=CONSUMER), None, NOW, "postgres")
        self.assertIn("already has a registry entry", caught.exception.message)

    def test_a_purge_and_an_ingest_do_not_share_the_tree(self):
        from guarden import weedr

        resolved = SimpleNamespace(name=CONSUMER, ref=None, track=SimpleNamespace(gated=False))
        held = record(volumes={"data": registry.Volume(name="data", kind="state")})
        with mock.patch.object(weedr.config_mod, "load", return_value=SimpleNamespace(tracks={})), \
             mock.patch.object(weedr.names, "resolve", return_value=resolved), \
             mock.patch.object(weedr.registry, "load", return_value=held), \
             mock.patch.object(weedr.units, "owner_of", return_value=(1, 1)), \
             mock.patch.object(weedr.sys, "stdin") as stdin, \
             mock.patch.object(weedr.volumes, "refuse_planted"), \
             mock.patch.object(weedr.volumes, "replaced", return_value=[]), \
             mock.patch.object(weedr.volumes, "delete_config",
                               side_effect=self.assert_held()) as deleted, \
             mock.patch.object(weedr.servicetree, "remove", side_effect=self.assert_held()), \
             mock.patch("builtins.input", return_value=CONSUMER), \
             contextlib.redirect_stdout(io.StringIO()):
            stdin.isatty.return_value = True
            weedr._purge(SimpleNamespace(name=CONSUMER))
        deleted.assert_called_once()

    def test_a_start_makes_a_volume_under_the_lock(self):
        from guarden import weedr

        resolved = SimpleNamespace(name=CONSUMER, ref=None, escaped_ref=None,
                                   track=SimpleNamespace(gated=False))
        verdict = gate.Verdict(state=gate.NOT_REQUIRED, reason=None)
        passed = errors.GuardenError("made")

        def ensure(*args):
            self.assertIn(f"record-{CONSUMER}", self.held)
            raise passed

        with mock.patch.object(weedr.config_mod, "load", return_value=SimpleNamespace(tracks={})), \
             mock.patch.object(weedr.names, "resolve", return_value=resolved), \
             mock.patch.object(weedr.registry, "load", return_value=record()), \
             mock.patch.object(weedr, "_start_verdict", return_value=verdict), \
             mock.patch.object(weedr, "_refuse_slot_start"), \
             mock.patch.object(gate, "write"), \
             mock.patch.object(service, "units_of", return_value=["web.container"]), \
             mock.patch.object(service, "refuse_legacy_volumes"), \
             mock.patch.object(service, "ensure_volumes", side_effect=ensure), \
             self.assertRaises(errors.GuardenError) as caught:
            weedr._start(SimpleNamespace(name=CONSUMER))
        self.assertIs(caught.exception, passed)

    def test_a_start_makes_no_volume_for_a_preview_removed_meanwhile(self):
        from guarden import weedr

        resolved = SimpleNamespace(name=CONSUMER, ref="one", escaped_ref="one",
                                   track=SimpleNamespace(gated=False, kind="instance"))
        verdict = gate.Verdict(state=gate.NOT_REQUIRED, reason=None)
        with mock.patch.object(weedr.config_mod, "load", return_value=SimpleNamespace(tracks={})), \
             mock.patch.object(weedr.names, "resolve", return_value=resolved), \
             mock.patch.object(weedr.registry, "load", return_value=record()), \
             mock.patch.object(weedr, "_start_verdict", return_value=verdict), \
             mock.patch.object(gate, "write"), \
             mock.patch.object(service, "units_of", return_value=["web.container"]), \
             mock.patch.object(service, "refuse_legacy_volumes"), \
             mock.patch.object(service, "ensure_volumes",
                               side_effect=AssertionError("made")), \
             self.assertRaises(errors.GuardenError) as caught:
            weedr._start(SimpleNamespace(name=CONSUMER))
        self.assertIn("has no instance 'one'", caught.exception.message)

    def test_an_immutable_flag_and_its_record_are_one_hold(self):
        held = record()
        snapshot = lineage.ids.SnapshotId(CONSUMER, "data", 3)
        with mock.patch.object(lineage, "_for", side_effect=self.assert_held(held)), \
             mock.patch.object(lineage, "_the_subvolume", side_effect=self.assert_held()), \
             mock.patch.object(lineage, "_escalate", side_effect=self.assert_held()), \
             mock.patch.object(lineage, "_withdraw", side_effect=self.assert_held()), \
             mock.patch.object(lineage, "_save", side_effect=self.assert_held()):
            lineage.immutable(snapshot, "why")
            self.assertEqual(held.immutable, {"data": "why"})
            lineage.mutable(snapshot)
            self.assertEqual(held.immutable, {})


class InstalledEnvironmentTest(unittest.TestCase):
    def test_only_a_regular_file_is_read(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(service.paths, "SERVICES", Path(directory)), \
             mock.patch.object(service, "units_dir", return_value=Path(directory)):
            path = Path(directory) / render.ENV_FILE
            self.assertEqual(service._installed_environment(CONSUMER), "")
            path.write_text("DB_PORT=1\n")
            self.assertEqual(service._installed_environment(CONSUMER), "DB_PORT=1\n")
            path.rename(path.with_name("elsewhere"))
            path.symlink_to("elsewhere")
            self.assertEqual(service._installed_environment(CONSUMER), "")
            path.unlink()
            os.mkfifo(path)
            # A writer keeps a blocking open from hanging the run this fails in.
            writer = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            os.write(writer, b"DB_PORT=1\n")
            signal.alarm(5)
            try:
                self.assertEqual(service._installed_environment(CONSUMER), "")
            finally:
                signal.alarm(0)
                os.close(writer)

    def test_a_link_above_the_file_is_neither_read_nor_written_through(self):
        for late in (False, True):
            with self.subTest(late=late), tempfile.TemporaryDirectory() as directory:
                services, outside = Path(directory) / "services", Path(directory) / "outside"
                unit_dir = services / CONSUMER / "systemd"
                unit_dir.mkdir(parents=True)
                outside.mkdir()
                for place in (unit_dir, outside):
                    (place / render.ENV_FILE).write_text("DB_PORT=1\n")

                def plant(place=unit_dir, target=outside):
                    place.rename(place.with_name("kept"))
                    place.symlink_to(target)

                def ports(held, late=late, plant=plant):
                    if late:
                        read = service._installed_environment

                        def reads(name):
                            text = read(name)
                            plant()
                            return text
                        self.enterContext(
                            mock.patch.object(service, "_installed_environment", reads))
                    else:
                        plant()
                    return {"DB_PORT": "2"}

                with mock.patch.object(service.paths, "SERVICES", services), \
                     mock.patch.object(service, "units_dir", return_value=unit_dir), \
                     mock.patch.object(service.units, "owner_of",
                                       return_value=(os.getuid(), os.getgid())), \
                     mock.patch.object(edges, "recorded_ports", side_effect=ports), \
                     contextlib.suppress(errors.GuardenError):
                    service._follow_ports(CONSUMER, record())
                self.assertEqual((outside / render.ENV_FILE).read_text(), "DB_PORT=1\n")


class DropTest(unittest.TestCase):
    def drop(self, code: int) -> str:
        credentials = edges.credentials
        with tempfile.TemporaryDirectory() as home, \
             mock.patch.object(credentials.conf, "lock"), \
             mock.patch.object(credentials.paths, "cred_blob", return_value=Path(home) / "x"), \
             mock.patch.object(credentials.paths, "service_home", return_value=Path(home)), \
             mock.patch.object(credentials.tool, "call") as call, \
             contextlib.redirect_stderr(io.StringIO()) as said:
            call.return_value = SimpleNamespace(ok=code == 0, stderr="store is\nlocked", stdout="")
            credentials.drop(CONSUMER, "DB_URL")
        self.assertIn("--ignore", call.call_args.args[0])
        return said.getvalue()

    def test_a_secret_that_stays_behind_is_one_warning_line(self):
        self.assertEqual(self.drop(0), "")
        said = self.drop(125)
        self.assertTrue(said.startswith("warning: "), said)
        self.assertEqual(said.count("\n"), 1)
        self.assertIn("DB_URL", said)


class StoreTest(unittest.TestCase):
    def test_a_podman_that_never_answers_is_one_error(self):
        credentials = edges.credentials
        for name, verb in (("drop", credentials.drop), ("store", credentials.store)):
            with self.subTest(verb=name), tempfile.TemporaryDirectory() as home, \
                 mock.patch.object(credentials.tool, "ANSWER_LIMIT", 1), \
                 mock.patch.object(credentials.conf, "lock"), \
                 mock.patch.object(credentials, "value", return_value="v"), \
                 mock.patch.object(credentials.paths, "cred_blob", return_value=Path(home) / "x"), \
                 mock.patch.object(credentials.paths, "service_home", return_value=Path(home)), \
                 mock.patch.object(credentials.tool, "runuser_as",
                                   return_value=["sh", "-c", "sleep 20 & wait"]), \
                 self.assertRaises(errors.GuardenError) as caught:
                verb(CONSUMER, "DB_URL")
            self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
            self.assertIn(CONSUMER, caught.exception.message)
            self.assertNotIn("\n", caught.exception.message)


    def test_one_service_does_not_keep_the_others_from_their_credentials(self):
        credentials = edges.credentials
        with tempfile.TemporaryDirectory() as directory:
            homes = {name: Path(directory) / name for name in ("gone", "hung", "well")}
            for home in homes.values():
                home.mkdir()

            def store(name, key):
                if name == "gone":
                    homes[name].rmdir()
                    raise FileNotFoundError(homes[name])
                if name == "hung":
                    raise errors.GuardenError("podman of hung did not answer")
                return True

            with mock.patch.object(credentials, "_blobs", return_value=[
                     ("gone", "A"), ("hung", "A"), ("hung", "B"), ("well", "A")]), \
                 mock.patch.object(credentials.conf, "lock"), \
                 mock.patch.object(credentials.paths, "service_home", side_effect=homes.get), \
                 mock.patch.object(credentials, "store", side_effect=store) as stored, \
                 self.assertRaises(errors.GuardenError) as caught:
                credentials.materialise()
        self.assertEqual([call.args for call in stored.call_args_list],
                         [("gone", "A"), ("hung", "A"), ("well", "A")])
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertEqual(caught.exception.message,
                         "hung A: podman of hung did not answer")

    def test_a_drop_looks_for_the_home_once(self):
        credentials = edges.credentials
        with tempfile.TemporaryDirectory() as home, \
             mock.patch.object(credentials.conf, "lock"), \
             mock.patch.object(credentials.paths, "cred_blob", return_value=Path(home) / "x"), \
             mock.patch.object(credentials.paths, "service_home",
                               return_value=Path(home)) as asked, \
             mock.patch.object(credentials.tool, "runuser_as", return_value=["true"]):
            credentials.drop(CONSUMER, "DB_URL")
        asked.assert_called_once()


class LinkTest(unittest.TestCase):
    def test_a_link_is_refused_and_its_target_is_not_quoted(self):
        for where in ("quadlet/web.container", "quadlet", ".env.schema", "../compose.yaml"):
            with self.subTest(where=where), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "tree"
                (root / ".guarden" / "quadlet").mkdir(parents=True)
                target = Path(directory) / "target"
                target.mkdir()
                (target / "web.container").write_text("root-only-content\n")
                path = Path(os.path.normpath(root / ".guarden" / where))
                if path.is_dir():
                    path.rmdir()
                path.symlink_to(target if where == "quadlet" else target / "web.container")
                document = parse(entry(), schema=".guarden/.env.schema")
                with self.assertRaises(errors.GuardenError) as caught:
                    service._check_url_names(document, [root], [document], "staging")
                self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
                self.assertIn(str(path), caught.exception.message)
                self.assertNotIn("root-only-content", caught.exception.message)


DEPLOY = textwrap.dedent("""
    import contextlib, os, sys, time
    from pathlib import Path
    from types import SimpleNamespace as N
    from unittest import mock
    from guarden import conf, credentials, edges, names, paths, registry, service, users

    ref, tree = sys.argv[1], Path(sys.argv[2])
    track = N(name="preview", kind="instance", gated=True, cap=9, fork_from=None)
    config = N(domain="", tracks={"preview": track}, publication_range=(20000, 20100))
    resolved = names.Resolved(name="app-preview", track=track, ref=ref, escaped_ref=ref,
                              defaulted=False)
    real = edges.check

    def slow(*args):
        time.sleep(1)
        return real(*args)

    quiet = {
        users: {"ensure": N(uid=990), "tree_owner": (0, 0), "group_id": 0,
                "reconcile_groups": []},
        credentials: {"store": True, "planted": True, "value": "secret", "plant": None},
        edges: {"provision": [], "_serving": "db", "_installable": ("pg", None, "db", 20001),
                "resolve_name": "pg"},
        service: {"_make_tree": None, "_copy_source": None, "_resolve_home_manifests": None,
                  "_allocate": None, "_ensure_admin_units": None, "check_hosts": {},
                  "_destinations": {}},
        service.overrides_mod: {"load": service.overrides_mod.Overrides(),
                                "seeded": service.overrides_mod.Overrides(), "save": None},
        service.volumes: {"retention_from": None},
        service.units: {"install": []},
        conf: {"set_owner": None},
    }
    with contextlib.ExitStack() as stack:
        for module, answers in quiet.items():
            for name, answer in answers.items():
                stack.enter_context(mock.patch.object(module, name, return_value=answer))
        stack.enter_context(mock.patch.object(edges, "check", side_effect=slow))
        service.create(resolved, service.Source(kind="tree", tree=tree), config, "%s")
""") % NOW


class ConcurrentPreviewsTest(unittest.TestCase):
    def test_two_deploys_of_one_service_both_stay_registered(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "tree"
            (root / ".guarden" / "quadlet").mkdir(parents=True)
            (root / ".guarden" / "service.yml").write_text(
                "project: app\nneeds:\n  - {service: pg, as: db, port: 5432, auth: database,"
                " url: [DATABASE_URL]}\n")
            prefix = Path(directory) / "host"
            (prefix / "var/lib/guarden/registry").mkdir(parents=True)
            environment = {**os.environ, "GUARDEN_PREFIX": str(prefix),
                           "PYTHONPATH": os.pathsep.join(sys.path)}
            running = [
                subprocess.Popen([sys.executable, "-c", DEPLOY, ref, str(root)],
                                 env=environment, stderr=subprocess.PIPE, text=True)
                for ref in ("one", "two")
            ]
            for process in running:
                _, said = process.communicate(timeout=60)
                self.assertEqual(process.returncode, 0, said)
            document = tomllib.loads(
                (prefix / "var/lib/guarden/registry/app-preview.toml").read_text())
        self.assertEqual(sorted(document["instances"]), ["one", "two"])
        self.assertEqual(document["urls"]["DB_URL"]["refs"], ["one", "two"])


class RegistryTest(unittest.TestCase):
    def test_an_empty_claim_is_read_like_an_empty_edge(self):
        document = {**record().to_document(), "edges": {"a:1:x": None}, "urls": {"X_URL": None}}
        read = registry.Registry.from_document(document)
        self.assertEqual((read.edges, read.urls), ({"a:1:x": {}}, {"X_URL": {}}))


class TailTest(unittest.TestCase):
    def test_both_remedies_are_named(self):
        from guarden import weedr

        verdict = gate.Verdict(state=gate.BLOCKED, reason="", unsatisfied=("API_KEY",),
                               uncomposed=("DB_URL",))
        tail = weedr._plant_tail(CONSUMER, verdict)
        self.assertIn(f"`weedr secret set {CONSUMER} API_KEY`", tail)
        self.assertIn(f"`weedr service start {CONSUMER}` composes DB_URL", tail)


class GateTest(unittest.TestCase):
    def evaluate(self, stored: dict, gated: bool = True,
                 asked=("DB_PASSWORD", "DB_URL")) -> gate.Verdict:
        with mock.patch.object(gate, "unit_requests", return_value=list(asked)), \
             mock.patch.object(gate.credentials, "value",
                               side_effect=lambda service, key: stored.get(key)):
            return gate.evaluate(CONSUMER, secretschema.Schema(path=Path("/none")), gated, NOW,
                                 {"DB_URL": "DB_PASSWORD"})

    def test_a_missing_password_is_the_only_thing_to_plant(self):
        verdict = self.evaluate({})
        self.assertEqual(verdict.reason, "missing required key: DB_PASSWORD")
        self.assertEqual(verdict.unsatisfied, ("DB_PASSWORD",))
        self.assertEqual(verdict.uncomposed, ())

    def test_a_missing_source_blocks_whether_or_not_a_unit_asks_for_it(self):
        for asked in (["DB_URL"], ["DB_URL", "DB_PASSWORD"]):
            with self.subTest(asked=asked):
                verdict = self.evaluate({}, asked=asked)
                self.assertEqual(verdict.state, gate.BLOCKED)
                self.assertEqual(verdict.unsatisfied, ("DB_PASSWORD",))
                self.assertEqual(verdict.reason, "missing required key: DB_PASSWORD")

    def test_a_missing_url_names_its_source_and_is_never_asked_for(self):
        for gated in (True, False):
            with self.subTest(gated=gated):
                verdict = self.evaluate({"DB_PASSWORD": "x"}, gated)
                self.assertEqual(verdict.unsatisfied, ())
                self.assertEqual(verdict.uncomposed, ("DB_URL",))
        self.assertIn("composes from DB_PASSWORD", self.evaluate({"DB_PASSWORD": "x"}).reason)

    def test_both_present_is_ready(self):
        self.assertEqual(self.evaluate({"DB_PASSWORD": "x", "DB_URL": "y"}).state, gate.READY)


if __name__ == "__main__":
    unittest.main()
