"""Tests for the version scheme (YYYY.WW[.Rev]) and scripts/bump_version.py."""

from __future__ import annotations

import datetime as dt
import importlib.util
import tempfile
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bump_version.py"
_spec = importlib.util.spec_from_file_location("bump_version", _SCRIPT)
bump_version = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bump_version)


class VersionSchemeTests(unittest.TestCase):
    def test_a_week_starts_a_train_and_every_further_build_is_a_revision(self) -> None:
        self.assertEqual(bump_version.current_train(dt.date(2026, 12, 20)), "2026.51")
        self.assertEqual(bump_version.current_train(dt.date(2027, 1, 3)), "2026.53")  # ISO week, not calendar year
        self.assertEqual(bump_version.next_revision("2026.51"), "2026.51.1")
        self.assertEqual(bump_version.next_revision("2026.51.9"), "2026.51.10")

    def test_a_new_train_is_refused_while_the_week_has_not_changed(self) -> None:
        self.assertEqual(bump_version.new_train("3.6.0", dt.date(2026, 12, 20)), "2026.51")
        self.assertEqual(bump_version.new_train("2026.51.4", dt.date(2026, 12, 21)), "2026.52")
        for current in ("2026.51", "2026.51.4"):
            with self.assertRaises(ValueError):
                bump_version.new_train(current, dt.date(2026, 12, 20))

    def test_other_version_forms_are_refused(self) -> None:
        for value in ("3.6.0", "26.51", "2026.99", "2026", "v2026.51", "2026.51-test.1", "3.6.0-test9"):
            with self.assertRaises(ValueError, msg=value):
                bump_version.parse_version(value)
        with self.assertRaises(ValueError):
            bump_version.next_revision("3.6.0")

    def test_only_the_version_line_of_client_py_changes(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "client.py"
            path.write_bytes(b'import os\r\n\r\nVERSION = "2026.51"\r\nOTHER_VERSION = "1"\r\n')
            self.assertEqual(bump_version.read_version(path), "2026.51")
            bump_version.write_version("2026.51.1", path)
            self.assertEqual(path.read_bytes(), b'import os\r\n\r\nVERSION = "2026.51.1"\r\nOTHER_VERSION = "1"\r\n')
            with self.assertRaises(ValueError):
                bump_version.write_version("2026.51-test.1", path)


if __name__ == "__main__":
    unittest.main()
