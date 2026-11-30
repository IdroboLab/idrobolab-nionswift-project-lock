"""Tests of the wrappers in a headless Swift (nion.swift.test.TestContext).

Derived in part from the tests of the lock-file patch to Nion Swift, nion-software/nionswift#2026 (Nion Software,
GPL-3.0-only). The launch and switch tests follow its Profile_test.py, with the dialog texts of this plug-in.
"""

# standard libraries
import contextlib
import importlib.metadata
import json
import logging
import os
import pathlib
import socket
import sys
import tempfile
import typing
import unittest
import unittest.mock
import uuid

# third party libraries
# None

# local libraries
from nion.swift import Application
from nion.swift.model import FileStorageSystem
from nion.swift.model import Profile
from nion.swift.model import Project
from nion.swift.test import TestContext
from nion.ui import TestUI

from idrobolab_project_lock import Patches
from idrobolab_project_lock import ProjectLock

FOREIGN_LOCK = {"user": "other", "host": "elsewhere", "pid": 1, "time": "2026-01-02T03:04:05+00:00", "lease_until": None}

_skip_unless_directory_can_be_made_read_only = unittest.skipIf(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0), "directory permissions are not enforced")


def press_ok_and_complete(*args: typing.Any, **kwargs: typing.Any) -> None:
    kwargs["completion_fn"]()


def press_ok_cancel_and_ok_complete(*args: typing.Any, **kwargs: typing.Any) -> None:
    kwargs["completion_fn"](True)


def press_ok_cancel_and_cancel_complete(*args: typing.Any, **kwargs: typing.Any) -> None:
    kwargs["completion_fn"](False)


def write_project_index(directory: pathlib.Path, name: str = "Project") -> pathlib.Path:
    index_path = directory / f"{name}.nsproj"
    index_path.write_text(json.dumps({"version": FileStorageSystem.PROJECT_VERSION, "uuid": str(uuid.uuid4()), "project_data_folders": [f"{name} Data"]}), "utf-8")
    return index_path


def get_lock_path(index_path: pathlib.Path) -> pathlib.Path:
    return ProjectLock.get_lock_path(index_path)


@contextlib.contextmanager
def read_only_directory(directory: pathlib.Path) -> typing.Iterator[None]:
    directory.chmod(0o555)
    try:
        yield
    finally:
        directory.chmod(0o755)


class PatchedSwiftTestCase(unittest.TestCase):
    """Runs each test with the wrappers installed in this process's Swift, outside any Slurm job."""

    def setUp(self) -> None:
        patcher = unittest.mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in [key for key in os.environ if key.startswith("SLURM_")]:
            del os.environ[key]
        self.addCleanup(Patches.uninstall)
        self.assertIsNone(Patches.install())
        TestContext.begin_leaks()
        self._test_setup = TestContext.TestSetup()

    def tearDown(self) -> None:
        self._test_setup = typing.cast(typing.Any, None)
        TestContext.end_leaks(self)


class TestProjectLockClass(PatchedSwiftTestCase):

    def __create_app(self, profile: Profile.Profile) -> Application.Application:
        app = Application.Application(TestUI.UserInterface(), set_global=False)
        app._set_profile_for_test(profile)
        app.initialize(load_plug_ins=False)
        app.show_choose_project_dialog = unittest.mock.Mock()  # type: ignore[method-assign]
        return app

    def __close_app(self, app: Application.Application) -> None:
        app._set_profile_for_test(None)
        app.exit()
        app.deinitialize()

    def __start(self, app: Application.Application, profile: Profile.Profile) -> None:
        with unittest.mock.patch.object(logging.getLogger("loader"), "setLevel"):  # start sets the level
            app.start(profile=profile)

    def test_opening_file_project_creates_lock_and_closing_window_removes_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            app = self._test_setup.app
            app._set_profile_for_test(profile)
            # the project name has a period, so that the lock name must extend, not replace, the suffix.
            index_path = write_project_index(pathlib.Path(directory_str), "My.Project")
            lock_path = get_lock_path(index_path)
            self.assertEqual("My.Project.nsproj.lock", lock_path.name)
            project_reference = profile.add_project_index(index_path, load=False)
            self.assertFalse(lock_path.exists())  # reading the project info does not lock
            document_controller = app.open_project_window(project_reference)
            try:
                lock = json.loads(lock_path.read_text("utf-8"))
                self.assertEqual({"user", "host", "pid", "time", "lease_until"}, set(lock.keys()))
                self.assertEqual(os.getpid(), lock["pid"])
                self.assertEqual(socket.gethostname(), lock["host"])
            finally:
                document_controller.request_close()
            self.assertFalse(lock_path.exists())

    def test_reading_project_info_and_uuid_leaves_no_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            project_reference = profile.add_project_index(index_path, load=False)
            project_reference.read_project_info(profile.profile_context)
            project_reference.read_project_uuid(profile.profile_context)
            self.assertFalse(get_lock_path(index_path).exists())

    def test_closing_project_leaves_lock_rewritten_by_another_instance(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            app = self._test_setup.app
            app._set_profile_for_test(profile)
            index_path = write_project_index(pathlib.Path(directory_str))
            lock_path = get_lock_path(index_path)
            document_controller = app.open_project_window(profile.add_project_index(index_path, load=False))
            try:
                self.assertTrue(lock_path.exists())
                lock_path.write_text(json.dumps(FOREIGN_LOCK), "utf-8")
            finally:
                document_controller.request_close()
            self.assertEqual(FOREIGN_LOCK, json.loads(lock_path.read_text("utf-8")))

    def test_closing_project_whose_lock_was_removed_does_not_fail(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            app = self._test_setup.app
            app._set_profile_for_test(profile)
            index_path = write_project_index(pathlib.Path(directory_str))
            document_controller = app.open_project_window(profile.add_project_index(index_path, load=False))
            try:
                get_lock_path(index_path).unlink()
            finally:
                document_controller.request_close()
            self.assertFalse(get_lock_path(index_path).exists())

    def test_switching_file_projects_moves_the_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            app = self.__create_app(profile)
            try:
                index_path_1 = write_project_index(pathlib.Path(directory_str), "One")
                index_path_2 = write_project_index(pathlib.Path(directory_str), "Two")
                project_reference_1 = profile.add_project_index(index_path_1, load=False)
                project_reference_2 = profile.add_project_index(index_path_2, load=False)
                app.switch_project_reference(project_reference_1)
                self.assertTrue(get_lock_path(index_path_1).exists())
                self.assertFalse(get_lock_path(index_path_2).exists())
                app.switch_project_reference(project_reference_2)
                self.assertFalse(get_lock_path(index_path_1).exists())
                self.assertTrue(get_lock_path(index_path_2).exists())
            finally:
                self.__close_app(app)
            self.assertFalse(get_lock_path(index_path_2).exists())

    def test_memory_projects_are_not_locked(self) -> None:
        with TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile()
            profile.read_profile()
            app = self._test_setup.app
            app._set_profile_for_test(profile)
            with unittest.mock.patch.object(ProjectLock.ProjectLock, "acquire") as acquire:
                app.open_project_window(profile.project_references[0]).request_close()
            acquire.assert_not_called()

    def test_launch_with_project_in_use_and_cancel_leaves_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            lock_path = get_lock_path(index_path)
            lock_path.write_text(json.dumps(FOREIGN_LOCK), "utf-8")
            project_reference = profile.add_project_index(index_path, load=False)
            profile.last_project_reference = project_reference.uuid
            app = self.__create_app(profile)
            try:
                app.show_ok_cancel_dialog = unittest.mock.Mock(side_effect=press_ok_cancel_and_cancel_complete)  # type: ignore[method-assign]
                self.__start(app, profile)
                app.show_ok_cancel_dialog.assert_called_once()  # type: ignore[attr-defined]
                self.assertEqual("Project In Use", app.show_ok_cancel_dialog.call_args.args[0])  # type: ignore[attr-defined]
                self.assertEqual("Open Anyway", app.show_ok_cancel_dialog.call_args.kwargs["ok_text"])  # type: ignore[attr-defined]
                message = app.show_ok_cancel_dialog.call_args.args[1]  # type: ignore[attr-defined]
                self.assertIn("other@elsewhere (pid 1) since 2026-01-02T03:04:05+00:00.", message)
                self.assertIn(str(index_path), message)
                self.assertTrue(message.endswith("(IdroboLab project-lock plug-in)"))
                app.show_choose_project_dialog.assert_called_once()  # type: ignore[attr-defined]
                self.assertEqual("unloaded", project_reference.project_state)
                self.assertEqual(0, len(app.windows))
                self.assertEqual(FOREIGN_LOCK, json.loads(lock_path.read_text("utf-8")))
            finally:
                self.__close_app(app)

    def test_launch_with_project_in_use_and_open_anyway_takes_lock_and_does_not_quit(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            lock_path = get_lock_path(index_path)
            lock_path.write_text(json.dumps(FOREIGN_LOCK), "utf-8")
            project_reference = profile.add_project_index(index_path, load=False)
            profile.last_project_reference = project_reference.uuid
            app = self.__create_app(profile)
            try:
                app.show_ok_cancel_dialog = unittest.mock.Mock(side_effect=press_ok_cancel_and_ok_complete)  # type: ignore[method-assign]
                request_quit = unittest.mock.Mock()
                app.ui.request_quit = request_quit  # type: ignore[method-assign]
                self.__start(app, profile)
                self.assertEqual(["Project In Use", "Open Project Anyway?"], [call.args[0] for call in app.show_ok_cancel_dialog.call_args_list])  # type: ignore[attr-defined]
                app.show_choose_project_dialog.assert_not_called()  # type: ignore[attr-defined]
                request_quit.assert_not_called()  # the prevent close state ends only after the window is open
                self.assertEqual("loaded", project_reference.project_state)
                self.assertEqual(1, len(app.windows))
                self.assertEqual(os.getpid(), json.loads(lock_path.read_text("utf-8"))["pid"])
            finally:
                self.__close_app(app)
            self.assertFalse(lock_path.exists())

    def test_launch_with_unreadable_lock_shows_question_marks(self) -> None:
        for lock_text in ("", "null", "[]"):
            with self.subTest(lock_text=lock_text):
                self.__launch_with_lock_text_shows_question_marks(lock_text)

    def __launch_with_lock_text_shows_question_marks(self, lock_text: str) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            get_lock_path(index_path).write_text(lock_text, "utf-8")
            project_reference = profile.add_project_index(index_path, load=False)
            profile.last_project_reference = project_reference.uuid
            app = self.__create_app(profile)
            try:
                app.show_ok_cancel_dialog = unittest.mock.Mock(side_effect=press_ok_cancel_and_cancel_complete)  # type: ignore[method-assign]
                self.__start(app, profile)
                self.assertIn("Lock held by ?@? (pid ?) since ?.", app.show_ok_cancel_dialog.call_args.args[1])  # type: ignore[attr-defined]
            finally:
                self.__close_app(app)

    def test_switch_to_project_in_use_and_cancel_closes_current_project_and_shows_choose_project(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile()
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            lock_path = get_lock_path(index_path)
            lock_path.write_text(json.dumps(FOREIGN_LOCK), "utf-8")
            project_reference = profile.add_project_index(index_path, load=False)
            app = self.__create_app(profile)
            try:
                app.show_ok_cancel_dialog = unittest.mock.Mock(side_effect=press_ok_cancel_and_cancel_complete)  # type: ignore[method-assign]
                app.open_project_window(profile.project_references[0])
                app.switch_project_reference(project_reference)
                app.show_ok_cancel_dialog.assert_called_once()  # type: ignore[attr-defined]
                app.show_choose_project_dialog.assert_called_once()  # type: ignore[attr-defined]
                self.assertEqual(["unloaded", "unloaded"], [project_reference.project_state for project_reference in profile.project_references])
                self.assertEqual(0, len(app.windows))
                self.assertEqual(FOREIGN_LOCK, json.loads(lock_path.read_text("utf-8")))
            finally:
                self.__close_app(app)

    def test_switch_to_project_in_use_and_open_anyway_takes_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile()
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            lock_path = get_lock_path(index_path)
            lock_path.write_text(json.dumps(FOREIGN_LOCK), "utf-8")
            project_reference = profile.add_project_index(index_path, load=False)
            app = self.__create_app(profile)
            try:
                app.show_ok_cancel_dialog = unittest.mock.Mock(side_effect=press_ok_cancel_and_ok_complete)  # type: ignore[method-assign]
                app.open_project_window(profile.project_references[0])
                app.switch_project_reference(project_reference)
                self.assertEqual(2, app.show_ok_cancel_dialog.call_count)  # type: ignore[attr-defined]
                app.show_choose_project_dialog.assert_not_called()  # type: ignore[attr-defined]
                self.assertEqual("loaded", project_reference.project_state)
                self.assertEqual(1, len(app.windows))
                self.assertEqual(os.getpid(), json.loads(lock_path.read_text("utf-8"))["pid"])
            finally:
                self.__close_app(app)
            self.assertFalse(lock_path.exists())

    def test_launch_with_project_in_use_and_open_anyway_then_cancel_in_confirmation_leaves_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            lock_path = get_lock_path(index_path)
            lock_path.write_text(json.dumps(FOREIGN_LOCK), "utf-8")
            project_reference = profile.add_project_index(index_path, load=False)
            profile.last_project_reference = project_reference.uuid
            app = self.__create_app(profile)
            try:
                answers = [True, False]
                app.show_ok_cancel_dialog = unittest.mock.Mock(side_effect=lambda *args, **kwargs: kwargs["completion_fn"](answers.pop(0)))  # type: ignore[method-assign]
                self.__start(app, profile)
                self.assertEqual(2, app.show_ok_cancel_dialog.call_count)  # type: ignore[attr-defined]
                app.show_choose_project_dialog.assert_called_once()  # type: ignore[attr-defined]
                self.assertEqual("unloaded", project_reference.project_state)
                self.assertEqual(0, len(app.windows))
                self.assertEqual(FOREIGN_LOCK, json.loads(lock_path.read_text("utf-8")))
            finally:
                self.__close_app(app)

    def test_confirmation_dialog_failing_to_show_exits_prevent_close_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            get_lock_path(index_path).write_text(json.dumps(FOREIGN_LOCK), "utf-8")
            project_reference = profile.add_project_index(index_path, load=False)
            app = self.__create_app(profile)
            try:
                # the first dialog completes later, as it does when the user clicks, so it does not show the second one inside its own call.
                completion_fns: list[typing.Callable[[bool], None]] = list()

                def show_dialog(*args: typing.Any, **kwargs: typing.Any) -> None:
                    if completion_fns:
                        raise RuntimeError("no dialog")
                    completion_fns.append(kwargs["completion_fn"])

                app.show_ok_cancel_dialog = unittest.mock.Mock(side_effect=show_dialog)  # type: ignore[method-assign]
                with unittest.mock.patch.object(app, "_exit_prevent_close_state", wraps=app._exit_prevent_close_state) as exit_prevent_close_state:
                    app.switch_project_reference(project_reference)
                    exit_prevent_close_state.assert_not_called()
                    with self.assertRaises(RuntimeError):
                        completion_fns[0](True)
                    exit_prevent_close_state.assert_called_once()
            finally:
                self.__close_app(app)

    def test_project_in_use_dialog_failing_to_show_exits_prevent_close_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            get_lock_path(index_path).write_text(json.dumps(FOREIGN_LOCK), "utf-8")
            project_reference = profile.add_project_index(index_path, load=False)
            app = self.__create_app(profile)
            try:
                app.show_ok_cancel_dialog = unittest.mock.Mock(side_effect=RuntimeError("no dialog"))  # type: ignore[method-assign]
                with unittest.mock.patch.object(app, "_exit_prevent_close_state", wraps=app._exit_prevent_close_state) as exit_prevent_close_state:
                    with self.assertRaises(RuntimeError):
                        app.switch_project_reference(project_reference)
                    exit_prevent_close_state.assert_called_once()
            finally:
                self.__close_app(app)

    def test_other_errors_while_opening_still_show_unable_to_open_project(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            project_reference = profile.add_project_index(index_path, load=False)
            app = self.__create_app(profile)
            try:
                app.show_ok_dialog = unittest.mock.Mock(side_effect=press_ok_and_complete)  # type: ignore[method-assign]
                app.show_ok_cancel_dialog = unittest.mock.Mock()  # type: ignore[method-assign]
                with unittest.mock.patch.object(Project.Project, "read_project", side_effect=RuntimeError("boom")):
                    app.switch_project_reference(project_reference)
                app.show_ok_dialog.assert_called_once()  # type: ignore[attr-defined]
                self.assertEqual("Unable to open project.", app.show_ok_dialog.call_args.args[1])  # type: ignore[attr-defined]
                app.show_ok_cancel_dialog.assert_not_called()  # type: ignore[attr-defined]
                app.show_choose_project_dialog.assert_called_once()  # type: ignore[attr-defined]
            finally:
                self.__close_app(app)

    def test_open_with_unreadable_index_leaves_no_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            app = self._test_setup.app
            app._set_profile_for_test(profile)
            index_path = write_project_index(pathlib.Path(directory_str))
            project_reference = profile.add_project_index(index_path, load=False)
            index_path.write_text("{", "utf-8")
            with self.assertRaises(Exception):
                app.open_project_window(project_reference)
            self.assertFalse(get_lock_path(index_path).exists())

    def test_failure_after_the_project_exists_keeps_the_lock_until_the_project_closes(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            app = self._test_setup.app
            app._set_profile_for_test(profile)
            index_path = write_project_index(pathlib.Path(directory_str))
            project_reference = profile.add_project_index(index_path, load=False)
            with unittest.mock.patch.object(Project.Project, "read_project", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    app.open_project_window(project_reference)
            self.assertIsNotNone(project_reference.project)
            self.assertTrue(get_lock_path(index_path).exists())
            project_reference.unload_project()
            self.assertFalse(get_lock_path(index_path).exists())

    def test_load_project_that_builds_no_project_leaves_no_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            project_reference = profile.add_project_index(index_path, load=False)
            with unittest.mock.patch.object(Profile.IndexProjectReference, "make_storage", return_value=None):
                profile.read_project(project_reference)
            self.assertIsNone(project_reference.project)
            self.assertFalse(get_lock_path(index_path).exists())

    def test_folder_project_reference_gets_no_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            project_reference = profile.add_project_folder(pathlib.Path(directory_str), load=False)
            self.assertNotIsInstance(project_reference, Profile.IndexProjectReference)
            with unittest.mock.patch.object(Profile.FolderProjectReference, "make_storage", return_value=None), unittest.mock.patch.object(ProjectLock.ProjectLock, "acquire") as acquire:
                profile.read_project(project_reference)
            acquire.assert_not_called()

    def test_lock_that_exists_raises_before_anything_is_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            get_lock_path(index_path).write_text(json.dumps(FOREIGN_LOCK), "utf-8")
            project_reference = profile.add_project_index(index_path, load=False)
            with unittest.mock.patch.object(Profile.IndexProjectReference, "make_storage") as make_storage:
                with self.assertRaises(ProjectLock.ProjectLockedError) as context:
                    profile.read_project(project_reference)
            make_storage.assert_not_called()
            self.assertIs(project_reference, context.exception.project_reference)
            self.assertEqual("other", context.exception.owner.user)
            self.assertEqual(1, len(str(context.exception).splitlines()))

    @_skip_unless_directory_can_be_made_read_only
    def test_project_in_read_only_directory_opens_without_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            directory = pathlib.Path(directory_str)
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            app = self._test_setup.app
            app._set_profile_for_test(profile)
            index_path = write_project_index(directory)
            project_reference = profile.add_project_index(index_path, load=False)
            app.open_project_window(project_reference).request_close()  # the index now holds the default data groups
            with read_only_directory(directory):
                with unittest.mock.patch.object(logging.getLogger("loader"), "warning") as warning:
                    document_controller = app.open_project_window(project_reference)
                try:
                    warning.assert_called_once()
                    self.assertIn("Project lock not created", warning.call_args.args[0])
                    self.assertEqual("loaded", project_reference.project_state)
                    self.assertFalse(get_lock_path(index_path).exists())
                finally:
                    document_controller.request_close()

    @_skip_unless_directory_can_be_made_read_only
    def test_open_anyway_when_lock_cannot_be_removed_shows_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            directory = pathlib.Path(directory_str)
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(directory)
            lock_path = get_lock_path(index_path)
            lock_path.write_text(json.dumps(FOREIGN_LOCK), "utf-8")
            project_reference = profile.add_project_index(index_path, load=False)
            profile.last_project_reference = project_reference.uuid
            app = self.__create_app(profile)
            try:
                app.show_ok_cancel_dialog = unittest.mock.Mock(side_effect=press_ok_cancel_and_ok_complete)  # type: ignore[method-assign]
                app.show_ok_dialog = unittest.mock.Mock(side_effect=press_ok_and_complete)  # type: ignore[method-assign]
                with read_only_directory(directory):
                    self.__start(app, profile)
                self.assertEqual(2, app.show_ok_cancel_dialog.call_count)  # type: ignore[attr-defined]
                app.show_ok_dialog.assert_called_once()  # type: ignore[attr-defined]
                self.assertIn(str(lock_path), app.show_ok_dialog.call_args.args[1])  # type: ignore[attr-defined]
                app.show_choose_project_dialog.assert_called_once()  # type: ignore[attr-defined]
                self.assertEqual("unloaded", project_reference.project_state)
                self.assertEqual(FOREIGN_LOCK, json.loads(lock_path.read_text("utf-8")))
            finally:
                self.__close_app(app)

    def test_launch_with_expired_lock_asks_once_and_takes_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory_str, TestContext.MemoryProfileContext() as profile_context:
            profile = profile_context.create_profile(add_project=False)
            profile.read_profile()
            index_path = write_project_index(pathlib.Path(directory_str))
            lock_path = get_lock_path(index_path)
            lock_path.write_text(json.dumps({**FOREIGN_LOCK, "lease_until": "2026-01-02T04:04:05+00:00"}), "utf-8")
            project_reference = profile.add_project_index(index_path, load=False)
            profile.last_project_reference = project_reference.uuid
            app = self.__create_app(profile)
            try:
                app.show_ok_cancel_dialog = unittest.mock.Mock(side_effect=press_ok_cancel_and_ok_complete)  # type: ignore[method-assign]
                self.__start(app, profile)
                self.assertEqual(["Project Lock Expired"], [call.args[0] for call in app.show_ok_cancel_dialog.call_args_list])  # type: ignore[attr-defined]
                self.assertEqual("loaded", project_reference.project_state)
                self.assertEqual(os.getpid(), json.loads(lock_path.read_text("utf-8"))["pid"])
            finally:
                self.__close_app(app)
            self.assertFalse(lock_path.exists())


class TestGuardClass(unittest.TestCase):

    def setUp(self) -> None:
        self.addCleanup(Patches.uninstall)
        Patches.uninstall()

    def originals(self) -> tuple[typing.Any, ...]:
        return (Profile.ProjectReference.__dict__["load_project"], Project.Project.__dict__["close"], Application.Application.__dict__["_Application__show_project_error_dialog"])

    def assertNothingInstalled(self, originals: tuple[typing.Any, ...]) -> None:
        self.assertEqual(originals, self.originals())

    def test_installed_nionswift_fits(self) -> None:
        self.assertIsNone(Patches.check_compatibility())

    def test_install_wraps_the_three_functions_and_uninstall_restores_them(self) -> None:
        originals = self.originals()
        self.assertIsNone(Patches.install())
        for original, wrapped in zip(originals, self.originals()):
            self.assertIsNot(original, wrapped)
        Patches.uninstall()
        self.assertNothingInstalled(originals)

    def test_the_wrapped_functions_are_the_three_that_are_documented(self) -> None:
        Patches.install()
        self.assertEqual(["_Application__show_project_error_dialog", "close", "load_project"], sorted(patch.name for patch in Patches._patches))

    def test_install_twice_wraps_once_and_uninstall_twice_is_harmless(self) -> None:
        originals = self.originals()
        self.assertIsNone(Patches.install())
        wrapped = self.originals()
        self.assertIsNone(Patches.install())
        self.assertEqual(wrapped, self.originals())
        Patches.uninstall()
        Patches.uninstall()
        self.assertNothingInstalled(originals)

    def test_uninstall_leaves_a_function_that_another_plug_in_wrapped_on_top(self) -> None:
        originals = self.originals()
        Patches.install()
        outer = lambda *args, **kwargs: None  # noqa: E731
        with unittest.mock.patch.object(Project.Project, "close", outer):
            Patches.uninstall()
            self.assertIs(outer, Project.Project.__dict__["close"])
        self.assertIs(originals[0], Profile.ProjectReference.__dict__["load_project"])
        self.assertIs(originals[2], Application.Application.__dict__["_Application__show_project_error_dialog"])

    def test_missing_target_installs_nothing_and_logs_one_stable_line(self) -> None:
        originals = self.originals()
        for entry in (("nion.swift.model.Profile", "ProjectReference.no_such_function", ()),
                      ("nion.swift.no_such_module", "Anything.at_all", ()),
                      ("nion.swift.model.Profile", "ProjectReference.load_project", ("no_such_parameter",)),
                      ("nion.swift.model.Profile", "ProjectReference.project", ("anything",))):
            with self.subTest(entry=entry), unittest.mock.patch.object(Patches, "REQUIRED", (*Patches.REQUIRED, entry)):
                with self.assertLogs("loader", logging.ERROR) as logs:
                    failure = Patches.install()
                assert failure
                self.assertIn(f"{entry[0]}.{entry[1]}", failure)
                self.assertEqual([f"ERROR:loader:Project lock plug-in inactive: {failure}"], logs.output)
                self.assertNothingInstalled(originals)

    def test_swift_without_the_path_of_a_project_reference_installs_nothing(self) -> None:
        with unittest.mock.patch.object(Profile.ProjectReference, "path"):
            del Profile.ProjectReference.path
            self.assertIn("nion.swift.model.Profile.ProjectReference.path is missing", Patches.check_compatibility() or "")

    def test_changed_target_that_lost_a_parameter_the_wrapper_reads_installs_nothing(self) -> None:
        originals = self.originals()

        def error_dialog_without_completion(self: typing.Any, title: str, message: str) -> None:
            pass

        with unittest.mock.patch.object(Application.Application, "_Application__show_project_error_dialog", error_dialog_without_completion):
            self.assertIn("has no parameter completion_fn", Patches.check_compatibility() or "")
            with self.assertLogs("loader", logging.ERROR):
                self.assertIsNotNone(Patches.install())
            self.assertIs(originals[0], Profile.ProjectReference.__dict__["load_project"])

    def test_target_that_is_not_callable_where_parameters_are_expected_fails(self) -> None:
        with unittest.mock.patch.object(Application.Application, "show_ok_cancel_dialog", 5):
            self.assertIn("has no parameter ok_text", Patches.check_compatibility() or "")

    def test_nionswift_outside_the_declared_range_installs_nothing(self) -> None:
        originals = self.originals()
        for version in ("16.19.0", "16.17.9", "17.0.0", "16.19.0.dev1"):
            with self.subTest(version=version), unittest.mock.patch("importlib.metadata.version", return_value=version):
                self.assertIn(f"nionswift {version} is outside the range", Patches.check_compatibility() or "")
                with self.assertLogs("loader", logging.ERROR):
                    self.assertIsNotNone(Patches.install())
                self.assertNothingInstalled(originals)

    def test_versions_inside_the_declared_range_pass(self) -> None:
        for version in ("16.18.0", "16.18.1", "16.18.12"):
            with self.subTest(version=version), unittest.mock.patch("importlib.metadata.version", return_value=version):
                self.assertIsNone(Patches.check_compatibility())

    def test_missing_metadata_of_the_plug_in_or_of_nionswift_installs_nothing(self) -> None:
        originals = self.originals()
        missing = importlib.metadata.PackageNotFoundError("idrobolab-nionswift-project-lock")
        for patches in ({"importlib.metadata.requires": dict(side_effect=missing)},
                        {"importlib.metadata.requires": dict(return_value=None)},
                        {"importlib.metadata.requires": dict(return_value=["packaging"])},
                        {"importlib.metadata.requires": dict(return_value=["not a requirement !!"])},
                        {"importlib.metadata.version": dict(side_effect=importlib.metadata.PackageNotFoundError("nionswift"))},
                        {"importlib.metadata.version": dict(return_value="not a version")}):
            with self.subTest(patches=patches), contextlib.ExitStack() as stack:
                for name, kwargs in patches.items():
                    stack.enter_context(unittest.mock.patch(name, **kwargs))
                self.assertIsNotNone(Patches.check_compatibility())
                with self.assertLogs("loader", logging.ERROR):
                    self.assertIsNotNone(Patches.install())
                self.assertNothingInstalled(originals)
