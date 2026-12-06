"""Tests for version management and PR version bump checks."""
from __future__ import annotations

from pathlib import Path
import unittest

import host
from hub import mcp_server
from tools.check_version import check_bump, parse_version

ROOT = Path(__file__).resolve().parent.parent


class VersionTests(unittest.TestCase):
    def test_version_file_matches_modules(self):
        raw = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        parse_version(raw)
        self.assertEqual(host.__version__, raw)
        self.assertEqual(mcp_server.VERSION, raw)
        self.assertEqual(mcp_server.SERVER["version"], raw)

    def test_parse_version_valid(self):
        self.assertEqual(parse_version("1.0.0"), (1, 0, 0))
        self.assertEqual(parse_version(" 2.10.3 \n"), (2, 10, 3))
        self.assertEqual(parse_version("0.0.1"), (0, 0, 1))

    def test_parse_version_invalid(self):
        for bad in ("", "v1.0.0", "1.0", "1.0.0.0", "01.0.0", "1.0.0-alpha", "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_version(bad)

    def test_check_bump_accepts_higher_version(self):
        for head in ("1.0.1", "1.1.0", "2.0.0", "1.0.10"):
            with self.subTest(head=head):
                ok, msg = check_bump("1.0.0", head)
                self.assertTrue(ok, msg)

    def test_check_bump_rejects_same_or_lower_version(self):
        for head in ("1.0.0", "0.9.9", "0.0.1"):
            with self.subTest(head=head):
                ok, msg = check_bump("1.0.0", head)
                self.assertFalse(ok, msg)

    def test_check_bump_allows_initial_version(self):
        ok, msg = check_bump(None, "1.0.0")
        self.assertTrue(ok, msg)


if __name__ == "__main__":
    unittest.main()
