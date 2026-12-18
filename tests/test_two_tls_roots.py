"""Two TLS roles: renderer, tunnel ingress, hosts and cloudflare guards."""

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
        "cloudflare": SimpleNamespace(
            zone="zone-id",
            zone_name="example.com",
            virtual_network="",
            team_name="team",
            gateway_policy=False,
            dashboard_gateway_policy=False,
        ),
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
        "cloudflare": "none",
        "access": None,
        "cloudflare_approved": "",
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

    def test_private_hostname_has_no_ingress_row_but_config_stays(self):
        route = _route("hermes", "hermes.tunnel.example.net", cloudflare="private", cloudflare_approved="private")
        body = roots.render_tunnel([route], _config(), tunnel_id="tunnel-id")
        self.assertNotIn("hermes.tunnel.example.net", body)
        self.assertIn("- service: http_status:404", body)
        self.assertIn("tunnel: tunnel-id", body)

    def test_published_access_row_carries_audience_tags(self):
        route = _route(
            "app",
            "app.example.com",
            cloudflare="published",
            access=True,
            cloudflare_approved="published",
        )
        body = roots.render_tunnel(
            [route],
            _config(),
            access_aud={"app.example.com": "aud-123"},
            tunnel_id="tunnel-id",
        )
        self.assertIn('service: "https://10.0.2.2:443"', body)
        self.assertIn("required: true", body)
        self.assertIn('teamName: "team"', body)
        self.assertIn('- "aud-123"', body)

    def test_published_access_requires_state_audience(self):
        route = _route(
            "app",
            "app.example.com",
            cloudflare="published",
            access=True,
            cloudflare_approved="published",
        )
        with self.assertRaises(errors.GuardenError):
            roots.render_tunnel([route], _config(), access_aud={}, tunnel_id="tunnel-id")

    def test_published_without_access_has_no_access_block(self):
        route = _route(
            "app",
            "app.example.com",
            cloudflare="published",
            cloudflare_approved="published-public",
        )
        body = roots.render_tunnel([route], _config(), tunnel_id="tunnel-id")
        self.assertNotIn("access:", body)
        self.assertIn("noTLSVerify: true", body)

    def test_private_route_has_no_ingress_row_without_approval(self):
        route = _route("hermes", "hermes.example.net", cloudflare="private")
        body = roots.render_tunnel([route], _config(), tunnel_id="tunnel-id")
        self.assertNotIn("hermes.example.net", body)
        self.assertIn("- service: http_status:404", body)

    def test_private_preview_has_no_ingress_row(self):
        route = _route(
            "web", "preview.web", ref="alpha", cloudflare="private"
        )
        body = roots.render_tunnel([route], _config(), tunnel_id="tunnel-id")
        self.assertNotIn("preview.web", body)
        self.assertIn("- service: http_status:404", body)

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
    def test_hosts_use_config_alias_and_include_localhost_preview_dashboard(self):
        config = _config(edge=SimpleNamespace(dashboard="tunnel", origin_allowlist="off"))
        routes = [
            _route("web", "web.tunnel.example.net", cloudflare="private", cloudflare_approved="private"),
            _route("preview", "preview.web", ref="ref", cloudflare="private"),
        ]
        body = roots.render_hosts(
            routes, config, dashboard_host="traefik.tunnel.example.net"
        )
        self.assertIn("127.0.0.1 localhost", body)
        self.assertIn("::1 localhost", body)
        self.assertIn("10.0.2.2 web.tunnel.example.net", body)
        self.assertIn("10.0.2.2 preview.web", body)
        self.assertIn("10.0.2.2 traefik.tunnel.example.net", body)

    def test_hosts_use_configured_alias_not_literal(self):
        config = _config(alias="192.0.2.10")
        routes = [
            _route(
                "web",
                "web.tunnel.example.net",
                cloudflare="private",
                cloudflare_approved="private",
            )
        ]
        body = roots.render_hosts(routes, config)
        self.assertIn("192.0.2.10 web.tunnel.example.net", body)
        self.assertNotIn("10.0.2.2", body)

    def test_renderers_do_not_rescan_slices_or_registry(self):
        config = _config()
        routes = [
            _route(
                "web",
                "web.tunnel.example.net",
                cloudflare="private",
                cloudflare_approved="private",
            ),
            _route("preview", "preview.web", ref="ref"),
        ]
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
        self.assertIn("10.0.2.2 web.tunnel.example.net", hosts)
        self.assertNotIn("preview.web", hosts)


class CloudflareStateAndApprovalOverlayTest(unittest.TestCase):
    def test_recorded_clears_stale_slice_approval(self):
        record = SimpleNamespace(
            route_destinations={},
            route_hosts={"web": "staging.example.com"},
            cloudflare_routes={"web": "private"},
        )
        routes = [{"label": "web", "host": "web.example.com", "destination": "tunnel", "cloudflare": "private", "cloudflare_approved": "published"}]
        with mock.patch.object(roots.registry, "load", return_value=record):
            out = roots._recorded("svc", routes)
        self.assertEqual(out[0]["host"], "staging.example.com")
        self.assertEqual(out[0]["cloudflare_approved"], "private")
        record.cloudflare_routes = {}
        with mock.patch.object(roots.registry, "load", return_value=record):
            out = roots._recorded("svc", routes)
        self.assertEqual(out[0]["cloudflare_approved"], "")

    def test_recorded_without_record_renders_nothing(self):
        routes = [{"label": "web", "host": "web.example.com", "destination": "tunnel", "cloudflare": "private", "cloudflare_approved": "private"}]
        with mock.patch.object(roots.registry, "load", return_value=None):
            self.assertEqual(roots._recorded("svc", routes), [])

    def test_state_access_audience_is_read(self):
        import tempfile
        from pathlib import Path as PathlibPath
        with tempfile.TemporaryDirectory() as directory:
            path = PathlibPath(directory) / "state.toml"
            path.write_text(
                'version = 1\n'
                '[resources."access_app:app.example.com"]\n'
                'id = "id"\n'
                'kind = "access_app"\n'
                'host = "app.example.com"\n'
                'aud = "aud-123"\n',
                encoding="utf-8",
            )
            with mock.patch.object(roots.paths, "CLOUDFLARE_STATE", path):
                self.assertEqual(roots._cloudflare_access_auds(), {"app.example.com": "aud-123"})
                self.assertTrue(roots._cloudflare_has_access("app.example.com"))


    def test_published_preview_uses_published_class_with_access(self):
        config = _config()
        preview_route = _route(
            "web",
            "preview.example.com",
            ref="alpha",
            cloudflare="published",
            access=True,
            cloudflare_approved="",
        )
        roots._validate_cloudflare_routes(config, "app", [preview_route])
        body = roots.render_tunnel(
            [preview_route],
            config,
            tunnel_id="tunnel-id",
            access_aud={"preview.example.com": "aud-preview"},
        )
        self.assertIn('hostname: "preview.example.com"', body)
        self.assertIn("access:", body)
        self.assertIn('- "aud-preview"', body)
        self.assertIn("noTLSVerify: true", body)

    def test_hosts_exclude_published_and_default_ingress_hosts(self):
        config = _config()
        routes = [
            _route("pub", "app.example.com", cloudflare="published", cloudflare_approved="published-public"),
            _route("plain", "plain.tunnel.example.net"),
        ]
        body = roots.render_hosts(routes, config)
        self.assertNotIn("app.example.com", body)
        self.assertNotIn("plain.tunnel.example.net", body)
        self.assertIn("127.0.0.1 localhost", body)


class CloudflareRouteValidationTest(unittest.TestCase):
    def test_edge_host_under_tunnel_domain_is_refused_for_acme(self):
        route = _route("web", "web.tunnel.example.net", destination="edge", cloudflare="none")
        with self.assertRaises(errors.GuardenError):
            roots._validate_cloudflare_routes(_config(), "app", [route])

    def test_cloudflare_private_requires_tunnel_destination_without_approval(self):
        good = _route("web", "web.example.net", cloudflare="private")
        roots._validate_cloudflare_routes(_config(), "app", [good])

        wrong_dest = dict(good, destination="edge")
        with self.assertRaises(errors.GuardenError):
            roots._validate_cloudflare_routes(_config(), "app", [wrong_dest])
        tcp = dict(good, protocol="tcp")
        with self.assertRaises(errors.GuardenError):
            roots._validate_cloudflare_routes(_config(), "app", [tcp])

    def test_published_host_outside_zone_is_refused(self):
        route = _route(
            "app",
            "app.elsewhere.example",
            cloudflare="published",
            cloudflare_approved="published-public",
        )
        with self.assertRaises(errors.GuardenError):
            roots._validate_cloudflare_routes(_config(), "app", [route])

    def test_access_request_refused_with_published_public_approval(self):
        route = _route(
            "app",
            "app.example.com",
            cloudflare="published",
            access=True,
            cloudflare_approved="published-public",
        )
        with self.assertRaises(errors.GuardenError):
            roots._validate_cloudflare_routes(_config(), "app", [route])


if __name__ == "__main__":
    unittest.main()
