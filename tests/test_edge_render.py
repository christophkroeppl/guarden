"""Rendering and grants for tunnel-only routes and the control surface.

These are the fail-closed claims the firewall and the edge renderer make, tested
on their own rather than only on a running host: a route that was named
`tunnel_only` must have no `websecure` entrypoint, and a service whose own
publication is called `api` must keep the ordinary grants.
"""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest import mock

from guarden import errors, firewall, names, overrides, roots


def _route(label: str, destinations: list[str], **extra) -> dict:
    return {
        "label": label,
        "host": label,
        "target": "10.0.2.2:20006",
        "destinations": destinations,
        **extra,
    }


class TunnelOnlyLabelsTest(unittest.TestCase):
    def labels(self, requested, routes, tunnel_entrypoints=("warpsecure",)):
        with mock.patch.object(
            roots.overrides_mod,
            "load",
            return_value=overrides.Overrides(expose_tunnel_only=list(requested)),
        ):
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                effective = roots._tunnel_only_labels(
                    "app", routes, list(tunnel_entrypoints)
                )
        return effective, stderr.getvalue()

    def test_a_tunnel_route_is_effective(self) -> None:
        effective, _ = self.labels(["api"], [_route("api", ["tunnel"])])
        self.assertEqual(effective, {"api"})

    def test_an_unknown_label_is_warned_about_and_ignored(self) -> None:
        effective, stderr = self.labels(["nope"], [_route("api", ["tunnel"])])
        self.assertEqual(effective, set())
        self.assertIn("not a route", stderr)

    def test_a_route_that_is_also_edge_is_ignored(self) -> None:
        effective, stderr = self.labels(
            ["api"], [_route("api", ["tunnel", "edge"])]
        )
        self.assertEqual(effective, set())
        self.assertIn("includes edge", stderr)

    def test_a_route_with_no_tunnel_destination_is_ignored(self) -> None:
        effective, stderr = self.labels(["api"], [_route("api", ["loopback"])])
        self.assertEqual(effective, set())
        self.assertIn("not a tunnel route", stderr)

    def test_a_host_without_a_tunnel_entrypoint_warns_and_ignores(self) -> None:
        effective, stderr = self.labels(
            ["api"], [_route("api", ["tunnel"])], tunnel_entrypoints=()
        )
        self.assertEqual(effective, set())
        self.assertIn("tunnel entrypoint is not enabled", stderr)

    def test_no_request_reads_nothing(self) -> None:
        effective, stderr = self.labels([], [_route("api", ["tunnel"])])
        self.assertEqual(effective, set())
        self.assertEqual(stderr, "")


class RenderServiceTest(unittest.TestCase):
    def render(self, routes, tunnel_only=None, tunnel_entrypoints=("warpsecure",), provider=None):
        captured = {}

        def fake_template(name, **kwargs):
            captured.update(kwargs)
            return "\n".join(
                f"router: {row['router']} entrypoints: {' '.join(row['entrypoints'])} "
                f"tls: {row['tls']} resolver: {row['cert_resolver']}"
                for row in kwargs["rows"]
            )

        with mock.patch.object(
            roots.render, "render_template", side_effect=fake_template
        ):
            body = roots.render_service(
                "app",
                routes,
                ["websecure"],
                provider=provider,
                tunnel_entrypoints=list(tunnel_entrypoints),
            )
        return body

    def test_a_plain_tunnel_route_uses_only_the_tunnel_entrypoint(self) -> None:
        body = self.render([_route("web", ["tunnel"])])
        self.assertIn("entrypoints: warpsecure", body)
        self.assertNotIn("websecure", body)
        self.assertIn("resolver: ", body)

    def test_a_both_route_renders_two_role_routers(self) -> None:
        body = self.render([_route("web", ["tunnel", "edge"])])
        self.assertIn("router: app-web entrypoints: websecure", body)
        self.assertIn("resolver: le", body)
        self.assertIn("router: app-web-private entrypoints: warpsecure", body)
        self.assertEqual(body.count("router:"), 2)

    def test_a_tunnel_only_route_has_no_websecure(self) -> None:
        body = self.render([_route("api", ["tunnel"])], tunnel_only={"api"})
        self.assertNotIn("websecure", body)
        self.assertIn("warpsecure", body)

    def test_an_instance_route_renders_one_router_and_stays_tunnel_only(self) -> None:
        body = self.render(
            [_route("api", ["tunnel"], ref="abc123")], tunnel_only={"api"}
        )
        self.assertIn("router: app-api-", body)
        self.assertIn("entrypoints: warpsecure", body)
        self.assertNotIn("-preview", body)
        self.assertNotIn("websecure", body)

    def test_an_instance_route_gets_a_strip_prefix_middleware(self) -> None:
        captured = {}

        def fake_template(name, **kwargs):
            captured.update(kwargs)
            return "x"

        with mock.patch.object(roots.render, "render_template", side_effect=fake_template):
            roots.render_service(
                "app",
                [_route("api", ["tunnel"], ref="feat/x")],
                ["websecure"],
                provider=None,
                tunnel_entrypoints=["warpsecure"],
            )
        self.assertIn("/feat/x", captured["strip_middlewares"].values())
        self.assertTrue(captured["rows"][0]["strip"])

    def test_instance_route_attaches_strip_prefix_middleware_in_rendered_file(self) -> None:
        body = roots.render_service(
            "app",
            [_route("api", ["tunnel"], ref="feat/x")],
            ["websecure"],
            provider=None,
            tunnel_entrypoints=["warpsecure"],
        )
        strip = f"app-strip-{names.systemd_escape('feat/x').encode().hex()}"
        self.assertIn(f"        - {strip}", body)
        self.assertIn(f"    {strip}:", body)
        self.assertIn("stripPrefix:", body)
        self.assertIn('- "/feat/x"', body)

    def test_instance_ref_with_matcher_character_is_refused(self) -> None:
        for ref, kind in (
            ("feat`x", "backtick"),
            ("feat\\x", "backslash"),
            ('feat"x', "double quote"),
            ("feat\nx", "control character"),
        ):
            with self.subTest(ref=ref):
                with self.assertRaises(errors.GuardenError) as caught:
                    self.render([_route("api", ["tunnel"], ref=ref)])
                self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
                self.assertIn(repr(ref), str(caught.exception))
                self.assertIn(kind, str(caught.exception))

    def test_a_tunnel_route_without_a_tunnel_entrypoint_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            self.render(
                [_route("api", ["tunnel"])],
                tunnel_only={"api"},
                tunnel_entrypoints=(),
            )

    def test_an_unlisted_tunnel_route_is_still_rendered(self) -> None:
        body = self.render(
            [_route("web", ["tunnel"]), _route("api", ["tunnel"])],
            tunnel_only={"api"},
        )
        self.assertEqual(body.count("router:"), 2)
        self.assertIn("warpsecure", body)

    def test_edge_route_has_le_resolver_and_tunnel_route_has_default_certificate(self) -> None:
        edge_body = self.render([_route("web", ["edge"], auth=True)], provider="authelia")
        self.assertIn("entrypoints: websecure", edge_body)
        self.assertIn("resolver: le", edge_body)
        tunnel_body = self.render([_route("api", ["tunnel"])])
        self.assertIn("entrypoints: warpsecure", tunnel_body)
        self.assertNotIn("resolver: le", tunnel_body)

    def test_both_destination_routers_put_auth_only_on_public_row(self) -> None:
        captured = {}

        def fake_template(name, **kwargs):
            captured.update(kwargs)
            return "x"

        with mock.patch.object(roots.render, "render_template", side_effect=fake_template):
            roots.render_service(
                "app",
                [_route("web", ["tunnel", "edge"], auth=True)],
                ["websecure"],
                provider="authelia",
                basicauthed=True,
                tunnel_entrypoints=["warpsecure"],
            )
        rows = {row["router"]: row for row in captured["rows"]}
        self.assertTrue(rows["app-web"]["middleware"])
        self.assertTrue(rows["app-web"]["basicauth"])
        self.assertEqual(rows["app-web"]["cert_resolver"], "le")
        self.assertFalse(rows["app-web-private"]["middleware"])
        self.assertFalse(rows["app-web-private"]["basicauth"])
        self.assertEqual(rows["app-web-private"]["cert_resolver"], "")

    def test_cloudflare_route_field_is_ignored(self) -> None:
        self.assertIsInstance(self.render([_route("web", ["edge"], cloudflare="private")]), str)
        self.assertIsInstance(
            self.render([_route("web", ["tunnel"], protocol="tcp", cloudflare="private")]), str
        )


class ForwardAuthTest(unittest.TestCase):
    def test_forward_auth_targets_authelia_endpoint_and_identity_headers(self) -> None:
        with mock.patch.object(roots, "provider_publication", return_value=20000):
            body = roots.forward_auth("authelia-production")
        self.assertIn(
            'address: "http://authelia-production:20000/api/authz/forward-auth"', body
        )
        self.assertIn("trustForwardHeader: true", body)
        for header in ("Remote-User", "Remote-Groups", "Remote-Email", "Remote-Name"):
            self.assertIn(f"- {header}", body)
        self.assertNotIn("X-Guarden-Authenticated-User", body)


class ControlSurfaceGrantsTest(unittest.TestCase):
    def records(self, control_surface: bool):
        return SimpleNamespace(
            service="traefik-production",
            uid=982,
            publication={"api": 20005, "web": 20006},
            instances={},
            route_destinations={},
            control_surface=control_surface,
            installed_by=None,
        )

    def test_the_api_publication_is_admin_only_for_the_control_surface(self) -> None:
        record = self.records(True)
        with mock.patch.object(firewall.registry, "load", return_value=record):
            self.assertEqual(firewall._api_publication("traefik-production"), 20005)

    def test_an_ordinary_service_is_not_the_control_surface(self) -> None:
        record = self.records(False)
        with mock.patch.object(firewall.registry, "load", return_value=record):
            self.assertIsNone(firewall._api_publication("traefik-production"))

    def accept_map(self, record):
        with (
            mock.patch.object(firewall.registry, "names", return_value=[record.service]),
            mock.patch.object(firewall.registry, "load", return_value=record),
            mock.patch.object(firewall, "edge_uids", return_value={982}),
            mock.patch.object(firewall, "tunnel_connector_uids", return_value={994}),
            mock.patch.object(firewall, "consumer_uids", return_value={}),
            mock.patch.object(firewall, "route_publications", return_value=set()),
            mock.patch.object(firewall, "tunnel_publications", return_value={"api"}),
            mock.patch.object(firewall, "admin_uid", return_value=0),
        ):
            return firewall._service_accept_map(SimpleNamespace())

    def test_the_control_surface_api_is_admin_and_nothing_else(self) -> None:
        allowed = self.accept_map(self.records(True))
        self.assertEqual(allowed["traefik-production"][20005], {0: "admin"})

    def test_an_app_publication_named_api_keeps_its_ordinary_grants(self) -> None:
        record = SimpleNamespace(
            service="app",
            uid=1001,
            publication={"api": 21000},
            instances={},
            route_destinations={"api": "tunnel"},
            control_surface=False,
            installed_by=None,
        )
        allowed = self.accept_map(record)
        grants = allowed["app"][21000]
        self.assertEqual(grants[1001], "own")
        self.assertNotIn(994, grants)
        self.assertNotIn(0, grants)


class OriginAllowlistRenderTest(unittest.TestCase):
    def config(self, allowlist: str):
        return SimpleNamespace(
            interface="eth0",
            edge=SimpleNamespace(origin_allowlist=allowlist),
        )

    def test_the_deny_precedes_every_publication_accept(self) -> None:
        with (
            mock.patch.object(firewall, "_cloudflare_ranges", return_value=["104.16.0.0/13"]),
            mock.patch(
                "guarden.hostprep.module_ingress",
                return_value=[("edge", "tcp", "20006"), ("edge", "tcp", "20007")],
            ),
        ):
            body, _ = firewall.render(self.config("cloudflare"), [])
        jump = body.index("jump guarden-edge-in")
        first_accept = body.index("dport 20006 jump ACCEPT")
        self.assertLess(jump, first_accept)
        self.assertIn("ctorigdstport 443 saddr 104.16.0.0/13 jump ACCEPT", body)
        self.assertIn("proto udp mod conntrack ctorigdstport 443 jump DROP", body)

    def test_off_renders_no_allowlist_chain(self) -> None:
        with mock.patch(
            "guarden.hostprep.module_ingress", return_value=[("edge", "tcp", "20006")]
        ):
            body, _ = firewall.render(self.config("off"), [])
        self.assertNotIn("guarden-edge-in", body)


if __name__ == "__main__":
    unittest.main()
