"""Muse Code worker adapter: run, parse, errors, sessions, ping.

Drives the ``muse`` CLI (``muse exec --json``) as a CrewForeman worker.
The public API mirrors :mod:`crewforeman_mcp.mimo_worker`: ``is_muse_target``,
``build_argv``, ``parse_event``, ``classify_error``, ``execute``,
``MuseServer`` and ``ping``, plus ``read_muse_limit``/``get_concurrency``/
``note_limit_error`` for concurrency-limit detection.

Headless CLI contract (verified on Muse Code 1.4.24)::

    muse exec --json --workspace <dir> --model <id> [--prompt-file F]
        [--reasoning-effort E] [--session-id UUID] [--max-model-steps N]
        [--approval-mode untrusted|on-request|never]
        [--permission-profile ID] [--disable-write] [--disable-shell]
        [--trust-workspace]
    muse resume <session-ref> [--last]

Auth is ``muse login`` / ``muse auth set`` (never a key on argv).
Approval AND an OS sandbox are ON by default; CrewForeman MUST NEVER pass
``--yolo`` / ``--disable-sandbox`` / ``--disable-approval``.  Read-only
reviewer = ``--disable-write`` (+ no mutating shell).  Agents/delegation
need ``--trust-workspace``; without it the CLI reports "Agent delegation:
auto unavailable: workspace is untrusted".

JSONL envelope (real sample: ``tests/fixtures/muse/muse-1.4.24-exec.jsonl``):
``{schema_version, id, stream{kind,id}, sequence, recorded_at(us),
record_type, payload_type, payload}``.  Payload types seen:
``runtime.command.accepted``, ``session.run.linked``,
``run.model.configured`` (``provider_id``, ``model_id``),
``turn.input.user``, ``run.lifecycle.started``, ``task.stream.linked``,
``task.lifecycle.{proposed,accepted,side_effect_intent,started,status,
scheduled,tool_output_ref,output,completed}``, ``tool.result`` (text),
``run.output.delta`` (text), ``run.usage`` (``models[]`` with
``input_tokens``/``cached_tokens``/``output_tokens``/``reasoning_tokens``),
``run.terminal.completed`` (terminal, text = final answer, reason).

No dollar cost appears in the events: cost is priced from a configurable
Muse price table (unknown model = unknown cost, NEVER 0).

``-contributor`` models: contributor mode may share prompts with Meta
(privacy).  The ``muse_contributor_ok`` switch gates their use (default
False): a contributor model without explicit opt-in per job
(``execute(contributor_ok=True)``) or config (``muse_contributor_ok``)
is refused with an error naming the switch; nothing runs and the fake
binaries never launch.  ``builder_provider: "meta"`` is accepted as an
alias of the Muse provider (the ``run.model.configured`` provider id).

Python 3.9 compatible; standard library only.  Cross-platform
(macOS/Linux/Windows): no reverse DNS, Windows-safe process-tree kill,
normalised paths.
"""

import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import worker_env

try:
    from . import platforms as _platforms
except ImportError:  # standalone use
    _platforms = None


DEFAULT_MUSE_BIN = "muse"
DEFAULT_MODEL = "muse-spark-1.3"
DEFAULT_PROBE_MODEL = "muse-spark-1.3"
MUSE_VENDOR = "Meta (Muse Code)"
MUSE_PROVIDER_ID = "meta"

# Case-insensitive substring aliases resolving a provider/model/vendor
# label to the Muse vendor.
MUSE_ALIASES = ("muse",)

# Exact provider ids resolving to the Muse vendor (not substrings: "meta"
# must not match "metadata").  "meta" is the run.model.configured
# provider id and an accepted builder_provider alias.
MUSE_PROVIDER_ALIASES = ("meta",)

# Models named by `muse exec --list-models` (1.4.24; 1.4.28 adds
# muse-ember-1.1).  Fallback only: list_models() asks the installed CLI.
KNOWN_MODELS = ("muse-wonder-1.0", "muse-ember-1.0", "muse-ember-1.1",
                "muse-spark-1.3",
                "muse-spark-1.3-contributor", "muse-spark-1.2",
                "muse-spark-1.2-contributor")

# Contributor suffix: models that may share prompts with Meta (privacy).
CONTRIBUTOR_SUFFIX = "-contributor"

# Flags CrewForeman must NEVER pass (approval + OS sandbox stay ON).
FORBIDDEN_FLAGS = ("--yolo", "--disable-sandbox", "--disable-approval")

APPROVAL_MODES = ("untrusted", "on-request", "never")

# `--reasoning-effort` values accepted by `muse exec` (1.4.24,
# case-sensitive); anything else is rejected with exit 2.
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh",
                     "max", "ultra")

AUTH_REMEDY = ("Run `muse login` (or `muse auth set --provider ... "
               "--api-key-stdin`) and retry. Never pass keys on argv.")
QUOTA_REMEDY = ("Meta/Muse quota or billing problem: check usage and "
                "billing at https://dev.meta.ai/, then resume the run.")
OPENROUTER_FREE_TIER_REMEDY = (
    "OpenRouter free-model daily cap reached (50 requests/day, "
    "limit_source openrouter_free_tier_daily): wait for the reset and "
    "resume, or switch to a non-free model.")
PERMISSION_REMEDY = ("Muse refused a permission request (untrusted "
                     "workspace or a denied tool): re-run with "
                     "--trust-workspace inside the workspace, or relax the "
                     "permission profile. The run can be resumed.")
TRANSIENT_REMEDY = "Transient Muse error: retry the run."
PERMANENT_REMEDY = ("Permanent Muse error: inspect the task, model and "
                    "permissions configuration.")
USAGE_REMEDY = ("Muse usage error (exit 2): the CLI rejected its arguments; "
                "check the worker flags/config (e.g. --max-model-steps "
                "must be a positive integer) and retry.")
UNKNOWN_REMEDY = "Unclassified Muse error: inspect the run output and retry."

# Fallback prices (USD per 1M tokens).  ``cfg`` ``muse_prices`` overrides
# per model.  Unknown models stay unpriced on purpose.
_FALLBACK_MUSE_PRICES = {
    "muse-wonder-1.0": {"input": 3.0, "cache_hit": 0.3, "output": 12.0},
    "muse-ember-1.0": {"input": 1.0, "cache_hit": 0.1, "output": 4.0},
    "muse-spark-1.3": {"input": 0.5, "cache_hit": 0.05, "output": 2.0},
    "muse-spark-1.3-contributor": {"input": 0.5, "cache_hit": 0.05, "output": 2.0},
    "muse-spark-1.2": {"input": 0.4, "cache_hit": 0.04, "output": 1.6},
    "muse-spark-1.2-contributor": {"input": 0.4, "cache_hit": 0.04, "output": 1.6},
}

_AUTH_MARKERS = ("unauthorized", "invalid api key", "invalid_api_key",
                 "not logged in", "authentication", "login required",
                 "muse login", "muse auth", "api key missing", "no api key",
                 "forbidden", "access denied")
_QUOTA_MARKERS = ("insufficient", "balance", "out of credit", "quota",
                  "billing", "payment required", "top up", "topup",
                  "free-models-per-day", "free_models_per_day",
                  "free_tier_daily", "daily cap", "daily limit",
                  "free tier", "rate limit", "ratelimit", "rate_limit",
                  "too many requests", "limit_source")
_NETWORK_MARKERS = ("econnreset", "econnrefused", "etimedout", "enotfound",
                    "eai_again", "getaddrinfo", "socket", "fetch failed",
                    "fetch error", "unreachable", "certificate", "tls",
                    "broken pipe", "no route to host", "offline", "dns")
_TRANSIENT_MARKERS = ("timeout", "timed out", "temporar", "unavailable",
                      "try again", "overloaded", "internal error",
                      "internal server error", "bad gateway",
                      "gateway timeout", "flaky", "busy", "retry")
_PERMISSION_MARKERS = ("permission requested", "auto-reject", "auto-rejecting",
                       "workspace is untrusted", "untrusted workspace",
                       "delegation", "permission denied", "denied by policy",
                       "not permitted", "operation not permitted")
_PERMANENT_MARKERS = ("invalid", "not found", "unsupported", "bad request",
                      "malformed", "does not exist", "no such")
# `muse exec` usage errors (exit 2): rejected flag values, with the
# `usage: muse exec ...` hint line.  Matched case-insensitively against
# stderr; must be checked before _PERMANENT_MARKERS ("invalid" and
# "unsupported" would otherwise swallow them).
_USAGE_MARKERS = ("must be greater than 0", "must be 0 or at least 9",
                  "invalid value", "unexpected argument",
                  "invalid --session-id", "unsupported approval mode",
                  "unsupported reasoning effort", "usage: muse exec",
                  "muse exec --help", "exited with code 2")

_SENTINEL = object()
_MAX_OUTPUT_FILES = 100
_OUTPUT_SLACK = 2.0
_POLL_SECONDS = 0.1

_PROMPT_FILE_CHARS = 2000

# Prepended when a requested resume session is not resumable: start fresh
# instead of letting the CLI abort.
RESUME_FALLBACK_PROMPT = ("Continue from the workspace state. The previous "
                          "session could not be resumed; do not redo "
                          "completed work.")

# The CLI needs a trusted workspace for agent delegation.
UNTRUSTED_DELEGATION_MARKER = "workspace is untrusted"

MUSE_CONCURRENCY_STATE_FILENAME = "muse-concurrency.json"
MUSE_PROBE_STEPS = (4, 8, 16, 24, 32)
MUSE_PROBE_MARKER = "CONCURRENCY_PROBE"
_MUSE_LIMIT_REFUSAL_MARKERS = (
    "limit", "max concurrent", "concurrency", "too many", "refused",
    "rejected", "queued", "cap reached", "thread limit", "subagent limit",
    "activation_limit",
)


def _cfg_get(cfg, key, default=None):
    """Read a config key from a dict-like cfg or an attribute object."""
    if cfg is None:
        return default
    try:
        value = cfg.get(key, default)
    except AttributeError:
        value = getattr(cfg, key, default)
    return default if value is None else value


def _cfg_text(cfg, key, default=""):
    value = _cfg_get(cfg, key, default)
    if isinstance(value, str):
        return value
    if value is None:
        return default
    return str(value)


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _positive_int(value):
    """Return *value* as a positive int, or None when it is not one.

    ``muse exec`` rejects ``--max-model-steps 0`` (and negative or
    non-integer values) with exit 2, so only a positive integer may be
    passed; anything else means "no cap" and the flag is omitted.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        if not value.is_integer():
            return None
        return int(value) if value > 0 else None
    if value is None:
        return None
    text = str(value).strip()
    if not re.fullmatch(r"[+]?\d+", text):
        return None
    try:
        number = int(text, 10)
    except ValueError:
        return None
    return number if number > 0 else None


def _first_str(*values):
    for value in values:
        if isinstance(value, str) and value:
            return value
    return ""


def is_muse_target(provider="", model="", vendor=""):
    """True when provider/model/vendor resolves to the Muse vendor.

    ``"meta"`` (the ``run.model.configured`` provider id) matches
    exactly as a provider alias; ``"muse"`` matches as a
    case-insensitive substring so model ids like ``muse-spark-1.3``
    resolve too.
    """
    for value in (provider, model, vendor):
        low = str(value or "").strip().lower()
        if not low:
            continue
        if low in MUSE_PROVIDER_ALIASES:
            return True
        for alias in MUSE_ALIASES:
            if alias in low:
                return True
    return False


def is_contributor_model(model=""):
    """True for ``-contributor`` models (prompt-sharing privacy notice)."""
    return str(model or "").lower().endswith(CONTRIBUTOR_SUFFIX)


def contributor_warning(model=""):
    """Privacy notice recorded on contributor-model records."""
    return ("Model %s is a contributor model: contributor mode may share "
            "prompts with Meta. Set muse_contributor_ok=true to approve."
            % model)


def contributor_refusal(model=""):
    """Error text refusing a contributor model without explicit opt-in."""
    return ("contributor model %s refused: contributor mode may share "
            "prompts with Meta. Set muse_contributor_ok=true for this job "
            "(execute(contributor_ok=True)) or in config to allow it."
            % model)


def _contributor_ok(cfg, explicit=None):
    if explicit is not None:
        return bool(explicit)
    return bool(_cfg_get(cfg, "muse_contributor_ok", False))


def _prompt_file_for(task, workspace):
    """Prompt-file path for a long task, or ``None`` when argv carries it.

    Deterministic in ``(task, workspace)`` so the executor can declare
    the adapter-owned file without a second write.
    """
    if len(str(task or "")) <= _PROMPT_FILE_CHARS:
        return None
    base = str(workspace or ".")
    digest = hashlib.sha1(
        str(task).encode("utf-8", "replace")).hexdigest()[:12]
    return os.path.join(base, "muse-task-%s.txt" % digest)


def _write_prompt_file(task, workspace):
    """Write a long prompt under *workspace*; return its path."""
    path = _prompt_file_for(task, workspace)
    if path is None:
        digest = hashlib.sha1(
            str(task).encode("utf-8", "replace")).hexdigest()[:12]
        path = os.path.join(str(workspace or "."),
                            "muse-task-%s.txt" % digest)
    base = os.path.dirname(path) or "."
    try:
        os.makedirs(base, exist_ok=True)
    except Exception:
        base = "."
        path = os.path.join(base, os.path.basename(path))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(str(task))
    return path


def _role_flags(role):
    """Map a CrewForeman role to muse exec flags.

    builder / crosscheck-crew / backup: full agent delegation, so the
    workspace must be trusted (``--trust-workspace``).
    reviewer: read-only (``--disable-write`` + ``--disable-shell`` so no
    mutating shell runs).
    """
    low = str(role or "").lower().replace("_", "-")
    if low in ("reviewer", "audit", "probe", "preflight"):
        return {"disable_write": True, "disable_shell": True,
                "trust_workspace": False}
    return {"disable_write": False, "disable_shell": False,
            "trust_workspace": True}


def build_argv(task, workspace, model, role="builder", session_id=None,
               reasoning_effort=None, max_model_steps=None,
               approval_mode=None, permission_profile=None,
               trust_workspace=None, disable_write=None, disable_shell=None,
               muse_bin=None):
    """Build the ``muse exec --json`` argv list.

    ``muse exec --json --workspace <dir> --model <id> [--prompt-file F |
    <task>] [--reasoning-effort E] [--session-id UUID] [--max-model-steps N]
    [--approval-mode M] [--permission-profile ID] [--disable-write]
    [--disable-shell] [--trust-workspace]``

    Prompts longer than ``_PROMPT_FILE_CHARS`` go to ``--prompt-file``
    (never a huge argv).  Role defaults apply unless explicitly
    overridden: reviewer implies ``--disable-write`` + ``--disable-shell``;
    builder implies ``--trust-workspace``.  Forbidden flags
    (``--yolo``/``--disable-sandbox``/``--disable-approval``) are never
    emitted.  ``--max-model-steps`` is passed only for a positive
    integer (anything else means no cap: the flag is omitted because
    the CLI rejects 0 with exit 2); an unknown ``--reasoning-effort``
    raises ``ValueError`` like a bad approval mode.
    """
    argv = [str(muse_bin or DEFAULT_MUSE_BIN), "exec", "--json",
            "--workspace", str(workspace), "--model", str(model)]
    prompt_index = len(argv)
    prompt = str(task)
    defaults = _role_flags(role)
    if trust_workspace is None:
        trust_workspace = defaults["trust_workspace"]
    if disable_write is None:
        disable_write = defaults["disable_write"]
    if disable_shell is None:
        disable_shell = defaults["disable_shell"]
    if reasoning_effort:
        effort = str(reasoning_effort)
        if effort not in REASONING_EFFORTS:
            raise ValueError("invalid reasoning_effort; expected one of %s"
                             % ", ".join(REASONING_EFFORTS))
        argv.extend(["--reasoning-effort", effort])
    if session_id is not None:
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", session_id):
            raise ValueError("invalid Muse session ID")
        argv.extend(["--session-id", session_id])
    steps = _positive_int(max_model_steps)
    if steps is not None:
        argv.extend(["--max-model-steps", str(steps)])
    if approval_mode:
        mode = str(approval_mode)
        if mode not in APPROVAL_MODES:
            raise ValueError("invalid approval_mode; expected one of %s"
                             % ", ".join(APPROVAL_MODES))
        argv.extend(["--approval-mode", mode])
    if permission_profile:
        argv.extend(["--permission-profile", str(permission_profile)])
    if disable_write:
        argv.append("--disable-write")
    if disable_shell:
        argv.append("--disable-shell")
    if trust_workspace:
        argv.append("--trust-workspace")
    for flag in argv + [prompt]:
        if flag in FORBIDDEN_FLAGS:
            raise AssertionError(
                "forbidden muse flag constructed: %s" % flag)
    if len(prompt) > _PROMPT_FILE_CHARS:
        argv[prompt_index:prompt_index] = [
            "--prompt-file", _write_prompt_file(prompt, workspace)]
    else:
        argv.insert(prompt_index, prompt)
    return argv


_USAGE_FIELDS = ("input", "cached", "output", "reasoning", "calls")


def _coerce_usage_int(value):
    try:
        return max(0, int(value))
    except Exception:
        return 0


def _normalize_usage(value):
    if not isinstance(value, dict):
        return {field: 0 for field in _USAGE_FIELDS}
    return {field: _coerce_usage_int(value.get(field, 0))
            for field in _USAGE_FIELDS}


def fold_usage(prev, entry):
    """Fold one ``run.usage`` entry into a per-model bucket.

    ``prev`` and ``entry`` are dicts over ``input``, ``cached``,
    ``output``, ``reasoning`` and ``calls`` (missing keys count as 0,
    values are coerced to non-negative ints, never raises).  Returns
    ``(bucket, delta)``: an empty ``prev`` yields the entry itself, an
    identical entry yields ``prev`` with a zero delta, a
    component-wise non-decreasing entry is a cumulative snapshot
    replacing ``prev`` (delta is the per-field difference), and any
    other entry is an incremental delta added to ``prev``.
    """
    try:
        entry_norm = _normalize_usage(entry)
        if prev is None or (isinstance(prev, dict) and not prev):
            return dict(entry_norm), dict(entry_norm)
        prev_norm = _normalize_usage(prev)
        if entry_norm == prev_norm:
            return dict(prev_norm), {field: 0 for field in _USAGE_FIELDS}
        if all(entry_norm[field] >= prev_norm[field]
               for field in _USAGE_FIELDS):
            delta = {field: entry_norm[field] - prev_norm[field]
                     for field in _USAGE_FIELDS}
            return dict(entry_norm), delta
        bucket = {field: prev_norm[field] + entry_norm[field]
                  for field in _USAGE_FIELDS}
        return bucket, dict(entry_norm)
    except Exception:
        zeros = {field: 0 for field in _USAGE_FIELDS}
        return dict(zeros), dict(zeros)


def parse_event(line):
    """Normalise one ``muse exec --json`` JSONL envelope line.

    Returns a dict with ``kind`` plus kind-specific keys; never raises.
    Kinds: ``command`` (runtime.command.accepted), ``session_linked``
    (session.run.linked), ``model`` (run.model.configured ->
    ``provider_id``/``model_id``), ``run_started``, ``task_linked``
    (task.stream.linked), ``task`` (task.lifecycle.* ->
    ``lifecycle``/``task_id``/``task_kind``/``operation``/``message``/
    ``chunk``), ``tool_result`` (``call_id``/``text``), ``delta``
    (run.output.delta ``text``), ``usage`` (``models`` list of
    ``{model, input, cached, output, reasoning, calls}``), ``terminal``
    (run.terminal.completed ``terminal``/``text``/``reason``),
    ``user_prompt`` (turn.input.user) and ``other``.
    """
    event = line
    if isinstance(line, (bytes, bytearray)):
        try:
            line = line.decode("utf-8", "replace")
        except Exception:
            return {"kind": "other"}
    if not isinstance(event, dict):
        text = str(line).strip() if line is not None else ""
        if not text:
            return {"kind": "other"}
        try:
            event = json.loads(text)
        except Exception:
            return {"kind": "other"}
    if not isinstance(event, dict):
        return {"kind": "other"}
    payload_type = str(event.get("payload_type") or "")
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return {"kind": "other", "payload_type": payload_type or None}
    session_id = ""
    stream = event.get("stream")
    if isinstance(stream, dict):
        session_id = _first_str(stream.get("id"))
    if payload_type == "run.model.configured":
        parsed = {"kind": "model",
                  "provider_id": _first_str(payload.get("provider_id")),
                  "model_id": _first_str(payload.get("model_id")),
                  "display_label": _first_str(payload.get("display_label"))}
    elif payload_type == "run.usage":
        models = []
        raw_models = payload.get("models")
        if isinstance(raw_models, list):
            for item in raw_models:
                if not isinstance(item, dict):
                    continue
                models.append({
                    "model": _first_str(item.get("model")),
                    "input": _as_int(item.get("input_tokens")),
                    "cached": _as_int(item.get("cached_tokens")),
                    "output": _as_int(item.get("output_tokens")),
                    "reasoning": _as_int(item.get("reasoning_tokens")),
                    "calls": _as_int(item.get("calls")),
                })
        parsed = {"kind": "usage", "models": models}
    elif payload_type == "run.output.delta":
        parsed = {"kind": "delta", "text": _first_str(payload.get("text"))}
    elif payload_type == "run.terminal.completed":
        parsed = {"kind": "terminal",
                  "terminal": _first_str(payload.get("terminal")),
                  "text": _first_str(payload.get("text")),
                  "reason": payload.get("reason")}
    elif payload_type == "tool.result":
        parsed = {"kind": "tool_result",
                  "call_id": _first_str(payload.get("call_id")),
                  "text": _first_str(payload.get("text"))}
    elif payload_type == "session.run.linked":
        parsed = {"kind": "session_linked"}
    elif payload_type == "runtime.command.accepted":
        parsed = {"kind": "command"}
    elif payload_type == "turn.input.user":
        parsed = {"kind": "user_prompt",
                  "prompt": _first_str(payload.get("prompt"))}
    elif payload_type == "run.lifecycle.started":
        parsed = {"kind": "run_started"}
    elif payload_type == "task.stream.linked":
        parsed = {"kind": "task_linked",
                  "task_id": _first_str(payload.get("task_id"))}
    elif payload_type.startswith("task.lifecycle."):
        inner = payload.get("event")
        inner = inner if isinstance(inner, dict) else {}
        parsed = {"kind": "task",
                  "lifecycle": str(payload_type.split(".")[-1]),
                  "task_id": _first_str(payload.get("task_id"),
                                        inner.get("task_id")),
                  "task_kind": _first_str(inner.get("task_kind")),
                  "operation": _first_str(inner.get("operation")),
                  "message": _first_str(inner.get("message")),
                  "chunk": _first_str(inner.get("chunk"))}
    else:
        parsed = {"kind": "other", "payload_type": payload_type or None}
    if session_id:
        parsed.setdefault("session_id", session_id)
    sequence = event.get("sequence")
    if type(sequence) is int:
        parsed["sequence"] = sequence
    return parsed


def _norm_header_name(name):
    return "".join(ch for ch in str(name or "").lower()
                   if ch.isalnum())


def _header_value(headers, name):
    if not isinstance(headers, dict):
        return ""
    low = _norm_header_name(name)
    for key, value in headers.items():
        if _norm_header_name(key) == low:
            return str(value) if value is not None else ""
    return ""


def _sniff_reset(text):
    """Find an ``X-Rate-Limit-Reset`` value inside message text."""
    match = re.search(r"x-rate-limit-reset\s*[:=]\s*([^\s,;]+)",
                      str(text or ""), re.IGNORECASE)
    if not match:
        match = re.search(r"x-ratelimit-reset\s*[:=]\s*([^\s,;]+)",
                          str(text or ""), re.IGNORECASE)
    return match.group(1) if match else ""


def classify_error(message, status_code=None, headers=None,
                   limit_source=None):
    """Classify a Muse error into auth/quota/usage/transient/permanent/
    permission.

    Returns ``{"class", "remedy", "status_code", "resumable", "reset"}``
    with a vendor-correct remedy string; never raises.

    OpenRouter free-tier daily caps (HTTP 429, ``limit_source``
    ``openrouter_free_tier_daily``) classify as ``quota`` (daily cap, not
    transient): the run stops with the ``X-Rate-Limit-Reset`` time carried
    in the remedy.  Quota/auth errors are resumable; transient errors are
    retryable; permanent/permission errors need config changes.  CLI
    usage errors (exit 2: rejected flags such as
    ``--max-model-steps 0``) classify as ``usage`` (a config error, not
    resumable and never "Unclassified").
    """
    text = str(message or "")
    low = text.lower()
    code = None
    if isinstance(status_code, bool):
        code = None
    elif isinstance(status_code, int):
        code = status_code
    else:
        try:
            code = int(str(status_code).strip())
        except (TypeError, ValueError, AttributeError):
            code = None
    reset = _first_str(_header_value(headers, "x-ratelimit-reset"),
                       _sniff_reset(text))
    source = _first_str(limit_source)
    if not source:
        match = re.search(r"limit_source\s*[:=]\s*([A-Za-z0-9_\-]+)",
                          text, re.IGNORECASE)
        if match:
            source = match.group(1)
    free_tier = ("openrouter" in low and "free" in low) or (
        "openrouter_free_tier_daily" in source.lower())
    openrouter = "openrouter" in low or "openrouter" in source.lower()
    if code in (401, 403) or any(m in low for m in _AUTH_MARKERS):
        return {"class": "auth", "remedy": AUTH_REMEDY, "status_code": code,
                "resumable": True, "reset": reset or None}
    if (free_tier or code in (402, 429)
            or any(m in low for m in _QUOTA_MARKERS)):
        if free_tier:
            remedy = OPENROUTER_FREE_TIER_REMEDY
            if reset:
                remedy += " Reset at %s." % reset
            else:
                remedy += " The response names the reset time."
            if text:
                remedy += " Remedy text: %s" % text[:300]
            return {"class": "quota", "remedy": remedy,
                    "status_code": code, "resumable": True,
                    "reset": reset or None}
        remedy = ("OpenRouter quota or billing problem: check usage and "
                  "billing at https://openrouter.ai/, then resume the run."
                  if openrouter else QUOTA_REMEDY)
        if not openrouter and ("billing_error" in low
                               or "billing verification failed" in low):
            remedy = ("Meta/Muse billing verification failed: check billing "
                      "at https://dev.meta.ai/, then resume the run.")
        return {"class": "quota", "remedy": remedy,
                "status_code": code, "resumable": True,
                "reset": reset or None}
    if any(m in low for m in _PERMISSION_MARKERS):
        return {"class": "permission", "remedy": PERMISSION_REMEDY,
                "status_code": code, "resumable": True,
                "reset": reset or None}
    # CLI usage errors (exit 2) must be classified before the permanent
    # markers ("invalid", "unsupported", ...) can swallow them.
    if any(m in low for m in _USAGE_MARKERS):
        return {"class": "usage", "remedy": USAGE_REMEDY,
                "status_code": code, "resumable": False,
                "reset": reset or None}
    if any(m in low for m in _NETWORK_MARKERS):
        return {"class": "transient", "remedy": TRANSIENT_REMEDY,
                "status_code": code, "resumable": True,
                "reset": reset or None}
    if code is not None and 500 <= code < 600:
        return {"class": "transient", "remedy": TRANSIENT_REMEDY,
                "status_code": code, "resumable": True,
                "reset": reset or None}
    if code is not None and 400 <= code < 500:
        return {"class": "permanent", "remedy": PERMANENT_REMEDY,
                "status_code": code, "resumable": False,
                "reset": reset or None}
    if any(m in low for m in _TRANSIENT_MARKERS):
        return {"class": "transient", "remedy": TRANSIENT_REMEDY,
                "status_code": code, "resumable": True,
                "reset": reset or None}
    if any(m in low for m in _PERMANENT_MARKERS):
        return {"class": "permanent", "remedy": PERMANENT_REMEDY,
                "status_code": code, "resumable": False,
                "reset": reset or None}
    return {"class": "unknown", "remedy": UNKNOWN_REMEDY,
            "status_code": code, "resumable": False,
            "reset": reset or None}


def _catalog_price_row(row):
    """Convert a catalog row (cache_read) to a worker row (cache_hit)."""
    if not isinstance(row, dict):
        return None

    def rate(name):
        value = row.get(name)
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if number != number or number in (float("inf"), float("-inf")) or number < 0:
            return None
        return number

    input_rate = rate("input")
    cache_rate = rate("cache_read")
    output_rate = rate("output")
    if input_rate is None or cache_rate is None or output_rate is None:
        return None
    converted = {"input": input_rate, "cache_hit": cache_rate,
                 "output": output_rate}
    if "reasoning" in row and row.get("reasoning") is not None:
        reasoning = rate("reasoning")
        if reasoning is not None:
            converted["reasoning"] = reasoning
    return converted


def _price_table(cfg):
    prices = {}
    for key, value in _FALLBACK_MUSE_PRICES.items():
        prices[key] = dict(value)
    # Fresh exact catalog rows beat the pinned fallback above; the cfg
    # operator overrides below win over the catalog. No model is
    # special-cased: a fresh exact catalog row prices any model, and a
    # model with no fresh row and no fallback/override stays unknown.
    # Catalog errors are swallowed so the fallback (or unknown) decides.
    try:
        from . import price_catalog  # noqa: WPS433 (lazy: avoid cycles)
        for key in list(prices.keys()):
            try:
                converted = _catalog_price_row(
                    price_catalog.catalog_row(cfg, "muse", key))
            except Exception:
                converted = None
            if converted is not None:
                prices[key] = converted
        try:
            catalog = price_catalog.load_catalog(cfg)
            # _rows is {vendor: {model: row}} and is only populated when
            # fresh; guard on state anyway so stale rows can never leak
            # if that invariant ever changes. Enumeration is required
            # here because unknown catalog model ids cannot be probed
            # one by one via lookup().
            rows = getattr(catalog, "_rows", None) if getattr(
                catalog, "state", None) == "fresh" else None
            vendor_rows = rows.get("meta") if isinstance(rows, dict) else None
            if isinstance(vendor_rows, dict):
                for model_id, raw_row in vendor_rows.items():
                    if not isinstance(model_id, str) or not model_id:
                        continue
                    converted = _catalog_price_row(raw_row)
                    if converted is not None:
                        prices[model_id] = converted
        except Exception:
            pass
    except Exception:
        pass
    override = _cfg_get(cfg, "muse_prices", None)
    if isinstance(override, dict):
        for key, value in override.items():
            if isinstance(value, dict):
                prices[str(key)] = value
    return prices


def _model_prices(prices, model):
    name = str(model or "")
    candidates = [name, name.split("/")[-1], name.split(":")[-1]]
    for cand in list(candidates):
        if cand.lower().endswith(CONTRIBUTOR_SUFFIX):
            stripped = cand[:-len(CONTRIBUTOR_SUFFIX)]
            if stripped and stripped not in candidates:
                candidates.append(stripped)
    for key in candidates:
        if not key:
            continue
        entry = prices.get(key)
        if isinstance(entry, dict):
            return entry
    return None


def _estimate_cost(entry, tokens_in, cache_read, tokens_out):
    """Return ``(cost, known)``; unknown prices must never yield 0.0."""
    if not isinstance(entry, dict):
        return None, False
    try:
        input_price = float(entry.get("input"))
        output_price = float(entry.get("output"))
        cache_raw = entry.get("cache_hit", input_price)
        cache_price = float(input_price if cache_raw is None else cache_raw)
    except (TypeError, ValueError):
        return None, False
    cost = (tokens_in * input_price + cache_read * cache_price
            + tokens_out * output_price) / 1000000.0
    return round(cost, 6), True


def _default_agent_limit(cfg=None):
    """Computed host capacity for *cfg*; legacy cpu formula if unavailable."""
    try:
        from . import capacity
        value = capacity.fallback_concurrency(cfg)
        coerced = int(value)
        if coerced >= 1:
            return coerced
    except Exception:
        pass
    try:
        import multiprocessing
        cpu = multiprocessing.cpu_count()
    except Exception:
        cpu = 1
    try:
        cpu = int(cpu)
    except (TypeError, ValueError):
        cpu = 1
    return min(16, 2 * max(1, cpu))


def read_muse_limit(cfg=None):
    """Return the effective Muse agent limit and where it came from.

    The ``cfg.muse_max_concurrent_agents`` override wins when positive
    (source ``"config"``, tightened to ``min(override, computed)``);
    otherwise a last measured probe value in
    ``state_dir/muse-concurrency.json`` (source ``"last_measured"``,
    tightened to ``min(measured, computed)``) applies; with no real limit
    the computed host capacity applies (source ``"inferred_capacity"``).
    ``values_seen`` always carries ``"inferred_capacity"``.
    """
    computed = _default_agent_limit(cfg)
    raw = _cfg_get(cfg, "muse_max_concurrent_agents", None)
    override = None
    if not isinstance(raw, bool):
        try:
            override = int(raw)
        except (TypeError, ValueError):
            override = None
    if override is not None and override > 0:
        return {"limit": min(override, computed), "source": "config",
                "values_seen": {"config": raw, "default": computed,
                                "inferred_capacity": computed}}
    last = _read_last_measured_muse_limit(cfg)
    if last is not None and last.get("limit"):
        return {"limit": min(int(last["limit"]), computed),
                "source": "last_measured",
                "measured_at": last.get("timestamp"),
                "values_seen": {"last_measured": int(last["limit"]),
                                "default": computed,
                                "inferred_capacity": computed}}
    return {"limit": computed, "source": "inferred_capacity",
            "values_seen": {"default": computed,
                            "inferred_capacity": computed}}


def _muse_state_path(cfg):
    raw = _cfg_get(cfg, "state_dir", "")
    if not raw:
        return None
    try:
        directory = Path(os.path.expanduser(str(raw)))
        return directory / MUSE_CONCURRENCY_STATE_FILENAME
    except Exception:
        return None


def _read_last_measured_muse_limit(cfg):
    """Read the last successful probe measurement from state_dir, if any."""
    target = _muse_state_path(cfg)
    if target is None or not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    val = data.get("measured_limit")
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        return None
    return {"limit": val, "timestamp": data.get("timestamp"),
            "version": data.get("muse_version"),
            "model": data.get("model"),
            "steps": data.get("steps")}


def _write_muse_concurrency_state(cfg, record):
    target = _muse_state_path(cfg)
    if target is None:
        return None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = {}
        if target.is_file():
            try:
                loaded = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}
        merged = dict(existing)
        merged.update(record)
        history = list(existing.get("measurements") or [])
        if record.get("steps") is not None:
            entry = {k: record.get(k) for k in (
                "timestamp", "muse_version", "model", "n_tried",
                "steps", "measured_limit", "source", "probe_ok",
                "probe_error", "cost_usd", "tokens_in", "tokens_out")}
            history.append(entry)
            merged["measurements"] = history[-20:]
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
        os.replace(str(tmp), str(target))
        return str(target)
    except OSError:
        return None


def _muse_version(muse_bin=DEFAULT_MUSE_BIN, timeout=10.0):
    try:
        proc = subprocess.run(
            [str(muse_bin or DEFAULT_MUSE_BIN), "--version"],
            env=worker_env.child_env("muse"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=timeout)
        if proc.returncode == 0:
            return (proc.stdout or "").strip() or None
    except Exception:
        pass
    return None


# Automatic model discovery: the installed Muse CLI is the source of
# truth for its own catalog, so a Muse release newer than CrewForeman's
# static KNOWN_MODELS fallback still resolves.  Results are cached per
# binary for a few minutes; any failure returns [] (callers fall back
# to the static list) and never raises into model resolution.
_MODEL_LIST_CACHE = {}
_MODEL_LIST_TTL = 300.0
_MODEL_LINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
_MODEL_HEADER_TOKENS = frozenset({
    "models", "model", "models:", "model:", "available models",
    "available models:", "provider/model",
})


def list_models(cfg=None, muse_bin=None, timeout=10.0):
    """Return model ids from ``muse exec --list-models`` (cached, best effort).

    The real CLI prints one model id per line on stdout; warnings go to
    stderr and are ignored.  Tolerates JSON list/dict output as fallback.
    Returns [] on any failure, never raises.
    """
    binary = str(muse_bin or _cfg_text(cfg, "muse_bin", "")
                 or DEFAULT_MUSE_BIN)
    now = time.time()
    cached = _MODEL_LIST_CACHE.get(binary)
    if cached is not None and now - cached[0] < _MODEL_LIST_TTL:
        return list(cached[1])
    try:
        proc = subprocess.run(
            [binary, "exec", "--list-models"],
            env=worker_env.child_env("muse"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=timeout)
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    raw = proc.stdout or ""
    models = []
    text = raw.strip()
    if text:
        try:
            data = json.loads(text)
        except Exception:
            data = None
        if data is not None and (isinstance(data, list) or isinstance(data, dict)):
            cands = []
            if isinstance(data, list):
                for it in data:
                    if isinstance(it, str):
                        cands.append(it)
                    elif isinstance(it, dict):
                        cands.append(it.get("id") or it.get("model") or it.get("name"))
            elif isinstance(data, dict):
                rm = data.get("models") or data.get("data") or []
                if isinstance(rm, list):
                    for it in rm:
                        if isinstance(it, str):
                            cands.append(it)
                        elif isinstance(it, dict):
                            cands.append(it.get("id") or it.get("model") or it.get("name"))
            for n in cands:
                if isinstance(n, str):
                    n = n.strip()
                    if n and _MODEL_LINE_RE.match(n) and n not in models:
                        models.append(n)
            if models:
                _MODEL_LIST_CACHE[binary] = (now, tuple(models))
                return models
    for line in raw.splitlines():
        name = line.strip().lstrip("-•* ").strip()
        if not name:
            continue
        if name.startswith("{"):
            try:
                obj = json.loads(name)
            except Exception:
                continue
            if isinstance(obj, dict):
                cand = obj.get("id") or obj.get("model") or obj.get("name")
                if isinstance(cand, str):
                    name = cand.strip().lstrip("-•* ").strip()
                else:
                    continue
        if name.lower() in _MODEL_HEADER_TOKENS:
            continue
        if name and _MODEL_LINE_RE.match(name) and name not in models:
            models.append(name)
    if models:
        _MODEL_LIST_CACHE[binary] = (now, tuple(models))
    return models


def is_discovered_model(cfg, model, muse_bin=None):
    """True when the installed Muse CLI itself lists *model*."""
    try:
        return str(model or "") in list_models(cfg, muse_bin=muse_bin)
    except Exception:
        return False


def visible_catalog(cfg=None, muse_bin=None, timeout=10.0):
    """Static plus discovered Muse models (operator-visible listing)."""
    seen = []
    try:
        for name in list_models(cfg, muse_bin=muse_bin, timeout=timeout):
            if name not in seen:
                seen.append(name)
    except Exception:
        pass
    return sorted(seen)


def _muse_probe_prompt(n):
    return (
        "Reply with exactly READY after this bounded read-only Muse "
        "concurrency-probe (%s): Do not read or modify any repository "
        "files. Start %d trivial sub-agents at the same time (each task: "
        "reply OK) and report how many started concurrently before any "
        "refusal or queue cap." % (MUSE_PROBE_MARKER, int(n))
    )


def analyze_probe_jsonl(lines, requested_n):
    """Count concurrent ``task.lifecycle`` starts and detect refusal/cap in JSONL.

    Returns ``{"requested": int, "started": int, "max_concurrent": int,
    "refused": bool, "refusal_reason": str or None}``.
    """
    active = set()
    started_ids = set()
    started_count = 0
    max_concurrent = 0
    refused = False
    refusal_reason = None
    for raw in lines or []:
        event = raw
        if not isinstance(event, dict):
            text = str(raw or "").strip()
            if not text:
                continue
            try:
                event = json.loads(text)
            except Exception:
                low_line = text.lower()
                if any(m in low_line for m in _MUSE_LIMIT_REFUSAL_MARKERS):
                    refused = True
                    refusal_reason = text[:240]
                continue
        if not isinstance(event, dict):
            continue
        pt = str(event.get("payload_type") or "")
        payload = event.get("payload") if isinstance(
            event.get("payload"), dict) else {}
        inner = payload.get("event") if isinstance(
            payload.get("event"), dict) else {}
        task_id = _first_str(payload.get("task_id"), inner.get("task_id"))
        task_kind = _first_str(inner.get("task_kind"),
                               payload.get("task_kind"))
        operation = _first_str(inner.get("operation"),
                               payload.get("operation"))
        message = _first_str(inner.get("message"),
                             payload.get("message"),
                             inner.get("chunk"),
                             payload.get("text"),
                             payload.get("reason"))
        if pt.startswith("task.lifecycle."):
            lifecycle = pt.split(".")[-1].lower()
            is_Main_model = (task_kind == "model.meta.response"
                             or operation == "model.meta.response")
            if lifecycle in ("rejected", "refused", "failed", "queued",
                             "throttled", "capped"):
                refused = True
                refusal_reason = (message or "%s:%s" % (pt, lifecycle))[:240]
            elif lifecycle == "started" and not is_Main_model:
                key = task_id or ("anon-%d" % (started_count + 1))
                if key not in started_ids:
                    started_ids.add(key)
                    started_count += 1
                active.add(key)
                if len(active) > max_concurrent:
                    max_concurrent = len(active)
            elif lifecycle in ("completed", "cancelled", "canceled",
                               "terminated", "ended"):
                if task_id and task_id in active:
                    active.discard(task_id)
        if message:
            low_msg = message.lower()
            if any(m in low_msg for m in (
                    "concurrency limit", "max concurrent", "subagent limit",
                    "agent limit", "refused", "cap reached",
                    "too many concurrent", "thread limit",
                    "activation_limit")):
                refused = True
                if not refusal_reason:
                    refusal_reason = message[:240]
    effective = max(max_concurrent, started_count)
    try:
        req = int(requested_n)
    except (TypeError, ValueError):
        req = 0
    if req > 0 and effective > 0 and effective < req:
        refused = True
        if not refusal_reason:
            refusal_reason = ("capped at %d of %d requested sub-agents"
                              % (effective, req))
    return {
        "requested": req,
        "started": started_count,
        "max_concurrent": effective,
        "refused": refused,
        "refusal_reason": refusal_reason,
    }


def _run_one_muse_probe_step(cfg, n, model, binary, timeout=20.0,
                             cancel_check=None):
    """Run one bounded read-only Muse probe step for *n* sub-agents."""
    tmp_root = tempfile.mkdtemp(prefix="muse-concurrency-probe-")
    raw_lines = []
    procs = []
    try:
        def _capture_live(raw, _parsed):
            raw_lines.append(raw)
            return None

        result = execute(
            cfg, tmp_root, _muse_probe_prompt(n),
            model=model, role="probe",
            disable_write=True, disable_shell=True, trust_workspace=False,
            timeout=timeout, muse_bin=binary,
            cancel_check=cancel_check,
            live_usage_cb=_capture_live,
            proc_cb=procs.append,
            contributor_ok=False)
    finally:
        for proc in procs:
            try:
                _kill_process(proc)
            except Exception:
                pass
        try:
            import shutil as _shutil
            _shutil.rmtree(tmp_root, ignore_errors=True)
        except Exception:
            pass
    analysis = analyze_probe_jsonl(raw_lines, n)
    status = result.get("status")
    err = result.get("error") or result.get("stderr_tail") or ""
    if err and any(m in err.lower() for m in _MUSE_LIMIT_REFUSAL_MARKERS):
        analysis["refused"] = True
        if not analysis.get("refusal_reason"):
            analysis["refusal_reason"] = str(err).strip()[:240]
    return {
        "n": int(n),
        "status": status,
        "started": analysis["started"],
        "max_concurrent": analysis["max_concurrent"],
        "refused": analysis["refused"],
        "refusal_reason": analysis["refusal_reason"],
        "error": result.get("error"),
        "tokens_in": result.get("tokens_in") or 0,
        "cache_read_tokens": result.get("cache_read_tokens") or 0,
        "tokens_out": result.get("tokens_out") or 0,
        "estimated_cost_usd": result.get("estimated_cost_usd"),
        "priced_cost_subtotal_usd": result.get("priced_cost_subtotal_usd"),
        "cost_known": bool(result.get("cost_known")),
        "seconds": result.get("seconds") or 0.0,
    }


def probe_muse_limit(cfg=None, *, steps=MUSE_PROBE_STEPS, muse_bin=None,
                     model=None, step_timeout=20.0, cancel_check=None,
                     runner=None):
    """Measure Muse's real sub-agent concurrency limit before a Muse job.

    Runs a short read-only probe with a non-contributor model asking Muse
    to start N sub-agents at once for increasing N (e.g. 4, 8, 16, 24, 32)
    and records where Muse refuses, queues or caps them by counting
    concurrent ``task.lifecycle`` starts and any refusal/limit event in
    the JSONL.  Stores each measurement in ``state_dir/muse-concurrency.json``
    (timestamp, Muse version, model, N tried, result) and records the
    probe's token/cost usage.

    Fallback order ONLY when the probe itself fails:
    last measured value -> config ``muse_max_concurrent_agents`` ->
    ``min(16, 2 * cpu)``; the returned dict then carries ``probe_failed:
    True`` and ``probe_error`` saying why.
    """
    try:
        import datetime as _dt
        timestamp = _dt.datetime.now(
            _dt.timezone.utc).isoformat(timespec="seconds")
    except Exception:
        timestamp = ""
    binary = (muse_bin or _cfg_text(cfg, "muse_bin", "")
              or DEFAULT_MUSE_BIN)
    probe_model = (model or _cfg_text(cfg, "muse_probe_model", "")
                   or DEFAULT_PROBE_MODEL)
    if is_contributor_model(probe_model):
        probe_model = probe_model[:-len(CONTRIBUTOR_SUFFIX)] or DEFAULT_PROBE_MODEL
    prior_measured = _read_last_measured_muse_limit(cfg)
    version = _muse_version(muse_bin=binary)
    step_list = [int(s) for s in (steps or MUSE_PROBE_STEPS) if int(s) > 0]
    step_results = []
    n_tried = []
    measured = None
    probe_error = None
    total_tokens_in = 0
    total_cache_read = 0
    total_tokens_out = 0
    total_cost = 0.0
    cost_known = True
    step_fn = runner or _run_one_muse_probe_step
    for n in step_list:
        if cancel_check is not None:
            try:
                if cancel_check():
                    probe_error = "probe cancelled"
                    break
            except Exception:
                pass
        n_tried.append(n)
        try:
            res = step_fn(cfg, n, probe_model, binary,
                          timeout=step_timeout, cancel_check=cancel_check)
        except Exception as exc:
            probe_error = "probe execution error at N=%d: %s" % (n, exc)
            break
        if not isinstance(res, dict):
            probe_error = "probe returned invalid result at N=%d" % n
            break
        step_results.append(res)
        total_tokens_in += int(res.get("tokens_in") or 0)
        total_cache_read += int(res.get("cache_read_tokens") or 0)
        total_tokens_out += int(res.get("tokens_out") or 0)
        step_cost = res.get("estimated_cost_usd")
        if step_cost is not None and res.get("cost_known", True):
            try:
                total_cost += float(step_cost)
            except (TypeError, ValueError):
                cost_known = False
        elif res.get("tokens_in") or res.get("tokens_out"):
            total_cost += float(res.get("priced_cost_subtotal_usd") or 0.0)
            cost_known = False
        step_max = int(res.get("max_concurrent") or res.get("started") or 0)
        step_refused = bool(res.get("refused"))
        if res.get("status") != "ok" and not step_refused and step_max <= 0:
            probe_error = str(res.get("error")
                              or "probe failed at N=%d" % n).strip()
            break
        if step_max > 0:
            measured = max(measured or 0, step_max)
        if step_refused:
            if measured is None and step_max > 0:
                measured = step_max
            break
        if step_max <= 0:
            probe_error = (str(res.get("error") or "").strip()
                           or "probe observed 0 concurrent task.lifecycle starts at N=%d" % n)
            break

    probe_ok = bool(measured is not None and measured > 0)
    fallback_reason = None
    if probe_ok:
        limit = int(measured)
        source = "probe"
    else:
        if not probe_error:
            probe_error = "probe did not measure a positive sub-agent limit"
        fallback_reason = probe_error
        raw_cfg = _cfg_get(cfg, "muse_max_concurrent_agents", None)
        cfg_override = None
        if not isinstance(raw_cfg, bool):
            try:
                cfg_override = int(raw_cfg)
            except (TypeError, ValueError):
                cfg_override = None
        if prior_measured is not None and prior_measured.get("limit"):
            limit = int(prior_measured["limit"])
            source = "last_measured"
        elif cfg_override is not None and cfg_override > 0:
            limit = cfg_override
            source = "config"
        else:
            limit = _default_agent_limit()
            source = "default"

    cost_val = round(total_cost, 6) if cost_known else None
    state_record = {
        "timestamp": timestamp,
        "muse_version": version,
        "model": probe_model,
        "n_tried": n_tried,
        "steps": step_results,
        "result": {
            "limit": limit,
            "measured_limit": int(measured) if probe_ok else None,
            "source": source,
            "probe_ok": probe_ok,
            "probe_error": fallback_reason,
        },
        "limit": limit,
        "source": source,
        "probe_ok": probe_ok,
        "probe_error": fallback_reason,
        "tokens_in": total_tokens_in,
        "cache_read_tokens": total_cache_read,
        "tokens_out": total_tokens_out,
        "cost_usd": cost_val,
        "cost_known": cost_known,
    }
    if probe_ok:
        state_record["measured_limit"] = int(measured)
    elif prior_measured is not None and prior_measured.get("limit"):
        state_record["measured_limit"] = int(prior_measured["limit"])
    state_path = _write_muse_concurrency_state(cfg, state_record)
    return {
        "limit": limit,
        "source": source,
        "vendor": "muse",
        "probe_ok": probe_ok,
        "probe_failed": not probe_ok,
        "probe_error": fallback_reason,
        "measured_limit": int(measured) if probe_ok else None,
        "timestamp": timestamp,
        "muse_version": version,
        "model": probe_model,
        "n_tried": n_tried,
        "steps": step_results,
        "state_path": state_path,
        "tokens_in": total_tokens_in,
        "cache_read_tokens": total_cache_read,
        "tokens_out": total_tokens_out,
        "estimated_cost_usd": cost_val,
        "priced_cost_subtotal_usd": round(total_cost, 6),
        "cost_known": cost_known,
    }


def get_concurrency(cfg=None, **kwargs):
    """Convenience wrapper returning just the effective limit as an int."""
    return read_muse_limit(cfg, **kwargs)["limit"]


def note_limit_error(cfg=None, source="limit_error"):
    """Record a limit/429 backoff event and suggest half the limit."""
    previous = read_muse_limit(cfg)["limit"]
    suggested = max(1, previous // 2)
    try:
        import datetime as _dt
        recorded_at = _dt.datetime.now(
            _dt.timezone.utc).isoformat(timespec="seconds")
    except Exception:
        recorded_at = ""
    record = {"recorded_at": recorded_at, "source": source,
              "previous_limit": previous, "suggested_limit": suggested}
    path = None
    raw = _cfg_get(cfg, "state_dir", "")
    if raw:
        try:
            directory = Path(os.path.expanduser(str(raw)))
            target = directory / MUSE_CONCURRENCY_STATE_FILENAME
            directory.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".tmp")
            tmp.write_text(json.dumps(record, indent=2, sort_keys=True)
                           + "\n", encoding="utf-8")
            os.replace(str(tmp), str(target))
            path = str(target)
        except OSError:
            path = None
    return {"suggested_limit": suggested, "recorded_at": recorded_at,
            "path": path, "previous": previous}


def _muse_session_ids(muse_bin=DEFAULT_MUSE_BIN, timeout=20.0):
    """Session ids ``muse sessions`` knows (resumable).

    Verified against the real CLI: ``muse sessions --json`` prints one
    JSON object, ``{"sessions": [...]}``, with ``sessionId`` per entry.
    Returns ``None`` when the registry cannot be listed at all -- the
    caller must then treat the session as unverified rather than assume
    it exists.
    """
    try:
        proc = subprocess.run(
            [str(muse_bin or DEFAULT_MUSE_BIN), "sessions",
             "--json"],
            env=worker_env.child_env("muse"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=timeout)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except Exception:
        return None
    if isinstance(data, dict):
        for key in ("sessions", "ids", "items"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            return None
    if not isinstance(data, list):
        return None
    known = set()
    for item in data:
        if isinstance(item, dict):
            for key in ("id", "session_id", "sessionId"):
                value = item.get(key)
                if isinstance(value, str) and value:
                    known.add(value)
                    break
        elif isinstance(item, str) and item:
            known.add(item)
    return known


def _validate_muse_session(session_id, session_lister=None,
                           muse_bin=DEFAULT_MUSE_BIN):
    """True only when *session_id* is a running Muse session.

    *session_lister* (a callable returning the iterable of known ids, or
    ``None`` when the listing is unavailable) is the injectable check for
    tests/fakes.  Anything unverifiable counts as not running: the CLI
    transparently continues a stopped session (and adopts an unknown id
    fresh) when ``--session-id`` is passed, so a miss here only selects
    the post-run observed labelling, never a resume probe or a fresh
    fallback.
    """
    if not session_id:
        return False
    if session_lister is None:
        def session_lister():
            return _muse_session_ids(muse_bin=muse_bin)
    try:
        known = session_lister()
    except Exception:
        return False
    if known is None:
        return False
    return str(session_id) in {str(item) for item in known}


def _effective_sandbox(role, disable_write=None, disable_shell=None,
                       cfg=None):
    """Sandbox record from the EFFECTIVE flags, not the role.

    Explicit ``disable_write`` and connector policy (``cfg``) are
    floors the role defaults cannot lift: role defaults fill only
    ``None``.  Reviewer/probe roles are always read-only, matching the
    forcing in :func:`execute`.
    """
    if _role_flags(role)["disable_write"]:
        return "read-only"
    value = disable_write
    if value is None and cfg is not None:
        raw = _cfg_get(cfg, "muse_disable_write", None)
        if raw is not None:
            value = bool(raw)
    if value is None:
        value = _role_flags(role)["disable_write"]
    return "read-only" if value else "workspace-write"


def _noise_output(rel):
    low = str(rel).replace("\\", "/").lower()
    parts = low.split("/")
    if ".muse" in parts:
        return True
    base = low.rsplit("/", 1)[-1]
    if base in (".ds_store",):
        return True
    if base.startswith((".fake", ".dsh-tmp-")):
        return True
    return base.endswith((".pyc", ".pyo", ".tmp"))


def _scan_outputs(workspace, started, slack=_OUTPUT_SLACK):
    root = Path(workspace)
    try:
        return sorted(
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file() and path.stat().st_mtime >= started - slack
            and not _noise_output(path.relative_to(root).as_posix())
        )[:_MAX_OUTPUT_FILES]
    except Exception:
        return []


def _stderr_path():
    handle = tempfile.NamedTemporaryFile(
        prefix="muse-stderr-", suffix=".log", delete=False)
    path = handle.name
    handle.close()
    return path


def _read_tail(path, limit=3000):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    return text[-limit:]


def _kill_process(proc):
    """SIGKILL proc's whole descendant tree, not just its process group.

    Descendants are snapshotted BEFORE any signal (a reaped leader
    reparents its children and the ppid trail is lost) and signalled
    individually, so a grandchild that moved into its own session
    (``setsid``/``setpgid``) is reached even though ``killpg`` cannot see
    it.  Never walks or signals a pid the Popen has already reaped
    (``returncode`` set): that pid may already have been reused.
    """
    if proc is None:
        return
    if getattr(proc, "returncode", None) is not None:
        return
    if os.name == "nt":
        if _platforms is not None:
            try:
                _platforms.terminate_tree(proc.pid, timeout=5.0)
                return
            except Exception:
                pass
        try:
            proc.kill()
        except Exception:
            pass
        return
    if _platforms is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return
    try:
        doomed = _platforms.descendant_pids(proc.pid)
    except Exception:
        doomed = []
    try:
        _platforms.kill_tree(proc.pid, force=True, descendants=doomed)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _popen_kwargs():
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _is_subagent_operation(operation):
    low = str(operation or "").lower()
    return ("agent" in low or "delegate" in low or "subagent" in low
            or "spawn" in low)


def execute(cfg, workspace, task, model=None, role="builder",
            session_id=None, session_lister=None, reasoning_effort=None,
            max_model_steps=None, approval_mode=None,
            permission_profile=None, trust_workspace=None,
            disable_write=None, disable_shell=None, progress_cb=None,
            cancel_check=None, timeout=None, muse_bin=None,
            live_usage_cb=None, proc_cb=None, contributor_ok=None):
    """Run one ``muse exec --json`` job and return a harness result dict.

    Streams JSONL envelopes off stdout, sums ``run.usage`` models,
    scans the workspace for changed files, classifies vendor errors and
    honours ``timeout`` / ``cancel_check``.  Lines already received when
    a timeout/cancel break fires are still processed (bounded drain)
    before the result is finalized, so streamed usage is never dropped.
    Cancel kills the whole
    process tree (``platforms.kill_tree`` over a pre-signal
    ``descendant_pids`` snapshot, so a ``setsid`` grandchild is reaped
    too; ``terminate_tree`` on Windows).

    Resume: ``session_id`` is validated via ``muse sessions --json``
    (running sessions) before ``--session-id`` is passed.  A stopped
    session is absent from that list yet still continued transparently
    by ``muse exec --session-id`` -- verified on Muse Code 1.4.24: the
    continuation keeps the same session stream id with the first
    envelope at ``sequence`` 2 (see
    ``tests/fixtures/muse/muse-1.4.24-stopped-continue.jsonl``), while a
    fresh session starts at 1 and an unknown id is adopted fresh under
    the requested id (exit 0).  There is deliberately NO ``muse resume
    <ref>`` headless probe: ``resume`` opens the interactive session
    and never exits 0 without a terminal (``Failed to initialize input
    reader``), so it cannot establish resumability.  ``session_resume``
    records ``"resumed"`` (running-list hit, or an observed
    continuation: same stream id, first sequence > 1), ``"adopted"``
    (the CLI started a fresh log under the requested id),
    ``"failed"`` (the run with the requested id errored) or ``"none"``
    (no id was passed).  ``proc_cb`` receives the live Popen so
    registries can tree-kill it on cancel.

    Sandbox policy floor: explicit ``disable_write`` / ``disable_shell``
    / ``trust_workspace`` / ``permission_profile`` are floors the role
    defaults cannot lift (role defaults fill only ``None``), and the
    ``sandbox`` record reflects the EFFECTIVE flags, not the role.
    """
    started = time.time()
    try:
        workspace = _platforms.canonical_path(
            str(workspace)) if _platforms is not None else os.path.abspath(
                str(workspace))
    except Exception:
        workspace = str(workspace)
    model = (model or _cfg_text(cfg, "muse_default_model", "")
             or DEFAULT_MODEL)
    binary = muse_bin or _cfg_text(cfg, "muse_bin", "") or DEFAULT_MUSE_BIN
    if is_contributor_model(model) and not _contributor_ok(
            cfg, explicit=contributor_ok):
        # Default-off gate: refuse before any session check or launch so
        # an unapproved contributor model never runs.
        return _result(
            status="error", answer=None, exit_code=None,
            error=contributor_refusal(model), tools={},
            events_count=0, outputs=[], started=started, stderr_tail="",
            tokens={"input": 0, "cache_read": 0, "cache_write": 0,
                    "output": 0, "reasoning": 0},
            saw_usage=False, model=model, cfg=cfg, role=role,
            session_resume="none", transport_session_id=None,
            provider_id="", contributor=True,
            warnings=_contributor_warnings(model, cfg, contributor_ok),
            usage_models={}, subagent_spawns=0,
            sandbox=_effective_sandbox(role, disable_write, disable_shell,
                                      cfg))
    session_resume = "none"
    effective_session = session_id
    effective_task = task
    provisional_resume = False
    if reasoning_effort is None:
        reasoning_effort = _cfg_get(cfg, "muse_reasoning_effort", None) or None
    if max_model_steps is None:
        max_model_steps = _cfg_get(cfg, "muse_max_model_steps", None)
    if approval_mode is None:
        approval_mode = _cfg_text(cfg, "muse_approval_mode", "") or None
    if permission_profile is None:
        permission_profile = _cfg_text(cfg, "muse_permission_profile",
                                       "") or None
    if trust_workspace is None:
        raw_trust = _cfg_get(cfg, "muse_trust_workspace", None)
        if raw_trust is not None:
            trust_workspace = bool(raw_trust)
    if disable_write is None:
        raw_dw = _cfg_get(cfg, "muse_disable_write", None)
        if raw_dw is not None:
            disable_write = bool(raw_dw)
    if disable_shell is None:
        raw_ds = _cfg_get(cfg, "muse_disable_shell", None)
        if raw_ds is not None:
            disable_shell = bool(raw_ds)
    if _role_flags(role)["disable_write"]:
        # Reviewer/probe roles are always read-only: production config
        # defaults (muse_disable_write/muse_disable_shell false) must not
        # suppress the restriction flags the record reports as read-only.
        disable_write = True
        disable_shell = True
    effective_sandbox = _effective_sandbox(role, disable_write,
                                          disable_shell, cfg)
    # Adapter-owned files the worker did not author (long-prompt file):
    # the harness excludes these from per-worker write verification.
    try:
        _prompt_owned = _prompt_file_for(effective_task, workspace)
        owned_files = [_prompt_owned] if _prompt_owned else []
    except Exception:
        owned_files = []
    try:
        argv = build_argv(
            effective_task, workspace, model, role=role,
            session_id=effective_session, reasoning_effort=reasoning_effort,
            max_model_steps=max_model_steps, approval_mode=approval_mode,
            permission_profile=permission_profile,
            trust_workspace=trust_workspace, disable_write=disable_write,
            disable_shell=disable_shell, muse_bin=binary)
    except (ValueError, AssertionError) as exc:
        return _result(
            status="error", answer=None, exit_code=None,
            error="invalid muse invocation: %s" % exc, tools={},
            events_count=0, outputs=[], started=started, stderr_tail="",
            tokens={"input": 0, "cache_read": 0, "cache_write": 0,
                    "output": 0, "reasoning": 0},
            saw_usage=False, model=model, cfg=cfg, role=role,
            session_resume="failed" if session_id is not None else "none",
            transport_session_id=None, provider_id="", contributor=False,
            warnings=[], usage_models={}, subagent_spawns=0,
            sandbox=effective_sandbox, stop_reason="launch_error")

    if session_id:
        if _validate_muse_session(session_id, session_lister=session_lister,
                                  muse_bin=binary):
            session_resume = "resumed"
        else:
            # No `muse resume` probe: the real 1.4.24 CLI never exits 0
            # headless (`Failed to initialize input reader`).  Pass
            # --session-id regardless -- the CLI continues a stopped
            # session transparently and adopts an unknown id fresh --
            # and label the outcome after the run from the observed
            # stream (same stream id, first sequence > 1 means the
            # prior log continued).
            provisional_resume = True

    tools = {}
    events_count = 0
    first_sequence = None
    deltas = []
    terminal_text = None
    session_from_events = None
    provider_from_events = ""
    model_from_events = ""
    tokens = {"input": 0, "cache_read": 0, "cache_write": 0, "output": 0,
              "reasoning": 0}
    usage_models = {}
    usage_snapshots = {}
    saw_usage = False
    subagent_spawns = 0
    task_links = 0
    timed_out = False
    cancelled = False
    stop_reason = None
    live_stop = None
    exit_code = None
    stderr_file_path = _stderr_path()
    stderr_tail = ""

    proc = None
    try:
        try:
            stderr_handle = open(stderr_file_path, "w", encoding="utf-8")
        except Exception:
            stderr_handle = subprocess.DEVNULL
        try:
            proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=stderr_handle,
                env=worker_env.child_env("muse"), text=True, bufsize=1,
                **_popen_kwargs())
        except OSError as exc:
            try:
                stderr_handle.close()
            except Exception:
                pass
            return _result(
                status="error", answer=None, exit_code=None,
                error="failed to start muse: %s" % exc, tools=tools,
                events_count=events_count, outputs=[], started=started,
                stderr_tail="", tokens=tokens, saw_usage=False,
                model=model, cfg=cfg, role=role,
                session_resume=("failed" if provisional_resume
                                else session_resume),
                transport_session_id=None,
                provider_id="", contributor=is_contributor_model(model),
                warnings=_contributor_warnings(model, cfg, contributor_ok),
                usage_models={}, subagent_spawns=0,
                sandbox=effective_sandbox, stop_reason="launch_error")
        try:
            stderr_handle.close()
        except Exception:
            pass
        if proc_cb is not None:
            try:
                proc_cb(proc)
            except Exception:
                pass

        queue_ = queue.Queue()

        def _pump(stream):
            try:
                for raw in iter(stream.readline, ""):
                    queue_.put(raw)
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass
                queue_.put(_SENTINEL)

        thread = threading.Thread(target=_pump, args=(proc.stdout,),
                                  daemon=True)
        thread.start()
        deadline = (started + float(timeout)) if timeout else None

        def _handle_line(line):
            # Process one stdout line exactly as the live loop would:
            # parse, observe for the live cost guard, and fold usage,
            # deltas, tool and task events into the result accumulators.
            # Used by the live loop and by the post-break drain alike so
            # a timeout/cancel can never silently drop received events.
            nonlocal events_count, first_sequence, live_stop, task_links
            nonlocal subagent_spawns, terminal_text, saw_usage
            nonlocal provider_from_events, model_from_events
            nonlocal session_from_events
            raw = None
            try:
                raw = json.loads(line)
            except Exception:
                raw = None
            if raw is not None:
                events_count += 1
            if first_sequence is None and isinstance(raw, dict):
                seen_seq = raw.get("sequence")
                if type(seen_seq) is int:
                    first_sequence = seen_seq
            parsed = parse_event(raw if isinstance(raw, dict) else line)
            if live_usage_cb is not None:
                try:
                    live_stop = live_usage_cb(
                        raw if isinstance(raw, dict) else line, parsed)
                except Exception:
                    live_stop = None
            kind = parsed.get("kind")
            if kind == "delta":
                if parsed.get("text"):
                    deltas.append(parsed["text"])
            elif kind == "tool_result":
                tools[parsed.get("call_id") or "tool"] = 1
                if progress_cb:
                    progress_cb("%s: tool result, %d events, %d s" % (
                        role, events_count, round(time.time() - started)))
            elif kind == "task":
                name = (parsed.get("operation")
                        or parsed.get("task_kind") or "task")
                tools[name] = tools.get(name, 0) + 1
                if _is_subagent_operation(parsed.get("operation")):
                    subagent_spawns += 1
                if progress_cb:
                    progress_cb("%s: %d task event(s), last: %s, %d s"
                                % (role, sum(tools.values()), name,
                                   round(time.time() - started)))
            elif kind == "task_linked":
                task_links += 1
                if task_links > 1:
                    # First link is the lead run's own task stream;
                    # further links are delegated agent runs.
                    subagent_spawns += 1
            elif kind == "terminal":
                if parsed.get("text"):
                    terminal_text = parsed["text"]
            elif kind == "usage":
                for entry in parsed.get("models") or []:
                    key = entry.get("model") or model
                    bucket, _delta = fold_usage(
                        usage_snapshots.get(key), entry)
                    usage_models[key] = bucket
                    usage_snapshots[key] = dict(bucket)
                saw_usage = True
            elif kind == "model":
                if parsed.get("provider_id"):
                    provider_from_events = parsed["provider_id"]
                if parsed.get("model_id"):
                    model_from_events = parsed["model_id"]
            if parsed.get("session_id") and not session_from_events:
                session_from_events = parsed.get("session_id")

        while True:
            line = None
            try:
                line = queue_.get(timeout=_POLL_SECONDS)
            except queue.Empty:
                line = None
            if line is _SENTINEL:
                break
            if line is not None and str(line).strip():
                _handle_line(line)
            if live_stop:
                stop_reason = "budget" if live_stop == "budget" else "cancelled"
                cancelled = True
                _kill_process(proc)
                break
            if cancel_check is not None:
                try:
                    wants_stop = bool(cancel_check())
                except Exception:
                    wants_stop = False
                if wants_stop:
                    stop_reason = "cancelled"
                    cancelled = True
                    _kill_process(proc)
                    break
            if deadline is not None and time.time() >= deadline:
                timed_out = True
                stop_reason = "timeout"
                _kill_process(proc)
                break

        # R4A5: the pump thread usually ran ahead of this loop.  After a
        # timeout/cancel break, queued-but-unprocessed lines (including a
        # last-gasp run.usage burst) are still processed -- never silently
        # dropped -- before the result is finalized.  Bounded and
        # non-blocking: only lines already received are handled, and a
        # stop decision already taken is never revisited here (a live
        # stop raised while draining only feeds the guard's ledger view).
        try:
            _drained = 0
            while _drained < 100000:
                try:
                    _spare = queue_.get_nowait()
                except queue.Empty:
                    break
                if _spare is _SENTINEL:
                    break
                if _spare is not None and str(_spare).strip():
                    _handle_line(_spare)
                _drained += 1
        except Exception:
            pass

        try:
            proc.wait(timeout=10)
        except Exception:
            _kill_process(proc)
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        exit_code = proc.returncode
    finally:
        stderr_tail = _read_tail(stderr_file_path)
        try:
            os.unlink(stderr_file_path)
        except Exception:
            pass

    outputs = _scan_outputs(workspace, started)
    if terminal_text is not None:
        final_text = terminal_text
    elif deltas:
        final_text = "".join(deltas)
    else:
        final_text = None
    stderr_markers = (stderr_tail or "").lower()
    untrusted = (UNTRUSTED_DELEGATION_MARKER in stderr_markers
                 or ("untrusted" in stderr_markers
                     and "delegation" in stderr_markers))
    if untrusted:
        classification = classify_error(stderr_tail[-1500:])
        error_text = "%s. %s" % (stderr_tail[-1500:].strip(),
                                 classification["remedy"])
        status = "error"
        if stop_reason is None:
            stop_reason = classification["class"]
            if stop_reason not in ("auth", "quota", "usage", "transient",
                                   "permission"):
                stop_reason = "error"
    elif stop_reason == "budget":
        error_text = "stopped at the whole-job cost ceiling"
        status = "stopped"
    elif exit_code == 0 and final_text is not None:
        error_text = None
        status = "ok"
    elif cancelled:
        error_text = "cancelled by client"
        status = "stopped"
    elif timed_out:
        error_text = "timed out after %s s" % timeout
        status = "error"
    else:
        status = "error"
        raw_error = (stderr_tail[-1500:] if exit_code else None) or (
            "muse exited with code %s" % exit_code)
        classification = classify_error(raw_error)
        error_text = "%s. %s" % (raw_error.strip(),
                                 classification["remedy"])
        if stop_reason is None:
            stop_reason = classification["class"]
            if stop_reason not in ("auth", "quota", "usage", "transient",
                                   "permission"):
                stop_reason = "error"
    if provisional_resume and session_id and status == "ok" \
            and exit_code == 0:
        # The id was absent from the running list, so the run carried
        # --session-id without knowing whether the CLI would continue a
        # stopped log or adopt the id fresh.  Real 1.4.24 numbering
        # decides: a continuation keeps the requested stream id with the
        # first envelope past sequence 1; a fresh log starts at 1.
        if (first_sequence is not None and first_sequence > 1
                and (session_from_events or "") == str(session_id)):
            session_resume = "resumed"
        else:
            session_resume = "adopted"
    elif provisional_resume and session_id:
        session_resume = "failed"
    if status == "error" and stop_reason is None:
        stop_reason = "error"
    if stop_reason is None:
        stop_reason = "ok" if status == "ok" else "error"
    stalled = bool(timed_out and events_count == 0)
    for key, bucket in usage_models.items():
        tokens["input"] += bucket["input"]
        tokens["cache_read"] += bucket["cached"]
        tokens["output"] += bucket["output"]
        tokens["reasoning"] += bucket["reasoning"]
    return _result(
        status=status, answer=final_text, exit_code=exit_code,
        error=error_text, tools=tools, events_count=events_count,
        outputs=outputs, started=started, stderr_tail=stderr_tail,
        tokens=tokens, saw_usage=saw_usage, usage_models=usage_models,
        model=(model_from_events or model), cfg=cfg, role=role,
        stalled=stalled, timed_out=timed_out, stop_reason=stop_reason,
        transport_session_id=(session_from_events
                              or (session_id
                                  if session_resume in ("resumed", "adopted")
                                  else None)),
        session_resume=session_resume,
        provider_id=(provider_from_events or MUSE_PROVIDER_ID),
        contributor=is_contributor_model(model_from_events or model),
        warnings=_contributor_warnings(model_from_events or model, cfg,
                                      contributor_ok),
        subagent_spawns=subagent_spawns, sandbox=effective_sandbox,
        owned_files=owned_files)


def _contributor_warnings(model, cfg, contributor_ok):
    if is_contributor_model(model) and not _contributor_ok(
            cfg, explicit=contributor_ok):
        return [contributor_warning(model)]
    return []


def _result(status, answer, exit_code, error, tools, events_count, outputs,
            started, stderr_tail, tokens, saw_usage, model, cfg, role,
            session_resume, transport_session_id, provider_id,
            contributor, warnings, usage_models, timed_out=False,
            stalled=False, stop_reason=None, subagent_spawns=0,
            sandbox=None, owned_files=None):
    """Assemble the harness-compatible execution dict.

    ``usage_models`` is required (pass ``{}`` when nothing streamed) so
    no caller can silently drop streamed ``run.usage`` buckets through
    a default: a timeout/cancel path must hand over the live mapping.

    Cost is priced from the Muse price table (``cost_source:
    "price_table"``) over every ``run.usage`` model row; any unpriced
    model makes the whole cost unknown -- ``cost_known`` False and
    ``estimated_cost_usd`` None, never 0.0 with known True.

    ``sandbox`` is the policy-floor record from the EFFECTIVE flags
    (see :func:`_effective_sandbox`); when ``None`` it falls back to
    the role default.
    """
    total_cost = 0.0
    if not saw_usage and not usage_models:
        cost, cost_known = None, False
        cost_source = "unknown"
        tokens_out = {"input": None, "cache_read": None, "cache_write": None,
                      "output": None, "reasoning": None, "total": None}
        usage = None
        # R4A5: `muse exec` emits run.usage just before the terminal
        # event -- repeated events, when present, are treated as
        # cumulative snapshots per the fixture aggregate shape (see
        # fold_usage) -- a run stopped earlier (timeout/cancel/error)
        # has no usage to report.  Say so explicitly instead of leaving
        # the next investigator with bare nulls.
        if timed_out or str(stop_reason or "").lower() == "timeout":
            usage_unknown_reason = (
                "muse run ended before the terminal run.usage event "
                "(timeout); usage is emitted once at completion")
        elif str(status or "").lower() == "stopped" or str(
                stop_reason or "").lower() == "cancelled":
            usage_unknown_reason = (
                "muse run ended before the terminal run.usage event "
                "(cancelled); usage is emitted once at completion")
        else:
            usage_unknown_reason = "no run.usage event was observed"
    else:
        usage_unknown_reason = None
        if not saw_usage and usage_models:
            # R4A5: a timeout/cancel path reported no usage flag after
            # run.usage events streamed; recover the streamed totals
            # instead of recording null tokens and null cost.
            for _bucket in usage_models.values():
                tokens["input"] = (tokens.get("input", 0)
                                   + _bucket["input"])
                tokens["cache_read"] = (tokens.get("cache_read", 0)
                                        + _bucket["cached"])
                tokens["output"] = (tokens.get("output", 0)
                                    + _bucket["output"])
                tokens["reasoning"] = (tokens.get("reasoning", 0)
                                       + _bucket["reasoning"])
        prices = _price_table(cfg)
        total_cost = 0.0
        priced = bool(usage_models)
        for name, bucket in (usage_models or {}).items():
            entry_cost, known = _estimate_cost(
                _model_prices(prices, name), bucket["input"],
                bucket["cached"], bucket["output"])
            if not known:
                priced = False
                continue
            total_cost += entry_cost
        if priced:
            cost, cost_known = round(total_cost, 6), True
            cost_source = "price_table"
        else:
            cost, cost_known = None, False
            cost_source = "unknown"
        tokens_out = dict(tokens)
        tokens_out["cache_write"] = tokens.get("cache_write", 0)
        tokens_out["total"] = (tokens["input"] + tokens["cache_read"]
                               + tokens_out["cache_write"] + tokens["output"]
                               + tokens["reasoning"])
        usage = {
            "input_tokens": tokens_out["input"],
            "cache_read_tokens": tokens_out["cache_read"],
            "cache_write_tokens": tokens_out["cache_write"],
            "output_tokens": tokens_out["output"],
            "reasoning_tokens": tokens_out["reasoning"],
            "total_tokens": tokens_out["total"],
            "models": [str(model)],
            "estimated_cost_usd": cost,
            "cost_known": bool(cost_known),
        }
    if stop_reason is None:
        stop_reason = "ok" if status == "ok" else "error"
    return {
        "status": status,
        "answer": answer,
        "exit_code": exit_code,
        "error": error,
        "tools_used": dict(tools),
        "subagent_spawns": int(subagent_spawns),
        "events": events_count,
        "output_files": list(outputs),
        "seconds": round(time.time() - started, 1),
        "stderr_tail": stderr_tail,
        "session_logs": [],
        "tokens_in": tokens_out["input"],
        "cache_read_tokens": tokens_out["cache_read"],
        "cache_write_tokens": tokens_out["cache_write"],
        "tokens_out": tokens_out["output"],
        "reasoning_tokens": tokens_out["reasoning"],
        "total_tokens": tokens_out["total"],
        "estimated_cost_usd": cost,
        "priced_cost_subtotal_usd": round(total_cost, 6),
        "cost_source": cost_source,
        "cost_known": bool(cost_known),
        "models": [str(model)],
        "usage": usage,
        "usage_unknown_reason": usage_unknown_reason,
        "stalled": bool(stalled),
        "timed_out": bool(timed_out),
        "stop_reason": stop_reason,
        "transport": "muse",
        "transport_session_id": transport_session_id,
        "session_resume": session_resume,
        "sandbox": (sandbox if sandbox is not None
                    else ("read-only"
                          if _role_flags(role)["disable_write"]
                          else "workspace-write")),
        "os_sandbox": {"wrapped": False, "kind": "none",
                       "reason": "muse manages its own sandbox"},
        "provider_id": provider_id or MUSE_PROVIDER_ID,
        "contributor": bool(contributor),
        "warnings": list(warnings or []),
        "owned_files": list(owned_files or []),
    }


class MuseServer:
    """Lifecycle supervisor for ``muse`` executions.

    Unlike the MiMo worker there is no ``muse serve`` loopback listener:
    this class tracks the live ``muse exec`` processes of one workspace
    (one sandbox preset) so cancel/stop can tree-kill them.  ``start``
    validates the binary (``muse --version``); ``attach_proc`` registers
    a running Popen (also wired via ``execute(proc_cb=...)``); ``stop``
    SIGTERMs the descendant trees then SIGKILLs survivors
    (``platforms.kill_tree`` over a pre-signal ``descendant_pids``
    snapshot -- a ``setsid`` grandchild is reaped too;
    ``terminate_tree`` on Windows); ``cleanup`` is idempotent.
    """

    def __init__(self, cfg, muse_bin=None, workspace=None,
                 sandbox="workspace-write"):
        self.cfg = cfg
        self.muse_bin = (muse_bin or _cfg_text(cfg, "muse_bin", "")
                         or DEFAULT_MUSE_BIN)
        self.workspace = workspace
        self.preset = str(sandbox or "workspace-write")
        self._procs = []
        self._started = False

    def start(self):
        """Validate the ``muse`` binary; raises on failure."""
        if self._started:
            raise RuntimeError("MuseServer already started")
        try:
            proc = subprocess.run(
                [str(self.muse_bin), "--version"],
                env=worker_env.child_env("muse"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True, timeout=20.0)
        except Exception as exc:
            raise RuntimeError("muse binary not usable: %s" % exc)
        if proc.returncode != 0:
            raise RuntimeError("muse --version failed: %s"
                               % (proc.stderr or proc.stdout or "").strip())
        self._started = True
        return True

    def attach_proc(self, proc):
        """Register a live Popen for later tree-kill on :meth:`stop`."""
        if proc is not None:
            self._procs.append(proc)

    def ready(self):
        """True when started and no tracked process has failed."""
        if not self._started:
            return False
        for proc in list(self._procs):
            try:
                if proc.poll() is not None and proc.returncode not in (
                        None, 0):
                    return False
            except Exception:
                continue
        return True

    def ping(self, timeout=45.0):
        """Probe the Muse target; ``ok`` when the answer contains READY."""
        if not self._started:
            self.start()
        return ping(self.cfg, muse_bin=self.muse_bin, timeout=timeout)

    def stop(self, timeout=5.0):
        """Tree-kill every tracked process; never signals our own group."""
        for proc in list(self._procs):
            if getattr(proc, "returncode", None) is not None:
                continue
            try:
                if proc.poll() is not None:
                    continue
            except Exception:
                continue
            if os.name == "nt":
                if _platforms is not None:
                    try:
                        _platforms.terminate_tree(proc.pid,
                                                  timeout=timeout)
                        continue
                    except Exception:
                        pass
                try:
                    proc.terminate()
                except Exception:
                    pass
                continue
            if _platforms is not None:
                try:
                    descendants = _platforms.descendant_pids(proc.pid)
                except Exception:
                    descendants = []
                try:
                    _platforms.kill_tree(proc.pid, grace=float(timeout),
                                         alive=(lambda _pid, _p=proc:
                                                _p.poll() is None),
                                         descendants=descendants)
                    continue
                except Exception:
                    pass
            try:
                _kill_process(proc)
            except Exception:
                pass
        try:
            for proc in list(self._procs):
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
        finally:
            self._procs = []

    def cleanup(self):
        """Idempotent teardown for finally/crash paths."""
        try:
            self.stop()
        except Exception:
            pass
        self._started = False


def ping(cfg, model=None, muse_bin=None, timeout=45.0):
    """Probe a Muse target; ``ok`` when the answer contains READY."""
    probe_model = (model or _cfg_text(cfg, "muse_probe_model", "")
                   or DEFAULT_PROBE_MODEL)
    tmp_root = tempfile.mkdtemp(prefix="muse-ping-")
    try:
        result = execute(
            cfg, tmp_root, "Reply with exactly READY and nothing else.",
            model=probe_model, role="probe", muse_bin=muse_bin,
            timeout=timeout)
    finally:
        try:
            import shutil as _shutil
            _shutil.rmtree(tmp_root, ignore_errors=True)
        except Exception:
            pass
    answer = result.get("answer")
    answer_text = "" if answer is None else str(answer)
    return {"ok": "READY" in answer_text,
            "answer": answer_text,
            "error": result.get("error")}


def resume(cfg, workspace, task, session_id, session_lister=None, **kwargs):
    """Resume a Muse session, falling back to a fresh session when needed.

    The session id is validated via ``muse sessions --json`` before
    ``--session-id`` is passed; when it is absent (stopped sessions are
    not listed) ``muse resume <session-ref>`` is attempted, and only on
    probe failure does the run start a fresh session with the
    continue-from-workspace prompt instead of letting the CLI abort.
    """
    return execute(cfg, workspace, task, session_id=session_id,
                   session_lister=session_lister, **kwargs)
