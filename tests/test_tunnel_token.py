"""Dual-mode cloudflared credentials: file mount or TUNNEL_TOKEN in the environment."""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import config, errors, gate, manifest, render, roots, secretschema

ROOT = Path(__file__).resolve().parent.parent
SERVICE = ROOT / "modules" / "cloudflared" / "cloudflared-production"


def _context(mode: str):
    return SimpleNamespace(
        service="cloudflared-production",
        config=SimpleNamespace(tunnel_auth=mode),
    )


class TunnelAuthConfigTest(unittest.TestCase):
    def test_default_is_file(self) -> None:
        self.assertEqual(config._tunnel_auth({}, "", "guarden.toml"), "file")

    def test_token_is_accepted(self) -> None:
        self.assertEqual(
            config._tunnel_auth({"tunnel_auth": "token"}, "", "guarden.toml"),
            "token",
        )

    def test_unknown_value_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            config._tunnel_auth({"tunnel_auth": "other"}, "", "guarden.toml")
        self.assertIn("tunnel_auth", str(caught.exception))

    def test_token_mode_refuses_a_tunnel_id(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            config._tunnel_auth(
                {"tunnel_auth": "token"},
                "11111111-1111-1111-1111-111111111111",
                "guarden.toml",
            )
        self.assertIn("tunnel_id", str(caught.exception))


class TunnelSecretSelectionTest(unittest.TestCase):
    def test_module_manifest_declares_the_schema_path(self) -> None:
        document = manifest.read(SERVICE / ".guarden" / "service.yml")
        self.assertEqual(document.schema, ".guarden/.env.schema")
        schema = secretschema.read(SERVICE / document.schema)
        self.assertEqual(
            [key.name for key in schema.keys],
            ["TUNNEL_CREDENTIAL", "TUNNEL_TOKEN"],
        )
        self.assertTrue(all(not key.required for key in schema.keys))
        self.assertTrue(all(key.sensitive for key in schema.keys))

    def test_file_mode_requests_only_the_mount_secret(self) -> None:
        document = manifest.read(SERVICE / ".guarden" / "service.yml")
        schema = secretschema.read(SERVICE / document.schema)
        self.assertEqual(
            render._secret_requests(document, schema, _context("file")),
            ["TUNNEL_CREDENTIAL,type=mount"],
        )

    def test_token_mode_requests_only_the_env_secret(self) -> None:
        document = manifest.read(SERVICE / ".guarden" / "service.yml")
        schema = secretschema.read(SERVICE / document.schema)
        self.assertEqual(
            render._secret_requests(document, schema, _context("token")),
            ["TUNNEL_TOKEN,type=env"],
        )

    def test_schema_slice_follows_the_selected_mode(self) -> None:
        document = manifest.read(SERVICE / ".guarden" / "service.yml")
        schema = secretschema.read(SERVICE / document.schema)
        with mock.patch.object(render, "render_template") as template:
            template.return_value = "x"
            render._schema_slice(document, schema, _context("token"))
        rows = template.call_args.kwargs["rows"]
        self.assertEqual([row["name"] for row in rows], ["TUNNEL_TOKEN"])


class TunnelGateTest(unittest.TestCase):
    def evaluate(self, mode: str, requested: tuple[str, ...], stored: dict[str, str]):
        schema = secretschema.read(SERVICE / ".guarden" / ".env.schema")
        with mock.patch.object(gate, "unit_requests", return_value=list(requested)), \
             mock.patch.object(
                 gate.credentials,
                 "value",
                 side_effect=lambda service, name: stored.get(name),
             ):
            return gate.evaluate("cloudflared-production", schema, True, "2026-12-22T00:00:00Z")

    def test_selected_missing_token_blocks(self) -> None:
        verdict = self.evaluate("token", ("TUNNEL_TOKEN",), {})
        self.assertEqual(verdict.state, gate.BLOCKED)
        self.assertIn("TUNNEL_TOKEN", verdict.unsatisfied)

    def test_planted_token_is_ready_without_a_credential_file(self) -> None:
        verdict = self.evaluate("token", ("TUNNEL_TOKEN",), {"TUNNEL_TOKEN": "token"})
        self.assertEqual(verdict.state, gate.READY)

    def test_planted_file_credential_is_ready_without_a_token(self) -> None:
        verdict = self.evaluate("file", ("TUNNEL_CREDENTIAL",), {"TUNNEL_CREDENTIAL": "{}"})
        self.assertEqual(verdict.state, gate.READY)


class TunnelTemplateModeTest(unittest.TestCase):
    def _config(self, mode: str):
        return SimpleNamespace(
            tunnel_domain="test.guarden",
            alias="10.0.2.2",
            modules=("cloudflared",),
            tunnel_id="11111111-1111-1111-1111-111111111111",
            tunnel_auth=mode,
        )

    def test_file_mode_keeps_tunnel_and_credentials_file(self) -> None:
        body = roots.render_tunnel(
            [{"host": "app.test.guarden", "destination": "tunnel", "protocol": "http"}],
            self._config("file"),
            tunnel_id="11111111-1111-1111-1111-111111111111",
        )
        self.assertIn("tunnel: 11111111-1111-1111-1111-111111111111", body)
        self.assertIn("credentials-file: /run/secrets/TUNNEL_CREDENTIAL", body)

    def test_token_mode_omits_tunnel_and_credentials_file(self) -> None:
        body = roots.render_tunnel(
            [{"host": "app.test.guarden", "destination": "tunnel", "protocol": "http"}],
            self._config("token"),
            tunnel_id="11111111-1111-1111-1111-111111111111",
        )
        self.assertNotIn("credentials-file:", body)
        self.assertNotIn("tunnel:", body)
        self.assertIn('hostname: "app.test.guarden"', body)


if __name__ == "__main__":
    unittest.main()
