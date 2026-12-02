"""JF1: stale-takeover claims are mutually exclusive.

_w2_claim_takeover serializes the read/liveness/remove/rewrite slow path
under an inter-process file lock, so overlapping stale-takeover resumes
cannot both win one checkout (the old unlocked path multi-won ~96%).
Fail-old: pristine 0b1c567 has no _w2_claim_takeover (import ERROR).
"""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from crewforeman_mcp import platforms as platforms_mod
from crewforeman_mcp.harness import _w2_claim_takeover


def _me():
    return {"run_id": "jf1-test", "pid": os.getpid(),
            "thread": threading.get_ident(), "ts": time.time()}


def _stale_claim(path):
    with open(path, "w") as handle:
        json.dump({"run_id": "old-run", "pid": 888888881,
                   "thread": 3, "ts": 0.0}, handle)


class ClaimExclusionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jf1-claim-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "crewforeman-worker-w0-jf1")
        os.makedirs(self.root)
        self.cp = self.root + ".resume-claim"

    def test_concurrent_stale_takeover_single_winner(self):
        # Behavioral pin: barrier-aligned stale takeovers single-win.
        # (Pre-fix this multi-wins only under scheduling skew -- proven
        # by the J-T1/R9/c1 probes under load -- so the deterministic
        # guards are the lock-engagement pin below plus helper-absence
        # on pristine trees.)
        nthreads = 12
        rounds = 40
        for _ in range(rounds):
            _stale_claim(self.cp)
            bar = threading.Barrier(nthreads)
            bar2 = threading.Barrier(nthreads)
            out = [None] * nthreads

            def one(i):
                bar.wait()
                won = _w2_claim_takeover(self.cp, _me(), 1800.0)
                # Rendezvous BEFORE reading back: every thread is still
                # alive here, so a loser always observes a live winner
                # (without this, winners exit first and every takeover
                # legitimately sees a dead holder).
                bar2.wait()
                if won:
                    try:
                        with open(self.cp) as handle:
                            cur = json.load(handle)
                    except Exception:
                        cur = {}
                    out[i] = cur.get("thread") == threading.get_ident()
                else:
                    out[i] = False

            threads = [threading.Thread(target=one, args=(i,))
                       for i in range(nthreads)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(
                sum(1 for mine in out if mine), 1,
                "stale-takeover race: %r (want exactly one winner)" % (out,))

    def test_live_holder_refused(self):
        with open(self.cp, "w") as handle:
            json.dump(_me(), handle)
        self.assertFalse(_w2_claim_takeover(self.cp, _me(), 1800.0))

    def test_malformed_claim_refused(self):
        with open(self.cp, "w") as handle:
            handle.write("not-json{{{")
        self.assertFalse(_w2_claim_takeover(self.cp, _me(), 1800.0))

    def test_missing_claim_taken_over(self):
        self.assertTrue(_w2_claim_takeover(self.cp, _me(), 1800.0))

    def test_takeover_engages_claim_adjacent_file_lock(self):
        # Deterministic mechanism pin: the slow path must serialize
        # through platforms.file_lock on a claim-adjacent path.  Fails
        # if the lock is removed or bypassed (the race test above only
        # fails under scheduling skew).
        _stale_claim(self.cp)
        real_lock = platforms_mod.file_lock
        seen = []

        def _recording(path, *args, **kwargs):
            seen.append(str(path))
            return real_lock(path, *args, **kwargs)

        with mock.patch.object(platforms_mod, "file_lock",
                               side_effect=_recording):
            self.assertTrue(_w2_claim_takeover(self.cp, _me(), 1800.0))
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].endswith(".resume-claim.lock"),
                        "lock path %r is not claim-adjacent" % (seen[0],))


if __name__ == "__main__":
    unittest.main()
