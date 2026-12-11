"""Offline keyless CLI auth tests (v4.2.0 p1). No network, no real provider calls."""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from crewforeman_mcp import api, clients, jobs, model_policy, model_overlay, safety
from crewforeman_mcp import harness as harness_mod


class TestKeylessAuth(unittest.TestCase):
    def test_snippets_keyless(self):
        snippets = clients.client_config_snippets()
        blob = "\n".join(str(v) for v in snippets.values())
        self.assertNotIn("YOUR_DEEPSEEK_API_KEY", blob)
        self.assertNotIn("DEEPSEEK_API_KEY", blob)
        for value in snippets.values():
            self.assertNotIn('"env"', value)
            self.assertNotIn("--env ", value)

    def test_child_env_keyless_for_native_workers(self):
        policy = {"sandbox": "workspace-write"}
        cases = [
            SimpleNamespace(api_key_env=""),
            SimpleNamespace(api_key_env="MUSE_API_KEY"),
            SimpleNamespace(api_key_env="MIMO_API_KEY"),
        ]
        env_patch = {"DEEPSEEK_API_KEY": "sk-fake",
                     "OTHER_API_KEY": "sk-other", "PATH": "/usr/bin"}
        with mock.patch.dict(os.environ, env_patch, clear=False):
            with mock.patch("crewforeman_mcp.harness.credentials.resolve_key",
                            return_value=None):
                for spec in cases:
                    env = harness_mod._child_env({}, policy, spec)
                    self.assertNotIn("DEEPSEEK_API_KEY", env)
                    self.assertNotIn("OTHER_API_KEY", env)
                    self.assertNotIn("sk-fake", str(env.values()))

    def test_dsh_builtin_resolves_without_env(self):
        cfg = {"dsh_provider": "deepseek-official", "dsh_model": "deepseek-flash"}
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True):
            with mock.patch("crewforeman_mcp.model_policy.credentials.resolve_key",
                            return_value=None):
                target = model_policy.resolve_target(cfg)
                self.assertEqual(target.provider, "deepseek-official")
                self.assertFalse(hasattr(target, "key") or "sk-" in str(target.__dict__))
        policy = {"sandbox": "workspace-write"}
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True):
            with mock.patch("crewforeman_mcp.harness.credentials.resolve_key",
                            return_value=None):
                env = harness_mod._child_env(
                    cfg, policy, SimpleNamespace(api_key_env="DEEPSEEK_API_KEY"))
                self.assertNotIn("DEEPSEEK_API_KEY", env)

    def test_worker_env_no_deepseek_leak(self):
        creds = "/tmp/test-credentials.yaml"
        with mock.patch.dict(os.environ,
                             {"DEEPSEEK_API_KEY": "sk-fake",
                              "FOO_API_KEY": "sk-foo", "PATH": "/usr/bin",
                              "CREWFOREMAN_CREDENTIALS_FILE": creds},
                             clear=False):
            cfg = {"providers": [{"name": "custom", "api_key_env": "FOO_API_KEY"}]}
            env = jobs._worker_env(cfg)
            self.assertEqual(env.get("FOO_API_KEY"), "sk-foo")
            self.assertNotIn("DEEPSEEK_API_KEY", env)
            self.assertNotIn("sk-fake", str(env.values()))
            # Authenticated dsh preserves auth via the credentials file
            # pointer, which _worker_env sets even though the scrubber
            # drops *_CREDENTIAL* names.
            self.assertEqual(env.get("CREWFOREMAN_CREDENTIALS_FILE"), creds)
            env_no_providers = jobs._worker_env({})
            self.assertNotIn("DEEPSEEK_API_KEY", env_no_providers)
            self.assertNotIn("sk-fake", str(env_no_providers.values()))
            self.assertEqual(
                env_no_providers.get("CREWFOREMAN_CREDENTIALS_FILE"), creds)
        self.assertNotIn("DEEPSEEK_MCP_CONFIG", safety.scrubbed_env(env))

    def test_direct_api_still_requires_key(self):
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True):
            with self.assertRaises(RuntimeError):
                api.call_deepseek([{"role": "user", "content": "hi"}],
                                  model="deepseek-flash", timeout=5)
            with self.assertRaises(RuntimeError):
                api.call_deepseek([{"role": "user", "content": "hi"}],
                                  model="deepseek-flash", api_key="", timeout=5)

    def test_scrubbed_env_drops_secrets_default(self):
        env = {"DEEPSEEK_API_KEY": "sk-fake", "CUSTOM_TOKEN": "t",
               "PATH": "/usr/bin"}
        out = safety.scrubbed_env(env)
        self.assertNotIn("DEEPSEEK_API_KEY", out)
        self.assertNotIn("CUSTOM_TOKEN", out)
        self.assertIn("PATH", out)
        kept = safety.scrubbed_env(env, keep=("DEEPSEEK_API_KEY",))
        self.assertEqual(kept["DEEPSEEK_API_KEY"], "sk-fake")

    def test_secret_not_in_overlay_or_record(self):
        # Probe value comes from the environment; the fallback is
        # built at runtime so no credential-shaped literal is committed.
        secret = os.environ.get("CREWFOREMAN_TEST_SECRET", "sk-" + "x" * 12)
        cfg = {"dsh_provider": "deepseek-official", "dsh_model": "deepseek-flash"}
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True):
            with mock.patch("crewforeman_mcp.model_policy.credentials.resolve_key",
                            return_value=None):
                target = model_policy.resolve_target(cfg)
        yaml_text = model_overlay.overlay_yaml(target, cfg)
        self.assertIn("apiKeyEnv", yaml_text)
        self.assertNotIn(secret, yaml_text)
        self.assertNotIn("sk-fake", yaml_text)
        record = {"provider": target.provider, "model": target.model,
                  "api_key_env": target.api_key_env}
        self.assertNotIn(secret, str(record))
        self.assertEqual(api.redact_secrets("x " + secret + " y"),
                         "x [redacted-api-key] y")


if __name__ == "__main__":
    unittest.main()
