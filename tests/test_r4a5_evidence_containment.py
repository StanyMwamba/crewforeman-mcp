"""JF2: the xcheck evidence exemption is top-level only.

Nested or hidden evidence-shaped paths are not the vendor's artifact
(downstream collects exact top-level canonical names), so they fall
through to the owned-set gate: unowned refuses, owned-dir-nested merges
as a regular file.  Fail-old: pristine 0b1c567 has no
_xcheck_validate_and_merge (import ERROR); on the parent tree cases
A/B/E/F MERGE instead of refusing.
"""
import os
import shutil
import tempfile
import unittest

from crewforeman_mcp.harness import (
    MixedJobUnsplittable,
    _xcheck_scoped_checkout,
    _xcheck_validate_and_merge,
)

_PAYLOAD = '{"findings":[{"id":"x"}]}'


def _run_case(label, vendor, rel, owned, refusal_detail=None):
    ws = tempfile.mkdtemp(prefix="jf2ws-")
    scoped = None
    extended_fixture = None
    try:
        os.makedirs(os.path.join(ws, "pkg"), exist_ok=True)
        with open(os.path.join(ws, "pkg", "a.py"), "w") as handle:
            handle.write("x=1\n")
        scoped = _xcheck_scoped_checkout(ws, vendor, 1)
        full = os.path.join(scoped, rel)
        parent = os.path.dirname(full)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # Win32 otherwise normalizes away a trailing space before creating
        # the fixture. Keep the literal filename for the containment check.
        if os.name == "nt" and rel.endswith(" "):
            extended_parent = "\\\\?\\" + os.path.abspath(parent)
            extended_fixture = os.path.join(extended_parent, os.path.basename(full))
        with open(extended_fixture or full, "w") as handle:
            handle.write(_PAYLOAD)
        if extended_fixture and os.path.basename(full) not in os.listdir(parent):
            raise AssertionError("Windows did not preserve the literal fixture name")
        try:
            merged = _xcheck_validate_and_merge(
                scoped, ws, vendor, {"status": "ok"}, owned)
        except MixedJobUnsplittable as exc:
            if refusal_detail is not None and refusal_detail not in str(exc):
                raise
            return "REFUSED"
        return "MERGED:%d" % len(merged)
    finally:
        try:
            if extended_fixture:
                try:
                    os.unlink(extended_fixture)
                except FileNotFoundError:
                    pass
            if scoped and os.path.isdir(scoped):
                shutil.rmtree(scoped, ignore_errors=True)
        finally:
            shutil.rmtree(ws, ignore_errors=True)


class EvidenceContainmentTests(unittest.TestCase):
    def test_subdir_own_named_evidence_refused(self):
        self.assertEqual(
            _run_case("A", "mimo", "evil/CROSSCHECK.mimo.json",
                      ["pkg/a.py"]),
            "REFUSED")

    def test_deep_nested_own_named_evidence_refused(self):
        self.assertEqual(
            _run_case("E", "mimo", "a/b/CROSSCHECK.mimo.json",
                      ["pkg/a.py"]),
            "REFUSED")

    def test_dotdir_own_named_evidence_refused(self):
        self.assertEqual(
            _run_case("F", "mimo", ".hidden/CROSSCHECK.mimo.json",
                      ["pkg/a.py"]),
            "REFUSED")

    def test_top_dotfile_evidence_refused(self):
        self.assertEqual(
            _run_case("B", "muse", ".crosscheck-muse.json",
                      ["pkg/a.py"]),
            "REFUSED")

    def test_top_level_own_evidence_merges(self):
        self.assertEqual(
            _run_case("C", "mimo", "CROSSCHECK.mimo.json",
                      ["pkg/a.py"]),
            "MERGED:1")

    def test_sibling_evidence_refused(self):
        self.assertEqual(
            _run_case("D", "mimo", "CROSSCHECK.muse.json",
                      ["pkg/a.py"]),
            "REFUSED")

    def test_owned_dir_nested_evidence_merges_as_file(self):
        # Conservative fall-through: owned content merges (downstream
        # ignores non-top-level names).  Pinned so future strictness
        # changes it deliberately.
        self.assertEqual(
            _run_case("G", "mimo", "pkg/CROSSCHECK.mimo.json",
                      ["pkg"]),
            "MERGED:1")

    def test_edge_whitespace_evidence_refused(self):
        # R11 c5-M1: leading/trailing/inner whitespace norm-matches
        # the canonical name, so the exact-name rule must refuse it.
        # Fails pre-fix (MERGED:1).
        self.assertEqual(
            _run_case("P", "mimo", " CROSSCHECK.mimo.json",
                      ["pkg/a.py"]),
            "REFUSED")
        self.assertEqual(
            _run_case("Q", "mimo", "CROSSCHECK.mimo.json ",
                      ["pkg/a.py"], refusal_detail=(
                          "ambiguous Windows filename" if os.name == "nt"
                          else "wrote unowned file")),
            "REFUSED")
        self.assertEqual(
            _run_case("R", "mimo", "CROSSCHECK .mimo.json",
                      ["pkg/a.py"]),
            "REFUSED")


if __name__ == "__main__":
    unittest.main()
