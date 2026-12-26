"""Route base-host validation and track-prefix allocation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import errors, manifest, names, paths, render, service


def _routes(hosts: list[str]):
    return manifest._routes(
        [
            {"container": f"c{index}", "port": 3000 + index, "host": host}
            for index, host in enumerate(hosts)
        ],
        Path(tempfile.mkdtemp()) / "service.yml",
    )


class BaseHostValidationTest(unittest.TestCase):
    def test_valid_base_hosts(self) -> None:
        routes = _routes(
            ["example.com", "test.guarden", "api.klimatit", "supplements", "web"]
        )
        self.assertEqual(
            [route.host for route in routes],
            ["example.com", "test.guarden", "api.klimatit", "supplements", "web"],
        )

    def test_invalid_base_hosts_are_refused(self) -> None:
        for host in (
            "",
            "*.example.com",
            "example.com:80",
            "a..b",
            ".example.com",
            "example.com.",
            "example.com\n",
            "exa`mple.com",
            "example.com && Host(`x`)",
            "Example.com",
            "example.com/path",
        ):
            with self.subTest(host=host):
                with self.assertRaises(errors.GuardenError):
                    _routes([host])


class TrackPrefixValidationTest(unittest.TestCase):
    def config(self):
        return SimpleNamespace(
            tracks=(
                SimpleNamespace(name="production", host_prefix=""),
                SimpleNamespace(name="staging", host_prefix="staging."),
                SimpleNamespace(name="preview", host_prefix="preview."),
            )
        )

    def test_base_host_may_not_start_with_a_configured_track_prefix(self) -> None:
        for host, prefix in (
            ("staging.example.com", "staging."),
            ("preview.example.com", "preview."),
        ):
            with self.subTest(host=host):
                with self.assertRaises(errors.GuardenError) as caught:
                    service._check_base_host_prefixes(
                        "app-production",
                        manifest.Manifest(
                            source=Path("/tmp/service.yml"),
                            project="app",
                            units=None,
                            routes=_routes([host]),
                        ),
                        self.config(),
                    )
                self.assertIn(host, str(caught.exception))
                self.assertIn(prefix, str(caught.exception))

    def test_base_host_starting_with_track_name_but_not_prefix_is_accepted(self) -> None:
        service._check_base_host_prefixes(
            "app-production",
            manifest.Manifest(
                source=Path("/tmp/service.yml"),
                project="app",
                units=None,
                routes=_routes(["staging2.example.com"]),
            ),
            self.config(),
        )

    def test_plain_base_host_passes_prefix_validation(self) -> None:
        service._check_base_host_prefixes(
            "app-production",
            manifest.Manifest(
                source=Path("/tmp/service.yml"),
                project="app",
                units=None,
                routes=_routes(["example.com"]),
            ),
            self.config(),
        )


class DomainPlaceholderTest(unittest.TestCase):
    def test_name_domain_is_substituted_before_validation(self) -> None:
        routes = manifest._routes(
            [
                {
                    "container": "web",
                    "port": 3000,
                    "host": "name.${domain}",
                }
            ],
            Path("/tmp/service.yml"),
            domain="example.com",
        )
        self.assertEqual(routes[0].host, "name.example.com")

    def test_empty_domain_is_refused_naming_route_and_key(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            manifest._routes(
                [{"container": "web", "port": 3000, "host": "name.${domain}"}],
                Path("/tmp/service.yml"),
                domain="",
            )
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        message = str(caught.exception)
        self.assertIn("web", message)
        self.assertIn("name.${domain}", message)
        self.assertIn("[host] domain", message)

    def test_unknown_placeholder_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            manifest._routes(
                [{"container": "web", "port": 3000, "host": "name.${other}"}],
                Path("/tmp/service.yml"),
                domain="example.com",
            )
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("${other}", str(caught.exception))
        self.assertIn("${domain}", str(caught.exception))

    def test_substituted_result_is_validated(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            manifest._routes(
                [{"container": "web", "port": 3000, "host": "name.${domain}"}],
                Path("/tmp/service.yml"),
                domain="Example.COM",
            )
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("base host", str(caught.exception))

    def test_placeholder_never_reaches_registry_or_render(self) -> None:
        routes = manifest._routes(
            [{"container": "web", "port": 3000, "host": "name.${domain}"}],
            Path("/tmp/service.yml"),
            domain="example.com",
        )
        record = SimpleNamespace(
            service="app-production", route_hosts={}, route_destinations={}
        )
        with mock.patch.object(service, "_others", return_value=[]):
            service.claim_route_hosts(
                record,
                SimpleNamespace(host_prefix="staging."),
                {"name.example.com": "tunnel"},
                config=SimpleNamespace(
                    tunnel_domain="",
                    edge=SimpleNamespace(dashboard="off"),
                ),
            )
        self.assertEqual(record.route_hosts, {"name.example.com": "staging.name.example.com"})
        document = manifest.Manifest(
            source=Path("/tmp/service.yml"),
            project="app",
            units=None,
            routes=routes,
        )
        context = SimpleNamespace(
            service="app-production",
            record=SimpleNamespace(
                route_hosts=record.route_hosts,
                route_destinations={"name.example.com": "tunnel"},
                exposure=None,
                project="app",
                basicauth=False,
            ),
            track=SimpleNamespace(name="production", expose=""),
            config=SimpleNamespace(modules=()),
            instance_ref=lambda: "",
        )
        output = render._routes(document, context, {"web": (20001, 3000)})
        self.assertIn("name.example.com", output)
        self.assertIn("staging.name.example.com", output)
        self.assertNotIn("${domain}", output)


class HomeManifestResolutionTest(unittest.TestCase):
    def setUp(self):
        services = mock.patch.object(paths, "SERVICES", Path(tempfile.gettempdir()))
        services.start()
        self.addCleanup(services.stop)

    def test_multi_app_and_non_active_env_manifests_are_resolved(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            files = {
                "apps/web/.guarden/service.yml": "web",
                "apps/api/.guarden/service.yml": "api",
                "apps/web/.guarden/service.preview.yml": "preview",
            }
            for relative, name in files.items():
                path = home / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    "project: shop\n"
                    "units: .guarden/quadlet/\n"
                    "routes:\n"
                    "  - container: web\n"
                    "    port: 3000\n"
                    f"    host: {name}.${{domain}}\n",
                    encoding="utf-8",
                )
            service._resolve_home_manifests(home, "example.com")
            for relative, name in files.items():
                text = (home / relative).read_text(encoding="utf-8")
                self.assertIn(f"host: {name}.example.com", text)
                self.assertNotIn("${domain}", text)

    def test_home_refuses_a_remaining_domain_placeholder(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            path = home / ".guarden" / "service.preview.yml"
            path.parent.mkdir()
            path.write_text("value: ${domain}\n", encoding="utf-8")
            with self.assertRaises(errors.GuardenError) as caught:
                service._resolve_home_manifests(home, "example.com")
            self.assertIn("still contains ${domain}", str(caught.exception))

    def test_home_keeps_a_domain_placeholder_in_a_comment(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            path = home / ".guarden" / "service.yml"
            path.parent.mkdir()
            path.write_text(
                "# keep ${domain}\n"
                "project: app\n"
                "units: .guarden/quadlet/\n"
                "routes:\n"
                "  - container: web\n"
                "    port: 3000\n"
                "    host: web.${domain}\n",
                encoding="utf-8",
            )
            service._resolve_home_manifests(home, "example.com")
            text = path.read_text(encoding="utf-8")
            self.assertIn("# keep ${domain}", text)
            self.assertIn("host: web.example.com", text)

    def test_home_ignores_a_widget_yml_domain_literal(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            manifest_path = home / ".guarden" / "service.yml"
            manifest_path.parent.mkdir(parents=True)
            manifest_path.write_text(
                "project: app\n"
                "units: .guarden/quadlet/\n"
                "routes:\n"
                "  - container: web\n"
                "    port: 3000\n"
                "    host: web.${domain}\n",
                encoding="utf-8",
            )
            widget_path = home / ".guarden" / "widgets" / "card.yml"
            widget_path.parent.mkdir(parents=True)
            widget_path.write_text("name: ${domain}\n", encoding="utf-8")
            service._resolve_home_manifests(home, "example.com")
            self.assertIn("host: web.example.com", manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(widget_path.read_text(encoding="utf-8"), "name: ${domain}\n")

    def test_route_host_substitution_preserves_comments_and_other_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".guarden" / "service.yml"
            path.parent.mkdir()
            path.write_text(
                "# keep ${domain} in this comment\n"
                "project: app\n"
                "units: .guarden/quadlet/\n"
                "routes:\n"
                "  - container: web\n"
                "    port: 3000\n"
                "    host: web.${domain}  # ${domain} inline stays\n",
                encoding="utf-8",
            )
            service._resolve_manifest_domain(path, "example.com")
            text = path.read_text(encoding="utf-8")
            self.assertIn("# keep ${domain} in this comment", text)
            self.assertIn("host: web.example.com  # ${domain} inline stays", text)
            self.assertNotIn("host: web.${domain}", text)

    def test_symlinked_manifest_is_refused_and_target_is_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target.yml"
            target.write_text(
                "routes:\n"
                "  - container: web\n"
                "    port: 3000\n"
                "    host: web.${domain}\n",
                encoding="utf-8",
            )
            link = root / "service.yml"
            link.symlink_to(target)
            with self.assertRaises(errors.GuardenError) as caught:
                service._resolve_manifest_domain(link, "example.com")
            self.assertIn("symbolic link", str(caught.exception))
            self.assertIn("${domain}", target.read_text(encoding="utf-8"))
            self.assertTrue(link.is_symlink())


class RefMatcherCharacterValidationTest(unittest.TestCase):
    def test_matcher_breaking_characters_are_refused_naming_ref_and_character(self) -> None:
        for ref, character, kind in (
            ("feature`x", "`", "backtick"),
            ("feature\\x", "\\", "backslash"),
            ('feature"x', '"', "double quote"),
            ("feature\nx", "\n", "control character"),
            ("feature\tx", "\t", "control character"),
        ):
            with self.subTest(ref=ref):
                with self.assertRaises(errors.GuardenError) as caught:
                    names.validate_ref_for_matcher(ref)
                self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
                self.assertIn(repr(ref), str(caught.exception))
                self.assertIn(repr(character), str(caught.exception))
                self.assertIn(kind, str(caught.exception))

    def test_ordinary_branch_refs_are_accepted(self) -> None:
        for ref in ("feature/x", "feature-x", "release/v1.2", "."):
            with self.subTest(ref=ref):
                names.validate_ref_for_matcher(ref)


class RenderRoutesAllocationTest(unittest.TestCase):
    def test_route_without_allocated_host_is_refused(self) -> None:
        document = manifest.Manifest(
            source=Path("/tmp/service.yml"),
            project="app",
            units=None,
            routes=_routes(["example.com"]),
        )
        context = SimpleNamespace(
            service="app-staging",
            record=SimpleNamespace(
                route_hosts={},
                route_destinations={},
                exposure=None,
                project="app",
                basicauth=False,
            ),
            track=SimpleNamespace(name="staging", expose=""),
            config=SimpleNamespace(modules=()),
            instance_ref=lambda: "",
        )
        with self.assertRaises(errors.GuardenError) as caught:
            render._routes(document, context, {})
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn("redeploy the service", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
