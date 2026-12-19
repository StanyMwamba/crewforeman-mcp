"""Any-number manual sizing (brief A): no fixed 64/10 caps. Stdlib only."""
import contextlib, io, json, math, unittest
from unittest import mock
from crewforeman_mcp import authority, capacity, config, crosscheck, quality, server
from crewforeman_mcp import team_sizing as sizing
from crewforeman_mcp.config import Config

RES = {"effective_cpus": 11, "total_ram_bytes": 64 << 30}  # 9-slot host

def cfg(**kw):
    base = {"capacity_resources": dict(RES)}
    base.update(kw)
    return base

class AnyNumberWavesTest(unittest.TestCase):
    def test_explicit_large_waves(self):
        for n in (50, 100, 200):
            with self.subTest(n=n):
                r = quality.choose_agents("write code and tests", [], explicit=n, concurrency=9)
                waves = r["waves"]
                self.assertEqual(r["subagents"], n)
                self.assertTrue(all(1 <= w <= 9 for w in waves))
                self.assertEqual(len(waves), math.ceil(n / 9))
                self.assertEqual(sum(waves), n)
    def test_large_max_waves_keeps_concurrency(self):
        eff = capacity.effective_capacity(cfg(max_waves=1000))
        self.assertEqual(eff["concurrency"], 9)
        self.assertEqual(eff["max_waves"], 1000)
        self.assertEqual(capacity.normalised_max_waves(1000), 1000)

class TeamSizingTest(unittest.TestCase):
    def test_prepare_manual_keeps_200_automatic_strips(self):
        args = {"subagents": 200, "crosscheck_crews": 20, "crosscheck_crew_size": 30}
        clean = sizing.prepare(args, cfg(team_sizing_policy="manual"))
        self.assertEqual(clean["subagents"], 200)
        self.assertEqual(clean["crosscheck_crews"], 20)
        auto = sizing.prepare(args, cfg(team_sizing_policy="automatic"))
        self.assertNotIn("subagents", auto)
        self.assertNotIn("crosscheck_crews", auto)
    def test_snapshot_slots_le_host(self):
        with mock.patch.object(sizing, "available_memory", return_value=1 << 40), \
             mock.patch.object(sizing, "accelerators", return_value={}):
            snap = sizing.snapshot(cfg(team_sizing_policy="manual", max_waves=1000))
        self.assertLessEqual(snap["slots"], 9)
        self.assertLessEqual(snap["host_slots"], 9)

class CrosscheckTest(unittest.TestCase):
    def test_unbounded_crews_and_size(self):
        c = crosscheck.normalise_config(
            {"mode": "crosscheck", "crosscheck_crews": 20, "crosscheck_crew_size": 30}, {})
        self.assertEqual(c["subagents"], 600)
        self.assertEqual(sum(c["crew_sizes"]), 600)
        self.assertEqual(len(c["crew_sizes"]), 20)

class SchemaTest(unittest.TestCase):
    def test_no_maximum_for_crews_or_size(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            server.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}})
        tools = json.loads(out.getvalue())["result"]["tools"]
        harness = [t for t in tools if t["name"] == "harness_deepseek"][0]
        props = harness["inputSchema"]["properties"]
        self.assertNotIn("maximum", props["crosscheck_crews"])
        self.assertNotIn("maximum", props["crosscheck_crew_size"])
        self.assertEqual(props["crosscheck_crews"].get("minimum"), 2)
        self.assertEqual(props["crosscheck_crew_size"].get("minimum"), 1)

class ConfigCoerceTest(unittest.TestCase):
    def test_ranges(self):
        self.assertEqual(config._coerce("max_waves", 11), 11)
        self.assertEqual(config._coerce("max_waves", 1000), 1000)
        self.assertEqual(config._coerce("max_explicit_subagents_ceiling", 65), 65)
        self.assertEqual(config._coerce("max_explicit_subagents_ceiling", 100000), 100000)
        self.assertIsNone(config._coerce("max_explicit_subagents_ceiling", None))
        self.assertIsNone(config._coerce("max_explicit_subagents_ceiling", "auto"))
        self.assertIsNone(config._coerce("max_explicit_subagents_ceiling", ""))
        for key, bad in (("max_waves", 0), ("max_waves", -1), ("max_waves", True), ("max_waves", 1.5),
                         ("max_explicit_subagents_ceiling", 0), ("max_explicit_subagents_ceiling", -1),
                         ("max_explicit_subagents_ceiling", True), ("max_explicit_subagents_ceiling", 1.5)):
            with self.subTest(key=key, bad=bad):
                with self.assertRaises(ValueError):
                    config._coerce(key, bad)

class CapacitySemanticsTest(unittest.TestCase):
    def test_ceiling_still_tightens_and_default_derived(self):
        self.assertEqual(capacity.effective_capacity(cfg(
            max_explicit_subagents=100, max_explicit_subagents_ceiling=64))["max_explicit_subagents"], 64)
        self.assertEqual(capacity.effective_capacity(cfg())["max_explicit_subagents"], 36)
        eff = capacity.effective_capacity(cfg(max_waves=20))
        self.assertEqual(eff["max_explicit_subagents"], 180)
        self.assertEqual(eff["concurrency"], 9)
    def test_no_clamps(self):
        self.assertEqual(capacity.normalised_ceiling(100000), 100000)
        self.assertEqual(capacity.normalised_max_waves(9999), 9999)
        self.assertEqual(capacity.normalised_max_waves(True), capacity.TOTAL_WAVES)
        self.assertIsNone(capacity.normalised_ceiling(True))

class AuthorityManualTest(unittest.TestCase):
    def test_manual_envelope_200(self):
        import tempfile, pathlib
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td) / "ws"; ws.mkdir()
            values = {"harness_workspace": str(ws), "sandbox": "workspace-write",
                      "reviewer_sandbox": "read-only", "job_max_seconds": 7200.0,
                      "job_max_cost_usd": None, "default_subagents": 4,
                      "subagent_soft_cap": 8, "max_explicit_subagents": 8,
                      "allowed_workspace_roots": [str(ws)], "allow_writing_reviewer": False,
                      "team_sizing_policy": "manual",
                      "capacity_resources": dict(RES)}
            env = authority.direct({"workspace": str(ws), "subagents": 200}, Config(values))
            self.assertEqual(env.max_agents, 200)

if __name__ == "__main__":
    unittest.main()
