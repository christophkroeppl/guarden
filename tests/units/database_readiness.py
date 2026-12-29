import unittest
from types import SimpleNamespace
from unittest import mock

from guarden import edges, tool


def result(argv, returncode=1, stdout="", stderr=""):
    return tool.Result(tuple(argv), returncode, stdout, stderr)


class StartingUpTest(unittest.TestCase):
    def test_retryable_only_while_the_server_is_starting(self):
        rows = [
            (True, 'psql: error: connection to server at "127.0.0.1", port 5432 '
                   'failed: Connection refused'),
            (True, 'psql: error: connection to server on socket '
                   '"/var/run/postgresql/.s.PGSQL.5432" failed: No such file or directory'),
            (True, 'psql: error: connection to server at "127.0.0.1", port 5432 '
                   'failed: FATAL:  the database system is starting up'),
            (True, 'psql: error: connection to server on socket '
                   '"/var/run/postgresql/.s.PGSQL.5432" failed: '
                   'FATAL:  the database system is starting up'),
            (True, 'psql: error: connection to server at "127.0.0.1", port 5432 '
                   'failed: FATAL:  the database system is in recovery mode'),
            (True, 'psql: error: could not connect to server: Connection refused'),
            (False, 'psql: error: connection to server at "127.0.0.1", port 5432 '
                    'failed: FATAL:  password authentication failed for user "postgres"'),
            (False, 'psql: error: connection to server at "127.0.0.1", port 5432 '
                    'failed: FATAL:  no pg_hba.conf entry for host "127.0.0.1", '
                    'user "postgres", database "postgres", no encryption'),
            (False, 'psql: error: connection to server at "127.0.0.1", port 5432 '
                    'failed: FATAL:  database "postgres" does not exist'),
            (False, 'psql: error: connection to server at "127.0.0.1", port 5432 '
                    'failed: FATAL:  role "postgres" does not exist'),
            (False, 'Error: can only create exec sessions on running containers: '
                    'container state: exited'),
            (False, 'Error: no container with name or ID "pg" found: no such container'),
            (False, 'OCI runtime exec failed: exec failed: "psql": '
                    'executable file not found in $PATH'),
            (False, 'psql: error: connection to server at "127.0.0.1", port 5432 '
                    'failed: server closed the connection unexpectedly'),
            (False, 'ERROR:  permission denied for database postgres'),
            (False, ''),
        ]
        for expected, text in rows:
            with self.subTest(text=text):
                self.assertEqual(edges._starting_up(text), expected)


class CheckVersionWaitTest(unittest.TestCase):
    def test_refused_then_ready(self):
        answers = [
            result(["psql"], stderr='connection to server at "127.0.0.1", port 5432 '
                                    'failed: Connection refused'),
            result(["podman", "ps"], returncode=0, stdout="pg-db\n"),
            result(["psql"], returncode=0, stdout="170001\n"),
        ]
        slept = []
        with mock.patch.object(edges, "_ask", side_effect=answers) as asked:
            edges._check_version("pg-db", ["psql"], ["podman", "ps"],
                                 sleep=slept.append)
        self.assertEqual(len(asked.call_args_list), 3)
        self.assertEqual(len(slept), 1)

    def test_another_error_fails_at_once(self):
        answers = [
            result(["psql"], stderr='FATAL:  password authentication failed '
                                    'for user "postgres"'),
        ]
        clock = [0.0]
        with mock.patch.object(edges, "_ask", side_effect=answers) as asked, \
             self.assertRaises(Exception) as caught:
            edges._check_version("pg-db", ["psql"], ["podman", "ps"],
                                 clock=lambda: clock[0],
                                 sleep=lambda _: self.fail("slept"))
        self.assertEqual(len(asked.call_args_list), 1)
        self.assertIn("pg-db: postgres did not answer its version:",
                      str(caught.exception))
        self.assertNotIn("\n", str(caught.exception))

    def test_a_stopped_container_fails_at_once(self):
        answers = [
            result(["psql"], stderr='connection to server at "127.0.0.1", port 5432 '
                                    'failed: Connection refused'),
            result(["podman", "ps"], returncode=0, stdout=""),
        ]
        with mock.patch.object(edges, "_ask", side_effect=answers) as asked, \
             self.assertRaises(Exception) as caught:
            edges._check_version("pg-db", ["psql"], ["podman", "ps"],
                                 sleep=lambda _: self.fail("slept"))
        self.assertEqual(len(asked.call_args_list), 2)
        self.assertIn("pg-db: postgres did not answer its version:",
                      str(caught.exception))

    def test_the_deadline_gives_the_present_message(self):
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds

        def refused(*_args):
            return result(["psql"], stderr='psql: error: connection to server at '
                                           '"127.0.0.1", port 5432 failed: '
                                           'Connection refused\n')

        def listing(*_args):
            return result(["podman", "ps"], returncode=0, stdout="pg-db\n")

        state = {"psql": 0}

        def ask(_name, argv):
            if "ps" in argv:
                return listing()
            state["psql"] += 1
            return refused()

        with mock.patch.object(edges, "_ask", side_effect=ask), \
             self.assertRaises(Exception) as caught:
            edges._check_version("pg-db", ["psql"], ["podman", "ps"], wait=2.0,
                                 poll=1.0, clock=lambda: clock[0], sleep=sleep)
        self.assertGreater(state["psql"], 1)
        message = str(caught.exception)
        self.assertIn("pg-db: postgres did not answer its version: "
                      "psql: error: connection to server", message)
        self.assertNotIn("\n", message)


class ProvisionProbeTest(unittest.TestCase):
    def test_the_version_is_asked_over_tcp_not_the_socket(self):
        provider = SimpleNamespace(service="pg")
        asked = []

        def ask(_name, argv, stdin=None):
            asked.append(list(argv))
            if "ps" in argv:
                return result(argv, returncode=0, stdout="pg-db\n")
            if stdin is not None:
                return result(argv, returncode=0)
            if "SHOW server_version_num" in argv:
                return result(argv, returncode=0, stdout="170001\n")
            return result(argv, returncode=0)

        with mock.patch.object(edges.tool, "runuser_as", return_value=["podman"]), \
             mock.patch.object(edges, "_ask", side_effect=ask):
            warnings = edges.provision("app", provider, "db", "secret", port=5433)
        self.assertEqual(warnings, [])
        version = next(argv for argv in asked if "SHOW server_version_num" in argv)
        self.assertIn("-h", version)
        self.assertEqual(version[version.index("-h") + 1], "127.0.0.1")
        self.assertEqual(version[version.index("-p") + 1], "5433")
