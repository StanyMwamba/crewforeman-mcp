"""3.15.1 release contract: version, schema, docs and README constraints."""

import json
import os
import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import deepseek_mcp
from deepseek_mcp import config, observability, server


def _read(relative):
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


class VersionTests(unittest.TestCase):
    def test_package_versions(self):
        self.assertEqual(deepseek_mcp.__version__, "3.15.1")
        self.assertEqual(config.SERVER_VERSION, "3.15.1")
        self.assertEqual(observability.SERVICE_VERSION, "3.15.1")

    def test_pyproject_version(self):
        text = _read("pyproject.toml")
        match = re.search(r'^version = "([^"]+)"$', text, re.MULTILINE)
        self.assertEqual(match.group(1), "3.15.1")

    def test_changelog_top_section(self):
        text = _read("CHANGELOG.md")
        self.assertEqual(re.search(r"^## (\d+\.\d+\.\d+)", text, re.MULTILINE).group(1),
                         "3.15.1")
        self.assertIn("crosscheck", text.lower())
        self.assertIn("audit", text.lower())


class ReadmeTests(unittest.TestCase):
    def setUp(self):
        self.text = _read("README.md")
        self.lines = self.text.splitlines()

    def test_line_cap_and_no_dollar(self):
        self.assertLessEqual(len(self.lines), 220)
        self.assertIsNone(re.search(r"\$\d", self.text),
                          "README must not quote prices")

    def test_protected_blocks_stay(self):
        # Section G restored the origin/main README and the LEAD owns its
        # final wording.  The guards below protect the blocks that shape
        # keeps: the two mermaid flows, the Convergence section, the roles
        # table and the bold cross-vendor line.
        self.assertEqual(
            len(re.findall(r"^```mermaid$", self.text, re.MULTILINE)), 2)
        self.assertIn("## Convergence", self.text)
        self.assertIn("| Builder | `mimo`, `muse`, or `dsh` |",
                      self.text)
        self.assertIn("**Using a reviewer from a different vendor means a "
                      "model never grades its own work.**", self.text)
        # The docs index is the block a newcomer must not lose.
        self.assertIn("docs/CROSSCHECK.md", self.text)
        self.assertIn("docs/PARALLEL.md", self.text)

    def test_links_new_docs(self):
        self.assertIn("docs/CROSSCHECK.md", self.text)
        self.assertIn("docs/PARALLEL.md", self.text)


class DocsTests(unittest.TestCase):
    def test_crosscheck_doc_covers_the_contract(self):
        text = _read("docs/CROSSCHECK.md")
        for term in ("crosscheck_threshold", "10.0", "crosscheck_max_rounds",
                     "crosscheck_below_threshold", "2.0", "BLOCKING",
                     "breaker", "spec checker", "rescue", "PLAN.json",
                     "CROSSCHECK.json", "audit_sample_rate"):
            self.assertIn(term, text, term)
        self.assertNotIn("$", text)

    def test_parallel_doc_covers_the_contract(self):
        text = _read("docs/PARALLEL.md")
        for term in ("auto_parallel", "0.85", "disjoint", "serial",
                     "worktree", "git apply", "rebase", "confidence",
                     "stray"):
            self.assertIn(term, text, term)
        self.assertNotIn("$", text)


class SchemaTests(unittest.TestCase):
    def test_harness_schema_exposes_new_arguments(self):
        tool = next(item for item in server.TOOLS
                    if item.get("name") == "harness_deepseek")
        props = tool["inputSchema"]["properties"]
        for key in ("mode", "crosscheck_threshold", "crosscheck_crews",
                    "crosscheck_crew_size", "crosscheck_max_rounds",
                    "audit_review", "audit_sample_rate",
                    "audit_spot_requirements", "audit_spot_fixes",
                    "risk_paths", "auto_parallel",
                    "auto_parallel_min_confidence"):
            self.assertIn(key, props, key)
        self.assertEqual(set(props["mode"]["enum"]), {"standard", "crosscheck"})
        self.assertEqual(props["crosscheck_threshold"]["maximum"], 10)
        self.assertEqual(props["crosscheck_threshold"]["minimum"], 0)
        self.assertEqual(props["risk_paths"]["type"], "array")
        self.assertEqual(props["risk_paths"]["items"]["type"], "string")

    def test_config_defaults(self):
        self.assertEqual(config.DEFAULTS["crosscheck_threshold"], 10.0)
        self.assertEqual(config.DEFAULTS["crosscheck_max_rounds"], 3)
        self.assertEqual(config.DEFAULTS["crosscheck_crews"], 2)
        self.assertEqual(config.DEFAULTS["crosscheck_crew_size"], 4)
        self.assertEqual(config.DEFAULTS["audit_sample_rate"], 1.0)
        self.assertEqual(config.DEFAULTS["audit_spot_requirements"], 3)
        self.assertEqual(config.DEFAULTS["audit_spot_fixes"], 2)
        self.assertEqual(config.DEFAULTS["risk_paths"], [])
        self.assertEqual(config.DEFAULTS["default_mode"], "")
        self.assertTrue(config.DEFAULTS["auto_parallel"])
        self.assertEqual(config.DEFAULTS["auto_parallel_min_confidence"], 0.85)

    def test_example_config_parses_and_has_keys(self):
        data = json.loads(_read("config.example.json"))
        for key in ("default_mode", "crosscheck_threshold", "crosscheck_crews",
                    "crosscheck_crew_size", "crosscheck_max_rounds",
                    "audit_review", "audit_sample_rate",
                    "audit_spot_requirements", "audit_spot_fixes",
                    "auto_parallel", "auto_parallel_min_confidence"):
            self.assertIn(key, data, key)


class ResumeSurfaceTests(unittest.TestCase):
    def test_crosscheck_surface_is_replayed(self):
        from deepseek_mcp.harness import _resume_job_args
        saved = {
            "mode": "crosscheck",
            "crosscheck_config": {
                "threshold": 9.5, "max_rounds": 2, "crews": 3,
                "crew_size": 2, "subagents": 6, "audit_review": True,
                "audit_sample_rate": 0.4, "audit_spot_requirements": 4,
                "audit_spot_fixes": 1, "risk_paths": ["billing/**"],
            },
        }
        out = _resume_job_args(saved, {})
        self.assertEqual(out["mode"], "crosscheck")
        self.assertEqual(out["crosscheck_threshold"], 9.5)
        self.assertEqual(out["crosscheck_max_rounds"], 2)
        self.assertEqual(out["crosscheck_crews"], 3)
        self.assertEqual(out["crosscheck_crew_size"], 2)
        self.assertEqual(out["subagents"], 6)
        self.assertTrue(out["audit_review"])
        self.assertEqual(out["audit_sample_rate"], 0.4)
        self.assertEqual(out["audit_spot_requirements"], 4)
        self.assertEqual(out["risk_paths"], ["billing/**"])

    def test_checkpoint_spec_replays_when_run_record_is_missing(self):
        from deepseek_mcp.harness import _resume_job_args
        spec = {
            "mode": "crosscheck",
            "crosscheck_config": {
                "threshold": 9.0, "max_rounds": 2, "crews": 2,
                "crew_size": 4, "subagents": 8, "audit_review": True,
            },
        }
        out = _resume_job_args({}, spec)
        self.assertEqual(out["mode"], "crosscheck")
        self.assertEqual(out["crosscheck_threshold"], 9.0)
        self.assertEqual(out["crosscheck_max_rounds"], 2)
        self.assertEqual(out["subagents"], 8)

    def test_crosscheck_without_frozen_config_fails_closed(self):
        from deepseek_mcp.harness import _resume_job_args
        with self.assertRaises(RuntimeError):
            _resume_job_args({"mode": "crosscheck"}, {})

    def test_parallel_surface_is_replayed_from_spec(self):
        from deepseek_mcp.harness import _resume_job_args
        out = _resume_job_args(
            {"auto_parallel": False},
            {"auto_parallel_min_confidence": 0.7,
             "write_set": ["src/a.py"]})
        self.assertFalse(out["auto_parallel"])
        self.assertEqual(out["auto_parallel_min_confidence"], 0.7)
        self.assertEqual(out["write_set"], ["src/a.py"])


if __name__ == "__main__":
    unittest.main()
