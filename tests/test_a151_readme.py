"""Structure, setup instructions and documentation links in the public README."""

import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
README = REPO / "README.md"
FIXTURE = REPO / "tests" / "fixtures" / "readme_invariants.json"

VERSION_RE = re.compile(r"\b\d+\.\d+\.\d+\b")
INTRO_RE = re.compile(r"CrewForeman \d+\.\d+\.\d+")


def _read(path):
    return Path(path).read_text(encoding="utf-8")


class ReadmeContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = _read(README)
        cls.lines = cls.text.splitlines()
        cls.architecture = _read(REPO / "ARCHITECTURE.md")
        cls.fixture = json.loads(_read(FIXTURE))

    def _section(self, heading):
        return self.text.split(heading, 1)[1].split("\n## ", 1)[0]

    def test_required_sections_present_and_ordered(self):
        positions = []
        for heading in self.fixture["required_headings"]:
            self.assertIn(heading, self.text, heading)
            positions.append(self.text.index(heading))
        self.assertEqual(positions, sorted(positions), "sections out of order")

    def test_no_version_in_prose(self):
        # The intro line may name the release ("CrewForeman X.Y.Z is a
        # local stdio MCP server"); no version may appear anywhere else.
        stripped = INTRO_RE.sub("CrewForeman", self.text, count=1)
        self.assertIsNone(VERSION_RE.search(stripped),
                          "README must not hard-code a version outside "
                          "the intro")

    def test_install_is_runnable(self):
        section = self._section("## Install")
        for marker in ("Python 3.9", "pipx install .", "crewforeman-mcp --help",
                       "mcpServers", "crewforeman_status", "crewforeman_resume"):
            self.assertIn(marker, section, marker)

    def test_roles_table_matches_fixture(self):
        for row in self.fixture["roles_table"]:
            self.assertIn(row, self.text, row)

    def test_independent_reviewer_role(self):
        self.assertIn(self.fixture["reviewer_role"], self.text)

    def test_readme_omits_extended_sections(self):
        for heading in ("## Review example", "## Guarantees", "## Limits",
                        "## Method", "## Outcomes"):
            self.assertNotIn(heading, self.lines)

    def test_architecture_diagrams_exist(self):
        paths = re.findall(r"\]\((docs/architecture/[^)]+\.svg)\)",
                           self.architecture)
        self.assertEqual(len(paths), 10)
        self.assertEqual(len(set(paths)), 10)
        for path in paths:
            self.assertTrue((REPO / path).is_file(), path)
        self.assertNotIn("```mermaid", self.text)

    def test_worker_facts(self):
        for marker in ("mimo", "muse", "dsh", "codex", "crewforeman",
                       "different vendor"):
            self.assertIn(marker, self.text, marker)
        self.assertIn("needs_input", self.architecture)

    def test_gate_honesty(self):
        outcomes = self.architecture.split("### Outcomes", 1)[1].split("\n## ", 1)[0]
        for detail in ("deterministic gate", "separate session", "8.5/10",
                       "zero blocking defects"):
            self.assertIn(detail, outcomes)
        self.assertIn("secrets -> lint -> tests", _read(REPO / "docs/OPERATIONS.md"))

    def test_parallel_feature_documented(self):
        for link in ("docs/CROSSCHECK.md", "docs/PARALLEL.md"):
            self.assertIn(link, self.text, link)
        self.assertIn("### Method", self.architecture)
        self.assertIn("crosscheck mode", self.architecture)

    def test_docs_index_complete(self):
        section = self._section("## Documentation")
        for page in self.fixture["docs_pages"]:
            self.assertIn("](" + page + ")", section, page)

    def test_backup_reviewer_documented(self):
        self.assertIn("docs/REVIEWER.md", self.text)
        self.assertIn("## Backup reviewer", _read(REPO / "docs/REVIEWER.md"))

    def test_markdown_fences_balanced(self):
        fences = [i for i, line in enumerate(self.lines)
                  if line.startswith("```")]
        self.assertEqual(len(fences) % 2, 0, "unbalanced code fences")


if __name__ == "__main__":
    unittest.main()
