"""R4A5 B5: mixed-but-ungroupable crosscheck fixes refuse (no unscoped path).

When a mixed job (two or more vendor workers) reaches a crosscheck fix
round without a derivable ownership mapping -- no persisted slice
assignments, no parts -- the fix prelude must refuse instead of
falling through to the single shared-workspace path, which would
process both vendors' parts in one environment against the per-vendor
isolation rule (Codex R4A4: "require a valid ownership mapping").
Non-mixed runs keep today's single path.

Design: stdlib ``unittest`` only, no network, no paid calls.
Behavioural tests drive the real ``_xcheck_require_groups`` helper;
one source anchor pins the ``run_harness`` fix-loop prelude to it
(wiring tripwire, not behavioural proof).  Full ``run_harness``
crosscheck-mode e2e is infeasible in-process (no fake CLI emits
structured findings, so the fix loop is unreachable via the public
entry).  The suite ERRORS/FAILS on pre-patch code (helper missing,
prelude calls ``_crosscheck_vendor_groups`` directly) and passes
once fixed.
"""

import unittest
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import crewforeman_mcp.harness as harness  # noqa: E402

HARNESS_PATH = REPO / "crewforeman_mcp" / "harness.py"
HARNESS_SRC = HARNESS_PATH.read_text(encoding="utf-8")


def _mixed_run_without_slices():
    return {"workers": [{"vendor": "codex"}, {"vendor": "muse"}]}


def _mixed_run_with_slices():
    return {"workers": [
        {"vendor": "codex", "agents": 1,
         "slices": [{"write_set": ["a.py"]}]},
        {"vendor": "muse", "agents": 1,
         "slices": [{"write_set": ["b.py"]}]},
    ]}


class B5GroupingRefusalTests(unittest.TestCase):
    """Mixed jobs without an ownership mapping refuse the fix round."""

    def test_mixed_without_slices_refuses(self):
        record = {"parts": [{"id": "P1", "write_set": ["a.py"]}],
                  "findings": [], "requirements": []}
        with self.assertRaises(harness.MixedJobUnsplittable) as ctx:
            harness._xcheck_require_groups(
                record, _mixed_run_without_slices())
        self.assertIn("ownership mapping", str(ctx.exception))

    def test_mixed_without_parts_refuses(self):
        record = {"parts": [], "findings": [], "requirements": []}
        with self.assertRaises(harness.MixedJobUnsplittable):
            harness._xcheck_require_groups(
                record, _mixed_run_without_slices())

    def test_mixed_with_slices_returns_groups(self):
        record = {"parts": [{"id": "P1", "write_set": ["a.py"]},
                            {"id": "P2", "write_set": ["b.py"]}],
                  "findings": [], "requirements": []}
        groups = harness._xcheck_require_groups(
            record, _mixed_run_with_slices())
        self.assertIsNotNone(groups)
        self.assertEqual(sorted(v for v, _a, _p, _f in groups),
                         ["codex", "muse"])

    def test_single_vendor_returns_none_without_raising(self):
        record = {"parts": [{"id": "P1", "write_set": ["a.py"]}],
                  "findings": [], "requirements": []}
        run = {"workers": [{"vendor": "dsh", "agents": 1}]}
        self.assertIsNone(harness._xcheck_require_groups(record, run))

    def test_fix_prelude_routes_through_require_groups(self):
        # Wiring tripwire: the fix-loop prelude must call the
        # refusing helper; the only remaining direct
        # ``_crosscheck_vendor_groups(record, run)`` call site is the
        # helper's own delegation.
        self.assertIn(
            "vendor_groups = _xcheck_require_groups(record, run)",
            HARNESS_SRC,
            "fix prelude must route through the refusing helper (B5)")
        self.assertNotIn(
            "vendor_groups = _crosscheck_vendor_groups(",
            HARNESS_SRC,
            "fix prelude must not call _crosscheck_vendor_groups directly")
        self.assertEqual(
            sum(1 for line in HARNESS_SRC.splitlines()
                if line.strip()
                == "groups = _crosscheck_vendor_groups(record, run)"),
            1,
            "only the helper itself may call _crosscheck_vendor_groups")


if __name__ == "__main__":
    unittest.main()
