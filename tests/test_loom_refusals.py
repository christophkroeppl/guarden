"""`loom`'s refusals on repository input: the quadlet allowlist, mount
normalisation, control characters, and the Compose declarations that reach a
host path or drop confinement.

One refusal per item, each exit 2 and naming the file, the section and the
key; and one acceptance per key a real unit in this repository or in the
suites uses, so the allowlist is measured rather than remembered.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from guarden import (
    compose,
    config,
    errors,
    manifest,
    overrides,
    paths,
    registry,
    render,
    unitsource,
)


def _source(text: str, kind: str = "quadlet") -> render.Source:
    if kind == "compose":
        unit = unitsource.loads(text, Path("compose.yaml/web.container"))
        return render.Source(
            kind=kind,
            origin=Path("compose.yaml"),
            units={"web": unit},
            mounts={},
        )
    unit = unitsource.loads(text, Path("web.container"))
    return render.Source(
        kind=kind,
        origin=Path("quadlet"),
        units={"web": unit},
        mounts={},
    )


def _document(text: str) -> manifest.Manifest:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "service.yml"
        path.write_text(text, encoding="utf-8")
        return manifest.read(path)


def _manifest() -> manifest.Manifest:
    return _document(
        "project: app\n"
        "units: .guarden/quadlet/\n"
        "state:\n"
        "  - data\n"
        "bulk:\n"
        "  - cache\n"
        "config_files:\n"
        "  - source: templates/app.conf.j2\n"
        "    target: /etc/app/app.conf\n"
    )


def _context(mounts: list[str] | None = None) -> render.Context:
    record = registry.Registry(
        service="app-staging",
        workload="app",
        project="app",
        environment="staging",
        uid=1101,
        created="2026-09-30T09:00:00Z",
    )
    track = config.Track(
        name="staging",
        host_prefix="staging.",
        gated=False,
        weight=100,
        free_limit=0.2,
        keep_last=0,
        kind="slot",
        fork_from="production",
        cap=None,
        expose="edge",
    )
    configuration = config.Config(
        path="guarden.toml",
        domain="example.com",
        interface="",
        admin_user="operator",
        alias="10.0.2.2",
        tunnel_domain="",
        tunnel_id="",
        publication_range=(20000, 32767),
        modules=(),
        lanes=1,
        tracks=(track,),
        share=config.Share(max_seconds=0, account="", app="", token_name="", scopes=()),
        firewall=config.Firewall(admin_dropin=False),
    )
    return render.Context(
        service="app-staging",
        instance=None,
        record=record,
        config=configuration,
        granted=overrides.Overrides(mounts=list(mounts or [])),
        track=track,
    )


def _refused(test: unittest.TestCase, source: render.Source) -> errors.GuardenError:
    with test.assertRaises(errors.GuardenError) as caught:
        render.refuse_directives(source)
    test.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
    return caught.exception


class QuadletAllowlistTest(unittest.TestCase):
    def test_confinement_keys_in_container_are_refused_by_name(self) -> None:
        for key, value in (
            ("AddCapability", "SYS_ADMIN"),
            ("DropCapability", "ALL"),
            ("GlobalArgs", "--log-level=debug"),
            ("ContainersConfModule", "/etc/containers.conf"),
            ("SeccompProfile", "/usr/share/containers/seccomp.json"),
            ("SecurityLabelDisable", "true"),
            ("SecurityLabelType", "spc_t"),
            ("SecurityLabelLevel", "s0:c1,c2"),
            ("Unmask", "/proc/sysrq-trigger"),
            ("Mask", "/sys/kernel/debug"),
            ("Sysctl", "net.core.somaxconn=1024"),
            ("Rootfs", "/"),
            ("Tmpfs", "/run:size=1m"),
            ("Mount", "type=bind,source=/,destination=/host"),
            ("PodmanArgs", "--privileged"),
            ("Device", "/dev/dri"),
            ("AddDevice", "/dev/dri"),
            ("BindPaths", "/:/host:rslave"),
            ("BindReadOnlyPaths", "/etc/shadow"),
            ("HostUsers", "keep-id"),
            ("UserNS", "keep-id:uid=1000,gid=1000"),
            ("Userns", "keep-id"),
            ("Privileged", "true"),
            ("NoNewPrivileges", "false"),
            ("LoadCredentialEncrypted", "x"),
            ("AuthFile", "/home/app/auth.json"),
            ("Annotation", "probe=one"),
            ("GroupAdd", "keep-groups"),
            ("WorkingDirectory", "/app"),
        ):
            with self.subTest(key=key):
                error = _refused(
                    self,
                    _source(
                        "[Container]\n"
                        "Image=docker.io/library/nginx:1.27\n"
                        f"{key}={value}\n"
                    ),
                )
                message = str(error)
                self.assertIn("web.container", message)
                self.assertIn("[Container]", message)
                self.assertIn(key, message)
                self.assertEqual(len(message.splitlines()), 1)

    def test_host_execution_keys_in_service_are_refused_by_name(self) -> None:
        for key, value in (
            ("ExecStartPre", "/bin/sh"),
            ("ExecStartPost", "/bin/sh"),
            ("ExecStart", "/bin/sh"),
            ("ExecStop", "/bin/sh"),
            ("ExecReload", "/bin/sh"),
            ("Environment", "CONTAINERS_CONF=/etc/containers.conf"),
            ("EnvironmentFile", "/etc/guarden/services/app/env"),
            ("WorkingDirectory", "/etc"),
            ("Type", "oneshot"),
            ("User", "root"),
            ("Group", "root"),
            ("CapabilityBoundingSet", "CAP_SYS_ADMIN"),
            ("AmbientCapabilities", "CAP_SYS_ADMIN"),
            ("DeviceAllow", "/dev/dri rw"),
            ("ProtectSystem", "false"),
            ("ReadWritePaths", "/etc"),
            ("PrivateUsers", "false"),
            ("DynamicUser", "true"),
        ):
            with self.subTest(key=key):
                error = _refused(
                    self,
                    _source(
                        "[Container]\n"
                        "Image=docker.io/library/nginx:1.27\n"
                        "[Service]\n"
                        f"{key}={value}\n"
                    ),
                )
                message = str(error)
                self.assertIn("web.container", message)
                self.assertIn("[Service]", message)
                self.assertIn(key, message)

    def test_unknown_sections_and_unit_keys_are_refused_by_name(self) -> None:
        cases = (
            ("[Install]\nWantedBy=default.target\n", "[Install]"),
            ("[Pod]\nNetwork=pasta\n", "[Pod]"),
            ("[Unit]\nConditionPathExists=/etc/shadow\n", "ConditionPathExists"),
            ("[Unit]\nExecStart=/bin/sh\n", "ExecStart"),
            ("[Container]\nNoSuchKey=1\n", "NoSuchKey"),
        )
        for extra, named in cases:
            with self.subTest(named=named):
                error = _refused(
                    self,
                    _source("[Container]\nImage=docker.io/library/nginx:1.27\n" + extra),
                )
                self.assertIn(named, str(error))

    def test_caps_and_weights_keep_their_owner_messages(self) -> None:
        error = _refused(
            self,
            _source("[Container]\nImage=x\nMemory=2g\n"),
        )
        self.assertIn("Memory", str(error))
        self.assertIn("'web'", str(error))
        self.assertIn("drop-in", str(error))

        error = _refused(
            self,
            _source("[Container]\nImage=x\n[Service]\nStartupCPUWeight=5\n"),
        )
        self.assertIn("StartupCPUWeight", str(error))
        self.assertIn("guarden.toml", str(error))

        error = _refused(
            self,
            _source("[Container]\nImage=x\n[Service]\nOOMScoreAdjust=500\n"),
        )
        self.assertIn("OOMScoreAdjust", str(error))
        self.assertIn("drop-in", str(error))

    def test_non_pasta_network_keeps_its_message(self) -> None:
        error = _refused(
            self,
            _source("[Container]\nImage=x\nNetwork=slirp4netns\n"),
        )
        self.assertIn("Network", str(error))
        self.assertIn("pasta", str(error))

    def test_keys_real_units_use_are_kept(self) -> None:
        render.refuse_directives(
            _source(
                "[Unit]\n"
                "Description=the web container\n"
                "After=network-online.target\n"
                "Wants=network-online.target\n"
                "Requires=db.service\n"
                "[Container]\n"
                "Image=docker.io/library/nginx:1.27\n"
                "ContainerName=web-by-another-name\n"
                "Entrypoint=/opt/bin/app\n"
                "Exec=-datadir=/data --flag=1\n"
                "Environment=APP_MODE=production\n"
                "EnvironmentFile=/etc/guarden/services/app/env\n"
                "Label=app=web\n"
                "User=1000\n"
                "HostName=webhost\n"
                "WorkingDir=/app\n"
                "Volume=data:/var/lib/app\n"
                "PublishPort=8080:80\n"
                "Network=pasta:--map-gw\n"
                "AddHost=elsewhere:10.0.0.1\n"
                "Secret=APP_SECRET,type=mount\n"
                "Pod=app.pod\n"
                "HealthCmd=curl -f http://127.0.0.1/\n"
                "StopSignal=SIGTERM\n"
                "[Service]\n"
                "Restart=always\n"
                "RestartSec=5s\n"
                "TimeoutStartSec=30s\n"
                "TimeoutStopSec=10s\n"
                "CPUWeight=5\n"
                "IOWeight=5\n"
            )
        )


class EdgeModuleExceptionTest(unittest.TestCase):
    def _edge_source(self, module: str, service: str) -> render.Source:
        origin = paths.MODULES / module / service / ".guarden" / "quadlet"
        unit = unitsource.loads(
            "[Container]\n"
            "Image=docker.io/library/nginx:1.27\n"
            "GroupAdd=keep-groups\n"
            "Annotation=probe=one\n",
            origin / "web.container",
        )
        return render.Source(kind="quadlet", origin=origin, units={"web": unit}, mounts={})

    def test_groupadd_and_annotation_are_the_edge_modules_alone(self) -> None:
        render.refuse_directives(
            self._edge_source("gate-traefik", "traefik-production")
        )
        for module, service in (
            ("homepage", "homepage-production"),
            ("cloudflared", "cloudflared-production"),
        ):
            with self.subTest(module=module):
                error = _refused(self, self._edge_source(module, service))
                self.assertIn("GroupAdd", str(error))

    def test_compose_group_add_and_annotations_follow_the_same_exception(self) -> None:
        for body in ({"group_add": ["keep-groups"]}, {"annotations": ["probe=one"]}):
            with self.subTest(body=body):
                with self.assertRaises(errors.GuardenError):
                    compose.refuse(body, "web", Path("compose.yaml"), "app")
                edge = (
                    paths.MODULES
                    / "gate-traefik"
                    / "traefik-production"
                    / "compose.yaml"
                )
                compose.refuse(body, "web", edge, "app")


class TranslatedComposeTest(unittest.TestCase):
    def test_confinement_keys_in_a_translated_unit_are_refused(self) -> None:
        for line in (
            "AddCapability=SYS_ADMIN",
            "Mount=type=bind,source=/,destination=/host",
            "GroupAdd=keep-groups",
            "Annotation=probe=one",
        ):
            with self.subTest(line=line):
                error = _refused(
                    self,
                    _source(
                        f"[Container]\nImage=docker.io/library/nginx:1.27\n{line}\n",
                        kind="compose",
                    ),
                )
                self.assertIn("compose", str(error))

    def test_a_host_command_in_a_translated_service_is_refused(self) -> None:
        error = _refused(
            self,
            _source(
                "[Container]\nImage=docker.io/library/nginx:1.27\n"
                "[Service]\nExecStartPre=/bin/sh\n",
                kind="compose",
            ),
        )
        self.assertIn("ExecStartPre", str(error))

    def test_keys_podlet_emits_for_ordinary_fields_are_kept(self) -> None:
        render.refuse_directives(
            _source(
                "[Unit]\nDescription=app web\n"
                "[Container]\n"
                "Image=docker.io/library/nginx:1.27\n"
                "Entrypoint=/opt/bin/app\n"
                "Exec=--flag=1\n"
                "Environment=APP_MODE=production\n"
                "Label=app=web\n"
                "User=1000\n"
                "WorkingDir=/app\n"
                "HostName=webhost\n"
                "HealthCmd=true\n"
                "HealthInterval=30s\n"
                "ReadOnly=true\n"
                "StopSignal=SIGTERM\n"
                "StopTimeout=30\n"
                "DNS=1.1.1.1\n"
                "DNSSearch=example.com\n"
                "Group=1000\n"
                "ExposeHostPort=9000\n"
                "Pull=always\n"
                "RunInit=true\n"
                "Network=host\n"
                "[Service]\nRestart=always\n",
                kind="compose",
            )
        )


class ControlCharacterTest(unittest.TestCase):
    def test_a_tab_in_a_value_is_refused_at_parse(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            unitsource.loads(
                "[Container]\nImage=x\n[Service]\nExecStartPre=/bin/sh\t-c\n",
                Path("web.container"),
            )
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)

    def test_control_characters_in_an_allowed_key_are_refused(self) -> None:
        for value in ("always\tfoo", "a\x01b", "a\x7fb", "a\x0bb"):
            with self.subTest(value=value):
                with self.assertRaises(errors.GuardenError):
                    unitsource.loads(
                        f"[Container]\nImage=x\nEnvironment=X={value}\n",
                        Path("web.container"),
                    )

    def test_format_line_refuses_a_control_character(self) -> None:
        with self.assertRaises(errors.GuardenError):
            unitsource.format_line("Restart", "always\tfoo", Path("web.container"))


class ComposeControlTest(unittest.TestCase):
    def _document(self, text: str) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "compose.yaml"
            path.write_text(text, encoding="utf-8")
            return compose.document(path)

    def test_a_newline_podlet_emits_unescaped_is_refused_by_path(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            self._document(
                "services:\n"
                "  web:\n"
                "    image: docker.io/library/nginx:1.27\n"
                '    runtime: "crun\\nMount=type=bind,source=/,destination=/host\\nx="\n'
            )
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("services.web.runtime", str(caught.exception))

    def test_a_newline_in_a_label_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            self._document(
                "services:\n"
                "  web:\n"
                "    image: docker.io/library/nginx:1.27\n"
                '    labels: ["a=b\\n[Service]\\nExecStartPre=/bin/sh"]\n'
            )
        self.assertIn("services.web.labels", str(caught.exception))

    def test_a_control_character_in_a_key_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            self._document(
                "services:\n"
                "  web:\n"
                "    image: docker.io/library/nginx:1.27\n"
                '    "a\\nb": 1\n'
            )

    def test_multiline_command_spellings_podlet_keeps_on_one_line_are_kept(self) -> None:
        self._document(
            "services:\n"
            "  web:\n"
            "    image: docker.io/library/nginx:1.27\n"
            "    command: |\n"
            "      --flag=1\n"
            "      --other=2\n"
            '    entrypoint: ["sh", "-c", "echo a\\necho b"]\n'
            '    environment: {"FOO": "a\\nb=1"}\n'
            '    healthcheck: {"test": ["CMD", "true\\ntrue"]}\n'
        )

    def test_a_tab_in_a_command_is_still_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            self._document(
                "services:\n"
                "  web:\n"
                "    image: docker.io/library/nginx:1.27\n"
                '    command: "echo\\ta"\n'
            )


class MountPathTest(unittest.TestCase):
    def test_under_normalises_before_comparing(self) -> None:
        self.assertTrue(render._under("/etc/guarden/edge", "/etc/guarden"))
        self.assertTrue(render._under("/etc/guarden//edge", "/etc/guarden"))
        self.assertTrue(render._under("/etc/guarden/./edge", "/etc/guarden"))
        self.assertFalse(render._under("/etc/guarden/../shadow", "/etc/guarden"))
        self.assertFalse(render._under("/etc/guardenx", "/etc/guarden"))

    def test_a_climbing_quadlet_source_is_refused(self) -> None:
        unit = unitsource.loads("[Container]\nImage=x\n", Path("web.container"))
        for value in (
            "/etc/guarden/../..:/host",
            "/etc/guarden/edge/../../shadow:/host",
            "type=bind,source=/etc/guarden/../shadow,destination=/host",
        ):
            with self.subTest(value=value):
                with self.assertRaises(errors.GuardenError):
                    render._quadlet_mount(value, unit)

    def test_a_quadlet_source_is_normalised_lexically(self) -> None:
        unit = unitsource.loads("[Container]\nImage=x\n", Path("web.container"))
        mount = render._quadlet_mount("/etc/guarden//edge/./conf:/x:ro", unit)
        self.assertEqual(mount.source, "/etc/guarden/edge/conf")

    def test_a_climbing_compose_source_is_refused(self) -> None:
        path = Path("compose.yaml")
        with self.assertRaises(errors.GuardenError):
            compose.mounts(
                {"volumes": ["/etc/guarden/../shadow:/host"]}, "web", path
            )
        mount = compose.mounts(
            {"volumes": ["/etc/guarden//edge:/host"]}, "web", path
        )[0]
        self.assertEqual(mount.source, "/etc/guarden/edge")

    def test_a_declared_volume_bind_and_below_it_are_kept_in_render(self) -> None:
        services = str(paths.SERVICES)
        document = _manifest()
        source = _source("[Container]\nImage=x\n")
        context = _context()
        for host in (
            f"{services}/app-staging/state/data/data",
            f"{services}/app-staging/state/data/data/sub",
            f"{services}/app-staging/bulk/cache",
            f"{services}/app-staging/bulk/cache/sub",
            f"{services}/app-staging/home/etc/app",
            f"{services}/app-staging/home/etc/app/app.conf",
            "/etc/guarden/edge",
        ):
            with self.subTest(host=host):
                render.check_mount_paths(
                    [compose.Mount(kind="bind", source=host, target="/x")],
                    source,
                    context,
                    document,
                )

    def test_a_whole_tree_or_home_bind_is_refused_in_render(self) -> None:
        services = str(paths.SERVICES)
        document = _manifest()
        source = _source("[Container]\nImage=x\n")
        context = _context()
        for host in (
            f"{services}/app-staging",
            f"{services}/app-staging/home",
            f"{services}/app-staging/state",
            f"{services}/app-staging/state/data",
            f"{services}/other-staging/state/data/data",
            f"{services}/app-staging/home/etc",
            "/var/lib/postgresql/data",
        ):
            with self.subTest(host=host):
                with self.assertRaises(errors.GuardenError) as caught:
                    render.check_mount_paths(
                        [compose.Mount(kind="bind", source=host, target="/x")],
                        source,
                        context,
                        document,
                    )
                self.assertIn("not the service's own volume", str(caught.exception))

    def test_mounts_allow_is_an_admin_grant_in_render(self) -> None:
        document = _manifest()
        source = _source("[Container]\nImage=x\n")
        context = _context(mounts=["/dev/dri"])
        render.check_mount_paths(
            [compose.Mount(kind="bind", source="/dev/dri/card0", target="/x")],
            source,
            context,
            document,
        )
        with self.assertRaises(errors.GuardenError):
            render.check_mount_paths(
                [compose.Mount(kind="bind", source="/dev", target="/x")],
                source,
                context,
                document,
            )

    def test_check_mode_narrows_to_declared_shapes(self) -> None:
        services = str(paths.SERVICES)
        document = _manifest()
        source = _source("[Container]\nImage=x\n")
        for host in (
            f"{services}/any-staging/state/data/data",
            f"{services}/any-staging/bulk/cache/sub",
            f"{services}/any-staging/home/etc/app",
        ):
            with self.subTest(host=host):
                render.check_mount_paths(
                    [compose.Mount(kind="bind", source=host, target="/x")],
                    source,
                    None,
                    document,
                )
        for host in (
            f"{services}/any-staging",
            f"{services}/any-staging/home",
            f"{services}/any-staging/state/data/data2".replace("data2", "other/data"),
        ):
            with self.subTest(host=host):
                with self.assertRaises(errors.GuardenError):
                    render.check_mount_paths(
                        [compose.Mount(kind="bind", source=host, target="/x")],
                        source,
                        None,
                        document,
                    )


class ComposeRefusalTest(unittest.TestCase):
    def _refuse(self, body: dict, container: str = "web") -> errors.GuardenError:
        with self.assertRaises(errors.GuardenError) as caught:
            compose.refuse(body, container, Path("compose.yaml"), "app")
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        return caught.exception

    def test_security_opt_is_refused_by_name(self) -> None:
        for opt in ("label=disable", "seccomp=unconfined", "no-new-privileges:true"):
            with self.subTest(opt=opt):
                error = self._refuse({"security_opt": [opt]})
                self.assertIn("security_opt", str(error))
                self.assertIn("'web'", str(error))

    def test_tmpfs_is_refused_by_name(self) -> None:
        error = self._refuse({"tmpfs": ["/scratch"]})
        self.assertIn("tmpfs", str(error))

    def test_extends_is_refused_by_name(self) -> None:
        for value in ("base", {"service": "base"}, {"file": "other.yaml", "service": "base"}):
            with self.subTest(value=value):
                error = self._refuse({"extends": value})
                self.assertIn("extends", str(error))

    def test_an_env_file_leaving_the_tree_is_refused_by_name(self) -> None:
        for value in (
            ["/etc/guarden/env"],
            ["../outside.env"],
            [{"path": "/etc/guarden/env", "required": True}],
            "foo/../bar.env",
        ):
            with self.subTest(value=value):
                error = self._refuse({"env_file": value})
                self.assertIn("env_file", str(error))

    def test_a_build_context_leaving_the_tree_is_refused_by_name(self) -> None:
        for value in (
            {"context": "/etc", "dockerfile": "Containerfile"},
            {"context": "../outside", "dockerfile": "Containerfile"},
            {"context": ".", "dockerfile": "../Containerfile"},
            "/etc",
            "../outside",
        ):
            with self.subTest(value=value):
                error = self._refuse({"build": value})
                self.assertIn("build", str(error))

    def test_an_include_is_refused_by_name(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            compose.refuse_document(
                {"include": ["other.yaml"]}, Path("compose.yaml"), "app"
            )
        self.assertIn("include", str(caught.exception))

    def test_file_backed_secrets_and_configs_are_refused_by_name(self) -> None:
        for document in (
            {"secrets": {"s": {"file": "./s.txt"}}},
            {"secrets": {"s": {"environment": "TOKEN"}}},
            {"configs": {"c": {"file": "./c.txt"}}},
        ):
            with self.subTest(document=document):
                with self.assertRaises(errors.GuardenError) as caught:
                    compose.refuse_document(document, Path("compose.yaml"), "app")
                key = next(iter(document))
                self.assertIn(key, str(caught.exception))

    def test_external_secrets_and_tree_builds_are_kept(self) -> None:
        compose.refuse_document(
            {"secrets": {"s": {"external": True}}}, Path("compose.yaml"), "app"
        )
        compose.refuse(
            {"build": {"context": ".", "dockerfile": "Containerfile"}},
            "web",
            Path("compose.yaml"),
            "app",
        )
        compose.refuse(
            {
                "image": "docker.io/library/nginx:1.27",
                "labels": ["app=web"],
                "working_dir": "/app",
                "read_only": True,
                "healthcheck": {"test": ["CMD", "true"]},
                "restart": "unless-stopped",
            },
            "web",
            Path("compose.yaml"),
            "app",
        )


class AdditionalContextsTest(unittest.TestCase):
    def _refuse(self, body: dict) -> errors.GuardenError:
        with self.assertRaises(errors.GuardenError) as caught:
            compose.refuse(body, "web", Path("compose.yaml"), "app")
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        return caught.exception

    def test_list_form_contexts_leaving_the_tree_are_refused(self) -> None:
        for extra in (
            ["host=/etc"],
            ["up=../outside"],
            ["ok=./inside", "host=/etc"],
        ):
            with self.subTest(extra=extra):
                error = self._refuse({"build": {"additional_contexts": extra}})
                self.assertIn("additional_contexts", str(error))

    def test_list_form_context_inside_the_tree_is_kept(self) -> None:
        compose.refuse(
            {"build": {"additional_contexts": ["ok=./inside", "also=plain"]}},
            "web",
            Path("compose.yaml"),
            "app",
        )

    def test_a_malformed_additional_contexts_is_refused(self) -> None:
        for extra in ("oops", [42], ["noequals"]):
            with self.subTest(extra=extra):
                self._refuse({"build": {"additional_contexts": extra}})


class TreePathRuleTest(unittest.TestCase):
    def _refuse(self, body: dict) -> errors.GuardenError:
        with self.assertRaises(errors.GuardenError) as caught:
            compose.refuse(body, "web", Path("compose.yaml"), "app")
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        return caught.exception

    def test_tilde_dollar_and_scheme_paths_are_refused(self) -> None:
        for value in ("~/x.env", "~app/x.env", "$VAR/x.env", "${VAR}/x.env", "file:///etc/env"):
            with self.subTest(value=value):
                self._refuse({"env_file": [value]})
                self._refuse({"build": {"context": value}})

    def test_a_scheme_in_a_dockerfile_or_context_is_refused(self) -> None:
        self._refuse({"build": {"dockerfile": "docker-image://evil:latest"}})
        self._refuse({"build": {"context": "service:base"}})
        self._refuse({"build": "https://example.com/repo.tar.gz"})

    def test_plain_relative_paths_are_kept(self) -> None:
        compose.refuse(
            {
                "env_file": ["subdir/.env"],
                "build": {"context": "apps/web", "dockerfile": "Containerfile"},
            },
            "web",
            Path("compose.yaml"),
            "app",
        )


class ComposeKeyControlTest(unittest.TestCase):
    def _document(self, text: str) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "compose.yaml"
            path.write_text(text, encoding="utf-8")
            return compose.document(path)

    def test_a_newline_in_an_environment_key_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            self._document(
                "services:\n"
                "  web:\n"
                "    image: docker.io/library/nginx:1.27\n"
                '    environment: {"A\\nB": "1"}\n'
            )
        self.assertIn("environment", str(caught.exception))

    def test_a_newline_in_a_healthcheck_key_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            self._document(
                "services:\n"
                "  web:\n"
                "    image: docker.io/library/nginx:1.27\n"
                '    healthcheck: {"te\\nst": ["CMD", "true"]}\n'
            )


class ComposeDuplicateKeyTest(unittest.TestCase):
    def _document(self, text: str) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "compose.yaml"
            path.write_text(text, encoding="utf-8")
            return compose.document(path)

    def test_a_duplicate_key_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            self._document(
                "services:\n"
                "  web:\n"
                "    image: docker.io/library/nginx:1.27\n"
                "    cap_add: [SYS_ADMIN]\n"
                "    image: docker.io/library/alpine:3.20\n"
            )
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("image", str(caught.exception))

    def test_a_duplicate_nested_key_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            self._document(
                "services:\n"
                "  web:\n"
                "    image: docker.io/library/nginx:1.27\n"
                "    environment:\n"
                "      MODE: a\n"
                "      MODE: b\n"
            )

    def test_more_than_one_document_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            self._document(
                "services:\n"
                "  web:\n"
                "    image: docker.io/library/nginx:1.27\n"
                "---\n"
                "services:\n"
                "  db:\n"
                "    image: docker.io/library/alpine:3.20\n"
            )


class NamespaceRefusalTest(unittest.TestCase):
    def _refuse(self, body: dict) -> errors.GuardenError:
        with self.assertRaises(errors.GuardenError) as caught:
            compose.refuse(body, "web", Path("compose.yaml"), "app")
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        return caught.exception

    def test_namespace_sharing_keys_are_refused_by_name(self) -> None:
        for key, value in (
            ("ipc", "host"),
            ("uts", "host"),
            ("cgroup", "host"),
            ("device_cgroup_rules", ["a *:* rwm"]),
            ("volumes_from", ["db"]),
            ("use_api_socket", True),
            ("storage_opt", {"size": "1g"}),
        ):
            with self.subTest(key=key):
                error = self._refuse({key: value})
                self.assertIn(key, str(error))

    def test_pid_is_refused_in_every_non_empty_form(self) -> None:
        for value in ("host", " host ", "container:db", "service:db"):
            with self.subTest(value=value):
                error = self._refuse({"pid": value})
                self.assertIn("pid", str(error))


class UnitSourceBoundaryTest(unittest.TestCase):
    def test_a_trailing_vertical_tab_in_a_value_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            unitsource.loads(
                "[Container]\nImage=x\nEnvironment=A=1\x0b\n", Path("web.container")
            )

    def test_line_separator_characters_are_refused_not_split_on(self) -> None:
        for char in ("", "\u2028", "\u2029", "\x1d"):
            with self.subTest(char=repr(char)):
                with self.assertRaises(errors.GuardenError):
                    unitsource.loads(
                        f"[Container]\nImage=x\nEnvironment=A=1{char}B=2\n",
                        Path("web.container"),
                    )

    def test_a_lone_carriage_return_in_a_value_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            unitsource.loads(
                "[Container]\nImage=x\nEnvironment=A=1\rB=2\n", Path("web.container")
            )

    def test_crlf_line_endings_are_accepted(self) -> None:
        unit = unitsource.loads(
            "[Container]\r\nImage=x\r\nEnvironment=A=1\r\n", Path("web.container")
        )
        self.assertEqual(unit.one("Container", "Environment"), "A=1")

    def test_a_tab_next_to_the_equals_stays_legal(self) -> None:
        unit = unitsource.loads(
            "[Container]\nImage\t=\tx\nEnvironment=A=1\n", Path("web.container")
        )
        self.assertEqual(unit.one("Container", "Image"), "x")


if __name__ == "__main__":
    unittest.main()
