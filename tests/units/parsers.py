import os
import re
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import (
    apps,
    builds,
    clone,
    compose,
    creator,
    credentials,
    durations,
    edgeconf,
    edges,
    errors,
    hostfence,
    images,
    imageusers,
    manifest,
    names,
    overrides,
    paths,
    registry,
    render,
    roots,
    rules,
    secretschema,
    service,
    snapshotid,
    sourcetree,
    unitsource,
    weedr,
)
from guarden import (
    config as config_mod,
)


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


def refused_with(case, fn, code, *words):
    with case.assertRaises(errors.GuardenError) as caught:
        fn()
    case.assertEqual(caught.exception.code, code)
    case.assertNotIn("\n", caught.exception.message)
    for word in words:
        case.assertIn(word, caught.exception.message)
    return caught.exception


def route_text(host):
    head = "units: compose.yaml\nroutes:\n  - container: web\n"
    return head + f"    port: 3000\n    host: \"{host}\"\n"


def make_context(granted=None, record=None):
    track = config_mod.Track(
        name="staging", host_prefix="", gated=False, weight=100, free_limit=0.1,
        keep_last=0, kind="slot", fork_from="", cap=None, expose="")
    config = config_mod.Config(
        path="guarden.toml", domain="example.com", interface="", admin_user="operator",
        alias="10.0.2.2", tunnel_domain="", tunnel_id="",
        publication_range=(20000, 32767), modules=(), lanes=1, tracks=(track,),
        share=config_mod.Share(max_seconds=0, account="", app="", token_name="", scopes=()),
        firewall=config_mod.Firewall(admin_dropin=False))
    if record is None:
        record = registry.Registry(
            service="app-staging", workload="app", project="app",
            environment="staging", uid=1001, created="2026-09-30T09:00:00Z")
    return render.Context(
        service="app-staging", instance=None, record=record, config=config,
        granted=granted or overrides.Overrides(), track=track)


class ParsersTest(unittest.TestCase):
    def test_pasta_options(self):
        def load(options, backend="pasta"):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "guarden.toml"
                rendered = ", ".join(f'"{o}"' for o in options)
                path.write_text(
                    '[[environments]]\nname = "staging"\nkind = "slot"\n'
                    f'[network]\nbackend = "{backend}"\npasta_options = [ {rendered} ]\n')
                return config_mod.load(path)

        pinned = list(config_mod.PASTA_OPTIONS)
        self.assertEqual(load(pinned).pasta_options, tuple(pinned))

        def without(piece):
            out = []
            skip = False
            for option in pinned:
                if skip:
                    skip = False
                    continue
                if option == piece:
                    skip = piece in ("-a", "-n", "-g")
                    continue
                out.append(option)
            return out

        rows = [
            ("missing --map-gw", without("--map-gw"), "pasta", "'--map-gw'"),
            ("missing --ipv4-only", without("--ipv4-only"), "pasta", "'--ipv4-only'"),
            ("missing -a", without("-a"), "pasta", "'-a' with its value"),
            ("missing -n", without("-n"), "pasta", "'-n' with its value"),
            ("missing -g", without("-g"), "pasta", "'-g' with its value"),
            ("--no-map-gw alone", [*pinned, "--no-map-gw"], "pasta", "'--no-map-gw'"),
            ("--no-map-gw behind a comma",
             ["--map-gw,--no-map-gw", *pinned[1:]], "pasta", "'--no-map-gw'"),
            ("--map-host-loopback none", [*pinned, "--map-host-loopback", "none"],
             "pasta", "'--map-host-loopback none'"),
            ("--map-host-loopback=none", [*pinned, "--map-host-loopback=none"],
             "pasta", "'--map-host-loopback=none'"),
            ("non-pasta backend", pinned, "slirp4netns", "only backend"),
        ]
        for protects, options, backend, word in rows:
            with self.subTest(protects=protects):
                refused(self, lambda o=options, b=backend: load(o, b),
                        "pasta_options" if backend == "pasta" else "[network] backend", word)

    def test_a_name_ends_where_its_last_character_does(self):
        for pattern, value in (
            (names.NAME_RE, "web"), (names._PATH_SLUG_RE, "web"), (credentials.KEY_RE, "TOKEN"),
            (manifest.VOLUME_RE, "data"), (manifest.DB_NAME_RE, "shop"),
            (manifest.LOCAL_IMAGE_RE, "localhost/web:1"),
            (manifest.CONFIG_TARGET_RE, "/etc/app.conf"),
            (render.CONTAINER_NAME_RE, "web"), (clone.CONTAINER_NAME, "web"),
            (images.REFERENCE, "localhost/web:1"), (overrides.TCP_ENTRYPOINT_RE, "tcp1"),
            (snapshotid._NUMBER, "7"), (durations._WHOLE, "1h"), (hostfence._DNS_HOST_RE, "a.b"),
            (edgeconf.ADDRESS, ":80"), (builds.CANDIDATE_TAG, ":candidate-1"),
            (creator.CONTAINER_RE, "web"), (creator.IMAGE_RE, "web:1"), (creator.TAG_RE, "1"),
            (creator._PLAIN_SCALAR_RE, "web"),
            (rules.NAME_RE, "allow"), (rules.TOKEN_RE, "tcp"), (rules.ADDRESS_RE, "10.0.0.1/8"),
            (rules.INTERFACE_RE, "eth0"), (rules.PORT_RE, "80"),
            (rules.MODULED["--tcp-flags"][1], "SYN"),
        ):
            with self.subTest(pattern=pattern):
                self.assertTrue(re.search(pattern, value))
                self.assertFalse(re.search(pattern, value + "\n"))

    def test_route_hosts(self):
        self.assertEqual(read_manifest(route_text("example.com")).routes[0].host, "example.com")
        doc = read_manifest(route_text("web.${domain}"), domain="example.com")
        self.assertEqual(doc.routes[0].host, "web.example.com")
        for host in ("*.example.com", "a..b", "Example.COM", "exa`mple.com", "example.com\\n"):
            with self.subTest(protects="malformed host refused", host=host):
                refused(self, lambda h=host: read_manifest(route_text(h)))
        text = route_text("web.${domain}")
        with self.subTest(protects="empty domain refused, names route"):
            refused(self, lambda: read_manifest(text, domain=""), "web", "[host] domain")
        with self.subTest(protects="shared routes: edge, tunnel, loopback in separate tables"):
            def row(host, publication, destination):
                return {"container": "web", "port": 8080, "publication": publication,
                        "host": host, "label": "web", "auth": False,
                        "target": f"svc:{publication}", "destination": destination, "ref": ""}

            body = render.render_template(
                "shared-routes.toml.j2", service="svc", project="proj", track="staging",
                basicauth=False,
                rows=[row("web.example.com", 21000, "edge"),
                      row("web-tunnel.example.com", 22000, "tunnel"),
                      row("web.example.com", 21000, "loopback")])
            parsed = tomllib.loads(body)
            self.assertEqual(
                {name: parsed[name][0]["destination"]
                 for name in ("traefik", "cloudflared", "loopback")},
                {"traefik": "edge", "cloudflared": "tunnel", "loopback": "loopback"})
            normalised = roots._normalize_routes({
                "traefik": [{"host": "web.example.com", "label": "web",
                             "target": "svc:21000", "destination": "edge"}],
                "cloudflared": [{"host": "web-tunnel.example.com", "label": "web",
                                 "target": "svc:22000", "destination": "tunnel"}],
                "loopback": [{"destination": "loopback"}]})
            self.assertEqual({r["destination"] for r in normalised},
                             {"edge", "tunnel", "loopback"})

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
        config_rows = [
            ("config_files source absolute refused", "/etc/passwd", "templates/a.j2",
             "path inside the repository"),
            ("config_files source with .. refused", "../secret.j2", "templates/a.j2",
             "path inside the repository"),
            ("config_files source with .. component refused", "templates/../secret.j2",
             "templates/a.j2", "path inside the repository"),
        ]
        for protects, source, _target, word in config_rows:
            with self.subTest(protects=protects, source=source):
                text = ("project: app\nunits: .guarden/quadlet/\nconfig_files:\n"
                        f"  - source: {source}\n    target: /etc/app/app.conf\n")
                refused(self, lambda t=text: read_manifest(t), word)
        with self.subTest(protects="two config_files entries, one target refused"):
            text = ("project: app\nunits: .guarden/quadlet/\nconfig_files:\n"
                    "  - source: templates/a.j2\n    target: /etc/app/app.conf\n"
                    "  - source: templates/b.j2\n    target: /etc/app/app.conf\n")
            refused(self, lambda: read_manifest(text), "both name the target")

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
            ("load_manifest picks env file", {"service.yml": "project: baseproj\n",
             "service.staging.yml": "project: envproj\n"}, "staging", 1),
            ("suffix form", {"service.staging.yml": "project: myapp\n"}, "staging", 1),
            ("env-only, other track", {"service.staging.yml": "project: myapp\n"}, "production", 0),
        ]
        for protects, files, env, count in rows:
            with self.subTest(protects=protects):
                merged = {"service.yml": "project: myapp\n", **files}
                if env == "production" or "service.yml" not in files:
                    merged = files
                base = tree(merged)
                self.assertEqual(len(apps.discover(base, env)), count)
                if len(files) > 1:
                    root = base / "myapp"
                    self.assertEqual(render.load_manifest(root, env).project, "envproj")
        with self.subTest(protects="apps are ordered by the manifests of the track"):
            needs = "project: shop\nneeds:\n  - {app: web, as: web, port: 80, auth: none}\n"
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name, body in (("api/.guarden/service.staging.yml", needs),
                                   ("web/.guarden/service.yml", "project: shop\n")):
                    (root / name).parent.mkdir(parents=True)
                    (root / name).write_text(body)
                shipped = apps.discover(root, "staging")
                self.assertEqual([app.name for app in apps.order(shipped, "staging")],
                                 ["web", "api"])
                self.assertEqual(apps.resolve(root, shipped, "api").root, root / "api")
        with self.subTest(protects="track manifest loaded"):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / ".guarden").mkdir()
                for suffix, project in [("", "base"), (".preview", "preview")]:
                    path = root / ".guarden" / f"service{suffix}.yml"
                    path.write_text(f"project: {project}\nunits: compose.yaml\n")
                self.assertEqual(render.load_manifest(root, "preview").project, "preview")
        with self.subTest(protects="grouping has one value, and no other is taken for it"):
            for line in ("", "grouping:\n", "grouping: one-service-per-app\n"):
                self.assertEqual(read_manifest(f"project: shop\n{line}").project, "shop")
            for value in ("one-service", "two-services", "[one-service-per-app]", "true"):
                refused_with(self, lambda v=value: read_manifest(f"grouping: {v}\n"),
                             errors.REJECTED_INPUT, "is not implemented; the only value is "
                             "'one-service-per-app'")
        with self.subTest(protects="volume names refused, both-lists refused"):
            volume_rows = [
                ("state:\n  - ../escape\n", "matching"),
                ("state:\n  - _x\n", "matching"),
                ("state:\n  - data\nbulk:\n  - data\n", "both a state and a bulk volume"),
            ]
            for text, word in volume_rows:
                refused(self, lambda t=text: read_manifest(t), word)
        with self.subTest(protects="unknown overrides table and key refused by name"):
            with tempfile.TemporaryDirectory() as directory:
                services = Path(directory) / "services" / "app-staging"
                services.mkdir(parents=True)
                (services / "overrides.toml").write_text('[routes]\nx = 1\n')
                with mock.patch.object(paths, "ETC_SERVICES", Path(directory) / "services"):
                    refused_with(self, lambda: overrides.load("app-staging"),
                                 errors.HOST_NOT_AS_ASSUMED, "unknown key 'routes'")
                (services / "overrides.toml").write_text('[ports]\nopen = []\nextra = 1\n')
                with mock.patch.object(paths, "ETC_SERVICES", Path(directory) / "services"):
                    refused_with(self, lambda: overrides.load("app-staging"),
                                 errors.HOST_NOT_AS_ASSUMED, "[ports] has an unknown key 'extra'")
        with self.subTest(protects="escaped refs do not collide"):
            self.assertNotEqual(names.systemd_escape("a/b"), names.systemd_escape("a-b"))
            self.assertEqual(names.systemd_escape("a/b"), "a\\x2fb")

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
        with self.subTest(protects="python/object tag in service.yml refused, canary not created"):
            with tempfile.TemporaryDirectory() as directory:
                canary = Path(directory) / "pwned"
                text = ("project: !!python/object/apply:os.system "
                        f"['touch {canary}']\n")
                refused(self, lambda: read_manifest(text), "not valid YAML")
                self.assertFalse(canary.exists())
        with self.subTest(protects="python/object tag in compose.yaml refused, canary not created"):
            with tempfile.TemporaryDirectory() as directory:
                canary = Path(directory) / "pwned"
                path = Path(directory) / "compose.yaml"
                path.write_text(
                    "services:\n  web:\n    image: !!python/object/apply:os.system "
                    f"['touch {canary}']\n")
                refused(self, lambda: compose.document(path), "not valid YAML")
                self.assertFalse(canary.exists())
        with self.subTest(protects="merge-key bomb refused"):
            merge = ['m0: &m0 {k0: ["lol", "lol", "lol", "lol", "lol",'
                     ' "lol", "lol", "lol", "lol"]}']
            prev = "m0"
            for index in range(1, 7):
                body = ", ".join(f"k{j}: *{prev}" for j in range(9))
                merge.append(f"m{index}: &m{index} {{{body}}}")
                prev = f"m{index}"
            merge.append(f"state: [*{prev}]")
            refused(self, lambda: manifest.load_yaml("\n".join(merge), "the manifest"),
                    "expands past")
        with self.subTest(protects="alias of itself refused"):
            refused(self, lambda: manifest.load_yaml("a: &x {self: *x}\n", "the manifest"),
                    "nest recursively")
        with self.subTest(protects="manifest that is not text refused"):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "service.yml"
                path.write_bytes(b"\xff\xfe state: [")
                refused(self, lambda: manifest.read(path), "is not UTF-8")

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
            ("Mount", "[Container]\nImage=x\nMount=type=bind,source=/,destination=/h\n", "Mount"),
            ("non-pasta network", "[Container]\nImage=x\nNetwork=slirp4netns\n", "pasta"),
            ("bad name", "[Container]\nImage=x\nContainerName=../../evil\n", "ContainerName"),
            ("[Pod] section", "[Container]\nImage=x\n[Pod]\nNetwork=pasta\n", "[Pod]"),
            ("[Service] EnvironmentFile",
             "[Container]\nImage=x\n[Service]\nEnvironmentFile=/etc/x\n", "EnvironmentFile"),
            ("[Service] ExecStartPre",
             "[Container]\nImage=x\n[Service]\nExecStartPre=/bin/sh\n", "ExecStartPre"),
            ("SeccompProfile",
             "[Container]\nImage=x\nSeccompProfile=/usr/share/containers/seccomp.json\n",
             "SeccompProfile"),
            ("Annotation outside edge module",
             "[Container]\nImage=x\nAnnotation=probe=one\n", "Annotation"),
            ("GlobalArgs", "[Container]\nImage=x\nGlobalArgs=--log-level=debug\n", "GlobalArgs"),
            ("ContainersConfModule",
             "[Container]\nImage=x\nContainersConfModule=/etc/containers.conf\n",
             "ContainersConfModule"),
            ("Rootfs", "[Container]\nImage=x\nRootfs=/\n", "Rootfs"),
        ]
        for protects, text, word in rows:
            with self.subTest(protects=protects):
                refused(self, lambda t=text: render.refuse_directives(source(t)), word)
        joined = unitsource.loads(
            "[Container]\nExec=a \\\n  b \\\n  c\nImage=x\n", Path("w.container"))
        self.assertEqual(joined.lines("Container"), [("Exec", "a b c"), ("Image", "x")])
        for char in ("\u2028", "\u2029", "\u0085", "\u009b"):
            text = f"[Container]\nImage=x{char}y\n"
            refused(self, lambda t=text: unitsource.loads(t, Path("w.container")))
        with self.subTest(protects="tab, CR and newline in a unit key or value refused"):
            control_rows = [
                ("[Container]\nImage=x\nBad\tKey=1\n", "control character"),
                ("[Container]\nImage=x\ty\n", "control character"),
                ("[Container]\nImage=x\ry\n", "control character"),
                ("[Container]\nImage=a\nb\n", "neither a section header"),
            ]
            for text, word in control_rows:
                refused(self, lambda t=text: unitsource.loads(t, Path("w.container")), word)
        with self.subTest(protects="trailing backslash in a formatted value refused"):
            refused(self, lambda: unitsource.format_line("Image", "x\\", Path("w.container")),
                    "backslash")
        with self.subTest(protects="repository module.toml emits no user units"):
            with tempfile.TemporaryDirectory() as directory:
                modules = Path(directory) / "modules"
                modules.mkdir()

                def tree(base, module, service_name):
                    service_dir = base / module / service_name
                    quadlet = service_dir / ".guarden" / "quadlet"
                    quadlet.mkdir(parents=True)
                    (base / module / "module.toml").write_text(f'name = "{module}"\n')
                    (quadlet / "restart.path").write_text("[Path]\nPathChanged=/run/x\n")
                    (quadlet / "restart.service").write_text("[Service]\nType=oneshot\n")
                    (quadlet / "web.container").write_text("[Container]\nImage=x\n")
                    return service_dir, quadlet

                src_repo, quad_repo = tree(Path(directory) / "repo", "mod", "app-staging")
                src_mod, quad_mod = tree(modules, "mod", "app-staging")
                repo_source = render.Source(kind="quadlet", origin=quad_repo, units={}, mounts={})
                mod_source = render.Source(kind="quadlet", origin=quad_mod, units={}, mounts={})
                with mock.patch.object(paths, "MODULES", modules):
                    self.assertEqual(
                        render._module_user_units(src_repo, repo_source, "", "app-staging"), [])
                    emitted = render._module_user_units(src_mod, mod_source, "", "app-staging")
                self.assertEqual(sorted(name for name, _ in emitted),
                                 ["restart.path", "restart.service"])
        with self.subTest(protects="two Exec= lines refused, quadlet keeps only the last"):
            unit = unitsource.loads("[Container]\nImage=x\nExec=a\nExec=b\n", Path("web.container"))
            refused(self, lambda: render.check_exec(unit, "web.container"),
                    "sets `Exec=` 2 times", "quadlet keeps only the last")
        with self.subTest(protects="whole-word $NAME shifts values, refused"):
            refused(self, lambda: render._refuse_shifting_lines(["Entrypoint=$NOPE"]))
            render._refuse_shifting_lines(["HealthCmd=pg_isready -U $POSTGRES_USER"])
            render._refuse_shifting_lines(["Environment=FOO=${BAR}"])
        with self.subTest(protects="bad image reference refused"):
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

            for image in ("--privileged", "--volume=/:/host", "img;rm",
                          "docker-archive:/tmp/x.tar", "oci-archive:/tmp/x.tar"):
                refused(self, lambda i=image: build(i), "not an image reference")
            build("docker.io/library/nginx:1.27")

    def test_loom_compose_and_mounts(self):
        with self.subTest(protects="every refused compose key refused through compose.refuse"):
            refused_keys = {"cap_add", "cap_drop", "devices", "userns_mode", "privileged", "pid",
                            "podman_args", "security_opt", "tmpfs", "extends", "group_add",
                            "annotations", "ipc", "uts", "cgroup", "device_cgroup_rules",
                            "volumes_from", "use_api_socket", "storage_opt", "network_mode"}
            self.assertEqual(set(compose.REFUSED_COMPOSE_KEYS), refused_keys)
            for key in compose.REFUSED_COMPOSE_KEYS:
                with self.subTest(key=key):
                    refused(self, lambda k=key: compose.refuse(
                        {k: "host" if k == "network_mode" else True},
                        "web", Path("compose.yaml"), "app"))
            refused(self, lambda: compose.refuse(
                {"network_mode": "container:other"}, "web", Path("compose.yaml"), "app"))
            compose.refuse({"network_mode": "bridge"}, "web", Path("compose.yaml"), "app")
            allowed = frozenset({"ro", "rw", "z", "Z", "noexec", "nosuid", "nodev"})
            self.assertEqual(compose.MOUNT_OPTIONS, allowed)
            self.assertEqual(set(compose.REFUSED_COMPOSE_HOST), {"zram", "swap", "sysctls"})
        src = render.Source(kind="quadlet", origin=Path("quadlet"), units={}, mounts={})
        with self.subTest(protects="host bind outside grants refused"):
            away = compose.Mount("bind", "/etc/passwd", "/host", "ro")
            refused(self, lambda: render.check_mount_paths([away], src, None), "[mounts] allow")
        with self.subTest(protects="/etc/guarden-ssh is not below /etc/guarden"):
            near = compose.Mount("bind", "/etc/guarden-ssh/config", "/c", "ro")
            refused(self, lambda: render.check_mount_paths([near], src, None), "[mounts] allow")
        self.assertEqual(compose.mount_option_refusal(["ro", "idmap"]), "idmap")
        with self.subTest(protects="sibling host refused without siblings:, accepted with it"):
            sibling_rows = [
                ("environment", "Environment=API_HOST=api:6379\n", True),
                ("command", "Exec=curl api:6379\n", True),
                ("health check", "HealthCmd=curl -f http://api:6379/health\n", True),
            ]
            for _where, line, accepted in sibling_rows:
                with tempfile.TemporaryDirectory() as directory:
                    quadlet = Path(directory) / "quadlet"
                    quadlet.mkdir()
                    (quadlet / "api.container").write_text("[Container]\nImage=x\n")
                    (quadlet / "web.container").write_text(f"[Container]\nImage=x\n{line}")
                    refused(self, lambda q=quadlet: render._quadlet_source(q, set()),
                            "api", "siblings:")
                    if accepted:
                        render._quadlet_source(quadlet, {"api"})
            with self.subTest(protects="extra_hosts is the renderer's, refused either way"):
                with tempfile.TemporaryDirectory() as directory:
                    quadlet = Path(directory) / "quadlet"
                    quadlet.mkdir()
                    (quadlet / "api.container").write_text("[Container]\nImage=x\n")
                    (quadlet / "web.container").write_text(
                        "[Container]\nImage=x\nAddHost=api:10.0.2.2\n")
                    for known in (set(), {"api"}):
                        refused(self, lambda q=quadlet, k=known: render._quadlet_source(q, k),
                                "host entries are the renderer's")
        with self.subTest(protects="mount specifier, .. and upperdir refused"):
            quadlet_mount_rows = [
                ("Volume=%h/data:/data\n", "specifier or a variable"),
                ("Volume=data:$X/data\n", "specifier or a variable"),
                ("Volume=data:/data:$X\n", "specifier or a variable"),
                ("Volume=/etc/guarden/../shadow:/shadow\n", "`..` component"),
                ("Volume=data:/data:upperdir=/evil\n", "upperdir=/evil"),
            ]
            for line, word in quadlet_mount_rows:
                unit = unitsource.loads(f"[Container]\nImage=x\n{line}", Path("web.container"))
                refused(self, lambda u=unit: render._mounts_of_unit(u), word)
            compose_mount_rows = [
                ("data:/data:upperdir=/evil", "upperdir=/evil"),
                ("%h/data:/data", "specifier"),
                ("data:$X", "specifier"),
            ]
            for entry, word in compose_mount_rows:
                refused(self, lambda e=entry: compose.mounts(
                    {"volumes": [e]}, "web", Path("compose.yaml")), word)
        with self.subTest(protects="bind of the service tree or its home refused"):
            for source in ("/var/lib/guarden/services/app-staging",
                           "/var/lib/guarden/services/app-staging/home"):
                refused(
                    self,
                    lambda s=source: render.check_mount_paths(
                        [compose.Mount("bind", s, "/c", "ro")], src, None),
                    "[mounts] allow")
        with self.subTest(protects="/dev/dri accepted only with the mounts grant"):
            mount = compose.Mount("bind", "/dev/dri", "/dev/dri", "ro")
            refused(self, lambda: render.check_mount_paths([mount], src, make_context()),
                    "[mounts] allow")
            granted = make_context(overrides.Overrides(mounts=["/dev/dri"]))
            render.check_mount_paths([mount], src, granted)
            render.check_mount_paths(
                [compose.Mount("bind", "/dev/dri/renderD128", "/dev/dri/renderD128", "ro")],
                src, granted)
        with self.subTest(protects="templated $PORT in ports refused, short and long form"):
            port_rows = [
                {"ports": ["127.0.0.1:$PORT:8069"]},
                {"ports": [{"target": 8069, "published": "${X}"}]},
                {"ports": ["127.0.0.1:${PORT}:8069"]},
            ]
            for body in port_rows:
                refused(self, lambda b=body: compose.refuse(
                    b, "web", Path("compose.yaml"), "app"), "carrying a $")
        with self.subTest(protects="compose include/secrets/env_file/build refused"):
            refused(self, lambda: compose.refuse_document(
                {"include": ["other.yaml"]}, Path("compose.yaml"), "app"), "include:")
            refused(self, lambda: compose.refuse_document(
                {"secrets": {"s": {"file": "/etc/passwd"}}}, Path("compose.yaml"), "app"),
                "backed by file")
            refused(self, lambda: compose.refuse(
                {"env_file": "/etc/passwd"}, "web", Path("compose.yaml"), "app"),
                "leaves the tree")
            refused(self, lambda: compose.refuse(
                {"env_file": "../outside.env"}, "web", Path("compose.yaml"), "app"),
                "leaves the tree")
            refused(self, lambda: compose.refuse(
                {"build": {"context": "/tmp/x"}}, "web", Path("compose.yaml"), "app"),
                "build context")
            refused(self, lambda: compose.refuse(
                {"build": {"context": "../x"}}, "web", Path("compose.yaml"), "app"),
                "build context")
        with self.subTest(protects="compose duplicate key and second document refused"):
            with tempfile.TemporaryDirectory() as directory:
                dup = Path(directory) / "compose.yaml"
                dup.write_text("services:\n  web:\n    image: a\n    image: b\n")
                refused(self, lambda: compose.document(dup), "declared twice")
                two = Path(directory) / "two.yaml"
                two.write_text("services:\n  web:\n    image: a\n---\n"
                               "services:\n  db:\n    image: b\n")
                refused(self, lambda: compose.document(two), "not valid YAML")

    def test_a_build_reads_a_compose_source_without_the_converter(self):
        def build(user="", tag="localhost/app:1", entries=True, installed=None):
            with tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                (home / ".guarden").mkdir()
                (home / ".guarden/service.yml").write_text(
                    "project: app\nunits: compose.yaml\n"
                    + (f"build:\n  - container: web\n    image: {tag}\n" if entries else ""))
                (home / "compose.yaml").write_text(
                    f"services:\n  web:\n    image: localhost/app:1\n{user}")
                (home / "Dockerfile").touch()

                def built(_tree, _home, _service, entries, accept, take, _ref):
                    images = {entry.image: f"{entry.image}-candidate" for entry in entries}
                    accept(images)
                    take(images)
                    return list(images)

                with mock.patch.object(config_mod, "load", return_value=make_context().config), \
                     mock.patch.object(registry, "load", return_value=make_context().record), \
                     mock.patch.object(paths, "service_home", return_value=home), \
                     mock.patch.object(imageusers, "_probe_image", return_value=(10001, 10001)), \
                     mock.patch.object(builds, "_build_declared", side_effect=built), \
                     mock.patch.object(paths, "LOCKS", home / "locks"), \
                     mock.patch.object(imageusers, "installed_images",
                                       return_value=installed or {}), \
                     mock.patch.object(imageusers, "invalidate_owner") as asked_again, \
                     mock.patch.object(builds, "_retag") as named, \
                     mock.patch.object(compose, "convert",
                                       side_effect=AssertionError("the converter ran")):
                    weedr._build(SimpleNamespace(name="app-staging", from_=None))
                    name = (installed or {}).get("web", "localhost/app:1")
                    named.assert_called_once_with(
                        "app-staging", {name: "localhost/app:1-candidate"})
                    asked_again.assert_called_once_with("app-staging", [name])

        with self.subTest(protects="a build needs the declared names, image and user only"):
            build()
        with self.subTest(protects="a build by hand is what the installed unit runs"):
            tag = images.deploy_tag("localhost/app:1", None, "1" * 64)
            build(installed={"web": tag})
            build(installed={"web": tag}, entries=False)
        with self.subTest(protects="two containers of one image, and a pulled one"):
            build(installed={"new": "docker.io/library/nginx:1", "web": tag})
        with self.subTest(protects="a user of its own under a pinned image user is refused"):
            refused(self, lambda: build(user='    user: "0"\n'), "web.container", "User=")
        with self.subTest(protects="a build entry that tags another image is refused"):
            refused(self, lambda: build(tag="localhost/other:1"), "must agree")

    def test_a_deploys_image_has_the_name_of_its_ref_and_tree(self):
        web, worker = "localhost/shop:web", "localhost/shop:worker-1"
        tags = [images.deploy_tag(image, ref, tree) for image, ref, tree in (
            (web, "a", "1" * 64), (worker, "a", "1" * 64), (web, "a", "2" * 64),
            (web, None, "1" * 64))]
        self.assertEqual(len(set(tags)), 4)
        self.assertEqual([images.declared(tag) for tag in (*tags, "shop")],
                         [web, worker, web, web, "localhost/shop:latest"])
        for named, listed in (("shop", "localhost/shop:latest"),
                              ("me/shop:1", "localhost/me/shop:1"),
                              ("box:5000/shop", "box:5000/shop:latest"), (web, web)):
            self.assertEqual(images.full(named), listed)

    def test_a_tree_builds_what_the_manifest_lists_or_else_what_compose_does(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "compose.yaml").write_text(
                "services:\n  web:\n    image: localhost/app:1\n    build: .\n"
                "  helper:\n    image: ghcr.io/me/helper:1\n    build: ./helper\n")
            for listed, wanted in (
                ([SimpleNamespace(image="localhost/app:1")], {"localhost/app:1"}),
                ([], {"localhost/app:1", "ghcr.io/me/helper:1"}),
            ):
                self.assertEqual(
                    images.built(Path(directory), SimpleNamespace(build=listed), "app"), wanted)

    def test_repository_text_reaches_no_other_line_of_a_unit(self):
        def document(body):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "compose.yaml"
                path.write_text(f"services:\n  web:\n    image: x\n    {body}\n")
                return compose.document(path)

        for protects, body, word in (
            ("a value", 'runtime: "crun\\nMount=type=bind,source=/,destination=/h"', "runtime"),
            ("a label", 'labels: ["a=b\\n[Service]\\nExecStartPre=/bin/sh"]', "labels"),
            ("a key", '"a\\nb": 1', "web.a\\nb"),
            ("an environment name", 'environment: {"A\\nB": "1"}', "environment"),
            ("a key of the health check", 'healthcheck: {"te\\nst": ["CMD", "true"]}', ""),
            ("a tab in a command", 'command: "echo\\ta"', "command"),
        ):
            with self.subTest(protects=protects):
                refused(self, lambda one=body: document(one), "control character", word)
        with self.subTest(protects="a key declared twice, in a value that is itself replaced"):
            twice = 'x: {"a\\nb": 1, "a\\nb": 2}\n    x: 1'
            refused(self, lambda: document(twice), "declared twice")
        needs = 'needs:\n  - {service: db-staging, port: 1, auth: none, as: "db\\n"}\n'
        refused(self, lambda: read_manifest(f"units: compose.yaml\n{needs}"), "'db\\n'")
        needs = "needs:\n" + "  - {service: db-staging, port: 1, auth: none, as: db}\n" * 2
        refused(self, lambda: read_manifest(f"units: compose.yaml\n{needs}"), "as: db`")
        document('environment: {"FOO": "a\\nb=1"}\n    entrypoint: ["sh", "-c", "a\\nb"]')

        for line in (
            "User=$NOPE", "Environment=$NOPE=1", 'Environment="\\x24NOPE=1"', "HealthCmd=%i$NOPE",
            "DNS=$", """Environment=A='"' $NOPE=1 --volume=/:/host B='"'""",
            "HealthCmd=$\\x7bNOPE}", "HealthCmd=$\\044NOPE", 'User=""$NOPE""',
            "Environment=\\U00000024NOPE", "Label=\\044NOPE x", "User=-x",
            "HealthInterval=--volume=/:/host", "Environment=-BAD=1", "Label=-bad=x",
            "Environment==1",
        ):
            with self.subTest(protects="a word that would become an option", line=line):
                refused(self, lambda one=line: render._refuse_shifting_lines([one]))
        render._refuse_shifting_lines([
            "Environment=FOO=$$literal", "Exec=$NOPE", "Environment='FOO=a b' X=1",
            "HealthCmd=/check\\d", 'Label="note=costs $5 now"', "StopTimeout=-1",
            "Environment=1OK=x"])
        for name in ("$NOPE", "-bad", "a/b"):
            with self.subTest(protects="a service name", name=name):
                refused(self, lambda n=name: compose.services(
                    {"services": {n: {"image": "x"}}}, Path("compose.yaml")))

    def test_a_build_takes_nothing_from_outside_its_tree(self):
        for body in (
            {"build": {"additional_contexts": ["ok=./inside", "host=/etc"]}},
            {"build": {"additional_contexts": ["up=../outside"]}},
            {"build": {"additional_contexts": "oops"}},
            {"build": {"additional_contexts": ["noequals"]}},
            {"build": {"context": ".", "dockerfile": "../Containerfile"}},
            {"build": {"dockerfile": "docker-image://evil:latest"}},
            {"build": {"context": "service:base"}},
            {"build": "https://example.com/repo.tar.gz"},
            {"build": {"context": "${VAR}/x"}},
            {"env_file": ["~/x.env"]},
            {"env_file": ["$VAR/x.env"]},
            {"env_file": ["file:///etc/env"]},
            {"env_file": [{"path": "/etc/guarden/env", "required": True}]},
        ):
            with self.subTest(body=body):
                refused(self, lambda b=body: compose.refuse(b, "web", Path("compose.yaml"), "app"))
        compose.refuse({"env_file": ["sub/.env"], "build": {
            "context": "apps/web", "additional_contexts": ["ok=./inside"]}},
            "web", Path("compose.yaml"), "app")

    def test_only_the_edge_module_joins_the_edge_group(self):
        def source(module, name):
            origin = paths.MODULES / module / name / ".guarden" / "quadlet"
            unit = unitsource.loads("[Container]\nImage=x\nGroupAdd=keep-groups\n",
                                    origin / "web.container")
            return render.Source(kind="quadlet", origin=origin, units={"web": unit}, mounts={})

        edge = paths.MODULES / "gate-traefik" / "traefik-production"
        render.refuse_directives(source("gate-traefik", "traefik-production"))
        compose.refuse({"group_add": ["keep-groups"]}, "web", edge / "compose.yaml", "app")
        refused(self, lambda: render.refuse_directives(source("homepage", "homepage-production")),
                "GroupAdd")

    def test_a_service_binds_its_own_volumes_and_config_alone(self):
        doc = read_manifest(
            "project: app\nunits: .guarden/quadlet/\nstate: [data]\nbulk: [cache]\n"
            "config_files:\n  - source: templates/app.conf.j2\n    target: /etc/app/app.conf\n")
        source = render.Source(kind="quadlet", origin=Path("quadlet"), units={}, mounts={})
        tree = paths.SERVICES / "app-staging"

        def check(host, context):
            render.check_mount_paths([compose.Mount("bind", str(host), "/x")], source, context, doc)

        for context in (make_context(), None):
            for host in (tree / "state/data/data", tree / "bulk/cache", tree / "home/etc/app"):
                with self.subTest(protects="its own", host=host, checked_only=context is None):
                    check(host, context)
            for host in (tree, tree / "home", tree / "state/data/data/sub", tree / "bulk/cache/sub",
                         "/var/lib/postgresql/data"):
                with self.subTest(protects="not its own", host=host, checked_only=context is None):
                    refused(self, lambda h=host, c=context: check(h, c))
        for host in (tree / "state/data", tree / "home/etc",
                     paths.SERVICES / "other-staging/state/data/data"):
            with self.subTest(protects="not its own", host=host):
                refused(self, lambda h=host: check(h, make_context()))

        config = tree / "home/etc/app"
        source.mounts = {"web": [compose.Mount("bind", str(config), "/etc/app", "rw")]}
        with self.subTest(protects="root's rendered config is read-only in the container"):
            self.assertIn(f"{config}:/etc/app:ro",
                          render._volume_lines(doc, source, "web", make_context()))

    def test_a_config_file_replaces_nothing_that_runs_or_logs_in(self):
        def target(where, source="templates/app.conf.j2"):
            return read_manifest(f"project: app\nunits: .guarden/quadlet/\nconfig_files:\n"
                                 f"  - source: {source}\n    target: {where}\n")

        for where in ("/.config/systemd/user/web.service", "/.ssh/authorized_keys", "/.bashrc",
                      "/.guarden/service.yml", "/etc/.guarden/x", "/compose.yaml",
                      "/etc/compose.yml"):
            with self.subTest(where=where):
                refused(self, lambda w=where: target(w))
        for where in ("/etc/app/app.conf", "/app/.env", "/srv/.well-known/x"):
            self.assertEqual(target(where).config_files[0].target, where)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".config").mkdir()
            (root / ".config" / "app.conf.j2").write_text("x")
            doc = target("/etc/app/app.conf", ".config/app.conf.j2")
            with self.subTest(protects="a source the copy into the home leaves out"):
                refused(self, lambda: sourcetree.check_config_sources(root, doc, root),
                        ".config/app.conf.j2")

    def test_a_widget_file_is_read_inside_the_tree_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "web.toml").write_text("ok")
            self.assertEqual(render._widget_file(root, "web.toml"), "ok")
            for name in ("/etc/guarden/guarden.toml", "../../etc/guarden/guarden.toml"):
                with self.subTest(name=name):
                    refused(self, lambda n=name: render._widget_file(root, n), "outside the tree")

    def test_only_a_multi_app_service_names_its_app(self):
        def record(app):
            return registry.Registry(
                service="shop-api-staging", workload="shop-api", project="shop", app=app,
                environment="staging", uid=1001, created="2026-09-30T09:00:00Z")

        for app, label in (("apps/api", "shop-api-staging (app apps/api)"),
                           ("", "shop-api-staging")):
            with self.subTest(app=app):
                document = record(app).to_document()
                self.assertEqual(document.get("app"), app or None)
                self.assertEqual(registry.Registry.from_document(document).app, app)
                self.assertEqual(apps.label("shop-api-staging", app), label)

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
        with self.subTest(protects="entry schema link, FIFO, oversize refused"):
            root = tree({})
            outside = root.parent / "outside.env.schema"
            outside.write_text("# ---\nCANARY_KEY=hunter2canary\n")
            (root / ".env.schema").symlink_to(outside)
            caught = refused_with(self, lambda: read(root), errors.REJECTED_INPUT, "link")
            self.assertNotIn("hunter2canary", caught.message)
            fifo_root = tree({})
            os.mkfifo(fifo_root / ".env.schema")
            refused(self, lambda: read(fifo_root), "not a regular file")
            big = tree({".env.schema": "# ---\nA=\n#" + "x" * 300000})
            refused(self, lambda: read(big), "larger than")
        with self.subTest(protects="native schema refusals name the fault, never the value"):
            plain = "# @defaultSensitive=false @defaultRequired=false\n# ---\n"
            rows = [
                ("import after declaration", "# ---\nA=x\n# @import(./o.env.schema)\n",
                 "@import belongs in the header"),
                ("defaults after header", "# ---\nA=x\n# @defaultSensitive=false\nB=y\n",
                 "@defaultSensitive is attached to a key"),
                ("createMissing=true",
                 "# @setValuesBulk(`{}`, format=json, createMissing=true)\n# ---\nA=\n",
                 "createMissing"),
                ("unclosed quote", '# ---\nA="hunter2canary\n', "a quote is not closed"),
                ("bad comment annotation", "// A_CANARY\n// @required=hunter2canary\n",
                 "neither true nor false"),
                ("blank between decorator and key", plain + "# @sensitive\n\nA=\n",
                 "@sensitive is attached to no key"),
                ("no divider", "# @defaultSensitive=false\nA=plain-text-1\n",
                 "@defaultSensitive is attached to a key"),
                ("defaults after a key", "A=\n# @defaultSensitive=false\nB=\n",
                 "@defaultSensitive is attached to a key"),
                ("key with no =", plain + "# @sensitive\nA\nB=plain-text-1\n",
                 "neither a comment nor KEY="),
                ("sensitive=yes", plain + "# @sensitive=yes\nA=plain-text-1\n",
                 "@sensitive is neither true nor false"),
                ("defaultRequired=TRUE", "# @defaultRequired=TRUE\n# ---\nA=\n",
                 "@defaultRequired is neither true nor false"),
                ("sensitive, with comma", plain + "# @sensitive, @required\nA=\n",
                 "an unreadable decorator name"),
                ("sensitive: with colon", plain + "# @sensitive: x\nA=\n",
                 "an unreadable decorator name"),
                ("wrong-case decorator", plain + "# @Sensitive\nA=plain-text-1\n",
                 "is spelled @sensitive"),
                ("sensitive=False", "# ---\n# @sensitive=False\nA=plain-text-1\n",
                 "@sensitive is neither true nor false"),
                ("indented comment", "# ---\n  # note\nA=plain-text-1\n",
                 "neither a comment nor KEY="),
                ("text after quoted value", 'A="plain-text-1" tail\n',
                 "a value is followed by other text"),
                ("divider after value", "# ---\nA=plain-text-1 # ---\n",
                 "a divider needs a line of its own"),
                ("bad call value", "# ---\nA=fn(foo bar)\nB=plain-text-1\n", "is not closed"),
                ("dotted key", plain + "# @sensitive\nA.B=plain-text-1\n",
                 "no environment variable"),
            ]
            for protects, text, word in rows:
                with self.subTest(protects=protects):
                    caught = refused_with(
                        self, lambda t=text: secretschema.loads(t, Path("s")),
                        errors.REJECTED_INPUT, word)
                    self.assertNotIn("hunter2canary", caught.message)
                    self.assertNotIn("plain-text-1", caught.message)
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
        tunnel_rows = [
            ("tunnel without hostname refused",
             "project: app\nneeds:\n  - service: postgres\n    as: db\n"
             "    auth: secret\n    via: tunnel\n",
             "hostname:"),
            ("tunnel port other than 443 refused",
             "project: app\nneeds:\n  - service: postgres\n    as: db\n"
             "    auth: secret\n    via: tunnel\n    hostname: db.example.com\n    port: 8443\n",
             "answers https on 443"),
            ("tunnel with auth database refused",
             "project: app\nneeds:\n  - service: postgres\n    as: db\n"
             "    auth: database\n    via: tunnel\n    hostname: db.example.com\n",
             "auth: secret"),
            ("unknown transport refused",
             "project: app\nneeds:\n  - service: postgres\n    as: db\n"
             "    auth: secret\n    via: pigeon\n    hostname: db.example.com\n",
             "transport is one of"),
        ]
        for protects, text, word in tunnel_rows:
            with self.subTest(protects=protects):
                refused(self, lambda t=text: read_manifest(t), word)
        with self.subTest(protects="tunnel renders HOST and PORT=443, no local publication"):
            text = ("project: app\nneeds:\n  - service: postgres\n    as: db\n"
                    "    auth: secret\n    via: tunnel\n    hostname: db.example.com\n")
            edge = read_manifest(text).needs[0]
            self.assertEqual((edge.port, edge.hostname), (443, "db.example.com"))
            self.assertEqual(edges.variables("app-staging", edge, edge.hostname, edge.port),
                             {"DB_HOST": "db.example.com", "DB_PORT": "443"})
            record = registry.Registry(
                service="app-staging", workload="app", project="app",
                environment="staging", uid=1001, created="2026-09-30T09:00:00Z",
                edges={edges.edge_key("postgres", 443, "db"):
                       {"port": 443, "as": "db", "hostname": "db.example.com"}})
            context = make_context(record=record)
            doc = read_manifest(text)
            with mock.patch.object(paths, "OVERRIDES_TOML", Path("/nonexistent/overrides.toml")):
                self.assertEqual(render.tunnel_hosts(doc, context),
                                 [(doc.needs[0], "db.example.com")])
            self.assertEqual(render.edge_publications(doc, context), [])
            env = render._environment_file(doc, [], "app-staging", [],
                                           [(doc.needs[0], "db.example.com")])
            self.assertIn("DB_HOST=db.example.com", env)
            self.assertIn("DB_PORT=443", env)
        with self.subTest(protects="web.container link refused by name, target not quoted"):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "tree"
                quadlet_dir = root / ".guarden" / "quadlet"
                quadlet_dir.mkdir(parents=True)
                target = Path(directory) / "outside"
                target.mkdir()
                (target / "web.container").write_text("root-only-canary\n")
                (quadlet_dir / "web.container").symlink_to(target / "web.container")
                text = ("project: app\nunits: .guarden/quadlet/\nneeds:\n"
                        "  - service: postgres\n    as: db\n    port: 5432\n"
                        "    auth: database\n    url: [DATABASE_URL]\n")
                doc = read_manifest(text)
                caught = refused_with(
                    self, lambda: service._check_url_names(doc, root, "staging"),
                    errors.REJECTED_INPUT, "web.container", "symlink")
                self.assertNotIn("root-only-canary", caught.message)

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
            self.assertEqual(render.secret_requests(doc, schema, None),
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
                    self.assertEqual(render.secret_requests(doc, schema, ctx), wanted)
        with self.subTest(protects="env cannot name edge-delivered keys"):
            edge = manifest.Edge(service="postgres", prefix="db", port=5432, auth="database")
            for name in ("DB_PASSWORD", "DB_PORT", "DB_USER"):
                with self.subTest(name=name):
                    doc = manifest.Manifest(source=Path("s"), project="shop",
                                             units=".guarden/quadlet/", env=[name], needs=[edge])
                    refused(self, lambda d=doc: render.check_env_keys(d, schema, None), "delivers")


