"""Offline v4.1.0 models.dev price catalog tests (hermetic, no network)."""
import io
import json
import os
import stat
import tempfile
import time
import types
import unittest
from unittest import mock

from crewforeman_mcp import (codex_worker, mimo_worker, muse_worker,
                             model_policy, model_usage, price_catalog, server,
                             spend)
from crewforeman_mcp.config import Config


def base_payload():
    return {
        "deepseek": {"models": {"deepseek-flash": {"cost": {
            "input": 0.14, "cache_read": 0.014, "output": 0.28}}}},
        "meta": {"models": {
            "muse-spark-1.3": {"cost": {
                "input": 2.0, "cache_read": 0.2, "output": 6.0,
                "reasoning": 3.0}},
            "muse-ember-1.0": {"cost": {
                "input": 1.5, "cache_read": 0.15, "output": 5.0}},
        }},
        "xiaomi": {"models": {
            "mimo-v2.6-pro": {"cost": {
                "input": 9.0, "cache_read": 0.9, "output": 18.0}},
            "mimo-v2.6-flash": {"cost": {
                "input": 8.0, "cache_read": 0.8, "output": 16.0}},
        }},
        "openai": {"models": {"gpt-test-api": {"cost": {
            "input": 3.0, "cache_read": 0.3, "output": 12.0}}}},
    }


def _clear_discovery_caches():
    for mod in (mimo_worker, muse_worker, codex_worker):
        cache = getattr(mod, "_MODEL_LIST_CACHE", None)
        if isinstance(cache, dict):
            cache.clear()
    cache = getattr(model_policy, "_DSH_MODEL_LIST_CACHE", None)
    if isinstance(cache, dict):
        cache.clear()


class CatalogBase(unittest.TestCase):
    def setUp(self):
        _clear_discovery_caches()
        self.addCleanup(_clear_discovery_caches)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for key in ("CREWFOREMAN_PRICE_CATALOG_REFRESH",
                    "CREWFOREMAN_PRICE_CATALOG_PATH",
                    "CREWFOREMAN_PRICE_CATALOG_TTL_SECONDS",
                    "CREWFOREMAN_PRICE_CATALOG_ENABLED",
                    "CREWFOREMAN_STATE_DIR", "DSH_STATE_DIR",
                    "DEEPSEEK_MCP_STATE_DIR"):
            os.environ.pop(key, None)
        # Hermetic probe gates: no test here may reach the gated DeepSeek
        # model probe or any default-state cache write (the Config default
        # state_dir is the literal "~/DeepSeek-MCP/state", which would land
        # in ./~/DeepSeek-MCP/... inside the workspace tree). RefreshTests
        # clear CREWFOREMAN_OFFLINE explicitly for their fake openers.
        os.environ["CREWFOREMAN_OFFLINE"] = "1"
        os.environ["CREWFOREMAN_DEEPSEEK_MODELS_REFRESH"] = "0"
        # Point the mimocode fallback at an empty temp dir: never touch the
        # developer's real ~/.cache/mimocode.
        os.environ["XDG_CACHE_HOME"] = os.path.join(self.tmp, "xdg-cache")
        self.catalog_path = self.write_catalog(base_payload())

    def write_catalog(self, payload=None, text=None, name="models.json"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text if text is not None else json.dumps(payload))
        return path

    def dict_cfg(self, path=None, **kw):
        cfg = {"price_catalog_path": path or self.catalog_path,
               "price_catalog_enabled": True,
               "price_catalog_ttl_seconds": 3600,
               "deepseek_models_enabled": False,
               "state_dir": os.path.join(self.tmp, "state")}
        cfg.update(kw)
        return cfg

    def make_config(self, path=None, **kw):
        values = {"price_catalog_path": path or self.catalog_path,
                  "price_catalog_enabled": True,
                  "price_catalog_ttl_seconds": 3600,
                  "deepseek_models_enabled": False,
                  "state_dir": os.path.join(self.tmp, "state"),
                  "model_prices": {}, "mimo_prices": {}, "muse_prices": {},
                  "reviewer_prices": {}}
        values.update(kw)
        return Config(values)

    def load(self, cfg=None):
        return price_catalog.load_catalog(
            cfg if cfg is not None else self.dict_cfg())


class VendorMappingTests(CatalogBase):
    def test_exact_vendor_mapping(self):
        cat = self.load()
        self.assertEqual(cat.state, "fresh")
        deep = {"input": 0.14, "cache_read": 0.014, "output": 0.28}
        for provider in ("deepseek", "dsh", "deepseek-official"):
            self.assertEqual(cat.lookup(provider, "deepseek-flash"), deep)
        self.assertEqual(cat.lookup("deepseek", "deepseek/deepseek-flash"),
                         deep)
        spark = cat.lookup("muse", "muse-spark-1.3")
        self.assertEqual(spark["input"], 2.0)
        self.assertEqual(cat.lookup("meta", "muse-spark-1.3"), spark)
        self.assertEqual(cat.lookup("muse", "meta/muse-spark-1.3"), spark)
        pro = cat.lookup("mimo", "mimo-v2.6-pro")
        self.assertEqual(pro["input"], 9.0)
        self.assertEqual(cat.lookup("xiaomi", "mimo-v2.6-pro"), pro)
        self.assertEqual(cat.lookup("mimo", "xiaomi/mimo-v2.6-pro"), pro)
        self.assertEqual(cat.lookup("xiaomi", "xiaomi/mimo-v2.6-pro"), pro)
        self.assertEqual(cat.lookup("openai", "gpt-test-api")["output"], 12.0)
        self.assertEqual(
            cat.lookup("openai", "openai/gpt-test-api")["input"], 3.0)

    def test_codex_provider_lookup_none_but_openai_row_exists(self):
        cat = self.load()
        self.assertIsNone(cat.lookup("codex", "gpt-test-api"))
        self.assertIsNone(cat.lookup("codex", "openai/gpt-test-api"))
        self.assertIsNotNone(cat.lookup("openai", "gpt-test-api"))

    def test_missing_vendor_is_ambiguous(self):
        cat = self.load()
        self.assertIsNone(cat.lookup(None, "muse-spark-1.3"))
        self.assertIsNone(cat.lookup("", "muse-spark-1.3"))
        self.assertIsNone(cat.lookup("unknown", "muse-spark-1.3"))

    def test_ember_11_unknown_not_derived_from_ember_10(self):
        cat = self.load()
        self.assertIsNotNone(cat.lookup("muse", "muse-ember-1.0"))
        self.assertIsNone(cat.lookup("muse", "muse-ember-1.1"))
        self.assertIsNone(cat.lookup("meta", "muse-ember-1.1"))
        self.assertFalse(cat.status_for("muse", "muse-ember-1.1")["known"])

    def test_prefix_case_and_wrong_vendor_rejected(self):
        cat = self.load()
        for model in ("muse-ember", "muse-spark", "MUSE-SPARK-1.3",
                      "Muse-Spark-1.3", "muse-spark-1.3-extra",
                      "muse-spark-1"):
            self.assertIsNone(cat.lookup("muse", model), model)
        self.assertIsNone(cat.lookup("MUSE", "muse-spark-1.3"))
        self.assertIsNone(cat.lookup("deepseek", "deepseek-flas"))
        self.assertIsNone(cat.lookup("deepseek", "deepseek-flash-x"))
        self.assertIsNone(cat.lookup("muse", "xiaomi/mimo-v2.6-pro"))
        self.assertIsNone(cat.lookup("mimo", "meta/muse-spark-1.3"))
        self.assertIsNone(cat.lookup("deepseek", "muse-spark-1.3"))


class CatalogValidationTests(CatalogBase):
    def test_corrupt_nan_and_infinity_json(self):
        cases = {
            "corrupt": "{not json",
            "nan": '{"deepseek":{"models":{"deepseek-flash":{"cost":'
                   '{"input":NaN,"cache_read":0.1,"output":0.2}}}}}',
            "inf": '{"deepseek":{"models":{"deepseek-flash":{"cost":'
                   '{"input":Infinity,"cache_read":0.1,"output":0.2}}}}}',
            "neginf": '{"deepseek":{"models":{"deepseek-flash":{"cost":'
                      '{"input":-Infinity,"cache_read":0.1,"output":0.2}}}}}',
        }
        for name, text in cases.items():
            with self.subTest(name=name):
                path = self.write_catalog(text=text, name=name + ".json")
                cat = self.load(self.dict_cfg(path))
                self.assertEqual(cat.state, "corrupt")
                self.assertIsNone(cat.lookup("deepseek", "deepseek-flash"))

    def test_invalid_rows_rejected(self):
        def payload(cost):
            return {"deepseek": {"models": {"deepseek-flash": {"cost": cost}}}}
        cases = {
            "negative": {"input": -1.0, "cache_read": 0.1, "output": 0.2},
            "bool": {"input": True, "cache_read": 0.1, "output": 0.2},
            "string": {"input": "0.5", "cache_read": 0.1, "output": 0.2},
            "partial": {"input": 0.5, "output": 0.2},
            "partial_no_output": {"input": 0.5, "cache_read": 0.1},
            "bad_reasoning": {"input": 0.5, "cache_read": 0.1,
                              "output": 0.2, "reasoning": -1.0},
        }
        for name, cost in cases.items():
            with self.subTest(name=name):
                path = self.write_catalog(payload(cost), name=name + ".json")
                cat = self.load(self.dict_cfg(path))
                self.assertIsNone(cat.lookup("deepseek", "deepseek-flash"))
        with self.subTest(name="inf_float"):
            text = json.dumps(payload(
                {"input": float("inf"), "cache_read": 0.1, "output": 0.2}))
            path = self.write_catalog(text=text, name="inf.json")
            cat = self.load(self.dict_cfg(path))
            self.assertIsNone(cat.lookup("deepseek", "deepseek-flash"))

    def test_stale_not_served_and_fresh_served(self):
        cfg = self.dict_cfg(price_catalog_ttl_seconds=10)
        fresh = self.load(cfg)
        self.assertEqual(fresh.state, "fresh")
        self.assertIsNotNone(fresh.lookup("deepseek", "deepseek-flash"))
        old = time.time() - 1000
        os.utime(self.catalog_path, (old, old))
        stale = self.load(cfg)
        self.assertEqual(stale.state, "stale")
        self.assertIsNone(stale.lookup("deepseek", "deepseek-flash"))
        self.assertFalse(stale.status_for("deepseek", "deepseek-flash")["fresh"])

    def test_disabled_and_missing(self):
        disabled = self.load(self.dict_cfg(price_catalog_enabled=False))
        self.assertEqual(disabled.state, "disabled")
        self.assertIsNone(disabled.lookup("deepseek", "deepseek-flash"))
        missing = self.load(self.dict_cfg(
            os.path.join(self.tmp, "does-not-exist.json")))
        self.assertEqual(missing.state, "missing")
        self.assertIsNone(missing.lookup("deepseek", "deepseek-flash"))


class _FakeResponse:
    def __init__(self, body=b"", status=200):
        self._body = body
        self.status = status
        self._offset = 0

    def read(self, size=-1):
        if size is None or size < 0:
            chunk = self._body[self._offset:]
            self._offset = len(self._body)
            return chunk
        chunk = self._body[self._offset:self._offset + size]
        self._offset += len(chunk)
        return chunk


class RefreshTests(CatalogBase):
    def _state_cfg(self):
        return {"price_catalog_enabled": True,
                "price_catalog_ttl_seconds": 3600,
                "deepseek_models_enabled": False,
                "state_dir": os.path.join(self.tmp, "state")}

    def _cache_file(self):
        return os.path.join(self.tmp, "state", "price-catalog", "models.json")

    # Production _refresh_allowed blocks refresh under offline/CI/pytest
    # gates.  These tests use fake openers only, so scrub the gates for
    # the duration of the test (restored via patch.dict, as in
    # CatalogBase.setUp) instead of weakening the production gates.
    _GATE_ENV_VARS = ("CREWFOREMAN_OFFLINE", "CI", "PYTEST_CURRENT_TEST",
                      "CRE_OFFLINE")

    def _clear_refresh_gates(self):
        patch = mock.patch.dict(os.environ, {}, clear=False)
        patch.start()
        self.addCleanup(patch.stop)
        for key in self._GATE_ENV_VARS:
            os.environ.pop(key, None)

    def test_explicitly_off_opener_not_called(self):
        # Auto-refresh is on by default for real use (unset = None); this
        # pins the explicit opt-out: cfg False (and env off) never fetches.
        calls = []
        os.environ["CREWFOREMAN_PRICE_CATALOG_REFRESH"] = "0"

        def opener(request, timeout=None):
            calls.append(request)
            raise AssertionError("opener must not be called when disabled")

        cfg = dict(self._state_cfg(), price_catalog_auto_refresh=False)
        cat = price_catalog.load_catalog(cfg=cfg, opener=opener)
        self.assertEqual(calls, [])
        self.assertEqual(cat.state, "missing")
        self.assertFalse(os.path.exists(self._cache_file()))

    def test_enabled_valid_payload_atomic_private_cache(self):
        self._clear_refresh_gates()
        os.environ["CREWFOREMAN_PRICE_CATALOG_REFRESH"] = "1"
        seen = []

        def opener(request, timeout=None):
            seen.append(request)
            return io.BytesIO(json.dumps(base_payload()).encode("utf-8"))

        cat = price_catalog.load_catalog(cfg=self._state_cfg(), opener=opener)
        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(request.full_url, "https://models.dev/api.json")
        lowered = {str(k).lower() for k in (request.headers or {})}
        self.assertNotIn("authorization", lowered)
        cache = self._cache_file()
        self.assertTrue(os.path.exists(cache))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(cache).st_mode), 0o600)
        else:
            self.assertTrue(os.path.isfile(cache))
            with open(cache, "rb") as fh:
                self.assertEqual(json.loads(fh.read().decode("utf-8")), base_payload())
            leftovers = [
                name for name in os.listdir(os.path.dirname(cache))
                if name.startswith(".models-") and name.endswith(".tmp")
            ]
            self.assertEqual(leftovers, [])
        self.assertIsNotNone(cat.lookup("deepseek", "deepseek-flash"))
        os.environ.pop("CREWFOREMAN_PRICE_CATALOG_REFRESH", None)
        later = price_catalog.load_catalog(cfg=self._state_cfg())
        self.assertEqual(later.state, "fresh")
        self.assertEqual(later.lookup("mimo", "mimo-v2.6-pro")["input"], 9.0)

    def test_redirect_and_raising_openers_write_nothing(self):
        self._clear_refresh_gates()
        os.environ["CREWFOREMAN_PRICE_CATALOG_REFRESH"] = "1"
        calls = []

        def status_opener(request, timeout=None):
            calls.append(request)
            return _FakeResponse(b"redirect", status=302)

        cat = price_catalog.load_catalog(
            cfg=self._state_cfg(), opener=status_opener)
        # Opener must genuinely be reached (not blocked vacuously by
        # the offline/test gates cleared above).
        self.assertEqual(len(calls), 1)
        self.assertEqual(cat.state, "missing")
        self.assertFalse(os.path.exists(self._cache_file()))

        # Production throttles refresh to one attempt per 300s per
        # destination; reset it so the raising opener is genuinely reached.
        price_catalog.reset_cache()
        stamp = os.path.join(
            self.tmp, "state", "price-catalog", "refresh.attempt")
        if os.path.exists(stamp):
            os.unlink(stamp)

        def raising_opener(request, timeout=None):
            calls.append(request)
            raise RuntimeError("redirect rejected")

        cat = price_catalog.load_catalog(
            cfg=self._state_cfg(), opener=raising_opener)
        self.assertEqual(len(calls), 2)
        self.assertEqual(cat.state, "missing")
        self.assertFalse(os.path.exists(self._cache_file()))

    def _ember_payload(self):
        payload = base_payload()
        payload["meta"]["models"]["muse-ember-1.1"] = {"cost": {
            "input": 0.07, "cache_read": 0.002, "output": 0.35}}
        return payload

    def _padded_body(self, payload, target_len):
        padded = dict(payload)
        padded["pad"] = ""
        empty_body = json.dumps(padded).encode("utf-8")
        pad_len = target_len - len(empty_body)
        self.assertGreaterEqual(pad_len, 0)
        padded["pad"] = "a" * pad_len
        body = json.dumps(padded).encode("utf-8")
        self.assertEqual(len(body), target_len)
        return body

    def _write_private(self, payload, age_seconds):
        path = self._cache_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload))
        mtime = time.time() - age_seconds
        os.utime(path, (mtime, mtime))
        return path

    def _write_mimo(self, payload):
        path = os.path.join(os.environ["XDG_CACHE_HOME"],
                            "mimocode", "models.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload))
        return path

    def test_oversize_payload_rejected(self):
        self._clear_refresh_gates()
        os.environ.pop("CREWFOREMAN_PRICE_CATALOG_REFRESH", None)
        calls = []
        body = self._padded_body(self._ember_payload(),
                                 16 * 1024 * 1024 + 4096)
        self.assertGreater(len(body), 16 * 1024 * 1024)

        def opener(request, timeout=None):
            calls.append(request)
            return io.BytesIO(body)

        cat = price_catalog.load_catalog(cfg=self._state_cfg(), opener=opener)
        self.assertEqual(len(calls), 1)
        self.assertFalse(os.path.exists(self._cache_file()))
        self.assertIsNone(cat.lookup("muse", "muse-ember-1.1"))

    def test_large_valid_payload_refresh_and_worker_lookup(self):
        self._clear_refresh_gates()
        os.environ.pop("CREWFOREMAN_PRICE_CATALOG_REFRESH", None)
        body = self._padded_body(self._ember_payload(), 7 * 1024 * 1024)
        self.assertGreater(len(body), 5 * 1024 * 1024)
        self.assertLess(len(body), 16 * 1024 * 1024)
        cfg = dict(self._state_cfg(), price_catalog_ttl_seconds=2592000)
        calls = []

        def opener(request, timeout=None):
            calls.append(request)
            return io.BytesIO(body)

        cat = price_catalog.load_catalog(cfg=cfg, opener=opener)
        ember = {"input": 0.07, "cache_read": 0.002, "output": 0.35}
        self.assertEqual(len(calls), 1)
        self.assertTrue(os.path.exists(self._cache_file()))
        self.assertEqual(cat.lookup("muse", "muse-ember-1.1"), ember)
        self.assertEqual(cat.lookup("meta", "muse-ember-1.1"), ember)
        ns = types.SimpleNamespace(
            price_catalog_enabled=True, price_catalog_ttl_seconds=2592000,
            state_dir=os.path.join(self.tmp, "state"),
            mimo_prices={}, muse_prices={}, model_prices={})
        table = muse_worker._price_table(ns)
        self.assertEqual(table["muse-ember-1.1"]["input"], 0.07)
        self.assertEqual(table["muse-ember-1.1"]["cache_hit"], 0.002)
        self.assertEqual(table["muse-ember-1.1"]["output"], 0.35)
        self.assertEqual(len(calls), 1)

    def test_stale_private_plus_fresh_local_refreshes(self):
        self._clear_refresh_gates()
        os.environ.pop("CREWFOREMAN_PRICE_CATALOG_REFRESH", None)
        self._write_private(base_payload(), 2 * 86400)
        self._write_mimo(base_payload())
        cfg = dict(self._state_cfg(), price_catalog_ttl_seconds=2592000)
        calls = []

        def opener(request, timeout=None):
            calls.append(request)
            return io.BytesIO(json.dumps(self._ember_payload()).encode("utf-8"))

        cat = price_catalog.load_catalog(cfg=cfg, opener=opener)
        ember = {"input": 0.07, "cache_read": 0.002, "output": 0.35}
        self.assertEqual(len(calls), 1)
        self.assertEqual(cat.lookup("muse", "muse-ember-1.1"), ember)
        with open(self._cache_file(), encoding="utf-8") as fh:
            cached = json.load(fh)
        self.assertEqual(
            cached["meta"]["models"]["muse-ember-1.1"]["cost"], ember)

    def test_repeated_same_day_calls_avoid_downloads(self):
        self._clear_refresh_gates()
        os.environ.pop("CREWFOREMAN_PRICE_CATALOG_REFRESH", None)
        cfg = dict(self._state_cfg(), price_catalog_ttl_seconds=2592000)
        calls = []

        def opener(request, timeout=None):
            calls.append(request)
            return io.BytesIO(json.dumps(self._ember_payload()).encode("utf-8"))

        ember = {"input": 0.07, "cache_read": 0.002, "output": 0.35}
        cat = price_catalog.load_catalog(cfg=cfg, opener=opener)
        self.assertEqual(len(calls), 1)
        self.assertEqual(cat.lookup("muse", "muse-ember-1.1"), ember)
        price_catalog.reset_cache()
        stamp = os.path.join(
            self.tmp, "state", "price-catalog", "refresh.attempt")
        if os.path.exists(stamp):
            os.unlink(stamp)
        cat = price_catalog.load_catalog(cfg=cfg, opener=opener)
        self.assertEqual(len(calls), 1)
        self.assertEqual(cat.lookup("muse", "muse-ember-1.1"), ember)
        cat = price_catalog.load_catalog(cfg=cfg, opener=opener)
        self.assertEqual(len(calls), 1)
        self.assertEqual(cat.lookup("muse", "muse-ember-1.1"), ember)

    def test_shorter_ttl_triggers_refresh(self):
        self._clear_refresh_gates()
        os.environ.pop("CREWFOREMAN_PRICE_CATALOG_REFRESH", None)
        self._write_private(base_payload(), 7200)
        cfg = dict(self._state_cfg(), price_catalog_ttl_seconds=3600)
        calls = []

        def opener(request, timeout=None):
            calls.append(request)
            return io.BytesIO(json.dumps(self._ember_payload()).encode("utf-8"))

        cat = price_catalog.load_catalog(cfg=cfg, opener=opener)
        ember = {"input": 0.07, "cache_read": 0.002, "output": 0.35}
        self.assertEqual(len(calls), 1)
        self.assertEqual(cat.lookup("muse", "muse-ember-1.1"), ember)

    def test_failed_refresh_keeps_30d_validity_and_throttles(self):
        self._clear_refresh_gates()
        os.environ.pop("CREWFOREMAN_PRICE_CATALOG_REFRESH", None)
        self._write_private(base_payload(), 2 * 86400)
        cfg = dict(self._state_cfg(), price_catalog_ttl_seconds=2592000)
        calls = []

        def opener(request, timeout=None):
            calls.append(request)
            raise RuntimeError("refresh failed")

        deep = {"input": 0.14, "cache_read": 0.014, "output": 0.28}
        cat = price_catalog.load_catalog(cfg=cfg, opener=opener)
        self.assertEqual(len(calls), 1)
        self.assertEqual(cat.state, "fresh")
        self.assertEqual(cat.lookup("deepseek", "deepseek-flash"), deep)
        cat = price_catalog.load_catalog(cfg=cfg, opener=opener)
        self.assertEqual(len(calls), 1)
        self.assertEqual(cat.state, "fresh")
        self.assertEqual(cat.lookup("deepseek", "deepseek-flash"), deep)


class PrecedenceTests(CatalogBase):
    def test_mimo_worker_catalog_beats_fallback_and_operator_beats_catalog(self):
        table = mimo_worker._price_table(self.make_config())
        self.assertEqual(table["mimo-v2.6-pro"],
                         {"input": 9.0, "cache_hit": 0.9, "output": 18.0})
        cfg = self.make_config(mimo_prices={"mimo-v2.6-pro": {
            "input": 7.0, "cache_hit": 0.7, "output": 14.0}})
        table = mimo_worker._price_table(cfg)
        self.assertEqual(table["mimo-v2.6-pro"]["input"], 7.0)
        self.assertEqual(table["mimo-v2.6-pro"]["cache_hit"], 0.7)

    def test_muse_worker_catalog_beats_fallback_and_operator_beats_catalog(self):
        table = muse_worker._price_table(self.make_config())
        self.assertEqual(table["muse-spark-1.3"]["input"], 2.0)
        self.assertEqual(table["muse-spark-1.3"]["cache_hit"], 0.2)
        self.assertEqual(table["muse-spark-1.3"]["output"], 6.0)
        cfg = self.make_config(muse_prices={"muse-spark-1.3": {
            "input": 4.0, "cache_hit": 0.4, "output": 8.0}})
        table = muse_worker._price_table(cfg)
        self.assertEqual(table["muse-spark-1.3"]["input"], 4.0)

    def test_muse_worker_ember_11_unknown_without_override(self):
        table = muse_worker._price_table(self.make_config())
        self.assertNotIn("muse-ember-1.1", table)
        self.assertIn("muse-ember-1.0", table)
        cfg = self.make_config(muse_prices={"muse-ember-1.1": {
            "input": 1.1, "cache_hit": 0.11, "output": 2.2}})
        self.assertEqual(
            muse_worker._price_table(cfg)["muse-ember-1.1"]["input"], 1.1)

    def test_spend_prices_catalog_and_operator(self):
        cfg = self.make_config()
        self.assertEqual(
            spend.prices_for_model("mimo-v2.6-pro", provider="mimo", cfg=cfg),
            {"miss": 9.0, "hit": 0.9, "out": 18.0})
        self.assertEqual(
            spend.prices_for_model("muse-spark-1.3", provider="muse", cfg=cfg),
            {"miss": 2.0, "hit": 0.2, "out": 6.0})
        cfg_op = self.make_config(mimo_prices={"mimo-v2.6-pro": {
            "input": 7.0, "cache_hit": 0.7, "output": 14.0}})
        self.assertEqual(
            spend.prices_for_model("mimo-v2.6-pro", provider="mimo",
                                   cfg=cfg_op)["miss"], 7.0)
        ns = types.SimpleNamespace(
            price_catalog_path=self.catalog_path,
            price_catalog_enabled=True, price_catalog_ttl_seconds=3600,
            state_dir=os.path.join(self.tmp, "state"),
            mimo_prices={"mimo-v2.6-pro": {
                "input": 5.0, "cache_hit": 0.5, "output": 10.0}},
            muse_prices={}, model_prices={})
        self.assertEqual(
            spend.prices_for_model("mimo-v2.6-pro", provider="mimo",
                                   cfg=ns)["miss"], 5.0)
        self.assertEqual(mimo_worker._price_table(ns)["mimo-v2.6-pro"]["input"],
                         5.0)
        # Codex subscription never uses the openai API row; openai API does.
        self.assertIsNone(spend.prices_for_model(
            "gpt-test-api", provider="codex", cfg=cfg))
        self.assertEqual(spend.prices_for_model(
            "gpt-test-api", provider="openai", cfg=cfg)["miss"], 3.0)

    def test_spend_estimate_unknown_fails_closed(self):
        cfg = self.make_config()
        est = spend.estimate_phase_cost(
            "muse-ember-1.1", "builder", provider="muse", cfg=cfg)
        self.assertFalse(est["cost_known"])
        self.assertIsNone(est["cost_usd"])
        est = spend.estimate_phase_cost(
            "mimo-nope-9", "builder", provider="mimo", cfg=cfg)
        self.assertFalse(est["cost_known"])
        self.assertIsNone(est["cost_usd"])


class ModelUsageCatalogTests(CatalogBase):
    def _row(self, aggregate, model_suffix):
        for row in aggregate["models"].values():
            if row["model"].endswith(model_suffix):
                return row
        self.fail("no row for %s in %r" % (model_suffix, aggregate["models"]))

    def test_catalog_prices_muse_execution(self):
        agg = model_usage.build_model_usage([{
            "model": "muse-spark-1.3", "provider": "muse",
            "cost_source": "unknown", "tokens_in": 500000,
            "cache_read_tokens": 1000000, "tokens_out": 100000,
        }], cfg=self.make_config())
        row = self._row(agg, "muse-spark-1.3")
        self.assertTrue(row["cost_known"])
        self.assertAlmostEqual(row["estimated_cost_usd"], 1.8, places=6)

    def test_catalog_prices_mimo_execution(self):
        agg = model_usage.build_model_usage([{
            "model": "xiaomi/mimo-v2.6-pro", "provider": "mimo",
            "cost_source": "unknown", "tokens_in": 1000000,
            "cache_read_tokens": 0, "tokens_out": 500000,
        }], cfg=self.make_config())
        row = self._row(agg, "mimo-v2.6-pro")
        self.assertTrue(row["cost_known"])
        self.assertAlmostEqual(row["estimated_cost_usd"], 18.0, places=6)

    def test_vendor_native_cost_not_repriced(self):
        agg = model_usage.build_model_usage([{
            "model": "muse-spark-1.3", "provider": "muse",
            "cost_source": "vendor", "estimated_cost_usd": 0.123,
            "cost_known": True, "tokens_in": 1000000,
            "cache_read_tokens": 1000000, "tokens_out": 1000000,
        }], cfg=self.make_config())
        row = self._row(agg, "muse-spark-1.3")
        self.assertTrue(row["cost_known"])
        self.assertAlmostEqual(row["estimated_cost_usd"], 0.123, places=6)

    def test_model_usage_constructor_catalog_cfg_and_ember_unknown(self):
        usage = model_usage.ModelUsage(
            prices={}, mimo_prices={}, catalog_cfg=self.make_config())
        usage.add_execution({
            "model": "muse-ember-1.1", "provider": "muse",
            "tokens_in": 100000, "tokens_out": 10000})
        agg = usage.finish()
        row = self._row(agg, "muse-ember-1.1")
        self.assertFalse(row["cost_known"])
        self.assertIsNone(row["estimated_cost_usd"])


class CliTests(CatalogBase):
    def _config_file(self):
        path = os.path.join(self.tmp, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"price_catalog_path": self.catalog_path,
                       "price_catalog_ttl_seconds": 3600,
                       "price_catalog_enabled": True,
                       "state_dir": os.path.join(self.tmp, "state")}, fh)
        return path

    def test_parse_argv_list_prices(self):
        parsed = server._parse_argv(["--list-prices", "muse"])
        self.assertEqual(parsed[-1], "muse")
        parsed = server._parse_argv(["--list-prices=mimo"])
        self.assertEqual(parsed[-1], "mimo")
        with self.assertRaises(RuntimeError):
            server._parse_argv(["--list-prices"])

    def test_main_list_prices_and_list_models(self):
        cfg_file = self._config_file()
        discovered = ["muse-spark-1.3", "muse-ember-1.1"]
        with mock.patch.object(muse_worker, "list_models",
                               return_value=discovered):
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                rc = server.main(["--config", cfg_file,
                                  "--list-prices", "muse"])
            self.assertEqual(rc, 0)
            lines = {}
            for line in out.getvalue().splitlines():
                parts = line.split("\t")
                self.assertEqual(len(parts), 4, line)
                lines[parts[0]] = parts
            self.assertEqual(lines["muse-spark-1.3"][1], "catalog")
            self.assertEqual(lines["muse-spark-1.3"][2], "fresh")
            self.assertIn("input=2", lines["muse-spark-1.3"][3])
            self.assertEqual(lines["muse-ember-1.1"][1], "unknown")
            self.assertIn("unknown", out.getvalue())
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                rc = server.main(["--config", cfg_file,
                                  "--list-models", "muse"])
            self.assertEqual(rc, 0)
            bare = out.getvalue().splitlines()
            self.assertTrue(bare)
            for line in bare:
                self.assertEqual(line, line.strip())
                self.assertNotIn("\t", line)
            self.assertIn("muse-spark-1.3", bare)
            self.assertIn("muse-ember-1.1", bare)

    def test_list_price_lines_helper(self):
        with mock.patch.object(muse_worker, "list_models",
                               return_value=["muse-spark-1.3"]):
            lines = server._list_price_lines(self.make_config(), "muse")
        by_model = {line.split("\t")[0]: line for line in lines}
        self.assertIn("catalog", by_model["muse-spark-1.3"])
        self.assertIn("fresh", by_model["muse-spark-1.3"])
        self.assertIn("unknown", by_model["muse-ember-1.1"])


class DiscoveryGuardTests(CatalogBase):
    def _fake_proc(self, stdout=""):
        proc = mock.MagicMock()
        proc.stdout = stdout
        proc.stderr = ""
        proc.returncode = 0
        return proc

    def test_mimo_discovery_argv_is_models_pure(self):
        with mock.patch("crewforeman_mcp.mimo_worker.subprocess.run",
                        return_value=self._fake_proc("mimo-v9\n")) as run:
            mods = mimo_worker.list_models({}, mimo_bin="mimo-p6")
        self.assertEqual(mods, ["mimo-v9"])
        self.assertEqual(run.call_args[0][0], ["mimo-p6", "models", "--pure"])

    def test_muse_discovery_argv_is_exec_list_models(self):
        with mock.patch("crewforeman_mcp.muse_worker.subprocess.run",
                        return_value=self._fake_proc("muse-spark-9.9\n")) as run:
            mods = muse_worker.list_models({}, muse_bin="muse-p6")
        self.assertIn("muse-spark-9.9", mods)
        self.assertEqual(run.call_args[0][0],
                         ["muse-p6", "exec", "--list-models"])

    def test_codex_discovery_reads_cache_file_without_subprocess(self):
        home = os.path.join(self.tmp, "codex-home")
        os.makedirs(home)
        with open(os.path.join(home, "models_cache.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"models": [{"slug": "gpt-p6-1",
                                   "visibility": "list"}]}, fh)
        with mock.patch("crewforeman_mcp.codex_worker.subprocess.run",
                        side_effect=AssertionError("must not spawn")):
            mods = codex_worker.list_models({"codex_home": home})
        self.assertEqual(mods, ["gpt-p6-1"])

    def test_no_models_list_format_or_dsh_subprocess_in_sources(self):
        root = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "crewforeman_mcp")
        joined = ""
        for name in sorted(os.listdir(root)):
            if name.endswith(".py"):
                with open(os.path.join(root, name), encoding="utf-8") as fh:
                    joined += fh.read() + "\n"
        self.assertNotIn("models list --format", joined)
        self.assertFalse(hasattr(model_policy, "subprocess"))


if __name__ == "__main__":
    unittest.main()
