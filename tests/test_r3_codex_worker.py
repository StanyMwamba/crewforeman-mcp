"""W2-C: execute-level integration tests for the LANDED codex worker.

Drives the real ``crewforeman_mcp.codex_worker`` module against the
``tests.codex_fakes`` fake ``codex`` CLI: argv shape, JSONL events ->
usage tokens + score + defects + fixes, subscription cost + real header
path, login-error mapping, cancel tree-kill, session fallback, ping.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from crewforeman_mcp import codex_worker
from tests import codex_fakes


def _read_argv_lists(path):
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle.read().splitlines()
                if line.strip()]


class CodexWorkerIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="w2c-codex-")
        self.addCleanup(self.tmp.cleanup)
        self.ws = os.path.join(self.tmp.name, "ws")
        os.mkdir(self.ws)
        self.fake = codex_fakes.write_fake_codex(
            os.path.join(self.tmp.name, "codex"))
        self.argv_file = os.path.join(self.tmp.name, "argv.jsonl")
        self._old_env = {}
        for key, value in (("FAKE_CODEX_MODE", "success"),
                           ("FAKE_CODEX_ARGV", self.argv_file)):
            self._old_env[key] = os.environ.get(key)
            os.environ[key] = value
        self._old_sleep = os.environ.pop("FAKE_CODEX_SLEEP", None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if self._old_sleep is None:
            os.environ.pop("FAKE_CODEX_SLEEP", None)
        else:
            os.environ["FAKE_CODEX_SLEEP"] = self._old_sleep

    def _exec_argv(self):
        recorded = (_read_argv_lists(self.argv_file)
                    if os.path.exists(self.argv_file) else [])
        for argv in recorded:
            if len(argv) > 1 and argv[1] == "exec":
                return argv
        self.fail("no `exec` argv recorded")

    def test_build_argv_default_omits_model(self):
        argv = codex_worker.build_argv("brief", "/srv/ws", model="",
                                      codex_bin="/srv/bin/codex")
        self.assertEqual(argv, ["/srv/bin/codex", "exec", "--json",
                                "-c", "analytics.enabled=false",
                                "-c", 'otel.exporter="none"',
                                "-c", 'otel.trace_exporter="none"',
                                "-c", 'otel.metrics_exporter="none"',
                                "--sandbox", "read-only",
                                "--skip-git-repo-check",
                                "--cd", "/srv/ws", "brief"])
        self.assertNotIn("-m", argv)
        argv_none = codex_worker.build_argv("b", "/srv/ws", model=None)
        self.assertNotIn("-m", argv_none)
        for flag in codex_worker.FORBIDDEN_FLAGS:
            self.assertNotIn(flag, argv)

    def test_build_argv_skip_git_flag_explicit_override(self):
        auto = codex_worker.build_argv("b", "/srv/ws")
        self.assertIn("--skip-git-repo-check", auto)
        forced_off = codex_worker.build_argv(
            "b", "/srv/ws", skip_git_repo_check=False)
        self.assertNotIn("--skip-git-repo-check", forced_off)
        forced_on = codex_worker.build_argv(
            "b", "/srv/ws", skip_git_repo_check=True)
        self.assertIn("--skip-git-repo-check", forced_on)

    def test_build_argv_telemetry_flag_always_present(self):
        for argv in (codex_worker.build_argv("b", "/srv/ws"),
                     codex_worker.build_argv("b", "/srv/ws",
                                            skip_git_repo_check=False)):
            idx = argv.index("-c")
            self.assertEqual(argv[idx + 1], "analytics.enabled=false")

    def test_build_argv_with_model_adds_m(self):
        argv = codex_worker.build_argv("b", "/srv/ws", model="gpt-5-codex")
        idx = argv.index("-m")
        self.assertEqual(argv[idx + 1], "gpt-5-codex")

    def test_execute_argv_shape_default(self):
        # Default role is the builder: workspace-write so it can write.
        codex_worker.execute({}, self.ws, "Build it",
                             codex_bin=self.fake)
        argv = self._exec_argv()
        self.assertEqual(argv[0], self.fake)
        self.assertEqual(argv[1:13],
                         ["exec", "--json", "-c", "analytics.enabled=false",
                          "-c", 'otel.exporter="none"',
                          "-c", 'otel.trace_exporter="none"',
                          "-c", 'otel.metrics_exporter="none"',
                          "--sandbox", "workspace-write"])
        # The git flag follows the workspace's own git state (tmp may
        # sit inside a checkout when TMPDIR is redirected there).
        self.assertEqual("--skip-git-repo-check" in argv,
                         not codex_worker._workspace_in_git(self.ws))
        self.assertIn("--cd", argv)
        self.assertEqual(os.path.realpath(argv[argv.index("--cd") + 1]),
                         os.path.realpath(self.ws))
        self.assertEqual(argv[-1], "Build it")
        self.assertNotIn("-m", argv)
        self.assertNotIn("--full-auto", argv)
        for flag in codex_worker.FORBIDDEN_FLAGS:
            self.assertNotIn(flag, argv)

    def test_execute_argv_reviewer_is_read_only(self):
        codex_worker.execute({}, self.ws, "Review brief",
                             codex_bin=self.fake, role="reviewer")
        argv = self._exec_argv()
        sandbox_idx = argv.index("--sandbox")
        self.assertEqual(argv[sandbox_idx + 1], "read-only")
        # The git flag authorises non-git workspaces; it must never
        # weaken the read-only sandbox or add bypass flags.
        self.assertEqual("--skip-git-repo-check" in argv,
                         not codex_worker._workspace_in_git(self.ws))
        for flag in codex_worker.FORBIDDEN_FLAGS:
            self.assertNotIn(flag, argv)

    def test_read_only_builder_preserves_policy_and_reports_it(self):
        result = codex_worker.execute({}, self.ws, "Inspect files",
                                      requested_sandbox="read-only", codex_bin=self.fake)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sandbox"], "read-only")
        argv = next(a for a in _read_argv_lists(self.argv_file) if "exec" in a)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")

    def test_build_argv_sandbox_knob(self):
        argv = codex_worker.build_argv("b", "/srv/ws",
                                      sandbox="workspace-write")
        sandbox_idx = argv.index("--sandbox")
        self.assertEqual(argv[sandbox_idx:sandbox_idx + 2],
                         ["--sandbox", "workspace-write"])
        with self.assertRaises(AssertionError):
            codex_worker.build_argv("b", "/srv/ws",
                                   sandbox="danger-full-access")

    def test_execute_argv_with_model_adds_m(self):
        codex_worker.execute({}, self.ws, "Review", model="gpt-5-codex",
                             codex_bin=self.fake)
        argv = self._exec_argv()
        idx = argv.index("-m")
        self.assertEqual(argv[idx + 1], "gpt-5-codex")

    def test_execute_ok_usage_score_defects_fixes(self):
        res = codex_worker.execute({}, self.ws, "Review add()",
                                   codex_bin=self.fake, role="reviewer")
        usage = codex_fakes.USAGE
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["tokens_in"], usage["input_tokens"])
        self.assertEqual(res["cache_read_tokens"],
                         usage["cached_input_tokens"])
        self.assertEqual(res["cache_write_tokens"],
                         usage["cache_write_input_tokens"])
        self.assertEqual(res["tokens_out"], usage["output_tokens"])
        self.assertEqual(res["reasoning_tokens"],
                         usage["reasoning_output_tokens"])
        self.assertEqual(res["total_tokens"], sum(usage.values()))
        self.assertEqual(res["score"], 7.0)
        self.assertEqual(len(res["blocking_defects"]), 2)
        self.assertTrue(any("a - b" in defect
                            for defect in res["blocking_defects"]))
        self.assertEqual(len(res["fixes"]), 2)
        self.assertEqual(res["thread_id"], codex_fakes.FAKE_THREAD_ID)
        self.assertEqual(res["transport"], "codex")
        self.assertEqual(res["sandbox"], "read-only")
        self.assertEqual(res["provider_id"], "codex")
        self.assertGreater(res["events"], 0)
        self.assertIn("7/10", res["answer"])

    def test_subscription_cost_and_real_header(self):
        res = codex_worker.execute({}, self.ws, "Review",
                                   codex_bin=self.fake)
        # Subscription billing: the literal string, never numeric 0.
        self.assertEqual(res["estimated_cost_usd"], "subscription")
        self.assertEqual(res["cost_source"], "subscription")
        self.assertTrue(res["cost_known"])
        self.assertEqual(res["usage"]["cost_source"], "subscription")
        self.assertEqual(res["usage"]["estimated_cost_usd"], "subscription")
        from crewforeman_mcp import harness
        header = harness._result_cost_header(res)
        self.assertIn("cost: subscription", header)
        import inspect
        self.assertIn("_result_cost_header",
                      inspect.getsource(harness._result_text))

    def test_not_logged_in_maps_to_login_error(self):
        os.environ["FAKE_CODEX_MODE"] = "not-logged-in"
        res = codex_worker.execute({}, self.ws, "Review",
                                   codex_bin=self.fake)
        self.assertEqual(res["status"], "error")
        self.assertTrue(res["error"].startswith(
            "codex not logged in; run `codex login`"))

    def test_cancel_kills_tree(self):
        os.environ["FAKE_CODEX_MODE"] = "slow"
        os.environ["FAKE_CODEX_SLEEP"] = "30"
        procs = []
        res = codex_worker.execute(
            {}, self.ws, "slow review", codex_bin=self.fake,
            cancel_check=lambda: True, proc_cb=procs.append)
        self.assertEqual(res["status"], "cancelled")
        self.assertEqual(res["stop_reason"], "cancelled")
        self.assertEqual(len(procs), 1)
        self.assertIsNotNone(procs[0].poll())

    def test_session_id_falls_back_with_continue_prompt(self):
        res = codex_worker.execute({}, self.ws, "Review the diff",
                                   codex_bin=self.fake,
                                   session_id="ses-abc")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["session_resume"], "fallback")
        argv = self._exec_argv()
        self.assertTrue(argv[-1].startswith(
            codex_worker.RESUME_FALLBACK_PROMPT))
        self.assertIn("Review the diff", argv[-1])
        resumed = codex_worker.resume({}, self.ws, "Again",
                                      session_id="ses-xyz",
                                      codex_bin=self.fake)
        self.assertEqual(resumed["session_resume"], "fallback")

    def test_output_file_content_preferred(self):
        out = os.path.join(self.tmp.name, "final.md")
        res = codex_worker.execute({}, self.ws, "Review",
                                   codex_bin=self.fake,
                                   output_file=out)
        self.assertEqual(res["status"], "ok")
        with open(out, encoding="utf-8") as handle:
            self.assertEqual(res["answer"], handle.read().strip())
        self.assertIn("-o", self._exec_argv())

    def test_ping_ready_ok(self):
        res = codex_worker.ping({}, codex_bin=self.fake)
        self.assertTrue(res["ok"])
        self.assertIn("READY", res["answer"])

    def test_target_and_login_helpers(self):
        self.assertTrue(codex_worker.is_codex_target(provider="codex"))
        self.assertTrue(codex_worker.is_codex_target(model="gpt-5-codex"))
        self.assertFalse(codex_worker.is_codex_target(
            provider="deepseek", model="deepseek-chat"))
        self.assertTrue(codex_worker.is_login_error(
            "Error: not logged in"))
        self.assertIn("codex login",
                      codex_worker.login_error_message("nope"))


if __name__ == "__main__":
    unittest.main()
