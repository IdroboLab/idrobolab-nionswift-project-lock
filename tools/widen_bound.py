# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Widen the upper bound of the nionswift dependency in pyproject.toml to cover a tested release.

    widen_bound.py VERSION [--pyproject PATH] [--changelog PATH --date YYYY-MM-DD]

VERSION is a release of nionswift (X.Y.Z). The dependency `nionswift >=A.B,<C.D` becomes `<X.(Y+1)` when that is
higher than the current bound. Prints one line and exits with:

    0  "changed OLD -> NEW" (the file is rewritten), or "unchanged" (VERSION is already inside the bound)
    2  "major": VERSION is a new major series; nothing is written, the bound needs a decision
    1  anything else (a bad VERSION, no nionswift dependency in the file)

With --changelog and --date a change of the bound also bumps the patch number of the plug-in's own version and adds a
CHANGES.rst entry for it.
"""

import argparse
import pathlib
import re
import sys

_DEPENDENCY = re.compile(r'"nionswift >=(\d+)\.(\d+),<(\d+)\.(\d+)"')
_VERSION = re.compile(r'^version = "(\d+)\.(\d+)\.(\d+)"$', re.MULTILINE)
_CHANGELOG_HEADER = re.compile(r"\AChangelog \(.*\)\n=+\n\n")


def widen(pyproject: str, version: str) -> tuple[str, str]:
    """Returns the new text of pyproject.toml and the outcome: "changed OLD -> NEW", "unchanged" or "major"."""
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError(f"not a release version: {version!r}")
    match = _DEPENDENCY.search(pyproject)
    if not match:
        raise ValueError("no dependency of the form \"nionswift >=A.B,<C.D\" in pyproject.toml")
    lower_major, lower_minor, upper_major, upper_minor = map(int, match.groups())
    major, minor, _ = map(int, version.split("."))
    if major > lower_major:
        return pyproject, "major"
    if major < lower_major or (major, minor + 1) <= (upper_major, upper_minor):
        return pyproject, "unchanged"
    new = f'"nionswift >={lower_major}.{lower_minor},<{major}.{minor + 1}"'
    return pyproject[:match.start()] + new + pyproject[match.end():], f"changed {match.group(0)[1:-1]} -> {new[1:-1]}"


def bump_patch(pyproject: str) -> tuple[str, str]:
    """Returns the new text of pyproject.toml and the new plug-in version, with the patch number one higher."""
    match = _VERSION.search(pyproject)
    if not match:
        raise ValueError("no version = \"X.Y.Z\" line in pyproject.toml")
    major, minor, patch = map(int, match.groups())
    new_version = f"{major}.{minor}.{patch + 1}"
    return pyproject[:match.start()] + f'version = "{new_version}"' + pyproject[match.end():], new_version


def add_changelog_entry(changelog: str, version: str, date: str, nionswift_version: str) -> str:
    header = _CHANGELOG_HEADER.match(changelog)
    if not header:
        raise ValueError("CHANGES.rst does not start with its title")
    heading = f"{version} ({date})"
    major, minor, _ = nionswift_version.split(".")
    entry = f"{heading}\n{'-' * len(heading)}\n- Support nionswift {major}.{minor} (tested release {nionswift_version}).\n\n"
    return changelog[:header.end()] + entry + changelog[header.end():]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("version")
    parser.add_argument("--pyproject", type=pathlib.Path, default=pathlib.Path("pyproject.toml"))
    parser.add_argument("--changelog", type=pathlib.Path)
    parser.add_argument("--date")
    args = parser.parse_args(argv)
    if bool(args.changelog) != bool(args.date):
        parser.error("--changelog and --date go together")
    try:
        text, outcome = widen(args.pyproject.read_text("utf-8"), args.version)
        if outcome.startswith("changed") and args.changelog:
            text, new_version = bump_patch(text)
            args.changelog.write_text(add_changelog_entry(args.changelog.read_text("utf-8"), new_version, args.date, args.version), "utf-8")
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    if outcome.startswith("changed"):
        args.pyproject.write_text(text, "utf-8")
    print(outcome)
    return 2 if outcome == "major" else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
