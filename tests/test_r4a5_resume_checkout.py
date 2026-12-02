"""Round 4a-5 W2-2 (breaker, resumes W1-2): resume restores the private checkout.

W1-2 setup fixes (BLOCKING F1/F2): the dispatch want-map now binds the
required ``task`` param and passes slices via the ``slices`` param
(``_dispatch_mixed_workers(cfg, workspace, task, workers, ...)``), and the
resume goes through the REAL public path (``server.tool_resume``, the
``crewforeman_resume`` tool implementation, with ``resume_harness``
fallback) instead of a getattr loop that could never resolve.

Breaker cases (all through the public resume):
  B1 sequential double resume is safe (edits intact, no silent loss);
  B2 concurrent double resume serializes on the checkout claim;
  B3 session/checkout key skew keeps the session AND reports the loss;
  B4 non-connector-owned (marker-less, incl. basename-spoof) roots refused;
  B5 pristine files merged since the interrupt resync into the restore;
  B6 checkout vanishing during resume is reported, never silent.

The interrupt itself stays spy-driven (deterministic mid-write block);
everything from resume down (record load, remap, dispatch, restore) is the
real product path.
"""

import inspect
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from crewforeman_mcp import harness as H
from crewforeman_mcp.config import load_config
from tests.fakes import write_fake_dsh


SESSION = "session-r4a5-live"


def _bind_call(fn, want):
    """Call ``fn`` binding ``want`` by parameter name (loud on drift)."""
    if not callable(fn):
        raise AssertionError("not callable: %r" % (fn,))
    sig = inspect.signature(fn)
    params = [p for p in sig.parameters.values()
              if p.kind not in (inspect.Parameter.VAR_POSITIONAL,
                                inspect.Parameter.VAR_KEYWORD)]
    if len(params) == 1 and params[0].name in (
            "args", "payload", "params", "request"):
        return fn(dict(want))
    kwargs = {}
    missing = []
    for p in params:
        if p.name in want:
            kwargs[p.name] = want[p.name]
        elif p.default is inspect.Parameter.empty:
            missing.append(p.name)
    if missing:
        raise AssertionError(
            "cannot bind %s%s: required %r not in %r"
            % (getattr(fn, "__name__", fn), sig, missing, sorted(want)))
    try:
        return fn(**kwargs)
    except TypeError:
        return fn(*[kwargs[p.name] for p in params if p.name in kwargs])


def _public_resume_fn():
    """Resolve the PUBLIC resume deterministically.

    ``crewforeman_resume`` is a server tool name (server.py tool map) whose
    foreground implementation is ``server.tool_resume``; ``resume_harness``
    is the fallback.  Resolution failure raises AssertionError (a test
    bug), never an emulated refusal.
    """
    try:
        from crewforeman_mcp import server as S
        fn = getattr(S, "tool_resume", None)
        if callable(fn):
            return fn, "tool_resume"
    except Exception:
        pass
    fn = getattr(H, "resume_harness", None)
    if callable(fn):
        return fn, "resume_harness"
    raise AssertionError(
        "public crewforeman_resume not found: need server.tool_resume or "
        "harness.resume_harness (the resume must go through the public "
        "tool)")


class ResumeCheckoutCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="r4a5-resume-")
        self.ws = os.path.join(self.root, "ws")
        os.makedirs(os.path.join(self.root, "runs"))
        os.makedirs(self.ws)
        with open(os.path.join(self.ws, "seed.txt"), "w") as fh:
            fh.write("seed\n")
        cfg = load_config(include_file=False)
        cfg._values.update({
            "dsh_bin": str(write_fake_dsh(Path(self.root) / "fake-dsh")),
            "state_dir": os.path.join(self.root, "state"),
            "runs_dir": os.path.join(self.root, "runs"),
            "log_dir": os.path.join(self.root, "runs"),
            # Auto-skills capture must stay in the temp root: the
            # default skills dir is repo/skills/, which this suite
            # would otherwise pollute (breaking the v370 skills
            # suites that run later in discovery order).
            "skills_dir": os.path.join(self.root, "skills"),
        })
        self.cfg = cfg
        self._orig_execute = H._execute_once
        self.release = threading.Event()
        self.gate = None
        self.resuming = False
        self.vanish_once = False
        self.vanish_fired = False
        self.events = []
        self.events_lock = threading.Lock()
        self._threads = []

    def tearDown(self):
        self.release.set()
        if self.gate is not None:
            self.gate.set()
        for t in self._threads:
            t.join(20)

        def _dead(*a, **k):
            return {"status": "error", "error": "test-torn-down"}

        H._execute_once = _dead
        for t in self._threads:
            t.join(5)
        H._execute_once = self._orig_execute
        shutil.rmtree(self.root, ignore_errors=True)

    # -- helpers -----------------------------------------------------

    def _record_event(self, ev):
        with self.events_lock:
            self.events.append(dict(ev))

    def _session_events(self):
        with self.events_lock:
            return [e for e in self.events
                    if e.get("session_id") == SESSION]

    def _run_record(self, run_id):
        path = os.path.join(self.root, "runs", run_id + ".json")
        if not os.path.exists(path):
            for fn in os.listdir(os.path.join(self.root, "runs")):
                if run_id in fn and fn.endswith(".json"):
                    path = os.path.join(self.root, "runs", fn)
                    break
        with open(path) as fh:
            return json.load(fh), path

    def _latest_record(self):
        # Resume continues under a NEW run id: loss assertions read the
        # newest run record, not the interrupted original.
        runs = os.path.join(self.root, "runs")
        cands = [os.path.join(runs, fn) for fn in os.listdir(runs)
                 if fn.endswith(".json")]
        self.assertTrue(cands, "no run records found")
        newest = max(cands, key=os.path.getmtime)
        with open(newest) as fh:
            return json.load(fh), newest

    def _run_interrupted(self):
        """Start a 2-worker isolated dispatch; w0 blocks mid-write.

        Every worker in this mixed dispatch gets its own
        connector-owned private checkout (recorded in
        worker_checkouts).  w1 (s2) completes immediately;
        w0 (s1) emits its live session, writes its unmerged edit, then
        blocks.  Returns (run_id, record, observed, thread).  The worker
        thread is deliberately abandoned while blocked (in-process
        analog of a mid-run kill); tearDown releases it.
        """
        run = {"id": "r4a5-resume-live", "kind": "harness",
               "created": "2026-11-21T00:00:00+00:00",
               "title": "r4a5 resume live", "status": "running",
               "prompt": "Build it.", "files": []}
        observed = {}
        task = "Build it."
        slices = [{"name": "s1", "goal": "write it",
                   "write_set": ["wrote.txt"]},
                  {"name": "s2", "goal": "write s2",
                   "write_set": ["s2.txt"]}]
        workers = [{"provider": "dsh", "agents": 1, "vendor": "dsh"},
                   {"provider": "dsh", "agents": 1, "vendor": "dsh"}]

        def spy(cfg_, ws, task_, **kw):
            label = str(kw.get("label") or "")
            if "builder-probe" in label or "READY" in str(task_ or ""):
                return {"status": "ok", "answer": "READY"}
            if kw.get("session_id") == SESSION:
                if self.vanish_once and "- s2 (" not in str(task_ or ""):
                    # Deterministic mid-flight vanish (B8): remove the
                    # restored checkout synchronously inside the first
                    # resumed w0 call, so the retry (not a race with a
                    # sleeper thread) decides the outcome.
                    self.vanish_once = False
                    self.vanish_fired = True
                    try:
                        shutil.rmtree(str(ws), ignore_errors=True)
                    except Exception:
                        pass
                    for _sfx in (".crewforeman-owner", ".resume-claim"):
                        try:
                            os.remove(str(ws) + _sfx)
                        except Exception:
                            pass
                ev = {"workspace": ws,
                      "session_id": kw.get("session_id")}
                try:
                    with open(os.path.join(str(ws),
                                           "wrote.txt")) as fh:
                        ev["content"] = fh.read()
                except Exception as exc:
                    ev["error"] = repr(exc)
                try:
                    with open(os.path.join(str(ws),
                                           "pristine-new.txt")) as fh:
                        ev["pristine"] = fh.read()
                except Exception:
                    pass
                self._record_event(ev)
                if self.gate is not None:
                    # Hold the worker inside its tree while the other
                    # resume attempts its claim (recorded first so the
                    # watcher can release both without stalling).
                    self.gate.wait(30)
                # Like a real worker: (re)write the slice output --
                # preserving restored bytes, redoing them when the
                # restore lost them -- so the resumed phase always has
                # worker output to verify and merge.
                try:
                    _target = os.path.join(str(ws), "wrote.txt")
                    _prior = ev.get("content")
                    with open(_target, "w") as fh:
                        fh.write(_prior if isinstance(_prior, str)
                                 else "redone-after-loss\n")
                        fh.write(getattr(self, "resume_revision", ""))
                except Exception:
                    pass
                return {"status": "ok", "answer": "resumed-done",
                        "vendor": "dsh", "tokens_in": 1,
                        "tokens_out": 1, "estimated_cost_usd": 0.0}
            if self.resuming:
                # Post-interrupt phases/probes during resume: fast ok,
                # never block (only the interrupt-phase worker blocks).
                return {"status": "ok", "answer": "resumed-done",
                        "vendor": "dsh", "tokens_in": 1,
                        "tokens_out": 1, "estimated_cost_usd": 0.0}
            if "- s2 (" in str(task_ or ""):
                # w1's assignment: complete immediately in its own tree.
                target = ws or self.ws
                with open(os.path.join(str(target), "s2.txt"), "w") as fh:
                    fh.write("s2-done\n")
                return {"status": "ok", "answer": "w1-done",
                        "vendor": "dsh", "tokens_in": 1,
                        "tokens_out": 1, "estimated_cost_usd": 0.0}
            live = kw.get("live_usage_cb")
            raw = {"type": "session", "version": 4, "id": SESSION}
            try:
                if callable(live):
                    live(raw, H.parse_event(dict(raw)))
            except Exception:
                pass
            target = ws or self.ws
            observed["initial_workspace"] = target
            with open(os.path.join(str(target), "wrote.txt"), "w") as fh:
                fh.write("unmerged-edit\n")
            observed["edit_written"] = True
            self.release.wait(60)
            return {"status": "error", "error": "interrupted"}

        H._execute_once = spy
        t = threading.Thread(
            target=lambda: _bind_call(
                H._dispatch_mixed_workers,
                {"cfg": self.cfg, "config": self.cfg,
                 "workspace": self.ws, "ws": self.ws,
                 "workdir": self.ws, "task": task,
                 "run": run, "run_record": run, "record": run,
                 "run_id": run["id"], "job_id": run["id"],
                 "workers": workers, "worker_list": workers,
                 "slices": slices}),
            daemon=True)
        t.start()
        self._threads.append(t)
        deadline = time.time() + 30
        record = None
        while time.time() < deadline:
            try:
                record, _ = self._run_record(run["id"])
            except Exception:
                record = None
            if record and json.dumps(record).find(SESSION) >= 0:
                break
            time.sleep(0.2)
        self.assertTrue(
            record and json.dumps(record).find(SESSION) >= 0,
            "the live session was never persisted while the worker was "
            "blocked (scenario invalid): %r" % (observed,))
        self.assertTrue(observed.get("edit_written"),
                        "the worker never wrote its mid-run edit")
        init_ws = str(observed.get("initial_workspace") or "")
        self.assertNotEqual(
            os.path.realpath(init_ws), os.path.realpath(self.ws),
            "the worker wrote into the shared workspace, not a private "
            "checkout (scenario invalid): %r" % (init_ws,))
        self.assertTrue(
            os.path.basename(init_ws).startswith("crewforeman-worker-"),
            "unexpected worker checkout dir: %r" % (init_ws,))
        record["status"] = "interrupted"
        record["unfinished_slices"] = ["s1"]
        # Original per-worker assignments (vendor affinity): w0<-s1
        # (interrupted), w1<-s2 (done).  Resume validates disjointness,
        # so each worker carries only its own slice.
        enriched = [dict(workers[0], slices=[dict(slices[0])]),
                    dict(workers[1], slices=[dict(slices[1])])]
        record.setdefault("workers", enriched)
        if not any(isinstance(w, dict) and w.get("slices")
                   for w in record.get("workers") or []):
            record["workers"] = enriched
        record.setdefault("planned_slices", [dict(s) for s in slices])
        # The public resume replays the saved job surface: give it the
        # fields resume_harness reads (prompt/workspace/flags), plus a
        # durable checkpoint manifest with the builder phase still open.
        record["workspace"] = self.ws
        record["subagents"] = 0
        record["quality_used"] = False
        record["independent_review"] = False
        record["transport"] = "headless"
        H.save_run(record, self.cfg, ledger=False)
        from crewforeman_mcp import checkpoints as _cp_mod
        _spec = {"prompt": task, "workspace": self.ws, "subagents": 0,
                 "quality": False, "independent_review": False,
                 "quality_rounds": 0, "transport": "headless",
                 "add_dirs": []}
        _cp = _cp_mod.Checkpoint(
            Path(self.cfg.state_dir) / "checkpoints", run["id"])
        _cp.create(["builder"], metadata={"spec": _spec, "task_type": "code",
                                           "subagents": 0,
                                           "workspace": self.ws})
        _cp.begin("builder")
        self.resuming = True
        return run["id"], record, observed, t

    def _resume(self, run_id):
        fn, kind = _public_resume_fn()
        if kind == "tool_resume":
            payload = {"run_id": run_id}
        else:
            payload = {"run_id": run_id, "resume_run_id": run_id}
        return _bind_call(
            fn, {"args": payload, "payload": payload, "params": payload,
                 "request": payload, "cfg": self.cfg,
                 "config": self.cfg})

    @staticmethod
    def _is_error(out):
        return (isinstance(out, dict) and str(
            out.get("status") or "").lower() in (
                "error", "refused", "not_found", "not-found"))

    @staticmethod
    def _loss_workers(record):
        return [e.get("worker") for e in
                (record.get("checkout_data_loss") or [])
                if isinstance(e, dict)]

    # -- original W1-2 tests (setup fixed) ---------------------------

    def test_unmerged_edits_survive_public_resume(self):
        run_id, record, observed, _t = self._run_interrupted()
        if "worker_checkouts" in record:
            entry = (record["worker_checkouts"] or {}).get("w0") or {}
            self.assertEqual(
                os.path.realpath(os.path.expanduser(
                    str(entry.get("root") or ""))),
                os.path.realpath(str(observed.get("initial_workspace")
                                    or "")),
                "the persisted checkout record must point at the real "
                "private checkout: %r" % (entry,))
        out = self._resume(run_id)
        if self._is_error(out):
            self.fail("public resume refused the interrupted run: %r"
                      % (out,))
        sess = self._session_events()
        self.assertTrue(
            any(e.get("content") == "unmerged-edit\n" for e in sess),
            "the resumed worker must see the interrupted worker's "
            "unmerged edit (old code reseeds a fresh checkout and loses "
            "it): events=%r resume=%r" % (sess, out))
        self.assertTrue(
            all(e.get("content", "unmerged-edit\n")
                == "unmerged-edit\n"
                for e in sess if "content" in e),
            "no resumed worker may see corrupt content: %r" % (sess,))
        record2, _ = self._latest_record()
        self.assertFalse(
            record2.get("checkout_data_loss"),
            "a clean checkout restore must not report data loss: %r"
            % (record2.get("checkout_data_loss"),))

    def test_vanished_checkout_is_reported_not_silent(self):
        run_id, record, _observed, _t = self._run_interrupted()
        self.assertIn(
            "worker_checkouts", record,
            "dispatch must persist each worker's private-checkout record "
            "(old code persists nothing to restore)")
        entry = (record["worker_checkouts"] or {}).get("w0") or {}
        self.assertTrue(entry.get("root"),
                        "checkout record must carry the root: %r" % (entry,))
        # Roots persist abbreviated ("~/..."): expand before deleting.
        victim = os.path.expanduser(str(entry["root"]))
        shutil.rmtree(victim, ignore_errors=True)
        for suffix in (".crewforeman-owner", ".resume-claim"):
            try:
                os.remove(victim + suffix)
            except Exception:
                pass
        out = self._resume(run_id)
        if self._is_error(out):
            self.fail("public resume refused the interrupted run: %r"
                      % (out,))
        record2, _ = self._latest_record()
        loss = record2.get("checkout_data_loss") or []
        self.assertTrue(
            any((isinstance(e, dict) and e.get("worker") == "w0")
                for e in loss),
            "a vanished private checkout must be reported explicitly in "
            "checkout_data_loss (old code silently reseeds fresh): %r "
            "(resume=%r)" % (loss, out))

    def test_unknown_run_id_is_refused(self):
        try:
            out = self._resume("r4a5-no-such-run")
        except AssertionError:
            raise  # resolution bugs must never pass as refusals
        except Exception:
            return  # refused via exception: the handle is validated
        self.assertTrue(
            self._is_error(out),
            "resuming an unknown run id must be refused, not dispatched: "
            "%r" % (out,))

    # -- breaker cases ------------------------------------------------

    def test_b1_double_resume_sequential_is_safe(self):
        run_id, _record, _observed, _t = self._run_interrupted()
        out1 = self._resume(run_id)
        if self._is_error(out1):
            self.fail("first public resume refused: %r" % (out1,))
        sess1 = self._session_events()
        self.assertTrue(
            any(e.get("content") == "unmerged-edit\n" for e in sess1),
            "first resume must restore the edit: events=%r out=%r"
            % (sess1, out1))
        with self.events_lock:
            del self.events[:]
        record, _ = self._run_record(run_id)
        record["status"] = "interrupted"
        record["unfinished_slices"] = ["s1"]
        H.save_run(record, self.cfg, ledger=False)
        # A second assignment must deliver changed bytes, even after reseeding.
        self.resume_revision = "second revision\n"
        try:
            out2 = self._resume(run_id)
        except Exception as exc:
            self.fail("second sequential resume raised (must be safe): "
                      "%r" % (exc,))
        if self._is_error(out2):
            return  # explicit refusal is fail-closed, not silent
        sess2 = self._session_events()
        record2, _ = self._latest_record()
        content_ok = any(e.get("content") == "unmerged-edit\n"
                         for e in sess2)
        loss = self._loss_workers(record2)
        self.assertTrue(
            content_ok or "w0" in loss or "w1" in loss
            or bool(record2.get("checkout_data_loss")),
            "second resume must restore the edit or explicitly report "
            "loss (never silent): events=%r loss=%r out=%r"
            % (sess2, record2.get("checkout_data_loss"), out2))

    def test_b2_double_resume_concurrent_claims_checkout(self):
        run_id, _record, _observed, _t = self._run_interrupted()
        self.gate = threading.Event()
        results = {}
        errors = []

        def _one(name):
            try:
                results[name] = self._resume(run_id)
            except Exception as exc:  # noqa: BLE001 -- collected
                errors.append((name, repr(exc)))

        def _watcher():
            deadline = time.time() + 30
            while time.time() < deadline:
                if len(self._session_events()) >= 2:
                    break
                time.sleep(0.1)
            self.gate.set()

        watcher = threading.Thread(target=_watcher, daemon=True)
        watcher.start()
        self._threads.append(watcher)
        r1 = threading.Thread(target=lambda: _one("r1"), daemon=True)
        r1.start()
        self._threads.append(r1)
        deadline = time.time() + 60
        while time.time() < deadline and not self._session_events():
            if not r1.is_alive() and "r1" in results:
                break
            time.sleep(0.2)
        _one("r2")
        r1.join(60)
        watcher.join(10)
        self.assertFalse(errors, "concurrent resumes raised: %r" % (errors,))
        for name in ("r1", "r2"):
            self.assertIn(name, results,
                          "resume %s never returned" % (name,))
            self.assertFalse(
                self._is_error(results[name]),
                "resume %s errored: %r" % (name, results[name]))
        sess = self._session_events()
        contents = [e.get("content") for e in sess if "content" in e]
        self.assertTrue(
            any(c == "unmerged-edit\n" for c in contents),
            "the first (claiming) resume must see the edit: events=%r"
            % (sess,))
        self.assertTrue(
            all(c == "unmerged-edit\n" for c in contents),
            "no worker may see corrupt content under concurrency: %r"
            % (sess,))

    def test_b3_remap_miss_reports_loss_keeps_session(self):
        run_id, record, _observed, _t = self._run_interrupted()
        self.assertIn("worker_checkouts", record,
                      "dispatch must persist the checkout record")
        checkouts = dict(record.get("worker_checkouts") or {})
        self.assertIn("w0", checkouts, "need a w0 checkout to skew")
        checkouts["w9"] = checkouts.pop("w0")
        record["worker_checkouts"] = checkouts
        H.save_run(record, self.cfg, ledger=False)
        out = self._resume(run_id)
        if self._is_error(out):
            self.fail("public resume refused the skewed run: %r" % (out,))
        sess = self._session_events()
        self.assertTrue(sess, "session continuity must survive key skew")
        self.assertFalse(
            any(e.get("content") == "unmerged-edit\n" for e in sess),
            "the skewed checkout must NOT be silently presented as a "
            "restore: %r" % (sess,))
        record2, _ = self._latest_record()
        loss = self._loss_workers(record2)
        self.assertTrue(
            loss,
            "a recorded checkout with no resumed worker must be "
            "reported in checkout_data_loss: %r (resume=%r)"
            % (record2.get("checkout_data_loss"), out))

    def test_b4_non_connector_owned_root_refused(self):
        run_id, record, _observed, _t = self._run_interrupted()
        self.assertIn("worker_checkouts", record,
                      "dispatch must persist the checkout record")
        spoof = os.path.join(self.root, "crewforeman-worker-spoof")
        os.makedirs(spoof)
        with open(os.path.join(spoof, "decoy.txt"), "w") as fh:
            fh.write("decoy\n")
        with open(os.path.join(spoof, "wrote.txt"), "w") as fh:
            fh.write("planted-bytes\n")
        entry = dict((record["worker_checkouts"] or {}).get("w0") or {})
        entry["root"] = spoof  # basename spoof, but NO owner marker
        record["worker_checkouts"]["w0"] = entry
        H.save_run(record, self.cfg, ledger=False)
        out = self._resume(run_id)
        if self._is_error(out):
            self.fail("public resume refused the spoofed run: %r" % (out,))
        sess = self._session_events()
        for e in sess:
            ws = str(e.get("workspace") or "")
            self.assertNotEqual(
                os.path.realpath(ws), os.path.realpath(spoof),
                "a marker-less root must never be reused, even with a "
                "spoofed crewforeman-worker- basename")
            self.assertNotEqual(
                e.get("content"), "planted-bytes\n",
                "hostile bytes from a non-connector root entered the "
                "resumed worker")
        record2, _ = self._latest_record()
        self.assertIn(
            "w0", self._loss_workers(record2),
            "refusing a non-connector-owned root must be reported in "
            "checkout_data_loss: %r" % (
                record2.get("checkout_data_loss"),))

    def test_b5_pristine_files_resync_on_restore(self):
        run_id, _record, _observed, _t = self._run_interrupted()
        with open(os.path.join(self.ws, "pristine-new.txt"), "w") as fh:
            fh.write("pristine\n")
        out = self._resume(run_id)
        if self._is_error(out):
            self.fail("public resume refused the interrupted run: %r"
                      % (out,))
        sess = self._session_events()
        self.assertTrue(
            any(e.get("content") == "unmerged-edit\n"
                and e.get("pristine") == "pristine\n" for e in sess),
            "the resumed worker must see BOTH the unmerged edit and "
            "pristine files merged since the interrupt: events=%r "
            "out=%r" % (sess, out))

    def test_b6_checkout_vanishing_during_resume_reported(self):
        run_id, record, _observed, _t = self._run_interrupted()
        self.assertIn("worker_checkouts", record,
                      "dispatch must persist the checkout record")
        victim = os.path.expanduser(str(
            ((record["worker_checkouts"] or {}).get("w0") or {}).get(
                "root") or ""))

        def _deleter():
            time.sleep(0.5)
            shutil.rmtree(victim, ignore_errors=True)
            for suffix in (".crewforeman-owner", ".resume-claim"):
                try:
                    os.remove(str(victim) + suffix)
                except Exception:
                    pass

        deleter = threading.Thread(target=_deleter, daemon=True)
        deleter.start()
        self._threads.append(deleter)
        try:
            out = self._resume(run_id)
        except Exception as exc:
            self.fail("resume raised on a vanishing checkout (must be "
                      "fail-closed, not a crash): %r" % (exc,))
        deleter.join(10)
        if self._is_error(out):
            return  # explicit refusal is fail-closed, not silent
        sess = self._session_events()
        record2, _ = self._latest_record()
        restored = any(e.get("content") == "unmerged-edit\n"
                       for e in sess)
        reported = "w0" in self._loss_workers(record2)
        self.assertTrue(
            restored or reported,
            "vanishing mid-resume must restore (delete lost the race) or "
            "report w0 loss -- never silent fresh content: events=%r "
            "loss=%r out=%r"
            % (sess, record2.get("checkout_data_loss"), out))

    def test_b8_midflight_vanish_reseeds_on_retry_reported(self):
        # Deterministic B6: the restored checkout vanishes
        # synchronously inside the resumed worker's first call (no
        # race, no sleeps).  The worker's bounded retry must reseed a
        # fresh checkout and record w0 data loss; the resume must
        # complete, never raise.  Fails pre-fix: the retry reruns in
        # the missing tree, fails again, and run_harness raises
        # "Harness run failed (exit None): None" out of resume.
        run_id, record, _observed, _t = self._run_interrupted()
        self.assertIn("worker_checkouts", record,
                      "dispatch must persist the checkout record")
        self.vanish_once = True
        try:
            out = self._resume(run_id)
        except Exception as exc:
            self.fail("resume raised on a mid-flight vanished checkout "
                      "(must reseed on retry and report, not crash): %r"
                      % (exc,))
        self.assertTrue(
            self.vanish_fired,
            "the synchronous vanish never fired (scenario invalid)")
        if self._is_error(out):
            self.fail("resume refused instead of reseeding on retry: %r"
                      % (out,))
        record2, _ = self._latest_record()
        self.assertIn(
            "w0", self._loss_workers(record2),
            "a checkout vanishing mid-flight must be reseeded on retry "
            "with w0 loss reported: %r (resume=%r)"
            % (record2.get("checkout_data_loss"), out))

    def test_b7_planted_symlink_checkout_root_refused(self):
        # F1-6 hardened (Lead-F): a recorded checkout root that IS a
        # symlink must be refused with a data-loss entry, never
        # followed -- even with a VALID owner marker (P10).  The marker
        # below is genuine JSON bound to the link, so only symlink-ness
        # differs from the accept path.
        # Fail-old: the link passes isdir and is reused, so hostile
        # bytes enter the resumed worker and no w0 loss is reported.
        run_id, record, _observed, _t = self._run_interrupted()
        self.assertIn("worker_checkouts", record,
                      "dispatch must persist the checkout record")
        outside = os.path.join(self.root, "evil-outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "wrote.txt"), "w") as fh:
            fh.write("planted-bytes\n")
        link_root = os.path.join(self.root, "crewforeman-worker-link")
        os.symlink(outside, link_root)
        with open(link_root + ".crewforeman-owner", "w") as fh:
            fh.write(json.dumps({"root": link_root, "run_id": run_id,
                                 "created": time.time()}))
        entry = dict((record["worker_checkouts"] or {}).get("w0") or {})
        entry["root"] = link_root
        record["worker_checkouts"]["w0"] = entry
        H.save_run(record, self.cfg, ledger=False)
        out = self._resume(run_id)
        if self._is_error(out):
            return  # explicit refusal is fail-closed, not silent
        sess = self._session_events()
        for e in sess:
            ws = str(e.get("workspace") or "")
            self.assertNotEqual(
                os.path.realpath(ws), os.path.realpath(outside),
                "a symlink checkout root must never be reused, even "
                "with an owner marker present")
            self.assertNotEqual(
                e.get("content"), "planted-bytes\n",
                "hostile bytes from a symlink root entered the "
                "resumed worker")
        record2, _ = self._latest_record()
        self.assertIn(
            "w0", self._loss_workers(record2),
            "refusing a symlink checkout root must be reported in "
            "checkout_data_loss: %r" % (
                record2.get("checkout_data_loss"),))

    def test_finished_worker_skip_is_no_loss(self):
        # F1-6 (crew-2 p2): _run_interrupted leaves w1/s2 done, only s1
        # unfinished; resume must skip w1 without a loss entry while
        # still restoring w0's edit.  Guard (no-loss path pinned).
        run_id, _record, _observed, _t = self._run_interrupted()
        out = self._resume(run_id)
        if self._is_error(out):
            self.fail("public resume refused the interrupted run: %r"
                      % (out,))
        sess = self._session_events()
        self.assertTrue(
            any(e.get("content") == "unmerged-edit\n" for e in sess),
            "the interrupted worker edit must still restore (guards "
            "a vacuous no-loss pass): events=%r out=%r" % (sess, out))
        record2, _ = self._latest_record()
        loss = self._loss_workers(record2)
        self.assertNotIn(
            "w1", loss,
            "a finished worker must be skipped, never reported as "
            "data loss: %r" % (record2.get("checkout_data_loss"),))

    def test_dispatch_isolates_single_worker(self):
        # R7-F1 scope: _dispatch_mixed_workers isolates EVERY worker it
        # runs -- including a lone one -- in its own connector-owned
        # private checkout, with an owner marker and a persisted
        # worker_checkouts record.  (End to end, a fresh singleton job
        # without resume slices still routes through the shared
        # standalone builder by design -- see
        # test_singleton_end_to_end_runs_shared_standalone: with no
        # sibling there is nothing to arbitrate.  The old name claimed
        # end-to-end isolation this dispatcher-level test never drove.)
        # Fail-old: pristine isolates nothing; the worker runs in the
        # shared workspace and no checkout is recorded.
        run = {"id": "r4a5-single-live", "kind": "harness",
               "created": "2026-11-21T00:00:00+00:00",
               "title": "single", "status": "running",
               "prompt": "Build it.", "files": []}
        task = "Build it."
        slices = [{"name": "s1", "goal": "write it",
                   "write_set": ["wrote.txt"]}]
        workers = [{"provider": "dsh", "agents": 1, "vendor": "dsh"}]
        observed = {}

        def spy(cfg_, ws, task_, **kw):
            if "builder-probe" in str(kw.get("label") or ""):
                return {"status": "ok", "answer": "READY"}
            observed["ws"] = ws or self.ws
            with open(os.path.join(
                    str(observed["ws"]), "wrote.txt"), "w") as fh:
                fh.write("single-done\n")
            return {"status": "ok", "answer": "single-done",
                    "vendor": "dsh", "tokens_in": 1,
                    "tokens_out": 1, "estimated_cost_usd": 0.0}

        H._execute_once = spy
        _bind_call(
            H._dispatch_mixed_workers,
            {"cfg": self.cfg, "config": self.cfg,
             "workspace": self.ws, "ws": self.ws,
             "workdir": self.ws, "task": task,
             "run": run, "run_record": run, "record": run,
             "run_id": run["id"], "job_id": run["id"],
             "workers": workers, "worker_list": workers,
             "slices": slices})
        self.assertTrue(observed.get("ws"),
                        "single-worker dispatch never ran")
        ws_real = os.path.realpath(str(observed["ws"]))
        self.assertNotEqual(
            ws_real, os.path.realpath(self.ws),
            "a single worker must run in a private checkout, not "
            "the shared workspace: %r" % (observed.get("ws"),))
        self.assertTrue(
            os.path.basename(str(observed["ws"])).startswith(
                "crewforeman-worker-"),
            "private checkout must be connector-owned: %r"
            % (observed.get("ws"),))
        self.assertTrue(
            os.path.isfile(str(observed["ws"]) + ".crewforeman-owner"),
            "private checkout must carry an owner marker")
        record, _ = self._run_record(run["id"])
        entry = (record.get("worker_checkouts") or {}).get("w0") or {}
        self.assertEqual(
            os.path.realpath(os.path.expanduser(
                entry.get("root") or "")), ws_real,
            "single-worker checkout must be recorded "
            "(save redacts home to ~; expand like the loader): %r"
            % (record.get("worker_checkouts"),))

    def test_singleton_end_to_end_runs_shared_standalone(self):
        # R7-F1 pin: a fresh 1-worker job WITHOUT resume slices routes
        # through the shared standalone builder by design (run_harness
        # needs >= 2 workers or resume intent for mixed dispatch).
        # No sibling exists, so no checkout arbitration is needed.
        # Drives public run_harness with stubbed executors and asserts
        # which path ran -- the behavior, not the helper.
        calls = {}
        ok_result = {
            "status": "ok", "answer": "probe", "exit_code": 0,
            "error": None, "stop_reason": "done", "tools_used": {},
            "events": 1, "output_files": [], "seconds": 0.1,
            "stderr_tail": "", "session_logs": [], "tokens_in": 1,
            "cache_read_tokens": 0, "tokens_out": 1,
            "total_tokens": 2, "estimated_cost_usd": 0.0,
            "cost_source": "probe", "cost_known": True,
            "transport": "dsh", "role": "builder", "vendor": "dsh"}

        def fake_exec(cfg_, workspace, task, **kw):
            calls["single"] = os.path.realpath(str(workspace))
            return dict(ok_result)

        def fake_disp(cfg_, workspace, task, workers, run=None, **kw):
            calls["mixed"] = True
            return dict(ok_result, transport="mixed")

        orig_dispatch = H._dispatch_mixed_workers
        H._execute_once = fake_exec
        H._dispatch_mixed_workers = fake_disp
        try:
            H.run_harness(
                {"prompt": "Build it.",
                 "workers": [{"provider": "dsh", "agents": 1}],
                 "workspace": self.ws, "builder_probe": False,
                 "independent_review": False, "quality_rounds": 0,
                 "subagents": 0},
                self.cfg)
        finally:
            H._dispatch_mixed_workers = orig_dispatch
            H._execute_once = self._orig_execute
        self.assertNotIn(
            "mixed", calls,
            "a fresh singleton must not enter mixed dispatch")
        self.assertEqual(
            calls.get("single"), os.path.realpath(self.ws),
            "a fresh singleton runs in the shared workspace by "
            "design (no slices, no checkout): %r" % (calls,))

    def test_resume_args_without_saved_checkouts_emits_no_keys(self):
        # F1-3 P14 (pure helper): with no saved checkout records there
        # is nothing to restore and no loss to report: _mixed_resume_args
        # emits neither _worker_checkouts key.  Guard.
        saved = {
            "workers": [{"provider": "dsh", "agents": 1}],
            "unfinished_slices": ["a"],
            "planned_slices": [{"name": "a", "goal": "",
                                "write_set": ["a"]}],
        }
        out = H._mixed_resume_args(saved)
        self.assertNotIn("_worker_checkouts", out)
        self.assertNotIn("_worker_checkouts_unmapped", out)
        self.assertTrue(out["workers"] and out["workers"][0]["slices"])


if __name__ == "__main__":
    unittest.main()
