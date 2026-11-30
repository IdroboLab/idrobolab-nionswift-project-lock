# standard libraries
import contextlib
import io
import json
import pathlib
import tempfile
import threading
import typing
import unittest
import unittest.mock

# local libraries
import lock_race


def atomic_record(r: int, i: int, answer: str, late: float = 0.0) -> dict[str, typing.Any]:
    return {"experiment": "atomic", "round": r, "id": i, "answer": answer, "t0": 0.0, "t1": 0.0, "late": late}


def visible_record(r: int, phase: str, i: int, answer: str, t0: float, t1: float, delay_ms: float = 10.0) -> dict[str, typing.Any]:
    return {"experiment": "visible", "phase": phase, "round": r, "id": i, "delay_ms": delay_ms, "answer": answer, "t0": t0, "t1": t1, "late": 0.0}


class TestAnalyzeClass(unittest.TestCase):

    def setUp(self) -> None:
        self.__directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.__directory.cleanup)
        self.directory = pathlib.Path(self.__directory.name)

    def write(self, experiment: str, participant: int, records: list[dict[str, typing.Any]]) -> None:
        (self.directory / f"results-{experiment}-{participant}.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records))

    def test_round_with_one_winner_that_the_file_names_passes(self) -> None:
        (self.directory / "atomic-0.lock").write_text("1")
        self.write("atomic", 0, [atomic_record(0, 0, "exists")])
        self.write("atomic", 1, [atomic_record(0, 1, "created")])
        summary = lock_race.analyze_atomic(self.directory, 2, 5)
        self.assertEqual(0, summary["failed_rounds"])
        self.assertEqual(1, summary["rounds"])

    def test_rounds_without_exactly_one_winner_or_with_the_wrong_content_fail(self) -> None:
        for r in range(3):
            (self.directory / f"atomic-{r}.lock").write_text("1")
        self.write("atomic", 0, [atomic_record(0, 0, "created"), atomic_record(1, 0, "exists"), atomic_record(2, 0, "created")])
        self.write("atomic", 1, [atomic_record(0, 1, "created"), atomic_record(1, 1, "exists"), atomic_record(2, 1, "exists")])
        summary = lock_race.analyze_atomic(self.directory, 2, 5)
        self.assertEqual((3, 1, 1, 1), (summary["failed_rounds"], summary["multi_winner"], summary["no_winner"], summary["content_does_not_name_winner"]))

    def test_round_missing_a_participant_is_incomplete_not_passed(self) -> None:
        self.write("atomic", 0, [atomic_record(0, 0, "created", late=0.02)])
        summary = lock_race.analyze_atomic(self.directory, 2, 5)
        self.assertEqual((1, 0), (summary["incomplete_rounds"], summary["failed_rounds"]))

    def test_late_participants_are_counted(self) -> None:
        (self.directory / "atomic-0.lock").write_text("0")
        self.write("atomic", 0, [atomic_record(0, 0, "created")])
        self.write("atomic", 1, [atomic_record(0, 1, "exists", late=0.02)])
        self.assertEqual(1, lock_race.analyze_atomic(self.directory, 2, 5)["rounds_with_late_participant"])

    def test_visibility_answers_after_a_returned_are_checked_and_earlier_ones_are_ambiguous(self) -> None:
        self.write("visible", 0, [visible_record(0, "create", 0, "created", 1.0, 1.001), visible_record(0, "unlink", 0, "removed", 2.0, 2.001),
                                  visible_record(1, "create", 0, "created", 3.0, 3.001), visible_record(1, "unlink", 0, "removed", 4.0, 4.001)])
        self.write("visible", 1, [visible_record(0, "create", 1, "exists", 1.011, 1.012), visible_record(0, "unlink", 1, "created", 2.011, 2.012),
                                  visible_record(1, "create", 1, "created", 3.0005, 3.0006, 0.0), visible_record(1, "unlink", 1, "exists", 4.0005, 4.0006, 0.0)])
        summary = lock_race.analyze_visible(self.directory)
        self.assertEqual((2, 2, 0), (summary["steps_checked"], summary["steps_ambiguous"], summary["wrong_answers"]))

    def test_stale_answers_are_wrong_and_the_longest_delay_is_reported(self) -> None:
        self.write("visible", 0, [visible_record(0, "create", 0, "created", 1.0, 1.001), visible_record(0, "unlink", 0, "removed", 2.0, 2.001)])
        self.write("visible", 1, [visible_record(0, "create", 1, "created", 1.011, 1.012, 100.0), visible_record(0, "unlink", 1, "exists", 2.011, 2.012, 100.0)])
        summary = lock_race.analyze_visible(self.directory)
        self.assertEqual((2, [100], 100), (summary["wrong_answers"], summary["delays_ms_with_a_wrong_answer"], summary["longest_delay_ms_with_a_wrong_answer"]))

    def test_step_where_a_failed_is_not_compared(self) -> None:
        self.write("visible", 0, [visible_record(0, "create", 0, "exists", 1.0, 1.001)])
        self.write("visible", 1, [visible_record(0, "create", 1, "exists", 1.011, 1.012)])
        summary = lock_race.analyze_visible(self.directory)
        self.assertEqual((0, 1, 0), (summary["steps_checked"], summary["steps_where_a_failed"], summary["wrong_answers"]))


class TestControlClass(unittest.TestCase):
    """The positive control, with the race forced: both participants check before either one writes."""

    def test_check_then_create_has_two_winners_when_both_check_before_either_writes(self) -> None:
        barrier = threading.Barrier(2, timeout=10)
        real_exists = pathlib.Path.exists

        def exists_then_wait(path: pathlib.Path) -> bool:
            result = real_exists(path)
            barrier.wait()
            return result

        with tempfile.TemporaryDirectory() as directory_str:
            directory = pathlib.Path(directory_str)
            lock_path = directory / "atomic-0.lock"
            answers: dict[int, str] = dict()

            def create(i: int) -> None:
                answers[i] = lock_race.create_check_then_create(lock_path, str(i))

            with unittest.mock.patch.object(pathlib.Path, "exists", exists_then_wait):
                threads = [threading.Thread(target=create, args=(i,)) for i in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
            self.assertEqual({0: "created", 1: "created"}, answers)
            for i in range(2):
                (directory / f"results-atomic-{i}.jsonl").write_text(json.dumps(atomic_record(0, i, answers[i])) + "\n")
            summary = lock_race.analyze_atomic(directory, 2, 5)
        self.assertEqual((1, 1), (summary["failed_rounds"], summary["multi_winner"]))


class TestLocalRunClass(unittest.TestCase):
    """Runs the script as processes on the local filesystem."""

    def local(self, *args: str) -> tuple[int, list[dict[str, typing.Any]]]:
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as out:
            code = lock_race.main(["local", "--dir", directory, "--start-in", "0.3", "--period-ms", "20", *args])
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def test_exclusive_create_has_one_winner_per_round_with_and_without_a_stagger(self) -> None:
        for dt_ms in ("0", "5"):
            with self.subTest(dt_ms=dt_ms):
                code, (summary,) = self.local("--participants", "3", "--rounds", "20", "--dt-ms", dt_ms)
                self.assertEqual((0, 20, 0), (code, summary["rounds"], summary["failed_rounds"]))

    def test_check_then_create_mode_runs_and_a_single_participant_cannot_race_itself(self) -> None:
        code, (summary,) = self.local("--participants", "1", "--rounds", "5", "--mode", "check-then-create")
        self.assertEqual((0, 5, 0), (code, summary["rounds"], summary["failed_rounds"]))

    def test_visibility_run_on_a_local_filesystem_has_no_wrong_answer(self) -> None:
        code, (summary,) = self.local("--participants", "2", "--experiment", "visible", "--rounds", "3", "--delays", "0,1,10")
        self.assertEqual((0, 0), (code, summary["wrong_answers"]))
        self.assertGreater(summary["steps_checked"], 0)

    def test_visible_experiment_needs_two_participants(self) -> None:
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            lock_race.main(["local", "--dir", "x", "--participants", "3", "--experiment", "visible"])
