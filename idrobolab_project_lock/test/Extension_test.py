# standard libraries
import json
import logging
import os
import pathlib
import tempfile
import typing
import unittest
import unittest.mock

# third party libraries
# None

# local libraries
from nion.swift.model import Profile
from nion.swift.model import Project
from nion.swift.test import TestContext
from nion.utils import Registry

from idrobolab_project_lock import Patches
from idrobolab_project_lock import ProjectLock
from idrobolab_project_lock.test import Patches_test
from nionswift_plugin.idrobolab_project_lock_ui import ProjectLockExtension


class FakeApplication:
    """The parts of Application that the notice uses."""

    def __init__(self) -> None:
        self.handlers: list[typing.Callable[[typing.Any], None]] = list()
        self.windows: list[typing.Any] = list()
        self.show_ok_dialog = unittest.mock.Mock()

    @property
    def menu_handlers(self) -> list[typing.Callable[[typing.Any], None]]:
        return list(self.handlers)

    def register_menu_handler(self, handler: typing.Callable[[typing.Any], None]) -> typing.Callable[[typing.Any], None]:
        assert handler not in self.handlers
        self.handlers.append(handler)
        for window in self.windows:
            handler(window)
        return handler

    def unregister_menu_handler(self, handler: typing.Callable[[typing.Any], None]) -> None:
        self.handlers.remove(handler)


class TestExtensionClass(unittest.TestCase):

    def setUp(self) -> None:
        patcher = unittest.mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in [key for key in os.environ if key.startswith("SLURM_")]:
            del os.environ[key]
        self.addCleanup(Patches.uninstall)
        Patches.uninstall()

    def test_loading_the_extension_installs_the_lock_and_closing_it_twice_restores_swift(self) -> None:
        original = Project.Project.__dict__["close"]
        extension = ProjectLockExtension(None)
        self.assertEqual("idrobolab.project_lock", extension.extension_id)
        self.assertIsNot(original, Project.Project.__dict__["close"])
        TestContext.begin_leaks()
        test_setup = TestContext.TestSetup()
        try:
            with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
                profile = profile_context.create_profile(add_project=False)
                profile.read_profile()
                app = test_setup.app
                app._set_profile_for_test(profile)
                index_path = Patches_test.write_project_index(pathlib.Path(directory_str))
                lock_path = Patches_test.get_lock_path(index_path)
                document_controller = app.open_project_window(profile.add_project_index(index_path, load=False))
                try:
                    self.assertEqual(os.getpid(), json.loads(lock_path.read_text("utf-8"))["pid"])
                finally:
                    document_controller.request_close()
                self.assertFalse(lock_path.exists())
        finally:
            test_setup = typing.cast(typing.Any, None)
            TestContext.end_leaks(self)
        extension.close()
        extension.close()
        self.assertIs(original, Project.Project.__dict__["close"])
        self.assertIs(Profile.ProjectReference.__dict__["load_project"], Profile.ProjectReference.load_project)

    def test_extension_that_cannot_install_tells_the_user_once_when_the_first_window_opens(self) -> None:
        application = FakeApplication()
        with unittest.mock.patch.object(Patches, "check_compatibility", return_value="nionswift 99.0.0 is outside the range"):
            with self.assertLogs("loader", logging.ERROR):
                extension = ProjectLockExtension(None)
        self.addCleanup(extension.close)
        Registry.register_component(application, {"application"})
        self.addCleanup(Registry.unregister_component, application)
        application.show_ok_dialog.assert_not_called()
        self.assertEqual(1, len(application.handlers))
        application.handlers[0](object())
        application.show_ok_dialog.assert_called_once()
        title, message = application.show_ok_dialog.call_args.args
        self.assertEqual("Project Lock Plug-in Inactive", title)
        self.assertEqual(["Project lock plug-in inactive.", "", "nionswift 99.0.0 is outside the range"], message.split("\n")[:3])
        self.assertEqual(list(), application.handlers)
        extension.close()  # the handler has unregistered itself
        extension.close()

    def test_notice_strips_controls_from_the_failure_but_keeps_markup_characters(self) -> None:
        application = FakeApplication()
        application.windows.append(object())
        with unittest.mock.patch.object(Patches, "check_compatibility", return_value="<b>target</b> & more\x1b[2J\nis missing"), self.assertLogs("loader", logging.ERROR):
            extension = ProjectLockExtension(None)
        self.addCleanup(extension.close)
        Registry.register_component(application, {"application"})
        self.addCleanup(Registry.unregister_component, application)
        lines = application.show_ok_dialog.call_args.args[1].split("\n")
        self.assertEqual(["Project lock plug-in inactive.", "", "<b>target</b> & more[2Jis missing"], lines[:3])

    def test_notice_shows_the_version_range_of_a_failure_intact(self) -> None:
        application = FakeApplication()
        application.windows.append(object())
        failure = "nionswift 16.19.0 is outside the range <16.19,>=16.18"
        with unittest.mock.patch.object(Patches, "check_compatibility", return_value=failure), self.assertLogs("loader", logging.ERROR):
            extension = ProjectLockExtension(None)
        self.addCleanup(extension.close)
        Registry.register_component(application, {"application"})
        self.addCleanup(Registry.unregister_component, application)
        message = application.show_ok_dialog.call_args.args[1]
        self.assertEqual(["Project lock plug-in inactive.", ""], message.split("\n")[:2])
        self.assertIn(failure, " ".join(message.split("\n")))
        self.assertTrue(all(len(line) <= ProjectLock.OK_DIALOG_CHARS for line in message.split("\n")))

    def test_notice_shows_at_once_for_a_window_that_is_already_open(self) -> None:
        application = FakeApplication()
        application.windows.append(object())
        with unittest.mock.patch.object(Patches, "check_compatibility", return_value="failed"), self.assertLogs("loader", logging.ERROR):
            extension = ProjectLockExtension(None)
        self.addCleanup(extension.close)
        Registry.register_component(application, {"application"})
        self.addCleanup(Registry.unregister_component, application)
        application.show_ok_dialog.assert_called_once()

    def test_closing_the_extension_before_a_window_opens_leaves_no_listener_or_handler(self) -> None:
        application = FakeApplication()
        with unittest.mock.patch.object(Patches, "check_compatibility", return_value="failed"), self.assertLogs("loader", logging.ERROR):
            extension = ProjectLockExtension(None)
        before = FakeApplication()
        Registry.register_component(before, {"application"})
        self.addCleanup(Registry.unregister_component, before)
        self.assertEqual(1, len(before.handlers))
        extension.close()
        self.assertEqual(list(), before.handlers)
        Registry.register_component(application, {"application"})
        self.addCleanup(Registry.unregister_component, application)
        self.assertEqual(list(), application.handlers)  # the listener is gone
        extension.close()

    def test_extension_that_cannot_install_installs_nothing(self) -> None:
        original = Project.Project.__dict__["close"]
        with unittest.mock.patch.object(Patches, "check_compatibility", return_value="failed"), self.assertLogs("loader", logging.ERROR):
            extension = ProjectLockExtension(None)
        extension.close()
        self.assertIs(original, Project.Project.__dict__["close"])
