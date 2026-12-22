"""Two TLS roles: the tunnel ingress, the hosts file, and the edge-host check."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from guarden import errors, roots


def _config(**extra):
    base = {
        "tunnel_domain": "tunnel.example.net",
        "alias": "10.0.2.2",
        "modules": ("cloudflared",),
        "tunnel_id": "tunnel-id",
        "edge": SimpleNamespace(dashboard="off", origin_allowlist="off"),
    }
    base.update(extra)
    return SimpleNamespace(**base)


def _route(label, host, **extra):
    route = {
        "label": label,
        "host": host,
        "destination": "tunnel",
        "protocol": "http",
        "target": f"app:{label}",
    }
    route.update(extra)
    return route


class RenderTunnelTest(unittest.TestCase):
    def test_default_https_row_has_origin_tls_and_host_header(self):
        body = roots.render_tunnel(
            [_route("web", "web.tunnel.example.net")],
            _config(),
            tunnel_id="tunnel-id",
        )
        self.assertIn('service: "https://10.0.2.2:443"', body)
        self.assertIn("noTLSVerify: true", body)
        self.assertIn('httpHostHeader: "web.tunnel.example.net"', body)
        self.assertNotIn("http://", body)

    def test_a_formerly_private_route_renders_an_ingress_row(self):
        route = _route("hermes", "hermes.tunnel.example.net", cloudflare="private")
        body = roots.render_tunnel([route], _config(), tunnel_id="tunnel-id")
        self.assertIn('hostname: "hermes.tunnel.example.net"', body)
        self.assertIn('service: "https://10.0.2.2:443"', body)
        self.assertIn("noTLSVerify: true", body)

    def test_a_formerly_published_route_carries_no_access_block(self):
        route = _route(
            "app", "app.example.com", cloudflare="published", access=True
        )
        body = roots.render_tunnel([route], _config(), tunnel_id="tunnel-id")
        self.assertIn('hostname: "app.example.com"', body)
        self.assertNotIn("access:", body)
        self.assertNotIn("teamName", body)

    def test_preview_route_renders_a_preview_row(self):
        route = _route("web", "preview.web", ref="alpha")
        body = roots.render_tunnel([route], _config(), tunnel_id="tunnel-id")
        self.assertIn('hostname: "preview.web"', body)
        self.assertIn('service: "https://10.0.2.2:443"', body)

    def test_tunnel_id_renders_the_tunnel_line(self):
        body = roots.render_tunnel(
            [_route("web", "web.tunnel.example.net")],
            _config(),
            tunnel_id="tunnel-id",
        )
        self.assertIn("tunnel: tunnel-id", body.splitlines())

    def test_tcp_route_remains_plaintext_slot(self):
        route = _route(
            "socks",
            "socks.example.net",
            protocol="tcp",
            tcp_entrypoint="tcp0",
        )
        body = roots.render_tunnel(
            [route],
            _config(),
            tunnel_id="tunnel-id",
            tcp_publications={"tcp0": 20010},
        )
        self.assertIn('service: "tcp://10.0.2.2:20010"', body)
        self.assertNotIn("originRequest", body)


class RenderHostsTest(unittest.TestCase):
    def test_hosts_carry_dashboard_and_every_http_host_without_localhost(self):
        config = _config(edge=SimpleNamespace(dashboard="tunnel", origin_allowlist="off"))
        routes = [_route("web", "web.tunnel.example.net", cloudflare="private")]
        body = roots.render_hosts(routes, config, dashboard_host="traefik.tunnel.example.net")
        self.assertNotIn("127.0.0.1 localhost", body)
        self.assertNotIn("::1 localhost", body)
        host_lines = [line for line in body.splitlines() if line.startswith("10.0.2.2 ")]
        self.assertEqual(
            host_lines,
            [
                "10.0.2.2 traefik.tunnel.example.net",
                "10.0.2.2 web.tunnel.example.net",
            ],
        )

    def test_hosts_use_configured_alias_not_literal(self):
        config = _config(
            alias="192.0.2.10",
            edge=SimpleNamespace(dashboard="tunnel", origin_allowlist="off"),
        )
        body = roots.render_hosts([], config, dashboard_host="traefik.tunnel.example.net")
        self.assertIn("192.0.2.10 traefik.tunnel.example.net", body)
        self.assertNotIn("10.0.2.2", body)

    def test_hosts_lowercase_deduplicate_and_keep_first_occurrence(self):
        config = _config()
        routes = [
            _route("web", "Web.Tunnel.Example.NET"),
            _route("web-preview", "web.tunnel.example.net", ref="alpha"),
            _route("api", "api.tunnel.example.net"),
            _route("api-again", "api.tunnel.example.net"),
        ]
        hosts = roots.render_hosts(
            routes, config, dashboard_host="traefik.tunnel.example.net"
        )
        host_lines = [line for line in hosts.splitlines() if line.startswith("10.0.2.2 ")]
        self.assertEqual(
            host_lines,
            [
                "10.0.2.2 traefik.tunnel.example.net",
                "10.0.2.2 web.tunnel.example.net",
                "10.0.2.2 api.tunnel.example.net",
            ],
        )
        tunnel = roots.render_tunnel(routes, config, tunnel_id="tunnel-id")
        self.assertEqual(tunnel.count('hostname: "web.tunnel.example.net"'), 1)
        self.assertEqual(tunnel.count('hostname: "api.tunnel.example.net"'), 1)

    def test_tcp_tunnel_routes_are_excluded_from_hosts(self):
        config = _config()
        route = _route("socks", "socks.example.net", protocol="tcp", tcp_entrypoint="tcp0")
        tunnel = roots.render_tunnel(
            [route],
            config,
            tunnel_id="tunnel-id",
            tcp_publications={"tcp0": 20010},
        )
        self.assertIn('hostname: "socks.example.net"', tunnel)
        self.assertIn('service: "tcp://10.0.2.2:20010"', tunnel)
        hosts = roots.render_hosts([route], config)
        self.assertNotIn("socks.example.net", hosts)

    def test_hosts_creation_matches_tunnel_for_dashboard_only_and_empty(self):
        route = _route("web", "web.tunnel.example.net")
        dashboard = "traefik.tunnel.example.net"
        no_module = _config(modules=())
        self.assertEqual(roots.render_tunnel([], no_module), "")
        self.assertEqual(roots.render_hosts([], no_module), "")
        self.assertEqual(
            roots.render_hosts([], no_module, dashboard_host=dashboard), ""
        )
        self.assertNotEqual(roots.render_tunnel([route], no_module), "")
        self.assertIn(
            "10.0.2.2 web.tunnel.example.net",
            roots.render_hosts([route], no_module),
        )
        with_module = _config(modules=("cloudflared",))
        self.assertNotEqual(roots.render_tunnel([], with_module), "")
        self.assertEqual(roots.render_hosts([], with_module), "")
        self.assertIn(
            "10.0.2.2 traefik.tunnel.example.net",
            roots.render_hosts([], with_module, dashboard_host=dashboard),
        )

    def test_tcp_only_tunnel_config_exists_without_a_hosts_file_when_module_absent(self):
        config = _config(modules=())
        route = _route(
            "socks",
            "socks.example.net",
            protocol="tcp",
            tcp_entrypoint="tcp0",
        )
        tunnel = roots.render_tunnel(
            [route], config, tcp_publications={"tcp0": 20010}
        )
        self.assertIn('hostname: "socks.example.net"', tunnel)
        self.assertEqual(roots.render_hosts([route], config), "")

    def test_renderers_do_not_rescan_slices_or_registry(self):
        config = _config()
        routes = [_route("preview", "preview.web", ref="ref")]
        with mock.patch.object(
            roots, "slices", side_effect=AssertionError("renderer rescanned slices")
        ):
            with mock.patch.object(
                roots.registry,
                "load",
                side_effect=AssertionError("renderer rescanned registry"),
            ):
                tunnel = roots.render_tunnel(routes, config, tunnel_id="tunnel-id")
                hosts = roots.render_hosts(routes, config)
        self.assertIn('hostname: "preview.web"', tunnel)
        self.assertIn("10.0.2.2 preview.web", hosts)
        self.assertNotIn("localhost", hosts)


class RecordedTest(unittest.TestCase):
    def test_record_overrides_host_and_destination(self):
        record = SimpleNamespace(
            route_destinations={"web": "tunnel"},
            route_hosts={"web": "staging.example.com"},
        )
        routes = [{"label": "web", "host": "web.example.com", "destination": "edge"}]
        with mock.patch.object(roots.registry, "load", return_value=record):
            out = roots._recorded("svc", routes)
        self.assertEqual(out[0]["host"], "staging.example.com")
        self.assertEqual(out[0]["destination"], "tunnel")
        self.assertNotIn("cloudflare_approved", out[0])

    def test_recorded_without_record_renders_nothing(self):
        routes = [{"label": "web", "host": "web.example.com", "destination": "tunnel"}]
        with mock.patch.object(roots.registry, "load", return_value=None):
            self.assertEqual(roots._recorded("svc", routes), [])


class EdgeHostValidationTest(unittest.TestCase):
    def test_edge_host_under_tunnel_domain_is_refused_for_acme(self):
        route = _route("web", "web.tunnel.example.net", destination="edge")
        with self.assertRaises(errors.GuardenError) as caught:
            roots._validate_edge_hosts(_config(), "app", [route])
        self.assertIn("app", str(caught.exception))
        self.assertIn("web.tunnel.example.net", str(caught.exception))

    def test_tunnel_host_under_tunnel_domain_is_allowed(self):
        route = _route("web", "web.tunnel.example.net", destination="tunnel")
        roots._validate_edge_hosts(_config(), "app", [route])

    def test_tcp_edge_host_under_tunnel_domain_is_allowed(self):
        route = _route(
            "socks",
            "socks.tunnel.example.net",
            destination="edge",
            protocol="tcp",
        )
        roots._validate_edge_hosts(_config(), "app", [route])

    def test_dashboard_route_host_collision_is_refused(self):
        with self.assertRaises(errors.GuardenError) as caught:
            roots._validate_dashboard_host(
                "app", [{"host": "traefik.tunnel.example.net"}], "traefik.tunnel.example.net"
            )
        self.assertIn("app", str(caught.exception))
        self.assertIn("traefik.tunnel.example.net", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
