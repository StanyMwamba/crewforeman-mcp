"""Round 4a-5 W2-8 hygiene regression: no repo/deliverable.md stray.

The suspects (tests/test_v320_stall.py, tests/test_v320_final_pipe.py) embed
fake-dsh scripts with CWD-relative deliverable.md writers; full-suite
interaction drops the file into repo/. The static test fails on pre-fix code
(1 + 3 writers, any quote style); the dynamic test re-runs both modules,
asserts they pass, and proves no stray remains. Both pass after
patch_w2-cleanup.py is applied.

A second, demonstrated leaker (R4A5 lead): wrapper tests copy the dsh fake
to a muse-named path and launch it through the Muse adapter, whose argv
carries --workspace (which the fake never parsed), so the fake fell back
to CWD and dropped deliverable.md into repo/. The fake now resolves every
adapter workspace flag; the wrapper test below pins it.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STRAY = REPO / "deliverable.md"

# CWD-relative writer shapes (any quote style). Workspace-anchored writes such
# as Path(workspace, "deliverable.md") or (ws / "deliverable.md") do not match.
CWD_WRITER_RES = (
    re.compile(r'Path\(\s*["\']deliverable\.md["\']\s*\)'),
    re.compile(r'open\(\s*["\']deliverable\.md["\']\s*[,)]'),
)
SUSPECTS = ("tests/test_v320_stall.py", "tests/test_v320_final_pipe.py")
LEAKERS = ("tests.test_v320_stall", "tests.test_v320_final_pipe")


class TestR4a5Cleanup(unittest.TestCase):
    def test_no_cwd_relative_deliverable_writers(self):
        for rel in SUSPECTS:
            target = REPO / rel
            self.assertTrue(target.is_file(), "missing suspect module %s" % rel)
            text = target.read_text(encoding="utf-8")
            for rx in CWD_WRITER_RES:
                hit = rx.search(text)
                self.assertIsNone(
                    hit,
                    "%s still has a CWD-relative deliverable.md writer %r; "
                    "anchor it to the temp workspace (patch_w2-cleanup.py)"
                    % (rel, hit.group(0) if hit else ""))

    def test_leakers_leave_no_stray_deliverable(self):
        if STRAY.exists():
            self.fail("pre-existing stray file %s; remove before running"
                      % STRAY)
        # Never leave a stray behind ourselves: pre-existing is a fail (left
        # alone above), anything appearing below is self-observed → remove.
        # R11 JF4: lexists sees dangling links (exists() does not) and a
        # stray directory needs rmtree (unlink raises into the swallow).
        def _cleanup_self_created():
            try:
                if os.path.lexists(STRAY):
                    if STRAY.is_dir() and not STRAY.is_symlink():
                        shutil.rmtree(STRAY, ignore_errors=True)
                    else:
                        STRAY.unlink()
            except OSError:
                pass
        self.addCleanup(_cleanup_self_created)
        for mod in LEAKERS:
            target = REPO / (mod.replace(".", "/") + ".py")
            self.assertTrue(target.is_file(), "missing suspect module %s" % mod)
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", mod],
                cwd=str(REPO), capture_output=True, text=True, timeout=150)
            self.assertEqual(
                proc.returncode, 0,
                "%s exited rc=%s\nstdout tail: %s\nstderr tail: %s"
                % (mod, proc.returncode, proc.stdout[-1500:],
                   proc.stderr[-1500:]))
            self.assertFalse(
                STRAY.exists(),
                "%s left repo/deliverable.md behind\nstdout tail: %s"
                "\nstderr tail: %s"
                % (mod, proc.stdout[-1500:], proc.stderr[-1500:]))

    def test_wrapper_run_leaves_no_stray_deliverable(self):
        # R4A5 lead: a dsh fake copied to a muse-named path and launched
        # through the Muse adapter (muse-style argv, no --dir) fell back
        # to CWD and wrote repo/deliverable.md (proven by argv capture in
        # the full-suite fallback log). The fake now reads --workspace
        # and --cd too. Fails on the old fake (stray appears).
        try:
            from tests.fakes import write_fake_dsh
        except ImportError:
            from fakes import write_fake_dsh
        from crewforeman_mcp import muse_worker as MU
        if STRAY.exists():
            self.fail("pre-existing stray file %s; remove before running"
                      % STRAY)

        # R11 JF4: lexists sees dangling links (exists() does not) and a
        # stray directory needs rmtree (unlink raises into the swallow).
        def _cleanup_self_created():
            try:
                if os.path.lexists(STRAY):
                    if STRAY.is_dir() and not STRAY.is_symlink():
                        shutil.rmtree(STRAY, ignore_errors=True)
                    else:
                        STRAY.unlink()
            except OSError:
                pass

        self.addCleanup(_cleanup_self_created)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        ws = root / "workspace"
        ws.mkdir()
        dsh = write_fake_dsh(root / "fake-dsh")
        wrapper = root / "muse"
        shutil.copy(str(dsh), str(wrapper))
        try:
            os.chmod(str(wrapper), 0o755)
        except OSError:
            pass
        MU.execute(None, str(ws), "Write one note.",
                   model="muse-ember-1.0", role="builder", timeout=60,
                   muse_bin=str(wrapper))
        self.assertFalse(
            STRAY.exists(),
            "dsh-fake-as-muse run through the Muse adapter leaked "
            "repo/deliverable.md (workspace flag not resolved)")

    def test_stray_guards_remove_dir_and_dangling_link(self):
        # Wave-2 m7: the v320 stray guards must clear a directory and a
        # dangling symlink at the stray path, not just regular files
        # (lexists + unlink-or-rmtree).  Pre-fix both survive.
        try:
            from tests import test_v320_final_pipe as fp_mod
            from tests import test_v320_stall as st_mod
        except ImportError:
            import importlib.util as _ilu
            root = Path(__file__).resolve().parent
            fp_spec = _ilu.spec_from_file_location(
                "test_v320_final_pipe",
                str(root / "test_v320_final_pipe.py"))
            fp_mod = _ilu.module_from_spec(fp_spec)
            fp_spec.loader.exec_module(fp_mod)
            st_spec = _ilu.spec_from_file_location(
                "test_v320_stall", str(root / "test_v320_stall.py"))
            st_mod = _ilu.module_from_spec(st_spec)
            st_spec.loader.exec_module(st_mod)
        cases = [(fp_mod.NormalExitPipeTests, "pipe"),
                 (st_mod.HarnessStallIntegrationTests, "stall")]
        for cls, name in cases:
            with tempfile.TemporaryDirectory(
                    prefix="r4a5-m7-") as td:
                target = Path(td) / "deliverable.md"
                target.mkdir()
                (target / "inner.txt").write_text("x", encoding="utf-8")
                inst = cls("runTest")
                inst._stray_deliverable = target
                inst._stray_existed = False
                inst._cleanup_stray_deliverable()
                self.assertFalse(
                    os.path.lexists(target),
                    "%s stray guard left a stray directory" % name)
            with tempfile.TemporaryDirectory(
                    prefix="r4a5-m7-") as td:
                target = Path(td) / "deliverable.md"
                target.symlink_to(Path(td) / "no-such-target")
                inst = cls("runTest")
                inst._stray_deliverable = target
                inst._stray_existed = False
                inst._cleanup_stray_deliverable()
                self.assertFalse(
                    os.path.lexists(target),
                    "%s stray guard left a dangling symlink" % name)


if __name__ == "__main__":
    unittest.main()
