"""MiMo Code worker adapter: run, parse, errors, sessions, serve/attach, ping.

Drives the ``mimo`` CLI (``mimo run --format json``) as a second-vendor
CrewForeman worker.  The public API mirrors the contract pinned in
MIMO_PLAN.md: ``is_mimo_target``, ``build_argv``, ``parse_event``,
``classify_error``, ``execute``, ``MimoServer`` and ``ping``.

Event schema -- CANONICAL shape, verified on mimo 0.1.17 (recorded lines in
``tests/fixtures/mimo/``).  Every event carries a top-level ``type``,
``timestamp`` (ms) and ``sessionID``, plus a ``part`` object (everything
except ``error``, which has none):

- ``text``: ``part.text`` and ``part.time.{start,end}``.
- ``step_start``: ``part.type == "step-start"``, ``part.snapshot``.
- ``step_finish``: ``part.reason`` (``tool-calls`` | ``stop``),
  ``part.tokens`` = ``{total, input, output, reasoning, cache: {read,
  write}}`` (``cache`` is a DICT, not an int) and ``part.cost`` = the CLI's
  own USD cost for that step.
- ``tool_use``: ``part.tool``, ``part.callID``,
  ``part.state.{status, input, output, metadata, title}``; subagents are
  ``tool == "actor"`` with ``state.input.operation.action == "spawn"``.
- ``error``: top-level ``error.name`` and
  ``error.data.{message, statusCode, isRetryable, metadata}``.

:func:`parse_event` never raises and also accepts the older
``{"type": ..., "data": {...}}`` payload (legacy inline fakes) as a
tolerant fallback; the canonical ``part`` fields win when both are present.

Normalised event contract (keys of the dict :func:`parse_event` returns):

- every event: ``kind`` (``text`` | ``step_start`` | ``step_finish`` |
  ``tool_use`` | ``error`` | ``session`` | ``other``) and ``session_id``
  when known (top-level ``sessionID``, ``part.sessionID``, legacy
  spellings).
- text: ``text``, ``time`` (``{start, end}`` ms, or ``None``).
- step_start: ``name``, ``snapshot``.
- step_finish: ``name``, ``reason``, ``cost`` (float or ``None``),
  ``tokens`` = ``{total, input, output, reasoning, cache_read,
  cache_write}`` -- ``cache.read`` (or a legacy int ``cache``) maps to
  ``cache_read``, ``cache.write`` to ``cache_write``.
- tool_use: ``name``, ``status``, ``input``, ``call_id``.
- error: ``message``, ``status_code``, ``error_name``, ``is_retryable``.

:func:`execute` returns the concatenation of all text parts as the final
answer (joined with a blank line: the stream carries one ``text`` part per
assistant message part, so narrate-then-answer runs keep both -- a single
text part is returned unchanged).  Usage sums every ``step_finish`` and
``total_tokens`` is the sum of the five token counters.  Cost prefers the
CLI-reported ``part.cost`` sum (``cost_source: "vendor"``), else the price
table (``cost_source: "price_table"``), else unknown (``cost_known``
False, ``estimated_cost_usd`` None -- never 0.0 with known True).

Permission config is delivered through the ``MIMOCODE_CONFIG_CONTENT`` env
var (a JSON string the real CLI merges over the project's own
``mimocode.jsonc``); :func:`execute` never writes the config into the
workspace unless ``write_config_file=True`` (debugging opt-in).  With
``--attach`` the tools run inside the ``mimo serve`` process, so the config
belongs in the server env: :class:`MimoServer` is bound to ONE normalized
preset and :func:`execute` refuses a missing or mismatched ``attach_server``.
"""

import base64
import json
import math
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from . import mimo_permissions
except ImportError:  # standalone use / W2 not packaged yet
    mimo_permissions = None

from . import budget, worker_env

try:
    from . import platforms as _platforms
except ImportError:  # standalone use
    _platforms = None


DEFAULT_MIMO_BIN = "mimo"
DEFAULT_MODEL = "xiaomi/mimo-v2.6-pro"
DEFAULT_PROBE_MODEL = "xiaomi/mimo-v2.6-flash"
MIMO_VENDOR = "Xiaomi (MiMo)"

# Case-insensitive substring aliases that resolve a provider/model/vendor
# label to the MiMo vendor.
MIMO_ALIASES = ("mimo", "xiaomi")

PRESETS = ("read-only", "workspace-write", "danger-full-access")

AUTH_REMEDY = ("Run `mimo providers login` for the `xiaomi` provider (or set "
               "`MIMO_API_KEY` / the provider's API key) and retry.")
LIMIT_REMEDY = ("MiMo concurrency/rate limit reached: reduce parallel agents "
                "and retry; CrewForeman will back off automatically where it "
                "can.")
NETWORK_REMEDY = ("Network failure talking to MiMo: check connectivity and "
                  "retry.")
TRANSIENT_REMEDY = "Transient MiMo error: retry the run."
PERMANENT_REMEDY = ("Permanent MiMo error: inspect the task, model and "
                    "permissions configuration.")
PERMISSION_REMEDY = ("MiMo auto-rejected a permission request (deletes are "
                     "always prompted by mimo and no config key allows them). "
                     "Run MiMo inside the OS sandbox (mimo_os_sandbox auto or "
                     "require), where CrewForeman auto-approves deletes inside "
                     "the workspace only. The run can be resumed.")
QUOTA_REMEDY = ("MiMo account balance is empty: top up at "
               "https://platform.xiaomimimo.com (Account Balance), "
               "then resume")
OPENROUTER_FREE_TIER_REMEDY = (
    "OpenRouter free-model daily cap reached (50 requests/day, "
    "limit_source openrouter_free_tier_daily): wait for the reset and "
    "resume, or switch to a non-free model.")
UNKNOWN_REMEDY = "Unclassified MiMo error: inspect the run output and retry."

# Fallback prices (USD per 1M tokens) matching the pinned MIMO_PRICES table.
# ``api.MIMO_PRICES`` wins when present; cfg ``mimo_prices`` overrides per
# model.  Unknown models stay unpriced on purpose.
_FALLBACK_MIMO_PRICES = {
    "mimo-v2.6-pro": {"input": 0.435, "cache_hit": 0.0036, "output": 0.87},
    "mimo-v2.6-flash": {"input": 0.14, "cache_hit": 0.0036, "output": 0.28},
}

_AUTH_MARKERS = ("unauthorized", "invalid api key", "invalid_api_key",
                 "not logged in", "authentication", "login required",
                 "providers login", "api key missing", "no api key")
_LIMIT_MARKERS = ("rate limit", "ratelimit", "rate_limit", "too many requests",
                  "quota exceeded", "quota_exceeded", "concurrency limit",
                  "max concurrent")
_NETWORK_MARKERS = ("network", "econnreset", "econnrefused", "etimedout",
                    "enotfound", "eai_again", "getaddrinfo", "socket",
                    "connection", "fetch failed", "fetch error", "unreachable",
                    "dns", "certificate", "ssl", "tls", "broken pipe",
                    "no route to host", "offline", "proxy")
_TRANSIENT_MARKERS = ("timeout", "timed out", "temporar", "unavailable",
                      "try again", "retry", "overloaded", "internal error",
                      "internal server error", "bad gateway", "gateway timeout",
                      "flaky", "busy")
_PERMISSION_MARKERS = ("permission requested", "auto-rejecting", "auto-reject")
_QUOTA_MARKERS = ("insufficient account balance", "insufficient balance",
                  "account balance is empty", "out of credit", "top up at",
                  "billing", "payment required", "quota exceeded",
                  "quota_exceeded", "exceeded_current_quota")
_FREE_TIER_MARKERS = ("free-models-per-day", "free_models_per_day",
                      "free_tier_daily", "openrouter_free_tier",
                      "limit_source")
_PERMANENT_MARKERS = ("invalid", "not found", "unsupported", "bad request",
                      "permission denied", "denied", "malformed",
                      "does not exist", "no such", "forbidden", "rejected")

def _sniff_reset(text):
    """Find an ``X-RateLimit-Reset`` value inside message text."""
    match = re.search(r"x-ratelimit-reset\s*[:=]\s*([^\s,;]+)",
                      str(text or ""), re.IGNORECASE)
    if not match:
        return ""
    return match.group(1).rstrip(".,;:)\"'")


def _sniff_limit_source(text):
    """Find a ``limit_source=...`` value inside message text."""
    match = re.search(r"limit_source\s*[:=]\s*([^\s,;]+)",
                      str(text or ""), re.IGNORECASE)
    if not match:
        return ""
    return match.group(1).rstrip(".,;:)\"'")


_RESET_HEADER_NAMES = ("x-ratelimit-reset", "x-rate-limit-reset",
                       "ratelimit-reset")
_LIMIT_SOURCE_HEADER_NAMES = ("limit_source", "limit-source",
                              "x-limit-source", "openrouter-limit-source")


def _header_lookup(headers, names):
    """First value under any of *names* (case-insensitive); else ``""``."""
    if not isinstance(headers, dict):
        return ""
    lowered = {}
    for key, value in headers.items():
        try:
            lowered[str(key).lower()] = value
        except Exception:
            continue
    for name in names:
        value = lowered.get(name)
        if value is None or isinstance(value, bool):
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _headers_reset(headers):
    """Structured ``X-RateLimit-Reset`` (headers win over text sniffing)."""
    return _header_lookup(headers, _RESET_HEADER_NAMES)


def _headers_limit_source(headers):
    """Structured ``limit_source`` (e.g. ``openrouter_free_tier_daily``)."""
    return _header_lookup(headers, _LIMIT_SOURCE_HEADER_NAMES)


_SENTINEL = object()
_MAX_OUTPUT_FILES = 100
_OUTPUT_SLACK = 2.0
_POLL_SECONDS = 0.1

# ``mimo serve`` prints this plain stdout line once it is listening (literal
# prefix; the host part matches --hostname).  With ``--port 0`` it is the only
# way to learn the OS-assigned port.
_READY_LINE_RE = re.compile(r"mimocode server listening on\s+(https?://\S+)")

# Health probe: GET <url>/global/health must answer 2xx.  /healthz returns
# 503 on the real CLI and is never a readiness signal.
_HEALTH_PATH = "/global/health"


def _cfg_get(cfg, key, default=None):
    """Read a config key from a dict-like cfg or an attribute object."""
    if cfg is None:
        return default
    try:
        value = cfg.get(key, default)
    except AttributeError:
        value = getattr(cfg, key, default)
    return default if value is None else value


def _as_int(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _first_str(*values):
    for value in values:
        if isinstance(value, str) and value:
            return value
    return ""


def is_mimo_target(provider="", model="", vendor=""):
    """True when provider/model/vendor resolves to the MiMo vendor."""
    for value in (provider, model, vendor):
        low = str(value or "").lower()
        for alias in MIMO_ALIASES:
            if alias in low:
                return True
    return False


# Automatic model discovery: the installed MiMo CLI is the source of truth.
# Local-safe query only (no network): `mimo models --pure` prints one
# provider/model line per line on stdout. Results (including failures)
# are cached per binary for 300s; any failure returns [] so callers
# fall back to the static allow-list. Never raises.
_MODEL_LIST_CACHE = {}
_MODEL_LIST_TTL = 300.0
_MODEL_LINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
_MODEL_HEADER_TOKENS = frozenset({
    "models", "model", "models:", "model:", "available models",
    "available models:", "provider/model"})
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_OFF_ENV_VALUES = frozenset({"", "0", "false", "no", "off"})


def _mimo_cfg_truthy(value):
    """True for True, a nonzero number, or a 1/true/yes/on string."""
    try:
        if value is True:
            return True
        if value is False or value is None:
            return False
        if isinstance(value, str):
            return value.strip().lower() in _TRUTHY_ENV_VALUES
        return bool(value)
    except Exception:
        return False


def _mimo_env_truthy(name):
    try:
        value = str(os.environ.get(name) or "")
        return value.strip().lower() in _TRUTHY_ENV_VALUES
    except Exception:
        return False


def _mimo_env_blocked(name):
    """True when env *name* is present and not an off value."""
    try:
        value = os.environ.get(name)
        if value is None:
            return False
        return str(value).strip().lower() not in _OFF_ENV_VALUES
    except Exception:
        return False


def _mimo_refresh_allowed(cfg=None, refresh=False):
    """True when a ``--refresh`` retry is opted into and not blocked.

    Opt-in is an explicit ``refresh=True`` argument, cfg
    ``mimo_models_refresh``, or env ``CREWFOREMAN_MIMO_MODELS_REFRESH``
    (1/true/yes/on).  Offline (``CREWFOREMAN_OFFLINE``), CI, and test
    (``PYTEST_CURRENT_TEST`` present) environments always block, and
    the explicit argument does not bypass those gates.  Never raises.
    """
    try:
        if "PYTEST_CURRENT_TEST" in os.environ:
            return False
        if _mimo_env_blocked("CREWFOREMAN_OFFLINE"):
            return False
        if _mimo_env_blocked("CI"):
            return False
        if _mimo_cfg_truthy(refresh):
            return True
        if _mimo_cfg_truthy(_cfg_get(cfg, "mimo_models_refresh", False)):
            return True
        return _mimo_env_truthy("CREWFOREMAN_MIMO_MODELS_REFRESH")
    except Exception:
        return False


def _parse_mimo_model_lines(text):
    """Validate ``mimo models`` lines, dropping bullets and headers."""
    try:
        if isinstance(text, (bytes, bytearray)):
            text = bytes(text).decode("utf-8", "replace")
        lines = str(text or "").splitlines()
    except Exception:
        return []
    models = []
    for line in lines:
        name = line.strip().lstrip("-•* ").strip()
        name = name.lstrip("-•* ").strip()
        if not name:
            continue
        if name.lower() in _MODEL_HEADER_TOKENS:
            continue
        if _MODEL_LINE_RE.match(name) and name not in models:
            models.append(name)
    return models


def _fetch_mimo_models(binary, extra_args, timeout):
    """Run ``mimo models --pure`` once; ``[]`` on any failure."""
    try:
        proc = subprocess.run(
            [binary, "models", "--pure"] + list(extra_args),
            env=worker_env.child_env("mimo"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=timeout)
    except Exception:
        return []
    try:
        if proc.returncode != 0:
            return []
    except Exception:
        return []
    return _parse_mimo_model_lines(getattr(proc, "stdout", ""))


def list_models(cfg=None, mimo_bin=None, timeout=10.0, refresh=False):
    """Return model ids from ``mimo models --pure`` (cached, best effort).

    A fresh ``--pure`` fetch that yields no models retries once with
    ``--refresh`` when :func:`_mimo_refresh_allowed` permits; the
    final result (success or failure) is cached for 300s.
    """
    binary = str(mimo_bin or _cfg_get(cfg, "mimo_bin", "")
                 or DEFAULT_MIMO_BIN)
    now = time.time()
    try:
        cached = _MODEL_LIST_CACHE.get(binary)
    except Exception:
        cached = None
    if cached is not None:
        try:
            if now - cached[0] < _MODEL_LIST_TTL:
                return list(cached[1])
        except Exception:
            pass
    models = _fetch_mimo_models(binary, (), timeout)
    if not models and _mimo_refresh_allowed(cfg, refresh):
        refreshed = _fetch_mimo_models(binary, ("--refresh",), timeout)
        if refreshed:
            models = refreshed
    try:
        _MODEL_LIST_CACHE[binary] = (now, tuple(models))
    except Exception:
        pass
    return list(models)


def is_discovered_model(cfg, model, mimo_bin=None):
    """True when the installed MiMo CLI itself lists *model*."""
    try:
        return str(model or "") in list_models(cfg, mimo_bin=mimo_bin)
    except Exception:
        return False


def visible_catalog(cfg=None, mimo_bin=None, timeout=10.0):
    """Static plus discovered MiMo models (operator-visible listing)."""
    seen = []
    for name in list_models(cfg, mimo_bin=mimo_bin, timeout=timeout):
        if name not in seen:
            seen.append(name)
    return sorted(seen)


_PROMPT_FILE_CHARS = 2000

# Prepended to the task when a requested resume session is not a resumable
# top-level MiMo session (or cannot be verified): start fresh instead of
# letting the CLI abort with "session ... does not exist".
RESUME_FALLBACK_PROMPT = ("Continue from the workspace state. The previous "
                          "session could not be resumed; do not redo "
                          "completed work.")


def _mimo_session_ids(mimo_bin=DEFAULT_MIMO_BIN, timeout=20.0):
    """Session ids ``mimo session list`` knows (top-level, resumable).

    Runs ``mimo session list --format json`` (a JSON array of
    ``{"id": ...}`` records on mimo 0.1.17).  Returns ``None`` when the
    registry cannot be listed at all -- the caller must then treat the
    session as unverified rather than assume it exists.
    """
    try:
        proc = subprocess.run(
            [str(mimo_bin or DEFAULT_MIMO_BIN), "session", "list",
             "--format", "json"],
            env=worker_env.child_env("mimo"),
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
    if not isinstance(data, list):
        return None
    known = set()
    for item in data:
        if isinstance(item, dict):
            value = item.get("id")
            if isinstance(value, str) and value:
                known.add(value)
        elif isinstance(item, str) and item:
            known.add(item)
    return known


def _validate_mimo_session(session_id, *, session_lister=None,
                           mimo_bin=DEFAULT_MIMO_BIN):
    """True only when *session_id* is a resumable top-level MiMo session.

    The real check runs ``mimo session list`` and looks for the id;
    *session_lister* (a callable returning the iterable of known ids, or
    ``None`` when the listing is unavailable) is the injectable check for
    tests/fakes.  An empty id, a listing failure, or a listing that cannot
    be read all count as "not valid": handing a dead ``-s`` to the CLI
    aborts the run, so the caller falls back to a fresh session instead.
    """
    if not session_id:
        return False
    if session_lister is None:
        def session_lister():
            return _mimo_session_ids(mimo_bin=mimo_bin)
    try:
        known = session_lister()
    except Exception:
        return False
    if known is None:
        return False
    return str(session_id) in {str(item) for item in known}


def _prompt_file_for(task, workspace):
    """Prompt-file path for a long task, or ``None`` when argv carries it.

    Deterministic in ``(task, workspace)`` so the executor can declare
    the adapter-owned file without a second write.
    """
    import hashlib
    if len(str(task or "")) <= _PROMPT_FILE_CHARS:
        return None
    base = str(workspace or ".")
    digest = hashlib.sha1(
        str(task).encode("utf-8", "replace")).hexdigest()[:12]
    return os.path.join(base, "mimo-task-%s.txt" % digest)


def _write_prompt_file(task, workspace):
    """Write a long prompt under *workspace*; return its path."""
    import hashlib
    path = _prompt_file_for(task, workspace)
    if path is None:
        digest = hashlib.sha1(
            str(task).encode("utf-8", "replace")).hexdigest()[:12]
        path = os.path.join(str(workspace or "."),
                            "mimo-task-%s.txt" % digest)
    base = os.path.dirname(path) or "."
    try:
        os.makedirs(base, exist_ok=True)
    except Exception:
        base = "."
        path = os.path.join(base, os.path.basename(path))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(str(task))
    return path


def build_argv(task, workspace, model, *, variant=None, session_id=None,
               attach_url=None, mimo_bin=DEFAULT_MIMO_BIN,
               skip_permissions=False):
    """Build the ``mimo run`` argv list.

    ``mimo run "<task>" --format json --dir <workspace> -m <model>``
    ``[--variant <v>] [-s <session>] [--attach <url>]``
    ``[----dangerously-skip-permissions]`` -- the last flag appears only when
    ``skip_permissions`` is explicitly true.

    Prompts longer than ``_PROMPT_FILE_CHARS`` are written to a file
    under *workspace* and passed with ``-f/--file`` instead of a huge
    argv.
    """
    argv = [str(mimo_bin or DEFAULT_MIMO_BIN), "run"]
    prompt = str(task)
    if len(prompt) > _PROMPT_FILE_CHARS:
        argv.extend(["-f", _write_prompt_file(prompt, workspace)])
    else:
        argv.append(prompt)
    argv.extend(["--format", "json", "--dir", str(workspace),
                 "-m", str(model)])
    if variant:
        argv.extend(["--variant", str(variant)])
    if session_id:
        argv.extend(["-s", str(session_id)])
    if attach_url:
        argv.extend(["--attach", str(attach_url)])
    if skip_permissions:
        argv.append("--dangerously-skip-permissions")
    return argv


def _extract_session_id(event, part, data):
    for value in (event.get("sessionID"), part.get("sessionID"),
                  event.get("session_id"), event.get("sessionId"),
                  data.get("session_id"), data.get("sessionId")):
        if isinstance(value, str) and value:
            return value
    session = event.get("session")
    if isinstance(session, str) and session:
        return session
    return ""


def _coerce_cost(*values):
    """First usable USD amount among *values*; ``None`` when absent/invalid."""
    for value in values:
        if isinstance(value, bool):
            continue
        try:
            amount = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(amount) and amount >= 0:
            return amount
    return None


def _coerce_tokens(raw):
    """Return normalized counts and whether all supplied counters are valid."""
    fields = {name: raw[name] for name in ("total", "input", "output", "reasoning")
              if name in raw}
    if "cache" in raw:
        cache = raw["cache"]
        if isinstance(cache, dict):
            for name in ("read", "write"):
                if name in cache:
                    fields["cache_" + name] = cache[name]
        else:
            fields["cache_read"] = cache
    tokens = dict.fromkeys(("total", "input", "output", "reasoning",
                            "cache_read", "cache_write"), 0)
    valid = bool(fields)
    for name, value in fields.items():
        if isinstance(value, bool) or (
                isinstance(value, float) and not value.is_integer()):
            valid = False
            continue
        try:
            count = int(value)
        except (TypeError, ValueError, OverflowError):
            valid = False
            continue
        if count < 0:
            valid = False
        else:
            tokens[name] = count
    return tokens, valid


def parse_event(line):
    """Normalise one ``mimo run --format json`` JSONL event line.

    The canonical mimo 0.1.17 ``part`` shape is the source of truth (see
    the module docstring); a legacy ``data`` payload is accepted as a
    fallback.  Never raises: garbage or partially-shaped input degrades to
    a dict with ``kind`` set to ``"other"``.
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
    typ = str(event.get("type") or "").lower().replace("-", "_")
    part = event.get("part") if isinstance(event.get("part"), dict) else {}
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    session_id = _extract_session_id(event, part, data)
    if typ == "text":
        time_raw = part.get("time")
        time_norm = None
        if isinstance(time_raw, dict):
            time_norm = {"start": _as_int(time_raw.get("start")),
                         "end": _as_int(time_raw.get("end"))}
        parsed = {"kind": "text",
                  "text": _first_str(part.get("text"), data.get("text"),
                                    event.get("text"), data.get("content"),
                                    event.get("content"), data.get("answer"),
                                    event.get("answer")),
                  "time": time_norm}
    elif typ == "step_start":
        parsed = {"kind": "step_start",
                  "name": _first_str(data.get("name"), event.get("name"))
                  or "step",
                  "snapshot": _first_str(part.get("snapshot"),
                                        data.get("snapshot"),
                                        event.get("snapshot")) or None}
    elif typ == "step_finish":
        raw = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
        if not raw and isinstance(data.get("tokens"), dict):
            raw = data["tokens"]
        if not raw and isinstance(event.get("tokens"), dict):
            raw = event["tokens"]
        tokens, valid_tokens = _coerce_tokens(raw)
        accounted = sum(value for name, value in tokens.items() if name != "total")
        cost = _coerce_cost(part.get("cost"), data.get("cost"), event.get("cost"))
        parsed = {"kind": "step_finish",
                  "name": _first_str(data.get("name"), event.get("name")),
                  "reason": _first_str(part.get("reason"), data.get("reason"),
                                      event.get("reason")) or None,
                  "tokens": tokens, "cost": cost,
                  "usage_incomplete": cost is None and (
                      tokens["total"] > accounted or not valid_tokens)}
    elif typ == "tool_use":
        state = part.get("state") if isinstance(part.get("state"), dict) else {}
        tool_input = None
        for candidate in (state.get("input"), part.get("input"),
                         data.get("input")):
            if isinstance(candidate, dict):
                tool_input = candidate
                break
        parsed = {"kind": "tool_use",
                  "name": _first_str(part.get("tool"), data.get("name"),
                                     event.get("name"), data.get("tool"),
                                     part.get("name")) or "tool",
                  "status": _first_str(state.get("status"), data.get("status"),
                                       event.get("status")) or None,
                  "input": tool_input if tool_input is not None else {},
                  "call_id": _first_str(part.get("callID"),
                                        part.get("call_id"),
                                        data.get("callID"),
                                        data.get("call_id"),
                                        event.get("callID")) or None}
    elif typ == "error":
        err = event.get("error") if isinstance(event.get("error"), dict) else {}
        err_data = err.get("data") if isinstance(err.get("data"), dict) else {}
        message = _first_str(err_data.get("message"), err.get("message"),
                             data.get("message"), event.get("message"),
                             err.get("error"))
        status_code = None
        for value in (err_data.get("statusCode"), err_data.get("status_code"),
                      err.get("statusCode"), err.get("status_code"),
                      data.get("statusCode"), event.get("statusCode")):
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                status_code = value
                break
            if isinstance(value, str) and value.strip().lstrip("-").isdigit():
                status_code = int(value.strip())
                break
        is_retryable = None
        for value in (err_data.get("isRetryable"), err_data.get("is_retryable"),
                      err.get("isRetryable"), err.get("is_retryable")):
            if isinstance(value, bool):
                is_retryable = value
                break
        parsed = {"kind": "error",
                  "message": message or "unknown mimo error",
                  "status_code": status_code,
                  "error_name": _first_str(err.get("name"),
                                           err_data.get("name"),
                                           event.get("error_name")) or None,
                  "is_retryable": is_retryable}
        # Structured quota details survive parsing: the harness-side probe
        # hands response headers (X-RateLimit-Reset, limit_source) to
        # classify_error, so keep whatever the event carries instead of
        # reducing the error to message text.  Keys are added only when the
        # event actually carries them, so headerless events parse exactly as
        # before.
        metadata = err_data.get("metadata")
        if isinstance(metadata, dict) and metadata:
            try:
                parsed["metadata"] = dict(metadata)
            except Exception:
                pass
        header_map = None
        for _key in ("headers", "response_headers", "responseHeaders"):
            _candidate = err_data.get(_key)
            if isinstance(_candidate, dict) and _candidate:
                try:
                    header_map = dict(_candidate)
                except Exception:
                    header_map = None
                if header_map:
                    break
        if header_map is None and isinstance(metadata, dict):
            for _key in ("headers", "response_headers", "responseHeaders"):
                _candidate = metadata.get(_key)
                if isinstance(_candidate, dict) and _candidate:
                    try:
                        header_map = dict(_candidate)
                    except Exception:
                        header_map = None
                    if header_map:
                        break
        if header_map:
            parsed["headers"] = header_map
        structured_reset = _headers_reset(header_map)
        structured_source = _headers_limit_source(header_map)
        text_source = _sniff_limit_source(message)
        if structured_reset or _sniff_reset(message):
            parsed["reset"] = structured_reset or _sniff_reset(message)
        if structured_source or text_source:
            parsed["limit_source"] = structured_source or text_source
    elif typ in ("session", "session/start", "session_start"):
        parsed = {"kind": "session",
                  "id": session_id or _first_str(data.get("id"),
                                                 event.get("id")) or None}
    else:
        parsed = {"kind": "other", "type": typ or None}
    if session_id:
        parsed.setdefault("session_id", session_id)
    return parsed


def _quota_remedy_for_model(model="", provider="", vendor=""):
    """Billing-aware quota remedy for the model that actually ran.

    ``billing_vendor_for_model`` resolves the billing vendor from the
    model/provider/vendor that ran — never from an unrelated configured
    provider (a MiMo-transport run of a DeepSeek-billed model must name
    DeepSeek, not Xiaomi).  A bare call with no model information is the
    MiMo adapter's default: it is MiMo-billed, so it keeps the exact MiMo
    remedy.  Only an explicitly named but unrecognized billing vendor
    resolves to the vendor-neutral remedy (no URL, no dollar figure).
    """
    if (not str(model or "").strip()
            and not str(provider or "").strip()
            and not str(vendor or "").strip()):
        return QUOTA_REMEDY
    try:
        info = billing_vendor_for_model(
            model=model, provider=provider, vendor=vendor)
    except Exception:
        info = {"family": "unknown", "label": "the configured provider",
                "top_up_url": None}
    family = str((info or {}).get("family") or "unknown")
    label = str((info or {}).get("label") or "the configured provider")
    url = (info or {}).get("top_up_url")
    if family in ("mimo",):
        return QUOTA_REMEDY
    if url:
        return ("%s account balance is empty: top up at %s, "
                "then resume" % (label, url))
    return ("The quota or balance of the account billed for this model "
            "is empty: top up that account, then resume")


def classify_error(message, status_code=None, headers=None,
                   limit_source=None, model="", provider="", vendor=""):
    """Classify a MiMo error into auth/quota/limit/network/transient/permanent.

    Returns ``{"class", "remedy", "status_code"}`` with a vendor-correct
    remedy string; never raises.  The quota branch resolves the remedy
    through ``billing_vendor_for_model`` for the model that actually ran
    (``model``/``provider``/``vendor`` kwargs; a MiMo-transport run of a
    DeepSeek-billed model names DeepSeek, never Xiaomi) and returns four
    extra keys: ``resumable`` (always True — top up or wait for the reset,
    then resume), ``reset`` (the ``X-RateLimit-Reset`` value when one is
    present), ``limit_source`` (e.g. ``openrouter_free_tier_daily`` when
    known) and ``billing_family``.  ``headers`` is the provider
    response-header mapping captured by the harness-side quota probe
    (case-insensitive ``X-RateLimit-Reset`` / ``limit_source`` lookup);
    ``limit_source`` is the same signal as an explicit value.  Structured
    inputs win over message-text sniffing, and text sniffing stays as the
    fallback, so headerless callers classify exactly as before.  Header
    values are never echoed into the remedy.
    """
    text = str(message or "")
    low = text.lower()
    code = status_code if isinstance(status_code, int) and not isinstance(
        status_code, bool) else None
    if code in (401, 403) or any(marker in low for marker in _AUTH_MARKERS):
        return {"class": "auth", "remedy": AUTH_REMEDY, "status_code": code}
    reset = _headers_reset(headers) or _sniff_reset(text)
    source = (_first_str(limit_source, _headers_limit_source(headers))
              or _sniff_limit_source(text))
    source_low = source.lower()
    free_tier_text = any(marker in low for marker in _FREE_TIER_MARKERS)
    free_tier_structured = bool(
        source_low and source_low != "limit_source" and any(
            marker in source_low for marker in _FREE_TIER_MARKERS
            if marker != "limit_source"))
    if (any(marker in low for marker in _QUOTA_MARKERS)
            or free_tier_text or free_tier_structured):
        if free_tier_text or free_tier_structured:
            remedy = OPENROUTER_FREE_TIER_REMEDY
            if reset:
                remedy += " Reset at %s." % reset
            else:
                remedy += " The response names the reset time."
            if text:
                remedy += " Remedy text: %s" % text[:300]
        else:
            remedy = _quota_remedy_for_model(
                model=model, provider=provider, vendor=vendor)
            if reset:
                remedy += " Reset at %s." % reset
        try:
            family = billing_vendor_for_model(
                model=model, provider=provider,
                vendor=vendor).get("family")
        except Exception:
            family = "unknown"
        return {"class": "quota", "remedy": remedy, "status_code": code,
                "resumable": True, "reset": reset or None,
                "limit_source": source or None,
                "billing_family": family or "unknown"}
    if code == 429 or any(marker in low for marker in _LIMIT_MARKERS):
        return {"class": "limit", "remedy": LIMIT_REMEDY, "status_code": code}
    # Permission auto-rejects must be classified before the permanent
    # markers ("rejected" etc.) can swallow them; the run stays resumable.
    if any(marker in low for marker in _PERMISSION_MARKERS):
        return {"class": "permission", "remedy": PERMISSION_REMEDY,
                "status_code": code}
    if any(marker in low for marker in _NETWORK_MARKERS):
        return {"class": "network", "remedy": NETWORK_REMEDY,
                "status_code": code}
    if code is not None and 500 <= code < 600:
        return {"class": "transient", "remedy": TRANSIENT_REMEDY,
                "status_code": code}
    if code is not None and 400 <= code < 500:
        return {"class": "permanent", "remedy": PERMANENT_REMEDY,
                "status_code": code}
    if any(marker in low for marker in _TRANSIENT_MARKERS):
        return {"class": "transient", "remedy": TRANSIENT_REMEDY,
                "status_code": code}
    if any(marker in low for marker in _PERMANENT_MARKERS):
        return {"class": "permanent", "remedy": PERMANENT_REMEDY,
                "status_code": code}
    return {"class": "unknown", "remedy": UNKNOWN_REMEDY, "status_code": code}


# Billing attribution table for quota/balance failures.  The vendor is
# resolved from the model/provider that ACTUALLY RAN -- never from an
# unrelated configured provider (BRIEF 3.15.1 I.7: a DeepSeek-model run must
# never be reported as a Kimi quota problem).  The routing prefix decides
# first: an ``openrouter/...`` model is billed by OpenRouter no matter which
# underlying model id follows it.
_BILLING_VENDORS = (
    ("openrouter", "OpenRouter", "https://openrouter.ai",
     ("openrouter",)),
    ("kimi", "Kimi (Moonshot)", "https://platform.moonshot.cn",
     ("kimi", "moonshot")),
    ("deepseek", "DeepSeek", "https://platform.deepseek.com",
     ("deepseek",)),
    ("anthropic", "Anthropic", "https://console.anthropic.com",
     ("anthropic", "claude")),
    ("openai", "OpenAI", "https://platform.openai.com",
     ("openai", "gpt", "codex")),
    ("meta", "Meta/Muse", "https://dev.meta.ai", ("muse-", "muse code")),
    ("google", "Google", "https://aistudio.google.com",
     ("google", "gemini")),
    ("mimo", "Xiaomi (MiMo)", "https://platform.xiaomimimo.com",
     ("mimo", "xiaomi")),
)


def billing_vendor_for_model(model="", *, provider="", vendor=""):
    """Resolve the billing vendor for the model that actually ran.

    Returns ``{"family", "label", "top_up_url"}``; the lookup order is
    model, then provider, then vendor (case-insensitive substring, mirroring
    the harness ``provider_family`` tiers).  Unknown models resolve to
    ``family "unknown"`` with a ``None`` URL -- never to an unrelated
    configured provider, and never to a numeric-zero cost.  Never raises.
    """
    for value in (model, provider, vendor):
        low = str(value or "").lower()
        if not low:
            continue
        for family, label, url, aliases in _BILLING_VENDORS:
            if ((family == "meta" and low in ("meta", "muse"))
                    or any(alias in low for alias in aliases)):
                return {"family": family, "label": label,
                        "top_up_url": url}
    return {"family": "unknown", "label": "the configured provider",
            "top_up_url": None}


def _noise_output(rel):
    low = str(rel).replace("\\", "/").lower()
    if ".mimocode" in low.split("/"):
        # Everything under MiMo's own ``.mimocode/`` state dir (.cron-lock,
        # .gitignore, ...) is output noise: never reported, never deleted.
        return True
    base = low.rsplit("/", 1)[-1]
    if base in ("mimocode.jsonc", ".ds_store"):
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


def _tmp_dir():
    for name in ("TMPDIR", "TMP", "TEMP"):
        value = os.environ.get(name)
        if value:
            return value
    return None


def _stderr_path():
    handle = tempfile.NamedTemporaryFile(
        prefix="mimo-stderr-", suffix=".log", dir=_tmp_dir(), delete=False)
    path = handle.name
    handle.close()
    return path


def _read_tail(path, limit=3000):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    return text[-limit:]


MIMO_SERVER_DEFAULT_USERNAME = "mimocode"


def _server_username():
    """Basic-auth user the real ``mimo serve`` expects (verified on 0.1.17).

    The CLI reads ``MIMOCODE_SERVER_USERNAME`` and defaults to ``mimocode``;
    an empty username is answered 401.
    """
    return os.environ.get("MIMOCODE_SERVER_USERNAME") or MIMO_SERVER_DEFAULT_USERNAME


def _basic_auth_header(password):
    """``Authorization: Basic base64(user + ":" + password)``, user ``mimocode``."""
    raw = (_server_username() + ":" + str(password)).encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _scrub_secret(text, secret):
    """Strip *secret* from *text* so it can never leak into results."""
    if not secret or text is None:
        return text
    try:
        return str(text).replace(str(secret), "***")
    except Exception:
        return text


def _health_request(url, password=None, timeout=1.0):
    """Probe ``GET <url>/global/health`` once.

    True only for a 2xx response.  Any other HTTP answer (401/403 included)
    is not ready -- the probe fails closed.  ``None`` means no HTTP response
    at all (connection-level failure), which lets :meth:`MimoServer.ready`
    try its documented TCP last resort.  When *password* is set the request
    carries ``Authorization: Basic`` with the ``mimocode`` username (harmless when
    the server ignores it, required when it demands it).
    """
    request = urllib.request.Request(str(url).rstrip("/") + _HEALTH_PATH)
    if password:
        request.add_header("Authorization", _basic_auth_header(password))
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError:
        return False
    except Exception:
        return None
    try:
        response.read()
        status = getattr(response, "status", None)
        if status is None:
            status = response.getcode()
    finally:
        try:
            response.close()
        except Exception:
            pass
    try:
        return 200 <= int(status) < 300
    except (TypeError, ValueError):
        return False


def _kill_process(proc):
    """SIGKILL proc's whole descendant tree, not just its process group.

    ``mimo`` is a node wrapper; the vendor binary it spawns can land in its
    own session/group (``setsid``/``setpgid``) and escape ``killpg``.
    Descendants are snapshotted BEFORE any signal (a reaped leader reparents
    its children to launchd/init and the ppid trail is lost) and signalled
    individually.  Never walks or signals a pid the Popen has already reaped
    (``returncode`` set): that pid may already have been reused.
    """
    if proc is None:
        return
    if getattr(proc, "returncode", None) is not None:
        return
    if os.name == "nt":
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


def _fallback_render_config(preset, workspace):
    """Standalone-mode config JSON (no ``mimo_permissions`` packaged)."""
    root = Path(workspace)
    allow = {"read": "allow", "glob": "allow", "grep": "allow", "list": "allow",
             "task": "allow", "actor": "allow", "skill": "allow",
             "webfetch": "allow"}
    if preset == "read-only":
        permission = dict(allow, edit="deny", bash="deny")
    elif preset == "danger-full-access":
        permission = dict(allow, edit="allow", bash="allow")
    else:
        permission = dict(allow, edit="allow", bash="allow")
    permission["external_directory"] = {"*": "deny", str(root) + "/**": "allow"}
    return json.dumps({"permission": permission}, indent=2)


def _fallback_write_run_config(preset, workspace, path=None):
    root = Path(workspace)
    target = Path(path) if path else root / "mimocode.jsonc"
    try:
        target.write_text(_fallback_render_config(preset, workspace),
                          encoding="utf-8")
    except Exception:
        pass
    return target


def _render_config(preset, workspace):
    """Render one run's permission config as JSON text.

    This text is the ``MIMOCODE_CONFIG_CONTENT`` env value handed to the
    child; nothing is written to disk here.
    """
    if mimo_permissions is not None:
        return mimo_permissions.render_mimocode_jsonc(preset, workspace)
    return _fallback_render_config(preset, workspace)


def _write_run_config(preset, workspace):
    """Debugging opt-in only: persist the config as ``mimocode.jsonc``."""
    if mimo_permissions is not None:
        return mimo_permissions.write_run_config(preset, workspace)
    return _fallback_write_run_config(preset, workspace)


# BRIEF 3.15.1 H item 1: MiMo's built-in delete prompt is silenced by
# MIMOCODE_AUTO_APPROVE_DELETE=1, but that also approves deletes OUTSIDE the
# workspace (external_directory rules do not cover shell arguments).  The
# variable may therefore reach the child ONLY when the OS sandbox really
# wraps it -- ``os_sandbox_meta["wrapped"] is True`` -- and is stripped from
# the inherited environment otherwise, so an exported parent value can never
# leak into an unsandboxed run.
AUTO_APPROVE_DELETE_ENV = "MIMOCODE_AUTO_APPROVE_DELETE"


def build_child_env(preset, workspace, secret="", os_sandbox_meta=None):
    """Build the environment map for one ``mimo`` child process.

    Carries the rendered permission config (``MIMOCODE_CONFIG_CONTENT``),
    the optional ``MIMOCODE_SERVER_PASSWORD``, and gates
    ``MIMOCODE_AUTO_APPROVE_DELETE=1`` on an actually enforced OS sandbox
    wrap (``os_sandbox_meta.get("wrapped") is True``).
    """
    child_env = worker_env.child_env("mimo")
    child_env["MIMOCODE_CONFIG_CONTENT"] = _render_config(preset, workspace)
    if secret:
        child_env["MIMOCODE_SERVER_PASSWORD"] = secret
    if (os_sandbox_meta or {}).get("wrapped") is True:
        child_env[AUTO_APPROVE_DELETE_ENV] = "1"
    else:
        child_env.pop(AUTO_APPROVE_DELETE_ENV, None)
    return child_env


def _normalize_preset(value):
    """Canonical preset name (aliases included); ValueError on garbage."""
    if mimo_permissions is not None:
        return mimo_permissions.normalize_preset(value)
    text = str(value or "").strip().lower().replace(" ", "-")
    if text in PRESETS:
        return text
    raise ValueError("invalid sandbox preset; expected read-only, "
                     "workspace-write or danger-full-access")


def _skip_permissions_args(cfg):
    if mimo_permissions is not None:
        return list(mimo_permissions.skip_permissions_args(cfg) or [])
    if _cfg_get(cfg, "mimo_skip_permissions", False):
        return ["--dangerously-skip-permissions"]
    return []


def _preset_for_role(role, cfg=None):
    if mimo_permissions is not None:
        try:
            return mimo_permissions.preset_for_role(role, cfg)
        except Exception:
            pass
    explicit = _cfg_get(cfg, "mimo_sandbox", None)
    if isinstance(explicit, str) and explicit in PRESETS:
        return explicit
    low = str(role or "").lower()
    if low in ("reviewer", "audit", "probe", "preflight"):
        return "read-only"
    return "workspace-write"


def _resolve_preset(cfg, sandbox, label):
    for candidate in (sandbox, _cfg_get(cfg, "mimo_sandbox", None)):
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        try:
            return _normalize_preset(candidate)
        except ValueError:
            continue
    return _preset_for_role(label, cfg)


def _mimo_os_sandbox_mode(cfg):
    """Resolve ``mimo_os_sandbox``: "off", "require", "auto" or None (unset).

    Unset keeps the legacy ``os_sandbox``-driven behaviour; an explicit value
    governs the mimo child's OS boundary on its own.
    """
    raw = _cfg_get(cfg, "mimo_os_sandbox", None)
    if raw is None:
        return None
    if raw is False:
        return "off"
    if raw is True:
        return "auto"
    text = str(raw).strip().lower()
    if text in ("off", "false", "no", "0", "disabled"):
        return "off"
    if text in ("require", "required", "strict"):
        return "require"
    return "auto"


def _mimo_sandbox_cfg(cfg, mimo_mode):
    """Return a cfg view whose os-sandbox mode is the mimo child's mode.

    MiMo's OS sandbox must not depend on ``os_sandbox`` (which can be ``off``
    because dsh cannot nest Seatbelt). When ``mimo_os_sandbox`` is unset the
    cfg is returned unchanged and the legacy policy applies.
    """
    if mimo_mode is None:
        return cfg
    base = {}
    try:
        if isinstance(cfg, dict):
            base.update(cfg)
        elif hasattr(cfg, "as_dict"):
            base.update(cfg.as_dict())
        elif cfg is not None:
            base.update(vars(cfg))
    except Exception:
        base = {}
    base["os_sandbox"] = mimo_mode
    base["os_sandbox_mode"] = mimo_mode
    return base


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
        return number if math.isfinite(number) and number >= 0 else None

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
    for key, value in _FALLBACK_MIMO_PRICES.items():
        prices[key] = dict(value)
    try:
        from .api import MIMO_PRICES  # noqa: WPS433 (lazy: avoid import cycles)
        if isinstance(MIMO_PRICES, dict):
            for key, value in MIMO_PRICES.items():
                if isinstance(value, dict):
                    prices[str(key)] = value
    except Exception:
        pass
    # Fresh exact catalog rows beat the pinned fallback above; the cfg
    # operator overrides below win over the catalog. Catalog errors are
    # swallowed so the fallback (or unknown) decides.
    try:
        from . import price_catalog  # noqa: WPS433 (lazy: avoid cycles)
        candidates = list(prices.keys())
        for extra in (DEFAULT_MODEL, DEFAULT_PROBE_MODEL):
            for key in (str(extra), str(extra).rsplit("/", 1)[-1]):
                if key and key not in candidates:
                    candidates.append(key)
        for key in candidates:
            try:
                converted = _catalog_price_row(
                    price_catalog.catalog_row(cfg, "mimo", key))
            except Exception:
                converted = None
            if converted is not None:
                prices[key] = converted
                prices[str(key).rsplit("/", 1)[-1]] = converted
        try:
            catalog = price_catalog.load_catalog(cfg)
            rows = getattr(catalog, "_rows", None)
            vendor_rows = rows.get("xiaomi") if isinstance(rows, dict) else None
            if isinstance(vendor_rows, dict):
                for model_id, raw_row in vendor_rows.items():
                    converted = _catalog_price_row(raw_row)
                    if converted is not None and isinstance(model_id, str) and model_id:
                        prices[model_id] = converted
        except Exception:
            pass
    except Exception:
        pass
    override = _cfg_get(cfg, "mimo_prices", None)
    if isinstance(override, dict):
        for key, value in override.items():
            if isinstance(value, dict):
                prices[str(key)] = value
    return prices


def _model_prices(prices, model):
    name = str(model or "")
    qualified = name.replace(":", "/")
    bare = qualified.rsplit("/", 1)[-1]
    for key in (name, qualified, qualified.replace("/", ":"), bare):
        entry = prices.get(key)
        if key and isinstance(entry, dict):
            return entry
    return None


def _cost_rates(entry):
    if not isinstance(entry, dict):
        return None

    def rate(value):
        if isinstance(value, bool):
            return None
        try:
            value = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return value if budget._valid_rate(value) else None

    input_rate = rate(entry.get("input"))
    output_rate = rate(entry.get("output"))
    cache = entry.get("cache_hit")
    reasoning = entry.get("reasoning", entry.get("reasoning_out"))
    return {
        "miss": input_rate,
        "hit": input_rate if cache is None else rate(cache),
        "out": output_rate,
        "reasoning": output_rate if reasoning is None else rate(reasoning),
    }


def _estimate_cost(entry, tokens_in, cache_read, tokens_out, reasoning=0):
    """Return priced subtotal and whether all emitted tokens could be priced."""
    return budget._price_usage(
        _cost_rates(entry), tokens_in, cache_read, tokens_out, reasoning)


_MIMO_STATE_DIRS = (
    "~/.local/share/mimocode",
    "~/.local/state/mimocode",
    "~/.cache/mimocode",
    "~/.config/mimocode",
)


def _mimo_state_dirs(mimo_bin=None, timeout=5.0):
    """Return MiMo's own state directories as sandbox extra-write roots.

    Real ``mimo`` cannot run inside an enforced OS boundary without write
    access to its state dirs -- it exits 1 on
    ``PRAGMA wal_checkpoint(PASSIVE)``.  ``mimo debug paths`` is
    authoritative when the CLI answers; the standard locations are always
    kept so the grant never comes up empty.
    """
    standard = [os.path.expanduser(p) for p in _MIMO_STATE_DIRS]
    result = list(standard)
    seen = {os.path.realpath(p) for p in standard}
    try:
        proc = subprocess.run(
            [str(mimo_bin or DEFAULT_MIMO_BIN), "debug", "paths"],
            env=worker_env.child_env("mimo"),
            capture_output=True, text=True, timeout=timeout)
        lines = (proc.stdout or "").splitlines()
    except Exception:
        return result
    for line in lines:
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        path = os.path.expanduser(parts[1].strip())
        if not os.path.isabs(path):
            continue
        if "mimocode" not in path.split(os.sep):
            continue
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        result.append(path)
    return result


def execute(cfg, workspace, task, *, model=None, variant=None, session_id=None,
            label="builder", progress_cb=None, sandbox="workspace-write",
            attach_url=None, attach_server=None, cancel_check=None, timeout=None,
            mimo_bin=None, live_usage_cb=None, server_password=None,
            write_config_file=False, proc_cb=None):
    """Run one ``mimo run`` job and return a harness-compatible result dict.

    Streams JSONL events off stdout, accumulates step usage, scans the
    workspace for changed files, classifies vendor errors and honours
    ``timeout`` / ``cancel_check``.  Temp files honour TMPDIR.

    The permission map is delivered to the child as the
    ``MIMOCODE_CONFIG_CONTENT`` env var (a JSON string the real CLI merges
    over the project's own ``mimocode.jsonc``) -- nothing is written into
    the workspace.  ``write_config_file=True`` is a documented DEBUGGING
    opt-in that also writes ``<workspace>/mimocode.jsonc`` via
    ``mimo_permissions.write_run_config``.

    ``server_password`` reaches the child only through the
    ``MIMOCODE_SERVER_PASSWORD`` env var (never argv) so attach runs can
    authenticate to ``mimo serve``.  The password is scrubbed out of every
    string this function returns and is never recorded anywhere.

    With ``attach_url`` the tools run inside the ``mimo serve`` process, so
    the permission config lives in the SERVER env: ``attach_server`` (the
    :class:`MimoServer` instance) is REQUIRED and must be bound to the same
    normalized preset this execution resolves -- a mismatch raises
    ``RuntimeError`` before the child is invoked.
    """
    started = time.time()
    workspace = Path(workspace)
    secret = str(server_password) if server_password else ""
    preset = _resolve_preset(cfg, sandbox, label)
    if attach_url:
        if attach_server is None:
            raise RuntimeError(
                "attach_url is set without attach_server: with --attach the "
                "tools run inside the mimo serve process, so the permission "
                "config must come from the server env; pass the MimoServer "
                "instance (bound to one preset) as attach_server")
        server_preset = getattr(attach_server, "preset", None)
        if server_preset != preset:
            raise RuntimeError(
                "attach preset mismatch: server is bound to '%s', execution "
                "requested '%s'" % (server_preset, preset))
        # With --attach the tools run inside the SERVER process, so the
        # server's OS boundary is the one that matters.  Under require,
        # refuse attachment when that boundary was not enforced -- running
        # tools through an unwrapped server would silently drop the sandbox
        # the run record claims.
        server_boundary = getattr(attach_server, "os_sandbox", None)
        if (_mimo_os_sandbox_mode(cfg) == "require"
                and not (isinstance(server_boundary, dict)
                         and server_boundary.get("wrapped") is True)):
            raise RuntimeError(
                "attach refused: mimo_os_sandbox=require but the serve "
                "process boundary is not enforced (reason: %s); refusing "
                "to run tools through an unsandboxed server" % (
                    (server_boundary or {}).get("reason")
                    or "unknown"))
    model = (model or _cfg_get(cfg, "mimo_default_model") or DEFAULT_MODEL)
    variant = variant or _cfg_get(cfg, "mimo_variant") or None
    if not variant:
        variant = None
    binary = mimo_bin or _cfg_get(cfg, "mimo_bin") or DEFAULT_MIMO_BIN
    # Resume guard (BRIEF 3.15.1 H item 6): only pass `-s` for a lead
    # session id `mimo session list` knows.  Anything else -- a subagent
    # id, a session that was never persisted, or an unlistable registry --
    # falls back to a fresh session with a continuation prompt instead of
    # letting the CLI abort with "session ... does not exist".
    session_resume = "none"
    effective_session = session_id
    effective_task = task
    if session_id:
        if _validate_mimo_session(session_id, mimo_bin=binary):
            session_resume = "resumed"
        else:
            session_resume = "fallback"
            effective_session = None
            effective_task = "%s\n\n%s" % (RESUME_FALLBACK_PROMPT, task)
    if write_config_file:
        # Debugging opt-in only: the config normally reaches the child
        # through MIMOCODE_CONFIG_CONTENT and is never written to disk.
        try:
            _write_run_config(preset, workspace)
        except Exception:
            pass
    skip_args = _skip_permissions_args(cfg)
    argv = build_argv(effective_task, workspace, model, variant=variant,
                      session_id=effective_session, attach_url=attach_url,
                      mimo_bin=binary,
                      skip_permissions=bool(skip_args))
    # Adapter-owned files the worker did not author (long-prompt file):
    # the harness excludes these from per-worker write verification.
    try:
        _prompt_owned = _prompt_file_for(effective_task, workspace)
        owned_files = [_prompt_owned] if _prompt_owned else []
    except Exception:
        owned_files = []

    # The run record for an --attach execution reports the SERVER's OS
    # boundary (that process executes the tools), when the server recorded
    # one; otherwise it reports the attach client's own boundary as before.
    _server_boundary = (getattr(attach_server, "os_sandbox", None)
                        if attach_url else None)
    if not (isinstance(_server_boundary, dict) and _server_boundary):
        _server_boundary = None
    tools = {}
    events_count = 0
    errors = []          # (message, status_code, headers, limit_source)
    text_parts = []
    session_from_events = None
    tokens = {"input": 0, "cache_read": 0, "cache_write": 0,
              "output": 0, "reasoning": 0}
    priced_cost = 0.0
    vendor_cost_steps = 0
    incomplete_usage = False
    price_row = _model_prices(_price_table(cfg), model)
    subagent_spawns = 0
    saw_usage = False
    timed_out = False
    cancelled = False
    stop_reason = None
    live_stop = None
    exit_code = None
    stderr_file_path = _stderr_path()
    stderr_tail = ""

    # C.5: run `mimo` inside the same OS boundary used for dsh (Seatbelt /
    # Landlock / Windows). H.3: `mimo_os_sandbox` governs this boundary on its
    # own so it never depends on `os_sandbox` (which can be off because dsh
    # cannot nest Seatbelt): "off" never wraps, "require" fails hard when no
    # boundary is enforced, "auto" (the default) wraps where the OS provides
    # one and records UNSANDBOXED honestly otherwise. Unset keeps the legacy
    # os_sandbox-driven behaviour. The run's own sandbox preset is the
    # boundary mode; MIMOCODE_CONFIG_CONTENT permissions remain the second
    # layer. The record reports the real state.
    os_sandbox_meta = {"wrapped": False, "kind": "none", "enforcement": "none",
                       "reason": "not_configured"}
    _mimo_mode = _mimo_os_sandbox_mode(cfg)
    _os_configured = (_cfg_get(cfg, "os_sandbox", None) is not None
                      or _cfg_get(cfg, "os_sandbox_mode", None) is not None
                      or _mimo_mode is not None)
    if _mimo_mode == "off":
        os_sandbox_meta["reason"] = "mimo_os_sandbox_off"
        _os_configured = False
    if _os_configured:
        try:
            from . import safety as _safety
            _policy = dict(_safety.sandbox_policy(
                _mimo_sandbox_cfg(cfg, _mimo_mode)) or {})
            # The OS boundary must match the run's own sandbox preset
            # (workspace-write etc.), not the read-only default.
            _policy["sandbox"] = (preset or _policy.get("sandbox")
                                  or "workspace-write")
            argv, os_sandbox_meta = _safety.wrap_command(
                argv, _policy, workspace,
                extra_writes=_mimo_state_dirs(binary))
        except Exception:
            os_sandbox_meta = {"wrapped": False, "kind": "none",
                               "enforcement": "none", "reason": "wrap_failed"}
            if _mimo_mode == "require":
                os_sandbox_meta["blocked"] = True
    # Completed attach runs report the server's boundary (it executed the
    # tools); refused/never-launched runs keep the client's own record so
    # the ``blocked`` flag is never masked by a healthy server entry.
    record_sandbox_meta = (_server_boundary if _server_boundary is not None
                           else os_sandbox_meta)
    if os_sandbox_meta.get("blocked"):
        return _result(
            status="error", answer=None, exit_code=None,
            error="sandbox_unavailable: OS sandbox required but not enforced",
            tools=tools, events_count=events_count, outputs=[], started=started,
            stderr_tail="", tokens=tokens, saw_usage=False,
            priced_cost=0.0, vendor_cost_steps=0, subagent_spawns=0,
            model=model, cfg=cfg, preset=preset, stalled=False,
            timed_out=False, stop_reason="sandbox_unavailable",
            transport_session_id=(session_id
                                  if session_resume == "resumed" else None),
            os_sandbox=os_sandbox_meta, session_resume=session_resume)

    child_env = build_child_env(preset, workspace, secret, os_sandbox_meta)

    proc = None
    try:
        try:
            stderr_handle = open(stderr_file_path, "w", encoding="utf-8")
        except Exception:
            stderr_handle = subprocess.DEVNULL
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=stderr_handle,
                env=child_env, text=True, bufsize=1, **_popen_kwargs())
        except OSError as exc:
            try:
                stderr_handle.close()
            except Exception:
                pass
            return _result(
                status="error", answer=None, exit_code=None,
                error=_scrub_secret("failed to start mimo: %s" % exc, secret),
                tools=tools,
                events_count=events_count, outputs=[], started=started,
                stderr_tail="", tokens=tokens, saw_usage=False,
                priced_cost=0.0, vendor_cost_steps=0, subagent_spawns=0,
                model=model, cfg=cfg, preset=preset, stalled=False,
                timed_out=False, stop_reason="launch_error",
                transport_session_id=session_id,
                os_sandbox=os_sandbox_meta)
        try:
            stderr_handle.close()
        except Exception:
            pass
        if proc_cb is not None:
            # I.4: hand the live Popen to the caller
            # (VendorProcessRegistry) so cancel_all can tree-kill it.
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

        thread = threading.Thread(target=_pump, args=(proc.stdout,), daemon=True)
        thread.start()
        deadline = (started + float(timeout)) if timeout else None

        while True:
            line = None
            try:
                line = queue_.get(timeout=_POLL_SECONDS)
            except queue.Empty:
                line = None
            if line is _SENTINEL:
                break
            if line is not None and str(line).strip():
                raw = None
                try:
                    raw = json.loads(line)
                except Exception:
                    raw = None
                if raw is not None:
                    events_count += 1
                parsed = parse_event(raw if isinstance(raw, dict) else line)
                kind = parsed.get("kind")
                # Meter the step BEFORE the live callback sees it: the
                # connector's live cost guard prices normalized usage
                # events, and without one a MiMo run is cost-invisible
                # until the final result lands.
                if kind == "step_finish":
                    step_tokens = parsed.get("tokens") or {}
                    for key in ("input", "cache_read", "cache_write",
                                "output", "reasoning"):
                        tokens[key] += _as_int(step_tokens.get(key))
                    step_cost = parsed.get("cost")
                    incomplete_usage |= bool(parsed.get("usage_incomplete"))
                    if step_cost is not None:
                        vendor_cost_steps += 1
                    else:
                        step_cost, step_known = _estimate_cost(
                            price_row, step_tokens["input"], step_tokens["cache_read"],
                            step_tokens["output"], step_tokens["reasoning"])
                        incomplete_usage |= not step_known
                    priced_cost, finite = budget._sum_amounts((priced_cost, step_cost))
                    incomplete_usage |= not finite
                    saw_usage = True
                if live_usage_cb is not None:
                    try:
                        live_parsed = parsed
                        if kind == "step_finish":
                            live_parsed = dict(parsed, usage={
                                "incomplete": parsed.get("usage_incomplete", False),
                                "input_tokens": _as_int(step_tokens.get("input")),
                                "cache_read_tokens": _as_int(step_tokens.get("cache_read")),
                                "cache_write_input_tokens": _as_int(step_tokens.get("cache_write")),
                                "output_tokens": _as_int(step_tokens.get("output")),
                                "reasoning_tokens": _as_int(step_tokens.get("reasoning"))})
                        live_stop = live_usage_cb(
                            raw if isinstance(raw, dict) else line,
                            live_parsed)
                    except Exception:
                        live_stop = None
                if kind == "tool_use":
                    name = parsed.get("name") or "tool"
                    tools[name] = tools.get(name, 0) + 1
                    if _is_subagent_spawn(name, parsed.get("input")):
                        subagent_spawns += 1
                    if progress_cb:
                        progress_cb("%s: %d tool call(s), last: %s, %d s" % (
                            label, sum(tools.values()), name,
                            round(time.time() - started)))
                elif kind == "text":
                    text_parts.append(parsed.get("text") or "")
                elif kind == "step_start":
                    if progress_cb:
                        progress_cb(
                            "%s: %d agent(s), %d tool call(s), step %s" % (
                                label, subagent_spawns, sum(tools.values()),
                                parsed.get("name") or "step"))
                elif kind == "step_finish":
                    # Tokens/cost were already accumulated above (before
                    # the live callback); report progress only here.
                    if progress_cb:
                        progress_cb("%s: step finished (%d tokens)" % (
                            label, _as_int(
                                (parsed.get("tokens") or {}).get("total"))))
                elif kind == "error":
                    _err_headers = parsed.get("headers")
                    if not isinstance(_err_headers, dict):
                        _err_headers = None
                    errors.append((parsed.get("message") or "unknown mimo error",
                                   parsed.get("status_code"),
                                   _err_headers,
                                   parsed.get("limit_source")))
                elif kind == "session":
                    if parsed.get("id") and not session_from_events:
                        session_from_events = parsed.get("id")
                if parsed.get("session_id") and not session_from_events:
                    session_from_events = parsed.get("session_id")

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
    final_text = "\n\n".join(text_parts) if text_parts else None
    classification = None
    if errors:
        message, status_code, err_headers, err_source = errors[0]
        combined = "; ".join(item[0] for item in errors)
        classification = classify_error(message, status_code,
                                        err_headers, err_source,
                                        model=model)
        error_text = "%s. %s" % (combined, classification["remedy"])
        if stop_reason is None:
            stop_reason = classification["class"]
            if stop_reason not in ("auth", "limit", "network", "quota"):
                stop_reason = "error"
        status = "stopped" if cancelled else "error"
    elif cancelled:
        error_text = ("stopped at the whole-job cost ceiling"
                      if stop_reason == "budget" else "cancelled by client")
        status = "stopped"
    elif timed_out:
        error_text = "timed out after %s s" % timeout
        status = "error"
    elif exit_code == 0 and final_text is not None:
        error_text = None
        status = "ok"
    else:
        status = "error"
        # Real mimo 0.1.17 prints the permission auto-reject on stderr and
        # still exits 0, so read stderr whenever it carries a permission
        # marker, not only on a non-zero exit.
        _tail_low = (stderr_tail or "").lower()
        _has_perm = any(mark in _tail_low for mark in _PERMISSION_MARKERS)
        raw_error = (stderr_tail[-1500:] if (exit_code or _has_perm) else None) or (
            "mimo exited with code %s" % exit_code)
        # The real permission auto-reject arrives on stderr with no JSON
        # error event; classify this path like the errors path so the run
        # gets the precise remedy instead of "Unclassified".
        classification = classify_error(raw_error, model=model)
        error_text = "%s. %s" % (raw_error, classification["remedy"])
        if stop_reason is None:
            stop_reason = classification["class"]
            if stop_reason not in ("auth", "limit", "network", "quota"):
                stop_reason = "error"
    if stop_reason is None:
        stop_reason = "ok" if status == "ok" else "error"
    stalled = bool(timed_out and events_count == 0)
    final_text = _scrub_secret(final_text, secret)
    stderr_tail = _scrub_secret(stderr_tail, secret)
    error_text = _scrub_secret(error_text, secret)
    return _result(
        status=status, answer=final_text, exit_code=exit_code,
        error=error_text, tools=tools, events_count=events_count,
        outputs=outputs, started=started, stderr_tail=stderr_tail,
        tokens=tokens, saw_usage=saw_usage,
        priced_cost=priced_cost, vendor_cost_steps=vendor_cost_steps,
        subagent_spawns=subagent_spawns, model=model, cfg=cfg,
        preset=preset, stalled=stalled, timed_out=timed_out,
        stop_reason=stop_reason,
        # Structured quota classification for the harness probe: the
        # class/reset/source/billing of the model that actually ran, so
        # the probe never re-sniffs the rendered remedy prose.
        quota=classification,
        # Record only a lead session id: the new session's own id from the
        # events, or the `-s` value when it was verified and resumed --
        # never a fallback-rejected id (it is not resumable).
        transport_session_id=(session_from_events
                              or (session_id
                                  if session_resume == "resumed" else None)),
        os_sandbox=record_sandbox_meta, session_resume=session_resume,
        owned_files=owned_files, incomplete_usage=incomplete_usage)


def _is_subagent_spawn(name, tool_input):
    """True for an ``actor`` tool call with ``operation.action == "spawn"``."""
    if str(name or "").lower() != "actor":
        return False
    operation = tool_input.get("operation") if isinstance(
        tool_input, dict) else None
    return (isinstance(operation, dict)
            and str(operation.get("action") or "").lower() == "spawn")


def _result(status, answer, exit_code, error, tools, events_count, outputs,
            started, stderr_tail, tokens, saw_usage, priced_cost,
            vendor_cost_steps, subagent_spawns, model, cfg, preset,
            stalled, timed_out, stop_reason, transport_session_id,
            os_sandbox=None, session_resume="none", quota=None,
            owned_files=None, incomplete_usage=False):
    """Assemble the harness-compatible execution dict.

    Use CLI charges where available and price unreported steps from tokens.
    A missing rate leaves the full cost unknown while retaining known charges.

    ``session_resume`` records how a requested resume was handled:
    ``"resumed"`` (verified lead session, ``-s`` passed), ``"fallback"``
    (unknown/unverifiable session: fresh session plus the continuation
    prompt) or ``"none"`` (no session requested).
    """
    subtotal = None
    if not saw_usage:
        cost, cost_known = None, False
        cost_source = "unknown"
        tokens_out = {"input": None, "cache_read": None, "cache_write": None,
                      "output": None, "reasoning": None, "total": None}
        usage = None
    else:
        cost_known = not incomplete_usage
        subtotal = round(priced_cost, 6)
        cost = subtotal if cost_known else None
        cost_source = (("vendor" if vendor_cost_steps else "price_table")
                       if cost_known else "unknown")
        tokens_out = dict(tokens)
        tokens_out["total"] = (tokens["input"] + tokens["cache_read"]
                               + tokens["cache_write"] + tokens["output"]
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
            "incomplete": not cost_known,
        }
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
        "owned_files": list(owned_files or []),
        "tokens_in": tokens_out["input"],
        "cache_read_tokens": tokens_out["cache_read"],
        "cache_write_tokens": tokens_out["cache_write"],
        "tokens_out": tokens_out["output"],
        "reasoning_tokens": tokens_out["reasoning"],
        "total_tokens": tokens_out["total"],
        "estimated_cost_usd": cost,
        "priced_cost_subtotal_usd": subtotal,
        "cost_source": cost_source,
        "cost_known": bool(cost_known),
        "models": [str(model)],
        "usage": usage,
        "stalled": bool(stalled),
        "timed_out": bool(timed_out),
        "stop_reason": stop_reason,
        "transport": "mimo",
        "transport_session_id": transport_session_id,
        "session_resume": session_resume,
        "sandbox": preset,
        "os_sandbox": (os_sandbox if os_sandbox is not None
                       else {"wrapped": False, "kind": "none"}),
        "error_class": ((quota or {}).get("class")
                        if isinstance(quota, dict) else None),
        "remedy": ((quota or {}).get("remedy")
                   if isinstance(quota, dict) else None),
        "quota_reset": ((quota or {}).get("reset")
                        if isinstance(quota, dict) else None),
        "limit_source": ((quota or {}).get("limit_source")
                         if isinstance(quota, dict) else None),
        "billing_family": ((quota or {}).get("billing_family")
                           if isinstance(quota, dict) else None),
    }


class MimoServer:
    """Lifecycle for ``mimo serve`` plus ``mimo run --attach <url>``.

    The server process gets its own session/process group so cleanup can
    never kill the parent.  ``port=0`` means OS-assigned: the bound port is
    learned from the ``mimocode server listening on http://host:port`` line
    the CLI prints on stdout (the only way to learn it), while an explicit
    port may construct the URL directly -- the parsed line still wins when
    present.  A random per-server password is generated at :meth:`start`,
    handed to the child only through the ``MIMOCODE_SERVER_PASSWORD`` env
    var (never argv) and exposed as :attr:`password` so attach runs can
    authenticate.  The password is never logged or included in error text.

    A server is bound to ONE sandbox preset: ``sandbox`` (aliases accepted)
    is normalized into :attr:`preset` at construction and ``workspace`` is
    kept as :attr:`workspace`.  Because ``mimo run --attach`` tools execute
    inside this process, :meth:`start` renders the permission map from
    (preset, workspace) and delivers it through the ``MIMOCODE_CONFIG_CONTENT``
    env var of the serve child -- that map is the only permission config an
    attached execution gets.  :func:`execute` refuses to attach a run whose
    preset differs from this one (and refuses ``attach_url`` without the
    server object).
    """

    def __init__(self, cfg, *, mimo_bin=None, host="127.0.0.1", port=0,
                 ready_timeout=20.0, workspace=None,
                 sandbox="workspace-write"):
        self.cfg = cfg
        self.mimo_bin = (mimo_bin or _cfg_get(cfg, "mimo_bin")
                         or DEFAULT_MIMO_BIN)
        self.host = str(host or "127.0.0.1")
        self.port = int(port or 0)
        self.ready_timeout = float(ready_timeout)
        self.workspace = workspace
        self.preset = _normalize_preset(sandbox)
        self.password = None
        # Honest OS-boundary record for the serve process (it executes the
        # tools of every attached run); set by start(), None before that.
        self.os_sandbox = None
        self._proc = None
        self._url = None
        self._ready_url = None
        self._stderr_path = None

    def start(self):
        """Spawn ``mimo serve`` and return the attach url; raises on failure.

        The tools of every attached run execute inside THIS process, so the
        server child gets the same OS-boundary treatment as a ``mimo run``
        child (BRIEF 3.15.1 C.5/H.3): ``mimo_os_sandbox`` governs the wrap
        independently of ``os_sandbox``, the delete auto-approve variable
        reaches the child only when the wrap is really enforced, and
        ``mimo_os_sandbox=require`` raises instead of starting an
        unsandboxed tool-executing server.  The enforced record is kept on
        :attr:`os_sandbox` so attached executions can report it honestly.
        """
        if self._proc is not None:
            raise RuntimeError("MimoServer already started")
        self.password = secrets.token_urlsafe(24)
        argv = [str(self.mimo_bin), "serve", "--hostname", self.host,
                "--port", str(self.port)]
        # Mirror execute(): an explicitly disabled boundary never wraps and
        # can never inherit the delete auto-approve; an unset legacy config
        # keeps the old unwrapped behaviour; otherwise wrap where the OS
        # provides a boundary and record UNSANDBOXED honestly.
        mode = _mimo_os_sandbox_mode(self.cfg)
        os_sandbox_meta = {"wrapped": False, "kind": "none",
                           "enforcement": "none", "reason": "not_configured"}
        configured = (_cfg_get(self.cfg, "os_sandbox", None) is not None
                      or _cfg_get(self.cfg, "os_sandbox_mode", None) is not None
                      or mode is not None)
        if mode == "off":
            configured = False
            os_sandbox_meta["reason"] = "mimo_os_sandbox_off"
        if configured:
            try:
                from . import safety as _safety
                policy = dict(_safety.sandbox_policy(
                    _mimo_sandbox_cfg(self.cfg, mode)) or {})
                # The OS boundary must match this server's own sandbox
                # preset, not the read-only default.
                policy["sandbox"] = self.preset
                argv, os_sandbox_meta = _safety.wrap_command(
                    argv, policy, self.workspace,
                    extra_writes=_mimo_state_dirs(self.mimo_bin))
            except Exception:
                os_sandbox_meta = {"wrapped": False, "kind": "none",
                                   "enforcement": "none",
                                   "reason": "wrap_failed"}
        if mode == "require" and not os_sandbox_meta.get("wrapped"):
            os_sandbox_meta["blocked"] = True
            self.os_sandbox = os_sandbox_meta
            raise RuntimeError(
                "sandbox_unavailable: mimo_os_sandbox=require but no OS "
                "boundary could be enforced for `mimo serve` (%s); refusing "
                "to start an unsandboxed tool-executing server" % (
                    os_sandbox_meta.get("reason") or "unsupported platform"))
        self.os_sandbox = os_sandbox_meta
        env = worker_env.child_env("mimo")
        env["MIMOCODE_SERVER_PASSWORD"] = self.password
        if self.workspace:
            # Attach-mode tools run inside this process: the bound preset's
            # permission map must live in the SERVER env.
            env["MIMOCODE_CONFIG_CONTENT"] = _render_config(
                self.preset, self.workspace)
        # BRIEF 3.15.1 H item 1: MIMOCODE_AUTO_APPROVE_DELETE silences
        # MiMo's delete prompt but also approves deletes OUTSIDE the
        # workspace, so it reaches the server child ONLY inside an enforced
        # OS sandbox -- and an inherited parent value is stripped otherwise.
        if os_sandbox_meta.get("wrapped") is True:
            env[AUTO_APPROVE_DELETE_ENV] = "1"
        else:
            env.pop(AUTO_APPROVE_DELETE_ENV, None)
        self._stderr_path = _stderr_path()
        stderr_handle = open(self._stderr_path, "w", encoding="utf-8")
        try:
            self._proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=stderr_handle, env=env,
                text=True, bufsize=1, **_popen_kwargs())
        except Exception as exc:
            self._proc = None
            try:
                stderr_handle.close()
            except Exception:
                pass
            self.cleanup()
            raise RuntimeError(
                "mimo serve could not be started: %s" % exc) from exc
        try:
            stderr_handle.close()
        except Exception:
            pass
        self._ready_url = None
        thread = threading.Thread(
            target=self._pump_stdout, args=(self._proc.stdout,), daemon=True)
        thread.start()
        fallback = ("http://%s:%s" % (self.host, self.port)
                    if self.port else None)
        self._url = None
        deadline = time.time() + self.ready_timeout
        while time.time() < deadline:
            if self._proc.poll() is not None:
                break
            if self._ready_url:
                self._url = self._ready_url
            elif fallback:
                self._url = fallback
            if self._url and self.ready():
                return self._url
            time.sleep(0.05)
        tail = _scrub_secret(_read_tail(self._stderr_path, 500), self.password)
        target = self._url or fallback or "http://%s:%s" % (self.host,
                                                            self.port)
        self.stop()
        self.cleanup()
        raise RuntimeError("mimo serve did not become ready on %s%s" % (
            target, (": " + tail.strip()) if tail.strip() else ""))

    def _pump_stdout(self, stream):
        """Drain serve stdout and capture the ``listening on`` ready line."""
        try:
            for raw in iter(stream.readline, ""):
                match = _READY_LINE_RE.search(raw)
                if match:
                    self._ready_url = match.group(1)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def ready(self):
        """True when ``GET <url>/global/health`` returns 2xx.

        ``/healthz`` returns 503 on the real CLI and is never a readiness
        signal.  With a password set every probe sends ``Authorization:
        Basic`` for user ``mimocode``; 401/403 -- like any non-2xx -- reports
        not-ready and :meth:`start` retries within ``ready_timeout``.
        Last resort only: when the HTTP request is entirely unreachable
        (no response at all), a bare TCP connect is tried -- that proves a
        listener exists, not that the server is healthy.
        """
        if self._proc is None or self._proc.poll() is not None:
            return False
        url = self._url
        if not url and self.port:
            url = "http://%s:%s" % (self.host, self.port)
        if not url:
            return False
        status = _health_request(url, self.password, timeout=1.0)
        if status is not None:
            return status
        # HTTP entirely unreachable: TCP connect as the documented last
        # resort (degraded signal -- listener present, health unknown).
        try:
            sock = socket.create_connection((self.host, self._port()), 1.0)
            sock.close()
            return True
        except Exception:
            return False

    def _port(self):
        if self.port:
            return self.port
        if self._url:
            try:
                return int(self._url.rsplit(":", 1)[-1])
            except ValueError:
                return 0
        return 0

    def stop(self, timeout=5.0):
        """SIGTERM the process group + all descendants, SIGKILL after timeout."""
        proc = self._proc
        if proc is None:
            return
        # ``returncode`` None means the child is alive or an unreaped zombie:
        # its pid is still ours and safe to walk/signal.  Once reaped the pid
        # may be reused, so never touch it.
        if getattr(proc, "returncode", None) is None:
            if os.name == "nt":
                try:
                    proc.terminate()
                except Exception:
                    pass
                deadline = time.time() + float(timeout)
                while proc.poll() is None and time.time() < deadline:
                    time.sleep(0.05)
                if proc.poll() is None:
                    _kill_process(proc)
            else:
                # Snapshot BEFORE signalling: the vendor binary may have done
                # setsid()/setpgid() (invisible to killpg) and reparents to
                # launchd once the wrapper dies, hiding the ppid trail.
                descendants = []
                if _platforms is not None:
                    try:
                        descendants = _platforms.descendant_pids(proc.pid)
                    except Exception:
                        descendants = []
                    _platforms.kill_tree(
                        proc.pid, grace=float(timeout),
                        alive=(lambda _pid: proc.poll() is None),
                        descendants=descendants)
                else:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    except Exception:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                    deadline = time.time() + float(timeout)
                    while proc.poll() is None and time.time() < deadline:
                        time.sleep(0.05)
                    if proc.poll() is None:
                        _kill_process(proc)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass

    def cleanup(self):
        """Idempotent teardown for finally/crash paths."""
        try:
            self.stop()
        except Exception:
            pass
        self._proc = None
        if self._stderr_path:
            try:
                os.unlink(self._stderr_path)
            except Exception:
                pass
            self._stderr_path = None


def ping(cfg, *, model=None, mimo_bin=None, timeout=45.0):
    """Probe a MiMo target; ``ok`` when the answer contains READY."""
    probe_model = (model or _cfg_get(cfg, "mimo_probe_model")
                   or DEFAULT_PROBE_MODEL)
    tmp_root = tempfile.mkdtemp(prefix="mimo-ping-")
    try:
        result = execute(
            cfg, tmp_root, "Reply with exactly READY and nothing else.",
            model=probe_model, label="probe", sandbox="read-only",
            mimo_bin=mimo_bin, timeout=timeout)
    finally:
        try:
            shutil.rmtree(tmp_root, ignore_errors=True)
        except Exception:
            pass
    answer = result.get("answer")
    answer_text = "" if answer is None else str(answer)
    return {"ok": "READY" in answer_text,
            "answer": answer_text,
            "error": result.get("error")}
