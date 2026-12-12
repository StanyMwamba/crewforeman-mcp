"""Official DeepSeek model-list probe (stdlib only, Python 3.9+).

Privacy gates -- every public entry point never raises:

* Network access happens only inside :func:`list_models` when
  :func:`probe_allowed` is true: the cfg opt-in is not disabled, neither
  ``CREWFOREMAN_DEEPSEEK_MODELS_REFRESH`` (off values) nor
  ``CREWFOREMAN_OFFLINE`` / ``CI`` / pytest has disabled probes, the cfg
  endpoint is exactly the official HTTPS endpoint, and a DeepSeek API key
  resolves. Callers must fall back locally when this module returns ``[]``
  (no key is ever required by callers).

* The key is used only in the ``Authorization: Bearer`` header of the single
  GET to the fixed :data:`MODELS_URL`. It is never printed, logged, cached,
  or written to the cache file.

* The cache file ``<state_dir>/deepseek-models/models.json`` (mode 0600 in a
  0700 directory) stores only validated model ids and timestamps.

* Redirects are rejected, response bodies are capped, JSON non-finite
  constants are rejected, and ids are validated, deduped, and capped before
  use. On fetch failure prior (even stale) models are kept locally, subject
  to a 300-second negative throttle between attempts.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import re
import tempfile
import time
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

try:  # Package import (normal path); absolute import as a load fallback.
    from . import credentials
except Exception:  # pragma: no cover - standalone load fallback
    try:
        from crewforeman_mcp import credentials  # type: ignore
    except Exception:
        credentials = None  # type: ignore[assignment]

__all__ = [
    "MODELS_URL",
    "OFFICIAL_BASE_URL",
    "list_models",
    "is_official_endpoint",
    "probe_allowed",
    "reset_cache",
]

MODELS_URL = "https://api.deepseek.com/models"
OFFICIAL_BASE_URL = "https://api.deepseek.com"

_MAX_RESPONSE_BYTES = 256 * 1024
_MAX_CACHE_BYTES = 1024 * 1024
_MAX_MODELS = 512
_TIMEOUT_SECONDS = 5
_DEFAULT_TTL_SECONDS = 3600.0
_NEGATIVE_THROTTLE_SECONDS = 300.0
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on", "y"})
_FALSY_ENV_VALUES = frozenset({"", "0", "false", "no", "off"})
_DISABLED_CFG_VALUES = ("0", "false", "no", "off")
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_MISSING = object()

# In-memory cache, keyed by cache-file path ("" when memory-only).
_MEMORY_CACHE: Dict[str, Dict[str, Any]] = {}


def _cfg_get(cfg: Any, key: str, default: Any = None) -> Any:
    if cfg is None:
        return default
    try:
        if isinstance(cfg, dict):
            return cfg.get(key, default)
    except Exception:
        pass
    try:
        value = getattr(cfg, key, _MISSING)
        if value is not _MISSING:
            return value
    except Exception:
        pass
    try:
        getter = getattr(cfg, "get", None)
        if callable(getter):
            return getter(key, default)
    except Exception:
        pass
    return default


def _coerce_ttl(value: Any) -> float:
    if isinstance(value, bool):
        return float(_DEFAULT_TTL_SECONDS)
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except Exception:
            return float(_DEFAULT_TTL_SECONDS)
    else:
        return float(_DEFAULT_TTL_SECONDS)
    if not math.isfinite(number) or number < 0:
        return float(_DEFAULT_TTL_SECONDS)
    return number


def _coerce_timestamp(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except Exception:
            return 0.0
    else:
        return 0.0
    if not math.isfinite(number) or number < 0:
        return 0.0
    return number


def _is_enabled(cfg: Any) -> bool:
    value = _cfg_get(cfg, "deepseek_models_enabled", True)
    if value is False:
        return False
    if type(value) is int and value == 0:
        return False
    if isinstance(value, str) and value.strip().lower() in _DISABLED_CFG_VALUES:
        return False
    return True


def _reject_constant(name: str) -> Any:
    raise ValueError("non-finite JSON constant: %s" % name)


def _validate_models(value: Any) -> List[str]:
    if not isinstance(value, (list, tuple)):
        return []
    seen = set()
    models: List[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        if _MODEL_ID_RE.fullmatch(item) is None:
            continue
        if item in seen:
            continue
        seen.add(item)
        models.append(item)
        if len(models) >= _MAX_MODELS:
            break
    return models


def _state_dir(cfg: Any) -> Optional[str]:
    value = _cfg_get(cfg, "state_dir", None)
    if value is None:
        return None
    try:
        text = os.fspath(value)
    except Exception:
        return None
    if isinstance(text, bytes):
        text = os.fsdecode(text)
    text = str(text).strip()
    return text or None


def _cache_path(cfg: Any) -> Optional[str]:
    base = _state_dir(cfg)
    if not base:
        return None
    return os.path.join(base, "deepseek-models", "models.json")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        raise ValueError("redirect rejected")


def _default_opener(request, timeout=None):
    opener = urllib.request.build_opener(_NoRedirectHandler())
    return opener.open(request, timeout=_TIMEOUT_SECONDS if timeout is None else timeout)


def _make_request(url: str, key: Optional[str]) -> Any:
    headers = {
        "Accept": "application/json",
        "User-Agent": "crewforeman-model-refresh",
    }
    if key:
        headers["Authorization"] = "Bearer " + key
    request = urllib.request.Request(url, headers=headers)
    # urllib capitalizes "User-Agent" to "User-agent" on storage while
    # get_header() matches exactly on Python 3.9; keep the exact-case key
    # alongside it so both spellings read back the same value.
    try:
        request.headers["User-Agent"] = headers["User-Agent"]
    except Exception:
        pass
    return request


def _call_opener(opener: Optional[Callable[..., Any]], url: str, key: Optional[str]):
    if opener is None:
        return _default_opener(_make_request(url, key), timeout=_TIMEOUT_SECONDS)
    # An opener object exposing .open (e.g. an urllib OpenerDirector).
    # Exactly one call is made in every branch: a TypeError raised
    # *inside* the opener must not trigger a second attempt (which for
    # the request shape would drop the Authorization header).
    open_method = getattr(opener, "open", None)
    if callable(open_method) and not callable(opener):
        request = _make_request(url, key)
        return open_method(request, timeout=_TIMEOUT_SECONDS)
    # Support urlopen-style opener(request, timeout=...) and simple
    # opener(url, timeout=...) fakes, decided by signature inspection
    # (mirrors price_catalog._call_opener).
    first = "request"
    accepts_timeout = True
    try:
        params = list(inspect.signature(opener).parameters.values())
        named = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        if named:
            first = named[0].name.lower()
        accepts_timeout = any(
            p.name == "timeout" or p.kind == inspect.Parameter.VAR_KEYWORD
            for p in params)
    except Exception:
        first = "request"
        accepts_timeout = True
    if first in ("url", "u", "address", "uri", "link"):
        if accepts_timeout:
            return opener(url, timeout=_TIMEOUT_SECONDS)
        return opener(url)
    request = _make_request(url, key)
    if accepts_timeout:
        return opener(request, timeout=_TIMEOUT_SECONDS)
    return opener(request)


def _read_response(response) -> bytes:
    if isinstance(response, (bytes, bytearray)):
        return bytes(response)
    if isinstance(response, str):
        return response.encode("utf-8")
    status = getattr(response, "status", None)
    if isinstance(status, int) and not isinstance(status, bool) and status != 200:
        raise ValueError("unexpected status %r" % status)
    getcode = getattr(response, "getcode", None)
    if callable(getcode):
        try:
            code = getcode()
        except Exception:
            code = None
        if isinstance(code, int) and code != 200:
            raise ValueError("unexpected status %r" % code)
    resp = response
    enter = getattr(resp, "__enter__", None)
    exit_ = getattr(resp, "__exit__", None)
    if callable(enter) and callable(exit_):
        with resp:
            return _read_body(resp)
    return _read_body(resp)


def _read_body(resp) -> bytes:
    limit = _MAX_RESPONSE_BYTES + 1
    try:
        data = resp.read(limit)
    except TypeError:
        data = resp.read()
    if isinstance(data, str):
        data = data.encode("utf-8")
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("response body is not bytes")
    return bytes(data)


def _atomic_write(path: str, data: bytes) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except Exception:
        pass
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".models-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, 0o600)
        except Exception:
            pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except Exception:
            pass
    except BaseException:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
        raise


def _empty_record() -> Dict[str, Any]:
    return {"models": [], "fetched_at": 0.0, "last_attempt_at": 0.0}


def _copy_record(record: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "models": list(record.get("models") or []),
        "fetched_at": float(record.get("fetched_at") or 0.0),
        "last_attempt_at": float(record.get("last_attempt_at") or 0.0),
    }


def _read_cache_file(path: Optional[str]) -> Optional[Dict[str, Any]]:
    if not path:
        return None
    try:
        if not os.path.isfile(path):
            return None
        if os.path.getsize(path) > _MAX_CACHE_BYTES:
            return None
        with open(path, "rb") as handle:
            raw = handle.read(_MAX_CACHE_BYTES + 1)
        if len(raw) > _MAX_CACHE_BYTES:
            return None
        data = json.loads(raw, parse_constant=_reject_constant)
        if not isinstance(data, dict):
            return None
        return {
            "models": _validate_models(data.get("models")),
            "fetched_at": _coerce_timestamp(data.get("fetched_at")),
            "last_attempt_at": _coerce_timestamp(data.get("last_attempt_at")),
        }
    except Exception:
        return None


def _load_record(cache_key: str, path: Optional[str]) -> Dict[str, Any]:
    file_record = _read_cache_file(path) if path else None
    memory_record = None
    try:
        stored = _MEMORY_CACHE.get(cache_key)
        if isinstance(stored, dict):
            memory_record = _copy_record(stored)
    except Exception:
        memory_record = None
    if file_record is not None and memory_record is not None:
        if file_record["fetched_at"] >= memory_record["fetched_at"]:
            chosen = _copy_record(file_record)
        else:
            chosen = _copy_record(memory_record)
        chosen["last_attempt_at"] = max(
            float(file_record["last_attempt_at"]),
            float(memory_record["last_attempt_at"]),
        )
    elif file_record is not None:
        chosen = _copy_record(file_record)
    elif memory_record is not None:
        chosen = _copy_record(memory_record)
    else:
        chosen = _empty_record()
    try:
        _MEMORY_CACHE[cache_key] = _copy_record(chosen)
    except Exception:
        pass
    return chosen


def _store_record(cache_key: str, path: Optional[str], record: Dict[str, Any]) -> None:
    stored = {
        "models": _validate_models(record.get("models")),
        "fetched_at": _coerce_timestamp(record.get("fetched_at")),
        "last_attempt_at": _coerce_timestamp(record.get("last_attempt_at")),
    }
    try:
        _MEMORY_CACHE[cache_key] = _copy_record(stored)
    except Exception:
        pass
    if not path:
        return
    try:
        body = json.dumps(stored, separators=(",", ":")).encode("utf-8")
        _atomic_write(path, body)
    except Exception:
        pass


def _parse_models_payload(body: bytes) -> List[str]:
    data = json.loads(body, parse_constant=_reject_constant)
    if not isinstance(data, dict):
        raise ValueError("models top level is not an object")
    entries = data.get("data")
    if not isinstance(entries, list):
        raise ValueError("models data is not a list")
    raw_ids = []
    for entry in entries:
        if isinstance(entry, dict):
            raw_ids.append(entry.get("id"))
    return _validate_models(raw_ids)


def _now_seconds(now: Any) -> float:
    try:
        if now is None:
            return float(time.time())
        if isinstance(now, datetime):
            return float(now.timestamp())
        return float(now)
    except Exception:
        try:
            return float(time.time())
        except Exception:
            return 0.0


def is_official_endpoint(cfg: Any = None) -> bool:
    """True only when cfg base_url is exactly the official HTTPS endpoint."""
    try:
        value = _cfg_get(cfg, "base_url", None)
        if value is None:
            return True
        if not isinstance(value, str):
            try:
                value = os.fspath(value)
            except Exception:
                return False
            if isinstance(value, bytes):
                value = os.fsdecode(value)
            if not isinstance(value, str):
                return False
        text = value.strip()
        if not text:
            return True
        normalized = text.rstrip("/")
        return normalized.lower() == OFFICIAL_BASE_URL.lower()
    except Exception:
        return False


def _resolve_key(cfg: Any) -> Optional[str]:
    try:
        if credentials is None:
            return None
        value = credentials.resolve_key("DEEPSEEK_API_KEY", cfg)
    except Exception:
        return None
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    try:
        text = str(value).strip()
    except Exception:
        return None
    return text or None


def _probe_key(cfg: Any) -> Optional[str]:
    """Return the API key when a probe is allowed, else None. Never raises."""
    try:
        if not _is_enabled(cfg):
            return None
        refresh = os.environ.get("CREWFOREMAN_DEEPSEEK_MODELS_REFRESH", "")
        if refresh and refresh.strip().lower() in ("0", "false", "no", "off"):
            return None
        offline = os.environ.get("CREWFOREMAN_OFFLINE", "")
        if offline and offline.strip().lower() in _TRUTHY_ENV_VALUES:
            return None
        ci_value = os.environ.get("CI")
        if ci_value is not None and ci_value.strip().lower() not in _FALSY_ENV_VALUES:
            return None
        if "PYTEST_CURRENT_TEST" in os.environ:
            return None
        if not is_official_endpoint(cfg):
            return None
        return _resolve_key(cfg)
    except Exception:
        return None


def probe_allowed(cfg: Any = None) -> bool:
    """True when a network probe to MODELS_URL is allowed. Never raises."""
    try:
        return _probe_key(cfg) is not None
    except Exception:
        return False


def reset_cache() -> None:
    """Clear the in-memory cache (tests). The on-disk cache is kept."""
    try:
        _MEMORY_CACHE.clear()
    except Exception:
        pass


def list_models(cfg: Any = None, opener: Any = None, now: Any = None) -> List[str]:
    """Return validated DeepSeek model ids, or [] when no probe/cache.

    Serves a fresh cached list without network, fetches only when the probe
    is allowed, the cache is stale, and the negative throttle is inactive,
    and keeps prior (even stale) models when a fetch fails. Never raises.
    """
    prior: List[str] = []
    try:
        key = _probe_key(cfg)
        if key is None:
            return []
        ttl = _coerce_ttl(_cfg_get(cfg, "deepseek_models_ttl_seconds", _DEFAULT_TTL_SECONDS))
        now_seconds = _now_seconds(now)
        path = _cache_path(cfg)
        cache_key = path or ""
        record = _load_record(cache_key, path)
        prior = list(record.get("models") or [])
        fetched_at = float(record.get("fetched_at") or 0.0)
        last_attempt_at = float(record.get("last_attempt_at") or 0.0)
        if fetched_at > 0 and (now_seconds - fetched_at) <= ttl:
            return list(prior)
        if (
            last_attempt_at > 0
            and fetched_at < last_attempt_at
            and (now_seconds - last_attempt_at) < _NEGATIVE_THROTTLE_SECONDS
        ):
            return list(prior)
        try:
            body = _read_response(_call_opener(opener, MODELS_URL, key))
            if len(body) > _MAX_RESPONSE_BYTES:
                raise ValueError("models response oversize")
            models = _parse_models_payload(body)
            if not models:
                raise ValueError("models response has no valid ids")
        except Exception:
            failed = {
                "models": list(prior),
                "fetched_at": fetched_at,
                "last_attempt_at": now_seconds,
            }
            _store_record(cache_key, path, failed)
            return list(prior)
        _store_record(
            cache_key,
            path,
            {
                "models": list(models),
                "fetched_at": now_seconds,
                "last_attempt_at": now_seconds,
            },
        )
        return list(models)
    except Exception:
        try:
            return list(prior)
        except Exception:
            return []
