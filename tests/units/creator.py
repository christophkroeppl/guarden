import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from guarden import creator, errors
from guarden import manifest as manifest_mod


def answers(**changes):
    value = creator.Answers(name="myapp", environment="production",
                            image="docker.io/library/postgres", tag="17-alpine")
    for key, item in changes.items():
        setattr(value, key, item)
    return value


class CreatorTest(unittest.TestCase):
    def test_validation_tables(self):
        good = [
            ("name", creator.validate_name, "my.app-1_x"),
            ("volume", creator.validate_volume, "data.1-x"),
            ("key", creator.validate_key, "DB_PASSWORD"),
            ("image", creator.validate_image, "quay.io/team/app:v1"),
        ]
        for protects, fn, given in good:
            with self.subTest(protects=f"ordinary {protects} accepted", given=given):
                self.assertEqual(fn(given), given)
        self.assertEqual(creator.validate_port("65535"), 65535)
        bad = [
            ("bad name", creator.validate_name, ["my/app", "my..app", "MyApp", ""]),
            ("bad volume", creator.validate_volume, ["data/x", "Data", ""]),
            ("bad key", creator.validate_key, ["1PASSWORD", "DB-PASSWORD", ""]),
            ("bad port", creator.validate_port, ["0", "65536", "http", ""]),
            ("bad image", creator.validate_image, ["-rf", "../etc/passwd", "img;rm x", ""]),
        ]
        for protects, fn, values in bad:
            for given in values:
                with self.subTest(protects=protects, given=given):
                    with self.assertRaises(errors.GuardenError):
                        fn(given)

    def test_terminal_rules(self):
        with self.subTest(protects="secret never read from pipe"):
            prompt = mock.Mock()
            with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                 mock.patch.object(creator.credentials, "prompt", prompt):
                with self.assertRaises(errors.GuardenError):
                    creator.read_secret("myapp", "DB_PASSWORD")
            prompt.assert_not_called()

    def test_tree_and_grant_split(self):
        given = answers(
            provides=["db"], ports=[creator.Port(container="web", port=8080)],
            volumes={"data": "state", "cache": "bulk"},
            firewall=[{"name": "allow-web", "rule": "-p tcp --dport 8080 -j ACCEPT"}],
            secrets=[creator.Secret(key="DB_PASSWORD")])
        with tempfile.TemporaryDirectory() as directory:
            tree = Path(directory)
            path = creator.write_tree(tree, given)
            written = "\n".join(p.read_text() for p in sorted(tree.rglob("*")) if p.is_file())
            unit = (tree / creator.QUADLET_REL / "web.container").read_text()
            schema = (tree / creator.SCHEMA_REL).read_text()
            parsed = manifest_mod.read(path)
        with self.subTest(protects="tree: key shape, no secret value"):
            self.assertIn("DB_PASSWORD", written)
            for value in ("hunter2", "s3cr3t", "password"):
                self.assertNotIn(value, written)
            self.assertIn("@sensitive", schema)
            self.assertIn("@required", schema)
        with self.subTest(protects="written manifest parses"):
            self.assertEqual(parsed.provides, ["db"])
            self.assertEqual((parsed.state, parsed.bulk), (["data"], ["cache"]))
            self.assertEqual([(e.container, e.port) for e in parsed.ports], [("web", 8080)])
            self.assertEqual([e.name for e in parsed.firewall], ["allow-web"])
        with self.subTest(protects="unit has no PublishPort/Network"):
            self.assertNotIn("PublishPort", unit)
            self.assertNotIn("Network", unit)
        with self.subTest(protects="grants printed, never called"):
            commands = creator.grant_commands("myapp", given)
            self.assertIn("weedr port open myapp 8080", commands)
            self.assertIn("weedr firewall open myapp allow-web", commands)
            with mock.patch.object(creator.tool, "call") as call:
                creator.report_grants("myapp", given)
            call.assert_not_called()
            source = Path(creator.__file__).read_text()
            self.assertNotIn('"port open"', source)
            self.assertNotIn('"firewall open"', source)

    def test_staged_tree(self):
        def make_tree(root):
            base = root / "tree"
            (base / ".guarden").mkdir(parents=True)
            (base / ".guarden" / "service.yml").write_text("project: demo\n")
            return base

        rows = [
            ("link inside .guarden", ".guarden/leak", "/etc/guarden/creds"),
            ("link at tree top", "compose.yaml", "/etc/guarden/guarden.toml"),
        ]
        for protects, relative, target in rows:
            with self.subTest(protects=protects):
                with tempfile.TemporaryDirectory() as directory:
                    tree = make_tree(Path(directory))
                    (tree / relative).symlink_to(target)
                    with self.assertRaises(errors.GuardenError) as caught:
                        creator.stage_tree(tree)
                    self.assertIn("link", str(caught.exception))
        with self.subTest(protects="clean tree stages readable, dropped"):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                tree = make_tree(root)
                with mock.patch.object(creator.paths, "LIB", root / "lib"):
                    stage = creator.stage_tree(tree)
                    self.assertTrue((stage / ".guarden" / "service.yml").is_file())
                    self.assertEqual(stage.stat().st_mode & 0o777, 0o755)
                    mode = (stage / ".guarden" / "service.yml").stat().st_mode & 0o777
                    self.assertEqual(mode, 0o644)
                    creator.drop_tree(stage)
                    self.assertFalse(stage.exists())

    def test_verify_checks(self):
        with self.subTest(protects="exactly three checks"):
            with mock.patch.object(creator, "unit_active",
                                   return_value=creator.Check("a", True)) as unit, \
                 mock.patch.object(creator, "container_running",
                                   return_value=creator.Check("b", True)) as box, \
                 mock.patch.object(creator, "publication_listening",
                                   return_value=creator.Check("c", True)) as pub:
                checks = creator.verify("myapp", "web", "myapp-web", 20001)
            self.assertEqual(len(checks), 3)
            unit.assert_called_once()
            box.assert_called_once()
            pub.assert_called_once()
        rows = [
            ("loopback listener passes", "LISTEN 0 128 127.0.0.1:20001 0.0.0.0:*\n", True),
            ("no listener fails", "", False),
            ("public binding fails", "LISTEN 0 128 0.0.0.0:20001 0.0.0.0:*\n", False),
            ("other port fails", "LISTEN 0 128 127.0.0.1:20002 0.0.0.0:*\n", False),
        ]
        for protects, stdout, wanted in rows:
            with self.subTest(protects="publication: " + protects):
                with mock.patch.object(creator.tool, "call") as call:
                    call.return_value = mock.Mock(ok=True, stdout=stdout, stderr="", returncode=0)
                    self.assertEqual(creator.publication_listening(20001).ok, wanted)


