"""4.2.1 wave 9 (p1): crosscheck plan repair, gate modes, writesets,
reviewer degrade, pipeline mode/capture.  Stdlib only, no network."""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest

from crewforeman_mcp import crosscheck, gate, pipeline, reviewer_vendor, writesets


def _part(ident, writes, deps=None, builder="crew-1", checker="crew-2",
          status="built"):
    return {"id": ident, "title": ident, "write_set": list(writes),
            "depends_on": list(deps or []), "builder_crew": builder,
            "checker_crew": checker, "status": status}


def _requirement(ident, part="p1", crew="crew-2", evidence="command: ok",
                 passed=True):
    return {"id": ident, "text": ident, "part_id": part, "required": True,
            "checked_by": crew, "evidence": evidence, "passed": passed}


def _full():
    parts = [_part("p1", ["a.py"]), _part("p2", ["b.py"],
                                          builder="crew-2",
                                          checker="crew-1")]
    findings = [
        {"id": "F1", "part_id": "p1", "severity": "blocking",
         "status": "fixed", "found_by_crew": "crew-2",
         "text": "breaks on empty input",
         "fix": {"crew": "crew-1", "round": 2,
                 "evidence": "command: patch applied"},
         "confirmation": {"crew": "crew-2", "confirmed": True,
                          "evidence": "command: test -q; 12 passed"}},
        {"id": "F2", "part_id": "p1", "severity": "minor",
         "status": "justified", "found_by_crew": "crew-2",
         "text": "style",
         "justification": {"text": "matches the existing public API",
                           "accepted_by_crew": "crew-2"}},
    ]
    requirements = [_requirement("R1", "p1", "crew-2"),
                    _requirement("R2", "p2", "crew-1")]
    return parts, findings, requirements


def _git(args, cwd):
    subprocess.run(["git"] + args, cwd=cwd, check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class PlanRepairTests(unittest.TestCase):
    def _plan_invalid_eval(self):
        parts, findings, requirements = _full()
        result = crosscheck.evaluate(
            parts, findings, requirements, {"status": "passed"},
            threshold=10.0, brief_count=2,
            plan_status="invalid", plan_errors=["parts overlap"])
        return parts, findings, requirements, result

    def test_plan_invalid_keeps_score_and_fails_gate(self):
        _, _, _, result = self._plan_invalid_eval()
        self.assertGreater(result["score"], 0.0)
        self.assertFalse(result["passed"])
        self.assertTrue(result["plan_repair"])
        joined = " ".join(result["reasons"])
        self.assertIn("plan_invalid", joined)
        self.assertIn("parts overlap", joined)

    def test_plan_repair_needed(self):
        self.assertTrue(crosscheck.plan_repair_needed({"status": "invalid"}, 0))
        self.assertFalse(crosscheck.plan_repair_needed({"status": "invalid"}, 1))
        self.assertFalse(crosscheck.plan_repair_needed({"status": "ok"}, 0))

    def test_loop_decision_grants_one_repair_at_max_rounds(self):
        _, _, _, result = self._plan_invalid_eval()
        cc = {"max_rounds": 3, "threshold": 10.0}
        self.assertEqual(
            crosscheck.loop_decision(3, result, cc, plan_repairs=0), "fix")
        self.assertEqual(
            crosscheck.loop_decision(3, result, cc, plan_repairs=1), "stop")

    def test_build_fix_task_names_plan_errors_and_plan_file(self):
        parts, findings, requirements, result = self._plan_invalid_eval()
        cc = {"max_rounds": 3, "threshold": 10.0}
        record = {"parts": parts, "findings": findings,
                  "requirements": requirements,
                  "plan": {"status": "invalid", "errors": ["parts overlap"]}}
        text = crosscheck.build_fix_task(cc, record, result, 1, "prompt")
        self.assertIn("parts overlap", text)
        self.assertIn("PLAN.json", text)


class GateModeTests(unittest.TestCase):
    def test_mode_change_list_only_common_flips(self):
        changes = gate.mode_change_list(
            {"a.sh": True, "b.py": False},
            {"a.sh": False, "b.py": False, "c.sh": True})
        self.assertEqual([c["path"] for c in changes], ["a.sh"])

    def test_mode_violations_suppresses_exact_and_prefix(self):
        before = {"a.sh": True, "sub/x.sh": True, "keep.py": True}
        after = {"a.sh": False, "sub/x.sh": False, "keep.py": False}
        self.assertEqual(
            [c["path"] for c in gate.mode_violations(before, after)],
            ["a.sh", "keep.py", "sub/x.sh"])
        self.assertEqual(
            [c["path"] for c in gate.mode_violations(before, after, ["a.sh"])],
            ["keep.py", "sub/x.sh"])
        self.assertEqual(
            [c["path"] for c in gate.mode_violations(before, after, ["sub/"])],
            ["a.sh", "keep.py"])
        self.assertEqual(
            gate.mode_violations(before, after, ["a.sh", "sub/", "keep.py"]),
            [])

    def test_mode_separator_normalisation(self):
        before = {"sub\\x.sh": True, "./a.sh": True}
        after = {"sub/x.sh": False, "a.sh": False}
        self.assertEqual(
            [c["path"] for c in gate.mode_change_list(before, after)],
            ["a.sh", "sub/x.sh"])
        self.assertEqual(
            gate.mode_violations(before, after, ["sub/", "a.sh"]), [])


@unittest.skipUnless(os.name != "nt", "exec bits are POSIX-only")
@unittest.skipIf(shutil.which("git") is None, "git not available")
class GateGitIndexTests(unittest.TestCase):
    def _repo(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = tmp.name
        _git(["init", "-q"], repo)
        _git(["config", "user.email", "t@example.com"], repo)
        _git(["config", "user.name", "T"], repo)
        path = os.path.join(repo, "run.sh")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\necho hi\n")
        os.chmod(path, 0o755)
        _git(["add", "run.sh"], repo)
        _git(["commit", "-q", "-m", "init"], repo)
        return repo

    def test_index_exec_bit_survives_working_tree_flip(self):
        repo = self._repo()
        os.chmod(os.path.join(repo, "run.sh"), 0o644)
        index_bits = gate._git_index_exec_bits(repo)
        self.assertIs(index_bits["run.sh"], True)
        violations = gate.mode_violations(
            index_bits, gate._exec_bits_snapshot(repo))
        self.assertIn("run.sh", [c["path"] for c in violations])

    def test_non_git_dir_has_no_index_bits(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(gate._git_index_exec_bits(tmp), {})


class WriteSetInferenceTests(unittest.TestCase):
    def test_prose_slash_tokens_are_not_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = writesets.infer_write_set(
                "fix session/JWT and EN/FR invalid/expired token handling",
                tmp)
            junk = {"session/JWT", "session", "JWT", "EN/FR", "EN", "FR",
                    "invalid/expired", "invalid", "expired"}
            self.assertEqual(result["write_set"], [])
            self.assertTrue(junk.isdisjoint(result["write_set"]))

    def test_backticked_path_is_inferred(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = writesets.infer_write_set(
                "edit `src/auth.py` and docs/ notes", tmp)
            self.assertIn("src/auth.py", result["write_set"])

    def test_labelled_prose_tokens_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = writesets.infer_write_set(
                "files: session/JWT and EN/FR\nfix the login token flow", tmp)
            self.assertNotIn("session/JWT", result["write_set"])
            self.assertNotIn("EN/FR", result["write_set"])


class ReviewerDegradeTests(unittest.TestCase):
    def test_should_degrade_table(self):
        # Degrade only when crosscheck already passed the work and review
        # was not explicitly requested; standard mode keeps pause-and-ask.
        cases = [
            (True, True, False), (True, False, False),
            (False, True, True), (False, False, False),
            (None, True, True), (None, False, False),
        ]
        for explicit, passed, expected in cases:
            with self.subTest(explicit=explicit, crosscheck_passed=passed):
                self.assertIs(
                    reviewer_vendor.should_degrade_unreviewed(
                        independent_review_explicit=explicit,
                        crosscheck_passed=passed),
                    expected)


@unittest.skipUnless(os.name != "nt", "exec bits are POSIX-only")
class PipelineModeTests(unittest.TestCase):
    def test_safe_copy_preserves_exec_bit(self):
        with tempfile.TemporaryDirectory() as src, \
                tempfile.TemporaryDirectory() as dst:
            path = os.path.join(src, "run.sh")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/sh\necho hi\n")
            os.chmod(path, 0o755)
            self.assertTrue(pipeline._safe_copy(src, dst, "run.sh"))
            mode = os.stat(os.path.join(dst, "run.sh")).st_mode
            self.assertTrue(mode & stat.S_IXUSR)


@unittest.skipIf(shutil.which("git") is None, "git not available")
class PipelineCaptureForceTests(unittest.TestCase):
    def test_force_captures_despite_disabled_pipeline(self):
        with tempfile.TemporaryDirectory() as repo, \
                tempfile.TemporaryDirectory() as state:
            _git(["init", "-q"], repo)
            _git(["config", "user.email", "t@example.com"], repo)
            _git(["config", "user.name", "T"], repo)
            path = os.path.join(repo, "f.py")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x = 1\n")
            _git(["add", "f.py"], repo)
            _git(["commit", "-q", "-m", "init"], repo)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x = 2\n")
            cfg = {"state_dir": state}
            run = {"id": "t1", "pipeline": {"enabled": False}}
            blocked = pipeline.capture_patch(run, cfg, repo)
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked.get("reason"), "pipeline_disabled")
            forced = pipeline.capture_patch(
                {"id": "t1", "pipeline": {"enabled": False}}, cfg, repo,
                force=True)
            self.assertTrue(forced["ok"], forced)
            self.assertTrue(os.path.isfile(forced["path"]))
            self.assertTrue(
                os.path.isfile(pipeline.patch_path(cfg, "t1")))
            self.assertIn("patches", forced["path"])


if __name__ == "__main__":
    unittest.main()
