"""Round 4a-5 lane R15: spawn gates + worker startup refuse in-flight cancel.

X2-B1: both detached-spawn gates (``_dispatch_admitted``,
``start_job._spawn_record``) and the worker startup self-check
(``_run_job_impl``) consulted only the TERMINAL ``status == "cancelled"``.
While cancel is IN FLIGHT -- ``cancel_job`` has persisted
``progress="cancelling"`` + ``cancel_requested`` but the terminal write has
not landed -- a spawn proceeds, ``set_child_pid`` yields to the intent so the
worker runs UNREGISTERED, and, detached into its own session
(``platforms.popen_kwargs``), no cancel signal ever reaches it: a true
escapee.  Each test FAILS on the pre-fix code (spawn attempted / handler
invoked) and passes once the gates consult ``_cancel_intent_present``.

Run under a hard timeout, e.g. from ``repo/``::

    perl -e 'alarm 120; exec @ARGV' -- python3 -m unittest \\
        tests.test_r4a5_cancel_spawn_gate
"""

import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from crewforeman_mcp import jobs  # noqa: E402

# Byte-shape of cancel_job's intent write (jobs.cancel_job): status stays
# non-terminal while progress + cancel_requested mark the in-flight cancel.
INTENT_STATE = {
    "status": "running",
    "progress": "cancelling",
    "cancel_requested": "2026-11-22T12:00:00+00:00",
    "cancel_reason": "r4a5-test",
}


def _run_id(idx):
    return "20261122-1300%02d-c47d1%d" % (idx % 100, idx % 10)


def _make_cfg(tmp_path):
    return types.SimpleNamespace(jobs_dir=str(tmp_path / "jobs"),
                                 log_dir=str(tmp_path / "runs"))


def _write_status(cfg, run_id, state):
    jobs_dir = Path(cfg.jobs_dir)
    jobs_dir.mkdir(parents=True, exist_ok=True)
    path = jobs_dir / (run_id + ".status.json")
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def _read_status(cfg, run_id):
    path = Path(cfg.jobs_dir) / (run_id + ".status.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _write_spec(cfg, run_id, tool="probe_tool"):
    jobs_dir = Path(cfg.jobs_dir)
    jobs_dir.mkdir(parents=True, exist_ok=True)
    path = jobs_dir / (run_id + ".job.json")
    path.write_text(json.dumps({"run_id": run_id, "tool": tool, "args": {}}),
                    encoding="utf-8")
    return path


class CancelSpawnGateCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="r15-gate-")
        self.tmp_path = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._patched = []
        self.addCleanup(self._unpatch_all)

    def _patch(self, obj, name, value):
        self._patched.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def _unpatch_all(self):
        for obj, name, value in reversed(self._patched):
            try:
                setattr(obj, name, value)
            except Exception:
                pass
        self._patched = []

    def test_dispatch_admitted_refuses_inflight_intent(self):
        """Claimed-record dispatch must not spawn past a visible intent."""
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(1)
        spec = _write_spec(cfg, run_id)
        _write_status(cfg, run_id, dict(INTENT_STATE))
        calls = []
        self._patch(jobs, "_spawn_worker",
                    lambda *a, **k: calls.append((a, k)) or
                    types.SimpleNamespace(pid=424242))
        out = jobs._dispatch_admitted({"spec_path": str(spec)}, cfg)
        self.assertIsNone(out, "dispatch spawned despite in-flight cancel")
        self.assertEqual(calls, [],
                         "worker spawn attempted while intent visible: %r"
                         % (calls,))

    def test_run_job_impl_stops_on_inflight_intent(self):
        """A worker starting under a visible intent must stop, not run."""
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(2)
        spec = _write_spec(cfg, run_id)
        _write_status(cfg, run_id, dict(INTENT_STATE))
        invoked = []
        jobs.run_job(str(spec), {"probe_tool": lambda args: invoked.append(
            args)}, cfg)
        self.assertEqual(invoked, [],
                         "handler invoked despite in-flight cancel: %r"
                         % (invoked,))

    def test_gate_predicate_sees_midflight_state(self):
        """The mid-flight byte-shape reads intent-true, terminal-false."""
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(3)
        path = _write_status(cfg, run_id, dict(INTENT_STATE))
        self.assertTrue(jobs._cancel_intent_present(path),
                        "intent helper blind to cancel_job's mid-flight write")
        self.assertFalse(jobs._status_is_cancelled(path),
                         "terminal-only gate must stay False mid-flight "
                         "(this pins why the intent leg is needed)")

    def test_normal_queued_status_still_spawns(self):
        """No over-refusal: a clean queued record still dispatches."""
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(4)
        spec = _write_spec(cfg, run_id)
        _write_status(cfg, run_id, {"status": "queued", "progress": "queued"})
        calls = []
        self._patch(jobs, "_spawn_worker",
                    lambda *a, **k: calls.append((a, k)) or
                    types.SimpleNamespace(pid=424243))
        out = jobs._dispatch_admitted({"spec_path": str(spec)}, cfg)
        self.assertIsNotNone(out, "clean dispatch refused (over-refusal)")
        self.assertEqual(len(calls), 1,
                         "clean dispatch must spawn exactly once: %r"
                         % (calls,))
        self.assertEqual(_read_status(cfg, run_id).get("pid"), 424243)


if __name__ == "__main__":
    unittest.main()
