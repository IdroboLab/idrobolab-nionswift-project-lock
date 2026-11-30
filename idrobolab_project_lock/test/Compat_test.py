# standard libraries
import unittest

# third party libraries
import pytest

# local libraries
from nion.swift import Application
from nion.swift.model import Profile


class TestRenameTripwireClass(unittest.TestCase):

    @pytest.mark.tripwire
    def test_installed_nionswift_has_no_rename_project_that_needs_a_wrapper(self) -> None:
        """A Swift that has Rename Project needs a wrapper of it here: the lock file is named after the project file."""
        self.assertFalse(hasattr(Application.Application, "rename_project"))
        self.assertFalse(hasattr(Profile.Profile, "rename_project"))
