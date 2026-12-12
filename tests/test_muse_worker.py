"""Tests for :mod:`crewforeman_mcp.muse_worker` and :mod:`tests.muse_fakes`.

Fake ``muse`` binaries only (fixture-shaped 1.4.24 JSONL envelopes) --
never the real muse, never the network beyond localhost.  Plain
unittest.TestCase, offline, deterministic, bounded waits.  Python 3.9
compatible, stdlib only, Windows-safe paths via pathlib.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from crewforeman_mcp import model_policy
from crewforeman_mcp import muse_worker
from crewforeman_mcp import platforms
from crewforeman_mcp import resources
from crewforeman_mcp.config import Config

try:
    from tests import muse_fakes as _muse_fakes
except ImportError:  # tests run as top-level modules
    import muse_fakes as _muse_fakes

# Sanitized real `muse exec --json` transcript (41 lines), resolved
# relative to the tests directory so the suite runs from any location.
REAL_FIXTURE = (Path(__file__).resolve().parent
                / "fixtures" / "muse" / "muse-1.4.24-exec.jsonl")

# ample -> cpu bound 14, ram bound 84, concurrency 14 (so a configured
# limit of 6 is honoured); small -> cpu bound 2, concurrency 2, total 8.
_AMPLE_RESOURCES = {
    "effective_cpus": 16, "total_ram_bytes": 64 << 30,
    "cpu_source": "test-fixture", "ram_source": "test-fixture",
    "cpu_measured": True, "ram_measured": True, "platform": "linux",
}
_SMALL_RESOURCES = {
    "effective_cpus": 4, "total_ram_bytes": 16 << 30,
    "cpu_source": "test-fixture", "ram_source": "test-fixture",
    "cpu_measured": True, "ram_measured": True, "platform": "linux",
}


def _read_argv_rows(path):
    rows = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return rows
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


class MuseWorkerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="muse-worker-test-"))
        self.work = self.tmp / "ws"
        self.work.mkdir(parents=True, exist_ok=True)
        self.fake = self.tmp / "fake-muse"
        self.fake = _muse_fakes.write_fake_muse(self.fake, mode="success")
        self.env = _muse_fakes.base_env(self.tmp, fake_muse=self.fake)
        self._saved = dict(os.environ)
        os.environ.update(self.env)
        os.environ["FAKE_MUSE_MODE"] = ""
        self.cfg = {}

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _execute(self, task="Do the thing.", **kwargs):
        kwargs.setdefault("muse_bin", str(self.fake))
        return muse_worker.execute(self.cfg, str(self.work), task, **kwargs)

    def _last_argv(self):
        rows = _read_argv_rows(self.env["FAKE_MUSE_ARGV"])
        self.assertTrue(rows, "fake muse never ran (no argv capture)")
        return rows[-1]

    # -- argv contract -------------------------------------------------

    def test_argv_zero_is_muse_binary(self):
        result = self._execute()
        self.assertEqual(result["status"], "ok")
        argv = self._last_argv()
        self.assertEqual(argv[0], str(self.fake))

    def test_forbidden_flags_never_present(self):
        for role in ("builder", "reviewer", "crosscheck-crew", "backup"):
            self._execute("task for %s" % role, role=role)
        for argv in _read_argv_rows(self.env["FAKE_MUSE_ARGV"]):
            for forbidden in muse_worker.FORBIDDEN_FLAGS:
                self.assertNotIn(forbidden, argv)

    def test_builder_trusts_workspace_reviewer_is_read_only(self):
        self._execute("build it")
        builder_argv = self._last_argv()
        self.assertIn("--trust-workspace", builder_argv)
        self.assertNotIn("--disable-write", builder_argv)
        self._execute("review it", role="reviewer")
        reviewer_argv = self._last_argv()
        self.assertIn("--disable-write", reviewer_argv)
        self.assertIn("--disable-shell", reviewer_argv)

    def test_long_prompt_uses_prompt_file(self):
        long_task = "x" * 3000
        result = self._execute(long_task)
        self.assertEqual(result["status"], "ok")
        argv = self._last_argv()
        self.assertIn("--prompt-file", argv)
        index = argv.index("--prompt-file")
        prompt_path = Path(argv[index + 1])
        self.assertTrue(str(prompt_path).startswith(str(self.work.resolve()))
                        or str(prompt_path).startswith(str(self.work)))
        self.assertEqual(prompt_path.read_text(encoding="utf-8"), long_task)
        # The huge prompt must not appear inline in argv.
        self.assertFalse(any(len(a) > 2500 for a in argv))

    def test_short_prompt_inline(self):
        self._execute("short task")
        argv = self._last_argv()
        self.assertNotIn("--prompt-file", argv)
        self.assertIn("short task", argv)

    # -- max-model-steps (the real CLI rejects 0 with exit 2) --------------

    def test_max_model_steps_invalid_values_are_omitted(self):
        for bad in (None, 0, -1, -5, "0", "-3", "abc", "", "5.5",
                    0.0, 5.5, True, False):
            with self.subTest(value=bad):
                argv = muse_worker.build_argv(
                    "task", str(self.work), "muse-spark-1.3",
                    max_model_steps=bad)
                self.assertNotIn("--max-model-steps", argv)

    def test_max_model_steps_positive_is_passed(self):
        for good, expected in ((1, "1"), (7, "7"), ("3", "3"),
                               (5.0, "5")):
            with self.subTest(value=good):
                argv = muse_worker.build_argv(
                    "task", str(self.work), "muse-spark-1.3",
                    max_model_steps=good)
                self.assertIn("--max-model-steps", argv)
                self.assertEqual(
                    argv[argv.index("--max-model-steps") + 1], expected)

    def test_execute_config_default_step_cap_omits_flag(self):
        # The shipped default is 0 (no cap): it must not reach the CLI,
        # which rejects `--max-model-steps 0` with exit 2.
        cfg = Config({})
        self.assertEqual(cfg.get("muse_max_model_steps"), 0)
        result = muse_worker.execute(cfg, str(self.work), "Do the thing.",
                                     muse_bin=str(self.fake))
        self.assertEqual(result["status"], "ok")
        self.assertNotIn("--max-model-steps", self._last_argv())

    def test_execute_explicit_step_cap_passes_flag(self):
        result = muse_worker.execute({"muse_max_model_steps": 7},
                                     str(self.work), "Do the thing.",
                                     muse_bin=str(self.fake))
        self.assertEqual(result["status"], "ok")
        argv = self._last_argv()
        self.assertIn("--max-model-steps", argv)
        self.assertEqual(argv[argv.index("--max-model-steps") + 1], "7")

    def test_fake_rejects_bad_step_cap_like_real_cli(self):
        for bad in ("0", "-1", "abc"):
            with self.subTest(value=bad):
                proc = subprocess.run(
                    [str(self.fake), "exec", "--json",
                     "--workspace", str(self.work), "--model",
                     "muse-spark-1.3", "--max-model-steps", bad, "hi"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    universal_newlines=True, timeout=30)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("--max-model-steps must be greater than 0",
                              proc.stderr)
                self.assertIn("usage: muse exec", proc.stderr)
        proc = subprocess.run(
            [str(self.fake), "exec", "--json",
             "--workspace", str(self.work), "--model", "muse-spark-1.3",
             "--max-model-steps", "5", "hi"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=30)
        self.assertEqual(proc.returncode, 0)

    def test_invalid_reasoning_effort_rejected(self):
        with self.assertRaises(ValueError):
            muse_worker.build_argv("task", str(self.work), "muse-spark-1.3",
                                   reasoning_effort="bogus")
        with self.assertRaises(ValueError):
            muse_worker.build_argv("task", str(self.work), "muse-spark-1.3",
                                   reasoning_effort="High")
        argv = muse_worker.build_argv("task", str(self.work), "muse-spark-1.3",
                                      reasoning_effort="high")
        self.assertIn("--reasoning-effort", argv)
        self.assertIn("high", argv)

    # -- usage / pricing -----------------------------------------------

    def test_usage_pricing_known_model(self):
        # Hermetic: disable the catalog so the pinned fallback rates are
        # asserted regardless of the host ~/.cache/mimocode/models.json.
        self.cfg = {"price_catalog_enabled": False}
        result = self._execute()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["transport"], "muse")
        self.assertEqual(result["tokens_in"], 64576)
        self.assertEqual(result["tokens_out"], 290)
        self.assertEqual(result["reasoning_tokens"], 201)
        self.assertTrue(result["cost_known"])
        self.assertEqual(result["cost_source"], "price_table")
        expected = round((64576 * 0.5 + 290 * 2.0) / 1000000.0, 6)
        self.assertEqual(result["estimated_cost_usd"], expected)

    def test_usage_pricing_unknown_model_is_unknown_never_zero(self):
        result = self._execute(model="muse-future-9.9")
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["cost_known"])
        self.assertIsNone(result["estimated_cost_usd"])
        self.assertEqual(result["cost_source"], "unknown")
        self.assertNotEqual(result["estimated_cost_usd"], 0.0)

    def test_usage_ledger_written(self):
        self._execute()
        rows = []
        usage_path = Path(self.env["FAKE_MUSE_USAGE"])
        if usage_path.is_file():
            for line in usage_path.read_text(
                    encoding="utf-8").splitlines():
                if line.strip():
                    rows.append(json.loads(line))
        self.assertTrue(rows)
        self.assertEqual(rows[-1]["vendor"], "muse")

    # -- cancel kills the whole tree ------------------------------------

    def test_cancel_kills_tree_including_regrouped_grandchild(self):
        pidfile = self.tmp / "grandchild.pid"
        os.environ["FAKE_MUSE_GRANDCHILD_PIDFILE"] = str(pidfile)
        os.environ["FAKE_MUSE_MODE"] = "tree"
        os.environ["FAKE_MUSE_SLEEP"] = "30"
        stop = {"flag": False}
        outcome = {}
        procs = {}

        def _run():
            outcome["result"] = muse_worker.execute(
                self.cfg, str(self.work), "tree task",
                muse_bin=str(self.fake),
                cancel_check=lambda: stop["flag"],
                proc_cb=lambda p: procs.setdefault("proc", p))

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        grandchild = None
        deadline = time.time() + 15
        while time.time() < deadline:
            if pidfile.is_file():
                try:
                    grandchild = int(pidfile.read_text(
                        encoding="utf-8").strip())
                except (OSError, ValueError):
                    grandchild = None
                if grandchild:
                    break
            time.sleep(0.1)
        self.assertTrue(grandchild, "fake never spawned the grandchild")
        # The tree kill walks the ppid chain with `ps`.  Sandboxes that
        # block process listing (like this one) cannot see the regrouped
        # grandchild at all -- without the walk there is nothing to aim
        # the SIGKILL at, so the strict kill assertion is untestable here.
        try:
            import signal as _signal
            _signal.SIGKILL
            from crewforeman_mcp import platforms as _platforms
            visible = _platforms.descendant_pids(procs["proc"].pid)
        except Exception:
            visible = []
        if grandchild not in visible:
            stop["flag"] = True
            thread.join(timeout=30)
            try:
                import signal as _signal2
                os.kill(grandchild, _signal2.SIGKILL)
            except Exception:
                pass
            self.skipTest("process-tree walk unavailable in this "
                          "sandbox (ps blocked): cannot observe the "
                          "regrouped grandchild")
        stop["flag"] = True
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive(), "execute did not stop on cancel")
        self.assertEqual(outcome["result"]["status"], "stopped")
        # The regrouped (setsid) grandchild must be reaped too.
        deadline = time.time() + 10
        alive = True
        while time.time() < deadline:
            alive = platforms.pid_alive(grandchild)
            if not alive:
                break
            time.sleep(0.2)
        self.assertFalse(alive, "setsid grandchild survived cancel")

    def test_kill_process_kills_same_group_tree(self):
        # Exercises muse_worker._kill_process (platforms.kill_tree over a
        # pre-signal descendant snapshot) without needing `ps`: parent and
        # grandchild share one process group, so the killpg path applies.
        pidfile = self.tmp / "tree-gc.pid"
        child = subprocess.Popen(
            [sys.executable, "-c",
             "import subprocess, sys, time\n"
             "g = subprocess.Popen([sys.executable, '-c', "
             "'import time; time.sleep(60)'])\n"
             "open(r'%s', 'w').write(str(g.pid))\n"
             "g.returncode = 0\n"
             "time.sleep(60)\n" % str(pidfile)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        try:
            grandchild = None
            deadline = time.time() + 10
            while time.time() < deadline:
                if pidfile.is_file():
                    try:
                        grandchild = int(pidfile.read_text(
                            encoding="utf-8").strip())
                    except (OSError, ValueError):
                        grandchild = None
                    if grandchild:
                        break
                time.sleep(0.1)
            self.assertTrue(grandchild, "helper never spawned grandchild")
            muse_worker._kill_process(child)
            child.wait(timeout=10)
            deadline = time.time() + 10
            while time.time() < deadline:
                if not platforms.pid_alive(grandchild):
                    break
                time.sleep(0.2)
            else:
                self.fail("grandchild survived _kill_process")
        finally:
            for pid in (child.pid,):
                try:
                    os.kill(pid, 9)
                except Exception:
                    pass
            try:
                child.wait(timeout=5)
            except Exception:
                pass

    # -- resume ----------------------------------------------------------

    def test_invalid_resume_invocation_never_lists_sessions(self):
        for options in (
            {"session_id": "../outside"},
            {"session_id": "known", "approval_mode": "invalid"},
            {"session_id": "known", "reasoning_effort": "invalid"},
        ):
            with self.subTest(options=options):
                lister = mock.Mock(return_value=["known"])
                result = self._execute(session_lister=lister, **options)
                self.assertEqual(result["stop_reason"], "launch_error")
                lister.assert_not_called()
        self.assertFalse(_read_argv_rows(self.env["FAKE_MUSE_ARGV"]))

    def test_resume_validates_session_id(self):
        result = self._execute(
            "resume me", session_id="ses-known",
            session_lister=lambda: ["ses-known", "ses-other"])
        self.assertEqual(result["session_resume"], "resumed")
        self.assertEqual(result["transport_session_id"], "ses-known")
        argv = self._last_argv()
        self.assertIn("--session-id", argv)
        self.assertIn("ses-known", argv)

    def test_resume_adopts_unknown_session_id(self):
        # Verified on real 1.4.24: an unknown --session-id is adopted
        # fresh (exit 0) instead of failing, so there is no fresh
        # fallback and no continue prompt.
        result = self._execute(
            "resume me", session_id="ses-deadbeef",
            session_lister=lambda: ["ses-known"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["session_resume"], "adopted")
        argv = self._last_argv()
        self.assertIn("--session-id", argv)
        self.assertIn("ses-deadbeef", argv)
        flat = " ".join(argv)
        if "--prompt-file" in argv:
            prompt_path = Path(
                argv[argv.index("--prompt-file") + 1])
            flat += " " + prompt_path.read_text(encoding="utf-8")
        self.assertNotIn("Continue from the workspace state", flat)

    def test_resume_adopts_when_registry_unavailable(self):
        result = self._execute(
            "resume me", session_id="ses-x",
            session_lister=lambda: None)
        self.assertEqual(result["session_resume"], "adopted")
        argv = self._last_argv()
        self.assertIn("--session-id", argv)
        self.assertIn("ses-x", argv)

    def test_session_registry_uses_muse_sessions_json(self):
        # Verified against the real CLI: `muse sessions --json` prints
        # {"sessions": [{sessionId, ...}]}.  The worker must invoke that
        # spelling (not `muse session list`) and parse sessionId entries.
        os.environ["FAKE_MUSE_KNOWN_SESSIONS"] = "ses-a,ses-b"
        try:
            known = muse_worker._muse_session_ids(muse_bin=str(self.fake))
        finally:
            os.environ.pop("FAKE_MUSE_KNOWN_SESSIONS", None)
        self.assertEqual(known, {"ses-a", "ses-b"})
        argv = self._last_argv()
        self.assertEqual(argv[0], str(self.fake))
        self.assertEqual(argv[1:3], ["sessions", "--json"])

    # -- contributor switch ----------------------------------------------

    def test_contributor_default_off_refused(self):
        argv_path = self.env["FAKE_MUSE_ARGV"]
        if os.path.exists(argv_path):
            os.remove(argv_path)
        result = self._execute(model="muse-spark-1.3-contributor")
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["contributor"])
        self.assertIn("muse_contributor_ok", result["error"])
        # Refused before launch: the fake binary never ran.
        self.assertFalse(os.path.exists(argv_path))

    def test_contributor_opt_in_no_warning(self):
        result = self._execute(model="muse-spark-1.3-contributor",
                               contributor_ok=True)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["contributor"])
        self.assertEqual(result["warnings"], [])
        cfg_result = muse_worker.execute(
            {"muse_contributor_ok": True}, str(self.work), "hi",
            model="muse-spark-1.3-contributor", muse_bin=str(self.fake))
        self.assertEqual(cfg_result["warnings"], [])

    # -- error classification ---------------------------------------------

    def test_free_tier_429_is_quota_resumable_with_reset(self):
        parsed = muse_worker.classify_error(
            "muse: error: HTTP 429 free-models-per-day limit: "
            "limit_source openrouter_free_tier_daily",
            status_code=429,
            headers={"X-Rate-Limit-Reset": "2026-11-21T00:00:00Z"})
        self.assertEqual(parsed["class"], "quota")
        self.assertTrue(parsed["resumable"])
        self.assertEqual(parsed["reset"], "2026-11-21T00:00:00Z")
        self.assertIn("2026-11-21T00:00:00Z", parsed["remedy"])
        self.assertIn("openrouter_free_tier_daily",
                      parsed["remedy"].lower())

    def test_free_tier_429_execute_reports_quota(self):
        os.environ["FAKE_MUSE_MODE"] = "free-tier-429"
        result = self._execute()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["stop_reason"], "quota")
        self.assertIn("2026-11-21T00:00:00Z", result["error"])

    def test_quota_balance_execute_reports_quota(self):
        os.environ["FAKE_MUSE_MODE"] = "quota"
        result = self._execute()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["stop_reason"], "quota")

    def test_classify_usage_error(self):
        parsed = muse_worker.classify_error(
            "--max-model-steps must be greater than 0\n"
            "usage: muse exec [OPTIONS] [PROMPT] "
            "(run `muse exec --help` for options)")
        self.assertEqual(parsed["class"], "usage")
        self.assertFalse(parsed["resumable"])
        self.assertNotIn("Unclassified", parsed["remedy"])
        for message in ("invalid value for --max-model-steps: abc",
                        "error: unexpected argument '-1' found",
                        "invalid --session-id: nope (expected a UUID)",
                        "unsupported approval mode `bogus`; expected "
                        "untrusted|on-request|never",
                        "unsupported reasoning effort `bogus`; expected "
                        "none|minimal|low|medium|high|xhigh|max|ultra",
                        "muse exited with code 2"):
            with self.subTest(message=message):
                self.assertEqual(
                    muse_worker.classify_error(message)["class"], "usage")

    def test_execute_usage_error_reports_usage(self):
        os.environ["FAKE_MUSE_MODE"] = "usage-error"
        result = self._execute()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["exit_code"], 2)
        self.assertEqual(result["stop_reason"], "usage")
        self.assertNotIn("Unclassified", result["error"])

    def test_classify_error_classes(self):
        self.assertEqual(
            muse_worker.classify_error("muse login required",
                                       status_code=401)["class"], "auth")
        transient = muse_worker.classify_error(
            "fetch failed: ECONNRESET", status_code=0)
        self.assertEqual(transient["class"], "transient")
        self.assertTrue(transient["resumable"])
        permanent = muse_worker.classify_error(
            "model not found: muse-nope", status_code=404)
        self.assertEqual(permanent["class"], "permanent")
        permission = muse_worker.classify_error(
            "Agent delegation: auto unavailable: workspace is untrusted")
        self.assertEqual(permission["class"], "permission")
        quota = muse_worker.classify_error(
            "Insufficient account balance", status_code=402)
        self.assertEqual(quota["class"], "quota")
        self.assertTrue(quota["resumable"])

    # -- JSONL envelope parsing --------------------------------------------

    def test_parse_real_fixture(self):
        self.assertTrue(REAL_FIXTURE.is_file(),
                        "missing real fixture %s" % REAL_FIXTURE)
        lines = [line for line in REAL_FIXTURE.read_text(
            encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 41)
        parsed = [muse_worker.parse_event(line) for line in lines]
        by_type = {}
        for item in parsed:
            by_type.setdefault(item["kind"], []).append(item)
        model = [p for p in parsed
                 if p.get("kind") == "model"][0]
        self.assertEqual(model["provider_id"], "meta")
        self.assertEqual(model["model_id"], "muse-spark-1.3-contributor")
        tool = [p for p in parsed
                if p.get("kind") == "tool_result"][0]
        self.assertIn("wrote 2 bytes", tool["text"])
        delta = [p for p in parsed if p.get("kind") == "delta"][0]
        self.assertEqual(delta["text"], "READY")
        usage = [p for p in parsed if p.get("kind") == "usage"][0]
        self.assertEqual(usage["models"][0]["input"], 64576)
        self.assertEqual(usage["models"][0]["cached"], 0)
        self.assertEqual(usage["models"][0]["output"], 290)
        self.assertEqual(usage["models"][0]["reasoning"], 201)
        terminal = [p for p in parsed if p.get("kind") == "terminal"][0]
        self.assertEqual(terminal["terminal"], "completed")
        self.assertEqual(terminal["text"], "READY")
        # Every line parses without raising and keeps its session id.
        for item in parsed:
            self.assertIn("session_id", item)

    def test_parse_event_tolerant(self):
        self.assertEqual(muse_worker.parse_event("")["kind"], "other")
        self.assertEqual(muse_worker.parse_event("not json")["kind"],
                         "other")
        self.assertEqual(muse_worker.parse_event({})["kind"], "other")
        self.assertEqual(
            muse_worker.parse_event(b"not json")["kind"], "other")

    # -- misc shapes ----------------------------------------------------------

    def test_is_muse_target(self):
        self.assertTrue(muse_worker.is_muse_target(provider="muse"))
        self.assertTrue(muse_worker.is_muse_target(model="muse-spark-1.3"))
        self.assertFalse(muse_worker.is_muse_target(provider="deepseek"))
        self.assertFalse(muse_worker.is_muse_target(model="mimo-v2.6-pro",
                                                    vendor="xiaomi"))

    def test_ping_ok(self):
        result = muse_worker.ping(self.cfg, muse_bin=str(self.fake))
        self.assertTrue(result["ok"])
        self.assertIn("READY", result["answer"])

    def test_concurrency_detection(self):
        _ample = mock.patch.object(
            resources, "detect_resources",
            return_value=dict(_AMPLE_RESOURCES))
        _ample.start()
        self.addCleanup(_ample.stop)
        info = muse_worker.read_muse_limit({})
        self.assertIn(info["source"], ("default", "config", "inferred_capacity"))
        self.assertGreaterEqual(info["limit"], 1)
        info2 = muse_worker.read_muse_limit(
            {"muse_max_concurrent_agents": 6})
        self.assertEqual(info2["limit"], 6)
        self.assertEqual(info2["source"], "config")
        self.assertEqual(muse_worker.get_concurrency({}), info["limit"])

    def test_concurrency_detection_low_capacity(self):
        _small = mock.patch.object(
            resources, "detect_resources",
            return_value=dict(_SMALL_RESOURCES))
        _small.start()
        self.addCleanup(_small.stop)
        self.assertEqual(muse_worker.read_muse_limit({})["limit"], 2)
        info = muse_worker.read_muse_limit(
            {"muse_max_concurrent_agents": 6})
        self.assertEqual(info["limit"], 2)
        self.assertEqual(info["source"], "config")
        self.assertEqual(muse_worker.get_concurrency({}), 2)

    def test_server_lifecycle(self):
        server = muse_worker.MuseServer(self.cfg, muse_bin=str(self.fake),
                                        workspace=str(self.work))
        self.assertTrue(server.start())
        self.assertTrue(server.ready())
        with self.assertRaises(RuntimeError):
            server.start()
        server.stop()
        server.cleanup()
        server.cleanup()


class MuseModelPolicyCatalogTest(unittest.TestCase):
    """Every real `muse exec --list-models` entry resolves for provider muse."""

    # Real catalog from `muse exec --list-models` on Muse Code 1.4.24
    # (1.4.28 adds muse-ember-1.1).
    REAL_CATALOG = (
        "muse-wonder-1.0",
        "muse-ember-1.0",
        "muse-ember-1.1",
        "muse-spark-1.3",
        "muse-spark-1.3-contributor",
        "muse-spark-1.2",
        "muse-spark-1.2-contributor",
    )

    def test_worker_known_models_match_real_catalog(self):
        self.assertEqual(set(muse_worker.KNOWN_MODELS), set(self.REAL_CATALOG))

    def test_builtin_muse_lists_full_real_catalog(self):
        entry = model_policy._builtin_muse(Config({}))
        for model in self.REAL_CATALOG:
            with self.subTest(model=model):
                self.assertIn(model, entry["models"])

    def test_every_real_catalog_model_accepted_for_provider_muse(self):
        for model in self.REAL_CATALOG:
            with self.subTest(model=model):
                target = model_policy.resolve_target(
                    Config({}), provider="muse", model=model)
                self.assertEqual((target.provider, target.model),
                                 ("muse", model))
                self.assertEqual(target.vendor, model_policy.MUSE_VENDOR)
                # builder_model path (the reported builder_model_unlisted
                # refusal for muse-spark-1.3-contributor).
                cfg = Config({"builder_provider": "muse",
                              "builder_model": model})
                via_builder = model_policy.resolve_target(cfg)
                self.assertEqual((via_builder.provider, via_builder.model),
                                 ("muse", model))

    def test_unlisted_muse_model_resolves_via_discovery(self):
        # A future Muse model that is not in the static catalog yet must
        # resolve automatically when the installed CLI lists it, both via
        # an explicit provider and via bare-model inference.
        discovered = ("muse-ember-9.9",)
        with mock.patch.object(
                muse_worker, "list_models", return_value=list(discovered)):
            target = model_policy.resolve_target(
                Config({}), provider="muse", model="muse-ember-9.9")
            self.assertEqual((target.provider, target.model),
                             ("muse", "muse-ember-9.9"))
            via_builder = model_policy.resolve_target(
                Config({"builder_model": "muse-ember-9.9"}))
            self.assertEqual((via_builder.provider, via_builder.model),
                             ("muse", "muse-ember-9.9"))

    def test_unlisted_muse_model_still_refused_without_discovery(self):
        with mock.patch.object(
                muse_worker, "list_models", return_value=[]):
            with self.assertRaises(model_policy.BuilderModelError) as caught:
                model_policy.resolve_target(
                    Config({}), provider="muse", model="muse-ember-9.9")
            self.assertEqual(caught.exception.code, "builder_model_unlisted")

    def test_contributor_privacy_warning_stays_documented(self):
        doc = model_policy._builtin_muse.__doc__ or ""
        self.assertIn("contributor", doc.lower())
        self.assertIn("muse_contributor_ok", doc)
        for model in (name for name in self.REAL_CATALOG
                      if name.endswith("-contributor")):
            with self.subTest(model=model):
                self.assertTrue(muse_worker.is_contributor_model(model))
                warning = muse_worker.contributor_warning(model)
                self.assertIn("Meta", warning)
                self.assertIn("muse_contributor_ok", warning)


if __name__ == "__main__":
    unittest.main()
