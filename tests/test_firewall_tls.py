"""Connector-scoped tunnel TLS firewall rendering."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest import mock

from guarden import firewall


def _service(name: str, tunnel_tls: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        ingress=(),
        tcp_ingress=(),
        api=False,
        tunnel_entrypoint="",
        tunnel_tls_entrypoint=tunnel_tls,
    )


def _record(service: str, uid: int, publication: dict[str, int], **extra) -> SimpleNamespace:
    values = {
        "service": service,
        "uid": uid,
        "publication": publication,
        "instances": {},
        "route_destinations": {},
        "control_surface": False,
        "installed_by": None,
        "edges": {},
        "firewall_requested": [],
        "route_hosts": {},
        "app": "",
    }
    values.update(extra)
    return SimpleNamespace(**values)


class FirewallTlsFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.edge_entry = _service("traefik-production", tunnel_tls="warpsecure")
        self.edge_module = SimpleNamespace(
            name="gate-traefik",
            services=(self.edge_entry,),
        )
        self.tunnel_module = SimpleNamespace(
            name="cloudflared",
            services=(_service("cloudflared-production"),),
        )
        self.homepage_module = SimpleNamespace(
            name="homepage",
            services=(_service("homepage-production"),),
        )
        self.edge_record = _record(
            "traefik-production",
            1000,
            {
                "api": 20000,
                "web": 20001,
                "websecure": 20002,
                "warpsecure": 20003,
                "cloudflared": 20004,
            },
            control_surface=True,
            installed_by="gate-traefik",
        )
        self.tunnel_record = _record(
            "cloudflared-production", 1200, {}, installed_by="cloudflared"
        )
        self.homepage_record = _record(
            "homepage-production",
            1201,
            {"homepage": 20005},
            route_destinations={"homepage": "tunnel"},
            installed_by="homepage",
        )
        self.records = {
            "traefik-production": self.edge_record,
            "cloudflared-production": self.tunnel_record,
            "homepage-production": self.homepage_record,
        }
        self.modules = {
            "gate-traefik": self.edge_module,
            "cloudflared": self.tunnel_module,
            "homepage": self.homepage_module,
        }

    def patch_host(self, modules=("gate-traefik", "cloudflared", "homepage"), edge_record=None):
        edge = edge_record or self.edge_record
        records = dict(self.records)
        records["traefik-production"] = edge
        config = SimpleNamespace(
            interface="eth0",
            edge=SimpleNamespace(origin_allowlist="off"),
            modules=tuple(modules),
        )
        return config, records

    def render(self, config, records):
        with (
            mock.patch.object(
                firewall.modules_mod, "read", side_effect=lambda name: self.modules[name]
            ),
            mock.patch.object(
                firewall.registry, "load", side_effect=lambda name: records.get(name)
            ),
            mock.patch.object(firewall.registry, "names", return_value=sorted(records)),
            mock.patch.object(
                firewall.registry,
                "is_control_surface",
                side_effect=lambda record: record.control_surface,
            ),
            mock.patch.object(firewall, "edge_uids", return_value={1000}),
            mock.patch.object(firewall, "admin_uid", return_value=0),
            mock.patch.object(firewall, "route_publications", return_value=set()),
            mock.patch.object(
                firewall,
                "tunnel_publications",
                side_effect=lambda loaded, **_kw: (
                    {"homepage"} if loaded.record.service == "homepage-production" else set()
                ),
            ),
            mock.patch.object(firewall, "tcp_route_containers", return_value=set()),
            mock.patch.object(firewall, "consumer_uids", return_value={}),
            mock.patch.object(firewall.edgeconf, "read_marker", return_value=None),
            mock.patch("guarden.modules.module_ingress", return_value=[]),
        ):
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                body, services = firewall.render(
                    config, [], firewall._load_services(), []
                )
        return body, services, stderr.getvalue()

    def test_connector_uids_are_only_the_cloudflared_service(self) -> None:
        config, records = self.patch_host()
        with (
            mock.patch.object(
                firewall.modules_mod, "read", side_effect=lambda name: self.modules[name]
            ),
            mock.patch.object(
                firewall.registry, "names", return_value=sorted(records)
            ),
            mock.patch.object(
                firewall.registry, "load", side_effect=lambda name: records.get(name)
            ),
        ):
            self.assertEqual(
                firewall.tunnel_connector_uids(config, firewall._load_services()), {1200}
            )

    def test_a_disabled_cloudflared_module_emits_no_nat_output(self) -> None:
        config, records = self.patch_host(modules=("gate-traefik", "homepage"))
        with (
            mock.patch.object(
                firewall.modules_mod, "read", side_effect=lambda name: self.modules[name]
            ),
            mock.patch.object(
                firewall.registry, "load", side_effect=lambda name: records.get(name)
            ),
        ):
            self.assertEqual(firewall.tunnel_connector_uids(config, []), set())
        body, _services, _stderr = self.render(config, records)
        self.assertNotIn("table nat\nchain OUTPUT", body)
        self.assertNotIn(
            "uid-owner 1200 daddr 127.0.0.1 proto tcp dport 443 jump ACCEPT;", body
        )
        self.assertNotIn(
            "uid-owner 1200 daddr 127.0.0.1 proto tcp dport 80 jump ACCEPT;", body
        )

    def test_render_emits_nat_output_for_the_connector_uid(self) -> None:
        config, records = self.patch_host()
        body, services, _stderr = self.render(config, records)
        self.assertIn(
            "table nat\nchain OUTPUT {\n"
            "    mod owner uid-owner 1200 daddr 127.0.0.1 proto tcp dport 443 "
            "DNAT to 127.0.0.1:20003;\n"
            "    mod owner uid-owner 1200 daddr 127.0.0.1 proto tcp dport 80 "
            "DNAT to 127.0.0.1:20001;\n"
            "}",
            body,
        )
        self.assertNotIn(
            "uid-owner 1200 daddr 127.0.0.1 proto tcp dport 443 jump ACCEPT;", body
        )
        edge_file = services["traefik-production"]
        self.assertIn("uid-owner 1200 daddr 127.0.0.1 proto tcp dport 20001", edge_file)
        self.assertIn("uid-owner 1200 daddr 127.0.0.1 proto tcp dport 20003", edge_file)
        self.assertNotIn("uid-owner 1200 daddr 127.0.0.1 proto tcp dport 20002", edge_file)
        homepage_file = services["homepage-production"]
        self.assertIn("uid-owner 1000 daddr 127.0.0.1 proto tcp dport 20005", homepage_file)
        self.assertNotIn("uid-owner 1200 daddr 127.0.0.1 proto tcp dport 20005", homepage_file)

    def test_reallocating_warpsecure_changes_nat_and_accept_target(self) -> None:
        edge_record = _record(
            "traefik-production",
            1000,
            {
                "api": 20000,
                "web": 20001,
                "websecure": 20002,
                "warpsecure": 20033,
                "cloudflared": 20004,
            },
            control_surface=True,
            installed_by="gate-traefik",
        )
        config, records = self.patch_host(edge_record=edge_record)
        body, services, _stderr = self.render(config, records)
        self.assertIn("dport 443 DNAT to 127.0.0.1:20033;", body)
        self.assertNotIn("dport 443 DNAT to 127.0.0.1:20003;", body)
        edge_file = services["traefik-production"]
        self.assertIn("dport 20033 jump ACCEPT;", edge_file)
        self.assertNotIn("dport 20003 jump ACCEPT;", edge_file)

    def test_a_missing_warpsecure_publication_warns_and_fails_closed(self) -> None:
        edge_record = _record(
            "traefik-production",
            1000,
            {"api": 20000, "web": 20001, "websecure": 20002, "cloudflared": 20004},
            control_surface=True,
            installed_by="gate-traefik",
        )
        config, records = self.patch_host(edge_record=edge_record)
        body, services, stderr = self.render(config, records)
        self.assertIn("gate-traefik", stderr)
        self.assertIn("warpsecure", stderr)
        self.assertNotIn("table nat\nchain OUTPUT", body)
        edge_file = services["traefik-production"]
        self.assertNotIn("uid-owner 1200", edge_file)


if __name__ == "__main__":
    unittest.main()
