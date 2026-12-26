import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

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
        self.assertEqual(read_manifest(route_text("example.com")).routes[0].host, "example.com")
        doc = read_manifest(route_text("web.${domain}"), domain="example.com")
        self.assertEqual(doc.routes[0].host, "web.example.com")
        for host in ("*.example.com", "a..b", "Example.COM", "exa`mple.com", "example.com\n"):
            with self.subTest(protects="malformed host refused", host=host):
                refused(self, lambda h=host: read_manifest(route_text(h)))
        text = route_text("web.${domain}")
        with self.subTest(protects="empty domain refused, names route"):
            refused(self, lambda: read_manifest(text, domain=""), "web", "[host] domain")

    def test_build_and_widgets(self):
        doc = read_manifest(
            "units: compose.yaml\nbuild:\n  - container: web\n"
            "    image: localhost/app:latest\n")
        self.assertEqual((doc.build[0].context, doc.build[0].dockerfile), (".", "Containerfile"))
        for context in ("/etc", "../.."):
            text = ("units: compose.yaml\nbuild:\n  - container: web\n"
                    f"    image: localhost/app:latest\n    context: {context}\n")
            with self.subTest(protects="build context escapes refused", context=context):
                refused(self, lambda t=text: read_manifest(t))
        head = "units: compose.yaml\nbuild:\n  - container: web\n    image: localhost/a:latest\n"
        text = head + "  - container: web\n    image: localhost/b:latest\n"
        refused(self, lambda: read_manifest(text))
        for name in ("/etc/guarden/guarden.toml", "../../etc/guarden/guarden.toml"):
            with self.subTest(protects="widget cannot escape tree", name=name):
                text = f"project: demo\nwidgets:\n  - container: web\n    file: {name}\n"
                refused(self, lambda t=text: read_manifest(t))
        targets = ("/.ssh/authorized_keys", "/.config/systemd/user/web.service", "/compose.yaml")
        for target in targets:
            with self.subTest(protects="config_files target at home top refused", target=target):
                text = ("project: app\nunits: .guarden/quadlet/\nconfig_files:\n"
                        f"  - source: templates/app.conf.j2\n    target: {target}\n")
                refused(self, lambda t=text: read_manifest(t))
        text = "project: demo\nwidgets:\n  - container: web\n    file: web..toml\n"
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
            ("env-only, other track", {"service.staging.yml": "project: myapp\n"}, "production", 0),
        ]
        for protects, files, env, count in rows:
            with self.subTest(protects=protects):
                merged = {"service.yml": "project: myapp\n", **files}
                if env == "production" or "service.yml" not in files:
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
            ("Mount", "[Container]\nImage=x\nMount=type=bind,source=/,destination=/h\n", "Mount"),
            ("[Pod] section", "[Container]\nImage=x\n[Pod]\nNetwork=pasta\n", "[Pod]"),
            ("bad name", "[Container]\nImage=x\nContainerName=../../evil\n", "ContainerName"),
        ]
        for protects, text, word in rows:
            with self.subTest(protects=protects):
                refused(self, lambda t=text: render.refuse_directives(source(t)), word)
        for char in ("\u2028", "\u2029", "\u0085"):
            text = f"[Container]\nImage=x{char}y\n"
            refused(self, lambda t=text: unitsource.loads(t, Path("w.container")))
        with self.subTest(protects="whole-word $NAME shifts values, refused"):
            refused(self, lambda: render._refuse_shifting_lines(["Entrypoint=$NOPE"]))
            render._refuse_shifting_lines(["HealthCmd=pg_isready -U $POSTGRES_USER"])
            render._refuse_shifting_lines(["Environment=FOO=${BAR}"])
        with self.subTest(protects="Image that is an option refused, naming Image"):
            def build(image):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    (root / ".guarden").mkdir()
                    doc = read_manifest("project: app\nunits: .guarden/quadlet/\n")
                    text = f"[Container]\nImage={image}\nExec=sleep 1\n"
                    unit = unitsource.loads(text, Path("web.container"))
                    src = render.Source(kind="quadlet", origin=Path("quadlet"),
                                        units={"web": unit}, mounts={"web": []})
                    return render.build(root, doc, src, None)

            for image in ("--privileged", "--volume=/:/host"):
                refused(self, lambda i=image: build(i), "Image")
            build("docker.io/library/nginx:1.27")

    def test_loom_compose_and_mounts(self):
        with self.subTest(protects="refused compose keys are exactly the closed list"):
            refused_keys = {"cap_add", "cap_drop", "devices", "userns_mode", "privileged", "pid",
                            "podman_args", "security_opt", "tmpfs", "extends", "group_add",
                            "annotations",
                            "ipc", "uts", "cgroup", "device_cgroup_rules", "volumes_from",
                            "use_api_socket", "storage_opt"}
            self.assertEqual(set(compose.REFUSED_COMPOSE_KEYS), refused_keys)
            allowed = frozenset({"ro", "rw", "z", "Z", "noexec", "nosuid", "nodev"})
            self.assertEqual(compose.MOUNT_OPTIONS, allowed)
            self.assertEqual(set(compose.REFUSED_COMPOSE_HOST), {"zram", "swap", "sysctls"})
        rows = [
            ("privileged", {"privileged": True}),
            ("security_opt", {"security_opt": ["label=disable"]}),
            ("use_api_socket", {"use_api_socket": True}),
            ("cap_add", {"cap_add": ["SYS_ADMIN"]}),
            ("pid host", {"pid": "host"}),
            ("group_add non-edge", {"group_add": ["keep-groups"]}),
        ]
        for protects, body in rows:
            with self.subTest(protects=protects):
                refused(self, lambda b=body: compose.refuse(b, "web", Path("compose.yaml"), "app"))
        src = render.Source(kind="quadlet", origin=Path("quadlet"), units={}, mounts={})
        with self.subTest(protects="host bind outside grants refused"):
            away = compose.Mount("bind", "/etc/passwd", "/host", "ro")
            refused(self, lambda: render.check_mount_paths([away], src, None), "[mounts] allow")
        with self.subTest(protects="/etc/guarden-ssh is not below /etc/guarden"):
            near = compose.Mount("bind", "/etc/guarden-ssh/config", "/c", "ro")
            refused(self, lambda: render.check_mount_paths([near], src, None), "[mounts] allow")
        self.assertEqual(compose.mount_option_refusal(["ro", "idmap"]), "idmap")

    def test_schema_imports_and_failclosed(self):
        def tree(files):
            held = tempfile.TemporaryDirectory()
            self.addCleanup(held.cleanup)
            root = Path(held.name) / "proj"
            root.mkdir()
            for name, body in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body)
            return root

        def read(root, entry=".env.schema"):
            return secretschema.read(root / entry, root=root)

        with self.subTest(protects="normal import kept, order preserved"):
            root = tree({".env.schema": "# @import(./shared.env.schema)\n# ---\nA_KEY=\n",
                         "shared.env.schema": "# ---\nSHARED_KEY=\n"})
            self.assertEqual([k.name for k in read(root).keys], ["SHARED_KEY", "A_KEY"])
        with self.subTest(protects="import cycle refused"):
            files = {".env.schema": "# @import(./o.env.schema)\n# ---\nA=\n",
                     "o.env.schema": "# @import(./.env.schema)\n# ---\nB=\n"}
            with self.assertRaises(errors.GuardenError) as caught:
                read(tree(files))
            self.assertIn("cycle", caught.exception.message)
            self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        with self.subTest(protects="import escaping the tree refused"):
            body = "# @import(../../../../o.env.schema)\n# ---\nA=\n"
            root = tree({"apps/web/.env.schema": body})
            (root.parent / "o.env.schema").write_text("# ---\nSECRET=\n")
            refused(self, lambda: read(root, "apps/web/.env.schema"))
        with self.subTest(protects="import through linked directory refused"):
            root = tree({".env.schema": "# @import(./link/evil.env.schema)\n# ---\nA=\n"})
            outside = root.parent / "outside"
            outside.mkdir()
            (outside / "evil.env.schema").write_text("# ---\nSECRET=\n")
            (root / "link").symlink_to(outside, target_is_directory=True)
            refused(self, lambda: read(root))
        with self.subTest(protects="import chain too deep refused"):
            files = {f"c{i}.env.schema": f"# @import(./c{i + 1}.env.schema)\n# ---\nK{i}=\n"
                     for i in range(12)}
            files["c12.env.schema"] = "# ---\nK12=\n"
            refused(self, lambda: read(tree(files), "c0.env.schema"))
        with self.subTest(protects="undecidable conflict resolves strict"):
            rows = [("# ---\n# @optional @required=true\nCONF_KEY=\n", "required"),
                    ("# ---\n# @optional=forEnv(production)\nOPT_KEY=\n", "required"),
                    ("# ---\n# @public=forEnv(production)\nPUB_KEY=\n", "sensitive")]
            for text, field in rows:
                key = secretschema.loads(text, Path("s")).keys[0]
                self.assertTrue(getattr(key, field), text)

    def test_url_rules(self):
        def needs(url, auth="database"):
            return ("project: app\nneeds:\n  - service: postgres\n    as: db\n"
                    f"    port: 5432\n    auth: {auth}\n    url: [{url}]\n")

        for auth in ("secret", "none"):
            with self.subTest(protects="url only on database edge", auth=auth):
                refused(self, lambda a=auth: read_manifest(needs("DATABASE_URL", a)), "url:")
        doc = read_manifest(needs("DATABASE_URL"))
        with self.subTest(protects="schema key clash"):
            refused(self, lambda: edges.check_urls(doc, {"DATABASE_URL"}, {}), "schema declares")
        with self.subTest(protects="url with two databases refused"):
            text = ("project: app\nneeds:\n  - service: postgres\n    as: db\n    port: 5432\n"
                    "    auth: database\n    databases: [shop, other]\n    url: [DATABASE_URL]\n")
            refused(self, lambda: read_manifest(text), "databases")
        with self.subTest(protects="duplicate url name refused"):
            refused(self, lambda: read_manifest(needs("DATABASE_URL, DATABASE_URL")), "once")
        with self.subTest(protects="url name with trailing newline refused"):
            text = needs('"DATABASE_URL\\n"')
            refused(self, lambda: read_manifest(text), "url:")
        with self.subTest(protects="sibling-generated name cannot be a url name"):
            text = ("project: app\nsiblings:\n  - container: my-cache\n    port: 6379\n"
                    "needs:\n  - service: postgres\n    as: db\n    port: 5432\n"
                    "    auth: database\n    url: [MY_CACHE_HOST]\n")
            doc2 = read_manifest(text)
            refused(self, lambda: edges.check_urls(doc2, set(), {}))
        self.assertTrue(edges.unquotable("a\nb"))
        self.assertTrue(edges.unquotable("a\rb"))
        got = edges.connection_url("app_role", "p@ss:word/x", "pg", 20001, "shop db")
        self.assertEqual(got, "postgres://app_role:p%40ss%3Aword%2Fx@pg:20001/shop%20db")

    def test_env_rules(self):
        rows = [
            ("env bare string refused", "project: shop\nenv: APP_TOKEN\n", "not a list"),
        ]
        for protects, text, word in rows:
            with self.subTest(protects=protects):
                refused(self, lambda t=text: read_manifest(t), word)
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
        with self.subTest(protects="tunnel secret request follows tunnel_auth, never both"):
            doc = manifest.Manifest(source=Path("s"), project="app", units=".guarden/quadlet/")
            text = "# ---\nTUNNEL_CREDENTIAL=\n# @type env\nTUNNEL_TOKEN=\n"
            schema = secretschema.loads(text, Path("s2"))
            rows = [("file", ["TUNNEL_CREDENTIAL,type=mount"]),("token", ["TUNNEL_TOKEN,type=env"])]
            for mode, wanted in rows:
                with self.subTest(mode=mode):
                    ctx = SimpleNamespace(config=SimpleNamespace(tunnel_auth=mode))
                    self.assertEqual(render._secret_requests(doc, schema, ctx), wanted)
        with self.subTest(protects="env cannot name edge-delivered keys"):
            edge = manifest.Edge(service="postgres", prefix="db", port=5432, auth="database")
            for name in ("DB_PASSWORD", "DB_PORT", "DB_USER"):
                with self.subTest(name=name):
                    doc = manifest.Manifest(source=Path("s"), project="shop",
                                             units=".guarden/quadlet/", env=[name], needs=[edge])
                    refused(self, lambda d=doc: render.check_env_keys(d, schema, None), "delivers")


