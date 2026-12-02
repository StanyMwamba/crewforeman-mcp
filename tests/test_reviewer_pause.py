"""Exercise reviewer selection and resume through the public tool handlers."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crewforeman_mcp import jobs, server
from crewforeman_mcp.config import load_config
from crewforeman_mcp.store import find_run
from tests import codex_fakes, fakes, mimo_fakes, muse_fakes

CODEX_MODEL = "gpt-5.1-codex"


class ReviewerPauseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        dsh = fakes.write_fake_dsh(self.root / "fake-dsh")
        muse = muse_fakes.write_fake_muse(self.root / "fake-muse")
        codex = codex_fakes.write_fake_codex(self.root / "fake-codex")
        mimo = mimo_fakes.write_fake_mimo(self.root / "fake-mimo")
        self.codex_argv = self.root / "codex-argv.jsonl"
        self.env = fakes.base_env(self.root, fake_dsh=dsh)
        self.env.update({
            "MUSE_BIN": str(muse),
            "CODEX_BIN": str(codex),
            "MIMO_BIN": str(mimo),
            # Native MiMo wrapping has its own integration suite.
            "DSH_MIMO_OS_SANDBOX": "off",
            "DSH_CODEX_DEFAULT_MODEL": CODEX_MODEL,
            "FAKE_DSH_ARGV": str(self.root / "dsh-argv.jsonl"),
            "FAKE_CODEX_ARGV": str(self.codex_argv),
            "FAKE_MUSE_SESSIONS": str(self.root / "muse-sessions"),
            "DSH_AUTO_SKILLS": "off",
            "DSH_LIVE_SCALING": "0",
        })
        patch = mock.patch.dict(os.environ, self.env)
        patch.start()
        self.addCleanup(patch.stop)
        self.cfg = load_config(config_path=self.root / "config.json", env=self.env)
        self.cfg._values["codex_default_model"] = CODEX_MODEL

    def _build(self, **overrides):
        args = {
            "prompt": "Build a short summary.",
            "title": "Reviewer pause regression",
            "workspace": str(self.workspace),
            "sandbox": "workspace-write",
            "mode": "standard",
            "builder_provider": "muse",
            "builder_model": "muse-ember-1.0",
            "reviewer_provider": "codex",
            "quality": True,
            "independent_review": True,
            "quality_rounds": 1,
            "subagents": 0,
            "max_seconds": 20,
            "job_max_seconds": 90,
        }
        args.update(overrides)
        server.TOOL_IMPL["crewforeman"](args, self.cfg)
        return self._saved_build()

    def _saved_build(self):
        records = list(Path(self.cfg.log_dir).glob("*.json"))
        self.assertEqual(len(records), 1)
        return find_run(records[0].stem, self.cfg)[0]

    def _pause(self):
        self.cfg._values["reviewers"] = [{
            "name": "muse", "provider": "muse", "model": "muse-ember-1.0",
        }]
        run = self._build(reviewer_provider="muse",
                          reviewer_model="muse-ember-1.0")
        self.assertTrue(run.get("reviewer_attention"))
        return run

    def _assert_codex_review(self, run):
        self.assertFalse(run.get("reviewer_attention"), run.get("reviewer_choice"))
        self.assertEqual(run["reviewer_choice"]["model"], CODEX_MODEL)
        self.assertEqual(run["quality_score"], 7.0)
        calls = [codex_fakes.parse_cli(json.loads(line))
                 for line in self.codex_argv.read_text().splitlines()]
        reviews = [call for call in calls
                   if call.get("subcommand") == "exec"
                   and "INDEPENDENT REVIEWER" in (call.get("task") or "")]
        self.assertEqual([call.get("model") for call in reviews], [CODEX_MODEL])

    def test_muse_override_launches_explicit_codex_reviewer(self):
        self.cfg._values["builder_provider"] = "unrecognized-default"
        self.cfg._values["builder_model"] = "unrecognized-default"
        self._assert_codex_review(self._build())

    def test_deepseek_builder_launches_codex_reviewer(self):
        self._assert_codex_review(self._build(
            builder_provider="deepseek-official", builder_model="deepseek-flash"))

    def test_mimo_builder_launches_codex_reviewer(self):
        self._assert_codex_review(self._build(
            builder_provider="mimo", builder_model="mimo-v2.6-pro"))

    def test_muse_builder_selects_explicit_sonnet(self):
        model = "claude-sonnet-5-5"
        self.cfg._values["providers"] = [{
            "name": "anthropic", "vendor": "Anthropic",
            "base_url": "https://api.anthropic.com", "models": [model],
        }]
        run = self._build(reviewer_provider="anthropic", reviewer_model=model)
        self.assertFalse(run.get("reviewer_attention"), run.get("reviewer_choice"))
        self.assertEqual(run["reviewer_choice"]["vendor"], "Anthropic")
        self.assertEqual(run["reviewer_choice"]["model"], model)
        self.assertIsNotNone(run["quality_score"])

    def test_unknown_builder_still_pauses_without_starting_codex(self):
        self.cfg._values["providers"] = [{
            "name": "unrecognized-lab", "vendor": "unrecognized-lab",
            "base_url": "https://example.invalid", "models": ["custom-model"],
        }]
        run = self._build(builder_provider="unrecognized-lab",
                          builder_model="custom-model")
        self.assertEqual(run["builder"]["status"], "ok")
        self.assertEqual(run["reviewer_choice"]["reason"], "builder_vendor_unknown")
        self.assertFalse(self.codex_argv.exists())

    def test_muse_billing_failure_is_attributed_to_meta(self):
        self.cfg._values.update(dsh_provider="kimi", dsh_model="kimi-k2")
        with mock.patch.dict(os.environ, {"FAKE_MUSE_MODE": "billing"}):
            with self.assertRaisesRegex(RuntimeError, "Meta/Muse.*billing"):
                self._build(quality=False, independent_review=False)
        run = self._saved_build()
        self.assertEqual(run["status"], "no_balance")
        self.assertIn("Meta/Muse", run["error"])
        self.assertIn("billing verification failed", run["error"], run.get("builder"))
        self.assertIn("https://dev.meta.ai/", run["error"])
        self.assertNotIn("Moonshot", run["error"])

    def test_standard_reviewer_pause_resumes_after_worker_exits(self):
        run = self._pause()
        run_id = run["id"]
        jobs_dir = Path(self.cfg.jobs_dir)
        jobs_dir.mkdir(parents=True, exist_ok=True)
        status = jobs_dir / (run_id + ".status.json")
        choice = {"run_id": run_id, "answer": "decline"}
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
        try:
            jobs.write_status(status, status="done", progress="needs_input",
                              pid=worker.pid)
            with self.assertRaisesRegex(RuntimeError, "still (alive|running)"):
                server.TOOL_IMPL["crewforeman_resume"](choice, self.cfg)
            with self.assertRaisesRegex(RuntimeError, "still (alive|running)"):
                server.HANDLERS["crewforeman_resume"](choice, self.cfg)
        finally:
            worker.terminate()
            worker.wait(timeout=5)
        self.cfg._values["default_mode"] = "crosscheck"
        server.TOOL_IMPL["crewforeman_resume"](choice, self.cfg)
        records = [find_run(path.stem, self.cfg)[0]
                   for path in Path(self.cfg.log_dir).glob("*.json")
                   if path.stem != run_id]
        self.assertEqual(len(records), 1)
        resumed = records[0]
        self.assertEqual(resumed["resumed_from"], run_id)
        self.assertEqual(resumed["mode"], "standard")
        self.assertEqual(Path(resumed["workspace"]).expanduser(), self.workspace)
        self.assertEqual(resumed["title"], "Reviewer pause regression")
        self.assertFalse(resumed.get("reviewer_attention"))
        self.assertFalse(resumed.get("crosscheck_config"))

    def test_status_is_running_until_recorded_vendor_exits(self):
        run = self._pause()
        run_id = run["id"]
        jobs_dir = Path(self.cfg.jobs_dir)
        jobs_dir.mkdir(parents=True, exist_ok=True)
        status = jobs_dir / (run_id + ".status.json")
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
        try:
            jobs.write_status(status, status="done", progress="needs_input",
                              result="paused", child_pid=child.pid)
            text = server.TOOL_IMPL["crewforeman_status"]({"run_id": run_id}, self.cfg)
            self.assertIn("still running", text)
            state = server.TOOL_IMPL["crewforeman_status"](
                {"run_id": run_id, "events_since": 0}, self.cfg)
            self.assertFalse(state["terminal"])
            self.assertIsNone(state["question"])
        finally:
            child.terminate()
            child.wait(timeout=5)
        text = server.TOOL_IMPL["crewforeman_status"]({"run_id": run_id}, self.cfg)
        self.assertIn("paused", text)
