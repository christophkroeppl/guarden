"""The edge's accept on the auth provider is independent of route exposure."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from guarden import firewall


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


class AuthProviderAcceptTest(unittest.TestCase):
    def accepts(self, marker: str | None) -> dict[int, dict[int, str]]:
        records = {
            "traefik-production": _record(
                "traefik-production",
                1000,
                {"websecure": 20002},
                control_surface=True,
                installed_by="gate-traefik",
            ),
            "authelia-production": _record(
                "authelia-production",
                1100,
                {"authelia": 20100},
                route_destinations={"authelia.example.com": "tunnel"},
                installed_by="auth-authelia",
            ),
        }
        config = SimpleNamespace(modules=("gate-traefik", "auth-authelia"))
        with (
            mock.patch.object(firewall.registry, "names", return_value=sorted(records)),
            mock.patch.object(
                firewall.registry, "load", side_effect=lambda name: records.get(name)
            ),
            mock.patch.object(
                firewall.registry,
                "is_control_surface",
                side_effect=lambda record: record.control_surface,
            ),
            mock.patch.object(firewall, "edge_uids", return_value={1000}),
            mock.patch.object(firewall, "tunnel_connector_uids", return_value=set()),
            mock.patch.object(firewall, "_edge_tunnel_targets", return_value=None),
            mock.patch.object(
                firewall,
                "route_publications",
                side_effect=lambda loaded, destination=None, **_kw: (
                    {"authelia"}
                    if loaded.record.service == "authelia-production" and destination is None
                    else set()
                ),
            ),
            mock.patch.object(firewall, "tunnel_publications", return_value=set()),
            mock.patch.object(firewall, "consumer_uids", return_value={}),
            mock.patch.object(firewall, "tcp_route_containers", return_value=set()),
            mock.patch.object(firewall, "admin_uid", return_value=0),
            mock.patch.object(firewall.edgeconf, "read_marker", return_value=marker),
        ):
            return firewall._service_accept_map(config)

    def test_tunnel_exposed_provider_still_accepts_the_edge(self) -> None:
        accepts = self.accepts("authelia-production")
        self.assertEqual(
            accepts["authelia-production"][20100][1000],
            "auth-provider:traefik-production",
        )

    def test_without_a_provider_marker_no_edge_accept_is_added(self) -> None:
        accepts = self.accepts(None)
        self.assertNotIn(1000, accepts["authelia-production"][20100])


if __name__ == "__main__":
    unittest.main()
