# idrobolab-nionswift-project-lock

Third-party plug-in for Nion Swift, not made or supported by Nion/Bruker.

Nion Swift does not stop a second instance from opening a project that another instance has open, and two
instances writing one project can lose data. This plug-in writes a small lock file beside the project when a
project is opened, warns before a project that has a lock file is opened a second time, names the user, host and
process that hold it, and offers to take the lock over after a crash.

Nion did not take this into Swift itself (nion-software/nionswift#2026). The plug-in is built from the patch that was
proposed there: same lock file, same dialogs, installed by wrapping Swift's project open and close when the plug-in
loads.

## Install

Into the environment that holds Nion Swift, naming the environment by path:

```
uv pip install -p <venv> idrobolab-nionswift-project-lock
```

(or `python -m pip install idrobolab-nionswift-project-lock` in an activated environment). Swift finds the plug-in
at the next start; no setting is needed. Check the Output panel or the log for the plug-in:
`Plug-in 'idrobolab_project_lock_ui' ...` must not say `NOT loaded`.

The plug-in declares the nionswift releases it was tested with (`nionswift >=16.18,<16.19`). The version range does
not hold back an upgrade, so **upgrade Swift and the plug-in in one command**:

```
uv pip install -p <venv> -U nionswift idrobolab-nionswift-project-lock
```

A Swift outside the declared range is not wrapped. The plug-in then logs `Project lock plug-in inactive: ...` on the
`loader` logger and shows one dialog, "Project Lock Plug-in Inactive", when the first window opens, so nobody
believes a project is protected when it is not. A Swift installed from git `master` reports the version of the last
release, so this check cannot tell it apart; `master` also has Rename Project, which the plug-in does not guard.

Uninstall with `uv pip uninstall -p <venv> idrobolab-nionswift-project-lock`.

## What it does

- Opening a project (`X.nsproj`) creates `X.nsproj.lock` beside it, with `O_CREAT | O_EXCL`; closing the project
  removes it, unless another instance has replaced it. The file is one JSON object: `user`, `host`, `pid`, `time`
  and `lease_until`, and inside a Slurm job `slurm_job_id` and, when set,
  `slurm_cluster`. Nothing is locked with `flock`.
- Opening a project that has a lock file shows **Project In Use**: who holds it, and, on a cluster, the `squeue`
  command that tells whether that session still runs. **Cancel** leads to Choose Project and leaves the lock.
  **Open Anyway** asks once more, then takes the lock over.
- Inside a Slurm job the lock records the job's expected end (`SLURM_JOB_END_TIME`, or `squeue -o %e`). When the
  holder's job is no longer running, **Project Lock Expired** offers a one-click take-over (**Open**). The job's state
  is asked of Slurm (`squeue -h -t all -j <id> -o %T`) when the lock and the opening instance are on the same cluster. A job
  that Slurm no longer knows counts as over only in the lock of the user who opens the project, because Slurm's
  `PrivateData` can hide the live job of another user in the same way. If Slurm cannot be asked, the lock expires only
  5 minutes after the recorded end. Outside Slurm a lock never expires.
- The lock is advisory. If it cannot be created (read-only directory, full disk) the project opens without one and
  the `loader` logger gets a warning.
- Not locked: memory projects and legacy `.nslib` folder libraries.
- The lock file of another user is treated as data: it is read up to 4 KiB, and what it says is shown only after
  control characters, `<`, `&` and newlines are removed and each field is cut at 64 characters.

On Perlmutter the Slurm variables must reach the Swift process; a launcher that starts Swift through `ssh` has to pass
`SLURM_JOB_ID`, `SLURM_CLUSTER_NAME` and `SLURM_JOB_END_TIME` on (`ssh <node> 'env SLURM_JOB_ID=... nionswift'`). An
empty value counts as unset.

## Limitations

- A crash, `kill -9`, a Slurm time limit or a node loss leaves a stale lock. **Open** in the expired dialog (once the
  job is over) or **Open Anyway** clears it.
- A lock without a lease (outside Slurm) never expires.
- Two instances that both chose Open Anyway both write. The only liveness check is Slurm's job state: the holder may
  be on another node.
- A project copied together with its lock file carries a stale lock: delete `*.nsproj.lock` before sharing a copy.
- Rename Project is not guarded: Swift 16.18 has none.
- On Windows a lock file that another process has open cannot be removed; closing leaves a stale lock.
- `O_EXCL` is atomic on local filesystems, on NFSv3 and later, and on SMB. Whether it is atomic across compute nodes
  on a given parallel filesystem is measured with `tools/lock_race.py`.
- The Slurm paths never run in CI (`squeue` is replaced by a mock there).

The plug-in wraps three functions of Swift when it loads, one of them private
(`Application.__show_project_error_dialog`): `ProjectReference.load_project`, `Project.close` and that dialog.
Every new minor series of nionswift is tested before it is declared supported.

## Development

The tests run headless on `nion.swift.test.TestContext`; how to run them, how releases work and what the workflows do
is in [CONTRIBUTING.md](CONTRIBUTING.md). `tools/lock_race.py` is the race test of the lock file's create across
processes and hosts (`python tools/lock_race.py --help`); `tools/widen_bound.py` is what the weekly `compat.yml` run
uses to widen the nionswift range.

## License

Copyright (C) 2026 IdroboLab contributors. GPL-3.0-only, the license of Nion Swift (see `LICENSE`).

Parts are derived from the lock-file patch to Nion Swift (nion-software/nionswift#2026; Nion Software, GPL-3.0-only),
and the two modules concerned carry Nion's notice: the dialog texts and the order in which the dialogs and the project
switch complete, in `idrobolab_project_lock/Dialogs.py`, and the structure of the launch and switch tests, in
`idrobolab_project_lock/test/Patches_test.py`.
