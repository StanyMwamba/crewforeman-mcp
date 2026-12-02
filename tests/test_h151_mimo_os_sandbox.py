"""H.3 acceptance: MiMo's OS sandbox is independent of ``os_sandbox``.

`os_sandbox` may be ``off`` on a host where dsh cannot nest Seatbelt; that
must not silently disable the boundary around ``mimo`` children. The new
``mimo_os_sandbox`` key governs the mimo child only:

- ``off``: never wrap (explicit opt-out),
- ``require``: wrap and fail hard (``sandbox_unavailable``) when the OS
  boundary cannot be enforced,
- ``auto`` (default): wrap where the OS provides a boundary and record
  ``UNSANDBOXED`` honestly otherwise, never blocking the run.

The legacy ``os_sandbox`` policy keeps governing dsh unchanged.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from crewforeman_mcp import config, mimo_worker, safety  # noqa: E402

# A sandbox_status-shaped object for hosts where no boundary can be enforced.
UNAVAILABLE_STATUS = {
    "schema": 1, "kind": "none", "enforcement": "none", "abi": None,
    "probe": {"ok": False, "at": None, "ttl": None,
              "reason": "seatbelt_unavailable"},
    "canary": {"ok": None, "at": None, "reason": "not_run"},
    "tested": False, "degraded": True, "blocked": False,
    "reason": "sandbox-exec not usable", "temp_roots": [],
    "profile_sha256": None, "requested": "auto", "platform": "Darwin",
    "writes_outside": "unverified", "delete_outside": "unverified",
    "network": "unrestricted",
}


class TestMimoOsSandboxConfig(unittest.TestCase):
    def test_key_defaults_and_accepts_three_values(self):
        self.assertEqual(config.DEFAULTS["mimo_os_sandbox"], "auto")
        self.assertEqual(config.ENUM_KEYS.get("mimo_os_sandbox"),
                         ("auto", "require", "off"))
        self.assertEqual(config._coerce("mimo_os_sandbox", "auto"), "auto")
        self.assertEqual(config._coerce("mimo_os_sandbox", "require"), "require")
        self.assertEqual(config._coerce("mimo_os_sandbox", "off"), "off")
        # A bad value must not break startup: it falls back to the default.
        self.assertEqual(config._coerce("mimo_os_sandbox", "garbage"), "auto")

    def test_env_alias_maps_to_the_key(self):
        aliases = [env for env, mapped in config.ENV_MAP.items()
                   if mapped == "mimo_os_sandbox"]
        self.assertIn("DSH_MIMO_OS_SANDBOX", aliases)
        self.assertGreaterEqual(len(aliases), 2)


class TestMimoOsSandboxBehavior(unittest.TestCase):
    def _launcher(self):
        import build_fake_mimo
        script = Path(tempfile.mkdtemp(prefix="h151-fake-")) / "fake_mimo.py"
        script.write_text(build_fake_mimo.DEFAULT_FAKE_SCRIPT,
                          encoding="utf-8")
        return build_fake_mimo.build_launcher(script)

    def _native_windows_launcher(self):
        from tests.build_fake_dsh import build_c

        root = tempfile.TemporaryDirectory(prefix="h151-native-mimo-")
        self.addCleanup(root.cleanup)
        source = Path(root.name) / "mimo.c"
        source.write_text(
            r"""#include <stdio.h>
#include <string.h>

int main(int argc, char **argv) {
    if (argc < 2 || strcmp(argv[1], "run") != 0) return 2;
    puts("{\"type\":\"text\",\"part\":{\"type\":\"text\",\"text\":\"fake done\"}}");
    return 0;
}
""", encoding="utf-8")
        return build_c(source)

    def test_off_skips_wrapping_entirely(self):
        launcher = self._launcher()
        workspace = tempfile.mkdtemp(prefix="h151-ws-")
        # os_sandbox=require must not win over an explicit mimo_os_sandbox=off.
        cfg = {"mimo_bin": str(launcher), "mimo_os_sandbox": "off",
               "os_sandbox": "require"}
        calls = []

        def _record(cmd, *args, **kwargs):
            calls.append(cmd)
            return list(cmd), {"wrapped": False, "kind": "none",
                               "enforcement": "none", "reason": "recorded"}

        with mock.patch("crewforeman_mcp.safety.wrap_command",
                        side_effect=_record):
            result = mimo_worker.execute(
                cfg, workspace, "do the thing", model="mimo-pro", timeout=20)
        self.assertEqual(calls, [], "no wrapping may be attempted in off mode")
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["os_sandbox"]["wrapped"])
        self.assertEqual(result["os_sandbox"].get("reason"),
                         "mimo_os_sandbox_off")

    def test_require_blocks_when_sandbox_unavailable(self):
        launcher = self._launcher()
        workspace = tempfile.mkdtemp(prefix="h151-ws-")
        cfg = {"mimo_bin": str(launcher), "mimo_os_sandbox": "require"}
        with mock.patch("crewforeman_mcp.safety.sandbox_status",
                        return_value=dict(UNAVAILABLE_STATUS)):
            result = mimo_worker.execute(
                cfg, workspace, "do the thing", model="mimo-pro", timeout=20)
        self.assertEqual(result["status"], "error")
        self.assertIn("sandbox_unavailable", result["error"] or "")
        self.assertTrue(result["os_sandbox"].get("blocked"))
        self.assertFalse(result["os_sandbox"].get("wrapped"))
        # The child must never have started unsandboxed.
        self.assertFalse(
            (Path(workspace) / "fake-mimo-last.json").exists())

    def test_auto_wraps_when_possible(self):
        # A native executable tests the Windows boundary without relying
        # on an additional restricted Python child to allocate a console.
        launcher = (self._native_windows_launcher() if sys.platform == "win32"
                    else self._launcher())
        workspace = tempfile.mkdtemp(prefix="h151-ws-")
        cfg = {"mimo_bin": str(launcher), "mimo_os_sandbox": "auto"}
        result = mimo_worker.execute(
            cfg, workspace, "do the thing", model="mimo-pro", timeout=20)
        self.assertEqual(result["status"], "ok",
                         result.get("stderr_tail") or result.get("error"))
        record = result["os_sandbox"]
        self.assertFalse(record.get("blocked"))
        self.assertEqual(result.get("answer"), "fake done")
        if sys.platform == "win32":
            self.assertTrue(record["wrapped"], record)
            self.assertEqual(record["kind"], "windows-write-restricted")
        if sys.platform == "darwin":
            self.assertTrue(record["wrapped"])
            self.assertEqual(record["kind"], "seatbelt")
        if record["wrapped"]:
            self.assertNotEqual(record["kind"], "none")

    def test_auto_degrades_gracefully_and_records_unsandboxed(self):
        launcher = self._launcher()
        workspace = tempfile.mkdtemp(prefix="h151-ws-")
        # The brief's Mac scenario: os_sandbox=off (dsh cannot nest Seatbelt)
        # must not stop mimo from trying its own boundary; when the OS has
        # none the run still proceeds and says UNSANDBOXED honestly.
        cfg = {"mimo_bin": str(launcher), "mimo_os_sandbox": "auto",
               "os_sandbox": "off"}
        calls = []
        real_wrap = safety.wrap_command

        def _record(cmd, *args, **kwargs):
            calls.append(cmd)
            return real_wrap(cmd, *args, **kwargs)

        with mock.patch("crewforeman_mcp.safety.sandbox_status",
                        return_value=dict(UNAVAILABLE_STATUS)), \
                mock.patch("crewforeman_mcp.safety.wrap_command",
                           side_effect=_record):
            result = mimo_worker.execute(
                cfg, workspace, "do the thing", model="mimo-pro", timeout=20)
        self.assertEqual(len(calls), 1,
                         "auto mode must attempt wrapping even when "
                         "os_sandbox is off")
        self.assertEqual(result["status"], "ok")
        record = result["os_sandbox"]
        self.assertFalse(record["wrapped"])
        self.assertFalse(record.get("blocked"))
        self.assertTrue(
            str(record.get("sandbox_header") or "").startswith("UNSANDBOXED"))
        self.assertTrue(
            (Path(workspace) / "fake-mimo-last.json").exists())

    def test_os_sandbox_alone_still_works_for_dsh(self):
        workspace = tempfile.mkdtemp(prefix="h151-ws-")
        # dsh's policy resolution is untouched by mimo_os_sandbox.
        policy = safety.sandbox_policy({"os_sandbox": "off"})
        self.assertFalse(policy["os_sandbox"])
        self.assertEqual(policy["os_sandbox_mode"], "off")
        argv, meta = safety.wrap_command(["dsh", "run"], policy, workspace)
        self.assertFalse(meta["wrapped"])
        self.assertEqual(argv[0], "dsh")
        with mock.patch("crewforeman_mcp.safety.sandbox_status",
                        return_value=dict(UNAVAILABLE_STATUS)):
            strict = safety.sandbox_policy({"os_sandbox": "require"})
        self.assertTrue(strict["blocked"])
        argv, meta = safety.wrap_command(["dsh", "run"], strict, workspace)
        self.assertTrue(meta["blocked"])
        # mimo with only os_sandbox set keeps the legacy behaviour.
        launcher = self._launcher()
        cfg = {"mimo_bin": str(launcher), "os_sandbox": "off"}
        result = mimo_worker.execute(
            cfg, tempfile.mkdtemp(prefix="h151-ws-"),
            "do the thing", model="mimo-pro", timeout=20)
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["os_sandbox"]["wrapped"])


if __name__ == "__main__":
    unittest.main()
