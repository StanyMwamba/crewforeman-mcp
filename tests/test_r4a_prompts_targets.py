"""Round 4a: independent per-worker targets and prompts (item 3).

Covers (REVIEW_CODEX_R3 BLOCKING item 3, harness side):

- Every mixed worker resolves its OWN target (never the shared builder
  target): the MiMo worker gets the MiMo target/model, the dsh entry gets
  the real dsh default target/model even when the job-level target names
  another worker.
- Every worker's prompt is built INDEPENDENTLY: its own agent count and
  its own vendor instructions (MiMo-native actor/task wording for MiMo,
  Harness wording otherwise).
- The dsh entry always resolves the dsh binary (a caller/worker ``dsh_bin``
  naming another worker binary is dropped).
- The standalone builder prompt carries the effective target's vendor so
  a MiMo builder gets native instructions instead of Harness-only wording.

Both directions are tested with a non-dsh global target, inspecting the
launched argv[0] and the prompts.  Every test fails on the pre-R4a code
(single shared Harness prompt, inherited global model target, dsh entry
launching the other worker's binary).
"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from crewforeman_mcp import harness as H
from crewforeman_mcp import quality as Q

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


class _Cfg(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


def _real_bin(root, name="real-dsh"):
    """Create a real executable file (validates ``_is_executable_file``)."""
    path = Path(root) / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    try:
        path.chmod(path.stat().st_mode | 0o111)
    except OSError:
        pass
    return str(path)


def _spec(provider, model, vendor=""):
    try:
        from crewforeman_mcp.model_policy import ModelTarget
        return ModelTarget(provider=provider, model=model,
                           vendor=vendor or provider,
                           base_url="", api="", api_key_env="")
    except Exception:
        return {"provider": provider, "model": model,
                "vendor": vendor or provider}


def _norm_record(rec):
    if isinstance(rec, list):
        argv = [str(a) for a in rec]
        return {"argv0": argv[0] if argv else "", "argv": argv,
                "task": " ".join(argv)}
    if isinstance(rec, dict):
        argv = [str(a) for a in (rec.get("argv") or [])]
        argv0 = str(rec.get("argv0") or (argv[0] if argv else ""))
        task = rec.get("task")
        return {"argv0": argv0, "argv": argv,
                "task": str(task) if task is not None else " ".join(argv)}
    return {"argv0": "", "argv": [], "task": ""}


def _argv_records(path):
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


class _MixedPromptRoot(unittest.TestCase):
    TASK = "Build the two parts."

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-prompts-"))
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
            {"provider": "mimo", "agents": 2},
            {"provider": "deepseek", "agents": 5},
        ]})

    def write_plan(self, slices):
        (self.workspace / "PLAN.json").write_text(
            json.dumps({"slices": list(slices)}), encoding="utf-8")

    def _launches(self, path, bin_path):
        want = os.path.basename(str(bin_path))
        out = []
        for rec in _argv_records(path):
            argv0 = rec.get("argv0") or ""
            if not (os.path.basename(argv0) == want
                    or argv0.endswith(str(bin_path))):
                continue
            argv = rec.get("argv") or []
            if len(argv) > 1 and argv[1] in ("debug", "session"):
                continue
            if "Reply with exactly READY" in " ".join(argv):
                continue  # builder quota probe, not a worker run
            out.append(rec)
        return out

    def dispatch(self, cfg, model_spec, prompt_builder=None):
        self.write_plan([
            {"name": "part-a", "goal": "ga", "write_set": ["a.md"]},
            {"name": "part-b", "goal": "gb", "write_set": ["b.md"]},
        ])
        return H._dispatch_mixed_workers(
            cfg, str(self.workspace), self.TASK, self.workers(), run={},
            exec_kwargs={"model_spec": model_spec, "role": "builder"},
            prompt_builder=prompt_builder)


class TestIndependentTargets(unittest.TestCase):
    """Each worker resolves its own target, never the global one."""

    def test_mimo_worker_ignores_global_dsh_target(self):
        root = Path(tempfile.mkdtemp(prefix="r4a-target-"))
        self.addCleanup(shutil.rmtree, root, True)
        cfg = _Cfg({"dsh_provider": "deepseek", "dsh_model": "deepseek-x",
                    "mimo_default_model": "mimo-default"})
        target, transport, dsh_bin, force_dsh = H._mixed_worker_target(
            cfg, {"provider": "mimo", "vendor": "mimo", "agents": 8},
            {"model_spec": _spec("deepseek", "deepseek-flash", "deepseek")})
        get = (lambda t, n: t.get(n) if isinstance(t, dict)
               else getattr(t, n, ""))
        self.assertEqual(transport, "mimo")
        self.assertIn("mimo", (get(target, "provider") or "").lower())
        self.assertIn("mimo-default", get(target, "model") or "")
        self.assertNotIn("deepseek-flash", get(target, "model") or "")
        self.assertIsNone(dsh_bin)
        self.assertFalse(force_dsh)

    def test_dsh_worker_ignores_global_mimo_target(self):
        root = Path(tempfile.mkdtemp(prefix="r4a-target-"))
        self.addCleanup(shutil.rmtree, root, True)
        real_dsh = _real_bin(root)
        cfg = _Cfg({"dsh_provider": "deepseek", "dsh_model": "deepseek-flash",
                    "dsh_bin": real_dsh,
                    "mimo_default_model": "mimo-default"})
        target, transport, dsh_bin, force_dsh = H._mixed_worker_target(
            cfg, {"provider": "deepseek", "vendor": "dsh", "agents": 4},
            {"model_spec": _spec("mimo", "mimo-default", "mimo")})
        # The foreign worker target is dropped AND replaced with the real
        # dsh default target (R4a-2 R3#3 fix): a None target fell back to
        # resolve_target(cfg) = the global builder target, misrouting the
        # dsh entry into the other worker's binary even with a dsh binary
        # supplied.  The real dsh binary still resolves.
        get = (lambda n: target.get(n) if isinstance(target, dict)
               else getattr(target, n, ""))
        self.assertIsNotNone(target)
        self.assertEqual(get("provider"), "deepseek")
        self.assertEqual(get("model"), "deepseek-flash")
        self.assertEqual(dsh_bin, real_dsh)
        self.assertTrue(force_dsh)

    def test_muse_global_target_dsh_worker_uses_dsh(self):
        root = Path(tempfile.mkdtemp(prefix="r4a-target-"))
        self.addCleanup(shutil.rmtree, root, True)
        real_dsh = _real_bin(root)
        cfg = _Cfg({"dsh_provider": "deepseek", "dsh_model": "deepseek-flash",
                    "dsh_bin": real_dsh,
                    "muse_default_model": "muse-ember-1.0"})
        target, _transport, dsh_bin, force_dsh = H._mixed_worker_target(
            cfg, {"provider": "deepseek", "vendor": "dsh", "agents": 4},
            {"model_spec": _spec("muse", "muse-ember-1.0", "meta")})
        # With Muse as the global builder, the dsh entry must resolve the
        # real dsh default (never inherit the Muse target): _execute_once
        # checks the target before dsh_bin, so only an explicit dsh target
        # keeps this entry on the dsh binary.
        get = (lambda n: target.get(n) if isinstance(target, dict)
               else getattr(target, n, ""))
        self.assertIsNotNone(target)
        self.assertEqual(get("provider"), "deepseek")
        self.assertEqual(get("model"), "deepseek-flash")
        self.assertEqual(dsh_bin, real_dsh)
        self.assertTrue(force_dsh)

    def test_codex_global_target_dsh_worker_uses_dsh(self):
        root = Path(tempfile.mkdtemp(prefix="r4a-target-"))
        self.addCleanup(shutil.rmtree, root, True)
        real_dsh = _real_bin(root)
        cfg = _Cfg({"dsh_provider": "deepseek", "dsh_model": "deepseek-flash",
                    "dsh_bin": real_dsh})
        target, _transport, dsh_bin, force_dsh = H._mixed_worker_target(
            cfg, {"provider": "deepseek", "vendor": "dsh", "agents": 4},
            {"model_spec": _spec("codex", "gpt-5", "codex")})
        get = (lambda n: target.get(n) if isinstance(target, dict)
               else getattr(target, n, ""))
        self.assertIsNotNone(target)
        self.assertEqual(get("provider"), "deepseek")
        self.assertEqual(get("model"), "deepseek-flash")
        self.assertEqual(dsh_bin, real_dsh)
        self.assertTrue(force_dsh)

    def test_dsh_worker_keeps_job_level_dsh_target(self):
        root = Path(tempfile.mkdtemp(prefix="r4a-target-"))
        self.addCleanup(shutil.rmtree, root, True)
        real_dsh = _real_bin(root)
        cfg = _Cfg({"dsh_provider": "deepseek",
                    "dsh_model": "deepseek-flash",
                    "dsh_bin": real_dsh})
        carried = _spec("deepseek", "deepseek-flash", "deepseek")
        target, _transport, dsh_bin, force_dsh = H._mixed_worker_target(
            cfg, {"provider": "deepseek", "vendor": "dsh", "agents": 4},
            {"model_spec": carried})
        self.assertIs(target, carried)
        self.assertEqual(dsh_bin, real_dsh)
        self.assertTrue(force_dsh)

    def test_dsh_entry_refuses_broken_worker_binary(self):
        # A configured dsh_bin that is not an executable file refuses the
        # dispatch instead of silently returning a None bin (which the
        # config fallback would re-route into another worker's adapter).
        # Old code dropped the name and returned None: this fails there.
        cfg = _Cfg({"dsh_provider": "deepseek", "dsh_model": "deepseek-flash",
                    "dsh_bin": "/opt/wrappers/mimo"})
        with self.assertRaises(H.MixedJobUnsplittable):
            H._mixed_worker_target(
                cfg, {"provider": "deepseek", "vendor": "dsh", "agents": 1},
                {"dsh_bin": "/opt/wrappers/mimo"})

    def test_dsh_entry_keeps_executable_worker_named_wrapper(self):
        # A supported wrapper may carry a worker-like name: validation is
        # executability, not the basename.  Old code dropped any
        # worker-named bin and returned None (then misrouted via the
        # config fallback): this fails there.
        root = Path(tempfile.mkdtemp(prefix="r4a-target-"))
        self.addCleanup(shutil.rmtree, root, True)
        wrapper = _real_bin(root, name="muse")
        self.assertTrue(H._is_muse_bin(wrapper))
        cfg = _Cfg({"dsh_provider": "deepseek", "dsh_model": "deepseek-flash",
                    "dsh_bin": wrapper})
        target, _transport, dsh_bin, force_dsh = H._mixed_worker_target(
            cfg, {"provider": "deepseek", "vendor": "dsh", "agents": 1},
            {"dsh_bin": wrapper})
        self.assertIsNotNone(target)
        self.assertEqual(dsh_bin, wrapper)
        self.assertTrue(force_dsh)


class TestPromptVendor(unittest.TestCase):
    """Standalone prompt vendor follows the effective builder target."""

    def _target(self, provider, model, vendor=""):
        return _spec(provider, model, vendor or provider)

    def test_mimo_target_selects_mimo_instructions(self):
        cfg = _Cfg({})
        self.assertEqual(
            H._prompt_vendor_for_target(
                cfg, self._target("mimo", "x", "Xiaomi (MiMo)")), "mimo")

    def test_dsh_target_selects_dsh_instructions(self):
        cfg = _Cfg({})
        self.assertEqual(
            H._prompt_vendor_for_target(
                cfg, self._target("deepseek", "deepseek-flash",
                                  "deepseek")), "dsh")
        self.assertEqual(H._prompt_vendor_for_target(cfg, None), "dsh")

    def test_mimo_prompt_is_native_not_harness(self):
        mimo_task = Q.build_harness_task(
            "Do the thing.", 4, "chosen", vendor="mimo")
        dsh_task = Q.build_harness_task(
            "Do the thing.", 4, "chosen", vendor="dsh")
        self.assertIn("actor", mimo_task.lower())
        self.assertNotIn("workflow", mimo_task.lower().replace(
            "workflow.maxconcurrentagents", ""))
        self.assertIn("workflow", dsh_task.lower())


class TestBothDirectionsLaunches(_MixedPromptRoot):
    """Non-dsh global target in both directions: argv[0] + prompts."""

    def test_dsh_global_target_mimo_worker_uses_mimo(self):
        cfg = self.cfg()
        seen = []
        orig = H._execute_once

        def spy(cfg_, workspace, task, **kw):
            if ("Reply with exactly READY" in str(task or "")
                    or kw.get("label") == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            ms = kw.get("model_spec")
            get = (lambda n: ms.get(n) if isinstance(ms, dict)
                   else getattr(ms, n, ""))
            seen.append({"label": kw.get("label"),
                         "provider": get("provider"),
                         "model": get("model"), "task": task})
            return orig(cfg_, workspace, task, **kw)

        H._execute_once = spy
        self.addCleanup(lambda: setattr(H, "_execute_once", orig))
        global_spec = _spec("deepseek", "deepseek-flash", "deepseek")
        self.dispatch(cfg, global_spec)
        mimo_runs = self._launches(self.mimo_argv, self.fake_mimo)
        dsh_runs = self._launches(self.dsh_argv, self.fake_dsh)
        self.assertEqual(len(mimo_runs), 1,
                         "mimo worker must launch the mimo binary: %r"
                         % (mimo_runs,))
        self.assertEqual(len(dsh_runs), 1,
                         "deepseek worker must launch dsh: %r" % (dsh_runs,))
        # The mimo worker kept the MiMo target, not the global dsh one.
        mimo_seen = [s for s in seen if "mimo" in str(s["label"])]
        self.assertTrue(mimo_seen, seen)
        self.assertIn("mimo-default", mimo_seen[0]["model"])
        self.assertNotIn("deepseek-flash", mimo_seen[0]["model"])
        # The dsh worker kept the dsh model even under a shared global.
        dsh_seen = [s for s in seen if "mimo" not in str(s["label"])]
        self.assertTrue(dsh_seen, seen)
        self.assertIn("deepseek-flash", dsh_seen[0]["model"])

    def test_mimo_global_target_dsh_worker_uses_dsh(self):
        cfg = self.cfg()
        seen = []
        orig = H._execute_once

        def spy(cfg_, workspace, task, **kw):
            if ("Reply with exactly READY" in str(task or "")
                    or kw.get("label") == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            ms = kw.get("model_spec")
            get = (lambda n: ms.get(n) if isinstance(ms, dict)
                   else getattr(ms, n, ""))
            seen.append({"label": kw.get("label"),
                         "provider": get("provider"),
                         "model": get("model"), "task": task})
            return orig(cfg_, workspace, task, **kw)

        H._execute_once = spy
        self.addCleanup(lambda: setattr(H, "_execute_once", orig))
        global_spec = _spec("mimo", "mimo-default", "Xiaomi (MiMo)")
        self.dispatch(cfg, global_spec)
        mimo_runs = self._launches(self.mimo_argv, self.fake_mimo)
        dsh_runs = self._launches(self.dsh_argv, self.fake_dsh)
        self.assertEqual(len(mimo_runs), 1, self.mimo_argv)
        self.assertEqual(
            len(dsh_runs), 1,
            "the dsh entry must launch the dsh binary even when the global "
            "target is MiMo (old code launched another mimo): %r"
            % (dsh_runs,))
        # The dsh entry keeps the default path (no inherited MiMo
        # target): the model resolves downstream to the dsh default.
        dsh_seen = [s for s in seen if "mimo" not in str(s["label"])]
        self.assertTrue(dsh_seen, seen)
        self.assertNotIn("mimo", dsh_seen[0]["provider"])
        self.assertNotIn("mimo-default", dsh_seen[0]["model"])
        # The launched process is the dsh binary (argv[0]) and never the
        # MiMo model: the old code launched another mimo here.
        self.assertNotIn("mimo-default", " ".join(dsh_runs[0]["argv"]))

    def test_per_worker_agent_count_and_vendor_in_prompt(self):
        cfg = self.cfg()
        prompts = {}
        orig = H._execute_once

        def spy(cfg_, workspace, task, **kw):
            if ("Reply with exactly READY" in str(task or "")
                    or kw.get("label") == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            prompts[kw.get("label")] = task
            return orig(cfg_, workspace, task, **kw)

        H._execute_once = spy
        self.addCleanup(lambda: setattr(H, "_execute_once", orig))

        def prompt_builder(worker, vendor, agents, _limit):
            base = Q.build_harness_task("Do the thing.", agents, "chosen",
                                        vendor=vendor, concurrency=8)
            return base

        self.dispatch(cfg, _spec("deepseek", "deepseek-flash", "deepseek"),
                      prompt_builder=prompt_builder)
        mimo_task = prompts.get("builder-mimo", "")
        dsh_task = prompts.get("builder-deepseek", "")
        self.assertTrue(mimo_task and dsh_task, prompts.keys())
        # Own agent count per worker (2 vs 5), not one shared count.
        self.assertIn("2 subagents", mimo_task)
        self.assertIn("5 subagents", dsh_task)
        self.assertNotIn("5 subagents", mimo_task)
        self.assertNotIn("2 subagents", dsh_task)
        # Vendor-specific instructions.
        self.assertIn("actor", mimo_task.lower())
        self.assertIn("workflow", dsh_task.lower())


if __name__ == "__main__":
    unittest.main()
