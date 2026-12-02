"""Same-vendor crosscheck default tests (3.15.1, W1-S1).

Pure standard-library unit tests for the 3.15.1 rule: same-vendor
crosscheck inside one vendor environment (``mimo`` / ``dsh``) is the default
and is allowed; a cross-vendor checker crew is an explicit opt-in only;
``CrosscheckCrewVendorConflict`` fires only on genuine misconfiguration
(an explicit pair whose provider and model resolve to different vendors).
No network, no paid calls.
"""

import unittest

from crewforeman_mcp.config import Config
from crewforeman_mcp.crosscheck import (
    CrosscheckCrewVendorConflict,
    select_crew_target,
)
from crewforeman_mcp.model_policy import DEFAULT_MIMO_MODEL

MIMO_VENDOR = "Xiaomi (MiMo)"


class SameVendorDefaultTests(unittest.TestCase):
    """Same-vendor crosscheck is the default and is allowed (A.2)."""

    def test_auto_mimo_builder_mimo_checker(self):
        out = select_crew_target(Config({}), {}, {"vendor": MIMO_VENDOR})
        self.assertEqual(out["source"], "auto")
        self.assertEqual(out["vendor"], MIMO_VENDOR)
        self.assertEqual(out["provider"], "mimo")
        self.assertEqual(out["model"], DEFAULT_MIMO_MODEL)
        self.assertFalse(out["different_vendor"])

    def test_auto_deepseek_builder_deepseek_checker(self):
        out = select_crew_target(Config({}), {}, {"vendor": "DeepSeek"})
        self.assertEqual(out["source"], "auto")
        self.assertEqual(out["vendor"], "DeepSeek")
        self.assertFalse(out["different_vendor"])

    def test_auto_same_vendor_via_builder_model(self):
        out = select_crew_target(Config({}), {}, {"model": "mimo-v2.6-pro"})
        self.assertEqual(out["source"], "auto")
        self.assertEqual(out["vendor"], MIMO_VENDOR)
        self.assertFalse(out["different_vendor"])

    def test_auto_mimo_default_model_config_is_honoured(self):
        cfg = Config({"mimo_default_model": "xiaomi/mimo-v2.6-flash"})
        out = select_crew_target(cfg, {}, {"vendor": MIMO_VENDOR})
        self.assertEqual(out["model"], "xiaomi/mimo-v2.6-flash")
        self.assertEqual(out["vendor"], MIMO_VENDOR)

    def test_explicit_same_vendor_mimo_allowed(self):
        args = {
            "crosscheck_crew_provider": "mimo",
            "crosscheck_crew_model": "xiaomi/mimo-v2.6-pro",
        }
        out = select_crew_target(Config({}), args, {"vendor": MIMO_VENDOR})
        self.assertEqual(out["source"], "explicit")
        self.assertEqual(out["provider"], "mimo")
        self.assertEqual(out["vendor"], MIMO_VENDOR)
        self.assertFalse(out["different_vendor"])

    def test_explicit_same_vendor_deepseek_allowed(self):
        args = {
            "crosscheck_crew_provider": "deepseek-official",
            "crosscheck_crew_model": "deepseek-flash",
        }
        out = select_crew_target(Config({}), args, {"vendor": "DeepSeek"})
        self.assertEqual(out["source"], "explicit")
        self.assertEqual(out["vendor"], "DeepSeek")
        self.assertFalse(out["different_vendor"])


class CrossVendorOptInTests(unittest.TestCase):
    """Cross-vendor checking is possible only as an explicit opt-in."""

    def test_explicit_cross_vendor_mimo_checker_for_deepseek(self):
        args = {
            "crosscheck_crew_provider": "mimo",
            "crosscheck_crew_model": "xiaomi/mimo-v2.6-pro",
        }
        out = select_crew_target(Config({}), args, {"vendor": "DeepSeek"})
        self.assertEqual(out["source"], "explicit")
        self.assertEqual(out["provider"], "mimo")
        self.assertEqual(out["vendor"], MIMO_VENDOR)
        self.assertEqual(out["builder_vendor"], "DeepSeek")
        self.assertTrue(out["different_vendor"])

    def test_explicit_cross_vendor_deepseek_checker_for_mimo(self):
        args = {
            "crosscheck_crew_provider": "deepseek-official",
            "crosscheck_crew_model": "deepseek-flash",
        }
        out = select_crew_target(Config({}), args, {"vendor": MIMO_VENDOR})
        self.assertEqual(out["source"], "explicit")
        self.assertEqual(out["vendor"], "DeepSeek")
        self.assertTrue(out["different_vendor"])

    def test_explicit_config_keys_are_cross_vendor_optin(self):
        cfg = Config({
            "crosscheck_crew_provider": "mimo",
            "crosscheck_crew_model": "xiaomi/mimo-v2.6-pro",
        })
        out = select_crew_target(cfg, {}, {"vendor": "DeepSeek"})
        self.assertEqual(out["source"], "explicit")
        self.assertEqual(out["vendor"], MIMO_VENDOR)
        self.assertTrue(out["different_vendor"])


class RefusalTests(unittest.TestCase):
    """CrosscheckCrewVendorConflict now fires only on misconfiguration."""

    def test_mismatched_explicit_pair_raises_conflict(self):
        args = {
            "crosscheck_crew_provider": "mimo",
            "crosscheck_crew_model": "deepseek-flash",
        }
        with self.assertRaises(CrosscheckCrewVendorConflict) as raised:
            select_crew_target(Config({}), args, {"vendor": "DeepSeek"})
        self.assertEqual(
            raised.exception.reason,
            "crosscheck_crew_provider_model_vendor_mismatch")
        self.assertIsInstance(raised.exception, ValueError)

    def test_mismatched_explicit_pair_reverse_raises_conflict(self):
        args = {
            "crosscheck_crew_provider": "deepseek-official",
            "crosscheck_crew_model": "xiaomi/mimo-v2.6-pro",
        }
        with self.assertRaises(CrosscheckCrewVendorConflict):
            select_crew_target(Config({}), args, {"vendor": MIMO_VENDOR})


if __name__ == "__main__":
    unittest.main()
