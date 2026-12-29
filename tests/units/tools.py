import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from guarden import conf, errors, hosttool, paths, tool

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

    def test_a_command_without_a_limit_stays_in_this_session(self):
        inner = tool.call(["sh", "-c", "ps -o sid= -p $$"], limit=None)
        self.assertEqual(int(inner.stdout), os.getsid(0))

    def test_soil_reads_a_hang_as_a_failed_tool(self):
        result = hosttool.run("sleep", "60", limit=1)
        self.assertFalse(result.ok)
        self.assertEqual(result.err, "sleep 60 did not answer within 1 s and was ended")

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
                self.assertEqual(guarden.wait(timeout=20), 128 + number)
                self.assertEqual([pid for pid in children if not gone(pid)], [])


if __name__ == "__main__":
    unittest.main()
