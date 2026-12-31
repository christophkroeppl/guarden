import hashlib
import io
import os
import stat
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import (
    basicauth,
    credentials,
    edges,
    errors,
    furrow,
    gate,
    hose,
    hostpackages,
    hosttool,
    paths,
    projects,
    publications,
    registry,
    runner,
    secretschema,
    service,
    servicetree,
    sourcetree,
    ssh,
    sudoers,
    tool,
    units,
    users,
    volumes,
    weedr,
)
from guarden import config as config_mod
from guarden import manifest as manifest_mod


def refused_with(case, fn, code, *words):
    with case.assertRaises(errors.GuardenError) as caught:
        fn()
    case.assertEqual(caught.exception.code, code)
    case.assertNotIn("\n", caught.exception.message)
    for word in words:
        case.assertIn(word, caught.exception.message)
    return caught.exception


class SecurityPolicyTest(unittest.TestCase):
    def test_sudoers_text(self):
        text = sudoers.rule_text()
        lines = [line.strip() for line in text.splitlines()
                 if line.strip() and not line.strip().startswith("#")]
        poke = [line for line in lines if line.startswith(f"{sudoers.GRANTEE} ")]
        with self.subTest(protects="poke verbs whole, with arguments"):
            pairs = {("furrow", "deploy"), ("furrow", "preview drop"), ("furrow", "queue list"),
                     ("furrow", "status"), ("weedr", "project list")}
            self.assertEqual(set(sudoers.VERBS), pairs)
            for program, verb in pairs:
                self.assertIn(f"{sudoers.BIN / program} {verb} *", text)
            self.assertTrue(poke)
            for line in poke:
                self.assertIn(f"ALL=({sudoers.RUN_AS})", line)
                self.assertNotIn("ALL=(ALL)", line)
                self.assertNotIn("ALL=(root)", line)
        with self.subTest(protects="push cannot grant port/firewall"):
            for verb in ("port open", "firewall open"):
                self.assertNotIn(f"weedr {verb}", text)
        with self.subTest(protects="allowlist excludes purge/rollback/grants"):
            may = {"weedr firewall list", "weedr firewall show", "weedr firewall sync",
                   "weedr module list", "weedr port list", "weedr secret list",
                   "weedr service build", "weedr service create",
                   "weedr service gate", "weedr service ingest", "weedr service list",
                   "weedr service remove", "weedr service restart", "weedr service snapshot",
                   "weedr service start", "weedr service status", "weedr service stop",
                   "weedr tcp list"}
            self.assertEqual(sudoers.GUARDEN_MAY, may)
            self.assertEqual(sudoers.RUN_AS, "guarden")
        with self.subTest(protects="second hop: hose only, one absolute mutator line"):
            self.assertEqual({line.split()[0] for line in poke}, {"hose"})
            mutator = [line for line in lines if line.startswith("guarden ")]
            self.assertEqual(mutator, [f"guarden ALL=(root) NOPASSWD: {sudoers.BIN / 'weedr'}"])
            for line in lines:
                self.assertTrue(line.split("NOPASSWD: ", 1)[1].startswith("/"), line)
        with self.subTest(protects="guarden caller: ingest yes, purge no; admin purge yes"):
            pw = SimpleNamespace(pw_uid=997)
            rows = [("997", "weedr service ingest", True), ("997", "weedr service purge", False),
                    ("998", "weedr service purge", True)]
            for sudo_uid, verb, allowed in rows:
                with self.subTest(verb=verb, sudo_uid=sudo_uid):
                    with mock.patch.dict(os.environ, {"SUDO_UID": sudo_uid}, clear=True), \
                         mock.patch.object(os, "geteuid", return_value=0), \
                         mock.patch("pwd.getpwnam", return_value=pw):
                        if allowed:
                            weedr._guarden_may(verb)
                        else:
                            with self.assertRaises(errors.GuardenError):
                                weedr._guarden_may(verb)
        with self.subTest(protects="non-root: guarden allowlist only, others refused"):
            pw = SimpleNamespace(pw_uid=997)
            rows = [(997, "weedr service ingest", True), (997, "weedr service purge", False),
                    (998, "weedr service ingest", False), (0, "weedr service purge", True),
                    (0, "weedr service ingest", True)]
            for euid, verb, allowed in rows:
                env = {"SUDO_UID": "998"} if euid == 0 else {}
                with self.subTest(euid=euid, verb=verb):
                    with mock.patch.dict(os.environ, env, clear=True), \
                         mock.patch.object(os, "geteuid", return_value=euid), \
                         mock.patch("pwd.getpwnam", return_value=pw):
                        if allowed:
                            weedr._guarden_may(verb)
                        else:
                            with self.assertRaises(errors.GuardenError):
                                weedr._guarden_may(verb)

    def test_project_ownership(self):
        reg = ["foo", "foo-bar"]
        rows = [
            ("owner redeploys", ("foo-staging", "foo", "foo", "foo"), None, True),
            ("first claim adopted", ("foo-staging", "", "foo", "foo"), None, True),
            ("poke over other's", ("foo-bar-staging", "foo-bar", "foo", "foo"), None, False),
            ("victim bypass", ("foo-bar-staging", "foo-bar", "foo", "foo-bar"), None, False),
            ("shorter claim", ("foo-bar-staging", "", "foo", "foo"), reg, False),
            ("owner claims own", ("foo-bar-staging", "", "foo-bar", "foo-bar"), reg, True),
            ("unrelated shorter app ok", ("foo-baz-staging", "", "foo", "foo"), reg, True),
            ("foobar is not foo's", ("foobar-staging", "", "other", "other"), reg, True),
            ("manifest names another project", ("foo-staging", "", "foo", "bar"), ["foo"], False),
            ("and nobody owns the name", ("store-staging", "", "foo", "bar"), [], False),
            ("manifest renames its project", ("foo-staging", "foo", "foo", "bar"), None, False),
        ]
        for protects, args, registered, allowed in rows:
            with self.subTest(protects=protects):
                with mock.patch.object(service.projects, "load", return_value=[]):
                    if allowed:
                        service.refuse_foreign_project(*args, registered=registered)
                    else:
                        with self.assertRaises(errors.GuardenError):
                            service.refuse_foreign_project(*args, registered=registered)

    def test_an_unreadable_project_list_still_keeps_a_poke_in_its_project(self):
        broken = errors.GuardenError("projects.toml is not valid", errors.HOST_NOT_AS_ASSUMED)
        with mock.patch.object(service.projects, "load", side_effect=broken):
            service.refuse_foreign_project("foo-staging", "", "foo", "foo")
            for held, named in (("", "bar"), ("other", "foo")):
                with self.subTest(held=held, named=named):
                    refused_with(
                        self, lambda h=held, n=named: service.refuse_foreign_project(
                            "foo-staging", h, "foo", n), errors.REJECTED_INPUT)
        self.assertEqual(
            projects.owning_project("foo-bar-baz-staging", ["foo", "foo-bar"]), "foo-bar")
        self.assertEqual(projects.owning_project("foo-barista-staging", ["foo", "foo-bar"]), "foo")

    def test_a_deploy_the_check_refuses_stops_nothing(self):
        ran = []

        def call(argv, **_options):
            ran.append(argv)
            return tool.Result((), errors.REJECTED_INPUT, "", "error: belongs elsewhere\n")

        record = furrow.registry.Registry(
            service="foo-staging", workload="foo", project="foo", environment="staging",
            uid=990, created="")
        for record.unseeded in (False, True):
            ran.clear()
            with self.subTest(unseeded=record.unseeded), \
                 mock.patch.object(furrow.registry, "load", return_value=record), \
                 mock.patch.object(furrow.os, "geteuid", return_value=1000), \
                 mock.patch.object(furrow.tool, "call", call):
                refused_with(
                    self, lambda: furrow._sequence(
                        {"project": "foo", "sha": "9f2c1ab"},
                        SimpleNamespace(name="foo-staging", escaped_ref=None), "foo-staging"),
                    errors.REJECTED_INPUT, "belongs elsewhere")
                self.assertEqual(len(ran), 1)
                self.assertIn("ingest", ran[0])
                self.assertEqual("--check" in ran[0], not record.unseeded)

    def test_poke_pair_binding_and_callers(self):
        pairs = [("../tmp/evil@9f2c1ab", "is not a name"), ("/tmp/evil@9f2c1ab", "is not a name"),
                 ("myapp@..", "is not that")]
        for pair, fragment in pairs:
            with self.subTest(protects="mutator refuses path-as-project", pair=pair):
                with self.assertRaises(errors.GuardenError) as caught:
                    service.parse_from(["poke", pair], "ingest")
                self.assertIn(fragment, str(caught.exception))
            with self.subTest(protects="furrow refuses path-as-project", pair=pair):
                with self.assertRaises(errors.GuardenError):
                    furrow._poke(["poke", pair], None, True, "svc")
        src = service.parse_from(["poke", "myapp@9f2c1ab"], "ingest")
        self.assertEqual(src.project, "myapp")
        self.assertEqual(furrow._poke(["poke", "myapp@9f2c1ab"], None, True, "svc"),
                         ("myapp", "9f2c1ab"))
        with self.subTest(protects="staging containment belt"):
            bad = service.Source(kind="poke", project="../../etc", sha="9f2c1ab")
            with self.assertRaises(errors.GuardenError) as caught:
                bad.directory()
            self.assertIn("outside the staging area", str(caught.exception))
            good = service.Source(kind="poke", project="myapp", sha="9f2c1ab")
            self.assertTrue(str(good.directory()).endswith("myapp/9f2c1ab"))
        guarden_pw = SimpleNamespace(pw_uid=997)
        rows = [
            ("plain root is root's own", {}, 0, None, True),
            ("non-root is not root's own", {}, 994, None, False),
            ("sudo as guarden narrowed", {"SUDO_UID": "997"}, 0, guarden_pw, False),
            ("sudo as admin is root's own", {"SUDO_UID": "998"}, 0, guarden_pw, True),
        ]
        for protects, env, euid, pw, is_root in rows:
            with self.subTest(protects=protects):
                patches = [mock.patch.dict(os.environ, env, clear=True),
                           mock.patch.object(os, "geteuid", return_value=euid)]
                if pw is not None:
                    patches.append(mock.patch("pwd.getpwnam", return_value=pw))
                for patch in patches:
                    patch.start()
                    self.addCleanup(patch.stop)
                self.assertEqual(furrow._is_root_call(), is_root)
        with self.subTest(protects="narrowed caller held to key project"):
            with mock.patch.dict(os.environ, {"SUDO_UID": "997"}, clear=True), \
                 mock.patch.object(os, "geteuid", return_value=0), \
                 mock.patch("pwd.getpwnam", return_value=guarden_pw), \
                 mock.patch.object(furrow.projects, "key_projects",
                                   return_value={"myapp": "ssh-ed25519 A"}):
                furrow._require_granted_project("myapp")
                with self.assertRaises(errors.GuardenError) as caught:
                    furrow._require_granted_project("otherproject")
                self.assertIn("myapp", str(caught.exception))

    def test_hose_client_words(self):
        rows = [
            ("forced verb not overridden", ["check", "develop"], "poke x y", ["check", "develop"]),
            ("client parsed", [], "poke dev sha", ["poke", "dev", "sha"]),
            ("proj kept out", ["--project", "mine"], "--project x poke y", ["--project", "mine"]),
        ]
        for protects, forced, client, wanted in rows:
            with self.subTest(protects=protects):
                self.assertEqual(hose._client_words(forced, client), wanted)
        with self.subTest(protects="unbalanced client quotes refused"):
            with self.assertRaises(errors.GuardenError):
                hose._client_words([], "poke 'unterminated")
        with self.subTest(protects="staging link not followed; old mode is drift hose refuses"):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                staging = root / "staging"
                target = staging / "solo"
                target.mkdir(parents=True)
                os.chmod(target, 0o755)
                patches = [
                    mock.patch.object(paths, "STAGING", staging),
                    mock.patch.object(projects, "load", return_value={"solo": object()}),
                    mock.patch.object(projects.pwd, "getpwnam",
                                      return_value=SimpleNamespace(pw_uid=os.getuid())),
                    mock.patch.object(projects.grp, "getgrnam",
                                      return_value=SimpleNamespace(gr_gid=os.getgid())),
                ]
                for patch in patches:
                    patch.start()
                    self.addCleanup(patch.stop)
                self.assertFalse(projects.staging_converged())
                refused_with(self, lambda: hose._staging_ready(SimpleNamespace(name="solo")),
                             errors.HOST_NOT_AS_ASSUMED, "soil install --apply")
                projects.converge_staging()
                self.assertTrue(projects.staging_converged())
                outside = root / "outside"
                outside.mkdir()
                os.chmod(outside, 0o755)
                target.rmdir()
                target.symlink_to(outside, target_is_directory=True)
                self.assertFalse(projects.staging_converged())
                refused_with(self, lambda: projects.converge_staging(),
                             errors.HOST_NOT_AS_ASSUMED, "without following it")
                self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o755)

    def test_subid_ranges(self):
        def ranges_file(lines):
            held = tempfile.TemporaryDirectory()
            self.addCleanup(held.cleanup)
            path = Path(held.name) / "subuid"
            path.write_text("".join(f"{line}\n" for line in lines))
            return path

        for protects, own, other in (
            ("same range", "100000:65536", "100000:65536"),
            ("other inside own", "100000:65536", "100100:1000"),
            ("own inside other", "100000:1000", "90000:100000"),
            ("other ends inside own", "100000:65536", "90000:10001"),
            ("other starts at the last id", "100000:65536", "165535:10"),
        ):
            with self.subTest(protects=protects):
                path = ranges_file([f"app-staging:{own}", f"impostor:{other}"])
                refused_with(self,
                             lambda path=path: users._require_range("app-staging", 1001, path),
                             errors.HOST_NOT_AS_ASSUMED,
                             f"app-staging ({own}) and impostor ({other}) overlap")
        with self.subTest(protects="every line of a user counts"):
            path = ranges_file(["app-staging:100000:65536", "app-staging:300000:65536",
                                "impostor:100000:65536", "impostor:500000:65536"])
            refused_with(self, lambda: users._require_range("app-staging", 1001, path),
                         errors.HOST_NOT_AS_ASSUMED, "impostor (100000:65536) overlap")
        with self.subTest(protects="a line may name the user by uid"):
            path = ranges_file(["1001:100000:65536", "next:165536:65536"])
            self.assertEqual(users._require_range("app-staging", 1001, path), "100000:65536")
            path = ranges_file(["1001:100000:65536", "app-staging:165536:65536",
                                "impostor:100000:65536"])
            refused_with(self, lambda: users._require_range("app-staging", 1001, path),
                         errors.HOST_NOT_AS_ASSUMED, "impostor (100000:65536) overlap")
        with self.subTest(protects="adjacent and disjoint ranges accepted"):
            path = ranges_file(["app-staging:100000:65536", "next:165536:65536",
                                "far:300000:65536", "empty:150000:0"])
            self.assertEqual(users._require_range("app-staging", 1001, path), "100000:65536")
            self.assertEqual(users._require_range("next", 1002, path), "165536:65536")
        with self.subTest(protects="an empty line of the user is ignored"):
            path = ranges_file(["app-staging:300000:65536", "app-staging:100000:0",
                                "impostor:90000:200000"])
            self.assertEqual(users._require_range("app-staging", 1001, path), "300000:65536")
        with self.subTest(protects="only an empty line is no range"):
            path = ranges_file(["app-staging:100000:0"])
            refused_with(self, lambda: users._require_range("app-staging", 1001, path),
                         errors.HOST_NOT_AS_ASSUMED, "has no subid range")
        with self.subTest(protects="allocator skips a wide line covering the base"):
            path = ranges_file(["wide:90000:100000"])
            self.assertEqual(users.free_block(path), "231072-296607")
        with self.subTest(protects="allocator skips a block inside another range"):
            path = ranges_file(["owner:100000:65536"])
            self.assertEqual(users.free_block(path), "165536-231071")
        with self.subTest(protects="allocator takes the base when it is free"):
            path = ranges_file(["far:300000:65536"])
            self.assertEqual(users.free_block(path), "100000-165535")
        with self.subTest(protects="allocator needs the block free in both files"):
            users_file = ranges_file(["owner:100000:65536"])
            groups_file = ranges_file(["owner:165536:65536"])
            self.assertEqual(users.free_block(users_file, groups_file), "231072-296607")

    def test_pinned_artefact(self):
        def digest(data):
            return hashlib.sha256(data).hexdigest()

        def tar_bytes(kind, payload=b"prog-bytes"):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:xz") as stream:
                if kind == "regular":
                    info = tarfile.TarInfo("podlet")
                    info.size = len(payload)
                    stream.addfile(info, io.BytesIO(payload))
                elif kind == "absent":
                    info = tarfile.TarInfo("other")
                    info.size = len(payload)
                    stream.addfile(info, io.BytesIO(payload))
                else:
                    types = {"symlink": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE,
                             "directory": tarfile.DIRTYPE, "fifo": tarfile.FIFOTYPE}
                    info = tarfile.TarInfo("podlet")
                    info.type = types[kind]
                    if kind in ("symlink", "hardlink"):
                        info.linkname = "other"
                    stream.addfile(info)
            return buf.getvalue()

        def zip_symlink():
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as archive:
                info = zipfile.ZipInfo("podlet")
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(info, "/usr/bin/curl")
            return buf.getvalue()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prefix = root / "prefix"
            bindir = prefix / "usr" / "lib" / "guarden" / "bin"
            bindir.mkdir(parents=True)
            installed = bindir / "podlet"
            installed.write_bytes(b"old-program")
            os.chmod(installed, 0o755)
            record_dir = prefix / "etc" / "guarden"
            record_dir.mkdir(parents=True)
            machine = hostpackages._machine()

            def converge(archive_bytes, fmt="tar.xz", sha=None):
                artefact = root / f"artefact.{fmt}"
                artefact.write_bytes(archive_bytes)
                record = (
                    'version = "9.9.9"\n'
                    f"[artefacts.{machine}]\n"
                    f'format = "{fmt}"\n'
                    f'url = "file://{artefact}"\n'
                    f'sha256 = "{sha or digest(archive_bytes)}"\n'
                    f'binary_sha256 = "{digest(b"prog-bytes")}"\n')
                (record_dir / "podlet.release").write_text(record)
                with mock.patch.object(paths, "BIN", bindir), \
                     mock.patch.object(hosttool, "PREFIX", prefix):
                    items = hostpackages.packages_items("debian")
                    item = next(i for i in items if "pinned podlet" in i.what)
                    item.converge()

            with self.subTest(protects="regular member installs its bytes"):
                converge(tar_bytes("regular"))
                self.assertEqual(installed.read_bytes(), b"prog-bytes")
                self.assertEqual(sorted(p.name for p in bindir.iterdir()), ["podlet"])
                installed.write_bytes(b"old-program")
            rows = [
                ("wrong artefact digest refused", tar_bytes("regular"), "tar.xz", "0" * 64,
                 "the SHA256 does not match"),
                ("symlink member refused", tar_bytes("symlink"), "tar.xz", None,
                 "no regular member named podlet"),
                ("hardlink member refused", tar_bytes("hardlink"), "tar.xz", None,
                 "no regular member named podlet"),
                ("directory member refused", tar_bytes("directory"), "tar.xz", None,
                 "no regular member named podlet"),
                ("fifo member refused", tar_bytes("fifo"), "tar.xz", None,
                 "no regular member named podlet"),
                ("member absent refused", tar_bytes("absent"), "tar.xz", None,
                 "no regular member named podlet"),
                ("zip symlink member refused", zip_symlink(), "zip", None,
                 "no regular member named podlet"),
            ]
            for protects, archive_bytes, fmt, sha, word in rows:
                with self.subTest(protects=protects):
                    with self.assertRaises(hostpackages.IncompleteRecord) as caught:
                        converge(archive_bytes, fmt, sha)
                    self.assertIn(word, str(caught.exception))
                    self.assertEqual(installed.read_bytes(), b"old-program")
                    self.assertEqual(sorted(p.name for p in bindir.iterdir()), ["podlet"])

    def test_hose_unpack(self):
        def archive(members, gz=False, pax=0):
            buf = io.BytesIO()
            mode = "w:gz" if gz else "w"
            with tarfile.open(fileobj=buf, mode=mode, format=tarfile.PAX_FORMAT) as stream:
                for name, data, mode in members:
                    info = tarfile.TarInfo(name)
                    info.mode = mode
                    if pax:
                        info.pax_headers = {f"k{i}": "v" for i in range(pax)}
                    if data is None:
                        info.type = tarfile.DIRTYPE
                    else:
                        info.size = len(data)
                    stream.addfile(info, io.BytesIO(data) if data is not None else None)
            buf.seek(0)
            return buf

        def attempt(members, gz=False, pax=0, **limits):
            held = tempfile.TemporaryDirectory()
            self.addCleanup(held.cleanup)
            target = Path(held.name) / "tree"
            limits.setdefault("MAX_MEMBER_BYTES", hose.MAX_MEMBER_BYTES)
            with mock.patch.multiple(hose, **limits):
                try:
                    hose.unpack(archive(members, gz, pax), target)
                    return None, target
                except errors.GuardenError as caught:
                    return caught, target

        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)
        with self.subTest(protects="ordinary tree unpacks, setuid stripped"):
            err, target = attempt([("a.txt", b"hi", 0o644), ("suid.sh", b"x", 0o4755)])
            self.assertIsNone(err)
            self.assertEqual((target / "a.txt").read_text(), "hi")
            self.assertEqual(stat.S_IMODE((target / "suid.sh").stat().st_mode), 0o755)
        for protects, name in [("traversal refused", "../evil"), ("absolute refused", "/etc/evil")]:
            with self.subTest(protects=protects):
                err, target = attempt([(name, b"x", 0o644)])
                self.assertEqual(getattr(err, "code", None), errors.REJECTED_INPUT)
                self.assertFalse((target.parent / "evil").exists())
        with self.subTest(protects="symlink member refused"):
            held = tempfile.TemporaryDirectory()
            self.addCleanup(held.cleanup)
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as stream:
                info = tarfile.TarInfo("link")
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                stream.addfile(info)
            buf.seek(0)
            with self.assertRaises(errors.GuardenError) as caught:
                hose.unpack(buf, Path(held.name) / "tree")
            self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        with self.subTest(protects="per-member limit: refused, at most 4 bytes on disk"):
            err, target = attempt([("big", b"0123456789", 0o644)], MAX_MEMBER_BYTES=4)
            self.assertEqual(getattr(err, "code", None), errors.REJECTED_INPUT)
            big = target / "big"
            self.assertTrue(not big.exists() or big.stat().st_size <= 4)
        rows = [
            ("total limit refused", [("one", b"12345678", 0o644), ("two", b"12345678", 0o644)],
             {"MAX_TOTAL_BYTES": 12, "MAX_MEMBER_BYTES": 1000}),
            ("member-count limit refused", [("a", b"x", 0o644), ("b", b"x", 0o644)],
             {"MAX_MEMBERS": 1}),
            ("depth limit refused", [("a/b/c.txt", b"x", 0o644)], {"MAX_PATH_DEPTH": 1}),
        ]
        for protects, members, limits in rows:
            with self.subTest(protects=protects):
                err, _target = attempt(members, **limits)
                self.assertEqual(getattr(err, "code", None), errors.REJECTED_INPUT)
        with self.subTest(protects="directories arrive as 0o755"):
            err, target = attempt([("sub", None, 0o700)])
            self.assertIsNone(err)
            self.assertEqual(stat.S_IMODE((target / "sub").stat().st_mode), 0o755)
        with self.subTest(protects="gzip stream refused"):
            err, _target = attempt([("a.txt", b"x", 0o644)], gz=True)
            self.assertEqual(getattr(err, "code", None), errors.REJECTED_INPUT)
            self.assertIn("gzip", err.message)
        with self.subTest(protects="pax record limit refused"):
            err, _target = attempt([("a.txt", b"x", 0o644)], pax=5, MAX_PAX_RECORDS=2)
            self.assertEqual(getattr(err, "code", None), errors.REJECTED_INPUT)
        custom_rows = []

        def custom(protects, build, word, empty):
            custom_rows.append((protects, build, word, empty))

        def sparse_build():
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as stream:
                info = tarfile.TarInfo("big")
                info.size = 5
                info.pax_headers = {"GNU.sparse.map": "0,5",
                                    "GNU.sparse.realsize": "1000000"}
                stream.addfile(info, io.BytesIO(b"hello"))
            buf.seek(0)
            return buf

        def oversize_header_build():
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as stream:
                info = tarfile.TarInfo("big")
                info.size = 1
                info.pax_headers = {"comment": "x" * 9000}
                stream.addfile(info, io.BytesIO(b"x"))
            buf.seek(0)
            return buf

        def pax_size_build():
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as stream:
                for name in ("a", "b"):
                    info = tarfile.TarInfo(name)
                    info.size = 5
                    info.pax_headers = {"size": "0"}
                    stream.addfile(info, io.BytesIO(b"hello"))
            buf.seek(0)
            return buf

        def nul_build():
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as stream:
                info = tarfile.TarInfo("x")
                info.size = 1
                info.pax_headers = {"path": "a\x00b"}
                stream.addfile(info, io.BytesIO(b"x"))
            buf.seek(0)
            return buf

        custom("sparse member refused", sparse_build, "sparse", True)
        custom("oversize extended header refused", oversize_header_build, "header limit", True)
        custom("pax size differing from body refused", pax_size_build, "could not be read", False)
        custom("NUL in member name refused", nul_build, "NUL", True)
        for protects, build, word, empty in custom_rows:
            with self.subTest(protects=protects):
                held = tempfile.TemporaryDirectory()
                self.addCleanup(held.cleanup)
                target = Path(held.name) / "tree"
                with self.assertRaises(errors.GuardenError) as caught:
                    hose.unpack(build(), target)
                self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
                self.assertIn(word, caught.exception.message)
                if empty:
                    self.assertEqual(sorted(p.name for p in target.iterdir()), [])
        with self.subTest(protects="over-long component refused, name shortened"):
            err, target = attempt([("a" * 300, b"x", 0o644)])
            self.assertEqual(getattr(err, "code", None), errors.REJECTED_INPUT)
            self.assertIn("255", err.message)
            self.assertIn("...", err.message)
            self.assertEqual(sorted(p.name for p in target.iterdir()), [])
        conflict_rows = [
            ("file where a directory is needed refused",
             [("a", b"x", 0o644), ("a/b", b"y", 0o644)]),
            ("file where a directory member was refused",
             [("a/b", b"x", 0o644), ("a", b"y", 0o644)]),
            ("directory where a file was refused",
             [("a", b"x", 0o644), ("a", None, 0o755)]),
        ]
        for protects, members in conflict_rows:
            with self.subTest(protects=protects):
                err, _target = attempt(members)
                self.assertEqual(getattr(err, "code", None), errors.REJECTED_INPUT)
                self.assertIn("conflicts with a member already unpacked", err.message)

    def test_a_deploy_client_cannot_wear_the_host_down(self):
        def tar(*members, fmt=tarfile.PAX_FORMAT):
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode="w", format=fmt) as out:
                for name, body, headers in members:
                    info = tarfile.TarInfo(name)
                    info.size, info.pax_headers = len(body), headers
                    out.addfile(info, io.BytesIO(body))
            return stream.getvalue()

        def directory_with_a_body():
            data = bytearray(tar(("somedir", b"12345678", {}), fmt=tarfile.USTAR_FORMAT))
            data[156:157] = tarfile.DIRTYPE
            data[148:156] = b" " * 8
            data[148:156] = f"{sum(data[:512]):06o}\x00 ".encode()
            return bytes(data)

        def global_header():
            stream = io.BytesIO()
            body = b"9000 comment=" + b"x" * 8986 + b"\n"
            with tarfile.open(fileobj=stream, mode="w") as out:
                info = tarfile.TarInfo("global")
                info.type, info.size = tarfile.XGLTYPE, len(body)
                out.addfile(info, io.BytesIO(body))
            return stream.getvalue()

        real_chmod = os.chmod

        def full_at_the_member(path, *args, **kwargs):
            if Path(path).name == "a":
                raise OSError(28, "No space left")
            real_chmod(path, *args, **kwargs)

        def header(kind, size=4):
            return SimpleNamespace(type=kind, size=size, name="x")

        for protects, headers in (
            ("a negative size", [header(tarfile.REGTYPE, -1)]),
            ("a second global header", [header(tarfile.XGLTYPE)] * 2),
            ("a fourth extended header in a row", [header(tarfile.XHDTYPE)] * 4),
        ):
            with self.subTest(protects=protects), mock.patch.multiple(
                    hose._StrictTarInfo, extended_headers=0, global_headers=0,
                    consecutive_extended=0):
                for one in headers[:-1]:
                    hose._StrictTarInfo._check_header(one)
                refused_with(self, lambda last=headers[-1]: hose._StrictTarInfo._check_header(last),
                             errors.REJECTED_INPUT)

        two = tar(("a", b"x" * 512, {}), ("b", b"y" * 512, {}), fmt=tarfile.USTAR_FORMAT)
        for protects, data, limits, word in (
            ("directories a name implies count", tar(("x/y/z/f", b"", {}), ("p/q/f", b"", {})),
             {"MAX_MEMBERS": 5}, "member limit"),
            ("extended headers count", tar(*((f"f{i}", b"", {"comment": "y"}) for i in range(5))),
             {"MAX_MEMBERS": 3}, "extended"),
            ("a path's bytes count", tar(("\u00e9" * 3, b"x", {})),
             {"MAX_PATH_LENGTH": 5}, "length"),
            ("a global header has the limit too", global_header(), {}, "header"),
            ("a directory has no body", directory_with_a_body(), {}, ""),
            ("a file is not the tree itself", tar(("./", b"x", {})), {}, ""),
            ("a cut stream", two[:1124], {}, "could not be read"),
            ("a stream that ends between members", two[:1024], {}, "could not be read"),
            ("a damaged header", two[:1024] + b"\xff" * 8 + two[1032:], {}, "could not be read"),
            ("no stream", b"", {}, "could not be read"),
        ):
            with self.subTest(protects=protects), tempfile.TemporaryDirectory() as held, \
                 mock.patch.multiple(hose, **limits or {"MAX_MEMBERS": hose.MAX_MEMBERS}):
                refused_with(
                    self, lambda d=data, h=held: hose.unpack(io.BytesIO(d), Path(h) / "tree"),
                    errors.REJECTED_INPUT, word)
        with self.subTest(protects="a full disk is the host's fault, not the client's"), \
             tempfile.TemporaryDirectory() as held, \
             mock.patch.object(os, "chmod", full_at_the_member):
            refused_with(
                self, lambda: hose.unpack(io.BytesIO(tar(("a", b"x", {}))), Path(held) / "tree"),
                errors.HOST_NOT_AS_ASSUMED)

    def test_the_deploy_hop_is_guardens_and_not_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / "furrow"
            program.touch()
            with mock.patch.object(hose.os, "geteuid", return_value=1000), \
                 mock.patch.object(hose, "FURROW", program), \
                 mock.patch.object(hose.tool, "call",
                                   return_value=tool.Result((), 0, "", "")) as call:
                hose._sudo(["status"])
        self.assertEqual(call.call_args.args[0],
                         ["sudo", "-n", "-u", "guarden", str(program), "status"])

    def test_gate_subject(self):
        def evaluate(text, requested, stored, gated=True):
            schema = secretschema.loads(text, Path("/fixtures/.env.schema"))
            with mock.patch.object(gate, "unit_requests", return_value=list(requested)), \
                 mock.patch.object(gate.credentials, "value",
                                   side_effect=lambda _s, n: stored.get(n)):
                return gate.evaluate("myapp-staging", schema, gated, "2026-10-22T00:00:00Z")

        inferred = "// @defaultRequired=infer\n// API_SECRET\n"
        optional = "// @defaultRequired=infer\n// @sensitive=false\n// OPTIONAL_NOTE\n"
        rows = [
            ("requested optional blocks gated", inferred, ["API_SECRET"], {}, True, gate.BLOCKED),
            ("unrequested optional stays optional", optional, [], {}, True, gate.READY),
            ("EX", inferred, ["API_SECRET"], {"API_SECRET":"EXAMPLE-real"}, True, gate.BLOCKED),
            ("CHANGEME", inferred, ["API_SECRET"], {"API_SECRET":"CHANGEME"}, True, gate.BLOCKED),
            ("ungated missing", "# ---\n# @required\nREQ_KEY=\n", [], {}, False, gate.NOT_REQUIRED),
        ]
        for protects, text, requested, stored, gated, state in rows:
            with self.subTest(protects=protects):
                verdict = evaluate(text, requested, stored, gated)
                self.assertEqual(verdict.state, state, verdict.reason)
                if state == gate.BLOCKED:
                    self.assertEqual(tuple(verdict.unsatisfied), ("API_SECRET",))
                if state == gate.NOT_REQUIRED:
                    self.assertTrue(verdict.warnings)
                if protects.startswith("ungated missing"):
                    self.assertEqual(tuple(verdict.unsatisfied), ("REQ_KEY",))

    def test_gate_derived_and_unit_requests(self):
        with self.subTest(protects="required url key composed from planted password"):
            schema = secretschema.loads("# ---\n# @required\nDB_URL=\n", Path("/x"))
            with mock.patch.object(gate, "unit_requests", return_value=[]), \
                 mock.patch.object(gate.credentials, "value",
                                   side_effect=lambda _s, n: {"DB_PASSWORD": "pw"}.get(n)):
                verdict = gate.evaluate("svc", schema, True, "2026-01-01T00:00:00Z",
                                        {"DB_URL": "DB_PASSWORD"})
            self.assertEqual(verdict.unsatisfied, ())
            self.assertIn("DB_URL", verdict.uncomposed)
        with self.subTest(protects="derived url, no password planted, names DB_PASSWORD"):
            with mock.patch.object(gate, "unit_requests", return_value=[]), \
                 mock.patch.object(gate.credentials, "value", return_value=None):
                verdict = gate.evaluate("svc", schema, True, "2026-01-01T00:00:00Z",
                                        {"DB_URL": "DB_PASSWORD"})
            self.assertEqual(verdict.state, gate.BLOCKED)
            self.assertEqual(verdict.unsatisfied, ("DB_PASSWORD",))
        with self.subTest(protects="undeclared Secret= in real unit file blocks"):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with mock.patch.object(paths, "SERVICES", root / "services"):
                    unit_dir = paths.unit_dir("svc-staging")
                    unit_dir.mkdir(parents=True)
                    text = "[Container]\nImage=x\nSecret=UNDECLARED_KEY,type=env\n"
                    (unit_dir / "web.container").write_text(text)
                    empty = secretschema.loads("# ---\n", Path("/x"))
                    with mock.patch.object(gate.credentials, "value", return_value=None):
                        verdict = gate.evaluate("svc-staging", empty, True, "2026-01-01T00:00:00Z")
            self.assertEqual(verdict.unsatisfied, ("UNDECLARED_KEY",))

    def test_a_failed_login_change_is_undone_whatever_failed(self):
        failures = [
            (errors.GuardenError("the unit is masked"), "the unit is masked"),
            (OSError(11, "Resource temporarily unavailable"), "Resource temporarily unavailable"),
            (KeyboardInterrupt(), "interrupted"),
        ]
        for before in ("old", None):
            for failure, reason in failures:
                with self.subTest(before=before, failure=reason):
                    self.failed_login_change(before, failure, reason)

    def failed_login_change(self, before, failure, reason):
        with tempfile.TemporaryDirectory() as directory:
            blob, entry = Path(directory) / "blob", Path(directory) / "entry"
            for held in (blob, entry):
                if before:
                    held.write_text(before)

            def start(_edge, again=[failure]):  # noqa: B006 - fails the first time
                if again:
                    raise again.pop()

            with mock.patch.object(paths, "cred_blob", return_value=blob), \
                 mock.patch.object(credentials, "value", return_value=before), \
                 mock.patch.object(credentials, "_write_blob",
                                   lambda _service, _key, stored: blob.write_text(stored)), \
                 mock.patch.object(basicauth, "owns", return_value=True), \
                 mock.patch.object(basicauth, "host_file", return_value=entry), \
                 mock.patch.object(basicauth, "write_entry",
                                   lambda _service, stored: entry.write_text(stored)), \
                 mock.patch.object(basicauth, "_edge_units", return_value=("edge", [])), \
                 mock.patch.object(basicauth, "_edge_running", return_value=True), \
                 mock.patch.object(runner, "stop_units"), \
                 mock.patch.object(runner, "start_units", start):
                refused_with(self, lambda: credentials.plant("shop", "GUARDEN_BASICAUTH",
                                                             "new"),
                             errors.HOST_NOT_AS_ASSUMED, reason, "was not rotated")
            after = [held.read_text() if held.exists() else None
                     for held in (blob, entry)]
            self.assertEqual(after, [before, before])

    def test_ssh_accounts_keys_and_forced(self):
        for user, svc in [("root", "svc"), ("guarden", "svc"), ("hose", "svc"), ("mysvc", "mysvc")]:
            with self.subTest(protects="ssh login cannot be reserved/own", user=user):
                with self.assertRaises(errors.GuardenError) as caught:
                    ssh._ensure_user(user, service=svc)
                self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        for key in ("", "ssh-ed25519", "ssh-ed25519 A extra", "notakey AAAA"):
            with self.subTest(protects="malformed public key refused", key=key):
                with self.assertRaises(errors.GuardenError) as caught:
                    ssh.validate_key(key)
                self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        helper = Path("/bin/ssh-helper")
        with self.subTest(protects="exec scope quotes original command"):
            want = 'restrict,command="sudo -n /bin/ssh-helper \\"$SSH_ORIGINAL_COMMAND\\""'
            self.assertEqual(ssh._forced_command(helper, "exec"), want)
        with self.subTest(protects="tui scope: pty, no original command"):
            forced = ssh._forced_command(helper, "tui")
            self.assertIn("pty", forced)
            self.assertNotIn("SSH_ORIGINAL_COMMAND", forced)
        with self.subTest(protects="no login brings its own environment, and no user undoes it"):
            text = ssh._render_dropin(ssh._match_block("alice") + ssh._match_block("bob"))
            self.assertTrue(text.startswith("PermitUserEnvironment no\nMatch User alice\n"))
            self.assertEqual(text.count("PermitUserEnvironment"), 1)
            self.assertEqual(ssh._render_dropin("PermitUserEnvironment no\n"), "")

    def test_ssh_exec_runs_as_the_user_the_entry_names_or_the_image_has(self):
        entry = ("project: shop\nunits: compose.yaml\nssh:\n  - container: web\n"
                 "    user: shop-run\n    key: SSH_KEY\n    scope: exec\n")
        ends = {"": "podman exec -i shop-web sh -c \"$cmd\"\n",
                "    container_user: app_1\n": "podman exec --user app_1 -i shop-web sh -c"
                                               " \"$cmd\"\n"}
        with mock.patch.object(users, "passwd_entries", return_value={"shop": (990, 990)}):
            for line, end in ends.items():
                with self.subTest(entry=line):
                    read = manifest_mod.loads((entry + line).encode(), Path("service.yml"))
                    [one] = read.ssh
                    text = ssh._helper_content("shop", one.container, one.user, one.scope,
                                               one.container_user)
                    self.assertTrue(text.endswith(end), text)
            for name in ("''", "'a b'", "'a;id'", "'$(id)'", "'a\\nb'", "-x", "'0:0'", "7", "~"):
                with self.subTest(refused=name):
                    refused_with(self, lambda name=name: manifest_mod.loads(
                        f"{entry}    container_user: {name}\n".encode(), Path("service.yml")),
                        errors.REJECTED_INPUT, "container_user")
            for name in ("a b", "a\n", "$(id)"):
                with self.subTest(refused_by_the_helper=name):
                    refused_with(self, lambda name=name: ssh._helper_content(
                        "shop", "web", "shop-run", "exec", name), errors.REJECTED_INPUT)

    def test_servicetree_no_follow(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(paths, "SERVICES", root / "services"), \
                 mock.patch.object(paths, "STAGING", root / "staging"):
                me = (os.getuid(), os.getgid())
                self.assertEqual(paths.TREE_MODE, 0o700)
                home = root / "services" / "shop" / "home"
                home.mkdir(parents=True)
                outside = root / "outside"
                (outside / "sub").mkdir(parents=True)
                (outside / "keep").write_text("marker")
                planted = home / "planted"
                planted.symlink_to(outside)
                md = servicetree.make_directory
                ops = [
                    ("read through link", lambda: servicetree.read(planted / "keep")),
                    ("write via link", lambda: servicetree.write(planted / "keep", "x", 0o600, me)),
                    ("mkdir through link", lambda: md(planted / "sub" / "new", me)),
                ]
                for protects, operation in ops:
                    with self.subTest(protects=protects):
                        with self.assertRaises(servicetree.Refused) as caught:
                            operation()
                        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
                        self.assertIn(str(planted), caught.exception.message)
                with self.subTest(protects="write over link replaces it"):
                    target = root / "target.txt"
                    target.write_text("orig")
                    link = home / "linkfile"
                    link.symlink_to(target)
                    servicetree.write(link, "new", 0o600, me)
                    self.assertFalse(link.is_symlink())
                    self.assertEqual(target.read_text(), "orig")
                with self.subTest(protects="startup trees never reach the home"):
                    source = root / "staging-tree"
                    for rel in (".config/systemd/user/web.service", ".ssh/id_rsa", ".bashrc",
                                ".docker/config.json", "app.txt", "sub/.bashrc"):
                        path = source / rel
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text("x")
                    sourcetree._copy_source(source, "app-staging", me)
                    copied = root / "services" / "app-staging" / "home"
                    for rel in (".config", ".ssh", ".bashrc", ".docker/config.json"):
                        self.assertFalse((copied / rel).exists(), rel)
                    for rel in ("app.txt", "sub/.bashrc"):
                        self.assertTrue((copied / rel).exists(), rel)
                with self.subTest(protects="ancestor swapped after open stays in held dir"):
                    (home / "a" / "sub").mkdir(parents=True)
                    outside2 = root / "outside2"
                    outside2.mkdir()
                    real_open = servicetree._open_directory

                    def swap_then_open(parent, name, path):
                        handle = real_open(parent, name, path)
                        if path == home / "a" and not (home / "a").is_symlink():
                            (home / "a").rename(home / "real")
                            (home / "a").symlink_to(outside2)
                        return handle

                    with mock.patch.object(servicetree, "_open_directory", swap_then_open):
                        servicetree.write(home / "a" / "sub" / "keep", "new", 0o600, me)
                    self.assertEqual((home / "real" / "sub" / "keep").read_text(), "new")
                    self.assertFalse((outside2 / "keep").exists())
                with self.subTest(protects="path with .. refused"):
                    with self.assertRaises(servicetree.Refused):
                        servicetree.write(home / ".." / "evil", "x", 0o600, me)
                with self.subTest(protects="sealed levels 0710 inside, restored after/on raise"):
                    svc = root / "services" / "shop"
                    state = svc / "state"
                    data = state / "data"
                    for level in (svc, svc / "state", data):
                        level.mkdir(parents=True, exist_ok=True)
                        os.chmod(level, 0o700)

                    def modes():
                        return [stat.S_IMODE(p.stat().st_mode) for p in (svc, state, data)]

                    with servicetree.sealed(data):
                        self.assertEqual(modes(), [0o710, 0o710, 0o710])
                    self.assertEqual(modes(), [0o700, 0o700, 0o700])
                    with self.assertRaises(RuntimeError):
                        with servicetree.sealed(data):
                            raise RuntimeError("boom")
                    self.assertEqual(modes(), [0o700, 0o700, 0o700])
                with self.subTest(protects="a link met while sealing undoes what was sealed"):
                    svc = root / "services" / "linksvc"
                    (svc / "state").mkdir(parents=True)
                    os.chmod(svc, 0o700)
                    outside_dir = root / "outside-dir"
                    (outside_dir / "data").mkdir(parents=True)
                    (svc / "state").rmdir()
                    (svc / "state").symlink_to(outside_dir, target_is_directory=True)
                    def enter():
                        with servicetree.sealed(svc / "state" / "data"):
                            pass

                    refused_with(self, enter, errors.HOST_NOT_AS_ASSUMED,
                                 "is a symbolic link")
                    self.assertEqual(stat.S_IMODE(svc.stat().st_mode), 0o700)
                with self.subTest(protects="snapper create and delete run only inside the seal"):
                    svc = root / "services" / "snapshop"
                    target = svc / "state" / "data"
                    target.mkdir(parents=True)
                    for level in (svc, svc / "state", target):
                        os.chmod(level, 0o700)
                    configs = root / "snapper-configs"
                    configs.mkdir()
                    seen = []

                    def recording_run(argv, **_kw):
                        seen.append((argv[3], stat.S_IMODE(target.stat().st_mode)))
                        if argv[:2] == ["btrfs", "subvolume"]:
                            os.mkdir(argv[-1])
                        return None

                    with mock.patch.object(paths, "SNAPPER_CONFIGS", configs), \
                         mock.patch.object(paths, "LOCKS", root / "locks"), \
                         mock.patch.object(volumes.tool, "run", side_effect=recording_run):
                        volumes.create_state(
                            "snapshop", "data", volumes.Retention(7, 0.1), me)
                        self.assertIn(("create-config", 0o710), seen)
                    self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
                    seen.clear()
                    (configs / "snapshop-data").write_text("config")
                    with mock.patch.object(paths, "SNAPPER_CONFIGS", configs), \
                         mock.patch.object(paths, "LOCKS", root / "locks"), \
                         mock.patch.object(volumes.tool, "run", side_effect=recording_run):
                        volumes.delete_config("snapshop", "data", me)
                    self.assertIn(("delete-config", 0o710), seen)
                    self.assertFalse((configs / "snapshop-data").exists())
                    self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
                with self.subTest(protects="volume root link refused by ownership walk"):
                    svc = root / "services" / "ownsvc"
                    bulk = svc / "bulk"
                    bulk.mkdir(parents=True)
                    elsewhere = root / "elsewhere"
                    elsewhere.mkdir()
                    (elsewhere / "victim").write_text("x")
                    link = bulk / "data"
                    link.symlink_to(elsewhere, target_is_directory=True)
                    refused_with(self, lambda: volumes.own_tree(link, me),
                                 errors.HOST_NOT_AS_ASSUMED, "is a symbolic link")
                    self.assertEqual((elsewhere / "victim").read_text(), "x")
                with self.subTest(protects="base unit collides with a preview entry unit"):
                    service_name = "web-staging"
                    preview_dir = (root / "services" / service_name / "home" / "api"
                                   / ".config" / "containers" / "systemd")
                    preview_dir.mkdir(parents=True)
                    (preview_dir / "web.container").write_text("[Container]\nImage=x\n")
                    record = registry.Registry(
                        service=service_name, workload="web", project="web",
                        environment="staging", uid=1001, created="2026-09-30T09:00:00Z",
                        instances={"api": registry.Instance(
                            ref="api", escaped_ref="api", created="2026-09-30T09:00:00Z")})
                    refused_with(
                        self,
                        lambda: units._refuse_collisions(
                            service_name, None, record, {"web-api.container"}, set()),
                        errors.REJECTED_INPUT, "base unit web-api.container",
                        "preview api's unit web.container")

    def test_providers_and_publications(self):
        def load_cfg(text):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "guarden.toml"
                path.write_text(text)
                return config_mod.load(path)

        base = '[[environments]]\nname = "staging"\nkind = "slot"\n'
        mapped = base + '[providers.staging]\npostgres = "postgres-staging"\n'
        tracks2 = base + '[[environments]]\nname = "production"\nkind = "slot"\n'
        prod_only = tracks2 + '[providers.production]\npostgres = "postgres-production"\n'
        rows = [
            ("mapped resolves own track", mapped, ("staging", "postgres"), "postgres-staging"),
            ("another track's provider ignored", prod_only, ("staging", "postgres"), "postgres"),
        ]
        for protects, text, args, wanted in rows:
            with self.subTest(protects=protects):
                self.assertEqual(load_cfg(text).resolve_provider(*args), wanted)
        with self.subTest(protects="non-string provider refused"):
            with self.assertRaises(Exception) as caught:
                load_cfg(base + "[providers.staging]\npostgres = 5\n")
            self.assertIn("postgres", str(caught.exception))
        rows = [
            ("existing numbers kept", {"web": 20000, "websecure": 20001},
             {"web": 20000, "websecure": 20001, "warpsecure": 20002}),
            ("free ports in sorted order", {},
             {"warpsecure": 20001, "web": 20002, "websecure": 20003}),
        ]
        used = [set(), {20000}]
        span = (20000, 20005)
        what = "traefik-production"
        for (protects, current, expected), taken in zip(rows, used, strict=True):
            with self.subTest(protects=protects):
                wanted = list(expected)
                got = publications.allocate(wanted, current, taken, span, what)
                self.assertEqual(got, expected)
        with self.subTest(protects="outside-range replaced; one-port range works"):
            got = publications.allocate(["web"], {"web": 9999}, set(), (20000, 20001), "app")
            self.assertEqual(got, {"web": 20000})
            got = publications.allocate(["web"], {}, set(), (20000, 20000), "app")
            self.assertEqual(got, {"web": 20000})
            got = publications.allocate(["web"], {"web": 30000}, set(), (20000, 20001), "app")
            self.assertEqual(got, {"web": 20000})
        with self.subTest(protects="invalid span/exhaustion refused by name"):
            with self.assertRaises(errors.GuardenError):
                publications.allocate(["web"], {}, set(), (21000, 20000), "app")
            with self.assertRaises(errors.GuardenError) as caught:
                span2 = (20000, 20001)
                publications.allocate(["web", "warpsecure"], {"web": 20000}, {20001}, span2, what)
            self.assertIn("warpsecure", str(caught.exception))
        with self.subTest(protects="one final host, one claimant"):
            holders = {"staging.web": "other-staging"}
            with self.assertRaises(errors.GuardenError) as caught:
                publications.claim_host("web", "staging.", holders, "app-staging")
            self.assertIn("other-staging", str(caught.exception))
            got = publications.claim_host("example.com", "staging.", {}, "app-staging")
            self.assertEqual(got, "staging.example.com")
        with self.subTest(protects="edges.check refuses absent, unkind, unserved and self edges"):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                services_root = root / "services"
                registry_root = root / "registry"
                provider_home = services_root / "postgres-staging" / "home"
                (provider_home / ".guarden").mkdir(parents=True)
                (provider_home / ".guarden" / "service.yml").write_text(
                    "project: postgres\nunits: compose.yaml\n"
                    "ports:\n  - container: db\n    port: 5432\n")
                config = load_cfg(base)
                edge = manifest_mod.Edge(
                    service="postgres-staging", prefix="db", port=5432, auth="secret")
                consumer = manifest_mod.Manifest(
                    source=Path("service.yml"), project="app",
                    units="compose.yaml", needs=[edge])

                def save_provider(provides, publication):
                    record = registry.Registry(
                        service="postgres-staging", workload="postgres", project="postgres",
                        environment="staging", uid=1002, created="2026-09-30T09:00:00Z",
                        provides=provides, publication=publication)
                    with mock.patch.object(paths, "REGISTRY", registry_root):
                        registry.save(record, (os.getuid(), os.getgid()))

                patches = [mock.patch.object(paths, "SERVICES", services_root),
                           mock.patch.object(paths, "OVERRIDES_TOML", root / "overrides.toml"),
                           mock.patch.object(paths, "REGISTRY", registry_root)]
                for patch in patches:
                    patch.start()
                    self.addCleanup(patch.stop)
                rows = [
                    ("absent provider", None, None, errors.HOST_NOT_AS_ASSUMED,
                     ("no registry entry for postgres-staging", "app-staging")),
                    ("provider without the kind", [], {"db": 20001},
                     errors.HOST_NOT_AS_ASSUMED, ("postgres-staging offers", "'db'")),
                    ("port with no container", ["db"], {"db": 20001},
                     errors.HOST_NOT_AS_ASSUMED, None),
                    ("no publication for the serving container", ["db"], {},
                     errors.HOST_NOT_AS_ASSUMED, ("allocates no publication", "db")),
                ]
                for protects, provides, publication, code, words in rows:
                    with self.subTest(protects=protects):
                        if provides is None:
                            target = registry_root / "postgres-staging.toml"
                            target.unlink(missing_ok=True)
                            words = words or ("no registry entry",)
                        else:
                            serving = 9999 if protects == "port with no container" else 5432
                            (provider_home / ".guarden" / "service.yml").write_text(
                                "project: postgres\nunits: compose.yaml\n"
                                f"ports:\n  - container: db\n    port: {serving}\n")
                            save_provider(provides, publication)
                            if protects == "port with no container":
                                words = ("names no container on port 5432",
                                         "app-staging")
                        refused_with(
                            self,
                            lambda: edges.check("app-staging", consumer, "staging", config),
                            code, *words)
                with self.subTest(protects="self-edge refused as rejected input"):
                    refused_with(
                        self,
                        lambda: edges.check("postgres-staging", consumer, "staging", config),
                        errors.REJECTED_INPUT, "postgres-staging", "self-edge")
                previews = load_cfg(
                    base + '[[environments]]\nname = "preview"\nkind = "instance"\ncap = 3\n')
                for named in ({"service": "shop-api-preview"},
                              {"service": "shop-api-preview", "via": manifest_mod.VIA_TUNNEL,
                               "hostname": "preview.example.com"},
                              {"service": None, "app": "api"}):
                    with self.subTest(protects="no service depends on a preview", named=named):
                        document = manifest_mod.Manifest(
                            source=Path("service.yml"), project="shop", units="compose.yaml",
                            needs=[manifest_mod.Edge(
                                prefix="api", port=3000, auth="none", **named)])
                        refused_with(
                            self,
                            lambda document=document: edges.check(
                                "shop-web-preview", document, "preview", previews, "shop"),
                            errors.REJECTED_INPUT, "shop-api-preview", "may depend on a preview")
                with self.subTest(protects="a served edge with a publication passes"):
                    (provider_home / ".guarden" / "service.yml").write_text(
                        "project: postgres\nunits: compose.yaml\n"
                        "ports:\n  - container: db\n    port: 5432\n")
                    save_provider(["db"], {"db": 20001})
                    edges.check("app-staging", consumer, "staging", config)


