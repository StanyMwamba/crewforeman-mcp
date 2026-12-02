"""Codex as builder (2026-11-22 live failures).

1. Codex results carry estimated_cost_usd "subscription"; cost arithmetic
   crashed with "could not convert string to float: 'subscription'".
2. A failed codex exec was reported by its first stderr line, which is
   always the "Reading additional input from stdin..." banner.
"""
import unittest

from crewforeman_mcp import api, budget, codex_worker, harness


class SubscriptionCostTest(unittest.TestCase):
    def test_as_cost(self):
        self.assertEqual(harness._as_cost("subscription"), 0.0)
        self.assertEqual(harness._as_cost(" Subscription "), 0.0)
        self.assertEqual(harness._as_cost(1.25), 1.25)
        self.assertEqual(harness._as_cost("0.5"), 0.5)
        with self.assertRaises(ValueError):
            harness._as_cost("n/a")

    def test_fmt_cost_keeps_label(self):
        self.assertEqual(api.fmt_cost("subscription"), "subscription")
        self.assertEqual(api.fmt_cost(None), "n/a")

    def test_budget_ceiling_counts_subscription_as_zero(self):
        b = budget.JobBudget(max_cost_usd=1.0)
        self.assertFalse(b.cost_exceeded("subscription"))
        self.assertTrue(b.cost_exceeded(1.5))


class CodexErrorDetailTest(unittest.TestCase):
    def test_prefers_real_error_over_stdin_banner(self):
        err = ("Reading additional input from stdin...\n"
               "2026 ERROR codex_core::tools::router: error=collab spawn "
               "failed: agent thread limit reached\n")
        detail = codex_worker._codex_error_detail(err, 1)
        self.assertIn("agent thread limit reached", detail)
        self.assertNotIn("Reading additional input", detail)

    def test_banner_only_and_empty(self):
        self.assertEqual(codex_worker._codex_error_detail("", 2), "exit 2")
        self.assertIn("Reading additional input", codex_worker._codex_error_detail(
            "Reading additional input from stdin...", 3))


if __name__ == "__main__":
    unittest.main()
