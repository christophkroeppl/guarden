"""A database edge waits for a server that is still starting, and only for that."""

import unittest
from types import SimpleNamespace
from unittest import mock

from guarden import edges, errors, tool


class ProvisionTest(unittest.TestCase):
    def provision(self, ready, version=(0, "170001\n", "")):
        """Provision against a server whose `pg_isready` answers `ready`, the last for ever."""
        asked, now = [], [0.0]
        answers = list(ready)

        def ask(_name, argv, stdin=None):
            asked.append(argv)
            code, out, err = 0, "", ""
            if "ps" in argv:
                out = "pg-db\n"
            elif "pg_isready" in argv:
                code = answers.pop(0) if len(answers) > 1 else answers[0]
            elif "SHOW server_version_num" in argv:
                code, out, err = version
            return tool.Result(tuple(argv), code, out, err)

        def sleep(seconds):
            now[0] += seconds

        wait = edges._wait_ready
        with mock.patch.object(edges.tool, "runuser_as", return_value=["podman"]), \
             mock.patch.object(edges, "_wait_ready", side_effect=lambda name, argv: wait(
                 name, argv, clock=lambda: now[0], sleep=sleep)), \
             mock.patch.object(edges, "_ask", side_effect=ask):
            try:
                self.warnings = edges.provision(
                    "app", SimpleNamespace(service="pg"), "db", "secret", (), 5433)
                failure = None
            except errors.GuardenError as exc:
                failure = exc
        return asked, now[0], failure

    def test_waits_for_the_port_before_it_asks_anything(self):
        asked, waited, failure = self.provision([2, 1, 0])
        self.assertIsNone(failure)
        self.assertEqual(self.warnings, [])
        self.assertEqual(waited, 2 * edges.READY_POLL)
        tools = [next(word for word in argv if word in ("ps", "pg_isready", "psql"))
                 for argv in asked]
        self.assertEqual(tools[:5], ["ps", "pg_isready", "pg_isready", "pg_isready", "psql"])
        self.assertEqual(asked[1][-4:], ["-h", "127.0.0.1", "-p", "5433"])

    def test_a_running_server_and_a_stopped_container_are_not_waited_for(self):
        for code in (0, 3, 125, 126, 127, 137):
            with self.subTest(code=code):
                self.assertEqual(self.provision([code])[1], 0)

    def test_a_server_that_stays_away_fails_with_its_own_reason(self):
        _, waited, failure = self.provision([2], (2, "", "psql: error: Connection refused\n"))
        self.assertEqual(waited, edges.READY_WAIT)
        self.assertEqual(failure.code, errors.HOST_NOT_AS_ASSUMED)
        self.assertEqual(
            failure.message,
            "pg-db: postgres did not answer its version: psql: error: Connection refused")

    def test_a_server_that_answers_only_inside_its_container_is_said(self):
        _, waited, failure = self.provision([2])
        self.assertIsNone(failure)
        self.assertEqual(waited, edges.READY_WAIT)
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("pg-db did not answer on port 5433 in 60 s", self.warnings[0])


if __name__ == "__main__":
    unittest.main()
