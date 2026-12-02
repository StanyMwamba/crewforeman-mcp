"""Round 4a-5 slice W1-5: detached-cancel sync + PID identity.

Public-tool tests (``crewforeman_cancel``): cancel during spawn, cancel
covering crosscheck-fix-style vendor registrations, stale/unreadable
identity refused, and no signals to foreign or recycled pids.  Each test
FAILS on the R4A4 code and passes once cancellation re-reads
registrations after the intent write, verifies identity fail-closed, and
rechecks before every signal.

Run under a hard timeout, e.g. from ``repo/``::

    perl -e 'alarm 240; exec @ARGV' -- python3 -m unittest \\
        tests.test_r4a5_cancel_pid
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from crewforeman_mcp import jobs  # noqa: E402
from crewforeman_mcp import platforms  # noqa: E402


def _run_id(idx):
    """A run id in the production shape ``YYYYMMDD-HHMMSS-xxxxxx``."""
    return "20261122-1200%02d-c47c1%d" % (idx % 100, idx % 10)


def _make_cfg(tmp_path):
    try:
        cfg = jobs.load_config()
    except Exception:
        cfg = None
    if cfg is not None:
        try:
            cfg.jobs_dir = str(tmp_path / "jobs")
            cfg.log_dir = str(tmp_path / "runs")
            return cfg
        except Exception:
            pass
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


def _write_run(cfg, run_id, record):
    runs_dir = Path(cfg.log_dir)
    runs_dir.mkdir(parents=True, exist_ok=True)
    path = runs_dir / (run_id + ".json")
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _typed_entry(proc, run_id, key="builder"):
    try:
        pgid = int(os.getpgid(proc.pid))
    except Exception:
        pgid = None
    return {"pid": proc.pid,
            "start_time": platforms.proc_start_time(proc.pid),
            "pgid": pgid, "run_id": run_id, "worker_key": key}


def _dead(proc, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if proc.poll() is not None:
            return True
        time.sleep(0.05)
    return proc.poll() is not None


class _Procs:
    """Spawned sleeper trees; everything is reaped at teardown."""

    def __init__(self):
        self.procs = []
        self.stray_pids = []

    def sleep(self, seconds=60):
        proc = subprocess.Popen(
            [sys.executable, "-c",
             "import time; time.sleep(%d)" % seconds],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
        self.procs.append(proc)
        return proc

    def parent_with_child(self, marker, seconds=60):
        code = (
            "import os, pathlib, subprocess, sys, time; "
            "child = subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(%d)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
            "stderr=subprocess.DEVNULL, start_new_session=os.name != 'nt'); "
            "pathlib.Path(sys.argv[1]).write_text(str(child.pid)); "
            "time.sleep(%d)" % (seconds, seconds))
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(marker)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **platforms.popen_kwargs())
        self.procs.append(proc)
        return proc

    def cleanup(self):
        for proc in self.procs:
            try:
                if proc.poll() is None:
                    try:
                        platforms.terminate_tree(proc.pid, timeout=2.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            except Exception:
                pass
        for proc in self.procs:
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        for pid in self.stray_pids:
            try:
                if platforms.pid_alive(pid):
                    try:
                        os.kill(pid, 15)
                    except OSError:
                        pass
            except Exception:
                pass
        end = time.time() + 5.0
        for pid in self.stray_pids:
            while time.time() < end:
                try:
                    alive = platforms.pid_alive(pid)
                except Exception:
                    alive = False
                if not alive:
                    break
                time.sleep(0.05)
            try:
                if platforms.pid_alive(pid):
                    os.kill(pid, 9)
            except Exception:
                pass


def _public_cancel(run_id, cfg):
    """Cancel through the public crewforeman_cancel tool.

    Returns ``(result, via)`` where ``via`` names the entry point used.
    Falls back to :func:`jobs.cancel_job` (the detached-cancel
    implementation behind the tool) only when no public cancel entry
    point resolves.
    """
    server = None
    try:
        from crewforeman_mcp import server as _server
        server = _server
    except Exception:
        server = None
    if server is not None:
        names = ["crewforeman_cancel", "tool_cancel", "cancel"]
        try:
            extra = [n for n in dir(server) if "cancel" in n.lower()]
        except Exception:
            extra = []
        for name in names + [n for n in extra if n not in names]:
            try:
                fn = getattr(server, name, None)
            except Exception:
                continue
            if not callable(fn):
                continue
            shapes = (
                lambda f=fn: f({"job_id": run_id,
                                "reason": "r4a5-test"}, cfg),
                lambda f=fn: f(run_id, cfg),
                lambda f=fn: f(run_id, cfg=cfg),
            )
            for call in shapes:
                try:
                    return call(), "server." + name
                except TypeError:
                    continue
                except Exception:
                    break
    return (jobs.cancel_job(run_id, cfg=cfg, reason="r4a5-test"),
            "jobs.cancel_job")


_MISSING = object()


class CancelPidTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="r4a5-cancel-")
        self.tmp_path = Path(self._td.name)
        self.procs = _Procs()
        self._saved = []

    def tearDown(self):
        for obj, name, old in reversed(self._saved):
            try:
                if old is _MISSING:
                    try:
                        delattr(obj, name)
                    except AttributeError:
                        pass
                else:
                    setattr(obj, name, old)
            except Exception:
                pass
        self._saved = []
        try:
            self.procs.cleanup()
        finally:
            self._td.cleanup()

    def _patch(self, obj, name, value):
        old = getattr(obj, name, _MISSING)
        self._saved.append((obj, name, old))
        setattr(obj, name, value)

    def test_cancel_during_spawn_kills_late_registration(self):
        """A worker registering after cancel's snapshot must still die."""
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(1)
        first = self.procs.sleep()
        late = self.procs.sleep()
        _write_status(cfg, run_id, {
            "status": "running", "progress": "work",
            "vendor_pids": [_typed_entry(first, run_id)]})
        orig_kill = jobs._kill_vendor_trees
        raced = {"done": False}

        def _racing_kill(entries, run_id=None):
            try:
                return orig_kill(entries, run_id=run_id)
            finally:
                if not raced["done"]:
                    raced["done"] = True
                    # Simulate a spawn registering while cancel signals.
                    state = _read_status(cfg, run_id)
                    pids = state.get("vendor_pids")
                    if not isinstance(pids, list):
                        pids = []
                        state["vendor_pids"] = pids
                    pids.append(_typed_entry(late, run_id,
                                             key="crosscheck-fix"))
                    _write_status(cfg, run_id, state)

        self._patch(jobs, "_kill_vendor_trees", _racing_kill)
        _, via = _public_cancel(run_id, cfg)
        self.assertTrue(
            _dead(first), "first vendor worker survived cancel (%s)" % via)
        self.assertTrue(
            _dead(late), "worker registered during cancel escaped "
            "termination (%s)" % via)
        self.assertEqual(_read_status(cfg, run_id).get("status"),
                         "cancelled")

    def test_cancel_refuses_unreadable_identity(self):
        """An entry whose recorded marker is unreadable must not be hit."""
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(2)
        worker = self.procs.sleep()
        _write_status(cfg, run_id, {
            "status": "running", "progress": "work",
            "vendor_pids": [{"pid": worker.pid,
                             "start_time": "r4a5-recorded-marker",
                             "pgid": None, "run_id": run_id,
                             "worker_key": "builder"}]})
        self._patch(platforms, "proc_start_time", lambda pid: None)
        _, via = _public_cancel(run_id, cfg)
        self.assertIsNone(
            worker.poll(), "cancel signalled a worker whose identity "
            "was unverifiable (%s)" % via)

    def test_cancel_refuses_stale_job_pid_descendants(self):
        """Descendants must never be derived from an unverified job pid."""
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(3)
        marker = self.tmp_path / "stale-parent-descendant.pid"
        parent = self.procs.parent_with_child(marker)
        child = None
        end = time.time() + 10.0
        while time.time() < end and parent.poll() is None:
            try:
                child = int(marker.read_text())
                break
            except (OSError, ValueError):
                time.sleep(0.1)
        self.assertTrue(child and platforms.pid_alive(child),
                        "child process never appeared")
        self.procs.stray_pids.append(child)
        _write_status(cfg, run_id, {
            "status": "running", "progress": "work", "pid": parent.pid,
            "child_pid": parent.pid, "child_start_time": "stale-marker-r4a5",
            "child_pgid": None})
        _, via = _public_cancel(run_id, cfg)
        self.assertTrue(
            platforms.pid_alive(child),
            "descendant %d of a stale job pid was signalled (%s)" % (child, via))

    def test_verify_vendor_entry_fails_closed(self):
        """Identity matrix: valid verifies; mismatch/foreign/blank deny."""
        run_id = _run_id(4)
        worker = self.procs.sleep()
        good = _typed_entry(worker, run_id)
        if not good["start_time"]:
            # Marker-less host (e.g. sandboxed process table):
            # live-identity cases are unprovable, so assert the
            # fail-closed core with a fabricated recorded marker and NO
            # recorded process group (the Codex case: a recorded group
            # that still matches keeps verifying via the group check,
            # pinned by test_wrong_start_time_refuses).  Pre-fix the
            # no-group shape is accepted (FAIL); post-fix refused (PASS).
            fabricated = dict(good, start_time="r4a5-fabricated-marker",
                              pgid=None)
            self.assertFalse(jobs._verify_vendor_entry(
                fabricated, run_id=run_id)[0],
                "recorded-but-unverifiable identity without a process "
                "group was accepted")
            foreign = dict(fabricated, run_id="20261122-120005-dead00")
            self.assertFalse(jobs._verify_vendor_entry(
                foreign, run_id=run_id)[0], "foreign run id was accepted")
            return
        ok, _, _ = jobs._verify_vendor_entry(dict(good), run_id=run_id)
        self.assertTrue(ok, "valid registration refused")
        stale = dict(good, start_time="stale-marker-r4a5")
        self.assertFalse(
            jobs._verify_vendor_entry(stale, run_id=run_id)[0])
        foreign = dict(good, run_id="20261122-120005-dead00")
        self.assertFalse(
            jobs._verify_vendor_entry(foreign, run_id=run_id)[0])
        self._patch(platforms, "proc_start_time", lambda pid: None)
        refused = jobs._verify_vendor_entry(
            {"pid": worker.pid, "start_time": "recorded-marker",
             "pgid": None, "run_id": run_id}, run_id=run_id)[0]
        self.assertFalse(
            refused, "unreadable marker passed verification without "
            "a process group")

    def test_sdk_spawn_invokes_registration_callback(self):
        """SDK spawn must invoke the registration callback (transport)."""
        import inspect

        from crewforeman_mcp import transport as _transport
        self.assertIn(
            "on_spawn",
            inspect.signature(_transport.SdkClient.__init__).parameters,
            "SdkClient.__init__ has no on_spawn hook: SDK trees escape "
            "cancel")
        seen = {}

        class _FakeProc:
            pid = 424242
            stdin = stdout = stderr = None

            def poll(self):
                return None

        def _fake_popen(cmd, **kwargs):
            seen["cmd"] = cmd
            return _FakeProc()

        client = _transport.SdkClient(
            "dsh", str(self.tmp_path), popen_factory=_fake_popen,
            on_spawn=lambda p: seen.setdefault("proc", p))
        # Avoid starting reader threads against the fake proc.
        client._read_loop = lambda: None
        client._drain_stderr = lambda: None
        import threading as _th
        orig_thread = _th.Thread
        _th.Thread = lambda *a, **k: types.SimpleNamespace(
            start=lambda: None)
        try:
            client.start()
        finally:
            _th.Thread = orig_thread
        self.assertIsInstance(
            seen.get("proc"), _FakeProc,
            "SdkClient.start did not invoke on_spawn with the live Popen")

    def test_sdk_execution_forwards_proc_cb(self):
        """_sdk_execution must forward proc_cb (one mechanism)."""
        import inspect

        from crewforeman_mcp import harness as _harness
        self.assertIn(
            "proc_cb",
            inspect.signature(_harness._sdk_execution).parameters,
            "_sdk_execution drops proc_cb: SDK fixes bypass registration")

    def test_cancel_covers_crosscheck_fix_run_record_entry(self):
        """Run-record fix PIDs must die via public cancel (real loader).

        The fix entry lives ONLY in the run record on disk (the status
        file carries no vendor_pids); the real
        ``_run_record_vendor_entries`` must load it via ``store.find_run``
        -- no seam patching, so a dead loader fails this test.
        """
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(5)
        fix_worker = self.procs.sleep()
        _write_status(cfg, run_id, {"status": "running", "progress": "work",
                                    "vendor_pids": []})
        fix_entry = _typed_entry(fix_worker, run_id,
                                 key="crosscheck-fix-1")
        _write_run(cfg, run_id, {"id": run_id, "status": "running",
                                 "vendor_pids": [dict(fix_entry)]})
        _, via = _public_cancel(run_id, cfg)
        self.assertTrue(
            _dead(fix_worker),
            "crosscheck-fix worker from the run record survived cancel "
            "(%s)" % via)

    def test_cancel_descendant_recycle_refused(self):
        """A descendant pid recycled after the snapshot must not be hit."""
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(6)
        leader = self.procs.sleep()
        unrelated = self.procs.sleep()
        _write_status(cfg, run_id, {
            "status": "running", "progress": "work",
            "vendor_pids": [_typed_entry(leader, run_id)]})
        real_start = platforms.proc_start_time
        calls = {"n": 0}

        def _changing_start(pid):
            # Fully synthetic recycle: the snapshot sees one marker,
            # every later recheck sees another process behind the same
            # pid number. Host-independent: meaningful with or without
            # live markers.
            if int(pid) == int(unrelated.pid):
                calls["n"] += 1
                if calls["n"] == 1:
                    return "r4a5-snapshot-marker"
                return "recycled-marker-r4a5"
            return real_start(pid)

        self._patch(platforms, "proc_start_time", _changing_start)
        self._patch(platforms, "descendant_pids",
                    lambda pid: [unrelated.pid]
                    if int(pid) == int(leader.pid) else [])
        _, via = _public_cancel(run_id, cfg)
        self.assertTrue(
            _dead(leader), "verified leader survived cancel (%s)" % via)
        self.assertIsNone(
            unrelated.poll(),
            "recycled descendant pid %d was signalled (%s)"
            % (unrelated.pid, via))

    def test_spawn_registration_yields_to_intent(self):
        """set_child_pid must not register once cancel intent is visible."""
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(7)
        path = _write_status(cfg, run_id, {
            "status": "running", "progress": "cancelling",
            "cancel_requested": "2026-11-22T12:00:00+00:00",
            "cancel_reason": "r4a5-test", "child_pid": 111111})
        old = jobs._status_path
        jobs._status_path = str(path)
        try:
            self.assertTrue(
                hasattr(jobs, "_cancel_intent_present"),
                "no _cancel_intent_present helper: spawn/cancel race "
                "unsynced")
            self.assertTrue(jobs._cancel_intent_present(path))
            jobs.set_child_pid(222222)
        finally:
            jobs._status_path = old
        self.assertEqual(
            _read_status(cfg, run_id).get("child_pid"), 111111,
            "registration overwrote child_pid after cancel intent was "
            "visible")

    def test_sigterm_reverified_before_each_signal(self):
        """A typed target recycled after entry build must be skipped."""
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(8)
        worker = self.procs.sleep()
        entry = _typed_entry(worker, run_id)
        _write_status(cfg, run_id, {
            "status": "running", "progress": "work", "pid": worker.pid,
            "child_pid": worker.pid,
            "child_start_time": entry["start_time"],
            "child_pgid": entry["pgid"], "vendor_pids": []})
        # Simulate recycle between _typed_job_entries and the signal:
        # the re-verification fails even though the build-time check
        # passed.
        real_verify = jobs._verify_vendor_entry
        state = {"in_build": False}

        def _flaky_verify(ent, run_id=None):
            # Fail by default (recycled right after the build); pass
            # only while the entry list itself is being built, so every
            # other kill path sees recycled identity.
            if state["in_build"]:
                return real_verify(ent, run_id=run_id)
            return False, 0, None

        self._patch(jobs, "_verify_vendor_entry", _flaky_verify)
        orig_typed = jobs._typed_job_entries

        def _spy_typed(st, run_id=None):
            state["in_build"] = True
            try:
                return orig_typed(st, run_id=run_id)
            finally:
                state["in_build"] = False

        self._patch(jobs, "_typed_job_entries", _spy_typed)
        hits = []
        self._patch(jobs, "_signal_group",
                    lambda pid, sig, **kw: hits.append((pid, sig)) or True)
        self._patch(jobs, "_signal_pid_only",
                    lambda pid, sig: hits.append((pid, sig)) or True)
        _, via = _public_cancel(run_id, cfg)
        self.assertEqual(
            [h for h in hits if int(h[0]) == int(worker.pid)], [],
            "recycled typed target was signalled without "
            "re-verification (%s)" % via)
        self.assertIsNone(worker.poll())

    def test_stale_fallback_refuses_when_fresh_read_fails(self):
        """Wave-2 B3: an unreadable fresh status refuses, never verifies.

        The typed target verifies when the status is readable (marker or
        recorded-group path); once fresh reads fail mid-cancel (torn
        write, permissions), the re-verify must refuse instead of
        falling back to the stale pre-kill snapshot.  Pre-fix the
        worker dies (stale-verify signals); post-fix it survives.
        """
        cfg = _make_cfg(self.tmp_path)
        run_id = _run_id(11)
        worker = self.procs.sleep()
        try:
            pgid = int(os.getpgid(worker.pid))
        except Exception:
            pgid = None
        try:
            marker = platforms.proc_start_time(worker.pid)
        except Exception:
            marker = None
        _write_status(cfg, run_id, {
            "status": "running", "progress": "work",
            "pid": worker.pid, "child_pid": worker.pid,
            "child_start_time": marker or "r4a5-b3-recorded",
            "child_pgid": pgid})
        armed = {"on": False}
        orig_write = jobs.write_status

        def _arming_write(path, *args, **kwargs):
            try:
                fields = {}
                if args and isinstance(args[0], dict):
                    fields = dict(args[0])
                fields.update(kwargs)
                if (fields.get("progress") in ("cancelling", "cancelled")
                        or fields.get("cancel_requested")):
                    armed["on"] = True
            except Exception:
                pass
            return orig_write(path, *args, **kwargs)

        real_read_text = Path.read_text

        def _gated_read_text(self, *args, **kwargs):
            if armed["on"] and str(self).endswith(".status.json"):
                raise OSError("r4a5-unreadable-probe")
            return real_read_text(self, *args, **kwargs)

        self._patch(jobs, "write_status", _arming_write)
        self._patch(Path, "read_text", _gated_read_text)
        # Isolate the job-target re-verify path: the vendor kill would
        # otherwise reach the same pid through the legacy child_pid
        # fallback entry (verified from the intact loaded state).
        self._patch(jobs, "_kill_vendor_trees",
                    lambda entries, run_id=None: None)
        _, via = _public_cancel(run_id, cfg)
        self.assertTrue(armed["on"], "cancel never persisted intent")
        self.assertIsNone(
            worker.poll(), "cancel verified a typed target against the "
            "stale snapshot while the fresh status was unreadable (%s)"
            % via)


if __name__ == "__main__":
    unittest.main()
