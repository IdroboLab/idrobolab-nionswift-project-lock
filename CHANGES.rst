Changelog (idrobolab-nionswift-project-lock)
============================================

1.0.0 (unreleased)
------------------
- Lock file ``<project>.nsproj.lock`` beside the project, created with ``O_CREAT | O_EXCL`` when a project is opened and removed when it is closed.
- "Project In Use" and "Project Lock Expired" dialogs, with take-over after a crash.
- Slurm lease: the lock records the job and its expected end, and a lock whose job is over can be taken over with one click.
- Compatibility guard: nothing is installed, and the user is told, when the installed nionswift is outside the supported range (nionswift 16.18).
