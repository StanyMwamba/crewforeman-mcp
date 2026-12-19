"""v4.1.0 version consistency tests (offline, reads repo files only)."""
import os
import re
import unittest

from crewforeman_mcp import observability
from crewforeman_mcp.config import SERVER_VERSION

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(relpath):
    with open(os.path.join(ROOT, relpath), encoding="utf-8") as fh:
        return fh.read()


class Version410Tests(unittest.TestCase):
    def test_config_server_version(self):
        self.assertEqual(SERVER_VERSION, "4.2.2")

    def test_observability_service_version(self):
        self.assertEqual(observability.SERVICE_VERSION, "4.2.2")

    def test_pyproject_version(self):
        text = _read("pyproject.toml")
        match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "4.2.2")

    def test_smoke_clientinfo_version(self):
        text = _read(os.path.join("scripts", "smoke_mcp.py"))
        match = re.search(r'clientInfo.*?"version"\s*:\s*"([^"]+)"',
                          text, re.DOTALL)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "4.2.2")

    def test_changelog_410_before_historical_400(self):
        text = _read("CHANGELOG.md")
        self.assertIn("## 4.1.1", text)
        self.assertIn("## 4.1.0", text)
        self.assertIn("## 4.0.0", text)
        self.assertLess(text.index("## 4.1.1"), text.index("## 4.1.0"))
        self.assertLess(text.index("## 4.1.0"), text.index("## 4.0.0"))
        # Historical entries are preserved after the 4.0.0 heading.
        self.assertLess(text.index("## 4.0.0"), text.index("## 3.15.1"))


if __name__ == "__main__":
    unittest.main()
