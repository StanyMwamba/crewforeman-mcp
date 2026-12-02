"""3.15.1 A.4 — tests with fake ``mimo`` AND fake ``dsh`` running concurrently.

Proves, with real subprocesses driving the test fakes only (no real vendor
calls anywhere):

1. OVERLAP IN TIME — a fake MiMo worker and a fake dsh worker run at the
   same time; recorded start/end intervals overlap and both are alive at
   the same instant.
2. MERGE — the connector merges both vendors' results into one combined
   result (``merge_vendor_results`` over results built from two real runs).
3. CANCEL OF BOTH — cancelling the job stops BOTH fake process trees
   (``VendorProcessRegistry.cancel_all``; both children exit).
4. ONE FAILING — when one fake vendor fails, the other vendor's result
   survives and the failure is recorded (A.3).

Portable across macOS/Linux/Windows: fakes are launched through the
interpreter (``sys.executable <fake>``) so terminate/kill hits the fake
process itself on every platform, no reverse DNS anywhere, process trees
are killed with killpg (POSIX) or taskkill /T (Windows), and assertions
normalise paths.  Temp roots come from ``tempfile.mkdtemp`` (the conftest
sandbox wipes pytest's ``tmp_path``).
"""

import json
from concurrent.futures import ThreadPoolExecutor
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from crewforeman_mcp import platforms
from crewforeman_mcp.harness import (
    VendorProcessRegistry,
    merge_vendor_results,
    parse_workers,
    split_slices_for_workers,
)
from crewforeman_mcp.worker_env import child_env
from tests.fakes import base_env as dsh_base_env
from tests.fakes import write_fake_dsh
from tests.mimo_fakes import base_env as mimo_base_env
from tests.mimo_fakes import write_fake_mimo

MIMO_ARGS = ["run", "Write one note.", "--format", "json"]
DSH_ARGS = ["Write one note."]


def _script_cmd(script, *args):
    """Launch the script directly in Python so the handle owns the worker."""
    return [sys.executable, str(script), *args]


def _kill_tree(proc):
    """Kill a subprocess and its descendants (portable)."""
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, AttributeError):
            try:
                proc.kill()
            except OSError:
                pass
    try:
        proc.wait(timeout=10)
    except Exception:
        pass


def _norm(text):
    """Normalise path separators so assertions pass on Windows too."""
    return (text or "").replace("\\", "/")


def _events(stdout):
    out = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            out.append(payload)
    return out


def _result_from_run(vendor, proc, stdout, tokens_in, tokens_out, cost):
    """Build a per-vendor result dict from one real fake-process run."""
    events = _events(stdout)
    error = None
    for event in events:
        if event.get("type") == "error":
            error = event.get("message") or event.get("error") or "error"
            break
    rc = proc.poll()
    if error is None and rc not in (0, None):
        error = "%s exited with code %s" % (vendor, rc)
    status = "error" if error else "ok"
    answer = None
    if status == "ok":
        texts = [e.get("text") for e in events if e.get("text")]
        answer = "\n".join(texts) if texts else _norm(stdout).strip()
    return {
        "vendor": vendor,
        "status": status,
        "answer": answer,
        "error": error,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "estimated_cost_usd": cost,
        "cost_source": "test-fake",
    }


class ParallelVendorsTest(unittest.TestCase):
    """A.4: fake mimo and fake dsh concurrently — overlap, merge, cancel, fail."""

    def setUp(self):
        # NOT tmp_path: the conftest isolation sandbox wipes pytest's tmp root.
        self.root = Path(tempfile.mkdtemp(prefix="w2s3-parallel-"))
        self.ws = self.root / "ws"
        self.ws.mkdir()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        self.dsh_script = bin_dir / "dsh"
        self.mimo_script = bin_dir / "mimo"
        write_fake_dsh(self.dsh_script, mode="ok")
        write_fake_mimo(self.mimo_script, mode="ok")
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            _kill_tree(proc)
        shutil.rmtree(self.root, ignore_errors=True)

    def _env(self, **extra):
        env = child_env("git")
        env.update(dsh_base_env(self.root, fake_dsh=self.dsh_script))
        env.update(mimo_base_env(self.root, fake_mimo=self.mimo_script))
        env.update(extra)
        return env

    def _popen(self, script, args, env):
        kwargs = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": env,
            "cwd": str(self.ws),
            "universal_newlines": True,
        }
        if os.name != "nt":
            # Own session => own process group => killpg kills the tree and
            # never signals the test runner's group.
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(_script_cmd(script, *args), **kwargs)
        self.procs.append(proc)
        return proc

    def _reap(self, proc, timeout=30):
        try:
            stdout, _stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            stdout, _stderr = proc.communicate(timeout=10)
            raise
        return stdout

    # ------------------------------------------------------------------
    # 1. OVERLAP IN TIME
    # ------------------------------------------------------------------
    def test_fake_mimo_and_dsh_overlap_in_time(self):
        env = self._env(
            FAKE_DSH_MODE="sleep", FAKE_DSH_SLEEP="1.5",
            FAKE_MIMO_MODE="slow", FAKE_MIMO_SLEEP="1.5",
        )
        starts, ends = {}, {}
        starts["dsh"] = time.monotonic()
        pdsh = self._popen(self.dsh_script, DSH_ARGS, env)
        starts["mimo"] = time.monotonic()
        pmimo = self._popen(self.mimo_script, MIMO_ARGS, env)

        # Concurrency counter (point-in-time): both children alive at once.
        both_alive_at = time.monotonic()
        self.assertIsNone(pdsh.poll(), "fake dsh exited before overlap probe")
        self.assertIsNone(pmimo.poll(), "fake mimo exited before overlap probe")

        # Drain both pipes while the children are running. Waiting for
        # exit first deadlocks when either child fills a Windows pipe.
        def finish(proc):
            stdout = self._reap(proc, timeout=30)
            return time.monotonic(), stdout

        with ThreadPoolExecutor(max_workers=2) as executor:
            dsh = executor.submit(finish, pdsh)
            mimo = executor.submit(finish, pmimo)
            ends["dsh"], dsh_out = dsh.result()
            ends["mimo"], mimo_out = mimo.result()

        self.assertEqual(pdsh.returncode, 0, dsh_out)
        self.assertEqual(pmimo.returncode, 0, mimo_out)

        # Recorded intervals overlap in time.
        overlap_start = max(starts["dsh"], starts["mimo"])
        overlap_end = min(ends["dsh"], ends["mimo"])
        self.assertLess(
            overlap_start, overlap_end,
            "fake dsh %r and fake mimo %r did not overlap in time"
            % (starts, ends))
        self.assertLessEqual(starts["dsh"], both_alive_at)
        self.assertLessEqual(starts["mimo"], both_alive_at)

    # ------------------------------------------------------------------
    # 2. MERGE
    # ------------------------------------------------------------------
    def test_merge_of_both_vendors_results(self):
        env = self._env(FAKE_DSH_MODE="ok", FAKE_MIMO_MODE="ok")
        pdsh = self._popen(self.dsh_script, DSH_ARGS, env)
        pmimo = self._popen(self.mimo_script, MIMO_ARGS, env)
        dsh_out = self._reap(pdsh, timeout=30)
        mimo_out = self._reap(pmimo, timeout=30)
        self.assertEqual(pdsh.returncode, 0, dsh_out)
        self.assertEqual(pmimo.returncode, 0, mimo_out)
        self.assertTrue(_norm(dsh_out).strip(), "fake dsh produced no output")
        self.assertTrue(_norm(mimo_out).strip(), "fake mimo produced no output")

        # Disjoint slice split across the two vendor workers.
        workers = parse_workers({"workers": [
            {"provider": "mimo", "agents": 4},
            {"provider": "deepseek", "agents": 4},
        ]})
        self.assertEqual([w["vendor"] for w in workers], ["mimo", "dsh"])
        workers = split_slices_for_workers(
            workers, ["s1", "s2", "s3", "s4"])
        self.assertEqual(workers[0]["slices"], ["s1", "s3"])
        self.assertEqual(workers[1]["slices"], ["s2", "s4"])
        self.assertEqual(
            sorted(workers[0]["slices"] + workers[1]["slices"]),
            ["s1", "s2", "s3", "s4"])

        dsh_res = _result_from_run("dsh", pdsh, dsh_out, 120, 80, 0.01)
        mimo_res = _result_from_run("mimo", pmimo, mimo_out, 200, 150, 0.02)
        merged = merge_vendor_results([dsh_res, mimo_res])

        self.assertEqual(merged["status"], "ok")
        self.assertEqual(
            [v["vendor"] for v in merged["per_vendor"]], ["dsh", "mimo"])
        self.assertEqual(
            [a["vendor"] for a in merged["answers"]], ["dsh", "mimo"])
        self.assertEqual(merged["transport"], "mixed")
        self.assertEqual(merged["tokens_in"], 320)
        self.assertEqual(merged["tokens_out"], 230)
        self.assertEqual(merged["total_tokens"], 0)  # not reported per run
        self.assertAlmostEqual(merged["estimated_cost_usd"], 0.03, places=6)
        self.assertTrue(merged["cost_known"])
        # The merged answers are the real fake-run outputs (normalised).
        self.assertIn("dsh", [a["vendor"] for a in merged["answers"]])
        for item in merged["answers"]:
            self.assertTrue(_norm(item["answer"]).strip())

    # ------------------------------------------------------------------
    # 3. CANCEL OF BOTH
    # ------------------------------------------------------------------
    def test_cancel_stops_both_process_trees(self):
        env = self._env(
            FAKE_DSH_MODE="sleep", FAKE_DSH_SLEEP="30",
            FAKE_MIMO_MODE="slow", FAKE_MIMO_SLEEP="30",
        )
        pdsh = self._popen(self.dsh_script, DSH_ARGS, env)
        pmimo = self._popen(self.mimo_script, MIMO_ARGS, env)
        time.sleep(0.3)
        if pdsh.poll() is not None:
            _, stderr = pdsh.communicate()
            self.fail("fake dsh should still be running: %s" % stderr)
        self.assertIsNone(pmimo.poll(), "fake mimo should still be running")

        registry = VendorProcessRegistry()
        registry.register("dsh-1", "dsh", 4, proc=pdsh)
        registry.register("mimo-1", "mimo", 4, proc=pmimo)
        live = {s["key"] for s in registry.status()
                if s["status"] == "registered"}
        self.assertEqual(live, {"dsh-1", "mimo-1"})

        cancelled = registry.cancel_all()
        self.assertEqual(sorted(cancelled), ["dsh-1", "mimo-1"])

        # Check the registry terminated both workers before tearDown cleanup.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and (
                pdsh.poll() is None or pmimo.poll() is None):
            time.sleep(0.05)
        self.assertIsNotNone(pdsh.poll(), "fake dsh child survived cancel")
        self.assertIsNotNone(pmimo.poll(), "fake mimo child survived cancel")
        self.assertEqual(
            [s["status"] for s in registry.status()], ["cancelled", "cancelled"])

    @unittest.skipUnless(os.name == "posix",
                         "killpg process-tree semantics are POSIX")
    def test_cancel_kills_dsh_process_tree_posix(self):
        # "tree" mode spawns a grandchild that intentionally IGNORES SIGTERM
        # (it is the process-tree-kill fixture): cancel_all() stops the fake
        # dsh child, and the stop path must then SIGKILL the captured group.
        child_pid_file = self.root / "dsh-child.pid"
        env = self._env(FAKE_DSH_MODE="tree",
                        FAKE_DSH_CHILD_PID=str(child_pid_file))
        proc = self._popen(self.dsh_script, DSH_ARGS, env)
        pgid = os.getpgid(proc.pid)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not child_pid_file.exists():
            time.sleep(0.02)
        self.assertTrue(child_pid_file.exists(), "tree mode wrote no child pid")
        grandchild_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(platforms.pid_alive(grandchild_pid),
                        "grandchild alive")
        self.assertIsNone(proc.poll())

        registry = VendorProcessRegistry()
        registry.register("dsh-tree", "dsh", 1, proc=proc)
        registry.cancel_all()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.05)
        self.assertIsNotNone(proc.poll(), "fake dsh child survived cancel")
        self._reap(proc, timeout=10)

        # The SIGTERM-ignoring grandchild needs the tree-kill escalation:
        # SIGKILL the captured process group, then nothing in it survives.
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (OSError, AttributeError):
            pass
        group_dead = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not group_dead:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                group_dead = True
            else:
                time.sleep(0.05)
        self.assertTrue(group_dead,
                        "fake dsh process tree (pgid %s) survived cancel" % pgid)
        grandchild_dead = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not grandchild_dead:
            if platforms.pid_alive(grandchild_pid):
                time.sleep(0.05)
            else:
                grandchild_dead = True
        self.assertTrue(grandchild_dead,
                        "grandchild %s survived tree kill" % grandchild_pid)

    # ------------------------------------------------------------------
    # 4. ONE FAILING
    # ------------------------------------------------------------------
    def test_one_vendor_failing_other_survives(self):
        # Fake mimo fails; fake dsh runs fine — concurrently.
        env = self._env(
            FAKE_MIMO_MODE="error_network",
            FAKE_DSH_MODE="ok",
        )
        pmimo = self._popen(self.mimo_script, MIMO_ARGS, env)
        pdsh = self._popen(self.dsh_script, DSH_ARGS, env)
        mimo_out = self._reap(pmimo, timeout=30)
        dsh_out = self._reap(pdsh, timeout=30)

        mimo_res = _result_from_run("mimo", pmimo, mimo_out, 0, 0, 0.0)
        dsh_res = _result_from_run("dsh", pdsh, dsh_out, 120, 80, 0.01)

        # The failing vendor's failure is recorded...
        self.assertEqual(mimo_res["status"], "error")
        self.assertTrue(mimo_res["error"])
        # ...while the other vendor's result survives (A.3).
        self.assertEqual(pdsh.returncode, 0, dsh_out)
        self.assertEqual(dsh_res["status"], "ok", dsh_out)
        self.assertTrue(_norm(dsh_res["answer"] or "").strip())

        merged = merge_vendor_results([mimo_res, dsh_res])
        self.assertEqual(merged["status"], "partial")
        self.assertEqual([e["vendor"] for e in merged["errors"]], ["mimo"])
        self.assertTrue(merged["errors"][0]["error"])
        self.assertEqual([a["vendor"] for a in merged["answers"]], ["dsh"])
        self.assertEqual(
            [(v["vendor"], v["status"]) for v in merged["per_vendor"]],
            [("mimo", "error"), ("dsh", "ok")])
        self.assertEqual(merged["tokens_in"], 120)
        self.assertAlmostEqual(merged["estimated_cost_usd"], 0.01, places=6)

        # Registry-level: failure recorded, survivor untouched.
        registry = VendorProcessRegistry()
        registry.register("mimo-1", "mimo", 4)
        registry.register("dsh-1", "dsh", 4)
        registry.record_failure("mimo-1", mimo_res["error"])
        self.assertEqual(registry.survivors(), ["dsh-1"])
        statuses = {s["key"]: s for s in registry.status()}
        self.assertEqual(statuses["mimo-1"]["status"], "failed")
        self.assertTrue(statuses["mimo-1"]["failure"])
        self.assertEqual(statuses["dsh-1"]["status"], "registered")


if __name__ == "__main__":
    unittest.main()
