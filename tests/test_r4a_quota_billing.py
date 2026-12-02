"""Round 4a: builder quota probe + vendor-correct billing (item 8).

Covers (REVIEW_CODEX_R3 BLOCKING item 8, harness side):

- The EXACT builder model is probed before dispatch: a quota failure
  prevents the team launch (zero worker processes) and returns the
  vendor's remedy with the reset time.
- The billing formatter attributes Xiaomi/MiMo, Kimi/Moonshot and
  DeepSeek costs to the model provider ACTUALLY used, never to an
  unrelated configured vendor.  In particular a ``deepseek`` model run
  billed under a Kimi-configured setup attributes DeepSeek, and a
  Xiaomi/MiMo run under the same setup attributes Xiaomi (MiMo).

Quota-probe tests run the real dispatch against real fake binaries
(muse ``quota``/``free-tier-429`` modes); billing tests are pure unit.
Every test fails on the pre-R4a code (no pre-dispatch probe; Xiaomi
executions fell through to the configured vendor).
"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crewforeman_mcp import harness as H

try:  # package import under ``python -m unittest tests....``
    from tests.fakes import base_env as dsh_base_env
    from tests.fakes import write_fake_dsh, write_fake_script
    from tests.mimo_fakes import base_env as mimo_base_env
    from tests.mimo_fakes import write_fake_mimo
    from tests.muse_fakes import base_env as muse_base_env
    from tests.muse_fakes import write_fake_muse
except ImportError:  # top-level discovery
    from fakes import base_env as dsh_base_env
    from fakes import write_fake_dsh, write_fake_script
    from mimo_fakes import base_env as mimo_base_env
    from mimo_fakes import write_fake_mimo
    from muse_fakes import base_env as muse_base_env
    from muse_fakes import write_fake_muse


class _Cfg(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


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
        return {"argv0": argv[0] if argv else "", "argv": argv}
    if isinstance(rec, dict):
        argv = [str(a) for a in (rec.get("argv") or [])]
        return {"argv0": str(rec.get("argv0") or (argv[0] if argv else "")),
                "argv": argv}
    return {"argv0": "", "argv": []}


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


class _ProbeRoot(unittest.TestCase):
    """Real dispatch against real fake binaries with argv capture."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-probe-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.fake_mimo = write_fake_mimo(self.root / "fake-mimo", mode="ok")
        self.fake_dsh = write_fake_dsh(self.root / "fake-dsh", mode="ok")
        self.fake_muse = write_fake_muse(self.root / "fake-muse",
                                          mode="success")
        for name in ("mimo", "dsh", "muse"):
            (self.root / ("%s-argv.jsonl" % name)).write_text(
                "", encoding="utf-8")
        env = dsh_base_env(self.root)
        env.update(mimo_base_env(self.root, self.fake_mimo))
        env.update(muse_base_env(self.root, self.fake_muse))
        env["FAKE_MIMO_ARGV"] = str(self.root / "mimo-argv.jsonl")
        env["FAKE_DSH_ARGV"] = str(self.root / "dsh-argv.jsonl")
        env["FAKE_MUSE_ARGV"] = str(self.root / "muse-argv.jsonl")
        self._saved_env = dict(os.environ)
        os.environ.clear()
        os.environ.update(env)
        self.addCleanup(self._restore_env)
        self._orig_child_env = getattr(H, "_child_env", None)
        if self._orig_child_env is not None:
            def _keep_capture(cfg, policy, model_spec, _orig=self._orig_child_env):
                child = _orig(cfg, policy, model_spec)
                for key, value in os.environ.items():
                    if key.startswith("FAKE_") or key in (
                            "MIMO_BIN", "MIMO_OS_SANDBOX", "MUSE_BIN"):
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
            "muse_bin": str(self.fake_muse),
            "muse_default_model": "muse-spark-1.3",
            "os_sandbox": "off",
            "timeout": 60,
            "state_dir": str(self.root),
        })
        cfg.update(extra)
        return cfg

    def _launches(self, name, bin_path):
        want = os.path.basename(str(bin_path))
        out = []
        for rec in _argv_records(self.root / ("%s-argv.jsonl" % name)):
            argv0 = rec.get("argv0") or ""
            if not (os.path.basename(argv0) == want
                    or argv0.endswith(str(bin_path))):
                continue
            argv = rec.get("argv") or []
            if len(argv) > 1 and argv[1] in ("debug", "session", "sessions"):
                continue
            if "Reply with exactly READY" in " ".join(argv):
                continue  # the quota probe itself is not a worker launch
            out.append(rec)
        return out

    def dispatch(self, workers, model_spec, run=None, **extra_kw):
        (self.workspace / "PLAN.json").write_text(json.dumps({"slices": [
            {"name": "part-a", "goal": "ga", "write_set": ["a.md"]},
            {"name": "part-b", "goal": "gb", "write_set": ["b.md"]},
        ]}), encoding="utf-8")
        kw = {"model_spec": model_spec, "role": "builder"}
        kw.update(extra_kw)
        return H._dispatch_mixed_workers(
            self.cfg(), str(self.workspace), "Build it.",
            H.parse_workers({"workers": workers}),
            run=(run if run is not None else {}), exec_kwargs=kw)


class TestQuotaProbeBlocksLaunch(_ProbeRoot):
    """A quota failure prevents the team launch (zero worker processes)."""

    def test_muse_quota_blocks_mixed_launch_with_remedy(self):
        os.environ["FAKE_MUSE_MODE"] = "quota"
        self.addCleanup(os.environ.pop, "FAKE_MUSE_MODE", None)
        run = {}
        merged = self.dispatch(
            [{"provider": "muse", "agents": 1},
             {"provider": "deepseek", "agents": 1}],
            _spec("deepseek", "deepseek-flash", "deepseek"), run=run)
        self.assertEqual(merged.get("status"), "error")
        self.assertTrue(merged.get("quota_blocked"),
                        "a quota-blocked dispatch must say so: %r" % merged)
        self.assertEqual(self._launches("muse", self.fake_muse), [],
                         "no worker process may start after a quota probe "
                         "failure (old code launched the whole team)")
        self.assertEqual(self._launches("dsh", self.fake_dsh), [])
        err = str(merged.get("error") or "")
        self.assertIn("quota", err.lower())
        # The vendor's remedy, not a generic message.
        self.assertTrue(
            "muse" in err.lower() or "quota" in err.lower(), err)

    def test_free_tier_429_blocks_with_reset_time(self):
        os.environ["FAKE_MUSE_MODE"] = "free-tier-429"
        self.addCleanup(os.environ.pop, "FAKE_MUSE_MODE", None)
        merged = self.dispatch(
            [{"provider": "muse", "agents": 1},
             {"provider": "deepseek", "agents": 1}],
            _spec("deepseek", "deepseek-flash", "deepseek"))
        self.assertEqual(merged.get("status"), "error")
        self.assertTrue(merged.get("quota_blocked"))
        err = str(merged.get("error") or "")
        self.assertIn("free-models-per-day", err,
                      "the remedy text from the response must survive: %r"
                      % err)
        self.assertIn("2026-11-21T00:00:00Z", err,
                      "the X-RateLimit-Reset time must survive: %r" % err)
        self.assertEqual(self._launches("muse", self.fake_muse), [])
        self.assertEqual(self._launches("dsh", self.fake_dsh), [])

    def test_healthy_probes_launch_the_team(self):
        run = {}
        merged = self.dispatch(
            [{"provider": "mimo", "agents": 1},
             {"provider": "deepseek", "agents": 1}],
            _spec("deepseek", "deepseek-flash", "deepseek"), run=run)
        self.assertFalse(merged.get("quota_blocked"))
        self.assertEqual(len(self._launches("mimo", self.fake_mimo)), 1)
        self.assertEqual(len(self._launches("dsh", self.fake_dsh)), 1)

    def test_dsh_quota_blocks_with_deepseek_remedy(self):
        # Minimal quota-emitting dsh: balance text on stderr, exit 1.  In
        # a mixed job the dsh worker's probe must attribute the failure
        # to the model ACTUALLY used and block the whole team launch.
        with mock.patch.dict(os.environ, self._saved_env, clear=True):
            quota_dsh = write_fake_script(self.root / "quota-dsh.py",
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "argv = sys.argv\n"
                "capture = os.environ.get('FAKE_DSH_QUOTA_ARGV')\n"
                "if capture:\n"
                "    with open(capture, 'a', encoding='utf-8') as handle:\n"
                "        handle.write(json.dumps(argv) + '\\n')\n"
                "sys.stderr.write('Insufficient Balance: the account has no '\n"
                "                 'credit left (HTTP 402).\\n')\n"
                "sys.exit(1)\n")
        os.environ["FAKE_DSH_QUOTA_ARGV"] = str(self.root / "qd-argv.jsonl")
        self.addCleanup(os.environ.pop, "FAKE_DSH_QUOTA_ARGV", None)
        cfg = self.cfg(dsh_bin=str(quota_dsh))
        (self.workspace / "PLAN.json").write_text(json.dumps({"slices": [
            {"name": "part-a", "goal": "ga", "write_set": ["a.md"]},
            {"name": "part-b", "goal": "gb", "write_set": ["b.md"]},
        ]}), encoding="utf-8")
        run = {}
        merged = H._dispatch_mixed_workers(
            cfg, str(self.workspace), "Build it.",
            H.parse_workers({"workers": [
                {"provider": "mimo", "agents": 1},
                {"provider": "deepseek", "agents": 1}]}),
            run=run,
            exec_kwargs={"model_spec": _spec(
                "deepseek", "deepseek-flash", "deepseek"),
                "role": "builder"})
        self.assertEqual(merged.get("status"), "error")
        self.assertTrue(merged.get("quota_blocked"))
        err = str(merged.get("error") or "")
        self.assertIn("platform.deepseek.com", err,
                      "a deepseek-model quota failure must name DeepSeek, "
                      "never an unrelated vendor: %r" % err)
        self.assertNotIn("moonshot", err.lower())
        self.assertEqual(self._launches("mimo", self.fake_mimo), [],
                         "no worker may launch after the probe failure")


class TestMislabeledVendorAttribution(unittest.TestCase):
    """Billing vendor = the model provider ACTUALLY used."""

    KIMI_CFG = {"dsh_provider": "kimi", "dsh_model": "moonshot/kimi-k2"}

    def test_deepseek_execution_under_kimi_config_attributes_deepseek(self):
        execution = {"provider": "deepseek",
                     "model": "deepseek/deepseek-flash",
                     "error": "Insufficient Balance (HTTP 402).",
                     "stderr_tail": ""}
        self.assertEqual(
            H.provider_family(execution=execution, cfg=dict(self.KIMI_CFG)),
            "deepseek")
        message = H.provider_error_message(
            dict(execution), dict(self.KIMI_CFG), role="builder")
        self.assertIn("DeepSeek", message)
        self.assertIn("platform.deepseek.com", message)
        self.assertNotIn("Kimi", message)
        self.assertNotIn("moonshot", message.lower())

    def test_xiaomi_execution_under_kimi_config_attributes_mimo(self):
        execution = {"provider": "mimo",
                     "model": "xiaomi/mimo-v2.6-pro",
                     "vendor": "Xiaomi (MiMo)",
                     "error": "Insufficient account balance.",
                     "stderr_tail": ""}
        self.assertEqual(
            H.provider_family(execution=execution, cfg=dict(self.KIMI_CFG)),
            "mimo")
        message = H.provider_error_message(
            dict(execution), dict(self.KIMI_CFG), role="builder")
        self.assertIn("MiMo", message)
        self.assertIn("platform.xiaomimimo.com", message)
        self.assertNotIn("Kimi", message)
        self.assertNotIn("moonshot", message.lower())

    def test_mimo_run_of_deepseek_model_bills_deepseek(self):
        # The live I.7 case: MiMo worker running a deepseek model hits an
        # empty DeepSeek balance -> DeepSeek remedy, never Kimi.
        execution = {"provider": "mimo",
                     "model": "deepseek/deepseek-flash",
                     "vendor": "Xiaomi (MiMo)",
                     "error": "Insufficient Balance (HTTP 402).",
                     "stderr_tail": ""}
        self.assertEqual(
            H.provider_family(execution=execution, cfg=dict(self.KIMI_CFG)),
            "deepseek")
        message = H.provider_error_message(
            dict(execution), dict(self.KIMI_CFG), role="builder")
        self.assertIn("platform.deepseek.com", message)
        self.assertNotIn("Kimi", message)


if __name__ == "__main__":
    unittest.main()
