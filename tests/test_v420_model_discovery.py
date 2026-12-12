"""Offline v4.2.0 model discovery tests (supported behavior only, no network)."""
import json
import os
import tempfile
import unittest
from unittest import mock

from crewforeman_mcp import codex_worker, mimo_worker, muse_worker, model_policy, model_overlay
from crewforeman_mcp.config import Config

def _clear_caches():
    muse_worker._MODEL_LIST_CACHE.clear()
    mimo_worker._MODEL_LIST_CACHE.clear()
    codex_worker._MODEL_LIST_CACHE.clear()
    getattr(model_policy, "_DSH_MODEL_LIST_CACHE", {}).clear()

def _block_deepseek_probe(test):
    # Belt and braces alongside the temp state_dir /
    # deepseek_models_enabled=False defaults in _cfg: the probe gates on
    # these env vars before resolving any key or touching its cache file,
    # so the deepseek/dsh discovery tests stay hermetic (no network, no
    # cache write) even when a runner bypasses tests.isolation.
    patch = mock.patch.dict(os.environ, {
        "CREWFOREMAN_OFFLINE": "1",
        "CREWFOREMAN_DEEPSEEK_MODELS_REFRESH": "0",
    })
    patch.start()
    test.addCleanup(patch.stop)

def _fake_proc(stdout="", returncode=0):
    m = mock.MagicMock()
    m.stdout = stdout
    m.stderr = ""
    m.returncode = returncode
    return m

_TEST_STATE_DIR = None

def _test_state_dir():
    # Hermetic state root for every Config built here. The Config default
    # state_dir is the literal "~/DeepSeek-MCP/state"; the gated DeepSeek
    # probe (reached via visible_catalog/_dsh_discovered for deepseek/dsh
    # names) writes <state_dir>/deepseek-models/models.json, which under the
    # literal-tilde default lands in ./~/DeepSeek-MCP/... inside the
    # workspace tree and mutates it during the suite. Pointing state_dir at
    # a temp dir (and disabling the probe below) keeps any such write in
    # ignored temp space regardless of runner/isolation-hook coverage.
    global _TEST_STATE_DIR
    if _TEST_STATE_DIR is None:
        try:
            _TEST_STATE_DIR = tempfile.mkdtemp(prefix="crewforeman-v420-state-")
        except Exception:
            _TEST_STATE_DIR = os.path.join(
                tempfile.gettempdir(), "crewforeman-v420-state")
    return _TEST_STATE_DIR

def _cfg(**kw):
    base = {"dsh_provider": "deepseek-official", "dsh_model": "deepseek-flash",
            "state_dir": _test_state_dir(), "deepseek_models_enabled": False}
    base.update(kw)
    return Config(base)

def _dsh_cfg():
    return _cfg(providers=[{"name": "deepseek-official",
                            "base_url": "https://api.deepseek.com",
                            "api_key_env": "DEEPSEEK_API_KEY",
                            "models": ["deepseek-extra-1"]}])

class MimoListTests(unittest.TestCase):
    def setUp(self):
        _clear_caches()
    def tearDown(self):
        _clear_caches()
    def test_line_parsing_and_dedupe(self):
        out = "xiaomi/mimo-v2.7-pro\nxiaomi/mimo-v2.7-pro\nbad id! \nmimo-v2.6-flash\n\n"
        with mock.patch("crewforeman_mcp.mimo_worker.subprocess.run",
                        return_value=_fake_proc(out)):
            mods = mimo_worker.list_models({}, mimo_bin="mimo-test")
            self.assertEqual(mods, ["xiaomi/mimo-v2.7-pro", "mimo-v2.6-flash"])
    def test_argv_exactly_models_pure(self):
        with mock.patch("crewforeman_mcp.mimo_worker.subprocess.run",
                        return_value=_fake_proc("mimo-v2.6-flash\n")) as run:
            mimo_worker.list_models({}, mimo_bin="mimo-argv")
            args, kwargs = run.call_args
            self.assertEqual(args[0], ["mimo-argv", "models", "--pure"])
            self.assertNotIn("DEEPSEEK_API_KEY", kwargs.get("env") or {})
            self.assertEqual(kwargs.get("timeout"), 10.0)
    def test_failure_returns_empty(self):
        with mock.patch("crewforeman_mcp.mimo_worker.subprocess.run",
                        side_effect=RuntimeError("boom")):
            self.assertEqual(mimo_worker.list_models({}, mimo_bin="mimo-fail"), [])
        with mock.patch("crewforeman_mcp.mimo_worker.subprocess.run",
                        return_value=_fake_proc("mimo-v9\n", returncode=2)):
            self.assertEqual(mimo_worker.list_models({}, mimo_bin="mimo-fail2"), [])
    def test_failure_is_cached(self):
        with mock.patch("crewforeman_mcp.mimo_worker.subprocess.run",
                        side_effect=RuntimeError("boom")) as run:
            self.assertEqual(mimo_worker.list_models({}, mimo_bin="mimo-fcache"), [])
            self.assertEqual(mimo_worker.list_models({}, mimo_bin="mimo-fcache"), [])
            self.assertEqual(run.call_count, 1)
    def test_caching_success(self):
        with mock.patch("crewforeman_mcp.mimo_worker.subprocess.run",
                        return_value=_fake_proc("a/b\n")) as run:
            first = mimo_worker.list_models({}, mimo_bin="mimo-cache")
            second = mimo_worker.list_models({}, mimo_bin="mimo-cache")
            self.assertEqual(first, second)
            self.assertEqual(run.call_count, 1)
    def test_is_discovered(self):
        with mock.patch("crewforeman_mcp.mimo_worker.subprocess.run",
                        return_value=_fake_proc("mimo-v9\n")):
            self.assertTrue(mimo_worker.is_discovered_model({}, "mimo-v9", mimo_bin="mimo-disc"))
            self.assertFalse(mimo_worker.is_discovered_model({}, "mimo-other", mimo_bin="mimo-disc"))

class CodexListTests(unittest.TestCase):
    def setUp(self):
        _clear_caches()
    def tearDown(self):
        _clear_caches()
    def _no_subprocess(self):
        return mock.patch("crewforeman_mcp.codex_worker.subprocess.run",
                          side_effect=AssertionError("codex discovery must not spawn a subprocess"))
    def _write_cache(self, home, entries):
        path = os.path.join(home, "models_cache.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"models": entries}, fh)
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1000000))
        return path
    def test_slug_parsing_skips_hidden_and_unsupported(self):
        with tempfile.TemporaryDirectory() as home:
            self._write_cache(home, [
                {"slug": "gpt-5.2-codex", "supported": True, "visibility": "list"},
                {"slug": "gpt-hidden-1", "supported": True, "visibility": "hidden"},
                {"slug": "gpt-unsupported-1", "supported": False, "visibility": "list"},
                {"slug": "gpt-visible-1", "supported": True, "visibility": "visible"},
                {"slug": "gpt-no-vis-1"},
                {"slug": "gpt-5.2-codex", "supported": True, "visibility": "list"},
                {"supported": True, "visibility": "list"},
                {"slug": "bad id!", "supported": True, "visibility": "list"},
                "not-a-dict",
            ])
            with self._no_subprocess():
                mods = codex_worker.list_models({"codex_home": home})
                self.assertTrue(codex_worker.is_discovered_model({"codex_home": home}, "gpt-5.2-codex"))
                self.assertFalse(codex_worker.is_discovered_model({"codex_home": home}, "gpt-hidden-1"))
            self.assertEqual(mods, ["gpt-5.2-codex", "gpt-visible-1", "gpt-no-vis-1"])
    def test_env_codex_home_and_cfg_precedence(self):
        with tempfile.TemporaryDirectory() as home_a, tempfile.TemporaryDirectory() as home_b:
            self._write_cache(home_a, [{"slug": "gpt-a-1", "supported": True, "visibility": "list"}])
            self._write_cache(home_b, [{"slug": "gpt-b-1", "supported": True, "visibility": "list"}])
            with mock.patch.dict(os.environ, {"CODEX_HOME": home_b}):
                with self._no_subprocess():
                    self.assertEqual(codex_worker.list_models({"codex_home": home_a}), ["gpt-a-1"])
                    self.assertEqual(codex_worker.list_models({}), ["gpt-b-1"])
    def test_missing_then_reread_on_change_and_delete(self):
        # Reread-on-change contract: a changed cache file is served
        # immediately (no TTL wait); a deleted file yields [] at once.
        with tempfile.TemporaryDirectory() as home:
            with self._no_subprocess():
                self.assertEqual(codex_worker.list_models({"codex_home": home}), [])
                path = self._write_cache(home, [{"slug": "gpt-5.2-codex", "visibility": "list"}])
                self.assertEqual(codex_worker.list_models({"codex_home": home}), ["gpt-5.2-codex"])
                os.remove(path)
                self.assertEqual(codex_worker.list_models({"codex_home": home}), [])
        with tempfile.TemporaryDirectory() as home2:
            path = os.path.join(home2, "models_cache.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            with self._no_subprocess():
                self.assertEqual(codex_worker.list_models({"codex_home": home2}), [])
    def test_caching_per_path(self):
        with tempfile.TemporaryDirectory() as home_a, tempfile.TemporaryDirectory() as home_b:
            self._write_cache(home_a, [{"slug": "gpt-a-1", "visibility": "list"}])
            self._write_cache(home_b, [{"slug": "gpt-b-1", "visibility": "list"}])
            with self._no_subprocess():
                self.assertEqual(codex_worker.list_models({"codex_home": home_a}), ["gpt-a-1"])
                path_a = self._write_cache(home_a, [{"slug": "gpt-a-2", "visibility": "list"}])
                # Changed file rereads immediately; deleted file -> [].
                self.assertEqual(codex_worker.list_models({"codex_home": home_a}), ["gpt-a-2"])
                os.remove(path_a)
                self.assertEqual(codex_worker.list_models({"codex_home": home_a}), [])
                self.assertEqual(codex_worker.list_models({"codex_home": home_b}), ["gpt-b-1"])
    def test_caching_same_size_same_mtime_rereads(self):
        with tempfile.TemporaryDirectory() as home:
            with self._no_subprocess():
                path = self._write_cache(home, [{"slug": "gpt-a-1", "visibility": "list"}])
                st1 = os.stat(path)
                self.assertEqual(codex_worker.list_models({"codex_home": home}), ["gpt-a-1"])
                path = self._write_cache(home, [{"slug": "gpt-a-2", "visibility": "list"}])
                self.assertEqual(os.stat(path).st_size, st1.st_size)
                os.utime(path, ns=(st1.st_atime_ns, st1.st_mtime_ns))
                st2 = os.stat(path)
                self.assertEqual((st2.st_mtime_ns, st2.st_size), (st1.st_mtime_ns, st1.st_size))
                self.assertEqual(codex_worker.list_models({"codex_home": home}), ["gpt-a-2"])
    def test_bounded_oversize_and_entry_cap(self):
        with tempfile.TemporaryDirectory() as home:
            entries = [{"slug": "gpt-%d" % i, "visibility": "list"} for i in range(600)]
            self._write_cache(home, entries)
            with self._no_subprocess():
                mods = codex_worker.list_models({"codex_home": home})
            self.assertEqual(len(mods), 512)
            self.assertEqual(mods[0], "gpt-0")
            self.assertEqual(mods[-1], "gpt-511")
        with tempfile.TemporaryDirectory() as home2:
            self._write_cache(home2, [{"slug": "gpt-5.2-codex", "visibility": "list"}])
            with mock.patch.object(codex_worker, "_MODEL_CACHE_MAX_BYTES", 16):
                with self._no_subprocess():
                    self.assertEqual(codex_worker.list_models({"codex_home": home2}), [])

class MuseListTests(unittest.TestCase):
    def setUp(self):
        _clear_caches()
    def tearDown(self):
        _clear_caches()
    def test_discovery_and_argv(self):
        with mock.patch("crewforeman_mcp.muse_worker.subprocess.run",
                        return_value=_fake_proc("muse-spark-9.9\n")) as run:
            mods = muse_worker.list_models({}, muse_bin="muse-t")
            self.assertIn("muse-spark-9.9", mods)
            args, kwargs = run.call_args
            self.assertEqual(args[0], ["muse-t", "exec", "--list-models"])
            self.assertTrue(muse_worker.is_discovered_model({}, "muse-spark-9.9", muse_bin="muse-t"))
        with mock.patch("crewforeman_mcp.muse_worker.subprocess.run",
                        side_effect=RuntimeError("boom")):
            self.assertEqual(muse_worker.list_models({}, muse_bin="muse-fail"), [])

class DshLocalConfigTests(unittest.TestCase):
    def setUp(self):
        _block_deepseek_probe(self)
        _clear_caches()
    def tearDown(self):
        _clear_caches()
    def test_dsh_discovered_local_only_no_subprocess(self):
        self.assertFalse(hasattr(model_policy, "subprocess"))
        cfg = _dsh_cfg()
        with mock.patch.object(model_policy, "subprocess", create=True) as sp:
            self.assertTrue(model_policy._dsh_discovered(cfg, "deepseek-extra-1"))
            self.assertTrue(model_policy._dsh_discovered(cfg, "deepseek-flash"))
            self.assertFalse(model_policy._dsh_discovered(cfg, "deepseek-unknown-9"))
        sp.run.assert_not_called()
    def test_dsh_visible_catalog_local_only_no_subprocess(self):
        self.assertFalse(hasattr(model_policy, "subprocess"))
        cfg = _dsh_cfg()
        with mock.patch.object(model_policy, "subprocess", create=True) as sp:
            cat = model_policy.visible_catalog(cfg, "deepseek-official")
        sp.run.assert_not_called()
        self.assertIn("deepseek-flash", cat)
        self.assertIn("deepseek-extra-1", cat)
        self.assertNotIn("deepseek-unknown-9", cat)

class ResolveTargetDiscoveryTests(unittest.TestCase):
    def setUp(self):
        _block_deepseek_probe(self)
        _clear_caches()
    def tearDown(self):
        _clear_caches()
    def test_mimo_discovered_accepted(self):
        cfg = _cfg(providers=[])
        with mock.patch.object(mimo_worker, "list_models", return_value=["xiaomi/mimo-v9-test"]):
            target = model_policy.resolve_target(cfg, provider="mimo", model="xiaomi/mimo-v9-test")
            self.assertEqual(target.model, "xiaomi/mimo-v9-test")
            self.assertEqual(target.provider, "mimo")
    def test_codex_discovered_accepted(self):
        cfg = _cfg()
        with mock.patch.object(codex_worker, "list_models", return_value=["gpt-5.2-codex-new"]):
            target = model_policy.resolve_target(cfg, provider="codex", model="gpt-5.2-codex-new")
            self.assertEqual(target.model, "gpt-5.2-codex-new")
            self.assertEqual(target.provider, "codex")
    def test_dsh_discovered_accepted(self):
        cfg = _dsh_cfg()
        with mock.patch.object(model_policy, "subprocess", create=True) as sp:
            target = model_policy.resolve_target(cfg, provider="deepseek-official", model="deepseek-extra-1")
        sp.run.assert_not_called()
        self.assertEqual(target.model, "deepseek-extra-1")
        self.assertEqual(target.provider, "deepseek-official")
    def test_muse_discovered_accepted(self):
        cfg = _cfg()
        with mock.patch.object(muse_worker, "list_models", return_value=["muse-ultra-1.0"]):
            target = model_policy.resolve_target(cfg, provider="muse", model="muse-ultra-1.0")
            self.assertEqual(target.model, "muse-ultra-1.0")
    def test_infer_by_discovery(self):
        cfg = _cfg()
        with mock.patch.object(muse_worker, "list_models", return_value=["muse-ultra-1.0"]):
            with mock.patch.object(mimo_worker, "list_models", return_value=[]):
                with mock.patch.object(codex_worker, "list_models", return_value=[]):
                    self.assertEqual(model_policy._infer_provider_optional(cfg, "muse-ultra-1.0"), "muse")
        _clear_caches()
        with mock.patch.object(mimo_worker, "list_models", return_value=["mimo-new-model"]):
            with mock.patch.object(muse_worker, "list_models", return_value=[]):
                with mock.patch.object(codex_worker, "list_models", return_value=[]):
                    self.assertEqual(model_policy._infer_provider_optional(cfg, "mimo-new-model"), "mimo")
        _clear_caches()
        with mock.patch.object(codex_worker, "list_models", return_value=["gpt-new-1"]):
            with mock.patch.object(muse_worker, "list_models", return_value=[]):
                with mock.patch.object(mimo_worker, "list_models", return_value=[]):
                    self.assertEqual(model_policy._infer_provider_optional(cfg, "gpt-new-1"), "codex")
    def test_undiscovered_still_fails(self):
        cfg = _cfg()
        with mock.patch.object(mimo_worker, "list_models", return_value=[]):
            with self.assertRaises(model_policy.BuilderModelError) as cm:
                model_policy.resolve_target(cfg, provider="mimo", model="mimo-totally-unknown-xyz")
            self.assertEqual(cm.exception.code, "builder_model_unlisted")
    def test_muse_unlisted_undiscovered_raises(self):
        cfg = _cfg()
        with mock.patch.object(muse_worker, "list_models", return_value=[]):
            with self.assertRaises(model_policy.BuilderModelError) as cm:
                model_policy.resolve_target(cfg, provider="muse", model="muse-nope-xyz")
            self.assertEqual(cm.exception.code, "builder_model_unlisted")
    def test_no_cross_provider_discovery(self):
        cfg = _cfg()
        with mock.patch.object(mimo_worker, "list_models", return_value=["xiaomi/mimo-v9-test"]):
            with mock.patch.object(codex_worker, "list_models", return_value=[]):
                self.assertTrue(model_policy._is_discovered(cfg, "mimo", "xiaomi/mimo-v9-test"))
                self.assertFalse(model_policy._is_discovered(cfg, "codex", "xiaomi/mimo-v9-test"))
                with self.assertRaises(model_policy.BuilderModelError) as cm:
                    model_policy.resolve_target(cfg, provider="codex", model="xiaomi/mimo-v9-test")
                self.assertEqual(cm.exception.code, "builder_model_unlisted")
    def test_explicit_mimo_default_not_dsh_model(self):
        cfg = _cfg(dsh_model="deepseek-flash")
        target = model_policy.resolve_target(cfg, provider="mimo")
        self.assertEqual(target.provider, "mimo")
        self.assertEqual(target.model, model_policy.DEFAULT_MIMO_MODEL)
        self.assertNotEqual(target.model, "deepseek-flash")
    def test_allowlist_preserved(self):
        cfg = _cfg(providers=[{"name": "custom-prov", "base_url": "https://x.test",
                                "api_key_env": "CUSTOM_KEY", "models": ["my-model-1"]}])
        with mock.patch.dict(os.environ, {"CUSTOM_KEY": "test-key"}):
            target = model_policy.resolve_target(cfg, provider="custom-prov", model="my-model-1", allow_legacy=True)
            self.assertEqual(target.model, "my-model-1")
        cfg2 = _cfg(builder_allow_unlisted_models=True, providers=[])
        target = model_policy.resolve_target(cfg2, provider="mimo", model="mimo-unknown-allow")
        self.assertEqual(target.model, "mimo-unknown-allow")
    def test_contributor_discovery_not_bypass_gate(self):
        from crewforeman_mcp import harness as harness_mod
        cfg_dict = {"dsh_provider": "deepseek-official", "dsh_model": "deepseek-flash",
                    "builder_provider": "muse", "builder_model": "muse-spark-9-contributor",
                    "muse_contributor_ok": False}
        cfg_obj = _cfg(**cfg_dict)
        with mock.patch.object(muse_worker, "list_models", return_value=["muse-spark-9-contributor"]):
            target = model_policy.resolve_target(cfg_obj)
            self.assertEqual(target.model, "muse-spark-9-contributor")
            with self.assertRaises(model_policy.BuilderModelError) as cm:
                harness_mod._refuse_contributor_without_optin(cfg_obj, {}, target)
            self.assertEqual(cm.exception.code, "muse_contributor_refused")
            cfg_ok = _cfg(**{**cfg_dict, "muse_contributor_ok": True})
            harness_mod._refuse_contributor_without_optin(cfg_ok, {}, target)
    def test_visible_listing(self):
        cfg = _cfg()
        with mock.patch.object(muse_worker, "list_models", return_value=["muse-new-1"]):
            cat = model_policy.visible_catalog(cfg, "muse")
            self.assertIn("muse-new-1", cat)
            self.assertIn("muse-spark-1.3", cat)
        _clear_caches()
        with mock.patch.object(mimo_worker, "list_models", return_value=["mimo-cat-new"]):
            cat = model_policy.visible_catalog(cfg, "mimo")
            self.assertIn("mimo-cat-new", cat)
        _clear_caches()
        with mock.patch.object(codex_worker, "list_models", return_value=["gpt-cat-new"]):
            cat = model_policy.visible_catalog(cfg, "codex")
            self.assertIn("gpt-cat-new", cat)
        _clear_caches()
        cat = model_policy.visible_catalog(cfg, "deepseek-official")
        self.assertIn("deepseek-flash", cat)
    def test_no_key_leak_in_overlay(self):
        cfg = _cfg()
        with mock.patch.object(muse_worker, "list_models", return_value=["muse-safe-1"]):
            with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-secret"}):
                with mock.patch("crewforeman_mcp.model_policy.credentials.resolve_key", return_value=None):
                    target = model_policy.resolve_target(cfg, provider="muse", model="muse-safe-1")
                    yaml_text = model_overlay.overlay_yaml(target, cfg)
                    self.assertNotIn("test-secret", yaml_text)
                    self.assertIn("muse-safe-1", yaml_text)

if __name__ == "__main__":
    unittest.main()
