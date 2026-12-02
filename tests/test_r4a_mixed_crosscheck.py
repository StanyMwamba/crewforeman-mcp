"""Round 4a-2 per-vendor crosscheck for mixed jobs (Codex NEW item).

Covers (REVIEW_CODEX_R4A BLOCKING NEW crosscheck item, harness side):

- Crosscheck parts are attributed to the vendor that owns their files
  (persisted mixed assignments); each part's checker crew is paired
  inside the same vendor's environment, never across vendors
  (``part_vendors`` / ``vendor_pairing`` on the record).
- A fix round processes only one vendor's parts with that vendor's own
  target: a mixed round never runs both vendors' parts in one
  environment.  Evidence is combined for the single independent review.
- A mixed job whose parts all map to one vendor still fixes inside
  that vendor's environment (affinity target, not the builder default).

Every test fails on the pre-R4a-2 code (no vendor dimension anywhere:
single global plan/pairing/fix target).
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from crewforeman_mcp import crosscheck as C
from crewforeman_mcp import harness as H


def _slice(name, writes):
    return {"name": name, "goal": "produce %s" % name,
            "write_set": list(writes)}


def _workers():
    return [
        {"provider": "mimo", "agents": 1, "vendor": "mimo",
         "slices": [_slice("part-a", ["a.md"])]},
        {"provider": "deepseek", "agents": 1, "vendor": "dsh",
         "slices": [_slice("part-b", ["b.md"])]},
    ]


def _run(workers=None):
    return {"workers": workers if workers is not None else _workers()}


def _record():
    return {
        "parts": [{"id": "p1", "write_set": ["a.md"]},
                  {"id": "p2", "write_set": ["b.md"]}],
        "findings": [{"id": "f1", "part_id": "p1", "status": "open",
                      "severity": "blocking", "file": "a.md", "text": "x"},
                     {"id": "f2", "part_id": "p2", "status": "open",
                      "severity": "blocking", "file": "b.md", "text": "y"}],
        "requirements": [],
    }


class TestVendorGroups(unittest.TestCase):
    """Parts + findings group by owning vendor (or None when single)."""

    def test_groups_span_vendors(self):
        groups = H._crosscheck_vendor_groups(_record(), _run())
        self.assertIsNotNone(groups)
        by_vendor = {v: ([p["id"] for p in ps], [f["id"] for f in fs])
                     for v, _a, ps, fs in groups}
        self.assertEqual(set(by_vendor), {"mimo", "dsh"})
        self.assertEqual(by_vendor["mimo"][0], ["p1"])
        self.assertEqual(by_vendor["mimo"][1], ["f1"])
        self.assertEqual(by_vendor["dsh"][0], ["p2"])
        self.assertEqual(by_vendor["dsh"][1], ["f2"])

    def test_single_vendor_returns_single_group(self):
        record = {"parts": [{"id": "p1", "write_set": ["a.md"]},
                            {"id": "p2", "write_set": ["a.md"]}],
                  "findings": [{"id": "f1", "part_id": "p1",
                                "status": "open"}],
                  "requirements": []}
        run = {"workers": [{"provider": "mimo", "agents": 1,
                            "vendor": "mimo",
                            "slices": [_slice("part-a", ["a.md"])]},
                           {"provider": "deepseek", "agents": 1,
                            "vendor": "dsh",
                            "slices": [_slice("part-b", ["b.md"])]}]}
        groups = H._crosscheck_vendor_groups(record, run)
        self.assertIsNotNone(groups)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0][0], "mimo")

    def test_non_mixed_returns_none(self):
        self.assertIsNone(H._crosscheck_vendor_groups(
            _record(), {"workers": [{"provider": "deepseek"}]}))
        self.assertIsNone(H._crosscheck_vendor_groups(_record(), {}))

    def test_legacy_record_without_slices_returns_none(self):
        run = {"workers": [{"provider": "mimo", "vendor": "mimo"},
                           {"provider": "deepseek", "vendor": "dsh"}]}
        self.assertIsNone(H._crosscheck_vendor_groups(_record(), run))

    def test_group_targets_resolve_per_vendor(self):
        # The fix round for each group resolves its OWN worker target:
        # mimo parts never fix on the dsh binary and vice versa.
        from crewforeman_mcp import model_policy
        groups = H._crosscheck_vendor_groups(_record(), _run())
        seen = {}
        for vendor, _agents, _parts, _findings in groups:
            target, _transport, _bin, _pin = H._mixed_worker_target(
                {"dsh_provider": "deepseek",
                 "dsh_model": "deepseek-flash",
                 "mimo_default_model": "mimo-default",
                 "muse_default_model": "muse-ember-1.0"},
                {"provider": vendor, "vendor": vendor, "agents": 1}, {})
            get = (lambda n: target.get(n) if isinstance(target, dict)
                   else getattr(target, n, ""))
            seen[vendor] = (get("provider"), get("model"))
        self.assertIn("mimo", seen["mimo"][0])
        self.assertEqual(seen["dsh"], ("deepseek", "deepseek-flash"))
        self.assertNotEqual(seen["mimo"], seen["dsh"])


class TestFindingsScoping(unittest.TestCase):
    """A vendor's fix list never carries another vendor's parts."""

    def test_scoping_by_part_id_and_file(self):
        owned = {"p1": ("mimo", {"id": "p1"}),
                 "p2": ("dsh", {"id": "p2"})}
        findings = [
            {"id": "f1", "part_id": "p1", "status": "open"},
            {"id": "f2", "part_id": "p2", "status": "open"},
            {"id": "f3", "status": "open", "file": "b.md",
             "part_id": ""},
            {"id": "f4", "part_id": "p1", "status": "fixed"},
        ]
        cover = [("mimo", 1, ["a.md"]), ("dsh", 1, ["b.md"])]
        mimo = H._crosscheck_findings_for(findings, [], owned, "mimo",
                                          cover)
        dsh = H._crosscheck_findings_for(findings, [], owned, "dsh",
                                         cover)
        self.assertEqual([f["id"] for f in mimo], ["f1", "f4"])
        self.assertEqual([f["id"] for f in dsh], ["f2", "f3"])

    def test_closed_findings_never_force_a_round(self):
        owned = {"p1": ("mimo", {"id": "p1"})}
        findings = [{"id": "f1", "part_id": "p1", "status": "fixed"}]
        cover = [("mimo", 1, ["a.md"])]
        self.assertFalse(H._crosscheck_group_has_open([{"id": "p1"}],
                                                      findings))
        self.assertTrue(H._crosscheck_group_has_open(
            [{"id": "p1"}],
            [{"id": "f2", "part_id": "p1", "status": "open"}]))
        self.assertTrue(H._crosscheck_group_has_open(
            [{"id": "p1"}], [{"checked_by": ""}]))


class TestVendorPairing(unittest.TestCase):
    """Checker crews pair inside the owning vendor's environment."""

    def test_pairing_never_crosses_vendors(self):
        record = dict(_record())
        pairs = {"p1": {"builder": "crew-1", "checker": "crew-2"},
                 "p2": {"builder": "crew-2", "checker": "crew-1"}}
        H._crosscheck_tag_vendors(record, record["parts"], pairs,
                                  _run())
        self.assertEqual(record.get("part_vendors"),
                         {"p1": "mimo", "p2": "dsh"})
        by_vendor = record.get("vendor_pairing") or {}
        self.assertEqual(set(by_vendor), {"mimo", "dsh"})
        self.assertEqual(set(by_vendor["mimo"]), {"p1"})
        self.assertEqual(set(by_vendor["dsh"]), {"p2"})
        for part in record["parts"]:
            self.assertEqual(part.get("vendor"),
                             (record.get("part_vendors") or {}).get(
                                 part.get("id")),
                             "every part's crews must pair inside its "
                             "owning vendor (old code had no vendor "
                             "dimension at all)")

    def test_non_mixed_record_unchanged(self):
        record = dict(_record())
        pairs = {"p1": {"builder": "crew-1", "checker": "crew-2"}}
        H._crosscheck_tag_vendors(record, record["parts"], pairs, {})
        self.assertNotIn("part_vendors", record)
        self.assertNotIn("vendor_pairing", record)
        self.assertTrue(all("vendor" not in p for p in record["parts"]))


# ---------------------------------------------------------------------------
# R4a-3: vendor-local contracts, separate evidence, merge before review
# ---------------------------------------------------------------------------

def _planned():
    return {"parts": [{"id": "p1", "brief": "build a",
                       "write_set": ["a.md"]},
                      {"id": "p2", "brief": "build b",
                       "write_set": ["b.md"]}]}


def _pairing():
    return {"p1": {"builder": "crew-1", "checker": "crew-2"},
            "p2": {"builder": "crew-3", "checker": "crew-4"}}


def _cc():
    return {"crews": 4, "subagents": 8, "threshold": 7.0, "max_rounds": 2}


class TestVendorContracts(unittest.TestCase):
    """Initial workers get vendor-local contracts (R4a-3 R3#2)."""

    def test_contract_carries_only_owned_parts(self):
        contract = C.build_vendor_contract(
            _cc(), _planned(), _pairing(), "Brief R1 R2.", ["p1"], "mimo")
        self.assertIn("p1", contract)
        self.assertIn("CROSSCHECK.mimo.json", contract)
        self.assertIn("Your parts: p1", contract)
        # The other vendor's pairing line must not travel along.
        self.assertNotIn("- p2: build with", contract)
        self.assertNotIn("crew-3", contract)
        # The shared artifact is never the write target (its only mention
        # is the prohibition in the scope section).
        self.assertNotIn("Write/update `CROSSCHECK.json`", contract)
        self.assertNotIn("the updated `CROSSCHECK.json`", contract)

    def test_contract_falls_back_when_nothing_matches(self):
        fallback = C.build_contract(
            _cc(), _planned(), _pairing(), "Brief.")
        self.assertEqual(
            C.build_vendor_contract(
                _cc(), _planned(), _pairing(), "Brief.", ["nope"], "mimo"),
            fallback)

    def test_worker_contract_selects_owned_parts(self):
        worker = {"provider": "mimo", "vendor": "mimo", "agents": 1,
                  "slices": [_slice("part-a", ["a.md"])]}
        contract = H._crosscheck_worker_contract(
            _cc(), _planned(), _pairing(), "Brief R1 R2.",
            _planned()["parts"], worker, "mimo", "GLOBAL")
        self.assertNotEqual(contract, "GLOBAL")
        self.assertIn("CROSSCHECK.mimo.json", contract)
        self.assertNotIn("- p2: build with", contract)

    def test_worker_with_all_parts_keeps_global_contract(self):
        worker = {"provider": "mimo", "vendor": "mimo", "agents": 1,
                  "slices": [_slice("part-a", ["a.md"]),
                             _slice("part-b", ["b.md"])]}
        self.assertEqual(
            H._crosscheck_worker_contract(
                _cc(), _planned(), _pairing(), "Brief.",
                _planned()["parts"], worker, "mimo", "GLOBAL"),
            "GLOBAL")


class TestVendorFixTasks(unittest.TestCase):
    """Fix rounds scope requirements and name separate files (R4a-3)."""

    def _record(self):
        return {
            "parts": [{"id": "p1", "write_set": ["a.md"]},
                      {"id": "p2", "write_set": ["b.md"]}],
            "findings": [
                {"id": "F1", "part_id": "p1", "status": "open",
                 "severity": "blocking", "file": "a.md", "line": 1,
                 "text": "broken a", "evidence": "cmd a"},
                {"id": "F2", "part_id": "p2", "status": "open",
                 "severity": "blocking", "file": "b.md", "line": 2,
                 "text": "broken b", "evidence": "cmd b"}],
            "requirements": [
                {"id": "R1", "text": "a works", "part_id": "p1",
                 "checked_by": ""},
                {"id": "R2", "text": "b works", "part_id": "p2",
                 "checked_by": ""}],
        }

    def test_fix_task_scopes_requirements_per_vendor(self):
        record = self._record()
        evaluation = {"score": 5.0, "threshold": 7.0}
        task, artifact = H._crosscheck_vendor_fix_task(
            _cc(), record, evaluation, 2, "Brief.", "mimo",
            [{"id": "p1"}],
            [f for f in record["findings"] if f["part_id"] == "p1"])
        self.assertEqual(artifact, "CROSSCHECK.mimo.json")
        self.assertIn("CROSSCHECK.mimo.json", task)
        self.assertIn("R1", task)
        # Another vendor's requirement id must not travel along (old
        # fix rounds carried the global requirements in every prompt).
        self.assertNotIn("R2", task)
        self.assertNotIn("F2", task)

    def test_unmapped_requirements_are_kept(self):
        record = self._record()
        record["requirements"].append(
            {"id": "R9", "text": "global note", "checked_by": ""})
        evaluation = {"score": 5.0, "threshold": 7.0}
        task, _artifact = H._crosscheck_vendor_fix_task(
            _cc(), record, evaluation, 2, "Brief.", "mimo",
            [{"id": "p1"}],
            [f for f in record["findings"] if f["part_id"] == "p1"])
        self.assertIn("R9", task)


class TestVendorEvidenceMerge(unittest.TestCase):
    """Separate per-vendor files merge before the review (R4a-3)."""

    def test_separate_files_merge_without_loss(self):
        root = Path(tempfile.mkdtemp(prefix="r4a-xcheck-"))
        self.addCleanup(shutil.rmtree, root, True)
        mimo_data = {
            "parts": [{"id": "p1", "status": "fixed"}],
            "findings": [{"id": "F1", "part_id": "p1",
                            "status": "fixed"}],
            "requirements": [{"id": "R1", "part_id": "p1",
                                "checked_by": "crew-2",
                                "passed": True}],
            "rounds": [{"round": 2, "score": 8.0}]}
        dsh_data = {
            "parts": [{"id": "p2", "status": "fixed"}],
            "findings": [{"id": "F2", "part_id": "p2",
                            "status": "fixed"}],
            "requirements": [{"id": "R2", "part_id": "p2",
                                "checked_by": "crew-4",
                                "passed": True}],
            "rounds": [{"round": 2, "score": 9.0}]}
        (root / "CROSSCHECK.mimo.json").write_text(
            json.dumps(mimo_data), encoding="utf-8")
        (root / "CROSSCHECK.dsh.json").write_text(
            json.dumps(dsh_data), encoding="utf-8")
        loaded = []
        for vendor in ("mimo", "dsh"):
            artifact = C.load_artifact(
                str(root), C.vendor_artifact_name(vendor))
            self.assertEqual(artifact.get("status"), "ok")
            loaded.append(artifact["data"])
        # A shared single file would have lost one vendor (last writer
        # wins); the per-vendor files both survive the merge.
        combined = C.merge_vendor_artifacts(loaded)
        record = C.merge_artifact({"parts": [], "findings": [],
                                   "requirements": [], "rounds": []},
                                  combined)
        self.assertEqual(
            sorted(p["id"] for p in record["parts"]), ["p1", "p2"])
        self.assertEqual(
            sorted(f["id"] for f in record["findings"]), ["F1", "F2"])
        self.assertEqual(
            sorted(r["id"] for r in record["requirements"]),
            ["R1", "R2"])
        self.assertEqual(len(record["rounds"]), 2)

    def test_merge_unions_with_existing_record(self):
        # Vendor evidence wins per id; untouched wave-1 rows survive.
        record = {"parts": [{"id": "p1", "status": "open"},
                            {"id": "p9", "status": "open"}],
                  "findings": [], "requirements": [], "rounds": []}
        vendor = {"parts": [{"id": "p1", "status": "fixed"}],
                  "findings": [], "requirements": [], "rounds": []}
        fallback = {key: list(record.get(key) or [])
                    for key in ("parts", "findings", "requirements",
                                "rounds", "rescues", "crews")}
        merged = C.merge_artifact(
            record, C.merge_vendor_artifacts([vendor, fallback]))
        by_id = {p["id"]: p for p in merged["parts"]}
        self.assertEqual(by_id["p1"]["status"], "fixed")
        self.assertIn("p9", by_id)


if __name__ == "__main__":
    unittest.main()
