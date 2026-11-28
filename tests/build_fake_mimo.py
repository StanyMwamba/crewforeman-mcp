#!/usr/bin/env python3
"""Compile the test-only fake mimo launcher.

Thin wrapper over ``tests/build_fake_dsh.py``: the same tiny C launcher works
for any Python script (paths are baked in at build time), so this module just
re-exposes it under the fake-mimo name and keeps a compatible CLI::

    python3 tests/build_fake_mimo.py [script]

A missing C compiler is fatal (same contract as the fake dsh build).

The default generated ``fake_mimo.py`` accepts both the inline prompt and the
long-prompt form ``-f/--file <path>`` (the ``mimo run`` 3.15.1 contract),
records what it received next to the script (``fake-mimo-last.json``) and
emits one ``actor`` spawn event so MiMo subagent counting can be exercised
end to end.
"""
import os
import sys
from pathlib import Path

try:
    from . import build_fake_dsh
except ImportError:  # tests run as top-level modules
    import build_fake_dsh

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
# Shared launcher source; FAKE_DSH_PYTHON / FAKE_DSH_SCRIPT are baked per build.
SOURCE = build_fake_dsh.SOURCE

DEFAULT_FAKE_SCRIPT = r'''#!/usr/bin/env python3
"""Fake `mimo` CLI for tests: accepts -f/--file, records the call."""
import hashlib, json, os, sys, time


def _emit(obj):
    print(json.dumps(obj), flush=True)


def _record_argv():
    cap = os.environ.get("FAKE_MIMO_ARGV")
    if cap:
        try:
            with open(cap, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(sys.argv) + "\n")
        except OSError:
            pass


def _usage_numbers():
    seed = int(hashlib.sha256(
        ((os.environ.get("FAKE_MIMO_NONCE") or "") + str(os.getpid())
         ).encode("utf-8")).hexdigest()[:6], 16)
    scale = 1 + seed % 7
    return {"tokens_in": 3 * scale, "tokens_out": 5 * scale,
            "estimated_cost_usd": round(0.001 * scale, 6)}


def _record_usage(usage):
    line = json.dumps({"vendor": "mimo", "pid": os.getpid(),
                       "tokens_in": usage["tokens_in"],
                       "tokens_out": usage["tokens_out"],
                       "estimated_cost_usd": usage["estimated_cost_usd"],
                       "cost_usd": usage["estimated_cost_usd"],
                       "ended_ms": int(time.time() * 1000)}) + "\n"
    written = set()
    for name in ("FAKE_MIMO_USAGE", "FAKE_MIMO_USAGE_LOG"):
        cap = os.environ.get(name)
        if cap and cap not in written:
            written.add(cap)
            try:
                with open(cap, "a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError:
                pass


def main():
    _record_argv()
    argv = sys.argv[1:]
    record = {"argv": argv, "prompt_source": None, "prompt": None,
              "prompt_file": None}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-f", "--file") and i + 1 < len(argv):
            path = argv[i + 1]
            record["prompt_source"] = "file"
            record["prompt_file"] = path
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    record["prompt"] = fh.read()
            except Exception as exc:
                record["error"] = str(exc)
            i += 2
            continue
        if a == "run" and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
            record["prompt_source"] = "argv"
            record["prompt"] = argv[i + 1]
            i += 2
            continue
        i += 1
    out_dir = os.path.dirname(os.path.abspath(__file__))
    j = 0
    while j < len(argv):
        if argv[j] == "--dir" and j + 1 < len(argv):
            out_dir = argv[j + 1]
            break
        j += 1
    try:
        with open(os.path.join(out_dir, "fake-mimo-last.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(record, fh)
    except Exception:
        pass
    _emit({"type": "tool_use",
           "part": {"type": "tool", "tool": "actor", "callID": "call_1",
                    "state": {"status": "completed",
                              "input": {"operation": {"action": "spawn"}}}},
           "data": {"name": "actor",
                    "input": {"operation": {"action": "spawn"}}}})
    _emit({"type": "text", "part": {"type": "text", "text": "fake done"}})
    usage = _usage_numbers()
    _emit({"type": "step_finish",
           "part": {"type": "step-finish", "reason": "stop",
                    "tokens": {"input": usage["tokens_in"],
                               "output": usage["tokens_out"],
                               "total": usage["tokens_in"] + usage["tokens_out"]},
                    "cost": usage["estimated_cost_usd"]}})
    _record_usage(usage)
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def build_launcher(script, out=None):
    """Compile the launcher that execs *script*; returns the launcher Path.

    The default output name is vendor-specific (``*_mimo_launcher``) so the
    mimo and dsh launchers are never the same path (I.1 binary identity).
    """
    script = Path(script)
    if out is None:
        suffix = ".exe" if os.name == "nt" else ""
        out = script.with_name(script.stem + "_mimo_launcher" + suffix)
    return build_fake_dsh.build_launcher(script, out=out)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    script = Path(argv[0]) if argv else ROOT / "artifacts" / "fake-mimo" / "fake_mimo.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    if not script.exists():
        script.write_text(DEFAULT_FAKE_SCRIPT, encoding="utf-8")
    launcher = build_launcher(script)
    print(launcher)
    return 0


if __name__ == "__main__":
    sys.exit(main())
