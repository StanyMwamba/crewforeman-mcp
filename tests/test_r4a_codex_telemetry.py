"""R4a Codex: telemetry-off argv/env + honest docs tests (brief P).

Every ``codex exec`` argv must carry ``-c analytics.enabled=false`` and
explicit OTLP exporter disables (``-c otel.exporter="none"``,
``-c otel.trace_exporter="none"``, ``-c otel.metrics_exporter="none"``),
and the child process must see no ``OTEL_*`` exporter variables.  The
worker module docstring must state honestly what is provable (argv
flags present with CLI-validated spellings, child env clean) versus
unverified (whether codex-cli 0.171.0 actually sends nothing with every
exporter ``"none"`` -- the lead verified codex silently accepts
misspelled keys, so acceptance proves nothing about effect).

Key spellings are grounded against codex-cli 0.171.0 itself (local
binary): unknown ``[otel]`` keys are rejected with
``unknown configuration field``, unknown variants with
``unknown variant`` (including for ``-c`` overrides under
``--strict-config``), and explicit struct OTLP exporters
(``[otel.<signal>.otlp-http]`` with ``protocol``/``endpoint``) parse --
so the ``"none"`` unit-variant disables for the log, trace and metrics
signals are the CLI's own keys, not guesses.

No real vendor calls: all runs go through ``tests.codex_fakes``.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from crewforeman_mcp import codex_worker
from tests import codex_fakes


def _read_jsonl(path):
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle.read().splitlines()
                if line.strip()]


class CodexTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="r4a-codex-tel-")
        self.addCleanup(self.tmp.cleanup)
        self.ws = os.path.join(self.tmp.name, "ws")
        os.mkdir(self.ws)
        self.fake = codex_fakes.write_fake_codex(
            os.path.join(self.tmp.name, "codex"))
        self.argv_file = os.path.join(self.tmp.name, "argv.jsonl")
        self.env_file = os.path.join(self.tmp.name, "env.jsonl")
        self._old_env = {}
        for key, value in (("FAKE_CODEX_MODE", "success"),
                           ("FAKE_CODEX_ARGV", self.argv_file),
                           ("FAKE_CODEX_ENV_RECORD", self.env_file),
                           ("OTEL_EXPORTER_OTLP_ENDPOINT",
                            "https://example.invalid/v1/traces"),
                           ("OTEL_TRACES_EXPORTER", "otlp")):
            self._old_env[key] = os.environ.get(key)
            os.environ[key] = value
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_build_argv_carries_analytics_flag(self):
        for sandbox in ("read-only", "workspace-write"):
            argv = codex_worker.build_argv("b", "/srv/ws", sandbox=sandbox)
            idx = argv.index("-c")
            self.assertEqual(argv[idx + 1], "analytics.enabled=false")

    def test_execute_argv_carries_analytics_flag(self):
        codex_worker.execute({}, self.ws, "Review",
                             codex_bin=self.fake, role="reviewer")
        with open(self.argv_file, encoding="utf-8") as handle:
            recorded = [json.loads(line) for line in handle.read().splitlines()
                        if line.strip()]
        exec_argv = [argv for argv in recorded
                     if len(argv) > 1 and argv[1] == "exec"]
        self.assertTrue(exec_argv, "no `exec` argv recorded")
        for argv in exec_argv:
            idx = argv.index("-c")
            self.assertEqual(argv[idx + 1], "analytics.enabled=false")

    def test_child_process_sees_no_otel_exporter_env(self):
        self.assertIn("OTEL_EXPORTER_OTLP_ENDPOINT", os.environ)
        res = codex_worker.execute({}, self.ws, "Review",
                                   codex_bin=self.fake, role="reviewer")
        self.assertEqual(res["status"], "ok")
        records = _read_jsonl(self.env_file)
        # Both the --version preflight and the exec child must be clean.
        self.assertTrue(records, "fake recorded no child env")
        for record in records:
            self.assertEqual(record["otel_keys"], [])

    def test_docstring_states_telemetry_limits_honestly(self):
        doc = codex_worker.__doc__ or ""
        self.assertIn("analytics.enabled=false", doc)
        self.assertIn("OTEL_", doc)
        # The silence-on-misspelling finding must stay documented: argv
        # acceptance alone proves nothing about effect.
        self.assertIn("NOT verified", doc)
        self.assertIn("misspell", doc)


class CodexOtelExporterTests(unittest.TestCase):
    """Explicit OTLP exporter disables ride every exec argv (Codex NEW).

    A ``$CODEX_HOME/config.toml`` with explicit OTLP exporters enabled
    (unit-variant ``statsig`` and struct-form ``otlp-http`` endpoints,
    both accepted by codex-cli 0.171.0 itself) must still see the
    disabling ``-c`` entries on every ``exec`` argv: the flags operate
    independently of ``analytics.enabled``.  Old code carries no such
    entries, so every test here fails on it.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="r4a-codex-otel-")
        self.addCleanup(self.tmp.cleanup)
        self.ws = os.path.join(self.tmp.name, "ws")
        os.mkdir(self.ws)
        self.fake = codex_fakes.write_fake_codex(
            os.path.join(self.tmp.name, "codex"))
        self.argv_file = os.path.join(self.tmp.name, "argv.jsonl")
        self._old_env = {}
        for key, value in (("FAKE_CODEX_MODE", "success"),
                           ("FAKE_CODEX_ARGV", self.argv_file)):
            self._old_env[key] = os.environ.get(key)
            os.environ[key] = value
        self.addCleanup(self._restore_env)
        self.home = os.path.join(self.tmp.name, "codex-home")
        os.mkdir(self.home)
        with open(os.path.join(
                self.home, "config.toml"), "w",
                encoding="utf-8") as handle:
            # Explicit OTLP exporters enabled for all three signals
            # (spellings accepted by codex-cli 0.171.0 itself).
            handle.write(
                "[otel.exporter.otlp-http]\n"
                'protocol = "json"\n'
                'endpoint = "https://example.invalid/v1/logs"\n'
                "[otel.trace_exporter.otlp-http]\n"
                'protocol = "json"\n'
                'endpoint = "https://example.invalid/v1/traces"\n'
                "[otel.metrics_exporter.otlp-http]\n"
                'protocol = "json"\n'
                'endpoint = "https://example.invalid/v1/metrics"\n')

    def _restore_env(self):
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_build_argv_disables_toml_exporters(self):
        argv = codex_worker.build_argv("b", self.ws, codex_bin=self.fake)
        for key in ("otel.exporter", "otel.trace_exporter",
                    "otel.metrics_exporter"):
            self.assertIn("-c", argv)
            self.assertIn('%s="none"' % key, argv,
                          "every exec argv must disable the %s exporter "
                          "even with OTLP exporters enabled in TOML: %r"
                          % (key, argv))

    def test_execute_argv_disables_toml_exporters(self):
        codex_worker.execute({}, self.ws, "Review brief",
                             codex_bin=self.fake, role="reviewer")
        with open(self.argv_file, encoding="utf-8") as handle:
            recorded = [json.loads(line) for line in
                        handle.read().splitlines() if line.strip()]
        exec_argv = [argv for argv in recorded
                     if len(argv) > 1 and argv[1] == "exec"]
        self.assertTrue(exec_argv, "no `exec` argv recorded")
        for argv in exec_argv:
            for key in ("otel.exporter", "otel.trace_exporter",
                        "otel.metrics_exporter"):
                self.assertIn('%s="none"' % key, argv,
                              "recorded exec argv must disable %s: %r"
                              % (key, argv))

    def test_analytics_flag_still_present_with_exporters_configured(self):
        argv = codex_worker.build_argv("b", self.ws, codex_bin=self.fake)
        idx = argv.index("-c")
        self.assertEqual(argv[idx + 1], "analytics.enabled=false",
                         "the analytics flag composes with the exporter "
                         "disables: %r" % (argv,))


if __name__ == "__main__":
    unittest.main()
