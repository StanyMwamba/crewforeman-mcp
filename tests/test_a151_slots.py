"""3.15.1 item A.1 — per-vendor running slots + cross-vendor parallel worktrees.

Pure unit tests: no real vendor, no network, no harness processes.  A running
MiMo job must never block a dsh job and vice versa; same-repo jobs with
disjoint, confident write sets get parallel worktrees whatever the vendor;
overlapping write sets still serialise.
"""

import unittest
from unittest import mock

from crewforeman_mcp import concurrency, resources, writesets

# Pinned hardware (v430 SMALL/LARGE pattern): 10 effective CPUs -
# 2 reserved = 8; the RAM bound (84 at 64 GiB) does not bind, so
# the production derivation (capacity.fallback_concurrency via
# resources.detect_resources) deterministically yields 8 with
# basis "inferred" on any host.
PINNED_RESOURCES = {"effective_cpus": 10, "total_ram_bytes": 64 << 30}
PINNED_FALLBACK = 8


def _record(run_id, vendor, workspace, write_set, confidence=0.9, **extra):
    record = {
        "run_id": run_id,
        "vendor": vendor,
        "workspace": workspace,
        "canonical_workspace": workspace,
        "pipeline_eligible": True,
        "auto_parallel": True,
        "inferred_write_set": list(write_set),
        "write_set_confidence": confidence,
    }
    record.update(extra)
    return record


class VendorSlotTests(unittest.TestCase):
    """(a) per-vendor running slots: cross-vendor admission independence."""

    # Seam: module-under-test -> capacity.fallback_concurrency ->
    # capacity._resolve_resources -> resources.detect_resources().

    def setUp(self):
        _patcher = mock.patch.object(
            resources, "detect_resources",
            return_value=dict(PINNED_RESOURCES))
        _patcher.start()
        self.addCleanup(_patcher.stop)

    def test_running_mimo_does_not_block_dsh(self):
        slots = concurrency.VendorSlots({"mimo": 1, "dsh": 1})
        first = slots.admit("mimo", run_id="m1")
        self.assertTrue(first["admit"])
        self.assertEqual(first["reason"], "slot_taken")
        second = slots.admit("dsh", run_id="d1")
        self.assertTrue(second["admit"],
                        "a running MiMo job must not block a dsh job")
        self.assertEqual(slots.running("mimo"), 1)
        self.assertEqual(slots.running("dsh"), 1)
        self.assertEqual(slots.snapshot()["running"], {"mimo": 1, "dsh": 1})

    def test_running_dsh_does_not_block_mimo(self):
        slots = concurrency.VendorSlots({"mimo": 1, "dsh": 1})
        self.assertTrue(slots.admit("dsh", run_id="d1")["admit"])
        second = slots.admit("mimo", run_id="m1")
        self.assertTrue(second["admit"],
                        "a running dsh job must not block a MiMo job")
        self.assertEqual(slots.running(), {"dsh": 1, "mimo": 1})

    def test_same_vendor_slots_still_cap_and_release(self):
        # Single-vendor semantics unchanged: the per-vendor cap still applies.
        slots = concurrency.VendorSlots({"mimo": 1, "dsh": 1})
        self.assertTrue(slots.admit("mimo", run_id="m1")["admit"])
        blocked = slots.admit("mimo", run_id="m2")
        self.assertFalse(blocked["admit"])
        self.assertEqual(blocked["reason"], "vendor_slots_full")
        self.assertEqual(blocked["running"], 1)
        self.assertTrue(slots.release("mimo"))
        self.assertFalse(slots.release("mimo"))
        self.assertTrue(slots.admit("mimo", run_id="m2")["admit"])

    def test_unknown_vendor_uses_pinned_fallback(self):
        slots = concurrency.VendorSlots({"mimo": 1, "dsh": 1})
        self.assertEqual(slots.limit("muse"), PINNED_FALLBACK)

    def test_vendor_alias_normalisation(self):
        slots = concurrency.VendorSlots({"mimo": 1, "dsh": 1})
        self.assertEqual(concurrency.normalise_vendor("MiMo Code"), "mimo")
        self.assertEqual(concurrency.normalise_vendor("xiaomi"), "mimo")
        self.assertEqual(concurrency.normalise_vendor("muse-code"), "muse")
        self.assertEqual(concurrency.normalise_vendor("harness"), "dsh")
        self.assertTrue(slots.admit("mimocode")["admit"])
        self.assertFalse(slots.can_admit("mimo"))
        self.assertTrue(slots.can_admit("dsh"))

    def test_per_vendor_limits_independent(self):
        limits = concurrency.per_vendor_limits(
            detectors={"dsh": lambda cfg: 8, "mimo": lambda cfg: 2})
        self.assertEqual(limits, {"dsh": 8, "mimo": 2})
        # A failing detector falls back instead of poisoning the other vendor.
        def _boom(cfg):
            raise RuntimeError("no install")
        limits = concurrency.per_vendor_limits(
            detectors={"dsh": lambda cfg: 8, "mimo": _boom})
        self.assertEqual(limits["dsh"], 8)
        # Failing detector falls back to the pinned-hardware capacity (8).
        self.assertEqual(limits["mimo"], PINNED_FALLBACK)
        self.assertEqual(concurrency._fallback_concurrency(None), PINNED_FALLBACK)


class CrossVendorWorktreeTests(unittest.TestCase):
    """(b)/(c) same-repo worktrees across vendors."""

    def test_disjoint_write_sets_parallel_across_vendors(self):
        mimo = _record("m1", "mimo", "/repo", ["src/a.py"])
        dsh = _record("d1", "dsh", "/repo", ["docs/b.md"])
        decision = writesets.parallel_decision(dsh, [mimo])
        self.assertTrue(decision["parallel"])
        self.assertEqual(decision["reason"], "disjoint_confident")
        self.assertTrue(writesets.parallel_decision(mimo, [dsh])["parallel"])

    def test_overlapping_write_sets_serialise_across_vendors(self):
        mimo = _record("m1", "mimo", "/repo", ["src/a.py"])
        dsh = _record("d1", "dsh", "/repo", ["src/a.py", "src/c.py"])
        decision = writesets.parallel_decision(dsh, [mimo])
        self.assertFalse(decision["parallel"])
        self.assertEqual(decision["reason"], "write_set_overlap")
        self.assertFalse(writesets.parallel_decision(mimo, [dsh])["parallel"])

    def test_low_confidence_still_serialises(self):
        mimo = _record("m1", "mimo", "/repo", ["src/a.py"])
        dsh = _record("d1", "dsh", "/repo", ["docs/b.md"], confidence=0.4)
        decision = writesets.parallel_decision(dsh, [mimo])
        self.assertFalse(decision["parallel"])
        self.assertEqual(decision["reason"], "low_confidence")


class WorktreeAdmissionTests(unittest.TestCase):
    """Slots + write-set decision combined, both vendors at once."""

    def setUp(self):
        # Seam: module-under-test -> capacity.fallback_concurrency ->
        # capacity._resolve_resources -> resources.detect_resources().
        _patcher = mock.patch.object(
            resources, "detect_resources",
            return_value=dict(PINNED_RESOURCES))
        _patcher.start()
        self.addCleanup(_patcher.stop)

    def test_mimo_running_admits_dsh_with_parallel_worktree(self):
        slots = concurrency.VendorSlots({"mimo": 1, "dsh": 1})
        mimo = _record("m1", "mimo", "/repo", ["src/a.py"])
        dsh = _record("d1", "dsh", "/repo", ["docs/b.md"])
        first = writesets.worktree_admission(mimo, [], slots=slots)
        self.assertTrue(first["admit"])
        self.assertEqual(first["vendor"], "mimo")
        self.assertTrue(first["slot"]["admit"])
        second = writesets.worktree_admission(dsh, [mimo], slots=slots)
        self.assertTrue(second["admit"])
        self.assertEqual(second["vendor"], "dsh")
        self.assertTrue(second["worktree"]["parallel"])
        self.assertEqual(second["worktree"]["reason"], "disjoint_confident")

    def test_overlapping_sets_admit_but_serialise(self):
        slots = concurrency.VendorSlots({"mimo": 2, "dsh": 2})
        mimo = _record("m1", "mimo", "/repo", ["src/a.py"])
        dsh = _record("d1", "dsh", "/repo", ["src/a.py"])
        writesets.worktree_admission(mimo, [], slots=slots)
        second = writesets.worktree_admission(dsh, [mimo], slots=slots)
        self.assertTrue(second["admit"])
        self.assertFalse(second["worktree"]["parallel"])
        self.assertEqual(second["worktree"]["reason"], "write_set_overlap")

    def test_full_vendor_slots_reject_without_touching_other_vendor(self):
        slots = concurrency.VendorSlots({"mimo": 1, "dsh": 1})
        mimo_a = _record("m1", "mimo", "/repo", ["src/a.py"])
        mimo_b = _record("m2", "mimo", "/repo", ["src/b.py"])
        dsh = _record("d1", "dsh", "/repo", ["docs/b.md"])
        self.assertTrue(writesets.worktree_admission(mimo_a, [], slots=slots)["admit"])
        blocked = writesets.worktree_admission(mimo_b, [mimo_a], slots=slots)
        self.assertFalse(blocked["admit"])
        self.assertEqual(blocked["slot"]["reason"], "vendor_slots_full")
        # The dsh vendor is untouched by the MiMo slot exhaustion.
        ok = writesets.worktree_admission(dsh, [mimo_a], slots=slots)
        self.assertTrue(ok["admit"])
        self.assertTrue(ok["worktree"]["parallel"])

    def test_no_slots_object_keeps_plain_decision(self):
        mimo = _record("m1", "mimo", "/repo", ["src/a.py"])
        dsh = _record("d1", "dsh", "/repo", ["docs/b.md"])
        result = writesets.worktree_admission(dsh, [mimo])
        self.assertTrue(result["admit"])
        self.assertIsNone(result["slot"])
        self.assertTrue(result["worktree"]["parallel"])
        self.assertEqual(result["vendor"], "dsh")


if __name__ == "__main__":
    unittest.main()
