"""Per-environment manifest selection (Option B)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from guarden import apps, errors, service


class ManifestEnvSelectionTest(unittest.TestCase):
    def _tree(self, files):
        d = Path(tempfile.mkdtemp())
        root = d / "myapp"
        (root / ".guarden").mkdir(parents=True)
        for name, body in files.items():
            (root / ".guarden" / name).write_text(body)
        return d, root

    def test_base_manifest_used_when_no_env_specific(self):
        d, root = self._tree({"service.yml": "project: myapp\n"})
        self.assertEqual(service._manifest_in(root, "staging"), root / ".guarden" / "service.yml")
        self.assertEqual([a.name for a in apps.discover(d, "staging")], ["myapp"])

    def test_env_suffix_form_selected_for_matching_env(self):
        d, root = self._tree(
            {
                "service.yml": "project: myapp\n",
                "service.staging.yml": "project: myapp\nunits: compose.yaml\n",
            }
        )
        selected = service._manifest_in(root, "staging")
        self.assertEqual(selected, root / ".guarden" / "service.staging.yml")
        self.assertEqual(
            service._manifest_in(root, "production"), root / ".guarden" / "service.yml"
        )

    def test_env_prefix_form_selected_for_matching_env(self):
        d, root = self._tree(
            {
                "service.yml": "project: myapp\n",
                "staging.service.yml": "project: myapp\nunits: compose.yaml\n",
            }
        )
        selected = service._manifest_in(root, "staging")
        self.assertEqual(selected, root / ".guarden" / "staging.service.yml")

    def test_discover_prefers_env_specific_for_matching_env(self):
        d, root = self._tree(
            {
                "service.yml": "project: myapp\n",
                "service.staging.yml": "project: myapp\nunits: compose.yaml\n",
            }
        )
        apps_found = apps.discover(d, "staging")
        self.assertEqual(len(apps_found), 1)

    def test_env_specific_only_tree_discovered(self):
        d, root = self._tree({"service.staging.yml": "project: myapp\n"})
        self.assertEqual([a.name for a in apps.discover(d, "staging")], ["myapp"])
        self.assertEqual([a.name for a in apps.discover(d)], [])

    def test_no_duplicate_app_when_both_manifests_present(self):
        d, root = self._tree(
            {"service.yml": "project: myapp\n", "service.staging.yml": "project: myapp\n"}
        )
        self.assertEqual(len(apps.discover(d, "staging")), 1)

    def test_multi_app_placeholder_manifests_are_read_with_domain(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("web", "api"):
                manifest_dir = root / "apps" / name / ".guarden"
                manifest_dir.mkdir(parents=True)
                (manifest_dir / "service.yml").write_text(
                    "project: shop\n"
                    "units: .guarden/quadlet/\n"
                    "grouping: one-service-per-app\n"
                    "routes:\n"
                    f"  - container: {name}\n"
                    "    port: 3000\n"
                    f"    host: {name}.${{domain}}\n",
                    encoding="utf-8",
                )
            discovered = apps.discover(root, "production", domain="example.com")
            self.assertEqual([app.name for app in discovered], ["api", "web"])
            self.assertTrue(
                all(app.grouping == "one-service-per-app" for app in discovered)
            )
            self.assertEqual(
                apps.resolve(root, "web", domain="example.com").name, "web"
            )
            with self.assertRaises(errors.GuardenError) as caught:
                apps.discover(root, "production")
            self.assertIn("[host] domain", str(caught.exception))


if __name__ == "__main__":
    unittest.main()