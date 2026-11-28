"""Round 4a-5 F1: resume restores the private checkout of a REAL killed run.

Wave-2 cross-check finding F1 (Lead-I): ``test_r4a5_resume_checkout.py``
interrupts via an in-process ``H._execute_once`` spy plus a test-written
``"interrupted"`` status -- never an actual killed fake-CLI subprocess.
This module closes that gap: a real 2-worker isolated dispatch runs the
repo's fake-CLI machinery as genuine OS subprocesses, the test SIGKILLs
the blocking worker's fake CLI mid-run, and the public
``crewforeman_resume`` tool must restore that worker's private checkout
with its unmerged edit intact and no ``checkout_data_loss``.

Fails on pre-R4A5 code: the old dispatch persists no ``worker_checkouts``
record, so the resume reseeds a fresh checkout and the edit is gone
(the resumed fake reports ``missing`` instead of ``saw:unmerged-edit``).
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

from deepseek_mcp import harness as H
from deepseek_mcp import platforms
from deepseek_mcp.config import load_config

try:
    from tests.fakes import base_env, write_fake_script
except ImportError:  # tests run as top-level modules
    from fakes import base_env, write_fake_script


SESSION = "rk-live"

_FAKE_BODY = '''#!/usr/bin/env python3
"""Real-kill resume fake: blocking s1 worker, fast s2 worker."""
import json
import os
import sys
import time
from pathlib import Path


def _flag(name):
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == name and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
        i += 1
    return None


def _emit(payload):
    print(json.dumps(payload), flush=True)


task = sys.argv[-1] if len(sys.argv) else ""
if task.lstrip().startswith("Reply with exactly READY"):
    _emit({"type": "final", "text": "READY"})
    sys.exit(0)

workspace = Path(_flag("--dir") or _flag("--workspace") or _flag("--cd")
                 or Path.cwd())
root = Path(os.environ["RK_ROOT"])
state_path = root / "rk-state.json"
try:
    state = json.loads(state_path.read_text(encoding="utf-8"))
except Exception:
    state = {}

with open(str(root / "rk-argv.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv) + "\\n")
with open(str(root / "rk-tasks.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"pid": os.getpid(), "task": task}) + "\\n")

if "- s2 (" in task:
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "s2.txt").write_text("s2-done\\n", encoding="utf-8")
    _emit({"type": "final", "text": "s2 done"})
    sys.exit(0)

# s1 branch: the interrupt victim.  EVERY invocation reports, records
# its pid, then blocks on the gate file: the interrupt phase has no
# gate, so the test can kill each attempt (initial + the one bounded
# retry); the resume phase pre-creates the gate so the restored worker
# finishes promptly.  First invocation writes the genuine unmerged
# edit; later invocations read BEFORE writing, so a reseeded checkout
# is observable as ``missing`` instead of ``saw``.
count = int(state.get("s1", 0))
state["s1"] = count + 1
try:
    state_path.write_text(json.dumps(state), encoding="utf-8")
except OSError:
    pass
workspace.mkdir(parents=True, exist_ok=True)
target = workspace / "wrote.txt"
try:
    prior = target.read_text(encoding="utf-8")
except OSError:
    prior = None
if count == 0:
    target.write_text("unmerged-edit\\n", encoding="utf-8")
    _emit({"type": "session", "version": 4, "id": "rk-live",
           "cwd": str(workspace.resolve())})
    _emit({"type": "tool_call", "name": "write"})
    verdict = "wrote:blocked"
else:
    if prior == "unmerged-edit\\n":
        verdict = "saw:unmerged-edit"
    elif prior is None:
        verdict = "missing:rewrote"
    else:
        verdict = "saw-other:%r" % (prior,)
    # Like a real worker (and the spy scenario): (re)write the slice
    # output -- preserving restored bytes, redoing them when the
    # restore lost them -- so the resumed phase always has worker
    # output to verify and merge.  The verdict above was read BEFORE
    # this write, so it still distinguishes restore from reseed.
    try:
        target.write_text(prior if isinstance(prior, str)
                          else "redone-after-loss\\n", encoding="utf-8")
    except OSError:
        pass
with open(str(root / "rk-finals.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(verdict + "\\n")
# Pidfile LAST: its presence means the verdict above is logged, so the
# test can kill immediately without losing the report.
(root / "rk-pid").write_text(str(os.getpid()), encoding="utf-8")
gate = root / "rk-gate"
if count < 2:
    # Interrupt phase (initial + the one bounded retry): block blind
    # for ~10 minutes, IGNORING the gate -- the test kills us, and the
    # gate (created for the resume phase) must never release us early
    # and let the interrupt dispatch complete and clean up.
    for _i in range(6000):
        time.sleep(0.1)
else:
    # Resume phase: the gate pre-exists, so finish promptly.
    for _i in range(600):
        if gate.exists():
            break
        time.sleep(0.1)
_emit({"type": "final", "text": verdict})
sys.exit(0)
'''


def _bind_call(fn, want):
    if not callable(fn):
        raise AssertionError("not callable: %r" % (fn,))
    import inspect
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
    try:
        from deepseek_mcp import server as S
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
        "harness.resume_harness")


class RealKillResumeCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a5-realkill-")).resolve()
        self.ws = self.root / "ws"
        (self.root / "runs").mkdir()
        self.ws.mkdir()
        (self.ws / "seed.txt").write_text("seed\n", encoding="utf-8")
        self.fake = write_fake_script(self.root / "rk-fake-cli.py",
                                      _FAKE_BODY)
        env = base_env(self.root, fake_dsh=self.fake,
                       sessions=self.root / "sessions")
        env.update({
            "RK_ROOT": str(self.root),
            "DSH_LIVE_SCALING": "0",
            "DSH_AUTO_SKILLS": "off",
            "DSH_REVIEW_PREFLIGHT": "0",
        })
        self.env = env
        cfg = load_config(config_path=self.root / "config.json", env=env)
        cfg._values.update({
            "state_dir": str(self.root / "state"),
            "runs_dir": str(self.root / "runs"),
            "log_dir": str(self.root / "runs"),
            "skills_dir": str(self.root / "skills"),
        })
        self.cfg = cfg
        self._threads = []
        self._run_id = "r4a5-realkill-live"

    def tearDown(self):
        try:
            (self.root / "rk-gate").write_text("x", encoding="utf-8")
        except OSError:
            pass
        try:
            pid_text = (self.root / "rk-pid").read_text(
                encoding="utf-8").strip()
        except OSError:
            pid_text = ""
        if pid_text:
            try:
                platforms.terminate_tree(int(pid_text), timeout=2.0)
            except Exception:
                pass
        for t in self._threads:
            t.join(30)
        shutil.rmtree(str(self.root), ignore_errors=True)

    # -- helpers -----------------------------------------------------

    def _run_record(self, run_id):
        path = self.root / "runs" / (run_id + ".json")
        if not path.exists():
            for fn in os.listdir(str(self.root / "runs")):
                if run_id in fn and fn.endswith(".json"):
                    path = self.root / "runs" / fn
                    break
        with open(str(path), encoding="utf-8") as fh:
            return json.load(fh), str(path)

    def _latest_record(self):
        runs = self.root / "runs"
        cands = [runs / fn for fn in os.listdir(str(runs))
                 if fn.endswith(".json")]
        self.assertTrue(cands, "no run records found")
        newest = max(cands, key=lambda p: p.stat().st_mtime)
        with open(str(newest), encoding="utf-8") as fh:
            return json.load(fh), str(newest)

    def _kill_fake(self, pid, strict=True):
        """Really kill the fake-CLI subprocess (portable)."""
        if strict:
            self.assertTrue(platforms.pid_alive(pid),
                            "fake CLI pid %r was never alive" % (pid,))
        elif not platforms.pid_alive(pid):
            return False
        if os.name == "nt":
            platforms.terminate_tree(pid, timeout=5.0)
        else:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(pid, sig)
                except Exception:
                    pass
                end = time.time() + 5.0
                while time.time() < end:
                    if not platforms.pid_alive(pid):
                        break
                    time.sleep(0.05)
                if not platforms.pid_alive(pid):
                    break
            if platforms.pid_alive(pid):
                platforms.terminate_tree(pid, timeout=5.0)

    # -- the F1 regression test --------------------------------------

    def test_killed_fake_cli_run_resumes_with_checkout_intact(self):
        from unittest import mock
        task = "Build it."
        slices = [{"name": "s1", "goal": "write it",
                   "write_set": ["wrote.txt"]},
                  {"name": "s2", "goal": "write s2",
                   "write_set": ["s2.txt"]}]
        workers = [{"provider": "dsh", "agents": 1, "vendor": "dsh"},
                   {"provider": "dsh", "agents": 1, "vendor": "dsh"}]
        run = {"id": self._run_id, "kind": "harness",
               "created": "2026-11-21T00:00:00+00:00",
               "title": "r4a5 realkill", "status": "running",
               "prompt": "Build it.", "files": []}
        outcome = {}
        with mock.patch.dict(os.environ, self.env, clear=False):
            t = threading.Thread(
                target=lambda: outcome.setdefault(
                    "dispatch", _bind_call(
                        H._dispatch_mixed_workers,
                        {"cfg": self.cfg, "config": self.cfg,
                         "workspace": str(self.ws), "ws": str(self.ws),
                         "workdir": str(self.ws), "task": task,
                         "run": run, "run_record": run, "record": run,
                         "run_id": run["id"], "job_id": run["id"],
                         "workers": workers, "worker_list": workers,
                         "slices": slices})),
                daemon=True)
            t.start()
            self._threads.append(t)
            # Wait for the REAL s1 subprocess: pidfile + edit bytes in
            # its persisted private checkout.
            pid = None
            checkout_root = None
            deadline = time.time() + 60
            record = None
            while time.time() < deadline:
                try:
                    pid_text = (self.root / "rk-pid").read_text(
                        encoding="utf-8").strip()
                    pid = int(pid_text) if pid_text else None
                except (OSError, ValueError):
                    pid = None
                try:
                    record, _ = self._run_record(run["id"])
                except Exception:
                    record = None
                if pid and record:
                    entry = ((record.get("worker_checkouts") or {})
                             .get("w0") or {})
                    root = os.path.expanduser(str(entry.get("root") or ""))
                    wrote = os.path.join(root, "wrote.txt")
                    if root and os.path.isfile(wrote):
                        checkout_root = root
                        break
                time.sleep(0.2)
            self.assertTrue(
                pid and checkout_root,
                "the real s1 fake CLI never reached its blocked state "
                "(pid=%r record=%s)" % (
                    pid,
                    "missing" if record is None
                    else sorted((record.get("worker_checkouts") or {}))))
            self.assertNotEqual(pid, os.getpid())
            self.assertTrue(
                platforms.pid_alive(pid),
                "fake CLI pid %r died before the kill" % (pid,))
            self.assertNotEqual(
                os.path.realpath(checkout_root),
                os.path.realpath(str(self.ws)),
                "s1 wrote into the shared workspace, not a private "
                "checkout: %r" % (checkout_root,))
            self.assertTrue(
                os.path.basename(checkout_root).startswith(
                    "crewforeman-worker-"),
                "unexpected worker checkout dir: %r" % (checkout_root,))
            with open(os.path.join(checkout_root, "wrote.txt"),
                      encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "unmerged-edit\n")
            argv_lines = []
            try:
                argv_lines = (self.root / "rk-argv.jsonl").read_text(
                    encoding="utf-8").splitlines()
            except OSError:
                pass
            self.assertTrue(
                any(os.path.realpath(str(json.loads(line)[0]))
                    == os.path.realpath(str(self.fake))
                    for line in argv_lines if line.strip()),
                "no real subprocess launch of the fake CLI observed: %r"
                % (argv_lines,))
            # THE INTERRUPT: actually kill the fake CLI mid-run.  The
            # dispatch retries once in the same checkout; the retry
            # stays blocked (it ignores the gate) so the interrupt
            # dispatch can never reach its join/cleanup -- a completed
            # dispatch always removes its private checkouts, which is
            # exactly what a real crash-recovery resume must survive.
            self._kill_fake(pid)
            killed = {pid}
            retry_pid = None
            deadline = time.time() + 30
            while time.time() < deadline:
                try:
                    cur_text = (self.root / "rk-pid").read_text(
                        encoding="utf-8").strip()
                    cur = int(cur_text) if cur_text else None
                except (OSError, ValueError):
                    cur = None
                if cur and cur not in killed and platforms.pid_alive(cur):
                    retry_pid = cur
                    break
                if not t.is_alive():
                    break
                time.sleep(0.1)
            self.assertTrue(
                retry_pid,
                "the bounded retry never started in the same checkout "
                "(dispatch alive: %s)" % (t.is_alive(),))
            self.assertTrue(
                t.is_alive(),
                "the interrupt dispatch completed (and cleaned up) "
                "before the resume could run")
            with open(os.path.join(checkout_root, "wrote.txt"),
                      encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "unmerged-edit\n")
            # Only resume-phase verdicts may remain: the blocked retry
            # already reported "saw" (same checkout), so clear the log
            # to keep the restore pin meaningful.
            try:
                pre = (self.root / "rk-finals.jsonl").read_text(
                    encoding="utf-8").splitlines()
            except OSError:
                pre = []
            self.assertIn(
                "saw:unmerged-edit", [line.strip() for line in pre],
                "the retry must have seen the edit in the same "
                "checkout: %r" % (pre,))
            try:
                (self.root / "rk-finals.jsonl").write_text(
                    "", encoding="utf-8")
            except OSError:
                pass
            # Checkpoint surgery mirrors the proven spy scenario: the
            # run record + durable manifest describe the interrupted
            # run the public resume must continue.
            record["status"] = "interrupted"
            record["unfinished_slices"] = ["s1"]
            enriched = [dict(workers[0], slices=[dict(slices[0])]),
                        dict(workers[1], slices=[dict(slices[1])])]
            record.setdefault("workers", enriched)
            if not any(isinstance(w, dict) and w.get("slices")
                       for w in record.get("workers") or []):
                record["workers"] = enriched
            record.setdefault("planned_slices", [dict(s) for s in slices])
            record["workspace"] = str(self.ws)
            record["subagents"] = 0
            record["quality_used"] = False
            record["independent_review"] = False
            record["transport"] = "headless"
            H.save_run(record, self.cfg, ledger=False)
            from deepseek_mcp import checkpoints as _cp_mod
            _spec = {"prompt": task, "workspace": str(self.ws),
                     "subagents": 0, "quality": False,
                     "independent_review": False, "quality_rounds": 0,
                     "transport": "headless", "add_dirs": []}
            _cp = _cp_mod.Checkpoint(
                Path(self.cfg.state_dir) / "checkpoints", run["id"])
            _cp.create(["builder"], metadata={"spec": _spec,
                                              "task_type": "code",
                                              "subagents": 0,
                                              "workspace": str(self.ws)})
            _cp.begin("builder")
            # Let the resumed invocation finish promptly, then resume
            # through the PUBLIC tool.
            (self.root / "rk-gate").write_text("x", encoding="utf-8")
            fn, kind = _public_resume_fn()
            if kind == "tool_resume":
                payload = {"run_id": run["id"]}
            else:
                payload = {"run_id": run["id"],
                           "resume_run_id": run["id"]}
            out = _bind_call(
                fn, {"args": payload, "payload": payload,
                     "params": payload, "request": payload,
                     "cfg": self.cfg, "config": self.cfg})
            self.assertFalse(
                isinstance(out, dict) and str(
                    out.get("status") or "").lower() in (
                        "error", "refused", "not_found", "not-found"),
                "public resume refused the killed run: %r" % (out,))
        # The resumed worker must have SEEN the unmerged edit (not a
        # reseeded empty checkout) and left it byte-identical.
        finals = []
        try:
            finals = (self.root / "rk-finals.jsonl").read_text(
                encoding="utf-8").splitlines()
        except OSError:
            pass
        self.assertIn(
            "saw:unmerged-edit", [line.strip() for line in finals],
            "the resumed fake CLI did not see the interrupted worker's "
            "edit (old code reseeds fresh and reports missing): %r "
            "resume=%r" % (finals, out))
        record2, _ = self._latest_record()
        self.assertFalse(
            record2.get("checkout_data_loss"),
            "a clean checkout restore must not report data loss: %r"
            % (record2.get("checkout_data_loss"),))
        entry2 = ((record2.get("worker_checkouts") or {}).get("w0") or {})
        self.assertEqual(
            os.path.realpath(os.path.expanduser(
                str(entry2.get("root") or ""))),
            os.path.realpath(checkout_root),
            "resume must restore the SAME private checkout, not reseed: "
            "%r" % (entry2,))
        # Release the interrupt dispatch: kill the still-blocked retry
        # (second real kill) and let the thread finish.  Its terminal
        # cleanup runs after every assertion above is recorded.
        self._kill_fake(retry_pid, strict=False)
        t.join(60)
        self.assertFalse(
            t.is_alive(),
            "interrupt dispatch thread did not finish after the retry "
            "was killed")
        for dead in (pid, retry_pid):
            self.assertFalse(
                platforms.pid_alive(dead),
                "fake CLI pid %r survived" % (dead,))


if __name__ == "__main__":
    unittest.main()
