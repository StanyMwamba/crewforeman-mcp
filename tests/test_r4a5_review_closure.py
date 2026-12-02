"""Lead-D closure regressions: D1 pre-existing links, C4 strip, F1 restore.

Covers three gaps the verify-wave-2 fix round left open (all confirmed by
executed probes on the 23:15 tree before fixing):

- D1: the strict validator refused ANY scoped symlink, including
  pre-existing workspace links the checked copier preserves -- fix rounds
  bricked for every link-containing repo. Fix: only fix-created links
  refuse (``_xcheck_preexisting_link``).
- C4: owned-side ``lstrip("./")`` over-stripped (``.foo`` -> ``foo``).
  Code already moved to ``_normalise_slice_path``; this pins it.
- F1 (V2-1 BLOCKING): a truncating ``shutil.copy2`` that raised destroyed
  the staged original (copy-exception path never restored). Fix mirrors
  the resolve-failure branch. Fault-injection regression below.

Stdlib unittest only. Each test fails on the pre-fix validator/merge
(probed, not just asserted: D1 refused, C4 merged, F1 left ``b'PART'``).
"""
import os
import shutil
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import crewforeman_mcp.harness as harness  # noqa: E402


class PreexistingLinkTests(unittest.TestCase):
    """D1: pre-existing workspace links neither refuse nor merge."""

    def test_preexisting_linkdir_tolerated(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            (ws / "subdir").mkdir(parents=True)
            (ws / "subdir" / "f.txt").write_text("f\n")
            (ws / "a.py").write_text("v1\n")
            os.symlink("subdir", ws / "linkdir")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                self.assertTrue(
                    os.path.islink(scoped / "linkdir"),
                    "setup: the checked copier must preserve the link")
                (scoped / "a.py").write_text("v2\n")
                merged = harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "mimo", {"status": "ok"},
                    ["a.py"])
                self.assertTrue(
                    any(str(p).endswith("a.py") for p in merged),
                    "owned fix must merge despite the pre-existing link")
                self.assertEqual((ws / "a.py").read_text(), "v2\n")
                self.assertTrue(os.path.islink(ws / "linkdir"))
                self.assertEqual(os.readlink(ws / "linkdir"), "subdir")
            finally:
                shutil.rmtree(scoped, ignore_errors=True)

    def test_preexisting_file_link_skipped_not_merged(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "real.txt").write_text("real\n")
            (ws / "a.py").write_text("v1\n")
            os.symlink("real.txt", ws / "alias.txt")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                (scoped / "a.py").write_text("v2\n")
                merged = harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "mimo", {"status": "ok"},
                    ["a.py"])
                self.assertEqual((ws / "a.py").read_text(), "v2\n")
                self.assertTrue(os.path.islink(ws / "alias.txt"),
                                "pre-existing link must survive")
                self.assertFalse(
                    any("alias.txt" in str(p) for p in merged),
                    "links must never merge (copy2 would dereference)")
            finally:
                shutil.rmtree(scoped, ignore_errors=True)

    def test_fix_created_link_still_refused(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "a.py").write_text("v1\n")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                (scoped / "a.py").write_text("v2\n")
                os.symlink("a.py", scoped / "evil-link")
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"},
                        ["a.py"])
                self.assertFalse((ws / "evil-link").exists(),
                                 "fix-created link must not land")
            finally:
                shutil.rmtree(scoped, ignore_errors=True)


class NormaliseStripTests(unittest.TestCase):
    """C4: dotfile ownership must not cover the bare name."""

    def test_dotfile_owned_does_not_allow_bare_name(self):
        # Modification-based: brand-new files merge only under owned
        # overlap (reconciled B3 rule), so the strip pin modifies an
        # EXISTING file. The old lstrip("./") normalized owned ".foo"
        # to "foo" and merged the tamper; _normalise_slice_path
        # keeps ".foo".
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "foo").write_text("orig\n")
            scoped = Path(tmp) / "scoped"
            scoped.mkdir()
            (scoped / "foo").write_text("evil\n")
            with self.assertRaises(harness.MixedJobUnsplittable):
                harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "mimo", {"status": "ok"},
                    [".foo"])
            self.assertEqual((ws / "foo").read_text(), "orig\n")


class MergeRestoreTests(unittest.TestCase):
    """F1: a truncating copy that raises must restore the original."""

    def test_copy_exception_restores_original(self):
        import tempfile
        worker = Path(tempfile.mkdtemp(prefix="leadd-w-"))
        ws = Path(tempfile.mkdtemp(prefix="leadd-ws-"))
        self.addCleanup(shutil.rmtree, str(worker), True)
        self.addCleanup(shutil.rmtree, str(ws), True)
        (worker / "a.md").write_text("new-a\n")
        (worker / "b.md").write_text("new-b\n")
        (ws / "a.md").write_text("orig-a\n")
        (ws / "b.md").write_bytes(b"orig-b\n")
        real_copy2 = harness._replace_file_copy

        def _faulting_copy2(src, dst, *args, **kwargs):
            # Fault ONLY the workspace-destined forward copy: staging and
            # restore copies touch the cfm-merge backup dir and must stay
            # healthy, or the fault fires before the merge and the test
            # cannot discriminate the copy-exception restore.
            if (str(src).endswith("b.md") and str(dst).endswith("b.md")
                    and "cfm-merge-" not in str(src)
                    and "cfm-merge-" not in str(dst)):
                with open(dst, "wb") as handle:
                    handle.write(b"PART")
                raise IOError("injected disk-full mid-copy")
            return real_copy2(src, dst, *args, **kwargs)

        import crewforeman_mcp.harness as hmod
        saved = hmod._replace_file_copy
        hmod._replace_file_copy = _faulting_copy2
        try:
            copied, failed = harness._merge_worker_files(
                str(worker), ["a.md", "b.md"], str(ws))
        finally:
            hmod._replace_file_copy = saved
        self.assertEqual(copied, [])
        self.assertEqual(failed, ["b.md"])
        self.assertEqual((ws / "a.md").read_text(), "orig-a\n",
                         "applied a.md must roll back")
        self.assertEqual((ws / "b.md").read_bytes(), b"orig-b\n",
                         "truncated b.md must restore (pre-fix: b'PART')")


if __name__ == "__main__":
    unittest.main()
