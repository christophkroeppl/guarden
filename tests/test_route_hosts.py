"""Route base-host validation and track-prefix allocation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from guarden import errors, manifest, names, render, service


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
