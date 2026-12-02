"""H.2 acceptance tests: MiMo state dirs as sandbox ``extra_writes``.

Real ``mimo`` exits 1 on ``PRAGMA wal_checkpoint(PASSIVE)`` when wrapped in a
seatbelt/landlock boundary that does not grant writes to MiMo's own state
directories.  Covers ``mimo_worker._mimo_state_dirs`` (standard floor plus
``mimo debug paths`` resolution) and the ``execute`` hand-off of those dirs to
``safety.wrap_command(extra_writes=...)``.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from crewforeman_mcp import mimo_worker, safety  # noqa: E402

STANDARD_STATE_DIRS = (
    "~/.local/share/mimocode",
    "~/.local/state/mimocode",
    "~/.cache/mimocode",
    "~/.config/mimocode",
)

_FAKE_HOME = Path(tempfile.gettempdir()).resolve() / "synthetic-profile"
_DEBUG_PATHS = {
    "home": _FAKE_HOME,
    "data": _FAKE_HOME / ".local" / "share" / "mimocode",
    "bin": _FAKE_HOME / ".cache" / "mimocode" / "bin",
    "log": _FAKE_HOME / ".local" / "share" / "mimocode" / "log",
    "cache": _FAKE_HOME / ".cache" / "mimocode",
    "config": _FAKE_HOME / ".config" / "mimocode",
    "state": _FAKE_HOME / ".local" / "state" / "mimocode",
}
DEBUG_PATHS_OUTPUT = "".join(f"{key} {path}\n" for key, path in _DEBUG_PATHS.items())


def _standard():
    return [os.path.expanduser(p) for p in STANDARD_STATE_DIRS]


class TestMimoStateDirs(unittest.TestCase):
    def test_a_returns_the_four_standard_paths(self):
        dirs = mimo_worker._mimo_state_dirs()
        for path in _standard():
            self.assertIn(path, dirs)

    def test_a2_debug_paths_output_is_merged(self):
        completed = mock.Mock(stdout=DEBUG_PATHS_OUTPUT, returncode=0)
        with mock.patch.object(mimo_worker.subprocess, "run",
                               return_value=completed) as run:
            dirs = mimo_worker._mimo_state_dirs(mimo_bin="/fake/mimo")
        self.assertIn("/fake/mimo", run.call_args[0][0])
        for path in _standard():
            self.assertIn(path, dirs)
        self.assertIn(str(_DEBUG_PATHS["bin"]), dirs)
        self.assertIn(str(_DEBUG_PATHS["log"]), dirs)
        self.assertNotIn(str(_FAKE_HOME), dirs)


class TestWrapCommandExtraWrites(unittest.TestCase):
    def test_b_execute_passes_state_dirs_to_wrap_command(self):
        import build_fake_mimo
        script = Path(tempfile.mkdtemp(prefix="h151-fake-")) / "fake_mimo.py"
        script.write_text(build_fake_mimo.DEFAULT_FAKE_SCRIPT,
                          encoding="utf-8")
        launcher = build_fake_mimo.build_launcher(script)
        workspace = tempfile.mkdtemp(prefix="h151-ws-")
        captured = {}

        def fake_wrap(argv, policy, ws, tmpdir=None, extra_writes=(),
                      dsh_home=None):
            captured["extra_writes"] = list(extra_writes or ())
            return list(argv), {"wrapped": False, "kind": "none",
                                "enforcement": "none", "blocked": False,
                                "reason": "test-double"}

        cfg = {"mimo_bin": str(launcher), "os_sandbox": "auto"}
        policy = {"os_sandbox": True, "os_sandbox_mode": "auto",
                  "sandbox": "workspace-write",
                  "os_sandbox_policy": {"kind": "seatbelt",
                                        "enforcement": "enforced",
                                        "abi": "seatbelt",
                                        "requested": "auto"}}
        with mock.patch.object(safety, "sandbox_policy",
                               return_value=policy), \
                mock.patch.object(safety, "wrap_command",
                                  side_effect=fake_wrap):
            result = mimo_worker.execute(
                cfg, workspace, "do the thing", model="mimo-pro", timeout=30)

        self.assertEqual(result["transport"], "mimo")
        self.assertIn("extra_writes", captured)
        for path in _standard():
            self.assertIn(path, captured["extra_writes"])


if __name__ == "__main__":
    unittest.main()
