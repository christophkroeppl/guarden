import tempfile
import unittest
from pathlib import Path

from guarden import apps, compose, edges, errors, manifest, render, secretschema, unitsource


def read_manifest(text, domain=None):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "service.yml"
        path.write_text(text, encoding="utf-8")
        return manifest.read(path, domain=domain)


def refused(case, fn, *words):
    with case.assertRaises(errors.GuardenError) as caught:
        fn()
    case.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
    case.assertNotIn("\n", caught.exception.message)
    for word in words:
        case.assertIn(word, caught.exception.message)


def route_text(host):
    head = "units: compose.yaml\nroutes:\n  - container: web\n"
    return head + f"    port: 3000\n    host: \"{host}\"\n"


class ParsersTest(unittest.TestCase):
    def test_route_hosts(self):
        for host in ("example.com",):
            with self.subTest(protects="ordinary host kept", host=host):
                self.assertEqual(read_manifest(route_text(host)).routes[0].host, host)
        doc = read_manifest(route_text("web.${domain}"), domain="example.com")
        with self.subTest(protects="${domain} substituted"):
            self.assertEqual(doc.routes[0].host, "web.example.com")
        for host in ("*.example.com", "a..b", "Example.COM", "example.com/path"):
            with self.subTest(protects="malformed host refused", host=host):
                refused(self, lambda h=host: read_manifest(route_text(h)))
        text = route_text("web.${domain}")
        with self.subTest(protects="empty domain refused, names route"):
            refused(self, lambda: read_manifest(text, domain=""), "web", "[host] domain")
        bad = text.replace("domain", "other")
        with self.subTest(protects="unknown placeholder refused"):
            refused(self, lambda: read_manifest(bad, domain="example.com"), "${other}")

    def test_build_and_widgets(self):
        doc = read_manifest(
            "units: compose.yaml\nbuild:\n  - container: web\n"
            "    image: localhost/app:latest\n")
        self.assertEqual((doc.build[0].context, doc.build[0].dockerfile), (".", "Containerfile"))
        rows = [
            ("absolute context", "    context: /etc\n"),
        ]
        for protects, line in rows:
            with self.subTest(protects=protects):
                text = ("units: compose.yaml\nbuild:\n  - container: web\n"
                        f"    image: localhost/app:latest\n{line}")
                refused(self, lambda t=text: read_manifest(t))
        texts = [
            ("two recipes, one container",
             "  - container: web\n    image: localhost/b:latest\n"),
            ("two containers, one image",
             "  - container: api\n    image: localhost/a:latest\n"),
            ("non-string arg", "    args: {MARKET: 3}\n"),
        ]
        head = "units: compose.yaml\nbuild:\n  - container: web\n    image: localhost/a:latest\n"
        for protects, tail in texts:
            with self.subTest(protects=protects):
                refused(self, lambda t=head + tail: read_manifest(t))
        for name in ("/etc/guarden/guarden.toml", "../../etc/guarden/guarden.toml"):
            with self.subTest(protects="widget cannot escape tree", name=name):
                text = f"project: demo\nwidgets:\n  - container: web\n    file: {name}\n"
                refused(self, lambda t=text: read_manifest(t))
        text = "project: demo\nwidgets:\n  - container: web\n    file: web..toml\n"
        with self.subTest(protects="dotted widget name kept"):
            self.assertEqual(read_manifest(text).widgets[0].file, "web..toml")

    def test_manifest_selection(self):
        def tree(files):
            held = tempfile.TemporaryDirectory()
            self.addCleanup(held.cleanup)
            root = Path(held.name) / "myapp"
            (root / ".guarden").mkdir(parents=True)
            for name, body in files.items():
                (root / ".guarden" / name).write_text(body)
            return Path(held.name)

        rows = [
            ("base manifest", {"service.yml": "project: myapp\n"}, "staging", 1),
            ("suffix form", {"service.staging.yml": "project: myapp\n"}, "staging", 1),
            ("prefix form", {"staging.service.yml": "project: myapp\n"}, "staging", 1),
            ("env-only, other track", {"service.staging.yml": "project: myapp\n"}, "production", 0),
        ]
        for protects, files, env, count in rows:
            with self.subTest(protects=protects):
                merged = {"service.yml": "project: myapp\n", **files}
                if env == "production":
                    merged = files
                found = apps.discover(tree(merged), env)
                self.assertEqual(len(found), count)
        with self.subTest(protects="track manifest loaded"):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / ".guarden").mkdir()
                for suffix, project in [("", "base"), (".preview", "preview")]:
                    path = root / ".guarden" / f"service{suffix}.yml"
                    path.write_text(f"project: {project}\nunits: compose.yaml\n")
                self.assertEqual(render.load_manifest(root, "preview").project, "preview")
                self.assertEqual(render.load_manifest(root, "staging").project, "base")

    def test_yaml_limits(self):
        lines = ['a0: &a0 ["lol", "lol", "lol", "lol", "lol", "lol", "lol", "lol", "lol"]']
        prev = "a0"
        for index in range(1, 7):
            lines.append(f"a{index}: &a{index} [" + ",".join([f"*{prev}"] * 9) + "]")
            prev = f"a{index}"
        lines.append(f"state: [*{prev}]")
        with self.subTest(protects="alias bomb refused"):
            bomb = "\n".join(lines)
            refused(self, lambda: manifest.load_yaml(bomb, "the manifest"), "expands past")
        with self.subTest(protects="non-UTF8 manifest exit 2"):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "service.yml"
                path.write_bytes(b"\xff\xfe not utf-8")
                with self.assertRaises(errors.GuardenError) as caught:
                    manifest.read(path)
                self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)

    def test_loom_quadlet(self):
        def source(text):
            unit = unitsource.loads(text, Path("web.container"))
            origin = Path("quadlet")
            return render.Source(kind="quadlet", origin=origin, units={"web": unit}, mounts={})

        keys = ["PodmanArgs=--privileged", "Userns=keep-id", "UserNS=keep-id:uid=1,gid=1",
                "Privileged=true", "AddCapability=SYS_ADMIN", "Device=/dev/dri",
                "GroupAdd=keep-groups"]
        for line in keys:
            with self.subTest(protects="quadlet key refused", line=line):
                text = f"[Container]\nImage=x\n{line}\n"
                with self.assertRaises(errors.GuardenError) as caught:
                    render.refuse_directives(source(text))
                self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        rows = [
            ("[Service] exec", "[Container]\nImage=x\n[Service]\nExecStart=/bin/sh\n", "ExecStart"),
            ("unknown key", "[Container]\nImage=x\nNoSuchKey=1\n", "NoSuchKey"),
            ("Memory cap is operator's", "[Container]\nImage=x\nMemory=2g\n", "drop-in"),
            ("non-pasta network", "[Container]\nImage=x\nNetwork=slirp4netns\n", "pasta"),
        ]
        for protects, text, word in rows:
            with self.subTest(protects=protects):
                refused(self, lambda t=text: render.refuse_directives(source(t)), word)
        with self.subTest(protects="control char in value refused"):
            text = "[Container]\nImage=x\ty\n"
            refused(self, lambda: unitsource.loads(text, Path("w.container")))

    def test_loom_compose_and_mounts(self):
        rows = [
            ("privileged", {"privileged": True}),
            ("cap_add", {"cap_add": ["SYS_ADMIN"]}),
            ("pid host", {"pid": "host"}),
            ("userns_mode", {"userns_mode": "keep-id"}),
            ("group_add non-edge", {"group_add": ["keep-groups"]}),
            ("mem_limit cap", {"mem_limit": "2g"}),
        ]
        for protects, body in rows:
            with self.subTest(protects=protects):
                refused(self, lambda b=body: compose.refuse(b, "web", Path("compose.yaml"), "app"))
        src = render.Source(kind="quadlet", origin=Path("quadlet"), units={}, mounts={})
        with self.subTest(protects="host bind outside grants refused"):
            away = compose.Mount("bind", "/etc/passwd", "/host", "ro")
            refused(self, lambda: render.check_mount_paths([away], src, None), "[mounts] allow")
        with self.subTest(protects="bad mount option refused"):
            self.assertEqual(compose.mount_option_refusal(["ro", "O"]), "O")
            self.assertIsNone(compose.mount_option_refusal(["rw", "z"]))

    def test_url_rules(self):
        def needs(url, auth="database"):
            return ("project: app\nneeds:\n  - service: postgres\n    as: db\n"
                    f"    port: 5432\n    auth: {auth}\n    url: [{url}]\n")

        with self.subTest(protects="url names keep order"):
            doc = read_manifest(needs("DATABASE_URL, ALT_URL"))
            self.assertEqual(doc.needs[0].url, ("DATABASE_URL", "ALT_URL"))
        for auth in ("secret", "none"):
            with self.subTest(protects="url only on database edge", auth=auth):
                refused(self, lambda a=auth: read_manifest(needs("DATABASE_URL", a)), "url:")
        doc = read_manifest(needs("DATABASE_URL"))
        rows = [
            ("schema key clash", {"DATABASE_URL"}, {}),
        ]
        for protects, schema, env in rows:
            with self.subTest(protects=protects):
                refused(self, lambda s=schema, e=env: edges.check_urls(doc, s, e))
        with self.subTest(protects="generated name clash"):
            other = read_manifest(needs("DB_PASSWORD"))
            refused(self, lambda: edges.check_urls(other, set(), {}))
        with self.subTest(protects="URL percent-encoded"):
            got = edges.connection_url("app_role", "p@ss:word/x", "pg", 20001, "shop db")
            self.assertEqual(got, "postgres://app_role:p%40ss%3Aword%2Fx@pg:20001/shop%20db")

    def test_env_rules(self):
        rows = [
            ("env bare string", "project: shop\nenv: APP_TOKEN\n"),
            ("env non-name", "project: shop\nenv: ['not a key']\n"),
        ]
        for protects, text in rows:
            with self.subTest(protects=protects):
                refused(self, lambda t=text: read_manifest(t))
        schema = secretschema.loads("# ---\nAPP_TOKEN=\nROOT_SECRET=\n", Path("s"))
        with self.subTest(protects="env renders type=env, rest mount"):
            doc = manifest.Manifest(source=Path("s"), project="shop",
                                     units=".guarden/quadlet/", env=["APP_TOKEN"])
            self.assertEqual(render._secret_requests(doc, schema, None),
                             ["APP_TOKEN,type=env", "ROOT_SECRET,type=mount"])
        with self.subTest(protects="env outside schema refused"):
            doc = manifest.Manifest(source=Path("s"), project="shop",
                                     units=".guarden/quadlet/", env=["NOPE"])
            refused(self, lambda: render.check_env_keys(doc, schema, None), "NOPE")
        with self.subTest(protects="env cannot name edge-delivered key"):
            edge = manifest.Edge(service="postgres", prefix="db", port=5432, auth="database")
            doc = manifest.Manifest(source=Path("s"), project="shop",
                                     units=".guarden/quadlet/", env=["DB_PASSWORD"], needs=[edge])
            refused(self, lambda: render.check_env_keys(doc, schema, None), "already delivers")


