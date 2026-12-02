"""Round-3 wave-2 task F: audit-gap closing tests (C3/C4/L).

- C3: harness._result_cost_header uses the record cost (incl. subscription).
- C4: harness._record_transport reports mimo/muse/codex/dsh-headless honestly;
      progress labels are forwarded through to the worker (mimo takes the
      phase label as ``label=``, muse/codex as ``role=``).
- L: muse resume outcome labels (resumed/adopted/failed); contributor
  models record the privacy warning.

Stdlib unittest only: CI runs the suite without pytest installed.
"""
import inspect
import unittest
from unittest import mock

from crewforeman_mcp import codex_worker, mimo_worker, muse_worker
from crewforeman_mcp.harness import (
    _execute_codex_target,
    _execute_mimo_target,
    _execute_muse_target,
    _record_transport,
    _result_cost_header,
)


# ---- C.3: result header uses the record cost --------------------------

class TestC3ResultCostHeader(unittest.TestCase):
    def test_subscription_variant_never_zero_nor_unknown(self):
        run = {"cost_source": "subscription", "estimated_cost_usd": None,
               "tokens_in": 120, "tokens_out": 40}
        head = _result_cost_header(run)
        self.assertIn("cost: subscription", head)
        self.assertNotIn("unknown", head)
        self.assertNotIn("$0", head)

    def test_record_cost_default_source_label(self):
        run = {"estimated_cost_usd": 0.002}
        head = _result_cost_header(run)
        self.assertIn("cost: 0.002000 (record)", head)
        self.assertNotIn("unknown", head)

    def test_session_logs_none_cost_stays_unknown(self):
        run = {"cost_source": "session_logs", "estimated_cost_usd": None,
               "tokens_in": 10, "cache_read_tokens": 2, "tokens_out": 5}
        head = _result_cost_header(run)
        self.assertIn("tokens:", head)
        self.assertIn("est. cost unknown", head)

    def test_empty_record_unknown_default_reason(self):
        self.assertIn("cost: unknown (no session log)",
                      _result_cost_header({}))


# ---- C.4: honest transport --------------------------------------------

class TestC4RecordTransport(unittest.TestCase):
    def test_muse_from_transport_name(self):
        self.assertEqual(_record_transport({"transport_name": "muse"}),
                         "muse")
        self.assertEqual(_record_transport({"transport_name": "muse_code"}),
                         "muse")

    def test_codex_from_transport_name(self):
        self.assertEqual(_record_transport({"transport_name": "codex"}),
                         "codex")
        self.assertEqual(_record_transport({"transport_name": "codex_cli"}),
                         "codex")

    def test_mimo_name_variants(self):
        for name in ("mimo", "mimo-code", "mimo_code", "mimo_code_cli"):
            self.assertEqual(_record_transport({"transport_name": name}),
                             "mimo", name)

    def test_workers_from_target_provider_or_vendor(self):
        class MuseTarget:
            provider = "meta-muse"
            vendor = ""

        class CodexTarget:
            provider = ""
            vendor = "codex"

        self.assertEqual(_record_transport({"target": MuseTarget()}),
                         "muse")
        self.assertEqual(_record_transport({"target": CodexTarget()}),
                         "codex")

    def test_workers_from_model_spec(self):
        class Spec:
            def __init__(self, provider):
                self.provider = provider

        self.assertEqual(
            _record_transport({"model_spec": Spec("mimo")}), "mimo")
        self.assertEqual(
            _record_transport({"model_spec": Spec("muse")}), "muse")
        self.assertEqual(
            _record_transport({"model_spec": Spec("codex")}), "codex")

    def test_auto_is_sdk_unknown_is_dsh_headless(self):
        self.assertEqual(_record_transport({"transport_name": "auto"}),
                         "sdk")
        self.assertEqual(_record_transport({"transport_name": "bogus"}),
                         "headless")
        self.assertEqual(_record_transport({}), "headless")


# ---- C.4: progress labels name the worker ------------------------------

class TestC4ProgressLabels(unittest.TestCase):
    def test_workers_accept_progress_cb(self):
        for worker in (mimo_worker, muse_worker, codex_worker):
            params = inspect.signature(worker.execute).parameters
            self.assertIn("progress_cb", params, worker.__name__)

    def test_label_kwarg_per_worker(self):
        # Mimo prefixes progress lines with its ``label`` kwarg; muse and
        # codex prefix with ``role`` (harness forwards the phase label as
        # role=str(role or label)).
        self.assertIn("label",
                      inspect.signature(mimo_worker.execute).parameters)
        self.assertIn("role",
                      inspect.signature(muse_worker.execute).parameters)
        self.assertIn("role",
                      inspect.signature(codex_worker.execute).parameters)

    def _forwarding(self, module, runner, label, via):
        seen = {}
        cb = lambda message: None  # noqa: E731 - tiny test callback

        def fake_execute(cfg, workspace, task, **kw):
            seen.update(kw)
            return {"status": "ok", "answer": "done"}

        with mock.patch.object(module, "execute",
                               side_effect=fake_execute):
            res = runner({}, "/srv/w", "do it", target=None, label=label,
                         progress_cb=cb,
                         policy={"sandbox": "workspace-write"})
        self.assertEqual(seen.get(via), label)
        self.assertIs(seen.get("progress_cb"), cb)
        self.assertEqual(res["role"], label)

    def test_harness_forwards_label_to_mimo(self):
        self._forwarding(mimo_worker, _execute_mimo_target,
                         "mimo-builder", "label")

    def test_harness_forwards_label_to_muse_as_role(self):
        self._forwarding(muse_worker, _execute_muse_target,
                         "muse-builder", "role")

    def test_harness_forwards_label_to_codex_as_role(self):
        self._forwarding(codex_worker, _execute_codex_target,
                         "codex-reviewer", "role")


# ---- L: muse resume fallback + contributor privacy ---------------------

class TestLMuseResumeAndPrivacy(unittest.TestCase):
    _MISSING_BIN = "/srv/nonexistent-muse-binary"

    def test_unknown_session_fails_to_start_hermetic(self):
        # Unknown session + unstartable binary: the run never launches,
        # so the resume outcome is "failed", not a fresh fallback.  The
        # no-resume-probe contract (verified on real 1.4.24) means an
        # unknown id would otherwise be adopted fresh by the CLI.
        res = muse_worker.execute(
            {"muse_bin": self._MISSING_BIN}, "/srv/w", "do it",
            model="muse-spark-1.3", session_id="no-such-session",
            session_lister=lambda *a, **k: [])
        self.assertEqual(res.get("session_resume"), "failed")
        self.assertEqual(res.get("status"), "error")

    def test_known_session_resumes_hermetic(self):
        res = muse_worker.execute(
            {"muse_bin": self._MISSING_BIN}, "/srv/w", "do it",
            model="muse-spark-1.3", session_id="known-id",
            session_lister=lambda *a, **k: ["known-id"])
        self.assertEqual(res.get("session_resume"), "resumed")

    def test_contributor_model_detected(self):
        self.assertTrue(muse_worker.is_contributor_model(
            "muse-spark-1.3-contributor"))
        self.assertTrue(muse_worker.is_contributor_model(
            "MUSE-SPARK-1.2-CONTRIBUTOR"))
        self.assertFalse(
            muse_worker.is_contributor_model("muse-spark-1.3"))
        self.assertFalse(muse_worker.is_contributor_model(""))

    def test_contributor_warning_text(self):
        text = muse_worker.contributor_warning(
            "muse-spark-1.3-contributor")
        self.assertIn("Meta", text)
        self.assertIn("muse_contributor_ok", text)

    def test_contributor_warnings_recorded_unless_approved(self):
        cfg = {}
        warns = muse_worker._contributor_warnings(
            "muse-spark-1.3-contributor", cfg, None)
        self.assertEqual(len(warns), 1)
        self.assertIn("Meta", warns[0])
        self.assertEqual(muse_worker._contributor_warnings(
            "muse-spark-1.3-contributor", cfg, True), [])
        self.assertEqual(muse_worker._contributor_warnings(
            "muse-spark-1.3", cfg, None), [])
        self.assertEqual(muse_worker._contributor_warnings(
            "muse-spark-1.3-contributor",
            {"muse_contributor_ok": True}, None), [])

    def test_contributor_privacy_warning_in_record(self):
        res = muse_worker.execute(
            {"muse_bin": self._MISSING_BIN}, "/srv/w", "do it",
            model="muse-spark-1.3-contributor")
        self.assertTrue(res.get("contributor"))
        warns = res.get("warnings") or []
        self.assertTrue(any("Meta" in w for w in warns), warns)


# ---- Reviewer candidates must not hand dsh to a worker path -----------
# A job-reviewer candidate (reviewer_provider + reviewer_model) carries
# cfg.dsh_bin by default; the worker dispatch must ignore a dsh-named
# caller binary and fall through to cfg.<worker>_bin, or the review
# would exec dsh with worker args.

class TestReviewerDshBinGuard(unittest.TestCase):
    _OK = {"status": "ok", "answer": "READY", "exit_code": 0,
           "error": None, "tools_used": {}, "events": 1,
           "output_files": [], "seconds": 0.1, "stderr_tail": "",
           "session_logs": [], "tokens_in": 1, "cache_read_tokens": 0,
           "tokens_out": 1, "total_tokens": 2, "estimated_cost_usd": 0.0,
           "cost_source": "test", "cost_known": True, "models": ["m"],
           "usage": {}, "stalled": False, "timed_out": False,
           "stop_reason": "ok", "transport": "t"}

    def _run(self, worker_mod, target_fn, bin_key):
        from crewforeman_mcp import harness, model_policy
        cfg = {"dsh_bin": "/srv/bin/dsh",
               "mimo_bin": "/srv/bin/mimo", "muse_bin": "/srv/bin/muse",
               "codex_bin": "/srv/bin/codex",
               "mimo_default_model": "xiaomi/mimo-v2.6-flash",
               "muse_default_model": "muse-spark-1.3",
               "codex_default_model": ""}
        seen = {}
        real_execute = worker_mod.execute

        def _capture(cfe, workspace, task, **kwargs):
            seen.update(kwargs)
            return dict(self._OK)

        worker_mod.execute = _capture
        try:
            harness._execute_once(
                cfg, "/srv/w", "hi", model_spec=target_fn(cfg),
                dsh_bin="/srv/bin/dsh", role="reviewer")
        finally:
            worker_mod.execute = real_execute
        return seen.get(bin_key)

    def test_mimo_ignores_dsh_caller_bin(self):
        from crewforeman_mcp import model_policy
        self.assertEqual(
            self._run(mimo_worker, model_policy.build_mimo_target,
                      "mimo_bin"),
            "/srv/bin/mimo")

    def test_muse_ignores_dsh_caller_bin(self):
        from crewforeman_mcp import model_policy
        self.assertEqual(
            self._run(muse_worker, model_policy.build_muse_target,
                      "muse_bin"),
            "/srv/bin/muse")

    def test_codex_ignores_dsh_caller_bin(self):
        from crewforeman_mcp import model_policy
        self.assertEqual(
            self._run(codex_worker, model_policy.build_codex_target,
                      "codex_bin"),
            "/srv/bin/codex")

    def test_worker_named_caller_bin_still_honored(self):
        # A caller dsh_bin that really names the worker binary (a reviewer
        # candidate carrying its own) keeps precedence over cfg.codex_bin.
        from crewforeman_mcp import harness, model_policy
        cfg = {"dsh_bin": "/srv/bin/dsh",
               "codex_bin": "/srv/bin/codex-cfg"}
        seen = {}
        real_execute = codex_worker.execute

        def _capture(cfe, workspace, task, **kwargs):
            seen.update(kwargs)
            return dict(self._OK)

        codex_worker.execute = _capture
        try:
            harness._execute_once(
                cfg, "/srv/w", "hi",
                model_spec=model_policy.build_codex_target(cfg),
                dsh_bin="/srv/bin/codex", role="reviewer")
        finally:
            codex_worker.execute = real_execute
        self.assertEqual(seen.get("codex_bin"), "/srv/bin/codex")

    def test_near_miss_caller_bin_falls_through(self):
        # "/srv/bin/codex-wrapper" stem is "codex-wrapper", not "codex":
        # only exact worker-named binaries are honored.
        from crewforeman_mcp import harness, model_policy
        cfg = {"dsh_bin": "/srv/bin/dsh", "codex_bin": "/srv/bin/codex"}
        seen = {}
        real_execute = codex_worker.execute

        def _capture(cfe, workspace, task, **kwargs):
            seen.update(kwargs)
            return dict(self._OK)

        codex_worker.execute = _capture
        try:
            harness._execute_once(
                cfg, "/srv/w", "hi",
                model_spec=model_policy.build_codex_target(cfg),
                dsh_bin="/srv/bin/codex-wrapper", role="reviewer")
        finally:
            codex_worker.execute = real_execute
        self.assertEqual(seen.get("codex_bin"), "/srv/bin/codex")


if __name__ == "__main__":
    unittest.main()
