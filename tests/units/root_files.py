"""Root works in trees a service can change: it follows no link and takes only its own files."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from temphost import ME, NOW, TempHost, answer, instance, record

from guarden import (
    builds,
    clone,
    compose,
    conf,
    edges,
    errors,
    exposure,
    firewall,
    furrow,
    gate,
    images,
    lineage,
    manifest,
    modules,
    names,
    overrides,
    paths,
    ports,
    projects,
    reconcile,
    registry,
    render,
    report,
    roots,
    runner,
    secretschema,
    service,
    servicetree,
    share,
    sourcetree,
    ssh,
    startgate,
    tcproute,
    units,
    unitsource,
    users,
    volumes,
    weedr,
    weedrparser,
)

SHOP = "shop-staging"
FOREIGN = (ME[0] + 1, ME[1])


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


class ServiceTreeTest(TempHost):
    def setUp(self) -> None:
        super().setUp()
        self.home = paths.service_home(SHOP)
        self.home.mkdir(parents=True)
        self.source = paths.STAGING / "source"
        self.put(self.source / "file", "new")
        self.outside = self.root / "outside"
        self.put(self.outside / "keep", "marker")
        self.put(self.outside / "sub" / "keep", "marker")
        self.before = self.state()
        self.addCleanup(lambda: self.assertEqual(self.state(), self.before))

    def state(self) -> list[tuple]:
        return [(str(path), path.lstat().st_mode, path.is_file() and path.read_text())
                for path in [self.outside, *sorted(self.outside.rglob("*"))]]

    def test_no_operation_follows_a_link(self) -> None:
        planted = self.home / "planted"
        planted.symlink_to(self.outside)
        below, keep, moved = planted / "sub", planted / "keep", self.home / "moved"
        rows = [
            (servicetree.make_directory, (below / "new", ME)),
            (servicetree.create_subvolume, (below, ME)),
            (servicetree.own, (below, ME, 0o700)),
            (servicetree.own_tree, (below, ME, 0o700)),
            (servicetree.write, (keep, "new", 0o600, ME)),
            (servicetree.link, (keep, "elsewhere", ME)),
            (servicetree.read, (keep,)),
            (servicetree.copy, (self.source, below, ME)),
            (servicetree.copy, (keep, self.home / "copied", ME)),
            (servicetree.is_directory, (below,)),
            (servicetree.names, (below,)),
            (servicetree.remove, (below,)),
            (servicetree.move, (below, moved)),
            (servicetree.make_directory, (planted, ME)),
            (servicetree.create_subvolume, (planted, ME)),
            (servicetree.own, (planted, ME, 0o700)),
            (servicetree.own_tree, (planted, ME, 0o700)),
            (servicetree.copy, (self.source, planted, ME)),
            (servicetree.names, (planted,)),
            (servicetree.move, (planted, moved)),
        ]
        for operation, args in rows:
            with self.subTest(operation=operation.__name__, path=args[0]), \
                 self.refused(errors.HOST_NOT_AS_ASSUMED, planted):
                operation(*args)
        with self.refused(errors.HOST_NOT_AS_ASSUMED, planted), servicetree.directory(below):
            self.fail("the block must not run")

    def test_a_link_is_replaced_or_removed_as_a_link(self) -> None:
        target = self.home / "target"
        for protects, act in (
            ("written over", lambda: servicetree.write(target, "new", 0o600, ME)),
            ("copied over", lambda: servicetree.copy(self.source / "file", target, ME)),
        ):
            with self.subTest(protects=protects):
                target.symlink_to(self.outside / "keep")
                act()
                self.assertFalse(target.is_symlink())
                self.assertEqual(target.read_text(), "new")
                target.unlink()
        tree = self.home / "tree"
        (tree / "deep").mkdir(parents=True)
        (tree / "deep" / "link").symlink_to(self.outside)
        target.symlink_to(self.outside)
        for path in (tree, target):
            self.assertTrue(servicetree.remove(path))
            self.assertFalse(os.path.lexists(path))

    def test_a_directory_swapped_while_root_works_is_not_followed(self) -> None:
        (self.home / "a" / "sub").mkdir(parents=True)
        self.put(self.home / "a" / "mine", "mine")
        swapped = self.home / "a"

        def swap() -> None:
            swapped.rename(self.home / "real")
            swapped.symlink_to(self.outside)

        walk = servicetree._walk(servicetree._hold(self.home), self.home, None)
        self.assertEqual(next(walk).path, swapped)
        with servicetree.directory(swapped) as held:
            swap()
            self.assertEqual(sorted(os.listdir(held)), ["mine", "sub"])
        with self.refused(errors.HOST_NOT_AS_ASSUMED, swapped):
            list(walk)

    def test_a_path_outside_the_known_trees_needs_the_caller_to_vouch(self) -> None:
        with self.refused(errors.HOST_NOT_AS_ASSUMED, self.outside):
            servicetree.write(self.outside / "new", "x", 0o600, ME)
        with self.refused(errors.HOST_NOT_AS_ASSUMED, self.outside):
            servicetree.copy(self.outside, self.home / "app", ME)
        servicetree.copy(self.outside, self.home / "app", ME, from_anywhere=True)
        self.assertEqual((self.home / "app" / "keep").read_text(), "marker")

    def test_a_hard_link_gives_away_no_file_from_outside_the_tree(self) -> None:
        elsewhere = self.put(self.home / "elsewhere", "theirs")
        elsewhere.chmod(0o644)
        os.link(elsewhere, self.home / "target")
        servicetree.write(self.home / "target", "new", 0o600, ME)
        self.assertEqual((elsewhere.read_text(), mode(elsewhere)), ("theirs", 0o644))

        planted = self.home / "tree" / "planted"
        planted.parent.mkdir()
        os.link(elsewhere, planted)
        with mock.patch.object(servicetree, "_give") as give, \
             self.refused(errors.HOST_NOT_AS_ASSUMED, planted):
            servicetree.own_tree(planted.parent, FOREIGN)
        give.assert_not_called()
        planted.unlink()
        self.put(planted.parent / "one", "ours")
        os.link(planted.parent / "one", planted)
        with mock.patch.object(servicetree, "_give") as give:
            servicetree.own_tree(planted.parent, FOREIGN)
        self.assertEqual(give.call_count, 3)
        os.link(self.put(planted.parent / "skipped" / "two", "ours"), planted.parent / "three")
        with mock.patch.object(servicetree, "_give") as give:
            servicetree.own_tree(planted.parent, FOREIGN, skip=lambda path: path.name == "skipped")
        self.assertEqual(give.call_count, 4)

    def test_a_copy_keeps_links_and_drops_setuid_and_devices(self) -> None:
        self.put(self.source / "docs" / "v1" / "page", "page")
        (self.source / "docs" / "latest").symlink_to("v1")
        (self.source / "dangling").symlink_to("/nowhere")
        os.mkfifo(self.source / "fifo")
        self.put(self.source / "skipped" / "file")
        for content in ("one", "two"):
            self.put(self.source / "tool", content).chmod(0o4755)
            servicetree.copy(self.source, self.home / "app", ME,
                             skip=lambda path: path == Path("skipped"), directory_mode=0o750)
            copied = self.home / "app"
            self.assertEqual(sorted(os.listdir(copied)), ["dangling", "docs", "file", "tool"])
            self.assertEqual((copied / "tool").read_text(), content)
            self.assertEqual((mode(copied / "tool"), mode(copied / "docs")), (0o755, 0o750))
            self.assertEqual(os.readlink(copied / "docs" / "latest"), "v1")
            self.assertEqual(os.readlink(copied / "dangling"), "/nowhere")

    def test_a_home_is_read_without_its_store_its_snapshots_and_its_logins(self) -> None:
        for name in (".local/share/containers/storage/secrets/data", ".config/systemd/user/x",
                     ".ssh/id", ".bashrc", ".docker/config.json", "state/.snapshots/1/file"):
            self.put(self.home / name, "theirs")
        for name in ("compose.yaml", "app/.bashrc", ".docker/build"):
            self.put(self.home / name, "ours")
        self.assertEqual(
            sorted(str(path.relative_to(self.home)) for path in sourcetree._tree_paths(self.home)
                   if path.is_file()), [".docker/build", "app/.bashrc", "compose.yaml"])
        before = sourcetree.source_hash(self.home)
        self.put(self.home / "state/.snapshots/2/file", "newer")
        self.assertEqual(sourcetree.source_hash(self.home), before)
        self.put(self.home / "compose.yaml", "changed")
        self.assertNotEqual(sourcetree.source_hash(self.home), before)

    def test_a_build_never_sees_the_store_whatever_the_source_ignores(self) -> None:
        self.put(self.home / ".dockerignore", "secret.txt\n")
        self.put(self.home / ".containerignore", "!.local\n")
        for _ in range(2):
            sourcetree.write_build_exclusions(self.home, ME)
            for name in (".dockerignore", ".containerignore"):
                lines = (self.home / name).read_text().splitlines()
                self.assertEqual(sorted(lines[:2]), ["!.local", "secret.txt"])
                self.assertEqual(
                    lines[2:], [sourcetree._BUILD_MARKER, *sourcetree._BUILD_EXCLUSIONS])
        self.assertTrue([one for one in sourcetree._BUILD_EXCLUSIONS if ".local/share" in one])

    def test_a_deploy_takes_the_ignore_file_a_build_wrote(self) -> None:
        def deploy(**files: str) -> None:
            tree = self.root / "tree"
            for name in sourcetree._BUILD_IGNORE_NAMES:
                (tree / name).unlink(missing_ok=True)
            for name, content in {"Containerfile": "FROM scratch\n", **files}.items():
                self.put(tree / name, content)
            sourcetree.copy_into_home(tree, SHOP, ME)

        def build() -> set[str]:
            sourcetree.write_build_exclusions(self.home, ME)
            return {line for name in sourcetree._BUILD_IGNORE_NAMES
                    for line in (self.home / name).read_text().splitlines()}

        always = {sourcetree._BUILD_MARKER, *sourcetree._BUILD_EXCLUSIONS}
        for shipped in sourcetree._BUILD_IGNORE_NAMES:
            with self.subTest(shipped=shipped):
                deploy(**{shipped: "old.txt\n"})
                self.assertEqual(build(), {"old.txt", *always})
                deploy(**{shipped: "new.txt\n"})
                self.assertEqual(build(), {"new.txt", *always})
                deploy()
                self.assertEqual(build(), always)
        deploy()
        self.put(self.home / ".containerignore", "the service's own\n")
        deploy()
        self.assertEqual((self.home / ".containerignore").read_text(), "the service's own\n")

    def test_the_manifest_of_a_track_is_the_installed_one_of_its_app(self) -> None:
        for app in ("", "apps/web"):
            with self.subTest(app=app):
                own = paths.app_root(self.home, app) / ".guarden"
                self.put(own / "service.yml", "project: shop\nstate: [base]\n")
                self.put(own / "service.production.yml", "project: shop\nstate: [other]\n")
                shop = record(SHOP, app=app)
                self.assertEqual(manifest.installed(shop).state, ["base"])
                for name in ("staging.service.yml", "service.staging.yml"):
                    self.put(own / name, f"project: shop\nstate: [{name[:7]}]\n")
                    self.assertEqual(manifest.installed(shop).state, [name[:7]])

    def test_a_home_holds_no_manifest_its_source_does_not_ship(self) -> None:
        tree, shipped = self.root / "tree", "apps/web/.guarden/staging.service.yml"
        self.put(tree / shipped, "project: shop\n")
        for listed in (None, set(), {manifest.MANIFEST_REL}):
            with self.subTest(listed=listed):
                paths.registry_source(SHOP).unlink(missing_ok=True)
                if listed is not None:
                    registry.save_source(SHOP, listed)
                for name in (".guarden/service.yml", "apps/web/.guarden/service.staging.yml",
                             "apps/web/.guarden/service.yml"):
                    self.put(self.home / name, "project: shop\nstate: [other]\n")
                sourcetree.copy_into_home(tree, SHOP, ME, was_app="apps/web")
                self.assertEqual(
                    [str(path.relative_to(self.home)) for path in self.home.rglob("*.yml")],
                    [shipped])

    def test_a_failed_write_leaves_no_temporary_file(self) -> None:
        taken = self.home / "taken"
        taken.mkdir()
        with self.refused(errors.HOST_NOT_AS_ASSUMED, taken):
            servicetree.write(taken, "text", 0o600, ME)
        self.assertEqual(os.listdir(self.home), ["taken"])

    def test_a_sealed_path_is_roots_until_the_block_ends(self) -> None:
        volume = self.home / "state"
        volume.mkdir()
        levels = [paths.service_tree(SHOP), self.home, volume]
        given = []

        def chown(handle: int, uid: int, _gid: int) -> None:
            given.append((os.path.realpath(f"/proc/self/fd/{handle}"), uid))

        with mock.patch.object(os, "geteuid", lambda: 0), \
             mock.patch.object(os, "fchown", chown), servicetree.sealed(volume):
            self.assertEqual(given, [(str(level), 0) for level in levels])
            given.clear()
        self.assertEqual(given, [(str(level), ME[0]) for level in reversed(levels)])

    def test_a_seal_that_cannot_be_undone_everywhere_is_undone_elsewhere(self) -> None:
        volume = self.home / "state"
        volume.mkdir()
        levels = [paths.service_tree(SHOP), self.home, volume]
        real = os.fchmod

        def fail_on_the_home(handle: int, wanted: int) -> None:
            if wanted == 0o700 and os.path.realpath(f"/proc/self/fd/{handle}") == str(self.home):
                raise PermissionError(1, "Operation not permitted")
            real(handle, wanted)

        before = len(os.listdir("/proc/self/fd"))
        for raised, expected in ((KeyError("the block's"), KeyError), (None, errors.GuardenError)):
            for level in levels:
                level.chmod(0o700)
            with self.subTest(expected=expected.__name__), \
                 mock.patch.object(os, "fchmod", fail_on_the_home), \
                 self.assertRaises(expected), servicetree.sealed(volume):
                if raised:
                    raise raised
            self.assertEqual([mode(level) for level in levels], [0o700, 0o710, 0o700])
            self.assertEqual(len(os.listdir("/proc/self/fd")), before)


class VolumeTest(TempHost):
    def setUp(self) -> None:
        super().setUp()
        self.tree = paths.service_tree(SHOP)
        paths.service_home(SHOP).mkdir(parents=True)
        registry.save(record(SHOP), ME)

    def test_a_grant_reaches_only_a_volume_that_is_there(self) -> None:
        self.put(self.root / "outside" / "data" / "victim")
        (self.tree / "bulk").symlink_to(self.root / "outside")
        with self.refused(errors.HOST_NOT_AS_ASSUMED, self.tree / "bulk", "symbolic link"):
            volumes.own_tree(self.tree / "bulk" / "data", FOREIGN)
        gone = self.tree / "state" / "gone"
        with self.refused(errors.HOST_NOT_AS_ASSUMED, gone):
            volumes.own_tree(gone, FOREIGN)

    def test_what_a_killed_removal_left_sealed_is_given_back(self) -> None:
        volume = paths.volume(SHOP, "state", "data")
        volume.mkdir(parents=True)
        for level in (self.tree, volume.parent, volume):
            level.chmod(0o710)
        with mock.patch.object(servicetree, "left_sealed",
                               return_value=[self.tree, volume.parent, volume]):
            volumes.delete_config(SHOP, "data", ME)
        self.assertEqual([mode(level) for level in (self.tree, volume.parent, volume)],
                         [0o700] * 3)
        self.assertFalse([one for one in self.commands if "delete-config" in one])

    def test_a_configuration_removed_while_this_one_waited_is_left_alone(self) -> None:
        paths.volume(SHOP, "state", "data").mkdir(parents=True)
        configured = self.put(paths.SNAPPER_CONFIGS / f"{SHOP}-data")
        real = conf.lock

        @contextlib.contextmanager
        def another_removal_was_first(*names):
            with real(*names):
                configured.unlink(missing_ok=True)
                yield

        with mock.patch.object(conf, "lock", another_removal_was_first):
            volumes.delete_config(SHOP, "data", ME)
        self.assertFalse([one for one in self.commands if "delete-config" in one])

    def test_a_volume_made_at_a_start_is_the_service_users(self) -> None:
        self.put(paths.service_home(SHOP) / manifest.MANIFEST_REL, "project: shop\nbulk: [cache]\n")
        held = registry.load(SHOP)
        held.owner_uid = held.owner_gid = 10001
        with mock.patch.object(volumes, "create_bulk") as made, \
             mock.patch.object(volumes, "retention_from"):
            service.ensure_volumes(SHOP, held, SimpleNamespace())
        self.assertEqual(made.call_args.args[:3], (SHOP, "cache", ME))

    def test_a_build_context_swapped_for_a_link_is_not_built(self) -> None:
        home, outside = paths.service_home(SHOP), self.root / "outside"
        for tree in (home, outside):
            self.put(tree / "app" / "Containerfile", "FROM scratch\n")
        entry = manifest.Build(container="web", dockerfile="Containerfile", context="app",
                               image="localhost/shop:latest")
        real = servicetree.copy

        def copy_then_swap(source, target, *args, **kwargs) -> None:
            real(source, target, *args, **kwargs)
            target.rename(home / "kept")
            target.symlink_to(outside)

        with mock.patch.object(servicetree, "copy", copy_then_swap), \
             self.refused(errors.HOST_NOT_AS_ASSUMED, "symbolic link"):
            builds._build_declared(
                home, home, SHOP, [entry], lambda _built: None, lambda _built: None, None)
        self.assertEqual(os.listdir(outside / "app"), ["Containerfile"])
        self.assertFalse([one for one in self.commands if "build" in one])


class SshTest(TempHost):
    def test_two_commands_never_edit_the_login_files_at_once(self) -> None:
        held = []

        def entries(*_args):
            held.append(self.locked("ssh"))
            return []

        with mock.patch.object(ssh, "entries", entries):
            for verb in (ssh.enable, ssh.disable):
                with contextlib.suppress(errors.GuardenError):
                    verb(name=SHOP, container="web", user="alice")
        self.assertEqual(held, [True, True])

    def test_an_account_that_is_already_there_is_locked_too(self) -> None:
        self.put(paths.PREFIX / "etc" / "passwd", "alice:x:990:990::/home/alice:/bin/bash\n")
        self.replace(users, "passwd_entries", lambda: {"alice": (990, 990)})
        ssh._ensure_user("alice", service=SHOP)
        self.assertEqual([argv[0] for argv in self.commands], ["usermod", "passwd"])
        self.assertEqual(self.commands[1], ["passwd", "--lock", "alice"])


class SshWithdrawalTest(TempHost):
    """What is on the host decides what is taken away, and a manifest what may stay."""

    KEY = "ssh-ed25519 AAAA"
    OWN = "ssh-ed25519 BBBB the-operator"
    OTHER = "blog-staging"

    def setUp(self) -> None:
        super().setUp()
        self.replace(ssh, "validate_key", lambda key: tuple(key.split()))
        for name in (SHOP, self.OTHER):
            registry.save(record(name, source_hash="built"), ME)
        self.replace(users, "passwd_entries", lambda: dict.fromkeys(
            (SHOP, self.OTHER, "alice", "bob"), ME))

    def declare(self, name: str, *entries: str) -> list[manifest.SshExposure]:
        text = "project: shop\n" + ("ssh:\n" if entries else "") + "".join(
            f"  - {{{entry}, key: SSH_KEY}}\n" for entry in entries)
        self.put(paths.service_home(name) / manifest.MANIFEST_REL, text)
        return ssh.entries(name)

    def expose(self, name: str, *entries: str) -> None:
        for entry in self.declare(name, *entries):
            where = {"name": name, "container": entry.container, "user": entry.user,
                     "scope": entry.scope}
            ssh.enable(**where)
            ssh.authorize(**where, key=self.KEY)

    def access(self, user: str = "alice") -> set[tuple[str, str, str]]:
        """The exposures a key of this user still reaches, in every file that carries one."""
        keys = ssh._user_file(user).read_text()
        allow = ssh._ssh_allow_path(user).read_text()
        found = set()
        for one in ssh._installed():
            places = [str(one.helper) in keys, str(one.helper) in allow, one.sudoers.exists()]
            self.assertEqual(len(set(places)), 1, places)
            if one.user == user and places[0]:
                found.add((one.service, one.container, one.scope))
        self.assertEqual(keys.count("guarden-ssh-"), len(found))
        self.assertEqual(allow.count("guarden-ssh-"), len(found))
        config = ssh._sshd_config_path().read_text()
        self.assertEqual(f"Match User {user}" in config, bool(found))
        return found

    def test_only_what_the_manifest_no_longer_declares_goes(self) -> None:
        first = "container: web, user: alice, scope: exec"
        for changed in ("container: api, user: alice, scope: exec",
                        "container: web, user: bob, scope: exec",
                        "container: web, user: alice, scope: tui",
                        "container: web, user: alice, scope: exec, container_user: app"):
            with self.subTest(changed=changed):
                self.expose(SHOP, first)
                self.assertEqual(ssh.withdraw_undeclared(SHOP, ssh.entries(SHOP)), [])
                self.assertEqual(self.access(), {(SHOP, "web", "exec")})
                said = ssh.withdraw_undeclared(SHOP, self.declare(SHOP, changed))
                self.assertEqual(len(said), 1)
                self.assertIn("alice", said[0])
                self.assertEqual(self.access(), set())

    def test_a_shared_user_keeps_the_other_service_and_the_operators_line(self) -> None:
        entry = "container: web, user: alice, scope: exec"
        self.expose(SHOP, entry)
        self.expose(self.OTHER, entry)
        keys = ssh._user_file("alice")
        self.put(keys, keys.read_text() + self.OWN + "\n")
        poke = self.put(ssh._user_file(ssh.HOSE_USER), ssh.forced_command("shop") + " " + self.KEY)
        before = poke.read_text()
        ssh.withdraw_undeclared(SHOP)
        self.assertEqual(self.access(), {(self.OTHER, "web", "exec")})
        ssh.withdraw_undeclared(self.OTHER)
        self.assertEqual(self.access(), set())
        self.assertEqual(keys.read_text(), self.OWN + "\n")
        self.assertEqual(poke.read_text(), before)

    def test_files_of_an_older_version_are_found(self) -> None:
        self.expose(SHOP, "container: web, user: alice, scope: tui")
        old = ssh._legacy_tui_helper_path(SHOP, "alice", "web")
        new = ssh._helper_path(SHOP, "alice", "web", "tui")
        for path in (ssh._user_file("alice"), ssh._ssh_allow_path("alice")):
            path.chmod(0o640)
            path.write_text(path.read_text().replace(str(new), str(old)))
        new.rename(old)
        ssh._sudoers_path(SHOP, "alice", "web", "tui").rename(
            ssh._legacy_tui_sudoers_path(SHOP, "alice", "web"))
        self.assertEqual(ssh.withdraw_undeclared(SHOP, ssh.entries(SHOP)), [])
        self.assertEqual(len(ssh.withdraw_undeclared(SHOP)), 1)
        self.assertEqual(self.access(), set())
        hermes = "container: web, user: alice, scope: exec, container_user: app"
        self.expose(SHOP, hermes)
        helper = ssh._helper_path(SHOP, "alice", "web", "exec")
        helper.write_text(
            f"#!/bin/sh\ncmd=$1\nexec env -i PATH=/bin runuser -u {SHOP} -- env PATH=/bin podman "
            f"exec --user hermes -e HOME=/opt/data -w /opt/data -i {SHOP}-web bash -c \"$cmd\"\n")
        self.assertEqual(ssh.withdraw_undeclared(SHOP, ssh.entries(SHOP)), [])
        self.assertEqual(len(ssh.withdraw_undeclared(SHOP)), 1)

    def test_an_operator_withdraws_whatever_the_manifest_says(self) -> None:
        entry = "container: web, user: alice, scope: exec"
        for broken in ("project: shop\n", "ssh: [", None):
            with self.subTest(manifest=broken):
                self.expose(SHOP, entry)
                path = paths.service_home(SHOP) / manifest.MANIFEST_REL
                path.unlink() if broken is None else path.write_text(broken)
                self.assertEqual(ssh.revoke(name=SHOP, scope="exec", key=self.KEY), "revoked")
                self.assertNotIn(self.KEY, ssh._user_file("alice").read_text())
                self.assertEqual(ssh.disable(name=SHOP, scope="exec"), "disabled")
                self.assertEqual(self.access(), set())
        self.declare(SHOP)
        with self.refused(errors.HOST_NOT_AS_ASSUMED, "no ssh exposure"):
            ssh.disable(name=SHOP, scope="exec")

    def test_disable_without_a_scope_takes_the_one_exposure_there_is(self) -> None:
        entry = "container: web, user: alice, scope: "
        disable = weedrparser.build_parser().parse_args(["ssh", "disable", "--name", SHOP])
        for scope in ("exec", "tui"):
            with self.subTest(scope=scope), contextlib.redirect_stdout(io.StringIO()):
                self.expose(SHOP, entry + scope)
                self.assertEqual(weedr._ssh_disable(disable), 0)
                self.assertEqual(self.access(), set())
        self.expose(SHOP, entry + "exec")
        self.declare(SHOP, entry + "exec", entry + "tui")
        self.assertEqual(ssh.disable(name=SHOP), "disabled")
        self.assertEqual(self.access(), set())
        self.expose(SHOP, entry + "exec", entry + "tui")
        with self.refused(errors.REJECTED_INPUT, "--scope", "exec or tui"):
            ssh.disable(name=SHOP)
        self.assertEqual(len(self.access()), 2)
        ssh.disable(name=SHOP, scope="tui")
        self.assertEqual(self.access(), {(SHOP, "web", "exec")})
        ssh.disable(name=SHOP)
        self.declare(SHOP)
        with self.refused(errors.HOST_NOT_AS_ASSUMED, "no ssh exposure"):
            ssh.disable(name=SHOP)

    def test_a_withdrawal_that_was_cut_off_is_finished_by_the_next(self) -> None:
        self.expose(SHOP, "container: web, user: alice, scope: exec")
        with mock.patch.object(ssh, "_remove_match_block", side_effect=OSError(28, "full")), \
             self.assertRaises(OSError):
            ssh.withdraw_undeclared(SHOP)
        self.assertEqual(len(ssh.withdraw_undeclared(SHOP)), 1)
        self.assertEqual(self.access(), set())

    def test_an_install_takes_what_a_removed_service_left(self) -> None:
        entry = "container: web, user: alice, scope: exec"
        self.expose(SHOP, entry)
        self.expose(self.OTHER, entry)
        item = ssh.leftover_item()
        self.assertTrue(item.holds())
        registry.save(record(self.OTHER, source_hash=None), ME)
        self.declare(self.OTHER)
        self.assertTrue(item.holds(), "an ingest that did not finish decides nothing")
        registry.delete(SHOP)
        self.assertIn(SHOP, item.what)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            item.converge()
        self.assertIn(f"withdrew the ssh access of alice to the container web of {SHOP}",
                      said.getvalue())
        self.assertTrue(item.holds())
        self.assertEqual(self.access(), {(self.OTHER, "web", "exec")})

    def test_an_sshd_that_refuses_a_reload_fails_no_deploy(self) -> None:
        self.expose(SHOP, "container: web, user: alice, scope: exec")
        refused = mock.patch.object(
            ssh, "_reload_if", side_effect=errors.GuardenError("sshd refused"))
        with refused, contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(len(ssh.withdraw_undeclared(SHOP)), 1)
        self.assertIn("sshd refused", said.getvalue())
        self.assertEqual(self.access(), set())


class StagingTest(TempHost):
    def test_a_staging_directory_is_made_right_and_a_link_is_not(self) -> None:
        self.put(paths.PROJECTS_TOML,
                 '[projects.shop]\nrepository = "example/shop"\n'
                 '[projects.shop.environments]\n"refs/heads/main" = ["production"]\n')
        self.replace(projects, "_staging_ids", lambda: ME)
        self.config()
        staging = projects.staging("shop")
        staging.mkdir(parents=True)
        staging.chmod(0o755)
        self.assertFalse(projects.staging_converged())
        self.assertFalse(projects.staging_dir_ready("shop"))
        projects.converge_staging()
        self.assertTrue(projects.staging_converged())
        self.assertEqual(mode(staging), projects.STAGING_MODE)
        outside = self.root / "outside"
        outside.mkdir()
        outside.chmod(0o755)
        staging.rmdir()
        staging.symlink_to(outside)
        self.assertFalse(projects.staging_converged())
        with self.refused(errors.HOST_NOT_AS_ASSUMED, staging):
            projects.converge_staging()
        self.assertEqual(mode(outside), 0o755)


class SnapshotTest(TempHost):
    CONFIG = "shop-staging-my-data"

    def answers(self, argv: list[str], stdin: str | None):
        if "create" in argv:
            self.numbers.append(max(self.numbers, default=0) + 1)
        if "list" in argv:
            return answer(json.dumps({self.CONFIG: [{"number": n} for n in self.numbers]}))
        return answer()

    def test_a_fork_takes_a_snapshot_when_it_already_has_the_newest(self) -> None:
        rows = [
            ("the seed is the newest", [3], (SHOP, "my-data", 3), 4),
            ("a newer one is there", [3, 5], (SHOP, "my-data", 3), 5),
            ("the seed is of another service", [3], ("blog-staging", "my-data", 3), 3),
            ("the seed is of another volume", [3], (SHOP, "other", 3), 3),
            ("no seed", [3], None, 3),
            ("no snapshot", [], None, 1),
        ]
        for protects, numbers, seed, wanted in rows:
            with self.subTest(protects=protects):
                self.numbers = list(numbers)
                held = seed and registry.Seed(
                    service=seed[0], volume=seed[1], number=seed[2])
                taken = lineage._newest_or_take(
                    self.CONFIG, held, SHOP, "my-data", "now", bool)
                self.assertEqual(taken, wanted)

    def test_a_pin_of_a_snapshot_that_is_gone_marks_no_other(self) -> None:
        self.numbers = [2]
        self.put(paths.SNAPPER_CONFIGS / self.CONFIG)
        wants = [SimpleNamespace(config=self.CONFIG, number=number, author="pin",
                                 snapshot=f"{SHOP}:my-data@{number}") for number in (3, 2)]
        states, _unread = reconcile._read_states([self.CONFIG])
        self.commands.clear()
        with contextlib.redirect_stderr(io.StringIO()) as said:
            lines = reconcile._add(wants, states)
        self.assertEqual(len(lines), 1)
        self.assertEqual([argv[-1] for argv in self.commands], ["2"])
        self.assertIn("holds no snapshot 3", said.getvalue())


class SchemaTest(TempHost):
    def setUp(self) -> None:
        super().setUp()
        self.home = paths.service_home(SHOP)
        self.schema = self.home / ".guarden" / ".env.schema"
        self.put(self.home / ".guarden" / "service.yml", "schema: .guarden/.env.schema\n")
        self.put(self.schema, "# @import(../.env.base)\n# ---\nA=\n")
        self.base = self.put(self.home / ".env.base", "B=\n")

    def staged(self) -> list[str]:
        with sourcetree.render_source(self.home, "staging") as staged:
            read = secretschema.read(staged / ".guarden" / ".env.schema")
            return [key.name for key in read.keys]

    def test_what_was_checked_is_what_is_staged(self) -> None:
        real = secretschema.sources

        def then_swapped(path: Path, root: Path) -> dict[Path, str]:
            read = real(path, root=root)
            self.base.unlink()
            self.base.symlink_to(self.put(self.root / "outside", "STOLEN=\n"))
            self.schema.write_text("CHANGED=\n")
            return read

        with mock.patch.object(secretschema, "sources", then_swapped):
            self.assertEqual(self.staged(), ["B", "A"])

    def test_a_dead_runs_staging_is_taken_and_a_live_ones_is_not(self) -> None:
        parent = self.root / "render-source"
        mine, alive, other = (f"{pid}-x" for pid in (os.getpid(), 4242, 4243))
        for name in (mine, alive, other, "4244-x", f"{10 ** 30}-x", "old-layout"):
            self.put(parent / name / "file")
        self.put(parent / "stray")

        def kill(pid: int, _signal: int) -> None:
            if pid == 4243:
                raise PermissionError
            if pid != 4242:
                raise OverflowError if pid > 2 ** 31 else ProcessLookupError

        with mock.patch.object(sourcetree.os, "kill", kill):
            sourcetree._reap_staging(parent)
        self.assertEqual(sorted(os.listdir(parent)), sorted([mine, alive, other]))

    def test_root_reads_no_import_that_is_not_a_small_file_of_the_tree(self) -> None:
        self.put(self.home / "real" / ".env.base", "B=\n")
        (self.home / "linked").symlink_to("real")
        (self.home / ".env.link").symlink_to("real/.env.base")
        os.mkfifo(self.home / ".env.fifo")
        half = "#" * (secretschema.MAX_BYTES // 2) + "\n"
        self.put(self.home / ".env.one", half)
        self.put(self.home / ".env.two", half)
        many = "".join(f"# @import(../.env.{number})\n" for number in range(70))
        for number in range(70):
            self.put(self.home / f".env.{number}", "# @import(./.env.base)\n# ---\nB=\n")
        for protects, imports, word in (
            ("a linked directory of the tree itself", "# @import(../linked/.env.base)\n", "link"),
            ("a linked file", "# @import(../.env.link)\n", "link"),
            ("a FIFO is not waited for", "# @import(../.env.fifo)\n", "not a regular file"),
            ("a directory", "# @import(../real)\n", "not a regular file"),
            ("a control character", "# @import(../a\x1bb)\n", "control character"),
            ("all files share the limit", "# @import(../.env.one)\n# @import(../.env.two)\n",
             "larger than"),
            ("too many files", many, ""),
        ):
            with self.subTest(protects=protects):
                self.schema.write_text(imports + "# ---\nA=\n")
                for reader in (secretschema.read, secretschema.sources):
                    with self.refused(errors.REJECTED_INPUT, word):
                        reader(self.schema, root=self.home)

    def test_a_home_that_is_a_link_or_a_file_that_is_closed_is_no_empty_schema(self) -> None:
        with mock.patch.object(secretschema.os, "open", side_effect=PermissionError(13, "denied")):
            with self.refused(errors.REJECTED_INPUT, "denied"):
                secretschema.read(self.schema, root=self.home)
        self.home.rename(self.root / "elsewhere")
        self.home.symlink_to(self.root / "elsewhere")
        with self.refused(errors.REJECTED_INPUT, "link"):
            secretschema.read(self.schema, root=self.home)

    def test_a_linked_manifest_is_not_resolved_in_place(self) -> None:
        target = self.put(self.root / "target.yml", "routes:\n  - host: web.${domain}\n")
        planted = self.home / "service.yml"
        planted.symlink_to(target)
        with self.refused(errors.REJECTED_INPUT, "symbolic link"):
            sourcetree._resolve_manifest_domain(planted, "example.com")
        self.assertIn("${domain}", target.read_text())


class UnitTest(TempHost):
    """The preview `alpha` has the units of its own directory, named again for the service."""

    def setUp(self) -> None:
        super().setUp()
        self.podman = answer()
        self.have(record(SHOP), "alpha", "x-alpha")

    def answers(self, argv, stdin):
        if argv[0] == "systemctl" and "show" in argv:
            return answer("not-found")
        return self.podman if "ps" in argv else answer()

    def have(self, held: registry.Registry, *refs: str) -> None:
        held.instances = {ref: instance(ref) for ref in refs}
        registry.save(held, ME)

    def unit(self, name: str, ref: str | None = None) -> Path:
        return self.put(units.unit_dir(SHOP, ref) / f"{name}.container",
                        f"[Container]\nImage=x\nContainerName={SHOP}-{name}\n")

    def test_a_file_name_guarden_could_not_have_written_is_no_unit(self) -> None:
        home, odd = units.unit_dir(SHOP), ("-Hroot@elsewhere", "--help", ".hidden", "a b", "a\nb")
        for name in ("web", "web-feature\\x2fx", *odd):
            self.put(home / f"{name}.container", "[Container]\nSecret=TOKEN\n")
            self.put(home / f"{name}.pod")
            for suffix in (".path", ".service"):
                self.put(units.user_unit_dir(SHOP) / f"{name}{suffix}")
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            self.assertEqual(units.units_of(SHOP), ["web", "web-feature\\x2fx"])
            self.assertEqual(units.pods_of(SHOP), ["web", "web-feature\\x2fx"])
            self.assertEqual(gate.unit_requests(SHOP), ["TOKEN"])
            runner.stop_units(SHOP)
            runner.start_units(SHOP)
            units._stop_stale_unit(SHOP, "web.service")
        self.assertEqual(said.getvalue().count("'--help.container'"), 1)
        named = [argv for argv in self.commands if argv[0] == "systemctl"
                 and {"start", "stop", "is-active"} & set(argv)]
        self.assertIn("web-pod", [argv[-1] for argv in named])
        for argv in named:
            self.assertEqual(argv[-2], "--")
            self.assertRegex(argv[-1], r"\Aweb")
        self.assertTrue((home / "--help.container").exists())

    def test_what_a_manifest_does_not_carry_over_from_a_template_is_refused_or_said(self) -> None:
        template = unitsource.loads(
            "[Container]\nPublishPort=127.0.0.1:5432:5432/tcp\nPublishPort=80\nSecret=TOKEN\n"
            "Volume=old:/data\nVolume=/srv/x:/x\nVolume=/anonymous\n"
            "Mount=type=volume,source=mounted,destination=/m\nMount=type=tmpfs,destination=/t\n",
            Path("db.container"))
        asks = secretschema.loads("# @required\nTOKEN=\n", Path(".env.schema"))
        document = self.manifest("project: shop\n")
        port, *mounts = service._left_behind(SHOP, [template], {"db": 20000})
        self.assertIn("port 5432 is closed; the manifest publishes the container db at 20000", port)
        self.assertEqual([line.split("'")[1] for line in mounts], ["mounted", "old"])
        self.assertIn("no port of the container db",
                      service._left_behind(SHOP, [template], {})[0])
        self.assertEqual(len(service._left_behind(SHOP, [template], {"db": 5432})), 2)

        undeclared = secretschema.Schema(path=Path(".env.schema"))
        with self.refused(errors.REJECTED_INPUT, "secret TOKEN"):
            service._check_secrets(SHOP, [template], document, undeclared)
        self.assertEqual(service._check_secrets(SHOP, [template], document, asks), [])
        document.needs = [manifest.Edge(service="postgres", prefix="db", port=5432,
                                        auth="database", url=["TOKEN"])]
        reads = unitsource.loads("[Container]\nSecret=TOKEN,type=env\n", Path("db.container"))
        self.assertEqual(service._check_secrets(SHOP, [reads], document, undeclared), [])
        renamed = unitsource.loads("[Container]\nSecret=TOKEN,target=other\n", Path("db.container"))
        for unit in (reads, renamed):
            [said] = service._check_secrets(
                SHOP, [unit], self.manifest("project: shop\n"), asks)
            self.assertIn("is 'TOKEN,type=mount'", said)

    def test_a_unit_with_a_pod_and_a_podman_volume_is_not_a_rendered_one(self) -> None:
        for name, volume in (("web", "/srv/x"), ("db", "old")):
            self.put(paths.unit_dir(SHOP) / f"{name}.container",
                     f"[Container]\nPod=shop.pod\nVolume={volume}:/data\n")
        found = service._unrendered(SimpleNamespace(name=SHOP, escaped_ref=None))
        self.assertEqual([unit.stem() for unit in found], ["db"])

    def sweep(self, *rendered: str, ref: str | None = None) -> list[str]:
        self.commands.clear()
        held = registry.load(SHOP)
        stale = units._stale_units(
            SHOP, ref, held, {f"{name}.container" for name in rendered}, set())
        if stale[0]:
            units._sweep_stale_units(SHOP, ref, held, *stale, [])
        return [one[-1] for one in self.commands if "stop" in one]

    def test_a_sweep_takes_the_retired_unit_and_no_other_owners(self) -> None:
        for name in ("web", "retired"):
            self.unit(name)
            self.unit(name, "alpha")
            self.unit(f"{name}-alpha")
        self.unit("web", "x-alpha")
        others = [self.unit("web-x-alpha"), self.unit("worker-alpha"), self.unit("web")]
        dropin = self.put(paths.admin_dropin_dir(ME[0], "retired") / paths.KEEPID_DROPIN)
        self.assertEqual(self.sweep("web", "worker-alpha"), ["retired.service"])
        kept = [path.name for path in units.unit_dir(SHOP).glob("*.container")]
        self.assertEqual(sorted(kept), [
            "retired-alpha.container", "web-alpha.container", "web-x-alpha.container",
            "web.container", "worker-alpha.container"])
        self.assertFalse(dropin.exists())
        self.assertEqual(self.sweep("web", ref="alpha"), ["retired-alpha.service"])
        self.assertFalse((units.unit_dir(SHOP) / "retired-alpha.container").exists())
        self.assertFalse((units.unit_dir(SHOP, "alpha") / "retired.container").exists())
        for path in others:
            self.assertTrue(path.exists(), path)

    def test_a_previews_dropped_unit_is_not_the_mirror_of_another_preview(self) -> None:
        self.unit("web", "x-alpha")
        self.unit("web-x", "alpha")
        mirror = self.unit("web-x-alpha")
        self.sweep("web", ref="alpha")
        self.assertTrue(mirror.exists())

    def test_a_sweep_that_cannot_ask_podman_says_so(self) -> None:
        self.unit("web")
        self.unit("retired")
        self.podman = answer(code=125, stderr="podman broken")
        with self.refused(errors.HOST_NOT_AS_ASSUMED, "podman could not list", "podman broken"):
            self.sweep("web")

    def test_a_preview_unit_that_would_take_a_service_units_name_is_refused(self) -> None:
        self.unit("web-alpha")
        with self.refused(errors.REJECTED_INPUT, "web-alpha", "web.container"):
            units._refuse_collisions(SHOP, "alpha", registry.load(SHOP), {"web.container"}, set())

    def test_an_install_that_cannot_write_every_file_changes_none(self) -> None:
        out, home = self.root / "out", paths.service_home(SHOP)
        for name, text in (("units/web.container", "new"), ("units/shop.pod", "new"),
                           ("config/etc/app.conf", "new"), ("shared/routes.toml", "new"),
                           (f"admin/shop.pod.d/{paths.KEEPID_DROPIN}", "new")):
            self.put(out / name, text)
        old = [self.put(units.unit_dir(SHOP) / "web.container", b"old\xff"),
               self.put(home / "etc/app.conf", "old"),
               self.put(paths.admin_dropin_dir(ME[0], "web") / paths.KEEPID_DROPIN, "old")]
        fresh = [units.unit_dir(SHOP) / "shop.pod", paths.SHARED / SHOP / "routes.toml",
                 paths.admin_pod_dropin_dir(ME[0], "shop") / paths.KEEPID_DROPIN]
        before = [path.read_bytes() for path in old]
        files = units._rendered_files(out, SHOP, None, registry.load(SHOP))
        full = units._File(self.root / "full", "new", mock.Mock(side_effect=OSError("full")))
        with self.assertRaisesRegex(OSError, "full"), \
             contextlib.redirect_stderr(io.StringIO()) as said:
            units._put_in_place([*files, full])
        self.assertEqual(said.getvalue(), "")
        self.assertEqual([path.read_bytes() for path in old], before)
        self.assertFalse([path for path in fresh if path.exists()])
        for number, file in enumerate(files):
            def written_then_interrupted(path, text, real=file.put) -> None:
                real(path, text)
                if text == "new":
                    raise KeyboardInterrupt

            cut_off = units._File(file.path, "new", written_then_interrupted)
            with self.subTest(interrupted=file.path), self.assertRaises(KeyboardInterrupt), \
                 contextlib.redirect_stderr(io.StringIO()) as said:
                units._put_in_place([*files[:number], cut_off])
            self.assertEqual([path.read_bytes() for path in old], before)
            self.assertFalse([path for path in fresh if path.exists()])
            self.assertEqual(said.getvalue(), "")
        units._put_in_place(files)
        self.assertEqual([path.read_text() for path in (*old[:2], *fresh)], ["new"] * 5)
        self.assertFalse(old[2].exists())
        self.put(old[1], b"x" * (servicetree.MAX_READ + 1))
        units._put_in_place(files)
        self.assertEqual(old[1].read_text(), "new")
        (out / f"admin/shop.pod.d/{paths.KEEPID_DROPIN}").unlink()
        units._put_in_place(units._rendered_files(out, SHOP, None, registry.load(SHOP)))
        self.assertEqual(fresh[2].read_text(), "new")

    def test_a_preview_does_not_ask_for_what_another_one_lacks(self) -> None:
        self.unit("web", "alpha").write_text("[Container]\nSecret=MINE\n")
        self.unit("web-alpha").write_text("[Container]\nSecret=MINE\n")
        self.unit("web-x-alpha").write_text("[Container]\nSecret=MISSING\n")
        self.assertEqual(gate.unit_requests(SHOP, "alpha"), ["MINE"])
        self.assertEqual(gate.unit_requests(SHOP), ["MINE", "MISSING"])

    def test_a_build_takes_away_the_names_nothing_needs(self) -> None:
        web = "localhost/shop:latest"
        installed, waits, refused, other, gone = (
            images.deploy_tag(web, ref, tree * 64)
            for ref, tree in (("alpha", "1"), ("alpha", "2"), ("alpha", "3"), ("x-alpha", "4"),
                              ("gone", "5")))
        self.put(units.unit_dir(SHOP, "alpha") / "web.container",
                 f"[Container]\nImage={installed}\n")
        tags = [web, installed, waits, refused, other, gone, "localhost/mine:1"]
        with mock.patch.object(images, "held", return_value=tags), \
             mock.patch.object(images, "in_containers", return_value=[waits]), \
             mock.patch.object(builds, "_drop_candidates") as dropped:
            builds._drop_leftover_tags(SHOP, None)
            dropped.assert_called_once_with(SHOP, [web, gone])
            alpha = images.deployment_key("alpha")
            builds._drop_leftover_tags(SHOP, alpha)
            dropped.assert_called_with(SHOP, [web, refused, gone])
            self.unit("web", "x-alpha").write_text(f"[Container]\nImage={web}\n")
            builds._drop_leftover_tags(SHOP, alpha)
            dropped.assert_called_with(SHOP, [refused, gone])

    def test_a_refused_start_unlinks_what_the_gate_stops(self) -> None:
        self.unit("web").write_text("[Container]\nSecret=MINE\n")
        self.put(paths.cred_blob(SHOP, "MINE"), "a placeholder")
        resolved = SimpleNamespace(name=SHOP, escaped_ref=None)
        finished = SimpleNamespace(source_hash="1", ingest="a")
        cut_off = SimpleNamespace(source_hash=None, ingest="a")
        for held, missing, unlinks in (
            (finished, "NEW", True), (cut_off, "NEW", False), (cut_off, "MINE", True),
            (None, "NEW", True),
        ):
            verdict = gate.Verdict(state=gate.BLOCKED, reason="no", unsatisfied=(missing,))
            record = SimpleNamespace(deployment=lambda _ref, held=held: held)
            with self.subTest(held=held, missing=missing), \
                 mock.patch.object(startgate, "_start_verdict", return_value=verdict), \
                 mock.patch.object(gate, "write"), \
                 mock.patch.object(runner, "autostart") as autostart:
                with self.assertRaisesRegex(errors.GuardenError, "cannot start"):
                    startgate.refuse_unstartable(resolved, record, NOW)
                self.assertEqual(autostart.called, unlinks)

    def test_a_url_nobody_can_compose_unlinks_the_unit_that_asks_for_it(self) -> None:
        self.unit("web").write_text("[Container]\nSecret=DB_URL\n")
        held = registry.load(SHOP)
        held.edges = {"db": {"as": "db", "auth": edges.AUTH_DATABASE}}
        held.urls = {"DB_URL": {"edge": "db", "database": "shop", "refs": [""]}}
        cut_off = SimpleNamespace(source_hash=None, ingest="a")
        resolved = SimpleNamespace(name=SHOP, escaped_ref=None, track=SimpleNamespace(gated=True))
        for planted, unlinks in ((False, True), (True, False)):
            if planted:
                self.put(paths.cred_blob(SHOP, "DB_URL"), "a url")
            with self.subTest(planted=planted), \
                 mock.patch.object(type(held), "deployment", return_value=cut_off), \
                 mock.patch.object(runner, "autostart") as autostart, \
                 self.refused(errors.HOST_NOT_AS_ASSUMED, "DB_PASSWORD"):
                startgate.refuse_unstartable(resolved, held, NOW, ["DB_PASSWORD", "DB_URL"])
            self.assertEqual(autostart.called, unlinks)

    def test_a_deploy_is_refused_for_what_only_its_new_units_ask_for(self) -> None:
        self.unit("web").write_text("[Container]\nImage=x\n")
        new = unitsource.decode(b"[Container]\nSecret=NEW\n", Path("web.container"))
        outcome = SimpleNamespace(builds=frozenset())
        for gated in (True, False):
            resolved = SimpleNamespace(
                name=SHOP, escaped_ref=None, track=SimpleNamespace(gated=gated))
            with self.subTest(gated=gated), contextlib.redirect_stderr(io.StringIO()):
                startgate.ready(resolved, NOW, None, outcome)
                with self.refused(errors.HOST_NOT_AS_ASSUMED, f"weedr secret set {SHOP} NEW"):
                    startgate.ready(resolved, NOW, {"web.container": new}, outcome)

    def test_an_install_that_builds_nothing_names_the_image_that_is_there(self) -> None:
        web, one, two = "localhost/shop:latest", "1" * 16, "2" * 64
        made = images.deploy_tag(web, None, two)
        resolved = SimpleNamespace(name=SHOP, escaped_ref=None)
        for installed, built, tree in (
            (images.deploy_tag(web, None, one), {web}, one), (web, {web}, None),
            ("docker.io/library/nginx:1", {web}, two), (None, {web}, two),
        ):
            if installed is None:
                (units.unit_dir(SHOP) / "web.container").unlink()
            else:
                self.unit("web").write_text(f"[Container]\nImage={installed}\n")
            for makes, held, wanted in (([], [], tree), ([made], [], tree), ([made], [made], two)):
                with mock.patch.object(images, "held", return_value=held):
                    self.assertEqual(
                        service._tree_of_images(resolved, built, frozenset(makes), two), wanted,
                        (installed, makes, held))

    def test_a_removed_preview_takes_guardens_drop_in_and_not_the_admins(self) -> None:
        self.unit("web", "alpha")
        mine = {name: self.put(paths.admin_dropin_dir(ME[0], name) / paths.KEEPID_DROPIN)
                for name in ("web-alpha", "web", "web-x-alpha")}
        admin = self.put(mine["web-alpha"].with_name("90-admin.conf"))
        units._drop_instance_admin_dropins(SHOP, "alpha")
        self.assertEqual([path.exists() for path in (*mine.values(), admin)],
                         [False, True, True, True])

    def test_a_registry_key_is_no_way_out_of_the_home(self) -> None:
        outside = str(self.root / "outside")
        refs = [outside, "../../../outside", "alpha"]
        dropins = {}
        for ref in (None, *refs):
            (paths.service_home(SHOP) / (ref or "")).mkdir(parents=True, exist_ok=True)
            dropins[ref] = self.put(
                units.unit_dir(SHOP, ref) / "web.container.d" / units.LEGACY_ORDER_DROPIN)
            dropins[ref].parent.chmod(0o755)
        changed = units.repair_unit_dirs(SHOP, ME, refs)
        self.assertEqual([mode(dropins[ref].parent) for ref in (outside, None, "alpha")],
                         [0o755, 0o700, 0o700])
        self.assertFalse([path for path in changed if "outside" in str(path)])
        self.assertEqual(units.drop_legacy_order(SHOP, refs), [dropins[None], dropins["alpha"]])
        self.assertTrue(dropins[outside].exists())

    def test_an_update_keeps_the_mounts_an_operator_granted(self) -> None:
        name = "cloudflared-production"
        retired, = units.RETIRED_MOUNTS[name]
        source = self.root / "module"
        self.put(source / ".guarden/quadlet/web.container",
                 "[Container]\nVolume=/var/lib/guarden/tunnel:/etc/cloudflared:ro\n")
        overrides.save(name, overrides.Overrides(mounts=["/opt/keep", retired]), ME)
        self.assertEqual(units.allow_mounts(source, name), ["/var/lib/guarden/tunnel"])
        self.assertEqual(overrides.load(name).mounts, ["/opt/keep", "/var/lib/guarden/tunnel"])

    def test_a_check_of_a_module_with_a_new_host_path_leaves_the_grant_to_the_install(self) -> None:
        name = "dash-staging"
        settings = self.config("dash")
        self.put(paths.MODULES / "dash/module.toml",
                 f'name = "dash"\n[[services]]\nservice = "{name}"\n')
        source = service.Source(kind="module", module="dash", service=name)
        self.put(source.directory() / ".guarden/service.yml",
                 "project: dash\nunits: .guarden/quadlet/\n")
        unit = self.put(source.directory() / ".guarden/quadlet/web.container",
                        "[Container]\nImage=x\nVolume=/srv/old:/old:ro\n")
        self.replace(users, "passwd_entries", lambda: {name: ME, units.GUARDEN_USER: ME})
        registry.save(record(name, installed_by="dash"), ME)
        overrides.save(name, overrides.Overrides(mounts=["/opt/keep", "/srv/old"]), ME)
        slot = names.resolve(name, list(settings.tracks), allow_default=False)

        def check() -> bool:
            before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
            outcome = service.create(slot, source, settings, NOW, check=True)
            after = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
            self.assertEqual(after, before)
            return outcome.converged

        self.assertTrue(check())
        unit.write_text(unit.read_text() + "Volume=/srv/new:/new:ro\n")
        self.assertFalse(check())
        registry.save(record(name, installed_by="dash", project="moved"), ME)
        self.assertFalse(check())
        self.answers = lambda argv, _stdin: answer(code=1) if "render" in argv else answer()
        with self.refused(errors.HOST_NOT_AS_ASSUMED, "loom exited 1"), \
             contextlib.redirect_stdout(io.StringIO()):
            units.install(source.directory(), name)
        self.assertEqual(overrides.load(name).mounts, ["/opt/keep", "/srv/new", "/srv/old"])


class BrokenFileTest(TempHost):
    """What cannot be read is named, and is never taken for a file that asks for nothing."""

    def requests(self, unit: str | bytes) -> list[str]:
        self.put(paths.unit_dir(SHOP) / "web.container", unit)
        return gate.unit_requests(SHOP)

    def test_a_unit_the_gate_cannot_read_is_no_unit_without_credentials(self) -> None:
        self.assertEqual(gate.unit_requests(SHOP), [])
        self.assertEqual(self.requests("[Container]\nSecret=TOKEN,type=mount\n"), ["TOKEN"])
        for unit in ("Secret=TOKEN,type=mount\n", b"[Container]\nSecret=TOKEN\xff\n"):
            with self.subTest(unit=unit), self.refused(errors.REJECTED_INPUT, "web.container"):
                self.requests(unit)
        linked = paths.unit_dir(SHOP) / "web.container"
        linked.unlink()
        linked.symlink_to(self.put(self.root / "shadow", "root:hash\n"))
        with self.refused(errors.HOST_NOT_AS_ASSUMED, "web.container") as caught:
            gate.unit_requests(SHOP)
        self.assertNotIn("hash", caught.message)
        linked.unlink()
        linked.mkdir()
        with self.refused(errors.HOST_NOT_AS_ASSUMED, "web.container"):
            gate.unit_requests(SHOP)
        linked.rmdir()
        self.assertEqual(gate.unit_requests(SHOP), [])

    def test_a_unit_that_cannot_be_read_ends_neither_the_list_nor_the_snapshots(self) -> None:
        shop = record(SHOP, volumes={"data": registry.Volume(name="data", kind="state")})
        registry.save(shop, ME)
        self.put(paths.unit_dir(SHOP) / "web.container", "Volume=data:/data\n")
        self.assertIn("web.container", report.build().services[0]["warnings"][-1])
        lines: list[str] = []
        with mock.patch.object(lineage, "_snapshot_volume", return_value="snapshotted"), \
             self.refused(errors.HOST_NOT_AS_ASSUMED, "web.container"):
            lineage.snapshot(shop, NOW, lines)
        self.assertEqual(lines, ["snapshotted"])
        self.put(paths.unit_dir(SHOP) / "web.container", "[Container]\nImage=x\n")
        with mock.patch.object(units, "INSTALLED_LIMIT", units.UNIT_COST), \
             self.refused(errors.HOST_NOT_AS_ASSUMED, "too many or too large"):
            units.installed(SHOP)

    def test_the_manifest_in_a_home_is_read_only_as_a_regular_file_inside_it(self) -> None:
        settings = self.config()
        shop = record(SHOP, ports_requested=[8080], route_hosts={"web": "web.example.com"},
                      route_destinations={"web": "edge"}, source_hash="x",
                      publication={"web": 20000})
        registry.save(shop, ME)
        path = paths.service_home(SHOP) / manifest.MANIFEST_REL
        path.parent.mkdir(parents=True)
        elsewhere = self.put(self.root / "elsewhere", "- [marker\n")
        readers = {
            "gate": lambda: gate.schema_for(shop),
            "edge": lambda: edges._serving(shop, 8080),
            "ports": lambda: ports.open_port(SHOP, "8080/tcp"),
            "tcp": lambda: tcproute._manifest_route(SHOP, "web"),
            "ssh": lambda: ssh.entries(SHOP),
            "scrub": lambda: clone._scrub_rule(SimpleNamespace(name=SHOP, record=shop)),
            "share": lambda: share.issue(SHOP, "a@example.com", "1h", settings, 0),
            "volumes": lambda: service.ensure_volumes(SHOP, shop, settings.track("staging")),
            "deploy": lambda: manifest.accept(path),
        }

        def everyone_refuses(code: int, *words: str) -> None:
            for name, reader in readers.items():
                with self.subTest(reader=name), self.refused(code, path, *words) as caught:
                    reader()
                self.assertNotIn("marker", caught.message)
            said = io.StringIO()
            with contextlib.redirect_stderr(said):
                self.assertEqual([one.manifest_fault for one in firewall._load_services()], [True])
            self.assertIn(str(path), said.getvalue())
            self.assertNotIn("marker", said.getvalue())

        for protects, put, word in (
            ("a link", lambda: path.symlink_to(elsewhere), "symbolic link"),
            ("a link to nothing", lambda: path.symlink_to(self.root / "gone"), "symbolic link"),
            ("a FIFO", lambda: os.mkfifo(path), "not a regular file"),
            ("a directory", path.mkdir, "not a regular file"),
            ("a file without end", lambda: self.put(path, "#" * (servicetree.MAX_READ + 1)),
             "larger than"),
        ):
            with self.subTest(protects=protects):
                put()
                everyone_refuses(errors.HOST_NOT_AS_ASSUMED, word)
                path.rmdir() if path.is_dir() else path.unlink()
        self.put(path, "routes: [\n")
        everyone_refuses(errors.REJECTED_INPUT, "not valid YAML")

        path.unlink()
        self.assertIsNone(manifest.installed(shop))
        self.assertEqual(gate.schema_for(shop).keys, ())
        self.assertEqual(ssh.entries(SHOP), [])
        self.assertFalse(firewall._load_services()[0].manifest_fault)

    def test_a_manifest_that_cannot_be_read_does_not_keep_a_service_public(self) -> None:
        settings = self.config(ingress='tunnel_domain = "example.com"')
        path = paths.service_home(SHOP) / manifest.MANIFEST_REL
        self.put(path.with_name("elsewhere"))
        path.symlink_to("elsewhere")
        self.replace(service, "claim_route_hosts",
                     lambda shop, _track, to, **_: shop.route_destinations.update(to))
        for destination, held in (("loopback", False), ("edge", True)):
            self.replace(exposure, "destinations", lambda *_args, to=destination: {"web": to})
            shop = record(SHOP, route_hosts={"web": "web.example.com"})
            with self.subTest(destination=destination):
                refusal = self.refused(errors.HOST_NOT_AS_ASSUMED, path)
                with refusal if held else contextlib.nullcontext():
                    weedr._save_exposure(settings, shop, settings.track("staging"), destination)
                self.assertEqual(registry.load(SHOP).exposure, "loopback")

    def test_what_a_home_or_the_staging_area_holds_is_read_only_as_a_regular_file(self) -> None:
        elsewhere = self.put(self.root / "elsewhere", "- [marker\n")
        for tree in (paths.service_home(SHOP), paths.STAGING / "shop" / "a1b2c3"):
            path = self.put(tree / "compose.yaml")
            path.unlink()
            path.symlink_to(elsewhere)
            for reader in (compose.document, unitsource.parse, manifest.read):
                with self.subTest(tree=tree, reader=reader.__module__), \
                     self.refused(errors.HOST_NOT_AS_ASSUMED, path, "symbolic link") as caught:
                    reader(path)
                self.assertNotIn("marker", caught.message)

    def test_a_deploy_does_not_take_an_older_verdict_for_a_gate_that_failed(self) -> None:
        self.answers = lambda _argv, _stdin: answer(code=1, stderr="error: web.container is a link")
        slot = SimpleNamespace(name=SHOP)
        registry.save(record(SHOP, gate={"state": "ready"}), ME)
        with self.refused(errors.HOST_NOT_AS_ASSUMED, "web.container"):
            furrow._gate(slot)
        registry.save(record(SHOP, gate={"state": "blocked", "reason": "TOKEN"}), ME)
        self.assertEqual(furrow._gate(slot), ("blocked", "TOKEN"))

    def test_a_broken_module_file_is_named_by_every_step_of_a_deploy_that_reads_it(self) -> None:
        settings = self.config("gate-traefik")
        self.put(modules.manifest_path("gate-traefik"), "name = \n")
        for step in (lambda: render.is_edge(SHOP), weedr._render_edge_units,
                     lambda: roots._entrypoints(settings)):
            with self.refused(errors.HOST_NOT_AS_ASSUMED, "gate-traefik/module.toml"):
                step()

    def test_a_module_is_not_half_removed_beside_a_broken_one(self) -> None:
        self.config("dash", "gate-traefik")
        self.put(modules.manifest_path("dash"),
                 'name = "dash"\n[[services]]\nservice = "dash-staging"\n')
        self.put(modules.manifest_path("gate-traefik"), "name = \n")
        registry.save(record("dash-staging", installed_by="dash"), ME)
        self.replace(service, "remove", lambda *_: self.fail("a service was removed"))
        with self.refused(errors.HOST_NOT_AS_ASSUMED, "gate-traefik/module.toml"):
            weedr._module_remove(SimpleNamespace(name="dash"))

    def test_a_broken_manifest_is_named_before_the_deploy_is_queued(self) -> None:
        tree = self.root / "tree"
        self.put(tree / ".guarden/service.yml", "units: compose.yaml\nboguskey: 1\n")
        with self.refused(errors.REJECTED_INPUT, "service.yml", "boguskey"):
            furrow._wants_build(tree, "staging")
        self.put(tree / ".guarden/service.staging.yml",
                 "units: compose.yaml\nbuild:\n  - {container: web, image: \"localhost/web:1\"}\n")
        self.assertTrue(furrow._wants_build(tree, "staging"))


if __name__ == "__main__":
    unittest.main()
