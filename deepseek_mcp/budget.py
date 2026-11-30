"""Whole-job time and cost budget across every Harness phase.

The old per-process limits let a builder, reviewer, revisions and a rescue each
consume a full budget. This object is the single clock/budget the run loop
consults before starting any phase and before a retry.

Python 3.9 compatible; standard library only.
"""

import contextlib
import datetime as dt
import hashlib
import json
import math
import os
import tempfile
import time
import uuid
from pathlib import Path


def _seconds(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _money(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


class JobBudget:
    """A monotonic deadline plus an optional estimated-cost ceiling."""

    def __init__(self, max_seconds=None, max_cost_usd=None, started=None,
                 clock=None):
        self.max_seconds = _seconds(max_seconds)
        self.max_cost_usd = _money(max_cost_usd)
        self._clock = clock or time.monotonic
        self._started = self._clock() if started is None else float(started)
        self.stop_reason = None

    def elapsed(self):
        return round(self._clock() - self._started, 1)

    def remaining_seconds(self):
        if self.max_seconds is None:
            return None
        return round(max(0.0, self.max_seconds - (self._clock() - self._started)), 1)

    def time_exceeded(self):
        remaining = self.remaining_seconds()
        return remaining is not None and remaining <= 0

    def cost_exceeded(self, spent, cost_known=True):
        if self.max_cost_usd is None:
            return False
        if not cost_known or spent is None:
            # An unpriced run cannot be proven under budget. Stop rather than
            # silently overspend; the caller records why.
            return True
        return (0.0 if str(spent).strip().lower() == "subscription" else float(spent)) >= self.max_cost_usd

    def phase_limit(self, requested=None):
        """Cap one process to the remaining whole-job time (never zero-kill)."""
        remaining = self.remaining_seconds()
        if remaining is None:
            return requested
        if remaining <= 0:
            return 0.0
        if requested is None:
            return remaining
        try:
            requested = float(requested)
        except (TypeError, ValueError):
            return remaining
        if requested <= 0:
            return remaining
        return round(min(requested, remaining), 1)

    def snapshot(self, spent=None, cost_known=True):
        remaining = self.remaining_seconds()
        return {
            "max_seconds": self.max_seconds,
            "max_cost_usd": self.max_cost_usd,
            "elapsed_seconds": self.elapsed(),
            "remaining_seconds": remaining,
            "cost_usd": None if spent is None else round(float(spent), 6),
            "cost_known": bool(cost_known),
            "time_exceeded": self.time_exceeded(),
            "cost_exceeded": self.cost_exceeded(spent, cost_known),
            "stop_reason": self.stop_reason,
        }


# ---------------------------------------------------------------------------
# P2-3: cost reservation ledger
# ---------------------------------------------------------------------------

LEDGER_FILENAME = "cost-ledger.json"
LEDGER_LOCK = "cost-ledger.lock"
_LOCK_TIMEOUT = 5.0
_LOCK_STALE_AFTER = 60.0


class BudgetExceeded(RuntimeError):
    """A reservation would take the job or the day over its ceiling."""


class CostUnknown(RuntimeError):
    """A paid phase cannot be priced, so it cannot be admitted under a ceiling."""


class LedgerCorrupt(RuntimeError):
    """The reservation ledger exists but cannot be trusted; fail closed."""


# Conservative phase assumptions. They are deliberately pessimistic: reserving
# too much only delays work, while reserving too little breaks the ceiling.
_TOKENS_IN_PER_MINUTE = 20000
_TOKENS_OUT_PER_MINUTE = 4000
_PHASE_FACTOR = {
    "builder": 1.0,
    "live-wave": 1.0,
    "reviewer": 0.55,
    "review": 0.55,
    "revision": 0.8,
    "rescue": 0.5,
    "finisher": 0.5,
}


def _today(now=None):
    if isinstance(now, dt.datetime):
        return now.astimezone().strftime("%Y-%m-%d")
    if isinstance(now, (int, float)):
        return dt.datetime.fromtimestamp(float(now)).astimezone().strftime(
            "%Y-%m-%d")
    return dt.datetime.now().astimezone().strftime("%Y-%m-%d")


def _operation_suffix(run_id, operation):
    """Stable committed-row suffix for one operation id (no borrowing)."""
    return hashlib.sha256(
        ("%s\0%s" % (run_id, operation)).encode("utf-8")).hexdigest()[:24]


def _iso(now=None):
    if isinstance(now, dt.datetime):
        value = now
        if value.tzinfo is None:
            value = value.astimezone()
        return value.isoformat(timespec="seconds")
    if isinstance(now, (int, float)):
        return dt.datetime.fromtimestamp(float(now)).astimezone().isoformat(
            timespec="seconds")
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _valid_rate(number):
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        return False
    try:
        return math.isfinite(number) and number >= 0
    except OverflowError:
        return False


def _sum_amounts(amounts):
    """Keep finite known charges even when the full sum cannot be represented."""
    total = 0.0
    known = True
    for amount in amounts:
        if not _valid_rate(amount) or not math.isfinite(total + amount):
            known = False
            continue
        total += amount
    return total, known


def _complete_price(value):
    """Required rates and any reasoning rate must be finite and nonnegative."""
    if not isinstance(value, dict):
        return False
    keys = ("hit", "miss", "out")
    if "reasoning" in value:
        keys += ("reasoning",)
    return all(_valid_rate(value.get(key)) for key in keys)


def _price_usage(rates, inputs, cached, output, reasoning):
    """Return the priced subtotal and whether all used buckets had a rate."""
    rates = rates or {}
    subtotal = 0.0
    known = (not (inputs or cached or output or reasoning)
             or all(_valid_rate(rates.get(key)) for key in ("miss", "hit", "out")))
    for tokens, rate in (
        (inputs, rates.get("miss")),
        (cached, rates.get("hit")),
        (output, rates.get("out")),
        (reasoning, rates.get("reasoning", rates.get("out"))),
    ):
        if not tokens:
            continue
        if not _valid_rate(rate):
            known = False
            continue
        try:
            charge = tokens / 1_000_000.0 * rate
        except OverflowError:
            known = False
            continue
        if not math.isfinite(charge + subtotal):
            known = False
            continue
        subtotal += charge
    return subtotal, known


def _prices_for(model, prices=None, allow_partial=False):
    if isinstance(model, dict):
        # A structured target (e.g. a dict model_spec forwarded by the
        # xcheck layer) prices by its model name; a nameless one degrades
        # to unknown, never $0 and never an exception (a dict is unhashable
        # for the `model in table` lookup below).
        try:
            model = model.get("model") or ""
        except Exception:
            model = ""
    table = prices or _default_prices()
    if not isinstance(table, dict):
        return None, str(model or "unknown")
    if model in table:
        values = table[model]
        # A partial mapping must be "unknown", never silently priced as $0 for
        # the missing rate: that would under-reserve and admit an overspend.
        return (values, model) if (
                (allow_partial and isinstance(values, dict))
                or _complete_price(values)) else (
            None, str(model or "unknown"))
    for known, values in table.items():
        if model and str(model).startswith(str(known)):
            return (values, known) if (
                (allow_partial and isinstance(values, dict))
                or _complete_price(values)) else (
                None, known)
    return None, str(model or "unknown")


def _default_prices():
    try:
        from . import api
        return api.HARNESS_PRICES
    except Exception:  # pragma: no cover - standalone import
        return {}


def estimate_phase_cost(model, phase, agent_count=1, max_seconds=None,
                        prices=None):
    """Conservative pre-phase estimate from the local price table.

    Returns ``{"cost_usd", "cost_known", "basis", "model", "phase",
    "agents"}``.  ``cost_known`` is false when the model has no price; the
    caller must then refuse a paid phase that has a ceiling.
    """
    phase_key = str(phase or "builder").strip().lower()
    factor = _PHASE_FACTOR.get(phase_key, 1.0)
    try:
        agents = max(1, int(agent_count or 1))
    except (TypeError, ValueError):
        agents = 1
    seconds = _seconds(max_seconds) or 600.0
    seconds = max(60.0, seconds)
    table, resolved = _prices_for(model, prices)
    basis = {
        "minutes": round(seconds / 60.0, 3),
        "agents": agents,
        "input_tokens_per_agent": int(_TOKENS_IN_PER_MINUTE * seconds / 60.0),
        "cache_read_tokens_per_agent": int(
            _TOKENS_IN_PER_MINUTE * seconds / 60.0 * 0.5),
        "output_tokens_per_agent": int(
            _TOKENS_OUT_PER_MINUTE * seconds / 60.0),
        "phase_factor": factor,
        "prices": table,
    }
    if not table:
        return {
            "cost_usd": None,
            "cost_known": False,
            "basis": basis,
            "model": resolved,
            "phase": phase_key,
            "agents": agents,
        }
    minutes = seconds / 60.0
    input_tokens = _TOKENS_IN_PER_MINUTE * minutes * agents
    cache_tokens = input_tokens * 0.5
    output_tokens = _TOKENS_OUT_PER_MINUTE * minutes * agents
    cost = (
        input_tokens * float(table.get("miss") or 0.0)
        + cache_tokens * float(table.get("hit") or 0.0)
        + output_tokens * float(table.get("out") or 0.0)
    ) / 1000000.0 * factor
    return {
        "cost_usd": round(cost, 6),
        "cost_known": True,
        "basis": basis,
        "model": resolved,
        "phase": phase_key,
        "agents": agents,
    }


def _saved_spend_amount(record):
    return record.get("cost") if isinstance(record, dict) else record


def daily_reconciled_cost(rows, saved_by_run, day):
    """Use dated phase costs and assign only the unallocated run total to its save date."""
    allocated = {}
    incomplete_allocations = set()
    todays_charges = []
    unknown = False
    for row in rows:
        if row.get("phase") == "prior":
            continue
        actual = row.get("actual") or 0.0
        run_id = row.get("run_id")
        allocated[run_id], finite = _sum_amounts((allocated.get(run_id, 0.0), actual))
        if not finite:
            incomplete_allocations.add(run_id)
        if row.get("date") == day:
            todays_charges.append(actual)
            unknown |= not bool(row.get("cost_known"))
    spent_today, finite_spend = _sum_amounts(todays_charges)
    unallocated = []
    for run_id, record in saved_by_run.items():
        if isinstance(record, dict):
            unknown |= record.get("cost_known") is False
        total = _saved_spend_amount(record)
        if total is None:
            continue
        if run_id in incomplete_allocations or not _valid_rate(total):
            unknown = True
            continue
        unallocated.append(max(0.0, total - allocated.get(run_id, 0.0)))
    residual, finite_residual = _sum_amounts(unallocated)
    return residual, spent_today, unknown or not finite_spend or not finite_residual


class CostLedger:
    """Filesystem-backed reservations shared by concurrent jobs.

    Daily admission is ``settled_today + active_reservations_today + estimate``.
    Settled costs normally also land in the append-only spend ledger when the
    run is saved; callers pass their current settled total as ``spent_today`` to
    avoid double counting.
    """

    def __init__(self, state_dir, clock=None, ttl=900):
        raw = state_dir if state_dir is not None else "~/DeepSeek-MCP/state"
        self.state_dir = Path(os.path.expanduser(str(raw)))
        self.path = self.state_dir / LEDGER_FILENAME
        self.lock_path = self.state_dir / LEDGER_LOCK
        self.clock = clock or _epoch
        try:
            self.ttl = max(1, int(ttl))
        except (TypeError, ValueError):
            self.ttl = 900

    # -- locking ---------------------------------------------------------
    @contextlib.contextmanager
    def _locked(self):
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(str(self.state_dir), 0o700)
        except OSError:
            pass
        deadline = _epoch() + _LOCK_TIMEOUT
        fd = None
        owned = False
        while True:
            try:
                fd = os.open(str(self.lock_path),
                             os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                owned = True
                break
            except FileExistsError:
                stale = False
                try:
                    stale = (_epoch() - self.lock_path.stat().st_mtime
                             > _LOCK_STALE_AFTER)
                except OSError:
                    stale = False
                if stale:
                    try:
                        self.lock_path.unlink()
                    except OSError:
                        pass
                    continue
                if _epoch() >= deadline:
                    raise TimeoutError("Timed out locking %s" % self.path)
                _sleep(0.01)
            except OSError as exc:
                raise TimeoutError(
                    "cannot create cost-ledger lock %s: %s" % (self.lock_path, exc))
        try:
            if fd is not None:
                try:
                    os.write(fd, json.dumps({"pid": os.getpid()}).encode())
                    os.close(fd)
                except OSError:
                    pass
                fd = None
            yield
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if owned:
                try:
                    self.lock_path.unlink()
                except OSError:
                    pass

    # -- state -----------------------------------------------------------
    def _blank(self):
        return {"version": 1, "updated": _iso(self.clock()),
                "reservations": {}, "committed": {}}

    def load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self._blank()
        except Exception as exc:
            raise LedgerCorrupt(
                "cannot read cost ledger %s: %s" % (self.path, exc))
        if not isinstance(data, dict):
            raise LedgerCorrupt("cost ledger %s is not an object" % self.path)
        if not isinstance(data.get("reservations"), dict):
            data["reservations"] = {}
        if not isinstance(data.get("committed"), dict):
            data["committed"] = {}
        return data

    def _write(self, data):
        data["version"] = 1
        data["updated"] = _iso(self.clock())
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=True, sort_keys=True,
                             indent=2).encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".cost-", suffix=".tmp",
                                   dir=str(self.state_dir))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, str(self.path))
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
        try:
            os.chmod(str(self.path), 0o600)
        except OSError:
            pass

    @staticmethod
    def _active(reservations, now_ts):
        active = {}
        for key, item in (reservations or {}).items():
            if not isinstance(item, dict):
                continue
            try:
                expires = float(item.get("expires_ts") or 0)
            except (TypeError, ValueError):
                expires = 0
            if expires and expires <= now_ts:
                owner = item.get("live_owner") or {}
                if not owner:
                    continue
                from . import platforms
                pid = owner.get("pid")
                if not platforms.pid_alive(pid):
                    continue
                current_start = platforms.proc_start_time(pid)
                if current_start and owner.get("started") and current_start != owner["started"]:
                    continue
            active[key] = item
        return active

    def reclaim(self, now=None):
        """Drop reservations whose lease expired; return the number removed."""
        now_ts = float(now) if isinstance(now, (int, float)) else self.clock()
        with self._locked():
            data = self.load()
            reservations = data.get("reservations") or {}
            active = self._active(reservations, now_ts)
            removed = len(reservations) - len(active)
            if removed:
                data["reservations"] = active
                self._write(data)
            return removed

    # -- admission -------------------------------------------------------
    def reserve(self, run_id, phase, estimate, ttl=None, cost_known=True,
                job_limit=None, daily_limit=None, spent_today=0.0, now=None,
                allow_overrun=False, settled_run_ids=None, builder_cost_floor=None, saved_costs=None, live_owner=None):
        """Reserve an estimate; raise when a ceiling would be exceeded.

        ``spent_today`` is settled spend already recorded elsewhere today.
        ``allow_overrun`` is used only for a run's *first* paid phase to keep
        the 3.8.0 promise that the already-started builder is not refused by a
        ceiling it may finish under; the oversized estimate is still recorded,
        so a concurrent job sees it and every later phase is admitted strictly.
        An unknown cost is never allowed over a ceiling.
        """
        run_id = str(run_id)
        phase = str(phase or "builder")
        cost_known = bool(cost_known) and estimate is not None
        try:
            value = float(estimate) if estimate is not None else 0.0
        except (TypeError, ValueError):
            value = 0.0
        if value < 0:
            value = 0.0
        job_limit = _money(job_limit)
        daily_limit = _money(daily_limit)
        lease = self.ttl if ttl is None else max(1, int(ttl))
        with self._locked():
            now_ts = float(now) if isinstance(now, (int, float)) else self.clock()
            day = _today(now if now is not None else now_ts)
            clock_date = now if isinstance(now, dt.datetime) else dt.datetime.fromtimestamp(now_ts).astimezone()
            saved_by_run = saved_costs(clock_date) if daily_limit is not None and saved_costs else None
            base_spent = (sum(float(value or 0.0) for value in saved_by_run.values())
                          if saved_by_run is not None else
                          _call_spent(spent_today, now) if daily_limit is not None else 0.0)
            data = self.load()
            reservations = self._active(data.get("reservations") or {},
                                        now_ts)
            data["reservations"] = reservations
            # Reservations stack: two outstanding reservations of the same
            # run/phase are real cumulative spend (tests/test_p2_cost.py).
            # C.2's self-reservation double-count is fixed at the admission
            # seam instead (admission.drop_own_reservations / reserve_cost).
            if (job_limit is not None or daily_limit is not None) and not cost_known:
                self._write(data)
                raise CostUnknown(
                    "cannot price phase %s for run %s; a cost ceiling is set, "
                    "so the phase is refused" % (phase, run_id))
            run_reserved = sum(
                float(item.get("estimate") or 0.0)
                for item in reservations.values()
                if str(item.get("run_id")) == run_id)
            builder_reservations = [
                item for item in reservations.values()
                if str(item.get("run_id")) == run_id and item.get("phase") == "builder"]
            if builder_cost_floor and (job_limit is not None or daily_limit is not None):
                active_builders = [item for item in builder_reservations
                                   if daily_limit is None or item.get("date") == day]
                if not active_builders:
                    raise CostUnknown("retry requires an active builder reservation for the current budget period")
                builder_reservations = active_builders
            builder_reserved = sum(float(item.get("estimate") or 0.0)
                                   for item in builder_reservations)
            builder_adjustment = max(0.0, (builder_cost_floor or 0.0) - builder_reserved)
            if builder_adjustment and builder_reservations:
                builder = builder_reservations[0]
                builder["estimate"] = round(float(builder.get("estimate") or 0.0)
                                            + builder_adjustment, 6)
            run_reserved += builder_adjustment
            run_committed = sum(
                float(item.get("actual") or 0.0)
                for item in (data.get("committed") or {}).values()
                if str(item.get("run_id")) == run_id)
            run_unknown = any(
                not bool(item.get("cost_known"))
                for item in list((data.get("committed") or {}).values())
                + list(reservations.values())
                if str(item.get("run_id")) == run_id)
            if (job_limit is not None or daily_limit is not None) and run_unknown:
                self._write(data)
                raise CostUnknown(
                    "run %s already has an unknown committed or reserved "
                    "cost; no paid phase can be admitted under a ceiling"
                    % run_id)
            over_limit = (
                job_limit is not None
                and run_committed + run_reserved + value > job_limit + 1e-9)
            if over_limit and not (allow_overrun and run_committed <= 0
                                   and run_reserved <= 0):
                self._write(data)
                raise BudgetExceeded(
                    "job ceiling %.6f would be exceeded: committed=%.6f "
                    "reserved=%.6f estimate=%.6f"
                    % (job_limit, run_committed, run_reserved, value))
            if daily_limit is not None:
                daily_reserved = sum(
                    float(item.get("estimate") or 0.0)
                    for item in reservations.values()
                    if str(item.get("date")) == day)
                builder_reserved_today = sum(
                    float(item.get("estimate") or 0.0)
                    for item in builder_reservations if str(item.get("date")) == day)
                daily_reserved += max(0.0, (builder_cost_floor or 0.0) - builder_reserved_today)
                # ``reflected`` is set by store.save_run only after the run's
                # cost reached the spend ledger. Per-row (not per-run) so a
                # later phase of the same run is still counted.
                committed_rows = list((data.get("committed") or {}).values())
                if saved_by_run is not None:
                    base_spent, daily_committed, committed_unknown = daily_reconciled_cost(
                        committed_rows, saved_by_run, day)
                else:
                    daily_rows = [row for row in committed_rows
                                  if row.get("date") == day and not row.get("reflected")
                                  and row.get("phase") != "prior"]
                    daily_committed = sum(float(row.get("actual") or 0.0) for row in daily_rows)
                    committed_unknown = any(not row.get("cost_known") for row in daily_rows)
                daily_active = [
                    item for item in reservations.values()
                    if str(item.get("date")) == day]
                if committed_unknown or any(not bool(item.get("cost_known"))
                                            for item in daily_active):
                    self._write(data)
                    raise CostUnknown(
                        "today's committed or reserved ledger contains an "
                        "unknown cost; no paid phase can be admitted under a "
                        "daily ceiling")
                if (base_spent + daily_reserved + daily_committed + value
                        > daily_limit + 1e-9):
                    self._write(data)
                    raise BudgetExceeded(
                        "daily ceiling %.6f would be exceeded: spent=%.6f "
                        "reserved_today=%.6f estimate=%.6f"
                        % (daily_limit, base_spent, daily_reserved, value))
            reservation = {
                "id": "res-" + uuid.uuid4().hex[:12],
                "run_id": run_id,
                "phase": phase,
                "estimate": (None if estimate is None else round(value, 6)),
                "cost_known": cost_known,
                "created": _iso(now_ts),
                "created_ts": now_ts,
                "expires_ts": now_ts + lease,
                "date": day,
            }
            reservation["overrun"] = bool(
                over_limit and allow_overrun and run_committed <= 0
                and run_reserved <= 0)
            if live_owner:
                reservation["live_owner"] = dict(live_owner)
            reservations[reservation["id"]] = reservation
            data["reservations"] = reservations
            self._write(data)
            return dict(reservation)

    def record_committed(self, run_id, actual, phase="prior",
                         cost_known=True, now=None):
        """Seed a settled cost that predates this attempt (resume/restart).

        Keyed by run id + phase so a repeated call cannot double-count.
        """
        run_id = str(run_id)
        now_ts = float(now) if isinstance(now, (int, float)) else self.clock()
        try:
            value = float(actual) if actual is not None else 0.0
        except (TypeError, ValueError):
            value = 0.0
        cost_known = bool(cost_known) and actual is not None
        entry_id = "com-prior-%s-%s" % (run_id, str(phase or "prior"))
        with self._locked():
            data = self.load()
            committed = data.get("committed") or {}
            entry = {
                "id": entry_id,
                "run_id": run_id,
                "phase": str(phase or "prior"),
                "actual": round(max(0.0, value), 6),
                "cost_known": cost_known,
                "settled_at": _iso(now_ts),
                "date": _today(now_ts),
            }
            committed[entry_id] = entry
            data["committed"] = committed
            self._write(data)
            return dict(entry)

    def mark_reflected(self, run_id, total=None, now=None, append_spend=None):
        """Mark committed rows whose cost reached the spend ledger.

        ``total`` is the run's recorded cost at this save. Only rows covered by
        that total are marked, oldest first, so a row committed just before the
        save but not included in the total stays counted. ``None`` preserves
        the old all-rows behaviour for callers that cannot supply a total.
        """
        run_id = str(run_id)
        try:
            with self._locked():
                data = self.load()
                if append_spend is not None and not append_spend():
                    return 0
                committed = data.get("committed") or {}
                rows = [item for item in committed.values()
                        if str(item.get("run_id")) == run_id]
                rows.sort(key=lambda item: (str(item.get("settled_at") or ""),
                                            str(item.get("id") or "")))
                budget = None
                if total is not None:
                    try:
                        already = sum(float(item.get("actual") or 0.0)
                                      for item in rows if item.get("reflected"))
                        budget = max(0.0, float(total) - already)
                    except (TypeError, ValueError):
                        budget = None
                changed = 0
                for item in rows:
                    if item.get("reflected"):
                        continue
                    if not bool(item.get("cost_known")):
                        # An unknown row must stay visible to daily admission
                        # and preflight even after a run save with total 0.0.
                        continue
                    actual = float(item.get("actual") or 0.0)
                    if budget is not None and actual > budget + 1e-9:
                        break
                    item["reflected"] = True
                    changed += 1
                    if budget is not None:
                        budget -= actual
                if changed:
                    self._write(data)
                return changed
        except Exception:
            return 0

    def settle(self, run_id, actual, phase=None, cost_known=True, now=None,
               operation_id=None, reservation_id=None):
        """Release matching reservations and record the actual spend once.

        ``operation_id`` is the idempotency key for the paid attempt (callers
        pass the reservation id).  A repeated settlement of the same operation
        returns the existing committed row instead of appending another one.
        With no reservation left (a TTL reclaim or a restart) the deterministic
        fallback still updates one row rather than double-counting.
        """
        run_id = str(run_id)
        now_ts = float(now) if isinstance(now, (int, float)) else self.clock()
        try:
            value = float(actual) if actual is not None else 0.0
        except (TypeError, ValueError):
            value = 0.0
        value = round(max(0.0, value), 6)
        cost_known = bool(cost_known) and actual is not None
        operation = None if operation_id is None else str(operation_id)
        with self._locked():
            data = self.load()
            committed = data.get("committed") or {}
            # Fast path: this attempt was already settled. No reservation may
            # remain, so keying only on the live reservation would double-add.
            if operation is not None:
                for item in committed.values():
                    if (str(item.get("run_id")) == run_id
                            and str(item.get("operation_id")) == operation):
                        return {"actual": float(item.get("actual") or 0.0),
                                "cost_known": bool(item.get("cost_known")),
                                "released": 0, "idempotent": True,
                                "committed": dict(item)}
            reservations = data.get("reservations") or {}
            released = []
            for key, item in list(reservations.items()):
                if reservation_id is not None and str(key) != str(reservation_id):
                    continue
                if str(item.get("run_id")) != run_id:
                    continue
                if phase is not None and str(item.get("phase")) != str(phase):
                    continue
                released.append((key, item))
                reservations.pop(key, None)
            data["reservations"] = reservations
            entries = []
            if released:
                # One committed row per reservation, keyed by the reservation
                # id: a repeated settle can never double-count.
                share = value / float(len(released))
                for key, item in released:
                    entry = {
                        "id": "com-" + str(key),
                        "run_id": run_id,
                        "phase": str(item.get("phase") or phase or "phase"),
                        "actual": round(share, 6),
                        "cost_known": cost_known,
                        "settled_at": _iso(now_ts),
                        "date": _today(now_ts),
                        "operation_id": operation or str(key),
                    }
                    committed[entry["id"]] = entry
                    entries.append(entry)
                # Remove exactly this operation's stale fallback row, if an
                # older build left one behind.  Never sweep every same-phase
                # unmatched row: those can be distinct real operations.
                if operation is not None:
                    stale = "com-unmatched-%s-%s" % (
                        run_id, _operation_suffix(run_id, operation))
                    old = committed.get(stale)
                    if isinstance(old, dict) and not old.get("reflected"):
                        committed.pop(stale, None)
            if not released:
                if operation is not None:
                    # Settlement identity is decisive.  With a named
                    # operation and no exact prior row, write that operation's
                    # own deterministic row even if another operation already
                    # committed in the same phase (TTL reclaim/restart).  The
                    # old fallback borrowed the other row and silently lost
                    # this operation's spend.
                    suffix = _operation_suffix(run_id, operation)
                    entry = {
                        "id": "com-op-%s-%s" % (run_id, suffix),
                        "run_id": run_id,
                        "phase": str(phase or "phase"),
                        "actual": value,
                        "cost_known": cost_known,
                        "settled_at": _iso(now_ts),
                        "date": _today(now_ts),
                        "operation_id": operation,
                    }
                    committed[entry["id"]] = entry
                    entries.append(entry)
                else:
                    # Legacy path: no idempotency key.  Reconcile a repeat
                    # against an existing row for this run/phase, or write the
                    # deterministic date-scoped fallback row once.
                    candidates = [
                        item for item in committed.values()
                        if str(item.get("run_id")) == run_id
                        and str(item.get("phase")) == str(phase or "phase")
                        and str(item.get("id") or "").startswith(
                            ("com-res-", "com-unmatched-", "com-op-"))]
                    if candidates:
                        entry = sorted(
                            candidates,
                            key=lambda item: str(item.get("settled_at") or ""))[-1]
                        entry["actual"] = value
                        entry["cost_known"] = cost_known
                        entry["settled_at"] = _iso(now_ts)
                        committed[entry["id"]] = entry
                        entries.append(entry)
                    else:
                        suffix = "%s-%s" % (str(phase or "phase"),
                                            _today(now_ts))
                        entry = {
                            "id": "com-unmatched-%s-%s" % (run_id, suffix),
                            "run_id": run_id,
                            "phase": str(phase or "phase"),
                            "actual": value,
                            "cost_known": cost_known,
                            "settled_at": _iso(now_ts),
                            "date": _today(now_ts),
                            "operation_id": "unmatched",
                        }
                        committed[entry["id"]] = entry
                        entries.append(entry)
            data["committed"] = committed
            self._write(data)
            return {"actual": value,
                    "cost_known": cost_known,
                    "released": len(released),
                    "idempotent": False,
                    "committed": dict(entries[0]) if entries else None}

    def release(self, run_id, phase=None, reservation_id=None):
        run_id = str(run_id)
        with self._locked():
            data = self.load()
            reservations = data.get("reservations") or {}
            removed = 0
            for key, item in list(reservations.items()):
                if reservation_id is not None and str(key) != str(reservation_id):
                    continue
                if str(item.get("run_id")) != run_id:
                    continue
                if phase is not None and str(item.get("phase")) != str(phase):
                    continue
                reservations.pop(key, None)
                removed += 1
            data["reservations"] = reservations
            self._write(data)
            return removed

    # -- views -----------------------------------------------------------
    def snapshot(self, run_id=None, limit=None, estimated=0.0, cost_known=True,
                 now=None):
        """Return the ceiling/estimate/reserved/committed view."""
        now_ts = float(now) if isinstance(now, (int, float)) else self.clock()
        data = self.load()
        reservations = self._active(data.get("reservations") or {}, now_ts)
        committed = data.get("committed") or {}
        try:
            estimated = float(estimated or 0.0)
        except (TypeError, ValueError):
            estimated = 0.0
        reserved, reserved_known = _sum_amounts(
            item.get("estimate") or 0.0 for item in reservations.values()
            if run_id is None or str(item.get("run_id")) == str(run_id))
        spent, spent_known = _sum_amounts(
            item.get("actual") or 0.0 for item in committed.values()
            if run_id is None or str(item.get("run_id")) == str(run_id))
        known = bool(cost_known) and reserved_known and spent_known
        known = known and all(
            bool(item.get("cost_known"))
            for item in reservations.values()
            if run_id is None or str(item.get("run_id")) == str(run_id))
        known = known and all(
            bool(item.get("cost_known"))
            for item in committed.values()
            if run_id is None or str(item.get("run_id")) == str(run_id))
        limit = _money(limit)
        if limit is None:
            available = None
        else:
            available = round(max(0.0, limit - spent - reserved - estimated), 6)
        return {
            "limit": limit,
            "estimated": round(estimated, 6),
            "reserved": round(reserved, 6),
            "committed": round(spent, 6),
            "available": available,
            "cost_known": known,
        }

    def daily_total(self, spent_today=0.0, now=None, include_committed=False):
        """Settled base + active reservations today (+ committed when asked)."""
        now_ts = float(now) if isinstance(now, (int, float)) else self.clock()
        day = _today(now if now is not None else now_ts)
        base = _call_spent(spent_today, now)
        data = self.load()
        reservations = self._active(data.get("reservations") or {}, now_ts)
        amounts = [base] + [
            item.get("estimate") or 0.0 for item in reservations.values()
            if str(item.get("date")) == day]
        if include_committed:
            amounts.extend(item.get("actual") or 0.0
                           for item in (data.get("committed") or {}).values()
                           if str(item.get("date")) == day)
        subtotal, _ = _sum_amounts(amounts)
        return round(subtotal, 6)

    def check_live(self, run_id, phase, observed_cost, limit):
        """Whether an observed live cost may continue under the job ceiling.

        This is a whole-job view: every active reservation for the run is
        counted, not only the phase being observed.  It is deliberately
        conservative; the enforced path is :class:`LiveCostGuard`.
        """
        limit = _money(limit)
        if limit is None:
            return True, None
        data = self.load()
        active = self._active(data.get("reservations") or {}, self.clock())
        reserved = sum(float(item.get("estimate") or 0.0)
                       for item in active.values()
                       if str(item.get("run_id")) == str(run_id))
        committed_rows = [item for item in
                          (data.get("committed") or {}).values()
                          if str(item.get("run_id")) == str(run_id)]
        active_rows = [item for item in active.values()
                       if str(item.get("run_id")) == str(run_id)]
        committed = sum(float(item.get("actual") or 0.0)
                        for item in committed_rows)
        known = all(bool(item.get("cost_known"))
                    for item in committed_rows + active_rows)
        try:
            observed = (0.0 if str(observed_cost or 0.0).strip().lower() == "subscription" else float(observed_cost or 0.0))
        except (TypeError, ValueError):
            observed = 0.0
        remaining = round(limit - observed - reserved - committed, 6)
        if not known:
            return False, remaining
        return (observed + reserved + committed <= limit + 1e-9), remaining


class LiveCostGuard:
    """Accumulate priced usage events and flag a boundary-safe stop.

    Enforcement is whole-job: ``prior_committed`` is spend already settled by
    earlier phases, and the phase estimate is a reserve that is consumed as
    observed usage arrives.  The projected total is therefore
    ``prior_committed + observed + max(0, reserved - observed)``, i.e.
    ``prior_committed + max(observed, reserved)``.  Adding the full reserve on
    top of observed usage (the old behaviour) both over- and under-counted
    depending on the phase.

    With no usage event the guard reports ``observable=False``: no live cost
    cap is claimed and the caller falls back to reserve-at-admission /
    settle-at-exit.
    """

    def __init__(self, limit=None, reserved=0.0, model=None, prices=None,
                 prior_committed=0.0, prior_known=True):
        self.limit = _money(limit)
        self.reserved = max(0.0, float(reserved or 0.0))
        self.model = model
        self.prices = prices
        try:
            self.prior_committed = max(0.0, float(prior_committed or 0.0))
        except (TypeError, ValueError):
            self.prior_committed = 0.0
        self.prior_known = bool(prior_known)
        self.observed_usd = 0.0
        self.events = 0
        self.observable = False
        self.cost_known = True
        self.exceeded = False
        self.reason = None
        try:
            import threading as _threading_mod
            self._lock = _threading_mod.Lock()
        except Exception:
            self._lock = None

    def projected_usd(self):
        """Whole-job projection used for the ceiling decision."""
        remaining = max(0.0, self.reserved - self.observed_usd)
        return self.prior_committed + self.observed_usd + remaining

    def observe(self, usage, model=None, prices=None, actual_cost=None):
        """Add a usage event using its own price table when supplied."""
        lock = self.__dict__.get("_lock")
        if lock is None:
            return self._observe_inner(usage, model, prices, actual_cost)
        with lock:
            return self._observe_inner(usage, model, prices, actual_cost)

    def _observe_inner(self, usage, model=None, price_override=None, actual_cost=None):
        """Add one usage event; return True when the next boundary must stop."""
        if not isinstance(usage, dict):
            return False
        inp = _num(usage, ("inputTokens", "input_tokens", "prompt_tokens",
                           "uncachedInputTokens"))
        cache = _num(usage, ("cacheReadTokens", "cache_read_tokens",
                             "prompt_cache_hit_tokens", "cached_input_tokens",
                             "cache_write_input_tokens"))
        out = _num(usage, ("outputTokens", "output_tokens",
                           "completion_tokens"))
        reasoning = _num(usage, ("reasoning_tokens",))
        try:
            actual_cost = float(actual_cost)
        except (TypeError, ValueError, OverflowError):
            actual_cost = None
        if not _valid_rate(actual_cost):
            actual_cost = None
        incomplete = bool(usage.get("incomplete"))
        if not (inp or cache or out or reasoning or incomplete) and actual_cost is None:
            return False
        self.events += 1
        self.observable = True
        table = self.prices if price_override is None else price_override
        rates, _ = _prices_for(model or self.model, table, allow_partial=True)
        if actual_cost is not None:
            subtotal, known = actual_cost, True
        else:
            subtotal, known = _price_usage(rates, inp, cache, out, reasoning)
            known = known and not incomplete
        if math.isfinite(self.observed_usd + subtotal):
            self.observed_usd += subtotal
        else:
            known = False
        self.cost_known = self.cost_known and self.prior_known and known
        if self.limit is not None and not self.cost_known:
            self.exceeded = True
            self.reason = "some live or prior usage could not be priced"
            return True
        if self.limit is not None and self.projected_usd() > self.limit + 1e-9:
            self.exceeded = True
            self.reason = (
                "prior committed $%.6f + live usage $%.6f + remaining reserve "
                "$%.6f exceeds job ceiling $%.6f"
                % (self.prior_committed, self.observed_usd,
                   max(0.0, self.reserved - self.observed_usd), self.limit))
        return self.exceeded


def _num(container, names):
    # Sum every spelling present: one vendor event can split one quantity
    # across two keys (Codex reports cache reads as ``cached_input_tokens``
    # AND cache writes as ``cache_write_input_tokens``).  Adapters emit a
    # single spelling per quantity, so summing never double-counts one
    # vendor's tokens the way first-hit silently dropped the second half.
    if not isinstance(container, dict):
        return 0
    total = 0
    for name in names:
        value = container.get(name)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) or (
                isinstance(value, str) and value.strip().isdigit()):
            try:
                total += max(0, int(value))
            except (ValueError, OverflowError):
                continue
    return total


def _call_spent(spent_today, now):
    """Accept a number or a zero-/one-argument callable; never raise."""
    if not callable(spent_today):
        try:
            return float(spent_today or 0.0)
        except (TypeError, ValueError):
            return 0.0
    for args in ((now,), ()):
        try:
            return float(spent_today(*args))
        except TypeError:
            continue
        except Exception:
            return 0.0
    return 0.0


def _epoch():
    return time.time()


def _sleep(seconds):
    time.sleep(seconds)
