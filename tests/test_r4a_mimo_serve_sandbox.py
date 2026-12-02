"""Round 4a item 1: serve/attach stays inside the OS sandbox.

Blocking Codex item 6: ``MimoServer.start()`` used to inherit the delete
auto-approval variable and launch unwrapped, while the attach client could
report itself wrapped.  Now the server process gets the same
``mimo_os_sandbox`` boundary treatment as a ``mimo run`` child (wrap +
``MIMOCODE_AUTO_APPROVE_DELETE`` gated on a really enforced wrap), attachment
is refused when required enforcement is unavailable, and attach records
report the server's boundary -- the process that actually executes tools.

Fake ``mimo`` binaries only (shared ``tests/mimo_fakes.py``); the OS boundary
itself is stubbed with ``mock`` so no test depends on -- or skips for -- a
real sandbox.  Serve launches are stubbed at the ``Popen``/``ready`` layer
so no test binds a socket either: the wrap + env assertions run against
the captured child ``argv``/``env`` deterministically on every host.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from crewforeman_mcp import mimo_worker  # noqa: E402

try:
    from tests import mimo_fakes
except ImportError:  # tests run as top-level modules
    import mimo_fakes  # noqa: E402


FAKE_MIMO_STATE = "FAKE_MIMO_STATE"
FAKE_MIMO_ARGV = "FAKE_MIMO_ARGV"
FAKE_MIMO_SERVE_URL = "FAKE_MIMO_SERVE_URL"
FAKE_MIMO_MODE = "FAKE_MIMO_MODE"
MIMOCODE_AUTO_APPROVE_DELETE = "MIMOCODE_AUTO_APPROVE_DELETE"


# Sandbox-status shape for hosts where no boundary can be enforced.
UNAVAILABLE_STATUS = {
    "schema": 1, "kind": "none", "enforcement": "none", "abi": None,
    "probe": {"ok": False, "at": None, "ttl": None,
              "reason": "seatbelt_unavailable"},
    "canary": {"ok": None, "at": None, "reason": "not_run"},
    "tested": False, "degraded": True, "blocked": False,
    "reason": "sandbox-exec not usable", "temp_roots": [],
    "profile_sha256": None, "requested": "require", "platform": "Darwin",
    "writes_outside": "unverified", "delete_outside": "unverified",
    "network": "unrestricted",
}

WRAPPED_META = {
    "wrapped": True, "kind": "seatbelt", "enforcement": "enforced",
    "reason": None, "blocked": False,
}

UNWRAPPED_META = {
    "wrapped": False, "kind": "none", "enforcement": "none",
    "reason": "sandbox_unavailable", "blocked": False,
}

# Dummy attach URL for bind-free serve launches (no socket is bound; the
# attach fake never dials it).
DUMMY_URL = "http://127.0.0.1:9"


class _FakeServeProc:
    """Minimal ``Popen`` stand-in so serve tests never bind a socket.

    The real ``MimoServer.start()`` learns the URL from the child's
    ``mimocode server listening on ...`` stdout line, so stdout replays
    that line and the test patches :meth:`MimoServer.ready` to report
    healthy.  No process exists: callers clear ``server._proc`` after a
    bind-free start so ``stop``/``cleanup`` stay trivial and ``ps``-free.
    """

    def __init__(self, url=DUMMY_URL):
        self.pid = 999999999
        self.returncode = None
        self.stdout = io.StringIO(
            "mimocode server listening on %s\n" % url)

    def poll(self):
        return None

    def wait(self, timeout=None):
        self.returncode = 0
        return 0

    def terminate(self):
        self.returncode = 0


class ServeSandboxCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suite_root = Path(tempfile.mkdtemp(prefix="r4a-serve-suite-"))
        cls.serve_fake = mimo_fakes.write_fake_mimo(
            cls.suite_root / "serve-fake.py", mode="serve")
        cls.attach_fake = mimo_fakes.write_fake_mimo(
            cls.suite_root / "attach-fake.py", mode="attach")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(str(cls.suite_root), ignore_errors=True)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4a-serve-case-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        self.state_capture = self.root / "state.json"
        self.argv_capture = self.root / "argv.json"
        self.serve_url_capture = self.root / "serve-url.json"
        self.setenv(FAKE_MIMO_STATE=str(self.state_capture),
                    FAKE_MIMO_ARGV=str(self.argv_capture),
                    FAKE_MIMO_SERVE_URL=str(self.serve_url_capture),
                    FAKE_MIMO_MODE="")

    # -- helpers ---------------------------------------------------------

    def setenv(self, **values):
        for key, value in values.items():
            old = os.environ.get(key)

            def restore(old_value=old, name=key):
                if old_value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = old_value

            self.addCleanup(restore)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = str(value)

    def read_state(self):
        try:
            return json.loads(self.state_capture.read_text(
                encoding="utf-8"))
        except Exception:
            return {}

    def start_server(self, cfg, fake=None):
        server = mimo_worker.MimoServer(
            cfg, mimo_bin=str(fake or self.serve_fake),
            host="127.0.0.1", port=0, ready_timeout=15.0,
            workspace=self.workspace)
        self.addCleanup(server.cleanup)
        return server

    def start_server_without_bind(self, cfg, fake=None, url=DUMMY_URL):
        """Run ``server.start()`` with no socket: stub Popen + ready.

        Returns ``(server, url, captured)`` where ``captured`` holds the
        child ``argv``/``env`` ``start()`` would have spawned with.  The
        wrap + delete-guard assertions run against that capture, so they
        hold with or without Seatbelt, loopback binds or ``ps``.  Any
        ``wrap_command`` mock must stay active outside this helper; only
        the process/network layer is stubbed here.
        """
        server = self.start_server(cfg, fake=fake)
        captured = {}

        def _fake_popen(argv, stdout=None, stderr=None, env=None,
                        **kwargs):
            captured["argv"] = list(argv or [])
            captured["env"] = dict(env or {})
            return _FakeServeProc(url=url)

        with mock.patch("crewforeman_mcp.mimo_worker.subprocess.Popen",
                        side_effect=_fake_popen):
            with mock.patch.object(mimo_worker.MimoServer, "ready",
                                   return_value=True):
                actual_url = server.start()
        # No real child exists: keep stop/cleanup trivial and ps-free.
        server._proc = None
        return server, actual_url, captured

    # -- require refuses ---------------------------------------------------

    def test_require_serve_refuses_without_sandbox(self):
        cfg = {"mimo_bin": str(self.serve_fake),
               "mimo_os_sandbox": "require"}
        server = mimo_worker.MimoServer(
            cfg, mimo_bin=str(self.serve_fake),
            host="127.0.0.1", port=0, ready_timeout=5.0,
            workspace=self.workspace)
        self.addCleanup(server.cleanup)
        with mock.patch("crewforeman_mcp.safety.sandbox_status",
                        return_value=dict(UNAVAILABLE_STATUS)):
            with self.assertRaises(RuntimeError) as caught:
                server.start()
        self.assertIn("sandbox_unavailable", str(caught.exception))
        # The tool-executing process was never spawned.
        self.assertIsNone(server._proc)
        self.assertTrue((server.os_sandbox or {}).get("blocked"))
        self.assertFalse((server.os_sandbox or {}).get("wrapped"))

    def test_require_attach_refuses_unwrapped_server(self):
        # Force the unwrapped server deterministically: the wrapper reports
        # no boundary on every host (Seatbelt or not), and the launch is
        # bind-free so loopback restrictions cannot flake it either.
        def _wrap(cmd, policy, workspace, **kwargs):
            return list(cmd), dict(UNWRAPPED_META)

        with mock.patch("crewforeman_mcp.safety.wrap_command",
                        side_effect=_wrap):
            server, url, _captured = self.start_server_without_bind(
                {"mimo_bin": str(self.serve_fake),
                 "mimo_os_sandbox": "auto"})
        self.assertFalse(server.os_sandbox.get("wrapped"))
        # A fresh argv capture for the attach phase: the serve launch is
        # stubbed (no argv record), so any file here proves the attach
        # client launched despite the refusal.
        attach_argv = self.root / "argv-attach.json"
        self.assertFalse(attach_argv.exists())
        self.setenv(FAKE_MIMO_ARGV=str(attach_argv))
        with self.assertRaises(RuntimeError) as caught:
            mimo_worker.execute(
                {"mimo_bin": str(self.attach_fake),
                 "mimo_os_sandbox": "require"},
                self.workspace, "attach task", attach_url=url,
                attach_server=server, server_password=server.password,
                timeout=15)
        self.assertIn("attach refused", str(caught.exception))
        # The refusal happens before the attach client is ever launched.
        self.assertFalse(attach_argv.exists())
        server.stop()

    # -- wrapped serve: boundary + delete guard ------------------------------

    def test_wrapped_serve_sets_delete_approve_only_when_wrapped(self):
        seen = {}

        def _wrap(cmd, policy, workspace, **kwargs):
            seen["policy"] = dict(policy or {})
            seen["workspace"] = workspace
            seen["extra_writes"] = list(kwargs.get("extra_writes") or ())
            return list(cmd), dict(WRAPPED_META)

        cfg = {"mimo_bin": str(self.serve_fake),
               "mimo_os_sandbox": "require"}
        with mock.patch("crewforeman_mcp.safety.wrap_command",
                        side_effect=_wrap):
            server, url, captured = self.start_server_without_bind(cfg)
        try:
            self.assertTrue(url.startswith("http://127.0.0.1:"))
            self.assertTrue(server.os_sandbox.get("wrapped"))
            # The wrap used the server's own preset boundary, not the
            # read-only default, and granted MiMo's state dirs.
            self.assertEqual(seen["policy"].get("sandbox"), server.preset)
            self.assertTrue(seen["extra_writes"])
            child_env = captured.get("env") or {}
            self.assertEqual(
                child_env.get(MIMOCODE_AUTO_APPROVE_DELETE), "1",
                "delete auto-approve must reach a wrapped server")
            self.assertIn("MIMOCODE_CONFIG_CONTENT", child_env)
        finally:
            server.stop()

    def test_unwrapped_serve_strips_inherited_delete_approve(self):
        def _wrap(cmd, policy, workspace, **kwargs):
            return list(cmd), dict(UNWRAPPED_META)

        # A parent-exported approval must never leak into an unsandboxed
        # serve child: deletes outside a boundary stay prompted.
        self.setenv(MIMOCODE_AUTO_APPROVE_DELETE="1")
        cfg = {"mimo_bin": str(self.serve_fake),
               "mimo_os_sandbox": "auto"}
        with mock.patch("crewforeman_mcp.safety.wrap_command",
                        side_effect=_wrap):
            server, _url, captured = self.start_server_without_bind(cfg)
        try:
            self.assertFalse(server.os_sandbox.get("wrapped"))
            self.assertNotIn(MIMOCODE_AUTO_APPROVE_DELETE,
                             captured.get("env") or {})
        finally:
            server.stop()

    def test_off_never_wraps_serve(self):
        cfg = {"mimo_bin": str(self.serve_fake),
               "mimo_os_sandbox": "off", "os_sandbox": "require"}
        with mock.patch("crewforeman_mcp.safety.wrap_command") as wrap:
            server, _url, captured = self.start_server_without_bind(cfg)
            wrap.assert_not_called()
        try:
            self.assertFalse(server.os_sandbox.get("wrapped"))
            self.assertEqual(server.os_sandbox.get("reason"),
                             "mimo_os_sandbox_off")
            self.assertNotIn(MIMOCODE_AUTO_APPROVE_DELETE,
                             captured.get("env") or {})
        finally:
            server.stop()

    def test_unset_config_serve_stays_unwrapped(self):
        # Legacy behaviour: with neither os_sandbox key set, start() keeps
        # the old unwrapped launch and says so in the record.
        with mock.patch("crewforeman_mcp.safety.wrap_command") as wrap:
            server, _url, _captured = self.start_server_without_bind(
                {"mimo_bin": str(self.serve_fake)})
            wrap.assert_not_called()
        try:
            self.assertFalse(server.os_sandbox.get("wrapped"))
            self.assertEqual(server.os_sandbox.get("reason"),
                             "not_configured")
        finally:
            server.stop()

    # -- records report the server's boundary ---------------------------------

    def test_attach_record_reports_server_boundary(self):
        def _wrap(cmd, policy, workspace, **kwargs):
            return list(cmd), dict(WRAPPED_META)

        cfg = {"mimo_bin": str(self.serve_fake),
               "mimo_os_sandbox": "require"}
        with mock.patch("crewforeman_mcp.safety.wrap_command",
                        side_effect=_wrap):
            # Bind-free serve launch; the wrap mock stays active for the
            # attach client below so its own require boundary is
            # deterministic on every host too.
            server, url, _captured = self.start_server_without_bind(cfg)
            try:
                result = mimo_worker.execute(
                    {"mimo_bin": str(self.attach_fake),
                     "mimo_os_sandbox": "require"},
                    self.workspace, "attach task", attach_url=url,
                    attach_server=server, server_password=server.password,
                    timeout=15)
            finally:
                server.stop()
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["os_sandbox"].get("wrapped"))
        self.assertEqual(result["os_sandbox"], server.os_sandbox)

    def test_attach_record_reports_unwrapped_server_honestly(self):
        server, url, _captured = self.start_server_without_bind(
            {"mimo_bin": str(self.serve_fake), "mimo_os_sandbox": "off"})
        try:
            result = mimo_worker.execute(
                {"mimo_bin": str(self.attach_fake),
                 "mimo_os_sandbox": "off"},
                self.workspace, "attach task", attach_url=url,
                attach_server=server, server_password=server.password,
                timeout=15)
        finally:
            server.stop()
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["os_sandbox"].get("wrapped"))
        self.assertEqual(result["os_sandbox"], server.os_sandbox)


if __name__ == "__main__":
    unittest.main()
