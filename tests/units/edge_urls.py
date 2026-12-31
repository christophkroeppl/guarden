"""`url:` on a database edge: who holds a name, a claim and a credential, and when."""

from __future__ import annotations

import contextlib
import io
import os
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from temphost import ME, NOW, TempHost, answer, instance, record

from guarden import (
    credentials,
    edges,
    errors,
    gate,
    imageusers,
    lineage,
    manifest,
    names,
    paths,
    registry,
    render,
    service,
    sourcetree,
    startgate,
    units,
    users,
    volumes,
    weedr,
)

SLOT = "app-staging"
PREVIEW = "app-preview"
MOVED = "moved-staging"


def needs(url: str = "DATABASE_URL", prefix: str = "db", provider: str = "pg-staging",
          databases: str = "", auth: str = "database") -> str:
    return (f"  - {{service: {provider}, as: {prefix}, port: 5432, auth: {auth}"
            + (f", url: [{url}]" if url else "")
            + (f", databases: [{databases}]" if databases else "") + "}\n")


def text(*edges_: str, **top: str) -> str:
    head = "".join(f"{key}: {value}\n" for key, value in top.items())
    return "project: app\n" + head + ("needs:\n" + "".join(edges_) if edges_ else "")


class UrlHost(TempHost):
    def setUp(self) -> None:
        super().setUp()
        self.settings = self.config()
        self.secrets: set[tuple[str, str]] = set()
        for name, port in (("pg-staging", 20001), (MOVED, 20009)):
            registry.save(record(name, provides=["db", "db2"], publication={"db": port}), ME)
            self.put(paths.service_home(name) / manifest.MANIFEST_REL,
                     "project: pg\nports:\n  - {container: db, port: 5432}\n")

    def answers(self, argv, stdin):
        if argv[:2] == ["systemd-creds", "encrypt"]:
            name = argv[2].removeprefix("--name=").removesuffix(".cred")
            if name.endswith("_URL"):
                self.assertTrue([one for one in registry.names()
                                 if name in registry.load(one).urls],
                                "planted before its claim was saved")
                self.assertTrue(self.locked("creds"))
            return answer(stdin)
        if argv[:2] == ["systemd-creds", "decrypt"]:
            return answer(Path(argv[2]).read_text())
        if argv[2:5] == ["podman", "secret", "create"]:
            self.secrets.add((argv[1], argv[-2]))
        if argv[2:5] == ["podman", "secret", "rm"]:
            if "--ignore" in argv:
                held = registry.load(argv[1])
                self.assertIn(argv[-1],
                              {*held.urls, *edges._edge_credentials(held.edges.values())},
                              "the claim was saved away before the credential")
            self.secrets.discard((argv[1], argv[-1]))
        return answer()

    def value(self, consumer: str, key: str) -> str | None:
        return credentials.value(consumer, key)

    def ingest(self, name: str, *wanted: str, ref: str = "", fails: bool = False) -> None:
        """The edge half of an ingest, in the order `service.create` runs it. One that
        fails does so while it installs the units."""
        held = registry.load(name) or record(name)
        if ref:
            held.instances[ref] = instance(ref)
        document = self.manifest(text(*wanted))
        paths.service_home(name).mkdir(parents=True, exist_ok=True)
        edges.check_claims(held, document, self.settings, ref)
        self.warnings = edges.install(held, document, self.settings, ref)
        service._save_urls(held)
        if not fails:
            service._finish(SimpleNamespace(name=name, escaped_ref=ref or None), document,
                              self.settings, None)

    def moved(self, name: str, *wanted: str, installed: str | None = None,
              ref: str = "") -> bool:
        held = registry.load(name)
        if installed is None:
            installed = "\n".join(
                f"{edge['as'].upper()}_HOST={edges.provider_of(key)}\n"
                f"{edge['as'].upper()}_PORT={edge['publications'][0]}"
                for key, edge in held.edges.items())
        return edges.moved(held, self.manifest(text(*wanted)), self.settings, installed, ref)

    def access(self, name: str) -> tuple[list[str], list[str]]:
        return sorted(registry.load(name).edges), sorted(credentials.keys(name))

    def publish(self, port: int, provider: str = "pg-staging") -> None:
        held = registry.load(provider)
        held.publication["db"] = port
        registry.save(held, ME)

    def set_secret(self, key: str, typed) -> None:
        prompt = {"side_effect": typed} if callable(typed) else {"return_value": typed}
        with mock.patch.object(credentials, "prompt", **prompt), \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()):
            weedr._secret_set(SimpleNamespace(name=SLOT, key=key))


class NameTest(UrlHost):
    def test_a_name_something_else_holds_is_refused(self) -> None:
        secret = needs("", "api", auth="secret")
        rows = [
            ("a container's own variable", [needs()], {"web": {"DATABASE_URL"}}, set(), "'web'"),
            ("a schema key under the credential", [needs()], {}, {"DB_URL"}, "DB_URL"),
            ("one database", [needs("DB_SHOP_DATABASE", databases="shop")], {}, set(),
             "generates it"),
            ("another edge's secret", [needs("API_SECRET"), secret], {}, set(), "as: api"),
            ("another edge's url", [needs(), needs(prefix="db2")], {}, set(), "as: db`"),
            ("one credential for two edges",
             [needs(databases="x"), needs("OTHER", prefix="db_x")], {}, set(), "DB_X_URL"),
        ]
        rows += [(name, [needs(name)], {}, set(), "generates it")
                 for name in ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_DATABASE")]
        for protects, wanted, environment, schema, word in rows:
            with self.subTest(protects=protects), self.refused(errors.REJECTED_INPUT, word):
                edges.check_urls(self.manifest(text(*wanted)), schema, environment)
        edges.check_urls(self.manifest(text(needs("DB_URL"))), {"TOKEN"}, {"web": {"LANG"}})

    def test_a_name_the_unit_source_sets_is_refused(self) -> None:
        self.put(self.root / "a/.guarden/quadlet/web.container",
                 "[Container]\nImage=x\nEnvironment=DATABASE_URL\n")
        document = self.manifest(text(needs()))
        with self.refused(errors.REJECTED_INPUT, "'web'"):
            service._check_url_names(document, self.root / "a", "staging")
        for form in ("{DATABASE_URL: x}", "[DATABASE_URL=x]", "[DATABASE_URL]"):
            root = self.put(self.root / str(len(form)) / "compose.yaml",
                            f"services:\n  api:\n    image: x\n    environment: {form}\n").parent
            with self.subTest(form=form), self.refused(errors.REJECTED_INPUT, "'api'"):
                service._check_url_names(document, root, "staging")

    def test_a_link_in_the_unit_source_is_refused_and_not_quoted(self) -> None:
        canary = self.put(self.root / "target/web.container", "root-only-canary\n")
        for where in (".guarden/quadlet", ".guarden/.env.schema", "compose.yaml"):
            with self.subTest(where=where):
                root = self.root / where.replace("/", "-")
                (root / ".guarden").mkdir(parents=True)
                planted = root / where
                planted.symlink_to(canary.parent if where.endswith("quadlet") else canary)
                document = self.manifest(text(needs(), schema=".guarden/.env.schema"))
                with self.refused(errors.REJECTED_INPUT, planted) as caught:
                    service._check_url_names(document, root, "staging")
                self.assertNotIn("canary", caught.message)

    def test_a_databases_list_fits_its_edge(self) -> None:
        for protects, edge, word in (
            ("no database without a database edge", needs("", databases="shop", auth="none"),
             "auth: none"),
            ("one database twice", needs("", databases="shop, shop"), "shop"),
        ):
            with self.subTest(protects=protects), self.refused(errors.REJECTED_INPUT, word):
                self.manifest(text(edge))


class ClaimTest(UrlHost):
    def test_an_ingest_plants_what_it_claims_and_takes_back_what_it_drops(self) -> None:
        self.ingest(SLOT, needs())
        password = self.value(SLOT, "DB_PASSWORD")
        self.assertEqual(self.value(SLOT, "DB_URL"),
                         f"postgres://{SLOT}:{password}@pg-staging:20001/{SLOT}")
        self.assertNotIn(password, paths.registry(SLOT).read_text())
        self.assertIn("pg-staging-db of pg-staging is not running", self.warnings[0])
        self.assertEqual(self.secrets, {(SLOT, "DB_URL")})
        for wanted in ([needs("")], []):
            with self.subTest(wanted=wanted):
                self.ingest(SLOT, needs())
                self.ingest(SLOT, *wanted)
                self.assertEqual(registry.load(SLOT).urls, {})
                self.assertIsNone(self.value(SLOT, "DB_URL"))
                self.assertEqual(self.secrets, set())

    def test_a_claim_a_killed_run_left_is_released_by_the_next_ingest(self) -> None:
        self.ingest(SLOT, needs())
        self.assertTrue(self.moved(SLOT, needs("")))
        self.ingest(SLOT, needs(""))
        self.assertFalse(self.moved(SLOT, needs("")))

    def test_previews_share_one_credential_and_so_one_provider(self) -> None:
        self.ingest(PREVIEW, needs(), ref="one")
        with self.refused(errors.REJECTED_INPUT, "DB_URL", "pg-staging:5432",
                          f"{MOVED}:5432", "'one'", "another `as:`"):
            self.ingest(PREVIEW, needs(provider=MOVED), ref="two")
        self.ingest(PREVIEW, needs("OTHER", "db2", MOVED), ref="two")
        self.ingest(PREVIEW, needs(provider=MOVED), ref="one")
        self.assertIn(f"@{MOVED}:20009/", self.value(PREVIEW, "DB_URL"))

    def test_the_last_claim_takes_the_credential_along(self) -> None:
        for ref in ("one", "two"):
            self.ingest(PREVIEW, needs(), ref=ref)
        held = registry.load(PREVIEW)
        edges.release(held, "one")
        self.assertIsNotNone(self.value(PREVIEW, "DB_URL"))
        edges.release(held, "two")
        self.assertEqual(held.urls, {})
        self.assertIsNone(self.value(PREVIEW, "DB_URL"))

    def test_a_check_would_deploy_what_an_ingest_would_change(self) -> None:
        self.ingest(SLOT, needs())
        tree = self.root / "tree"
        self.put(tree / ".guarden/service.yml", text(needs()))
        self.put(tree / ".guarden/quadlet/web.container", "[Container]\nImage=x\n")
        self.put(units.unit_dir(SLOT) / render.ENV_FILE, "DB_HOST=pg-staging\nDB_PORT=20001\n")
        minted = self.value(SLOT, "DB_PASSWORD")
        slot = names.resolve(SLOT, list(self.settings.tracks), allow_default=False)
        before = paths.registry(SLOT).read_text()
        self.replace(service, "_converged", lambda *_args: True)
        self.replace(service.units, "render_units", lambda *_args: self.root / "rendered")

        def check() -> int:
            outcome = service.create(
                slot, service.Source(kind="tree", tree=tree), self.settings, NOW, check=True)
            with contextlib.redirect_stdout(io.StringIO()) as said:
                code = weedr._checked(outcome)
            self.assertEqual(said.getvalue(), f"{SLOT} would deploy\n" if code else "converged\n")
            self.assertEqual(paths.registry(SLOT).read_text(), before)
            return code

        self.assertEqual(check(), 0)
        for protects, change, undo in (
            ("the provider's port moved", lambda: self.publish(20002),
             lambda: self.publish(20001)),
            ("a password blob was put back",
             lambda: self.put(paths.cred_blob(SLOT, "DB_PASSWORD"), "restored"),
             lambda: self.put(paths.cred_blob(SLOT, "DB_PASSWORD"), minted)),
            ("the URL is gone", lambda: paths.cred_blob(SLOT, "DB_URL").unlink(),
             lambda: edges.compose_urls(registry.load(SLOT))),
        ):
            with self.subTest(protects=protects):
                change()
                self.assertEqual(check(), 1)
                undo()
                self.assertEqual(check(), 0)


class WithdrawTest(UrlHost):
    def test_an_ingest_leaves_only_the_edges_its_manifest_declares(self) -> None:
        plain = needs("")
        for change, wanted, left in (
            ("gone", [], ([], [])),
            ("provider", [needs("", provider=MOVED)], ([f"{MOVED}:5432:db"], ["DB_PASSWORD"])),
            ("prefix", [needs("", "db2")], (["pg-staging:5432:db2"], ["DB2_PASSWORD"])),
        ):
            with self.subTest(change=change):
                self.ingest(SLOT, plain)
                self.assertFalse(self.moved(SLOT, plain))
                self.assertTrue(self.moved(SLOT, *wanted))
                self.ingest(SLOT, *wanted)
                self.assertEqual(self.access(SLOT), left)
                self.assertFalse(self.moved(SLOT, *wanted))
                self.ingest(SLOT)

    def test_an_ingest_that_fails_takes_nothing(self) -> None:
        self.ingest(SLOT, needs())
        before = self.access(SLOT)
        self.ingest(SLOT, fails=True)
        self.assertEqual(self.access(SLOT), before)
        self.assertTrue(self.moved(SLOT))
        self.ingest(SLOT)
        self.assertEqual(self.access(SLOT), ([], []))

    def test_what_a_sibling_declares_stays(self) -> None:
        for recorded in ("with refs", "by an older guarden"):
            with self.subTest(recorded=recorded):
                for ref in ("one", "two"):
                    self.ingest(PREVIEW, needs(""), ref=ref)
                if recorded != "with refs":
                    held = registry.load(PREVIEW)
                    for edge in held.edges.values():
                        del edge["refs"]
                    registry.save(held, ME)
                before = self.access(PREVIEW)
                self.assertTrue(self.moved(PREVIEW, ref="one"))
                self.ingest(PREVIEW, ref="one")
                self.assertEqual(self.access(PREVIEW), before)
                self.assertFalse(self.moved(PREVIEW, ref="one"))
                self.ingest(PREVIEW, ref="two")
                self.assertEqual(self.access(PREVIEW), ([], []))

    def test_a_password_the_schema_declares_stays(self) -> None:
        self.put(paths.service_home(SLOT) / manifest.MANIFEST_REL,
                 text(schema=".guarden/.env.schema"))
        self.put(paths.service_home(SLOT) / ".guarden/.env.schema", "# ---\nDB_PASSWORD=\n")
        self.ingest(SLOT, needs())
        self.ingest(SLOT)
        self.assertEqual(self.access(SLOT), ([], ["DB_PASSWORD"]))

    def test_a_password_minted_for_a_schema_stays_while_a_sibling_lives(self) -> None:
        for name, refs, kept in ((PREVIEW, ("one", "two"), True), (SLOT, ("",), False)):
            with self.subTest(name=name):
                for ref in refs:
                    self.ingest(name, needs(""), ref=ref)
                held = registry.load(name)
                held.generated["DB_PASSWORD"] = NOW
                registry.save(held, ME)
                for ref in refs:
                    self.ingest(name, ref=ref)
                self.assertEqual(self.access(name), ([], ["DB_PASSWORD"] if kept else []))
                self.assertEqual("DB_PASSWORD" in registry.load(name).generated, kept)

    def test_a_vendors_token_stays(self) -> None:
        tunnel = ("  - {service: api, as: api, auth: secret, via: tunnel, "
                  "hostname: api.example.org}\n")
        self.ingest(SLOT, tunnel)
        self.put(paths.cred_blob(SLOT, "API_SECRET"), "issued elsewhere")
        self.ingest(SLOT)
        self.assertEqual(self.access(SLOT), ([], ["API_SECRET"]))


class PasswordTest(UrlHost):
    def test_a_rotation_plants_and_composes_before_it_asks_for_the_store(self) -> None:
        self.ingest(SLOT, needs())
        asked = []

        def ask(*_args) -> None:
            asked.append((self.locked("creds"), self.value(SLOT, "DB_URL")))

        with mock.patch.object(credentials, "ask_materialiser", ask):
            self.set_secret("DB_PASSWORD", "it's/new")
        ((locked, url),) = asked
        self.assertFalse(locked)
        self.assertIn(":it%27s%2Fnew@", url)

    def test_a_password_no_statement_can_carry_is_not_planted(self) -> None:
        self.ingest(SLOT, needs())
        before = self.value(SLOT, "DB_PASSWORD"), self.value(SLOT, "DB_URL")
        for typed in ("a\0b", "a\rb", "a\nb"):
            with self.subTest(typed=typed), self.refused(errors.REJECTED_INPUT, "DB_PASSWORD"):
                self.set_secret("DB_PASSWORD", typed)
            self.assertEqual(
                (self.value(SLOT, "DB_PASSWORD"), self.value(SLOT, "DB_URL")), before)

    def test_a_url_claimed_while_the_prompt_was_open_is_not_overwritten(self) -> None:
        registry.save(record(SLOT), ME)

        def deploy_meanwhile(_label: str) -> str:
            self.ingest(SLOT, needs())
            return "typed"

        with self.refused(errors.REJECTED_INPUT, "set DB_PASSWORD instead"):
            self.set_secret("DB_URL", deploy_meanwhile)
        self.assertTrue(self.value(SLOT, "DB_URL").startswith("postgres://"))

    def test_any_password_is_one_literal_of_the_statement(self) -> None:
        for password, literal in (
            ("a'b", "E'a''b'"),
            ("a\\'; DROP ROLE x; --", "E'a\\\\''; DROP ROLE x; --'"),
            (":var :'var' \\gexec", "E':var :''var'' \\\\gexec'"),
        ):
            with self.subTest(password=password):
                self.assertIn(f"LOGIN PASSWORD {literal};\n", edges._ddl("r", password, ("d",)))
        for password in ("", "a\nb", "a\rb", "a\0b"):
            with self.subTest(password=password), self.assertRaises(errors.GuardenError):
                edges._ddl("r", password, ("d",))

    def test_one_service_does_not_keep_the_others_from_their_credentials(self) -> None:
        for name in ("gone", "hung", "well"):
            self.put(paths.cred_blob(name, "A"), "value")
        for name in ("hung", "well"):
            paths.service_home(name).mkdir(parents=True)
        self.put(paths.cred_blob("hung", "B"), "value")
        real = self.answers

        def hang(argv, stdin):
            if argv[:2] == ["as", "hung"]:
                raise errors.GuardenError("podman of hung did not answer")
            return real(argv, stdin)

        with mock.patch.object(self, "answers", hang), \
             self.refused(errors.HOST_NOT_AS_ASSUMED, "hung A"):
            credentials.materialise()
        self.assertEqual(self.secrets, {("well", "A")})
        self.assertEqual(len([one for one in self.commands if one[:2] == ["as", "hung"]]), 1)

    def test_a_podman_secret_that_stays_behind_is_said(self) -> None:
        self.ingest(SLOT, needs())
        with mock.patch.object(self, "answers", return_value=answer("", 125, "store is\nlocked")), \
             contextlib.redirect_stderr(io.StringIO()) as said:
            credentials.drop(SLOT, "DB_URL")
        self.assertRegex(said.getvalue(), r"\Awarning: [^\n]*DB_URL[^\n]*\n\Z")


class StartTest(UrlHost):
    def setUp(self) -> None:
        super().setUp()
        self.ingest(SLOT, needs())
        self.environment = units.unit_dir(SLOT) / render.ENV_FILE
        self.put(self.environment, "A=1\nDB_HOST=pg-staging\nDB_PORT=20001\nOTHER_DB_PORT=20001\n")

    def converge(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            service.converge_edges(SLOT)

    def test_a_start_follows_the_port_and_changes_no_other_line(self) -> None:
        before = self.environment.read_text()
        self.publish(20002)
        self.converge()
        self.assertEqual(self.environment.read_text(),
                         before.replace("\nDB_PORT=20001", "\nDB_PORT=20002"))
        self.assertIn(":20002/", self.value(SLOT, "DB_URL"))

    def test_an_edge_without_a_url_follows_the_port_too(self) -> None:
        self.ingest(SLOT, needs(""))
        self.publish(20002)
        self.converge()
        self.assertIn("\nDB_PORT=20002\nOTHER_DB_PORT=20001\n", self.environment.read_text())
        (edge,) = registry.load(SLOT).edges.values()
        self.assertEqual(edge["publications"], [20002])

    def test_the_firewall_follows_although_the_role_cannot_be_made(self) -> None:
        self.publish(20002)
        said = io.StringIO()
        with mock.patch.object(service.firewall_mod, "sync",
                               side_effect=errors.GuardenError("ferm")) as sync, \
             contextlib.redirect_stderr(said), \
             mock.patch.object(edges, "provision_pending",
                               side_effect=errors.GuardenError("psql")), \
             self.assertRaises(errors.GuardenError):
            service.converge_edges(SLOT)
        sync.assert_called_once()
        self.assertIn("the firewall does not follow the moved port yet: ferm", said.getvalue())

    def test_an_edge_that_moved_is_not_converged(self) -> None:
        for wanted in (needs(""), needs()):
            with self.subTest(wanted=wanted):
                self.publish(20001)
                self.ingest(SLOT, wanted)
                installed = "DB_HOST=pg-staging\nDB_PORT=20001"
                self.assertFalse(self.moved(SLOT, wanted, installed=installed))
                self.publish(20002)
                self.assertTrue(self.moved(SLOT, wanted, installed=installed))

    def test_the_port_is_that_of_the_provider_the_installed_version_dials(self) -> None:
        self.ingest(SLOT, needs(""))
        for ref, fails in (("feature", False), ("", True)):
            with self.subTest(ref=ref):
                self.ingest(SLOT, needs("", provider=MOVED), ref=ref, fails=fails)
                self.assertEqual(len(registry.load(SLOT).edges), 2)
                self.converge()
                self.assertIn("\nDB_HOST=pg-staging\nDB_PORT=20001\n",
                              self.environment.read_text())

    def test_two_ports_of_one_provider_leave_the_installed_line(self) -> None:
        held = registry.load(SLOT)
        (edge,) = held.edges.values()
        held.edges[edges.edge_key("pg-staging", 5433, "db")] = {
            **edge, "port": 5433, "publications": [20077]}
        self.assertEqual(edges.recorded_ports(held, {"DB_HOST": "pg-staging"}), {})

    def test_a_provider_that_cannot_be_read_does_not_keep_its_consumer_down(self) -> None:
        before = self.environment.read_text()
        for broken in (paths.service_home("pg-staging") / manifest.MANIFEST_REL,
                       paths.registry("pg-staging")):
            with self.subTest(broken=broken.name):
                self.put(broken, "project: [")
                warnings = "\n".join(service.converge_edges(SLOT))
                self.assertIn("keeps the port it has for pg-staging", warnings)
                self.assertIn("in pg-staging was not created", warnings)
                self.assertEqual(self.environment.read_text(), before)

    def test_a_start_grants_nothing_the_home_asks_for(self) -> None:
        self.put(paths.service_home(SLOT) / manifest.MANIFEST_REL, text(
            needs("OTHER_URL", databases="stolen"), needs("EXTRA_URL", "extra", MOVED)))
        before = [path.read_text() for path in (paths.registry(SLOT), self.environment)]
        blobs = credentials.keys(SLOT)
        self.converge()
        self.assertEqual(
            [path.read_text() for path in (paths.registry(SLOT), self.environment)], before)
        self.assertEqual(credentials.keys(SLOT), blobs)
        self.assertFalse([one for one in self.commands if "stolen" in " ".join(one)])

    def test_the_environment_is_read_from_a_regular_file_alone(self) -> None:
        self.environment.rename(self.environment.with_name("elsewhere"))
        self.environment.symlink_to("elsewhere")
        self.assertEqual(service._installed_environment(SLOT), "")
        self.environment.unlink()
        os.mkfifo(self.environment)
        writer = os.open(self.environment, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, writer)
        os.write(writer, b"DB_PORT=1\n")
        self.assertEqual(service._installed_environment(SLOT), "")

    def test_a_link_above_the_environment_is_not_written_through(self) -> None:
        held = registry.load(SLOT)
        directory = self.environment.parent
        real = service._installed_environment
        for late in (False, True):
            with self.subTest(late=late):
                outside = self.put(self.root / f"outside-{late}" / render.ENV_FILE, "DB_PORT=1\n")
                self.put(self.environment, "DB_PORT=1\n")

                def swap(outside=outside, late=late) -> None:
                    directory.rename(directory.with_name(f"kept-{late}"))
                    directory.symlink_to(outside.parent)

                def read_then_swap(name: str, swap=swap) -> str:
                    content = real(name)
                    swap()
                    return content

                if not late:
                    swap()
                with mock.patch.object(service, "_installed_environment",
                                       read_then_swap if late else real), \
                     contextlib.suppress(errors.GuardenError):
                    service._follow_ports(SLOT, held)
                self.assertEqual(outside.read_text(), "DB_PORT=1\n")
                directory.unlink()


class RecordLockTest(UrlHost):
    """What one verb decided about a service is still true when it writes."""

    def resolved(self, ref: str | None = None) -> names.Resolved:
        name = f"{PREVIEW}/{ref}" if ref else SLOT
        return names.resolve(name, list(self.settings.tracks), allow_default=False)

    def test_two_deploys_of_one_service_both_stay_registered(self) -> None:
        tree = self.root / "tree"
        self.put(tree / ".guarden/service.yml", text(needs()))
        (tree / ".guarden/quadlet").mkdir()
        paths.service_home(PREVIEW).mkdir(parents=True)
        real = edges.check

        def slow(*args) -> None:
            time.sleep(0.3)
            real(*args)

        failures: list[BaseException] = []

        def deploy(ref: str) -> None:
            try:
                service.create(self.resolved(ref), service.Source(kind="tree", tree=tree),
                               self.settings, NOW)
            except BaseException as failure:
                failures.append(failure)

        with contextlib.ExitStack() as stack:
            for target, name, value in (
                (users, "ensure", SimpleNamespace(uid=ME[0])),
                (users, "tree_owner", ME),
                (users, "reconcile_groups", []),
                (sourcetree, "make_tree", None),
                (sourcetree, "_copy_source", None),
                (sourcetree, "_resolve_home_manifests", None),
                (service, "_ensure_admin_units", None),
                (service.volumes, "retention_from", None),
                (service.units, "install", []),
            ):
                stack.enter_context(mock.patch.object(target, name, return_value=value))
            stack.enter_context(mock.patch.object(edges, "check", slow))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            running = [threading.Thread(target=deploy, args=(ref,)) for ref in ("one", "two")]
            for thread in running:
                thread.start()
            for thread in running:
                thread.join()
        self.assertEqual(failures, [])
        held = registry.load(PREVIEW)
        self.assertEqual(sorted(held.instances), ["one", "two"])
        self.assertEqual(held.urls["DB_URL"]["refs"], ["one", "two"])

    def start(self, ref: str | None, make_volumes) -> None:
        directory = units.unit_dir(PREVIEW if ref else SLOT, ref)
        self.put(directory / "web.container", "[Container]\nImage=x\n")
        verdict = gate.Verdict(state=gate.NOT_REQUIRED, reason=None)
        with mock.patch.object(startgate, "_start_verdict", return_value=verdict), \
             mock.patch.object(weedr, "_refuse_slot_start"), \
             mock.patch.object(service, "refuse_legacy_volumes"), \
             mock.patch.object(service, "ensure_volumes", side_effect=make_volumes):
            weedr._start(SimpleNamespace(name=f"{PREVIEW}/{ref}" if ref else SLOT))

    def test_a_missing_url_is_composed_before_the_gate_answers(self) -> None:
        self.ingest(SLOT, needs())
        self.put(units.unit_dir(SLOT) / "web.container",
                 "[Container]\nImage=x\nSecret=DB_PASSWORD,type=env\nSecret=DB_URL,type=env\n")
        url = self.value(SLOT, "DB_URL")
        paths.cred_blob(SLOT, "DB_URL").unlink()
        gated = SimpleNamespace(name=SLOT, escaped_ref=None, track=SimpleNamespace(gated=True))
        verdict = startgate._start_verdict(gated, registry.load(SLOT), NOW)
        self.assertNotEqual(verdict.state, gate.BLOCKED, verdict.reason)
        self.assertEqual(self.value(SLOT, "DB_URL"), url)

    def test_a_start_makes_its_volumes_while_the_record_is_held(self) -> None:
        def make(*_args) -> None:
            raise errors.GuardenError(f"held {self.locked(f'record-{SLOT}')}")

        registry.save(record(SLOT), ME)
        with self.refused(errors.REJECTED_INPUT, "held True"):
            self.start(None, make)

    def test_a_start_makes_no_volume_for_a_preview_that_is_gone(self) -> None:
        registry.save(record(PREVIEW), ME)
        with self.refused(errors.HOST_NOT_AS_ASSUMED, "has no instance 'one'"):
            self.start("one", AssertionError("made"))

    def test_a_create_asks_again_once_it_holds_the_record(self) -> None:
        def created_meanwhile(_template) -> Path:
            registry.save(record(SLOT), ME)
            return self.root

        with mock.patch.object(service, "require_template", created_meanwhile), \
             mock.patch.object(imageusers, "template_nonroot_uid", return_value=None), \
             mock.patch.object(users, "ensure", side_effect=AssertionError("created")), \
             self.refused(errors.HOST_NOT_AS_ASSUMED, "already has a registry entry"):
            service.create_service(self.resolved(), None, NOW, "postgres")

    def test_an_immutable_flag_and_its_record_are_one_hold(self) -> None:
        registry.save(record(SLOT, volumes={
            "data": registry.Volume(name="data", kind="state")}), ME)
        snapshot = lineage.ids.SnapshotId(SLOT, "data", 3)
        paths.snapshot(SLOT, "data", 3).mkdir(parents=True)
        real, seen = self.answers, []

        def answers(argv, stdin):
            if "chattr" in " ".join(argv):
                seen.append((self.locked(f"record-{SLOT}"), dict(registry.load(SLOT).immutable)))
            return real(argv, stdin)

        with mock.patch.object(self, "answers", answers), \
             mock.patch.object(lineage, "_the_subvolume"), \
             mock.patch.object(volumes, "refuse_planted_snapshots"):
            lineage.immutable(snapshot, "why")
            self.assertEqual(registry.load(SLOT).immutable, {"data": "why"})
            lineage.mutable(snapshot)
        self.assertEqual(registry.load(SLOT).immutable, {})
        self.assertTrue(seen)
        self.assertTrue(all(locked for locked, _ in seen), seen)


if __name__ == "__main__":
    unittest.main()
