"""Release regressions for worker isolation and reviewer eligibility."""
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crewforeman_mcp import api, harness, reviewer_vendor, worker_env


class WorkerBoundaries(unittest.TestCase):
    def test_child_credentials_are_provider_specific(self):
        sample = {key: "fixture-" + key.lower() for key in
                  ("MUSE_API_KEY", "MIMO_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "DATABASE_URL")}
        with patch.dict(os.environ, sample, clear=True):
            self.assertNotIn("OPENAI_API_KEY", worker_env.child_env("codex"))
            for provider, key in (("muse", "MUSE_API_KEY"), ("mimo", "MIMO_API_KEY")):
                self.assertEqual(worker_env.child_env(provider), {key: sample[key]})
                self.assertNotIn(sample[key], api.redact_secrets(sample[key]))
            # dsh is keyless by default: no provider key is forwarded,
            # native saved auth is resolved explicitly by the harness.
            self.assertEqual(worker_env.child_env("dsh"), {})

    def test_dsh_worker_gets_only_selected_provider_key(self):
        values = {"DEEPSEEK_API_KEY": "fixture-default", "DATABASE_URL": "fixture-app",
                  "CUSTOM_API_KEY": "fixture-provider"}
        with patch.dict(os.environ, values, clear=True):
            env = harness._child_env({}, {}, SimpleNamespace(api_key_env="CUSTOM_API_KEY"))
        self.assertEqual(env["CUSTOM_API_KEY"], values["CUSTOM_API_KEY"])
        self.assertNotIn("DEEPSEEK_API_KEY", env)
        self.assertNotIn("DATABASE_URL", env)

    def test_merge_replaces_only_the_assigned_hardlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = root / "worker"
            workspace = root / "workspace"
            worker.mkdir()
            workspace.mkdir()
            (workspace / "original").write_text("original")
            try:
                os.link(workspace / "original", workspace / "assigned")
            except OSError as exc:
                self.skipTest(str(exc))
            (worker / "assigned").write_text("changed")
            copied, errors = harness._merge_worker_files(worker, ["assigned"], workspace)
            self.assertEqual(copied, ["assigned"])
            self.assertEqual(errors, [])
            self.assertEqual((workspace / "assigned").read_text(), "changed")
            self.assertEqual((workspace / "original").read_text(), "original")

    def test_retry_release_preserves_sibling_reservation(self):
        from crewforeman_mcp.budget import CostLedger

        with tempfile.TemporaryDirectory() as tmp:
            ledger = CostLedger(tmp)
            first = ledger.reserve("job", "builder-retry", 1)
            ledger.reserve("job", "builder-retry", 2)
            self.assertEqual(ledger.release("job", "builder-retry", first["id"]), 1)
            self.assertEqual(ledger.snapshot("job")["reserved"], 2)
            third = ledger.reserve("job", "builder-retry", 3)
            settle = ledger.settle("job", 2.5, "builder-retry",
                                   operation_id=third["id"], reservation_id=third["id"])
            self.assertEqual(settle["released"], 1)
            self.assertEqual(ledger.snapshot("job")["reserved"], 2)

    def test_builder_aggregate_does_not_bill_settled_retry_twice(self):
        from crewforeman_mcp.budget import CostLedger

        with tempfile.TemporaryDirectory() as tmp:
            ledger = CostLedger(tmp)
            run = {"id": "job"}
            budget = SimpleNamespace(max_cost_usd=None)
            initial = ledger.reserve("job", "builder", 2)
            retry = ledger.reserve("job", "builder-retry", 1)
            execution = {"status": "ok", "cost_known": True, "estimated_cost_usd": 1}
            settled = harness._settle_or_release_retry(
                run, ledger, "builder-retry", {"reservation": retry}, execution,
                budget, operation_id=retry["id"])
            aggregate = dict(execution, estimated_cost_usd=3,
                             previously_settled_cost_usd=settled["actual"])
            harness._cost_settle(run, ledger, "builder", aggregate, budget,
                                 operation_id=initial["id"])
            self.assertEqual(ledger.snapshot("job")["committed"], 3)

    def test_builder_actual_floor_limits_retry_admission(self):
        from crewforeman_mcp.budget import BudgetExceeded, CostLedger

        with tempfile.TemporaryDirectory() as tmp:
            ledger = CostLedger(tmp)
            ledger.reserve("job", "builder", 2, job_limit=10)
            with self.assertRaises(BudgetExceeded):
                ledger.reserve("job", "builder-retry", 1, job_limit=10,
                               builder_cost_floor=9.5)
            allowed = ledger.reserve("job", "builder-retry", 0.5, job_limit=10,
                                     builder_cost_floor=9.5)
            self.assertEqual(allowed["estimate"], 0.5)

    def test_daily_budget_retains_projected_builder_spend_for_other_jobs(self):
        from crewforeman_mcp.budget import BudgetExceeded, CostLedger

        with tempfile.TemporaryDirectory() as tmp:
            ledger = CostLedger(tmp)
            ledger.reserve("first", "builder", 4, daily_limit=10)
            ledger.reserve("first", "builder-retry", 1, daily_limit=10,
                           builder_cost_floor=7)
            self.assertEqual(ledger.snapshot("first")["reserved"], 8)
            with self.assertRaises(BudgetExceeded):
                ledger.reserve("second", "builder", 2.5, daily_limit=10)

    def test_retry_refuses_when_daily_builder_reservation_is_missing(self):
        from crewforeman_mcp.budget import CostLedger, CostUnknown

        with tempfile.TemporaryDirectory() as tmp:
            ledger = CostLedger(tmp)
            with self.assertRaises(CostUnknown):
                ledger.reserve("job", "builder-retry", 1, daily_limit=10,
                               builder_cost_floor=7)
            self.assertEqual(ledger.snapshot("job")["reserved"], 0)

    def test_daily_admission_deduplicates_saved_and_committed_cost(self):
        from crewforeman_mcp.budget import BudgetExceeded, CostLedger

        with tempfile.TemporaryDirectory() as tmp:
            ledger = CostLedger(tmp)
            ledger.record_committed("paid-run", 6)
            saved_costs = lambda now: {"paid-run": 6}
            allowed = ledger.reserve("new-run", "builder", 4, daily_limit=10,
                                     saved_costs=saved_costs)
            self.assertEqual(allowed["estimate"], 4)
            with self.assertRaises(BudgetExceeded):
                ledger.reserve("third-run", "builder", 0.1, daily_limit=10,
                               saved_costs=saved_costs)

    def test_daily_reconciliation_keeps_overnight_phases_on_their_own_date(self):
        from crewforeman_mcp.budget import daily_reconciled_cost

        rows = [
            {"run_id": "job", "date": "2099-04-01", "actual": 2, "cost_known": True},
            {"run_id": "job", "date": "2099-04-02", "actual": 3, "cost_known": True},
            {"run_id": "resume", "phase": "prior", "date": "2099-04-02",
             "actual": 2, "cost_known": True},
        ]
        self.assertEqual(daily_reconciled_cost(rows, {"job": 5}, "2099-04-01"),
                         (0, 2, False))
        self.assertEqual(daily_reconciled_cost(rows, {}, "2099-04-02"),
                         (0, 3, False))

    def test_committed_settlement_survives_snapshot_error(self):
        from crewforeman_mcp.budget import CostLedger

        with tempfile.TemporaryDirectory() as tmp:
            ledger = CostLedger(tmp)
            retry = ledger.reserve("job", "builder-retry", 1)
            execution = {"status": "ok", "cost_known": True, "estimated_cost_usd": 1}
            run = {"id": "job"}
            with patch.object(ledger, "snapshot", side_effect=OSError("snapshot failed")):
                settled = harness._cost_settle(
                    run, ledger, "builder-retry", execution,
                    SimpleNamespace(max_cost_usd=None), operation_id=retry["id"])
            self.assertEqual(settled["actual"], 1)
            self.assertEqual(ledger.snapshot("job")["committed"], 1)
            self.assertIn("snapshot failed", run["cost_ledger_error"])

    def test_private_copy_of_linked_worktree_has_independent_git_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original, linked, private = (root / n for n in ("original", "linked", "private"))
            subprocess.run(["git", "init", "--quiet", str(original)], check=True)
            subprocess.run(["git", "-C", str(original), "-c", "user.name=Example",
                            "-c", "user.email=dev@example.com", "commit", "--quiet",
                            "--allow-empty", "-m", "baseline"], check=True)
            subprocess.run(["git", "-C", str(original), "worktree", "add",
                            "--quiet", "--detach", str(linked)], check=True)
            (linked / "draft.txt").write_text("draft")
            harness._copy_workspace_isolated(str(linked), str(private))
            self.assertTrue((private / ".git").is_dir())
            self.assertEqual((private / "draft.txt").read_text(), "draft")
            git_dir = subprocess.check_output(
                ["git", "-C", str(private), "rev-parse", "--absolute-git-dir"],
                text=True).strip()
            self.assertEqual(Path(git_dir).resolve(), (private / ".git").resolve())

    def test_resync_creates_missing_files_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "source"
            source.write_text("new")
            dest = base / "checkout"
            dest.mkdir()
            self.assertTrue(harness._copy_missing_pristine(source, dest, "sub/report"))
            source.write_text("replacement")
            self.assertFalse(harness._copy_missing_pristine(source, dest, "sub/report"))
            self.assertEqual((dest / "sub/report").read_text(), "new")

    def test_alias_assignments_conflict(self):
        slices = [{"name": name, "write_set": [path]} for name, path in
                  (("first", "Report"), ("second", "report/details"))]
        self.assertFalse(harness.write_sets_disjoint(slices))

    def test_each_assigned_file_requires_content_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = {"provider": "mimo", "slices": [{"write_set": ["first", "second"]}]}
            for name in ("first", "second"):
                (root / name).write_text("original")
            baseline = harness._snapshot_worker_files(root)
            (root / "first").write_text("revised")
            os.utime(root / "second", (1, 1))
            findings = harness._verify_worker_writes(worker, {}, root, baseline)
            self.assertIn("assigned path has no new content: second", findings)

    def test_checkpoint_restores_full_worker_ownership(self):
        full = [{"provider": name, "slices": [{"write_set": [name]}]} for name in ("dsh", "mimo")]
        spec = {"workers": full[:1], "original_workers": full, "unfinished_slices": ["dsh"]}
        run = harness._synthetic_saved_run({"metadata": {"spec": spec}})
        self.assertEqual(run["workers"], full[:1])
        self.assertEqual(set(harness._crosscheck_mixed_vendors(run)), {"dsh", "mimo"})
        self.assertEqual(len(harness._crosscheck_assignment_cover(run)), 2)

    def test_prior_contributors_remain_in_reviewer_eligibility(self):
        run = {"builder_model": {"provider": "dsh"},
               "prior_builder_vendors": ["Xiaomi (MiMo)", "Meta (Muse Code)"]}
        vendors, unknown = reviewer_vendor.builder_vendor_set({}, run=run)
        self.assertFalse(unknown)
        self.assertEqual(set(vendors), {"DeepSeek", "Xiaomi (MiMo)", "Meta (Muse Code)"})

    def test_provider_without_model_cannot_fall_back_to_builder(self):
        candidate = reviewer_vendor.normalize_candidate({"provider": "anthropic", "dsh_bin": "dsh"})
        with self.assertRaisesRegex(harness.model_policy.BuilderModelError, "reviewer_model_required"):
            harness._review_model_spec({}, candidate)

    def test_provider_only_native_reviewer_uses_its_own_model(self):
        for provider in ("codex", "mimo", "muse"):
            candidate = {"provider": provider, "model": "", "vendor": provider,
                         "legacy_wrapper": True}
            target = harness._review_model_spec({"builder_provider": "deepseek"}, candidate)
            self.assertEqual(reviewer_vendor.vendor_identity(target.vendor),
                             reviewer_vendor.vendor_identity(provider))

    def test_evidence_does_not_replace_assigned_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "report.txt").write_text("baseline")
            worker = {"provider": "mimo", "slices": [{"write_set": ["report.txt"]}]}
            baseline = harness._snapshot_worker_files(root)
            evidence, = harness._worker_evidence_rels(worker)
            (root / evidence).write_text("{}")
            problems = harness._verify_worker_writes(worker, {}, root, baseline)
            self.assertTrue(any("nothing new" in message for message in problems))
            (root / "report.txt").write_text("updated")
            self.assertEqual(harness._verify_worker_writes(worker, {}, root, baseline), [])
