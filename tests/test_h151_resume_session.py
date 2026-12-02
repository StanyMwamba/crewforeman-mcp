"""BRIEF 3.15.1 H item 6: resume must verify the session before ``-s``.

``resume_deepseek`` once restarted a MiMo builder with ``-s`` naming a
session the CLI could not resume ("session ... does not exist; omit
--session-id to start a new Session"), so the run died instead of
continuing.  :mod:`crewforeman_mcp.mimo_worker` must record only a lead
session id that ``mimo session list`` knows, verify the id before ``-s``,
and fall back to a fresh session with a "Continue from the workspace
state." prompt when the id is unknown or the listing cannot be done.

Fake ``mimo`` binary only (it implements ``session list --format json``
exactly like the real CLI: a JSON array of ``{"id": ...}`` records) --
never the real mimo, never the network.
"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from crewforeman_mcp import mimo_worker

try:
    from tests import fakes as _fakes
except ImportError:  # tests run as top-level modules
    import fakes as _fakes


FAKE_MIMO_BODY = r'''#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

argv = sys.argv[:]
capture = os.environ.get("FAKE_MIMO_ARGV")
if capture:
    try:
        Path(capture).write_text(json.dumps(argv), encoding="utf-8")
    except Exception:
        pass

# `mimo session list --format json`: the real CLI prints a JSON array of
# {"id": ...} session records.  FAKE_MIMO_KNOWN_SESSIONS (comma-separated)
# is the registry; FAKE_MIMO_SESSION_LIST_FAIL breaks the listing so the
# "validation cannot be done" path is reachable.
if len(argv) > 1 and argv[1] == "session":
    if os.environ.get("FAKE_MIMO_SESSION_LIST_FAIL"):
        sys.stderr.write("mimo session list: unavailable\n")
        sys.exit(1)
    known = [item for item in
             (os.environ.get("FAKE_MIMO_KNOWN_SESSIONS") or "").split(",")
             if item]
    print(json.dumps([{"id": item} for item in known]), flush=True)
    sys.exit(0)

# Minimal `mimo run` stream: the CLI echoes the `-s` value as the events'
# sessionID, else a fixed fresh-session id.
session = "ses_fake_fresh"
index = 1
while index < len(argv):
    if argv[index] in ("-s", "--session") and index + 1 < len(argv):
        session = argv[index + 1]
        index += 2
        continue
    index += 1
print(json.dumps({"type": "text", "timestamp": 1, "sessionID": session,
                  "part": {"type": "text", "sessionID": session,
                           "text": "fake answer"}}), flush=True)
sys.exit(0)
'''


class H151ResumeSessionCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._suite_root = Path(tempfile.mkdtemp(prefix="h151-resume-suite-"))
        cls.fake = _fakes.write_fake_script(
            cls._suite_root / "fake_mimo.py", FAKE_MIMO_BODY)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(str(cls._suite_root), ignore_errors=True)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="h151-resume-case-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        self.argv_capture = self.root / "argv.json"
        self.setenv(FAKE_MIMO_ARGV=str(self.argv_capture),
                    FAKE_MIMO_KNOWN_SESSIONS=None,
                    FAKE_MIMO_SESSION_LIST_FAIL=None)

    # -- helpers ---------------------------------------------------------

    def setenv(self, **values):
        for key, value in values.items():
            old = os.environ.get(key)

            def restore(old_value=old, name=key):
                if old_value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = old_value

            self.addCleanup(restore)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = str(value)

    def captured_argv(self):
        return json.loads(self.argv_capture.read_text(encoding="utf-8"))

    def captured_task(self):
        """The prompt the fake received (argv positional or ``-f`` file)."""
        argv = self.captured_argv()
        for index, part in enumerate(argv):
            if part in ("-f", "--file") and index + 1 < len(argv):
                return Path(argv[index + 1]).read_text(encoding="utf-8")
        # `mimo run <task> --format json ...` from build_argv: the task is
        # the positional right after `run`.
        if "run" in argv:
            index = argv.index("run")
            if index + 1 < len(argv):
                return argv[index + 1]
        return ""

    def cfg(self, **extra):
        config = {"mimo_bin": str(self.fake)}
        config.update(extra)
        return config

    # -- _validate_mimo_session (test-injectable check) ------------------

    def test_validate_accepts_known_lead_session(self):
        self.assertTrue(mimo_worker._validate_mimo_session(
            "ses_known", session_lister=lambda: ["ses_known", "ses_other"]))

    def test_validate_rejects_unknown_session(self):
        self.assertFalse(mimo_worker._validate_mimo_session(
            "ses_gone", session_lister=lambda: {"ses_known"}))

    def test_validate_rejects_when_listing_unavailable(self):
        # A listing that fails or cannot be read counts as "not valid":
        # passing a dead `-s` is exactly the failure being fixed.
        self.assertFalse(mimo_worker._validate_mimo_session(
            "ses_known", session_lister=lambda: None))
        self.assertFalse(mimo_worker._validate_mimo_session(
            "ses_known", session_lister=self._raise))
        self.assertFalse(mimo_worker._validate_mimo_session(
            "", session_lister=lambda: {"ses_known"}))
        self.assertFalse(mimo_worker._validate_mimo_session(None))

    @staticmethod
    def _raise():
        raise RuntimeError("mimo session list exploded")

    def test_validate_uses_session_list_output_shape(self):
        # The default check shells out to `mimo session list --format json`
        # and reads the real {"id": ...} record shape.
        self.setenv(FAKE_MIMO_KNOWN_SESSIONS="ses_lead_1,ses_lead_2")
        self.assertTrue(mimo_worker._validate_mimo_session(
            "ses_lead_2", mimo_bin=str(self.fake)))
        self.assertFalse(mimo_worker._validate_mimo_session(
            "ses_subagent_child", mimo_bin=str(self.fake)))

    # -- execute: resume vs fallback -------------------------------------

    def test_execute_valid_session_passes_dash_s(self):
        self.setenv(FAKE_MIMO_KNOWN_SESSIONS="ses-good")
        result = mimo_worker.execute(
            self.cfg(), self.workspace, "resume me",
            session_id="ses-good", timeout=15)
        captured = self.captured_argv()
        self.assertIn("-s", captured)
        self.assertEqual(captured[captured.index("-s") + 1], "ses-good")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["session_resume"], "resumed")
        self.assertEqual(result["transport_session_id"], "ses-good")
        self.assertNotIn(mimo_worker.RESUME_FALLBACK_PROMPT,
                         self.captured_task())

    def test_execute_invalid_session_falls_back_to_new_session(self):
        self.setenv(FAKE_MIMO_KNOWN_SESSIONS="ses-good")
        result = mimo_worker.execute(
            self.cfg(), self.workspace, "resume me",
            session_id="ses-does-not-exist", timeout=15)
        captured = self.captured_argv()
        self.assertNotIn("-s", captured)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["session_resume"], "fallback")
        # A fresh session id comes back from the events, never the dead id.
        self.assertEqual(result["transport_session_id"], "ses_fake_fresh")

    def test_execute_fallback_prepends_continuation_prompt(self):
        self.setenv(FAKE_MIMO_KNOWN_SESSIONS="")
        result = mimo_worker.execute(
            self.cfg(), self.workspace, "continue the build",
            session_id="ses_stale_subagent", timeout=15)
        task = self.captured_task()
        self.assertIn(mimo_worker.RESUME_FALLBACK_PROMPT, task)
        self.assertIn("Continue from the workspace state.", task)
        self.assertIn("continue the build", task)
        self.assertTrue(task.lstrip().startswith(
            mimo_worker.RESUME_FALLBACK_PROMPT.split(".")[0]),
            task)
        self.assertEqual(result["session_resume"], "fallback")

    def test_execute_unlistable_sessions_fall_back(self):
        # When the registry cannot be queried at all, `-s` must not be
        # passed (the CLI aborts with "session ... does not exist").
        self.setenv(FAKE_MIMO_KNOWN_SESSIONS="ses-good",
                    FAKE_MIMO_SESSION_LIST_FAIL="1")
        result = mimo_worker.execute(
            self.cfg(), self.workspace, "resume me",
            session_id="ses-good", timeout=15)
        captured = self.captured_argv()
        self.assertNotIn("-s", captured)
        self.assertEqual(result["session_resume"], "fallback")
        self.assertIn(mimo_worker.RESUME_FALLBACK_PROMPT, self.captured_task())

    def test_execute_without_session_records_none(self):
        result = mimo_worker.execute(
            self.cfg(), self.workspace, "fresh", timeout=15)
        self.assertNotIn("-s", self.captured_argv())
        self.assertEqual(result["session_resume"], "none")
        self.assertNotIn(mimo_worker.RESUME_FALLBACK_PROMPT,
                         self.captured_task())
        self.assertEqual(result["transport_session_id"], "ses_fake_fresh")


if __name__ == "__main__":
    unittest.main()
