"""Codex routing tests for 3.15.1 W1-D (brief M gap 2b).

Pure standard-library unit tests: config defaults + env map, builtin codex
provider resolution (no providers[] entry, no key), builder_provider codex
validity, and harness dispatch of reviewer codex targets to the Codex adapter.

The real ``deepseek_mcp/codex_worker.py`` lands in a sibling slice (W1-C/W2-C),
so these tests patch ``harness._codex_module`` with a stub adapter implementing
the agreed worker contract (``is_codex_target``/``execute`` with a ``codex_bin``
kwarg, reviewer role meaning read-only).  The stub launches a fake ``codex``
binary (written to a temp dir, argv recorded) so the test observes the real
spawn: ``codex exec --json --sandbox read-only`` with no bypass flags.
No network, no paid calls, no real ``codex`` binary is ever launched.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

from deepseek_mcp import config as config_mod
from deepseek_mcp import harness, model_policy
from deepseek_mcp.model_policy import BuilderModelError, resolve_target

CODEX_VENDOR = "OpenAI (Codex)"
CODEX_MODEL = "gpt-5.1-codex"

FAKE_CLI = """#!%s
import json
import os
import sys

record = os.environ.get("W1D_FAKE_CODEX_ARGV")
if record:
    with open(record, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(sys.argv) + "\\n")
print(json.dumps({"type": "thread.started",
                  "thread_id": "00000000-fake-thread-w1d"}))
print(json.dumps({"type": "turn.completed",
                  "usage": {"input_tokens": 10, "cached_input_tokens": 0,
                            "output_tokens": 5}}))
print("Review score: 7/10")
"""

ADAPTER_CALLS = {}


def _is_codex_target(provider="", model="", vendor=""):
    for value in (provider, model, vendor):
        if "codex" in str(value or "").lower():
            return True
    return False


def _stub_execute(cfg, workspace, task, model=None, role="builder",
                  session_id=None, progress_cb=None, cancel_check=None,
                  timeout=None, codex_bin=None, live_usage_cb=None,
                  proc_cb=None, requested_sandbox=None):
    """Stub ``codex_worker.execute`` implementing the agreed contract.

    Mirrors the real worker: role-based ``--sandbox`` (read-only for
    reviewer roles, workspace-write for builders) and subscription cost
    (metered 0.0, source subscription).  Dispatch-only tests use this;
    argv truth is pinned against the real worker in test_r3_codex_worker.
    """
    ADAPTER_CALLS.update(codex_bin=codex_bin, model=model, role=role,
                         workspace=workspace, task=task)
    argv = [str(codex_bin), "exec", "--json"]
    if requested_sandbox == "read-only" or str(role or "").lower().startswith("review"):
        argv += ["--sandbox", "read-only"]
    else:
        argv += ["--sandbox", "workspace-write"]
    argv += ["--cd", str(workspace)]
    if model:
        argv += ["-m", str(model)]
    argv.append(str(task))
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("fake codex failed: %s" % proc.stderr[-200:])
    return {"status": "ok", "answer": proc.stdout[-500:],
            "exit_code": proc.returncode, "error": None, "tools_used": {},
            "events": 2, "output_files": [], "seconds": 0.1,
            "stderr_tail": "", "session_logs": [], "tokens_in": 10,
            "cache_read_tokens": 0, "tokens_out": 5, "total_tokens": 15,
            "estimated_cost_usd": 0.0, "cost_source": "subscription",
            "cost_known": True, "models": [model or CODEX_MODEL],
            "stalled": False, "timed_out": False, "stop_reason": "done",
            "transport": "codex"}


class ConfigDefaultsTests(unittest.TestCase):
    def test_codex_defaults_exist(self):
        defaults = config_mod.DEFAULTS
        self.assertEqual(defaults["codex_bin"], "codex")
        # Empty omits -m: the CLI uses its configured default (verified 0.171.0
        # review command passes no -m flag).
        self.assertEqual(defaults["codex_default_model"], "")
        self.assertEqual(defaults["codex_probe_model"], "")
        self.assertEqual(defaults["codex_max_concurrent_agents"], 0)
        self.assertEqual(defaults["codex_prices"], {})

    def test_codex_env_map_and_key_sets(self):
        env = config_mod.ENV_MAP
        self.assertEqual(env["CODEX_BIN"], "codex_bin")
        self.assertEqual(env["CODEX_MODEL"], "codex_default_model")
        self.assertEqual(env["CODEX_PROBE_MODEL"], "codex_probe_model")
        self.assertEqual(env["CODEX_MAX_CONCURRENT_AGENTS"],
                         "codex_max_concurrent_agents")
        self.assertEqual(env["CODEX_PRICES"], "codex_prices")
        self.assertIn("codex_prices", config_mod.DICT_KEYS)
        self.assertIn("codex_max_concurrent_agents", config_mod.INT_KEYS)


class BuiltinCodexTests(unittest.TestCase):
    def test_no_providers_entry_or_key_needed(self):
        cfg = {}
        target = resolve_target(cfg, "codex", CODEX_MODEL, source="reviewer")
        self.assertEqual(target.provider, "codex")
        self.assertEqual(target.model, CODEX_MODEL)
        self.assertEqual(target.vendor, CODEX_VENDOR)

    def test_codex_alias_resolves_to_builtin(self):
        cfg = {"codex_default_model": CODEX_MODEL}
        target = resolve_target(cfg, "my-codex-wrapper", CODEX_MODEL)
        self.assertEqual(target.provider, "codex")
        self.assertEqual(target.vendor, CODEX_VENDOR)

    def test_unknown_codex_model_is_rejected(self):
        with self.assertRaises(BuilderModelError) as raised:
            resolve_target({}, "codex", "not-a-codex-model-zzz")
        self.assertEqual(raised.exception.code, "builder_model_unlisted")

    def test_builder_provider_codex_valid(self):
        cfg = {"builder_provider": "codex", "builder_model": CODEX_MODEL,
               "codex_default_model": CODEX_MODEL}
        target = resolve_target(cfg)
        self.assertEqual(target.provider, "codex")
        self.assertEqual(target.model, CODEX_MODEL)
        self.assertEqual(target.vendor, CODEX_VENDOR)

    def test_build_codex_target(self):
        target = model_policy.build_codex_target(
            {"codex_default_model": CODEX_MODEL})
        self.assertEqual(target.provider, "codex")
        self.assertEqual(target.model, CODEX_MODEL)
        self.assertEqual(target.vendor, CODEX_VENDOR)
        self.assertEqual(target.source, "codex-worker")


class CodexDispatchTests(unittest.TestCase):
    def setUp(self):
        self.stub = SimpleNamespace(is_codex_target=_is_codex_target,
                                    execute=_stub_execute)
        self._old_module = harness._codex_module
        harness._codex_module = lambda: self.stub  # noqa: E731
        self.addCleanup(setattr, harness, "_codex_module", self._old_module)
        ADAPTER_CALLS.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.record = os.path.join(self.tmp.name, "argv.jsonl")
        os.environ["W1D_FAKE_CODEX_ARGV"] = self.record
        self.addCleanup(os.environ.pop, "W1D_FAKE_CODEX_ARGV", None)
        self.fake_bin = os.path.join(self.tmp.name, "codex")
        with open(self.fake_bin, "w", encoding="utf-8") as handle:
            handle.write(FAKE_CLI % sys.executable)
        mode = os.stat(self.fake_bin).st_mode
        os.chmod(self.fake_bin, mode | stat.S_IXUSR | stat.S_IXGRP)

    def _recorded_argv(self):
        with open(self.record, encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line]
        self.assertEqual(len(lines), 1)
        return json.loads(lines[0])

    def _cfg(self, **overrides):
        cfg = dict(config_mod.DEFAULTS)
        cfg.update(overrides)
        return cfg

    def test_is_codex_execution(self):
        target = resolve_target({}, "codex", CODEX_MODEL)
        self.assertTrue(harness._is_codex_execution({}, target=target))
        dsh = resolve_target({}, "deepseek-official", "deepseek-flash")
        self.assertFalse(harness._is_codex_execution({}, target=dsh))
        self.assertTrue(harness._is_codex_execution(
            {}, target=None, dsh_bin="/srv/bin/codex"))
        self.assertFalse(harness._is_codex_execution(
            {}, target=None, dsh_bin="/srv/bin/dsh"))

    def test_reviewer_codex_launches_binary_readonly(self):
        workspace = os.path.join(self.tmp.name, "ws")
        os.makedirs(workspace)
        cfg = self._cfg(reviewer_provider="codex",
                        reviewer_model=CODEX_MODEL,
                        codex_bin=self.fake_bin,
                        codex_default_model=CODEX_MODEL)
        spec = resolve_target(cfg, cfg["reviewer_provider"],
                              cfg["reviewer_model"], source="reviewer")
        result = harness._execute_once(
            cfg, workspace, "Review calc.py for correctness.",
            limit=60.0, label="reviewer", model_spec=spec, role="reviewer")
        self.assertEqual(result["transport"], "codex")
        self.assertEqual(result["role"], "reviewer")
        self.assertEqual(result["provider"], "codex")
        self.assertEqual(result["vendor"], CODEX_VENDOR)
        self.assertEqual(ADAPTER_CALLS["codex_bin"], self.fake_bin)
        self.assertEqual(ADAPTER_CALLS["role"], "reviewer")
        self.assertEqual(ADAPTER_CALLS["model"], CODEX_MODEL)
        argv = self._recorded_argv()
        self.assertEqual(argv[0], self.fake_bin)
        self.assertEqual(argv[1:4], ["exec", "--json", "--sandbox"])
        self.assertIn("read-only", argv)
        self.assertIn("Review calc.py for correctness.", argv)
        for flag in ("--dangerously-bypass-approvals-and-sandbox",
                     "--full-auto", "--yolo", "--approve-for-me"):
            self.assertNotIn(flag, argv)

    def test_default_codex_bin_resolves_without_launch(self):
        cfg = self._cfg(codex_default_model=CODEX_MODEL)
        spec = resolve_target(cfg, "codex", CODEX_MODEL)
        seen = {}

        def _capture(cfg, workspace, task, **kwargs):
            seen.update(kwargs)
            return {"status": "ok", "answer": "READY", "role": "reviewer",
                    "transport": "codex"}
        self.stub.execute = _capture
        harness._execute_once(
            cfg, self.tmp.name, "Reply with exactly READY.",
            label="reviewer selection preflight", model_spec=spec,
            role="reviewer")
        self.assertEqual(seen.get("codex_bin"), "codex")
        self.assertFalse(os.path.exists(self.record))

    def test_review_preflight_reuses_codex_model(self):
        spec = resolve_target({}, "codex", CODEX_MODEL, source="reviewer")
        self.assertIsNone(harness._preflight_probe_spec({}, spec))

    def test_canonical_vendor_codex(self):
        from deepseek_mcp.reviewer_vendor import canonical_vendor
        self.assertEqual(canonical_vendor("codex"), CODEX_VENDOR)
        self.assertEqual(canonical_vendor("gpt-5.1-codex"), CODEX_VENDOR)
        self.assertEqual(canonical_vendor("CODEX"), CODEX_VENDOR)
        # Existing vendors are unchanged.
        self.assertEqual(canonical_vendor("gpt-5"), "OpenAI")
        self.assertEqual(canonical_vendor("deepseek-flash"), "DeepSeek")
        self.assertEqual(
            model_policy.canonical_vendor(CODEX_VENDOR), CODEX_VENDOR)


class BuildCodexTargetFrozenTests(unittest.TestCase):
    """build_codex_target is frozen and never the builder dsh model."""

    def test_frozen_dataclass(self):
        import dataclasses
        target = model_policy.build_codex_target(
            {"codex_default_model": CODEX_MODEL})
        with self.assertRaises(dataclasses.FrozenInstanceError):
            target.model = "mutated"

    def test_never_builder_dsh_model(self):
        cfg = {"codex_default_model": CODEX_MODEL,
               "dsh_model": "deepseek-flash",
               "dsh_provider": "deepseek-official"}
        target = model_policy.build_codex_target(cfg)
        self.assertEqual(target.model, CODEX_MODEL)
        self.assertNotEqual(target.model, cfg["dsh_model"])
        self.assertEqual(target.provider, "codex")
        self.assertEqual(target.vendor, CODEX_VENDOR)
        self.assertEqual(target.source, "codex-worker")

    def test_empty_model_stays_empty_not_dsh(self):
        cfg = {"codex_default_model": "", "dsh_model": "deepseek-flash"}
        target = model_policy.build_codex_target(cfg)
        self.assertEqual(target.model, "")
        self.assertNotEqual(target.model, cfg["dsh_model"])
        self.assertEqual(target.source, "codex-worker")


class PreflightProbeSpecCodexTests(unittest.TestCase):
    """_preflight_probe_spec returns None for codex (no probe-model swap)."""

    def test_none_for_codex_target_variants(self):
        variants = [
            resolve_target({}, "codex", CODEX_MODEL, source="reviewer"),
            model_policy.build_codex_target(
                {"codex_default_model": CODEX_MODEL}),
            {"provider": "codex", "model": CODEX_MODEL,
             "vendor": CODEX_VENDOR},
            {"provider": "", "model": CODEX_MODEL, "vendor": ""},
            {"provider": "", "model": "anything",
             "vendor": CODEX_VENDOR},
        ]
        for target in variants:
            with self.subTest(target=target):
                self.assertIsNone(
                    harness._preflight_probe_spec({}, target))

    def test_none_for_codex_wrapper_bin(self):
        self.assertIsNone(harness._preflight_probe_spec(
            {}, None, dsh_bin="/srv/bin/codex"))
        self.assertIsNone(harness._preflight_probe_spec(
            {"dsh_bin": "/srv/bin/codex"}, None))


class ReviewerVendorCrossTests(unittest.TestCase):
    """Cross-vendor gate: codex reviewer vs dsh/mimo/muse builders."""

    def test_codex_cross_vendor_satisfied(self):
        from deepseek_mcp import reviewer_vendor
        candidate = {"vendor": CODEX_VENDOR, "model": CODEX_MODEL}
        for builder in ("DeepSeek", "Xiaomi (MiMo)", "Anthropic",
                        "Meta (Muse Code)"):
            with self.subTest(builder=builder):
                self.assertTrue(
                    reviewer_vendor.assert_reviewer_eligible(
                        candidate, [builder]))

    def test_codex_same_vendor_rejected(self):
        from deepseek_mcp import reviewer_vendor
        candidate = {"vendor": CODEX_VENDOR, "model": CODEX_MODEL}
        for builder in (CODEX_VENDOR, "OpenAI"):
            with self.subTest(builder=builder), self.assertRaises(
                    reviewer_vendor.ReviewerVendorConflict):
                reviewer_vendor.assert_reviewer_eligible(candidate, [builder])

    def test_review_header_renders_codex(self):
        from deepseek_mcp import reviewer_vendor
        header = reviewer_vendor.review_header(
            {"vendor": CODEX_VENDOR, "model": CODEX_MODEL})
        self.assertEqual(
            header, "Reviewed by: %s/%s" % (CODEX_VENDOR, CODEX_MODEL))


class CodexEnvMappingTests(unittest.TestCase):
    """CODEX_BIN/CODEX_MODEL env mapping via load_config."""

    def _load(self, extra):
        env = dict(os.environ)
        env.update(extra)
        return config_mod.load_config(env=env, include_file=False)

    def _get(self, cfg, key):
        try:
            return cfg.get(key)
        except Exception:
            return cfg[key]

    def test_bin_and_model_env(self):
        cfg = self._load({"CODEX_BIN": "/srv/bin/codex",
                          "CODEX_MODEL": CODEX_MODEL})
        self.assertEqual(self._get(cfg, "codex_bin"), "/srv/bin/codex")
        self.assertEqual(self._get(cfg, "codex_default_model"),
                         CODEX_MODEL)

    def test_empty_env_does_not_override(self):
        cfg = self._load({"CODEX_BIN": "", "CODEX_MODEL": ""})
        self.assertEqual(self._get(cfg, "codex_bin"), "codex")
        self.assertEqual(self._get(cfg, "codex_default_model"), "")


class ExecuteOnceCodexDispatchTests(unittest.TestCase):
    """_execute_once dispatches reviewer codex to the codex binary argv."""

    def setUp(self):
        self.stub = SimpleNamespace(is_codex_target=_is_codex_target,
                                    execute=_stub_execute)
        self._old_module = harness._codex_module
        harness._codex_module = lambda: self.stub  # noqa: E731
        self.addCleanup(setattr, harness, "_codex_module",
                        self._old_module)
        ADAPTER_CALLS.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.record = os.path.join(self.tmp.name, "argv.jsonl")
        os.environ["W2D_FAKE_CODEX_ARGV"] = self.record
        # Stub adapter records via W1D env name; point both at one file.
        os.environ["W1D_FAKE_CODEX_ARGV"] = self.record
        self.addCleanup(os.environ.pop, "W2D_FAKE_CODEX_ARGV", None)
        self.addCleanup(os.environ.pop, "W1D_FAKE_CODEX_ARGV", None)
        self.fake_bin = os.path.join(self.tmp.name, "codex")
        with open(self.fake_bin, "w", encoding="utf-8") as handle:
            handle.write(FAKE_CLI % sys.executable)
        mode = os.stat(self.fake_bin).st_mode
        os.chmod(self.fake_bin, mode | stat.S_IXUSR | stat.S_IXGRP)

    def _recorded_argv(self):
        with open(self.record, encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines()
                     if line]
        self.assertEqual(len(lines), 1)
        return json.loads(lines[0])

    def _cfg(self, **overrides):
        cfg = dict(config_mod.DEFAULTS)
        cfg.update(overrides)
        return cfg

    def test_reviewer_provider_codex_argv_includes_m(self):
        workspace = os.path.join(self.tmp.name, "ws")
        os.makedirs(workspace)
        cfg = self._cfg(reviewer_provider="codex",
                        reviewer_model=CODEX_MODEL,
                        codex_bin=self.fake_bin,
                        codex_default_model=CODEX_MODEL)
        spec = resolve_target(cfg, cfg["reviewer_provider"],
                              cfg["reviewer_model"], source="reviewer")
        result = harness._execute_once(
            cfg, workspace, "Review calc.py for correctness.",
            limit=60.0, label="reviewer", model_spec=spec,
            role="reviewer")
        self.assertEqual(result["transport"], "codex")
        self.assertEqual(result["provider"], "codex")
        self.assertEqual(result["vendor"], CODEX_VENDOR)
        argv = self._recorded_argv()
        self.assertEqual(argv[0], self.fake_bin)
        self.assertIn("-m", argv)
        self.assertEqual(argv[argv.index("-m") + 1], CODEX_MODEL)
        self.assertIn("--cd", argv)
        self.assertIn(workspace, argv)

    def test_empty_model_omits_m_flag(self):
        workspace = os.path.join(self.tmp.name, "ws")
        os.makedirs(workspace)
        cfg = self._cfg(codex_bin=self.fake_bin,
                        codex_default_model="")
        spec = model_policy.build_codex_target(cfg)
        self.assertEqual(spec.model, "")
        result = harness._execute_once(
            cfg, workspace, "Review with default model.",
            limit=60.0, label="reviewer", model_spec=spec,
            role="reviewer")
        self.assertEqual(result["transport"], "codex")
        argv = self._recorded_argv()
        self.assertNotIn("-m", argv)
        self.assertNotIn("", argv[1:])

    def test_builder_role_uses_workspace_write(self):
        workspace = os.path.join(self.tmp.name, "ws")
        os.makedirs(workspace)
        cfg = self._cfg(codex_bin=self.fake_bin,
                        codex_default_model=CODEX_MODEL)
        spec = resolve_target(cfg, "codex", CODEX_MODEL)
        harness._execute_once(
            cfg, workspace, "Build it.", limit=60.0, label="builder",
            model_spec=spec, role="builder")
        argv = self._recorded_argv()
        self.assertIn("workspace-write", argv)
        self.assertNotIn("read-only", argv)

    def test_codex_bin_precedence(self):
        spec = resolve_target({}, "codex", CODEX_MODEL)
        seen = {}

        def _capture(cfg, workspace, task, **kwargs):
            seen.clear()
            seen.update(kwargs)
            return {"status": "ok", "answer": "READY",
                    "role": "reviewer", "transport": "codex"}
        self.stub.execute = _capture
        # A codex-named dsh_bin param (a candidate carrying its own
        # binary) wins over every cfg knob.
        cfg = self._cfg(codex_bin="/srv/bin/codex-cfg",
                        dsh_bin="/srv/bin/dsh")
        harness._execute_once(
            cfg, self.tmp.name, "hi", label="reviewer",
            model_spec=spec, role="reviewer",
            dsh_bin="/srv/bin/codex")
        self.assertEqual(seen.get("codex_bin"), "/srv/bin/codex")
        # A dsh-named dsh_bin param is ignored: a dsh binary can never
        # be a Codex worker binary (reviewer candidates carry cfg.dsh_bin
        # by default), so cfg.codex_bin wins instead.
        harness._execute_once(
            cfg, self.tmp.name, "hi", label="reviewer",
            model_spec=spec, role="reviewer",
            dsh_bin="/srv/bin/dsh")
        self.assertEqual(seen.get("codex_bin"), "/srv/bin/codex-cfg")
        # A codex-named cfg.dsh_bin wrapper wins over cfg.codex_bin.
        cfg = self._cfg(codex_bin="/srv/bin/other",
                        dsh_bin="/srv/bin/codex")
        harness._execute_once(
            cfg, self.tmp.name, "hi", label="reviewer",
            model_spec=spec, role="reviewer")
        self.assertEqual(seen.get("codex_bin"), "/srv/bin/codex")
        # Otherwise cfg.codex_bin (CODEX_BIN).
        cfg = self._cfg(codex_bin="/srv/bin/codex",
                        dsh_bin="/srv/bin/dsh")
        harness._execute_once(
            cfg, self.tmp.name, "hi", label="reviewer",
            model_spec=spec, role="reviewer")
        self.assertEqual(seen.get("codex_bin"), "/srv/bin/codex")
        self.assertFalse(os.path.exists(self.record))


if __name__ == "__main__":
    unittest.main()
