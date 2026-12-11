"""Offline v4.3.0 capacity + pricing contract tests (hermetic, no network).

Covers PLAN p8: capacity derivation (small/large/unknown/explicit/0/vendor),
the ``--capacity`` CLI, DeepSeek probe wiring in model_policy, the
missing -> fresh exact -> changed -> stale price flows across every pricing
surface, native-cost precedence, uncapped defaults, and the price
auto-refresh gates with fake openers.

Hermetic by construction: temp dirs only, explicit fake
``price_catalog_path`` files, ``CREWFOREMAN_OFFLINE=1`` plus an empty temp
``XDG_CACHE_HOME`` wherever auto-discovery could otherwise mask the fake
catalog with the host ``~/.cache/mimocode/models.json``, and
``price_catalog.reset_cache()`` in setUp/tearDown. Might never spawn a real
CLI or touch the network; discovery workers are monkeypatched.
"""
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from crewforeman_mcp import (builder_backup, budget, capacity,
                             codex_worker, deepseek_models, harness,
                             mimo_worker, model_policy, model_usage,
                             muse_worker, price_catalog, server, spend)
from crewforeman_mcp.config import Config

EMBER = "muse-ember-1.1"
ROW1 = {"input": 1.5, "cache_read": 0.15, "output": 6.0}
ROW2 = {"input": 9.0, "cache_read": 0.9, "output": 36.0}
_GATE_KEYS = ("PYTEST_CURRENT_TEST", "CI", "CREWFOREMAN_OFFLINE",
              "CREW_OFFLINE", "CREWFOREMAN_PRICE_CATALOG_REFRESH",
              "CREWFOREMAN_DEEPSEEK_MODELS_REFRESH", "DEEPSEEK_API_KEY")


def _catalog_doc(row):
    return {"meta": {"models": {EMBER: {"cost": row}}}}


class _HermeticBase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="v430-")
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp = self._tmpdir.name
        self.xdg = os.path.join(self.tmp, "xdg-cache-empty")
        os.makedirs(self.xdg, exist_ok=True)
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self._scrub_env()
        # Offline + empty XDG cache: auto-discovery can never serve the
        # host mimocode cache and mask the explicit fake catalog files.
        os.environ["CREWFOREMAN_OFFLINE"] = "1"
        os.environ["XDG_CACHE_HOME"] = self.xdg
        self.catalog_path = os.path.join(self.tmp, "models.json")
        price_catalog.reset_cache()
        deepseek_models.reset_cache()
        self.addCleanup(price_catalog.reset_cache)
        self.addCleanup(deepseek_models.reset_cache)

    def _scrub_env(self):
        for key in _GATE_KEYS:
            os.environ.pop(key, None)
        os.environ["XDG_CACHE_HOME"] = self.xdg

    def write_catalog(self, row=ROW1, age_seconds=0):
        with open(self.catalog_path, "w", encoding="utf-8") as fh:
            json.dump(_catalog_doc(row), fh)
        self.bump_mtime(age_seconds=age_seconds)
        return self.catalog_path

    def bump_mtime(self, age_seconds=0):
        target = int((time.time() - age_seconds) * 1e9)
        os.utime(self.catalog_path, ns=(target, target))

    def catalog_cfg(self, **overrides):
        values = {"price_catalog_path": self.catalog_path,
                  "price_catalog_auto_refresh": False,
                  "price_catalog_enabled": True,
                  "price_catalog_ttl_seconds": 3600}
        values.update(overrides)
        return Config(values)


class CapacityTests(_HermeticBase):
    SMALL = {"effective_cpus": 1, "total_ram_bytes": 2 << 30}
    LARGE = {"effective_cpus": 32, "total_ram_bytes": 64 << 30}

    def test_small_host(self):
        eff = capacity.effective_capacity({}, self.SMALL)
        self.assertEqual(eff["concurrency"], 1)
        self.assertEqual(eff["total_capacity"], 4)
        self.assertEqual(eff["default_subagents"], 2)
        self.assertEqual(eff["subagent_soft_cap"], 4)
        self.assertEqual(eff["max_explicit_subagents"], 4)
        self.assertEqual(eff["basis"], "inferred")

    def test_large_host(self):
        eff = capacity.effective_capacity({}, self.LARGE)
        self.assertEqual(eff["concurrency"], 30)
        self.assertEqual(eff["total_capacity"], 120)
        self.assertEqual(eff["default_subagents"], 60)
        self.assertEqual(eff["basis"], "inferred")

    def test_unknown_resources_explicit_none_is_fallback(self):
        # resources=None must be passed explicitly (the omitted-arg
        # convention auto-detects the host and honours cfg injection).
        for resources in (None, {}, "garbage"):
            eff = capacity.effective_capacity({}, resources)
            self.assertEqual(eff["concurrency"], 2, resources)
            self.assertEqual(eff["total_capacity"], 8, resources)
            self.assertEqual(eff["default_subagents"], 4, resources)
            self.assertEqual(eff["basis"], "fallback", resources)
        derived = capacity.derive_capacity(None)
        self.assertEqual(derived["concurrency"], 2)
        self.assertEqual(derived["basis"], "fallback")

    def test_explicit_caps_only_tighten(self):
        cfg = {"default_subagents": 1, "subagent_soft_cap": 2,
               "max_explicit_subagents": 3}
        eff = capacity.effective_capacity(cfg, self.LARGE)
        self.assertEqual(eff["max_explicit_subagents"], 3)
        self.assertEqual(eff["subagent_soft_cap"], 2)
        self.assertEqual(eff["default_subagents"], 1)
        self.assertEqual(eff["concurrency"], 3)
        self.assertEqual(eff["total_capacity"], 3)
        # Looser explicit caps never loosen the derived small-host values.
        loose = {"default_subagents": 999, "subagent_soft_cap": 999,
                 "max_explicit_subagents": 999}
        eff2 = capacity.effective_capacity(loose, self.SMALL)
        self.assertEqual(eff2["total_capacity"], 4)
        self.assertEqual(eff2["default_subagents"], 2)

    def test_zero_semantics_per_key(self):
        # default=0 disables the auto default only.
        eff = capacity.effective_capacity({"default_subagents": 0},
                                          self.LARGE)
        self.assertEqual(eff["default_subagents"], 0)
        self.assertEqual(eff["total_capacity"], 120)
        # soft=0 disables automatic sizing (soft and default both 0).
        eff = capacity.effective_capacity({"subagent_soft_cap": 0},
                                          self.LARGE)
        self.assertEqual(eff["subagent_soft_cap"], 0)
        self.assertEqual(eff["default_subagents"], 0)
        self.assertEqual(eff["total_capacity"], 120)
        # max=0 means auto for max_explicit.
        eff = capacity.effective_capacity({"max_explicit_subagents": 0},
                                          self.LARGE)
        self.assertEqual(eff["max_explicit_subagents"], 120)
        self.assertEqual(eff["explicit"]["max_explicit_subagents"], 0)

    def test_bool_caps_are_never_ints(self):
        eff = capacity.effective_capacity(
            {"default_subagents": True, "subagent_soft_cap": False},
            self.LARGE)
        self.assertEqual(eff["explicit"]["default_subagents"], "auto")
        self.assertEqual(eff["explicit"]["subagent_soft_cap"], "auto")
        self.assertEqual(eff["default_subagents"], 60)

    def test_vendor_limit_tightens_concurrency_only(self):
        eff = capacity.effective_capacity({}, self.LARGE, vendor_limit=1,
                                          vendor_source="probe")
        self.assertEqual(eff["concurrency"], 1)
        self.assertEqual(eff["total_capacity"], 120)
        self.assertEqual(eff["default_subagents"], 60)
        # A looser vendor limit changes nothing and is not credited.
        eff = capacity.effective_capacity({}, self.LARGE, vendor_limit=999,
                                          vendor_source="documented")
        self.assertEqual(eff["concurrency"], 30)
        self.assertEqual(eff["sources"]["concurrency"], "inferred")
        # Non-positive / bool vendor limits are ignored.
        for bad in (0, -1, True, 1.5, "x"):
            eff = capacity.effective_capacity({}, self.LARGE,
                                              vendor_limit=bad)
            self.assertEqual(eff["concurrency"], 30, bad)


class CapacityCliTests(_HermeticBase):
    def _config_path(self):
        path = os.path.join(self.tmp, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"state_dir": self.tmp, "log_dir": self.tmp,
                       "jobs_dir": self.tmp}, fh)
        return path

    def _run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = server.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_capacity_cli_both_forms_exit0_json_keys(self):
        cfg_path = self._config_path()
        for argv in (["--capacity", "--config", cfg_path],
                     ["--config", cfg_path, "--capacity="]):
            rc, out, err = self._run_main(argv)
            self.assertEqual(rc, 0, (argv, err))
            data = json.loads(out)
            for key in ("resources", "derived", "effective", "explicit",
                        "vendor_limits", "reasons", "basis_note"):
                self.assertIn(key, data, argv)
            eff = data["effective"]
            for key in ("concurrency", "total_capacity",
                        "default_subagents", "subagent_soft_cap",
                        "max_explicit_subagents"):
                self.assertIsInstance(eff[key], int, (argv, key))
            self.assertGreaterEqual(eff["concurrency"], 1)
            self.assertGreaterEqual(eff["total_capacity"], 1)

    def test_capacity_cli_bad_value_exit2_no_traceback(self):
        rc, out, err = self._run_main(
            ["--capacity=foo", "--config", self._config_path()])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertNotIn("Traceback", err)


class DeepSeekWiringTests(_HermeticBase):
    def _fake_probe(self, models=("deepseek-probed-1", "deepseek-flash")):
        calls = {"n": 0}

        def fake(cfg=None, opener=None, now=None):
            calls["n"] += 1
            return list(models)

        return calls, fake

    def test_visible_catalog_dsh_merges_probed_and_local(self):
        calls, fake = self._fake_probe()
        with mock.patch.object(deepseek_models, "list_models", fake):
            cat = model_policy.visible_catalog({}, "dsh")
        self.assertIn("deepseek-probed-1", cat)
        self.assertIn("deepseek-flash", cat)
        self.assertEqual(cat, sorted(set(cat)))
        self.assertGreaterEqual(calls["n"], 1)

    def test_other_builders_never_call_deepseek_probe(self):
        calls, fake = self._fake_probe()
        with mock.patch.object(deepseek_models, "list_models", fake), \
                mock.patch.object(muse_worker, "list_models",
                                  lambda cfg=None, **k: []), \
                mock.patch.object(mimo_worker, "list_models",
                                  lambda cfg=None, **k: []), \
                mock.patch.object(codex_worker, "list_models",
                                  lambda cfg=None, **k: []):
            for provider in ("muse", "mimo", "codex"):
                model_policy.visible_catalog({}, provider)
        self.assertEqual(calls["n"], 0)

    def test_custom_endpoint_real_probe_not_allowed(self):
        # Real probe_allowed, clean env (no offline/CI/pytest gates), no
        # fake key in env: only the evil endpoint can deny it.
        self._scrub_env()
        evil = {"base_url": "https://evil.example.com"}
        self.assertFalse(deepseek_models.is_official_endpoint(evil))
        self.assertFalse(deepseek_models.probe_allowed(evil))
        self.assertEqual(deepseek_models.list_models(evil), [])

    def test_probed_only_model_infers_deepseek_official(self):
        calls, fake = self._fake_probe()
        with mock.patch.object(deepseek_models, "list_models", fake), \
                mock.patch.object(model_policy, "_muse_discovered",
                                  lambda cfg, m: False), \
                mock.patch.object(model_policy, "_mimo_discovered",
                                  lambda cfg, m: False), \
                mock.patch.object(model_policy, "_codex_discovered",
                                  lambda cfg, m: False):
            inferred = model_policy._infer_provider_optional(
                {}, "deepseek-probed-1")
            self.assertTrue(model_policy._dsh_discovered(
                {}, "deepseek-probed-1"))
            self.assertFalse(model_policy._dsh_discovered({}, "nope-model"))
        self.assertEqual(inferred, model_policy.DEFAULT_PROVIDER)
        self.assertGreaterEqual(calls["n"], 1)


class PriceFlowTests(_HermeticBase):
    def _usage_cost(self, cfg, cost_source="unknown", cost_known=False,
                    estimated=None, provider="muse", model=EMBER):
        usage = model_usage.ModelUsage(catalog_cfg=cfg)
        usage.add_execution({
            "role": "builder", "models": [model], "provider": provider,
            "tokens_in": 1000000, "tokens_out": 1000000,
            "total_tokens": 2000000, "cost_source": cost_source,
            "cost_known": cost_known, "estimated_cost_usd": estimated})
        finished = usage.finish()
        self.assertTrue(finished["models"])
        return next(iter(finished["models"].values()))

    def test_missing_fresh_changed_stale_across_all_surfaces(self):
        cfg = self.catalog_cfg()
        # --- missing file: unknown everywhere, never a silent 0.0 -------
        self.assertEqual(price_catalog.load_catalog(cfg).state, "missing")
        self.assertNotIn(EMBER, muse_worker._price_table(cfg))
        self.assertIsNone(spend.prices_for_model(EMBER, provider="muse",
                                                 cfg=cfg))
        self.assertIsNone(harness._catalog_prices_for(EMBER, cfg, "muse"))
        item = self._usage_cost(cfg)
        self.assertFalse(item["cost_known"])
        self.assertIsNone(item["estimated_cost_usd"])
        # --- fresh exact row prices muse-ember-1.1 (no special case) ----
        self.write_catalog(ROW1)
        self.assertEqual(price_catalog.load_catalog(cfg).state, "fresh")
        table = muse_worker._price_table(cfg)
        self.assertEqual(table[EMBER],
                         {"input": 1.5, "cache_hit": 0.15, "output": 6.0})
        row = spend.prices_for_model(EMBER, provider="muse", cfg=cfg)
        self.assertIsNotNone(row)
        self.assertEqual(row["miss"], 1.5)
        self.assertEqual(row["out"], 6.0)
        hrow = harness._catalog_prices_for(EMBER, cfg, "muse")
        self.assertIsNotNone(hrow)
        self.assertEqual(hrow["miss"], 1.5)
        item = self._usage_cost(cfg)
        self.assertTrue(item["cost_known"])
        self.assertAlmostEqual(item["estimated_cost_usd"], 7.5, places=6)
        # --- changed file reloads immediately (no cache reset) ----------
        self.write_catalog(ROW2)
        self.bump_mtime()
        self.assertEqual(muse_worker._price_table(cfg)[EMBER]["input"], 9.0)
        row = spend.prices_for_model(EMBER, provider="muse", cfg=cfg)
        self.assertEqual(row["miss"], 9.0)
        self.assertEqual(row["out"], 36.0)
        hrow = harness._catalog_prices_for(EMBER, cfg, "muse")
        self.assertEqual(hrow["miss"], 9.0)
        item = self._usage_cost(cfg)
        self.assertAlmostEqual(item["estimated_cost_usd"], 45.0, places=6)
        # --- stale file is never served ---------------------------------
        self.bump_mtime(age_seconds=100000)
        self.assertEqual(price_catalog.load_catalog(cfg).state, "stale")
        self.assertNotIn(EMBER, muse_worker._price_table(cfg))
        self.assertIsNone(spend.prices_for_model(EMBER, provider="muse",
                                                 cfg=cfg))
        self.assertIsNone(harness._catalog_prices_for(EMBER, cfg, "muse"))
        item = self._usage_cost(cfg)
        self.assertFalse(item["cost_known"])
        self.assertIsNone(item["estimated_cost_usd"])

    def test_no_prefix_derivation_from_ember_10(self):
        with open(self.catalog_path, "w", encoding="utf-8") as fh:
            json.dump({"meta": {"models": {"muse-ember-1.0": {
                "cost": {"input": 1.0, "cache_read": 0.1,
                         "output": 5.0}}}}}, fh)
        cfg = self.catalog_cfg()
        self.assertIsNone(spend.prices_for_model(EMBER, provider="muse",
                                                 cfg=cfg))
        self.assertIsNone(harness._catalog_prices_for(EMBER, cfg, "muse"))
        self.assertNotIn(EMBER, muse_worker._price_table(cfg))

    def test_native_zero_wins_over_token_repricing(self):
        self.write_catalog(ROW1)
        item = self._usage_cost(self.catalog_cfg(), cost_source="vendor",
                                cost_known=True, estimated=0.0)
        self.assertTrue(item["cost_known"])
        self.assertEqual(item["estimated_cost_usd"], 0.0)
        self.assertEqual(item["cost_source"], "vendor")

    def test_subscription_is_never_numeric_or_catalog_priced(self):
        self.write_catalog(ROW1)
        item = self._usage_cost(self.catalog_cfg(),
                                cost_source="subscription", cost_known=True,
                                estimated="subscription", provider="codex",
                                model="gpt-5-codex-mini")
        self.assertIsNone(item["estimated_cost_usd"])
        self.assertFalse(item["cost_known"])
        self.assertEqual(item["cost_source"], "subscription")
        self.assertIsNone(harness._catalog_prices_for(
            "gpt-5-codex-mini", self.catalog_cfg(), "codex"))


class UnknownUncappedTests(_HermeticBase):
    def test_uncapped_budget_never_blocks_unknown_cost(self):
        job = budget.JobBudget(max_cost_usd=None)
        self.assertFalse(job.cost_exceeded(None, False))
        self.assertFalse(job.cost_exceeded(0.0, False))
        capped = budget.JobBudget(max_cost_usd=1.0)
        self.assertTrue(capped.cost_exceeded(None, False))

    def test_builder_backup_default_cap_is_uncapped(self):
        settings = builder_backup._settings_from_cfg(
            {"backup_builder_model": "deepseek-flash"})
        self.assertIsNotNone(settings)
        self.assertIsNone(settings["max_cost_usd"])
        self.assertIsNone(builder_backup.effective_ceiling(
            None, cost_known=False))
        explicit = builder_backup._settings_from_cfg(
            {"backup_builder_model": "deepseek-flash",
             "backup_builder_max_cost_usd": 2.5})
        self.assertEqual(explicit["max_cost_usd"], 2.5)
        disabled = builder_backup._settings_from_cfg(
            {"backup_builder_model": "deepseek-flash",
             "backup_builder_max_cost_usd": 0})
        self.assertEqual(disabled["max_cost_usd"], 0.0)


class RefreshGateTests(_HermeticBase):
    PAYLOAD = {"deepseek": {"models": {"deepseek-flash": {
        "cost": {"input": 0.14, "cache_read": 0.014, "output": 0.28}}}}}

    def _state_cfg(self, **overrides):
        cfg = {"price_catalog_enabled": True,
               "price_catalog_ttl_seconds": 3600,
               "state_dir": os.path.join(self.tmp, "state")}
        cfg.update(overrides)
        return cfg

    def _recording_opener(self, calls, body=None):
        def opener(request, timeout=None):
            calls.append(request)
            if body is None:
                return io.BytesIO(
                    json.dumps(self.PAYLOAD).encode("utf-8"))
            return io.BytesIO(body)
        return opener

    def test_pytest_env_blocks_refresh_even_when_forced(self):
        self._scrub_env()
        os.environ["PYTEST_CURRENT_TEST"] = "test_x"
        os.environ["CREWFOREMAN_PRICE_CATALOG_REFRESH"] = "1"
        calls = []
        cat = price_catalog.load_catalog(
            cfg=self._state_cfg(),
            opener=self._recording_opener(calls))
        self.assertEqual(calls, [])
        self.assertEqual(cat.state, "missing")

    def test_explicit_path_blocks_refresh_even_when_cfg_true(self):
        self._scrub_env()
        calls = []
        cfg = self._state_cfg(
            price_catalog_auto_refresh=True,
            price_catalog_path=os.path.join(self.tmp, "pinned.json"))
        cat = price_catalog.load_catalog(
            cfg=cfg, opener=self._recording_opener(calls))
        self.assertEqual(calls, [])
        self.assertEqual(cat.state, "missing")

    def test_explicit_off_blocks_refresh(self):
        self._scrub_env()
        calls = []
        cfg = self._state_cfg(price_catalog_auto_refresh=False)
        cat = price_catalog.load_catalog(
            cfg=cfg, opener=self._recording_opener(calls))
        self.assertEqual(calls, [])
        self.assertEqual(cat.state, "missing")

    def test_clean_env_refreshes_once_then_throttles(self):
        self._scrub_env()
        calls = []
        opener = self._recording_opener(calls)
        cat = price_catalog.load_catalog(
            cfg=self._state_cfg(), opener=opener)
        self.assertEqual(len(calls), 1)
        self.assertEqual(cat.state, "fresh")
        self.assertIsNotNone(cat.lookup("deepseek", "deepseek-flash"))
        again = price_catalog.load_catalog(
            cfg=self._state_cfg(), opener=opener)
        self.assertEqual(len(calls), 1)
        self.assertEqual(again.state, "fresh")

    def test_typeerror_inside_opener_is_exactly_one_call(self):
        self._scrub_env()
        calls = []

        def opener(request, timeout=None):
            calls.append(request)
            raise TypeError("boom inside the opener")

        cat = price_catalog.load_catalog(
            cfg=self._state_cfg(), opener=opener)
        self.assertEqual(len(calls), 1)
        self.assertEqual(cat.state, "missing")


class CachedTokenPinTests(_HermeticBase):
    def test_estimate_cost_charges_input_and_cached_separately(self):
        # Limitation (documented, not fixture-proven): every in-repo muse
        # fixture emits cached_tokens=0 (tests/fixtures/muse/*.jsonl and
        # tests/muse_fakes.py), so whether muse `input_tokens` excludes
        # cached tokens cannot be distinguished from repo evidence. This
        # pins the current assumption: input and cached are charged
        # separately (input excludes cached); do not change the arithmetic
        # without a fixture carrying cached > 0.
        entry = {"input": 1.0, "cache_hit": 0.1, "output": 4.0}
        self.assertEqual(
            muse_worker._estimate_cost(entry, 1000, 200, 100),
            (0.00142, True))
        self.assertEqual(
            muse_worker._estimate_cost(None, 1000, 200, 100), (None, False))


if __name__ == "__main__":
    unittest.main()

