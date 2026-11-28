"""Round 4a-2 MiMo probe billing: quota remedy follows the model (R3 #8).

Covers (REVIEW_CODEX_R4A BLOCKING R3 #8, mimo-worker + harness side):

- ``mimo_worker.classify_error`` resolves the quota remedy through
  ``billing_vendor_for_model`` for the model that actually ran: a
  MiMo-transport run of ``deepseek/deepseek-flash`` hitting
  ``Insufficient Balance (HTTP 402)`` names DeepSeek
  (``platform.deepseek.com``), never Xiaomi — the old code hardcoded
  the Xiaomi remedy for every non-free-tier quota.
- ``mimo_worker.execute`` attaches the structured classification
  (``error_class`` / ``remedy`` / ``quota_reset`` / ``limit_source`` /
  ``billing_family``) so the harness probe prefers structure over
  re-sniffing the rendered remedy prose (which self-confirms the
  embedded Xiaomi remedy).
- The mixed-dispatch quota probe blocks the team launch with the
  vendor-correct remedy and reset time, launching zero workers.

Fakes are inline JSONL scripts modeled on the structured-error shape
in ``test_r4a_mimo_quota_vendor`` (no real vendor calls).  Every test
fails on the pre-R4a-2 code (Xiaomi-always remedy, no structured
fields, re-sniffed probe).
"""

import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path

from deepseek_mcp import harness as H
from deepseek_mcp import mimo_worker


_QUOTA_FAKE = r'''#!/usr/bin/env python3
import json
import os
import sys

if len(sys.argv) > 1 and sys.argv[1] == "session":
    print(json.dumps([]), flush=True)
    sys.exit(0)

capture = os.environ.get("FAKE_MIMO_QUOTA_ARGV")
if capture:
    with open(capture, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(sys.argv) + "\n")

payload = {
    "type": "error",
    "timestamp": 1794582529998,
    "sessionID": "ses_ffe5e2a8bc4a4ffeGp8oqW1ypo",
    "error": {
        "name": "APIError",
        "data": {
            "message": %(message)r,
            "statusCode": %(code)d,
            "isRetryable": True,
            "metadata": {
                "providerID": %(provider)r,
                "headers": %(headers)r,
            },
        },
    },
}
print(json.dumps(payload), flush=True)
sys.exit(1)
'''


class _Cfg(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


class _QuotaRoot:
    """Shared helpers (plain mixin: never collected directly)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-mimoprobe-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

    def _quota_fake(self, message, code=402, provider="deepseek",
                    headers=None):
        path = self.root / ("quota-mimo-%d.py" % len(list(self.root.glob(
            "quota-mimo-*.py"))))
        path.write_text(_QUOTA_FAKE % {
            "message": message, "code": code, "provider": provider,
            "headers": dict(headers or {})}, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP
                   | stat.S_IXOTH)
        return path

    def _real_dsh(self):
        path = self.root / "r4a-dsh-bin"
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        try:
            path.chmod(path.stat().st_mode | 0o111)
        except OSError:
            pass
        return str(path)

    def _cfg(self, mimo_bin, **extra):
        cfg = _Cfg({
            "mimo_bin": str(mimo_bin),
            "mimo_default_model": "mimo-default",
            "dsh_bin": self._real_dsh(),
            "dsh_provider": "deepseek",
            "dsh_model": "deepseek-flash",
            "mimo_os_sandbox": "off",
            "os_sandbox": "off",
            "timeout": 60,
            "state_dir": str(self.root),
        })
        cfg.update(extra)
        return cfg

    def test_classify_deepseek_model_bills_deepseek(self):
        result = mimo_worker.classify_error(
            "Insufficient Balance (HTTP 402).", 402,
            model="deepseek/deepseek-flash")
        self.assertEqual(result["class"], "quota")
        self.assertIn("platform.deepseek.com", result["remedy"])
        self.assertNotIn("xiaomimimo", result["remedy"].lower())
        self.assertNotIn("moonshot", result["remedy"].lower())
        self.assertEqual(result.get("billing_family"), "deepseek")

    def test_classify_xiaomi_model_keeps_xiaomi_remedy(self):
        result = mimo_worker.classify_error(
            "Insufficient Balance (HTTP 402).", 402,
            model="xiaomi/mimo-v2.6-pro")
        self.assertEqual(result["class"], "quota")
        self.assertIn("platform.xiaomimimo.com", result["remedy"])
        self.assertEqual(result.get("billing_family"), "mimo")

    def test_classify_unknown_model_is_vendor_neutral(self):
        result = mimo_worker.classify_error(
            "Insufficient Balance (HTTP 402).", 402,
            model="totally-unknown-9x")
        self.assertEqual(result["class"], "quota")
        self.assertNotIn("xiaomimimo", result["remedy"].lower())
        self.assertNotIn("moonshot", result["remedy"].lower())
        self.assertNotIn("platform.deepseek.com", result["remedy"])

    def test_execute_attaches_structured_quota_fields(self):
        fake = self._quota_fake("Insufficient Balance (HTTP 402).")
        result = mimo_worker.execute(
            self._cfg(fake), str(self.workspace), "Do it.",
            model="deepseek/deepseek-flash", timeout=30)
        self.assertEqual(result.get("stop_reason"), "quota")
        self.assertEqual(result.get("error_class"), "quota")
        self.assertEqual(result.get("billing_family"), "deepseek")
        self.assertIn("platform.deepseek.com", result.get("remedy") or "")
        self.assertIn("platform.deepseek.com", result.get("error") or "")


class TestMimoProbeBilling(_QuotaRoot, unittest.TestCase):
    """Public entry point, plus worker-level billing unit tests."""

    def _dispatch(self, mimo_model):
        argv_file = self.root / "quota-argv.jsonl"
        argv_file.write_text("", encoding="utf-8")
        os.environ["FAKE_MIMO_QUOTA_ARGV"] = str(argv_file)
        self.addCleanup(os.environ.pop, "FAKE_MIMO_QUOTA_ARGV", None)
        fake = self._quota_fake(
            "Insufficient Balance (HTTP 402).",
            headers={"X-RateLimit-Reset": "2026-11-21T00:00:00Z",
                     "limit_source": "upstream_quota"})
        (self.workspace / "PLAN.json").write_text(json.dumps(
            {"slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]},
                        {"name": "part-b", "goal": "gb",
                         "write_set": ["b.md"]}]}), encoding="utf-8")
        cfg = self._cfg(fake, mimo_default_model=mimo_model)
        merged = H._dispatch_mixed_workers(
            cfg, str(self.workspace), "Build it.",
            H.parse_workers({"workers": [
                {"provider": "mimo", "agents": 1},
                {"provider": "deepseek", "agents": 1}]}),
            run={},
            exec_kwargs={"model_spec": None, "role": "builder"})
        return merged, argv_file

    def test_mimo_probe_of_deepseek_model_bills_deepseek(self):
        merged, argv_file = self._dispatch("deepseek/deepseek-flash")
        self.assertTrue(merged.get("quota_blocked"),
                        "a quota probe failure must block the team launch")
        err = str(merged.get("error") or "")
        self.assertIn("platform.deepseek.com", err,
                      "the probe must bill the DeepSeek model that ran, "
                      "never Xiaomi: %r" % err)
        self.assertNotIn("xiaomimimo", err.lower())
        self.assertNotIn("Kimi", err)
        self.assertNotIn("moonshot", err.lower())
        launched = [json.loads(line) for line in
                    argv_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()]
        worker_runs = [a for a in launched
                       if "Reply with exactly READY" not in " ".join(a)]
        self.assertEqual(worker_runs, [],
                         "a quota-blocked probe must launch zero workers")

    def test_mimo_probe_of_xiaomi_model_bills_xiaomi(self):
        merged, _argv_file = self._dispatch("xiaomi/mimo-v2.6-pro")
        self.assertTrue(merged.get("quota_blocked"))
        err = str(merged.get("error") or "")
        self.assertIn("platform.xiaomimimo.com", err)

    def test_mimo_probe_carries_reset_time(self):
        merged, _argv_file = self._dispatch("deepseek/deepseek-flash")
        err = str(merged.get("error") or "")
        self.assertIn("2026-11-21T00:00:00Z", err,
                      "the structured reset time must reach the final "
                      "error: %r" % err)


if __name__ == "__main__":
    unittest.main()
