#!/usr/bin/env python3
"""Full release entry point: bump the version, commit it, create the tag and push.

This is scripts/release.ps1 of Ashen Macros with the same options, minus the local build:
client.exe is built on GitHub when the tag arrives (.github/workflows/build-client.yml).

    python scripts/release.py -Bump rev -Prerelease      next test build of this week
    python scripts/release.py -Bump train -Prerelease    first test build of a new week
    python scripts/release.py -Bump rev                  a build for every client

    -Bump none|train|rev   none (default) releases the version in the version file as it is
    -Prerelease            the tag message ends in "(prerelease)": GitHub publishes a
                           pre-release, which only clients with update_prereleases = true take.
                           Without it the release becomes Latest and every client updates.
    -SkipPush              create the commit and the tag, but do not push them
    -SkipTag               only bump the version file
    -SkipInstaller         accepted and ignored: nothing is built here

The options can be written as in PowerShell (-Bump rev -Prerelease) or as --bump rev
--prerelease; upper and lower case are the same.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bump_version  # noqa: E402
from get_version import REPO_ROOT, read_version, tag_name  # noqa: E402

_OPTIONS = {"bump": "--bump", "prerelease": "--prerelease", "skipinstaller": "--skip-installer", "skippush": "--skip-push", "skiptag": "--skip-tag"}


def normalise(argv: list[str]) -> list[str]:
    """-Bump, -bump, --bump and --Bump are one option, as in PowerShell; so are -SkipPush and --skip-push."""
    result = []
    for token in argv:
        if token.startswith("-"):
            name, equals, value = token.partition("=")
            option = _OPTIONS.get(name.lstrip("-").replace("-", "").replace("_", "").lower())
            if option:
                token = option + equals + value
        result.append(token)
    return result


def release_message(version: str, prerelease: bool) -> str:
    """The commit and tag message. The build workflow looks for "(prerelease)" in it."""
    return f"Release {version} (prerelease)" if prerelease else f"Release {version}"


def _git(repo: Path, *args: str) -> None:
    # Not captured: git shows its progress, and can ask for a password or passphrase.
    subprocess.run(["git", *args], cwd=repo, check=True)


def _git_output(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def tag_and_push(version: str, *, prerelease: bool, push: bool, repo: Path = REPO_ROOT) -> None:
    tag = tag_name(version)
    if _git_output(repo, "tag", "-l", tag).strip():
        raise ValueError(f"Tag {tag} already exists. Bump with -Bump rev (or train) before releasing.")
    message = release_message(version, prerelease)

    _git(repo, "add", "version")
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo).returncode != 0:
        _git(repo, "commit", "-m", message)
    left_out = _git_output(repo, "status", "--porcelain").splitlines()
    if left_out:
        print("Not committed, so not in this build:", *left_out, sep="\n  ", file=sys.stderr)

    _git(repo, "tag", "-a", tag, "-m", message)
    print(f"Created tag {tag}")
    if not push:
        print("SkipPush set; tag created locally only.")
        return
    _git(repo, "push", "origin", "HEAD")
    _git(repo, "push", "origin", tag)
    print(f"Pushed branch and tag {tag}")
    if prerelease:
        print("GitHub builds it as a pre-release: only clients with update_prereleases = true take it.")
    else:
        print("GitHub builds it as the Latest release: every client updates to it at its next start.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bump", choices=("none", "train", "rev"), default="none", type=str.lower)
    parser.add_argument("--prerelease", action="store_true")
    parser.add_argument("--skip-installer", action="store_true")
    parser.add_argument("--skip-push", action="store_true")
    parser.add_argument("--skip-tag", action="store_true")
    args = parser.parse_args(normalise(sys.argv[1:] if argv is None else argv))

    try:
        if args.bump != "none":
            print(f"Bumping version ({args.bump})...")
            if bump_version.main([f"--{args.bump}"]) != 0:
                return 1
        version = read_version()
        print(f"Releasing {version} (tag {tag_name(version)}, channel {'prerelease' if args.prerelease else 'latest'})")
        if not args.skip_tag:
            tag_and_push(version, prerelease=args.prerelease, push=not args.skip_push)
        return 0
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        print(f'"{" ".join(error.cmd)}" failed.', file=sys.stderr)
        if error.cmd[1] == "push":
            print("The commit and the tag exist here. Run that push again by hand to start the build.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
