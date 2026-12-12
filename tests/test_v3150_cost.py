"""3.15.0 MiMo cost accounting: prices, reasoning, and the by_vendor split.

Stdlib unittest only; no network.  Every case is isolation-friendly (the
per-test hook wraps ``TestCase.run``) and only temp state is touched.
"""

import json
import unittest
from types import SimpleNamespace

from crewforeman_mcp import api, spend, status, waste_report
from crewforeman_mcp.model_usage import (
    ModelUsage, build_model_usage, by_vendor_of, label_for,
    _norm_prices, usage_cost_by_vendor)


def _cfg(**overrides):
    values = {
        "model_usage_max_models": 8,
        "model_prices": {},
        "reviewer_prices": {},
        "mimo_prices": {},
        # Hermetic: builtin-table math below must not read the developer's
        # local models.dev catalog (4.1.0 catalog-on paths are covered by
        # tests/test_v410_price_catalog.py).
        "price_catalog_enabled": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _exec(model, tokens_in=0, cache=0, out=0, reasoning=0, total=None,
          cache_write=0, **extra):
    if total is None:
        total = tokens_in + cache + cache_write + out + reasoning
    payload = {
        "role": "builder", "models": [model], "success": True,
        "tokens_in": tokens_in, "cache_read_tokens": cache,
        "cache_write_tokens": cache_write,
        "tokens_out": out, "reasoning_tokens": reasoning,
        "total_tokens": total, "cost_source": "mimo_events",
    }
    payload.update(extra)
    return payload


def _run(execs, cfg=None):
    return build_model_usage(execs, cfg=cfg or _cfg())


class MimoPriceMathTests(unittest.TestCase):
    """Exact USD math against the builtin MIMO_PRICES table."""

    def test_mimo_v26_pro_price_math(self):
        out = _run([_exec("xiaomi/mimo-v2.6-pro", tokens_in=1000, cache=500,
                          out=200)])
        label = label_for("xiaomi/mimo-v2.6-pro")
        row = out["models"][label]
        self.assertTrue(row["cost_known"])
        expected = round((1000 * 0.435 + 500 * 0.0036 + 200 * 0.87) / 1e6, 6)
        self.assertAlmostEqual(row["estimated_cost_usd"], expected, places=9)
        self.assertAlmostEqual(out["totals"]["estimated_cost_usd"], expected,
                               places=9)

    def test_mimo_v26_flash_price_math(self):
        out = _run([_exec("xiaomi/mimo-v2.6-flash", tokens_in=1000, cache=500,
                          out=200)])
        row = out["models"][label_for("xiaomi/mimo-v2.6-flash")]
        expected = round((1000 * 0.14 + 500 * 0.0036 + 200 * 0.28) / 1e6, 6)
        self.assertTrue(row["cost_known"])
        self.assertAlmostEqual(row["estimated_cost_usd"], expected, places=9)

    def test_loose_name_matching_finds_builtin(self):
        # Bare and provider-qualified spellings both resolve to MIMO_PRICES.
        for name in ("mimo-v2.6-pro", "xiaomi/mimo-v2.6-pro"):
            out = _run([_exec(name, tokens_in=1000)])
            row = out["models"][label_for(name)]
            self.assertAlmostEqual(row["estimated_cost_usd"],
                                   0.435 / 1e3, places=9)

    def test_mimo_events_cost_source_recorded(self):
        out = _run([_exec("xiaomi/mimo-v2.6-pro", tokens_in=10)])
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertEqual(row["cost_source"], "mimo_events")


class MimoConfigPriceTests(unittest.TestCase):
    """cfg mimo_prices overrides the builtin table per model."""

    OVERRIDE = {"input": 1.0, "cache_hit": 0.1, "output": 2.0}

    def test_mimo_prices_dict_override_wins(self):
        cfg = _cfg(mimo_prices={"mimo-v2.6-pro": dict(self.OVERRIDE)})
        out = _run([_exec("xiaomi/mimo-v2.6-pro", tokens_in=1000, cache=500,
                          out=200)], cfg=cfg)
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        expected = (1000 * 1.0 + 500 * 0.1 + 200 * 2.0) / 1e6
        self.assertAlmostEqual(row["estimated_cost_usd"], expected, places=9)

    def test_mimo_prices_json_string_override_wins(self):
        cfg = _cfg(mimo_prices=json.dumps(
            {"mimo-v2.6-pro": dict(self.OVERRIDE)}))
        out = _run([_exec("xiaomi/mimo-v2.6-pro", tokens_in=1000)], cfg=cfg)
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertAlmostEqual(row["estimated_cost_usd"], 1.0 / 1e3,
                               places=9)

    def test_mimo_prices_override_is_per_model_only(self):
        cfg = _cfg(mimo_prices={"mimo-v2.6-pro": dict(self.OVERRIDE)})
        out = _run([_exec("xiaomi/mimo-v2.6-flash", tokens_in=1000)], cfg=cfg)
        row = out["models"][label_for("xiaomi/mimo-v2.6-flash")]
        self.assertAlmostEqual(row["estimated_cost_usd"], 0.14 / 1e3,
                               places=9)

    def test_cache_hit_falls_back_to_input_when_absent(self):
        cfg = _cfg(mimo_prices={"mimo-v2.6-pro": {"input": 1.0, "output": 2.0}})
        out = _run([_exec("xiaomi/mimo-v2.6-pro", cache=1000)], cfg=cfg)
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertAlmostEqual(row["estimated_cost_usd"], 1.0 / 1e3,
                               places=9)

    def test_cache_hit_spelling_accepted(self):
        cfg = _cfg(mimo_prices={"mimo-v2.6-pro": {
            "input": 1.0, "cache_hit": 0.1, "output": 2.0}})
        out = _run([_exec("xiaomi/mimo-v2.6-pro", cache=1000)], cfg=cfg)
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertAlmostEqual(row["estimated_cost_usd"], 0.1 / 1e3,
                               places=9)

    def test_model_usage_constructor_accepts_mimo_prices(self):
        usage = ModelUsage(mimo_prices={"mimo-v2.6-pro": dict(self.OVERRIDE)})
        usage.add_execution(_exec("xiaomi/mimo-v2.6-pro", tokens_in=1000))
        row = usage.finish()["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertAlmostEqual(row["estimated_cost_usd"], 1.0 / 1e3,
                               places=9)


class UnknownModelTests(unittest.TestCase):
    """Unknown model: cost stays unknown — never zero, tokens still counted."""

    def test_unknown_model_is_never_zero(self):
        out = _run([_exec("acme/widget-9000", tokens_in=1000, cache=500,
                          out=200)])
        row = out["models"][label_for("acme/widget-9000")]
        self.assertFalse(row["cost_known"])
        self.assertIsNone(row["estimated_cost_usd"])
        self.assertNotEqual(row["estimated_cost_usd"], 0)
        self.assertEqual(row["tokens_in"], 1000)
        self.assertEqual(row["cache_read_tokens"], 500)
        self.assertEqual(row["tokens_out"], 200)
        self.assertEqual(row["total_tokens"], 1700)
        self.assertIsNone(out["totals"]["estimated_cost_usd"])
        self.assertFalse(out["totals"]["cost_known"])
        self.assertIn("acme/widget-9000", out["unpriced_models"])

    def test_supplied_cost_is_not_a_proxy_for_unpriced_mimo_model(self):
        execution = _exec("mimo-v9-unknown", tokens_in=10)
        execution["estimated_cost_usd"] = 42.0
        execution["cost_known"] = True
        out = _run([execution])
        row = out["models"][label_for("mimo-v9-unknown")]
        self.assertFalse(row["cost_known"])
        self.assertIsNone(row["estimated_cost_usd"])

    def test_partial_price_row_stays_unknown(self):
        # A partial row is ignored (it falls through), so a model priced only
        # by a broken row stays unknown rather than becoming zero.
        cfg = _cfg(mimo_prices={"mimo-v9-custom": {"input": 1.0}})
        out = _run([_exec("mimo-v9-custom", tokens_in=1000)], cfg=cfg)
        row = out["models"][label_for("mimo-v9-custom")]
        self.assertFalse(row["cost_known"])
        self.assertIsNone(row["estimated_cost_usd"])

    def test_unpriced_model_stays_unknown_even_with_tokens_present(self):
        # Tokens alone never price a model: no price row and no usable
        # supplied cost means cost_known stays False.
        execution = _exec("acme/widget-9000", tokens_in=1000, cache=500,
                          out=200, cost_source="unknown")
        out = _run([execution])
        row = out["models"][label_for("acme/widget-9000")]
        self.assertFalse(row["cost_known"])
        self.assertIsNone(row["estimated_cost_usd"])
        self.assertEqual(row["total_tokens"], 1700)
        self.assertIn("acme/widget-9000", out["unpriced_models"])

    def test_price_table_source_without_cost_stays_unknown(self):
        # price_table with no supplied cost and no price row proves nothing.
        execution = _exec("mimo-v9-unknown", tokens_in=10,
                          cost_source="price_table")
        out = _run([execution])
        row = out["models"][label_for("mimo-v9-unknown")]
        self.assertFalse(row["cost_known"])
        self.assertIsNone(row["estimated_cost_usd"])


class CostSourceProvenanceTests(unittest.TestCase):
    """The cost_source whitelist: vendor/price_table/mimo_events kept, the
    rest collapsed to "unknown"."""

    def test_whitelist_accepts_vendor_price_table_and_mimo_events(self):
        for source in ("vendor", "price_table", "mimo_events"):
            out = _run([_exec("xiaomi/mimo-v2.6-pro", tokens_in=10,
                              cost_source=source)])
            row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
            self.assertEqual(row["cost_source"], source)

    def test_unknown_and_bogus_sources_map_to_unknown(self):
        for source in ("unknown", "bogus-source", None):
            execution = _exec("xiaomi/mimo-v2.6-pro", tokens_in=10)
            if source is not None:
                execution["cost_source"] = source
            else:
                execution.pop("cost_source", None)
            out = _run([execution])
            row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
            self.assertEqual(row["cost_source"], "unknown")


class SuppliedCostTests(unittest.TestCase):
    """vendor/price_table supplied costs are used as-is, never re-priced."""

    def test_supplied_vendor_cost_is_honored_as_is(self):
        # The CLI's own part.cost sum wins over any token-based recomputation.
        supplied_cost = 0.008813859
        execution = _exec("xiaomi/mimo-v2.6-pro", tokens_in=1000, cache=500,
                          out=200, cost_source="vendor",
                          estimated_cost_usd=supplied_cost, cost_known=True)
        out = _run([execution])
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertEqual(row["cost_source"], "vendor")
        self.assertTrue(row["cost_known"])
        self.assertEqual(row["estimated_cost_usd"], round(supplied_cost, 6))
        token_price = (1000 * 0.435 + 500 * 0.0036 + 200 * 0.87) / 1e6
        self.assertNotAlmostEqual(row["estimated_cost_usd"], token_price,
                                  places=9)
        self.assertEqual(out["totals"]["estimated_cost_usd"],
                         round(supplied_cost, 6))

    def test_supplied_price_table_cost_is_not_double_priced(self):
        # The adapter already priced these tokens; do not run them through
        # the price table a second time.
        execution = _exec("xiaomi/mimo-v2.6-pro", tokens_in=1000, cache=500,
                          out=200, cost_source="price_table",
                          estimated_cost_usd=0.002, cost_known=True)
        out = _run([execution])
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertEqual(row["cost_source"], "price_table")
        self.assertTrue(row["cost_known"])
        self.assertEqual(row["estimated_cost_usd"], 0.002)

    def test_vendor_cost_wins_even_for_an_unpriced_model(self):
        # The CLI cost is ground truth: no price row is required to claim it.
        execution = _exec("mimo-v9-unknown", tokens_in=10,
                          cost_source="vendor", estimated_cost_usd=0.5,
                          cost_known=True)
        out = _run([execution])
        row = out["models"][label_for("mimo-v9-unknown")]
        self.assertTrue(row["cost_known"])
        self.assertEqual(row["estimated_cost_usd"], 0.5)
        self.assertNotIn("mimo-v9-unknown", out["unpriced_models"])

    def test_vendor_without_supplied_cost_falls_back_to_price_table(self):
        execution = _exec("xiaomi/mimo-v2.6-pro", tokens_in=1000,
                          cost_source="vendor")
        out = _run([execution])
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertTrue(row["cost_known"])
        self.assertAlmostEqual(row["estimated_cost_usd"], 0.435 / 1e3,
                               places=9)


class CacheWriteTokenTests(unittest.TestCase):
    """cache_write_tokens flows into rows and the by_vendor rollup."""

    def test_rows_and_by_vendor_carry_cache_write_tokens(self):
        out = _run([_exec("xiaomi/mimo-v2.6-pro", tokens_in=100, cache=50,
                          cache_write=25, out=10)])
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertEqual(row["cache_write_tokens"], 25)
        self.assertEqual(row["cache_read_tokens"], 50)
        bucket = out["by_vendor"]["Xiaomi (MiMo)"]
        self.assertEqual(bucket["cache_write_tokens"], 25)
        self.assertEqual(bucket["cache_read_tokens"], 50)

    def test_cache_write_tokens_accumulate_across_executions(self):
        out = _run([
            _exec("xiaomi/mimo-v2.6-pro", tokens_in=1, cache_write=5),
            _exec("xiaomi/mimo-v2.6-pro", tokens_in=1, cache_write=7),
        ])
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertEqual(row["cache_write_tokens"], 12)
        bucket = out["by_vendor"]["Xiaomi (MiMo)"]
        self.assertEqual(bucket["cache_write_tokens"], 12)

    def test_cache_write_tokens_default_to_zero_and_keep_old_keys(self):
        out = _run([_exec("xiaomi/mimo-v2.6-flash", tokens_in=10)])
        row = out["models"][label_for("xiaomi/mimo-v2.6-flash")]
        self.assertEqual(row["cache_write_tokens"], 0)
        self.assertEqual(row["tokens_in"], 10)
        self.assertEqual(row["total_tokens"], 10)
        bucket = out["by_vendor"]["Xiaomi (MiMo)"]
        self.assertEqual(bucket["cache_write_tokens"], 0)
        self.assertEqual(bucket["input_tokens"], 10)
        for key in ("input_tokens", "cache_read_tokens", "output_tokens",
                    "reasoning_tokens", "total_tokens", "cost", "cost_known",
                    "models"):
            self.assertIn(key, bucket)


class ReasoningTokenTests(unittest.TestCase):
    """Reasoning tokens bill at the output rate unless a price says so."""

    def test_reasoning_counts_into_output_cost(self):
        out = _run([_exec("xiaomi/mimo-v2.6-pro", tokens_in=1000, out=200,
                          reasoning=300)])
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertEqual(row["reasoning_tokens"], 300)
        expected = (1000 * 0.435 + 200 * 0.87 + 300 * 0.87) / 1e6
        self.assertAlmostEqual(row["estimated_cost_usd"], expected, places=9)

    def test_explicit_reasoning_price_is_used(self):
        cfg = _cfg(mimo_prices={"mimo-v2.6-pro": {
            "input": 1.0, "cache_hit": 0.1, "output": 2.0, "reasoning": 0.5}})
        out = _run([_exec("xiaomi/mimo-v2.6-pro", out=100, reasoning=100)],
                   cfg=cfg)
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        expected = (100 * 2.0 + 100 * 0.5) / 1e6
        self.assertAlmostEqual(row["estimated_cost_usd"], expected, places=9)

    def test_reasoning_flows_into_by_vendor(self):
        out = _run([_exec("xiaomi/mimo-v2.6-pro", tokens_in=10, out=20,
                          reasoning=30)])
        bucket = out["by_vendor"]["Xiaomi (MiMo)"]
        self.assertEqual(bucket["reasoning_tokens"], 30)
        self.assertEqual(bucket["output_tokens"], 20)
        self.assertEqual(bucket["total_tokens"], 60)


class ByVendorRollupTests(unittest.TestCase):
    """by_vendor rollup in the ledger/usage output."""

    def test_by_vendor_present_and_correct(self):
        out = _run([
            _exec("xiaomi/mimo-v2.6-pro", tokens_in=1000, cache=500, out=200),
            _exec("xiaomi/mimo-v2.6-flash", tokens_in=10, cache=5, out=2),
        ])
        by_vendor = out["by_vendor"]
        self.assertIn("Xiaomi (MiMo)", by_vendor)
        bucket = by_vendor["Xiaomi (MiMo)"]
        self.assertEqual(bucket["input_tokens"], 1010)
        self.assertEqual(bucket["cache_read_tokens"], 505)
        self.assertEqual(bucket["output_tokens"], 202)
        self.assertEqual(bucket["reasoning_tokens"], 0)
        self.assertEqual(bucket["total_tokens"], 1717)
        self.assertTrue(bucket["cost_known"])
        expected = round(((1000 * 0.435 + 500 * 0.0036 + 200 * 0.87)
                          + (10 * 0.14 + 5 * 0.0036 + 2 * 0.28)) / 1e6, 6)
        self.assertAlmostEqual(bucket["cost"], expected, places=9)
        self.assertEqual(sorted(bucket["models"]),
                         ["xiaomi/mimo-v2.6-flash", "xiaomi/mimo-v2.6-pro"])

    def test_by_vendor_separates_vendors_and_unknown_price(self):
        out = _run([
            _exec("xiaomi/mimo-v2.6-pro", tokens_in=100, out=50),
            _exec("acme/widget-9000", tokens_in=7, out=3),
        ])
        by_vendor = out["by_vendor"]
        self.assertIn("Xiaomi (MiMo)", by_vendor)
        self.assertIn("unknown", by_vendor)
        mimo = by_vendor["Xiaomi (MiMo)"]
        self.assertTrue(mimo["cost_known"])
        self.assertAlmostEqual(mimo["cost"], (100 * 0.435 + 50 * 0.87) / 1e6,
                               places=9)
        unknown = by_vendor["unknown"]
        self.assertFalse(unknown["cost_known"])
        self.assertIsNone(unknown["cost"])
        self.assertEqual(unknown["input_tokens"], 7)

    def test_by_vendor_of_helpers(self):
        out = _run([_exec("xiaomi/mimo-v2.6-flash", tokens_in=5)])
        self.assertEqual(by_vendor_of(out), out["by_vendor"])
        self.assertEqual(by_vendor_of(None), {})
        self.assertEqual(by_vendor_of("junk"), {})

    def test_mimo_row_attribution(self):
        out = _run([_exec("xiaomi/mimo-v2.6-pro", tokens_in=1)])
        row = out["models"][label_for("xiaomi/mimo-v2.6-pro")]
        self.assertEqual(row["provider"], "mimo")
        self.assertEqual(row["vendor"], "Xiaomi (MiMo)")


class MixedVendorLedgerTests(unittest.TestCase):
    """One mimo execution + one deepseek-like execution with unknown price."""

    def test_mixed_ledger_sums_correctly(self):
        out = _run([
            _exec("xiaomi/mimo-v2.6-pro", tokens_in=1000, cache=500, out=200),
            _exec("deepseek-official/deepseek-mystery", tokens_in=100,
                  cache=50, out=25, total=175),
        ])
        by_vendor = out["by_vendor"]
        self.assertIn("Xiaomi (MiMo)", by_vendor)
        self.assertIn("DeepSeek", by_vendor)
        mimo = by_vendor["Xiaomi (MiMo)"]
        deepseek = by_vendor["DeepSeek"]
        self.assertTrue(mimo["cost_known"])
        self.assertFalse(deepseek["cost_known"])
        self.assertIsNone(deepseek["cost"])
        self.assertEqual(mimo["total_tokens"] + deepseek["total_tokens"],
                         1700 + 175)
        self.assertEqual(mimo["input_tokens"], 1000)
        self.assertEqual(deepseek["input_tokens"], 100)
        # Any unpriced row makes the ledger total unknown — never a split.
        self.assertIsNone(out["totals"]["estimated_cost_usd"])
        self.assertFalse(out["totals"]["cost_known"])
        self.assertEqual(mimo["cost"],
                         out["models"][label_for(
                             "xiaomi/mimo-v2.6-pro")]["estimated_cost_usd"])

    def test_priced_deepseek_rows_keep_working(self):
        out = _run([_exec("deepseek-flash", tokens_in=1000000, out=0,
                          total=1000000, cost_source="session_logs")])
        row = out["models"][label_for("deepseek-flash")]
        self.assertTrue(row["cost_known"])
        self.assertAlmostEqual(row["estimated_cost_usd"], 0.15, places=9)
        self.assertAlmostEqual(out["by_vendor"]["DeepSeek"]["cost"], 0.15,
                               places=9)


class PayloadSurfaceTests(unittest.TestCase):
    """spend/waste/status payloads include by_vendor, old keys unchanged."""

    def _usage(self):
        return _run([_exec("xiaomi/mimo-v2.6-pro", tokens_in=100, out=50)])

    def test_spend_payload_includes_by_vendor(self):
        import os
        import tempfile
        usage = self._usage()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(daily_alert_usd=None, daily_limit_usd=None,
                       state_dir=os.path.join(tmp, "state"),
                       cost_reservation_ttl_seconds=900)
            state = spend.budget_state(cfg, model_usage=usage)
            self.assertEqual(state["by_vendor"], usage["by_vendor"])
            for key in ("spent_usd", "reserved_usd", "reserved_cost_known",
                        "effective_usd", "alert_usd", "limit_usd",
                        "alert_crossed", "limit_reached", "warning"):
                self.assertIn(key, state)
            plain = spend.budget_state(cfg)
            self.assertEqual(plain["by_vendor"], {})
            for key in ("spent_usd", "warning", "limit_reached"):
                self.assertIn(key, plain)

    def test_waste_payload_includes_by_vendor(self):
        usage = self._usage()
        parsed = waste_report.parse_waste(
            "Agents launched: 6\nUsed: 5\n", model_usage=usage)
        self.assertEqual(parsed["by_vendor"], usage["by_vendor"])
        self.assertEqual(parsed["agents_launched"], 6)
        self.assertEqual(parsed["agents_used"], 5)
        self.assertEqual(parsed["agents_discarded"], 1)
        self.assertAlmostEqual(parsed["waste_ratio"], 1.0 / 6.0)
        self.assertEqual(parsed["source"], "derived")
        self.assertEqual(parsed["present"], False)
        plain = waste_report.parse_waste("Agents launched: 6\n")
        self.assertEqual(plain["by_vendor"], {})

    def test_status_payload_includes_by_vendor(self):
        usage = self._usage()
        payload = status.usage_status(usage)
        self.assertEqual(payload["by_vendor"], usage["by_vendor"])
        self.assertEqual(payload["models"], usage["models"])
        self.assertEqual(payload["totals"], usage["totals"])
        self.assertIn("unpriced_models", payload)
        plain = status.usage_status(None)
        self.assertEqual(plain["by_vendor"], {})
        self.assertEqual(plain["models"], {})

    def test_run_record_shape_is_backward_compatible(self):
        # Non-MiMo paths keep every pre-existing key; by_vendor is additive.
        out = _run([_exec("deepseek-flash", tokens_in=10, total=10,
                          cost_source="session_logs")])
        for key in ("version", "max_models", "models", "__other__",
                    "unpriced_models", "unattributed_scores", "totals",
                    "by_vendor"):
            self.assertIn(key, out)
        row = out["models"][label_for("deepseek-flash")]
        for key in ("provider", "model", "vendor", "roles", "executions",
                    "tokens_in", "cache_read_tokens", "tokens_out",
                    "reasoning_tokens", "total_tokens", "estimated_cost_usd",
                    "cost_known", "cost_source", "scores", "wins", "losses"):
            self.assertIn(key, row)
        self.assertEqual(row["provider"], "deepseek-official")
        self.assertEqual(row["vendor"], "deepseek-official")
        self.assertIn("models", out["by_vendor"]["DeepSeek"])


class MiMoPriceTableSelectionTests(unittest.TestCase):
    """3.15.1 C.1 residual: execution pricing picks the vendor's table."""

    FLASH = (5000 * 0.14 + 2500 * 0.0036 + 2500 * 0.28) / 1e6  # ~$0.0014

    def test_mimo_flash_execution_priced_near_real_cost(self):
        out = _run([_exec("xiaomi/mimo-v2.6-flash", tokens_in=5000, cache=2500,
                          out=2500, total=10000)])
        row = out["models"][label_for("xiaomi/mimo-v2.6-flash")]
        self.assertTrue(row["cost_known"])
        self.assertAlmostEqual(row["estimated_cost_usd"], self.FLASH, places=6)
        self.assertGreater(row["estimated_cost_usd"], 0.00014)
        self.assertLess(row["estimated_cost_usd"], 0.014)

    def test_mimo_execution_never_priced_from_harness_table(self):
        # A HARNESS_PRICES row that would price this job at $0.65 must be
        # ignored entirely for a MiMo target (the ~450x C.1 bug).
        saved = api.HARNESS_PRICES
        try:
            api.HARNESS_PRICES = {
                "mimo-v2.6-flash": {"miss": 65.0, "hit": 65.0, "out": 65.0}}
            out = _run([_exec("xiaomi/mimo-v2.6-flash", tokens_in=5000,
                              cache=2500, out=2500, total=10000)])
        finally:
            api.HARNESS_PRICES = saved
        row = out["models"][label_for("xiaomi/mimo-v2.6-flash")]
        self.assertAlmostEqual(row["estimated_cost_usd"], self.FLASH, places=6)
        self.assertLess(row["estimated_cost_usd"], 0.065)

    def test_mimo_alias_model_stays_unpriced_not_harness_priced(self):
        # provider xiaomi with an alias name that WOULD match HARNESS_PRICES:
        # unpriced is correct, a DeepSeek rate is not.
        saved = api.HARNESS_PRICES
        try:
            api.HARNESS_PRICES = {
                "deepseek-flash": {"miss": 65.0, "hit": 65.0, "out": 65.0}}
            out = _run([_exec("xiaomi/deepseek-flash", tokens_in=10000,
                              total=10000, cost_source="mimo_events")])
        finally:
            api.HARNESS_PRICES = saved
        row = out["models"][label_for("xiaomi/deepseek-flash")]
        self.assertFalse(row["cost_known"])
        self.assertIsNone(row["estimated_cost_usd"])

    def test_deepseek_execution_never_priced_from_mimo_table(self):
        out = _run([_exec("deepseek/deepseek-v4-pro", tokens_in=1000000,
                          total=1000000, cost_source="session_logs")])
        row = out["models"][label_for("deepseek/deepseek-v4-pro")]
        self.assertAlmostEqual(row["estimated_cost_usd"], 0.66, places=6)


class JobsVendorSplitTests(unittest.TestCase):
    """3.15.1 A.3: usage_by_vendor / cost_by_vendor on job payloads."""

    def test_split_fields_derived_from_model_usage(self):
        from crewforeman_mcp import jobs
        usage = _run([
            _exec("xiaomi/mimo-v2.6-flash", tokens_in=5000, cache=2500,
                  out=2500, total=10000),
            _exec("deepseek-flash", tokens_in=1000000, out=0,
                  total=1000000, cost_source="session_logs"),
        ])
        usage_by, cost_by = jobs._vendor_split_fields({"model_usage": usage})
        mimo = usage_by["Xiaomi (MiMo)"]
        self.assertEqual(mimo["input_tokens"], 5000)
        self.assertEqual(mimo["cache_read_tokens"], 2500)
        self.assertEqual(mimo["output_tokens"], 2500)
        self.assertEqual(mimo["total_tokens"], 10000)
        deepseek = usage_by["DeepSeek"]
        self.assertEqual(deepseek["input_tokens"], 1000000)
        self.assertEqual(deepseek["output_tokens"], 0)
        self.assertAlmostEqual(
            cost_by["Xiaomi (MiMo)"],
            (5000 * 0.14 + 2500 * 0.0036 + 2500 * 0.28) / 1e6, places=6)
        self.assertAlmostEqual(cost_by["DeepSeek"], 0.15, places=6)
        self.assertAlmostEqual(
            cost_by["Xiaomi (MiMo)"] + cost_by["DeepSeek"],
            usage["totals"]["estimated_cost_usd"], places=4)

    def test_explicit_run_fields_win_over_derivation(self):
        from crewforeman_mcp import jobs
        usage = _run([_exec("xiaomi/mimo-v2.6-flash", tokens_in=5)])
        run = {"model_usage": usage,
               "usage_by_vendor": {"mimo": {"input": 10, "output": 2}},
               "cost_by_vendor": {"mimo": 0.5, "deepseek": 0.25}}
        usage_by, cost_by = jobs._vendor_split_fields(run)
        self.assertEqual(usage_by, {"mimo": {"input": 10, "output": 2}})
        self.assertEqual(cost_by, {"mimo": 0.5, "deepseek": 0.25})

    def test_old_record_without_split_yields_empty(self):
        from crewforeman_mcp import jobs
        usage_by, cost_by = jobs._vendor_split_fields({"run_id": "r1"})
        self.assertEqual(usage_by, {})
        self.assertEqual(cost_by, {})
        usage_by, cost_by = jobs._vendor_split_fields(None)
        self.assertEqual(usage_by, {})
        self.assertEqual(cost_by, {})

    def test_unknown_vendor_cost_is_none_not_zero(self):
        from crewforeman_mcp import jobs
        usage = _run([
            _exec("xiaomi/mimo-v2.6-flash", tokens_in=5),
            _exec("acme/widget-9000", tokens_in=7, out=3, total=10),
        ])
        _u, cost_by = jobs._vendor_split_fields({"model_usage": usage})
        self.assertIsNone(cost_by["unknown"])
        self.assertIsNotNone(cost_by["Xiaomi (MiMo)"])
        usage_by, _c = usage_cost_by_vendor(usage)
        self.assertEqual(usage_by["unknown"]["input_tokens"], 7)


class PriceRowShapeTests(unittest.TestCase):
    """MiMo input/cache_hit/output vs budget miss/hit/out: one conversion."""

    MIMO_ROW = {"input": 0.14, "cache_hit": 0.0036, "output": 0.28}
    BUDGET_ROW = {"miss": 0.15, "hit": 0.003, "out": 0.60}

    def test_mimo_shape_normalises_to_budget_keys(self):
        self.assertEqual(_norm_prices(self.MIMO_ROW, cache_default_to_input=True),
                         {"miss": 0.14, "hit": 0.0036, "out": 0.28})
        self.assertEqual(spend._budget_row(self.MIMO_ROW),
                         {"hit": 0.0036, "miss": 0.14, "out": 0.28})

    def test_budget_shape_round_trips(self):
        self.assertEqual(_norm_prices(self.BUDGET_ROW),
                         {"miss": 0.15, "hit": 0.003, "out": 0.60})
        self.assertEqual(spend._budget_row(self.BUDGET_ROW),
                         {"hit": 0.003, "miss": 0.15, "out": 0.60})

    def test_spend_and_model_usage_agree_on_conversion(self):
        rows = [self.MIMO_ROW, self.BUDGET_ROW,
                {"input": 1, "cache_read": 2, "output": 3}]
        for row in rows:
            normed = _norm_prices(row, cache_default_to_input=True)
            budget = spend._budget_row(row)
            self.assertEqual(budget["miss"], normed["miss"])
            self.assertEqual(budget["hit"], normed["hit"])
            self.assertEqual(budget["out"], normed["out"])

    def test_missing_or_invalid_rate_is_none_never_zero(self):
        self.assertIsNone(_norm_prices({"input": 0.14}))
        self.assertIsNone(_norm_prices({"output": 0.28}))
        self.assertIsNone(_norm_prices({"input": 0.14, "output": 0.28}))
        self.assertIsNone(_norm_prices({"input": "free", "output": 0.28,
                                        "cache_hit": 0}))
        self.assertIsNone(_norm_prices({"input": -1, "cache_hit": 0,
                                        "output": 0.28}))
        self.assertIsNone(_norm_prices(None))
        self.assertIsNone(spend._budget_row({"miss": 0.1}))
        self.assertIsNone(spend._budget_row({"miss": 0.1, "out": 0.2,
                                             "hit": "junk"}))
        self.assertIsNone(spend._budget_row({"input": -1, "cache_hit": 0,
                                             "output": 2}))
        self.assertIsNone(spend._budget_row(None))

    def test_missing_cache_rate_defaults_to_input_only_when_asked(self):
        self.assertIsNone(_norm_prices({"input": 0.14, "output": 0.28}))
        self.assertEqual(_norm_prices({"input": 0.14, "output": 0.28},
                                      cache_default_to_input=True),
                         {"miss": 0.14, "hit": 0.14, "out": 0.28})
        self.assertEqual(spend._budget_row({"input": 0.14, "output": 0.28}),
                         {"hit": 0.14, "miss": 0.14, "out": 0.28})


if __name__ == "__main__":
    unittest.main()
