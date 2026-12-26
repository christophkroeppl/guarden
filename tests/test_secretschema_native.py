"""The native varlock schema form, `@import`, and the manifest `env:` list.

The subject schema is attacker-influenced repository input read on both sides
of the uid boundary, so the import confinement and the fail-closed readings are
unit-testable decisions rather than machine facts; the VM suite
`t525-varlock-schema.sh` carries the end-to-end claim.
"""

from __future__ import annotations

import contextlib
import errno
import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from guarden import errors, manifest, paths, render, secretschema, service

ROOT = Path(__file__).resolve().parent.parent


def rows(schema) -> list[tuple]:
    return [
        (key.name, key.required, key.sensitive, key.injection, key.example)
        for key in schema.keys
    ]


def loads(text: str, name: str = "probe"):
    return secretschema.loads(text, Path(f"/tmp/guarden-test-{name}/.env.schema"))


class NativeFormTest(unittest.TestCase):
    def test_a_bad_comment_annotation_is_refused_without_its_value(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            loads("// A\n// @required=hunter2\n")
        self.assertNotIn("hunter2", str(caught.exception))

    def test_native_declarations_with_mixed_decorators(self) -> None:
        schema = loads(
            "# @defaultSensitive=false\n"
            "# @defaultRequired=infer\n"
            "# ---\n"
            "\n"
            "# @required @sensitive\n"
            "# @example=EX-one\n"
            "ONE=example-1\n"
            "\n"
            "# @optional\n"
            'TWO="quoted value" # a trailing comment\n'
            "\n"
            "# @public\n"
            "THREE=plain\n"
            "\n"
            "# @required=false @sensitive=true\n"
            "FOUR=\n"
            "\n"
            "# @sensitive=false\n"
            "FIVE=v5\n"
            "\n"
            "export SIX=\n"
            'SEVEN=""\n',
            "native-mixed",
        )
        self.assertEqual(
            rows(schema),
            [
                ("ONE", True, True, "mount", "EX-one"),
                ("TWO", False, False, "mount", None),
                ("THREE", True, False, "mount", None),
                ("FOUR", False, True, "mount", None),
                ("FIVE", True, False, "mount", None),
                ("SIX", False, False, "mount", None),
                ("SEVEN", False, False, "mount", None),
            ],
        )
        self.assertEqual(
            [key.name for key in schema.requests()],
            ["ONE", "THREE", "FOUR", "FIVE"],
        )

    def test_legacy_annotations_after_the_declaration_still_attach(self) -> None:
        schema = loads(
            "// @defaultSensitive=false\n"
            "// @defaultRequired=infer\n"
            "// DB_PASSWORD=EXAMPLE-x\n"
            "//   @required\n"
            "//   @sensitive\n"
            "//   @example EXAMPLE-x\n"
            "// SESSION_SIGNING_KEY\n"
            "//   @sensitive\n"
            "//   @type env\n",
            "legacy-follow",
        )
        self.assertEqual(
            rows(schema),
            [
                ("DB_PASSWORD", True, True, "mount", "EXAMPLE-x"),
                ("SESSION_SIGNING_KEY", False, True, "env", None),
            ],
        )

    def test_conflicting_required_and_optional_fails_closed(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            schema = loads(
                "# ---\n# @optional @required=true\nCONF_KEY=\n",
                "native-conflict",
            )
        self.assertTrue(schema.keys[0].required)
        self.assertIn("CONF_KEY", err.getvalue())
        self.assertIn("warning:", err.getvalue())

    def test_unknown_function_is_required_with_a_warning(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            schema = loads(
                "# ---\n# @required=forEnv(production)\nFUNC_KEY=\n",
                "native-func-required",
            )
        self.assertTrue(schema.keys[0].required)
        warning = err.getvalue()
        self.assertIn("warning:", warning)
        self.assertIn("native-func-required", warning)

    def test_unreadable_boolean_is_rejected(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            loads("# ---\n# @required=maybe\nBAD_KEY=\n", "native-badbool")
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("native-badbool/.env.schema:2: @required", str(caught.exception))


class ShippedSchemasTest(unittest.TestCase):
    """Every schema shipped in modules/ and fixtures/ keeps the answers the
    comment dialect gave it. The root `.env.schema` is excluded on purpose: it
    is a native varlock schema the comment parser read as zero keys."""

    EXPECTED = {
        "modules/auth-authelia/authelia-production/.guarden/.env.schema": [
            ("AUTHELIA_SESSION_SECRET", True, True, "mount", None),
            ("AUTHELIA_STORAGE_ENCRYPTION_KEY", True, True, "mount", None),
            (
                "AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET",
                True,
                True,
                "mount",
                None,
            ),
        ],
        "modules/cloudflared/cloudflared-production/.guarden/.env.schema": [
            ("TUNNEL_CREDENTIAL", False, True, "mount", "EXAMPLE-TUNNEL-CREDENTIAL"),
            ("TUNNEL_TOKEN", False, True, "env", "EXAMPLE-TUNNEL-TOKEN"),
        ],
        "modules/hermes/hermes-production/.guarden/.env.schema": [
            ("API_SERVER_KEY", True, True, "env", "EXAMPLE-API-SERVER-KEY"),
            (
                "HERMES_DASHBOARD_BASIC_AUTH_USERNAME",
                True,
                False,
                "env",
                "hermes",
            ),
            ("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", True, True, "env", None),
            ("HERMES_DASHBOARD_BASIC_AUTH_SECRET", True, True, "env", None),
            (
                "SSH_ACCESS_KEY",
                True,
                False,
                "env",
                "ssh-ed25519 AAAA...",
            ),
        ],
        "modules/jellyfin/jellyfin-production/.guarden/.env.schema": [
            (
                "JELLYFIN_PublishedServerUrl",
                False,
                False,
                "env",
                "https://jellyfin.example.com",
            ),
            ("PUID", False, False, "env", "1000"),
            ("PGID", False, False, "env", "1000"),
            ("TZ", False, False, "env", "UTC"),
        ],
        "fixtures/projects/multi/apps/api/.guarden/.env.schema": [
            ("LOG_LEVEL", True, False, "mount", None),
        ],
        "fixtures/projects/multi/apps/web/.guarden/.env.schema": [
            ("LOG_LEVEL", True, False, "mount", None),
        ],
        "fixtures/projects/multi/apps/worker-api/.guarden/.env.schema": [
            ("LOG_LEVEL", True, False, "mount", None),
        ],
        "fixtures/projects/quadlet-app/.guarden/.env.schema": [
            (
                "DB_PASSWORD",
                True,
                True,
                "mount",
                "EXAMPLE-not-a-real-password",
            ),
            ("SESSION_SIGNING_KEY", False, True, "env", None),
            ("LOG_LEVEL", True, False, "mount", None),
        ],
        "fixtures/projects/shelf/.guarden/.env.schema": [
            ("SESSION_SIGNING_KEY", True, True, "env", None),
            ("LOG_LEVEL", True, True, "mount", None),
        ],
        "fixtures/projects/solo/.guarden/.env.schema": [
            ("LOG_LEVEL", True, False, "mount", None),
        ],
    }

    def test_shipped_schemas_are_unchanged(self) -> None:
        for relative, expected in sorted(self.EXPECTED.items()):
            with self.subTest(relative=relative):
                schema = secretschema.read(ROOT / relative)
                self.assertEqual(rows(schema), expected)


class ImportTest(unittest.TestCase):
    def _tree(self, files: dict[str, str]):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for relative, body in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        return root

    def test_pick_takes_only_the_named_keys_in_declaration_order(self) -> None:
        root = self._tree(
            {
                ".env.schema": (
                    "# @import(shared/root.env.schema, pick=[C_KEY, B_KEY])\n"
                    "# @defaultSensitive=false\n"
                    "# ---\n"
                    "OWN_KEY=\n"
                ),
                "shared/root.env.schema": (
                    "# ---\n"
                    "# @required=false\n"
                    "B_KEY=b\n"
                    "A_KEY=a\n"
                    "C_KEY=c\n"
                ),
            }
        )
        schema = secretschema.read(root / ".env.schema", root=root)
        self.assertEqual(
            rows(schema),
            [
                ("B_KEY", False, True, "mount", None),
                ("C_KEY", True, True, "mount", None),
                ("OWN_KEY", True, False, "mount", None),
            ],
        )

    def test_import_without_pick_takes_every_key_recursively(self) -> None:
        root = self._tree(
            {
                "apps/web/.guarden/.env.schema": (
                    "# @import(../../../shared/root.env.schema)\n"
                    "# ---\n"
                    "APP_KEY=\n"
                ),
                "shared/root.env.schema": (
                    "# @import(./leaf.env.schema)\n"
                    "# ---\n"
                    "ROOT_KEY=\n"
                ),
                "shared/leaf.env.schema": "# ---\nLEAF_KEY=\n",
            }
        )
        schema = secretschema.read(
            root / "apps/web/.guarden/.env.schema", root=root
        )
        self.assertEqual(
            [key.name for key in schema.keys],
            ["LEAF_KEY", "ROOT_KEY", "APP_KEY"],
        )

    def test_imported_defaults_are_the_imported_files_own(self) -> None:
        root = self._tree(
            {
                ".env.schema": (
                    "# @import(./shared.env.schema)\n"
                    "# @defaultSensitive=false\n"
                    "# ---\n"
                    "OWN_KEY=\n"
                ),
                "shared.env.schema": "# ---\nSHARED_KEY=\n",
            }
        )
        schema = secretschema.read(root / ".env.schema", root=root)
        by_name = {key.name: key for key in schema.keys}
        self.assertTrue(by_name["SHARED_KEY"].sensitive)
        self.assertFalse(by_name["OWN_KEY"].sensitive)

    def test_import_cycle_is_refused(self) -> None:
        root = self._tree(
            {
                ".env.schema": "# @import(./other.env.schema)\n# ---\nA_KEY=\n",
                "other.env.schema": "# @import(./.env.schema)\n# ---\nB_KEY=\n",
            }
        )
        with self.assertRaises(errors.GuardenError) as caught:
            secretschema.read(root / ".env.schema", root=root)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("cycle", str(caught.exception))

    def test_import_depth_is_bounded(self) -> None:
        files = {}
        for index in range(12):
            files[f"chain{index}.env.schema"] = (
                f"# @import(./chain{index + 1}.env.schema)\n"
                f"# ---\n"
                f"K{index}=\n"
            )
        files["chain12.env.schema"] = "# ---\nK12=\n"
        root = self._tree(files)
        with self.assertRaises(errors.GuardenError):
            secretschema.read(root / "chain0.env.schema", root=root)

    def test_import_escaping_the_tree_is_refused(self) -> None:
        root = self._tree(
            {
                "apps/web/.env.schema": (
                    "# @import(../../../../outside.env.schema)\n# ---\nA_KEY=\n"
                ),
            }
        )
        outside = root.parent / "outside.env.schema"
        outside.write_text("# ---\nSECRET=\n", encoding="utf-8")
        self.addCleanup(outside.unlink, missing_ok=True)
        with self.assertRaises(errors.GuardenError) as caught:
            secretschema.read(root / "apps/web/.env.schema", root=root)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("outside", str(caught.exception))

    def test_import_through_a_symlink_out_of_the_tree_is_refused(self) -> None:
        root = self._tree(
            {".env.schema": "# @import(./link/evil.env.schema)\n# ---\nA_KEY=\n"}
        )
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        (outside / "evil.env.schema").write_text(
            "# ---\nSECRET=\n", encoding="utf-8"
        )
        (root / "link").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(errors.GuardenError) as caught:
            secretschema.read(root / ".env.schema", root=root)
        self.assertEqual(caught.exception.code, 2)

    def test_absolute_url_and_home_imports_are_refused(self) -> None:
        for target in ("/etc/passwd", "https://example.com/.env.schema", "~/.env.schema"):
            with self.subTest(target=target):
                root = self._tree(
                    {
                        ".env.schema": (
                            f"# @import({target})\n# ---\nA_KEY=\n"
                        )
                    }
                )
                with self.assertRaises(errors.GuardenError):
                    secretschema.read(root / ".env.schema", root=root)

    def test_missing_import_and_missing_pick_key_are_refused(self) -> None:
        root = self._tree(
            {".env.schema": "# @import(./gone.env.schema)\n# ---\nA_KEY=\n"}
        )
        with self.assertRaises(errors.GuardenError):
            secretschema.read(root / ".env.schema", root=root)

        root = self._tree(
            {
                ".env.schema": (
                    "# @import(./shared.env.schema, pick=[NOPE])\n# ---\nA_KEY=\n"
                ),
                "shared.env.schema": "# ---\nSHARED_KEY=\n",
            }
        )
        with self.assertRaises(errors.GuardenError) as caught:
            secretschema.read(root / ".env.schema", root=root)
        self.assertIn("NOPE", str(caught.exception))

    def test_import_after_a_declaration_is_refused(self) -> None:
        root = self._tree(
            {
                ".env.schema": (
                    "# ---\n"
                    "A_KEY=\n"
                    "# @import(./shared.env.schema)\n"
                    "B_KEY=\n"
                ),
                "shared.env.schema": "# ---\nSHARED_KEY=\n",
            }
        )
        with self.assertRaises(errors.GuardenError) as caught:
            secretschema.read(root / ".env.schema", root=root)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("@import", str(caught.exception))

    def test_unknown_import_option_is_refused(self) -> None:
        for directive in (
            "# @import(./shared.env.schema, strict=true)\n",
            "# @import(./shared.env.schema, pick=[SHARED_KEY], other=1)\n",
        ):
            with self.subTest(directive=directive):
                root = self._tree(
                    {
                        ".env.schema": directive + "# ---\nA_KEY=\n",
                        "shared.env.schema": "# ---\nSHARED_KEY=\n",
                    }
                )
                with self.assertRaises(errors.GuardenError) as caught:
                    secretschema.read(root / ".env.schema", root=root)
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("@import", str(caught.exception))

    def test_second_pick_is_refused(self) -> None:
        root = self._tree(
            {
                ".env.schema": (
                    "# @import(./shared.env.schema, pick=[SHARED_KEY], pick=[OTHER_KEY])\n"
                    "# ---\nA_KEY=\n"
                ),
                "shared.env.schema": "# ---\nSHARED_KEY=\nOTHER_KEY=\n",
            }
        )
        with self.assertRaises(errors.GuardenError) as caught:
            secretschema.read(root / ".env.schema", root=root)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("pick", str(caught.exception))

    def test_entry_schema_symlink_out_of_the_tree_is_refused(self) -> None:
        root = self._tree({"real.env.schema": "# ---\nA_KEY=\n"})
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        (outside / "evil.env.schema").write_text("# ---\nSECRET=\n", encoding="utf-8")
        link = root / "link.env.schema"
        link.symlink_to(outside / "evil.env.schema")
        with self.assertRaises(errors.GuardenError):
            secretschema.read(link, root=root)
        with self.assertRaises(errors.GuardenError):
            secretschema.sources(link, root=root)

    def test_diamond_imports_reach_each_site_with_its_own_pick(self) -> None:
        root = self._tree(
            {
                ".env.schema": (
                    "# @import(./b.env.schema, pick=[X_KEY])\n"
                    "# @import(./c.env.schema, pick=[Y_KEY])\n"
                    "# ---\nA_KEY=\n"
                ),
                "b.env.schema": "# @import(./d.env.schema)\n# ---\nB_KEY=\n",
                "c.env.schema": "# @import(./d.env.schema)\n# ---\nC_KEY=\n",
                "d.env.schema": "# ---\nX_KEY=\nY_KEY=\n",
            }
        )
        schema = secretschema.read(root / ".env.schema", root=root)
        self.assertEqual(
            [key.name for key in schema.keys], ["X_KEY", "Y_KEY", "A_KEY"]
        )

    def test_import_fanout_beyond_the_cap_is_refused(self) -> None:
        files = {"shared.env.schema": "# ---\nSHARED_KEY=\n"}
        imports = []
        for index in range(70):
            files[f"f{index}.env.schema"] = "# @import(./shared.env.schema)\n# ---\nSHARED_KEY=\n"
            imports.append(f"# @import(./f{index}.env.schema)\n")
        files[".env.schema"] = "".join(imports) + "# ---\nA_KEY=\n"
        root = self._tree(files)
        with self.assertRaises(errors.GuardenError):
            secretschema.read(root / ".env.schema", root=root)

    def test_sources_lists_every_file_to_stage(self) -> None:
        root = self._tree(
            {
                "apps/web/.guarden/.env.schema": (
                    "# @import(../../../shared/root.env.schema)\n# ---\nAPP_KEY=\n"
                ),
                "shared/root.env.schema": "# @import(./leaf.env.schema)\n# ---\nROOT_KEY=\n",
                "shared/leaf.env.schema": "# ---\nLEAF_KEY=\n",
            }
        )
        staged = secretschema.sources(
            root / "apps/web/.guarden/.env.schema", root=root
        )
        self.assertEqual(
            [path.relative_to(root).as_posix() for path in staged],
            [
                "apps/web/.guarden/.env.schema",
                "shared/root.env.schema",
                "shared/leaf.env.schema",
            ],
        )


class ImportConfinementTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def put(self, relative: str, text: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def refused(self, path: Path) -> str:
        for reader in (secretschema.read, secretschema.sources):
            with self.assertRaises(errors.GuardenError) as caught:
                reader(path, root=self.root)
            self.assertEqual(caught.exception.code, 2)
        self.assertNotIn("\n", str(caught.exception))
        return str(caught.exception)

    def test_a_link_inside_the_tree_is_refused_from_the_start(self) -> None:
        entry = self.put(".guarden/.env.schema", "# @import(../shared/.env.base)\n# ---\nA=\n")
        self.put("common/.env.base", "B=\n")
        (self.root / "shared").symlink_to("common")
        self.assertIn("link", self.refused(entry))

    def test_a_linked_file_is_refused(self) -> None:
        entry = self.put(".env.schema", "# @import(./.env.base)\n# ---\nA=\n")
        self.put(".env.real", "B=\n")
        (self.root / ".env.base").symlink_to(".env.real")
        self.assertIn("link", self.refused(entry))

    def test_a_control_character_in_the_path_is_refused(self) -> None:
        for name in ("a\0b", "a\x1bb"):
            entry = self.put(".env.schema", f"# @import(./{name})\n# ---\nA=\n")
            self.assertIn("control character", self.refused(entry))

    def test_a_large_file_is_refused(self) -> None:
        entry = self.put(".env.schema", "# @import(./.env.base)\n# ---\nA=\n")
        self.put(".env.base", "B=\n" + "#" * secretschema.MAX_BYTES)
        self.assertIn("larger than", self.refused(entry))

    def test_a_fifo_is_refused_and_not_waited_for(self) -> None:
        entry = self.put(".env.schema", "# @import(./.env.base)\n# ---\nA=\n")
        os.mkfifo(self.root / ".env.base")
        self.assertIn("not a regular file", self.refused(entry))

    def test_an_unreadable_schema_is_not_an_absent_one(self) -> None:
        entry = self.put("closed/.env.schema", "A=\n")
        denied = PermissionError(errno.EACCES, "Permission denied")
        with mock.patch.object(secretschema.os, "open", side_effect=denied):
            self.assertIn("Permission denied", self.refused(entry))
        self.assertEqual(secretschema.read(self.root / "none", root=self.root).keys, ())

    def test_an_import_in_the_comment_dialect_is_refused(self) -> None:
        entry = self.put(".env.schema", "# @import(./.env.base)\n# A_KEY\n")
        self.put(".env.base", "B=\n")
        self.assertIn("KEY=", self.refused(entry))

    def test_the_local_declaration_wins_and_silence_does_not(self) -> None:
        entry = self.put(
            ".env.schema",
            "# @import(./.env.base)\n# ---\n"
            "# @type=env @public\nLOCAL=\n"
            "KEPT=\n"
            "# @type=url\nRETYPED=\n",
        )
        self.put(
            ".env.base",
            "# @sensitive @optional @example=base\nLOCAL=\n\n"
            "# @type=env @public @example=base\nKEPT=\n\n"
            "# @type=env\nRETYPED=\n",
        )
        self.assertEqual(
            rows(secretschema.read(entry, root=self.root)),
            [
                ("LOCAL", False, False, "env", "base"),
                ("KEPT", True, False, "env", "base"),
                ("RETYPED", True, True, "mount", None),
            ],
        )

    def test_a_directory_swapped_for_a_link_after_the_check_is_not_followed(self) -> None:
        """The read opens every level itself, so there is no earlier answer to outdate."""
        self.put("apart/.env.schema", "OUTSIDE=\n")
        (self.root / "app").symlink_to("apart")
        with mock.patch.object(Path, "is_symlink", return_value=False):
            with self.assertRaises(errors.GuardenError):
                secretschema.read(self.root / "app" / ".env.schema", root=self.root)

    def test_a_directory_is_refused(self) -> None:
        (self.root / "sub").mkdir()
        entry = self.put(".env.schema", "# @import(./sub)\n# ---\nA=\n")
        before = len(os.listdir("/proc/self/fd"))
        self.assertIn("not a regular file", self.refused(entry))
        self.assertIn("not a regular file", self.refused(self.root / "sub"))
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_a_home_replaced_by_a_link_is_refused(self) -> None:
        """A service owns the directory its home is in, so the tree itself is not trusted."""
        services = self.root / "services"
        self.put("elsewhere/.env.schema", "OUTSIDE=\n")
        (services / "app").mkdir(parents=True)
        home = services / "app" / "home"
        home.symlink_to(self.root / "elsewhere")
        with mock.patch.object(paths, "SERVICES", services):
            with self.assertRaises(errors.GuardenError) as caught:
                secretschema.read(home / ".env.schema", root=home)
        self.assertIn("link", str(caught.exception))

    def test_all_files_of_one_schema_share_the_size_limit(self) -> None:
        half = "#" * (secretschema.MAX_BYTES // 2) + "\n"
        entry = self.put(
            ".env.schema", "# @import(./.env.a)\n# @import(./.env.b)\n# ---\nA=\n"
        )
        self.put(".env.a", half + "B=\n")
        self.put(".env.b", half + "C=\n")
        self.assertIn("larger than", self.refused(entry))


class CommentedKeysInANativeFileTest(unittest.TestCase):
    def warned(self, text: str, name: str) -> str:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            loads(text, name)
        return err.getvalue()

    def test_decorated_comment_keys_are_named_once(self) -> None:
        said = self.warned(
            "# DB_PASSWORD\n#   @sensitive\nLOG_LEVEL=info\n\n"
            "# API_TOKEN=x\n#   @type env\n\nOTHER=\n",
            "lost-comment-keys",
        )
        self.assertEqual(said.count("warning:"), 1)
        self.assertIn("DB_PASSWORD, API_TOKEN", said)

    def test_headings_and_commented_out_keys_are_not(self) -> None:
        said = self.warned(
            "# Database\n\n# OLD_KEY=x\nA=\n# Notes\n\n# @sensitive\nB=\n# C\n# @public\nC=\n",
            "kept-comment-keys",
        )
        self.assertEqual(said, "")


class ReadingTimeTest(unittest.TestCase):
    """Root reads repository text, so no text may cost more than its length."""

    def test_no_construct_is_slow_at_the_size_limit(self) -> None:
        repeated = [
            "A1=[a,\n", "A1=[a\n", "A1={a=b,\n", "A1=f(a,\n", 'A1="\n', "A1=" + 3 * "'" + "\n",
            "A1=```\n",
            "# @a\n", "# @a=[b,\n", "# @a(b,\n", "# @a=b c\n", "# @a=f(b) @c\n", "#\n", "# ---\n",
            "# A\n", "# A\n# @required\n", "// A\n", "A=1\n", "A=[a]\n", 'A="b" # @a\n', "\n",
            "# @import(./x)\n", "# @sensitive\nA=\n",
        ]  # fmt: skip
        on_one_line = [
            ("", " ", ""), ("", "\t", "x"), ("export", " ", "x"), ("A", " ", "x"), ("A=", " ", "x"),
            ("#", " ", "x"), ("# @a=[", "${", ""), ("A=[", "${", "]"), ("A={b=", "${", ""),
            ("A=[", "${a}", ""), ("A=[", "a,", ""), ("A=", "[", ""), ("A=", "f(", ""),
            ("A=", "{a=", ""), ('A="', '\\"', ""), ('A="', "\\", ""), ("A=`", "\\`", ""),
            ('A=["', '\\"', ""), ("A=[a", " ", "x"), ("A=[a", " #", "x"), ("A={a", " ", "x"),
            ("# ", "@a ", ""), ("# ", "@a", ""), ("# @a ", "b ", ""), ("# @a=", "b", "\t"),
            ("# @a(", "b,", ""), ("# @a(b", " ", "x"), ("# @a(b ", "# ", "x"),
            ("# @a(b", "\n# ", ""),
            ("# @a(b", " # c\n#", ""), ("# ", " @", ""), ("# @", "a", ""), ("# @", " @import", ""),
            ("A=[", "\n", ""), ("A=[", "#\n", ""), ("A=[", "a,#b\n", ""), ("", "A", ""),
            ('A="""', '\\"""', ""), ('A="""', '""\n', ""), ("# @a(", "b=", ")"), ("", "\r", ""),
        ]  # fmt: skip
        size = secretschema.MAX_BYTES - 100
        texts = [line * (size // len(line)) for line in repeated]
        texts += [
            head + part * (size // len(part)) + tail + ending
            for head, part, tail in on_one_line
            for ending in ("", "\nZ=\n")
        ]
        texts.append("".join(f"A{number}=[a,\n" for number in range(size // 14)))
        texts.append("".join(f"A{number}=\n" for number in range(size // 14)))
        for number, text in enumerate(texts):
            with self.subTest(number=number, start=text[:12]):
                start = time.process_time()
                with contextlib.redirect_stderr(io.StringIO()):
                    with contextlib.suppress(errors.GuardenError):
                        loads(text, f"time-{number}")
                self.assertLess(time.process_time() - start, 5)

    def test_a_long_pick_and_a_file_imported_often_are_not_slow(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = [f"K{number}" for number in range(9000)]
            (root / ".env.base").write_text("".join(f"{name}=\n" for name in names))
            imports = "# @import(./.env.base)\n" * 63
            (root / ".env.schema").write_text(
                f"# @import(./.env.base, pick=[{','.join(names)}])\n{imports}# ---\nA=\n"
            )
            start = time.process_time()
            with self.assertRaises(errors.GuardenError):
                secretschema.read(root / ".env.schema", root=root)
            self.assertLess(time.process_time() - start, 5)


class RenderSourceTest(unittest.TestCase):
    """What `_render_source` stages out of a service's home for the renderer."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        lib = Path(directory.name)
        self.home = lib / "services" / "shop-web-production" / "home"
        for name, value in (
            ("LIB", lib),
            ("RENDER_SOURCE", lib / "render-source"),
            ("SERVICES", lib / "services"),
        ):
            patch = mock.patch.object(paths, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, relative: str, text: str) -> None:
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def staged_keys(self, app: str, named: str, environment: str = "production") -> list[str]:
        with service._render_source(self.home / app, environment) as staged:
            return [key.name for key in secretschema.read(staged / named).keys]

    def test_a_commented_schema_line_still_stages_its_imports(self) -> None:
        self.put("apps/web/.guarden/service.yml", "schema: .guarden/app.schema  # names\n")
        self.put("apps/web/.guarden/app.schema", "# @import(../../../.env.schema)\n# ---\nA=\n")
        self.put(".env.schema", "# @import(./shared/.env.base)\n# ---\nB=\n")
        self.put("shared/.env.base", "C=\n")
        self.assertEqual(self.staged_keys("apps/web", ".guarden/app.schema"), ["C", "B", "A"])

    def test_a_schema_beside_the_guarden_directory_is_staged(self) -> None:
        self.put(".guarden/service.yml", "schema: .env.schema\n")
        self.put(".env.schema", "A=\n")
        self.assertEqual(self.staged_keys("", ".env.schema"), ["A"])

    def test_the_schema_is_the_one_of_the_track_being_rendered(self) -> None:
        self.put(".guarden/service.yml", "schema: production.schema\n")
        self.put(".guarden/service.staging.yml", "schema: staging.schema\n")
        self.put("production.schema", "A=\n")
        self.put("staging.schema", "B=\n")
        self.assertEqual(self.staged_keys("", "staging.schema", "staging"), ["B"])

    def test_what_was_checked_is_what_is_staged(self) -> None:
        self.put(".guarden/service.yml", "schema: .guarden/.env.schema\n")
        self.put(".guarden/.env.schema", "# @import(../.env.base)\n# ---\nA=\n")
        self.put(".env.base", "B=\n")
        sources = secretschema.sources

        def then_swapped(path: Path, root: Path) -> dict[Path, str]:
            read = sources(path, root=root)
            (self.home / ".env.base").unlink()
            (self.home / ".env.base").symlink_to("/etc/hostname")
            self.put(".guarden/.env.schema", "CHANGED=\n")
            return read

        with mock.patch.object(secretschema, "sources", then_swapped):
            self.assertEqual(self.staged_keys("", ".guarden/.env.schema"), ["B", "A"])

    def test_a_staged_link_is_refused_before_anything_is_written(self) -> None:
        self.put(".guarden/service.yml", "schema: .guarden/.env.schema\n")
        self.put("target", "untouched")
        (self.home / ".guarden/.env.schema").symlink_to(self.home / "target")
        with mock.patch.object(
            secretschema, "sources",
            side_effect=lambda path, root: {path: "A=\n"},
        ):
            with self.assertRaises(errors.GuardenError):
                self.staged_keys("", ".guarden/.env.schema")
        self.assertEqual((self.home / "target").read_text(), "untouched")

    def test_a_manifest_nobody_can_read_is_the_renderers_to_refuse(self) -> None:
        for body in (b"\xff\xfe not utf-8", b"a: [", b"- a\n"):
            self.put(".guarden/service.yml", "")
            (self.home / ".guarden/service.yml").write_bytes(body)
            with service._render_source(self.home, "production") as staged:
                self.assertEqual((staged / ".guarden/service.yml").read_bytes(), body)


class ZeroKeysTest(unittest.TestCase):
    def test_existing_nonblank_schema_with_no_keys_warns(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env.schema"
            path.write_text("# only a comment, no declaration\n", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                schema = secretschema.read(path)
            self.assertEqual(schema.keys, ())
            self.assertIn("warning:", err.getvalue())
            self.assertIn(str(path), err.getvalue())

    def test_blank_schema_does_not_warn(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env.schema"
            path.write_text("\n\n", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                secretschema.read(path)
            self.assertEqual(err.getvalue(), "")


class ManifestEnvTest(unittest.TestCase):
    def _manifest(self, body: str) -> manifest.Manifest:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "service.yml"
        path.write_text(body, encoding="utf-8")
        return manifest.read(path)

    def test_env_list_is_parsed(self) -> None:
        document = self._manifest(
            "project: shop\n"
            "schema: .guarden/.env.schema\n"
            "env:\n"
            "  - APP_TOKEN\n"
            "  - OTHER_KEY\n"
        )
        self.assertEqual(document.env, ["APP_TOKEN", "OTHER_KEY"])

    def test_per_environment_manifest_carries_its_own_env_list(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "service.staging.yml"
            path.write_text("project: shop\nenv: [STAGING_ONLY]\n", encoding="utf-8")
            self.assertEqual(manifest.read(path).env, ["STAGING_ONLY"])

    def test_env_entries_are_validated(self) -> None:
        for body in (
            "project: shop\nenv: APP_TOKEN\n",
            "project: shop\nenv: [APP_TOKEN, APP_TOKEN]\n",
            "project: shop\nenv: [123]\n",
            "project: shop\nenv: ['not a key']\n",
            'project: shop\nenv: ["APP_TOKEN\\n"]\n',
        ):
            with self.subTest(body=body):
                with self.assertRaises(errors.GuardenError):
                    self._manifest(body)

class RenderEnvTest(unittest.TestCase):
    def test_env_naming_what_an_edge_or_a_sibling_delivers_is_refused(self) -> None:
        document = self._document([])
        document.needs = [
            manifest.Edge(service="postgres", prefix="db", port=5432, auth="database"),
            manifest.Edge(service="orders", prefix="api", port=80, auth="secret"),
        ]
        document.siblings = [manifest.Sibling(container="my-cache", port=6379)]
        for name in (
            "DB_PASSWORD", "DB_HOST", "DB_PORT", "DB_USER", "DB_DATABASE",
            "API_SECRET", "API_HOST", "MY_CACHE_HOST",
        ):  # fmt: skip
            with self.subTest(name=name):
                document.env = [name]
                with self.assertRaises(errors.GuardenError) as caught:
                    render.check_env_keys(document, loads(f"{name}=\n", "render-edge"))
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("already delivers", str(caught.exception))
        document.env = ["API_TOKEN"]
        render.check_env_keys(document, loads("API_TOKEN=\n", "render-edge"))

    def _document(self, env: list[str]) -> manifest.Manifest:
        return manifest.Manifest(
            source=Path("/fixture/.guarden/service.yml"),
            project="shop",
            units=".guarden/quadlet/",
            env=list(env),
        )

    def _schema(self):
        return loads(
            "# ---\n"
            "# @required @sensitive\n"
            "APP_TOKEN=\n"
            "# @required @sensitive\n"
            "ROOT_SECRET=\n",
            "render-env",
        )

    def test_env_keys_render_type_env_and_the_rest_mount(self) -> None:
        document = self._document(["APP_TOKEN"])
        self.assertEqual(
            render._secret_requests(document, self._schema(), None),
            ["APP_TOKEN,type=env", "ROOT_SECRET,type=mount"],
        )

    def test_env_name_outside_the_schema_is_exit_2(self) -> None:
        document = self._document(["NOPE"])
        with self.assertRaises(errors.GuardenError) as caught:
            render.check_env_keys(document, self._schema())
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("NOPE", str(caught.exception))

    def test_type_env_in_the_comment_dialect_still_renders(self) -> None:
        document = self._document([])
        schema = loads("// SESSION_KEY\n//   @sensitive\n//   @type env\n", "render-legacy-env")
        self.assertEqual(
            render._secret_requests(document, schema, None),
            ["SESSION_KEY,type=env"],
        )


class ReviewFixTest(unittest.TestCase):
    def test_unevaluable_optional_is_required(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            schema = loads(
                "# ---\n# @optional=forEnv(production)\nOPT_KEY=\n",
                "review-optional-fn",
            )
        self.assertTrue(schema.keys[0].required)
        self.assertIn("@optional is computed; treating it as false", err.getvalue())

    def test_unevaluable_public_is_sensitive(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            schema = loads(
                "# ---\n# @public=forEnv(production)\nPUB_KEY=\n",
                "review-public-fn",
            )
        self.assertTrue(schema.keys[0].sensitive)
        self.assertIn("@public is computed; treating it as false", err.getvalue())

    def test_unevaluable_defaults_are_required_and_sensitive(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            schema = loads(
                "# @defaultRequired=forEnv(production)\n"
                "# @defaultSensitive=forEnv(production)\n"
                "# ---\n"
                "PLAIN_KEY=\n",
                "review-defaults-fn",
            )
        self.assertTrue(schema.keys[0].required)
        self.assertTrue(schema.keys[0].sensitive)

    def test_annotations_before_the_first_legacy_declaration_are_dropped(self) -> None:
        """Develop's parser drops them (no open declaration); they must not
        bleed onto a later adjacent declaration either."""
        schema = loads(
            "// @public\n// K1=x\n// K2=y\n// K3=z\n",
            "review-bleed-before",
        )
        self.assertEqual(
            [(key.name, key.sensitive) for key in schema.keys],
            [("K1", True), ("K2", True), ("K3", True)],
        )

    def test_the_comment_dialect_knows_no_public(self) -> None:
        schema = loads(
            "// K1=x\n// @public\n// K2=y\n// K3=z\n",
            "review-bleed-between",
        )
        self.assertEqual(
            [(key.name, key.sensitive) for key in schema.keys],
            [("K1", True), ("K2", True), ("K3", True)],
        )

    def test_native_annotations_belong_to_the_key_below_only(self) -> None:
        schema = loads(
            "# @public\nK1=\nK2=\n",
            "review-native-adjacent",
        )
        self.assertEqual(
            [(key.name, key.sensitive) for key in schema.keys],
            [("K1", False), ("K2", True)],
        )

    def test_quoted_example_is_unquoted(self) -> None:
        native = loads('# ---\n# @example="hermes"\nKEY1=\n', "review-example-native")
        self.assertEqual(native.keys[0].example, "hermes")
        from guarden import credentials

        self.assertIsNotNone(credentials.placeholder(native.keys[0], "hermes"))

    def test_env_naming_a_never_delivered_key_is_refused(self) -> None:
        schema = loads(
            "# ---\n# @required=false @sensitive=false\nOPTIONAL_NOTE=\n",
            "review-env-undelivered",
        )
        document = manifest.Manifest(
            source=Path("/fixture/.guarden/service.yml"),
            project="shop",
            units=".guarden/quadlet/",
            env=["OPTIONAL_NOTE"],
        )
        with self.assertRaises(errors.GuardenError) as caught:
            render.check_env_keys(document, schema)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("OPTIONAL_NOTE", str(caught.exception))


class CriticalReviewTest(unittest.TestCase):
    def test_an_unquoted_example_is_kept_whole(self) -> None:
        for body, example in (
            ("@example=change me  now # soon", "change me  now"),
            ("@example=change me @sensitive because", "change me"),
            ('@example="change me" now', "change me"),
        ):
            with self.subTest(body=body):
                schema = loads(f"# ---\n# {body}\nKEY=\n", "review3-example")
                self.assertEqual(schema.keys[0].example, example)

    def test_only_env_has_a_type_without_an_equals_sign(self) -> None:
        for kind, sensitive, injection in (
            ("@type env", False, "env"),
            ("@type=string", False, "mount"),
            ("@type opServiceAccountToken", True, "mount"),
            ("@type string", True, "mount"),
            ("@type", True, "mount"),
        ):
            with self.subTest(kind=kind):
                text = f"# @defaultSensitive=false\n# ---\n# {kind}\nKEY=\n"
                key = loads(text, "review3-type").keys[0]
                self.assertEqual((key.sensitive, key.injection), (sensitive, injection))

    def test_a_bulk_value_that_creates_keys_is_refused(self) -> None:
        for option, refused in (
            ("", False),
            (", createMissing=false", False),
            (", createMissing=true", True),
        ):
            with self.subTest(option=option):
                text = f"# @setValuesBulk(exec(x){option})\n# ---\nKEY=\n"
                with contextlib.ExitStack() as stack:
                    if refused:
                        stack.enter_context(self.assertRaises(errors.GuardenError))
                    loads(text, "review3-bulk")

    def test_an_env_entry_that_is_no_name_is_not_repeated(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            manifest._env_list(["GOOD", "TOKEN=hunter2"], Path("service.yml"))
        self.assertNotIn("hunter2", str(caught.exception))
        self.assertIn("entry 2", str(caught.exception))

    def test_a_refusal_names_no_piece_of_a_value(self) -> None:
        for body in ("se-cret.piece=\n", "# @import(./x)\nsecretpiece=\n"):
            with self.subTest(body=body):
                with self.assertRaises(errors.GuardenError) as caught:
                    loads(body, "review3-piece")
                self.assertNotRegex(str(caught.exception), "se-?cret.?piece")
                self.assertRegex(str(caught.exception), r"\.env\.schema:\d: ")

    def test_unclosed_quote_in_a_native_value_is_refused(self) -> None:
        for body in ('KEY="unterminated\nNEXT=x\n', "KEY='''\nNEXT=x\n'''\n"):
            with self.subTest(body=body):
                with self.assertRaises(errors.GuardenError) as caught:
                    loads(body, "review2-multiline")
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("review2-multiline", str(caught.exception))

    def test_undecidable_counts_as_strict_in_a_conflict(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            schema = loads(
                "# ---\n# @sensitive=forEnv(production)\n# @public\nKEY=\n",
                "review2-conflict-sensitive",
            )
        self.assertTrue(schema.keys[0].sensitive)
        schema = loads(
            "# ---\n# @required=forEnv(production)\n# @optional\nKEY=\n",
            "review2-conflict-required",
        )
        self.assertTrue(schema.keys[0].required)

    def test_native_defaults_after_the_header_are_refused(self) -> None:
        for body in (
            "# @defaultRequired=false\n# ---\n# @defaultSensitive=false\nKEY=\n",
            "# ---\nKEY=\n# @defaultSensitive=false\nNEXT=\n",
        ):
            with self.subTest(body=body):
                with self.assertRaises(errors.GuardenError) as caught:
                    loads(body, "review2-late-default")
                self.assertEqual(caught.exception.code, 2)

    def test_legacy_defaults_keep_their_old_meaning(self) -> None:
        # Develop's parser evaluates a key at flush time, so a default landed
        # between K1 and K2 reaches both; the comment dialect keeps that.
        schema = loads(
            "// K1=x\n// @defaultSensitive=false\n// K2=y\n",
            "review2-legacy-default",
        )
        by_name = {key.name: key for key in schema.keys}
        self.assertFalse(by_name["K1"].sensitive)
        self.assertFalse(by_name["K2"].sensitive)

    def test_trailing_garbage_after_a_boolean_is_refused(self) -> None:
        for body in (
            "# ---\n# @required=false garbage\nKEY=\n",
            "// KEY\n// @required false garbage\n",
        ):
            with self.subTest(body=body):
                with self.assertRaises(errors.GuardenError):
                    loads(body, "review2-garbage")
        schema = loads("# ---\n# @required=false # a comment\nKEY=\n", "review2-comment")
        self.assertFalse(schema.keys[0].required)

    def test_env_naming_a_tunnel_filtered_key_is_refused(self) -> None:
        from types import SimpleNamespace

        schema = loads(
            "# ---\n# @required @sensitive\nTUNNEL_CREDENTIAL=\n"
            "# @required @sensitive\nTUNNEL_TOKEN=\n",
            "review2-tunnel-env",
        )
        document = manifest.Manifest(
            source=Path("/fixture/.guarden/service.yml"),
            project="shop",
            units=".guarden/quadlet/",
            env=["TUNNEL_TOKEN"],
        )
        file_ctx = SimpleNamespace(config=SimpleNamespace(tunnel_auth="file"))
        with self.assertRaises(errors.GuardenError) as caught:
            render.check_env_keys(document, schema, file_ctx)
        self.assertEqual(caught.exception.code, 2)
        token_ctx = SimpleNamespace(config=SimpleNamespace(tunnel_auth="token"))
        render.check_env_keys(document, schema, token_ctx)

class FinalReviewTest(unittest.TestCase):
    def test_unclosed_backtick_value_is_refused(self) -> None:
        for body in ("KEY=`unterminated\nNEXT=x\n", "KEY=```\nNEXT=x\n"):
            with self.subTest(body=body):
                with self.assertRaises(errors.GuardenError) as caught:
                    loads(body, "final-backtick")
                self.assertEqual(caught.exception.code, 2)
        schema = loads("KEY=`closed`\n", "final-backtick-closed")
        self.assertEqual([key.name for key in schema.keys], ["KEY"])



if __name__ == "__main__":
    unittest.main()
