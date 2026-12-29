"""Repository YAML is bounded, and host files decode as UTF-8 or exit 1."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from guarden import compose, conf, edgeconf, errors, firewall, manifest, paths


def _bomb(levels: int, fanout: int) -> str:
    lines = []
    previous = None
    for index in range(levels):
        name = chr(ord("a") + index)
        if previous is None:
            body = ",".join(['"lol"'] * fanout)
        else:
            body = ",".join([f"*{previous}"] * fanout)
        lines.append(f"{name}: &{name} [{body}]")
        previous = name
    lines.append(f"state: [*{previous}]")
    return "\n".join(lines) + "\n"


class YamlExpansionTest(unittest.TestCase):
    def test_a_nested_alias_bomb_is_refused_fast(self) -> None:
        text = _bomb(8, 9)
        self.assertLess(len(text.encode()), 1024)
        started = time.process_time()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "service.yml"
            path.write_text(text, encoding="utf-8")
            with self.assertRaises(errors.GuardenError) as caught:
                manifest.read(path)
        self.assertLess(time.process_time() - started, 2)
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("expands past", caught.exception.message)
        self.assertNotIn("lol", caught.exception.message)

    def test_a_merge_key_bomb_is_refused_before_construction(self) -> None:
        lines = ["a0: &a0 {k: v}"]
        for level in range(1, 10):
            merged = ", ".join([f"*a{level - 1}"] * 9)
            lines.append(f"a{level}: &a{level} {{<<: [{merged}]}}")
        lines.append("state: [*a9]")
        text = "\n".join(lines) + "\n"
        started = time.process_time()
        with self.assertRaises(errors.GuardenError) as caught:
            manifest.load_yaml(text, "the manifest test")
        self.assertLess(time.process_time() - started, 2)
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("expands past", caught.exception.message)

    def test_a_self_referencing_alias_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            manifest.load_yaml("a: &x {self: *x}\n", "the manifest test")
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("nest recursively", caught.exception.message)

    def test_an_ordinary_alias_still_loads(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "compose.yaml"
            path.write_text(
                "x-common: &c\n  image: example:latest\n"
                "services:\n  web:\n    <<: *c\n",
                encoding="utf-8",
            )
            document = compose.document(path)
        self.assertEqual(document["services"]["web"]["image"], "example:latest")

    def test_has_domain_placeholder_survives_unparseable_text(self) -> None:
        started = time.process_time()
        self.assertFalse(manifest.has_domain_placeholder("[" * 5000, Path("x")))
        self.assertTrue(
            manifest.has_domain_placeholder(
                "[" * 5000 + manifest.DOMAIN_PLACEHOLDER, Path("x")
            )
        )
        self.assertLess(time.process_time() - started, 10)

    def test_a_manifest_that_is_not_utf8_is_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "service.yml"
            path.write_bytes(b"\xff\xfe state: [")
            with self.assertRaises(errors.GuardenError) as caught:
                manifest.read(path)
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("is not UTF-8", caught.exception.message)


class HostFileDecodeTest(unittest.TestCase):
    def _bad_file(self, directory: str) -> Path:
        path = Path(directory) / "bad.conf"
        path.write_bytes(b"\xff\xfe not utf-8")
        return path

    def test_a_toml_file_that_is_not_utf8_is_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._bad_file(directory)
            with self.assertRaises(errors.GuardenError) as caught:
                conf.read_toml(path)
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn(str(path), caught.exception.message)

    def test_the_auth_marker_that_is_not_utf8_is_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._bad_file(directory)
            with mock.patch.object(edgeconf, "MARKER", path):
                with self.assertRaises(errors.GuardenError) as caught:
                    edgeconf.read_marker()
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn(str(path), caught.exception.message)

    def test_the_cloudflare_ranges_that_are_not_utf8_are_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._bad_file(directory)
            with mock.patch.object(paths, "CLOUDFLARE_IPS", path):
                with self.assertRaises(errors.GuardenError) as caught:
                    firewall._cloudflare_ranges()
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn(str(path), caught.exception.message)


if __name__ == "__main__":
    unittest.main()
