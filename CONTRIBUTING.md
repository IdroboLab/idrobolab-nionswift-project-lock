# Contributing

Changes go in by pull request to `main`; the required check is `ci-ok`.

## Tests

```
uv venv -p 3.13 .venv
uv pip install -p .venv -e . -r test-requirements.txt
.venv/bin/python -m pytest
.venv/bin/python -m mypy
```

`pytest` covers the package and `tools/`. Tests run headless (`nion.swift.test.TestContext`); a test that needs Slurm
replaces `subprocess.run` with a mock. New behaviour comes with a test that fails without it.

## Releases

`main` carries the last released version. A release pull request bumps `version` in `pyproject.toml` and adds the
matching entry at the top of `CHANGES.rst` (a bare version and a date, `1.0.1 (2027-01-02)`). Merging it runs
`release.yml`: tests, then the upload to PyPI (trusted publishing, after the approval of the `release` environment),
then the tag and the GitHub Release. `.dev` versions are never released: on `main` with a `.dev` version the `check`
job skips the rest. So start `release.yml` by hand with `dry_run` on the release pull request's branch (the version
without `.dev`, the dated `CHANGES.rst` entry) before merging; it runs check, tests and verify and skips the upload
and the tag. If the upload succeeded and the tag step failed, re-run the failed workflow run; the upload is skipped
when the version is on PyPI already.

A new nionswift release is tested every week by `compat.yml`. It opens a pull request that widens the range when the
tests pass, and an issue when they fail; the optional repository variable `COMPAT_ASSIGNEE` names the user the issues
are assigned to (none if it is unset). Read the nionswift changelog of the release before merging: no test can see a
project lock that Nion ships.

## Code

Follow Nion's conventions: CamelCase modules, one import per line grouped under `# standard libraries`,
`# third party libraries` and `# local libraries`, full annotations (`mypy` strict), UI strings through
`gettext`. Code and text taken from Nion Swift keeps Nion's notice.
