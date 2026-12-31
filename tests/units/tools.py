import contextlib
import io
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from guarden import cfranges, conf, errors, hostprep, hosttool, paths, ssh, tool

SRC = Path(tool.__file__).resolve().parent.parent
# Two processes that ignore SIGTERM, whose ids the first writes down.
STUBBORN = 'trap "" TERM; sleep 60 & echo $$ $! > "$0"; wait; sleep 60'


def pids(path):
    for _ in range(100):
        if path.is_file() and len(path.read_text().split()) == 2:
            return [int(word) for word in path.read_text().split()]
        time.sleep(0.05)
    raise AssertionError(f"{path} never named the processes")


def gone(pid):
    """A killed process takes a moment to leave, and may stay a zombie for its parent."""
    for _ in range(40):
        try:
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except (FileNotFoundError, ProcessLookupError):
            return True
        time.sleep(0.05)
    return False


class ToolTest(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name)
        patch = mock.patch.object(tool, "KILL_AFTER", 0.5)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_command_that_hangs_is_ended_whole_and_its_lock_is_free(self):
        named = self.root / "pids"
        with mock.patch.object(paths, "LOCKS", self.root / "locks"):
            with self.assertRaises(errors.GuardenError) as caught:
                with conf.lock("creds"):
                    tool.run(["sh", "-c", STUBBORN, str(named)], limit=1)
            with conf.lock("creds"):
                pass
        self.assertEqual(caught.exception.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertIn("did not answer within 1 s", caught.exception.message)
        self.assertNotIn("\n", caught.exception.message)
        self.assertEqual([pid for pid in pids(named) if not gone(pid)], [])

    def test_output_held_open_by_a_process_that_left_the_group(self):
        started = time.monotonic()
        with self.assertRaises(errors.GuardenError):
            tool.call(["sh", "-c", "setsid sleep 8 & echo done"], limit=1)
        self.assertLess(time.monotonic() - started, 6)

    def test_snapper_has_a_locale_every_host_has(self):
        for limit in (5, None):
            with self.subTest(limit=limit), mock.patch.dict(os.environ, LC_ALL="xx_XX.UTF-8"):
                locale = {name: tool.execute(
                    [name, "-c", "echo $LC_ALL"], limit, executable="/bin/sh",
                    stdout=subprocess.PIPE, text=True).stdout.strip() for name in ("snapper", "sh")}
                self.assertEqual(locale, {"snapper": "C.UTF-8", "sh": "xx_XX.UTF-8"})

    def test_a_command_without_a_limit_stays_in_this_session(self):
        inner = tool.call(["sh", "-c", "ps -o sid= -p $$"], limit=None)
        self.assertEqual(int(inner.stdout), os.getsid(0))

    def test_a_hang_is_no_answer_to_a_question_soil_asks(self):
        with self.assertRaises(errors.GuardenError) as caught:
            hosttool.run("sleep", "60", limit=1)
        self.assertEqual(caught.exception.message,
                         "sleep 60 did not answer within 1 s and was ended")

    def test_a_second_interrupt_does_not_save_the_command(self):
        named = self.root / "pids"
        waits = []

        def wait(process, timeout=None, real=subprocess.Popen.wait):
            waits.append(timeout)
            if len(waits) == 1:
                raise KeyboardInterrupt
            return real(process, timeout)

        def interrupted(process, *_args, **_kwargs):
            pids(named)
            raise KeyboardInterrupt

        with mock.patch.object(subprocess.Popen, "communicate", interrupted), \
             mock.patch.object(subprocess.Popen, "wait", wait):
            with self.assertRaises(KeyboardInterrupt):
                tool.call(["sh", "-c", STUBBORN, str(named)])
        self.assertEqual([pid for pid in pids(named) if not gone(pid)], [])

    def test_the_command_is_named_without_the_account_change_around_it(self):
        argv = tool.runuser_as("guarden", "podman", "pull", "x=y")
        self.assertEqual(tool._asked(argv), "podman pull x=y")

    def test_a_guarden_told_to_stop_ends_its_command(self):
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number.name):
                named = self.root / number.name
                guarden = subprocess.Popen(
                    [sys.executable, "-c",
                     "import sys; from guarden import tool; tool.KILL_AFTER = 0.5\n"
                     "tool.run(['sh', '-c', sys.argv[1], sys.argv[2]])", STUBBORN, str(named)],
                    env={**os.environ, "PYTHONPATH": str(SRC)},
                )
                children = pids(named)
                guarden.send_signal(number)
                guarden.send_signal(number)
                self.assertEqual(guarden.wait(timeout=20), 128 + number)
                self.assertEqual([pid for pid in children if not gone(pid)], [])


    def test_a_command_that_is_just_starting_is_ended_too(self):
        for number, code in ((signal.SIGTERM, 128 + signal.SIGTERM),
                             (signal.SIGHUP, 128 + signal.SIGHUP),
                             (signal.SIGINT, -signal.SIGINT)):
            with self.subTest(signal=number.name):
                named = self.root / f"starting-{number.name}"
                guarden = subprocess.run(
                    [sys.executable, "-c",
                     "import os, subprocess, sys, time\n"
                     "from guarden import tool\n"
                     "tool.KILL_AFTER, start = 0.5, subprocess.Popen\n"
                     "named = sys.argv[2]\n"
                     "def told_meanwhile(*args, **kwargs):\n"
                     "    process = start(*args, **kwargs)\n"
                     "    while not (os.path.exists(named) and os.path.getsize(named)):\n"
                     "        time.sleep(0.01)\n"
                     "    os.kill(os.getpid(), int(sys.argv[3]))\n"
                     "    return process\n"
                     "subprocess.Popen = told_meanwhile\n"
                     "tool.run(['sh', '-c', sys.argv[1], sys.argv[2]])",
                     STUBBORN, str(named), str(int(number))],
                    env={**os.environ, "PYTHONPATH": str(SRC)},
                    timeout=60, check=False, capture_output=True,
                )
                self.assertEqual(guarden.returncode, code)
                self.assertEqual([pid for pid in pids(named) if not gone(pid)], [])


class LockedToolTest(unittest.TestCase):
    """The tool answers from a file with one line fewer at every run."""

    TOOL = 'read -r said < "$0"; sed -i 1d "$0"; echo "$said" >&2; [ "$said" = done ]'

    def left_after(self, *answers, wait):
        with tempfile.TemporaryDirectory() as directory:
            answered = Path(directory) / "answers"
            answered.write_text("\n".join(answers) + "\n")
            with mock.patch.multiple(hosttool, LOCKED_WAIT=wait, LOCKED_RETRY=0.01):
                result = hosttool.run("sh", "-c", self.TOOL, str(answered), locked="is locked")
            return result.err.strip(), len(answered.read_text().splitlines())

    def test_only_a_lock_is_waited_for_and_not_for_ever(self):
        self.assertEqual(self.left_after("is locked", "is locked", "done", wait=60), ("done", 0))
        self.assertEqual(self.left_after("no network", "done", wait=60), ("no network", 1))
        self.assertEqual(self.left_after("is locked", "done", wait=-1), ("is locked", 1))


class SoilFinishTest(unittest.TestCase):
    def test_a_system_manager_that_does_not_answer_is_a_warning(self):
        said = io.StringIO()
        with mock.patch.object(hosttool, "run", side_effect=errors.GuardenError("no answer")), \
             mock.patch.object(hostprep.ssh, "reload_poke_sshd") as sshd, \
             contextlib.redirect_stderr(said):
            hostprep._finish_install()
        self.assertIn("warning: systemctl daemon-reload did not succeed", said.getvalue())
        self.assertIn("no answer", said.getvalue())
        sshd.assert_called_once_with()


class BootTest(unittest.TestCase):
    def looks(self, *answers, wait=60):
        """How often soil asked for these answers of the system manager, and what it said."""
        said = io.StringIO()
        with mock.patch.object(hosttool, "run", side_effect=answers) as run, \
             mock.patch.object(hostprep, "BOOT_WAIT", wait), \
             mock.patch.object(time, "sleep"), contextlib.redirect_stderr(said):
            hostprep.wait_for_boot()
        return run.call_count, said.getvalue()

    def test_soil_waits_for_what_the_boot_still_starts_and_for_nothing_else(self):
        def jobs(text, code=0):
            return hosttool.Result((), code, text, "")

        firewall = "77 guarden-firewall.service start waiting\n"
        swap = "78 dev-zram0.swap restart running\n"
        other = "9 guarden-install.service start running\n10 guarden-hosts.path stop waiting\n"
        self.assertEqual(self.looks(jobs(firewall + other), jobs(swap), jobs(other)), (3, ""))
        self.assertEqual(self.looks(jobs("No jobs running.\n")), (1, ""))
        silent = errors.GuardenError("no answer")
        self.assertEqual(self.looks(silent, jobs("", 1), jobs("")), (3, ""))
        self.assertEqual(self.looks(jobs(firewall), wait=-1), (
            1, "warning: not started after -1 s of waiting: guarden-firewall.service\n"))


class StateFileTest(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name)

    def test_a_writer_that_dies_leaves_the_old_file_and_nothing_else(self):
        ranges = self.root / "ranges.conf"
        writers = {
            "ranges": (ranges, lambda: cfranges.main([])),
            "bytes": (self.root / "hosts", lambda: conf.write_file(
                self.root / "hosts", b"\xff new", 0o644)),
        }
        for name, (target, write) in writers.items():
            with self.subTest(writer=name), \
                 mock.patch.object(paths, "CLOUDFLARE_IPS", ranges), \
                 mock.patch.object(cfranges, "_fetch", return_value=["192.0.2.0/24"]):
                target.write_text("old")
                with mock.patch.object(os, "fsync", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        write()
                self.assertEqual(target.read_text(), "old")
                write()
                self.assertIn("new" if name != "ranges" else "192.0.2.0/24",
                              target.read_text(errors="replace"))
                self.assertEqual([entry.name for entry in self.root.iterdir()], [target.name])
                target.unlink()

    def test_owner_and_mode_are_set_on_the_open_file(self):
        target = self.root / "state"
        with mock.patch.object(os, "geteuid", return_value=0), \
             mock.patch.object(os, "fchown") as fchown, \
             mock.patch.object(os, "chown") as chown, \
             mock.patch.object(os, "chmod") as chmod:
            conf.write_file(target, "ours", 0o664, (0, 7))
        self.assertEqual(fchown.call_args.args[1:], (0, 7))
        self.assertEqual(target.stat().st_mode & 0o777, 0o664)
        chown.assert_not_called()
        chmod.assert_not_called()

    def test_a_link_in_the_place_of_a_state_file_is_replaced(self):
        outside, target = self.root / "outside", self.root / "state"
        outside.write_text("theirs")
        target.symlink_to(outside)
        conf.write_file(target, "ours", 0o640)
        self.assertEqual((outside.read_text(), target.read_text()), ("theirs", "ours"))
        self.assertFalse(target.is_symlink())

    def test_ssh_list_names_the_service_it_could_not_read(self):
        said = io.StringIO()
        with mock.patch.object(ssh.registry, "names", return_value=["shop-staging"]), \
             mock.patch.object(ssh.registry, "load",
                               side_effect=errors.GuardenError("the record is broken")), \
             contextlib.redirect_stderr(said):
            self.assertEqual(ssh.list_entries(), [])
        self.assertEqual(said.getvalue(), "warning: the ssh entries of shop-staging could not "
                                          "be read: the record is broken\n")


if __name__ == "__main__":
    unittest.main()
