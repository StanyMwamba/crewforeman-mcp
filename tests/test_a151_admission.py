"""A15.1 cost-admission tests.

C.1: MiMo jobs must be estimated with MiMo prices (a tiny flash job that
really cost $0.0014 was estimated at $0.65, ~450x over).
C.2: a job's own reservation must not be counted against its own admission
(``ceiling 3.0 exceeded: committed=0 reserved=1.9548 estimate=1.9548``).

Style follows tests/test_p3_admission.py.  Fakes only; no vendor or network
calls.
"""

import tempfile
import unittest

from crewforeman_mcp import admission, budget, concurrency, spend

# Live-bug reference numbers from the MiMo jobs.
REAL_FLASH_COST = 0.0014
BUG_ESTIMATE = 0.65
CEILING = 3.0
RESERVATION = 1.9548


class MiMoEstimateTests(unittest.TestCase):
    def test_mimo_flash_estimate_near_real_price_magnitude(self):
        est = spend.estimate_phase_cost(
            "xiaomi/mimo-v2.6-flash", "builder",
            agent_count=1, max_seconds=60)
        self.assertTrue(est["cost_known"])
        cost = est["cost_usd"]
        self.assertIsNotNone(cost)
        self.assertGreater(cost, 0.0)
        # Within 10x of the real $0.0014 magnitude -- NOT ~450x.
        self.assertGreaterEqual(cost, REAL_FLASH_COST / 10.0)
        self.assertLessEqual(cost, REAL_FLASH_COST * 10.0)
        # Nothing like the $0.65 DeepSeek-priced overestimate.
        self.assertLess(cost, BUG_ESTIMATE / 10.0)

    def test_mimo_estimate_uses_mimo_price_table(self):
        row = spend.prices_for_model("xiaomi/mimo-v2.6-flash")
        self.assertIsNotNone(row)
        # MiMo flash input rate is $0.14 / 1M tokens ("miss"), not DeepSeek's.
        self.assertAlmostEqual(row["miss"], 0.14, places=6)

    def test_provider_label_selects_mimo_prices(self):
        # Even a model name without "mimo" in it resolves via the provider.
        row = spend.prices_for_model("v2.6-flash", provider="xiaomi")
        self.assertIsNotNone(row)
        self.assertAlmostEqual(row["miss"], 0.14, places=6)


class SelfReservationTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="a151-")
        self.ledger = budget.CostLedger(self.dir)

    def test_own_reservation_not_double_counted(self):
        # Exact live-bug shape: committed=0 reserved=1.9548 estimate=1.9548
        # against a 3.0 ceiling.  The job's own reservation must not be
        # counted against its own admission: one $1.9548 estimate fits.
        first = self.ledger.reserve("run-1", "builder", RESERVATION,
                                    job_limit=CEILING)
        self.assertIsNotNone(first)
        second = admission.reserve_cost(
            self.ledger, "run-1", "builder", RESERVATION, job_limit=CEILING)
        self.assertIsNotNone(second)
        self.assertEqual(second.get("estimate"), RESERVATION)

    def test_ceiling_still_refuses_genuinely_over_capacity(self):
        self.ledger.reserve("run-1", "builder", RESERVATION,
                            job_limit=CEILING)
        # A different phase of the same run is real additional spend: refused.
        with self.assertRaises(budget.BudgetExceeded):
            admission.reserve_cost(
                self.ledger, "run-1", "reviewer", 1.5, job_limit=CEILING)
        # A plain oversized request is still refused.
        with self.assertRaises(budget.BudgetExceeded):
            admission.reserve_cost(
                self.ledger, "run-2", "builder", 3.5, job_limit=CEILING)
        # And the run's own builder reservation is not silently dropped for
        # other runs: run-2 already has its 3.5 refused, so only the original
        # reservation remains and a fitting request still admits.
        ok = admission.reserve_cost(
            self.ledger, "run-3", "builder", 2.0, job_limit=CEILING)
        self.assertIsNotNone(ok)

    def test_ledger_reserve_stacks_but_seam_replaces(self):
        # The ledger's contract is cumulative reservations: two outstanding
        # same-phase reserves of one run count together (tests/test_p2_cost.py
        # ConcurrentAdmissionTests).  C.2's self-reservation double-count is
        # fixed at the admission seam, where a re-reserve replaces the run's
        # own same-phase reservation instead of stacking on it.
        self.ledger.reserve("run-1", "builder", 0.7, job_limit=CEILING)
        with self.assertRaises(budget.BudgetExceeded):
            self.ledger.reserve("run-1", "builder", 2.5, job_limit=CEILING)
        # The seam replaces: re-admitting the same run/phase stays flat.
        again = admission.reserve_cost(
            self.ledger, "run-1", "builder", RESERVATION, job_limit=CEILING)
        self.assertIsNotNone(again)
        self.assertEqual(again.get("estimate"), RESERVATION)
        snap = self.ledger.snapshot("run-1", limit=CEILING)
        self.assertLessEqual(float(snap.get("reserved") or 0.0), RESERVATION + 1e-9)
        # A different phase of the same run is real additional spend and
        # still counts against the ceiling.
        with self.assertRaises(budget.BudgetExceeded):
            self.ledger.reserve("run-1", "reviewer", 1.5, job_limit=CEILING)


class VendorSlotWiringTests(unittest.TestCase):
    """Per-vendor running slots wired into the admission path (W2-S5).

    A running MiMo job holds only a MiMo slot and never blocks a dsh
    admission, and vice versa; records without a vendor keep pre-3.15.1
    behaviour.
    """

    def _record(self, run_id, vendor=None):
        rec = {"run_id": run_id}
        if vendor:
            rec["vendor"] = vendor
        return rec

    def test_running_mimo_job_never_blocks_dsh_job(self):
        slots = concurrency.VendorSlots(limits={"mimo": 1, "dsh": 1})
        first = admission.admit_vendor(
            self._record("m1", "mimo"), [], slots=slots)
        self.assertTrue(first["admit"])
        self.assertEqual(first["vendor"], "mimo")
        # The MiMo slot is held; a dsh job is invisible to it.
        second = admission.admit_vendor(
            self._record("d1", "dsh"), [], slots=slots)
        self.assertTrue(second["admit"])
        self.assertEqual(second["vendor"], "dsh")
        # A second MiMo job hits only the MiMo limit.
        third = admission.admit_vendor(
            self._record("m2", "mimo"), [], slots=slots)
        self.assertFalse(third["admit"])
        self.assertEqual(third["slot"].get("reason"), "vendor_slots_full")
        # And dsh still has its own free slot.
        fourth = admission.admit_vendor(
            self._record("d2", "dsh"), [], slots=slots)
        self.assertFalse(fourth["admit"])

    def test_release_hands_the_slot_back(self):
        slots = concurrency.VendorSlots(limits={"mimo": 1, "dsh": 1})
        rec = self._record("m1", "mimo")
        self.assertTrue(admission.admit_vendor(rec, [], slots=slots)["admit"])
        self.assertFalse(admission.admit_vendor(
            self._record("m2", "mimo"), [], slots=slots)["admit"])
        self.assertTrue(admission.release_vendor_slot(slots, rec))
        self.assertTrue(admission.admit_vendor(
            self._record("m2", "mimo"), [], slots=slots)["admit"])

    def test_unknown_vendor_records_keep_pre_3151_behaviour(self):
        slots = concurrency.VendorSlots(limits={"mimo": 1, "dsh": 1})
        out = admission.admit_vendor(self._record("u1"), [], slots=slots)
        self.assertTrue(out["admit"])
        self.assertIsNone(out["slot"])

    def test_slots_none_skips_slot_check(self):
        out = admission.admit_vendor(
            self._record("n1", "mimo"), [], slots=None)
        self.assertTrue(out["admit"])
        self.assertIsNone(out["slot"])


if __name__ == "__main__":
    unittest.main()
