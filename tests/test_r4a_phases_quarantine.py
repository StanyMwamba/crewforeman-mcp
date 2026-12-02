"""Round 4a section P core: selected worker everywhere, quarantine, meta.

Covers (BRIEF_3.15.1 section P, harness/config/server side):

- ``"meta"`` is an alias of the Muse provider: ``builder_provider "meta"``
  with a Muse model resolves exactly like ``"muse"`` instead of failing
  ``builder_model_provider_unknown``.
- EVERY phase runs the selected worker: the crosscheck crew defaults to
  the BUILDER's own target (same-vendor crosscheck inside one
  environment), so planner/builder/crews/finisher/rescue/revision and
  crosscheck never silently fall back to dsh.  A real ``run_harness``
  with ``builder_provider=muse`` launches the muse binary and never dsh.
- Builder quarantine is PER VENDOR/worker: a DeepSeek ``no_balance``
  quarantine never blocks Muse jobs (and vice versa).
- ``muse_contributor_ok`` defaults false and refuses ``-contributor``
  models without explicit opt-in, with a clear message.

Every test fails on the pre-R4a code (unknown-provider refusal,
cross-vendor crew default, shared ``builder`` quarantine component, no
contributor gate).
"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crewforeman_mcp import config as C
from crewforeman_mcp import harness as H
from crewforeman_mcp import health as health_mod
from crewforeman_mcp.config import load_config

try:  # package import under ``python -m unittest tests....``
    from tests.fakes import base_env as dsh_base_env
    from tests.fakes import write_fake_dsh
    from tests.muse_fakes import write_fake_muse
except ImportError:  # top-level discovery
    from fakes import base_env as dsh_base_env
    from fakes import write_fake_dsh
    from muse_fakes import write_fake_muse


class _Cfg(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


def _muse_target(cfg, model="muse-spark-1.3"):
    from crewforeman_mcp.model_policy import ModelTarget
    return ModelTarget(provider="muse", model=model,
                       vendor="Meta (Muse Code)", base_url="",
                       api="openai-chat", api_key_env="",
                       source="muse-worker")


def _mimo_target(cfg):
    from crewforeman_mcp import model_policy
    base = dict(cfg)
    base.setdefault("mimo_default_model", "xiaomi/mimo-v2.6-pro")
    return model_policy.build_mimo_target(_Cfg(base))


class TestMetaAlias(unittest.TestCase):
    """builder_provider 'meta' == 'muse' (muse_worker.MUSE_PROVIDER_ID)."""

    def test_canonical_provider_maps_meta(self):
        self.assertEqual(C.canonical_provider("meta"), "muse")
        self.assertEqual(C.canonical_provider(" Meta "), "muse")
        # Unknown providers pass through untouched.
        self.assertEqual(C.canonical_provider("deepseek"), "deepseek")
        self.assertEqual(C.canonical_provider(""), "")

    def test_resolve_target_accepts_meta(self):
        cfg = _Cfg({"muse_default_model": "muse-spark-1.3"})
        target = H._resolve_target(cfg, "meta", "muse-ember-1.0",
                                   source="job")
        get = (lambda n: target.get(n) if isinstance(target, dict)
               else getattr(target, n, ""))
        self.assertEqual(get("provider"), "muse")
        self.assertEqual(get("model"), "muse-ember-1.0")

    def test_resolve_target_accepts_muse(self):
        cfg = _Cfg({"muse_default_model": "muse-spark-1.3"})
        target = H._resolve_target(cfg, "muse", "muse-ember-1.0",
                                   source="job")
        get = (lambda n: target.get(n) if isinstance(target, dict)
               else getattr(target, n, ""))
        self.assertEqual(get("provider"), "muse")


class TestContributorGate(unittest.TestCase):
    """-contributor models need explicit opt-in (default false)."""

    def _target(self, model):
        return _muse_target({}, model=model)

    def test_default_is_refusal(self):
        cfg = _Cfg({"muse_contributor_ok": False})
        with self.assertRaises(Exception) as caught:
            H._refuse_contributor_without_optin(
                cfg, {}, self._target("muse-spark-1.3-contributor"))
        message = str(caught.exception)
        self.assertIn("muse-spark-1.3-contributor", message)
        self.assertIn("muse_contributor_ok", message)
        self.assertIn("Meta", message)

    def test_job_opt_in_allows(self):
        cfg = _Cfg({"muse_contributor_ok": False})
        H._refuse_contributor_without_optin(
            cfg, {"muse_contributor_ok": True},
            self._target("muse-spark-1.3-contributor"))

    def test_config_opt_in_allows(self):
        cfg = _Cfg({"muse_contributor_ok": True})
        H._refuse_contributor_without_optin(
            cfg, {}, self._target("muse-spark-1.2-contributor"))

    def test_non_contributor_passes_without_optin(self):
        cfg = _Cfg({})
        H._refuse_contributor_without_optin(
            cfg, {}, self._target("muse-ember-1.0"))
        self.assertFalse(H._contributor_ok(cfg, {}))
        self.assertTrue(H._contributor_ok(cfg, {"muse_contributor_ok": 1}))


class TestBuilderComponent(unittest.TestCase):
    """Quarantine component follows the selected worker."""

    def test_dsh_default_stays_builder(self):
        cfg = _Cfg({"dsh_provider": "x", "dsh_model": "y"})
        self.assertEqual(H._builder_component(cfg, None), "builder")

    def test_worker_components_namespaced(self):
        cfg = _Cfg({})
        self.assertEqual(
            H._builder_component(cfg, _muse_target(cfg)), "builder:muse")
        self.assertEqual(
            H._builder_component(cfg, _mimo_target(cfg)), "builder:mimo")


class TestPerVendorQuarantine(unittest.TestCase):
    """A no_balance quarantine blocks only its own vendor."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.board = health_mod.HealthBoard(self.tmp.name)

    def _quarantine(self, component):
        for _ in range(3):
            self.board.record_failure(component, "no_balance",
                                      error="Insufficient Balance")

    def test_muse_quarantine_leaves_dsh_alone(self):
        self._quarantine("builder:muse")
        self.assertTrue(self.board.quarantine_block("builder:muse"),
                        "muse builder must be quarantined after no_balance")
        self.assertFalse(
            self.board.quarantine_block("builder"),
            "a Muse no_balance must not block DeepSeek jobs (old code "
            "shared one builder component)")

    def test_dsh_quarantine_leaves_muse_alone(self):
        self._quarantine("builder")
        self.assertTrue(self.board.quarantine_block("builder"))
        self.assertFalse(
            self.board.quarantine_block("builder:muse"),
            "a DeepSeek no_balance must not block Muse jobs")
        self.assertFalse(self.board.quarantine_block("builder:mimo"))


class TestCrosscheckDefaultsSameVendor(unittest.TestCase):
    """Crosscheck crews default to the builder's own worker (A.17)."""

    def test_default_is_builder_target(self):
        cfg = _Cfg({})
        target = _muse_target(cfg)
        run = {}
        crew = H._select_crosscheck_crew(run, cfg, {}, target)
        self.assertIs(crew, target,
                      "without an explicit crew the checker must run on "
                      "the builder target (old code auto-selected dsh)")
        record = run.get("crosscheck_crew") or {}
        self.assertFalse(record.get("different_vendor"))
        self.assertEqual(record.get("provider"), "muse")

    def test_explicit_crew_still_selects(self):
        cfg = _Cfg({"crosscheck_crew_provider": "",
                    "crosscheck_crew_model": ""})
        target = _muse_target(cfg)
        run = {}
        crew = H._select_crosscheck_crew(
            run, cfg,
            {"crosscheck_crew_provider": "deepseek",
             "crosscheck_crew_model": "deepseek-flash"},
            target)
        if isinstance(crew, dict):
            provider = crew.get("provider")
        else:
            provider = getattr(crew, "provider", "")
        self.assertEqual(provider, "deepseek")


class TestRunHarnessMuseBuilder(unittest.TestCase):
    """End to end: builder_provider=muse runs muse, never dsh."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.fake_dsh = write_fake_dsh(self.root / "fake-dsh")
        self.fake_muse = write_fake_muse(self.root / "fake-muse",
                                          mode="success")
        self.env = dsh_base_env(self.root, fake_dsh=self.fake_dsh,
                                sessions=self.root / "sessions")
        self.env.update({
            "MUSE_BIN": str(self.fake_muse),
            "FAKE_MUSE_ARGV": str(self.root / "muse-argv.jsonl"),
            "FAKE_MUSE_SESSIONS": str(self.root / "muse-sessions"),
            "FAKE_DSH_ARGV": str(self.root / "dsh-argv.jsonl"),
            "DSH_LIVE_SCALING": "0",
            "DSH_AUTO_SKILLS": "off",
            "DSH_RETRY_BACKOFF_BASE_SECONDS": "0",
            "DSH_RETRY_BACKOFF_CAP_SECONDS": "0",
        })
        for key in ("jobs", "state", "logs", "runs"):
            (self.root / key).mkdir(parents=True, exist_ok=True)

    def _cfg(self, **extra):
        env = dict(self.env)
        env.update(extra)
        with mock.patch.dict(os.environ, env, clear=False):
            return load_config(config_path=self.root / "config.json",
                               env=env)

    def _launches(self, name):
        path = self.root / ("%s-argv.jsonl" % name)
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            argv = rec if isinstance(rec, list) else rec.get("argv") or []
            argv = [str(a) for a in argv]
            if len(argv) > 1 and argv[1] in ("debug", "session",
                                             "sessions", "--version"):
                continue
            if "Reply with exactly READY" in " ".join(argv):
                continue
            if "--list-models" in argv:
                continue
            out.append(argv)
        return out

    def test_muse_builder_runs_muse_never_dsh(self):
        cfg = self._cfg(DSH_BUILDER_PROVIDER="muse",
                        DSH_BUILDER_MODEL="muse-ember-1.0")
        args = {"prompt": "Write hello.txt with hello.",
                "workspace": str(self.workspace),
                "subagents": 0,
                "quality": False,
                "independent_review": False,
                "builder_provider": "muse",
                "builder_model": "muse-ember-1.0"}
        with mock.patch.dict(os.environ, self.env, clear=False):
            _text, run, _path = H.run_harness(dict(args), cfg)
        muse_runs = self._launches("muse")
        dsh_runs = self._launches("dsh")
        self.assertTrue(muse_runs,
                        "the muse builder must launch the muse binary")
        self.assertEqual(dsh_runs, [],
                         "no phase may silently fall back to dsh (old code "
                         "ran DeepSeek and failed with Insufficient "
                         "Balance): %r" % (dsh_runs,))
        builder_model = run.get("builder_model") or {}
        self.assertEqual(builder_model.get("provider"), "muse")
        self.assertEqual(run.get("builder_component"), "builder:muse")

    def test_meta_alias_runs_muse_never_dsh(self):
        cfg = self._cfg(DSH_BUILDER_PROVIDER="meta",
                        DSH_BUILDER_MODEL="muse-ember-1.0")
        args = {"prompt": "Write hello.txt with hello.",
                "workspace": str(self.workspace),
                "subagents": 0,
                "quality": False,
                "independent_review": False,
                "builder_provider": "meta",
                "builder_model": "muse-ember-1.0"}
        with mock.patch.dict(os.environ, self.env, clear=False):
            _text, run, _path = H.run_harness(dict(args), cfg)
        self.assertTrue(self._launches("muse"))
        self.assertEqual(self._launches("dsh"), [])
        builder_model = run.get("builder_model") or {}
        self.assertEqual(builder_model.get("provider"), "muse")

    def test_contributor_refused_without_optin(self):
        cfg = self._cfg()
        args = {"prompt": "Write hello.txt with hello.",
                "workspace": str(self.workspace),
                "subagents": 0,
                "quality": False,
                "independent_review": False,
                "builder_provider": "muse",
                "builder_model": "muse-spark-1.3-contributor"}
        with mock.patch.dict(os.environ, self.env, clear=False):
            with self.assertRaises(RuntimeError) as caught:
                H.run_harness(dict(args), cfg)
        self.assertIn("muse_contributor_ok", str(caught.exception))
        self.assertEqual(self._launches("muse"), [],
                         "a refused contributor model must start no "
                         "process")


if __name__ == "__main__":
    unittest.main()
