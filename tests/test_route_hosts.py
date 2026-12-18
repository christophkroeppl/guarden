"""Route base-host validation and track-prefix allocation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from guarden import errors, manifest, service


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
        for host in ("staging.example.com", "preview.example.com"):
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
                self.assertIn("host_prefix", str(caught.exception))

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


if __name__ == "__main__":
    unittest.main()
