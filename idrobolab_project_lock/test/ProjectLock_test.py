# standard libraries
import datetime
import errno
import json
import logging
import os
import pathlib
import subprocess
import tempfile
import typing
import unittest
import unittest.mock

# third party libraries
# None

# local libraries
from idrobolab_project_lock import ProjectLock

NOW = datetime.datetime.now(datetime.timezone.utc)
FOREIGN = {"user": "other", "host": "elsewhere", "pid": 1, "time": "2026-01-02T03:04:05+00:00", "lease_until": None}
SLURM_LOCK = {**FOREIGN, "slurm_job_id": "123", "slurm_cluster": "perlmutter"}
OWN_SLURM_LOCK = {**SLURM_LOCK, "user": "me"}  # tests of a purged job name "me" as the user who opens the project


def holder_of(contents: typing.Mapping[str, typing.Any]) -> ProjectLock.LockHolder:
    holder = ProjectLock.parse_holder(json.dumps(contents).encode("utf-8"))
    assert holder
    return holder


def iso(delta: datetime.timedelta) -> str:
    return (NOW + delta).isoformat(timespec="seconds")


def squeue_returning(*results: typing.Any) -> unittest.mock.Mock:
    """A stand-in for subprocess.run: each call returns or raises the next result (a CompletedProcess, or an exception)."""
    def run(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        result = results[min(run.calls, len(results) - 1)]  # type: ignore[attr-defined]
        run.calls += 1  # type: ignore[attr-defined]
        if isinstance(result, BaseException):
            raise result
        return result
    run.calls = 0  # type: ignore[attr-defined]
    return unittest.mock.Mock(side_effect=run)


def done(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["squeue"], returncode, stdout, stderr)


class SlurmTestCase(unittest.TestCase):
    """Runs outside any Slurm job unless a test says otherwise."""

    def setUp(self) -> None:
        patcher = unittest.mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in [key for key in os.environ if key.startswith("SLURM_")]:
            del os.environ[key]


class TestLockHolderClass(unittest.TestCase):

    def test_lock_path_extends_the_name(self) -> None:
        self.assertEqual(pathlib.Path("d/My.Project.nsproj.lock"), ProjectLock.get_lock_path(pathlib.Path("d/My.Project.nsproj")))

    def test_fields_of_the_wrong_type_count_as_absent(self) -> None:
        holder = holder_of({"user": 5, "host": ["a"], "pid": "7", "time": None, "lease_until": 3, "slurm_job_id": 123, "slurm_cluster": {}})
        self.assertEqual(ProjectLock.LockHolder(holder.raw), holder)
        self.assertIsNone(holder_of({"pid": True}).pid)

    def test_job_id_that_is_not_digits_only_counts_as_absent(self) -> None:
        for job_id in ("12 3", "1;rm", "-1", "", "1_2", "²", "١٢"):
            with self.subTest(job_id=job_id):
                self.assertIsNone(holder_of({"slurm_job_id": job_id}).slurm_job_id)
        self.assertEqual("0123", holder_of({"slurm_job_id": "0123"}).slurm_job_id)

    def test_bytes_that_are_not_a_json_object_do_not_parse(self) -> None:
        for raw in (b"", b"{", b"null", b"[]", b"3", b"\xff\xfe"):
            with self.subTest(raw=raw):
                self.assertIsNone(ProjectLock.parse_holder(raw))

    def test_lease_is_a_time_with_an_offset_or_none(self) -> None:
        self.assertEqual(NOW.replace(microsecond=0), holder_of({"lease_until": iso(datetime.timedelta())}).lease)
        for lease_until in (None, "NONE", "", "2026-01-02T03:04:05", "not a time", 3):
            with self.subTest(lease_until=lease_until):
                self.assertIsNone(holder_of({"lease_until": lease_until}).lease)
        self.assertIsNone(holder_of({}).lease)

    def test_clean_strips_markup_controls_and_length(self) -> None:
        self.assertEqual("abc", ProjectLock.clean("a<b&c\n\r\x00\x1b‮"))
        self.assertEqual("x" * 64, ProjectLock.clean("x" * 100))
        self.assertEqual("x" * 100, ProjectLock.clean("x" * 100, None))
        self.assertEqual("3", ProjectLock.clean(3))
        self.assertEqual("a<b&c", ProjectLock.clean("a<b&c\n\x1b", markup=True))

    def test_wrap_breaks_lines_at_spaces_and_inside_long_words_and_keeps_blank_lines(self) -> None:
        self.assertEqual("ab\n\nab cd\nef", ProjectLock.wrap("ab\n\nab cd ef", 5))
        self.assertEqual("/a/b/\nc/d", ProjectLock.wrap("/a/b/c/d", 5))
        self.assertEqual("a-b\n-c", ProjectLock.wrap("a-b-c", 3))


class TestReadHolderClass(unittest.TestCase):

    def setUp(self) -> None:
        self.__directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.__directory.cleanup)
        self.lock_path = pathlib.Path(self.__directory.name) / "P.nsproj.lock"
        sleep = unittest.mock.patch("time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_missing_file_is_none(self) -> None:
        self.assertIsNone(ProjectLock.read_holder(self.lock_path))

    def test_valid_lock_is_read_once(self) -> None:
        self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
        holder = ProjectLock.read_holder(self.lock_path)
        assert holder
        self.assertEqual("other", holder.user)
        self.sleep.assert_not_called()

    def test_empty_or_unparsable_lock_is_read_again_then_unknown(self) -> None:
        for text in ("", "{", "null"):
            with self.subTest(text=text):
                self.sleep.reset_mock()
                self.lock_path.write_text(text, "utf-8")
                holder = ProjectLock.read_holder(self.lock_path)
                self.assertEqual(ProjectLock.LockHolder(text.encode()), holder)
                self.sleep.assert_called_once_with(ProjectLock.RETRY_DELAY)

    def test_lock_that_is_complete_on_the_second_read_is_read(self) -> None:
        self.lock_path.write_text("", "utf-8")
        self.sleep.side_effect = lambda delay: self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
        holder = ProjectLock.read_holder(self.lock_path)
        assert holder
        self.assertEqual("other", holder.user)

    def test_oversized_lock_is_an_unknown_holder_whose_read_is_capped(self) -> None:
        text = json.dumps({**FOREIGN, "padding": "x" * 5000})
        self.lock_path.write_text(text, "utf-8")
        holder = ProjectLock.read_holder(self.lock_path)
        self.assertEqual(ProjectLock.LockHolder(text.encode()[:ProjectLock.MAX_LOCK_BYTES + 1]), holder)
        self.sleep.assert_not_called()

    def test_unreadable_lock_is_an_unknown_holder(self) -> None:
        self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
        with unittest.mock.patch("os.open", side_effect=PermissionError):
            self.assertEqual(ProjectLock.LockHolder(b""), ProjectLock.read_holder(self.lock_path))

    def test_lock_that_fails_while_being_read_is_an_unknown_holder(self) -> None:
        self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
        with unittest.mock.patch("os.fstat", side_effect=OSError(errno.EIO, "io")):
            self.assertEqual(ProjectLock.LockHolder(b""), ProjectLock.read_holder(self.lock_path))

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "needs /proc/self/fd")
    def test_lock_that_is_a_directory_is_an_unknown_holder_and_leaks_no_file_descriptor(self) -> None:
        self.lock_path.mkdir()
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(50):
            self.assertEqual(ProjectLock.LockHolder(b""), ProjectLock.read_holder(self.lock_path))
        self.assertEqual(before, len(os.listdir("/proc/self/fd")))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no named pipes")
    def test_lock_that_is_a_named_pipe_is_an_unknown_holder_and_does_not_block(self) -> None:
        getattr(os, "mkfifo")(self.lock_path)  # a read that waits for a writer would hang the test; getattr: no mkfifo in the Windows stubs
        self.assertEqual(ProjectLock.LockHolder(b""), ProjectLock.read_holder(self.lock_path))


class TestAcquireClass(SlurmTestCase):

    def setUp(self) -> None:
        super().setUp()
        self.__directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.__directory.cleanup)
        self.lock_path = pathlib.Path(self.__directory.name) / "P.nsproj.lock"
        sleep = unittest.mock.patch("time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)
        self.reference: typing.Any = unittest.mock.Mock()

    def read(self) -> dict[str, typing.Any]:
        return typing.cast(dict[str, typing.Any], json.loads(self.lock_path.read_text("utf-8")))

    def test_lock_outside_slurm_has_no_job_keys_and_no_lease(self) -> None:
        lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        assert lock
        contents = self.read()
        self.assertEqual({"user", "host", "pid", "time", "lease_until"}, set(contents))
        self.assertEqual(os.getpid(), contents["pid"])
        self.assertIsNone(contents["lease_until"])
        lock.release()
        self.assertFalse(self.lock_path.exists())

    def test_existing_lock_raises_with_its_holder(self) -> None:
        self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
        with self.assertRaises(ProjectLock.ProjectLockedError) as context:
            ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        error = context.exception
        self.assertEqual(self.lock_path, error.lock_path)
        self.assertEqual("other", error.owner.user)
        self.assertIs(self.reference, error.project_reference)
        self.assertEqual(f"Project is locked by another instance ({self.lock_path.name})", str(error))
        self.assertEqual(FOREIGN, json.loads(self.lock_path.read_text("utf-8")))

    def test_existing_lock_is_found_without_asking_slurm_for_a_lease(self) -> None:
        os.environ.update({"SLURM_JOB_ID": "123", "SLURM_CLUSTER_NAME": "perlmutter"})
        self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
        with unittest.mock.patch("subprocess.run") as run, self.assertRaises(ProjectLock.ProjectLockedError):
            ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        run.assert_not_called()

    def test_user_is_unknown_when_the_user_name_is_unavailable(self) -> None:
        with unittest.mock.patch("getpass.getuser", side_effect=KeyError("getpwuid(): uid not found")):
            lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        assert lock
        self.assertEqual("unknown", self.read()["user"])

    def test_release_leaves_a_lock_that_another_instance_rewrote(self) -> None:
        lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        assert lock
        self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
        lock.release()
        self.assertEqual(FOREIGN, self.read())

    def test_release_twice_and_after_the_lock_was_removed_does_nothing(self) -> None:
        lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        assert lock
        self.lock_path.unlink()
        lock.release()
        other = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        assert other
        lock.release()  # the file is another lock's now, with the same bytes if the clock has not moved
        self.assertTrue(self.lock_path.exists())
        other.release()
        self.assertFalse(self.lock_path.exists())

    def test_release_that_cannot_remove_the_lock_does_not_raise(self) -> None:
        lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        assert lock
        with unittest.mock.patch.object(pathlib.Path, "unlink", side_effect=PermissionError):
            lock.release()
        self.assertTrue(self.lock_path.exists())

    def test_create_is_retried_once_after_a_delete_pending_error(self) -> None:
        for error in (PermissionError(errno.EACCES, "denied"), OSError(errno.EBUSY, "busy")):
            with self.subTest(error=error):
                self.sleep.reset_mock()
                real_open = os.open
                calls: list[int] = list()

                def flaky_open(*args: typing.Any, **kwargs: typing.Any) -> int:
                    calls.append(1)
                    if len(calls) == 1:
                        raise error
                    return real_open(*args, **kwargs)

                with unittest.mock.patch("os.open", side_effect=flaky_open):
                    lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
                assert lock
                self.assertEqual(2, len(calls))
                self.sleep.assert_called_once_with(ProjectLock.RETRY_DELAY)
                lock.release()

    def test_lock_created_by_another_instance_during_the_create_is_a_live_lock(self) -> None:
        real_open = os.open
        creates: list[BaseException] = [PermissionError(errno.EACCES, "denied"), FileExistsError()]

        def open_(path: typing.Any, flags: int, *args: typing.Any) -> int:
            if flags & os.O_EXCL:
                raise creates.pop(0)
            return real_open(path, flags, *args)

        self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")  # written after the check for it, as acquire sees it
        with unittest.mock.patch("os.path.lexists", return_value=False), unittest.mock.patch("os.open", open_):
            with self.assertRaises(ProjectLock.ProjectLockedError) as context:
                ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        self.assertEqual("other", context.exception.owner.user)
        self.assertTrue(context.exception.__suppress_context__)

    def test_other_create_errors_are_not_retried_and_open_without_lock(self) -> None:
        for error in (OSError(errno.ENOSPC, "no space"), OSError(errno.EIO, "io")):
            with self.subTest(error=error), self.assertLogs("loader", logging.WARNING) as logs:
                self.sleep.reset_mock()
                with unittest.mock.patch("os.open", side_effect=error) as open_:
                    self.assertIsNone(ProjectLock.ProjectLock.acquire(self.lock_path, self.reference))
                open_.assert_called_once()
                self.sleep.assert_not_called()
                self.assertIn("Project lock not created", logs.output[0])

    def test_permission_error_twice_opens_without_lock_after_the_retry(self) -> None:
        with unittest.mock.patch("os.open", side_effect=PermissionError(errno.EACCES, "denied")) as open_, self.assertLogs("loader", logging.WARNING):
            self.assertIsNone(ProjectLock.ProjectLock.acquire(self.lock_path, self.reference))
        self.assertEqual(2, open_.call_count)

    def test_failing_write_after_the_create_leaves_no_lock(self) -> None:
        def failing_fdopen(fd: int, *args: typing.Any, **kwargs: typing.Any) -> typing.NoReturn:
            os.close(fd)
            raise OSError(errno.EIO, "io")

        with unittest.mock.patch("os.fdopen", failing_fdopen), self.assertLogs("loader", logging.WARNING) as logs:
            self.assertIsNone(ProjectLock.ProjectLock.acquire(self.lock_path, self.reference))
        self.assertFalse(self.lock_path.exists())
        self.assertIn("Project lock not created", logs.output[0])

    def test_failing_write_whose_cleanup_also_fails_opens_without_lock(self) -> None:
        def failing_fdopen(fd: int, *args: typing.Any, **kwargs: typing.Any) -> typing.NoReturn:
            os.close(fd)
            raise OSError(errno.EIO, "io")

        with unittest.mock.patch("os.fdopen", failing_fdopen), unittest.mock.patch.object(pathlib.Path, "unlink", side_effect=PermissionError), self.assertLogs("loader", logging.WARNING):
            self.assertIsNone(ProjectLock.ProjectLock.acquire(self.lock_path, self.reference))

    def test_failing_close_after_the_write_leaves_no_lock(self) -> None:
        real_fdopen = os.fdopen

        class FailingClose:
            def __init__(self, f: typing.Any) -> None:
                self.__f = f

            def __enter__(self) -> "FailingClose":
                return self

            def __exit__(self, *args: typing.Any) -> None:
                self.__f.close()
                raise OSError(errno.EDQUOT, "quota")

            def write(self, data: bytes) -> int:
                return int(self.__f.write(data))

        with unittest.mock.patch("os.fdopen", side_effect=lambda *a, **k: FailingClose(real_fdopen(*a, **k))):
            with self.assertLogs("loader", logging.WARNING):
                self.assertIsNone(ProjectLock.ProjectLock.acquire(self.lock_path, self.reference))
        self.assertFalse(self.lock_path.exists())

    def test_lock_inside_a_slurm_job_holds_job_cluster_and_end(self) -> None:
        os.environ.update({"SLURM_JOB_ID": "123", "SLURM_CLUSTER_NAME": "perlmutter", "SLURM_JOB_END_TIME": "1893456000"})
        with unittest.mock.patch("subprocess.run") as run:
            lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        run.assert_not_called()
        assert lock
        contents = self.read()
        self.assertEqual("123", contents["slurm_job_id"])
        self.assertEqual("perlmutter", contents["slurm_cluster"])
        self.assertEqual(1893456000, datetime.datetime.fromisoformat(contents["lease_until"]).timestamp())
        self.assertIsNotNone(datetime.datetime.fromisoformat(contents["lease_until"]).tzinfo)

    def test_empty_slurm_values_count_as_unset(self) -> None:
        os.environ.update({"SLURM_JOB_ID": "", "SLURM_CLUSTER_NAME": "", "SLURM_JOB_END_TIME": ""})
        with unittest.mock.patch("subprocess.run") as run:
            lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        run.assert_not_called()
        assert lock
        self.assertEqual({"user", "host", "pid", "time", "lease_until"}, set(self.read()))

    def test_empty_cluster_name_inside_a_job_is_left_out(self) -> None:
        os.environ.update({"SLURM_JOB_ID": "123", "SLURM_CLUSTER_NAME": "", "SLURM_JOB_END_TIME": "1893456000"})
        lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        assert lock
        self.assertNotIn("slurm_cluster", self.read())
        self.assertEqual("123", self.read()["slurm_job_id"])

    def test_lease_falls_back_to_squeue_with_epoch_format(self) -> None:
        os.environ.update({"SLURM_JOB_ID": "123", "SLURM_CLUSTER_NAME": "perlmutter"})
        with unittest.mock.patch("subprocess.run", squeue_returning(done("1893456000\n"))) as run:
            lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        assert lock
        self.assertEqual(["squeue", "-h", "-j", "123", "-o", "%e"], run.call_args.args[0])
        self.assertEqual("%s", run.call_args.kwargs["env"]["SLURM_TIME_FORMAT"])
        self.assertEqual(ProjectLock.SQUEUE_TIMEOUT, run.call_args.kwargs["timeout"])
        self.assertEqual(1893456000, datetime.datetime.fromisoformat(self.read()["lease_until"]).timestamp())

    def test_lease_is_none_when_slurm_gives_no_usable_end(self) -> None:
        os.environ.update({"SLURM_JOB_ID": "123", "SLURM_CLUSTER_NAME": "perlmutter"})
        for end_time in ("0", "abc", "-5", str(10 ** 30), "9" * 5000):
            os.environ["SLURM_JOB_END_TIME"] = end_time
            results: tuple[typing.Any, ...] = (done("NONE\n"), done("N/A"), done(""), done("", 1, "error"), FileNotFoundError(), OSError(),
                                               subprocess.TimeoutExpired("squeue", 5), subprocess.SubprocessError(), done("123x"), done("0"), done(str(10 ** 30)))
            for result in results:
                with self.subTest(end_time=end_time, result=result), unittest.mock.patch("subprocess.run", squeue_returning(result)):
                    lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
                    assert lock
                    self.assertIsNone(self.read()["lease_until"])
                    self.assertEqual("123", self.read()["slurm_job_id"])
                    lock.release()

    def test_job_id_that_is_not_digits_is_not_recorded(self) -> None:
        os.environ["SLURM_JOB_ID"] = "12_3"
        with unittest.mock.patch("subprocess.run") as run:
            lock = ProjectLock.ProjectLock.acquire(self.lock_path, self.reference)
        run.assert_not_called()
        assert lock
        self.assertNotIn("slurm_job_id", self.read())


class TestClearLockClass(unittest.TestCase):

    def setUp(self) -> None:
        self.__directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.__directory.cleanup)
        self.lock_path = pathlib.Path(self.__directory.name) / "P.nsproj.lock"
        sleep = unittest.mock.patch("time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_shown_lock_is_removed(self) -> None:
        self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
        self.assertIsNone(ProjectLock.clear_lock(self.lock_path, holder_of(FOREIGN)))
        self.assertFalse(self.lock_path.exists())

    def test_vanished_lock_is_cleared(self) -> None:
        self.assertIsNone(ProjectLock.clear_lock(self.lock_path, holder_of(FOREIGN)))

    def test_replaced_lock_is_left_and_its_holder_returned(self) -> None:
        newer = {**FOREIGN, "user": "third"}
        self.lock_path.write_text(json.dumps(newer), "utf-8")
        replaced = ProjectLock.clear_lock(self.lock_path, holder_of(FOREIGN))
        assert replaced
        self.assertEqual("third", replaced.user)
        self.assertEqual(newer, json.loads(self.lock_path.read_text("utf-8")))

    def test_unlink_is_retried_once_after_a_delete_pending_error(self) -> None:
        for error in (PermissionError(errno.EACCES, "denied"), OSError(errno.EBUSY, "busy")):
            with self.subTest(error=error):
                self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
                real_unlink = pathlib.Path.unlink
                calls: list[int] = list()

                def flaky_unlink(path: pathlib.Path, *args: typing.Any, **kwargs: typing.Any) -> None:
                    calls.append(1)
                    if len(calls) == 1:
                        raise error
                    real_unlink(path, *args, **kwargs)

                with unittest.mock.patch.object(pathlib.Path, "unlink", flaky_unlink):
                    self.assertIsNone(ProjectLock.clear_lock(self.lock_path, holder_of(FOREIGN)))
                self.assertEqual(2, len(calls))
                self.assertFalse(self.lock_path.exists())

    def test_unlink_that_keeps_failing_raises(self) -> None:
        self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
        with unittest.mock.patch.object(pathlib.Path, "unlink", side_effect=PermissionError(errno.EACCES, "denied")) as unlink:
            with self.assertRaises(PermissionError):
                ProjectLock.clear_lock(self.lock_path, holder_of(FOREIGN))
        self.assertEqual(2, unlink.call_count)

    def test_unlink_that_fails_otherwise_raises_at_once(self) -> None:
        self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
        with unittest.mock.patch.object(pathlib.Path, "unlink", side_effect=OSError(errno.EIO, "io")) as unlink:
            with self.assertRaises(OSError):
                ProjectLock.clear_lock(self.lock_path, holder_of(FOREIGN))
        unlink.assert_called_once()

    def test_unlink_that_finds_the_file_gone_is_cleared(self) -> None:
        self.lock_path.write_text(json.dumps(FOREIGN), "utf-8")
        with unittest.mock.patch.object(pathlib.Path, "unlink", side_effect=FileNotFoundError):
            self.assertIsNone(ProjectLock.clear_lock(self.lock_path, holder_of(FOREIGN)))


class TestCheckHolderClass(SlurmTestCase):
    """The three steps that decide whether a lock is live or expired."""

    def setUp(self) -> None:
        super().setUp()
        os.environ["SLURM_CLUSTER_NAME"] = "perlmutter"
        getuser = unittest.mock.patch("getpass.getuser", return_value="me")
        getuser.start()
        self.addCleanup(getuser.stop)

    def check(self, contents: typing.Mapping[str, typing.Any], *results: typing.Any) -> tuple[ProjectLock.LockStatus, unittest.mock.Mock]:
        with unittest.mock.patch("subprocess.run", squeue_returning(*results)) as run:
            return ProjectLock.check_holder(holder_of(contents)), run

    def test_dead_states_mean_expired_whatever_the_lease_says(self) -> None:
        lease = iso(datetime.timedelta(days=1))
        for state in sorted(ProjectLock.DEAD_STATES):
            with self.subTest(state=state):
                status, run = self.check({**SLURM_LOCK, "lease_until": lease}, done(state + "\n"))
                self.assertEqual(ProjectLock.LockStatus(True, "slurm", state), status)
                self.assertEqual(["squeue", "-h", "-t", "all", "-j", "123", "-o", "%T"], run.call_args.args[0])

    def test_other_states_mean_live_whatever_the_lease_says(self) -> None:
        lease = iso(-datetime.timedelta(days=1))
        for state in ("RUNNING", "PENDING", "COMPLETING", "SUSPENDED", "STOPPED", "SIGNALING", "STAGE_OUT", "RESIZING", "REQUEUED", "REQUEUE_HOLD", "NEW_STATE"):
            with self.subTest(state=state):
                status, _ = self.check({**SLURM_LOCK, "lease_until": lease}, done(state + "\n"))
                self.assertEqual(ProjectLock.LockStatus(False, "slurm", state), status)

    def test_several_lines_are_dead_only_if_all_are(self) -> None:
        self.assertEqual(ProjectLock.LockStatus(True, "slurm", "COMPLETED,FAILED"), self.check(SLURM_LOCK, done("COMPLETED\nFAILED\nCOMPLETED\n"))[0])
        self.assertEqual(ProjectLock.LockStatus(False, "slurm", "COMPLETED,RUNNING"), self.check(SLURM_LOCK, done("COMPLETED\nRUNNING\n"))[0])

    def test_purged_job_of_this_user_means_expired(self) -> None:
        status, _ = self.check(OWN_SLURM_LOCK, done("", 1, "slurm_load_jobs error: Invalid job id specified"))
        self.assertEqual(ProjectLock.LockStatus(True, "purged"), status)

    def test_unknown_job_of_another_user_is_not_purged_because_private_data_hides_live_jobs(self) -> None:
        invalid = done("", 1, "slurm_load_jobs error: Invalid job id specified")
        for contents in (SLURM_LOCK, {k: v for k, v in OWN_SLURM_LOCK.items() if k != "user"}):
            with self.subTest(contents=contents):
                self.assertEqual(ProjectLock.LockStatus(False), self.check(contents, invalid)[0])
        old = iso(-datetime.timedelta(hours=1))
        self.assertEqual(ProjectLock.LockStatus(True, "lease"), self.check({**SLURM_LOCK, "lease_until": old}, invalid)[0])

    def test_lock_without_a_user_is_not_purged_when_this_user_cannot_be_named_either(self) -> None:
        contents = {k: v for k, v in OWN_SLURM_LOCK.items() if k != "user"}
        with unittest.mock.patch("getpass.getuser", side_effect=KeyError("getpwuid(): uid not found")):
            self.assertEqual(ProjectLock.LockStatus(False), self.check(contents, done("", 1, "Invalid job id specified"))[0])

    def test_job_of_a_user_that_cannot_be_named_is_not_purged(self) -> None:
        with unittest.mock.patch("getpass.getuser", side_effect=KeyError("getpwuid(): uid not found")):
            self.assertEqual(ProjectLock.LockStatus(False), self.check({**SLURM_LOCK, "user": "unknown"}, done("", 1, "Invalid job id specified"))[0])

    def test_slurm_that_does_not_answer_falls_to_the_lease(self) -> None:
        old, recent, future = iso(-datetime.timedelta(minutes=6)), iso(-datetime.timedelta(minutes=4)), iso(datetime.timedelta(hours=1))
        answers: tuple[typing.Any, ...] = (done("", 1, "squeue: error: Unable to contact slurm controller (connect failure)"), subprocess.TimeoutExpired("squeue", 5),
                                           FileNotFoundError(), OSError(), subprocess.SubprocessError(), done(""), done("\n\n"), done("RUNNING,X\n"), done("running\n"),
                                           done("RUNNING\nwhat is this\n"), done("RUNNING\n", 0, "warning"), done("", 1, ""))
        for answer in answers:
            with self.subTest(answer=answer):
                self.assertEqual(ProjectLock.LockStatus(True, "lease"), self.check({**SLURM_LOCK, "lease_until": old}, answer)[0])
                self.assertEqual(ProjectLock.LockStatus(False), self.check({**SLURM_LOCK, "lease_until": recent}, answer)[0])
                self.assertEqual(ProjectLock.LockStatus(False), self.check({**SLURM_LOCK, "lease_until": future}, answer)[0])
                self.assertEqual(ProjectLock.LockStatus(False), self.check(SLURM_LOCK, answer)[0])

    def test_lock_without_a_lease_never_expires(self) -> None:
        for contents in ({**FOREIGN}, {k: v for k, v in FOREIGN.items() if k != "lease_until"}, {**FOREIGN, "lease_until": "NONE"}):
            with self.subTest(contents=contents):
                status, run = self.check(contents)
                self.assertEqual(ProjectLock.LockStatus(False), status)
                run.assert_not_called()

    def test_lease_without_slurm_data_expires_by_the_lease(self) -> None:
        old = iso(-datetime.timedelta(hours=1))
        status, run = self.check({**FOREIGN, "lease_until": old})
        self.assertEqual(ProjectLock.LockStatus(True, "lease"), status)
        run.assert_not_called()

    def test_other_or_missing_cluster_is_not_asked(self) -> None:
        old = iso(-datetime.timedelta(hours=1))
        for cluster in ("muller", "", None):
            with self.subTest(cluster=cluster):
                contents = {**SLURM_LOCK, "lease_until": old, "slurm_cluster": cluster}
                status, run = self.check(contents, done("RUNNING\n"))
                self.assertEqual(ProjectLock.LockStatus(True, "lease"), status)
                run.assert_not_called()
        del os.environ["SLURM_CLUSTER_NAME"]
        status, run = self.check({**SLURM_LOCK, "lease_until": old}, done("RUNNING\n"))
        self.assertEqual(ProjectLock.LockStatus(True, "lease"), status)
        run.assert_not_called()
        os.environ["SLURM_CLUSTER_NAME"] = ""
        self.assertEqual(ProjectLock.LockStatus(True, "lease"), self.check({**SLURM_LOCK, "lease_until": old, "slurm_cluster": ""}, done("RUNNING\n"))[0])

    def test_holder_that_is_unknown_is_live(self) -> None:
        self.assertEqual(ProjectLock.LockStatus(False), ProjectLock.check_holder(ProjectLock.LockHolder(b"")))
