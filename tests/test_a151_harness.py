"""Tests for 3.15.1 W1-S5: mixed-team dispatch (A.2/A.3) + result header (C.3)
+ honest transport (C.4).  Focused unit tests around the functions added to
harness.py; full integration with real vendor processes is out of scope here.

Stdlib unittest only: CI runs the suite without pytest installed.
"""
import shutil
import tempfile
import threading
import time as _time
import unittest
from pathlib import Path
from unittest import mock

from crewforeman_mcp.harness import (
    VendorProcessRegistry,
    _record_transport,
    _result_cost_header,
    merge_vendor_results,
    parse_workers,
    split_slices_for_workers,
)


def _produce_task_files(workspace, task, allowed):
    """Write this worker's own slice files (merge-verifier contract).

    The merge verifies fresh per-assignment output against a
    dispatch-time snapshot: a silent spy would fail verification and
    trigger a retry.  Only single-token ``- <name>`` bullet lines naming
    one of *allowed* are produced, so a worker never writes outside its
    own assignment.
    """
    try:
        base = Path(str(workspace))
    except Exception:
        return
    try:
        names = []
        for line in str(task or "").splitlines():
            stripped = line.strip()
            if not stripped.startswith("- "):
                continue
            token = stripped[2:].strip()
            if (token in (allowed or ())
                    and token and "/" not in token
                    and not token.startswith(".")):
                names.append(token)
        for name in names:
            target = base / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("produced\n", encoding="utf-8")
    except Exception:
        pass


# ---- C.3: result header cost fields ---------------------------------

class TestResultCostHeader(unittest.TestCase):
    def test_record_cost_fields_shown_not_unknown(self):
        run = {"estimated_cost_usd": 0.001447, "cost_source": "vendor",
               "usage_unknown_reason": "no session log"}
        head = _result_cost_header(run)
        self.assertIn("cost: 0.001447 (vendor)", head)
        self.assertNotIn("unknown", head)

    def test_no_cost_falls_back_to_unknown(self):
        run = {"estimated_cost_usd": None, "cost_source": "unknown",
               "usage_unknown_reason": "no session log"}
        head = _result_cost_header(run)
        self.assertIn("cost: unknown", head)

    def test_session_logs_keeps_token_line(self):
        run = {"estimated_cost_usd": 0.5, "cost_source": "session_logs",
               "tokens_in": 10, "cache_read_tokens": 2, "tokens_out": 5}
        head = _result_cost_header(run)
        self.assertIn("tokens:", head)
        self.assertIn("est. cost", head)

    def test_cost_zero_is_shown(self):
        run = {"estimated_cost_usd": 0.0, "cost_source": "vendor"}
        head = _result_cost_header(run)
        self.assertIn("cost: 0", head)
        self.assertIn("(vendor)", head)


# ---- C.4: honest transport ------------------------------------------

class TestRecordTransport(unittest.TestCase):
    def test_mimo_from_transport_name(self):
        self.assertEqual(_record_transport({"transport_name": "mimo"}), "mimo")

    def test_mimo_from_target_provider(self):
        class T:
            provider = "mimo"
        self.assertEqual(_record_transport({"target": T()}), "mimo")

    def test_dsh_headless_default(self):
        self.assertEqual(
            _record_transport({"transport_name": "headless"}), "headless")

    def test_sdk_transport(self):
        self.assertEqual(_record_transport({"transport_name": "sdk"}), "sdk")

    def test_dsh_target_not_mimo(self):
        class T:
            provider = "deepseek-official"
        self.assertEqual(_record_transport({"target": T(),
                                            "transport_name": "headless"}),
                         "headless")


# ---- A.2: workers parsing + disjoint slice fan-out + merge ----------

class TestMixedTeamDispatch(unittest.TestCase):
    def test_parse_workers_mixed(self):
        args = {"workers": [
            {"provider": "mimo", "agents": 2},
            {"provider": "deepseek", "agents": 2},
        ]}
        workers = parse_workers(args)
        self.assertEqual(len(workers), 2)
        self.assertEqual(workers[0]["vendor"], "mimo")
        self.assertEqual(workers[1]["vendor"], "dsh")
        self.assertEqual(workers[0]["agents"], 2)

    def test_parse_workers_absent_backward_compat(self):
        self.assertEqual(parse_workers({}), [])
        self.assertEqual(parse_workers({"prompt": "x"}), [])

    def test_split_slices_disjoint(self):
        workers = parse_workers({"workers": [
            {"provider": "mimo", "agents": 2},
            {"provider": "deepseek", "agents": 2},
        ]})
        slices = ["s1", "s2", "s3", "s4"]
        split_slices_for_workers(workers, slices)
        all_assigned = [s for w in workers for s in w["slices"]]
        self.assertEqual(sorted(all_assigned), sorted(slices))
        # disjoint: no slice appears in two workers
        self.assertEqual(len(all_assigned), len(set(all_assigned)))
        self.assertEqual(len(workers[0]["slices"]), 2)
        self.assertEqual(len(workers[1]["slices"]), 2)

    def test_merge_combined_result(self):
        r1 = {"vendor": "mimo", "status": "ok", "answer": "A",
              "tokens_in": 10, "tokens_out": 5, "total_tokens": 15,
              "estimated_cost_usd": 0.001, "cost_source": "vendor"}
        r2 = {"vendor": "dsh", "status": "ok", "answer": "B",
              "tokens_in": 20, "tokens_out": 10, "total_tokens": 30,
              "estimated_cost_usd": 0.002, "cost_source": "vendor"}
        merged = merge_vendor_results([r1, r2])
        self.assertEqual(merged["status"], "ok")
        self.assertAlmostEqual(merged["estimated_cost_usd"], 0.003, places=6)
        self.assertEqual(merged["tokens_in"], 30)
        self.assertEqual(len(merged["per_vendor"]), 2)
        self.assertEqual(len(merged["answers"]), 2)

    def test_merge_one_failure_keeps_other(self):
        r1 = {"vendor": "mimo", "status": "error", "error": "boom",
              "estimated_cost_usd": None}
        r2 = {"vendor": "dsh", "status": "ok", "answer": "B",
              "estimated_cost_usd": 0.002, "cost_source": "vendor"}
        merged = merge_vendor_results([r1, r2])
        self.assertEqual(merged["status"], "partial")
        self.assertEqual(len(merged["errors"]), 1)
        self.assertEqual(merged["errors"][0]["vendor"], "mimo")
        self.assertEqual(len(merged["answers"]), 1)
        self.assertFalse(merged["cost_known"])
        self.assertIsNone(merged["estimated_cost_usd"])
        self.assertEqual(merged["priced_cost_subtotal_usd"], 0.002)


# ---- A.3: lifecycle (cancel both, failure isolation, usage) --------

class _FakeProc:
    def __init__(self, pid=1234, alive=True):
        self.pid = pid
        self._alive = alive
        self.terminated = False

    def poll(self):
        return None if self._alive else 0

    def terminate(self):
        self.terminated = True
        self._alive = False


class TestVendorLifecycle(unittest.TestCase):
    def test_status_shows_each_worker(self):
        reg = VendorProcessRegistry()
        reg.register("w0", "mimo", 2, concurrency_limit=4)
        reg.register("w1", "dsh", 2, concurrency_limit=8)
        st = reg.status()
        self.assertEqual(len(st), 2)
        vendors = {s["vendor"] for s in st}
        self.assertEqual(vendors, {"mimo", "dsh"})
        for s in st:
            self.assertIn("agents", s)
            self.assertIn("last_tool", s)

    def test_cancel_stops_both_process_trees(self):
        reg = VendorProcessRegistry()
        p0, p1 = _FakeProc(100), _FakeProc(200)
        reg.register("w0", "mimo", 2, proc=p0)
        reg.register("w1", "dsh", 2, proc=p1)
        with mock.patch("crewforeman_mcp.harness.platforms.descendant_pids", return_value=[]), \
                mock.patch("crewforeman_mcp.harness.platforms.kill_tree"), \
                mock.patch("crewforeman_mcp.harness.platforms.terminate_tree"):
            cancelled = reg.cancel_all()
        self.assertEqual(set(cancelled), {"w0", "w1"})
        self.assertTrue(p0.terminated and p1.terminated)

    def test_worker_registered_after_cancel_is_stopped(self):
        reg = VendorProcessRegistry()
        reg.register("late", "mimo", 1)
        reg.cancel_all()
        proc = _FakeProc(101)
        with mock.patch("crewforeman_mcp.harness.platforms.descendant_pids", return_value=[]), \
                mock.patch("crewforeman_mcp.harness.platforms.kill_tree"), \
                mock.patch("crewforeman_mcp.harness.platforms.terminate_tree"):
            self.assertFalse(reg.attach_proc("late", proc))
        self.assertTrue(proc.terminated)

    def test_one_failure_keeps_other_running(self):
        reg = VendorProcessRegistry()
        reg.register("w0", "mimo", 2)
        reg.register("w1", "dsh", 2)
        reg.record_failure("w0", "vendor crash")
        surv = reg.survivors()
        self.assertEqual(surv, ["w1"])
        st = {s["key"]: s for s in reg.status()}
        self.assertEqual(st["w0"]["status"], "failed")
        self.assertEqual(st["w0"]["failure"], "vendor crash")
        self.assertEqual(st["w1"]["status"], "registered")

    def test_resume_args_mimo_uses_session_flag(self):
        reg = VendorProcessRegistry()
        reg.register("w0", "mimo", 2, session_id="abc", checkpoint="/cp0")
        reg.register("w1", "dsh", 2, checkpoint="/cp1")
        args = {a["key"]: a for a in reg.resume_args()}
        self.assertEqual(args["w0"]["session_flag"], "-s")
        self.assertEqual(args["w0"]["session_id"], "abc")
        self.assertNotIn("session_flag", args["w1"])

    def test_per_vendor_usage_recorded(self):
        reg = VendorProcessRegistry()
        reg.register("w0", "mimo", 2, concurrency_limit=4)
        reg.register("w1", "dsh", 2, concurrency_limit=8)
        reg.record_usage("w0", tokens_in=100, tokens_out=50, cost=0.001)
        reg.record_usage("w1", tokens_in=200, tokens_out=80, cost=0.002)
        totals = reg.usage_totals()
        self.assertAlmostEqual(
            totals["w0"]["usage"]["estimated_cost_usd"], 0.001, places=6)
        self.assertAlmostEqual(
            totals["w1"]["usage"]["estimated_cost_usd"], 0.002, places=6)
        self.assertEqual(totals["w0"]["concurrency_limit"], 4)
        self.assertEqual(totals["w1"]["concurrency_limit"], 8)

        reg.record_usage("w1", tokens_in=10, cost_known=False, subtotal=0.004)
        partial = reg.usage_totals()["w1"]["usage"]
        self.assertIsNone(partial["estimated_cost_usd"])
        self.assertFalse(partial["cost_known"])
        self.assertEqual(partial["priced_cost_subtotal_usd"], 0.006)


# ---- W2-S1: live mixed-team dispatch loop wiring ----

def _w2_extract_slices(task_text):
    out = []
    for line in task_text.splitlines():
        line = line.strip()
        if line.startswith("- s"):
            out.append(line[2:].strip())
    return out


class TestMixedDispatch(unittest.TestCase):
    def test_fans_out_both_vendors_concurrently_on_disjoint_slices(self):
        from crewforeman_mcp import harness as H
        calls, lock = [], threading.Lock()
        state = {"active": 0, "max_active": 0}

        def fake_execute(cfg, workspace, task, **kw):
            with lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            _time.sleep(0.05)
            vendor = "mimo" if kw.get("transport_name") == "mimo" else "dsh"
            _produce_task_files(workspace, task, {"s0", "s1", "s2", "s3"})
            with lock:
                state["active"] -= 1
                calls.append({"vendor": vendor, "task": task})
            return {"status": "ok", "answer": "done-%s" % vendor,
                    "tokens_in": 10, "tokens_out": 5,
                    "estimated_cost_usd": 0.01,
                    "session_logs": ["log-%s" % vendor],
                    "session_id": "sess-%s" % vendor}

        limits = {"mimo": 4, "deepseek": 8}
        tmp = tempfile.mkdtemp(prefix="a151-fanout-")
        self.addCleanup(shutil.rmtree, tmp, True)
        # The pre-dispatch quota probe would otherwise invoke the real
        # vendor binaries (no fakes are configured here); it has its own
        # dedicated tests, so stub it healthy and exercise the dispatch.
        with mock.patch.object(H, "_quota_probe_targets",
                               return_value=None), \
                mock.patch.object(H, "_execute_once", fake_execute), \
                mock.patch("crewforeman_mcp.config.vendor_agent_limits",
                           lambda cfg: dict(limits)):
            workers = H.parse_workers({"workers": [
                {"provider": "mimo", "agents": 8},
                {"provider": "deepseek", "agents": 8}]})
            run = {}
            merged = H._dispatch_mixed_workers(
                None, tmp, "BASE TASK", workers, run=run,
                slices=["s0", "s1", "s2", "s3"])
        self.assertEqual(state["max_active"], 2)
        self.assertEqual({c["vendor"] for c in calls}, {"mimo", "dsh"})
        by_v = {c["vendor"]: set(_w2_extract_slices(c["task"]))
                for c in calls}
        self.assertEqual(by_v["mimo"], {"s0", "s2"})
        self.assertEqual(by_v["dsh"], {"s1", "s3"})
        self.assertFalse(by_v["mimo"] & by_v["dsh"])
        self.assertEqual(merged["status"], "ok")
        self.assertEqual(len(merged["per_vendor"]), 2)
        self.assertAlmostEqual(merged["estimated_cost_usd"], 0.02, places=6)
        self.assertTrue(any("done-mimo" in str(a.get("answer"))
                            for a in merged["answers"]))
        self.assertTrue(any("done-dsh" in str(a.get("answer"))
                            for a in merged["answers"]))
        self.assertEqual(set(merged["session_logs"]), {"log-mimo", "log-dsh"})
        self.assertEqual(run["usage_by_vendor"]["mimo"]["tokens_in"], 10)
        self.assertAlmostEqual(run["cost_by_vendor"]["dsh"], 0.01, places=6)
        self.assertEqual(run["vendor_limits"], limits)
        ra = {a["key"]: a for a in run["worker_resume"]}
        self.assertEqual(ra["w0"]["session_flag"], "-s")
        self.assertEqual(ra["w0"]["session_id"], "sess-mimo")

    def test_one_vendor_failure_keeps_survivor_and_records_error(self):
        from crewforeman_mcp import harness as H

        def fake_execute(cfg, workspace, task, **kw):
            if kw.get("transport_name") == "mimo":
                raise RuntimeError("mimo crash")
            _produce_task_files(workspace, task, {"a", "b"})
            return {"status": "ok", "answer": "dsh-alive",
                    "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.002, "session_logs": []}

        tmp = tempfile.mkdtemp(prefix="a151-survivor-")
        self.addCleanup(shutil.rmtree, tmp, True)
        # Stub the pre-dispatch quota probe healthy (see the fanout test:
        # no fake vendor binaries are configured here).
        with mock.patch.object(H, "_quota_probe_targets",
                               return_value=None), \
                mock.patch.object(H, "_execute_once", fake_execute):
            workers = H.parse_workers({"workers": [
                {"provider": "mimo", "agents": 4},
                {"provider": "deepseek", "agents": 4}]})
            run = {}
            merged = H._dispatch_mixed_workers(
                None, tmp, "T", workers, run=run, slices=["a", "b"])
        self.assertIn("dsh-alive", str(merged.get("answer")))
        # A sibling failure is never an overall builder "ok": the merge is
        # partial and the failed slice stays eligible for focused recovery.
        self.assertEqual(merged["status"], "partial")
        self.assertTrue(merged.get("partial"))
        self.assertTrue(any("mimo crash" in str(e.get("error"))
                            for e in merged["errors"]))
        st = {s["key"]: s for s in merged["vendor_registry_status"]}
        self.assertEqual(st["w0"]["status"], "failed")
        self.assertEqual(st["w0"]["failure"], "mimo crash")
        self.assertNotEqual(st["w1"]["status"], "failed")

    def test_cancel_all_stops_both_workers(self):
        from crewforeman_mcp import harness as H
        orig = H.VendorProcessRegistry.cancel_all
        spy_calls = []

        def spy(self):
            spy_calls.append(1)
            return orig(self)

        def fake_execute(cfg, workspace, task, **kw):
            cc = kw.get("cancel_check")
            self.assertIsNotNone(cc)
            self.assertTrue(cc())
            _produce_task_files(workspace, task, {"x", "y"})
            return {"status": "cancelled", "answer": "",
                    "estimated_cost_usd": 0.0}

        tmp = tempfile.mkdtemp(prefix="a151-cancel-")
        self.addCleanup(shutil.rmtree, tmp, True)
        # Stub the pre-dispatch quota probe healthy (see the fanout test:
        # no fake vendor binaries are configured here).
        with mock.patch.object(H, "_quota_probe_targets",
                               return_value=None), \
                mock.patch.object(H.VendorProcessRegistry, "cancel_all", spy), \
                mock.patch.object(H, "_execute_once", fake_execute):
            workers = H.parse_workers({"workers": [
                {"provider": "mimo", "agents": 2},
                {"provider": "deepseek", "agents": 2}]})
            merged = H._dispatch_mixed_workers(
                None, tmp, "T", workers, run={}, slices=["x", "y"],
                exec_kwargs={"cancel_check": lambda: True})
        self.assertEqual(len(spy_calls), 2)
        st = {s["key"]: s["status"] for s in merged["vendor_registry_status"]}
        self.assertEqual(st, {"w0": "cancelled", "w1": "cancelled"})


if __name__ == "__main__":
    unittest.main()
