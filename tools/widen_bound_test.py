# standard libraries
import pathlib
import re
import tempfile
import unittest

# local libraries
import widen_bound

PYPROJECT = '[project]\nname = "x"\nversion = "1.0.3"\ndependencies = [\n    "nionswift >=16.18,<16.19",\n    "packaging",\n]\n'
CHANGES = "Changelog (x)\n=============\n\n1.0.0 (2026-12-01)\n------------------\n- First release.\n"


class TestWidenClass(unittest.TestCase):

    def test_release_past_the_bound_widens_to_the_next_minor(self) -> None:
        text, outcome = widen_bound.widen(PYPROJECT, "16.19.0")
        self.assertEqual("changed nionswift >=16.18,<16.19 -> nionswift >=16.18,<16.20", outcome)
        self.assertEqual(PYPROJECT.replace("<16.19", "<16.20"), text)
        self.assertIn("<16.22", widen_bound.widen(PYPROJECT, "16.21.7")[0])

    def test_release_inside_or_below_the_bound_changes_nothing(self) -> None:
        for version in ("16.18.0", "16.18.99", "16.17.0", "15.99.0"):
            with self.subTest(version=version):
                self.assertEqual((PYPROJECT, "unchanged"), widen_bound.widen(PYPROJECT, version))

    def test_new_major_is_reported_and_changes_nothing(self) -> None:
        self.assertEqual((PYPROJECT, "major"), widen_bound.widen(PYPROJECT, "17.0.0"))

    def test_bad_version_or_missing_dependency_raises(self) -> None:
        for version in ("16.19", "16.19.0rc1", "v16.19.0", "", "16.19.0; rm", "16.19.0\n"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                widen_bound.widen(PYPROJECT, version)
        with self.assertRaises(ValueError):
            widen_bound.widen('dependencies = ["nionswift"]', "16.19.0")

    def test_bump_patch_changes_only_the_version_line(self) -> None:
        text, version = widen_bound.bump_patch(PYPROJECT)
        self.assertEqual("1.0.4", version)
        self.assertEqual(PYPROJECT.replace('"1.0.3"', '"1.0.4"'), text)
        with self.assertRaises(ValueError):
            widen_bound.bump_patch('version = "1.0.0.dev0"')

    def test_changelog_entry_goes_first_in_nions_format(self) -> None:
        text = widen_bound.add_changelog_entry(CHANGES, "1.0.1", "2027-01-02", "16.19.0")
        self.assertEqual("Changelog (x)\n=============\n\n1.0.1 (2027-01-02)\n------------------\n- Support nionswift 16.19 (tested release 16.19.0).\n\n" + CHANGES.split("\n\n", 1)[1], text)
        with self.assertRaises(ValueError):
            widen_bound.add_changelog_entry("1.0.0 (x)\n", "1.0.1", "2027-01-02", "16.19.0")


class TestMainClass(unittest.TestCase):

    def setUp(self) -> None:
        self.__directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.__directory.cleanup)
        self.pyproject = pathlib.Path(self.__directory.name) / "pyproject.toml"
        self.changelog = pathlib.Path(self.__directory.name) / "CHANGES.rst"
        self.pyproject.write_text(PYPROJECT, "utf-8")
        self.changelog.write_text(CHANGES, "utf-8")

    def test_changed_rewrites_the_file_and_exits_zero(self) -> None:
        self.assertEqual(0, widen_bound.main(["16.19.2", "--pyproject", str(self.pyproject)]))
        self.assertEqual(PYPROJECT.replace("<16.19", "<16.20"), self.pyproject.read_text("utf-8"))
        self.assertEqual(CHANGES, self.changelog.read_text("utf-8"))

    def test_changed_with_a_changelog_bumps_the_patch_and_adds_the_entry(self) -> None:
        argv = ["16.19.2", "--pyproject", str(self.pyproject), "--changelog", str(self.changelog), "--date", "2027-01-02"]
        self.assertEqual(0, widen_bound.main(argv))
        self.assertEqual(PYPROJECT.replace("<16.19", "<16.20").replace("1.0.3", "1.0.4"), self.pyproject.read_text("utf-8"))
        self.assertIsNotNone(re.search(r"^1\.0\.4 \(2027-01-02\)\n-+\n- Support nionswift 16\.19 ", self.changelog.read_text("utf-8"), re.MULTILINE))

    def test_unchanged_and_major_write_nothing(self) -> None:
        for version, code in (("16.18.1", 0), ("17.0.0", 2)):
            with self.subTest(version=version):
                argv = [version, "--pyproject", str(self.pyproject), "--changelog", str(self.changelog), "--date", "2027-01-02"]
                self.assertEqual(code, widen_bound.main(argv))
                self.assertEqual(PYPROJECT, self.pyproject.read_text("utf-8"))
                self.assertEqual(CHANGES, self.changelog.read_text("utf-8"))

    def test_bad_version_exits_one_and_writes_nothing(self) -> None:
        self.assertEqual(1, widen_bound.main(["16.19", "--pyproject", str(self.pyproject)]))
        self.assertEqual(PYPROJECT, self.pyproject.read_text("utf-8"))
