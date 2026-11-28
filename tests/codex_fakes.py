"""Fake ``codex`` CLI for tests.

Replays the real ``codex exec --json`` event shapes recorded in
``real-fixtures-codex-0.171.0-exec.jsonl`` (thread.started / turn.started /
item.started / item.completed / turn.completed with usage tokens).
Workspace paths use ``/srv`` (never personal paths).

The fake enforces the two real codex-cli 0.171.0 behaviours the worker
depends on: it fails outside a git checkout unless argv carries
``--skip-git-repo-check`` (walk-up ``.git`` lookup, like the real check),
and it blocks reading one stdin byte -- printing the real "Reading
additional input from stdin..." line -- so an inherited open stdin pipe
hangs the run exactly like the real CLI (the worker passes stdin=DEVNULL,
which reads EOF at once, so normal runs never block).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

FAKE_THREAD_ID = "01a1fbc0-fake-thread-0001"

# Token shape mirrors the real fixture's turn.completed usage.
USAGE = {
    "input_tokens": 95485,
    "cached_input_tokens": 85760,
    "cache_write_input_tokens": 0,
    "output_tokens": 341,
    "reasoning_output_tokens": 0,
}

FINAL_ANSWER = """Review score: 7/10

Blocking defects:
- add() returns a - b instead of a + b in calc.py
- missing test for add() with negative numbers

Fixes:
- change `return a - b` to `return a + b`
- add a unit test covering add(-1, -2) == -3
"""

VALUE_FLAGS = {
    "--cd": "workspace",
    "-C": "workspace",
    "-m": "model",
    "--model": "model",
    "-o": "output_file",
    "--output-last-message": "output_file",
    "--sandbox": "sandbox",
    "-c": "config",
    "--config": "config",
}

BOOL_FLAGS = {
    "--json": "json",
    "--version": "version",
    "--skip-git-repo-check": "skip_git_repo_check",
}


def _in_git_repo(path):
    """Walk-up ``.git`` lookup mirroring the real codex git check."""
    try:
        current = os.path.abspath(str(path))
    except Exception:
        return False
    while True:
        try:
            if os.path.exists(os.path.join(current, ".git")):
                return True
        except Exception:
            return False
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def _read_additional_stdin():
    """Reproduce the real stdin wait (codex-cli 0.171.0).

    The real CLI prints "Reading additional input from stdin..." and
    blocks reading stdin when it is an open pipe.  A plain blocking
    one-byte read reproduces that on every platform: a closed stdin or
    DEVNULL reads EOF at once, so the worker's stdin=DEVNULL runs never
    block here; only an inherited open pipe hangs, exactly like the
    real CLI.
    """
    print("Reading additional input from stdin...", file=sys.stderr,
          flush=True)
    try:
        sys.stdin.buffer.read(1)
    except (OSError, ValueError):
        pass


def parse_cli(argv):
    """Parse the subset of ``codex exec`` flags the worker emits."""
    opts = {
        "subcommand": None,
        "task": None,
        "workspace": None,
        "model": None,
        "output_file": None,
        "sandbox": None,
        "config": None,
        "json": False,
        "version": False,
        "skip_git_repo_check": False,
    }
    positionals: list[str] = []
    args = list(argv[1:])
    index = 0
    while index < len(args):
        arg = args[index]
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
        if positionals[0] in ("exec", "resume"):
            opts["subcommand"] = positionals[0]
            rest = positionals[1:]
            if rest:
                opts["task"] = rest[-1]
        else:
            opts["task"] = positionals[-1]
    return opts


def record_argv():
    target = os.environ.get("FAKE_CODEX_ARGV")
    if not target:
        return
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(sys.argv) + "\n")
    except OSError:
        pass


def record_child_env():
    """Record the OTEL_* keys visible to the fake (telemetry tests)."""
    target = os.environ.get("FAKE_CODEX_ENV_RECORD")
    if not target:
        return
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "otel_keys": sorted(
                    key for key in os.environ if key.startswith("OTEL_")),
            }) + "\n")
    except OSError:
        pass


def record_usage():
    target = os.environ.get("FAKE_CODEX_USAGE")
    if not target:
        return
    record = {
        "vendor": "codex",
        "pid": os.getpid(),
        "tokens_in": USAGE["input_tokens"],
        "tokens_out": USAGE["output_tokens"],
        # Subscription billing: dollars are not metered.
        "cost_usd": "subscription",
        "estimated_cost_usd": "subscription",
        "ended_ms": int(time.time() * 1000),
    }
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


def emit(event):
    try:
        print(json.dumps(event), flush=True)
    except (BrokenPipeError, OSError):
        sys.exit(0)


def _maybe_write_output(opts, answer):
    path = opts.get("output_file")
    if not path:
        return
    try:
        Path(path).write_text(answer, encoding="utf-8")
    except OSError:
        pass


def run_ok(opts):
    """Replay the real fixture shape with a review-style final message."""
    task = opts.get("task") or ""
    workspace = opts.get("workspace") or "/srv/fake-workspace"
    answer = (
        "READY"
        if task.lstrip().startswith("Reply with exactly READY")
        else FINAL_ANSWER
    )
    emit({"type": "thread.started", "thread_id": FAKE_THREAD_ID})
    emit({"type": "turn.started"})
    emit({
        "type": "item.completed",
        "item": {
            "id": "item_0",
            "type": "agent_message",
            "text": "I’ll check `add()` in %s." % workspace,
        },
    })
    emit({
        "type": "item.started",
        "item": {
            "id": "item_1",
            "type": "command_execution",
            "command": "/bin/sh -lc 'cat calc.py'",
            "aggregated_output": "",
            "exit_code": None,
            "status": "in_progress",
        },
    })
    emit({
        "type": "item.completed",
        "item": {
            "id": "item_1",
            "type": "command_execution",
            "command": "/bin/sh -lc 'cat calc.py'",
            "aggregated_output": "def add(a, b):\n    return a - b\n",
            "exit_code": 0,
            "status": "completed",
        },
    })
    emit({
        "type": "item.completed",
        "item": {"id": "item_2", "type": "agent_message", "text": answer},
    })
    emit({"type": "turn.completed", "usage": dict(USAGE)})
    _maybe_write_output(opts, answer)
    record_usage()


def run_slow(opts):
    duration = 3.0
    raw = os.environ.get("FAKE_CODEX_SLEEP")
    if raw:
        try:
            duration = float(raw)
        except ValueError:
            pass
    emit({"type": "thread.started", "thread_id": FAKE_THREAD_ID})
    emit({"type": "turn.started"})
    time.sleep(duration)
    run_ok(opts)


def run_not_logged_in():
    print("error: not logged in; please run `codex login`", file=sys.stderr)
    sys.exit(1)


def main(argv=None):
    opts = parse_cli(argv if argv is not None else sys.argv)
    record_argv()
    record_child_env()
    if opts.get("version"):
        print("codex-cli 0.171.0")
        return 0
    mode = os.environ.get("FAKE_CODEX_MODE", "success")
    if mode == "not-logged-in":
        run_not_logged_in()
        return 1
    if opts.get("subcommand") not in (None, "exec"):
        print("fake-codex: unsupported subcommand", file=sys.stderr)
        return 2
    workspace = opts.get("workspace") or "/srv/fake-workspace"
    if (not opts.get("skip_git_repo_check")
            and not _in_git_repo(workspace)):
        print("error: not a git repository (or no --skip-git-repo-check); "
              "pass --skip-git-repo-check for non-git workspaces",
              file=sys.stderr)
        return 1
    # Real exec waits on open stdin before doing anything else.
    _read_additional_stdin()
    if mode == "slow":
        run_slow(opts)
    else:
        run_ok(opts)
    return 0


def write_fake_codex(path, mode="success"):
    """Write an executable fake ``codex`` shim; return its path."""
    shim = (
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "os.environ.setdefault('FAKE_CODEX_MODE', %r)\n"
        "sys.path.insert(0, %r)\n"
        "from tests.codex_fakes import main\n"
        "raise SystemExit(main())\n"
    ) % (mode, str(Path(__file__).resolve().parent.parent))
    target = Path(path)
    target.write_text(shim, encoding="utf-8")
    try:
        os.chmod(target, 0o755)
    except OSError:
        pass
    return str(target)


def base_env(root, fake_codex=None, **extra):
    """Build a test env pointing the worker at the fake CLI."""
    env = dict(os.environ)
    env["FAKE_CODEX_MODE"] = extra.pop("mode", "success")
    if fake_codex:
        env["CODEX_BIN"] = fake_codex
    env.update(extra)
    return env


if __name__ == "__main__":
    raise SystemExit(main())
