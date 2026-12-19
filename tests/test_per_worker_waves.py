"""Tests for 3.15.1 Section O (per-worker wave sizing + Muse real limit probe)
and live bug fixes (Items 9, 10, 11).
"""

import json
import os
from pathlib import Path
import tempfile
from unittest import mock
import unittest

from crewforeman_mcp import (
    codex_worker,
    concurrency,
    config as config_mod,
    harness as H,
    health,
    capacity,
    mimo_concurrency,
    model_policy,
    muse_worker,
    quality,
    resources,
)
try:
    from tests.fakes import base_env as dsh_base_env, write_fake_dsh, write_fake_script
    from tests.mimo_fakes import base_env as mimo_base_env, write_fake_mimo
    from tests.muse_fakes import write_fake_muse
except ImportError:
    from fakes import base_env as dsh_base_env, write_fake_dsh, write_fake_script
    from mimo_fakes import base_env as mimo_base_env, write_fake_mimo
    from muse_fakes import write_fake_muse


# Ample: cpu bound 14, concurrency 14, total 56; small: cpu bound 2, concurrency 2, total 8.
_AMPLE_RESOURCES = {
    "effective_cpus": 16, "total_ram_bytes": 64 << 30,
    "cpu_source": "test-fixture", "ram_source": "test-fixture",
    "cpu_measured": True, "ram_measured": True, "platform": "linux",
}
_SMALL_RESOURCES = {
    "effective_cpus": 4, "total_ram_bytes": 16 << 30,
    "cpu_source": "test-fixture", "ram_source": "test-fixture",
    "cpu_measured": True, "ram_measured": True, "platform": "linux",
}


def _muse_target(model="muse-ember-1.0"):
    return model_policy.ModelTarget(
        provider="muse", model=model, vendor="Meta (Muse)",
        base_url="", api="", api_key_env="MUSE_API_KEY", source="job")


def _mimo_target(model="mimo-v2-pro"):
    return model_policy.ModelTarget(
        provider="mimo", model=model, vendor="Xiaomi (MiMo)",
        base_url="", api="", api_key_env="MIMO_API_KEY", source="job")


def _codex_target(model="gpt-5.4"):
    return model_policy.ModelTarget(
        provider="codex", model=model, vendor="OpenAI (Codex)",
        base_url="", api="", api_key_env="OPENAI_API_KEY", source="job")


class PerWorkerWavesAndMuseProbeTests(unittest.TestCase):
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
        self.env.update(mimo_base_env(self.root, fake_mimo=self.fake_mimo))
        self.env.update({
            "MUSE_BIN": str(self.fake_muse),
            "FAKE_MUSE_ARGV": str(self.root / "muse-argv.jsonl"),
            "FAKE_MUSE_SESSIONS": str(self.root / "muse-sessions"),
            "FAKE_MUSE_USAGE": str(self.root / "muse-usage.jsonl"),
            "DSH_LIVE_SCALING": "0",
            "DSH_AUTO_SKILLS": "off",
        })
        _ample = mock.patch.object(
            resources, "detect_resources",
            return_value=dict(_AMPLE_RESOURCES))
        _ample.start()
        self.addCleanup(_ample.stop)

    def _cfg(self, extra_json=None, **extra_env):
        cfg_path = self.root / "config.json"
        cfg_path.write_text(json.dumps(extra_json or {}), encoding="utf-8")
        env = dict(self.env)
        env.update(extra_env)
        with mock.patch.dict(os.environ, env, clear=False):
            return config_mod.load_config(config_path=cfg_path, env=env)

    def test_muse_probe_detects_cap_from_jsonl_and_stores_state(self):
        cfg = self._cfg()
        env = dict(self.env, FAKE_MUSE_CONCURRENCY_CAP="12")
        with mock.patch.dict(os.environ, env, clear=False):
            probed = muse_worker.probe_muse_limit(cfg)
        self.assertTrue(probed["probe_ok"])
        self.assertFalse(probed["probe_failed"])
        self.assertEqual(probed["limit"], 12)
        self.assertEqual(probed["source"], "probe")
        self.assertEqual(probed["n_tried"], [4, 8, 16])
        self.assertIsNotNone(probed["state_path"])
        saved = json.loads(
            Path(probed["state_path"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["limit"], 12)
        self.assertEqual(saved["measured_limit"], 12)
        self.assertEqual(saved["n_tried"], [4, 8, 16])
        self.assertTrue(saved["timestamp"])
        self.assertTrue(saved["muse_version"])
        self.assertEqual(saved["model"], muse_worker.DEFAULT_PROBE_MODEL)
        self.assertIsNotNone(saved["cost_usd"])

    def test_muse_probe_fallback_order_when_probe_fails(self):
        # 1) When probe fails and last_measured exists -> last_measured wins
        # over config and default.
        cfg = self._cfg({"muse_max_concurrent_agents": 10})
        with mock.patch.dict(os.environ,
                             dict(self.env, FAKE_MUSE_CONCURRENCY_CAP="16"),
                             clear=False):
            ok_probe = muse_worker.probe_muse_limit(cfg)
        self.assertEqual(ok_probe["limit"], 16)

        with mock.patch.dict(os.environ,
                             dict(self.env, FAKE_MUSE_PROBE_FAIL="1"),
                             clear=False):
            failed_with_prior = muse_worker.probe_muse_limit(cfg)
        self.assertFalse(failed_with_prior["probe_ok"])
        self.assertTrue(failed_with_prior["probe_failed"])
        self.assertEqual(failed_with_prior["limit"], 16)
        self.assertEqual(failed_with_prior["source"], "last_measured")
        self.assertTrue(failed_with_prior["probe_error"])

        # 2) Remove prior measurement; when probe fails and config is set -> config.
        state_file = Path(cfg.state_dir) / muse_worker.MUSE_CONCURRENCY_STATE_FILENAME
        if state_file.exists():
            state_file.unlink()
        with mock.patch.dict(os.environ,
                             dict(self.env, FAKE_MUSE_PROBE_FAIL="1"),
                             clear=False):
            failed_with_cfg = muse_worker.probe_muse_limit(cfg)
        self.assertTrue(failed_with_cfg["probe_failed"])
        self.assertEqual(failed_with_cfg["limit"], 10)
        self.assertEqual(failed_with_cfg["source"], "config")
        self.assertTrue(failed_with_cfg["probe_error"])

        # 3) No prior measurement and no config -> min(16, 2*cpu) default.
        cfg_no_override = self._cfg({})
        if state_file.exists():
            state_file.unlink()
        with mock.patch.dict(os.environ,
                             dict(self.env, FAKE_MUSE_PROBE_FAIL="1"),
                             clear=False):
            failed_default = muse_worker.probe_muse_limit(cfg_no_override)
        self.assertTrue(failed_default["probe_failed"])
        self.assertEqual(failed_default["source"], "default")
        self.assertEqual(failed_default["limit"],
                         muse_worker._default_agent_limit())
        self.assertTrue(failed_default["probe_error"])

    def test_muse_16_agents_runs_one_wave_of_16_not_capped_by_dsh_8(self):
        # Even when dsh_max_concurrent_agents is 8, a Muse job with 16 agents
        # probes Muse (cap=16) and runs 1 wave of 16.
        cfg = self._cfg({"dsh_max_concurrent_agents": 8})
        env = dict(self.env, FAKE_MUSE_CONCURRENCY_CAP="16")
        with mock.patch.dict(os.environ, env, clear=False):
            _text, run, _path = H.run_harness({
                "prompt": "Build 16 modules in parallel.",
                "workspace": str(self.workspace),
                "builder_provider": "muse",
                "builder_model": "muse-ember-1.0",
                "subagents": 16,
                "quality": False,
                "independent_review": False,
            }, cfg)
        self.assertEqual(run.get("status"), "ok_unreviewed")  # explicit independent_review=False (B)
        self.assertEqual(run.get("concurrency"), 16)
        self.assertEqual(run.get("concurrency_source"), "probe")
        self.assertEqual(run.get("concurrency_worker"), "muse")
        self.assertEqual(run.get("subagent_waves"), [16])
        self.assertIn("Waves at concurrency 16 (muse, probe): 16.",
                      run.get("subagent_reason") or "")
        self.assertIn(
            "use 16 subagents in total, split into waves of AT MOST 16 (16).",
            run.get("harness_task") or "")
        self.assertIn(
            "16 is the Muse concurrency limit for this run",
            run.get("harness_task") or "")
        self.assertNotIn("Waves at concurrency 8",
                         run.get("harness_task") or "")
        probe_rec = run.get("muse_concurrency_probe") or {}
        self.assertTrue(probe_rec.get("probe_ok"))
        self.assertEqual(probe_rec.get("limit"), 16)

    def test_low_capacity_small_machine_clamps_totals(self):
        _small = mock.patch.object(
            resources, "detect_resources",
            return_value=dict(_SMALL_RESOURCES))
        _small.start()
        self.addCleanup(_small.stop)
        cfg = self._cfg({"dsh_max_concurrent_agents": 8})
        self.assertEqual(H._effective_max_explicit(cfg), 8)
        self.assertEqual(capacity.fallback_concurrency(cfg), 2)
        self.assertEqual(muse_worker.read_muse_limit(cfg)["limit"], 2)

    def test_mimo_16_agents_uses_mimo_limit_not_dsh_8(self):
        cfg = self._cfg({
            "dsh_max_concurrent_agents": 8,
            "mimo_max_concurrent_agents": 16,
        })
        run = {}
        det = H._detect_worker_concurrency(
            cfg, _mimo_target(), run=run, workspace=self.workspace)
        self.assertEqual(det["limit"], min(16, capacity.fallback_concurrency(cfg)))
        self.assertEqual(det["source"], "config")
        self.assertEqual(det["vendor"], "mimo")
        choice = quality.choose_agents(
            "Build 16 modules", None, 16,
            concurrency=det["limit"], worker="mimo",
            limit_source=det["source"])
        self.assertEqual(choice["waves"], quality._wave_sizes(16, det["limit"]))
        self.assertIn(
            "Waves at concurrency %d (mimo, config): %s." % (
                det["limit"],
                " + ".join(str(x) for x in quality._wave_sizes(
                    16, det["limit"]))),
            choice["reason"])

    def test_mixed_job_uses_per_vendor_wave_limits_without_dsh_leak(self):
        cfg = self._cfg({
            "dsh_max_concurrent_agents": 8,
            "mimo_max_concurrent_agents": 12,
        })
        captured_tasks = {}

        def spy_exec(cfg_, workspace, task, **kwargs):
            label = str(kwargs.get("label") or "")
            if ("Reply with exactly READY" in str(task or "")
                    or label.startswith("builder-probe")):
                return {"status": "ok", "answer": "READY"}
            captured_tasks[label] = str(task or "")
            # Touch each assigned slice file so write verification passes.
            for rel in ("s0.txt", "s1.txt", "s2.txt"):
                if ("- %s" % rel) in str(task or ""):
                    (Path(workspace) / rel).write_text(label, encoding="utf-8")
            return {
                "status": "ok",
                "answer": "done",
                "tokens_in": 10,
                "tokens_out": 5,
                "estimated_cost_usd": 0.001,
                "output_files": [],
            }

        slices = [
            {"name": "s0.txt", "goal": "s0", "write_set": ["s0.txt"]},
            {"name": "s1.txt", "goal": "s1", "write_set": ["s1.txt"]},
            {"name": "s2.txt", "goal": "s2", "write_set": ["s2.txt"]},
        ]
        (self.workspace / "PLAN.json").write_text(
            json.dumps({"slices": slices}), encoding="utf-8")
        env = dict(self.env, FAKE_MUSE_CONCURRENCY_CAP="16")
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(H, "_execute_once", spy_exec):
            _text, run, _path = H.run_harness({
                "prompt": "Build three slices across three vendors.",
                "workspace": str(self.workspace),
                "workers": [
                    {"provider": "deepseek", "agents": 16},
                    {"provider": "muse", "agents": 16},
                    {"provider": "mimo", "agents": 12},
                ],
                "slices": slices,
                "quality": False,
                "independent_review": False,
            }, cfg)
        self.assertEqual(run.get("vendor_limits", {}).get("deepseek"), 8)
        self.assertEqual(run.get("vendor_limits", {}).get("muse"), 16)
        self.assertEqual(run.get("vendor_limits", {}).get("mimo"), 12)
        all_tasks = list(captured_tasks.values())
        self.assertEqual(len(all_tasks), 3)
        muse_task = next(
            t for t in all_tasks if "Waves at concurrency 16 (muse, probe)" in t)
        mimo_task = next(
            t for t in all_tasks if "Waves at concurrency 12 (mimo, config)" in t)
        dsh_task = next(
            t for t in all_tasks if "Waves at concurrency 8: 8 + 8." in t)
        self.assertIn("Waves at concurrency 16 (muse, probe): 16.", muse_task)
        self.assertNotIn("Waves at concurrency 8", muse_task)
        self.assertIn("Waves at concurrency 12 (mimo, config): 12.", mimo_task)
        self.assertNotIn("Waves at concurrency 8", mimo_task)
        self.assertIn("Waves at concurrency 8: 8 + 8.", dsh_task)


class LiveBugItems9To11Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()

    def test_item9_muse_contributor_models_have_fallback_pricing(self):
        prices = muse_worker._price_table({})
        for model in ("muse-spark-1.3-contributor",
                      "muse-spark-1.2-contributor"):
            mp = muse_worker._model_prices(prices, model)
            self.assertIsNotNone(mp, model)
            cost, known = muse_worker._estimate_cost(mp, 100000, 20000, 10000)
            self.assertTrue(known, model)
            self.assertGreater(cost, 0.0, model)

    def test_item10_codex_builder_prompt_forbids_tmp_copy_and_dep_deletion(self):
        prompt = quality.build_harness_task(
            "Fix the TypeScript build.", 6,
            "Waves at concurrency 6 (codex, default): 6.",
            None, quality=True, quality_rounds=2,
            concurrency=6, independent_review=True, vendor="codex")
        self.assertIn("## Workspace boundary (hard requirement)", prompt)
        self.assertIn("/tmp", prompt)
        self.assertIn("/private/tmp", prompt)
        self.assertIn("node_modules", prompt)
        self.assertIn("NEVER copy or clone the repository to `/tmp`", prompt)
        self.assertIn("NEVER delete `node_modules`", prompt)

    def test_item10_codex_thread_limit_error_Adjusts_codex_concurrency(self):
        cfg = {"state_dir": str(self.root)}
        initial = codex_worker.read_codex_limit(cfg)
        self.assertEqual(initial["limit"], codex_worker._default_agent_limit(cfg))
        self.assertTrue(codex_worker.is_thread_limit_error(
            "collab spawn failed: agent thread limit reached"))
        noted = codex_worker.note_limit_error(
            cfg, source="thread_limit")
        self.assertEqual(noted["previous"], initial["limit"])
        self.assertEqual(noted["suggested_limit"], max(1, initial["limit"] // 2))
        after = codex_worker.read_codex_limit(cfg)
        self.assertEqual(after["limit"], noted["suggested_limit"])
        self.assertEqual(after["source"], "thread_limit")

    def test_item11_codex_turn_failed_usage_limit_parsed_and_rate_limit_classified(self):
        line = json.dumps({
            "type": "turn.failed",
            "error": {
                "message": (
                    "You've hit your usage limit. Upgrade to Pro "
                    "(https://chatgpt.com/explore/pro), visit "
                    "https://chatgpt.com/codex/settings/usage to purchase "
                    "more credits, or try again at 2:37 PM."
                )
            },
        })
        parsed = codex_worker.parse_event(line)
        self.assertEqual(parsed["kind"], "turn.failed")
        self.assertIn("You've hit your usage limit", parsed["error"])
        info = codex_worker.classify_error(parsed["error"])
        self.assertEqual(info["class"], "quota")
        self.assertIn("OpenAI (Codex)", info["remedy"])
        self.assertEqual(info["reset"], "2:37 PM")
        self.assertIn("2:37 PM", info["remedy"])

        # Fake codex binary emitting turn.failed on stdout and stdin notice on stderr.
        fake_codex = write_fake_script(self.root / "fake-codex",
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "if '--version' in sys.argv:\n"
            "    print('codex 0.171.0')\n"
            "    sys.exit(0)\n"
            "sys.stderr.write('Reading additional input from stdin...\\n')\n"
            "sys.stdout.write(%r + '\\n')\n"
            "sys.exit(1)\n" % line,
        )
        res = codex_worker.execute(
            {"state_dir": str(self.root)}, str(self.root),
            "Review it.", codex_bin=str(fake_codex))
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["stop_reason"], "quota")
        self.assertEqual(res["error_class"], "quota")
        self.assertEqual(res["quota_reset"], "2:37 PM")
        self.assertIn("You've hit your usage limit", res["error"])
        self.assertNotEqual(res["error"],
                            "Reading additional input from stdin...")
        # Health board must classify as RATE_LIMIT, never UNKNOWN.
        self.assertEqual(health.classify_execution(res),
                         health.FailureClass.RATE_LIMIT)


if __name__ == "__main__":
    unittest.main()
