"""Round 4a-5 slice W1-3: admission worker set + vendor quarantine (Codex R4A4).

Item (a) R4A3 R3 #5 NOT FIXED: an ordinary job whose vendor comes from
cfg.builder_provider still has no vendor slot key; on resume, configured
workers can take precedence in admission while execution uses the saved
unfinished subset. Fix: resolve the effective worker set ONCE for admission
and execution; test saturation with config-only routing and verify the binary
launched by a focused public resume.

Item (b) NEW Section P: cross-vendor quarantine during rescue and revision: a
dsh quota failure fills the shared rescue/revision bucket and blocks a later
Muse phase. Fix: key health checks and outcomes by the actual worker in every
builder phase; force a dsh quarantine, then verify the Muse phase launches.

Public-tool style: tests drive real repo code (jobs submission worker
resolution, harness resume narrowing, health board) and the real fake CLI
fixture formats under tests/fixtures. They FAIL on the pre-fix code.
"""
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from crewforeman_mcp import harness  # noqa: E402


def _read(rel):
    return (REPO / rel).read_text(encoding="utf-8")


def _mixed_saved():
    return {
        "workers": [
            {"provider": "deepseek", "vendor": "dsh", "agents": 2,
             "slices": [{"name": "a", "goal": "", "write_set": ["a"]}]},
            {"provider": "muse", "vendor": "muse", "agents": 2,
             "slices": [{"name": "b", "goal": "", "write_set": ["b"]}]},
        ],
        "unfinished_slices": ["b"],
        "planned_slices": [
            {"name": "a", "goal": "", "write_set": ["a"]},
            {"name": "b", "goal": "", "write_set": ["b"]},
        ],
    }


class ConfigOnlyRoutingTests(unittest.TestCase):
    def test_config_builder_provider_gets_vendor_slot(self):
        """A job routed only via cfg.builder_provider must hold a vendor slot.

        Old code (jobs.py ~2143) derived the single-vendor queue key only from
        call_args["builder_provider"]/["provider"], so a config-routed job
        held NO vendor slot and bypassed saturation accounting.
        """
        src = _read("crewforeman_mcp/jobs.py")
        anchor = 'queue_pipeline["vendor"] = single'
        self.assertIn(anchor, src, "queue vendor stamping block missing")
        block_start = src.rindex("single = (call_args.get", 0, src.index(anchor))
        block = src[block_start:src.index(anchor)]
        self.assertIn("builder_provider", block)
        self.assertTrue(
            "_w1_cfg_value(cfg" in block or 'cfg.get("builder_provider"' in block
            or "getattr(cfg" in block,
            "FAIL(a1): single-vendor slot ignores cfg.builder_provider; "
            "config-routed jobs hold no vendor slot (jobs.py ~2143)")

    def test_resume_saved_workers_win_over_config(self):
        """On resume, admission must use the saved run's worker set, not config.

        Old code fills workers_norm from config first, then restores the saved
        run workers only `if workers_norm is None`, so configured workers take
        precedence in admission while execution resumes the saved unfinished
        subset -> admission/execution split.
        """
        src = _read("crewforeman_mcp/jobs.py")
        self.assertIn("resume workers restore skipped", src)
        probe = "Explicit workers on the resume call win"
        self.assertIn(probe, src)
        guard = src[src.index(probe):src.index(probe) + 600]
        self.assertTrue(
            "not _explicit_workers" in guard or "_explicit_workers" in guard
            or "resume_source and" in guard,
            "FAIL(a2): resume restore still guarded by bare "
            "`if workers_norm is None` so config workers win over the saved "
            "run worker set (jobs.py ~1681)")


class FocusedResumeTests(unittest.TestCase):
    def test_execution_narrows_to_unfinished_vendor(self):
        """Execution helper narrows a mixed resume to the unfinished vendor."""
        out = harness._mixed_resume_args(_mixed_saved())
        providers = [str(w.get("provider") or "") for w in out.get("workers", [])]
        self.assertEqual(len(providers), 1,
                         "resume must narrow to the one unfinished worker")
        self.assertIn("muse", providers[0],
                      "unfinished slice belongs to muse; got %r" % providers)

    def test_admission_matches_execution_narrowed_set(self):
        """Admission on resume must resolve the SAME narrowed set as execution.

        jobs.py must narrow via the same unfinished-slice logic the executor
        uses (harness._mixed_resume_args), not the full saved/configured list.
        """
        src = _read("crewforeman_mcp/jobs.py")
        self.assertTrue(
            "_mixed_resume_args" in src,
            "FAIL(a3): admission never narrows to the unfinished subset; "
            "it cannot match execution's worker set (jobs.py ~1681, "
            "harness.py ~15543)")

    def test_focused_resume_selects_muse_binary(self):
        """A resume narrowed to muse must launch the muse worker binary."""
        out = harness._mixed_resume_args(_mixed_saved())
        narrowed = out.get("workers", [])
        self.assertEqual(len(narrowed), 1)
        parsed = harness.parse_workers({"workers": narrowed})
        self.assertEqual([w["vendor"] for w in parsed], ["muse"])
        # Admission must resolve that same narrowed set, else the admitted
        # vendor slot and the launched binary disagree (fails pre-patch).
        src = _read("crewforeman_mcp/jobs.py")
        self.assertIn(
            "_mixed_resume_args", src,
            "FAIL(a4): admission does not narrow to the unfinished subset, "
            "so a focused public resume launches a different vendor's "
            "binary than admission accounted for")
        class _Cfg:
            def get(self, name, default=None):
                return default

        cfg = _Cfg()
        try:
            routes_muse = harness._is_muse_execution(
                cfg, target={"provider": "muse", "vendor": "muse"})
            routes_dsh = harness._is_muse_execution(
                cfg, target={"provider": "deepseek", "vendor": "dsh"})
        except Exception as exc:
            self.fail("muse routing predicates unusable: %s" % exc)
        self.assertTrue(routes_muse,
                        "narrowed muse worker must route to the muse adapter")
        self.assertFalse(routes_dsh,
                         "dsh worker must not route to the muse adapter")


class VendorQuarantineTests(unittest.TestCase):
    def test_phase_component_helper_exists(self):
        """Every builder phase (incl. rescue/revision) keys health by worker."""
        self.assertTrue(
            callable(getattr(harness, "_phase_component", None)),
            "FAIL(b1): harness._phase_component missing; rescue/revision "
            "still share one cross-vendor bucket (harness.py ~6246,6447)")

    def test_rescue_revision_quarantine_is_vendor_keyed(self):
        """No unkeyed rescue/revision health bucket may remain."""
        src = _read("crewforeman_mcp/harness.py")
        for lit in ('quarantine_block("rescue")', 'quarantine_block("revision")',
                    '_health_record(\n                health_board, "rescue"',
                    "'rescue', finisher_health", "'revision', revision_health",
                    'health_board, "rescue",', 'health_board, "revision",'):
            self.assertNotIn(
                lit, src,
                "FAIL(b2): shared %r bucket still present; a dsh quota "
                "failure would block a later Muse phase" % lit)

    def test_dsh_quarantine_does_not_block_muse_phase(self):
        """Force a dsh rescue quarantine; the muse rescue phase must launch."""
        import tempfile

        from crewforeman_mcp import health as health_mod

        board_cls = getattr(health_mod, "HealthBoard", None)
        if board_cls is None:
            for name in dir(health_mod):
                obj = getattr(health_mod, name)
                if isinstance(obj, type) and hasattr(obj, "record_failure"):
                    board_cls = obj
                    break
        self.assertIsNotNone(board_cls, "no health board class found")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        try:
            board = board_cls(tmp.name, threshold=2)
        except TypeError:
            board = board_cls(tmp.name)
        dsh_exec = {"status": "error",
                    "error": "dsh quota exceeded: no_balance"}
        try:
            fail_kind = health_mod.classify_execution(dsh_exec)
        except Exception:
            fail_kind = "no_balance"
        dsh_comp = harness._phase_component("rescue", "deepseek")
        muse_comp = harness._phase_component("rescue", "muse")
        self.assertNotEqual(dsh_comp, muse_comp,
                            "rescue components must differ per vendor")
        quarantined = False
        for _ in range(10):
            try:
                entry = board.record_failure(
                    dsh_comp, fail_kind,
                    error="dsh quota exceeded: no_balance")
            except TypeError:
                entry = board.record_failure(dsh_comp, fail_kind)
            if isinstance(entry, dict) and entry.get("quarantined"):
                quarantined = True
                break
            if board.quarantine_block(dsh_comp):
                quarantined = True
                break
        self.assertTrue(quarantined, "could not force a dsh quarantine")
        self.assertTrue(board.quarantine_block(dsh_comp),
                        "dsh rescue should now be blocked")
        self.assertFalse(
            board.quarantine_block(muse_comp),
            "FAIL(b3): dsh rescue quarantine blocks the muse rescue phase")


class FixtureFormatTests(unittest.TestCase):
    def test_fake_cli_fixtures_present(self):
        """Pin the real fake CLI fixture formats these regressions target."""
        fix = REPO / "tests" / "fixtures"
        self.assertTrue(fix.is_dir(), "tests/fixtures missing")
        names = {p.name for p in fix.iterdir()}
        for vendor in ("muse", "mimo", "codex"):
            self.assertIn(vendor, names,
                          "fixture dir for %s missing" % vendor)


class VendorNormalizationBreakerTests(unittest.TestCase):
    """Breaker: meta/muse/codex/dsh aliases share one bucket per vendor."""

    def test_meta_aliases_unify_to_muse(self):
        from crewforeman_mcp.concurrency import normalise_vendor as n
        for raw in ("Meta", "META", "meta", "meta-muse", "meta_muse",
                    "muse"):
            self.assertEqual(
                n(raw), "muse",
                "FAIL(w2-b1): alias %r splits the Muse slot bucket" % raw)
        # "muse" is a DIFFERENT worker family (own binary/quota), so it
        # keeps its own bucket and must never merge into "muse".
        self.assertEqual(n("Claude"), "Claude".lower())
        self.assertNotEqual(n("Claude"), n("muse"))

    def test_dsh_codex_unknown_buckets(self):
        from crewforeman_mcp.concurrency import normalise_vendor as n
        self.assertEqual(n("deepseek"), "dsh")
        self.assertEqual(n("DSH"), "dsh")
        self.assertEqual(n("codex"), "codex")
        self.assertEqual(n("  Codex "), "codex")
        # Unknown vendors keep their own (lowercased) bucket, never None.
        self.assertEqual(n("acme-9"), "acme-9")

    def test_empty_vendor_is_none(self):
        from crewforeman_mcp.concurrency import normalise_vendor as n
        self.assertIsNone(n(""))
        self.assertIsNone(n(None))
        self.assertIsNone(n("   "))

    def test_single_vendor_slot_block_normalizes(self):
        """The J4 slot block must normalize the stamped key (strengthened a1).

        Without normalisation, call_args spellings ("Meta" vs "muse")
        stamp different queue keys and saturation accounting splits.
        """
        src = _read("crewforeman_mcp/jobs.py")
        anchor = 'queue_pipeline["vendor"] = single'
        self.assertIn(anchor, src)
        block_start = src.rindex("single = (call_args.get", 0,
                                 src.index(anchor))
        block = src[block_start:src.index(anchor)]
        self.assertIn(
            "normalise_vendor", block,
            "FAIL(w2-b1): single-vendor slot key is not normalized; "
            "alias spellings split the saturation bucket")


class PhaseComponentBreakerTests(unittest.TestCase):
    """Breaker: exact vendor keying, no substring sniffing, no fail-open."""

    def test_meta_and_muse_unify_per_phase(self):
        pc = harness._phase_component
        for phase in ("rescue", "revision"):
            self.assertEqual(pc(phase, "Meta"), pc(phase, "muse"))
            self.assertEqual(pc(phase, "muse"), "%s:muse" % phase)

    def test_substring_lookalike_is_not_muse(self):
        pc = harness._phase_component
        got = pc("rescue", "metaphor")
        self.assertNotEqual(
            got, "rescue:muse",
            "FAIL(w2-b2): substring sniff routes 'metaphor' to muse")
        self.assertEqual(got, "rescue:metaphor")

    def test_unknown_vendor_gets_own_bucket(self):
        pc = harness._phase_component
        dsh_comp = pc("rescue", "deepseek")
        acme_comp = pc("rescue", "acme-9")
        self.assertEqual(dsh_comp, "rescue")
        self.assertNotEqual(
            acme_comp, dsh_comp,
            "FAIL(w2-b3): unknown vendor collapses into the shared dsh "
            "bucket (fail-open cross-vendor block)")
        self.assertEqual(acme_comp, "rescue:acme-9")
        self.assertEqual(pc("revision", "acme-9"), "revision:acme-9")

    def test_empty_target_keeps_bare_phase(self):
        pc = harness._phase_component
        self.assertEqual(pc("rescue", ""), "rescue")
        self.assertEqual(pc("rescue", None), "rescue")
        self.assertEqual(pc("revision", None), "revision")


class RevisionQuarantineBreakerTests(unittest.TestCase):
    """Breaker: force a dsh REVISION quarantine; muse revision must launch."""

    def test_dsh_revision_quarantine_does_not_block_muse(self):
        import tempfile

        from crewforeman_mcp import health as health_mod

        board_cls = getattr(health_mod, "HealthBoard", None)
        if board_cls is None:
            for name in dir(health_mod):
                obj = getattr(health_mod, name)
                if isinstance(obj, type) and hasattr(obj, "record_failure"):
                    board_cls = obj
                    break
        self.assertIsNotNone(board_cls, "no health board class found")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        try:
            board = board_cls(tmp.name, threshold=2)
        except TypeError:
            board = board_cls(tmp.name)
        dsh_exec = {"status": "error",
                    "error": "dsh quota exceeded: no_balance"}
        try:
            fail_kind = health_mod.classify_execution(dsh_exec)
        except Exception:
            fail_kind = "no_balance"
        dsh_comp = harness._phase_component("revision", "deepseek")
        muse_comp = harness._phase_component("revision", "muse")
        self.assertNotEqual(dsh_comp, muse_comp,
                            "revision components must differ per vendor")
        quarantined = False
        for _ in range(10):
            try:
                entry = board.record_failure(
                    dsh_comp, fail_kind,
                    error="dsh quota exceeded: no_balance")
            except TypeError:
                entry = board.record_failure(dsh_comp, fail_kind)
            if isinstance(entry, dict) and entry.get("quarantined"):
                quarantined = True
                break
            if board.quarantine_block(dsh_comp):
                quarantined = True
                break
        self.assertTrue(quarantined, "could not force a dsh quarantine")
        self.assertTrue(board.quarantine_block(dsh_comp),
                        "dsh revision should now be blocked")
        self.assertFalse(
            board.quarantine_block(muse_comp),
            "FAIL(w2-b4): dsh revision quarantine blocks the muse "
            "revision phase")


class ResumeNarrowingBreakerTests(unittest.TestCase):
    """Breaker: unfinished-subset narrowing pins admission/execution parity."""

    def test_unfinished_subset_spanning_vendors_keeps_both(self):
        saved = _mixed_saved()
        saved["unfinished_slices"] = ["a", "b"]
        out = harness._mixed_resume_args(saved)
        vendors = sorted(
            str(w.get("vendor") or w.get("provider") or "")
            for w in out.get("workers", []))
        self.assertEqual(vendors, ["dsh", "muse"],
                         "spanning subset must keep both owners, got %r"
                         % (vendors,))

    def test_unfinished_subset_single_vendor_narrows(self):
        saved = _mixed_saved()
        saved["unfinished_slices"] = ["a"]
        out = harness._mixed_resume_args(saved)
        narrowed = out.get("workers", [])
        self.assertEqual(len(narrowed), 1)
        vendor = str(narrowed[0].get("vendor")
                     or narrowed[0].get("provider") or "")
        self.assertEqual(vendor, "dsh",
                         "slice a belongs to dsh, got %r" % vendor)


class PublicSaturationAndResumeBinaryTests(unittest.TestCase):
    """Codex R4A4 R3#5, behavioral: config-only saturation + resume binary.

    Static source probes pin the helpers; these two tests drive the real
    paths: per-vendor saturation for jobs routed ONLY via
    cfg.builder_provider (no workers/provider keys in the call), and the
    binary actually launched by a focused public resume (narrowed to one
    vendor, asserting argv[0] per launched fake).
    """

    def test_config_only_routing_saturates_same_vendor(self):
        import json
        import os
        import tempfile
        from unittest import mock

        from crewforeman_mcp import jobs as J
        from crewforeman_mcp.config import load_config

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "ws").mkdir()
        (root / "jobs").mkdir()
        (root / "state").mkdir()
        cfg = load_config(include_file=False)
        cfg._values.update({
            "state_dir": str(root / "state"),
            "jobs_dir": str(root / "jobs"),
            "harness_workspace": str(root / "ws"),
            "max_harness_jobs": 8,
            "reserve_resume_slot": True,
            "admission_heartbeat_seconds": 30.0,
            "admission_lease_seconds": 90.0,
            "mimo_max_concurrent_agents": 1,
            # Config-only routing: no workers/provider keys below.
            "builder_provider": "mimo",
        })
        proc = mock.Mock()
        proc.pid = os.getpid()
        proc.poll.return_value = None
        popen = mock.patch.object(J.subprocess, "Popen",
                                  return_value=proc)
        self.addCleanup(popen.stop)
        popen.start()
        from crewforeman_mcp import resources as resources_mod
        ample = mock.patch.object(
            resources_mod, "detect_resources",
            return_value={"effective_cpus": 12,
                          "total_ram_bytes": 16 << 30,
                          "cpu_measured": True, "ram_measured": True})
        self.addCleanup(ample.stop)
        ample.start()

        def _submit(tag):
            run_ids = []
            text = J.start_job(
                "harness_deepseek",
                {"prompt": "Build the %s (config-routed)." % tag,
                 "workspace": str(root / "ws"),
                 "wait_seconds": 0},
                cfg=cfg, wait=0,
                on_start=lambda run_id, _s: run_ids.append(run_id))
            return text, (run_ids[0] if run_ids else None)

        def _status(run_id):
            try:
                return json.loads(
                    (root / "jobs" / (run_id + ".status.json"))
                    .read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}

        _text1, run1 = _submit("one")
        self.assertEqual(_status(run1).get("status"), "running")
        _text2, run2 = _submit("two")
        self.assertEqual(
            _status(run2).get("status"), "queued",
            "a second config-routed mimo job must wait while the mimo "
            "slot is held (old code held no vendor slot for "
            "cfg.builder_provider jobs): %r" % (_text2,))
        run_ids3 = []
        J.start_job(
            "harness_deepseek",
            {"prompt": "Build three (explicit dsh).",
             "workspace": str(root / "ws"),
             "provider": "deepseek",
             "wait_seconds": 0},
            cfg=cfg, wait=0,
            on_start=lambda run_id, _s: run_ids3.append(run_id))
        self.assertEqual(
            _status(run_ids3[0]).get("status"), "running",
            "an explicit dsh job must never wait on the held mimo slot")

    def test_focused_public_resume_launches_saved_vendor_binary(self):
        import json
        import os
        import tempfile
        from unittest import mock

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
        from crewforeman_mcp import checkpoints as cp_mod
        from crewforeman_mcp.config import load_config
        from crewforeman_mcp import server as server_mod

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        ws = root / "workspace"
        ws.mkdir()
        (ws / "seed.txt").write_text("seed\n", encoding="utf-8")
        fake_dsh = write_fake_dsh(root / "fake-dsh")
        fake_mimo = root / "fake-mimo"
        fake_mimo = write_fake_mimo(fake_mimo, mode="ok")
        env = dsh_base_env(root, fake_dsh=fake_dsh,
                           sessions=root / "sessions")
        env.update(mimo_base_env(root, fake_mimo=fake_mimo))
        env.update({
            "FAKE_DSH_ARGV": str(root / "dsh-argv.jsonl"),
            "FAKE_MIMO_ARGV": str(root / "mimo-argv.jsonl"),
            "DSH_LIVE_SCALING": "0",
            "DSH_AUTO_SKILLS": "off",
            "DSH_REVIEW_PREFLIGHT": "0",
            "DSH_RETRY_BACKOFF_BASE_SECONDS": "0",
            "DSH_RETRY_BACKOFF_CAP_SECONDS": "0",
        })
        cfg = load_config(config_path=root / "config.json", env=env)
        # Configured default team disagrees with the saved run: admission
        # and execution must both follow the saved unfinished subset
        # (mimo), never the config team (dsh). Old code let configured
        # workers take precedence in admission while execution used the
        # saved subset (R3#5 split).
        cfg._values["workers"] = [{"provider": "deepseek", "agents": 1}]
        run_id = "r4a5-admit-resume-bin"
        record = {
            "id": run_id, "kind": "harness",
            "created": "2026-11-21T00:00:00+00:00",
            "title": "admit resume binary", "status": "interrupted",
            "prompt": "Build it.", "workspace": str(ws), "files": [],
            "subagents": 0, "quality_used": False,
            "independent_review": False, "transport": "headless",
            "workers": [
                {"provider": "deepseek", "vendor": "dsh", "agents": 1,
                 "slices": [{"name": "sa", "goal": "ga",
                             "write_set": ["a.md"]}]},
                {"provider": "mimo", "vendor": "mimo", "agents": 1,
                 "slices": [{"name": "sb", "goal": "gb",
                             "write_set": ["b.md"]}]},
            ],
            "unfinished_slices": ["sb"],
            "planned_slices": [
                {"name": "sa", "goal": "ga", "write_set": ["a.md"]},
                {"name": "sb", "goal": "gb", "write_set": ["b.md"]},
            ],
        }
        harness.save_run(record, cfg, ledger=False)
        spec = {"prompt": "Build it.", "workspace": str(ws),
                "subagents": 0, "quality": False,
                "independent_review": False, "quality_rounds": 0,
                "transport": "headless", "add_dirs": []}
        cp = cp_mod.Checkpoint(Path(cfg.state_dir) / "checkpoints",
                               run_id)
        cp.create(["builder"],
                  metadata={"spec": spec, "task_type": "code",
                            "subagents": 0, "workspace": str(ws)})
        cp.begin("builder")
        with mock.patch.dict(os.environ, env, clear=False):
            server_mod.tool_resume({"run_id": run_id}, cfg)

        def _worker_argvs(path):
            try:
                lines = Path(path).read_text(
                    encoding="utf-8").splitlines()
            except OSError:
                return []
            out = []
            for line in lines:
                try:
                    argv = json.loads(line)
                except ValueError:
                    continue
                if any("READY" in str(a) for a in argv):
                    continue  # quota/health probe, not a worker launch
                out.append(argv)
            return out

        mimo_runs = _worker_argvs(root / "mimo-argv.jsonl")
        dsh_runs = _worker_argvs(root / "dsh-argv.jsonl")
        self.assertTrue(
            mimo_runs,
            "the focused resume (unfinished: mimo slice sb) must "
            "launch the mimo worker binary")
        for argv in mimo_runs:
            self.assertEqual(
                os.path.realpath(str(argv[0])),
                os.path.realpath(str(fake_mimo)),
                "mimo worker must launch the mimo binary, got %r"
                % (argv,))
        self.assertEqual(
            dsh_runs, [],
            "the focused resume must not launch the finished dsh "
            "worker at all: %r" % (dsh_runs,))

    def test_retry_settle_failure_warns_on_stderr(self):
        # Wave-2 F9 (R5): a store failure inside settle-or-release
        # must warn on stderr instead of vanishing.  Pre-fix the
        # except path returns None silently (no warning).
        import contextlib
        import io
        from unittest import mock
        buf = io.StringIO()
        with mock.patch.object(
                harness, "_cost_release",
                side_effect=RuntimeError("store-down")):
            with contextlib.redirect_stderr(buf):
                out = harness._settle_or_release_retry(
                    {}, object(), "builder-retry", {"error": "x"},
                    {}, object(), operation_id="fixture-reservation")
        self.assertIsNone(out)
        self.assertIn("settle-or-release failed", buf.getvalue())


class UnknownDictTargetBucketTests(unittest.TestCase):
    """Wave-2 BLOCKING: dict/object targets naming an unknown provider
    must keep their OWN rescue/revision bucket, never the bare dsh one
    (same defect class as the P quarantine fix).  Pre-fix the dict arm
    only knew muse/mimo/codex, so {'provider': 'acme'} collapsed to
    bare 'rescue' even with cfg present."""

    def test_unknown_dict_target_gets_own_bucket_with_cfg(self):
        cfg = type("C", (), {})()
        self.assertEqual(
            harness._phase_component(
                "rescue", {"provider": "acme"}, cfg),
            "rescue:acme")

    def test_unknown_dict_target_gets_own_bucket_without_cfg(self):
        self.assertEqual(
            harness._phase_component(
                "revision", {"provider": "acme"}, None),
            "revision:acme")

    def test_unknown_object_target_gets_own_bucket(self):
        import types
        target = types.SimpleNamespace(
            provider="acme", model="", vendor="")
        self.assertEqual(
            harness._phase_component("rescue", target, None),
            "rescue:acme")

    def test_vendor_key_is_used_when_provider_missing(self):
        self.assertEqual(
            harness._phase_component(
                "rescue", {"vendor": "acme"}, None),
            "rescue:acme")

    def test_dsh_dict_target_keeps_bare_bucket(self):
        cfg = type("C", (), {})()
        for spec in ({"provider": "deepseek"}, {"provider": "dsh"},
                     {"vendor": "harness"}, {}, {"provider": ""}):
            self.assertEqual(
                harness._phase_component("rescue", spec, cfg),
                "rescue", "spec %r must keep the historical bare name"
                % (spec,))

    def test_meta_dict_target_unifies_with_muse(self):
        cfg = type("C", (), {})()
        self.assertEqual(
            harness._phase_component(
                "rescue", {"provider": "meta"}, cfg),
            "rescue:muse")

    def test_default_dsh_provider_keeps_bare_bucket(self):
        # model_policy.DEFAULT_PROVIDER ("deepseek-official") IS dsh:
        # dict, object and string spellings all keep the historical
        # bare bucket (the unknown-vendor arm must not claim it).
        import types
        cfg = type("C", (), {})()
        obj = types.SimpleNamespace(
            provider="deepseek-official", model="deepseek-flash",
            vendor="DeepSeek")
        cases = ({"provider": "deepseek-official"}, obj,
                 "deepseek-official", "DeepSeek-Official")
        for target in cases:
            self.assertEqual(
                harness._phase_component("rescue", target, cfg),
                "rescue", "target %r must keep the bare dsh bucket"
                % (target,))
            self.assertEqual(
                harness._phase_component("revision", target, None),
                "revision", "target %r must keep the bare dsh bucket"
                % (target,))


if __name__ == "__main__":
    unittest.main()
