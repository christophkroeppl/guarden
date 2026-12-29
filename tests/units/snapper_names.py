import tempfile
import unittest
from pathlib import Path
from unittest import mock

from guarden import errors, names, paths, snapper

OLD = "shop-preview-feature\\x2fy-data"
NEW = "shop-preview-feature+2fy-data"


def config(subvolume):
    return f'SUBVOLUME="{subvolume}"\nNUMBER_LIMIT="7"\n'


class SnapperNamesTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.configs = root / "configs"
        self.configs.mkdir()
        self.list = root / "snapper"
        self.ours = config(paths.SERVICES / "shop-preview/instances/feature\\x2fy/state/data")
        self.enterContext(mock.patch.object(paths, "SNAPPER_CONFIGS", self.configs))
        lists = (root / "absent", self.list)
        self.enterContext(mock.patch.object(paths, "SNAPPER_LISTS", lists))
        self.ended = self.enterContext(mock.patch.object(snapper, "_end_daemon"))

    def files(self):
        return sorted(path.name for path in self.configs.iterdir())

    def test_refs_get_distinct_names_without_a_backslash(self):
        refs = ["feature/x", "feature-x", "feature+2fx", "feature\\x2fx", "a b", "ä"]
        found = [
            paths.snapper_config("shop-preview", "data", names.systemd_escape(ref)) for ref in refs
        ]
        self.assertEqual(len(set(found)), len(refs))
        self.assertFalse([name for name in found if "\\" in name or " " in name])

    def test_an_old_name_is_replaced_in_the_directory_and_the_list(self):
        listings = {
            "forgotten": "root shop-staging-data",
            "still listed": f"root shop-staging-data {OLD}",
            "listed escaped": "root shop-staging-data " + OLD.replace("\\", "\\\\"),
            "cut off after the list": f"{NEW} root shop-staging-data",
        }
        for protects, listed in listings.items():
            with self.subTest(protects=protects):
                (self.configs / OLD).write_text(self.ours)
                self.list.write_text(f'# snapper\nSNAPPER_CONFIGS="{listed}"\nOTHER="1"\n')
                snapper.rename_escaped()
                self.assertEqual(self.files(), [NEW])
                self.assertEqual((self.configs / NEW).read_text(), self.ours)
                self.assertEqual(
                    self.list.read_text(),
                    f'# snapper\nSNAPPER_CONFIGS="{NEW} root shop-staging-data"\nOTHER="1"\n',
                )
        self.assertEqual(self.ended.call_count, len(listings))

    def test_other_configurations_are_left_alone(self):
        (self.configs / "root").write_text(config("/"))
        (self.configs / "own\\x2fname").write_text(config("/home"))
        (self.configs / "own\\x2fbytes").write_bytes(b"\xff")
        (self.configs / "own\\x2fdirectory").mkdir()
        snapper.rename_escaped()
        self.assertEqual(
            self.files(),
            ["own\\x2fbytes", "own\\x2fdirectory", "own\\x2fname", "root"],
        )
        self.ended.assert_not_called()

    def test_a_run_cut_off_before_snapperd_ended_is_finished_by_the_next(self):
        (self.configs / OLD).write_text(self.ours)
        self.list.write_text('SNAPPER_CONFIGS="root"\n')
        self.ended.side_effect = [errors.GuardenError("still there"), None]
        with self.assertRaises(errors.GuardenError):
            snapper.rename_escaped()
        snapper.rename_escaped()
        self.assertEqual(self.ended.call_count, 2)
        self.assertEqual(self.files(), [NEW])
        self.assertEqual(self.list.read_text(), f'SNAPPER_CONFIGS="{NEW} root"\n')

    def test_the_list_keeps_what_guarden_does_not_own(self):
        (self.configs / OLD).write_text(self.ours)
        for listed in (r"root own\\x2fname my\ config", r"root own\x2fname"):
            with self.subTest(listed=listed):
                (self.configs / OLD).write_text(self.ours)
                self.list.write_text(f"SNAPPER_CONFIGS={listed}\n")
                snapper.rename_escaped()
                self.assertEqual(self.list.read_text(), f'SNAPPER_CONFIGS="{NEW} {listed}"\n')

    def test_without_the_list_line_the_old_file_stays(self):
        (self.configs / OLD).write_text(self.ours)
        self.list.write_text("# empty\n")
        with self.assertRaises(errors.GuardenError):
            snapper.rename_escaped()
        self.assertIn(OLD, self.files())


if __name__ == "__main__":
    unittest.main()
