"""The tunnel_domain invariant and the dashboard host reservation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import errors, manifest, overrides, publications, roots, service, weedr


def _track(host_prefix: str = ""):
    return SimpleNamespace(name="production", host_prefix=host_prefix)


def _config(**extra):
    track = extra.pop("track", _track())
    base = {
        "tunnel_domain": "tunnel.example.net",
        "domain": "example.com",
        "modules": ("cloudflared",),
        "edge": SimpleNamespace(dashboard="off", origin_allowlist="off"),
        "tracks": (track,),
    }
    base.update(extra)
    return SimpleNamespace(**base)


def _manifest(hosts: list[str], protocol: str = "http"):
    return manifest.Manifest(
        source=Path("/tmp/service.yml"),
        project="app",
        units=None,
        routes=[
            manifest.Route(
                container=f"c{index}",
                port=3000 + index,
                host=host,
                auth=False,
                protocol=protocol,
            )
            for index, host in enumerate(hosts)
        ],
    )


class HostUnderTunnelDomainTest(unittest.TestCase):
    def test_matches_exact_and_child_names_case_insensitively(self) -> None:
        config = _config()
        self.assertTrue(publications.host_under_tunnel_domain(config, "tunnel.example.net"))
        self.assertTrue(
            publications.host_under_tunnel_domain(config, "APP.TUNNEL.EXAMPLE.NET")
        )
        self.assertFalse(
            publications.host_under_tunnel_domain(config, "public.example.com")
        )
        self.assertFalse(publications.host_under_tunnel_domain(config, "nottunnel.example.net"))

    def test_an_empty_tunnel_domain_matches_nothing(self) -> None:
        self.assertFalse(
            publications.host_under_tunnel_domain(_config(tunnel_domain=""), "example.com")
        )


class IngestTunnelDomainTest(unittest.TestCase):
    def test_ingest_refuses_an_edge_route_under_tunnel_domain(self) -> None:
        host = "app.tunnel.example.net"
        with mock.patch.object(service, "_others", return_value=[]):
            with self.assertRaises(errors.GuardenError) as caught:
                service.check_hosts(
                    "app-production",
                    _manifest([host]),
                    _track(),
                    _config(),
                    {host: "edge"},
                )
        message = str(caught.exception)
        self.assertIn("app-production", message)
        self.assertIn(host, message)

    def test_ingest_allows_a_tunnel_route_under_tunnel_domain(self) -> None:
        host = "app.tunnel.example.net"
        with mock.patch.object(service, "_others", return_value=[]):
            allocated = service.check_hosts(
                "app-production",
                _manifest([host]),
                _track(),
                _config(),
                {host: "tunnel"},
            )
        self.assertEqual(allocated, {host: host})

    def test_ingest_allows_a_tcp_edge_route_under_tunnel_domain(self) -> None:
        host = "socks.tunnel.example.net"
        with mock.patch.object(service, "_others", return_value=[]):
            allocated = service.check_hosts(
                "app-production",
                _manifest([host], protocol="tcp"),
                _track(),
                _config(),
                {host: "edge"},
            )
        self.assertEqual(allocated, {host: host})

    def test_track_prefix_induced_violation_is_refused(self) -> None:
        track = _track("tunnel.")
        with mock.patch.object(service, "_others", return_value=[]):
            with self.assertRaises(errors.GuardenError) as caught:
                service.check_hosts(
                    "app-production",
                    _manifest(["example.net"]),
                    track,
                    _config(track=track),
                    {"example.net": "edge"},
                )
        message = str(caught.exception)
        self.assertIn("app-production", message)
        self.assertIn("tunnel.example.net", message)

    def test_positive_edge_host_outside_the_domain_is_allowed(self) -> None:
        host = "public.example.com"
        with mock.patch.object(service, "_others", return_value=[]):
            allocated = service.check_hosts(
                "app-production",
                _manifest([host]),
                _track(),
                _config(),
                {host: "edge"},
            )
        self.assertEqual(allocated, {host: host})


class ExposeTunnelDomainTest(unittest.TestCase):
    def _write(self, record, track, config, value):
        with mock.patch.object(
            weedr.overrides, "load", return_value=overrides.Overrides()
        ):
            with mock.patch.object(service, "_others", return_value=[]):
                with mock.patch.object(weedr.conf, "lock", return_value=mock.MagicMock()):
                    with mock.patch.object(weedr.registry, "save"):
                        with mock.patch.object(weedr.users, "group_id", return_value=0):
                            with mock.patch.object(weedr.firewall, "print_diff"):
                                with mock.patch.object(
                                    weedr.firewall, "install", return_value=None
                                ):
                                    with mock.patch.object(weedr.firewall, "load_set"):
                                        weedr._write_exposure(config, record, track, value)

    def test_expose_set_public_refuses_an_edge_route_under_tunnel_domain(self) -> None:
        host = "app.tunnel.example.net"
        record = SimpleNamespace(
            service="app-production",
            exposure=None,
            route_hosts={host: host},
            route_destinations={},
        )
        with self.assertRaises(errors.GuardenError) as caught:
            self._write(record, _track(), _config(), "public")
        message = str(caught.exception)
        self.assertIn("app-production", message)
        self.assertIn(host, message)

    def test_expose_unset_refuses_a_track_default_edge_under_tunnel_domain(self) -> None:
        host = "app.tunnel.example.net"
        record = SimpleNamespace(
            service="app-production",
            exposure="loopback",
            route_hosts={host: host},
            route_destinations={},
        )
        track = SimpleNamespace(name="production", host_prefix="", expose="edge", gated=True)
        with self.assertRaises(errors.GuardenError) as caught:
            self._write(record, track, _config(track=track), None)
        message = str(caught.exception)
        self.assertIn("app-production", message)
        self.assertIn(host, message)

    def test_expose_set_public_allows_a_tcp_edge_route_under_tunnel_domain(self) -> None:
        host = "socks.tunnel.example.net"
        record = SimpleNamespace(
            service="app-production",
            exposure=None,
            route_hosts={host: host},
            route_destinations={},
            app="",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "service.yml"
            path.write_text(
                "project: app\n"
                "units: .guarden/quadlet/\n"
                "routes:\n"
                "  - container: socks\n"
                "    port: 80\n"
                f"    host: {host}\n"
                "    protocol: tcp\n",
                encoding="utf-8",
            )
            with mock.patch.object(weedr.paths, "manifest_in_home", return_value=path):
                self._write(record, _track(), _config(), "public")
        self.assertEqual(record.route_destinations, {host: "edge"})


class DashboardReservationTest(unittest.TestCase):
    def test_service_cannot_claim_the_dashboard_host(self) -> None:
        dashboard = "traefik.tunnel.example.net"
        config = _config(
            edge=SimpleNamespace(dashboard="tunnel", origin_allowlist="off")
        )
        self.assertEqual(publications.dashboard_host(config), dashboard)
        with mock.patch.object(service, "_others", return_value=[]):
            with self.assertRaises(errors.GuardenError) as caught:
                service.check_hosts(
                    "app-production",
                    _manifest([dashboard]),
                    _track(),
                    config,
                    {dashboard: "tunnel"},
                )
        message = str(caught.exception)
        self.assertIn("app-production", message)
        self.assertIn(dashboard, message)
        self.assertIn("dashboard", message)

    def test_claim_route_hosts_cannot_claim_the_dashboard_host(self) -> None:
        dashboard = "traefik.tunnel.example.net"
        config = _config(
            edge=SimpleNamespace(dashboard="tunnel", origin_allowlist="off")
        )
        record = SimpleNamespace(service="app-production", route_hosts={})
        with mock.patch.object(service, "_others", return_value=[]):
            with self.assertRaises(errors.GuardenError) as caught:
                service.claim_route_hosts(
                    record,
                    _track(),
                    {dashboard: "tunnel"},
                    config=config,
                )
        self.assertIn(dashboard, str(caught.exception))

    def test_dashboard_off_reserves_nothing(self) -> None:
        self.assertEqual(publications.dashboard_host(_config()), "")
        self.assertEqual(publications.host_holders([], _config()), {})
        host = "traefik.tunnel.example.net"
        with mock.patch.object(service, "_others", return_value=[]):
            allocated = service.check_hosts(
                "app-production",
                _manifest([host]),
                _track(),
                _config(),
                {host: "tunnel"},
            )
        self.assertEqual(allocated, {host: host})

    def test_host_holders_reserve_the_dashboard_host_when_enabled(self) -> None:
        dashboard = "traefik.tunnel.example.net"
        config = _config(
            tunnel_domain="Tunnel.Example.NET",
            edge=SimpleNamespace(dashboard="tunnel", origin_allowlist="off"),
        )
        self.assertEqual(
            publications.host_holders([], config),
            {dashboard: publications.DASHBOARD_HOST_HOLDER},
        )

    def test_enabling_dashboard_over_a_colliding_route_is_refused(self) -> None:
        dashboard = "traefik.tunnel.example.net"
        config = _config(
            edge=SimpleNamespace(dashboard="tunnel", origin_allowlist="off")
        )
        with self.assertRaises(errors.GuardenError) as caught:
            roots._validate_dashboard_host(
                "app-production",
                [{"host": dashboard}],
                publications.dashboard_host(config),
            )
        self.assertIn("app-production", str(caught.exception))
        self.assertIn(dashboard, str(caught.exception))

    def test_dashboard_collision_guard_is_inactive_when_dashboard_is_off(self) -> None:
        dashboard = "traefik.tunnel.example.net"
        roots._validate_dashboard_host(
            "app-production",
            [{"host": dashboard}],
            publications.dashboard_host(_config()),
        )

    def test_roots_sync_refuses_dashboard_collision_before_writing(self) -> None:
        dashboard = "traefik.tunnel.example.net"
        config = SimpleNamespace(
            modules=(),
            tunnel_domain="tunnel.example.net",
            edge=SimpleNamespace(dashboard="tunnel", origin_allowlist="off"),
        )
        routes = [{"label": "app", "host": dashboard, "destination": "tunnel"}]
        with mock.patch.object(roots.config_mod, "load", return_value=config):
            with mock.patch.object(roots, "_entrypoints", return_value=["websecure"]):
                edge = SimpleNamespace(tunnel_entrypoint="", tunnel_tls_entrypoint="")
                with mock.patch.multiple(roots.modules_mod, tcp_slots=lambda _config: (),
                                         edge_services=lambda _enabled: [(None, edge)]):
                    with mock.patch.object(
                        roots, "slices", return_value={"app-production": routes}
                    ):
                        with mock.patch.object(roots, "_recorded", return_value=routes):
                            with mock.patch.object(
                                roots, "write", side_effect=AssertionError("wrote a route")
                            ):
                                with self.assertRaises(errors.GuardenError) as caught:
                                    roots.sync()
        self.assertIn("app-production", str(caught.exception))
        self.assertIn(dashboard, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
