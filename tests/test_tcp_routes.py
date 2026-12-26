"""Per-service TCP routes through the edge: the manifest key, the claim table,
the Traefik rows and the firewall consequences."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import errors, firewall, manifest, modules, overrides, roots, tcpslots


def _manifest(text: str) -> manifest.Manifest:
    directory = tempfile.TemporaryDirectory()
    path = Path(directory.name) / "service.yml"
    path.write_text(text, encoding="utf-8")
    try:
        return manifest.read(path)
    finally:
        directory.cleanup()


def _route(label: str, destinations: list[str], protocol: str = "tcp", **extra) -> dict:
    return {
        "label": label,
        "host": label,
        "target": "10.0.2.2:20006",
        "protocol": protocol,
        "destinations": destinations,
        **extra,
    }


class ManifestProtocolTest(unittest.TestCase):
    def test_protocol_defaults_to_http(self) -> None:
        document = _manifest(
            "units: compose.yaml\nroutes:\n  - container: web\n    port: 3000\n    host: web\n"
        )
        self.assertEqual(document.routes[0].protocol, "http")

    def test_tcp_parses_and_dumps(self) -> None:
        document = _manifest(
            "units: compose.yaml\nroutes:\n  - container: socks\n    port: 1080\n"
            "    host: socks\n    protocol: tcp\n"
        )
        self.assertEqual(document.routes[0].protocol, "tcp")
        dumped = manifest._dump(document)
        self.assertIn("protocol: tcp", dumped)

    def test_a_combined_manifest_keeps_the_names_its_apps_ask_for(self) -> None:
        documents = [
            _manifest("units: compose.yaml\nenv: [SHARED, WEB]\n"),
            _manifest("units: compose.yaml\nenv: [SHARED, API]\n"),
        ]
        combined = manifest.combine(documents, Path("/srv/app"))
        self.assertEqual(combined.env, ["SHARED", "WEB", "API"])
        self.assertIn("env:\n- SHARED\n- WEB\n- API", manifest._dump(combined))

    def test_unknown_protocol_is_refused(self) -> None:
        with self.assertRaises(Exception) as caught:
            _manifest(
                "units: compose.yaml\nroutes:\n  - container: web\n    port: 3000\n"
                "    host: web\n    protocol: quic\n"
            )
        self.assertIn("protocol", str(caught.exception))

    def test_auth_on_tcp_is_refused(self) -> None:
        with self.assertRaises(Exception) as caught:
            _manifest(
                "units: compose.yaml\nroutes:\n  - container: socks\n    port: 1080\n"
                "    host: socks\n    protocol: tcp\n    auth: true\n"
            )
        self.assertIn("auth", str(caught.exception))

    def test_a_duplicate_host_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            _manifest(
                "units: compose.yaml\nroutes:\n"
                "  - container: web\n    port: 1080\n    host: socks\n    protocol: tcp\n"
                "  - container: api\n    port: 1081\n    host: socks\n    protocol: tcp\n"
            )
        self.assertIn("declared twice", str(caught.exception))

    def test_one_container_may_not_mix_http_and_tcp(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            _manifest(
                "units: compose.yaml\nroutes:\n"
                "  - container: web\n    port: 3000\n    host: web\n"
                "  - container: web\n    port: 1080\n    host: socks\n    protocol: tcp\n"
            )
        self.assertIn("both an HTTP and a TCP", str(caught.exception))


class OverridesTcpTest(unittest.TestCase):
    def test_round_trip(self) -> None:
        granted = overrides.Overrides(tcp_routes={"socks": "tcp0"})
        document = granted.to_document()
        self.assertEqual(document["tcp"], {"routes": {"socks": "tcp0"}})

    def test_a_bad_slot_name_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            overrides._tcp_routes({"socks": "../etc"}, "[tcp]")


class ModuleTcpIngressTest(unittest.TestCase):
    def module(self) -> modules.Module:
        return modules.Module(
            name="gate-traefik",
            directory=Path("/nonexistent"),
            requires=(),
            services=(
                modules.Service(
                    name="traefik-production",
                    ingress=("web:80/tcp",),
                    api=False,
                    tcp_ingress=("tcp0:1080/tcp", "tcp1:1081/tcp"),
                ),
            ),
            switches=(),
        )

    def test_tcp_forwards_are_separate_from_ingress(self) -> None:
        module = self.module()
        self.assertEqual(module.ingress_for("traefik-production"), [("web", 80, "tcp")])
        self.assertEqual(
            module.tcp_ingress_for("traefik-production"),
            [("tcp0", 1080, "tcp"), ("tcp1", 1081, "tcp")],
        )

    def test_tcp_slots_read_the_module_pool(self) -> None:
        config = SimpleNamespace(modules=("gate-traefik",))
        with mock.patch.object(modules, "read", return_value=self.module()):
            found = modules.tcp_slots(config)
        self.assertEqual([slot.entrypoint for slot in found], ["tcp0", "tcp1"])
        self.assertEqual(found[0].port, 1080)


class TcpEdgeRenderTest(unittest.TestCase):
    def test_tcp_row_has_no_http_auth_even_with_a_minted_login(self) -> None:
        body = roots.render_service(
            "app",
            [_route("socks", ["edge"])],
            ["websecure"],
            provider=None,
            basicauthed=True,
            tcp_slots={"socks": "tcp0"},
        )
        self.assertIn("tcp:", body)
        self.assertIn("HostSNI(`*`)", body)
        self.assertIn("tcp0", body)
        self.assertIn("address: \"10.0.2.2:20006\"", body)
        self.assertNotIn("basicAuth", body)
        self.assertNotIn("http:", body)

    def test_unclaimed_tcp_route_renders_nothing(self) -> None:
        body = roots.render_service(
            "app", [_route("socks", ["edge"])], ["websecure"], provider=None
        )
        self.assertEqual(body, "")

    def test_loopback_tcp_route_renders_nothing(self) -> None:
        body = roots.render_service(
            "app",
            [_route("socks", ["loopback"])],
            ["websecure"],
            provider=None,
            tcp_slots={"socks": "tcp0"},
        )
        self.assertEqual(body, "")

    def test_a_preview_instance_tcp_route_renders_nothing(self) -> None:
        body = roots.render_service(
            "app",
            [_route("socks", ["edge"], ref="feature/x")],
            ["websecure"],
            provider=None,
            tcp_slots={"socks": "tcp0"},
        )
        self.assertEqual(body, "")


class TcpTunnelRenderTest(unittest.TestCase):
    def test_a_tcp_tunnel_row_targets_the_slot_publication(self) -> None:
        config = SimpleNamespace(
            tunnel_domain="tunnel.example", alias="10.0.2.2", tunnel_id=None
        )
        route = _route("socks", ["tunnel"], tcp_entrypoint="tcp0")
        body = roots.render_tunnel(
            [route], config, tcp_publications={"tcp0": 20010}
        )
        self.assertIn('hostname: "socks"', body)
        self.assertIn('service: "tcp://10.0.2.2:20010"', body)
        self.assertNotIn("http://", body)

    def test_an_unclaimed_tcp_tunnel_row_is_not_rendered(self) -> None:
        config = SimpleNamespace(
            tunnel_domain="tunnel.example", alias="10.0.2.2", tunnel_id=None
        )
        body = roots.render_tunnel(
            [_route("socks", ["tunnel"])], config, tcp_publications={}
        )
        self.assertEqual(body, "")


class TcpSlotsClaimsTest(unittest.TestCase):
    def claim(self, granted, facts, names=("app",)):
        with mock.patch.object(tcpslots.registry, "names", return_value=list(names)):
            with mock.patch.object(
                tcpslots.registry, "load", return_value=SimpleNamespace(route_destinations={})
            ):
                with mock.patch.object(
                    tcpslots.overrides, "load", return_value=overrides.Overrides(
                        tcp_routes=granted
                    )
                ):
                    with mock.patch.object(tcpslots, "slice_facts", return_value=facts):
                        with mock.patch.object(
                            tcpslots,
                            "slots_by_entrypoint",
                            return_value={"tcp0": modules.TcpSlot(
                                "gate-traefik", "traefik-production", "tcp0", 1080
                            )},
                        ):
                            return tcpslots.claims(SimpleNamespace(modules=()))

    def test_a_tcp_claim_on_a_tcp_route_is_effective(self) -> None:
        found = self.claim({"socks": "tcp0"}, {"socks": ("tcp", "edge")})
        self.assertEqual([(c.label, c.destination) for c in found], [("socks", "edge")])

    def test_a_claim_on_an_http_route_is_inert(self) -> None:
        found = self.claim({"web": "tcp0"}, {"web": ("http", "edge")})
        self.assertEqual(found, [])

    def test_a_stale_slot_is_inert(self) -> None:
        with mock.patch.object(tcpslots.registry, "names", return_value=["app"]):
            with mock.patch.object(
                tcpslots.registry, "load", return_value=SimpleNamespace(route_destinations={})
            ):
                with mock.patch.object(
                    tcpslots.overrides, "load", return_value=overrides.Overrides(
                        tcp_routes={"socks": "tcp9"}
                    )
                ):
                    with mock.patch.object(tcpslots, "slots_by_entrypoint", return_value={}):
                        self.assertEqual(tcpslots.claims(SimpleNamespace(modules=())), [])


class FirewallTcpTest(unittest.TestCase):
    def claim(self, destination: str) -> SimpleNamespace:
        return SimpleNamespace(
            service="app-staging",
            label="socks",
            entrypoint="tcp0",
            port=1080,
            destination=destination,
            edge_service="traefik-production",
        )

    def test_only_an_edge_claim_becomes_a_public_grant(self) -> None:
        with mock.patch.object(firewall.registry, "names", return_value=[]):
            with mock.patch.object(
                firewall.tcpslots, "claims", return_value=[self.claim("edge")]
            ):
                with mock.patch.object(
                    firewall.tcpslots, "edge_publication", return_value=20010
                ):
                    grants = firewall.collect()
        self.assertEqual(len(grants), 1)
        self.assertEqual(grants[0].port, 1080)
        self.assertEqual(grants[0].publication, 20010)
        self.assertEqual(grants[0].service, "traefik-production")

    def test_a_tunnel_claim_renders_no_public_grant(self) -> None:
        with mock.patch.object(firewall.registry, "names", return_value=[]):
            with mock.patch.object(
                firewall.tcpslots, "claims", return_value=[self.claim("tunnel")]
            ):
                grants = firewall.collect()
        self.assertEqual(grants, [])

    def test_a_tunnel_claim_gets_a_cloudflared_accept_on_the_slot(self) -> None:
        with mock.patch.object(
            firewall.tcpslots, "claims", return_value=[self.claim("tunnel")]
        ):
            with mock.patch.object(
                firewall.tcpslots, "edge_publication", return_value=20010
            ):
                with mock.patch.object(firewall, "tunnel_connector_uids", return_value={1200}):
                    lines = firewall.tunnel_slot_accept_lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("uid-owner 1200", lines[0])
        self.assertIn("dport 20010", lines[0])


if __name__ == "__main__":
    unittest.main()
