import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import config as config_mod
from guarden import (
    edgeconf,
    errors,
    firewall,
    manifest,
    modules,
    overrides,
    paths,
    previews,
    publications,
    registry,
    roots,
    service,
)
from guarden.registry import RuleEntry


def route(label, destinations, **extra):
    row = {"label": label, "host": label, "target": "10.0.2.2:20006", "destinations": destinations}
    row.update(extra)
    return row


def loaded(name, uid, publication, requested=(), allowed=()):
    rec = SimpleNamespace(
        service=name, uid=uid, publication=publication, instances={}, route_destinations={},
        control_surface=False, installed_by=None, edges={}, firewall_requested=list(requested),
        route_hosts={}, app="")
    over = SimpleNamespace(open=[], firewall=list(allowed))
    return SimpleNamespace(record=rec, manifest=None, overrides=over, manifest_fault=False)


class EdgeRenderTest(unittest.TestCase):
    def render(self, rows, **kwargs):
        kwargs.setdefault("provider", None)
        kwargs.setdefault("tunnel_entrypoints", ["warpsecure"])
        return roots.render_service("app", rows, ["websecure"], **kwargs)

    def test_edge_and_tunnel_roles(self):
        with self.subTest(protects="tunnel-only: no public/ACME"):
            body = self.render([route("api", ["tunnel"])])
            self.assertIn("warpsecure", body)
            self.assertNotIn("websecure", body)
            self.assertNotIn("certResolver: le", body)
        with self.subTest(protects="edge: public entrypoint with ACME"):
            body = self.render([route("web", ["edge"])])
            self.assertIn("- websecure", body)
            self.assertIn("certResolver: le", body)
        with self.subTest(protects="both destinations: two rows"):
            body = self.render([route("web", ["tunnel", "edge"])])
            self.assertEqual(body.count("entryPoints:"), 2)
            self.assertIn("app-web-private", body)
        with self.subTest(protects="auth only on public row"):
            with mock.patch.object(roots.render, "render_template", return_value="x") as tmpl:
                roots.render_service("app", [route("web", ["tunnel", "edge"], auth=True)],
                                     ["websecure"], provider="authelia", basicauthed=True,
                                     tunnel_entrypoints=["warpsecure"])
            rows = {row["router"]: row for row in tmpl.call_args.kwargs["rows"]}
            self.assertTrue(rows["app-web"]["middleware"])
            self.assertEqual(rows["app-web"]["cert_resolver"], "le")
            self.assertFalse(rows["app-web-private"]["middleware"])
            self.assertFalse(rows["app-web-private"]["basicauth"])
            self.assertEqual(rows["app-web-private"]["cert_resolver"], "")
        with self.subTest(protects="tunnel route without tunnel entrypoint refused"):
            with self.assertRaises(errors.GuardenError):
                roots.render_service("app", [route("api", ["tunnel"])], ["websecure"],
                                     provider=None, tunnel_entrypoints=[])
        with self.subTest(protects="auth provider's own route gets no auth middleware"):
            with mock.patch.object(roots.render, "render_template", return_value="x") as tmpl:
                own = route("auth", ["edge"], auth=True)
                prov = "authelia-production"
                roots.render_service(prov, [own], ["websecure"], provider=prov,
                                     tunnel_entrypoints=["warpsecure"])
            self.assertFalse(tmpl.call_args.kwargs["rows"][0]["middleware"])

    def test_tunnel_only_labels(self):
        def labels(requested, routes):
            over = overrides.Overrides(expose_tunnel_only=list(requested))
            err = io.StringIO()
            with mock.patch.object(roots.overrides_mod, "load", return_value=over), \
                 mock.patch.object(sys, "stderr", err):
                out = roots._tunnel_only_labels("app", routes, ["warpsecure"])
            return out, err.getvalue()

        rows = [
            ("a good label beside a bad one", ["api", "nope"], [route("api", ["tunnel"])],
             {"api"}, "not a route"),
            ("all labels bad: nothing effective", ["nope"], [route("api", ["tunnel"])],
             set(), "not a route"),
            ("includes edge", ["api"], [route("api", ["tunnel", "edge"])], set(), "includes edge"),
            ("not tunnel route", ["api"], [route("api", ["loopback"])], set(), "tunnel route"),
        ]
        for protects_, requested, routes_, wanted, word in rows:
            with self.subTest(protects=protects_):
                out, err = labels(requested, routes_)
                self.assertEqual(out, wanted)
                self.assertIn(word, err)

    def test_two_branches_never_share_one_preview_path(self):
        first, second = "feat/a-b", "feat-a/b"
        pair = [route("api", ["tunnel"], ref=first), route("api", ["tunnel"], ref=second)]
        there = SimpleNamespace(instances={"other": registry.Instance(
            ref=first, escaped_ref="other", created="")})
        asked = SimpleNamespace(name="shop-preview", ref=second, defaulted=False)
        for refuses in (lambda: self.render(pair),
                        lambda: previews.admit(asked, there, "2026-01-01T00:00:00Z")):
            with self.assertRaises(errors.GuardenError) as caught:
                refuses()
            self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
            for word in (first, second, "/feat-a-b"):
                self.assertIn(word, caught.exception.message)

    def test_instance_and_forward_auth(self):
        with self.subTest(protects="instance strips ref slug prefix"):
            body = self.render([route("api", ["tunnel"], ref="feat/x")])
            self.assertIn("stripPrefix", body)
            self.assertIn('"/feat-x"', body)
            self.assertNotIn("websecure", body)
        with self.subTest(protects="forward-auth exact endpoint, trusted proxy, no X-Guarden"):
            with mock.patch.object(roots, "provider_publication", return_value=20000):
                body = roots.forward_auth("authelia-production")
            addr = 'address: "http://authelia-production:20000/api/authz/forward-auth"'
            self.assertIn(addr, body)
            self.assertIn("trustForwardHeader: true", body)
            for header in ("Remote-User", "Remote-Groups", "Remote-Email", "Remote-Name"):
                self.assertIn(f"- {header}", body)
            self.assertNotIn("X-Guarden-", body)
        refs = [("feat`x", "backtick"), ("feat\\x", "backslash"), ('feat"x', "double quote"),
                ("feat\nx", "control character")]
        for ref, kind in refs:
            with self.subTest(protects="matcher char in ref refused", ref=ref):
                with self.assertRaises(errors.GuardenError) as caught:
                    self.render([route("api", ["tunnel"], ref=ref)])
                self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
                self.assertIn(kind, str(caught.exception))

    def tunnel_config(self, **extra):
        base = {"tunnel_domain": "tunnel.example.net", "alias": "10.0.2.2",
                "modules": ("cloudflared",), "tunnel_id": "tunnel-id",
                "edge": SimpleNamespace(dashboard="off", origin_allowlist="off")}
        base.update(extra)
        return SimpleNamespace(**base)

    def test_tunnel_ingress_and_token_modes(self):
        http = {"label": "web", "host": "web.tunnel.example.net", "destination": "tunnel",
                "protocol": "http", "target": "app:web"}
        tcp = {"label": "socks", "host": "socks.example.net", "destination": "tunnel",
               "protocol": "tcp", "tcp_entrypoint": "tcp0", "target": "app:socks"}
        with self.subTest(protects="HTTP tunnel dials warpsecure TLS"):
            body = roots.render_tunnel([http], self.tunnel_config(), tunnel_id="tunnel-id")
            self.assertIn('service: "https://10.0.2.2:443"', body)
            self.assertIn("noTLSVerify: true", body)
            self.assertIn("tunnel: tunnel-id", body.splitlines())
        with self.subTest(protects="TCP tunnel plaintext to slot"):
            body = roots.render_tunnel([tcp], self.tunnel_config(), tunnel_id="tunnel-id",
                                       tcp_publications={"tcp0": 20010})
            self.assertIn('service: "tcp://10.0.2.2:20010"', body)
            self.assertNotIn("originRequest", body)
        with self.subTest(protects="tunnel_auth file is the default"):
            self.assertEqual(config_mod._tunnel_auth({}, "", "guarden.toml"), "file")
        with self.subTest(protects="token mode refuses tunnel id; unknown refused"):
            with self.assertRaises(errors.GuardenError):
                config_mod._tunnel_auth({"tunnel_auth": "token"}, "tid", "guarden.toml")
            with self.assertRaises(errors.GuardenError):
                config_mod._tunnel_auth({"tunnel_auth": "other"}, "", "guarden.toml")

    def test_hosts_file(self):
        def row(label, host, protocol="http"):
            return {"label": label, "host": host, "destination": "tunnel",
                    "protocol": protocol, "target": f"app:{label}"}

        rows = [row("web", "Web.Tunnel.Example.NET"), row("api", "api.tunnel.example.net"),
                row("api2", "api.tunnel.example.net"), row("socks", "socks.example.net", "tcp")]
        with self.subTest(protects="hosts: dashboard+HTTP, deduped, no localhost"):
            body = roots.render_hosts(rows, self.tunnel_config(), dashboard_host="dash.example.net")
            lines = [line for line in body.splitlines() if line.startswith("10.0.2.2 ")]
            self.assertEqual(lines, ["10.0.2.2 dash.example.net",
                                     "10.0.2.2 web.tunnel.example.net",
                                     "10.0.2.2 api.tunnel.example.net"])
            self.assertNotIn("127.0.0.1", body)

    def test_tcp_routes(self):
        def manifest_of(text):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "service.yml"
                path.write_text(text)
                return manifest.read(path)

        def route_manifest(body):
            return manifest_of(f"units: compose.yaml\nroutes:\n{body}")

        with self.subTest(protects="tcp parses/dumps, http default"):
            text = "  - container: socks\n    port: 1080\n    host: socks\n    protocol: tcp\n"
            self.assertEqual(route_manifest(text).routes[0].protocol, "tcp")
            plain = "  - container: web\n    port: 3000\n    host: web\n"
            self.assertEqual(route_manifest(plain).routes[0].protocol, "http")
        bodies = [
            ("tcp with auth refused", "  - container: socks\n    port: 1080\n"
             "    host: socks\n    protocol: tcp\n    auth: true\n"),
            ("http+tcp one container", "  - container: web\n    port: 3000\n    host: web\n"
             "  - container: web\n    port: 3000\n    host: socks\n    protocol: tcp\n"),
            ("two ports one container", "  - container: web\n    port: 3000\n    host: web\n"
             "  - container: web\n    port: 3001\n    host: web2\n"),
        ]
        for protects, body in bodies:
            with self.subTest(protects=protects):
                with self.assertRaises(errors.GuardenError):
                    route_manifest(body)
        tcp = route("socks", ["edge"], protocol="tcp")
        with self.subTest(protects="claimed tcp: TCP router, no auth"):
            body = roots.render_service("app", [tcp], ["websecure"], provider=None,
                                         basicauthed=True, tcp_slots={"socks": "tcp0"})
            self.assertIn("tcp:", body)
            self.assertIn("tcp0", body)
            self.assertNotIn("basicAuth", body)
        with self.subTest(protects="preview tcp route renders no slot router"):
            preview = route("socks", ["edge"], protocol="tcp", ref="feature/x")
            body = roots.render_service("app", [preview], ["websecure"], provider=None,
                                         tcp_slots={"socks": "tcp0"})
            self.assertEqual(body, "")

    def test_tunnel_domain(self):
        cfg = SimpleNamespace(tunnel_domain="tunnel.example", edge=SimpleNamespace(dashboard="off"))
        rows = [
            ("exact domain matches", "tunnel.example", True),
            ("evil- prefix is not below", "evil-tunnel.example", False),
        ]
        for protects, host, wanted in rows:
            with self.subTest(protects=protects):
                self.assertEqual(publications.host_under_tunnel_domain(cfg, host), wanted)
        track = SimpleNamespace(name="production", host_prefix="")
        entry = manifest.Route(container="c0", port=3000, auth=False, protocol="http",
                                 host="app.tunnel.example")
        doc = manifest.Manifest(source=Path("s.yml"), project="app", units=None, routes=[entry])
        host = "app.tunnel.example"
        with mock.patch.object(service, "_others", return_value=[]):
            with self.subTest(protects="edge under tunnel domain refused"):
                with self.assertRaises(errors.GuardenError) as caught:
                    service.check_hosts("app-production", doc, track, cfg, {host: "edge"})
                self.assertIn(host, str(caught.exception))
            with self.subTest(protects="tunnel under tunnel domain allowed"):
                got = service.check_hosts("app-production", doc, track, cfg, {host: "tunnel"})
                self.assertEqual(got, {host: host})
            with self.subTest(protects="dashboard tunnel host cannot be claimed"):
                dash_cfg = SimpleNamespace(tunnel_domain="tunnel.example.net",
                                           edge=SimpleNamespace(dashboard="tunnel"))
                dash = publications.dashboard_host(dash_cfg)
                e2 = manifest.Route(container="c0", port=3000, auth=False, host=dash)
                doc2 = manifest.Manifest(Path("s.yml"), "app", None, routes=[e2])
                with self.assertRaises(errors.GuardenError) as caught:
                    service.check_hosts("app-production", doc2, track, dash_cfg, {dash: "tunnel"})
                self.assertIn(dash, str(caught.exception))

    def test_a_rename_never_makes_a_private_route_public(self):
        def deploy(routes, held, over, expose, protocol="http"):
            record = None if held is None else SimpleNamespace(
                route_hosts=dict.fromkeys(held, "h"), route_destinations=held, exposure=None)
            doc = manifest.Manifest(Path("s.yml"), "app", None, routes=[
                manifest.Route(container="c0", port=3000, auth=False, host=host, protocol=protocol)
                for host in routes])
            with mock.patch.object(overrides, "load", return_value=overrides.Overrides(**over)):
                return service._destinations(
                    record, SimpleNamespace(expose=expose), doc,
                    SimpleNamespace(modules=["cloudflared"]), "app-staging")

        tunnel, only = {"expose_tunnel": ["old"]}, {"expose_tunnel_only": ["old"]}
        for protects, *case in [
            ("stale [expose] tunnel", ["new"], {"old": "tunnel"}, tunnel, "edge"),
            ("stale [expose] tunnel_only", ["new"], {"old": "edge"}, only, "edge"),
            ("a first deploy", ["new"], None, tunnel, "edge"),
            ("private by the record alone", ["new"], {"old": "tunnel"}, {}, "edge"),
            ("loopback by the record alone", ["new"], {"old": "loopback"}, {}, "edge"),
            ("beside a route that stays", ["web", "new"], {"web": "edge", "old": "tunnel"},
             tunnel, "edge"),
        ]:
            with self.subTest(refused=protects):
                with self.assertRaises(errors.GuardenError) as caught:
                    deploy(*case)
                self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
                for named in ("'old'", "'new'", str(paths.overrides("app-staging"))):
                    self.assertIn(named, str(caught.exception))
        for protects, wanted, *case in [
            ("the new name is in the file", {"new": "tunnel"},
             ["new"], {"old": "tunnel"}, {"expose_tunnel": ["new"]}, "edge"),
            ("the new route is private anyway", {"new": "tunnel"},
             ["new"], {"old": "tunnel"}, tunnel, "tunnel"),
            ("a public route renamed", {"new": "edge"}, ["new"], {"old": "edge"}, {}, "edge"),
            ("a stale name and no new route", {"web": "edge"},
             ["web"], {"web": "edge"}, tunnel, "edge"),
            ("a new route beside the private one", {"old": "tunnel", "new": "edge"},
             ["old", "new"], {"old": "tunnel"}, tunnel, "edge"),
            ("a TCP route waits for its slot", {"new": "edge"},
             ["new"], {"old": "tunnel"}, tunnel, "edge", "tcp"),
        ]:
            with self.subTest(deploys=protects):
                self.assertEqual(deploy(*case), wanted)

    def test_a_route_host_another_service_holds_is_refused_and_nothing_changes(self):
        cfg = SimpleNamespace(tunnel_domain="", edge=SimpleNamespace(dashboard="off"))
        track = SimpleNamespace(name="staging", host_prefix="staging.")
        others = [SimpleNamespace(service="blog-staging", route_hosts={"blog": "staging.blog"})]

        def ask(record, host):
            route = manifest.Route(container="c0", port=3000, auth=False, host=host)
            doc = manifest.Manifest(Path("s.yml"), "app", None, routes=[route])
            return service.check_hosts(record.service, doc, track, cfg, {host: "edge"})

        def claim(record, host):
            service.claim_route_hosts(record, track, {host: "edge"}, config=cfg)

        record = SimpleNamespace(service="app-staging", route_hosts={"old": "staging.old"},
                                 route_destinations={"old": "edge"})
        with mock.patch.object(service, "_others", return_value=others):
            for attempt in (ask, claim):
                with self.assertRaisesRegex(errors.GuardenError, "blog-staging already holds it"):
                    attempt(record, "blog")
                self.assertEqual(record.route_hosts, {"old": "staging.old"})
            checked = ask(record, "new")
            claim(record, "new")
        self.assertEqual(checked, {"new": "staging.new"})
        self.assertEqual(record.route_hosts, {"old": "staging.old", **checked})

    def render_firewall(self, services):
        c = SimpleNamespace(interface="e0", modules=(),
                            edge=SimpleNamespace(origin_allowlist="off"))
        with mock.patch("guarden.modules.module_ingress", return_value=[]), \
             mock.patch.object(firewall, "_service_accept_map", return_value={}):
            return firewall.render(c, [], services, [])[0]

    def test_firewall_order_and_dedupe(self):
        entry = RuleEntry(name="peer", chain="guarden-svc", rule="-p udp --dport 51820 -j ACCEPT")
        body = self.render_firewall([loaded("app-staging", 1001, {"web": 20001},
                                             requested=[entry], allowed=["peer"])])
        deny = "daddr 127.0.0.0/8 jump DROP;"
        with self.subTest(protects="grant above deny, deny last"):
            self.assertLess(body.index("proto udp dport 51820 jump ACCEPT"), body.index(deny))
            self.assertEqual(body.rstrip().splitlines()[-2:], ["    " + deny, "}"])
        with self.subTest(protects="every user reaches the stub resolver, above deny"):
            resolver = [line for line in body.splitlines() if "127.0.0.53" in line]
            self.assertEqual(resolver, [
                "    daddr 127.0.0.53 proto udp dport 53 jump ACCEPT;",
                "    daddr 127.0.0.53 proto tcp dport 53 jump ACCEPT;",
                "    saddr 127.0.0.53 proto udp sport 53 jump ACCEPT;",
                "    saddr 127.0.0.53 proto tcp sport 53 jump ACCEPT;",
            ])
            self.assertLess(body.index(resolver[-1]), body.index(deny))
        with self.subTest(protects="no masquerade, no alias destination"):
            self.assertNotIn("MASQUERADE", body)
            self.assertNotIn("daddr 10.0.2.2", body)
        with self.subTest(protects="ungranted rule renders nothing"):
            pending = [loaded("app-staging", 1001, {"web": 20001}, requested=[entry])]
            self.assertNotIn("51820", self.render_firewall(pending))
        with self.subTest(protects="dedupe by content, count by name"):
            other = RuleEntry(name="peer2", chain="guarden-svc", rule=entry.rule)
            services = [loaded("a-staging", 1001, {}, requested=[entry], allowed=["peer"]),
                        loaded("b-staging", 1002, {}, requested=[other], allowed=["peer2"])]
            lines = firewall.granted_rule_lines(services)
            ferm = [line for line in lines if line.startswith("    proto") and "51820" in line]
            self.assertEqual(len(ferm), 1)
            self.assertTrue(any("a-staging peer" in x and "b-staging peer2" in x for x in lines))
        with self.subTest(protects="allowlist jump precedes generic accept"):
            cfg = SimpleNamespace(interface="eth0", modules=())
            cfg.edge = SimpleNamespace(origin_allowlist="cloudflare")
            with mock.patch.object(firewall, "_cloudflare_ranges", return_value=["10.0.0.0/8"]), \
                 mock.patch("guarden.modules.module_ingress", return_value=[(443, "tcp", 20007)]), \
                 mock.patch.object(firewall, "_service_accept_map", return_value={}):
                allowed_body, _ = firewall.render(cfg, [], [], [])
            self.assertLess(allowed_body.index("jump guarden-edge-in"),
                            allowed_body.index("dport 20007 jump ACCEPT"))
            self.assertIn("ctorigdstport 443 saddr 10.0.0.0/8", allowed_body)
            self.assertIn("proto udp mod conntrack ctorigdstport 443 jump DROP", allowed_body)
        with self.subTest(protects="tcp claims: tunnel none, edge exact forward"):
            def claim(destination):
                return SimpleNamespace(service="app-staging", label="socks", entrypoint="tcp0",
                                       port=1080, destination=destination,
                                       edge_service="traefik-production")

            self.assertEqual(firewall.collect([], [claim("tunnel")]), [])
            with mock.patch.object(firewall.tcpslots, "edge_publication", return_value=20010):
                grants = firewall.collect([], [claim("edge")])
            self.assertEqual([(g.port, g.publication) for g in grants], [(1080, 20010)])
        with self.subTest(protects="broken module ingress raises exit 1"):
            cfg = SimpleNamespace(interface="e0", modules=(),
                                  edge=SimpleNamespace(origin_allowlist="off"))
            broken = errors.GuardenError("boom", errors.HOST_NOT_AS_ASSUMED)
            with mock.patch("guarden.modules.module_ingress", side_effect=broken), \
                 mock.patch.object(firewall, "_service_accept_map", return_value={}):
                with self.assertRaises(errors.GuardenError) as caught:
                    firewall.render(cfg, [], [], [])
            self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)

    def test_edge_posture_ranges_entrypoints(self):
        with self.subTest(protects="edge defaults off/off"):
            edge = config_mod._edge({}, "guarden.toml")
            self.assertEqual((edge.dashboard, edge.origin_allowlist), ("off", "off"))
            self.assertEqual(config_mod.ALLOWLIST_VALUES, {"off", "cloudflare"})
            self.assertEqual(config_mod.TUNNEL_AUTH_VALUES, {"file", "token"})
        tables = [("unknown dashboard", {"dashboard": "websecure"}),
                  ("unknown allowlist", {"origin_allowlist": "everyone"})]
        for protects, table in tables:
            with self.subTest(protects=protects):
                with self.assertRaises(errors.GuardenError):
                    config_mod._edge(table, "guarden.toml")

        def ranges(text):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "cloudflare-ips.conf"
                path.write_text(text)
                with mock.patch.object(firewall.paths, "CLOUDFLARE_IPS", path):
                    return firewall._cloudflare_ranges()

        with self.subTest(protects="ranges IPv4 only, fails closed"):
            self.assertEqual(ranges("\n173.245.48.0/20\n2606:4700::/32\n"), ["173.245.48.0/20"])
            with self.assertRaises(errors.GuardenError):
                ranges("2606:4700::/32\n")
        svc = modules.Service("traefik-production", (), True, "", "warpsecure")
        module = modules.Module(name="gate-traefik", directory=Path("/x"), requires=(),
                                services=(svc,), switches=())
        found = {"websecure": edgeconf.Entrypoint(name="websecure", port=443, tls=True),
                 "warpsecure": edgeconf.Entrypoint(name="warpsecure", port=8443, tls=True),
                 "tcp0": edgeconf.Entrypoint(name="tcp0", port=1080, tls=True)}

        def check(changes, endpoint="warpsecure", plain=None):
            merged = dict(found)
            merged.update(changes)
            modules._check_tunnel_entrypoint(module, "traefik-production", "tunnel_tls_entrypoint",
                                             endpoint, merged,
                                             set(plain) if plain is not None
                                             else {"web", "websecure"}, {"tcp0"})

        entry = edgeconf.Entrypoint

        def wp(**kw):
            return entry(name="warpsecure", **kw)
        rows = [
            ("non-TLS refused", {"warpsecure": wp(port=8443, tls=False)}),
            ("redirect refused", {"warpsecure": wp(port=8443, tls=True, redirect=True)}),
            ("api entrypoint refused", {"warpsecure": wp(port=8443, tls=True, api=True)}),
            ("port zero refused", {"warpsecure": wp(port=0, tls=True)}),
            ("duplicate port refused", {"warpsecure": wp(port=443, tls=True)}),
        ]
        for protects, changes in rows:
            with self.subTest(protects=protects):
                with self.assertRaises(errors.GuardenError):
                    check(changes)
        with self.subTest(protects="websecure cannot be the tunnel endpoint"):
            with self.assertRaises(errors.GuardenError) as caught:
                check({}, "websecure", plain={"web"})
            self.assertIn("public entrypoint", str(caught.exception))
        with self.subTest(protects="tcp slot cannot be the tunnel endpoint"):
            with self.assertRaises(errors.GuardenError) as caught:
                check({}, "tcp0")
            self.assertIn("tcp_ingress", str(caught.exception))

    def test_control_surface_and_expose_document(self):
        def registry_record(**changes):
            values = {"service": "example", "workload": "example", "project": "",
                      "environment": "staging", "uid": 1000, "created": "2026-11-26T00:00:00Z"}
            values.update(changes)
            return registry.Registry(**values)

        rows = [
            ("flagged is control surface", registry_record(control_surface=True), True),
            ("plain app is not", registry_record(installed_by=None, control_surface=False), False),
            ("legacy module fails closed", registry_record(installed_by="no-such-module"), True),
        ]
        for protects, rec, wanted in rows:
            with self.subTest(protects=protects):
                self.assertEqual(registry.is_control_surface(rec), wanted)
        with self.subTest(protects="readable module, non-API service is not control surface"):
            svc = modules.Service("homepage-production", (), False)
            mod = modules.Module(name="homepage", directory=Path("/x"), requires=(),
                                 services=(svc,), switches=())
            rec = registry_record(service="homepage-production", installed_by="homepage",
                                  control_surface=False)
            with mock.patch("guarden.modules.read", return_value=mod):
                self.assertFalse(registry.is_control_surface(rec))
        with self.subTest(protects="flag strict bool, round-trips"):
            with self.assertRaises(errors.GuardenError):
                doc = {"service": "example", "uid": 1000, "control_surface": "yes"}
                registry.Registry.from_document(doc)
            got = registry_record(control_surface=True).to_document()
            self.assertIs(got.get("control_surface"), True)
        with self.subTest(protects="tunnel_only alone emits expose table"):
            doc = overrides.Overrides(expose_tunnel_only=["b"]).to_document()
            self.assertEqual(doc["expose"], {"tunnel_only": ["b"]})
            self.assertNotIn("expose", overrides.Overrides().to_document())


