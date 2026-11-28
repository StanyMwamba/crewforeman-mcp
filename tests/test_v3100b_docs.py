"""Documentation invariants for the current release plus 3.10.0 Part B.

The README checks encode the origin/main shape (Section G; the brief-D
rewrite was cancelled): the title and intro line, the roles table, the bold
vendor line, the convergence table, the mermaid flows, no version outside
the intro, and a complete docs index. The checked-in fixture is the source
of truth. Nothing here shells out to version control, so the checks hold in
a full checkout, an exported tarball and CI alike.
"""

import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
README = REPO / "README.md"
TEAMS = REPO / "docs" / "TEAMS.md"
CHANGELOG = REPO / "CHANGELOG.md"
FIXTURE = REPO / "tests" / "fixtures" / "readme_invariants.json"

RUN_ID_RE = re.compile(r"\b\d{8}-\d{6}-[0-9a-f]{6}\b")
RUN_PREFIX_RE = re.compile(r"\brun_[0-9a-f]{8,}\b")
CURRENCY_RE = re.compile(r"\$\d")
INTRO_RE = re.compile(r"CrewForeman \d+\.\d+\.\d+")
VERSION_RE = re.compile(r"\b3\.\d+\.\d+\b")


def _read(path):
    return path.read_text(encoding="utf-8")


def _fixture():
    return json.loads(_read(FIXTURE))


def _roles_table(text):
    match = re.search(r"## Roles\n+((?:\|.*\|\n)+)", text)
    return match.group(1) if match else None


def _roles_rows(text):
    table = _roles_table(text)
    if table is None:
        return []
    return [line for line in table.splitlines() if line.startswith("|")]


def _guarantees_bullets(text):
    match = re.search(r"## Guarantees\n(.*?)(?=\n## )", text, re.S)
    if not match:
        return []
    return [line.strip() for line in match.group(1).splitlines()
            if line.startswith("- ")]


class ReadmeInvariants(unittest.TestCase):
    """README contract: origin/main shape, honesty, fixtures, docs index."""

    def setUp(self):
        self.text = _read(README)
        self.lines = self.text.splitlines()
        self.fixture = _fixture()

    def test_no_invented_prices(self):
        # Replaces the old no-'$' rule: required OS paths such as
        # $XDG_CONFIG_HOME must stay; only currency amounts are banned.
        self.assertIsNone(CURRENCY_RE.search(self.text))

    def test_no_run_ids(self):
        self.assertIsNone(RUN_ID_RE.search(self.text))
        self.assertIsNone(RUN_PREFIX_RE.search(self.text))

    def test_roles_table_matches_fixture(self):
        rows = _roles_rows(self.text)
        self.assertEqual(rows, self.fixture["roles_table"])

    def test_reviewer_default_and_cross_vendor_example(self):
        # Keeps the old BOLD_VENDOR intent: a model is never the grader of
        # its own work.
        self.assertIn(self.fixture["bold_vendor_line"], self.text)
        self.assertIn("reviewer_provider", self.text)
        self.assertIn("reviewer_same_vendor_policy", self.text)

    def test_convergence_mermaid_kept_and_docs_index_complete(self):
        # The brief-D contract deleted the convergence/mermaid blocks; the
        # origin/main contract keeps them byte-identical instead, and the
        # docs index must be complete.
        self.assertIn(self.fixture["convergence"], self.text)
        for block in self.fixture["mermaid"]:
            self.assertIn(block, self.text)
        section = self.text.split("## Documentation", 1)[1].split("## ", 1)[0]
        for page in self.fixture["docs_pages"]:
            self.assertIn("](" + page + ")", section, page)

    def test_tagline_and_no_version_in_prose(self):
        # The origin/main shape: the title line and the intro line under it.
        # The intro may name the release; no version appears anywhere else.
        self.assertTrue(self.lines[0].startswith("# CrewForeman"),
                        self.lines[0])
        self.assertRegex(
            self.lines[2],
            r"CrewForeman \d+\.\d+\.\d+ is a local stdio MCP server")
        stripped = INTRO_RE.sub("CrewForeman", self.text, count=1)
        self.assertIsNone(VERSION_RE.search(stripped),
                          "README must not hard-code a version outside "
                          "the intro")

    def test_guarantees_keep_reviewer_backup_line(self):
        bullets = _guarantees_bullets(self.text)
        backups = [line for line in bullets if "backup reviewer" in line.lower()]
        self.assertEqual(len(backups), 1, backups)
        text = " ".join(bullets).lower()
        for token in ("model", "cost", "reviewer"):
            self.assertIn(token, text)


class TeamsDoc(unittest.TestCase):
    def setUp(self):
        self.text = _read(TEAMS)
        self.lower = " ".join(self.text.lower().split())

    def test_project_map_documented(self):
        self.assertIn("PROJECT_MAP.md", self.text)
        self.assertIn("project map", self.lower)
        self.assertIn("fingerprint", self.lower)
        for state in ("reuse", "stale"):
            self.assertIn(state, self.lower)

    def test_slices_overlap_documented(self):
        self.assertIn("SLICES.md", self.text)
        self.assertIn("overlap", self.lower)
        self.assertIn("warn", self.lower)
        self.assertIn("not block", self.lower)
        for surface in ("run record", "result header", "metrics"):
            self.assertIn(surface, self.lower)

    def test_waste_report_and_nudge_documented(self):
        self.assertIn("WASTE_REPORT.md", self.text)
        self.assertIn("waste ratio", self.lower)
        self.assertIn("0.35", self.text)
        self.assertIn("WASTE_NUDGE_STEP", self.text)
        self.assertIn("floor", self.lower)
        self.assertIn("explicit", self.lower)

    def test_no_private_paths_or_usernames(self):
        for marker in ("/Users/", "/home/", "C:\\Users\\"):
            self.assertNotIn(marker, self.text)


class ChangelogDoc(unittest.TestCase):
    def setUp(self):
        self.text = _read(CHANGELOG)

    def test_part_b_under_3100(self):
        match = re.search(r"^## 3\.10\.0\n(.*?)(?=^## 3\.9\.5)", self.text,
                          re.M | re.S)
        self.assertIsNotNone(match)
        section = match.group(1)
        self.assertIn("### Part B", section)
        self.assertEqual(self.text.count("### Part B"), 1)

    def test_part_b_covers_items_2_and_6a_to_6d(self):
        match = re.search(r"^### Part B\n(.*?)(?=^### |^## )", self.text,
                          re.M | re.S)
        self.assertIsNotNone(match)
        body = match.group(1).lower()
        for token in (
            "review scope",
            "follow-up",
            "project map",
            "slices",
            "overlap",
            "waste",
            "teams.md",
        ):
            self.assertIn(token, body)

    def test_version_is_current(self):
        # Deliberate contract update: the release version is no longer
        # hard-coded here; the top CHANGELOG entry must match pyproject.
        pyproject = _read(REPO / "pyproject.toml")
        version = re.search(r'^version = "([^"]+)"', pyproject, re.M).group(1)
        top = re.search(r"^## (\d+\.\d+\.\d+)", self.text, re.M).group(1)
        self.assertEqual(top, version)
        self.assertNotIn("## 3.11.1", self.text)


if __name__ == "__main__":
    unittest.main()
