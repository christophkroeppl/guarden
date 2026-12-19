"""Cloudflare route requests, root approvals, state, and reconciliation."""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import tempfile
import tomllib
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit

from guarden import (
    cloudflare,
    config,
    errors,
    manifest,
    overrides,
    paths,
    registry,
    service,
    tool,
    weedr,
)

HAS_YAML = importlib.util.find_spec("yaml") is not None


def _manifest_path() -> pathlib.Path:
    return pathlib.Path(tempfile.mkdtemp()) / "service.yml"


def _config_text(extra: str = "") -> str:
    return (
        '[host]\n'
        'domain = "example.com"\n'
        'interface = "eth0"\n'
        'admin_user = "admin"\n'
        '[ingress]\n'
        'alias = "10.0.2.2"\n'
        'tunnel_domain = "tunnel.example"\n'
        'tunnel_id = "tun-1"\n'
        '[[environments]]\n'
        'name = "production"\n'
        'kind = "slot"\n'
        + extra
    )


def _write_config(text: str) -> pathlib.Path:
    directory = pathlib.Path(tempfile.mkdtemp())
    path = directory / "guarden.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _cfg(
    *,
    account: str = "acc",
    zone: str = "zone-1",
    zone_name: str = "example.com",
    virtual_network: str = "",
    access_policy: str = "policy-1",
    team_name: str = "team",
    session_duration: str = "24h",
    token_name: str = "cloudflare",
    gateway_passthrough: bool = True,
    gateway_policy: bool = False,
    dashboard_gateway_policy: bool = False,
    dashboard: str = "off",
    tunnel_id: str = "tun-1",
    tunnel_domain: str = "tunnel.example",
) -> SimpleNamespace:
    return SimpleNamespace(
        cloudflare=config.Cloudflare(
            account=account,
            zone=zone,
            zone_name=zone_name,
            virtual_network=virtual_network,
            access_policy=access_policy,
            team_name=team_name,
            session_duration=session_duration,
            token_name=token_name,
            gateway_passthrough=gateway_passthrough,
            gateway_policy=gateway_policy,
            dashboard_gateway_policy=dashboard_gateway_policy,
        ),
        edge=SimpleNamespace(dashboard=dashboard, origin_allowlist="off"),
        tunnel_id=tunnel_id,
        tunnel_domain=tunnel_domain,
        tracks=(
            SimpleNamespace(name="production", kind="slot"),
            SimpleNamespace(name="preview", kind="instance"),
        ),
    )


def _record(
    service: str = "app",
    label: str = "web",
    host: str = "staging.dailydose",
    destination: str = "tunnel",
    approval: str | None = None,
    app: str = "",
    environment: str = "production",
) -> SimpleNamespace:
    approvals = {label: approval} if approval is not None else {}
    return SimpleNamespace(
        service=service,
        app=app,
        environment=environment,
        route_hosts={label: host},
        route_destinations={label: destination},
        cloudflare_routes=approvals,
    )


def _route(
    label: str = "web",
    *,
    cloudflare_value: str = "private",
    access: bool | None = None,
    protocol: str = "http",
    port: int = 3000,
) -> manifest.Route:
    return manifest.Route(
        container="web",
        port=port,
        host=label,
        auth=False,
        protocol=protocol,
        cloudflare=cloudflare_value,
        access=access,
    )


class ConfigCloudflareTest(unittest.TestCase):
    def test_cloudflare_defaults_are_empty_false_and_24h(self) -> None:
        table = config._cloudflare({}, "guarden.toml")
        self.assertEqual(table.account, "")
        self.assertEqual(table.zone, "")
        self.assertEqual(table.access_policy, "")
        self.assertEqual(table.team_name, "")
        self.assertEqual(table.session_duration, "24h")
        self.assertEqual(table.token_name, "cloudflare")
        self.assertFalse(table.gateway_passthrough)
        self.assertFalse(table.gateway_policy)
        self.assertFalse(table.dashboard_gateway_policy)

    def test_existing_config_without_cloudflare_loads_with_defaults(self) -> None:
        loaded = config.load(_write_config(_config_text()))
        self.assertEqual(loaded.cloudflare, config.Cloudflare())
        self.assertEqual(loaded.tunnel_id, "tun-1")

    def test_cloudflare_table_parses_documented_values(self) -> None:
        loaded = config.load(
            _write_config(
                _config_text(
                    "[cloudflare]\n"
                    'account = "acc-1"\n'
                    'zone = "zone-1"\n'
                    'access_policy = "policy-1"\n'
                    'team_name = "team-1"\n'
                    'session_duration = "12h"\n'
                    'token_name = "cf"\n'
                    "gateway_passthrough = true\n"
                    "gateway_policy = true\n"
                    "dashboard_gateway_policy = true\n"
                )
            )
        )
        self.assertEqual(loaded.cloudflare.account, "acc-1")
        self.assertEqual(loaded.cloudflare.zone, "zone-1")
        self.assertEqual(loaded.cloudflare.access_policy, "policy-1")
        self.assertEqual(loaded.cloudflare.team_name, "team-1")
        self.assertEqual(loaded.cloudflare.session_duration, "12h")
        self.assertEqual(loaded.cloudflare.token_name, "cf")
        self.assertTrue(loaded.cloudflare.gateway_passthrough)
        self.assertTrue(loaded.cloudflare.gateway_policy)
        self.assertTrue(loaded.cloudflare.dashboard_gateway_policy)

    def test_template_carries_cloudflare_defaults(self) -> None:
        template = (
            pathlib.Path(__file__).resolve().parents[1]
            / "src"
            / "guarden"
            / "templates"
            / "guarden.toml"
        )
        with template.open("rb") as handle:
            document = tomllib.load(handle)
        self.assertEqual(document["cloudflare"], config.CLOUDFLARE_DEFAULTS)

    def test_unknown_cloudflare_key_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            config.load(_write_config(_config_text("[cloudflare]\nbogus = 1\n")))
        self.assertIn("bogus", str(caught.exception))

    def test_cloudflare_table_must_be_a_table(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            config.load(_write_config(_config_text('cloudflare = "nope"\n')))
        self.assertIn("cloudflare", str(caught.exception))

    def test_cloudflare_types_are_checked(self) -> None:
        for extra, key in (
            ("[cloudflare]\naccount = 5\n", "account"),
            ("[cloudflare]\ngateway_passthrough = \"yes\"\n", "gateway_passthrough"),
            ("[cloudflare]\ntoken_name = 5\n", "token_name"),
            ("[cloudflare]\nsession_duration = 24\n", "session_duration"),
            ("[cloudflare]\nsession_duration = \"tomorrow\"\n", "session_duration"),
        ):
            with self.subTest(key=key):
                with self.assertRaises(errors.GuardenError):
                    config.load(_write_config(_config_text(extra)))

    def test_share_account_mismatch_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            config.load(
                _write_config(
                    _config_text(
                        '[share]\naccount = "share-account"\n'
                        '[cloudflare]\naccount = "cf-account"\n'
                    )
                )
            )
        self.assertIn("share", str(caught.exception))
        self.assertIn("cloudflare", str(caught.exception))

    def test_matching_share_and_cloudflare_account_is_accepted(self) -> None:
        loaded = config.load(
            _write_config(
                _config_text(
                    '[share]\naccount = "same"\n'
                    '[cloudflare]\naccount = "same"\n'
                )
            )
        )
        self.assertEqual(loaded.share.account, "same")
        self.assertEqual(loaded.cloudflare.account, "same")

    def test_paths_name_the_cloudflare_token_and_state(self) -> None:
        self.assertEqual(
            pathlib.Path(paths.CLOUDFLARE_TOKEN).parts[-2:],
            ("guarden", "cloudflare.api-token"),
        )
        self.assertEqual(
            pathlib.Path(paths.CLOUDFLARE_STATE).parts[-4:],
            ("lib", "guarden", "cloudflare", "state.toml"),
        )


class ManifestCloudflareTest(unittest.TestCase):
    def test_route_defaults_to_cloudflare_none_and_access_none(self) -> None:
        routes = manifest._routes(
            [{"container": "web", "port": 3000, "host": "web"}], _manifest_path()
        )
        self.assertEqual(routes[0].cloudflare, "none")
        self.assertIsNone(routes[0].access)

    def test_private_and_published_requests_parse(self) -> None:
        routes = manifest._routes(
            [
                {
                    "container": "web",
                    "port": 3000,
                    "host": "web",
                    "cloudflare": "private",
                },
                {
                    "container": "api",
                    "port": 3001,
                    "host": "api",
                    "cloudflare": "published",
                    "access": True,
                },
            ],
            _manifest_path(),
        )
        self.assertEqual(routes[0].cloudflare, "private")
        self.assertIsNone(routes[0].access)
        self.assertEqual(routes[1].cloudflare, "published")
        self.assertTrue(routes[1].access)

    def test_private_access_true_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            manifest._routes(
                [
                    {
                        "container": "web",
                        "port": 3000,
                        "host": "web",
                        "cloudflare": "private",
                        "access": True,
                    }
                ],
                _manifest_path(),
            )
        self.assertIn("access: true", str(caught.exception))
        self.assertIn("private", str(caught.exception))

    def test_unknown_cloudflare_value_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            manifest._routes(
                [
                    {
                        "container": "web",
                        "port": 3000,
                        "host": "web",
                        "cloudflare": "public",
                    }
                ],
                _manifest_path(),
            )
        self.assertIn("cloudflare", str(caught.exception))

    def test_access_false_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            manifest._routes(
                [
                    {
                        "container": "web",
                        "port": 3000,
                        "host": "web",
                        "cloudflare": "private",
                        "access": False,
                    }
                ],
                _manifest_path(),
            )
        self.assertIn("access", str(caught.exception))

    def test_access_requires_a_cloudflare_route(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            manifest._routes(
                [
                    {
                        "container": "web",
                        "port": 3000,
                        "host": "web",
                        "access": True,
                    }
                ],
                _manifest_path(),
            )
        self.assertIn("access", str(caught.exception))

    def test_access_must_be_boolean(self) -> None:
        with self.assertRaises(errors.GuardenError):
            manifest._routes(
                [
                    {
                        "container": "web",
                        "port": 3000,
                        "host": "web",
                        "cloudflare": "private",
                        "access": "yes",
                    }
                ],
                _manifest_path(),
            )

    def test_cloudflare_with_tcp_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            manifest._routes(
                [
                    {
                        "container": "web",
                        "port": 3000,
                        "host": "web",
                        "protocol": "tcp",
                        "cloudflare": "private",
                    }
                ],
                _manifest_path(),
            )
        self.assertIn("tcp", str(caught.exception).lower())

    def test_closed_route_key_set_accepts_cloudflare_and_access(self) -> None:
        manifest._check_blocks(
            {
                "routes": [
                    {
                        "container": "web",
                        "port": 3000,
                        "host": "web",
                        "cloudflare": "published",
                        "access": True,
                    }
                ]
            },
            _manifest_path(),
        )

    @unittest.skipUnless(HAS_YAML, "pyyaml is not installed")
    def test_yaml_manifest_round_trips_cloudflare_fields(self) -> None:
        path = _manifest_path()
        path.write_text(
            "units: compose.yaml\nroutes:\n"
            "  - container: web\n    port: 3000\n    host: web\n"
            "    cloudflare: published\n    access: true\n",
            encoding="utf-8",
        )
        document = manifest.read(path)
        self.assertEqual(document.routes[0].cloudflare, "published")
        self.assertTrue(document.routes[0].access)
        dumped = manifest._dump(document)
        self.assertIn("cloudflare: published", dumped)
        self.assertIn("access: true", dumped)


class RegistryCloudflareTest(unittest.TestCase):
    def _registry(self, **kwargs) -> registry.Registry:
        return registry.Registry(
            service="app-staging",
            workload="app",
            project="app",
            environment="staging",
            uid=1001,
            created="2026-12-18",
            **kwargs,
        )

    def test_cloudflare_routes_round_trip_when_nonempty(self) -> None:
        record = self._registry(
            route_hosts={"web": "staging.dailydose"},
            route_destinations={"web": "tunnel"},
            cloudflare_routes={"web": "private"},
        )
        document = record.to_document()
        self.assertEqual(document["cloudflare_routes"], {"web": "private"})
        restored = registry.Registry.from_document(document)
        self.assertEqual(restored.cloudflare_routes, {"web": "private"})

    def test_empty_cloudflare_routes_is_not_persisted(self) -> None:
        record = self._registry()
        self.assertNotIn("cloudflare_routes", record.to_document())

    def test_invalid_approved_class_is_refused_on_load(self) -> None:
        document = self._registry().to_document()
        document["cloudflare_routes"] = {"web": "public"}
        with self.assertRaises(errors.GuardenError):
            registry.Registry.from_document(document)

    def test_invalid_cloudflare_routes_table_is_refused_on_load(self) -> None:
        document = self._registry().to_document()
        document["cloudflare_routes"] = ["web"]
        with self.assertRaises(errors.GuardenError):
            registry.Registry.from_document(document)

    def test_registry_saves_and_loads_cloudflare_routes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / "registry"
            root.mkdir()
            record = self._registry(
                route_hosts={"web": "staging.dailydose"},
                route_destinations={"web": "tunnel"},
                cloudflare_routes={"web": "private"},
            )
            with mock.patch.object(paths, "REGISTRY", root):
                registry.save(record, (0, 0))
                loaded = registry.load("app-staging")
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded.cloudflare_routes, {"web": "private"})
                self.assertEqual(stat_mode(root / "app-staging.toml"), 0o640)


def stat_mode(path: pathlib.Path) -> int:
    return os.stat(path).st_mode & 0o777


class GrantRevokeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = pathlib.Path(self.directory.name)
        self.registry_dir = root / "registry"
        self.registry_dir.mkdir()
        self.locks = root / "locks"
        self.grants_path = root / "cloudflare-grants.toml"
        patcher = mock.patch.object(paths, "REGISTRY", self.registry_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(paths, "CLOUDFLARE_GRANTS", self.grants_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(paths, "LOCKS", self.locks)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(cloudflare.users, "group_id", return_value=999)
        patcher.start()
        self.addCleanup(patcher.stop)
        record = registry.Registry(
            service="app-staging",
            workload="app",
            project="app",
            environment="staging",
            uid=1001,
            created="2026-12-18",
            route_hosts={"web": "staging.dailydose"},
            route_destinations={"web": "tunnel"},
        )
        registry.save(record, (0, 0))

    def test_grant_persists_published_public_exception_under_registry_lock(self) -> None:
        cloudflare.grant("app-staging", "web", "published-public")
        loaded = registry.load("app-staging")
        self.assertEqual(loaded.cloudflare_routes, {"web": "published-public"})
        self.assertTrue(cloudflare.revoke("app-staging", "web"))
        loaded = registry.load("app-staging")
        self.assertEqual(loaded.cloudflare_routes, {})
        self.assertFalse(cloudflare.revoke("app-staging", "web"))

    def test_grant_before_service_exists_is_pending_until_ingest(self) -> None:
        cloudflare.grant("absent-staging", "web", "published-public")
        self.assertEqual(
            cloudflare.pending_approvals("absent-staging"), {"web": "published-public"}
        )
        self.assertTrue(cloudflare.revoke("absent-staging", "web"))
        self.assertEqual(cloudflare.pending_approvals("absent-staging"), {})

    def test_grant_refuses_unknown_label_class_and_bad_service_name(self) -> None:
        with self.assertRaises(errors.GuardenError):
            cloudflare.grant("app-staging", "absent", "published-public")
        with self.assertRaises(errors.GuardenError):
            cloudflare.grant("app-staging", "web", "public")
        for klass in ("private", "published"):
            with self.subTest(klass=klass):
                with self.assertRaises(errors.GuardenError) as caught:
                    cloudflare.grant("app-staging", "web", klass)
                self.assertIn("published-public", str(caught.exception))
        with self.assertRaises(errors.GuardenError):
            cloudflare.grant("Bad Name", "web", "published-public")
        with self.assertRaises(errors.GuardenError):
            cloudflare.revoke("app-staging", "absent")

    def test_revoke_deletes_an_existing_approval_after_the_route_is_gone(self) -> None:
        record = registry.load("app-staging")
        record.route_hosts = {}
        record.route_destinations = {}
        record.cloudflare_routes = {"web": "published-public"}
        registry.save(record, (0, 0))
        self.assertTrue(cloudflare.revoke("app-staging", "web"))
        self.assertEqual(registry.load("app-staging").cloudflare_routes, {})


class ApprovalPruningTest(unittest.TestCase):
    def manifest(self, routes):
        return manifest.Manifest(
            source=pathlib.Path("/tmp/service.yml"),
            project="app",
            units=None,
            routes=manifest._routes(routes, _manifest_path()),
        )

    def test_route_removed_prunes_its_approval(self) -> None:
        document = self.manifest(
            [
                {
                    "container": "web",
                    "port": 3000,
                    "host": "web",
                    "cloudflare": "published",
                }
            ]
        )
        self.assertEqual(
            service._prune_cloudflare_approvals(
                document,
                {"web": "published-public", "gone": "published-public"},
            ),
            {"web": "published-public"},
        )

    def test_reclass_published_to_private_clears_published_public(self) -> None:
        document = self.manifest(
            [
                {
                    "container": "web",
                    "port": 3000,
                    "host": "web",
                    "cloudflare": "private",
                }
            ]
        )
        self.assertEqual(
            service._prune_cloudflare_approvals(
                document, {"web": "published-public"}
            ),
            {},
        )

    def test_legacy_private_and_published_approvals_are_pruned(self) -> None:
        document = self.manifest(
            [
                {
                    "container": "web",
                    "port": 3000,
                    "host": "web",
                    "cloudflare": "published",
                }
            ]
        )
        self.assertEqual(
            service._prune_cloudflare_approvals(
                document, {"web": "published", "web-private": "private"}
            ),
            {},
        )

    def test_write_exposure_skips_orphan_approval_absent_from_destinations(self) -> None:
        record = SimpleNamespace(
            service="app-staging",
            app="",
            cloudflare_routes={"gone": "published-public"},
            route_hosts={"web": "staging.web"},
            route_destinations={"web": "edge"},
            exposure=None,
        )
        track = SimpleNamespace(name="staging", expose="")
        config_value = SimpleNamespace(modules=())
        saved = []
        claimed = []

        @contextmanager
        def fake_lock(*names):
            yield

        with (
            mock.patch.object(overrides, "load", return_value=overrides.Overrides()),
            mock.patch.object(
                weedr.paths, "manifest_in_home", return_value=pathlib.Path("/nonexistent")
            ),
            mock.patch.object(
                service,
                "claim_route_hosts",
                side_effect=lambda *args, **kwargs: claimed.append(args),
            ),
            mock.patch.object(weedr.conf, "lock", side_effect=fake_lock),
            mock.patch.object(
                weedr.registry,
                "save",
                side_effect=lambda record, owner: saved.append(record),
            ),
            mock.patch.object(weedr.firewall, "install", return_value=""),
            mock.patch.object(weedr.firewall, "print_diff", return_value=None),
            mock.patch.object(weedr.firewall, "load_set", return_value=None),
            mock.patch.object(weedr.users, "group_id", return_value=999),
        ):
            weedr._write_exposure(config_value, record, track, "loopback")
        self.assertEqual(record.route_destinations, {"web": "loopback"})
        self.assertTrue(claimed)
        self.assertTrue(saved)


class ApprovalTest(unittest.TestCase):
    def test_private_needs_no_approval(self) -> None:
        for approved in (None, "private", "published", "published-public"):
            with self.subTest(approved=approved):
                self.assertEqual(
                    cloudflare.validate_request("app", "web", "private", approved, "tunnel"),
                    "private",
                )

    def test_published_is_manifest_driven_except_published_public_exception(self) -> None:
        for approved in (None, "private", "published"):
            with self.subTest(approved=approved):
                self.assertEqual(
                    cloudflare.validate_request("app", "web", "published", approved, "tunnel"),
                    "published",
                )
        self.assertEqual(
            cloudflare.validate_request(
                "app", "web", "published", "published-public", "tunnel"
            ),
            "published-public",
        )

    def test_private_access_true_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            cloudflare.validate_request(
                "app", "web", "private", None, "tunnel", access=True
            )
        self.assertIn("access: true", str(caught.exception))
        self.assertIn("private", str(caught.exception))

    def test_destination_and_protocol_are_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            cloudflare.validate_request("app", "web", "private", None, "edge")
        with self.assertRaises(errors.GuardenError):
            cloudflare.validate_request(
                "app", "web", "private", None, "tunnel", protocol="tcp"
            )

    def test_resolve_class_returns_none_for_an_unannotated_route(self) -> None:
        self.assertEqual(
            cloudflare.resolve_class("app", "web", "none", None, "edge", "http"), "none"
        )
        self.assertEqual(
            cloudflare.resolve_class("app", "web", "private", None, "tunnel"),
            "private",
        )
        self.assertEqual(
            cloudflare.resolve_class(
                "app", "web", "published", "published-public", "tunnel"
            ),
            "published-public",
        )


class DesiredTest(unittest.TestCase):
    def desired(self, config_value, services: dict[str, tuple[object, dict[str, manifest.Route]]]):
        names = list(services)
        by_service = {name: routes for name, (_, routes) in services.items()}
        records = {name: record for name, (record, _) in services.items()}

        def record_routes(record):
            return by_service[record.service]

        with (
            mock.patch.object(cloudflare.registry, "names", return_value=names),
            mock.patch.object(
                cloudflare.registry,
                "load",
                side_effect=lambda name: records.get(name),
            ),
            mock.patch.object(cloudflare, "_record_routes", side_effect=record_routes),
        ):
            return cloudflare.desired(config_value)

    def test_private_route_gets_only_hostname_route_without_prerequisites(self) -> None:
        record = _record()
        resources = self.desired(
            _cfg(
                zone="",
                zone_name="",
                access_policy="",
                team_name="",
                gateway_passthrough=False,
                gateway_policy=False,
            ),
            {
                "app": (
                    record,
                    {"web": _route("web", cloudflare_value="private")},
                )
            },
        )
        self.assertEqual(
            {(r.kind, r.host) for r in resources},
            {("hostname_route", "staging.dailydose")},
        )
        for resource in resources:
            self.assertEqual(resource.service, "app")
            self.assertEqual(resource.label, "web")
            self.assertEqual(resource.tunnel_id, "tun-1")
            self.assertEqual(resource.route_class, "private")
            self.assertEqual(resource.marker, "guarden cloudflare staging.dailydose")

    def test_published_gets_dns_and_access_unless_published_public(self) -> None:
        resources = self.desired(
            _cfg(),
            {
                "app": (
                    _record(host="app.example.com"),
                    {
                        "web": _route(
                            "web", cloudflare_value="published", access=True
                        )
                    },
                )
            },
        )
        self.assertEqual(
            {r.kind for r in resources},
            {"dns_record", "access_app"},
        )
        resources = self.desired(
            _cfg(),
            {
                "app": (
                    _record(host="app.example.com", approval="published-public"),
                    {"web": _route("web", cloudflare_value="published")},
                )
            },
        )
        self.assertEqual({r.kind for r in resources}, {"dns_record"})

    def test_private_access_true_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            self.desired(
                _cfg(),
                {
                    "app": (
                        _record(),
                        {"web": _route("web", cloudflare_value="private", access=True)},
                    )
                },
            )
        self.assertIn("access: true", str(caught.exception))
        self.assertIn("private", str(caught.exception))

    def test_dashboard_host_collision_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            self.desired(
                _cfg(dashboard="tunnel"),
                {
                    "app": (
                        _record(host="traefik.tunnel.example"),
                        {"web": _route("web", cloudflare_value="private")},
                    )
                },
            )
        self.assertIn("dashboard", str(caught.exception))
        self.assertIn("traefik.tunnel.example", str(caught.exception))

    def test_published_public_access_request_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            self.desired(
                _cfg(),
                {
                    "app": (
                        _record(host="app.example.com", approval="published-public"),
                        {
                            "web": _route(
                                "web", cloudflare_value="published", access=True
                            )
                        },
                    )
                },
            )
        self.assertIn("published-public", str(caught.exception))

    def test_published_access_false_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            self.desired(
                _cfg(),
                {
                    "app": (
                        _record(host="app.example.com"),
                        {
                            "web": _route(
                                "web", cloudflare_value="published", access=False
                            )
                        },
                    )
                },
            )

    def test_dashboard_tunnel_route_and_gateway_attestation(self) -> None:
        resources = self.desired(_cfg(dashboard="tunnel"), {})
        self.assertEqual(
            {(r.kind, r.host, r.service, r.label) for r in resources},
            {
                ("hostname_route", "traefik.tunnel.example", "guarden", "dashboard"),
                ("access_app", "traefik.tunnel.example", "guarden", "dashboard"),
            },
        )
        resources = self.desired(
            _cfg(dashboard="tunnel", dashboard_gateway_policy=True), {}
        )
        self.assertEqual([r.kind for r in resources], ["hostname_route"])

    def test_dashboard_off_creates_nothing(self) -> None:
        self.assertEqual(self.desired(_cfg(dashboard="off"), {}), [])

    def test_legacy_approval_values_do_not_gate(self) -> None:
        resources = self.desired(
            _cfg(),
            {
                "app": (
                    _record(approval="private"),
                    {"web": _route("web", cloudflare_value="none")},
                ),
                "app-two": (
                    _record(
                        service="app-two",
                        host="two.example.com",
                        approval="published",
                    ),
                    {"web": _route("web", cloudflare_value="published")},
                ),
            },
        )
        self.assertEqual(
            {(r.kind, r.service, r.host) for r in resources},
            {
                ("dns_record", "app-two", "two.example.com"),
                ("access_app", "app-two", "two.example.com"),
            },
        )

    def test_non_tunnel_destination_and_tcp_raise(self) -> None:
        with self.assertRaises(errors.GuardenError):
            self.desired(
                _cfg(),
                {
                    "app": (
                        _record(destination="edge"),
                        {"web": _route("web", cloudflare_value="private")},
                    )
                },
            )
        with self.assertRaises(errors.GuardenError):
            self.desired(
                _cfg(),
                {
                    "app": (
                        _record(),
                        {
                            "web": _route(
                                "web", cloudflare_value="private", protocol="tcp"
                            )
                        },
                    )
                },
            )

    def test_published_without_zone_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            self.desired(
                _cfg(zone=""),
                {
                    "app": (
                        _record(host="app.example.com"),
                        {"web": _route("web", cloudflare_value="published")},
                    )
                },
            )

    def test_preview_service_on_instance_track_is_reconciled_once_per_host(self) -> None:
        resources = self.desired(
            _cfg(zone_name="example.com"),
            {
                "app": (
                    _record(),
                    {"web": _route("web", cloudflare_value="private")},
                ),
                "app-preview": (
                    _record(
                        service="app-preview",
                        host="preview.example.com",
                        environment="preview",
                    ),
                    {"web": _route("web", cloudflare_value="published")},
                ),
            },
        )
        self.assertEqual(
            {(r.kind, r.service, r.host) for r in resources},
            {
                ("hostname_route", "app", "staging.dailydose"),
                ("dns_record", "app-preview", "preview.example.com"),
                ("access_app", "app-preview", "preview.example.com"),
            },
        )

    def test_private_preview_record_gets_only_hostname_route(self) -> None:
        resources = self.desired(
            _cfg(
                zone="",
                zone_name="",
                access_policy="",
                team_name="",
                gateway_passthrough=False,
                gateway_policy=False,
            ),
            {
                "app-preview": (
                    _record(
                        service="app-preview",
                        host="preview.web",
                        environment="preview",
                    ),
                    {"web": _route("web", cloudflare_value="private")},
                )
            },
        )
        self.assertEqual(
            {(r.kind, r.service, r.host) for r in resources},
            {("hostname_route", "app-preview", "preview.web")},
        )

    def test_missing_tunnel_id_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            self.desired(
                _cfg(tunnel_id=""),
                {
                    "app": (
                        _record(),
                        {"web": _route("web", cloudflare_value="private")},
                    )
                },
            )


class StateTest(unittest.TestCase):
    def test_state_round_trips_with_mode_0640(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            store = root / "cloudflare"
            state_path = store / "state.toml"
            with (
                mock.patch.object(paths, "CLOUDFLARE", store),
                mock.patch.object(paths, "CLOUDFLARE_STATE", state_path),
                mock.patch.object(cloudflare, "_owner", return_value=(0, 0)),
            ):
                state = cloudflare.State(
                    resources={
                        "access_app:staging.dailydose": {
                            "id": "app-1",
                            "app_id": "app-1",
                            "aud": "aud-1",
                            "kind": "access_app",
                            "host": "staging.dailydose",
                            "service": "app",
                            "label": "web",
                            "marker": "guarden cloudflare staging.dailydose",
                            "owned": True,
                        }
                    }
                )
                cloudflare.save_state(state)
                self.assertEqual(stat_mode(state_path), 0o640)
                restored = cloudflare.load_state()
                self.assertEqual(restored.resources, state.resources)
                self.assertEqual(cloudflare.access_aud("staging.dailydose"), "aud-1")
                self.assertEqual(
                    cloudflare.access_entry("staging.dailydose")["id"], "app-1"
                )

    def test_list_state_document_is_normalised(self) -> None:
        document = {
            "version": 1,
            "resources": [
                {
                    "id": "app-1",
                    "kind": "access_app",
                    "host": "staging.dailydose",
                    "aud": "aud-1",
                }
            ],
        }
        state = cloudflare.State.from_document(document)
        self.assertIn("access_app:staging.dailydose", state.resources)
        self.assertEqual(state.resources["access_app:staging.dailydose"]["aud"], "aud-1")

    def test_invalid_state_document_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = pathlib.Path(directory) / "state.toml"
            state_path.write_text('version = 1\nresources = "nope"\n', encoding="utf-8")
            with mock.patch.object(paths, "CLOUDFLARE_STATE", state_path):
                with self.assertRaises(errors.GuardenError):
                    cloudflare.load_state()


class FakeCloudflare:
    def __init__(self, token: str) -> None:
        self.token = token
        self.routes: dict[str, dict] = {}
        self.dns: dict[str, dict] = {}
        self.apps: dict[str, dict] = {}
        self.policies = {"policy-1": {"id": "policy-1", "name": "reusable"}}
        self.calls: list[tuple[str, str, dict | None]] = []
        self.fail_on: tuple[str, str] | None = None
        self.zone_metadata = {"id": "zone-1", "name": "example.com", "status": "active"}
        self._counter = 0

    def _next(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter}"

    def _result(self, result, returncode: int = 0, stderr: str = "") -> tool.Result:
        stdout = ""
        if returncode == 0:
            stdout = json.dumps({"success": True, "result": result})
        return tool.Result(("curl",), returncode, stdout, stderr)

    def __call__(self, argv, stdin=None, cwd=None):
        self.assert_secure_argv(argv, stdin)
        headers: list[str] = []
        url = ""
        method = ""
        data = None
        for line in (stdin or "").splitlines():
            key, _, raw = line.partition(" = ")
            value = json.loads(raw)
            if key == "header":
                headers.append(value)
            elif key == "url":
                url = value
            elif key == "request":
                method = value
            elif key == "data":
                data = json.loads(value)
        self.assert_secure_argv(argv, stdin)
        if not any(self.token in header for header in headers):
            return self._result(None, 1, "missing authorization")
        path = urlsplit(url).path
        if not path.startswith("/client/v4/"):
            return self._result(None, 1, f"unexpected url {url}")
        rel = path[len("/client/v4") :]
        self.calls.append((method, rel, data))
        if self.fail_on and method == self.fail_on[0] and self.fail_on[1] in rel:
            return self._result(None, 1, "mock API failure")
        return self.handle(method, rel, data)

    def assert_secure_argv(self, argv, stdin):
        if self.token in " ".join(argv):
            raise AssertionError("token leaked into argv")
        if self.token not in (stdin or ""):
            raise AssertionError("token was not sent on stdin")

    def handle(self, method: str, rel: str, data: dict | None) -> tool.Result:
        parts = rel.strip("/").split("/")
        if (
            len(parts) == 5
            and parts[0] == "accounts"
            and parts[2:5] == ["zerotrust", "routes", "hostname"]
            and method == "GET"
        ):
            return self._result(list(self.routes.values()))
        if (
            len(parts) == 5
            and parts[0] == "accounts"
            and parts[2:5] == ["zerotrust", "routes", "hostname"]
            and method == "POST"
        ):
            identifier = self._next("route")
            entry = dict(data or {}, id=identifier)
            self.routes[identifier] = entry
            return self._result(entry)
        if (
            len(parts) == 6
            and parts[0] == "accounts"
            and parts[2:5] == ["zerotrust", "routes", "hostname"]
        ):
            identifier = parts[5]
            if method == "PATCH":
                if identifier not in self.routes:
                    return self._result(None, 1, "route not found")
                self.routes[identifier].update(data or {})
                return self._result(self.routes[identifier])
            if method == "DELETE":
                self.routes.pop(identifier, None)
                return self._result({})
            if method == "GET":
                return self._result(self.routes.get(identifier))
        if len(parts) == 2 and parts[0] == "zones" and method == "GET":
            return self._result(dict(self.zone_metadata, id=parts[1]))
        if (
            len(parts) == 3
            and parts[0] == "zones"
            and parts[2] == "dns_records"
            and method == "GET"
        ):
            return self._result(list(self.dns.values()))
        if (
            len(parts) == 3
            and parts[0] == "zones"
            and parts[2] == "dns_records"
            and method == "POST"
        ):
            identifier = self._next("dns")
            entry = dict(data or {}, id=identifier)
            self.dns[identifier] = entry
            return self._result(entry)
        if (
            len(parts) == 4
            and parts[0] == "zones"
            and parts[2] == "dns_records"
        ):
            identifier = parts[3]
            if method == "PUT":
                if identifier not in self.dns:
                    return self._result(None, 1, "record not found")
                self.dns[identifier].update(data or {})
                return self._result(self.dns[identifier])
            if method == "DELETE":
                self.dns.pop(identifier, None)
                return self._result({})
        if (
            len(parts) == 4
            and parts[0] == "accounts"
            and parts[2:4] == ["access", "apps"]
            and method == "GET"
        ):
            return self._result(list(self.apps.values()))
        if (
            len(parts) == 4
            and parts[0] == "accounts"
            and parts[2:4] == ["access", "apps"]
            and method == "POST"
        ):
            identifier = self._next("app")
            entry = dict(data or {}, id=identifier, aud=f"aud-{identifier}")
            self.apps[identifier] = entry
            return self._result(entry)
        if (
            len(parts) == 5
            and parts[0] == "accounts"
            and parts[2:4] == ["access", "apps"]
        ):
            identifier = parts[4]
            if method == "PUT":
                if identifier not in self.apps:
                    return self._result(None, 1, "app not found")
                aud = self.apps[identifier].get("aud")
                self.apps[identifier].update(data or {})
                if aud:
                    self.apps[identifier]["aud"] = aud
                return self._result(self.apps[identifier])
            if method == "DELETE":
                self.apps.pop(identifier, None)
                return self._result({})
        if (
            len(parts) == 5
            and parts[0] == "accounts"
            and parts[2:4] == ["access", "policies"]
            and method == "GET"
        ):
            policy = self.policies.get(parts[4])
            if policy is None:
                return self._result(None, 1, "policy not found")
            return self._result(policy)
        return self._result(None, 1, f"unhandled {method} {rel}")

    def mutations(self) -> list[tuple[str, str, dict | None]]:
        return [call for call in self.calls if call[0] != "GET"]


class ReconcilerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = pathlib.Path(self.directory.name)
        self.store = self.root / "cloudflare"
        self.state_path = self.store / "state.toml"
        self.token_path = self.root / "cloudflare.api-token"
        self.token_path.write_text("tok-secret\n", encoding="utf-8")
        self.token_path.chmod(0o600)
        self.locks = self.root / "locks"
        self.patchers = [
            mock.patch.object(paths, "CLOUDFLARE", self.store),
            mock.patch.object(paths, "CLOUDFLARE_STATE", self.state_path),
            mock.patch.object(paths, "CLOUDFLARE_TOKEN", self.token_path),
            mock.patch.object(paths, "LOCKS", self.locks),
            mock.patch.object(cloudflare, "_owner", return_value=(0, 0)),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fake = FakeCloudflare("tok-secret")
        patcher = mock.patch.object(cloudflare.tool, "call", side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def use_service(
        self, record: SimpleNamespace, routes: dict[str, manifest.Route]
    ) -> None:
        patcher = mock.patch.object(
            cloudflare.registry, "names", return_value=[record.service]
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(cloudflare.registry, "load", return_value=record)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(cloudflare, "_record_routes", return_value=routes)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_record_with_no_route_hosts_needs_no_manifest(self) -> None:
        record = _record()
        record.route_hosts = {}
        record.route_destinations = {}
        with (
            mock.patch.object(cloudflare.registry, "names", return_value=["template"]),
            mock.patch.object(cloudflare.registry, "load", return_value=record),
            mock.patch.object(
                cloudflare,
                "_record_routes",
                side_effect=errors.GuardenError("the manifest does not exist"),
            ) as routes,
        ):
            cfg = _cfg()
            self.assertEqual(cloudflare.desired(cfg), [])
            routes.assert_not_called()
            status, lines = cloudflare.check(cfg)
            self.assertEqual(status, cloudflare.CLEAN, lines)
            status, lines = cloudflare.apply(cfg)
            self.assertEqual(status, cloudflare.APPLIED, lines)
            self.assertEqual(self.fake.mutations(), [])

    def test_template_record_without_manifest_does_not_block_a_normal_service(self) -> None:
        template = _record(service="template")
        template.route_hosts = {}
        template.route_destinations = {}
        normal = _record(service="app")
        records = {"template": template, "app": normal}

        def routes(record):
            if record.service == "template":
                raise AssertionError("a record with no route hosts must not have its manifest read")
            return {"web": _route("web", cloudflare_value="private")}

        with (
            mock.patch.object(cloudflare.registry, "names", side_effect=lambda: list(records)),
            mock.patch.object(cloudflare.registry, "load", side_effect=records.get),
            mock.patch.object(cloudflare, "_record_routes", side_effect=routes),
        ):
            cfg = _cfg()
            self.assertEqual(
                [(r.kind, r.host) for r in cloudflare.desired(cfg)],
                [("hostname_route", "staging.dailydose")],
            )
            status, lines = cloudflare.plan(cfg)
            self.assertEqual(status, cloudflare.PLANNED, lines)
            self.assertTrue(any("staging.dailydose" in line for line in lines), lines)
            status, lines = cloudflare.check(cfg)
            self.assertEqual(status, cloudflare.DRIFT, lines)
            self.assertFalse(any("template" in line for line in lines), lines)
            status, lines = cloudflare.apply(cfg)
            self.assertEqual(status, cloudflare.APPLIED, lines)
            self.assertIn("hostname_route:staging.dailydose", cloudflare.load_state().resources)

    def test_template_record_with_no_route_hosts_is_not_protected_and_its_state_is_pruned(self) -> None:
        record = _record(service="template")
        record.route_hosts = {}
        record.route_destinations = {}
        cloudflare.save_state(
            cloudflare.State(
                resources={
                    "hostname_route:staging.dailydose": {
                        "id": "route-old",
                        "kind": "hostname_route",
                        "host": "staging.dailydose",
                        "service": "template",
                        "label": "web",
                        "marker": "guarden cloudflare staging.dailydose",
                        "owned": True,
                        "tunnel_id": "tun-1",
                    }
                }
            )
        )
        self.fake.routes["route-old"] = {
            "id": "route-old",
            "hostname": "staging.dailydose",
            "tunnel_id": "tun-1",
            "comment": "guarden cloudflare staging.dailydose",
        }
        with (
            mock.patch.object(cloudflare.registry, "names", return_value=["template"]),
            mock.patch.object(cloudflare.registry, "load", return_value=record),
            mock.patch.object(
                cloudflare,
                "_record_routes",
                side_effect=AssertionError("the manifest must not be read"),
            ),
        ):
            status, lines = cloudflare.apply(_cfg())
            self.assertEqual(status, cloudflare.APPLIED, lines)
            self.assertEqual(cloudflare.load_state().resources, {})
            self.assertEqual(self.fake.routes, {})
            self.assertEqual([call[0] for call in self.fake.mutations()], ["DELETE"])

    def test_template_record_does_not_block_the_dashboard_resources(self) -> None:
        template = _record(service="template")
        template.route_hosts = {}
        template.route_destinations = {}
        with (
            mock.patch.object(cloudflare.registry, "names", return_value=["template"]),
            mock.patch.object(cloudflare.registry, "load", return_value=template),
            mock.patch.object(
                cloudflare,
                "_record_routes",
                side_effect=AssertionError("the manifest must not be read"),
            ),
        ):
            cfg = _cfg(dashboard="tunnel")
            self.assertEqual(
                [(r.kind, r.host) for r in cloudflare.desired(cfg)],
                [("access_app", "traefik.tunnel.example"), ("hostname_route", "traefik.tunnel.example")],
            )
            status, lines = cloudflare.apply(cfg)
            self.assertEqual(status, cloudflare.APPLIED, lines)
            self.assertIn("hostname_route:traefik.tunnel.example", cloudflare.load_state().resources)

    def test_private_creates_only_hostname_route_and_persists_state(self) -> None:
        record = _record()
        self.use_service(
            record,
            {"web": _route("web", cloudflare_value="private")},
        )
        cfg = _cfg()
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.APPLIED, lines)
        mutations = self.fake.mutations()
        self.assertEqual(len(mutations), 1)
        self.assertEqual(mutations[0][0], "POST")
        self.assertIn("/zerotrust/routes/hostname", mutations[0][1])
        route_body = mutations[0][2]
        self.assertEqual(route_body["hostname"], "staging.dailydose")
        self.assertEqual(route_body["tunnel_id"], "tun-1")
        self.assertEqual(route_body["comment"], "guarden cloudflare staging.dailydose")
        self.assertEqual(self.fake.apps, {})
        state = cloudflare.load_state()
        self.assertEqual(set(state.resources), {"hostname_route:staging.dailydose"})
        entry = state.resources["hostname_route:staging.dailydose"]
        self.assertTrue(entry["owned"])
        self.assertEqual(self.fake.routes[entry["id"]]["id"], entry["id"])
        self.assertIsNone(cloudflare.access_aud("staging.dailydose"))
        self.assertEqual(len(self.fake.mutations()), 1)
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.APPLIED, lines)
        self.assertEqual(len(self.fake.mutations()), 1)

    def test_published_creates_access_and_dns_in_dependency_order(self) -> None:
        record = _record(host="app.example.com")
        self.use_service(
            record,
            {"web": _route("web", cloudflare_value="published", access=True)},
        )
        cfg = _cfg()
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.APPLIED, lines)
        mutations = self.fake.mutations()
        self.assertEqual(
            [call[0] + " " + call[1].split("/")[1] for call in mutations],
            [
                "POST accounts",
                "POST zones",
            ],
        )
        self.assertIn("/access/apps", mutations[0][1])
        self.assertIn("/dns_records", mutations[1][1])
        app_body = mutations[0][2]
        self.assertEqual(app_body["name"], "guarden cloudflare app.example.com")
        self.assertEqual(app_body["domain"], "app.example.com")
        self.assertEqual(app_body["policies"], [{"id": "policy-1"}])
        dns_body = mutations[1][2]
        self.assertEqual(dns_body["type"], "CNAME")
        self.assertEqual(dns_body["name"], "app.example.com")
        self.assertEqual(dns_body["content"], "tun-1.cfargotunnel.com")
        self.assertTrue(dns_body["proxied"])
        self.assertEqual(dns_body["comment"], "guarden cloudflare app.example.com")
        state = cloudflare.load_state()
        self.assertEqual(
            set(state.resources),
            {
                "access_app:app.example.com",
                "dns_record:app.example.com",
            },
        )
        app_entry = state.resources["access_app:app.example.com"]
        self.assertEqual(app_entry["aud"], f"aud-{app_entry['id']}")
        self.assertEqual(cloudflare.access_aud("app.example.com"), app_entry["aud"])
        self.assertEqual(state.resources["dns_record:app.example.com"]["zone"], "zone-1")

    def test_published_public_skips_access_app(self) -> None:
        record = _record(host="app.example.com", approval="published-public")
        self.use_service(
            record,
            {"web": _route("web", cloudflare_value="published")},
        )
        status, lines = cloudflare.apply(_cfg())
        self.assertEqual(status, cloudflare.APPLIED, lines)
        mutations = self.fake.mutations()
        self.assertEqual({call[0] for call in mutations}, {"POST"})
        self.assertTrue(all("/access/apps" not in call[1] for call in mutations))
        self.assertTrue(any("/dns_records" in call[1] for call in mutations))
        state = cloudflare.load_state()
        self.assertNotIn("access_app:app.example.com", state.resources)

    def test_plan_and_check_are_read_only(self) -> None:
        record = _record()
        self.use_service(
            record,
            {"web": _route("web", cloudflare_value="private")},
        )
        cfg = _cfg()
        status, lines = cloudflare.plan(cfg)
        self.assertEqual(status, cloudflare.PLANNED, lines)
        self.assertFalse(any("access_app" in line for line in lines))
        self.assertTrue(any(line.startswith("create hostname_route") for line in lines))
        self.assertTrue(any(line.startswith("checklist:") for line in lines))
        self.assertEqual(self.fake.mutations(), [])
        status, lines = cloudflare.check(cfg)
        self.assertEqual(status, cloudflare.DRIFT, lines)
        self.assertTrue(any("missing:" in line for line in lines))
        self.assertEqual(self.fake.mutations(), [])
        cloudflare.apply(cfg)
        status, lines = cloudflare.check(cfg)
        self.assertEqual(status, cloudflare.CLEAN, lines)

    def test_preview_service_on_instance_track_is_reconciled(self) -> None:
        base = _record()
        preview = _record(
            service="app-preview",
            host="preview.example.com",
            environment="preview",
        )
        records = {"app": base, "app-preview": preview}
        routes = {
            "app": {"web": _route("web", cloudflare_value="private")},
            "app-preview": {"web": _route("web", cloudflare_value="published", access=True)},
        }
        with (
            mock.patch.object(
                cloudflare.registry, "names", return_value=["app", "app-preview"]
            ),
            mock.patch.object(
                cloudflare.registry,
                "load",
                side_effect=lambda name: records.get(name),
            ),
            mock.patch.object(
                cloudflare,
                "_record_routes",
                side_effect=lambda record: routes[record.service],
            ),
        ):
            cfg = _cfg(zone_name="example.com")
            status, lines = cloudflare.plan(cfg)
            self.assertEqual(status, cloudflare.PLANNED, lines)
            self.assertTrue(any("preview.example.com" in line for line in lines), lines)
            status, lines = cloudflare.check(cfg)
            self.assertEqual(status, cloudflare.DRIFT, lines)
            self.assertTrue(any("preview.example.com" in line for line in lines), lines)
            status, lines = cloudflare.apply(cfg)
            self.assertEqual(status, cloudflare.APPLIED, lines)
            state = cloudflare.load_state()
            self.assertEqual(
                set(state.resources),
                {
                    "hostname_route:staging.dailydose",
                    "dns_record:preview.example.com",
                    "access_app:preview.example.com",
                },
            )

    def test_incremental_state_resumes_after_api_failure(self) -> None:
        record = _record(host="app.example.com")
        self.use_service(
            record,
            {"web": _route("web", cloudflare_value="published", access=True)},
        )
        cfg = _cfg()
        self.fake.fail_on = ("POST", "/dns_records")
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.FAILED)
        self.assertTrue(any("would not create dns_record" in line for line in lines))
        state = cloudflare.load_state()
        self.assertEqual(set(state.resources), {"access_app:app.example.com"})
        self.assertEqual(len(self.fake.apps), 1)
        self.assertEqual(len(self.fake.dns), 0)
        self.fake.fail_on = None
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.APPLIED, lines)
        app_posts = [
            call for call in self.fake.calls
            if call[0] == "POST" and "/access/apps" in call[1]
        ]
        self.assertEqual(len(app_posts), 1)
        self.assertEqual(len(self.fake.apps), 1)
        self.assertEqual(len(self.fake.dns), 1)
        state = cloudflare.load_state()
        self.assertEqual(
            set(state.resources),
            {"access_app:app.example.com", "dns_record:app.example.com"},
        )

    def test_unowned_conflict_is_refused_and_never_overwritten(self) -> None:
        record = _record()
        self.use_service(
            record,
            {"web": _route("web", cloudflare_value="private")},
        )
        self.fake.routes["foreign"] = {
            "id": "foreign",
            "hostname": "staging.dailydose",
            "tunnel_id": "tun-1",
            "comment": "someone else",
        }
        cfg = _cfg()
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.FAILED)
        self.assertTrue(any("conflict:" in line for line in lines))
        self.assertEqual(self.fake.mutations(), [])
        self.assertFalse(self.state_path.exists())
        status, lines = cloudflare.plan(cfg)
        self.assertEqual(status, cloudflare.FAILED)
        self.assertTrue(any("conflict:" in line for line in lines))
        status, lines = cloudflare.check(cfg)
        self.assertEqual(status, cloudflare.DRIFT)
        self.assertTrue(any("conflict:" in line for line in lines))

    def test_drift_is_reported_and_repaired(self) -> None:
        record = _record(host="app.example.com")
        self.use_service(
            record,
            {"web": _route("web", cloudflare_value="published", access=True)},
        )
        cfg = _cfg()
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.APPLIED, lines)
        state = cloudflare.load_state()
        dns_id = state.resources["dns_record:app.example.com"]["id"]
        app_id = state.resources["access_app:app.example.com"]["id"]
        self.fake.dns[dns_id]["proxied"] = False
        self.fake.apps[app_id]["session_duration"] = "1h"
        status, lines = cloudflare.check(cfg)
        self.assertEqual(status, cloudflare.DRIFT, lines)
        self.assertEqual(sum("drift:" in line for line in lines), 2)
        before = len(self.fake.mutations())
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.APPLIED, lines)
        mutations = self.fake.mutations()[before:]
        self.assertEqual([call[0] for call in mutations], ["PUT", "PUT"])
        self.assertIn("/access/apps/", mutations[0][1])
        self.assertIn("/dns_records/", mutations[1][1])
        self.assertTrue(self.fake.dns[dns_id]["proxied"])
        self.assertEqual(self.fake.apps[app_id]["session_duration"], "24h")
        status, lines = cloudflare.check(cfg)
        self.assertEqual(status, cloudflare.CLEAN, lines)

    def test_apply_prunes_stale_state_owned_resources_in_order(self) -> None:
        state = cloudflare.State(
            resources={
                "access_app:app.example.com": {
                    "id": "app-old",
                    "app_id": "app-old",
                    "aud": "aud-old",
                    "kind": "access_app",
                    "host": "app.example.com",
                    "service": "app",
                    "label": "web",
                    "marker": "guarden cloudflare app.example.com",
                    "owned": True,
                },
                "dns_record:app.example.com": {
                    "id": "dns-old",
                    "kind": "dns_record",
                    "host": "app.example.com",
                    "service": "app",
                    "label": "web",
                    "marker": "guarden cloudflare app.example.com",
                    "owned": True,
                    "tunnel_id": "tun-1",
                    "zone": "zone-1",
                },
                "hostname_route:app.example.com": {
                    "id": "route-old",
                    "kind": "hostname_route",
                    "host": "app.example.com",
                    "service": "app",
                    "label": "web",
                    "marker": "guarden cloudflare app.example.com",
                    "owned": True,
                    "tunnel_id": "tun-1",
                },
            }
        )
        cloudflare.save_state(state)
        self.fake.apps["app-old"] = {
            "id": "app-old",
            "aud": "aud-old",
            "name": "guarden cloudflare app.example.com",
            "domain": "app.example.com",
            "type": "self_hosted",
            "session_duration": "24h",
            "policies": [{"id": "policy-1"}],
        }
        self.fake.dns["dns-old"] = {
            "id": "dns-old",
            "type": "CNAME",
            "name": "app.example.com",
            "content": "tun-1.cfargotunnel.com",
            "proxied": True,
            "comment": "guarden cloudflare app.example.com",
        }
        self.fake.routes["route-old"] = {
            "id": "route-old",
            "hostname": "app.example.com",
            "tunnel_id": "tun-1",
            "comment": "guarden cloudflare app.example.com",
        }
        self.fake.apps["foreign"] = {
            "id": "foreign",
            "domain": "other.example.com",
            "name": "someone else",
        }
        status, lines = cloudflare.apply(_cfg())
        self.assertEqual(status, cloudflare.APPLIED, lines)
        mutations = self.fake.mutations()
        self.assertEqual(
            [(call[0], call[1].split("/")[1]) for call in mutations],
            [("DELETE", "zones"), ("DELETE", "accounts"), ("DELETE", "accounts")],
        )
        self.assertIn("/dns_records/dns-old", mutations[0][1])
        self.assertIn("/access/apps/app-old", mutations[1][1])
        self.assertIn("/zerotrust/routes/hostname/route-old", mutations[2][1])
        self.assertIn("foreign", self.fake.apps)
        self.assertEqual(cloudflare.load_state().resources, {})

    def test_destroy_deletes_state_owned_in_dependency_order(self) -> None:
        state = cloudflare.State(
            resources={
                "access_app:app.example.com": {
                    "id": "app-old",
                    "app_id": "app-old",
                    "aud": "aud-old",
                    "kind": "access_app",
                    "host": "app.example.com",
                    "service": "app",
                    "label": "web",
                    "marker": "guarden cloudflare app.example.com",
                    "owned": True,
                },
                "dns_record:app.example.com": {
                    "id": "dns-old",
                    "kind": "dns_record",
                    "host": "app.example.com",
                    "service": "app",
                    "label": "web",
                    "marker": "guarden cloudflare app.example.com",
                    "owned": True,
                    "tunnel_id": "tun-1",
                    "zone": "zone-1",
                },
                "hostname_route:app.example.com": {
                    "id": "route-old",
                    "kind": "hostname_route",
                    "host": "app.example.com",
                    "service": "app",
                    "label": "web",
                    "marker": "guarden cloudflare app.example.com",
                    "owned": True,
                    "tunnel_id": "tun-1",
                },
            }
        )
        cloudflare.save_state(state)
        self.fake.apps["app-old"] = {"id": "app-old", "domain": "app.example.com"}
        self.fake.apps["foreign"] = {"id": "foreign", "domain": "other.example.com"}
        self.fake.dns["dns-old"] = {"id": "dns-old", "name": "app.example.com"}
        self.fake.routes["route-old"] = {"id": "route-old", "hostname": "app.example.com"}
        self.fake.routes["foreign"] = {"id": "foreign", "hostname": "other.example.com"}
        status, lines = cloudflare.destroy(_cfg())
        self.assertEqual(status, cloudflare.APPLIED, lines)
        mutations = self.fake.mutations()
        self.assertEqual(
            [(call[0], call[1].split("/")[1]) for call in mutations],
            [("DELETE", "zones"), ("DELETE", "accounts"), ("DELETE", "accounts")],
        )
        self.assertIn("/dns_records/dns-old", mutations[0][1])
        self.assertIn("/access/apps/app-old", mutations[1][1])
        self.assertIn("/zerotrust/routes/hostname/route-old", mutations[2][1])
        self.assertIn("foreign", self.fake.apps)
        self.assertIn("foreign", self.fake.routes)
        self.assertEqual(cloudflare.load_state().resources, {})
        status, lines = cloudflare.destroy(_cfg())
        self.assertEqual(status, cloudflare.APPLIED)
        self.assertEqual(len(self.fake.mutations()), 3)

    def test_unconfigured_account_token_zone_and_policy_return_warnings(self) -> None:
        record = _record(host="app.example.com")
        self.use_service(
            record,
            {"web": _route("web", cloudflare_value="published", access=True)},
        )
        for cfg, needle in (
            (_cfg(account=""), "account"),
            (_cfg(zone=""), "zone"),
            (_cfg(access_policy=""), "access_policy"),
        ):
            with self.subTest(needle=needle):
                status, lines = cloudflare.apply(cfg)
                self.assertEqual(status, cloudflare.UNCONFIGURED)
                self.assertTrue(any(needle in line for line in lines))
                status, lines = cloudflare.plan(cfg)
                self.assertEqual(status, cloudflare.UNCONFIGURED)
                self.assertTrue(any(needle in line for line in lines))
                if needle != "access_policy":
                    status, lines = cloudflare.check(cfg)
                    self.assertEqual(status, cloudflare.UNCONFIGURED)
                    self.assertTrue(any(needle in line for line in lines))
        self.token_path.unlink()
        status, lines = cloudflare.apply(_cfg())
        self.assertEqual(status, cloudflare.UNCONFIGURED)
        self.assertTrue(any("API token" in line for line in lines))
        status, lines = cloudflare.destroy(_cfg())
        self.assertEqual(status, cloudflare.UNCONFIGURED)
        self.assertTrue(any("API token" in line for line in lines))
        status, lines = cloudflare.check(_cfg())
        self.assertEqual(status, cloudflare.UNCONFIGURED)
        self.assertTrue(any("API token" in line for line in lines))
        self.assertEqual(self.fake.mutations(), [])

    def test_reusable_policy_verification_failure_blocks_apply(self) -> None:
        record = _record(host="app.example.com")
        self.use_service(
            record,
            {"web": _route("web", cloudflare_value="published", access=True)},
        )
        self.fake.policies.clear()
        cfg = _cfg()
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.FAILED)
        self.assertTrue(any("reusable Access policy" in line for line in lines))
        self.assertEqual(self.fake.mutations(), [])
        status, lines = cloudflare.plan(cfg)
        self.assertEqual(status, cloudflare.FAILED)
        self.assertEqual(self.fake.mutations(), [])

    def test_private_hostname_route_resumes_after_api_failure(self) -> None:
        record = _record()
        self.use_service(record, {"web": _route("web", cloudflare_value="private")})
        cfg = _cfg()
        self.fake.fail_on = ("POST", "/zerotrust/routes/hostname")
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.FAILED)
        self.assertTrue(any("would not create hostname_route" in line for line in lines))
        self.assertEqual(len(self.fake.routes), 0)
        state = cloudflare.load_state()
        self.assertEqual(set(state.resources), set())
        self.fake.fail_on = None
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.APPLIED, lines)
        self.assertEqual(len(self.fake.routes), 1)
        state = cloudflare.load_state()
        self.assertEqual(set(state.resources), {"hostname_route:staging.dailydose"})
        route_posts = [
            call
            for call in self.fake.calls
            if call[0] == "POST" and "/zerotrust/routes/hostname" in call[1]
        ]
        self.assertEqual(len(route_posts), 2)

    def test_private_apply_needs_no_zone_access_team_or_gateway_prereq(self) -> None:
        record = _record()
        self.use_service(record, {"web": _route("web", cloudflare_value="private")})
        cfg = _cfg(
            zone="",
            zone_name="",
            access_policy="",
            team_name="",
            gateway_passthrough=False,
            gateway_policy=False,
        )
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.APPLIED, lines)
        self.assertFalse(any("gateway_passthrough" in line for line in lines))
        mutations = self.fake.mutations()
        self.assertEqual(len(mutations), 1)
        self.assertIn("/zerotrust/routes/hostname", mutations[0][1])
        status, lines = cloudflare.plan(cfg)
        self.assertEqual(status, cloudflare.PLANNED, lines)

    def test_published_public_access_request_raises_and_check_reports_drift(self) -> None:
        record = _record(host="app.example.com", approval="published-public")
        self.use_service(
            record,
            {"web": _route("web", cloudflare_value="published", access=True)},
        )
        cfg = _cfg()
        with self.assertRaises(errors.GuardenError) as caught:
            cloudflare.desired(cfg)
        self.assertIn("published-public", str(caught.exception))
        with self.assertRaises(errors.GuardenError) as caught:
            cloudflare.apply(cfg)
        self.assertIn("published-public", str(caught.exception))
        status, lines = cloudflare.check(cfg)
        self.assertEqual(status, cloudflare.DRIFT)
        self.assertTrue(any("published-public" in line for line in lines))
        self.assertEqual(self.fake.mutations(), [])

    def test_apply_refuses_missing_team_name_before_mutations(self) -> None:
        record = _record(host="app.example.com")
        self.use_service(
            record,
            {"web": _route("web", cloudflare_value="published", access=True)},
        )
        status, lines = cloudflare.apply(_cfg(team_name=""))
        self.assertEqual(status, cloudflare.FAILED)
        self.assertTrue(any("team_name" in line for line in lines))
        self.assertEqual(self.fake.mutations(), [])
        self.assertFalse(paths.CLOUDFLARE_STATE.is_file())

    def test_apply_refuses_virtual_network_before_mutations(self) -> None:
        record = _record()
        self.use_service(record, {"web": _route("web", cloudflare_value="private")})
        status, lines = cloudflare.apply(_cfg(virtual_network="vnet-2"))
        self.assertEqual(status, cloudflare.FAILED)
        self.assertTrue(any("virtual_network" in line for line in lines))
        self.assertEqual(self.fake.mutations(), [])

    def test_apply_prunes_when_route_class_is_removed(self) -> None:
        record = _record()
        routes = {"web": _route("web", cloudflare_value="private")}
        self.use_service(record, routes)
        cfg = _cfg()
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.APPLIED, lines)
        self.assertIn("hostname_route:staging.dailydose", cloudflare.load_state().resources)
        routes["web"] = _route("web", cloudflare_value="none")
        status, lines = cloudflare.apply(cfg)
        self.assertEqual(status, cloudflare.APPLIED, lines)
        self.assertTrue(any("deleted hostname_route" in line for line in lines))
        self.assertEqual(cloudflare.load_state().resources, {})
        self.assertEqual(self.fake.routes, {})

    def test_unreadable_manifest_is_an_issue_and_never_prunes_the_service(self) -> None:
        record = _record()
        record.route_hosts = {"web": "staging.dailydose"}
        state = cloudflare.State(
            resources={
                "hostname_route:staging.dailydose": {
                    "id": "route-old",
                    "kind": "hostname_route",
                    "host": "staging.dailydose",
                    "service": "app",
                    "label": "web",
                    "marker": "guarden cloudflare staging.dailydose",
                    "owned": True,
                    "tunnel_id": "tun-1",
                }
            }
        )
        cloudflare.save_state(state)
        self.fake.routes["route-old"] = {
            "id": "route-old",
            "hostname": "staging.dailydose",
            "tunnel_id": "tun-1",
            "comment": "guarden cloudflare staging.dailydose",
        }
        with (
            mock.patch.object(cloudflare.registry, "names", return_value=["app"]),
            mock.patch.object(cloudflare.registry, "load", return_value=record),
            mock.patch.object(
                cloudflare,
                "_record_routes",
                side_effect=errors.GuardenError("the manifest could not be parsed"),
            ),
        ):
            with self.assertRaises(errors.GuardenError) as caught:
                cloudflare.apply(_cfg())
            self.assertIn("could not be parsed", str(caught.exception))
            self.assertEqual(self.fake.mutations(), [])
            self.assertIn("route-old", self.fake.routes)
            self.assertIn(
                "hostname_route:staging.dailydose", cloudflare.load_state().resources
            )
            status, lines = cloudflare.check(_cfg())
            self.assertEqual(status, cloudflare.DRIFT)
            self.assertTrue(any("could not be parsed" in line for line in lines))

    def test_missing_route_label_emits_issue_and_never_prunes_the_service(self) -> None:
        record = _record()
        record.route_hosts = {
            "web": "staging.dailydose",
            "orphan": "orphan.example.com",
        }
        routes = {"web": _route("web", cloudflare_value="private")}
        with (
            mock.patch.object(cloudflare.registry, "names", return_value=["app"]),
            mock.patch.object(cloudflare.registry, "load", return_value=record),
            mock.patch.object(cloudflare, "_record_routes", return_value=routes),
        ):
            with self.assertRaises(errors.GuardenError) as caught:
                cloudflare.desired(_cfg())
            self.assertIn("orphan", str(caught.exception))
            self.assertIn("manifest has no route", str(caught.exception))
            status, lines = cloudflare.check(_cfg())
            self.assertEqual(status, cloudflare.DRIFT)
            self.assertTrue(any("orphan" in line for line in lines))

    def test_apply_prunes_when_deployed_record_is_removed(self) -> None:
        record = _record()
        records = {"app": record}
        routes = {"web": _route("web", cloudflare_value="private")}
        with (
            mock.patch.object(
                cloudflare.registry, "names", side_effect=lambda: list(records)
            ),
            mock.patch.object(
                cloudflare.registry, "load", side_effect=lambda name: records.get(name)
            ),
            mock.patch.object(cloudflare, "_record_routes", return_value=routes),
        ):
            cfg = _cfg()
            status, lines = cloudflare.apply(cfg)
            self.assertEqual(status, cloudflare.APPLIED, lines)
            self.assertIn(
                "hostname_route:staging.dailydose", cloudflare.load_state().resources
            )
            records.clear()
            status, lines = cloudflare.apply(cfg)
            self.assertEqual(status, cloudflare.APPLIED, lines)
            self.assertTrue(any("deleted hostname_route" in line for line in lines))
            self.assertEqual(cloudflare.load_state().resources, {})
            self.assertEqual(self.fake.routes, {})

    def test_apply_acquires_cloudflare_lock(self) -> None:
        calls = []

        @contextmanager
        def fake_lock(*names):
            calls.append(names)
            yield

        with mock.patch.object(cloudflare.conf, "lock", fake_lock):
            status, lines = cloudflare.apply(_cfg())
        self.assertEqual(status, cloudflare.APPLIED, lines)
        self.assertEqual(calls, [("cloudflare",)])
        self.assertFalse((self.locks / "cloudflare.lock").exists())
        status, lines = cloudflare.apply(_cfg())
        self.assertEqual(status, cloudflare.APPLIED, lines)
        self.assertTrue((self.locks / "cloudflare.lock").exists())




class PaginationTest(unittest.TestCase):
    def test_lists_follow_result_info_pages(self):
        pages = [
            {
                "result": [{"id": "a", "name": "a.example.com"}],
                "result_info": {"page": 1, "per_page": 1, "total_pages": 2},
            },
            {
                "result": [{"id": "b", "name": "b.example.com"}],
                "result_info": {"page": 2, "per_page": 1, "total_pages": 2},
            },
        ]
        with mock.patch.object(cloudflare, "_call_document", side_effect=pages) as call:
            items = cloudflare._list_dns_records("zone-1")
        self.assertEqual([item["id"] for item in items], ["a", "b"])
        self.assertEqual(call.call_count, 2)


class ZoneAndSecurityTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = pathlib.Path(self.directory.name)
        self.token_path = self.root / "cloudflare.api-token"
        self.token_path.write_text("secret-token\n", encoding="utf-8")
        self.token_path.chmod(0o600)
        patchers = [
            mock.patch.object(paths, "CLOUDFLARE_TOKEN", self.token_path),
            mock.patch.object(paths, "CLOUDFLARE", self.root / "cloudflare"),
            mock.patch.object(paths, "CLOUDFLARE_STATE", self.root / "state.toml"),
            mock.patch.object(paths, "LOCKS", self.root / "locks"),
            mock.patch.object(cloudflare, "_owner", return_value=(0, 0)),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_token_mode_symlink_and_owner_are_enforced(self):
        self.assertEqual(cloudflare.token(), "secret-token")
        self.token_path.chmod(0o644)
        with self.assertRaises(errors.GuardenError):
            cloudflare.token()
        self.token_path.chmod(0o600)
        with mock.patch.object(cloudflare.os, "geteuid", return_value=0):
            with self.assertRaises(errors.GuardenError):
                cloudflare.token()
        link = self.root / "link-token"
        link.symlink_to(self.token_path)
        with mock.patch.object(paths, "CLOUDFLARE_TOKEN", link):
            with self.assertRaises(errors.GuardenError):
                cloudflare.token()

    def test_zone_metadata_and_host_suffix_are_enforced(self):
        resource = cloudflare.Resource(
            kind=cloudflare.DNS_RECORD,
            host="app.example.com",
            service="app",
            label="web",
            marker=cloudflare.ownership_marker("app.example.com"),
            tunnel_id="tun-1",
            route_class="published",
        )
        config = _cfg()
        fake = FakeCloudflare("secret-token")
        fake.zone_metadata = {"id": "zone-1", "name": "example.com", "status": "active"}
        with mock.patch.object(cloudflare, "_call", return_value=dict(fake.zone_metadata)):
            status, line = cloudflare._zone_check(config, [resource])
            self.assertIsNone(status)
        fake.zone_metadata = {"id": "zone-1", "name": "example.com", "status": "disabled"}
        with mock.patch.object(cloudflare, "_call", return_value=dict(fake.zone_metadata)):
            status, line = cloudflare._zone_check(config, [resource])
            self.assertEqual(status, cloudflare.FAILED)
            self.assertIn("not active", line)
        fake.zone_metadata = {"id": "zone-1", "name": "other.example", "status": "active"}
        with mock.patch.object(cloudflare, "_call", return_value=dict(fake.zone_metadata)):
            status, line = cloudflare._zone_check(config, [resource])
            self.assertEqual(status, cloudflare.FAILED)
            self.assertIn("does not match", line)
        with mock.patch.object(cloudflare, "_call", return_value=dict(fake.zone_metadata)):
            status, line = cloudflare._zone_check(_cfg(zone_name="other.example"), [resource])
            self.assertEqual(status, cloudflare.FAILED)
            self.assertIn("outside", line)
        outside = cloudflare.Resource(
            kind=cloudflare.DNS_RECORD,
            host="app.other.example",
            service="app",
            label="web",
            marker=cloudflare.ownership_marker("app.other.example"),
            tunnel_id="tun-1",
            route_class="published",
        )
        fake.zone_metadata = {"id": "zone-1", "name": "example.com", "status": "active"}
        with mock.patch.object(cloudflare, "_call", return_value=dict(fake.zone_metadata)):
            status, line = cloudflare._zone_check(config, [outside])
            self.assertEqual(status, cloudflare.FAILED)
            self.assertIn("outside", line)

    def test_access_destinations_shape_is_matched(self):
        self.assertEqual(
            cloudflare._remote_host_entry(
                {
                    "destinations": [
                        {"type": "public", "uri": "app.example.com"}
                    ]
                },
                cloudflare.ACCESS_APP,
            ),
            "app.example.com",
        )
        self.assertEqual(
            cloudflare._remote_host_entry(
                {"domain": "App.Example.COM"}, cloudflare.ACCESS_APP
            ),
            "app.example.com",
        )

    def test_team_name_and_virtual_network_preconditions(self):
        published_access = cloudflare.Resource(
            kind=cloudflare.ACCESS_APP,
            host="app.example.com",
            service="app",
            label="web",
            marker=cloudflare.ownership_marker("app.example.com"),
            tunnel_id="tun-1",
            route_class="published",
        )
        self.assertIsNotNone(cloudflare._team_name_refusal(_cfg(team_name=""), [published_access]))
        hostname_route = cloudflare.Resource(
            kind=cloudflare.HOSTNAME_ROUTE,
            host="app.internal",
            service="app",
            label="web",
            marker=cloudflare.ownership_marker("app.internal"),
            tunnel_id="tun-1",
            route_class="private",
        )
        self.assertEqual(cloudflare._virtual_network_refusal(_cfg(), [hostname_route]), (None, None))
        status, line = cloudflare._virtual_network_refusal(_cfg(virtual_network="vnet-2"), [hostname_route])
        self.assertEqual(status, cloudflare.FAILED)
        self.assertIn("virtual_network", line)


if __name__ == "__main__":
    unittest.main()
