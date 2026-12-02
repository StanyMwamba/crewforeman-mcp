"""W1-4 R4A5: mixed-crosscheck isolation + executor (Codex R4A4 BLOCKING x2).

Covers:

(a) R4A3 mixed crosscheck NOT FIXED -- fixes run in the shared writable
    checkout (a later vendor can overwrite a sibling's code or evidence) and
    initial dispatch falls back to the global contract when part ownership
    cannot be mapped. Fix: require a valid ownership mapping, run fixes in
    separate scoped checkouts, validate each diff and evidence file before
    merging.
(b) NEW executor -- mixed crosscheck fixes keep only the target from the
    resolved ``(target, transport, dsh_bin, force_dsh)`` executor, so a dsh
    fix can reselect the Muse adapter when ``dsh_bin`` is a Muse-named
    wrapper; target-resolution failure falls back to the global builder.
    Fix: carry the complete resolved executor into every fix phase and
    surface target-resolution failures; verify argv and successful execution
    for each vendor's fix.

Design: stdlib ``unittest`` only, no network, no paid calls.  Three
evidence layers, honestly labelled: (1) behavioural tests driving the
REAL fix-phase functions (``_mixed_worker_target``, scoped checkout,
``_execute_once``, ``_xcheck_validate_and_merge``) -- the W1 argv tests
use tiny shell scripts, the R3 ``R3FixPhaseRealFakes`` tests use the
repo's real fake ``mimo``/``dsh`` CLIs and assert each vendor's fix
launches its own binary and merges; (2) source anchors pinning the
``run_harness`` fix loop to the scoped/executor-carrying implementation
(wiring tripwires, not behavioural proof); (3) direct validator/grouping
refusal tests.  Full ``run_harness`` crosscheck-mode e2e is infeasible
in-process (no fake CLI emits structured findings, so the fix loop is
unreachable via the public entry).  The suite FAILS on pre-patch code
(shared-workspace fix, ``target_v or builder_target`` fallback,
mapping-miss fallback, loose validator) and passes once fixed.
"""

import inspect
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import crewforeman_mcp.harness as harness  # noqa: E402
from crewforeman_mcp.config import Config  # noqa: E402

HARNESS_PATH = REPO / "crewforeman_mcp" / "harness.py"
HARNESS_SRC = HARNESS_PATH.read_text()


def _run_fix_block():
    """Source window of the mixed ``_run_fix`` helper inside run_harness."""
    start = HARNESS_SRC.find("def _run_fix(")
    assert start != -1, "mixed _run_fix helper missing from harness.py"
    return HARNESS_SRC[start:start + 4000]


def _make_fake_cli(path, log_path):
    """Write an executable fake vendor CLI logging its argv, return path."""
    from tests.fakes import write_fake_script

    body = (
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "binary = os.environ.get('CF_FAKE_CLI_ARGV0', sys.argv[0])\n"
        "with open(%r, 'a', encoding='utf-8') as log:\n"
        "    print(binary, *sys.argv[1:], file=log)\n"
        "print('fake-ok', binary)\n"
    ) % str(log_path)
    return str(write_fake_script(path, body))


class OwnershipRequiredTests(unittest.TestCase):
    """Initial dispatch must refuse unmappable parts, never use fallback."""

    def test_mapping_miss_refuses_no_global_fallback(self):
        self.assertNotIn(
            "so a mapping miss never blocks a dispatch",
            HARNESS_SRC,
            "ownership mapping miss still silently falls back (Codex a)",
        )
        self.assertIn(
            "refused: cannot map part ownership",
            HARNESS_SRC,
            "fix must raise on unmappable part ownership (Codex a)",
        )


class ScopedCheckoutTests(unittest.TestCase):
    """Mixed fixes run isolated; diffs/evidence validated before merge."""

    def test_run_fix_uses_scoped_checkout(self):
        block = _run_fix_block()
        self.assertIn(
            "_xcheck_scoped_checkout", HARNESS_SRC,
            "missing scoped-checkout helper (Codex a)",
        )
        self.assertIn(
            "_xcheck_validate_and_merge", HARNESS_SRC,
            "missing pre-merge validation helper (Codex a)",
        )
        self.assertIn("_scoped", block,
                       "mixed _run_fix still executes in shared workspace")
        self.assertIn("force_dsh", block,
                       "_run_fix drops the resolved force_dsh pin (Codex b)")

    def test_sibling_overwrite_impossible(self):
        self.assertTrue(
            hasattr(harness, "_xcheck_scoped_checkout"),
            "scoped checkout helper missing (old code)",
        )
        self.assertTrue(
            hasattr(harness, "_xcheck_validate_and_merge"),
            "pre-merge validation helper missing (old code)",
        )
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "a_mimo.py").write_text("mimo-v1\n")
            (ws / "b_dsh.py").write_text("dsh-v1\n")
            (ws / "crosscheck_mimo.json").write_text(
                json.dumps({"findings": [{"id": "m1"}]}))
            (ws / "crosscheck_dsh.json").write_text(
                json.dumps({"findings": [{"id": "d1"}]}))
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                self.assertNotEqual(
                    os.path.realpath(scoped), os.path.realpath(ws),
                    "scoped checkout must be a separate tree",
                )
                # R3 B8: code and evidence tampers are separate
                # cases (a combined tamper lets the evidence refusal
                # mask a code hole).
                (scoped / "b_dsh.py").write_text("MIMO-OVERWROTE-DSH\n")
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"},
                        ["a_mimo.py"])
                self.assertEqual(
                    (ws / "b_dsh.py").read_text(), "dsh-v1\n",
                    "sibling code must survive a sibling fix",
                )
                (scoped / "b_dsh.py").write_text("dsh-v1\n")
                (scoped / "crosscheck_dsh.json").write_text(
                    json.dumps({"findings": []}))
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"},
                        ["a_mimo.py"])
                self.assertEqual(
                    json.loads((ws / "crosscheck_dsh.json").read_text()),
                    {"findings": [{"id": "d1"}]},
                    "sibling evidence must survive a sibling fix",
                )
                (scoped / "crosscheck_dsh.json").write_text(
                    json.dumps({"findings": [{"id": "d1"}]}))
                # Unknown attribution refuses code (evidence still
                # merges when it is the vendor's own).
                (scoped / "a_mimo.py").write_text("mimo-v2-fixed\n")
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"},
                        None)
                # Own changes validate and merge back.
                merged = harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "mimo", {"status": "ok"},
                    ["a_mimo.py"])
                self.assertIn("a_mimo.py", os.fspath(merged[0])
                              if merged else "")
                self.assertEqual((ws / "a_mimo.py").read_text(),
                                 "mimo-v2-fixed\n")
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)


class ExecutorCarryTests(unittest.TestCase):
    """Fix phases carry (target, transport, dsh_bin, force_dsh)."""

    def test_no_builder_target_fallback_failures_surfaced(self):
        self.assertNotIn(
            "target_v or builder_target", HARNESS_SRC,
            "fix target failure still falls back to global builder (Codex b)",
        )
        self.assertIn(
            "refused: crosscheck fix target resolution", HARNESS_SRC,
            "target-resolution failure must surface (Codex b)",
        )

    def test_mixed_worker_target_returns_full_executor(self):
        import tempfile
        from tests.fakes import write_fake_dsh

        with tempfile.TemporaryDirectory() as root:
            cfg = Config({"dsh_bin": str(write_fake_dsh(Path(root) / "fake-dsh"))})
            for vendor in ("mimo", "muse", "codex", "dsh"):
                exec_v = harness._mixed_worker_target(
                    cfg, {"provider": vendor, "vendor": vendor, "agents": 1},
                    {})
                self.assertIsInstance(exec_v, (tuple, list),
                                      "executor must be a tuple for %s" % vendor)
                self.assertEqual(len(exec_v), 4,
                                 "executor must be (target, transport, dsh_bin,"
                                 " force_dsh) for %s" % vendor)

    def test_unpack_exec_handles_tuple_and_legacy(self):
        self.assertTrue(hasattr(harness, "_xcheck_unpack_exec"),
                        "executor unpack helper missing (old code)")
        full = (object(), "dsh", "/bin/dsh", True)
        self.assertEqual(harness._xcheck_unpack_exec(full, {})[1:], (
            "dsh", "/bin/dsh", True))
        legacy_target = object()
        got = harness._xcheck_unpack_exec(legacy_target, {})
        self.assertIs(got[0], legacy_target)
        self.assertFalse(got[3])


class PerVendorArgvTests(unittest.TestCase):
    """Each vendor's fix argv resolves to its own binary (fake CLIs)."""

    def test_fix_passes_resolved_binary_and_pin(self):
        block = _run_fix_block()
        self.assertIn("dsh_bin=", block,
                       "_run_fix drops the resolved dsh_bin (Codex b)")
        self.assertIn("force_dsh=", block,
                       "_run_fix drops the resolved force_dsh flag (Codex b)")
        sig = inspect.signature(harness._execute_once)
        self.assertIn("dsh_bin", sig.parameters)
        self.assertIn("force_dsh", sig.parameters)

    def test_fake_cli_argv_logged_per_vendor(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmpd = Path(tmp)
            dsh_log = tmpd / "dsh.argv"
            muse_log = tmpd / "muse.argv"
            # Muse-named wrapper standing in as the CONFIGURED dsh binary:
            # the old code path (target-only, no force_dsh pin) re-routes
            # through the Muse adapter via basename fallback.
            dsh_bin = _make_fake_cli(tmpd / "claude-wrapper", dsh_log)
            muse_bin = _make_fake_cli(tmpd / "muse-cli", muse_log)
            for binary, log in ((dsh_bin, dsh_log), (muse_bin, muse_log)):
                proc = subprocess.run(
                    [binary, "fix", "--vendor-check"],
                    capture_output=True, text=True, timeout=20)
                self.assertEqual(proc.returncode, 0)
                self.assertTrue(log.exists())
                logged = log.read_text()
                self.assertIn("fix --vendor-check", logged)
            # The dsh entry resolves its own executor with the pin that
            # keeps _execute_once on the dsh binary despite the wrapper
            # name; the fix loop must carry it (asserted above).
            cfg = Config({"dsh_bin": dsh_bin})
            target, transport, binary, force = (
                harness._mixed_worker_target(
                    cfg, {"provider": "dsh", "vendor": "dsh", "agents": 1},
                    {}))
            self.assertIn(transport, (None, "dsh"))
            self.assertEqual(binary, dsh_bin)
            self.assertTrue(force)


def _single_fix_block():
    """Source window of the single-round fix branch inside run_harness."""
    start = HARNESS_SRC.find("if len(fix_rounds) == 1:")
    assert start != -1, "single-round fix branch missing from harness.py"
    return HARNESS_SRC[start:start + 5000]


class W2OwnedMergeTests(unittest.TestCase):
    """W2/B3: owned set is plumbed; modified-unowned refused, new files ok."""

    def test_run_fix_passes_owned_set(self):
        block = _run_fix_block()
        self.assertIn("_xcheck_owned_files", block,
                      "multi _run_fix must pass the vendor owned set (W2/B3)")

    def test_owned_helper_derives_write_sets(self):
        self.assertTrue(hasattr(harness, "_xcheck_owned_files"),
                        "owned-files helper missing (need W2 patch)")
        groups = [("mimo", 1, [{"write_set": ["a_mimo.py"]}], []),
                  ("dsh", 1, [{"write_set": ["b_dsh.py"]}], [])]
        owned = harness._xcheck_owned_files(groups, "mimo")
        self.assertIn("a_mimo.py", owned or [])
        self.assertIsNone(harness._xcheck_owned_files(groups, "codex"))

    def test_modified_unowned_refused_new_needs_overlap(self):
        # Reconciled contract (both leads' cases hold): modified
        # sibling code refuses; brand-new files merge ONLY under the
        # owned set (dir overlap, same as the worker verifier), so a
        # fix can add a regression test beside its own code but cannot
        # plant files where it owns nothing.
        self.assertTrue(hasattr(harness, "_xcheck_owned_files"),
                        "owned-files helper missing (need W2 patch)")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "a_mimo.py").write_text("mimo-v1\n")
            (ws / "b_dsh.py").write_text("dsh-v1\n")
            (ws / "pkg").mkdir()
            (ws / "pkg" / "own.py").write_text("v1\n")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                (scoped / "b_dsh.py").write_text("MIMO-OVERWROTE-DSH\n")
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"},
                        ["a_mimo.py", "pkg"])
                self.assertEqual((ws / "b_dsh.py").read_text(), "dsh-v1\n",
                                 "sibling code must survive a sibling fix")
                (scoped / "b_dsh.py").write_text("dsh-v1\n")
                (scoped / "c_new_helper.py").write_text("new\n")
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"},
                        ["a_mimo.py", "pkg"])
                self.assertFalse((ws / "c_new_helper.py").exists(),
                                 "new files with no owned overlap "
                                 "must not merge")
                os.unlink(scoped / "c_new_helper.py")
                (scoped / "pkg" / "test_new.py").write_text("new\n")
                merged = harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "mimo", {"status": "ok"},
                    ["a_mimo.py", "pkg"])
                self.assertTrue(
                    any("test_new" in os.fspath(p) for p in merged),
                    "new files under the owned set must merge")
                self.assertEqual(
                    (ws / "pkg" / "test_new.py").read_text(), "new\n")
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)


class W2ForgedEvidenceTests(unittest.TestCase):
    """W2/B4-B5: malformed + near-miss evidence refused."""

    def test_malformed_evidence_shape_refused(self):
        self.assertTrue(
            hasattr(harness, "_xcheck_validate_and_merge"),
            "pre-merge validation helper missing (old code)")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "crosscheck_mimo.json").write_text(
                json.dumps({"findings": [{"id": "m1"}]}))
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                (scoped / "crosscheck_mimo.json").write_text("[1, 2, 3]")
                with self.assertRaises(Exception):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"})
                self.assertEqual(
                    json.loads((ws / "crosscheck_mimo.json").read_text()),
                    {"findings": [{"id": "m1"}]})
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_near_miss_evidence_name_refused(self):
        self.assertTrue(
            hasattr(harness, "_xcheck_validate_and_merge"),
            "pre-merge validation helper missing (old code)")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "a_dsh.py").write_text("dsh-v1\n")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "dsh", 1))
            try:
                (scoped / "crosscheck_dsh2.json").write_text(
                    json.dumps({"findings": []}))
                with self.assertRaises(Exception):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "dsh", {"status": "ok"})
                self.assertFalse((ws / "crosscheck_dsh2.json").exists())
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)


class W2ExecutorStrictTests(unittest.TestCase):
    """W2/B1-B2-B7: single path carries executor; strict unpack."""

    def test_unpack_rejects_malformed_tuple(self):
        self.assertTrue(hasattr(harness, "_xcheck_unpack_exec"),
                        "executor unpack helper missing (old code)")
        with self.assertRaises(Exception):
            harness._xcheck_unpack_exec(("a", "b", "c"), {})
        with self.assertRaises(Exception):
            harness._xcheck_unpack_exec(("a", "b", "c", "d", "e"), {})

    def test_unpack_rejects_none_entry(self):
        # R7-F17: a None executor entry must refuse loudly -- passing
        # (None, None, None, False) through lets _execute_once
        # silently resolve the default dsh target for a fix phase.
        self.assertTrue(hasattr(harness, "_xcheck_unpack_exec"),
                        "executor unpack helper missing (old code)")
        with self.assertRaises(Exception):
            harness._xcheck_unpack_exec(None, {})

    def test_unpack_rejects_none_target_tuple(self):
        # R7-F17: a 4-tuple with a None target refuses the same way;
        # legacy bare (non-None) targets still pass (pinned by
        # test_unpack_exec_handles_tuple_and_legacy).
        self.assertTrue(hasattr(harness, "_xcheck_unpack_exec"),
                        "executor unpack helper missing (old code)")
        with self.assertRaises(Exception):
            harness._xcheck_unpack_exec((None, "dsh", "/bin/dsh", True),
                                        {})

    def test_single_path_carries_executor(self):
        block = _single_fix_block()
        self.assertIn("_xcheck_unpack_exec", block,
                      "single-round fix must unpack the executor (W2/B1)")
        self.assertIn("dsh_bin=_single_bin", block,
                      "single-round fix drops the resolved dsh_bin (W2/B1)")
        self.assertIn("force_dsh=bool(_single_force)", block,
                      "single-round fix drops the force_dsh pin (W2/B1)")
        self.assertIn("single_vendor", HARNESS_SRC,
                      "single-vendor attribution missing (W2/B2)")
        anchor = HARNESS_SRC.find(
            "single_target = (crosscheck_crew_target")
        self.assertNotEqual(anchor, -1)
        self.assertNotIn("})[0]", HARNESS_SRC[anchor:anchor + 2000],
                         "single-round fix still slices target [0] (W2/B1)")

    def test_single_vendor_fix_uses_scoped_checkout(self):
        block = _single_fix_block()
        self.assertIn("_xcheck_scoped_checkout", block,
                      "vendor-attributed single rounds need scoping (W2/B2)")
        self.assertIn("_xcheck_validate_and_merge", block,
                      "vendor-attributed single rounds need merge gate (W2/B2)")

    def test_wrapper_argv_pin_reaches_single_path(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmpd = Path(tmp)
            dsh_log = tmpd / "dsh.argv"
            dsh_bin = _make_fake_cli(tmpd / "claude-wrapper", dsh_log)
            proc = subprocess.run(
                [dsh_bin, "fix", "--single-check"],
                capture_output=True, text=True, timeout=20)
            self.assertEqual(proc.returncode, 0)
            self.assertIn("fix --single-check", dsh_log.read_text())
            cfg = Config({"dsh_bin": dsh_bin})
            exec_v = harness._mixed_worker_target(
                cfg, {"provider": "dsh", "vendor": "dsh", "agents": 1},
                {})
            _t, _tr, _bin, _force = harness._xcheck_unpack_exec(exec_v, {})
            self.assertEqual(_bin, dsh_bin)
            self.assertTrue(_force)


class R3ValidatorStrictTests(unittest.TestCase):
    """R3 B2/B4/B6/B8: tightened validator + grouping refusals."""

    def test_fifo_in_scoped_tree_refused_without_hang(self):
        # R3 B4: reading a fifo blocks forever; the validator must
        # refuse special files without opening them.  Runs the call in
        # a thread with a join timeout so old code fails (hang) instead
        # of hanging the suite.
        import tempfile
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "a.py").write_text("a\n")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                try:
                    os.mkfifo(scoped / "evil-fifo")
                except (AttributeError, OSError) as exc:
                    self.skipTest("fifo unavailable: %s" % (exc,))
                outcome = {}
                worker = threading.Thread(
                    target=lambda: outcome.setdefault(
                        "r", self._validate(
                            str(scoped), str(ws))),
                    daemon=True)
                worker.start()
                worker.join(15)
                self.assertFalse(
                    worker.is_alive(),
                    "validator hung reading a fifo (must refuse "
                    "special files without opening them)")
                self.assertIsInstance(outcome.get("r"), Exception)
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def _validate(self, scoped, ws):
        try:
            harness._xcheck_validate_and_merge(
                scoped, ws, "mimo", {"status": "ok"}, ["a.py"])
            return None
        except Exception as exc:
            return exc

    def test_symlink_dir_refused(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "a.py").write_text("a\n")
            real = Path(tmp) / "realdir"
            real.mkdir()
            (real / "x.py").write_text("x\n")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                os.symlink(str(real), scoped / "linkdir")
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"},
                        ["a.py"])
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_basename_does_not_grant_ownership(self):
        # R3 B8: owning sub/own.py must not permit other/own.py.
        # Uses a PRE-EXISTING other/own.py (modified, not new) so the
        # test pins basename precision specifically: brand-new files
        # merge by design (fixes add files), modified lookalikes refuse.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "sub").mkdir()
            (ws / "sub" / "own.py").write_text("v1\n")
            (ws / "other").mkdir()
            (ws / "other" / "own.py").write_text("orig\n")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                (scoped / "other" / "own.py").write_text("evil\n")
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"},
                        ["sub/own.py"])
                self.assertEqual(
                    (ws / "other" / "own.py").read_text(), "orig\n")
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_merge_target_symlink_refused(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "a.py").write_text("a\n")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                (scoped / "a.py").write_text("a-fixed\n")
                os.unlink(ws / "a.py")
                os.symlink("elsewhere.py", ws / "a.py")
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"},
                        ["a.py"])
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_unmapped_part_refuses_grouping(self):
        # R3 B6: an unmappable part in a multi-vendor round refuses
        # instead of silently joining the majority vendor.
        run = {"workers": [
            {"provider": "mimo", "agents": 1, "vendor": "mimo",
             "slices": [{"name": "part-a", "goal": "ga",
                         "write_set": ["a.md"]}]},
            {"provider": "deepseek", "agents": 1, "vendor": "dsh",
             "slices": [{"name": "part-b", "goal": "gb",
                         "write_set": ["b.md"]}]}]}
        record = {
            "parts": [{"id": "p1", "write_set": ["a.md"]},
                      {"id": "p2", "write_set": ["b.md"]},
                      {"id": "p3", "write_set": ["zzz-orphan.md"]}],
            "findings": [], "requirements": []}
        with self.assertRaises(harness.MixedJobUnsplittable):
            harness._crosscheck_vendor_groups(record, run)


class LeadFEvidenceNormTests(unittest.TestCase):
    """Lead-F: canonical evidence-name rule deltas (P6 redesign).

    Separators carry no meaning (alnum-only norm); an empty vendor tag
    matches only the shared CROSSCHECK.json fallback.  Dual-token and
    mixed-separator hyphen cases already live in ClosureFixTests.
    """

    def test_canonical_hyphen_vendor_own_evidence_merges(self):
        # CROSSCHECK.myvendor.json IS vendor my-vendor's canonical
        # artifact: it must merge.  Fail-old: the token rule refuses
        # ("my-vendor" is never one _-split token).
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            name = harness.crosscheck_mod.vendor_artifact_name("my-vendor")
            self.assertEqual(name, "CROSSCHECK.myvendor.json")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "my-vendor", 1))
            try:
                (scoped / name).write_text(
                    json.dumps({"findings": [{"id": "x"}]}))
                merged = harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "my-vendor", {"status": "ok"},
                    None)
                self.assertTrue(
                    any(str(p).endswith(name) for p in merged),
                    "own canonical evidence must merge")
                self.assertTrue((ws / name).exists())
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_pure_hyphen_spelling_merges(self):
        # crosscheck-muse.json is muse's own artifact in hyphen
        # spelling: separators carry no meaning, so it merges.
        # Fails on 12e8764 (the landed norm stripped "-" and refused).
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "muse", 1))
            try:
                (scoped / "crosscheck-muse.json").write_text(
                    json.dumps({"findings": [{"id": "x"}]}))
                merged = harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "muse", {"status": "ok"},
                    None)
                self.assertTrue(
                    any(str(p).endswith("crosscheck-muse.json")
                        for p in merged),
                    "own hyphen-spelled evidence must merge")
                self.assertTrue((ws / "crosscheck-muse.json").exists())
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_empty_vendor_own_canonical_merges(self):
        # An empty vendor tag matches ONLY the shared CROSSCHECK.json
        # fallback (crosscheck.py documents it); anything else refuses.
        # Fails on 12e8764 (blanket empty refusal).
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "", 1))
            try:
                (scoped / "CROSSCHECK.json").write_text(
                    json.dumps({"findings": [{"id": "x"}]}))
                merged = harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "", {"status": "ok"}, None)
                self.assertTrue(
                    any(str(p).endswith("CROSSCHECK.json")
                        for p in merged),
                    "empty vendor's own canonical file must merge")
                self.assertTrue((ws / "CROSSCHECK.json").exists())
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_token_named_vendor_cannot_take_sibling_evidence(self):
        # A vendor literally named "json" must not merge
        # CROSSCHECK.codex.json (its tag is a token of every evidence
        # name, which defeated the old token check).
        # Fail-old: the token rule merges it over sibling evidence.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "CROSSCHECK.codex.json").write_text(
                json.dumps({"findings": []}))
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "json", 1))
            try:
                (scoped / "CROSSCHECK.codex.json").write_text(
                    json.dumps({"findings": [{"id": "x"}]}))
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "json", {"status": "ok"},
                        [])
                self.assertEqual(
                    json.loads((ws / "CROSSCHECK.codex.json"
                                ).read_text()),
                    {"findings": []},
                    "sibling evidence must survive the smuggle")
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_symlink_dir_nested_in_owned_tree_refused(self):
        # Nested variant of test_symlink_dir_refused: the fix-created
        # link sits INSIDE an owned subtree and must still refuse
        # without being followed.  Guard (refused before and after).
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "pkg").mkdir()
            (ws / "pkg" / "mod.py").write_text("v1\n")
            real = Path(tmp) / "realdir"
            real.mkdir()
            (real / "x.py").write_text("x\n")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                os.symlink(str(real), scoped / "pkg" / "linkdir")
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"},
                        ["pkg/mod.py"])
                self.assertFalse(
                    os.path.lexists(ws / "pkg" / "linkdir"),
                    "the symlink dir itself must never merge")
                self.assertEqual((ws / "pkg" / "mod.py").read_text(),
                                 "v1\n")
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)


class R3FixPhaseRealFakes(unittest.TestCase):
    """R3 spec B2: per-vendor fix argv + success with real fake CLIs.

    Drives the exact fix-phase statement sequence from the
    ``run_harness`` fix loop (scoped checkout, ``_execute_once`` with
    the carried executor, validate + merge) with the repo's real fake
    ``mimo``/``dsh`` CLIs -- not hand shell scripts -- asserting each
    vendor's fix launches its own binary and merges successfully.
    Full ``run_harness`` crosscheck-mode e2e is infeasible in-process:
    no fake CLI emits structured crosscheck findings, so the fix loop
    is unreachable through the public entry without findings-emitting
    fakes (a larger, riskier change to shared fixtures).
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
        from crewforeman_mcp.config import load_config as _load
        self._mock = _mock
        import tempfile as _tf
        import shutil as _sh
        self._tmp = _tf.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.fake_dsh = write_fake_dsh(self.root / "fake-dsh")
        self.fake_mimo = self.root / "fake-mimo"
        self.fake_mimo = write_fake_mimo(self.fake_mimo, mode="ok")
        self.env = dsh_base_env(self.root, fake_dsh=self.fake_dsh,
                                sessions=self.root / "sessions")
        self.env.update(mimo_base_env(self.root,
                                      fake_mimo=self.fake_mimo))
        self.env.update({
            "FAKE_DSH_ARGV": str(self.root / "dsh-argv.jsonl"),
            "FAKE_MIMO_ARGV": str(self.root / "mimo-argv.jsonl"),
            "DSH_LIVE_SCALING": "0",
            "DSH_AUTO_SKILLS": "off",
            "DSH_REVIEW_PREFLIGHT": "0",
        })
        self.cfg = _load(config_path=self.root / "config.json",
                         env=self.env)

    def _fix_argv0(self, path):
        try:
            lines = Path(path).read_text(
                encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                argv = json.loads(line)
            except ValueError:
                continue
            argv = [str(a) for a in argv]
            if any("READY" in a for a in argv):
                continue
            out.append(argv)
        return out

    def _run_fix(self, vendor):
        import os as _os
        task = ("Fix finding F1 in your part.\n"
                "- part (writes: fixed.md)")
        with self._mock.patch.dict(_os.environ, self.env,
                                   clear=False):
            target, transport, binary, force = (
                harness._mixed_worker_target(
                    self.cfg, {"provider": vendor, "vendor": vendor,
                               "agents": 1}, {}))
            self.assertIsNotNone(target)
            scoped = harness._xcheck_scoped_checkout(
                str(self.workspace), vendor, 1)
            try:
                out = harness._execute_once(
                    self.cfg, scoped, task, limit=60,
                    label="crosscheck fix 2 (%s)" % vendor,
                    dsh_bin=binary, model_spec=target,
                    force_dsh=bool(force))
                self.assertIsInstance(out, dict)
                self.assertEqual(out.get("status"), "ok",
                                 "%s fix failed: %r" % (vendor, out))
                merged = harness._xcheck_validate_and_merge(
                    scoped, str(self.workspace), vendor, out,
                    ["fixed.md"])
                return out, merged
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_mimo_fix_launches_mimo_binary_and_merges(self):
        _out, merged = self._run_fix("mimo")
        runs = self._fix_argv0(self.root / "mimo-argv.jsonl")
        self.assertTrue(runs, "mimo fix launched nothing")
        for argv in runs:
            self.assertEqual(os.path.realpath(str(argv[0])),
                             os.path.realpath(str(self.fake_mimo)),
                             "mimo fix must launch the mimo binary")
        self.assertTrue(
            any("fixed.md" in p for p in merged),
            "mimo fix must merge its owned file: %r" % (merged,))
        self.assertTrue((self.workspace / "fixed.md").exists())

    def test_dsh_fix_launches_dsh_binary_and_merges(self):
        _out, merged = self._run_fix("dsh")
        runs = self._fix_argv0(self.root / "dsh-argv.jsonl")
        self.assertTrue(runs, "dsh fix launched nothing")
        for argv in runs:
            self.assertEqual(os.path.realpath(str(argv[0])),
                             os.path.realpath(str(self.fake_dsh)),
                             "dsh fix must launch the dsh binary")
        self.assertTrue(
            any("fixed.md" in p for p in merged),
            "dsh fix must merge its owned file: %r" % (merged,))
        self.assertTrue((self.workspace / "fixed.md").exists())


class W2OwnershipStrictTests(unittest.TestCase):
    """W2/B6-M1: mapping exceptions + copy gaps refuse."""

    def test_mapping_exception_refuses(self):
        self.assertIn("refused: ownership mapping failed", HARNESS_SRC,
                      "ownership-map exceptions must refuse (W2/B6)")

    def test_scoped_copy_verified(self):
        # R3 B7: the scoped checkout reuses the checked single-pass
        # copier (Git + safe links preserved; escaping links refused
        # at copy time; failures raise, never a partial tree).
        # AST lookup by name (not inspect.getsource on the imported
        # function): a concurrent edit shifting harness.py line numbers
        # mid-run makes getsource return a neighboring function.
        import ast
        _harness_src = Path(harness.__file__).read_text(encoding="utf-8")
        _node = next(
            _n for _n in ast.walk(ast.parse(_harness_src))
            if isinstance(_n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and _n.name == "_xcheck_scoped_checkout")
        self.assertIn("_copy_tree_checked",
                      ast.get_source_segment(_harness_src, _node) or "",
                      "scoped checkout must use the checked copier")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "keep.py").write_text("keep\n")
            outside = Path(tmp) / "outside.txt"
            outside.write_text("outside\n")
            os.symlink(str(outside), ws / "evil-link")
            with self.assertRaises(harness.MixedJobUnsplittable):
                harness._xcheck_scoped_checkout(str(ws), "mimo", 1)
            os.unlink(ws / "evil-link")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                self.assertEqual((scoped / "keep.py").read_text(),
                                 "keep\n")
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)


class ClosureFixTests(unittest.TestCase):
    """B2 closure round: canonical evidence names + owned-dir cover."""

    def test_dual_token_evidence_refused(self):
        # F37/P6: an evidence name carrying a sibling token must refuse
        # even though it also carries the vendor token (the old
        # one-token check merged it over the sibling's evidence).
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "crosscheck_codex_muse.json").write_text(
                json.dumps({"findings": []}))
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "muse", 1))
            try:
                (scoped / "crosscheck_codex_muse.json").write_text(
                    json.dumps({"findings": [{"id": "x"}]}))
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "muse", {"status": "ok"},
                        ["crosscheck_codex_muse.json"])
                self.assertEqual(
                    json.loads((ws / "crosscheck_codex_muse.json"
                                ).read_text()),
                    {"findings": []},
                    "sibling evidence must survive the smuggle")
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_hyphen_vendor_own_evidence_allowed(self):
        # P6/m4: a hyphenated vendor merges its own canonical evidence
        # (the old token check false-refused it).  Guard vs pristine
        # (no validator there); regression vs the token rule.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            name = harness.crosscheck_mod.vendor_artifact_name("my-vendor")
            self.assertEqual(name, "CROSSCHECK.myvendor.json")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "my-vendor", 1))
            try:
                (scoped / "crosscheck_my-vendor.json").write_text(
                    json.dumps({"findings": [{"id": "x"}]}))
                merged = harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "my-vendor", {"status": "ok"},
                    None)
                self.assertTrue(
                    any(str(p).endswith("crosscheck_my-vendor.json")
                        for p in merged),
                    "own canonical evidence must merge")
                self.assertTrue(
                    (ws / "crosscheck_my-vendor.json").exists())
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_empty_vendor_evidence_refused(self):
        # P6/minor3: an empty vendor tag refuses every NON-OWN evidence
        # write (the old `if vendor_tag and ...` skipped the check
        # entirely); its own shared CROSSCHECK.json still merges
        # (LeadFEvidenceNormTests.test_empty_vendor_own_canonical_merges).
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "crosscheck_codex.json").write_text(
                json.dumps({"findings": []}))
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "codex", 1))
            try:
                (scoped / "crosscheck_codex.json").write_text(
                    json.dumps({"findings": [{"id": "x"}]}))
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "", {"status": "ok"},
                        ["crosscheck_codex.json"])
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_owned_dir_allows_nested_file(self):
        # C1: directory ownership covers nested files (write-set
        # semantics); exact matching bricked dir-owned fix rounds.
        # Guard vs pristine (no validator there).
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            (ws / "sub").mkdir(parents=True)
            (ws / "sub" / "a.py").write_text("orig\n")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                (scoped / "sub" / "a.py").write_text("fixed\n")
                merged = harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "mimo", {"status": "ok"},
                    ["sub"])
                self.assertTrue(
                    any(str(p).endswith("a.py") for p in merged),
                    "nested file under an owned dir must merge")
                self.assertEqual((ws / "sub" / "a.py").read_text(),
                                 "fixed\n")
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_owned_dir_new_file_merges(self):
        # C5: an owned dir covers brand-new files inside it (regression
        # tests a fix adds must still merge).  Guard vs pristine (no
        # validator there); regression vs the exact-match rule.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            (ws / "src").mkdir(parents=True)
            (ws / "src" / "keep.py").write_text("keep\n")
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                (scoped / "src" / "new_test.py").write_text(
                    "def test_x():\n    pass\n")
                merged = harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "mimo", {"status": "ok"},
                    ["src"])
                self.assertTrue(
                    any(str(p).endswith("new_test.py") for p in merged),
                    "new file under an owned dir must merge")
                self.assertTrue((ws / "src" / "new_test.py").exists())
            finally:
                import shutil
                shutil.rmtree(scoped, ignore_errors=True)

    def test_merge_parent_symlink_refused(self):
        # C3: a symlinked merge parent refuses (copy2 would write
        # through it outside the workspace).  Direct scoped tree: the
        # checkout helper already refuses top-level links, so this pins
        # the merge layer itself.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (ws / "sub").symlink_to(outside, target_is_directory=True)
            scoped = Path(tmp) / "scoped"
            (scoped / "sub").mkdir(parents=True)
            (scoped / "sub" / "f").write_text("evil\n")
            # Exact-file ownership: the owned check passes on every
            # tree, so only the merge containment decides (old code
            # writes through the link instead of refusing).
            with self.assertRaises(harness.MixedJobUnsplittable):
                harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "mimo", {"status": "ok"},
                    ["sub/f"])
            self.assertFalse((outside / "f").exists(),
                             "nothing may land outside the workspace")

    def test_evidence_without_findings_key_refuses(self):
        # Wave-2 F17 (R5): {} (no findings key) must refuse -- the
        # validator's own error text demands a findings list.
        # Pre-fix {} merges; an empty findings LIST still merges.
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory(prefix="r4a5-f17-") as td:
            ws = Path(td) / "ws"
            ws.mkdir()
            (ws / "a_mimo.py").write_text("mimo-v1\n")
            (ws / "crosscheck_mimo.json").write_text(
                json.dumps({"findings": [{"id": "m1"}]}))
            scoped = Path(harness._xcheck_scoped_checkout(
                str(ws), "mimo", 1))
            try:
                (scoped / "crosscheck_mimo.json").write_text("{}")
                with self.assertRaises(harness.MixedJobUnsplittable):
                    harness._xcheck_validate_and_merge(
                        str(scoped), str(ws), "mimo", {"status": "ok"},
                        ["a_mimo.py"])
                (scoped / "crosscheck_mimo.json").write_text(
                    json.dumps({"findings": []}))
                merged = harness._xcheck_validate_and_merge(
                    str(scoped), str(ws), "mimo", {"status": "ok"},
                    ["a_mimo.py"])
                self.assertTrue(merged)
            finally:
                shutil.rmtree(scoped, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
