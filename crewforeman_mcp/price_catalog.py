"""Local models.dev price catalog (stdlib only, Python 3.9+).

Reads a models.dev-shaped JSON file (provider -> models -> id ->
cost{input, cache_read, output[, reasoning]} in USD per 1M tokens) from:
  1. cfg/env explicit path (CREWFOREMAN_PRICE_CATALOG_PATH),
  2. crewforeman refreshed cache: <state_dir>/price-catalog/models.json,
  3. $XDG_CACHE_HOME/mimocode/models.json or ~/.cache/mimocode/models.json.

Exact lookup only. Stale (older than TTL by mtime), corrupt, oversize,
missing, or disabled catalogs serve no rows. Network refresh is gated by
_refresh_allowed: the legacy CREWFOREMAN_PRICE_CATALOG_REFRESH env var forces
it on (1/true/yes/on) or off (0/false/no/off); otherwise the
price_catalog_auto_refresh config (unset defaults on outside offline/CI/test
environments and without an explicit catalog path) decides. Refresh is
attempted only when the crewforeman private cache is missing or older than
min(ttl, 24h), even if the MiMo local cache is fresh. Refresh fetches
the fixed https://models.dev/api.json URL without credentials and without
following redirects, validates the payload, then atomically writes it to the
crewforeman private cache. Network and local bodies are bounded to 16MiB.
Attempts are throttled to one per 300 seconds per
destination. All public entry points never raise.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, Optional

__all__ = ["PriceCatalog", "load_catalog", "catalog_row"]

_CATALOG_URL = "https://models.dev/api.json"
_MAX_BYTES = 16 * 1024 * 1024
_MAX_LOCAL_BYTES = _MAX_BYTES
_MAX_REFRESH_BYTES = _MAX_BYTES
_REFRESH_INTERVAL_SECONDS = 24 * 3600
_REFRESH_TIMEOUT = 5
_DEFAULT_TTL_SECONDS = 2592000
_REFRESH_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_REFRESH_DISABLED_ENV_VALUES = frozenset({"0", "false", "no", "off"})
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on", "y"})
_REFRESH_THROTTLE_SECONDS = 300.0
_LAST_REFRESH_ATTEMPT: Dict[str, float] = {}
# Parsed-catalog cache keyed by (abspath, mtime_ns, size); unchanged files
# are not re-read or re-parsed, any signature change reloads immediately.
_PARSE_CACHE: Dict[Any, Dict[str, Any]] = {}
_PARSE_CACHE_MAX_ENTRIES = 16
_MISSING = object()

_VENDOR_BY_PROVIDER = {
    "deepseek-official": "deepseek",
    "dsh": "deepseek",
    "deepseek": "deepseek",
    "muse": "meta",
    "meta": "meta",
    "mimo": "xiaomi",
    "xiaomi": "xiaomi",
    "openai": "openai",
}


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


def _is_enabled(cfg: Any) -> bool:
    value = _cfg_get(cfg, "price_catalog_enabled", True)
    if value is False:
        return False
    if type(value) is int and value == 0:
        return False
    if isinstance(value, str) and value.strip().lower() in ("0", "false", "no", "off"):
        return False
    return True


def _reject_constant(name: str) -> Any:
    raise ValueError("non-finite JSON constant: %s" % name)


def _valid_rate(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _validate_cost(cost: Any) -> Optional[Dict[str, float]]:
    if not isinstance(cost, dict):
        return None
    row: Dict[str, float] = {}
    for field in ("input", "cache_read", "output"):
        if field not in cost:
            return None
        rate = _valid_rate(cost.get(field))
        if rate is None:
            return None
        row[field] = rate
    if "reasoning" in cost and cost.get("reasoning") is not None:
        reasoning = _valid_rate(cost.get("reasoning"))
        if reasoning is None:
            return None
        row["reasoning"] = reasoning
    return row


def _parse_catalog(data: Any):
    """Return (mapped_rows, priced_count) or raise ValueError if not a dict."""
    if not isinstance(data, dict):
        raise ValueError("catalog top level is not an object")
    mapped: Dict[str, Dict[str, Dict[str, float]]] = {}
    priced = 0
    for vendor, entry in data.items():
        if not isinstance(vendor, str) or not isinstance(entry, dict):
            continue
        models = entry.get("models")
        if not isinstance(models, dict):
            continue
        for model_id, model_entry in models.items():
            if not isinstance(model_id, str) or not model_id:
                continue
            if not isinstance(model_entry, dict):
                continue
            row = _validate_cost(model_entry.get("cost"))
            if row is None:
                continue
            priced += 1
            if vendor in _VENDOR_BY_PROVIDER.values():
                mapped.setdefault(vendor, {})[model_id] = row
    return mapped, priced


def _payload_has_provider_models(data: Any) -> bool:
    if not isinstance(data, dict) or not data:
        return False
    for entry in data.values():
        if isinstance(entry, dict) and isinstance(entry.get("models"), dict) and entry.get("models"):
            return True
    return False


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


def _crewforeman_cache_path(cfg: Any) -> Optional[str]:
    base = _state_dir(cfg)
    if not base:
        return None
    return os.path.join(base, "price-catalog", "models.json")


def _mimocode_cache_path() -> str:
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    if xdg and xdg.strip():
        return os.path.join(xdg.strip(), "mimocode", "models.json")
    return os.path.join(os.path.expanduser("~"), ".cache", "mimocode", "models.json")


def _explicit_path(cfg: Any) -> Optional[str]:
    value = _cfg_get(cfg, "price_catalog_path", None)
    if value is not None:
        try:
            text = os.fspath(value)
        except Exception:
            text = None
        if isinstance(text, bytes):
            text = os.fsdecode(text)
        if text is not None and str(text).strip():
            return str(text).strip()
    env = os.environ.get("CREWFOREMAN_PRICE_CATALOG_PATH", "")
    if env and env.strip():
        return env.strip()
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        raise ValueError("redirect rejected")


def _default_opener(request, timeout=None):
    opener = urllib.request.build_opener(_NoRedirectHandler())
    return opener.open(request, timeout=_REFRESH_TIMEOUT if timeout is None else timeout)


def _call_opener(opener, url):
    if opener is None:
        request = urllib.request.Request(
            url, headers={"Accept": "application/json", "User-Agent": "crewforeman-price-catalog"}
        )
        return _default_opener(request, timeout=_REFRESH_TIMEOUT)
    # Support urlopen-style opener(request, timeout=...) and simple
    # opener(url, timeout=...) fakes, decided by signature inspection.
    # Exactly one call is made: a TypeError raised *inside* the opener
    # must not trigger a second, differently-shaped attempt.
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
            return opener(url, timeout=_REFRESH_TIMEOUT)
        return opener(url)
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "crewforeman-price-catalog"}
    )
    if accepts_timeout:
        return opener(request, timeout=_REFRESH_TIMEOUT)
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
    limit = _MAX_BYTES
    chunks = []
    total = 0
    while total <= limit:
        size = min(1024 * 1024, limit + 1 - total)
        chunk = resp.read(size)
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        if not isinstance(chunk, (bytes, bytearray)):
            raise ValueError("response body is not bytes")
        if not chunk:
            break
        chunks.append(bytes(chunk))
        total += len(chunk)
    return b"".join(chunks)[: limit + 1]


def _refresh_enabled() -> bool:
    value = os.environ.get("CREWFOREMAN_PRICE_CATALOG_REFRESH", "")
    return bool(value) and value.strip().lower() in _REFRESH_ENV_VALUES


def _offline_or_test_env() -> bool:
    offline = os.environ.get("CREWFOREMAN_OFFLINE", "")
    if isinstance(offline, str) and offline.strip().lower() in _TRUTHY_ENV_VALUES:
        return True
    ci = os.environ.get("CI", "")
    if isinstance(ci, str) and ci.strip() and ci.strip().lower() not in _REFRESH_DISABLED_ENV_VALUES:
        return True
    return "PYTEST_CURRENT_TEST" in os.environ


def _auto_refresh_setting(cfg: Any) -> Optional[bool]:
    """True/False from price_catalog_auto_refresh; None when unset/unknown."""
    value = _cfg_get(cfg, "price_catalog_auto_refresh", None)
    if value is None:
        return None
    if value is True:
        return True
    if value is False:
        return False
    if type(value) is int:
        return value != 0
    if isinstance(value, float):
        return value != 0.0 if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip().lower()
        if not text:
            return None
        if text in _REFRESH_DISABLED_ENV_VALUES:
            return False
        if text in _TRUTHY_ENV_VALUES:
            return True
    return None


def _refresh_allowed(cfg: Any) -> bool:
    try:
        # Hard gates first: never refresh in tests/CI/offline and never
        # refresh when an explicit local catalog path is pinned. Neither
        # the legacy env force nor cfg True may override these.
        if _offline_or_test_env():
            return False
        if _explicit_path(cfg):
            return False
        env_value = os.environ.get("CREWFOREMAN_PRICE_CATALOG_REFRESH", "")
        env_text = env_value.strip().lower() if isinstance(env_value, str) else ""
        if env_text in _REFRESH_DISABLED_ENV_VALUES:
            return False
        if env_text in _REFRESH_ENV_VALUES:
            return True
        setting = _auto_refresh_setting(cfg)
        if setting is False:
            return False
        return True
    except Exception:
        return False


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


def _attempt_refresh(cfg: Any, opener: Optional[Callable[..., Any]]) -> bool:
    try:
        dest = _crewforeman_cache_path(cfg)
        if not dest:
            return False
        body = _read_response(_call_opener(opener, _CATALOG_URL))
        if len(body) > _MAX_BYTES:
            return False
        data = json.loads(body, parse_constant=_reject_constant)
        if not _payload_has_provider_models(data):
            return False
        _atomic_write(dest, body)
        return True
    except Exception:
        return False


def _refresh_stamp_path(cfg: Any) -> Optional[str]:
    base = _state_dir(cfg)
    if not base:
        return None
    return os.path.join(base, "price-catalog", "refresh.attempt")


def _refresh_throttled(dest: str, stamp_path: Optional[str]) -> bool:
    try:
        now_real = time.time()
        last = _LAST_REFRESH_ATTEMPT.get(dest)
        if last is not None and now_real - last < _REFRESH_THROTTLE_SECONDS:
            return True
        if stamp_path:
            try:
                mtime = os.path.getmtime(stamp_path)
            except Exception:
                mtime = None
            if mtime is not None and now_real - mtime < _REFRESH_THROTTLE_SECONDS:
                _LAST_REFRESH_ATTEMPT[dest] = mtime
                return True
    except Exception:
        pass
    return False


def _record_refresh_attempt(dest: str, stamp_path: Optional[str]) -> None:
    try:
        _LAST_REFRESH_ATTEMPT[dest] = time.time()
    except Exception:
        pass
    if not stamp_path:
        return
    try:
        directory = os.path.dirname(stamp_path) or "."
        os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except Exception:
            pass
        with open(stamp_path, "w", encoding="utf-8") as handle:
            handle.write(str(time.time()))
        try:
            os.chmod(stamp_path, 0o600)
        except Exception:
            pass
    except Exception:
        pass


def _maybe_attempt_refresh(cfg: Any, opener: Optional[Callable[..., Any]]) -> None:
    try:
        dest = _crewforeman_cache_path(cfg)
        if not dest:
            return
        stamp_path = _refresh_stamp_path(cfg)
        if _refresh_throttled(dest, stamp_path):
            return
        _record_refresh_attempt(dest, stamp_path)
        _attempt_refresh(cfg, opener)
    except Exception:
        pass


def _private_cache_needs_refresh(private_path, ttl: float, now: Any) -> bool:
    try:
        if not private_path:
            return False
        try:
            mtime = os.path.getmtime(private_path)
        except FileNotFoundError:
            return True
        except OSError:
            try:
                if not os.path.exists(private_path):
                    return True
            except Exception:
                return False
            return False
        interval = min(float(ttl), float(_REFRESH_INTERVAL_SECONDS))
        return _now_seconds(now) - mtime > interval
    except Exception:
        return False


def _needs_refresh(candidate_paths, ttl: float, now: Any) -> bool:
    try:
        newest = None
        for path in candidate_paths:
            try:
                mtime = os.path.getmtime(path)
            except Exception:
                continue
            if newest is None or mtime > newest:
                newest = mtime
        if newest is None:
            return True
        return _now_seconds(now) - newest > ttl
    except Exception:
        return False


class PriceCatalog:
    """Parsed price catalog. Rows are served only when state == 'fresh'."""

    def __init__(self, state="missing", source="none", path=None, rows=None,
                 age_seconds=None, ttl_seconds=_DEFAULT_TTL_SECONDS, priced_models=0):
        self.state = state
        self.source = source
        self.path = path
        self._rows = rows or {}
        self._age_seconds = age_seconds
        self._ttl_seconds = float(ttl_seconds)
        self._priced_models = int(priced_models)

    def lookup(self, provider, model):
        try:
            if self.state != "fresh":
                return None
            if not isinstance(provider, str) or not isinstance(model, str):
                return None
            if provider == "codex":
                return None
            vendor = _VENDOR_BY_PROVIDER.get(provider)
            if vendor is None:
                return None
            model_id = model
            if "/" in model:
                prefix, bare = model.split("/", 1)
                if prefix != vendor or not bare:
                    return None
                model_id = bare
            row = self._rows.get(vendor, {}).get(model_id)
            if row is None:
                return None
            return dict(row)
        except Exception:
            return None

    def status_for(self, provider, model):
        row = self.lookup(provider, model)
        return {
            "known": row is not None,
            "source": self.source,
            "fresh": self.state == "fresh",
            "state": self.state,
            "rate": row,
        }

    def info(self):
        return {
            "state": self.state,
            "source": self.source,
            "path": self.path,
            "age_seconds": self._age_seconds,
            "ttl_seconds": self._ttl_seconds,
            "priced_models": self._priced_models,
        }


def _now_seconds(now: Any) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        return now.timestamp()
    return float(now)


def _empty(state, source, path, age, ttl):
    return PriceCatalog(state=state, source=source, path=path, rows={},
                        age_seconds=age, ttl_seconds=ttl, priced_models=0)


def _copy_rows(rows):
    try:
        return {vendor: {model: dict(row) for model, row in models.items()}
                for vendor, models in rows.items()}
    except Exception:
        return {}


def _file_signature(path):
    """Return ((abspath, mtime_ns, size), mtime_seconds) or None."""
    try:
        st = os.stat(path)
        return ((os.path.abspath(path), int(st.st_mtime_ns), int(st.st_size)),
                float(st.st_mtime))
    except Exception:
        return None


def _reset_catalog_cache():
    """Clear the in-memory parse cache and refresh throttle (tests)."""
    try:
        _PARSE_CACHE.clear()
    except Exception:
        pass
    try:
        _LAST_REFRESH_ATTEMPT.clear()
    except Exception:
        pass


reset_cache = _reset_catalog_cache


def _remember_parse(key, entry):
    try:
        _PARSE_CACHE[key] = entry
        while len(_PARSE_CACHE) > _PARSE_CACHE_MAX_ENTRIES:
            _PARSE_CACHE.pop(next(iter(_PARSE_CACHE)))
    except Exception:
        pass


def load_catalog(cfg=None, now=None, opener=None):
    ttl = _coerce_ttl(_cfg_get(cfg, "price_catalog_ttl_seconds", _DEFAULT_TTL_SECONDS))
    try:
        if not _is_enabled(cfg):
            return _empty("disabled", "none", None, None, ttl)
        explicit = _explicit_path(cfg)
        candidates = []
        if explicit:
            candidates.append((explicit, "models-dev-local"))
        else:
            cache = _crewforeman_cache_path(cfg)
            if cache:
                candidates.append((cache, "models-dev-cache"))
            candidates.append((_mimocode_cache_path(), "models-dev-local"))
        # Refresh before reading candidates, uniformly for legacy env-force
        # and auto refresh (both still gated by _refresh_allowed: tests/CI/
        # offline and explicit paths never refresh, and env-on overrides
        # cfg auto_refresh=False). Attempt only when the crewforeman
        # private cache is missing or older than min(ttl, 24h), even if the
        # MiMo local cache is fresh. Throttled to one attempt per 300s.
        try:
            if _refresh_allowed(cfg):
                private_path = _crewforeman_cache_path(cfg)
                if private_path and _private_cache_needs_refresh(private_path, ttl, now):
                    _maybe_attempt_refresh(cfg, opener)
        except Exception:
            pass
        chosen = None
        source = "none"
        if explicit:
            for path, origin in candidates:
                try:
                    if os.path.exists(path):
                        chosen, source = path, origin
                        break
                except Exception:
                    continue
        else:
            best_mtime = None
            for path, origin in candidates:
                try:
                    if not os.path.exists(path):
                        continue
                    try:
                        mtime = os.path.getmtime(path)
                    except Exception:
                        mtime = float("-inf")
                except Exception:
                    continue
                if best_mtime is None or mtime > best_mtime:
                    best_mtime = mtime
                    chosen, source = path, origin
        if chosen is None:
            return _empty("missing", "none", None, None, ttl)
        sig_info = _file_signature(chosen)
        if sig_info is None:
            return _empty("corrupt", source, chosen, None, ttl)
        signature, mtime = sig_info
        try:
            age = _now_seconds(now) - mtime
            if age < 0:
                age = 0.0
        except Exception:
            return _empty("corrupt", source, chosen, None, ttl)
        try:
            entry = _PARSE_CACHE.get(signature)
        except Exception:
            entry = None
        if isinstance(entry, dict):
            if entry.get("corrupt"):
                return _empty("corrupt", source, chosen, age, ttl)
            try:
                priced_cached = int(entry.get("priced", 0))
            except Exception:
                priced_cached = 0
            if age > ttl:
                return PriceCatalog(state="stale", source=source, path=chosen,
                                    rows={}, age_seconds=age, ttl_seconds=ttl,
                                    priced_models=priced_cached)
            return PriceCatalog(state="fresh", source=source, path=chosen,
                                rows=_copy_rows(entry.get("rows") or {}),
                                age_seconds=age, ttl_seconds=ttl,
                                priced_models=priced_cached)
        if signature[2] > _MAX_LOCAL_BYTES:
            _remember_parse(signature, {"rows": {}, "priced": 0, "corrupt": True,
                                        "source": source, "path": chosen,
                                        "mtime": mtime})
            return _empty("corrupt", source, chosen, age, ttl)
        try:
            with open(chosen, "rb") as handle:
                raw = handle.read(_MAX_LOCAL_BYTES + 1)
            if len(raw) > _MAX_LOCAL_BYTES:
                raise ValueError("catalog oversize")
            data = json.loads(raw, parse_constant=_reject_constant)
            rows, priced = _parse_catalog(data)
        except Exception:
            _remember_parse(signature, {"rows": {}, "priced": 0, "corrupt": True,
                                        "source": source, "path": chosen,
                                        "mtime": mtime})
            return _empty("corrupt", source, chosen, age, ttl)
        current = _file_signature(chosen)
        if current is not None and current[0] == signature:
            _remember_parse(signature,
                            {"rows": _copy_rows(rows), "priced": priced,
                             "corrupt": False, "source": source,
                             "path": chosen, "mtime": mtime})
        if age > ttl:
            return PriceCatalog(state="stale", source=source, path=chosen, rows={},
                                age_seconds=age, ttl_seconds=ttl, priced_models=priced)
        return PriceCatalog(state="fresh", source=source, path=chosen, rows=rows,
                            age_seconds=age, ttl_seconds=ttl, priced_models=priced)
    except Exception:
        try:
            return _empty("missing", "none", None, None, ttl)
        except Exception:
            return PriceCatalog()


def catalog_row(cfg, provider, model, now=None, opener=None):
    try:
        return load_catalog(cfg=cfg, now=now, opener=opener).lookup(provider, model)
    except Exception:
        return None
