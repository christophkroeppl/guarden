"""The module-only trust gate for generated systemd user units."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import paths, render


def _source(origin: Path) -> SimpleNamespace:
    return SimpleNamespace(kind="quadlet", origin=origin)


class ModuleUserUnitsTest(unittest.TestCase):
    def _tree(self, root: Path, module: str, service: str) -> tuple[Path, Path]:
        module_dir = root / module
        service_dir = module_dir / service
        quadlet = service_dir / ".guarden" / "quadlet"
        quadlet.mkdir(parents=True)
        (module_dir / "module.toml").write_text(
            f'name = "{module}"\n', encoding="utf-8"
        )
        (quadlet / "restart.path").write_text(
            "[Path]\nPathChanged=/run/guarden/${domain}\n", encoding="utf-8"
        )
        (quadlet / "restart.service").write_text(
            "[Service]\nType=oneshot\nExecStart=/bin/true\n", encoding="utf-8"
        )
        (quadlet / "app.container").write_text(
            "[Container]\nImage=example.invalid/app:1\n", encoding="utf-8"
        )
        return service_dir, quadlet

    def test_module_source_emits_its_user_units(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            modules = Path(temp) / "modules"
            service_dir, quadlet = self._tree(
                modules, "cloudflared", "cloudflared-production"
            )
            with mock.patch.object(paths, "MODULES", modules):
                emitted = render._module_user_units(
                    service_dir,
                    _source(quadlet),
                    "example.com",
                    "cloudflared-production",
                )
            self.assertEqual(
                sorted(name for name, _ in emitted),
                ["restart.path", "restart.service"],
            )
            self.assertIn(
                "PathChanged=/run/guarden/example.com", dict(emitted)["restart.path"]
            )

    def test_repository_source_with_a_sibling_module_toml_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            modules = Path(temp) / "modules"
            modules.mkdir()
            repo = Path(temp) / "repo"
            service_dir, quadlet = self._tree(
                repo, "cloudflared", "cloudflared-production"
            )
            with mock.patch.object(paths, "MODULES", modules):
                emitted = render._module_user_units(
                    service_dir,
                    _source(quadlet),
                    "example.com",
                    "cloudflared-production",
                )
            self.assertEqual(emitted, [])

    def test_module_tree_with_a_different_service_name_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            modules = Path(temp) / "modules"
            service_dir, quadlet = self._tree(
                modules, "cloudflared", "cloudflared-production"
            )
            with mock.patch.object(paths, "MODULES", modules):
                emitted = render._module_user_units(
                    service_dir,
                    _source(quadlet),
                    "example.com",
                    "other-production",
                )
            self.assertEqual(emitted, [])

    def test_compose_source_is_not_a_module_user_unit_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            modules = Path(temp) / "modules"
            service_dir, quadlet = self._tree(
                modules, "cloudflared", "cloudflared-production"
            )
            source = SimpleNamespace(kind="compose", origin=quadlet)
            with mock.patch.object(paths, "MODULES", modules):
                emitted = render._module_user_units(
                    service_dir,
                    source,
                    "example.com",
                    "cloudflared-production",
                )
            self.assertEqual(emitted, [])


if __name__ == "__main__":
    unittest.main()
