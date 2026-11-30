# standard libraries
import importlib.metadata
import typing
import unittest

# third party libraries
import pytest

# local libraries
from nion.swift.model import FileStorageSystem

from idrobolab_project_lock import Patches


def get_rename_problem(storage_system_class: type, guarded: typing.Collection[str]) -> str | None:
    """A line telling that Swift has Rename Project and the plug-in does not guard it, or None."""
    if hasattr(storage_system_class, "rename_project") and "rename_project" not in guarded:
        return f"nionswift {importlib.metadata.version('nionswift')} has Rename Project: add the rename wrapper"
    return None


class TestRenameTripwireClass(unittest.TestCase):

    def test_rename_project_without_a_wrapper_is_reported(self) -> None:
        class WithRename:
            def rename_project(self) -> None:
                pass

        self.assertIn("has Rename Project: add the rename wrapper", get_rename_problem(WithRename, ()) or "")
        self.assertIsNone(get_rename_problem(WithRename, ("rename_project",)))
        self.assertIsNone(get_rename_problem(object, ()))

    @pytest.mark.tripwire
    def test_installed_nionswift_has_no_rename_project_that_the_plug_in_leaves_unguarded(self) -> None:
        self.assertIsNone(get_rename_problem(FileStorageSystem.FileProjectStorageSystem, Patches.GUARDED_FUNCTIONS))
