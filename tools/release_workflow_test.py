# standard libraries
import pathlib
import shutil
import subprocess
import tempfile
import unittest

WORKFLOW = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows" / "release.yml"


def changes_check_line() -> str:
    """The line of release.yml's check step that looks for the dated entry of VERSION in CHANGES.rst."""
    lines = [line.strip() for line in WORKFLOW.read_text().splitlines() if line.strip().startswith("grep -Eq") and "CHANGES.rst" in line]
    assert len(lines) == 1, lines
    return lines[0]


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class TestChangesEntryCheckClass(unittest.TestCase):

    def passes(self, version: str, changes: str) -> bool:
        with tempfile.TemporaryDirectory() as directory:
            (pathlib.Path(directory) / "CHANGES.rst").write_text(changes)
            return subprocess.run(["bash", "-c", f'VERSION="{version}"; {changes_check_line()}'], cwd=directory, capture_output=True).returncode == 0

    def test_entry_with_a_date_passes(self) -> None:
        self.assertTrue(self.passes("1.0.0", "Changelog\n=========\n\n1.0.1 (2026-12-02)\n------------------\n\n1.0.0 (2026-12-01)\n------------------\n- First.\n"))

    def test_entry_without_a_date_does_not_pass(self) -> None:
        for heading in ("1.0.0 (unreleased)", "1.0.0 (2026-12)", "1.0.0 (2026-12-01) draft", "1.0.0", "1.0.0 (20261201)"):
            with self.subTest(heading=heading):
                self.assertFalse(self.passes("1.0.0", f"{heading}\n-----\n"))

    def test_other_versions_do_not_pass(self) -> None:
        for heading in ("11.0.0 (2026-12-01)", "1x0y0 (2026-12-01)", "1.0.1 (2026-12-01)"):
            with self.subTest(heading=heading):
                self.assertFalse(self.passes("1.0.0", f"{heading}\n-----\n"))
