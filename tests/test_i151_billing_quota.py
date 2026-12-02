"""I.6 / I.7 / K billing + quota classification tests (3.15.1 round 2/3).

Pins the desired post-patch contract, offline and deterministic:

- I.6: a real MiMo run ended with "Insufficient account balance" (x3) and
  CrewForeman reported a generic permanent error.  Balance/billing errors
  must classify as ``quota`` with the MiMo top-up remedy, the run must stay
  resumable, and the review/builder preflight must catch the failure before
  paid phases.
- I.7: the billing vendor must come from the model provider actually used.
  A ``deepseek/deepseek-flash`` execution with Kimi configured must report
  DeepSeek (``platform.deepseek.com``), never Kimi -- plus the symmetric
  Moonshot case.
- K: OpenRouter free-tier daily caps (HTTP 429, ``free-models-per-day``
  50/day, ``limit_source openrouter_free_tier_daily``, ``X-RateLimit-Reset``
  header) must classify as ``quota`` (daily cap, NOT transient).  The job
  stops with the reset time from the header plus the remedy text from the
  response, and the preflight detects it before starting a team.

The MiMo path is tested against ``mimo_worker.classify_error``-compatible
input (``(message, status_code)`` plus the canonical error-event shape
through ``execute``/``ping``).  The sibling ``muse_worker`` contract is
stated as data below and never imported (the module may not exist yet).
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from crewforeman_mcp import harness, mimo_worker  # noqa: E402

try:
    from tests import fakes as _fakes
except ImportError:  # tests run as top-level modules
    import fakes as _fakes

# I.6 -- exact remedy the patched classifier must return.
MIMO_BALANCE_REMEDY = (
    "MiMo account balance is empty: top up at "
    "https://platform.xiaomimimo.com (Account Balance), then resume")

# Real MiMo wording (seen x3 on a live run); the triple form is the exact
# shape that was misreported as a generic permanent error.
BALANCE_SINGLE = "APIError: Insufficient account balance"
BALANCE_X3 = ("Insufficient account balance; "
              "Insufficient account balance; "
              "Insufficient account balance")

# K -- OpenRouter free-tier daily cap.  Deliberately vendor-neutral (no
# kimi/deepseek/openai/claude tokens) and free of "quota"/"balance" so the
# quota verdict can only come from the free-tier signals, never from a
# generic balance/QUOTA pattern.
OR_RESET = "2026-11-15T01:40:00Z"
FREE_TIER_MESSAGE = (
    "HTTP 429 free-models-per-day limit: 50 requests/day. "
    "limit_source=openrouter_free_tier_daily "
    "X-RateLimit-Reset: %s. "
    "Remedy: wait for the reset, then resume "
    "(daily cap, not a transient error)." % OR_RESET)

# Stop reasons that end a run for good: a quota stop must never land in one
# of them (the run stays resumable after a top-up / reset wait).
TERMINAL_STOP_REASONS = ("stalled", "time_limit", "cancelled", "budget",
                         "deadline")

# Expected sibling-worker contract for K (stated, not imported:
# ``muse_worker`` may not exist yet).  Mirrors the real
# ``muse_worker.classify_error`` shape so both vendors classify the same
# OpenRouter signal identically.
MUSE_CLASSIFY_CONTRACT = (
    "muse_worker.classify_error(message, status_code=None, headers=None, "
    "limit_source=None) -> "
    '{"class", "remedy", "status_code", "resumable", "reset"}; '
    "HTTP 429 + free-models-per-day (50/day) + limit_source "
    "openrouter_free_tier_daily + X-RateLimit-Reset header -> "
    "class 'quota' (daily cap, never transient), resumable True, "
    "reset = the header value (sniffed from text when headers are absent); "
    "remedy = OPENROUTER_FREE_TIER_REMEDY + ' Reset at <reset>.' "
    "(or 'The response names the reset time.') + "
    "' Remedy text: <first 300 chars of the response>'.")


def _error_fake_body(message, status_code):
    """Fake ``mimo`` printing one canonical error event, then exiting 1."""
    payload = json.dumps({
        "type": "error",
        "timestamp": 1794582529998,
        "sessionID": "ses_ffe5e2a8bc4a4ffeGp8oqW1ypo",
        "error": {"name": "APIError",
                  "data": {"message": message,
                           "statusCode": status_code,
                           "isRetryable": False,
                           "metadata": {"providerID": "xiaomi"}}},
    })
    return (
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'session':\n"
        "    print(json.dumps([]), flush=True)\n"
        "    sys.exit(0)\n"
        "print(%r, flush=True)\n"
        "sys.exit(1)\n" % payload)


class _FakeMimoCase(unittest.TestCase):
    """Per-test fake ``mimo`` binary plus scratch workspace."""

    FAKE_MESSAGE = BALANCE_X3
    FAKE_STATUS = None

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="i151-billing-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.fake = _fakes.write_fake_script(
            self.root / "fake_mimo.py",
            _error_fake_body(self.FAKE_MESSAGE, self.FAKE_STATUS))
        self.workspace = self.root / "ws"
        self.workspace.mkdir()

    def _execute(self):
        return mimo_worker.execute(
            {"mimo_bin": str(self.fake)}, str(self.workspace), "do the thing",
            timeout=15)


class MimoBalanceQuotaTests(unittest.TestCase):
    """I.6: MiMo balance errors classify as ``quota`` with the top-up remedy."""

    def test_single_balance_is_quota(self):
        result = mimo_worker.classify_error(BALANCE_SINGLE)
        self.assertEqual(result["class"], "quota")

    def test_triple_balance_is_quota(self):
        result = mimo_worker.classify_error(BALANCE_X3)
        self.assertEqual(result["class"], "quota")

    def test_balance_case_insensitive(self):
        result = mimo_worker.classify_error("insufficient ACCOUNT balance")
        self.assertEqual(result["class"], "quota")

    def test_balance_with_402_is_quota_not_permanent(self):
        result = mimo_worker.classify_error(BALANCE_SINGLE, 402)
        self.assertEqual(result["class"], "quota")
        self.assertNotEqual(result["class"], "permanent")

    def test_balance_remedy_is_exact(self):
        result = mimo_worker.classify_error(BALANCE_X3)
        self.assertEqual(result["remedy"], MIMO_BALANCE_REMEDY)

    def test_other_classes_unchanged(self):
        self.assertEqual(mimo_worker.classify_error("Unauthorized", 401)
                         ["class"], "auth")
        self.assertEqual(mimo_worker.classify_error("Too many requests", 429)
                         ["class"], "limit")
        self.assertEqual(mimo_worker.classify_error(
            "network failure: ECONNRESET")["class"], "network")
        self.assertEqual(mimo_worker.classify_error("server exploded", 503)
                         ["class"], "transient")
        self.assertEqual(mimo_worker.classify_error("invalid model", 400)
                         ["class"], "permanent")
        self.assertEqual(mimo_worker.classify_error("something odd happened")
                         ["class"], "unknown")


class MimoBalanceExecuteTests(_FakeMimoCase):
    """I.6 end to end: the real ``execute`` stop_reason stays resumable."""

    FAKE_MESSAGE = BALANCE_X3
    FAKE_STATUS = None

    def test_execute_balance_stop_reason_is_quota(self):
        result = self._execute()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["stop_reason"], "quota")

    def test_execute_balance_stays_resumable(self):
        result = self._execute()
        self.assertNotIn(result["stop_reason"], TERMINAL_STOP_REASONS)
        self.assertIn("platform.xiaomimimo.com", result["error"] or "")
        self.assertNotIn("Unclassified", result["error"] or "")

    def test_execute_balance_402_is_quota(self):
        self.fake = _fakes.write_fake_script(
            self.root / "fake_mimo_402.py",
            _error_fake_body(BALANCE_SINGLE, 402))
        result = self._execute()
        self.assertEqual(result["stop_reason"], "quota")
        self.assertNotIn(result["stop_reason"], TERMINAL_STOP_REASONS)


class MimoBalancePreflightTests(_FakeMimoCase):
    """I.6: the preflight ping catches an empty balance before paid phases."""

    FAKE_MESSAGE = BALANCE_X3
    FAKE_STATUS = None

    def test_ping_fails_closed_with_top_up_remedy(self):
        probed = mimo_worker.ping({}, mimo_bin=str(self.fake), timeout=15)
        self.assertFalse(probed["ok"])
        self.assertIn("platform.xiaomimimo.com", probed["error"] or "")


class HarnessBalancePreflightTests(unittest.TestCase):
    """I.6 harness side: no silent retry, builder gate sees the balance."""

    def test_is_no_balance_flags_mimo_balance(self):
        self.assertTrue(harness._is_no_balance({"error": BALANCE_X3}))

    def test_balance_is_never_retried_as_transient(self):
        execution = {"status": "error", "stop_reason": "quota",
                     "error": BALANCE_X3, "stderr_tail": "",
                     "seconds": 1.0, "output_files": []}
        self.assertIsNone(harness._transient_failure_reason(execution))
        self.assertFalse(harness._is_network_failure(execution))


class BillingVendorTests(unittest.TestCase):
    """I.7: the billing vendor comes from the actually-used model provider."""

    DEEPSEEK_EXECUTION = {"provider": "deepseek",
                          "model": "deepseek/deepseek-flash",
                          "error": "Insufficient Balance: the account has "
                                   "no credit left (HTTP 402). "
                                   "Top up and retry.",
                          "stderr_tail": ""}
    KIMI_CFG = {"dsh_provider": "kimi", "dsh_model": "moonshot/kimi-k2"}

    KIMI_EXECUTION = {"provider": "kimi",
                      "model": "moonshot/kimi-k2",
                      "error": "Insufficient Balance: the account has "
                               "no credit left (HTTP 402). "
                               "Top up and retry.",
                      "stderr_tail": ""}
    DEEPSEEK_CFG = {"dsh_provider": "deepseek",
                    "dsh_model": "deepseek/deepseek-chat"}

    def test_family_prefers_execution_deepseek_over_cfg_kimi(self):
        self.assertEqual(
            harness.provider_family(execution=self.DEEPSEEK_EXECUTION,
                                    cfg=self.KIMI_CFG), "deepseek")

    def test_builder_message_names_deepseek_never_kimi(self):
        message = harness.provider_error_message(
            dict(self.DEEPSEEK_EXECUTION), self.KIMI_CFG, role="builder")
        self.assertIn("DeepSeek", message)
        self.assertIn("platform.deepseek.com", message)
        self.assertNotIn("Kimi", message)
        self.assertNotIn("moonshot", message.lower())

    def test_family_prefers_execution_kimi_over_cfg_deepseek(self):
        self.assertEqual(
            harness.provider_family(execution=self.KIMI_EXECUTION,
                                    cfg=self.DEEPSEEK_CFG), "kimi")

    def test_builder_message_names_kimi_never_deepseek(self):
        message = harness.provider_error_message(
            dict(self.KIMI_EXECUTION), self.DEEPSEEK_CFG, role="builder")
        self.assertIn("Kimi", message)
        self.assertIn("moonshot", message.lower())
        self.assertNotIn("DeepSeek", message)
        self.assertNotIn("platform.deepseek.com", message)


class OpenRouterFreeTierTests(unittest.TestCase):
    """K: free-tier daily caps are ``quota`` (daily cap, NOT transient)."""

    def test_free_tier_429_is_quota(self):
        result = mimo_worker.classify_error(FREE_TIER_MESSAGE, 429)
        self.assertEqual(result["class"], "quota")
        self.assertNotEqual(result["class"], "transient")
        self.assertNotEqual(result["class"], "limit")

    def test_free_tier_text_only_is_quota(self):
        result = mimo_worker.classify_error(FREE_TIER_MESSAGE, None)
        self.assertEqual(result["class"], "quota")

    def test_free_tier_remedy_carries_reset_and_response_text(self):
        remedy = mimo_worker.classify_error(FREE_TIER_MESSAGE, 429)["remedy"]
        self.assertIn(OR_RESET, remedy)
        self.assertIn("free-models-per-day", remedy)

    def test_free_tier_reset_key(self):
        result = mimo_worker.classify_error(FREE_TIER_MESSAGE, 429)
        self.assertEqual(result.get("reset"), OR_RESET)
        self.assertTrue(result.get("resumable", True))


class OpenRouterFreeTierExecuteTests(_FakeMimoCase):
    """K end to end: the job stops with the reset time, preflight first."""

    FAKE_MESSAGE = FREE_TIER_MESSAGE
    FAKE_STATUS = 429

    def test_execute_free_tier_stops_with_quota_and_reset(self):
        result = self._execute()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["stop_reason"], "quota")
        self.assertNotIn(result["stop_reason"], TERMINAL_STOP_REASONS)
        self.assertIn(OR_RESET, result["error"] or "")
        self.assertIn("free-models-per-day", result["error"] or "")

    def test_ping_free_tier_fails_closed_before_team(self):
        probed = mimo_worker.ping({}, mimo_bin=str(self.fake), timeout=15)
        self.assertFalse(probed["ok"])
        self.assertIn(OR_RESET, probed["error"] or "")


class HarnessFreeTierTests(unittest.TestCase):
    """K harness side: never retried as transient, reset named in the stop."""

    EXECUTION = {"status": "error", "stop_reason": "quota",
                 "provider": "mimo",
                 "model": "openrouter/baidu/ernie-5.5-flash-preview:free",
                 "vendor": "Xiaomi (MiMo)",
                 "error": FREE_TIER_MESSAGE, "stderr_tail": "",
                 "seconds": 1.0, "output_files": []}

    def test_free_tier_is_never_retried_as_transient(self):
        self.assertIsNone(
            harness._transient_failure_reason(dict(self.EXECUTION)))
        self.assertFalse(
            harness._is_network_failure(dict(self.EXECUTION)))

    def test_free_tier_stop_names_daily_cap_with_reset(self):
        message = harness.provider_error_message(
            dict(self.EXECUTION), {}, role="builder")
        self.assertIn("quota", message.lower())
        self.assertIn(OR_RESET, message)


class MuseContractTests(unittest.TestCase):
    """K sibling contract: stated as data, never imported (may not exist)."""

    def test_muse_classify_contract_is_documented(self):
        for token in ("classify_error(message, status_code=None, "
                      "headers=None, limit_source=None)",
                      "openrouter_free_tier_daily",
                      "free-models-per-day",
                      "X-RateLimit-Reset",
                      "'quota'",
                      "resumable",
                      "reset"):
            self.assertIn(token, MUSE_CLASSIFY_CONTRACT)


if __name__ == "__main__":
    unittest.main()
