"""R13: budget pricing accepts dict model_specs (x6-B1 hardening).

`_xcheck_unpack_exec` forwards bare dict entries as the fix-phase
``model_spec``; if such a dict ever reached ``budget.estimate_phase_cost``
(or ``LiveCostGuard`` via ``_prices_for``), the ``model in table`` lookup
raised ``TypeError: unhashable type: 'dict'`` outside the refusal contract.
Production call sites currently pass ``str`` models only, so this is
defense-in-depth: dicts price by their ``model`` name, nameless ones degrade
to graceful unknown (never $0, never an exception).
"""

import unittest

from crewforeman_mcp import budget as B

_ROW = {"hit": 1.0, "miss": 2.0, "out": 3.0}


class DictModelPricingTests(unittest.TestCase):
    def test_dict_with_known_model_prices(self):
        est = B.estimate_phase_cost(
            {"model": "mimo-flash"}, "crosscheck", 1, 600,
            prices={"mimo-flash": dict(_ROW)})
        self.assertTrue(est["cost_known"])
        self.assertIsInstance(est["cost_usd"], float)
        self.assertGreater(est["cost_usd"], 0.0)

    def test_dict_with_unknown_model_is_graceful(self):
        est = B.estimate_phase_cost(
            {"model": "no-such-model-xyz"}, "crosscheck", 1, 600,
            prices={"mimo-flash": dict(_ROW)})
        self.assertFalse(est["cost_known"])
        self.assertIsNone(est["cost_usd"])

    def test_dict_without_model_key_is_graceful(self):
        for target in ({"provider": "muse"}, {}, {"model": ""}):
            with self.subTest(target=target):
                est = B.estimate_phase_cost(
                    target, "crosscheck", 1, 600,
                    prices={"mimo-flash": dict(_ROW)})
                self.assertFalse(est["cost_known"])
                self.assertIsNone(est["cost_usd"])

    def test_prices_for_dict_direct(self):
        table, resolved = B._prices_for(
            {"model": "mimo-flash"}, {"mimo-flash": dict(_ROW)})
        self.assertEqual(table, _ROW)
        self.assertEqual(resolved, "mimo-flash")
        table, resolved = B._prices_for(
            {"other": 1}, {"mimo-flash": dict(_ROW)})
        self.assertIsNone(table)
        self.assertEqual(resolved, "unknown")

    def test_str_models_unchanged(self):
        known = B.estimate_phase_cost(
            "mimo-flash", "crosscheck", 1, 600,
            prices={"mimo-flash": dict(_ROW)})
        self.assertTrue(known["cost_known"])
        unknown = B.estimate_phase_cost(
            "no-such-model-xyz", "crosscheck", 1, 600,
            prices={"mimo-flash": dict(_ROW)})
        self.assertFalse(unknown["cost_known"])
        self.assertIsNone(unknown["cost_usd"])


if __name__ == "__main__":
    unittest.main()
