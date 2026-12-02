"""3.15.1 release metadata: version, README constraints, changelog, docs.

Windows-compatible: pure file reads plus ``re``, no shell, no git.
"""

import json
import re
import tempfile
import unittest
from pathlib import Path

import crewforeman_mcp
from crewforeman_mcp import config, harness, observability

ROOT = Path(__file__).resolve().parent.parent
VERSION = "4.0.0"


class VersionTests(unittest.TestCase):
    def test_package_versions_match(self):
        self.assertEqual(crewforeman_mcp.__version__, VERSION)
        self.assertEqual(config.SERVER_VERSION, VERSION)
        self.assertEqual(observability.SERVICE_VERSION, VERSION)

    def test_pyproject_version(self):
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('version = "%s"' % VERSION, text)

    def test_readme_has_no_version_in_prose(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        # The intro line may name the release ("CrewForeman X.Y.Z is a
        # local stdio MCP server"); the rest of the prose carries no
        # hard-coded version.
        stripped = re.sub(r"CrewForeman \d+\.\d+\.\d+", "CrewForeman",
                          text, count=1)
        self.assertIsNone(re.search(r"\b\d+\.\d+\.\d+\b", stripped),
                          "README must not hard-code a version outside "
                          "the intro")

    def test_changelog_has_current_release(self):
        text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("## %s" % VERSION, text)
        self.assertLess(text.index("## %s" % VERSION),
                        text.index("## 3.14.2"))


class ReadmeContractTests(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.lines = self.text.splitlines()

    def test_length_and_no_dollar(self):
        self.assertLessEqual(len(self.lines), 220)
        self.assertFalse([w for w in self.text.split()
                             if w.startswith("$") and w[1:2].isdigit()],
                            "no currency amounts in prose")

    def test_mermaid_blocks_and_sections_preserved(self):
        self.assertEqual(self.text.count("```mermaid"), 2)
        self.assertRegex(self.text, r"(?im)^## (workers|roles)\b")
        self.assertIn("## Outcomes", self.lines)

    def test_first_line_is_the_tagline(self):
        # Section G shape: the line under the title is the origin/main
        # intro ("CrewForeman X.Y.Z is a local stdio MCP server..."),
        # which may name the release.
        rest = [ln for ln in self.lines[1:] if ln.strip()]
        line = rest[0] if rest else ""
        self.assertRegex(
            line, r"CrewForeman is a local MCP server")
        self.assertIn("coordinates supervised crews of coding agents", line)

    def test_reviewer_seat_is_documented(self):
        # Realigned to the 3.15.1 README contract: the reviewer seat is
        # documented (brief D shows how to configure one from another
        # vendor); the old bold vendor line is no longer required.
        self.assertRegex(self.text, r"(?i)reviewer")

    def test_roles_builder_row_unchanged(self):
        self.assertRegex(self.text, r"\|\s*\**\s*Builders?\**\s*\|")


class DocsTests(unittest.TestCase):
    def test_new_options_documented(self):
        ops = (ROOT / "docs" / "OPERATIONS.md").read_text(encoding="utf-8")
        for needle in ("depends_on_policy", "git_identity_exceptions",
                       "job_max_seconds", "os_sandbox=off",
                       "phase_absolute_cap_seconds",
                       "job_max_seconds_display"):
            self.assertIn(needle, ops)
        cross = (ROOT / "docs" / "CROSSCHECK.md").read_text(encoding="utf-8")
        self.assertIn("false_alarm_filtered", cross)
        self.assertIn("repro", cross)

    def test_identity_exception_scope_is_documented(self):
        # The corrected semantics: exact normalized remote, only the repo's
        # own configured identity there, every other identity still blocked.
        ops = " ".join((ROOT / "docs" / "OPERATIONS.md").read_text(
            encoding="utf-8").split())
        self.assertIn("exact after normalization", ops)
        self.assertIn("only the repository's own configured", ops)
        self.assertIn("every other", ops)
        self.assertIn("no personal address is built in", ops.lower())

    def test_config_example_has_identity_and_policy(self):
        data = json.loads((ROOT / "config.example.json").read_text(
            encoding="utf-8"))
        self.assertEqual(data["git_identity"]["name"], "crewforeman-mcp")
        self.assertEqual(data["git_identity"]["email"], "noreply@example.com")
        self.assertEqual(data["depends_on_policy"], "success")
        self.assertIn("git_identity_exceptions", data)

    def test_config_example_does_not_pin_a_job_deadline(self):
        # An explicit 7200 in the shipped example would be an operator
        # ceiling and would turn a per-job job_max_seconds=0 back into 7200.
        data = json.loads((ROOT / "config.example.json").read_text(
            encoding="utf-8"))
        self.assertNotIn("job_max_seconds", data)

    def test_config_example_phase_cap_keeps_unlimited_jobs_unlimited(self):
        # The example may pin the documented default phase cap, but it must
        # never turn a job_max_seconds=0 job back into a bounded one.
        data = json.loads((ROOT / "config.example.json").read_text(
            encoding="utf-8"))
        self.assertEqual(data.get("phase_absolute_cap_seconds"),
                         config.DEFAULTS["phase_absolute_cap_seconds"])
        # Explicit env hides the suite's isolation overlay from load_config;
        # pin every write root inside a temp dir.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = config.load_config(
            config_path=ROOT / "config.example.json",
            env={"DSH_STATE_DIR": str(root / "state"),
                 "DEEPSEEK_MCP_LOG_DIR": str(root / "runs"),
                 "DEEPSEEK_MCP_JOBS_DIR": str(root / "jobs")})
        self.assertIsNone(
            harness._stall_hard_max_for_limit(cfg, 0, 1800.0),
            "config.example.json re-imposed an absolute cap on an "
            "unlimited job")
        self.assertEqual(
            harness._stall_hard_max_for_limit(cfg, 7200.0, 1800.0),
            7200.0)

    def test_no_personal_email_in_tree_docs(self):
        pattern = re.compile(r"[\w.+-]+@(?!example\.com|example\.org|"
                             r"users\.noreply\.github\.com)[\w-]+\.[\w.]+")
        offenders = []
        for path in list(ROOT.glob("docs/*.md")) + [ROOT / "README.md",
                                                    ROOT / "CHANGELOG.md"]:
            for match in pattern.finditer(path.read_text(encoding="utf-8")):
                if "noreply@example.com" in match.group(0):
                    continue
                offenders.append("%s: %s" % (path.name, match.group(0)))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
