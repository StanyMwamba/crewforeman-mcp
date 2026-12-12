"""Codex CLI worker adapter: run, parse, review scoring, ping.

Drives the ``codex`` CLI (``codex exec --json``) as a CrewForeman worker::

    codex exec --json -c analytics.enabled=false
        -c otel.exporter="none" -c otel.trace_exporter="none"
        -c otel.metrics_exporter="none" --sandbox <mode>
        [--skip-git-repo-check] --cd <workspace> [-m model] [-o FILE] <brief>

Reviewer/audit/probe roles run ``--sandbox read-only``; builders run
``--sandbox workspace-write`` (both spellings verified against codex-cli
0.171.0 ``codex exec --help``).  ``--skip-git-repo-check`` is added only
for workspaces outside a git checkout (codex 0.171.0 documents it for
non-git workspaces); it never changes the sandbox mode, so read-only
reviews stay read-only.

The child runs with ``stdin=DEVNULL`` and the caller should pass a
``timeout``: codex-cli 0.171.0 waits on open stdin ("Reading additional
input from stdin...") and hangs forever, so an inherited open pipe would
stall the run until the deadline tree-kills it.

Auth is ``codex login`` (ChatGPT subscription); never a key on argv or env.
CrewForeman MUST NEVER pass ``--dangerously-bypass-approvals-and-sandbox``
or ``--full-auto`` for reviews.  The public API mirrors
:mod:`crewforeman_mcp.muse_worker`: ``is_codex_target``, ``build_argv``,
``parse_event``, ``execute``, ``ping`` and ``resume``.

JSONL events (real sample:
``tests/fixtures/codex/codex-0.171.0-exec.jsonl``): ``thread.started`` /
``turn.started`` / ``item.started`` / ``item.completed`` /
``turn.completed`` with ``usage`` (``input_tokens`` /
``cached_input_tokens`` / ``cache_write_input_tokens`` / ``output_tokens``
/ ``reasoning_output_tokens``); the final text also via ``-o FILE``.

Subscription billing: tokens are recorded but no dollars are metered, so
results carry ``estimated_cost_usd`` ``"subscription"`` (the literal
string, never numeric 0, never unknown-as-error) with ``cost_source``
``"subscription"``; the result header renders this as
``cost: subscription``.

Telemetry: every ``exec`` argv carries ``-c analytics.enabled=false``
plus explicit OTLP exporter disables
(``-c otel.exporter="none" -c otel.trace_exporter="none"
-c otel.metrics_exporter="none"``), and the child environment is scrubbed
of ``OTEL_*`` exporter variables, per the owner's no-telemetry rule.
Provable here (pinned by tests + verified against codex-cli 0.171.0):
the ``[otel]`` keys ``exporter``/``trace_exporter``/``metrics_exporter``
and the ``"none"`` variant are accepted by the CLI's own config loader
(an unknown key or variant is rejected with
``unknown configuration field`` / ``unknown variant``, including for
``-c`` overrides under ``--strict-config``, which was checked against
the installed binary), and no ``OTEL_*`` variable reaches the child
process.  NOT verified end to end: whether the running CLI actually
sends nothing when every exporter is ``"none"`` — acceptance proves the
keys are real, not that telemetry is off.  The lead retest also found
codex silently accepts misspelled ``-c`` keys, so argv acceptance alone
proves nothing about effect.  Treat the flags as documented intent with
validated spellings, not a verified off-switch.

Python 3.9 compatible; standard library only.  Cross-platform
(macOS/Linux/Windows): no reverse DNS, Windows-safe process-tree kill,
normalised paths.
"""

from __future__ import annotations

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

from . import worker_env

try:
    from . import platforms as _platforms
except ImportError:  # standalone use
    _platforms = None


DEFAULT_CODEX_BIN = "codex"
# Empty = omit ``-m``; the CLI uses its configured default model (this
# matches model_policy.DEFAULT_CODEX_MODEL and config codex_default_model).
DEFAULT_MODEL = ""
DEFAULT_PROBE_MODEL = ""
CODEX_VENDOR = "OpenAI (Codex)"
CODEX_PROVIDER_ID = "codex"

# Case-insensitive substring aliases resolving a provider/model/vendor
# label to the Codex vendor.
CODEX_ALIASES = ("codex",)

FORBIDDEN_FLAGS = (
    "--dangerously-bypass-approvals-and-sandbox",
    "--full-auto",
)

# Owner's no-telemetry rule: every ``exec`` argv carries these config
# overrides.  See the module docstring for what is provable vs unverified.
# The three ``otel.*`` keys are the CLI's own TOML keys (verified against
# codex-cli 0.171.0: unknown keys/variants are rejected, including for
# ``-c`` under ``--strict-config``); each ``"none"`` unit variant disables
# its signal's exporter, independent of ``analytics.enabled`` and of any
# OTLP endpoint configured in ``$CODEX_HOME/config.toml``.
ANALYTICS_CONFIG = ("-c", "analytics.enabled=false")
OTEL_EXPORTER_OFF = (
    "-c", 'otel.exporter="none"',
    "-c", 'otel.trace_exporter="none"',
    "-c", 'otel.metrics_exporter="none"',
)

SKIP_GIT_REPO_CHECK = "--skip-git-repo-check"

# Verified against codex-cli 0.171.0 (``codex exec --help``): ``-s,
# --sandbox`` takes read-only, workspace-write or danger-full-access.
# CrewForeman never emits danger-full-access.
ALLOWED_SANDBOX = ("read-only", "workspace-write")

LOGIN_MARKERS = (
    "not logged in",
    "codex login",
    "please log in",
    "authentication required",
    "auth.json",
)

QUOTA_MARKERS = (
    "you've hit your usage limit",
    "hit your usage limit",
    "usage limit",
    "quota exceeded",
    "exceeded_current_quota",
    "insufficient_quota",
    "out of credit",
    "rate limit",
    "too many requests",
)

THREAD_LIMIT_MARKERS = (
    "collab spawn failed: agent thread limit reached",
    "agent thread limit reached",
)

CODEX_CONCURRENCY_STATE_FILENAME = "codex-concurrency.json"

RESUME_FALLBACK_PROMPT = "Continue from the workspace state."

_POLL_SECONDS = 0.2
_SENTINEL = object()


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
    return str(value) if value is not None else default


def is_codex_target(provider="", model="", vendor=""):
    """True when provider/model/vendor resolves to the Codex vendor."""
    for value in (provider, model, vendor):
        low = str(value or "").lower()
        for alias in CODEX_ALIASES:
            if alias in low:
                return True
    return False


# Automatic model discovery: read the bounded local cache Codex itself
# maintains at ``<CODEX_HOME>/models_cache.json`` (``~/.codex`` by
# default). No subprocess is spawned: the file is the CLI's own model
# catalogue, so reading it needs no network and no auth change. Cached
# per resolved path and content digest (success and failure alike);
# any failure returns [] so callers fall back to the static allow-list.
_MODEL_LIST_CACHE = {}
_MODEL_LIST_TTL = 300.0
_MODEL_LINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
_MODEL_CACHE_MAX_BYTES = 2 * 1024 * 1024
_MODEL_CACHE_MAX_ENTRIES = 512


def _drop_codex_cache_for_path(path, keep_key=None):
    """Drop cached entries for *path* (stale signatures); never raises."""
    try:
        keys = list(_MODEL_LIST_CACHE.keys())
    except Exception:
        return
    for key in keys:
        try:
            if key == keep_key:
                continue
            if key == path or (isinstance(key, tuple) and key
                               and key[0] == path):
                del _MODEL_LIST_CACHE[key]
        except Exception:
            continue


def list_models(cfg=None, codex_bin=None, timeout=10.0):
    """Return model ids from ``<CODEX_HOME>/models_cache.json``.

    ``codex_bin`` and ``timeout`` are accepted only for backward
    compatibility and are ignored: discovery spawns no subprocess, so
    there is no binary to run and no deadline to enforce. Best effort
    and never raises; any unreadable, oversized, or malformed cache
    yields ``[]`` so callers fall back to the static allow-list.

    Every call stats the resolved path, bounded-reads it in binary,
    and caches under ``(path, (mtime_ns, size), sha256_digest)``: a
    changed digest re-parses immediately even when coarse mtime
    granularity (e.g. Windows) leaves size and mtime unchanged, while
    an identical digest proves identical content so the cached decode
    is served within the TTL (an expired entry re-parses to the same
    result). A missing/unstatable/unreadable file
    yields ``[]`` without serving stale ids.

    Entry filtering is fail-closed when a field is present but keeps
    the absent-fields-include rule: an entry with no ``supported``
    and/or no ``visibility`` key is included, while a present
    ``supported`` that is ``False``, ``0`` (but not ``True``), or a
    string lowering to ``"false"``/``"0"``/``"no"``/``"hidden"``
    excludes the entry, and a present ``visibility`` whose
    stripped-lowercased string form is not
    ``"list"``/``"visible"``/``"true"``/``"1"`` excludes it too.
    """
    # codex_bin/timeout intentionally unused (see docstring).
    _ = (codex_bin, timeout)
    try:
        home = str(_cfg_get(cfg, "codex_home", "") or "").strip()
        if not home:
            home = str(os.environ.get("CODEX_HOME") or "").strip()
        if not home:
            home = os.path.join(os.path.expanduser("~"), ".codex")
        else:
            home = os.path.expanduser(home)
        path = os.path.abspath(os.path.join(home, "models_cache.json"))
    except Exception:
        return []
    try:
        stat_result = os.stat(path)
        signature = (stat_result.st_mtime_ns, stat_result.st_size)
    except Exception:
        _drop_codex_cache_for_path(path)
        return []
    now = time.time()
    try:
        with open(path, "rb") as handle:
            raw = handle.read(_MODEL_CACHE_MAX_BYTES + 1)
    except Exception:
        _drop_codex_cache_for_path(path)
        return []
    try:
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
    except Exception:
        _drop_codex_cache_for_path(path)
        return []
    cache_key = (path, signature, digest)
    try:
        cached = _MODEL_LIST_CACHE.get(cache_key)
    except Exception:
        cached = None
    if cached is not None:
        try:
            if now - cached[0] < _MODEL_LIST_TTL:
                return list(cached[1])
        except Exception:
            pass
    models = []
    try:
        if len(raw) > _MODEL_CACHE_MAX_BYTES:
            raise ValueError("models_cache.json exceeds size bound")
        data = json.loads(raw)
        if isinstance(data, dict):
            entries = data.get("models")
            if isinstance(entries, list):
                for entry in entries[:_MODEL_CACHE_MAX_ENTRIES]:
                    if not isinstance(entry, dict):
                        continue
                    if "supported" in entry:
                        supported = entry.get("supported")
                        if (supported is False
                                or (supported == 0
                                    and supported is not True)
                                or (isinstance(supported, str)
                                    and supported.strip().lower() in (
                                        "false", "0", "no", "hidden"))):
                            continue
                    if "visibility" in entry:
                        if str(entry.get("visibility")).strip(
                                ).lower() not in (
                                    "list", "visible", "true", "1"):
                            continue
                    slug = str(
                        entry.get("slug") or entry.get("id") or "").strip()
                    if (slug and _MODEL_LINE_RE.match(slug)
                            and slug not in models):
                        models.append(slug)
    except Exception:
        models = []
    try:
        _drop_codex_cache_for_path(path, keep_key=cache_key)
        _MODEL_LIST_CACHE[cache_key] = (now, tuple(models))
    except Exception:
        pass
    return list(models)


def is_discovered_model(cfg, model, codex_bin=None):
    """True when the installed Codex CLI itself lists *model*."""
    try:
        return str(model or "") in list_models(cfg, codex_bin=codex_bin)
    except Exception:
        return False


def visible_catalog(cfg=None, codex_bin=None, timeout=10.0):
    """Static plus discovered Codex models (operator-visible listing)."""
    seen = []
    for name in list_models(cfg, codex_bin=codex_bin, timeout=timeout):
        if name not in seen:
            seen.append(name)
    return sorted(seen)


def is_login_error(text):
    """True when CLI output indicates the user must run ``codex login``."""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in LOGIN_MARKERS)


def is_quota_error(text):
    """True when CLI output indicates a Codex usage/quota limit was hit."""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in QUOTA_MARKERS)


def is_thread_limit_error(text):
    """True when CLI output indicates the Codex collab sub-agent thread limit was reached."""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in THREAD_LIMIT_MARKERS)


def _sniff_reset(text):
    """Extract a reset timestamp or 'try again at <time>' from *text*."""
    raw = str(text or "")
    match = re.search(r"x-rate-?limit-reset\s*[:=]\s*([^\s,;]+)",
                      raw, re.IGNORECASE)
    if match:
        return match.group(1).rstrip(".,;:)\"'")
    match = re.search(
        r"try\s+again\s+(?:at|after|in)\s+([^.\n;]+)", raw, re.IGNORECASE)
    if match:
        return match.group(1).strip().rstrip(".,;:)\"'")
    return ""


def classify_error(text):
    """Classify a Codex error into auth/quota/thread_limit/error."""
    body = str(text or "").strip()
    reset = _sniff_reset(body)
    if is_login_error(body):
        return {"class": "auth", "remedy": login_error_message(body),
                "resumable": True, "reset": reset or None}
    if is_quota_error(body):
        remedy = ("OpenAI (Codex) usage limit or quota reached: %s"
                  % (body[:300] if body else "wait for reset and resume."))
        if reset and reset.lower() not in remedy.lower():
            remedy += " Reset at %s." % reset
        return {"class": "quota", "remedy": remedy,
                "resumable": True, "reset": reset or None}
    if is_thread_limit_error(body):
        return {"class": "thread_limit",
                "remedy": ("OpenAI (Codex) sub-agent thread limit reached: %s"
                           % body[:300]),
                "resumable": True, "reset": None}
    return {"class": "error", "remedy": body, "resumable": False,
            "reset": reset or None}


def _default_agent_limit(cfg=None):
    """Computed host capacity for *cfg*; constant 8 only if capacity fails."""
    try:
        from . import capacity
        value = capacity.fallback_concurrency(cfg)
        coerced = int(value)
        if coerced >= 1:
            return coerced
    except Exception:
        pass
    return 8


def read_codex_limit(cfg=None):
    """Return the effective Codex sub-agent concurrency limit and source.

    A positive config override or a recorded backoff suggestion is a real
    cap and is tightened to ``min(real, computed)`` (source unchanged);
    with no real limit the computed host capacity applies (source
    ``"inferred_capacity"``).  ``values_seen`` carries
    ``"inferred_capacity"``.
    """
    computed = _default_agent_limit(cfg)
    raw = _cfg_get(cfg, "codex_max_concurrent_agents", None)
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
    state_dir = _cfg_get(cfg, "state_dir", "")
    if state_dir:
        try:
            path = os.path.join(
                os.path.expanduser(str(state_dir)),
                CODEX_CONCURRENCY_STATE_FILENAME)
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                suggested = data.get("suggested_limit") or data.get("limit")
                if isinstance(suggested, int) and suggested > 0:
                    return {"limit": min(suggested, computed),
                            "source": str(data.get("source") or "backoff"),
                            "values_seen": {"state": suggested,
                                            "default": computed,
                                            "inferred_capacity": computed}}
        except Exception:
            pass
    return {"limit": computed, "source": "inferred_capacity",
            "values_seen": {"default": computed,
                            "inferred_capacity": computed}}


def get_concurrency(cfg=None):
    """Convenience wrapper returning the effective Codex sub-agent limit."""
    return read_codex_limit(cfg)["limit"]


def note_limit_error(cfg=None, source="thread_limit"):
    """Record a Codex sub-agent thread limit backoff event."""
    previous = read_codex_limit(cfg)["limit"]
    suggested = max(1, previous // 2)
    try:
        import datetime as _dt
        recorded_at = _dt.datetime.now(
            _dt.timezone.utc).isoformat(timespec="seconds")
    except Exception:
        recorded_at = ""
    record = {"recorded_at": recorded_at, "source": source,
              "previous_limit": previous, "suggested_limit": suggested,
              "limit": suggested}
    path = None
    raw = _cfg_get(cfg, "state_dir", "")
    if raw:
        try:
            directory = os.path.expanduser(str(raw))
            os.makedirs(directory, exist_ok=True)
            target = os.path.join(directory, CODEX_CONCURRENCY_STATE_FILENAME)
            tmp = target + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
            os.replace(tmp, target)
            path = target
        except OSError:
            path = None
    return {"suggested_limit": suggested, "recorded_at": recorded_at,
            "path": path, "previous": previous}


def login_error_message(detail=""):
    """Human-actionable error for the not-logged-in state."""
    base = "codex not logged in; run `codex login` and retry"
    detail = str(detail or "").strip().splitlines()
    first = detail[0][:300] if detail else ""
    return "%s: %s" % (base, first) if first else base


def _sandbox_for_role(role):
    """Sandbox mode for a phase role (verified spellings only).

    Reviewer/audit/probe roles are read-only; every other role
    (builders, mixed workers) gets workspace-write so it can write
    its own workspace.  danger-full-access is never used.
    """
    low = str(role or "").lower()
    if low.startswith(("review", "audit", "probe")):
        return "read-only"
    return "workspace-write"


def _workspace_in_git(workspace):
    """True when ``workspace`` is inside a git checkout (``.git`` found)."""
    try:
        current = os.path.abspath(str(workspace))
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


def _codex_env():
    """Child environment for the codex process: no OTEL exporter vars."""
    return worker_env.child_env("codex")


def build_argv(brief, workspace, model=None, output_file=None,
               codex_bin=None, sandbox="read-only",
               skip_git_repo_check=None):
    """Build ``codex exec --json`` argv.

    ``codex exec --json -c analytics.enabled=false
    -c otel.exporter="none" -c otel.trace_exporter="none"
    -c otel.metrics_exporter="none" --sandbox <mode>
    [--skip-git-repo-check] --cd <workspace> [-m model] [-o FILE]
    <brief>``.  Raises ``AssertionError`` if a forbidden flag would be
    emitted or the sandbox mode is not an allowed spelling.

    ``skip_git_repo_check`` defaults to True outside a git checkout
    (codex 0.171.0 requires the flag there) and False inside one; pass it
    explicitly to override.  It never changes the sandbox mode: review
    roles stay ``read-only``.
    """
    if sandbox not in ALLOWED_SANDBOX:
        raise AssertionError("refusing codex sandbox mode: %r" % (sandbox,))
    if skip_git_repo_check is None:
        skip_git_repo_check = not _workspace_in_git(workspace)
    argv = [
        str(codex_bin or DEFAULT_CODEX_BIN),
        "exec",
        "--json",
        ANALYTICS_CONFIG[0],
        ANALYTICS_CONFIG[1],
    ]
    argv.extend(OTEL_EXPORTER_OFF)
    argv.extend([
        "--sandbox",
        str(sandbox),
    ])
    if skip_git_repo_check:
        argv.append(SKIP_GIT_REPO_CHECK)
    argv.extend([
        "--cd",
        str(workspace),
    ])
    if model:
        argv.extend(["-m", str(model)])
    if output_file:
        argv.extend(["-o", str(output_file)])
    argv.append(str(brief))
    for flag in argv:
        if flag in FORBIDDEN_FLAGS:
            raise AssertionError("forbidden codex flag constructed: %s"
                                 % flag)
    return argv


def parse_event(line):
    """Normalise one ``codex exec --json`` JSONL line; never raises."""
    try:
        event = json.loads(line) if not isinstance(line, dict) else line
    except (json.JSONDecodeError, TypeError, ValueError):
        return {"kind": "unknown", "raw": line}
    if not isinstance(event, dict):
        return {"kind": "unknown", "raw": line}
    etype = str(event.get("type") or "")
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
    text = ""
    if isinstance(item.get("text"), str):
        text = item["text"]
    elif isinstance(event.get("text"), str):
        text = event["text"]
    error = ""
    raw_err = event.get("error")
    if isinstance(raw_err, dict):
        if isinstance(raw_err.get("message"), str):
            error = raw_err["message"]
        elif isinstance(raw_err.get("text"), str):
            error = raw_err["text"]
    elif isinstance(raw_err, str):
        error = raw_err
    elif etype in ("turn.failed", "error") and isinstance(
            event.get("message"), str):
        error = event["message"]
    return {
        "kind": etype or "unknown",
        "item_type": str(item.get("type") or ""),
        "text": text,
        "error": error,
        "usage": dict(usage),
        "status": str(item.get("status") or ""),
        "raw": event,
    }


def _merge_usage(total, update):
    for key, value in (update or {}).items():
        try:
            total[key] = int(total.get(key, 0)) + int(value)
        except (TypeError, ValueError):
            continue
    return total


def tokens_from_usage(usage):
    """Map codex ``turn.completed`` usage to harness token counters."""
    usage = usage or {}

    def _int(key):
        try:
            return int(usage.get(key, 0))
        except (TypeError, ValueError):
            return 0

    return {
        "input": _int("input_tokens"),
        "cache_read": _int("cached_input_tokens"),
        "cache_write": _int("cache_write_input_tokens"),
        "output": _int("output_tokens"),
        "reasoning": _int("reasoning_output_tokens"),
    }


_SCORE_RES = (
    re.compile(r"\bscore\s*[:=]?\s*(\d+(?:\.\d+)?)\s*/\s*10\b",
               re.IGNORECASE),
    re.compile(r"\b(\d+(?:\.\d+)?)\s*/\s*10\b"),
    re.compile(r"\bscore\b[^\d]{0,20}(\d+(?:\.\d+)?)", re.IGNORECASE),
)


def extract_review(text, usage=None):
    """Extract score 0-10, blocking defects and fix list from review text."""
    text = str(text or "")
    score = None
    for regex in _SCORE_RES:
        match = regex.search(text)
        if not match:
            continue
        try:
            score = max(0.0, min(10.0, float(match.group(1))))
        except ValueError:
            continue
        break
    blocking = []
    fixes = []
    section = None
    for line in text.splitlines():
        stripped = line.strip()
        lowered = stripped.lower()
        if "blocking defect" in lowered or lowered.startswith("blocking"):
            section = "blocking"
            continue
        if lowered.startswith(("fix", "required fix", "recommendation",
                               "next step")):
            section = "fixes"
            continue
        if re.match(r"^([-*]|\d+[.)])\s+\S", stripped):
            cleaned = re.sub(r"^([-*]|\d+[.)])\s+", "", stripped)
            if section == "blocking":
                blocking.append(cleaned)
            elif section == "fixes":
                fixes.append(cleaned)
    tokens = tokens_from_usage(usage or {})
    return {
        "text": text,
        "score": score,
        "blocking_defects": blocking,
        "fixes": fixes,
        "tokens": tokens,
        # Subscription billing: dollars are not metered per call. Codex
        # runs are never priced from openai catalog rows (subscription
        # stays distinct from API-billed openai targets).
        "estimated_cost_usd": "subscription",
        "cost_source": "subscription",
        "cost_known": True,
    }


def _result(status, answer, exit_code, error, tools, events_count,
            outputs, started, stderr_tail, tokens, model, role,
            session_resume, thread_id, review, stalled=False,
            timed_out=False, stop_reason=None, usage_models=None,
            error_class=None, remedy=None, quota_reset=None, sandbox=None):
    tokens_out = dict(tokens)
    tokens_out["total"] = (tokens.get("input", 0)
                            + tokens.get("cache_read", 0)
                            + tokens.get("cache_write", 0)
                            + tokens.get("output", 0)
                            + tokens.get("reasoning", 0))
    usage = {
        "input_tokens": tokens_out["input"],
        "cache_read_tokens": tokens_out["cache_read"],
        "cache_write_tokens": tokens_out["cache_write"],
        "output_tokens": tokens_out["output"],
        "reasoning_tokens": tokens_out["reasoning"],
        "total_tokens": tokens_out["total"],
        "models": [str(model)] if model else [],
        "estimated_cost_usd": "subscription",
        "cost_source": "subscription",
        "cost_known": True,
    }
    if stop_reason is None:
        stop_reason = "ok" if status == "ok" else "error"
    review = review or {}
    out = {
        "status": status,
        "answer": answer,
        "exit_code": exit_code,
        "error": error,
        "tools_used": dict(tools),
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
        "estimated_cost_usd": "subscription",
        "cost_source": "subscription",
        "cost_known": True,
        "models": [str(model)] if model else [],
        "usage": usage,
        "stalled": bool(stalled),
        "timed_out": bool(timed_out),
        "stop_reason": stop_reason,
        "transport": "codex",
        "transport_session_id": thread_id,
        "session_resume": session_resume,
        "score": review.get("score"),
        "blocking_defects": list(review.get("blocking_defects", [])),
        "fixes": list(review.get("fixes", [])),
        "thread_id": thread_id,
        "sandbox": sandbox or _sandbox_for_role(role),
        "os_sandbox": {"wrapped": False, "kind": "none",
                       "reason": "codex manages its own sandbox"},
        "provider_id": CODEX_PROVIDER_ID,
    }
    if error_class:
        out["error_class"] = error_class
    if remedy:
        out["remedy"] = remedy
    if quota_reset:
        out["quota_reset"] = quota_reset
    return out


def _read_output_file(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


def _kill_tree(proc):
    """Kill a codex process and its whole tree (never raises)."""
    if proc is None or proc.returncode is not None:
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


def preflight(codex_bin=None, timeout=20.0):
    """Check the codex CLI exists; surface the login error clearly."""
    binary = str(codex_bin or DEFAULT_CODEX_BIN)
    try:
        proc = subprocess.run(
            [binary, "--version"], capture_output=True, text=True,
            timeout=timeout, env=_codex_env())
    except FileNotFoundError:
        return {"ok": False, "error": "codex CLI not found on PATH"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "codex --version timed out"}
    output = "%s\n%s" % (proc.stdout or "", proc.stderr or "")
    if is_login_error(output):
        return {"ok": False, "error": login_error_message(output)}
    if proc.returncode != 0:
        detail = output.strip().splitlines()
        first = detail[0][:300] if detail else "exit %s" % proc.returncode
        return {"ok": False, "error": "codex preflight failed: %s" % first}
    return {"ok": True, "version": (proc.stdout or "").strip()}


_ZERO_TOKENS = {"input": 0, "cache_read": 0, "cache_write": 0, "output": 0,
                "reasoning": 0}


def _codex_error_detail(err_text, exit_code):
    """Most useful line of a failed ``codex exec`` stderr.

    codex 0.171.0 always prints "Reading additional input from stdin..."
    first, so the first line hides the real cause; prefer the last ERROR
    line, then the last non-banner line.
    """
    lines = [line.strip() for line in str(err_text or "").splitlines()
             if line.strip()]
    useful = [line for line in lines
              if not line.startswith("Reading additional input from stdin")]
    errors = [line for line in useful if " ERROR " in line or "error=" in line
              or line.lower().startswith("error")]
    pick = (errors or useful or lines)
    if not pick:
        return "exit %s" % exit_code
    return pick[-1][:500]


def execute(cfg, workspace, task, model=None, role="builder",
            session_id=None, output_file=None, progress_cb=None,
            cancel_check=None, timeout=None, codex_bin=None,
            live_usage_cb=None, proc_cb=None, requested_sandbox=None):
    """Run one ``codex exec --json`` job and return a harness result dict.

    Streams JSONL events off stdout, sums ``turn.completed`` usage,
    prefers ``-o FILE`` content for the final answer when provided,
    extracts the review score/defects/fixes, and honours ``timeout`` /
    ``cancel_check``.  Cancel kills the whole process tree
    (``platforms.kill_tree`` over a ``descendant_pids`` snapshot;
    ``terminate_tree`` on Windows).

    The child runs with ``stdin=DEVNULL`` (codex 0.171.0 hangs forever on
    an open stdin pipe) and without ``OTEL_*`` exporter variables; always
    pass a ``timeout`` as well, since a wedged child can only be reaped
    by the deadline or ``cancel_check``.

    Auth failures map to the ``codex login`` error.  ``session_id`` has
    no verified CLI resume flag, so a passed id starts a fresh run with
    the continue-from-workspace prompt (``session_resume`` records
    ``"fallback"`` / ``"none"``).  ``proc_cb`` receives the live Popen
    so registries can tree-kill it on cancel.
    """
    started = time.time()
    try:
        workspace = (_platforms.canonical_path(str(workspace))
                     if _platforms is not None
                     else os.path.abspath(str(workspace)))
    except Exception:
        workspace = str(workspace)
    model = model or _cfg_text(cfg, "codex_default_model", "")
    binary = codex_bin or _cfg_text(cfg, "codex_bin", "") or DEFAULT_CODEX_BIN
    session_resume = "none"
    effective_task = task
    if session_id:
        session_resume = "fallback"
        effective_task = "%s\n\n%s" % (RESUME_FALLBACK_PROMPT, task)
    brief = str(effective_task)

    sandbox = ("read-only" if requested_sandbox == "read-only"
               else _sandbox_for_role(role))
    check = preflight(codex_bin=binary)
    if not check.get("ok"):
        return _result(
            sandbox=sandbox, status="error", answer=None, exit_code=None,
            error=check.get("error"), tools={}, events_count=0,
            outputs=[], started=started, stderr_tail="",
            tokens=dict(_ZERO_TOKENS), model=model, role=role,
            session_resume=session_resume, thread_id=None, review={})

    try:
        argv = build_argv(brief, workspace, model=model,
                         output_file=output_file, codex_bin=binary,
                         sandbox=sandbox)
    except AssertionError as exc:
        return _result(
            sandbox=sandbox, status="error", answer=None, exit_code=None,
            error="invalid codex invocation: %s" % exc, tools={},
            events_count=0, outputs=[], started=started, stderr_tail="",
            tokens=dict(_ZERO_TOKENS), model=model, role=role,
            session_resume=session_resume, thread_id=None, review={})

    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=_codex_env(), **_popen_kwargs())
    except FileNotFoundError:
        return _result(
            sandbox=sandbox, status="error", answer=None, exit_code=None,
            error="codex CLI not found on PATH", tools={},
            events_count=0, outputs=[], started=started, stderr_tail="",
            tokens=dict(_ZERO_TOKENS), model=model, role=role,
            session_resume=session_resume, thread_id=None, review={}, stop_reason="launch_error")
    except OSError as exc:
        return _result(
            sandbox=sandbox, status="error", answer=None, exit_code=None,
            error="cannot start codex: %s" % exc, tools={},
            events_count=0, outputs=[], started=started, stderr_tail="",
            tokens=dict(_ZERO_TOKENS), model=model, role=role,
            session_resume=session_resume, thread_id=None, review={}, stop_reason="launch_error")
    if proc_cb is not None:
        try:
            proc_cb(proc)
        except Exception:
            pass

    event_queue = queue.Queue()

    def _pump(stream):
        try:
            for raw in iter(stream.readline, ""):
                event_queue.put(raw)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass
            event_queue.put(_SENTINEL)

    thread = threading.Thread(target=_pump, args=(proc.stdout,),
                              daemon=True)
    thread.start()
    deadline = (started + float(timeout)) if timeout else None

    tools = {}
    usage = {}
    texts = []
    event_errors = []
    thread_id = None
    events_count = 0
    timed_out = False
    cancelled = False
    while True:
        if cancel_check is not None:
            try:
                if cancel_check():
                    cancelled = True
                    _kill_tree(proc)
                    break
            except Exception:
                pass
        if deadline is not None and time.time() > deadline:
            timed_out = True
            _kill_tree(proc)
            break
        try:
            line = event_queue.get(timeout=_POLL_SECONDS)
        except queue.Empty:
            line = None
        if line is _SENTINEL:
            break
        if line is None or not str(line).strip():
            if proc.poll() is not None and event_queue.empty():
                break
            continue
        events_count += 1
        try:
            raw = json.loads(line)
        except Exception:
            raw = None
        parsed = parse_event(raw if isinstance(raw, dict) else line)
        if live_usage_cb is not None:
            try:
                live_usage_cb(raw if isinstance(raw, dict) else line,
                              parsed)
            except Exception:
                pass
        if (isinstance(raw, dict) and raw.get("thread_id")
                and not thread_id):
            thread_id = str(raw["thread_id"])
        if parsed.get("usage"):
            _merge_usage(usage, parsed["usage"])
        if parsed.get("error"):
            event_errors.append(str(parsed["error"]))
        elif parsed.get("kind") in ("turn.failed", "error") and parsed.get("text"):
            event_errors.append(str(parsed["text"]))
        # Final answer comes from agent_message completions.
        if (parsed.get("kind") == "item.completed"
                and parsed.get("item_type") == "agent_message"
                and parsed.get("text")):
            texts.append(parsed["text"])
        elif parsed.get("kind") not in ("unknown",):
            tools[parsed.get("kind")] = tools.get(parsed.get("kind"), 0) + 1
        if progress_cb is not None:
            try:
                progress_cb("%s: %d event(s), %d s"
                            % (role, events_count,
                               round(time.time() - started)))
            except Exception:
                pass
    try:
        _, stderr = proc.communicate(timeout=10)
    except Exception:
        stderr = ""
    exit_code = proc.returncode
    stderr_tail = str(stderr or "").strip()[-2000:]
    tokens = tokens_from_usage(usage)
    for key in ("input", "cache_read", "cache_write", "output",
                "reasoning"):
        tokens[key] = tokens.get(key, 0)

    combined_signal = "\n".join(event_errors + ([stderr_tail] if stderr_tail else []))
    if is_thread_limit_error(combined_signal):
        try:
            note_limit_error(cfg, source="thread_limit")
        except Exception:
            pass

    if cancelled:
        review = extract_review("\n".join(texts), usage)
        return _result(
            sandbox=sandbox, status="cancelled", answer=None, exit_code=exit_code,
            error="codex run cancelled", tools=tools,
            events_count=events_count, outputs=[], started=started,
            stderr_tail=stderr_tail, tokens=tokens, model=model,
            role=role, session_resume=session_resume,
            thread_id=thread_id, review=review, stop_reason="cancelled")
    if timed_out:
        review = extract_review("\n".join(texts), usage)
        return _result(
            sandbox=sandbox, status="error", answer=None, exit_code=exit_code,
            error="codex run timed out after %ss" % timeout, tools=tools,
            events_count=events_count, outputs=[], started=started,
            stderr_tail=stderr_tail, tokens=tokens, model=model,
            role=role, session_resume=session_resume,
            thread_id=thread_id, review=review, timed_out=True,
            stop_reason="time limit")
    if exit_code != 0 or (event_errors and not texts):
        err_text = str(stderr or "").strip()
        full_err = "\n".join(event_errors + ([err_text] if err_text else []))
        if is_login_error(full_err):
            review = extract_review("\n".join(texts), usage)
            return _result(
                sandbox=sandbox, status="error", answer=None, exit_code=exit_code,
                error=login_error_message(full_err), tools=tools,
                events_count=events_count, outputs=[], started=started,
                stderr_tail=stderr_tail, tokens=tokens, model=model,
                role=role, session_resume=session_resume,
                thread_id=thread_id, review=review,
                stop_reason="auth", error_class="auth")
        if event_errors:
            detail = event_errors[-1].strip()[:500]
        else:
            detail = _codex_error_detail(err_text, exit_code)
        classified = classify_error(full_err or detail)
        err_class = classified.get("class") or "error"
        stop_reason = "quota" if err_class == "quota" else (
            "auth" if err_class == "auth" else "error")
        if err_class == "quota":
            error_msg = classified.get("remedy") or (
                "codex exec failed: %s" % detail)
        else:
            error_msg = "codex exec failed: %s" % detail
        review = extract_review("\n".join(texts), usage)
        return _result(
            sandbox=sandbox, status="error", answer=None, exit_code=exit_code,
            error=error_msg, tools=tools,
            events_count=events_count, outputs=[], started=started,
            stderr_tail=stderr_tail, tokens=tokens, model=model,
            role=role, session_resume=session_resume,
            thread_id=thread_id, review=review,
            stop_reason=stop_reason, error_class=err_class,
            remedy=classified.get("remedy"),
            quota_reset=classified.get("reset"))

    final_text = "\n".join(t for t in texts if t).strip()
    if output_file:
        file_text = _read_output_file(output_file).strip()
        if file_text:
            final_text = file_text
    review = extract_review(final_text, usage)
    return _result(
        sandbox=sandbox, status="ok", answer=final_text or None, exit_code=exit_code or 0,
        error=None, tools=tools, events_count=events_count, outputs=[],
        started=started, stderr_tail=stderr_tail, tokens=tokens,
        model=model, role=role, session_resume=session_resume,
        thread_id=thread_id, review=review)


def ping(cfg, model=None, codex_bin=None, timeout=45.0):
    """Probe a Codex target; ``ok`` when the answer contains READY."""
    probe_model = (model or _cfg_text(cfg, "codex_probe_model", "")
                   or _cfg_text(cfg, "codex_default_model", ""))
    tmp_root = tempfile.mkdtemp(prefix="codex-ping-")
    try:
        result = execute(
            cfg, tmp_root, "Reply with exactly READY and nothing else.",
            model=probe_model, role="probe", codex_bin=codex_bin,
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


def resume(cfg, workspace, task, session_id=None, **kwargs):
    """Resume a Codex thread; unknown ids fall back to a fresh session.

    There is no verified CLI resume flag, so the run restarts with the
    continue-from-workspace prompt (``session_resume`` records
    ``"fallback"``); an explicit id is echoed back on the result for
    chaining.
    """
    result = execute(cfg, workspace, task, session_id=session_id,
                     **kwargs)
    if session_id and not result.get("thread_id"):
        result["thread_id"] = session_id
        result["transport_session_id"] = session_id
    return result
