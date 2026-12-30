import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from guarden import cfranges, errors, hostprep, hoststorage, soil, swap, zram
from guarden import config as config_mod
from guarden import hosttool as h


class HostSizingTest(unittest.TestCase):
    def test_swap_sizing_cap_and_memtotal(self):
        rows = [
            ("<=64GiB: double", 64, 128),
            ("65-128GiB: 1:1", 65, 65),
            ("65-128GiB: 1:1", 128, 128),
            (">128GiB: half up", 129, 65),
            (">128GiB: half up", 201, 101),
        ]
        for protects, ram, wanted in rows:
            with self.subTest(protects=protects, ram=ram):
                self.assertEqual(swap.swap_size_gib(ram), wanted)
        with self.subTest(protects="non-positive RAM refused"):
            for ram in (0, -5):
                with self.assertRaises(swap.SwapError):
                    swap.swap_size_gib(ram)
        with self.subTest(protects="absent/valid swap cap"):
            self.assertIsNone(config_mod.swap_max_gib_from({}, "guarden.toml"))
            self.assertEqual(config_mod.swap_max_gib_from({"max_gib": 2}, "guarden.toml"), 2)
        bad = [
            ("zero cap exit 2", {"max_gib": 0}, errors.REJECTED_INPUT),
            ("negative cap exit 2", {"max_gib": -1}, errors.REJECTED_INPUT),
            ("bool cap exit 1", {"max_gib": True}, errors.HOST_NOT_AS_ASSUMED),
            ("float cap exit 1", {"max_gib": 1.5}, errors.HOST_NOT_AS_ASSUMED),
            ("string cap exit 1", {"max_gib": "2"}, errors.HOST_NOT_AS_ASSUMED),
            ("non-table swap exit 1", "x", errors.HOST_NOT_AS_ASSUMED),
        ]
        for protects, table, code in bad:
            with self.subTest(protects=protects):
                with self.assertRaises(errors.GuardenError) as caught:
                    config_mod.swap_max_gib_from(table, "guarden.toml")
                self.assertEqual(caught.exception.code, code)
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "meminfo").write_text("MemTotal: 34603009 kB\n")
            self.assertEqual(swap.read_memtotal_gib(Path(directory) / "meminfo"), 34)
        for protects, text in [("no MemTotal refused", "SwapTotal: 0 kB\n"),
                               ("bad MemTotal refused", "MemTotal: banana kB\n")]:
            with self.subTest(protects=protects):
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "meminfo"
                    path.write_text(text)
                    with self.assertRaises(swap.SwapError):
                        swap.read_memtotal_gib(path)
        line = "/swapfile none swap defaults,noatime,nofail 0 0\n"
        self.assertEqual(swap._fstab_line(Path("/swapfile")), line)
        with self.subTest(protects="fstab: commented twin does not suppress entry"):
            out = swap._fstab_replace_or_append("# " + line, Path("/swapfile"), line)
            self.assertEqual(len(out.splitlines()), 2)
        with self.subTest(protects="fstab: other options replaced, not duplicated"):
            old = "/swapfile none swap defaults 0 0\n"
            out = swap._fstab_replace_or_append(old, Path("/swapfile"), line)
            self.assertEqual(out, line)
        with self.subTest(protects="fstab: no final newline keeps last entry"):
            content = "/dev/sda1 / ext4 defaults 0 1"
            out = swap._fstab_replace_or_append(content, Path("/swapfile"), line)
            self.assertTrue(out.startswith(content + "\n"))
            self.assertIn(line.strip(), out.splitlines())

    def test_swap_refusals(self):
        def result(out="", code=0):
            return swap.h.Result(("x",), code, out, "")

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "swapfile"
            target.write_bytes(b"x" * 1024)
            sub_dir = Path(directory) / "sub"
            fstab = Path(directory) / "fstab"
            with self.subTest(protects="active swapfile of another size not overwritten"):
                with mock.patch.object(swap.h, "run", return_value=result(str(target) + "\n")):
                    with self.assertRaises(swap.SwapError):
                        swap.create_swapfile(target, 1)
                self.assertEqual(target.stat().st_size, 1024)
            with self.subTest(protects="missing swap subvolume refused"):
                with mock.patch.object(swap.h, "run", return_value=result("", 1)):
                    with self.assertRaises(swap.SwapError) as caught:
                        swap.provision_swapfile(target, 1, sub_dir, fstab)
                self.assertIn("does not exist", str(caught.exception))
            with self.subTest(protects="compressed swap subvolume refused"):
                show = ("btrfs", "subvolume", "show")
                def fake(*a): return result("") if a[:3] == show else result("compression=zstd")
                with mock.patch.object(swap.h, "run", side_effect=fake):
                    with self.assertRaises(swap.SwapError) as caught:
                        swap.provision_swapfile(target, 1, sub_dir, fstab)
                self.assertIn("compression-disabled", str(caught.exception))

            with self.subTest(protects="a step that failed is not followed by the next"):
                asked = []

                def refuse(*argv):
                    asked.append(argv[0])
                    return result("", int(argv[0] == "fallocate"))

                with mock.patch.object(swap.h, "run", side_effect=refuse):
                    with self.assertRaisesRegex(swap.SwapError, "fallocate"):
                        swap.create_swapfile(target, 1)
                self.assertNotIn("mkswap", asked)

    def test_zram_knob(self):
        with self.subTest(protects="absent zram installs nothing"):
            self.assertIsNone(zram.knob({}))
            with mock.patch.object(zram, "marker_path", return_value=Path("/nonexistent/marker")):
                self.assertEqual(zram.items({}), [])
        with self.subTest(protects="defaults zstd/6/percent"):
            knob = zram.knob({"zram": {"size_percent": 50}})
            self.assertEqual((knob.algorithm, knob.level, knob.size_percent), ("zstd", 6, 50))
            self.assertEqual(knob.algorithm_value, "zstd(level=6)")
            self.assertEqual(knob.size_expression, "ram * 50 / 100")
        rows = [
            ("percent >100 exit 2", {"zram": {"size_percent": 200}}, 2, "size_percent"),
            ("level bool exit 1", {"zram": {"level": True, "size_percent": 50}}, 1, "level"),
        ]
        for protects, table, code, word in rows:
            with self.subTest(protects=protects):
                with self.assertRaises(errors.GuardenError) as caught:
                    zram.knob(table)
                self.assertEqual(caught.exception.code, code)
                self.assertIn(word, caught.exception.message)

    def test_storage_layout(self):
        def subvolumes(*names):
            lines = [f"ID {256 + i} gen 1 top level 5 path {n}" for i, n in enumerate(names)]
            return h.Result(("btrfs",), 0, "\n".join(lines) + "\n", "")

        rows = [
            ("three subvolumes hold", ("@", "@var", "@tmp"), True),
            ("pre-@tmp does not hold", ("@", "@var"), False),
        ]
        for protects, names, wanted in rows:
            with self.subTest(protects=protects):
                with mock.patch.object(h, "run", return_value=subvolumes(*names)):
                    self.assertEqual(hoststorage._btrfs_layout_holds(), wanted)
        head = "Config | Subvolume\n-------+----------\n"
        rows = [
            ("/tmp subvolume named", head + "root   | /\nscratch | /tmp\n", "scratch"),
            ("named tmp, other vol: none", head + "tmp    | /var/lib/other\n", None),
        ]
        for protects, listing, wanted in rows:
            with self.subTest(protects=protects):
                result = h.Result(("snapper",), 0, listing, "")
                with mock.patch.object(h, "run", return_value=result):
                    self.assertEqual(hoststorage._tmp_configuration(), wanted)

    def test_the_cleanup_unit_waits_and_names_what_it_could_not_clean(self):
        unit = hoststorage._cleanup_unit()
        self.assertIn("TimeoutStartSec=2h", unit)
        line, = [one for one in unit.splitlines() if one.startswith("ExecStart=")]
        script = line.removeprefix("ExecStart=/bin/sh -c '").removesuffix("'").replace("$$", "$")
        self.assertIn("flock -w 900 -E 75 /run/guarden/locks/snapshots.lock", script)
        with tempfile.TemporaryDirectory() as directory:
            configs = Path(directory) / "configs"
            configs.mkdir()
            for name in ("one", "two"):
                (configs / name).write_text("")
            script = script.replace("/etc/snapper/configs", str(configs)).replace(
                "/run/guarden/locks/snapshots.lock /usr/bin/snapper",
                f"{directory}/lock /bin/false")
            done = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual(sorted(done.stderr.splitlines()), sorted(
            f"error: guarden-snapper-cleanup: {name} {algorithm}: "
            "exited 1 (75: no lock within 900s)"
            for name in ("one", "two") for algorithm in ("number", "timeline")))

    def test_fstab_keeps_its_mode_and_its_other_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            fstab, swapfile = Path(directory) / "fstab", Path("/swap/swapfile")
            with mock.patch.object(h, "hostpath", lambda *parts: Path(directory, *parts)):
                swap._persist_fstab(swapfile, fstab)
                self.assertEqual(fstab.stat().st_mode & 0o777, 0o644)
                fstab.write_text("/dev/sda1 / ext4 defaults 0 1")
                fstab.chmod(0o640)
                inode = fstab.stat().st_ino
                swap._persist_fstab(swapfile, fstab)
            self.assertEqual(fstab.stat().st_mode & 0o777, 0o640)
            self.assertNotEqual(fstab.stat().st_ino, inode)
            self.assertEqual(
                fstab.read_text(),
                "/dev/sda1 / ext4 defaults 0 1\n" + swap._fstab_line(swapfile))

    def test_a_host_that_refuses_a_step_is_one_error_line(self):
        def refuse():
            raise swap.SwapError("refusing to overwrite")

        def deny():
            raise OSError(13, "Permission denied", "/staging/solo")

        for converge, word in ((refuse, "refusing to overwrite"), (deny, "/staging/solo")):
            with self.subTest(word=word), \
                 mock.patch.object(hostprep, "prepare_for", return_value=None), \
                 mock.patch.object(hostprep, "items_for",
                                   return_value=[h.Item("step", lambda: False, converge)]), \
                 redirect_stderr(io.StringIO()) as said:
                self.assertEqual(soil._apply(["storage"]), soil.EXIT_NOT_CONVERGED)
                self.assertRegex(said.getvalue(), rf"\Aerror: [^\n]*{word}[^\n]*\n\Z")

    def test_track_table(self):
        def load(body):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "guarden.toml"
                path.write_text(body)
                return config_mod.load(path)

        def refused_track(body, code, *words):
            with self.assertRaises(errors.GuardenError) as caught:
                load(body)
            self.assertEqual(caught.exception.code, code)
            self.assertNotIn("\n", caught.exception.message)
            for word in words:
                self.assertIn(word, caught.exception.message)

        rows = [
            ("cap on a slot track", '[[environments]]\nname = "staging"\nkind = "slot"\ncap = 3\n',
             errors.REJECTED_INPUT, ('track \'staging\'', 'kind = "slot" must not carry a cap')),
            ("instance track without cap",
             '[[environments]]\nname = "preview"\nkind = "instance"\n',
             errors.REJECTED_INPUT, ('track \'preview\'', 'kind = "instance" must carry a cap')),
            ("fork_from naming no track",
             '[[environments]]\nname = "staging"\nkind = "slot"\nfork_from = "nosuch"\n',
             errors.REJECTED_INPUT, ("fork_from 'nosuch' names no track",)),
            ("fork_from naming itself",
             '[[environments]]\nname = "staging"\nkind = "slot"\nfork_from = "staging"\n',
             errors.REJECTED_INPUT, ("fork_from names its own track",)),
            ("expose production refused",
             '[[environments]]\nname = "production"\nkind = "slot"\nexpose = "production"\n',
             errors.REJECTED_INPUT, ("expose is 'production'",)),
            ("string weight is the host",
             '[[environments]]\nname = "staging"\nkind = "slot"\nweight = "100"\n',
             errors.HOST_NOT_AS_ASSUMED, ("weight is not an integer",)),
            ("string free_limit is the host",
             '[[environments]]\nname = "staging"\nkind = "slot"\nfree_limit = "0.1"\n',
             errors.HOST_NOT_AS_ASSUMED, ("free_limit is not a number",)),
        ]
        for protects, body, code, words in rows:
            with self.subTest(protects=protects):
                refused_track(body, code, *words)
        with self.subTest(protects="instance with cap forking a slot track loads"):
            config = load(
                '[[environments]]\nname = "staging"\nkind = "slot"\n'
                '[[environments]]\nname = "preview"\nkind = "instance"\ncap = 9\n'
                'fork_from = "staging"\n')
            self.assertEqual(config.track("preview").cap, 9)
            self.assertEqual(config.track("preview").fork_from, "staging")

    def test_cfranges(self):
        def run_main(v4, v6="", existing=None, failing=False):
            return _run_main(v4, v6, existing, failing)

        def _run_main(v4, v6, existing, failing):
            bodies = {"ips-v4": v4, "ips-v6": v6}

            def fake_urlopen(request, timeout=0):
                self.assertEqual(request.get_header("User-agent"), cfranges.USER_AGENT)
                if failing and request.full_url.endswith("ips-v6"):
                    raise OSError("network down")
                return io.BytesIO(bodies[request.full_url.rsplit("/", 1)[-1]].encode())

            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "cloudflare-ips.conf"
                if existing is not None:
                    path.write_text(existing)
                with mock.patch.object(cfranges.paths, "CLOUDFLARE_IPS", path), \
                     mock.patch.object(cfranges.urllib.request, "urlopen",
                                       side_effect=fake_urlopen):
                    stderr = io.StringIO()
                    with redirect_stderr(stderr):
                        code = cfranges.main([])
                    body = path.read_text() if path.exists() else None
                leftovers = sorted(p.name for p in Path(directory).iterdir())
            return code, body, stderr.getvalue(), leftovers

        with self.subTest(protects="clean refresh writes both families"):
            code, body, _err, _left = run_main("173.245.48.0/20\n", "2606:4700::/32\n")
            self.assertEqual(code, 0)
            self.assertIn("173.245.48.0/20", body)
            self.assertIn("2606:4700::/32", body)
        with self.subTest(protects="no IPv4 writes nothing"):
            code, body, stderr, _left = run_main("2606:4700::/32\n", existing="old\n")
            self.assertEqual((code, body), (1, "old\n"))
            self.assertIn("no IPv4 prefix", stderr)
        with self.subTest(protects="malformed prefix writes nothing"):
            code, body, stderr, _left = run_main("not-a-cidr\n", existing="old\n")
            self.assertEqual((code, body), (1, "old\n"))
            self.assertIn("not a CIDR prefix", stderr)
        with self.subTest(protects="v4 valid, v6 malformed: exit 1, old kept, no temp left"):
            code, body, _err, left = run_main("173.245.48.0/20\n", "garbage\n", existing="old\n")
            self.assertEqual((code, body), (1, "old\n"))
            self.assertEqual(left, ["cloudflare-ips.conf"])
        with self.subTest(protects="v6 fetch OSError: exit 1, old kept, no temp left"):
            code, body, _err, left = run_main("173.245.48.0/20\n", failing=True, existing="old\n")
            self.assertEqual((code, body), (1, "old\n"))
            self.assertEqual(left, ["cloudflare-ips.conf"])


