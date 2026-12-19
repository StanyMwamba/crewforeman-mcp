"""4.2.0: max_waves / ceiling lift the explicit-agent total without
raising simultaneous host concurrency. Stdlib only, no network."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crewforeman_mcp import capacity, config, observability
from crewforeman_mcp import team_sizing as sizing

RES = {"effective_cpus": 11, "total_ram_bytes": 64 << 30}  # 9-slot host
ROOT = Path(__file__).resolve().parent.parent


def cfg(**kw):
    base = {"capacity_resources": dict(RES)}
    base.update(kw)
    return base


class DefaultsTest(unittest.TestCase):
    def test_default_unchanged_9_slot(self):
        eff = capacity.effective_capacity(cfg())
        self.assertEqual(eff["concurrency"], 9)
        self.assertEqual(eff["max_explicit_subagents"], 36)
        self.assertEqual(capacity.effective_max_explicit(cfg()), 36)
        self.assertEqual(eff["max_waves"], 4)

    def test_prepare_automatic_strips(self):
        args = {"subagents": 50, "crosscheck_crews": 5, "crosscheck_crew_size": 10}
        clean = sizing.prepare(args, cfg())
        for k in ("subagents", "crosscheck_crews", "crosscheck_crew_size"):
            self.assertNotIn(k, clean)


class ManualWavesTest(unittest.TestCase):
    def test_manual_max_waves6_accepts_50(self):
        c = cfg(team_sizing_policy="manual", max_waves=6)
        args = {"subagents": 50, "crosscheck_crews": 5, "crosscheck_crew_size": 10}
        clean = sizing.prepare(args, c)
        self.assertEqual(clean["subagents"], 50)
        self.assertEqual(clean["crosscheck_crews"], 5)
        self.assertEqual(clean["crosscheck_crew_size"], 10)
        eff = capacity.effective_capacity(c)
        self.assertEqual(eff["max_explicit_subagents"], 54)
        self.assertGreaterEqual(eff["max_explicit_subagents"], 50)
        self.assertEqual(eff["concurrency"], 9)


class ConcurrencyCeilingTest(unittest.TestCase):
    def test_concurrency_never_exceeds_host(self):
        for waves in (1, 4, 6, 10):
            for extra in ({}, {"max_explicit_subagents": 50},
                          {"max_explicit_subagents": 100,
                           "max_explicit_subagents_ceiling": 64}):
                c = cfg(max_waves=waves, **extra)
                eff = capacity.effective_capacity(c)
                self.assertLessEqual(eff["concurrency"], 9, (waves, extra))
                with mock.patch.object(sizing, "available_memory",
                                       return_value=1 << 40), \
                        mock.patch.object(sizing, "accelerators", return_value={}):
                    snap = sizing.snapshot(c)
                self.assertLessEqual(snap["slots"], snap["host_slots"], (waves, extra))
                self.assertLessEqual(snap["host_slots"], 9, (waves, extra))

    def test_ceiling_64_enforced(self):
        self.assertEqual(capacity.effective_capacity(cfg(
            max_explicit_subagents=100,
            max_explicit_subagents_ceiling=64))["max_explicit_subagents"], 64)
        self.assertEqual(capacity.effective_capacity(cfg(
            max_explicit_subagents=50,
            max_explicit_subagents_ceiling=64))["max_explicit_subagents"], 50)
        self.assertEqual(capacity.effective_capacity(cfg(
            max_explicit_subagents=100))["max_explicit_subagents"], 36)
        # Ceiling alone (auto explicit) leaves derived total at 36.
        self.assertEqual(capacity.effective_capacity(cfg(
            max_explicit_subagents_ceiling=64))["max_explicit_subagents"], 36)


class ConfigTest(unittest.TestCase):
    def test_env_max_waves(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            path.write_text("{}", encoding="utf-8")
            loaded = config.load_config(
                config_path=str(path), env={"CREWFOREMAN_MAX_WAVES": "6"})
            self.assertEqual(loaded.get("max_waves"), 6)

    def test_coerce_ranges(self):
        self.assertEqual(config._coerce("max_waves", 11), 11)
        self.assertEqual(config._coerce("max_waves", 1000), 1000)
        self.assertEqual(config._coerce("max_explicit_subagents_ceiling", 65), 65)
        self.assertEqual(config._coerce("max_explicit_subagents_ceiling", 100000), 100000)
        for key, bad in (("max_waves", 0), ("max_waves", -1), ("max_waves", True), ("max_waves", 1.5),
                         ("max_explicit_subagents_ceiling", 0), ("max_explicit_subagents_ceiling", -1),
                         ("max_explicit_subagents_ceiling", True), ("max_explicit_subagents_ceiling", 1.5)):
            with self.subTest(key=key, bad=bad):
                with self.assertRaises(ValueError) as cm:
                    config._coerce(key, bad)
                self.assertIn(key, str(cm.exception))

    def test_large_max_waves_total(self):
        eff = capacity.effective_capacity(cfg(max_waves=20))
        self.assertEqual(eff["max_explicit_subagents"], 180)
        self.assertEqual(eff["concurrency"], 9)

    def test_version_420(self):
        self.assertEqual(config.SERVER_VERSION, "4.2.2")
        self.assertEqual(observability.SERVICE_VERSION, "4.2.2")


class HarnessErrorTextTest(unittest.TestCase):
    def test_error_guidance_present(self):
        text = (ROOT / "crewforeman_mcp" / "harness.py").read_text(encoding="utf-8")
        self.assertIn("subagents must be", text)
        self.assertNotIn("exceeds the configured hard maximum", text)


if __name__ == "__main__":
    unittest.main()
