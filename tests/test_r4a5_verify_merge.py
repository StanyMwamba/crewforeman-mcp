"""Round 4a-5 slice W1-1: full verification + staged merge with rollback.

Covers REVIEW_CODEX_R4A4 BLOCKING item R4A3 R3 #2 (verifier + merge):

1. deletion of an UNASSIGNED file is rejected (old code only flagged
   deletions covered by the worker's own assignment);
2. symlink entries are handled, not skipped (old code dropped them from
   the snapshot, so a worker could plant a link invisibly);
3. a failed merge leaves nothing behind (old code kept earlier copies
   in the shared workspace: staged merge with rollback);
4. happy path still merges (control).

``TestVerifyMerge`` dispatches a real two-vendor mixed job through
private ``_dispatch_mixed_workers`` with hermetic worker spies -- the
whole R4a suite's stand-in for fake-CLI launches: handlers write into
the private tree they are given, like a real adapter would, and return
adapter-shaped results (status/answer/vendor/tokens/cost/output_files).
``TestVerifyMergePublicEntry`` drives the four core regressions through
public ``run_harness`` job submission (mixed job + PLAN.json + fake
binaries; the spy still plants the mutations a fake CLI cannot
produce) and asserts the run-record outcome.  Every regression fails
on the old code (reports ``ok`` and merges, or leaves the first copy
behind); guards pass before and after.
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from deepseek_mcp import harness as H


class _Cfg(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


def _real_bin(bin_root, name="r4a5-dsh"):
    """Real (never launched: ``_execute_once`` is stubbed) dsh stand-in."""
    path = Path(bin_root) / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    try:
        path.chmod(path.stat().st_mode | 0o111)
    except OSError:
        pass
    return str(path)


def _bogus_cfg(bin_root=None, **extra):
    if bin_root is not None and "dsh_bin" not in extra:
        extra = dict(extra, dsh_bin=_real_bin(bin_root))
    cfg = _Cfg({
        "dsh_bin": "/nonexistent/dsh-for-r4a5-tests",
        "dsh_provider": "deepseek",
        "dsh_model": "deepseek-flash",
        "mimo_bin": "/nonexistent/mimo-for-r4a5-tests",
        "mimo_default_model": "mimo-default",
        "os_sandbox": "off",
        "timeout": 60,
    })
    cfg.update(extra)
    return cfg


def _workers(*providers):
    return H.parse_workers({"workers": [
        {"provider": p, "agents": 1} for p in providers]})


def _slice(name, writes):
    return {"name": name, "goal": "produce %s" % name,
            "write_set": list(writes)}


def _ok_result(output_files):
    return {"status": "ok", "answer": "done", "vendor": "dsh",
            "tokens_in": 1, "tokens_out": 1,
            "estimated_cost_usd": 0.0,
            "output_files": list(output_files)}


def _error_text(merged):
    return " | ".join(
        str(e.get("error")) for e in (merged.get("errors") or []))


class TestVerifyMerge(unittest.TestCase):
    """Full per-worker verification and atomic merge (R4A3 R3 #2)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a5-verify-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.orig = H._execute_once
        self.addCleanup(lambda: setattr(H, "_execute_once", self.orig))

    def _install(self, handler):
        def spy(cfg, workspace, task, **kw):
            label = kw.get("label")
            if ("Reply with exactly READY" in str(task or "")
                    or label == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            # Handlers write into the workspace the worker was given
            # (its private tree), like a real adapter would.
            return handler(label, task, workspace)
        H._execute_once = spy

    def _dispatch(self, slices):
        return H._dispatch_mixed_workers(
            _bogus_cfg(str(self.root), state_dir=str(self.root)),
            str(self.workspace), "Build it.",
            _workers("mimo", "deepseek"), run={},
            slices=[dict(s) for s in slices], exec_kwargs={})

    def test_unsuccessful_attempts_cannot_publish_assigned_files(self):
        def handler(label, task, workspace):
            if "mimo" in str(label):
                (Path(workspace) / "draft.txt").write_text("unfinished")
                return {"status": "error", "error": "worker failed", "exit_code": 1}
            (Path(workspace) / "ready.txt").write_text("complete")
            return _ok_result(["ready.txt"])

        self._install(handler)
        result = self._dispatch([_slice("draft", ["draft.txt"]), _slice("ready", ["ready.txt"])])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["unfinished_slices"], ["draft"])
        self.assertFalse((self.workspace / "draft.txt").exists())
        self.assertEqual((self.workspace / "ready.txt").read_text(), "complete")

    def test_successful_retry_cannot_claim_failed_attempts_bytes(self):
        attempts = []

        def handler(label, task, workspace):
            if "mimo" in str(label):
                attempts.append(label)
                if len(attempts) == 1:
                    (Path(workspace) / "draft.txt").write_text("unfinished")
                    return {"status": "error", "error": "worker failed", "exit_code": 1}
                return _ok_result(["draft.txt"])
            (Path(workspace) / "ready.txt").write_text("complete")
            return _ok_result(["ready.txt"])

        self._install(handler)
        result = self._dispatch([_slice("draft", ["draft.txt"]), _slice("ready", ["ready.txt"])])
        self.assertGreater(len(attempts), 1)
        self.assertEqual(result["unfinished_slices"], ["draft"])
        self.assertFalse((self.workspace / "draft.txt").exists())

    def test_unassigned_deletion_rejected(self):
        (self.workspace / "shared.txt").write_text(
            "shared\n", encoding="utf-8")

        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                # Retry-safe: a failed worker re-runs in its own tree.
                if os.path.lexists(here / "shared.txt"):
                    os.remove(here / "shared.txt")
            else:
                (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md"]),
                                 _slice("part-b", ["b.md"])])
        self.assertEqual(
            merged.get("status"), "partial",
            "deleting an unassigned file must fail the worker "
            "(old code accepted it)")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a"])
        self.assertIn("shared.txt", _error_text(merged),
                      "the failure must name the deleted file")
        self.assertFalse((self.workspace / "a.md").exists(),
                         "a failed worker contributes nothing")
        self.assertTrue((self.workspace / "shared.txt").exists(),
                        "the shared original is untouched")
        self.assertTrue((self.workspace / "b.md").exists(),
                        "the healthy sibling still merges")

    def test_symlink_entry_rejected_not_skipped(self):
        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                # Retry-safe: a failed worker re-runs in its own tree.
                if os.path.lexists(here / "evil-link"):
                    os.unlink(here / "evil-link")
                os.symlink("a.md", here / "evil-link")
            else:
                (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md"]),
                                 _slice("part-b", ["b.md"])])
        self.assertEqual(
            merged.get("status"), "partial",
            "a planted symlink must fail the worker "
            "(old code skipped links in the snapshot)")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a"])
        self.assertIn("evil-link", _error_text(merged),
                      "the failure must name the link")
        self.assertFalse((self.workspace / "a.md").exists(),
                         "a failed worker contributes nothing")
        self.assertFalse((self.workspace / "evil-link").exists(),
                         "the link itself must never merge")
        self.assertTrue((self.workspace / "b.md").exists(),
                        "the healthy sibling still merges")

    def test_failed_merge_leaves_nothing_behind(self):
        # part-a owns two files; the second collides with a pre-existing
        # in-workspace symlink, so its merge copy deterministically fails
        # AFTER the first copy has landed (the link resolves INSIDE the
        # workspace, so the pre-dispatch outside-link scan passes; the
        # seed skips links; the merge refuses lexists+islink).  The merge
        # must roll the first copy back.  (W2: replaced the chmod-0
        # trigger, which is a no-op for root and non-hermetic.)
        os.symlink("a.md", self.workspace / "b.md")

        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                # The seed preserves the in-workspace b.md link: replace
                # it with a real file so the merge genuinely collides
                # with the pre-existing destination symlink.
                if os.path.islink(here / "b.md"):
                    os.unlink(here / "b.md")
                (here / "b.md").write_text("b\n", encoding="utf-8")
            else:
                (here / "c.md").write_text("c\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md", "c.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md", "b.md"]),
                                 _slice("part-b", ["c.md"])])
        self.assertIn("b.md", _error_text(merged),
                      "precondition: the link-blocked file must fail the merge")
        self.assertEqual(merged.get("status"), "partial")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a"])
        self.assertFalse((self.workspace / "a.md").exists(),
                         "a failed merge must roll back earlier copies "
                         "(old code left a.md behind)")
        self.assertTrue(os.path.islink(self.workspace / "b.md"),
                        "the pre-existing destination link is refused, "
                        "never followed or replaced")
        self.assertTrue((self.workspace / "c.md").exists(),
                        "the healthy sibling still merges")

    def test_failed_merge_restores_original(self):
        # Rollback restores content, not just absence: a.md is overwritten
        # mid-merge, then b.md fails (pre-existing destination link), so
        # a.md must read back its pre-merge bytes.
        (self.workspace / "a.md").write_text("orig\n", encoding="utf-8")
        os.symlink("a.md", self.workspace / "b.md")

        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("new\n", encoding="utf-8")
                # The seed preserves the in-workspace b.md link: replace
                # it with a real file so the merge genuinely collides
                # with the pre-existing destination symlink.
                if os.path.islink(here / "b.md"):
                    os.unlink(here / "b.md")
                (here / "b.md").write_text("b\n", encoding="utf-8")
            else:
                (here / "c.md").write_text("c\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md", "c.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md", "b.md"]),
                                 _slice("part-b", ["c.md"])])
        self.assertEqual(merged.get("status"), "partial")
        self.assertEqual((self.workspace / "a.md").read_text(
            encoding="utf-8"), "orig\n",
            "rollback must restore the pre-merge original "
            "(old code left the partial overwrite behind)")
        self.assertTrue(os.path.islink(self.workspace / "b.md"))
        self.assertTrue((self.workspace / "c.md").exists(),
                        "the healthy sibling still merges")

    def test_failed_copy_restores_original(self):
        # F36/P1: a truncating forward copy that raises must restore the
        # staged original at once (or drop the partial new file) -- the
        # failing rel never reaches _applied, so rollback cannot save it.
        # Only the workspace-destined forward copy of b.md is sabotaged
        # (staging and restore copies are backup-side and stay healthy);
        # the fault persists across the worker retry, so the outcome is
        # deterministic.  Old code kept b'PART' and destroyed the original.
        (self.workspace / "b.md").write_text(
            "orig-b\n", encoding="utf-8")

        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                (here / "b.md").write_text(
                    "new-b-content-long\n", encoding="utf-8")
            else:
                (here / "c.md").write_text("c\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md", "c.md"])

        self._install(handler)
        real_copy2 = H._replace_file_copy
        target = str(self.workspace / "b.md")

        def sabotage(src, dst, *args, **kwargs):
            if (str(dst) == target
                    and "cfm-merge-" not in str(src)):
                with open(str(dst), "wb") as handle:
                    handle.write(b"PART")
                raise OSError("simulated disk-full mid-copy")
            return real_copy2(src, dst, *args, **kwargs)

        H._replace_file_copy = sabotage
        try:
            merged = self._dispatch([_slice("part-a", ["a.md", "b.md"]),
                                     _slice("part-b", ["c.md"])])
        finally:
            H._replace_file_copy = real_copy2
        self.assertEqual(merged.get("status"), "partial")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a"])
        with open(str(self.workspace / "b.md"), "rb") as handle:
            self.assertEqual(
                handle.read(), b"orig-b\n",
                "a failed forward copy must restore the staged original "
                "(old code left b'PART' behind)")
        self.assertFalse((self.workspace / "a.md").exists(),
                         "a failed merge must roll back earlier copies")
        self.assertTrue((self.workspace / "c.md").exists(),
                        "the healthy sibling still merges")

    def test_f1_parent_dir_absence_on_rollback(self):
        # F1-5 (crew-2 p2): rollback must recreate a parent directory that
        # vanished mid-merge before restoring the staged original.
        # Fail-old: ws/sub/orig.md is lost entirely (restore copy raises
        # FileNotFoundError on the missing parent and is swallowed).
        wroot = self.root / "f1-worker2"
        ws = self.root / "f1-ws2"
        (wroot / "sub").mkdir(parents=True, exist_ok=True)
        (ws / "sub").mkdir(parents=True, exist_ok=True)
        (wroot / "sub" / "orig.md").write_text("new\n", encoding="utf-8")
        (wroot / "b.md").write_text("b\n", encoding="utf-8")
        (ws / "sub" / "orig.md").write_text("orig\n", encoding="utf-8")
        real_copy2 = H._replace_file_copy
        wroot_r = os.path.realpath(str(wroot))
        ws_s = str(ws)

        def flaky(src, dst, *a, **k):
            if (os.path.realpath(str(src)).startswith(wroot_r)
                    and os.path.basename(str(dst)) == "b.md"):
                shutil.rmtree(os.path.join(ws_s, "sub"),
                              ignore_errors=True)
                raise IOError("injected failure + parent removed")
            return real_copy2(src, dst, *a, **k)

        H._replace_file_copy = flaky
        try:
            copied, failed = H._merge_worker_files(
                str(wroot), ["sub/orig.md", "b.md"], str(ws))
        finally:
            H._replace_file_copy = real_copy2
        self.assertEqual(copied, [],
                         "a failed merge must report copied==[]")
        self.assertIn("b.md", failed)
        self.assertTrue(os.path.lexists(ws / "sub" / "orig.md"),
                        "rollback must recreate the parent dir and restore "
                        "the original (old code loses the file)")
        self.assertEqual(
            (ws / "sub" / "orig.md").read_text(encoding="utf-8"), "orig\n")

    def test_double_fault_warns_on_stderr(self):
        # Lead-F (p2): when the forward copy AND every restore fail, the
        # rollback is incomplete and must say so on stderr (P3).  The
        # fault below truncates v.txt then raises, and breaks all
        # restore copies (backup-side sources); nothing is recoverable
        # but the loss must be loud, not silent.
        # Fail-old: stderr is empty while both originals are lost.
        import io
        from contextlib import redirect_stderr
        wroot = self.root / "f1-worker3"
        ws = self.root / "f1-ws3"
        wroot.mkdir(parents=True, exist_ok=True)
        ws.mkdir(parents=True, exist_ok=True)
        (wroot / "k.txt").write_text("new-k\n", encoding="utf-8")
        (wroot / "v.txt").write_text("new-v\n", encoding="utf-8")
        (ws / "k.txt").write_text("orig-k\n", encoding="utf-8")
        (ws / "v.txt").write_text("orig-v\n", encoding="utf-8")
        real_copy2 = H._replace_file_copy
        wroot_r = os.path.realpath(str(wroot)) + os.sep

        def flaky(src, dst, *a, **k):
            s = str(src)
            if "cfm-merge-" in s:
                raise IOError("injected restore failure")
            if (os.path.realpath(s).startswith(wroot_r)
                    and str(dst).endswith("v.txt")):
                with open(str(dst), "w", encoding="utf-8") as f:
                    f.write("PARTIAL-V")
                raise IOError("injected forward failure on v.txt")
            return real_copy2(src, dst, *a, **k)

        buf = io.StringIO()
        H._replace_file_copy = flaky
        try:
            with redirect_stderr(buf):
                copied, failed = H._merge_worker_files(
                    str(wroot), ["k.txt", "v.txt"], str(ws))
        finally:
            H._replace_file_copy = real_copy2
        self.assertEqual(copied, [])
        self.assertIn("v.txt", failed)
        self.assertIn("merge rollback incomplete", buf.getvalue(),
                      "a double fault must warn on stderr (old code "
                      "loses both originals silently)")

    def test_rollback_removes_created_parents(self):
        # Lead-F (p2): parents created by a failed merge must not
        # survive the rollback as empty directory residue (P2).
        # Fail-old: newdir/ is left behind.
        wroot = self.root / "f1-worker4"
        ws = self.root / "f1-ws4"
        (wroot / "newdir" / "sub").mkdir(parents=True, exist_ok=True)
        ws.mkdir(parents=True, exist_ok=True)
        (wroot / "newdir" / "sub" / "file.txt").write_text(
            "DATA\n", encoding="utf-8")
        copied, failed = H._merge_worker_files(
            str(wroot), ["newdir/sub/file.txt", "missing.txt"], str(ws))
        self.assertEqual(copied, [])
        self.assertEqual(failed, ["missing.txt"])
        self.assertFalse(os.path.lexists(ws / "newdir"),
                         "rolled-back merge must remove created parents "
                         "(old code leaves newdir/ behind)")

    def test_failed_rel_parents_removed(self):
        # Lead-F (p2): a rel that fails its forward copy never reaches
        # _applied, so its own created parents need explicit cleanup
        # (F2-1 B5).  Fail-old: newfail/ survives.
        wroot = self.root / "f1-worker5"
        ws = self.root / "f1-ws5"
        (wroot / "newfail" / "sub").mkdir(parents=True, exist_ok=True)
        ws.mkdir(parents=True, exist_ok=True)
        (wroot / "newfail" / "sub" / "file.txt").write_text(
            "DATA9\n", encoding="utf-8")
        real_copy2 = shutil.copy2

        def flaky(src, dst, *a, **k):
            raise IOError("injected forward failure")

        shutil.copy2 = flaky
        try:
            copied, failed = H._merge_worker_files(
                str(wroot), ["newfail/sub/file.txt"], str(ws))
        finally:
            shutil.copy2 = real_copy2
        self.assertEqual(copied, [])
        self.assertEqual(failed, ["newfail/sub/file.txt"])
        self.assertFalse(os.path.lexists(ws / "newfail"),
                         "a failed rel must not leave its parents behind")

    def test_dir_at_destination_refused(self):
        # A file rel colliding with a pre-existing directory at the merge
        # destination is refused (W2 D1): copying *into* the directory
        # would create dst/basename, which rollback would then delete
        # instead of restore.  The directory holds only an empty subdir
        # so no baseline file is deleted by the worker's rebuild.
        (self.workspace / "a.md" / "keep").mkdir(parents=True)

        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                # Retry-safe: a failed worker re-runs in its own tree,
                # where a.md is already the replacement file.
                target = here / "a.md"
                if os.path.islink(target) or os.path.isfile(target):
                    os.unlink(target)
                elif os.path.isdir(target):
                    shutil.rmtree(target)
                (here / "a.md").write_text("a\n", encoding="utf-8")
            else:
                (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md"]),
                                 _slice("part-b", ["b.md"])])
        self.assertEqual(
            merged.get("status"), "partial",
            "a file colliding with a destination directory must fail "
            "(old code copied into the directory)")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a"])
        self.assertFalse(os.path.lexists(self.workspace / "a.md" / "a.md"),
                         "nothing may be created inside the directory")
        self.assertTrue((self.workspace / "a.md" / "keep").is_dir(),
                        "the pre-existing directory is untouched")
        self.assertTrue((self.workspace / "b.md").exists(),
                        "the healthy sibling still merges")

    def test_fifo_special_rejected(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("fifo unavailable on this platform (Windows)")
            return

        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                # Retry-safe: a failed worker re-runs in its own tree.
                if os.path.lexists(here / "evil-fifo"):
                    os.unlink(here / "evil-fifo")
                os.mkfifo(here / "evil-fifo")
            else:
                (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md"]),
                                 _slice("part-b", ["b.md"])])
        self.assertEqual(
            merged.get("status"), "partial",
            "a planted fifo must fail the worker "
            "(old code skipped non-regular entries)")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a"])
        self.assertIn("evil-fifo", _error_text(merged),
                      "the failure must name the special file")
        self.assertFalse((self.workspace / "a.md").exists())
        self.assertFalse(os.path.lexists(self.workspace / "evil-fifo"),
                         "the fifo itself must never merge")
        self.assertTrue((self.workspace / "b.md").exists(),
                        "the healthy sibling still merges")

    def test_dangling_symlink_rejected(self):
        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                # Retry-safe: a failed worker re-runs in its own tree.
                if os.path.lexists(here / "evil-dangle"):
                    os.unlink(here / "evil-dangle")
                os.symlink("nonexistent-r4a5-target-xyz",
                           here / "evil-dangle")
            else:
                (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md"]),
                                 _slice("part-b", ["b.md"])])
        self.assertEqual(
            merged.get("status"), "partial",
            "a dangling symlink must fail the worker, not vanish "
            "from the snapshot")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a"])
        self.assertIn("evil-dangle", _error_text(merged))
        self.assertFalse((self.workspace / "a.md").exists())
        self.assertFalse(os.path.lexists(self.workspace / "evil-dangle"))
        self.assertTrue((self.workspace / "b.md").exists(),
                        "the healthy sibling still merges")

    def test_absolute_symlink_rejected(self):
        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                # Retry-safe: a failed worker re-runs in its own tree.
                if os.path.lexists(here / "evil-abs"):
                    os.unlink(here / "evil-abs")
                os.symlink("/etc/hostname", here / "evil-abs")
            else:
                (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md"]),
                                 _slice("part-b", ["b.md"])])
        self.assertEqual(
            merged.get("status"), "partial",
            "an absolute-target symlink must fail the worker")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a"])
        self.assertIn("evil-abs", _error_text(merged))
        self.assertFalse((self.workspace / "a.md").exists())
        self.assertFalse(os.path.lexists(self.workspace / "evil-abs"))
        self.assertTrue((self.workspace / "b.md").exists(),
                        "the healthy sibling still merges")

    def test_unassigned_nested_deletion_rejected(self):
        (self.workspace / "sub").mkdir(parents=True, exist_ok=True)
        (self.workspace / "sub" / "shared.txt").write_text(
            "shared\n", encoding="utf-8")

        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                # Retry-safe: a failed worker re-runs in its own tree.
                if os.path.lexists(here / "sub" / "shared.txt"):
                    os.remove(here / "sub" / "shared.txt")
            else:
                (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md"]),
                                 _slice("part-b", ["b.md"])])
        self.assertEqual(
            merged.get("status"), "partial",
            "deleting a nested unassigned file must fail the worker")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a"])
        self.assertIn("shared.txt", _error_text(merged))
        self.assertFalse((self.workspace / "a.md").exists())
        self.assertTrue((self.workspace / "sub" / "shared.txt").exists(),
                        "the shared original is untouched")
        self.assertTrue((self.workspace / "b.md").exists(),
                        "the healthy sibling still merges")

    def test_empty_assignment_writes_nothing(self):
        # Guard (passes pre- and post-patch): a worker that produces
        # nothing fails without breaking its sibling.
        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                return _ok_result([])
            (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["b.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md"]),
                                 _slice("part-b", ["b.md"])])
        self.assertEqual(merged.get("status"), "partial")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a"])
        self.assertTrue((self.workspace / "b.md").exists(),
                        "the healthy sibling still merges")

    def test_log_only_write_still_fails(self):
        # Guard (passes pre- and post-patch): adapter-logged files never
        # satisfy an assignment, and never merge.
        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "scratch.log").write_text("x\n", encoding="utf-8")
                out = _ok_result([])
                out["session_logs"] = ["scratch.log"]
                return out
            (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["b.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md"]),
                                 _slice("part-b", ["b.md"])])
        self.assertEqual(merged.get("status"), "partial")
        self.assertEqual(sorted(merged.get("unfinished_slices") or []),
                         ["part-a"])
        self.assertFalse(os.path.lexists(self.workspace / "scratch.log"),
                         "log-only output must never merge")
        self.assertTrue((self.workspace / "b.md").exists(),
                        "the healthy sibling still merges")

    def test_happy_path_merges(self):
        # Stale files pre-date dispatch: each worker must still produce
        # its own slice mid-run; both land in the shared workspace.
        (self.workspace / "a.md").write_text("stale-a\n", encoding="utf-8")
        (self.workspace / "b.md").write_text("stale-b\n", encoding="utf-8")

        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
            else:
                (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md"])

        self._install(handler)
        merged = self._dispatch([_slice("part-a", ["a.md"]),
                                 _slice("part-b", ["b.md"])])
        self.assertEqual(merged.get("status"), "ok")
        self.assertEqual(merged.get("unfinished_slices"), [])
        self.assertEqual((self.workspace / "a.md").read_text(
            encoding="utf-8"), "a\n")
        self.assertEqual((self.workspace / "b.md").read_text(
            encoding="utf-8"), "b\n")


class TestVerifyMergePublicEntry(unittest.TestCase):
    """Core regressions through the PUBLIC job-submission entry.

    R3 spec B1: the hermetic tests above drive private
    ``_dispatch_mixed_workers`` directly.  These four drive the same
    worker behaviors through public ``run_harness`` (mixed job +
    PLAN.json slices + fake binaries, none launched: the spy plants
    the mutations a fake CLI cannot produce deterministically) and
    assert the coarse run-record outcome.  Fail-old: pre-patch code
    reports ``ok`` and merges, so the ``partial`` + absence assertions
    fail on the pristine tree.
    """

    def setUp(self):
        try:
            from tests.fakes import base_env as dsh_base_env
            from tests.fakes import write_fake_dsh
            from tests.mimo_fakes import base_env as mimo_base_env
            from tests.mimo_fakes import write_fake_mimo
        except ImportError:
            from fakes import base_env as dsh_base_env
            from fakes import write_fake_dsh
            from mimo_fakes import base_env as mimo_base_env
            from mimo_fakes import write_fake_mimo
        from unittest import mock as _mock
        from deepseek_mcp.config import load_config as _load
        self._mock = _mock
        self.root = Path(tempfile.mkdtemp(prefix="r4a5-verify-pub-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.fake_dsh = write_fake_dsh(self.root / "fake-dsh")
        self.fake_mimo = self.root / "fake-mimo"
        write_fake_mimo(self.fake_mimo, mode="ok")
        self.env = dsh_base_env(self.root, fake_dsh=self.fake_dsh,
                                sessions=self.root / "sessions")
        self.env.update(mimo_base_env(self.root,
                                      fake_mimo=self.fake_mimo))
        self.env.update({
            "DSH_LIVE_SCALING": "0",
            "DSH_AUTO_SKILLS": "off",
            "DSH_RETRY_BACKOFF_BASE_SECONDS": "0",
            "DSH_RETRY_BACKOFF_CAP_SECONDS": "0",
            "DSH_REVIEW_PREFLIGHT": "0",
        })
        self.cfg = _load(config_path=self.root / "config.json",
                         env=self.env)
        self.orig = H._execute_once
        self.addCleanup(lambda: setattr(H, "_execute_once", self.orig))

    def _install(self, handler):
        def spy(cfg, workspace, task, **kw):
            label = kw.get("label")
            if ("Reply with exactly READY" in str(task or "")
                    or label == "builder-probe"):
                return {"status": "ok", "answer": "READY"}
            return handler(label, task, workspace)
        H._execute_once = spy

    def _run_mixed(self, slices):
        import json as _json
        (self.workspace / "PLAN.json").write_text(_json.dumps(
            {"slices": [dict(s) for s in slices]}), encoding="utf-8")
        with self._mock.patch.dict(os.environ, self.env, clear=False):
            try:
                _text, run, _path = H.run_harness(
                    {"prompt": "Build it.",
                     "workspace": str(self.workspace),
                     "workers": [{"provider": "mimo", "agents": 1},
                                 {"provider": "deepseek", "agents": 1}],
                     "subagents": 0,
                     "quality": False,
                     "independent_review": False},
                    self.cfg)
            except (RuntimeError, SystemExit):
                run = None
        if isinstance(run, dict):
            return run
        # A failed worker makes run_harness raise after saving: read the
        # saved record (the honest outcome) instead.
        runs = sorted((self.root / "runs").glob("*.json"))
        if len(runs) != 1:
            self.fail("expected one saved run record, found %r" % (runs,))
        saved = _json.loads(runs[0].read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            self.fail("public mixed job left no readable run record")
        return saved

    def test_public_unassigned_deletion_rejected(self):
        (self.workspace / "shared.txt").write_text(
            "shared\n", encoding="utf-8")

        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                if os.path.lexists(here / "shared.txt"):
                    os.remove(here / "shared.txt")
            else:
                (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md"])

        self._install(handler)
        run = self._run_mixed([_slice("part-a", ["a.md"]),
                               _slice("part-b", ["b.md"])])
        # run_harness maps a failed mixed build to run status error
        # (the dispatch-level partial contract is asserted hermetically).
        self.assertEqual(run.get("status"), "error")
        self.assertEqual((self.workspace / "shared.txt").read_text(
            encoding="utf-8"), "shared\n")
        self.assertFalse((self.workspace / "a.md").exists())
        self.assertTrue((self.workspace / "b.md").exists())

    def test_public_symlink_rejected(self):
        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                if os.path.lexists(here / "evil-link"):
                    os.unlink(here / "evil-link")
                os.symlink("a.md", here / "evil-link")
            else:
                (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md"])

        self._install(handler)
        run = self._run_mixed([_slice("part-a", ["a.md"]),
                               _slice("part-b", ["b.md"])])
        # run_harness maps a failed mixed build to run status error
        # (the dispatch-level partial contract is asserted hermetically).
        self.assertEqual(run.get("status"), "error")
        self.assertFalse((self.workspace / "evil-link").exists())
        self.assertFalse((self.workspace / "a.md").exists())
        self.assertTrue((self.workspace / "b.md").exists())

    def test_public_dotfile_symlink_rejected(self):
        # R3 B3: a dotfile link is an attack, not noise.
        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                if os.path.lexists(here / ".evil-link"):
                    os.unlink(here / ".evil-link")
                os.symlink("a.md", here / ".evil-link")
            else:
                (here / "b.md").write_text("b\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md"])

        self._install(handler)
        run = self._run_mixed([_slice("part-a", ["a.md"]),
                               _slice("part-b", ["b.md"])])
        # run_harness maps a failed mixed build to run status error
        # (the dispatch-level partial contract is asserted hermetically).
        self.assertEqual(run.get("status"), "error")
        self.assertFalse((self.workspace / ".evil-link").exists())
        self.assertFalse((self.workspace / "a.md").exists())
        self.assertTrue((self.workspace / "b.md").exists())

    def test_public_failed_merge_rolls_back(self):
        os.symlink("a.md", self.workspace / "b.md")

        def handler(label, task, workspace):
            here = Path(workspace)
            if "mimo" in str(label or ""):
                (here / "a.md").write_text("a\n", encoding="utf-8")
                if os.path.islink(here / "b.md"):
                    os.unlink(here / "b.md")
                (here / "b.md").write_text("b\n", encoding="utf-8")
            else:
                (here / "c.md").write_text("c\n", encoding="utf-8")
            return _ok_result(["a.md", "b.md", "c.md"])

        self._install(handler)
        run = self._run_mixed([_slice("part-a", ["a.md", "b.md"]),
                               _slice("part-b", ["c.md"])])
        # run_harness maps a failed mixed build to run status error
        # (the dispatch-level partial contract is asserted hermetically).
        self.assertEqual(run.get("status"), "error")
        self.assertFalse((self.workspace / "a.md").exists())
        self.assertTrue((self.workspace / "c.md").exists())


class ValidatePartitionSymlinkTests(unittest.TestCase):
    """R7-F2: write sets passing THROUGH an outside symlink must refuse."""

    def _ws(self, tmp):
        ws = os.path.join(tmp, "ws")
        os.makedirs(ws)
        return ws

    def test_outside_symlink_pass_through_refused(self):
        # extlink -> /outside exists; the leaf evil.txt does not.  The
        # old leaf-only lexists check accepted this (returned None).
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._ws(tmp)
            outside = os.path.join(tmp, "outside")
            os.makedirs(outside)
            os.symlink(outside, os.path.join(ws, "extlink"))
            err = H._validate_partition(
                [{"name": "s", "write_set": ["extlink/evil.txt"]}],
                workspace=ws)
            self.assertIsNotNone(
                err, "write set through an outside symlink was accepted")
            self.assertIn("symlink escape", err)

    def test_outside_symlink_nested_pass_through_refused(self):
        # Same hole one level deeper: sub/link -> /outside.
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._ws(tmp)
            outside = os.path.join(tmp, "outside")
            os.makedirs(outside)
            os.makedirs(os.path.join(ws, "sub"))
            os.symlink(outside, os.path.join(ws, "sub", "link"))
            err = H._validate_partition(
                [{"name": "s", "write_set": ["sub/link/evil.txt"]}],
                workspace=ws)
            self.assertIsNotNone(
                err, "nested write set through an outside link accepted")
            self.assertIn("symlink escape", err)

    def test_in_tree_symlink_pass_through_accepted(self):
        # Guard against over-refusal: in-tree links keep accepting.
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._ws(tmp)
            os.makedirs(os.path.join(ws, "sub"))
            os.symlink(os.path.join(ws, "sub"),
                       os.path.join(ws, "inlink"))
            self.assertIsNone(H._validate_partition(
                [{"name": "s", "write_set": ["inlink/f.txt"]}],
                workspace=ws))

    def test_plain_new_path_accepted(self):
        # Guard: non-existent plain paths still accept (the worker may
        # legitimately create them as directories).
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._ws(tmp)
            self.assertIsNone(H._validate_partition(
                [{"name": "s", "write_set": ["plain/new.txt"]}],
                workspace=ws))


class MergeVendorResultsEdgeTests(unittest.TestCase):
    """R7-F3/F4: empty merge errors; skipped non-dicts never dilute."""

    def _res(self, status, vendor="mimo", **kw):
        res = {"status": status, "vendor": vendor}
        res.update(kw)
        return res

    def test_empty_merge_is_error(self):
        merged = H.merge_vendor_results([])
        self.assertEqual(merged["status"], "error")
        self.assertTrue(merged["errors"])

    def test_all_skipped_merge_is_error(self):
        merged = H.merge_vendor_results([None, "x"])
        self.assertEqual(merged["status"], "error")

    def test_error_plus_skipped_is_error_not_partial(self):
        merged = H.merge_vendor_results(
            [self._res("error", error="boom"), None])
        self.assertEqual(merged["status"], "error")
        self.assertEqual(len(merged["errors"]), 1)

    def test_ok_plus_skipped_stays_ok(self):
        merged = H.merge_vendor_results(
            [self._res("ok", answer="x"), None])
        self.assertEqual(merged["status"], "ok")
        self.assertEqual(len(merged["answers"]), 1)

    def test_all_skipped_status_dicts_is_error_not_vacuous_ok(self):
        # R11 c2-F1: counted dicts with status "skipped" carry no
        # answers and no errors; the merge must error, never report
        # a vacuous ok.  Fails pre-fix (status "ok").
        merged = H.merge_vendor_results(
            [self._res("skipped", vendor="dsh"),
             self._res("skipped", vendor="muse")])
        self.assertEqual(merged["status"], "error")
        self.assertTrue(merged["errors"])
        single = H.merge_vendor_results([self._res("skipped")])
        self.assertEqual(single["status"], "error")

    def test_error_plus_skipped_status_dict_is_partial(self):
        # A skipped-status dict beside a real error keeps partial
        # (the recorded error is not diluted).
        merged = H.merge_vendor_results(
            [self._res("error", error="boom"), self._res("skipped")])
        self.assertEqual(merged["status"], "partial")
        self.assertEqual(len(merged["errors"]), 1)


if __name__ == "__main__":
    unittest.main()
