"""Tests for the version scheme (YYYY.WW[.Rev]) and the release scripts, as in Ashen Macros."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import bump_version  # noqa: E402
import get_version  # noqa: E402
import release  # noqa: E402

from spiking_tool import client_update  # noqa: E402


class VersionHelperTests(unittest.TestCase):
    def test_parse_valid_versions(self) -> None:
        for value in ("2026.32", "2026.32.1", "2026.32.6"):
            match = get_version.parse_version(value)
            self.assertEqual(match.group("year"), "2026")

    def test_parse_rejects_invalid(self) -> None:
        for value in ("4.6.3", "26.32", "2026.99", "2026", "v2026.32", "2026.32-beta.1", "5.0.0-alpha14", "3.6.0-test9"):
            with self.assertRaises(ValueError):
                get_version.parse_version(value)

    def test_next_revision(self) -> None:
        self.assertEqual(bump_version.next_revision("2026.32"), "2026.32.1")
        self.assertEqual(bump_version.next_revision("2026.32.1"), "2026.32.2")
        self.assertEqual(bump_version.next_revision("2026.32.9"), "2026.32.10")

    def test_tag_name(self) -> None:
        self.assertEqual(get_version.tag_name("2026.32.6"), "v2026.32.6")

    def test_read_write_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "version"
            bump_version.write_version("2026.35", path)
            self.assertEqual(get_version.read_version(path), "2026.35")


class ReleaseScriptTests(unittest.TestCase):
    def test_options_can_be_written_as_in_powershell(self) -> None:
        self.assertEqual(release.normalise(["-Bump", "rev", "-Prerelease", "-SkipPush"]), ["--bump", "rev", "--prerelease", "--skip-push"])
        self.assertEqual(release.normalise(["--bump=train", "-prerelease", "--skip-tag", "-SkipInstaller"]), ["--bump=train", "--prerelease", "--skip-tag", "--skip-installer"])
        self.assertEqual(release.normalise(["-Unknown", "rev"]), ["-Unknown", "rev"])

    def test_the_message_is_what_the_workflow_looks_for(self) -> None:
        self.assertRegex(release.release_message("2026.51.1", True), r"(?i)\(prerelease\)")
        self.assertNotRegex(release.release_message("2026.51.1", False), r"(?i)prerelease")


class ClientVersionTests(unittest.TestCase):
    def test_the_client_reads_the_version_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(client_update.read_local_version(tmp), "0.0.0")  # no file: any release is newer
            bump_version.write_version("2026.51.3", Path(tmp) / "version")
            self.assertEqual(client_update.read_local_version(tmp), "2026.51.3")

    def test_the_version_in_the_repo_is_one_the_scripts_accept(self) -> None:
        get_version.parse_version(client_update.read_local_version())


if __name__ == "__main__":
    unittest.main()
