"""3.15.1 I.1 + I.2 — regression tests for mixed MiMo+dsh dispatch.

Covers (BRIEF_3.15.1 ``## I.`` items 1 and 2):

I.1  The MiMo worker really launches the ``mimo`` binary and the deepseek
     worker the ``dsh`` binary.  Driven through the real
     ``harness._dispatch_mixed_workers`` -> real ``harness._execute_once``
     routing with fake binaries configured as ``cfg.mimo_bin``/``cfg.dsh_bin``
     and the builder ``model_spec`` (deepseek) in ``exec_kwargs`` — exactly
     what ``run_harness`` passes today.  The argv capture env
     (``FAKE_MIMO_ARGV``/``FAKE_DSH_ARGV``) proves which binary was exec'd
     and with which ``-m`` model.

I.2  (a) Slices produced BEFORE dispatch land in PLAN.json on disk before any
     worker runs, and every worker receives a DISJOINT slice set with
     disjoint write sets (its own ``## Assigned slices`` section only).
     (b) When no disjoint split is possible the mixed job is REFUSED with a
     clear message and ZERO worker processes are launched.

These are the tests that would have caught the 3.15.1 live failures (two dsh
processes for a MiMo+dsh job; both workers writing the whole task).  On
92d1945 the I.1/I.2 assertions below fail by design; they pass once the
MiMo-target fix (I.1) and the pre-dispatch slice split/refusal fix (I.2)
land.

Run: ``python -m unittest tests.test_i151_mixed_dispatch -v`` (also collected
by ``python -m unittest discover -s tests`` and by pytest).
"""

import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from crewforeman_mcp import harness as H

try:  # package import under ``python -m unittest tests....``
    from tests.fakes import base_env as dsh_base_env
    from tests.fakes import write_fake_dsh
    from tests.mimo_fakes import base_env as mimo_base_env
    from tests.mimo_fakes import write_fake_mimo
except ImportError:  # top-level discovery
    from fakes import base_env as dsh_base_env
    from fakes import write_fake_dsh
    from mimo_fakes import base_env as mimo_base_env
    from mimo_fakes import write_fake_mimo


# ---------------------------------------------------------------- helpers


class _Cfg(dict):
    """Config usable as dict AND as attribute object (dict or Config code)."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


def _cfg_get(cfg, key, default=None):
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        return cfg.get(key, default)
    return getattr(cfg, key, default)


def _spec_get(spec, name, default=""):
    """Read a field from a model_spec that may be dict, dataclass or None."""
    if spec is None:
        return default
    if isinstance(spec, dict):
        return spec.get(name, default) or default
    return getattr(spec, name, default) or default


def _norm_record(rec):
    """Normalise one fake argv-capture record to ``{argv0, argv, task}``.

    Accepts both contract shapes: a JSON array per invocation
    (``[argv0, ...]`` — the fake contract) and a JSON object with
    ``argv0``/``argv``/``task`` keys (the W1-A design note).
    """
    if isinstance(rec, list):
        argv = [str(a) for a in rec]
        return {"argv0": argv[0] if argv else "", "argv": argv,
                "task": " ".join(argv)}
    if isinstance(rec, dict):
        argv = [str(a) for a in (rec.get("argv") or [])]
        argv0 = str(rec.get("argv0") or (argv[0] if argv else ""))
        task = rec.get("task")
        if task is None:
            task = " ".join(argv)
        return {"argv0": argv0, "argv": argv, "task": str(task)}
    return {"argv0": "", "argv": [], "task": ""}


def _argv_records(path):
    """All fake invocations recorded at *path* (JSONL, append-per-invocation)."""
    path = Path(path)
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        out.append(_norm_record(rec))
    return out


def _model_flag_value(argv):
    for i, arg in enumerate(argv):
        if arg in ("-m", "--model") and i + 1 < len(argv):
            return argv[i + 1]
    return ""


def _builder_model_spec():
    """The builder ``model_spec`` ``run_harness`` passes today (deepseek)."""
    try:
        from crewforeman_mcp.model_policy import ModelTarget
        return ModelTarget(provider="deepseek", model="deepseek-flash",
                           vendor="deepseek", base_url="", api="",
                           api_key_env="")
    except Exception:
        return {"provider": "deepseek", "model": "deepseek-flash",
                "vendor": "deepseek"}


def _dual_slice(name, writes):
    """Slice carrying both key spellings (``name``/``id``, ``write_set``/``writes``)."""
    return {"name": name, "id": name, "goal": "produce %s" % name,
            "writes": list(writes), "write_set": list(writes)}


def _slice_names(sl):
    return str(sl.get("name") or sl.get("id") or sl) if isinstance(sl, dict) else str(sl)


def _slice_writes(sl):
    if isinstance(sl, dict):
        return [str(p) for p in (sl.get("write_set") or sl.get("writes") or [])]
    return []


def _is_planning_call(label, task):
    label = (label or "").lower()
    task = (task or "").lower()
    return ("plan" in label or "slice" in label or "plan.json" in task
            or "write set" in task or "write-set" in task)


# ---------------------------------------------------------------- fixture


class _MixedDispatchRoot(unittest.TestCase):
    """Temp root with fake ``mimo`` + fake ``dsh`` wired as real binaries."""

    TASK = "Build the two parts."

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="i151-dispatch-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.fake_mimo = write_fake_mimo(self.root / "fake-mimo", mode="ok")
        self.fake_dsh = write_fake_dsh(self.root / "fake-dsh", mode="ok")
        self.mimo_argv = self.root / "mimo-argv.jsonl"
        self.dsh_argv = self.root / "dsh-argv.jsonl"
        env = dsh_base_env(self.root)
        env.update(mimo_base_env(self.root, self.fake_mimo))
        env["FAKE_MIMO_ARGV"] = str(self.mimo_argv)
        env["FAKE_DSH_ARGV"] = str(self.dsh_argv)
        self._saved_env = dict(os.environ)
        os.environ.clear()
        os.environ.update(env)
        self.addCleanup(self._restore_env)
        # The dsh child env is scrubbed; keep the argv-capture keys visible
        # so the fake contract (FAKE_* capture env) survives scrubbing.
        self._orig_child_env = getattr(H, "_child_env", None)
        if self._orig_child_env is not None:
            def _keep_capture(cfg, policy, model_spec, _orig=self._orig_child_env):
                child = _orig(cfg, policy, model_spec)
                for key, value in os.environ.items():
                    if key.startswith("FAKE_") or key in ("MIMO_BIN",
                                                         "MIMO_OS_SANDBOX"):
                        child[key] = value
                return child
            H._child_env = _keep_capture
            self.addCleanup(self._restore_child_env)

    def _restore_child_env(self):
        if self._orig_child_env is not None:
            H._child_env = self._orig_child_env

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self._saved_env)

    def cfg(self, **extra):
        cfg = _Cfg({
            "dsh_bin": str(self.fake_dsh),
            "dsh_provider": "deepseek",
            "dsh_model": "deepseek-flash",
            "mimo_bin": str(self.fake_mimo),
            "mimo_default_model": "mimo-default",
            "os_sandbox": "off",
            "timeout": 60,
            "state_dir": str(self.root),
        })
        cfg.update(extra)
        return cfg

    def workers(self):
        return H.parse_workers({"workers": [
            {"provider": "mimo", "agents": 1},
            {"provider": "deepseek", "agents": 1},
        ]})

    def dispatch(self, cfg=None, workers=None, run=None, task=None,
                 exec_kwargs=None):
        return H._dispatch_mixed_workers(
            cfg if cfg is not None else self.cfg(),
            str(self.workspace),
            task if task is not None else self.TASK,
            workers if workers is not None else self.workers(),
            run=run if run is not None else {},
            exec_kwargs=dict(exec_kwargs or {}))

    def write_plan(self, slices):
        (self.workspace / "PLAN.json").write_text(
            json.dumps({"slices": list(slices)}), encoding="utf-8")

    def _launches(self, bin_path):
        want = os.path.basename(str(bin_path))
        out = []
        for rec in _argv_records(self.mimo_argv) + _argv_records(self.dsh_argv):
            argv0 = rec.get("argv0") or ""
            if not (os.path.basename(argv0) == want
                    or argv0.endswith(str(bin_path))):
                continue
            # Count worker runs, not auxiliary probes: the H.2 state-dir
            # probe (`mimo debug paths`) and resume checks (`session list`)
            # legitimately invoke the same binary outside the run itself.
            argv = rec.get("argv") or []
            if len(argv) > 1 and argv[1] in ("debug", "session"):
                continue
            # The builder quota probe ("Reply with exactly READY ...") runs
            # before dispatch with the EXACT worker model; it is not a
            # worker run.
            if "Reply with exactly READY" in " ".join(argv):
                continue
            out.append(rec)
        return out

    def mimo_launches(self):
        return self._launches(self.fake_mimo)

    def dsh_launches(self):
        return self._launches(self.fake_dsh)


# ------------------------------------------------------------------- I.1


class TestI1BinarySelection(_MixedDispatchRoot):
    """I.1 — argv[0] must be mimo for the MiMo worker and dsh for the other."""

    def test_mixed_dispatch_launches_mimo_and_dsh_binaries(self):
        # A disjoint plan up front lets the mixed job dispatch (the I.2
        # contract refuses unsplittable jobs), so we observe the real launches.
        self.write_plan([_dual_slice("part-a", ["a.md"]),
                         _dual_slice("part-b", ["b.md"])])
        self.dispatch(exec_kwargs={"model_spec": _builder_model_spec(),
                                   "role": "builder"})
        mimo_runs = self.mimo_launches()
        dsh_runs = self.dsh_launches()
        self.assertEqual(
            len(mimo_runs), 1,
            "MiMo worker must launch the mimo binary exactly once (got %d "
            "mimo launches; capture %s)" % (len(mimo_runs), self.mimo_argv))
        self.assertEqual(
            len(dsh_runs), 1,
            "deepseek worker must launch the dsh binary exactly once (got %d "
            "dsh launches; capture %s)" % (len(dsh_runs), self.dsh_argv))
        mimo_name = Path(self.cfg()["mimo_bin"]).name
        dsh_name = Path(self.cfg()["dsh_bin"]).name
        self.assertIn(mimo_name, mimo_runs[0]["argv0"])
        self.assertIn(dsh_name, dsh_runs[0]["argv0"])
        self.assertNotIn(dsh_name, mimo_runs[0]["argv0"],
                         "MiMo worker launched the dsh binary: %r"
                         % mimo_runs[0]["argv0"])
        self.assertNotIn(mimo_name, dsh_runs[0]["argv0"],
                         "deepseek worker launched the mimo binary: %r"
                         % dsh_runs[0]["argv0"])

    def test_each_worker_receives_its_own_model(self):
        cfg = self.cfg()
        self.write_plan([_dual_slice("part-a", ["a.md"]),
                         _dual_slice("part-b", ["b.md"])])
        seen = []
        orig_execute_once = H._execute_once

        def spy(cfg_, workspace, task, **kw):
            ms = kw.get("model_spec")
            if ("Reply with exactly READY" in str(task or "")
                    or str(kw.get("label") or "") == "builder-probe"):
                # Builder quota probe, not a worker dispatch: answer
                # healthy without recording or launching.
                return {"status": "ok", "answer": "READY"}
            seen.append({"label": kw.get("label"),
                         "provider": _spec_get(ms, "provider"),
                         "model": _spec_get(ms, "model"),
                         "vendor": _spec_get(ms, "vendor"),
                         "task": task})
            return orig_execute_once(cfg_, workspace, task, **kw)

        H._execute_once = spy
        self.addCleanup(lambda: setattr(H, "_execute_once", orig_execute_once))
        self.dispatch(cfg=cfg, exec_kwargs={"model_spec": _builder_model_spec(),
                                            "role": "builder"})
        mimo_model = str(_cfg_get(cfg, "mimo_default_model", "mimo-default"))
        dsh_model = str(_cfg_get(cfg, "dsh_model", "deepseek-flash"))
        mimo_seen = [s for s in seen if "mimo" in str(s.get("label") or "").lower()]
        dsh_seen = [s for s in seen if "mimo" not in str(s.get("label") or "").lower()]
        self.assertTrue(mimo_seen and dsh_seen, seen)
        # The MiMo worker's target must be the MiMo target (mimo_default_model).
        self.assertIn(
            mimo_model, mimo_seen[0]["model"],
            "MiMo worker model_spec must carry %r, got %r (all calls: %r)"
            % (mimo_model, mimo_seen[0]["model"], seen))
        mimo_identity = "%s/%s/%s" % (mimo_seen[0].get("provider"),
                                      mimo_seen[0].get("model"),
                                      mimo_seen[0].get("vendor"))
        self.assertTrue(
            "mimo" in mimo_identity.lower() or "xiaomi" in mimo_identity.lower(),
            "MiMo worker must run under the MiMo provider, got %r"
            % (mimo_seen[0],))
        # The other worker keeps the deepseek builder model (explicitly via
        # model_spec or implicitly via cfg.dsh_model when no spec is passed).
        dsh_eff_model = dsh_seen[0]["model"] or str(
            _cfg_get(cfg, "dsh_model", ""))
        self.assertIn(dsh_model, dsh_eff_model,
                      "deepseek worker must keep %r, got %r"
                      % (dsh_model, dsh_eff_model))
        # argv-level: the mimo launch carries ``-m <mimo_default_model>`` and
        # never the deepseek model; the dsh launch never carries the mimo one.
        mimo_runs = self.mimo_launches()
        dsh_runs = self.dsh_launches()
        self.assertEqual(len(mimo_runs), 1, self.mimo_argv)
        self.assertEqual(len(dsh_runs), 1, self.dsh_argv)
        mimo_flag = _model_flag_value(mimo_runs[0]["argv"])
        self.assertTrue(
            mimo_flag and mimo_model in mimo_flag,
            "mimo argv must carry -m %s, got %r (argv %r)"
            % (mimo_model, mimo_flag, mimo_runs[0]["argv"]))
        self.assertNotIn(dsh_model, " ".join(mimo_runs[0]["argv"]),
                         "mimo launch must not receive the deepseek model")
        self.assertNotIn(mimo_model, " ".join(dsh_runs[0]["argv"]),
                         "dsh launch must not receive the mimo model")
        if _model_flag_value(dsh_runs[0]["argv"]):
            self.assertIn(
                dsh_model, _model_flag_value(dsh_runs[0]["argv"]),
                "dsh launch must carry the deepseek model")


# ------------------------------------------------------------------- I.2


class TestI2SliceSplitting(_MixedDispatchRoot):
    """I.2 — disjoint slices before dispatch; refuse when no split is possible."""

    def _install_recorder(self, plan_answer):
        """Replace ``_execute_once`` with an offline recorder.

        Worker calls are recorded (label/task/PLAN.json state); anything that
        looks like a planning step returns *plan_answer* as its ``answer`` so
        the fix can consume the plan whichever seam it uses (the
        ``exec_kwargs['slice_planner']`` callable or an internal planning
        execution).
        """
        state = {"worker_calls": [], "plan_calls": 0}
        plan = json.dumps(plan_answer)

        def planner(*_args, **_kwargs):
            return plan

        def fake_execute_once(cfg, workspace, task, **kw):
            label = kw.get("label")
            if _is_planning_call(label, task):
                state["plan_calls"] += 1
                return {"status": "ok", "answer": plan}
            if ("Reply with exactly READY" in str(task or "")
                    or str(label or "") == "builder-probe"):
                # Builder quota probe (exact worker model, pre-dispatch):
                # healthy here; never counted as a worker run.
                return {"status": "ok", "answer": "READY"}
            pj = Path(workspace) / "PLAN.json"
            plan_on_disk = pj.exists()
            plan_slices = []
            if plan_on_disk:
                try:
                    plan_slices = list(
                        json.loads(pj.read_text(encoding="utf-8"))
                        .get("slices") or [])
                except Exception:
                    plan_slices = []
            state["worker_calls"].append({
                "label": label, "task": task,
                "plan_on_disk": plan_on_disk, "plan_slices": plan_slices,
            })
            # Produce the worker's own slice files: the merge verifies
            # fresh per-assignment output against a dispatch-time
            # snapshot, so a silent recorder would fail and retry
            # (duplicating worker_calls).  Only files named in this
            # worker's own "## Assigned slices" section are written.
            try:
                section = str(task or "")
                marker = "## Assigned slices"
                if marker in section:
                    section = section.split(marker, 1)[1]
                for name in re.findall(r"[A-Za-z0-9_./-]+\.md\b", section):
                    target = Path(workspace) / name
                    if not str(name).startswith("/"):
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text("produced\n", encoding="utf-8")
            except Exception:
                pass
            vendor = "mimo" if "mimo" in str(label or "").lower() else "dsh"
            return {"status": "ok", "answer": "done", "vendor": vendor,
                    "tokens_in": 1, "tokens_out": 1, "estimated_cost_usd": 0.0}

        orig = H._execute_once
        H._execute_once = fake_execute_once
        self.addCleanup(lambda: setattr(H, "_execute_once", orig))
        return state, planner

    def test_disjoint_slices_produced_before_dispatch(self):
        self.assertFalse((self.workspace / "PLAN.json").exists(),
                         "PLAN.json must start absent (builders write it later)")
        plan = {"slices": [
            _dual_slice("part-a", ["a.md"]),
            _dual_slice("part-b", ["b.md"]),
        ]}
        state, planner = self._install_recorder(plan)
        self.dispatch(exec_kwargs={"slice_planner": planner,
                                   "model_spec": _builder_model_spec()})
        calls = state["worker_calls"]
        self.assertTrue(calls, "no worker was dispatched")
        # PLAN.json with slices is on disk BEFORE each worker runs.
        for call in calls:
            self.assertTrue(
                call["plan_on_disk"],
                "PLAN.json was not on disk when %s started" % call["label"])
            self.assertTrue(
                call["plan_slices"],
                "PLAN.json had no slices when %s started" % call["label"])
        # Workers get disjoint slices; each task carries only its own slice.
        per_call_names = []
        for call in calls:
            names = [n for n in ("part-a", "part-b") if n in call["task"]]
            self.assertEqual(
                len(names), 1,
                "worker %s must see exactly one assigned slice, got %r in %r"
                % (call["label"], names, call["task"]))
            self.assertIn("## Assigned slices", call["task"],
                          "worker %s task must carry its own '## Assigned "
                          "slices' section" % call["label"])
            own = names[0]
            other = "part-b" if own == "part-a" else "part-a"
            self.assertNotIn(other, call["task"],
                             "worker %s also received sibling slice %s"
                             % (call["label"], other))
            # Disjoint write sets visible in the assigned slice section.
            own_file = "a.md" if own == "part-a" else "b.md"
            other_file = "b.md" if own == "part-a" else "a.md"
            self.assertIn(own_file, call["task"])
            self.assertNotIn(other_file, call["task"])
            per_call_names.append(own)
        self.assertEqual(sorted(per_call_names), ["part-a", "part-b"],
                         "slices must partition across workers, got %r"
                         % per_call_names)
        # Explicit disjointness of the write sets handed to the workers.
        self.assertFalse({"a.md"} & {"b.md"})

    def test_mixed_job_refused_without_splittable_plan(self):
        # Overlapping write sets: no disjoint split is possible -> REFUSE.
        plan = {"slices": [
            _dual_slice("part-a", ["shared.md"]),
            _dual_slice("part-b", ["shared.md"]),
        ]}
        state, planner = self._install_recorder(plan)
        run = {}
        raised = None
        try:
            self.dispatch(run=run, exec_kwargs={
                "slice_planner": planner,
                "model_spec": _builder_model_spec()})
        except Exception as exc:  # MixedJobUnsplittable / RuntimeError
            raised = exc
        refusal_words = ("refus", "slice", "split", "plan", "disjoint",
                         "unsplittable", "write set")
        if raised is not None:
            msg = str(raised).lower()
            self.assertTrue(
                any(word in msg for word in refusal_words),
                "refusal must explain the missing split, got: %r" % msg)
            cls_name = type(raised).__name__
            self.assertTrue(
                isinstance(raised, RuntimeError)
                or "Unsplittable" in cls_name or "Mixed" in cls_name,
                "refusal must raise MixedJobUnsplittable/RuntimeError, got %s"
                % cls_name)
            if run.get("status") is not None:
                self.assertEqual(run.get("status"), "error",
                                 "run.status must be 'error' on refusal, got %r"
                                 % run.get("status"))
        else:
            self.assertEqual(
                run.get("status"), "error",
                "no exception raised and run.status is not 'error': job was "
                "not refused (run=%r)" % run)
            err = str(run.get("error") or run.get("reason") or "").lower()
            self.assertTrue(
                any(word in err for word in refusal_words),
                "run.error must explain the missing split, got: %r" % err)
        # Refusal must happen BEFORE any worker process runs.
        self.assertEqual(
            state["worker_calls"], [],
            "workers ran despite an unsplittable plan: %r"
            % state["worker_calls"])
        self.assertEqual(self.mimo_launches(), [],
                         "mimo must not run when the job is refused")
        self.assertEqual(self.dsh_launches(), [],
                         "dsh must not run when the job is refused")


if __name__ == "__main__":
    unittest.main()
