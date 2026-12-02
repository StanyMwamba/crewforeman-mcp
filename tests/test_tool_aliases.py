"""Section J tool rename contract tests (3.15.1).

Standard library only, Python 3.9 compatible. Run from ``repo/`` with::

    python3 -m unittest tests.test_tool_aliases

Covers the section J rename:

- ``crewforeman``, ``crewforeman_status``, ``crewforeman_cancel`` and
  ``crewforeman_resume`` are listed; the old DeepSeek names stay listed as
  deprecated aliases routing to the same handlers.
- ``ask_deepseek`` / ``consult_deepseek`` keep their names.
- Non-dsh job text uses
  "CrewForeman job <id> ... (worker: <environment>, model: <model>)".
"""

import json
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


def _tools_by_name(cfg):
    response = server.dispatch("tools/list", cfg=cfg)
    return {tool["name"]: tool for tool in response["result"]["tools"]}


class ToolAliasTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = base_env(self.root)
        self.cfg = load_config(config_path=self.root / "config.json", env=env)

    def test_new_and_old_names_are_listed(self):
        tools = _tools_by_name(self.cfg)
        for name in NEW_NAMES + OLD_NAMES:
            self.assertIn(name, tools)

    def test_old_names_are_flagged_deprecated(self):
        tools = _tools_by_name(self.cfg)
        for old_name, new_name in RENAMES.items():
            description = tools[old_name]["description"]
            self.assertTrue(
                description.startswith("Deprecated, use %s instead. " % new_name),
                old_name)
            self.assertNotIn("Deprecated", tools[new_name]["description"])

    def test_new_and_old_share_schema_and_handler(self):
        tools = _tools_by_name(self.cfg)
        for old_name, new_name in RENAMES.items():
            self.assertEqual(tools[new_name]["inputSchema"],
                             tools[old_name]["inputSchema"])
            self.assertEqual(
                tools[old_name]["description"],
                "Deprecated, use %s instead. %s"
                % (new_name, tools[new_name]["description"]))
        for old_name, new_name in RENAMES.items():
            self.assertIs(server.HANDLERS[new_name],
                          server.HANDLERS[old_name])
            self.assertIs(server.TOOL_IMPL[new_name],
                          server.TOOL_IMPL[old_name])

    def test_ask_and_consult_keep_their_names(self):
        tools = _tools_by_name(self.cfg)
        for name in ("ask_deepseek", "consult_deepseek"):
            self.assertIn(name, tools)
            self.assertNotIn("Deprecated", tools[name]["description"])
        self.assertIs(server.HANDLERS["ask_deepseek"], server.bg_ask)
        self.assertIs(server.HANDLERS["consult_deepseek"], server.bg_consult)

    def test_status_routing_matches_for_both_names(self):
        # No run id: both names take the same side-effect-free list path.
        new = server.dispatch("tools/call", {"name": "crewforeman_status",
                                             "arguments": {}}, cfg=self.cfg)
        old = server.dispatch("tools/call", {"name": "deepseek_job_status",
                                             "arguments": {}}, cfg=self.cfg)
        self.assertNotIn("error", new)
        self.assertEqual(new["result"], old["result"])

    def test_cancel_routing_matches_for_both_names(self):
        new = server.dispatch("tools/call", {"name": "crewforeman_cancel",
                                             "arguments": {}}, cfg=self.cfg)
        old = server.dispatch("tools/call", {"name": "deepseek_job_cancel",
                                             "arguments": {}}, cfg=self.cfg)
        self.assertTrue(new["result"]["isError"])
        self.assertTrue(old["result"]["isError"])
        self.assertEqual(new["result"]["content"][0]["text"],
                         old["result"]["content"][0]["text"])

    def test_job_text_rewritten_for_mimo_worker(self):
        args = {"builder_provider": "mimo",
                "builder_model": "xiaomi/mimo-v2.6-pro"}
        text = ("[DeepSeek job abc123 is still running in the background "
                "(building). It keeps going even if this call returns. Check "
                "it with deepseek_job_status run_id=abc123.]")
        rewritten = server._crewforeman_job_text(text, args, self.cfg)
        self.assertIn("CrewForeman job abc123", rewritten)
        self.assertNotIn("DeepSeek job", rewritten)
        self.assertIn("(worker: mimo, model: xiaomi/mimo-v2.6-pro)", rewritten)

    def test_job_text_kept_for_dsh_worker(self):
        text = ("[DeepSeek job abc123 is still running in the background "
                "(building). Check it with deepseek_job_status run_id=abc123.]")
        self.assertEqual(
            server._crewforeman_job_text(
                text, {"builder_provider": "deepseek-official"}, self.cfg),
            text)
        # Default config (no explicit provider) is the dsh worker too.
        self.assertEqual(server._crewforeman_job_text(text, {}, self.cfg), text)

    def test_harness_run_header_rewritten_for_mimo_worker(self):
        args = {"builder_provider": "mimo",
                "builder_model": "xiaomi/mimo-v2.6-pro"}
        text = "[DeepSeek Harness run abc123 | 12 s | subagents 4]"
        rewritten = server._crewforeman_job_text(text, args, self.cfg)
        self.assertEqual(
            rewritten,
            "[CrewForeman job abc123 | 12 s | subagents 4"
            " (worker: mimo, model: xiaomi/mimo-v2.6-pro)]")

    def test_mixed_workers_use_crewforeman_wording(self):
        args = {"workers": [{"provider": "deepseek", "agents": 8},
                            {"provider": "mimo", "agents": 8}],
                "builder_model": "mixed"}
        rewritten = server._crewforeman_job_text("[DeepSeek job abc queued.]",
                                                 args, self.cfg)
        self.assertIn("(worker: deepseek+mimo, model: mixed)", rewritten)

    def test_job_text_rewrite_is_idempotent(self):
        args = {"builder_provider": "mimo", "builder_model": "m"}
        once = server._crewforeman_job_text("[DeepSeek job abc queued.]",
                                            args, self.cfg)
        self.assertEqual(server._crewforeman_job_text(once, args, self.cfg),
                         once)

    def test_job_text_passthrough(self):
        self.assertIsNone(server._crewforeman_job_text(None, {}, self.cfg))
        self.assertEqual(server._crewforeman_job_text("[Job abc queued.]",
                                                      {"builder_provider": "mimo"},
                                                      self.cfg),
                         "[Job abc queued.]")

    def test_status_uses_spec_worker_for_rewrite(self):
        run_id = "20261121-120000-abcdef"
        jobs_dir = self.root / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        (jobs_dir / (run_id + ".job.json")).write_text(
            json.dumps({"tool": "harness_deepseek", "run_id": run_id,
                        "args": {"builder_provider": "mimo",
                                 "builder_model": "xiaomi/mimo-v2.6-pro"}}),
            encoding="utf-8")
        (jobs_dir / (run_id + ".status.json")).write_text(
            json.dumps({"status": "queued", "progress": "queued",
                        "queue_position": 0,
                        "priority_label": "P1 new build"}),
            encoding="utf-8")
        response = server.dispatch(
            "tools/call",
            {"name": "crewforeman_status",
             "arguments": {"run_id": run_id}}, cfg=self.cfg)
        self.assertNotIn("error", response)
        text = response["result"]["content"][0]["text"]
        self.assertIn("CrewForeman job ID %s" % run_id, text)
        self.assertNotIn("DeepSeek job", text)
        self.assertIn("(worker: mimo, model: xiaomi/mimo-v2.6-pro)", text)


if __name__ == "__main__":
    unittest.main()
