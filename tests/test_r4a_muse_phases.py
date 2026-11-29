"""Round 4a-2 selected worker in every phase (Codex NEW gate item + P).

Covers (REVIEW_CODEX_R4A BLOCKING NEW gate-revision item + BRIEF 3.15.1
section P, harness side):

- The gate-revision phase carries the selected target
  (``model_spec=(crosscheck_crew_target or builder_target)``): with a
  Muse builder configured per job over a dsh-default config, the
  revision launches the muse binary and never falls back to dsh.
- The mixed dsh entry launches the dsh binary even under a global Muse
  builder (end to end, asserting argv[0] per worker).
- Crews, finisher/rescue and the slice planner all run the selected
  worker (muse binary, muse target on every ``_execute_once`` call).
- Per-job ``muse_contributor_ok`` is honoured (opt-in runs) and enforced
  (opt-out refuses) on EVERY execution including reviewer/probe
  targets, through ``_execute_once``/``_quota_probe_targets``.
- A read-only connector policy pins ``--disable-write``/
  ``--disable-shell`` on a builder-role Muse execution (no silent
  widening to ``--trust-workspace``).

Every fail-old test fails on the pre-R4a-2 code (missing model_spec on
the gate revision, dsh entry target None, missing contributor_ok
plumbing, discarded sandbox policy).
"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deepseek_mcp import harness as H
from deepseek_mcp.config import load_config

try:  # package import under ``python -m unittest tests....``
    from tests.fakes import base_env as dsh_base_env
    from tests.fakes import write_fake_dsh
    from tests.muse_fakes import write_fake_muse
except ImportError:  # top-level discovery
    from fakes import base_env as dsh_base_env
    from fakes import write_fake_dsh
    from muse_fakes import write_fake_muse


def _muse_target(model="muse-ember-1.0"):
    from deepseek_mcp.model_policy import ModelTarget
    return ModelTarget(provider="muse", model=model,
                       vendor="Meta (Muse Code)", base_url="",
                       api="openai-chat", api_key_env="",
                       source="test")


class _PhaseRoot(unittest.TestCase):
    """Real config + real fake binaries; argv + target spy per phase."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.fake_dsh = write_fake_dsh(self.root / "fake-dsh")
        self.fake_muse = write_fake_muse(self.root / "fake-muse",
                                          mode="success")
        self.env = dsh_base_env(self.root, fake_dsh=self.fake_dsh,
                                sessions=self.root / "sessions")
        self.env.update({
            "MUSE_BIN": str(self.fake_muse),
            "FAKE_MUSE_ARGV": str(self.root / "muse-argv.jsonl"),
            "FAKE_MUSE_SESSIONS": str(self.root / "muse-sessions"),
            "FAKE_DSH_ARGV": str(self.root / "dsh-argv.jsonl"),
            "DSH_LIVE_SCALING": "0",
            "DSH_AUTO_SKILLS": "off",
            "DSH_RETRY_BACKOFF_BASE_SECONDS": "0",
            "DSH_RETRY_BACKOFF_CAP_SECONDS": "0",
        })
        for key in ("jobs", "state", "logs", "runs"):
            (self.root / key).mkdir(parents=True, exist_ok=True)
        self.seen = []
        orig = H._execute_once

        def spy(cfg, workspace, task, **kw):
            ms = kw.get("model_spec")
            get = (lambda n: ms.get(n) if isinstance(ms, dict)
                   else getattr(ms, n, ""))
            self.seen.append({"label": kw.get("label"),
                              "provider": get("provider"),
                              "model": get("model"),
                              "dsh_bin": kw.get("dsh_bin"),
                              "force_dsh": kw.get("force_dsh"),
                              "contributor_ok": kw.get("contributor_ok")})
            return orig(cfg, workspace, task, **kw)

        H._execute_once = spy
        self.addCleanup(lambda: setattr(H, "_execute_once", orig))

    def _cfg(self, **extra):
        env = dict(self.env)
        env.update(extra)
        with mock.patch.dict(os.environ, env, clear=False):
            return load_config(config_path=self.root / "config.json",
                               env=env)

    def _run_env(self, **extra):
        env = dict(self.env)
        env.update(extra)
        return mock.patch.dict(os.environ, env, clear=False)

    def _launches(self, name):
        path = self.root / ("%s-argv.jsonl" % name)
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            argv = rec if isinstance(rec, list) else rec.get("argv") or []
            argv = [str(a) for a in argv]
            if len(argv) > 1 and argv[1] in ("debug", "session",
                                             "sessions", "--version"):
                continue
            if "Reply with exactly READY" in " ".join(argv):
                continue
            if "--list-models" in argv:
                continue
            # Environment limit detection, not task execution: it probes
            # configured binaries and must not count as a phase fallback.
            if "concurrency-probe" in " ".join(argv).lower():
                continue
            out.append(argv)
        return out

    def _providers_for(self, label_part):
        return {s["provider"] for s in self.seen
                if label_part in str(s.get("label") or "")}


class TestMixedMuseGlobalLaunchesDsh(_PhaseRoot):
    """End to end: global Muse builder, dsh worker runs the dsh binary."""

    def test_dsh_worker_launches_dsh_binary(self):
        cfg = self._cfg(DSH_BUILDER_PROVIDER="muse",
                        DSH_BUILDER_MODEL="muse-ember-1.0")
        target = H._resolve_target(cfg, "muse", "muse-ember-1.0",
                                   source="job")
        (self.workspace / "PLAN.json").write_text(json.dumps(
            {"slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]},
                        {"name": "part-b", "goal": "gb",
                         "write_set": ["b.md"]}]}), encoding="utf-8")
        with self._run_env():
            merged = H._dispatch_mixed_workers(
                cfg, str(self.workspace), "Build the two parts.",
                H.parse_workers({"workers": [
                    {"provider": "muse", "agents": 1},
                    {"provider": "deepseek", "agents": 1}]}),
                run={},
                exec_kwargs={"model_spec": target, "role": "builder",
                             "contributor_ok": False})
        muse_runs = self._launches("muse")
        dsh_runs = self._launches("dsh")
        self.assertTrue(muse_runs,
                        "the muse worker must launch the muse binary")
        self.assertTrue(dsh_runs,
                        "the dsh worker must launch the dsh binary even "
                        "under a global Muse builder (old code resolved a "
                        "None dsh target back to the Muse builder and the "
                        "dsh entry launched muse): %r" % (merged.get(
                            "status"),))
        for rec in dsh_runs:
            self.assertNotIn("muse", " ".join(rec).lower())

    def test_dsh_entry_pinned_with_muse_named_wrapper(self):
        # Codex R4A-2 R3#3: with dsh_bin set to a supported Muse-named
        # wrapper, the old code discarded that binary (name filter) and
        # the adapter re-selected Muse through the config fallback, so
        # the dsh entry launched Muse.  The fixed code keeps the
        # executable wrapper and pins the entry to the dsh executor.
        wrapper = self.root / "muse"
        shutil.copy(str(self.fake_dsh), str(wrapper))
        try:
            wrapper.chmod(wrapper.stat().st_mode | 0o111)
        except OSError:
            pass
        self.assertTrue(H._is_muse_bin(str(wrapper)))
        cfg = self._cfg(DSH_BUILDER_PROVIDER="muse",
                        DSH_BUILDER_MODEL="muse-ember-1.0",
                        DSH_BIN=str(wrapper))
        target = H._resolve_target(cfg, "muse", "muse-ember-1.0",
                                   source="job")
        (self.workspace / "PLAN.json").write_text(json.dumps(
            {"slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]},
                        {"name": "part-b", "goal": "gb",
                         "write_set": ["b.md"]}]}), encoding="utf-8")
        with self._run_env():
            H._dispatch_mixed_workers(
                cfg, str(self.workspace), "Build the two parts.",
                H.parse_workers({"workers": [
                    {"provider": "muse", "agents": 1},
                    {"provider": "deepseek", "agents": 1}]}),
                run={},
                exec_kwargs={"model_spec": target, "role": "builder",
                             "contributor_ok": False})
        dsh_specs = [s for s in self.seen
                     if str(s.get("label") or "").endswith("deepseek")]
        self.assertTrue(dsh_specs, "the dsh worker never dispatched")
        for spec in dsh_specs:
            self.assertTrue(spec.get("force_dsh"),
                            "dsh entry not pinned to the dsh executor: %r"
                            % (spec,))
            self.assertEqual(spec.get("dsh_bin"), str(wrapper))
            self.assertIn("deepseek", spec.get("provider") or "")
        launched = [argv for argv in self._launches("dsh")
                    if argv and argv[0] == str(wrapper)]
        self.assertTrue(launched,
                        "the dsh wrapper binary never launched: %r"
                        % (self._launches("dsh"),))

    def test_dsh_entry_refuses_unusable_binary(self):
        # No usable dsh executable anywhere: the dispatch refuses
        # instead of misrouting.  Old code returned a None bin and
        # misrouted: this fails there.
        cfg = self._cfg(DSH_BUILDER_PROVIDER="muse",
                        DSH_BUILDER_MODEL="muse-ember-1.0",
                        DSH_BIN="/nonexistent/r4a-no-dsh")
        target = H._resolve_target(cfg, "muse", "muse-ember-1.0",
                                   source="job")
        (self.workspace / "PLAN.json").write_text(json.dumps(
            {"slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]},
                        {"name": "part-b", "goal": "gb",
                         "write_set": ["b.md"]}]}), encoding="utf-8")
        with self._run_env():
            with self.assertRaises(H.MixedJobUnsplittable):
                H._dispatch_mixed_workers(
                    cfg, str(self.workspace), "Build the two parts.",
                    H.parse_workers({"workers": [
                        {"provider": "muse", "agents": 1},
                        {"provider": "deepseek", "agents": 1}]}),
                    run={},
                    exec_kwargs={"model_spec": target, "role": "builder",
                                 "contributor_ok": False})

    def test_mixed_planner_carries_selected_target(self):
        # The slice planner runs the selected Muse target (guard: the
        # planner already carried it; the binary launch proves it).
        cfg = self._cfg(DSH_BUILDER_PROVIDER="muse",
                        DSH_BUILDER_MODEL="muse-ember-1.0")
        target = H._resolve_target(cfg, "muse", "muse-ember-1.0",
                                    source="job")
        seen_specs = []
        orig = H._execute_once

        def spy(cfg_, workspace, task, **kw):
            ms = kw.get("model_spec")
            get = (lambda n: ms.get(n) if isinstance(ms, dict)
                   else getattr(ms, n, ""))
            if kw.get("label") == "slice-planner":
                seen_specs.append((get("provider"), get("model")))
            return orig(cfg_, workspace, task, **kw)

        H._execute_once = spy
        self.addCleanup(lambda: setattr(H, "_execute_once", orig))
        with self._run_env():
            with self.assertRaises(H.MixedJobUnsplittable):
                # The fake muse answer is not slices JSON, so planning
                # cannot split: the refusal proves the planner RAN (and
                # would have dispatched duplicate work on old code).
                H._dispatch_mixed_workers(
                    cfg, str(self.workspace), "Build the two parts.",
                    H.parse_workers({"workers": [
                        {"provider": "muse", "agents": 1},
                        {"provider": "deepseek", "agents": 1}]}),
                    run={}, exec_kwargs={"model_spec": target,
                                          "role": "builder"})
        self.assertTrue(seen_specs, "the slice planner must run")
        self.assertTrue(all(p == "muse" for p, _m in seen_specs),
                        "the planner must carry the selected Muse target: "
                        "%r" % (seen_specs,))


class TestGateRevisionRunsSelectedWorker(_PhaseRoot):
    """Gate revision keeps the Muse builder even with a separate reviewer."""

    def test_gate_revision_carries_muse_target(self):
        cfg = self._cfg()
        gate_calls = {"n": 0}

        class _Gate(object):
            def run_gate(self, cfg_, workspace, run, **kw):
                gate_calls["n"] += 1
                if gate_calls["n"] == 1:
                    return {"verdict": "failed", "checks": [],
                            "gate_error": None}
                return {"verdict": "passed", "checks": []}

            def synthetic_defects(self, record):
                return (["missing deliverable"], ["write it"])

            def format_gate_evidence(self, record):
                return ""

        import deepseek_mcp.gate as gate_mod
        orig_run_gate = gate_mod.run_gate
        orig_synth = gate_mod.synthetic_defects
        gate_mod.run_gate = _Gate().run_gate
        gate_mod.synthetic_defects = _Gate().synthetic_defects
        self.addCleanup(lambda: setattr(gate_mod, "run_gate", orig_run_gate))
        self.addCleanup(lambda: setattr(gate_mod, "synthetic_defects",
                                        orig_synth))
        args = {"prompt": "Write hello.txt with hello.",
                "workspace": str(self.workspace),
                "subagents": 0,
                "quality": False,
                "independent_review": True,
                "builder_provider": "muse",
                "builder_model": "muse-ember-1.0",
                "reviewer_provider": "deepseek-official",
                "reviewer_model": "deepseek-flash"}
        with self._run_env():
            _text, run, _path = H.run_harness(dict(args), cfg)
        rev_specs = [(s["provider"], s["model"]) for s in self.seen
                     if str(s.get("label") or "").startswith(
                         "gate revision")]
        self.assertTrue(rev_specs,
                        "a failing gate must force a gate revision")
        self.assertTrue(all(spec == ("muse", "muse-ember-1.0")
                            for spec in rev_specs),
                        "every gate revision must carry the selected Muse "
                        "target (old code dropped model_spec and fell "
                        "back to dsh): %r" % (rev_specs,))
        self.assertEqual(run["reviewer_choice"]["vendor"], "DeepSeek")
        self.assertFalse(run["reviewer_choice"]["same_vendor"])
        dsh_launches = self._launches("dsh")
        self.assertEqual(len(dsh_launches), 1,
                         "only the independent reviewer may launch dsh")
        self.assertTrue(dsh_launches[0][-1].startswith(
            "You are the INDEPENDENT REVIEWER."))


class TestCrewAndRescueCarrySelectedWorker(_PhaseRoot):
    """Crews and finisher/rescue keep the selected worker."""

    def _args(self, **extra):
        args = {"prompt": "Write hello.txt with hello.",
                "workspace": str(self.workspace),
                "subagents": 2,
                "quality": False,
                "independent_review": False,
                "builder_provider": "muse",
                "builder_model": "muse-ember-1.0",
                "reviewer_provider": "muse",
                "reviewer_model": "muse-ember-1.0"}
        args.update(extra)
        return args

    def test_crew_builder_carries_muse(self):
        cfg = self._cfg()
        with self._run_env():
            H.run_harness(self._args(), cfg)
        self.assertTrue(self._launches("muse"))
        self.assertEqual(self._launches("dsh"), [])
        specs = {(s["provider"], s["label"]) for s in self.seen}
        self.assertTrue(specs)
        self.assertTrue(all(p == "muse" for p, _l in specs),
                        "every phase (builder/crews) must carry muse: %r"
                        % (specs,))

    def test_rescue_finisher_carries_muse(self):
        # A builder stopped early (time limit) forces the rescue
        # finisher; plain errors do not qualify for rescue.
        cfg = self._cfg()
        args = self._args(max_seconds=8)
        with self._run_env(FAKE_MUSE_MODE="slow", FAKE_MUSE_SLEEP="30"):
            try:
                H.run_harness(args, cfg)
            except RuntimeError:
                pass
        fin_specs = [(s["provider"], s["model"]) for s in self.seen
                     if "finisher" in str(s.get("label") or "")]
        self.assertTrue(fin_specs, "a builder stopped early must force "
                                   "the finisher/rescue phase")
        self.assertTrue(all(p == "muse" for p, _m in fin_specs),
                        "the finisher must carry the selected Muse target: "
                        "%r" % (fin_specs,))
        self.assertEqual(self._launches("dsh"), [])


class TestContributorThroughHandler(_PhaseRoot):
    """Per-job consent reaches every Muse execution (both directions)."""

    def test_job_opt_in_overrides_false_config(self):
        cfg = self._cfg()
        self.assertFalse(cfg.get("muse_contributor_ok", False))
        with self._run_env():
            res = H._execute_once(
                cfg, str(self.workspace), "Write it.",
                model_spec=_muse_target("muse-spark-1.3-contributor"),
                contributor_ok=True, role="builder")
        self.assertEqual(res.get("status"), "ok",
                         "a per-job opt-in must allow the contributor "
                         "model (old code had no contributor_ok plumbing "
                         "at all): %r" % (res.get("error"),))

    def test_job_opt_out_overrides_true_config(self):
        cfg = self._cfg(MUSE_CONTRIBUTOR_OK="true")
        self.assertTrue(cfg.get("muse_contributor_ok"))
        with self._run_env():
            res = H._execute_once(
                cfg, str(self.workspace), "Review it.",
                model_spec=_muse_target("muse-spark-1.3-contributor"),
                contributor_ok=False, role="reviewer")
        self.assertEqual(res.get("status"), "error")
        self.assertIn("muse_contributor", str(res.get("error") or ""),
                      "a per-job opt-out must refuse even a secondary "
                      "(reviewer) target under a true config: %r" % (res,))

    def test_probe_forwards_job_consent(self):
        cfg = self._cfg()
        target = _muse_target("muse-spark-1.3-contributor")
        argv_path = self.root / "muse-argv.jsonl"
        with self._run_env():
            err = H._quota_probe_targets(
                cfg, str(self.workspace), [("builder", target)],
                timeout=30, contributor_ok=True)
            self.assertIsNone(err)
            launched = [json.loads(line) for line in
                        argv_path.read_text(
                            encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(launched, "the probe must launch with job consent")
        if argv_path.exists():
            argv_path.write_text("", encoding="utf-8")
        with self._run_env():
            err = H._quota_probe_targets(
                cfg, str(self.workspace), [("builder", target)],
                timeout=30, contributor_ok=False)
            self.assertIsNone(err)
            leftovers = [line for line in
                         argv_path.read_text(
                             encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(leftovers, [],
                         "without consent the probe must refuse pre-launch "
                         "(no process may start)")


class TestConsentPreflightAndResume(_PhaseRoot):
    """Per-job consent reaches preflights and survives resume (R4a-3).

    Config ships permissive (``MUSE_CONTRIBUTOR_OK=true``) while the job
    opts out: every reviewer launch -- preflight, backup preflight and
    paid -- must still carry ``False``.  Old code omitted the flag on
    the preflight calls (config ``True`` won): these fail there.  The
    resolved decision is persisted on the run record and restored by
    ``_resume_job_args`` (saved record first, checkpoint spec second),
    so resume never re-derives it from config.
    """

    def _stub(self):
        orig = H._execute_once
        calls = []

        def stub(cfg, workspace, task, **kw):
            calls.append(dict(kw))
            label = str(kw.get("label") or "")
            if "reviewer preflight" in label:
                return {"status": "error", "answer": None,
                        "exit_code": 1,
                        "error": "HTTP 503 Service Unavailable: upstream "
                                 "overloaded (5xx)",
                        "vendor": "muse", "transport": "muse",
                        "tokens_in": 0, "tokens_out": 0,
                        "estimated_cost_usd": 0.0}
            answer = ("READY" if "preflight" in label else "done")
            return {"status": "ok", "answer": answer, "vendor": "dsh",
                    "transport": "dsh", "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0}

        H._execute_once = stub
        self.addCleanup(lambda: setattr(H, "_execute_once", orig))
        return calls

    def _args(self, **extra):
        args = {"prompt": "Write hello.txt with hello.",
                "workspace": str(self.workspace),
                "subagents": 0,
                "quality": False,
                "independent_review": True,
                "builder_provider": "deepseek-official",
                "builder_model": "deepseek-flash"}
        args.update(extra)
        return args

    def test_unbound_provider_does_not_start_legacy_reviewer(self):
        cfg = self._cfg(DSH_REVIEWER_VENDOR="deepseek")
        calls = self._stub()
        args = self._args(builder_provider="codex", builder_model="gpt-5.1-codex",
                          reviewer_provider="anthropic", reviewer_model="")
        with self._run_env():
            _, run, _ = H.run_harness(args, cfg)
        self.assertEqual(run.get("review_status"), "paused")
        self.assertFalse(any(call.get("role") == "reviewer" for call in calls))

    def test_preflight_forwards_opt_out(self):
        cfg = self._cfg(MUSE_CONTRIBUTOR_OK="true")
        calls = self._stub()
        args = self._args(reviewer_provider="muse",
                          reviewer_model="muse-spark-1.3-contributor",
                          review_preflight=True,
                          muse_contributor_ok=False)
        with self._run_env():
            _text, run, _path = H.run_harness(dict(args), cfg)
        preflights = [c for c in calls
                      if str(c.get("label") or "").startswith(
                          "reviewer preflight")]
        self.assertTrue(preflights,
                        "the reviewer preflight must run: %r"
                        % ([c.get("label") for c in calls],))
        for call in preflights:
            self.assertFalse(call.get("contributor_ok"),
                             "opt-out must reach the preflight even under "
                             "a permissive config (old code sent nothing): "
                             "%r" % (call.get("label"),))
        self.assertFalse(run.get("muse_contributor_ok"),
                         "the resolved decision must persist on the run "
                         "record for resume")

    def test_backup_preflight_forwards_opt_out(self):
        cfg = self._cfg(MUSE_CONTRIBUTOR_OK="true",
                        DSH_REVIEWER_VENDOR="anthropic",
                        DSH_BACKUP_BIN=str(self.fake_dsh),
                        # Known vendor (legacy eligibility) carrying a
                        # contributor Muse model: production routes by
                        # model, so the backup preflight exercises the
                        # Muse consent path.
                        DSH_BACKUP_REVIEWER_VENDOR="anthropic",
                        DSH_BACKUP_REVIEWER_MODEL=(
                            "muse-spark-1.3-contributor"))
        calls = self._stub()
        args = self._args(review_preflight=True,
                          muse_contributor_ok=False)
        with self._run_env():
            H.run_harness(dict(args), cfg)
        backups = [c for c in calls
                   if str(c.get("label") or "").startswith(
                       "reviewer backup preflight")]
        self.assertTrue(backups,
                        "a 5xx main preflight must reach the backup "
                        "preflight: %r"
                        % ([c.get("label") for c in calls],))
        for call in backups:
            self.assertFalse(call.get("contributor_ok"),
                             "opt-out must reach the backup preflight: %r"
                             % (call.get("label"),))

    def test_opt_in_persists_on_run_record(self):
        cfg = self._cfg()
        calls = self._stub()
        args = self._args(builder_provider="muse",
                          builder_model="muse-spark-1.3-contributor",
                          muse_contributor_ok=True)
        with self._run_env():
            _text, run, _path = H.run_harness(dict(args), cfg)
        self.assertTrue(run.get("muse_contributor_ok"),
                        "an opt-in must persist for resume")
        builders = [c for c in calls
                    if str(c.get("label") or "") == "builder"]
        self.assertTrue(builders)
        self.assertTrue(all(c.get("contributor_ok") for c in builders))

    def test_opt_out_survives_resume(self):
        cfg = self._cfg(MUSE_CONTRIBUTOR_OK="true")
        saved = {"muse_contributor_ok": False}
        out = H._resume_job_args(saved, {})
        self.assertIn("muse_contributor_ok", out)
        self.assertFalse(H._contributor_ok(cfg, out),
                         "a job-level opt-out must survive a permissive "
                         "config on resume (old code re-derived True)")

    def test_opt_in_survives_resume(self):
        cfg = self._cfg()
        self.assertFalse(cfg.get("muse_contributor_ok", False))
        out = H._resume_job_args({"muse_contributor_ok": True}, {})
        self.assertTrue(H._contributor_ok(cfg, out),
                        "a job-level opt-in must survive a refusing "
                        "config on resume")

    def test_absent_key_falls_back_to_config(self):
        cfg = self._cfg(MUSE_CONTRIBUTOR_OK="true")
        out = H._resume_job_args({}, {})
        self.assertNotIn("muse_contributor_ok", out)
        self.assertTrue(H._contributor_ok(cfg, out))


class TestReadOnlyPolicyThroughHandler(_PhaseRoot):
    """A read-only connector policy binds a builder-role Muse run."""

    def test_read_only_policy_builder_cannot_write(self):
        cfg = self._cfg()
        with self._run_env():
            res = H._execute_once(
                cfg, str(self.workspace), "Write it.",
                model_spec=_muse_target("muse-ember-1.0"),
                policy={"sandbox": "read-only"}, role="builder")
        self.assertEqual(res.get("status"), "ok")
        argv_rows = []
        for line in (self.root / "muse-argv.jsonl").read_text(
                encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            argv = rec if isinstance(rec, list) else rec.get("argv") or []
            argv_rows.append([str(a) for a in argv])
        exec_rows = [a for a in argv_rows if len(a) > 1 and a[1] == "exec"]
        self.assertTrue(exec_rows)
        for argv in exec_rows:
            self.assertIn("--disable-write", argv)
            self.assertIn("--disable-shell", argv)
            self.assertNotIn("--trust-workspace", argv)
        self.assertEqual(res.get("sandbox"), "read-only")


if __name__ == "__main__":
    unittest.main()
