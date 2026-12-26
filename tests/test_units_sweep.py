"""Stale-unit sweep and no-checkout installed-file manifest behavior."""

from __future__ import annotations

import contextlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import errors, hostprep, paths, units

Result = SimpleNamespace


def _result(ok: bool = True, stdout: str = "", stderr: str = "", code: int = 0):
    return Result(ok=ok, returncode=code, stdout=stdout, stderr=stderr)


class SweepHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.services = self.root / "services"
        self.service_home = self.services / "cloudflared-production" / "home"
        self.unit_dir = self.service_home / ".config" / "containers" / "systemd"
        self.source = self.root / "modules" / "cloudflared" / "cloudflared-production"
        (self.source / ".guarden" / "quadlet").mkdir(parents=True)
        (self.source / ".guarden" / "quadlet" / "cloudflared-production.container").write_text(
            "[Container]\nImage=example\n", encoding="utf-8"
        )
        self.unit_dir.mkdir(parents=True)
        self.admin = self.root / "etc" / "containers" / "systemd" / "users"
        self.patches = [
            mock.patch.object(paths, "SERVICES", self.services),
            mock.patch.object(paths, "ADMIN_UNITS", self.admin),
            mock.patch.object(
                units,
                "unit_dir",
                side_effect=lambda service, ref=None: (
                    self.unit_dir
                    if not ref
                    else self.service_home / ref / ".config" / "containers" / "systemd"
                ),
            ),
            mock.patch.object(
                units,
                "user_unit_dir",
                side_effect=lambda service, ref=None: (
                    self.service_home / ".config" / "systemd" / "user"
                    if not ref
                    else self.service_home / ref / ".config" / "systemd" / "user"
                ),
            ),
            mock.patch.object(
                paths,
                "service_home",
                side_effect=lambda name: self.service_home,
            ),
            mock.patch.object(
                paths,
                "instance_home",
                side_effect=lambda name, ref: self.service_home / ref,
            ),
        ]
        for patch in self.patches:
            patch.start()
        self.addCleanup(self.temp.cleanup)
        for patch in reversed(self.patches):
            self.addCleanup(patch.stop)

    def _install_instance_units(self, ref: str, stems: list[str]) -> None:
        directory = self.service_home / ref / ".config" / "containers" / "systemd"
        for stem in stems:
            self._write_unit(directory, stem)

    def _write_unit(self, directory: Path, name: str, container: str = "") -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{name}.container"
        body = "[Container]\nImage=example\n"
        if container:
            body += f"ContainerName={container}\n"
        path.write_text(body, encoding="utf-8")
        return path

    def _run_sweep(self, *, ref=None, instances=None, ps_results=None, source_only=None):
        record = SimpleNamespace(uid=1, instances=instances or {})
        if source_only is not None:
            source_dir = (
                self.service_home / ".guarden" / "quadlet"
                if ref is None
                else self.service_home / ref / ".guarden" / "quadlet"
            )
            source_dir.mkdir(parents=True, exist_ok=True)
            for name in source_only:
                (source_dir / f"{name}.container").write_text(
                    "[Container]\nImage=example\n", encoding="utf-8"
                )
        calls: list[tuple[str, ...]] = []
        ps_queue = list(ps_results or [])

        def fake_call(argv, **kwargs):
            calls.append(tuple(str(part) for part in argv))
            if argv and argv[0] == "systemctl":
                if "is-active" in argv:
                    return _result(ok=False, stdout="inactive", code=3)
                if "stop" in argv or "daemon-reload" in argv or "restart" in argv:
                    return _result()
                if "show" in argv:
                    return _result(stdout="not-found")
                return _result()
            if any("podman" in str(part) for part in argv):
                if "rm" in argv:
                    return _result()
                if "ps" in argv:
                    if ps_queue:
                        return ps_queue.pop(0)
                    return _result(stdout="")
            return _result()

        rendered = {"cloudflared-production.container"}
        with (
            mock.patch.object(units.tool, "call", side_effect=fake_call),
            mock.patch.object(
                units.tool,
                "runuser_as",
                side_effect=lambda service, *argv: [str(part) for part in argv],
            ),
        ):
            units._sweep_stale_units(
                "cloudflared-production",
                ref,
                record,
                rendered,
                set(),
                [],
            )
        return calls

    def test_a_retired_units_admin_drop_in_goes_with_it(self) -> None:
        self._write_unit(self.unit_dir, "retired")
        directory = self.admin / "1" / "retired.container.d"
        directory.mkdir(parents=True)
        (directory / paths.KEEPID_DROPIN).write_text("[Container]\n")
        self._run_sweep()
        self.assertFalse(directory.exists())

    def test_base_render_removes_retired_mirror_and_preserves_current_mirror(self) -> None:
        self._write_unit(
            self.unit_dir,
            "cloudflared-production",
            "cloudflared-production-cloudflared-production",
        )
        current_mirror = self._write_unit(
            self.unit_dir,
            "cloudflared-production-alpha",
        )
        retired_mirror = self._write_unit(
            self.unit_dir,
            "cloudflared-dns-alpha",
            "cloudflared-production-cloudflared-dns",
        )
        stale = self._write_unit(
            self.unit_dir,
            "cloudflared-dns",
            "cloudflared-production-cloudflared-dns",
        )
        self._install_instance_units(
            "alpha", ["cloudflared-production", "cloudflared-dns"]
        )
        calls = self._run_sweep(instances={"alpha": object()})
        self.assertTrue(retired_mirror.exists())
        self.assertFalse(stale.exists())
        self.assertTrue(current_mirror.exists())
        stops = [call for call in calls if "systemctl" in call and "stop" in call]
        self.assertIn(
            (
                "systemctl",
                "--user",
                "--machine",
                "cloudflared-production@",
                "stop",
                "cloudflared-dns.service",
            ),
            stops,
        )
        self.assertFalse(any("cloudflared-dns-alpha.service" in call for call in stops))
        self.assertFalse(any("cloudflared-production-alpha.service" in call for call in stops))

    def test_base_render_preserves_all_current_instance_mirrors(self) -> None:
        self._write_unit(self.unit_dir, "cloudflared-production")
        refs = ["alpha", "feature\\x2fx"]
        mirrors = {units.entry_stem("cloudflared-production", ref) + ".container" for ref in refs}
        for name in mirrors:
            self._write_unit(self.unit_dir, name[: -len(".container")])
        stale = self._write_unit(
            self.unit_dir,
            "cloudflared-dns",
            "cloudflared-production-cloudflared-dns",
        )
        for ref in refs:
            self._install_instance_units(ref, ["cloudflared-production"])
        calls = self._run_sweep(instances={ref: object() for ref in refs})
        self.assertFalse(stale.exists())
        for name in mirrors:
            self.assertTrue((self.unit_dir / name).exists(), name)
        stops = [call for call in calls if "systemctl" in call and "stop" in call]
        for name in mirrors:
            stem = name[: -len(".container")]
            self.assertFalse(any(f"{stem}.service" in call for call in stops))

    def test_instance_render_suffix_collision_preserves_other_instance_mirror(self) -> None:
        alpha_mirror = self._write_unit(self.unit_dir, "cloudflared-production-alpha")
        other_mirror = self._write_unit(self.unit_dir, "cloudflared-production-x-alpha")
        stale = self._write_unit(
            self.unit_dir,
            "cloudflared-dns-alpha",
            "cloudflared-production-cloudflared-dns",
        )
        self._install_instance_units("alpha", ["cloudflared-production"])
        self._write_unit(
            self.service_home / "alpha" / ".config" / "containers" / "systemd",
            "cloudflared-dns",
            "cloudflared-production-cloudflared-dns",
        )
        self._install_instance_units("x-alpha", ["cloudflared-production"])
        self._run_sweep(
            ref="alpha",
            instances={"alpha": object(), "x-alpha": object()},
        )
        self.assertTrue(alpha_mirror.exists())
        self.assertTrue(other_mirror.exists())
        self.assertFalse(stale.exists())

    def test_base_unit_ending_in_ref_survives_instance_sweep(self) -> None:
        base = self._write_unit(self.unit_dir, "worker-api")
        self._install_instance_units("api", ["cloudflared-production"])
        mirror = self._write_unit(self.unit_dir, "cloudflared-production-api")
        calls = self._run_sweep(ref="api", instances={"api": object()})
        self.assertTrue(base.exists())
        self.assertTrue(mirror.exists())
        self.assertFalse(any("worker-api.service" in call for call in calls))

    def test_base_unit_colliding_with_preview_entry_is_refused(self) -> None:
        self._install_instance_units("api", ["web"])
        record = SimpleNamespace(uid=1, instances={"api": object()})
        with self.assertRaises(errors.GuardenError) as caught:
            units._refuse_collisions(
                "cloudflared-production", None, record, {"web-api.container"}, set()
            )
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("web-api", caught.exception.message)
        self.assertIn("api", caught.exception.message)

    def test_preview_entry_colliding_with_base_unit_is_refused(self) -> None:
        self._write_unit(self.unit_dir, "web-api")
        self._install_instance_units("api", ["other"])
        record = SimpleNamespace(uid=1, instances={"api": object()})
        with self.assertRaises(errors.GuardenError) as caught:
            units._refuse_collisions(
                "cloudflared-production", "api", record, {"web.container"}, set()
            )
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("web-api", caught.exception.message)
        self.assertIn("web.container", caught.exception.message)

    def test_base_sweep_leaves_old_source_file_naming_a_preview_entry(self) -> None:
        self._install_instance_units("alpha", ["cloudflared-production"])
        source_file = self._write_unit(
            self.service_home / ".guarden" / "quadlet", "cloudflared-production-alpha"
        )
        stale = self._write_unit(self.unit_dir, "cloudflared-dns")
        calls = self._run_sweep(instances={"alpha": object()})
        self.assertTrue(source_file.exists())
        self.assertFalse(stale.exists())
        self.assertFalse(
            any("cloudflared-production-alpha.service" in call for call in calls)
        )

    def test_dropped_unit_does_not_remove_other_instances_mirror(self) -> None:
        mirror = self._write_unit(self.unit_dir, "web-x-alpha")
        self._install_instance_units("x-alpha", ["web"])
        self._install_instance_units("alpha", ["web-x"])
        self._run_sweep(
            ref="alpha",
            instances={"alpha": object(), "x-alpha": object()},
        )
        self.assertTrue(mirror.exists())

    def test_stale_mirror_is_removed_before_the_instances_own_file(self) -> None:
        own = self._write_unit(
            self.service_home / "alpha" / ".config" / "containers" / "systemd",
            "cloudflared-dns",
            "cloudflared-production-cloudflared-dns",
        )
        mirror = self._write_unit(
            self.unit_dir,
            "cloudflared-dns-alpha",
            "cloudflared-production-cloudflared-dns",
        )
        removed: list[Path] = []
        real_remove = units.servicetree.remove

        def recording(path):
            removed.append(path)
            return real_remove(path)

        with mock.patch.object(units.servicetree, "remove", side_effect=recording):
            self._run_sweep(ref="alpha", instances={"alpha": object()})
        self.assertLess(removed.index(mirror), removed.index(own))

    def test_instance_render_translates_to_instance_unit_stems(self) -> None:
        ref = "alpha"
        instance_units = self.service_home / ref / ".config" / "containers" / "systemd"
        stale = self._write_unit(
            instance_units, "cloudflared-dns", "cloudflared-production-cloudflared-dns"
        )
        mirror = self._write_unit(
            self.unit_dir, "cloudflared-dns-alpha", "cloudflared-production-cloudflared-dns"
        )
        calls = self._run_sweep(ref=ref)
        self.assertFalse(stale.exists())
        self.assertFalse(mirror.exists())
        stops = [call for call in calls if "systemctl" in call and "stop" in call]
        self.assertIn(
            (
                "systemctl",
                "--user",
                "--machine",
                "cloudflared-production@",
                "stop",
                "cloudflared-dns-alpha.service",
            ),
            stops,
        )
        self.assertNotIn(
            (
                "systemctl",
                "--user",
                "--machine",
                "cloudflared-production@",
                "stop",
                "cloudflared-dns.service",
            ),
            stops,
        )
        shows = [call for call in calls if "systemctl" in call and "show" in call]
        self.assertIn(
            (
                "systemctl",
                "--user",
                "--machine",
                "cloudflared-production@",
                "show",
                "cloudflared-dns-alpha.service",
                "--property=LoadState",
                "--value",
            ),
            shows,
        )
        self.assertFalse(any("cloudflared-dns.service" in call for call in shows))

    def test_source_only_stale_entry_is_stopped_and_verified(self) -> None:
        self._write_unit(self.unit_dir, "cloudflared-production")
        calls = self._run_sweep(source_only=["cloudflared-dns"])
        stops = [call for call in calls if "systemctl" in call and "stop" in call]
        self.assertIn(
            (
                "systemctl",
                "--user",
                "--machine",
                "cloudflared-production@",
                "stop",
                "cloudflared-dns.service",
            ),
            stops,
        )
        shows = [call for call in calls if "systemctl" in call and "show" in call]
        self.assertIn(
            (
                "systemctl",
                "--user",
                "--machine",
                "cloudflared-production@",
                "show",
                "cloudflared-dns.service",
                "--property=LoadState",
                "--value",
            ),
            shows,
        )
        self.assertFalse(
            (self.service_home / ".guarden" / "quadlet" / "cloudflared-dns.container").exists()
        )

    def test_sweep_does_not_restart_active_rendered_connector(self) -> None:
        self._write_unit(
            self.unit_dir,
            "cloudflared-dns",
            "cloudflared-production-cloudflared-dns",
        )
        record = SimpleNamespace(uid=1, instances={})
        calls: list[tuple[str, ...]] = []

        def fake_call(argv, **kwargs):
            calls.append(tuple(str(part) for part in argv))
            if argv and argv[0] == "systemctl":
                if "is-active" in argv and "cloudflared-production.service" in argv:
                    return _result(stdout="active")
                if "is-active" in argv:
                    return _result(ok=False, stdout="inactive", code=3)
                if "show" in argv:
                    return _result(stdout="not-found")
                return _result()
            if any("podman" in str(part) for part in argv):
                return _result(stdout="")
            return _result()

        with (
            mock.patch.object(units.tool, "call", side_effect=fake_call),
            mock.patch.object(
                units.tool,
                "runuser_as",
                side_effect=lambda service, *argv: [str(part) for part in argv],
            ),
        ):
            units._sweep_stale_units(
                "cloudflared-production",
                None,
                record,
                {"cloudflared-production.container"},
                set(),
                [],
            )
        self.assertFalse(any("systemctl" in call and "restart" in call for call in calls))

    def test_podman_ps_failure_fails_visibly(self) -> None:
        self._write_unit(
            self.unit_dir,
            "cloudflared-dns",
            "cloudflared-production-cloudflared-dns",
        )
        with self.assertRaises(errors.GuardenError) as caught:
            self._run_sweep(ps_results=[_result(ok=False, stderr="podman broken", code=125)])
        self.assertIn("podman could not list", caught.exception.message)
        self.assertIn("podman broken", caught.exception.message)


class InstalledManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bin = self.root / "usr" / "lib" / "guarden" / "bin"
        self.lib = self.root / "usr" / "lib" / "guarden" / "lib" / "guarden"
        self.modules = self.root / "usr" / "lib" / "guarden" / "modules"
        self.templates = self.root / "usr" / "lib" / "guarden" / "templates"
        self.packages = self.root / "usr" / "lib" / "guarden" / "packages"
        self.manifest = self.root / "usr" / "lib" / "guarden" / "installed-files"
        for directory in (self.bin, self.lib, self.modules, self.templates, self.packages):
            directory.mkdir(parents=True)
        for program in hostprep._PROGRAMS:
            (self.bin / program).write_text("#!/bin/sh\n", encoding="utf-8")
        (self.lib / "kept.py").write_text("x = 1\n", encoding="utf-8")
        (self.modules / "kept.txt").write_text("x\n", encoding="utf-8")
        (self.templates / "kept.yml").write_text("x\n", encoding="utf-8")
        entries = [f"bin/{program}" for program in hostprep._PROGRAMS]
        entries += ["lib/guarden/kept.py", "modules/kept.txt", "templates/kept.yml"]
        self.manifest.write_text("\n".join(entries) + "\n", encoding="utf-8")
        self.patches = [
            mock.patch.object(hostprep, "INSTALLED_MANIFEST", self.manifest),
            mock.patch.object(paths, "USR_LIB_GUARDEN", self.root / "usr" / "lib" / "guarden"),
            mock.patch.object(paths, "BIN", self.bin),
            mock.patch.object(paths, "LIBDIR", self.root / "usr" / "lib" / "guarden" / "lib"),
            mock.patch.object(paths, "MODULES", self.modules),
            mock.patch.object(paths, "TEMPLATES", self.templates),
            mock.patch.object(paths, "PACKAGES", self.packages),
            mock.patch.object(hostprep, "RETIRED_INSTALLED", ()),
            mock.patch.object(hostprep, "_checkout", return_value=None),
            mock.patch.object(
                hostprep, "_source_tree", return_value=self.root / "usr" / "lib" / "guarden" / "lib"
            ),
        ]
        for patch in self.patches:
            patch.start()
        self.addCleanup(self.temp.cleanup)
        for patch in reversed(self.patches):
            self.addCleanup(patch.stop)

    def test_no_checkout_manifest_detects_extras_and_ignores_pycache(self) -> None:
        self.assertTrue(hostprep._programs_installed())
        self.assertTrue(hostprep._modules_installed())
        self.assertTrue(hostprep._templates_installed())
        (self.lib / "extra.py").write_text("stale\n", encoding="utf-8")
        (self.modules / "extra.txt").write_text("stale\n", encoding="utf-8")
        (self.templates / "extra.yml").write_text("stale\n", encoding="utf-8")
        self.assertFalse(hostprep._programs_installed())
        self.assertFalse(hostprep._modules_installed())
        self.assertFalse(hostprep._templates_installed())
        cache = self.lib / "__pycache__"
        cache.mkdir()
        (cache / "kept.pyc").write_text("pyc\n", encoding="utf-8")
        (self.lib / "extra.py").unlink()
        self.assertTrue(hostprep._programs_installed())
        (self.modules / "extra.txt").unlink()
        (self.templates / "extra.yml").unlink()
        self.assertTrue(hostprep._modules_installed())
        self.assertTrue(hostprep._templates_installed())

    def test_manifest_includes_installed_modules_when_checkout_has_no_modules(self) -> None:
        checkout = self.root / "checkout"
        (checkout / "guarden").mkdir(parents=True)
        (checkout / "guarden" / "kept.py").write_text("x = 1\n", encoding="utf-8")
        with mock.patch.object(hostprep, "_checkout", return_value=checkout):
            hostprep._write_installed_manifest()
        entries = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertIn("modules/kept.txt", entries)
        self.assertIn("lib/guarden/kept.py", entries)
        with mock.patch.object(hostprep, "_checkout", return_value=None):
            self.assertTrue(hostprep._modules_installed())

    def test_no_checkout_without_manifest_does_not_claim_arbitrary_extra_detection(self) -> None:
        self.manifest.unlink()
        (self.lib / "extra.py").write_text("stale\n", encoding="utf-8")
        self.assertTrue(hostprep._programs_installed())

    def test_no_checkout_installer_removes_manifest_extras(self) -> None:
        extra_lib = self.lib / "extra.py"
        extra_lib.write_text("stale\n", encoding="utf-8")
        extra_module = self.modules / "extra.txt"
        extra_module.write_text("stale\n", encoding="utf-8")
        extra_template = self.templates / "extra.yml"
        extra_template.write_text("stale\n", encoding="utf-8")
        with (
            mock.patch.object(hostprep, "_remove_retired"),
            mock.patch.object(hostprep, "_remove_extras"),
            mock.patch.object(hostprep, "_program_bytes", return_value="#!/bin/sh\n"),
            mock.patch.object(hostprep.h, "write_file"),
            mock.patch.object(hostprep.h, "run_or_die"),
            mock.patch.object(hostprep, "_write_installed_manifest"),
        ):
            hostprep._install_programs()
            self.assertFalse(extra_lib.exists())
            hostprep._install_modules()
            self.assertFalse(extra_module.exists())
            hostprep._install_templates()
            self.assertFalse(extra_template.exists())


class AllowMountsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "module"
        quadlet = self.source / ".guarden" / "quadlet"
        quadlet.mkdir(parents=True)
        (quadlet / "cloudflared-production.container").write_text(
            "[Container]\nVolume=/var/lib/guarden/tunnel:/etc/cloudflared:ro\n",
            encoding="utf-8",
        )
        self.retired_volume = "/usr/lib/guarden/lib/guarden/tunnel_dns.py"
        self.retired_source = self.root / "retired"
        (self.retired_source / ".guarden" / "quadlet").mkdir(parents=True)
        (self.retired_source / ".guarden" / "quadlet" / "cloudflared-dns.container").write_text(
            f"[Container]\nVolume={self.retired_volume}:/tunnel_dns.py:ro\n",
            encoding="utf-8",
        )
        self.addCleanup(self.temp.cleanup)

    def _allow(self, source: Path, granted_mounts: list[str]):
        granted = SimpleNamespace(mounts=list(granted_mounts))
        saved = []

        def save(service, value, owner):
            saved.append((service, list(value.mounts), owner))

        with (
            mock.patch.object(units.conf, "lock", return_value=contextlib.nullcontext()),
            mock.patch.object(units.overrides_mod, "load", return_value=granted),
            mock.patch.object(units.overrides_mod, "save", side_effect=save),
            mock.patch.object(units.users, "group_id", return_value=7),
        ):
            added = units.allow_mounts(source, "cloudflared-production")
        return added, saved

    def test_retired_mount_is_pruned_when_source_no_longer_wants_it(self) -> None:
        tunnel = "/var/lib/guarden/tunnel"
        added, saved = self._allow(
            self.source,
            ["/opt/operator-keep", self.retired_volume, tunnel],
        )
        self.assertEqual(added, [])
        self.assertEqual(saved[0][1], sorted(["/opt/operator-keep", tunnel]))

    def test_retired_mount_still_wanted_by_old_source_is_preserved(self) -> None:
        added, saved = self._allow(
            self.retired_source,
            ["/opt/operator-keep", self.retired_volume],
        )
        self.assertEqual(added, [])
        self.assertEqual(saved, [])

    def test_retired_mount_is_added_when_old_source_needs_it_and_absent(self) -> None:
        added, saved = self._allow(self.retired_source, ["/opt/operator-keep"])
        self.assertEqual(added, [self.retired_volume])
        self.assertEqual(saved[0][1], sorted([self.retired_volume, "/opt/operator-keep"]))


if __name__ == "__main__":
    unittest.main()
