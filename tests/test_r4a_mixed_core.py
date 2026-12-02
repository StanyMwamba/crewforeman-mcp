"""Round 4a core mixed-team fixes: partition, merge, recovery, status.

Covers (REVIEW_CODEX_R3 BLOCKING items 2-4, harness side):

item 2 (partition): every worker needs a NONEMPTY assignment; slice paths
  are canonicalized (``src/a.py`` vs ``src/../src/a.py`` compare equal)
  and directory overlaps are rejected (``src`` covers ``src/a.py``).
item 3 (merge): each worker's own assigned files are verified BEFORE
  merging (an empty-handed worker fails instead of merging silently);
  a sibling failure never reports overall builder ``ok`` (``partial``
  instead) and gets one focused per-worker retry.
item 4 (recovery/status): live status is published BEFORE threads join
  and persisted durably (not only in memory); each worker's live session
  (incl. adapters' ``transport_session_id``) is captured from live events
  and persisted; resume restores only unfinished workers with their
  ORIGINAL slice assignments and sessions (vendor affinity, never a
  cross-vendor redistribution that leaves a worker empty).

Every test below fails on the pre-R4a code: the partition tests dispatch
duplicate work (or raise nothing), the merge tests report ``ok``, the
status test publishes nothing until the join, and the resume helper does
not exist.
"""

import json
import os
import shutil
import tempfile
import threading
import os
import time
import unittest
from pathlib import Path

from crewforeman_mcp import harness as H

try:  # package import under ``python -m unittest tests....``
    from tests import mimo_fakes as _mimo_fakes
    from tests import muse_fakes as _muse_fakes
except ImportError:  # top-level discovery
    import mimo_fakes as _mimo_fakes
    import muse_fakes as _muse_fakes


class _Cfg(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)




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
    """Config whose binaries are stubbed (worker launches go via spy).

    ``bin_root`` (a temp dir the caller owns) hosts a real executable
    stand-in for ``dsh_bin``: mixed dispatch validates executability up
    front and refuses a configured-but-unusable binary.  An explicit
    ``dsh_bin`` in ``extra`` still wins.
    """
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


def _workers(*providers):
    return H.parse_workers({"workers": [
        {"provider": p, "agents": 1} for p in providers]})


def _slice(name, writes):
    return {"name": name, "goal": "produce %s" % name,
            "write_set": list(writes)}


# ---------------------------------------------------------------------------
# item 2: canonicalized, directory-aware partition checks (pure unit)
# ---------------------------------------------------------------------------

class TestCanonicalPartition(unittest.TestCase):

    def test_dotdot_canonicalizes_equal(self):
        self.assertEqual(
            H.slice_write_set({"write_set": ["src/../src/a.py"]}),
            ["src/a.py"])

    def test_noncanonical_overlap_detected(self):
        slices = [_slice("s1", ["src/a.py"]),
                  _slice("s2", ["src/../src/a.py"])]
        self.assertFalse(
            H.write_sets_disjoint(slices),
            "src/a.py vs src/../src/a.py must compare equal "
            "(old code treated them as disjoint)")

    def test_directory_overlap_rejected(self):
        self.assertFalse(
            H.write_sets_disjoint([_slice("s1", ["src"]),
                                   _slice("s2", ["src/a.py"])]),
            "directory 'src' covers 'src/a.py' (old code accepted this)")
        self.assertFalse(
            H.write_sets_disjoint([_slice("s1", ["src/"]),
                                   _slice("s2", ["src"])]),
            "trailing-slash spellings of one dir must compare equal")

    def test_nested_directory_overlap_rejected(self):
        self.assertFalse(
            H.write_sets_disjoint([_slice("s1", ["src/a"]),
                                   _slice("s2", ["src/a/b/c.py"])]))

    def test_disjoint_control_passes(self):
        self.assertTrue(H.write_sets_disjoint(
            [_slice("s1", ["a.md"]), _slice("s2", ["b.md"])]))
        self.assertTrue(H.write_sets_disjoint(
            [_slice("s1", ["src/a.py"]), _slice("s2", ["src/b.py"])]))
        self.assertTrue(H.write_sets_disjoint(
            [_slice("s1", ["src-a.py"]), _slice("s2", ["src/a.py"])]))


# ---------------------------------------------------------------------------
# item 2: dispatch refuses unsplittable jobs (no duplicate work)
# ---------------------------------------------------------------------------

class _DispatchRoot(unittest.TestCase):

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-core-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.calls = []
        orig = H._execute_once

        def spy(cfg, workspace, task, **kw):
            self.calls.append({"label": kw.get("label"), "task": task})
            return {"status": "ok", "answer": "READY"}

        H._execute_once = spy
        self.addCleanup(lambda: setattr(H, "_execute_once", orig))

    def worker_calls(self):
        return [c for c in self.calls
                if str(c.get("label") or "").startswith("builder-")
                and c.get("label") != "builder-probe"]

    def dispatch(self, workers, slices, run=None):
        return H._dispatch_mixed_workers(
            _bogus_cfg(str(self.root), state_dir=str(self.root)),
            str(self.workspace), "Build it.", workers,
            run=(run if run is not None else {}),
            slices=[dict(s) for s in slices],
            exec_kwargs={"slice_planner": lambda: '{"slices": []}'})

    def test_empty_assignment_refused(self):
        # 3 workers, 2 slices: the third worker would get the whole task.
        workers = _workers("mimo", "deepseek", "mimo")
        with self.assertRaises(H.MixedJobUnsplittable) as caught:
            self.dispatch(workers, [_slice("s1", ["a.md"]),
                                    _slice("s2", ["b.md"])])
        self.assertIn("empty", str(caught.exception).lower())
        self.assertEqual(self.worker_calls(), [],
                         "no worker may launch when one has no assignment "
                         "(old code dispatched duplicate work)")

    def test_canonical_overlap_refused(self):
        workers = _workers("mimo", "deepseek")
        with self.assertRaises(H.MixedJobUnsplittable):
            self.dispatch(workers, [_slice("s1", ["src/a.py"]),
                                    _slice("s2", ["src/../src/a.py"])])
        self.assertEqual(self.worker_calls(), [],
                         "non-canonicalized overlap must refuse before "
                         "dispatch (old code ran duplicate work)")

    def test_directory_overlap_refused(self):
        workers = _workers("mimo", "deepseek")
        with self.assertRaises(H.MixedJobUnsplittable):
            self.dispatch(workers, [_slice("s1", ["src"]),
                                    _slice("s2", ["src/a.py"])])
        self.assertEqual(self.worker_calls(), [],
                         "directory overlap must refuse before dispatch "
                         "(old code ran duplicate work)")


# ---------------------------------------------------------------------------
# item 3: merge verifies each worker's writes; sibling failure != ok
# ---------------------------------------------------------------------------

class TestMergeVerifiesWrites(unittest.TestCase):
    """A worker that reports ok without writing its slice fails the merge."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-merge-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.calls = []
        self.orig = H._execute_once

    def tearDown(self):
        H._execute_once = self.orig

    def _install(self, handler):
        def spy(cfg, workspace, task, **kw):
            label = kw.get("label")
            if ("Reply with exactly READY" in str(task or "")
                    or label == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            self.calls.append(label)
            # Handlers write into the workspace the worker was given
            # (its private tree), like a real adapter would.
            return handler(label, task, workspace)
        H._execute_once = spy

    def _slices(self):
        return [_slice("part-a", ["a.md"]), _slice("part-b", ["b.md"])]

    def test_missing_slice_files_fail_the_worker_not_ok(self):
        # Only a.md exists BEFORE dispatch: the b.md worker is
        # empty-handed.  The mimo worker produces its slice mid-run; the
        # dsh worker writes nothing, so only part-b stays unfinished.
        (self.workspace / "a.md").write_text("stale-a\n", encoding="utf-8")

        def handler(label, task, workspace):
            if "mimo" in str(label or ""):
                (Path(workspace) / "a.md").write_text("a\n",
                                                      encoding="utf-8")
            return {"status": "ok", "answer": "done", "vendor": "dsh",
                    "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0,
                    "output_files": ["a.md", "b.md"]}

        self._install(handler)
        run = {}
        merged = H._dispatch_mixed_workers(
            _bogus_cfg(str(self.root), state_dir=str(self.root)),
            str(self.workspace), "Build it.",
            _workers("mimo", "deepseek"), run=run,
            slices=self._slices(), exec_kwargs={})
        self.assertNotEqual(merged.get("status"), "ok",
                            "a sibling failure must never report overall "
                            "builder ok (old code set ok + partial)")
        self.assertEqual(merged.get("status"), "partial")
        self.assertTrue(merged.get("partial"))
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-b"])
        self.assertTrue(
            any("b.md" in str(e.get("error")) for e in
                (merged.get("errors") or [])),
            "the failure must name the missing assigned file: %r"
            % (merged.get("errors"),))
        # The healthy sibling still merges.
        self.assertTrue(merged.get("answers"),
                        "the healthy worker's answer must still merge")

    def test_all_files_present_merges_ok(self):
        # Stale files pre-date dispatch: each worker must still produce
        # its own slice mid-run (freshness is measured against a
        # dispatch-time snapshot, so pre-existing files never satisfy a
        # worker on their own).
        (self.workspace / "a.md").write_text("stale-a\n", encoding="utf-8")
        (self.workspace / "b.md").write_text("stale-b\n", encoding="utf-8")

        def handler(label, task, workspace):
            if "mimo" in str(label or ""):
                (Path(workspace) / "a.md").write_text("a\n",
                                                      encoding="utf-8")
            else:
                (Path(workspace) / "b.md").write_text("b\n",
                                                      encoding="utf-8")
            return {"status": "ok", "answer": "done for %s" % label,
                    "vendor": "dsh", "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0,
                    "output_files": ["a.md", "b.md"]}

        self._install(handler)
        merged = H._dispatch_mixed_workers(
            _bogus_cfg(str(self.root), state_dir=str(self.root)),
            str(self.workspace), "Build it.",
            _workers("mimo", "deepseek"), run={},
            slices=self._slices(), exec_kwargs={})
        self.assertEqual(merged.get("status"), "ok")
        self.assertEqual(merged.get("unfinished_slices"), [])


class TestVerifierAttribution(unittest.TestCase):
    """Dispatch-time diff: pre-existing/sibling files never satisfy."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-attr-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.orig = H._execute_once

    def tearDown(self):
        H._execute_once = self.orig

    def _dispatch(self, handler):
        def spy(cfg, workspace, task, **kw):
            label = kw.get("label", "")
            if "builder-probe" in str(label):
                return {"status": "ok", "answer": "READY"}
            return handler(label, task, workspace)

        H._execute_once = spy
        return H._dispatch_mixed_workers(
            _bogus_cfg(str(self.root), state_dir=str(self.root)),
            str(self.workspace), "Build it.",
            _workers("mimo", "deepseek"), run={},
            slices=[_slice("part-a", ["a.md"]),
                    _slice("part-b", ["b.md"])],
            exec_kwargs={})

    def test_preexisting_file_does_not_satisfy_worker(self):
        # Both files pre-date dispatch; no worker writes anything mid-run.
        (self.workspace / "a.md").write_text("a\n", encoding="utf-8")
        (self.workspace / "b.md").write_text("stale\n", encoding="utf-8")

        def handler(label, task, workspace):
            return {"status": "ok", "answer": "done", "vendor": "dsh",
                    "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0,
                    "output_files": ["a.md", "b.md"]}

        merged = self._dispatch(handler)
        self.assertEqual(merged.get("status"), "error",
                         "an empty-handed team must not merge ok (old "
                         "code accepted pre-existing files as worker "
                         "output)")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a", "part-b"])

    def test_sibling_write_does_not_satisfy_worker(self):
        # w0 (mimo) produces only its OWN slice mid-run; w1 writes
        # nothing and its assigned file pre-dates dispatch.  w1 must fail
        # even though the sibling was productive: a sibling's fresh files
        # never satisfy another worker (old code credited them via a
        # shared-workspace existence check).  Active cross-writing (a
        # worker producing another slice's files) cannot be attributed
        # from shared-disk state alone; the disjoint task prompts own
        # that side.
        (self.workspace / "b.md").write_text("stale\n", encoding="utf-8")

        def handler(label, task, workspace):
            if "mimo" in str(label or ""):
                (Path(workspace) / "a.md").write_text("a\n",
                                                     encoding="utf-8")
            return {"status": "ok", "answer": "done", "vendor": "dsh",
                    "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0, "output_files": ["b.md"]}

        merged = self._dispatch(handler)
        self.assertEqual(merged.get("status"), "partial")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-b"])

    def test_absolute_slice_path_refused(self):
        with self.assertRaises(H.MixedJobUnsplittable):
            H._dispatch_mixed_workers(
                _bogus_cfg(str(self.root), state_dir=str(self.root)),
                str(self.workspace), "Build it.",
                _workers("mimo", "deepseek"), run={},
                slices=[_slice("part-a", ["/tmp/r4a-outside.md"]),
                        _slice("part-b", ["b.md"])],
                exec_kwargs={})

    def test_escaping_slice_path_refused(self):
        with self.assertRaises(H.MixedJobUnsplittable):
            H._dispatch_mixed_workers(
                _bogus_cfg(str(self.root), state_dir=str(self.root)),
                str(self.workspace), "Build it.",
                _workers("mimo", "deepseek"), run={},
                slices=[_slice("part-a", ["../escape.md"]),
                        _slice("part-b", ["b.md"])],
                exec_kwargs={})


class TestPerWorkerRetry(unittest.TestCase):
    """A sibling failure gets one focused retry of its own slices."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-retry-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        (self.workspace / "a.md").write_text("a\n", encoding="utf-8")
        (self.workspace / "b.md").write_text("b\n", encoding="utf-8")
        self.attempts = []
        self.orig = H._execute_once

    def tearDown(self):
        H._execute_once = self.orig

    def test_failed_worker_retried_once_with_own_slices(self):
        def spy(cfg, workspace, task, **kw):
            label = kw.get("label")
            if ("Reply with exactly READY" in str(task or "")
                    or label == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            self.attempts.append(label)
            if "mimo" in str(label or ""):
                return {"status": "error", "error": "boom", "exit_code": 1,
                        "output_files": ["a.md"]}
            Path(workspace, "b.md").write_text("updated b\n", encoding="utf-8")
            return {"status": "ok", "answer": "done", "vendor": "dsh",
                    "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0, "output_files": ["b.md"]}

        H._execute_once = spy
        run = {}
        merged = H._dispatch_mixed_workers(
            _bogus_cfg(str(self.root), state_dir=str(self.root)),
            str(self.workspace), "Build it.",
            _workers("mimo", "deepseek"), run=run,
            slices=[_slice("part-a", ["a.md"]),
                    _slice("part-b", ["b.md"])],
            exec_kwargs={})
        mimo_calls = [a for a in self.attempts if "mimo" in str(a)]
        self.assertEqual(len(mimo_calls), 2,
                         "the failed mimo worker must be retried once with "
                         "its own slices (old code ran it once and "
                         "reported ok): %r" % (self.attempts,))
        self.assertEqual(merged.get("status"), "partial")
        self.assertIn("part-a", merged.get("unfinished_slices") or [])

    def test_retry_success_recovers(self):
        calls = {"n": 0}

        def spy(cfg, workspace, task, **kw):
            label = kw.get("label")
            if ("Reply with exactly READY" in str(task or "")
                    or label == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            if "mimo" in str(label or ""):
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"status": "error", "error": "flaky",
                            "exit_code": 1, "output_files": ["a.md"]}
                Path(workspace, "a.md").write_text("updated a\n", encoding="utf-8")
            else:
                Path(workspace, "b.md").write_text("updated b\n", encoding="utf-8")
            return {"status": "ok", "answer": "done", "vendor": "dsh",
                    "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0,
                    "output_files": ["a.md", "b.md"]}

        H._execute_once = spy
        merged = H._dispatch_mixed_workers(
            _bogus_cfg(str(self.root), state_dir=str(self.root)),
            str(self.workspace), "Build it.",
            _workers("mimo", "deepseek"), run={},
            slices=[_slice("part-a", ["a.md"]),
                    _slice("part-b", ["b.md"])],
            exec_kwargs={})
        self.assertEqual(calls["n"], 2)
        self.assertEqual(merged.get("status"), "ok")
        self.assertNotIn("partial", merged)


# ---------------------------------------------------------------------------
# item 4: live status, session persistence, resume restoration
# ---------------------------------------------------------------------------

class TestLiveStatus(unittest.TestCase):
    """workers_status is visible DURING the run, not only after the join."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-live-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        (self.workspace / "a.md").write_text("a\n", encoding="utf-8")
        (self.workspace / "b.md").write_text("b\n", encoding="utf-8")
        self.orig = H._execute_once

    def tearDown(self):
        H._execute_once = self.orig

    def test_status_visible_before_join(self):
        release = threading.Event()

        def spy(cfg, workspace, task, **kw):
            label = kw.get("label")
            if ("Reply with exactly READY" in str(task or "")
                    or label == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            # Each worker produces its own slice mid-run (freshness is
            # verified against the dispatch snapshot) and reports its
            # live session through the live channel, like a real adapter.
            own = ("a.md" if "mimo" in str(label or "") else "b.md")
            Path(workspace, own).write_text("x\n", encoding="utf-8")
            live = kw.get("live_usage_cb")
            if callable(live):
                try:
                    live({"tool": "build", "session_id": "ses-%s" % label,
                          "transport_session_id": "tses-%s" % label},
                         {"tool": "build"})
                except Exception:
                    pass
            if "deepseek" in str(label or ""):
                release.wait(30)
            vendor = "mimo" if "mimo" in str(label or "") else "dsh"
            return {"status": "ok", "answer": "done", "vendor": vendor,
                    "transport": vendor,
                    "tokens_in": 1, "tokens_out": 1,
                    "estimated_cost_usd": 0.0, "output_files": [],
                    "session_id": "ses-%s" % label,
                    "transport_session_id": "tses-%s" % label}

        H._execute_once = spy
        run = {}
        errors = []
        result = {}

        def go():
            try:
                result["merged"] = H._dispatch_mixed_workers(
                    _bogus_cfg(str(self.root), state_dir=str(self.root)),
                    str(self.workspace), "Build it.",
                    _workers("mimo", "deepseek"), run=run,
                    slices=[_slice("part-a", ["a.md"]),
                            _slice("part-b", ["b.md"])],
                    exec_kwargs={})
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        thread = threading.Thread(target=go, daemon=True)
        thread.start()
        try:
            seen = None
            deadline = time.time() + 20
            while time.time() < deadline:
                status = run.get("workers_status")
                if isinstance(status, list) and len(status) == 2:
                    seen = status
                    break
                time.sleep(0.05)
            self.assertIsNotNone(
                seen, "workers_status must be published BEFORE the threads "
                "join (old code set it only after): run keys=%r"
                % sorted(run.keys()))
            self.assertEqual(
                sorted(w.get("vendor") for w in seen), ["dsh", "mimo"])
        finally:
            release.set()
            thread.join(30)
        self.assertFalse(errors, "dispatch raised: %r" % errors)
        # Sessions (incl. transport_session_id) persist per worker.
        resume = {item.get("key"): item
                  for item in run.get("worker_resume") or []}
        self.assertEqual(set(resume), {"w0", "w1"})
        for key, item in resume.items():
            self.assertTrue(item.get("session_id"),
                            "worker %s must persist its live session id "
                            "(old code dropped transport_session_id): %r"
                            % (key, item))


class TestMixedResumeArgs(unittest.TestCase):
    """Resume restores workers, unfinished slices and sessions."""

    def test_restore_workers_slices_sessions(self):
        # Legacy record without per-worker assignments: the unfinished
        # slice round-robins to the first worker and the empty worker is
        # DROPPED (never dispatched empty), keeping its session remapped.
        saved = {
            "workers": [
                {"provider": "mimo", "agents": 4, "vendor": "mimo"},
                {"provider": "deepseek", "agents": 8, "vendor": "dsh"},
            ],
            "planned_slices": [
                {"name": "part-a", "goal": "ga",
                 "write_set": ["a.md"]},
                {"name": "part-b", "goal": "gb",
                 "write_set": ["b.md"]},
            ],
            "unfinished_slices": ["part-b"],
            "worker_resume": [
                {"key": "w0", "vendor": "mimo",
                 "transport_session_id": "tses-mimo-1",
                 "session_id": None, "checkpoint": None},
                {"key": "w1", "vendor": "dsh", "session_id": "dsh-ses-7",
                 "transport_session_id": None, "checkpoint": None},
            ],
        }
        args = H._mixed_resume_args(saved)
        self.assertEqual(
            [(w["provider"], w["agents"]) for w in args["workers"]],
            [("mimo", 4)])
        self.assertEqual([s["name"] for s in args["_mixed_slices"]],
                         ["part-b"])
        self.assertEqual(args["_mixed_slices"][0]["write_set"], ["b.md"])
        self.assertEqual(args["_worker_sessions"],
                         {"w0": "tses-mimo-1"})

    def test_no_workers_no_resume_keys(self):
        self.assertEqual(H._mixed_resume_args({}), {})
        self.assertEqual(H._mixed_resume_args({"workers": []}), {})


# ---------------------------------------------------------------------------
# R4a-3 item 2: per-worker isolation (own tree, resolved paths, diffs, merge)
# ---------------------------------------------------------------------------

class _IsolatedRoot(unittest.TestCase):
    """Each dispatch runs workers in private trees (R4a-3 R3#2)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-isol-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.orig = H._execute_once
        self.workspaces = {}

    def tearDown(self):
        H._execute_once = self.orig

    def _dispatch(self, handler, slices=None, workers=None):
        def spy(cfg, workspace, task, **kw):
            label = kw.get("label")
            if ("Reply with exactly READY" in str(task or "")
                    or label == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            self.workspaces[str(label)] = str(workspace)
            return handler(label, task, workspace)

        H._execute_once = spy
        return H._dispatch_mixed_workers(
            _bogus_cfg(str(self.root), state_dir=str(self.root)),
            str(self.workspace), "Build it.",
            workers if workers is not None else _workers(
                "mimo", "deepseek"),
            run={},
            slices=(slices if slices is not None else self._slices()),
            exec_kwargs={})

    def _slices(self):
        return [_slice("part-a", ["a.md"]), _slice("part-b", ["b.md"])]

    def _ok(self, **extra):
        record = {"status": "ok", "answer": "done", "vendor": "dsh",
                  "tokens_in": 1, "tokens_out": 1,
                  "estimated_cost_usd": 0.0, "output_files": []}
        record.update(extra)
        return record

    def test_each_worker_gets_its_own_writable_tree(self):
        def handler(label, task, workspace):
            own = "a.md" if "mimo" in str(label or "") else "b.md"
            Path(workspace, own).write_text("x\n", encoding="utf-8")
            return self._ok()

        merged = self._dispatch(handler)
        self.assertEqual(merged.get("status"), "ok")
        roots = {label: path for label, path in self.workspaces.items()
                 if label != "builder-probe"}
        self.assertEqual(len(roots), 2)
        self.assertEqual(len(set(roots.values())), 2,
                         "mixed workers must not share one writable "
                         "workspace (old code dispatched both on the "
                         "same tree): %r" % (roots,))
        for path in set(roots.values()):
            self.assertNotEqual(
                os.path.realpath(path),
                os.path.realpath(str(self.workspace)))

    def test_idle_worker_not_satisfied_by_sibling_write(self):
        # w1 writes BOTH files (its own b.md plus w0's a.md); w0 writes
        # nothing.  Old code credited w0 with the sibling's fresh a.md
        # and merged ok; isolated trees leave w0 empty-handed (and w1
        # fails for the foreign write), so nothing merges.
        def handler(label, task, workspace):
            if "mimo" in str(label or ""):
                return self._ok()
            Path(workspace, "b.md").write_text("b\n", encoding="utf-8")
            Path(workspace, "a.md").write_text("sibling\n",
                                               encoding="utf-8")
            return self._ok()

        merged = self._dispatch(handler)
        self.assertNotEqual(merged.get("status"), "ok",
                            "an idle worker must never be satisfied by a "
                            "sibling's write (old code merged ok): %r"
                            % (merged,))
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a", "part-b"])
        # The sibling's cross-write never reaches the shared tree.
        self.assertFalse((self.workspace / "a.md").is_file())
        self.assertFalse((self.workspace / "b.md").is_file())

    def test_out_of_assignment_write_rejected_and_not_merged(self):
        (self.workspace / "a.md").write_text("stale-a\n",
                                             encoding="utf-8")
        (self.workspace / "b.md").write_text("stale-b\n",
                                             encoding="utf-8")

        def handler(label, task, workspace):
            if "mimo" in str(label or ""):
                Path(workspace, "a.md").write_text("a\n", encoding="utf-8")
                Path(workspace, "evil.md").write_text("evil\n",
                                                     encoding="utf-8")
            else:
                Path(workspace, "b.md").write_text("b\n", encoding="utf-8")
            return self._ok()

        merged = self._dispatch(handler)
        self.assertEqual(merged.get("status"), "partial")
        self.assertTrue(any("evil.md" in str(e.get("error"))
                            for e in merged.get("errors") or []),
                        "the foreign write must fail the worker: %r"
                        % (merged.get("errors"),))
        self.assertFalse((self.workspace / "evil.md").is_file(),
                         "unassigned files must never merge into the "
                         "shared tree")
        self.assertEqual((self.workspace / "b.md").read_text(
            encoding="utf-8"), "b\n")
        # The failed worker contributes nothing, not even its own file.
        self.assertEqual((self.workspace / "a.md").read_text(
            encoding="utf-8"), "stale-a\n")

    @unittest.skipIf(os.name == "nt",
                     "symlink escape needs POSIX symlinks")
    def test_symlink_escape_refused_before_dispatch(self):
        outside = self.root / "outside.md"
        outside.write_text("outside\n", encoding="utf-8")
        link = self.workspace / "link.md"
        try:
            os.symlink(str(outside), str(link))
        except (OSError, NotImplementedError) as exc:
            self.skipTest("cannot create symlinks here: %s" % exc)
        with self.assertRaises(H.MixedJobUnsplittable):
            self._dispatch(
                lambda label, task, workspace: self._ok(),
                slices=[_slice("part-a", ["link.md"]),
                        _slice("part-b", ["b.md"])])
        self.assertEqual(outside.read_text(encoding="utf-8"), "outside\n")


# ---------------------------------------------------------------------------
# R4a-3 NEW cost item: every attempt is accounted, not just the survivor
# ---------------------------------------------------------------------------

class TestMixedAttemptCost(unittest.TestCase):
    """Paid failures and retries all reach the merged totals (R4a-3)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-cost-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.orig = H._execute_once

    def tearDown(self):
        H._execute_once = self.orig

    def _paid(self, cost, tokens=10, status="ok", exit_code=0):
        return {"status": status, "answer": "done", "vendor": "dsh",
                "exit_code": exit_code,
                "tokens_in": tokens, "tokens_out": tokens,
                "total_tokens": 2 * tokens,
                "estimated_cost_usd": cost, "output_files": []}

    def _dispatch_with(self, handler):
        def spy(cfg, workspace, task, **kw):
            label = kw.get("label")
            if ("Reply with exactly READY" in str(task or "")
                    or label == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            return handler(label, task, workspace)

        H._execute_once = spy
        run = {}
        merged = H._dispatch_mixed_workers(
            _bogus_cfg(str(self.root), state_dir=str(self.root)),
            str(self.workspace), "Build it.",
            _workers("mimo", "deepseek"), run=run,
            slices=[_slice("part-a", ["a.md"]),
                    _slice("part-b", ["b.md"])],
            exec_kwargs={})
        return merged, run

    def test_retry_accounts_both_attempts(self):
        calls = {"n": 0}

        def handler(label, task, workspace):
            if "mimo" in str(label or ""):
                calls["n"] += 1
                if calls["n"] == 1:
                    return self._paid(1.0, status="error", exit_code=1)
                Path(workspace, "a.md").write_text("a\n", encoding="utf-8")
                return self._paid(0.5)
            Path(workspace, "b.md").write_text("b\n", encoding="utf-8")
            return self._paid(0.5)

        merged, run = self._dispatch_with(handler)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(merged.get("status"), "ok")
        # First attempt 1.0 + retry 0.5 + sibling 0.5: old code cleared
        # the first result before the merge and reported 1.0.
        self.assertAlmostEqual(
            merged.get("estimated_cost_usd"), 2.0, places=6,
            msg="every paid attempt must reach the merged total: %r"
            % (merged.get("estimated_cost_usd"),))
        self.assertEqual(merged.get("tokens_in"), 30)
        totals = run.get("usage_by_vendor") or {}
        cost = sum(float(v.get("cost_usd") or 0.0) for v in totals.values())
        self.assertAlmostEqual(cost, 2.0, places=6)

    def test_verify_failure_keeps_paid_usage(self):
        calls = {"n": 0}

        def handler(label, task, workspace):
            if "mimo" in str(label or ""):
                calls["n"] += 1
                if calls["n"] == 1:
                    # Paid but empty-handed: verification fails, the
                    # retry below recovers the slice.
                    return self._paid(1.0)
                Path(workspace, "a.md").write_text("a\n", encoding="utf-8")
                return self._paid(0.5)
            Path(workspace, "b.md").write_text("b\n", encoding="utf-8")
            return self._paid(0.5)

        merged, run = self._dispatch_with(handler)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(merged.get("status"), "ok")
        # Old code returned from verification before recording usage
        # and then overwrote the result: the first 1.0 vanished.
        self.assertAlmostEqual(
            merged.get("estimated_cost_usd"), 2.0, places=6,
            msg="a paid verify-failed attempt must stay in the totals: %r"
            % (merged.get("estimated_cost_usd"),))
        totals = run.get("usage_by_vendor") or {}
        cost = sum(float(v.get("cost_usd") or 0.0) for v in totals.values())
        self.assertAlmostEqual(cost, 2.0, places=6)

    def test_paid_failure_plus_retry_hits_whole_job_ceiling(self):
        calls = {"n": 0}

        def handler(label, task, workspace):
            if "mimo" in str(label or ""):
                calls["n"] += 1
                if calls["n"] == 1:
                    return self._paid(1.0, status="error", exit_code=1)
                Path(workspace, "a.md").write_text("a\n", encoding="utf-8")
                return self._paid(0.5)
            Path(workspace, "b.md").write_text("b\n", encoding="utf-8")
            return self._paid(0.5)

        merged, _run = self._dispatch_with(handler)
        ceiling = 1.5
        spent, _known = H._running_cost([merged])
        self.assertGreater(
            spent, ceiling,
            "first attempt 1.0 + retry 0.5 = 2.0 must trip a 1.5 ceiling "
            "(old code saw only the 1.0 survivor and passed the gate)")


# ---------------------------------------------------------------------------
# Adapter-owned files (long-prompt files) are never foreign writes
# ---------------------------------------------------------------------------

class _OwnedRoot(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-owned-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self._saved = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)

    def _mimo_result(self, task):
        from crewforeman_mcp import mimo_worker
        fake = self.root / "fake-mimo"
        fake = _mimo_fakes.write_fake_mimo(fake, mode="ok")
        env = _mimo_fakes.base_env(self.root, fake_mimo=fake)
        os.environ.update(env)
        os.environ["FAKE_MIMO_MODE"] = ""
        return mimo_worker.execute(
            {"mimo_os_sandbox": "off", "os_sandbox": "off"},
            str(self.workspace), task, model="mimo-default",
            mimo_bin=str(fake))

    def _muse_result(self, task):
        from crewforeman_mcp import muse_worker
        fake = self.root / "fake-muse"
        fake = _muse_fakes.write_fake_muse(fake, mode="success")
        env = _muse_fakes.base_env(self.root, fake_muse=fake)
        os.environ.update(env)
        os.environ["FAKE_MUSE_MODE"] = ""
        return muse_worker.execute(
            {}, str(self.workspace), task, model="muse-spark-1.3",
            muse_bin=str(fake))

    def test_mimo_long_task_reports_owned_prompt_file(self):
        result = self._mimo_result("do the thing: " + "x" * 3000)
        self.assertEqual(result["status"], "ok")
        owned = list(result.get("owned_files") or [])
        self.assertEqual(len(owned), 1)
        self.assertIn("mimo-task-", str(owned[0]))
        self.assertTrue(Path(str(owned[0])).is_file())

    def test_muse_long_task_reports_owned_prompt_file(self):
        result = self._muse_result("do the thing: " + "x" * 3000)
        self.assertEqual(result["status"], "ok")
        owned = list(result.get("owned_files") or [])
        self.assertEqual(len(owned), 1)
        self.assertIn("muse-task-", str(owned[0]))
        self.assertTrue(Path(str(owned[0])).is_file())

    def test_owned_file_never_counts_as_foreign(self):
        worker = {"provider": "mimo", "slices": [
            {"name": "part-a", "goal": "g", "write_set": ["a.md"]}]}
        prompt_path = self.workspace / "mimo-task-abc123.txt"
        prompt_path.write_text("prompt", encoding="utf-8")
        result = {"status": "ok", "session_logs": [],
                  "owned_files": [str(prompt_path)]}
        problems = H._verify_worker_writes(
            worker, result, str(self.workspace), baseline={})
        self.assertFalse(
            [p for p in problems if "outside its assignment" in p],
            "an adapter-owned file must never count as foreign: %r"
            % (problems,))
        # ... but an undeclared file still does.
        stray = self.workspace / "evil.md"
        stray.write_text("evil\n", encoding="utf-8")
        result2 = {"status": "ok", "session_logs": [], "owned_files": []}
        problems2 = H._verify_worker_writes(
            worker, result2, str(self.workspace), baseline={})
        self.assertTrue(
            any("outside its assignment" in p for p in problems2),
            "undeclared files must still fail: %r" % (problems2,))


if __name__ == "__main__":
    unittest.main()
