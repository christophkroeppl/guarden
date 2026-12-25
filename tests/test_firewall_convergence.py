"""Fail-closed behavior of the firewall convergence check."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from guarden import errors, service


def _record():
    return SimpleNamespace(
        service="app-staging",
        publication={"web": 20000},
        instances={},
        uid=1000,
    )


class FirewallConvergenceTest(unittest.TestCase):
    def run_convergence(self, **patches):
        values = {
            "config_load": mock.DEFAULT,
            "accept_map": {("app-staging"): {20000: {1000: "own"}}},
            "nat_rules": [],
            "sync": None,
            "unit_installed": True,
        }
        values.update(patches)
        config_patch = (
            mock.patch.object(service.config_mod, "load", side_effect=values["config_load"])
            if isinstance(values["config_load"], Exception)
            else mock.patch.object(
                service.config_mod, "load", return_value=SimpleNamespace()
            )
        )
        accept_patch = (
            mock.patch.object(
                service.firewall_mod,
                "_service_accept_map",
                side_effect=values["accept_map"],
            )
            if isinstance(values["accept_map"], Exception)
            else mock.patch.object(
                service.firewall_mod,
                "_service_accept_map",
                return_value=values["accept_map"],
            )
        )
        nat_patch = (
            mock.patch.object(
                service.firewall_mod, "tunnel_nat_rules",
                side_effect=values["nat_rules"],
            )
            if isinstance(values["nat_rules"], Exception)
            else mock.patch.object(
                service.firewall_mod, "tunnel_nat_rules",
                return_value=values["nat_rules"],
            )
        )
        sync_patch = (
            mock.patch.object(service.firewall_mod, "sync", side_effect=values["sync"])
            if isinstance(values["sync"], Exception)
            else mock.patch.object(service.firewall_mod, "sync", return_value=None)
        )
        with (
            mock.patch.object(service.registry, "load", return_value=_record()),
            mock.patch.object(
                service.overrides_mod,
                "load",
                return_value=SimpleNamespace(open=[]),
            ),
            config_patch,
            accept_patch,
            nat_patch,
            sync_patch,
            mock.patch.object(
                service.firewall_mod,
                "unit_installed",
                return_value=values["unit_installed"],
            ),
            mock.patch.object(
                service.firewall_mod, "SERVICES_DIR", service.paths.FIREWALL_SERVICES
            ),
            mock.patch.object(
                service.firewall_mod,
                "SERVICES_CONF",
                service.paths.FIREWALL / "50-services.conf",
            ),
            mock.patch.object(
                service.hosttool_mod, "run",
                return_value=SimpleNamespace(code=127, ok=False, out=""),
            ),
        ):
            service.ensure_firewall_convergence("app-staging")

    def test_config_load_failure_is_not_swallowed(self):
        with self.assertRaises(errors.GuardenError) as caught:
            self.run_convergence(config_load=RuntimeError("bad config"))
        self.assertIn("could not read the host configuration", str(caught.exception))

    def test_accept_map_failure_is_not_swallowed(self):
        with self.assertRaises(errors.GuardenError) as caught:
            self.run_convergence(accept_map=RuntimeError("bad map"))
        self.assertIn("could not derive the accept map", str(caught.exception))

    def test_nat_rule_failure_is_not_swallowed(self):
        with self.assertRaises(errors.GuardenError) as caught:
            self.run_convergence(nat_rules=RuntimeError("bad nat"))
        self.assertIn("could not derive the nat OUTPUT targets", str(caught.exception))

    def test_sync_failure_is_not_swallowed(self):
        with self.assertRaises(errors.GuardenError) as caught:
            self.run_convergence(sync=RuntimeError("bad sync"))
        self.assertIn("could not render or load the ruleset", str(caught.exception))

    def test_missing_firewall_unit_is_a_failure(self):
        with self.assertRaises(errors.GuardenError) as caught:
            self.run_convergence(unit_installed=False)
        self.assertIn("not installed", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
