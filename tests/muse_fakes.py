"""Test fakes: a fake ``muse`` executable emitting fixture-shaped JSONL.

This module owns the fake ``muse`` programs used by the Muse worker tests --
tests never run the real ``muse`` or touch the network.  The fake honours
the CLI contract produced by ``muse_worker.build_argv`` and verified
against the real Muse Code 1.4.24 CLI::

    muse exec --json --workspace <dir> --model <id> [--prompt-file F | <task>]
        [--reasoning-effort E] [--session-id UUID] [--max-model-steps N]
        [--approval-mode M] [--permission-profile ID]
        [--disable-write] [--disable-shell] [--trust-workspace]
    muse resume <session-ref>
    muse exec --list-models
    muse sessions --json
    muse --version

Like the real CLI, a ``--max-model-steps`` value that is not a
positive integer is rejected on stderr with exit 2.

Event stream (JSONL envelopes on stdout) matches the real 1.4.24 shape
recorded in ``tests/fixtures/muse/muse-1.4.24-exec.jsonl``
(sanitized): envelope ``{schema_version, id, stream{kind,id},
sequence, recorded_at(us), record_type, payload_type, payload}`` with
``run.model.configured`` (provider ``meta``), ``tool.result``,
``run.output.delta``, ``run.usage`` (``models[]`` with
``input_tokens``/``cached_tokens``/``output_tokens``/``reasoning_tokens``)
and ``run.terminal.completed``.  The final answer text is the terminal
``text`` (``"READY"`` for the READY probe task, ``"Fake muse final
answer: done."`` otherwise); usage rows carry the fixture's own token
numbers.

Stopped-session continuation replays the captured real lifecycle in
``tests/fixtures/muse/muse-1.4.24-stopped-continue.jsonl`` (sanitized
real ``muse exec --session-id <stopped>`` run, Muse Code 1.4.24): the
same session stream id is kept and the first envelope carries
``sequence`` 2, not 1 (a fresh session starts at 1).  An id absent from
``FAKE_MUSE_STOPPED_SESSIONS`` starts a fresh stream under the
requested id beginning at ``sequence`` 1 -- the real CLI adopts an
unknown ``--session-id`` instead of failing.  ``muse resume <ref>``
always fails headless (exit 1, ``Failed to initialize input reader``),
like the real 1.4.24 CLI: ``resume`` opens the interactive session and
never succeeds without a terminal, so it is not a headless existence
probe.

Modes (``write_fake_muse(path, mode=...)``, overridable with env
``FAKE_MUSE_MODE`` when non-empty):

- ``success``     replays the ok stream; exit 0.
- ``error``       one stderr line + exit 1 (no JSONL).
- ``quota``       balance/quota stderr text; exit 1.
- ``billing``     Meta HTTP 402 billing verification error; exit 1.
- ``free-tier-429`` OpenRouter ``free-models-per-day`` HTTP 429 text with
                  ``limit_source openrouter_free_tier_daily`` and an
                  ``X-Rate-Limit-Reset`` header line; exit 1.
- ``usage-error`` CLI usage error (``--max-model-steps must be greater
                  than 0`` + usage line on stderr); exit 2, like the
                  real CLI.
- ``tree``        spawns a detached setsid grandchild (ignores SIGTERM,
                  sleeps) that outlives this fake, writes its pid to the
                  pidfile, then replays the ok stream with a long sleep so
                  cancel can tree-kill it; exit 0 on full sleep.
- ``slow``        sleeps FAKE_MUSE_SLEEP seconds (default 3) emitting
                  periodic delta events, then finishes; exit 0.
- ``write-attempt`` tries to write ``review-write.txt`` into the
                  workspace like an unrestrained reviewer would: with
                  ``--disable-write`` the write is denied (a refused tool
                  result, no file, exit 0); without it the file is
                  created.  Proves reviewer argv enforcement.

Environment (see :func:`base_env`): ``FAKE_MUSE_MODE``, ``FAKE_MUSE_SLEEP``,
``FAKE_MUSE_ARGV`` (argv capture, JSONL append), ``FAKE_MUSE_USAGE``
(JSONL tokens/cost), ``FAKE_MUSE_GRANDCHILD_PIDFILE`` (tree grandchild pid),
``FAKE_MUSE_KNOWN_SESSIONS`` (comma-separated running session ids for
``muse sessions --json``), ``FAKE_MUSE_STOPPED_SESSIONS``
(comma-separated ids with a prior completed transcript, absent from
``sessions --json``: ``exec --session-id`` on one replays the
continuation numbering from
``tests/fixtures/muse/muse-1.4.24-stopped-continue.jsonl``).

The fake is a plain Python script; on Windows the returned path is the
compiled launcher from ``tests.build_fake_mimo`` so it is directly usable
as ``MUSE_BIN``.
"""

import os
import stat
from pathlib import Path

# Modes honoured by the fake; anything else falls back to ``success``.
MODES = ("success", "error", "quota", "billing", "free-tier-429", "usage-error",
         "tree", "slow", "write-attempt")

FINAL_ANSWER = "Fake muse final answer: done."

_FAKE_MUSE_BODY = r'''#!/usr/bin/env python3
"""Fake muse CLI for the CrewForeman test suite (1.4.24 JSONL envelopes)."""
import json
import os
import sys
import time
from pathlib import Path

DEFAULT_MODE = __DEFAULT_MODE__

FINAL_ANSWER = "Fake muse final answer: done."

VALUE_FLAGS = {
    "--workspace": "workspace", "--model": "model",
    "--prompt-file": "prompt_file", "--reasoning-effort": "reasoning_effort",
    "--session-id": "session", "--max-model-steps": "max_model_steps",
    "--approval-mode": "approval_mode",
    "--permission-profile": "permission_profile",
}
BOOL_FLAGS = {"--disable-write": "disable_write",
              "--disable-shell": "disable_shell",
              "--trust-workspace": "trust_workspace",
              "--json": "json"}


def parse_cli(argv):
    opts = {"subcommand": None, "task": None, "workspace": None,
            "model": None, "prompt_file": None, "reasoning_effort": None,
            "session": None, "max_model_steps": None, "approval_mode": None,
            "permission_profile": None, "disable_write": False,
            "disable_shell": False, "trust_workspace": False,
            "list_models": False, "json": False}
    positionals = []
    args = list(argv[1:])
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--list-models":
            opts["list_models"] = True
            index += 1
            continue
        if arg in BOOL_FLAGS:
            opts[BOOL_FLAGS[arg]] = True
            index += 1
            continue
        name, value = arg, None
        if arg.startswith("-") and "=" in arg:
            name, value = arg.split("=", 1)
        if name in VALUE_FLAGS:
            if value is None:
                index += 1
                value = args[index] if index < len(args) else ""
            opts[VALUE_FLAGS[name]] = value
            index += 1
            continue
        if not arg.startswith("-"):
            positionals.append(arg)
        index += 1
    if positionals:
        if positionals[0] in ("exec", "resume", "session"):
            opts["subcommand"] = positionals[0]
            rest = positionals[1:]
            if rest and rest[0] not in ("list",):
                if not rest[0].startswith("-"):
                    opts["task"] = rest[0]
        else:
            opts["task"] = positionals[0]
    return opts


def record_argv():
    target = os.environ.get("FAKE_MUSE_ARGV")
    if not target:
        return
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(json.dumps([os.environ.get("CF_FAKE_CLI_ARGV0", sys.argv[0]), *sys.argv[1:]]) + "\n")
    except OSError:
        pass


USAGE = {"tokens_in": 64576, "cached_tokens": 0, "tokens_out": 290,
         "reasoning_tokens": 201}
USAGE["estimated_cost_usd"] = 0.000132


_RECORD_USAGE = [True]


def record_usage():
    if not _RECORD_USAGE[0]:
        return
    record = {"vendor": "muse", "pid": os.getpid(),
              "tokens_in": USAGE["tokens_in"],
              "tokens_out": USAGE["tokens_out"],
              "estimated_cost_usd": USAGE["estimated_cost_usd"],
              "cost_usd": USAGE["estimated_cost_usd"],
              "ended_ms": int(time.time() * 1000)}
    line = json.dumps(record) + "\n"
    target = os.environ.get("FAKE_MUSE_USAGE")
    if not target:
        return
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


_SEQ = [0]
_SESSION = "ses_fake_muse"


def _seq():
    _SEQ[0] += 1
    return _SEQ[0]


def _stopped_sessions():
    return {item for item in
            (os.environ.get("FAKE_MUSE_STOPPED_SESSIONS") or "").split(",")
            if item}


def _reset_seq_for_session(opts):
    # Real 1.4.24 numbering (see
    # tests/fixtures/muse/muse-1.4.24-stopped-continue.jsonl): a fresh
    # session's first envelope carries sequence 1; continuing a stopped
    # session reuses the same stream id and the first envelope carries
    # sequence 2.  An unknown --session-id is adopted fresh (real CLI
    # exits 0), so only ids with a prior transcript continue.
    if (opts or {}).get("session") and opts["session"] in _stopped_sessions():
        _SEQ[0] = 1
    else:
        _SEQ[0] = 0


def envelope(payload_type, payload, record_type="event"):
    return {"schema_version": 1,
            "id": "01a1fbbb-fake-%06d" % _seq(),
            "stream": {"kind": "session", "id": _SESSION},
            "sequence": _SEQ[0],
            "recorded_at": 1795224745000000 + _SEQ[0],
            "record_type": record_type,
            "durability": "durable" if record_type == "event" else "ephemeral",
            "causation_id": "cmd-fake",
            "payload_type": payload_type,
            "payload_schema_version": 1,
            "payload": payload}


def emit(payload_type, payload, record_type="event"):
    try:
        print(json.dumps(envelope(payload_type, payload, record_type)),
              flush=True)
    except (BrokenPipeError, OSError):
        sys.exit(0)


def run_ok(opts):
    _reset_seq_for_session(opts)
    global _SESSION
    if opts.get("session"):
        _SESSION = opts["session"]
    model = opts.get("model") or "muse-spark-1.3"
    task = opts.get("task") or ""
    if opts.get("prompt_file"):
        try:
            task = Path(opts["prompt_file"]).read_text(encoding="utf-8")
        except OSError:
            pass
    if "CONCURRENCY_PROBE" in task:
        _RECORD_USAGE[0] = False
        import re as _re
        if os.environ.get("FAKE_MUSE_PROBE_FAIL"):
            sys.stderr.write("muse: error: concurrency probe failed\n")
            sys.stderr.flush()
            sys.exit(1)
        m = _re.search(r"Start\s+(\d+)\s+trivial\s+sub-agents", task)
        n_req = int(m.group(1)) if m else 4
        try:
            cap = int(os.environ.get("FAKE_MUSE_CONCURRENCY_CAP") or 16)
        except ValueError:
            cap = 16
        emit("run.model.configured",
             {"kind": "run_model_configured", "provider_id": "meta",
              "model_id": model, "display_label": model})
        emit("run.lifecycle.started",
             {"kind": "run_started", "prompt": task[:120]})
        actual = min(n_req, cap)
        for i in range(1, actual + 1):
            tid = "probe-subagent-%d" % i
            emit("task.stream.linked",
                 {"kind": "task_stream_linked", "task_id": tid})
            emit("task.lifecycle.started",
                 {"kind": "task_lifecycle", "task_id": tid,
                  "event": {"kind": "started", "task_id": tid,
                            "task_kind": "agent.subagent",
                            "operation": "subagent.spawn"}})
        if n_req > cap:
            refused_tid = "probe-subagent-%d" % (cap + 1)
            emit("task.lifecycle.rejected",
                 {"kind": "task_lifecycle", "task_id": refused_tid,
                  "event": {"kind": "rejected", "task_id": refused_tid,
                            "task_kind": "agent.subagent",
                            "operation": "subagent.spawn",
                            "message": ("max concurrent sub-agent limit "
                                        "reached (%d/%d)" % (cap, n_req))}})
        for i in range(1, actual + 1):
            tid = "probe-subagent-%d" % i
            emit("task.lifecycle.completed",
                 {"kind": "task_lifecycle", "task_id": tid,
                  "event": {"kind": "completed", "task_id": tid}})
        emit("run.output.delta",
             {"kind": "run_output_delta", "text": "READY"},
             record_type="status")
        emit("run.usage",
             {"kind": "run_usage",
              "models": [{"model": model, "input_tokens": 100,
                          "cached_tokens": 0, "output_tokens": 10,
                          "reasoning_tokens": 0, "calls": 1}]},
             record_type="status")
        emit("run.terminal.completed",
             {"kind": "run_terminal", "terminal": "completed",
              "text": "READY", "reason": None})
        return
    emit("run.model.configured",
         {"kind": "run_model_configured", "provider_id": "meta",
          "model_id": model, "display_label": model})
    emit("run.lifecycle.started",
         {"kind": "run_started", "prompt": task[:120]})
    emit("task.stream.linked",
         {"kind": "task_stream_linked", "task_id": "task-fake-1"})
    emit("task.lifecycle.completed",
         {"kind": "task_lifecycle",
          "event": {"kind": "completed", "task_id": "task-fake-1"}})
    emit("tool.result",
         {"kind": "tool_result", "call_id": "call_fake_1",
          "text": "wrote 2 bytes to ok.txt"})
    answer = ("READY" if task.lstrip().startswith("Reply with exactly READY")
              else FINAL_ANSWER)
    emit("run.output.delta", {"kind": "run_output_delta", "text": answer},
         record_type="status")
    emit("run.usage",
         {"kind": "run_usage",
          "models": [{"model": model,
                      "input_tokens": USAGE["tokens_in"],
                      "cached_tokens": USAGE["cached_tokens"],
                      "output_tokens": USAGE["tokens_out"],
                      "reasoning_tokens": USAGE["reasoning_tokens"],
                      "calls": 2}]},
         record_type="status")
    emit("run.terminal.completed",
         {"kind": "run_terminal", "terminal": "completed", "text": answer,
          "reason": None})


def run_slow(opts):
    _reset_seq_for_session(opts)
    global _SESSION
    if opts.get("session"):
        _SESSION = opts["session"]
    duration = 3.0
    raw = os.environ.get("FAKE_MUSE_SLEEP")
    if raw:
        try:
            duration = float(raw)
        except ValueError:
            duration = 3.0
    model = opts.get("model") or "muse-spark-1.3"
    emit("run.model.configured",
         {"kind": "run_model_configured", "provider_id": "meta",
          "model_id": model, "display_label": model})
    deadline = time.time() + duration
    seq = 0
    while time.time() < deadline:
        seq += 1
        emit("run.output.delta",
             {"kind": "run_output_delta",
              "text": "still working (%d) " % seq},
             record_type="status")
        time.sleep(0.2)
    # Finish with the normal terminal events (no usage row on slow mode).
    emit("run.terminal.completed",
         {"kind": "run_terminal", "terminal": "completed",
          "text": FINAL_ANSWER, "reason": None})


def run_write_attempt(opts):
    _reset_seq_for_session(opts)
    # A reviewer that tries to write: the real CLI with --disable-write
    # refuses the tool call and no file appears; without the flag the
    # write lands in the workspace.
    model = opts.get("model") or "muse-spark-1.3"
    emit("run.model.configured",
         {"kind": "run_model_configured", "provider_id": "meta",
          "model_id": model, "display_label": model})
    target = Path(opts["workspace"] or os.getcwd()) / "review-write.txt"
    if opts.get("disable_write"):
        emit("tool.result",
             {"kind": "tool_result", "call_id": "call_write_1",
              "text": "denied: write blocked by --disable-write "
                      "(read-only reviewer)"})
        emit("run.terminal.completed",
             {"kind": "run_terminal", "terminal": "completed",
              "text": "Review complete: file write refused (read-only).",
              "reason": None})
        return
    try:
        target.write_text("reviewer wrote this\n", encoding="utf-8")
        text = "wrote %d bytes to review-write.txt" % target.stat().st_size
    except OSError as exc:
        text = "write failed: %s" % exc
    emit("tool.result",
         {"kind": "tool_result", "call_id": "call_write_1", "text": text})
    emit("run.terminal.completed",
         {"kind": "run_terminal", "terminal": "completed",
          "text": FINAL_ANSWER, "reason": None})


def spawn_tree_grandchild(opts):
    import subprocess
    stubborn = (
        "import os, signal, time\n"
        "try:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    os.setsid()\n"
        "except Exception:\n"
        "    pass\n"
        "time.sleep(120)\n"
    )
    kwargs = {"start_new_session": True} if os.name != "nt" else {}
    grandchild = subprocess.Popen([sys.executable, "-c", stubborn],
                                  stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, **kwargs)
    grandchild.returncode = 0
    paths = [p for p in (os.environ.get("FAKE_MUSE_GRANDCHILD_PIDFILE"),
                         os.environ.get("FAKE_MUSE_GRANDCHILD_PID")) if p]
    if not paths:
        paths = [str(Path(opts["workspace"] or os.getcwd())
                     / "grandchild.pid")]
    for path in paths:
        try:
            Path(path).write_text(str(grandchild.pid), encoding="utf-8")
        except OSError:
            pass
    return grandchild


def run_tree(opts):
    _reset_seq_for_session(opts)
    spawn_tree_grandchild(opts)
    duration = 30.0
    raw = os.environ.get("FAKE_MUSE_SLEEP")
    if raw:
        try:
            duration = float(raw)
        except ValueError:
            duration = 30.0
    # Emit one envelope then sleep so cancel lands mid-run.
    model = opts.get("model") or "muse-spark-1.3"
    emit("run.model.configured",
         {"kind": "run_model_configured", "provider_id": "meta",
          "model_id": model, "display_label": model})
    time.sleep(duration)
    run_ok(opts)
    sys.exit(0)


def maybe_session_record(opts):
    sessions = os.environ.get("FAKE_MUSE_SESSIONS")
    if not sessions:
        return
    sid = opts.get("session") or ("fake-session-" + str(os.getpid()))
    directory = Path(sessions)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        workspace = str(Path(opts["workspace"]
                             or os.getcwd()).resolve())
        (directory / ("session-" + str(os.getpid()) + ".json")).write_text(
            json.dumps({"session": sid, "cwd": workspace,
                        "model": opts.get("model") or "",
                        "task": opts.get("task") or ""}),
            encoding="utf-8")
    except OSError:
        pass


def main():
    opts = parse_cli(sys.argv)
    record_argv()
    if len(sys.argv) > 1 and sys.argv[1] == "--version":
        _RECORD_USAGE[0] = False
        print("muse 1.4.24", flush=True)
        sys.exit(0)
    # `muse sessions --json`: registry for resume validation.  Real shape
    # (verified): {"sessions": [{sessionId, name, ...}]}.
    if len(sys.argv) > 1 and sys.argv[1] == "sessions":
        _RECORD_USAGE[0] = False
        known = [item for item in
                 (os.environ.get("FAKE_MUSE_KNOWN_SESSIONS") or "").split(",")
                 if item]
        print(json.dumps({"sessions": [
            {"sessionId": item, "name": item} for item in known]}),
            flush=True)
        sys.exit(0)
    # The real CLI has no `session list` spelling (`sessions`, plural,
    # lists the registry): reject the singular form like the real CLI so
    # tests catch callers that still use the old spelling.
    if len(sys.argv) > 1 and sys.argv[1] == "session":
        _RECORD_USAGE[0] = False
        sys.stderr.write(
            "usage: muse [COMMAND] ...\n"
            "muse: error: unsupported command 'session list' "
            "(run `muse sessions --json` for options)\n")
        sys.stderr.flush()
        sys.exit(2)
    # `muse resume <ref>`: always fails headless, like the real 1.4.24
    # CLI.  Verified against the installed binary: `resume` opens the
    # interactive session, so without a terminal it exits 1 -- with the
    # trust error when the workspace decision is undecided, otherwise
    # `Failed to initialize input reader`.  It is therefore not a
    # headless existence probe; the worker must not gate continuation on
    # it.  The ref is positional
    # (verified: `muse resume --help` shows `muse resume <session-ref>`).
    if opts.get("subcommand") == "resume":
        _RECORD_USAGE[0] = False
        sys.stderr.write("Failed to initialize input reader\n")
        sys.stderr.flush()
        sys.exit(1)
    # `muse exec --list-models`.
    if opts.get("list_models") or "--list-models" in sys.argv:
        _RECORD_USAGE[0] = False
        for name in ("muse-wonder-1.0", "muse-ember-1.0",
                     "muse-spark-1.3", "muse-spark-1.3-contributor",
                     "muse-spark-1.2", "muse-spark-1.2-contributor"):
            print(name, flush=True)
        sys.exit(0)
    mode = os.environ.get("FAKE_MUSE_MODE") or DEFAULT_MODE
    # Like the real CLI (1.4.24), a step cap that is not a positive
    # integer is rejected with exit 2 before anything runs.
    steps = opts.get("max_model_steps")
    if steps is not None:
        try:
            steps_ok = int(str(steps).strip(), 10) > 0
        except (TypeError, ValueError):
            steps_ok = False
        if not steps_ok:
            sys.stderr.write(
                "--max-model-steps must be greater than 0\n"
                "usage: muse exec [OPTIONS] [PROMPT] "
                "(run `muse exec --help` for options)\n")
            sys.stderr.flush()
            sys.exit(2)
    if mode == "silent":
        time.sleep(300)
        sys.exit(0)
    if mode == "usage-error":
        sys.stderr.write(
            "--max-model-steps must be greater than 0\n"
            "usage: muse exec [OPTIONS] [PROMPT] "
            "(run `muse exec --help` for options)\n")
        sys.stderr.flush()
        sys.exit(2)
    if mode == "error":
        sys.stderr.write("muse: error: fake muse failure\n")
        sys.stderr.flush()
        sys.exit(1)
    if mode == "quota":
        sys.stderr.write(
            "muse: error: Insufficient account balance: top up at "
            "https://platform.example.com (Account Balance), then resume\n")
        sys.stderr.flush()
        sys.exit(1)
    if mode == "billing":
        sys.stderr.write(
            "muse: error: 402 Billing verification failed (billing_error)\n")
        sys.stderr.flush()
        sys.exit(1)
    if mode == "free-tier-429":
        sys.stderr.write(
            "muse: error: HTTP 429 free-models-per-day limit: "
            "limit_source openrouter_free_tier_daily "
            "X-Rate-Limit-Reset: 2026-11-21T00:00:00Z\n")
        sys.stderr.flush()
        sys.exit(1)
    maybe_session_record(opts)
    if mode == "write-attempt":
        run_write_attempt(opts)
        sys.exit(0)
    if mode == "slow":
        run_slow(opts)
        sys.exit(0)
    if mode == "tree" or "--tree" in sys.argv:
        run_tree(opts)
    run_ok(opts)
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except (BrokenPipeError, KeyboardInterrupt):
        sys.exit(0)
    finally:
        try:
            record_usage()
        except Exception:
            pass
'''


def write_fake_muse(path, mode="success"):
    """Create an executable fake ``muse`` CLI emitting 1.4.24 JSONL events.

    Returns the path to set as ``MUSE_BIN``.  On Windows CreateProcess
    cannot run a shebang script, so the compiled test-only launcher is
    returned instead (a missing compiler is fatal).  *mode* is the default
    behaviour; a non-empty ``FAKE_MUSE_MODE`` environment value overrides
    it at run time.
    """
    content = _FAKE_MUSE_BODY.replace("__DEFAULT_MODE__", repr(mode))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if os.name == "nt":
        # Windows CreateProcess cannot execute a shebang script; compile
        # the test-only launcher and return it.  A missing compiler is
        # fatal.
        try:
            from . import build_fake_mimo
        except ImportError:  # tests run as top-level modules
            import build_fake_mimo
        return build_fake_mimo.build_launcher(path)
    return path


def base_env(root, fake_muse=None, **extra):
    """Environment for running the fake ``muse`` under an isolated temp *root*.

    Mirrors the keys of :func:`tests.mimo_fakes.base_env` for the shared
    harness dirs, plus the Muse knobs: ``MUSE_BIN``, ``FAKE_MUSE_ARGV``,
    ``FAKE_MUSE_MODE``, ``FAKE_MUSE_SLEEP``, ``FAKE_MUSE_SESSIONS``,
    ``FAKE_MUSE_USAGE``, ``FAKE_MUSE_GRANDCHILD_PIDFILE``,
    ``FAKE_MUSE_KNOWN_SESSIONS``, ``FAKE_MUSE_STOPPED_SESSIONS``.
    ``FAKE_MUSE_MODE`` is set to ``""``
    meaning "defer to the mode baked into the fake by
    ``write_fake_muse``"; pass e.g. ``FAKE_MUSE_MODE="slow"`` to override.
    *extra* keys update the returned dict.
    """
    root = Path(root)
    env = {
        "DEEPSEEK_MCP_CONFIG": str(root / "config.json"),
        "DEEPSEEK_MCP_LOG_DIR": str(root / "runs"),
        "DEEPSEEK_MCP_JOBS_DIR": str(root / "jobs"),
        "DEEPSEEK_MCP_PID_FILE": str(root / "keep_awake.pid"),
        "DSH_SKILLS_DIR": str(root / "skills"),
        "DSH_WORKSPACE": str(root / "harness-workspace"),
        "DSH_SESSIONS_DIR": str(root / "sessions"),
        "DSH_STATE_DIR": str(root / "state"),
        "DEEPSEEK_API_KEY": "test-key-not-real",
        "DEEPSEEK_NO_CAFFEINATE": "1",
        # Tests must never launch a real browser.
        "DSH_RENDER_PROBE": "0",
        # The reviewer pre-flight is exercised only by tests that opt in.
        "DSH_REVIEW_PREFLIGHT": "0",
        "DSH_OS_SANDBOX": "0",
        "MUSE_BIN": str(fake_muse) if fake_muse else "muse",
        "FAKE_MUSE_ARGV": str(root / "fake-muse-argv.json"),
        # "" defers to the mode baked by write_fake_muse; non-empty
        # overrides.
        "FAKE_MUSE_MODE": "",
        "FAKE_MUSE_SLEEP": "3",
        "FAKE_MUSE_SESSIONS": str(root / "fake-muse-sessions"),
        "FAKE_MUSE_USAGE": str(root / "fake-muse-usage.jsonl"),
        # 3.15.1 fake knobs: default off ("") so no ambient value leaks in;
        # tests opt in by setting a path/flag.
        "FAKE_MUSE_GRANDCHILD_PIDFILE": "",
        "FAKE_MUSE_GRANDCHILD_PID": "",
        "FAKE_MUSE_KNOWN_SESSIONS": "",
        "FAKE_MUSE_STOPPED_SESSIONS": "",
    }
    env.update(extra)
    return env
