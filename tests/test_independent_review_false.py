"""Explicit independent_review=false must skip reviewer selection (Bug B).

Mirrors tests/test_reviewer_pause.py fake setup.  Regression: the crosscheck
path used to force independent_review=True unconditionally, and a caller
decline was indistinguishable from the derived-disabled case.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crewforeman_mcp import harness as harness_mod
from crewforeman_mcp import server
from crewforeman_mcp.config import load_config
from crewforeman_mcp.store import find_run
from tests import codex_fakes, fakes, mimo_fakes, muse_fakes

CODEX_MODEL = "gpt-5.1-codex"


class IndependentReviewFalseTests(unittest.TestCase):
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
        # No configured reviewer candidates: selection would have nothing
        # valid to launch (the Anthropic reviewer is unavailable here).
        self.cfg._values["reviewers"] = []

    def _build(self, **overrides):
        args = {
            "prompt": "Build a short summary.",
            "title": "Independent review declined",
            "workspace": str(self.workspace),
            "sandbox": "workspace-write",
            "mode": "standard",
            "builder_provider": "muse",
            "builder_model": "muse-ember-1.0",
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
        self.assertEqual(len(records), 1, records)
        return find_run(records[0].stem, self.cfg)[0]

    def _assert_no_reviewer_call(self):
        if not self.codex_argv.exists():
            return
        calls = [codex_fakes.parse_cli(json.loads(line))
                 for line in self.codex_argv.read_text().splitlines() if line.strip()]
        reviews = [call for call in calls
                   if call.get("subcommand") == "exec"
                   and "INDEPENDENT REVIEWER" in (call.get("task") or "")]
        self.assertEqual(reviews, [])

    def test_explicit_false_finishes_ok_unreviewed(self):
        run = self._build(independent_review=False)
        self.assertEqual(run["status"], "ok_unreviewed", run.get("status_detail"))
        self.assertFalse(run["review_passed"])
        self.assertFalse(run["independent_review"])
        self.assertTrue(run.get("independent_review_declined"))
        self.assertFalse(run.get("reviewer_attention"))
        self.assertNotEqual(run["status"], "needs_input")
        self._assert_no_reviewer_call()

    def test_explicit_false_string_finishes_ok_unreviewed(self):
        run = self._build(independent_review="false")
        self.assertEqual(run["status"], "ok_unreviewed", run.get("status_detail"))
        self.assertFalse(run["review_passed"])
        self.assertTrue(run.get("independent_review_declined"))
        self.assertFalse(run.get("reviewer_attention"))

    def test_crosscheck_explicit_false_is_not_forced(self):
        # The crosscheck block used to force independent_review=True; an
        # explicit caller decline must survive it and skip reviewer
        # selection instead of pausing for a reviewer choice.
        run = self._build(mode="crosscheck", independent_review=False)
        self.assertEqual(run["mode"], "crosscheck")
        self.assertFalse(run["independent_review"])
        self.assertTrue(run.get("independent_review_declined"))
        self.assertFalse(run.get("reviewer_attention"))
        self.assertNotEqual(run["status"], "needs_input")
        self.assertIn(run["status"],
                      ("ok_unreviewed", "crosscheck_below_threshold"),
                      run.get("status_detail"))
        if run["status"] == "ok_unreviewed":
            self.assertFalse(run["review_passed"])
        self._assert_no_reviewer_call()

    def test_fix_round_plan_repair_clears_plan_invalid(self):
        # Regression: the crosscheck gate captured plan_parts once before
        # the build wave and reused that snapshot for every fix-round
        # refresh, so a fix round that repaired PLAN.json (disjoint
        # write sets) could never clear plan_invalid and the score
        # stayed 0.00 forever.  Each refresh must re-read the plan.
        def _plan(p1_files, p2_files):
            return {"version": 1, "task_type": "code", "parts": [
                {"id": "p1", "title": "one", "write_set": p1_files,
                 "depends_on": []},
                {"id": "p2", "title": "two", "write_set": p2_files,
                 "depends_on": []},
            ], "files_expected": [], "tests_expected": [], "risks": [],
                "write_set": p1_files + p2_files}

        (self.workspace / "PLAN.json").write_text(json.dumps(
            _plan(["a.py", "shared.py"], ["shared.py", "b.py"])))
        fixed_plan = _plan(["a.py"], ["b.py"])
        (self.workspace / "CROSSCHECK.json").write_text(json.dumps({
            "version": 1,
            "parts": [
                {"id": "p1", "write_set": ["a.py"], "depends_on": [],
                 "status": "built", "builder_crew": "crew-1",
                 "checker_crew": "crew-2", "rescued": False},
                {"id": "p2", "write_set": ["b.py"], "depends_on": [],
                 "status": "built", "builder_crew": "crew-2",
                 "checker_crew": "crew-1", "rescued": False},
            ],
            "findings": [],
            "requirements": [
                {"id": "R1", "text": "part one done", "part_id": "p1",
                 "required": True, "checked_by": "crew-2",
                 "evidence": "seeded checker evidence", "passed": True},
                {"id": "R2", "text": "part two done", "part_id": "p2",
                 "required": True, "checked_by": "crew-1",
                 "evidence": "seeded checker evidence", "passed": True},
            ],
            "rounds": [], "rescues": [],
        }))
        original_execute = harness_mod._execute_once
        repairs = []

        def _repairing_execute(cfg, workspace, task, *args, **kwargs):
            if ("Keep the existing parts, crews and write sets;"
                    in str(task)):
                Path(workspace, "PLAN.json").write_text(
                    json.dumps(fixed_plan))
                repairs.append(True)
            return original_execute(cfg, workspace, task, *args, **kwargs)

        with mock.patch.object(harness_mod, "_execute_once",
                               _repairing_execute):
            run = self._build(mode="crosscheck", independent_review=False)
        self.assertTrue(repairs, "fix round never ran")
        record = run.get("crosscheck") or {}
        self.assertEqual((record.get("plan") or {}).get("status"), "ok",
                         record.get("plan"))
        evaluation = run.get("crosscheck_evaluation") or {}
        plan_reasons = [reason for reason in evaluation.get("reasons") or []
                        if str(reason).startswith("plan_")]
        self.assertEqual(plan_reasons, [], evaluation)

    def test_derived_false_keeps_plain_ok(self):
        # No explicit value + subagents=0 derives independent=False; that is
        # not a caller decline and keeps today's plain "ok" behaviour.
        run = self._build(independent_review=None, subagents=0)
        self.assertEqual(run["status"], "ok", run.get("status_detail"))
        self.assertFalse(run["independent_review"])
        self.assertFalse(run.get("independent_review_declined"))


if __name__ == "__main__":
    unittest.main()
