"""C3151 merge residuals: parent-dir rollback (G1), rollback-failed entry (G2),
noise-deletion scope (G3). G2/G3 fail on the pre-fix tree (1c78bf5/1c26522)
and pass post-fix; G1 pins the committed P2 fix (fail-old proven on 0b1c567
by the R4A5 waves). Direct-helper tests (no CLI needed)."""

import io
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr

from crewforeman_mcp.harness import (
    _merge_worker_files,
    _snapshot_worker_files,
    _verify_worker_writes,
)


class MergeResidualsTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="c3151-mr-work-")
        self.ws = tempfile.mkdtemp(prefix="c3151-mr-ws-")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.addCleanup(shutil.rmtree, self.ws, True)

    def test_failed_merge_removes_created_parent_dirs(self):
        """G1: a failed merge leaves no created parent dirs behind."""
        os.makedirs(os.path.join(self.work, "newdir", "sub"))
        with open(os.path.join(self.work, "newdir", "sub", "f.txt"), "w") as fh:
            fh.write("NEW")
        with open(os.path.join(self.ws, "keep.txt"), "w") as fh:
            fh.write("keep")
        copied, failed = _merge_worker_files(
            self.work, ["newdir/sub/f.txt", "/abs/evil"], self.ws)
        self.assertEqual(copied, [])
        self.assertIn("/abs/evil", failed)
        self.assertFalse(
            os.path.exists(os.path.join(self.ws, "newdir", "sub", "f.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.ws, "newdir")))

    def test_rollback_restore_failure_surfaces_entry_and_warning(self):
        """G2: a failed rollback restore warns AND appends rollback-failed:*."""
        with open(os.path.join(self.work, "victim.txt"), "w") as fh:
            fh.write("NEW")
        with open(os.path.join(self.ws, "victim.txt"), "w") as fh:
            fh.write("ORIG")
        real_copy2 = shutil.copy2

        def flaky_copy2(src, dst, *args, **kwargs):
            if "cfm-merge-" in str(src):
                raise OSError("injected restore failure")
            return real_copy2(src, dst, *args, **kwargs)

        buf = io.StringIO()
        shutil.copy2 = flaky_copy2
        try:
            with redirect_stderr(buf):
                copied, failed = _merge_worker_files(
                    self.work, ["victim.txt", "/abs/evil"], self.ws)
        finally:
            shutil.copy2 = real_copy2
        self.assertEqual(copied, [])
        self.assertIn("/abs/evil", failed)
        self.assertIn("merge rollback incomplete", buf.getvalue())
        entries = [f for f in failed if f.startswith("rollback-failed:")]
        self.assertTrue(
            entries, "expected a rollback-failed:<rel> entry in %r" % failed)
        self.assertIn("rollback-failed:victim.txt", failed)

    def test_noise_rel_deletion_is_flagged(self):
        """G3: deleting a baseline noise file fails like any deletion."""
        with open(os.path.join(self.ws, "debug.log"), "w") as fh:
            fh.write("log")
        with open(os.path.join(self.ws, "real.txt"), "w") as fh:
            fh.write("real")
        baseline = _snapshot_worker_files(self.ws)
        os.unlink(os.path.join(self.ws, "debug.log"))
        os.unlink(os.path.join(self.ws, "real.txt"))
        problems = _verify_worker_writes(
            {"slices": []}, {}, workspace=self.ws, baseline=baseline)
        self.assertTrue(
            any("debug.log" in p for p in problems),
            "noise deletion must be flagged: %r" % problems)
        self.assertTrue(
            any("real.txt" in p for p in problems),
            "control deletion must stay flagged: %r" % problems)


if __name__ == "__main__":
    unittest.main()
