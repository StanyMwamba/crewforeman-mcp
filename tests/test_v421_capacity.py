"""CrewForeman 4.2.1 wave-8 capacity tests (R3/R4/R7).

Every derivation uses an injected ``resources`` dict; no test reads the
real host.  The ``capacity_report`` test injects resources through the
config's ``capacity_resources`` values entry (the seam
``capacity._resolve_resources`` honours) so the report path also stays
off the host probe.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crewforeman_mcp import capacity, spend
from crewforeman_mcp.config import Config, load_config

GiB = 1 << 30
MiB = 1 << 20
REPO_ROOT = Path(__file__).resolve().parents[1]


def res(cpus, ram_bytes):
    return {"effective_cpus": cpus, "total_ram_bytes": ram_bytes}


HOST_4_8 = res(4, 8 * GiB)


class DeriveCapacityHostsTests(unittest.TestCase):
    # (cpus, ram_bytes, cpu_bound, ram_bound, concurrency)
    TABLE = [
        (4, 8 * GiB, 2, 9, 2),
        (11, 18 * GiB, 9, 22, 9),
        (64, 256 * GiB, 62, 340, 62),
        (32, 2 * GiB, 30, 1, 1),
        (1, 512 * MiB, 1, 1, 1),
        (8, 16 * GiB, 6, 20, 6),
    ]

    def test_simulated_hosts_table(self):
        for cpus, ram, cpu_bound, ram_bound, concurrency in self.TABLE:
            with self.subTest(cpus=cpus, ram_bytes=ram):
                derived = capacity.derive_capacity(res(cpus, ram))
                self.assertEqual(derived["cpu_bound"], cpu_bound)
                self.assertEqual(derived["ram_bound"], ram_bound)
                self.assertEqual(derived["concurrency"], concurrency)


class DeriveCapacityMaxConcurrencyTests(unittest.TestCase):
    def test_raise_to_max_concurrency(self):
        derived = capacity.derive_capacity(HOST_4_8, max_concurrency=5)
        self.assertEqual(derived["concurrency"], 5)
        self.assertEqual(derived["max_concurrency_effective"], 5)
        joined = "\n".join(str(r) for r in derived["reasons"])
        self.assertIn("raises", joined)
        self.assertIn("RAM bound 9", joined)

    def test_clamp_to_ram_bound(self):
        derived = capacity.derive_capacity(HOST_4_8, max_concurrency=99)
        self.assertEqual(derived["concurrency"], 9)
        self.assertEqual(derived["max_concurrency_effective"], 9)
        joined = "\n".join(str(r) for r in derived["reasons"])
        self.assertIn("clamped to RAM bound 9", joined)

    def test_lower_than_default_honoured(self):
        derived = capacity.derive_capacity(HOST_4_8, max_concurrency=1)
        self.assertEqual(derived["concurrency"], 1)
        self.assertEqual(derived["max_concurrency_effective"], 1)

    def test_unknown_ram_ignores_raise(self):
        derived = capacity.derive_capacity(
            {"effective_cpus": 4}, max_concurrency=5)
        self.assertEqual(derived["concurrency"], 2)
        self.assertEqual(derived["cpu_bound"], 2)
        self.assertIsNone(derived["ram_bound"])
        joined = "\n".join(str(r) for r in derived["reasons"])
        self.assertIn("ignored", joined)

    def test_custom_ram_per_agent_bytes(self):
        derived = capacity.derive_capacity(
            HOST_4_8, ram_per_agent_bytes=1 * GiB)
        self.assertEqual(derived["ram_bound"], 7)  # (8-1)GiB // 1GiB

    def test_custom_ram_reserve_zero(self):
        derived = capacity.derive_capacity(
            HOST_4_8, ram_reserve_bytes=0)
        self.assertEqual(derived["ram_bound"], 10)  # 8GiB // 768MiB

    def test_custom_cpu_reserve_zero(self):
        derived = capacity.derive_capacity(HOST_4_8, cpu_reserve=0)
        self.assertEqual(derived["cpu_bound"], 4)


class EffectiveCapacityTests(unittest.TestCase):
    def test_cfg_max_concurrency_raises_and_sources_config(self):
        eff = capacity.effective_capacity(
            {"max_concurrency": 5}, dict(HOST_4_8))
        self.assertEqual(eff["concurrency"], 5)
        self.assertEqual(eff["sources"]["concurrency"], "config")
        self.assertEqual(eff["total_capacity"], 5 * eff["max_waves"])

    def test_garbage_max_concurrency_ignored_safely(self):
        for garbage in ("loud", -3, True):
            with self.subTest(garbage=garbage):
                eff = capacity.effective_capacity(
                    {"max_concurrency": garbage}, dict(HOST_4_8))
                self.assertEqual(eff["concurrency"], 2)
                self.assertIsNone(eff["max_concurrency"])


class ConfigCapacityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cfg_path = self.root / "config.json"
        self.missing_path = self.root / "missing.json"

    def test_config_file_values_and_sources(self):
        self.cfg_path.write_text(json.dumps(
            {"max_concurrency": 6, "daily_alert_usd": 3.5}),
            encoding="utf-8")
        cfg = load_config(config_path=self.cfg_path, env={})
        self.assertEqual(cfg.max_concurrency, 6)
        self.assertEqual(cfg.source_of("max_concurrency"), "config")
        self.assertEqual(cfg.daily_alert_usd, 3.5)
        self.assertEqual(cfg.source_of("daily_alert_usd"), "config")

    def test_env_value_and_source(self):
        cfg = load_config(
            config_path=self.missing_path,
            env={"CREWFOREMAN_MAX_CONCURRENCY": "7"})
        self.assertEqual(cfg.max_concurrency, 7)
        self.assertEqual(cfg.source_of("max_concurrency"), "env")

    def test_defaults(self):
        cfg = load_config(config_path=self.missing_path, env={})
        self.assertEqual(cfg.daily_alert_usd, 25.0)
        self.assertEqual(cfg.source_of("daily_alert_usd"), "default")
        self.assertIsNone(cfg.max_concurrency)


class CapacityReportSettingsTests(unittest.TestCase):
    def test_settings_entries_sources_and_json_serialisable(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                config_path=Path(tmp) / "missing.json",
                env={"CREWFOREMAN_MAX_CONCURRENCY": "7"})
        # Inject resources so capacity_report never probes the host.
        cfg._values["capacity_resources"] = dict(HOST_4_8)
        report = capacity.capacity_report(cfg)
        json.dumps(report)  # must not raise
        settings = {entry["name"]: entry for entry in report["settings"]}
        self.assertIn("max_concurrency", settings)
        self.assertEqual(settings["max_concurrency"]["value"], 7)
        self.assertEqual(settings["max_concurrency"]["source"], "env")
        self.assertIn("daily_alert_usd", settings)
        self.assertIn("ram_per_agent_bytes", settings)
        allowed = {"env", "config", "default", "hardware-derived"}
        for name in ("concurrency", "total_capacity", "default_subagents",
                     "subagent_soft_cap", "max_explicit_subagents"):
            with self.subTest(setting=name):
                self.assertIn(name, settings)
                self.assertIn(settings[name]["source"], allowed)


class CapacityCliTests(unittest.TestCase):
    def test_capacity_cli_env_max_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text("{}", encoding="utf-8")
            env = dict(os.environ)
            env["CREWFOREMAN_MAX_CONCURRENCY"] = "7"
            proc = subprocess.run(
                [sys.executable, "crewforeman_mcp.py", "--capacity",
                 "--config", str(cfg_path)],
                cwd=str(REPO_ROOT), env=env, capture_output=True,
                text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        settings = {entry["name"]: entry for entry in report["settings"]}
        self.assertEqual(settings["max_concurrency"]["value"], 7)
        self.assertEqual(settings["max_concurrency"]["source"], "env")


class SpendDefaultTests(unittest.TestCase):
    def test_spend_default_alert_usd(self):
        self.assertEqual(spend.DEFAULT_ALERT_USD, 25.0)
        self.assertEqual(Config({}).daily_alert_usd, 25.0)


if __name__ == "__main__":
    unittest.main()
