"""Round 4a-4: Codex R4A3 BLOCKING items, fail-old tests.

Every test here fails on the pre-4a-4 code (missing helper, old
signature, or the old buggy behaviour) and passes on the fixed code.
Tests drive the real fake CLI formats (``tests/fakes.py``,
``tests/mimo_fakes.py``, ``tests/muse_fakes.py``) and assert the
prompt/argv each fake binary actually received.
"""

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from deepseek_mcp import harness as H

try:  # package import under ``python -m unittest tests....``
    from tests.fakes import base_env as dsh_base_env
    from tests.fakes import write_fake_dsh
    from tests.mimo_fakes import write_fake_mimo
    from tests.mimo_fakes import base_env as mimo_base_env
    from tests.muse_fakes import write_fake_muse
except ImportError:  # top-level discovery
    from fakes import base_env as dsh_base_env
    from fakes import write_fake_dsh
    from mimo_fakes import write_fake_mimo
    from mimo_fakes import base_env as mimo_base_env
    from muse_fakes import write_fake_muse


def _slice(name, paths):
    return {"name": name, "goal": "g-" + name,
            "write_set": list(paths)}


def _workers(*providers):
    return [{"provider": p, "agents": 1} for p in providers]


class _DispatchRoot(unittest.TestCase):
    """Real ``_dispatch_mixed_workers`` with real fake binaries."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.fake_dsh = write_fake_dsh(self.root / "fake-dsh")
        self.fake_mimo = self.root / "fake-mimo"
        write_fake_mimo(self.fake_mimo, mode="ok")
        self.fake_muse = write_fake_muse(self.root / "fake-muse",
                                         mode="success")
        self.env = dsh_base_env(self.root, fake_dsh=self.fake_dsh,
                                sessions=self.root / "sessions")
        self.env.update(mimo_base_env(
            self.root, fake_mimo=self.fake_mimo))
        self.env.update({
            "MUSE_BIN": str(self.fake_muse),
            "FAKE_MUSE_ARGV": str(self.root / "muse-argv.jsonl"),
            "FAKE_MUSE_SESSIONS": str(self.root / "muse-sessions"),
            "FAKE_DSH_ARGV": str(self.root / "dsh-argv.jsonl"),
            "FAKE_MIMO_ARGV": str(self.root / "mimo-argv.jsonl"),
            "DSH_LIVE_SCALING": "0",
            "DSH_AUTO_SKILLS": "off",
            "DSH_RETRY_BACKOFF_BASE_SECONDS": "0",
            "DSH_RETRY_BACKOFF_CAP_SECONDS": "0",
        })
        self.tasks = {}

    def _run_env(self, **extra):
        env = dict(self.env)
        env.update(extra)
        return mock.patch.dict(os.environ, env, clear=False)

    def _cfg(self, **extra):
        from deepseek_mcp.config import load_config
        (self.root / "config.json").write_text("{}", encoding="utf-8")
        env = dict(self.env)
        env.update(extra)
        with mock.patch.dict(os.environ, env, clear=False):
            return load_config(config_path=self.root / "config.json",
                               env=env)

    def _dispatch(self, cfg, handler, slices, workers, **kw):
        tasks = {}

        def spy(cfg_, workspace, task, **kwargs):
            label = str(kwargs.get("label") or "")
            tasks[label] = str(task or "")
            if ("Reply with exactly READY" in str(task or "")
                    or label == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            return handler(label, task, workspace)

        orig = H._execute_once
        H._execute_once = spy
        try:
            with self._run_env():
                merged = H._dispatch_mixed_workers(
                    cfg, str(self.workspace), "Build it.", workers,
                    run={}, slices=slices, exec_kwargs=dict(kw))
        finally:
            H._execute_once = orig
        self.tasks = tasks
        return merged

    def _ok(self, **extra):
        record = {"status": "ok", "answer": "done", "vendor": "dsh",
                  "tokens_in": 1, "tokens_out": 1,
                  "estimated_cost_usd": 0.0, "output_files": []}
        record.update(extra)
        return record


class TestR4A4DeletionVisible(_DispatchRoot):
    """BLOCKING R3#2/NEW-setup: deletions are verification failures."""

    def test_deleted_assigned_file_fails_worker(self):
        out = self.workspace / "out"
        out.mkdir()
        (out / "old.txt").write_text("stale\n", encoding="utf-8")
        (out / "keep.txt").write_text("keep\n", encoding="utf-8")

        def handler(label, task, workspace):
            if "mimo" in str(label or ""):
                os.remove(Path(workspace) / "out" / "old.txt")
                Path(workspace, "out", "new.txt").write_text(
                    "new\n", encoding="utf-8")
            else:
                Path(workspace, "b.md").write_text("b\n", encoding="utf-8")
            return self._ok()

        merged = self._dispatch(
            self._cfg(), handler,
            [_slice("part-a", ["out/"]), _slice("part-b", ["b.md"])],
            [{"provider": "mimo", "agents": 1},
             {"provider": "deepseek", "agents": 1}])
        self.assertNotEqual(
            merged.get("status"), "ok",
            "a worker that deletes an assigned baseline file must fail "
            "verification (old code could not see deletions): %r" % (merged,))
        self.assertIn("part-a", merged.get("unfinished_slices") or [])
        self.assertNotIn("part-b", merged.get("unfinished_slices") or [])

    def test_same_size_mtime_rewrite_outside_assignment_fails(self):
        # A foreign rewrite that preserves size AND mtime is invisible to
        # size/mtime snapshots; the content hash must catch it.
        (self.workspace / "b.md").write_text("b-stale\n", encoding="utf-8")
        (self.workspace / "a.md").write_text("a-stale\n", encoding="utf-8")
        foreign = self.workspace / "a.md"
        mtime = foreign.stat().st_mtime_ns

        def handler(label, task, workspace):
            if "mimo" in str(label or ""):
                Path(workspace, "a.md").write_text("a-new\n",
                                                  encoding="utf-8")
            else:
                target = Path(workspace) / "a.md"
                # Same byte length as "a-stale\n": size AND mtime match
                # the baseline, so only a content hash can see it.
                target.write_text("a-stalE\n", encoding="utf-8")
                os.utime(str(target), ns=(mtime, mtime))
                Path(workspace, "b.md").write_text("b-new\n",
                                                  encoding="utf-8")
            return self._ok()

        merged = self._dispatch(
            self._cfg(), handler,
            [_slice("part-a", ["a.md"]), _slice("part-b", ["b.md"])],
            [{"provider": "mimo", "agents": 1},
             {"provider": "deepseek", "agents": 1}])
        self.assertNotEqual(
            merged.get("status"), "ok",
            "a same-size/same-mtime foreign rewrite must fail "
            "verification (old size+mtime snapshots were blind): %r"
            % (merged,))

    def test_worker_roots_are_unique_temp_dirs(self):
        seen_roots = {}

        def handler(label, task, workspace):
            seen_roots[str(label or "")] = str(workspace)
            own = "a.md" if "mimo" in str(label or "") else "b.md"
            Path(workspace, own).write_text("x\n", encoding="utf-8")
            return self._ok()

        with self._run_env():
            pass
        merged = self._dispatch(
            self._cfg(), handler,
            [_slice("part-a", ["a.md"]), _slice("part-b", ["b.md"])],
            [{"provider": "mimo", "agents": 1},
             {"provider": "deepseek", "agents": 1}])
        self.assertEqual(merged.get("status"), "ok")
        roots = [p for label, p in seen_roots.items()
                 if label != "builder-probe"]
        self.assertEqual(len(set(roots)), 2)
        for path in set(roots):
            self.assertNotEqual(os.path.realpath(path),
                                os.path.realpath(str(self.workspace)))
            self.assertFalse(
                str(path).startswith(str(self.workspace)),
                "worker trees must live in connector-owned temp roots, "
                "never under the shared workspace: %r" % (path,))
        self.assertFalse(
            Path(str(self.workspace) + ".workers").exists(),
            "no predictable sibling tree may remain (old code kept "
            "<workspace>.workers and rmtree'd it on the next run)")


class TestR4A4MergeDstSymlink(unittest.TestCase):
    """BLOCKING R3#2: the merge checks the final destination itself."""

    def test_preexisting_dst_symlink_is_refused(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        worker_root = root / "worker"
        worker_root.mkdir()
        shared = root / "shared"
        shared.mkdir()
        outside = root / "outside.txt"
        outside.write_text("OUTSIDE\n", encoding="utf-8")
        (worker_root / "evil.md").write_text("evil\n", encoding="utf-8")
        link = shared / "evil.md"
        try:
            os.symlink(str(outside), str(link))
        except (OSError, NotImplementedError) as exc:
            self.skipTest("cannot create symlinks here: %s" % exc)
        copied, failed = H._merge_worker_files(
            str(worker_root), ["evil.md"], str(shared))
        self.assertEqual(list(copied), [])
        self.assertIn("evil.md", list(failed),
                      "a pre-existing destination symlink must refuse the "
                      "merge (old code followed it with copy2): %r %r"
                      % (copied, failed))
        self.assertEqual(outside.read_text(encoding="utf-8"), "OUTSIDE\n")


class TestR4A4ForceDshSyntax(_DispatchRoot):
    """BLOCKING R3#3: force_dsh is authoritative; assert dsh CLI syntax."""

    def test_muse_named_wrapper_runs_dsh_syntax_successfully(self):
        wrapper = self.root / "muse"
        shutil.copy(str(self.fake_dsh), str(wrapper))
        try:
            wrapper.chmod(wrapper.stat().st_mode | 0o111)
        except OSError:
            pass
        self.assertTrue(H._is_muse_bin(str(wrapper)))
        cfg = self._cfg(DSH_BUILDER_PROVIDER="muse",
                        DSH_BUILDER_MODEL="muse-ember-1.0",
                        DSH_BIN=str(wrapper))
        target = H._resolve_target(cfg, "muse", "muse-ember-1.0",
                                   source="job")
        (self.workspace / "PLAN.json").write_text(json.dumps(
            {"slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]},
                        {"name": "part-b", "goal": "gb",
                         "write_set": ["b.md"]}]}), encoding="utf-8")

        results = {}
        orig = H._execute_once

        def spy(cfg_, ws, task, **kw):
            res = orig(cfg_, ws, task, **kw)
            results[str(kw.get("label") or "")] = res
            return res

        H._execute_once = spy
        try:
            with self._run_env():
                H._dispatch_mixed_workers(
                    cfg, str(self.workspace), "Build the two parts.",
                    H.parse_workers({"workers": [
                        {"provider": "muse", "agents": 1},
                        {"provider": "deepseek", "agents": 1}]}),
                    run={},
                    exec_kwargs={"model_spec": target, "role": "builder",
                                 "contributor_ok": False})
        finally:
            H._execute_once = orig
        # The workers write nothing, so the merge is partial -- but the
        # dsh entry's own execution must succeed through the dsh binary.
        dsh_res = [res for label, res in results.items()
                   if label.endswith("deepseek")]
        self.assertTrue(dsh_res, "the dsh worker never executed: %r"
                        % (sorted(results),))
        for res in dsh_res:
            self.assertEqual(
                res.get("status"), "ok",
                "force_dsh must yield a successful dsh result (old code "
                "re-routed the Muse-named wrapper through the Muse "
                "adapter): %r" % (res,))
        argv_path = self.root / "dsh-argv.jsonl"
        rows = []
        for line in argv_path.read_text(
                encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        launched = [r for r in rows
                    if isinstance(r, list) and r and r[0] == str(wrapper)
                    and "Reply with exactly READY" not in " ".join(r)]
        self.assertTrue(launched, "the wrapper binary never launched")
        # The dsh ENTRY's launch (not the muse worker's, which uses the
        # same wrapper through the muse adapter under the tested R3
        # wrapper contract): it must carry dsh CLI syntax.  On old code
        # the entry was re-routed through the Muse adapter, so no
        # dsh-syntax row exists and this fails there.
        dsh_launched = [r for r in launched
                        if not (len(r) > 1 and r[1] == "exec")]
        self.assertTrue(dsh_launched,
                        "the dsh entry never launched with dsh syntax "
                        "(old code re-routed it through the Muse "
                        "adapter): %r" % (launched,))
        for argv in dsh_launched:
            self.assertIn("--profile", argv,
                          "force_dsh must run dsh CLI syntax (old code "
                          "re-routed through the Muse adapter): %r" % (argv,))
            self.assertIn("--json", argv)
            self.assertNotIn("exec", argv[:2])


class TestR4A4DshSessionLive(_DispatchRoot):
    """BLOCKING R3#4: real dsh session events persist without a throttle wait."""

    def test_parse_event_normalises_dsh_session_id(self):
        parsed = H.parse_event({"type": "session", "version": 4,
                                "id": "s-9"})
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.get("session_id"), "s-9",
                         "a real dsh session event must normalise to the "
                         "session_id key the live capture checks (old code "
                         "kept only kind/id and never tripped it): %r"
                         % (parsed,))

    def test_real_dsh_session_event_persisted_live(self):
        # The REAL dsh CLI shape ({type:session,id} on the wire,
        # {kind:session,id} parsed) reaches the durable run record
        # through the live callback while the worker is still blocked --
        # no throttle wait, no join, no post-return stamp.  Old code
        # checked only the session_id/session keys and missed it.
        from deepseek_mcp.config import load_config
        (self.root / "runs").mkdir(parents=True, exist_ok=True)
        cfg = load_config(include_file=False)
        cfg._values.update({"dsh_bin": str(self.fake_dsh),
                            "state_dir": str(self.root / "state"),
                            "runs_dir": str(self.root / "runs"),
                            "log_dir": str(self.root / "runs")})
        run = {"id": "r4a4-dsh-live", "kind": "harness",
               "created": "2026-11-21T00:00:00+00:00",
               "title": "r4a4 dsh live", "status": "running",
               "prompt": "Build it.", "files": []}
        release = threading.Event()
        raw = {"type": "session", "version": 4, "id": "session-fake-live"}
        parsed = H.parse_event(dict(raw))

        def spy(cfg_, ws, task, **kw):
            label = str(kw.get("label") or "")
            if "builder-probe" in label or "READY" in str(task or ""):
                return {"status": "ok", "answer": "READY"}
            live = kw.get("live_usage_cb")
            if callable(live):
                try:
                    live(raw, parsed)
                except Exception:
                    pass
            release.wait(30)
            return {"status": "ok", "answer": "done", "vendor": "dsh",
                    "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0}

        orig = H._execute_once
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
                record_path = self.root / "runs" / "r4a4-dsh-live.json"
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
                    seen, "the real dsh session shape must reach the "
                    "durable record live (old code missed id-only "
                    "events): %r" % (parsed,))
                self.assertEqual(seen["w0"]["session_id"],
                                 "session-fake-live")
            finally:
                release.set()
                thread.join(30)
        finally:
            H._execute_once = orig

class _PublicJobsRoot(unittest.TestCase):
    """Public ``jobs.start_job`` submission with a stubbed spawn."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "ws").mkdir()
        (self.root / "jobs").mkdir()
        (self.root / "state").mkdir()
        (self.root / "runs").mkdir()
        from deepseek_mcp import jobs as J
        from deepseek_mcp.config import load_config
        self._J = J
        cfg = load_config(include_file=False)
        cfg._values.update({
            "state_dir": str(self.root / "state"),
            "jobs_dir": str(self.root / "jobs"),
            "log_dir": str(self.root / "runs"),
            "harness_workspace": str(self.root / "ws"),
            "max_harness_jobs": 8,
            "reserve_resume_slot": True,
            "admission_heartbeat_seconds": 30.0,
            "admission_lease_seconds": 90.0,
            "mimo_max_concurrent_agents": 1,
        })
        self.cfg = cfg
        # NOTE: J.subprocess IS the global subprocess module, so the
        # stub below replaces subprocess.Popen process-wide for the
        # duration of the test.  Tests needing a REAL child must use
        # self._real_popen (captured before stubbing).
        self._real_popen = subprocess.Popen
        proc = mock.Mock()
        proc.pid = os.getpid()
        proc.poll.return_value = None
        popen = mock.patch.object(J.subprocess, "Popen",
                                  return_value=proc)
        self.addCleanup(popen.stop)
        popen.start()
        from deepseek_mcp import admission as _A
        self._store = _A.AdmissionStore(
            str(self.root / "state" / "queue"),
            heartbeat_seconds=30.0, lease_seconds=90.0)

    def _submit(self, tool, args, tag="parts"):
        run_ids = []
        args = dict(args)
        args.setdefault("prompt", "Build the %s." % tag)
        args.setdefault("workspace", str(self.root / "ws"))
        args.setdefault("wait_seconds", 0)
        self._J.start_job(tool, args, cfg=self.cfg, wait=0,
                          on_start=lambda run_id, _s: run_ids.append(
                              run_id))
        return run_ids[0] if run_ids else None

    def _record_for_run(self, run_id):
        return self._store._load_item(run_id)

    def _status_for_run(self, run_id):
        path = self.root / "jobs" / (run_id + ".status.json")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}


class TestR4A4AdmissionWorkerSet(_PublicJobsRoot):
    """BLOCKING R3#5: admission and execution resolve the same workers."""

    def test_config_workers_reach_slot_accounting(self):
        self.cfg._values.update({
            "workers": [{"provider": "mimo", "agents": 1},
                        {"provider": "deepseek", "agents": 1}]})
        run_id = self._submit("harness_deepseek", {}, tag="cfg-workers")
        self.assertTrue(run_id)
        record = self._record_for_run(run_id)
        self.assertIsNotNone(record)
        providers = sorted(
            str(entry.get("provider") or "")
            for entry in (record.get("workers") or [])
            if isinstance(entry, dict))
        self.assertEqual(
            providers, ["deepseek", "mimo"],
            "config-file workers must reach admission like explicit ones "
            "(old code resolved them only at execution): %r"
            % (record.get("workers"),))
        from deepseek_mcp import admission as _A
        self.assertEqual(sorted(_A._record_vendors(record)),
                         ["dsh", "mimo"])

    def test_resume_restores_saved_workers(self):
        from deepseek_mcp.store import save_run
        saved_id = "20240101-000000-abcd1234"
        (self.root / "runs").mkdir(parents=True, exist_ok=True)
        run = {"id": saved_id, "created": "2024-01-01T00:00:00",
               "prompt": "Build the resume-workers.",
               "system": "test",
               "workers": [{"provider": "mimo", "agents": 1,
                            "vendor": "mimo"},
                           {"provider": "deepseek", "agents": 1,
                            "vendor": "dsh"}]}
        save_run(run, self.cfg)
        run_id = self._submit(
            "resume_deepseek", {"run_id": saved_id}, tag="resume-workers")
        self.assertTrue(run_id)
        record = self._record_for_run(run_id)
        self.assertIsNotNone(record)
        providers = sorted(
            str(entry.get("provider") or "")
            for entry in (record.get("workers") or [])
            if isinstance(entry, dict))
        self.assertEqual(
            providers, ["deepseek", "mimo"],
            "a public resume must restore the saved run's worker set "
            "(old code resolved zero vendors at admission): %r"
            % (record.get("workers"),))

class TestR4A4CrosscheckEvidence(unittest.TestCase):
    """BLOCKING mixed-crosscheck: namespaced ids, isolated evidence."""

    def test_namespaced_merge_keeps_both_vendors_same_id(self):
        from deepseek_mcp import crosscheck as C
        mimo = {"parts": [{"id": "p1"}],
                "findings": [{"id": "F1", "part": "p1"}],
                "requirements": [{"id": "R1"}],
                "rounds": [{"id": "R1"}],
                "status": "ok"}
        dsh = {"parts": [{"id": "p1"}],
               "findings": [{"id": "F1", "part": "p1"}],
               "requirements": [{"id": "R1"}],
               "rounds": [{"id": "R1"}],
               "status": "ok"}
        combined = C.merge_vendor_artifacts(
            [mimo, dsh], namespaces=["mimo", "dsh"])
        findings = sorted(str(f.get("id")) for f in combined["findings"])
        self.assertIn("F1", findings)
        self.assertIn("dsh:F1", findings,
                      "the second vendor's finding must survive namespaced "
                      "(old code silently dropped it): %r" % (findings,))
        reqs = sorted(str(r.get("id")) for r in combined["requirements"])
        self.assertIn("R1", reqs)
        self.assertIn("dsh:R1", reqs)
        # Without namespaces the historical first-record-wins stays.
        plain = C.merge_vendor_artifacts([mimo, dsh])
        self.assertEqual(
            sorted(str(f.get("id")) for f in plain["findings"]), ["F1"])

    def test_collect_vendor_evidence_unions_files(self):
        from deepseek_mcp import crosscheck as C
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "CROSSCHECK.mimo.json").write_text(json.dumps(
            {"parts": [{"id": "p1"}],
             "findings": [{"id": "F1"}],
             "requirements": [], "rounds": [],
             "crews": [], "rescues": []}), encoding="utf-8")
        (root / "CROSSCHECK.dsh.json").write_text(json.dumps(
            {"parts": [{"id": "p2"}],
             "findings": [{"id": "F1"}],
             "requirements": [], "rounds": [],
             "crews": [], "rescues": []}), encoding="utf-8")
        union = H._collect_vendor_evidence(str(root), ["mimo", "deepseek"])
        findings = sorted(str(f.get("id")) for f in union["findings"])
        self.assertIn("F1", findings)
        self.assertIn("dsh:F1", findings)


class TestR4A4EvidenceFromIsolatedTree(_DispatchRoot):
    """Initial per-vendor evidence flows through the approved merge."""

    def test_vendor_evidence_file_merges_not_foreign(self):
        from deepseek_mcp import crosscheck as C

        def handler(label, task, workspace):
            if "mimo" in str(label or ""):
                Path(workspace, "a.md").write_text("a\n", encoding="utf-8")
                (Path(workspace)
                 / C.vendor_artifact_name("mimo")).write_text(json.dumps(
                     {"parts": [{"id": "p1"}],
                      "findings": [{"id": "F1"}],
                      "requirements": [], "rounds": [],
                      "crews": [], "rescues": []}),
                    encoding="utf-8")
            else:
                Path(workspace, "b.md").write_text("b\n", encoding="utf-8")
            return self._ok()

        merged = self._dispatch(
            self._cfg(), handler,
            [_slice("part-a", ["a.md"]), _slice("part-b", ["b.md"])],
            [{"provider": "mimo", "agents": 1},
             {"provider": "deepseek", "agents": 1}])
        self.assertEqual(
            merged.get("status"), "ok",
            "a worker's own evidence file must verify, never count as "
            "foreign (old code failed the worker): %r" % (merged,))
        self.assertTrue(
            (self.workspace / C.vendor_artifact_name("mimo")).is_file(),
            "the per-vendor evidence file must merge to the shared tree")
        union = H._collect_vendor_evidence(
            str(self.workspace), ["mimo", "deepseek"])
        self.assertIn("F1", [str(f.get("id"))
                             for f in union.get("findings", [])])


class TestR4A4CancelIntentAndPidSafety(_PublicJobsRoot):
    """BLOCKING detached-cancel + stale-PID: intent first, verified signals."""

    def test_cancel_persists_intent_before_signalling(self):
        run_id = self._submit("harness_deepseek",
                              {"workers": [{"provider": "mimo",
                                            "agents": 1}]},
                              tag="cancel-intent")
        self.assertEqual(self._status_for_run(run_id).get("status"),
                         "running")
        from deepseek_mcp import jobs as J
        state = J.cancel_job(run_id, cfg=self.cfg, reason="test cancel")
        self.assertEqual(state.get("status"), "cancelled")
        self.assertEqual(state.get("cancel_reason"), "test cancel")
        # The intent is durable on the status file (a worker spawning
        # while cancel runs must observe it); old code wrote only the
        # terminal state with no intent marker.
        self.assertTrue(state.get("cancel_requested"),
                        "cancel intent must be persisted: %r" % (state,))

    def test_stale_pid_with_wrong_identity_is_never_signalled(self):
        from deepseek_mcp import jobs as J
        # A REAL sleeper (not the stubbed Popen above): cancel must
        # verify identity before signalling it.
        sleeper = self._real_popen(["sleep", "30"])
        self.addCleanup(sleeper.kill)
        time.sleep(0.2)
        self.assertIsNone(sleeper.poll())
        run_id = self._submit("harness_deepseek", {}, tag="stale-pid")
        status_path = self.root / "jobs" / (run_id + ".status.json")
        status = json.loads(status_path.read_text(encoding="utf-8"))
        # Point the legacy child entry at a LIVE foreign pid whose
        # recorded identity is wrong: cancel must refuse it.  The job
        # pid itself is neutralized (a dead pid takes no snapshot and
        # draws no survivor signals), so the ONLY path that could touch
        # the sleeper is the child_pid entry under test.  (The stubbed
        # spawn records the test's own pid as the job pid; leaving it
        # would make the survivor sweep -- correctly -- reap the
        # sleeper as a descendant of that pid.)
        status["pid"] = 999999999
        status.pop("job_start_time", None)
        status.pop("job_pgid", None)
        status["child_pid"] = sleeper.pid
        status["child_start_time"] = "ticks 1"
        status["child_pgid"] = 1
        status_path.write_text(json.dumps(status), encoding="utf-8")
        J.cancel_job(run_id, cfg=self.cfg, reason="stale pid test")
        self.assertIsNone(
            sleeper.poll(),
            "a pid whose recorded identity mismatches must never be "
            "signalled (old code killed the bare child_pid)")
        self.assertEqual(
            J.cancel_job(run_id, cfg=self.cfg).get("status"), "cancelled")

    def test_typed_job_entries_verify_recorded_identity(self):
        from deepseek_mcp import jobs as J
        me = os.getpid()
        state = {"child_pid": me,
                 "child_start_time": "definitely-wrong",
                 "child_pgid": 1}
        self.assertEqual(J._typed_job_entries(state, run_id="r"), [])


class TestR4A4CostGates(_DispatchRoot):
    """BLOCKING cost: every attempt accounted, retry gated, vendor priced."""

    def test_retry_never_starts_after_ceiling(self):
        calls = {"n": 0}

        def handler(label, task, workspace):
            calls["n"] += 1
            own = "a.md" if "mimo" in str(label or "") else "b.md"
            Path(workspace, own).write_text("x\n", encoding="utf-8")
            return {"status": "error", "answer": None, "exit_code": 1,
                    "error": "boom", "vendor": "dsh",
                    "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 1.0, "output_files": []}

        merged = self._dispatch(
            self._cfg(), handler,
            [_slice("part-a", ["a.md"]), _slice("part-b", ["b.md"])],
            [{"provider": "deepseek", "agents": 1},
             {"provider": "deepseek", "agents": 1}],
            cost_ceiling_usd=1.0)
        self.assertEqual(
            calls["n"], 2,
            "two first attempts run (one per worker), but neither may "
            "retry once the ceiling is reached: %r" % (calls,))
        self.assertTrue(any("ceiling" in str(e.get("error") or "")
                            for e in merged.get("errors") or []),
                        "the refused retry must be recorded: %r"
                        % (merged.get("errors"),))

    def test_mixed_estimate_uses_vendor_pricing(self):
        from deepseek_mcp import budget as B
        estimate = H._mixed_builder_estimate(
            {}, [{"provider": "mimo", "agents": 1, "vendor": "mimo"},
                 {"provider": "deepseek", "agents": 1, "vendor": "dsh"}],
            1, 600)
        self.assertTrue(estimate.get("cost_known"))
        models = [str(p.get("model")) for p in
                  estimate["basis"]["mixed_workers"]]
        self.assertTrue(any("mimo" in m for m in models), models)
        dsh_only = B.estimate_phase_cost("deepseek-flash", "builder", 1,
                                        600)
        self.assertNotEqual(estimate.get("cost_usd"),
                            dsh_only.get("cost_usd"),
                            "a mixed builder must never admit on the "
                            "dsh-only figure (old code priced MiMo phases "
                            "with the dsh model)")

    def test_cost_admit_reserves_mixed_estimate(self):
        from deepseek_mcp import budget as B
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ledger = B.CostLedger(str(Path(tmp.name) / "ledger"))
        budget = type("B", (), {"max_cost_usd": 100.0})()
        estimate = H._mixed_builder_estimate(
            {"mimo_default_model": "mimo-v2.6-flash"},
            [{"provider": "mimo", "agents": 1, "vendor": "mimo"}], 1, 600)
        from deepseek_mcp import budget as _B
        run = {"id": "r4a4-mimo-admit"}
        admission = H._cost_admit(run, {}, ledger, "builder", 1, 600,
                                  budget, estimate=estimate)
        self.assertIsNotNone(admission)
        self.assertNotIn("error", admission,
                         "a priced MiMo builder must admit: %r" % (admission,))
        events = run.get("cost_ledger_events") or []
        reserved = [e for e in events if e.get("event") == "reserved"]
        self.assertTrue(reserved, "no reservation recorded: %r" % (events,))
        self.assertAlmostEqual(reserved[0].get("estimate") or 0.0,
                               estimate.get("cost_usd") or 0.0, places=6,
                               msg="the reservation must be the vendor-priced "
                               "mixed estimate, not the dsh-only figure")
        dsh_only = _B.estimate_phase_cost(
            "deepseek-flash", "builder", 1, 600).get("cost_usd")
        self.assertNotEqual(reserved[0].get("estimate"), dsh_only)

    def test_live_guard_prices_codex_cache_keys(self):
        from deepseek_mcp import budget as B
        guard = B.LiveCostGuard(
            limit=100.0, reserved=0.0, model="muse-spark-1.3",
            prices={"muse-spark-1.3": {"miss": 0.5, "hit": 0.05,
                                       "out": 2.0}})
        usage = {"input_tokens": 1000, "cached_input_tokens": 500,
                 "cache_write_input_tokens": 500, "output_tokens": 100}
        self.assertFalse(guard.observe(usage, "muse-spark-1.3"))
        # (1000*0.5 + 1000*0.05 + 100*2.0)/1e6 = 750/1e6.
        self.assertAlmostEqual(guard.observed_usd, 0.00075, places=9,
                               msg="codex cache keys must be priced "
                               "(old code ignored them): %.9f"
                               % guard.observed_usd)


class TestR4A4MusePrompts(_DispatchRoot):
    """BLOCKING NEW: Muse teams get native delegation instructions."""

    def _task_text(self, vendor):
        from deepseek_mcp.quality import build_harness_task
        return build_harness_task("Do the thing.", 4, "auto",
                                  quality=False, concurrency=4,
                                  vendor=vendor)

    def test_muse_prompt_has_no_dsh_wording(self):
        text = self._task_text("muse")
        for banned in ("workflow", "parallel()", "ACTIVATION_LIMIT",
                       "Harness allows", "children alive"):
            self.assertNotIn(
                banned, text,
                "Muse instructions must not carry dsh-only wording %r "
                "(old code sent the Harness prompt to Muse)" % banned)
        for required in ("Delegate every subagent", "Muse concurrency "
                         "limit", "Muse reviewer agent"):
            self.assertIn(required, text)

    def test_muse_prompt_differs_from_dsh(self):
        # Old code ignored the vendor and returned the dsh text for
        # muse too; the muse variant must differ while the dsh output
        # stays byte-identical.
        from deepseek_mcp.quality import build_harness_task
        self.assertNotEqual(
            self._task_text("muse"), self._task_text("dsh"),
            "muse and dsh prompts must differ (old code sent one "
            "Harness prompt to both)")
        self.assertEqual(self._task_text("dsh"),
                         build_harness_task("Do the thing.", 4, "auto",
                                            quality=False, concurrency=4))
        self.assertIn("workflow", self._task_text("dsh"))
        self.assertNotIn("Delegate every subagent", self._task_text("dsh"))

    def test_mixed_workers_receive_their_own_prompts(self):
        # End to end through the PUBLIC run_harness: the production
        # per-worker prompt builder feeds each fake binary.  Assert the
        # actual prompt text each binary received.
        (self.workspace / "PLAN.json").write_text(json.dumps(
            {"slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]},
                        {"name": "part-b", "goal": "gb",
                         "write_set": ["b.md"]}]}), encoding="utf-8")
        tstasks = {}
        orig = H._execute_once

        def spy(cfg_, workspace, task, **kw):
            tstasks[str(kw.get("label") or "")] = str(task or "")
            return orig(cfg_, workspace, task, **kw)

        H._execute_once = spy
        try:
            with self._run_env():
                try:
                    H.run_harness(
                        {"prompt": "Build the two parts.",
                         "workspace": str(self.workspace),
                         "workers": [{"provider": "muse", "agents": 2},
                                     {"provider": "deepseek", "agents": 2}],
                         "subagents": 0,
                         "quality": False,
                         "independent_review": False},
                        self._cfg())
                except RuntimeError:
                    # Expected: the real fake binaries write no files, so
                    # verification cannot pass.  The per-worker prompts
                    # were still built and delivered before that.
                    pass
        finally:
            H._execute_once = orig
        muse_tasks = [t for label, t in tstasks.items()
                      if "muse" in label and "READY" not in t
                      and "Build the two parts" in t]
        dsh_tasks = [t for label, t in tstasks.items()
                     if "deepseek" in label and "READY" not in t
                     and "Build the two parts" in t]
        self.assertTrue(muse_tasks, "no muse worker prompt captured: %r"
                        % (sorted(tstasks),))
        self.assertTrue(dsh_tasks, "no dsh worker prompt captured: %r"
                        % (sorted(tstasks),))
        for task in muse_tasks:
            self.assertIn("Delegate every subagent", task,
                          "the muse worker must receive native delegation "
                          "instructions (what the fake muse binary got)")
            for banned in ("workflow", "parallel()", "ACTIVATION_LIMIT"):
                self.assertNotIn(
                    banned, task,
                    "Muse prompt must not carry dsh-only wording %r" % banned)
        for task in dsh_tasks:
            self.assertIn("parallel()", task,
                          "the dsh worker keeps Harness instructions")


class TestR4A4SmokeProofs(unittest.TestCase):
    """The opt-in smoke script proves from run-record evidence."""

    def _run(self):
        return {
            "workers": [
                {"provider": "mimo", "agents": 1, "vendor": "mimo",
                 "slices": [{"name": "part1", "goal": "g",
                             "write_set": ["out/part1.txt"]}]},
                {"provider": "deepseek", "agents": 1, "vendor": "dsh",
                 "slices": [{"name": "part2", "goal": "g",
                             "write_set": ["out/part2.txt"]}]}],
            "worker_diffs": [
                {"worker": "w0", "vendor": "mimo",
                 "approved": ["out/part1.txt"],
                 "merged": ["out/part1.txt"], "merge_failed": [],
                 "complete": ["out/part1.txt"]},
                {"worker": "w1", "vendor": "dsh",
                 "approved": ["out/part2.txt"],
                 "merged": ["out/part2.txt"], "merge_failed": [],
                 "complete": ["out/part2.txt"]}],
            "usage_by_vendor": {
                "mimo": {"tokens_in": 10, "tokens_out": 5,
                         "cost_usd": 0.001},
                "dsh": {"tokens_in": 12, "tokens_out": 6,
                        "cost_usd": 0.002}},
            "worker_usage": [
                {"worker": "w0", "vendor": "mimo", "tokens_in": 10,
                 "tokens_out": 5, "cost_usd": 0.001, "cost_known": True},
                {"worker": "w1", "vendor": "dsh", "tokens_in": 12,
                 "tokens_out": 6, "cost_usd": 0.002, "cost_known": True}],
            "estimated_cost_usd": 0.003,
        }

    def test_disjoint_proof_uses_private_diffs(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                               / "scripts"))
        try:
            import live_parallel_smoke as S
        finally:
            sys.path.pop(0)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = Path(tmp.name)
        (ws / "out").mkdir()
        (ws / "out" / "part1.txt").write_text("MIMO-SLICE part one\n")
        (ws / "out" / "part2.txt").write_text("DSH-SLICE part two\n")
        ok, evidence = S.prove_disjoint(ws, self._run())
        self.assertTrue(ok, evidence)
        approved_only = self._run()
        for d in approved_only["worker_diffs"]:
            d.pop("complete", None)
        ok0, evidence0 = S.prove_disjoint(ws, approved_only)
        self.assertFalse(ok0, evidence0)
        bad = self._run()
        bad["worker_diffs"][0]["merge_failed"] = ["out/part1.txt"]
        bad["worker_diffs"][0]["merged"] = []
        ok2, evidence2 = S.prove_disjoint(ws, bad)
        self.assertFalse(ok2, evidence2)

    def test_usage_proof_uses_run_record(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                               / "scripts"))
        try:
            import live_parallel_smoke as S
        finally:
            sys.path.pop(0)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = Path(tmp.name)
        ok, evidence = S.prove_usage(ws, self._run())
        self.assertTrue(ok, evidence)
        no_proc = self._run()
        no_proc.pop("worker_usage", None)
        ok0, evidence0 = S.prove_usage(ws, no_proc)
        self.assertFalse(ok0, evidence0)
        bad = self._run()
        del bad["usage_by_vendor"]["mimo"]
        ok2, evidence2 = S.prove_usage(ws, bad)
        self.assertFalse(ok2, evidence2)


if __name__ == "__main__":
    unittest.main()
