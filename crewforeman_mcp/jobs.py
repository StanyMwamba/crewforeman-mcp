"""Detached background jobs and their status files.

A tool call writes a job spec, starts a worker in a new session so it survives
the MCP client reconnecting, waits up to
``wait_seconds``, and otherwise returns a run id for ``deepseek_job_status``.
"""

import datetime as dt
import inspect
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import events as events_mod
from . import admission as admission_mod
from . import platforms, providers, safety, tasks, work
from .api import redact_data, redact_secrets
from .config import ENTRY_SCRIPT, load_config

_status_path = None
_work_ctx = None
_native_children = None
_admission_store = None
_admission_work_id = None
_admission_token = None
_admission_last_hb = 0.0
_admission_released = False
_admission_controllers = {}
_admission_controllers_lock = threading.Lock()


def _admission_state_dir(cfg):
    state_dir = _cfg_get(cfg, "state_dir")
    if state_dir is None:
        return os.path.join(os.getcwd(), "state")
    return str(state_dir)


def _admission_store_for(cfg):
    root = os.path.join(_admission_state_dir(cfg), "queue")
    return admission_mod.AdmissionStore(
        root,
        heartbeat_seconds=float(_cfg_get(cfg, "admission_heartbeat_seconds", 30.0) or 30.0),
        lease_seconds=float(_cfg_get(cfg, "admission_lease_seconds", 90.0) or 90.0),
        dependency_probe=admission_mod._status_probe(cfg))


def _admission_controller(cfg):
    """One controller (and therefore one dispatcher) per state directory."""
    root = _admission_state_dir(cfg)
    with _admission_controllers_lock:
        controller = _admission_controllers.get(root)
        if controller is None:
            controller = admission_mod.AdmissionController(
                cfg, store=_admission_store_for(cfg),
                idle_probe=admission_mod._idle_probe(cfg),
                event_sink=_admission_event_sink(cfg),
                fail_sink=_admission_fail_sink(cfg))

            def _review_probe(record, _cfg=cfg, _controller=controller):
                """True only for a live lease whose run is in the review phase."""
                try:
                    work_id = record.get("work_id")
                    lease = _controller.store._load_lease(work_id)
                    if not lease or not _controller.store._lease_live(lease):
                        return False
                    run_id = (record.get("run_id")
                              or record.get("canonical_run_id"))
                    if not run_id:
                        return False
                    in_flight = _review_gate_state(_cfg, run_id)[0]
                    return bool(in_flight)
                except Exception:
                    return False

            controller.review_probe = _review_probe
            _admission_controllers[root] = controller
        return controller


def _admission_note_status(status):
    global _admission_last_hb, _admission_released
    if _admission_store is None or not _admission_work_id or _admission_released:
        return
    try:
        if status in ("done", "error", "cancelled"):
            _admission_store.release(_admission_work_id, status=status,
                                     token=_admission_token)
            _admission_released = True
        elif status in (None, "running") and _admission_token is not None:
            interval = max(1.0, float(_admission_store.heartbeat_seconds) / 2.0)
            if time.monotonic() - _admission_last_hb >= interval:
                if _admission_store.heartbeat(_admission_work_id, _admission_token, pid=os.getpid()):
                    _admission_last_hb = time.monotonic()
    except Exception:
        pass
_listeners = {}
_listener_lock = threading.Lock()


def _cfg_get(cfg, name, default=None):
    """Read a config key from Config, a dict or a SimpleNamespace test stub."""
    try:
        return cfg.get(name, default)
    except AttributeError:
        return getattr(cfg, name, default)


def _arg_or_cfg(args, cfg, name, default=None):
    """Per-job tool argument wins over config, then the default."""
    if isinstance(args, dict) and args.get(name) is not None:
        return args[name]
    return _cfg_get(cfg, name, default)


def _as_bool(value, default=True):
    if value is None:
        return bool(default)
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off", "none")
    return bool(value)


def _as_float(value, default):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _work_store(cfg):
    """Return the P1-1 work store rooted at ``<state_dir>/work``."""
    stale = _cfg_get(cfg, "work_stale_seconds")
    return work.WorkStore(
        Path(cfg.state_dir) / "work",
        heartbeat_seconds=float(_cfg_get(cfg, "work_heartbeat_seconds") or 30.0),
        stale_after=(float(stale) if stale is not None else None),
    )


def _event_log(work_id, cfg):
    if not work_id or not work.valid_work_id(str(work_id)):
        return None
    return events_mod.EventLog(Path(cfg.state_dir) / "work" / str(work_id))


def _event(work_id, cfg, event_type, payload=None):
    """Append a journal event; journal problems never break a job."""
    log_obj = _event_log(work_id, cfg)
    if log_obj is None:
        return None
    try:
        return log_obj.append(event_type, payload or {})
    except Exception:
        return None


def _admission_event_sink(cfg):
    """Mirror admission events into the P1 work journal when an id is valid."""
    def sink(event_type, payload=None):
        data = dict(payload or {})
        run_id = data.get("run_id") or data.get("work_id")
        work_id = None
        if run_id:
            try:
                status = json.loads((Path(cfg.jobs_dir) /
                                     (str(run_id) + ".status.json"))
                                    .read_text(encoding="utf-8"))
                work_id = status.get("work_id")
            except Exception:
                work_id = None
        work_id = work_id or data.get("work_id") or run_id
        if work_id:
            _event(str(work_id), cfg, event_type, data)
    return sink


def _admission_fail_sink(cfg):
    """Write a terminal error for a queued job whose dependency failed."""
    def sink(record, message):
        run_id = record.get("run_id") or record.get("work_id")
        if not run_id:
            return
        status_path = Path(cfg.jobs_dir) / (str(run_id) + ".status.json")
        if status_path.exists():
            write_status(status_path, status="error", progress="failed",
                         error=str(message), waiting_on=None,
                         dependency_status="error")
        work_id = record.get("work_id")
        if work_id:
            _event(str(work_id), cfg, "failed", {
                "run_id": run_id, "error": str(message),
                "phase": "admission_dependency"})
    return sink


def _result(work_id, cfg, text, status, run_id=None):
    log_obj = _event_log(work_id, cfg)
    if log_obj is None:
        return None
    try:
        return log_obj.write_result(text, status=status, run_id=run_id)
    except Exception:
        return None


def _finish_work(work_id, cfg, status, run_id=None):
    if not work_id:
        return None
    try:
        return _work_store(cfg).finish(work_id, status, run_id=run_id)
    except Exception:
        return None


def _has_terminal(work_id, cfg):
    log_obj = _event_log(work_id, cfg)
    if log_obj is None:
        return False
    try:
        return events_mod.terminal_after_latest_admission(
            log_obj.read_since(0)) is not None
    except Exception:
        return False


def _canonical_run_id(work_id, cfg):
    if not work_id:
        return None
    try:
        return _work_store(cfg).load(work_id).get("canonical_run_id")
    except Exception:
        return None


def _read_status(jobs_dir, run_id):
    try:
        state = json.loads((Path(jobs_dir) / (run_id + ".status.json")).read_text(
            encoding="utf-8"))
    except Exception:
        return {}
    return state if isinstance(state, dict) else {}


def job_process_active(state, run_id, cfg):
    """Check the detached job worker and registered vendor processes."""
    pid = state.get("pid")
    # Inline handlers may record this server's PID, with no detached worker.
    if pid and str(pid) != str(os.getpid()) and _pid_alive(pid):
        started = state.get("job_start_time")
        current = platforms.proc_start_time(pid) if started else None
        if current is None or str(current) == str(started):
            return True
    entries = _vendor_proc_entries(state)
    entries += _vendor_proc_entries({
        "vendor_pids": _run_record_vendor_entries(run_id, cfg),
    })
    return any(_verify_vendor_entry(entry, run_id)[0] for entry in entries)


def assert_resume_inactive(cfg, run_id):
    """A saved pause or result does not grant permission to overlap a worker."""
    run_id = str(run_id).strip()
    if not _valid_run_id(run_id):
        raise RuntimeError("Invalid job id: %r" % run_id)
    state = _read_status(cfg.jobs_dir, run_id)
    if job_process_active(state, run_id, cfg):
        raise RuntimeError("Cannot resume job %s while its original worker "
                           "or vendor process is still running." % run_id)


def observe_job_state(state, run_id, cfg):
    """Defer completion and reviewer attention until the processes exit."""
    if (state.get("status") in ("done", "needs_input")
            or state.get("progress") == "needs_input"):
        if job_process_active(state, run_id, cfg):
            return dict(state, status="running", progress="finishing",
                        result=None, question=None, outcome_pending_exit=True)
    return state


def _heartbeat():
    """Refresh the current worker's work lease (throttled by WorkStore)."""
    if not _work_ctx:
        return
    work_id, cfg, run_id = _work_ctx
    try:
        _work_store(cfg).heartbeat(work_id, run_id=run_id, pid=os.getpid())
    except Exception:
        pass


def add_listener(run_id, callback):
    """Register a progress callback for one running job (best-effort)."""
    if not run_id or callback is None:
        return
    with _listener_lock:
        _listeners.setdefault(str(run_id), []).append(callback)


def remove_listener(run_id, callback=None):
    with _listener_lock:
        if callback is None:
            _listeners.pop(str(run_id), None)
            return
        callbacks = _listeners.get(str(run_id)) or []
        _listeners[str(run_id)] = [item for item in callbacks if item is not callback]
        if not _listeners[str(run_id)]:
            _listeners.pop(str(run_id), None)


def _notify(run_id, state):
    with _listener_lock:
        callbacks = list(_listeners.get(str(run_id)) or [])
    for callback in callbacks:
        try:
            callback(dict(state))
        except Exception:
            pass


def _cancel_intent_present(status_path):
    """True when a cancel intent marker is visible on *status_path*.

    Best-effort and never raises: a missing or unreadable file simply
    reports no intent.
    """
    try:
        data = json.loads(Path(status_path).read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    try:
        if data.get("cancel_requested") or data.get("cancel_reason"):
            return True
        if data.get("progress") in ("cancelling", "cancelled"):
            return True
        if data.get("status") == "cancelled":
            return True
    except Exception:
        return False
    return False


def set_child_pid(pid):
    """Record the currently running Harness child so cancel can stop it.

    Identity (start time + process group) is captured alongside the pid
    while the child is provably alive, so a later cancel verifies it is
    still the same process instead of trusting a possibly reused pid.
    On hosts without a start-time marker the fields stay ``None`` and
    cancel falls back to the documented pid-only path.
    """
    try:
        pid = int(pid)
    except Exception:
        return
    if not pid or pid <= 0:
        return
    if _status_path:
        # A cancel racing this registration wins: once the intent marker
        # is visible, do not (re-)register -- cancel already passed or is
        # signalling from a snapshot that excludes this pid.
        try:
            if _cancel_intent_present(_status_path):
                return
        except Exception:
            pass
        fields = {"child_pid": pid}
        try:
            fields["child_start_time"] = platforms.proc_start_time(pid)
        except Exception:
            fields["child_start_time"] = None
        try:
            fields["child_pgid"] = int(os.getpgid(pid))
        except Exception:
            fields["child_pgid"] = None
        try:
            write_status(_status_path, **fields)
        except Exception:
            try:
                write_status(_status_path, child_pid=pid)
            except Exception:
                pass


def register_child_process(proc):
    if _native_children is not None:
        _native_children[:] = [child for child in _native_children
                               if child.poll() is None]
        _native_children.append(proc)
    set_child_pid(proc.pid)


def log(message):
    print("[deepseek-mcp] %s" % message, file=sys.stderr, flush=True)


def write_status(path, **fields):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(path.parent), 0o700)
    except OSError:
        pass
    try:
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        current = {}
    current.update(fields)
    current["updated"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(redact_data(current), ensure_ascii=False,
                                    indent=2))
        os.replace(tmp, str(path))
        try:
            os.chmod(str(path), 0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _notify(path.name.split(".", 1)[0], current)
    _admission_note_status(fields.get("status"))


def progress(text):
    if _status_path:
        write_status(_status_path, status="running", progress=text)
        _heartbeat()


def keep_awake():
    """macOS: stop idle/system sleep while this worker is alive."""
    if sys.platform != "darwin" or os.environ.get("DEEPSEEK_NO_CAFFEINATE"):
        return
    try:
        proc = subprocess.Popen(
            ["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        # caffeinate is intentionally detached and exits when this worker
        # exits; do not wait for it.  Mark the Popen handle as reaped so
        # CPython's __del__ does not emit "subprocess N is still running"
        # ResourceWarnings when the handle is collected (same pattern as
        # restart_helper.spawn_restart_helper).
        try:
            proc.returncode = 0
        except Exception:
            pass
    except Exception:
        pass


def _worker_env(cfg, tool=None):
    """Environment for a detached worker: only the keys it can use.

    Keyless by default: CLI builders use native auth. Explicit env auth
    is preserved: only api_key_env/apiKeyEnv names from entries
    explicitly configured in cfg["providers"] are kept, and those keys
    are resolved from the credentials file by the worker (via the
    CREWFOREMAN_CREDENTIALS_FILE pointer set below), never hardcoded
    here. The implicit builtin deepseek/DEEPSEEK_API_KEY provider that
    providers.load_providers always adds is not forwarded, so with no
    explicit providers keep is empty and DEEPSEEK_API_KEY is scrubbed
    for ordinary (e.g. harness_deepseek) jobs.

    Legacy explicit auth is restored optionally for the direct-API
    tools only: when ``tool`` is ask_deepseek/consult_deepseek and the
    parent env explicitly has DEEPSEEK_API_KEY, it is passed through to
    the detached worker.  When absent, nothing is added and the worker
    relies on the CREWFOREMAN_CREDENTIALS_FILE pointer set below.
    ``tool`` is optional so existing ``_worker_env(cfg)`` callers and
    test doubles keep working unchanged.
    Non-dsh jobs get no DeepSeek fallback key. The base URL is operator
    config, not a secret.
    """
    keep = []
    try:
        listed = cfg.get("providers")
    except Exception:
        try:
            listed = getattr(cfg, "providers", None)
        except Exception:
            listed = None
    if isinstance(listed, (list, tuple)):
        for entry in listed:
            if isinstance(entry, dict):
                for key in ("api_key_env", "apiKeyEnv"):
                    name = entry.get(key)
                    if isinstance(name, str):
                        name = name.strip()
                        if name and name not in keep:
                            keep.append(name)
    # Direct-API tools only: pass an explicitly present parent key through.
    # Absent key -> keep stays without DEEPSEEK_API_KEY and the worker falls
    # back to the credentials-file pointer set below.
    if str(tool or "").strip() in ("ask_deepseek", "consult_deepseek"):
        if "DEEPSEEK_API_KEY" in os.environ and "DEEPSEEK_API_KEY" not in keep:
            keep.append("DEEPSEEK_API_KEY")
    # The state-root aliases are path configuration, not secrets: keep them
    # in the scrubbed env so a child can never lose the parent's state root
    # to a scrubber rule change.
    env = safety.scrubbed_env(
        keep=tuple(keep),
        extra_keep=("CREWFOREMAN_STATE_DIR", "DSH_STATE_DIR",
                    "DEEPSEEK_MCP_STATE_DIR", "DEEPSEEK_MCP_LOG_DIR",
                    "DEEPSEEK_MCP_JOBS_DIR"))
    try:
        # The credentials path is configuration, not a secret: a detached
        # worker must resolve provider keys from the same file as the parent
        # even when the path came from CREWFOREMAN_CREDENTIALS_FILE (which the
        # scrubber drops because its name contains "CREDENTIAL").
        from . import credentials as credentials_mod
        env["CREWFOREMAN_CREDENTIALS_FILE"] = credentials_mod.credentials_path(cfg)
    except Exception:
        pass
    try:
        # Same for the config pointer (the scrubber always drops
        # DEEPSEEK_MCP_CONFIG): a job child without a spec-level config_path
        # reloads config through it, and without this it would resolve the
        # operator's default config and fall back to the home state root.  A
        # spec-level config_path still wins over the env default.
        config_path = cfg.get("_config_path")
        if config_path:
            env["DEEPSEEK_MCP_CONFIG"] = str(config_path)
    except Exception:
        pass
    try:
        base_url = cfg.get("base_url")
        if base_url:
            env["DEEPSEEK_BASE_URL"] = str(base_url)
    except Exception:
        pass
    env.setdefault("NO_COLOR", "1")
    return env


def _signal_group(pid, sig, timeout=2.0, expected_pgid=None):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    if not platforms.pid_alive(pid):
        return False
    if os.name == "nt":
        # Windows has no killpg; taskkill /T /F ends the whole tree.
        result = platforms.terminate_tree(pid, timeout=timeout)
        return bool(result.get("terminated"))
    if expected_pgid is not None:
        # Identity check immediately before the signal: a reused pid in
        # a different process group must never take our group signal.
        # The VERIFIED expected group is then signalled (never a fresh
        # getpgid lookup, which a recycle could have changed in between).
        try:
            if int(os.getpgid(pid)) != int(expected_pgid):
                return False
        except (OSError, ValueError, TypeError):
            return False
        try:
            os.killpg(int(expected_pgid), sig)
            return True
        except (OSError, ValueError):
            return False
    try:
        os.killpg(os.getpgid(pid), sig)
        return True
    except (OSError, ValueError):
        try:
            os.kill(pid, sig)
            return True
        except (OSError, ValueError):
            return False


def _verify_vendor_entry(entry, run_id=None):
    """``(ok, pid, pgid)`` for one typed vendor proc entry.

    A live pid is verified only when its identity still matches the
    registration (start time when verifiable, else process group) AND
    the entry's job owns this cancellation.  Anything else -- dead pid,
    mismatched identity, foreign run id -- must not be signalled.
    Entries that never recorded any identity keep legacy best-effort
    behaviour (liveness only) so old status files still cancel.  A
    recorded start-time marker that is unreadable on this host falls
    back to the recorded process group when one was recorded and still
    matches (the group check carries marker-less hosts); with NO
    recorded group the entry fails closed and is refused.
    """
    try:
        pid = int((entry or {}).get("pid") if isinstance(entry, dict)
                  else entry)
    except (TypeError, ValueError):
        return False, 0, None
    if pid <= 0 or pid == os.getpid():
        return False, 0, None
    try:
        owner = str((entry or {}).get("run_id") or "") if isinstance(
            entry, dict) else ""
    except Exception:
        owner = ""
    if owner and run_id is not None and owner != str(run_id):
        return False, 0, None
    if not platforms.pid_alive(pid):
        return False, 0, None
    if not isinstance(entry, dict):
        return True, pid, None
    pgid = None
    try:
        raw_pgid = entry.get("pgid")
        pgid = None if raw_pgid is None else int(raw_pgid)
    except (TypeError, ValueError):
        pgid = None
    recorded = entry.get("start_time")
    if recorded:
        try:
            current = platforms.proc_start_time(pid)
        except Exception:
            current = None
        if current is None:
            # The marker is unreadable on this host.  When a process
            # group was recorded and still matches, the group check
            # decides (existing contract on marker-less hosts); with
            # NO recorded group there is nothing to fall back to, so
            # fail closed -- signalling a pid we cannot confirm is
            # the registered process risks killing an unrelated
            # recycled pid.
            if pgid is None:
                return False, 0, None
            try:
                if int(os.getpgid(pid)) != pgid:
                    return False, 0, None
            except (AttributeError, OSError, ValueError, TypeError):
                return False, 0, None
            return True, pid, pgid
        if str(current) != str(recorded):
            return False, 0, None
        return True, pid, pgid
    if pgid is not None:
        try:
            if int(os.getpgid(pid)) != pgid:
                return False, 0, None
        except (AttributeError, OSError, ValueError, TypeError):
            return False, 0, None
        return True, pid, pgid
    return True, pid, None


def _run_record_vendor_entries(run_id, cfg=None):
    """``vendor_pids`` entries from the run record (best-effort).

    Crosscheck fixes persist worker PIDs to the run record; detached
    cancel reads the job status file.  This merges the run-record side
    so one verified kill path covers both.  Never raises: a missing
    loader, run, or field yields ``[]``.
    """
    try:
        import importlib as _importlib
        try:
            _store = _importlib.import_module("crewforeman_mcp.store")
        except Exception:
            _store = _importlib.import_module("store")
        _find = getattr(_store, "find_run", None)
        if _find is None:
            return []
        try:
            _run, _, _ = _find(run_id, cfg)
        except TypeError:
            try:
                _run, _, _ = _find(run_id)
            except Exception:
                return []
        if not isinstance(_run, dict):
            return []
        raw = _run.get("vendor_pids")
        return list(raw) if isinstance(raw, (list, tuple)) else []
    except Exception:
        return []


def _vendor_proc_entries(state):
    """Typed vendor proc entries for one detached job's status.

    Entries are ``{pid, start_time, pgid, run_id, worker_key}`` dicts
    (written by the production registration at spawn); bare ints from
    older files still decode with no identity.  The legacy ``child_pid``
    is kept as a bare fallback entry.  Liveness/identity is decided per
    entry at signal time (see :func:`_verify_vendor_entry`); cancel
    rewrites the status file without the refused entries so a retry
    never re-signals an exited worker.  Never raises.
    """
    entries = []
    seen = set()
    try:
        raw = (state or {}).get("vendor_pids")
    except Exception:
        raw = None
    if isinstance(raw, (list, tuple)):
        for value in raw:
            try:
                pid = int(value.get("pid")) if isinstance(
                    value, dict) else int(value)
            except (TypeError, ValueError):
                continue
            if pid <= 0 or pid == os.getpid() or pid in seen:
                continue
            seen.add(pid)
            if isinstance(value, dict):
                entries.append({
                    "pid": pid,
                    "start_time": value.get("start_time"),
                    "pgid": value.get("pgid"),
                    "run_id": value.get("run_id"),
                    "worker_key": value.get("worker_key")})
            else:
                entries.append({"pid": pid, "start_time": None,
                                "pgid": None, "run_id": None,
                                "worker_key": None})
    try:
        legacy = int((state or {}).get("child_pid") or 0)
    except (TypeError, ValueError):
        legacy = 0
    if legacy > 0 and legacy != os.getpid() and legacy not in seen:
        # The legacy child entry carries the identity recorded at spawn
        # (set_child_pid) when present, so verification refuses a
        # reused pid even on this path; entries without recorded
        # identity keep the documented pid-only behaviour.
        try:
            legacy_start = (state or {}).get("child_start_time")
        except Exception:
            legacy_start = None
        try:
            legacy_pgid = (state or {}).get("child_pgid")
            legacy_pgid = (None if legacy_pgid is None
                           else int(legacy_pgid))
        except (TypeError, ValueError):
            legacy_pgid = None
        entries.append({"pid": legacy, "start_time": legacy_start,
                        "pgid": legacy_pgid, "run_id": None,
                        "worker_key": None})
    return entries


def _vendor_pids_from_state(state):
    """Vendor wrapper pids recorded for one detached job.

    The lead records every vendor pid it spawns under the status-file key
    ``vendor_pids`` (a list of ints); older status files only carry the
    single legacy ``child_pid``.  Returns the de-duplicated pid list
    (vendor pids first, legacy ``child_pid`` as fallback), skipping our own
    pid.  Never raises.
    """
    pids = []
    seen = set()
    try:
        raw = (state or {}).get("vendor_pids")
    except Exception:
        raw = None
    if isinstance(raw, (list, tuple)):
        for value in raw:
            try:
                pid = int(value)
            except (TypeError, ValueError):
                continue
            if pid > 0 and pid != os.getpid() and pid not in seen:
                seen.add(pid)
                pids.append(pid)
    try:
        legacy = int((state or {}).get("child_pid") or 0)
    except (TypeError, ValueError):
        legacy = 0
    if legacy > 0 and legacy != os.getpid() and legacy not in seen:
        pids.append(legacy)
    return pids


def _kill_vendor_trees(entries, run_id=None):
    """Tree-kill verified vendor processes (best-effort).

    Vendor workers (mimo/muse) start in their own sessions, so the job
    group signal cannot reach them.  Each entry is verified immediately
    before signalling (see :func:`_verify_vendor_entry`): dead pids,
    mismatched identities and foreign run ids are never signalled.
    Descendants are snapshotted BEFORE any signal -- but only for a
    verified-alive leader, so a dead/reused pid never yields an
    unrelated tree (a dead leader reparents its children and hides the
    ppid trail).  Windows uses taskkill /T /F; POSIX uses the
    SIGTERM-then-SIGKILL tree-kill with the pre-taken snapshot.  Never
    raises.  Returns the pids actually signalled.
    """
    signalled = []
    for entry in entries or []:
        try:
            ok, vpid, pgid = _verify_vendor_entry(entry, run_id=run_id)
        except Exception:
            continue
        if not ok:
            continue
        if os.name == "nt":
            try:
                platforms.terminate_tree(vpid, timeout=2.0)
                signalled.append(vpid)
            except Exception:
                pass
            continue
        doomed = []
        _doomed_markers = {}
        try:
            fn = getattr(platforms, "descendant_pids", None)
            if fn is not None:
                for _dp in (fn(vpid) or []):
                    if not _dp or _dp == os.getpid():
                        continue
                    doomed.append(_dp)
                    try:
                        _doomed_markers[_dp] = (
                            platforms.proc_start_time(_dp))
                    except Exception:
                        _doomed_markers[_dp] = None
        except Exception:
            doomed = []
            _doomed_markers = {}
        # Recheck each descendant immediately before the kill: a pid
        # whose marker changed (or turned unreadable) since the snapshot
        # is recycled and must refuse.  Descendants whose markers were
        # never readable derive from a verified-alive leader and are
        # signalled immediately -- the documented best-effort on hosts
        # with no start-time source, where refusing everything would
        # make tree-kill impossible.
        try:
            _fresh_doomed = []
            for _dp in doomed:
                try:
                    _m0 = _doomed_markers.get(_dp)
                    try:
                        _m1 = platforms.proc_start_time(_dp)
                    except Exception:
                        _m1 = None
                    if _m0 is None and _m1 is None:
                        _fresh_doomed.append(_dp)
                        continue
                    if _m1 is None or str(_m1) != str(_m0):
                        continue
                    _fresh_doomed.append(_dp)
                except Exception:
                    continue
            doomed = _fresh_doomed
        except Exception:
            pass
        try:
            platforms.kill_tree(vpid, grace=2.0, descendants=doomed)
            signalled.append(vpid)
        except Exception:
            pass
    return signalled


def _signal_pid_only(pid, sig):
    """Signal one exact pid, never its process group.  Never raises.

    The documented best-effort for legacy status entries that carry no
    recorded identity: liveness is checked immediately before the
    signal and only the single pid is touched, so a group signal can
    never fan out from an unverified entry.  Returns True when the
    signal was delivered.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    if not platforms.pid_alive(pid):
        return False
    if os.name == "nt":
        try:
            result = platforms.terminate_tree(pid, timeout=2.0)
            return bool(result.get("terminated"))
        except Exception:
            return False
    try:
        os.kill(pid, sig)
        return True
    except (OSError, ValueError):
        return False


def _typed_job_entries(state, run_id=None):
    """``(pid, pgid, typed)`` for the job pid and the legacy child pid.

    Entries with recorded identity (start time / process group) are
    verified immediately before signalling and refused on mismatch;
    entries without recorded identity are returned untyped so the
    caller uses the pid-only path.  Dead or unusable pids are dropped.
    Never raises.
    """
    targets = []
    seen = set()
    for pid_key, start_key, pgid_key in (
            ((state or {}).get("child_pid"), "child_start_time",
             "child_pgid"),
            ((state or {}).get("pid"), "job_start_time", "job_pgid")):
        try:
            pid = int(pid_key)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid == os.getpid() or pid in seen:
            continue
        seen.add(pid)
        try:
            start = (state or {}).get(start_key)
        except Exception:
            start = None
        try:
            raw_pgid = (state or {}).get(pgid_key)
            pgid = None if raw_pgid is None else int(raw_pgid)
        except (TypeError, ValueError):
            pgid = None
        typed = False
        if start or pgid is not None:
            try:
                ok, _vpid, _vpgid = _verify_vendor_entry(
                    {"pid": pid, "start_time": start, "pgid": pgid,
                     "run_id": run_id}, run_id=run_id)
            except Exception:
                ok = False
            if not ok:
                continue
            typed = True
        else:
            try:
                if not platforms.pid_alive(pid):
                    continue
            except Exception:
                continue
        targets.append((pid, pgid, typed))
    return targets


def cancel_job(run_id, cfg=None, reason="cancelled by client"):
    """Cancel one detached job and its Harness process group.

    Returns the final status dict. Cancellation is best-effort and idempotent:
    a terminal job is left alone, and a dead pid is recorded as cancelled.

    Vendor workers run in their own sessions (invisible to the job group
    signal), so every recorded ``vendor_pids`` entry — plus the legacy
    ``child_pid`` fallback — is tree-killed first (snapshot-then-signal),
    then the job group itself, then SIGKILL survivors.
    """
    cfg = cfg or load_config()
    run_id = str(run_id or "").strip()
    if not _valid_run_id(run_id):
        raise RuntimeError("Invalid job id: %r" % run_id)
    jobs_dir = Path(cfg.jobs_dir)
    status_path = jobs_dir / (run_id + ".status.json")
    try:
        state = json.loads(status_path.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    held_question = (state.get("status") == "done"
                     and state.get("progress") == "needs_input"
                     and state.get("work_id"))
    if state.get("status") in ("done", "error", "cancelled") and not held_question:
        return state
    pid = state.get("pid")
    child_pid = state.get("child_pid")
    # Persist the cancel intent BEFORE signalling anything: a worker
    # spawning (or re-registering) while cancel runs must observe the
    # intent instead of starting -- or re-adding -- a tree that cancel
    # already passed.  The final terminal write below replaces this.
    try:
        write_status(status_path, progress="cancelling",
                     cancel_requested=dt.datetime.now().astimezone().isoformat(
                         timespec="seconds"),
                     cancel_reason=reason)
    except Exception:
        pass
    # Re-read AFTER the intent write: a worker that registered between
    # the first read and the intent marker must still be seen below.
    # (A second re-read pass after the first kill round catches spawns
    # that registered while this cancel was signalling.)
    try:
        _fresh = json.loads(status_path.read_text(encoding="utf-8"))
        if isinstance(_fresh, dict):
            state = _fresh
    except Exception:
        pass
    pid = state.get("pid")
    child_pid = state.get("child_pid")
    # Snapshot the job tree BEFORE signalling anything: once a leader dies
    # its children reparent and the ppid trail is lost.  Vendor trees live
    # in their own sessions (mimo/muse workers call setsid): kill them
    # FIRST, snapshot-then-signal, before the job group signal reparents
    # anything.  Legacy files without vendor_pids still reach their single
    # child through the child_pid fallback.
    # Descendants are derived ONLY from a verified leader: an unverified
    # (stale or foreign) job pid must never yield an unrelated tree.  A
    # leader with no recorded identity keeps the legacy derivation; a
    # leader whose recorded identity fails verification yields nothing.
    # Each snapshot pid also records its start-time marker so the final
    # survivor kill can recheck identity instead of trusting the pid.
    _job_desc = []
    _job_desc_markers = {}
    try:
        _desc_fn = getattr(platforms, "descendant_pids", None)
        if pid and _desc_fn is not None:
            _leader = {"pid": pid, "run_id": run_id}
            try:
                if (child_pid is not None
                        and int(child_pid) == int(pid)):
                    _leader["start_time"] = state.get(
                        "child_start_time")
                    _leader["pgid"] = state.get("child_pgid")
                else:
                    _leader["start_time"] = state.get(
                        "pid_start_time")
                    _leader["pgid"] = state.get("pid_pgid")
            except Exception:
                pass
            _recorded = (_leader.get("start_time") is not None
                         or _leader.get("pgid") is not None)
            _lok = True
            if _recorded:
                try:
                    _lok, _, _ = _verify_vendor_entry(
                        _leader, run_id=run_id)
                except Exception:
                    _lok = False
            if _lok:
                for _dp in (_desc_fn(pid) or []):
                    if not _dp or _dp == os.getpid():
                        continue
                    _job_desc.append(_dp)
                    try:
                        _job_desc_markers[_dp] = (
                            platforms.proc_start_time(_dp))
                    except Exception:
                        _job_desc_markers[_dp] = None
    except Exception:
        _job_desc = []
        _job_desc_markers = {}
    # Typed vendor entries, verified at signal time: exited workers and
    # foreign/reused pids are refused and pruned from the status file so
    # a later retry never re-signals them.
    # Crosscheck fixes persist their PIDs to the run record while this
    # detached path reads the job status file: merge both sources so
    # every registered tree goes through this one verified kill path.
    try:
        _run_extra = _run_record_vendor_entries(run_id, cfg)
    except Exception:
        _run_extra = []
    if _run_extra:
        try:
            _base = state.get("vendor_pids")
            if not isinstance(_base, list):
                _base = []
                state["vendor_pids"] = _base
            _have = {(i.get("pid") if isinstance(i, dict) else i)
                     for i in _base}
            for _x in _run_extra:
                _xp = _x.get("pid") if isinstance(_x, dict) else _x
                if _xp not in _have:
                    _base.append(_x)
                    _have.add(_xp)
        except Exception:
            pass
    _vendor_entries = _vendor_proc_entries(state)
    _kill_vendor_trees(_vendor_entries, run_id=run_id)
    # Spawn race: a worker that registered after the snapshot above
    # (after the intent write, before observing it) would otherwise
    # escape.  Re-read the status file and kill newly appeared verified
    # entries until no new ones arrive (bounded; registration refuses
    # once the intent marker is visible, so racing spawns are finite).
    try:
        _seen_pids = {int(e.get("pid")) for e in _vendor_entries
                      if isinstance(e, dict) and e.get("pid")}
    except Exception:
        _seen_pids = set()
    for _pass in range(5):
        try:
            _re = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception:
            break
        if not isinstance(_re, dict):
            break
        _new = [e for e in _vendor_proc_entries(_re)
                if (e.get("pid") if isinstance(e, dict) else e)
                not in _seen_pids]
        if not _new:
            break
        for _e in _new:
            try:
                _seen_pids.add(int(_e.get("pid")))
            except Exception:
                pass
        _kill_vendor_trees(_new, run_id=run_id)
        _vendor_entries = list(_vendor_entries) + list(_new)
    try:
        kept = []
        for _entry in _vendor_entries:
            try:
                _ok, _pid, _pgid = _verify_vendor_entry(
                    _entry, run_id=run_id)
            except Exception:
                _ok = False
            if _ok and platforms.pid_alive(
                    _entry.get("pid") if isinstance(_entry, dict)
                    else _entry):
                kept.append(_entry)
        if len(kept) != len(_vendor_entries):
            write_status(status_path, vendor_pids=kept)
    except Exception:
        pass
    # The worker leads its own session; the Harness child has its own
    # group.  Every signal here is identity-gated: pids with recorded
    # identity (start time / process group / job ownership) are verified
    # immediately before signalling and refused on mismatch, so a bare
    # reused pid is never signalled.  Legacy entries without recorded
    # identity keep a pid-only signal (exact pid, never the group) as
    # documented best-effort.
    _job_targets = _typed_job_entries(state, run_id=run_id)

    def _r4a5_reverified(_pid, _pgid, _typed):
        """Re-verify one job target immediately before signalling it.

        Typed targets are checked against a FRESH status read (a pid may
        have been recycled since ``_typed_job_entries`` ran); failures
        are skipped, never downgraded to a pid-only signal.  Untyped
        legacy targets keep the documented liveness-only path.
        """
        if not _typed:
            return True
        try:
            _fresh = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception:
            # R4A5 wave-2 B3: a fresh read that fails (torn write,
            # permissions) refuses -- never verify against the stale
            # pre-kill snapshot.  Fail closed; the re-read loop retries.
            return False
        if not isinstance(_fresh, dict):
            return False
        _start = None
        try:
            if _fresh.get("child_pid") is not None and int(
                    _fresh.get("child_pid")) == int(_pid):
                _start = _fresh.get("child_start_time")
                if _pgid is None:
                    try:
                        _pgid = _fresh.get("child_pgid")
                        _pgid = (None if _pgid is None else int(_pgid))
                    except (TypeError, ValueError):
                        pass
            elif _fresh.get("pid") is not None and int(
                    _fresh.get("pid")) == int(_pid):
                _start = _fresh.get("job_start_time",
                                    _fresh.get("pid_start_time"))
                if _pgid is None:
                    try:
                        _pgid = _fresh.get("job_pgid",
                                           _fresh.get("pid_pgid"))
                        _pgid = (None if _pgid is None else int(_pgid))
                    except (TypeError, ValueError):
                        pass
        except Exception:
            pass
        try:
            _ok, _, _ = _verify_vendor_entry(
                {"pid": _pid, "start_time": _start, "pgid": _pgid,
                 "run_id": run_id}, run_id=run_id)
        except Exception:
            _ok = False
        return bool(_ok)

    for _target_pid, _target_pgid, _target_typed in _job_targets:
        if _target_typed and not _r4a5_reverified(
                _target_pid, _target_pgid, _target_typed):
            continue
        if _target_typed:
            _signal_group(_target_pid, signal.SIGTERM,
                          expected_pgid=_target_pgid)
        else:
            _signal_pid_only(_target_pid, signal.SIGTERM)
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if not (pid and _pid_alive(pid)):
            break
        time.sleep(0.1)
    # Re-resolve targets from a fresh snapshot before SIGKILL: the
    # pre-wait verification must not be reused -- a pid may have been
    # recycled while waiting.  Identity is then rechecked immediately
    # before each signal (_signal_group re-verifies the process group).
    try:
        _re2 = json.loads(status_path.read_text(encoding="utf-8"))
        if isinstance(_re2, dict):
            _job_targets = _typed_job_entries(_re2, run_id=run_id)
    except Exception:
        pass
    for _target_pid, _target_pgid, _target_typed in _job_targets:
        if _target_pid and _pid_alive(_target_pid):
            try:
                _still_ok = (_r4a5_reverified(
                    _target_pid, _target_pgid, _target_typed)
                    if _target_typed else True)
            except Exception:
                _still_ok = not _target_typed
            if not _still_ok:
                continue
            if _target_typed:
                _signal_group(_target_pid, signal.SIGKILL,
                              expected_pgid=_target_pgid)
            else:
                _signal_pid_only(_target_pid, signal.SIGKILL)
    # SIGKILL survivors: job descendants that escaped the group signal
    # (their own session/group, like the vendor grandchildren above).
    # Descendants were snapshotted from a live leader before any signal;
    # each is still verified alive before the kill.  The kill goes
    # through the guarded tree-kill (never a bare killpg): a survivor
    # that never left our own process group must take a pid-only
    # signal -- signalling our own group would kill this cancel call
    # itself (and every sibling job sharing it).
    for _survivor in _job_desc:
        try:
            if (not _survivor or _survivor == os.getpid()
                    or not _pid_alive(_survivor)):
                continue
            # Identity recheck before the final kill: the snapshot was
            # taken before SIGTERM, so a pid recycled since then (or an
            # unreadable marker) must refuse -- fail closed.
            try:
                _mark0 = _job_desc_markers.get(_survivor)
            except Exception:
                _mark0 = None
            if _mark0 is None:
                continue
            try:
                _mark1 = platforms.proc_start_time(_survivor)
            except Exception:
                _mark1 = None
            if _mark1 is None or str(_mark1) != str(_mark0):
                continue
            platforms.terminate_tree(_survivor, timeout=2.0)
        except Exception:
            pass
    write_status(status_path, status="cancelled", progress="cancelled",
                 error=reason, cancel_reason=reason)
    try:
        queue_id = state.get("admission_work_id") or run_id
        _admission_store_for(cfg).release(queue_id, status="cancelled")
    except Exception:
        pass
    work_id = state.get("work_id")
    if work_id:
        canonical = _canonical_run_id(work_id, cfg)
        owns_work = (not canonical or canonical == run_id or held_question)
        if owns_work:
            target_run = canonical or run_id
            if held_question or not _has_terminal(work_id, cfg):
                _event(work_id, cfg, "cancelled", {
                    "run_id": target_run, "reason": reason})
            _result(work_id, cfg, reason, "cancelled", target_run)
            _finish_work(work_id, cfg, "cancelled", target_run)
    try:
        return json.loads(status_path.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "cancelled", "run_id": run_id}


def tool_cancel(args, cfg=None):
    cfg = cfg or load_config()
    run_id = (args.get("run_id") or "").strip()
    if not run_id:
        raise RuntimeError("run_id is required")
    state = cancel_job(run_id, cfg, reason=args.get("reason") or "cancelled by client")
    return "[Job %s %s.]" % (run_id, state.get("status") or "cancelled")


def run_job(spec_path, handlers, cfg=None):
    """Entry point of a detached worker process.

    Worker globals are process-wide; restoring them in ``finally`` keeps an
    in-process caller (and sequential tests) from leaving ``progress()`` and
    heartbeat writes pointed at a stale job status file.
    """
    global _status_path, _work_ctx, _native_children
    global _admission_store, _admission_work_id, _admission_token
    global _admission_last_hb, _admission_released
    saved = (_status_path, _work_ctx, _admission_store, _admission_work_id,
             _admission_token, _admission_last_hb, _admission_released)
    previous_children, _native_children = _native_children, []
    stop_hb = threading.Event()
    hb_thread = threading.Thread(target=_admission_heartbeat_loop,
                                 args=(stop_hb,), name="admission-heartbeat",
                                 daemon=True)
    hb_thread.start()
    try:
        return _run_job_impl(spec_path, handlers, cfg)
    finally:
        stop_hb.set()
        hb_thread.join(timeout=2.0)
        (_status_path, _work_ctx, _admission_store, _admission_work_id,
         _admission_token, _admission_last_hb, _admission_released) = saved
        _native_children = previous_children


def _admission_heartbeat_loop(stop_event):
    """Renew the worker's admission lease on a timer.

    Status writes also heartbeat, but a vendor phase can stay silent for
    longer than the lease; the lease must not depend on progress output.
    """
    while not stop_event.is_set():
        store, work_id, token = (_admission_store, _admission_work_id,
                                 _admission_token)
        interval = 15.0
        if store is not None:
            try:
                interval = max(1.0, float(store.heartbeat_seconds) / 2.0)
            except Exception:
                pass
        if (store is not None and work_id and token is not None
                and not _admission_released):
            try:
                store.heartbeat(work_id, token, pid=os.getpid())
            except Exception:
                pass
        stop_event.wait(interval)


_FAILED_RUN_STATUSES = (
    "error", "gate_failed", "crosscheck_below_threshold", "stopped",
    "deadline_exceeded", "budget_exceeded", "no_balance",
)


def _review_gate_state_from_run(run):
    """Gate tuple from one durable run record (pure; unit-testable)."""
    if not isinstance(run, dict):
        return False, False, False, None, None, False, False
    phase = str(run.get("phase") or "")
    review_status = str(run.get("review_status") or "").lower()
    rounds = run.get("review_rounds")
    recorded = (
        any(isinstance(item, dict) and item.get("kind") == "review"
            for item in rounds)
        if isinstance(rounds, list) else False)
    settled_statuses = ("accepted", "stopped", "declined", "error", "paused")
    review_settled = bool(recorded or review_status in settled_statuses)
    active_status = review_status in ("", "pending", "running",
                                      "in_progress")
    phase_running = (
        phase.startswith("review-")
        and not phase.endswith(("_done", "_paused"))
    )
    in_flight = bool(
        review_status in ("pending", "running", "in_progress")
        or (active_status and (
            run.get("review_in_flight")
            or run.get("review_phase_in_flight")
            or phase_running)))
    if review_status in settled_statuses:
        # A terminal/paused review wins over a stale in-flight marker.
        in_flight = False
    review_expected = bool(run.get("independent_review"))
    return (in_flight, review_expected, recorded, run.get("status"),
            run.get("review_error") or run.get("status_detail")
            or run.get("error"),
            bool(run.get("gate_error")), review_settled)


def _review_gate_state(cfg, run_id):
    """Return ``(in_flight, review_expected, recorded, run_status, run_error,
    gate_infra, review_settled)``.

    Best-effort read of the durable run record.  A missing, unreadable or
    malformed record means "no gate applies" so old runs and ad-hoc specs keep
    their previous terminal behaviour.

    ``review_settled`` is true once the record carries a durable review
    outcome (a recorded round, or an accepted/stopped/declined/error/paused
    status).  A settled outcome is not "still in flight": the 3.14.2 gate used
    to refuse a terminal done status for a paused review or for a stale
    ``review_in_flight`` flag left on an accepted run, which turned shipped
    work into ``error``.
    """
    try:
        from .store import find_run
        run = find_run(run_id, cfg)[0]
    except Exception:
        return False, False, False, None, None, False, False
    return _review_gate_state_from_run(run)


def _review_gate_error(gate, canonical=False):
    """Return the refusal message when *gate* must not close the job.

    ``ok_unreviewed`` is a recorded reviewer failure, so it stays a successful
    job; only a run that genuinely ended in ``error`` is propagated.
    """
    in_flight, review_expected, recorded, run_status, run_error = gate[:5]
    gate_infra = bool(gate[5]) if len(gate) > 5 else False
    review_settled = bool(gate[6]) if len(gate) > 6 else False
    if run_status == "gate_failed":
        detail = str(run_error or "").strip() or "see status_detail"
        return ("deterministic gate failed; reviewer was not called: %s"
                % detail)
    if in_flight:
        return ("review phase is still in flight; refusing a "
                "terminal done status")
    success_shaped = ("ok", "ok_rescued", "ok_unreviewed", "ok_below_gate")
    if (review_expected and not recorded and not gate_infra
            and not review_settled and run_status in success_shaped):
        return ("review was requested but no review round was recorded")
    if run_status in _FAILED_RUN_STATUSES:
        # A terminal run failure belongs to the job even when no independent
        # review was requested (install conflict, deadline, crosscheck gate).
        detail = str(run_error or "").strip()
        subject = "the canonical run" if canonical else "the run"
        message = ("%s ended with status %r" % (subject, run_status))
        if detail:
            message += ": " + detail
        return message
    return None


def _run_job_impl(spec_path, handlers, cfg=None):
    """Implementation of :func:`run_job`; owns the worker globals."""
    global _status_path, _work_ctx
    global _admission_store, _admission_work_id, _admission_token
    global _admission_last_hb, _admission_released
    _admission_store = None
    _admission_work_id = None
    _admission_token = None
    _admission_last_hb = 0.0
    _admission_released = False
    spec_path = Path(spec_path)
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
    except Exception as exc:
        safe = spec_path.name
        if safe.endswith(".job.json"):
            safe = safe[:-9]
        write_status(spec_path.parent / (safe + ".status.json"),
                     status="error", progress="failed",
                     error="Invalid job spec: %s" % exc)
        return spec_path.parent / (safe + ".status.json")
    run_id = spec.get("run_id")
    if not _valid_run_id(run_id):
        safe = spec_path.name[:-9] if spec_path.name.endswith(".job.json") else spec_path.name
        status = spec_path.parent / (safe + ".status.json")
        write_status(status, status="error", progress="failed",
                     error="Invalid run id in job spec: %r" % run_id)
        return status
    try:
        cfg = cfg or load_config(config_path=spec.get("config_path"))
    except Exception as exc:
        status = spec_path.parent / (run_id + ".status.json")
        write_status(status, status="error", progress="failed", error="Config error: %s" % exc)
        return status
    jobs_dir = Path(cfg.jobs_dir)
    _status_path = jobs_dir / (run_id + ".status.json")
    try:
        existing = json.loads(_status_path.read_text(encoding="utf-8"))
    except Exception:
        existing = {}
    spec_args = spec.get("args") or {}
    work_id = spec.get("work_id") or spec_args.get("_work_id")
    attempt_no = spec.get("attempt_no") or spec_args.get("_attempt_no")
    _work_ctx = (work_id, cfg, run_id) if work_id else None
    try:
        _aw = spec.get("admission_work_id")
        _at = spec.get("admission_token")
        if _aw and _at is not None:
            _admission_store = _admission_store_for(cfg)
            _admission_work_id = str(_aw)
            _admission_token = int(_at)
            _admission_last_hb = 0.0
            _admission_released = False
    except Exception:
        _admission_store = None
    # R4A5 B1: a worker starting while cancel is IN FLIGHT (intent marker
    # visible, terminal write not yet landed) must stop here.  Without this
    # the worker proceeds unregistered -- set_child_pid yields to the intent
    # -- and, detached into its own session, no cancel signal ever reaches
    # it.  Fresh re-read: intent may have landed after `existing` was read.
    if (existing.get("status") == "cancelled"
            or _cancel_intent_present(_status_path)):
        try:
            _admission_store.release(_admission_work_id, status="cancelled",
                                     token=_admission_token)
        except Exception:
            pass
        if work_id:
            if not _has_terminal(work_id, cfg):
                _event(work_id, cfg, "cancelled", {
                    "run_id": run_id, "reason": existing.get("error")})
            _result(work_id, cfg, existing.get("error") or "cancelled",
                    "cancelled", run_id)
            _finish_work(work_id, cfg, "cancelled", run_id)
        return _status_path
    keep_awake()
    if work_id:
        _event(work_id, cfg, "phase", {
            "run_id": run_id, "attempt_no": attempt_no, "phase": "job_started"})
        try:
            _work_store(cfg).heartbeat(work_id, run_id=run_id,
                                       pid=os.getpid(), force=True)
        except Exception:
            pass
    running_fields = {"status": "running", "pid": os.getpid(),
                      "progress": "started"}
    # Identity for the cancel path (same contract as set_child_pid):
    # a later cancel verifies the recorded job pid is still this job.
    try:
        running_fields["job_start_time"] = platforms.proc_start_time(
            os.getpid())
    except Exception:
        pass
    try:
        running_fields["job_pgid"] = int(os.getpgid(os.getpid()))
    except Exception:
        pass
    if work_id:
        running_fields.update({"work_id": work_id, "attempt_no": attempt_no})
    write_status(_status_path, **running_fields)
    fn = handlers.get(spec["tool"])
    try:
        if fn is None:
            raise RuntimeError("Unknown job tool: %s" % spec.get("tool"))
        args = spec_args
        # Pass the worker's config explicitly. Otherwise tools such as
        # tool_harness would reload the environment/default config and ignore
        # the server's --config file.
        try:
            accepts_cfg = "cfg" in inspect.signature(fn).parameters
        except (TypeError, ValueError):
            accepts_cfg = False
        text = fn(args, cfg) if accepts_cfg else fn(args)
        # Native adapters normally reap their own process before returning.
        # If an adapter's cleanup failed, stop the remaining owned child
        # before publishing a pause or completion.
        for child in _native_children or ():
            if child.poll() is not None:
                continue
            if os.name == "nt":
                platforms.terminate_tree(child.pid, timeout=2.0)
            else:
                platforms.kill_tree(child.pid,
                                    alive=lambda _pid: child.poll() is None)
            child.wait(timeout=5)
        if _read_status(jobs_dir, run_id).get("status") == "cancelled":
            # A client cancel is terminal even if the handler happened to
            # finish; never resurrect the job as done.
            _finish_work(work_id, cfg, "cancelled", run_id)
            return _status_path
        canonical = _canonical_run_id(work_id, cfg)
        if work_id and canonical and canonical != run_id:
            # A resume/another attempt owns the journal and result.json. This
            # job wrapper only reflects the handler outcome in its own status.
            # It must still honour the canonical run's terminal review gate:
            # a stale attempt cannot advertise done while that run failed.
            canonical_error = _review_gate_error(
                _review_gate_state(cfg, canonical), canonical=True)
            if canonical_error:
                write_status(_status_path, status="error", progress="failed",
                             error=canonical_error)
                return _status_path
            log_obj = _event_log(work_id, cfg)
            journal = log_obj.read_since(0) if log_obj is not None else []
            pending = events_mod.pending_question(journal)
            if pending is not None:
                write_status(_status_path, status="done",
                             progress="needs_input", result=text,
                             question=pending.get("question"))
            else:
                stored = log_obj.read_result() if log_obj is not None else None
                write_status(_status_path, status="done",
                             progress="finished",
                             result=(stored or {}).get("result") or text)
            return _status_path
        # Durable review gate: the handler returning does not mean the
        # independent review phase is done.  Poll briefly for finalization,
        # then refuse to write a terminal "done" while a review is in flight,
        # was expected but never recorded, or ended in a terminal run error.
        gate = _review_gate_state(cfg, run_id)
        gate_deadline = time.monotonic() + 2.0
        while gate[0] and time.monotonic() < gate_deadline:
            time.sleep(0.1)
            gate = _review_gate_state(cfg, run_id)
        message = _review_gate_error(gate)
        if message:
            if work_id:
                _result(work_id, cfg, message, "error", run_id)
                _finish_work(work_id, cfg, "error", run_id)
            write_status(_status_path, status="error", progress="failed",
                         error=message)
            return _status_path
        # A validated one-question ATTENTION block keeps the work open: the
        # job handler returned, but a human answer is still required.
        question = None
        if work_id:
            log_obj = _event_log(work_id, cfg)
            if log_obj is not None:
                try:
                    question = events_mod.record_attention(
                        log_obj, text, source=spec.get("tool"))
                except Exception:
                    question = None
        if question is not None:
            try:
                _work_store(cfg).hold(work_id, run_id=run_id,
                                      status="needs_input")
            except Exception:
                pass
            write_status(_status_path, status="done",
                         progress="needs_input", result=text,
                         question=question.get("payload", {}).get("question"))
        else:
            if work_id:
                log_obj = _event_log(work_id, cfg)
                if log_obj is not None:
                    try:
                        already = events_mod.terminal_after_latest_admission(
                            log_obj.read_since(0)) is not None
                        if not already:
                            events_mod.record_terminal(
                                log_obj,
                                job={"run_id": run_id, "status": "done",
                                     "result": text},
                                text=text)
                    except Exception:
                        _result(work_id, cfg, text, "ok", run_id)
                else:
                    _result(work_id, cfg, text, "ok", run_id)
                # The harness may already have closed the work with a richer
                # terminal status (ok_below_gate, ok_unreviewed, ...). Do not
                # downgrade it to a generic "ok" here.
                try:
                    current_work = _work_store(cfg).load(work_id)
                except Exception:
                    current_work = None
                if not (isinstance(current_work, dict)
                        and current_work.get("state") == "finished"):
                    _finish_work(work_id, cfg, "ok", run_id)
            write_status(_status_path, status="done", progress="finished",
                         result=text)
    except Exception as exc:
        message = str(exc)
        if _read_status(jobs_dir, run_id).get("status") == "cancelled":
            _finish_work(work_id, cfg, "cancelled", run_id)
            return _status_path
        canonical = _canonical_run_id(work_id, cfg)
        if work_id and canonical and canonical != run_id:
            write_status(_status_path, status="error", progress="failed",
                         error=message)
            return _status_path
        if work_id:
            log_obj = _event_log(work_id, cfg)
            if log_obj is not None and not _has_terminal(work_id, cfg):
                try:
                    events_mod.record_terminal(
                        log_obj,
                        job={"run_id": run_id, "status": "error",
                             "error": message},
                        text=message)
                except Exception:
                    _result(work_id, cfg, message, "error", run_id)
            else:
                _result(work_id, cfg, message, "error", run_id)
            try:
                current_work = _work_store(cfg).load(work_id)
            except Exception:
                current_work = None
            if not (isinstance(current_work, dict)
                    and current_work.get("state") == "finished"):
                _finish_work(work_id, cfg, "error", run_id)
        write_status(_status_path, status="error", progress="failed",
                     error=message)
    return _status_path


def _pid_alive(pid):
    return platforms.pid_alive(pid)


def _admit_job(tool, args, cfg):
    """Admit a harness request; return ``(admission, fingerprint)``."""
    workspace = args.get("workspace") or cfg.harness_workspace
    fingerprint = work.request_fingerprint(tool, args, workspace)
    store = _work_store(cfg)
    dedupe = bool(_cfg_get(cfg, "dedupe_active", True))
    admission = store.admit(
        fingerprint, idempotency_key=args.get("idempotency_key"),
        dedupe_active=dedupe, note="job admission")
    return admission, fingerprint


def _await_binding(store, work_id, timeout=2.0):
    """Wait briefly for the admitting caller to bind the minted run id."""
    deadline = time.time() + max(0.0, float(timeout))
    while time.time() <= deadline:
        item = store.load(work_id)
        if isinstance(item, dict) and item.get("canonical_run_id"):
            return item.get("canonical_run_id")
        time.sleep(0.02)
    return None


def _resume_work_identity(cfg, source_run_id):
    """Resolve the durable work identity of the run being resumed.

    The job wrapper needs it before spawning so its status file (and therefore
    the structured status/task bridge) can find the journal.  The checkpoint
    spec is the fallback when the run record is missing; old runs without a
    work id simply return ``(None, None)``.
    """
    source = str(source_run_id or "").strip()
    if not source or not _valid_run_id(source):
        return None, None
    work_id = None
    try:
        from .store import find_run
        saved = find_run(source, cfg)[0]
        work_id = saved.get("work_id")
    except Exception:
        work_id = None
    if not work_id:
        try:
            from . import checkpoints
            manifest = checkpoints.Checkpoint(
                Path(cfg.state_dir) / "checkpoints", source).load() or {}
            spec = (manifest.get("metadata") or {}).get("spec") or {}
            work_id = spec.get("work_id")
        except Exception:
            work_id = None
    if not work_id or not work.valid_work_id(str(work_id)):
        return None, None
    attempt_no = 1
    try:
        doc = _work_store(cfg).load(str(work_id)) or {}
        attempt_no = int(doc.get("attempt_no") or 1)
    except Exception:
        pass
    return str(work_id), attempt_no


def _spawn_worker(spec, status, log_path, cfg, entry=None, python=None,
                  tool=None):
    """Popen the detached ``--job`` worker; shared by immediate and queued starts."""
    log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    log_handle = os.fdopen(log_fd, "ab")
    try:
        if entry:
            worker_cmd = [python or sys.executable, str(entry), "--job", str(spec)]
            worker_cwd = str(Path(entry).parent)
        # The source launcher needs the checkout on the import path.
        # Installed workers use the configured jobs directory.
        elif ENTRY_SCRIPT.is_file() and ENTRY_SCRIPT.with_name("pyproject.toml").is_file():
            worker_cmd = [python or sys.executable, str(ENTRY_SCRIPT), "--job", str(spec)]
            worker_cwd = str(ENTRY_SCRIPT.parent)
        else:
            worker_cmd = [python or sys.executable, "-m", "crewforeman_mcp",
                          "--job", str(spec)]
            worker_cwd = str(Path(cfg.jobs_dir))
        try:
            worker_env = _worker_env(cfg, tool=tool)
        except TypeError:
            # Test doubles / old callers may stub _worker_env(cfg) with a
            # single-argument callable; fall back to the legacy call.
            worker_env = _worker_env(cfg)
        child = subprocess.Popen(
            worker_cmd,
            stdin=subprocess.DEVNULL, stdout=log_handle, stderr=log_handle,
            cwd=worker_cwd, env=worker_env,
            **platforms.popen_kwargs(),
        )
    finally:
        log_handle.close()
    # A call with wait_seconds=0 still owns a child. Reap it when it exits
    # so a zombie cannot keep a completed job looking active on POSIX.
    threading.Thread(target=child.wait, name="job-reaper", daemon=True).start()
    return child


def _rewrite_admission_spec(record, spec_path):
    """Persist the claimed work id/token into the queueable job spec."""
    path = Path(spec_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["admission_work_id"] = record.get("work_id")
    data["admission_token"] = record.get("fencing_token")
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(str(path), 0o600)
    except OSError:
        pass


def _materialize_pipeline_worktree(cfg, record_data, run_id):
    """Create a deferred pipeline worktree at dispatch time (depends_on)."""
    try:
        from . import pipeline as pipeline_mod
        args = record_data.get("args") if isinstance(record_data.get("args"), dict) else {}
        pipe = args.get("_pipeline") or record_data.get("pipeline") or {}
        if not isinstance(pipe, dict) or not pipe.get("eligible"):
            return record_data
        worktree = pipe.get("worktree")
        if worktree and os.path.isdir(str(worktree)):
            return record_data
        canonical = (pipe.get("canonical_workspace")
                     or args.get("_canonical_workspace"))
        if canonical:
            canonical = os.path.abspath(os.path.expanduser(str(canonical)))
        if not canonical:
            pipe.update({"eligible": False,
                         "unavailable_reason": "pipeline_lost"})
            return record_data
        created = pipeline_mod.create_worktree(cfg, canonical, run_id)
        if not created.get("ok"):
            pipe.update({"eligible": False, "worktree": None,
                         "unavailable_reason": created.get("reason")
                         or "worktree_add_failed"})
            return record_data
        pipe.update({
            "eligible": True, "decided": True,
            "worktree": created.get("path"),
            "base_commit": created.get("base_commit") or pipe.get("base_commit"),
            "base_ref": created.get("base_ref") or pipe.get("base_ref"),
            "canonical_workspace": canonical,
        })
        args["workspace"] = created.get("path")
        args["_canonical_workspace"] = canonical
        args["_pipeline"] = dict(pipe)
        args["_pipeline_decided"] = True
        record_data["args"] = args
        record_data["pipeline"] = dict(pipe)
        return record_data
    except Exception as exc:
        try:
            pipe = record_data.setdefault("pipeline", {})
            pipe.update({"eligible": False,
                         "unavailable_reason": "pipeline_setup_failed",
                         "detail": redact_secrets(str(exc))[:300]})
        except Exception:
            pass
        return record_data


def _write_spec(path, data):
    path = Path(path)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(str(path), 0o600)
    except OSError:
        pass


def _status_is_cancelled(status_path):
    try:
        state = json.loads(Path(status_path).read_text(encoding="utf-8"))
    except Exception:
        return False
    return state.get("status") == "cancelled"


def _dispatch_admitted(record, cfg):
    """Spawn a worker for a record claimed by the persistent dispatcher."""
    spec_path = record.get("spec_path")
    if not spec_path:
        try:
            _admission_store_for(cfg).release(record.get("work_id"), status="failed")
        except Exception:
            pass
        return None
    _rewrite_admission_spec(record, spec_path)
    data = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    run_id = data.get("run_id")
    if data.get("pipeline") or (data.get("args") or {}).get("_pipeline"):
        data = _materialize_pipeline_worktree(cfg, data, run_id)
        try:
            _write_spec(spec_path, data)
        except Exception as exc:
            log("pipeline worktree spec update skipped: %s" % exc)
    jobs_dir = Path(cfg.jobs_dir)
    status = jobs_dir / (run_id + ".status.json")
    # R4A5 B1: refuse the spawn while cancel is IN FLIGHT, not only once the
    # terminal write has landed -- otherwise the worker starts unregistered
    # (set_child_pid yields) in its own session and escapes uncancellable.
    if _status_is_cancelled(status) or _cancel_intent_present(status):
        try:
            _admission_store_for(cfg).release(
                record.get("work_id"), status="cancelled",
                token=record.get("fencing_token"))
        except Exception:
            pass
        return None
    entry = data.get("worker_entry") or None
    python = data.get("worker_python") or None
    child = _spawn_worker(spec_path, status, jobs_dir / (run_id + ".log"), cfg,
                          entry=entry, python=python, tool=data.get("tool"))
    try:
        if record.get("fencing_token") is not None:
            _admission_store_for(cfg).heartbeat(
                record.get("work_id"), record.get("fencing_token"),
                pid=child.pid)
    except Exception:
        pass
    try:
        write_status(status, status="running", pid=child.pid, queue_position=0,
                     priority=record.get("priority"),
                     urgent=bool(record.get("urgent")),
                     depends_on=record.get("depends_on"),
                     waiting_on=None,
                     priority_label=(record.get("priority_label") or
                                     admission_mod.priority_label(
                                         record.get("priority"),
                                         bool(record.get("urgent")))))
    except Exception:
        pass
    return child


def resume_admission(cfg):
    """Start the lazy persistent-queue dispatcher (idempotent)."""
    controller = _admission_controller(cfg)
    controller.start(spawn=lambda record: _dispatch_admitted(record, cfg))
    return controller


# W1-B: vendor-neutral queued/running headers (brief J). dsh keeps historical wording.
_W1_VENDOR_CANONICAL = {"mimo": "mimo", "xiaomi": "mimo",
                          "muse": "muse", "muse_code": "muse", "meta": "muse",
                          "codex": "codex",
                          "deepseek": "deepseek", "deepseek-official": "deepseek",
                          "dsh": "deepseek", "harness": "deepseek", "": "deepseek"}


def _w1_canonical(provider):
    text = str(provider or "").strip().lower()
    return _W1_VENDOR_CANONICAL.get(text, text)


def _w1_cfg_value(cfg, name, default=""):
    try:
        get = getattr(cfg, "get", None)
        if callable(get):
            return get(name, default)
        return getattr(cfg, name, default)
    except Exception:
        return default


def _w1_spec_args(cfg, run_id):
    try:
        from pathlib import Path as _Path
        import json as _json
        jobs_dir = _Path(str(_w1_cfg_value(cfg, "jobs_dir", ""))).expanduser()
        spec = _json.loads((jobs_dir / (run_id + ".job.json")).read_text(encoding="utf-8"))
    except Exception:
        return {}
    args = spec.get("args") if isinstance(spec, dict) else None
    return args if isinstance(args, dict) else {}


def _w1_worker_model(args, cfg=None):
    args = args or {}
    providers = []
    workers = args.get("workers")
    if isinstance(workers, list):
        for entry in workers:
            if isinstance(entry, dict) and entry.get("provider") is not None:
                providers.append(str(entry.get("provider")).strip().lower())
    if providers:
        canonical = sorted({_w1_canonical(p) for p in providers})
        return "+".join(canonical), all(c == "deepseek" for c in canonical)
    raw = args.get("builder_provider")
    if raw is None:
        raw = _w1_cfg_value(cfg, "builder_provider", "")
    provider = str(raw or "").strip().lower()
    if not provider:
        provider = str(_w1_cfg_value(cfg, "dsh_provider", "") or "").strip().lower()
    canonical = _w1_canonical(provider)
    return (canonical or "dsh"), (canonical == "deepseek")


def _w1_rewrite_text(text, args, cfg):
    if not isinstance(text, str):
        return text
    if "DeepSeek job" not in text and "DeepSeek Harness run" not in text:
        return text
    environment, is_dsh = _w1_worker_model(args or {}, cfg)
    if is_dsh:
        return text
    import re
    model = (args or {}).get("builder_model") or _w1_cfg_value(cfg, "builder_model", "")
    model = str(model).strip() or "unknown"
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


def _w1_rewrite_start(text, call_args, cfg):
    return _w1_rewrite_text(text, call_args or {}, cfg)


def _w1_rewrite_status(text, args, cfg):
    args = args or {}
    run_id = str(args.get("run_id") or "").strip()
    spec = _w1_spec_args(cfg, run_id) if run_id else {}
    return _w1_rewrite_text(text, spec or args, cfg)


def start_job(tool, args, cfg=None, wait=None, python=None, entry=None,
              progress_cb=None, cancel_event=None, on_start=None):
    """Start a detached job and wait up to ``wait`` seconds for its result.

    ``progress_cb`` receives status-dict snapshots while this call waits (the
    server uses it to emit MCP progress notifications). ``cancel_event`` is
    polled between snapshots; when it is set the worker and its Harness child
    are killed. ``on_start(run_id, status_path)`` lets a task-augmented caller
    learn the id immediately.
    """
    cfg = cfg or load_config()
    jobs_dir = Path(cfg.jobs_dir)
    jobs_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(jobs_dir), 0o700)
    except OSError:
        pass
    from .store import new_id
    call_args = dict(args)
    urgent = call_args.get("urgent", False)
    if urgent is None:
        urgent = False
    if not isinstance(urgent, bool):
        raise RuntimeError("urgent must be a boolean")
    depends_on = call_args.get("depends_on")
    if depends_on is not None:
        if not isinstance(depends_on, str) or not _valid_run_id(depends_on.strip()):
            raise RuntimeError("Invalid depends_on run id: %r" % (depends_on,))
        depends_on = depends_on.strip()
    raw_policy = call_args.get("depends_on_policy")
    if raw_policy is None:
        if hasattr(cfg, "get"):
            raw_policy = cfg.get("depends_on_policy")
        else:
            raw_policy = getattr(cfg, "depends_on_policy", None)
    try:
        depends_on_policy = admission_mod.normalize_dependency_policy(
            raw_policy)
    except admission_mod.DependencyError as exc:
        raise RuntimeError(str(exc))
    workers_norm = None
    _explicit_workers = call_args.get("workers") is not None
    if call_args.get("workers") is not None:
        from .plan_contract import normalize_workers
        workers_norm, workers_errors = normalize_workers(call_args.get("workers"))
        if workers_errors:
            raise RuntimeError("workers: " + "; ".join(workers_errors))
        call_args["workers"] = workers_norm
    else:
        # Admission and execution must resolve the SAME worker set:
        # execution (harness.parse_workers) falls back to config-file
        # workers, so admission consults them too -- otherwise a
        # config-defaulted mixed job holds no vendor slots while
        # executing on two vendors.  A public resume restores the
        # saved run's worker set for the same reason (resume skips
        # _admit_job, but the queue record still drives slot
        # accounting at submit).  Normalization failures on these
        # implicit sources log and fall back to the legacy path;
        # only explicit job-field workers are a caller error.
        from .plan_contract import normalize_workers as _normalize_workers
        _implicit_workers = None
        _implicit_source = None
        try:
            _cfg_workers = None
            try:
                if hasattr(cfg, "get"):
                    _cfg_workers = cfg.get("workers")
                else:
                    _cfg_workers = getattr(cfg, "workers", None)
            except Exception:
                _cfg_workers = None
            if _cfg_workers:
                _implicit_workers = _cfg_workers
                _implicit_source = "config"
        except Exception:
            _implicit_workers = None
        if _implicit_workers is not None:
            try:
                _norm, _errors = _normalize_workers(_implicit_workers)
            except Exception as exc:
                _norm, _errors = None, [str(exc)]
            if _errors or not _norm:
                log("workers from %s ignored: %s"
                    % (_implicit_source, "; ".join(_errors or ["empty"])))
            else:
                workers_norm = _norm
                call_args["workers"] = workers_norm
    wait = float(call_args.pop("wait_seconds", cfg.wait_seconds if wait is None else wait) or 0)
    admission = None
    fingerprint = None
    resume_identity = None
    resume_source = None
    if tool == "resume_deepseek":
        resume_source = call_args.get("run_id")
    elif call_args.get("resume_run_id"):
        resume_source = call_args.get("resume_run_id")
    if resume_source:
        assert_resume_inactive(cfg, resume_source)
        from .store import find_run
        source_id = str(resume_source).strip()
        resume_args = _w1_spec_args(cfg, source_id)
        try:
            saved = find_run(source_id, cfg)[0]
        except RuntimeError:
            from .checkpoints import Checkpoint
            manifest = Checkpoint.find(Path(cfg.state_dir) / "checkpoints",
                                       source_id) or {}
            saved = (manifest.get("metadata") or {}).get("spec") or {}
        for name in ("workspace", "title", "mode", "builder_provider"):
            value = saved.get(name) or resume_args.get(name)
            if value and not call_args.get(name):
                call_args[name] = value
        target = saved.get("builder_model")
        if isinstance(target, dict):
            if target.get("provider") and not call_args.get("builder_provider"):
                call_args["builder_provider"] = target["provider"]
            target = target.get("model")
        if target and not call_args.get("builder_model"):
            call_args["builder_model"] = target
        if call_args.get("workspace"):
            call_args["workspace"] = os.path.expanduser(call_args["workspace"])
        try:
            work_id, attempt_no = _resume_work_identity(cfg, resume_source)
            if work_id:
                resume_identity = (work_id, attempt_no)
        except Exception as exc:
            log("resume work identity skipped: %s" % exc)
        # A public resume carries no workers field, but the saved run's
        # worker set is the execution's worker set: restore it so the
        # queue record (slot accounting at submit) and the execution
        # resolve identically.  Explicit workers on the resume call win;
        # otherwise the saved run wins over config defaults so admission
        # and execution resolve the SAME effective set.
        if workers_norm is None or not _explicit_workers:
            try:
                from .store import find_run as _find_saved_run
                from .plan_contract import (
                    normalize_workers as _restore_normalize)
                _saved = (_find_saved_run(str(resume_source), cfg)[0]
                          or {})
                # Saved records carry stamped keys (vendor, slices) the
                # job-field normalizer rejects: project back to the job
                # field shape before normalizing.
                _saved_workers = []
                # Resolve the effective worker set ONCE: execution
                # resumes only the unfinished subset, so admission
                # narrows with the same helper, not the full saved list.
                _resume_worker_source = _saved.get("workers")
                try:
                    from .harness import _mixed_resume_args as _w1_narrow
                    _w1_narrowed = (_w1_narrow(_saved) or {}).get(
                        "workers")
                    if _w1_narrowed:
                        _resume_worker_source = _w1_narrowed
                except Exception as exc:
                    log("resume worker narrowing skipped: %s" % exc)
                for _w in (_resume_worker_source or []):
                    if isinstance(_w, dict) and _w.get("provider"):
                        _saved_workers.append({
                            "provider": _w.get("provider"),
                            "agents": _w.get("agents")})
                    elif _w:
                        _saved_workers.append(_w)
                if _saved_workers:
                    _norm, _errors = _restore_normalize(_saved_workers)
                    if _errors or not _norm:
                        log("saved workers for resume %s ignored: %s"
                            % (resume_source,
                               "; ".join(_errors or ["empty"])))
                    else:
                        workers_norm = _norm
                        call_args["workers"] = workers_norm
            except Exception as exc:
                log("resume workers restore skipped: %s" % exc)
    if (tool == "harness_deepseek" and not call_args.get("resume_run_id")
            and resume_identity is None):
        try:
            admission, fingerprint = _admit_job(tool, call_args, cfg)
        except ValueError as exc:
            # A malformed explicit key is a caller error, not a reason to
            # silently disable deduplication.
            raise RuntimeError("Invalid idempotency_key: %s" % exc)
        except Exception as exc:
            # A state-dir problem is an admission limitation, never a reason
            # to refuse work that the old version would have started.
            log("work admission skipped: %s" % exc)
    if admission and admission.get("reused"):
        existing = admission.get("run_id")
        if not existing:
            try:
                existing = _await_binding(
                    _work_store(cfg), admission["work_id"], timeout=2.0)
            except Exception:
                existing = None
        if existing and not _valid_run_id(str(existing)):
            existing = None
        if existing:
            if on_start:
                try:
                    on_start(existing, jobs_dir / (existing + ".status.json"))
                except Exception:
                    pass
            state = _read_status(jobs_dir, existing)
            if (state.get("status") == "done"
                    and (state.get("progress") == "needs_input"
                         or state.get("question"))):
                question = state.get("question") or "a validated question"
                return (_w1_rewrite_start("[DeepSeek job %s already asked: %s. It is waiting for "
                        "an answer; use resume_deepseek run_id=%s answer=\"...\" "
                        "or deepseek_job_status run_id=%s events_since=0.]"
                        % (existing, question, existing, existing), call_args, cfg))
            if state.get("status") == "done":
                return state.get("result", "")
            if state.get("status") == "error":
                raise RuntimeError(state.get("error") or "Job failed")
            return (_w1_rewrite_start("[DeepSeek job %s is already running for this request "
                    "(work %s, attempt %s); not starting a duplicate. Check it "
                    "with deepseek_job_status run_id=%s.]"
                    % (existing, admission["work_id"],
                       admission.get("attempt_no"), existing), call_args, cfg))
        return (_w1_rewrite_start("[A matching DeepSeek job is being admitted (work %s); retry "
                "deepseek_job_status in a moment.]" % admission["work_id"], call_args, cfg))
    call_args.pop("idempotency_key", None)
    run_id = new_id()
    # P3.5 pipeline: decide write-set/eligibility once, before the builder,
    # and run an eligible job in its own detached worktree. Non-eligible jobs
    # keep today's canonical-workspace behaviour.
    pipeline_info = {}
    if tool == "harness_deepseek" and not call_args.get("resume_run_id"):
        try:
            from . import pipeline as pipeline_mod
            canonical = os.path.abspath(os.path.expanduser(str(
                call_args.get("workspace") or cfg.harness_workspace)))
            declared = pipeline_mod.declared_write_set(call_args, cfg)
            source = declared.get("source") or "none"
            try:
                confidence = float(declared.get("confidence") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            auto_parallel = _as_bool(
                _arg_or_cfg(call_args, cfg, "auto_parallel", True), True)
            min_confidence = _as_float(
                _arg_or_cfg(call_args, cfg, "auto_parallel_min_confidence",
                            0.85), 0.85)
            inferred_ok = (source == "inferred" and auto_parallel
                           and confidence >= min_confidence)
            pre_source = (source in ("arg", "slice", "prompt", "plan")
                          or inferred_ok)
            if not (pre_source and declared.get("write_set")):
                # No safe pre-builder declaration: not pipeline-eligible, and
                # do not run any git probe. This preserves the serial path
                # byte-for-byte (and keeps existing job tests subprocess-free).
                reason = "no_declared_write_set"
                if not auto_parallel and source in ("none", "inferred"):
                    reason = "auto_parallel_disabled"
                elif source == "inferred":
                    reason = ("inferred_low_confidence"
                              if confidence < min_confidence
                              else "auto_parallel_disabled")
                pipeline_info = {
                    "enabled": bool(_cfg_get(cfg, "pipeline_enabled", True)),
                    "eligible": False, "decided": True,
                    "unavailable_reason": reason,
                    "slot": "base", "worktree": None,
                    "canonical_workspace": canonical,
                    "auto_parallel": auto_parallel,
                    "auto_parallel_min_confidence": min_confidence,
                    "base_ref": None, "base_commit": None,
                    "write_set": list(declared.get("write_set") or []),
                    "write_set_source": source,
                    "write_set_impl": declared.get("impl") or "builtin",
                    "write_set_confidence": confidence,
                    "write_set_basis": declared.get("basis"),
                    "write_set_invalid": declared.get("invalid") or [],
                    "install": {"status": "n/a", "applied": [],
                                "reason": None},
                }
                call_args["_pipeline_decided"] = True
                call_args["_pipeline"] = dict(pipeline_info)
                raise StopIteration
            stub = {"id": run_id, "workspace": canonical,
                    "pipeline": {"slot": "base"}}
            info = pipeline_mod.prepare_args(cfg, call_args, stub)
            if not isinstance(info, dict):
                info = {}
            info["decided"] = True
            info["slot"] = "base"
            info["canonical_workspace"] = canonical
            if (pre_source and info.get("eligible")
                    and declared.get("write_set")):
                created = ({"ok": False, "reason": "deferred_until_dispatch"}
                           if depends_on else
                           pipeline_mod.create_worktree(cfg, canonical, run_id))
                if created.get("ok"):
                    info["worktree"] = created.get("path")
                    info["base_commit"] = (created.get("base_commit")
                                           or info.get("base_commit"))
                    info["base_ref"] = (created.get("base_ref")
                                        or info.get("base_ref"))
                    call_args["workspace"] = created.get("path")
                    call_args["_canonical_workspace"] = canonical
                    call_args["_pipeline_decided"] = True
                    call_args["_pipeline"] = dict(info)
                elif depends_on and created.get("reason") == "deferred_until_dispatch":
                    info["worktree"] = None
                    info["deferred_worktree"] = True
                    call_args["_pipeline_decided"] = True
                    call_args["_pipeline"] = dict(info)
                else:
                    info["eligible"] = False
                    info["unavailable_reason"] = (
                        created.get("reason") or "worktree_add_failed")
                    info["detail"] = created.get("detail")
                    info["worktree"] = None
                    call_args["_pipeline_decided"] = True
                    call_args["_pipeline"] = dict(info)
            else:
                if not pre_source:
                    info["eligible"] = False
                    info["unavailable_reason"] = (
                        info.get("unavailable_reason") or "no_declared_write_set")
                info["worktree"] = None
                call_args["_pipeline_decided"] = True
                call_args["_pipeline"] = dict(info)
            pipeline_info = dict(info)
        except StopIteration:
            pass
        except Exception as exc:
            pipeline_info = {
                "enabled": bool(_cfg_get(cfg, "pipeline_enabled", True)),
                "eligible": False, "decided": True,
                "unavailable_reason": "pipeline_setup_failed",
                "detail": redact_secrets(str(exc))[:300],
                "slot": "base", "worktree": None,
                "canonical_workspace": os.path.abspath(os.path.expanduser(str(
                    call_args.get("workspace") or cfg.harness_workspace))),
                "write_set": [], "write_set_source": "none",
                "write_set_impl": "builtin",
                "auto_parallel": _as_bool(
                    _arg_or_cfg(call_args, cfg, "auto_parallel", True), True),
                "auto_parallel_min_confidence": _as_float(
                    _arg_or_cfg(call_args, cfg,
                                "auto_parallel_min_confidence", 0.85), 0.85),
                "install": {"status": "n/a", "applied": [], "reason": None},
            }
    if resume_source and not pipeline_info:
        try:
            from .store import find_run
            saved_resume = find_run(str(resume_source), cfg)[0] or {}
            pipe = saved_resume.get("pipeline") or {}
        except Exception:
            pipe = {}
        if isinstance(pipe, dict) and pipe.get("eligible"):
            worktree = pipe.get("worktree")
            if worktree and os.path.isdir(str(worktree)):
                call_args["workspace"] = str(worktree)
                if pipe.get("canonical_workspace"):
                    call_args["_canonical_workspace"] = pipe.get(
                        "canonical_workspace")
                call_args["_pipeline"] = dict(pipe)
                call_args["_pipeline_decided"] = True
                pipeline_info = dict(pipe)
            else:
                lost = dict(pipe, eligible=False,
                            unavailable_reason="pipeline_lost")
                call_args["_pipeline"] = lost
                call_args["_pipeline_lost"] = True
                pipeline_info = lost

    call_args["_run_id"] = run_id
    if resume_identity is not None:
        call_args["_work_id"] = resume_identity[0]
        call_args["_attempt_no"] = resume_identity[1]
    if admission:
        call_args["_work_id"] = admission["work_id"]
        call_args["_attempt_no"] = admission["attempt_no"]
        if fingerprint:
            call_args["_fingerprint"] = fingerprint
    spec = jobs_dir / (run_id + ".job.json")
    # Redact the arguments (they may carry prompts/secrets) but keep the
    # config path resolved and absolute. A detached worker can run under a
    # different HOME; storing "~/.config/..." made the child silently load a
    # different file (or defaults) even after read_config_file learned to
    # expand "~".  The spec itself is 0600 and is runtime state, not a
    # deliverable.
    safe_args = redact_data(call_args)
    config_path = cfg.get("_config_path")
    if config_path:
        config_path = str(Path(os.path.expanduser(str(config_path))).resolve())
    spec_data = {
        "tool": tool,
        "run_id": run_id,
        "args": safe_args,
        "config_path": config_path,
        "worker_entry": str(entry) if entry else None,
        "worker_python": str(python) if python else None,
        "pipeline": pipeline_info or None,
    }
    if resume_identity is not None:
        spec_data.update({
            "work_id": resume_identity[0],
            "attempt_no": resume_identity[1],
        })
    if admission:
        spec_data.update({
            "work_id": admission["work_id"],
            "attempt_no": admission["attempt_no"],
            "fingerprint": fingerprint,
        })
    spec_data["admission_work_id"] = (admission or {}).get("work_id") or run_id
    spec.write_text(json.dumps(spec_data, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(str(spec), 0o600)
    except OSError:
        pass
    status = jobs_dir / (run_id + ".status.json")
    queued = {
        "status": "queued", "tool": tool,
        "title": call_args.get("title") or call_args.get("prompt", "")[:60],
        "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "admission_work_id": run_id,
        "write_set": list((pipeline_info or {}).get("write_set") or []),
        "pipeline_slot": (pipeline_info or {}).get("slot") or "base",
        "pipeline_eligible": bool((pipeline_info or {}).get("eligible")),
        "install_status": (("pending" if (pipeline_info or {}).get("eligible")
                            else "n/a")),
        "base_commit": (pipeline_info or {}).get("base_commit"),
    }
    if workers_norm is not None:
        queued["workers"] = workers_norm
    if resume_identity is not None:
        queued.update({
            "work_id": resume_identity[0],
            "attempt_no": resume_identity[1],
        })
    if admission:
        queued.update({
            "work_id": admission["work_id"],
            "attempt_no": admission["attempt_no"],
            "request_fingerprint": fingerprint,
        })
    write_status(status, **queued)
    if admission:
        try:
            _work_store(cfg).bind_run(
                admission["work_id"], admission["attempt_no"], run_id)
        except Exception as exc:
            log("work binding skipped: %s" % exc)
        _event(admission["work_id"], cfg, "admitted", {
            "run_id": run_id,
            "attempt_no": admission["attempt_no"],
            "tool": tool,
        })
    log_path = jobs_dir / (run_id + ".log")
    priority = (admission_mod.PRIORITY_RESUME
                if tool == "resume_deepseek" or call_args.get("resume_run_id")
                else admission_mod.PRIORITY_BUILD)
    # One queue record per run attempt. The durable P1 work id can be shared
    # by several attempts (dedupe disabled); the run id is the queue identity.
    queue_work_id = run_id
    controller = _admission_controller(cfg)
    spawned_child = {"child": None}

    def _spawn_record(record):
        # A shared dispatcher may start a record created by an earlier call;
        # always use the spec/status paths stored on that record.
        record_spec = Path(record.get("spec_path") or spec)
        record_run_id = record.get("run_id") or run_id
        record_status = jobs_dir / (record_run_id + ".status.json")
        record_log = jobs_dir / (record_run_id + ".log")
        try:
            _rewrite_admission_spec(record, record_spec)
        except Exception as exc:
            log("admission token persist skipped: %s" % exc)
        try:
            record_data = json.loads(record_spec.read_text(encoding="utf-8"))
        except Exception:
            record_data = {}
        if record_data.get("pipeline") or (
                record_data.get("args") or {}).get("_pipeline"):
            record_data = _materialize_pipeline_worktree(
                cfg, record_data, record_run_id)
            try:
                _write_spec(record_spec, record_data)
            except Exception as exc:
                log("pipeline worktree spec update skipped: %s" % exc)
        record_entry = record_data.get("worker_entry") or None
        record_python = record_data.get("worker_python") or None
        # R4A5 B1: same in-flight refusal as _dispatch_admitted above.
        if (_status_is_cancelled(record_status)
                or _cancel_intent_present(record_status)):
            return None
        child = _spawn_worker(record_spec, record_status, record_log, cfg,
                              record_entry, record_python,
                              tool=record_data.get("tool") or tool)
        if record_run_id == run_id:
            spawned_child["child"] = child
        try:
            if record.get("fencing_token") is not None:
                controller.store.heartbeat(record.get("work_id"),
                                           record.get("fencing_token"),
                                           pid=child.pid)
        except Exception:
            pass
        try:
            write_status(record_status, status="running", pid=child.pid,
                         queue_position=0,
                         admission_work_id=record_run_id,
                         priority=record.get("priority", priority),
                         urgent=bool(record.get("urgent")),
                         depends_on=record.get("depends_on"),
                         waiting_on=None,
                         write_set=record.get("write_set") or [],
                         pipeline_slot=("extra" if record.get(
                             "pipeline_extra") else "base"),
                         pipeline_extra=bool(record.get("pipeline_extra")),
                         pipeline_eligible=bool(record.get("pipeline_eligible")),
                         base_commit=record.get("base_commit"),
                         install_status=record.get("install_status") or "n/a",
                         priority_label=(record.get("priority_label") or
                                         admission_mod.priority_label(
                                             record.get("priority", priority),
                                             bool(record.get("urgent")))))
        except Exception:
            pass
        return child

    def _fail_start(message):
        """Record a failed start without ever spawning a worker."""
        message = redact_secrets(str(message))
        failed_work = ((admission or {}).get("work_id")
                       or spec_data.get("work_id"))
        if failed_work:
            _event(failed_work, cfg, "failed", {
                "run_id": run_id, "error": message})
            _result(failed_work, cfg, message, "error", run_id)
            _finish_work(failed_work, cfg, "error", run_id)
        try:
            write_status(status, status="error", progress="failed",
                         error=message)
        except Exception:
            pass
        return message

    # The bounded queue is scoped to Harness jobs. ask/consult/swarm keep the
    # pre-P3 direct spawn path: an operator cap for Harness children must not
    # silently queue unrelated tools.
    if tool in ("harness_deepseek", "resume_deepseek"):
        try:
            queue_pipeline = {}
            if pipeline_info:
                queue_pipeline = {
                    "write_set": list(pipeline_info.get("write_set") or []),
                    "write_set_source": pipeline_info.get("write_set_source"),
                    "write_set_impl": pipeline_info.get("write_set_impl"),
                    "write_set_confidence": pipeline_info.get(
                        "write_set_confidence"),
                    "write_set_basis": pipeline_info.get("write_set_basis"),
                    "auto_parallel": pipeline_info.get("auto_parallel"),
                    "auto_parallel_min_confidence": pipeline_info.get(
                        "auto_parallel_min_confidence"),
                    "pipeline_eligible": bool(pipeline_info.get("eligible")),
                    "pipeline_extra": False,
                    "base_commit": pipeline_info.get("base_commit"),
                    "base_ref": pipeline_info.get("base_ref"),
                    "canonical_workspace": pipeline_info.get(
                        "canonical_workspace"),
                    "defer_next_start": bool(pipeline_info.get(
                        "defer_next_start")),
                    "job_max_cost_usd": (call_args.get("job_max_cost_usd")
                                         if call_args.get("job_max_cost_usd")
                                         is not None
                                         else cfg.get("job_max_cost_usd")),
                    "install_status": ("pending"
                                       if pipeline_info.get("eligible")
                                       else "n/a"),
                }
            # 3.15.1 A.1: the queue record must carry the resolved worker
            # set (and the single-vendor identity) so production jobs
            # hold per-vendor running slots.  ``enqueue`` already
            # persists ``vendor``/``workers`` when present in the
            # pipeline block; without this the submission below omitted
            # them and production jobs bypassed vendor slot accounting.
            try:
                if workers_norm is not None:
                    queue_pipeline["workers"] = [
                        {"provider": str(w.get("provider") or ""),
                         "agents": w.get("agents")}
                        for w in workers_norm
                        if isinstance(w, dict)]
                    try:
                        from . import concurrency as concurrency_mod
                    except Exception:
                        concurrency_mod = None
                    vendors = []
                    for entry in workers_norm:
                        if not isinstance(entry, dict):
                            continue
                        if concurrency_mod is not None:
                            vendor = concurrency_mod.normalise_vendor(
                                entry.get("provider"))
                        else:
                            vendor = str(
                                entry.get("provider") or "").strip(
                                ).lower() or None
                        if vendor and vendor not in vendors:
                            vendors.append(vendor)
                    if len(vendors) == 1:
                        queue_pipeline["vendor"] = vendors[0]
                else:
                    single = (call_args.get("builder_provider")
                              or call_args.get("provider")
                              or _w1_cfg_value(cfg, "builder_provider", "")
                              or _w1_cfg_value(cfg, "dsh_provider", "") or "")
                    single = str(single).strip().lower() or None
                    if single:
                        try:
                            from . import concurrency as _w1_conc_mod
                            single = (_w1_conc_mod.normalise_vendor(single)
                                      or single)
                        except Exception:
                            pass
                    if single and "vendor" not in queue_pipeline:
                        queue_pipeline["vendor"] = single
            except Exception:
                pass
            submitted = controller.submit(
                queue_work_id, priority=priority, run_id=run_id,
                spec_path=str(spec), tool=tool, spawn=_spawn_record,
                urgent=urgent, depends_on=depends_on,
                depends_on_policy=depends_on_policy,
                pipeline=queue_pipeline)
        except admission_mod.DependencyError as exc:
            # A dependency rejection is caller-visible and must not be
            # disguised as an admission/lock failure.
            message = _fail_start(str(exc))
            log(message)
            raise RuntimeError(message)
        except Exception as exc:
            # Fail closed: if the queue or its lock cannot be acquired, do not
            # bypass max_harness_jobs with an unbounded direct spawn.
            try:
                controller.store.release(queue_work_id, status="failed")
            except Exception:
                pass
            message = _fail_start(
                "Admission unavailable; job not started: %s" % exc)
            log(message)
            raise RuntimeError(message)
        if resume_source:
            # A resumed dependency gets a new run id.  Dependents parked by
            # the old attempt's error must move to the live attempt, otherwise
            # they stay dead forever.  Stamp the chain so admission can follow
            # resumed_as to the newest run even before dependents repoint.
            try:
                from . import store as _store_mod
                _old_run = _store_mod.find_run(str(resume_source), cfg)[0]
                if isinstance(_old_run, dict) and _old_run.get("resumed_as") != run_id:
                    _old_run["resumed_as"] = run_id
                    _store_mod.save_run(_old_run, cfg, ledger=False)
            except Exception as _exc:
                log("resume chain stamp skipped: %s" % _exc)
            try:
                revived = controller.revive_dependents(
                    run_id, source_run_id=resume_source)
                if revived:
                    log("resumed dependency revived dependent(s): %s"
                        % ", ".join(str(item) for item in revived))
                    for dependent in revived:
                        try:
                            record = (controller.store._load_item(dependent)
                                      or {})
                            dep_run = record.get("run_id")
                            if dep_run:
                                dep_status = (Path(cfg.jobs_dir) /
                                              (str(dep_run) + ".status.json"))
                                if dep_status.exists():
                                    write_status(
                                        dep_status, status="queued",
                                        progress="waiting",
                                        waiting_on=run_id,
                                        dependency_status="waiting",
                                        error=None)
                        except Exception:
                            pass
                    controller.start(spawn=_spawn_record)
            except Exception as exc:
                log("dependent revive skipped: %s" % exc)
    else:
        try:
            _spawn_record({"work_id": queue_work_id, "fencing_token": None})
        except Exception as exc:
            message = _fail_start("Could not start job: %s" % exc)
            raise RuntimeError(message)
        submitted = {"state": "started", "position": 0, "priority": priority,
                     "priority_label": admission_mod.priority_label(priority)}
    # A task-augmented caller must learn the run id before either return path
    # (queued or started), otherwise the MCP task completes on the queue
    # marker while the detached job is still pending.
    if on_start:
        try:
            on_start(run_id, status)
        except Exception:
            pass
    if submitted.get("state") == "queued":
        fields = {}
        try:
            fields = controller.store.status_fields(queue_work_id)
        except Exception:
            pass
        position = fields.get("queue_position")
        if position is None:
            position = submitted.get("position")
        if position is None:
            position = 1
        label = (submitted.get("priority_label")
                 or admission_mod.priority_label(priority, urgent))
        waiting_on = submitted.get("waiting_on") or fields.get("waiting_on")
        dependency_status = (submitted.get("dependency_status")
                             or fields.get("dependency_status"))
        write_status(status, status="queued", queue_position=position,
                     priority=submitted.get("priority"),
                     priority_label=label,
                     urgent=bool(submitted.get("urgent", urgent)),
                     depends_on=depends_on,
                     depends_on_policy=depends_on_policy,
                     waiting_on=waiting_on,
                     dependency_status=dependency_status,
                     holder=fields.get("holder"),
                     lease_until=fields.get("lease_until"),
                     write_set=(fields.get("write_set")
                                or (pipeline_info or {}).get("write_set")
                                or []),
                     pipeline_slot=(pipeline_info or {}).get("slot") or "base",
                     pipeline_eligible=bool((pipeline_info or {}).get(
                         "eligible")),
                     base_commit=(fields.get("base_commit")
                                  or (pipeline_info or {}).get("base_commit")),
                     install_status=fields.get("install_status") or (
                         "pending" if (pipeline_info or {}).get("eligible")
                         else "n/a"),
                     admission_work_id=queue_work_id)
        # A queue-only submit needs a live dispatcher in this process; the
        # startup dispatcher exits when it has nothing to do.
        try:
            controller.start(spawn=_spawn_record)
        except Exception as exc:
            log("admission dispatcher start skipped: %s" % exc)
        if waiting_on:
            return (_w1_rewrite_start("[DeepSeek job ID %s queued at position %d (%s); waiting "
                    "for run %s to finish before it can start. Check "
                    "deepseek_job_status run_id=%s.]"
                    % (run_id, position, label, waiting_on, run_id), call_args, cfg))
        return (_w1_rewrite_start("[DeepSeek job ID %s queued at position %d (%s); it will start "
                "when a slot frees. Check deepseek_job_status run_id=%s.]"
                % (run_id, position, label, run_id), call_args, cfg))

    last_seen = None

    def snapshot():
        nonlocal last_seen
        child = spawned_child["child"]
        if child is not None:
            child.poll()
        state = observe_job_state(_read_status(jobs_dir, run_id), run_id, cfg)
        version = (state.get("updated"), state.get("status"))
        if progress_cb and version != last_seen:
            last_seen = version
            try:
                progress_cb(dict(state, run_id=run_id))
            except Exception:
                pass
        return state

    def cancelled(state):
        if cancel_event is not None and cancel_event.is_set():
            cancel_job(run_id, cfg, reason="cancelled by MCP client")
            raise RuntimeError("Job %s cancelled by client" % run_id)
        if state.get("status") == "cancelled":
            raise RuntimeError("Job %s cancelled" % run_id)

    deadline = time.time() + wait
    while time.time() < deadline:
        state = snapshot()
        cancelled(state)
        if state.get("status") == "done":
            if spawned_child["child"] is not None:
                try:
                    spawned_child["child"].wait(timeout=5)
                except Exception:
                    pass
            return state.get("result", "")
        if state.get("status") == "error":
            if spawned_child["child"] is not None:
                try:
                    spawned_child["child"].wait(timeout=5)
                except Exception:
                    pass
            raise RuntimeError(state.get("error") or "Job failed")
        pid = state.get("pid")
        if (state.get("status") == "running" and pid and not _pid_alive(pid)
                and not state.get("outcome_pending_exit")):
            raise RuntimeError("Job %s stopped without finishing (last step: %s)"
                               % (run_id, state.get("progress")))
        if (spawned_child["child"] is not None
                and spawned_child["child"].poll() is not None
                and state.get("status") in ("queued", "running")
                and not state.get("outcome_pending_exit")):
            # Give an atexit status write a moment, then surface the failure.
            time.sleep(0.2)
            state = snapshot()
            if state.get("status") == "done":
                return state.get("result", "")
            if state.get("status") == "error":
                raise RuntimeError(state.get("error") or "Job failed")
            raise RuntimeError("Job %s exited before finishing (last step: %s)"
                               % (run_id, state.get("progress")))
        time.sleep(0.5)
    state = snapshot()
    cancelled(state)
    if state.get("status") == "done":
        return state.get("result", "")
    if state.get("status") == "error":
        raise RuntimeError(state.get("error") or "Job failed")
    return (_w1_rewrite_start("[DeepSeek job %s is still running in the background (%s). It keeps going even if "
            "this call returns. Check it with deepseek_job_status run_id=%s.]"
            % (run_id, state.get("progress", "started"), run_id), call_args, cfg))


def _valid_run_id(run_id):
    return bool(run_id) and Path(run_id).name == run_id and run_id not in (".", "..")


def _admission_status_fields(cfg, run_id, state):
    """Queue projection for a run id; zeros/nulls once running or done."""
    work_id = state.get("admission_work_id") or run_id
    try:
        fields = _admission_store_for(cfg).status_fields(work_id)
    except Exception:
        fields = {}
    position = fields.get("queue_position")
    if position is None:
        position = state.get("queue_position") or 0
    dependency_error = fields.get("dependency_error")
    if not dependency_error and fields.get("status") in ("failed", "error"):
        dependency_error = fields.get("error")
    return {
        "queue_position": position,
        "priority": fields.get("priority", state.get("priority")),
        "priority_label": fields.get("priority_label") or state.get("priority_label"),
        "urgent": fields.get("urgent", state.get("urgent", False)),
        "depends_on": fields.get("depends_on", state.get("depends_on")),
        "depends_on_policy": (fields.get("depends_on_policy")
                              or state.get("depends_on_policy") or "success"),
        "waiting_on": fields.get("waiting_on", state.get("waiting_on")),
        "dependency_status": fields.get("dependency_status",
                                         state.get("dependency_status")),
        "dependency_error": dependency_error or state.get("dependency_error"),
        "admission_status": fields.get("status"),
        "holder": fields.get("holder"),
        "lease_until": fields.get("lease_until"),
    }


def _structured_status(args, state, run_id, cfg):
    """Cursor-based journal view plus the pure stage/attention projection."""
    try:
        since = max(0, int(args.get("events_since") or 0))
    except (TypeError, ValueError):
        raise RuntimeError("events_since must be a non-negative integer")
    work_id = state.get("work_id")
    log_obj = _event_log(work_id, cfg) if work_id else None
    all_events = []
    if log_obj is not None:
        try:
            all_events = log_obj.read_since(0)
        except Exception:
            all_events = []
    result_doc = None
    if log_obj is not None:
        try:
            result_doc = log_obj.read_result()
        except Exception:
            result_doc = None
    run = None
    try:
        from .store import find_run
        run = find_run(run_id, cfg)[0]
    except Exception:
        run = None
    projection = events_mod.project(run, state, all_events, result_doc)
    outcome_pending = (state.get("outcome_pending_exit")
                       or (state.get("status") == "running"
                           and (projection["terminal"] or projection["question"])
                           and job_process_active(state, run_id, cfg)))
    if outcome_pending:
        current_attempt = max(
            (i for i, event in enumerate(all_events)
             if event.get("type") == "admitted"), default=-1)
        for index in range(current_attempt + 1, len(all_events)):
            event = all_events[index]
            if (event.get("type") in ("needs_input", "result", "failed")
                    or (event.get("payload") or {}).get("status") == "needs_input"):
                all_events = all_events[:index]
                break
        projection = events_mod.project(None, state, [], None)
        projection["stage"] = "running"
    fresh = [event for event in all_events
             if int(event.get("seq") or 0) > since]
    next_seq = 0
    if outcome_pending:
        next_seq = max([since] + [int(event.get("seq") or 0)
                                  for event in all_events])
    elif log_obj is not None:
        try:
            next_seq = log_obj.next_seq()
        except Exception:
            next_seq = 0
    payload = {
        "events": fresh,
        "next_seq": next_seq,
        "stage": projection["stage"],
        "attention": projection["attention"],
        "question": projection["question"],
        "options": projection["options"],
        "next_action": projection["next_action"],
        "terminal": projection["terminal"],
        "result": projection["result"],
    }
    if work_id:
        payload["work_id"] = work_id
    payload["run_id"] = run_id
    payload.update(_admission_status_fields(cfg, run_id, state))
    # P2-3: the reservation view is part of the structured status contract.
    # The plain (no events_since) text response stays byte-for-byte compatible.
    payload["cost"] = (run or {}).get("cost_ledger")
    pipe = (run or {}).get("pipeline") or {}
    payload["pipeline"] = pipe
    payload["write_set"] = pipe.get("write_set") or []
    payload["pipeline_slot"] = pipe.get("slot") or "base"
    payload["base_commit"] = pipe.get("base_commit")
    payload["install_status"] = ((pipe.get("install") or {}).get("status")
                                 or "n/a")
    if (run or {}).get("admission_overrun"):
        payload["admission_overrun"] = run.get("admission_overrun")
    # P3-2: reviewer token usage and per-round cost are part of the structured
    # status contract, so callers need not parse the run record.
    run = run or {}
    # Whole-job deadline: 0 is an explicit "unlimited", never "unset".
    payload["job_max_seconds"] = run.get("job_max_seconds")
    payload["job_max_seconds_display"] = run.get("job_max_seconds_display")
    rounds_view = []
    for item in run.get("review_rounds") or []:
        if not isinstance(item, dict):
            continue
        rounds_view.append({
            "round": item.get("round"),
            "kind": item.get("kind"),
            "tokens_in": item.get("tokens_in"),
            "cache_read_tokens": item.get("cache_read_tokens"),
            "tokens_out": item.get("tokens_out"),
            "total_tokens": item.get("total_tokens"),
            "usage": item.get("usage"),
            "models": item.get("models"),
            "cost": item.get("cost"),
            "cost_known": item.get("cost_known"),
            "status": item.get("status"),
        })
    payload["reviewer_usage"] = run.get("reviewer_usage") or {}
    # Mixed-team live state (3.15.1 A.3/R4a-2 item 4): per-worker vendor,
    # agents, last tool, sessions and unfinished slices, persisted while
    # workers run (not only after the join), so status shows each worker.
    payload["workers_status"] = run.get("workers_status") or []
    payload["worker_resume"] = run.get("worker_resume") or []
    payload["unfinished_slices"] = run.get("unfinished_slices") or []
    payload["vendor_pids"] = run.get("vendor_pids") or []
    payload["review_rounds"] = rounds_view
    # Per-vendor token/cost split (3.15.0): same shape as the run record's
    # model_usage aggregate, so callers need not open the run record.
    payload["model_usage"] = run.get("model_usage") or {}
    # Per-vendor usage/cost split (3.15.1 A.3); derived from the model_usage
    # rollup when the run record predates the fields.
    usage_by_vendor, cost_by_vendor = _vendor_split_fields(run)
    payload["usage_by_vendor"] = usage_by_vendor or {}
    payload["cost_by_vendor"] = cost_by_vendor or {}
    if run.get("reviewer_preflight"):
        payload["reviewer_preflight"] = run.get("reviewer_preflight")
    try:
        from . import health as health_mod
        board = health_mod.HealthBoard(cfg.state_dir)
        payload["health"] = board.snapshot().get("components") or {}
    except Exception:
        payload["health"] = {}
    return payload


def _vendor_split_fields(run):
    """Return ``(usage_by_vendor, cost_by_vendor)`` for a run record (A.3).

    Explicit run-record fields win; otherwise the split is derived from the
    ``model_usage`` rollup so a multi-vendor run always carries per-vendor
    usage and cost.  A vendor with unknown cost maps to ``None`` — never a
    silent 0.
    """
    run = run if isinstance(run, dict) else {}
    usage = run.get("usage_by_vendor")
    cost = run.get("cost_by_vendor")
    if not usage or not cost:
        try:
            from . import model_usage as _model_usage
            derived_usage, derived_cost = _model_usage.usage_cost_by_vendor(
                run.get("model_usage"))
        except Exception:
            derived_usage, derived_cost = {}, {}
        usage = usage or derived_usage
        cost = cost or derived_cost
    return usage or {}, cost or {}


def tool_status(args, cfg=None):
    """Job status plus an explicit warning when the boundary is opted out."""
    cfg = cfg or load_config()
    warning = safety.sandbox_config_warning(cfg)
    try:
        text = _tool_status_impl(args, cfg)
    except RuntimeError as exc:
        # The warning is about the configured boundary, not the run: surface
        # it on the error path too (an unknown id must not hide the opt-out).
        if warning and warning not in str(exc):
            raise RuntimeError("%s\n%s" % (warning, exc))
        raise
    if isinstance(text, dict):
        if warning:
            text = dict(text)
            text.setdefault("sandbox_warning", warning)
        return text
    if warning and text:
        return "%s\n%s" % (warning, text)
    return text


def _tool_status_impl(args, cfg=None):
    cfg = cfg or load_config()
    jobs_dir = Path(cfg.jobs_dir)
    run_id = (args.get("run_id") or "").strip()
    if run_id and not _valid_run_id(run_id):
        raise RuntimeError("Invalid job id: %r" % run_id)
    if not run_id:
        if not jobs_dir.exists():
            return "No background jobs yet."
        rows = []
        for path in sorted(jobs_dir.glob("*.status.json"), reverse=True)[:10]:
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(state, dict):
                continue
            current_id = path.name.split(".")[0]
            state = observe_job_state(state, current_id, cfg)
            rows.append("- %s | %s | %s | %s | %s" % (
                current_id, state.get("status"), state.get("progress"),
                state.get("updated"), state.get("title")))
        return "Recent background jobs:\n" + "\n".join(rows) if rows else "No background jobs yet."
    path = jobs_dir / (run_id + ".status.json")
    if not path.exists():
        raise RuntimeError("No background job with id %r" % run_id)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return ("[Job %s status record is corrupt or unreadable (%s); job "
                "state is unknown.]" % (run_id, type(exc).__name__))
    if not isinstance(state, dict):
        return ("[Job %s status record is not an object; job state is "
                "unknown.]" % run_id)
    state = observe_job_state(state, run_id, cfg)
    try:
        state.update(_admission_status_fields(cfg, run_id, state))
    except Exception:
        pass
    if "events_since" in args and args.get("events_since") is not None:
        return _structured_status(args, state, run_id, cfg)
    if state.get("dependency_error"):
        raise RuntimeError("Job %s failed: %s"
                           % (run_id, state.get("dependency_error")))
    if state.get("status") == "queued":
        if state.get("waiting_on"):
            return _w1_rewrite_status(
                ("[DeepSeek job ID %s queued at position %d (%s); waiting "
                 "for run %s to finish.]"
                 % (run_id, state.get("queue_position") or 0,
                    state.get("priority_label") or "P1 new build",
                    state.get("waiting_on"))), args, cfg)
        return _w1_rewrite_status(
            ("[DeepSeek job ID %s queued at position %d (%s); waiting for a "
             "free slot.]" % (run_id, state.get("queue_position") or 0,
                              state.get("priority_label") or "P1 new build")),
            args, cfg)
    if state.get("status") == "done":
        return state.get("result", "")
    if state.get("status") == "error":
        raise RuntimeError("Job %s failed: %s" % (run_id, state.get("error")))
    pid = state.get("pid")
    if pid and not _pid_alive(pid) and not state.get("outcome_pending_exit"):
        return ("[Job %s stopped without finishing (last step: %s). The machine may have been "
                "shut down. Start it again.]" % (run_id, state.get("progress")))
    updated = state.get("updated") or ""
    if not pid and updated and not state.get("outcome_pending_exit"):
        try:
            when = dt.datetime.fromisoformat(updated)
            if (dt.datetime.now().astimezone() - when).total_seconds() > 60:
                return ("[Job %s did not start (last step: %s, updated %s).]"
                        % (run_id, state.get("progress"), updated))
        except Exception:
            pass
    return "[Job %s still running: %s (updated %s).]" % (
        run_id, state.get("progress"), state.get("updated"))
