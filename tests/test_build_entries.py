"""A repository's `build:` entries: one recipe per container, confined."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from guarden import errors, manifest, render


def _read(text: str) -> manifest.Manifest:
    directory = tempfile.TemporaryDirectory()
    path = Path(directory.name) / "service.yml"
    path.write_text(text, encoding="utf-8")
    try:
        return manifest.read(path)
    finally:
        directory.cleanup()


class BuildEntryTest(unittest.TestCase):
    def test_a_build_entry_parses(self) -> None:
        document = _read(
            "units: compose.yaml\n"
            "build:\n"
            "  - container: web\n"
            "    image: localhost/app-web:latest\n"
            "    context: .\n"
            "    dockerfile: apps/web/Containerfile\n"
            "    args:\n"
            "      MARKET: dachl\n"
        )
        entry = document.build[0]
        self.assertEqual(entry.container, "web")
        self.assertEqual(entry.image, "localhost/app-web:latest")
        self.assertEqual(entry.dockerfile, "apps/web/Containerfile")
        self.assertEqual(entry.args, {"MARKET": "dachl"})

    def test_context_and_dockerfile_default(self) -> None:
        document = _read(
            "units: compose.yaml\n"
            "build:\n"
            "  - container: web\n"
            "    image: localhost/app-web:latest\n"
        )
        self.assertEqual(document.build[0].context, ".")
        self.assertEqual(document.build[0].dockerfile, "Containerfile")

    def test_an_absolute_or_climbing_path_is_refused(self) -> None:
        for context in ("/etc", "../outside"):
            with self.subTest(context=context):
                with self.assertRaises(errors.GuardenError):
                    _read(
                        "units: compose.yaml\n"
                        "build:\n"
                        "  - container: web\n"
                        "    image: localhost/app-web:latest\n"
                        f"    context: {context}\n"
                    )

    def test_two_recipes_for_one_container_are_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            _read(
                "units: compose.yaml\n"
                "build:\n"
                "  - container: web\n    image: localhost/a:latest\n"
                "  - container: web\n    image: localhost/b:latest\n"
            )

    def test_two_containers_may_not_share_an_image(self) -> None:
        with self.assertRaises(errors.GuardenError):
            _read(
                "units: compose.yaml\n"
                "build:\n"
                "  - container: web\n    image: localhost/app:latest\n"
                "  - container: api\n    image: localhost/app:latest\n"
            )

    def test_args_must_be_strings(self) -> None:
        with self.assertRaises(errors.GuardenError):
            _read(
                "units: compose.yaml\n"
                "build:\n"
                "  - container: web\n"
                "    image: localhost/app-web:latest\n"
                "    args:\n"
                "      MARKET: 3\n"
            )

    def test_the_dump_keeps_the_entry(self) -> None:
        document = _read(
            "units: compose.yaml\n"
            "build:\n"
            "  - container: web\n"
            "    image: localhost/app-web:latest\n"
            "    dockerfile: apps/web/Containerfile\n"
            "    args: { MARKET: dachl }\n"
        )
        dumped = manifest._dump(document)
        self.assertIn("build:", dumped)
        self.assertIn("apps/web/Containerfile", dumped)
        self.assertIn("MARKET: dachl", dumped)


class ManifestSelectionTest(unittest.TestCase):
    def test_the_tracks_own_manifest_wins(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "compose.yaml").write_text(
                "services:\n  web:\n    image: localhost/app:latest\n", encoding="utf-8"
            )
            (root / ".guarden").mkdir()
            (root / ".guarden" / "service.yml").write_text(
                "project: base\nunits: compose.yaml\n", encoding="utf-8"
            )
            (root / ".guarden" / "service.preview.yml").write_text(
                "project: preview\nunits: compose.yaml\n", encoding="utf-8"
            )
            self.assertEqual(render.load_manifest(root, "preview").project, "preview")
            self.assertEqual(render.load_manifest(root, "staging").project, "base")

    def test_load_manifest_substitutes_domain_into_route_host(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".guarden").mkdir()
            (root / ".guarden" / "service.yml").write_text(
                "project: base\n"
                "units: .guarden/quadlet/\n"
                "routes:\n"
                "  - container: web\n"
                "    port: 3000\n"
                "    host: web.${domain}\n",
                encoding="utf-8",
            )
            document = render.load_manifest(root, domain="example.com")
            self.assertEqual(document.routes[0].host, "web.example.com")
            with self.assertRaises(errors.GuardenError) as caught:
                render.load_manifest(root)
            self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
            self.assertIn("web", str(caught.exception))
            self.assertIn("[host] domain", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
