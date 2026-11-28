"""Round 4a item 8 (mimo_worker side): structured quota details + vendor.

Blocking Codex item 8 has a ``mimo_worker.py:463`` part: the quota
probe/parser must preserve structured quota details (reset headers,
limit_source) instead of reducing errors to message text, and the billing
vendor must come from the model provider actually used -- never from an
unrelated configured provider.  The harness-side probe wiring belongs to
another agent; this file pins the worker-side helpers and their contract.

Fake ``mimo`` programs only for the end-to-end case; no test here depends on
-- or skips for -- a real sandbox.
"""
import json
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from deepseek_mcp import mimo_worker  # noqa: E402


OR_RESET = "2026-11-15T01:40:00Z"
FREE_TIER_MESSAGE = (
    "HTTP 429 free-models-per-day limit: 50 requests/day. "
    "limit_source=openrouter_free_tier_daily "
    "X-RateLimit-Reset: %s. "
    "Remedy: wait for the reset, then resume "
    "(daily cap, not a transient error)." % OR_RESET)


def _error_event(message, status_code, headers=None, metadata=None,
                 session="ses_ffe5e2a8bc4a4ffeGp8oqW1ypo"):
    data = {"message": message, "statusCode": status_code,
            "isRetryable": True}
    if metadata is not None:
        data["metadata"] = metadata
    elif headers is not None:
        data["metadata"] = {"headers": dict(headers)}
    return {"type": "error", "timestamp": 1794582529998,
            "sessionID": session,
            "error": {"name": "APIError", "data": data}}


class StructuredQuotaDetailsTests(unittest.TestCase):
    def test_parse_preserves_headers_and_reset(self):
        headers = {"X-RateLimit-Reset": OR_RESET,
                   "limit_source": "openrouter_free_tier_daily"}
        parsed = mimo_worker.parse_event(_error_event(
            "rate limited", 429, headers=headers))
        self.assertEqual(parsed["kind"], "error")
        self.assertEqual(parsed["headers"], headers)
        self.assertEqual(parsed["reset"], OR_RESET)
        self.assertEqual(parsed["limit_source"],
                         "openrouter_free_tier_daily")

    def test_parse_preserves_metadata_without_headers(self):
        parsed = mimo_worker.parse_event(_error_event(
            "Insufficient account balance", 402,
            metadata={"providerID": "xiaomi"}))
        self.assertEqual(parsed.get("metadata"), {"providerID": "xiaomi"})
        self.assertNotIn("headers", parsed)

    def test_parse_headerless_event_is_unchanged(self):
        parsed = mimo_worker.parse_event(_error_event("boom", 500))
        for key in ("headers", "metadata", "reset", "limit_source"):
            self.assertNotIn(key, parsed)

    def test_classify_prefers_structured_headers(self):
        result = mimo_worker.classify_error(
            "HTTP 429 rate limited", 429,
            {"X-RateLimit-Reset": OR_RESET,
             "Limit_Source": "openrouter_free_tier_daily"})
        self.assertEqual(result["class"], "quota")
        self.assertTrue(result["resumable"])
        self.assertEqual(result["reset"], OR_RESET)
        self.assertEqual(result["limit_source"],
                         "openrouter_free_tier_daily")
        self.assertIn(OR_RESET, result["remedy"])

    def test_classify_structured_reset_wins_over_text(self):
        result = mimo_worker.classify_error(
            "HTTP 429 free-models-per-day limit. "
            "X-RateLimit-Reset: 2000-01-01T00:00:00Z",
            429, {"x-ratelimit-reset": OR_RESET},
            "openrouter_free_tier_daily")
        self.assertEqual(result["reset"], OR_RESET)

    def test_classify_text_fallback_unchanged(self):
        result = mimo_worker.classify_error(FREE_TIER_MESSAGE, 429)
        self.assertEqual(result["class"], "quota")
        self.assertEqual(result["reset"], OR_RESET)
        self.assertEqual(result["limit_source"],
                         "openrouter_free_tier_daily")

    def test_classify_quota_marks_unknown_source_none(self):
        result = mimo_worker.classify_error(
            "Insufficient account balance: top up at the console.", 402)
        self.assertEqual(result["class"], "quota")
        self.assertIsNone(result["reset"])
        self.assertIsNone(result["limit_source"])

    def test_classify_non_quota_shape_unchanged(self):
        self.assertEqual(
            mimo_worker.classify_error("Unauthorized", 401)["class"], "auth")
        limited = mimo_worker.classify_error("Too many requests", 429)
        self.assertEqual(limited["class"], "limit")
        self.assertNotIn("limit_source", limited)


class BillingVendorTests(unittest.TestCase):
    def test_deepseek_model_resolves_deepseek(self):
        vendor = mimo_worker.billing_vendor_for_model(
            "deepseek/deepseek-chat")
        self.assertEqual(vendor["family"], "deepseek")
        self.assertEqual(vendor["label"], "DeepSeek")
        self.assertIn("platform.deepseek.com", vendor["top_up_url"])

    def test_mimo_model_resolves_xiaomi(self):
        vendor = mimo_worker.billing_vendor_for_model(
            "xiaomi/mimo-v2.6-pro")
        self.assertEqual(vendor["family"], "mimo")
        self.assertIn("MiMo", vendor["label"])
        self.assertIn("platform.xiaomimimo.com", vendor["top_up_url"])

    def test_kimi_model_resolves_kimi_never_deepseek(self):
        vendor = mimo_worker.billing_vendor_for_model("moonshot/kimi-k2")
        self.assertEqual(vendor["family"], "kimi")
        self.assertNotIn("DeepSeek", vendor["label"])
        self.assertNotIn("deepseek", (vendor["top_up_url"] or ""))

    def test_openrouter_prefix_bills_openrouter(self):
        vendor = mimo_worker.billing_vendor_for_model(
            "openrouter/deepseek/deepseek-chat")
        self.assertEqual(vendor["family"], "openrouter")

    def test_provider_kwarg_used_when_model_empty(self):
        vendor = mimo_worker.billing_vendor_for_model(
            "", provider="deepseek")
        self.assertEqual(vendor["family"], "deepseek")

    def test_unknown_model_never_names_a_vendor(self):
        vendor = mimo_worker.billing_vendor_for_model("some-future-model")
        self.assertEqual(vendor["family"], "unknown")
        self.assertIsNone(vendor["top_up_url"])
        self.assertNotIn("DeepSeek", vendor["label"])
        self.assertNotIn("Kimi", vendor["label"])

    def test_never_raises(self):
        for bad in (None, 0, [], {}, True):
            vendor = mimo_worker.billing_vendor_for_model(bad)
            self.assertEqual(vendor["family"], "unknown")


_STRUCTURED_ERROR_FAKE = r'''#!/usr/bin/env python3
import json
import sys

if len(sys.argv) > 1 and sys.argv[1] == "session":
    print(json.dumps([]), flush=True)
    sys.exit(0)

payload = {
    "type": "error",
    "timestamp": 1794582529998,
    "sessionID": "ses_ffe5e2a8bc4a4ffeGp8oqW1ypo",
    "error": {
        "name": "APIError",
        "data": {
            "message": %r,
            "statusCode": 429,
            "isRetryable": True,
            "metadata": {
                "providerID": "openrouter",
                "headers": {
                    "X-RateLimit-Reset": %r,
                    "limit_source": "openrouter_free_tier_daily",
                },
            },
        },
    },
}
print(json.dumps(payload), flush=True)
sys.exit(1)
'''


class ExecutePreservesStructuredQuotaTests(unittest.TestCase):
    """The run path threads parsed headers into the quota verdict."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-quota-case-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        self.fake = self.root / "fake_mimo.py"
        self.fake.write_text(
            _STRUCTURED_ERROR_FAKE % (FREE_TIER_MESSAGE, OR_RESET),
            encoding="utf-8")
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR
                        | stat.S_IXGRP | stat.S_IXOTH)

    def test_execute_quota_keeps_reset_and_stays_resumable(self):
        result = mimo_worker.execute(
            {"mimo_bin": str(self.fake), "mimo_os_sandbox": "off"},
            self.workspace, "do the thing", model="openrouter/baidu/ernie",
            timeout=20)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["stop_reason"], "quota")
        self.assertIn(OR_RESET, result["error"] or "")
        self.assertIn("free-models-per-day", result["error"] or "")


if __name__ == "__main__":
    unittest.main()
