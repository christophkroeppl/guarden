"""The shipped auth-authelia module's declaration and generated configuration."""

from __future__ import annotations

import unittest
from pathlib import Path

import jinja2

from guarden import manifest, secretschema

ROOT = Path(__file__).resolve().parent.parent
SERVICE = ROOT / "modules" / "auth-authelia" / "authelia-production"


class AuthAutheliaModuleTest(unittest.TestCase):
    def test_manifest_declares_authelia_state_schema_and_forward_auth_port(self) -> None:
        document = manifest.read(SERVICE / ".guarden" / "service.yml", domain="example.com")
        self.assertEqual(document.state, ["authelia-data"])
        self.assertEqual(document.schema, ".guarden/.env.schema")
        self.assertEqual(document.entrypoint, ["/app/authelia"])
        self.assertEqual(len(document.routes), 1)
        self.assertEqual(document.routes[0].port, 9091)
        self.assertEqual(document.routes[0].host, "authelia.example.com")
        self.assertTrue(document.routes[0].auth)
        self.assertEqual(
            [(entry.source, entry.target) for entry in document.config_files],
            [("templates/configuration.yml.j2", "/config/configuration.yml")],
        )

    def test_schema_requires_all_three_authelia_secrets(self) -> None:
        schema = secretschema.read(SERVICE / ".guarden" / ".env.schema")
        self.assertEqual(
            [key.name for key in schema.requests()],
            [
                "AUTHELIA_SESSION_SECRET",
                "AUTHELIA_STORAGE_ENCRYPTION_KEY",
                "AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET",
            ],
        )
        self.assertTrue(all(key.required and key.sensitive for key in schema.requests()))

    def test_configuration_template_renders_for_the_host_domain(self) -> None:
        environment = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(SERVICE / "templates")),
            keep_trailing_newline=True,
        )
        body = environment.get_template("configuration.yml.j2").render(domain="example.com")
        self.assertIn("address: 'tcp://:9091/'", body)
        self.assertIn("domain: 'example.com'", body)
        self.assertIn("authelia_url: 'https://authelia.example.com'", body)
        self.assertIn("path: '/data/users.yml'", body)
        self.assertIn("path: '/data/db.sqlite3'", body)
        self.assertIn("filename: '/data/notification.txt'", body)
        self.assertIn("default_policy: 'one_factor'", body)


if __name__ == "__main__":
    unittest.main()
