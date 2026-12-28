"""Preview path slugs: one dashed segment for the rule, prefix and dashboard."""

from __future__ import annotations

import io
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from guarden import errors, names, previews, registry, roots, twig


def _route(ref: str, destinations: list[str], host: str = "preview.shop.example.com") -> dict:
    return {
        "label": "web",
        "host": host,
        "target": "shop-preview:20006",
        "destinations": destinations,
        "ref": ref,
    }


class PathSlugTest(unittest.TestCase):
    def test_slash_becomes_one_dash(self) -> None:
        self.assertEqual(names.path_slug("feat/x-y"), "feat-x-y")
        self.assertEqual(names.path_slug("feature/x"), "feature-x")
        self.assertEqual(names.path_slug("plain"), "plain")

    def test_colliding_refs_share_one_slug(self) -> None:
        self.assertEqual(names.path_slug("feat/a-b"), names.path_slug("feat-a/b"))

    def test_a_ref_without_a_usable_segment_is_refused(self) -> None:
        for ref in ("", ".", "..", "feat%2Fx"):
            with self.subTest(ref=ref):
                with self.assertRaises(errors.GuardenError):
                    names.path_slug(ref)


class PreviewSlugCollisionTest(unittest.TestCase):
    def test_second_ref_with_the_same_slug_is_refused_naming_both(self) -> None:
        record = SimpleNamespace(
            instances={
                "feat\\x2fa-b": registry.Instance(
                    ref="feat/a-b", escaped_ref="feat\\x2fa-b", created=""
                )
            }
        )
        resolved = SimpleNamespace(name="shop-preview", ref="feat-a/b", defaulted=False)
        with self.assertRaises(errors.GuardenError) as caught:
            previews.admit(resolved, record, "2026-01-01T00:00:00Z")
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        message = str(caught.exception)
        self.assertIn("feat-a/b", message)
        self.assertIn("feat/a-b", message)
        self.assertIn("/feat-a-b", message)


    def test_an_unsluggable_legacy_instance_does_not_block_admission(self) -> None:
        record = SimpleNamespace(
            instances={
                "feat\\x2ffoo+bar": registry.Instance(
                    ref="feat/foo+bar", escaped_ref="feat\\x2ffoo+bar", created=""
                )
            }
        )
        resolved = SimpleNamespace(name="shop-preview", ref="feat/x-y", defaulted=False)
        self.assertIsNone(previews._refuse_slug_collision(resolved, record))


class RenderPreviewSlugTest(unittest.TestCase):
    def test_rule_and_strip_prefix_carry_the_slug_on_both_entrypoints(self) -> None:
        body = roots.render_service(
            "shop-preview",
            [_route("feat/x-y", ["edge", "tunnel"])],
            ["websecure"],
            provider=None,
            tunnel_entrypoints=["warpsecure"],
        )
        self.assertEqual(body.count("Path(`/feat-x-y`)"), 2)
        self.assertEqual(body.count("PathPrefix(`/feat-x-y/`)"), 2)
        self.assertNotIn("/feat/x-y", body)
        self.assertIn('- "/feat-x-y"', body)
        self.assertIn("- websecure", body)
        self.assertIn("- warpsecure", body)

    def test_two_refs_with_one_slug_are_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            roots.render_service(
                "shop-preview",
                [_route("feat/a-b", ["edge"]), _route("feat-a/b", ["edge"])],
                ["websecure"],
                provider=None,
            )
        message = str(caught.exception)
        self.assertIn("feat/a-b", message)
        self.assertIn("feat-a/b", message)
        self.assertIn("/feat-a-b", message)

    def test_unrendered_routes_do_not_veto_the_edge_sync(self) -> None:
        body = roots.render_service(
            "shop-preview",
            [
                _route("feat/foo+bar", ["loopback"]),
                _route("feat/a-b", ["loopback"]),
                _route("feat-a/b", ["loopback"]),
                _route("feat/foo+bar", ["tunnel"], host="preview2.shop.example.com")
                | {"protocol": "tcp"},
            ],
            ["websecure"],
            provider=None,
            tunnel_entrypoints=["warpsecure"],
        )
        self.assertEqual(body, "")

    def test_one_slug_on_different_hosts_is_not_a_rule_collision(self) -> None:
        body = roots.render_service(
            "shop-preview",
            [
                _route("feat/a-b", ["edge"], host="one.example.com"),
                _route("feat-a/b", ["edge"], host="two.example.com"),
            ],
            ["websecure"],
            provider=None,
        )
        self.assertIn("Host(`one.example.com`)", body)
        self.assertIn("Host(`two.example.com`)", body)


class DashboardAddressTest(unittest.TestCase):
    def test_slot_host_is_reported_without_a_path(self) -> None:
        record = SimpleNamespace(route_hosts={"web": "staging.shop.example.com"}, instances={})
        self.assertEqual(twig._addresses(record), ["staging.shop.example.com"])

    def test_an_unsluggable_legacy_ref_falls_back_to_its_host(self) -> None:
        record = SimpleNamespace(
            route_hosts={"web": "preview.shop.example.com"},
            instances={"bad": SimpleNamespace(ref="feat/foo+bar")},
        )
        self.assertEqual(twig._addresses(record), ["preview.shop.example.com"])

    def test_unreadable_projects_warn_and_leave_links_empty(self) -> None:
        stderr = io.StringIO()
        with mock.patch.object(
            twig.projects_mod, "load", side_effect=errors.GuardenError("projects.toml is broken")
        ), mock.patch.object(sys, "stderr", stderr):
            rows = twig.projects()
        self.assertEqual(rows, [])
        self.assertIn("could not be read", stderr.getvalue())

    def test_instance_address_carries_the_slug(self) -> None:
        record = SimpleNamespace(
            route_hosts={"web": "preview.shop.example.com"},
            instances={
                "feat\\x2fx\\x2dy": registry.Instance(
                    ref="feat/x-y", escaped_ref="feat\\x2fx\\x2dy", created=""
                )
            },
        )
        self.assertEqual(
            twig._addresses(record), ["preview.shop.example.com/feat-x-y"]
        )


if __name__ == "__main__":
    unittest.main()
