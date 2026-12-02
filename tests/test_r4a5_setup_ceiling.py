"""Round 4a-5 slice W1-6: private checkout setup + whole-job cost ceiling.

Drives the real dispatch/metering helpers and the real fake-CLI fixture
shapes (tests/fixtures/muse/*.jsonl). Fails on the pre-fix code:

* checkout strips ``.git`` and all symlinks (behavior change);
* escaping links are skipped silently instead of refused at copy time;
* the pre-scan uses ``os.path.islink`` and misses reparse points;
* Muse ``run.usage`` envelopes (raw and parsed) yield no normalized usage,
  so the live guard never meters the Muse vendor;
* per-worker guards never aggregate both vendors into one ceiling;
* the mixed retry reservation is never settled or released.

Run under a hard timeout, e.g. from ``repo/``::

    perl -e 'alarm 120; exec @ARGV' -- python3 -m unittest \\
        tests.test_r4a5_setup_ceiling
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from crewforeman_mcp import budget as budget_mod  # noqa: E402
from crewforeman_mcp import harness as H  # noqa: E402
from crewforeman_mcp import muse_worker  # noqa: E402
from crewforeman_mcp import platforms  # noqa: E402

FIXTURES = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "fixtures", "muse")


def _ws(root, with_git=True):
    ws = os.path.join(root, "ws")
    os.makedirs(ws)
    with open(os.path.join(ws, "file.txt"), "w") as fh:
        fh.write("hello\n")
    if with_git:
        git = os.path.join(ws, ".git")
        os.makedirs(git)
        with open(os.path.join(git, "config"), "w") as fh:
            fh.write("[core]\n\trepositoryformatversion = 0\n")
        with open(os.path.join(git, "HEAD"), "w") as fh:
            fh.write("ref: refs/heads/main\n")
    return ws


def _muse_usage_events():
    raws, parseds = [], []
    for name in sorted(os.listdir(FIXTURES)):
        if not name.endswith(".jsonl"):
            continue
        with open(os.path.join(FIXTURES, name)) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                raw = json.loads(line)
                if raw.get("payload_type") != "run.usage":
                    continue
                raws.append(raw)
                parseds.append(muse_worker.parse_event(raw))
    assert raws, "expected run.usage lines in %s" % FIXTURES
    return raws, parseds


def _token_total(usage):
    return sum(float(usage.get(k) or 0) for k in (
        "input_tokens", "inputTokens", "output_tokens",
        "outputTokens", "cache_read_tokens", "cacheReadTokens",
        "cached_input_tokens"))


_MISSING = object()


class SetupCeilingTest(unittest.TestCase):
    def setUp(self):
        self._saved = []

    def tearDown(self):
        for obj, name, old in reversed(self._saved):
            try:
                if old is _MISSING:
                    try:
                        delattr(obj, name)
                    except AttributeError:
                        pass
                else:
                    setattr(obj, name, old)
            except Exception:
                pass
        self._saved = []

    def _patch(self, obj, name, value):
        old = getattr(obj, name, _MISSING)
        self._saved.append((obj, name, old))
        setattr(obj, name, value)

    def test_checkout_preserves_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            dest = os.path.join(tmp, "dest")
            H._copy_workspace_isolated(ws, dest)
            self.assertTrue(
                os.path.isfile(os.path.join(dest, ".git", "config")))
            self.assertTrue(
                os.path.isfile(os.path.join(dest, ".git", "HEAD")))
            self.assertTrue(
                os.path.isfile(os.path.join(dest, "file.txt")))

    def test_checkout_preserves_safe_in_tree_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            os.symlink("file.txt", os.path.join(ws, "safe-link"))
            os.mkdir(os.path.join(ws, "sub"))
            os.symlink("sub", os.path.join(ws, "safe-dir-link"))
            dest = os.path.join(tmp, "dest")
            H._copy_workspace_isolated(ws, dest)
            for name in ("safe-link", "safe-dir-link"):
                full = os.path.join(dest, name)
                self.assertTrue(os.path.islink(full), name)
                self.assertTrue(os.path.realpath(full).startswith(
                    os.path.realpath(dest) + os.sep), name)
            with open(os.path.join(dest, "safe-link")) as fh:
                self.assertEqual(fh.read(), "hello\n")

    def test_checkout_rejects_escaping_link_at_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = os.path.join(tmp, "outside.txt")
            with open(outside, "w") as fh:
                fh.write("secret\n")
            ws = _ws(tmp)
            os.symlink(outside, os.path.join(ws, "evil"))
            dest = os.path.join(tmp, "dest")
            with self.assertRaises(H.MixedJobUnsplittable):
                H._copy_workspace_isolated(ws, dest)
            # Pre-dispatch scan flags the escape before any tree is seeded.
            self.assertIsNotNone(H._workspace_outside_link(ws))

    def test_scan_catches_reparse_point_not_only_islink(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            os.mkdir(os.path.join(ws, "junc"))
            orig = platforms.reparse_point

            def fake_reparse(path, system=None):
                if os.path.basename(str(path)) == "junc":
                    return True
                return orig(path)

            self._patch(platforms, "reparse_point", fake_reparse)
            self._patch(H, "_is_reparse", lambda p: fake_reparse(p))
            self.assertIsNotNone(H._workspace_outside_link(ws))

    def test_muse_fixture_usage_recognized_raw_and_parsed(self):
        raws, parseds = _muse_usage_events()
        nonzero = 0
        for raw, parsed in zip(raws, parseds):
            self.assertEqual(parsed.get("kind"), "usage")
            for src in (raw, parsed):
                usage = H._usage_from_event(src)
                self.assertTrue(
                    usage, "no normalized usage from %r" % (
                        src.get("payload_type") or src.get("kind"),))
                self.assertTrue(
                    set(("input_tokens", "cache_read_tokens",
                         "output_tokens")) <= set(usage), usage)
                if _token_total(usage) > 0:
                    nonzero += 1
        # Real fixtures must exercise at least one priced (nonzero) row.
        self.assertGreaterEqual(
            nonzero, 2, "no nonzero muse usage row normalized")

    def test_live_ceiling_aggregates_both_vendors(self):
        raws, parseds = _muse_usage_events()
        priced = [u for u in
                  tuple(H._usage_from_event(p) for p in parseds)
                  + tuple(H._usage_from_event(r) for r in raws)
                  if u and _token_total(u) > 0]
        self.assertTrue(priced, "need a priced muse row from fixtures")
        mimo_parsed = {"kind": "usage",
                       "usage": {"input_tokens": 1000,
                                 "output_tokens": 500}}
        guard = budget_mod.LiveCostGuard(limit=10 ** 9, reserved=0.0)
        for src in (mimo_parsed, {"models": [
                {"model": "m", "input": 700, "cached": 0, "output": 300,
                 "reasoning": 0, "calls": 1}]}):
            usage = H._usage_from_event(src)
            self.assertTrue(usage)
            guard.observe(usage)
        guard.observe(priced[0])
        self.assertTrue(guard.observable)
        self.assertEqual(guard.events, 3)

    def test_live_ceiling_aggregates_simultaneous_workers(self):
        shapes = [{"kind": "usage",
                   "usage": {"input_tokens": 10, "output_tokens": 5}},
                  {"models": [{"model": "m", "input_tokens": 20,
                                "cached_tokens": 0, "output_tokens": 7,
                                "reasoning_tokens": 0, "calls": 1}]},
                  {"payload": {"models": [{"model": "m", "input": 30,
                                            "cached": 5, "output": 9,
                                            "reasoning": 0, "calls": 1}]}}]
        guard = budget_mod.LiveCostGuard(limit=10 ** 9, reserved=0.0)

        def feed(shape, count):
            for _ in range(count):
                usage = H._usage_from_event(shape)
                assert usage
                guard.observe(usage)

        threads = [threading.Thread(target=feed, args=(s, 20))
                   for s in shapes]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertTrue(guard.observable)
        self.assertEqual(guard.events, 60)

    def test_retry_reservation_settled_or_released(self):
        calls = []
        self._patch(
            H, "_cost_settle",
            lambda run, ledger, phase, execution, job_budget, **kw:
            calls.append(("settle", phase, execution)))
        self._patch(
            H, "_cost_release",
            lambda run, ledger, phase, job_budget, **kw: calls.append(
                ("release", phase, None)))
        run = {"id": "run-1"}
        ok_exec = {"status": "done", "estimated_cost_usd": 0.01,
                   "cost_known": True}
        H._settle_or_release_retry(run, object(), "builder-retry",
                                   {"error": None}, ok_exec, object(), operation_id="fixture-reservation")
        self.assertTrue(calls and calls[-1][0] == "settle")
        self.assertEqual(calls[-1][1], "builder-retry")
        calls.clear()
        H._settle_or_release_retry(run, object(), "builder-retry",
                                   {"error": None},
                                   {"status": "error"}, object(), operation_id="fixture-reservation")
        self.assertTrue(calls and calls[-1][0] == "release")
        calls.clear()
        H._settle_or_release_retry(run, object(), "builder-retry",
                                   {"error": "refused"}, None, object())
        self.assertEqual(calls, [])

    def test_copy_rejects_nonsymlink_reparse_at_copy(self):
        # Spec S4 at copy time (not just the pre-scan): a non-symlink
        # reparse point inside the tree refuses the whole copy.
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            os.mkdir(os.path.join(ws, "junc"))
            orig = platforms.reparse_point

            def fake_reparse(path, system=None):
                if os.path.basename(str(path)) == "junc":
                    return True
                return orig(path)

            self._patch(platforms, "reparse_point", fake_reparse)
            with self.assertRaises(H.MixedJobUnsplittable):
                H._copy_workspace_isolated(ws, os.path.join(tmp, "dest"))

    def test_checkout_preserves_absolute_in_tree_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            target = os.path.join(ws, "file.txt")
            os.symlink(target, os.path.join(ws, "abs-link"))
            dest = os.path.join(tmp, "dest")
            H._copy_workspace_isolated(ws, dest)
            full = os.path.join(dest, "abs-link")
            self.assertTrue(os.path.islink(full))
            self.assertTrue(os.path.realpath(full).startswith(
                os.path.realpath(dest) + os.sep))
            with open(full) as fh:
                self.assertEqual(fh.read(), "hello\n")

    def test_pair_helpers_cover_raw_and_parsed_muse_shapes(self):
        # Every live guard meters event-else-parsed; both shapes must
        # yield normalized usage and a worker model through the helpers.
        raws, parseds = _muse_usage_events()
        covered = 0
        for raw, parsed in zip(raws, parseds):
            usage = H._usage_from_pair(raw, parsed)
            self.assertTrue(usage, "no pair usage from fixture row")
            self.assertTrue(
                set(("input_tokens", "cache_read_tokens",
                     "output_tokens")) <= set(usage))
            model = H._model_from_pair(raw, parsed)
            first = H._model_from_event(raw)
            if first:
                self.assertEqual(model, first)
            if _token_total(usage) > 0:
                covered += 1
        self.assertGreaterEqual(
            covered, 1, "no priced fixture row through pair helpers")
        self.assertEqual(H._model_from_pair({"models": [{"model": "m-syn"}]},
                                           None), "m-syn")
        self.assertEqual(H._model_from_pair(
            {"payload": {"models": [{"model": "m-raw"}]}}, None), "m-raw")

    def test_raw_muse_fixture_meters_live_guard(self):
        # Spec C1/C2: a priced RAW run.usage envelope (payload.models)
        # meters a live guard directly — the raw guard is not blind.
        raws, _ = _muse_usage_events()
        priced = [H._usage_from_event(r) for r in raws]
        priced = [u for u in priced if u and _token_total(u) > 0]
        self.assertTrue(priced, "need a priced raw muse row from fixtures")
        guard = budget_mod.LiveCostGuard(limit=10 ** 9, reserved=0.0)
        guard.observe(priced[0])
        self.assertTrue(guard.observable)
        self.assertEqual(guard.events, 1)

    def test_retry_settlement_forwards_reservation_id(self):
        seen = {}

        def fake_settle(run, ledger, phase, execution, job_budget,
                        operation_id=None):
            seen["operation_id"] = operation_id
            return {"settled": True}

        self._patch(H, "_cost_settle", fake_settle)
        self._patch(
            H, "_cost_release",
            lambda run, ledger, phase, job_budget, **kw: seen.update(
                {"released": True}))
        run = {"id": "run-1"}
        ok_exec = {"status": "done", "estimated_cost_usd": 0.01,
                   "cost_known": True}
        H._settle_or_release_retry(run, object(), "builder-retry",
                                   {"error": None}, ok_exec, object(),
                                   operation_id="res-1")
        self.assertEqual(seen.get("operation_id"), "res-1")
        self.assertNotIn("released", seen)

    def test_checkout_refuses_non_empty_root(self):
        # F1-6 (crew-2 p2): _copy_workspace_isolated must refuse a dest
        # that already holds content (MixedJobUnsplittable); an empty
        # dest still seeds.  Pin (previously zero test refs).
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            dest = os.path.join(tmp, "dest")
            os.makedirs(dest)
            with open(os.path.join(dest, "stale.txt"), "w") as fh:
                fh.write("stale\n")
            with self.assertRaises(H.MixedJobUnsplittable):
                H._copy_workspace_isolated(ws, dest)
            # A fresh empty root still seeds (no over-refusal).
            dest2 = os.path.join(tmp, "dest2")
            os.makedirs(dest2)
            H._copy_workspace_isolated(ws, dest2)
            self.assertTrue(
                os.path.isfile(os.path.join(dest2, "file.txt")))

    def test_checkout_refuses_symlinked_root(self):
        # Lead-F (R5-F23): a destination root that IS a symlink must
        # refuse (seeding through it would escape the fresh root).
        # Fail-old: the copy proceeds into the link target.
        with tempfile.TemporaryDirectory() as tmp:
            ws = _ws(tmp)
            target = os.path.join(tmp, "target")
            os.makedirs(target)
            link = os.path.join(tmp, "dest")
            os.symlink(target, link)
            with self.assertRaises(H.MixedJobUnsplittable):
                H._copy_workspace_isolated(ws, link)
            self.assertEqual(os.listdir(target), [],
                             "nothing may be written through a refused "
                             "symlinked root")

    def test_worker_usage_pair_is_single_block(self):
        # F1-6 (crew-2 p2): usage normalization is single-block:
        # _usage_from_event never returns a list, and
        # _usage_from_pair(raw, parsed) returns ONE dict for the same
        # event (event-else-parsed), never raw+parsed summed.  Guards
        # double-count regressions; mirrors the run["worker_usage"]
        # one-entry-per-worker shape.  Pin.
        raws, parseds = _muse_usage_events()
        dual = 0
        for raw, parsed in zip(raws, parseds):
            usage = H._usage_from_pair(raw, parsed)
            self.assertIsInstance(
                usage, dict,
                "pair helper must yield a single block, not a list")
            self.assertTrue(
                set(("input_tokens", "cache_read_tokens",
                     "output_tokens")) <= set(usage), usage)
            ru = H._usage_from_event(raw) or {}
            pu = H._usage_from_event(parsed) or {}
            self.assertIsInstance(ru, dict)
            self.assertIsInstance(pu, dict)
            rt, pt = _token_total(ru), _token_total(pu)
            if rt > 0 and pt > 0:
                tot = _token_total(usage)
                self.assertAlmostEqual(
                    tot, max(rt, pt),
                    delta=max(rt, pt) * 0.01 + 1e-9,
                    msg="same event in two shapes must stay one "
                    "block, not raw+parsed summed: raw=%r parsed=%r "
                    "pair=%r" % (rt, pt, tot))
                dual += 1
        self.assertGreaterEqual(
            dual, 1, "need a dual-priced fixture row to pin")
        # Single-block across vendor shapes (never a list of blocks).
        for shape in ({"kind": "usage",
                       "usage": {"input_tokens": 10,
                                 "output_tokens": 5}},
                      {"models": [{"model": "m", "input": 30,
                                    "cached": 5, "output": 9,
                                    "reasoning": 0, "calls": 1}]}):
            one = H._usage_from_event(shape)
            self.assertIsInstance(one, dict, shape)


if __name__ == "__main__":
    unittest.main()
