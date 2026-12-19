"""depends_on must follow the resume chain (Bug C).

Mirrors tests/test_p31_queue_dependencies.py store/probe setup.  A run
paused at needs_input and later resumed under a new run id (linked by
``resumed_as`` on the old record) must gate dependents on the NEWEST run:
``finished`` accepts the needs_input pause, ``success`` does not.
"""

import os
import tempfile
import unittest

from crewforeman_mcp.admission import AdmissionStore


def _tmpdir(case, prefix="depchain-"):
    base = os.environ.get("TMPDIR") or os.getcwd()
    try:
        tmp = tempfile.TemporaryDirectory(prefix=prefix, dir=base)
    except OSError:
        tmp = tempfile.TemporaryDirectory(prefix=prefix, dir=os.getcwd())
    case.addCleanup(tmp.cleanup)
    return tmp.name


class DependsResumeChainTests(unittest.TestCase):
    def setUp(self):
        self.root = _tmpdir(self)
        self.clock = [1000.0]
        self.alive = {os.getpid()}
        self.probe = {}
        self.store = AdmissionStore(
            os.path.join(self.root, "queue"),
            heartbeat_seconds=30, lease_seconds=90,
            now=lambda: self.clock[0],
            pid_alive=lambda pid: pid in self.alive,
            dependency_probe=self.probe)

    def _state(self, depends_on, policy):
        return self.store.dependency_state(
            {"depends_on": depends_on, "depends_on_policy": policy})

    def test_finished_accepts_needs_input_pause(self):
        self.probe["old"] = {"status": "done", "progress": "needs_input"}
        state = self._state("old", "finished")
        self.assertEqual(state["state"], "ready")
        self.assertEqual(state["terminal"], "needs_input")
        self.assertEqual(state["dependency"], "old")
        self.assertIn("paused", str(state.get("detail") or "").lower())

    def test_success_waits_on_needs_input_pause(self):
        self.probe["old"] = {"status": "done", "progress": "needs_input"}
        state = self._state("old", "success")
        self.assertEqual(state["state"], "waiting")
        self.assertEqual(state["dependency"], "old")

    def test_status_needs_input_variants(self):
        self.probe["old"] = {"status": "needs_input"}
        self.assertEqual(self._state("old", "finished")["state"], "ready")
        self.assertEqual(self._state("old", "finished")["terminal"],
                         "needs_input")
        self.assertEqual(self._state("old", "success")["state"], "waiting")

    def test_chain_classifies_newest_run(self):
        self.probe["old"] = {
            "status": "done", "progress": "needs_input",
            "resumed_as": "new"}
        self.probe["new"] = {"status": "running"}
        # Newest run still running: both policies wait on the new id.
        for policy in ("success", "finished"):
            state = self._state("old", policy)
            self.assertEqual(state["state"], "waiting", policy)
            self.assertEqual(state["dependency"], "new", policy)
        # Newest run pauses at needs_input: finished accepts, success waits.
        self.probe["new"] = {"status": "done", "progress": "needs_input"}
        state = self._state("old", "finished")
        self.assertEqual(state["state"], "ready")
        self.assertEqual(state["terminal"], "needs_input")
        self.assertEqual(state["dependency"], "new")
        state = self._state("old", "success")
        self.assertEqual(state["state"], "waiting")
        self.assertEqual(state["dependency"], "new")
        # Newest run succeeds: both policies are ready on the new id.
        self.probe["new"] = {"status": "done", "progress": "finished"}
        for policy in ("success", "finished"):
            state = self._state("old", policy)
            self.assertEqual(state["state"], "ready", policy)
            self.assertEqual(state["dependency"], "new", policy)

    def test_revive_repoints_waiting_dependent(self):
        self.probe["old"] = {"status": "done", "progress": "needs_input"}
        self.store.enqueue("waiting-dependent", depends_on="old",
                           depends_on_policy="finished")
        revived = self.store.revive_dependents("new", source_run_id="old")
        self.assertIn("waiting-dependent", revived)
        record = self.store._load_item("waiting-dependent")
        self.assertEqual(record["depends_on"], "new")
        self.assertEqual(record["depends_on_policy"], "finished")
        self.assertEqual(record["revived_from"], "old")
        self.assertEqual(record["status"], "queued")

    def test_revive_still_revives_error_parked_dependent(self):
        self.probe["old"] = {"status": "error", "error": "boom"}
        # Enqueue before the failure is visible to validation would need a
        # live dependency; park the dependent directly instead.
        self.probe["old"] = {"status": "running"}
        self.store.enqueue("parked-dependent", depends_on="old",
                           depends_on_policy="success")
        record = self.store._load_item("parked-dependent")
        record["status"] = "error"
        record["error"] = "dependency failed"
        record["parked_on_dependency"] = "old"
        self.store._save_item("parked-dependent", record)
        revived = self.store.revive_dependents("new", source_run_id="old")
        self.assertIn("parked-dependent", revived)
        record = self.store._load_item("parked-dependent")
        self.assertEqual(record["status"], "queued")
        self.assertEqual(record["depends_on"], "new")
        self.assertEqual(record["depends_on_policy"], "success")


class StatusProbeChainTests(unittest.TestCase):
    """Production _status_probe must surface resumed_as from the run record
    even when a job status file also exists (jobs stamps the run record)."""

    def test_probe_merges_resumed_as_from_run_record(self):
        import json as _json

        from crewforeman_mcp.admission import _status_probe

        root = _tmpdir(self)
        jobs_dir = os.path.join(root, "jobs")
        runs_dir = os.path.join(root, "runs")
        os.makedirs(jobs_dir)
        os.makedirs(runs_dir)
        with open(os.path.join(jobs_dir, "old.status.json"), "w") as fh:
            _json.dump({"status": "needs_input",
                        "progress": "needs_input"}, fh)
        with open(os.path.join(runs_dir, "old.json"), "w") as fh:
            _json.dump({"status": "needs_input", "resumed_as": "new"}, fh)
        probe = _status_probe({"jobs_dir": jobs_dir, "log_dir": runs_dir})
        data = probe("old")
        self.assertEqual(data["resumed_as"], "new")
        self.assertEqual(data["progress"], "needs_input")


if __name__ == "__main__":
    unittest.main()
