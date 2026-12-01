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

    def visible_round(self, r: int, b_create: str = "created", b_unlink: str = "exists", **times: float) -> list[list[dict[str, typing.Any]]]:
        """Both participants' records of round r, starting at 10 r seconds; B answers stale unless told otherwise; `times` replaces a call's t0 or t1."""
        t = 10.0 * r
        calls = {"a_create": (t + 1.0, t + 1.001), "b_create": (t + 1.011, t + 1.012), "a_unlink": (t + 2.0, t + 2.001), "b_unlink": (t + 2.011, t + 2.012),
                 "a_clean": (t + 3.0, t + 3.001), "b_clean": (t + 3.0, t + 3.001)}
        for key, value in times.items():
            call, end = key.rsplit("_", 1)
            calls[call] = (value, calls[call][1]) if end == "t0" else (calls[call][0], value)
        return [[visible_record(r, "create", 0, "created", *calls["a_create"]), visible_record(r, "unlink", 0, "removed", *calls["a_unlink"]),
                 visible_record(r, "clean", 0, "gone", *calls["a_clean"])],
                [visible_record(r, "create", 1, b_create, *calls["b_create"]), visible_record(r, "unlink", 1, b_unlink, *calls["b_unlink"]),
                 visible_record(r, "clean", 1, "removed", *calls["b_clean"])]]

    def write_rounds(self, rounds: list[list[list[dict[str, typing.Any]]]], clean: bool = True) -> None:
        for i in range(2):
            self.write("visible", i, [record for a_and_b in rounds for record in a_and_b[i] if clean or record["phase"] != "clean"])

    def test_visibility_answers_after_a_returned_are_checked_and_earlier_ones_are_ambiguous(self) -> None:
        # round 1: B asks 0.5 ms after A's call returned, and its clean-up returns 0.5 ms before A's create of round 2 starts;
        # round 2: B's unlink returns 0.5 ms before A's clean-up starts; all within the default 1 ms allowed for the clocks of two nodes
        self.write_rounds([self.visible_round(0, "exists", "created"), self.visible_round(1, b_create_t0=11.0015, b_unlink_t0=12.0015, b_clean_t1=20.9995),
                           self.visible_round(2, "exists", "created", b_unlink_t1=22.9995)])
        summary = lock_race.analyze_visible(self.directory, 1)
        self.assertEqual((2, 2, 2, 0), (summary["steps_checked"], summary["steps_ambiguous"], summary["steps_off_timetable"], summary["wrong_answers"]))
        summary = lock_race.analyze_visible(self.directory, 0)
        self.assertEqual((6, 0, 0, 2), (summary["steps_checked"], summary["steps_ambiguous"], summary["steps_off_timetable"], summary["wrong_answers"]))

    def test_stale_answers_are_wrong_and_the_longest_delay_is_reported(self) -> None:
        self.write("visible", 0, [visible_record(0, "create", 0, "created", 1.0, 1.001), visible_record(0, "unlink", 0, "removed", 2.0, 2.001),
                                  visible_record(0, "clean", 0, "gone", 3.0, 3.001)])
        self.write("visible", 1, [visible_record(0, "create", 1, "created", 1.011, 1.012, 100.0), visible_record(0, "unlink", 1, "exists", 2.011, 2.012, 100.0),
                                  visible_record(0, "clean", 1, "removed", 3.0, 3.001)])
        summary = lock_race.analyze_visible(self.directory, 1)
        self.assertEqual((2, [100], 100), (summary["wrong_answers"], summary["delays_ms_with_a_wrong_answer"], summary["longest_delay_ms_with_a_wrong_answer"]))

    def test_steps_where_b_s_calls_overlap_a_s_calls_are_not_compared(self) -> None:
        # round 0: B's clean-up returns after A's create of round 1 started, which takes that create off; round 1: B's create
        # returns after A's unlink started, which takes round 1's unlink off; round 2: A's create takes 0.9 s and B asks after it
        # returned, which is compared; round 3: B's create returns after A's unlink started, which takes both steps off;
        # round 4: B's unlink returns after A's clean-up started, which takes the unlink off
        self.write_rounds([self.visible_round(0, b_clean_t1=11.5), self.visible_round(1, b_create_t1=12.5),
                           self.visible_round(2, a_create_t1=21.9, b_create_t0=21.95, b_create_t1=21.951), self.visible_round(3, b_create_t1=32.5),
                           self.visible_round(4, b_unlink_t1=43.5, b_clean_t0=43.6, b_clean_t1=43.7)])
        summary = lock_race.analyze_visible(self.directory, 1)
        self.assertEqual((5, 5, 5), (summary["steps_off_timetable"], summary["steps_checked"], summary["wrong_answers"]))

    def test_steps_after_an_unrecorded_clean_up_are_not_compared(self) -> None:
        # results written before the clean-up was recorded: the creates after round 0 have no B call before them, and the
        # unlinks no A call after them
        self.write_rounds([self.visible_round(0), self.visible_round(1), self.visible_round(2)], clean=False)
        summary = lock_race.analyze_visible(self.directory, 1)
        self.assertEqual((5, 1), (summary["steps_off_timetable"], summary["steps_checked"]))

    def test_visibility_run_that_compared_no_step_fails(self) -> None:
        self.write_rounds([self.visible_round(1, "exists", "created", b_create_t1=12.5)], clean=False)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(1, lock_race.main(["analyze", "--dir", str(self.directory), "--participants", "2"]))
        self.assertEqual((0, 2, 0), tuple(json.loads(out.getvalue())[key] for key in ("steps_checked", "steps_off_timetable", "wrong_answers")))

    def test_a_s_failed_call_is_wrong_unless_b_may_have_acted_first(self) -> None:
        # round 0: B's create starts before A's returned and wins; round 1: A's create says the path exists although both
        # clean-ups returned before it started, and its unlink says the path is gone
        rounds = [self.visible_round(0, "created", "created", b_create_t0=1.0005, b_create_t1=1.002), self.visible_round(1, "exists", "created")]
        for i, phase, answer in ((0, 0, "exists"), (1, 0, "exists"), (1, 1, "gone")):
            rounds[i][0][phase]["answer"] = answer
        self.write_rounds(rounds)
        summary = lock_race.analyze_visible(self.directory, 1)
        self.assertEqual((3, 1, 2), (summary["steps_checked"], summary["steps_ambiguous"], summary["wrong_answers"]))
        self.assertEqual([(1, "create", "A", "exists"), (1, "unlink", "A", "gone")],
                         [(w["round"], w["phase"], w["participant"], w["answer"]) for w in summary["first_wrong_answers"]])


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
