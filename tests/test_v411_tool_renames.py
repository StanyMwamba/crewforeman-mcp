"""v4.1.1 tool rename contract tests (offline, stdlib only, py3.9).

Proves the four renamed public tools are listed under their new
crewforeman_* names only, the old names stay callable through dispatch
as hidden aliases for the identical handlers (including task-augmented
calls), mac mode cannot be bypassed via the legacy names, and the 4.0
deprecated aliases plus versions are unchanged.
"""

import tempfile
import time
import unittest
from pathlib import Path

from crewforeman_mcp import config, observability, server
from crewforeman_mcp.config import load_config
from tests.fakes import base_env

PAIRS = {
    "deepseek_maintenance": "crewforeman_maintenance",
    "list_deepseek_runs": "crewforeman_list_runs",
    "read_deepseek_run": "crewforeman_read_run",
    "rate_deepseek_run": "crewforeman_rate_run",
}
NEW_NAMES = tuple(PAIRS.values())
OLD_NAMES = tuple(PAIRS.keys())


def _tools(cfg, tool_mode="all"):
    response = server.dispatch("tools/list", tool_mode=tool_mode, cfg=cfg)
    return response["result"]["tools"]


def _by_name(cfg, tool_mode="all"):
    return {tool["name"]: tool for tool in _tools(cfg, tool_mode)}


def _text(response):
    return response["result"]["content"][0]["text"]


def _recorder(calls):
    def record(args, cfg=None):
        calls.append(args)
        return "SENTINEL"
    return record


class V411ToolRenameTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = base_env(self.root)
        self.cfg = load_config(config_path=self.root / "config.json", env=env)

    def _restore(self, name, fn):
        server.HANDLERS[name] = fn

    def test_discovery_lists_new_names_only(self):
        tools = _tools(self.cfg)
        names = [tool["name"] for tool in tools]
        for name in NEW_NAMES:
            self.assertIn(name, names)
        for name in OLD_NAMES:
            self.assertNotIn(name, names)
        self.assertEqual(len(tools), 21)  # 4.2.2 removed ask/consult/swarm
        self.assertEqual(len(names), len(set(names)))

    def test_schemas_preserved_and_handler_identity(self):
        tools = _by_name(self.cfg)
        maint = tools["crewforeman_maintenance"]["inputSchema"]
        self.assertEqual(maint["required"], ["action"])
        action_enum = set(
            maint["properties"]["action"].get("enum", []))
        self.assertTrue(
            {"status", "health", "clear_health", "cleanup", "dry_run"}
            <= action_enum)
        rate = tools["crewforeman_rate_run"]["inputSchema"]
        self.assertEqual(set(rate["required"]), {"run_id", "rating"})
        self.assertEqual(
            rate["properties"]["rating"].get("enum"), ["up", "down"])
        read = tools["crewforeman_read_run"]["inputSchema"]
        self.assertEqual(read["required"], ["run_id"])
        listing = tools["crewforeman_list_runs"]["inputSchema"]
        self.assertEqual(
            listing["properties"]["limit"].get("type"), "integer")
        for old_name, new_name in PAIRS.items():
            self.assertEqual(server.LEGACY_TOOL_ALIASES[old_name], new_name)
            self.assertNotIn(old_name, server.HANDLERS)
            self.assertNotIn(old_name, server.TOOL_IMPL)
            self.assertIs(server.HANDLERS[new_name], server.TOOL_IMPL[new_name])

    def test_mocked_handler_identity_old_and_new(self):
        for old_name, new_name in PAIRS.items():
            calls = []
            original = server.HANDLERS[new_name]
            server.HANDLERS[new_name] = _recorder(calls)
            self.addCleanup(self._restore, new_name, original)
            args = {"probe": old_name}
            old_resp = server.dispatch(
                "tools/call", {"name": old_name, "arguments": args},
                cfg=self.cfg)
            new_resp = server.dispatch(
                "tools/call", {"name": new_name, "arguments": args},
                cfg=self.cfg)
            self.assertEqual(_text(old_resp), "SENTINEL", old_name)
            self.assertEqual(_text(new_resp), "SENTINEL", new_name)
            self.assertEqual(calls, [args, args], old_name)
            server.HANDLERS[new_name] = original

    def test_real_handler_equivalence(self):
        new_list = server.dispatch(
            "tools/call", {"name": "crewforeman_list_runs", "arguments": {}},
            cfg=self.cfg)
        old_list = server.dispatch(
            "tools/call", {"name": "list_deepseek_runs", "arguments": {}},
            cfg=self.cfg)
        self.assertNotIn("error", new_list)
        self.assertNotIn("error", old_list)
        self.assertEqual(new_list["result"], old_list["result"])
        new_read = server.dispatch(
            "tools/call",
            {"name": "crewforeman_read_run",
             "arguments": {"run_id": "missing"}}, cfg=self.cfg)
        old_read = server.dispatch(
            "tools/call",
            {"name": "read_deepseek_run",
             "arguments": {"run_id": "missing"}}, cfg=self.cfg)
        self.assertTrue(new_read["result"]["isError"])
        self.assertTrue(old_read["result"]["isError"])
        self.assertEqual(_text(new_read), _text(old_read))

    def test_mac_mode_no_bypass(self):
        mac_names = [tool["name"] for tool in _tools(self.cfg, "mac")]
        for name in OLD_NAMES + NEW_NAMES:
            self.assertNotIn(name, mac_names)
        for name in OLD_NAMES + NEW_NAMES:
            response = server.dispatch(
                "tools/call", {"name": name, "arguments": {}},
                tool_mode="mac", cfg=self.cfg)
            self.assertIn("error", response, name)
            self.assertEqual(response["error"].get("code"), -32602, name)

    def test_task_support_via_old_name(self):
        calls = []
        new_name = "crewforeman_list_runs"
        original = server.HANDLERS[new_name]
        server.HANDLERS[new_name] = _recorder(calls)
        self.addCleanup(self._restore, new_name, original)
        response = server.dispatch(
            "tools/call",
            {"name": "list_deepseek_runs", "arguments": {}, "task": {}},
            cfg=self.cfg)
        self.assertNotIn("error", response)
        task_id = response["result"]["task"]["taskId"]
        self.assertTrue(task_id)
        deadline = time.time() + 5
        while not calls and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(calls), 1)
        # Let the task thread finish its store writes before tearDown
        # removes the temp dir, or cleanup races the completion write.
        deadline = time.time() + 5
        status = None
        while time.time() < deadline:
            current = server.dispatch(
                "tasks/get", {"taskId": task_id}, cfg=self.cfg)
            status = (current.get("result") or {}).get("status")
            if status in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.05)
        self.assertEqual(status, "completed")

    def test_deprecated_aliases_and_versions_preserved(self):
        tools = _by_name(self.cfg)
        for old_name in ("harness_deepseek", "deepseek_job_status",
                         "deepseek_job_cancel", "resume_deepseek"):
            self.assertIn(old_name, tools)
            self.assertTrue(
                tools[old_name]["description"].startswith(
                    "Deprecated, use "), old_name)
        for name in ("ask_deepseek", "consult_deepseek", "swarm_deepseek"):
            self.assertNotIn(name, tools)  # removed in 4.2.2
        self.assertEqual(server.LEGACY_TOOL_ALIASES, {
            **PAIRS,
            "keep_mac_awake": "keep_awake",
            "mac_screenshot": "take_screenshot",
            "restart_claude_app": "restart_client_app",
        })
        self.assertEqual(config.SERVER_VERSION, "4.2.2")
        self.assertEqual(observability.SERVICE_VERSION, "4.2.2")


if __name__ == "__main__":
    unittest.main()
