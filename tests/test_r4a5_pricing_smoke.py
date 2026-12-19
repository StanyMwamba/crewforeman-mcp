"""Round 4a-5 W2-7: MiMo phase pricing, opt-in smoke proof, Muse usage.

W2 keeps W1's 7 tests (fail-old regressions + honest control) and adds:
  * ledger-reservation assertion on the standalone MiMo builder (B4: Codex
    says "assert the reservation", not just the estimate argument);
  * test_usage_requires_muse_process_record (B3: every metered vendor needs
    per-process backing);
  * TestMuseTimeoutRecovery (B1: probe of the single-builder timeout
    early-return behind the Ember null-token record).

Public surface only: ``run_harness``, the smoke ``prove_*`` functions, and
the real fake CLIs (``tests/fakes.py``, ``tests/mimo_fakes.py``,
``tests/muse_fakes.py``), plus a source probe for the timeout call site.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from crewforeman_mcp import harness as H
from crewforeman_mcp import muse_worker as MU
from crewforeman_mcp.config import load_config

try:  # package import under ``python -m unittest tests....``
    from tests.fakes import base_env as dsh_base_env
    from tests.fakes import write_fake_dsh
    from tests.mimo_fakes import write_fake_mimo
    from tests.mimo_fakes import base_env as mimo_base_env
    from tests.muse_fakes import write_fake_muse
except ImportError:  # top-level discovery
    from fakes import base_env as dsh_base_env
    from fakes import write_fake_dsh
    from mimo_fakes import write_fake_mimo
    from mimo_fakes import base_env as mimo_base_env
    from muse_fakes import write_fake_muse


def _load_smoke():
    here = Path(__file__).resolve()
    for cand in (here.parent.parent / "scripts", here.parent / "scripts"):
        if (cand / "live_parallel_smoke.py").exists():
            sys.path.insert(0, str(cand))
            try:
                import live_parallel_smoke as S
            finally:
                sys.path.pop(0)
            return S
    raise AssertionError("live_parallel_smoke.py not found")


class _FakeRoot(unittest.TestCase):
    """Tmp root + all three fake binaries + env (mirrors the R4A4 root)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.fake_dsh = write_fake_dsh(self.root / "fake-dsh")
        self.fake_mimo = self.root / "fake-mimo"
        self.fake_mimo = write_fake_mimo(self.fake_mimo, mode="ok")
        self.fake_muse = write_fake_muse(self.root / "fake-muse",
                                         mode="success")
        self.env = dsh_base_env(self.root, fake_dsh=self.fake_dsh,
                                sessions=self.root / "sessions")
        self.env.update(mimo_base_env(
            self.root, fake_mimo=self.fake_mimo))
        self.env.update({
            "MUSE_BIN": str(self.fake_muse),
            "FAKE_MUSE_ARGV": str(self.root / "muse-argv.jsonl"),
            "FAKE_MUSE_SESSIONS": str(self.root / "muse-sessions"),
            "FAKE_DSH_ARGV": str(self.root / "dsh-argv.jsonl"),
            "FAKE_MIMO_ARGV": str(self.root / "mimo-argv.jsonl"),
            "DSH_LIVE_SCALING": "0",
            "CREWFOREMAN_PRICE_CATALOG_ENABLED": "0",
            "DSH_AUTO_SKILLS": "off",
            "DSH_RETRY_BACKOFF_BASE_SECONDS": "0",
            "DSH_RETRY_BACKOFF_CAP_SECONDS": "0",
        })

    def _cfg(self, **extra):
        env = dict(self.env)
        env.update(extra)
        return load_config(config_path=self.root / "config.json", env=env)


class MimoPhasePricingTests(_FakeRoot):
    """R4A3 MiMo phase pricing: every paid phase uses the worker's target."""

    def test_standalone_mimo_builder_admits_with_mimo_pricing(self):
        # Public standalone MiMo job: the builder reservation must carry
        # the MiMo model + price table, never cfg.dsh_model.  Old code
        # passes estimate=None for a single worker.
        (self.workspace / "PLAN.json").write_text(json.dumps(
            {"slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]}]}), encoding="utf-8")
        admissions = []
        orig_admit = H._cost_admit

        def spy_admit(run, cfg, ledger, phase, agents, seconds,
                      job_budget, *a, **k):
            est = k.get("estimate")
            if est is None and len(a) >= 3:
                est = a[2]
            try:
                admissions.append(
                    (str(phase),
                     dict(est) if isinstance(est, dict) else est))
            except Exception:
                admissions.append((str(phase), None))
            return orig_admit(run, cfg, ledger, phase, agents, seconds,
                              job_budget, *a, **k)

        cfg = self._cfg()
        returned = None
        with mock.patch.dict(os.environ, self.env, clear=False):
            with mock.patch.object(H, "_cost_admit", spy_admit):
                try:
                    returned = H.run_harness(
                        {"prompt": "Price probe.",
                         "workspace": str(self.workspace),
                         "workers": [{"provider": "mimo", "agents": 1}],
                         "subagents": 0,
                         "quality": False,
                         "independent_review": False},
                        cfg)
                except (RuntimeError, SystemExit):
                    pass
        builders = [e for p, e in admissions if p == "builder"]
        self.assertTrue(builders,
                        "no builder admission recorded: %r" % (admissions,))
        for est in builders:
            self.assertIsInstance(
                est, dict,
                "standalone MiMo builder admitted without a vendor-priced "
                "estimate (falls back to cfg.dsh_model)")
            self.assertIn("mimo", str(est.get("model") or "").lower(),
                          "builder estimate uses %r, not the MiMo target"
                          % (est.get("model"),))
            self.assertTrue(est.get("cost_known"),
                            "MiMo builder estimate must be priced")
        # W2 (B4): the booked reservation itself must reference the MiMo
        # target -- the estimate argument alone is not the reservation.
        run = None
        if isinstance(returned, tuple) and len(returned) > 1:
            run = returned[1]
        elif isinstance(returned, dict):
            run = returned
        self.assertIsInstance(run, dict,
                              "no run record returned; cannot check the "
                              "builder reservation")
        self.assertEqual(run.get("builder_transport"), "mimo")
        ledger_blob = json.dumps(
            {"cost_ledger": run.get("cost_ledger"),
             "cost_ledger_events": run.get("cost_ledger_events")},
            default=str).lower()
        self.assertIn("mimo", ledger_blob,
                      "builder ledger reservation does not reference the "
                      "MiMo target (falls back to cfg.dsh_model?): "
                      + ledger_blob[:400])
        self.assertIn("builder", ledger_blob,
                      "no builder-phase entry in the ledger reservation: "
                      + ledger_blob[:400])

    def test_config_routed_mimo_builder_admits_with_mimo_pricing(self):
        # R3 breaker B5: the same standalone MiMo job routed WITHOUT a
        # workers list (builder_provider=mimo, config-only routing) must
        # also admit with the MiMo target's pricing.  Old code passes
        # estimate=None (workers==[]) and _cost_admit falls back to
        # cfg.dsh_model (~450x mis-estimate, the 3.15.1 C.1 bug class).
        (self.workspace / "PLAN.json").write_text(json.dumps(
            {"slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]}]}), encoding="utf-8")
        cfg = self._cfg(DSH_BUILDER_PROVIDER="mimo",
                        DSH_BUILDER_MODEL="mimo-v2.6-flash")
        returned = None
        with mock.patch.dict(os.environ, self.env, clear=False):
            try:
                returned = H.run_harness(
                    {"prompt": "Price probe.",
                     "workspace": str(self.workspace),
                     "builder_provider": "mimo",
                     "builder_model": "mimo-v2.6-flash",
                     "subagents": 0,
                     "quality": False,
                     "independent_review": False},
                    cfg)
            except (RuntimeError, SystemExit):
                pass
        run = None
        if isinstance(returned, tuple) and len(returned) > 1:
            run = returned[1]
        elif isinstance(returned, dict):
            run = returned
        self.assertIsInstance(run, dict,
                              "no run record returned; cannot check the "
                              "builder reservation")
        ledger_blob = json.dumps(
            {"cost_ledger": run.get("cost_ledger"),
             "cost_ledger_events": run.get("cost_ledger_events")},
            default=str).lower()
        self.assertIn("mimo", ledger_blob,
                      "config-routed MiMo builder reservation does not "
                      "reference the MiMo target (dsh fallback?): "
                      + ledger_blob[:400])
        self.assertIn("builder", ledger_blob,
                      "no builder-phase entry in the ledger reservation: "
                      + ledger_blob[:400])

    def test_followon_phases_price_with_mimo_table(self):
        # Rescue / gate-revision estimates for a MiMo worker must also be
        # MiMo-priced.  Old code has no such helper (AttributeError).
        cfg = self._cfg()
        workers = [{"provider": "mimo", "agents": 1}]
        for phase in ("builder", "rescue", "gate-revision"):
            est = H._worker_phase_estimate(cfg, workers, 1, 600, phase)
            self.assertTrue(est.get("cost_known"), phase)
            self.assertIn("mimo", str(est.get("model") or "").lower(),
                          phase)
            self.assertEqual(est.get("phase"), phase)


class AllPhasePricingTests(_FakeRoot):
    """R6: EVERY paid phase admits with the executing worker's pricing.

    Codex R4A4 line 13: "Pass the actual worker target and its pricing to
    every paid phase."  Round 4a-5 priced builder/rescue/gate-revision but
    left builder-retry, builder-nudge, builder-backup, live-wave,
    crosscheck, reviewer and review-loop revision on the ``cfg.dsh_model``
    fallback.  Old code fails the anchor test (7 bare sites) and the
    behavioral test (revision/reviewer estimates None).
    """

    PHASES = ("builder-retry", "builder-nudge", "builder-backup",
              "live-wave", "crosscheck", "reviewer", "revision")

    def test_every_cost_admit_passes_estimate(self):
        # Static pin over the real source: no _cost_admit call may rely
        # on the dsh fallback.  Old code: 7 bare sites.
        import ast
        src = Path(H.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        calls = [node for node in ast.walk(tree)
                 if isinstance(node, ast.Call)
                 and getattr(node.func, "id", "") == "_cost_admit"]
        self.assertGreaterEqual(
            len(calls), 11,
            "expected at least the 11 known _cost_admit sites, found %d"
            % len(calls))
        bare = sorted(
            node.lineno for node in calls
            if not any(kw.arg in ("estimate", "model", "prices")
                       for kw in node.keywords))
        self.assertEqual(
            bare, [],
            "these _cost_admit sites fall back to cfg.dsh_model: %r"
            % (bare,))

    def test_new_phases_price_with_mimo_table(self):
        # The helper chain prices every new phase name with the MiMo
        # target a standalone MiMo job resolves (guards the wiring the
        # call sites share).
        from crewforeman_mcp import model_policy
        cfg = self._cfg()
        target = model_policy.resolve_target(cfg, "mimo",
                                             "mimo-v2.6-flash",
                                             source="test")
        single = H._single_worker_for_target(target, 1)
        self.assertIsNotNone(single)
        for phase in self.PHASES:
            est = H._worker_phase_estimate(cfg, [single], 1, 600, phase)
            self.assertTrue(est.get("cost_known"), phase)
            self.assertIn("mimo", str(est.get("model") or "").lower(),
                          phase)
            self.assertEqual(est.get("phase"), phase)

    def test_public_mimo_job_prices_revision_with_mimo(self):
        # Behavioral through public run_harness: a true standalone MiMo
        # job (builder_provider=mimo, NOT a length-1 workers list --
        # single-vendor workers lists take the standalone path and run
        # the builder_target) with quality review and a blocking defect
        # reaches the review-loop revision; the revision admission (and
        # reservation) must be MiMo-priced.  Old code passes
        # estimate=None there and the ledger reservation falls back to
        # cfg.dsh_model.
        (self.workspace / "PLAN.json").write_text(json.dumps(
            {"slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]}]}), encoding="utf-8")
        admissions = []
        orig_admit = H._cost_admit

        def spy_admit(run, cfg, ledger, phase, agents, seconds,
                      job_budget, *a, **k):
            est = k.get("estimate")
            if est is None and len(a) >= 3:
                est = a[2]
            try:
                admissions.append(
                    (str(phase),
                     dict(est) if isinstance(est, dict) else est))
            except Exception:
                admissions.append((str(phase), None))
            return orig_admit(run, cfg, ledger, phase, agents, seconds,
                              job_budget, *a, **k)

        extras = {"FAKE_DSH_REVIEW_SCORES": "7.0,8.7",
                  "FAKE_DSH_REVIEW_BLOCKING": "1,0"}
        cfg = self._cfg(**extras)
        runenv = dict(self.env)
        runenv.update(extras)
        returned = None
        with mock.patch.dict(os.environ, runenv, clear=False):
            with mock.patch.object(H, "_cost_admit", spy_admit):
                try:
                    returned = H.run_harness(
                        {"prompt": "Build a status page with a purple header",
                         "workspace": str(self.workspace),
                         "builder_provider": "mimo",
                         "builder_model": "mimo-v2.6-flash",
                         "reviewer_model": "deepseek-flash",
                         "subagents": 2,
                         "quality": True,
                         "quality_rounds": 2,
                         "independent_review": True,
                         "live_scaling": False},
                        cfg)
                except (RuntimeError, SystemExit):
                    pass
        revisions = [e for p, e in admissions if p == "revision"]
        self.assertTrue(
            revisions,
            "no revision admission recorded (review never ran?): %r"
            % ([p for p, _e in admissions],))
        for est in revisions:
            self.assertIsInstance(
                est, dict,
                "review-loop revision admitted without a vendor-priced "
                "estimate (falls back to cfg.dsh_model)")
            self.assertIn("mimo", str(est.get("model") or "").lower(),
                          "revision estimate uses %r, not the MiMo target"
                          % (est.get("model"),))
            self.assertTrue(est.get("cost_known"),
                            "MiMo revision estimate must be priced")
        reviewers = [e for p, e in admissions if p == "reviewer"]
        self.assertTrue(
            reviewers,
            "no reviewer admission recorded: %r"
            % ([p for p, _e in admissions],))
        for est in reviewers:
            self.assertIsInstance(
                est, dict,
                "reviewer admitted without a vendor-priced estimate "
                "(falls back to cfg.dsh_model)")
            # The named dsh reviewer resolves a selected_spec, so its
            # estimate must name the reviewer model (a legacy model-less
            # reviewer keeps the None fallback by design).
            self.assertIn("deepseek", str(est.get("model") or "").lower(),
                          "reviewer estimate uses %r, not the resolved "
                          "reviewer target" % (est.get("model"),))
        run = None
        if isinstance(returned, tuple) and len(returned) > 1:
            run = returned[1]
        elif isinstance(returned, dict):
            run = returned
        if isinstance(run, dict):
            rev_events = [
                item for item in (run.get("cost_ledger_events") or [])
                if item.get("phase") == "revision"]
            self.assertTrue(
                rev_events,
                "no revision-phase reservation in the ledger: %r"
                % (run.get("cost_ledger_events"),))
            blob = json.dumps(rev_events, default=str).lower()
            self.assertIn(
                "mimo", blob,
                "revision ledger reservation does not reference the MiMo "
                "target: " + blob[:400])


def _mk_run(*, worker_usage=True, complete=True, total=0.003):
    diffs = [
        {"worker": "w0", "vendor": "mimo",
         "approved": ["out/part1.txt"],
         "merged": ["out/part1.txt"], "merge_failed": []},
        {"worker": "w1", "vendor": "dsh",
         "approved": ["out/part2.txt"],
         "merged": ["out/part2.txt"], "merge_failed": []},
    ]
    if complete:
        for d in diffs:
            d["complete"] = list(d["approved"])
    run = {
        "slices": [{"name": "part1", "goal": "g",
                    "write_set": ["out/part1.txt"]},
                   {"name": "part2", "goal": "g",
                    "write_set": ["out/part2.txt"]}],
        # R12 JF3: real mixed records persist workers-with-slices
        # (harness.py dispatch), which is the only cover source the
        # proof reads (never top-level "slices").
        "workers": [
            {"provider": "mimo", "agents": 1, "vendor": "mimo",
             "slices": [{"name": "part1", "goal": "g",
                        "write_set": ["out/part1.txt"]}]},
            {"provider": "deepseek", "agents": 1, "vendor": "dsh",
             "slices": [{"name": "part2", "goal": "g",
                        "write_set": ["out/part2.txt"]}]}],
        "worker_diffs": diffs,
        "usage_by_vendor": {
            "mimo": {"tokens_in": 10, "tokens_out": 5,
                     "cost_usd": 0.001},
            "dsh": {"tokens_in": 12, "tokens_out": 6,
                    "cost_usd": 0.002}},
        "estimated_cost_usd": total,
    }
    if worker_usage:
        run["worker_usage"] = [
            {"worker": "w0", "vendor": "mimo", "tokens_in": 10,
             "tokens_out": 5, "cost_usd": 0.001, "cost_known": True},
            {"worker": "w1", "vendor": "dsh", "tokens_in": 12,
             "tokens_out": 6, "cost_usd": 0.002, "cost_known": True},
        ]
    return run


def _mk_workspace(path, S):
    out = Path(path) / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "part1.txt").write_text(
        "%s part one\n" % getattr(S, "PART1_MARKER", "MIMO-SLICE"))
    (out / "part2.txt").write_text(
        "%s part two\n" % getattr(S, "PART2_MARKER", "DSH-SLICE"))


class SmokeProofTests(unittest.TestCase):
    """R4A3 opt-in smoke proof: require process + diff evidence."""

    def test_usage_requires_per_process_records(self):
        S = _load_smoke()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # No worker_usage and no on-disk logs: old code passes on the
        # summaries alone; the proof must fail without process evidence.
        ok, evidence = S.prove_usage(
            Path(tmp.name), _mk_run(worker_usage=False))
        self.assertFalse(ok, evidence)

    def test_usage_rejects_total_disagreement(self):
        S = _load_smoke()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Reported total disagrees with the vendor sum: old code logs a
        # note and passes; the proof must fail.
        ok, evidence = S.prove_usage(
            Path(tmp.name), _mk_run(total=5.0))
        self.assertFalse(ok, evidence)

    def test_usage_requires_muse_process_record(self):
        # W2 (B3): a reported muse slice with no per-process muse record
        # must fail; with a matching record it passes.  Pre-W2 code only
        # checks mimo/deepseek, so fabricated muse usage passes.
        S = _load_smoke()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        run = _mk_run()
        run["usage_by_vendor"]["muse"] = {"tokens_in": 7, "tokens_out": 3,
                                         "cost_usd": 0.0005}
        run["estimated_cost_usd"] = round(0.003 + 0.0005, 6)
        ok, evidence = S.prove_usage(Path(tmp.name), run)
        self.assertFalse(ok, evidence)
        run["worker_usage"].append(
            {"worker": "w2", "vendor": "muse", "tokens_in": 7,
             "tokens_out": 3, "cost_usd": 0.0005, "cost_known": True})
        ok, evidence = S.prove_usage(Path(tmp.name), run)
        self.assertTrue(ok, evidence)

    def test_disjoint_requires_complete_private_diff(self):
        S = _load_smoke()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = Path(tmp.name)
        _mk_workspace(ws, S)
        # Approved-only diffs (post-filter): the full pre-filter private
        # listing is required, so this must fail.
        ok, evidence = S.prove_disjoint(ws, _mk_run(complete=False))
        self.assertFalse(ok, evidence)

    def test_honest_run_with_full_evidence_passes(self):
        # Control: a fully-evidenced honest run passes both proofs (pre-
        # and post-patch), so the patch cannot pass by failing everything.
        S = _load_smoke()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = Path(tmp.name)
        _mk_workspace(ws, S)
        run = _mk_run()
        ok, evidence = S.prove_usage(ws, run)
        self.assertTrue(ok, evidence)
        ok, evidence = S.prove_disjoint(ws, run)
        self.assertTrue(ok, evidence)

    def test_disjoint_refuses_nondict_diffs(self):
        # Wave-2 B2 (R5): [None, "junk"] is truthy (dodges the
        # no-diffs FAIL) yet proves nothing; malformed evidence
        # must fail.
        S = _load_smoke()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = Path(tmp.name)
        _mk_workspace(ws, S)
        run = _mk_run()
        run["worker_diffs"] = [None, "junk"]
        ok, evidence = S.prove_disjoint(ws, run)
        self.assertFalse(ok, evidence)

    def test_disjoint_refuses_approvals_with_empty_write_set_cover(self):
        # JF3 (R12): a run record without workers/slices carries no
        # write-set cover, so approvals cannot be attributed to any
        # slice and must fail the write-set check.  Pre-fix code gated
        # on `if outside and allowed:`, so the empty cover passed here
        # (only the union gate backstopped that shape).
        S = _load_smoke()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = Path(tmp.name)
        _mk_workspace(ws, S)
        run = {"worker_diffs": [{
            "worker": "w0", "vendor": "mimo",
            "approved": ["out/part1.txt"],
            "complete": ["out/part1.txt"],
            "merged": ["out/part1.txt"], "merge_failed": []}]}
        ok, evidence = S.prove_disjoint(ws, run)
        self.assertFalse(ok, evidence)
        blob = "\n".join(evidence)
        self.assertIn("outside its write set", blob, evidence)


class MuseUsageRecordTests(_FakeRoot):
    """Muse run.usage must land in the run record (per-process)."""

    def test_public_mixed_run_records_per_process_muse_usage(self):
        # Public mimo+muse job through run_harness with the fake CLIs.
        # Old code records no per-process usage; the run must carry one
        # record per actual worker process, muse included.
        (self.workspace / "PLAN.json").write_text(json.dumps(
            {"slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]},
                        {"name": "part-b", "goal": "gb",
                         "write_set": ["b.md"]}]}), encoding="utf-8")
        seen = []
        orig_save = getattr(H, "_save_terminal", None)

        def spy_save(run, *a, **k):
            seen.append(run)
            return orig_save(run, *a, **k)

        cfg = self._cfg()
        returned = None
        with mock.patch.dict(os.environ, self.env, clear=False):
            with mock.patch.object(H, "_save_terminal", spy_save):
                try:
                    _text, returned, _path = H.run_harness(
                        {"prompt": "Build the two parts.",
                         "workspace": str(self.workspace),
                         "workers": [{"provider": "mimo", "agents": 1},
                                     {"provider": "muse", "agents": 1}],
                         "subagents": 0,
                         "quality": False,
                         "independent_review": False},
                        cfg)
                except (RuntimeError, SystemExit):
                    pass
        run = returned if isinstance(returned, dict) else (
            seen[-1] if seen else None)
        self.assertIsInstance(run, dict,
                              "no run record captured (return or save)")
        self.assertIn("worker_usage", run,
                      "run record has no per-process usage")
        by_vendor = {}
        for entry in run["worker_usage"]:
            self.assertIsInstance(entry, dict)
            vendor = str(entry.get("vendor") or "").lower()
            if vendor == "dsh":
                vendor = "deepseek"
            by_vendor[vendor] = entry
        self.assertTrue({"mimo", "muse"} <= set(by_vendor),
                        "per-process usage must cover both vendors: %r"
                        % (sorted(by_vendor),))
        for vendor, entry in sorted(by_vendor.items()):
            self.assertIn("tokens_in", entry, vendor)
            self.assertIn("tokens_out", entry, vendor)
        for diff in run.get("worker_diffs") or []:
            self.assertIn("complete", diff,
                          "worker diffs must carry the complete private "
                          "listing, not just the filtered approved paths")


class TestMuseTimeoutRecovery(unittest.TestCase):
    """W2 (B1): probe the timeout early-return behind the Ember null.

    A Muse run (single-builder muse, deadline
    timeout) recorded null tokens + null cost because the finalize call on
    the timeout path passes ``usage_models=None``, discarding every
    streamed run.usage bucket.  Static probe: the dropping kwarg must be
    gone (F1 passes the live mapping instead).
    """

    def test_timeout_keeps_streamed_usage(self):
        src = Path(H.__file__).resolve().parent / "muse_worker.py"
        text = src.read_text(encoding="utf-8")
        self.assertNotIn(
            "usage_models=None", text,
            "timeout finalize still drops streamed run.usage "
            "(usage_models=None): a deadline-killed muse job records "
            "null tokens + null cost")

    def test_timeout_execute_returns_streamed_usage(self):
        # Behavioral proof behind the static probe: a fake muse that
        # streams one real-shaped run.usage envelope and then hangs past
        # the adapter timeout must still return the streamed tokens and
        # priced cost (the original run recorded nulls).
        # Old code paths that drop the buckets record null tokens/cost.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        ws = root / "workspace"
        ws.mkdir()
        fake = root / "fake-muse-hang.py"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, time\n"
            "def emit(pt, payload, seq):\n"
            "    print(json.dumps({"
            "\"schema_version\": 1, \"id\": \"e%d\" % seq, "
            "\"stream\": {\"kind\": \"run\", \"id\": \"ses-hang-1\"}, "
            "\"sequence\": seq, \"recorded_at\": 1, "
            "\"record_type\": \"event\", \"payload_type\": pt, "
            "\"payload\": payload}), flush=True)\n"
            "emit(\"run.model.configured\", "
            "{\"provider_id\": \"meta\", "
            "\"model_id\": \"muse-ember-1.0\"}, 1)\n"
            "emit(\"run.usage\", {\"models\": [{"
            "\"model\": \"muse-ember-1.0\", \"input_tokens\": 1000, "
            "\"cached_tokens\": 100, \"output_tokens\": 50, "
            "\"reasoning_tokens\": 10, \"calls\": 3}]}, 2)\n"
            "time.sleep(120)\n",
            encoding="utf-8")
        try:
            os.chmod(str(fake), 0o755)
        except OSError:
            pass
        muse_bin = str(fake)
        if os.name == "nt":
            try:
                from . import build_fake_mimo
            except ImportError:
                import build_fake_mimo
            muse_bin = str(build_fake_mimo.build_launcher(fake))
        result = MU.execute(
            {"price_catalog_enabled": False}, str(ws), "hang after usage", model="muse-ember-1.0",
            role="builder", timeout=3, muse_bin=muse_bin)
        self.assertTrue(result.get("timed_out"),
                        "fake muse should have been killed at timeout")
        self.assertEqual(result.get("tokens_in"), 1000)
        self.assertEqual(result.get("tokens_out"), 50)
        self.assertEqual(result.get("cache_read_tokens"), 100)
        self.assertTrue(result.get("cost_known"),
                        "streamed priced usage must stay priced: %r"
                        % (result,))
        # (1000*1.0 + 100*0.1 + 50*4.0) / 1e6 fallback Ember prices.
        self.assertAlmostEqual(result.get("estimated_cost_usd") or 0.0,
                               0.00121, places=6)

    def test_cancel_drains_queued_usage(self):
        # R4A5 lead (F1): lines already received when a cancel break
        # fires must still be processed before finalize.  The fake
        # bursts 50 filler events plus one trailing real-shaped
        # run.usage envelope, then hangs; a slow live consumer plus a
        # time-based cancel stops the live loop after ~2 lines.  Old
        # code drops the other ~49 (null tokens/cost); the bounded
        # drain recovers them all (events == 51, priced usage kept).
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        ws = root / "workspace"
        ws.mkdir()
        fake = root / "fake-muse-burst.py"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, time\n"
            "def emit(pt, payload, seq):\n"
            "    print(json.dumps({"
            "\"schema_version\": 1, \"id\": \"b%d\" % seq, "
            "\"stream\": {\"kind\": \"run\", \"id\": \"ses-burst-1\"}, "
            "\"sequence\": seq, \"recorded_at\": 1, "
            "\"record_type\": \"event\", \"payload_type\": pt, "
            "\"payload\": payload}), flush=True)\n"
            "for n in range(1, 51):\n"
            "    emit(\"task.lifecycle.started\", "
            "{\"task_id\": \"t%d\" % n, "
            "\"event\": {\"kind\": \"started\", \"task_id\": \"t%d\" % n}},"
            " n)\n"
            "emit(\"run.usage\", {\"models\": [{"
            "\"model\": \"muse-ember-1.0\", \"input_tokens\": 1000, "
            "\"cached_tokens\": 100, \"output_tokens\": 50, "
            "\"reasoning_tokens\": 10, \"calls\": 3}]}, 51)\n"
            "time.sleep(120)\n",
            encoding="utf-8")
        try:
            os.chmod(str(fake), 0o755)
        except OSError:
            pass
        muse_bin = str(fake)
        if os.name == "nt":
            try:
                from . import build_fake_mimo
            except ImportError:
                import build_fake_mimo
            muse_bin = str(build_fake_mimo.build_launcher(fake))
        calls = []
        t0 = time.time()

        def _slow_live(raw, parsed):
            calls.append(1)
            if len(calls) <= 3:
                time.sleep(0.3)
            return None

        result = MU.execute(
            None, str(ws), "burst then hang", model="muse-ember-1.0",
            role="builder", timeout=60, muse_bin=muse_bin,
            live_usage_cb=_slow_live,
            cancel_check=lambda: (time.time() - t0) >= 0.6)
        self.assertEqual(result.get("stop_reason"), "cancelled",
                         "slow consumer + timed cancel must stop early: %r"
                         % (result,))
        self.assertEqual(result.get("events"), 51,
                         "every received line must be processed, "
                         "not just the live-loop prefix: %r" % (result,))
        self.assertEqual(result.get("tokens_in"), 1000)
        self.assertEqual(result.get("tokens_out"), 50)
        self.assertTrue(result.get("cost_known"),
                        "drained priced usage must stay priced: %r"
                        % (result,))


class MuseRunRecordUsageTests(_FakeRoot):
    """run.usage from Muse events must reach the run record (Ember item).

    A Muse run (single-builder muse, 2 h, deadline
    timeout, 1271 events) recorded null tokens + null cost.  Forensics:
    ``muse exec`` emits run.usage exactly once, just before the terminal
    event (real fixture line 39/41), so a pre-terminal kill has no usage
    to report -- but every usage event actually received must land in
    the record, on the normal path and on early exits alike.
    """

    def test_public_standard_muse_run_records_usage(self):
        # Guard: normal single-builder muse job through the public tool.
        # The success fake replays the real usage shape (64576/0/290/201)
        # for the requested model; the record must carry priced tokens,
        # the usage dict and no unknown-reason.
        cfg = self._cfg(DSH_BUILDER_PROVIDER="muse",
                        DSH_BUILDER_MODEL="muse-ember-1.0")
        args = {"prompt": "Write hello.txt with hello.",
                "workspace": str(self.workspace),
                "subagents": 0,
                "quality": False,
                "independent_review": False,
                "builder_provider": "muse",
                "builder_model": "muse-ember-1.0"}
        with mock.patch.dict(os.environ, self.env, clear=False):
            _text, run, _path = H.run_harness(dict(args), cfg)
        self.assertEqual(run.get("tokens_in"), 64576)
        self.assertEqual(run.get("tokens_out"), 290)
        self.assertEqual(run.get("cache_read_tokens"), 0)
        self.assertTrue(run.get("cost_known"), run)
        # (64576*1.0 + 0*0.1 + 290*4.0) / 1e6 fallback Ember prices.
        self.assertAlmostEqual(run.get("estimated_cost_usd") or 0.0,
                               0.065736, places=6)
        probe_charge = run["builder_probe_usage"]["muse"]["cost_usd"]
        self.assertGreater(probe_charge, 0)
        concurrency_charge = run["muse_concurrency_probe"]["estimated_cost_usd"]
        self.assertGreater(concurrency_charge, 0)
        expected_spend = run["estimated_cost_usd"] + probe_charge + concurrency_charge
        self.assertAlmostEqual(run["job_cost_usd"], expected_spend, places=6)
        self.assertAlmostEqual(run["cost_ledger"]["committed"],
                               expected_spend, places=6)
        usage = run.get("usage") or {}
        self.assertEqual(usage.get("input_tokens"), 64576)
        self.assertEqual(usage.get("output_tokens"), 290)
        self.assertIsNone(run.get("usage_unknown_reason"), run)
        self.assertIn("muse-ember-1.0", run.get("models") or {})

    def test_capped_muse_builder_uses_cached_limits_without_paid_probes(self):
        cfg = self._cfg(DSH_BUILDER_PROVIDER="muse",
                        DSH_BUILDER_MODEL="muse-ember-1.0")
        args = {"prompt": "Write hello.txt with hello.",
                "workspace": str(self.workspace),
                "subagents": 0,
                "quality": False,
                "independent_review": False,
                "builder_provider": "muse",
                "builder_model": "muse-ember-1.0",
                "job_max_cost_usd": 5.0}
        with mock.patch.dict(os.environ, self.env, clear=False):
            with mock.patch("crewforeman_mcp.muse_worker.probe_muse_limit") as probe:
                with mock.patch.object(H, "_quota_probe_targets") as quota:
                    _text, run, _path = H.run_harness(args, cfg)
        probe.assert_not_called()
        quota.assert_not_called()
        self.assertEqual(run["status"], "ok_unreviewed")  # explicit independent_review=False (B)
        self.assertAlmostEqual(run["job_cost_usd"], 0.065736)

    def test_cancelled_run_keeps_streamed_usage(self):
        # Discriminating: the cancelled exit folds builder-phase totals
        # BEFORE _apply_execution runs.  The fake streams one real-shaped
        # run.usage envelope and then hangs; cancel fires mid-run.  Old
        # code saves the record with null tokens/cost (no fold, no
        # apply); new code keeps the streamed priced usage.
        script = self.root / "fake-muse-hang2.py"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, time\n"
            "argv = sys.argv[1:]\n"
            "joined = ' '.join(argv)\n"
            "if argv[:1] == ['sessions']:\n"
            "    print(json.dumps({'sessions': []})); sys.exit(0)\n"
            "if '--version' in argv:\n"
            "    print('muse 1.4.24'); sys.exit(0)\n"
            "task = joined\n"
            "if '--prompt-file' in argv:\n"
            "    try:\n"
            "        with open(argv[argv.index('--prompt-file') + 1]) as fh:\n"
            "            task = fh.read()\n"
            "    except OSError:\n"
            "        pass\n"
            "def emit(pt, payload, seq, sid='ses-hang2'):\n"
            "    print(json.dumps({"
            "\"schema_version\": 1, \"id\": \"h%d\" % seq, "
            "\"stream\": {\"kind\": \"run\", \"id\": sid}, "
            "\"sequence\": seq, \"recorded_at\": 1, "
            "\"record_type\": \"event\", \"payload_type\": pt, "
            "\"payload\": payload}), flush=True)\n"
            "emit('run.model.configured', "
            "{'provider_id': 'meta', "
            "'model_id': 'muse-ember-1.0'}, 1)\n"
            "usage = {'models': [{"
            "'model': 'muse-ember-1.0', 'input_tokens': 1000, "
            "'cached_tokens': 100, 'output_tokens': 50, "
            "'reasoning_tokens': 10, 'calls': 3}]}\n"
            "if 'Reply with exactly READY' in task:\n"
            "    emit('run.usage', usage, 2)\n"
            "    emit('run.terminal.completed', "
            "{'terminal': 'completed', 'text': 'READY', "
            "'reason': None}, 3)\n"
            "    sys.exit(0)\n"
            "emit('run.usage', usage, 2)\n"
            "time.sleep(120)\n",
            encoding="utf-8")
        try:
            os.chmod(str(script), 0o755)
        except OSError:
            pass
        muse_bin = str(script)
        if os.name == "nt":
            try:
                from tests import build_fake_mimo
            except ImportError:
                import build_fake_mimo
            muse_bin = str(build_fake_mimo.build_launcher(script))
        env = dict(self.env)
        env["MUSE_BIN"] = muse_bin
        cfg = self._cfg(DSH_BUILDER_PROVIDER="muse",
                        DSH_BUILDER_MODEL="muse-ember-1.0",
                        MUSE_BIN=muse_bin)
        args = {"prompt": "Write hello.txt with hello.",
                "workspace": str(self.workspace),
                "subagents": 0,
                "quality": False,
                "independent_review": False,
                "builder_provider": "muse",
                "builder_model": "muse-ember-1.0",
                "max_seconds": 60}
        t0 = time.time()
        with mock.patch.dict(os.environ, env, clear=False):
            with self.assertRaises(RuntimeError) as caught:
                H.run_harness(
                    dict(args), cfg,
                    cancel_check=lambda: (time.time() - t0) >= 1.5)
        self.assertIn("cancelled by client", str(caught.exception))
        runs = sorted((self.root / "runs").glob("*.json"))
        self.assertEqual(len(runs), 1,
                         "one saved run record expected: %r" % (runs,))
        run = json.loads(runs[0].read_text(encoding="utf-8"))
        self.assertEqual(run.get("status"), "cancelled")
        self.assertEqual(run.get("tokens_in"), 1000, run)
        self.assertEqual(run.get("tokens_out"), 50, run)
        self.assertTrue(run.get("cost_known"), run)
        self.assertAlmostEqual(run.get("estimated_cost_usd") or 0.0,
                               0.00121, places=6)
        self.assertIsNotNone(run.get("usage"), run)

    def test_fold_helper_sums_and_never_fabricates(self):
        # Unit pin for _fold_early_execution_totals (missing on old
        # code): sums executions, keeps a worker-supplied reason, sets
        # the generic reason only for unknown cost, and never folds an
        # empty list (that would fabricate a $0-known cost).
        run = {}
        H._fold_early_execution_totals(run, [])
        self.assertEqual(run, {})
        run = {"usage_unknown_reason": "worker cause"}
        first = {"tokens_in": 10, "tokens_out": 5, "cache_read_tokens": 1,
                 "total_tokens": 16, "estimated_cost_usd": 0.001,
                 "models": {"m": {"input": 10, "cache_read": 1,
                                 "output": 5}}}
        second = {"tokens_in": 20, "tokens_out": 7, "cache_read_tokens": 0,
                  "total_tokens": 27, "estimated_cost_usd": 0.002,
                  "usage": {"input_tokens": 20, "output_tokens": 7},
                  "models": {"m": {"input": 20, "cache_read": 0,
                                  "output": 7}}}
        H._fold_early_execution_totals(run, [first, second])
        self.assertEqual(run.get("tokens_in"), 30)
        self.assertEqual(run.get("usage"),
                         {"input_tokens": 20, "output_tokens": 7})
        self.assertEqual(run.get("tokens_out"), 12)
        self.assertAlmostEqual(run.get("estimated_cost_usd") or 0.0,
                               0.003, places=6)
        self.assertTrue(run.get("cost_known"))
        self.assertEqual(run.get("usage_unknown_reason"), "worker cause")
        self.assertEqual((run.get("models") or {}).get("m"),
                         {"input": 30, "cache_read": 1, "output": 12,
                          "priced_cost_subtotal_usd": 0.003})
        bare = {}
        H._fold_early_execution_totals(
            bare, [{"tokens_in": None, "tokens_out": None,
                    "cache_read_tokens": None, "total_tokens": None,
                    "estimated_cost_usd": None, "models": {}}])
        self.assertEqual(bare.get("tokens_in"), 0)
        self.assertIsNone(bare.get("estimated_cost_usd"))
        self.assertFalse(bare.get("cost_known"))
        self.assertTrue(bare.get("usage_unknown_reason"), bare)
        # R3 B1: list-form models (muse error paths) must not crash
        # the totals; top-level tokens still fold.
        listed = {}
        H._fold_early_execution_totals(
            listed, [{"tokens_in": 10, "tokens_out": 5,
                      "cache_read_tokens": 0, "total_tokens": 15,
                      "estimated_cost_usd": 0.001,
                      "models": ["muse-ember-1.0"]}])
        self.assertEqual(listed.get("tokens_in"), 10)
        self.assertTrue(listed.get("cost_known"))
        # R3 M2: a worker-supplied unknown-reason propagates to the run
        # instead of the generic text.
        carrying = {}
        H._fold_early_execution_totals(
            carrying, [{"tokens_in": None, "tokens_out": None,
                        "cache_read_tokens": None, "total_tokens": None,
                        "estimated_cost_usd": None, "models": {},
                        "usage_unknown_reason":
                        "muse run ended before the terminal run.usage "
                        "event (timeout)"}])
        self.assertIn("terminal run.usage",
                      carrying.get("usage_unknown_reason") or "")


class SingleWorkerTargetShapeTests(_FakeRoot):
    """Wave-2 BLOCKING: every paid-phase estimate site builds its worker
    list via _single_worker_for_target, which only read ModelTarget
    OBJECTS -- a dict/str target (a supported spec shape at the
    execution gates) yielded None, so the phase fell back to the dsh
    estimate while the real vendor ran."""

    def test_dict_target_yields_worker(self):
        single = H._single_worker_for_target(
            {"provider": "muse", "model": "muse-ember-1.0"}, 2)
        self.assertIsNotNone(
            single, "a dict muse target must price as muse, not dsh")
        self.assertEqual(single.get("provider"), "muse")
        self.assertEqual(single.get("model"), "muse-ember-1.0")

    def test_string_target_yields_worker(self):
        single = H._single_worker_for_target("mimo", 1)
        self.assertIsNotNone(single)
        self.assertEqual(single.get("provider"), "mimo")

    def test_unknown_target_keeps_legacy_none(self):
        for target in (None, {}, {"provider": ""}, ""):
            self.assertIsNone(
                H._single_worker_for_target(target, 1),
                "target %r must keep the legacy None estimate path"
                % (target,))

    def test_dict_target_prices_with_vendor_table(self):
        cfg = self._cfg()
        single = H._single_worker_for_target(
            {"provider": "mimo", "model": "mimo-v2.6-flash"}, 1)
        est = H._worker_phase_estimate(cfg, [single], 1, 600, "rescue")
        self.assertTrue(est.get("cost_known"))
        self.assertIn("mimo", str(est.get("model") or "").lower())


class MixedRetryEstimateTests(_FakeRoot):
    """Wave-2 F4: the mixed builder-retry admission must price like
    every other paid phase -- an explicit per-worker model wins over
    the vendor default (the legacy helper ignored it)."""

    def test_retry_uses_worker_phase_estimate(self):
        # Static pin over the real source: no production call to the
        # legacy _mixed_builder_estimate may remain (its direct unit
        # tests in test_r4a4 keep covering the helper itself).
        import ast
        src = Path(H.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        calls = [
            node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", "") == "_mixed_builder_estimate"]
        self.assertEqual(
            calls, [],
            "mixed retry must admit via _worker_phase_estimate, but "
            "legacy calls remain at harness.py:%r" % (calls,))

    def test_retry_estimate_honors_explicit_model(self):
        cfg = self._cfg()
        est = H._worker_phase_estimate(
            cfg, [{"provider": "muse", "vendor": "muse", "agents": 1,
                   "model": "muse-ember-1.0"}],
            1, 600, "builder-retry")
        self.assertEqual(est.get("phase"), "builder-retry")
        self.assertIn("ember", str(est.get("model") or "").lower())


if __name__ == "__main__":
    unittest.main()
