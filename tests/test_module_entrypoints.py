"""Static validation of tunnel TLS and legacy entrypoint declarations."""

from __future__ import annotations

import unittest
from pathlib import Path

from guarden import edgeconf, errors, modules


def _module():
    return modules.Module(
        name="gate-traefik",
        directory=Path("/nonexistent"),
        requires=(),
        services=(
            modules.Service(
                name="traefik-production",
                ingress=("web:80/tcp", "websecure:443/tcp"),
                api=True,
                tunnel_tls_entrypoint="warpsecure",
                tcp_ingress=("tcp0:1080/tcp",),
            ),
        ),
        switches=(),
    )


def _found():
    return {
        "web": edgeconf.Entrypoint(name="web", port=80, redirect=True),
        "websecure": edgeconf.Entrypoint(name="websecure", port=443, tls=True),
        "warpsecure": edgeconf.Entrypoint(name="warpsecure", port=8443, tls=True),
        "cloudflared": edgeconf.Entrypoint(name="cloudflared", port=8081, tls=False),
        "traefik": edgeconf.Entrypoint(name="traefik", port=8080, api=True),
        "tcp0": edgeconf.Entrypoint(name="tcp0", port=1080),
    }


def _check(field, endpoint, found=None):
    modules._check_tunnel_entrypoint(
        _module(),
        "traefik-production",
        field,
        endpoint,
        found or _found(),
        {"web", "websecure"},
        {"tcp0"},
    )


class TunnelEntrypointValidationTest(unittest.TestCase):
    def test_valid_tls_entrypoint_and_legacy_plaintext_entrypoint_pass(self):
        _check("tunnel_tls_entrypoint", "warpsecure")
        _check("tunnel_entrypoint", "cloudflared")

    def test_missing_entrypoint_is_refused(self):
        with self.assertRaises(errors.GuardenError):
            _check("tunnel_tls_entrypoint", "absent")

    def test_non_tls_entrypoint_is_refused_for_tunnel_tls(self):
        with self.assertRaises(errors.GuardenError):
            _check("tunnel_tls_entrypoint", "cloudflared")

    def test_redirect_entrypoint_is_refused(self):
        found = _found()
        found["warpsecure"] = edgeconf.Entrypoint(
            name="warpsecure", port=8443, tls=True, redirect=True
        )
        with self.assertRaises(errors.GuardenError):
            _check("tunnel_tls_entrypoint", "warpsecure", found)

    def test_api_entrypoint_is_refused(self):
        found = _found()
        found["warpsecure"] = edgeconf.Entrypoint(
            name="warpsecure", port=8443, tls=True, api=True
        )
        with self.assertRaises(errors.GuardenError):
            _check("tunnel_tls_entrypoint", "warpsecure", found)

    def test_ingress_entrypoint_overlap_is_refused(self):
        with self.assertRaises(errors.GuardenError):
            _check("tunnel_tls_entrypoint", "websecure")

    def test_tcp_slot_overlap_is_refused(self):
        with self.assertRaises(errors.GuardenError):
            modules._check_tunnel_entrypoint(
                _module(),
                "traefik-production",
                "tunnel_tls_entrypoint",
                "tcp0",
                {**_found(), "tcp0": edgeconf.Entrypoint(name="tcp0", port=1080, tls=True)},
                {"web", "websecure"},
                {"tcp0"},
            )

    def test_public_websecure_cannot_be_tunnel_tls(self):
        with self.assertRaises(errors.GuardenError):
            _check("tunnel_tls_entrypoint", "websecure")

    def test_duplicate_container_port_is_refused(self):
        found = _found()
        found["warpsecure"] = edgeconf.Entrypoint(name="warpsecure", port=443, tls=True)
        with self.assertRaises(errors.GuardenError):
            _check("tunnel_tls_entrypoint", "warpsecure", found)

    def test_zero_port_entrypoint_is_refused(self):
        found = _found()
        found["warpsecure"] = edgeconf.Entrypoint(name="warpsecure", port=0, tls=True)
        with self.assertRaises(errors.GuardenError):
            _check("tunnel_tls_entrypoint", "warpsecure", found)


if __name__ == "__main__":
    unittest.main()
