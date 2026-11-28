"""README contract for the origin/main shape (Section G).

The brief-D newcomer rewrite was cancelled and README.md is back to the
origin/main shape; the LEAD owns its final wording. These tests pin the
structure that shape must keep: section order, the roles table, the bold
vendor line, the convergence table, the two mermaid flows, a runnable
install block, the MiMo section, the gate and parallel/crosscheck wording,
a complete docs index, and no hard-coded version outside the intro line.
Reads only the checked-in fixture and the README.
"""

import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
README = REPO / "README.md"
FIXTURE = REPO / "tests" / "fixtures" / "readme_invariants.json"

VERSION_RE = re.compile(r"\b3\.\d+\.\d+\b")
INTRO_RE = re.compile(r"CrewForeman \d+\.\d+\.\d+")


def _read(path):
    return Path(path).read_text(encoding="utf-8")


class ReadmeContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = _read(README)
        cls.lines = cls.text.splitlines()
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
        for marker in ("Python 3.9+", "pip install .", "crewforeman-mcp --help",
                       "mcpServers", "DEEPSEEK_API_KEY", "DSH_BIN"):
            self.assertIn(marker, section, marker)

    def test_roles_table_matches_fixture(self):
        for row in self.fixture["roles_table"]:
            self.assertIn(row, self.text, row)

    def test_bold_vendor_line_present(self):
        self.assertIn(self.fixture["bold_vendor_line"], self.text)

    def test_convergence_table_matches_fixture(self):
        self.assertIn(self.fixture["convergence"], self.text)

    def test_mermaid_blocks_match_fixture(self):
        self.assertEqual(self.text.count("```mermaid"),
                         len(self.fixture["mermaid"]))
        for block in self.fixture["mermaid"]:
            self.assertIn(block, self.text, block.splitlines()[1])

    def test_worker_facts(self):
        for marker in ("mimo", "muse", "dsh", "codex", "crewforeman",
                       "needs_input", "different vendor"):
            self.assertIn(marker, self.text, marker)

    def test_gate_honesty(self):
        self.assertIn("Pre-review gate runs secrets", self.text)
        self.assertIn("auto-detected lint and tests", self.text)

    def test_parallel_feature_documented(self):
        for link in ("docs/CROSSCHECK.md", "docs/PARALLEL.md"):
            self.assertIn(link, self.text, link)
        self.assertIn('mode="crosscheck"', self.text)

    def test_docs_index_complete(self):
        section = self._section("## Documentation")
        for page in self.fixture["docs_pages"]:
            self.assertIn("](" + page + ")", section, page)

    def test_guarantees_have_backup_reviewer_line(self):
        section = self._section("## Guarantees")
        self.assertEqual(section.lower().count("backup reviewer"), 1)

    def test_markdown_fences_balanced(self):
        fences = [i for i, line in enumerate(self.lines)
                  if line.startswith("```")]
        self.assertEqual(len(fences) % 2, 0, "unbalanced code fences")


if __name__ == "__main__":
    unittest.main()
