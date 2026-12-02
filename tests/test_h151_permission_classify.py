"""H.4 (3.15.1): MiMo ``permission requested: ...; auto-rejecting`` stderr
must classify as a ``permission`` error with a precise, resumable remedy --
never "Unclassified" and never swallowed by the permanent markers first.

The real CLI prints the auto-reject line on **stderr** and exits 0 (verified on 0.1.17)
with no JSON ``error`` event, so :func:`crewforeman_mcp.mimo_worker.execute`
must classify that stderr path too -- covered end to end by the
``ExecuteStderrPermissionTests`` fake below (fakes reproduce the real
behaviour: the permission line on stderr, exit 1, no error event).
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from crewforeman_mcp import mimo_worker

try:
    from tests import fakes as _fakes
except ImportError:  # tests run as top-level modules
    import fakes as _fakes

PERMISSION_MESSAGE = (
    "permission requested: bash_delete (rm mw_cur.py); auto-rejecting")

# The exact stderr line the fix list pins as the real 0.1.17 behaviour.
REAL_STDERR_LINE = "permission requested: bash_delete (rm x); auto-rejecting"

# Stop reasons that end a run for good: a permission auto-reject must never
# land in one of them (the run stays resumable).
TERMINAL_STOP_REASONS = ("stalled", "time_limit", "cancelled", "budget",
                         "deadline")

FAKE_MIMO_BODY = r'''#!/usr/bin/env python3
"""Fake `mimo` reproducing the real permission auto-reject behaviour.

Real mimo 0.1.17 prints `permission requested: bash_delete (...);
auto-rejecting` on stderr and exits 0 with NO JSON error event (real 0.1.17).
"""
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

if len(argv) > 1 and argv[1] == "session":
    print(json.dumps([]), flush=True)
    sys.exit(0)

sys.stderr.write("permission requested: bash_delete (rm x); auto-rejecting\n")
sys.exit(0)
'''


class PermissionClassifyTests(unittest.TestCase):
    def test_permission_requested_auto_rejecting_is_permission_class(self):
        result = mimo_worker.classify_error(PERMISSION_MESSAGE)
        self.assertEqual(result["class"], "permission")

    def test_permission_marker_variants(self):
        for message in (
                "permission requested: bash_delete (...); auto-rejecting",
                "permission requested: edit (x.py); auto-reject",
                "permission requested: bash_write (...); auto-rejected",
                "Permission Requested: bash_delete (...); Auto-Rejecting",
        ):
            with self.subTest(message=message):
                self.assertEqual(mimo_worker.classify_error(message)["class"],
                                 "permission")

    def test_remedy_is_precise_and_resumable(self):
        remedy = mimo_worker.classify_error(PERMISSION_MESSAGE)["remedy"]
        self.assertTrue(remedy)
        low = remedy.lower()
        self.assertIn("permission", low)
        self.assertIn("config", low)
        self.assertIn("resum", low)  # "the run can be resumed"
        self.assertNotIn("unclassified", low)

    def test_other_classes_still_classify(self):
        self.assertEqual(mimo_worker.classify_error("Unauthorized", 401)["class"],
                         "auth")
        self.assertEqual(mimo_worker.classify_error("denied", 403)["class"],
                         "auth")
        self.assertEqual(
            mimo_worker.classify_error("Too many requests", 429)["class"],
            "limit")
        self.assertEqual(
            mimo_worker.classify_error("network failure: ECONNRESET")["class"],
            "network")
        self.assertEqual(
            mimo_worker.classify_error("server exploded", 503)["class"],
            "transient")
        self.assertEqual(
            mimo_worker.classify_error("invalid model", 400)["class"],
            "permanent")
        self.assertEqual(
            mimo_worker.classify_error("something odd happened")["class"],
            "unknown")

    def test_permission_not_swallowed_by_permanent_markers(self):
        # "auto-rejected" contains "rejected" (a _PERMANENT_MARKERS entry) and
        # the message contains "permission"; the permission check must run
        # before the permanent markers so the precise class wins.
        result = mimo_worker.classify_error(
            "permission requested: bash_delete (...); auto-rejected")
        self.assertEqual(result["class"], "permission")
        self.assertNotEqual(result["class"], "permanent")


class ExecuteStderrPermissionTests(unittest.TestCase):
    """End-to-end H.4: the real stderr case through ``mimo_worker.execute``.

    The tautological ``test_permission_class_is_resumable`` (which
    re-implemented ``execute``'s stop_reason mapping inside the test) is
    replaced by the assertions here, which run the real ``execute`` result.
    """

    @classmethod
    def setUpClass(cls):
        cls._suite_root = Path(tempfile.mkdtemp(prefix="h151-perm-suite-"))
        cls.fake = _fakes.write_fake_script(
            cls._suite_root / "fake_mimo.py", FAKE_MIMO_BODY)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(str(cls._suite_root), ignore_errors=True)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="h151-perm-case-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.workspace = self.root / "ws"
        self.workspace.mkdir()

    def _execute(self):
        return mimo_worker.execute(
            {"mimo_bin": str(self.fake)}, str(self.workspace), "rm x",
            timeout=15)

    def test_execute_stderr_auto_reject_gets_permission_remedy(self):
        result = self._execute()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["exit_code"], 0)
        error = result["error"] or ""
        # The stderr text is preserved and the precise remedy is appended.
        self.assertIn(REAL_STDERR_LINE, error)
        self.assertIn("mimo_os_sandbox", error)
        self.assertIn("can be resumed", error)
        self.assertNotIn("Unclassified", error)

    def test_execute_stderr_permission_stop_reason_is_resumable(self):
        # Asserts on the real execute() stop_reason -- never a re-implementation
        # of the mapping.  "error" is the generic resumable stop reason;
        # a permission auto-reject must not end up in a terminal one.
        result = self._execute()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["stop_reason"], "error")
        self.assertNotIn(result["stop_reason"], TERMINAL_STOP_REASONS)
        self.assertNotIn("Unclassified", result["error"] or "")
        self.assertIn("can be resumed", result["error"] or "")


if __name__ == "__main__":
    unittest.main()
