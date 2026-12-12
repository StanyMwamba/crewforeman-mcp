"""Round 4a: mixed `workers` schema + vendor-slot lifecycle (item 5).

Covers (REVIEW_CODEX_R3 BLOCKING item 5):

- The public MCP schema publishes the mixed ``workers`` field on BOTH tool
  names (``crewforeman`` and the ``harness_deepseek`` alias share the
  input schema; the alias must not lose the field).
- Vendor slots are actually reserved and released in the job lifecycle:
  saturation is driven through the queue — a second same-vendor job waits
  while the vendor's slots are held and proceeds after the release, while
  another vendor is never blocked.  A mixed ``workers`` job holds one slot
  per vendor.

Every test fails on the pre-R4a code (no ``workers`` in the schema; the
queue never takes or frees vendor slots).
"""

import json
import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path

from crewforeman_mcp import admission as A
from crewforeman_mcp import concurrency as C
from crewforeman_mcp import server as S


class _Cfg(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


class TestWorkersSchemaOnBothToolNames(unittest.TestCase):
    """``workers`` (and ``muse_contributor_ok``) on crewforeman + alias."""

    def _schema(self, name):
        for tool in S.TOOLS:
            if tool.get("name") == name:
                return tool.get("inputSchema") or {}
        self.fail("tool %r not listed" % name)

    def test_workers_on_crewforeman(self):
        props = self._schema("crewforeman").get("properties") or {}
        self.assertIn("workers", props,
                      "crewforeman must publish the mixed workers schema")

    def test_workers_on_harness_deepseek_alias(self):
        props = self._schema("harness_deepseek").get("properties") or {}
        self.assertIn("workers", props,
                      "the harness_deepseek alias must publish the mixed "
                      "workers schema (old code omitted it there)")
        self.assertEqual(
            props["workers"], self._schema("crewforeman")
            .get("properties", {}).get("workers"))

    def test_muse_contributor_ok_on_both_names(self):
        for name in ("crewforeman", "harness_deepseek"):
            props = self._schema(name).get("properties") or {}
            self.assertIn("muse_contributor_ok", props,
                          "%s must publish muse_contributor_ok" % name)


class _QueueRoot(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = str(Path(self.tmp.name) / "queue")
        self.cfg = _Cfg({"state_dir": self.tmp.name,
                         "reserve_resume_slot": True})
        self.store = A.AdmissionStore(self.root)
        self.controller = A.AdmissionController(self.cfg, store=self.store)
        self.controller.capacity = 8
        # One mimo slot (saturation), plenty of dsh slots.
        self.controller._vendor_slots = C.VendorSlots(
            limits={"mimo": 1, "dsh": 8})
        self.controller.vendor_slots()  # bind for store release hooks
        self.spawned = []

    def _spawn(self, record):
        self.spawned.append(record.get("work_id"))

    def submit(self, work_id, vendor=None, workers=None):
        pipeline = {}
        if vendor is not None:
            pipeline["vendor"] = vendor
        if workers is not None:
            pipeline["workers"] = workers
        return self.controller.submit(
            work_id, run_id="run-%s" % work_id, tool="crewforeman",
            spawn=self._spawn,
            pipeline=pipeline or None)


class TestVendorSlotSaturationThroughQueue(_QueueRoot):
    """Second same-vendor job waits while slots are held, proceeds after."""

    def test_same_vendor_waits_then_proceeds_after_release(self):
        first = self.submit("w1", vendor="mimo")
        self.assertEqual(first.get("state"), "started")
        self.assertEqual(self.spawned, ["w1"])
        second = self.submit("w2", vendor="mimo")
        self.assertEqual(second.get("state"), "queued",
                        "second mimo job must wait while the mimo slot is "
                        "held (old code never held slots)")
        self.assertEqual(self.spawned, ["w1"])
        # Release the first job through the queue lifecycle: the slot
        # frees and the dispatcher starts the waiter.
        self.store.release("w1", status="done")
        started = self.controller.run_once(spawn=self._spawn)
        self.assertTrue(
            any((r or {}).get("work_id") == "w2" for r in started),
            "w2 must start after the mimo slot is released: %r" % started)
        self.assertIn("w2", self.spawned)

    def test_other_vendor_never_blocked(self):
        self.assertEqual(
            self.submit("m1", vendor="mimo").get("state"), "started")
        other = self.submit("d1", vendor="dsh")
        self.assertEqual(other.get("state"), "started",
                        "a running mimo job must never block a dsh job")
        self.assertEqual(sorted(self.spawned), ["d1", "m1"])
        # Releasing one vendor never frees the other vendor's slot count.
        self.store.release("m1", status="done")
        blocked = self.submit("m2", vendor="mimo")
        self.assertEqual(blocked.get("state"), "started")

    def test_spawn_failure_releases_the_slot(self):
        def _boom(record):
            raise RuntimeError("spawn failed")

        # A started job whose spawn blows up must give its vendor slot
        # back: the next same-vendor submit starts immediately.
        with self.assertRaises(RuntimeError):
            self.controller.submit(
                "w1", run_id="run-w1", tool="crewforeman", spawn=_boom,
                pipeline={"vendor": "mimo"})
        nxt = self.submit("w2", vendor="mimo")
        self.assertEqual(
            nxt.get("state"), "started",
            "the failed spawn must have released the mimo slot")
        self.assertIn("w2", self.spawned)

    def test_mixed_job_holds_one_slot_per_vendor(self):
        self.assertEqual(self.submit("m1", vendor="mimo").get("state"),
                         "started")
        mixed = self.submit("mx", workers=[{"provider": "mimo"},
                                           {"provider": "deepseek"}])
        self.assertEqual(
            mixed.get("state"), "queued",
            "a mixed mimo+dsh job must wait while the mimo slot is held")
        self.store.release("m1", status="done")
        started = self.controller.run_once(spawn=self._spawn)
        self.assertTrue(
            any((r or {}).get("work_id") == "mx" for r in started),
            "mixed job proceeds once every vendor slot is free: %r"
            % (started,))


class TestDetachedReleaseFreesVendorSlot(_QueueRoot):
    """Detached releases free the vendor slot (Codex R4A blocking R3 #5).

    A detached worker builds a fresh ``AdmissionStore`` that never binds
    ``VendorSlots``, so on the old code ``release``/``fail`` deleted the
    lease while the in-memory slot count leaked: the next same-vendor
    submit stayed queued forever.  Each test drops the process-global
    binding (simulating the detached process's empty registry) and
    releases/reclaims through a fresh, never-bound store — exactly like
    the detached paths in ``jobs.py`` — then requires the next
    same-vendor job to start.
    """

    def _detach(self):
        """Fresh store with an empty slot registry (a detached process)."""
        A._VENDOR_SLOTS_BY_ROOT.pop(self.store.root, None)
        return A.AdmissionStore(self.root)

    def _fencing_token(self, work_id):
        item = self.store._load_item(work_id)
        self.assertIsNotNone(item, "queue item %r must exist" % work_id)
        return item.get("fencing_token")

    def test_detached_completion_frees_vendor_slot(self):
        self.assertEqual(
            self.submit("w1", vendor="mimo").get("state"), "started")
        self.assertEqual(
            self.submit("w2", vendor="mimo").get("state"), "queued")
        token = self._fencing_token("w1")
        # Exactly like jobs.py _admission_note_status: release WITH the
        # fencing token, through a store that never bound VendorSlots.
        self._detach().release("w1", status="done", token=token)
        started = self.controller.run_once(spawn=self._spawn)
        self.assertTrue(
            any((r or {}).get("work_id") == "w2" for r in started),
            "a detached completion (with token) must free the mimo slot: "
            "w2 never started: %r" % (started,))
        self.assertIn("w2", self.spawned)

    def test_detached_cancel_frees_vendor_slot(self):
        self.assertEqual(
            self.submit("w1", vendor="mimo").get("state"), "started")
        self.assertEqual(
            self.submit("w2", vendor="mimo").get("state"), "queued")
        # Exactly like jobs.py cancel_job: release with status=cancelled
        # and NO fencing token, through a store that never bound slots.
        self._detach().release("w1", status="cancelled")
        started = self.controller.run_once(spawn=self._spawn)
        self.assertTrue(
            any((r or {}).get("work_id") == "w2" for r in started),
            "a detached cancel (no token) must free the mimo slot: w2 "
            "never started: %r" % (started,))
        self.assertIn("w2", self.spawned)

    def test_reclamation_frees_vendor_slot(self):
        self.assertEqual(
            self.submit("w1", vendor="mimo").get("state"), "started")
        # Expire w1's lease on disk (dead holder), then reclaim through a
        # fresh, never-bound store like a detached reaper would.
        lease_path = os.path.join(self.store.leases_dir, "w1.json")
        with open(lease_path, "r", encoding="utf-8") as handle:
            lease = json.load(handle)
        lease["lease_until_ts"] = 0.0
        lease["lease_until"] = "1970-01-01T00:00:00+00:00"
        # A lease is reclaimed only when its holder is gone: point it at a
        # pid that has already exited.
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        lease["pid"] = dead.pid
        with open(lease_path, "w", encoding="utf-8") as handle:
            json.dump(lease, handle)
        reclaimed = self._detach().reclaim()
        self.assertTrue(
            any((item or {}).get("work_id") == "w1" for item in reclaimed),
            "the expired w1 lease must be reclaimed: %r" % (reclaimed,))
        nxt = self.submit("w2", vendor="mimo")
        self.assertEqual(
            nxt.get("state"), "started",
            "a reclaimed lease must free the mimo slot: w2 stayed %r"
            % (nxt.get("state"),))


class _PublicRoot(unittest.TestCase):
    """Public ``jobs.start_job`` submission (R4a-3 R3#5).

    The pre-R4a-3 code built the queue ``pipeline`` from
    ``pipeline_info`` only, so production jobs carried no ``workers``
    and no ``vendor`` into the queue record and bypassed per-vendor
    slot accounting entirely.  These tests submit through the real
    public ``start_job`` entry (never ``controller.submit`` directly)
    with a stubbed ``Popen`` (no process is ever launched) and require
    the record to carry the resolved worker set, saturation to hold a
    same-vendor waiter, and detached release to free it.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "ws").mkdir()
        (self.root / "jobs").mkdir()
        (self.root / "state").mkdir()
        from crewforeman_mcp import jobs as J
        from crewforeman_mcp.config import load_config
        self._J = J
        cfg = load_config(include_file=False)
        cfg._values.update({
            "state_dir": str(self.root / "state"),
            "jobs_dir": str(self.root / "jobs"),
            "harness_workspace": str(self.root / "ws"),
            "max_harness_jobs": 8,
            "reserve_resume_slot": True,
            "admission_heartbeat_seconds": 30.0,
            "admission_lease_seconds": 90.0,
            "mimo_max_concurrent_agents": 1,
        })
        self.cfg = cfg
        from unittest import mock
        self._mock = mock
        proc = mock.Mock()
        # A live pid: the queue lease counts a holder only while its pid
        # is alive, so the stubbed spawn must look like a live worker.
        proc.pid = os.getpid()
        proc.poll.return_value = None
        popen = mock.patch.object(J.subprocess, "Popen",
                                  return_value=proc)
        self.addCleanup(popen.stop)
        popen.start()
        from crewforeman_mcp import admission as _A
        # The queue root mirrors start_job's store layout
        # (state_dir/queue).
        self._store = _A.AdmissionStore(
            str(self.root / "state" / "queue"),
            heartbeat_seconds=30.0, lease_seconds=90.0)

    def _submit(self, workers, tag="parts"):
        # Distinct prompts per submit: identical prompt+workspace share
        # one request fingerprint and dedupe to the live job.
        run_ids = []
        text = self._J.start_job(
            "harness_deepseek",
            {"prompt": "Build the %s." % tag,
             "workspace": str(self.root / "ws"),
             "workers": workers,
             "wait_seconds": 0},
            cfg=self.cfg, wait=0,
            on_start=lambda run_id, _status: run_ids.append(run_id))
        return text, (run_ids[0] if run_ids else None)

    def _record_for_run(self, run_id):
        # Queue items are keyed by the queue work id, which equals the
        # run id for fresh submits (the status file's work id is the
        # admission lease id, a different namespace).
        return self._store._load_item(run_id)

    def _status_for_run(self, run_id):
        path = self.root / "jobs" / (run_id + ".status.json")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def test_public_submission_persists_worker_set(self):
        _text, run_id = self._submit(
            [{"provider": "mimo", "agents": 1},
             {"provider": "deepseek", "agents": 1}])
        self.assertTrue(run_id)
        record = self._record_for_run(run_id)
        self.assertIsNotNone(
            record, "the queue record must exist for the public submit")
        providers = sorted(
            str(entry.get("provider") or "")
            for entry in (record.get("workers") or [])
            if isinstance(entry, dict))
        self.assertEqual(
            providers, ["deepseek", "mimo"],
            "the queue record must carry the resolved mixed worker set "
            "(old code persisted no workers): %r" % (record.get("workers"),))
        from crewforeman_mcp import admission as _A
        self.assertEqual(sorted(_A._record_vendors(record)),
                         ["dsh", "mimo"])

    def test_public_saturation_and_detached_release(self):
        from unittest import mock
        from crewforeman_mcp import resources as resources_mod
        ample = mock.patch.object(
            resources_mod, "detect_resources",
            return_value={"effective_cpus": 12,
                          "total_ram_bytes": 16 << 30,
                          "cpu_measured": True, "ram_measured": True})
        self.addCleanup(ample.stop)
        ample.start()
        from crewforeman_mcp import admission as _A
        _text1, run1 = self._submit([{"provider": "mimo", "agents": 1}],
                                       tag="one")
        self.assertEqual(self._status_for_run(run1).get("status"),
                         "running")
        _text2, run2 = self._submit([{"provider": "mimo", "agents": 1}],
                                       tag="two")
        self.assertEqual(
            self._status_for_run(run2).get("status"), "queued",
            "the second mimo job must wait while the mimo slot is held "
            "(old code bypassed slot accounting): %r" % (_text2,))
        _text3, run3 = self._submit([{"provider": "deepseek", "agents": 1}],
                                       tag="three")
        self.assertEqual(
            self._status_for_run(run3).get("status"), "running",
            "a dsh job must never wait on the held mimo slot")
        mixed_text, mixed_run = self._submit(
            [{"provider": "mimo", "agents": 1},
             {"provider": "deepseek", "agents": 1}], tag="mixed")
        self.assertEqual(
            self._status_for_run(mixed_run).get("status"), "queued",
            "a mixed job must wait while ANY of its vendors is held")
        # Detached completion releases through a fresh store, exactly
        # like the detached worker path in jobs.py.
        A._VENDOR_SLOTS_BY_ROOT.pop(self._store.root, None)
        fresh = A.AdmissionStore(self._store.root)
        rec1 = self._record_for_run(run1)
        fresh.release(rec1.get("work_id"), status="done",
                      token=rec1.get("fencing_token"))
        controller = A.AdmissionController(self.cfg, store=fresh)
        launched = []
        started = controller.run_once(
            spawn=lambda record: launched.append(
                (record or {}).get("run_id")))
        self.assertTrue(
            any((item or {}).get("run_id") == run2 for item in started),
            "the waiter must start after the detached release: %r"
            % (started,))
        self.assertIn(run2, launched)
        rec2 = self._record_for_run(run2)
        self.assertEqual((rec2 or {}).get("status"), "running")


if __name__ == "__main__":
    unittest.main()
