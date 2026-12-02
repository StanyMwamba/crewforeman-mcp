"""H1 (3.15.1): ``MIMOCODE_AUTO_APPROVE_DELETE`` only inside an OS sandbox.

MiMo's built-in delete prompt can be auto-approved with
``MIMOCODE_AUTO_APPROVE_DELETE=1``, but that lets a run delete files OUTSIDE
the workspace via shell args (``external_directory`` rules do not cover
them).  The variable must therefore reach the ``mimo`` child ONLY when the
child is actually wrapped in an enforced OS sandbox
(``os_sandbox_meta["wrapped"] is True``).

Stdlib unittest only (CI runs the suite without pytest installed).  All
process boundaries are monkeypatched (``unittest.mock``) -- no real ``mimo``
or any other child process is ever spawned here.
"""

import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from crewforeman_mcp import mimo_worker  # noqa: E402

VAR = "MIMOCODE_AUTO_APPROVE_DELETE"

WRAPPED_META = {"wrapped": True, "kind": "seatbelt",
                "enforcement": "sandbox-exec", "reason": "wrapped"}
UNWRAPPED_META = {"wrapped": False, "kind": "none", "enforcement": "none",
                  "reason": "probe_failed"}
NOT_CONFIGURED_META = {"wrapped": False, "kind": "none",
                       "enforcement": "none", "reason": "not_configured"}


class _EnvBase(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(tempfile.mkdtemp(prefix="h151-ws-"))
        self.addCleanup(shutil.rmtree, str(self.workspace), True)
        saved = os.environ.pop(VAR, None)

        def restore(old_value=saved):
            if old_value is None:
                os.environ.pop(VAR, None)
            else:
                os.environ[VAR] = old_value

        self.addCleanup(restore)

    def build(self, os_sandbox_meta=None, secret=""):
        return mimo_worker.build_child_env(
            "workspace-write", self.workspace, secret, os_sandbox_meta)


class BuildChildEnvTests(_EnvBase):
    def test_wrapped_sandbox_sets_auto_approve_delete(self):
        env = self.build(WRAPPED_META)
        self.assertEqual(env.get(VAR), "1")
        # The permission config channel must survive the extraction.
        self.assertTrue(env.get("MIMOCODE_CONFIG_CONTENT"))

    def test_unwrapped_meta_does_not_set_auto_approve_delete(self):
        env = self.build(UNWRAPPED_META)
        self.assertNotIn(VAR, env)

    def test_not_configured_does_not_set_auto_approve_delete(self):
        # execute()'s default record before any wrap is attempted.
        self.assertNotIn(VAR, self.build(NOT_CONFIGURED_META))
        self.assertNotIn(VAR, self.build({"reason": "not_configured"}))
        self.assertNotIn(VAR, self.build(None))
        self.assertNotIn(VAR, self.build({}))

    def test_inherited_value_is_stripped_when_not_wrapped(self):
        # "ONLY when sandboxed" must hold even if the parent environment
        # carries the variable (the copy would otherwise leak it through).
        os.environ[VAR] = "1"
        env = self.build(UNWRAPPED_META)
        self.assertNotIn(VAR, env)

    def test_secret_still_reaches_child_only_via_env(self):
        env = self.build(WRAPPED_META, secret="hunter2")
        self.assertEqual(env.get("MIMOCODE_SERVER_PASSWORD"), "hunter2")


class _FakeProc:
    def __init__(self):
        self.stdout = io.StringIO("")
        self.returncode = 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass

    def terminate(self):
        pass


class ExecuteEnvWiringTests(_EnvBase):
    """The env built by ``build_child_env`` must be what ``execute`` hands
    to the child process -- proven with a monkeypatched ``Popen``."""

    def _run(self, wrap_meta):
        captured = {}

        def fake_popen(argv, **kwargs):
            captured["env"] = kwargs.get("env")
            captured["argv"] = argv
            return _FakeProc()

        cfg = {"os_sandbox": True}
        with mock.patch("crewforeman_mcp.mimo_worker.subprocess.Popen",
                        side_effect=fake_popen), \
                mock.patch("crewforeman_mcp.mimo_worker._mimo_state_dirs",
                           return_value=[], create=True), \
                mock.patch("crewforeman_mcp.safety.sandbox_policy",
                           return_value={"os_sandbox": True}), \
                mock.patch("crewforeman_mcp.safety.wrap_command",
                           side_effect=lambda argv, policy, workspace, **kw:
                           (argv, dict(wrap_meta))):
            result = mimo_worker.execute(
                cfg, str(self.workspace), "do the thing", timeout=5)
        return captured, result

    def test_execute_passes_auto_approve_delete_when_wrapped(self):
        captured, result = self._run(WRAPPED_META)
        self.assertIsNotNone(captured.get("env"))
        self.assertEqual(captured["env"].get(VAR), "1")

    def test_execute_omits_auto_approve_delete_when_not_wrapped(self):
        captured, result = self._run(UNWRAPPED_META)
        self.assertIsNotNone(captured.get("env"))
        self.assertNotIn(VAR, captured["env"])


if __name__ == "__main__":
    unittest.main()
