"""R4a Codex: git-check enforcement + stdin DEVNULL regression tests.

Covers reviewer item 9 (``--skip-git-repo-check`` for non-git workspaces,
fake enforces the real git check) and brief P (``codex exec`` hangs on
open stdin: the worker runs with stdin=DEVNULL plus a timeout).

Worker-level tests adapt to the checkout layout (a tmp workspace may or
may not sit inside a git repo depending on TMPDIR): they assert the argv
flag matches the same ``_workspace_in_git`` predicate the worker uses,
and that worker and fake always agree so the run succeeds.  The fake's
enforcement itself is pinned absolutely with a synthetic ``/srv``
workspace (never inside a git checkout) and a tmp workspace holding a
bare ``.git`` dir (inside a checkout without needing a real `git`).

No real vendor calls: all runs go through ``tests.codex_fakes``.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from crewforeman_mcp import codex_worker
from tests import codex_fakes

# Synthetic workspace path: never exists, never inside a git checkout
# (walk-up from /srv reaches / with no .git on any normal machine).
NON_GIT_WS = "/srv/fake-non-git-workspace"


def _read_argv_lists(path):
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle.read().splitlines()
                if line.strip()]


class CodexGitAndStdinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="r4a-codex-")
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

    def test_cancel_after_spawn_callback_reaps_worker_never_signals_pid(self):
        def reap(proc):
            proc.wait(timeout=10)

        with mock.patch.object(codex_worker, "_platforms") as platforms:
            result = codex_worker.execute(
                {}, self.ws, "Review", codex_bin=self.fake, role="reviewer",
                proc_cb=reap, cancel_check=lambda: True)
        self.assertEqual(result["stop_reason"], "cancelled")
        platforms.descendant_pids.assert_not_called()
        platforms.kill_tree.assert_not_called()
        platforms.terminate_tree.assert_not_called()

    def test_execute_flag_matches_workspace_git_state(self):
        # The worker must add --skip-git-repo-check exactly when the
        # workspace is outside git; the fake enforces the same lookup,
        # so worker and fake always agree and the run succeeds.
        in_git = codex_worker._workspace_in_git(self.ws)
        res = codex_worker.execute({}, self.ws, "Review add()",
                                   codex_bin=self.fake, role="reviewer")
        self.assertEqual(res["status"], "ok", res.get("error"))
        argv = self._exec_argv()
        if in_git:
            self.assertNotIn("--skip-git-repo-check", argv)
        else:
            self.assertIn("--skip-git-repo-check", argv)
        # Either way the read-only review stays read-only.
        sandbox_idx = argv.index("--sandbox")
        self.assertEqual(argv[sandbox_idx + 1], "read-only")
        for flag in codex_worker.FORBIDDEN_FLAGS:
            self.assertNotIn(flag, argv)

    def test_fake_enforces_git_check_directly(self):
        env = dict(os.environ)
        env.pop("FAKE_CODEX_ARGV", None)

        def _run(extra):
            return subprocess.run(
                [self.fake, "exec", "--json", "--sandbox", "read-only"]
                + extra + ["--cd", NON_GIT_WS, "Review"],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
                timeout=60, env=env)

        # Old-style argv without the flag fails outside git.
        proc = _run([])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--skip-git-repo-check", proc.stderr)
        # With the flag the same workspace succeeds.
        proc = _run(["--skip-git-repo-check"])
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
        # Inside a git checkout no flag is needed (bare .git suffices;
        # no real `git` binary required).
        git_ws = os.path.join(self.tmp.name, "git-ws")
        os.mkdir(git_ws)
        os.mkdir(os.path.join(git_ws, ".git"))
        self.assertTrue(codex_worker._workspace_in_git(git_ws))
        proc = subprocess.run(
            [self.fake, "exec", "--json", "--sandbox", "read-only",
             "--cd", git_ws, "Review"],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            timeout=60, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])

    def test_open_stdin_pipe_does_not_hang_worker(self):
        # Isolate stdin from the git check: a bare `.git` dir is enough
        # for both the worker's and the fake's walk-up lookup (no real
        # `git` binary needed), so this run passes the git gate with or
        # without the flag and only the stdin behaviour is exercised.
        os.mkdir(os.path.join(self.ws, ".git"))
        reader, writer = os.pipe()
        saved_fd0 = os.dup(0)
        os.dup2(reader, 0)
        try:
            res = codex_worker.execute(
                {}, self.ws, "Review add()", codex_bin=self.fake,
                role="reviewer", timeout=10)
        finally:
            os.dup2(saved_fd0, 0)
            os.close(saved_fd0)
            os.close(reader)
            os.close(writer)
        # Old code inherits the open pipe: the fake blocks on stdin and
        # the run only ends via the timeout.  New code passes
        # stdin=DEVNULL, so the fake reads EOF at once and answers.
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertIn("7/10", res["answer"])

    def test_ping_fresh_dir_flag_matches_git_state(self):
        # ping() probes from a fresh tmp dir (the exact READY helper from
        # the report): the flag must match that dir's git state, and the
        # probe stays read-only.
        res = codex_worker.ping({}, codex_bin=self.fake)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertIn("READY", res["answer"])
        argv = self._exec_argv()
        # The flag must match the fresh ping dir's own git state (the
        # reported bug was the missing flag in a non-git dir).
        ping_dir = argv[argv.index("--cd") + 1]
        if codex_worker._workspace_in_git(ping_dir):
            self.assertNotIn("--skip-git-repo-check", argv)
        else:
            self.assertIn("--skip-git-repo-check", argv)
        sandbox_idx = argv.index("--sandbox")
        self.assertEqual(argv[sandbox_idx + 1], "read-only")


if __name__ == "__main__":
    unittest.main()
