#!/usr/bin/env python3
"""Set the client's version for the next build. The scheme is the one of Ashen Macros.

    python scripts/bump_version.py --rev      next build of this week: 2026.51 -> 2026.51.1 -> 2026.51.2
    python scripts/bump_version.py --train    first build of a new week: today's ISO year and week, 2026.52

Add --release to also commit client.py, tag that commit with the version and push both, which
starts the build on GitHub. Add --dry-run to only print the version.

The version is the ``VERSION = "..."`` line in client.py. The build workflow builds a tag only
when the tag is exactly that value, and every build is published as a pre-release.
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VERSION_FILE = REPO_ROOT / "client.py"

# YYYY.WW or YYYY.WW.Rev
VERSION_RE = re.compile(r"(?P<year>\d{4})\.(?P<week>\d{1,2})(?:\.(?P<rev>\d+))?")
VERSION_LINE_RE = re.compile(r'^VERSION = "(?P<version>[^"]*)"', re.MULTILINE)


def parse_version(value: str) -> re.Match[str]:
    match = VERSION_RE.fullmatch(value.strip())
    if not match or not 1 <= int(match.group("week")) <= 53:
        raise ValueError(f"{value!r} is not a version of the form YYYY.WW or YYYY.WW.Rev (2026.51, 2026.51.1)")
    return match


def current_train(today: dt.date | None = None) -> str:
    iso = (today or dt.date.today()).isocalendar()
    return f"{iso[0]}.{iso[1]}"


def next_revision(current: str) -> str:
    match = parse_version(current)
    base = f"{match.group('year')}.{int(match.group('week'))}"
    return f"{base}.{int(match.group('rev') or 0) + 1}"


def new_train(current: str, today: dt.date | None = None) -> str:
    train = current_train(today)
    if current == train or current.startswith(train + "."):
        raise ValueError(f"The version is {current}, which is already this week's. Use --rev for the next build.")
    return train


def read_version(path: Path = VERSION_FILE) -> str:
    match = VERSION_LINE_RE.search(path.read_text(encoding="utf-8"))
    if not match:
        raise ValueError(f'No VERSION = "..." line in {path}')
    return match.group("version")


def write_version(value: str, path: Path = VERSION_FILE) -> None:
    parse_version(value)
    with open(path, encoding="utf-8", newline="") as handle:  # newline="" keeps the line endings
        text = handle.read()
    text, count = VERSION_LINE_RE.subn(f'VERSION = "{value}"', text, count=1)
    if not count:
        raise ValueError(f'No VERSION = "..." line in {path}')
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def check_tag_is_free(version: str, repo: Path = REPO_ROOT) -> None:
    if _git(repo, "tag", "-l", version).strip():
        raise ValueError(f"Tag {version} already exists")


def release(version: str, repo: Path = REPO_ROOT) -> None:
    """Commit client.py, tag the commit with the version and push branch and tag."""

    def git(*args: str) -> str:
        return _git(repo, *args)

    left_out = [line for line in git("status", "--porcelain").splitlines() if line[3:] != "client.py"]
    if left_out:
        print("Not committed, so not in this build:", *left_out, sep="\n  ", file=sys.stderr)
    git("commit", "-m", f"Release {version}", "--", "client.py")
    git("tag", "-a", version, "-m", f"Release {version}")
    git("push", "origin", "HEAD", version)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--train", action="store_true", help="first build of a new week: today's ISO year.week")
    mode.add_argument("--rev", action="store_true", help="next build of the current week")
    parser.add_argument("--release", action="store_true", help="also commit client.py, tag it and push")
    parser.add_argument("--dry-run", action="store_true", help="print the new version and change nothing")
    args = parser.parse_args(argv)

    try:
        current = read_version()
        value = new_train(current) if args.train else next_revision(current)
        if args.dry_run:
            print(value)
            return 0
        if args.release:
            check_tag_is_free(value)
        write_version(value)
        print(value)
        if args.release:
            release(value)
            print(f"Pushed tag {value}: GitHub is building it as a pre-release.")
        return 0
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        print(f"{' '.join(error.cmd)} failed:\n{error.stderr or error.stdout}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
