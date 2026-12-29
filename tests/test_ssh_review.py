from __future__ import annotations

import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import ssh as ssh_mod


@contextmanager
def _noop_lock(*_names):
    yield


class SshLockAndReservedNamesTest(unittest.TestCase):
    def test_enable_refuses_root_user(self):
        with self.assertRaises(ssh_mod.errors.GuardenError) as ctx:
            ssh_mod._ensure_user("root", service="svc")
        self.assertIn("root", str(ctx.exception))

    def test_ensure_user_refuses_guarden_hose_and_service_own_user(self):
        for user, service in [("guarden", "svc"), ("hose", "svc"), ("mysvc", "mysvc")]:
            with self.subTest(user=user):
                with self.assertRaises(ssh_mod.errors.GuardenError) as ctx:
                    ssh_mod._ensure_user(user, service=service)
                self.assertIn(user, str(ctx.exception))

    def test_ensure_user_allows_existing_system_uid_account(self):
        with tempfile.TemporaryDirectory() as td:
            prefix = Path(td)
            ok = SimpleNamespace(ok=True, stdout="", stderr="")
            with mock.patch.object(
                ssh_mod.users, "passwd_entries", return_value={"hermes-exec": (993, 993)}
            ), \
                 mock.patch.object(ssh_mod, "_ensure_empty_home"), \
                 mock.patch.object(ssh_mod.paths, "PREFIX", prefix), \
                 mock.patch.object(ssh_mod.tool, "call", return_value=ok) as call:
                wanted = str(ssh_mod._ssh_shell_path("hermes-exec"))
                passwd = prefix / "etc" / "passwd"
                passwd.parent.mkdir(parents=True)
                passwd.write_text(f"hermes-exec:x:993:993::/var/empty:{wanted}\n")
                ssh_mod._ensure_user("hermes-exec", service="svc")
        call.assert_called_once_with(["passwd", "--lock", "hermes-exec"])

    def test_enable_takes_ssh_lock(self):
        entry = SimpleNamespace(user="alice", container="web", key="SSH_KEY", scope="tui",
                                container_user="")
        with mock.patch.object(ssh_mod, "entries", return_value=[entry]), \
             mock.patch.object(ssh_mod, "_ensure_user"), \
             mock.patch.object(ssh_mod, "_helper_content", return_value="#!/bin/sh\n"), \
             mock.patch.object(ssh_mod, "_write_if_changed", return_value=False), \
             mock.patch.object(ssh_mod, "_check_sudoers"), \
             mock.patch.object(ssh_mod, "_ssh_allow_command", return_value=False), \
             mock.patch.object(ssh_mod, "_reload_if"), \
             mock.patch.object(ssh_mod, "_sshd_config_path", return_value=Path("/tmp/nope-sshd")), \
             mock.patch.object(ssh_mod, "_user_file", return_value=Path("/tmp/nope-user")), \
             mock.patch.object(ssh_mod, "_key_file_owner", return_value=(0, 0)), \
             mock.patch.object(ssh_mod.conf, "lock", side_effect=_noop_lock) as lock:
            ssh_mod.enable(name="svc", container="web", user="alice")
        lock.assert_called_once_with("ssh")

    def test_disable_takes_ssh_lock(self):
        entry = SimpleNamespace(user="alice", container="web", key="SSH_KEY", scope="tui",
                                container_user="")
        with mock.patch.object(ssh_mod, "entries", return_value=[entry]), \
             mock.patch.object(ssh_mod, "_write_if_changed", return_value=False), \
             mock.patch.object(ssh_mod, "_ssh_allow_command", return_value=False), \
             mock.patch.object(ssh_mod, "_reload_if"), \
             mock.patch.object(ssh_mod, "_sshd_config_path", return_value=Path("/tmp/nope-sshd")), \
             mock.patch.object(ssh_mod, "_ssh_allow_path", return_value=Path("/tmp/nope-allow")), \
             mock.patch.object(ssh_mod, "_helper_path", return_value=Path("/tmp/nope-helper")), \
             mock.patch.object(ssh_mod, "_sudoers_path", return_value=Path("/tmp/nope-sudoers")), \
             mock.patch.object(ssh_mod, "_user_file", return_value=Path("/tmp/nope-user")), \
             mock.patch.object(ssh_mod.conf, "lock", side_effect=_noop_lock) as lock:
            ssh_mod.disable(name="svc", container="web", user="alice")
        lock.assert_called_once_with("ssh")

    def test_disable_without_enable_does_not_crash(self):
        entry = SimpleNamespace(user="alice", container="web", key="SSH_KEY", scope="tui",
                                container_user="")
        with mock.patch.object(ssh_mod, "entries", return_value=[entry]), \
             mock.patch.object(ssh_mod, "_write_if_changed", return_value=False), \
             mock.patch.object(ssh_mod, "_ssh_allow_command", return_value=False), \
             mock.patch.object(ssh_mod, "_reload_if"), \
             mock.patch.object(ssh_mod, "_sshd_config_path", return_value=Path("/tmp/nope-sshd")), \
             mock.patch.object(ssh_mod, "_ssh_allow_path", return_value=Path("/tmp/nope-allow")), \
             mock.patch.object(ssh_mod, "_helper_path", return_value=Path("/tmp/nope-helper")), \
             mock.patch.object(ssh_mod, "_sudoers_path", return_value=Path("/tmp/nope-sudoers")), \
             mock.patch.object(ssh_mod, "_user_file", return_value=Path("/tmp/nope-user")), \
             mock.patch.object(ssh_mod.conf, "lock", side_effect=_noop_lock):
            result = ssh_mod.disable(name="svc", container="web", user="alice")
        self.assertEqual(result, "disabled")


class SshDisableAndMatchBlockTest(unittest.TestCase):
    def test_match_block_omits_permit_user_environment_and_dropin_puts_it_global(self):
        block = ssh_mod._match_block("alice")
        self.assertNotIn("PermitUserEnvironment no", block)
        rendered = ssh_mod._render_dropin(block)
        self.assertTrue(rendered.startswith("PermitUserEnvironment no\n"))
        self.assertLess(
            rendered.index("PermitUserEnvironment no"),
            rendered.index("Match User alice"),
        )

    def test_render_dropin_drops_orphan_global_line_when_no_match_blocks(self):
        self.assertEqual(ssh_mod._render_dropin("PermitUserEnvironment no\n"), "")
        self.assertEqual(ssh_mod._render_dropin(""), "")

    def test_disable_twice_in_a_row_is_a_clean_noop(self):
        entry = SimpleNamespace(user="alice", container="web", key="SSH_KEY", scope="tui",
                                container_user="")
        with mock.patch.object(ssh_mod, "entries", return_value=[entry]), \
             mock.patch.object(ssh_mod, "_write_if_changed", return_value=False), \
             mock.patch.object(ssh_mod, "_ssh_allow_command", return_value=False), \
             mock.patch.object(ssh_mod, "_reload_if"), \
             mock.patch.object(ssh_mod, "_sshd_config_path", return_value=Path("/tmp/nope-sshd")), \
             mock.patch.object(ssh_mod, "_ssh_allow_path", return_value=Path("/tmp/nope-allow")), \
             mock.patch.object(ssh_mod, "_helper_path", return_value=Path("/tmp/nope-helper")), \
             mock.patch.object(ssh_mod, "_sudoers_path", return_value=Path("/tmp/nope-sudoers")), \
             mock.patch.object(ssh_mod, "_user_file", return_value=Path("/tmp/nope-user")), \
             mock.patch.object(ssh_mod.conf, "lock", side_effect=_noop_lock):
            first = ssh_mod.disable(name="svc", container="web", user="alice")
            second = ssh_mod.disable(name="svc", container="web", user="alice")
        self.assertEqual(first, "disabled")
        self.assertEqual(second, "disabled")


class SshCommandFormsTest(unittest.TestCase):
    def test_exec_forced_command_is_escaped_and_allow_is_unescaped(self):
        helper = Path("/usr/local/sbin/guarden-ssh-abc123-dispatch")
        forced = ssh_mod._forced_command(helper, "exec")
        allow = ssh_mod._allow_command(helper, "exec")
        self.assertEqual(
            forced,
            'restrict,command="sudo -n /usr/local/sbin/guarden-ssh-abc123-dispatch '
            '\\"$SSH_ORIGINAL_COMMAND\\""',
        )
        self.assertEqual(
            allow,
            'sudo -n /usr/local/sbin/guarden-ssh-abc123-dispatch "$SSH_ORIGINAL_COMMAND"',
        )

    def test_tui_forced_command_has_pty_and_no_original_command(self):
        helper = Path("/usr/local/sbin/guarden-ssh-abc123-dispatch")
        forced = ssh_mod._forced_command(helper, "tui")
        allow = ssh_mod._allow_command(helper, "tui")
        self.assertEqual(
            forced,
            'restrict,pty,command="sudo -n /usr/local/sbin/guarden-ssh-abc123-dispatch"',
        )
        self.assertEqual(allow, "sudo -n /usr/local/sbin/guarden-ssh-abc123-dispatch")
