"""Round 4a item 2: the run-events fixture carries no captured environment.

``tests/test_r3_fixture_shapes.py`` checks only tilde bytes and ``/Users/``
(which this fixture already passed); the captured ``/srv/...`` workspace
paths and the 23 KB internal planning diff slipped through.  This file pins
the stronger hygiene: no real home/environment paths anywhere, no tilde
bytes, and no large embedded planning content -- while the event structure
(types, ids, tokens, costs, answer text) stays intact so the fixture keeps
replaying verbatim through the fakes.

Each test here fails on the pre-4a fixture (recorded: 23 ``/srv/...``
occurrences, longest line 23025 chars) and passes on the sanitized one.
"""
import json
import unittest
from pathlib import Path

FIXTURE = (Path(__file__).resolve().parent / "fixtures" / "mimo"
           / "mimo-0.1.17-run-events.jsonl")

FORBIDDEN_MARKERS = ("/srv/", "/home/", "/Users/", "~")

# Structure the sanitized fixture must preserve (tokens/costs/answer of the
# real mimo 0.1.17 recording, also pinned by test_v3150_integration).
EXPECTED_TYPE_COUNTS = {"step_start": 1, "text": 1, "tool_use": 8,
                        "step_finish": 2}
EXPECTED_TOKENS = {"input": 21279, "cache_read": 42112, "cache_write": 0,
                   "output": 2403, "reasoning": 120, "total": 65914}
EXPECTED_COST = 0.011603  # round(0.008813859 + 0.0027891192, 6)
EXPECTED_ANSWER = ("I'll start by reading the brief and understanding the "
                   "workspace.")
EXPECTED_SESSION = "ses_ffe5e2a611a85ffeatM04xDPrk"


def read_records():
    records = []
    with FIXTURE.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                records.append((lineno, line.rstrip("\n"),
                                json.loads(line)))
            except json.JSONDecodeError as exc:
                raise AssertionError(
                    "line %d: invalid JSON: %s" % (lineno, exc)) from exc
    return records


class FixtureHygieneTests(unittest.TestCase):
    def test_no_real_home_or_environment_paths(self):
        blob = FIXTURE.read_bytes().decode("utf-8")
        for marker in FORBIDDEN_MARKERS:
            self.assertNotIn(marker, blob,
                             "fixture leaks a captured environment path: %r"
                             % marker)

    def test_no_large_planning_diff(self):
        for lineno, line, _record in read_records():
            self.assertLessEqual(
                len(line), 2000,
                "line %d is %d chars: embedded planning content must be "
                "short synthetic values" % (lineno, len(line)))

    def test_tool_payloads_reference_synthetic_paths_only(self):
        for lineno, _line, record in read_records():
            payload = json.dumps(record.get("part", {}).get("state", {}),
                                 ensure_ascii=True)
            for marker in FORBIDDEN_MARKERS:
                self.assertNotIn(
                    marker, payload,
                    "line %d tool payload leaks environment data" % lineno)

    def test_event_structure_preserved(self):
        records = read_records()
        self.assertEqual(len(records), 12)
        counts = {}
        tokens = {"input": 0, "cache_read": 0, "cache_write": 0,
                  "output": 0, "reasoning": 0, "total": 0}
        cost = 0.0
        answers = []
        for lineno, _line, record in records:
            self.assertIn(record.get("type"),
                          ("step_start", "step_finish", "text", "tool_use"),
                          "line %d: unexpected event type" % lineno)
            counts[record["type"]] = counts.get(record["type"], 0) + 1
            self.assertIn("timestamp", record)
            self.assertEqual(record.get("sessionID"), EXPECTED_SESSION)
            part = record.get("part")
            self.assertIsInstance(part, dict)
            self.assertIn("type", part)
            if record["type"] == "text":
                answers.append(part.get("text"))
            if record["type"] == "step_finish":
                step = part.get("tokens") or {}
                cache = step.get("cache") or {}
                tokens["input"] += step.get("input", 0)
                tokens["output"] += step.get("output", 0)
                tokens["reasoning"] += step.get("reasoning", 0)
                tokens["cache_read"] += cache.get("read", 0)
                tokens["cache_write"] += cache.get("write", 0)
                tokens["total"] += step.get("total", 0)
                cost += part.get("cost") or 0.0
        self.assertEqual(counts, EXPECTED_TYPE_COUNTS)
        self.assertEqual(tokens, EXPECTED_TOKENS)
        self.assertEqual(round(cost, 6), EXPECTED_COST)
        self.assertEqual(answers, [EXPECTED_ANSWER])


if __name__ == "__main__":
    unittest.main()
