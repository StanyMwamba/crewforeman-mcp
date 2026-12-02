"""R3 fixture shape tests: mimo + muse + codex JSONL fixtures stay parseable.

Checks that the committed worker fixtures exist, that every line is valid
JSON, that each vendor's record envelope parses with its expected keys, and
that no fixture leaks home-directory bytes (tilde 0x7E or ``/Users/``).
"""

import json
import unittest
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures"

MIMO_FILES = [
    "mimo/mimo-0.1.17-attach-ready.jsonl",
    "mimo/mimo-0.1.17-error-401.jsonl",
    "mimo/mimo-0.1.17-run-events.jsonl",
]
MUSE_FILES = [
    "muse/muse-1.4.24-exec.jsonl",
]
CODEX_FILES = [
    "codex/codex-0.171.0-exec.jsonl",
]
ALL_FIXTURE_FILES = MIMO_FILES + MUSE_FILES + CODEX_FILES

MUSE_ENVELOPE_KEYS = frozenset({
    "schema_version", "id", "stream", "sequence", "recorded_at",
    "record_type", "durability", "causation_id", "payload_type",
    "payload_schema_version", "payload",
})
MUSE_RECORD_TYPES = frozenset({"reconciliation", "event", "status"})

MIMO_EVENT_TYPES = frozenset({
    "step_start", "step_finish", "text", "tool_use", "error",
})


def read_records(name):
    """Parse every non-blank line of a fixture file as JSON."""
    path = FIXTURES / name
    records = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise AssertionError(
                    f"{name}:{lineno}: invalid JSON: {exc}"
                ) from exc
    return records


class TestFixtureFilesExist(unittest.TestCase):
    def test_all_fixture_files_exist_and_nonempty(self):
        for name in ALL_FIXTURE_FILES:
            path = FIXTURES / name
            self.assertTrue(path.is_file(), f"missing fixture: {name}")
            self.assertGreater(
                path.stat().st_size, 0, f"empty fixture: {name}"
            )

    def test_every_line_parses_as_json(self):
        for name in ALL_FIXTURE_FILES:
            records = read_records(name)
            self.assertGreater(len(records), 0, f"no records: {name}")
            for record in records:
                self.assertIsInstance(record, dict, f"non-object: {name}")


class TestCodexFixtureShape(unittest.TestCase):
    def test_thread_started_and_turn_completed(self):
        records = read_records(CODEX_FILES[0])
        types = [r.get("type") for r in records]
        self.assertIn("thread.started", types)
        self.assertIn("turn.completed", types)

    def test_thread_started_carries_thread_id(self):
        records = read_records(CODEX_FILES[0])
        started = [r for r in records if r.get("type") == "thread.started"]
        self.assertTrue(started)
        for event in started:
            self.assertTrue(event.get("thread_id"), "thread_id missing")

    def test_turn_completed_carries_usage_tokens(self):
        records = read_records(CODEX_FILES[0])
        completed = [r for r in records if r.get("type") == "turn.completed"]
        self.assertTrue(completed)
        for event in completed:
            usage = event.get("usage")
            self.assertIsInstance(usage, dict, "usage missing")
            for key in ("input_tokens", "output_tokens"):
                self.assertIn(key, usage, f"usage.{key} missing")
                self.assertIsInstance(usage[key], int)


class TestMuseFixtureShape(unittest.TestCase):
    def test_envelope_record_types_parse(self):
        records = read_records(MUSE_FILES[0])
        seen_types = set()
        for record in records:
            missing = MUSE_ENVELOPE_KEYS - set(record)
            self.assertEqual(missing, set(), f"missing keys: {missing}")
            self.assertIn(record["record_type"], MUSE_RECORD_TYPES)
            seen_types.add(record["record_type"])
            payload = record["payload"]
            self.assertIsInstance(payload, dict)
            self.assertIn("kind", payload)
            self.assertIsInstance(record["sequence"], int)
        self.assertTrue(seen_types)


class TestMimoFixtureShape(unittest.TestCase):
    def test_run_events_parse(self):
        records = read_records("mimo/mimo-0.1.17-run-events.jsonl")
        seen_types = set()
        for record in records:
            self.assertIn(record.get("type"), MIMO_EVENT_TYPES)
            seen_types.add(record["type"])
            self.assertIn("timestamp", record)
            self.assertIn("sessionID", record)
            part = record.get("part")
            self.assertIsInstance(part, dict)
            self.assertIn("type", part)
        self.assertIn("step_start", seen_types)
        self.assertIn("step_finish", seen_types)


class TestFixtureHygiene(unittest.TestCase):
    def test_no_home_directory_bytes(self):
        for name in ALL_FIXTURE_FILES:
            raw = (FIXTURES / name).read_bytes()
            self.assertNotIn(bytes([0x7E]), raw,
                             f"{name} contains a tilde byte")
            self.assertNotIn(b"/Users/", raw, f"{name} leaks /Users/")


class TestCodexFakeFidelity(unittest.TestCase):
    """FakeCodex stdout must parse event-for-event like the real CLI."""

    def _fake_lines(self):
        import io
        from contextlib import redirect_stdout
        from tests import codex_fakes
        buf = io.StringIO()
        with redirect_stdout(buf):
            codex_fakes.run_ok({"task": "review calc.py",
                                "workspace": "/srv/fake-workspace",
                                "output_file": None})
        return [ln for ln in buf.getvalue().splitlines() if ln.strip()]

    def test_fake_stdout_parses_event_for_event(self):
        from crewforeman_mcp import codex_worker
        fixture = read_records(CODEX_FILES[0])
        fake_lines = self._fake_lines()
        self.assertGreater(len(fake_lines), 0)
        fixture_kinds = [codex_worker.parse_event(r)["kind"]
                         for r in fixture]
        fake_kinds = [codex_worker.parse_event(ln)["kind"]
                      for ln in fake_lines]
        self.assertEqual(fake_kinds[0], "thread.started")
        self.assertEqual(fake_kinds[1], "turn.started")
        self.assertEqual(fake_kinds[-1], "turn.completed")
        self.assertEqual(fixture_kinds[0], "thread.started")
        self.assertEqual(fixture_kinds[-1], "turn.completed")
        for parsed in [codex_worker.parse_event(ln) for ln in fake_lines]:
            self.assertNotEqual(parsed["kind"], "unknown")
            for key in ("kind", "item_type", "text", "usage",
                        "status", "raw"):
                self.assertIn(key, parsed)
        # Same lifecycle shape (fixture has extra mcp_tool_call probe items).
        for kind in ("thread.started", "turn.started", "item.completed",
                     "item.started", "turn.completed"):
            self.assertIn(kind, fake_kinds)
            self.assertIn(kind, fixture_kinds)

    def test_usage_totals_match_fixture(self):
        from crewforeman_mcp import codex_worker
        fixture = read_records(CODEX_FILES[0])
        fake_lines = self._fake_lines()
        fixture_usage = [r for r in fixture
                         if r.get("type") == "turn.completed"][-1]["usage"]
        fake_last = json.loads(fake_lines[-1])
        self.assertEqual(fake_last["type"], "turn.completed")
        self.assertEqual(fake_last["usage"], fixture_usage)
        self.assertEqual(
            codex_worker.tokens_from_usage(fake_last["usage"]),
            codex_worker.tokens_from_usage(fixture_usage))


class TestMuseFakeFidelity(unittest.TestCase):
    """Spot-check: muse fake envelope + usage match the committed fixture."""

    def _fake_lines(self):
        # muse_fakes ships the fake as generated-script text (run_ok lives
        # in the template, not the module), so execute the real shim.
        import os
        import subprocess
        import sys
        import tempfile
        from tests import muse_fakes
        with tempfile.TemporaryDirectory() as tmp:
            fake = os.path.join(tmp, "muse")
            fake = muse_fakes.write_fake_muse(fake, mode="success")
            workspace = os.path.join(tmp, "ws")
            os.mkdir(workspace)
            argv = [fake, "exec", "--json", "--workspace", workspace,
                   "--model", "muse-spark-1.3",
                   "Create a file ok.txt containing OK"]
            try:
                proc = subprocess.run(argv, capture_output=True, text=True,
                                      timeout=60)
            except PermissionError:
                proc = subprocess.run([sys.executable] + argv,
                                      capture_output=True, text=True,
                                      timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        return [ln for ln in proc.stdout.splitlines() if ln.strip()]

    def test_fake_envelope_matches_fixture_shape(self):
        fake_lines = self._fake_lines()
        self.assertGreater(len(fake_lines), 0)
        for line in fake_lines:
            record = json.loads(line)
            missing = MUSE_ENVELOPE_KEYS - set(record)
            self.assertEqual(missing, set())
            self.assertIn(record["record_type"], MUSE_RECORD_TYPES)
            self.assertIsInstance(record["payload"], dict)
            self.assertIn("kind", record["payload"])

    def test_usage_and_kinds_match_fixture(self):
        from crewforeman_mcp import muse_worker
        fixture = read_records(MUSE_FILES[0])
        fake_records = [json.loads(ln) for ln in self._fake_lines()]

        def usage_of(records):
            for record in records:
                if record.get("payload_type") == "run.usage":
                    return record["payload"]["models"][0]
            return None

        fake_usage = usage_of(fake_records)
        fixture_usage = usage_of(fixture)
        self.assertIsNotNone(fake_usage)
        self.assertIsNotNone(fixture_usage)
        for key in ("input_tokens", "cached_tokens", "output_tokens"):
            self.assertEqual(fake_usage[key], fixture_usage[key])
        fake_kinds = {muse_worker.parse_event(r)["kind"]
                      for r in fake_records}
        fixture_kinds = {muse_worker.parse_event(r)["kind"]
                         for r in fixture}
        for kind in ("model", "usage"):
            self.assertIn(kind, fake_kinds)
            self.assertIn(kind, fixture_kinds)
        self.assertTrue({"model", "usage"} <= (fake_kinds & fixture_kinds))
        for kind in ("delta", "terminal"):
            self.assertIn(kind, fake_kinds)


class TestMimoFakeFidelity(unittest.TestCase):
    """Spot-check: mimo fake replays the committed run-events fixture."""

    def _replay_lines(self):
        from tests import mimo_fakes
        replay = getattr(mimo_fakes, "RUN_EVENTS", None)
        if isinstance(replay, list) and replay:
            return list(replay)
        return list(mimo_fakes.fixture_lines(mimo_fakes.RUN_EVENTS_FIXTURE))

    def test_fake_replay_matches_fixture(self):
        from crewforeman_mcp import mimo_worker
        fixture_path = FIXTURES / "mimo/mimo-0.1.17-run-events.jsonl"
        fixture_lines = [ln for ln in fixture_path.read_text(
            encoding="utf-8").splitlines() if ln.strip()]
        replay = self._replay_lines()
        self.assertEqual(len(replay), len(fixture_lines))
        for fake_line, fixture_line in zip(replay, fixture_lines):
            self.assertEqual(json.loads(fake_line),
                             json.loads(fixture_line))
        # Same parsed kinds and usage totals on both sides.
        fake_toks = {"input": 0, "output": 0}
        fix_toks = {"input": 0, "output": 0}
        for line, acc in ((replay, fake_toks), (fixture_lines, fix_toks)):
            for raw in line:
                parsed = mimo_worker.parse_event(raw)
                if parsed["kind"] == "step_finish":
                    acc["input"] += parsed["tokens"]["input"]
                    acc["output"] += parsed["tokens"]["output"]
        self.assertEqual(fake_toks, fix_toks)
        self.assertGreater(fake_toks["input"], 0)

    def test_fixture_parses_through_consumer_helpers(self):
        from crewforeman_mcp import mimo_worker
        records = read_records("mimo/mimo-0.1.17-run-events.jsonl")
        kinds = [mimo_worker.parse_event(r)["kind"] for r in records]
        self.assertEqual(kinds, [r["type"] for r in records])
        for record in records:
            parsed = mimo_worker.parse_event(record)
            if record["type"] == "step_finish":
                for key in ("total", "input", "output", "reasoning"):
                    self.assertIsInstance(parsed["tokens"][key], int)
                self.assertGreater(parsed["tokens"]["total"], 0)
            if record["type"] == "text":
                self.assertTrue(parsed["text"])
            if record["type"] == "tool_use":
                self.assertTrue(parsed["name"])


class TestMimoFixtureConsumers(unittest.TestCase):
    """W1-G mimo doc-prose edit must break no mimo consumer."""

    def test_all_mimo_fixtures_parse(self):
        from crewforeman_mcp import mimo_worker
        for name in MIMO_FILES:
            records = read_records(name)
            self.assertGreater(len(records), 0, name)
            for record in records:
                parsed = mimo_worker.parse_event(record)
                self.assertIsInstance(parsed, dict, name)
                self.assertIn("kind", parsed, name)
        records = read_records("mimo/mimo-0.1.17-run-events.jsonl")
        kinds = [mimo_worker.parse_event(r)["kind"] for r in records]
        self.assertIn("step_start", kinds)
        self.assertIn("step_finish", kinds)
        self.assertNotIn("other", kinds)


if __name__ == "__main__":
    unittest.main()
