"""DeepSeek Harness integration: headless execution, --json event parsing and
session-log cost accounting.

Harness writes a session transcript per run under
``~/.dsh/sessions/<cwd-encoded>/<session-id>/session.v4.jsonl.zstd``. The logs
are compressed with zstd; this module uses the ``zstd`` binary when available
and otherwise reports cost as unknown (never guesses when nothing is readable).
"""

import datetime as dt
import hashlib
import json
import os
import posixpath
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

from . import worker_env
from . import api
from . import audit as audit_mod
from . import authority
from . import crosscheck as crosscheck_mod
from . import budget as budget_mod
from . import checkpoints
from . import credentials
from . import health
from . import jobs
from . import concurrency
from . import events as events_mod
from . import failure_notes as failure_notes_mod
from . import observability
from . import platforms
from . import progress
from . import render
from . import model_overlay
from . import model_policy
from . import model_usage as model_usage_mod
from . import path_scope
from . import review_context
from . import review_progress as review_progress_mod
from . import reviewer_backup as reviewer_backup_mod
from . import reviewer_vendor
from . import safety
from . import scaling
from . import slices as slices_mod
from . import spend as spend_mod
from . import status as status_mod
from . import transport as transport_mod
from . import work as work_mod
from . import writesets as writesets_mod
from . import builder_backup
from .quality import (DEFAULT_QUALITY_TARGET, build_finisher_task, build_harness_task,
                      build_review_task, build_revision_task,
                      build_score_reprompt_task, choose_agents,
                      convergence_decision, defect_kind, extract_quality_score,
                      parse_review, persist_signatures, plan_escalation,
                      quality_default, recurring_lessons)
from .skills import (append_lesson, detect_skill, detect_skill_legacy,
                     detect_skill_match, distill_lesson, lesson_signal,
                     load_skill)
from .store import find_run, load_runs, new_run, save_run

TOOL_TYPES = ("tool_call", "tool/call", "tool-call", "tool_use", "tool-use")
FINAL_TYPES = ("final", "result", "done", "completion", "completed")
ERROR_TYPES = ("error", "failed", "failure")

# Watchdog tuning: how often the monitor checks for silence, and how long a
# terminated Harness process gets to exit before it is killed.
STALL_POLL_SECONDS = 0.25
STOP_GRACE_SECONDS = 2.0
# A deliberate stop (time limit / stall / cancel) must keep draining the
# child's stdout while any process in its group can still write.  Closing the
# read end early made dsh's session-log flush fail with "flush on a closed
# handle".  The drain continues past STOP_DRAIN_SECONDS while the group is
# alive; STOP_DRAIN_HARD_SECONDS is the absolute bound (drain + SIGTERM grace +
# a final reaping window) before the stream is abandoned to the daemon pump.
STOP_DRAIN_SECONDS = 3.0
STOP_DRAIN_HARD_SECONDS = STOP_DRAIN_SECONDS + STOP_GRACE_SECONDS + 2.0
# After the direct child exits, keep draining inherited stdout while its
# process group is alive: a grandchild may flush one last event.  The bound
# covers the old one-second window plus the graceful-kill grace.  At the bound
# the inherited group is terminated (SIGTERM, then SIGKILL) so a silent or
# never-exit grandchild is reaped instead of leaking a process and reader
# thread; the stream is abandoned only if the group still refuses to die.
EXIT_DRAIN_SECONDS = 1.0
EXIT_GROUP_DRAIN_SECONDS = EXIT_DRAIN_SECONDS + STOP_GRACE_SECONDS + 2.0
# Once the whole group is gone, keep reading this long so a last chunk that
# was already in flight is not lost.  EOF normally ends the drain sooner.
POST_GROUP_DRAIN_SECONDS = 0.5
# A bounded queue applies backpressure to a flooding child instead of growing
# memory without limit.  ``select`` cannot poll an anonymous pipe on Windows
# (WSAENOTSOCK 10038), so a daemon reader thread is the single reader on every
# platform; it uses the same raw-read/EOF contract the POSIX loop used.
STDOUT_QUEUE_CHUNKS = 64
USE_STDOUT_PUMP = True
# ``_execute_once``/``_execute_once_impl`` accept ``whole_job_limit`` so the
# absolute phase ceiling can tell an unlimited whole job (0/None) from a
# positive per-process request.  This sentinel means "not provided"; direct
# callers keep using their per-process ``limit`` for the old fallback.
_WHOLE_JOB_LIMIT_UNSET = object()
# Queue sentinel posted by the pump at a real EOF.  Without it a blocked
# ``read`` cannot see ``_eof`` until its poll timeout expires, which added one
# full poll interval to every child phase (and to the deterministic gate).
_STDOUT_EOF = object()


class _StdoutPump:
    """Read a child stdout pipe from a daemon thread (all platforms).

    The pump is the single owner of the stream.  It reads raw bytes, queues
    them with backpressure, and closes the stream only in this thread after
    the blocking read returns EOF.  ``close`` merely asks the reader to stop;
    the waiting thread must never close the stream while a grandchild in the
    child's process group may still be flushing its session log.  A pump that
    is asked to stop while blocked is deliberately left to the daemon thread
    instead of being closed from the caller.
    """

    def __init__(self, stream, max_chunks=STDOUT_QUEUE_CHUNKS):
        self._stream = stream
        self._queue = queue.Queue(maxsize=max_chunks)
        self._stop = threading.Event()
        self._eof = threading.Event()
        self._real_eof = threading.Event()
        self._thread = threading.Thread(
            target=self._pump, name="dsh-stdout-reader", daemon=True)
        self._thread.start()

    def _pump(self):
        saw_eof = False
        try:
            while not self._stop.is_set():
                try:
                    chunk = os.read(self._stream.fileno(), 65536)
                except (OSError, ValueError):
                    break
                if not chunk:
                    saw_eof = True
                    break
                while not self._stop.is_set():
                    try:
                        self._queue.put(chunk, timeout=STALL_POLL_SECONDS)
                        break
                    except queue.Full:
                        continue
        finally:
            self._eof.set()
            # Close only after a real EOF.  A stop request, an abandoned
            # reader, or a stream closed by a test must not make this thread
            # close the read end under a still-running process group.
            if saw_eof:
                self._real_eof.set()
                # Wake a blocked reader immediately instead of making it
                # discover the EOF at the end of its poll timeout.  If the
                # bounded queue is full the reader already has data to drain
                # and falls back to the ``_eof`` check on the next read.
                try:
                    self._queue.put_nowait(_STDOUT_EOF)
                except queue.Full:
                    pass
                try:
                    self._stream.close()
                except Exception:
                    pass

    def read(self, timeout):
        """Return bytes, ``b""`` at EOF, or ``None`` when idle."""
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            return b"" if self._eof.is_set() else None
        if item is _STDOUT_EOF:
            # Keep EOF sticky: every later read must return ``b""`` too.
            try:
                self._queue.put_nowait(_STDOUT_EOF)
            except queue.Full:
                pass
            return b""
        return item

    def close(self):
        # Do not close the stream here: only the pump thread may close it,
        # and only after its blocking read returned EOF.
        self._stop.set()

    def eof(self):
        """True only after a real pipe EOF (not a stop/error/abandon)."""
        return self._real_eof.is_set()


# A reviewer's background child may still be writing its session log when the
# direct child exits, so its final activity scan is delayed by one short
# settle window.  Product runs keep the proven 1 s window; the unit suite
# compresses it because its fake children write synchronously before exiting.
REVIEWER_ACTIVITY_SETTLE_SECONDS = 1.0
# A rescue finisher is deliberately short, and never gets zero seconds just
# because the builder used the whole per-process max_seconds budget.
FINISHER_MAX_SECONDS = 480.0
FINISHER_FLOOR_SECONDS = 60.0


# --------------------------------------------------------------------- cwd/logs

def _as_cost(value):
    """Numeric cost for arithmetic.

    Codex (ChatGPT subscription) reports ``estimated_cost_usd`` as the
    literal ``"subscription"``: no dollars are metered, so it adds 0 to
    sums and ceilings instead of crashing ``float()``.
    """
    if isinstance(value, str) and value.strip().lower() == "subscription":
        return 0.0
    return float(value)


def encode_workspace(workspace):
    """Encoded session directory for a cwd; one shared Harness-parity helper."""
    return progress.encode_workspace(workspace)


def _mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _filter_session_ids(paths, session_ids):
    if not session_ids:
        return paths
    return [path for path in paths if path.parent.name in session_ids]


def find_session_logs(cfg, workspace, since=None, session_ids=None, session_dirs=None):
    """Find session logs for a workspace, newest first.

    First looks in the encoded workspace directory. If that is missing, scans
    recent logs elsewhere under the sessions root and matches the ``cwd`` in the
    session header (reading ~/.dsh/sessions is explicitly allowed).
    ``session_dirs`` adds extra session roots (for example a reviewer's private
    DSH_HOME) without changing the default single-root behaviour.
    """
    bases = []
    for root in [cfg.dsh_sessions_dir] + list(session_dirs or []):
        try:
            base = Path(root).expanduser()
        except TypeError:
            continue
        if base.is_dir() and base not in bases:
            bases.append(base)
    if not bases:
        return []
    # A session log for this run is created/written after ``since``. Do not
    # include prior runs' logs from the same shared workspace.
    cutoff = (time.time() - 300) if since is None else (float(since) - 5)
    found = []
    for base in bases:
        encoded_dir = base / encode_workspace(workspace)
        if not encoded_dir.is_dir():
            continue
        for pattern in ("*.jsonl.zstd", "*.jsonl.zst", "*.jsonl"):
            for path in encoded_dir.rglob(pattern):
                try:
                    if path.is_file() and path.stat().st_mtime >= cutoff:
                        found.append(path)
                except OSError:
                    continue
    found = _filter_session_ids(found, session_ids)
    if found:
        return sorted(set(found), key=_mtime, reverse=True)

    # Fallback: other workspace folders. Only inspect recent, small-ish files.
    candidates = []
    for base in bases:
        try:
            for pattern in ("*.jsonl.zstd", "*.jsonl.zst", "*.jsonl"):
                for path in base.rglob(pattern):
                    try:
                        if path.is_file() and path.stat().st_mtime >= cutoff:
                            candidates.append(path)
                    except OSError:
                        continue
        except OSError:
            continue
    if not candidates:
        return []
    candidates.sort(key=_mtime, reverse=True)
    targets = {str(workspace), str(Path(workspace).resolve())}
    for path in candidates[:100]:
        text = decompress_log(path, cfg)
        if text is None:
            continue
        first = next((line for line in text.splitlines() if line.strip()), "")
        try:
            header = json.loads(first)
        except Exception:
            continue
        if isinstance(header, dict) and str(header.get("cwd") or "") in targets:
            found.append(path)
    found = _filter_session_ids(found, session_ids)
    return sorted(set(found), key=_mtime, reverse=True)


def resolve_zstd(cfg):
    """Find zstd even when the server was launched with a minimal PATH."""
    binary = shutil.which(cfg.zstd_bin or "zstd")
    if binary:
        return binary
    for candidate in ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd"):
        if Path(candidate).is_file():
            return candidate
    return None


def decompress_log(path, cfg):
    """Return the log text, or ``None`` if the zstd binary is unavailable."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix in (".jsonl", ".json", ".log"):
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return None
    binary = resolve_zstd(cfg)
    if not binary:
        return None
    try:
        proc = subprocess.run([binary, "-dc", str(path)], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=120)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace")


# ------------------------------------------------------------------- cost parse

def _num(container, names):
    return budget_mod._num(container, names)


def _model_from_event(obj):
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    message = data.get("message") if isinstance(data.get("message"), dict) else {}
    source = message.get("source") if isinstance(message.get("source"), dict) else {}
    data_source = data.get("source") if isinstance(data.get("source"), dict) else {}
    candidates = (
        source.get("model"), message.get("model"), data.get("model"),
        data_source.get("model"), obj.get("model"),
    )
    for candidate in candidates:
        if candidate:
            return str(candidate)
    return None


def _usage_from_pair(event, parsed):
    """Normalized usage from a raw event, else its parsed form."""
    for src in (event, parsed):
        if not isinstance(src, dict):
            continue
        try:
            usage = _usage_from_event(src)
        except Exception:
            usage = None
        if usage:
            return usage
    return None


def _model_from_pair(event, parsed):
    """Worker model from a raw event, else its parsed form."""
    for src in (event, parsed):
        if not isinstance(src, dict):
            continue
        try:
            model = _model_from_event(src)
        except Exception:
            model = None
        if model:
            return model
        rows = src.get("models")
        if not isinstance(rows, list):
            payload = src.get("payload")
            rows = payload.get("models") if isinstance(
                payload, dict) else None
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("model"):
                    return str(row.get("model"))
    return None


_INPUT_TOKEN_KEYS = ("inputTokens", "input_tokens", "prompt_tokens", "uncachedInputTokens")
_CACHE_TOKEN_KEYS = ("cacheReadTokens", "cache_read_tokens", "prompt_cache_hit_tokens",
                     "cached_input_tokens", "cache_write_input_tokens")
_OUTPUT_TOKEN_KEYS = ("outputTokens", "output_tokens", "completion_tokens")
_SESSION_TOKEN_KEYS = _INPUT_TOKEN_KEYS + _CACHE_TOKEN_KEYS + _OUTPUT_TOKEN_KEYS


def _usage_from_event(obj):
    if not isinstance(obj, dict):
        return None
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    message = data.get("message") if isinstance(data.get("message"), dict) else {}
    for candidate in (data.get("usage"), message.get("usage"), obj.get("usage")):
        if isinstance(candidate, dict):
            if any(key in candidate for key in _SESSION_TOKEN_KEYS):
                return candidate
    # Muse vendor shapes: the raw ``run.usage`` envelope carries
    # ``payload.models`` and the parsed event carries ``models``; each
    # row names per-model tokens.  Aggregate into the standard token
    # dict the live guard prices so Muse spend meters against the
    # same whole-job ceiling as every other vendor.
    models = None
    if isinstance(obj.get("models"), list):
        models = obj.get("models")
    else:
        payload = obj.get("payload")
        if isinstance(payload, dict) and isinstance(
                payload.get("models"), list):
            models = payload.get("models")
    if models:
        total_in = total_cached = total_out = 0

        def _add(value):
            try:
                number = float(value)
            except (TypeError, ValueError):
                return 0
            if number != number or number in (float("inf"), float("-inf")):
                return 0
            return int(number) if number > 0 else 0

        for item in models:
            if not isinstance(item, dict):
                continue
            for key in ("input_tokens", "inputTokens", "prompt_tokens",
                        "uncachedInputTokens", "input"):
                if item.get(key) is not None:
                    total_in += _add(item.get(key))
                    break
            for key in ("cached_tokens", "cached", "cache_read_tokens",
                        "cacheReadTokens", "prompt_cache_hit_tokens",
                        "cached_input_tokens", "cache_write_input_tokens"):
                if item.get(key) is not None:
                    total_cached += _add(item.get(key))
                    break
            for key in ("output_tokens", "outputTokens",
                        "completion_tokens", "output"):
                if item.get(key) is not None:
                    total_out += _add(item.get(key))
                    break
        # A models list marks a usage event even when every row prices
        # at zero tokens (a finished call with no metered tokens):
        # return the aggregate so vendors stay metered, and let the
        # guard ignore the zero-price observation.
        usage = {"input_tokens": total_in,
                 "cache_read_tokens": total_cached,
                 "output_tokens": total_out}
        for item in models:
            if isinstance(item, dict) and item.get("model"):
                usage["model"] = str(item.get("model"))
                break
        return usage
    return None


def _normalise_prices(entry):
    """Normalise a configured price row to miss/hit/out per million tokens."""
    if not isinstance(entry, dict):
        return None
    miss = entry.get("input", entry.get("miss"))
    hit = entry.get("cache_read",
                    entry.get("cache_hit", entry.get("hit")))
    out = entry.get("output", entry.get("out"))
    # All three rates are required: turning a partial row into zero would
    # fabricate a low cost and claim cost_known=true.
    if miss is None or hit is None or out is None:
        return None
    try:
        return {"miss": float(miss), "hit": float(hit), "out": float(out)}
    except (TypeError, ValueError):
        return None


def _config_prices(cfg, name):
    """Return one configured price map (never a non-dict)."""
    try:
        getter = getattr(cfg, "get", None)
        value = getter(name, None) if callable(getter) else getattr(cfg, name, None)
    except Exception:
        value = None
    return value if isinstance(value, dict) else {}


def _price_key_match(model, key, prefix=False):
    """Match a full ``provider/model`` or a bare model id, exact before prefix."""
    model = str(model or "")
    key = str(key or "")
    if not model or not key:
        return False
    model_bare = model.split("/", 1)[1] if "/" in model else model
    key_bare = key.split("/", 1)[1] if "/" in key else key
    if prefix:
        return (model.startswith(key)
                or (bool(model_bare) and model_bare.startswith(key_bare)))
    return (model == key
            or (bool(model_bare) and model_bare == key_bare))


def _lookup_price_table(model, table, prefix=False):
    if not isinstance(table, dict):
        return None, None
    for known, entry in table.items():
        if _price_key_match(model, known, prefix=prefix):
            resolved = _normalise_prices(entry)
            if resolved is not None:
                return resolved, known
    return None, None


def _capacity_cfg_view(cfg):
    """Dict view of the capacity caps on ``cfg`` (Config object or dict).

    Mirrors ``authority._capacity_cfg_view``: caps are normalised via
    ``capacity.normalised_cap`` so ``"auto"``/None/garbage stay ``"auto"``
    and explicit ints (including 0) are preserved.  ``cfg`` may be a
    Config object or a plain dict; missing keys read as ``"auto"``.
    """
    def _get(name, default):
        if cfg is None:
            return default
        getter = getattr(cfg, "get", None)
        if callable(getter):
            try:
                value = getter(name, default)
            except Exception:
                return default
            return default if value is None else value
        value = getattr(cfg, name, default)
        return default if value is None else value
    try:
        from . import capacity as _capacity
        view = {}
        for key in ("max_explicit_subagents", "default_subagents",
                    "subagent_soft_cap"):
            try:
                view[key] = _capacity.normalised_cap(_get(key, "auto"))
            except Exception:
                view[key] = "auto"
        view["max_waves"] = _get("max_waves", 4)
        view["max_explicit_subagents_ceiling"] = _get("max_explicit_subagents_ceiling", None)
        view["capacity_resources"] = _get("capacity_resources", None)
        return view
    except Exception:
        return {"max_explicit_subagents": "auto",
                "default_subagents": "auto", "subagent_soft_cap": "auto",
                "max_waves": 4, "max_explicit_subagents_ceiling": None,
                "capacity_resources": None}


def _effective_max_explicit(cfg):
    """Resolved hard maximum for an explicit subagent count (int >= 1).

    ``"auto"``/None/garbage resolve host-derived via
    ``capacity.effective_max_explicit``; a positive explicit cap only
    tightens and ``0`` means auto for this key.  ``resources`` is omitted
    entirely (passing ``None`` explicitly would bypass cfg injection).
    Never raises.
    """
    try:
        from . import capacity as _capacity
        return max(1, int(_capacity.effective_max_explicit(
            _capacity_cfg_view(cfg))))
    except Exception:
        pass
    try:
        from . import capacity as _capacity
        return max(1, int(_capacity.effective_max_explicit({})))
    except Exception:
        pass
    try:
        from . import capacity as _capacity
        return max(1, int(getattr(_capacity, "FALLBACK_TOTAL_CAPACITY", 1) or 1))
    except Exception:
        return 1


def _run_max_explicit(run, cfg):
    """Recorded explicit maximum for ``run``, resolved when absent.

    A positive recorded value wins (resumed runs keep the ceiling they
    were created with); a missing/zero/garbage value resolves through
    :func:`_effective_max_explicit` instead of a hardcoded fallback.
    """
    try:
        value = int((run or {}).get("max_explicit_subagents") or 0)
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else _effective_max_explicit(cfg)


def _catalog_prices_for(model, cfg, provider):
    """Fresh exact catalog prices (miss/hit/out) for ``model``, or None.

    Exact vendor+model lookup only, never prefix-matched. Codex
    subscription targets are never priced here. A fresh exact row prices
    any model (including ``muse-ember-1.1``); an absent/stale row stays
    unknown -- no prefix derivation from another model's row.
    """
    if not provider or str(provider).lower() == "codex":
        return None
    name = str(model or "")
    bare = name.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    try:
        from . import price_catalog
    except Exception:
        return None
    for candidate in dict.fromkeys((name, bare)):
        if not candidate:
            continue
        try:
            row = price_catalog.catalog_row(cfg, provider, candidate)
        except Exception:
            return None
        resolved = _normalise_prices(row) if isinstance(row, dict) else None
        if resolved is not None:
            return resolved
    return None


def _prices_for(model, prices=None, fallback_prices=None,
                include_builtin=True, catalog_cfg=None,
                catalog_provider=None):
    """Resolve model prices from up to two maps, then the built-in table.

    Exact keys win over prefixes. A partial/invalid row is ignored instead of
    becoming zero, so it falls through to the next map or HARNESS_PRICES.
    When ``catalog_provider`` is given, a fresh exact catalog row is consulted
    after the operator maps and before the built-in table (never
    prefix-matched).
    """
    for prefix in (False, True):
        for table in (prices, fallback_prices):
            resolved, known = _lookup_price_table(model, table, prefix=prefix)
            if resolved is not None:
                return resolved, known
    if catalog_provider:
        resolved = _catalog_prices_for(model, catalog_cfg, catalog_provider)
        if resolved is not None:
            return resolved, model or "unknown"
    if not include_builtin:
        return None, model or "unknown"
    for prefix in (False, True):
        resolved, known = _lookup_price_table(model, api.HARNESS_PRICES,
                                              prefix=prefix)
        if resolved is not None:
            return resolved, known
    return None, model or "unknown"


def _reviewer_price_table(cfg):
    """Reviewer prices with model_prices as fallback for the headless path.

    Reviewer entries are inserted first so a reviewer-only row wins even when
    the two maps spell the same model differently (``model`` vs
    ``provider/model``); invalid reviewer rows never displace a valid generic
    row. Fresh exact deepseek catalog rows fill remaining keys after the
    operator tables and before the built-in table (reviewers are dsh
    models); stale/corrupt catalogs serve nothing.
    """
    merged = {}
    for table in (_config_prices(cfg, "reviewer_prices"),
                  _config_prices(cfg, "model_prices")):
        for key, entry in table.items():
            if _normalise_prices(entry) is not None:
                merged.setdefault(key, entry)
    try:
        from . import price_catalog
        catalog = price_catalog.load_catalog(cfg)
        # ``_rows`` is vendor->{model->row}.  Only a fresh catalog may be
        # enumerated: stale/missing/corrupt loads already serve ``{}``,
        # but guard on state explicitly so a future non-fresh row set can
        # never leak into reviewer pricing.  Enumeration is required here
        # (unknown deepseek model ids cannot be looked up one by one), so
        # the fresh-state guard is the boundary; every fresh exact row
        # (including ``muse-ember-1.1`` when present) is admitted.
        if getattr(catalog, "state", None) == "fresh":
            rows = getattr(catalog, "_rows", None)
            vendor_rows = rows.get("deepseek") if isinstance(rows, dict) else None
            if isinstance(vendor_rows, dict):
                for model_id, raw_row in vendor_rows.items():
                    if not isinstance(model_id, str) or not model_id:
                        continue
                    if _normalise_prices(raw_row) is not None:
                        merged.setdefault(model_id, raw_row)
    except Exception:
        pass
    return merged


def parse_session_usage(text, default_model="deepseek-flash", prices=None):
    """Sum usage from decoded session JSONL.

    Deduplicates repeated usage attached to the same assistant message. Input
    tokens are uncached input; cache reads are billed at the cache-hit rate.
    """
    input_tokens = cache_read = output_tokens = 0
    messages = 0
    models = {}
    unknown_models = []
    seen = set()
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        usage = _usage_from_event(obj)
        if not usage:
            continue
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        key = message.get("id") or data.get("id") or obj.get("id")
        if not key:
            seq = obj.get("seq", data.get("seq"))
            key = ((obj.get("type"), seq, message.get("role"))
                   if seq is not None else ("no-stable-key", messages))
        model = _model_from_event(obj) or default_model
        invalid = any(budget_mod._token_count(usage[key]) is None
                      for key in _SESSION_TOKEN_KEYS if key in usage)
        if invalid and model not in unknown_models:
            unknown_models.append(model)
        if key in seen:
            continue
        seen.add(key)
        inp = _num(usage, _INPUT_TOKEN_KEYS)
        cache = _num(usage, _CACHE_TOKEN_KEYS)
        out = _num(usage, _OUTPUT_TOKEN_KEYS)
        input_tokens += inp
        cache_read += cache
        output_tokens += out
        messages += 1
        bucket = models.setdefault(model, {"input": 0, "cache_read": 0, "output": 0})
        bucket["input"] += inp
        bucket["cache_read"] += cache
        bucket["output"] += out
        rates, _ = _prices_for(model, prices)
        amount, known = budget_mod._price_usage(rates, inp, cache, out, 0)
        subtotal, finite = budget_mod._sum_amounts(
            (bucket.get("priced_cost_subtotal_usd", 0.0), amount))
        bucket["priced_cost_subtotal_usd"] = subtotal
        if (not known or not finite or rates is None) and model not in unknown_models:
            unknown_models.append(model)

    total_cost, finite = budget_mod._sum_amounts(
        bucket["priced_cost_subtotal_usd"] for bucket in models.values())
    cost_known = bool(messages) and not unknown_models and finite
    return {
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + cache_read + output_tokens,
        "messages": messages,
        "models": models,
        "unknown_models": unknown_models,
        "estimated_cost_usd": round(total_cost, 6) if cost_known else None,
        "priced_cost_subtotal_usd": round(total_cost, 6),
        "cost_known": cost_known,
    }


def read_session_usage(cfg, workspace, since, session_ids=None, exclude_paths=None,
                       session_dirs=None, prices=None, default_model="deepseek-flash"):
    """Aggregate usage for all session logs of a run. Returns ``(usage, paths, reason)``."""
    paths = find_session_logs(cfg, workspace, since, session_ids=session_ids,
                              session_dirs=session_dirs)
    if exclude_paths:
        excluded = {str(path) for path in exclude_paths}
        paths = [path for path in paths if str(path) not in excluded]
    if not paths:
        roots = [str(cfg.dsh_sessions_dir)]
        roots += [str(Path(root).expanduser()) for root in (session_dirs or [])]
        return None, [], "no session log found under %s" % ", ".join(roots)
    aggregate = {
        "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0,
        "total_tokens": 0, "messages": 0, "models": {}, "unknown_models": [],
        "estimated_cost_usd": 0.0, "priced_cost_subtotal_usd": 0.0,
        "cost_known": True,
    }
    readable = []
    unreadable = 0
    for path in paths:
        text = decompress_log(path, cfg)
        if text is None:
            unreadable += 1
            continue
        first = next((line for line in text.splitlines() if line.strip()), "")
        try:
            header = json.loads(first)
        except Exception:
            header = {}
        header_cwd = header.get("cwd") if isinstance(header, dict) else None
        workspace_names = {str(workspace), str(Path(workspace).resolve())}
        if header_cwd and str(header_cwd) not in workspace_names:
            # Encoded directory names are lossy; do not bill another workspace.
            unreadable += 1
            continue
        readable.append(str(path))
        parsed = parse_session_usage(text, default_model=default_model,
                                     prices=prices)
        for key in ("input_tokens", "cache_read_tokens", "output_tokens",
                    "total_tokens", "messages"):
            aggregate[key] += parsed[key]
        subtotal, finite = budget_mod._sum_amounts((
            aggregate["priced_cost_subtotal_usd"], parsed["priced_cost_subtotal_usd"]))
        aggregate["priced_cost_subtotal_usd"] = subtotal
        aggregate["cost_known"] &= finite and (
            not parsed["messages"] or bool(parsed["cost_known"]))
        for model, bucket in parsed["models"].items():
            target = aggregate["models"].setdefault(model, {"input": 0, "cache_read": 0, "output": 0})
            for field in ("input", "cache_read", "output"):
                target[field] += bucket[field]
            subtotal, finite = budget_mod._sum_amounts((
                target.get("priced_cost_subtotal_usd", 0.0),
                bucket["priced_cost_subtotal_usd"]))
            target["priced_cost_subtotal_usd"] = subtotal
            aggregate["cost_known"] &= finite
        for model in parsed["unknown_models"]:
            if model not in aggregate["unknown_models"]:
                aggregate["unknown_models"].append(model)
    if not readable:
        reason = "session logs found but zstd is unavailable or unreadable"
        if unreadable and resolve_zstd(cfg) is None:
            reason = "zstd binary not found; harness cost unknown"
        return None, [str(p) for p in paths], reason
    aggregate["priced_cost_subtotal_usd"] = round(
        aggregate["priced_cost_subtotal_usd"], 6)
    aggregate["incomplete"] = bool(unreadable or not aggregate["cost_known"])
    if unreadable:
        aggregate["cost_known"] = False
        aggregate["estimated_cost_usd"] = None
        reason = ("%d session log(s) could not be read; cost unknown"
                  % unreadable)
    elif not aggregate["cost_known"] or aggregate["messages"] == 0:
        aggregate["cost_known"] = False
        aggregate["estimated_cost_usd"] = None
        if (prices is not None and aggregate["unknown_models"]
                and all(model == "unknown-reviewer-model"
                        for model in aggregate["unknown_models"])):
            reason = ("reviewer model name missing from session logs; no "
                      "configured price can be applied")
        elif prices is not None and aggregate["unknown_models"]:
            reason = ("no configured reviewer price for %s"
                      % ", ".join(aggregate["unknown_models"]))
        else:
            reason = "unrecognised model or no usage entries in session logs"
    else:
        aggregate["cost_known"] = True
        aggregate["estimated_cost_usd"] = aggregate["priced_cost_subtotal_usd"]
        reason = None
    return aggregate, readable, reason


def _reviewer_usage_aggregate(entries):
    """Aggregate token usage and known cost across reviewer review entries."""
    input_tokens = cached_tokens = output_tokens = total_tokens = 0
    models = {}
    known = True
    cost_rows = []
    for entry in entries or []:
        if not isinstance(entry, dict) or entry.get("kind", "review") != "review":
            continue
        cost_rows.append(entry)
        usage = entry.get("usage") if isinstance(entry.get("usage"), dict) else {}
        inp = entry.get("tokens_in")
        cached = entry.get("cache_read_tokens")
        out = entry.get("tokens_out")
        total = entry.get("total_tokens")
        if inp is None:
            inp = usage.get("input_tokens")
        if cached is None:
            cached = usage.get("cache_read_tokens")
        if out is None:
            out = usage.get("output_tokens")
        if total is None:
            total = usage.get("total_tokens")
        inp, cached, out = int(inp or 0), int(cached or 0), int(out or 0)
        total = int(total if total is not None else inp + cached + out)
        input_tokens += inp
        cached_tokens += cached
        output_tokens += out
        total_tokens += total
        _add_model_usage(models, entry)
    cost, known = _running_cost(cost_rows)
    known = bool(cost_rows) and known
    return {
        "input": input_tokens,
        "cached": cached_tokens,
        "output": output_tokens,
        "total": total_tokens,
        "models": models,
        "cost_known": known,
        "estimated_cost_usd": cost if known else None,
        "priced_cost_subtotal_usd": cost,
    }


# ----------------------------------------------------------------- event parse

def _content_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
        return "".join(parts)
    return ""


def parse_event(event):
    """Normalise one Harness ``--json`` event. Returns a dict or ``None``."""
    if not isinstance(event, dict):
        return None
    typ = str(event.get("type") or "").lower()
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    if typ in TOOL_TYPES:
        name = event.get("name") or event.get("tool") or data.get("name")
        if not isinstance(name, str):
            name = None
        if not name:
            for candidate in (event.get("call"), data.get("call"), data.get("tool")):
                if isinstance(candidate, dict) and candidate.get("name"):
                    name = candidate.get("name")
                    break
        return {"kind": "tool", "name": str(name or "tool")}
    if typ in ("session", "session/start"):
        session_id = (event.get("id") or event.get("sessionId")
                      or data.get("id") or data.get("sessionId"))
        # Normalise every adapter's live session event to the key set the
        # live-session capture checks (session_id / session /
        # transport_session_id): a real dsh ``{"type": "session", "id": ...}``
        # event previously carried only ``id`` and never tripped the
        # immediate session persist -- the handle reached the record only
        # post-return, so a mid-run kill lost resumability.
        return {"kind": "session",
                "id": str(session_id) if session_id else None,
                "session_id": str(session_id) if session_id else None}
    if typ in FINAL_TYPES:
        text = (event.get("text") or event.get("answer") or event.get("content")
                or event.get("result") or data.get("text") or data.get("answer")
                or data.get("content") or data.get("result") or data.get("output"))
        return {"kind": "final", "text": _content_text(text)}
    if typ in ERROR_TYPES:
        message = (event.get("message") or event.get("error") or data.get("message")
                   or data.get("error") or json.dumps(event)[:500])
        if not isinstance(message, str):
            message = json.dumps(message)[:500]
        return {"kind": "error", "message": message}
    if typ in ("subagent/catalog", "subagent-catalog"):
        # The parent stream advertises the child ids it spawned.  ChildActivity
        # uses this allow-list so a concurrent run in the same workspace cannot
        # refresh this run's watchdog.
        ids = []
        for key in ("childId", "child_id", "sessionId", "id"):
            value = data.get(key) or event.get(key)
            if isinstance(value, str) and value:
                ids.append(value)
        for value in data.get("childIds") or data.get("child_ids") or []:
            if isinstance(value, str) and value:
                ids.append(value)
        if ids:
            return {"kind": "child", "ids": ids}
    if typ in ("assistant/message", "assistant-message"):
        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        text = _content_text(message.get("content"))
        return {"kind": "assistant", "text": text}
    return {"kind": "other", "type": typ}


def parse_events(lines):
    """Parse an iterable of JSON strings/dicts into a run summary."""
    tools = {}
    events = 0
    errors = []
    final = None
    last_assistant = None
    for line in lines:
        if isinstance(line, dict):
            event = line
        else:
            line = str(line).strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except Exception:
                continue
        events += 1
        parsed = parse_event(event)
        if not parsed:
            continue
        if parsed["kind"] == "tool":
            tools[parsed["name"]] = tools.get(parsed["name"], 0) + 1
        elif parsed["kind"] == "final":
            final = parsed["text"]
        elif parsed["kind"] == "error":
            errors.append(parsed["message"])
        elif parsed["kind"] == "assistant" and parsed["text"]:
            last_assistant = parsed["text"]
    if final is None:
        final = last_assistant
    return {"tools": tools, "events": events, "final": final, "errors": errors}


# -------------------------------------------------------------------- harness

def _quality_fixes(workspace):
    path = Path(workspace) / "QUALITY_REPORT.md"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if line and re.search(r"\b(?:fixed|resolved|corrected|addressed)\b", line, re.IGNORECASE):
            lines.append(line)
    return "\n".join(lines[:8]) or None


def _quality_defects(workspace):
    path = Path(workspace) / "QUALITY_REPORT.md"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or "[x]" in line.lower():
            continue
        if re.search(r"\b(?:no|none|zero|without)\b", line, re.IGNORECASE) and                 re.search(r"\b(?:defect|issue|fail(?:ed)?|missing|overlap|overflow|clipped)\b",
                          line, re.IGNORECASE):
            continue
        if re.search(r"\b(?:defect|issue|fail(?:ed)?|missing|overlap|overflow|clipped)\b",
                     line, re.IGNORECASE):
            lines.append(line)
    return "\n".join(lines[:12]) or None


def _review_round_usage(record, cfg):
    """Normalise per-round reviewer usage and price it from reviewer_prices.

    Every review/revision entry keeps input (uncached), cache read, output and
    total tokens, the per-model buckets, cost and cost_known. Pricing below
    (``budget._price_usage``) bills ``input`` at the miss rate and
    ``cache_read`` at the hit rate with no subtraction, i.e. it assumes worker
    ``input`` already excludes cached tokens; every repo fixture has
    cached=0, so the assumption is documented here but not fixture-proven.
    Cost is reported
    only when every model resolves; otherwise ``cost`` stays None and
    ``cost_known`` is False so callers can say why.
    """
    record = record if isinstance(record, dict) else {}
    usage = dict(record.get("usage") or {})
    tokens_in = record.get("tokens_in")
    cache = record.get("cache_read_tokens")
    out = record.get("tokens_out")
    total = record.get("total_tokens")
    if tokens_in is None:
        tokens_in = usage.get("input_tokens")
    if cache is None:
        cache = usage.get("cache_read_tokens")
    if out is None:
        out = usage.get("output_tokens")
    if total is None:
        total = usage.get("total_tokens")
    tokens_in, cache, out = int(tokens_in or 0), int(cache or 0), int(out or 0)
    total = int(total if total is not None else tokens_in + cache + out)
    raw_models = record.get("models")
    models = ({name: dict(bucket) for name, bucket in raw_models.items()
               if isinstance(bucket, dict)}
              if isinstance(raw_models, dict) else {})
    sdk_model = (raw_models[0] if isinstance(raw_models, list)
                 and len(raw_models) == 1 else None)
    model = str(record.get("model") or sdk_model
                or getattr(cfg, "dsh_model", None) or "deepseek-flash")
    if not models:
        models = {model: {"input": tokens_in, "cache_read": cache,
                          "output": out}}
    cost = record.get("cost")
    known = record.get("cost_known")
    if cost is not None:
        try:
            cost = _as_cost(cost)
        except (ValueError, TypeError, OverflowError):
            cost = None
        if not budget_mod._valid_rate(cost):
            cost, known = None, False
    has_tokens = bool(tokens_in or cache or out or any(
        any(bucket.get(key) for key in ("input", "cache_read", "output"))
        for bucket in models.values() if isinstance(bucket, dict)))
    if (cost is None or known is False) and has_tokens and not usage.get("incomplete"):
        amounts = []
        resolvable = True
        reviewer_prices = _reviewer_price_table(cfg)
        for name, bucket in models.items():
            bucket = bucket if isinstance(bucket, dict) else {}
            rates, _ = _prices_for(name, reviewer_prices)
            amount, row_known = budget_mod._price_usage(
                rates, int(bucket.get("input") or 0),
                int(bucket.get("cache_read") or 0), int(bucket.get("output") or 0), 0)
            amounts.append(amount)
            resolvable &= row_known
        priced, finite = budget_mod._sum_amounts(amounts)
        known = resolvable and finite
        cost = round(priced, 6) if known else None
        record = dict(record, priced_cost_subtotal_usd=round(priced, 6))
    if cost is None or known is False or usage.get("incomplete"):
        cost = None
        known = False
    subtotal = (cost if known else record.get("priced_cost_subtotal_usd"))
    if subtotal is None:
        subtotal = usage.get("priced_cost_subtotal_usd")
    if len(models) == 1 and subtotal is not None:
        next(iter(models.values()))["priced_cost_subtotal_usd"] = subtotal
    return {
        "tokens_in": tokens_in,
        "priced_cost_subtotal_usd": subtotal,
        "cache_read_tokens": cache,
        "tokens_out": out,
        "total_tokens": total,
        "usage": dict(usage, input_tokens=tokens_in,
                      cache_read_tokens=cache, output_tokens=out,
                      total_tokens=total, models=models, estimated_cost_usd=cost,
                      cost_known=bool(known), priced_cost_subtotal_usd=subtotal),
        "models": models,
        "model": model,
        "cost": cost,
        "cost_known": bool(known),
    }


def _add_model_usage(models, record):
    incoming = record.get("models")
    if not isinstance(incoming, dict):
        return
    for model, bucket in incoming.items():
        if not isinstance(bucket, dict):
            continue
        target = models.setdefault(model, {"input": 0, "cache_read": 0, "output": 0})
        for field in ("input", "cache_read", "output"):
            target[field] = int(target.get(field) or 0) + int(bucket.get(field) or 0)
        amount = bucket.get("priced_cost_subtotal_usd")
        if amount is None and len(incoming) == 1 and any(
                record.get(key) is not None for key in (
                    "estimated_cost_usd", "cost", "priced_cost_subtotal_usd")):
            amount, _ = _running_cost([record])
        if amount is not None:
            subtotal, _ = budget_mod._sum_amounts((
                target.get("priced_cost_subtotal_usd", 0.0), amount))
            target["priced_cost_subtotal_usd"] = subtotal


def _merge_preflight_usage(record, preflight, cfg):
    """Fold pre-flight reviewer usage into the paid review round record.

    Pre-flight is a near-free call through the same reviewer path, but it is
    still a reviewer call: its tokens/cost must appear in the round entry and
    therefore in ``reviewer_usage`` too.
    """
    merged = dict(record or {})
    merged.update(_review_round_usage(merged, cfg))
    preflight_record = dict(preflight or {})
    if ("cost" not in preflight_record
            and "estimated_cost_usd" in preflight_record):
        preflight_record["cost"] = preflight_record.get("estimated_cost_usd")
    usage = _review_round_usage(preflight_record, cfg)
    merged["preflight_usage"] = usage
    if (usage.get("cost_known") and not usage.get("cost")
            and not usage.get("total_tokens")):
        return merged
    for field in ("tokens_in", "cache_read_tokens", "tokens_out",
                  "total_tokens"):
        merged[field] = (int(merged.get(field) or 0)
                         + int(usage.get(field) or 0))
    models = dict(merged.get("models") or {})
    _add_model_usage(models, usage)
    merged["models"] = models
    base_usage = dict(merged.get("usage") or {})
    base_usage.update({
        "input_tokens": merged["tokens_in"],
        "cache_read_tokens": merged["cache_read_tokens"],
        "output_tokens": merged["tokens_out"],
        "total_tokens": merged["total_tokens"],
    })
    merged["usage"] = base_usage
    subtotal, known = _running_cost([merged, usage])
    merged["cost"] = subtotal if known else None
    merged["estimated_cost_usd"] = merged["cost"]
    merged["cost_known"] = known
    merged["priced_cost_subtotal_usd"] = subtotal
    base_usage.update(models=models, estimated_cost_usd=merged["cost"],
                      cost_known=known, priced_cost_subtotal_usd=subtotal)
    if not known:
        base_usage["incomplete"] = True
    return merged


def _project_map_module():
    """Return the persisted project-map helper (lazy to keep import order simple)."""
    from . import project_map
    return project_map


def _project_map_hint(workspace, state_dir, run=None):
    """Offer the persisted map, store only its summary, capture a first map."""
    module = _project_map_module()
    if module is None or not state_dir:
        return ""
    try:
        offered = module.offer(str(workspace), str(state_dir)) or {}
    except Exception:
        return ""
    if run is not None and isinstance(offered.get("summary"), dict):
        run["project_map"] = offered["summary"]
    # Only an unrecorded map is registered here.  Capturing a map that was
    # already classified as stale would store the *current* workspace
    # fingerprint against the old body and hide the staleness from the next
    # job; the final capture below only updates a map that was refreshed.
    if offered.get("state") == "new":
        try:
            module.capture(str(workspace), str(state_dir))
        except Exception:
            pass
    return str(offered.get("prompt") or "")


def _review_scope_module():
    """Return the review-scope parser (lazy to keep import order simple)."""
    from . import review_scope
    return review_scope


def _review_follow_ups(entry):
    """Follow-ups for one review round, parsing an older report if needed."""
    if not isinstance(entry, dict):
        return []
    follow_ups = entry.get("follow_ups")
    if isinstance(follow_ups, list) and follow_ups:
        return list(follow_ups)
    if "follow_ups" in entry:
        return list(follow_ups or [])
    module = _review_scope_module()
    if module is None:
        return []
    try:
        return list(module.follow_up_items(entry.get("report_text") or ""))
    except Exception:
        return []


def _team_modules():
    """Return the (slices, waste_report) helpers."""
    from . import slices as slices_mod
    from . import waste_report as waste_mod
    return slices_mod, waste_mod


_LOOP_WASTE_MARKER = "## Loop guard (v3.14.1)"


def _loop_guard_totals(info):
    """Return (loops caught, estimated tokens saved, vetoed actions).

    A vetoed action means the agent kept running, so it saved nothing.  Only
    distinct effective (label, signal) episodes count; per-action evidence
    estimates are maxed within an episode so a nudge and its later escalation
    do not double-count.
    """
    snapshot = info.get("snapshot") if isinstance(info.get("snapshot"), dict) else {}
    actions = [item for item in info.get("actions") or []
               if isinstance(item, dict)]
    effective = [item for item in actions if item.get("action") != "vetoed"]
    vetoed = len(actions) - len(effective)
    if not actions:
        return (int(snapshot.get("loops_caught") or 0),
                int(snapshot.get("estimated_tokens_saved") or 0), 0)
    groups = {}
    for item in effective:
        evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
        key = (str(item.get("label") or ""), str(item.get("signal") or ""))
        try:
            estimate = max(0, int(evidence.get("token_estimate") or 0))
        except (TypeError, ValueError):
            estimate = 0
        groups[key] = max(groups.get(key, 0), estimate)
    tokens = sum(groups.values())
    if not tokens and effective:
        tokens = int(snapshot.get("estimated_tokens_saved") or 0)
    if not effective:
        tokens = 0
    return len(groups), tokens, vetoed


def _record_loop_guard_waste(run, workspace):
    """Append loop-guard evidence to WASTE_REPORT.md (idempotent, bounded)."""
    info = run.get("loop_guard") if isinstance(run, dict) else None
    if not isinstance(info, dict):
        return
    actions = info.get("actions") if isinstance(info.get("actions"), list) else []
    loops, tokens, vetoed = _loop_guard_totals(info)
    if not loops and not actions:
        return
    path = Path(str(workspace)) / "WASTE_REPORT.md"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:20000]
    except OSError:
        text = "# WASTE_REPORT\n"
    if _LOOP_WASTE_MARKER in text:
        return
    counts = {}
    for entry in actions:
        if isinstance(entry, dict):
            key = str(entry.get("action") or "unknown")
            counts[key] = counts.get(key, 0) + 1
    block = (
        "\n%s\n\n"
        "Loops caught: %d\n"
        "Vetoed actions: %d (no savings claimed)\n"
        "Estimated tokens saved: %d (approximate, not billed)\n"
        "Actions: %s\n"
        % (_LOOP_WASTE_MARKER, loops, vetoed, tokens,
           ", ".join("%s=%d" % item for item in sorted(counts.items()))
           or "none"))
    try:
        path.write_text(text.rstrip() + block, encoding="utf-8")
    except OSError:
        return


def _merge_loop_guard(run, execution, label):
    """Fold a finisher's loop-guard evidence into the run-level aggregate."""
    info = execution.get("loop_guard") if isinstance(execution, dict) else None
    if not isinstance(info, dict):
        return
    snapshot = info.get("snapshot") if isinstance(info.get("snapshot"), dict) else {}
    actions = [dict(item) for item in info.get("actions") or []
               if isinstance(item, dict)]
    if not actions and not int(snapshot.get("loops_caught") or 0):
        return
    current = run.get("loop_guard") if isinstance(run.get("loop_guard"), dict) else {}
    base_snapshot = (dict(current.get("snapshot"))
                     if isinstance(current.get("snapshot"), dict) else {})
    finisher_snapshot = (dict(snapshot)
                         if isinstance(snapshot, dict) else {})
    for action in actions:
        action.setdefault("label", str(label))
    merged_actions = list(current.get("actions") or []) + actions
    snapshot = dict(base_snapshot)
    snapshot["loops_caught"] = int(base_snapshot.get("loops_caught") or 0) + int(
        finisher_snapshot.get("loops_caught") or 0)
    snapshot["estimated_tokens_saved"] = int(
        base_snapshot.get("estimated_tokens_saved") or 0) + int(
        finisher_snapshot.get("estimated_tokens_saved") or 0)
    phases = list(current.get("phases") or [])
    phases.append({"label": str(label),
                   "snapshot": finisher_snapshot,
                   "actions": actions})
    run["loop_guard"] = {
        "enabled": True,
        "label": current.get("label") or "builder",
        "snapshot": snapshot,
        "actions": merged_actions,
        "phases": phases,
    }


def _finalize_loop_guard(run, workspace=None):
    """Persist loop-guard metrics and the WASTE block on any terminal path."""
    info = run.get("loop_guard") if isinstance(run, dict) else None
    if not isinstance(info, dict):
        return
    actions = info.get("actions") if isinstance(info.get("actions"), list) else []
    loops, tokens, vetoed = _loop_guard_totals(info)
    metrics = dict(run.get("metrics") or {})
    metrics.update({
        "loops_caught": loops,
        "loops_vetoed": vetoed,
        "loop_guard_actions": len(actions),
        "loop_guard_tokens_saved_estimate": tokens,
    })
    run["metrics"] = metrics
    target = workspace or run.get("workspace") or run.get("workspace_configured")
    if target:
        _record_loop_guard_waste(run, os.path.expanduser(str(target)))


def _collect_team_artifacts(run, workspace, state_dir=None):
    """Collect SLICES/WASTE artifacts, metrics and the last review's follow-ups."""
    _record_loop_guard_waste(run, workspace)
    slices_mod, waste_mod = _team_modules()
    empty_slices = {"present": False, "waves": 0, "slices": 0,
                    "overlaps": [], "warnings": 0}
    empty_waste = {"present": False, "agents_launched": None,
                   "agents_used": None, "agents_discarded": None,
                   "waste_ratio": None, "source": None}
    try:
        slices_info = (slices_mod.inspect(str(workspace))
                       if slices_mod is not None else dict(empty_slices))
    except Exception:
        slices_info = dict(empty_slices)
    try:
        waste_info = (waste_mod.inspect(str(workspace))
                      if waste_mod is not None else dict(empty_waste))
    except Exception:
        waste_info = dict(empty_waste)
    if not isinstance(slices_info, dict):
        slices_info = dict(empty_slices)
    if not isinstance(waste_info, dict):
        waste_info = dict(empty_waste)
    run["slices"] = slices_info
    run["waste_report"] = waste_info
    overlap_warnings = int(slices_info.get("warnings") or 0)
    if overlap_warnings:
        details = []
        for item in (slices_info.get("overlaps") or [])[:3]:
            if not isinstance(item, dict):
                continue
            details.append("wave %s: %s shared by %s" % (
                item.get("wave", "?"), item.get("file", "?"),
                ", ".join(str(name) for name in (item.get("slices") or []))))
        run["slices_overlap_warning"] = (
            "SLICES.md same-wave write-set overlap (warning only, not "
            "blocking): " + ("; ".join(details) or "%d overlap(s)"
                              % overlap_warnings))
    last_review = None
    for entry in reversed(run.get("review_rounds") or []):
        if isinstance(entry, dict) and entry.get("kind") == "review":
            last_review = entry
            break
    follow_ups = _review_follow_ups(last_review)
    blocking_follow = [item for item in follow_ups
                       if isinstance(item, dict) and item.get("blocking")]
    metrics = dict(run.get("metrics") or {})
    loop_info = run.get("loop_guard") if isinstance(run.get("loop_guard"), dict) else {}
    loop_loops, loop_tokens, loop_vetoed = _loop_guard_totals(loop_info)
    metrics.update({
        "slices_present": bool(slices_info.get("present")),
        "slices_overlap_warnings": int(slices_info.get("warnings") or 0),
        "waste_agents_launched": waste_info.get("agents_launched"),
        "waste_agents_discarded": waste_info.get("agents_discarded"),
        "waste_ratio": waste_info.get("waste_ratio"),
        "loops_caught": loop_loops,
        "loops_vetoed": loop_vetoed,
        "loop_guard_actions": len(loop_info.get("actions") or []),
        "loop_guard_tokens_saved_estimate": loop_tokens,
        "follow_ups": len(follow_ups),
        "blocking_follow_ups": len(blocking_follow),
    })
    run["metrics"] = metrics
    if last_review is not None:
        run["follow_ups"] = follow_ups
    else:
        run.setdefault("follow_ups", [])
    if state_dir:
        module = _project_map_module()
        if module is not None:
            try:
                start = dict(run.get("project_map") or {})
                start_hash = start.get("map_sha256") or ""
                current_hash = module.map_digest(str(workspace))
                # Register a map that appeared during the job, or a map the
                # builder refreshed.  An unchanged stale map stays stale for
                # the next job instead of being blessed by a new fingerprint.
                refreshed = bool(current_hash) and current_hash != start_hash
                appeared = not start.get("present") and bool(current_hash)
                captured_ok = False
                if refreshed or appeared:
                    captured = module.capture(str(workspace), str(state_dir))
                    captured_ok = bool(captured.get("stored"))
                # Re-offer after the final capture: the summary then describes
                # the state the NEXT job will see (reuse/stale/absent), not the
                # pre-build state.
                fresh = module.offer(str(workspace), str(state_dir)) or {}
                summary = dict(fresh.get("summary") or {})
                if summary:
                    summary["captured"] = captured_ok
                    summary["stored"] = captured_ok
                    run["project_map"] = summary
            except Exception:
                pass
    return metrics


# W1-B: vendor-neutral result headers (brief J). dsh keeps historical wording.
_W1_VENDOR_CANONICAL = {"mimo": "mimo", "xiaomi": "mimo",
                          "muse": "muse", "muse_code": "muse", "meta": "muse",
                          "codex": "codex",
                          "deepseek": "deepseek", "deepseek-official": "deepseek",
                          "dsh": "deepseek", "harness": "deepseek", "": "deepseek"}


def _w1_canonical(provider):
    text = str(provider or "").strip().lower()
    return _W1_VENDOR_CANONICAL.get(text, text)


def _w1_run_model(run):
    bm = (run or {}).get("builder_model")
    if isinstance(bm, dict):
        found = str(bm.get("model") or "").strip()
        if found:
            return found
    elif isinstance(bm, str) and bm.strip():
        return bm.strip()
    builder = (run or {}).get("builder")
    if isinstance(builder, dict):
        found = str(builder.get("model") or "").strip()
        if found:
            return found
    return ""


def _w1_run_worker_model(run):
    run = run or {}
    providers = []
    workers = run.get("workers")
    if isinstance(workers, list):
        for entry in workers:
            if isinstance(entry, dict):
                raw = entry.get("provider")
                if raw is None:
                    raw = entry.get("vendor")
                if raw is not None:
                    providers.append(str(raw).strip().lower())
    if providers:
        canonical = sorted({_w1_canonical(p) for p in providers})
        environment = "+".join(canonical)
        is_dsh = all(c == "deepseek" for c in canonical)
        model = _w1_run_model(run)
        if not model:
            model = "mixed" if len(canonical) > 1 else "unknown"
        return environment, model, is_dsh
    provider = ""
    bm = run.get("builder_model")
    if isinstance(bm, dict):
        provider = str(bm.get("provider") or bm.get("vendor") or "").strip().lower()
    if not provider:
        builder = run.get("builder")
        if isinstance(builder, dict):
            provider = str(builder.get("provider") or builder.get("vendor") or "").strip().lower()
    if not provider:
        transport = str(run.get("builder_transport") or "").strip().lower()
        if transport in ("muse", "muse_code"):
            provider = "muse"
        elif transport in ("mimo", "codex"):
            provider = transport
    canonical = _w1_canonical(provider)
    return (canonical or "dsh"), (_w1_run_model(run) or "unknown"), (canonical == "deepseek")


def _w1_rewrite_harness(text, run):
    if not isinstance(text, str):
        return text
    if "DeepSeek job" not in text and "DeepSeek Harness run" not in text:
        return text
    environment, model, is_dsh = _w1_run_worker_model(run)
    if is_dsh:
        return text
    import re
    text = text.replace("DeepSeek Harness run", "CrewForeman job").replace("DeepSeek job", "CrewForeman job")
    suffix = " (worker: %s, model: %s)" % (environment, model)
    if suffix in text:
        return text
    def _tag(segment):
        match = segment.group(0)
        if "CrewForeman job" in match and "worker:" not in match:
            return match[:-1] + suffix + "]"
        return match
    return re.compile(r"\[[^\[\]]*\]").sub(_tag, text)


def _result_text(run, path):
    tools = run.get("tools_used") or {}
    tool_text = ", ".join("%s x%d" % (name, count)
                          for name, count in sorted(tools.items(), key=lambda item: -item[1])) or "none"
    head = "[DeepSeek Harness run %s | %s s" % (run["id"], run.get("seconds", "?"))
    if run.get("rescued"):
        head += " | rescued after %s" % (
            "stall" if (run.get("rescue") or {}).get("reason") == "stalled" else "time limit")
    if run.get("stalled"):
        head += " | stalled: %s" % (run.get("stalled_step") or "no progress event")
    if run.get("child_progress_events"):
        head += " | child activity: %d event(s)" % int(run.get("child_progress_events") or 0)
    if run.get("sandbox_header"):
        head += " | " + str(run.get("sandbox_header"))
    retry = run.get("builder_retry") or {}
    if retry and retry.get("status") != "skipped":
        head += " | retried once: %s" % (retry.get("reason") or "transient")
    backup_builder = run.get("backup_builder") or {}
    if backup_builder.get("used"):
        head += " | backup builder: %s/%s (main failed: %s)" % (
            backup_builder.get("vendor") or "unknown",
            backup_builder.get("model") or "unknown",
            backup_builder.get("reason_class") or "none")
    if run.get("subagents"):
        head += " | subagents %d (%s, concurrency %s)" % (
            run["subagents"], run.get("subagent_reason") or "", run.get("concurrency", "?"))
    else:
        head += " | single agent"
    if run.get("quality_used") or run.get("independent_review"):
        score = run.get("quality_score")
        if score is None:
            head += " | quality not reported (unscored review)"
        else:
            head += " | quality %.2f/10" % score
        if run.get("independent_review"):
            head += " (independent)"
            if run.get("self_score") is not None:
                head += " | self_score %.2f/10" % run["self_score"]
            head += " | review rounds %s" % run.get("quality_rounds_used", 0)
            if run.get("review_header"):
                head += " | " + str(run.get("review_header"))
            elif run.get("reviewed_by") == "backup":
                head += " | " + (
                    run.get("reviewed_by_line")
                    or "Reviewed by: backup (unknown/unknown)")
        if run.get("quality_report_missing"):
            head += " (QUALITY_REPORT.md missing)"
        if run.get("review_status") == "error":
            head += " (review error: %s)" % (run.get("review_error") or "unknown")
        if run.get("review_declined_by_user"):
            head += " | review declined by user"
    metrics = run.get("metrics") or {}
    metric_bits = []
    if metrics.get("slices_overlap_warnings"):
        metric_bits.append("overlaps %d" % int(
            metrics.get("slices_overlap_warnings") or 0))
    if metrics.get("waste_ratio") is not None:
        try:
            metric_bits.append("waste %.2f" % float(metrics["waste_ratio"]))
        except (TypeError, ValueError):
            pass
    if metrics.get("follow_ups"):
        metric_bits.append("follow-ups %d" % int(metrics["follow_ups"]))
    if metric_bits:
        head += " | " + ", ".join(metric_bits)
    plan_note = str((run.get("plan") or {}).get("note") or "").strip()
    if plan_note:
        head += " | " + plan_note[:160]
    gate_info = run.get("deterministic_gate") or {}
    if str(gate_info.get("verdict") or "") in ("failed", "error"):
        head += " | gate: %s" % gate_info.get("verdict")
    install_info = ((run.get("pipeline") or {}).get("install") or {})
    install_status = str(install_info.get("status") or "")
    if install_status in ("conflict", "manual", "skipped"):
        head += " | install: %s" % install_status
        conflict = install_info.get("conflict") or {}
        if conflict:
            head += " (%s: %s)" % (
                conflict.get("patch_id") or "patch",
                ", ".join(conflict.get("files") or [])[:160] or "see run record")
    head += " | tools: %s" % tool_text
    head += _result_cost_header(run)
    head += " | saved: %s]" % path
    auto_summary = (run.get("skill_auto") or {}).get("summary")
    if auto_summary:
        head += "\nSkills: %s" % auto_summary
    files = run.get("output_files") or []
    if files:
        head += "\nFiles written: " + ", ".join(files)
    rounds = run.get("review_rounds") or []
    if rounds:
        head += "\nReview/revision rounds:"
        for entry in rounds:
            label = "Review" if entry.get("kind") == "review" else "Revision"
            bit = "  - %s %s: %s" % (label, entry.get("round", "?"),
                                      "%s s" % entry.get("seconds", "?"))
            if entry.get("score") is not None:
                bit += ", score %.2f/10" % entry["score"]
            elif entry.get("score_missing"):
                bit += ", score_missing"
            if entry.get("kind") == "review":
                bit += ", %d blocking defect(s)" % int(entry.get("blocking_defects") or 0)
            if entry.get("status") and entry.get("status") != "ok":
                bit += ", %s" % entry.get("status")
            bit += ", input %s (uncached) / cache read %s / output %s / total %s" % (
                entry.get("tokens_in", "?"), entry.get("cache_read_tokens", "?"),
                entry.get("tokens_out", "?"), entry.get("total_tokens", "?"))
            if entry.get("preflight_usage"):
                bit += " (incl. pre-flight)"
            if entry.get("cost") == "subscription":
                bit += ", subscription"
            elif entry.get("cost") is not None:
                bit += ", $%s" % api.fmt_cost(entry["cost"])
            else:
                bit += ", cost unknown (no configured model price)"
            head += "\n" + bit
    overlaps = (run.get("slices") or {}).get("overlaps") or []
    if overlaps:
        bits = []
        for item in overlaps[:3]:
            if not isinstance(item, dict):
                continue
            bits.append("wave %s: %s shared by %s" % (
                item.get("wave", "?"), item.get("file", "?"),
                ", ".join(str(name) for name in (item.get("slices") or []))))
        head += ("\nWARNING: SLICES.md write-set overlap (warn only, run not "
                 "blocked): " + "; ".join(bits))
    follow_ups = run.get("follow_ups") or []
    if follow_ups:
        follow_lines = []
        for item in follow_ups[:5]:
            if not isinstance(item, dict):
                continue
            text = item.get("text") or ""
            if item.get("blocking"):
                kind = item.get("kind") or "security/data-loss"
                follow_lines.append("- [blocking: %s] %s" % (kind, text))
            else:
                follow_lines.append("- [non-blocking] %s" % text)
        if follow_lines:
            more = max(0, len(follow_ups) - len(follow_lines))
            head += ("\nFollow-ups (pre-existing; non-blocking unless marked):\n"
                     + "\n".join(follow_lines))
            if more:
                head += "\n- +%d more" % more
    text = head + "\n\n" + (run.get("answer") or "")
    warning = _log_fallback_warning(run)
    if warning:
        text = "[WARNING] " + warning + "\n" + text
    return _w1_rewrite_harness(text, run)


def _bool_value(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in ("1", "true", "yes", "on", "y")


def _feature_module(name):
    """Import a 3.11 feature module lazily; a missing module is a skip."""
    try:
        return __import__("%s.%s" % (__package__, name), fromlist=[name])
    except Exception:
        return None


def _plan_mode(cfg):
    mode = str(cfg.get("plan_contract", "warn") or "warn").strip().lower()
    return mode if mode in ("warn", "block", "off") else "warn"


def _plan_path(cfg):
    raw = str(cfg.get("plan_file", "PLAN.json") or "PLAN.json").strip()
    raw = raw.replace("\\", "/")
    if (not raw or raw.startswith("/") or raw.startswith("../")
            or "/../" in raw or ":" in raw.split("/", 1)[0]):
        return "PLAN.json"
    while raw.startswith("./"):
        raw = raw[2:]
    return raw or "PLAN.json"


def _plan_block(path):
    return (
        "## Written prediction before any edit (connector)\n\n"
        "Before your first file edit, write `%s` in the workspace root. It is "
        "a written prediction, not a plan essay: list the files you expect to "
        "change, the tests you expect to add, and the risks you foresee. Use "
        "this schema (unknown keys are ignored):\n"
        "{\"version\": 1, \"task_type\": \"code\", \"files_expected\": "
        "[\"src/a.py\"], \"tests_expected\": [\"tests/test_a.py\"], "
        "\"risks\": [\"flaky fixture\"], \"write_set\": [\"src/\"]}\n"
        "Keep it under 200 entries. After the build the connector compares it "
        "with the real diff and records every mismatch; an accurate prediction "
        "is cheaper than explaining a surprise."
        % path
    )


def _revision_plan_block(path):
    return (
        "## Written prediction (connector)\n\n"
        "Update the same `%s` **before your first edit in this revision** so it "
        "still describes the files and tests you expect to change. Do not create "
        "a second plan file; do not delete it. A stale or missing plan is a "
        "recorded defect when the connector runs in block mode." % path
    )


def _failure_note_for(task_type, cfg):
    """Return (note text, bounded run-record details) for the next builder prompt."""
    module = _feature_module("failure_notes")
    if module is None or str(cfg.get("failure_notes", "on") or "on").lower() == "off":
        return "", None
    try:
        note = str(module.note_for(task_type, cfg) or "").strip()
    except Exception:
        return "", None
    injected = []
    for line in note.splitlines():
        match = re.match(r"^- (.*) \(seen (\d+)x, weight ([\d.]+)\)\s*$", line)
        if match:
            try:
                injected.append({"kind": match.group(1).strip(),
                                 "runs": int(match.group(2)),
                                 "weight": float(match.group(3))})
            except (TypeError, ValueError):
                continue
    details = {
        "task_type": task_type,
        "injected": injected,
        "note_chars": len(note),
        "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    return note, details


def _record_review_failure_notes(run, cfg, entry):
    """Idempotently record one completed blocking review round (F3)."""
    module = _feature_module("failure_notes")
    if module is None or not isinstance(entry, dict) or entry.get("kind") != "review":
        return
    try:
        blocking = int(entry.get("blocking_defects") or 0)
    except (TypeError, ValueError):
        blocking = 0
    if blocking <= 0:
        return
    kinds = []
    for defect in entry.get("defects") or []:
        text = str(defect or "").strip()
        if not text:
            continue
        kind = defect_kind(text)
        if kind and kind not in kinds:
            kinds.append(kind)
    if not kinds:
        return
    try:
        module.record(run.get("task_type") or "unknown", kinds, run.get("id") or "",
                      entry.get("round") or 1, cfg)
    except Exception:
        pass


def _gate_test_evidence(gate_record, cfg, workspace):
    """Reuse gate-signed test evidence only when it signs the current tree."""
    if not isinstance(gate_record, dict):
        return None
    checks = gate_record.get("checks")
    if not isinstance(checks, list):
        return None
    try:
        current = review_context.tree_digest(workspace).get("sha256")
    except Exception:
        return None
    for check in checks:
        if not isinstance(check, dict) or check.get("name") != "tests":
            continue
        if check.get("status") != "ok" or not check.get("signed"):
            continue
        if check.get("tree_sha256") != current:
            continue
        try:
            if not review_context.verify_evidence(
                    check, state_dir=str(cfg.state_dir)):
                continue
        except Exception:
            continue
        return check
    return None


def _gate_baseline_path(cfg, run_id):
    return Path(cfg.state_dir) / "gate-baseline" / ("%s.json" % run_id)


def _save_gate_baseline(cfg, run_id, snapshot):
    """Persist the pre-builder snapshot so a resumed run can scan secrets."""
    try:
        path = _gate_baseline_path(cfg, run_id)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {str(key): list(value) for key, value in (snapshot or {}).items()}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(str(tmp), str(path))
        return str(path)
    except Exception:
        return None


def _load_gate_baseline(cfg, run_id):
    try:
        path = _gate_baseline_path(cfg, run_id)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        out = {}
        for key, value in data.items():
            try:
                out[str(key)] = (value[0], value[1])
            except Exception:
                continue
        return out or None
    except Exception:
        return None


def _merge_plan_contract_defect(plan_result, defects, fixes, blocking):
    """Prepend one F2 block-mode defect and raise blocking to at least one."""
    defects = list(defects or [])
    fixes = list(fixes or [])
    try:
        blocking = int(blocking or 0)
    except (TypeError, ValueError):
        blocking = 0
    if not isinstance(plan_result, dict) or not plan_result.get("blocking_defect"):
        return defects, fixes, blocking
    plan_defect = str(plan_result.get("blocking_defect")).strip()
    if plan_defect and plan_defect not in defects:
        defects.insert(0, plan_defect)
    blocking = max(1, blocking)
    plan_fix = (
        "Update %s before the first edit so it matches the actual changed "
        "files and tests." % str(plan_result.get("path") or "PLAN.json"))
    if plan_fix not in fixes:
        fixes.insert(0, plan_fix)
    return defects, fixes, blocking


def _stash_old(workspace, name, run_id, round_no=None):
    """Move a previous run's report aside so it cannot be mistaken for this one."""
    path = Path(workspace) / name
    if not path.is_file():
        return None
    suffix = ".previous-%s%s.md" % (run_id, "-r%d" % round_no if round_no else "")
    target = Path(workspace) / (name[:-3] + suffix)
    try:
        os.replace(str(path), str(target))
        return str(target)
    except OSError:
        return None


def _noise_output(rel):
    low = str(rel).replace("\\", "/").lower()
    base = low.rsplit("/", 1)[-1]
    if ("/.dsh-tmp-" in "/" + low or "/.dsh-model-overlay-" in "/" + low
            or base.startswith(".chrome-probe-")):
        return True
    return (base.startswith(("quality_report.previous-", "review.previous-", ".fake"))
            or base in (".ds_store",) or base.endswith((".pyc", ".pyo", ".tmp")))


def _deliverable_files(workspace, output_files):
    """Filter builder/revision outputs down to reviewable deliverables."""
    excluded_names = {"quality_report.md", "review.md", "review.partial.md",
                      "review.partial.json", "model_audit.json"}
    excluded_prefixes = ("quality_report.previous-", "review.previous-",
                         "review.partial", ".fake",
                         ".git/", "__pycache__/", ".ds_store")
    files = []
    for raw in output_files or []:
        rel = str(raw).replace("\\", "/")
        low = rel.lower()
        base = low.rsplit("/", 1)[-1]
        if base in excluded_names:
            continue
        if low.startswith(excluded_prefixes) or "/__pycache__/" in low:
            continue
        if base.endswith((".pyc", ".pyo", ".tmp")):
            continue
        if "/.dsh-model-overlay-" in "/" + low:
            continue
        if rel not in files:
            files.append(rel)
    return sorted(files)


def _read_review(workspace):
    path = Path(workspace) / "REVIEW.md"
    try:
        if _is_reparse(path) or not path.is_file():
            return "", None
        return path.read_text(encoding="utf-8", errors="replace"), str(path)
    except Exception:
        return "", None


def _write_review_report(path, text):
    """Replace the report entry atomically without following its old target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".review-", suffix=".md",
                               dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            platforms.private_permissions(tmp, is_dir=False)
        except OSError:
            pass
        os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _materialize_review(workspace, review):
    """Write the reviewer's final answer to REVIEW.md when it carries a report.

    The reviewer runs read-only, and DSH's own fs sandbox rejects *every*
    mutation in that mode. The connector therefore owns the one allowed file:
    the reviewer returns the complete report as its final answer and this
    function persists it. An explicit wider reviewer_sandbox can still write
    the file itself; an existing full report is never replaced by a short
    completion message.
    """
    answer = (review.get("answer") or "").strip()
    if not answer:
        return None
    # REVIEW.md is a shipped artifact in the user's workspace: never persist
    # key material or an operator home path that the reviewer echoed back.
    answer = api.redact_secrets(answer)
    path = Path(workspace) / "REVIEW.md"
    existing, _ = _read_review(workspace)
    lowered = answer.lower()
    full_report = "## score" in lowered or "# independent review" in lowered
    existing_is_report = ("## score" in existing.lower()
                          and "## blocking defects" in existing.lower())
    if not full_report and existing_is_report:
        return str(path)
    try:
        _write_review_report(path, answer.rstrip() + "\n")
        review["report_written_by"] = "connector"
        return str(path)
    except Exception as exc:
        review["report_write_error"] = api.redact_secrets(str(exc))
        return None


def _checkpoint_status(status):
    """Map an execution status to the checkpoint vocabulary (``done`` etc.)."""
    text = str(status or "").strip().lower()
    if text in ("ok", "done", "completed", "accepted"):
        return "done"
    if text in ("cancelled", "canceled", "interrupted"):
        return "interrupted"
    return "failed"


def _restore_review_report(workspace, data):
    """Restore the accepted reviewer report on resume.

    The checkpoint stores the report text, not just its path: the path may have
    been stashed as ``REVIEW.previous-<run>.md`` by the resume itself. Falling
    back to a score-only stub loses the defects and fix list, which the v3.5.0
    review found.
    """
    # Run records (and checkpoint metadata) are stored through
    # ``api.redact_secrets``, which rewrites home paths to ``~/...``. Expand
    # that back before writing, otherwise the report lands in a literal ``~``
    # directory relative to the process CWD instead of the real workspace.
    workspace = os.path.expanduser(str(workspace))
    target = Path(workspace) / "REVIEW.md"
    text = data.get("report_text")
    if isinstance(text, str) and text.strip():
        try:
            _write_review_report(target, api.redact_secrets(text).rstrip() + "\n")
            return str(target)
        except Exception:
            pass
    try:
        source = Path(str(data.get("report") or ""))
        source_real = os.path.realpath(str(source))
        workspace_real = os.path.realpath(str(workspace))
        if (source.is_file()
                and (source_real == workspace_real
                     or source_real.startswith(workspace_real + os.sep))):
            _write_review_report(target, api.redact_secrets(
                Path(source_real).read_text(encoding="utf-8", errors="replace")))
            return str(target)
    except Exception:
        pass
    score = data.get("score")
    if score is None:
        return None
    text = ("# Independent review (restored from checkpoint)\n\n"
            "## Score\nFinal quality score: %s/10\n\n"
            "## Blocking defects\nNone\n\n"
            "## Non-blocking defects\nNone\n\n"
            "## Fix list\nNone\n" % score)
    try:
        _write_review_report(target, text)
        return str(target)
    except Exception:
        return None


def _sum_executions(executions):
    executions = [row for row in executions if not row.get("budget_only")]
    total_cost, cost_known = _running_cost(executions)
    tokens_in = cache_read = tokens_out = total_tokens = 0
    models = {}
    for execution in executions:
        tokens_in += execution.get("tokens_in") or 0
        cache_read += execution.get("cache_read_tokens") or 0
        tokens_out += execution.get("tokens_out") or 0
        total_tokens += execution.get("total_tokens") or 0
        _add_model_usage(models, execution)
    return {
        "estimated_cost_usd": round(total_cost, 6) if cost_known else None,
        "cost_known": cost_known,
        "priced_cost_subtotal_usd": round(total_cost, 6),
        "tokens_in": tokens_in,
        "cache_read_tokens": cache_read,
        "tokens_out": tokens_out,
        "total_tokens": total_tokens,
        "models": models,
    }


_REPROMPT_MIN_SECONDS = 15.0
_REPROMPT_BLOCKING_RE = re.compile(
    r"(?im)^[\s>*_`\-]*blocking\s+defects?\s*[*_`]*\s*[:=]\s*[*_`]*\s*(\d{1,3})\b")


def _reprompt_bounded_limit(limit, remaining, minimum=_REPROMPT_MIN_SECONDS):
    """Return ``(call_limit, has_time)`` for one score re-prompt call."""
    if remaining is None:
        return limit, True
    if remaining < minimum:
        return None, False
    cap = max(10.0, float(remaining) - 5.0)
    if limit is None:
        return cap, True
    try:
        return min(float(limit), cap), True
    except (TypeError, ValueError):
        return cap, True


def _reprompt_reply_fields(answer):
    """Parse the rigid two-line re-prompt answer; never fabricate a field.

    Returns ``(score, blocking)``.  Either element is ``None`` when its
    contract line is missing: a score-only reply must not be recorded as
    ``Blocking defects: 0``.  The caller keeps the report-derived blocking
    count in that case.
    """
    text = str(answer or "")
    if not text.strip():
        return None, None
    score = extract_quality_score(None, text)
    match = _REPROMPT_BLOCKING_RE.search(text)
    blocking = None
    if match:
        try:
            blocking = int(match.group(1))
        except ValueError:
            blocking = None
    return score, blocking


def _reprompt_record(executions, method, session_id, error=None,
                     fallback_used=False, session_error=None,
                     skipped_reason=None):
    """Normalise the one/two re-prompt executions into the journal record."""
    executions = [item for item in executions if isinstance(item, dict)]
    totals = _sum_executions(executions) if executions else {
        "estimated_cost_usd": 0.0, "cost_known": True,
        "tokens_in": 0, "cache_read_tokens": 0, "tokens_out": 0,
        "total_tokens": 0, "models": {},
    }
    last = executions[-1] if executions else {}
    answer = str(last.get("answer") or "")
    score, blocking = _reprompt_reply_fields(answer)
    logs = []
    for item in executions:
        for name in item.get("session_logs") or []:
            if name not in logs:
                logs.append(name)
    record = {
        "attempted": bool(executions),
        "method": method,
        "status": last.get("status") if executions else "skipped",
        "error": api.redact_secrets(str(
            error if error is not None
            else (last.get("error") if executions else "") or "")),
        "seconds": round(sum(float(item.get("seconds") or 0)
                             for item in executions), 3),
        "tokens_in": totals.get("tokens_in") or 0,
        "cache_read_tokens": totals.get("cache_read_tokens") or 0,
        "tokens_out": totals.get("tokens_out") or 0,
        "total_tokens": totals.get("total_tokens") or 0,
        "estimated_cost_usd": totals.get("estimated_cost_usd"),
        "cost_known": totals.get("cost_known", True),
        "priced_cost_subtotal_usd": totals.get("priced_cost_subtotal_usd"),
        "models": totals.get("models") or {},
        "usage": {
            "input_tokens": totals["tokens_in"],
            "cache_read_tokens": totals["cache_read_tokens"],
            "output_tokens": totals["tokens_out"],
            "total_tokens": totals["total_tokens"],
            "models": totals["models"],
            "estimated_cost_usd": totals["estimated_cost_usd"],
            "priced_cost_subtotal_usd": totals.get("priced_cost_subtotal_usd"),
            "cost_known": totals["cost_known"],
            "incomplete": not totals["cost_known"],
        } if executions else None,
        "session_id": (last.get("transport_session_id")
                       or (executions[0].get("transport_session_id")
                           if executions else None)
                       or session_id),
        "session_logs": logs,
        "score": score,
        "blocking": blocking,
        "contract_complete": bool(score is not None and blocking is not None),
        "fallback_used": bool(fallback_used),
        "reply": answer[:400],
    }
    if session_error:
        record["session_error"] = api.redact_secrets(str(session_error))
    if skipped_reason:
        record["skipped_reason"] = skipped_reason
    return record


def _reprompt_review_score(cfg, workspace, review, report_text, round_no=1,
                           policy=None, transport_name=None, limit=None,
                           cancel_check=None, budget=None, used_logs=None,
                           dsh_bin=None, model_spec=None,
                           contributor_ok=None, patch=None,
                           allow_paid=True):
    """One score re-prompt for one reviewer report.

    Resume the same reviewer session when it has an id; only a non-ok/dead
    session may fall back to ONE short fresh reviewer call carrying the report.
    The caller records the returned dict and appends it to
    ``reviewer_executions`` when ``attempted`` is true.
    """
    review = review if isinstance(review, dict) else {}
    session_id = review.get("transport_session_id")
    if not allow_paid:
        return _reprompt_record([], "skipped", session_id,
                                skipped_reason="cost ceiling is configured")
    report = str(report_text or review.get("answer") or "")
    remaining = None
    if budget is not None:
        try:
            remaining = budget.remaining_seconds()
        except Exception:
            remaining = None
    whole_job_limit = (budget.max_seconds
                       if budget is not None else _WHOLE_JOB_LIMIT_UNSET)
    call_limit, has_time = _reprompt_bounded_limit(limit, remaining)
    if not has_time:
        return _reprompt_record(
            [], "skipped", session_id,
            error="insufficient job budget for a score re-prompt",
            skipped_reason="insufficient job budget for a score re-prompt")
    if policy is None:
        try:
            policy = safety.resolve({}, cfg, reviewer=True)
        except Exception:
            policy = review.get("sandbox")
    transport_name = (transport_name or review.get("transport")
                      or cfg.get("dsh_transport") or "headless")
    logs = used_logs if used_logs is not None else set()
    executions = []
    session_error = None
    fallback_used = False

    if session_id:
        first = _execute_once(
            cfg, workspace,
            build_score_reprompt_task(report, round_no=round_no),
            limit=call_limit,
            label="reviewer score reprompt round %d" % int(round_no or 1),
            exclude_logs=logs, policy=policy, session_id=session_id,
            transport_name=transport_name, cancel_check=cancel_check,
            dsh_bin=dsh_bin, model_spec=model_spec, patch=patch,
            contributor_ok=contributor_ok,
            whole_job_limit=whole_job_limit)
        executions.append(first)
        logs.update(first.get("session_logs") or [])
        stop_reason = str(first.get("stop_reason") or "").lower()
        dead = (str(first.get("status") or "").lower() != "ok"
                and stop_reason not in ("budget", "cancelled", "canceled",
                                        "interrupted"))
        if dead:
            session_error = first.get("error") or "reviewer session unavailable"
            remaining_after = None
            if budget is not None:
                try:
                    remaining_after = budget.remaining_seconds()
                except Exception:
                    remaining_after = None
            fresh_limit, fresh_has_time = _reprompt_bounded_limit(
                limit, remaining_after)
            if fresh_has_time:
                fallback_used = True
                second = _execute_once(
                    cfg, workspace,
                    build_score_reprompt_task(report, round_no=round_no,
                                              fresh=True),
                    limit=fresh_limit,
                    label=("reviewer score reprompt fresh round %d"
                           % int(round_no or 1)),
                    exclude_logs=logs, policy=policy, session_id=None,
                    transport_name=transport_name,
                    cancel_check=cancel_check, dsh_bin=dsh_bin,
                    model_spec=model_spec, patch=patch,
                    contributor_ok=contributor_ok,
                    whole_job_limit=whole_job_limit)
                executions.append(second)
                logs.update(second.get("session_logs") or [])
        method = ("fresh_after_dead_session" if fallback_used
                  else "same_session")
        last = executions[-1]
        return _reprompt_record(
            executions, method, session_id,
            error=(last.get("error") if str(last.get("status")) != "ok"
                   else None),
            fallback_used=fallback_used, session_error=session_error)

    fresh = _execute_once(
        cfg, workspace,
        build_score_reprompt_task(report, round_no=round_no, fresh=True),
        limit=call_limit,
        label="reviewer score reprompt fresh round %d" % int(round_no or 1),
        exclude_logs=logs, policy=policy, session_id=None,
        transport_name=transport_name, cancel_check=cancel_check,
        dsh_bin=dsh_bin, model_spec=model_spec, patch=patch,
        contributor_ok=contributor_ok,
        whole_job_limit=whole_job_limit)
    executions.append(fresh)
    logs.update(fresh.get("session_logs") or [])
    return _reprompt_record(executions, "fresh", None,
                            error=fresh.get("error"))


def _merge_review_execution_usage(entry, executions):
    """Include additional paid attempts in the published review round."""
    # Review entries use ``cost`` while execution records use
    # ``estimated_cost_usd``. The aggregate preserves priced partial usage.
    entry_view = dict(entry)
    if (entry_view.get("estimated_cost_usd") is None
            and entry_view.get("cost") is not None):
        entry_view["estimated_cost_usd"] = entry_view.get("cost")
    totals = _sum_executions([entry_view, *executions])
    for key in ("estimated_cost_usd", "priced_cost_subtotal_usd",
                "cost_known", "tokens_in", "cache_read_tokens", "tokens_out", "total_tokens", "models"):
        if key in totals:
            entry[key] = totals[key]
    # Review entries keep the priced cost under ``cost`` (not
    # ``estimated_cost_usd``); keep both views consistent.
    entry["cost"] = totals.get("estimated_cost_usd")
    entry["cost_known"] = totals.get("cost_known", False)
    entry["usage"] = dict(
        entry.get("usage") or {},
        input_tokens=totals["tokens_in"], cache_read_tokens=totals["cache_read_tokens"],
        output_tokens=totals["tokens_out"], total_tokens=totals["total_tokens"],
        models=totals["models"], estimated_cost_usd=totals["estimated_cost_usd"],
        priced_cost_subtotal_usd=totals["priced_cost_subtotal_usd"],
        cost_known=totals["cost_known"], incomplete=not totals["cost_known"])
    try:
        entry["seconds"] = round(
            float(entry.get("seconds") or 0)
            + sum(float(row.get("seconds") or 0) for row in executions), 3)
    except (TypeError, ValueError):
        pass
    return entry


def _merge_reprompt_usage(entry, record):
    """Fold a re-prompt's usage into the published review round."""
    if not isinstance(entry, dict) or not isinstance(record, dict):
        return entry
    _merge_review_execution_usage(entry, [record])
    entry["score_reprompt"] = record
    entry["score_reprompt_method"] = record.get("method")
    entry["score_reprompt_status"] = record.get("status")
    return entry


def _append_score_to_review(workspace, score, blocking, report_text):
    """Append the re-prompted two lines so REVIEW.md stays self-consistent."""
    path = Path(workspace) / "REVIEW.md"
    suffix = ("\n\nFinal quality score: %s/10\nBlocking defects: %d\n"
              % (round(float(score), 2), int(blocking or 0)))
    try:
        updated = str(report_text or "").rstrip() + suffix
        _write_review_report(path, updated)
        return updated
    except Exception:
        return report_text


def _apply_model_competition(run, workspace, cfg, prompt, requested):
    """Score per-slice candidate files and copy the winner over its target.

    The builder owns candidate creation; the connector only scores files that
    exist, records bounded evidence, and applies the highest score. A missing
    audit or file is recorded as unverified, never guessed.
    """
    if not requested:
        return
    workspace = Path(workspace)
    audit = None
    try:
        path = workspace / "MODEL_AUDIT.json"
        if path.is_file() and path.stat().st_size <= 262144:
            audit = json.loads(path.read_text(encoding="utf-8",
                                               errors="replace"))
    except Exception:
        audit = None
    audit_slices = {}
    if isinstance(audit, dict):
        for item in (audit.get("slices") or [])[:16]:
            if isinstance(item, dict):
                audit_slices[str(item.get("slice") or "")] = item
    try:
        plan = slices_mod.inspect(str(workspace))
    except Exception:
        plan = {}
    targets = {}
    for item in plan.get("slices") or []:
        if isinstance(item, dict) and item.get("name") and item.get("files"):
            name = str(item["name"]).strip()
            targets.setdefault(name, str(item["files"][0]))
            targets.setdefault(re.sub(r"(?i)^slice\s+", "", name),
                               str(item["files"][0]))
    run.setdefault("model_competition", {})
    for name in sorted(requested):
        models = requested[name]
        audit_slice = audit_slices.get(name) or {}
        rows = []
        candidates = []
        for index, model in enumerate(models[:8]):
            spec = model if isinstance(model, dict) else {}
            tag = "%s-%d" % (name, index + 1)
            file_name = ""
            for item in (audit_slice.get("candidates") or []):
                if not isinstance(item, dict):
                    continue
                if (str(item.get("provider") or "") == str(
                        spec.get("provider") or "")
                        and str(item.get("model") or "") == str(
                            spec.get("model") or "")):
                    file_name = str(item.get("file") or "")
                    tag = str(item.get("tag") or tag)
                    break
            if not file_name:
                for pattern in ("candidates/%s--*.md" % name,
                                "candidates/%s--*.py" % name,
                                "candidates/%s--*" % name):
                    found = sorted(workspace.glob(pattern))
                    if found:
                        file_name = str(found[0].relative_to(workspace))
                        break
            full = workspace / file_name if file_name else None
            error = None if (full and full.is_file()) else "missing_candidate_file"
            rows.append({"tag": tag, "provider": spec.get("provider", ""),
                         "model": spec.get("model", ""), "file": file_name,
                         "error": error})
            if error is None:
                candidates.append({"name": tag, "answer": "",
                                   "files": [file_name], "error": None})
        scored = scaling.score_candidates(
            candidates, prompt, threshold=float(
                cfg.get("live_scaling_threshold", 7.0) or 7.0))
        by_name = {item.get("name"): item for item in scored.get(
            "per_candidate") or [] if isinstance(item, dict)}
        for row in rows:
            row["score"] = (by_name.get(row["tag"]) or {}).get("score")
        ranked = sorted(
            [row for row in rows if row.get("score") is not None],
            key=lambda row: (-float(row["score"]), row["tag"]))
        winner = ranked[0] if ranked else None
        target = targets.get(name)
        applied = False
        if winner and target:
            source = workspace / winner["file"]
            destination = workspace / target
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(str(source), str(destination))
                applied = True
            except Exception as exc:
                run.setdefault("model_competition_errors", []).append(
                    api.redact_secrets(str(exc))[:200])
        record = {
            "slice": name,
            "winner": winner.get("tag") if winner else None,
            "candidates": rows[:8],
            "scored_by": "scaling.score_candidates",
            "applied": applied,
            "target": target,
        }
        run["model_competition"][name] = record
        if winner:
            label = "%s/%s" % (winner.get("provider") or "unknown",
                               winner.get("model") or "unknown")
            run.setdefault("model_competition_scores", []).append(
                {"label": label, "score": winner.get("score")})


def _apply_execution(run, execution, include_outputs=True):
    run.update(
        answer=execution.get("answer"),
        exit_code=execution.get("exit_code"),
        error=execution.get("error"),
        tools_used=execution.get("tools_used") or {},
        events=execution.get("events") or 0,
        seconds=execution.get("seconds") or 0,
        stderr_tail=execution.get("stderr_tail") or "",
        session_logs=execution.get("session_logs") or [],
        tokens_in=execution.get("tokens_in"),
        cache_read_tokens=execution.get("cache_read_tokens"),
        cache_write_tokens=execution.get("cache_write_tokens"),
        tokens_out=execution.get("tokens_out"),
        reasoning_tokens=execution.get("reasoning_tokens"),
        total_tokens=execution.get("total_tokens"),
        subagent_spawns=execution.get("subagent_spawns"),
        estimated_cost_usd=execution.get("estimated_cost_usd"),
        cost_source=execution.get("cost_source") or "unknown",
        cost_known=execution.get("cost_known"),
        usage=execution.get("usage"),
        models=execution.get("models"),
        usage_unknown_reason=execution.get("usage_unknown_reason"),
        status=execution.get("status"),
        stalled=bool(execution.get("stalled")),
        stalled_step=execution.get("stalled_step"),
        stall_elapsed=execution.get("stall_elapsed"),
        stall_max_seconds=execution.get("stall_max_seconds"),
        stall_cap_hard_max_seconds=execution.get("stall_cap_hard_max_seconds"),
        stall_cap_hit=bool(execution.get("stall_cap_hit")),
        timed_out=bool(execution.get("timed_out")),
        stop_reason=execution.get("stop_reason"),
        child_progress_events=execution.get("child_progress_events") or 0,
        child_sessions_active=execution.get("child_sessions_active") or 0,
        tmpdir_isolated=bool(execution.get("tmpdir_isolated")),
        stream_abandoned=bool(execution.get("stream_abandoned")),
        cleanup_deferred=bool(execution.get("cleanup_deferred")),
    )
    if include_outputs:
        run["output_files"] = execution.get("output_files") or []


def _fold_early_execution_totals(run, executions):
    """Fold builder-phase execution totals into the run on early exits.

    The normal path sums every execution into the run record at the end
    (tokens/cost/models plus ``usage_unknown_reason``).  A terminal early
    exit (budget/deadline/loop/health/model-plan) must report no less
    than was observed, so the same totals are folded over the executions
    so far, plus the latest execution's ``usage`` dict when the run has
    none yet.  A worker-supplied ``usage_unknown_reason`` (a specific
    cause from the execution itself) is copied onto the run when the
    run has none, and never overwritten by the generic text.  Never
    raises: a fold failure keeps the status quo, never breaks the
    terminal save.
    """
    try:
        items = [entry for entry in (executions or [])
                 if isinstance(entry, dict)]
        if not items:
            # Nothing ran yet: summing an empty list would fabricate a
            # $0-known cost.  Leave the run's unknown state untouched.
            return
        totals = _sum_executions(items)
    except Exception:
        return
    try:
        run.update(totals)
        if totals.get("models"):
            run["models"] = totals["models"]
        if run.get("usage") is None:
            # Latest execution wins, like _apply_execution on the normal
            # path; never overwrite a usage dict already recorded.
            for entry in reversed(items):
                if isinstance(entry.get("usage"), dict):
                    run["usage"] = entry["usage"]
                    break
        if not run.get("usage_unknown_reason"):
            # A worker-supplied reason (e.g. why a muse run has no
            # usage) beats the generic text below; latest wins.
            for entry in reversed(items):
                _why = entry.get("usage_unknown_reason")
                if _why:
                    run["usage_unknown_reason"] = _why
                    break
        if not totals.get("cost_known") and not run.get(
                "usage_unknown_reason"):
            run["usage_unknown_reason"] = (
                "one or more builder/reviewer/revision processes had "
                "missing or unreadable session logs")
    except Exception:
        pass


def _positive_float(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _stall_seconds(cfg):
    """Return the positive stall threshold, or ``None`` when disabled."""
    return _positive_float(getattr(cfg, "stall_seconds", None))


def _phase_kind(label):
    text = str(label or "").lower()
    if text.startswith("reviewer"):
        return "reviewer"
    if text.startswith("revision"):
        return "revision"
    if text.startswith("finisher") or text.startswith("rescue"):
        return "finisher"
    if text.startswith("wave"):
        return "builder"
    return "builder"


def _stall_max_seconds(cfg, label=None):
    """Progress-gated wall-clock cap for one Harness process, phase-scaled.

    A reviewer routinely needs longer than a builder because it reads every
    deliverable; a revision is between the two. The finisher is deliberately
    short. The cap is not a hard deadline: :class:`_StallWatch` extends it
    while the process is still producing progress. The whole-job deadline is
    the only unconditional bound.
    """
    base = _positive_float(getattr(cfg, "stall_max_seconds", None))
    if base is None:
        return None
    kind = _phase_kind(label)
    key = {"reviewer": "cap_reviewer_multiplier",
           "revision": "cap_revision_multiplier",
           "finisher": "cap_finisher_multiplier"}.get(kind, None)
    if key:
        try:
            multiplier = float(getattr(cfg, key, 1.0))
        except (TypeError, ValueError):
            multiplier = 1.0
        if multiplier <= 0:
            # Documented behaviour: a non-positive multiplier disables the
            # cap for that phase rather than clamping it to the 60 s floor.
            return None
        base *= multiplier
    return max(60.0, base)


def _cap_grace(cfg):
    return _positive_float(getattr(cfg, "stall_cap_grace_seconds", 120.0)) or 120.0


def _cap_extension(cfg):
    return _positive_float(getattr(cfg, "stall_cap_extension_seconds", 300.0)) or 300.0


def _phase_absolute_cap(cfg):
    """Return the configured absolute per-phase ceiling, legacy alias aware.

    ``phase_absolute_cap_seconds`` is the current key.  The 3.14.x
    ``stall_cap_hard_max_seconds`` remains a backwards-compatible fallback:
    when the new key was not set explicitly and the old one was, the old value
    wins.  SimpleNamespace test configs (no ``is_explicit``) use whichever key
    they define, preferring the new one when both are present.
    """
    new_name = "phase_absolute_cap_seconds"
    old_name = "stall_cap_hard_max_seconds"
    default = 7200.0
    new_value = getattr(cfg, new_name, default)
    old_value = getattr(cfg, old_name, default)
    explicit = getattr(cfg, "is_explicit", None)
    if callable(explicit):
        if explicit(new_name):
            return _positive_float(new_value)
        if explicit(old_name):
            return _positive_float(old_value)
        return _positive_float(new_value)
    if hasattr(cfg, new_name):
        return _positive_float(new_value)
    return _positive_float(old_value)


def _stall_cap_hard_max(cfg):
    """Absolute ceiling for cap extensions; None/0 disables only the ceiling."""
    return _phase_absolute_cap(cfg)


def _stall_hard_max_for_limit(cfg, limit, phase_cap,
                              whole_job_limit=_WHOLE_JOB_LIMIT_UNSET):
    """Apply the absolute phase ceiling only when the whole job has a deadline.

    ``limit`` is the per-process limit; ``whole_job_limit`` is the whole-job
    budget.  An explicitly unlimited whole job (``job_max_seconds`` 0/None)
    must not re-impose the built-in 7200 s ceiling just because the caller also
    requested a positive per-process ``max_seconds``.  Direct callers that do
    not supply ``whole_job_limit`` keep the historical fallback to ``limit``.

    A positive finite job keeps the configured ceiling, which may itself be
    disabled with ``phase_absolute_cap_seconds`` = 0/None.
    """
    if whole_job_limit is _WHOLE_JOB_LIMIT_UNSET:
        whole_job_limit = limit
    if phase_cap is None or whole_job_limit is None:
        return None
    try:
        if float(whole_job_limit) <= 0:
            return None
    except (TypeError, ValueError):
        pass
    return _stall_cap_hard_max(cfg)


def _job_seconds_display(value):
    """Human-readable rendering for the run record's job_max_seconds."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number == 0:
        return "unlimited"
    return "%gs" % number


class _StallWatch(object):
    """Monotonic timestamps for the silence window and the progress-gated cap.

    ``poll()`` is pure with respect to the injected clock, so tests can drive it
    without a process or thread. The cap is *not* an unconditional kill: when
    the cap is reached but progress arrived within ``grace_seconds``, the
    deadline is extended. This is the fix for the v3.5.0 incident where a
    reviewer and both revision rounds were killed at 900.2/900.3 s while their
    child sessions and output files were demonstrably growing.

    The absolute ceiling is *not* progress-gated: for a bounded job it fires at
    its deadline even while progress continues, which is what "absolute" means
    and the documented 3.14.x default.  An unlimited job passes
    ``hard_max_seconds=None`` so no absolute cap exists at all; the
    progress-gated ``stall_max_seconds`` and the silent-phase watchdog remain.
    """

    def __init__(self, stall_seconds, clock=None, max_seconds=None,
                 grace_seconds=120.0, extension_seconds=300.0,
                 hard_max_seconds=None):
        self.stall_seconds = stall_seconds
        self.max_seconds = max_seconds
        self.grace_seconds = max(0.0, float(grace_seconds or 0.0))
        self.extension_seconds = max(1.0, float(extension_seconds or 300.0))
        self._clock = clock or time.monotonic
        self._started = self._clock()
        self._last = self._started
        self._detail = "process start"
        self._stalled = False
        self._cap_hit = False
        self._cap_hard = False
        self._cap_extensions = 0
        self._cap_deadline = (self._started + float(max_seconds)
                              if max_seconds is not None else None)
        # Progress may extend the progress-gated cap only up to this absolute
        # ceiling.  For a bounded job the ceiling itself is unconditional.
        self._hard_deadline = (self._started + float(hard_max_seconds)
                               if hard_max_seconds is not None else None)
        self._elapsed = None
        self._last_at = None
        self._lock = threading.Lock()

    @property
    def enabled(self):
        # The cap is useful on its own: ``stall_seconds=0`` disables the
        # silence timer but must not disable ``stall_max_seconds``.
        return (self.stall_seconds is not None
                or self.max_seconds is not None
                or self._hard_deadline is not None)

    def touch(self, kind, detail=None):
        """Record a progress event. Error events deliberately do not call this."""
        with self._lock:
            if self._stalled:
                return
            self._last = self._clock()
            self._detail = detail or kind

    def poll(self):
        """Return a stop reason string exactly once, or ``None``."""
        with self._lock:
            if self._stalled:
                return None
            now = self._clock()
            if self.stall_seconds is not None and (now - self._last) >= float(self.stall_seconds):
                self._stalled = True
                self._elapsed = round(now - self._last, 1)
                self._last_at = round(self._last - self._started, 1)
                self._reason = "stall"
                return "stall"
            cap_due = (self._cap_deadline is not None
                       and now >= self._cap_deadline)
            hard_due = (self._hard_deadline is not None
                        and now >= self._hard_deadline)
            if not cap_due and not hard_due:
                return None
            if hard_due:
                # A configured absolute ceiling is unconditional for a bounded
                # job: progress may extend the progress-gated ``stall_max``
                # deadline, but it cannot push the phase past its ceiling.
                # An unlimited job passes ``hard_max_seconds=None``, so this
                # branch is unreachable there and only the silent-phase stall
                # watchdog can stop a progressing phase.
                return self._fire_cap(now, hard=True)
            if (now - self._last) <= self.grace_seconds:
                # Still progressing: extend instead of destroying the work.
                candidate = now + self.extension_seconds
                if (self._hard_deadline is not None
                        and candidate >= self._hard_deadline):
                    # Clamp the extension to the ceiling; the next poll fires
                    # the unconditional ceiling.
                    self._cap_deadline = self._hard_deadline
                    self._cap_extensions += 1
                    return None
                self._cap_deadline = candidate
                self._cap_extensions += 1
                return None
            return self._fire_cap(now, hard=False)

    def _fire_cap(self, now, hard=False):
        self._stalled = True
        self._cap_hit = True
        self._cap_hard = bool(hard)
        self._elapsed = round(now - self._started, 1)
        self._last_at = round(self._last - self._started, 1)
        self._reason = "cap"
        return "cap"

    def cap_hit(self):
        return self._cap_hit

    def cap_extensions(self):
        return self._cap_extensions

    def cap_hard(self):
        return self._cap_hard

    def elapsed(self):
        return self._elapsed

    def last_at(self):
        return self._last_at

    def detail(self):
        return self._detail

    def error(self, label, child_events=0):
        if self._cap_hit:
            events = int(child_events or 0)
            if events > 0:
                lead = "child/workspace activity kept %s alive" % label
            else:
                lead = "parent-only activity capped %s" % label
            ceiling = " (hard ceiling)" if self._cap_hard else ""
            return ("absolute watchdog cap%s: %s for %.1f s (last event: %s at "
                    "%.1f s; progress events: %d; extensions: %d); process stopped"
                    % (ceiling, lead, self._elapsed or 0.0, self._detail,
                       self._last_at or 0.0, events, self._cap_extensions))
        return ("stall: no progress event for %.1f s in %s (last event: %s at "
                "%.1f s); process stopped" % (
                    self._elapsed or 0.0, label, self._detail, self._last_at or 0.0))

def _process_group(proc):
    """Return the child's pgid only when it leads its own group, else ``None``.

    The helper may also be called with an arbitrary ``Popen`` from a caller or
    a test; signalling the caller's group would be catastrophic.
    """
    if os.name == "nt":
        return None
    try:
        pgid = os.getpgid(proc.pid)
    except Exception:
        return None
    return pgid if pgid == proc.pid else None


def _signal_harness_group(proc, sig, pgid=None):
    """Signal the whole Harness process group, falling back to the child."""
    if pgid is None:
        pgid = _process_group(proc)
    if pgid is not None:
        try:
            os.killpg(pgid, sig)
            return
        except Exception:
            pass
    try:
        if sig == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()
    except Exception:
        pass


def _process_group_alive(pgid):
    """True while any process in *pgid* still exists.

    ``killpg(pgid, 0)`` is the only portable POSIX group liveness probe.  A
    zombie leader keeps the group visible until the caller reaps it, so callers
    must poll/wait the direct child before relying on this.
    """
    if pgid is None or os.name == "nt":
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # The group exists but is owned by another user; treat it as alive so
        # a stop cannot silently leave it running.
        return True
    except OSError:
        return False


def _terminate_process(proc, grace=STOP_GRACE_SECONDS, pgid=None, state=None):
    """Terminate a Harness process tree, then kill it if it ignores SIGTERM.

    POSIX uses the child's own process group so Chrome/zygote grandchildren do
    not outlive a stall or time-limit stop. Windows has no killpg; the platform
    layer uses ``taskkill /T /F``. The caller captures and passes ``pgid`` once
    right after spawn: the leader may already have exited while a grandchild
    that ignores SIGTERM is still in the group, and that group must still get
    SIGKILL after the grace period.  Re-deriving the pgid from a dead leader is
    exactly how grandchildren used to survive a stop.

    ``state`` is an optional mutable dict owned by the execution; it records
    ``terminated``/``force_killed`` for the shutdown-noise policy.
    """
    def _mark(force=False):
        if state is not None:
            state["terminated"] = True
            if force:
                state["force_killed"] = True

    if os.name == "nt":
        # taskkill /T /F is already a forced tree kill; run it even when the
        # direct child has exited so surviving descendants are still found.
        _mark(force=True)
        try:
            platforms.terminate_tree(proc.pid, timeout=max(1.0, float(grace)))
        except Exception:
            pass
        return
    if pgid is None:
        pgid = _process_group(proc)
    if pgid is not None:
        # Reap the leader first: an unreaped zombie keeps killpg(pgid, 0)
        # successful and would make the group look alive forever.
        proc.poll()
        if not _process_group_alive(pgid):
            return
        _mark()
        _signal_harness_group(proc, signal.SIGTERM, pgid)
        deadline = time.monotonic() + max(0.0, float(grace))
        while time.monotonic() < deadline:
            proc.poll()
            if not _process_group_alive(pgid):
                return
            time.sleep(0.05)
        # The leader may be gone and only a stubborn grandchild remains; the
        # captured pgid still reaches it.
        _mark(force=True)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except Exception:
            _signal_harness_group(proc, signal.SIGKILL, pgid)
        return
    # No group was captured (a non-leader Popen supplied by a caller/test).
    if proc.poll() is not None:
        return
    _mark()
    _signal_harness_group(proc, signal.SIGTERM, None)
    deadline = time.monotonic() + max(0.0, float(grace))
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if proc.poll() is None:
        _mark(force=True)
        _signal_harness_group(proc, signal.SIGKILL, None)



def _reviewer_home(cfg, workspace, policy, label):
    """Create a private DSH home for a read-only reviewer.

    It lives under ``state_dir``, not inside the builder-writable workspace, so
    a builder cannot plant profile patches before the reviewer starts. The
    reviewer's Seatbelt profile grants write access only to this directory (and
    the report/evidence paths), not to the operator's ``~/.dsh``.
    """
    read_only = (_phase_kind(label) == "reviewer"
                 or (policy or {}).get("sandbox") == "read-only")
    if not read_only:
        return None
    try:
        root = Path(cfg.state_dir) / "reviewer-homes"
        root.mkdir(parents=True, exist_ok=True)
        platforms.private_permissions(root, is_dir=True)
        home = Path(tempfile.mkdtemp(prefix="review-", dir=str(root)))
        platforms.private_permissions(home, is_dir=True)
        return home
    except Exception:
        return None


def _sdk_usage_cost(cfg, raw_usage, label=None, model=None):
    """Normalise SDK usage and price it; ``(usage, cost_or_None)``.

    Reviewer phases price the selected model from ``reviewer_prices`` first,
    then ``model_prices``, then DeepSeek's built-in table.  Builder phases use
    ``model_prices`` when it resolves the model and otherwise keep the
    historical built-in pricing.
    """
    raw_usage = raw_usage if isinstance(raw_usage, dict) else {}
    usage = {
        "input_tokens": raw_usage.get("input_tokens"),
        "cache_read_tokens": raw_usage.get("cache_read_tokens"),
        "output_tokens": raw_usage.get("output_tokens"),
    }
    if usage.get("input_tokens") is None:
        return usage, None
    getter = getattr(cfg, "get", None)
    configured_model = (getter("dsh_model", None) if callable(getter)
                        else getattr(cfg, "dsh_model", None))
    model = str(model or configured_model or "deepseek-flash")
    if _phase_kind(label) == "reviewer":
        rates, _name = _prices_for(model, _reviewer_price_table(cfg))
        if rates is None:
            return usage, None
        uncached = max(
            (usage.get("input_tokens") or 0)
            - (usage.get("cache_read_tokens") or 0), 0)
        return usage, (
            uncached * rates["miss"]
            + (usage.get("cache_read_tokens") or 0) * rates["hit"]
            + (usage.get("output_tokens") or 0) * rates["out"]
        ) / 1_000_000
    rates, _name = _prices_for(
        model, _config_prices(cfg, "model_prices"), include_builtin=False)
    if rates is not None:
        uncached = max(
            (usage.get("input_tokens") or 0)
            - (usage.get("cache_read_tokens") or 0), 0)
        return usage, (
            uncached * rates["miss"]
            + (usage.get("cache_read_tokens") or 0) * rates["hit"]
            + (usage.get("output_tokens") or 0) * rates["out"]
        ) / 1_000_000
    cost = api.estimate_cost(model, {
        "prompt_tokens": usage.get("input_tokens") or 0,
        "completion_tokens": usage.get("output_tokens") or 0,
        "prompt_cache_hit_tokens": usage.get("cache_read_tokens") or 0,
        "prompt_cache_miss_tokens": max(
            (usage.get("input_tokens") or 0) - (usage.get("cache_read_tokens") or 0), 0),
    })
    return usage, cost


def _sdk_usage_fields(usage, model):
    """Expose uncached input and preserve the selected model's token bucket."""
    total_input = usage.get("input_tokens")
    cache = usage.get("cache_read_tokens")
    output = usage.get("output_tokens")
    uncached = None if total_input is None else max(total_input - (cache or 0), 0)
    total = None if total_input is None else total_input + (output or 0)
    return {
        "tokens_in": uncached,
        "cache_read_tokens": cache,
        "tokens_out": output,
        "total_tokens": total,
        "models": {model: {"input": uncached or 0, "cache_read": cache or 0,
                           "output": output or 0}},
        "usage": (dict(usage, input_tokens=uncached, total_tokens=total)
                  if total_input is not None else None),
    }


def _sdk_budget_execution(cfg, policy, sandbox_meta, started, raw_usage,
                          event_count, session_id, label=None, model=None):
    """Execution record for an SDK run stopped by the live cost ceiling."""
    model = model or cfg.get("dsh_model") or "deepseek-flash"
    usage, cost = _sdk_usage_cost(cfg, raw_usage, label=label, model=model)
    return {
        "status": "error", "answer": None, "exit_code": None,
        "error": ("live cost usage crossed the whole-job ceiling; the "
                  "SDK run was stopped at an event boundary"),
        "tools_used": {}, "events": event_count,
        "output_files": [], "seconds": round(time.time() - started, 1),
        "stderr_tail": "", "session_logs": [],
        **_sdk_usage_fields(usage, model),
        "estimated_cost_usd": cost,
        "cost_source": "sdk_usage" if cost is not None else "unknown",
        "cost_known": cost is not None,
        "usage_unknown_reason": (
            None if cost is not None else "SDK live usage unavailable"),
        "stalled": False, "stalled_step": None, "stall_elapsed": None,
        "stall_seconds": _stall_seconds(cfg),
        "stall_max_seconds": _stall_max_seconds(cfg),
        "stall_cap_hard_max_seconds": _stall_cap_hard_max(cfg),
        "stall_cap_hit": False, "timed_out": False,
        "stop_reason": "budget", "child_progress_events": 0,
        "child_sessions_active": 0, "transport": "sdk",
        "sandbox": policy, "os_sandbox": sandbox_meta,
        "os_sandbox_wrapped": bool(sandbox_meta.get("wrapped")),
        "transport_session_id": session_id,
    }


def _child_env(cfg, policy, model_spec):
    """Build the child dsh environment; the resolved key goes here only.

    Keyless-tolerant: when native CLI auth exists (dsh saved auth,
    mimo/muse/codex workers) a missing key is not an error here; the env
    simply omits it and the CLI uses its own saved credential. Direct API
    callers still require a key (see api.call_deepseek). Never leaks
    DEEPSEEK_API_KEY to mimo/muse/codex workers (api_key_env empty/other).
    """
    name = str(getattr(model_spec, "api_key_env", "") or "")
    env = worker_env.child_env("dsh")
    if name != "DEEPSEEK_API_KEY":
        env = {key: value for key, value in env.items() if key.upper() != "DEEPSEEK_API_KEY"}
    if name:
        value = credentials.resolve_key(name, cfg)
        # Nil-tolerant: None means "use native saved auth", not failure.
        if value:
            env[name] = value
    env.setdefault("NO_COLOR", "1")
    env.update(safety.dsh_env(policy))
    return env



def _sandbox_blocked_execution(policy, sandbox_meta, started,
                               transport="headless"):
    """Execution record for os_sandbox=require with no enforced boundary."""
    reason = (sandbox_meta or {}).get("reason") or "sandbox_unavailable"
    return {
        "status": "error", "answer": None, "exit_code": None,
        "error": ("os_sandbox=require has no enforced file-write boundary "
                  "on this host: %s" % reason),
        "tools_used": {}, "events": 0, "output_files": [],
        "seconds": round(time.time() - started, 1), "stderr_tail": "",
        "session_logs": [], "tokens_in": None, "cache_read_tokens": None,
        "tokens_out": None, "total_tokens": None,
        "estimated_cost_usd": None, "cost_source": "unknown",
        "cost_known": False, "usage_unknown_reason": "sandbox unavailable",
        "models": None, "usage": None, "stalled": False,
        "stalled_step": None, "stall_elapsed": None,
        "stall_seconds": _stall_seconds(None),
        "stall_max_seconds": _stall_max_seconds(None),
        "stall_cap_hard_max_seconds": _stall_cap_hard_max(None),
        "stall_cap_hit": False, "timed_out": False,
        "stop_reason": "sandbox_unavailable", "child_progress_events": 0,
        "child_sessions_active": 0, "transport": transport,
        "sandbox": policy, "os_sandbox": sandbox_meta,
        "os_sandbox_wrapped": False, "transport_session_id": None,
    }


def _sdk_execution(cfg, workspace, task, limit, progress_cb, label, policy,
                   session_id, started, output_slack, cancel_check=None,
                   live_usage_cb=None, dsh_bin=None, model_spec=None,
                   patch=None, proc_cb=None):
    """Run one task through the documented SDK JSON-RPC transport.

    Returns an execution dict on success/failure, or ``{"_sdk_unavailable": ...}``
    when the SDK could not be established (the caller may fall back to headless).
    The child is wrapped by the same Seatbelt policy as the headless path and
    the caller's cancel check is polled while requests wait; cancellation
    signals the process group through :class:`transport.Cancelled`.
    """
    dsh = Path(os.path.expanduser(dsh_bin or cfg.dsh_bin))
    model = str(_spec_field(model_spec, "model") or cfg.get("dsh_model")
                or "deepseek-flash")
    env = _child_env(cfg, policy, model_spec)
    reviewer_home = _reviewer_home(cfg, workspace, policy, label)
    if reviewer_home is not None:
        env["DSH_HOME"] = str(reviewer_home)
    tmpdir = None
    try:
        tmpdir = tempfile.mkdtemp(prefix=".dsh-tmp-", dir=str(workspace))
    except Exception:
        tmpdir = None
    if tmpdir:
        env["TMPDIR"] = tmpdir
        env["TMP"] = tmpdir
        env["TEMP"] = tmpdir
    extra_writes = [str(reviewer_home)] if reviewer_home else []
    sdk_argv = [str(dsh), "--profile", "sdk"]
    if patch:
        sdk_argv += ["--patch", str(patch)]
    command, sandbox_meta = safety.wrap_command(
        sdk_argv, policy, workspace, tmpdir,
        extra_writes=extra_writes,
        dsh_home=str(reviewer_home) if reviewer_home else None)
    if sandbox_meta.get("blocked"):
        return _sandbox_blocked_execution(
            policy, sandbox_meta, started, transport="sdk")
    client = None
    observed_usage_events = []

    def _observe_sdk_usage(event, _aggregated):
        """Adapt the SDK event/usage observer to the headless callback shape."""
        if live_usage_cb is None:
            return None
        try:
            parsed = parse_event(event)
        except Exception:
            parsed = None
        try:
            raw_usage = transport_mod._extract_usage(event)
            if raw_usage:
                if raw_usage.get("input_tokens") is not None:
                    raw_usage["input_tokens"] = max(
                        raw_usage["input_tokens"]
                        - (raw_usage.get("cache_read_tokens") or 0), 0)
                event = {"type": "usage", "data": {
                    "model": _model_from_event(event) or model, "usage": raw_usage}}
            reason = live_usage_cb(event, parsed or {})
        except Exception:
            return None
        observed_usage_events.append(1)
        return reason

    try:
        if progress_cb:
            try:
                progress_cb("%s: SDK transport starting" % label)
            except Exception:
                pass
        client = transport_mod.SdkClient(
            str(dsh), str(workspace), env=env, command=command,
            timeout=float(limit) if limit else float(cfg.timeout),
            usage_observer=(_observe_sdk_usage
                            if live_usage_cb is not None else None),
            on_spawn=proc_cb)
        result = client.run(
            task, timeout=float(limit) if limit else float(cfg.timeout),
            session_id=session_id, resume=bool(session_id),
            provider=str(getattr(model_spec, "provider", "")
                         or cfg.get("dsh_provider") or "deepseek-official"),
            model=model,
            reasoning_effort=str(cfg.get("reasoning") or "max"),
            cancel_check=cancel_check,
            usage_observer=(_observe_sdk_usage
                            if live_usage_cb is not None else None))
    except transport_mod.BudgetStopped:
        # The reader thread saw a usage event that crossed the whole-job
        # ceiling, signalled the SDK process group and aborted the in-flight
        # request.  Settle exactly what was observed before the stop instead
        # of waiting for a final answer or falling back to another transport.
        return _sdk_budget_execution(
            cfg, policy, sandbox_meta, started,
            dict(getattr(client, "_usage", {}) or {}),
            len(getattr(client, "_events", []) or []),
            client._session_id if client else None, label=label, model=model)
    except Exception as exc:
        observed = getattr(client, "usage", None) or {}
        if isinstance(exc, transport_mod.SdkUnavailable) and not observed:
            return {"_sdk_unavailable": transport_mod.redact(str(exc)),
                    "seconds": round(time.time() - started, 1)}
        cancelled = isinstance(exc, transport_mod.Cancelled)
        reason = "SDK run cancelled" if cancelled else "SDK transport failed"
        usage, amount = _sdk_usage_cost(cfg, observed, label=label, model=model)
        subtotal = amount if budget_mod._valid_rate(amount) else None
        fields = _sdk_usage_fields(usage, model)
        if fields["usage"] is not None:
            fields["usage"].update(
                incomplete=True, cost_known=False, estimated_cost_usd=None,
                priced_cost_subtotal_usd=subtotal)
            if subtotal is not None:
                fields["models"][model]["priced_cost_subtotal_usd"] = subtotal
        else:
            fields["models"] = None
        return {
            "status": "cancelled" if cancelled else "error",
            "answer": None, "exit_code": None,
            "error": ("cancelled by client" if cancelled else
                      transport_mod.redact("%s: %s" % (reason, exc))),
            "tools_used": {}, "events": len(getattr(client, "_events", []) or []),
            "output_files": [],
            "seconds": round(time.time() - started, 1), "stderr_tail": "",
            "session_logs": [], **fields,
            "estimated_cost_usd": None, "priced_cost_subtotal_usd": subtotal,
            "cost_source": "sdk_usage" if subtotal is not None else "unknown",
            "cost_known": False, "usage_unknown_reason": reason,
            "stalled": False, "stalled_step": None, "stall_elapsed": None,
            "stall_seconds": _stall_seconds(cfg),
            "stall_max_seconds": _stall_max_seconds(cfg),
            "stall_cap_hard_max_seconds": _stall_cap_hard_max(cfg),
            "stall_cap_hit": False, "timed_out": False,
            "stop_reason": "cancelled" if cancelled else "transport_error",
            "child_progress_events": 0, "child_sessions_active": 0, "transport": "sdk",
            "sandbox": policy, "os_sandbox": sandbox_meta,
            "os_sandbox_wrapped": bool(sandbox_meta.get("wrapped")),
            "transport_session_id": client._session_id if client else None,
        }
    finally:
        if client is not None:
            try:
                client.close(timeout=2.0)
            except Exception:
                pass
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
        if reviewer_home is not None:
            shutil.rmtree(str(reviewer_home), ignore_errors=True)
    # Safety net for a client/transport that returns final usage without
    # emitting a session.event notification: consult the live callback once
    # with that aggregate.  When notifications were observed they are
    # authoritative, so this never double-counts a phase.
    if live_usage_cb is not None and not observed_usage_events:
        raw_usage = result.get("usage") or {}
        if raw_usage:
            reason = _observe_sdk_usage(
                {"type": "usage", "data": {"usage": raw_usage}}, raw_usage)
            if reason:
                return _sdk_budget_execution(
                    cfg, policy, sandbox_meta, started, raw_usage,
                    len(result.get("events") or []),
                    result.get("session_id") or (
                        client._session_id if client else None),
                    label=label, model=model)
    answer = (result.get("answer") or "").strip()
    usage, cost = _sdk_usage_cost(cfg, result.get("usage") or {},
                                  label=label, model=model)
    try:
        # as_posix(): records and PLAN matching use POSIX relative paths on
        # every host; str(Path) would leak backslashes on Windows.
        outputs = sorted(
            path.relative_to(workspace).as_posix()
            for path in workspace.rglob("*")
            if path.is_file() and path.stat().st_mtime >= started - output_slack
            and not _noise_output(path.relative_to(workspace).as_posix())
        )[:100]
    except Exception:
        outputs = []
    status = "ok" if answer else "error"
    return {
        "status": status,
        "answer": answer or None,
        "exit_code": 0 if status == "ok" else 1,
        "error": None if status == "ok" else "SDK run produced no final answer",
        "tools_used": {}, "events": len(result.get("events") or []),
        "output_files": outputs,
        "seconds": round(time.time() - started, 1),
        "stderr_tail": "",
        "session_logs": [],
        **_sdk_usage_fields(usage, model),
        "estimated_cost_usd": cost,
        "cost_source": "sdk_usage" if cost is not None else "unknown",
        "cost_known": cost is not None,
        "usage_unknown_reason": None if cost is not None else "SDK usage unavailable",
        "stalled": False, "stalled_step": None, "stall_elapsed": None,
        "stall_seconds": _stall_seconds(cfg),
        "stall_max_seconds": _stall_max_seconds(cfg),
        "stall_cap_hard_max_seconds": _stall_cap_hard_max(cfg),
        "stall_cap_hit": False, "timed_out": False,
        "stop_reason": "ok" if status == "ok" else "error",
        "child_progress_events": 0, "child_sessions_active": 0,
        "transport": "sdk",
        "sandbox": policy,
        "os_sandbox": sandbox_meta,
        "os_sandbox_wrapped": bool(sandbox_meta.get("wrapped")),
        "transport_session_id": result.get("session_id") or (
            client._session_id if client else None),
    }


def _workspace_signature(workspace, limit=4000):
    """Cheap fingerprint of model-written files, used as a progress signal.

    A long build/render tool call can run for minutes without a JSON event.
    Files changing on disk prove the process is alive. Noise (temp profiles,
    caches, previous reports) is excluded so a browser probe is not mistaken
    for deliverable progress.
    """
    entries = []
    skip_dirs = {".git", "__pycache__", ".browser-evidence", "node_modules",
                 ".dsh-review-home"}
    try:
        for current, dirs, names in os.walk(str(workspace)):
            dirs[:] = [name for name in dirs
                       if name not in skip_dirs
                       and not name.startswith((".dsh-tmp-",
                                                ".dsh-model-overlay-"))]
            for name in names:
                path = os.path.join(current, name)
                rel = os.path.relpath(path, str(workspace)).replace("\\", "/")
                if _noise_output(rel):
                    continue
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                entries.append((rel, stat.st_size, stat.st_mtime_ns))
                if len(entries) >= limit:
                    return tuple(sorted(entries))
    except Exception:
        return None
    return tuple(sorted(entries))


_RESCUE_STOP_REASONS = ("stalled", "time_limit", "loop", "no_balance",
                        "network")


def _loop_guard_blocks_finisher(stop_reason):
    """A hard loop stop must skip the finisher and review entirely."""
    return str(stop_reason or "") == "loop_stop"


def _loop_nudge_task(task, info):
    """Return the builder task for the one nudged restart.

    The headless child cannot receive a live message, so the nudge is delivered
    as part of a fresh builder prompt.  Only bounded, redacted evidence is
    copied; the original task is otherwise unchanged.
    """
    actions = (info or {}).get("actions") if isinstance(info, dict) else []
    nudge = None
    for entry in actions or []:
        if isinstance(entry, dict) and entry.get("action") == "nudge":
            nudge = entry
    evidence = (nudge or {}).get("evidence")
    try:
        if isinstance(evidence, str):
            detail = evidence
        else:
            detail = json.dumps(evidence, indent=2, sort_keys=True, default=str)
    except Exception:
        detail = str(evidence)
    detail = api.redact_secrets(detail)[:1800]
    signal = str((nudge or {}).get("signal") or "repeated work")[:160]
    return (
        "%s\n\n## Loop guard nudge (connector)\n\n"
        "Your previous attempt was stopped because it repeated the same work: "
        "`%s`. This is a nudge, not a new task. Read `LOOP_GUARD_NUDGE.md` in "
        "the workspace, change the approach, and continue from the files that "
        "are already there. Do not repeat the same command, edit or test "
        "failure.\n\n```\n%s\n```\n"
        % (str(task or ""), signal, detail))


def _merge_loop_guard_info(*infos):
    """Merge per-attempt loop-guard records without double counting.

    A nudged restart is two builder processes; the run record and the waste
    report must still show the first nudge plus the second attempt's actions.
    """
    valid = [dict(item) for item in infos
             if isinstance(item, dict) and item]
    if not valid:
        return {}
    actions = []
    loops = 0
    tokens = 0
    snapshot = {}
    for item in valid:
        actions.extend(list(item.get("actions") or []))
        snap = item.get("snapshot")
        if isinstance(snap, dict):
            snapshot.update(snap)
            try:
                loops += int(snap.get("loops_caught") or 0)
            except (TypeError, ValueError):
                pass
            try:
                tokens += int(snap.get("estimated_tokens_saved") or 0)
            except (TypeError, ValueError):
                pass
    if not snapshot:
        snapshot = {}
    snapshot["loops_caught"] = loops
    snapshot["estimated_tokens_saved"] = tokens
    merged = dict(valid[-1])
    merged["actions"] = actions
    merged["snapshot"] = snapshot
    merged["enabled"] = any(bool(item.get("enabled")) for item in valid)
    return merged


def _make_loop_guard(cfg, label, clock=None):
    """Build a LoopGuard for builder/finisher phases, never for reviewer/ask.

    Imported lazily and fully guarded: a missing or broken loop_guard module
    must not change the behaviour of a healthy run.
    """
    try:
        text = str(label or "").strip().lower()
        if not any(token in text for token in
                   ("builder", "finisher", "rescue")):
            return None
        enabled = getattr(cfg, "loop_guard_enabled", True)
        if not enabled:
            return None
        from .loop_guard import LoopGuard
        # Pass the real config so every loop_guard_* threshold is honoured
        # (the detector reads the same keys from a mapping or a namespace).
        return LoopGuard(config=cfg, label=text or "builder", clock=clock)
    except Exception:
        return None


def _confirm_loop_signal(cfg, action):
    """Optional cheap DeepSeek confirmation for a fired deterministic signal.

    Off by default. When enabled it makes one bounded text call; any error,
    missing key or ambiguous answer keeps the deterministic evidence (returns
    True) rather than disabling the guard. It never receives file contents,
    secrets or a home path.
    """
    if not bool(getattr(cfg, "loop_guard_confirm", False)):
        return True
    evidence = action.get("evidence") if isinstance(action, dict) else {}
    if isinstance(evidence, dict):
        detail = {
            "signal": evidence.get("signal"),
            "count": evidence.get("count"),
            "threshold": evidence.get("threshold"),
            "wasted_calls": evidence.get("wasted_calls_beyond_threshold"),
        }
    else:
        detail = {"signal": str(action.get("signal") or "loop")}
    try:
        from . import api
        response = api.call_deepseek(
            [{"role": "system",
              "content": "You confirm whether an AI coding agent is stuck in "
                         "a repeated loop. Reply with exactly CONFIRM or CONTINUE."},
             {"role": "user", "content": json.dumps(detail, sort_keys=True)}],
            model="deepseek-flash", max_tokens=8, timeout=20)
        text = ""
        for choice in response.get("choices") or []:
            message = choice.get("message") or {}
            text += str(message.get("content") or "")
        return "CONFIRM" in text.upper()
    except Exception:
        return True


def _apply_loop_guard_action(guard, workspace, label, request_stop,
                             progress_cb, actions, started=None, confirm=None):
    """Poll the guard once and apply nudge/replan/stop. Never raises.

    Returns the recorded action dict, or None when the guard has no action.
    A ``confirm`` callback may veto a replan/stop (the optional cheap-model
    check); a veto is recorded as a nudge, so deterministic evidence alone can
    never silently escalate.
    """
    try:
        action = guard.poll()
    except Exception:
        return None
    if not isinstance(action, dict):
        return None
    kind = str(action.get("action") or "").strip().lower()
    if kind not in ("nudge", "replan", "stop"):
        return None
    requested = kind
    finisher_phase = str(label or "").strip().lower().startswith(
        ("finisher", "rescue"))
    # A rescue/finisher is already the re-plan/reassignment rung: there is no
    # further agent to hand the work to.  Any loop there is terminal, so the
    # nudge/replan rungs collapse into the hard stop.  This is what makes the
    # third rung reachable in production.
    if finisher_phase and kind in ("nudge", "replan"):
        kind = "stop"
    confirmed = True
    if action.get("needs_confirm") and confirm:
        try:
            confirmed = bool(confirm(action))
        except Exception:
            confirmed = True
        if not confirmed:
            # The cheap check may veto any scheduled action.  Record the veto
            # and leave the child running; the next threshold of fresh
            # evidence can try again.  A veto must never nudge/stop by itself.
            entry = {
                "action": "vetoed",
                "requested_action": requested,
                "confirmed": False,
                "signal": action.get("signal"),
                "evidence": action.get("evidence"),
                "label": str(label),
            }
            if started is not None:
                try:
                    entry["seconds"] = round(time.time() - started, 1)
                except Exception:
                    pass
            actions.append(entry)
            if progress_cb:
                try:
                    progress_cb("%s: LOOP GUARD confirmation declined; the "
                                "agent keeps running" % label)
                except Exception:
                    pass
            return entry
    entry = {
        "action": kind,
        "requested_action": requested,
        "confirmed": confirmed,
        "signal": action.get("signal"),
        "evidence": action.get("evidence"),
        "label": str(label),
    }
    if finisher_phase and requested != kind:
        entry["terminal_for_finisher"] = True
    if started is not None:
        try:
            entry["seconds"] = round(time.time() - started, 1)
        except Exception:
            pass
    if kind == "nudge":
        try:
            path = Path(workspace) / "LOOP_GUARD_NUDGE.md"
            evidence = action.get("evidence")
            if isinstance(evidence, str):
                evidence_text = evidence
            else:
                try:
                    evidence_text = json.dumps(evidence, indent=2, default=str)
                except Exception:
                    evidence_text = str(evidence)
            evidence_text = api.redact_secrets(evidence_text)
            path.write_text(
                "# Loop guard nudge\n\n"
                "The phase `%s` appears to be repeating the same work.\n\n"
                "## Signal\n\n`%s`\n\n"
                "## Concrete repeated evidence\n\n```\n%s\n```\n"
                % (label, action.get("signal"), evidence_text[:6000]),
                encoding="utf-8")
            entry["file"] = "LOOP_GUARD_NUDGE.md"
        except Exception:
            entry["file"] = None
        actions.append(entry)
        if progress_cb:
            try:
                progress_cb("%s: LOOP GUARD nudge - %s; stopping this attempt "
                            "and restarting it with the nudge"
                            % (label, action.get("signal") or "repeated work"))
            except Exception:
                pass
        # The headless child has no message channel (stdin is closed), so a
        # file alone can never reach the running agent.  Stop this attempt;
        # run_harness sees ``loop_nudge`` and starts one fresh builder whose
        # task carries the nudge and the repeated evidence.
        try:
            request_stop("loop_nudge")
        except Exception:
            pass
        return entry
    actions.append(entry)
    reason = "loop" if kind == "replan" else "loop_stop"
    try:
        request_stop(reason)
    except Exception:
        pass
    if progress_cb:
        try:
            if kind == "replan":
                progress_cb("%s: LOOP GUARD re-plan - %s; stopping for a finisher"
                            % (label, action.get("signal") or "loop"))
            else:
                progress_cb("%s: LOOP GUARD stop - %s; review will be skipped"
                            % (label, action.get("signal") or "loop"))
        except Exception:
            pass
    return entry


def _execute_once_impl(cfg, workspace, task, limit=None, progress_cb=None, label="builder",
                       exclude_logs=None, clock=None, output_slack=2.0,
                       policy=None, session_id=None, cancel_check=None,
                       transport_name=None, add_dirs=None, live_usage_cb=None,
                       dsh_bin=None, model_spec=None, patch=None,
                       whole_job_limit=_WHOLE_JOB_LIMIT_UNSET, proc_cb=None):
    """Run one Harness process and return its parsed result.

    ``limit`` is a per-process wall-clock limit. ``clock`` is injectable for the
    stall-watch unit test; production uses ``time.monotonic``. ``output_slack``
    is the mtime tolerance for the output scan; the finisher uses 0 so it cannot
    claim the builder's recently written candidate as its own deliverable.
    A stall, a time limit and an explicit cancel share one first-writer-wins
    stop reason, so they can never kill the child twice or mislabel the run.
    """
    dsh = Path(os.path.expanduser(dsh_bin or cfg.dsh_bin))
    policy = policy or safety.resolve({}, cfg, reviewer=label.startswith("reviewer"))
    transport_name = (transport_name or cfg.get("dsh_transport") or "headless").strip().lower()
    if patch and model_spec is None and label.startswith("reviewer"):
        transport_name = "headless"
    started = time.time()
    sdk_fallback = None
    # NOTE (R4A5 detached-cancel fix): ``proc_cb`` IS forwarded on the SDK
    # transport via SdkClient(on_spawn=proc_cb), so SDK trees register
    # through the one durable vendor mechanism.  Original R4A3 claim below
    # is SUPERSEDED; kept for context:
    # ``proc_cb`` is intentionally NOT
    # invoked on the SDK transport -- the SDK client runs in-process, so
    # there is no vendor Popen to register.  Detached cancel reaches an
    # in-process SDK run through the job's own pid (group signal +
    # ``cancel_check``/transport.Cancelled), exactly like every other
    # in-process phase; only headless Popen transports register trees.
    if transport_name in ("sdk", "auto"):
        sdk_result = _sdk_execution(cfg, workspace, task, limit, progress_cb,
                                    label, policy, session_id, started,
                                    output_slack, cancel_check=cancel_check,
                                    live_usage_cb=live_usage_cb,
                                    dsh_bin=dsh_bin, model_spec=model_spec,
                                    patch=patch, proc_cb=proc_cb)
        if "_sdk_unavailable" not in sdk_result:
            sdk_result["sandbox"] = policy
            return sdk_result
        sdk_fallback = sdk_result.get("_sdk_unavailable")
        if progress_cb:
            try:
                progress_cb("%s: SDK unavailable (%s); falling back to headless"
                            % (label, sdk_fallback))
            except Exception:
                pass
    # DSH 0.2.1-rc.5's headless app accepts only --json and --session-id.
    # Permission is selected through the documented DSH_PERMISSION_MODE
    # deployment override; --permission-mode/--approval-policy/--add-dir are
    # rejected by its argument parser.
    cmd = [str(dsh), "--profile", "headless"]
    if patch:
        cmd += ["--patch", str(patch)]
    cmd += ["--json"]
    if session_id:
        cmd += ["--session-id", str(session_id)]
    cmd.append(task)
    env = _child_env(cfg, policy, model_spec)
    # Chrome/macOS resolve temporary directories through TMPDIR.  Inside the
    # Harness sandbox the system temp area is not writable, which is what made
    # headless Chrome fail in a live first-wave run.  Give the whole
    # process tree a fresh workspace-local temp dir; HOME is deliberately left
    # alone because dsh needs ~/.dsh for its profile.
    tmpdir = None
    try:
        tmpdir = tempfile.mkdtemp(prefix=".dsh-tmp-", dir=str(workspace))
    except Exception:
        tmpdir = None
    if tmpdir:
        env["TMPDIR"] = tmpdir
        env["TMP"] = tmpdir
        env["TEMP"] = tmpdir
    # A read-only reviewer gets a private DSH home outside the builder-writable
    # workspace, so a denied write can never touch the operator's profiles or
    # credentials. Builder/revision sessions keep the real home so their
    # session history stays resumable across runs.
    reviewer_home = _reviewer_home(cfg, workspace, policy, label)
    if reviewer_home is not None:
        env["DSH_HOME"] = str(reviewer_home)
    extra_writes = [str(reviewer_home)] if reviewer_home else []
    if add_dirs:
        # Not a DSH flag: extra roots cannot be granted to the headless
        # profile. Record the limitation instead of passing an unsupported
        # option that would abort every run.
        sandbox_meta_extra = {"add_dirs_unsupported": list(add_dirs)}
    else:
        sandbox_meta_extra = {}
    cmd, sandbox_meta = safety.wrap_command(cmd, policy, workspace, tmpdir,
                                            extra_writes=extra_writes,
                                            dsh_home=(str(reviewer_home)
                                                      if reviewer_home else None))
    sandbox_meta.update(sandbox_meta_extra)
    if sandbox_meta.get("blocked"):
        return _sandbox_blocked_execution(policy, sandbox_meta, started)
    tools, events, final, errors = {}, 0, None, []
    stderr_text = ""
    stall_limit = _stall_seconds(cfg)
    stall_cap = _stall_max_seconds(cfg, label)
    stall_hard_cap = _stall_hard_max_for_limit(
        cfg, limit, stall_cap, whole_job_limit)
    errfile = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(cmd, cwd=str(workspace), env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=errfile, text=False,
                                bufsize=0, **platforms.popen_kwargs())
        # Capture the process group once, while the leader is guaranteed alive.
        # Every later stop reuses this pgid: deriving it from a dead pid is how
        # an inherited-stdout grandchild used to survive SIGTERM/SIGKILL.
        # Windows has no pgid; platforms.terminate_tree(pid) uses taskkill /T.
        child_pgid = _process_group(proc)
        process_state = {"pgid": child_pgid, "terminated": False,
                         "force_killed": False, "stream_abandoned": False}
        # The pump is the sole owner of stdout on every platform.  Detach the
        # Popen handle so __del__ cannot close the read end either.
        pump = _StdoutPump(proc.stdout)
        proc.stdout = None
        try:
            from . import jobs
            jobs.set_child_pid(proc.pid)
        except Exception:
            pass
        if proc_cb is not None:
            # I.4: hand the live Popen to the caller (VendorProcessRegistry)
            # so cancel_all can tree-kill it.
            try:
                proc_cb(proc)
            except Exception:
                pass
    except Exception as exc:
        try:
            errfile.close()
        except Exception:
            pass
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
        return {"status": "error", "error": "Could not start Harness: %s" % exc,
                "answer": None, "seconds": round(time.time() - started, 1),
                "tools_used": {}, "events": 0, "output_files": [], "exit_code": None,
                "stderr_tail": "", "session_logs": [], "estimated_cost_usd": None,
                "cost_source": "unknown", "usage_unknown_reason": str(exc),
                "tokens_in": None, "cache_read_tokens": None, "tokens_out": None,
                "stalled": False, "stalled_step": None, "stall_elapsed": None,
                "stall_seconds": stall_limit, "stall_max_seconds": stall_cap,
                "stall_cap_hard_max_seconds": stall_hard_cap,
                "stall_cap_hit": False, "timed_out": False,
                "stop_reason": "launch_error", "child_progress_events": 0,
                "child_sessions_active": 0}
    session_ids = set()
    main_session_id = {"value": None}
    stop = {"reason": None}
    stop_lock = threading.Lock()
    stall_state = {}
    watch = _StallWatch(
        stall_limit, clock=clock, max_seconds=stall_cap,
        grace_seconds=_cap_grace(cfg),
        extension_seconds=_cap_extension(cfg),
        hard_max_seconds=stall_hard_cap)
    activity = (progress.ChildActivity(cfg.dsh_sessions_dir, workspace, since=started)
                if getattr(cfg, "child_progress", False) else None)
    child_state = {"events": 0, "active": 0}
    workspace_state = {"events": 0, "last_scan": 0.0, "signature": None}
    loop_guard = _make_loop_guard(cfg, label, clock=clock)
    loop_actions = []
    loop_poll = {"last": None}
    try:
        loop_poll_seconds = max(
            0.0, float(getattr(cfg, "loop_guard_poll_seconds", 5.0) or 0.0))
    except (TypeError, ValueError):
        loop_poll_seconds = 5.0
    monitor_stop = threading.Event()

    def _request_stop(reason):
        with stop_lock:
            if stop["reason"] is not None:
                return False
            stop["reason"] = reason
            return True

    def _loop_guard_poll():
        if loop_guard is None or stop["reason"] is not None:
            return
        now = (clock or time.monotonic)()
        if (loop_poll["last"] is not None
                and now - loop_poll["last"] < loop_poll_seconds):
            return
        loop_poll["last"] = now
        entry = _apply_loop_guard_action(
            loop_guard, workspace, label, _request_stop, progress_cb,
            loop_actions, started,
            confirm=lambda action: _confirm_loop_signal(cfg, action))
        if entry and entry.get("action") in ("nudge", "replan", "stop"):
            try:
                _terminate_process(proc, pgid=child_pgid, state=process_state)
            except Exception:
                pass

    def _timeout():
        # Do not label a process that already exited on its own.
        if proc.poll() is not None:
            return
        if _request_stop("timeout"):
            _terminate_process(proc, pgid=child_pgid, state=process_state)

    def _watch_stall():
        while not monitor_stop.wait(STALL_POLL_SECONDS):
            if stop["reason"] is not None:
                return
            if proc.poll() is not None:
                return
            if cancel_check is not None:
                try:
                    cancelled = bool(cancel_check())
                except Exception:
                    cancelled = False
                if cancelled:
                    if _request_stop("cancelled"):
                        if progress_cb:
                            try:
                                progress_cb("%s: cancelled; stopping" % label)
                            except Exception:
                                pass
                        _terminate_process(proc, pgid=child_pgid, state=process_state)
                    return
            # The parent emits nothing while workflow's parallel() barrier is
            # open.  A growing child session log is real progress, so refresh
            # the watch instead of declaring a stall on a healthy wave.
            if activity is not None:
                update = activity.scan()
                # Keep the last observed count fresh even when nothing grew, so
                # the run record does not overstate children active at the end.
                child_state["active"] = update["active"]
                if update["changed"]:
                    child_state["events"] += 1
                    watch.touch("child", "child session activity (%d active)" % update["active"])
                    if progress_cb:
                        try:
                            progress_cb("%s: child activity, %d session(s) active" % (
                                label, update["active"]))
                        except Exception:
                            pass
            if getattr(cfg, "workspace_progress", True):
                now = time.monotonic()
                if now - workspace_state["last_scan"] >= 5.0:
                    workspace_state["last_scan"] = now
                    signature = _workspace_signature(workspace)
                    previous = workspace_state["signature"]
                    if previous is not None and signature != previous:
                        workspace_state["events"] += 1
                        watch.touch("workspace", "workspace file activity")
                        if progress_cb and workspace_state["events"] <= 12:
                            try:
                                progress_cb("%s: workspace files changed; still working"
                                            % label)
                            except Exception:
                                pass
                    workspace_state["signature"] = signature
                    if loop_guard is not None:
                        try:
                            loop_guard.note_workspace(signature)
                        except Exception:
                            pass
            _loop_guard_poll()
            if not watch.poll():
                continue
            stalled_by_cap = watch.cap_hit()
            stall_state.update(
                stalled=True,
                step=("%s: absolute watchdog cap reached (last event: %s at %ss)" % (
                    label, watch.detail(), watch.last_at())
                      if stalled_by_cap else
                      "%s: last event was %s at %ss" % (
                          label, watch.detail(), watch.last_at())),
                elapsed=watch.elapsed(),
                cap_hit=stalled_by_cap,
                cap_extensions=watch.cap_extensions(),
                error=watch.error(label, child_state.get("events", 0)
                                  + workspace_state.get("events", 0)),
            )
            if not _request_stop("stalled"):
                # The max_seconds timer won; this is not a stall.
                stall_state.clear()
                return
            if progress_cb:
                try:
                    progress_cb("%s: STALLED - %s; stopping" % (
                        label,
                        "absolute watchdog cap %.0f s reached" % stall_cap
                        if stalled_by_cap else
                        "no event for %.0f s (last: %s)" % (
                            watch.elapsed() or 0, watch.detail())))
                except Exception:
                    pass
            _terminate_process(proc, pgid=child_pgid, state=process_state)
            return

    timer = threading.Timer(limit, _timeout) if limit else None
    if timer:
        timer.daemon = True
        timer.start()
    monitor = threading.Thread(target=_watch_stall, daemon=True) if watch.enabled else None
    if monitor:
        monitor.start()

    # The daemon pump with a short read timeout lets the loop check the stop
    # reason even when a Harness grandchild inherits stdout and keeps the pipe
    # open after the direct child is killed. Read raw bytes and split JSONL
    # ourselves: a buffered TextIOWrapper misses lines it already read ahead.
    # stderr goes to a temp file, not a pipe, so it can never block a thread.
    line_buffer = b""

    def _handle_line(raw):
        nonlocal events, final
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except Exception:
            return
        events += 1
        parsed = parse_event(event)
        if loop_guard is not None:
            try:
                loop_guard.observe_event(event, parsed=parsed)
            except Exception:
                pass
        if not parsed:
            return
        # P2-3: live cost enforcement is claimed only when the child actually
        # emits a priced usage event. The callback is consulted at this event
        # boundary; a truthy reason stops the process group. With no usage
        # event the run relies on reserve-at-admission / settle-at-exit.
        if live_usage_cb is not None:
            try:
                live_reason = live_usage_cb(event, parsed)
            except Exception:
                live_reason = None
            if live_reason:
                if _request_stop(str(live_reason)):
                    _terminate_process(proc, pgid=child_pgid, state=process_state)
                return
        if parsed["kind"] == "tool":
            tools[parsed["name"]] = tools.get(parsed["name"], 0) + 1
            watch.touch("tool", "tool %r (%d tool call(s))" % (
                parsed["name"], sum(tools.values())))
            if progress_cb:
                progress_cb("%s: %d tool call(s), last: %s, %d s" % (
                    label, sum(tools.values()), parsed["name"],
                    round(time.time() - started)))
        elif parsed["kind"] == "final":
            final = parsed["text"]
            watch.touch("final", "final answer")
        elif parsed["kind"] == "error":
            # Error spam must not mask a hung process: do not reset here.
            errors.append(parsed["message"])
        elif parsed["kind"] == "assistant":
            watch.touch("assistant", "assistant message")
            if parsed["text"]:
                final = parsed["text"] if final is None else final
                # The reviewer's structured checkpoints arrive as assistant
                # text.  Forward only those marker lines (not ordinary prose)
                # so the phase callback can persist them without spamming the
                # human progress stream.
                if progress_cb:
                    for progress_line in parsed["text"].splitlines():
                        if progress_line.lstrip().startswith(
                                review_progress_mod.PROGRESS_PREFIX):
                            progress_cb(progress_line.strip())
        elif parsed["kind"] == "child":
            # Only this run's advertised children may count as progress.
            if activity is not None:
                activity.add_ids(parsed.get("ids"))
            watch.touch("child catalog", "child session catalog")
        elif parsed["kind"] == "session":
            watch.touch("session", "session %s" % (parsed.get("id") or "start"))
            if parsed.get("id"):
                session_ids.add(parsed["id"])
                if main_session_id["value"] is None:
                    # The parent's --json stream emits its own session first;
                    # child sessions do not forward session events here.  The
                    # exclusion is best-effort and degrades to parent-only
                    # (never to a false stall mask) if that changes.
                    main_session_id["value"] = parsed["id"]
                    if activity is not None:
                        activity.exclude_ids = {parsed["id"]}
        else:
            watch.touch("event", parsed.get("type") or "event")

    stream_abandoned = False
    stdout_eof = False
    stop_started_at = None
    stop_deadline = None
    stop_kill_deadline = None
    exit_deadline = None
    exit_kill_deadline = None
    group_gone_since = None

    def _group_gone():
        if child_pgid is None:
            # No process group to probe (Windows, or a POSIX capture
            # failure).  The direct child's exit says nothing about inherited
            # grandchildren, so treat the group as gone only at a real pipe
            # EOF.  If EOF never arrives, the bounded shutdown path below
            # abandons the stream and defers cleanup instead of closing the
            # read end or deleting directories a grandchild may still use.
            return pump.eof()
        return not _process_group_alive(child_pgid)

    def _force_kill_group():
        _terminate_process(proc, grace=0.0, pgid=child_pgid,
                           state=process_state)

    try:
        while True:
            # Reap an exited leader before probing the group: its zombie would
            # otherwise keep killpg(pgid, 0) successful forever.
            proc.poll()
            now = time.monotonic()
            reason_now = stop["reason"]
            if reason_now is not None:
                if stop_started_at is None:
                    stop_started_at = now
                    stop_deadline = now + STOP_DRAIN_HARD_SECONDS
                    # The timer/watchdog usually signals first; cover a stop
                    # reason that was only recorded by another path.
                    if not process_state.get("terminated"):
                        _signal_harness_group(proc, signal.SIGTERM,
                                              child_pgid)
                        process_state["terminated"] = True
                if stop_kill_deadline is not None and now >= stop_kill_deadline:
                    if _group_gone():
                        break
                    # The group would not die even after the final SIGKILL.
                    # Leave the read end to the daemon pump: closing it here
                    # is exactly the EPIPE this fix removes.
                    stream_abandoned = True
                    process_state["stream_abandoned"] = True
                    break
                if now >= stop_deadline and stop_kill_deadline is None:
                    # Last bound: force-kill anything left, then keep draining
                    # through one short final window before abandoning.
                    _force_kill_group()
                    stop_kill_deadline = now + POST_GROUP_DRAIN_SECONDS
            else:
                exited = proc.poll() is not None
                if exited:
                    if exit_deadline is None:
                        # The direct child is gone but a grandchild may still
                        # inherit stdout and flush one last event.  Keep
                        # draining while the inherited group is alive, but
                        # bound the wait: a silent or flooding grandchild must
                        # not pin the reader forever.
                        exit_deadline = now + EXIT_GROUP_DRAIN_SECONDS
                    if (exit_kill_deadline is not None
                            and now >= exit_kill_deadline):
                        if _group_gone():
                            break
                        stream_abandoned = True
                        process_state["stream_abandoned"] = True
                        break
                    if (now >= exit_deadline
                            and exit_kill_deadline is None):
                        if _group_gone():
                            break
                        # The group outlived the drain bound.  Terminate it
                        # (SIGTERM, then SIGKILL after the grace) so a 30 s or
                        # never-exit grandchild is actually reaped, then keep
                        # the pipe open through one short final window.
                        _terminate_process(
                            proc, grace=STOP_GRACE_SECONDS,
                            pgid=child_pgid, state=process_state)
                        exit_kill_deadline = (
                            time.monotonic() + POST_GROUP_DRAIN_SECONDS)
            group_gone = _group_gone()
            if group_gone:
                if group_gone_since is None:
                    group_gone_since = now
                elif now - group_gone_since >= POST_GROUP_DRAIN_SECONDS:
                    # EOF was not observed (an escaped writer may still hold
                    # the pipe) but the child's group is gone; stop reading.
                    break
            if reason_now is not None:
                timeout = STALL_POLL_SECONDS
            elif exit_deadline is not None:
                timeout = 0.1
            else:
                timeout = STALL_POLL_SECONDS
            if group_gone or stop_kill_deadline is not None:
                timeout = min(timeout, 0.05)
            elif exit_kill_deadline is not None:
                timeout = min(timeout, 0.05)
            chunk = pump.read(timeout)
            if chunk is None:
                continue
            if not chunk:
                stdout_eof = True
                break
            group_gone_since = None
            line_buffer += chunk
            while b"\n" in line_buffer:
                raw, line_buffer = line_buffer.split(b"\n", 1)
                _handle_line(raw)
        if line_buffer.strip():
            _handle_line(line_buffer)
    finally:
        monitor_stop.set()
        if timer:
            timer.cancel()
            # A fired timer may still be inside _terminate_process; joining
            # keeps its daemon thread from outliving this call.
            timer.join(timeout=STOP_GRACE_SECONDS + 0.5)
        if monitor:
            monitor.join(timeout=STOP_GRACE_SECONDS + STALL_POLL_SECONDS * 2)
        reason = stop["reason"]
        # A stop may race this waiter.  Give the group one final bounded
        # chance to disappear before touching anything it may still write.
        if not _group_gone():
            _terminate_process(proc, grace=0.0, pgid=child_pgid,
                               state=process_state)
            deadline = time.monotonic() + STOP_GRACE_SECONDS
            while not _group_gone() and time.monotonic() < deadline:
                time.sleep(0.05)
        cleanup_safe = _group_gone()
        if not cleanup_safe:
            stream_abandoned = True
            process_state["stream_abandoned"] = True
        # Reap the direct child, bounded; never wait on proc.stdout.
        try:
            code = proc.wait(timeout=STOP_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            _terminate_process(proc, grace=0.0, pgid=child_pgid,
                               state=process_state)
            try:
                code = proc.wait(timeout=1.0)
            except Exception:
                code = proc.poll()
        except Exception:
            code = proc.poll()
        if not cleanup_safe and _group_gone():
            cleanup_safe = True
        if cleanup_safe or stdout_eof:
            # The pump owns the stream on every platform: close() only asks
            # its daemon reader to stop.  It never closes the stream here.
            pump.close()
        # stderr is a regular temp file, separate from the child's inherited
        # fd.  Seek/read/close it unconditionally: reading while the group is
        # alive cannot block or deliver EPIPE, and an abandoned group must
        # still leave its failure text in the run record.
        try:
            errfile.seek(0)
            stderr_text = errfile.read().decode("utf-8", "replace")
        except Exception:
            stderr_text = ""
        finally:
            try:
                errfile.close()
            except Exception:
                pass
        # When the group could not be reaped, do not remove tmpdir or the
        # reviewer home: a live child may still be using them.  The daemon
        # pump keeps the stdout read end open so the late writer gets no
        # EPIPE.
        if reason and reason not in ("loop", "loop_nudge", "loop_stop") and code == 0 and final:
            # The process completed on its own at the same instant the timer
            # or watchdog fired; do not mislabel a normal completion.
            reason = None
            stop["reason"] = None
            stall_state.clear()
        if (reason and process_state.get("terminated")
                and not stream_abandoned):
            # Only a genuinely force-stopped child may print a closed-handle
            # teardown complaint.  The normal path must not rely on stripping
            # text to hide a real early close.
            stderr_text = _strip_shutdown_noise(stderr_text, reason)
        if reason == "timeout":
            errors.append("time limit reached")
        elif reason == "stalled":
            errors.append(stall_state.get("error") or watch.error(
                label, child_state.get("events", 0)))
    # Read usage before the private reviewer home is removed: its session
    # logs live under that DSH_HOME and are the only record of what the paid
    # reviewer consumed.
    # Refresh the child count now that the direct child is gone.  A nonzero
    # "active" count can simply mean a session file is recent; for a reviewer,
    # require actual post-exit growth before calling the phase in flight.  A
    # reviewer that exited while a background child session was still writing
    # has not finished and must not be recorded as a clean review.
    child_sessions_in_flight = False
    if activity is not None:
        try:
            activity.scan()
            if _phase_kind(label) == "reviewer":
                time.sleep(REVIEWER_ACTIVITY_SETTLE_SECONDS)
            final_activity = activity.scan()
            child_state["active"] = int(final_activity.get("active") or 0)
            child_sessions_in_flight = bool(final_activity.get("changed"))
        except Exception:
            pass
    reviewer_session_dirs = None
    if reviewer_home is not None:
        reviewer_sessions = Path(reviewer_home) / "sessions"
        if reviewer_sessions.is_dir():
            reviewer_session_dirs = [reviewer_sessions]
    reviewer_pricing = _phase_kind(label) == "reviewer"
    try:
        usage, session_logs, usage_reason = read_session_usage(
            cfg, workspace, started, session_ids=session_ids or None,
            exclude_paths=exclude_logs, session_dirs=reviewer_session_dirs,
            prices=(_reviewer_price_table(cfg) if reviewer_pricing
                    else _config_prices(cfg, "model_prices")),
            default_model=("unknown-reviewer-model" if reviewer_pricing
                           else "deepseek-flash"))
    except Exception as exc:
        usage, session_logs = None, []
        usage_reason = "session usage read failed: %s" % exc
    if tmpdir and cleanup_safe:
        # The process tree is gone; browser temp files must not pollute the
        # output scan or the next run's workspace.
        shutil.rmtree(tmpdir, ignore_errors=True)
    if reviewer_home is not None and cleanup_safe:
        # The private reviewer home is disposable: REVIEW.md is already
        # persisted in the workspace, and no builder/resume path reads it.
        # Remove it only after the whole child group is gone so a late session
        # logger never has its DSH_HOME pulled out from under it.
        shutil.rmtree(str(reviewer_home), ignore_errors=True)
    seconds = round(time.time() - started, 1)
    stalled = bool(stall_state.get("stalled")) or reason == "stalled"
    stalled_step = stall_state.get("step")
    stall_elapsed = stall_state.get("elapsed")
    if reason == "stalled":
        stalled_step = stalled_step or ("%s: no progress event" % label)
        stall_elapsed = watch.elapsed() if stall_elapsed is None else stall_elapsed
    if reason is None:
        stop_reason = "ok" if code == 0 and final else "error"
    else:
        # Public vocabulary matches the run field: "time_limit", not "timeout".
        stop_reason = "time_limit" if reason == "timeout" else reason

    try:
        # as_posix(): records and PLAN matching use POSIX relative paths on
        # every host; str(Path) would leak backslashes on Windows.
        outputs = sorted(
            path.relative_to(workspace).as_posix()
            for path in workspace.rglob("*")
            if path.is_file() and path.stat().st_mtime >= started - output_slack
            and not _noise_output(path.relative_to(workspace).as_posix())
        )[:100]
    except Exception:
        outputs = []

    result = {
        "status": "ok" if code == 0 and final and not stalled else "error",
        "answer": final,
        "exit_code": code,
        "error": "; ".join(errors) or (stderr_text[-1500:] if code else None),
        "tools_used": tools,
        "events": events,
        "output_files": outputs,
        "seconds": seconds,
        "stderr_tail": stderr_text[-3000:],
        "session_logs": session_logs,
        "tokens_in": None,
        "cache_read_tokens": None,
        "tokens_out": None,
        "total_tokens": None,
        "estimated_cost_usd": None,
        "cost_source": "unknown",
        "cost_known": False,
        "usage_unknown_reason": usage_reason,
        "models": None,
        "usage": None,
        "stalled": stalled,
        "stalled_step": stalled_step,
        "stall_elapsed": stall_elapsed,
        "stall_seconds": stall_limit,
        "stall_max_seconds": stall_cap,
        # The effective ceiling, not the configured one: an unlimited job
        # with no phase deadline must record None instead of the built-in
        # 7200 s cap the caller disabled.
        "stall_cap_hard_max_seconds": stall_hard_cap,
        "stall_cap_hit": bool(stall_state.get("cap_hit")),
        "stall_cap_extensions": int(watch.cap_extensions()),
        "stall_cap_grace_seconds": _cap_grace(cfg),
        "workspace_progress_events": int(workspace_state.get("events") or 0),
        "progress_sources": {
            "events": int(events),
            "child_sessions": int(child_state.get("events") or 0),
            "workspace_files": int(workspace_state.get("events") or 0),
        },
        "timed_out": reason == "timeout",
        "stop_reason": stop_reason,
        "child_progress_events": child_state["events"],
        "child_sessions_active": child_state["active"],
        "child_sessions_in_flight": child_sessions_in_flight,
        "tmpdir_isolated": bool(tmpdir),
        "reviewer_home_isolated": bool(reviewer_home),
        # True when the child's group outlived the shutdown bound: its stdout
        # read end was deliberately left to the daemon pump, and per-run
        # cleanup that a live process could still be using was deferred.
        "stream_abandoned": bool(stream_abandoned),
        "cleanup_deferred": bool(not cleanup_safe),
        "sandbox": policy,
        "os_sandbox": sandbox_meta,
        "os_sandbox_wrapped": bool(sandbox_meta.get("wrapped")),
        "transport": _record_transport(locals()),
        "transport_fallback_reason": sdk_fallback,
        "transport_session_id": main_session_id.get("value"),
    }
    if reason == "cancelled":
        result["error"] = "cancelled by client"
    if loop_guard is not None or loop_actions:
        try:
            guard_snapshot = (loop_guard.snapshot()
                              if loop_guard is not None else None)
        except Exception:
            guard_snapshot = None
        result["loop_guard"] = {
            "enabled": loop_guard is not None,
            "label": str(label),
            "snapshot": guard_snapshot,
            "actions": list(loop_actions),
            "workspace_signature": workspace_state.get("signature"),
        }
        if stop_reason == "loop":
            result["status"] = "error"
            result["error"] = "loop guard requested a re-plan"
        elif stop_reason == "loop_nudge":
            result["status"] = "error"
            result["error"] = "loop guard requested a nudged restart"
        elif stop_reason == "loop_stop":
            result["status"] = "stopped"
            result["error"] = "loop guard stopped the phase; review skipped"
    if usage:
        result.update(
            tokens_in=usage["input_tokens"],
            cache_read_tokens=usage["cache_read_tokens"],
            tokens_out=usage["output_tokens"],
            total_tokens=usage.get("total_tokens"),
            usage=usage,
            estimated_cost_usd=usage.get("estimated_cost_usd"),
            priced_cost_subtotal_usd=usage.get("priced_cost_subtotal_usd"),
            cost_source="session_logs",
            cost_known=bool(usage.get("cost_known")),
            models=usage.get("models"),
            usage_unknown_reason=usage_reason,
        )
    if session_logs:
        result["session_logs"] = [str(path) for path in session_logs]
    return result


NO_BALANCE_MESSAGE = ("DeepSeek account balance is empty: top up at "
                      "platform.deepseek.com, then run the task again.")


def _mimo_module():
    """Return the MiMo worker adapter (3.15), or None when it is absent.

    Imported lazily so the dsh path stays byte-identical and the harness
    stays importable while the parallel 3.15 modules land.
    """
    try:
        from . import mimo_worker
        return mimo_worker
    except Exception:
        return None


def _is_mimo_bin(value):
    """True for a ``mimo``-named binary/wrapper (any platform suffix)."""
    name = os.path.basename(str(value or "").strip()).lower()
    if not name:
        return False
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return stem == "mimo"


def _muse_module():
    """Return the Muse worker adapter (3.15.1 L), or None when absent.

    Imported lazily so the dsh path stays byte-identical and the harness
    stays importable while the parallel 3.15 modules land.
    """
    try:
        from . import muse_worker
        return muse_worker
    except Exception:
        return None


def _is_muse_bin(value):
    """True for a ``muse``-named binary/wrapper (any platform suffix)."""
    name = os.path.basename(str(value or "").strip()).lower()
    if not name:
        return False
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return stem == "muse"


def _codex_module():
    """Return the Codex worker adapter (3.15.1 M), or None when absent.

    Imported lazily so the dsh path stays byte-identical and the harness
    stays importable while the parallel 3.15 modules land.
    """
    try:
        from . import codex_worker
        return codex_worker
    except Exception:
        return None


def _is_codex_bin(value):
    """True for a ``codex``-named binary/wrapper (any platform suffix)."""
    name = os.path.basename(str(value or "").strip()).lower()
    if not name:
        return False
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return stem == "codex"


def _cfg_value(cfg, key, default=""):
    """Read one config value from a dict-like cfg or an attribute object."""
    if cfg is None:
        return default
    try:
        if hasattr(cfg, "get"):
            try:
                value = cfg.get(key, default)
            except TypeError:
                value = cfg.get(key)
        else:
            value = getattr(cfg, key, default)
    except Exception:
        return default
    return default if value is None else value


def _spec_field(target, name):
    if isinstance(target, dict):
        return str(target.get(name) or "")
    return str(getattr(target, name, "") or "")


def _target_names_other_executor(target, self_name):
    """True when *target* explicitly selects dsh or another worker vendor.

    An explicit dsh target names the ``deepseek``/``dsh``/``harness``
    provider, vendor or model family; an explicit worker target matches
    that worker's ``is_*_target`` predicate.  Anything else (None
    fields, unclaimed names) returns False so the legacy binary-name
    fallback still applies to target-less reviewer candidates.
    Never raises.
    """
    try:
        provider = _spec_field(target, "provider")
        model = _spec_field(target, "model")
        vendor = _spec_field(target, "vendor")
    except Exception:
        return False
    if str(self_name or "").lower() != "mimo":
        try:
            if _mimo_module().is_mimo_target(
                    provider=provider, model=model, vendor=vendor):
                return True
        except Exception:
            pass
    if str(self_name or "").lower() != "muse":
        try:
            if _muse_module().is_muse_target(
                    provider=provider, model=model, vendor=vendor):
                return True
        except Exception:
            pass
    if str(self_name or "").lower() != "codex":
        try:
            if _codex_module().is_codex_target(
                    provider=provider, model=model, vendor=vendor):
                return True
        except Exception:
            pass
    for value in (provider, model, vendor):
        low = str(value or "").strip().lower()
        if not low:
            continue
        if low in ("dsh", "harness", "deepseek", "deepseek-official",
                   "deepseek-chat", "deepseek-reasoner"):
            return True
        if "deepseek" in low and "muse" not in low and "mimo" not in low:
            return True
    return False


def _is_mimo_execution(cfg, target=None, dsh_bin=None):
    """True when this phase must run through the MiMo worker adapter.

    A phase is MiMo when the effective target resolves to the MiMo vendor
    via ``mimo_worker.is_mimo_target`` (provider/model/vendor aliases, so an
    explicit provider ``mimo`` counts), or when the effective ``dsh_bin`` is
    a ``mimo``-named wrapper (``mimo``, ``mimo.exe``, ``mimo.cmd``, ...)
    that reviewer/backup candidates use to carry their own MiMo binary.
    """
    worker = _mimo_module()
    if worker is None:
        return False
    if target is not None:
        try:
            if worker.is_mimo_target(
                    provider=_spec_field(target, "provider"),
                    model=_spec_field(target, "model"),
                    vendor=_spec_field(target, "vendor")):
                return True
        except Exception:
            pass
        # An explicit target naming another executor decides: a
        # worker-named binary (a dsh wrapper, a probe default) must not
        # reroute an entry the caller already pinned to dsh or to a
        # different worker.  The basename fallback below only applies
        # when no explicit target selects an executor.
        try:
            if _target_names_other_executor(target, "mimo"):
                return False
        except Exception:
            pass
    effective = str(dsh_bin or "").strip()
    if not effective:
        try:
            effective = str(cfg.get("dsh_bin") or "").strip()
        except Exception:
            effective = str(getattr(cfg, "dsh_bin", "") or "").strip()
    return _is_mimo_bin(effective)


def _is_muse_execution(cfg, target=None, dsh_bin=None):
    """True when this phase must run through the Muse worker adapter.

    A phase is Muse when the effective target resolves to the Muse vendor
    via ``muse_worker.is_muse_target`` (provider/model/vendor aliases, so an
    explicit provider ``muse`` counts), or when the effective ``dsh_bin`` is
    a ``muse``-named wrapper that reviewer/backup candidates use to carry
    their own binary.
    """
    worker = _muse_module()
    if worker is None:
        return False
    if target is not None:
        try:
            if worker.is_muse_target(
                    provider=_spec_field(target, "provider"),
                    model=_spec_field(target, "model"),
                    vendor=_spec_field(target, "vendor")):
                return True
        except Exception:
            pass
        # An explicit target naming another executor decides: a
        # worker-named binary (a dsh wrapper, a probe default) must not
        # reroute an entry the caller already pinned to dsh or to a
        # different worker.  The basename fallback below only applies
        # when no explicit target selects an executor.
        try:
            if _target_names_other_executor(target, "muse"):
                return False
        except Exception:
            pass
    effective = str(dsh_bin or "").strip()
    if not effective:
        try:
            effective = str(cfg.get("dsh_bin") or "").strip()
        except Exception:
            effective = str(getattr(cfg, "dsh_bin", "") or "").strip()
    return _is_muse_bin(effective)


def _is_codex_execution(cfg, target=None, dsh_bin=None):
    """True when this phase must run through the Codex worker adapter.

    A phase is Codex when the effective target resolves to the Codex vendor
    via ``codex_worker.is_codex_target`` (provider/model/vendor aliases, so an
    explicit provider ``codex`` counts), or when the effective ``dsh_bin`` is
    a ``codex``-named wrapper that reviewer/backup candidates use to carry
    their own binary.
    """
    worker = _codex_module()
    if worker is None:
        return False
    if target is not None:
        try:
            if worker.is_codex_target(
                    provider=_spec_field(target, "provider"),
                    model=_spec_field(target, "model"),
                    vendor=_spec_field(target, "vendor")):
                return True
        except Exception:
            pass
        # An explicit target naming another executor decides: a
        # worker-named binary (a dsh wrapper, a probe default) must not
        # reroute an entry the caller already pinned to dsh or to a
        # different worker.  The basename fallback below only applies
        # when no explicit target selects an executor.
        try:
            if _target_names_other_executor(target, "codex"):
                return False
        except Exception:
            pass
    effective = str(dsh_bin or "").strip()
    if not effective:
        try:
            effective = str(cfg.get("dsh_bin") or "").strip()
        except Exception:
            effective = str(getattr(cfg, "dsh_bin", "") or "").strip()
    return _is_codex_bin(effective)


def _qualified_mimo_model(model, provider):
    if model and "/" not in model and provider:
        return "%s/%s" % (provider, model)
    return model


def _execute_mimo_target(cfg, workspace, task, target=None, limit=None,
                         progress_cb=None, label="builder", policy=None,
                         session_id=None, cancel_check=None,
                         live_usage_cb=None, dsh_bin=None, role=None,
                         whole_job_limit=_WHOLE_JOB_LIMIT_UNSET,
                         mimo_variant=None, proc_cb=None):
    """Run one phase through ``mimo_worker.execute`` (no model overlay).

    The result is post-processed exactly like the dsh path (role,
    model_spec/provider/vendor); an adapter exception returns the same
    error-dict shape ``_execute_once`` already returns.
    """
    started = time.time()
    if proc_cb is None:
        proc_cb = jobs.register_child_process
    try:
        worker = _mimo_module()
        if worker is None:
            raise RuntimeError("mimo_worker adapter is unavailable")
        if policy is None:
            policy = safety.resolve(
                {}, cfg, reviewer=str(label).startswith("reviewer"))
        sandbox = (policy.get("sandbox") if isinstance(policy, dict)
                   else policy if isinstance(policy, str) else None)
        model = _qualified_mimo_model(_spec_field(target, "model") or None,
                                      _spec_field(target, "provider"))
        timeout = limit
        if timeout is None and whole_job_limit is not _WHOLE_JOB_LIMIT_UNSET:
            timeout = whole_job_limit
        # The caller's dsh_bin, when set, is this phase's worker binary (a
        # MiMo reviewer candidate carries its own).  A mimo-named cfg.dsh_bin
        # is the MiMo wrapper itself; otherwise cfg.mimo_bin (MIMO_BIN).
        mimo_bin = str(dsh_bin or "").strip() or None
        if mimo_bin is not None and not _is_mimo_bin(mimo_bin):
            # A dsh binary can never be a MiMo worker binary (reviewer
            # candidates carry cfg.dsh_bin by default): ignore it and
            # fall through to cfg.mimo_bin.
            mimo_bin = None
        if mimo_bin is None:
            wrapper = ""
            try:
                wrapper = str(cfg.get("dsh_bin") or "").strip()
            except Exception:
                wrapper = str(getattr(cfg, "dsh_bin", "") or "").strip()
            if _is_mimo_bin(wrapper):
                mimo_bin = wrapper
            else:
                try:
                    mimo_bin = str(cfg.get("mimo_bin") or "").strip() or None
                except Exception:
                    mimo_bin = None
        # proc_cb (I.4 registry hook) is forwarded only when the adapter
        # accepts it; mimo_worker.execute grows the parameter independently.
        exec_extra = {}
        if proc_cb is not None:
            try:
                import inspect as _inspect
                if "proc_cb" in _inspect.signature(worker.execute).parameters:
                    exec_extra["proc_cb"] = proc_cb
            except Exception:
                pass
        result = worker.execute(
            cfg, workspace, task,
            model=model, variant=mimo_variant or None, session_id=session_id,
            label=str(label), progress_cb=progress_cb,
            sandbox=sandbox or "workspace-write",
            cancel_check=cancel_check, timeout=timeout,
            mimo_bin=mimo_bin, live_usage_cb=live_usage_cb, **exec_extra)
        if isinstance(result, dict):
            result["role"] = str(role or label)
            # The dsh path reports ``models`` as a per-model token dict;
            # mimo_worker names models in a list.  Normalise to the dsh shape
            # so _sum_executions/_review_round_usage/model_usage consume both
            # transports identically.
            for holder in (result, result.get("usage") or {}):
                names = holder.get("models")
                if isinstance(names, str):
                    names = [names]
                if isinstance(names, (list, tuple)):
                    entries = {}
                    for name in names:
                        if not name:
                            continue
                        first = not entries
                        entries[str(name)] = {
                            "input": (result.get("tokens_in") or 0)
                            if first else 0,
                            "cache_read": (result.get("cache_read_tokens") or 0)
                            if first else 0,
                            "output": (result.get("tokens_out") or 0)
                            if first else 0}
                    holder["models"] = entries
            if target is not None:
                try:
                    result["model_spec"] = target.as_dict()
                    result["provider"] = target.provider
                    result["vendor"] = target.vendor
                except Exception:
                    pass
        return result
    except Exception as exc:
        return {
            "status": "error", "answer": None, "exit_code": None,
            "error": api.redact_secrets("mimo execution failed: %s" % (exc,)),
            "tools_used": {}, "events": 0, "output_files": [],
            "seconds": round(time.time() - started, 1),
            "stderr_tail": "", "session_logs": [],
            "tokens_in": None, "cache_read_tokens": None, "tokens_out": None,
            "total_tokens": None, "estimated_cost_usd": None,
            "cost_source": "unknown", "cost_known": False,
            "models": [getattr(target, "model", None)] if target else None,
            "stalled": False, "timed_out": False, "stop_reason": "error",
            "transport": "mimo", "role": str(role or label),
        }


def _execute_muse_target(cfg, workspace, task, target=None, limit=None,
                         progress_cb=None, label="builder", policy=None,
                         session_id=None, cancel_check=None,
                         live_usage_cb=None, dsh_bin=None, role=None,
                         whole_job_limit=_WHOLE_JOB_LIMIT_UNSET,
                         proc_cb=None, contributor_ok=None):
    """Run one phase through ``muse_worker.execute`` (no model overlay).

    The result is post-processed exactly like the dsh path (role,
    model_spec/provider/vendor); an adapter exception returns the same
    error-dict shape ``_execute_once`` already returns.

    The connector-resolved sandbox *policy* is enforced, not discarded:
    a read-only policy pins ``disable_write``/``disable_shell`` and drops
    ``--trust-workspace`` (the narrowest wins; the worker treats them as
    floors the builder role cannot lift).  ``contributor_ok`` carries the
    once-per-job consent for ``-contributor`` models (``None`` means the
    worker falls back to config); every Muse execution — builder, crew,
    reviewer, rescue, revision, probes — refuses contributor models
    without it.
    """
    started = time.time()
    if proc_cb is None:
        proc_cb = jobs.register_child_process
    try:
        worker = _muse_module()
        if worker is None:
            raise RuntimeError("muse_worker adapter is unavailable")
        if policy is None:
            policy = safety.resolve(
                {}, cfg, reviewer=str(label).startswith("reviewer"))
        sandbox = (policy.get("sandbox") if isinstance(policy, dict)
                   else policy if isinstance(policy, str) else None)
        read_only = str(sandbox or "").strip().lower() == "read-only"
        timeout = limit
        if timeout is None and whole_job_limit is not _WHOLE_JOB_LIMIT_UNSET:
            timeout = whole_job_limit
        # The caller's dsh_bin, when set, is this phase's worker binary (a
        # Muse reviewer candidate carries its own).  A muse-named cfg.dsh_bin
        # is the Muse wrapper itself; otherwise cfg.muse_bin (MUSE_BIN).
        muse_bin = str(dsh_bin or "").strip() or None
        if muse_bin is not None and not _is_muse_bin(muse_bin):
            # A dsh binary can never be a Muse worker binary (reviewer
            # candidates carry cfg.dsh_bin by default): ignore it and
            # fall through to cfg.muse_bin.
            muse_bin = None
        if muse_bin is None:
            wrapper = ""
            try:
                wrapper = str(cfg.get("dsh_bin") or "").strip()
            except Exception:
                wrapper = str(getattr(cfg, "dsh_bin", "") or "").strip()
            if _is_muse_bin(wrapper):
                muse_bin = wrapper
            else:
                try:
                    muse_bin = str(cfg.get("muse_bin") or "").strip() or None
                except Exception:
                    muse_bin = None
        exec_extra = {}
        if proc_cb is not None:
            try:
                import inspect as _inspect
                if "proc_cb" in _inspect.signature(worker.execute).parameters:
                    exec_extra["proc_cb"] = proc_cb
            except Exception:
                pass
        muse_exec_extra = {}
        if read_only:
            muse_exec_extra["disable_write"] = True
            muse_exec_extra["disable_shell"] = True
            muse_exec_extra["trust_workspace"] = False
        if contributor_ok is not None:
            muse_exec_extra["contributor_ok"] = contributor_ok
        result = worker.execute(
            cfg, workspace, task,
            model=_spec_field(target, "model") or None,
            role=str(role or label), session_id=session_id,
            progress_cb=progress_cb, cancel_check=cancel_check,
            timeout=timeout, muse_bin=muse_bin,
            live_usage_cb=live_usage_cb, **muse_exec_extra,
            **exec_extra)
        if isinstance(result, dict):
            result["role"] = str(role or label)
            # The dsh path reports ``models`` as a per-model token dict;
            # muse_worker names models in a list.  Normalise to the dsh shape
            # so _sum_executions/_review_round_usage/model_usage consume both
            # transports identically.
            for holder in (result, result.get("usage") or {}):
                names = holder.get("models")
                if isinstance(names, str):
                    names = [names]
                if isinstance(names, (list, tuple)):
                    entries = {}
                    for name in names:
                        if not name:
                            continue
                        first = not entries
                        entries[str(name)] = {
                            "input": (result.get("tokens_in") or 0)
                            if first else 0,
                            "cache_read": (result.get("cache_read_tokens") or 0)
                            if first else 0,
                            "output": (result.get("tokens_out") or 0)
                            if first else 0}
                    holder["models"] = entries
            if target is not None:
                try:
                    result["model_spec"] = target.as_dict()
                    result["provider"] = target.provider
                    result["vendor"] = target.vendor
                except Exception:
                    pass
        return result
    except Exception as exc:
        return {
            "status": "error", "answer": None, "exit_code": None,
            "error": api.redact_secrets("muse execution failed: %s" % (exc,)),
            "tools_used": {}, "events": 0, "output_files": [],
            "seconds": round(time.time() - started, 1),
            "stderr_tail": "", "session_logs": [],
            "tokens_in": None, "cache_read_tokens": None, "tokens_out": None,
            "total_tokens": None, "estimated_cost_usd": None,
            "cost_source": "unknown", "cost_known": False,
            "models": [getattr(target, "model", None)] if target else None,
            "stalled": False, "timed_out": False, "stop_reason": "error",
            "transport": "muse", "role": str(role or label),
        }


def _execute_codex_target(cfg, workspace, task, target=None, limit=None,
                          progress_cb=None, label="builder", policy=None,
                          session_id=None, cancel_check=None,
                          live_usage_cb=None, dsh_bin=None, role=None,
                          whole_job_limit=_WHOLE_JOB_LIMIT_UNSET,
                          proc_cb=None):
    """Run one phase through ``codex_worker.execute`` (no model overlay).

    The result is post-processed exactly like the dsh path (role,
    model_spec/provider/vendor); an adapter exception returns the same
    error-dict shape ``_execute_once`` already returns.
    """
    started = time.time()
    if proc_cb is None:
        proc_cb = jobs.register_child_process
    try:
        worker = _codex_module()
        if worker is None:
            raise RuntimeError("codex_worker adapter is unavailable")
        if policy is None:
            policy = safety.resolve(
                {}, cfg, reviewer=str(label).startswith("reviewer"))
        timeout = limit
        if timeout is None and whole_job_limit is not _WHOLE_JOB_LIMIT_UNSET:
            timeout = whole_job_limit
        # The caller's dsh_bin, when set, is this phase's worker binary (a
        # Codex reviewer candidate carries its own).  A codex-named cfg.dsh_bin
        # is the Codex wrapper itself; otherwise cfg.codex_bin (CODEX_BIN).
        codex_bin = str(dsh_bin or "").strip() or None
        if codex_bin is not None and not _is_codex_bin(codex_bin):
            # A dsh binary can never be a Codex worker binary (reviewer
            # candidates carry cfg.dsh_bin by default): ignore it and
            # fall through to cfg.codex_bin.
            codex_bin = None
        if codex_bin is None:
            wrapper = ""
            try:
                wrapper = str(cfg.get("dsh_bin") or "").strip()
            except Exception:
                wrapper = str(getattr(cfg, "dsh_bin", "") or "").strip()
            if _is_codex_bin(wrapper):
                codex_bin = wrapper
            else:
                try:
                    codex_bin = str(cfg.get("codex_bin") or "").strip() or None
                except Exception:
                    codex_bin = None
        exec_extra = {}
        if proc_cb is not None:
            try:
                import inspect as _inspect
                if "proc_cb" in _inspect.signature(worker.execute).parameters:
                    exec_extra["proc_cb"] = proc_cb
            except Exception:
                pass
        result = worker.execute(
            cfg, workspace, task,
            model=_spec_field(target, "model") or None,
            role=str(role or label), session_id=session_id,
            progress_cb=progress_cb, cancel_check=cancel_check,
            timeout=timeout, codex_bin=codex_bin, requested_sandbox=policy.get("sandbox"),
            live_usage_cb=live_usage_cb, **exec_extra)
        if isinstance(result, dict):
            result["role"] = str(role or label)
            # The dsh path reports ``models`` as a per-model token dict;
            # codex_worker names models in a list.  Normalise to the dsh shape
            # so _sum_executions/_review_round_usage/model_usage consume both
            # transports identically.
            for holder in (result, result.get("usage") or {}):
                names = holder.get("models")
                if isinstance(names, str):
                    names = [names]
                if isinstance(names, (list, tuple)):
                    entries = {}
                    for name in names:
                        if not name:
                            continue
                        first = not entries
                        entries[str(name)] = {
                            "input": (result.get("tokens_in") or 0)
                            if first else 0,
                            "cache_read": (result.get("cache_read_tokens") or 0)
                            if first else 0,
                            "output": (result.get("tokens_out") or 0)
                            if first else 0}
                    holder["models"] = entries
            if target is not None:
                try:
                    result["model_spec"] = target.as_dict()
                    result["provider"] = target.provider
                    result["vendor"] = target.vendor
                except Exception:
                    pass
        return result
    except Exception as exc:
        return {
            "status": "error", "answer": None, "exit_code": None,
            "error": api.redact_secrets("codex execution failed: %s" % (exc,)),
            "tools_used": {}, "events": 0, "output_files": [],
            "seconds": round(time.time() - started, 1),
            "stderr_tail": "", "session_logs": [],
            "tokens_in": None, "cache_read_tokens": None, "tokens_out": None,
            "total_tokens": None, "estimated_cost_usd": None,
            "cost_source": "unknown", "cost_known": False,
            "models": [getattr(target, "model", None)] if target else None,
            "stalled": False, "timed_out": False, "stop_reason": "error",
            "transport": "codex", "role": str(role or label),
        }


def _execute_once(cfg, workspace, task, limit=None, progress_cb=None, label="builder",
                  exclude_logs=None, clock=None, output_slack=2.0,
                  policy=None, session_id=None, cancel_check=None,
                  transport_name=None, add_dirs=None, live_usage_cb=None,
                  dsh_bin=None, model_spec=None, patch=None, role=None,
                  mimo_variant=None,
                  whole_job_limit=_WHOLE_JOB_LIMIT_UNSET, proc_cb=None,
                  contributor_ok=None, force_dsh=False):
    """Execute one phase, creating and removing a model overlay when needed.

    The default target is explicitly allowed to stay byte-identical to 3.11.0:
    no overlay is generated when the requested target equals
    ``(cfg.dsh_provider, cfg.dsh_model)``.  A per-execution overlay keeps the
    file lifetime as short as possible and guarantees cleanup even on failure.
    MiMo targets never take the overlay path: they delegate to
    ``mimo_worker.execute`` with ``-m`` naming the model directly.
    """
    target = model_spec
    if target is None and not (str(role or label).startswith("review") and (dsh_bin or patch)):
        try:
            target = model_policy.resolve_target(cfg)
        except Exception:
            target = None
    if force_dsh:
        # Mixed-dsh entry pin (verified target + validated executable):
        # force_dsh is authoritative -- skip EVERY worker-adapter gate so
        # a worker-named dsh wrapper can never re-route this entry
        # through a basename fallback.  A CONFIGURED but unusable
        # executable is a hard error here, at selection time, never a
        # silent reroute to another vendor's adapter; an ABSENT binary
        # (nothing configured anywhere) proceeds to the default dsh
        # resolution downstream, which fails loudly on its own when the
        # binary is really missing.  Only the mixed dispatcher sets
        # this flag.
        try:
            _bin = str(dsh_bin or "").strip()
            if not _bin:
                try:
                    _bin = str(cfg.get("dsh_bin") or "").strip()
                except Exception:
                    _bin = str(getattr(cfg, "dsh_bin", "") or "").strip()
            if _bin and not _is_executable_file(_bin):
                raise MixedJobUnsplittable(
                    "refused: force_dsh entry has no usable dsh "
                    "executable: %r" % (dsh_bin or _bin,))
        except MixedJobUnsplittable:
            raise
        except Exception as exc:
            raise MixedJobUnsplittable(
                "refused: cannot validate dsh executable %r: %s"
                % (dsh_bin, exc))
    elif _is_mimo_execution(cfg, target=target, dsh_bin=dsh_bin):
        return _execute_mimo_target(
            cfg, workspace, task, target=target, limit=limit,
            progress_cb=progress_cb, label=label, policy=policy,
            session_id=session_id, cancel_check=cancel_check,
            live_usage_cb=live_usage_cb, dsh_bin=dsh_bin, role=role,
            whole_job_limit=whole_job_limit, mimo_variant=mimo_variant,
            proc_cb=proc_cb)
    elif _is_muse_execution(cfg, target=target, dsh_bin=dsh_bin):
        return _execute_muse_target(
            cfg, workspace, task, target=target, limit=limit,
            progress_cb=progress_cb, label=label, policy=policy,
            session_id=session_id, cancel_check=cancel_check,
            live_usage_cb=live_usage_cb, dsh_bin=dsh_bin, role=role,
            whole_job_limit=whole_job_limit,
            proc_cb=proc_cb, contributor_ok=contributor_ok)
    elif _is_codex_execution(cfg, target=target, dsh_bin=dsh_bin):
        return _execute_codex_target(
            cfg, workspace, task, target=target, limit=limit,
            progress_cb=progress_cb, label=label, policy=policy,
            session_id=session_id, cancel_check=cancel_check,
            live_usage_cb=live_usage_cb, dsh_bin=dsh_bin, role=role,
            whole_job_limit=whole_job_limit,
            proc_cb=proc_cb)
    overlay = None
    effective_patch = patch
    try:
        if (model_spec is not None
                and not model_policy.is_default_target(model_spec, cfg)):
            overlay = model_overlay.create_overlay(workspace, model_spec, cfg)
            effective_patch = overlay.path
        result = _execute_once_impl(
            cfg, workspace, task, limit=limit, progress_cb=progress_cb,
            label=label, exclude_logs=exclude_logs, clock=clock,
            output_slack=output_slack, policy=policy, session_id=session_id,
            cancel_check=cancel_check, transport_name=transport_name,
            add_dirs=add_dirs, live_usage_cb=live_usage_cb, dsh_bin=dsh_bin,
            model_spec=target, patch=effective_patch,
            whole_job_limit=whole_job_limit, proc_cb=proc_cb)
        if isinstance(result, dict):
            result["role"] = str(role or label)
            if target is not None:
                try:
                    result["model_spec"] = target.as_dict()
                    result["provider"] = target.provider
                    result["vendor"] = target.vendor
                except Exception:
                    pass
            if overlay is not None:
                result["model_overlay"] = {
                    "sha256": overlay.sha256,
                    "provider": getattr(model_spec, "provider", ""),
                    "model": getattr(model_spec, "model", ""),
                }
        return result
    except Exception as exc:
        return {
            "status": "error", "answer": None, "exit_code": None,
            "error": api.redact_secrets("model overlay/execution failed: %s"
                                        % (exc,)),
            "tools_used": {}, "events": 0, "output_files": [],
            "seconds": 0.0, "stderr_tail": "", "session_logs": [],
            "tokens_in": None, "cache_read_tokens": None, "tokens_out": None,
            "total_tokens": None, "estimated_cost_usd": None,
            "cost_source": "unknown", "cost_known": False,
            "models": [getattr(target, "model", None)] if target else None,
            "stalled": False, "timed_out": False, "stop_reason": "error",
            "transport": _record_transport(locals()), "role": str(role or label),
        }
    finally:
        if overlay is not None:
            overlay.cleanup()


def _is_no_balance(*executions):
    """True when Harness/DeepSeek failed because the account has no credit."""
    import re as _re
    text = " ".join(str(item.get("error") or "") + " " + str(item.get("stderr_tail") or "")
                    for item in executions if item)
    return bool(_re.search(
        r"Insufficient Balance|insufficient[\s_]+(?:account[\s_]+)?balance|"
        r"exceeded_current_quota_error|insufficient_quota|"
        r"quota_exceeded|\bQUOTA\b|HTTP\s*402|\b402 Payment|billing_error|"
        r"billing verification failed",
        text, _re.IGNORECASE))


def _is_network_failure(execution):
    """True when a builder died on a transient network/rate-limit error."""
    if (not isinstance(execution, dict) or execution.get("status") == "ok"
            or _is_no_balance(execution)):
        return False
    if _is_quota_failure(execution):
        return False
    text = (str(execution.get("error") or "") + " " +
            str(execution.get("stderr_tail") or ""))
    return bool(_TRANSIENT_ERROR_RE.search(text))


_KIMI_RE = re.compile(r"kimi|moonshot", re.IGNORECASE)
_DEEPSEEK_RE = re.compile(r"deepseek", re.IGNORECASE)
_MIMO_RE = re.compile(r"mimo|xiaomi", re.IGNORECASE)
_META_RE = re.compile(r"\bmuse\b|\bmeta\b(?![-/]llama)", re.IGNORECASE)
_GOOGLE_RE = re.compile(r"\bgoogle\b|gemini|googleapis", re.IGNORECASE)
_OPENROUTER_RE = re.compile(r"\bopenrouter\b", re.IGNORECASE)
_BILLING_RE = re.compile(
    r"\b402\b|payment required|billing_error|billing verification failed",
    re.IGNORECASE)
MIMO_BALANCE_MESSAGE = (
    "MiMo account balance is empty: top up at "
    "https://platform.xiaomimimo.com (Account Balance), then resume")
_OPENAI_RE = re.compile(r"\bopenai\b|\bgpt[-_ ]?[0-9a-z]",
                        re.IGNORECASE)
_CODEX_RE = re.compile(r"\bcodex\b", re.IGNORECASE)
_ANTHROPIC_RE = re.compile(r"anthropic|\bclaude\b", re.IGNORECASE)
_QUOTA_RE = re.compile(
    r"exceeded_current_quota_error|insufficient[\s_]+(?:account[\s_]+)?"
    r"balance|insufficient_quota|quota_exceeded|\bQUOTA\b|"
    r"you've\s+hit\s+your\s+usage\s+limit|hit\s+your\s+usage\s+limit|"
    r"usage\s+limit|"
    r"HTTP\s*402|\b402\b|payment required|billing_error|"
    r"billing verification failed|free-models-per-day|"
    r"free_models_per_day|free_tier_daily|limit_source|daily cap",
    re.IGNORECASE)
_FREE_TIER_RE = re.compile(
    r"free-models-per-day|free_models_per_day|free_tier_daily|"
    r"openrouter_free_tier|limit_source", re.IGNORECASE)
_RESET_RE = re.compile(r"x-rate-?limit-reset\s*[:=]\s*([^\s,;]+)",
                       re.IGNORECASE)
_TRY_AGAIN_RE = re.compile(
    r"try\s+again\s+(?:at|after|in)\s+([^.\n;]+)", re.IGNORECASE)


def _sniff_reset(text):
    """Return an ``X-RateLimit-Reset`` or ``try again at <time>`` value from *text*, else ``""``."""
    raw = str(text or "")
    match = _RESET_RE.search(raw)
    if match:
        return match.group(1).rstrip(".,:)\"'")
    match = _TRY_AGAIN_RE.search(raw)
    if match:
        return match.group(1).strip().rstrip(".,:)\"'")
    return ""


def _is_quota_failure(execution):
    """True when an execution failed on a quota/daily-cap error (I.6/K)."""
    if not isinstance(execution, dict):
        return False
    if str(execution.get("stop_reason") or "").strip().lower() == "quota":
        return True
    text = (str(execution.get("error") or "") + " " +
            str(execution.get("stderr_tail") or ""))
    return bool(_QUOTA_RE.search(text) or _FREE_TIER_RE.search(text))
_RATE_LIMIT_RE = re.compile(
    r"rate[\s_-]*limit|HTTP\s*429|\b429\b|too many requests", re.IGNORECASE)
_AUTH_RE = re.compile(
    r"HTTP\s*(?:401|403)|\b(?:401|403)\b|unauthori[sz]ed|forbidden|"
    r"invalid\s+(?:api[\s_-]*)?key|authentication|permission denied",
    re.IGNORECASE)


def _provider_tokens(value):
    """Flatten execution/config values into one lowercase signal string."""
    if value is None:
        return ""
    if isinstance(value, dict):
        return " ".join(_provider_tokens(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return " ".join(_provider_tokens(item) for item in value)
    return str(value)


def provider_family(text=None, cfg=None, execution=None):
    """Identify the account that billed the failed execution."""
    execution = execution or {}

    def first_match(haystack):
        if _OPENROUTER_RE.search(haystack):
            return "openrouter"
        if _META_RE.search(haystack):
            return "meta"
        if _KIMI_RE.search(haystack):
            return "kimi"
        if _DEEPSEEK_RE.search(haystack):
            return "deepseek"
        # I.7: MiMo/Xiaomi executions must attribute to Xiaomi (MiMo) — never
        # fall through to an unrelated configured vendor.  Checked AFTER
        # DeepSeek so a MiMo run of a DeepSeek model bills DeepSeek.
        if _MIMO_RE.search(haystack):
            return "mimo"
        if _ANTHROPIC_RE.search(haystack):
            return "anthropic"
        if _CODEX_RE.search(haystack):
            return "codex"
        if _OPENAI_RE.search(haystack):
            return "openai"
        if _GOOGLE_RE.search(haystack):
            return "google"
        if haystack.strip().lower() == "dsh":
            return "deepseek"
        return None

    def cfg_value(key):
        try:
            return cfg.get(key)
        except Exception:
            return getattr(cfg, key, None)

    # Tier 1: what the failed execution actually ran. provider/model/models
    # identify the endpoint; base_url is included in the same tier because a
    # proxy URL still belongs to the process that failed.
    if isinstance(execution, dict):
        fields = ("provider", "model", "models", "vendor", "base_url",
                  "dsh_provider", "dsh_model")
        spec = execution.get("model_spec")
        spec = spec if isinstance(spec, dict) else {}
        parts = [_provider_tokens(execution.get(key) or spec.get(key))
                 for key in fields]
        models = execution.get("models")
        if isinstance(models, dict):
            parts.extend(str(model) for model in models)
        family = first_match(" ".join(parts))
        if family:
            return family
        transport = execution.get("transport")
        if transport in ("muse", "mimo", "codex"):
            return first_match(transport)
    family = first_match(_provider_tokens(text))
    if family:
        return family
    if cfg is not None:
        for keys in (("dsh_provider", "dsh_model"), ("base_url", "model")):
            family = first_match(" ".join(
                _provider_tokens(cfg_value(key)) for key in keys))
            if family:
                return family
    return "provider"


def _provider_label(family):
    return {"kimi": "Kimi (Moonshot)", "deepseek": "DeepSeek",
            "mimo": "Xiaomi (MiMo)", "meta": "Meta/Muse",
            "openrouter": "OpenRouter", "google": "Google",
            "codex": "OpenAI (Codex)",
            "openai": "OpenAI", "anthropic": "Anthropic"}.get(
                family, "the configured provider")


def provider_error_message(execution=None, cfg=None, role="reviewer"):
    """Name the real vendor and cause for a paid reviewer/builder failure.

    The text is redacted before it is returned and never claims DeepSeek when
    the execution actually used another endpoint.
    """
    execution = execution or {}
    error_text = ""
    if isinstance(execution, dict):
        error_text = " ".join(str(execution.get(key) or "") for key in
                              ("error", "stderr_tail", "status_detail"))
    family = provider_family(text=error_text, cfg=cfg, execution=execution)
    label = _provider_label(family)
    text = error_text

    if _QUOTA_RE.search(text) or (
            _RATE_LIMIT_RE.search(text) and re.search(r"quota|balance", text,
                                                      re.IGNORECASE)):
        reset = _sniff_reset(text)
        if family == "meta":
            if _BILLING_RE.search(text):
                message = ("Meta/Muse %s billing verification failed: check "
                           "billing at https://dev.meta.ai/, then retry." % role)
            else:
                message = ("Meta/Muse %s quota is exhausted: check usage and "
                           "billing at https://dev.meta.ai/, then retry." % role)
        elif family == "openrouter":
            message = ("OpenRouter %s quota or billing limit reached: check "
                       "usage and billing at https://openrouter.ai/, then retry."
                       % role)
        elif family == "kimi":
            message = ("Kimi (Moonshot) %s quota is exhausted: top up or raise "
                       "the limit at platform.moonshot.cn (platform.moonshot.ai "
                       "outside mainland China), then retry." % role)
        elif family == "deepseek":
            message = NO_BALANCE_MESSAGE
        elif family == "mimo":
            if (_BILLING_RE.search(text)
                    or _is_no_balance({"error": text, "stderr_tail": ""})):
                message = MIMO_BALANCE_MESSAGE
            else:
                # A daily/free-tier cap is not an empty balance: keep the
                # vendor-correct label and the reset time.
                message = ("%s %s quota is exhausted: check the provider "
                           "plan and billing in its console, then retry."
                           % (label, role))
        else:
            message = ("%s %s quota is exhausted: check the provider plan and "
                       "billing in its console, then retry." % (label, role))
        if reset:
            message += " Reset at %s." % reset
        return message

    if _RATE_LIMIT_RE.search(text):
        if family == "provider":
            return ("The configured provider %s hit a rate limit (HTTP 429); "
                    "wait and retry." % role)
        return "%s %s hit a rate limit (HTTP 429); wait and retry." % (
            label, role)

    if _AUTH_RE.search(text):
        keys = {"kimi": "MOONSHOT_API_KEY", "deepseek": "DEEPSEEK_API_KEY",
                "openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
        key = keys.get(family)
        if key:
            remedy = ("check %s or the %s console" % (key, label))
        else:
            remedy = "check the provider API key and console"
        return "%s %s authentication failed: %s." % (label, role, remedy)

    tail = api.redact_secrets(text.strip())
    if len(tail) > 300:
        tail = tail[:297] + "..."
    if tail:
        return "%s %s failed: %s" % (label, role, tail)
    return "%s %s failed without a provider error message." % (label, role)


_TRANSIENT_ERROR_RE = re.compile(
    r"ECONNRESET|ECONNREFUSED|ETIMEDOUT|EAI_AGAIN|socket hang up|fetch failed|"
    r"STREAM_CLOSED|stream[ _-]*closed|flush on a closed handle|closed handle|"
    r"network (?:error|failure)|temporarily unavailable|rate limit|"
    r"HTTP\s*(?:429|500|502|503|504)|\b(?:429|502|503|504)\b", re.IGNORECASE)
_PERMANENT_ERROR_RE = re.compile(
    r"Insufficient Balance|\bQUOTA\b|HTTP\s*402|\b402 Payment|401|403|"
    r"unauthor|invalid api key|authentication|permission denied", re.IGNORECASE)

# A closed log/session/stream handle is an infrastructure fault (a child
# session or its log stream was shut down early), never a deliverable defect.
_CLOSED_HANDLE_RE = re.compile(
    r"flush on a closed handle|closed handle|stream[ _-]*closed|STREAM_CLOSED|"
    r"I/O operation on closed file|ValueError: I/O operation on closed",
    re.IGNORECASE)


def _is_closed_handle_error(value):
    """True when *value* describes a closed-handle/dropped-stream fault."""
    if isinstance(value, BaseException):
        value = "%s: %s" % (type(value).__name__, value)
    text = value if isinstance(value, str) else str(value or "")
    return bool(_CLOSED_HANDLE_RE.search(text))


# A terminated dsh child can emit this one-line teardown complaint while its
# session log is being closed.  The phase was stopped on purpose (time limit,
# stall or cancel); surrounding text already names that reason.  Keeping the
# line makes a clean deadline look like a stream failure and, historically,
# let it take over the terminal status.
_SHUTDOWN_NOISE_RE = re.compile(
    r"(?im)^(?:dsh:\s*)?session\s+\"[^\"]*\":\s*flush on a closed handle"
    r"[^\n]*\n?")
_SHUTDOWN_STOP_REASONS = frozenset(
    ("timeout", "time_limit", "stalled", "cancel", "cancelled", "canceling",
     "loop", "loop_nudge", "loop_stop", "budget", "no_balance"))


def _strip_shutdown_noise(text, stop_reason=None):
    """Drop closed-handle teardown noise from a deliberately stopped phase.

    Only called when a stop reason is already recorded, so a real crash that
    happens to mention a closed handle (with no time/stall/cancel cause) keeps
    the diagnostic.  Returns the text unchanged when there is nothing to do.
    """
    if not text:
        return text
    reason = str(stop_reason or "").strip().lower()
    if reason not in _SHUTDOWN_STOP_REASONS:
        return text
    return _SHUTDOWN_NOISE_RE.sub("", text)


_PREFLIGHT_INFRA_STOP_REASONS = frozenset(
    ("time_limit", "timeout", "stalled", "cancel", "cancelled"))


def _preflight_infrastructure_failure(execution):
    """True when a reviewer preflight failed for an infrastructure reason.

    A killed, stalled or timed-out READY ping says nothing about whether a
    cross-vendor reviewer exists.  Pausing the job with "which reviewer should
    score this?" is wrong in that case: the deliverables are already complete,
    so the run must degrade to ``ok_unreviewed`` with the reason recorded.
    Auth/credit/same-vendor failures still take the existing pause path.
    """
    if not isinstance(execution, dict):
        return False
    if str(execution.get("stop_reason") or "").strip().lower() in (
            _PREFLIGHT_INFRA_STOP_REASONS):
        return True
    if execution.get("timed_out") or execution.get("stalled"):
        return True
    return _is_closed_handle_error(
        str(execution.get("error") or "") + " " +
        str(execution.get("stderr_tail") or ""))


_SELECTION_INFRA_CLASSES = frozenset(("stalled", "stream dropped"))


def _selection_infrastructure_failure(selected):
    """True when every attempted reviewer candidate failed for infra reasons.

    The selection-stage READY ping has the same failure modes as the paid
    pre-flight.  A time limit, stall or dropped stream says nothing about
    whether a cross-vendor reviewer exists, so it must degrade the review
    instead of asking the operator to choose a reviewer that just timed out.
    """
    if not isinstance(selected, dict):
        return False
    attempted = []
    for candidate in selected.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        try:
            attempts = int(candidate.get("attempts") or 0)
        except (TypeError, ValueError):
            attempts = 0
        if attempts > 0:
            attempted.append(candidate)
    if not attempted:
        return False
    return all(str(item.get("class") or "").strip().lower()
               in _SELECTION_INFRA_CLASSES for item in attempted)


def _call_closed_handle_safe(fn):
    """Run *fn* once, retrying once on a closed-handle/stream fault.

    Returns ``(result, error)``.  The retry is a fresh call, which for a child
    session means a new session.  A closed handle must never escape this
    helper as a fatal phase error.
    """
    last_error = None
    for _attempt in range(2):
        try:
            return fn(), None
        except Exception as exc:  # infrastructure fault: degrade, never raise
            last_error = exc
            if not _is_closed_handle_error(exc):
                break
    return None, last_error


def _apply_gate_degraded(run, gate_record):
    """Record a gate infrastructure failure without failing the whole job."""
    message = (gate_record.get("gate_error")
               or "deterministic gate could not run")
    warning = ("deterministic gate could not run (%s); the reviewer was not "
               "called and deliverables were not independently verified."
               % message)
    run["status"] = "ok_unreviewed"
    run["stop_reason"] = "gate_error"
    run["review_status"] = "skipped"
    run["review_passed"] = False
    run["review_in_flight"] = False
    run["quality_score"] = None
    run["gate_error"] = message
    run["gate_warning"] = warning
    run["status_detail"] = warning
    return warning


def _transient_failure_reason(execution):
    """Return a short reason for one safe retry, else ``None``.

    A retry is safe only when the failed process wrote nothing, died fast, and
    the error is a network/rate-limit class failure.  Stalls, time limits,
    balance/auth errors and any run with output must never be retried: the
    first attempt may already have spent money or created a partial deliverable.
    """
    if not isinstance(execution, dict):
        return None
    if execution.get("status") == "ok":
        return None
    if execution.get("stop_reason") in ("stalled", "time_limit", "launch_error"):
        return None
    if execution.get("stalled") or execution.get("timed_out"):
        return None
    if execution.get("output_files"):
        return None
    try:
        seconds = float(execution.get("seconds") or 0.0)
    except (TypeError, ValueError):
        seconds = 0.0
    if seconds < 0 or seconds > 30:
        # ``seconds`` is rounded to 0.1; a fast (<0.05 s) child legitimately
        # records 0.0. It still wrote nothing, so it remains retry-safe.
        return None
    text = (str(execution.get("error") or "") + " " +
            str(execution.get("stderr_tail") or ""))
    if _is_no_balance(execution) or _PERMANENT_ERROR_RE.search(text):
        return None
    if _is_quota_failure(execution):
        return None
    matches = [match.group(0) for match in _TRANSIENT_ERROR_RE.finditer(text)]
    if not matches:
        return None
    # Prefer a concrete socket/status marker over the generic "fetch failed"
    # wrapper so the run record says what actually broke.
    marker = next((item for item in matches
                   if "fetch" not in item.lower()), matches[0])
    return "transient %s after %.1f s with no output" % (marker, seconds)


def _retry_budget(limit, elapsed):
    """Bounded retry seconds, or ``None`` when the run has no budget left.

    With no caller ``max_seconds`` the retry gets the fixed 180 s budget; the
    absolute watchdog cap (``stall_max_seconds``, default 900 s) still bounds
    the retry process.
    """
    try:
        elapsed = max(0.0, float(elapsed or 0.0))
    except (TypeError, ValueError):
        elapsed = 0.0
    if limit is None:
        return 180.0
    try:
        remaining = float(limit) - elapsed - 15.0
    except (TypeError, ValueError):
        return 180.0
    if remaining < 30.0:
        return None
    return round(min(180.0, remaining), 1)


def _note_agent_limit(run, executions):
    text = " ".join(str(item.get("error") or "") for item in executions)
    if re.search(r"ACTIVATION_LIMIT_REACHED|subagent limit reached|active child limit|"
                 r"maxActiveSubagents|agent.?limit|capacity", text, re.IGNORECASE):
        run["concurrency_invalidated"] = True
        run["concurrency_error"] = text[:500]
        return True
    return False


def _stop_reason(execution):
    """Return ``stalled``/``time_limit`` for an early stop, else ``None``."""
    if execution.get("status") == "ok":
        return None
    if execution.get("stop_reason") in ("stalled", "time_limit", "cancelled",
                                        "loop", "loop_nudge", "loop_stop"):
        return execution.get("stop_reason")
    if execution.get("stalled"):
        return "stalled"
    if execution.get("timed_out"):
        return "time_limit"
    text = str(execution.get("error") or "") + " " + str(execution.get("stderr_tail") or "")
    if re.search(r"time limit reached", text, re.IGNORECASE):
        return "time_limit"
    if re.search(r"\bstall|no progress", text, re.IGNORECASE):
        return "stalled"
    return None


def _rescue_candidates(workspace, output_files):
    """Existing, non-empty deliverables written by the failed attempt."""
    candidates = []
    for rel in _deliverable_files(workspace, output_files):
        path = Path(workspace) / rel
        try:
            if path.is_file() and path.stat().st_size > 0:
                candidates.append(rel)
        except OSError:
            continue
    return candidates[:40]


def _union_files(*lists):
    merged = []
    for items in lists:
        for item in items or []:
            if item not in merged:
                merged.append(item)
    return merged


def _merge_tools(*executions):
    merged = {}
    for execution in executions:
        for name, count in (execution.get("tools_used") or {}).items():
            merged[name] = merged.get(name, 0) + int(count or 0)
    return merged


def _rescue_limit(limit, elapsed):
    """Own time limit for the finisher.

    ``max_seconds`` is per Harness process, so a literal
    ``min(FINISHER_MAX_SECONDS, max_seconds - elapsed)`` is zero exactly when
    the builder hit its limit and would make timeout rescue impossible. Give
    the finisher the remaining budget when that is larger, otherwise a small
    capped fresh budget.
    """
    if limit is None:
        return FINISHER_MAX_SECONDS
    remaining = max(0.0, float(limit) - max(0.0, float(elapsed)))
    floor = min(float(limit), FINISHER_FLOOR_SECONDS)
    return round(min(FINISHER_MAX_SECONDS, max(remaining, floor)), 1)


def _rescue_warning(run):
    rescue = run.get("rescue") or {}
    reason = rescue.get("reason")
    what = ("stalled with no progress" if reason == "stalled"
            else "hit its time limit")
    count = len(rescue.get("candidate_files") or [])
    return ("Builder %s; %d existing file(s) were kept and a finisher completed "
            "the deliverables. This run was rescued, not a normal completion."
            % (what, count))


def _log_fallback_warning(run):
    """Model-visible fallback warning, with home path and e-mail redacted."""
    reason = run.get("log_fallback_reason")
    if not reason:
        return None
    display = api.redact_secrets(reason)
    display = re.sub(r"[\w.+-]+@[\w.-]+", "[email]", display)
    return ("Run log was written to the fallback folder, not the configured "
            "log_dir: %s" % display)


def _saved_note(run, path):
    note = "\n(Run saved: %s)" % path
    warning = _log_fallback_warning(run)
    if warning:
        note += "\n[WARNING] " + warning
    return note


def _work_store(cfg):
    return work_mod.WorkStore(Path(cfg.state_dir) / "work")


def _run_event_log(run, cfg):
    work_id = run.get("work_id")
    if not work_id or not work_mod.valid_work_id(str(work_id)):
        return None
    return events_mod.EventLog(Path(cfg.state_dir) / "work" / str(work_id))


def _emit_run_event(run, cfg, event_type, payload=None):
    """Best-effort journal append; a journal failure never breaks a run."""
    log_obj = _run_event_log(run, cfg)
    if log_obj is None:
        return None
    body = dict(payload or {})
    body.setdefault("run_id", run.get("id"))
    try:
        if event_type == "phase":
            # Consecutive saves of the same phase must not grow the journal.
            recent = log_obj.read_since(0)
            if recent and recent[-1].get("type") == "phase":
                prior = recent[-1].get("payload") or {}
                if prior.get("phase") == body.get("phase"):
                    return recent[-1]
        return log_obj.append(event_type, body)
    except Exception:
        return None


def _is_canonical_run(run, cfg):
    """True when this run may write journal/result state for its work item."""
    work_id = run.get("work_id")
    if not work_id:
        return False
    try:
        current = _work_store(cfg).load(str(work_id))
    except Exception:
        return True
    canonical = (current or {}).get("canonical_run_id")
    return not canonical or canonical == run.get("id")


def _ensure_admitted(run, cfg):
    """Append one ``admitted`` journal event for this run, once."""
    if not _is_canonical_run(run, cfg):
        return None
    log_obj = _run_event_log(run, cfg)
    if log_obj is None:
        return None
    try:
        recent = log_obj.read_since(0)
        for event in recent:
            payload = event.get("payload") or {}
            if (event.get("type") == "admitted"
                    and payload.get("run_id") == run.get("id")):
                return event
        return log_obj.append("admitted", {
            "run_id": run.get("id"),
            "attempt_no": run.get("attempt_no"),
            "tool": "harness_deepseek",
        })
    except Exception:
        return None


def _heartbeat_work(run, cfg):
    work_id = run.get("work_id")
    if not work_id:
        return
    try:
        _work_store(cfg).heartbeat(
            str(work_id), run_id=run.get("id"), pid=os.getpid())
    except Exception:
        pass


def _finalize_work(run, cfg):
    """Write the durable result and close the work item; never raise."""
    work_id = run.get("work_id")
    if not work_id:
        return
    if not _is_canonical_run(run, cfg):
        # Guard before _ensure_admitted: a superseded run must not append an
        # admitted event even when journal rotation dropped its old admission.
        # WorkStore.finish would reject the run id, but the journal/result must
        # stay untouched too.
        return
    _ensure_admitted(run, cfg)
    if not _is_canonical_run(run, cfg):
        # Close the narrow TOCTOU window between the first check and the
        # admitted write; a concurrent resume may have started a new attempt.
        return
    log_obj = _run_event_log(run, cfg)
    status = str(run.get("status") or "error")
    text = run.get("answer")
    if text is None:
        text = run.get("error") or ""
    convergence_attention = (run.get("convergence_attention")
                             or run.get("reviewer_attention"))
    if (log_obj is not None and events_mod.validate_attention(text) is None
            and isinstance(convergence_attention, dict)
            and convergence_attention.get("question")):
        # P3-2: a convergence stop already appended its needs_input event in the
        # review loop, but the request text is only fenced by the caller after
        # this save. Without folding the question into *this* text, the
        # terminal result below would clear the pending question and the MCP
        # task would complete instead of asking the human. Serialise the exact
        # payload (question + options + evidence) here so record_attention can
        # dedupe to the already-emitted event and no terminal event is written.
        try:
            block = json.dumps(convergence_attention, ensure_ascii=False,
                               sort_keys=True)
            text = ((text or "").rstrip() + "\n\n```attention\n%s\n```\n"
                    % block).lstrip()
        except (TypeError, ValueError):
            pass
    if log_obj is not None and text:
        question = events_mod.validate_attention(text)
        if question is not None:
            # A human answer is still required: do not write a terminal event
            # or finish the work.  The job wrapper will surface the question.
            try:
                events_mod.record_attention(log_obj, text, source="harness")
                log_obj.write_result(text, status="needs_input",
                                     run_id=run.get("id"))
            except Exception:
                pass
            try:
                _work_store(cfg).hold(
                    str(work_id), run_id=run.get("id"), status="needs_input")
            except Exception:
                pass
            return
    if log_obj is not None:
        try:
            events_mod.record_terminal(log_obj, run=run, text=text)
        except Exception:
            try:
                log_obj.write_result(text, status=status, run_id=run.get("id"))
            except Exception:
                pass
    try:
        _work_store(cfg).finish(str(work_id), status, run_id=run.get("id"))
    except Exception:
        pass


def _persist(run, cfg, phase=None):
    """Write the durable run record mid-flight; never break the run."""
    if phase:
        run["phase"] = phase
    run["updated"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        path = save_run(run, cfg, ledger=False)
    except Exception as exc:
        run["save_error"] = api.redact_secrets(str(exc))
        path = None
    if _is_canonical_run(run, cfg):
        _ensure_admitted(run, cfg)
        if phase:
            _emit_run_event(run, cfg, "phase", {
                "phase": phase, "status": run.get("status"),
                "attempt_no": run.get("attempt_no")})
        _heartbeat_work(run, cfg)
    return path


def _job_spec_for_checkpoint(run, args, workspace):
    """A self-sufficient job spec stored in the checkpoint metadata.

    ``resume_harness`` can rebuild a run from this when ``runs/<id>.json`` is
    missing (for example when the log directory became unwritable after the
    skeleton was written). Checkpoint writes recursively redact home paths.
    """
    keys = ("prompt", "workspace", "title", "subagents", "quality",
            "independent_review", "quality_rounds", "skill", "sandbox",
            "reviewer_sandbox", "transport", "add_dirs", "max_seconds",
            "job_max_seconds", "job_max_cost_usd", "live_scaling",
            "live_scaling_threshold", "live_scaling_max_extra_waves",
            "review_preflight", "review_preflight_timeout",
            "builder_model", "builder_provider", "slice_models",
            "model_candidates", "reviewer_model", "reviewer_provider",
            "mode", "crosscheck_crews", "crosscheck_crew_size",
            "crosscheck_crew_provider", "crosscheck_crew_model", "mimo_variant",
            "crosscheck_threshold", "crosscheck_max_rounds", "audit_review",
            "audit_sample_rate", "audit_spot_requirements", "audit_spot_fixes",
            "risk_paths", "auto_parallel", "auto_parallel_min_confidence",
            "write_set")
    spec = {}
    for key in keys:
        if key in args:
            value = args.get(key)
            if isinstance(value, list):
                value = list(value)
            spec[key] = value
    spec.update({
        "prompt": run.get("prompt"),
        "workspace": str(workspace),
        "workspace_configured": str(args.get("workspace") or ""),
        "title": run.get("title"),
        "subagents": run.get("subagents"),
        "quality_used": run.get("quality_used"),
        "independent_review": run.get("independent_review"),
        "quality_rounds": run.get("quality_rounds"),
        "skill": run.get("skill"),
        "builder_sandbox": run.get("builder_sandbox"),
        "reviewer_sandbox": run.get("reviewer_sandbox"),
        "transport": run.get("transport"),
        "add_dirs": list(run.get("add_dirs") or []),
        "task_type": run.get("task_type"),
        "size_estimate": run.get("size_estimate"),
        "model": run.get("model"),
        "work_id": run.get("work_id"),
        "attempt_no": run.get("attempt_no"),
        "request_fingerprint": run.get("request_fingerprint"),
        "mode": run.get("mode"),
        "crosscheck_config": run.get("crosscheck_config"),
    })
    for key in ("workers", "original_workers", "prior_builder_vendors", "prior_builder_unknown",
                "builder_models", "builder_vendors"):
        if key in run:
            spec[key] = run[key]
        elif key in args:
            spec[key] = args[key]
    return spec


def _prior_rounds(manifest):
    """Reconstruct completed review/revision rounds from a checkpoint."""
    rounds = []
    accepted = None
    phases = (manifest or {}).get("phases") or {}
    for name in (manifest or {}).get("plan") or []:
        name = str(name)
        entry = phases.get(name) or {}
        if entry.get("status") != "done":
            continue
        data = dict(entry.get("data") or {})
        try:
            round_no = int(name.split("-", 1)[1])
        except (IndexError, TypeError, ValueError):
            continue
        if name.startswith("review-"):
            record = {
                "round": round_no,
                "kind": "review",
                "score": data.get("score"),
                "blocking_defects": int(data.get("blocking") or 0),
                "defects": list(data.get("defects") or []),
                "fixes": list(data.get("fixes") or []),
                "signatures": list(data.get("signatures") or []),
                "first_seen_round": dict(data.get("first_seen_round") or {}),
                "visual_impact": data.get("visual_impact"),
                "creative_cap": bool(data.get("creative_cap")),
                "seconds": data.get("seconds"),
                "cost": data.get("cost"),
                "priced_cost_subtotal_usd": data.get("priced_cost_subtotal_usd"),
                "tokens_in": data.get("tokens_in"),
                "cache_read_tokens": data.get("cache_read_tokens"),
                "tokens_out": data.get("tokens_out"),
                "total_tokens": data.get("total_tokens"),
                "usage": data.get("usage"),
                "models": data.get("models"),
                "cost_known": data.get("cost_known"),
                "preflight": data.get("preflight"),
                "preflight_usage": data.get("preflight_usage"),
                "status": "ok",
                "error": None,
                "stalled": False,
                "stalled_step": None,
                "report": data.get("report"),
                "report_text": data.get("report_text"),
                "session_logs": [],
                "write_violations": list(data.get("write_violations") or []),
                "resumed": True,
                "accepted": bool(data.get("accepted")),
            }
            rounds.append(record)
            if record["accepted"] and accepted is None:
                accepted = record
        elif name.startswith("revision-"):
            rounds.append({
                "round": round_no,
                "kind": "revision",
                "score": None,
                "blocking_defects": 0,
                "defects": list(data.get("defects") or []),
                "fixes": list(data.get("fixes") or []),
                "seconds": data.get("seconds"),
                "cost": data.get("cost"),
                "priced_cost_subtotal_usd": data.get("priced_cost_subtotal_usd"),
                "tokens_in": data.get("tokens_in"),
                "cache_read_tokens": data.get("cache_read_tokens"),
                "tokens_out": data.get("tokens_out"),
                "total_tokens": data.get("total_tokens"),
                "usage": data.get("usage"),
                "models": data.get("models"),
                "cost_known": data.get("cost_known"),
                "status": data.get("status") or "ok",
                "error": data.get("error"),
                "stalled": False,
                "stalled_step": None,
                "files": list(data.get("files") or []),
                "session_logs": [],
                "escalation": data.get("escalation"),
                "resumed": True,
            })
    rounds.sort(key=lambda item: (int(item.get("round") or 0),
                                  0 if item.get("kind") == "review" else 1))
    return rounds, accepted


def _synthetic_saved_run(manifest):
    """Rebuild the fields ``resume_harness`` needs when run JSON is gone."""
    metadata = (manifest or {}).get("metadata") or {}
    spec = dict(metadata.get("spec") or metadata or {})
    pending_attention = metadata.get("reviewer_attention")
    if not isinstance(pending_attention, dict):
        pending_attention = spec.get("reviewer_attention")
    if not isinstance(pending_attention, dict):
        pending_attention = None
    phases = (manifest or {}).get("phases") or {}
    builder = (phases.get("builder") or {}).get("data") or {}
    saved = {
        "id": (manifest or {}).get("run_id"),
        "kind": "harness",
        # ``_md`` and the saved run record require ``created``; the manifest
        # has carried it since v3.6.0, so reuse it (with a fallback for older
        # or hand-written checkpoints).
        "created": ((manifest or {}).get("created")
                    or dt.datetime.now(dt.timezone.utc).isoformat(
                        timespec="seconds")),
        "prompt": spec.get("prompt"),
        "workspace": spec.get("workspace"),
        "title": spec.get("title"),
        "subagents": spec.get("subagents"),
        "quality_used": spec.get("quality_used", spec.get("quality")),
        "independent_review": spec.get("independent_review"),
        "independent_review_declined": (
            metadata.get("independent_review_declined")
            or spec.get("independent_review_declined")),
        "quality_rounds": spec.get("quality_rounds"),
        "skill": spec.get("skill"),
        "builder_sandbox": spec.get("builder_sandbox"),
        "reviewer_sandbox": spec.get("reviewer_sandbox"),
        "transport": spec.get("transport"),
        "mode": spec.get("mode"),
        "crosscheck_config": spec.get("crosscheck_config"),
        "add_dirs": spec.get("add_dirs") or [],
        "output_files": builder.get("output_files") or [],
        "answer": None,
        "authority": metadata.get("authority"),
        "authority_version": metadata.get("authority_version"),
        "reviewer_attention": pending_attention,
        "reviewer_attention_reason": (
            metadata.get("reviewer_attention_reason")
            or spec.get("reviewer_attention_reason")),
    }
    for phase in phases.values():
        data = (phase or {}).get("data") or {}
        if data.get("answer") and not saved["answer"]:
            saved["answer"] = data["answer"]
        if (not saved.get("reviewer_attention")
                and isinstance(data.get("reviewer_attention"), dict)):
            saved["reviewer_attention"] = data["reviewer_attention"]
    for key in ("workers", "original_workers", "prior_builder_vendors",
                "prior_builder_unknown", "builder_models", "builder_vendors",
                "planned_slices", "unfinished_slices"):
        if key in spec:
            saved[key] = spec[key]
    return saved


def _running_cost(executions):
    """Return ``(known_cost, cost_known)`` across executions so far."""
    amounts = []
    known = True
    for execution in executions or []:
        execution = execution or {}
        cost = execution.get("estimated_cost_usd", execution.get("cost"))
        if cost is None or execution.get("cost_known") is False:
            known = False
        if cost is None:
            cost = execution.get("priced_cost_subtotal_usd") or 0.0
        try:
            amounts.append(_as_cost(cost))
        except (TypeError, ValueError, OverflowError):
            known = False
    subtotal, finite = budget_mod._sum_amounts(amounts)
    return round(subtotal, 6), known and finite


def _saved_elapsed_seconds(saved, manifest, limit=None):
    """Wall-clock already spent by a checkpointed run, for resume budgeting.

    A resume is the same job: the saved phase durations (and the run's own
    overall seconds) are carried into the new ``JobBudget`` so a restart cannot
    grant a fresh whole-job deadline.
    """
    total = 0.0
    for entry in ((manifest or {}).get("phases") or {}).values():
        data = (entry or {}).get("data") or {}
        try:
            total += float(data.get("seconds") or 0.0)
        except (TypeError, ValueError):
            pass
    for key in ("job_time_seconds", "seconds"):
        try:
            total = max(total, float(saved.get(key) or 0.0))
        except (TypeError, ValueError):
            pass
    if limit is not None:
        try:
            total = min(total, float(limit))
        except (TypeError, ValueError):
            pass
    return round(max(0.0, total), 1)


def _resume_spend(saved, prior_rounds, builder_data=None):
    """Recover work charges from a run record or its completed phases."""
    rows = saved.get("executions")
    if not rows:
        builder = builder_data or {}
        if "estimated_cost_usd" not in builder:
            builder = saved.get("builder")
        rows = ([builder] if builder else []) + list(prior_rounds or [])
    spent, known = _running_cost(rows)
    whole = saved.get("estimated_cost_usd")
    if whole is not None:
        return max(spent, _as_cost(whole)), known and bool(saved.get("cost_known", True))
    spent = max(spent, float(saved.get("priced_cost_subtotal_usd") or 0.0))
    return spent, known and bool(rows) and bool(saved.get("cost_known", True))


def _scaling_candidates(workspace, files, answer):
    candidates = []
    for rel in files or []:
        try:
            path = Path(workspace) / rel
            size = path.stat().st_size if path.is_file() else 0
        except OSError:
            size = 0
        candidates.append({"name": rel, "files": [{"path": rel, "size": size}],
                           "answer": answer or ""})
    if not candidates:
        candidates.append({"name": "builder answer", "files": [],
                           "answer": answer or ""})
    return candidates


def _stop_reason_from_execution(execution):
    reason = str((execution or {}).get("stop_reason") or "")
    return reason if reason in ("cancelled", "time_limit", "deadline",
                                "budget") else None


def run_agent_once(cfg, task, workspace, *, sandbox="read-only",
                   max_seconds=None, label="skill-author",
                   cancel_check=None, add_dirs=None):
    """One bounded DSH process, no quality loop and no run record.

    Reuses the connector's existing single-execution path and the reviewer's
    read-only policy; returns the execution dict unchanged. A DSH failure or an
    exception is reported in the dict and never raised.
    """
    try:
        path = Path(workspace)
        path.mkdir(parents=True, exist_ok=True)
        policy = safety.resolve({"sandbox": sandbox}, cfg, reviewer=True)
        result = _execute_once(cfg, path, task, limit=max_seconds,
                               policy=policy, label=label,
                               cancel_check=cancel_check, add_dirs=add_dirs)
        if isinstance(result, dict):
            return result
        return {"status": "error", "error": "execution returned no result",
                "answer": "", "seconds": 0}
    except Exception as exc:
        return {"status": "error", "error": api.redact_secrets(str(exc)),
                "answer": "", "seconds": 0}


def _observe_skills(run, cfg, history_runs, trace, cancel_check):
    """Populate run["skill_auto"] once; never raise into the run."""
    if getattr(cfg, "auto_skills", "off") == "off":
        return {}
    pending = run.pop("_skill_pending_changes", None) or []
    existing = run.get("skill_auto") or {}
    if existing.get("observed"):
        block = existing
    else:
        try:
            from . import skill_auto
            with authority.activate(run.get("authority")):
                block = skill_auto.after_run(
                    run, cfg, history_runs=history_runs or [],
                    trace=trace, cancel_check=cancel_check)
        except Exception as exc:
            block = {"observed": True, "summary": "auto-skills unavailable",
                     "changes": [], "pending": [],
                     "error": api.redact_secrets(str(exc))}
    if not isinstance(block, dict):
        block = {}
    block["observed"] = True
    if pending:
        changes = block.get("changes")
        if not isinstance(changes, list):
            changes = []
        changes.extend(item for item in pending if isinstance(item, dict))
        block["changes"] = changes
    try:
        from . import skill_auto
        block["summary_counts"] = skill_auto.skill_summary(run)
    except Exception:
        pass
    run["skill_auto"] = block
    return block


def _save_terminal(run, cfg, history_runs, trace, cancel_check):
    """The single post-detection terminal save; observes before saving."""
    _finalize_loop_guard(run)
    _observe_skills(run, cfg, history_runs, trace, cancel_check)
    path = save_run(run, cfg)
    _finalize_work(run, cfg)
    return path


def _process_pending_skills(cfg, trace=None, limit=1, cancel_check=None,
                            envelope=None):
    """Best-effort wrapper around skill_auto.process_pending; never raises."""
    try:
        from . import skill_auto
        with authority.activate(envelope):
            changes = skill_auto.process_pending(
                cfg, trace=trace, limit=limit, cancel_check=cancel_check,
                envelope=envelope)
        return list(changes) if changes else []
    except Exception as exc:
        if trace is not None:
            try:
                trace.event("skill", "pending_error",
                            error=api.redact_secrets(str(exc)))
            except Exception:
                pass
        return []


def _cost_ledger_for(cfg):
    """Build the shared reservation ledger; a state-dir problem is not fatal."""
    try:
        return budget_mod.CostLedger(
            cfg.state_dir,
            ttl=getattr(cfg, "cost_reservation_ttl_seconds", 900))
    except Exception:
        return None


def _phase_policy(envelope, cfg, origin, run=None):
    """Derive one post-builder phase from ``envelope.continuation``.

    Rescue, live-scaling and revision are not new direct grants.  Deriving
    their policy from the continuation guarantees a direct danger grant can
    never be inherited by them (continuation downgrades it to
    workspace-write).
    """
    phase_env = envelope.continuation(origin, cfg)
    if isinstance(run, dict):
        run.setdefault("phase_authority", {})[origin] = phase_env.to_dict()
    policy = safety.resolve(
        {"sandbox": phase_env.sandbox, "approval": "ask"},
        cfg, reviewer=False)
    if isinstance(run, dict):
        run.setdefault("phase_policies", {})[origin] = {
            "basis": phase_env.basis,
            "sandbox": policy.get("sandbox"),
            "origin": origin,
        }
    return policy, phase_env


def _guard_prior(admission, prior, known):
    """Combine running-cost prior with the ledger's committed snapshot."""
    ledger_prior = (admission or {}).get("prior_committed")
    if ledger_prior is not None:
        try:
            prior = max(float(prior or 0.0), float(ledger_prior))
        except (TypeError, ValueError):
            pass
        known = bool(known) and bool(
            (admission or {}).get("prior_known", True))
    return prior, known


def _worker_price_table(cfg, vendor, model):
    """``(guard_model, guard_prices)`` for one worker's live/cost accounting.

    The dsh worker keeps the builtin Harness table; MiMo/Muse workers use
    their own vendor tables (config overrides win, builtins fill the gaps)
    so a MiMo phase is never priced -- or admitted -- with the dsh model.
    Codex is subscription-billed: its dollar spend is a known zero for
    ceiling purposes (reported as the ``"subscription"`` label, never as
    priced usage).  An unpriced model returns ``(model, {})`` so the
    caller fails closed instead of inventing $0.
    """
    vendor = str(vendor or "").lower()
    # Vendor tables are keyed by bare model id (``mimo-v2.6-flash``) while
    # targets carry provider prefixes (``xiaomi/mimo-v2.6-flash``): match
    # the full name first, then the bare id, so a prefixed default model
    # still resolves to its price row instead of pricing unknown.
    candidates = [str(model or "")]
    for sep in ("/", ":"):
        short = str(model or "").split(sep)[-1].strip()
        if short and short not in candidates:
            candidates.append(short)
    if vendor in ("mimo", "muse"):
        from . import mimo_worker, muse_worker
        adapter = mimo_worker if vendor == "mimo" else muse_worker
        selected = str(model or "unknown")
        row = adapter._model_prices(adapter._price_table(cfg), selected) or {}
        if vendor == "mimo":
            prices = mimo_worker._cost_rates(row)
        else:
            cache = row.get("cache_hit")
            prices = _normalise_prices({
                "input": row.get("input"), "output": row.get("output"),
                "cache_hit": row.get("input") if cache is None else cache,
            })
            if prices is None:
                # Unpriced (no exact row in any table): fail closed as
                # (model, {}), never invent $0.
                return selected, {}
        return selected, {selected: prices}
    if vendor == "codex":
        return "codex-subscription", {"codex-subscription": {
            "miss": 0.0, "hit": 0.0, "out": 0.0}}
    # dsh/deepseek targets consult the fresh exact deepseek catalog after
    # the operator model_prices and before HARNESS_PRICES; an explicit
    # openai provider target (never codex subscription) consults openai.
    if vendor == "openai":
        catalog_provider = "openai"
    elif vendor in ("dsh", "deepseek", "deepseek-official", ""):
        catalog_provider = "deepseek"
    else:
        catalog_provider = None
    for cand in candidates:
        resolved, known = _prices_for(
            cand, _config_prices(cfg, "model_prices"),
            catalog_cfg=cfg, catalog_provider=catalog_provider)
        if resolved is not None:
            break
    else:
        resolved, known = None, None
    if resolved is None:
        return str(model or "unknown"), {}
    return str(known or model), {str(known or model): resolved}


def _worker_usage_observer(cfg, guard, target, vendor=None):
    """Meter one worker against a guard using the model that emitted usage."""
    if guard is None:
        return None
    vendor = vendor or _prompt_vendor_for_target(cfg, target)
    target_model = _spec_field(target, "model") or getattr(cfg, "dsh_model", None)
    provider = _spec_field(target, "provider")
    if vendor == "mimo":
        target_model = _qualified_mimo_model(target_model, provider)

    def observe(event, parsed):
        models = parsed.get("models") if vendor == "muse" and isinstance(parsed, dict) else None
        if isinstance(models, list) and models:
            rows = [(row.get("model"), {
                "input_tokens": row.get("input"),
                "cache_read_tokens": row.get("cached"),
                "output_tokens": row.get("output"),
            }) for row in models if isinstance(row, dict)]
        else:
            rows = [(_model_from_pair(event, parsed), _usage_from_pair(event, parsed))]
        actual_cost = (parsed.get("cost") if vendor == "mimo"
                       and isinstance(parsed, dict) and parsed.get("kind") == "step_finish"
                       else None)
        for model, usage in rows:
            if usage or actual_cost is not None:
                model = model or target_model
                if vendor == "mimo":
                    if (str(model or "").replace(":", "/").rsplit("/", 1)[-1]
                            == str(target_model or "").replace(":", "/").rsplit("/", 1)[-1]):
                        model = target_model
                    model = _qualified_mimo_model(model, provider)
                    if usage:
                        usage = dict(usage)
                        usage.pop("cache_write_input_tokens", None)
                priced_model, prices = _worker_price_table(cfg, vendor, model)
                guard.observe(usage or {}, priced_model, prices=prices,
                              actual_cost=actual_cost)
        return "budget" if guard.exceeded else None

    return observe


def _mixed_builder_estimate(cfg, workers, agents, seconds):
    """Summed builder estimate across mixed workers (each its own pricing).

    Every worker runs, so the reservation is the SUM of the per-worker
    estimates -- never the dsh-only figure.  ``cost_known`` is false when
    any worker's model has no price (the caller then refuses a paid phase
    under a ceiling instead of under-reserving).  Returns an
    ``estimate_phase_cost``-shaped dict.
    """
    total = 0.0
    known = True
    parts = []
    for w in workers or []:
        vendor = _mixed_worker_vendor(w)
        try:
            wagents = max(1, int(w.get("agents") or agents or 1))
        except (TypeError, ValueError):
            wagents = 1
        if vendor == "mimo":
            model = (_cfg_value(cfg, "mimo_default_model", "")
                     or model_policy.DEFAULT_MIMO_MODEL)
        elif vendor == "muse":
            model = (_cfg_value(cfg, "muse_default_model", "")
                     or model_policy.DEFAULT_MUSE_MODEL)
        elif vendor == "codex":
            model = "codex-subscription"
        else:
            model = (_cfg_value(cfg, "dsh_model", "")
                     or _cfg_value(cfg, "model", "")
                     or model_policy.DEFAULT_MODEL)
        _gmodel, table = _worker_price_table(cfg, vendor, model)
        prices = None
        for row in table.values():
            prices = row
            break
        if vendor == "codex":
            part = {"cost_usd": 0.0, "cost_known": True, "model": model,
                    "phase": "builder", "agents": wagents,
                    "basis": {"subscription": True}}
        else:
            part = budget_mod.estimate_phase_cost(
                model, "builder", wagents, seconds,
                prices={model: prices} if prices else {})
        parts.append({"vendor": vendor, "model": part.get("model"),
                      "agents": wagents, "cost_usd": part.get("cost_usd"),
                      "cost_known": part.get("cost_known")})
        if not part.get("cost_known") or part.get("cost_usd") is None:
            known = False
        else:
            try:
                total += _as_cost(part.get("cost_usd"))
            except (TypeError, ValueError):
                known = False
    return {"cost_usd": round(total, 6) if known else None,
            "cost_known": known and bool(workers),
            "basis": {"mixed_workers": parts},
            "model": "mixed:%s" % ",".join(
                str(p.get("model")) for p in parts),
            "phase": "builder",
            "agents": sum(int(p.get("agents") or 1) for p in parts)}


def _single_worker_for_target(target, agents):
    """Single-worker estimate input for a resolved builder-side target.

    Standalone (non-mixed) jobs carry no ``workers`` list; their paid
    phases must still be admitted with the ACTUAL worker's pricing, not
    the dsh fallback.  Returns ``None`` when no target is known (the
    caller keeps the legacy ``None`` estimate path).  Never raises.
    ``target`` may be a ModelTarget object, a dict spec, or a plain
    provider string.
    """
    try:
        if isinstance(target, str):
            provider, model, vendor = target.strip(), "", ""
        else:
            provider = str(_spec_field(target, "provider") or "").strip()
            model = str(_spec_field(target, "model") or "").strip()
            vendor = str(_spec_field(target, "vendor") or "").strip()
    except Exception:
        return None
    if not provider and not model:
        return None
    try:
        wagents = max(1, int(agents or 1))
    except (TypeError, ValueError):
        wagents = 1
    worker = {"provider": provider or "deepseek", "agents": wagents}
    if vendor:
        worker["vendor"] = vendor
    if model:
        worker["model"] = model
    return worker


def _worker_phase_estimate(cfg, workers, agents, seconds, phase):
    """Vendor-priced phase estimate for the workers that will actually run.

    R4A5 (R4A3 MiMo phase pricing): every paid phase -- builder, rescue,
    gate-revision -- is admitted (and reserved) with the SUM of the
    per-worker vendor-priced estimates, so a standalone MiMo builder no
    longer falls back to ``cfg.dsh_model``.  Single-worker jobs take the
    same path as mixed ones; an unpriced worker model yields
    ``cost_known`` False so the caller fails closed under a ceiling.
    An explicit per-worker ``model`` wins over the vendor default so
    the estimate prices the target that will actually run (codex stays
    subscription-billed regardless).
    """
    total = 0.0
    known = True
    parts = []
    for w in workers or []:
        vendor = _mixed_worker_vendor(w)
        try:
            wagents = max(1, int(w.get("agents") or agents or 1))
        except (TypeError, ValueError):
            wagents = 1
        explicit = ""
        try:
            explicit = str((w or {}).get("model") or "").strip()
        except Exception:
            explicit = ""
        if vendor == "codex":
            model = "codex-subscription"
        elif explicit:
            model = explicit
        elif vendor == "mimo":
            model = (_cfg_value(cfg, "mimo_default_model", "")
                     or model_policy.DEFAULT_MIMO_MODEL)
        elif vendor == "muse":
            model = (_cfg_value(cfg, "muse_default_model", "")
                     or model_policy.DEFAULT_MUSE_MODEL)
        else:
            model = (_cfg_value(cfg, "dsh_model", "")
                     or _cfg_value(cfg, "model", "")
                     or model_policy.DEFAULT_MODEL)
        if vendor == "mimo":
            model = _qualified_mimo_model(model, w.get("provider"))
        if vendor == "dsh" and phase.startswith("reviewer"):
            prices, _ = _prices_for(model, _reviewer_price_table(cfg))
        else:
            _gmodel, table = _worker_price_table(cfg, vendor, model)
            prices = next(iter(table.values()), None)
        if vendor == "codex":
            part = {"cost_usd": 0.0, "cost_known": True, "model": model,
                    "phase": phase, "agents": wagents,
                    "basis": {"subscription": True}}
        else:
            part = budget_mod.estimate_phase_cost(
                model, phase, wagents, seconds,
                prices={model: prices} if prices else {})
        parts.append({"vendor": vendor, "model": part.get("model"),
                      "agents": wagents, "cost_usd": part.get("cost_usd"),
                      "cost_known": part.get("cost_known")})
        if not part.get("cost_known") or part.get("cost_usd") is None:
            known = False
        else:
            try:
                total += _as_cost(part.get("cost_usd"))
            except (TypeError, ValueError):
                known = False
    if len(parts) == 1:
        model_name = str(parts[0].get("model"))
    else:
        model_name = "mixed:%s" % ",".join(
            str(p.get("model")) for p in parts)
    return {"cost_usd": round(total, 6) if known else None,
            "cost_known": known and bool(workers),
            "basis": {"mixed_workers": parts},
            "model": model_name,
            "phase": phase,
            "agents": sum(int(p.get("agents") or 1) for p in parts)}


def _cost_admit(run, cfg, ledger, phase, agents, seconds, job_budget,
                model=None, prices=None, estimate=None, builder_cost_floor=None):
    """Reserve a conservative phase estimate; return an error dict on refusal.

    A ledger that cannot be opened or read is fail-closed whenever *either* a
    whole-job or a daily ceiling exists; a transient lock error must not turn
    a daily-only run into an unbounded one.

    *estimate* (or *model*/*prices*) overrides the default dsh-model
    estimate: mixed builders pass :func:`_mixed_builder_estimate` so a
    MiMo/Muse phase is admitted -- and reserved -- with its own vendor
    pricing, never the configured dsh model.
    """
    daily_limit = getattr(cfg, "daily_limit_usd", None)
    has_ceiling = (job_budget.max_cost_usd is not None
                   or daily_limit is not None)
    if estimate is None:
        model = (model or getattr(cfg, "dsh_model", None)
                 or getattr(cfg, "model", None))
        if prices is None and phase.startswith("reviewer"):
            prices, _ = _prices_for(model, _reviewer_price_table(cfg))
        estimate = budget_mod.estimate_phase_cost(
            model, phase, agents, seconds,
            prices={model: prices} if prices is not None else None)
    if ledger is None:
        if has_ceiling:
            return {"error": "cost ledger unavailable; refusing a paid phase "
                             "under a ceiling", "estimate": estimate}
        return None
    spent_today = (lambda now=None: spend_mod.spend_today(cfg, now=now)) \
        if daily_limit is not None else 0.0
    prior_committed = 0.0
    prior_known = True
    try:
        try:
            before = ledger.snapshot(run["id"], limit=job_budget.max_cost_usd)
            prior_committed = float(before.get("committed") or 0.0)
            prior_known = bool(before.get("cost_known", True))
            first_phase = (prior_committed <= 0.0
                           and float(before.get("reserved") or 0.0) <= 0.0)
        except Exception:
            first_phase = False
            prior_known = False
        scope = {"builder_cost_floor": builder_cost_floor} if builder_cost_floor else {}
        if isinstance(seconds, (int, float)) and seconds > 0:
            scope["ttl"] = max(getattr(ledger, "ttl", 900), int(seconds) + 120)
        elif has_ceiling:
            scope["live_owner"] = {"pid": os.getpid(),
                                   "started": platforms.proc_start_time(os.getpid())}
        if daily_limit is not None:
            from .ledger import daily_cost_entries
            scope["saved_costs"] = lambda when: daily_cost_entries(cfg, when)
        reservation = ledger.reserve(
            run["id"], phase, estimate.get("cost_usd"),
            cost_known=bool(estimate.get("cost_known")),
            job_limit=job_budget.max_cost_usd,
            daily_limit=daily_limit,
            spent_today=spent_today,
            allow_overrun=(first_phase and bool(getattr(
                cfg, "allow_first_phase_overrun", False))), **scope)
    except (budget_mod.BudgetExceeded, budget_mod.CostUnknown) as exc:
        run.setdefault("cost_ledger_events", []).append({
            "phase": phase, "event": "refused", "reason": str(exc),
            "estimate": estimate})
        return {"error": str(exc), "estimate": estimate}
    except Exception as exc:
        # A lock timeout/corrupt ledger is a disk/state problem. With either
        # ceiling set the phase cannot be proven admissible, so fail closed
        # instead of spending.
        run["cost_ledger_error"] = api.redact_secrets(str(exc))
        if has_ceiling:
            return {"error": "cost ledger unavailable: %s" % exc,
                    "estimate": estimate}
        return None
    if reservation.get("overrun"):
        overrun = {
            "phase": phase,
            "estimate": estimate.get("cost_usd"),
            "limit": job_budget.max_cost_usd,
            "reason": ("first paid phase started above an unusually small "
                       "ceiling; its reservation is recorded and all later "
                       "phases are admitted strictly"),
        }
        run["admission_overrun"] = overrun
        run.setdefault("admission_overruns", []).append(overrun)
    try:
        run["cost_ledger"] = ledger.snapshot(
            run["id"], limit=job_budget.max_cost_usd,
            estimated=estimate.get("cost_usd"),
            cost_known=bool(estimate.get("cost_known")))
    except Exception as exc:
        run["cost_ledger_error"] = api.redact_secrets(str(exc))
    run.setdefault("cost_ledger_events", []).append({
        "phase": phase, "event": "reserved",
        "estimate": estimate.get("cost_usd"),
        "cost_known": estimate.get("cost_known"),
        "model": estimate.get("model"),
        "reservation": reservation.get("id")})
    return {"reservation": reservation, "estimate": estimate,
            "prior_committed": prior_committed, "prior_known": prior_known}


def _worker_started(execution):
    """Distinguish a stopped paid process from a rejected worker launch."""
    if not isinstance(execution, dict):
        return False
    if execution.get("stop_reason") in ("launch_error", "sandbox_unavailable"):
        return False
    return (execution.get("status") != "error"
            or execution.get("exit_code") is not None
            or execution.get("stop_reason") == "budget"
            or bool(execution.get("transport_session_id")))


def _settle_or_release_retry(run, ledger, phase, admission, execution,
                             job_budget, operation_id=None):
    """Settle or release one mixed retry reservation explicitly.

    Every admitted retry holds a ledger reservation; it is settled
    when the retry produced a finished execution and released
    otherwise (refused admission, failed spawn, error result).
    Never raises.
    """
    try:
        if ledger is None or job_budget is None:
            return None
        if isinstance(admission, dict) and admission.get("error"):
            return _cost_release(run, ledger, phase, job_budget, reservation_id=operation_id) if operation_id else None
        if operation_id and _worker_started(execution):
            try:
                return _cost_settle(run, ledger, phase, execution,
                                    job_budget,
                                    operation_id=operation_id)
            except Exception:
                return _cost_release(run, ledger, phase, job_budget, reservation_id=operation_id) if operation_id else None
        return _cost_release(run, ledger, phase, job_budget, reservation_id=operation_id) if operation_id else None
    except Exception as _exc:
        # R4A5 wave-2 F9: a failed settle/release must be observable
        # (store outage while settling).  Still never raises.
        try:
            print("[deepseek-mcp] warning: retry settle-or-release "
                  "failed for %r: %s" % (phase, _exc),
                  file=sys.stderr)
        except Exception:
            pass
        return None


def _cost_settle(run, ledger, phase, execution, job_budget,
                 operation_id=None):
    """Settle a finished phase and refresh the run's cost snapshot."""
    if ledger is None:
        return None
    known = bool((execution or {}).get("cost_known"))
    actual = ((execution or {}).get("estimated_cost_usd")
              if known or (execution or {}).get("known_cost_subtotal") else None)
    if actual is None:
        actual = (execution or {}).get("priced_cost_subtotal_usd")
    if actual is not None and execution.get("previously_settled_cost_usd"):
        actual = max(0.0, _as_cost(actual) - execution["previously_settled_cost_usd"])
    try:
        scope = {"reservation_id": operation_id} if phase == "builder-retry" and operation_id else {}
        result = ledger.settle(run["id"], actual, phase=phase,
                               cost_known=known, operation_id=operation_id, **scope)
    except Exception as exc:
        run["cost_ledger_error"] = api.redact_secrets(str(exc))
        return None
    try:
        run["cost_ledger"] = ledger.snapshot(
            run["id"], limit=job_budget.max_cost_usd, estimated=0.0,
            cost_known=known)
    except Exception as exc:
        run["cost_ledger_error"] = api.redact_secrets(str(exc))
    run.setdefault("cost_ledger_events", []).append({
        "phase": phase, "event": "settled",
        "actual": result.get("actual"), "cost_known": known,
        "released": result.get("released")})
    return result


def _cost_release(run, ledger, phase, job_budget, reservation_id=None):
    """Release a reservation whose phase was admitted but never started."""
    if ledger is None:
        return 0
    try:
        scope = {"reservation_id": reservation_id} if reservation_id else {}
        removed = ledger.release(run["id"], phase=phase, **scope)
        run["cost_ledger"] = ledger.snapshot(
            run["id"], limit=job_budget.max_cost_usd, estimated=0.0,
            cost_known=True)
        run.setdefault("cost_ledger_events", []).append({
            "phase": phase, "event": "released", "reason": "phase not started"})
        return removed
    except Exception as exc:
        run["cost_ledger_error"] = api.redact_secrets(str(exc))
        return 0


def _cost_budget_stop(run, cfg, checkpoint, message, history_runs=None,
                      trace=None, cancel_check=None):
    """Mark a paid phase refused by the reservation ledger and stop the run."""
    run["status"] = "budget_exceeded"
    run["stop_reason"] = "budget"
    run["status_detail"] = status_mod.STATUS_MEANING["budget_exceeded"]
    run["error"] = message
    run["job_budget"] = run.get("job_budget") or {}
    if checkpoint:
        try:
            checkpoint.interrupted(message)
        except Exception:
            pass
    path = _save_terminal(run, cfg, history_runs or [], trace, cancel_check)
    return path


def _health_record(board, component, execution, label=None):
    """Record one phase outcome; never raise because health is best effort."""
    try:
        if (execution or {}).get("status") == "ok":
            entry = board.record_success(component)
        else:
            entry = board.record_failure(
                component,
                health.classify_execution(execution),
                error=api.redact_secrets(
                    str((execution or {}).get("error") or
                        (execution or {}).get("stop_reason") or "")),
                retry_after=health.retry_after(
                    str((execution or {}).get("error") or "")))
        return entry
    except Exception:
        return None


def _health_attention(run, cfg, component, entry):
    """Emit one structured journal event when a component is quarantined."""
    if not entry or not entry.get("quarantined"):
        return None
    return _emit_run_event(
        run, cfg, "progress",
        health.structured_attention(component, entry, run_id=run.get("id")))


def _emit_convergence_attention(run, cfg, payload):
    """Append one needs_input convergence question (deduped on resume)."""
    log_obj = _run_event_log(run, cfg)
    if log_obj is None or not isinstance(payload, dict):
        return None
    question = payload.get("question")
    try:
        for event in reversed(log_obj.read_since(0)):
            if event.get("type") != "needs_input":
                continue
            prior = event.get("payload") or {}
            if prior.get("question") == question:
                return event
        return log_obj.append("needs_input", payload)
    except Exception:
        return None


def _health_block_attention(run, cfg, board, component, message=None):
    """Attention for a phase refused *before* it runs because it is already
    quarantined.  This branch does not record a new failure; it reports the
    persisted quarantine entry and is best effort."""
    try:
        entry = ((board.snapshot().get("components") or {}).get(component)
                 or {})
    except Exception:
        entry = {}
    entry = dict(entry)
    entry.setdefault("quarantined", True)
    return _emit_run_event(
        run, cfg, "progress",
        health.structured_attention(component, entry, run_id=run.get("id"),
                                    message=message))



def _review_resume_start(rounds, prior_reviews, prior_revisions):
    """Return ``(start_round, skip_review_round, review_status)`` on resume.

    Rounds are a prefix.  A score-missing review that already had real
    blocking defects consumes a revision phase, so a missing revision must
    resume at that revision (``skip_review_round``).  A score-missing review
    with no real blocking defect bought no revision, so it is a consumed
    round: resume moves to the next review instead of resurrecting a revision.
    """
    for number in range(1, int(rounds) + 1):
        review = prior_reviews.get(number)
        if review is None:
            return number, None, "disabled"
        # A review that failed or was interrupted before it produced a usable
        # report was never consumed. Re-run that round instead of treating the
        # failed phase as the predecessor of a missing revision.
        status = str(review.get("status") or "").strip().lower()
        if not review.get("accepted") and status not in (
                "ok", "done", "completed", "accepted"):
            return number, None, "disabled"
        if number in prior_revisions:
            continue
        unscored = (bool(review.get("score_missing"))
                    or (review.get("score") is None
                        and review.get("status") == "ok"))
        try:
            blocking = int(review.get("blocking_defects") or 0)
        except (TypeError, ValueError):
            blocking = 0
        if unscored and blocking == 0:
            continue
        return number, number, "disabled"
    return int(rounds) + 1, None, "stopped"


def _native_review_target(cfg, provider):
    vendor = reviewer_vendor.canonical_vendor(provider)
    if vendor == model_policy.MIMO_VENDOR:
        return model_policy.build_mimo_target(cfg)
    if vendor == model_policy.MUSE_VENDOR:
        return model_policy.build_muse_target(cfg)
    if vendor == model_policy.CODEX_VENDOR:
        return model_policy.build_codex_target(cfg)
    return None


def _review_model_spec(cfg, candidate):
    """Bind a native reviewer to its own provider before eligibility or execution."""
    provider = str(candidate.get("provider") or "")
    model = str(candidate.get("model") or "")
    if model:
        target = model_policy.resolve_target(cfg, provider, model,
                                             source="reviewer", allow_legacy=True)
    else:
        target = _native_review_target(cfg, provider)
    if target is not None and candidate.get("patch") and any(
            check(cfg, target=target, dsh_bin=candidate.get("dsh_bin"))
            for check in (_is_mimo_execution, _is_muse_execution, _is_codex_execution)):
        raise model_policy.BuilderModelError(
            "reviewer_patch_unsupported", "A native reviewer cannot load a Harness patch")
    if target is None:
        if candidate.get("legacy_wrapper"):
            binary = candidate.get("dsh_bin") or cfg.get("dsh_bin")
            for name, predicate in (("codex", _is_codex_bin), ("mimo", _is_mimo_bin),
                                    ("muse", _is_muse_bin)):
                if predicate(binary):
                    if candidate.get("patch"):
                        raise model_policy.BuilderModelError(
                            "reviewer_patch_unsupported", "A native reviewer cannot load a Harness patch")
                    if (reviewer_vendor.vendor_identity(name)
                            != reviewer_vendor.vendor_identity(candidate.get("vendor"))):
                        raise model_policy.BuilderModelError(
                            "reviewer_vendor_mismatch", "Reviewer wrapper names a different worker")
                    return _native_review_target(cfg, name)
            return None
        raise model_policy.BuilderModelError("reviewer_model_required",
                                             "Configure a model for this reviewer")
    expected = reviewer_vendor.vendor_identity(candidate.get("vendor"))
    actual = reviewer_vendor.vendor_identity(target.vendor or target.provider)
    if expected and actual and expected != actual:
        raise model_policy.BuilderModelError("reviewer_vendor_mismatch",
                                             "Reviewer vendor differs from the resolved model")
    return target


def _preflight_probe_spec(cfg, target, dsh_bin=None):
    """Probe-model target for a MiMo readiness ping; None for other vendors.

    MiMo probes/pings run ``mimo_probe_model`` (``xiaomi/mimo-v2.6-flash``)
    via ``reviewer_backup.probe_model``; every other vendor keeps its
    existing preflight model, so the dsh path stays byte-identical.
    """
    if _is_codex_execution(cfg, target=target, dsh_bin=dsh_bin):
        # Codex preflights reuse the candidate model: subscription billing
        # (ChatGPT) meters no per-model dollars, so no probe-model swap.
        return None
    if not _is_mimo_execution(cfg, target=target, dsh_bin=dsh_bin):
        return None
    try:
        model = reviewer_backup_mod.probe_model(target, cfg)
    except Exception:
        model = None
    if not model:
        return None
    provider = _spec_field(target, "provider") or "mimo"
    vendor = _spec_field(target, "vendor") or "Xiaomi (MiMo)"
    try:
        return model_policy.ModelTarget(
            provider=provider, model=str(model), vendor=vendor,
            base_url="", api="", api_key_env="MIMO_API_KEY",
            source="reviewer")
    except Exception:
        return None


def _is_crosscheck_crew_conflict(exc):
    """True when *exc* is W6's CrosscheckCrewVendorConflict."""
    cls = getattr(crosscheck_mod, "CrosscheckCrewVendorConflict", None)
    if cls is not None and isinstance(exc, cls):
        return True
    return type(exc).__name__ == "CrosscheckCrewVendorConflict"


def _resolve_target(cfg, provider="", model="", source="config",
                    allow_legacy=False):
    """``model_policy.resolve_target`` with provider-alias normalization.

    Brief P: ``"meta"`` (``muse_worker.MUSE_PROVIDER_ID``) is an alias of the
    Muse provider, so ``builder_provider "meta"`` resolves exactly like
    ``"muse"`` instead of failing ``builder_model_provider_unknown``.
    """
    try:
        from . import config as _cfg_mod
    except Exception:
        _cfg_mod = None
    if _cfg_mod is not None:
        try:
            provider = _cfg_mod.canonical_provider(provider)
        except Exception:
            pass
    return model_policy.resolve_target(
        cfg, provider, model, source=source, allow_legacy=allow_legacy)


def _contributor_ok(cfg, args=None):
    """True when `-contributor` Muse models are explicitly allowed."""
    try:
        if isinstance(args, dict) and args.get("muse_contributor_ok") is not None:
            return bool(args.get("muse_contributor_ok"))
    except Exception:
        pass
    try:
        if hasattr(cfg, "get"):
            return bool(cfg.get("muse_contributor_ok", False))
        return bool(getattr(cfg, "muse_contributor_ok", False))
    except Exception:
        return False


def _refuse_contributor_without_optin(cfg, args, builder_target):
    """Refuse a `-contributor` Muse builder without explicit opt-in.

    Raises :class:`~model_policy.BuilderModelError` with a clear message
    naming the model, the privacy reason, and the opt-in.  Non-contributor
    models and non-Muse targets pass silently; the default stays refused.
    """
    try:
        model = _spec_field(builder_target, "model") or ""
    except Exception:
        return
    if not str(model).lower().endswith("-contributor"):
        return
    try:
        is_muse = _is_muse_execution(cfg, target=builder_target)
    except Exception:
        is_muse = False
    if not is_muse:
        return
    if _contributor_ok(cfg, args):
        return
    raise model_policy.BuilderModelError(
        "muse_contributor_refused",
        "model %s is a contributor model: contributor mode may share "
        "prompts with Meta. Set muse_contributor_ok=true (per job or "
        "config) to approve, or pick a non-contributor model." % model)


def _builder_component(cfg, builder_target):
    """Health-board component for the builder phase, per vendor (brief P).

    A DeepSeek ``no_balance`` quarantine must not block Muse jobs (and vice
    versa), so worker builders quarantine under their own component while
    the dsh default keeps the historical ``"builder"`` name.
    """
    try:
        if builder_target is not None and _is_muse_execution(
                cfg, target=builder_target):
            return "builder:muse"
        if builder_target is not None and _is_mimo_execution(
                cfg, target=builder_target):
            return "builder:mimo"
        if builder_target is not None and _is_codex_execution(
                cfg, target=builder_target):
            return "builder:codex"
    except Exception:
        pass
    return "builder"


def _optional_paid_setup_allowed(run, cfg):
    envelope = (run or {}).get("authority") or {}
    return (envelope.get("job_max_cost_usd") is None
            and getattr(cfg, "daily_limit_usd", None) is None)


def _ensure_muse_probe(run, cfg, cancel_check=None):
    """Run the Muse real sub-agent concurrency probe once per job and record it on *run*."""
    from . import muse_worker as _mw
    if isinstance(run, dict) and isinstance(
            run.get("muse_concurrency_probe"), dict):
        return run["muse_concurrency_probe"]
    if not _optional_paid_setup_allowed(run, cfg):
        return dict(_mw.read_muse_limit(cfg), probe_ok=False)
    try:
        probed = _mw.probe_muse_limit(
            cfg, cancel_check=cancel_check)
    except Exception as exc:
        fallback = _mw.read_muse_limit(cfg)
        probed = {
            "limit": int(fallback.get("limit")
                         or concurrency.FALLBACK_CONCURRENCY),
            "source": str(fallback.get("source") or "default"),
            "vendor": "muse",
            "probe_ok": False,
            "probe_failed": True,
            "probe_error": str(exc),
            "estimated_cost_usd": 0.0,
            "cost_known": True,
            "tokens_in": 0,
            "tokens_out": 0,
        }
    if isinstance(run, dict):
        run["muse_concurrency_probe"] = probed
        if probed.get("probe_failed"):
            run["muse_concurrency_probe_failed"] = True
            run["muse_concurrency_probe_error"] = probed.get("probe_error")
        if run.get("id"):
            try:
                ledger = budget_mod.CostLedger(cfg.state_dir)
                _cost_settle(run, ledger, "muse-concurrency", probed,
                             budget_mod.JobBudget(None, None),
                             operation_id="muse-concurrency")
            except Exception as exc:
                run["cost_ledger_error"] = api.redact_secrets(str(exc))
    return probed


def _detect_worker_concurrency(cfg, target=None, *, run=None,
                               workspace=None, cancel_check=None,
                               allow_probe=True, vendor_override=None):
    """Detect the sub-agent concurrency limit for the actual worker vendor (Section O)."""
    vendor = (str(vendor_override).strip().lower()
              if vendor_override
              else _prompt_vendor_for_target(cfg, target))
    if vendor in ("mimo", "xiaomi"):
        try:
            from . import mimo_concurrency
            info = mimo_concurrency.read_mimo_limit(
                cfg, project_dir=str(workspace) if workspace else None)
            return {
                "limit": int(info.get("limit")
                             or concurrency.FALLBACK_CONCURRENCY),
                "source": str(info.get("source") or "default"),
                "vendor": "mimo",
                "path": info.get("path"),
            }
        except Exception as exc:
            return {
                "limit": concurrency.FALLBACK_CONCURRENCY,
                "source": "fallback",
                "vendor": "mimo",
                "probe_error": str(exc),
            }
    if vendor in ("muse", "meta"):
        if allow_probe:
            probed = _ensure_muse_probe(run, cfg, cancel_check=cancel_check)
            return dict(probed)
        try:
            from . import muse_worker as _mw
            info = _mw.read_muse_limit(cfg)
            return {
                "limit": int(info.get("limit")
                             or concurrency.FALLBACK_CONCURRENCY),
                "source": str(info.get("source") or "default"),
                "vendor": "muse",
                "path": info.get("path"),
            }
        except Exception as exc:
            return {
                "limit": concurrency.FALLBACK_CONCURRENCY,
                "source": "fallback",
                "vendor": "muse",
                "probe_error": str(exc),
            }
    if vendor in ("codex", "openai"):
        try:
            from . import codex_worker as _cw
            info = _cw.read_codex_limit(cfg)
            return {
                "limit": int(info.get("limit")
                             or concurrency.FALLBACK_CONCURRENCY),
                "source": str(info.get("source") or "default"),
                "vendor": "codex",
                "path": info.get("path"),
            }
        except Exception as exc:
            return {
                "limit": concurrency.FALLBACK_CONCURRENCY,
                "source": "fallback",
                "vendor": "codex",
                "probe_error": str(exc),
            }
    try:
        detected = concurrency.detect(cfg, allow_probe=allow_probe)
        if isinstance(detected, dict) and "vendor" not in detected:
            detected = dict(detected, vendor="dsh")
        return detected
    except Exception as exc:
        return {
            "limit": concurrency.FALLBACK_CONCURRENCY,
            "source": "fallback",
            "vendor": "dsh",
            "probe_error": str(exc),
        }


def _phase_component(phase, target=None, cfg=None):
    """Health-board component for a builder-side phase, per vendor (P).

    ``rescue``/``revision`` (and any future builder-side phase)
    quarantine under the ACTUAL worker's component so a dsh
    ``no_balance`` quarantine never blocks a later Muse phase (and
    vice versa).  The dsh default keeps the historical bare phase
    name.  ``target`` may be a builder target spec or a plain
    provider string.

    String targets resolve through ``concurrency.normalise_vendor``
    (exact, alias-aware: "Meta" unifies with "muse"; unknown
    non-empty names keep their OWN bucket and never collapse into
    the shared dsh bucket).  Dict/object specs get the same rule via
    their ``provider``/``vendor`` keys once the known-vendor arms
    miss, so an unknown (or future) provider never shares the dsh
    bucket either.
    """
    phase = str(phase or "builder")
    vendor = ""
    try:
        from . import concurrency as _w2_conc
        _norm = _w2_conc.normalise_vendor
    except Exception:
        _norm = None
    try:
        if isinstance(target, str):
            normed = target.strip().lower()
            if _norm is not None:
                normed = _norm(target) or normed
            if normed == "dsh":
                vendor = ""
            elif normed:
                vendor = normed
        elif target is not None and cfg is not None:
            if _is_muse_execution(cfg, target=target):
                vendor = "muse"
            elif _is_mimo_execution(cfg, target=target):
                vendor = "mimo"
            elif _is_codex_execution(cfg, target=target):
                vendor = "codex"
        if not vendor and target is not None and not isinstance(
                target, str):
            # R4A5 wave-2: a spec/object target naming an unknown (or
            # future) provider keeps its OWN bucket -- it must never
            # collapse into the shared dsh bucket (same defect class
            # as the P quarantine fix).  Needs no cfg: pure key
            # extraction, so it also covers cfg=None callers.
            try:
                _raw = (_spec_field(target, "provider")
                        or _spec_field(target, "vendor"))
            except Exception:
                _raw = ""
            _normed = (_norm(_raw) if _norm is not None else None)
            _normed = _normed or str(_raw or "").strip().lower()
            if _normed and _normed != "dsh":
                vendor = _normed
    except Exception:
        pass
    if not vendor:
        return phase
    return "%s:%s" % (phase, vendor)


def _select_crosscheck_crew(run, cfg, args, builder_target):
    """Resolve the crosscheck crew target and record it on the run.

    Brief A.17 (replaces the 3.15.0 auto-different-vendor rule): same-vendor
    crosscheck inside one environment is the default and allowed — the
    crosscheck crews run on the BUILDER's own target unless an explicit
    cross-vendor crew (``crosscheck_crew_provider``/``crosscheck_crew_model``)
    is configured.  Returns the crew target, or ``None`` when unavailable.

    An explicit crew-vendor conflict still fails the run here -- before any
    paid execution -- with ``crosscheck_crew_vendor_conflict``.
    """
    def _cfg_text(name):
        try:
            if hasattr(cfg, "get"):
                return str(cfg.get(name) or "").strip()
            return str(getattr(cfg, name, "") or "").strip()
        except Exception:
            return ""
    explicit_crew = bool(
        str(args.get("crosscheck_crew_provider") or "").strip()
        or str(args.get("crosscheck_crew_model") or "").strip()
        or _cfg_text("crosscheck_crew_provider")
        or _cfg_text("crosscheck_crew_model"))
    if not explicit_crew and builder_target is not None:
        record = {
            "provider": _spec_field(builder_target, "provider"),
            "model": _spec_field(builder_target, "model"),
            "vendor": _spec_field(builder_target, "vendor"),
            "builder_vendor": _spec_field(builder_target, "vendor"),
            "different_vendor": False,
            "default": "builder",
        }
        run["crosscheck_crew"] = record
        return builder_target
    select = getattr(crosscheck_mod, "select_crew_target", None)
    if select is None:
        return None
    try:
        crew = select(cfg, args, builder_target)
    except Exception as exc:
        if _is_crosscheck_crew_conflict(exc):
            run.update(
                status="error", seconds=0,
                stop_reason="crosscheck_crew_vendor_conflict",
                error=("crosscheck: the checker crew must be a different "
                       "vendor than the builder: %s" % (exc,)),
                status_detail=str(getattr(exc, "reason", "") or exc))
        else:
            run.update(
                status="error", seconds=0,
                stop_reason="crosscheck_error",
                error="crosscheck crew selection failed: %s" % (exc,),
                status_detail=str(exc))
        path = save_run(run, cfg)
        _finalize_work(run, cfg)
        raise RuntimeError(run["error"] + _saved_note(run, path))
    if not isinstance(crew, dict):
        return None
    record = dict(crew)
    record.setdefault(
        "builder_vendor", _spec_field(builder_target, "vendor"))
    record.setdefault(
        "different_vendor",
        bool(record.get("vendor"))
        and record.get("vendor") != record.get("builder_vendor"))
    run["crosscheck_crew"] = record
    provider = str(record.get("provider") or "")
    model = str(record.get("model") or "")
    if not provider and not model:
        return None
    try:
        return _resolve_target(
            cfg, provider, model, source="crew", allow_legacy=True)
    except Exception:
        return model_policy.ModelTarget(
            provider=provider, model=model,
            vendor=str(record.get("vendor") or ""),
            base_url="", api="",
            api_key_env="DEEPSEEK_API_KEY", source="crew")




# ---- 3.15.1 W1-S5: mixed-team dispatch (A.2) + dual-vendor lifecycle (A.3)
# + result header cost (C.3) + honest transport (C.4) -------------------------


def _result_cost_header(run):
    """Format the cost segment of the result header (3.15.1 C.3).

    Uses the record's cost fields whenever they exist (cost + source) instead
    of claiming ``unknown (no session log)``; only falls back to ``unknown``
    when the record truly has no cost.  Subscription-billed vendors
    (Codex) render as ``subscription``, never 0 and never unknown.
    """
    if run.get("cost_source") == "subscription":
        return (" | cost: subscription (tokens recorded, "
                "no metered dollars)")
    if run.get("cost_source") == "session_logs":
        cost_text = ("$%s" % api.fmt_cost(run.get("estimated_cost_usd"))
                     if run.get("estimated_cost_usd") is not None else "unknown")
        return (" | tokens: in %s uncached + cache %s / out %s | est. cost %s"
                % (run.get("tokens_in"), run.get("cache_read_tokens"),
                   run.get("tokens_out"), cost_text))
    if run.get("estimated_cost_usd") is not None:
        source = str(run.get("cost_source") or "record")
        return " | cost: %s (%s)" % (api.fmt_cost(run["estimated_cost_usd"]),
                                     source)
    return " | cost: unknown (%s)" % (run.get("usage_unknown_reason")
                                      or "no session log")


def _record_transport(localns):
    """Honest transport/vendor label for a run record (3.15.1 C.4).

    Detects a MiMo/Muse/Codex worker from
    ``transport_name``/``target``/``model_spec`` and returns ``"mimo"`` /
    ``"muse"`` / ``"codex"`` for those; otherwise the effective dsh
    transport (``"headless"`` or ``"sdk"``).
    """
    name = str(localns.get("transport_name") or "").strip().lower()
    if name in ("mimo", "mimo-code", "mimo_code", "mimo_code_cli"):
        return "mimo"
    if name in ("muse", "muse_code", "meta"):
        return "muse"
    if name in ("codex", "codex_cli"):
        return "codex"
    target = localns.get("target")
    if target is not None:
        prov = str(getattr(target, "provider", "")
                   or _spec_field(target, "provider") or "").strip().lower()
        vend = str(getattr(target, "vendor", "") or "").strip().lower()
        if "mimo" in prov or "mimo" in vend:
            return "mimo"
        if "muse" in prov or "muse" in vend or "meta" in prov:
            return "muse"
        if "codex" in prov or "codex" in vend:
            return "codex"
    model_spec = localns.get("model_spec")
    if model_spec is not None:
        prov = str(getattr(model_spec, "provider", "") or "").strip().lower()
        if "mimo" in prov:
            return "mimo"
        if "muse" in prov or "meta" in prov:
            return "muse"
        if "codex" in prov:
            return "codex"
    if name in ("sdk", "auto"):
        return "sdk"
    return "headless"


def parse_workers(args, cfg=None):
    """Parse the ``workers`` job field (3.15.1 A.2).

    ``workers: [{"provider": "mimo", "agents": 8}, {"provider": "deepseek",
    "agents": 8}]``.  Returns a list of dicts with ``provider``, ``agents``,
    ``vendor`` (``"mimo"``, ``"muse"``, ``"codex"`` or ``"dsh"``) and an
    empty ``slices`` list.  Jobs without ``workers`` return ``[]`` and
    behave exactly as today.
    """
    raw = (args or {}).get("workers")
    if raw is None and cfg is not None:
        raw = cfg.get("workers")
    if not raw:
        return []
    try:
        from . import config as _cfg_mod
    except Exception:
        _cfg_mod = None
    workers = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        provider = str(entry.get("provider") or "").strip().lower()
        if not provider:
            continue
        if _cfg_mod is not None:
            try:
                provider = _cfg_mod.canonical_provider(provider)
            except Exception:
                pass
        if "mimo" in provider:
            vendor = "mimo"
        elif "muse" in provider or "meta" in provider:
            vendor = "muse"
        elif "codex" in provider:
            vendor = "codex"
        else:
            vendor = "dsh"
        try:
            agents = int(entry.get("agents") or 1)
        except (TypeError, ValueError):
            agents = 1
        workers.append({
            "provider": provider,
            "agents": max(1, agents),
            "vendor": vendor,
            "slices": list(entry.get("slices") or []),
        })
    return workers


def split_slices_for_workers(workers, slices):
    """Distribute slices disjointly across vendor workers (round-robin).

    Each vendor process receives a disjoint subset of PLAN.json/SLICES so both
    vendor groups can run at the same time without write-set collisions.
    """
    if not workers:
        return workers
    for idx, sl in enumerate(slices or []):
        workers[idx % len(workers)]["slices"].append(sl)
    return workers


def merge_vendor_results(results):
    """Merge per-vendor execution results into one combined result (A.2).

    One vendor failing does NOT kill the other: the combined status is
    ``"partial"`` when at least one vendor succeeded, ``"error"`` only when
    every vendor failed.  Per-vendor cost/usage is preserved in
    ``per_vendor`` and summed into the top-level totals.
    """
    counted = [res for res in (results or []) if isinstance(res, dict)]
    merged = {"status": "ok", "answers": [], "errors": [],
              "per_vendor": [], "transport": "mixed"}
    for res in counted:
        vendor = (res.get("vendor") or res.get("transport") or "unknown")
        merged["per_vendor"].append({
            "vendor": vendor,
            "status": res.get("status"),
            "estimated_cost_usd": res.get("estimated_cost_usd"),
            "cost_source": res.get("cost_source"),
            "tokens_in": res.get("tokens_in"),
            "tokens_out": res.get("tokens_out"),
            "error": res.get("error"),
        })
        if res.get("status") == "error":
            merged["errors"].append({"vendor": vendor, "error": res.get("error")})
        if res.get("answer"):
            merged["answers"].append({"vendor": vendor, "answer": res["answer"]})
    merged.update(_sum_executions(counted))
    # R7-F3/F4: only dict results count.  An empty (or all-skipped)
    # input is an error, never a vacuous ok; skipped non-dict entries
    # must not dilute an all-failed merge into partial.  R11 c2-F1:
    # counted dicts whose status is all "skipped" carry no answers and
    # no errors either, so they error too instead of a vacuous ok.
    if not counted:
        merged["status"] = "error"
        merged["errors"].append({"vendor": "none",
                                 "error": "no vendor results to merge"})
    elif merged["errors"] and len(merged["errors"]) == len(counted):
        merged["status"] = "error"
    elif merged["errors"]:
        merged["status"] = "partial"
    elif all(res.get("status") == "skipped" for res in counted):
        merged["status"] = "error"
        merged["errors"].append({"vendor": "none",
                                 "error": "all vendor results skipped"})
    return merged


def real_vendor_of(res):
    """Vendor that ACTUALLY executed, from execution evidence on *res*.

    ``res["transport"]`` is hard evidence of what ran (``sdk``/``headless``/
    ``dsh`` mean the dsh process ran; ``mimo`` means the mimo binary ran);
    ``res["vendor"]`` is the vendor of the effective model target.  Transport
    evidence wins over the (possibly forced) model label.  Returns
    ``"mimo"``, ``"muse"``, ``"codex"``, ``"dsh"``, the raw lowercased
    vendor, or ``"unknown"`` when the result carries no execution
    evidence at all (the caller must not invent one).
    """
    if not isinstance(res, dict):
        return "unknown"
    transport = str(res.get("transport") or "").strip().lower()
    vendor = str(res.get("vendor") or "").strip().lower()
    if transport in ("sdk", "headless", "dsh", "deepseek"):
        return "dsh"
    if transport in ("muse", "muse_code"):
        return "muse"
    if transport in ("codex", "codex_cli"):
        return "codex"
    if "mimo" in transport:
        return "mimo"
    if "muse" in transport:
        return "muse"
    if "codex" in transport:
        return "codex"
    if "mimo" in vendor or "xiaomi" in vendor:
        return "mimo"
    if "muse" in vendor or "meta" in vendor:
        return "muse"
    if "codex" in vendor:
        return "codex"
    if vendor in ("dsh", "deepseek") or "deepseek" in vendor:
        return "dsh"
    if vendor:
        return vendor
    return "unknown"


class MixedJobUnsplittable(RuntimeError):
    """Mixed job refused: no split with disjoint write sets is possible."""


def _normalise_slice_path(value):
    v = str(value or "").strip().strip("`'\"").replace("\\", "/")
    while v.startswith("./"):
        v = v[2:]
    v = v.rstrip(",;:").strip()
    if v and v != "/":
        v = v.rstrip("/")
    if not v:
        return ""
    # Canonicalize so `src/a.py` and `src/../src/a.py` compare equal:
    # collapse `.`, `..` and duplicate separators (posix-style, since
    # write sets are repo-relative with `/` separators).
    try:
        v = posixpath.normpath(v)
    except Exception:
        pass
    if v in (".", ""):
        return ""
    return v


def slice_write_set(sl):
    """Write set of one slice (PLAN.json dict, or a name-only string slice)."""
    if isinstance(sl, dict):
        raw = (sl.get("write_set") or sl.get("files") or sl.get("writes") or [])
    elif sl is None:
        raw = []
    else:
        raw = [sl]
    out = []
    for p in raw:
        p = _normalise_slice_path(p)
        if p and p not in out:
            out.append(p)
    return sorted(out)


def _paths_overlap(first, second):
    """True when two canonical write-set paths overlap.

    Equal paths overlap, and a directory path covers everything under it,
    so ``src`` overlaps ``src/a.py`` (a slice writing the directory would
    collide with a slice writing a file inside it).
    """
    if not first or not second:
        return False
    if first == second:
        return True
    return (second.startswith(first + "/")
            or first.startswith(second + "/"))


def _assignment_key(path):
    """Reserve equivalent spellings across supported worker filesystems."""
    return unicodedata.normalize("NFC", path).casefold()


def write_sets_disjoint(slices):
    """True iff no file is claimed by two slices (dirs cover contents)."""
    seen = []
    for sl in slices or []:
        for path in slice_write_set(sl):
            for other in seen:
                if _paths_overlap(_assignment_key(path), _assignment_key(other)):
                    return False
            seen.append(path)
    return True


def worker_partitions_disjoint(workers):
    """True iff every worker's union write set is disjoint from the others.

    Slices are disjoint by construction after ``_validate_partition``, but a
    worker-level check protects the merge against slices assigned twice or
    to no worker.  Directory entries cover their contents (``src`` overlaps
    ``src/a.py``).
    """
    seen = []
    for w in workers or []:
        owned = []
        for sl in w.get("slices") or []:
            owned.extend(slice_write_set(sl))
        for path in owned:
            for other in seen:
                if _paths_overlap(_assignment_key(path), _assignment_key(other)):
                    return False
            seen.append(path)
    return True


def _snapshot_workspace_files(workspace):
    """Map every file under *workspace* to ``(size, mtime_ns)``.

    Taken once BEFORE the mixed worker threads start, so the per-worker
    diff below can tell files the worker actually produced apart from
    files that pre-date dispatch.  Never raises (an empty snapshot only
    makes every file look new).
    """
    snap = {}
    try:
        base = Path(workspace or ".")
    except Exception:
        return snap
    try:
        root = base.resolve()
    except Exception:
        try:
            root = Path(os.path.abspath(str(base)))
        except Exception:
            return snap
    try:
        for path in root.rglob("*"):
            try:
                if not path.is_file():
                    continue
                try:
                    rel = path.relative_to(root).as_posix()
                except Exception:
                    continue
                stat = path.stat()
                snap[rel] = (stat.st_size, stat.st_mtime_ns)
            except Exception:
                continue
    except Exception:
        pass
    return snap


def _realpath_str(path):
    """Resolved absolute string for *path*; "" when unresolvable."""
    try:
        return os.path.realpath(os.path.abspath(str(path or "")))
    except Exception:
        return ""


def _resolved_within(path, root):
    """True when *path* resolves inside *root* (no symlink escape).

    Both sides are resolved with :func:`os.path.realpath`, so a
    repo-relative entry that is (or passes through) a symlink pointing
    outside the tree is rejected even though it looks contained
    lexically.  Never raises.
    """
    try:
        real = os.path.realpath(os.path.abspath(str(path or "")))
        base = os.path.realpath(os.path.abspath(str(root or "")))
    except Exception:
        return False
    if not real or not base:
        return False
    return real == base or real.startswith(base + os.sep)


def _is_noise_rel(rel):
    """True for worker-root files that are never evidence of work.

    Adapter session logs, caches and editor trash live under dot-dirs
    or carry tooling suffixes; they must neither satisfy a worker's
    assignment nor count as foreign writes.
    Noise rels are excluded from fresh/foreign-write evidence
    only: deletions are always verified, so removing a baseline
    noise file fails exactly like any other deletion.
    """
    low = str(rel or "").replace("\\", "/").lower()
    if not low or low.startswith((".", "/")):
        return True
    parts = low.split("/")
    if any(part.startswith(".") for part in parts):
        return True
    base = parts[-1]
    if base in (".ds_store",):
        return True
    return base.endswith((".pyc", ".pyo", ".tmp", ".log"))


def _hash_worker_file(path):
    """Hex sha256 of a worker-tree file; None when unreadable. Never raises."""
    try:
        digest = hashlib.sha256()
        with open(str(path), "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except Exception:
        return None


def _snapshot_worker_files(root):
    """Like :func:`_snapshot_workspace_files` but content-hashed.

    Each file maps to ``(size, mtime_ns, sha256)`` so a rewrite that
    preserves size and mtime is still detected, and a baseline entry
    missing from a later snapshot is a deletion (see
    :func:`_verify_worker_writes`).  Link and special entries are
    recorded (never resolved, never skipped) so the verifier sees
    every file-type change; a worker must not satisfy its assignment
    -- or smuggle a merge -- through a link, wherever it points.
    Regular files whose resolved path escapes *root* are skipped.
    Never raises.
    """
    snap = {}
    try:
        base = _realpath_str(root) or os.path.abspath(str(root or "."))
    except Exception:
        return snap
    try:
        iterator = Path(base).rglob("*")
    except Exception:
        return snap
    try:
        for path in iterator:
            try:
                try:
                    _is_link = path.is_symlink()
                except Exception:
                    continue
                try:
                    rel = path.relative_to(base).as_posix()
                except Exception:
                    continue
                if any(part.casefold() == ".git" for part in rel.split("/")):
                    continue
                if _is_link:
                    # A link entry is recorded, never resolved and never
                    # skipped: the verifier must see (and refuse) it.
                    try:
                        _link_target = os.readlink(path)
                    except Exception:
                        _link_target = None
                    snap[rel] = ("symlink", str(_link_target), None)
                    continue
                try:
                    _is_reg = path.is_file()
                except Exception:
                    continue
                if not _is_reg:
                    # Directories hold no mergeable content; any other
                    # non-regular entry (fifo, socket, device) is recorded
                    # so the verifier sees the file-type change.
                    try:
                        _is_dir = path.is_dir()
                    except Exception:
                        continue
                    if _is_dir:
                        continue
                    snap[rel] = ("special", None, None)
                    continue
                if not _resolved_within(str(path), base):
                    continue
                try:
                    stat = path.stat()
                except Exception:
                    continue
                if stat.st_nlink > 1:
                    snap[rel] = ("special", None, None)
                    continue
                snap[rel] = (stat.st_size, stat.st_mtime_ns,
                             _hash_worker_file(path))
            except Exception:
                continue
    except Exception:
        pass
    return snap


def _is_reparse(path):
    """True for a symlink or any OS reparse point (never follows)."""
    try:
        return bool(platforms.reparse_point(str(path)))
    except Exception:
        try:
            return bool(os.path.islink(str(path)))
        except Exception:
            return False


def _workspace_outside_link(workspace):
    """Repo-relative path of a link resolving outside *workspace*, else None.

    Pre-dispatch scan: any entry of the shared workspace that is (or
    passes through) a symlink resolving outside the tree would copy
    out-of-workspace content into a vendor's private tree, so the
    dispatch is refused before any worker tree is seeded.  Never raises.
    """
    try:
        base = _realpath_str(workspace) or os.path.abspath(
            str(workspace or "."))
    except Exception:
        return None
    if not base or not os.path.isdir(base):
        return None
    try:
        for current, dirs, files in os.walk(base, followlinks=False):
            for name in list(dirs) + list(files):
                if name == ".git":
                    continue
                full = os.path.join(current, name)
                try:
                    if not _is_reparse(full):
                        continue
                    if not os.path.islink(full) or not _resolved_within(
                            full, base):
                        try:
                            return os.path.relpath(full, base).replace(
                                os.sep, "/")
                        except Exception:
                            return str(full)
                except Exception:
                    continue
    except Exception:
        return None
    return None


def _init_worker_git(directory):
    """Create worker-owned metadata without importing hooks, pointers or remotes."""
    subprocess.run(["git", "init", "--quiet", "--template=", str(directory)],
                   env=worker_env.child_env("git"), check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _copy_tree_checked(base, dest):
    """Copy *base* to *dest*, preserving Git and safe in-tree symlinks.

    Single pass: every entry is examined with lstat-style calls and acted
    on immediately, so a path swapped to a link mid-copy is not
    followed through the copy path (links are recreated, never
    followed; regular files are opened with O_NOFOLLOW where the OS
    offers it, and on platforms without it a swap between the check
    and the open can still race).  Escaping links and
    non-symlink reparse points refuse the whole copy at the point of
    copying.  Any failure raises: a partial tree must never satisfy a
    worker.
    """
    try:
        os.makedirs(dest, exist_ok=True)
    except Exception as exc:
        raise MixedJobUnsplittable(
            "refused: cannot create isolated worker tree %r: %s"
            % (dest, exc))
    try:
        real_base = os.path.realpath(base)
        real_dest = os.path.realpath(dest)
    except Exception as exc:
        raise MixedJobUnsplittable(
            "refused: cannot resolve an isolated worker tree: %s" % exc)
    _no_follow = getattr(os, "O_NOFOLLOW", 0)
    stack = [(base, dest)]
    while stack:
        src_dir, out_dir = stack.pop()
        try:
            entries = list(os.scandir(src_dir))
        except Exception as exc:
            raise MixedJobUnsplittable(
                "refused: cannot read the shared workspace: %s" % exc)
        for entry in entries:
            try:
                src = entry.path
                out = os.path.join(out_dir, entry.name)
                if entry.name.casefold() == ".git":
                    _init_worker_git(out_dir)
                    continue
                if entry.is_symlink():
                    try:
                        target_text = os.readlink(src)
                    except OSError as exc:
                        raise MixedJobUnsplittable(
                            "refused: cannot read link %r: %s"
                            % (entry.name, exc))
                    if not _resolved_within(src, real_base):
                        raise MixedJobUnsplittable(
                            "refused: workspace link %r resolves outside "
                            "the workspace" % (entry.name,))
                    if os.path.isabs(target_text):
                        rel = os.path.relpath(os.path.realpath(src),
                                              real_base)
                        if rel == ".." or rel.startswith(".." + os.sep):
                            raise MixedJobUnsplittable(
                                "refused: workspace link %r resolves "
                                "outside the workspace" % (entry.name,))
                        target_text = os.path.join(real_dest, rel)
                    try:
                        os.symlink(target_text, out)
                    except (OSError, ValueError) as exc:
                        raise MixedJobUnsplittable(
                            "refused: cannot recreate link %r: %s"
                            % (entry.name, exc))
                elif _is_reparse(src):
                    raise MixedJobUnsplittable(
                        "refused: workspace entry %r is a reparse point "
                        "that cannot be recreated safely" % (entry.name,))
                elif entry.is_dir(follow_symlinks=False):
                    try:
                        os.makedirs(out, exist_ok=True)
                    except OSError as exc:
                        raise MixedJobUnsplittable(
                            "refused: cannot create directory %r: %s"
                            % (entry.name, exc))
                    stack.append((src, out))
                elif entry.is_file(follow_symlinks=False):
                    try:
                        fd = os.open(src, os.O_RDONLY | _no_follow)
                    except OSError as exc:
                        raise MixedJobUnsplittable(
                            "refused: cannot open %r for copy: %s"
                            % (entry.name, exc))
                    try:
                        try:
                            mode = 0o777 & os.fstat(fd).st_mode
                        except OSError:
                            mode = 0
                        with os.fdopen(fd, "rb") as fin:
                            fd = None
                            with open(out, "wb") as fout:
                                shutil.copyfileobj(fin, fout, 1024 * 256)
                        if mode:
                            try:
                                os.chmod(out, mode)
                            except OSError:
                                pass
                    finally:
                        if fd is not None:
                            try:
                                os.close(fd)
                            except OSError:
                                pass
                else:
                    raise MixedJobUnsplittable(
                        "refused: workspace entry %r has an unsupported "
                        "file type" % (entry.name,))
            except MixedJobUnsplittable:
                raise
            except OSError as exc:
                raise MixedJobUnsplittable(
                    "refused: cannot copy workspace entry %r: %s"
                    % (entry.name, exc))


def _reset_restored_git(root):
    """Recreate repository boundaries in a claimed and inactive private tree."""
    if _is_reparse(root):
        raise MixedJobUnsplittable("restored checkout root is a reparse point")
    for directory, dirs, files in os.walk(root, followlinks=False):
        controls = [name for name in dirs + files if name.casefold() == ".git"]
        dirs[:] = [name for name in dirs if name not in controls
                   and not _is_reparse(os.path.join(directory, name))]
        for name in controls:
            control = Path(directory) / name
            if control.is_symlink() or not control.is_dir():
                control.unlink()
            elif _is_reparse(control):
                os.rmdir(control)
            else:
                shutil.rmtree(control)
            _init_worker_git(directory)


def _copy_missing_pristine(source, root, rel):
    """Create a missing regular file; never open an existing leaf for write."""
    if _is_reparse(root):
        return False
    parts = Path(rel).parts
    if not parts or os.path.isabs(rel) or ".." in parts:
        return False
    if os.name == "posix":
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(root, flags)
        try:
            for name in parts[:-1]:
                try:
                    os.mkdir(name, dir_fd=parent)
                except FileExistsError:
                    pass
                child = os.open(name, flags, dir_fd=parent)
                os.close(parent)
                parent = child
            try:
                dst = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL
                              | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            except FileExistsError:
                return False
            try:
                with os.fdopen(dst, "wb") as out, open(source, "rb") as inp:
                    shutil.copyfileobj(inp, out)
                    os.fchmod(out.fileno(), os.fstat(inp.fileno()).st_mode & 0o777)
            except BaseException:
                os.unlink(parts[-1], dir_fd=parent)
                raise
        finally:
            os.close(parent)
    else:
        parent = Path(root)
        for name in parts[:-1]:
            parent = parent / name
            if _is_reparse(parent):
                return False
            parent.mkdir(exist_ok=True)
        dest = parent / parts[-1]
        try:
            out = dest.open("xb")
        except FileExistsError:
            return False
        try:
            with out, open(source, "rb") as inp:
                shutil.copyfileobj(inp, out)
        except BaseException:
            dest.unlink()
            raise
    return True


def _copy_workspace_isolated(workspace, dest):
    """Seed one private worker tree; in-tree links are preserved.

    ``.git`` and symlinks resolving inside the workspace are copied
    (links are recreated, never dereferenced).  Escaping links and
    other reparse points refuse the copy at the point of copying.
    Any copy error raises: a partial tree must never satisfy a
    worker.  The caller removes the fresh root on failure.
    """
    try:
        base = _realpath_str(workspace) or os.path.abspath(
            str(workspace or "."))
    except Exception:
        raise MixedJobUnsplittable(
            "refused: cannot resolve the shared workspace")
    if not base or not os.path.isdir(base):
        raise MixedJobUnsplittable(
            "refused: shared workspace is not a directory")

    # Link policy lives in _copy_tree_checked (single pass, checked at
    # the point of copying); nothing is silently stripped here.

    # The destination is a fresh connector-owned temp root: refuse to
    # seed into a tree that already holds content.
    try:
        if os.path.islink(dest):
            raise MixedJobUnsplittable(
                "refused: isolated worker root %r is a link" % (dest,))
        if os.path.isdir(dest) and os.listdir(dest):
            raise MixedJobUnsplittable(
                "refused: isolated worker root %r is not empty" % (dest,))
    except MixedJobUnsplittable:
        raise
    except Exception as exc:
        raise MixedJobUnsplittable(
            "refused: cannot inspect isolated worker root %r: %s"
            % (dest, exc))
    try:
        _copy_tree_checked(base, dest)
    except MixedJobUnsplittable:
        raise
    except Exception as exc:
        raise MixedJobUnsplittable(
            "refused: cannot copy the shared workspace into an "
            "isolated worker tree: %s" % exc)
    # Verify the seed: only symlinks resolving inside the new root may
    # be present (a racing writer could have swapped an entry
    # mid-copy) and every entry must resolve inside the new root.
    try:
        for current, dirs, files in os.walk(dest, followlinks=False):
            for name in list(dirs) + list(files):
                full = os.path.join(current, name)
                try:
                    if _is_reparse(full):
                        if not os.path.islink(full) or not _resolved_within(
                                full, dest):
                            raise MixedJobUnsplittable(
                                "refused: isolated worker tree seed "
                                "contains a link or escape at %r" % (name,))
                    elif not _resolved_within(full, dest):
                        raise MixedJobUnsplittable(
                            "refused: isolated worker tree seed contains "
                            "an escape at %r" % (name,))
                except MixedJobUnsplittable:
                    raise
                except Exception:
                    raise MixedJobUnsplittable(
                        "refused: cannot verify isolated worker tree "
                        "seed at %r" % (name,))
    except MixedJobUnsplittable:
        raise
    except Exception as exc:
        raise MixedJobUnsplittable(
            "refused: cannot verify isolated worker tree seed: %s" % exc)


def _session_log_rels(entries, root):
    """Root-relative rels for adapter-reported session log paths."""
    rels = set()
    try:
        base = _realpath_str(root)
    except Exception:
        return rels
    for entry in entries or []:
        try:
            text = str(entry or "")
            if not text or os.path.isabs(text):
                candidate = os.path.realpath(text) if os.path.isabs(
                    text) else os.path.realpath(
                        os.path.join(str(root or "."), text))
            else:
                candidate = os.path.realpath(
                    os.path.join(str(root or "."), text))
            if base and (candidate == base
                         or candidate.startswith(base + os.sep)):
                rels.add(os.path.relpath(candidate, base).replace(
                    os.sep, "/"))
        except Exception:
            continue
    return rels


def _replace_file_copy(source, destination):
    """Stage a copy beside its destination and replace the directory entry."""
    fd, staged = tempfile.mkstemp(prefix=".crewforeman-copy-",
                                  dir=os.path.dirname(destination))
    os.close(fd)
    try:
        shutil.copy2(source, staged)
        os.replace(staged, destination)
    finally:
        if os.path.lexists(staged):
            os.unlink(staged)


def _merge_worker_files(worker_root, rels, workspace):
    """Copy a worker's APPROVED files into the shared workspace.

    Only *rels* (the worker's verified own-assignment fresh files) are
    copied; everything else the worker produced stays in its private
    tree.  Every source and destination resolves inside its own tree
    (no symlink escape, no absolute paths).  The final destination
    itself -- not just its nearest existing ancestor -- must resolve
    inside the workspace: a pre-existing destination symlink pointing
    outside is refused instead of followed.  Returns ``(copied,
    failed)``: sorted rels actually copied, and sorted approved rels
    that could not be applied (a restore that itself fails appends a
    ``rollback-failed:<rel>`` entry next to the original failure).
    A non-empty *failed* list fails the
    worker (see ``_dispatch_mixed_workers``): approved changes must
    either land completely or not at all.
    """
    copied = []
    failed = []
    try:
        root_real = _realpath_str(worker_root)
        main_real = _realpath_str(workspace)
    except Exception:
        return sorted(copied), sorted(str(r or "") for r in (rels or []))
    if not root_real or not main_real:
        return sorted(copied), sorted(str(r or "") for r in (rels or []))
    # Atomicity journal: every applied copy records its pre-merge
    # original (staged under a temp backup dir) so a failed merge
    # rolls back instead of leaving earlier copies behind.
    _applied = []
    try:
        import tempfile as _tempfile_mod
        _backup_dir = _tempfile_mod.mkdtemp(prefix="cfm-merge-")
    except Exception:
        _backup_dir = None
    linked_backups = []
    rels = list(rels or [])
    for rel in rels:
        text = str(rel or "").replace("\\", "/")
        if (not text or os.path.isabs(text) or ".git" in text.casefold().split("/")
                or text.startswith(("../", "./", "/"))):
            failed.append(text or str(rel or ""))
            continue
        try:
            src = os.path.join(root_real, *text.split("/"))
            if os.path.islink(src) or not _resolved_within(src, root_real):
                failed.append(text)
                continue
            if not os.path.isfile(src):
                failed.append(text)
                continue
            dst = os.path.join(main_real, *text.split("/"))
            parent = os.path.dirname(dst) or main_real
            probe = parent
            while probe and not os.path.lexists(probe):
                probe = os.path.dirname(probe)
            if not _resolved_within(probe or main_real, main_real):
                failed.append(text)
                continue
            _new_parents = []
            _probe_parent = parent
            while (_probe_parent and _probe_parent != main_real
                    and not os.path.lexists(_probe_parent)):
                _new_parents.append(_probe_parent)
                _probe_parent = os.path.dirname(_probe_parent)
            try:
                os.makedirs(parent, exist_ok=True)
            except Exception:
                failed.append(text)
                continue
            if not _resolved_within(parent, main_real):
                failed.append(text)
                continue
            # The destination itself must resolve inside the workspace:
            # a pre-existing symlink at *dst* (or a symlink component
            # swapped in by a racing writer) would otherwise make copy2
            # follow it outside the tree.
            if os.path.lexists(dst) and (
                    _is_reparse(dst)
                    or not _resolved_within(dst, main_real)):
                failed.append(text)
                continue
            # Stage the pre-merge original (if any) before overwriting.
            _dst_backup = None
            _dst_created = None
            restore_copy = _replace_file_copy
            try:
                if (os.path.lexists(dst) and not os.path.islink(dst)
                        and not os.path.isdir(dst)):
                    _dst_backup = os.path.join(
                        _backup_dir, *text.split("/"))
                    os.makedirs(os.path.dirname(_dst_backup),
                                exist_ok=True)
                    if os.stat(dst, follow_symlinks=False).st_nlink > 1:
                        link_backup_dir = tempfile.mkdtemp(prefix=".crewforeman-rollback-", dir=parent)
                        linked_backups.append(link_backup_dir)
                        _dst_backup = os.path.join(link_backup_dir, "original")
                        os.link(dst, _dst_backup, follow_symlinks=False)
                        restore_copy = os.replace
                    else:
                        shutil.copy2(dst, _dst_backup)
                elif not os.path.lexists(dst):
                    _dst_created = dst
                elif os.path.isdir(dst) and not os.path.islink(dst):
                    # A file rel colliding with a pre-existing directory
                    # is refused: copying *into* the directory would
                    # create dst/basename -- possibly overwriting an
                    # unrelated file that rollback would then delete
                    # instead of restore.  Fail closed.
                    failed.append(text)
                    continue
            except Exception:
                failed.append(text)
                continue
            try:
                _replace_file_copy(src, dst)
            except Exception:
                # A truncating copy that raises must not destroy the
                # staged original: restore it now (or drop the partial
                # new file), mirroring the resolve-failure path below.
                # The rel stays out of _applied: nothing net landed.
                try:
                    if _dst_backup is not None:
                        try:
                            os.makedirs(
                                os.path.dirname(dst) or main_real,
                                exist_ok=True)
                        except Exception:
                            pass
                        restore_copy(_dst_backup, dst)
                    elif (_dst_created is not None and os.path.lexists(
                            _dst_created)):
                        os.unlink(_dst_created)
                except Exception as _exc:
                    try:
                        import sys as _sys_mod
                        print("[deepseek-mcp] warning: merge rollback "
                              "incomplete for %r: %s" % (dst, _exc),
                              file=_sys_mod.stderr)
                    except Exception:
                        pass
                    failed.append("rollback-failed:" + text)
                for _created_parent in _new_parents:
                    try:
                        os.rmdir(_created_parent)
                    except Exception:
                        pass
                failed.append(text)
                continue
            if not _resolved_within(dst, main_real):
                try:
                    if _dst_backup is not None:
                        try:
                            os.makedirs(
                                os.path.dirname(dst) or main_real,
                                exist_ok=True)
                        except Exception:
                            pass
                        restore_copy(_dst_backup, dst)
                    elif (_dst_created is not None and os.path.lexists(
                            _dst_created)):
                        os.unlink(_dst_created)
                except Exception as _exc:
                    try:
                        import sys as _sys_mod
                        print("[deepseek-mcp] warning: merge rollback "
                              "incomplete for %r: %s" % (dst, _exc),
                              file=_sys_mod.stderr)
                    except Exception:
                        pass
                    failed.append("rollback-failed:" + text)
                for _created_parent in _new_parents:
                    try:
                        os.rmdir(_created_parent)
                    except Exception:
                        pass
                failed.append(text)
                continue
            _applied.append((dst, _dst_created, _dst_backup,
                               _new_parents, restore_copy))
            copied.append(text)
        except Exception:
            failed.append(text)
            continue
    if failed:
        # Atomic merge: roll every applied copy back (staged originals
        # restored, created files removed) so a failed merge leaves
        # nothing behind in the shared workspace.
        for _dst, _dst_created, _dst_backup, _new_parents, restore_copy in reversed(
                _applied):
            try:
                if _dst_backup is not None:
                    # Never restore through a link: a symlink swapped in
                    # at _dst after the copy would make copy2 write
                    # through it (possibly outside the workspace).  An
                    # unlink failure skips the restore and warns below
                    # instead of writing through the link.
                    if os.path.islink(_dst):
                        os.unlink(_dst)
                    try:
                        os.makedirs(os.path.dirname(_dst) or main_real,
                                    exist_ok=True)
                    except Exception:
                        pass
                    restore_copy(_dst_backup, _dst)
                elif (_dst_created is not None and os.path.lexists(
                        _dst_created)):
                    os.unlink(_dst_created)
            except Exception as _exc:
                try:
                    import sys as _sys_mod
                    print("[deepseek-mcp] warning: merge rollback "
                          "incomplete for %r: %s" % (_dst, _exc),
                          file=_sys_mod.stderr)
                except Exception:
                    pass
                try:
                    _rel = os.path.relpath(_dst, main_real)
                except Exception:
                    _rel = "unknown"
                failed.append(
                    "rollback-failed:" + str(_rel).replace("\\", "/"))
            for _created_parent in _new_parents:
                try:
                    os.rmdir(_created_parent)
                except Exception:
                    pass
        copied = []
    try:
        if _backup_dir is not None:
            shutil.rmtree(_backup_dir, ignore_errors=True)
    except Exception:
        pass
    for link_backup_dir in linked_backups:
        shutil.rmtree(link_backup_dir, ignore_errors=True)
    return sorted(copied), sorted(set(failed))


def _worker_evidence_rels(worker):
    """Per-vendor crosscheck evidence rels for *worker* (usually one).

    A mixed-team worker is contracted to write its evidence to its own
    ``CROSSCHECK.<vendor>.json`` (never the shared file): that file is
    part of its assignment cover -- it satisfies verification, never
    counts as foreign, and merges -- without excusing missing slices
    (the missing-slice check below still uses the slice write set).
    Never raises.
    """
    try:
        vendor = _mixed_worker_vendor(worker)
    except Exception:
        return []
    try:
        name = crosscheck_mod.vendor_artifact_name(vendor)
    except Exception:
        return []
    try:
        text = str(name or "").replace("\\", "/")
        if not text or os.path.isabs(text):
            return []
        return [text]
    except Exception:
        return []


def _worker_own_fresh(worker, workspace=None, baseline=None):
    """Fresh rels in *workspace* covered by the worker's OWN assignment.

    Shared by verification and the approved-files merge so both judge
    the same per-worker diff.  The cover set is the slice write set
    plus the worker's own per-vendor evidence file (see
    :func:`_worker_evidence_rels`).
    """
    own = []
    for sl in (worker or {}).get("slices") or []:
        own.extend(slice_write_set(sl))
    try:
        cover = list(own) + _worker_evidence_rels(worker)
    except Exception:
        cover = list(own)
    try:
        current = _snapshot_worker_files(workspace)
    except Exception:
        return [], own
    base_map = baseline if isinstance(baseline, dict) else {}
    fresh = sorted(
        rel for rel, sig in current.items()
        if sig[2] and (rel not in base_map or tuple(base_map[rel])[2:] != sig[2:]))
    return (sorted(
        rel for rel in fresh
        if any(not os.path.isabs(str(path))
               and _paths_overlap(path, rel) for path in cover)), own)


def _verify_worker_writes(worker, result, workspace=None, baseline=None):
    """Problems with the worker's OWN assignment; [] when it produced.

    The check runs per worker against that worker's PRIVATE tree (see
    ``_dispatch_mixed_workers``) and its dispatch-time *baseline*
    snapshot.  A worker fails when (a) an assigned path is still missing
    from its own tree, (b) none of its assigned paths is fresh since
    dispatch, or (c) it produced fresh files OUTSIDE its assignment
    (another slice's files, unassigned files, or a symlink escape):
    pre-existing files count for nothing, and a sibling's output is
    invisible from inside a private tree.  Freshness is attributed
    through the worker's OWN assignment (a directory entry covers the
    fresh files under it).  Absolute or workspace-escaping entries
    cannot survive ``_validate_partition``; they are still skipped
    defensively here.  Adapter session logs and tooling noise never
    count as foreign writes.  Returns human-readable problem strings
    (empty means verified).
    """
    problems = []
    try:
        base = Path(workspace or ".")
    except Exception:
        return []
    try:
        own_fresh, own = _worker_own_fresh(
            worker, workspace=workspace, baseline=baseline)
    except Exception:
        own_fresh, own = [], []
    evidence = set(_worker_evidence_rels(worker))
    if not any(rel not in evidence for rel in own_fresh):
        assigned = ", ".join(own[:8]) or "(none)"
        problems.append("worker wrote nothing new in its assignment "
                        "during dispatch (assigned: %s)" % assigned)
    for path in own:
        if os.path.isabs(str(path)):
            continue
        try:
            if not (base / path).exists():
                problems.append("assigned file missing: %s" % path)
            elif not any(rel not in evidence and _paths_overlap(path, rel)
                         for rel in own_fresh):
                problems.append("assigned path has no new content: %s" % path)
        except Exception:
            continue
    # Deletions are invisible to the freshness check above (a removed
    # file is simply absent from the current snapshot): any baseline
    # file covered by the worker's OWN assignment that no longer
    # exists fails verification.  A same-size/same-mtime rewrite is
    # caught by the content hash in the snapshot signature.
    try:
        base_map = baseline if isinstance(baseline, dict) else {}
        current_rels = set(
            _snapshot_worker_files(workspace).keys())
        for rel, sig in base_map.items():
            if rel in current_rels or any(part.casefold() == ".git" for part in rel.split("/")):
                continue
            if any(not os.path.isabs(str(path))
                   and _paths_overlap(path, rel) for path in own):
                problems.append("assigned file deleted: %s" % rel)
            else:
                # A baseline file the worker deleted outside its own
                # assignment is a foreign deletion, not a non-event.
                problems.append(
                    "worker deleted file outside its assignment: %s" % rel)
    except Exception:
        pass
    reported_logs = []
    try:
        if isinstance(result, dict):
            reported_logs = list(result.get("session_logs") or [])
            # Adapter-owned files the worker did not author (long-prompt
            # files the adapters write into the workspace): never
            # foreign, never satisfying, never merged.
            reported_logs.extend(result.get("owned_files") or [])
    except Exception:
        reported_logs = []
    try:
        log_rels = _session_log_rels(reported_logs, workspace)
    except Exception:
        log_rels = set()
    try:
        current = _snapshot_worker_files(workspace)
    except Exception:
        current = {}
    try:
        base_map = baseline if isinstance(baseline, dict) else {}
        fresh = sorted(
            rel for rel, sig in current.items()
            if base_map.get(rel) != sig)
    except Exception:
        fresh = []
    for rel in fresh:
        if chr(92) in rel or any(part.endswith((".", " ")) or ":" in part
                                 for part in rel.split("/")):
            problems.append("worker wrote an ambiguous output path")
    # The foreign-write cover matches verification and merge: slices
    # plus the worker's own per-vendor evidence file (a neighbouring
    # vendor's evidence file stays foreign -- each vendor writes only
    # its own).
    try:
        cover = list(own) + _worker_evidence_rels(worker)
    except Exception:
        cover = list(own)
    # File types are verified, not skipped: any fresh link or special
    # entry is refused even when it sits inside the assignment (a link
    # must never satisfy an assignment or smuggle a merge).  No noise
    # or session-log exemption applies here: adapters never author
    # links or special files, so a dotfile link is an attack, not
    # trash (R4A5 R3 B3).
    for rel in fresh:
        try:
            kind = (current.get(rel) or (None,))[0]
        except Exception:
            continue
        if kind not in ("symlink", "special"):
            continue
        if kind == "symlink":
            problems.append("worker created symlink: %s" % rel)
        else:
            problems.append("worker created special file: %s" % rel)
    foreign = sorted(
        rel for rel in fresh
        if rel not in log_rels and not _is_noise_rel(rel) and not any(
            not os.path.isabs(str(path)) and _paths_overlap(path, rel)
            for path in cover))
    for rel in foreign[:8]:
        problems.append("worker wrote outside its assignment: %s" % rel)
    return sorted(set(problems))


def _slice_path_escapes_workspace(path, workspace):
    """True when a repo-relative write-set *path* escapes *workspace*.

    Lexical check only (no filesystem access): the joined absolute path is
    normalised and must stay inside the workspace root.  Absolute entries
    are handled by the caller (they are never repo-relative); ``..``
    entries that climb above the root escape.
    """
    try:
        root = os.path.abspath(str(workspace or "."))
    except Exception:
        return False
    joined = os.path.normpath(os.path.join(root, str(path or "")))
    return joined != root and not joined.startswith(root + os.sep)


def _validate_partition(slices, workspace=None):
    """Error string when *slices* cannot partition the work, else None.

    Write sets are repo-relative by contract: an absolute entry, or a
    relative entry that escapes *workspace* (``..`` climbing above the
    root), fails the partition with ``MixedJobUnsplittable`` at the
    caller instead of verifying vacuously after dispatch.
    """
    if not slices:
        return "no slices"
    names = [str(s.get("name")) if isinstance(s, dict) else str(s)
             for s in slices]
    if len(set(names)) != len(names):
        return "duplicate slice names %s" % names
    missing = [n for n, sl in zip(names, slices)
               if isinstance(sl, dict) and not slice_write_set(sl)]
    if missing:
        return ("slice(s) %s have no write set; disjointness cannot be "
                "proven" % missing)
    resolved_slices = []
    for name, sl in zip(names, slices):
        resolved = []
        for path in slice_write_set(sl):
            if any(part.casefold() == ".git" or part.endswith((".", " ")) or ":" in part
                   for part in path.split("/")):
                return "slice %s has an ambiguous write-set path" % name
            if os.path.isabs(str(path)):
                return ("slice %s has an absolute write-set path %r: write "
                        "sets are repo-relative and must stay inside the "
                        "workspace" % (name, path))
            if workspace is not None and _slice_path_escapes_workspace(
                    path, workspace):
                return ("slice %s has a write-set path %r that escapes the "
                        "workspace: refusing to dispatch" % (name, path))
            # A lexical pass is not enough: a repo-relative entry that is
            # (or passes through) a symlink resolving outside the
            # workspace would verify and merge through the link.  Refuse
            # it here, before any worker tree is seeded.
            if workspace is not None:
                try:
                    root = os.path.abspath(str(workspace))
                    target = os.path.join(root, str(path or ""))
                    resolved.append(os.path.relpath(os.path.realpath(target),
                                                    os.path.realpath(root)).replace(os.sep, "/"))
                    # Walk the full path AND every ancestor down to the
                    # root: a write-set entry passing THROUGH a symlink
                    # (extlink/evil.txt with extlink -> /outside) must
                    # refuse even when the leaf itself does not exist
                    # yet -- lexists on the leaf alone misses it (R7-F2).
                    # Non-existent plain paths still accept (the worker
                    # may legitimately create them as directories) and
                    # in-tree links keep accepting below.
                    _probe = target
                    _refuse_escape = False
                    while (_probe != root
                            and _probe.startswith(root + os.sep)):
                        if (os.path.lexists(_probe)
                                and not _resolved_within(_probe, root)):
                            _refuse_escape = True
                            break
                        _parent = os.path.dirname(_probe)
                        if _parent == _probe:
                            break
                        _probe = _parent
                    if _refuse_escape:
                        return ("slice %s has a write-set path %r that "
                                "resolves outside the workspace (symlink "
                                "escape): refusing to dispatch"
                                % (name, path))
                except Exception:
                    pass
        resolved_slices.append({"write_set": resolved})
    if not write_sets_disjoint(slices) or not write_sets_disjoint(resolved_slices):
        return "write sets overlap between slices %s" % names
    return None


def _parse_plan_slices(text):
    """Extract a PLAN.json-shaped ``{"slices": [...]}`` from planner output."""
    raw = (text or "").strip()
    if not raw:
        return []
    obj = None
    try:
        obj = json.loads(raw)
    except ValueError:
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if m:
            try:
                obj = json.loads(m.group(0))
            except ValueError:
                obj = None
    if not isinstance(obj, dict):
        return []
    slices = obj.get("slices") or obj.get("SLICES") or []
    return [s for s in slices if isinstance(s, dict)]


def _write_plan_json(workspace, slices):
    """Persist PLAN.json BEFORE dispatch so both workers see one partition."""
    plan = {"slices": [
        {"name": (s.get("name") if isinstance(s, dict) else s) or "s%d" % (i + 1),
         "goal": (s.get("goal") if isinstance(s, dict) else "") or "",
         "write_set": slice_write_set(s)}
        for i, s in enumerate(slices or [])]}
    Path(workspace).joinpath("PLAN.json").write_text(
        json.dumps(plan, indent=2))
    return plan


def _load_workspace_slices(workspace):
    """Slices already on disk (PLAN.json or SLICES file), else []."""
    base = Path(workspace or ".")
    try:
        pj = base / "PLAN.json"
        if pj.exists():
            data = json.loads(pj.read_text())
            sl = data.get("slices") or data.get("SLICES") or []
            if sl and all(isinstance(s, (dict, str)) for s in sl):
                return list(sl)
        sf = base / "SLICES"
        if sf.exists():
            return [ln.strip() for ln in sf.read_text().splitlines()
                    if ln.strip()]
    except Exception:
        return []
    return []


def _default_slice_planner(cfg, workspace, task, workers, exec_kwargs, usage_sink=None):
    """One cheap planning call that returns PLAN.json-shaped text."""
    prompt = (
        "You are planning a parallel build with %d vendor workers.\n"
        "Split the task below into exactly %d slices with DISJOINT write "
        "sets (no file may appear in two slices).\n"
        "Respond with ONLY JSON: "
        '{"slices": [{"name": "s1", "goal": "...", '
        '"write_set": ["path", ...]}, ...]}\n\nTASK:\n%s'
        % (len(workers), len(workers), task))
    res = _execute_once(
        cfg, workspace, prompt, label="slice-planner",
        limit=exec_kwargs.get("limit"),
        add_dirs=exec_kwargs.get("add_dirs"),
        transport_name=exec_kwargs.get("transport_name"),
        cancel_check=exec_kwargs.get("cancel_check"),
        model_spec=exec_kwargs.get("model_spec"),
        contributor_ok=exec_kwargs.get("contributor_ok"),
        role="builder")
    if usage_sink is not None and isinstance(res, dict):
        usage = _probe_usage_entry("slice-planner", real_vendor_of(res), res)
        if usage is not None:
            usage_sink.append(usage)
    return (res or {}).get("answer") or ""


def _resolve_partition(cfg, workspace, task, workers, run, slices, exec_kwargs):
    """Resolve the disjoint slice partition BEFORE any worker thread starts.

    Order: explicit/lead slices -> workspace PLAN.json/SLICES -> one cheap
    planning call (``exec_kwargs["slice_planner"]`` or the default) that
    writes PLAN.json with disjoint write sets.  Raises
    ``MixedJobUnsplittable`` when no disjoint split exists — the caller must
    refuse the mixed job instead of handing every worker the whole task.
    """
    if slices is None:
        rs = (run or {}).get("slices")
        if isinstance(rs, dict):
            # run["slices"] may be the slices_mod.inspect() dict (harness.py:1141)
            rs = rs.get("slices")
        slices = list(rs or [])
        if not slices:
            slices = _load_workspace_slices(workspace)
    slices = [s for s in (slices or []) if s]
    if _validate_partition(slices, workspace=workspace) is None:
        return slices
    planner = (exec_kwargs or {}).pop("slice_planner", None)
    if planner is None:
        if not _optional_paid_setup_allowed(run, cfg):
            raise MixedJobUnsplittable(
                "a mixed job with a cost ceiling requires a plan with "
                "disjoint write sets before dispatch")
        planner = (lambda: _default_slice_planner(
            cfg, workspace, task, workers, exec_kwargs or {},
            usage_sink=run.setdefault("mixed_setup_usage", [])))
    try:
        planned = _parse_plan_slices(planner())
    except Exception as exc:
        raise MixedJobUnsplittable(
            "refused: mixed job cannot be split into slices with disjoint "
            "write sets (slice planning call failed: %s); refusing to "
            "dispatch duplicate work" % (exc,))
    err = _validate_partition(planned, workspace=workspace)
    if err is not None:
        raise MixedJobUnsplittable(
            "refused: mixed job cannot be split into slices with disjoint "
            "write sets (%s); refusing to dispatch duplicate work" % err)
    try:
        _write_plan_json(workspace, planned)
    except Exception as exc:
        raise MixedJobUnsplittable(
            "refused: mixed job cannot be split into slices with disjoint "
            "write sets (could not write PLAN.json: %s); refusing to "
            "dispatch duplicate work" % (exc,))
    return planned


class VendorProcessRegistry:
    """Track per-vendor worker processes for mixed-team jobs (3.15.1 A.3).

    (a) ``status()`` shows each worker (vendor, agents, last tool).
    (b) ``cancel_all()`` stops BOTH process trees.
    (c) ``resume_args()`` yields per-worker resume handles (MiMo uses ``-s``).
    (d) ``record_failure()`` records a failure without killing the survivor.
    (e) ``usage_totals()`` records per-vendor usage/cost.
    """

    def __init__(self):
        self._workers = {}
        self._cancel_lock = threading.RLock()
        self._cancelled = False

    def register(self, key, vendor, agents, proc=None, checkpoint=None,
                 session_id=None, concurrency_limit=None):
        self._workers[str(key)] = {
            "vendor": str(vendor or "dsh"), "agents": int(agents or 1),
            "requested_vendor": str(vendor or "dsh"),
            "executed_vendor": None,
            "proc": proc, "last_tool": None, "status": "registered",
            "checkpoint": checkpoint, "session_id": session_id,
            "failure": None,
            "concurrency_limit": concurrency_limit,
            "usage": {"tokens_in": 0, "tokens_out": 0,
                      "estimated_cost_usd": 0.0, "cost_known": True},
        }

    def attach_proc(self, key, proc):
        """Late-bind the live Popen (mixed workers spawn inside a thread)."""
        with self._cancel_lock:
            w = self._workers.get(str(key))
            if w is None:
                return False
            w["proc"] = proc
            if self._cancelled:
                self.cancel_all()
                return False
            return True

    def detach_proc(self, key):
        """Forget a finished worker's Popen: registrations must not survive
        exit, or a later cancel would re-verify (and possibly re-signal)
        a dead entry whose pid the OS may already have reused."""
        with self._cancel_lock:
            w = self._workers.get(str(key))
            if w is not None:
                w["proc"] = None

    def status(self):
        """(a) Live status: each worker's vendor, agents, last tool."""
        return [
            {"key": k, "vendor": w["vendor"], "agents": w["agents"],
             "last_tool": w["last_tool"], "status": w["status"],
             "requested_vendor": w.get("requested_vendor"),
             "executed_vendor": w.get("executed_vendor"),
             "failure": w["failure"],
             "concurrency_limit": w.get("concurrency_limit")}
            for k, w in self._workers.items()
        ]

    def cancel_all(self):
        """(b) Cancel stops BOTH process trees."""
        with self._cancel_lock:
            self._cancelled = True
            cancelled = []
            for key, w in self._workers.items():
                proc = w.get("proc")
                if proc is not None and getattr(proc, "returncode", None) is None:
                    # Snapshot the descendant tree BEFORE any signal: the mimo
                    # node wrapper's vendor binary may live in its own process
                    # group (invisible to killpg) and reparents to launchd/init
                    # once the leader dies.  The shared tree-kill then reaches a
                    # grandchild that escaped into its own group/session; the
                    # group-leadership guard and SIGTERM->SIGKILL grace live in
                    # one place.  Windows has no pgid/killpg; taskkill /T /F
                    # owns the tree there.
                    doomed = []
                    try:
                        fn = getattr(platforms, "descendant_pids", None)
                        if fn is not None:
                            doomed = [p for p in (fn(getattr(proc, "pid", None))
                                                  or [])
                                      if p and p != os.getpid()]
                    except Exception:
                        doomed = []
                    try:
                        if os.name == "nt":
                            platforms.terminate_tree(
                                getattr(proc, "pid", None),
                                timeout=max(1.0, float(STOP_GRACE_SECONDS)))
                        else:
                            platforms.kill_tree(
                                getattr(proc, "pid", None),
                                grace=STOP_GRACE_SECONDS,
                                alive=(lambda _pid, _p=proc:
                                       _p.poll() is None),
                                descendants=doomed)
                    except Exception:
                        pass
                    try:
                        # Belt and suspenders for Popen-like objects (and the
                        # unit-test fakes): the pid-level tree-kill above does
                        # not call back into the handle itself.
                        term = getattr(proc, "terminate", None)
                        if callable(term):
                            term()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=STOP_GRACE_SECONDS)
                    except Exception:
                        pass
                w["status"] = "cancelled"
                cancelled.append(key)
            return cancelled

    def resume_args(self):
        """(c) Per-worker resume handles; MiMo resumes with ``-s``.

        Every worker exposes its live ``session_id`` (and
        ``transport_session_id`` when the adapter reports one) so resume
        restores each worker from its own session, not just MiMo's.
        """
        out = []
        for key, w in self._workers.items():
            item = {"key": key, "vendor": w["vendor"],
                    "checkpoint": w.get("checkpoint")}
            if w["vendor"] == "mimo":
                item["session_flag"] = "-s"
            if w.get("session_id"):
                item["session_id"] = w.get("session_id")
            if w.get("transport_session_id"):
                item["transport_session_id"] = w.get("transport_session_id")
            out.append(item)
        return out

    def record_failure(self, key, error):
        """(d) One worker failing does NOT kill the other."""
        w = self._workers.get(str(key))
        if w is not None:
            w["status"] = "failed"
            w["failure"] = str(error)

    def survivors(self):
        """Workers still able to run after a sibling failed."""
        return [k for k, w in self._workers.items()
                if w["status"] not in ("failed", "cancelled", "done")]

    def record_usage(self, key, tokens_in=0, tokens_out=0, cost=None,
                     cost_known=None, subtotal=None):
        """(e) Per-vendor usage/cost and limits recorded.

        A non-numeric cost (a subscription label such as Codex's
        ``"subscription"``) is kept verbatim instead of crashing the
        merge; dollar sums skip it downstream.
        """
        w = self._workers.get(str(key))
        if w is None:
            return
        usage = w["usage"]
        usage["tokens_in"] += int(tokens_in or 0)
        usage["tokens_out"] += int(tokens_out or 0)
        usage["cost_known"] &= (cost is not None and cost_known is not False)
        amount = cost if cost is not None else subtotal
        priced = usage.get("priced_cost_subtotal_usd", 0.0)
        if amount is not None:
            priced, finite = budget_mod._sum_amounts((priced, _as_cost(amount)))
            usage["cost_known"] &= finite
        usage["priced_cost_subtotal_usd"] = round(priced, 6)
        if not usage["cost_known"]:
            usage["estimated_cost_usd"] = None
        elif cost == "subscription":
            usage["estimated_cost_usd"] = cost
        else:
            usage["estimated_cost_usd"] = usage["priced_cost_subtotal_usd"]

    def usage_totals(self):
        """(e) Per-vendor usage/cost + concurrency limits snapshot."""
        return {
            key: {"vendor": w["vendor"], "agents": w["agents"],
                  "usage": dict(w["usage"]),
                  "requested_vendor": w.get("requested_vendor"),
                  "executed_vendor": w.get("executed_vendor"),
                  "executed": w.get("executed_vendor") not in (None, "unknown"),
                  "concurrency_limit": w.get("concurrency_limit")}
            for key, w in self._workers.items()
        }


def _mixed_worker_vendor(worker):
    """Canonical vendor key (``mimo``/``muse``/``codex``/``dsh``) for a worker."""
    from . import codex_worker, mimo_worker, muse_worker

    worker = worker or {}
    identity = {key: worker.get(key) for key in ("provider", "model", "vendor")}
    if mimo_worker.is_mimo_target(**identity):
        return "mimo"
    if muse_worker.is_muse_target(**identity):
        return "muse"
    if codex_worker.is_codex_target(**identity):
        return "codex"
    return "dsh"


def _is_executable_file(path):
    """True when *path* names an existing executable file (never raises).

    Windows has no POSIX execute bit: a regular file with an executable
    suffix counts there.
    """
    try:
        candidate = str(path or "").strip()
        if not candidate or not os.path.isfile(candidate):
            return False
        if os.access(candidate, os.X_OK):
            return True
        if os.name == "nt":
            return os.path.splitext(candidate)[1].lower() in (
                ".exe", ".cmd", ".bat", ".com", ".ps1")
        return False
    except Exception:
        return False


def _mixed_worker_target(cfg, worker, exec_kwargs=None):
    """Independent ``(target, transport, dsh_bin, force_dsh)`` for one mixed worker.

    Every worker resolves its OWN target from its own provider — never the
    global builder target: MiMo/Muse/Codex workers build their worker target
    (own default model), and the dsh entry keeps the default path (the dsh
    default model is resolved downstream) unless the job level already
    carries a dsh target.  A job-level worker target is never inherited by
    the dsh entry.  The dsh entry also resolves the real dsh binary: the
    first configured ``dsh_bin`` candidate that is an actual executable
    file is kept (name-based filtering cannot tell a supported wrapper
    from a foreign binary), a configured-but-unusable ``dsh_bin`` refuses
    the dispatch with ``MixedJobUnsplittable``, and ``force_dsh`` pins
    the entry to the dsh executor so ``_execute_once`` never re-routes it
    through another worker's adapter via the config fallback.
    """
    vendor = _mixed_worker_vendor(worker)
    if vendor == "mimo":
        return model_policy.build_mimo_target(cfg), "mimo", None, False
    if vendor == "muse":
        return model_policy.build_muse_target(cfg), "muse", None, False
    if vendor == "codex":
        return model_policy.build_codex_target(cfg), "codex", None, False
    # dsh entry: resolve the REAL dsh default target explicitly, never
    # the job-level target.  ``None`` would fall back to
    # ``resolve_target(cfg)`` inside ``_execute_once``, which honours the
    # global builder target — with a Muse/Codex/MiMo builder that
    # misroutes the dsh entry into another worker's binary even when a
    # dsh binary is supplied.  A carried job-level target is honoured only
    # when it already names dsh (the target check runs before ``dsh_bin``
    # in ``_execute_once``, so only an explicit dsh target keeps this
    # entry on the dsh binary).
    target = None
    try:
        carried = (exec_kwargs or {}).get("model_spec")
    except Exception:
        carried = None
    carried_is_dsh = False
    if carried is not None:
        try:
            carried_vendor = _mixed_worker_vendor(
                {"vendor": _spec_field(carried, "vendor"),
                 "provider": _spec_field(carried, "provider")})
            carried_is_dsh = (carried_vendor == "dsh")
        except Exception:
            carried_is_dsh = False
    if carried_is_dsh:
        target = carried
    else:
        try:
            dsh_provider = _cfg_value(
                cfg, "dsh_provider", "") or model_policy.DEFAULT_PROVIDER
            dsh_model = _cfg_value(
                cfg, "dsh_model", "") or model_policy.DEFAULT_MODEL
            target = _resolve_target(
                cfg, provider=dsh_provider, model=dsh_model,
                source="mixed-dsh-default")
        except Exception:
            target = None
    dsh_bin = None
    broken = []
    try:
        candidates = []
        if isinstance(exec_kwargs, dict) and exec_kwargs.get("dsh_bin"):
            candidates.append(str(exec_kwargs.get("dsh_bin") or ""))
        for getter in (lambda: cfg.get("dsh_bin"),
                       lambda: getattr(cfg, "dsh_bin", "")):
            try:
                candidates.append(str(getter() or ""))
            except Exception:
                continue
        for cand in candidates:
            cand = cand.strip()
            if not cand:
                continue
            if _is_executable_file(cand):
                dsh_bin = cand
                break
            broken.append(cand)
    except Exception:
        dsh_bin = None
    if dsh_bin is None and broken:
        # A dsh binary was explicitly configured but none of the
        # candidates is usable: refuse instead of silently returning a
        # None bin that the config fallback would re-route into another
        # worker's adapter.
        raise MixedJobUnsplittable(
            "refused: mixed dsh worker has no usable dsh executable "
            "(configured dsh_bin %s is not an executable file)"
            % (broken[0],))
    transport = None
    if isinstance(exec_kwargs, dict):
        transport = (exec_kwargs.get("transport_name") or None)
    return target, transport, dsh_bin, True


def _resolve_mixed_worker_targets(cfg, workers, exec_kwargs):
    targets = []
    for worker in workers:
        try:
            targets.append(_mixed_worker_target(cfg, worker, exec_kwargs))
        except Exception as exc:
            name = worker.get("provider") or worker.get("vendor") or "unknown"
            raise MixedJobUnsplittable(
                "refused: cannot resolve a target for mixed job worker %s: %s"
                % (name, exc)) from exc
    return targets


def _mixed_cost_inputs(workers, targets):
    return [
        dict(worker, model=_spec_field(target, "model"),
             provider=_spec_field(target, "provider") or worker.get("provider"))
        for worker, (target, _transport, _bin, _force_dsh) in zip(workers, targets)
    ]


def _prompt_vendor_for_target(cfg, target):
    """Vendor word for prompt building: ``mimo``/``muse``/``codex`` keep native
    instructions; every other target keeps the dsh wording."""
    try:
        if _is_mimo_execution(cfg, target=target):
            return "mimo"
    except Exception:
        pass
    try:
        if _is_muse_execution(cfg, target=target):
            return "muse"
    except Exception:
        pass
    try:
        if _is_codex_execution(cfg, target=target):
            return "codex"
    except Exception:
        pass
    return "dsh"


def _crosscheck_mixed_vendors(run):
    """Distinct canonical vendors of a mixed job, else [].

    A mixed job has two or more vendor workers (brief 3.15.1 A.2); a
    single-vendor run (or a run without a worker list) is not mixed and
    keeps the single-environment crosscheck path.
    """
    vendors = []
    try:
        workers = run.get("original_workers") or run.get("workers") or []
    except Exception:
        return []
    for w in workers:
        if not isinstance(w, dict):
            continue
        try:
            vendor = _mixed_worker_vendor(w)
        except Exception:
            continue
        if vendor not in vendors:
            vendors.append(vendor)
    return vendors if len(vendors) >= 2 else []


def _crosscheck_assignment_cover(run):
    """Per-vendor write-set unions from persisted mixed assignments.

    Returns ``[(vendor, agents, [paths])]``; workers without persisted
    slices contribute nothing (legacy records predate assignment
    persistence and cannot do vendor affinity).
    """
    cover = []
    try:
        workers = run.get("original_workers") or run.get("workers") or []
    except Exception:
        return []
    for w in workers:
        if not isinstance(w, dict):
            continue
        try:
            vendor = _mixed_worker_vendor(w)
        except Exception:
            continue
        paths = []
        for sl in w.get("slices") or []:
            try:
                paths.extend(slice_write_set(sl))
            except Exception:
                continue
        if paths:
            try:
                agents = int(w.get("agents") or 1)
            except (TypeError, ValueError):
                agents = 1
            cover.append((vendor, agents, paths))
    return cover


def _crosscheck_part_paths(part):
    """Candidate file paths of one crosscheck part row."""
    files = []
    try:
        items = part if isinstance(part, list) else None
        if items is None:
            for key in ("write_set", "writes", "files", "files_expected",
                        "path"):
                value = (part or {}).get(key)
                if isinstance(value, str):
                    files.append(value)
                elif isinstance(value, (list, tuple)):
                    files.extend(str(x) for x in value if x)
    except Exception:
        pass
    return [f for f in files if f]


def _crosscheck_owner_of_paths(paths, cover, default=None):
    """First vendor whose assignment covers any of *paths* (else *default*)."""
    for rel in paths or []:
        try:
            probe = _normalise_slice_path(rel)
        except Exception:
            continue
        if not probe or os.path.isabs(str(probe)):
            continue
        for vendor, _agents, owned in cover:
            try:
                if any(_paths_overlap(path, probe) or
                       _paths_overlap(probe, path) for path in owned):
                    return vendor
            except Exception:
                continue
    return default


def _xcheck_unpack_exec(entry, run):
    """Unpack one fix-phase executor entry into its 4-tuple.

    Mixed fix rounds carry the full ``(target, transport, dsh_bin,
    force_dsh)`` tuple resolved by ``_mixed_worker_target``; legacy
    single-environment entries carry a bare target.  Returns the 4-tuple
    in both cases so a fix phase never drops the resolved transport,
    binary, or ``force_dsh`` pin (a dsh fix must not reselect another
    vendor's adapter when ``dsh_bin`` is a foreign-named wrapper).
    """
    if isinstance(entry, (tuple, list)):
        if len(entry) != 4:
            raise MixedJobUnsplittable(
                "refused: malformed crosscheck fix executor %r "
                "(need (target, transport, dsh_bin, force_dsh))"
                % (entry,))
        target, transport, dsh_bin, force_dsh = entry
        if target is None:
            raise MixedJobUnsplittable(
                "refused: malformed crosscheck fix executor %r "
                "(target must not be None)" % (entry,))
        return (target, transport, dsh_bin, bool(force_dsh))
    if entry is None:
        raise MixedJobUnsplittable(
            "refused: malformed crosscheck fix executor %r "
            "(need (target, transport, dsh_bin, force_dsh))"
            % (entry,))
    return (entry, None, None, False)


def _xcheck_scoped_checkout(workspace, vendor, round_no):
    """Copy ``workspace`` into a fresh per-vendor scoped checkout.

    Returns the scoped root path (str).  The caller runs that vendor's
    fix inside the scoped tree and merges approved files back with
    ``_xcheck_validate_and_merge``, then deletes the scoped tree.  One
    separate writable tree per vendor makes a later vendor unable to
    overwrite a sibling's code or evidence mid-round.  The copy reuses
    the same checked single-pass copier as worker isolation (Git and
    safe in-tree links preserved; escaping links and reparse points
    refused at copy time; any failure raises -- never a partial tree).
    """
    import tempfile
    try:
        dest = tempfile.mkdtemp(
            prefix="xcheck-fix-%s-%s-" % (round_no, vendor))
    except Exception as exc:
        raise MixedJobUnsplittable(
            "refused: cannot create a scoped fix checkout for %r: %s"
            % (vendor, exc))
    _copy_tree_checked(str(workspace), dest)
    return dest


def _xcheck_owned_files(vendor_groups, vendor):
    """Owned write-set paths for *vendor* from its grouped parts.

    Unions ``slice_write_set`` over the vendor's grouped parts so the
    pre-merge validator can refuse modifications to files the vendor
    does not own (sibling code).  Returns ``None`` when no path could
    be derived (attribution unavailable): the validator then refuses
    every code file and merges only the vendor's own evidence.  Never
    raises.
    """
    owned = []
    try:
        for entry in vendor_groups or []:
            try:
                _vend, _agents, vparts, _findings = entry
            except Exception:
                continue
            if _vend != vendor:
                continue
            for part in vparts or []:
                try:
                    for path in slice_write_set(part) or []:
                        text = str(path)
                        if text and text not in owned:
                            owned.append(text)
                except Exception:
                    continue
    except Exception:
        return None
    return owned or None


def _norm_evidence_name(name):
    """Canonical evidence filename form (lowercase alphanumerics only).

    Separators carry no meaning: ``crosscheck-muse.json``,
    ``crosscheck_muse.json`` and ``crosscheck.muse.json`` all normalize
    alike, so every spelling of a vendor's own artifact matches while
    dual-token smuggles and sibling names still refuse.
    """
    return "".join(
        ch for ch in str(name or "").lower()
        if ch in "abcdefghijklmnopqrstuvwxyz0123456789")


def _xcheck_preexisting_link(workspace, rel, full):
    """True when *rel* is the same symlink in *workspace* (not fix-made).

    The scoped checkout preserves safe in-tree links, so without this
    check a fix round in a link-containing repo would trip the symlink
    refusal on every pre-existing link.  Only links the fix created
    (absent in the workspace, or pointing elsewhere) refuse.  Never
    raises.
    """
    try:
        counterpart = os.path.join(workspace, rel)
        return (os.path.islink(counterpart)
                and os.readlink(counterpart) == os.readlink(full))
    except Exception:
        return False


def _xcheck_validate_and_merge(scoped, workspace, vendor, execution,
                               owned=None):
    """Validate a scoped fix diff and merge approved files back.

    Refuses (raises) when the scoped run touched a sibling vendor's
    evidence file, wrote a symlink/special file, produced invalid
    evidence JSON, or wrote a code file with no owned overlap --
    modified or brand-new (directory ownership covers nested files,
    so fixes can still add files under their owned dirs, but cannot
    plant files where they own nothing).  ``owned=None`` (attribution
    unavailable) refuses every code file: only the vendor's own
    evidence merges.  Every other changed file is copied back into
    ``workspace``.  Returns the list of merged paths.  A failed
    execution merges nothing and returns ``[]``.
    """
    import json as _json
    if not isinstance(execution, dict) or execution.get("status") != "ok":
        return []
    changed = []
    for root, dirs, files in os.walk(scoped):
        dirs[:] = [name for name in dirs if name.casefold() != ".git"]
        for name in list(dirs):
            full = os.path.join(root, name)
            try:
                rel = os.path.relpath(full, scoped)
            except Exception:
                rel = name
            if (os.path.islink(full) and not _xcheck_preexisting_link(
                    workspace, rel, full)):
                raise MixedJobUnsplittable(
                    "refused: crosscheck fix for %r wrote symlink %r"
                    % (vendor, rel))
        for name in files:
            if name.casefold() == ".git":
                continue
            # Win32 lookups can alias a trailing space or dot to a different
            # entry. Reject the enumerated spelling before accessing its path.
            if os.name == "nt" and name != name.rstrip(" ."):
                raise MixedJobUnsplittable(
                    "refused: crosscheck fix for %r wrote ambiguous Windows filename %r"
                    % (vendor, name))
            full = os.path.join(root, name)
            try:
                rel = os.path.relpath(full, scoped)
            except Exception:
                continue
            if os.path.islink(full):
                if _xcheck_preexisting_link(workspace, rel, full):
                    # Same link the workspace already has: not fix-made,
                    # and never merged (copy2 would dereference it).
                    continue
                raise MixedJobUnsplittable(
                    "refused: crosscheck fix for %r wrote symlink %r"
                    % (vendor, rel))
            if not os.path.isfile(full):
                # Fifo, socket, device: never read (a fifo blocks) and
                # never merge -- refuse like the worker verifier.
                raise MixedJobUnsplittable(
                    "refused: crosscheck fix for %r wrote special "
                    "file %r" % (vendor, rel))
            dest = os.path.join(workspace, rel)
            _existed = os.path.lexists(dest)
            try:
                with open(full, "rb") as handle:
                    new_bytes = handle.read()
            except Exception:
                continue
            old_bytes = None
            if _existed:
                if _is_reparse(dest) or not os.path.isfile(dest):
                    raise MixedJobUnsplittable(
                        "refused: crosscheck fix for %r merge target %r "
                        "is not a regular file" % (vendor, rel))
                try:
                    with open(dest, "rb") as handle:
                        old_bytes = handle.read()
                except Exception:
                    old_bytes = None
            if old_bytes is None or old_bytes != new_bytes:
                changed.append((rel, full, dest, new_bytes, _existed))
    vendor_tag = str(vendor or "").strip().lower()
    try:
        _expected_evidence = _norm_evidence_name(
            crosscheck_mod.vendor_artifact_name(vendor))
    except Exception:
        _expected_evidence = None
    allowed = set()
    for _own in (owned or []):
        _own_norm = _normalise_slice_path(_own)
        if _own_norm:
            allowed.add(_own_norm)
    for rel, _full, _dest, new_bytes, _existed in changed:
        base = os.path.basename(rel).lower()
        is_evidence = "crosscheck" in base and base.endswith(".json")
        # JF2: the evidence exemption is top-level only.  A nested or
        # hidden evidence-shaped path is not the vendor's artifact
        # (downstream collects exact top-level canonical names), so it
        # falls through to the owned-set gate below: unowned refuses,
        # owned-dir-nested merges as a regular file.
        _rel_fwd = rel.replace("\\", "/")
        # R11 c5-M1: whitespace norm-matches the canonical name
        # (" CROSSCHECK.mimo.json", "CROSSCHECK .mimo.json"), so the
        # artifact name must contain none (canonical names never do).
        _artifact_shape = ("/" not in _rel_fwd
                           and not base.startswith(".")
                           and not any(ch.isspace() for ch in base))
        if is_evidence and _artifact_shape:
            # Canonical-name rule: only the vendor's own per-vendor
            # artifact merges.  Dual-token smuggles and sibling names
            # refuse; an empty tag matches only the shared
            # CROSSCHECK.json fallback (anything else is at best an
            # inert stray -- and the validator must not wave it
            # through).  Downstream collects exact canonical names.
            if (_expected_evidence is None or _norm_evidence_name(base)
                    != _expected_evidence):
                raise MixedJobUnsplittable(
                    "refused: crosscheck fix for %r touched sibling "
                    "evidence %r" % (vendor, rel))
            try:
                _parsed = _json.loads(new_bytes.decode("utf-8"))
            except Exception as exc:
                raise MixedJobUnsplittable(
                    "refused: crosscheck fix for %r wrote invalid "
                    "evidence %r: %s" % (vendor, rel, exc))
            # R4A5 wave-2 F17: a missing findings key refuses like a
            # non-list one (the error below already demands a findings
            # list); an empty list still merges.
            if (not isinstance(_parsed, dict)
                    or not isinstance(_parsed.get("findings"), list)):
                raise MixedJobUnsplittable(
                    "refused: crosscheck fix for %r wrote malformed "
                    "evidence %r (need a JSON object with a findings list)"
                    % (vendor, rel))
            continue
        if owned is None:
            raise MixedJobUnsplittable(
                "refused: crosscheck fix for %r wrote code file %r "
                "with no owned set to check it against (attribution "
                "unavailable)" % (vendor, rel))
        rel_norm = _normalise_slice_path(rel)
        # Directory ownership covers nested files (the same
        # _paths_overlap write-set semantics as grouping and the worker
        # verifier): an exact match would brick fix rounds for
        # dir-owned parts, while merging every brand-new path would let
        # a fix plant files anywhere.  New files under the owned set
        # merge (fixes legitimately add files there); anything with no
        # owned overlap refuses, modified or brand-new.
        if not rel_norm or not any(
                _paths_overlap(_own, rel_norm) for _own in allowed):
            raise MixedJobUnsplittable(
                "refused: crosscheck fix for %r wrote unowned file %r"
                % (vendor, rel))
    merged = []
    try:
        _workspace_real = _realpath_str(workspace)
    except Exception:
        _workspace_real = ""
    for rel, _full, dest, _new_bytes, _existed in changed:
        try:
            if os.path.lexists(dest) and (
                    (_is_reparse(dest) or not os.path.isfile(dest))):
                raise MixedJobUnsplittable(
                    "refused: crosscheck fix for %r merge target %r "
                    "is not a regular file" % (vendor, rel))
            parent = os.path.dirname(dest)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            # Realpath containment: a symlinked parent in the workspace
            # would otherwise make copy2 write through it outside the
            # tree (same _resolved_within bar as the worker merge).
            if (not _workspace_real or not _resolved_within(
                    dest, _workspace_real)):
                raise MixedJobUnsplittable(
                    "refused: crosscheck fix for %r merge target %r "
                    "escapes the workspace" % (vendor, rel))
            _replace_file_copy(os.path.join(scoped, rel), dest)
            merged.append(dest)
        except MixedJobUnsplittable:
            raise
        except Exception as exc:
            raise MixedJobUnsplittable(
                "refused: crosscheck fix for %r merge failed on %r: %s"
                % (vendor, rel, exc))
    return merged


def _crosscheck_vendor_groups(record, run):
    """Group crosscheck parts+findings by owning vendor for mixed jobs.

    Returns ``[(vendor, agents, parts, findings)]`` or ``None`` when the
    run is not mixed, assignments are unknown (legacy records), or every
    part maps to one vendor (the single-environment path already covers
    that case).  Unmapped parts in a multi-vendor round refuse
    (``MixedJobUnsplittable``) instead of joining any vendor; groups
    without open items are omitted by the caller.
    """
    try:
        vendors = _crosscheck_mixed_vendors(run)
    except Exception:
        return None
    if not vendors:
        return None
    try:
        cover = _crosscheck_assignment_cover(run)
    except Exception:
        return None
    if not cover:
        return None
    parts = [p for p in (record or {}).get("parts") or []
             if isinstance(p, dict)]
    if not parts:
        return None
    owned = {}
    for part in parts:
        pid = str(part.get("id") or "")
        owner = _crosscheck_owner_of_paths(
            _crosscheck_part_paths(part), cover)
        owned[pid] = (owner, part)
    known = [v for v, _p in owned.values() if v]
    if not known:
        return None
    counts = {}
    for vendor in known:
        counts[vendor] = counts.get(vendor, 0) + 1
    majority = sorted(counts, key=lambda v: (-counts[v], v))[0]
    if len(set(known)) < 2 and all(
            (v or majority) == majority for v, _p in owned.values()):
        # Every part maps to one vendor: today's single path with that
        # vendor's target already runs inside one environment.
        single = [p for _v, p in owned.values()]
        findings = _crosscheck_findings_for(
            (record or {}).get("findings") or [],
            (record or {}).get("requirements") or [], owned, majority,
            cover)
        return [(majority, _cover_agents(cover, majority), single,
                 findings)]
    groups = {}
    for pid, (owner, part) in owned.items():
        if not owner:
            # R4A5 R3 B6: an unmappable part in a multi-vendor round
            # refuses instead of silently joining the majority vendor
            # (whose environment must never touch unattributed files).
            raise MixedJobUnsplittable(
                "refused: cannot map part ownership for part %r; "
                "aborting the fix grouping instead of assigning it "
                "to a vendor" % (pid,))
        groups.setdefault(owner, []).append(part)
    out = []
    for vendor in sorted(groups):
        findings = _crosscheck_findings_for(
            (record or {}).get("findings") or [],
            (record or {}).get("requirements") or [], owned, vendor,
            cover)
        out.append((vendor, _cover_agents(cover, vendor),
                    groups[vendor], findings))
    return out or None


def _xcheck_require_groups(record, run):
    """Vendor groups for a fix round, refusing unmappable mixed jobs.

    Wraps :func:`_crosscheck_vendor_groups`: a mixed job (two or more
    vendor workers) whose parts cannot be grouped -- no persisted
    slice assignments, no parts -- must refuse instead of falling
    through to the unscoped single-environment path, which would
    process both vendors' parts in one environment against the
    per-vendor isolation rule.  Non-mixed runs keep today's single
    path (returns ``None`` without raising).
    """
    groups = _crosscheck_vendor_groups(record, run)
    if groups is None and _crosscheck_mixed_vendors(run):
        raise MixedJobUnsplittable(
            "refused: mixed crosscheck fix needs an ownership "
            "mapping for its vendors but none could be derived "
            "(no persisted slice assignments)")
    return groups


def _crosscheck_tag_vendors(record, parts, pairs, run):
    """Tag crosscheck parts with their owning vendor (mixed jobs only).

    Every part row gains ``vendor``; the record gains ``part_vendors``
    (part id -> vendor) and ``vendor_pairing`` (vendor -> {part id:
    pair}), so each part's builder/checker crews are paired inside the
    same vendor's environment, never across vendors.  Non-mixed runs
    keep exactly today's shape (no vendor keys).  Never raises.
    """
    try:
        vendor_map = {}
        if _crosscheck_mixed_vendors(run):
            cover = _crosscheck_assignment_cover(run)
            for part in parts or []:
                if not isinstance(part, dict):
                    continue
                owner = _crosscheck_owner_of_paths(
                    _crosscheck_part_paths(part), cover)
                if owner:
                    vendor_map[str(part.get("id"))] = owner
                    part["vendor"] = owner
        if vendor_map:
            try:
                record["part_vendors"] = dict(vendor_map)
            except Exception:
                pass
            by_vendor = {}
            for pid, pair in (pairs or {}).items():
                by_vendor.setdefault(vendor_map.get(str(pid), ""),
                                     {})[pid] = pair
            try:
                record["vendor_pairing"] = by_vendor
            except Exception:
                pass
    except Exception:
        pass


def _collect_vendor_evidence(workspace, vendors):
    """Union of per-vendor ``CROSSCHECK.<vendor>.json`` evidence files.

    Mixed-team workers write their own evidence file (never the shared
    one), from their isolated trees through the approved-files merge
    (initial round) or serially (fix rounds).  This loads every
    vendor's file that parses as an ok artifact and unions them with
    vendor-namespaced ids, so a local id reused by two vendors (both
    emit ``F1``) never silently drops the second finding.  The union
    feeds :func:`crosscheck.merge_artifact` exactly like one shared
    file.  Returns ``{}`` when no vendor file is present; never raises.
    """
    datas = []
    spaces = []
    for raw_vendor in vendors or []:
        # Canonicalize (``deepseek``/``dsh`` -> ``dsh``): the contract
        # and the per-worker merge both key files by canonical vendor,
        # while run records may carry the provider spelling.
        try:
            probe = raw_vendor if isinstance(raw_vendor, dict) else {
                "vendor": raw_vendor, "provider": raw_vendor}
            vendor = _mixed_worker_vendor(probe)
        except Exception:
            vendor = raw_vendor
        try:
            name = crosscheck_mod.vendor_artifact_name(vendor)
        except Exception:
            continue
        try:
            if not name or name == crosscheck_mod.CROSSCHECK_FILE:
                continue
        except Exception:
            continue
        try:
            artifact = crosscheck_mod.load_artifact(workspace, name)
        except Exception:
            continue
        try:
            if artifact.get("status") == "ok" and isinstance(
                    artifact.get("data"), dict):
                datas.append(artifact["data"])
                spaces.append(vendor)
        except Exception:
            continue
    if not datas:
        return {}
    try:
        return crosscheck_mod.merge_vendor_artifacts(
            datas, namespaces=spaces)
    except TypeError:
        return crosscheck_mod.merge_vendor_artifacts(datas)
    except Exception:
        return {}


def _crosscheck_group_has_open(vparts, vfindings):
    """True when a vendor group owns anything a fix round must process.

    Requirements rows are unchecked by construction (checked ones are
    never scoped in); a finding counts when it is not closed
    (fixed/false_alarm/justified/duplicate).
    """
    for item in vfindings or []:
        if not isinstance(item, dict):
            continue
        if "checked_by" in item:
            return True
        try:
            from . import crosscheck as _cc_mod
            status = _cc_mod._finding_status(item)
        except Exception:
            status = str(item.get("status") or "")
        if status not in ("fixed", "false_alarm", "justified",
                          "duplicate"):
            return True
    return False


def _crosscheck_vendor_fix_task(cc, record, evaluation, round_no, prompt,
                                vendor, vparts, vfindings):
    """Vendor-scoped fix task plus its evidence file name.

    The record's requirements are scoped to the vendor's parts (by
    ``part_id``; rows without one stay in every vendor's task so no
    coverage is dropped), so a vendor never receives another vendor's
    requirement ids.  Each vendor writes its own
    ``CROSSCHECK.<vendor>.json`` evidence file; the caller merges them
    before the single independent review.
    """
    try:
        owned = {str(part.get("id")) for part in vparts or []
                 if isinstance(part, dict) and part.get("id")}
    except Exception:
        owned = set()
    sub_record = dict(record or {})
    sub_record["parts"] = list(vparts or [])
    sub_record["findings"] = list(vfindings or [])
    try:
        scoped = []
        for req in (record or {}).get("requirements") or []:
            if not isinstance(req, dict):
                continue
            pid = str(req.get("part_id") or "")
            if pid and pid not in owned:
                continue
            scoped.append(req)
        sub_record["requirements"] = scoped
    except Exception:
        pass
    artifact = crosscheck_mod.vendor_artifact_name(vendor)
    task = crosscheck_mod.build_fix_task(
        cc, sub_record, evaluation, round_no, prompt,
        artifact_name=artifact)
    task += ("\n\nScope: this round covers only the "
             "%s-owned parts listed above; do not "
             "touch another vendor's files. Write your evidence to `%s`."
             % (vendor, artifact))
    return task, artifact


def _crosscheck_worker_contract(cc, planned, pair_map, prompt,
                                planned_parts, worker, vendor, fallback):
    """Vendor-local crosscheck contract for one mixed worker (or fallback).

    Parts are attributed by write-set overlap between the worker's
    slices and the planned parts -- never by name -- so a worker's
    prompt carries only its OWN parts, pairings and evidence file.  The
    global *fallback* contract is kept only when the worker owns every
    part (single-vendor effective, no sibling exists) or crosscheck is
    off; a mapping miss (owns none) or any mapping failure refuses the
    dispatch instead of using the global contract.
    """
    try:
        if not (cc and planned_parts and isinstance(worker, dict)
                and worker.get("slices")):
            return fallback
        writes = []
        for sl in worker.get("slices") or []:
            if isinstance(sl, dict):
                writes.extend(slice_write_set(sl))
        owned = []
        for part in planned_parts or []:
            if not isinstance(part, dict):
                continue
            pid = str(part.get("id") or "")
            if not pid or pid in owned:
                continue
            for cand in slice_write_set(part):
                hit = False
                for have in writes:
                    try:
                        if _paths_overlap(have, cand) or _paths_overlap(
                                cand, have):
                            hit = True
                            break
                    except Exception:
                        continue
                if hit:
                    owned.append(pid)
                    break
        total = len([p for p in planned_parts or []
                     if isinstance(p, dict)])
        if owned and len(owned) < total:
            return crosscheck_mod.build_vendor_contract(
                cc, planned, pair_map, prompt, owned, vendor)
        if not owned:
            raise MixedJobUnsplittable(
                "refused: cannot map part ownership for vendor %r; "
                "aborting dispatch instead of using the global contract"
                % (vendor,))
    except MixedJobUnsplittable:
        raise
    except Exception as exc:
        raise MixedJobUnsplittable(
            "refused: ownership mapping failed for vendor %r: %s; "
            "aborting dispatch instead of using the global contract"
            % (vendor, exc))
    return fallback


def _typed_vendor_entry(proc, run, worker_key):
    """Typed vendor proc entry for durable cancel registration.

    Captures ``{pid, start_time, pgid, run_id, worker_key}`` while the
    Popen is provably alive so ``cancel_job`` can verify identity (and
    job ownership) immediately before signalling instead of trusting a
    bare reused pid.  Returns ``None`` when nothing usable was captured.
    Never raises.
    """
    try:
        pid = int(getattr(proc, "pid", 0) or 0)
    except Exception:
        return None
    if not pid or pid == os.getpid():
        return None
    try:
        run_id = str((run or {}).get("id") or "")
    except Exception:
        run_id = ""
    start_time = None
    try:
        start_time = platforms.proc_start_time(pid)
    except Exception:
        start_time = None
    pgid = None
    if os.name != "nt":
        try:
            pgid = int(os.getpgid(pid))
        except (OSError, ValueError, TypeError):
            pgid = None
    return {"pid": pid, "start_time": start_time, "pgid": pgid,
            "run_id": run_id or None, "worker_key": worker_key}


def _cover_agents(cover, vendor):
    """Agent count of the first cover entry for *vendor* (else 1)."""
    for vend, agents, _paths in cover or []:
        if vend == vendor:
            try:
                return max(1, int(agents or 1))
            except (TypeError, ValueError):
                return 1
    return 1


def _crosscheck_findings_for(findings, requirements, owned, vendor,
                               cover=None):
    """Findings + unchecked requirements owned by *vendor*.

    Ownership follows the finding's ``part_id`` (else its ``file``
    coverage, else the caller-supplied fallback vendor): a fix round for
    one vendor never processes another vendor's parts.
    """
    scoped = []
    for item in findings or []:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("part_id") or "")
        owner = None
        if pid and pid in owned:
            owner = owned[pid][0]
        if owner is None:
            try:
                from . import crosscheck as _cc_mod
                status = _cc_mod._finding_status(item)
            except Exception:
                status = str(item.get("status") or "")
            if status in ("fixed", "false_alarm", "justified",
                          "duplicate"):
                continue
            owner = (_crosscheck_owner_of_paths(
                [str(item.get("file") or "")], cover or [],
                None) or vendor)
        if (owner or vendor) == vendor:
            scoped.append(item)
    for item in requirements or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("checked_by") or "").strip():
            continue
        pid = str(item.get("part_id") or "")
        owner = (owned.get(pid, (None, None))[0] if pid else None)
        if (owner or vendor) == vendor:
            scoped.append(item)
    return scoped


def _sweep_probe_procs(procs):
    """Best-effort tree-kill of probe processes still alive after a probe."""
    for proc in procs or []:
        try:
            if proc is None or proc.poll() is not None:
                continue
            if os.name == "nt":
                platforms.terminate_tree(
                    getattr(proc, "pid", None), timeout=2.0)
            else:
                try:
                    doomed = platforms.descendant_pids(
                        getattr(proc, "pid", None)) or []
                except Exception:
                    doomed = []
                platforms.kill_tree(
                    getattr(proc, "pid", None), grace=2.0,
                    alive=(lambda _pid, _p=proc: _p.poll() is None),
                    descendants=doomed)
        except Exception:
            continue


def _probe_usage_entry(label, vendor, probed_run):
    """Per-probe metered usage for the vendor the probe actually ran on."""
    if not isinstance(probed_run, dict):
        return None
    tokens_in = probed_run.get("tokens_in")
    tokens_out = probed_run.get("tokens_out")
    cost = probed_run.get("estimated_cost_usd")
    if tokens_in is None and tokens_out is None and cost is None:
        return None
    try:
        entry = {"label": label, "vendor": vendor,
                 "tokens_in": int(tokens_in or 0),
                 "tokens_out": int(tokens_out or 0),
                 "estimated_cost_usd": (None if cost is None
                                        else _as_cost(cost)),
                 "priced_cost_subtotal_usd": probed_run.get("priced_cost_subtotal_usd")}
    except (TypeError, ValueError):
        return None
    # Session logs the probe wrote: worker scans must exclude them so the
    # same log is never priced twice (the probe's own entry bills it).
    try:
        logs = list(probed_run.get("session_logs") or [])
    except Exception:
        logs = []
    if logs:
        entry["session_logs"] = logs
    return entry


def _quota_probe_targets(cfg, workspace, targets, timeout=60.0, role="builder",
                         cancel_check=None, usage_sink=None,
                         contributor_ok=None):
    """Probe the EXACT builder model of each target before dispatch.

    Returns ``None`` when every probe passes (or fails only
    infrastructurally — a killed/stalled/timeout ping says nothing about
    quota, same rule as the reviewer preflight), else an error string
    carrying the vendor's remedy and reset time.  A quota failure must
    prevent the team launch: callers refuse the dispatch when this returns
    non-None.

    Probes run through the worker adapters' ``execute`` (same cancel and
    tree-kill semantics as a worker run, with the EXACT model) instead of
    the bare ``ping`` helpers, so a cancelled dispatch cannot leave a
    probe's process tree behind.  Metered probe usage is appended to
    ``usage_sink`` (when given) so the vendor that ran the probe is billed
    for it exactly like a worker run.
    """
    try:
        from . import mimo_worker as _mimo_worker
    except Exception:
        _mimo_worker = None
    try:
        from . import muse_worker as _muse_worker
    except Exception:
        _muse_worker = None
    try:
        from . import codex_worker as _codex_worker
    except Exception:
        _codex_worker = None
    ready_task = "Reply with exactly READY and nothing else."
    for label, target in (targets or []):
        if callable(cancel_check):
            try:
                if cancel_check():
                    return None
            except Exception:
                pass
        vendor = _mixed_worker_vendor(
            {"vendor": _spec_field(target, "vendor"),
             "provider": _spec_field(target, "provider")})
        model = _spec_field(target, "model") or ""
        probe_procs = []
        try:
            tmp_root = tempfile.mkdtemp(prefix="builder-probe-")
        except Exception:
            tmp_root = None
        try:
            if vendor == "mimo" and _mimo_worker is not None:
                try:
                    probed_run = _mimo_worker.execute(
                        cfg, tmp_root or workspace, ready_task,
                        model=(model or None), label="probe",
                        sandbox="read-only", timeout=timeout,
                        cancel_check=cancel_check,
                        proc_cb=probe_procs.append)
                except Exception as exc:
                    probed_run = {"status": "error", "answer": None,
                                  "error": str(exc),
                                  "stop_reason": "error"}
                if usage_sink is not None:
                    entry = _probe_usage_entry(label, "mimo", probed_run)
                    if entry is not None:
                        usage_sink.append(entry)
                probed = {"ok": (
                    probed_run.get("status") == "ok"
                    and "READY" in str(probed_run.get("answer") or "")),
                    "answer": probed_run.get("answer"),
                    "error": (probed_run.get("error")
                              or probed_run.get("stderr_tail"))}
                if probed.get("ok"):
                    continue
                if _preflight_infrastructure_failure(probed_run):
                    continue
                text = str(probed.get("error") or probed.get("answer") or "")
                # Prefer the adapter's structured classification (class /
                # reset / source attached by execute for the model that
                # actually ran): re-sniffing the rendered remedy prose
                # self-confirms the embedded Xiaomi remedy even when the
                # run was billed by another vendor (brief R3 #8).
                classified = {}
                if isinstance(probed_run, dict) and probed_run.get(
                        "error_class"):
                    classified = {
                        "class": probed_run.get("error_class"),
                        "remedy": (probed_run.get("remedy")
                                   or probed_run.get("error") or text),
                        "reset": (probed_run.get("quota_reset") or ""),
                        "limit_source": (probed_run.get("limit_source")
                                         or ""),
                    }
                else:
                    try:
                        classified = _mimo_worker.classify_error(
                            text, model=model)
                    except TypeError:
                        try:
                            classified = _mimo_worker.classify_error(text)
                        except Exception:
                            classified = {}
                    except Exception:
                        classified = {}
                if (classified or {}).get("class") == "quota":
                    remedy = str(classified.get("remedy") or text).strip()
                    reset = str(classified.get("reset") or "").strip()
                    detail = remedy
                    if reset and reset not in detail:
                        detail += " Reset at %s." % reset
                    return ("mixed worker %s: quota probe failed for model "
                            "%s: %s" % (label, model or "default", detail))
                continue
            if vendor == "muse" and _muse_worker is not None:
                try:
                    _probe_extra = {}
                    if contributor_ok is not None:
                        _probe_extra["contributor_ok"] = contributor_ok
                    probed_run = _muse_worker.execute(
                        cfg, tmp_root or workspace, ready_task,
                        model=(model or None), role="probe",
                        timeout=timeout, cancel_check=cancel_check,
                        proc_cb=probe_procs.append, **_probe_extra)
                except Exception as exc:
                    probed_run = {"status": "error", "answer": None,
                                  "error": str(exc),
                                  "stop_reason": "error"}
                if usage_sink is not None:
                    entry = _probe_usage_entry(label, "muse", probed_run)
                    if entry is not None:
                        usage_sink.append(entry)
                probed = {"ok": (
                    probed_run.get("status") == "ok"
                    and "READY" in str(probed_run.get("answer") or "")),
                    "answer": probed_run.get("answer"),
                    "error": (probed_run.get("error")
                              or probed_run.get("stderr_tail"))}
                if probed.get("ok"):
                    continue
                if _preflight_infrastructure_failure(probed_run):
                    continue
                text = str(probed.get("error") or probed.get("answer") or "")
                try:
                    classified = _muse_worker.classify_error(text)
                except Exception:
                    classified = {}
                if (classified or {}).get("class") in ("quota", "auth"):
                    detail = str(classified.get("remedy") or text).strip()
                    reset = str((classified or {}).get("reset") or "").strip()
                    if reset and reset not in detail:
                        detail += " Reset at %s." % reset
                    return ("mixed worker %s: quota probe failed for model "
                            "%s: %s" % (label, model or "default", detail))
                continue
            if vendor == "codex" and _codex_worker is not None:
                try:
                    probed_run = _codex_worker.execute(
                        cfg, tmp_root or workspace, ready_task,
                        model=(model or None), role="probe",
                        timeout=timeout, cancel_check=cancel_check,
                        proc_cb=probe_procs.append)
                except Exception as exc:
                    probed_run = {"status": "error", "answer": None,
                                  "error": str(exc),
                                  "stop_reason": "error"}
                if usage_sink is not None:
                    entry = _probe_usage_entry(label, "codex", probed_run)
                    if entry is not None:
                        usage_sink.append(entry)
                probed = {"ok": (
                    probed_run.get("status") == "ok"
                    and "READY" in str(probed_run.get("answer") or "")),
                    "answer": probed_run.get("answer"),
                    "error": (probed_run.get("error")
                              or probed_run.get("stderr_tail"))}
                if probed.get("ok"):
                    continue
                if _preflight_infrastructure_failure(probed_run):
                    continue
                text = str(probed.get("error") or probed.get("answer") or "")
                if _is_quota_failure({"error": text}) or _is_no_balance(
                        {"error": text}):
                    return ("mixed worker %s: quota probe failed for model "
                            "%s: %s"
                            % (label, model or "default",
                               provider_error_message(
                                   {"error": text, "provider": "codex",
                                    "model": model}, cfg, role=role)))
                continue
            # dsh/unknown: a near-free READY ping with the EXACT target, like
            # the reviewer preflight.  Only quota/balance failures block the
            # launch; anything else (killed/stalled/transient) proceeds.
            try:
                probed = _execute_once(
                    cfg, workspace, ready_task,
                    limit=min(120.0, float(timeout or 60.0)),
                    label="builder-probe", policy=safety.resolve(
                        {}, cfg, reviewer=True),
                    model_spec=target, role="probe",
                    cancel_check=cancel_check,
                    proc_cb=probe_procs.append,
                    contributor_ok=contributor_ok,
                    whole_job_limit=_WHOLE_JOB_LIMIT_UNSET)
            except Exception as exc:
                continue
            if not isinstance(probed, dict):
                continue
            if usage_sink is not None:
                launched_vendor = real_vendor_of(probed)
                if launched_vendor == "unknown":
                    launched_vendor = _mixed_worker_vendor(
                        {"vendor": _spec_field(target, "vendor"),
                         "provider": _spec_field(target, "provider")})
                entry = _probe_usage_entry(label, launched_vendor, probed)
                if entry is not None:
                    usage_sink.append(entry)
            if probed.get("status") == "ok":
                continue
            if _preflight_infrastructure_failure(probed):
                continue
            if _is_quota_failure(probed) or _is_no_balance(probed):
                execution = dict(probed)
                execution.setdefault("provider",
                                     _spec_field(target, "provider"))
                execution.setdefault("model", _spec_field(target, "model"))
                return ("mixed worker %s: quota probe failed for model %s: %s"
                        % (label, model or "default",
                           provider_error_message(execution, cfg, role=role)))
        finally:
            _sweep_probe_procs(probe_procs)
            if tmp_root:
                try:
                    shutil.rmtree(tmp_root, ignore_errors=True)
                except Exception:
                    pass
    return None


def _checkpoint_assignments(run, cfg):
    if not run.get("id") or not getattr(cfg, "state_dir", None):
        return
    checkpoint = checkpoints.Checkpoint(Path(cfg.state_dir) / "checkpoints", run["id"])
    manifest = checkpoint.load()
    if not manifest:
        return
    metadata = dict(manifest.get("metadata") or {})
    spec = dict(metadata.get("spec") or {})
    for name in ("workers", "original_workers", "planned_slices", "unfinished_slices"):
        if name in run:
            spec[name] = run[name]
    metadata["spec"] = spec
    checkpoint.update(metadata=metadata)


def _persist_mixed_live(run, cfg):
    """Durably persist mixed-team live state; never raises.

    Writes the run record (no ledger movement: phase totals are settled
    at phase end) and mirrors ``workers_status`` / ``worker_resume`` /
    ``vendor_pids`` into the job status file when one exists, so
    ``crewforeman_status`` and ``crewforeman_cancel`` see per-worker
    sessions and process trees while workers still run.
    """
    try:
        if not isinstance(run, dict) or not run.get("id"):
            return
        save_run(run, cfg, ledger=False)
    except Exception:
        pass
    try:
        jobs_dir = getattr(cfg, "jobs_dir", None)
        if hasattr(cfg, "get"):
            try:
                jobs_dir = cfg.get("jobs_dir", jobs_dir)
            except TypeError:
                pass
        if not jobs_dir:
            return
        status_path = Path(str(jobs_dir)) / (str(run["id"]) + ".status.json")
        if not status_path.is_file():
            return
        try:
            from . import jobs as _jobs_mod
        except Exception:
            return
        fields = {}
        for key in ("workers_status", "worker_resume", "vendor_pids",
                    "unfinished_slices", "checkout_data_loss"):
            try:
                value = run.get(key)
            except Exception:
                continue
            if value is not None:
                fields[key] = value
        if fields:
            _jobs_mod.write_status(status_path, **fields)
    except Exception:
        pass


def _w2_claim_takeover(claim_path, me, ttl_seconds=1800.0):
    """Stale-takeover half of a resume checkout claim, serialized (JF1).

    Reads the current claim, refuses live holders, and otherwise removes
    and re-creates the claim file -- all under an inter-process file lock
    so two overlapping stale-takeover resumes cannot both win (the old
    unlocked remove-then-create let both return True sharing one
    checkout).  Returns True when this caller now holds the claim.
    Any failure (including lock timeout) returns False: the caller
    treats the checkout as held and reseeds fresh with a data-loss
    entry (fail closed).
    """
    try:
        with platforms.file_lock(
                str(claim_path) + ".lock", timeout=30.0):
            missing = False
            try:
                with open(claim_path) as _fh:
                    _cur = json.load(_fh)
            except FileNotFoundError:
                _cur = {}
                missing = True
            except (OSError, ValueError):
                return False
            if not missing and (not isinstance(_cur, dict)
                                     or type(_cur.get("pid")) is not int or _cur["pid"] <= 0):
                return False
            try:
                holder_pid = _cur.get("pid")
                if holder_pid == (me or {}).get("pid"):
                    if type(_cur.get("thread")) is not int:
                        return False
                    _alive = any(t.ident == _cur.get("thread") and t.is_alive()
                                 for t in threading.enumerate())
                else:
                    _alive = platforms.pid_alive(holder_pid)
                if _alive:
                    return False
            except Exception:
                return False
            try:
                os.remove(claim_path)
            except Exception:
                pass
            try:
                _fd = os.open(claim_path,
                              os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except Exception:
                return False
            try:
                with os.fdopen(_fd, "w", encoding="utf-8") as claim:
                    json.dump(me, claim)
            except OSError:
                os.unlink(claim_path)
                return False
            return True
    except Exception:
        return False


def _dispatch_mixed_workers(cfg, workspace, task, workers, run=None,
                            slices=None, exec_kwargs=None,
                            prompt_builder=None):
    """Run one process per vendor worker concurrently on disjoint slices.

    Reuses the existing ``_execute_once`` primitive per vendor (one thread
    each, so both vendors execute at the same time), merges the per-vendor
    results with ``merge_vendor_results`` and returns a combined execution
    result for the single downstream gate + final review.  Lifecycle goes
    through ``VendorProcessRegistry``: per-worker live status (vendor,
    agents, last tool), ``cancel_all`` on cancel, per-worker ``resume_args``
    (MiMo uses ``-s``), and ``record_failure`` so one worker failing does
    not kill its sibling.  Per-vendor usage/cost is recorded on ``run`` as
    ``usage_by_vendor`` / ``cost_by_vendor`` with ``vendor_limits``.
    """
    import threading as _threading
    try:
        from . import config as _cfg_mod
    except Exception:
        import config as _cfg_mod

    exec_kwargs = dict(exec_kwargs or {})
    run = run if run is not None else {}
    workers = [dict(w, slices=list(w.get("slices") or []))
               for w in (workers or [])]
    # --- 3.15.1 I.2: partition BEFORE dispatch.  PLAN.json is written by the
    # builders LATER, so it is empty here; resolve the slices up front (lead
    # slices, else one cheap planning call) that writes PLAN.json slices with
    # disjoint write sets.  If no disjoint split exists, REFUSE the mixed job
    # instead of handing both workers the whole task.
    if any(w.get("slices") for w in workers):
        # Resume with original per-worker assignments (vendor affinity):
        # keep them verbatim instead of redistributing.  The plain
        # round-robin split below APPENDS, so running it here would
        # duplicate slices and move them across vendors.
        slices = [s for w in workers for s in w.get("slices") or []]
        err = _validate_partition(slices, workspace=workspace)
        if err is not None:
            raise MixedJobUnsplittable(
                "refused: resumed mixed job assignments cannot be split "
                "into slices with disjoint write sets (%s); refusing to "
                "dispatch duplicate work" % err)
        run["planned_slices"] = list(slices)
    else:
        slices = _resolve_partition(cfg, workspace, task, workers, run,
                                    slices, exec_kwargs)
        run["planned_slices"] = list(slices)
        workers = split_slices_for_workers(workers, slices)
    # Every worker needs a NONEMPTY assignment: an empty worker would
    # otherwise receive the whole task and duplicate the sibling's work.
    for w in workers:
        if not w.get("slices"):
            raise MixedJobUnsplittable(
                "refused: mixed job worker %s has an empty assignment "
                "(%d slices for %d workers); refusing to dispatch duplicate "
                "work" % (w.get("provider") or w.get("vendor") or "?",
                           len(slices), len(workers)))
    # Belt and suspenders: the merged write sets must still be disjoint
    # after assignment (canonicalized paths, directories cover contents).
    if not worker_partitions_disjoint(workers):
        raise MixedJobUnsplittable(
            "refused: mixed job worker assignments overlap; refusing to "
            "dispatch duplicate work")
    # Persist each worker's own assignment on the run record: resume must
    # restore the ORIGINAL per-worker slices (vendor affinity), never
    # redistribute unfinished slices across all workers.
    try:
        if isinstance(run.get("workers"), list) and len(
                run["workers"]) == len(workers):
            for _i, _w in enumerate(workers):
                if isinstance(run["workers"][_i], dict):
                    run["workers"][_i]["slices"] = [
                        dict(s) if isinstance(s, dict)
                        else {"name": str(s), "goal": "",
                              "write_set": [str(s)]}
                        for s in _w.get("slices") or []]
    except Exception:
        pass

    _checkpoint_assignments(run, cfg)
    limits = {}
    try:
        limits = dict(_cfg_mod.vendor_agent_limits(cfg) or {})
    except Exception:
        limits = {}
    run["vendor_limits"] = limits

    # Resolve each worker's target INDEPENDENTLY (never the shared builder
    # target): MiMo/Muse/Codex workers get their own worker target and
    # binary, and the dsh entry resolves the real dsh default target and
    # binary even when the job-level target names another worker.
    worker_targets = (exec_kwargs.pop("resolved_worker_targets", None)
                      or _resolve_mixed_worker_targets(cfg, workers, exec_kwargs))
    priced_workers = _mixed_cost_inputs(workers, worker_targets)

    # Probe the EXACT model of every worker before any launch: a quota
    # failure prevents the whole team launch (no worker process starts) and
    # returns the vendor's remedy with the reset time.
    try:
        probe_timeout = float(exec_kwargs.get("limit") or 60.0)
    except (TypeError, ValueError):
        probe_timeout = 60.0
    probe_usage = []
    quota_error = None
    if _optional_paid_setup_allowed(run, cfg):
        quota_error = _quota_probe_targets(
            cfg, workspace,
            [("builder-%s" % (w.get("provider") or w.get("vendor") or idx),
              target)
             for idx, (w, (target, _t, _b, _p)) in enumerate(
                 zip(workers, worker_targets))],
            timeout=min(120.0, probe_timeout), role="builder",
            cancel_check=exec_kwargs.get("cancel_check"),
            usage_sink=probe_usage,
            contributor_ok=exec_kwargs.get("contributor_ok"))
        run.setdefault("mixed_setup_usage", []).extend(probe_usage)
    if quota_error:
        reg = VendorProcessRegistry()
        for idx, w in enumerate(workers):
            key = "w%d" % idx
            reg.register(key, w.get("vendor") or "dsh", w.get("agents") or 1)
            reg.record_failure(key, quota_error)
        merged = {"status": "error", "answers": [],
                  "errors": [{"vendor": _mixed_worker_vendor(w),
                              "error": quota_error} for w in workers],
                  "tokens_in": 0, "tokens_out": 0, "total_tokens": 0,
                  "estimated_cost_usd": 0.0, "cost_known": True,
                  "per_vendor": [], "transport": "mixed",
                  "error": quota_error,
                  "vendor_registry_status": reg.status(),
                  "worker_resume": reg.resume_args(),
                  "usage_by_vendor": {},
                  "quota_blocked": True}
        run["workers_status"] = reg.status()
        run["worker_resume"] = reg.resume_args()
        run["usage_by_vendor"] = {}
        run["cost_by_vendor"] = {}
        return merged

    limit_sources = {}
    for w in workers:
        vendor = _mixed_worker_vendor(w)
        vkey = {"mimo": "mimo", "muse": "muse",
                "codex": "codex"}.get(vendor, "deepseek")
        if vendor == "muse":
            probed = _ensure_muse_probe(
                run, cfg, cancel_check=exec_kwargs.get("cancel_check"))
            if not int(limits.get(vkey) or 0) > 0 or probed.get("probe_ok"):
                limits[vkey] = int(probed.get("limit")
                                   or concurrency.FALLBACK_CONCURRENCY)
                limit_sources[vkey] = str(probed.get("source") or "probe")
            else:
                limit_sources[vkey] = "config"
        elif not int(limits.get(vkey) or 0) > 0:
            det = _detect_worker_concurrency(
                cfg, run=run, workspace=workspace,
                cancel_check=exec_kwargs.get("cancel_check"),
                allow_probe=False, vendor_override=vendor)
            limits[vkey] = int(det.get("limit")
                               or concurrency.FALLBACK_CONCURRENCY)
            limit_sources[vkey] = str(det.get("source") or "default")
        else:
            limit_sources[vkey] = "config"
    run["vendor_limits"] = limits
    run["vendor_limit_sources"] = limit_sources

    reg = VendorProcessRegistry()
    for idx, w in enumerate(workers):
        key = "w%d" % idx
        vendor = _mixed_worker_vendor(w)
        vkey = {"mimo": "mimo", "muse": "muse",
                "codex": "codex"}.get(vendor, "deepseek")
        reg.register(key, vendor, w.get("agents") or 1,
                     checkpoint=(run.get("worker_checkpoints") or {}).get(key),
                     concurrency_limit=limits.get(vkey))
        restored = ((exec_kwargs.get("worker_sessions") or {}).get(key)
                    if isinstance(exec_kwargs.get("worker_sessions"), dict)
                    else None)
        if restored:
            reg._workers[key]["session_id"] = str(restored)

    _live_persist_at = [0.0]

    def _publish_live(force=False):
        try:
            run["workers_status"] = reg.status()
            run["worker_resume"] = reg.resume_args()
        except Exception:
            pass
        # Durable live state (throttled): a kill mid-dispatch must not
        # lose per-worker sessions, and crewforeman_status reads the run
        # record, so persist assignments/sessions while workers run.
        # In-memory-only updates left the live test reading its own dict
        # and resume with no sessions to restore.  Wall-clock throttle:
        # some sandboxes boot the monotonic clock near zero, which would
        # delay the first durable write past the whole dispatch.
        try:
            now = time.time()
            if force or (now - _live_persist_at[0]) >= 10.0:
                _live_persist_at[0] = now
                _persist_mixed_live(run, cfg)
        except Exception:
            pass

    # The quota probes ran on the vendors before any worker launched.
    # Their metered usage is reported separately (``builder_probe_usage``)
    # so the per-vendor worker totals keep their exact contract; their
    # session logs join the caller's exclusion set so worker scans never
    # price the same log twice.
    try:
        _excluded = exec_kwargs.get("exclude_logs")
        if not hasattr(_excluded, "add"):
            _excluded = set(_excluded or [])
            exec_kwargs["exclude_logs"] = _excluded
        for _entry in probe_usage:
            for _log in (_entry or {}).get("session_logs") or []:
                try:
                    _excluded.add(_log)
                except Exception:
                    pass
        _probe_totals = {}
        for _entry in probe_usage:
            if not isinstance(_entry, dict):
                continue
            _v = str(_entry.get("vendor") or "dsh")
            _slot = _probe_totals.setdefault(
                _v, {"tokens_in": 0, "tokens_out": 0,
                     "cost_usd": 0.0, "cost_known": True})
            try:
                _slot["tokens_in"] += int(_entry.get("tokens_in") or 0)
                _slot["tokens_out"] += int(_entry.get("tokens_out") or 0)
            except (TypeError, ValueError):
                pass
            _cost = _entry.get("estimated_cost_usd")
            if _cost is None:
                _slot["cost_known"] = False
            else:
                try:
                    _slot["cost_usd"] = round(
                        _slot["cost_usd"] + _as_cost(_cost), 6)
                except (TypeError, ValueError):
                    _slot["cost_known"] = False
        for _v, _slot in _probe_totals.items():
            if not _slot["cost_known"]:
                _slot["cost_usd"] = None
        run["builder_probe_usage"] = _probe_totals
    except Exception:
        pass

    # Live status BEFORE the threads join so status shows each worker while
    # it runs (not only after the merge).
    _publish_live()

    base_cc = exec_kwargs.get("cancel_check")

    def _wrapped_cc(*_a, **_k):
        fired = bool(base_cc(*_a, **_k)) if base_cc else False
        if fired:
            reg.cancel_all()
        return fired

    results = [None] * len(workers)
    failures = [None] * len(workers)
    # Every launched attempt per worker (verify-failed ones included):
    # the merge reports only verified finals, but cost/tokens must
    # account every paid attempt, not just the surviving retry.
    attempts = [[] for _w in workers]

    def _worker_task(base, w):
        parts = [base]
        if w.get("slices"):
            lines = []
            for s in w["slices"]:
                if isinstance(s, dict):
                    ws = slice_write_set(s)
                    lines.append("- %s (writes: %s)" % (
                        s.get("name") or "slice", ", ".join(ws) or "?"))
                else:
                    lines.append("- %s" % s)
            parts.append(
                "## Assigned slices (vendor %s - disjoint; do NOT touch "
                "slices assigned to the other vendor)\n%s"
                % (w.get("provider") or w.get("vendor"), "\n".join(lines)))
        return "\n\n".join(parts)

    def _base_task(w, target):
        # Each worker's prompt is built INDEPENDENTLY: its own agent count
        # and its own vendor instructions (MiMo-native actor/task wording
        # for MiMo, Harness wording otherwise).
        if callable(prompt_builder):
            vendor = _mixed_worker_vendor(w)
            vkey = {"mimo": "mimo", "muse": "muse",
                    "codex": "codex"}.get(vendor, "deepseek")
            try:
                agents = int(w.get("agents") or 1)
            except (TypeError, ValueError):
                agents = 1
            per_limit = limits.get(vkey) or None
            try:
                return prompt_builder(w, vendor, max(1, agents), per_limit)
            except Exception:
                pass
        return task

    retired_worker_roots = []
    settled_retry_costs = {}
    initial_outcomes = {}
    retry_cost_lock = _threading.Lock()

    def _finish_one(idx, w, res):
        """Record one worker result; returns True when it counts as done."""
        key = "w%d" % idx
        if not isinstance(res, dict):
            failures[idx] = RuntimeError("worker returned no result")
            reg.record_failure(key, "worker returned no result")
            return False
        # I.3: attribute usage/status to what ACTUALLY ran (transport /
        # vendor evidence stamped by _execute_once), never to the
        # requested label alone.  A result with no execution evidence at
        # all keeps the requested vendor: nothing contradicts it.
        real = real_vendor_of(res)
        if real == "unknown":
            real = str(w.get("vendor") or "dsh")
        launched = _worker_started(res)
        if launched:
            # Every paid attempt is recorded up front (registry totals
            # are additive): a later write-verification failure or a
            # superseding retry must not erase this attempt's spend.
            reg._workers[key]["executed_vendor"] = real
            reg._workers[key]["vendor"] = real
            try:
                attempts[idx].append(res)
            except Exception:
                pass
            reg.record_usage(key, tokens_in=res.get("tokens_in"),
                             tokens_out=res.get("tokens_out"),
                             cost=res.get("estimated_cost_usd"),
                             cost_known=res.get("cost_known"),
                             subtotal=res.get("priced_cost_subtotal_usd"))
        # Verify the worker produced its OWN assignment BEFORE merging:
        # a worker that reports SUCCESS without producing fresh files in
        # its own private tree fails here (the sibling still merges; the
        # slice stays eligible for focused recovery).  Freshness is
        # measured against the dispatch-time snapshot of that private
        # tree, so pre-existing files never satisfy a worker and a
        # sibling's files are invisible by construction; the adapter's
        # ``output_files`` (an mtime scan of one tree) is
        # attribution-unsound and is not consulted.  Error results skip
        # the check: they already fail, and a second entry would
        # double-count one worker's failure in the merge.  A failed
        # worker merges nothing: its result is kept in ``attempts`` for
        # cost accounting but never reaches ``results``.
        # Adapters report the resumable handle under different keys
        # (session_id / session / transport_session_id): persist all of
        # them so resume restores the live session -- including for a
        # write-verification failure, whose slices stay eligible for
        # focused recovery.
        session_is_new = False
        if launched:
            try:
                for field in ("session_id", "session",
                              "transport_session_id"):
                    value = res.get(field)
                    if value:
                        if reg._workers[key].get(
                                "session_id") != str(value):
                            session_is_new = True
                        reg._workers[key]["session_id"] = str(value)
                        break
                if res.get("transport_session_id"):
                    if reg._workers[key].get(
                            "transport_session_id") != str(
                                res.get("transport_session_id")):
                        reg._workers[key]["transport_session_id"] = str(
                            res.get("transport_session_id"))
                        session_is_new = True
            except Exception:
                pass
        if res.get("status") != "ok":
            results[idx] = res
            failures[idx] = RuntimeError(str(res.get("error") or res.get("status") or "vendor error"))
            reg.record_failure(key, str(failures[idx]))
            if res.get("status") == "cancelled":
                reg._workers[key]["status"] = "cancelled"
            reg.detach_proc(key)
            _publish_live(force=session_is_new)
            return False
        missing = _verify_worker_writes(w, res, worker_roots[idx], baseline=baselines[idx])
        if missing:
            failures[idx] = RuntimeError(
                "worker did not write its assigned files: %s"
                % ", ".join(missing[:8]))
            reg.record_failure(
                key, "did not write its assigned files: %s"
                % ", ".join(missing[:8]))
            _publish_live(force=session_is_new)
            return False
        results[idx] = res
        reg._workers[key]["status"] = "ok"
        # The worker's tree is reaped with its result: drop the live Popen
        # so no dead registration survives to a later cancel (a reused pid
        # must never be re-signalled).
        try:
            reg.detach_proc(key)
        except Exception:
            pass
        _publish_live(force=session_is_new)
        return res.get("status") != "error"

    def _run_one(idx, w):
        key = "w%d" % idx
        target, transport, dsh_bin, force_dsh = worker_targets[idx]
        kw = dict(exec_kwargs)
        kw.pop("worker_sessions", None)
        # Cost-control plumbing never reaches the adapters: it is
        # connector-side only (popped here, like worker_sessions).
        cost_ledger = kw.pop("cost_ledger", None)
        cost_ceiling = kw.pop("cost_ceiling_usd", None)
        cost_budget = kw.pop("job_budget", None)
        kw.pop("initial_builder_estimates", None)
        worker_guard = kw.pop("mixed_live_guard", None)
        if worker_guard is None and cost_ceiling is not None:
            worker_guard = budget_mod.LiveCostGuard(limit=cost_ceiling)
        worker_usage = _worker_usage_observer(
            cfg, worker_guard, target, vendor=_mixed_worker_vendor(w))
        kw["label"] = "builder-%s" % (w.get("provider") or w.get("vendor") or idx)
        kw["cancel_check"] = _wrapped_cc
        kw["model_spec"] = target
        kw["dsh_bin"] = dsh_bin
        if force_dsh:
            kw["force_dsh"] = True
        if transport:
            kw["transport_name"] = transport
        restored = ((exec_kwargs.get("worker_sessions") or {}).get(key)
                    if isinstance(exec_kwargs.get("worker_sessions"), dict)
                    else None)
        if restored:
            kw["session_id"] = restored
        base_live = exec_kwargs.get("live_usage_cb")

        def live(event, parsed, _key=key, _base=base_live):
            tool = None
            for src in (parsed, event):
                if isinstance(src, dict):
                    tool = (src.get("tool") or src.get("tool_name")
                            or src.get("name"))
                    if tool:
                        break
            if tool:
                reg._workers[_key]["last_tool"] = str(tool)[:80]
            # Capture the live session/checkpoint handles from events (the
            # same key set _finish_one stamps post-return): a worker killed
            # mid-run still leaves a resumable session behind.
            new_session = False
            try:
                entry = reg._workers.get(_key)
                if isinstance(entry, dict):
                    for src in (parsed, event):
                        if not isinstance(src, dict):
                            continue
                        sid = (src.get("session_id") or src.get("session"))
                        if not sid:
                            # Raw adapter shape (dsh ``{"type": "session",
                            # "id": ...}``): accept ``id`` only for
                            # session-kind events -- ``id`` alone is too
                            # generic on any other event.
                            kind = str(src.get("kind") or src.get("type")
                                       or "").lower()
                            if kind in ("session", "session/start"):
                                sid = src.get("id")
                        if sid and not entry.get("session_id"):
                            entry["session_id"] = str(sid)
                            new_session = True
                        tsid = src.get("transport_session_id")
                        if tsid and entry.get(
                                "transport_session_id") != str(tsid):
                            entry["transport_session_id"] = str(tsid)
                            new_session = True
            except Exception:
                pass
            # A kill between the session event and the next throttled
            # persist would lose the only resumable handle: a newly
            # observed session bypasses the throttle immediately.
            _publish_live(force=new_session)
            if worker_usage is not None and worker_usage(event, parsed):
                reg._workers[_key]["budget_stopped"] = True
                _publish_live(force=True)
                return "budget"
            if _base is not None:
                return _base(event, parsed)
            return None

        kw["live_usage_cb"] = live

        def _record_vendor_proc(p, _key=key):
            # I.4: hand the live Popen back to the registry so cancel_all
            # can tree-kill it (mixed workers spawn inside this thread).
            # Cancel race: when detached cancel already wrote its intent
            # marker, do NOT register -- stop the just-spawned tree at
            # once so it cannot outlive the cancellation.
            try:
                try:
                    from . import jobs as _jobs_cancel_mod
                except Exception:
                    import jobs as _jobs_cancel_mod
                _intent_path = None
                if (isinstance(run, dict) and run.get("id")
                        and _jobs_cancel_mod is not None):
                    _jobs_dir = getattr(cfg, "jobs_dir", None)
                    if hasattr(cfg, "get"):
                        try:
                            _jobs_dir = cfg.get("jobs_dir", _jobs_dir)
                        except TypeError:
                            pass
                    if _jobs_dir:
                        _intent_path = Path(str(_jobs_dir)) / (
                            str(run["id"]) + ".status.json")
                if (_intent_path is not None
                        and _jobs_cancel_mod._cancel_intent_present(
                            _intent_path)):
                    try:
                        reg.attach_proc(_key, p)
                    except Exception:
                        pass
                    try:
                        reg.cancel_all()
                    except Exception:
                        try:
                            p.kill()
                        except Exception:
                            pass
                    return
            except Exception:
                pass
            if not reg.attach_proc(_key, p):
                return
            # Track EVERY vendor tree durably: public crewforeman_cancel
            # runs outside this process (the in-process registry never
            # fires), so the status record must name each vendor pid --
            # with start time, process group and job ownership -- for
            # the detached cancel path to verify before tree-killing.
            # The persist is synchronous: a kill between spawn and the
            # next throttled publish must still find the registration.
            try:
                entry = _typed_vendor_entry(p, run, _key)
                if entry is not None:
                    pids = run.get("vendor_pids")
                    if not isinstance(pids, list):
                        pids = []
                        run["vendor_pids"] = pids
                    if entry["pid"] not in [
                            (item.get("pid") if isinstance(item, dict)
                             else item) for item in pids]:
                        pids.append(entry)
                    _publish_live(force=True)
            except Exception:
                pass

        kw["proc_cb"] = _record_vendor_proc
        try:
            # Each worker writes ONLY its private tree: the shared
            # workspace is assembled afterwards from approved files.
            res = _execute_once(cfg, worker_roots[idx], _worker_task(
                _base_task(w, target), w), **kw)
        except Exception as exc:
            failures[idx] = exc
            reg.record_failure(key, exc)
            _publish_live()
            return
        _finish_one(idx, w, res)

    def _run_with_retry(idx, w):
        _run_one(idx, w)
        with retry_cost_lock:
            initial_outcomes[idx] = tuple(attempts[idx])
        if failures[idx] is None and results[idx] is not None and (
                results[idx].get("status") != "error"):
            return
        if (results[idx] or {}).get("stop_reason") == "budget":
            return
        # Per-worker retry: a sibling failure reruns ONLY this worker's
        # slices once instead of failing the whole builder silently.
        if bool(base_cc(*()) if base_cc else False):
            return
        if not w.get("slices"):
            return
        # A retry is another paid phase: it must never start after the
        # whole-job ceiling is reached by the attempts so far (failed
        # and retried attempts all count -- see the merge accounting).
        # Like the single-builder retry, the ceiling is checked first
        # and the retry is then reserved through cost admission.
        _ceiling = exec_kwargs.get("cost_ceiling_usd")
        _ledger = exec_kwargs.get("cost_ledger")
        _budget = exec_kwargs.get("job_budget")
        _radm = None
        # Every launched result is added once to attempts.
        spent, known = _running_cost([entry for tried in attempts for entry in tried])
        if _ceiling is not None:
            try:
                _over = (not known) or (
                    float(spent) >= float(_ceiling))
            except Exception:
                _over = True
            if _over:
                _why = ("retry refused: whole-job cost ceiling reached "
                        "before the retry (spent %s, ceiling %s)"
                        % (spent, _ceiling))
                failures[idx] = RuntimeError(_why)
                reg.record_failure("w%d" % idx, _why)
                _publish_live()
                return
        if _ledger is not None and _budget is not None:
            try:
                _wagents = max(1, int(w.get("agents") or 1))
            except (TypeError, ValueError):
                _wagents = 1
            try:
                _rsec = exec_kwargs.get("limit")
            except Exception:
                _rsec = None
            try:
                # R4A5 wave-2 F4: price the retry like every other
                # paid phase -- an explicit per-worker model wins
                # over the vendor default (the legacy helper
                # ignored it and under-reserved the retry).
                _rest = _worker_phase_estimate(
                    cfg, [priced_workers[idx]], _wagents, _rsec, "builder-retry")
                with retry_cost_lock:
                    initial_rows = [entry for rows in initial_outcomes.values() for entry in rows]
                    initial_spend, initial_known = _running_cost(initial_rows)
                    initial_estimates = exec_kwargs.get("initial_builder_estimates")
                    outstanding = [i for i in range(len(workers)) if i not in initial_outcomes]
                    pending_parts = [
                        initial_estimates[i] if initial_estimates and i < len(initial_estimates)
                        else _worker_phase_estimate(cfg, [priced_workers[i]], _wagents, _rsec, "builder")
                        for i in outstanding]
                    pending_known = all(part.get("cost_known") for part in pending_parts)
                    pending_cost = sum(part.get("cost_usd") or 0.0 for part in pending_parts)
                    bounded = (_ceiling is not None or getattr(cfg, "daily_limit_usd", None) is not None)
                    if bounded and (not initial_known or not pending_known):
                        _radm = {"error": "unfinished builder cost cannot be estimated"}
                    else:
                        _radm = _cost_admit(
                            run, cfg, _ledger, "builder-retry", _wagents,
                            _rsec, _budget, estimate=_rest,
                            builder_cost_floor=initial_spend + pending_cost)
            except Exception as exc:
                _radm = {"error": str(exc)}
            if isinstance(_radm, dict) and _radm.get("error"):
                _why = ("cost admission refused the retry: %s"
                        % _radm.get("error"))
                failures[idx] = RuntimeError(_why)
                reg.record_failure("w%d" % idx, _why)
                _publish_live()
                return
        # R4A5 REV1M (B6/B8): a retry must not rerun inside a vanished
        # tree.  When the worker's private checkout disappeared
        # mid-flight, reseed it fresh here -- mirroring the pre-start
        # revalidation above -- and record the loss, so the retry
        # deterministically executes in a valid tree instead of
        # failing again and raising out of resume.  A reseed failure
        # falls through to the legacy retry (today's behavior).
        try:
            _rr = worker_roots[idx] if idx < len(worker_roots) else None
            _gone = (not _rr or _is_reparse(_rr) or not _w2_os.path.isdir(str(_rr))
                     or not _w2_owner_ok(str(_rr), _w2_records.get("w%d" % idx, {}).get("owner_run_id")))
        except Exception:
            _gone = True
        retry_root = None
        try:
            retry_root = tempfile.mkdtemp(prefix="crewforeman-worker-w%d-" % idx)
            _copy_workspace_isolated(str(workspace), retry_root)
            baseline = _snapshot_worker_files(retry_root)
            _w2_write_owner(retry_root, _w2_run_id)
        except Exception as exc:
            if retry_root:
                shutil.rmtree(retry_root, ignore_errors=True)
            _settle_or_release_retry(
                run, _ledger, "builder-retry", _radm, None, _budget,
                operation_id=(_radm or {}).get("reservation", {}).get("id"))
            failures[idx] = exc
            reg.record_failure("w%d" % idx, exc)
            _publish_live()
            return
        if not _gone:
            retired_worker_roots.append(worker_roots[idx])
        else:
            with _w2_loss_lock:
                _w2_loss.append({"worker": "w%d" % idx, "reason":
                                 "private checkout vanished during execution; reseeded"})
                run["checkout_data_loss"] = list(_w2_loss)
        worker_roots[idx] = retry_root
        baselines[idx] = baseline
        _w2_records["w%d" % idx] = {"root": retry_root, "baseline": baseline, "owner_run_id": _w2_run_id}
        run["worker_checkouts"] = dict(_w2_records)
        _w2_reused.discard("w%d" % idx)
        _persist_mixed_live(run, cfg)
        failures[idx] = None
        results[idx] = None
        reg._workers["w%d" % idx]["status"] = "retrying"
        reg._workers["w%d" % idx]["failure"] = None
        _publish_live()
        attempt_count = len(attempts[idx])
        _run_one(idx, w)
        # The retry held a ledger reservation: settle it against the
        # retry execution, or release it when the retry never
        # finished.  A reservation must never leak.  _radm is the
        # admission taken just above (an error there returns early).
        try:
            _reservation = (_radm.get("reservation", {}).get("id")
                            if isinstance(_radm, dict) else None)
            retry_result = attempts[idx][-1] if len(attempts[idx]) > attempt_count else None
            with retry_cost_lock:
                settlement = _settle_or_release_retry(
                    run, _ledger, "builder-retry", _radm,
                    retry_result, _budget, operation_id=_reservation)
                if isinstance(settlement, dict) and settlement.get("actual") is not None:
                    settled_retry_costs[idx] = _as_cost(settlement["actual"])
        except Exception:
            pass

    # Per-worker isolation: each worker gets its OWN writable copy of the
    # workspace in a connector-owned unique temp root (never a
    # predictable sibling directory, never one shared tree, and never a
    # recursive delete of a pre-existing tree).  Dispatch-time baselines
    # are snapshotted per copy, so files the worker produces during the
    # run are fresh against them while pre-existing files (stale
    # checkouts, PLAN.json) never satisfy a worker -- and a sibling's
    # output is invisible by construction.  After the join, only each
    # worker's verified own-assignment files are copied back into the
    # shared workspace; anything else a worker produced (foreign
    # writes, symlink escapes) stays in its private tree and fails
    # verification instead of merging.  Any isolation failure refuses
    # the dispatch: workers never share one writable tree.
    try:
        _outside = _workspace_outside_link(str(workspace))
        if _outside is not None:
            raise MixedJobUnsplittable(
                "refused: workspace entry %r resolves outside the "
                "workspace (symlink escape): refusing to dispatch"
                % (_outside,))
        # R4a-5 W2-2 (R4A3 R3 #4, breaker-hardened): resume restores
        # the interrupted worker's private checkout instead of silently
        # reseeding it. Restored checkouts arrive on the run record
        # (``worker_checkouts``, wired from the resume args next to
        # ``worker_sessions``). A restored root is reused only while it
        # still exists, looks connector-owned (basename + sibling owner
        # marker bound to that root), carries a usable baseline, and is
        # not claimed by a concurrent resume; otherwise the worker gets
        # a fresh checkout and the loss is recorded explicitly in
        # run["checkout_data_loss"].
        import os as _w2_os
        import time as _w2_time
        import threading as _w2_threading
        import sys as _w2_sys

        _W2_OWNER_SUFFIX = ".crewforeman-owner"
        _W2_CLAIM_SUFFIX = ".resume-claim"
        _W2_CLAIM_TTL = 1800.0

        def _w2_write_owner(_root, _run_id):
            try:
                identity = os.stat(_root, follow_symlinks=False)
                with open(str(_root) + _W2_OWNER_SUFFIX, "w") as _fh:
                    _fh.write(json.dumps(
                        {"root": str(_root),
                         "identity": [identity.st_dev, identity.st_ino],
                         "run_id": str(_run_id or ""),
                         "created": _w2_time.time()}))
            except Exception:
                pass

        def _w2_owner_ok(_root, owner_run_id=None):
            try:
                if _is_reparse(_root):
                    return False
                shared = os.path.realpath(workspace)
                root = os.path.realpath(_root)
                common = os.path.commonpath([shared, root])
                if os.path.normcase(common) in (os.path.normcase(shared), os.path.normcase(root)):
                    return False
                identity = os.stat(_root, follow_symlinks=False)
                with open(str(_root) + _W2_OWNER_SUFFIX) as marker:
                    owner = json.load(marker)
                return (isinstance(owner, dict) and owner.get("root") == str(_root)
                        and owner.get("identity") == [identity.st_dev, identity.st_ino]
                        and (owner_run_id is None or owner.get("run_id") == owner_run_id))
            except Exception:
                return False

        def _w2_valid_restored(entry):
            if not isinstance(entry, dict):
                return None
            _root = entry.get("root")
            _base = entry.get("baseline")
            if not (isinstance(_root, str) and _root):
                return None
            if not isinstance(_base, dict):
                return None
            try:
                # Baselines persist through JSON, which turns snapshot
                # tuples into lists; normalize back so the restored
                # baseline compares equal to fresh snapshots (else
                # every pre-existing file looks foreign-written).
                _norm = {}
                for _rel, _sig in _base.items():
                    if isinstance(_sig, list):
                        _sig = tuple(_sig)
                    _norm[_rel] = _sig
                _base = _norm
            except Exception:
                return None
            try:
                # Roots persist as absolute connector-owned temp paths
                # (redacted to "~" at save time by store.save_run);
                # expanduser restores the absolute form on load.
                _root = _w2_os.path.expanduser(_root)
            except Exception:
                return None
            if not _root:
                return None
            try:
                if _is_reparse(_root):
                    return None
                if not _w2_os.path.isdir(_root):
                    return None
                if not _w2_os.path.basename(_root).startswith(
                        "crewforeman-worker-"):
                    return None
                if (_workspace_outside_link(_root)
                        or os.path.lexists(os.path.join(_root, ".git"))
                        and (not os.path.isdir(os.path.join(_root, ".git"))
                             or _is_reparse(os.path.join(_root, ".git")))):
                    return None
                if not _w2_owner_ok(_root, entry.get("owner_run_id")):
                    return None
            except Exception:
                return None
            return (_root, _base)

        def _w2_claim(_root, _run_id):
            claim_path = str(_root) + _W2_CLAIM_SUFFIX
            owner = {"run_id": str(_run_id or ""), "pid": os.getpid(),
                     "thread": _w2_threading.get_ident(), "ts": _w2_time.time()}
            return _w2_claim_takeover(claim_path, owner, _W2_CLAIM_TTL)

        def _w2_resync_pristine(_shared, _root):
            # Additive-only: copy shared files missing from the restore
            # (pristine files merged since the interrupt).  Never
            # overwrites worker bytes.  Returns the copied rel paths so
            # the caller can absorb them into the restored baseline
            # (they are pristine, not worker writes).
            _synced = []

            def _w2_warn_cap(_n):
                try:
                    print("crewforeman: resume resync hit the 5000-file "
                          "cap after %d files; remaining pristine files "
                          "were not copied" % (_n,), file=_w2_sys.stderr)
                except Exception:
                    pass

            try:
                if _w2_os.path.realpath(str(_shared)) == _w2_os.path.realpath(
                        str(_root)):
                    return _synced
            except Exception:
                return _synced
            _copied = 0
            try:
                for _dirpath, _dirnames, _filenames in _w2_os.walk(
                        str(_shared)):
                    _dirnames[:] = [_d for _d in _dirnames
                                    if _d.casefold() != ".git" and not _is_reparse(_w2_os.path.join(
                                        _dirpath, _d))]
                    for _fn in _filenames:
                        if _copied >= 5000:
                            _w2_warn_cap(_copied)
                            return _synced
                        _src = _w2_os.path.join(_dirpath, _fn)
                        try:
                            if _fn.casefold() == ".git" or _is_reparse(_src):
                                continue
                            if not _w2_os.path.isfile(_src):
                                continue
                            _rel = _w2_os.path.relpath(_src, str(_shared))
                            if not _copy_missing_pristine(_src, _root, _rel):
                                continue
                            _copied += 1
                            _synced.append(_rel.replace(_w2_os.path.sep, "/"))
                        except Exception:
                            continue
            except Exception:
                pass
            return _synced

        _w2_run_id = ""
        _w2_restored = {}
        _w2_unmapped = {}
        try:
            if isinstance(run, dict):
                _w2_run_id = str(run.get("id") or "")
                _src = run.get("worker_checkouts")
                if isinstance(_src, dict):
                    for _k, _v in _src.items():
                        _w2_restored.setdefault(str(_k), _v)
                _unm = run.get("_worker_checkouts_unmapped")
                if isinstance(_unm, dict):
                    for _k, _v in _unm.items():
                        _w2_unmapped.setdefault(str(_k), _v)
        except Exception:
            _w2_restored = {}
            _w2_unmapped = {}
        _w2_loss = []
        # R4A5 REV1M: mid-flight reseeds (see _run_with_retry) append
        # loss entries from worker threads; the lock keeps the
        # append + record-update + save sequence atomic so concurrent
        # reseeds cannot lose each other's entries.
        _w2_loss_lock = _threading.Lock()
        for _uk in sorted(_w2_unmapped):
            _w2_loss.append(
                {"worker": _uk,
                 "reason": ("recorded private checkout had no resumed "
                            "worker; not restored")})
        _w2_records = {}
        _w2_reused = set()
        worker_roots = []
        baselines = []
        for _idx, _w in enumerate(workers):
            _w2_key = "w%d" % _idx
            _w2_hit = _w2_valid_restored(_w2_restored.get(_w2_key))
            if _w2_hit is not None:
                _root, _w2_base = _w2_hit
                owner_run_id = _w2_restored[_w2_key].get("owner_run_id")
                if not _w2_claim(_root, _w2_run_id) or not _w2_owner_ok(_root, owner_run_id):
                    _w2_loss.append(
                        {"worker": _w2_key,
                         "reason": ("another resume holds this private "
                                    "checkout; reseeded fresh from the "
                                    "shared workspace")})
                else:
                    _reset_restored_git(_root)
                    _w2_synced = _w2_resync_pristine(workspace, _root)
                    if _w2_synced:
                        # Resynced pristine files are not worker writes:
                        # absorb them into the restored baseline so
                        # verification neither merges them as output nor
                        # flags them as foreign.
                        try:
                            _w2_snap_now = _snapshot_worker_files(_root)
                            for _rel in _w2_synced:
                                if _rel in _w2_snap_now:
                                    _w2_base[_rel] = _w2_snap_now[_rel]
                        except Exception:
                            pass
                    worker_roots.append(_root)
                    baselines.append(_w2_base)
                    _w2_records[_w2_key] = {"root": _root, "baseline": _w2_base,
                                            "owner_run_id": owner_run_id}
                    _w2_reused.add(_w2_key)
                    continue
            elif _w2_key in _w2_restored:
                _w2_loss.append(
                    {"worker": _w2_key,
                     "reason": ("recorded private checkout unavailable "
                                "or not connector-owned; reseeded fresh "
                                "from the shared workspace")})
            try:
                _root = tempfile.mkdtemp(
                    prefix="crewforeman-worker-w%d-" % _idx)
            except Exception as exc:
                raise MixedJobUnsplittable(
                    "refused: cannot create an isolated mixed worker "
                    "tree: %s" % exc)
            try:
                _copy_workspace_isolated(str(workspace), _root)
            except Exception as exc:
                try:
                    shutil.rmtree(_root, ignore_errors=True)
                except Exception:
                    pass
                raise MixedJobUnsplittable(
                    "refused: cannot isolate a mixed worker tree "
                    "(%s): %s" % (_root, exc))
            worker_roots.append(_root)
            _w2_fresh = _snapshot_worker_files(_root)
            baselines.append(_w2_fresh)
            _w2_write_owner(_root, _w2_run_id)
            try:
                _w2_records[_w2_key] = {
                    "root": _root,
                    "owner_run_id": _w2_run_id,
                    "baseline": json.loads(json.dumps(_w2_fresh,
                                                      default=str))}
            except Exception:
                _w2_records[_w2_key] = {"root": _root, "baseline": {}}
    except MixedJobUnsplittable:
        raise
    except Exception as exc:
        raise MixedJobUnsplittable(
            "refused: cannot isolate mixed worker trees: %s" % exc)

    # R4a-5 W2-2: re-validate restored roots immediately before workers
    # start (closes the validate-then-start TOCTOU window as far as
    # dispatch can), then durably persist each worker's private-checkout
    # record (root + dispatch baseline) BEFORE workers start, so an
    # interrupted dispatch still leaves restorable checkouts behind.
    try:
        for _w2_idx, _w2_w in enumerate(workers):
            _w2_key = "w%d" % _w2_idx
            if _w2_key not in _w2_reused:
                continue
            _w2_rec = _w2_records.get(_w2_key) or {}
            _w2_root = _w2_rec.get("root")
            try:
                _w2_gone = (not _w2_root
                            or _is_reparse(_w2_root)
                            or not _w2_os.path.isdir(str(_w2_root))
                            or not _w2_owner_ok(str(_w2_root), _w2_rec.get("owner_run_id")))
            except Exception:
                _w2_gone = True
            if not _w2_gone:
                continue
            try:
                _w2_new = tempfile.mkdtemp(
                    prefix="crewforeman-worker-w%d-" % _w2_idx)
                _copy_workspace_isolated(str(workspace), _w2_new)
                _w2_snap = _snapshot_worker_files(_w2_new)
                _w2_write_owner(_w2_new, _w2_run_id)
            except Exception as exc:
                raise MixedJobUnsplittable(
                    "refused: cannot isolate a mixed worker tree "
                    "(%s): %s" % (_w2_root, exc))
            worker_roots[_w2_idx] = _w2_new
            baselines[_w2_idx] = _w2_snap
            try:
                _w2_records[_w2_key] = {
                    "root": _w2_new,
                    "owner_run_id": _w2_run_id,
                    "baseline": json.loads(json.dumps(_w2_snap,
                                                      default=str))}
            except Exception:
                _w2_records[_w2_key] = {"root": _w2_new,
                                        "baseline": {}}
            _w2_reused.discard(_w2_key)
            _w2_loss.append(
                {"worker": _w2_key,
                 "reason": ("recorded private checkout vanished before "
                            "workers started; reseeded fresh from the "
                            "shared workspace")})
    except MixedJobUnsplittable:
        raise
    except Exception:
        pass
    try:
        if isinstance(run, dict):
            run["worker_checkouts"] = dict(_w2_records)
            if _w2_loss:
                run["checkout_data_loss"] = list(_w2_loss)
            try:
                run.pop("_worker_checkouts_unmapped", None)
            except Exception:
                pass
            try:
                save_run(run, cfg, ledger=False)
            except Exception:
                pass
    except Exception:
        pass

    threads = []
    for idx, w in enumerate(workers):
        t = _threading.Thread(target=_run_with_retry, args=(idx, w),
                              daemon=True)
        threads.append(t)
        t.start()
    for t in threads:
        t.join()

    # All worker trees are reaped at the join: prune dead registrations
    # from the durable record so a later cancel never re-verifies (or
    # re-signals) a pid the OS may have reused since.
    try:
        try:
            from . import jobs as _jobs_mod
        except Exception:
            import jobs as _jobs_mod
        _live_pids = []
        for _entry in run.get("vendor_pids") or []:
            try:
                _ok, _vpid, _vpgid = _jobs_mod._verify_vendor_entry(
                    _entry, run_id=run.get("id"))
            except Exception:
                _ok = False
            try:
                _alive = (platforms.pid_alive(
                    _entry.get("pid") if isinstance(_entry, dict)
                    else _entry))
            except Exception:
                _alive = False
            if _ok and _alive:
                _live_pids.append(_entry)
        run["vendor_pids"] = _live_pids
        _publish_live()
    except Exception:
        pass

    # Assemble the shared workspace from APPROVED files only: each
    # verified worker contributes its own-assignment fresh files from its
    # private tree.  Failed/unverified workers contribute nothing, and
    # foreign writes never leave the private tree.  An approved change
    # that cannot be fully applied fails its worker instead of merging
    # partially.  Each worker's private diff is recorded on the run for
    # the smoke script / review to compare against the merged outputs.
    # Separate resumes can hold different checkouts for one destination.
    # Serialize the backup/copy/rollback transaction across local jobs.
    merge_root = os.path.normcase(_realpath_str(workspace))
    merge_key = hashlib.sha256(os.fsencode(merge_root)).hexdigest()
    merge_lock = Path(_cfg_value(cfg, "state_dir") or tempfile.gettempdir())
    merge_lock = merge_lock / "crewforeman-merge-locks" / (merge_key + ".lock")
    worker_diffs = []
    for idx, w in enumerate(workers):
        if failures[idx] is not None or (results[idx] or {}).get("status") != "ok":
            continue
        try:
            own_fresh, _own = _worker_own_fresh(
                w, worker_roots[idx], baselines[idx])
        except Exception:
            own_fresh = []
        try:
            with platforms.file_lock(merge_lock, timeout=30.0):
                copied, failed = _merge_worker_files(
                    worker_roots[idx], own_fresh, workspace)
        except Exception as exc:
            failures[idx] = RuntimeError(
                "merge failed for worker w%d: %s" % (idx, exc))
            reg.record_failure("w%d" % idx, failures[idx])
            copied, failed = [], list(own_fresh)
        try:
            _complete = []
            for _dp, _dn, _fn in os.walk(worker_roots[idx]):
                _dn[:] = [d for d in _dn if not d.startswith(".")]
                for _f in _fn:
                    _complete.append(os.path.relpath(
                        os.path.join(_dp, _f),
                        worker_roots[idx]).replace(os.sep, "/"))
            _complete = sorted(_complete)
        except Exception:
            _complete = []
        try:
            worker_diffs.append({
                "worker": "w%d" % idx,
                "vendor": w.get("vendor"),
                "root": worker_roots[idx],
                "approved": list(own_fresh),
                "merged": list(copied),
                "merge_failed": list(failed),
                "complete": list(_complete),
            })
        except Exception:
            pass
        if failed:
            failures[idx] = RuntimeError(
                "merge failed for worker w%d: approved change(s) "
                "could not be applied: %s" % (idx, ", ".join(failed[:8])))
            reg.record_failure("w%d" % idx, failures[idx])
    try:
        run["worker_diffs"] = worker_diffs
    except Exception:
        pass
    try:
        _worker_usage = []
        for _idx, _w in enumerate(workers):
            _res = (results[_idx]
                    if _idx < len(results) else None)
            _rd = _res if isinstance(_res, dict) else {}
            try:
                _vendor = _mixed_worker_vendor(_w)
            except Exception:
                _vendor = None
            if not _vendor and isinstance(_w, dict):
                _vendor = _w.get("vendor") or _w.get("provider")
            _worker_usage.append({
                "worker": "w%d" % _idx,
                "vendor": _vendor,
                "tokens_in": _rd.get("tokens_in"),
                "tokens_out": _rd.get("tokens_out"),
                "cost_usd": _rd.get("estimated_cost_usd"),
                "cost_known": bool(_rd.get("cost_known")),
                "transport_session_id": _rd.get(
                    "transport_session_id"),
            })
        run["worker_usage"] = _worker_usage
    except Exception:
        pass
    # Private trees are connector-owned temp roots: remove them
    # best-effort now that the merge is judged (the diffs above, not
    # the trees, are the record).  A removal failure never fails the job.
    for _root in worker_roots + retired_worker_roots:
        try:
            shutil.rmtree(_root, ignore_errors=True)
        except Exception:
            pass
    merged = merge_vendor_results([r for r in results if isinstance(r, dict)])
    merged["previously_settled_cost_usd"] = sum(settled_retry_costs.values())
    # Earlier paid attempts still contribute usage after a successful retry.
    usage_rows = [result for group in attempts for result in group]
    for result in results:
        if _worker_started(result) and not any(result is row for row in usage_rows):
            usage_rows.append(result)
    merged.update(_sum_executions(usage_rows))
    merged["usage_executions"] = usage_rows
    if any(row.get("stop_reason") == "budget" for row in usage_rows):
        merged["stop_reason"] = "budget"
    merged["errors"] = []
    for idx, w in enumerate(workers):
        if failures[idx] is not None:
            real = (reg._workers.get("w%d" % idx) or {}).get("executed_vendor")
            merged["errors"].append({
                "vendor": real or w.get("vendor") or "unknown",
                "error": str(failures[idx])})
    failed = len(merged["errors"])
    if failed and failed >= len(workers):
        merged["status"] = "error"
        merged["error"] = "; ".join(str(item.get("error") or "worker failed")
                                    for item in merged["errors"])
    elif failed:
        # A sibling failure must NEVER report overall builder "ok": stay
        # "partial" so the rescue/focused-recovery path runs and resume
        # stays eligible for the unfinished slices.
        merged["status"] = "partial"
        merged["partial"] = True
    unfinished = []
    for idx, w in enumerate(workers):
        key = "w%d" % idx
        if failures[idx] is not None or (
                isinstance(results[idx], dict)
                and results[idx].get("status") == "error"):
            for s in w.get("slices") or []:
                name = (s.get("name") if isinstance(s, dict) else str(s))
                if name:
                    unfinished.append(name)
    merged["unfinished_slices"] = sorted(set(unfinished))
    for r in [results[idx] for idx in range(len(workers))
              if isinstance(results[idx], dict)]:
        if r.get("transport_session_id") and not merged.get(
                "transport_session_id"):
            merged["transport_session_id"] = r.get("transport_session_id")
    logs = []
    for r in results:
        if isinstance(r, dict):
            logs.extend(r.get("session_logs") or [])
    merged["session_logs"] = logs
    if not merged.get("answer") and merged.get("answers"):
        merged["answer"] = "\n\n".join(
            str(a.get("answer")) for a in merged["answers"] if a.get("answer"))
    merged["vendor_registry_status"] = reg.status()
    merged["worker_resume"] = reg.resume_args()
    merged["builder_probe_usage"] = dict(run.get("builder_probe_usage") or {})
    # I.3: a vendor that produced no real execution must never be reported
    # in usage_by_vendor / cost_by_vendor.
    merged["usage_by_vendor"] = {
        k: v for k, v in reg.usage_totals().items() if v.get("executed")}
    run["workers_status"] = reg.status()
    run["worker_resume"] = reg.resume_args()
    run["unfinished_slices"] = list(merged["unfinished_slices"])
    _checkpoint_assignments(run, cfg)
    usage_by_vendor = {}
    cost_by_vendor = {}
    for _k, tot in reg.usage_totals().items():
        if not tot.get("executed"):
            continue
        v = tot["vendor"]
        u = usage_by_vendor.setdefault(v, {
            "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0,
            "cost_known": True, "priced_cost_subtotal_usd": 0.0,
        })
        usage = tot["usage"]
        u["tokens_in"] += usage["tokens_in"]
        u["tokens_out"] += usage["tokens_out"]
        u["cost_known"] &= usage["cost_known"]
        subtotal, finite = budget_mod._sum_amounts(
            (u["priced_cost_subtotal_usd"], usage.get("priced_cost_subtotal_usd", 0)))
        u["cost_known"] &= finite
        u["priced_cost_subtotal_usd"] = round(subtotal, 6)
        u["cost_usd"] = u["priced_cost_subtotal_usd"] if u["cost_known"] else None
        cost_by_vendor[v] = u["cost_usd"]
    run["usage_by_vendor"] = usage_by_vendor
    run["cost_by_vendor"] = cost_by_vendor
    return merged


def run_harness(args, cfg, progress_cb=None, cancel_check=None):
    """Run one Harness task with optional independent review/revision rounds.

    Returns ``(text, run, path)`` exactly as in v3.0; the run record gains
    ``self_score``, ``review_rounds``, ``deliverable_files`` and the official
    ``quality_score`` from the connector-owned reviewer.

    ``cancel_check`` is polled by every child monitor and between phases, so a
    normal (non-task) MCP ``notifications/cancelled`` also stops the process.
    """
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        raise RuntimeError("prompt is required")
    # v3.14.2 crosscheck is validated before any paid call and before a run
    # record is created, so an out-of-range threshold cannot waste a job.
    try:
        cc = crosscheck_mod.normalise_config(args, cfg)
    except crosscheck_mod.CrosscheckConfigError as exc:
        raise RuntimeError("crosscheck: %s" % exc)
    if cc:
        args = dict(args)
        # A crosscheck job is one crew session plus focused fix rounds; live
        # scaling would launch an independent second build outside the crew
        # plan. Audit is the one reviewer, so the normal review path must run.
        if not args.get("_team_sizing"):
            args["subagents"] = cc["subagents"]
        args["live_scaling"] = False
        _cc_raw = args.get("independent_review")
        if _cc_raw is None or _bool_value(_cc_raw):
            args["independent_review"] = True
        if cc.get("audit_review"):
            try:
                current_rounds = int(args.get("quality_rounds")
                                     or cfg.get("quality_max_rounds", 3) or 3)
            except (TypeError, ValueError):
                current_rounds = 3
            args["quality_rounds"] = max(2, current_rounds)
    # The binary is operator configuration only; never accept it from a tool
    # argument, where an agent could point this at another executable.
    dsh = Path(os.path.expanduser(cfg.dsh_bin))
    run = new_run("harness", args, prompt, cfg)
    run["mode"] = "crosscheck" if cc else "standard"
    if args.get("_resume_from"):
        run["resumed_from"] = args.get("_resume_from")
    if cc:
        run["crosscheck_config"] = {
            key: value for key, value in cc.items() if key != "crew_sizes"
        }
    if run.get("work_id"):
        try:
            _work_store(cfg).bind_run(
                str(run["work_id"]), int(run.get("attempt_no") or 1),
                run["id"], pid=os.getpid())
        except Exception as exc:
            run["work_error"] = api.redact_secrets(str(exc))
    run["model"] = "harness default"
    # 3.15.1 A.2: accept the `workers` job field (mixed-team dispatch).
    # Jobs without `workers` behave exactly as today.
    _workers = parse_workers(args, cfg)
    if args.get("_original_workers"):
        run["original_workers"] = args["_original_workers"]
    if _workers:
        run["workers"] = [
            {"provider": w["provider"], "agents": w["agents"],
             "vendor": w["vendor"], "slices": w["slices"]} for w in _workers
        ]
    for name in ("attention_answer", "attention_option"):
        if args.get(name) is not None:
            run[name] = api.redact_secrets(str(args.get(name)))
    # Bug B (3.14.1): a per-job reviewer target must survive the needs_input
    # pause.  Without it, resume_deepseek cannot rebuild the candidate named in
    # the user's answer and the answer is replayed as another pause.
    for name in ("reviewer_model", "reviewer_provider"):
        value = args.get(name)
        if value in (None, "", []):
            value = getattr(cfg, name, None)
        if value not in (None, "", []):
            run[name] = str(value)
    run["stall_seconds"] = _stall_seconds(cfg)
    run["stall_max_seconds"] = _stall_max_seconds(cfg)
    run["stall_cap_hard_max_seconds"] = _stall_cap_hard_max(cfg)
    if not dsh.is_file() or not os.access(str(dsh), os.X_OK):
        run.update(status="error", error=(
            "DeepSeek Harness CLI not found or not executable at %s "
            "(set DSH_BIN or config dsh_bin)." % dsh), seconds=0)
        path = save_run(run, cfg)
        _finalize_work(run, cfg)
        raise RuntimeError("DeepSeek Harness CLI not found or not executable at %s "
                           "(set DSH_BIN or config dsh_bin).%s"
                           % (dsh, _saved_note(run, path)))
    try:
        workspace_path = authority.resolve_workspace(args, cfg)
    except authority.AuthorityError as exc:
        run.update(status="error", error=str(exc), seconds=0)
        path = save_run(run, cfg)
        _finalize_work(run, cfg)
        raise RuntimeError("%s%s" % (exc, _saved_note(run, path)))
    workspace = Path(workspace_path)
    workspace.mkdir(parents=True, exist_ok=True)
    run["workspace"] = str(workspace)
    run["pipeline"] = {
        "enabled": bool(cfg.get("pipeline_enabled", True)),
        "eligible": False, "slot": "base", "worktree": None,
        "canonical_workspace": str(workspace),
        "install": {"status": "n/a", "applied": [], "reason": None},
    }
    try:
        pipeline_mod = _feature_module("pipeline")
        declared_pipeline = bool(args.get("_pipeline") or args.get("write_set")
                                 or args.get("slice"))
        if pipeline_mod is not None and declared_pipeline:
            pipeline_info = pipeline_mod.prepare_args(cfg, args, run)
            if isinstance(pipeline_info, dict):
                run["pipeline"].update(pipeline_info)
        else:
            run["pipeline"].update({
                "eligible": False, "decided": True,
                "unavailable_reason": "no_declared_write_set",
                "install": {"status": "n/a", "applied": [], "reason": None},
            })
    except Exception as exc:
        run["pipeline"]["unavailable_reason"] = api.redact_secrets(str(exc))[:300]
    pipeline_lost = bool(args.get("_pipeline_lost")) or (
        bool(run["pipeline"].get("eligible"))
        and not run["pipeline"].get("worktree"))
    if pipeline_lost:
        run.update(
            status="error", stop_reason="pipeline_lost",
            error=("the pipeline worktree for this run is missing; refusing "
                   "to rebuild it in the canonical workspace"),
            status_detail="pipeline worktree missing; work is not installed")
        path = save_run(run, cfg)
        _finalize_work(run, cfg)
        raise RuntimeError(run["error"] + _saved_note(run, path))

    try:
        pipe = run.get("pipeline") or {}
        source = pipe.get("write_set_source")
        run["parallel"] = {
            "inferred_write_set": list(pipe.get("write_set") or [])
            if source in ("inferred", "plan") else [],
            "confidence": pipe.get("write_set_confidence"),
            "mode": "parallel" if pipe.get("eligible") else "serial",
            "reason": ("disjoint_confident" if pipe.get("eligible")
                       else (pipe.get("unavailable_reason") or "not_pipeline")),
            "conflicts": [],
            "resolution": None,
        }
    except Exception:
        pass

    # R1: resolve and validate the builder target before the first paid call.
    # The default target is exactly (dsh_provider, dsh_model), so an empty
    # configuration keeps the 3.11.0 argv byte-identical.
    builder_target = None
    slice_models = {}
    model_candidates = {}
    model_plan_section = None
    model_plan_requested = bool(args.get("slice_models")
                                or args.get("model_candidates")
                                or cfg.get("slice_models"))
    try:
        explicit_target = bool(args.get("builder_provider")
                               or args.get("builder_model"))
        run["prior_builder_vendors"] = list(args.get("_prior_builder_vendors") or [])
        run["prior_builder_unknown"] = bool(args.get("_prior_builder_unknown"))
        saved_target = args.get("_saved_builder_model")
        if saved_target and not explicit_target:
            builder_target = model_policy.ModelTarget(
                provider=str(saved_target.get("provider") or ""),
                model=str(saved_target.get("model") or ""),
                vendor=str(saved_target.get("vendor") or ""),
                base_url=str(saved_target.get("base_url") or ""),
                api=str(saved_target.get("api") or ""),
                api_key_env=str(saved_target.get("api_key_env")
                                or "DEEPSEEK_API_KEY"),
                source=str(saved_target.get("source") or "config"))
        elif len(_workers) == 1 and not explicit_target and not args.get("_mixed_slices"):
            builder_target, _, _, _ = _mixed_worker_target(cfg, _workers[0])
        else:
            builder_target = _resolve_target(
                cfg, args.get("builder_provider") or "",
                args.get("builder_model") or "",
                source="job" if explicit_target else "config")
        if saved_target and explicit_target:
            if (str(saved_target.get("provider") or "")
                    != builder_target.provider
                    or str(saved_target.get("model") or "")
                    != builder_target.model):
                raise model_policy.BuilderModelError(
                    "builder_model_changed_on_resume",
                    "the resumed job's builder target differs from the "
                    "recorded target")
        raw_slices = args.get("slice_models")
        if raw_slices is None:
            raw_slices = cfg.get("slice_models") or {}
        slice_models, slice_errors = model_policy.validate_slice_models(
            cfg, raw_slices)
        raw_candidates = args.get("model_candidates") or {}
        model_candidates, candidate_errors = (
            model_policy.validate_model_candidates(cfg, raw_candidates))
        errors = list(slice_errors) + list(candidate_errors)
        if errors:
            raise model_policy.BuilderModelError(
                errors[0].get("code") or "builder_model_invalid",
                str(errors[0].get("message") or "invalid model plan"))
        if model_candidates and args.get("job_max_cost_usd") is None:
            run["model_plan_budget_warning"] = "no_whole_job_ceiling"
        parent_entry = {
            "role": "builder", "slice": None,
            "provider": builder_target.provider,
            "model": builder_target.model, "vendor": builder_target.vendor,
            "source": builder_target.source, "verified": False,
        }
        run["builder_model"] = builder_target.as_dict()
        run["builder_models"] = [parent_entry]
        for name in sorted(slice_models):
            entry = slice_models[name]
            target = model_policy.resolve_target(
                cfg, entry.get("provider", ""), entry.get("model", ""),
                source="plan")
            run["builder_models"].append({
                "role": "slice", "slice": name,
                "provider": target.provider, "model": target.model,
                "vendor": target.vendor, "source": "plan",
                "verified": False,
            })
        for name in sorted(model_candidates):
            for index, entry in enumerate(model_candidates[name]):
                target = _resolve_target(
                    cfg, entry.get("provider", ""), entry.get("model", ""),
                    source="plan")
                run["builder_models"].append({
                    "role": "competitor", "slice": name,
                    "provider": target.provider, "model": target.model,
                    "vendor": target.vendor, "source": "plan",
                    "verified": False,
                })
        backup_model = str(cfg.get("backup_builder_model") or "").strip()
        if backup_model:
            backup_provider = str(cfg.get("backup_builder_provider") or "")
            try:
                backup_target = _resolve_target(
                    cfg, backup_provider, backup_model, source="backup")
                run["builder_models"].append({
                    "role": "backup", "slice": None,
                    "provider": backup_target.provider,
                    "model": backup_target.model,
                    "vendor": backup_target.vendor, "source": "backup",
                    "verified": False,
                })
            except model_policy.BuilderModelError as exc:
                run["backup_builder_model_error"] = exc.message
        run["builder_models"] = run["builder_models"][:8]
        if model_plan_requested:
            model_plan_section = model_policy.build_model_plan_section(
                builder_target, slice_models, model_candidates)
            run["model_plan"] = {
                "version": 1,
                "status": "pending",
                "parent": {"provider": builder_target.provider,
                           "model": builder_target.model},
                "midflight_kill": False,
                "slices": [
                    {"slice": name,
                     "provider": slice_models[name]["provider"],
                     "model": slice_models[name]["model"]}
                    for name in sorted(slice_models)
                ],
                "enforcement": str(cfg.get("model_plan_enforcement")
                                   or "warn"),
            }
            if (model_candidates and args.get("job_max_cost_usd") is None):
                run["model_plan"]["budget_warning"] = "no_whole_job_ceiling"
    except AttributeError:
        # A very old/partial config namespace: keep the default path working.
        builder_target = None
    except model_policy.BuilderModelError as exc:
        run.update(status="error", error="%s: %s" % (exc.code, exc.message),
                   status_detail=exc.message, seconds=0)
        path = save_run(run, cfg)
        _finalize_work(run, cfg)
        raise RuntimeError(run["error"] + _saved_note(run, path))

    # Brief P: `-contributor` Muse models may share prompts with Meta
    # (privacy).  They run only with explicit per-job or config opt-in
    # (``muse_contributor_ok: true``); otherwise the job is refused before
    # any paid call with a clear message.  The default stays false.
    if builder_target is not None:
        try:
            _refuse_contributor_without_optin(cfg, args, builder_target)
        except model_policy.BuilderModelError as exc:
            run.update(status="error", error="%s: %s" % (exc.code, exc.message),
                       status_detail=exc.message, seconds=0)
            path = save_run(run, cfg)
            _finalize_work(run, cfg)
            raise RuntimeError(run["error"] + _saved_note(run, path))

    # Section P: resolve `-contributor` consent ONCE per job — the job
    # value wins when present, else config (default false) — and thread it
    # to EVERY Muse execution (builder, crews, reviewer, finisher,
    # rescue, revision, probes).  The worker still refuses without
    # consent; this only carries the job's answer down so a per-job
    # opt-in is honoured and a per-job opt-out is enforced on every
    # target, not just the builder.
    job_contributor_ok = _contributor_ok(cfg, args)
    # Persist the resolved per-job decision on the run record so resume
    # restores the exact decision instead of re-deriving it from config
    # (a job-level opt-out must survive a permissive config).
    try:
        if isinstance(run, dict):
            run["muse_contributor_ok"] = bool(job_contributor_ok)
    except Exception:
        pass

    # P2-1: one authority envelope authorizes every phase of this job. A direct
    # grant is opened only here; resume/rescue/reviewer/revision phases inherit
    # it as a continuation. The reviewer is read-only unless an operator
    # override was recorded, so a builder can never widen it.
    try:
        if args.get("_authority_envelope") is not None:
            # A resume passes the revalidated envelope explicitly. It is always
            # a continuation, never a fresh direct grant.
            envelope = authority.AuthorityEnvelope.from_dict(
                args.get("_authority_envelope"))
            envelope = envelope.continuation("run_harness-resume", cfg)
            envelope, resume_drift = envelope.revalidate(
                cfg, workspace=str(workspace))
            run["policy_drift"] = resume_drift
        elif args.get("_resume_from"):
            raise authority.InvalidAuthority(
                "resume is missing its authority envelope; refusing to start")
        else:
            envelope = authority.direct(args, cfg)
    except authority.AuthorityError as exc:
        run.update(status="error", error=str(exc), seconds=0)
        path = save_run(run, cfg)
        _finalize_work(run, cfg)
        raise RuntimeError("%s%s" % (exc, _saved_note(run, path)))
    run["authority"] = envelope.to_dict()
    run["authority_version"] = authority.AUTHORITY_VERSION
    # Make the effective whole-job deadline legible in the run record.  An
    # explicit 0 means unlimited; recording it as null would hide the caller's
    # intent and made the 7200 s fallback incident hard to diagnose.
    run["job_max_seconds"] = envelope.job_max_seconds
    run["job_max_seconds_display"] = _job_seconds_display(
        envelope.job_max_seconds)
    run["policy_digest"] = envelope.policy_digest
    run["reviewer_policy_source"] = (
        "reviewer_override" if envelope.reviewer_override else "forced_read_only")
    builder_args = dict(args)
    builder_args["sandbox"] = envelope.sandbox
    builder_policy = safety.resolve(builder_args, cfg, reviewer=False)
    # The reviewer is a continuation too: a danger direct grant is downgraded,
    # and reviewer_policy_for can only ever return read-only unless the
    # operator recorded a writing override (workspace-write at most).
    reviewer_env = envelope.continuation("reviewer", cfg)
    run.setdefault("phase_authority", {})["reviewer"] = reviewer_env.to_dict()
    reviewer_policy = safety.resolve(
        {"sandbox": authority.reviewer_policy_for(reviewer_env, cfg),
         "approval": "ask"}, cfg, reviewer=True)
    # All post-builder writing phases derive their policy from a continuation.
    # Recording them up front makes the authority trail auditable even when a
    # phase is never reached.
    rescue_policy, _rescue_env = _phase_policy(
        envelope, cfg, "rescue", run)
    scaling_policy, _scaling_env = _phase_policy(
        envelope, cfg, "live-scaling", run)
    revision_policy, _revision_env = _phase_policy(
        envelope, cfg, "revision", run)
    try:
        auto_env = envelope.continuation("auto-skill", cfg).narrow(
            sandbox="read-only")
        run.setdefault("phase_authority", {})["auto-skill"] = auto_env.to_dict()
    except authority.AuthorityError:
        pass
    run["builder_sandbox"] = builder_policy
    run["reviewer_sandbox"] = reviewer_policy
    run["reviewer_override"] = bool(envelope.reviewer_override)
    run["health_gate"] = bool(getattr(cfg, "health_gate", True))

    # P2-2: a component that failed three times in a row is quarantined until
    # an operator clears it. Completed runs are unaffected and remain readable.
    health_board = health.HealthBoard(cfg.state_dir)
    # Brief P: the builder quarantine is PER VENDOR/worker — a DeepSeek
    # no_balance quarantine must not block Muse jobs (and vice versa).
    builder_component = _builder_component(cfg, builder_target)
    run["builder_component"] = builder_component
    if bool(getattr(cfg, "health_gate", True)):
        blocked = health_board.quarantine_block(builder_component)
        if blocked:
            run.update(status="error", error=blocked, seconds=0,
                       health_quarantined=True)
            _emit_run_event(run, cfg, "progress",
                            health.structured_attention(
                                builder_component, health_board.snapshot().get(
                                    "components", {}).get(builder_component),
                                run_id=run["id"]))
            path = save_run(run, cfg)
            _finalize_work(run, cfg)
            raise RuntimeError(blocked + _saved_note(run, path))
    run["transport"] = (args.get("transport") or cfg.get("dsh_transport") or "headless")
    run["add_dirs"] = list(args.get("add_dirs") or cfg.get("add_dirs") or [])

    explicit = args.get("subagents") if "subagents" in args else None
    # Any positive explicit count is accepted; only malformed values are
    # rejected, before the first paid process is launched.
    requested_agents = None
    if explicit is not None:
        if isinstance(explicit, bool):
            requested_agents = None
        else:
            try:
                if isinstance(explicit, float) and not float(explicit).is_integer():
                    requested_agents = None
                else:
                    requested_agents = int(explicit)
            except (TypeError, ValueError):
                requested_agents = None
        if requested_agents is None or requested_agents < 0:
            run.update(status="error", seconds=0,
                       error="subagents must be a non-negative integer")
            path = save_run(run, cfg)
            _finalize_work(run, cfg)
            raise RuntimeError("subagents must be a non-negative integer%s"
                               % _saved_note(run, path))
    # History is a best-effort input: a missing/unreadable run folder must not
    # stop a new run, it just means no history-based nudge.
    try:
        history_runs = load_runs(cfg)
    except Exception:
        history_runs = []
    # Best-effort retry hook for clusters whose next_attempt_at has passed. It
    # never starts a brand-new build for this run and never raises.
    pending_changes = []
    if (getattr(cfg, "auto_skills", "off") != "off"
            and not args.get("_resume_from")):
        pending_changes = _process_pending_skills(
            cfg, trace=None, limit=1, cancel_check=cancel_check,
            envelope=envelope)
        run["_skill_pending_changes"] = list(pending_changes)
    # Section O: size waves from the actual worker's OWN agent limit (never
    # capping Muse, MiMo or Codex at dsh's 8).  For Muse builders, run the
    # real sub-agent limit probe automatically before the job.
    task_vendor = _prompt_vendor_for_target(cfg, builder_target)
    worker_label = None if task_vendor == "dsh" else task_vendor
    preliminary = choose_agents(prompt, args.get("files"), explicit,
                                soft_cap=cfg.subagent_soft_cap,
                                default_subagents=cfg.default_subagents,
                                concurrency=concurrency.FALLBACK_CONCURRENCY,
                                runs=history_runs)
    if int(preliminary.get("subagents") or 0) == 0 and task_vendor == "dsh":
        detected = _detect_worker_concurrency(
            cfg, builder_target, run=run, workspace=workspace,
            cancel_check=cancel_check, allow_probe=False)
        child_concurrency = int(detected.get("limit") or concurrency.FALLBACK_CONCURRENCY)
        choice = preliminary
    else:
        detected = _detect_worker_concurrency(
            cfg, builder_target, run=run, workspace=workspace,
            cancel_check=cancel_check,
            allow_probe=(_optional_paid_setup_allowed(run, cfg)
                         and not _reuse_prior_builder(args)
                         and (task_vendor == "muse"
                              or int(preliminary.get("subagents") or 0) > 0)))
        child_concurrency = int(detected.get("limit") or concurrency.FALLBACK_CONCURRENCY)
        choice = choose_agents(prompt, args.get("files"), explicit,
                               soft_cap=cfg.subagent_soft_cap,
                               default_subagents=cfg.default_subagents,
                               concurrency=child_concurrency,
                               runs=history_runs,
                               worker=worker_label,
                               limit_source=detected.get("source") or "fallback")
    if args.get("_team_sizing"):
        from . import team_sizing
        plan = dict(args["_team_sizing"], **team_sizing.snapshot(cfg, run))
        limits = {task_vendor: child_concurrency}
        for worker in _workers:
            vendor = worker["vendor"]
            if vendor not in limits:
                info = _detect_worker_concurrency(
                    cfg, builder_target, run=run, workspace=workspace,
                    vendor_override=vendor, allow_probe=False)
                limits[vendor] = int(info["limit"])
        try:
            team_sizing.allocate(plan, _workers, limits, task_vendor, cc)
        except ValueError as exc:
            run.update(status="error", seconds=0, error=str(exc))
            save_run(run, cfg)
            _finalize_work(run, cfg)
            raise RuntimeError(str(exc)) from exc
        run["team_sizing"] = plan
        child_concurrency = max(1, plan["concurrency"])
        args = dict(args, subagents=plan["chosen"])
        if _workers:
            run["workers"] = _workers
            args["workers"] = _workers
        if cc:
            cc = crosscheck_mod.normalise_config(args, cfg)
            run["crosscheck_config"] = {
                key: value for key, value in cc.items() if key != "crew_sizes"}
        choice = choose_agents(prompt, args.get("files"), plan["chosen"],
                               concurrency=child_concurrency, worker=worker_label,
                               limit_source=detected.get("source"))
        reason = ("Capacity-based first wave uses %d simultaneous slots "
                  "from %d available host slots, subject to worker limits."
                  % (plan["concurrency"], plan["slots"]))
        choice.update(reason=reason, agent_choice_reason=reason, complexity="automatic")
    run["concurrency"] = child_concurrency
    run["concurrency_source"] = detected.get("source") or "fallback"
    run["concurrency_detected"] = detected
    run["concurrency_worker"] = task_vendor
    run["subagents"] = choice["subagents"]
    run["subagent_reason"] = choice["reason"]
    run["subagent_signals"] = choice["signals"]
    run["subagent_waves"] = choice.get("waves")
    run["agent_choice_reason"] = choice.get("agent_choice_reason") or choice["reason"]
    run["task_type"] = choice.get("task_type")
    if explicit is not None and requested_agents is not None:
        run["requested_subagents"] = requested_agents
    run["subagent_source"] = "explicit" if explicit is not None else "automatic"
    run["size_estimate"] = choice.get("size")
    run["agent_choice"] = {
        "task_type": choice.get("task_type"),
        "size": choice.get("size"),
        "start_subagents": choice.get("start_subagents"),
        "chosen_subagents": choice.get("subagents"),
        "waves": choice.get("waves"),
        "explicit": explicit is not None,
    }
    run["agent_history"] = choice.get("history")
    run["agent_escalations"] = []
    run["lessons_added"] = []

    quality = args.get("quality")
    if quality is None:
        quality = quality_default(choice["subagents"], cfg)
    quality = bool(quality)
    run["quality_used"] = quality

    raw_independent = args.get("independent_review")
    if raw_independent is None:
        independent = bool(quality and choice["subagents"] > 0 and cfg.independent_review)
    else:
        independent = _bool_value(raw_independent)
    run["independent_review"] = independent
    if raw_independent is not None and not _bool_value(raw_independent):
        # Caller explicitly declined the review.  Keep the decline distinct
        # from a derived disabled so resume/final status can honour it.
        run["independent_review_declined"] = True

    if quality or independent:
        if "quality_rounds" in args and args.get("quality_rounds") is not None:
            rounds_value = args.get("quality_rounds")
        else:
            rounds_value = cfg.quality_max_rounds
        rounds = max(1, int(rounds_value))
    else:
        rounds = 0
    run["quality_rounds"] = rounds
    run["quality_target"] = DEFAULT_QUALITY_TARGET

    # Durable skeleton BEFORE the first DSH process. A SIGKILL after this point
    # leaves a discoverable run record; the checkpoint metadata carries the job
    # spec as a second copy so resume also works if the log dir was unwritable.
    run["status"] = "running"
    run["phase"] = "preparing"
    run["max_explicit_subagents"] = max(
        _effective_max_explicit(cfg), run.get("requested_subagents") or 0)
    _persist(run, cfg, "preparing")

    # Durable per-phase manifest. It is best-effort: a state_dir permission
    # problem must not stop the run, it only means resume is unavailable.
    checkpoint = None
    if cfg.get("checkpoint", True):
        try:
            plan = ["builder"] + (["gate"] if independent else [])
            for index in range(1, rounds + 1):
                plan.extend(["review-%d" % index, "revision-%d" % index])
            checkpoint = checkpoints.Checkpoint(
                Path(cfg.state_dir) / "checkpoints", run["id"])
            if checkpoint.load() is None:
                checkpoint.create(plan, metadata={
                    "task_type": run.get("task_type"),
                    "subagents": run.get("subagents"),
                    "workspace": str(workspace),
                    "resumed_from": args.get("_resume_from"),
                    "independent_review_declined": run.get("independent_review_declined"),
                    "authority": run.get("authority"),
                    "authority_version": run.get("authority_version"),
                    "spec": _job_spec_for_checkpoint(run, args, workspace),
                })
            run["checkpoint_path"] = str(checkpoint.path)
        except Exception as exc:
            run["checkpoint_error"] = str(exc)
            checkpoint = None

    skill_key = None
    requested_skill = (args.get("skill") or "").strip().lower()
    off_mode = getattr(cfg, "auto_skills", "off") == "off"
    explicit_none = requested_skill in ("none", "off", "no")
    if requested_skill and not explicit_none:
        from .skills import normalise_skill_name
        if off_mode:
            skill_key = normalise_skill_name(requested_skill)
        else:
            try:
                skill_key = normalise_skill_name(requested_skill, cfg=cfg)
            except TypeError:  # facade predating the cfg-aware signature
                skill_key = normalise_skill_name(requested_skill)
            if skill_key:
                run["skill_match"] = {
                    "key": skill_key, "title": None, "task_type": None,
                    "confidence": 1.0, "score": 0.0, "second": 0.0,
                    "margin": 0.0, "keywords": [], "aliases": [],
                    "title_tokens": [], "status": "matched",
                    "reason": "explicit", "unmatched": False,
                    "approved": True, "mode": "explicit",
                    "threshold": 1.0, "candidates": [skill_key],
                }
        if not skill_key:
            raise RuntimeError("Unknown skill %r" % requested_skill)
    elif off_mode:
        skill_key = detect_skill_legacy(prompt)
    else:
        if explicit_none:
            match = {
                "key": None, "title": None, "task_type": None,
                "confidence": 0.0, "score": 0.0, "second": 0.0,
                "margin": 0.0, "keywords": [], "aliases": [],
                "title_tokens": [], "status": "disabled",
                "reason": "disabled", "unmatched": True,
                "approved": False, "mode": "disabled",
                "threshold": 0.0, "candidates": [],
            }
        else:
            match = detect_skill_match(prompt, cfg=cfg) or {}
        run["skill_match"] = match
        if not match.get("unmatched") and match.get("approved", True):
            skill_key = match.get("key")
    skill = load_skill(skill_key, cfg, prompt=prompt) if skill_key else None
    run["skill"] = skill_key

    # One bounded provider health probe before a visual run.  It prevents the
    # observed 175 s per-child Chrome rabbit hole: builders either get the exact
    # binary/flags or are told to ship source and report the limitation.
    render_probe = None
    if (getattr(cfg, "render_probe", False)
            and render.is_visual(choice.get("task_type"), skill_key)):
        try:
            render_probe = render.probe(cfg, workspace)
        except Exception as exc:
            render_probe = {
                "available": False, "probed": True, "binary": None,
                "version": None, "seconds": 0.0, "attempts": 0,
                "reason": "probe error: %s" % exc,
            }
        run["render_probe"] = render_probe
    render_hint = render.hint(render_probe) if render_probe else None

    from . import builder_practices
    practices = builder_practices.record(
        choice.get("task_type"),
        enabled=bool(args.get("builder_practices",
                              getattr(cfg, "builder_practices", True))))
    run["builder_practices"] = practices

    project_map_hint = _project_map_hint(
        workspace, getattr(cfg, "state_dir", None), run)
    plan_mode = _plan_mode(cfg)
    plan_path = _plan_path(cfg)
    plan_block = _plan_block(plan_path) if plan_mode != "off" else None
    failure_note, failure_details = _failure_note_for(
        choice.get("task_type"), cfg)
    if failure_details:
        run["failure_notes"] = failure_details
    crosscheck_extra = None
    crosscheck_crew_target = None
    # Bound for the per-worker prompt closure below: with crosscheck off
    # these stay empty (no vendor contract) instead of raising NameError
    # inside _mixed_prompt_builder -- which the caller silently swallowed
    # by falling back to the shared dsh-only task for EVERY worker.
    planned = {"parts": []}
    planned_parts = []
    pair_map = {}
    if cc:
        # 3.15: the checker crew is a different vendor than the builder (W6).
        # Selection happens before any paid execution; the crew session and
        # its fix rounds below run on the selected target.
        crosscheck_crew_target = _select_crosscheck_crew(
            run, cfg, args, builder_target)
        if (crosscheck_crew_target is not None and not _reuse_prior_builder(args)
                and _prompt_vendor_for_target(
                    cfg, crosscheck_crew_target) == "muse"):
            _ensure_muse_probe(run, cfg, cancel_check=cancel_check)
        try:
            planned = {"parts": []}
            planned_parts = []
            pair_map = {}
            planned = crosscheck_mod.plan_parts(workspace, cfg)
            planned_parts = planned.get("parts") or []
            crew_ids = crosscheck_mod.crews_for(
                max(2, len(planned_parts) or 2), cc)
            pair_map = crosscheck_mod.pairing(
                planned_parts, crew_ids, 1) if planned_parts else {}
            crosscheck_extra = crosscheck_mod.build_contract(
                cc, planned, pair_map, prompt)
            run["crosscheck_plan"] = {
                "status": planned.get("status"),
                "parts": len(planned_parts),
                "errors": list(planned.get("errors") or []),
                "sha256": planned.get("sha256"),
            }
        except Exception as exc:
            run["crosscheck_plan"] = {
                "status": "error",
                "errors": [api.redact_secrets(str(exc))[:300]],
            }
            crosscheck_extra = crosscheck_mod.build_contract(
                cc, {"parts": []}, {}, prompt)
    # Standalone builder prompt: resolve the vendor from the effective
    # builder target so a MiMo builder gets the native actor/task
    # instructions instead of Harness-only wording (brief B/I).
    task_vendor = _prompt_vendor_for_target(cfg, builder_target)
    task = build_harness_task(prompt, choice["subagents"], choice["reason"], skill,
                              quality=quality, quality_rounds=rounds,
                              concurrency=child_concurrency,
                              independent_review=independent,
                              render_hint=render_hint,
                              task_type=choice.get("task_type"),
                              builder_practices=practices["enabled"],
                              project_map_hint=project_map_hint,
                              plan_block=plan_block,
                              failure_note=failure_note or None,
                              extra_sections=([crosscheck_extra]
                                              if crosscheck_extra else None),
                              crosscheck=bool(cc), vendor=task_vendor)
    if model_plan_section:
        task = task.rstrip() + "\n\n" + model_plan_section

    def _mixed_prompt_builder(worker, vendor, agents, per_limit):
        """Per-worker prompt for mixed dispatch (brief R4a item 3).

        Rebuilds the team prompt with THIS worker's agent count and vendor
        instructions (MiMo-native actor/task for MiMo) on the same context
        the standalone task above was built from.  The crosscheck
        contract is vendor-local: only this worker's parts, pairings and
        evidence file travel in its prompt, never another vendor's.
        """
        # Each worker's prompt is built with ITS vendor's native
        # instructions (MiMo actor/task, Muse delegation, dsh
        # workflow/parallel); a Muse worker must never receive the
        # dsh-only wording (brief L / R4A3 item 14).
        worker_vendor = {"mimo": "mimo", "xiaomi": "mimo",
                         "muse": "muse", "meta": "muse",
                         "codex": "codex", "openai": "codex"}.get(
                             str(vendor or "").lower(), "dsh")
        worker_source = None
        try:
            worker_concurrency = int(per_limit or 0)
        except (TypeError, ValueError):
            worker_concurrency = 0
        if worker_concurrency <= 0:
            det = _detect_worker_concurrency(
                cfg, run=run, workspace=workspace,
                cancel_check=cancel_check,
                allow_probe=(worker_vendor == "muse"),
                vendor_override=worker_vendor)
            worker_concurrency = int(
                det.get("limit") or concurrency.FALLBACK_CONCURRENCY)
            worker_source = det.get("source") or "default"
        else:
            vkey = {"mimo": "mimo", "muse": "muse",
                    "codex": "codex"}.get(worker_vendor, "deepseek")
            worker_source = (
                (run.get("vendor_limit_sources") or {}).get(vkey)
                or ("probe" if worker_vendor == "muse"
                    and isinstance(run.get("muse_concurrency_probe"), dict)
                    and run["muse_concurrency_probe"].get("probe_ok")
                    else "config"))
        worker_choice = choose_agents(
            prompt, args.get("files"), agents,
            soft_cap=cfg.subagent_soft_cap,
            default_subagents=cfg.default_subagents,
            concurrency=worker_concurrency,
            runs=history_runs,
            worker=(None if worker_vendor == "dsh" else worker_vendor),
            limit_source=worker_source)
        worker_extra = _crosscheck_worker_contract(
            cc, planned, pair_map, prompt, planned_parts, worker, vendor,
            crosscheck_extra)
        rebuilt = build_harness_task(
            prompt, agents, worker_choice["reason"], skill,
            quality=quality, quality_rounds=rounds,
            concurrency=worker_concurrency,
            independent_review=independent,
            render_hint=render_hint,
            task_type=choice.get("task_type"),
            builder_practices=practices["enabled"],
            project_map_hint=project_map_hint,
            plan_block=plan_block,
            failure_note=failure_note or None,
            extra_sections=([worker_extra]
                            if worker_extra else None),
            crosscheck=bool(cc), vendor=worker_vendor)
        if model_plan_section:
            rebuilt = rebuilt.rstrip() + "\n\n" + model_plan_section
        return rebuilt
    # The audit copy of the builder task must not duplicate the private map
    # body into the run record; the state directory owns that body.
    audit_task = task
    if project_map_hint:
        audit_task = task.replace(
            str(project_map_hint).strip(),
            "[project map body omitted from the run record; see connector state]")
    run["harness_task"] = audit_task

    try:
        limit = float(args["max_seconds"]) if args.get("max_seconds") is not None else None
        if limit is not None and limit <= 0:
            limit = None
    except Exception:
        run.update(status="error", error="max_seconds must be a positive number", seconds=0)
        path = _save_terminal(run, cfg, history_runs, None, cancel_check)
        raise RuntimeError("max_seconds must be a positive number%s"
                           % _saved_note(run, path))

    # Whole-job budget: every phase, retry, rescue and live-scaling wave draws
    # from the same deadline and cost ceiling.
    # The envelope already clamped caller values inside the config hard caps;
    # using it here keeps admission and execution on the same numbers.
    job_seconds = envelope.job_max_seconds
    job_cost = envelope.job_max_cost_usd
    # A resume continues the same job. Seed the monotonic clock with the time
    # already booked by the checkpoint instead of giving the restart a fresh
    # whole-job deadline.
    try:
        prior_elapsed = max(0.0, float(args.get("_job_elapsed_seconds") or 0.0))
    except (TypeError, ValueError):
        prior_elapsed = 0.0
    job_budget = budget_mod.JobBudget(
        job_seconds, job_cost, started=time.monotonic() - prior_elapsed)
    if args.get("_review_deadline_reset"):
        run["review_deadline_reset"] = True
    run["job_budget_initial"] = job_budget.snapshot(0.0, True)
    run["max_agents"] = envelope.max_agents
    try:
        actual_agents = int(run.get("subagents") or 0)
    except (TypeError, ValueError):
        actual_agents = 0
    if actual_agents > envelope.max_agents:
        run.update(status="error", seconds=0,
                   error=("chosen subagents=%d exceeds the authority envelope "
                          "max_agents=%d" % (actual_agents, envelope.max_agents)))
        path = _save_terminal(run, cfg, history_runs, None, cancel_check)
        raise RuntimeError(run["error"] + _saved_note(run, path))

    # P2-3: one shared ledger for this state dir. A reservation is advisory
    # when no ceiling exists, but it is always recorded so concurrent jobs and
    # the daily preflight see committed + reserved rather than only yesterday's
    # settled spend.
    cost_ledger = None
    try:
        cost_ledger = budget_mod.CostLedger(
            cfg.state_dir, ttl=getattr(cfg, "cost_reservation_ttl_seconds", 900))
    except Exception as exc:
        run["cost_ledger_error"] = api.redact_secrets(str(exc))
    carried_cost = 0.0
    carried_cost_known = True
    if cost_ledger is not None:
        try:
            # A resume/restart is a new attempt but the same job. Seed the
            # already-booked cost so admission for its remaining phases cannot
            # ignore what the earlier attempt spent.
            prior_items = list(args.get("_prior_rounds") or [])
            if args.get("_prior_builder") is not None:
                prior_items.append(args["_prior_builder"])
            prior_items = [item for item in prior_items if isinstance(item, dict)]
            prior_spent, prior_known = _running_cost(prior_items)
            seen_prior = bool(prior_items)
            represented_prior_cost = prior_spent
            source_run = args.get("_source_run_id")
            if source_run:
                source_cost = cost_ledger.snapshot(source_run, limit=job_budget.max_cost_usd)
                prior_spent = max(prior_spent, float(source_cost.get("committed") or 0.0))
                prior_known = prior_known and bool(source_cost.get("cost_known", True))
                seen_prior = seen_prior or prior_spent > 0 or not prior_known
            if seen_prior:
                carried_cost = max(0.0, prior_spent - represented_prior_cost)
                carried_cost_known = prior_known
                if prior_known:
                    run["reused_cost_usd"] = prior_spent
                cost_ledger.record_committed(
                    run["id"], prior_spent,
                    phase="prior", cost_known=prior_known)
            # Every run record carries the reservation view, even when the
            # builder is reused from a checkpoint and no new reservation is
            # taken in this process.
            run["cost_ledger"] = cost_ledger.snapshot(
                run["id"], limit=job_budget.max_cost_usd)
        except Exception as exc:
            run["cost_ledger_error"] = api.redact_secrets(str(exc))

    trace = None
    if cfg.get("trace", True):
        try:
            trace = observability.TraceWriter(cfg, run["id"])
            trace.event("run", "start", prompt_chars=len(prompt),
                        workspace=api.redact_secrets(str(workspace)),
                        subagents=run.get("subagents"),
                        task_type=run.get("task_type"))
        except Exception:
            trace = None

    # A previous run's report must not be attributed to this run. On a resume
    # whose accepted review is being restored, the active REVIEW.md is the
    # deliverable and must not be stashed away from the run it belongs to.
    _stash_old(workspace, "QUALITY_REPORT.md", run["id"])
    if not args.get("_preserve_review"):
        _stash_old(workspace, "REVIEW.md", run["id"])

    overall_started = time.time()
    executions = []
    if carried_cost or not carried_cost_known:
        executions.append({
            "estimated_cost_usd": carried_cost if carried_cost_known else None,
            "priced_cost_subtotal_usd": carried_cost,
            "cost_known": carried_cost_known,
            "budget_only": True,
        })
    used_logs = set()
    # R2: capture a bounded baseline before the builder writes, so the
    # reviewer can start from the connector diff instead of the whole repo.
    review_baseline = None
    review_baseline_root = None
    review_baseline_round = None
    resumed_baseline = False
    if independent:
        try:
            baseline_root = (Path(cfg.state_dir) / "review-baselines" / run["id"])
            saved_baseline = args.get("_review_baseline_dir")
            if saved_baseline:
                # A resume starts from an already-revised workspace. Reload
                # the pre-revision baseline captured before the original
                # revision so the next review still sees that revision's diff.
                candidate = os.path.abspath(os.path.expanduser(
                    str(saved_baseline)))
                allowed = os.path.abspath(os.path.join(
                    str(cfg.state_dir), "review-baselines"))
                if candidate == allowed or candidate.startswith(
                        allowed + os.sep):
                    loaded = review_context.load_baseline(candidate)
                    if loaded is not None:
                        review_baseline = loaded
                        baseline_root = Path(candidate)
                        resumed_baseline = True
                        try:
                            review_baseline_round = int(args.get(
                                "_review_baseline_round"))
                        except (TypeError, ValueError):
                            review_baseline_round = None
                    else:
                        run["review_baseline_resume_error"] = (
                            "saved baseline manifest missing or unreadable: %s"
                            % api.redact_secrets(str(candidate)))
            if review_baseline is None:
                review_baseline = review_context.capture_baseline(
                    workspace, baseline_root)
            review_baseline_root = baseline_root
            run["review_baseline"] = {
                "dir": str(baseline_root),
                "sha256": review_baseline.get("sha256"),
                "files": len(review_baseline.get("files") or []),
            }
            if review_baseline_round is not None:
                run["review_baseline"]["round"] = review_baseline_round
        except Exception as exc:
            run["review_baseline_error"] = api.redact_secrets(str(exc))
            review_baseline = None
    if checkpoint:
        try:
            checkpoint.begin("builder")
        except Exception:
            pass
    _persist(run, cfg, "builder")
    if trace:
        trace.event("builder", "start", limit_seconds=limit,
                    sandbox=(builder_policy or {}).get("sandbox"))
    if cancel_check is not None:
        try:
            cancelled = bool(cancel_check())
        except Exception:
            cancelled = False
        if cancelled:
            run.update(status="cancelled", error="cancelled by client",
                       stop_reason="cancelled", seconds=0)
            if checkpoint:
                try:
                    checkpoint.interrupted("cancelled before builder")
                except Exception:
                    pass
            path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
            raise RuntimeError("cancelled by client" + _saved_note(run, path))
    if job_budget.time_exceeded() and not (
            args.get("_prior_builder") is not None
            and run.get("independent_review")):
        run.update(status="deadline_exceeded", stop_reason="deadline",
                   error="whole-job deadline reached before the builder started",
                   seconds=0)
        run["job_budget"] = job_budget.snapshot(0.0, True)
        path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
        raise RuntimeError(run["error"] + _saved_note(run, path))
    builder_before = None
    builder_started_ts = None
    plan_after = None
    if _reuse_prior_builder(args):
        # Durability resume: the saved builder phase is reused as-is. Its
        # session logs are intentionally not re-read (they were already priced
        # into the saved run), so cost totals remain the saved ones.
        builder = dict(args.get("_prior_builder") or {})
        builder.setdefault("status", "ok")
        executions.append(builder)
        run["resumed"] = True
        run["resumed_from"] = args.get("_resume_from")
    else:
        builder_started_ts = time.time()
        builder_before = safety.snapshot_workspace(workspace)
        if independent:
            _save_gate_baseline(cfg, run["id"], builder_before)
        builder_writing = ((builder_policy or {}).get("sandbox")
                           != "read-only")
        execution_target = crosscheck_crew_target or builder_target
        mixed_workers = run.get("workers") or parse_workers(args, cfg)
        use_mixed = len(mixed_workers) >= 2 or bool(args.get("_mixed_slices"))
        resolved_targets = None
        if use_mixed:
            try:
                resolved_targets = _resolve_mixed_worker_targets(
                    cfg, mixed_workers, {"model_spec": execution_target,
                                         "transport_name": run["transport"]})
            except MixedJobUnsplittable as exc:
                run.update(status="error", seconds=0, error=str(exc))
                path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
                raise RuntimeError(str(exc) + _saved_note(run, path)) from exc
            admit_workers = _mixed_cost_inputs(mixed_workers, resolved_targets)
        else:
            single = _single_worker_for_target(
                execution_target, run.get("subagents") or 1)
            admit_workers = [single] if single is not None else []
        _mixed_estimate = None
        if admit_workers:
            # R4A5: every worker count (a standalone MiMo builder
            # included) takes the vendor-priced path instead of falling
            # back to cfg.dsh_model.
            _mixed_estimate = _worker_phase_estimate(
                cfg, admit_workers,
                run.get("subagents") or 1,
                job_budget.phase_limit(limit), "builder")
        admission = _cost_admit(run, cfg, cost_ledger, "builder",
                                run.get("subagents") or 1,
                                job_budget.phase_limit(limit), job_budget,
                                estimate=_mixed_estimate)
        if admission and admission.get("error"):
            message = ("cost admission refused the builder: %s"
                       % admission["error"])
            path = _cost_budget_stop(run, cfg, checkpoint, message,
                                     history_runs, trace, cancel_check)
            raise RuntimeError(message + _saved_note(run, path))
        live_guard = None
        live_cb = None
        if job_budget.max_cost_usd is not None:
            live_guard = budget_mod.LiveCostGuard(
                limit=job_budget.max_cost_usd,
                reserved=(admission or {}).get("estimate", {}).get(
                    "cost_usd") or 0.0,
                prior_committed=(admission or {}).get(
                    "prior_committed") or 0.0,
                prior_known=(admission or {}).get("prior_known", True))

            live_cb = _worker_usage_observer(cfg, live_guard, execution_target)
        _exec_kwargs = dict(
            limit=job_budget.phase_limit(limit),
            progress_cb=progress_cb, label="builder",
            exclude_logs=used_logs, policy=builder_policy,
            add_dirs=run["add_dirs"],
            transport_name=run["transport"],
            session_id=args.get("resume_session_id"),
            cancel_check=cancel_check,
            live_usage_cb=live_cb,
            mimo_variant=args.get("mimo_variant"),
            model_spec=execution_target,
            role="builder",
            contributor_ok=job_contributor_ok,
            whole_job_limit=job_budget.max_seconds)
        if use_mixed:
            _exec_kwargs["resolved_worker_targets"] = resolved_targets
            # Resume restores each worker's live session and (for focused
            # recovery) only the unfinished slices.
            _exec_kwargs["worker_sessions"] = (
                args.get("_worker_sessions") or {})
            # R4a-5 W2-2 (F3): resume also restores each worker's
            # private checkout. Wired via the run record (never
            # exec_kwargs) so no connector-side key can leak into
            # adapter kwargs.
            if isinstance(run, dict):
                if args.get("_worker_checkouts"):
                    run["worker_checkouts"] = dict(
                        args.get("_worker_checkouts") or {})
                if args.get("_worker_checkouts_unmapped"):
                    run["_worker_checkouts_unmapped"] = dict(
                        args.get("_worker_checkouts_unmapped") or {})
            # Connector-side cost plumbing for the mixed retry gate and
            # the per-worker live guards (popped in _run_one, never
            # passed to the adapters).
            _exec_kwargs["cost_ledger"] = cost_ledger
            _exec_kwargs["cost_ceiling_usd"] = job_budget.max_cost_usd
            _exec_kwargs["mixed_live_guard"] = live_guard
            _exec_kwargs["live_usage_cb"] = None
            _exec_kwargs["job_budget"] = job_budget
            _exec_kwargs["initial_builder_estimates"] = (
                (_mixed_estimate or {}).get("basis", {}).get("mixed_workers"))
            try:
                builder = _dispatch_mixed_workers(
                    cfg, workspace, task, mixed_workers, run=run,
                    slices=args.get("_mixed_slices"),
                    exec_kwargs=_exec_kwargs,
                    prompt_builder=_mixed_prompt_builder)
            except MixedJobUnsplittable as exc:
                message = str(exc)
                run.update(status="error", seconds=0, error=message)
                _builder_reservation = (admission or {}).get("reservation", {}).get("id")
                setup_usage = run.pop("mixed_setup_usage", [])
                if setup_usage:
                    setup_cost, setup_known = _running_cost(setup_usage)
                    accounting = {"estimated_cost_usd": setup_cost,
                                  "known_cost_subtotal": not setup_known,
                                  "cost_known": setup_known}
                    run.update(accounting)
                    _cost_settle(run, cost_ledger, "builder", accounting, job_budget,
                                 operation_id=_builder_reservation)
                elif _builder_reservation:
                    _cost_release(run, cost_ledger, "builder", job_budget,
                                  reservation_id=_builder_reservation)
                path = save_run(run, cfg)
                _finalize_work(run, cfg)
                raise RuntimeError(message + _saved_note(run, path))
            if builder.get("quota_blocked"):
                message = str(builder.get("error") or "builder quota blocked")
                run.update(status="error", seconds=0, error=message,
                           stop_reason="quota")
                _builder_reservation = (admission or {}).get("reservation", {}).get("id")
                setup_usage = run.pop("mixed_setup_usage", [])
                if setup_usage:
                    setup_cost, setup_known = _running_cost(setup_usage)
                    accounting = {"estimated_cost_usd": setup_cost,
                                  "known_cost_subtotal": not setup_known,
                                  "cost_known": setup_known}
                    run.update(accounting)
                    _cost_settle(run, cost_ledger, "builder", accounting, job_budget,
                                 operation_id=_builder_reservation)
                elif _builder_reservation:
                    _cost_release(run, cost_ledger, "builder", job_budget,
                                  reservation_id=_builder_reservation)
                path = save_run(run, cfg)
                _finalize_work(run, cfg)
                raise RuntimeError(message + _saved_note(run, path))
        else:
            # Probe the EXACT builder model before dispatch: a quota
            # failure prevents the team launch and returns the vendor's
            # remedy with the reset time.  Worker targets (MiMo/Muse/Codex
            # with their structured quota contracts) are always probed;
            # pure-dsh builds keep the legacy launch contract (their quota
            # failures still surface post-launch through the no_balance
            # path), so exact launch counts there stay byte-identical.
            _probe_single_target = (crosscheck_crew_target
                                    or builder_target)
            try:
                _probe_worker_target = (
                    _is_mimo_execution(cfg, target=_probe_single_target)
                    or _is_muse_execution(cfg, target=_probe_single_target)
                    or _is_codex_execution(cfg, target=_probe_single_target))
            except Exception:
                _probe_worker_target = False
            if (_probe_worker_target and _optional_paid_setup_allowed(run, cfg)
                    and bool(args.get("builder_probe", getattr(
                        cfg, "builder_probe", True)))):
                try:
                    _probe_timeout = float(limit or 60.0)
                except (TypeError, ValueError):
                    _probe_timeout = 60.0
                _single_probe_usage = []
                _quota_error = _quota_probe_targets(
                    cfg, workspace,
                    [("builder", _probe_single_target)],
                    timeout=min(120.0, _probe_timeout), role="builder",
                    cancel_check=cancel_check,
                    usage_sink=_single_probe_usage,
                    contributor_ok=_exec_kwargs.get("contributor_ok"))
                run.setdefault("mixed_setup_usage", []).extend(_single_probe_usage)
                if _quota_error:
                    builder = {"status": "error", "answer": None,
                               "exit_code": None, "error": _quota_error,
                               "stop_reason": "quota",
                               "tools_used": {}, "events": 0,
                               "output_files": [], "seconds": 0.0,
                               "stderr_tail": "", "session_logs": [],
                               "tokens_in": None, "cache_read_tokens": None,
                               "tokens_out": None, "total_tokens": None,
                               "estimated_cost_usd": None,
                               "cost_source": "unknown", "cost_known": False,
                               "transport": run.get("transport"),
                               "role": "builder"}
                else:
                    # The probe's session logs must not be priced again by
                    # the builder scan (the probe's own entry bills them).
                    for _pu in _single_probe_usage:
                        for _log in (_pu or {}).get("session_logs") or []:
                            try:
                                used_logs.add(_log)
                            except Exception:
                                pass
                    builder = _execute_once(cfg, workspace, task,
                                            **_exec_kwargs)
                    # The probe's metered usage stays visible separately
                    # (builder_probe_usage); the builder result keeps its
                    # exact contract.
                    try:
                        _single_totals = {}
                        for _pu in _single_probe_usage:
                            if not isinstance(_pu, dict):
                                continue
                            _slot = _single_totals.setdefault(
                                str(_pu.get("vendor") or "dsh"),
                                {"tokens_in": 0, "tokens_out": 0,
                                 "cost_usd": 0.0, "cost_known": True})
                            _slot["tokens_in"] += int(
                                _pu.get("tokens_in") or 0)
                            _slot["tokens_out"] += int(
                                _pu.get("tokens_out") or 0)
                            if _pu.get("estimated_cost_usd") is None:
                                _slot["cost_known"] = False
                            else:
                                _slot["cost_usd"] = round(
                                    _slot["cost_usd"]
                                    + _as_cost(_pu.get("estimated_cost_usd")),
                                    6)
                        for _slot in _single_totals.values():
                            if not _slot["cost_known"]:
                                _slot["cost_usd"] = None
                        if _single_totals:
                            run["builder_probe_usage"] = _single_totals
                    except Exception:
                        pass
            else:
                builder = _execute_once(cfg, workspace, task, **_exec_kwargs)
        executions.append(builder)
        used_logs.update(builder.get("session_logs") or [])
        setup_rows = run.pop("mixed_setup_usage", [])
        if run.get("muse_concurrency_probe"):
            executions.append(dict(run["muse_concurrency_probe"], budget_only=True))
        if setup_rows:
            setup_total = _sum_executions(setup_rows)
            executions.append(dict(setup_total, budget_only=True))
            _cost_settle(run, cost_ledger, "builder-setup", setup_total,
                         job_budget, operation_id="builder-setup")
        _cost_settle(run, cost_ledger, "builder", builder, job_budget,
                     operation_id=(admission or {}).get(
                         "reservation", {}).get("id"))

        retry_reason = (_transient_failure_reason(builder)
                        if getattr(cfg, "transient_retry", False) else None)
        builder_retry_policy = None
        if retry_reason:
            # P2-2: the same policy object that governs reviewer retries also
            # gates the legacy builder transient retry. Hard-stop classes and
            # the whole-job deadline/cost gates win over the transient regex.
            builder_retry_policy = health.RetryPolicy(
                "builder",
                base=getattr(cfg, "retry_backoff_base_seconds", 1.0),
                cap=getattr(cfg, "retry_backoff_cap_seconds", 60.0))
            spent_gate, known_gate = _running_cost(executions)
            allowed, why = builder_retry_policy.should_retry(
                1, health.classify_execution(builder),
                remaining_seconds=job_budget.remaining_seconds(),
                spent=spent_gate, ceiling=job_budget.max_cost_usd,
                cost_known=known_gate)
            if not allowed:
                run["builder_retry"] = {
                    "reason": retry_reason, "status": "skipped",
                    "skip_reason": why,
                }
                retry_reason = None
        # A retry is another paid phase. The first attempt may already have
        # crossed the whole-job ceiling (or produced no priceable log, which
        # cannot be proven under budget), so check the cost gate before it.
        retry_spent, retry_known = _running_cost(executions)
        retry_blocked = bool(
            retry_reason
            and job_budget.max_cost_usd is not None
            and job_budget.cost_exceeded(retry_spent, retry_known))
        if retry_blocked:
            run["builder_retry"] = {
                "reason": retry_reason,
                "status": "skipped",
                "skip_reason": ("whole-job cost budget reached (or cost unknown) "
                                "before the retry"),
                "cost_usd": retry_spent if retry_known else None,
                "cost_known": retry_known,
            }
        retry_admission = None
        if retry_reason and not retry_blocked and not job_budget.time_exceeded():
            retry_limit = _retry_budget(job_budget.phase_limit(limit),
                                        time.time() - overall_started)
            if retry_limit:
                _retry_single = _single_worker_for_target(
                    crosscheck_crew_target or builder_target,
                    max(1, int(run.get("subagents") or 1)))
                _retry_workers = ([_retry_single]
                                  if _retry_single is not None else [])
                _retry_estimate = (_worker_phase_estimate(
                    cfg, _retry_workers, max(1, int(run.get("subagents") or 1)),
                    retry_limit, "builder-retry") if _retry_workers else None)
                retry_admission = _cost_admit(
                    run, cfg, cost_ledger, "builder-retry",
                    run.get("subagents") or 1, retry_limit, job_budget,
                    estimate=_retry_estimate)
                if retry_admission and retry_admission.get("error"):
                    run["builder_retry"] = {
                        "reason": retry_reason, "status": "skipped",
                        "skip_reason": ("cost admission refused the retry: %s"
                                        % retry_admission["error"]),
                    }
                else:
                    # P2-2 side-effect guard: a writing builder may have
                    # already changed files before it failed. Retrying it would
                    # duplicate those effects.
                    guard_ok, guard_changes = health.side_effect_guard(
                        workspace, builder_before, phase="builder",
                        writing=builder_writing)
                    if not guard_ok:
                        _cost_release(run, cost_ledger, "builder-retry",
                                      job_budget)
                        run["builder_retry"] = {
                            "reason": retry_reason, "status": "skipped",
                            "skip_reason": ("workspace changed outside allowed "
                                            "evidence before the retry"),
                            "changes": guard_changes[:8],
                        }
                    else:
                        if progress_cb:
                            try:
                                progress_cb(
                                    "builder: %s; retrying once (<=%.0f s)" % (
                                        retry_reason, retry_limit))
                            except Exception:
                                pass
                        first = builder
                        # A retry is still the same failed attempt for health
                        # strike purposes; record the retry timestamp only.
                        try:
                            health_board.record_retry(
                                "builder", health.classify_execution(first),
                                error=api.redact_secrets(str(
                                    first.get("error") or "")),
                                retry_after=health.retry_after(str(
                                    first.get("error") or "")))
                        except Exception:
                            pass
                        delay = builder_retry_policy.delay(
                            1, health.retry_after(str(
                                builder.get("error") or "")))
                        builder_retry_policy.sleep(delay)
                        retry_guard = None
                        retry_live_cb = None
                        if job_budget.max_cost_usd is not None:
                            retry_prior, _retry_known = _guard_prior(
                                retry_admission,
                                *_running_cost(executions))
                            retry_guard = budget_mod.LiveCostGuard(
                                limit=job_budget.max_cost_usd,
                                reserved=(retry_admission or {}).get(
                                    "estimate", {}).get("cost_usd") or 0.0,
                                prior_committed=retry_prior,
                                prior_known=_retry_known,
                                model=getattr(cfg, "dsh_model", None))

                            retry_live_cb = _worker_usage_observer(
                                cfg, retry_guard, crosscheck_crew_target or builder_target)
                        retried = _execute_once(
                            cfg, workspace, task, limit=retry_limit,
                            progress_cb=progress_cb, label="builder retry",
                            exclude_logs=used_logs, policy=builder_policy,
                            add_dirs=run["add_dirs"],
                            transport_name=run["transport"],
                            cancel_check=cancel_check,
                            live_usage_cb=retry_live_cb,
                            mimo_variant=args.get("mimo_variant"),
                            model_spec=(crosscheck_crew_target
                                        or builder_target),
                            role="builder",
                            contributor_ok=job_contributor_ok,
                            whole_job_limit=job_budget.max_seconds)
                        executions.append(retried)
                        used_logs.update(retried.get("session_logs") or [])
                        _cost_settle(run, cost_ledger, "builder-retry",
                                     retried, job_budget,
                                     operation_id=(retry_admission or {}).get(
                                         "reservation", {}).get("id"))
                        run["builder_retry"] = {
                            "reason": retry_reason,
                            "first_seconds": first.get("seconds"),
                            "retry_seconds": retried.get("seconds"),
                            "status": retried.get("status"),
                            "limit_seconds": retry_limit,
                        }
                        builder = retried
    # Loop-guard nudge: the child has no live message channel, so the nudge is
    # delivered by restarting the builder once with a task that names the
    # repeated evidence.  A second nudge is not retried: it escalates to the
    # existing re-plan/rescue finisher.
    if _stop_reason(builder) == "loop_nudge":
        first_loop = (builder.get("loop_guard")
                      if isinstance(builder.get("loop_guard"), dict) else {})
        used_nudge = bool((run.get("loop_nudge") or {}).get("used"))
        run["loop_nudge"] = {
            "used": used_nudge,
            "first_seconds": builder.get("seconds"),
            "signal": ((first_loop.get("actions") or [{}])[-1].get("signal")
                       if first_loop.get("actions") else None),
        }
        if used_nudge:
            # The nudged restart looped again: hand this to the finisher.
            builder["stop_reason"] = "loop"
            run["loop_nudge"]["escalated_to"] = "replan"
        else:
            nudge_limit = _retry_budget(job_budget.phase_limit(limit),
                                        time.time() - overall_started)
            nudge_admission = None
            if nudge_limit and not job_budget.time_exceeded():
                _nudge_single = _single_worker_for_target(
                    crosscheck_crew_target or builder_target,
                    max(1, int(run.get("subagents") or 1)))
                _nudge_workers = ([_nudge_single]
                                  if _nudge_single is not None else [])
                _nudge_estimate = (_worker_phase_estimate(
                    cfg, _nudge_workers, max(1, int(run.get("subagents") or 1)),
                    nudge_limit, "builder-nudge") if _nudge_workers else None)
                nudge_admission = _cost_admit(
                    run, cfg, cost_ledger, "builder-nudge",
                    run.get("subagents") or 1, nudge_limit, job_budget,
                    estimate=_nudge_estimate)
            if (not nudge_limit
                    or (nudge_admission and nudge_admission.get("error"))):
                run["loop_nudge"].update(
                    status="skipped",
                    skip_reason=((nudge_admission or {}).get("error")
                                 or "no time left for a nudged restart"))
            else:
                run["loop_nudge"].update(used=True, status="running",
                                         limit_seconds=nudge_limit)
                run["loop_guard"] = _merge_loop_guard_info(
                    run.get("loop_guard"), first_loop)
                if progress_cb:
                    try:
                        progress_cb("builder: loop guard nudge; restarting once "
                                    "with the repeated evidence (<=%.0f s)"
                                    % nudge_limit)
                    except Exception:
                        pass
                nudge_live = None
                if job_budget.max_cost_usd is not None:
                    nudge_prior, nudge_known = _guard_prior(
                        nudge_admission, *_running_cost(executions))
                    nudge_live = budget_mod.LiveCostGuard(
                        limit=job_budget.max_cost_usd,
                        reserved=(nudge_admission or {}).get(
                            "estimate", {}).get("cost_usd") or 0.0,
                        prior_committed=nudge_prior,
                        prior_known=nudge_known,
                        model=getattr(cfg, "dsh_model", None))

                    nudge_live_cb = _worker_usage_observer(
                        cfg, nudge_live, crosscheck_crew_target or builder_target)
                else:
                    nudge_live_cb = None
                nudged = _execute_once(
                    cfg, workspace, _loop_nudge_task(task, first_loop),
                    limit=nudge_limit, progress_cb=progress_cb,
                    label="builder nudged", exclude_logs=used_logs,
                    policy=builder_policy, add_dirs=run["add_dirs"],
                    transport_name=run["transport"], cancel_check=cancel_check,
                    live_usage_cb=nudge_live_cb,
                    mimo_variant=args.get("mimo_variant"),
                    model_spec=(crosscheck_crew_target or builder_target),
                    role="builder",
                    contributor_ok=job_contributor_ok,
                    whole_job_limit=job_budget.max_seconds)
                executions.append(nudged)
                used_logs.update(nudged.get("session_logs") or [])
                _cost_settle(run, cost_ledger, "builder-nudge", nudged,
                             job_budget,
                             operation_id=(nudge_admission or {}).get(
                                 "reservation", {}).get("id"))
                run["loop_nudge"].update(
                    status=nudged.get("status"),
                    retry_seconds=nudged.get("seconds"))
                builder = nudged
                if _stop_reason(builder) == "loop_nudge":
                    builder["stop_reason"] = "loop"
                    run["loop_nudge"]["escalated_to"] = "replan"
    backup_settings = builder_backup.configured(cfg)
    if (backup_settings and args.get("_prior_builder") is None
            and not builder_backup.uses_backup_once(
                (run.get("backup_builder") or {}).get("used"))):
        guard = builder_backup.side_effect_guard_result(
            builder_before, workspace, builder.get("tools_used"))
        attempts = 2 if (run.get("builder_retry") or {}).get(
            "status") not in (None, "skipped") else 1
        spent_before, known_before = _running_cost(executions)
        whole_remaining = None
        if job_budget.max_cost_usd is not None and known_before:
            whole_remaining = max(
                0.0, float(job_budget.max_cost_usd) - float(spent_before or 0.0))
        decision = builder_backup.switch_decision(
            builder, cfg, attempts=attempts, writes=not guard["clean"],
            used=False, remaining_seconds=job_budget.remaining_seconds(),
            ceiling=job_budget.max_cost_usd, spent=spent_before,
            cost_known=known_before)
        if decision.get("switch"):
            backup_target = None
            try:
                backup_target = _resolve_target(
                    cfg, backup_settings.get("provider") or "",
                    backup_settings.get("model") or "", source="backup")
            except model_policy.BuilderModelError as exc:
                decision = {"switch": False,
                            "reason_class": exc.code}
            if decision.get("switch"):
                backup_cap = backup_settings.get("max_cost_usd")
                ceiling = builder_backup.effective_ceiling(
                    backup_cap, whole_remaining, cost_known=known_before)
                # A None ceiling on a fully uncapped backup (no backup cap
                # and no whole-job ceiling) means "no ceiling", never
                # over-budget: unknown cost must not block it.  None only
                # fails closed as cost_unknown when a ceiling exists to
                # prove against (a positive backup cap -- normalised here
                # to a non-None value -- or a whole-job ceiling).  A 0.0
                # ceiling (disabled/exhausted) always blocks as budget.
                if ceiling is not None and ceiling <= 0:
                    decision = {"switch": False, "reason_class": "budget"}
                elif ceiling is None and (backup_cap is not None
                                          or job_budget.max_cost_usd is not None):
                    decision = {"switch": False,
                                "reason_class": "cost_unknown"}
            if decision.get("switch"):
                _backup_single = _single_worker_for_target(
                    backup_target, max(1, int(run.get("subagents") or 1)))
                _backup_workers = ([_backup_single]
                                   if _backup_single is not None else [])
                _backup_estimate = (_worker_phase_estimate(
                    cfg, _backup_workers,
                    max(1, int(run.get("subagents") or 1)),
                    job_budget.phase_limit(limit), "builder-backup")
                    if _backup_workers else None)
                admission = _cost_admit(
                    run, cfg, cost_ledger, "builder-backup",
                    run.get("subagents") or 1, job_budget.phase_limit(limit),
                    job_budget, estimate=_backup_estimate)
                if admission and admission.get("error"):
                    decision = {"switch": False,
                                "reason_class": "budget"}
                    run["backup_builder"] = builder_backup.record(
                        backup_target,
                        decision.get("reason_class"),
                        status="skipped", attempts=attempts,
                        ceiling_usd=ceiling,
                        main_error=builder.get("error") or "")
                else:
                    backup_live = None
                    if job_budget.max_cost_usd is not None:
                        try:
                            backup_live = budget_mod.LiveCostGuard(
                                limit=min(float(job_budget.max_cost_usd),
                                          float(ceiling)),
                                reserved=(admission or {}).get(
                                    "estimate", {}).get("cost_usd") or 0.0,
                                prior_committed=0.0, prior_known=True,
                                model=backup_target.model)
                        except Exception:
                            backup_live = None

                    backup_cb = _worker_usage_observer(
                        cfg, backup_live, backup_target)

                    backup_exec = _execute_once(
                        cfg, workspace, task,
                        limit=job_budget.phase_limit(limit),
                        progress_cb=progress_cb, label="builder backup",
                        exclude_logs=used_logs, policy=builder_policy,
                        add_dirs=run["add_dirs"],
                        transport_name=run["transport"],
                        cancel_check=cancel_check,
                        live_usage_cb=backup_cb,
                        mimo_variant=args.get("mimo_variant"),
                        model_spec=backup_target, role="backup_builder",
                        contributor_ok=job_contributor_ok,
                        whole_job_limit=job_budget.max_seconds)
                    executions.append(backup_exec)
                    used_logs.update(backup_exec.get("session_logs") or [])
                    _cost_settle(run, cost_ledger, "builder-backup",
                                 backup_exec, job_budget,
                                 operation_id=(admission or {}).get(
                                     "reservation", {}).get("id"))
                    settled = backup_exec.get("estimated_cost_usd")
                    settled_known = bool(backup_exec.get("cost_known"))
                    status_value = ("ok" if backup_exec.get("status") == "ok"
                                    else "failed")
                    run["backup_builder"] = builder_backup.record(
                        backup_target, decision.get("reason_class"),
                        status=status_value,
                        main_error=builder.get("error") or "",
                        attempts=attempts, ceiling_usd=ceiling,
                        cost_usd=settled, cost_known=settled_known)
                    if status_value == "ok":
                        builder = backup_exec
                        for entry in run.get("builder_models") or []:
                            if entry.get("role") == "backup":
                                entry["verified"] = True
                    else:
                        builder = backup_exec
                        run["backup_builder_error"] = (
                            builder_backup.error_message(backup_exec, cfg))
                        run["error"] = run["backup_builder_error"]
        elif decision.get("reason_class"):
            run["backup_builder"] = builder_backup.record(
                backup_settings, decision.get("reason_class"),
                status="skipped", attempts=attempts,
                main_error=builder.get("error") or "")
    if model_candidates:
        try:
            _apply_model_competition(run, workspace, cfg, prompt,
                                     model_candidates)
        except Exception as exc:
            run["model_competition_error"] = api.redact_secrets(str(exc))[:300]
    builder_health = _health_record(health_board, builder_component, builder,
                                    label="builder")
    _health_attention(run, cfg, builder_component, builder_health)
    builder_stop = _stop_reason_from_execution(builder)
    spent, cost_known = _running_cost(executions)
    run["job_budget"] = job_budget.snapshot(spent, cost_known)
    if builder_stop == "cancelled":
        run.update(status="cancelled", error="cancelled by client",
                   stop_reason="cancelled",
                   seconds=round(time.time() - overall_started, 1))
        if checkpoint:
            try:
                checkpoint.interrupted("cancelled by client")
            except Exception:
                pass
        _persist(run, cfg, "cancelled")
        if trace:
            trace.finish({"status": "cancelled", "seconds": run.get("seconds")})
            run["observability"] = trace.summary()
        _fold_early_execution_totals(run, executions)
        path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
        raise RuntimeError("cancelled by client" + _saved_note(run, path))
    _persist(run, cfg, "builder_done")
    # F2 compares this pre-gate tree with the pre-builder snapshot. Live-wave
    # outputs are recorded separately and excluded from unexpected_file.
    plan_after = safety.snapshot_workspace(workspace)
    if trace:
        trace.event("builder", "finish", status=builder.get("status"),
                    seconds=builder.get("seconds"),
                    cost=builder.get("estimated_cost_usd"),
                    stop_reason=builder.get("stop_reason"),
                    output_files=len(builder.get("output_files") or []))
    _apply_execution(run, builder)
    if model_plan_requested:
        # R2: the builder writes MODEL_AUDIT.json; the connector verifies the
        # requested pairs against existing files and never invents a score.
        audit_data = None
        audit_path = Path(workspace) / "MODEL_AUDIT.json"
        try:
            if audit_path.is_file() and audit_path.stat().st_size <= 262144:
                audit_data = json.loads(audit_path.read_text(
                    encoding="utf-8", errors="replace"))
        except Exception as exc:
            run["model_plan_audit_error"] = api.redact_secrets(str(exc))[:300]
        requested = {}
        for name in sorted(slice_models):
            requested[name] = slice_models[name]
        for name in sorted(model_candidates):
            if name not in requested and model_candidates[name]:
                requested[name] = model_candidates[name][0]
        existing_files = list(run.get("output_files") or [])
        existing_files += list(run.get("deliverable_files") or [])
        audit_result = model_policy.validate_model_audit(
            audit_data, cfg, requested, existing_files)
        enforcement = str(cfg.get("model_plan_enforcement") or "warn")
        run.setdefault("model_plan", {})["version"] = 1
        run["model_plan"].update({
            "status": audit_result.get("status"),
            "slices": audit_result.get("slices") or [],
            "unmatched": audit_result.get("unmatched") or [],
            "audit_present": audit_data is not None,
            "enforcement": enforcement,
            "note": ("model plan verified" if audit_result.get("status") == "verified"
                     else "model plan not verified; see model_plan"),
        })
        for entry in run.get("builder_models") or []:
            if entry.get("role") == "builder":
                entry["verified"] = audit_result.get("status") == "verified"
        if audit_result.get("status") != "verified":
            if enforcement == "strict":
                run.update(status="error", stop_reason="model_plan_unverified",
                           error="model plan was not executed as requested",
                           status_detail="model_plan_unverified")
                run["review_status"] = "disabled"
                _fold_early_execution_totals(run, executions)
                path = _save_terminal(run, cfg, history_runs, trace,
                                      cancel_check)
                raise RuntimeError(run["error"] + _saved_note(run, path))
            run["degraded"] = True
            run.setdefault("quality_findings", []).append(
                "MODEL_PLAN_NOT_EXECUTED")
    # A live budget stop is an interruption.  Do not finish the builder phase
    # first: ``finish`` would mark it failed/done and ``interrupted()`` only
    # rewrites phases that are still running.  The budget branch below calls
    # ``checkpoint.interrupted`` so resume sees the phase as interrupted.
    builder_budget_stop = (str(builder.get("stop_reason")) == "budget"
                           or builder_stop == "budget")
    if checkpoint and not builder_budget_stop:
        try:
            checkpoint.finish(
                "builder", status=_checkpoint_status(builder.get("status")),
                session_id=builder.get("transport_session_id"),
                output_files=builder.get("output_files") or [],
                transport=builder.get("transport") or "headless",
                seconds=builder.get("seconds"),
                estimated_cost_usd=builder.get("estimated_cost_usd"),
                priced_cost_subtotal_usd=builder.get("priced_cost_subtotal_usd"),
                error=(builder.get("error") or "")[:500] or None,
            )
        except Exception:
            pass
    run["builder_sandbox_used"] = builder.get("sandbox") or builder_policy
    run["builder_transport"] = builder.get("transport") or "headless"
    run["transport_fallback_reason"] = builder.get("transport_fallback_reason")
    raw_sandbox = builder.get("os_sandbox") or {"wrapped": False,
                                                "reason": "not evaluated"}
    run["os_sandbox"] = safety.normalize_os_sandbox_record(raw_sandbox)
    run["sandbox_header"] = (raw_sandbox.get("sandbox_header")
                             if isinstance(raw_sandbox, dict) else None) \
        or run["os_sandbox"].get("sandbox_header")
    run["seconds"] = round(time.time() - overall_started, 1)
    run["builder"] = {
        "seconds": builder.get("seconds"),
        "cost": builder.get("estimated_cost_usd"),
        "status": builder.get("status"),
        "stalled": bool(builder.get("stalled")),
        "stalled_step": builder.get("stalled_step"),
        "stall_elapsed": builder.get("stall_elapsed"),
        "stall_max_seconds": builder.get("stall_max_seconds"),
        "stall_cap_hard_max_seconds": builder.get("stall_cap_hard_max_seconds"),
        "stall_cap_hit": bool(builder.get("stall_cap_hit")),
        "stall_cap_extensions": int(builder.get("stall_cap_extensions") or 0),
        "stop_reason": builder.get("stop_reason"),
        "child_progress_events": builder.get("child_progress_events") or 0,
        "child_sessions_active": builder.get("child_sessions_active") or 0,
        "tmpdir_isolated": bool(builder.get("tmpdir_isolated")),
    }
    stop_reason = _stop_reason(builder)
    run["stalled"] = bool(builder.get("stalled"))
    run["stalled_step"] = builder.get("stalled_step")
    run["stop_reason"] = stop_reason
    if isinstance(builder.get("loop_guard"), dict):
        run["loop_guard"] = _merge_loop_guard_info(
            run.get("loop_guard"), builder.get("loop_guard"))
    run["rescued"] = False
    review_scope = list(builder.get("output_files") or [])

    if stop_reason == "budget" or str(builder.get("stop_reason")) == "budget":
        # The live cost guard stopped the phase at an event boundary. The
        # workspace may contain a partial write, so the phase is treated as
        # interrupted and resumed/repaired from the checkpoint rather than
        # accepted as a complete builder.
        message = ("live cost usage crossed the whole-job ceiling; the builder "
                   "was stopped at an event boundary")
        run["status"] = "budget_exceeded"
        run["stop_reason"] = "budget"
        run["status_detail"] = status_mod.STATUS_MEANING["budget_exceeded"]
        run["error"] = message
        run["job_budget"] = job_budget.snapshot(*_running_cost(executions))
        if checkpoint:
            try:
                checkpoint.interrupted(message)
            except Exception:
                pass
        _fold_early_execution_totals(run, executions)
        path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
        raise RuntimeError(message + _saved_note(run, path))

    if builder.get("status") != "ok" and _is_no_balance(builder) and not cc:
        _fold_early_execution_totals(run, executions)
        run["status"] = "no_balance"
        run["error"] = provider_error_message(builder, cfg, role="builder")
        path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
        raise RuntimeError("%s%s" % (run["error"], _saved_note(run, path)))

    if builder.get("status") != "ok":
        if cc and _is_no_balance(builder) and not stop_reason:
            # In crosscheck mode the rescue team gets one chance to finish the
            # work with a balanced provider; the gate then applies to rescued
            # parts exactly as it does to a clean build.
            stop_reason = "no_balance"
            run["stop_reason"] = stop_reason
        elif cc and not stop_reason and _is_network_failure(builder):
            stop_reason = "network"
            run["stop_reason"] = stop_reason
        if _loop_guard_blocks_finisher(stop_reason):
            # A hard loop stop is terminal for this phase: no finisher, and no
            # review of the partial/repetitive work.
            run["status"] = "stopped"
            run["stop_reason"] = "loop_stop"
            run["phase"] = "stopped"
            run["review_status"] = "skipped"
            run["phase_status"] = {"phase": "stopped", "review": "skipped"}
            run["status_detail"] = "loop guard stopped the run; review skipped"
            run["error"] = "loop guard stopped the run after repeated evidence"
            run["loop_guard"] = _merge_loop_guard_info(
                run.get("loop_guard"), builder.get("loop_guard") or {})
            _record_loop_guard_waste(run, workspace)
            _fold_early_execution_totals(run, executions)
            path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
            raise RuntimeError("%s%s" % (run["error"], _saved_note(run, path)))
        candidates = (_rescue_candidates(workspace, review_scope)
                      if stop_reason in _RESCUE_STOP_REASONS else [])
        rescue = {
            "attempted": False,
            "reason": stop_reason or "not_stopped_early",
            "candidate_files": candidates,
            "builder_error": (builder.get("error") or "")[:1000] or None,
        }
        if (stop_reason in _RESCUE_STOP_REASONS
                and (candidates or stop_reason in ("loop", "no_balance",
                                                   "network"))):
            elapsed = time.time() - overall_started
            rescue_limit = _rescue_limit(limit, elapsed)
            remaining = job_budget.remaining_seconds()
            if remaining is not None:
                rescue_limit = round(min(rescue_limit, remaining), 1)
            if rescue_limit <= 0 or job_budget.time_exceeded():
                rescue_limit = 0.0
            rescue.update(
                attempted=True,
                reason=stop_reason,
                limit_seconds=rescue_limit,
                remaining_seconds=remaining,
            )
            run["rescue"] = rescue
            if checkpoint:
                try:
                    checkpoint.begin("rescue")
                except Exception:
                    pass
            if rescue_limit <= 0:
                rescue["status"] = "budget_exhausted"
                run["status"] = "deadline_exceeded"
                run["error"] = ("Builder stopped early (%s) and the whole-job "
                                "deadline left no time for a finisher" % stop_reason)
                run["stop_reason"] = "deadline"
                run["job_budget"] = job_budget.snapshot(*_running_cost(executions))
                if checkpoint:
                    try:
                        checkpoint.interrupted(run["error"])
                    except Exception:
                        pass
                _fold_early_execution_totals(run, executions)
                path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
                raise RuntimeError("%s%s" % (run["error"], _saved_note(run, path)))
            # A finisher is another paid phase: do not start it when the
            # builder already crossed the whole-job cost budget.
            spent, cost_known = _running_cost(executions)
            if (job_budget.max_cost_usd is not None
                    and job_budget.cost_exceeded(spent, cost_known)):
                rescue["status"] = "budget_exhausted"
                run["status"] = "budget_exceeded"
                run["error"] = ("whole-job cost budget reached before the "
                                "finisher; no rescue was started")
                run["stop_reason"] = "budget"
                run["status_detail"] = status_mod.STATUS_MEANING["budget_exceeded"]
                run["job_budget"] = job_budget.snapshot(spent, cost_known)
                if checkpoint:
                    try:
                        checkpoint.interrupted(run["error"])
                    except Exception:
                        pass
                _fold_early_execution_totals(run, executions)
                path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
                raise RuntimeError("%s%s" % (run["error"], _saved_note(run, path)))
            # The partial builder report is not this run's final report.
            _stash_old(workspace, "QUALITY_REPORT.md", run["id"], round_no=0)
            finisher_task = build_finisher_task(
                prompt, candidates, stop_reason=stop_reason,
                stopped_after=builder.get("seconds"), skill=skill,
                quality=quality, quality_target=DEFAULT_QUALITY_TARGET,
                limit_seconds=rescue_limit,
                loop_evidence=(builder.get("loop_guard") or {}).get("actions"))
            rescue_block = (health_board.quarantine_block(
                _phase_component("rescue",
                                 crosscheck_crew_target or builder_target,
                                 cfg))
                            if getattr(cfg, "health_gate", True) else None)
            if rescue_block:
                rescue["status"] = "health_blocked"
                rescue["reason"] = rescue_block
                run["rescue"] = rescue
                run["status"] = "error"
                run["error"] = rescue_block
                _health_block_attention(run, cfg, health_board,
                                        _phase_component(
                                            "rescue",
                                            crosscheck_crew_target
                                            or builder_target, cfg),
                                        rescue_block)
                if checkpoint:
                    try:
                        checkpoint.interrupted(rescue_block)
                    except Exception:
                        pass
                _fold_early_execution_totals(run, executions)
                path = _save_terminal(run, cfg, history_runs, trace,
                                      cancel_check)
                raise RuntimeError(rescue_block + _saved_note(run, path))
            _single = _single_worker_for_target(
                crosscheck_crew_target or builder_target,
                max(1, int(run.get("subagents") or 1)))
            _rescue_workers = [_single] if _single is not None else []
            _rescue_estimate = (_worker_phase_estimate(
                cfg, _rescue_workers,
                max(1, int(run.get("subagents") or 1)), rescue_limit,
                "rescue") if _rescue_workers else None)
            rescue_admission = _cost_admit(
                run, cfg, cost_ledger, "rescue",
                max(1, int(run.get("subagents") or 1)), rescue_limit,
                job_budget, estimate=_rescue_estimate)
            if rescue_admission and rescue_admission.get("error"):
                rescue["status"] = "budget_exhausted"
                run["status"] = "budget_exceeded"
                run["error"] = ("cost admission refused the finisher: %s"
                                % rescue_admission["error"])
                run["stop_reason"] = "budget"
                run["status_detail"] = status_mod.STATUS_MEANING[
                    "budget_exceeded"]
                if checkpoint:
                    try:
                        checkpoint.interrupted(run["error"])
                    except Exception:
                        pass
                _fold_early_execution_totals(run, executions)
                path = _save_terminal(run, cfg, history_runs, trace,
                                      cancel_check)
                raise RuntimeError(run["error"] + _saved_note(run, path))
            rescue_guard = None
            rescue_live_cb = None
            if job_budget.max_cost_usd is not None:
                rescue_prior, _rescue_known = _guard_prior(
                    rescue_admission, *_running_cost(executions))
                rescue_guard = budget_mod.LiveCostGuard(
                    limit=job_budget.max_cost_usd,
                    reserved=(rescue_admission or {}).get(
                        "estimate", {}).get("cost_usd") or 0.0,
                    prior_committed=rescue_prior,
                    prior_known=_rescue_known,
                    model=getattr(cfg, "dsh_model", None))

                rescue_live_cb = _worker_usage_observer(
                    cfg, rescue_guard, crosscheck_crew_target or builder_target)
            finisher = _execute_once(
                cfg, workspace, finisher_task, limit=rescue_limit,
                progress_cb=progress_cb, label="finisher", exclude_logs=used_logs,
                output_slack=0.0, policy=rescue_policy,
                add_dirs=run["add_dirs"], transport_name=run["transport"],
                cancel_check=cancel_check, live_usage_cb=rescue_live_cb,
                mimo_variant=args.get("mimo_variant"),
                model_spec=(crosscheck_crew_target or builder_target),
                role="builder",
                contributor_ok=job_contributor_ok,
                whole_job_limit=job_budget.max_seconds)
            executions.append(finisher)
            used_logs.update(finisher.get("session_logs") or [])
            _cost_settle(run, cost_ledger, "rescue", finisher, job_budget,
                         operation_id=(rescue_admission or {}).get(
                             "reservation", {}).get("id"))
            finisher_health = _health_record(
                health_board, _phase_component(
                    "rescue",
                    crosscheck_crew_target or builder_target, cfg),
                finisher)
            _health_attention(run, cfg, _phase_component(
                "rescue", crosscheck_crew_target or builder_target, cfg),
                finisher_health)
            if (str(finisher.get("stop_reason")) == "budget"
                    or (rescue_guard is not None and rescue_guard.exceeded)):
                message = ("live cost usage crossed the whole-job ceiling; "
                           "the finisher was stopped at an event boundary")
                run.update(status="budget_exceeded", stop_reason="budget",
                           error=message,
                           status_detail=status_mod.STATUS_MEANING[
                               "budget_exceeded"],
                           job_budget=job_budget.snapshot(
                               *_running_cost(executions)))
                rescue["status"] = "budget_exhausted"
                run["rescue"] = rescue
                if checkpoint:
                    try:
                        checkpoint.interrupted(message)
                    except Exception:
                        pass
                _fold_early_execution_totals(run, executions)
                path = _save_terminal(run, cfg, history_runs, trace,
                                      cancel_check)
                raise RuntimeError(message + _saved_note(run, path))
            run["finisher"] = {
                "seconds": finisher.get("seconds"),
                "cost": finisher.get("estimated_cost_usd"),
                "status": finisher.get("status"),
            }
            _merge_loop_guard(run, finisher, "finisher")
            if _stop_reason(finisher) == "loop_stop":
                # The finisher is the last re-plan rung.  A loop there is
                # terminal: mark the run stopped, skip the review, and persist
                # the loop evidence even though this path raises.
                rescue.update(
                    finisher_status=finisher.get("status"),
                    finisher_error=(finisher.get("error") or "")[:1000] or None,
                    status="stopped",
                )
                run["rescue"] = rescue
                run.update(
                    status="stopped", stop_reason="loop_stop",
                    phase="stopped", review_status="skipped",
                    phase_status={"phase": "stopped", "review": "skipped"},
                    status_detail=("loop guard stopped the finisher after "
                                   "repeated work; review skipped"),
                    error=("loop guard stopped the finisher after repeated "
                           "work; review skipped"))
                _finalize_loop_guard(run, workspace)
                if checkpoint:
                    try:
                        checkpoint.interrupted(run["error"])
                    except Exception:
                        pass
                _fold_early_execution_totals(run, executions)
                path = _save_terminal(run, cfg, history_runs, trace,
                                      cancel_check)
                raise RuntimeError(run["error"] + _saved_note(run, path))
            rescue.update(
                finisher_status=finisher.get("status"),
                finisher_error=(finisher.get("error") or "")[:1000] or None,
            )
            primary_outputs = _union_files(review_scope, finisher.get("output_files"))
            if finisher.get("status") == "ok":
                # Only non-empty files written by the finisher count. The
                # builder's existing candidate must not make a no-op (or
                # empty-file) finisher look like a successful rescue.
                finisher_deliverables = _rescue_candidates(
                    workspace, finisher.get("output_files"))
                review_scope = finisher_deliverables or candidates
                if finisher_deliverables:
                    run["rescued"] = True
                    rescue["status"] = "ok"
                else:
                    rescue["status"] = "no_deliverable"
            else:
                rescue["status"] = "finisher_error"
            run["rescue"] = rescue
            if checkpoint:
                try:
                    checkpoint.finish(
                        "rescue",
                        status=_checkpoint_status(finisher.get("status")),
                        files=finisher.get("output_files") or [],
                        rescued=bool(run.get("rescued")),
                        seconds=finisher.get("seconds"),
                        cost=finisher.get("estimated_cost_usd"),
                        session_id=finisher.get("transport_session_id"),
                        error=(finisher.get("error") or "")[:500] or None,
                    )
                except Exception:
                    pass

            if not run["rescued"]:
                totals = _sum_executions(executions)
                run.update(totals)
                run["output_files"] = sorted(primary_outputs)
                if _is_no_balance(finisher):
                    run["status"] = "no_balance"
                    run["error"] = provider_error_message(
                        finisher, cfg, role="builder")
                else:
                    run["status"] = "error"
                    run["error"] = (
                        "Builder stopped early (%s); finisher failed: %s"
                        % (stop_reason, finisher.get("error") or "no deliverable"))
                if _note_agent_limit(run, executions):
                    try:
                        concurrency.invalidate(cfg)
                    except Exception:
                        pass
                if checkpoint:
                    try:
                        checkpoint.interrupted(run.get("error") or "builder failed")
                    except Exception:
                        pass
                _fold_early_execution_totals(run, executions)
                path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
                if skill_key and lesson_signal(run):
                    try:
                        lesson = distill_lesson(run)
                        if lesson:
                            append_lesson(skill_key, lesson, cfg, run_id=run["id"])
                    except Exception:
                        pass
                raise RuntimeError("%s%s" % (run["error"], _saved_note(run, path)))

            # Rescue succeeded: the finisher's answer is this run's answer, and
            # the review loop below continues exactly as for a normal builder.
            _apply_execution(run, finisher, include_outputs=False)
            run.update(
                status="ok_rescued",
                output_files=sorted(_union_files(primary_outputs,
                                                 finisher.get("output_files") or [])),
                tools_used=_merge_tools(builder, finisher),
                events=int(builder.get("events") or 0) + int(finisher.get("events") or 0),
                session_logs=_union_files(builder.get("session_logs"),
                                          finisher.get("session_logs")),
                stalled=bool(builder.get("stalled")),
                stalled_step=builder.get("stalled_step"),
                stall_elapsed=builder.get("stall_elapsed"),
                timed_out=bool(builder.get("timed_out")),
                stop_reason=stop_reason,
                seconds=round(time.time() - overall_started, 1),
            )
            if not finisher.get("answer") and builder.get("answer"):
                run["answer"] = builder.get("answer")
        else:
            run["rescue"] = rescue
            if _note_agent_limit(run, executions):
                try:
                    concurrency.invalidate(cfg)
                except Exception:
                    pass
            totals = _sum_executions(executions)
            run.update(totals)
            run["status"] = "error"
            if job_budget.time_exceeded():
                run["status"] = "deadline_exceeded"
                run["stop_reason"] = "deadline"
                run["error"] = "whole-job deadline reached during the builder"
            elif job_budget.cost_exceeded(
                    *_running_cost(executions)) and job_budget.max_cost_usd is not None:
                run["status"] = "budget_exceeded"
                run["stop_reason"] = "budget"
                run["error"] = ("whole-job cost budget reached (or cost unknown) "
                                "during the builder")
            elif stop_reason in ("stalled", "time_limit") and not candidates:
                run["error"] = ("%s; no usable output files were left to rescue"
                                % (builder.get("error") or "builder stopped early"))
            if checkpoint:
                try:
                    checkpoint.interrupted(run.get("error") or "builder stopped")
                except Exception:
                    pass
            _fold_early_execution_totals(run, executions)
            path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
            if skill_key and lesson_signal(run):
                try:
                    lesson = distill_lesson(run)
                    if lesson:
                        append_lesson(skill_key, lesson, cfg, run_id=run["id"])
                except Exception:
                    pass
            raise RuntimeError("Harness run failed (exit %s): %s%s"
                               % (builder.get("exit_code"),
                                  run.get("error") or builder.get("error"),
                                  _saved_note(run, path)))

    # ---------------------------------------------------------------- live scaling
    # After the first builder wave, score the candidates against the brief. If
    # they are weak and the whole-job time/cost budget allows it, add a bounded
    # extra wave with new approaches. The decision and reason are recorded.
    try:
        threshold = float(args.get("live_scaling_threshold",
                                   getattr(cfg, "live_scaling_threshold", 7.0)))
    except (TypeError, ValueError):
        threshold = 7.0
    try:
        max_extra = int(args.get("live_scaling_max_extra_waves",
                                 getattr(cfg, "live_scaling_max_extra_waves", 2)))
    except (TypeError, ValueError):
        max_extra = 2
    scaling_enabled = bool(
        args.get("live_scaling", getattr(cfg, "live_scaling", True))
        and (quality or independent)
        and int(run.get("subagents") or 0) > 0
        and int(run.get("subagents") or 0) <= _run_max_explicit(run, cfg))
    scaling_state = {
        "enabled": scaling_enabled,
        "threshold": threshold,
        "max_extra_waves": max(0, max_extra),
        "extra_waves_used": 0,
        "decisions": [],
    }
    try:
        if scaling_enabled:
            wave_number = 1
            while True:
                current_files = _deliverable_files(workspace, review_scope)
                candidates = _scaling_candidates(workspace, current_files,
                                                 run.get("answer"))
                scored = scaling.score_candidates(candidates, prompt,
                                                  threshold=threshold)
                spent_now, known_now = _running_cost(executions)
                decision = scaling.plan_extra_wave(
                    wave_number, scaling_state["max_extra_waves"], candidates, prompt,
                    threshold=threshold,
                    elapsed_seconds=job_budget.elapsed(),
                    deadline_seconds=job_budget.max_seconds,
                    cost_usd=spent_now, budget_usd=job_budget.max_cost_usd,
                    cost_known=known_now,
                    concurrency=child_concurrency)
                entry = {
                    "wave": wave_number,
                    "score": scored.get("score"),
                    "weak": bool(scored.get("weak")),
                    "threshold": threshold,
                    "added": False,
                    "reason": decision.get("reason"),
                    "approaches": list(decision.get("approaches") or []),
                    "per_candidate": scored.get("per_candidate"),
                }
                scaling_state["decisions"].append(entry)
                if progress_cb:
                    try:
                        progress_cb("live scaling wave %d: %s" % (
                            wave_number, decision.get("reason")))
                    except Exception:
                        pass
                if trace:
                    trace.event("scaling", "decision", wave=wave_number,
                                score=scored.get("score"),
                                weak=bool(scored.get("weak")),
                                add=bool(decision.get("add")),
                                reason=decision.get("reason"))
                if not decision.get("add"):
                    break
                wave_number = int(decision.get("wave") or wave_number + 1)
                extra_prompt = (prompt + "\n\n"
                                + scaling.extra_wave_instructions(
                                    prompt, candidates, wave_number))
                extra_task = build_harness_task(
                    extra_prompt, int(run.get("subagents") or 0),
                    "live-scaling extra wave with new approaches",
                    skill=skill, quality=quality, quality_rounds=rounds,
                    concurrency=child_concurrency,
                    independent_review=independent, render_hint=render_hint,
                    task_type=run.get("task_type"),
                    builder_practices=(run.get("builder_practices")
                                       or {}).get("enabled", True),
                    vendor=task_vendor)
                extra_limit = job_budget.phase_limit(limit)
                if extra_limit is not None and extra_limit <= 0:
                    entry["reason"] = ("live scaling stopped: whole-job deadline "
                                       "left no time for wave %d" % wave_number)
                    break
                # Begin the wave checkpoint before admission.  A refusal is a
                # real interruption of this wave: with no running phase,
                # ``interrupted()`` would be a no-op and the phase would never
                # appear in the resume manifest at all.
                if checkpoint:
                    try:
                        checkpoint.begin("live-wave-%d" % wave_number)
                    except Exception:
                        pass
                _wave_single = _single_worker_for_target(
                    builder_target, max(1, int(run.get("subagents") or 1)))
                _wave_workers = ([_wave_single]
                                 if _wave_single is not None else [])
                _wave_estimate = (_worker_phase_estimate(
                    cfg, _wave_workers, max(1, int(run.get("subagents") or 1)),
                    extra_limit, "live-wave") if _wave_workers else None)
                wave_admission = _cost_admit(
                    run, cfg, cost_ledger, "live-wave",
                    max(1, int(run.get("subagents") or 1)), extra_limit,
                    job_budget, estimate=_wave_estimate)
                if wave_admission and wave_admission.get("error"):
                    entry["reason"] = (
                        "live scaling stopped: cost admission refused wave %d "
                        "(%s)" % (wave_number, wave_admission["error"]))
                    run["status"] = "budget_exceeded"
                    run["stop_reason"] = "budget"
                    run["status_detail"] = status_mod.STATUS_MEANING[
                        "budget_exceeded"]
                    run["error"] = entry["reason"]
                    if checkpoint:
                        try:
                            checkpoint.interrupted(entry["reason"])
                        except Exception:
                            pass
                    break
                entry["added"] = True
                entry["limit_seconds"] = extra_limit
                _persist(run, cfg, "live-wave-%d" % wave_number)
                if trace:
                    trace.event("live-wave-%d" % wave_number, "start",
                                limit_seconds=extra_limit,
                                approaches=entry.get("approaches"))
                wave_guard = None
                wave_live_cb = None
                wave_prior, _wave_known = _guard_prior(
                    wave_admission, *_running_cost(executions))
                if job_budget.max_cost_usd is not None:
                    wave_guard = budget_mod.LiveCostGuard(
                        limit=job_budget.max_cost_usd,
                        reserved=(wave_admission or {}).get(
                            "estimate", {}).get("cost_usd") or 0.0,
                        prior_committed=wave_prior,
                        prior_known=_wave_known,
                        model=getattr(cfg, "dsh_model", None))

                    wave_live_cb = _worker_usage_observer(
                        cfg, wave_guard, builder_target)
                extra = _execute_once(
                    cfg, workspace, extra_task, limit=extra_limit,
                    progress_cb=progress_cb, label="wave %d builder" % wave_number,
                    exclude_logs=used_logs, policy=scaling_policy,
                    add_dirs=run["add_dirs"], transport_name=run["transport"],
                    cancel_check=cancel_check, live_usage_cb=wave_live_cb,
                    mimo_variant=args.get("mimo_variant"),
                    model_spec=builder_target, role="builder",
                    contributor_ok=job_contributor_ok,
                    whole_job_limit=job_budget.max_seconds)
                executions.append(extra)
                used_logs.update(extra.get("session_logs") or [])
                _cost_settle(run, cost_ledger, "live-wave", extra, job_budget,
                             operation_id=(wave_admission or {}).get(
                                 "reservation", {}).get("id"))
                scaling_state["extra_waves_used"] += 1
                run["live_scaling"] = scaling_state
                # A live-scaling wave extends the builder; it must not replace
                # the run's terminal status. In particular a failed extra wave
                # after a successful rescue used to overwrite ``ok_rescued``
                # with ``error`` even though the finisher's deliverables and the
                # independent review were fine.
                if extra.get("status") == "ok":
                    merged = sorted(_union_files(review_scope,
                                                 extra.get("output_files") or []))
                else:
                    merged = list(review_scope)
                review_scope = merged
                run["output_files"] = sorted(_union_files(
                    run.get("output_files") or [], merged))
                entry["error"] = (api.redact_secrets(extra.get("error") or "")
                                  or None)
                if extra.get("status") == "ok" and extra.get("answer"):
                    run["answer"] = extra.get("answer")
                entry["status"] = extra.get("status")
                entry["seconds"] = extra.get("seconds")
                entry["cost"] = extra.get("estimated_cost_usd")
                spent_now, known_now = _running_cost(executions)
                run["job_budget"] = job_budget.snapshot(spent_now, known_now)
                if trace:
                    trace.event("live-wave-%d" % wave_number, "finish",
                                status=extra.get("status"),
                                seconds=extra.get("seconds"),
                                output_files=len(extra.get("output_files") or []))
                _persist(run, cfg, "live-wave-%d_done" % wave_number)
                if (str(extra.get("stop_reason")) == "budget"
                        or (wave_guard is not None and wave_guard.exceeded)):
                    message = ("live cost usage crossed the whole-job ceiling; "
                               "the extra wave was stopped at an event boundary")
                    run["status"] = "budget_exceeded"
                    run["stop_reason"] = "budget"
                    run["status_detail"] = status_mod.STATUS_MEANING[
                        "budget_exceeded"]
                    run["error"] = message
                    entry["reason"] = message
                    if checkpoint:
                        try:
                            checkpoint.interrupted(message)
                        except Exception:
                            pass
                    break
                if checkpoint:
                    try:
                        checkpoint.finish(
                            "live-wave-%d" % wave_number,
                            status=_checkpoint_status(extra.get("status")),
                            files=extra.get("output_files") or [],
                            seconds=extra.get("seconds"),
                            cost=extra.get("estimated_cost_usd"),
                            session_id=extra.get("transport_session_id"),
                            error=(extra.get("error") or "")[:500] or None,
                        )
                    except Exception:
                        pass
                if extra.get("status") != "ok":
                    entry["reason"] = ("extra wave failed: %s"
                                       % (extra.get("error") or "no final answer"))
                    break
                if _stop_reason_from_execution(extra) == "cancelled":
                    run["cancelled"] = True
                    break
                if job_budget.time_exceeded() or job_budget.cost_exceeded(
                        *_running_cost(executions)):
                    break
    except Exception as exc:
        scaling_state["error"] = api.redact_secrets(str(exc))
    run["live_scaling"] = scaling_state

    if (run.get("status") == "budget_exceeded"
            or run.get("stop_reason") == "budget"):
        # Admission refusal and a live budget stop are terminal for the job.
        # Do not fall through to the reviewer/revision loop: both are paid
        # phases and the ceiling is already crossed (or unprovable).
        message = (run.get("error")
                   or "live scaling crossed the whole-job budget; stopping")
        run["status"] = "budget_exceeded"
        run["stop_reason"] = "budget"
        run["status_detail"] = status_mod.STATUS_MEANING["budget_exceeded"]
        run["error"] = message
        run["job_budget"] = job_budget.snapshot(*_running_cost(executions))
        if checkpoint:
            try:
                checkpoint.interrupted(message)
            except Exception:
                pass
        _fold_early_execution_totals(run, executions)
        path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
        raise RuntimeError(message + _saved_note(run, path))

    deliverable_files = _deliverable_files(workspace, review_scope)
    if plan_mode != "off":
        deliverable_files = [name for name in deliverable_files
                             if str(name).replace("\\", "/") != plan_path]

    if (builder_before is None
            and (args.get("_prior_builder") is not None
                 or args.get("_resume_from"))):
        builder_before = _load_gate_baseline(
            cfg, str(args.get("_source_run_id") or run["id"]))

    # ------------------------------------------------------------ F2 plan contract
    plan_result = None
    if plan_mode != "off":
        plan_module = _feature_module("plan_contract")
        if plan_module is None:
            plan_result = {
                "schema": 1, "status": "skipped", "mode": plan_mode,
                "path": plan_path, "reason": "plan_module_missing",
                "mismatches": [], "mismatch_count": 0, "truncated": False,
                "blocking": False, "blocking_defect": None,
                "note": "plan: skipped (module unavailable)",
            }
        elif builder_before is None or builder_started_ts is None:
            plan_result = {
                "schema": 1, "status": "skipped", "mode": plan_mode,
                "path": plan_path, "reason": "resume_without_baseline",
                "mismatches": [], "mismatch_count": 0, "truncated": False,
                "blocking": False, "blocking_defect": None,
                "note": "plan: skipped (resume without baseline)",
            }
        else:
            try:
                plan_result = plan_module.check_plan_contract(
                    workspace, cfg, run, builder_before, plan_after or {},
                    builder_started_ts, run.get("task_type"))
            except Exception as exc:
                plan_result = {
                    "schema": 1, "status": "skipped", "mode": plan_mode,
                    "path": plan_path,
                    "reason": "plan_check_error: %s" % api.redact_secrets(
                        str(exc))[:200],
                    "mismatches": [], "mismatch_count": 0, "truncated": False,
                    "blocking": False, "blocking_defect": None,
                    "note": "plan: skipped (check error)",
                }
        run["plan"] = plan_result
        try:
            pipeline_mod = _feature_module("pipeline")
            if pipeline_mod is not None and (workspace / plan_path).is_file():
                pipeline_mod.note_plan(run, str(workspace / plan_path))
        except Exception:
            pass

    # ------------------------------------------------------------ F1 gate
    gate_blocked = None
    gate_record = None
    gate_evidence_text = ""
    if independent:
        gate_module = _feature_module("gate")
        if gate_module is None:
            gate_record = {
                "verdict": "skipped", "reason": "gate_module_missing",
                "checks": [], "revisions": [], "revision_rounds": 0,
                "blocked_review": False, "gate_error": None,
            }
            run["deterministic_gate"] = gate_record
            _persist(run, cfg, "gate")
        else:
            try:
                max_gate_revisions = max(
                    0, int(cfg.get("gate_max_revisions", 2) or 0))
            except (TypeError, ValueError):
                max_gate_revisions = 2
            saved_gate = None
            if (args.get("_prior_builder") is not None
                    or args.get("_resume_from")):
                try:
                    saved_gate = (find_run(
                        str(args.get("_source_run_id") or run["id"]),
                        cfg)[0] or {}).get("deterministic_gate")
                except Exception:
                    saved_gate = None
            gate_revisions = []
            gate_revision_rounds = 0
            if isinstance(saved_gate, dict):
                gate_revisions = [item for item in (
                    saved_gate.get("revisions") or []) if isinstance(item, dict)]
                try:
                    gate_revision_rounds = max(
                        0, int(saved_gate.get("revision_rounds") or 0))
                except (TypeError, ValueError):
                    gate_revision_rounds = 0
            if checkpoint:
                try:
                    checkpoint.begin("gate")
                except Exception:
                    pass
            _persist(run, cfg, "gate")
            while True:
                if saved_gate is not None:
                    saved_verdict = str(
                        saved_gate.get("verdict") or "").lower()
                    try:
                        current_tree = review_context.tree_digest(
                            workspace).get("sha256")
                    except Exception:
                        current_tree = None
                    if (saved_verdict in ("passed", "skipped")
                            and current_tree
                            and saved_gate.get("tree_sha256") == current_tree):
                        gate_record = dict(saved_gate)
                        gate_record["reused"] = True
                        run["deterministic_gate"] = gate_record
                        break
                    saved_gate = None
                # The gate needs the PRE-builder snapshot to find the lines the
                # builder changed for the secret scan. Its own lint/test checks
                # snapshot the tree themselves for mutation detection.
                gate_before = (builder_before if builder_before is not None
                               else safety.snapshot_workspace(workspace))
                gate_record, gate_exc = _call_closed_handle_safe(
                    lambda: gate_module.run_gate(
                        cfg, workspace, run, phase="pre_review",
                        before=gate_before))
                if gate_exc is not None:
                    gate_record = {
                        "verdict": "error", "checks": [],
                        "gate_error": api.redact_secrets(
                            str(gate_exc))[:500],
                        "blocked_review": True,
                        "gate_error_class": (
                            "closed_handle"
                            if _is_closed_handle_error(gate_exc) else "gate"),
                    }
                if not isinstance(gate_record, dict):
                    gate_record = {
                        "verdict": "error", "checks": [],
                        "gate_error": "gate returned a non-dict result",
                        "blocked_review": True,
                    }
                gate_record["revision_rounds"] = gate_revision_rounds
                gate_record["revisions"] = list(gate_revisions)
                run["deterministic_gate"] = gate_record
                _persist(run, cfg, "gate")
                verdict = str(gate_record.get("verdict") or "").lower()
                if verdict in ("passed", "skipped"):
                    break
                if verdict == "error":
                    # A closed-handle/stream fault in the gate's own execution
                    # is an infrastructure failure, not a deliverable defect:
                    # degrade to an unreviewed success instead of a job error.
                    if (str(gate_record.get("gate_error_class")) ==
                            "closed_handle"):
                        gate_blocked = "degraded"
                    else:
                        gate_blocked = "error"
                    break
                if gate_revision_rounds >= max_gate_revisions:
                    gate_blocked = "failed"
                    break
                try:
                    defects, fixes = gate_module.synthetic_defects(gate_record)
                except Exception:
                    defects, fixes = (
                        ["deterministic gate failed: %s" % (
                            gate_record.get("gate_error") or "see evidence")],
                        ["fix the failing gate check and re-run the local tests"])
                if not defects:
                    defects = ["deterministic gate failed"]
                if not fixes:
                    fixes = ["fix the failing gate check and re-run the local tests"]
                gate_revision_rounds += 1
                rev_label = "gate revision %d" % gate_revision_rounds
                try:
                    rev_failure_note, rev_failure_details = _failure_note_for(
                        run.get("task_type"), cfg)
                    if rev_failure_details:
                        run["failure_notes"] = rev_failure_details
                    revision_task = build_revision_task(
                        prompt, deliverable_files, fixes, defects, skill=skill,
                        quality_target=DEFAULT_QUALITY_TARGET,
                        round_no=gate_revision_rounds,
                        task_type=run.get("task_type"),
                        builder_practices=(run.get("builder_practices")
                                           or {}).get("enabled", True),
                        plan_block=(_revision_plan_block(plan_path)
                                    if plan_mode != "off" else None),
                        failure_note=rev_failure_note or None)
                except Exception as exc:
                    gate_blocked = "error"
                    gate_record["gate_error"] = (
                        "could not build the gate revision task: %s"
                        % api.redact_secrets(str(exc))[:300])
                    break
                _single = _single_worker_for_target(
                    crosscheck_crew_target or builder_target,
                    max(1, int(run.get("subagents") or 1)))
                _rev_workers = [_single] if _single is not None else []
                _rev_estimate = (_worker_phase_estimate(
                    cfg, _rev_workers,
                    max(1, int(run.get("subagents") or 1)),
                    job_budget.phase_limit(limit),
                    "gate-revision") if _rev_workers else None)
                rev_admission = _cost_admit(
                    run, cfg, cost_ledger, "gate-revision",
                    max(1, int(run.get("subagents") or 1)),
                    job_budget.phase_limit(limit), job_budget,
                    estimate=_rev_estimate)
                if rev_admission and rev_admission.get("error"):
                    message = ("cost admission refused the gate revision: %s"
                               % rev_admission["error"])
                    run["status"] = "budget_exceeded"
                    run["stop_reason"] = "budget"
                    run["status_detail"] = status_mod.STATUS_MEANING[
                        "budget_exceeded"]
                    run["error"] = message
                    gate_blocked = "error"
                    gate_record["gate_error"] = message
                    break
                if checkpoint:
                    try:
                        checkpoint.begin("gate")
                    except Exception:
                        pass
                _persist(run, cfg, "gate")
                if trace:
                    trace.event("gate", "revision_start",
                                round=gate_revision_rounds,
                                fixes=len(fixes))
                revision = None
                revision_attempts = 0
                for _attempt in range(2):
                    if _attempt:
                        retry_seconds = job_budget.phase_limit(limit)
                        if retry_seconds == 0.0:
                            revision = {"status": "error", "stop_reason": "deadline",
                                        "error": "whole-job deadline reached before gate revision retry"}
                            break
                        retry_agents = max(1, int(run.get("subagents") or 1))
                        retry_estimate = (_worker_phase_estimate(
                            cfg, _rev_workers, retry_agents, retry_seconds, "gate-revision")
                            if _rev_workers else None)
                        rev_admission = _cost_admit(
                            run, cfg, cost_ledger, "gate-revision", retry_agents,
                            retry_seconds, job_budget, estimate=retry_estimate)
                        if rev_admission and rev_admission.get("error"):
                            revision = dict(
                                revision, stop_reason="budget",
                                error=("cost admission refused the gate revision retry: %s"
                                       % rev_admission["error"]))
                            break
                    launch_limit = job_budget.phase_limit(limit)
                    if launch_limit == 0.0:
                        reservation_id = (rev_admission or {}).get("reservation", {}).get("id")
                        if reservation_id:
                            _cost_release(run, cost_ledger, "gate-revision",
                                          job_budget, reservation_id=reservation_id)
                        revision = {"status": "error", "stop_reason": "deadline",
                                    "error": "whole-job deadline reached before gate revision"}
                        break
                    rev_guard = None
                    rev_live_cb = None
                    if job_budget.max_cost_usd is not None:
                        rev_prior, _rev_known = _guard_prior(
                            rev_admission, *_running_cost(executions))
                        rev_guard = budget_mod.LiveCostGuard(
                            limit=job_budget.max_cost_usd,
                            reserved=(rev_admission or {}).get(
                                "estimate", {}).get("cost_usd") or 0.0,
                            prior_committed=rev_prior,
                            prior_known=_rev_known,
                            model=getattr(cfg, "dsh_model", None))

                        rev_live_cb = _worker_usage_observer(
                            cfg, rev_guard, crosscheck_crew_target or builder_target)
                    revision_attempts += 1
                    revision = _execute_once(
                        cfg, workspace, revision_task,
                        limit=launch_limit,
                        progress_cb=progress_cb,
                        label=(rev_label if revision_attempts == 1
                               else rev_label + " (retry)"),
                        exclude_logs=used_logs, policy=revision_policy,
                        add_dirs=run["add_dirs"],
                        transport_name=run["transport"],
                        cancel_check=cancel_check,
                        live_usage_cb=rev_live_cb,
                        mimo_variant=args.get("mimo_variant"),
                        model_spec=(crosscheck_crew_target
                                    or builder_target),
                        role="builder",
                        contributor_ok=job_contributor_ok,
                        whole_job_limit=job_budget.max_seconds)
                    executions.append(revision)
                    used_logs.update(revision.get("session_logs") or [])
                    _cost_settle(run, cost_ledger, "gate-revision", revision,
                                 job_budget,
                                 operation_id=(rev_admission or {}).get(
                                     "reservation", {}).get("id"))
                    rev_health = _health_record(
                        health_board, _phase_component(
                            "revision",
                            crosscheck_crew_target or builder_target,
                            cfg),
                        revision)
                    _health_attention(run, cfg, _phase_component(
                    "revision",
                    crosscheck_crew_target or builder_target, cfg),
                rev_health)
                    if (str(revision.get("status")) == "ok"
                            or revision.get("stop_reason") == "budget"
                            or (rev_guard is not None and rev_guard.exceeded)):
                        break
                    if _is_no_balance(revision):
                        break
                    if not _is_closed_handle_error(
                            str(revision.get("error") or "") + " " +
                            str(revision.get("stderr_tail") or "")):
                        break
                    if trace:
                        trace.event("gate", "revision_retry",
                                    round=gate_revision_rounds,
                                    reason="closed_handle")
                revision_entry = {
                    "round": gate_revision_rounds,
                    "label": rev_label,
                    "attempts": revision_attempts,
                    "status": revision.get("status"),
                    "seconds": revision.get("seconds"),
                    "cost": revision.get("estimated_cost_usd"),
                    "files": list(revision.get("output_files") or []),
                    "error": (api.redact_secrets(
                        str(revision.get("error") or ""))[:300] or None),
                }
                gate_revisions.append(revision_entry)
                gate_record["revisions"] = list(gate_revisions)
                run["deterministic_gate"] = gate_record
                if revision.get("stop_reason") == "deadline":
                    run.update(status="deadline_exceeded", stop_reason="deadline",
                               status_detail=status_mod.STATUS_MEANING["deadline_exceeded"],
                               error=revision["error"])
                    gate_blocked = "error"
                    gate_record["gate_error"] = revision["error"]
                    break
                if (str(revision.get("stop_reason")) == "budget"
                        or (rev_guard is not None and rev_guard.exceeded)):
                    message = (revision.get("error")
                               or "the gate revision reached the whole-job cost ceiling")
                    run["status"] = "budget_exceeded"
                    run["stop_reason"] = "budget"
                    run["status_detail"] = status_mod.STATUS_MEANING[
                        "budget_exceeded"]
                    run["error"] = message
                    gate_blocked = "error"
                    gate_record["gate_error"] = message
                    break
                run["output_files"] = sorted(_union_files(
                    run.get("output_files") or [],
                    revision.get("output_files") or []))
                deliverable_files = _deliverable_files(
                    workspace, _union_files(deliverable_files,
                                            revision.get("output_files") or []))
                if plan_mode != "off":
                    try:
                        plan_result = plan_module.check_plan_contract(
                            workspace, cfg, run, builder_before,
                            safety.snapshot_workspace(workspace),
                            builder_started_ts, run.get("task_type"))
                        run["plan"] = plan_result
                    except Exception:
                        pass
                if revision.get("status") != "ok":
                    failure_text = api.redact_secrets(
                        str(revision.get("error") or "unknown"))[:300]
                    if _is_closed_handle_error(
                            failure_text + " " +
                            str(revision.get("stderr_tail") or "")):
                        # One retry already happened above.  The builder's
                        # deliverables are intact, so a still-failing session
                        # handle must not become a fatal job error.
                        gate_blocked = "degraded"
                        gate_record["gate_error"] = (
                            "gate revision %d hit a closed-handle session "
                            "error after one retry: %s"
                            % (gate_revision_rounds, failure_text))
                        gate_record["gate_error_class"] = "closed_handle"
                        break
                    gate_blocked = "error"
                    gate_record["gate_error"] = (
                        "gate revision %d failed: %s"
                        % (gate_revision_rounds, failure_text))
                    if _is_no_balance(revision):
                        run["status"] = "no_balance"
                        run["error"] = provider_error_message(
                            revision, cfg, role="revision")
                    break
                if job_budget.time_exceeded():
                    run["status"] = "deadline_exceeded"
                    run["stop_reason"] = "deadline"
                    run["error"] = "whole-job deadline reached during a gate revision"
                    gate_blocked = "error"
                    break
                if trace:
                    trace.event("gate", "revision_finish",
                                round=gate_revision_rounds,
                                status=revision.get("status"),
                                seconds=revision.get("seconds"))
            run["deterministic_gate"] = gate_record
            if checkpoint:
                try:
                    checkpoint.finish(
                        "gate",
                        status=("interrupted" if gate_blocked == "error"
                                else ("failed" if gate_blocked else "done")),
                        verdict=gate_record.get("verdict"),
                        revision_rounds=gate_revision_rounds,
                        error=(gate_record.get("gate_error") or "")[:500] or None)
                except Exception:
                    pass
            if gate_blocked == "failed":
                run["status"] = "gate_failed"
                run["stop_reason"] = "gate_failed"
                run["review_status"] = "skipped"
                run["review_passed"] = False
                run["quality_score"] = None
                run["review_error"] = (
                    "deterministic gate failed after %d revision(s); the "
                    "reviewer was not called: %s"
                    % (gate_revision_rounds,
                       gate_record.get("gate_error") or "see gate evidence"))
                run["status_detail"] = status_mod.STATUS_MEANING.get(
                    "gate_failed", "deterministic gate failed; reviewer skipped.")
            elif gate_blocked == "error":
                # A deadline/budget/credit stop wins over the gate error: the
                # gate did not cause the stop, it only stopped running.
                if run.get("status") not in (
                        "budget_exceeded", "deadline_exceeded", "no_balance"):
                    run["status"] = "error"
                    run["stop_reason"] = "gate_error"
                    run["review_passed"] = False
                    run["error"] = (
                        "deterministic gate could not run: %s"
                        % (gate_record.get("gate_error") or "unknown error"))
                    run["status_detail"] = run["error"]
                run["review_status"] = "skipped"
            elif gate_blocked == "degraded":
                _apply_gate_degraded(run, gate_record)
                try:
                    gate_evidence_text = str(
                        gate_module.format_gate_evidence(gate_record) or "")
                except Exception:
                    gate_evidence_text = ""
                run["review_status"] = "skipped"
            else:
                try:
                    gate_evidence_text = str(
                        gate_module.format_gate_evidence(gate_record) or "")
                except Exception:
                    gate_evidence_text = ""
                run["review_status"] = "skipped"
            _persist(run, cfg, "gate")

    # Reviewer-facing browser evidence: console errors, failed requests and a
    # DOM summary. No Chrome means a recorded limitation, never a failed run.
    browser_evidence = None
    if (getattr(cfg, "browser_evidence", False)
            and render.is_visual(run.get("task_type"), skill_key)):
        try:
            browser_evidence = render.collect_evidence(cfg, workspace)
        except Exception as exc:
            browser_evidence = {
                "available": False,
                "reason": "evidence error: %s" % api.redact_secrets(str(exc)),
            }
        run["browser_evidence"] = browser_evidence
    if quality:
        # ``run["answer"]`` is the finisher's answer on a rescued run, not the
        # stopped builder's final text.
        run["self_score"] = extract_quality_score(workspace, run.get("answer"))
        run["quality_defects"] = _quality_defects(workspace)
        run["quality_fixes"] = _quality_fixes(workspace)
        report = workspace / "QUALITY_REPORT.md"
        if report.is_file():
            run["quality_report"] = str(report)
        else:
            run["quality_report_missing"] = True
    else:
        run["self_score"] = None

    # ------------------------------------------------------- crosscheck gate
    crosscheck_record = None
    crosscheck_failed = False
    if cc and not gate_blocked:
        crosscheck_started = time.time()
        try:
            gate_module = gate_module if "gate_module" in dir() else _feature_module("gate")
            record = crosscheck_mod.new_record(cc, run.get("id"))
            record["job_id"] = run.get("id")
            plan_info = crosscheck_mod.plan_parts(workspace, cfg)
            record["plan"] = {
                "status": plan_info.get("status"),
                "parts": len(plan_info.get("parts") or []),
                "errors": list(plan_info.get("errors") or []),
                "sha256": plan_info.get("sha256"),
            }

            def _crosscheck_refresh(record, plan_info):
                # Re-read the plan on every refresh: a fix round may
                # itself repair PLAN.json (e.g. disjoint write sets),
                # and judging later rounds by the pre-build snapshot
                # would keep plan_invalid (score 0.0) even after the
                # repair landed -- the fix could never clear the gate.
                plan_info = crosscheck_mod.plan_parts(workspace, cfg)
                record["plan"] = {
                    "status": plan_info.get("status"),
                    "parts": len(plan_info.get("parts") or []),
                    "errors": list(plan_info.get("errors") or []),
                    "sha256": plan_info.get("sha256"),
                }
                artifact = crosscheck_mod.load_artifact(workspace)
                record = crosscheck_mod.merge_artifact(
                    record, artifact.get("data") or {})
                # Mixed teams: initial workers write per-vendor
                # evidence files from their isolated trees (merged to
                # the shared tree as approved files, never the shared
                # artifact).  Union them -- namespaced -- with (not
                # over) the record so far, before the single refresh,
                # so no vendor's evidence is lost to a last-writer-wins
                # read of one file.
                try:
                    _refresh_vendors = [
                        (w.get("provider") or w.get("vendor"))
                        for w in (run.get("original_workers") or run.get("workers") or [])
                        if isinstance(w, dict)]
                    if _refresh_vendors:
                        _vendor_union = _collect_vendor_evidence(
                            workspace, _refresh_vendors)
                        if _vendor_union:
                            _refresh_fallback = {
                                key: list(record.get(key) or [])
                                for key in ("parts", "crews", "findings",
                                            "requirements", "rounds",
                                            "rescues")}
                            record = crosscheck_mod.merge_artifact(
                                record,
                                crosscheck_mod.merge_vendor_artifacts(
                                    [_vendor_union, _refresh_fallback]))
                except Exception:
                    pass
                if plan_info.get("parts"):
                    by_id = {}
                    for item in record.get("parts") or []:
                        if isinstance(item, dict) and item.get("id"):
                            by_id[str(item.get("id"))] = dict(item)
                    parts = []
                    for planned in plan_info.get("parts") or []:
                        row = dict(planned)
                        extra = by_id.get(str(planned.get("id"))) or {}
                        # The connector owns crew pairing.  The artifact may
                        # report build status/rescue state, but it can never
                        # assign (and therefore self-check) its own crews.
                        for key in ("status", "rescued", "rescue_crew"):
                            if extra.get(key) not in (None, ""):
                                row[key] = extra[key]
                        parts.append(row)
                    crew_ids = crosscheck_mod.crews_for(len(parts), cc)
                    pairs = crosscheck_mod.pairing(parts, crew_ids, 1)
                    for part in parts:
                        pair = pairs.get(str(part.get("id")), {})
                        part["builder_crew"] = pair.get("builder")
                        part["checker_crew"] = pair.get("checker")
                    _crosscheck_tag_vendors(record, parts, pairs, run)
                    record["parts"] = parts
                    record["pairing"] = {
                        str(pid): {"builder": value.get("builder"),
                                   "checker": value.get("checker")}
                        for pid, value in pairs.items()
                    }
                crews = ["crew-%d" % index for index in
                         range(1, max(2, int(cc.get("crews") or 2)) + 1)]
                record["crews"] = [
                    {"id": crew_id,
                     "built": [str(p.get("id")) for p in record.get("parts") or []
                               if p.get("builder_crew") == crew_id],
                     "checked": [str(p.get("id")) for p in record.get("parts") or []
                                 if p.get("checker_crew") == crew_id]}
                    for crew_id in crews
                ]
                record = crosscheck_mod.apply_rescue(
                    record, run.get("rescue"), bool(run.get("rescued")))
                tests = crosscheck_mod.tests_from_gate(gate_record)
                if tests.get("status") == "smoke_failed":
                    smoke = crosscheck_mod.run_smoke(workspace)
                    tests = crosscheck_mod.tests_from_gate(
                        gate_record, smoke_ok=bool(smoke.get("ok")))
                    tests["smoke"] = {
                        "ok": bool(smoke.get("ok")),
                        "exit": smoke.get("exit"),
                        "tail": crosscheck_mod._truncate(
                            smoke.get("tail"), 800),
                    }
                record["tests"] = tests
                brief_reqs = crosscheck_mod.brief_requirements(prompt)
                record["brief_requirements"] = brief_reqs
                kept, dropped, verification = crosscheck_mod.verify_findings(
                    record.get("findings"), workspace)
                record["findings"] = kept + dropped
                record["verification"] = verification
                record["raw_findings"] = verification.get("raw_findings")
                record["false_alarm_filtered"] = verification.get(
                    "false_alarm_filtered")
                record["unverified_findings"] = verification.get("unverified")
                evaluation = crosscheck_mod.evaluate(
                    record.get("parts"), record.get("findings"),
                    record.get("requirements"), tests,
                    record.get("rescues"),
                    threshold=cc.get("threshold", 10.0),
                    brief_count=len(brief_reqs),
                    brief_items=brief_reqs,
                    plan_status=plan_info.get("status"),
                    plan_errors=plan_info.get("errors"))
                return record, evaluation

            record, evaluation = _crosscheck_refresh(record, plan_info)
            record = crosscheck_mod.record_round(record, evaluation, None, 1,
                                                 "build")
            round_no = 1
            plan_repairs = 0
            record["plan_repairs"] = plan_repairs
            while crosscheck_mod.loop_decision(
                    round_no, evaluation, cc,
                    plan_repairs=plan_repairs) == "fix":
                if job_budget.time_exceeded():
                    break
                round_no += 1
                if str((record.get("plan") or {}).get("status") or "") != "ok":
                    plan_repairs += 1
                    record["plan_repairs"] = plan_repairs
                fix_task = crosscheck_mod.build_fix_task(
                    cc, record, evaluation, round_no, prompt)
                # Per-vendor fix rounds for mixed jobs (brief 3.15.1
                # A.17/P): a fix round must never process both vendors'
                # parts in one environment.  Each vendor fixes ONLY its
                # own parts with its own target, at the same time; the
                # evidence is combined below for the single independent
                # review.  Non-mixed runs keep today's single path.
                vendor_groups = _xcheck_require_groups(record, run)
                single_vendor = None
                fix_rounds = []
                if vendor_groups is not None and len(vendor_groups) > 1:
                    for vendor, agents, vparts, vfindings in vendor_groups:
                        if not _crosscheck_group_has_open(
                                vparts, vfindings):
                            continue
                        task_v, _artifact_v = _crosscheck_vendor_fix_task(
                            cc, record, evaluation, round_no, prompt,
                            vendor, vparts, vfindings)
                        try:
                            exec_v = _mixed_worker_target(
                                cfg, {"provider": vendor, "vendor": vendor,
                                      "agents": agents}, {})
                        except Exception as exc:
                            raise MixedJobUnsplittable(
                                "refused: crosscheck fix target resolution "
                                "failed for vendor %r: %s" % (vendor, exc))
                        if (not isinstance(exec_v, (tuple, list))
                                or len(exec_v) != 4
                                or exec_v[0] is None):
                            raise MixedJobUnsplittable(
                                "refused: crosscheck fix target resolution "
                                "failed for vendor %r: no target"
                                % (vendor,))
                        fix_rounds.append(
                            (vendor, agents, task_v, tuple(exec_v)))
                if not fix_rounds:
                    # Single-environment round: the builder target, or the
                    # one owning vendor's target when affinity is known
                    # (a mixed job whose parts all map to one vendor still
                    # fixes inside that vendor's environment).
                    single_target = (crosscheck_crew_target
                                     or builder_target)
                    single_exec = single_target
                    if vendor_groups is not None and len(vendor_groups) == 1:
                        single_vendor = vendor_groups[0][0]
                        try:
                            _only_exec = _mixed_worker_target(
                                cfg, {"provider": vendor_groups[0][0],
                                      "vendor": vendor_groups[0][0],
                                      "agents": vendor_groups[0][1]},
                                {})
                        except Exception as exc:
                            raise MixedJobUnsplittable(
                                "refused: crosscheck fix target resolution "
                                "failed for vendor %r: %s"
                                % (vendor_groups[0][0], exc))
                        if (not isinstance(_only_exec, (tuple, list))
                                or len(_only_exec) != 4
                                or _only_exec[0] is None):
                            raise MixedJobUnsplittable(
                                "refused: crosscheck fix target resolution "
                                "failed for vendor %r: no target"
                                % (vendor_groups[0][0],))
                        single_exec = tuple(_only_exec)
                    fix_rounds = [(None,
                                   max(1, int(run.get("subagents") or 1)),
                                   fix_task, single_exec)]
                round_admissions = []
                admissions_ok = True
                for _vendor, _agents, _task, _target in fix_rounds:
                    _xc_agents = max(1, int(_agents or 1))
                    _xc_target = (_target[0] if isinstance(
                        _target, (tuple, list)) else _target)
                    _xc_single = _single_worker_for_target(
                        _xc_target, _xc_agents)
                    if _xc_single is not None:
                        _xc_workers = [_xc_single]
                    elif _vendor:
                        _xc_workers = [{"provider": _vendor, "vendor": _vendor,
                                        "agents": _xc_agents}]
                    else:
                        _xc_workers = []
                    _xc_estimate = (_worker_phase_estimate(
                        cfg, _xc_workers, _xc_agents,
                        job_budget.phase_limit(limit), "crosscheck")
                        if _xc_workers else None)
                    round_admission = _cost_admit(
                        run, cfg, cost_ledger, "crosscheck",
                        max(1, int(_agents or 1)),
                        job_budget.phase_limit(limit), job_budget,
                        estimate=_xc_estimate)
                    if round_admission and round_admission.get("error"):
                        run["status"] = "budget_exceeded"
                        run["stop_reason"] = "budget"
                        run["error"] = ("cost admission refused crosscheck "
                                        "round %d: %s"
                                        % (round_no,
                                           round_admission["error"]))
                        admissions_ok = False
                        break
                    round_admissions.append(round_admission)
                if not admissions_ok:
                    break
                if checkpoint:
                    try:
                        checkpoint.begin("crosscheck")
                    except Exception:
                        pass
                _persist(run, cfg, "crosscheck-%d" % round_no)
                if trace:
                    trace.event("crosscheck", "fix_start", round=round_no,
                                score=evaluation.get("score"))
                def _record_fix_proc(proc, _round_no=round_no):
                    # Same durable typed registration as the mixed
                    # dispatch: the cancel path verifies identity and
                    # ownership before tree-killing.  The persist is
                    # synchronous -- a kill between spawn and the next
                    # throttled status write must still find the
                    # registration, or the fix tree escapes cancel.
                    # Cancel race (mirrors the dispatch recorder): when
                    # detached cancel already wrote its intent marker, do
                    # NOT register -- stop the just-spawned tree at once
                    # so it cannot outlive the cancellation.
                    try:
                        try:
                            from . import jobs as _jobs_fix_mod
                        except Exception:
                            try:
                                import jobs as _jobs_fix_mod
                            except Exception:
                                _jobs_fix_mod = None
                        _fix_intent = None
                        if (isinstance(run, dict) and run.get("id")
                                and _jobs_fix_mod is not None
                                and hasattr(_jobs_fix_mod,
                                            "_cancel_intent_present")):
                            _fix_dir = getattr(cfg, "jobs_dir", None)
                            if hasattr(cfg, "get"):
                                try:
                                    _fix_dir = cfg.get("jobs_dir",
                                                       _fix_dir)
                                except TypeError:
                                    pass
                            if _fix_dir:
                                _fix_intent = Path(str(_fix_dir)) / (
                                    str(run["id"]) + ".status.json")
                        if (_fix_intent is not None
                                and _jobs_fix_mod._cancel_intent_present(
                                    _fix_intent)):
                            try:
                                _fp = int(getattr(proc, "pid", 0) or 0)
                            except Exception:
                                _fp = 0
                            if _fp:
                                try:
                                    platforms.terminate_tree(
                                        _fp, timeout=2.0)
                                except Exception:
                                    try:
                                        proc.kill()
                                    except Exception:
                                        pass
                            return
                    except Exception:
                        pass
                    try:
                        entry = _typed_vendor_entry(
                            proc, run, "crosscheck-fix-%d" % _round_no)
                        if entry is not None:
                            pids = run.get("vendor_pids")
                            if not isinstance(pids, list):
                                pids = []
                                run["vendor_pids"] = pids
                            if entry["pid"] not in [
                                    (item.get("pid")
                                     if isinstance(item, dict) else item)
                                    for item in pids]:
                                pids.append(entry)
                                _persist(
                                    run, cfg,
                                    "crosscheck-fix-%d-proc" % _round_no)
                    except Exception:
                        pass

                round_executions = [None] * len(fix_rounds)
                if len(fix_rounds) == 1:
                    _vendor, _agents, _task, _exec = fix_rounds[0]
                    _single_target, _single_transport, _single_bin, \
                        _single_force = _xcheck_unpack_exec(_exec, run)
                    # Pure single-environment fix (no vendor on either
                    # side): no sibling exists, so the shared workspace
                    # is safe and scoping would add refusal modes with
                    # no isolation gain.  Any vendor-attributed round
                    # still goes through a scoped checkout below.
                    _single_vendor = _vendor or single_vendor
                    _single_scoped = None
                    if _single_vendor is not None:
                        _single_scoped = _xcheck_scoped_checkout(
                            workspace, _single_vendor, round_no)
                    try:
                        round_executions[0] = _execute_once(
                            cfg, (_single_scoped or workspace), _task,
                            limit=job_budget.phase_limit(limit),
                            progress_cb=progress_cb,
                            label="crosscheck fix %d" % round_no,
                            exclude_logs=used_logs, policy=revision_policy,
                            add_dirs=run["add_dirs"],
                            transport_name=(_single_transport
                                            or run["transport"]),
                            cancel_check=cancel_check,
                            mimo_variant=args.get("mimo_variant"),
                            dsh_bin=_single_bin,
                            model_spec=_single_target,
                            force_dsh=bool(_single_force),
                            contributor_ok=job_contributor_ok,
                            proc_cb=_record_fix_proc,
                            whole_job_limit=job_budget.max_seconds)
                        if (_single_scoped is not None
                                and isinstance(round_executions[0], dict)
                                and round_executions[0].get(
                                    "status") == "ok"):
                            _xcheck_validate_and_merge(
                                _single_scoped, workspace, _single_vendor,
                                round_executions[0],
                                _xcheck_owned_files(vendor_groups,
                                                    _single_vendor))
                    finally:
                        if _single_scoped is not None:
                            try:
                                import shutil as _shutil_single_rm
                                _shutil_single_rm.rmtree(
                                    _single_scoped, ignore_errors=True)
                            except Exception:
                                pass
                else:
                    # Fix rounds run SEQUENTIALLY, each in its own scoped
                    # checkout: concurrent fix threads shared one writable
                    # tree, so two vendors could interleave writes to the
                    # same files (and the id merge silently dropped a
                    # second vendor's finding on a reused local id).
                    # Serial execution plus per-vendor scoped trees plus
                    # per-vendor evidence files plus the namespaced merge
                    # below removes all three hazards.
                    def _run_fix(_idx, _vendor, _agents, _task, _exec):
                        _target, _transport, _dsh_bin, _force_dsh = (
                            _xcheck_unpack_exec(_exec, run))
                        _scoped = _xcheck_scoped_checkout(
                            workspace, _vendor, round_no)
                        try:
                            try:
                                _out = _execute_once(
                                    cfg, _scoped, _task,
                                    limit=job_budget.phase_limit(limit),
                                    progress_cb=None,
                                    label="crosscheck fix %d (%s)" % (
                                        round_no, _vendor),
                                    exclude_logs=used_logs,
                                    policy=revision_policy,
                                    add_dirs=run["add_dirs"],
                                    transport_name=(_transport
                                                    or run["transport"]),
                                    cancel_check=cancel_check,
                                    mimo_variant=args.get("mimo_variant"),
                                    dsh_bin=_dsh_bin,
                                    model_spec=_target,
                                    force_dsh=bool(_force_dsh),
                                    contributor_ok=job_contributor_ok,
                                    proc_cb=_record_fix_proc,
                                    whole_job_limit=job_budget.max_seconds)
                                if isinstance(_out, dict) and _out.get(
                                        "status") == "ok":
                                    _xcheck_validate_and_merge(
                                        _scoped, workspace, _vendor, _out,
                                        _xcheck_owned_files(vendor_groups,
                                                            _vendor))
                                return _out
                            finally:
                                try:
                                    import shutil as _shutil_rm
                                    _shutil_rm.rmtree(
                                        _scoped, ignore_errors=True)
                                except Exception:
                                    pass
                        except Exception as exc:
                            return {
                                "status": "error", "answer": None,
                                "exit_code": None,
                                "error": api.redact_secrets(str(exc)),
                                "tools_used": {}, "events": 0,
                                "output_files": [], "seconds": 0.0,
                                "stderr_tail": "", "session_logs": [],
                                "tokens_in": None, "cache_read_tokens": None,
                                "tokens_out": None, "total_tokens": None,
                                "estimated_cost_usd": None,
                                "cost_source": "unknown",
                                "cost_known": False, "transport": _vendor,
                                "role": "crosscheck fix %d (%s)" % (
                                    round_no, _vendor)}
                    for _idx, (_vendor, _agents, _task,
                               _target) in enumerate(fix_rounds):
                        try:
                            if cancel_check and bool(cancel_check()):
                                round_executions[_idx] = {
                                    "status": "error", "answer": None,
                                    "exit_code": None,
                                    "error": "cancelled before fix start",
                                    "tools_used": {}, "events": 0,
                                    "output_files": [], "seconds": 0.0,
                                    "stderr_tail": "", "session_logs": [],
                                    "tokens_in": None,
                                    "cache_read_tokens": None,
                                    "tokens_out": None, "total_tokens": None,
                                    "estimated_cost_usd": None,
                                    "cost_source": "unknown",
                                    "cost_known": False,
                                    "transport": _vendor,
                                    "role": "crosscheck fix %d (%s)" % (
                                        round_no, _vendor)}
                                continue
                        except Exception:
                            pass
                        round_executions[_idx] = _run_fix(
                            _idx, _vendor, _agents, _task, _target)
                round_failed = False
                for (_vendor, _agents, _task, _target), execution, \
                        round_admission in zip(fix_rounds, round_executions,
                                              round_admissions):
                    if not isinstance(execution, dict):
                        execution = {
                            "status": "error", "answer": None,
                            "exit_code": None,
                            "error": "crosscheck fix returned no result",
                            "tools_used": {}, "events": 0, "output_files": [],
                            "seconds": 0.0, "stderr_tail": "",
                            "session_logs": [], "tokens_in": None,
                            "cache_read_tokens": None, "tokens_out": None,
                            "total_tokens": None, "estimated_cost_usd": None,
                            "cost_source": "unknown", "cost_known": False,
                            "transport": _vendor or "mixed",
                            "role": "crosscheck fix %d" % round_no}
                    executions.append(execution)
                    used_logs.update(execution.get("session_logs") or [])
                    _cost_settle(run, cost_ledger, "crosscheck", execution,
                                 job_budget,
                                 operation_id=(round_admission or {}).get(
                                     "reservation", {}).get("id"))
                    run["output_files"] = sorted(_union_files(
                        run.get("output_files") or [],
                        execution.get("output_files") or []))
                    deliverable_files = _deliverable_files(
                        workspace, _union_files(
                            deliverable_files,
                            execution.get("output_files") or []))
                    if execution.get("status") != "ok":
                        round_failed = True
                try:
                    gate_record = gate_module.run_gate(
                        cfg, workspace, run, phase="crosscheck",
                        before=safety.snapshot_workspace(workspace))
                except Exception as exc:
                    run["crosscheck_gate_error"] = api.redact_secrets(
                        str(exc))[:300]
                    break
                run["deterministic_gate"] = gate_record
                # Fix rounds write separate per-vendor evidence files
                # (serially, one vendor at a time): merge every vendor's
                # evidence into the record BEFORE the single
                # refresh/review, so no vendor's fixes are lost to a
                # last-writer-wins shared file.  Ids are namespaced, so
                # a local id reused by two vendors never silently drops
                # the second finding.
                try:
                    _fix_vendors = [
                        _vendor for _vendor, _agents, _task, _target
                        in fix_rounds if _vendor]
                    _vendor_union = _collect_vendor_evidence(
                        workspace, _fix_vendors)
                    if _vendor_union:
                        # Union with (not replace) the pre-round record:
                        # vendor evidence wins per id, untouched wave-1
                        # rows survive.
                        fallback = {
                            key: list(record.get(key) or [])
                            for key in ("parts", "crews", "findings",
                                        "requirements", "rounds",
                                        "rescues")}
                        record = crosscheck_mod.merge_artifact(
                            record, crosscheck_mod.merge_vendor_artifacts(
                                [_vendor_union, fallback]))
                        # Persist the merged evidence to the shared file
                        # so the refresh below (which reads it) cannot
                        # regress to the pre-round artifact.
                        try:
                            crosscheck_mod.save_artifact(workspace, record)
                        except Exception:
                            pass
                except Exception:
                    pass
                record, evaluation = _crosscheck_refresh(record, plan_info)
                for execution in executions[-len(fix_rounds):]:
                    record = crosscheck_mod.record_round(
                        record, evaluation, execution, round_no, "fix")
                if round_failed:
                    break
            record = crosscheck_mod.apply_status(record, evaluation)
            record["round_count"] = len(record.get("rounds") or [])
            record["seconds"] = round(time.time() - crosscheck_started, 1)
            record["finished_at"] = time.time()
            crosscheck_mod.save_artifact(workspace, record)
            run["crosscheck"] = record
            run["crosscheck_score"] = evaluation.get("score")
            run["crosscheck_status"] = record.get("status")
            run["crosscheck_evaluation"] = evaluation
            crosscheck_record = record
            if not cc.get("audit_review"):
                run["audit"] = {"enabled": False, "ran": False,
                                "sampled": False,
                                "reason": "audit_review_false"}
            if not evaluation.get("passed"):
                crosscheck_failed = True
                run["status"] = crosscheck_mod.STATUS_BELOW
                run["stop_reason"] = "crosscheck_below_threshold"
                run["review_status"] = "skipped"
                run["review_passed"] = False
                run["quality_score"] = None
                run["error"] = record.get("status_detail")
                run["status_detail"] = record.get("status_detail")
                try:
                    _pipe = run.get("pipeline") if isinstance(
                        run.get("pipeline"), dict) else {}
                    _wt = _pipe.get("worktree") or str(workspace)
                    run["worktree"] = _wt
                    _patch_path = None
                    _patch_reason = None
                    try:
                        _cap = pipeline_mod.capture_patch(
                            run, cfg, workspace, force=True)
                        _patch_path = (_cap or {}).get("path")
                        _patch_reason = (_cap or {}).get("reason")
                    except Exception as _exc:
                        _patch_reason = str(_exc)[:300]
                    run["patch_path"] = _patch_path
                    if _patch_reason and not _patch_path:
                        run["patch_capture_reason"] = _patch_reason
                    run["apply_anyway"] = {
                        "patch": _patch_path,
                        "worktree": _wt,
                        "instruction": "crewforeman_resume with apply_anyway=true (or answer 'apply anyway') applies this patch to the canonical workspace",
                    }
                    if _patch_path:
                        _preserve_note = (
                            " Changes preserved at worktree %s, ready patch %s, "
                            "apply anyway via crewforeman_resume."
                            % (_wt, _patch_path))
                    else:
                        _fail_reason = _patch_reason or "no patch captured"
                        if _wt:
                            _preserve_note = (
                                " Changes preserved at worktree %s, "
                                "patch capture failed: %s."
                                % (_wt, _fail_reason))
                        else:
                            _preserve_note = (
                                " Changes preserved, "
                                "patch capture failed: %s."
                                % (_fail_reason,))
                    run["status_detail"] = str(
                        run.get("status_detail") or "") + _preserve_note
                    run["error"] = str(run.get("error") or "") + _preserve_note
                except Exception:
                    pass
                run.setdefault("audit", {
                    "enabled": bool(cc.get("audit_review")),
                    "ran": False, "sampled": False,
                    "reason": "crosscheck_below_threshold",
                })
            _persist(run, cfg, "crosscheck")
        except Exception as exc:
            crosscheck_failed = True
            detail = "crosscheck phase failed: %s" % api.redact_secrets(
                str(exc))[:300]
            run["crosscheck_error"] = detail
            run["status"] = "error"
            run["stop_reason"] = "crosscheck_error"
            run["review_status"] = "skipped"
            run["review_passed"] = False
            run["quality_score"] = None
            run["error"] = detail
            run["status_detail"] = detail
            _persist(run, cfg, "crosscheck")

    review_rounds = []
    review_error = None
    review_status = "disabled"
    reviewer_executions = []
    escalations = []
    prior_rounds = list(args.get("_prior_rounds") or [])
    prior_reviews, prior_revisions = {}, {}
    for item in prior_rounds:
        if not isinstance(item, dict):
            continue
        try:
            number = int(item.get("round") or 0)
        except (TypeError, ValueError):
            continue
        if item.get("kind") == "review":
            prior_reviews[number] = item
        elif item.get("kind") == "revision":
            prior_revisions[number] = item
    accepted_review = next((item for number in sorted(prior_reviews)
                            for item in [prior_reviews[number]]
                            if item.get("accepted")), None)
    # Backward-compatible single accepted review argument (v3.5.0 callers).
    legacy = args.get("_accepted_review")
    if isinstance(legacy, dict) and not prior_reviews:
        number = int(legacy.get("round") or 1)
        prior_reviews[number] = {
            "round": number, "kind": "review",
            "score": legacy.get("score"),
            "blocking_defects": int(legacy.get("blocking") or 0),
            "defects": list(legacy.get("defects") or []),
            "fixes": list(legacy.get("fixes") or []),
            "seconds": legacy.get("seconds"), "cost": legacy.get("cost"),
            "status": "ok", "error": None, "stalled": False,
            "stalled_step": None, "report": legacy.get("report"),
            "report_text": legacy.get("report_text"),
            "session_logs": [], "write_violations": [],
            "accepted": True, "resumed": True,
        }
        accepted_review = prior_reviews[number]

    # A manual convergence answer reopens exactly one revision at the round
    # whose review triggered the stop. The historical repeated signature is
    # allowed to pass this one decision so the scoped revision can run; the
    # following review still applies normal convergence.
    scope_resume = args.get("_scope_resume")
    scope_round = None
    scope_note = ""
    if isinstance(scope_resume, dict) and accepted_review is None:
        try:
            scope_round = int(scope_resume.get("round") or 0)
        except (TypeError, ValueError):
            scope_round = None
        scope_note = str(scope_resume.get("note") or "").strip()
    if scope_round is None or not scope_note:
        scope_resume = None
        scope_round = None
        scope_note = ""
    if scope_resume:
        run["manual_scope_resume"] = {
            "round": scope_round,
            "note": api.redact_secrets(scope_note),
        }

    if independent and not gate_blocked and not crosscheck_failed:
        # Reuse every finished phase. Rounds are a prefix: the first phase
        # that is not ``done`` is where this attempt starts.
        review_rounds = [dict(prior_reviews[number])
                         for number in sorted(prior_reviews)]
        review_rounds += [dict(prior_revisions[number])
                          for number in sorted(prior_revisions)]
        review_rounds.sort(key=lambda item: (int(item.get("round") or 0),
                                             0 if item.get("kind") == "review" else 1))
        for item in review_rounds:
            reviewer_executions.append({
                "status": "ok", "answer": None, "seconds": item.get("seconds"),
                "estimated_cost_usd": item.get("cost"),
                "priced_cost_subtotal_usd": item.get("priced_cost_subtotal_usd"),
                "session_logs": [],
                "transport_session_id": item.get("session_id"),
                "transport": item.get("transport") or "headless",
                "resumed": True,
            })
            if item.get("kind") == "revision":
                files = list(item.get("files") or [])
                run["output_files"] = sorted(_union_files(
                    run.get("output_files") or [], files))
                deliverable_files = _deliverable_files(
                    workspace, _union_files(deliverable_files, files))
        start_round = 1
        skip_review_round = None
        if accepted_review is not None:
            start_round = rounds + 1
            review_status = "accepted"
            _restore_review_report(workspace, accepted_review)
        else:
            start_round, skip_review_round, review_status = _review_resume_start(
                rounds, prior_reviews, prior_revisions)
        if prior_rounds and start_round > 1:
            run["resumed_rounds"] = start_round - 1
        # Whole-job cost gate before the first paid reviewer call. The builder
        # (and any live-scaling waves) may already have crossed the ceiling;
        # in that case no further paid phase is started.
        if accepted_review is None:
            spent, cost_known = _running_cost(executions + reviewer_executions)
            if (job_budget.max_cost_usd is not None
                    and job_budget.cost_exceeded(spent, cost_known)):
                review_status = "stopped"
                review_error = ("whole-job cost budget reached before the "
                                "independent review; reviewer was not started")
                run["status"] = "budget_exceeded"
                run["stop_reason"] = "budget"
                run["status_detail"] = status_mod.STATUS_MEANING["budget_exceeded"]
                start_round = rounds + 1
        # R5/R1b: choose the reviewer before any paid review. The selection
        # itself is a READY preflight; first configured cross-vendor candidate
        # that passes wins. A same-vendor candidate is never started silently.
        selected_reviewer = None
        selected_spec = None
        reviewer_paused = False
        reviewer_declined = False
        review_degraded = False
        reviewer_same_vendor = False
        legacy_reviewer_mode = False
        candidates = []
        try:
            target_specs = []
            if isinstance(run.get("builder_model"), dict):
                target_specs.append(run["builder_model"])
            for entry in run.get("builder_models") or []:
                if isinstance(entry, dict):
                    target_specs.append(entry)
            builder_vendors, vendor_unknown = reviewer_vendor.builder_vendor_set(
                cfg, targets=target_specs, run=run)
            run["builder_vendors"] = builder_vendors
            candidates = list(reviewer_vendor.legacy_candidates(cfg))
            if cfg.get("reviewers") and (cfg.get("backup_dsh_bin")
                                         or cfg.get("reviewer_vendor")
                                         or cfg.get("reviewer_model")):
                run["reviewer_config_legacy_ignored"] = True
            explicit_provider = str(args.get("reviewer_provider") or "").strip()
            explicit_model = str(args.get("reviewer_model") or "").strip()
            cfg_provider = str(cfg.get("reviewer_provider") or "").strip()
            cfg_model = str(cfg.get("reviewer_model") or "").strip()
            job_provider = explicit_provider or ("" if explicit_model else cfg_provider)
            job_model = explicit_model
            if not job_model and (not explicit_provider
                                  or explicit_provider == cfg_provider):
                job_model = cfg_model
            native_default = _native_review_target(cfg, job_provider) if not job_model else None
            if native_default is not None:
                job_model = native_default.model
            has_job_reviewer = bool(job_model or job_provider)
            if has_job_reviewer:
                if not cfg.get("reviewers"):
                    candidates = []
                cfg_vendor = str(cfg.get("reviewer_vendor") or "").strip()
                if explicit_provider or explicit_model:
                    cfg_vendor = ""
                job_vendor = (cfg_vendor
                              or reviewer_vendor.canonical_vendor(job_provider)
                              or reviewer_vendor.canonical_vendor(job_model)
                              or "unknown")
                candidates.insert(0, {
                    "name": "job-reviewer", "vendor": job_vendor,
                    "provider": job_provider, "model": job_model,
                    "dsh_bin": str(cfg.get("dsh_bin") or ""),
                    "patch": "", "api_key_env": "", "enabled": True,
                    "legacy_wrapper": False, "error": None,
                })

            def _preflight(candidate):
                spec = None
                try:
                    spec = _review_model_spec(cfg, candidate)
                except model_policy.BuilderModelError as exc:
                    return {"status": "error", "error": exc.code,
                            "answer": None}
                # A MiMo readiness ping runs the probe model (flash), not the
                # candidate's paid model; other vendors are untouched.
                spec = (_preflight_probe_spec(cfg, spec,
                                              dsh_bin=(candidate.get("dsh_bin")
                                                       or None))
                        or spec)
                _preflight_remaining = job_budget.remaining_seconds()
                _preflight_cap = float(cfg.get(
                    "review_preflight_timeout", 45.0) or 45.0)
                if _preflight_remaining is not None:
                    _preflight_cap = min(_preflight_cap,
                                         float(_preflight_remaining))
                target_worker = _single_worker_for_target(spec, 1)
                if not target_worker and not _optional_paid_setup_allowed(run, cfg):
                    return {"status": "error", "stop_reason": "budget",
                            "error": "a reviewer model is required under a cost ceiling",
                            "answer": None}
                estimate = (_worker_phase_estimate(
                    cfg, [target_worker], 1, _preflight_cap, "reviewer-preflight")
                            if target_worker else None)
                ready_admission = _cost_admit(
                    run, cfg, cost_ledger, "reviewer-preflight", 1,
                    _preflight_cap, job_budget, estimate=estimate)
                if ready_admission and ready_admission.get("error"):
                    return {"status": "error", "stop_reason": "budget",
                            "error": ready_admission["error"], "answer": None}
                ready_id = (ready_admission or {}).get("reservation", {}).get("id")
                try:
                    result = _execute_once(
                        cfg, workspace,
                        ("Reply with exactly READY and nothing else. Do not use "
                         "tools, do not read or write files, do not run commands."),
                        limit=max(1.0, _preflight_cap),
                        progress_cb=progress_cb,
                    label="reviewer selection preflight",
                    exclude_logs=used_logs, policy=reviewer_policy,
                    add_dirs=run["add_dirs"],
                    transport_name=run["transport"],
                    cancel_check=cancel_check,
                    dsh_bin=(candidate.get("dsh_bin") or None),
                    patch=(candidate.get("patch") or None),
                        mimo_variant=args.get("mimo_variant"),
                        model_spec=spec, role="reviewer",
                        contributor_ok=job_contributor_ok,
                        whole_job_limit=job_budget.max_seconds)
                except BaseException:
                    if ready_id:
                        _cost_release(run, cost_ledger, "reviewer-preflight", job_budget,
                                      reservation_id=ready_id)
                    raise
                if result.get("stop_reason") in ("launch_error", "sandbox_unavailable"):
                    if ready_id:
                        _cost_release(run, cost_ledger, "reviewer-preflight", job_budget,
                                      reservation_id=ready_id)
                    return result
                reviewer_executions.append(result)
                if ready_id:
                    _cost_settle(run, cost_ledger, "reviewer-preflight", result, job_budget,
                                 operation_id=ready_id)
                used_logs.update(result.get("session_logs") or [])
                return result

            pending = (run.get("reviewer_attention")
                       or args.get("_saved_reviewer_attention"))
            if pending and (args.get("attention_option")
                            or args.get("attention_answer")):
                kind, chosen = reviewer_vendor.resolve_choice(
                    pending, answer=args.get("attention_answer"),
                    option=args.get("attention_option"))
                if kind == "decline":
                    reviewer_declined = True
                elif kind == "same_vendor" and isinstance(chosen, dict):
                    label = "%s/%s" % (chosen.get("vendor"), chosen.get("model"))
                    for candidate in candidates:
                        match = "%s/%s" % (
                            reviewer_vendor.canonical_vendor(
                                candidate.get("vendor")) or "unknown",
                            candidate.get("model") or "unknown")
                        if (match == label and candidate.get("enabled", True)
                                and not candidate.get("error")
                                and candidate.get("name") == chosen.get("name")):
                            selected_reviewer = candidate
                            reviewer_same_vendor = True
                            break
                    if selected_reviewer is None and chosen.get("name") == "job-reviewer":
                        # The answer can name a reviewer that only existed as a
                        # per-job target (not in the current candidate list).
                        # Rebuild that exact target instead of re-asking, so
                        # the choice the user made is the reviewer that runs.
                        vendor = reviewer_vendor.canonical_vendor(
                            chosen.get("vendor"))
                        model = str(chosen.get("model") or "").strip()
                        if vendor and model and model != "unknown":
                            selected_reviewer = {
                                "name": "user-choice",
                                "vendor": vendor,
                                "provider": str(chosen.get("provider") or ""),
                                "model": model,
                                "dsh_bin": str(cfg.get("dsh_bin") or ""),
                                "patch": "", "api_key_env": "",
                                "enabled": True, "legacy_wrapper": False,
                                "error": None,
                            }
                            reviewer_same_vendor = True
                    if selected_reviewer is None:
                        reviewer_paused = True
                        run["reviewer_attention"] = pending
            legacy_reviewer_mode = not cfg.get("reviewers") and not has_job_reviewer
            if not reviewer_declined and selected_reviewer is None and not reviewer_paused:
                if job_budget.time_exceeded():
                    # No paid READY ping is worth starting after the whole-job
                    # deadline: the run must finish as deadline_exceeded, not
                    # pause with a reviewer question the operator cannot act
                    # on, and not launch another paid phase.
                    review_degraded = True
                    review_status = "stopped"
                    review_error = ("whole-job deadline reached before the "
                                    "reviewer selection pre-flight")
                    run["status"] = "deadline_exceeded"
                    run["stop_reason"] = "deadline"
                    run["review_degraded_reason"] = "reviewer_deadline"
                    run["review_status"] = "stopped"
                    run["review_error"] = review_error
                    run["review_in_flight"] = False
                    run["status_detail"] = status_mod.STATUS_MEANING.get(
                        "deadline_exceeded",
                        "the whole-job deadline stopped the run before it "
                        "finished.")
                elif vendor_unknown:
                    reviewer_paused = True
                    run["reviewer_attention"] = reviewer_vendor.build_attention(
                        candidates, builder_vendors, round_no=start_round,
                        policy=str(cfg.get("reviewer_same_vendor_policy")
                                   or "ask"))
                    run["reviewer_attention_reason"] = "builder_vendor_unknown"
                elif legacy_reviewer_mode:
                    # 3.11 compatibility: a legacy dsh_bin wrapper (and its
                    # optional backup_dsh_bin) keeps its existing main-then-
                    # backup preflight flow, but only when the configured
                    # wrapper vendor is known and differs from every builder.
                    main_candidate = next(
                        (item for item in candidates
                         if item.get("name") == "main"), candidates[0])
                    main_vendor = reviewer_vendor.canonical_vendor(
                        main_candidate.get("vendor"))
                    if (main_vendor is None
                            or reviewer_vendor.vendor_identity(main_vendor) in {
                                reviewer_vendor.vendor_identity(v)
                                for v in builder_vendors}):
                        reviewer_paused = True
                        run["reviewer_attention"] = (
                            reviewer_vendor.build_attention(
                                candidates, builder_vendors,
                                round_no=start_round,
                                policy=str(cfg.get(
                                    "reviewer_same_vendor_policy") or "ask")))
                        run["reviewer_attention_reason"] = (
                            "builder_vendor_unknown" if main_vendor is None
                            else "same_vendor_reviewer")
                    else:
                        selected_reviewer = main_candidate
                        run["reviewer_choice"] = {
                            "status": "selected",
                            "vendor": main_vendor,
                            "model": main_candidate.get("model"),
                            "same_vendor": False,
                            "chosen_by_user": False,
                            "reason": "legacy_wrapper",
                        }
                        # Keep the 3.11 header/result shape for legacy runs.
                        run["reviewed_by"] = "main"
                else:
                    selected = reviewer_vendor.select_candidate(
                        candidates, builder_vendors, _preflight,
                        policy=str(cfg.get("reviewer_same_vendor_policy")
                                   or "ask"),
                        max_preflights=int(cfg.get("reviewer_max_preflights",
                                                   8) or 8))
                    run["reviewer_config_errors"] = (
                        reviewer_vendor.reviewer_config_errors(
                            selected.get("candidates") or []))
                    if selected.get("status") == "selected":
                        selected_reviewer = selected.get("candidate")
                    elif selected.get("status") == "budget_exceeded":
                        review_degraded = True
                        review_status = "stopped"
                        review_error = "cost admission refused reviewer selection"
                        run.update(status="budget_exceeded", stop_reason="budget",
                                   error=review_error, review_in_flight=False)
                    elif _selection_infrastructure_failure(selected):
                        review_degraded = True
                        review_status = "error"
                        review_error = (
                            "reviewer selection pre-flight was stopped by a "
                            "time limit, stall or dropped stream; no "
                            "independent review ran")
                        run["review_degraded_reason"] = (
                            "reviewer_selection_preflight_infrastructure")
                        run["review_status"] = "error"
                        run["review_error"] = review_error
                        run["review_in_flight"] = False
                        run["status_detail"] = (
                            "builder finished; reviewer selection was stopped "
                            "by an infrastructure fault and no independent "
                            "review ran; deliverables were not verified.")
                    else:
                        reviewer_paused = True
                        run["reviewer_attention"] = selected.get("attention")
            # Resolve the chosen reviewer's model target before declaring it
            # selected.  A resolution failure must pause visibly instead of
            # silently falling through to the legacy wrapper (and printing a
            # label for a model that never ran).
            if (not reviewer_declined and not reviewer_paused
                    and selected_reviewer is not None):
                try:
                    selected_spec = _review_model_spec(cfg, selected_reviewer)
                except Exception as exc:
                    reviewer_paused = True
                    run["reviewer_attention_reason"] = (
                        "chosen_reviewer_unavailable")
                    run["reviewer_choice_error"] = api.redact_secrets(
                        "chosen reviewer unavailable: %s" % exc)[:300]
                    if not isinstance(run.get("reviewer_attention"), dict):
                        run["reviewer_attention"] = pending
            try:
                _cc_passed = bool(evaluation.get("passed")) if isinstance(
                    evaluation, dict) else False
            except Exception:
                _cc_passed = False
            try:
                _should_degrade = reviewer_vendor.should_degrade_unreviewed(
                    independent_review_explicit=args.get("independent_review"),
                    crosscheck_passed=_cc_passed)
            except Exception:
                try:
                    _raw_explicit = args.get("independent_review")
                    _should_degrade = _cc_passed and not (
                        _raw_explicit is True
                        or (isinstance(_raw_explicit, str)
                            and _raw_explicit.strip().lower()
                            in ("true", "yes", "on"))
                        or (isinstance(_raw_explicit, (int, float))
                            and not isinstance(_raw_explicit, bool)
                            and _raw_explicit == 1))
                except Exception:
                    _should_degrade = False
            if reviewer_paused and not reviewer_declined and _should_degrade:
                reviewer_paused = False
                review_degraded = True
                review_status = "skipped"
                run["review_status"] = "skipped"
                run["review_passed"] = False
                run["review_degraded_reason"] = "no_cross_vendor_reviewer"
                run["status"] = "ok_unreviewed"
                run["review_in_flight"] = False
                run.pop("reviewer_attention", None)
            if reviewer_declined:
                review_status = "declined"
                run["review_declined_by_user"] = True
                run["review_status"] = "declined"
                review_error = "review declined by user"
            elif reviewer_paused:
                review_status = "paused"
                run["status"] = "needs_input"
                run["review_status"] = "paused"
                run["review_in_flight"] = False
                run["reviewer_choice"] = {
                    "status": "paused",
                    "same_vendor": False,
                    "chosen_by_user": False,
                    "reason": run.get("reviewer_attention_reason")
                    or "no_cross_vendor_reviewer",
                    "candidates": (run.get("reviewer_attention") or {}).get(
                        "evidence", {}).get("candidates", []),
                }
                _persist(run, cfg, "reviewer-paused")
            elif selected_reviewer is not None:
                reviewer_vendor.assert_reviewer_eligible(
                    selected_reviewer, builder_vendors,
                    chosen_by_user=reviewer_same_vendor,
                    same_vendor=reviewer_same_vendor)
                run["reviewer_choice"] = {
                    "status": "selected",
                    "vendor": reviewer_vendor.canonical_vendor(
                        selected_reviewer.get("vendor")),
                    "model": selected_reviewer.get("model"),
                    "same_vendor": bool(reviewer_same_vendor),
                    "chosen_by_user": bool(reviewer_same_vendor),
                    "reason": None,
                }
                if (reviewer_vendor.canonical_vendor(
                        selected_reviewer.get("vendor")) == "muse"):
                    had_probe = "muse_concurrency_probe" in run
                    if not _reuse_prior_builder(args):
                        _ensure_muse_probe(run, cfg, cancel_check=cancel_check)
                    if not had_probe and run.get("muse_concurrency_probe"):
                        executions.append(dict(run["muse_concurrency_probe"], budget_only=True))
                if not legacy_reviewer_mode:
                    run["review_header"] = reviewer_vendor.review_header(
                        selected_reviewer,
                        same_vendor_choice=reviewer_same_vendor)
                run["reviewed_by"] = "main"
        except reviewer_vendor.ReviewerVendorConflict as exc:
            reviewer_paused = True
            run["status"] = "needs_input"
            run["reviewer_attention"] = reviewer_vendor.build_attention(
                candidates, builder_vendors, round_no=start_round,
                policy=str(cfg.get("reviewer_same_vendor_policy") or "ask"))
            run["reviewer_attention_reason"] = exc.reason
            review_status = "paused"
            run["review_status"] = "paused"
            run["review_in_flight"] = False
            try:
                _ccp_exc = bool(evaluation.get("passed")) if isinstance(
                    evaluation, dict) else False
            except Exception:
                _ccp_exc = False
            try:
                _deg_exc = reviewer_vendor.should_degrade_unreviewed(
                    independent_review_explicit=args.get("independent_review"),
                    crosscheck_passed=_ccp_exc)
            except Exception:
                try:
                    _raw_exc = args.get("independent_review")
                    _deg_exc = _ccp_exc and not (
                        _raw_exc is True
                        or (isinstance(_raw_exc, str)
                            and _raw_exc.strip().lower()
                            in ("true", "yes", "on"))
                        or (isinstance(_raw_exc, (int, float))
                            and not isinstance(_raw_exc, bool)
                            and _raw_exc == 1))
                except Exception:
                    _deg_exc = False
            if _deg_exc and not reviewer_declined:
                reviewer_paused = False
                review_degraded = True
                review_status = "skipped"
                run["review_status"] = "skipped"
                run["review_passed"] = False
                run["review_degraded_reason"] = "no_cross_vendor_reviewer"
                run["status"] = "ok_unreviewed"
                run["review_in_flight"] = False
                run.pop("reviewer_attention", None)
            if reviewer_paused:
                _persist(run, cfg, "reviewer-paused")
        except Exception as exc:
            reviewer_paused = True
            review_status = "paused"
            run["status"] = "needs_input"
            run["review_status"] = "paused"
            run["review_in_flight"] = False
            run["reviewer_attention_reason"] = "reviewer_selection_failed"
            run["reviewer_choice_error"] = api.redact_secrets(str(exc))[:300]
            run["reviewer_attention"] = reviewer_vendor.build_attention(
                candidates, run.get("builder_vendors") or [], round_no=start_round,
                policy=str(cfg.get("reviewer_same_vendor_policy") or "ask"))
            try:
                _ccp_exc = bool(evaluation.get("passed")) if isinstance(
                    evaluation, dict) else False
            except Exception:
                _ccp_exc = False
            try:
                _deg_exc = reviewer_vendor.should_degrade_unreviewed(
                    independent_review_explicit=args.get("independent_review"),
                    crosscheck_passed=_ccp_exc)
            except Exception:
                try:
                    _raw_exc = args.get("independent_review")
                    _deg_exc = _ccp_exc and not (
                        _raw_exc is True
                        or (isinstance(_raw_exc, str)
                            and _raw_exc.strip().lower()
                            in ("true", "yes", "on"))
                        or (isinstance(_raw_exc, (int, float))
                            and not isinstance(_raw_exc, bool)
                            and _raw_exc == 1))
                except Exception:
                    _deg_exc = False
            if _deg_exc and not reviewer_declined:
                reviewer_paused = False
                review_degraded = True
                review_status = "skipped"
                run["review_status"] = "skipped"
                run["review_passed"] = False
                run["review_degraded_reason"] = "no_cross_vendor_reviewer"
                run["status"] = "ok_unreviewed"
                run["review_in_flight"] = False
                run.pop("reviewer_attention", None)
            if reviewer_paused:
                _persist(run, cfg, "reviewer-paused")
        if reviewer_paused:
            start_round = rounds + 1
        for round_no in (range(start_round, rounds + 1)
                         if (not reviewer_paused and not reviewer_declined
                             and not review_degraded)
                         else []):
            score_missing = False
            reused = prior_reviews.get(round_no) if round_no == skip_review_round else None
            if reused is not None:
                score = reused.get("score")
                score_missing = bool(reused.get("score_missing")) or (
                    score is None and reused.get("status") == "ok")
                blocking = int(reused.get("blocking_defects") or 0)
                defects = list(reused.get("defects") or [])
                fixes = list(reused.get("fixes") or [])
                report_path = reused.get("report")
                review = {"status": "ok", "error": None, "seconds": reused.get("seconds"),
                          "estimated_cost_usd": reused.get("cost"),
                          "session_logs": [], "transport": reused.get("transport")}
                review_status = "stopped"
            else:
                # No paid phase starts after either whole-job bound is crossed.
                # The deadline check after the reviewer (below) is too late for
                # a run that was already at/past the ceiling when the review
                # round began (notably a resume): check before spawning.
                if job_budget.time_exceeded():
                    run["status"] = "deadline_exceeded"
                    run["stop_reason"] = "deadline"
                    run["status_detail"] = status_mod.STATUS_MEANING[
                        "deadline_exceeded"]
                    review_status = "stopped"
                    review_error = ("whole-job deadline reached before the "
                                    "independent review; reviewer was not started")
                    break
                spent_before, known_before = _running_cost(
                    executions + reviewer_executions)
                if (job_budget.max_cost_usd is not None
                        and job_budget.cost_exceeded(spent_before, known_before)):
                    run["status"] = "budget_exceeded"
                    run["stop_reason"] = "budget"
                    run["status_detail"] = status_mod.STATUS_MEANING[
                        "budget_exceeded"]
                    review_status = "stopped"
                    review_error = ("whole-job cost budget reached before the "
                                    "independent review; reviewer was not started")
                    break
                if checkpoint:
                    try:
                        checkpoint.begin("review-%d" % round_no)
                    except Exception:
                        pass
                _stash_old(workspace, "REVIEW.md", run["id"], round_no=round_no)
                partial_arg = args.get("_review_partial")
                if not isinstance(partial_arg, dict):
                    partial_arg = None
                # A resume is a new run record id but the same logical job.  A
                # partial checkpoint is written under the id of the attempt
                # that was interrupted, so accept either identity.
                partial_ids = {str(run["id"])}
                if args.get("_resume_from"):
                    partial_ids.add(str(args.get("_resume_from")))
                if partial_arg is not None:
                    try:
                        if (str(partial_arg.get("run_id") or "") not in partial_ids
                                or int(partial_arg.get("round") or 0) != int(round_no)):
                            partial_arg = None
                    except (TypeError, ValueError):
                        partial_arg = None
                if partial_arg is None:
                    try:
                        saved_partial = review_progress_mod.load(workspace)
                        if (isinstance(saved_partial, dict)
                                and str(saved_partial.get("run_id") or "") in partial_ids
                                and int(saved_partial.get("round") or 0) == int(round_no)):
                            partial_arg = saved_partial
                    except Exception:
                        pass
                review_areas = [
                    {"key": "brief",
                     "label": "Original brief and acceptance criteria",
                     "status": "pending"},
                    {"key": "deliverables",
                     "label": "Deliverable files and artifacts",
                     "status": "pending"},
                    {"key": "correctness",
                     "label": "Correctness, required facts and calculations",
                     "status": "pending"},
                    {"key": "tests",
                     "label": "Tests, build and signed evidence",
                     "status": "pending"},
                    {"key": "safety",
                     "label": "Safety, secrets and policy",
                     "status": "pending"},
                ]
                if not deliverable_files:
                    review_areas.append(
                        {"key": "answer",
                         "label": "Chat-only answer (no deliverable files)",
                         "status": "pending"})
                review_progress = review_progress_mod.ReviewProgress(
                    workspace, run_id=run["id"], round_no=round_no,
                    areas=review_areas, partial=partial_arg)
                try:
                    review_progress.start()
                    run["review_partial"] = review_progress.snapshot()
                    if checkpoint:
                        checkpoint.begin("review-%d" % round_no,
                                         partial=review_progress.snapshot())
                except Exception:
                    pass

                def _reviewer_progress_cb(message, _rp=review_progress):
                    try:
                        text = str(message)
                        # _handle_line forwards one complete marker line at a
                        # time (without its newline); terminate it so the
                        # checkpoint is durable immediately, not only when the
                        # next chunk happens to include a newline.
                        if text.lstrip().startswith(
                                review_progress_mod.PROGRESS_PREFIX):
                            text += "\n"
                        _rp.feed_progress(text)
                    except Exception:
                        pass
                    try:
                        _rp.heartbeat(note=str(message))
                        match = re.search(r"last:\s*([A-Za-z0-9_.-]+)",
                                          str(message))
                        if match:
                            _rp.note_tool(match.group(1))
                    except Exception:
                        pass
                    if progress_cb:
                        try:
                            progress_cb(message)
                        except Exception:
                            pass
                # R1: the connector, not the builder, runs the full suite on
                # the exact tree and signs the result for the reviewer.
                test_evidence = None
                reused_gate_tests = _gate_test_evidence(
                    run.get("deterministic_gate"), cfg, workspace)
                if reused_gate_tests is not None:
                    # The gate already signed a passing suite on this exact
                    # tree and appended that exact payload to the run record;
                    # do not pay for the same suite twice or duplicate the
                    # evidence entry.
                    test_evidence = dict(reused_gate_tests)
                    try:
                        review_progress.add_test(
                            reused_gate_tests.get("command")
                            or "deterministic gate tests",
                            status="ok",
                            seconds=reused_gate_tests.get("seconds"))
                    except Exception:
                        pass
                try:
                    suite_mode = cfg.get("review_test_suite", "auto")
                    disabled = (suite_mode is False or suite_mode is None
                                or str(suite_mode).strip().lower() in ("", "off",
                                                                       "none",
                                                                       "false"))
                    if not disabled and test_evidence is None:
                        command = cfg.get("review_test_command") or None
                        mode_text = str(suite_mode).strip().lower()
                        if mode_text in ("auto", "true", "1", "on"):
                            suite_arg = command
                        elif isinstance(suite_mode, (list, tuple)):
                            suite_arg = list(suite_mode)
                        else:
                            suite_arg = command or suite_mode
                        # Fallback matches the config default (900 s): a
                        # cfg without the key must not starve the connector
                        # suite back to the old 300 s budget.
                        suite_timeout = float(cfg.get(
                            "review_test_timeout_seconds", 900.0) or 900.0)
                        remaining = job_budget.remaining_seconds()
                        if remaining is not None:
                            suite_timeout = min(suite_timeout,
                                                max(0.0, remaining))
                        if suite_timeout <= 0:
                            raise RuntimeError(
                                "no whole-job time left for connector tests")
                        test_evidence = review_context.run_test_suite(
                            workspace, command=suite_arg,
                            timeout=suite_timeout,
                            key_store=str(cfg.state_dir),
                            metadata={"round": round_no})
                        # Keep the exact signed payload (including key_id) so a
                        # later connector pass can verify the evidence it
                        # handed to the reviewer; tampering must fail.
                        evidence_record = dict(test_evidence)
                        run.setdefault("review_test_evidence", []).append(
                            evidence_record)
                        try:
                            review_progress.add_test(
                                evidence_record.get("command")
                                or "connector test suite",
                                status=str(evidence_record.get("status")
                                           or "unknown"),
                                seconds=evidence_record.get("seconds"))
                            review_progress.note_area(
                                "tests",
                                "checked" if evidence_record.get("status") == "ok"
                                else "in_progress")
                        except Exception:
                            pass
                except Exception as exc:
                    test_evidence = None
                    run["review_test_error"] = api.redact_secrets(str(exc))
                    try:
                        review_progress.add_test("connector test suite",
                                                 status="error")
                    except Exception:
                        pass
                review_diff = ""
                prior_defects = []
                prior_signatures = []
                if round_no > 1:
                    prior_entry = next(
                        (item for item in reversed(review_rounds)
                         if item.get("kind") == "review"), None)
                    if prior_entry:
                        prior_defects = [str(item) for item in
                                         (prior_entry.get("defects") or [])
                                         if str(item).strip()]
                        prior_signatures = [str(item) for item in
                                            (prior_entry.get("signatures") or [])
                                            if str(item).strip()]
                if review_baseline is not None:
                    try:
                        review_diff = review_context.review_focus_text(
                            review_baseline, workspace,
                            prior_defects=prior_defects,
                            prior_signatures=prior_signatures,
                            max_chars=int(cfg.get("review_context_max_chars",
                                                  60000) or 60000),
                            round_no=round_no,
                            focus_paths=deliverable_files)
                    except Exception as exc:
                        run["review_context_error"] = api.redact_secrets(str(exc))
                if gate_evidence_text:
                    review_diff = (gate_evidence_text.rstrip() + "\n\n"
                                   + review_diff)
                review_task = build_review_task(
                    prompt, deliverable_files, skill=skill,
                    quality_target=DEFAULT_QUALITY_TARGET, round_no=round_no,
                    task_type=run.get("task_type"),
                    browser_evidence=render.evidence_hint(browser_evidence),
                    review_context=review_diff,
                    prior_defects=prior_defects,
                    prior_signatures=prior_signatures,
                    partial=partial_arg,
                    test_evidence=(review_context.format_test_evidence(
                        test_evidence) if test_evidence else None))
                # v3.14.2 audit: one review, after the crew gate passed.  The
                # audit augments the normally configured reviewer task with
                # the connector diff, crew evidence and seeded spot checks.
                audit_review_active = False
                if crosscheck_record and cc and cc.get("audit_review"):
                    if not isinstance(run.get("audit"), dict):
                        audit_evidence = crosscheck_mod.evidence_text(
                            crosscheck_record)
                        changed_paths = audit_mod.extract_diff_paths(review_diff)
                        for name in deliverable_files:
                            if name not in changed_paths:
                                changed_paths.append(str(name))
                        try:
                            audit_plan = audit_mod.prepare(
                                cfg, run=run, workspace=workspace, brief=prompt,
                                changed_paths=changed_paths,
                                requirements=audit_mod.requirements_for_audit(
                                    crosscheck_record),
                                fixes=audit_mod.confirmed_fixes(
                                    crosscheck_record),
                                crosscheck_mode=True,
                                gate_passed=not bool(gate_blocked),
                                audit_review=cc.get("audit_review"),
                                sample_rate=cc.get("audit_sample_rate"),
                                seed=cc.get("audit_seed") or None,
                                spot_requirements=cc.get(
                                    "audit_spot_requirements"),
                                spot_fixes=cc.get("audit_spot_fixes"),
                                risk_paths=cc.get("risk_paths"))
                            audit_plan["record"]["job_id"] = run.get("id")
                            audit_plan["record"]["crew_evidence"] = (
                                audit_evidence)
                            run["audit"] = audit_plan["record"]
                            run["audit_plan"] = {
                                "seed": audit_plan.get("seed"),
                                "spot_seed": (audit_plan.get("spot") or {}).get(
                                    "seed"),
                                "sampled": audit_plan.get("sampled"),
                            }
                        except Exception as exc:
                            run["audit"] = {
                                "ran": False, "enabled": False,
                                "sampled": False,
                                "reason": "audit_prepare_failed",
                                "error": api.redact_secrets(str(exc))[:300],
                            }
                    audit_record = run.get("audit") or {}
                    if audit_record.get("sampled"):
                        audit_block = audit_mod.review_block(
                            audit_record,
                            crew_evidence=(
                                audit_record.get("crew_evidence") or ""),
                            test_evidence=(gate_evidence_text or ""))
                        if audit_block:
                            review_task = (review_task + "\n\n"
                                           + audit_block)
                            audit_review_active = True
                    audit_record["review_round"] = int(round_no)
                # P3-2: near-free pre-flight through the SAME reviewer path.
                # A provider that cannot answer a one-word prompt must not be
                # handed the paid review.
                review_preflight_record = None
                review_execution_start = len(reviewer_executions)
                # 3.12.0: the new reviewers[] path owns all candidate
                # routing. Legacy dsh_bin installs keep the 3.11 main-then-
                # backup flow, but only after the vendor gate above allowed it.
                reviewer_backup = (reviewer_backup_mod.configured(cfg)
                                   if legacy_reviewer_mode
                                   and not reviewer_paused else None)
                backup_spec = None
                if reviewer_backup is not None:
                    backup_candidate = reviewer_vendor.normalize_candidate({
                        "name": "legacy-backup",
                        "vendor": cfg.get("backup_reviewer_vendor") or "",
                        "model": cfg.get("backup_reviewer_model") or "",
                        "dsh_bin": reviewer_backup.get("bin") or "",
                    }, cfg)
                    try:
                        reviewer_vendor.assert_reviewer_eligible(
                            backup_candidate, run.get("builder_vendors") or [])
                        backup_spec = _review_model_spec(cfg, dict(backup_candidate, model=""))
                    except (reviewer_vendor.ReviewerVendorConflict, model_policy.BuilderModelError) as exc:
                        reviewer_backup = None
                        run["reviewer_backup_blocked"] = getattr(exc, "reason", str(exc))
                review_backup_used = False
                review_backup_reason = None
                review_backup_dsh = None
                review_backup_identity = None
                review_backup_error = None
                review_backup_main_error = None
                _preflight_requested = args.get("review_preflight")
                if _preflight_requested is None:
                    _preflight_requested = cfg.get("review_preflight", True)
                if bool(_preflight_requested) and _optional_paid_setup_allowed(run, cfg):
                    preflight_limit = float(cfg.get("review_preflight_timeout",
                                                   45.0) or 45.0)
                    _remaining = job_budget.remaining_seconds()
                    if _remaining is not None:
                        preflight_limit = max(1.0, min(preflight_limit,
                                                       float(_remaining)))
                    # 3.10.0: a 5xx/dropped-stream pre-flight failure gets the
                    # same bounded retry policy as the paid reviewer before the
                    # backup is considered.  Auth and credit classes stay
                    # immediate: another attempt cannot fix them.
                    preflight_policy = health.RetryPolicy(
                        "reviewer",
                        base=getattr(cfg, "retry_backoff_base_seconds", 1.0),
                        cap=getattr(cfg, "retry_backoff_cap_seconds", 60.0),
                        jitter=0.0)
                    preflight_attempt = 0
                    preflight_retry_delays = []
                    preflight = None
                    _switch_class = None
                    while True:
                        preflight_attempt += 1
                        _attempt_limit = preflight_limit
                        _attempt_remaining = job_budget.remaining_seconds()
                        if _attempt_remaining is not None:
                            _attempt_limit = max(
                                1.0, min(float(preflight_limit),
                                         float(_attempt_remaining)))
                        preflight = _execute_once(
                            cfg, workspace,
                            ("Reply with exactly READY and nothing else. Do not "
                             "use tools, do not read or write files, do not run "
                             "commands."),
                            limit=_attempt_limit, progress_cb=progress_cb,
                            label="reviewer preflight %d" % round_no,
                            exclude_logs=used_logs, policy=reviewer_policy,
                            add_dirs=run["add_dirs"],
                            transport_name=run["transport"],
                            cancel_check=cancel_check, role="reviewer",
                            contributor_ok=job_contributor_ok,
                            dsh_bin=((selected_reviewer or {}).get("dsh_bin")
                                     or None),
                            patch=((selected_reviewer or {}).get("patch")
                                   or None),
                            mimo_variant=args.get("mimo_variant"),
                            model_spec=(
                                _preflight_probe_spec(
                                    cfg, selected_spec,
                                    dsh_bin=((selected_reviewer or {})
                                             .get("dsh_bin") or None))
                                or selected_spec),
                            whole_job_limit=job_budget.max_seconds)
                        if preflight.get("stop_reason") not in ("launch_error", "sandbox_unavailable"):
                            reviewer_executions.append(preflight)
                            _cost_settle(run, cost_ledger, "reviewer-preflight", preflight, job_budget,
                                         operation_id="reviewer-preflight-%d" % len(reviewer_executions))
                        used_logs.update(preflight.get("session_logs") or [])
                        _answered = (
                            preflight.get("status") == "ok"
                            and not preflight.get("stalled")
                            and not preflight.get("timed_out")
                            and "READY" in str(
                                preflight.get("answer") or "").upper())
                        if _answered:
                            break
                        _switch_class = reviewer_backup_mod.switch_class(
                            preflight)
                        if _switch_class not in (
                                "stream dropped",
                                "service unavailable (5xx)"):
                            break
                        _preflight_spent, _preflight_known = _running_cost(
                            executions + reviewer_executions)
                        _retry_allowed, _retry_why = (
                            preflight_policy.should_retry(
                                preflight_attempt,
                                health.classify_execution(preflight),
                                remaining_seconds=job_budget.remaining_seconds(),
                                spent=_preflight_spent,
                                ceiling=job_budget.max_cost_usd,
                                cost_known=_preflight_known))
                        if not _retry_allowed:
                            run["reviewer_preflight_retry"] = {
                                "attempt": preflight_attempt,
                                "class": _switch_class,
                                "stopped": _retry_why,
                            }
                            break
                        _preflight_delay = preflight_policy.delay(
                            preflight_attempt,
                            health.retry_after(str(
                                preflight.get("error") or "")))
                        preflight_retry_delays.append(_preflight_delay)
                        preflight_policy.sleep(_preflight_delay)
                    preflight_error_view = preflight
                    if (selected_spec is None and selected_reviewer
                            and selected_reviewer.get("legacy_wrapper")):
                        # A self-configuring wrapper runs its own provider.
                        # The default target stamped by _execute_once is
                        # not the wrapper's execution identity.
                        preflight_error_view = dict(
                            preflight, model_spec=None,
                            provider=selected_reviewer.get("provider"),
                            vendor=selected_reviewer.get("vendor"))
                    _preflight_text = " ".join(
                        str(preflight_error_view.get(key) or "")
                        for key in ("error", "stderr_tail", "status_detail"))
                    _family = provider_family(
                        text=_preflight_text, execution=preflight_error_view,
                        cfg=cfg)
                    # 3.10.0: a main reviewer that cannot even answer READY for
                    # a non-quality reason is switched before the paid round.
                    if not _answered and reviewer_backup is not None:
                        if _switch_class:
                            review_backup_reason = _switch_class
                            review_backup_dsh = reviewer_backup["bin"]
                            review_backup_main_error = (
                                api.redact_secrets(str(
                                    preflight.get("error") or ""))[:500])
                            _backup_limit = preflight_limit
                            _backup_remaining = job_budget.remaining_seconds()
                            if _backup_remaining is not None:
                                _backup_limit = max(
                                    1.0, min(float(preflight_limit),
                                             float(_backup_remaining)))
                            _backup_preflight = _execute_once(
                                cfg, workspace,
                                ("Reply with exactly READY and nothing else. Do not "
                                 "use tools, do not read or write files, do not run "
                                 "commands."),
                                limit=_backup_limit, progress_cb=progress_cb,
                                label="reviewer backup preflight %d" % round_no,
                                exclude_logs=used_logs, policy=reviewer_policy,
                                add_dirs=run["add_dirs"],
                                transport_name=run["transport"],
                                cancel_check=cancel_check,
                                dsh_bin=reviewer_backup["bin"],
                                role="reviewer",
                                contributor_ok=job_contributor_ok,
                                mimo_variant=args.get("mimo_variant"),
                                # A MiMo backup ping runs the probe model
                                # (flash); other backups keep the default
                                # target exactly as before.
                                model_spec=_preflight_probe_spec(
                                    cfg, backup_spec,
                                    dsh_bin=reviewer_backup["bin"]) or backup_spec,
                                whole_job_limit=job_budget.max_seconds)
                            if _backup_preflight.get("stop_reason") not in ("launch_error", "sandbox_unavailable"):
                                reviewer_executions.append(_backup_preflight)
                                _cost_settle(run, cost_ledger, "reviewer-preflight", _backup_preflight, job_budget,
                                             operation_id="reviewer-preflight-%d" % len(reviewer_executions))
                            used_logs.update(
                                _backup_preflight.get("session_logs") or [])
                            review_backup_identity = (
                                reviewer_backup_mod.identity(
                                    cfg, _backup_preflight))
                            _backup_answered = (
                                _backup_preflight.get("status") == "ok"
                                and not _backup_preflight.get("stalled")
                                and not _backup_preflight.get("timed_out")
                                and "READY" in str(
                                    _backup_preflight.get("answer") or "").upper())
                            if _backup_answered:
                                review_backup_used = True
                                preflight = _backup_preflight
                                review_preflight_record = _backup_preflight
                                _answered = True
                                _backup_banner = reviewer_backup_mod.banner(
                                    cfg, _switch_class, _backup_preflight)
                                run["reviewer_backup"] = {
                                    "used": True,
                                    "status": "preflight_ok",
                                    "vendor": review_backup_identity["vendor"],
                                    "model": review_backup_identity["model"],
                                    "reason_class": _switch_class,
                                    "main_error": review_backup_main_error,
                                    "banner": _backup_banner,
                                }
                                _emit_run_event(run, cfg, "reviewer_backup", {
                                    "round": round_no,
                                    "status": "preflight_ok",
                                    "vendor": review_backup_identity["vendor"],
                                    "model": review_backup_identity["model"],
                                    "reason_class": _switch_class,
                                    "banner": _backup_banner,
                                })
                                _persist(run, cfg,
                                         "review-%d_backup_preflight" % round_no)
                            else:
                                review_backup_error = api.redact_secrets(
                                    str(_backup_preflight.get("error")
                                        or "backup pre-flight did not answer "
                                           "READY"))[:500]
                    _preflight_infra = _preflight_infrastructure_failure(
                        preflight)
                    if (not _answered and reviewer_backup is None
                            and not reviewer_paused
                            and not _preflight_infra):
                        # R5: no eligible cross-vendor reviewer passed. Pause
                        # with ONE question instead of failing silently or
                        # starting a same-vendor backup.
                        reviewer_paused = True
                        review_status = "paused"
                        run["status"] = "needs_input"
                        run["review_status"] = "paused"
                        run["review_in_flight"] = False
                        run["reviewer_attention"] = (
                            reviewer_vendor.build_attention(
                                candidates,
                                run.get("builder_vendors") or [],
                                round_no=round_no,
                                policy=str(cfg.get(
                                    "reviewer_same_vendor_policy") or "ask")))
                        run["reviewer_attention_reason"] = (
                            run.get("reviewer_backup_blocked")
                            or "no_cross_vendor_reviewer")
                        _pre_message = provider_error_message(
                            preflight_error_view, cfg, role="reviewer")
                        run["reviewer_preflight"] = {
                            "status": "error",
                            "error": api.redact_secrets(str(
                                preflight.get("error") or ""))[:500],
                            "message": _pre_message,
                            "vendor": ((review_backup_identity or {}).get(
                                "vendor") or _provider_label(_family)),
                            "model": (review_backup_identity or {}).get(
                                "model"),
                            "seconds": preflight.get("seconds"),
                            "attempts": preflight_attempt,
                        }
                        run["review_error"] = _pre_message
                        run["reviewer_choice"] = {
                            "status": "paused", "same_vendor": False,
                            "chosen_by_user": False,
                            "reason": run["reviewer_attention_reason"],
                        }
                        _persist(run, cfg, "review-%d_paused" % round_no)
                        break
                    if not _answered:
                        if review_backup_identity is not None:
                            # Attribute the failure to the reviewer that
                            # actually ran. The main reviewer's family and its
                            # "balance is empty" sentence must not leak into a
                            # backup vendor's quota diagnosis.
                            try:
                                _message = reviewer_backup_mod.error_message(
                                    cfg, review_backup_error or "",
                                    role="reviewer")
                            except Exception:
                                _label = (review_backup_identity or {}).get(
                                    "label") or "unknown/unknown"
                                _message = (
                                    "%s reviewer failed (attribution "
                                    "unavailable)" % _label)
                        else:
                            _message = provider_error_message(
                                preflight_error_view, cfg, role="reviewer")
                        if review_backup_error:
                            run["reviewer_backup"] = {
                                "used": True,
                                "status": "error",
                                "vendor": (review_backup_identity or {}).get(
                                    "vendor", "unknown"),
                                "model": (review_backup_identity or {}).get(
                                    "model", "unknown"),
                                "reason_class": review_backup_reason,
                                "main_error": api.redact_secrets(
                                    str(preflight.get("error") or ""))[:500],
                                "backup_error": review_backup_error,
                            }
                            _emit_run_event(run, cfg, "reviewer_backup", {
                                "round": round_no,
                                "status": "error",
                                "vendor": (review_backup_identity or {}).get(
                                    "vendor", "unknown"),
                                "model": (review_backup_identity or {}).get(
                                    "model", "unknown"),
                                "reason_class": review_backup_reason,
                                "main_error": run["reviewer_backup"].get(
                                    "main_error"),
                                "error": review_backup_error,
                            })
                        _raw = api.redact_secrets(
                            str(preflight.get("error") or ""))[:500]
                        run["reviewer_preflight"] = {
                            "status": "error",
                            "error": _raw or "pre-flight did not answer READY",
                            "message": _message,
                            "vendor": ((review_backup_identity or {}).get(
                                "vendor") or _provider_label(_family)),
                            "seconds": preflight.get("seconds"),
                            "attempts": preflight_attempt,
                            "retry_delays": list(preflight_retry_delays),
                        }
                        run["review_error"] = _message
                        if _preflight_infra:
                            # Infrastructure, not "no reviewer exists": the
                            # build is intact, so degrade to ok_unreviewed
                            # with a precise reason instead of asking the
                            # operator to choose a reviewer that just timed
                            # out.
                            run["review_degraded_reason"] = (
                                "reviewer_preflight_%s"
                                % (str(preflight.get("stop_reason")
                                       or "infrastructure")))
                            run["status_detail"] = (
                                "builder finished; the reviewer pre-flight "
                                "was stopped by %s and no independent review "
                                "ran; deliverables were not verified."
                                % (str(preflight.get("stop_reason")
                                       or "an infrastructure fault")))
                        review_status = "error"
                        review_error = _message
                        run["review_in_flight"] = False
                        try:
                            review_progress.interrupt(
                                "reviewer pre-flight failed: %s" % _message)
                            run["review_partial"] = review_progress.snapshot()
                            if checkpoint:
                                checkpoint.finish(
                                    "review-%d" % round_no,
                                    status="interrupted",
                                    partial=review_progress.snapshot())
                        except Exception:
                            pass
                        _persist(run, cfg, "review-%d_preflight" % round_no)
                        review = preflight
                        break
                    review_preflight_record = preflight
                    run["reviewer_preflight"] = {
                        "status": "ok",
                        "seconds": preflight.get("seconds"),
                        "attempts": preflight_attempt,
                        "retry_delays": list(preflight_retry_delays),
                        "model": ((review_backup_identity or {}).get("model")
                                  or getattr(cfg, "dsh_model", None)),
                        "backend": ("backup" if review_backup_used
                                    else "main"),
                        "reviewed_by": ("backup" if review_backup_used
                                        else "main"),
                        "vendor": ((review_backup_identity or {}).get("vendor")
                                   if review_backup_used else None),
                        "checked_at": time.strftime(
                            "%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "tokens_in": preflight.get("tokens_in"),
                        "cache_read_tokens": preflight.get("cache_read_tokens"),
                        "tokens_out": preflight.get("tokens_out"),
                        "total_tokens": preflight.get("total_tokens"),
                        "cost": preflight.get("estimated_cost_usd"),
                        "cost_known": preflight.get("cost_known"),
                    }
                    _persist(run, cfg, "review-%d_preflight_ok" % round_no)
                # Durable in-flight marker: the detached job wrapper reads
                # this record after the handler returns and refuses to close
                # the job while the paid review phase is still running.
                run["review_in_flight"] = True
                run["review_in_flight_round"] = int(round_no)
                _persist(run, cfg, "review-%d" % round_no)
                if trace:
                    trace.event("review-%d" % round_no, "start",
                                deliverables=len(deliverable_files))
                review_before = safety.snapshot_workspace(workspace)
                retry_policy = health.RetryPolicy(
                    "reviewer",
                    base=getattr(cfg, "retry_backoff_base_seconds", 1.0),
                    cap=getattr(cfg, "retry_backoff_cap_seconds", 60.0),
                    jitter=0.0)
                review = None
                violations = []
                review_attempt = 1
                reviewer_blocked = (health_board.quarantine_block("reviewer")
                                    if getattr(cfg, "health_gate", True)
                                    else None)
                if reviewer_blocked:
                    review = {"status": "error", "error": reviewer_blocked,
                              "seconds": 0, "estimated_cost_usd": None,
                              "cost_known": False, "session_logs": []}
                    _emit_run_event(run, cfg, "progress",
                                    health.structured_attention(
                                        "reviewer", health_board.snapshot().get(
                                            "components", {}).get("reviewer"),
                                        run_id=run["id"]))
                while review is None or (
                        review.get("status") != "ok"
                        and not reviewer_blocked):
                    review_target = backup_spec if review_backup_used else selected_spec
                    _revw_single = _single_worker_for_target(
                        review_target,
                        max(1, int(run.get("subagents") or 1)))
                    _revw_workers = ([_revw_single]
                                     if _revw_single is not None else [])
                    _revw_estimate = (_worker_phase_estimate(
                        cfg, _revw_workers,
                        max(1, int(run.get("subagents") or 1)),
                        job_budget.phase_limit(limit), "reviewer")
                        if _revw_workers else None)
                    if not _revw_workers and not _optional_paid_setup_allowed(run, cfg):
                        _revw_estimate = {"cost_usd": None, "cost_known": False,
                                          "model": "unresolved-reviewer"}
                    admission = _cost_admit(
                        run, cfg, cost_ledger, "reviewer",
                        max(1, int(run.get("subagents") or 1)),
                        job_budget.phase_limit(limit), job_budget,
                        estimate=_revw_estimate)
                    if admission and admission.get("error"):
                        review = {
                            "status": "error",
                            "stop_reason": "budget",
                            "error": ("cost admission refused the reviewer: %s"
                                      % admission["error"]),
                            "seconds": 0, "estimated_cost_usd": None,
                            "cost_known": False, "session_logs": [],
                        }
                        run["status"] = "budget_exceeded"
                        run["stop_reason"] = "budget"
                        run["status_detail"] = status_mod.STATUS_MEANING[
                            "budget_exceeded"]
                        if checkpoint:
                            try:
                                checkpoint.interrupted(review["error"])
                            except Exception:
                                pass
                        break
                    live_guard = None
                    review_prior, _review_known = _guard_prior(
                        admission,
                        *_running_cost(executions + reviewer_executions))
                    review_vendor = _prompt_vendor_for_target(cfg, review_target)
                    review_model = (_spec_field(review_target, "model")
                                    or getattr(cfg, "dsh_model", None))
                    if job_budget.max_cost_usd is not None:
                        if review_vendor == "dsh":
                            rates, _ = _prices_for(review_model, _reviewer_price_table(cfg))
                            guard_model = review_model
                            guard_prices = {review_model: rates}
                        else:
                            guard_model, guard_prices = _worker_price_table(
                                cfg, review_vendor, review_model)
                        live_guard = budget_mod.LiveCostGuard(
                            limit=job_budget.max_cost_usd,
                            reserved=(admission or {}).get("estimate", {}).get(
                                "cost_usd") or 0.0,
                            prior_committed=review_prior,
                            prior_known=_review_known,
                            model=guard_model, prices=guard_prices)

                    def review_live_cb(event, parsed, _guard=live_guard):
                        if _guard is None:
                            return None
                        usage = _usage_from_pair(event, parsed if "parsed" in dir() else None)
                        if not usage:
                            return None
                        observed_model = _model_from_pair(event, parsed)
                        if review_vendor == "codex":
                            observed_model = guard_model
                        if _guard.observe(usage, observed_model):
                            return "budget"
                        return None

                    if review_vendor != "dsh":
                        review_live_cb = _worker_usage_observer(cfg, live_guard, review_target)
                    review = _execute_once(
                        cfg, workspace, review_task,
                        limit=job_budget.phase_limit(limit),
                        progress_cb=_reviewer_progress_cb,
                        label=(("reviewer backup round %d" % round_no)
                               if review_backup_used
                               else ("reviewer round %d" % round_no)),
                        exclude_logs=used_logs, policy=reviewer_policy,
                        add_dirs=run["add_dirs"],
                        transport_name=run["transport"],
                        cancel_check=cancel_check,
                        live_usage_cb=review_live_cb,
                        dsh_bin=(review_backup_dsh
                                 if review_backup_used
                                 else (selected_reviewer or {}).get("dsh_bin")),
                        patch=((selected_reviewer or {}).get("patch")
                               if not review_backup_used else None),
                        mimo_variant=args.get("mimo_variant"),
                        model_spec=backup_spec if review_backup_used else selected_spec,
                        role="reviewer",
                        contributor_ok=job_contributor_ok,
                        whole_job_limit=job_budget.max_seconds)
                    reviewer_executions.append(review)
                    used_logs.update(review.get("session_logs") or [])
                    _review_answer_text = str(review.get("answer") or "")
                    if _review_answer_text:
                        try:
                            review_progress.feed_progress(
                                _review_answer_text, final=True)
                        except Exception:
                            pass
                        review["answer"] = (
                            review_progress_mod.strip_progress_lines(
                                _review_answer_text))
                    if review.get("child_sessions_in_flight"):
                        # A reviewer process that exited while a background
                        # child session was still writing has not completed
                        # the phase. Never let that review pass the gate.
                        review["status"] = "error"
                        review["error"] = (
                            "reviewer child session was still writing when the "
                            "reviewer process exited")
                        review["review_phase_in_flight"] = True
                        run["review_in_flight"] = True
                    _cost_settle(run, cost_ledger, "reviewer", review,
                                 job_budget,
                                 operation_id=(admission or {}).get(
                                     "reservation", {}).get("id"))
                    if str(review.get("stop_reason")) == "budget":
                        # A live budget kill is an interruption, not a normal
                        # completed review phase.
                        if checkpoint:
                            try:
                                checkpoint.interrupted(
                                    "live cost usage crossed the whole-job "
                                    "ceiling during the reviewer")
                                try:
                                    review_progress.interrupt(
                                        "whole-job budget stopped the reviewer")
                                    run["review_partial"] = review_progress.snapshot()
                                    checkpoint.finish(
                                        "review-%d" % round_no,
                                        status="interrupted",
                                        partial=review_progress.snapshot())
                                except Exception:
                                    pass
                            except Exception:
                                pass
                    review_after = safety.snapshot_workspace(workspace)
                    violations = safety.diff_workspace(
                        review_before, review_after,
                        allowed=("REVIEW.md", "REVIEW.partial.md",
                                 "REVIEW.partial.json",
                                 ".browser-evidence/", "EVIDENCE.json",
                                 # Per-run MiMo permission config written by
                                 # the worker adapter before the child starts,
                                 # never by the reviewer itself.
                                 "mimocode.jsonc"))
                    if violations:
                        review["status"] = "error"
                        review["error"] = (
                            "reviewer modified files outside REVIEW.md: %s"
                            % ", ".join(
                                "%s (%s)" % (item["path"], item["change"])
                                for item in violations[:8]))
                        review["write_violations"] = violations
                        _review_health = _health_record(
                            health_board, "reviewer", review)
                        _health_attention(run, cfg, "reviewer",
                                          _review_health)
                        break
                    if review.get("status") == "ok":
                        _health_record(health_board, "reviewer", review)
                        break
                    _review_health = _health_record(
                        health_board, "reviewer", review)
                    _health_attention(run, cfg, "reviewer", _review_health)
                    spent_now, known_now = _running_cost(
                        executions + reviewer_executions)
                    allowed, reason = retry_policy.should_retry(
                        review_attempt,
                        health.classify_execution(review),
                        remaining_seconds=job_budget.remaining_seconds(),
                        spent=spent_now,
                        ceiling=job_budget.max_cost_usd,
                        cost_known=known_now)
                    if not allowed:
                        _switch_class = None
                        if (reviewer_backup is not None
                                and not review_backup_used):
                            _switch_class = (
                                reviewer_backup_mod.switch_class(
                                    review, retries_exhausted=True))
                        if _switch_class:
                            # Non-quality transport failure after the bounded
                            # retries: re-run this same round immediately with
                            # the backup reviewer. The switch is per round and
                            # never sticky across jobs.
                            review_backup_used = True
                            review_backup_reason = _switch_class
                            review_backup_dsh = reviewer_backup["bin"]
                            review_backup_identity = (
                                reviewer_backup_mod.identity(cfg, review))
                            review_backup_main_error = api.redact_secrets(
                                str(review.get("error") or ""))[:500]
                            review["retry"] = {
                                "attempt": review_attempt,
                                "stopped": ("switched to backup reviewer: %s"
                                            % _switch_class),
                            }
                            _switch_banner = reviewer_backup_mod.banner(
                                cfg, _switch_class, review)
                            run["reviewer_backup"] = {
                                "used": True,
                                "status": "switching",
                                "vendor": review_backup_identity["vendor"],
                                "model": review_backup_identity["model"],
                                "reason_class": _switch_class,
                                "main_error": review_backup_main_error,
                                "banner": _switch_banner,
                            }
                            _emit_run_event(run, cfg, "reviewer_backup", {
                                "round": round_no,
                                "status": "switching",
                                "vendor": review_backup_identity["vendor"],
                                "model": review_backup_identity["model"],
                                "reason_class": _switch_class,
                                "banner": _switch_banner,
                            })
                            _persist(run, cfg,
                                     "review-%d_backup_switch" % round_no)
                            if progress_cb:
                                try:
                                    progress_cb(
                                        "reviewer: main failed (%s); retrying "
                                        "this round with the backup reviewer"
                                        % _switch_class)
                                except Exception:
                                    pass
                            continue
                        review["retry"] = {
                            "attempt": review_attempt,
                            "stopped": reason,
                        }
                        break
                    writing = ((reviewer_policy or {}).get("sandbox")
                               != "read-only")
                    safe, changes = health.side_effect_guard(
                        workspace, review_before, phase="reviewer",
                        writing=writing)
                    if not safe:
                        review["retry"] = {
                            "attempt": review_attempt,
                            "stopped": ("previous reviewer attempt changed "
                                        "files outside allowed evidence"),
                            "changes": changes[:8],
                        }
                        break
                    delay = retry_policy.delay(
                        review_attempt,
                        health.retry_after(
                            str(review.get("error") or "")))
                    review["retry"] = {
                        "attempt": review_attempt,
                        "next_delay_seconds": delay,
                        "class": health.classify_execution(review),
                    }
                    try:
                        health_board.record_retry(
                            "reviewer", health.classify_execution(review),
                            error=api.redact_secrets(str(
                                review.get("error") or "")),
                            retry_after=health.retry_after(str(
                                review.get("error") or "")))
                    except Exception:
                        pass
                    retry_policy.sleep(delay)
                    review_attempt += 1
                # Read-only DSH cannot write REVIEW.md; the connector persists
                # the reviewer's final report after checking the write guard.
                if review is None:
                    review = {"status": "error", "error": "reviewer not run",
                              "seconds": 0, "estimated_cost_usd": None,
                              "cost_known": False, "session_logs": []}
                prior_review_attempts = [
                    execution for execution in reviewer_executions[review_execution_start:]
                    if execution is not review and execution is not review_preflight_record
                ]
                _materialize_review(workspace, review)
                review["write_violations"] = violations
                if review_backup_used:
                    if review.get("status") == "ok":
                        # The successful backup execution is authoritative:
                        # refresh before building the final metadata, otherwise
                        # an inferred label can still name the failed main
                        # reviewer's model.
                        review_backup_identity = reviewer_backup_mod.identity(
                            cfg, review)
                    elif review_backup_identity is None:
                        review_backup_identity = reviewer_backup_mod.identity(
                            cfg, review)
                    if review.get("status") == "ok":
                        run["reviewed_by"] = "backup"
                        run["reviewed_by_line"] = reviewer_backup_mod.banner(
                            cfg, review_backup_reason, review)
                        run["reviewer_backup"] = {
                            "used": True,
                            "status": "ok",
                            "vendor": review_backup_identity["vendor"],
                            "model": review_backup_identity["model"],
                            "reason_class": review_backup_reason,
                            "main_error": review_backup_main_error,
                            "banner": run["reviewed_by_line"],
                        }
                        _emit_run_event(run, cfg, "reviewer_backup", {
                            "round": round_no,
                            "status": "ok",
                            "vendor": review_backup_identity["vendor"],
                            "model": review_backup_identity["model"],
                            "reason_class": review_backup_reason,
                            "banner": run["reviewed_by_line"],
                        })
                    else:
                        # Capture the backup's own error before anything else
                        # rewrites review["error"]. The main reviewer's error
                        # stays in reviewer_backup.main_error and is never
                        # classified as the backup vendor's balance claim.
                        backup_error_text = str(review.get("error") or "")
                        try:
                            attributed_error = reviewer_backup_mod.error_message(
                                cfg, backup_error_text, role="reviewer")
                        except Exception:
                            _label = (review_backup_identity or {}).get(
                                "label") or "unknown/unknown"
                            attributed_error = (
                                "%s reviewer failed (attribution unavailable)"
                                % _label)
                        review["error"] = attributed_error
                        run["reviewer_backup"] = {
                            "used": True,
                            "status": "error",
                            "vendor": review_backup_identity["vendor"],
                            "model": review_backup_identity["model"],
                            "reason_class": review_backup_reason,
                            "main_error": review_backup_main_error,
                            "backup_error": api.redact_secrets(
                                attributed_error)[:500],
                        }
                        _emit_run_event(run, cfg, "reviewer_backup", {
                            "round": round_no,
                            "status": "error",
                            "vendor": review_backup_identity["vendor"],
                            "model": review_backup_identity["model"],
                            "reason_class": review_backup_reason,
                        })
                if review.get("status") != "ok":
                    try:
                        interrupted_text, _ = _read_review(workspace)
                    except Exception:
                        interrupted_text = ""
                    interrupted_combined = "\n".join(
                        part for part in (interrupted_text or "",
                                          str(review.get("answer") or ""))
                        if part)
                    try:
                        # Flush any final protocol line, then harvest the
                        # interrupted report with its section severity intact.
                        review_progress.feed_progress(
                            interrupted_combined, final=True)
                        for interrupted_defect in (
                                review_progress_mod.extract_defect_records(
                                    interrupted_combined)):
                            review_progress.add_defect(
                                interrupted_defect["text"],
                                evidence=(interrupted_defect.get("evidence")
                                          or "interrupted reviewer output"),
                                severity=interrupted_defect.get("severity")
                                or "blocking",
                                carried_over=True)
                        review_progress.interrupt(
                            str(review.get("error") or "review interrupted"))
                        run["review_partial"] = review_progress.snapshot()
                    except Exception:
                        pass
                report_text, report_path = _read_review(workspace)
                carried_defects = []
                if partial_arg:
                    try:
                        merged_text, carried_defects = review_progress_mod.merge_review(
                            report_text, partial_arg)
                        if merged_text and merged_text != report_text:
                            review_progress_mod.write_atomic(
                                Path(workspace) / "REVIEW.md", merged_text)
                            report_text = merged_text
                            report_path = str(Path(workspace) / "REVIEW.md")
                    except Exception:
                        carried_defects = []
                parsed = parse_review(report_text, review.get("answer") or "",
                                      task_type=run.get("task_type"),
                                      prefer_sections=bool(carried_defects))
                score = parsed.get("score")
                blocking = int(parsed.get("blocking_defects") or 0)
                defects = list(parsed.get("defects") or [])
                if carried_defects:
                    # ``merge_review`` writes carried findings into the new
                    # report, so parse_review already counted them.  Match on
                    # (normalised text, severity group): a finding repeated
                    # under the wrong heading must not be silently suppressed.
                    known = set()
                    for parsed_defect in (
                            review_progress_mod.extract_defect_records(
                                report_text or "")):
                        parsed_key = review_progress_mod.normalise_text(
                            parsed_defect.get("text"))
                        if parsed_key:
                            # The actual heading decides placement; an inline
                            # tag must not hide a wrong-heading repeat.
                            known.add((parsed_key,
                                       review_progress_mod.severity_group(
                                           parsed_defect.get("section")
                                           or parsed_defect.get("severity"))))
                    for carried_item in carried_defects:
                        carried_text = (carried_item.get("text")
                                        if isinstance(carried_item, dict)
                                        else str(carried_item))
                        carried_key = review_progress_mod.normalise_text(
                            carried_text)
                        carried_severity = (
                            carried_item.get("severity")
                            if isinstance(carried_item, dict) else None
                        ) or "blocking"
                        carried_group = review_progress_mod.severity_group(
                            carried_severity)
                        if not carried_key:
                            continue
                        if (carried_key, carried_group) in known:
                            continue
                        defects.append(carried_text)
                        known.add((carried_key, carried_group))
                        if carried_group == "blocking":
                            blocking += 1
                fixes = list(parsed.get("fixes") or [])
                # F2 block mode: one additional blocking defect, merged after
                # the reviewer parse so even a 10/10 review must revise.
                if plan_mode == "block":
                    defects, fixes, blocking = _merge_plan_contract_defect(
                        plan_result, defects, fixes, blocking)
                score_missing = False
                reprompt_record = None
                if (score is None and review.get("status") == "ok"
                        and reused is None):
                    # 3.9.4: one score re-prompt before declaring the review
                    # unscored.  The same reviewer session is resumed when it
                    # has an id; only a dead session gets a fresh short call.
                    reprompt_record = _reprompt_review_score(
                        cfg, workspace, review, report_text,
                        round_no=round_no, policy=reviewer_policy,
                        transport_name=run["transport"],
                        limit=job_budget.phase_limit(limit),
                        cancel_check=cancel_check, budget=job_budget,
                        used_logs=used_logs,
                        dsh_bin=(review_backup_dsh
                                 if review_backup_used else (selected_reviewer or {}).get("dsh_bin")),
                        model_spec=backup_spec if review_backup_used else selected_spec,
                        patch=None if review_backup_used else (selected_reviewer or {}).get("patch"),
                        contributor_ok=job_contributor_ok,
                        allow_paid=_optional_paid_setup_allowed(run, cfg))
                    if reprompt_record.get("attempted"):
                        reviewer_executions.append(reprompt_record)
                        _cost_settle(run, cost_ledger, "reviewer-score-followup",
                                     reprompt_record, job_budget,
                                     operation_id="reviewer-score-followup-%d" % len(reviewer_executions))
                        for _log in reprompt_record.get("session_logs") or []:
                            used_logs.add(_log)
                    if reprompt_record.get("score") is not None:
                        recovered_score = float(reprompt_record["score"])
                        # The reviewer's own report sections decide the
                        # blocking count.  The follow-up score is recorded for
                        # audit, but it can never add a blocking defect the
                        # reviewer never listed (no invented fix demand).  A
                        # score-only reply (missing "Blocking defects:")
                        # likewise keeps the report count instead of a
                        # fabricated zero.
                        reply_blocking = reprompt_record.get("blocking")
                        if reply_blocking is not None:
                            reply_blocking = int(reply_blocking)
                            if reply_blocking > blocking:
                                reprompt_record["blocking_disagreement"] = {
                                    "report": blocking,
                                    "reprompt": reply_blocking}
                        report_text = _append_score_to_review(
                            workspace, recovered_score, blocking, report_text)
                        report_path = str(Path(workspace) / "REVIEW.md")
                        # Reparse the augmented report with the original task
                        # type and carried-section preference: the creative
                        # visual-impact cap and the section-derived review
                        # fields must apply exactly as on the normal scored
                        # path, never the raw re-prompt number.
                        rescored = parse_review(
                            report_text, review.get("answer") or "",
                            task_type=run.get("task_type"),
                            prefer_sections=bool(carried_defects))
                        if rescored.get("score") is not None:
                            score = float(rescored["score"])
                            blocking = int(
                                rescored.get("blocking_defects") or 0)
                            defects = list(rescored.get("defects") or [])
                            fixes = list(rescored.get("fixes") or [])
                            parsed = rescored
                        else:
                            score = recovered_score
                if score is None and review.get("status") == "ok":
                    # Unscored review: score stays None and the reviewer's
                    # real blocking count/defects are untouched.  Never
                    # fabricate 0.0 or a synthetic blocking defect.
                    score_missing = True
                if (isinstance(run.get("audit"), dict)
                        and run["audit"].get("sampled")
                        and audit_review_active):
                    try:
                        audit_done = audit_mod.finish(
                            run["audit"], report_text, cfg)
                        audit_blocking = int(
                            audit_done.get("blocking_count") or 0)
                        run["audit"]["report_round"] = int(round_no)
                        if not audit_done.get("ran"):
                            audit_blocking = max(audit_blocking, 1)
                            # Persist the synthetic blocking item so the next
                            # round carries a focused re-audit block instead of
                            # an ordinary review with an empty list.
                            run["audit"]["blocking"] = (
                                audit_done.get("blocking") or [{
                                    "id": "AUD-0",
                                    "text": ("audit section missing from the "
                                             "reviewer report"),
                                    "evidence": "",
                                }])
                            run["audit"]["blocking_count"] = audit_blocking
                            run["audit"]["verdict"] = "blocked"
                            defects.append(
                                "audit section missing from the reviewer report; "
                                "the sampled audit must report score, blocking "
                                "and spot checks")
                        if audit_blocking:
                            blocking += audit_blocking
                            if score is None or score > 7.0:
                                score = 7.0
                            for item in audit_done.get("blocking") or []:
                                text = str(item.get("text") or "audit blocking")
                                evidence = str(item.get("evidence") or "")
                                defects.append(
                                    "audit: %s%s" % (
                                        text,
                                        (" | evidence: " + evidence)
                                        if evidence else ""))
                            fixes.append(
                                "fix the audit blocking list; the finding crew "
                                "re-audits only those items")
                    except Exception as exc:
                        run["audit"]["error"] = api.redact_secrets(
                            str(exc))[:300]
                entry = {
                    "round": round_no,
                    "kind": "review",
                    "score": score,
                    "score_missing": bool(score_missing),
                    "score_status": ("score_missing" if score_missing else
                                     ("scored" if score is not None
                                      else "review_failed")),
                    "blocking_defects": blocking,
                    "defects": defects,
                    "fixes": fixes,
                    # Item 2: pre-existing findings are kept separate from the
                    # change's blocking defects so the run record and result
                    # can show them without ever treating them as blockers.
                    "follow_ups": list(parsed.get("follow_ups") or []),
                    "blocking_follow_ups": list(
                        parsed.get("blocking_follow_ups") or []),
                    "non_blocking_follow_ups": list(
                        parsed.get("non_blocking_follow_ups") or []),
                    "visual_impact": parsed.get("visual_impact"),
                    "creative_cap": bool(parsed.get("creative_cap")),
                    "seconds": review.get("seconds"),
                    "cost": review.get("estimated_cost_usd"),
                    "priced_cost_subtotal_usd": review.get("priced_cost_subtotal_usd"),
                    "tokens_in": review.get("tokens_in"),
                    "cache_read_tokens": review.get("cache_read_tokens"),
                    "tokens_out": review.get("tokens_out"),
                    "total_tokens": review.get("total_tokens"),
                    "usage": review.get("usage"),
                    "cost_known": review.get("cost_known"),
                    "models": review.get("models"),
                    "usage_unknown_reason": review.get("usage_unknown_reason"),
                    "status": review.get("status"),
                    "reviewed_by": ("backup" if review_backup_used
                                    else "main"),
                    "reviewer_backend": ("backup" if review_backup_used
                                         else "main"),
                    "reviewer_backup": (dict(run.get("reviewer_backup") or {})
                                        if review_backup_used else None),
                    "error": review.get("error"),
                    "stalled": bool(review.get("stalled")),
                    "stalled_step": review.get("stalled_step"),
                    "report": report_path,
                    "report_text": report_text,
                    "session_logs": review.get("session_logs") or [],
                    "write_violations": violations,
                    "sandbox": reviewer_policy,
                    "transport": review.get("transport"),
                    "accepted": bool(not score_missing
                                     and score is not None
                                     and score >= DEFAULT_QUALITY_TARGET
                                     and blocking == 0),
                }
                if prior_review_attempts:
                    _merge_review_execution_usage(entry, prior_review_attempts)
                if reprompt_record is not None:
                    # Record skipped/budget-refused attempts too: the run and
                    # journal should say the connector tried, and why it did
                    # not launch a paid call.
                    if reprompt_record.get("attempted"):
                        entry = _merge_reprompt_usage(entry, reprompt_record)
                    run.setdefault("review_score_reprompts", []).append(
                        reprompt_record)
                    _emit_run_event(run, cfg, "score_reprompt", {
                        "round": round_no,
                        "method": reprompt_record.get("method"),
                        "status": reprompt_record.get("status"),
                        "fallback_used": reprompt_record.get("fallback_used"),
                        "score": reprompt_record.get("score"),
                        "blocking": reprompt_record.get("blocking"),
                        "contract_complete": reprompt_record.get(
                            "contract_complete"),
                        "seconds": reprompt_record.get("seconds"),
                        "tokens_in": reprompt_record.get("tokens_in"),
                        "cache_read_tokens": reprompt_record.get(
                            "cache_read_tokens"),
                        "tokens_out": reprompt_record.get("tokens_out"),
                        "total_tokens": reprompt_record.get("total_tokens"),
                        "cost": reprompt_record.get("estimated_cost_usd"),
                        "cost_known": reprompt_record.get("cost_known"),
                        "session_id": reprompt_record.get("session_id"),
                    })
                if score_missing:
                    run["review_score_missing"] = True
                    _unscored = run.setdefault("review_unscored_rounds", [])
                    if int(round_no) not in _unscored:
                        _unscored.append(int(round_no))
                if review_preflight_record is not None:
                    entry = _merge_preflight_usage(
                        entry, review_preflight_record, cfg)
                    entry["preflight"] = {
                        "status": "ok",
                        "seconds": review_preflight_record.get("seconds"),
                        "tokens_in": entry["preflight_usage"]["tokens_in"],
                        "cache_read_tokens": entry["preflight_usage"][
                            "cache_read_tokens"],
                        "tokens_out": entry["preflight_usage"]["tokens_out"],
                        "total_tokens": entry["preflight_usage"]["total_tokens"],
                        "cost": entry["preflight_usage"]["cost"],
                        "cost_known": entry["preflight_usage"]["cost_known"],
                    }
                entry.update(_review_round_usage(entry, cfg))
                try:
                    persist_signatures(review_rounds, entry)
                except Exception:
                    entry.setdefault("signatures", [])
                    entry.setdefault("first_seen_round", {})
                review_rounds.append(entry)
                _record_review_failure_notes(run, cfg, entry)
                if not review.get("review_phase_in_flight"):
                    run["review_in_flight"] = False
                run["reviewer_usage"] = _reviewer_usage_aggregate(review_rounds)
                run["reviewer_cost_known"] = run["reviewer_usage"]["cost_known"]
                try:
                    if review.get("status") == "ok":
                        # Only a completed reviewer may close the checkpoint.
                        # An error/timeout must leave the partial interrupted so
                        # the next resume can hand its findings to a new
                        # reviewer instead of treating them as finished.
                        completed_defects = (
                            review_progress_mod.extract_defect_records(
                                report_text or review.get("answer") or ""))
                        if not completed_defects and defects:
                            completed_defects = [
                                {"text": item,
                                 "severity": ("blocking" if index < blocking
                                              else "non-blocking")}
                                for index, item in enumerate(defects)]
                        review_progress.complete(
                            report_text, defects=completed_defects)
                    run["review_partial"] = review_progress.snapshot()
                except Exception:
                    pass
                # R3: attach the parseable score to the reviewer execution so
                # the per-model aggregate attributes it to the reviewer model.
                if score is not None:
                    review["quality_score"] = score
                if checkpoint and str(review.get("stop_reason")) != "budget":
                    try:
                        checkpoint.finish(
                            "review-%d" % round_no,
                            status=_checkpoint_status(review.get("status")),
                            score=score, blocking=blocking,
                            accepted=entry["accepted"],
                            defects=defects, fixes=fixes,
                            signatures=entry.get("signatures"),
                            first_seen_round=entry.get("first_seen_round"),
                            visual_impact=entry["visual_impact"],
                            creative_cap=entry["creative_cap"],
                            seconds=entry.get("seconds"),
                            cost=entry.get("cost"),
                            priced_cost_subtotal_usd=entry.get("priced_cost_subtotal_usd"),
                            tokens_in=entry.get("tokens_in"),
                            cache_read_tokens=entry.get("cache_read_tokens"),
                            tokens_out=entry.get("tokens_out"),
                            total_tokens=entry.get("total_tokens"),
                            usage=entry.get("usage"),
                            models=entry.get("models"),
                            cost_known=entry.get("cost_known"),
                            preflight=entry.get("preflight"),
                            preflight_usage=entry.get("preflight_usage"),
                            report=report_path,
                            report_text=report_text,
                            partial=review_progress.snapshot(),
                            session_id=review.get("transport_session_id"),
                            write_violations=violations,
                        )
                    except Exception:
                        pass
                if trace:
                    trace.event("review-%d" % round_no, "finish",
                                status=review.get("status"), score=score,
                                blocking=blocking,
                                seconds=review.get("seconds"))
                _persist(run, cfg, "review-%d_done" % round_no)
            entry = next((item for item in reversed(review_rounds)
                          if item.get("kind") == "review"
                          and int(item.get("round") or 0) == round_no), None)
            if review.get("status") != "ok":
                review_status = "error"
                if review_backup_used and review.get("error"):
                    # Already attributed to the backup vendor; copy it through
                    # without reclassifying the merged text.
                    review_error = str(review.get("error"))
                else:
                    review_view = dict(review)
                    if selected_reviewer is not None:
                        review_view["provider"] = (
                            selected_reviewer.get("vendor")
                            or selected_reviewer.get("provider") or "")
                        review_view["model"] = (
                            selected_reviewer.get("model") or "")
                    review_error = (
                        provider_error_message(review_view, cfg,
                                               role="reviewer")
                        if _is_no_balance(review) or review.get("error")
                        else "reviewer run failed")
                if str(review.get("stop_reason")) == "budget":
                    run["status"] = "budget_exceeded"
                    run["stop_reason"] = "budget"
                    run["status_detail"] = status_mod.STATUS_MEANING[
                        "budget_exceeded"]
                break
            # Budget is a whole-job ceiling: check it before accepting, because
            # the reviewer itself is a paid phase and can take the run over the
            # limit. No further paid phase starts once either bound is crossed.
            if job_budget.time_exceeded():
                run["status"] = "deadline_exceeded"
                run["stop_reason"] = "deadline"
                run["status_detail"] = status_mod.STATUS_MEANING["deadline_exceeded"]
                review_error = ("whole-job deadline reached after the independent "
                                "review; no revision was started")
                review_status = "stopped"
                break
            if job_budget.cost_exceeded(*_running_cost(executions + reviewer_executions)):
                run["status"] = "budget_exceeded"
                run["stop_reason"] = "budget"
                run["status_detail"] = status_mod.STATUS_MEANING["budget_exceeded"]
                review_error = ("whole-job cost budget reached after the "
                                "independent review; no revision was started")
                review_status = "stopped"
                break
            if score is not None and score >= DEFAULT_QUALITY_TARGET and blocking == 0:
                review_status = "accepted"
                if entry is not None:
                    entry["accepted"] = True
                break
            if score_missing and blocking == 0:
                # The reviewer produced no parsable score but also reported no
                # real blocking defect.  Do not buy a revision for a defect
                # that does not exist: mark the round stopped and let the next
                # review round re-review (or stop cleanly at the round cap).
                review_status = "stopped"
                if round_no >= rounds:
                    break
                continue
            # P3-2: stop buying the same fix. The decision is computed from
            # blocking signatures; observe records it without enforcing.
            convergence_mode = str(cfg.get("quality_convergence", "observe")
                                   or "observe").strip().lower()
            if convergence_mode not in ("observe", "auto"):
                convergence_mode = "observe"
            decision = convergence_decision(
                review_rounds, mode=convergence_mode,
                target=DEFAULT_QUALITY_TARGET)
            run["quality_convergence"] = dict(decision, mode=convergence_mode)
            if entry is not None:
                entry["convergence"] = {
                    "action": decision.get("action"),
                    "reason": decision.get("reason"),
                    "signatures": decision.get("signatures") or [],
                    "first_seen_round": decision.get("first_seen_round"),
                    "cosmetic_only": bool(decision.get("cosmetic_only")),
                }
            if decision.get("action") == "stop" and not score_missing:
                if scope_resume is not None and int(round_no) == scope_round:
                    # One manual scoped cycle is allowed. Record that the
                    # historical signature was intentionally overridden once.
                    run["manual_scope_resume"]["suppressed_stop_round"] = (
                        int(round_no))
                else:
                    run["convergence_stopped"] = True
                    attention = {
                        "question": decision.get("question"),
                        "options": list(decision.get("options") or []),
                        "evidence": list(decision.get("evidence") or []),
                    }
                    run["convergence_attention"] = attention
                    try:
                        _emit_convergence_attention(run, cfg, attention)
                    except Exception:
                        pass
                    review_status = "stopped"
                    review_error = None
                    break
            if decision.get("action") == "observe_stop":
                run["convergence_observed"] = True
            if round_no >= rounds:
                review_status = "stopped"
                break
            # Revision is its own fresh process; it gets only the fix list and
            # the original brief, never the builder's quality conclusions. A
            # failed review may escalate the agent count (automatic choices
            # only) and/or require a different approach; the reason is recorded.
            current_agents = (escalations[-1]["to"] if escalations
                              else int(run.get("subagents") or 0))
            escalation = plan_escalation(
                run.get("task_type") or "creative", current_agents, score, blocking,
                round_no, concurrency=child_concurrency,
                target=DEFAULT_QUALITY_TARGET, explicit=explicit is not None,
                soft_cap=getattr(cfg, "subagent_soft_cap", None),
                default_subagents=getattr(cfg, "default_subagents", None))
            if escalation:
                escalations.append(escalation)
            _stash_old(workspace, "REVIEW.md", run["id"], round_no=round_no)
            round_scope = (scope_note if (scope_resume is not None
                                          and int(round_no) == scope_round)
                           else None)
            rev_failure_note, rev_failure_details = _failure_note_for(
                run.get("task_type"), cfg)
            if rev_failure_details:
                run["failure_notes"] = rev_failure_details
            revision_task = build_revision_task(
                prompt, deliverable_files, fixes, defects, skill=skill,
                quality_target=DEFAULT_QUALITY_TARGET, round_no=round_no,
                escalation=escalation, task_type=run.get("task_type"),
                scope_note=round_scope, score_missing=score_missing,
                builder_practices=(run.get("builder_practices")
                                   or {}).get("enabled", True),
                plan_block=(_revision_plan_block(plan_path)
                            if plan_mode != "off" else None),
                failure_note=rev_failure_note or None)
            if checkpoint:
                try:
                    checkpoint.begin("revision-%d" % round_no)
                except Exception:
                    pass
            _persist(run, cfg, "revision-%d" % round_no)
            if trace:
                trace.event("revision-%d" % round_no, "start",
                            fixes=len(fixes), blocking=blocking)
            revision_block = (health_board.quarantine_block(
                _phase_component("revision", builder_target, cfg))
                              if getattr(cfg, "health_gate", True) else None)
            if revision_block:
                review_status = "stopped"
                review_error = revision_block
                run["revision_health_block"] = revision_block
                _health_block_attention(run, cfg, health_board,
                                        _phase_component(
                                            "revision", builder_target,
                                            cfg),
                                        revision_block)
                if checkpoint:
                    try:
                        checkpoint.interrupted(revision_block)
                    except Exception:
                        pass
                break
            _rl_single = _single_worker_for_target(
                builder_target, max(1, int(run.get("subagents") or 1)))
            _rl_workers = ([_rl_single]
                           if _rl_single is not None else [])
            _rl_estimate = (_worker_phase_estimate(
                cfg, _rl_workers, max(1, int(run.get("subagents") or 1)),
                job_budget.phase_limit(limit), "revision")
                if _rl_workers else None)
            rev_admission = _cost_admit(
                run, cfg, cost_ledger, "revision",
                max(1, int(run.get("subagents") or 1)),
                job_budget.phase_limit(limit), job_budget,
                estimate=_rl_estimate)
            if rev_admission and rev_admission.get("error"):
                review_status = "stopped"
                review_error = ("cost admission refused the revision: %s"
                                % rev_admission["error"])
                run["status"] = "budget_exceeded"
                run["stop_reason"] = "budget"
                run["status_detail"] = status_mod.STATUS_MEANING[
                    "budget_exceeded"]
                if checkpoint:
                    try:
                        checkpoint.interrupted(review_error)
                    except Exception:
                        pass
                break
            revision_guard = None
            revision_live_cb = None
            if job_budget.max_cost_usd is not None:
                revision_prior, _rev_known = _guard_prior(
                    rev_admission,
                    *_running_cost(executions + reviewer_executions))
                revision_guard = budget_mod.LiveCostGuard(
                    limit=job_budget.max_cost_usd,
                    reserved=(rev_admission or {}).get(
                        "estimate", {}).get("cost_usd") or 0.0,
                    prior_committed=revision_prior,
                    prior_known=_rev_known,
                    model=getattr(cfg, "dsh_model", None))

                revision_live_cb = _worker_usage_observer(
                    cfg, revision_guard, builder_target)
            # R3: capture the tree *before* the revision writes, so the next
            # review's connector diff is exactly what this revision changed.
            # Capturing after it made the next diff empty and discarded the
            # very fix the reviewer must inspect.
            if (review_baseline_root is not None
                    and not (resumed_baseline
                             and review_baseline_round == round_no)):
                try:
                    review_baseline = review_context.capture_baseline(
                        workspace, review_baseline_root)
                    review_baseline_round = round_no
                    run["review_baseline"] = {
                        "dir": str(review_baseline_root),
                        "sha256": review_baseline.get("sha256"),
                        "files": len(review_baseline.get("files") or []),
                        "round": round_no,
                    }
                    run.setdefault("review_baseline_refreshes", []).append(
                        round_no)
                    run.pop("review_baseline_refresh_error", None)
                    # Make the current round's baseline durable *before* the
                    # revision writes. A kill during the revision then leaves
                    # a resume that can reuse this exact pre-revision tree
                    # instead of recapturing the partially revised workspace.
                    _persist(run, cfg, "revision-%d_baseline" % round_no)
                except Exception as exc:
                    # Keep the previous baseline: the next diff is then a
                    # cumulative superset, never an empty one.
                    run["review_baseline_refresh_error"] = (
                        api.redact_secrets(str(exc)))
            revision = _execute_once(
                cfg, workspace, revision_task,
                limit=job_budget.phase_limit(limit),
                progress_cb=progress_cb,
                label="revision round %d" % round_no,
                exclude_logs=used_logs, policy=revision_policy,
                add_dirs=run["add_dirs"],
                transport_name=run["transport"],
                cancel_check=cancel_check,
                live_usage_cb=revision_live_cb,
                mimo_variant=args.get("mimo_variant"),
                model_spec=builder_target, role="revision",
                contributor_ok=job_contributor_ok,
                whole_job_limit=job_budget.max_seconds)
            reviewer_executions.append(revision)
            used_logs.update(revision.get("session_logs") or [])
            _cost_settle(run, cost_ledger, "revision", revision, job_budget,
                         operation_id=(rev_admission or {}).get(
                             "reservation", {}).get("id"))
            revision_health = _health_record(
                health_board, _phase_component(
                    "revision", builder_target, cfg),
                revision)
            _health_attention(run, cfg, _phase_component(
                "revision", builder_target, cfg), revision_health)
            rev_entry = {
                "round": round_no,
                "kind": "revision",
                "score": None,
                "blocking_defects": 0,
                "defects": defects,
                "fixes": fixes,
                "seconds": revision.get("seconds"),
                "cost": revision.get("estimated_cost_usd"),
                "status": revision.get("status"),
                "error": revision.get("error"),
                "stalled": bool(revision.get("stalled")),
                "stalled_step": revision.get("stalled_step"),
                "tokens_in": revision.get("tokens_in"),
                "cache_read_tokens": revision.get("cache_read_tokens"),
                "tokens_out": revision.get("tokens_out"),
                "total_tokens": revision.get("total_tokens"),
                "usage": revision.get("usage"),
                "models": revision.get("models"),
                "cost_known": revision.get("cost_known"),
                "files": revision.get("output_files") or [],
                "session_logs": revision.get("session_logs") or [],
                "escalation": escalation,
            }
            rev_entry.update(_review_round_usage(rev_entry, cfg))
            review_rounds.append(rev_entry)
            if (str(revision.get("stop_reason")) == "budget"
                    or (revision_guard is not None and revision_guard.exceeded)):
                message = ("live cost usage crossed the whole-job ceiling; "
                           "the revision was stopped at an event boundary")
                run["status"] = "budget_exceeded"
                run["stop_reason"] = "budget"
                run["status_detail"] = status_mod.STATUS_MEANING[
                    "budget_exceeded"]
                run["error"] = message
                review_status = "stopped"
                review_error = message
                rev_entry["status"] = "budget_exceeded"
                rev_entry["error"] = message
                if checkpoint:
                    try:
                        checkpoint.interrupted(message)
                    except Exception:
                        pass
                break
            if checkpoint:
                try:
                    checkpoint.finish(
                        "revision-%d" % round_no,
                        status=_checkpoint_status(revision.get("status")),
                        files=revision.get("output_files") or [],
                        fixes=fixes, defects=defects,
                        escalation=escalation,
                        seconds=revision.get("seconds"),
                        cost=revision.get("estimated_cost_usd"),
                        session_id=revision.get("transport_session_id"),
                        error=(revision.get("error") or "")[:500] or None,
                    )
                except Exception:
                    pass
            if trace:
                trace.event("revision-%d" % round_no, "finish",
                            status=revision.get("status"),
                            seconds=revision.get("seconds"))
            _persist(run, cfg, "revision-%d_done" % round_no)
            if revision.get("status") != "ok":
                review_status = "error"
                review_error = (
                    provider_error_message(revision, cfg, role="revision")
                    if _is_no_balance(revision) or revision.get("error")
                    else "revision run failed")
                break
            deliverable_files = _deliverable_files(
                workspace, _union_files(run.get("output_files"),
                                        revision.get("output_files")))
            if plan_mode != "off":
                try:
                    plan_module = _feature_module("plan_contract")
                    if plan_module is not None:
                        plan_result = plan_module.check_plan_contract(
                            workspace, cfg, run, builder_before,
                            safety.snapshot_workspace(workspace),
                            builder_started_ts, run.get("task_type"))
                        run["plan"] = plan_result
                        pipeline_mod = _feature_module("pipeline")
                        if (pipeline_mod is not None
                                and (workspace / plan_path).is_file()):
                            pipeline_mod.note_plan(
                                run, str(workspace / plan_path))
                except Exception:
                    pass
        run["quality_rounds_used"] = len([item for item in review_rounds
                                           if item.get("kind") == "review"])
    else:
        run["quality_rounds_used"] = 0
    run["agent_escalations"] = escalations
    review_entries = [item for item in review_rounds
                      if item.get("kind") == "review"]
    run["first_review_score"] = (review_entries[0].get("score")
                                 if review_entries else None)
    run["review_scores"] = [entry.get("score") for entry in review_entries]

    if independent and not gate_blocked and not crosscheck_failed:
        last_review = next((item for item in reversed(review_rounds)
                            if item.get("kind") == "review"), None)
        run["quality_score"] = last_review.get("score") if last_review else None
        run["review_status"] = review_status
        # A pre-flight failure carries the vendor-correct remedy and must not
        # be replaced by the generic "no review round recorded" text.
        if not ((run.get("reviewer_preflight") or {}).get("status") == "error"
                and run.get("review_error")):
            run["review_error"] = review_error
        run["review_rounds"] = review_rounds
        run["reviewer_usage"] = _reviewer_usage_aggregate(review_rounds)
        run["reviewer_cost_known"] = run["reviewer_usage"]["cost_known"]
        _report_text, report_path = _read_review(workspace)
        if report_path:
            run["review_report"] = report_path
    elif gate_blocked or crosscheck_failed:
        # The gate/crosscheck owns the terminal verdict; no reviewer round was
        # recorded.
        run["quality_score"] = None
        run["review_status"] = "skipped"
        run["review_rounds"] = []
        run["quality_rounds_used"] = 0
        run["reviewer_usage"] = _reviewer_usage_aggregate([])
        run["reviewer_cost_known"] = False
    else:
        run["quality_score"] = run.get("self_score") if quality else None
        run["review_status"] = "disabled"
        run["review_rounds"] = []
        run["quality_rounds_used"] = 0
        run["reviewer_usage"] = _reviewer_usage_aggregate([])
        run["reviewer_cost_known"] = False

    run["deliverable_files"] = deliverable_files
    all_executions = executions + reviewer_executions
    totals = _sum_executions(all_executions)
    run.update(totals)
    if totals.get("models"):
        run["models"] = totals["models"]
        models = sorted(totals["models"])
        run["model"] = models[0] if len(models) == 1 else "harness: " + ", ".join(models)
    if not totals.get("cost_known"):
        run["usage_unknown_reason"] = (
            "one or more builder/reviewer/revision processes had missing or "
            "unreadable session logs")
    run["seconds"] = round(time.time() - overall_started, 1)
    if isinstance(crosscheck_record, dict):
        crosscheck_record["usage"] = {
            "tokens_in": totals.get("tokens_in"),
            "cache_read_tokens": totals.get("cache_read_tokens"),
            "tokens_out": totals.get("tokens_out"),
            "total_tokens": totals.get("total_tokens"),
            "cost_usd": totals.get("estimated_cost_usd"),
            "cost_known": totals.get("cost_known"),
        }
        crosscheck_record["job_tokens"] = totals.get("total_tokens")
        crosscheck_record["job_seconds"] = run["seconds"]
        crosscheck_record["summary"] = crosscheck_mod.summarise_findings(
            crosscheck_record.get("findings"))
        try:
            crosscheck_mod.save_artifact(workspace, crosscheck_record)
        except Exception:
            pass
        run["crosscheck"] = crosscheck_record
    execution_rows = [
        {"label": "builder", "seconds": builder.get("seconds"),
         "cost": builder.get("estimated_cost_usd"),
         "priced_cost_subtotal_usd": builder.get("priced_cost_subtotal_usd"),
         "status": builder.get("status")}
    ]
    if run.get("finisher"):
        execution_rows.append({
            "label": "finisher",
            "seconds": (run.get("finisher") or {}).get("seconds"),
            "cost": (run.get("finisher") or {}).get("cost"),
            "status": (run.get("finisher") or {}).get("status"),
        })
    execution_rows += [
        {"label": ("review" if item.get("kind") == "review" else "revision")
         + " %s" % item.get("round"), "seconds": item.get("seconds"),
         "cost": item.get("cost"),
         "priced_cost_subtotal_usd": item.get("priced_cost_subtotal_usd"),
         "status": item.get("status")}
        for item in review_rounds
    ]
    run["executions"] = execution_rows
    # Merge output files from the builder, the finisher (if any) and every
    # revision (review only adds REVIEW.md, intentionally not a deliverable).
    output_files = list(run.get("output_files") or [])
    if not output_files:
        output_files = list(builder.get("output_files") or [])
    for item in review_rounds:
        if item.get("kind") == "revision":
            for name in item.get("files") or []:
                if name not in output_files:
                    output_files.append(name)
    run["output_files"] = sorted(output_files)[:200]
    review_warning = None
    last_review = next((item for item in reversed(review_rounds)
                        if item.get("kind") == "review"), None)
    _collect_team_artifacts(run, workspace, getattr(cfg, "state_dir", None))
    final_blocking = int((last_review or {}).get("blocking_defects") or 0)
    reviewer_pending = bool(run.get("reviewer_attention"))
    current_status = run.get("status")
    hard_stop = current_status in ("cancelled", "deadline_exceeded",
                                   "budget_exceeded", "no_balance", "error",
                                   "crosscheck_below_threshold")
    review_entries = [item for item in review_rounds
                      if item.get("kind") == "review"]
    review_recorded = bool(review_entries)
    run["review_recorded"] = review_recorded if independent else None
    forced_review_error = False
    if (independent and not hard_stop and not gate_blocked
            and not crosscheck_failed and not reviewer_pending):
        in_flight = bool(run.get("review_in_flight"))
        # An attempted review that failed before a round could be recorded
        # (pre-flight killed by the deadline, closed handle, stall) is a
        # recorded reviewer failure, not an unrecorded success claim.  It
        # degrades to ok_unreviewed below instead of forcing status=error.
        unrecorded = (review_status not in ("disabled", "declined", "error")
                      and not review_recorded)
        if in_flight or unrecorded:
            # Never return a success-shaped status for a review that was
            # requested but had no durable round, or whose phase was still
            # marked in flight.  ``ok_unreviewed`` is for a *recorded*
            # reviewer failure; an unrecorded review is a run error.
            review_status = "error"
            preflight_error = run.get("reviewer_preflight") or {}
            if (isinstance(preflight_error, dict)
                    and preflight_error.get("status") == "error"
                    and str(preflight_error.get("message") or "").strip()):
                # Fail fast with the vendor-correct remedy from the pre-flight.
                # The generic "no round recorded" message would hide whether
                # the account has credit and what the operator must do.
                review_error = str(preflight_error["message"]).strip()
            elif in_flight:
                review_error = (
                    "independent review phase was still in flight when the "
                    "run tried to finish; no terminal review round was recorded")
            else:
                review_error = (
                    "independent review was requested but no review round was "
                    "recorded")
            run["status"] = "error"
            run["status_detail"] = review_error
            run["review_status"] = review_status
            run["review_error"] = review_error
            run["review_in_flight"] = False
            run["review_passed"] = False
            forced_review_error = True
    if reviewer_pending:
        run["status"] = "needs_input"
        run["status_detail"] = status_mod.STATUS_MEANING.get(
            "needs_input", "waiting for the client's answer")
        run["review_passed"] = None
        run["review_in_flight"] = False
    if not hard_stop and not forced_review_error and not reviewer_pending:
        run["status"], status_detail, review_passed = status_mod.final_status(
            builder_status="ok_rescued" if run.get("rescued") else "ok",
            review_status=review_status,
            score=(last_review or {}).get("score"),
            blocking_defects=final_blocking,
            target=float(run.get("quality_target") or DEFAULT_QUALITY_TARGET),
            rescued=bool(run.get("rescued")),
            cancelled=bool(run.get("cancelled")) or run.get("stop_reason") == "cancelled",
            stop_reason=run.get("stop_reason"),
            review_recorded=review_recorded if independent else True,
            gate_status=("gate_failed" if gate_blocked == "failed"
                         else ("gate_error" if gate_blocked == "degraded"
                               else None)))
        run["status_detail"] = status_detail
        if gate_blocked == "degraded" and run.get("gate_warning"):
            run["status_detail"] = run["gate_warning"]
        run["review_passed"] = review_passed
    if (run.get("independent_review_declined") and not independent
            and not hard_stop and not forced_review_error
            and not reviewer_pending and not gate_blocked
            and not crosscheck_failed and run.get("status") == "ok"):
        # Explicit caller decline + builder ok: finish unverified, never
        # plain "ok".  Derived-disabled runs keep today's behaviour.
        run["status"] = "ok_unreviewed"
        run["status_detail"] = (
            "independent review disabled by caller; deliverables not "
            "independently verified")
        run["review_passed"] = False
    if review_status == "error":
        # The builder succeeded: keep its work, but say plainly it is unverified.
        run.setdefault("status", "ok_unreviewed")
        run["quality_score"] = None
        run["review_passed"] = False
        review_warning = ("Independent review failed: %s; deliverables were not "
                          "independently verified." % (review_error or "unknown"))
        run["review_warning"] = review_warning
    elif run.get("status") == "ok_below_gate":
        if (last_review or {}).get("score") is None:
            review_warning = (
                "Independent review finished without a parseable 0-10 score "
                "(review unscored, round %s); the run did not pass the quality "
                "gate and is not release-ready. The reviewer reported %d real "
                "blocking defect(s). Read REVIEW.md and the fix list; the score "
                "is missing, not 0/10."
                % ((last_review or {}).get("round"),
                   int(final_blocking or 0)))
        else:
            review_warning = (
                "Independent review did not pass: score %s/10, %d blocking defect(s). "
                "Read REVIEW.md and the fix list; this result is not release-ready."
                % ((last_review or {}).get("score"), final_blocking))
        run["review_warning"] = review_warning
    run["status_vocabulary"] = "3.6"
    if _note_agent_limit(run, all_executions):
        try:
            concurrency.invalidate(cfg)
        except Exception:
            pass

    # Recurring reviewer findings: only when the same defect kind appeared in
    # at least two runs of this task type.  append_lesson sanitises/dedupes.
    lessons_added = []
    try:
        for item in recurring_lessons(run, history_runs):
            lesson_path = append_lesson(item["skill"], item["lesson"], cfg,
                                        run_id=run["id"])
            entry = dict(item)
            entry["path"] = lesson_path
            lessons_added.append(entry)
    except Exception:
        pass
    run["lessons_added"] = lessons_added

    spent, cost_known = _running_cost(executions + reviewer_executions)
    run["job_budget"] = job_budget.snapshot(spent, cost_known)
    run["job_time_seconds"] = job_budget.elapsed()
    run["job_cost_usd"] = spent
    run["job_cost_known"] = cost_known

    # Auto-skills observes AFTER status/review/quality/lessons/output_files are
    # final and BEFORE trace.finish, so the run record and trace agree.
    skills_summary = None
    if getattr(cfg, "auto_skills", "off") != "off":
        _observe_skills(run, cfg, history_runs, trace, cancel_check)
        try:
            from . import skill_auto
            skills_summary = skill_auto.skill_summary(run)
        except Exception:
            skills_summary = {}

    if trace:
        try:
            payload = {
                "status": run.get("status"),
                "seconds": run.get("seconds"),
                "quality_score": run.get("quality_score"),
                "review_status": run.get("review_status"),
                "extra_waves": (run.get("live_scaling") or {}).get("extra_waves_used"),
            }
            if skills_summary is not None:
                payload["skills"] = skills_summary
            summary = trace.finish(payload)
            run["observability"] = summary
            if skills_summary is not None and isinstance(summary, dict):
                run["observability"]["skills"] = skills_summary
            run["observability"]["export"] = observability.export_run(
                cfg, run, summary.get("timeline"))
        except Exception as exc:
            run["observability"] = {"error": api.redact_secrets(str(exc))}

    # F3 terminal sweep: record any completed blocking review round a crash
    # skipped. It is idempotent and never changes the run outcome.
    try:
        failure_mod = _feature_module("failure_notes")
        if failure_mod is not None:
            sweep = getattr(failure_mod, "terminal_sweep", None)
            if callable(sweep):
                sweep(run, cfg)
            else:
                for entry in review_rounds:
                    _record_review_failure_notes(run, cfg, entry)
            store_counts = getattr(failure_mod, "store_counts", None)
            if callable(store_counts):
                counts = store_counts(cfg)
                if isinstance(counts, dict):
                    details = run.setdefault("failure_notes", {})
                    details["store_counts"] = counts
                    details["updated"] = time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    except Exception:
        pass

    # F4: capture this job's independent patch, then prove every accepted
    # patch applies together before touching the canonical working tree.
    pipeline_info = run.get("pipeline")
    if isinstance(pipeline_info, dict) and pipeline_info.get("eligible"):
        pipeline_mod = _feature_module("pipeline")
        if pipeline_mod is not None:
            try:
                patch = pipeline_mod.capture_patch(run, cfg, workspace)
                if isinstance(patch, dict):
                    run["pipeline"]["patch"] = patch
            except Exception as exc:
                run["pipeline"]["patch_error"] = api.redact_secrets(str(exc))[:500]
            try:
                canonical = (pipeline_info.get("canonical_workspace")
                             or str(args.get("_canonical_workspace") or ""))
                install = pipeline_mod.install_pending(
                    cfg, canonical, run.get("id") or "")
                if (isinstance(install, dict)
                        and str(install.get("status") or "") ==
                        "serial_reintegration"):
                    install = pipeline_mod.serial_reintegrate(
                        cfg, canonical, run.get("id") or "")
                if isinstance(install, dict):
                    run["pipeline"]["install"] = install
                    install_status = str(install.get("status") or "")
                    if install_status in ("installed_serial", "manual"):
                        run["pipeline"]["integration"] = {
                            "resolution": install.get("resolution"),
                            "reason": install.get("reason"),
                            "stray_files": install.get("stray_files") or [],
                        }
                    if install_status in ("conflict", "error", "manual"):
                        conflict = install.get("conflict") or {}
                        run["status"] = "error"
                        run["stop_reason"] = "install_conflict"
                        run["review_passed"] = False
                        if install_status == "conflict":
                            run["status_detail"] = (
                                "pipeline install conflict: patch %s conflicts "
                                "with %s (%s); nothing was applied to the "
                                "canonical tree"
                                % (conflict.get("patch_id") or run.get("id"),
                                   conflict.get("conflicting_patch")
                                   or "another patch",
                                   ", ".join(conflict.get("files") or [])[:300]
                                   or "no file list"))
                        else:
                            run["status_detail"] = (
                                "pipeline install failed (%s); the canonical "
                                "tree was not updated"
                                % (install.get("reason") or "install_error"))
                        run["error"] = run["status_detail"]
            except Exception as exc:
                run["pipeline"]["install_error"] = api.redact_secrets(
                    str(exc))[:500]
            try:
                pipeline_mod.finalize_run(run, cfg, workspace)
            except Exception:
                pass
            try:
                integration = (run.get("pipeline") or {}).get("integration") or {}
                run["parallel"]["conflicts"] = list(
                    (run.get("pipeline") or {}).get("stray_files") or [])
                run["parallel"]["resolution"] = integration.get("resolution")
                run["parallel"]["install"] = (
                    (run.get("pipeline") or {}).get("install") or {}).get(
                        "status")
            except Exception:
                pass

    # R3: rebuild the bounded per-model aggregate at terminal serialization.
    # This is the one code path for a fresh run and a resumed run.
    try:
        usage_executions = list(executions) + list(reviewer_executions)
        usage_aggregate = model_usage_mod.ModelUsage(
            max_models=int(cfg.get("model_usage_max_models", 8) or 8),
            prices=(cfg.get("model_prices")
                    if isinstance(cfg.get("model_prices"), dict) else {}),
            reviewer_prices=(cfg.get("reviewer_prices")
                             if isinstance(cfg.get("reviewer_prices"),
                                           dict) else {}))
        for execution in usage_executions:
            if not execution.get("budget_only"):
                for usage_execution in execution.get("usage_executions", [execution]):
                    usage_aggregate.add_execution(usage_execution)
        for item in run.get("model_competition_scores") or []:
            try:
                usage_aggregate.add_score(item.get("label"),
                                          item.get("score"),
                                          source="candidate", win=True)
            except Exception:
                pass
        run["model_usage"] = usage_aggregate.finish()
        # The per-vendor split belongs in the waste report too; the report is
        # collected before this aggregate exists, so merge it here.
        by_vendor = (run["model_usage"] or {}).get("by_vendor")
        if by_vendor and isinstance(run.get("waste_report"), dict):
            run["waste_report"] = dict(run["waste_report"])
            run["waste_report"]["by_vendor"] = by_vendor
        # R3: feed the model axis into the bounded failure-note store. The
        # token is (run_id, "model"), so a resume/rebuild never double-counts.
        for label, row in (run["model_usage"].get("models") or {}).items():
            if not isinstance(row, dict) or label == "__other__":
                continue
            scores = row.get("scores") or {}
            score = scores.get("mean") if isinstance(scores, dict) else None
            failure_notes_mod.record_model_run(
                run.get("task_type") or "unknown", label,
                float(score) if score is not None else 0.0,
                score, row.get("estimated_cost_usd"),
                bool(row.get("cost_known")), run.get("id") or "", cfg)
    except Exception as exc:
        run["model_usage_error"] = api.redact_secrets(str(exc))[:300]
    if checkpoint:
        try:
            if (run.get("status") == "budget_exceeded"
                    and run.get("stop_reason") == "budget"):
                # A budget kill is an interruption, not a finished manifest:
                # leave the phase/manifest resumable instead of finalizing.
                checkpoint.interrupted(
                    run.get("error") or "whole-job budget exceeded")
                run["checkpoint_status"] = "interrupted"
            else:
                checkpoint.finalize({
                    "status": run.get("status"),
                    "status_detail": run.get("status_detail"),
                    "quality_score": run.get("quality_score"),
                    "review_status": run.get("review_status"),
                    "review_passed": run.get("review_passed"),
                    "deliverable_files": deliverable_files,
                })
                run["checkpoint_status"] = "finished"
        except Exception as exc:
            run["checkpoint_error"] = str(exc)
    path = _save_terminal(run, cfg, history_runs, trace, cancel_check)
    if skill_key and lesson_signal(run):
        try:
            lesson = distill_lesson(run)
            if lesson:
                append_lesson(skill_key, lesson, cfg, run_id=run["id"])
        except Exception:
            pass
    text = _result_text(run, path)
    convergence_attention = run.get("convergence_attention")
    if isinstance(convergence_attention, dict) and convergence_attention.get("question"):
        text = text.rstrip() + "\n\n```attention\n%s\n```\n" % json.dumps(
            convergence_attention, ensure_ascii=False, sort_keys=True)
    reviewer_attention = run.get("reviewer_attention")
    if (isinstance(reviewer_attention, dict)
            and reviewer_attention.get("question")):
        text = text.rstrip() + "\n\n```attention\n%s\n```\n" % json.dumps(
            reviewer_attention, ensure_ascii=False, sort_keys=True)
    warnings = []
    if run.get("rescued"):
        warnings.append(_rescue_warning(run))
    if review_warning:
        warnings.append(review_warning)
    if warnings:
        text = "".join("[WARNING] %s\n" % item for item in warnings) + text
    return text, run, path


def _resume_final_status(result, prior_rounds, spec=None,
                         accepted_review=None):
    """Finalize a resumed run that has no phase left to execute.

    A crash between checkpoint/review-finish and the final run-record write can
    leave a record with no review round even though an independent review was
    requested.  Such a record must not become ``ok`` on resume.  This pure
    helper is also the regression point for that window.
    """
    result = result if isinstance(result, dict) else {}
    entries = [item for item in (prior_rounds or [])
               if isinstance(item, dict) and item.get("kind") == "review"]
    expected = result.get("independent_review")
    if expected is None:
        expected = (spec or {}).get("independent_review")
    expected = bool(expected)
    saved_review_status = str(result.get("review_status") or "").lower()
    phase = str(result.get("phase") or "")
    in_flight = bool(
        result.get("review_in_flight")
        or result.get("review_phase_in_flight")
        or (phase.startswith("review-") and not phase.endswith("_done"))
        or saved_review_status in ("pending", "running", "in_progress"))
    recorded = bool(entries) or accepted_review is not None
    result["review_recorded"] = recorded if expected else None
    if expected and (in_flight or not recorded):
        result["status"] = "error"
        result["review_status"] = "error"
        result["review_error"] = (
            "independent review phase was still in flight when the run was "
            "resumed; no terminal review round was recorded"
            if in_flight else
            "independent review was requested but no review round was recorded")
        result["review_passed"] = False
        result["status_detail"] = result["review_error"]
        result["review_rounds"] = list(prior_rounds or [])
        return result
    last_review = next(
        (item for item in reversed(entries) if item.get("kind") == "review"),
        None)
    review_status = result.get("review_status")
    if review_status in (None, "", "disabled") and recorded:
        review_status = ("accepted" if accepted_review is not None
                         else "stopped")
    elif review_status in (None, ""):
        review_status = "disabled"
    score = (accepted_review or {}).get("score")
    if score is None and last_review is not None:
        score = last_review.get("score")
    blocking = int((accepted_review or last_review or {}).get(
        "blocking_defects") or 0)
    result["quality_score"] = score
    result["review_rounds"] = list(prior_rounds or [])
    saved_gate = result.get("deterministic_gate")
    gate_status = None
    if (isinstance(saved_gate, dict)
            and str(saved_gate.get("verdict") or "").lower() == "failed") or (
                str(result.get("status") or "") == "gate_failed"):
        gate_status = "gate_failed"
    result["status"], status_detail, review_passed = status_mod.final_status(
        builder_status="ok_rescued" if result.get("rescued") else "ok",
        review_status=review_status,
        score=score,
        blocking_defects=blocking,
        target=float(result.get("quality_target") or DEFAULT_QUALITY_TARGET),
        rescued=bool(result.get("rescued")),
        cancelled=bool(result.get("cancelled")),
        stop_reason=result.get("stop_reason"),
        review_recorded=recorded if expected else True,
        gate_status=gate_status)
    result["status_detail"] = status_detail
    result["review_passed"] = review_passed
    _declined = (result.get("independent_review_declined")
                 or (spec or {}).get("independent_review_declined"))
    if (_declined and not expected and not gate_status
            and result.get("status") == "ok"):
        result["status"] = "ok_unreviewed"
        result["status_detail"] = (
            "independent review disabled by caller; deliverables not "
            "independently verified")
        result["review_passed"] = False
    return result


def _resume_review_partial(saved, manifest, prior_rounds, workspace, run_id):
    """Return the freshest usable partial review for ``run_id``, or None.

    A hard kill leaves the run record at the last explicit persist, while the
    workspace JSON is rewritten on every heartbeat.  Pick the newest snapshot
    by ``updated`` instead of trusting list order, so a resumed reviewer gets
    the findings recorded closest to the interruption.
    """
    candidates = [saved.get("review_partial")]
    for item in reversed(prior_rounds or []):
        if isinstance(item, dict):
            candidates.append(item.get("partial"))
    for name in sorted((manifest or {}).get("phases") or {}):
        if not str(name).startswith("review-"):
            continue
        entry = ((manifest.get("phases") or {}).get(name) or {})
        candidates.append((entry.get("data") or {}).get("partial"))
    try:
        candidates.append(review_progress_mod.load(workspace))
    except Exception:
        pass
    usable = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        if str(candidate.get("run_id") or run_id) != str(run_id):
            continue
        try:
            number = int(candidate.get("round") or 0)
        except (TypeError, ValueError):
            continue
        if number < 1:
            continue
        if candidate.get("status") == "completed":
            recorded = False
            for item in prior_rounds or []:
                if not isinstance(item, dict) or item.get("kind") != "review":
                    continue
                try:
                    recorded = int(item.get("round") or 0) == number
                except (TypeError, ValueError):
                    recorded = False
                if recorded:
                    break
            if recorded:
                # That round is already durably recorded; do not replay it.
                continue
        stamp = str(candidate.get("updated") or candidate.get("heartbeat_at")
                    or candidate.get("started") or "")
        usable.append((stamp, number, candidate))
    if not usable:
        return None
    usable.sort(key=lambda item: (item[0], item[1]))
    return dict(usable[-1][2])


def _resume_job_args(saved, spec=None):
    """Replay the 3.14.2 job surface on resume, or fail closed.

    The old whitelist rebuilt a resumed run as a standard job.  A crosscheck
    run must never silently downgrade to standard, so a saved crosscheck mode
    without its frozen config raises instead of continuing.
    """
    saved = saved if isinstance(saved, dict) else {}
    spec = spec if isinstance(spec, dict) else {}
    out = {}
    mapping = (
        ("crosscheck_crews", "crews"),
        ("crosscheck_crew_size", "crew_size"),
        ("crosscheck_threshold", "threshold"),
        ("crosscheck_max_rounds", "max_rounds"),
        ("audit_review", "audit_review"),
        ("audit_sample_rate", "audit_sample_rate"),
        ("audit_spot_requirements", "audit_spot_requirements"),
        ("audit_spot_fixes", "audit_spot_fixes"),
        ("risk_paths", "risk_paths"),
    )
    mode = str(saved.get("mode") or spec.get("mode") or "").strip().lower()
    cc = saved.get("crosscheck_config")
    if not isinstance(cc, dict):
        cc = spec.get("crosscheck_config")
    if not isinstance(cc, dict):
        cc = {}
    if not cc and mode == "crosscheck":
        # A run record lost from disk is rebuilt from the checkpoint spec;
        # reconstruct the frozen config from the individual spec keys.
        cc = {key: spec.get(arg) for arg, key in mapping
              if spec.get(arg) is not None}
        if spec.get("subagents") is not None:
            cc["subagents"] = spec.get("subagents")
    out["mode"] = "standard"
    if mode == "crosscheck" or (not mode and cc):
        if not cc and str(saved.get("mode") or "") == "crosscheck":
            raise RuntimeError(
                "cannot resume crosscheck run: the saved job has no "
                "crosscheck_config (refusing to downgrade to standard mode)")
        out["mode"] = "crosscheck"
        for arg, key in mapping:
            if cc.get(key) is not None:
                out[arg] = cc[key]
        if cc.get("subagents") is not None:
            out["subagents"] = cc["subagents"]
    for name in ("auto_parallel", "auto_parallel_min_confidence",
                 "write_set", "risk_paths"):
        value = saved.get(name)
        if value is None:
            value = spec.get(name)
        if value is None and isinstance(saved.get("pipeline"), dict):
            value = saved["pipeline"].get(name)
        if value is not None:
            out[name] = value
    # The per-job contributor decision is job surface: the saved run
    # record wins, the checkpoint spec is the fallback, and config is
    # never consulted here (a job-level opt-out must not revert to a
    # permissive config and launch a contributor model on resume).
    if saved.get("muse_contributor_ok") is not None:
        out["muse_contributor_ok"] = bool(saved.get("muse_contributor_ok"))
    elif spec.get("muse_contributor_ok") is not None:
        out["muse_contributor_ok"] = bool(spec.get("muse_contributor_ok"))
    return out


def _reuse_prior_builder(args):
    """True when a saved builder phase may be reused as-is on resume.

    A mixed resume with unfinished slices never reuses: the partial
    builder must re-enter mixed dispatch for focused recovery instead
    of reusing a merge that skipped those slices.
    """
    try:
        if args.get("_prior_builder") is None:
            return False
        return not args.get("_mixed_slices")
    except Exception:
        return False


def _mixed_resume_args(saved):
    """Resume args restoring a mixed-team job (brief R4a item 4).

    Pure helper (unit-testable): restores the worker list from the saved
    run, narrows the partition to the unfinished slices for focused
    recovery, and restores each worker's live session (``session_id`` /
    ``transport_session_id`` / checkpoint) so workers resume from their
    own checkpoints/sessions.

    Vendor affinity: a worker keeps ONLY its own unfinished slices and a
    finished worker (no unfinished slice of its own) is dropped — the
    unfinished slices are never redistributed across all workers, so a
    failed dsh slice can never land on MiMo (leaving dsh empty and the
    resume refused) and no slice ever changes vendor.
    """
    out = {}
    saved = saved if isinstance(saved, dict) else {}
    saved_workers = saved.get("workers")
    if not (isinstance(saved_workers, list) and saved_workers):
        return out
    unfinished = [str(name) for name in
                  (saved.get("unfinished_slices") or []) if str(name)]
    unfinished_set = set(unfinished)
    planned = saved.get("planned_slices") or []
    by_name = {}
    for sl in planned:
        name = (sl.get("name") if isinstance(sl, dict) else str(sl))
        if name:
            by_name[str(name)] = sl
    sessions = {}
    for item in saved.get("worker_resume") or []:
        if not isinstance(item, dict):
            continue
        sid = (item.get("session_id") or item.get("transport_session_id")
               or item.get("checkpoint"))
        if item.get("key") and sid:
            sessions[str(item.get("key"))] = str(sid)
    # R4a-5 W2-2: restore each worker's private checkout alongside its
    # session; remapped to the resumed worker keys exactly like sessions.
    checkouts = {}
    _saved_checkouts = saved.get("worker_checkouts")
    if isinstance(_saved_checkouts, dict):
        for _ck, _cv in _saved_checkouts.items():
            if isinstance(_cv, dict) and _cv.get("root"):
                checkouts[str(_ck)] = {"root": _cv.get("root"),
                                       "owner_run_id": _cv.get("owner_run_id") or saved.get("id"),
                                       "baseline": (_cv.get("baseline")
                                                    or {})}
    workers = []
    remapped_sessions = {}
    remapped_checkouts = {}
    _consumed_checkout_keys = set()
    new_slices = []
    saved_affinity = any(
        isinstance(w, dict) and w.get("slices") for w in saved_workers)
    if saved_affinity:
        # Original assignments are known: keep each worker that owns at
        # least one unfinished slice, narrowed to exactly those slices.
        for idx, w in enumerate(saved_workers):
            if not isinstance(w, dict):
                continue
            own_unfinished = [
                s for s in (w.get("slices") or [])
                if not unfinished_set or str((s.get("name") if isinstance(s, dict)
                        else s) or "") in unfinished_set]
            if not own_unfinished:
                continue
            key = "w%d" % len(workers)
            worker = {
                "provider": str(w.get("provider") or w.get("vendor")
                                or "dsh"),
                "agents": w.get("agents") or 1,
                "vendor": str(w.get("vendor") or w.get("provider")
                             or "dsh"),
                "slices": [dict(s) if isinstance(s, dict)
                           else {"name": str(s), "goal": "",
                                 "write_set": [str(s)]}
                           for s in own_unfinished],
            }
            workers.append(worker)
            new_slices.extend(worker["slices"])
            old_sid = sessions.get("w%d" % idx)
            if old_sid:
                remapped_sessions[key] = old_sid
            _old_co = checkouts.get("w%d" % idx)
            if _old_co:
                remapped_checkouts[key] = _old_co
                _consumed_checkout_keys.add("w%d" % idx)
    else:
        # Legacy records predate per-worker assignments: keep the old
        # shape (all workers, round-robin narrows them) but never leave
        # a worker empty — drop workers that receive nothing so the
        # resume cannot be refused for an empty assignment.
        workers = [
            {"provider": str(w.get("provider") or w.get("vendor") or "dsh"),
             "agents": w.get("agents") or 1}
            for w in saved_workers if isinstance(w, dict)]
        if unfinished:
            narrowed = split_slices_for_workers(
                [{"provider": w["provider"], "agents": w["agents"],
                  "slices": []} for w in workers],
                [by_name.get(name, {"name": name, "goal": "",
                                    "write_set": [name]})
                 for name in unfinished])
            kept = []
            for idx, w in enumerate(narrowed):
                if not w.get("slices"):
                    continue
                key = "w%d" % len(kept)
                worker = dict(workers[idx])
                worker["slices"] = w.get("slices")
                kept.append(worker)
                old_sid = sessions.get("w%d" % idx)
                if old_sid:
                    remapped_sessions[key] = old_sid
                _old_co = checkouts.get("w%d" % idx)
                if _old_co:
                    remapped_checkouts[key] = _old_co
                    _consumed_checkout_keys.add("w%d" % idx)
            workers = kept
            new_slices = [s for w in workers for s in w.get("slices") or []]
        else:
            remapped_sessions = dict(sessions)
            remapped_checkouts = dict(checkouts)
            _consumed_checkout_keys.update(checkouts)
    if not workers:
        return out
    out["workers"] = workers
    if new_slices:
        out["_mixed_slices"] = new_slices
    if remapped_sessions:
        out["_worker_sessions"] = remapped_sessions
    if remapped_checkouts:
        out["_worker_checkouts"] = remapped_checkouts
    # Unmapped checkouts are loss only when their work may still be
    # owed: a saved worker whose slices are ALL finished needs no
    # restore, so its lingering checkout is not data loss.  Unknown
    # keys (skewed records) and workers with unfinished slices are
    # still reported.
    _w2_unmapped_co = {}
    for _k, _v in checkouts.items():
        if _k in _consumed_checkout_keys:
            continue
        _skip_finished = False
        try:
            for _i, _w in enumerate(saved_workers):
                if not isinstance(_w, dict) or "w%d" % _i != _k:
                    continue
                _own = [str(s.get("name")) if isinstance(s, dict)
                        else str(s)
                        for s in (_w.get("slices") or [])]
                if _own and not (set(_own) & unfinished_set):
                    _skip_finished = True
                break
        except Exception:
            _skip_finished = False
        if _skip_finished:
            continue
        _w2_unmapped_co[_k] = _v
    if _w2_unmapped_co:
        out["_worker_checkouts_unmapped"] = _w2_unmapped_co
    return out


def resume_harness(args, cfg, progress_cb=None, cancel_check=None):
    """Resume a checkpointed run from its last finished phase.

    Works with or without ``runs/<id>.json``: the checkpoint metadata carries a
    self-sufficient job spec, so a killed run whose log write was lost is still
    discoverable. A completed builder is reused, finished review/revision
    rounds are reused (including a rejected review plus its revision), and an
    accepted review report is restored verbatim instead of being replaced by a
    stub.

    Returns ``(text, run, path)`` exactly like :func:`run_harness`.
    """
    run_id = str(args.get("resume_run_id") or "").strip()
    if not run_id:
        raise RuntimeError("resume_run_id is required")
    jobs.assert_resume_inactive(cfg, run_id)
    root = Path(cfg.state_dir) / "checkpoints"
    manifest = checkpoints.Checkpoint.find(root, run_id)
    if not manifest:
        raise RuntimeError("No durable checkpoint for run %r; start a new run" % run_id)
    try:
        saved, _json_path, md_path = find_run(run_id, cfg)
    except RuntimeError:
        saved, md_path = _synthetic_saved_run(manifest), None
    metadata = manifest.get("metadata") or {}
    spec = dict(metadata.get("spec") or {})
    for key in ("workers", "original_workers", "planned_slices", "unfinished_slices"):
        if not saved.get(key) and spec.get(key):
            saved[key] = spec[key]
    if not any(worker.get("slices") for worker in saved.get("workers") or []
               if isinstance(worker, dict)):
        if any(worker.get("slices") for worker in spec.get("workers") or []
               if isinstance(worker, dict)):
            saved["workers"] = spec["workers"]
    # A paused reviewer question is durable in the checkpoint even when the
    # run record is synthetic or predates the question. Recover it before the
    # "nothing left to execute" decision so the supplied answer is applied.
    pending_attention = saved.get("reviewer_attention")
    if not isinstance(pending_attention, dict) or not pending_attention:
        pending_attention = None
        for source in (metadata, spec):
            found = source.get("reviewer_attention")
            if isinstance(found, dict) and found:
                pending_attention = found
                break
        if pending_attention is None:
            for phase in (manifest.get("phases") or {}).values():
                data = (phase or {}).get("data") or {}
                found = data.get("reviewer_attention")
                if isinstance(found, dict) and found:
                    pending_attention = found
                    break
        if pending_attention is not None:
            saved["reviewer_attention"] = dict(pending_attention)
            reason = (metadata.get("reviewer_attention_reason")
                      or spec.get("reviewer_attention_reason"))
            if reason and not saved.get("reviewer_attention_reason"):
                saved["reviewer_attention_reason"] = reason
    # P2-1: revalidate before any phase. A pre-authority 3.8.0 record gets a
    # conservative legacy envelope; a record that advertises authority but has
    # none/invalid/newer authority fails closed.
    try:
        effective_authority, policy_drift = authority.revalidate_run(
            saved, cfg, metadata)
    except authority.AuthorityError as exc:
        raise RuntimeError(
            "Authority revalidation failed for run %s: %s" % (run_id, exc))
    saved["authority"] = effective_authority.to_dict()
    saved["authority_version"] = authority.AUTHORITY_VERSION
    saved["policy_drift"] = policy_drift
    saved["reviewer_override"] = bool(effective_authority.reviewer_override)
    saved["reviewer_policy_source"] = (
        "reviewer_override" if effective_authority.reviewer_override
        else "forced_read_only")
    # Keep the checkpoint copy in step with the revalidated envelope so a later
    # resume starts from the same stricter intersection.
    try:
        cp = checkpoints.Checkpoint(root, run_id)
        current = cp.load() or {}
        current_metadata = dict(current.get("metadata") or {})
        current_metadata["authority"] = effective_authority.to_dict()
        current_metadata["authority_version"] = authority.AUTHORITY_VERSION
        current_metadata["policy_drift"] = policy_drift
        cp.update(metadata=current_metadata)
    except Exception:
        pass
    # Fill gaps in an early skeleton (or a synthetic record) from the spec.
    for key in ("prompt", "workspace", "title", "subagents", "quality_used",
                "independent_review", "quality_rounds", "skill",
                "builder_sandbox", "reviewer_sandbox", "transport", "add_dirs",
                "output_files", "answer"):
        if saved.get(key) in (None, "", []) and spec.get(key) is not None:
            saved[key] = spec.get(key)
    # Saved run records are redacted on write, so a home workspace is stored
    # as ``~/DeepSeek-MCP/harness-workspace``. Expand it before restoring an
    # accepted REVIEW.md or passing the workspace to a resumed phase.
    workspace = os.path.expanduser(
        str(saved.get("workspace") or cfg.harness_workspace))
    prompt = saved.get("prompt") or ""
    if not prompt:
        raise RuntimeError("Saved run %r has no prompt to resume" % run_id)
    _aa_text = str(args.get("answer") or args.get("option") or ""
                   or args.get("attention_answer") or ""
                   or args.get("attention_option") or "").lower()
    if args.get("apply_anyway") is True or "apply anyway" in _aa_text:
        try:
            _pipeline_mod = pipeline_mod
        except Exception:
            try:
                from . import pipeline as _pipeline_mod
            except Exception:
                _pipeline_mod = _feature_module("pipeline")
        try:
            _aa = _pipeline_mod.apply_anyway(cfg, saved)
        except Exception as _exc:
            _aa = {"ok": False, "status": "manual", "applied": False,
                   "reason": str(_exc)[:300], "patch_path": None,
                   "worktree": None}
        if not isinstance(_aa, dict):
            _aa = {"ok": False, "status": "manual", "applied": False,
                   "reason": "apply_anyway_failed", "patch_path": None,
                   "worktree": None}
        saved["apply_anyway_result"] = _aa
        if _aa.get("applied") or _aa.get("ok"):
            _aa_msg = ("apply anyway: patch applied to the canonical workspace "
                       "(status=%s, patch=%s, worktree=%s)."
                       % (_aa.get("status"), _aa.get("patch_path"),
                          _aa.get("worktree")))
        else:
            _aa_msg = ("apply anyway: manual apply required (reason=%s, "
                       "status=%s, patch=%s, worktree=%s)."
                       % (_aa.get("reason"), _aa.get("status"),
                          _aa.get("patch_path"), _aa.get("worktree")))
        return (_aa_msg, saved, md_path)
    prior_rounds, accepted_review = _prior_rounds(manifest)
    saved_review_partial = _resume_review_partial(
        saved, manifest, prior_rounds, workspace, run_id)
    next_phase = None
    for name in manifest.get("plan") or []:
        if ((manifest.get("phases") or {}).get(str(name)) or {}).get("status") != "done":
            next_phase = str(name)
            break
    reviewer_pending_saved = bool(saved.get("reviewer_attention"))
    review_phase_left = any(
        str(name).startswith("review-")
        and str(((manifest.get("phases") or {}).get(str(name)) or {})
                .get("status") or "").strip().lower() != "done"
        for name in (manifest.get("plan") or []))
    if (reviewer_pending_saved and not review_phase_left
            and (args.get("answer") is not None
                 or args.get("option") is not None)):
        # The paused reviewer question has an answer; re-enter run_harness so
        # the chosen candidate is preflighted and the paid review runs, even
        # when the manifest already marks every review phase done.
        next_phase = "review-1"

    # P3-2: a convergence stop finalized the run with the repeated defect
    # signature unanswered. ``resume_with_scope`` must reopen one
    # revision/review cycle before the "nothing left to execute" return;
    # otherwise the advertised remedy is a no-op.
    scope_option = str(args.get("option") or "").strip().lower()
    scope_answer = str(args.get("answer") or "").strip()
    last_review_round = max(
        [int(item.get("round") or 0) for item in prior_rounds
         if isinstance(item, dict) and item.get("kind") == "review"] or [0])
    scope_resume = bool(
        scope_option == "resume_with_scope"
        and accepted_review is None
        and last_review_round > 0
        and (saved.get("convergence_attention")
             or saved.get("convergence_stopped")))
    scope_round = last_review_round if scope_resume else None
    scope_note = ""
    if scope_resume:
        scope_note = scope_answer or (
            "Address only the blocking defect(s) repeated in the last review; "
            "keep the rest of the deliverable unchanged and verify the fix.")
    if scope_resume:
        resume_quality_rounds = int(
            saved.get("quality_rounds") or spec.get("quality_rounds") or 1)
        resume_quality_rounds = max(resume_quality_rounds,
                                    last_review_round + 1)
        saved["quality_rounds"] = resume_quality_rounds
    # The convergence question advertises accept_below_gate and stop as
    # terminal answers as well as resume_with_scope.  They must resolve the
    # pending question instead of copying it into the no-op resume and letting
    # _finalize_work hold the work as needs_input forever.
    convergence_pending = bool(saved.get("convergence_attention")
                               or saved.get("convergence_stopped"))
    terminal_option = (
        scope_option if (scope_option in ("accept_below_gate", "stop")
                         and accepted_review is None and convergence_pending)
        else "")
    if not scope_resume and (accepted_review is not None or next_phase is None
                             or terminal_option):
        # Nothing left to execute: the accepted review (or the last phase) is
        # the result. Never launch a DSH process just to re-print it.
        result = dict(saved)
        result["resumed"] = True
        result["resumed_from"] = run_id
        saved_work_id = saved.get("work_id") or spec.get("work_id")
        if saved_work_id and not result.get("work_id"):
            result["work_id"] = saved_work_id
        if result.get("work_id") and result.get("attempt_no") is None:
            try:
                current = _work_store(cfg).load(str(result["work_id"]))
                if isinstance(current, dict):
                    result["attempt_no"] = current.get("attempt_no")
            except Exception:
                pass
        # A durable "accepted" checkpoint is written as soon as the reviewer
        # returns, before run_harness applies the post-review budget gates. A
        # kill in that window must not let resume relabel an over-budget run as
        # a clean "ok": re-evaluate both whole-job bounds from saved state.
        max_cost = effective_authority.job_max_cost_usd
        max_seconds = effective_authority.job_max_seconds
        elapsed = _saved_elapsed_seconds(saved, manifest, max_seconds)
        builder_data = ((manifest.get("phases") or {}).get("builder") or {}).get("data")
        work_spend, work_cost_known = _resume_spend(saved, prior_rounds, builder_data)
        spent = max(work_spend, float(saved.get("job_cost_usd") or 0.0))
        cost_known = work_cost_known and bool(saved.get("job_cost_known", True))
        try:
            booked = budget_mod.CostLedger(cfg.state_dir).snapshot(run_id, limit=max_cost)
            spent = max(spent, float(booked.get("committed") or 0.0))
            booked_known = bool(booked.get("cost_known", True))
            cost_known = cost_known and booked_known
            work_cost_known = work_cost_known and booked_known
        except Exception:
            cost_known = False
        overrun = None
        if max_seconds is not None:
            try:
                if float(max_seconds) > 0 and elapsed >= float(max_seconds):
                    overrun = "deadline"
            except (TypeError, ValueError):
                pass
        if overrun is None and max_cost is not None:
            if budget_mod.JobBudget(None, max_cost).cost_exceeded(
                    spent, cost_known):
                overrun = "budget"
        if overrun and result.get("status") in (
                None, "", "running", "ok", "ok_rescued", "ok_below_gate"):
            result["status"] = ("deadline_exceeded" if overrun == "deadline"
                                else "budget_exceeded")
            result["stop_reason"] = ("deadline" if overrun == "deadline"
                                     else "budget")
            result["status_detail"] = status_mod.STATUS_MEANING[
                result["status"]]
            result["review_status"] = "stopped"
            result["review_passed"] = False
        if accepted_review is not None:
            if result.get("status") not in ("deadline_exceeded",
                                            "budget_exceeded"):
                result["review_status"] = "accepted"
                result["review_passed"] = True
            result["quality_score"] = accepted_review.get("score")
            result["review_rounds"] = prior_rounds
            _restore_review_report(workspace, accepted_review)
            _report_text, report_path = _read_review(workspace)
            if report_path:
                result["review_report"] = report_path
        # A saved skeleton still says "running" because it was written before
        # the first spawn. Once every phase is done (or the review was already
        # accepted) there is nothing left that could change the outcome, so
        # finalize instead of returning a permanently-running record.
        for name in ("answer", "option"):
            if args.get(name) is not None:
                result["attention_" + name] = api.redact_secrets(
                    str(args.get(name)))
        if result.get("status") in (None, "", "running"):
            _resume_final_status(result, prior_rounds, spec=spec,
                                 accepted_review=accepted_review)
        else:
            result.setdefault(
                "status_detail",
                status_mod.STATUS_MEANING.get(result.get("status"), ""))
        if terminal_option:
            attention = result.get("convergence_attention")
            question = ((attention or {}).get("question")
                        if isinstance(attention, dict) else None)
            result["attention_resolution"] = terminal_option
            result["attention_question"] = (
                api.redact_secrets(str(question))[:500] if question else None)
            result["attention_resolved"] = True
            result["accepted_below_gate"] = (
                terminal_option == "accept_below_gate")
            result["convergence_resolution"] = {
                "option": terminal_option,
                "resolved": True,
            }
            result["review_status"] = "stopped"
            result["review_passed"] = False
            # Clearing this is what lets _finalize_work record a terminal
            # result and finish the work item instead of asking again.
            result.pop("convergence_attention", None)
        result["status_vocabulary"] = "3.6"
        result["estimated_cost_usd"] = work_spend if work_cost_known else None
        result["priced_cost_subtotal_usd"] = work_spend
        result["cost_known"] = work_cost_known
        result["job_cost_usd"] = spent
        result["job_cost_known"] = cost_known
        try:
            history_runs = load_runs(cfg)
        except Exception:
            history_runs = []
        path = _save_terminal(result, cfg, history_runs, None, cancel_check)
        try:
            checkpoints.Checkpoint(
                Path(cfg.state_dir) / "checkpoints", run_id).finalize({
                    "status": result.get("status"),
                    "status_detail": result.get("status_detail"),
                    "quality_score": result.get("quality_score"),
                    "review_status": result.get("review_status"),
                    "resumed_from": run_id,
                })
        except Exception:
            pass
        text = _result_text(result, path)
        if progress_cb:
            try:
                progress_cb("run %s already finished; nothing to resume" % run_id)
            except Exception:
                pass
        return text, result, path

    builder_phase = (manifest.get("phases") or {}).get("builder") or {}
    builder_data = dict(builder_phase.get("data") or {})
    # P1-1: an unfinished resume is a new attempt of the same work item, never
    # a new work identity.  This happens only after the no-op early return so a
    # completed run does not leave a leaking active lease.
    work_id = saved.get("work_id") or spec.get("work_id")
    resume_attempt = None
    if work_id:
        try:
            work_doc = _work_store(cfg).begin_attempt(
                str(work_id), reason="resume", pid=os.getpid())
            resume_attempt = work_doc.get("attempt_no")
            try:
                manifest_cp = checkpoints.Checkpoint(root, run_id)
                current = manifest_cp.load() or {}
                metadata = dict(current.get("metadata") or {})
                spec_copy = dict(metadata.get("spec") or {})
                spec_copy["work_id"] = str(work_id)
                spec_copy["attempt_no"] = resume_attempt
                metadata["spec"] = spec_copy
                manifest_cp.update(metadata=metadata)
            except Exception:
                pass
        except Exception as exc:
            saved["work_error"] = api.redact_secrets(str(exc))
    saved_baseline_dir = None
    saved_baseline_round = None
    saved_baseline = saved.get("review_baseline")
    if isinstance(saved_baseline, dict) and saved_baseline.get("dir"):
        saved_baseline_dir = str(saved_baseline["dir"])
        saved_baseline_round = saved_baseline.get("round")
    # A review cut off by the whole-job deadline must not be refused forever on
    # resume. If a review phase actually started (failed/interrupted/running) or
    # a usable partial exists and the saved clock is already exhausted, grant a
    # fresh window for the remaining review/revision phases only. A review that
    # is still pending never resets the clock (R5b), and cost is never reset.
    review_started = bool(saved_review_partial)
    if not review_started:
        for name in manifest.get("plan") or []:
            name = str(name)
            if not name.startswith("review-"):
                continue
            phase_status = str(
                ((manifest.get("phases") or {}).get(name) or {})
                .get("status") or "").strip().lower()
            if phase_status in ("failed", "interrupted", "running"):
                review_started = True
                break
    review_deadline_reset = False
    if review_started:
        max_seconds = effective_authority.job_max_seconds
        try:
            if max_seconds is not None and float(max_seconds) > 0:
                elapsed = _saved_elapsed_seconds(saved, manifest, max_seconds)
                if elapsed >= float(max_seconds):
                    review_deadline_reset = True
        except (TypeError, ValueError):
            review_deadline_reset = False
    if review_deadline_reset:
        saved["review_deadline_reset"] = True

    resume_args = {
        "prompt": prompt,
        "workspace": workspace,
        "title": saved.get("title") or "resumed %s" % run_id,
        "subagents": saved.get("subagents"),
        "quality": saved.get("quality_used"),
        "independent_review": saved.get("independent_review"),
        "quality_rounds": saved.get("quality_rounds"),
        "skill": saved.get("skill"),
        "sandbox": effective_authority.sandbox,
        "reviewer_sandbox": authority.reviewer_policy_for(
            effective_authority, cfg),
        "transport": saved.get("transport"),
        "review_preflight": saved.get(
            "review_preflight", spec.get("review_preflight")),
        "review_preflight_timeout": saved.get(
            "review_preflight_timeout", spec.get("review_preflight_timeout")),
        "add_dirs": list(saved.get("add_dirs") or []),
        "job_max_seconds": effective_authority.job_max_seconds,
        "job_max_cost_usd": effective_authority.job_max_cost_usd,
        "_authority_envelope": effective_authority.to_dict(),
        "live_scaling": saved.get("live_scaling", spec.get("live_scaling")),
        "live_scaling_threshold": saved.get("live_scaling_threshold",
                                            spec.get("live_scaling_threshold")),
        "live_scaling_max_extra_waves": saved.get(
            "live_scaling_max_extra_waves", spec.get("live_scaling_max_extra_waves")),
        "_resume_from": run_id,
        "_source_run_id": run_id,
        "_job_elapsed_seconds": (0.0 if review_deadline_reset
                                 else _saved_elapsed_seconds(saved, manifest)),
        "_review_deadline_reset": review_deadline_reset,
        "_prior_rounds": prior_rounds,
        "_preserve_review": bool(prior_rounds and accepted_review is None),
    }
    # 3.14.2: a resumed job keeps crosscheck/audit/auto-parallel semantics
    # (and the per-job contributor decision).  _resume_job_args raises
    # rather than silently downgrading crosscheck.
    resume_args.update(_resume_job_args(saved, spec))
    _declined = saved.get("independent_review_declined")
    if _declined is None:
        _declined = spec.get("independent_review_declined")
    if _declined:
        resume_args["independent_review"] = False
    elif saved.get("independent_review"):
        resume_args["independent_review"] = True
    # Focused resume narrows the dispatch list, but never reviewer eligibility.
    contributors = dict(spec)
    contributors.update(saved)
    prior_vendors, prior_unknown = reviewer_vendor.builder_vendor_set(cfg, run=contributors)
    resume_args["_prior_builder_vendors"] = sorted(
        set(prior_vendors) | set(saved.get("prior_builder_vendors") or [])
        | set(saved.get("builder_vendors") or []))
    resume_args["_prior_builder_unknown"] = bool(
        prior_unknown or saved.get("prior_builder_unknown"))
    if saved.get("builder_model"):
        resume_args["_saved_builder_model"] = dict(saved["builder_model"])
    # Mixed-team resume (brief R4a item 4): restore the worker list, only
    # the unfinished slices (focused recovery), and each worker's live
    # session so workers resume from their own checkpoints/sessions.
    resume_args.update(_mixed_resume_args(saved))
    resume_args["_original_workers"] = (saved.get("original_workers")
                                        or saved.get("workers") or [])
    # The paused question may name a per-job reviewer that only existed in the
    # original args.  Restore it from the run record or the checkpoint spec so
    # the chosen candidate can be matched and executed.
    for name in ("reviewer_model", "reviewer_provider"):
        value = saved.get(name) or spec.get(name)
        if value not in (None, "", []):
            resume_args[name] = str(value)
    if saved.get("reviewer_attention"):
        resume_args["_saved_reviewer_attention"] = dict(
            saved["reviewer_attention"])
    if saved_review_partial:
        resume_args["_review_partial"] = saved_review_partial
    if saved_baseline_dir:
        resume_args["_review_baseline_dir"] = saved_baseline_dir
        if saved_baseline_round is not None:
            resume_args["_review_baseline_round"] = saved_baseline_round
    if scope_resume:
        resume_args["quality_rounds"] = int(saved["quality_rounds"])
        resume_args["_scope_resume"] = {
            "round": int(scope_round),
            "note": scope_note,
        }
    if work_id:
        resume_args["_work_id"] = str(work_id)
        resume_args["_attempt_no"] = resume_attempt
        resume_args["_fingerprint"] = (saved.get("request_fingerprint")
                                       or spec.get("request_fingerprint"))
    for name in ("answer", "option"):
        if args.get(name) is not None:
            saved["attention_" + name] = args.get(name)
            resume_args["attention_" + name] = args.get(name)
    if builder_phase.get("status") == "done":
        if "estimated_cost_usd" in builder_data:
            prior_builder_cost = builder_data["estimated_cost_usd"]
        else:
            prior_builder_cost = saved.get("estimated_cost_usd")
            completed_review_cost, known_review_cost = _running_cost(prior_rounds)
            if isinstance(prior_builder_cost, (int, float)) and known_review_cost:
                prior_builder_cost = max(0.0, prior_builder_cost - completed_review_cost)
        resume_args["_prior_builder"] = {
            "status": "ok",
            "answer": saved.get("answer"),
            "seconds": builder_data.get("seconds"),
            "output_files": builder_data.get("output_files")
            or saved.get("output_files") or [],
            "session_logs": [],
            "estimated_cost_usd": prior_builder_cost,
            "priced_cost_subtotal_usd": builder_data.get("priced_cost_subtotal_usd"),
            "tokens_in": saved.get("tokens_in"),
            "cache_read_tokens": saved.get("cache_read_tokens"),
            "tokens_out": saved.get("tokens_out"),
            "transport": builder_data.get("transport") or "headless",
            "transport_session_id": builder_data.get("session_id"),
            "sandbox": saved.get("builder_sandbox"),
        }
    else:
        session_id = builder_data.get("session_id")
        if session_id:
            resume_args["resume_session_id"] = session_id
        resume_args["prompt"] = (
            prompt
            + "\n\n[CONNECTOR RESUME] A previous attempt was interrupted. "
              "Continue the same task from the existing workspace state; do not "
              "redo completed work. Finish the deliverables and report.")
    if progress_cb:
        try:
            progress_cb("resuming run %s from checkpoint (builder=%s, next=%s, "
                        "reused=%d phase(s))"
                        % (run_id, builder_phase.get("status") or "unknown",
                           next_phase, len(prior_rounds)))
        except Exception:
            pass
    return run_harness(resume_args, cfg, progress_cb=progress_cb,
                       cancel_check=cancel_check)
