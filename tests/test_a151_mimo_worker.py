"""W2-S2 acceptance tests: MiMo-native driving, -f prompts, sandbox honesty.

Covers brief B (MiMo-native ``actor``/``task`` team instructions while the dsh
text stays byte-identical) and C.4/C.5 (transport label ``mimo``, honest
``os_sandbox`` record, agents/tools progress) for the 3.15.1 wave-2 slice
W2-S2.
"""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from crewforeman_mcp import mimo_worker, quality  # noqa: E402

# Snapshot of the vendor="dsh" (default) output of
# build_harness_task('Do the thing', 8, 'chosen reason') taken BEFORE the
# vendor kwarg landed (wave-2 W2-S2). Byte-for-byte contract.
DSH_SNAPSHOT_SHA256 = (
    "d019153fded07ad785c5fa17df7ffb9b696a2fd13431317b3f0f9e07e286291c")

MIMO_FORBIDDEN = ("parallel()", "Harness", "workflow", "Chrome")


class TestVendorInstructions(unittest.TestCase):
    def _text(self, **kwargs):
        return quality.build_harness_task(
            "Do the thing", 8, "chosen reason", **kwargs)

    def test_a_vendor_mimo_text_is_actor_task_native(self):
        text = self._text(vendor="mimo")
        self.assertIn("actor", text)
        self.assertIn("`task`", text)
        self.assertIn("spawn", text)
        self.assertIn("reviewer", text.lower())
        self.assertIn("MiMo concurrency limit", text)
        for bad in MIMO_FORBIDDEN:
            self.assertNotIn(bad, text)

    def test_a2_vendor_xiaomi_alias_matches_mimo(self):
        self.assertEqual(self._text(vendor="xiaomi"),
                         self._text(vendor="mimo"))

    def test_b_dsh_text_byte_identical_to_snapshot(self):
        text = self._text()
        self.assertEqual(
            hashlib.sha256(text.encode("utf-8")).hexdigest(),
            DSH_SNAPSHOT_SHA256)
        self.assertIn("Harness allows", text)
        self.assertIn("parallel()", text)


class TestLongPromptFile(unittest.TestCase):
    def test_c_long_prompt_passed_via_file(self):
        workspace = tempfile.mkdtemp(prefix="w2s2-prompt-")
        long_prompt = "Fill the wave. " * 300  # > 2000 chars
        self.assertGreater(len(long_prompt), 2000)
        argv = mimo_worker.build_argv(long_prompt, workspace, "mimo-pro")
        self.assertIn("-f", argv)
        path = argv[argv.index("-f") + 1]
        self.assertEqual(Path(path).read_text(encoding="utf-8"), long_prompt)
        self.assertNotIn(long_prompt, argv)

    def test_c2_short_prompt_stays_inline(self):
        workspace = tempfile.mkdtemp(prefix="w2s2-prompt-")
        argv = mimo_worker.build_argv("do the thing", workspace, "mimo-pro")
        self.assertIn("do the thing", argv)
        self.assertNotIn("-f", argv)


class TestActorSpawnCounting(unittest.TestCase):
    SPAWN_LINE = json.dumps({
        "type": "tool_use",
        "part": {"type": "tool", "tool": "actor", "callID": "call_7",
                 "state": {"status": "completed",
                           "input": {"operation": {"action": "spawn"}}}},
        "data": {"name": "actor",
                 "input": {"operation": {"action": "spawn"}}}})

    def test_e_actor_spawn_events_count_subagents(self):
        parsed = mimo_worker.parse_event(self.SPAWN_LINE)
        self.assertEqual(parsed["kind"], "tool_use")
        self.assertEqual(parsed["name"], "actor")
        self.assertTrue(
            mimo_worker._is_subagent_spawn(parsed["name"], parsed["input"]))
        self.assertFalse(mimo_worker._is_subagent_spawn(
            "actor", {"operation": {"action": "status"}}))
        self.assertFalse(mimo_worker._is_subagent_spawn(
            "bash", parsed["input"]))


class TestRecordLabels(unittest.TestCase):
    def _result(self, **kwargs):
        base = dict(
            status="ok", answer="done", exit_code=0, error=None,
            tools={}, events_count=0, outputs=[], started=0.0,
            stderr_tail="",
            tokens={"input": 0, "cache_read": 0, "cache_write": 0,
                    "output": 0, "reasoning": 0},
            saw_usage=False, priced_cost=0.0, vendor_cost_steps=0,
            subagent_spawns=0, model="mimo-pro", cfg=None,
            preset="workspace-write", stalled=False, timed_out=False,
            stop_reason="ok", transport_session_id="")
        base.update(kwargs)
        return mimo_worker._result(**base)

    def test_d_transport_is_mimo_never_headless(self):
        record = self._result()
        self.assertEqual(record["transport"], "mimo")
        self.assertNotEqual(record["transport"], "headless")

    def test_d2_os_sandbox_record_is_honest(self):
        record = self._result(os_sandbox={"wrapped": True, "kind": "seatbelt",
                                          "enforcement": "enforced"})
        self.assertEqual(record["os_sandbox"]["wrapped"], True)
        self.assertEqual(record["os_sandbox"]["kind"], "seatbelt")
        record2 = self._result()
        self.assertEqual(record2["os_sandbox"]["wrapped"], False)

    def test_d3_wrap_command_meta_is_honest(self):
        from crewforeman_mcp import safety
        argv, meta = safety.wrap_command(
            ["mimo", "run", "t"], {"os_sandbox": False}, "/tmp")
        self.assertFalse(meta["wrapped"])
        self.assertIn("kind", meta)
        policy = {
            "os_sandbox": True, "os_sandbox_mode": "auto",
            "sandbox": "workspace-write",
            "os_sandbox_policy": {"kind": "seatbelt",
                                  "enforcement": "enforced",
                                  "abi": "seatbelt", "requested": "auto"},
        }
        wrapped_argv, meta2 = safety.wrap_command(
            ["mimo", "run", "t"], policy,
            tempfile.mkdtemp(prefix="w2s2-sb-"))
        if meta2["wrapped"]:
            self.assertEqual(meta2["kind"], "seatbelt")
            self.assertEqual(wrapped_argv[0], "sandbox-exec")
        else:
            self.assertTrue(meta2.get("reason"))


class TestEndToEndFakeMimo(unittest.TestCase):
    def _launcher(self):
        import build_fake_mimo
        script = Path(tempfile.mkdtemp(prefix="w2s2-fake-")) / "fake_mimo.py"
        script.write_text(build_fake_mimo.DEFAULT_FAKE_SCRIPT,
                          encoding="utf-8")
        return build_fake_mimo.build_launcher(script), script

    def test_e2e_record_spawns_and_prompt_file(self):
        launcher, script = self._launcher()
        workspace = tempfile.mkdtemp(prefix="w2s2-ws-")
        cfg = {"mimo_bin": str(launcher), "os_sandbox": "off"}
        long_prompt = "Fill the wave. " * 300
        result = mimo_worker.execute(
            cfg, workspace, long_prompt, model="mimo-pro", timeout=20)
        self.assertEqual(result["transport"], "mimo")
        self.assertNotEqual(result["transport"], "headless")
        self.assertIn("wrapped", result["os_sandbox"])
        self.assertFalse(result["os_sandbox"]["wrapped"])
        self.assertEqual(result["subagent_spawns"], 1)
        self.assertEqual(result["tools_used"].get("actor"), 1)
        record = json.loads(
            (Path(workspace) / "fake-mimo-last.json").read_text(encoding="utf-8"))
        self.assertEqual(record["prompt_source"], "file")
        self.assertIn("-f", record["argv"])
        self.assertEqual(record["prompt"], long_prompt)

    def test_e2e_wrapped_when_os_sandbox_enabled(self):
        launcher, _script = self._launcher()
        workspace = tempfile.mkdtemp(prefix="w2s2-ws-")
        cfg = {"mimo_bin": str(launcher), "os_sandbox": "auto"}
        result = mimo_worker.execute(
            cfg, workspace, "do the thing", model="mimo-pro", timeout=20)
        self.assertEqual(result["transport"], "mimo")
        record = result["os_sandbox"]
        self.assertIn("wrapped", record)
        if sys.platform == "darwin":
            self.assertTrue(record["wrapped"])
            self.assertEqual(record["kind"], "seatbelt")
        if record["wrapped"]:
            self.assertNotEqual(record["kind"], "none")

    def test_e2e_not_configured_reports_honestly(self):
        launcher, _script = self._launcher()
        workspace = tempfile.mkdtemp(prefix="w2s2-ws-")
        cfg = {"mimo_bin": str(launcher)}
        result = mimo_worker.execute(
            cfg, workspace, "do the thing", model="mimo-pro", timeout=20)
        self.assertFalse(result["os_sandbox"]["wrapped"])
        self.assertEqual(result["os_sandbox"].get("reason"), "not_configured")


if __name__ == "__main__":
    unittest.main()
