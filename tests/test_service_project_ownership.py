"""A poke may not take over a service another project owns.

The collision is a name: project ``foo`` shipping an app directory ``bar``
deploys ``foo-bar-<environment>`` — the service of project ``foo-bar``.
Before the fix, ``service.create`` rewrote the victim record's project and
installed the pushing project's units under the victim's uid without ever
comparing the two.
"""

from __future__ import annotations

import contextlib
import io
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from guarden import errors, furrow, projects, service


class ForeignProjectTest(unittest.TestCase):
    def test_a_poke_over_another_projects_service_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            service.refuse_foreign_project("foo-bar-staging", "foo-bar", "foo", "foo")
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("foo-bar-staging", str(caught.exception))
        self.assertIn("'foo-bar'", str(caught.exception))
        self.assertIn("'foo'", str(caught.exception))

    def test_a_manifest_naming_the_victim_does_not_bypass_the_poke_project(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            service.refuse_foreign_project("foo-bar-staging", "foo-bar", "foo", "foo-bar")
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)

    def test_a_manifest_renaming_the_project_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            service.refuse_foreign_project("foo-staging", "foo", "foo", "renamed")
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)

    def test_the_owning_project_re_deploys(self) -> None:
        service.refuse_foreign_project("foo-staging", "foo", "foo", "foo")

    def test_first_ingest_and_an_empty_project_record_are_adopted(self) -> None:
        service.refuse_foreign_project("foo-staging", "", "foo", "foo", ["foo"])
        service.refuse_foreign_project("foo-staging", "foo", "", "foo")

    def test_an_operator_source_is_not_a_poke(self) -> None:
        service.refuse_foreign_project("pgexample-staging", "", "", "myapp")
        service.refuse_foreign_project("svc-staging", "other", "", "myapp")


class UnclaimedProjectTest(unittest.TestCase):
    def test_first_claim_by_the_shorter_project_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            service.refuse_foreign_project(
                "foo-bar-staging", "", "foo", "foo", ["foo", "foo-bar"]
            )
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("foo-bar-staging", str(caught.exception))
        self.assertIn("'foo-bar'", str(caught.exception))
        self.assertIn("'foo'", str(caught.exception))

    def test_first_claim_by_the_owning_project_is_allowed(self) -> None:
        service.refuse_foreign_project(
            "foo-bar-staging", "", "foo-bar", "foo-bar", ["foo", "foo-bar"]
        )

    def test_an_unrelated_app_of_the_shorter_project_is_allowed(self) -> None:
        service.refuse_foreign_project(
            "foo-baz-staging", "", "foo", "foo", ["foo", "foo-bar"]
        )

    def test_a_name_no_registered_project_prefixes_is_allowed(self) -> None:
        service.refuse_foreign_project("store-production", "", "myapp", "myapp", ["other"])

    def test_a_manifest_naming_another_project_is_refused_on_a_first_claim(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            service.refuse_foreign_project("foo-staging", "", "foo", "bar", ["foo"])
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("foo-staging", str(caught.exception))
        self.assertIn("'bar'", str(caught.exception))
        self.assertIn("'foo'", str(caught.exception))

    def test_a_manifest_naming_another_project_is_refused_with_no_owner(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            service.refuse_foreign_project("store-production", "", "myapp", "other", [])
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)

    def test_an_operated_service_stays_deployable_by_its_owner(self) -> None:
        service.refuse_foreign_project(
            "foo-bar-staging", "foo", "foo", "foo", ["foo", "foo-bar"]
        )

    def test_an_unreadable_projects_config_skips_only_the_prefix_rule(self) -> None:
        failure = errors.GuardenError("projects.toml is not valid TOML", errors.HOST_NOT_AS_ASSUMED)
        with mock.patch.object(service.projects, "load", side_effect=failure):
            service.refuse_foreign_project("foo-bar-staging", "", "foo", "foo")
            with self.assertRaises(errors.GuardenError) as caught:
                service.refuse_foreign_project("foo-staging", "", "foo", "bar")
            self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
            with self.assertRaises(errors.GuardenError) as caught:
                service.refuse_foreign_project("foo-bar-staging", "foo-bar", "foo", "foo")
            self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)


class FurrowRefusalTest(unittest.TestCase):
    def test_would_change_propagates_a_rejection(self) -> None:
        result = mock.Mock(returncode=2, stdout="", stderr="error: belongs elsewhere\n")
        with mock.patch.object(furrow.tool, "call", return_value=result):
            with mock.patch.object(furrow, "_root", return_value=["weedr"]):
                with self.assertRaises(errors.GuardenError) as caught:
                    furrow._would_change({"project": "foo", "sha": "9f2c1ab"}, "foo-staging")
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("belongs elsewhere", str(caught.exception))

    def test_a_refused_check_never_reaches_the_stop(self) -> None:
        resolved = SimpleNamespace(name="foo-staging", escaped_ref=None)
        weedr = mock.Mock()
        with (
            mock.patch.object(
                furrow.registry,
                "load",
                return_value=furrow.registry.Registry(
                    service="foo-staging", workload="foo", project="foo",
                    environment="staging", uid=990, created="",
                ),
            ),
            mock.patch.object(
                furrow,
                "_would_change",
                side_effect=errors.GuardenError("collides", errors.REJECTED_INPUT),
            ),
            mock.patch.object(furrow, "_weedr", weedr),
        ):
            with self.assertRaises(errors.GuardenError):
                furrow._sequence({}, resolved, "foo-staging")
        weedr.assert_not_called()

    def test_a_mutator_rejection_is_reported_as_one(self) -> None:
        result = mock.Mock(
            returncode=2, ok=False, stdout="", stderr="error: belongs elsewhere\n"
        )
        with mock.patch.object(furrow.tool, "call", return_value=result):
            with mock.patch.object(furrow, "_root", return_value=["weedr"]):
                with self.assertRaises(errors.GuardenError) as caught:
                    furrow._weedr("ingest", "foo-staging", "installing foo-staging")
        self.assertEqual(caught.exception.code, errors.REJECTED_INPUT)
        self.assertIn("exited 2", str(caught.exception))


class AmbiguousProjectTest(unittest.TestCase):
    def test_a_name_extending_an_existing_project_is_ambiguous(self) -> None:
        self.assertEqual(projects.ambiguous_with("foo-bar", ["foo", "other"]), ["foo"])

    def test_a_name_an_existing_project_extends_is_ambiguous(self) -> None:
        self.assertEqual(projects.ambiguous_with("foo", ["foo-bar"]), ["foo-bar"])

    def test_unrelated_names_are_not_ambiguous(self) -> None:
        self.assertEqual(projects.ambiguous_with("foo", ["bar", "foo"]), [])

    def test_the_longest_prefixing_project_owns_the_name(self) -> None:
        self.assertEqual(
            projects.owning_project("foo-bar-baz-staging", ["foo", "foo-bar", "other"]),
            "foo-bar",
        )

    def test_a_prefix_must_end_at_a_dash(self) -> None:
        self.assertEqual(
            projects.owning_project("foo-barista-staging", ["foo", "foo-bar"]), "foo"
        )

    def test_no_prefixing_project_owns_nothing(self) -> None:
        self.assertIsNone(projects.owning_project("store-production", ["myapp"]))

    def test_project_add_reports_an_unreadable_projects_config(self) -> None:
        outcome = projects.Project(
            name="foo-bar",
            repository="https://example.invalid/foo-bar.git",
            environments={"develop": ("staging",)},
            where=Path("/etc/guarden/projects.d/foo-bar.toml"),
        )
        failure = errors.GuardenError(
            "projects.toml is not valid TOML", errors.HOST_NOT_AS_ASSUMED
        )
        args = mock.Mock(
            name="foo-bar",
            repository="https://example.invalid/foo-bar.git",
            environments="develop=staging",
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(projects, "load", side_effect=failure):
            with mock.patch.object(projects, "add", return_value=outcome):
                with mock.patch.object(projects, "_config", return_value=mock.Mock()):
                    with contextlib.redirect_stdout(stdout):
                        with contextlib.redirect_stderr(stderr):
                            code = projects.do_add(args)
        self.assertEqual(code, 0)
        self.assertIn("added foo-bar", stdout.getvalue())
        self.assertIn("warning:", stderr.getvalue())
        self.assertIn("projects.toml is not valid TOML", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
