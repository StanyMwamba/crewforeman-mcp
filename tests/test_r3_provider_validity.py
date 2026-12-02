"""W2-E: provider validity — mixed-workers codex mapping + cross-vendor gate.

Keeps the 5 wave-1 validity tests (empty-config builtin resolution; they
failed pre-routing and must pass now) and extends them to:

- parse_workers maps provider "codex" to vendor "codex";
- mixed dispatch builds a REAL codex target (build_codex_target, dsh_bin
  None, transport codex) and launches the codex binary for that worker;
- real_vendor_of maps transport/vendor codex evidence to "codex";
- builder_provider codex end-to-end through _execute_once with a fake
  codex CLI records transport "codex";
- the cross-vendor review gate treats codex as its own vendor.

Stdlib only. No network, no real vendor binaries, no env-based skips.
Slice write sets are repo-relative (absolute write sets are refused per
Codex R3 #2) and fixture paths never use personal paths.
"""
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

from crewforeman_mcp import harness, model_policy, reviewer_vendor
from crewforeman_mcp.reviewer_vendor import ReviewerVendorConflict

CODEX_MODEL = "gpt-5.1-codex"


def _empty_cfg(**overrides):
    cfg = dict(overrides)
    assert "providers" not in cfg, "test must use empty config (no providers[])"
    return cfg


class _Cfg(dict):
    """Dict config with attribute fallback (works with both cfg styles)."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


def _write_produced_files(workspace, task):
    """Write this worker's own assigned slice files (merge-verifier contract).

    The merge verifies fresh per-assignment output against a dispatch-time
    snapshot: a silent fake would fail verification and trigger a retry.
    Only ``(writes: ...)`` paths from this worker's own
    ``## Assigned slices`` section are written, so a worker never writes
    outside its own assignment.  Never raises.
    """
    try:
        section = str(task or "")
        marker = "## Assigned slices"
        if marker in section:
            section = section.split(marker, 1)[1]
        base = Path(str(workspace))
        for chunk in re.findall(r"\(writes: ([^)]*)\)", section):
            for name in chunk.replace(",", " ").split():
                name = name.strip().strip("`'\"")
                if (name and not name.startswith("/")
                        and ".." not in name.split("/")):
                    target = base / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("produced\n", encoding="utf-8")
    except Exception:
        pass


def _write_logging_fake_codex(path):
    """Fake codex CLI: log argv to a sibling file, then replay fixtures.

    No env capture contract needed: the log path is derived from the shim
    path itself, so it works whatever env the worker passes through.
    The shim also writes the worker's own assigned slice files (parsed
    from the brief's ``## Assigned slices`` ``(writes: ...)`` paths under
    the ``--cd`` workspace): the mixed merge verifies fresh per-assignment
    output, so a replay-only fake would fail verification.
    """
    repo_root = str(Path(__file__).resolve().parent.parent)
    shim = (
        "#!%s\n"
        "import json, os, re, sys\n"
        "from pathlib import Path\n"
        "here = Path(os.environ.get('CF_FAKE_CLI_ARGV0', __file__)).resolve()\n"
        "with open(str(here) + '.argv.jsonl', 'a', encoding='utf-8') as h:\n"
        "    argv = [os.environ.get('CF_FAKE_CLI_ARGV0', sys.argv[0]), *sys.argv[1:]]\n"
        "    h.write(json.dumps(argv) + '\\n')\n"
        "try:\n"
        "    args = list(sys.argv)\n"
        "    ws = None\n"
        "    if '--cd' in args:\n"
        "        ws = args[args.index('--cd') + 1]\n"
        "    brief = args[-1] if args else ''\n"
        "    section = str(brief)\n"
        "    marker = '## Assigned slices'\n"
        "    if marker in section:\n"
        "        section = section.split(marker, 1)[1]\n"
        "    if ws:\n"
        "        base = Path(str(ws))\n"
        "        for chunk in re.findall(r'\\(writes: ([^)]*)\\)', section):\n"
        "            for name in chunk.replace(',', ' ').split():\n"
        "                name = name.strip().strip(\"`'\\\"\")\n"
        "                if name and not name.startswith('/') \\\n"
        "                        and '..' not in name.split('/'):\n"
        "                    target = base / name\n"
        "                    target.parent.mkdir(parents=True, exist_ok=True)\n"
        "                    target.write_text('produced\\n', encoding='utf-8')\n"
        "except Exception:\n"
        "    pass\n"
        "sys.path.insert(0, %r)\n"
        "from tests.codex_fakes import main\n"
        "raise SystemExit(main())\n"
    ) % (sys.executable, repo_root)
    from tests.fakes import write_fake_script

    return str(write_fake_script(path, shim))


def _argv_log(shim_path):
    log = Path(str(shim_path) + ".argv.jsonl")
    if not log.exists():
        return []
    return [json.loads(line) for line in
            log.read_text(encoding="utf-8").splitlines() if line.strip()]


class TestR3ProviderValidity(unittest.TestCase):
    def test_builder_muse_empty_config(self):
        cfg = _empty_cfg(
            builder_provider="muse",
            builder_model=model_policy.DEFAULT_MUSE_MODEL,
        )
        target = model_policy.resolve_target(cfg)
        self.assertEqual(target.provider, "muse")
        self.assertEqual(target.model, model_policy.DEFAULT_MUSE_MODEL)
        self.assertEqual(target.vendor, model_policy.MUSE_VENDOR)

    def test_builder_codex_empty_config(self):
        probe = model_policy._find_provider({}, "codex")
        self.assertIsNotNone(
            probe, "builtin codex provider missing: _find_provider({}, 'codex') is None")
        model = (probe.get("models") or [""])[0]
        self.assertTrue(model, "builtin codex provider lists no models")
        cfg = _empty_cfg(builder_provider="codex", builder_model=model)
        target = model_policy.resolve_target(cfg)
        self.assertEqual(target.provider, "codex")
        self.assertEqual(target.model, model)

    def test_reviewer_muse_empty_config(self):
        cfg = _empty_cfg()
        target = model_policy.resolve_target(
            cfg, "muse", model_policy.DEFAULT_MUSE_MODEL,
            source="reviewer", allow_legacy=True)
        self.assertEqual(target.provider, "muse")
        self.assertEqual(target.model, model_policy.DEFAULT_MUSE_MODEL)
        self.assertEqual(target.vendor, model_policy.MUSE_VENDOR)

    def test_reviewer_codex_empty_config(self):
        probe = model_policy._find_provider({}, "codex")
        self.assertIsNotNone(
            probe, "builtin codex provider missing: _find_provider({}, 'codex') is None")
        model = (probe.get("models") or [""])[0]
        self.assertTrue(model, "builtin codex provider lists no models")
        cfg = _empty_cfg()
        target = model_policy.resolve_target(
            cfg, "codex", model, source="reviewer", allow_legacy=True)
        self.assertEqual(target.provider, "codex")
        self.assertEqual(target.model, model)

    def test_reviewer_mimo_empty_config(self):
        cfg = _empty_cfg()
        target = model_policy.resolve_target(
            cfg, "mimo", model_policy.DEFAULT_MIMO_MODEL,
            source="reviewer", allow_legacy=True)
        self.assertEqual(target.provider, "mimo")
        self.assertEqual(target.model, model_policy.DEFAULT_MIMO_MODEL)
        self.assertEqual(target.vendor, model_policy.MIMO_VENDOR)

    # --- W2-E: mixed-workers codex mapping ---

    def test_parse_workers_codex_vendor(self):
        workers = harness.parse_workers({"workers": [
            {"provider": "codex", "agents": 2},
            {"provider": "deepseek", "agents": 1},
        ]})
        self.assertEqual(len(workers), 2)
        self.assertEqual(workers[0]["provider"], "codex")
        self.assertEqual(workers[0]["vendor"], "codex")
        self.assertEqual(workers[0]["agents"], 2)
        self.assertEqual(workers[1]["vendor"], "dsh")
        wrapped = harness.parse_workers(
            {"workers": [{"provider": "my-codex-wrapper"}]})
        self.assertEqual(wrapped[0]["vendor"], "codex")

    def test_build_codex_target_real(self):
        target = model_policy.build_codex_target({})
        self.assertEqual(target.provider, "codex")
        self.assertEqual(target.vendor, model_policy.CODEX_VENDOR)
        # Empty default model: the worker omits -m, CLI uses its default.
        self.assertEqual(target.model, "")
        self.assertEqual(target.source, "codex-worker")
        configured = model_policy.build_codex_target(
            {"codex_default_model": CODEX_MODEL})
        self.assertEqual(configured.model, CODEX_MODEL)
        self.assertEqual(configured.provider, "codex")
        self.assertEqual(configured.vendor, model_policy.CODEX_VENDOR)

    def test_real_vendor_of_codex(self):
        self.assertEqual(harness.real_vendor_of({"transport": "codex"}), "codex")
        self.assertEqual(
            harness.real_vendor_of({"transport": "codex_cli"}), "codex")
        self.assertEqual(
            harness.real_vendor_of({"transport": "  CODEX "}), "codex")
        self.assertEqual(
            harness.real_vendor_of({"vendor": "OpenAI (Codex)"}), "codex")
        self.assertEqual(
            harness.real_vendor_of({"vendor": "codex"}), "codex")
        # Transport evidence wins over the (possibly forced) model label.
        self.assertEqual(
            harness.real_vendor_of(
                {"transport": "dsh", "vendor": "OpenAI (Codex)"}), "dsh")

    def test_mixed_dispatch_codex_kwargs(self):
        workers = harness.parse_workers({"workers": [
            {"provider": "codex", "agents": 1},
            {"provider": "deepseek", "agents": 1},
        ]})
        # Repo-relative write sets: absolute/out-of-workspace entries are
        # refused per Codex R3 #2, so the old /srv absolute slices would
        # (correctly) raise MixedJobUnsplittable here.
        slices = [
            {"name": "a", "write_set": ["a.py"]},
            {"name": "b", "write_set": ["b.py"]},
        ]
        captured = {}
        real_execute_once = harness._execute_once
        real_probe = harness._quota_probe_targets

        def _fake_execute_once(cfg, workspace, task, **kw):
            if str(kw.get("label") or "") == "builder-probe":
                # Builder quota probe, not a worker dispatch: answer
                # healthy without recording or launching.
                return {"status": "ok", "answer": "READY"}
            _write_produced_files(workspace, task)
            captured[str(kw.get("label"))] = dict(kw)
            spec = kw.get("model_spec")
            vendor = getattr(spec, "vendor", "") if spec is not None else "DeepSeek"
            return {"status": "ok", "answer": "part", "exit_code": 0,
                    "error": None, "transport": kw.get("transport_name") or "dsh",
                    "vendor": vendor, "tokens_in": 1, "tokens_out": 1,
                    "total_tokens": 2, "estimated_cost_usd": 0.0,
                    "cost_source": "test", "cost_known": True,
                    "models": ["test-model"], "seconds": 0.1}

        harness._execute_once = _fake_execute_once
        # The pre-dispatch quota probe would otherwise invoke the real
        # vendor binaries (none are faked in this kwargs-only test); the
        # probe has its own dedicated tests, so stub it healthy here.
        harness._quota_probe_targets = lambda *a, **k: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                combined = harness._dispatch_mixed_workers(
                    _Cfg(), tmp, "build the widget", workers, run={},
                    slices=slices, exec_kwargs={})
        finally:
            harness._execute_once = real_execute_once
            harness._quota_probe_targets = real_probe
        self.assertIn("builder-codex", captured)
        self.assertIn("builder-deepseek", captured)
        codex_kw = captured["builder-codex"]
        self.assertEqual(codex_kw.get("transport_name"), "codex")
        self.assertIsNone(codex_kw.get("dsh_bin"))
        spec = codex_kw.get("model_spec")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.provider, "codex")
        self.assertEqual(spec.vendor, model_policy.CODEX_VENDOR)
        # The dsh sibling keeps the dsh path: an explicit dsh default
        # target (Codex R3 #3 fix — never the job-level codex target, so
        # the old "model_spec is None" no longer holds) and no flip.
        dsh_spec = captured["builder-deepseek"].get("model_spec")
        self.assertIsNotNone(dsh_spec)
        self.assertNotEqual(dsh_spec.provider, "codex")
        self.assertEqual(dsh_spec.vendor, "DeepSeek")
        self.assertEqual(combined.get("status"), "ok")

    def test_mixed_dispatch_launches_codex_binary(self):
        workers = harness.parse_workers({"workers": [
            {"provider": "codex", "agents": 1},
            {"provider": "deepseek", "agents": 1},
        ]})
        # Repo-relative write sets: absolute/out-of-workspace entries are
        # refused per Codex R3 #2, so the old /srv absolute slices would
        # (correctly) raise MixedJobUnsplittable here.
        slices = [
            {"name": "a", "write_set": ["a.py"]},
            {"name": "b", "write_set": ["b.py"]},
        ]
        real_impl = harness._execute_once_impl

        def _fake_dsh(cfg, workspace, task, **kw):
            _write_produced_files(workspace, task)
            return {"status": "ok", "answer": "dsh part", "exit_code": 0,
                    "error": None, "transport": "dsh", "vendor": "DeepSeek",
                    "tokens_in": 1, "tokens_out": 1, "total_tokens": 2,
                    "estimated_cost_usd": 0.01, "cost_source": "vendor",
                    "cost_known": True, "models": ["deepseek-flash"],
                    "seconds": 0.1}

        harness._execute_once_impl = _fake_dsh
        try:
            with tempfile.TemporaryDirectory() as tmp:
                shim = _write_logging_fake_codex(Path(tmp) / "fake-codex")
                ws = Path(tmp) / "ws"
                ws.mkdir()
                cfg = _Cfg(codex_bin=shim, codex_default_model=CODEX_MODEL)
                combined = harness._dispatch_mixed_workers(
                    cfg, str(ws), "build the widget", workers, run={},
                    slices=slices, exec_kwargs={})
                records = _argv_log(shim)
        finally:
            harness._execute_once_impl = real_impl
        self.assertTrue(records, "fake codex binary was never launched")
        exec_records = [a for a in records if "exec" in a]
        self.assertTrue(exec_records,
                        "codex worker never ran 'exec': %r" % (records,))
        argv = exec_records[0]
        self.assertEqual(argv[0], shim)
        self.assertIn("--json", argv)
        for forbidden in ("--dangerously-bypass-approvals-and-sandbox",
                          "--full-auto"):
            self.assertNotIn(forbidden, argv)
        vendors = [str(p.get("vendor") or "")
                   for p in combined.get("per_vendor") or []]
        self.assertTrue(any("codex" in v.lower() for v in vendors), vendors)
        self.assertIn("DeepSeek", vendors)
        answers = " ".join(str(a.get("answer") or "")
                           for a in combined.get("answers") or [])
        self.assertIn("Review score", answers)
        self.assertEqual(combined.get("status"), "ok")

    def test_builder_codex_execute_once_transport(self):
        with tempfile.TemporaryDirectory() as tmp:
            shim = _write_logging_fake_codex(Path(tmp) / "fake-codex")
            ws = Path(tmp) / "ws"
            ws.mkdir()
            cfg = _Cfg(builder_provider="codex", builder_model=CODEX_MODEL,
                       codex_bin=shim, codex_default_model=CODEX_MODEL)
            result = harness._execute_once(
                cfg, str(ws), "Review /srv/calc.py", limit=60)
            records = _argv_log(shim)
        self.assertEqual(result.get("transport"), "codex")
        self.assertEqual(harness.real_vendor_of(result), "codex")
        self.assertIn("Review score", str(result.get("answer") or ""))
        self.assertEqual(result.get("tokens_in"), 95485)
        self.assertTrue(records, "fake codex binary was never launched")
        self.assertEqual(records[0][0], shim)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", records[0])
        self.assertNotIn("--full-auto", records[0])

    # --- W2-E: cross-vendor review gate ---

    def test_codex_cross_vendor_review_gate(self):
        self.assertEqual(
            reviewer_vendor.canonical_vendor("codex"), "OpenAI (Codex)")
        self.assertEqual(
            reviewer_vendor.canonical_vendor("gpt-5.1-codex"), "OpenAI (Codex)")
        candidate = {"vendor": "OpenAI (Codex)", "provider": "codex",
                     "model": CODEX_MODEL}
        self.assertTrue(reviewer_vendor.assert_reviewer_eligible(
            candidate, ["DeepSeek"]))
        self.assertTrue(reviewer_vendor.assert_reviewer_eligible(
            candidate, ["DeepSeek", "Xiaomi (MiMo)"]))
        with self.assertRaises(ReviewerVendorConflict):
            reviewer_vendor.assert_reviewer_eligible(
                candidate, ["OpenAI (Codex)"])
        self.assertTrue(reviewer_vendor.assert_reviewer_eligible(
            candidate, ["OpenAI (Codex)"],
            chosen_by_user=True, same_vendor=True))


if __name__ == "__main__":
    unittest.main()
