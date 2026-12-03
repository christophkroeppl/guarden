"""shared-routes.toml.j2: loopback routes get their own [[loopback]] table."""

import tomllib
import unittest

from guarden import render, roots


class SharedRoutesTemplateLoopbackTest(unittest.TestCase):
    def test_loopback_route_emits_own_table_header(self):
        body = render.render_template(
            "shared-routes.toml.j2",
            service="svc",
            project="proj",
            track="staging",
            basicauth=False,
            rows=[
                {
                    "container": "web",
                    "port": 8080,
                    "publication": 21000,
                    "host": "web.example.com",
                    "label": "web",
                    "auth": False,
                    "target": "svc:21000",
                    "destination": "edge",
                    "ref": "",
                },
                {
                    "container": "web",
                    "port": 8080,
                    "publication": 22000,
                    "host": "web-tunnel.example.com",
                    "label": "web",
                    "auth": False,
                    "target": "svc:22000",
                    "destination": "tunnel",
                    "ref": "",
                },
                {
                    "container": "web",
                    "port": 8080,
                    "publication": 21000,
                    "host": "web.example.com",
                    "label": "web",
                    "auth": False,
                    "target": "svc:21000",
                    "destination": "loopback",
                    "ref": "",
                },
            ],
        )

        parsed = tomllib.loads(body)
        self.assertEqual(len(parsed.get("traefik", [])), 1)
        self.assertEqual(len(parsed.get("cloudflared", [])), 1)
        self.assertEqual(len(parsed.get("loopback", [])), 1)
        self.assertEqual(parsed["traefik"][0]["destination"], "edge")
        self.assertEqual(parsed["cloudflared"][0]["destination"], "tunnel")
        self.assertEqual(parsed["loopback"][0]["destination"], "loopback")


class SharedRoutesNormalizeLoopbackTest(unittest.TestCase):
    def test_normalize_routes_preserves_loopback_destination(self):
        raw = {
            "container": {"name": "web", "port": 8080, "publication": 21000},
            "traefik": [
                {
                    "host": "web.example.com",
                    "label": "web",
                    "target": "svc:21000",
                    "destination": "edge",
                }
            ],
            "cloudflared": [
                {
                    "host": "web-tunnel.example.com",
                    "label": "web",
                    "target": "svc:22000",
                    "destination": "tunnel",
                }
            ],
            "loopback": [{"destination": "loopback"}],
        }

        routes = roots._normalize_routes(raw)

        by_destination = {route["destination"]: route for route in routes}
        self.assertEqual(set(by_destination), {"edge", "tunnel", "loopback"})
        self.assertEqual(by_destination["edge"]["host"], "web.example.com")
        self.assertEqual(by_destination["tunnel"]["host"], "web-tunnel.example.com")
        self.assertEqual(by_destination["loopback"]["destination"], "loopback")
