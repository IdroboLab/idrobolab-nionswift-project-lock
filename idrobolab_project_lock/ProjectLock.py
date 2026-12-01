"""The lock file of a project: creating, reading and releasing it, and deciding whether its holder is still there.

The lock is a file `<project file name>.lock` beside the project index, created with `O_CREAT | O_EXCL`. It holds one
JSON object naming the user, host and process, and inside a Slurm job the job and its expected end (the lease).
It is advisory: a failure to create it never keeps a project from opening.

Another instance's lock file is data, not instructions: every field read from it is checked for its type, capped in
size, and shown only after `clean`.
"""

from __future__ import annotations

# standard libraries
import dataclasses
import datetime
import errno
import getpass
import json
import logging
import os
import pathlib
import re
import socket
import stat
import subprocess
import textwrap
import time
import typing

# third party libraries
# None

# local libraries
if typing.TYPE_CHECKING:
    from nion.swift.model import Profile

LOCK_SUFFIX = ".lock"
MAX_LOCK_BYTES = 4096
MAX_FIELD_CHARS = 64
RETRY_DELAY = 0.1  # seconds before the one retry of a create or unlink that a delete-pending file can fail
SQUEUE_TIMEOUT = 5.0  # seconds
EXPIRY_GRACE = datetime.timedelta(minutes=5)  # for clock differences, and for checkers that cannot run squeue
# characters per dialog line: nionui's dialogs give their message label a fixed width (380 points with OK and Cancel, 300
# with OK alone) and no word wrap, and clip longer lines; on Qt the 380-point label clipped a line of digits at 66 characters
OK_CANCEL_DIALOG_CHARS = 56
OK_DIALOG_CHARS = 44

# job states after which a job never runs again; every other state counts as live.
DEAD_STATES = frozenset({"BOOT_FAIL", "CANCELLED", "COMPLETED", "DEADLINE", "FAILED", "NODE_FAIL", "OUT_OF_MEMORY", "TIMEOUT", "REVOKED"})

_STATE_PATTERN = re.compile(r"[A-Z_]+")
USER_PATTERN = re.compile(r"[A-Za-z0-9._-]+")

_T = typing.TypeVar("_T")


def get_lock_path(project_path: pathlib.Path) -> pathlib.Path:
    """The lock file of a project index; the suffix is appended, since project names can contain periods."""
    return project_path.with_name(project_path.name + LOCK_SUFFIX)


def clean(value: object, limit: int | None = MAX_FIELD_CHARS, markup: bool = False) -> str:
    """Make text fit for a dialog: no control characters or newlines, no `<` or `&` unless markup, and at most `limit` characters (no limit for None)."""
    return "".join(c for c in str(value) if c.isprintable() and (markup or c not in "<&"))[:limit]


def wrap(message: str, width: int) -> str:
    """Break each line of a dialog message into lines of at most `width` characters, at spaces, or inside a word (a path) longer than that."""
    return "\n".join(textwrap.fill(line, width, break_on_hyphens=False) for line in message.split("\n"))


def is_digits(value: object) -> bool:
    return isinstance(value, str) and value.isascii() and value.isdigit()


@dataclasses.dataclass(frozen=True)
class LockHolder:
    """What a lock file says about the instance that wrote it.

    raw is the bytes read (at most MAX_LOCK_BYTES + 1). Every other field is None when it is absent or of the wrong type.
    """
    raw: bytes
    user: str | None = None
    host: str | None = None
    pid: int | None = None
    time: str | None = None
    lease_until: str | None = None
    slurm_job_id: str | None = None
    slurm_cluster: str | None = None

    @property
    def lease(self) -> datetime.datetime | None:
        """The end of the lease, or None (no expiry) when it is absent or not a time with a UTC offset."""
        if self.lease_until is None:
            return None
        try:
            lease = datetime.datetime.fromisoformat(self.lease_until)
        except ValueError:
            return None
        return lease if lease.tzinfo is not None else None


def parse_holder(raw: bytes) -> LockHolder | None:
    """Read the fields of a lock file; None when the bytes are not a JSON object."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None

    def text(key: str) -> str | None:
        value = data.get(key)
        return value if isinstance(value, str) else None

    pid = data.get("pid")
    job_id = text("slurm_job_id")
    return LockHolder(raw, user=text("user"), host=text("host"), pid=pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
                      time=text("time"), lease_until=text("lease_until"), slurm_job_id=job_id if is_digits(job_id) else None,
                      slurm_cluster=text("slurm_cluster"))


def _read_bytes(lock_path: pathlib.Path) -> bytes | None:
    """The first MAX_LOCK_BYTES + 1 bytes of the lock file; None when it does not exist, empty when it cannot be read.

    A file that is not a regular file (a FIFO, a device) cannot be a lock this plug-in wrote and could block the read:
    it is opened without blocking, not read, and counts as empty.
    """
    try:
        fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError:
        return b""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return b""
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(MAX_LOCK_BYTES + 1)
    except OSError:
        return b""
    finally:
        os.close(fd)


def read_holder(lock_path: pathlib.Path) -> LockHolder | None:
    """Read the holder of a lock file; None when the file is gone.

    Empty or unparsable bytes are read once more after RETRY_DELAY (the writer may be between create and write), and
    then count as a holder with no known fields. So does a lock larger than MAX_LOCK_BYTES.
    """
    raw = _read_bytes(lock_path)
    if raw is not None and len(raw) <= MAX_LOCK_BYTES and parse_holder(raw) is None:
        time.sleep(RETRY_DELAY)
        raw = _read_bytes(lock_path)
    if raw is None:
        return None
    return (parse_holder(raw) if len(raw) <= MAX_LOCK_BYTES else None) or LockHolder(raw)


def _retry_once(fn: typing.Callable[[], _T]) -> _T:
    """Call fn; after a PermissionError or EBUSY (a delete-pending file on Windows or SMB) call it once more after RETRY_DELAY."""
    try:
        return fn()
    except PermissionError:
        pass
    except OSError as e:
        if e.errno != errno.EBUSY:
            raise
    time.sleep(RETRY_DELAY)
    return fn()


class ProjectLockedError(Exception):
    """The project's lock file exists; another instance may have the project open.

    lock_path is the lock file, owner what it says (a LockHolder), project_reference the project that was being opened.
    """

    def __init__(self, lock_path: pathlib.Path, owner: LockHolder, project_reference: Profile.ProjectReference) -> None:
        super().__init__(f"Project is locked by another instance ({lock_path.name})")
        self.lock_path = lock_path
        self.owner = owner
        self.project_reference = project_reference


def _get_user() -> str | None:
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return None


def _slurm_job_id() -> str | None:
    job_id = os.environ.get("SLURM_JOB_ID", "")
    return job_id if is_digits(job_id) else None


def _run_squeue(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(["squeue", "-h", *args], capture_output=True, text=True, errors="replace", timeout=SQUEUE_TIMEOUT, env=env)
    except (OSError, subprocess.SubprocessError):  # no squeue, or it did not answer in time
        return None


def _epoch(value: str) -> int | None:
    """Seconds since the epoch from a string of digits; None for anything else, 0 included."""
    try:
        return int(value) or None if is_digits(value) else None
    except ValueError:  # more digits than int accepts
        return None


def _lease_until(job_id: str) -> str | None:
    """The end of this Slurm job as a time with its UTC offset, or None when Slurm gives none (no limit, no squeue)."""
    end = _epoch(os.environ.get("SLURM_JOB_END_TIME", ""))
    if end is None:
        done = _run_squeue(["-j", job_id, "-o", "%e"], {**os.environ, "SLURM_TIME_FORMAT": "%s"})
        end = _epoch(done.stdout.strip()) if done and done.returncode == 0 else None
    try:
        return datetime.datetime.fromtimestamp(end).astimezone().isoformat(timespec="seconds") if end else None
    except (OverflowError, ValueError, OSError):
        return None


def _make_contents() -> bytes:
    contents: dict[str, typing.Any] = {"user": _get_user() or "unknown", "host": socket.gethostname(), "pid": os.getpid(),
                                       "time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "lease_until": None}
    job_id = _slurm_job_id()
    if job_id:
        contents["lease_until"] = _lease_until(job_id)
        contents["slurm_job_id"] = job_id
        cluster = os.environ.get("SLURM_CLUSTER_NAME", "")
        if cluster:
            contents["slurm_cluster"] = cluster
    return json.dumps(contents).encode("utf-8")


def _locked(lock_path: pathlib.Path, project_reference: Profile.ProjectReference) -> ProjectLockedError:
    return ProjectLockedError(lock_path, read_holder(lock_path) or LockHolder(b""), project_reference)


def _not_created(lock_path: pathlib.Path, error: OSError) -> None:
    logging.getLogger("loader").warning(f"Project lock not created {lock_path} ({error})")


class ProjectLock:
    """A lock file this instance created. release removes it, unless another instance has replaced it."""

    def __init__(self, lock_path: pathlib.Path, contents: bytes) -> None:
        self.__lock_path = lock_path
        self.__contents = contents

    @classmethod
    def acquire(cls, lock_path: pathlib.Path, project_reference: Profile.ProjectReference) -> ProjectLock | None:
        """Create the lock file with this instance's user, host, process, time and lease.

        Raises ProjectLockedError if the lock file exists. Any other failure (a read-only directory, a full disk) is
        logged and returns None: the project then opens without a lock.
        """
        if os.path.lexists(lock_path):  # not building the contents (which may ask squeue) for a lock that is there; O_EXCL stays the authority
            raise _locked(lock_path, project_reference)
        contents = _make_contents()
        try:
            fd = _retry_once(lambda: os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        except FileExistsError:
            raise _locked(lock_path, project_reference) from None
        except OSError as e:
            _not_created(lock_path, e)
            return None
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(contents)
        except OSError as e:
            try:
                lock_path.unlink()
            except OSError:
                pass
            _not_created(lock_path, e)
            return None
        return cls(lock_path, contents)

    def release(self) -> None:
        """Remove the lock file if it still holds this instance's bytes. Does nothing the second time."""
        lock_path, contents = self.__lock_path, self.__contents
        self.__contents = b""
        try:
            if contents and _read_bytes(lock_path) == contents:
                lock_path.unlink()
        except OSError:  # on Windows a file another process has open cannot be removed
            pass


def clear_lock(lock_path: pathlib.Path, shown: LockHolder) -> LockHolder | None:
    """Remove the lock file whose holder a dialog showed, so that this instance can create its own.

    Returns None when the lock is gone, or was removed. If another instance has replaced the lock since, nothing is
    removed and the new holder is returned. Raises OSError when the lock cannot be removed.
    """
    current = read_holder(lock_path)
    if current is not None and current.raw != shown.raw:
        return current
    if current is not None:
        try:
            _retry_once(lock_path.unlink)
        except FileNotFoundError:
            pass
    return None


@dataclasses.dataclass(frozen=True)
class LockStatus:
    """Whether a lock's holder is gone, and how that was decided: "slurm" (the job's state), "purged" (Slurm no longer knows the job), "lease" (its end time has passed) or "" (live)."""
    expired: bool
    source: str = ""
    slurm_state: str | None = None


def _ask_slurm(holder: LockHolder) -> LockStatus | None:
    """Steps 1 and 2 of the decision: the state of the holder's job, asked of Slurm. None when Slurm did not give a usable answer."""
    cluster = os.environ.get("SLURM_CLUSTER_NAME", "")
    if not (holder.slurm_job_id and holder.slurm_cluster and holder.slurm_cluster == cluster):
        return None
    # without -t all, squeue prints nothing for a job that has ended and that Slurm has not yet purged
    done = _run_squeue(["-t", "all", "-j", holder.slurm_job_id, "-o", "%T"])
    if done is None:
        return None
    if done.returncode != 0:
        # Slurm forgets a finished job after MinJobAge. PrivateData can hide the live job of another user in the same way.
        return LockStatus(True, "purged") if "Invalid job id specified" in done.stderr and holder.user is not None and holder.user == _get_user() else None
    states = [line.strip() for line in done.stdout.splitlines() if line.strip()]
    if done.stderr.strip() or not states or not all(_STATE_PATTERN.fullmatch(state) for state in states):
        return None
    return LockStatus(all(state in DEAD_STATES for state in states), "slurm", ",".join(dict.fromkeys(states)))


def check_holder(holder: LockHolder) -> LockStatus:
    """Decide whether the holder of a lock is gone (the lock has expired) or may still be there.

    1. The holder's job is asked for its state (same cluster, squeue runnable, a state token printed): a job in a dead
       state means expired, any other state means live, whatever the lease says.
    2. Slurm answering "Invalid job id specified" for it means the job is over and forgotten: expired, but only when
       the lock is this user's own. With PrivateData, Slurm gives the same answer for another user's live job.
    3. Otherwise, when Slurm gave no answer: expired only if the lease ended more than EXPIRY_GRACE ago. A lock without a lease never expires.
    """
    status = _ask_slurm(holder)
    if status is not None:
        return status
    lease = holder.lease
    if lease is not None and lease < datetime.datetime.now(datetime.timezone.utc) - EXPIRY_GRACE:
        return LockStatus(True, "lease")
    return LockStatus(False)
