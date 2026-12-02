"""Round 4a Muse tests: reviewer/probe read-only enforcement + resume flow.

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
import unittest
import uuid
from pathlib import Path

from crewforeman_mcp import muse_worker
from crewforeman_mcp.config import Config

try:
    from tests import muse_fakes as _muse_fakes
except ImportError:  # tests run as top-level modules
    import muse_fakes as _muse_fakes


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


class MuseReadOnlyEnforcementTest(unittest.TestCase):
    """Reviewer/probe runs stay read-only under production defaults.

    The production config ships ``muse_disable_write: False`` and
    ``muse_disable_shell: False``; those defaults must not suppress the
    restriction flags for reviewer/probe roles while the record still
    reports ``read-only``.  The ``write-attempt`` fake tries to write
    ``review-write.txt`` into the workspace like an unrestrained
    reviewer would.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="muse-r4a-test-"))
        self.work = self.tmp / "ws"
        self.work.mkdir(parents=True, exist_ok=True)
        self.fake = self.tmp / "fake-muse"
        self.fake = _muse_fakes.write_fake_muse(self.fake, mode="write-attempt")
        self.env = _muse_fakes.base_env(self.tmp, fake_muse=self.fake)
        self._saved = dict(os.environ)
        os.environ.update(self.env)
        os.environ["FAKE_MUSE_MODE"] = ""
        # Production defaults: both restriction flags default to False.
        self.cfg = Config()
        self.assertFalse(self.cfg.get("muse_disable_write"))
        self.assertFalse(self.cfg.get("muse_disable_shell"))

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _review(self, **kwargs):
        kwargs.setdefault("muse_bin", str(self.fake))
        return muse_worker.execute(self.cfg, str(self.work),
                                   "Review this change.", **kwargs)

    def _last_exec_argv(self):
        rows = _read_argv_rows(self.env["FAKE_MUSE_ARGV"])
        exec_rows = [row for row in rows
                     if len(row) > 1 and row[1] == "exec"]
        self.assertTrue(exec_rows, "fake muse never ran exec (no capture)")
        return exec_rows[-1]

    def test_reviewer_write_denied_with_production_defaults(self):
        result = self._review(role="reviewer")
        self.assertEqual(result["status"], "ok")
        argv = self._last_exec_argv()
        self.assertIn("--disable-write", argv)
        self.assertIn("--disable-shell", argv)
        # The attempted write was denied: no file landed.
        self.assertFalse((self.work / "review-write.txt").exists())
        # ... and the record stays truthful about it.
        self.assertEqual(result["sandbox"], "read-only")
        self.assertEqual(result["output_files"], [])

    def test_probe_write_denied_with_production_defaults(self):
        result = self._review(role="probe")
        self.assertEqual(result["status"], "ok")
        argv = self._last_exec_argv()
        self.assertIn("--disable-write", argv)
        self.assertIn("--disable-shell", argv)
        self.assertFalse((self.work / "review-write.txt").exists())
        self.assertEqual(result["sandbox"], "read-only")

    def test_builder_still_trusts_workspace(self):
        result = self._review(role="builder")
        self.assertEqual(result["status"], "ok")
        argv = self._last_exec_argv()
        self.assertIn("--trust-workspace", argv)
        self.assertNotIn("--disable-write", argv)
        self.assertEqual(result["sandbox"], "workspace-write")


class MuseResumeFlowTest(unittest.TestCase):
    """Resume goes through ``muse sessions --json`` and real session ids."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="muse-r4a-test-"))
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

    def test_uuid_session_resumes_via_sessions_json(self):
        session = uuid.uuid4().hex
        os.environ["FAKE_MUSE_KNOWN_SESSIONS"] = session
        try:
            result = muse_worker.execute(
                self.cfg, str(self.work), "Continue the work.",
                session_id=session, muse_bin=str(self.fake))
        finally:
            os.environ.pop("FAKE_MUSE_KNOWN_SESSIONS", None)
        self.assertEqual(result["session_resume"], "resumed")
        self.assertEqual(result["transport_session_id"], session)
        rows = _read_argv_rows(self.env["FAKE_MUSE_ARGV"])
        # The registry was listed with the real spelling ...
        self.assertTrue(
            any(row[1:3] == ["sessions", "--json"] for row in rows
                if len(row) > 2),
            "worker never called `muse sessions --json`")
        # ... and the run itself carried the validated session id.
        exec_rows = [row for row in rows
                     if len(row) > 1 and row[1] == "exec"]
        self.assertTrue(exec_rows, "fake muse never ran exec")
        self.assertIn(session, exec_rows[-1])
        # The session was persisted by the fake registry.
        sessions_dir = Path(self.env["FAKE_MUSE_SESSIONS"])
        persisted = []
        for path in sorted(sessions_dir.glob("session-*.json")):
            try:
                persisted.append(json.loads(path.read_text(
                    encoding="utf-8")))
            except (OSError, ValueError):
                continue
        self.assertTrue(
            any(item.get("session") == session for item in persisted),
            "uuid session was not persisted")

    def test_session_list_spelling_is_rejected(self):
        # The old `muse session list` spelling is not a real 1.4.24
        # command: the fake rejects it like the real CLI, so callers that
        # still use it fail loudly instead of silently falling back.
        proc = subprocess.run(
            [str(self.fake), "session", "list", "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=60)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("session list", proc.stderr)


class MuseStoppedSessionResumeTest(unittest.TestCase):
    """Stopped sessions continue via ``exec --session-id`` (R4a-3).

    Verified against the real Muse Code 1.4.24 binary: ``muse resume
    <ref>`` opens the interactive session and NEVER exits 0 headless
    (``Failed to initialize input reader``), so it is not a resumability
    probe and the worker must not run it.  ``muse sessions --json``
    lists only RUNNING sessions; a stopped session is absent there yet
    ``muse exec --session-id`` continues it transparently (same stream
    id, first envelope at ``sequence`` 2 -- captured in
    ``tests/fixtures/muse/muse-1.4.24-stopped-continue.jsonl``), while
    an unknown id is adopted fresh under the requested id (exit 0,
    first ``sequence`` 1).  The stopped uuid is NEVER preloaded into
    ``FAKE_MUSE_KNOWN_SESSIONS`` -- that would mask the bug.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="muse-r4a2-test-"))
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

    def _argv_rows(self):
        return _read_argv_rows(self.env["FAKE_MUSE_ARGV"])

    def _assert_continued(self, session):
        rows = self._argv_rows()
        # The worker must NOT run the headless resume probe: the real
        # CLI never exits 0 without a terminal.
        self.assertFalse(
            any(len(row) > 1 and row[1] == "resume" for row in rows),
            "worker ran `muse resume <ref>` headless; the real 1.4.24 "
            "CLI never accepts that (Failed to initialize input reader)")
        # ... the run itself carried the continued session id.
        exec_rows = [row for row in rows
                     if len(row) > 1 and row[1] == "exec"]
        self.assertTrue(exec_rows, "fake muse never ran exec")
        self.assertIn("--session-id", exec_rows[-1])
        self.assertIn(session, exec_rows[-1])

    def test_stopped_session_continues_without_preloaded_list(self):
        session = uuid.uuid4().hex
        # Known (running) sessions stay EMPTY: the stopped uuid only has
        # a prior transcript, never preloaded into the running list.
        os.environ["FAKE_MUSE_STOPPED_SESSIONS"] = session
        try:
            result = muse_worker.execute(
                self.cfg, str(self.work), "Continue the work.",
                session_id=session, muse_bin=str(self.fake))
        finally:
            os.environ.pop("FAKE_MUSE_STOPPED_SESSIONS", None)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["session_resume"], "resumed")
        self.assertEqual(result["transport_session_id"], session)
        self._assert_continued(session)

    def test_interrupted_session_absent_from_list_still_continues(self):
        session = uuid.uuid4().hex
        # The running list is non-empty but does NOT contain the
        # interrupted session; the transparent continuation still
        # recovers it.
        os.environ["FAKE_MUSE_KNOWN_SESSIONS"] = "ses-other-running"
        os.environ["FAKE_MUSE_STOPPED_SESSIONS"] = session
        try:
            result = muse_worker.execute(
                self.cfg, str(self.work), "Continue the work.",
                session_id=session, muse_bin=str(self.fake))
        finally:
            os.environ.pop("FAKE_MUSE_KNOWN_SESSIONS", None)
            os.environ.pop("FAKE_MUSE_STOPPED_SESSIONS", None)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["session_resume"], "resumed")
        self.assertEqual(result["transport_session_id"], session)
        self._assert_continued(session)

    def test_bogus_session_adopted_fresh_under_requested_id(self):
        # The real CLI adopts an unknown --session-id fresh (exit 0)
        # instead of failing: the run keeps the requested id, the first
        # envelope starts at sequence 1, and no continue-from-workspace
        # prompt is prepended.  Old code (resume probe + fallback)
        # reports "fallback" without --session-id, so this fails there.
        session = uuid.uuid4().hex
        result = muse_worker.execute(
            self.cfg, str(self.work), "Continue the work.",
            session_id=session, muse_bin=str(self.fake))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["session_resume"], "adopted")
        self.assertEqual(result["transport_session_id"], session)
        rows = self._argv_rows()
        self.assertFalse(
            any(len(row) > 1 and row[1] == "resume" for row in rows),
            "worker ran `muse resume <ref>` headless")
        exec_rows = [row for row in rows
                     if len(row) > 1 and row[1] == "exec"]
        self.assertTrue(exec_rows, "fake muse never ran exec")
        self.assertIn("--session-id", exec_rows[-1])
        self.assertIn(session, exec_rows[-1])
        flat = " ".join(exec_rows[-1])
        if "--prompt-file" in exec_rows[-1]:
            prompt_path = Path(
                exec_rows[-1][exec_rows[-1].index("--prompt-file") + 1])
            flat += " " + prompt_path.read_text(encoding="utf-8")
        self.assertNotIn("Continue from the workspace state", flat)

    def test_resume_probe_fails_headless_like_real_cli(self):
        # The fake replays the observed real failure: `muse resume`
        # without a terminal exits 1.
        proc = subprocess.run(
            [str(self.fake), "resume", uuid.uuid4().hex],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, universal_newlines=True, timeout=60,
            env=dict(os.environ))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Failed to initialize input reader", proc.stderr)

    def test_stopped_continue_fixture_shape(self):
        # The captured real continuation (sanitized): 19 envelopes on
        # one stream, first sequence 2, terminal sequence 19.
        fixture = (Path(__file__).resolve().parent / "fixtures" / "muse"
                   / "muse-1.4.24-stopped-continue.jsonl")
        envelopes = [
            json.loads(line) for line in
            fixture.read_text(encoding="utf-8").splitlines()
            if line.strip()]
        self.assertEqual(len(envelopes), 19)
        streams = {env["stream"]["id"] for env in envelopes}
        self.assertEqual(len(streams), 1)
        self.assertEqual(envelopes[0]["sequence"], 2)
        self.assertEqual(envelopes[-1]["sequence"], 19)
        self.assertEqual(envelopes[-1]["payload_type"],
                         "run.terminal.completed")
        # The fake replays that numbering for a stopped id: same stream,
        # first sequence 2, terminal present.
        session = uuid.uuid4().hex
        os.environ["FAKE_MUSE_STOPPED_SESSIONS"] = session
        try:
            proc = subprocess.run(
                [str(self.fake), "exec", "--json", "--workspace",
                 str(self.work), "--session-id", session, "hi"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True, timeout=60,
                env=dict(os.environ))
        finally:
            os.environ.pop("FAKE_MUSE_STOPPED_SESSIONS", None)
        self.assertEqual(proc.returncode, 0)
        replayed = [
            json.loads(line) for line in proc.stdout.splitlines()
            if line.strip()]
        self.assertTrue(replayed, "fake emitted no envelopes")
        self.assertTrue(
            all(env["stream"]["id"] == session for env in replayed),
            "continuation must keep the requested stream id")
        self.assertEqual(replayed[0]["sequence"], 2)
        self.assertEqual(replayed[-1]["payload_type"],
                         "run.terminal.completed")


class MuseSandboxPolicyFloorTest(unittest.TestCase):
    """Explicit sandbox policy is a floor the builder role cannot lift.

    Role defaults fill only ``None``: an explicit read-only policy on
    a builder run keeps ``--disable-write``/``--disable-shell``, drops
    ``--trust-workspace``, blocks the fake write, and the record
    reports ``read-only`` from the EFFECTIVE flags (not the role).
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="muse-r4a2-test-"))
        self.work = self.tmp / "ws"
        self.work.mkdir(parents=True, exist_ok=True)
        self.fake = self.tmp / "fake-muse"
        self.fake = _muse_fakes.write_fake_muse(self.fake, mode="write-attempt")
        self.env = _muse_fakes.base_env(self.tmp, fake_muse=self.fake)
        self._saved = dict(os.environ)
        os.environ.update(self.env)
        os.environ["FAKE_MUSE_MODE"] = ""
        # Production defaults: both restriction flags default to False.
        self.cfg = Config()
        self.assertFalse(self.cfg.get("muse_disable_write"))
        self.assertFalse(self.cfg.get("muse_disable_shell"))

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _run(self, **kwargs):
        kwargs.setdefault("muse_bin", str(self.fake))
        return muse_worker.execute(self.cfg, str(self.work),
                                   "Review this change.", **kwargs)

    def _last_exec_argv(self):
        rows = _read_argv_rows(self.env["FAKE_MUSE_ARGV"])
        exec_rows = [row for row in rows
                     if len(row) > 1 and row[1] == "exec"]
        self.assertTrue(exec_rows, "fake muse never ran exec (no capture)")
        return exec_rows[-1]

    def test_read_only_policy_builder_cannot_write(self):
        result = self._run(role="builder", disable_write=True,
                           disable_shell=True, trust_workspace=False,
                           permission_profile="restricted")
        self.assertEqual(result["status"], "ok")
        argv = self._last_exec_argv()
        self.assertIn("--disable-write", argv)
        self.assertIn("--disable-shell", argv)
        self.assertNotIn("--trust-workspace", argv)
        self.assertIn("--permission-profile", argv)
        # The attempted write was denied: no file landed ...
        self.assertFalse((self.work / "review-write.txt").exists())
        # ... and the record is truthful about the effective flags.
        self.assertEqual(result["sandbox"], "read-only")

    def test_workspace_write_policy_builder_still_writes(self):
        # Guard: the default (workspace-write) policy still writes.
        # Passes before AND after the fix.
        result = self._run(role="builder")
        self.assertEqual(result["status"], "ok")
        argv = self._last_exec_argv()
        self.assertIn("--trust-workspace", argv)
        self.assertNotIn("--disable-write", argv)
        self.assertTrue((self.work / "review-write.txt").exists())
        self.assertEqual(result["sandbox"], "workspace-write")

    def test_reviewer_stays_read_only_under_workspace_write_policy(self):
        # Guard: reviewer stays read-only under a workspace-write
        # policy.  Passes before AND after the fix.
        result = self._run(role="reviewer")
        self.assertEqual(result["status"], "ok")
        argv = self._last_exec_argv()
        self.assertIn("--disable-write", argv)
        self.assertIn("--disable-shell", argv)
        self.assertFalse((self.work / "review-write.txt").exists())
        self.assertEqual(result["sandbox"], "read-only")
        self.assertEqual(result["output_files"], [])


class TestAdapterOwnedFilesExcluded(unittest.TestCase):
    """Long-prompt files are adapter-owned, never foreign writes.

    The worker writes ``muse-task-<digest>.txt`` into its own tree for
    long prompts (verified real-CLI contract: ``--prompt-file``).  The
    result must declare it in ``owned_files`` so per-worker write
    verification ignores it instead of failing the worker for writing
    outside its assignment.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="muse-owned-"))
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

    def test_long_task_reports_owned_prompt_file(self):
        task = "do the thing: " + "x" * 3000
        result = muse_worker.execute(
            self.cfg, str(self.work), task,
            session_id=None, muse_bin=str(self.fake))
        self.assertEqual(result["status"], "ok")
        owned = result.get("owned_files") or []
        self.assertEqual(len(owned), 1)
        self.assertTrue(str(owned[0]).endswith(".txt"))
        self.assertTrue(Path(str(owned[0])).is_file())

    def test_short_task_reports_no_owned_files(self):
        result = muse_worker.execute(
            self.cfg, str(self.work), "do the thing",
            session_id=None, muse_bin=str(self.fake))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(list(result.get("owned_files") or []), [])


if __name__ == "__main__":
    unittest.main()
