"""One app whose preview cannot be removed does not keep the others."""

from __future__ import annotations

import contextlib
import io
import unittest
from types import SimpleNamespace
from unittest import mock

from guarden import errors, furrow, names


class ProjectDropTest(unittest.TestCase):
    def test_a_failed_removal_is_reported_and_the_rest_go(self) -> None:
        track = SimpleNamespace(name="preview", kind="instance")
        asked = names.resolve("shop-preview/x", [track], allow_default=False)
        records = {
            name: SimpleNamespace(project="shop", environment="preview", instances={"x": None})
            for name in ("shop-api-preview", "shop-web-preview")
        }

        def remove(verb, target, doing, *extra):
            service = target.partition("/")[0]
            if service == "shop-api-preview":
                raise errors.GuardenError("no", errors.HOST_NOT_AS_ASSUMED)
            records[service].instances.clear()

        with (
            mock.patch.object(furrow, "_require_granted_project"),
            mock.patch.object(furrow, "_entries_fresh", return_value=[]),
            mock.patch.object(furrow, "_sync_roots") as sync,
            mock.patch.object(furrow, "_weedr", side_effect=remove),
            mock.patch.object(furrow.conf, "lock", return_value=contextlib.nullcontext()),
            mock.patch.object(furrow.config_mod, "load",
                              return_value=SimpleNamespace(tracks=[track])),
            mock.patch.object(furrow.registry, "names", return_value=sorted(records)),
            mock.patch.object(furrow.registry, "load", side_effect=records.get),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = furrow._project_drop("shop", asked)
        self.assertEqual(code, 1)
        self.assertIn("dropped the instance x of shop-web-preview", out.getvalue())
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        sync.assert_called_once_with()
