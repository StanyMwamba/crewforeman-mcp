"""W2-A tool-text contract: vendor-neutral crewforeman* descriptions (brief J gap 1a).

Strengthened wave-1 contract tests. Run from ``repo/`` with::

    python3 -m unittest tests.test_r3_tool_text
"""
import tempfile
import unittest
from pathlib import Path

from crewforeman_mcp import server
from crewforeman_mcp.config import load_config
from tests.fakes import base_env

NEW_NAMES = ("crewforeman", "crewforeman_status", "crewforeman_cancel",
             "crewforeman_resume")
OLD_NAMES = ("harness_deepseek", "deepseek_job_status", "deepseek_job_cancel",
             "resume_deepseek")
RENAMES = dict(zip(OLD_NAMES, NEW_NAMES))

WORKER_NAMES = ("MiMo Code", "Muse Code", "DeepSeek Harness")
WORKER_IDS = ("`mimo`", "`muse`", "`dsh`")
WORKER_PAIRS = ("MiMo Code `mimo`", "Muse Code `muse`",
                "DeepSeek Harness `dsh`")
# Single-vendor framings that must not survive in the four descriptions.
FORBIDDEN = (
    "Run a task through DeepSeek Harness",
    "DeepSeek job",
    "DeepSeek background job",
    "Resume a Harness run",
    "saved DSH session",
    "its Harness process group",
    "start Harness subagents",
    "fresh Harness",
    "Harness session token",
)
# Extra single-vendor leftovers: Harness-scoped nouns and old tool names
# must not appear in the four new top-level descriptions.
EXTRA_FORBIDDEN = (
    "Harness run",
    "Harness reviewer",
    "Harness process group",
    "Harness subagents",
    "Harness session",
    "DSH session",
    "harness_deepseek",
    "deepseek_job_status",
    "deepseek_job_cancel",
    "resume_deepseek",
)


def _tools_by_name(cfg):
    response = server.dispatch("tools/list", cfg=cfg)
    return {tool["name"]: tool for tool in response["result"]["tools"]}


class ToolTextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = base_env(self.root)
        self.cfg = load_config(config_path=self.root / "config.json", env=env)

    def test_four_descriptions_name_all_three_workers(self):
        tools = _tools_by_name(self.cfg)
        for name in NEW_NAMES:
            with self.subTest(tool=name):
                desc = tools[name]["description"]
                for worker in WORKER_NAMES + WORKER_IDS:
                    self.assertIn(worker, desc)

    def test_four_descriptions_are_vendor_neutral(self):
        tools = _tools_by_name(self.cfg)
        for name in NEW_NAMES:
            with self.subTest(tool=name):
                desc = tools[name]["description"]
                for phrase in FORBIDDEN:
                    self.assertNotIn(phrase, desc)

    def test_deprecated_aliases_still_exist(self):
        tools = _tools_by_name(self.cfg)
        for old_name, new_name in RENAMES.items():
            with self.subTest(alias=old_name):
                self.assertIn(old_name, tools)
                self.assertTrue(
                    tools[old_name]["description"].startswith(
                        "Deprecated, use %s instead. " % new_name))
                self.assertEqual(tools[new_name]["inputSchema"],
                                 tools[old_name]["inputSchema"])
                self.assertIs(server.HANDLERS[new_name],
                              server.HANDLERS[old_name])

    # --- W2-A contract strengthening below ---

    def test_each_description_pairs_worker_name_with_id(self):
        # Each tool must name each worker as the exact "Name `id`" pair,
        # so a description cannot drop the id or split the pairing.
        tools = _tools_by_name(self.cfg)
        for name in NEW_NAMES:
            with self.subTest(tool=name):
                desc = tools[name]["description"]
                for pair in WORKER_PAIRS:
                    self.assertIn(pair, desc)

    def test_new_descriptions_mention_crewforeman_and_not_deprecated(self):
        tools = _tools_by_name(self.cfg)
        for name in NEW_NAMES:
            with self.subTest(tool=name):
                desc = tools[name]["description"]
                self.assertIn("CrewForeman", desc)
                self.assertNotIn("Deprecated", desc)

    def test_new_descriptions_are_distinct_and_substantive(self):
        tools = _tools_by_name(self.cfg)
        seen = set()
        for name in NEW_NAMES:
            with self.subTest(tool=name):
                desc = tools[name]["description"]
                self.assertGreater(len(desc), 80)
                self.assertNotIn(desc, seen)
                seen.add(desc)

    def test_new_descriptions_have_no_extra_single_vendor_phrases(self):
        tools = _tools_by_name(self.cfg)
        for name in NEW_NAMES:
            with self.subTest(tool=name):
                desc = tools[name]["description"]
                for phrase in EXTRA_FORBIDDEN:
                    self.assertNotIn(phrase, desc)

    def test_alias_surface_contract_is_exact(self):
        # All eight names listed; each alias description is exactly the
        # deprecation prefix plus the live new description; schema,
        # handler and impl are shared.
        tools = _tools_by_name(self.cfg)
        for name in NEW_NAMES + OLD_NAMES:
            with self.subTest(tool=name):
                self.assertIn(name, tools)
        for old_name, new_name in RENAMES.items():
            with self.subTest(alias=old_name):
                self.assertEqual(
                    tools[old_name]["description"],
                    "Deprecated, use %s instead. %s"
                    % (new_name, tools[new_name]["description"]))
                self.assertEqual(tools[new_name]["inputSchema"],
                                 tools[old_name]["inputSchema"])
                self.assertIs(server.HANDLERS[new_name],
                              server.HANDLERS[old_name])
                self.assertIs(server.TOOL_IMPL[new_name],
                              server.TOOL_IMPL[old_name])

    def test_alias_routing_matches_for_status_and_cancel(self):
        # Old and new names route to the same result through tools/call.
        new_status = server.dispatch(
            "tools/call", {"name": "crewforeman_status", "arguments": {}},
            cfg=self.cfg)
        old_status = server.dispatch(
            "tools/call", {"name": "deepseek_job_status", "arguments": {}},
            cfg=self.cfg)
        self.assertNotIn("error", new_status)
        self.assertEqual(new_status["result"], old_status["result"])
        new_cancel = server.dispatch(
            "tools/call", {"name": "crewforeman_cancel", "arguments": {}},
            cfg=self.cfg)
        old_cancel = server.dispatch(
            "tools/call", {"name": "deepseek_job_cancel", "arguments": {}},
            cfg=self.cfg)
        self.assertTrue(new_cancel["result"]["isError"])
        self.assertTrue(old_cancel["result"]["isError"])
        self.assertEqual(new_cancel["result"]["content"][0]["text"],
                         old_cancel["result"]["content"][0]["text"])

    def test_generic_param_blurbs_are_vendor_neutral(self):
        # Generic-concept params must not present one vendor as the worker;
        # genuinely dsh-specific knobs (transport, approval) keep dsh words.
        tools = _tools_by_name(self.cfg)
        schemas = {name: (tools[name].get("inputSchema") or {})
                   .get("properties", {}) for name in NEW_NAMES}
        subagents = schemas["crewforeman"]["subagents"]["description"]
        self.assertIn("Worker subagents", subagents)
        for token in ("dsh", "mimo", "muse"):
            self.assertIn(token, subagents)
        self.assertNotIn("Harness subagents", subagents)
        review = (schemas["crewforeman"]["independent_review"]
                  ["description"])
        self.assertIn("fresh reviewer", review)
        self.assertNotIn("Harness reviewer", review)
        seconds = schemas["crewforeman"]["max_seconds"]["description"]
        self.assertIn("per worker process", seconds)
        self.assertNotIn("Harness process", seconds)
        run_id = (schemas["crewforeman_resume"]["run_id"]["description"])
        self.assertEqual(run_id, "Saved CrewForeman run id.")


if __name__ == "__main__":
    unittest.main()
