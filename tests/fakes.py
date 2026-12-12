"""Test fakes: a local DeepSeek HTTP server and a fake ``dsh`` executable."""

import json
import os
import stat
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from crewforeman_mcp import harness


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b"{}"
        try:
            request = json.loads(body.decode("utf-8"))
        except Exception:
            request = {}
        self.server.requests.append(request)
        status, payload = self.server.responder(request)
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class FakeDeepSeekServer:
    """Threaded HTTP server implementing POST /chat/completions."""

    def __init__(self, responder=None):
        self.responder = responder or self.default_response
        try:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        except PermissionError as exc:
            # Sandboxes that deny loopback binds (sandbox-exec) skip the
            # network fakes instead of erroring every consumer test.
            raise unittest.SkipTest(
                "loopback bind denied in this environment: %s" % exc)
        self.httpd.requests = []
        self.httpd.responder = self.responder
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @staticmethod
    def default_response(request):
        return 200, {
            "choices": [{"message": {"content": "Fake DeepSeek answer for: %s" % (
                (request.get("messages") or [{}])[-1].get("content", "")[:40]),
                "reasoning_content": "fake reasoning"}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30,
                      "prompt_cache_hit_tokens": 20, "prompt_cache_miss_tokens": 100},
        }

    @property
    def base_url(self):
        host, port = self.httpd.server_address[:2]
        return "http://%s:%s" % (host, port)

    @property
    def requests(self):
        return self.httpd.requests

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def write_fake_dsh(path, mode="ok"):
    """Create an executable fake Harness CLI that emits --json events."""
    content = r'''#!/usr/bin/env python3
import atexit
import hashlib
import json
import os
import sys
import time
from pathlib import Path


def _flag(name):
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
        i += 1
    return None


task = sys.argv[-1] if len(sys.argv) else ""
# I.2: honour --dir (real dsh writes into the given workspace, not cwd).
# R4A5: wrapper tests launch this fake through foreign adapters whose
# argv carries the workspace under another flag (--workspace/--cd); read
# those too so the fake never falls back to the pytest CWD (which used
# to drop deliverable.md into the checkout).
workspace = Path(_flag("--dir") or _flag("--workspace") or _flag("--cd")
                 or Path.cwd())
mode = os.environ.get("FAKE_DSH_MODE", "ok")

# I.1: append this invocation's argv (JSONL; argv[0] = launched binary).
if os.environ.get("FAKE_DSH_ARGV"):
    try:
        with open(os.environ["FAKE_DSH_ARGV"], "a", encoding="utf-8") as fh:
            fh.write(json.dumps([os.environ.get("CF_FAKE_CLI_ARGV0", sys.argv[0]), *sys.argv[1:]]) + "\n")
    except OSError:
        pass
if os.environ.get("FAKE_DSH_VENDOR_MARKER"):
    print(json.dumps({"type": "vendor", "vendor": "deepseek"}), flush=True)

# I.3: per-run varying usage (never run-invariant) + per-vendor ledger.
# Variation is active whenever a usage ledger is being consumed (the ledger
# env is set) or an explicit nonce is given; without either, the legacy
# constants stand so pinned-cost suites stay green and self-consistent.
_DSH_VARYING = bool(os.environ.get("FAKE_DSH_USAGE")
                    or os.environ.get("FAKE_DSH_USAGE_LOG")
                    or os.environ.get("FAKE_DSH_NONCE"))
_DSH_SEED = int(hashlib.sha256(
    ((os.environ.get("FAKE_DSH_NONCE") or "") + str(os.getpid())
     ).encode("utf-8")).hexdigest()[:6], 16)
_DSH_SCALE = (1 + _DSH_SEED % 7) if _DSH_VARYING else 1
DSH_USAGE = {"tokens_in": 1000 * _DSH_SCALE,
             "cache_read_tokens": 2000 * _DSH_SCALE,
             "tokens_out": 500 * _DSH_SCALE}
DSH_USAGE["estimated_cost_usd"] = round(
    (DSH_USAGE["tokens_in"] * 0.15
     + DSH_USAGE["cache_read_tokens"] * 0.003
     + DSH_USAGE["tokens_out"] * 0.60) / 1e6, 6)


def record_usage():
    record = {"vendor": "deepseek", "pid": os.getpid(),
              "tokens_in": DSH_USAGE["tokens_in"],
              "tokens_out": DSH_USAGE["tokens_out"],
              "estimated_cost_usd": DSH_USAGE["estimated_cost_usd"],
              "cost_usd": DSH_USAGE["estimated_cost_usd"],
              "ended_ms": int(time.time() * 1000)}
    line = json.dumps(record) + "\n"
    written = set()
    for name in ("FAKE_DSH_USAGE", "FAKE_DSH_USAGE_LOG"):
        target = os.environ.get(name)
        if not target or target in written:
            continue
        written.add(target)
        try:
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass


atexit.register(record_usage)

def project_key(cwd):
    # Independent port of the installed Harness projectKey, kept here so the
    # fake writes where real Harness would even if progress.py regresses.
    raw = str(cwd).encode("utf-16-le", "surrogatepass")
    readable = ""
    separator_run = False
    for index in range(0, len(raw), 2):
        code = raw[index] | (raw[index + 1] << 8)
        char = chr(code)
        if char in "/" + chr(92) + ":":
            if not separator_run:
                readable += "-"
            separator_run = True
        elif char != "~" and (char.isascii() and (char.isalnum() or char in "._-")):
            readable += char
            separator_run = False
        else:
            readable += "~%04X" % code
            separator_run = False
    return "--%s--" % ((readable.lstrip("-") or "root")[:251])

score = os.environ.get("FAKE_DSH_SCORE")
state_path = Path(os.environ.get("FAKE_DSH_STATE", str(workspace / ".fake-dsh-state.json")))
state = {}
try:
    state = json.loads(state_path.read_text(encoding="utf-8"))
except Exception:
    state = {}

def save_state():
    try:
        state_path.write_text(json.dumps(state), encoding="utf-8")
    except Exception:
        pass

def emit(payload):
    print(json.dumps(payload), flush=True)

def maybe_session_log():
    sessions = os.environ.get("FAKE_DSH_SESSIONS")
    if not sessions:
        return
    resolved = str(workspace.resolve())
    encoded = project_key(resolved)
    directory = Path(sessions) / encoded / ("session-" + str(os.getpid()))
    directory.mkdir(parents=True, exist_ok=True)
    model = os.environ.get("FAKE_DSH_MODEL", "deepseek-flash")
    lines = [{"type": "session", "version": 4, "id": "fake", "cwd": resolved}]
    lines.append({"type": "assistant/message", "seq": 1,
                  "data": {"message": {"id": "fake-message", "role": "assistant",
                                       "source": {"model": model}},
                           "usage": {"inputTokens": DSH_USAGE["tokens_in"],
                                     "cacheReadTokens": DSH_USAGE["cache_read_tokens"],
                                     "outputTokens": DSH_USAGE["tokens_out"]}}})
    (directory / "session.v4.jsonl").write_text(
        "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")

if os.environ.get("FAKE_DSH_LOG"):
    Path(os.environ["FAKE_DSH_LOG"]).write_text(task, encoding="utf-8")
# (argv capture is appended near the top of this script — I.1)

maybe_session_log()
if os.environ.get("FAKE_DSH_ENV_OUT"):
    Path(os.environ["FAKE_DSH_ENV_OUT"]).write_text(json.dumps({
        "TMPDIR": os.environ.get("TMPDIR"),
        "HOME": os.environ.get("HOME"),
    }), encoding="utf-8")
key_name = os.environ.get("FAKE_DSH_KEY_NAME")
if key_name and os.environ.get("FAKE_DSH_ENV_OUT"):
    value = os.environ.get(key_name) or ""
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12] if value else ""
    Path(os.environ["FAKE_DSH_ENV_OUT"] + ".key").write_text(json.dumps({
        "name": key_name,
        "present": bool(value),
        "sha256_12": digest,
    }), encoding="utf-8")
if task.lstrip().startswith("Reply with exactly READY"):
    emit({"type": "final", "text": "READY"})
    sys.exit(0)
emit({"type": "tool_call", "name": "bash"})
emit({"type": "tool_call", "name": "read"})
if mode == "flaky":
    state["flaky"] = int(state.get("flaky", 0)) + 1
    save_state()
    if state["flaky"] == 1:
        emit({"type": "error", "message": "fetch failed: ECONNRESET"})
        sys.exit(1)
if mode == "tick":
    sessions = os.environ.get("FAKE_DSH_SESSIONS")
    duration = float(os.environ.get("FAKE_DSH_TICK_SECONDS", "3.0"))
    interval = float(os.environ.get("FAKE_DSH_TICK_INTERVAL", "0.2"))
    child_id = os.environ.get("FAKE_DSH_CATALOG_CHILD")
    if sessions:
        resolved = str(workspace.resolve())
        encoded = project_key(resolved)
        directory = Path(sessions) / encoded / (child_id or ("session-" + str(os.getpid())))
        directory.mkdir(parents=True, exist_ok=True)
        if child_id:
            emit({"type": "subagent/catalog", "seq": 1,
                  "data": {"version": 0, "childId": child_id, "mode": "continuable"}})
        session_path = directory / "session.v4.jsonl"
        session_path.write_text(json.dumps(
            {"type": "session", "version": 4, "id": "tick", "cwd": resolved}) + "\n",
            encoding="utf-8")
        deadline = time.time() + duration
        seq = 0
        while time.time() < deadline:
            seq += 1
            with open(str(session_path), "a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    {"type": "assistant/message", "seq": seq,
                     "data": {"message": {"id": "tick-%d" % seq,
                                          "role": "assistant"}}}) + "\n")
            time.sleep(interval)
    emit({"type": "final", "text": "tick done"})
    sys.exit(0)
if mode == "catalog_sleep":
    child_id = os.environ.get("FAKE_DSH_CATALOG_CHILD", "fake-child-a")
    emit({"type": "session", "version": 4, "id": "session-fake-parent",
          "cwd": str(workspace.resolve())})
    emit({"type": "subagent/catalog", "seq": 1,
          "data": {"version": 0, "childId": child_id, "mode": "continuable"}})
    time.sleep(float(os.environ.get("FAKE_DSH_SLEEP", "3")))
    emit({"type": "final", "text": "catalog sleep done"})
    sys.exit(0)
if mode == "sleep":
    time.sleep(float(os.environ.get("FAKE_DSH_SLEEP", "3")))
    sys.exit(0)
if mode in ("linger_group", "linger_group_home"):
    # Regression for the closed-handle shutdown ordering: the direct child
    # exits immediately, but a grandchild inherits stdout and flushes one last
    # JSON event later.  On the old ordering the connector broke its post-exit
    # drain after EXIT_DRAIN_SECONDS and closed the pipe, so the late writer
    # got EPIPE and printed the dsh closed-handle complaint.
    import subprocess
    emit({"type": "session", "version": 4, "id": "linger-session",
          "cwd": str(workspace.resolve())})
    emit({"type": "tool_call", "name": "before"})
    emit({"type": "final", "text": "linger direct complete"})
    late_lines = [
        "import json, os, sys, time",
        "time.sleep(float(os.environ.get('FAKE_DSH_LINGER_SECONDS', '2.5')))",
        "if os.environ.get('FAKE_DSH_LINGER_HOME'):",
        "    home = os.environ.get('DSH_HOME')",
        "    if home:",
        "        try:",
        "            target = os.path.join(home, 'sessions', 'late-session')",
        "            os.makedirs(target, exist_ok=True)",
        "            with open(os.path.join(target, 'session.v4.jsonl'), 'a',",
        "                      encoding='utf-8') as handle:",
        "                handle.write(json.dumps({'type': 'session', 'id': 'late'}) + '\\n')",
        "        except Exception:",
        "            pass",
        "try:",
        "    print(json.dumps({'type': 'tool_call', 'name': 'late'}), flush=True)",
        "except (BrokenPipeError, OSError):",
        "    try:",
        "        sys.stderr.write('dsh: session \\\"linger\\\": flush on a closed handle\\n')",
        "        sys.stderr.flush()",
        "    except Exception:",
        "        pass",
    ]
    grandchild = subprocess.Popen([sys.executable, "-c",
                                   "\n".join(late_lines)])
    # Deliberately left running; mark the handle as reaped so this fake does
    # not emit a ResourceWarning on exit.
    grandchild.returncode = 0
    pidfile = os.environ.get("FAKE_DSH_GRANDCHILD_PID")
    if pidfile:
        Path(pidfile).write_text(str(grandchild.pid), encoding="utf-8")
    sys.exit(0)
if mode == "group_stubborn":
    # Both the direct child and its grandchild ignore SIGTERM and keep the
    # inherited stdout open: the stop path must SIGKILL the captured group and
    # return within its bounded shutdown window.
    import signal
    import subprocess
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    stubborn = ("import signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "time.sleep(30)\n")
    grandchild = subprocess.Popen([sys.executable, "-c", stubborn])
    grandchild.returncode = 0
    pidfile = os.environ.get("FAKE_DSH_GRANDCHILD_PID")
    if pidfile:
        Path(pidfile).write_text(str(grandchild.pid), encoding="utf-8")
    parent_pidfile = os.environ.get("FAKE_DSH_PARENT_PID")
    if parent_pidfile:
        Path(parent_pidfile).write_text(str(os.getpid()), encoding="utf-8")
    emit({"type": "tool_call", "name": "stubborn"})
    time.sleep(30)
    sys.exit(0)
if mode == "tree":
    import subprocess
    child = subprocess.Popen([sys.executable, "-c",
                              "import signal, time; "
                              "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                              "time.sleep(30)"])
    # The grandchild is intentionally left alive for the process-tree kill
    # test.  Mark the handle as reaped so this fake-dsh process does not emit
    # "subprocess N is still running" ResourceWarnings on exit (NB6).
    child.returncode = 0
    Path(os.environ["FAKE_DSH_CHILD_PID"]).write_text(str(child.pid), encoding="utf-8")
    emit({"type": "tool_call", "name": "bash"})
    time.sleep(30)
    sys.exit(0)
if mode == "drain":
    # A child that ignores SIGTERM and keeps writing after the connector's
    # stop reason: the stop path must keep draining stdout until it exits.
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    emit({"type": "session", "version": 4, "id": "drain-session",
          "cwd": str(workspace.resolve())})
    if os.environ.get("FAKE_DSH_CLOSED_HANDLE_STDERR"):
        sys.stderr.write('dsh: session "drain": flush on a closed handle\n')
        sys.stderr.flush()
    deadline = time.time() + float(os.environ.get("FAKE_DSH_DRAIN_SECONDS", "1.2"))
    seq = 0
    while time.time() < deadline:
        seq += 1
        emit({"type": "tool_call", "name": "bash", "seq": seq})
        time.sleep(0.1)
    emit({"type": "final", "text": "drain complete"})
    # Non-zero makes the deliberate stop observable after the drain; a zero
    # exit with a final answer is correctly relabelled a normal completion.
    sys.exit(3)
if mode == "stderr_boom":
    sys.stderr.write(os.environ.get("FAKE_DSH_STDERR_TEXT", "fatal: boom") + "\n")
    sys.stderr.flush()
    sys.exit(1)
if mode == "error":
    emit({"type": "error", "message": os.environ.get("FAKE_DSH_ERROR_MESSAGE", "fake dsh failure")})
    sys.exit(1)
if mode == "plain":
    print("plain final text", flush=True)
    sys.exit(0)

if "SCORE REPROMPT" in task:
    state["reprompt"] = int(state.get("reprompt", 0)) + 1
    save_state()
    emit({"type": "session", "version": 4, "id": "session-" + str(os.getpid()),
          "cwd": str(workspace.resolve())})
    reprompt_mode = os.environ.get("FAKE_DSH_REVIEW_REPROMPT", "ok")
    if reprompt_mode == "error":
        emit({"type": "error", "message": "fake score reprompt failure"})
        sys.exit(1)
    if reprompt_mode == "missing":
        emit({"type": "final", "text": "Score unavailable. No parsable score."})
        sys.exit(0)
    if reprompt_mode == "score_only":
        emit({"type": "final", "text": "Final quality score: 9.2/10"})
        sys.exit(0)
    emit({"type": "final", "text": "## Score\nFinal quality score: 9.2/10\n"
          "Blocking defects: 0"})
    sys.exit(0)

if "INDEPENDENT REVIEWER" in task:
    if os.environ.get("FAKE_DSH_FAIL_REVIEW"):
        emit({"type": "error", "message": os.environ.get(
            "FAKE_DSH_REVIEW_ERROR_MESSAGE", "fake reviewer failure")})
        sys.exit(1)
    raw_scores = os.environ.get("FAKE_DSH_REVIEW_SCORES", "")
    scores = [item.strip() for item in raw_scores.split(",") if item.strip()]
    index = int(state.get("review", 0))
    review_score = scores[min(index, len(scores) - 1)] if scores else os.environ.get(
        "FAKE_DSH_REVIEW_SCORE", score or "8.6")
    missing_flags = [item.strip() for item in os.environ.get(
        "FAKE_DSH_REVIEW_MISSING_SCORE", "").split(",") if item.strip()]
    score_missing = bool(missing_flags) and missing_flags[
        min(index, len(missing_flags) - 1)] == "1"
    # A complete, otherwise-unscored report that closes with a category score
    # heading: the parser must not read ``## Score (test coverage)`` as overall.
    category_score = os.environ.get("FAKE_DSH_REVIEW_CATEGORY_SCORE") == "1"
    # A complete, otherwise-unscored report whose only number is a category /
    # target / visual-impact row in a pipe table.
    table_score = os.environ.get("FAKE_DSH_REVIEW_TABLE_SCORE", "").strip()
    state["review"] = index + 1
    save_state()
    emit({"type": "session", "version": 4, "id": "session-" + str(os.getpid()),
          "cwd": str(workspace.resolve())})
    if score_missing or category_score or table_score:
        visual = os.environ.get("FAKE_DSH_REVIEW_VISUAL_IMPACT", "").strip()
        blocking_missing = os.environ.get(
            "FAKE_DSH_REVIEW_MISSING_BLOCKING", "").strip()
        extended = ""
        if visual:
            extended += "\n## Visual impact\n" + visual + "/10\n"
        report = (
            "# Independent review\n\n## Score\nPending.\n\n"
            "## Blocking defects\n" +
            ("- Blocking: fake reviewer found a missing fact in "
             "deliverable.md\n" if blocking_missing else "None\n") +
            "\n## Non-blocking defects\n"
            "- Minor: fake non-blocking typo in deliverable.md\n\n"
            "## Fix list\n" + ("1. Fix the fake blocking issue in "
                               "deliverable.md\n" if blocking_missing
                               else "None\n") + extended)
        if category_score:
            report += "\n## Score (test coverage)\n10/10\n"
        elif table_score:
            row = {
                "visual": "| Visual impact | Score: 9/10 |",
                "target": "| Target | Final quality score: 9.5/10 |",
                "test_coverage": "| Test coverage | Score | 10/10 |",
                "code_quality": "| Code quality | Score: 9.0/10 |",
            }[table_score]
            report += "\n## Score details\n\n" + row + "\n"
        (workspace / "REVIEW.md").write_text(report, encoding="utf-8")
        emit({"type": "final", "text": "REVIEW.md written. Score unavailable."})
        sys.exit(0)
    raw_blocking = os.environ.get("FAKE_DSH_REVIEW_BLOCKING", "")
    blockings = [item.strip() for item in raw_blocking.split(",") if item.strip()]
    if blockings:
        blocking = int(blockings[min(index, len(blockings) - 1)])
    else:
        blocking = 0 if float(review_score) >= 8.5 else 1
    defects = ""
    if blocking:
        defects = "- Blocking: fake reviewer found a missing fact in deliverable.md\n"
    follow_raw = os.environ.get("FAKE_DSH_REVIEW_FOLLOW_UPS", "")
    follow_items = [item.strip() for item in follow_raw.split("|") if item.strip()]
    follow_block = ""
    if follow_items:
        follow_block = ("\n## Follow-ups (pre-existing, non-blocking)\n"
                        + "\n".join("- " + item for item in follow_items) + "\n")
    report = (
        "# Independent review\n\n## Score\nFinal quality score: " + review_score + "/10\n\n"
        "## Blocking defects\n" + (defects or "None\n") +
        "\n## Non-blocking defects\nNone\n" + follow_block + "\n## Fix list\n" +
        ("1. Fix the fake blocking issue in deliverable.md\n" if blocking else "None\n"))
    if os.environ.get("FAKE_DSH_REVIEW_READONLY"):
        # A read-only reviewer cannot write REVIEW.md, so its complete final
        # answer is the report the connector has to persist itself.  This
        # exercises the flow where the same text reaches parse_review twice.
        emit({"type": "final", "text": report})
    else:
        (workspace / "REVIEW.md").write_text(report, encoding="utf-8")
        emit({"type": "final", "text": "REVIEW.md written. Final quality score: " + review_score +
              "/10. Blocking defects: " + str(blocking)})
    sys.exit(0)

if "REVISION agent" in task:
    state["revision"] = int(state.get("revision", 0)) + 1
    save_state()
    (workspace / "deliverable.md").write_text("# Fake deliverable revised\n", encoding="utf-8")
    (workspace / "QUALITY_REPORT.md").write_text(
        "# Quality report\n\n- revised: yes\n- Final quality score: 8.0/10\n",
        encoding="utf-8")
    emit({"type": "final", "text": "Revision applied. Final quality score: 8.0/10"})
    sys.exit(0)

def _slice_file_names(task_text):
    names = []
    for line in (task_text or "").splitlines():
        if "WRITE_FILE:" in line:
            tail = line.split("WRITE_FILE:", 1)[1]
        else:
            idx = line.find("writes:")
            if idx < 0:
                continue
            tail = line[idx + len("writes:"):].replace(")", " ")
        for piece in tail.split(","):
            name = piece.strip().strip("`'\"")
            if not name or " " in name or name.startswith("-"):
                continue
            if ".." in name or name.startswith("/") or name.startswith("\\"):
                continue
            if name not in names:
                names.append(name)
    return names


def _record_write(path):
    ledger = os.environ.get("FAKE_DSH_WRITES")
    if not ledger:
        return
    try:
        with open(ledger, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"vendor": "deepseek", "pid": os.getpid(),
                                 "path": str(path)}) + "\n")
    except OSError:
        pass


# I.2: write this worker's slice files (task/slices, disjoint write sets)
# into --dir; the generic deliverable is only the fallback when the task
# names no files, so existing whole-task tests keep their deliverable.md.
workspace.mkdir(parents=True, exist_ok=True)
_slice_names = _slice_file_names(task)
for _name in _slice_names:
    _target = workspace / _name
    try:
        _target.parent.mkdir(parents=True, exist_ok=True)
        _target.write_text("# fake dsh slice %s\n" % _name, encoding="utf-8")
        _record_write(_target)
    except OSError:
        pass
if not _slice_names:
    _target = workspace / "deliverable.md"
    _target.write_text("# Fake deliverable\n", encoding="utf-8")
    _record_write(_target)
if score:
    (workspace / "QUALITY_REPORT.md").write_text(
        "# Quality report\n\n- checklist: ok\n- Final quality score: " + score + "/10\n",
        encoding="utf-8")
emit({"type": "final", "text": "Deliverable written. Final quality score: " + (score or "8.6") + "/10"})
sys.exit(int(os.environ.get("FAKE_DSH_EXIT", "0")))
'''
    path = Path(path)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if os.name == "nt":
        # Windows CreateProcess cannot run a shebang script; compile the
        # test-only launcher and return it.  A missing compiler is fatal.
        try:
            from . import build_fake_dsh
        except ImportError:  # tests run as top-level modules
            import build_fake_dsh
        return build_fake_dsh.build_launcher(path)
    return path


def write_session_log(sessions_dir, workspace, entries=None, model="deepseek-flash",
                      filename="session.v4.jsonl"):
    """Write a plain (uncompressed) session log for cost-parser tests."""
    entries = entries or [
        {"input": 1000, "cache": 2000, "output": 500},
    ]
    encoded = harness.encode_workspace(workspace)
    directory = Path(sessions_dir) / encoded / "session-test"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    lines = [{"type": "session", "version": 4, "id": "test", "cwd": str(Path(workspace).resolve())}]
    for index, entry in enumerate(entries):
        usage = {"inputTokens": entry["input"], "cacheReadTokens": entry["cache"],
                 "outputTokens": entry["output"], "cacheWriteTokens": 0}
        event = {"type": "assistant/message", "seq": index,
                 "data": {"message": {"id": "message-%d" % index, "role": "assistant",
                                      "source": {"model": entry.get("model", model)}},
                          "usage": usage}}
        lines.append(event)
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


def base_env(root, fake_dsh=None, sessions=None, base_url=None):
    root = Path(root)
    env = {
        "DEEPSEEK_MCP_CONFIG": str(root / "config.json"),
        "DEEPSEEK_MCP_LOG_DIR": str(root / "runs"),
        "DEEPSEEK_MCP_JOBS_DIR": str(root / "jobs"),
        "DEEPSEEK_MCP_PID_FILE": str(root / "keep_awake.pid"),
        "DSH_SKILLS_DIR": str(root / "skills"),
        "DSH_WORKSPACE": str(root / "harness-workspace"),
        "DSH_SESSIONS_DIR": str(sessions or (root / "sessions")),
        "DSH_STATE_DIR": str(root / "state"),
        "FAKE_DSH_STATE": str(root / "fake-dsh-state.json"),
        "DEEPSEEK_API_KEY": "test-key-not-real",
        "DEEPSEEK_NO_CAFFEINATE": "1",
        # Tests must never launch a real browser; visual tests opt in with a
        # fake chrome binary and DSH_RENDER_PROBE=1.
        "DSH_RENDER_PROBE": "0",
        # P3-2: existing suites are not charged/perturbed by the reviewer
        # pre-flight; tests that exercise it opt in explicitly.
        "DSH_REVIEW_PREFLIGHT": "0",
        # The fake reviewer wrapper is a cross-vendor candidate; a real
        # dsh-reviewer-kimi.sh is inferred from its basename instead.
        "DSH_REVIEWER_VENDOR": "Kimi (Moonshot)",
        # The fake DSH writes session/marker files outside its workspace.  The
        # unit suite is not a sandbox test, so keep the OS wrapper off here as
        # well as in tests/__init__.py; sandbox tests opt in explicitly.
        "DSH_OS_SANDBOX": "0",
        # 3.15.1 fake-realism knobs (W1-B/W1-D): default off ("") so no
        # ambient value leaks in; tests opt in by setting a path/flag.
        "FAKE_DSH_USAGE": "",
        "FAKE_DSH_USAGE_LOG": "",
        "FAKE_DSH_VENDOR_MARKER": "",
        "FAKE_DSH_NONCE": "",
        "FAKE_DSH_WRITES": "",
    }
    if fake_dsh:
        env["DSH_BIN"] = str(fake_dsh)
    if base_url:
        env["DEEPSEEK_BASE_URL"] = base_url
    return env


def write_fake_script(path, body):
    """Write a Python helper script and make it runnable on this host.

    On POSIX the script is executed through its shebang.  Windows
    ``CreateProcess`` cannot run a shebang script, so compile the same
    test-only launcher used for the fake ``dsh`` and return the ``.exe`` path.
    Callers must use the returned path, not the script path, as ``DSH_BIN`` or
    ``DSH_CHROME_BIN``.
    """
    path = Path(path)
    if os.name == "nt":
        # MSVCRT os.execv does not quote argv: a multi-line task arrives split
        # into words.  Replace it in the child wrapper with subprocess.run,
        # which builds a correctly quoted command line, so fake wrappers that
        # branch on the task text see the same arguments on Windows.
        body = (
            "import os as _cf_os, subprocess as _cf_subprocess, "
            "sys as _cf_sys\n"
            "def _cf_execv(_path, _args):\n"
            "    _cf_sys.exit(_cf_subprocess.run("
            "[_path] + list(_args[1:])).returncode)\n"
            "_cf_os.execv = _cf_execv\n"
        ) + body
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if os.name == "nt":
        try:
            from . import build_fake_dsh
        except ImportError:  # tests run as top-level modules
            import build_fake_dsh
        return build_fake_dsh.build_launcher(path)
    return path


def write_fake_chrome(path):
    """Create an executable fake Chrome for render-probe tests only."""
    content = '''#!/usr/bin/env python3
import os
import sys
import time

args = sys.argv[1:]
log = os.environ.get("FAKE_CHROME_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(" ".join(args) + "\\n")
if "--version" in args:
    print("Fake Chrome 123.0")
    sys.exit(0)
if "--dump-dom" in args:
    if os.environ.get("FAKE_CHROME_SLEEP"):
        time.sleep(float(os.environ["FAKE_CHROME_SLEEP"]))
    print("<html><body>ok</body></html>")
    sys.exit(0)
sys.exit(2)
'''
    return write_fake_script(path, content)
