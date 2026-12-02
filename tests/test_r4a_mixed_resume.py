"""Round 4a-2 mixed resume: vendor affinity + durable live state (R3 #4).

Covers (REVIEW_CODEX_R4A BLOCKING R3 #4, harness side):

- Resume restores each worker's ORIGINAL slice assignment and drops
  finished workers: a failed dsh slice stays on dsh and is never
  redistributed to MiMo (which left dsh empty and made dispatch refuse
  the resume with MixedJobUnsplittable).
- Live per-worker state (assignments, sessions) is persisted DURABLY
  while workers run (run record + job status file), not only in the
  in-memory run dict: a kill mid-dispatch does not lose the resume
  handles, and crewforeman_status exposes each worker while running.
- Session ids are captured from live events (not only after execution
  returns), so a worker killed mid-run still leaves a resumable session.

Every test fails on the pre-R4a-2 code (round-robin redistribution,
in-memory-only live status, post-return session capture).
"""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from crewforeman_mcp import harness as H
from crewforeman_mcp.config import load_config

try:  # package import under ``python -m unittest tests....``
    from tests.fakes import base_env as dsh_base_env
    from tests.fakes import write_fake_dsh
except ImportError:  # top-level discovery
    from fakes import base_env as dsh_base_env
    from fakes import write_fake_dsh


class _Cfg(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


def _workers(*providers):
    return H.parse_workers({"workers": [
        {"provider": p, "agents": 1} for p in providers]})


def _slice(name, writes):
    return {"name": name, "goal": "produce %s" % name,
            "write_set": list(writes)}




def _real_bin(bin_root, name="r4a-dsh"):
    """Create a real (never launched: ``_execute_once`` is stubbed) dsh
    executable.  Mixed dispatch validates executability up front and
    refuses a configured-but-unusable ``dsh_bin``, so hermetic tests
    must point at a real file."""
    path = Path(bin_root) / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    try:
        path.chmod(path.stat().st_mode | 0o111)
    except OSError:
        pass
    return str(path)


def _bogus_cfg(bin_root=None, **extra):
    if bin_root is not None and "dsh_bin" not in extra:
        extra = dict(extra, dsh_bin=_real_bin(bin_root))
    cfg = _Cfg({
        "dsh_bin": "/nonexistent/dsh-for-r4a-tests",
        "dsh_provider": "deepseek",
        "dsh_model": "deepseek-flash",
        "mimo_bin": "/nonexistent/mimo-for-r4a-tests",
        "mimo_default_model": "mimo-default",
        "os_sandbox": "off",
        "timeout": 60,
    })
    cfg.update(extra)
    return cfg


class TestResumeKeepsVendorAffinity(unittest.TestCase):
    """A failed dsh slice resumes on dsh; mimo is dropped, not refilled."""

    def _saved(self):
        return {
            "workers": [
                {"provider": "mimo", "agents": 1, "vendor": "mimo",
                 "slices": [_slice("part-a", ["a.md"])]},
                {"provider": "deepseek", "agents": 1, "vendor": "dsh",
                 "slices": [_slice("part-b", ["b.md"])]},
            ],
            "planned_slices": [_slice("part-a", ["a.md"]),
                               _slice("part-b", ["b.md"])],
            "unfinished_slices": ["part-b"],
            "worker_resume": [
                {"key": "w0", "vendor": "mimo",
                 "transport_session_id": "tses-mimo-1"},
                {"key": "w1", "vendor": "dsh",
                 "session_id": "dsh-ses-7"},
            ],
        }

    def test_failed_slice_stays_on_its_vendor(self):
        args = H._mixed_resume_args(self._saved())
        self.assertEqual(len(args["workers"]), 1,
                         "the finished mimo worker must be dropped, not "
                         "refilled with the dsh slice (old code kept both "
                         "workers and round-robined part-b onto mimo)")
        worker = args["workers"][0]
        self.assertEqual(worker["provider"], "deepseek")
        self.assertEqual([s["name"] for s in worker["slices"]], ["part-b"])
        self.assertEqual([s["name"] for s in args["_mixed_slices"]],
                         ["part-b"])
        # The dsh session follows the slice to its new (only) worker key.
        self.assertEqual(args["_worker_sessions"], {"w0": "dsh-ses-7"})

    def test_resume_single_unfinished_slice_dispatches(self):
        # End to end: the resumed dispatch runs dsh on part-b and is
        # never refused for an empty worker (old code raised
        # MixedJobUnsplittable: dsh got nothing, mimo got part-b).
        root = Path(tempfile.mkdtemp(prefix="r4a-resume-"))
        self.addCleanup(shutil.rmtree, root, True)
        workspace = root / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        orig = H._execute_once

        def spy(cfg, ws, task, **kw):
            label = kw.get("label", "")
            if "builder-probe" in str(label):
                return {"status": "ok", "answer": "READY"}
            if "deepseek" in str(label or ""):
                Path(ws, "b.md").write_text("b\n", encoding="utf-8")
            return {"status": "ok", "answer": "done", "vendor": "dsh",
                    "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0, "output_files": ["b.md"]}

        H._execute_once = spy
        self.addCleanup(lambda: setattr(H, "_execute_once", orig))
        args = H._mixed_resume_args(self._saved())
        merged = H._dispatch_mixed_workers(
            _bogus_cfg(str(root), state_dir=str(root)),
            str(workspace), "Build it.",
            args["workers"], run={},
            slices=args["_mixed_slices"],
            exec_kwargs={"worker_sessions": args.get("_worker_sessions")})
        self.assertEqual(merged.get("status"), "ok")
        self.assertEqual(merged.get("unfinished_slices"), [])

    def test_partial_builder_reenters_dispatch(self):
        # A saved builder plus unfinished mixed slices must NOT take the
        # _prior_builder reuse path (which would reuse the merge that
        # skipped those slices); without unfinished slices it reuses.
        self.assertFalse(H._reuse_prior_builder(
            {"_prior_builder": {"status": "partial"},
             "_mixed_slices": [_slice("part-b", ["b.md"])]}))
        self.assertTrue(H._reuse_prior_builder(
            {"_prior_builder": {"status": "ok"}}))
        self.assertFalse(H._reuse_prior_builder({}))


class TestDurableLiveState(unittest.TestCase):
    """Per-worker live state reaches durable storage while running."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-livedur-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.orig = H._execute_once

    def tearDown(self):
        H._execute_once = self.orig

    def _cfg(self):
        return _bogus_cfg(str(self.root), state_dir=str(self.root),
                          log_dir=str(self.runs_dir),
                          jobs_dir=str(self.root / "jobs"))

    def test_live_session_persisted_before_join(self):
        release = threading.Event()

        def spy(cfg, ws, task, **kw):
            label = kw.get("label", "")
            if "builder-probe" in str(label):
                return {"status": "ok", "answer": "READY"}
            own = "a.md" if "mimo" in str(label) else "b.md"
            Path(ws, own).write_text("x\n", encoding="utf-8")
            live = kw.get("live_usage_cb")
            if callable(live):
                try:
                    live({"tool": "build",
                          "session_id": "live-ses-%s" % label}, {})
                except Exception:
                    pass
            if "deepseek" in str(label):
                # A second live event past the persist throttle so the
                # durable record is refreshed WHILE blocked (not only at
                # the 30s join): the poll below must observe sessions.
                time.sleep(11)
                if callable(live):
                    try:
                        live({"tool": "build",
                              "session_id": "live-ses-%s" % label}, {})
                    except Exception:
                        pass
                release.wait(30)
            vendor = "mimo" if "mimo" in str(label) else "dsh"
            return {"status": "ok", "answer": "done", "vendor": vendor,
                    "transport": vendor, "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0, "output_files": [own],
                    "session_id": "ses-%s" % label,
                    "transport_session_id": "tses-%s" % label}

        H._execute_once = spy
        run = {"id": "r4a2-live-test", "kind": "harness",
               "created": "2026-11-21T00:00:00+00:00",
               "title": "r4a2 live durability", "status": "running",
               "prompt": "Build it.", "files": []}
        errors = []

        def go():
            try:
                H._dispatch_mixed_workers(
                    self._cfg(), str(self.workspace), "Build it.",
                    _workers("mimo", "deepseek"), run=run,
                    slices=[_slice("part-a", ["a.md"]),
                            _slice("part-b", ["b.md"])],
                    exec_kwargs={})
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        thread = threading.Thread(target=go, daemon=True)
        thread.start()
        try:
            record_path = self.runs_dir / "r4a2-live-test.json"
            seen = None
            # The pre-thread publish lands first (registered workers, no
            # sessions yet); the throttled live persists follow as workers
            # report.  Poll until the durable record carries both the
            # worker list AND their live sessions.
            deadline = time.time() + 25
            while time.time() < deadline:
                try:
                    saved = json.loads(record_path.read_text(
                        encoding="utf-8"))
                except (OSError, ValueError):
                    time.sleep(0.2)
                    continue
                status = saved.get("workers_status")
                resume = {w.get("key"): w
                          for w in saved.get("worker_resume") or []}
                if (isinstance(status, list) and len(status) == 2
                        and all(resume.get(k, {}).get("session_id")
                                for k in ("w0", "w1"))):
                    seen = saved
                    break
                time.sleep(0.2)
            self.assertIsNotNone(
                seen, "workers_status + live sessions must be persisted "
                "to the durable run record WHILE workers run (old code "
                "only mutated the in-memory dict: no file ever appeared, "
                "and sessions were captured only after execution "
                "returned)")
            by_key = {w.get("key"): w for w in seen["workers_status"]}
            self.assertEqual(sorted(by_key), ["w0", "w1"])
        finally:
            release.set()
            thread.join(30)
        self.assertFalse(errors, "dispatch raised: %r" % (errors,))

    def test_status_payload_exposes_workers(self):
        # crewforeman_status (structured path) surfaces the persisted
        # per-worker state; the old payload had no worker keys at all.
        from crewforeman_mcp import jobs as J
        run = {"id": "r4a2-status-test", "kind": "harness",
               "created": "2026-11-21T00:00:00+00:00",
               "title": "r4a2 status payload",
               "prompt": "Build it.", "files": [],
               "workers_status": [
                   {"key": "w0", "vendor": "mimo", "agents": 1,
                    "last_tool": "build", "status": "running"}],
               "worker_resume": [{"key": "w0", "vendor": "mimo",
                                   "session_id": "ses-1"}],
               "unfinished_slices": [],
               "vendor_pids": [12345]}
        cfg = self._cfg()
        from crewforeman_mcp.store import save_run
        save_run(dict(run), cfg, ledger=False)
        state = {"status": "running", "progress": "building",
                 "updated": "2026-11-21T00:00:00+00:00"}
        payload = J._structured_status({"events_since": 1}, state,
                                       "r4a2-status-test", cfg)
        self.assertEqual(
            [w.get("vendor") for w in payload.get("workers_status") or []],
            ["mimo"])
        self.assertEqual(
            [w.get("session_id") for w in payload.get("worker_resume")
             or []], ["ses-1"])
        self.assertEqual(payload.get("vendor_pids"), [12345])


class TestSingleWorkerResumeTakesMixedDispatch(unittest.TestCase):
    """Focused resume routes ONE worker through the assigned dispatcher.

    Codex R4a-2 R3#4: ``run_harness`` entered mixed dispatch only with
    >= 2 workers, so a lone unfinished worker fell into the standalone
    builder path without its assignment or session.  Old code runs the
    standalone builder (label ``builder``, no session): this fails
    there.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.fake_dsh = write_fake_dsh(self.root / "fake-dsh")
        self.env = dsh_base_env(self.root, fake_dsh=self.fake_dsh,
                                sessions=self.root / "sessions")
        self.env.update({
            "DSH_LIVE_SCALING": "0",
            "DSH_AUTO_SKILLS": "off",
            "DSH_REVIEW_PREFLIGHT": "0",
            "DSH_RETRY_BACKOFF_BASE_SECONDS": "0",
            "DSH_RETRY_BACKOFF_CAP_SECONDS": "0",
        })
        for key in ("jobs", "state", "logs", "runs"):
            (self.root / key).mkdir(parents=True, exist_ok=True)
        self.orig = H._execute_once
        self.captured = []

        def spy(cfg, ws, task, **kw):
            label = kw.get("label", "")
            if "builder-probe" in str(label):
                return {"status": "ok", "answer": "READY"}
            self.captured.append({"label": label,
                                  "session_id": kw.get("session_id")})
            if "deepseek" in str(label or ""):
                Path(ws, "b.md").write_text("b\n", encoding="utf-8")
            return {"status": "ok", "answer": "done",
                    "vendor": "dsh", "transport": "dsh",
                    "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0,
                    "session_id": kw.get("session_id") or "ses-new"}

        H._execute_once = spy
        self.addCleanup(lambda: setattr(H, "_execute_once", self.orig))

    def _cfg(self, **extra):
        env = dict(self.env)
        env.update(extra)
        with mock.patch.dict(os.environ, env, clear=False):
            return load_config(config_path=self.root / "config.json",
                               env=env)

    def test_lone_worker_resume_keeps_assignment_and_session(self):
        cfg = self._cfg()
        args = {"prompt": "Build part-b.",
                "workspace": str(self.workspace),
                "subagents": 0,
                "quality": False,
                "independent_review": False,
                "workers": [{"provider": "deepseek", "agents": 1}],
                "_mixed_slices": [_slice("part-b", ["b.md"])],
                "_worker_sessions": {"w0": "dsh-ses-7"}}
        with mock.patch.dict(os.environ, self.env, clear=False):
            _text, run, _path = H.run_harness(dict(args), cfg)
        worker_calls = [c for c in self.captured
                        if "deepseek" in str(c.get("label") or "")]
        self.assertTrue(worker_calls,
                        "the lone resumed worker never dispatched (old "
                        "code took the standalone builder path): %r"
                        % (self.captured,))
        for call in worker_calls:
            self.assertEqual(call.get("session_id"), "dsh-ses-7",
                             "the resumed session must reach the worker "
                             "(old code lost it in the standalone path)")
        self.assertTrue((self.workspace / "b.md").is_file())

    def test_live_session_persisted_without_throttle_wait(self):
        # A single live session event reaches the durable run record
        # immediately (no 10 s second event, no join wait).  Old code
        # throttled the persist: this fails there.
        cfg = self._cfg()
        run = {"id": "r4a3-immediate-test", "kind": "harness",
               "created": "2026-11-21T00:00:00+00:00",
               "title": "r4a3 immediate persist",
               "status": "running",
               "prompt": "Build it.", "files": []}
        release = threading.Event()

        def spy(cfg, ws, task, **kw):
            label = kw.get("label", "")
            if "builder-probe" in str(label):
                return {"status": "ok", "answer": "READY"}
            live = kw.get("live_usage_cb")
            if callable(live):
                try:
                    live({"tool": "build",
                          "session_id": "live-ses-immediate"}, {})
                except Exception:
                    pass
            release.wait(30)
            return {"status": "ok", "answer": "done", "vendor": "dsh",
                    "transport": "dsh", "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0,
                    "session_id": "ses-immediate"}

        H._execute_once = spy
        try:
            def go():
                H._dispatch_mixed_workers(
                    cfg, str(self.workspace), "Build it.",
                    H.parse_workers({"workers": [
                        {"provider": "deepseek", "agents": 1}]}),
                    run=run,
                    slices=[_slice("part-b", ["b.md"])],
                    exec_kwargs={})

            thread = threading.Thread(target=go, daemon=True)
            thread.start()
            try:
                record_path = self.root / "runs" / "r4a3-immediate-test.json"
                seen = None
                deadline = time.time() + 8
                while time.time() < deadline:
                    try:
                        saved = json.loads(record_path.read_text(
                            encoding="utf-8"))
                    except (OSError, ValueError):
                        time.sleep(0.2)
                        continue
                    resume = {w.get("key"): w
                              for w in saved.get("worker_resume") or []}
                    if resume.get("w0", {}).get("session_id"):
                        seen = resume
                        break
                    time.sleep(0.2)
                self.assertIsNotNone(
                    seen, "a live session event must reach the durable "
                    "run record without waiting out the 10 s throttle "
                    "(old code lost it on a fast kill)")
                self.assertEqual(seen["w0"]["session_id"],
                                 "live-ses-immediate")
            finally:
                release.set()
                thread.join(30)
        finally:
            H._execute_once = self.orig


if __name__ == "__main__":
    unittest.main()
