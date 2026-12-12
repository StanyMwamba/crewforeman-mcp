import unittest
from unittest import mock

from crewforeman_mcp import capacity, team_sizing as sizing, crosscheck


class SizingTests(unittest.TestCase):
    def test_operator_policy(self):
        args = {"subagents": 1, "workers": [{"agents": 1, "provider": "mimo"}],
                "_work_id": "forged", "crosscheck_crew_size": 1}
        clean = sizing.prepare(args, {})
        self.assertNotIn("_work_id", clean)
        self.assertNotIn("crosscheck_crew_size", clean)
        self.assertEqual(clean["workers"], [{"provider": "mimo"}])
        manual = sizing.prepare(args, {"team_sizing_policy": "manual"})
        self.assertEqual(manual["subagents"], 1)
        advisory = sizing.prepare(args, {"team_sizing_policy": "advisory"})
        self.assertEqual(advisory["_team_sizing"]["suggestion"], 1)
        self.assertNotIn("subagents", advisory)

    def test_no_fixed_ceiling(self):
        resources = {"effective_cpus": 130, "total_ram_bytes": 256 << 30}
        self.assertEqual(capacity.derive_capacity(resources)["concurrency"], 128)
        self.assertEqual(crosscheck.normalise_config(
            {"mode": "crosscheck", "subagents": 128}, {})["subagents"], 128)

    def test_pressure_and_active_jobs(self):
        cfg = {"capacity_resources": {"effective_cpus": 20, "total_ram_bytes": 32 << 30}}
        with mock.patch.object(sizing, "available_memory", return_value=7 << 30), \
                mock.patch("crewforeman_mcp.jobs._admission_store_for") as store:
            store.return_value.active.return_value = [{"work_id": "a"}, {"work_id": "b"}]
            self.assertEqual(sizing.snapshot(cfg, {"work_id": "a"})["slots"], 4)

    def test_mixed_workers_share_limits(self):
        workers = [{"vendor": v} for v in ("muse", "muse", "mimo")]
        plan = sizing.allocate({"slots": 10}, workers, {"muse": 3, "mimo": 8}, "muse", False)
        self.assertEqual(plan["chosen"], 10)
        self.assertEqual([w["agents"] for w in workers], [2, 1, 7])
        with self.assertRaises(ValueError):
            sizing.allocate({"slots": 2}, workers, {"muse": 3, "mimo": 8}, "muse", False)

    def test_serial_crosscheck(self):
        plan = sizing.allocate({"slots": 1, "total_limit": 4}, [], {"codex": 6}, "codex", True)
        self.assertEqual((plan["concurrency"], plan["chosen"]), (1, 2))
