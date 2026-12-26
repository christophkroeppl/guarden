"""Firewall rendering: per-service faults isolated, host faults loud."""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import config as config_mod
from guarden import (
    edgeconf,
    errors,
    firewall,
    firewallrules,
    hostprep,
    modules,
    overrides,
    paths,
    publications,
    registry,
    tcpslots,
    weedr,
)


def _record(service: str, uid: int = 1001, publication=None, requested=()):
    return SimpleNamespace(
        service=service,
        app="",
        uid=uid,
        publication=publication or {},
        instances={},
        edges={},
        route_destinations={},
        firewall_requested=list(requested),
        ports_requested=[],
        control_surface=False,
        installed_by=None,
    )


def _overrides(**extra):
    values = {"open": [], "tcp_routes": {}, "firewall": []}
    values.update(extra)
    return SimpleNamespace(**values)


def _module(ingress):
    return SimpleNamespace(
        name="gate-traefik",
        services=(SimpleNamespace(name="traefik-production", ingress=tuple(ingress)),),
    )


class ModuleIngressTest(unittest.TestCase):
    def ingress(self, enabled, module, record):
        with mock.patch.object(modules, "read", return_value=module):
            return modules.module_ingress(enabled, lambda name: record)

    def test_reads_the_declared_publications(self) -> None:
        found = self.ingress(
            ("gate-traefik",),
            _module(["web:80/tcp", "websecure:443/tcp", "websecure:443/udp"]),
            _record("traefik-production", publication={"web": 20000, "websecure": 20001}),
        )
        self.assertEqual(
            found, [(80, "tcp", 20000), (443, "tcp", 20001), (443, "udp", 20001)]
        )

    def test_no_modules_is_empty(self) -> None:
        self.assertEqual(modules.module_ingress((), lambda name: None), [])

    def test_a_service_not_installed_yet_contributes_nothing(self) -> None:
        found = self.ingress(("gate-traefik",), _module(["web:80/tcp"]), None)
        self.assertEqual(found, [])

    def test_an_unallocated_entrypoint_contributes_nothing(self) -> None:
        found = self.ingress(
            ("gate-traefik",), _module(["web:80/tcp"]), _record("traefik-production")
        )
        self.assertEqual(found, [])

    def test_a_missing_module_is_loud(self) -> None:
        with mock.patch.object(
            modules,
            "read",
            side_effect=errors.GuardenError("no such module", errors.HOST_NOT_AS_ASSUMED),
        ):
            with self.assertRaises(errors.GuardenError) as caught:
                modules.module_ingress(("gone",), lambda name: None)
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)

    def test_a_missing_module_file_is_a_host_fault(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "gone" / "module.toml"
            with mock.patch.object(modules, "manifest_path", return_value=missing):
                with self.assertRaises(errors.GuardenError) as caught:
                    modules.module_ingress(("gone",), lambda name: None)
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn("gone", caught.exception.message)

    def test_a_malformed_module_is_a_host_fault(self) -> None:
        with mock.patch.object(
            modules,
            "read",
            side_effect=errors.GuardenError("unknown key 'bogus'", errors.REJECTED_INPUT),
        ):
            with self.assertRaises(errors.GuardenError) as caught:
                modules.module_ingress(("gate-traefik",), lambda name: None)
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)

    def test_an_entry_without_ingress_never_looks_up_its_record(self) -> None:
        module = SimpleNamespace(
            name="gate-traefik",
            services=(
                SimpleNamespace(name="plain-production", ingress=()),
                SimpleNamespace(name="traefik-production", ingress=("web:80/tcp",)),
            ),
        )
        seen = []

        def lookup(name):
            seen.append(name)
            return _record("traefik-production", publication={"web": 20000})

        with mock.patch.object(modules, "read", return_value=module):
            found = modules.module_ingress(("gate-traefik",), lookup)
        self.assertEqual(found, [(80, "tcp", 20000)])
        self.assertEqual(seen, ["traefik-production"])


class RenderTest(unittest.TestCase):
    def render(self, allowlist="off", tcp_claims=(), ingress_error=False):
        config = SimpleNamespace(
            interface="eth0",
            edge=SimpleNamespace(origin_allowlist=allowlist),
            modules=(),
        )
        grants = [
            firewall.Grant("app-production", 8080, "tcp", 20006),
            firewall.Grant("app-production", 5353, "udp", 20007),
        ]
        patches = [
            mock.patch.object(firewall, "tunnel_nat_rules", return_value=[]),
            mock.patch.object(firewall, "bind_policing_lines", return_value=[]),
            mock.patch.object(firewall, "tunnel_slot_accept_lines", return_value=[]),
            mock.patch.object(firewall, "granted_rule_lines", return_value=[]),
            mock.patch.object(
                firewall,
                "_service_accept_map",
                return_value={"app-production": {20006: {1001: "own"}}},
            ),
            mock.patch.object(firewall.registry, "names", return_value=[]),
            mock.patch.object(firewall, "service_uids", return_value=set()),
            mock.patch(
                "guarden.modules.module_ingress",
                **(
                    {
                        "side_effect": errors.GuardenError(
                            "module boom", errors.HOST_NOT_AS_ASSUMED
                        )
                    }
                    if ingress_error
                    else {
                        "return_value": [
                            (80, "tcp", 20000),
                            (443, "tcp", 20001),
                            (443, "udp", 20001),
                        ]
                    }
                ),
            ),
        ]
        if allowlist == "cloudflare":
            patches.append(
                mock.patch.object(
                    firewall, "_cloudflare_ranges", return_value=["104.16.0.0/13"]
                )
            )
        stack = ExitStack()
        self.addCleanup(stack.close)
        for patch in patches:
            stack.enter_context(patch)
        return firewall.render(config, grants, firewall._load_services(), list(tcp_claims))

    def claim(self, port, destination="edge"):
        return SimpleNamespace(
            service="app-staging",
            label="socks",
            entrypoint="tcp0",
            port=port,
            destination=destination,
            edge_service="traefik-production",
        )

    def test_render_is_byte_identical_to_before(self) -> None:
        body, services = self.render()
        self.assertEqual(
            hashlib.sha256(body.encode()).hexdigest(),
            "4afabb4d922afa8a00cf56ca960929866babefe2bdc184660906af6c04a7951a",
        )
        self.assertEqual(
            hashlib.sha256(repr(sorted(services.items())).encode()).hexdigest(),
            "92693d7581f1052465b7f658357ad2094050402f6402a08381ee8cf537516872",
        )

    def test_broken_module_ingress_fails_the_render(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            self.render(ingress_error=True)
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)

    def test_the_allowlist_polices_claimed_slot_ports(self) -> None:
        body, _services = self.render(
            allowlist="cloudflare", tcp_claims=[self.claim(1080)]
        )
        self.assertIn("ctorigdstport 1080 saddr 104.16.0.0/13 jump ACCEPT", body)
        self.assertIn("ctorigdstport 1080 jump DROP", body)


class CollectTest(unittest.TestCase):
    def claim(self):
        return SimpleNamespace(
            service="app-staging",
            label="socks",
            entrypoint="tcp0",
            port=1080,
            destination="edge",
            edge_service="traefik-production",
        )

    def test_a_slot_with_no_edge_publication_warns_and_is_skipped(self) -> None:
        stderr = io.StringIO()
        with (
            mock.patch.object(
                firewall.tcpslots,
                "edge_publication",
                side_effect=errors.GuardenError("no publication", errors.HOST_NOT_AS_ASSUMED),
            ),
            redirect_stderr(stderr),
        ):
            self.assertEqual(firewall.collect([], [self.claim()]), [])
        self.assertIn("warning:", stderr.getvalue())
        self.assertIn("app-staging", stderr.getvalue())

    def test_a_stale_grant_warns_and_other_grants_still_collect(self) -> None:
        bad = firewall._Service(_record("bad-staging", 1001), None, _overrides(open=["8080/tcp"]))
        good = firewall._Service(_record("good-staging", 1002), None, _overrides(open=["8080/tcp"]))
        grant = firewall.Grant("good-staging", 8080, "tcp", 20006)
        stderr = io.StringIO()
        with (
            mock.patch.object(
                firewall,
                "resolve",
                side_effect=[
                    errors.GuardenError("no such port", errors.HOST_NOT_AS_ASSUMED),
                    grant,
                ],
            ),
            mock.patch.object(firewall.tcpslots, "slots", return_value=[]),
            mock.patch.object(firewall, "requested_container", return_value="web"),
            mock.patch.object(firewall, "is_tcp_container", return_value=False),
            redirect_stderr(stderr),
        ):
            self.assertEqual(firewall.collect([bad, good], []), [grant])
        self.assertIn("warning:", stderr.getvalue())
        self.assertIn("bad-staging", stderr.getvalue())

    def test_an_unreadable_slot_pool_fails_collect(self) -> None:
        loaded = firewall._Service(
            _record("app-staging"), None, _overrides(open=["8080/tcp"])
        )
        with (
            mock.patch.object(
                firewall,
                "resolve",
                return_value=firewall.Grant("app-staging", 8080, "tcp", 20006),
            ),
            mock.patch.object(
                firewall.tcpslots,
                "slots",
                side_effect=errors.GuardenError("pool boom", errors.HOST_NOT_AS_ASSUMED),
            ),
        ):
            with self.assertRaises(errors.GuardenError):
                firewall.collect([loaded], [])


class RealPrefixRenderTest(unittest.TestCase):
    def _prefix(self, root):
        main = root / "etc/guarden/firewall/50-services.conf"
        services_dir = root / "etc/guarden/firewall/services"
        patches = [
            mock.patch.object(paths, "REGISTRY", root / "var/lib/guarden/registry"),
            mock.patch.object(paths, "ETC_SERVICES", root / "etc/guarden/services"),
            mock.patch.object(paths, "SERVICES", root / "var/lib/guarden/services"),
            mock.patch.object(paths, "SHARED", root / "var/lib/guarden/shared"),
            mock.patch.object(paths, "MODULES", root / "usr/lib/guarden/modules"),
            mock.patch.object(paths, "GUARDEN_TOML", root / "etc/guarden/guarden.toml"),
            mock.patch.object(paths, "LOCKS", root / "run/guarden/locks"),
            mock.patch.object(
                edgeconf, "MARKER", root / "etc/guarden/edge/auth-provider"
            ),
            mock.patch.object(firewall, "SERVICES_CONF", main),
            mock.patch.object(firewall, "SERVICES_DIR", services_dir),
            mock.patch.object(firewall, "owner", return_value=(0, 0)),
        ]
        stack = ExitStack()
        for patch in patches:
            stack.enter_context(patch)
        return stack

    def _stage(self, root, fault=None):
        (root / "etc/guarden").mkdir(parents=True, exist_ok=True)
        if fault == "config":
            (root / "etc/guarden/guarden.toml").write_text(
                "modules = [\n", encoding="utf-8"
            )
        else:
            (root / "etc/guarden/guarden.toml").write_text(
                '[host]\ninterface = "eth0"\n'
                "[ingress]\npublication_range = [20000, 32767]\n"
                '[modules]\nenabled = ["gate-traefik"]\n'
                '[[environments]]\nname = "production"\nkind = "slot"\n',
                encoding="utf-8",
            )
        module_dir = root / "usr/lib/guarden/modules/gate-traefik"
        module_dir.mkdir(parents=True, exist_ok=True)
        if fault == "module":
            (module_dir / "module.toml").write_text("name = [\n", encoding="utf-8")
        elif fault != "module-missing":
            (module_dir / "module.toml").write_text(
                'name = "gate-traefik"\n[[services]]\n'
                'service = "traefik-production"\n'
                'ingress = ["websecure:443/tcp"]\napi = true\n'
                'tcp_ingress = ["tcp0:1080/tcp"]\n',
                encoding="utf-8",
            )
        specs = [
            ("traefik-production", 1000, {"websecure": 20000}, None, None, False),
            ("healthy-one-production", 1001, {"web": 20001}, "valid", "grant", True),
            ("healthy-two-production", 1002, {"web": 20002}, "valid", "empty", False),
        ]
        if fault == "manifest":
            specs.append(
                (
                    "broken-manifest-production",
                    1003,
                    {"web": 20003},
                    "broken",
                    "broken-grant",
                    False,
                )
            )
        registry_dir = root / "var/lib/guarden/registry"
        registry_dir.mkdir(parents=True, exist_ok=True)
        for name, uid, publication, manifest_kind, overrides_kind, requested in specs:
            lines = [f'service = "{name}"', f"uid = {uid}", "[publication]"]
            lines += [f"{key} = {number}" for key, number in publication.items()]
            if requested:
                lines += [
                    "[firewall]",
                    'requested = [{name = "peer", chain = "guarden-svc", '
                    'rule = "-p udp --dport 51820 -j ACCEPT"}]',
                ]
            (registry_dir / f"{name}.toml").write_text(
                "\n".join(lines) + "\n", encoding="utf-8"
            )
            home = root / "var/lib/guarden/services" / name / "home"
            if manifest_kind == "valid":
                guarden_dir = home / ".guarden"
                guarden_dir.mkdir(parents=True, exist_ok=True)
                (guarden_dir / "service.yml").write_text(
                    "units: compose.yaml\nports:\n"
                    "  - container: web\n    port: 18080\nroutes:\n"
                    "  - container: web\n    port: 3000\n    host: web\n",
                    encoding="utf-8",
                )
            elif manifest_kind == "broken":
                guarden_dir = home / ".guarden"
                guarden_dir.mkdir(parents=True, exist_ok=True)
                (guarden_dir / "service.yml").write_bytes(b"\xff\xfe routes: [")
            overrides_dir = root / "etc/guarden/services" / name
            overrides_dir.mkdir(parents=True, exist_ok=True)
            if overrides_kind == "grant":
                text = '[ports]\nopen = ["18080/tcp"]\n[firewall]\nallow = ["peer"]\n'
                if fault in ("slice", "duplicate"):
                    text += '[tcp]\nroutes = { socks = "tcp0" }\n'
                (overrides_dir / "overrides.toml").write_text(text, encoding="utf-8")
            elif overrides_kind == "broken-grant":
                (overrides_dir / "overrides.toml").write_text(
                    '[ports]\nopen = ["18081/tcp"]\n', encoding="utf-8"
                )
            elif overrides_kind == "empty" and fault == "duplicate":
                (overrides_dir / "overrides.toml").write_text(
                    '[tcp]\nroutes = { socks = "tcp0" }\n', encoding="utf-8"
                )
        if fault in ("slice", "duplicate"):
            for name in ("healthy-one-production", "healthy-two-production"):
                shared = root / "var/lib/guarden/shared" / name
                shared.mkdir(parents=True, exist_ok=True)
                if fault == "slice" and name == "healthy-one-production":
                    (shared / "routes.toml").write_text("x = [\n", encoding="utf-8")
                elif fault == "duplicate":
                    (shared / "routes.toml").write_text(
                        '[[traefik]]\nlabel = "socks"\nprotocol = "tcp"\n'
                        'destination = "edge"\n',
                        encoding="utf-8",
                    )

    def _install(self, root):
        config = config_mod.load()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            firewall.install(config)
        return stderr.getvalue()

    def _files(self, root):
        main = (root / "etc/guarden/firewall/50-services.conf").read_text(
            encoding="utf-8"
        )
        bodies = {
            path.stem: path.read_text(encoding="utf-8")
            for path in (root / "etc/guarden/firewall/services").glob("*.conf")
        }
        return main, bodies

    def test_a_broken_manifest_costs_only_route_and_grant_rules(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self._prefix(root):
                self._stage(root, fault="manifest")
                warnings = self._install(root)
                main, bodies = self._files(root)
            with tempfile.TemporaryDirectory() as other_directory:
                other = Path(other_directory)
                with self._prefix(other):
                    self._stage(other)
                    self._install(other)
                    healthy_main, healthy_bodies = self._files(other)
        lines = [line for line in warnings.splitlines() if line.startswith("warning:")]
        named = [line for line in lines if "broken-manifest-production" in line]
        self.assertEqual(len(named), 1, warnings)
        for name in healthy_bodies:
            self.assertEqual(bodies[name], healthy_bodies[name], name)
        own = bodies["broken-manifest-production"]
        self.assertIn("uid-owner 1003 daddr 127.0.0.1 proto tcp dport 20003", own)
        self.assertNotIn("uid-owner 1000", own)
        self.assertIn(
            "mod owner uid-owner 1003 daddr 127.0.0.53 proto udp dport 53", main
        )
        self.assertIn("mod owner ! uid-owner 1003 proto tcp sport 20003", main)
        chain = firewall.service_chain_name("broken-manifest-production")
        self.assertIn(f"jump {chain};", main)
        self.assertIn("if eth0 proto tcp dport 18080 DNAT to 127.0.0.1:20001;", main)
        self.assertNotIn("dport 18081", main)
        self.assertIn("healthy-one-production peer", main)
        self.assertTrue(main.rstrip().endswith("    daddr 127.0.0.0/8 jump DROP;\n}"))
        self.assertIn("dport 20000 jump ACCEPT", healthy_main)

    def test_root_written_faults_leave_the_installed_files_untouched(self) -> None:
        for fault in ("registry", "overrides", "slice", "module", "duplicate", "config"):
            with self.subTest(fault=fault):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    with self._prefix(root):
                        self._stage(root, fault=None if fault == "registry" else fault)
                        if fault == "registry":
                            target = (
                                root
                                / "var/lib/guarden/registry/healthy-one-production.toml"
                            )
                            target.write_text("uid = [\n", encoding="utf-8")
                        if fault == "overrides":
                            target = (
                                root
                                / "etc/guarden/services/healthy-one-production/overrides.toml"
                            )
                            target.write_text("[ports]\nopen = 5\n", encoding="utf-8")
                        main = root / "etc/guarden/firewall/50-services.conf"
                        main.parent.mkdir(parents=True, exist_ok=True)
                        main.write_text("old main\n", encoding="utf-8")
                        service_file = (
                            root
                            / "etc/guarden/firewall/services/healthy-one-production.conf"
                        )
                        service_file.parent.mkdir(parents=True, exist_ok=True)
                        service_file.write_text("old service\n", encoding="utf-8")
                        with self.assertRaises(errors.GuardenError) as caught:
                            self._install(root)
                        self.assertEqual(
                            caught.exception.code, errors.HOST_NOT_AS_ASSUMED
                        )
                        self.assertEqual(main.read_text(encoding="utf-8"), "old main\n")
                        self.assertEqual(
                            service_file.read_text(encoding="utf-8"), "old service\n"
                        )

    def test_an_empty_registry_file_is_a_host_fault_in_claims(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self._prefix(root):
                self._stage(root)
                ghost = root / "var/lib/guarden/registry/ghost-production.toml"
                ghost.write_text("", encoding="utf-8")
                overrides_dir = root / "etc/guarden/services/ghost-production"
                overrides_dir.mkdir(parents=True, exist_ok=True)
                (overrides_dir / "overrides.toml").write_text(
                    '[tcp]\nroutes = { socks = "tcp0" }\n', encoding="utf-8"
                )
                shared = root / "var/lib/guarden/shared/ghost-production"
                shared.mkdir(parents=True, exist_ok=True)
                (shared / "routes.toml").write_text(
                    '[[traefik]]\nlabel = "socks"\nprotocol = "tcp"\n'
                    'destination = "edge"\n',
                    encoding="utf-8",
                )
                with self.assertRaises(errors.GuardenError) as caught:
                    tcpslots.claims(config_mod.load())
                self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)

    def test_lists_never_read_a_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self._prefix(root):
                self._stage(root)
                entries = firewall.listing()
                rules = firewall.rules_listing()
            self.assertEqual(
                [entry["name"] for entry in entries],
                ["healthy-one-production", "healthy-two-production", "traefik-production"],
            )
            self.assertEqual([entry["rule"] for entry in rules], ["-p udp --dport 51820 -j ACCEPT"])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root bypasses modes")
    def test_lists_stay_strict_and_never_touch_service_homes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self._prefix(root):
                self._stage(root, fault="manifest")
                home = (
                    root
                    / "var/lib/guarden/services/broken-manifest-production"
                    / "home/.guarden/service.yml"
                )
                os.chmod(home, 0o000)
                try:
                    stderr = io.StringIO()
                    with redirect_stderr(stderr):
                        entries = firewall.listing()
                    self.assertEqual(stderr.getvalue(), "")
                    self.assertIn(
                        "broken-manifest-production",
                        [entry["name"] for entry in entries],
                    )
                    degraded_stderr = io.StringIO()
                    with redirect_stderr(degraded_stderr):
                        loaded = firewall._load_services()
                    degraded = [
                        item
                        for item in loaded
                        if item.record.service == "broken-manifest-production"
                    ]
                finally:
                    os.chmod(home, 0o644)
            self.assertEqual(len(degraded), 1)
            self.assertEqual(degraded_stderr.getvalue().count("warning:"), 1)
            self.assertTrue(degraded[0].manifest_fault)
            self.assertIsNone(degraded[0].manifest)

    def test_wrong_type_registry_fields_are_host_faults(self) -> None:
        cases = [
            ("app-production", 'service = "app-production"\nuid = "x"\n'),
            ("app-production", 'service = "app-production"\nuid = 1001\ninstances = 5\n'),
            (
                "app-production",
                'service = "app-production"\nuid = 1001\n[publication]\nweb = "x"\n',
            ),
        ]
        for name, text in cases:
            with self.subTest(text=text):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    with self._prefix(root):
                        registry_dir = root / "var/lib/guarden/registry"
                        registry_dir.mkdir(parents=True, exist_ok=True)
                        (registry_dir / f"{name}.toml").write_text(text, encoding="utf-8")
                        with self.assertRaises(errors.GuardenError) as caught:
                            registry.load(name)
                    self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)

class HostprepWrapperTest(unittest.TestCase):
    def wrapper(self, modules_root):
        enabled = {"modules": {"enabled": ["gate-traefik"]}}
        with (
            mock.patch.object(hostprep.paths, "MODULES", modules_root),
            mock.patch.object(hostprep.h, "read_config", return_value=enabled),
        ):
            return hostprep.module_ingress()

    def test_a_fresh_host_with_no_module_file_has_no_ingress(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.wrapper(Path(directory)), [])

    def test_a_malformed_module_file_is_a_host_fault(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "gate-traefik"
            root.mkdir()
            (root / "module.toml").write_text("name = [\n", encoding="utf-8")
            with self.assertRaises(errors.GuardenError) as caught:
                self.wrapper(Path(directory))
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)


class HostFaultInstallTest(unittest.TestCase):
    def test_a_broken_module_leaves_the_installed_files_untouched(self) -> None:
        config = SimpleNamespace(
            interface="eth0",
            edge=SimpleNamespace(origin_allowlist="off"),
            modules=("gate-traefik",),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            services_dir = root / "services"
            services_dir.mkdir()
            main = root / "50-services.conf"
            main.write_text("old main\n", encoding="utf-8")
            (services_dir / "app-production.conf").write_text("old service\n", encoding="utf-8")
            with (
                mock.patch.object(firewall, "SERVICES_CONF", main),
                mock.patch.object(firewall, "SERVICES_DIR", services_dir),
                mock.patch.object(
                    firewall.conf, "lock", return_value=contextlib.nullcontext()
                ),
                mock.patch.object(firewall.registry, "names", return_value=[]),
                mock.patch.object(firewall.tcpslots, "claims", return_value=[]),
                mock.patch.object(firewall, "tunnel_nat_rules", return_value=[]),
                mock.patch.object(
                    modules,
                    "manifest_path",
                    return_value=root / "missing" / "module.toml",
                ),
            ):
                with self.assertRaises(errors.GuardenError) as caught:
                    firewall.install(config)
            self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
            self.assertEqual(main.read_text(encoding="utf-8"), "old main\n")
            self.assertEqual(
                (services_dir / "app-production.conf").read_text(encoding="utf-8"),
                "old service\n",
            )
            self.assertEqual(
                sorted(path.name for path in services_dir.iterdir()),
                ["app-production.conf"],
            )


class OverridesValidationTest(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as directory:
            services = Path(directory) / "services"
            target = services / "app-production"
            target.mkdir(parents=True)
            (target / "overrides.toml").write_text(text, encoding="utf-8")
            with mock.patch.object(paths, "ETC_SERVICES", services):
                return overrides.load("app-production")

    def test_malformed_open_entries_are_host_faults(self) -> None:
        for entry in ("abc/tcp", "80/xyz", "70000/tcp", ""):
            with self.subTest(entry=entry):
                with self.assertRaises(errors.GuardenError) as caught:
                    self.load(f'[ports]\nopen = ["{entry}"]\n')
                self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
                self.assertIn("overrides.toml", caught.exception.message)
                self.assertIn(repr(entry), caught.exception.message)

    def test_valid_open_entries_load(self) -> None:
        loaded = self.load('[ports]\nopen = ["1/tcp", "65535/udp", "8080/tcp"]\n')
        self.assertEqual(loaded.open, ["1/tcp", "65535/udp", "8080/tcp"])


class EmptyRegistryTest(unittest.TestCase):
    def test_absent_is_none_and_present_but_empty_is_a_host_fault(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry_dir = Path(directory) / "registry"
            registry_dir.mkdir(parents=True)
            with mock.patch.object(paths, "REGISTRY", registry_dir):
                self.assertIsNone(registry.load("app-production"))
                (registry_dir / "app-production.toml").write_text("", encoding="utf-8")
                with self.assertRaises(errors.GuardenError) as caught:
                    registry.load("app-production")
                self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
                self.assertIn("app-production.toml", caught.exception.message)


class HelperFailureTest(unittest.TestCase):
    def test_an_unreadable_config_fails_edge_uids(self) -> None:
        with (
            mock.patch.object(firewall.registry, "names", return_value=[]),
            mock.patch.object(
                firewall.config_mod,
                "load",
                side_effect=errors.GuardenError("bad config", errors.HOST_NOT_AS_ASSUMED),
            ),
        ):
            with self.assertRaises(errors.GuardenError):
                firewall.edge_uids([])


class FilterSetTest(unittest.TestCase):
    def test_publications_has_no_filter_set(self) -> None:
        self.assertFalse(hasattr(publications, "_filter_set"))

    def test_weedr_filter_set_warns_and_continues(self) -> None:
        record = _record("app-production", 1001, {"web": 20006})
        failures = [
            errors.GuardenError("render boom", errors.HOST_NOT_AS_ASSUMED),
            OSError("disk boom"),
            RuntimeError("render boom"),
        ]
        for failure in failures:
            with self.subTest(failure=failure):
                stderr = io.StringIO()
                with (
                    mock.patch.object(weedr.registry, "load", return_value=record),
                    mock.patch.object(
                        weedr.config_mod, "load", return_value=SimpleNamespace()
                    ),
                    mock.patch.object(
                        weedr.firewall, "install", side_effect=failure
                    ),
                    redirect_stderr(stderr),
                ):
                    weedr._filter_set("app-production")
                self.assertIn(
                    "warning: firewall render failed for app-production", stderr.getvalue()
                )

    def test_weedr_filter_set_skips_a_host_with_no_set(self) -> None:
        record = _record("app-production")
        absent = SimpleNamespace(exists=lambda: False)
        with (
            mock.patch.object(weedr.registry, "load", return_value=record),
            mock.patch.object(weedr.firewall, "unit_installed", return_value=False),
            mock.patch.object(weedr.firewall, "SERVICES_CONF", absent),
            mock.patch.object(weedr.firewall, "install") as install,
        ):
            weedr._filter_set("app-production")
        install.assert_not_called()


class FirewallRulesCheckTest(unittest.TestCase):
    def test_an_ss_failure_is_loud(self) -> None:
        with mock.patch.object(firewallrules.registry, "names", return_value=[]):
            with mock.patch.object(
                firewallrules.tool,
                "call",
                return_value=SimpleNamespace(ok=False, stdout="", stderr="boom", returncode=1),
            ):
                with self.assertRaises(errors.GuardenError):
                    firewallrules.check()

    def test_an_ss_decode_failure_is_loud(self) -> None:
        with mock.patch.object(firewallrules.registry, "names", return_value=[]):
            with mock.patch.object(
                firewallrules.tool,
                "call",
                side_effect=errors.GuardenError("not utf-8", errors.HOST_NOT_AS_ASSUMED),
            ):
                with self.assertRaises(errors.GuardenError):
                    firewallrules.check()


if __name__ == "__main__":
    unittest.main()
