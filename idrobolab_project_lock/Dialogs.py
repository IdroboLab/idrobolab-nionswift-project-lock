"""The dialogs that tell the user a project's lock file exists, and the take-over that follows.

Derived in part from the lock-file patch to Nion Swift, nion-software/nionswift#2026 (Nion Software, GPL-3.0-only).
The texts of the "Project In Use" and "Open Project Anyway?" dialogs, and the order in which the dialogs and the
project switch complete, come from it.

A label in auto-text mode decides from its first line only whether the whole message is rich text. So the first line of
each message is fixed text, and every field of the lock file, which another user wrote, is cleaned before it is shown.
"""

from __future__ import annotations

# standard libraries
import gettext
import os
import typing

# third party libraries
# None

# local libraries
from idrobolab_project_lock import ProjectLock

if typing.TYPE_CHECKING:
    from nion.swift import Application

_ = gettext.gettext

ErrorDialogFn = typing.Callable[..., None]  # (application, title, message, *, completion_fn): Swift's own error dialog


def _holder_lines(holder: ProjectLock.LockHolder, status: ProjectLock.LockStatus) -> list[str]:
    clean = ProjectLock.clean
    pid = "?" if holder.pid is None else holder.pid
    lines = [_("Lock held by {user}@{host} (pid {pid}) since {time}.").format(
        user=clean(holder.user or "?"), host=clean(holder.host or "?"), pid=clean(pid), time=clean(holder.time or "?"))]
    if holder.slurm_job_id:
        parts = [_("Slurm job {job}").format(job=clean(holder.slurm_job_id))]
        if holder.slurm_cluster and holder.slurm_cluster != os.environ.get("SLURM_CLUSTER_NAME", ""):
            parts.append(_("cluster {cluster}").format(cluster=clean(holder.slurm_cluster)))
        if status.slurm_state:
            parts.append(_("Slurm reports {state}").format(state=clean(status.slurm_state)))
        if holder.lease is not None:
            parts.append(_("expected to end {time}").format(time=clean(holder.lease_until)))
        lines.append(", ".join(parts))
    return lines


def _squeue_guidance(holder: ProjectLock.LockHolder) -> list[str]:
    if holder.slurm_job_id:
        command = f"squeue -j {ProjectLock.clean(holder.slurm_job_id)}"
    elif os.environ.get("SLURM_JOB_ID") and holder.user and len(holder.user) <= ProjectLock.MAX_FIELD_CHARS and ProjectLock.USER_PATTERN.fullmatch(holder.user):
        command = f"squeue -u {holder.user}"
    else:
        return []
    return [_("On a cluster, check whether that session is still running with `{command}`.").format(command=command)]


def _expired_reason(holder: ProjectLock.LockHolder, status: ProjectLock.LockStatus) -> str:
    job = _("Its Slurm job {job}").format(job=ProjectLock.clean(holder.slurm_job_id)) if holder.slurm_job_id else _("It")
    if status.source == "lease":
        return _("{job} was expected to end {time}; that time has passed and Slurm could not be asked.").format(
            job=job, time=ProjectLock.clean(holder.lease_until))
    state = ProjectLock.clean(status.slurm_state) if status.slurm_state else _("no longer known to Slurm")
    return _("{job} is no longer running ({state}).").format(job=job, state=state)


def make_message(error: ProjectLock.ProjectLockedError, status: ProjectLock.LockStatus) -> str:
    """The text of the "Project In Use" (live lock) or "Project Lock Expired" dialog."""
    holder = error.owner
    path = ProjectLock.clean(error.project_reference.path, None)
    if status.expired:
        first = _("The lock on this project has expired.")
        lines = _holder_lines(holder, status) + [_expired_reason(holder, status), _("Choose Open to take over the lock.")]
    else:
        first = _("This project is in use. Opening it in two places at once can lose data.")
        lines = _holder_lines(holder, status) + _squeue_guidance(holder) + [_("Choose Open Anyway only if that instance is no longer running.")]
    return "\n".join([first + "\n"] + lines + [path, _("(IdroboLab project-lock plug-in)")])


def show_lock_dialog(app: Application.Application, error: ProjectLock.ProjectLockedError, completion_fn: typing.Optional[typing.Callable[[], None]],
                     show_error_dialog: ErrorDialogFn) -> None:
    """Ask whether to open a project whose lock file exists, and open it if the user takes the lock over.

    Cancel (at either question) calls completion_fn, which shows Choose Project, and leaves the lock alone. A live lock
    asks twice, an expired one once. While the dialogs are open and no window is, the application must not quit, so the
    prevent close state is entered here and exited only after the completion has opened the next window.
    """
    status = ProjectLock.check_holder(error.owner)

    def finish(confirmed: bool) -> None:
        try:
            if not confirmed:
                if callable(completion_fn):
                    completion_fn()
            else:
                take_over(app, error, completion_fn, show_error_dialog)
        finally:
            app._exit_prevent_close_state()

    def handle_first(open_it: bool) -> None:
        if not open_it or status.expired:
            finish(open_it)
            return
        try:
            app.show_ok_cancel_dialog(_("Open Project Anyway?"),
                                      ProjectLock.wrap(_("The other instance may still be using this project. Opening it in two places at once can overwrite that instance's changes."), ProjectLock.OK_CANCEL_DIALOG_CHARS),
                                      ok_text=_("Open Anyway"), completion_fn=finish)
        except Exception:
            app._exit_prevent_close_state()
            raise

    title, ok_text = (_("Project Lock Expired"), _("Open")) if status.expired else (_("Project In Use"), _("Open Anyway"))
    app._enter_prevent_close_state()
    try:
        app.show_ok_cancel_dialog(title, ProjectLock.wrap(make_message(error, status), ProjectLock.OK_CANCEL_DIALOG_CHARS), ok_text=ok_text, completion_fn=handle_first)
    except Exception:
        app._exit_prevent_close_state()
        raise


def take_over(app: Application.Application, error: ProjectLock.ProjectLockedError, completion_fn: typing.Optional[typing.Callable[[], None]],
              show_error_dialog: ErrorDialogFn) -> None:
    """Remove the lock the user was shown and open the project, which creates this instance's lock.

    If another instance replaced the lock while the dialogs were open, ask again about the new one. If the lock cannot
    be removed, the project does not open.
    """
    try:
        replaced = ProjectLock.clear_lock(error.lock_path, error.owner)
    except OSError:
        show_error_dialog(app, _("Error Opening Project"), ProjectLock.wrap(_("Unable to open project.") + f"\n{error.lock_path}", ProjectLock.OK_DIALOG_CHARS), completion_fn=completion_fn)
        return
    if replaced is None:
        app.switch_project_reference(error.project_reference)
    else:
        show_lock_dialog(app, ProjectLock.ProjectLockedError(error.lock_path, replaced, error.project_reference), completion_fn, show_error_dialog)
