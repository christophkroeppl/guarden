"""The firewall files root writes: whom each port answers, and what a broken input costs."""

from __future__ import annotations

import contextlib
import io
import shutil
import unittest
from pathlib import Path
from unittest import mock

from temphost import ADMIN, ME, TempHost, instance, record

from guarden import (
    conf,
    edgeconf,
    errors,
    firewall,
    hosttool,
    manifest,
    paths,
    registry,
    service,
    weedr,
)
from guarden import (
    config as config_mod,
)

MODULES = Path(__file__).resolve().parents[2] / "modules"
EDGE, TUNNEL, APP, OTHER = 1000, 1200, 1001, 1002
APP_NAME = "app-production"


class FirewallHost(TempHost):
    def setUp(self) -> None:
        super().setUp()
        shutil.copytree(MODULES, paths.MODULES)
        self.config("gate-traefik", "cloudflared",
                    ingress='tunnel_domain = "tunnel.example.net"')
        self.replace(firewall, "owner", lambda: ME)
        self.have("traefik-production", EDGE, api=20000, web=20001, websecure=20002,
                  warpsecure=20003, tcp0=20010)
        self.change("traefik-production", control_surface=True)
        self.have("cloudflared-production", TUNNEL)
        self.have(APP_NAME, APP, web=20020)
        self.have("other-production", OTHER, web=20030)
        for name in (APP_NAME, "other-production"):
            self.put(paths.service_home(name) / manifest.MANIFEST_REL,
                     "units: compose.yaml\nports:\n  - {container: web, port: 18080}\n"
                     "routes:\n  - {container: web, port: 3000, host: web}\n")

    def have(self, name: str, uid: int, **publication) -> None:
        registry.save(record(name, uid=uid, publication=publication), ME)

    def change(self, name: str, **fields) -> None:
        held = registry.load(name)
        for field, value in fields.items():
            setattr(held, field, value)
        registry.save(held, ME)

    def grant(self, name: str, text: str) -> None:
        self.put(paths.overrides(name), text)

    def install(self) -> str:
        with contextlib.redirect_stderr(io.StringIO()) as said:
            firewall.install(config_mod.load())
        return said.getvalue()

    def main(self) -> str:
        return firewall.SERVICES_CONF.read_text()

    def answers_to(self, name: str, port: int) -> set[int]:
        lines = (firewall.SERVICES_DIR / f"{name}.conf").read_text().splitlines()
        return {int(line.split("uid-owner ")[1].split()[0]) for line in lines
                if f"dport {port} jump ACCEPT" in line and "uid-owner" in line}


class AcceptTest(FirewallHost):
    def test_a_port_answers_the_ones_who_dial_it_and_nobody_else(self) -> None:
        self.change("other-production", route_destinations={"web": "loopback"})
        self.install()
        for protects, name, port, uids in (
            ("the edge's API is the admin's alone", "traefik-production", 20000, {ADMIN}),
            ("the connector reaches the edge's TLS door", "traefik-production", 20003,
             {EDGE, TUNNEL}),
            ("and never the public one", "traefik-production", 20002, {EDGE}),
            ("an edge route answers the edge", APP_NAME, 20020, {APP, EDGE}),
            ("a loopback route answers its own service", "other-production", 20030, {OTHER}),
        ):
            with self.subTest(protects=protects):
                self.assertEqual(self.answers_to(name, port), uids)
        for port, publication in ((443, 20003), (80, 20001)):
            self.assertIn(f"uid-owner {TUNNEL} daddr 127.0.0.1 proto tcp dport {port} "
                          f"DNAT to 127.0.0.1:{publication};", self.main())

    def test_a_preview_answers_the_edge_for_its_own_routes_whoever_deployed_last(self) -> None:
        name = "app-preview"
        for destination, uids in (("edge", {APP, EDGE}), ("tunnel", {APP, EDGE}),
                                  ("loopback", {APP})):
            with self.subTest(destination=destination):
                one, two = instance("one"), instance("two")
                one.publication, two.publication = {"web": 20040}, {"api": 20041}
                registry.save(record(
                    name, uid=APP, instances={"one": one, "two": two},
                    route_hosts={"shop": "preview.shop"},
                    route_destinations={"shop": destination}, route_refs={"shop": ["one"]}), ME)
                self.put(paths.service_home(name) / manifest.MANIFEST_REL, "routes:\n"
                         "  - {container: api, port: 80, host: gone}\n")
                for ref, label, container in (("one", "shop", "web"), ("two", "gone", "api")):
                    self.put(paths.SHARED / name / "instances" / ref / "routes.toml",
                             f'[[traefik]]\nlabel = "{label}"\ncontainer = "{container}"\n')
                self.install()
                self.assertEqual(self.answers_to(name, 20040), uids)
                self.assertEqual(self.answers_to(name, 20041), {APP})

    def test_a_tunnel_route_answers_the_edge_and_not_the_connector(self) -> None:
        self.change(APP_NAME, route_destinations={"web": "tunnel"})
        self.install()
        self.assertEqual(self.answers_to(APP_NAME, 20020), {APP, EDGE})

    def test_only_the_marked_sign_in_provider_answers_the_edge_off_the_edge(self) -> None:
        self.change("other-production", route_destinations={"web": "loopback"})
        for marker, uids in (("other-production", {OTHER, EDGE}), (APP_NAME, {OTHER})):
            with self.subTest(marker=marker), \
                 mock.patch.object(edgeconf, "read_marker", return_value=marker):
                self.install()
                self.assertEqual(self.answers_to("other-production", 20030), uids)

    def test_an_edge_without_the_tunnel_door_gives_the_connector_nothing(self) -> None:
        self.change("traefik-production", publication={"web": 20001, "websecure": 20002})
        self.assertIn("warpsecure", self.install())
        everything = self.main() + "".join(
            path.read_text() for path in firewall.SERVICES_DIR.glob("*.conf"))
        self.assertNotIn(f"uid-owner {TUNNEL} daddr 127.0.0.1", everything)
        self.assertNotIn("table nat\nchain OUTPUT", everything)

    def test_a_tcp_claim_opens_its_slot_only_while_its_route_is_public(self) -> None:
        self.grant(APP_NAME, '[tcp]\nroutes = { socks = "tcp0" }\n')
        rules = paths.SHARED / APP_NAME / "routes.toml"
        row = '[[traefik]]\nlabel = "socks"\nprotocol = "{}"\ndestination = "{}"\n'
        public = "dport 1080 DNAT to 127.0.0.1:20010"
        for protects, protocol, destination, opened in (
            ("a public tcp route", "tcp", "edge", True),
            ("a tunnel route opens no public port", "tcp", "tunnel", False),
            ("a route that became http", "http", "edge", False),
        ):
            with self.subTest(protects=protects):
                self.put(rules, row.format(protocol, destination))
                self.install()
                self.assertEqual(public in self.main(), opened)
                self.assertEqual(
                    f"uid-owner {TUNNEL} daddr 127.0.0.1 proto tcp dport 20010 jump ACCEPT;"
                    in self.main(), destination == "tunnel")
        self.grant(APP_NAME, '[tcp]\nroutes = { socks = "tcp9" }\n')
        self.assertIn("no such TCP slot", self.install())


class FaultTest(FirewallHost):
    def test_a_manifest_a_service_broke_costs_only_its_own_rules(self) -> None:
        self.grant(APP_NAME, '[ports]\nopen = ["18080/tcp"]\n')
        self.install()
        healthy = (firewall.SERVICES_DIR / f"{APP_NAME}.conf").read_text()
        self.have("broken-production", 1003, web=20040)
        self.put(paths.service_home("broken-production") / manifest.MANIFEST_REL,
                 b"\xff\xfe routes: [")
        self.grant("broken-production", '[ports]\nopen = ["18081/tcp"]\n')
        said = self.install()
        self.assertEqual(
            len([one for one in said.splitlines() if "broken-production" in one]), 1, said)
        self.assertEqual((firewall.SERVICES_DIR / f"{APP_NAME}.conf").read_text(), healthy)
        self.assertEqual(self.answers_to("broken-production", 20040), {1003})
        self.assertIn("dport 18080 DNAT to 127.0.0.1:20020;", self.main())
        self.assertNotIn("dport 18081", self.main())
        self.assertTrue(self.main().rstrip().endswith("daddr 127.0.0.0/8 jump DROP;\n}"))

    def test_a_broken_file_of_the_hosts_own_changes_no_installed_rule(self) -> None:
        self.install()
        files = [firewall.SERVICES_CONF, *firewall.SERVICES_DIR.glob("*.conf")]
        before = [path.read_text() for path in files]
        claim = '[tcp]\nroutes = { socks = "tcp0" }\n'
        entry = paths.registry(APP_NAME)
        whole = f'service = "{APP_NAME}"\nuid = 1001\n'
        module = paths.MODULES / "gate-traefik" / "module.toml"
        granted = paths.overrides(APP_NAME)
        rows = [
            ("registry that does not parse", {entry: "uid = [\n"}),
            ("empty registry", {entry: ""}),
            ("registry uid of another type", {entry: f'service = "{APP_NAME}"\nuid = "x"\n'}),
            ("registry instances of another type", {entry: whole + "instances = 5\n"}),
            ("registry port of another type", {entry: whole + '[publication]\nweb = "x"\n'}),
            ("overrides of another type", {granted: "[ports]\nopen = 5\n"}),
            ("module that does not parse", {module: "name = [\n"}),
            ("configuration that does not parse", {paths.GUARDEN_TOML: "modules = [\n"}),
            ("rendered routes that do not parse",
             {granted: claim, paths.SHARED / APP_NAME / "routes.toml": "x = [\n"}),
            ("one slot for two services", {
                path: text for name in (APP_NAME, "other-production") for path, text in (
                    (paths.overrides(name), claim),
                    (paths.SHARED / name / "routes.toml",
                     '[[traefik]]\nlabel = "socks"\nprotocol = "tcp"\n'))}),
        ]
        rows += [(f"open port {value!r}", {granted: f'[ports]\nopen = ["{value}"]\n'})
                 for value in ("abc/tcp", "80/xyz", "70000/tcp", "")]
        for protects, broken in rows:
            old = {path: path.read_text() if path.exists() else None for path in broken}
            with self.subTest(protects=protects):
                for path, text in broken.items():
                    self.put(path, text)
                with self.refused(errors.HOST_NOT_AS_ASSUMED):
                    self.install()
                self.assertEqual([path.read_text() for path in files], before)
            for path, text in old.items():
                path.unlink() if text is None else path.write_text(text)
        self.install()

    def test_host_files_that_are_not_text_are_said_and_not_guessed(self) -> None:
        for path, read in (
            (self.root / "some.toml", conf.read_toml),
            (edgeconf.MARKER, lambda _path: edgeconf.read_marker()),
            (paths.CLOUDFLARE_IPS, lambda _path: firewall._cloudflare_ranges()),
        ):
            with self.subTest(path=path), self.refused(errors.HOST_NOT_AS_ASSUMED, path):
                read(self.put(path, b"\xff192.0.2.0/24\n"))

    def test_a_start_waits_for_rules_that_are_there(self) -> None:
        unit = self.put(self.root.joinpath(*firewall.UNIT_PATH))
        self.install()
        rules = firewall.SERVICES_DIR / f"{APP_NAME}.conf"
        clock = iter(range(0, 100000, 100))
        with mock.patch.object(service.time, "monotonic", lambda: next(clock)), \
             mock.patch.object(service.time, "sleep"), \
             mock.patch.object(service.hosttool_mod, "run",
                               return_value=hosttool.Result((), 127, "", "")), \
             mock.patch.object(firewall, "sync"):
            service.ensure_firewall_convergence(APP_NAME)
            for protects, path, text, word in (
                ("no rule for the port", rules, "", "publication 20020 accept rule"),
                ("no firewall unit", unit, None, "not installed"),
                ("no configuration", paths.GUARDEN_TOML, "x = [\n", "host configuration"),
            ):
                with self.subTest(protects=protects):
                    old = path.read_text()
                    path.unlink() if text is None else path.write_text(text)
                    with self.refused(errors.HOST_NOT_AS_ASSUMED, word):
                        service.ensure_firewall_convergence(APP_NAME)
                    path.write_text(old)


class ExposureTest(FirewallHost):
    def test_a_host_under_the_tunnel_domain_is_not_put_on_the_public_edge(self) -> None:
        host = "app.tunnel.example.net"
        self.change(APP_NAME, route_hosts={host: host}, exposure="loopback",
                    route_destinations={host: "loopback"})
        before = paths.registry(APP_NAME).read_text()
        settings = config_mod.load()
        track = next(one for one in settings.tracks if one.name == "production")
        with self.refused(errors.REJECTED_INPUT, APP_NAME, host):
            weedr._write_exposure(settings, registry.load(APP_NAME), track, "public")
        self.assertEqual(paths.registry(APP_NAME).read_text(), before)
        self.assertFalse(firewall.SERVICES_CONF.exists())


if __name__ == "__main__":
    unittest.main()
