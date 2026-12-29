"""The client command sshd exposes as SSH_ORIGINAL_COMMAND."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import errors, hose


class ClientWordsTest(unittest.TestCase):
    def test_no_client_command_keeps_the_forced_words(self) -> None:
        self.assertEqual(hose._client_words([], ""), [])

    def test_the_client_command_is_read_when_the_forced_one_has_no_verb(self) -> None:
        self.assertEqual(
            hose._client_words([], "poke develop 9f2c1ab"),
            ["poke", "develop", "9f2c1ab"],
        )

    def test_a_forced_verb_is_not_overridden(self) -> None:
        self.assertEqual(
            hose._client_words(["check", "develop"], "poke develop 9f2c1ab"),
            ["check", "develop"],
        )

    def test_a_second_project_option_is_left_for_the_count_check(self) -> None:
        self.assertEqual(
            hose._client_words([], "--project other poke develop 9f2c1ab")[:2],
            ["--project", "other"],
        )

    def test_unbalanced_quotes_are_a_refusal(self) -> None:
        with self.assertRaises(errors.GuardenError):
            hose._client_words([], "poke 'unterminated")


class SudoRunAsTest(unittest.TestCase):
    def test_the_deploy_hop_names_the_guarden_user(self) -> None:
        result = SimpleNamespace(ok=True, returncode=0, stdout="", stderr="")
        with tempfile.TemporaryDirectory() as directory:
            furrow = Path(directory) / "furrow"
            furrow.touch()
            with mock.patch.object(hose.os, "geteuid", return_value=1000):
                with mock.patch.object(hose, "FURROW", furrow):
                    with mock.patch.object(hose.tool, "call", return_value=result) as call:
                        hose._sudo(["status"])
            call.assert_called_once_with(
                ["sudo", "-n", "-u", "guarden", str(furrow), "status"], limit=None
            )


if __name__ == "__main__":
    unittest.main()
