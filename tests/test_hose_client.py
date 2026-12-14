"""The client command sshd exposes as SSH_ORIGINAL_COMMAND."""

from __future__ import annotations

import unittest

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


if __name__ == "__main__":
    unittest.main()
