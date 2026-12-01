# standard libraries
import datetime
import json
import os
import pathlib
import tempfile
import types
import typing
import unittest
import unittest.mock

# third party libraries
# None

# local libraries
from idrobolab_project_lock import Dialogs
from idrobolab_project_lock import ProjectLock
from idrobolab_project_lock.test import ProjectLock_test

FOREIGN = ProjectLock_test.FOREIGN
SLURM_LOCK = ProjectLock_test.SLURM_LOCK


class FakeApplication:
    """The parts of Application that the dialogs call; dialogs wait for the test to answer them."""

    def __init__(self) -> None:
        self.calls: list[str] = list()
        self.dialogs: list[tuple[str, str, str | None, typing.Callable[[bool], None]]] = list()
        self.prevent_close_count = 0

    def show_ok_cancel_dialog(self, title: str, message: str, *, ok_text: str | None = None, completion_fn: typing.Callable[[bool], None]) -> None:
        self.calls.append(f"dialog {title}")
        self.dialogs.append((title, message, ok_text, completion_fn))

    def _enter_prevent_close_state(self) -> None:
        self.calls.append("enter")
        self.prevent_close_count += 1

    def _exit_prevent_close_state(self) -> None:
        self.calls.append("exit")
        self.prevent_close_count -= 1

    def switch_project_reference(self, project_reference: typing.Any) -> None:
        self.calls.append("switch")

    def show_choose_project_dialog(self) -> None:
        self.calls.append("choose")

    def answer(self, accept: bool) -> None:
        self.dialogs.pop(0)[3](accept)


class DialogTestCase(ProjectLock_test.SlurmTestCase):

    def setUp(self) -> None:
        super().setUp()
        self.__directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.__directory.cleanup)
        self.lock_path = pathlib.Path(self.__directory.name) / "P.nsproj.lock"
        self.reference: typing.Any = types.SimpleNamespace(path=pathlib.Path("/projects/P.nsproj"))
        self.app = FakeApplication()
        self.error_dialog = unittest.mock.Mock()
        sleep = unittest.mock.patch("time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def error_for(self, contents: typing.Mapping[str, typing.Any] | bytes) -> ProjectLock.ProjectLockedError:
        raw = contents if isinstance(contents, bytes) else json.dumps(contents).encode("utf-8")
        self.lock_path.write_bytes(raw)
        holder = ProjectLock.read_holder(self.lock_path)
        assert holder
        return ProjectLock.ProjectLockedError(self.lock_path, holder, self.reference)

    def message(self, contents: typing.Mapping[str, typing.Any] | bytes, *results: typing.Any) -> str:
        error = self.error_for(contents)
        with unittest.mock.patch("subprocess.run", ProjectLock_test.squeue_returning(*results or (ProjectLock_test.done(""),))):
            status = ProjectLock.check_holder(error.owner)
        return Dialogs.make_message(error, status)

    def show(self, contents: typing.Mapping[str, typing.Any] | bytes, completion_fn: typing.Callable[[], None] | None = None) -> None:
        Dialogs.show_lock_dialog(typing.cast(typing.Any, self.app), self.error_for(contents), completion_fn, self.error_dialog)


class TestMessageClass(DialogTestCase):

    def test_live_lock_message_has_fixed_first_line_then_holder_path_and_signature(self) -> None:
        message = self.message(FOREIGN)
        lines = message.split("\n")
        self.assertEqual("This project is in use. Opening it in two places at once can lose data.", lines[0])
        self.assertEqual("", lines[1])
        self.assertEqual("Lock held by other@elsewhere (pid 1) since 2026-01-02T03:04:05+00:00.", lines[2])
        self.assertEqual("Choose Open Anyway only if that instance is no longer running.", lines[3])
        self.assertEqual([str(self.reference.path), "(IdroboLab project-lock plug-in)"], lines[4:])

    def test_first_line_is_the_same_whatever_the_lock_says(self) -> None:
        for contents in (FOREIGN, SLURM_LOCK, {"user": "<b>x</b>", "host": "&amp;", "time": "<h1>"}, b"<html>", b""):
            with self.subTest(contents=contents):
                self.assertTrue(self.message(contents).startswith("This project is in use. Opening it in two places at once can lose data.\n"))

    def test_fields_of_the_lock_are_cleaned_and_capped(self) -> None:
        message = self.message({"user": "a<b>&c\nd\x1b[2J", "host": "h" * 100, "pid": 7, "time": "t\r\nu"})
        self.assertIn("Lock held by ab>cd[2J@" + "h" * 64 + " (pid 7) since tu.", message)
        for forbidden in ("<", "&", "\x1b", "\r"):
            self.assertNotIn(forbidden, message)

    def test_oversized_lock_is_shown_as_an_unknown_holder(self) -> None:
        message = self.message(json.dumps({**FOREIGN, "padding": "x" * 5000}).encode())
        self.assertIn("Lock held by ?@? (pid ?) since ?.", message)
        self.assertNotIn("other", message)

    def test_unreadable_locks_are_shown_as_an_unknown_holder(self) -> None:
        for raw in (b"", b"null", b"[]", b"{"):
            with self.subTest(raw=raw):
                self.assertIn("Lock held by ?@? (pid ?) since ?.", self.message(raw))

    def test_slurm_line_and_guidance_name_the_job(self) -> None:
        os.environ["SLURM_CLUSTER_NAME"] = "perlmutter"
        lease = ProjectLock_test.iso(datetime.timedelta(hours=1))
        message = self.message({**SLURM_LOCK, "lease_until": lease}, ProjectLock_test.done("RUNNING\n"))
        self.assertIn(f"Slurm job 123, Slurm reports RUNNING, expected to end {lease}\n", message)
        self.assertIn("On a cluster, check whether that session is still running with `squeue -j 123`.", message)
        self.assertNotIn("cluster perlmutter", message)

    def test_slurm_line_names_another_cluster_and_omits_what_is_not_known(self) -> None:
        os.environ["SLURM_CLUSTER_NAME"] = "muller"
        message = self.message(SLURM_LOCK)
        self.assertIn("Slurm job 123, cluster perlmutter\n", message)
        self.assertNotIn("Slurm reports", message)
        self.assertNotIn("expected to end", message)

    def test_guidance_names_the_user_when_the_lock_holds_no_job_but_this_instance_runs_in_one(self) -> None:
        self.assertNotIn("squeue", self.message(FOREIGN))
        os.environ["SLURM_JOB_ID"] = "5"
        self.assertIn("with `squeue -u other`.", self.message(FOREIGN))
        for user in ("o ther", "x" * 65, "a;b", "", "$(id)", "a<b"):
            with self.subTest(user=user):
                self.assertNotIn("squeue", self.message({**FOREIGN, "user": user}))
        self.assertIn("`squeue -u a.b_c-1`", self.message({**FOREIGN, "user": "a.b_c-1"}))

    def test_expired_message_names_the_state_or_the_lease(self) -> None:
        os.environ["SLURM_CLUSTER_NAME"] = "perlmutter"
        message = self.message(SLURM_LOCK, ProjectLock_test.done("TIMEOUT\n"))
        lines = message.split("\n")
        self.assertEqual("The lock on this project has expired.", lines[0])
        self.assertIn("Lock held by other@elsewhere (pid 1) since 2026-01-02T03:04:05+00:00.", lines)
        self.assertIn("Slurm job 123, Slurm reports TIMEOUT", lines)
        self.assertIn("Its Slurm job 123 is no longer running (TIMEOUT).", lines)
        self.assertIn("Choose Open to take over the lock.", lines)
        self.assertEqual([str(self.reference.path), "(IdroboLab project-lock plug-in)"], lines[-2:])
        self.assertNotIn("squeue", message)
        with unittest.mock.patch("getpass.getuser", return_value="me"):
            purged = self.message(ProjectLock_test.OWN_SLURM_LOCK, ProjectLock_test.done("", 1, "slurm_load_jobs error: Invalid job id specified"))
        self.assertIn("Its Slurm job 123 is no longer running (no longer known to Slurm).", purged)
        lease = ProjectLock_test.iso(-datetime.timedelta(hours=1))
        unasked = self.message({**SLURM_LOCK, "slurm_cluster": "other", "lease_until": lease})
        self.assertIn(f"Its Slurm job 123 was expected to end {lease}; that time has passed and Slurm could not be asked.", unasked)


class TestShowLockDialogClass(DialogTestCase):

    def test_live_lock_asks_twice_and_takes_the_lock_over_after_the_second(self) -> None:
        self.show(FOREIGN)
        self.assertEqual("Project In Use", self.app.dialogs[0][0])
        self.assertEqual("Open Anyway", self.app.dialogs[0][2])
        self.app.answer(True)
        self.assertEqual("Open Project Anyway?", self.app.dialogs[0][0])
        self.assertEqual("Open Anyway", self.app.dialogs[0][2])
        self.assertTrue(self.lock_path.exists())
        self.app.answer(True)
        self.assertEqual(["enter", "dialog Project In Use", "dialog Open Project Anyway?", "switch", "exit"], self.app.calls)
        self.assertFalse(self.lock_path.exists())
        self.assertEqual(0, self.app.prevent_close_count)

    def test_both_questions_fit_lines_to_the_dialog_width(self) -> None:
        self.reference.path = pathlib.Path("/global/cfs/cdirs/project/some-user/a-long-directory-name/sample.nsproj")
        self.show(SLURM_LOCK)
        first = self.app.dialogs[0][1]
        self.app.answer(True)
        second = self.app.dialogs[0][1]
        for message in (first, second):
            with self.subTest(message=message):
                self.assertTrue(all(len(line) <= ProjectLock.OK_CANCEL_DIALOG_CHARS for line in message.split("\n")))
        self.assertIn(str(self.reference.path), first.replace("\n", ""))
        self.assertTrue(first.startswith("This project is in use. Opening it in two places at once\ncan lose data.\n\nLock held by"))

    def test_cancel_at_either_question_calls_the_completion_and_leaves_the_lock(self) -> None:
        for answers in ((False,), (True, False)):
            with self.subTest(answers=answers):
                self.app = FakeApplication()
                completion = unittest.mock.Mock(side_effect=lambda: self.app.calls.append("choose"))
                self.show(FOREIGN, completion)
                for answer in answers:
                    self.app.answer(answer)
                completion.assert_called_once_with()
                self.assertEqual("exit", self.app.calls[-1])
                self.assertEqual("choose", self.app.calls[-2])
                self.assertNotIn("switch", self.app.calls)
                self.assertEqual(FOREIGN, json.loads(self.lock_path.read_text("utf-8")))
                self.assertEqual(0, self.app.prevent_close_count)

    def test_expired_lock_asks_once(self) -> None:
        os.environ["SLURM_CLUSTER_NAME"] = "perlmutter"
        with unittest.mock.patch("subprocess.run", ProjectLock_test.squeue_returning(ProjectLock_test.done("COMPLETED\n"))):
            self.show(SLURM_LOCK)
        self.assertEqual(("Project Lock Expired", "Open"), (self.app.dialogs[0][0], self.app.dialogs[0][2]))
        self.app.answer(True)
        self.assertEqual(["enter", "dialog Project Lock Expired", "switch", "exit"], self.app.calls)
        self.assertFalse(self.lock_path.exists())

    def test_cancel_in_the_expired_dialog_leaves_the_lock(self) -> None:
        old = ProjectLock_test.iso(-datetime.timedelta(hours=1))
        self.show({**FOREIGN, "lease_until": old}, self.app.show_choose_project_dialog)
        self.assertEqual("Project Lock Expired", self.app.dialogs[0][0])
        self.app.answer(False)
        self.assertEqual(["enter", "dialog Project Lock Expired", "choose", "exit"], self.app.calls)
        self.assertTrue(self.lock_path.exists())

    def test_switch_comes_before_the_exit_of_the_prevent_close_state(self) -> None:
        # exiting first with no window open would quit the application.
        self.show(FOREIGN)
        self.app.answer(True)
        self.app.answer(True)
        self.assertLess(self.app.calls.index("switch"), len(self.app.calls) - 1)
        self.assertEqual("exit", self.app.calls[-1])

    def test_dialog_that_fails_to_show_exits_the_prevent_close_state(self) -> None:
        with unittest.mock.patch.object(self.app, "show_ok_cancel_dialog", side_effect=RuntimeError("no dialog")):
            with self.assertRaises(RuntimeError):
                self.show(FOREIGN)
        self.assertEqual(["enter", "exit"], self.app.calls)

    def test_confirmation_that_fails_to_show_exits_the_prevent_close_state(self) -> None:
        self.show(FOREIGN)
        with unittest.mock.patch.object(self.app, "show_ok_cancel_dialog", side_effect=RuntimeError("no dialog")):
            with self.assertRaises(RuntimeError):
                self.app.answer(True)
        self.assertEqual(["enter", "dialog Project In Use", "exit"], self.app.calls)
        self.assertEqual(0, self.app.prevent_close_count)

    def test_lock_that_changed_under_the_dialog_is_asked_about_again_before_the_prevent_close_state_ends(self) -> None:
        self.show(FOREIGN)
        self.app.answer(True)
        newer = {**FOREIGN, "user": "third", "host": "third-host"}
        self.lock_path.write_text(json.dumps(newer), "utf-8")
        self.app.answer(True)
        self.assertEqual(["enter", "dialog Project In Use", "dialog Open Project Anyway?", "enter", "dialog Project In Use", "exit"], self.app.calls)
        self.assertIn("Lock held by third@third-host", self.app.dialogs[0][1])
        self.assertEqual(newer, json.loads(self.lock_path.read_text("utf-8")))
        self.assertEqual(1, self.app.prevent_close_count)
        self.app.answer(True)
        self.app.answer(True)
        self.assertEqual("switch", self.app.calls[-2])
        self.assertEqual(0, self.app.prevent_close_count)

    def test_lock_that_became_expired_under_the_dialog_is_asked_about_as_expired(self) -> None:
        self.show(FOREIGN)
        self.app.answer(True)
        self.lock_path.write_text(json.dumps({**FOREIGN, "lease_until": ProjectLock_test.iso(-datetime.timedelta(hours=1))}), "utf-8")
        self.app.answer(True)
        self.assertEqual("Project Lock Expired", self.app.dialogs[0][0])

    def test_lock_that_vanished_under_the_dialog_goes_straight_to_the_switch(self) -> None:
        self.show(FOREIGN)
        self.app.answer(True)
        self.lock_path.unlink()
        self.app.answer(True)
        self.assertEqual(["enter", "dialog Project In Use", "dialog Open Project Anyway?", "switch", "exit"], self.app.calls)

    def test_lock_that_cannot_be_removed_shows_the_error_and_does_not_switch(self) -> None:
        directory = self.lock_path.parent / ("d" * 60)  # a path longer than a dialog line
        directory.mkdir()
        self.lock_path = directory / "P.nsproj.lock"
        completion = unittest.mock.Mock()
        self.show(FOREIGN, completion)
        self.app.answer(True)
        with unittest.mock.patch.object(pathlib.Path, "unlink", side_effect=PermissionError("denied")):
            self.app.answer(True)
        self.assertNotIn("switch", self.app.calls)
        self.error_dialog.assert_called_once()
        self.assertEqual((self.app, "Error Opening Project"), self.error_dialog.call_args.args[:2])
        self.assertEqual(completion, self.error_dialog.call_args.kwargs["completion_fn"])
        message = self.error_dialog.call_args.args[2]
        self.assertEqual(f"Unable to open project.{self.lock_path}", message.replace("\n", ""))
        self.assertTrue(all(len(line) <= ProjectLock.OK_DIALOG_CHARS for line in message.split("\n")))
        self.assertEqual("exit", self.app.calls[-1])
        self.assertEqual(FOREIGN, json.loads(self.lock_path.read_text("utf-8")))
