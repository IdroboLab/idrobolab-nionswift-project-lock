# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Race test of the lock file's atomic create (`O_CREAT | O_EXCL`) on a shared filesystem, across processes and hosts.

Every participant runs the same command with its own --id, on the node it is to test, with one shared --start (epoch
seconds in the future, the same wall clock for all: `--start $(( $(date +%s) + 60 ))`). Rounds are scheduled on the wall
clock from there, so the participants meet at a barrier of the filesystem's own time resolution plus the clock skew
between the nodes, which is a limit of the test and is reported as "late".

    lock_race.py run --dir DIR --id I --participants P --start EPOCH [options]     one participant
    lock_race.py analyze --dir DIR --participants P                                 read all results, print the verdict
    lock_race.py local --dir DIR --participants P [options]                         run P local processes, then analyze

Experiments (--experiment):

atomic    Each round uses a fresh path. All participants try to create it at the barrier (participant I at barrier +
          a random time in [0, --dt-ms]); exactly one must win, and the file must name the winner.
visible   (two participants: 0 = A, 1 = B) One reused path, one delay d per round, cycling through --delays. A creates
          the path; B tries `O_EXCL` d later and must be told it exists. Then A removes the path; B tries d later
          and must succeed. An answer counts only if B started after A's call returned (by the wall clock).

--mode check-then-create replaces the atomic create by "if not exists, create": the positive control, which must show
rounds with several winners wherever `O_EXCL` shows none.

`analyze` exits 0 when no round failed, 1 otherwise (and for the positive control that is the expected result).

Manual step, once per shared project directory (the experiments above run as one user): user A creates a lock file there
(`lock_race.py run` leaves `atomic-0.lock`, or `touch X.nsproj.lock`); user B, logged in on another node, tries
`rm` of it and records the result, removed or permission denied. It says whether a user can clear another user's
stale lock by hand, which decides whether "Open Anyway" can take over a lock of someone else.
"""

import argparse
import errno
import json
import os
import pathlib
import random
import subprocess
import sys
import time
import typing

DEFAULT_DELAYS_MS = (0, 1, 10, 100, 1000, 5000)
GUARD = 0.2  # seconds between the steps of a visibility round


def wait_until(t: float) -> float:
    """Block until wall-clock time t, spinning for the last 2 ms; returns how many seconds late the call returned."""
    while (remaining := t - time.time()) > 0.002:
        time.sleep(remaining - 0.002)
    while time.time() < t:
        pass
    return time.time() - t


def create_exclusive(path: pathlib.Path, content: str) -> str:
    """Create path with O_EXCL as the plug-in does; returns "created", "exists" or "error:<errno name>"."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return "exists"
    except OSError as e:
        return f"error:{errno.errorcode.get(e.errno or 0, e.errno)}"
    with os.fdopen(fd, "w") as f:
        f.write(content)
    return "created"


def create_check_then_create(path: pathlib.Path, content: str) -> str:
    """The positive control: the race that O_EXCL closes."""
    if path.exists():
        return "exists"
    path.write_text(content)
    return "created"


def remove(path: pathlib.Path) -> str:
    try:
        path.unlink()
    except FileNotFoundError:
        return "gone"
    except OSError as e:
        return f"error:{errno.errorcode.get(e.errno or 0, e.errno)}"
    return "removed"


def run_atomic(args: argparse.Namespace, records: list[dict[str, typing.Any]]) -> None:
    create = create_check_then_create if args.mode == "check-then-create" else create_exclusive
    for r in range(args.rounds):
        path = args.dir / f"atomic-{r}.lock"
        offset = random.Random(f"{args.seed}/{r}/{args.id}").uniform(0, args.dt_ms) / 1000
        late = wait_until(args.start + r * args.period_ms / 1000 + offset)
        t0 = time.time()
        answer = create(path, str(args.id))
        records.append({"experiment": "atomic", "round": r, "id": args.id, "answer": answer, "t0": t0, "t1": time.time(), "late": late})


def run_visible(args: argparse.Namespace, records: list[dict[str, typing.Any]]) -> None:
    path = args.dir / "visible.lock"
    base = args.start
    for r in range(args.rounds):
        d = args.delays_ms[r % len(args.delays_ms)] / 1000
        t_create = base
        t_unlink = t_create + d + GUARD
        t_clean = t_unlink + d + GUARD
        wait = d if args.id == 1 else 0.0  # B asks d after A acts
        for phase, t in (("create", t_create), ("unlink", t_unlink)):
            late = wait_until(t + wait)
            t0 = time.time()
            if args.id == 0:
                answer = create_exclusive(path, "A") if phase == "create" else remove(path)
            else:
                answer = create_exclusive(path, "B")
            records.append({"experiment": "visible", "phase": phase, "round": r, "id": args.id, "delay_ms": d * 1000, "answer": answer, "t0": t0, "t1": time.time(), "late": late})
        wait_until(t_clean)
        remove(path)  # what B created, or A's after a stale answer; both try
        base = t_clean + GUARD


def run(args: argparse.Namespace) -> None:
    args.dir.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, typing.Any]] = list()
    if args.experiment == "atomic":
        run_atomic(args, records)
    else:
        run_visible(args, records)
    (args.dir / f"results-{args.experiment}-{args.id}.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records))


def load(directory: pathlib.Path, experiment: str) -> list[dict[str, typing.Any]]:
    return [json.loads(line) for path in sorted(directory.glob(f"results-{experiment}-*.jsonl")) for line in path.read_text().splitlines()]


def analyze_atomic(directory: pathlib.Path, participants: int, max_late_ms: float) -> dict[str, typing.Any]:
    rounds: dict[int, list[dict[str, typing.Any]]] = dict()
    for record in load(directory, "atomic"):
        rounds.setdefault(record["round"], []).append(record)
    failures: list[int] = list()
    multi_winner = no_winner = wrong_content = incomplete = late_rounds = 0
    for r, records in sorted(rounds.items()):
        if len(records) != participants:
            incomplete += 1
            continue
        late_rounds += any(record["late"] * 1000 > max_late_ms for record in records)
        winners = [record["id"] for record in records if record["answer"] == "created"]
        content = (directory / f"atomic-{r}.lock").read_text() if (directory / f"atomic-{r}.lock").exists() else None
        if len(winners) > 1:
            multi_winner += 1
        elif not winners:
            no_winner += 1
        elif content != str(winners[0]):
            wrong_content += 1
        else:
            continue
        failures.append(r)
    return {"experiment": "atomic", "rounds": len(rounds), "failed_rounds": len(failures), "multi_winner": multi_winner, "no_winner": no_winner,
            "content_does_not_name_winner": wrong_content, "incomplete_rounds": incomplete, "rounds_with_late_participant": late_rounds, "first_failed_rounds": failures[:10]}


def analyze_visible(directory: pathlib.Path) -> dict[str, typing.Any]:
    steps: dict[tuple[int, str], dict[int, dict[str, typing.Any]]] = dict()
    for record in load(directory, "visible"):
        steps.setdefault((record["round"], record["phase"]), dict())[record["id"]] = record
    wrong: list[dict[str, typing.Any]] = list()
    ambiguous = checked = a_failed = 0
    for (r, phase), pair in sorted(steps.items()):
        if len(pair) != 2:
            continue
        a, b = pair[0], pair[1]
        if a["answer"] not in ("created", "removed"):  # A's own step failed: nothing to compare
            a_failed += 1
            continue
        if b["t0"] < a["t1"]:  # B asked before A's call returned: either answer is right
            ambiguous += 1
            continue
        checked += 1
        expected = "exists" if phase == "create" else "created"
        if b["answer"] != expected:
            wrong.append({"round": r, "phase": phase, "delay_ms": b["delay_ms"], "answer": b["answer"], "seconds_after_a": b["t0"] - a["t1"]})
    delays = sorted({int(w["delay_ms"]) for w in wrong})
    return {"experiment": "visible", "steps_checked": checked, "steps_ambiguous": ambiguous, "steps_where_a_failed": a_failed, "wrong_answers": len(wrong), "delays_ms_with_a_wrong_answer": delays,
            "longest_delay_ms_with_a_wrong_answer": delays[-1] if delays else None, "first_wrong_answers": wrong[:10]}


def analyze(args: argparse.Namespace) -> int:
    summaries = list()
    if list(args.dir.glob("results-atomic-*.jsonl")):
        summaries.append(analyze_atomic(args.dir, args.participants, args.max_late_ms))
    if list(args.dir.glob("results-visible-*.jsonl")):
        summaries.append(analyze_visible(args.dir))
    for summary in summaries:
        print(json.dumps(summary))
    failed = sum(s.get("failed_rounds", 0) + s.get("wrong_answers", 0) for s in summaries)
    return 1 if failed else 0


def local(args: argparse.Namespace) -> int:
    start = time.time() + args.start_in
    script = str(pathlib.Path(__file__).resolve())
    common = ["--dir", str(args.dir), "--participants", str(args.participants), "--start", str(start), "--experiment", args.experiment, "--mode", args.mode,
              "--rounds", str(args.rounds), "--period-ms", str(args.period_ms), "--dt-ms", str(args.dt_ms), "--seed", args.seed,
              "--delays", ",".join(str(d) for d in args.delays_ms)]
    processes = [subprocess.Popen([sys.executable, script, "run", "--id", str(i), *common]) for i in range(args.participants)]
    if any(process.wait() for process in processes):
        raise SystemExit("a participant failed")
    return analyze(args)


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "analyze", "local"))
    parser.add_argument("--dir", type=pathlib.Path, required=True, help="directory on the filesystem under test, empty at the start")
    parser.add_argument("--participants", type=int, required=True)
    parser.add_argument("--id", type=int, default=0)
    parser.add_argument("--start", type=float, default=0.0, help="epoch seconds of round 0, the same for all participants")
    parser.add_argument("--experiment", choices=("atomic", "visible"), default="atomic")
    parser.add_argument("--mode", choices=("excl", "check-then-create"), default="excl")
    parser.add_argument("--rounds", type=int, default=1000)
    parser.add_argument("--period-ms", type=float, default=50, help="atomic: time between rounds")
    parser.add_argument("--dt-ms", type=float, default=0, help="atomic: participants arrive at a random time within this window after the barrier")
    parser.add_argument("--delays", default=",".join(str(d) for d in DEFAULT_DELAYS_MS), help="visible: delays d in ms, one per round, cycled")
    parser.add_argument("--start-in", type=float, default=2, help="local: seconds from now to round 0")
    parser.add_argument("--seed", default="0")
    parser.add_argument("--max-late-ms", type=float, default=5, help="analyze: a participant later than this at the barrier is counted")
    args = parser.parse_args(argv)
    args.delays_ms = [float(d) for d in args.delays.split(",")]
    if args.command == "run" and args.start <= 0:
        parser.error("run needs --start")
    if args.experiment == "visible" and args.participants != 2:
        parser.error("the visible experiment has two participants")
    return args


def main(argv: list[str]) -> int:
    args = parse(argv)
    if args.command == "run":
        run(args)
        return 0
    return local(args) if args.command == "local" else analyze(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
