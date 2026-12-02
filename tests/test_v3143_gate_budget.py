"""Gate budget regression: the connector's own suite must fit the default.

Revision round 2: the reviewer's deterministic gate killed the 2205-test
connector suite at the 300 s default (exit -15, tests=0).  A budget that sits
inside the suite's normal run time makes the gate non-deterministic: the next
run under load fails again.  These tests pin the default headroom and prove
``run_gate`` hands that whole budget to the test check.
"""

import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from crewforeman_mcp import config, gate

# The suite has taken 230-300 s on this host.  900 s keeps >3x headroom while
# still bounding a hung test run, and every explicit config value still wins.
MINIMUM_DEFAULT_SECONDS = 900.0


def _ok_check(name="tests"):
    return {
        "name": name, "status": "ok", "command": ["python"], "exit_code": 0,
        "seconds": 0.01, "tests": 1, "failures": 0, "errors": 0,
        "output_digest": "", "output_tail": "", "tree_changed": False,
        "timed_out": False, "findings": [],
    }


class GateBudgetDefaultsTests(unittest.TestCase):
    def test_default_gate_and_reviewer_budgets_have_headroom(self):
        self.assertGreaterEqual(
            config.DEFAULTS["gate_timeout_seconds"],
            MINIMUM_DEFAULT_SECONDS)
        self.assertGreaterEqual(
            config.DEFAULTS["review_test_timeout_seconds"],
            MINIMUM_DEFAULT_SECONDS)
        self.assertEqual(gate.DEFAULT_TOTAL_SECONDS,
                         config.DEFAULTS["gate_timeout_seconds"])

    def test_env_override_still_wins(self):
        cfg = config.load_config(
            config_path=None, include_file=False,
            env={"DSH_GATE_TIMEOUT_SECONDS": "45"})
        self.assertEqual(cfg.gate_timeout_seconds, 45.0)


class GateBudgetWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = self.tmp.name
        self.state = os.path.join(self.ws, "state")

    def _run_gate(self, **cfg_overrides):
        # Deterministic, platform-independent baseline: a synthetic snapshot
        # diff is enough to make this a product change, and it avoids relying
        # on the temp-directory scanner (Windows may exclude its TEMP root).
        before = {"pkg/mod.py": "before"}
        values = {
            "gate_enabled": True,
            "gate_max_output_chars": 4000,
            "state_dir": self.state,
        }
        values.update(cfg_overrides)
        cfg = SimpleNamespace(**values)
        captured = {}

        def fake_tests(_cfg, _workspace, _run, deadline):
            captured["remaining"] = deadline - time.monotonic()
            return _ok_check()

        with mock.patch.object(
                gate, "_snapshot", return_value={"pkg/mod.py": "after"}), \
                mock.patch.object(gate, "_secret_check",
                                  return_value=_ok_check("secrets")), \
                mock.patch.object(gate, "_lint_check",
                                  return_value=_ok_check("lint")), \
                mock.patch.object(gate, "_tests_check",
                                  side_effect=fake_tests):
            result = gate.run_gate(cfg, self.ws, {}, before=before)
        self.assertEqual(result["verdict"], "passed", result)
        return captured["remaining"]

    def test_gate_tests_check_gets_the_whole_default_budget(self):
        remaining = self._run_gate()
        self.assertGreaterEqual(remaining, MINIMUM_DEFAULT_SECONDS - 10.0)

    def test_explicit_gate_budget_is_not_enlarged(self):
        remaining = self._run_gate(gate_timeout_seconds=45.0)
        self.assertGreater(remaining, 30.0)
        self.assertLessEqual(remaining, 45.0 + 1e-9)


class CrosscheckGateTests(unittest.TestCase):
    """A crosscheck round must re-verify tests even with no product diff.

    Crosscheck fix rounds can be evidence-only (CROSSCHECK.json and reports
    live outside the repo), so there is no product diff for the gate to see.
    Taking the no-product shortcut there dropped the tests condition and
    capped the crosscheck score at 8.00 (reason ``tests_skipped``).
    """

    def _run(self, phase):
        with tempfile.TemporaryDirectory() as root:
            # A synthetic, platform-independent snapshot: Windows may exclude
            # its TEMP root from the tree scanner, and the point here is the
            # gate policy, not the scanner.
            before = {"app.py": "same"}
            cfg = SimpleNamespace(
                gate_enabled=True,
                gate_secret_scan=True,
                gate_timeout_seconds=900.0,
                gate_no_product_mode="skip",
            )
            test_calls = []

            def fake_tests(*_args):
                test_calls.append(1)
                return _ok_check()

            with mock.patch.object(
                    gate, "_snapshot", return_value=dict(before)), \
                    mock.patch.object(
                        gate, "_secret_check",
                        return_value=_ok_check("secrets")), \
                    mock.patch.object(gate, "_lint_check",
                                      return_value=_ok_check("lint")), \
                    mock.patch.object(gate, "_tests_check",
                                      side_effect=fake_tests):
                result = gate.run_gate(cfg, root, {}, before=before,
                                       phase=phase)
            return result, test_calls

    def test_crosscheck_phase_runs_tests_without_product_diff(self):
        result, test_calls = self._run("crosscheck")
        self.assertEqual(test_calls, [1])
        self.assertEqual(result["verdict"], "passed", result)
        by_name = {check["name"]: check for check in result["checks"]}
        self.assertEqual(by_name["tests"]["status"], "ok")

    def test_pre_review_phase_keeps_the_no_product_shortcut(self):
        result, test_calls = self._run("pre_review")
        self.assertEqual(test_calls, [])
        self.assertEqual(result["verdict"], "skipped")
        self.assertEqual(result["skip_reason"], "no_product_code_change")


class RetrySleepBudgetTests(unittest.TestCase):
    """The suite caps real retry backoff so it fits the gate on slow hosts."""

    def test_real_retry_backoff_is_capped_but_policy_and_injected_sleeper_are_not(self):
        from crewforeman_mcp import health

        policy = health.RetryPolicy("reviewer")
        started = time.monotonic()
        policy.sleep(5.0)
        self.assertLess(time.monotonic() - started, 0.5,
                        "the test-only retry sleep cap is not active")
        # The backoff *policy* still reports the real delay; only the waiting
        # in tests is compressed.
        self.assertGreaterEqual(policy.delay(1), 1.0)

        slept = []
        injected = health.RetryPolicy("reviewer", sleeper=slept.append)
        injected.sleep(5.0)
        self.assertEqual(slept, [5.0],
                         "an explicitly injected sleeper must keep its value")


if __name__ == "__main__":
    unittest.main()
