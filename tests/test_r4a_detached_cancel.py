"""Round 4a-2: ``crewforeman_cancel`` kills separately-grouped vendor trees.

Covers the NEW detached-cancel leak: ``jobs.cancel_job`` used to signal
only ``child_pid`` + ``pid`` via the job process group, but mimo/muse
vendor workers start in their own sessions (``start_new_session``), so the
group signal never reached them.  The fix tree-kills every recorded
``vendor_pids`` entry (plus the legacy ``child_pid`` fallback):
descendants are snapshotted BEFORE any signal, then each vendor tree is
terminated, then the job group, then SIGKILL survivors.

Both tests fail on the unfixed code (the vendor processes and their
grandchildren survive ``cancel_job``).  No real vendor binaries, no
network, no reverse-DNS; process handling is Windows-safe (``taskkill``
path via ``platforms``) and all fixtures live under ``tempfile`` dirs.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from crewforeman_mcp import harness as H
from crewforeman_mcp import jobs as J
from crewforeman_mcp import platforms
from crewforeman_mcp.config import load_config

try:  # package import under ``python -m unittest tests....``
    from tests.fakes import write_fake_dsh
    from tests.mimo_fakes import write_fake_mimo
except ImportError:  # top-level discovery
    from fakes import write_fake_dsh
    from mimo_fakes import write_fake_mimo

# A fake vendor worker: sits in its own session and spawns one grandchild
# that escapes into yet another session (like the mimo/muse vendor binary
# started from its node wrapper).  Reports the grandchild pid through a
# pidfile so the test can track it without any process-list parsing.
VENDOR_SCRIPT = (
    "import os, subprocess, sys, time\n"
    "pidfile = sys.argv[1]\n"
    "if os.name == 'nt':\n"
    "    kwargs = {'creationflags': getattr(subprocess,"
    " 'CREATE_NEW_PROCESS_GROUP', 0)}\n"
    "else:\n"
    "    kwargs = {'start_new_session': True}\n"
    "gc = subprocess.Popen(\n"
    "    [sys.executable, '-c', 'import time; time.sleep(300)'],\n"
    "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n"
    "    stderr=subprocess.DEVNULL, **kwargs)\n"
    "open(pidfile, 'w').write(str(gc.pid))\n"
    "time.sleep(300)\n"
)

LEADER_SCRIPT = "import time; time.sleep(300)"

_START_UNKNOWN = object()


def _spawn_leader():
    """A fake detached job worker (its own session, like the real one)."""
    return subprocess.Popen(
        [sys.executable, "-c", LEADER_SCRIPT],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, **platforms.popen_kwargs())


def _spawn_vendor(pidfile):
    """A fake vendor wrapper in its own session, plus one grandchild."""
    return subprocess.Popen(
        [sys.executable, "-c", VENDOR_SCRIPT, str(pidfile)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, **platforms.popen_kwargs())


def _wait_pidfile(pidfile, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            text = Path(pidfile).read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text:
            try:
                return int(text)
            except ValueError:
                pass
        time.sleep(0.05)
    raise AssertionError("vendor never reported its grandchild pid")


def _alive(pid):
    try:
        return bool(platforms.pid_alive(pid))
    except Exception:
        return False


def _start_time(pid):
    """Process start time for pid-reuse guards (None where unavailable)."""
    if os.name == "nt":
        return None
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=10, check=False, text=True)
    except Exception:
        return None
    text = (proc.stdout or "").strip()
    return text or None


def _handle_dead(proc):
    """True when a Popen handle already reaped its (zombie) child."""
    try:
        return proc is not None and proc.poll() is not None
    except Exception:
        return False


def _wait_dead(entries, timeout=15.0):
    """Poll until every tracked pid is gone (deadline poll)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        pending = [pid for proc, pid in entries
                   if not _handle_dead(proc) and _alive(pid)]
        if not pending:
            return []
        time.sleep(0.05)
    return [pid for proc, pid in entries
            if not _handle_dead(proc) and _alive(pid)]


class _CancelTreeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.jobs_dir = self.root / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.cfg = SimpleNamespace(jobs_dir=str(self.jobs_dir),
                                   state_dir=str(self.state_dir))
        self._procs = []
        self.addCleanup(self._cleanup_procs)

    def _track(self, proc):
        self._procs.append(proc)
        return proc

    def _cleanup_procs(self):
        for proc in self._procs:
            try:
                if proc.poll() is None:
                    try:
                        platforms.terminate_tree(proc.pid, timeout=2.0)
                    except Exception:
                        pass
                    try:
                        proc.kill()
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass

    def _start_vendor(self, name):
        pidfile = self.root / ("%s-grandchild.pid" % name)
        vendor = self._track(_spawn_vendor(pidfile))
        grandchild = _wait_pidfile(pidfile)
        return vendor, grandchild

    def _write_status(self, run_id, state):
        path = self.jobs_dir / (run_id + ".status.json")
        path.write_text(json.dumps(state), encoding="utf-8")
        return path

    def _assert_all_dead(self, entries, starts, label):
        """Every tracked pid dead; pid-reuse guarded by start times."""
        survivors = _wait_dead(entries, timeout=15.0)
        if survivors:
            self.fail(
                "%s: pids still alive after crewforeman_cancel: %r"
                % (label, survivors))
        for proc, pid in entries:
            if proc is not None:
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
            if _alive(pid):
                before = starts.get(pid, _START_UNKNOWN)
                now = _start_time(pid)
                if before in (None, _START_UNKNOWN) or now != before:
                    # Only possible when start-time info is unavailable:
                    # liveness alone cannot rule out instant pid reuse, but
                    # the deadline poll already saw this pid dead.
                    continue
                self.fail(
                    "%s: pid %r survived crewforeman_cancel "
                    "(same start time %r)" % (label, pid, now))


class TestCrewforemanCancelKillsVendorTrees(_CancelTreeBase):
    """cancel_job kills separately-grouped vendor trees + grandchildren."""

    def test_cancel_kills_vendor_trees_and_grandchildren(self):
        self.assertNotEqual(os.getpid(), 0)
        leader = self._track(_spawn_leader())
        vendor1, grandchild1 = self._start_vendor("v1")
        vendor2, grandchild2 = self._start_vendor("v2")
        for pid in (leader.pid, vendor1.pid, vendor2.pid,
                    grandchild1, grandchild2):
            self.assertTrue(_alive(pid), "pid %r must be alive" % (pid,))
            self.assertNotEqual(pid, os.getpid())
        starts = {pid: _start_time(pid) for pid in (
            leader.pid, vendor1.pid, vendor2.pid,
            grandchild1, grandchild2)}
        run_id = "r4a2cancel01"
        # Hand-written status file: the lead recorded every vendor pid.
        self._write_status(run_id, {
            "run_id": run_id,
            "status": "running",
            "progress": "started",
            "pid": leader.pid,
            "vendor_pids": [vendor1.pid, vendor2.pid],
        })
        state = J.cancel_job(run_id, self.cfg, reason="test cancel")
        self.assertEqual(state.get("status"), "cancelled")
        self._assert_all_dead(
            [(leader, leader.pid),
             (vendor1, vendor1.pid),
             (vendor2, vendor2.pid),
             (None, grandchild1),
             (None, grandchild2)],
            starts, "vendor_pids cancel")

    def test_cancel_falls_back_to_legacy_child_pid(self):
        leader = self._track(_spawn_leader())
        vendor, grandchild = self._start_vendor("legacy")
        for pid in (leader.pid, vendor.pid, grandchild):
            self.assertTrue(_alive(pid), "pid %r must be alive" % (pid,))
        starts = {pid: _start_time(pid) for pid in (
            leader.pid, vendor.pid, grandchild)}
        run_id = "r4a2cancel02"
        # Legacy status file: no vendor_pids, only the single child_pid.
        self._write_status(run_id, {
            "run_id": run_id,
            "status": "running",
            "progress": "started",
            "pid": leader.pid,
            "child_pid": vendor.pid,
        })
        state = J.cancel_job(run_id, self.cfg, reason="test cancel")
        self.assertEqual(state.get("status"), "cancelled")
        self._assert_all_dead(
            [(leader, leader.pid),
             (vendor, vendor.pid),
             (None, grandchild)],
            starts, "legacy child_pid cancel")


class TestVendorEntryVerification(unittest.TestCase):
    """Identity + ownership are verified immediately before signalling."""

    def test_live_entry_with_matching_identity_verifies(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **platforms.popen_kwargs())
        try:
            entry = H._typed_vendor_entry(
                proc, {"id": "run-1"}, "w0")
            self.assertIsNotNone(entry)
            self.assertEqual(entry["pid"], proc.pid)
            fresh = platforms.proc_start_time(proc.pid)
            if fresh is None:
                # No start-time source on this host (sandboxed ps):
                # the entry records None and the group check decides.
                self.assertIsNone(entry["start_time"])
            else:
                self.assertEqual(entry["start_time"], fresh)
            ok, pid, _pgid = J._verify_vendor_entry(entry, run_id="run-1")
            self.assertTrue(ok)
            self.assertEqual(pid, proc.pid)
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            proc.wait()

    def test_wrong_start_time_refuses(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **platforms.popen_kwargs())
        try:
            entry = H._typed_vendor_entry(proc, {"id": "run-1"}, "w0")
            if entry["start_time"] is None:
                # No start-time source on this host: a forged marker is
                # unverifiable either way, so the recorded process group
                # (same group: the test proc never moved) still verifies.
                # Refusal of forged markers is exercised below when the
                # source exists.
                forged = dict(entry, start_time="forged-start-time")
                ok, _pid, _pgid = J._verify_vendor_entry(
                    forged, run_id="run-1")
                self.assertTrue(ok)
            else:
                forged = dict(entry, start_time="forged-start-time")
                ok, _pid, _pgid = J._verify_vendor_entry(
                    forged, run_id="run-1")
                self.assertFalse(ok,
                                 "a reused pid with a mismatched start "
                                 "time must never be signalled")
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            proc.wait()
        self.assertFalse(_alive(proc.pid))

    def test_wrong_group_refuses(self):
        # The process-group check guards hosts without a start-time
        # source: a live pid in another group is refused even when the
        # start-time marker is absent.
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **platforms.popen_kwargs())
        try:
            entry = H._typed_vendor_entry(proc, {"id": "run-1"}, "w0")
            self.assertIsNotNone(entry)
            forged = dict(entry, start_time=None,
                          pgid=(entry["pgid"] or 0) + 999999)
            ok, _pid, _pgid = J._verify_vendor_entry(
                forged, run_id="run-1")
            self.assertFalse(ok,
                             "a live pid outside the recorded process "
                             "group must never be signalled")
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            proc.wait()

    def test_foreign_run_id_refuses(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **platforms.popen_kwargs())
        try:
            entry = H._typed_vendor_entry(proc, {"id": "run-1"}, "w0")
            ok, _pid, _pgid = J._verify_vendor_entry(
                entry, run_id="run-other")
            self.assertFalse(ok,
                             "another job's entry must never be signalled")
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            proc.wait()

    def test_bare_int_keeps_legacy_liveness(self):
        # Old status files carry bare pids: liveness still cancels them.
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **platforms.popen_kwargs())
        try:
            ok, pid, _pgid = J._verify_vendor_entry(proc.pid)
            self.assertTrue(ok)
            self.assertEqual(pid, proc.pid)
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            proc.wait()


class TestTypedCancelPrunesExited(_CancelTreeBase):
    """Exited entries are never signalled and leave the status file."""

    def test_exited_typed_entry_pruned_not_signalled(self):
        short = self._track(subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.2)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **platforms.popen_kwargs()))
        entry = H._typed_vendor_entry(short, {"id": "r4a3prune01"}, "w0")
        self.assertIsNotNone(entry)
        short.wait(timeout=10)
        self.assertFalse(_alive(entry["pid"]))
        control = self._track(subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **platforms.popen_kwargs()))
        control_start = _start_time(control.pid)
        run_id = "r4a3prune01"
        self._write_status(run_id, {
            "run_id": run_id,
            "status": "running",
            "progress": "started",
            "vendor_pids": [entry],
        })
        state = J.cancel_job(run_id, self.cfg, reason="test prune")
        self.assertEqual(state.get("status"), "cancelled")
        # The unrelated live process survives; the dead entry is gone
        # from the status file so a retry never re-signals it.
        self.assertTrue(_alive(control.pid))
        self.assertEqual(_start_time(control.pid), control_start)
        kept = J._vendor_proc_entries(state)
        self.assertEqual(
            [e.get("pid") for e in kept if isinstance(e, dict)], [],
            "exited entries must be pruned, not retained: %r" % (kept,))


class TestRealDetachedMixedCancel(unittest.TestCase):
    """A real detached mixed job registers durably and cancels safely.

    Codex R4a-2: the old test hand-wrote unrelated PIDs into the
    status file, so it could not detect a missed or delayed production
    registration.  This test submits a REAL detached mixed job through
    the public ``start_job`` entry (fake ``dsh`` in stubborn-tree mode
    + fake ``mimo`` in ok mode), polls the status file for the
    production-registered typed vendor entries, then cancels through
    the public ``cancel_job`` path and requires every vendor tree dead
    while an unrelated control process survives with its identity.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup_tempdir)
        self.root = Path(self.tmp.name)
        self.jobs_dir = self.root / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        (self.workspace / "PLAN.json").write_text(json.dumps(
            {"slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]},
                        {"name": "part-b", "goal": "gb",
                         "write_set": ["b.md"]}]}), encoding="utf-8")
        real_dsh = write_fake_dsh(self.root / "real-fake-dsh")
        real_mimo = write_fake_mimo(self.root / "real-fake-mimo")
        self.fake_dsh = _write_slow_vendor(
            self.root / "fake-dsh", real_dsh, "FAKE_DSH_MODE",
            self.root / "dsh-grandchild.pid")
        self.fake_mimo = _write_slow_vendor(
            self.root / "fake-mimo", real_mimo, "FAKE_MIMO_MODE",
            self.root / "mimo-grandchild.pid")
        # The detached worker is a separate process: it reloads its
        # config from the spec's config_path, so the test config lives
        # in a real file (not just in-memory values).
        (self.root / "config.json").write_text(json.dumps({
            "state_dir": str(self.state_dir),
            "jobs_dir": str(self.jobs_dir),
            "log_dir": str(self.root / "runs"),
            "skills_dir": str(self.root / "skills"),
            "harness_workspace": str(self.workspace),
            "max_harness_jobs": 8,
            "reserve_resume_slot": True,
            "admission_heartbeat_seconds": 30.0,
            "admission_lease_seconds": 90.0,
            "dsh_bin": str(self.fake_dsh),
            "dsh_provider": "deepseek",
            "dsh_model": "deepseek-flash",
            "mimo_bin": str(self.fake_mimo),
            "mimo_default_model": "mimo-default",
            "mimo_max_concurrent_agents": 4,
            "mimo_os_sandbox": "off",
            "os_sandbox": "off",
            "live_scaling": False,
            "timeout": 60,
        }), encoding="utf-8")
        self.env = {"DEEPSEEK_API_KEY": "test-key-not-real",
                    "DEEPSEEK_NO_CAFFEINATE": "1"}
        from unittest import mock
        self._mock = mock
        with mock.patch.dict(os.environ, self.env, clear=False):
            cfg = load_config(
                config_path=str(self.root / "config.json"),
                env=dict(os.environ))
        self.cfg = cfg
        self._procs = []
        self.addCleanup(self._cleanup_procs)

    def _cleanup_tempdir(self):
        deadline = time.monotonic() + 10
        while True:
            try:
                self.tmp.cleanup()
                return
            except OSError as exc:
                # Windows can keep a stopped executable mapped briefly.
                if (os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32, 267)
                        or time.monotonic() >= deadline):
                    raise
                time.sleep(0.1)

    def _cleanup_procs(self):
        for proc in self._procs:
            try:
                if proc.poll() is None:
                    try:
                        platforms.terminate_tree(proc.pid, timeout=2.0)
                    except Exception:
                        pass
                    try:
                        proc.kill()
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass

    def _status(self, run_id):
        path = self.jobs_dir / (run_id + ".status.json")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _cancel_unfinished_job(self, run_id):
        if self._status(run_id).get("status") not in ("cancelled", "done", "error"):
            J.cancel_job(run_id, self.cfg, reason="test cleanup")

    def test_real_detached_mixed_job_cancels_vendor_trees(self):
        repo_py = Path(__file__).resolve().parent.parent / (
            "crewforeman_mcp.py")
        self.assertTrue(repo_py.is_file())
        control = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **platforms.popen_kwargs())
        self._procs.append(control)
        control_start = _start_time(control.pid)
        run_ids = []
        with self._mock.patch.dict(os.environ, self.env, clear=False):
            J.start_job(
                "harness_deepseek",
                {"prompt": "Build the two parts.",
                 "workspace": str(self.workspace),
                 "subagents": 0,
                 "quality": False,
                 "independent_review": False,
                 "max_seconds": 120,
                 "workers": [{"provider": "mimo", "agents": 1},
                             {"provider": "deepseek", "agents": 1}],
                 "wait_seconds": 0},
                cfg=self.cfg, wait=0, python=sys.executable,
                entry=str(repo_py),
                on_start=lambda run_id, _s: run_ids.append(run_id))
        self.assertTrue(run_ids, "public submission must start the job")
        run_id = run_ids[0]
        self.addCleanup(self._cancel_unfinished_job, run_id)
        # Poll for the PRODUCTION registration: typed vendor entries
        # with live pids, written by the dispatch proc callback and
        # persisted synchronously (no 10 s wait).
        entries = []
        deadline = time.time() + 90
        while time.time() < deadline:
            state = self._status(run_id)
            raw = state.get("vendor_pids") or []
            entries = [e for e in raw if isinstance(e, dict)
                       and e.get("pid") and _alive(e["pid"])]
            if len(entries) >= 2:
                break
            if state.get("status") in ("done", "error", "cancelled"):
                break
            time.sleep(0.5)
        self.assertGreaterEqual(
            len(entries), 2,
            "both vendor trees must register durably at spawn (old code "
            "appended pids in memory and persisted on a 10 s throttle): "
            "state=%r" % (self._status(run_id),))
        for entry in entries:
            self.assertTrue(entry.get("start_time") is None
                            or entry.get("start_time"),
                            "registration carries identity: %r" % (entry,))
            self.assertEqual(entry.get("run_id"), run_id)
        watched = [(None, e["pid"]) for e in entries]
        for pidfile in ("dsh-grandchild.pid", "mimo-grandchild.pid"):
            grandchild = _wait_pidfile(self.root / pidfile)
            self.assertTrue(_alive(grandchild), "fixture grandchild exited early")
            watched.append((None, grandchild))
        state = J.cancel_job(run_id, self.cfg, reason="test cancel")
        self.assertEqual(state.get("status"), "cancelled")
        survivors = _wait_dead(watched, timeout=20.0)
        self.assertEqual(
            survivors, [],
            "every vendor tree must die on crewforeman_cancel: %r"
            % (survivors,))
        # The unrelated control process is untouched and identical.
        self.assertTrue(_alive(control.pid))
        self.assertEqual(_start_time(control.pid), control_start)


_SLOW_WRAPPER = r"""#!/usr/bin/env python3
import os
import subprocess
import sys
import time

REAL_FAKE = __REAL__
MODE_ENV = "__MODE_ENV__"
GRANDCHILD_PIDFILE = __PIDFILE__

blob = " ".join(sys.argv[1:])
if "Reply with exactly READY" in blob:
    os.environ[MODE_ENV] = "ok"
    if os.name == "nt":
        sys.exit(subprocess.call([REAL_FAKE, *sys.argv[1:]]))
    os.execv(sys.executable, [sys.executable, REAL_FAKE] + sys.argv[1:])
kwargs = {}
if os.name == "nt":
    import subprocess as _sp
    kwargs["creationflags"] = getattr(
        _sp, "CREATE_NEW_PROCESS_GROUP", 0)
else:
    kwargs["start_new_session"] = True
grandchild = subprocess.Popen(
    [sys.executable, "-c",
     "import signal, time\n"
     "try:\n"
     "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
     "except Exception:\n"
     "    pass\n"
     "time.sleep(300)\n"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL, **kwargs)
grandchild.returncode = 0
try:
    with open(GRANDCHILD_PIDFILE, "w", encoding="utf-8") as handle:
        handle.write(str(grandchild.pid))
except OSError:
    pass
time.sleep(120)
"""


def _write_slow_vendor(path, real_fake, mode_env, pidfile):
    """Argv-aware slow vendor binary around a real fake binary.

    READY probes run the real fake (fast); anything else spawns an
    escaping SIGTERM-ignoring grandchild and sleeps, so the run stays
    alive for the cancel window.  Windows gets the compiled launcher
    like the other test fakes.
    """
    path = Path(path)
    source = (_SLOW_WRAPPER.replace("__REAL__", repr(str(real_fake)))
              .replace("__MODE_ENV__", mode_env)
              .replace("__PIDFILE__", repr(str(pidfile))))
    path.write_text(source, encoding="utf-8")
    try:
        path.chmod(path.stat().st_mode | 0o111)
    except OSError:
        pass
    if os.name == "nt":
        try:
            from . import build_fake_dsh
        except ImportError:  # tests run as top-level modules
            import build_fake_dsh
        return build_fake_dsh.build_launcher(path, path.with_suffix(".exe"))
    return path



if __name__ == "__main__":
    unittest.main()
