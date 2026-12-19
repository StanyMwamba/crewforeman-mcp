"""Daily estimated-spend tracking and optional alert/limit enforcement.

Spend is read from the append-only daily ledger in the state directory.  If
that ledger is missing, it is rebuilt once from saved run records (the v3.0
behaviour).  Only estimated costs are available; this is a guardrail, not
billing.
"""

import datetime as dt

from . import ledger
from . import model_usage as model_usage_mod

DEFAULT_ALERT_USD = 25.0


def today_key(now=None):
    return (now or dt.datetime.now().astimezone()).strftime("%Y-%m-%d")


def spend_today(cfg, now=None):
    """Sum estimated USD for runs created today (unknown-cost runs ignored)."""
    return ledger.spend_today(cfg, now=now)


def _reserved_today(cfg, now=None, reservation_ledger=None, saved_by_run=None):
    """Active cost reservations for today (P2-3), best effort.

    Reservations are money that a concurrent job has already committed to
    spend; the daily preflight must count them or two jobs can jointly pass the
    same check.
    """
    try:
        from . import budget
        ledger = reservation_ledger or budget.CostLedger(
            getattr(cfg, "state_dir", None),
            ttl=getattr(cfg, "cost_reservation_ttl_seconds", 900))
        day = today_key(now)
        data = ledger.load()
        active = ledger._active(data.get("reservations") or {}, ledger.clock())
        reserved, reserved_known = budget._sum_amounts(
            item.get("estimate") or 0.0 for item in active.values()
            if str(item.get("date")) == day)
        committed_rows = list((data.get("committed") or {}).values())
        residual, committed, unknown_commitment = budget.daily_reconciled_cost(
            committed_rows, saved_by_run or {}, day)
        spent, spent_known = budget._sum_amounts((committed, residual))
        unknown = unknown_commitment or not spent_known or not reserved_known or any(
            not item.get("cost_known") for item in active.values() if str(item.get("date")) == day)
        return round(spent, 6), round(reserved, 6), unknown
    except Exception:
        # A corrupt/unreadable reservation ledger cannot prove headroom.
        spent, _ = budget._sum_amounts(
            budget._saved_spend_amount(entry) for entry in (saved_by_run or {}).values())
        return spent, 0.0, True


def budget_state(cfg, now=None, model_usage=None):
    """Daily spend state; ``model_usage`` adds the per-vendor ``by_vendor``.

    The optional ``model_usage`` aggregate (the dict ``model_usage.build_model_usage``
    / ``ModelUsage.finish`` returns) contributes a ``by_vendor`` rollup to the
    payload.  All pre-existing keys are unchanged.
    """
    from . import budget
    reservation_ledger = budget.CostLedger(getattr(cfg, "state_dir", None))
    try:
        with reservation_ledger._locked():
            now = now or dt.datetime.now().astimezone()
            saved = ledger.daily_cost_entries(cfg, now)
            spent, reserved, reserved_unknown = _reserved_today(cfg, now, reservation_ledger, saved)
    except Exception:
        saved = ledger.daily_cost_entries(cfg, now)
        spent, _ = budget._sum_amounts(
            budget._saved_spend_amount(entry) for entry in saved.values())
        reserved, reserved_unknown = 0.0, True
    effective, effective_known = budget._sum_amounts((spent, reserved))
    effective = round(effective, 6)
    reserved_unknown |= not effective_known
    # Alert is warning-only and never blocks; explicit None disables it.
    alert = getattr(cfg, "daily_alert_usd", DEFAULT_ALERT_USD)
    limit = cfg.daily_limit_usd
    alert_crossed = alert is not None and effective >= float(alert)
    limit_reached = (limit is not None
                     and (reserved_unknown or effective >= float(limit)))
    warning = None
    if limit_reached and reserved_unknown:
        warning = ("[Daily limit cannot be verified: an unknown committed or "
                   "reserved cost exists today (estimated $%.6f spent + $%.6f "
                   "reserved, limit $%.2f). Further paid calls are blocked "
                   "until the unknown cost is cleared.]"
                   % (spent, reserved, float(limit)))
    elif limit_reached:
        warning = ("[Daily limit reached: estimated $%.6f spent today + $%.6f "
                   "reserved, limit $%.2f. Further paid DeepSeek/Harness calls "
                   "are blocked until tomorrow or until daily_limit_usd is "
                   "raised or removed.]" % (spent, reserved, float(limit)))
    elif alert_crossed:
        warning = ("[Daily spend alert: estimated $%.6f spent today + $%.6f "
                   "reserved, above the $%.2f daily_alert_usd threshold. No "
                   "hard block is in effect.]" % (spent, reserved, float(alert)))
    return {
        "spent_usd": spent,
        "reserved_usd": reserved,
        "reserved_cost_known": not reserved_unknown,
        "effective_usd": effective,
        "alert_usd": alert,
        "limit_usd": limit,
        "alert_crossed": alert_crossed,
        "limit_reached": limit_reached,
        "warning": warning,
        "by_vendor": model_usage_mod.by_vendor_of(model_usage),
    }


def preflight(cfg):
    """Raise when the optional hard daily limit has already been reached."""
    state = budget_state(cfg)
    if state["limit_reached"]:
        raise RuntimeError(state["warning"])
    return state


def with_warning(text, cfg):
    """Append the current daily warning to a tool result, if any."""
    state = budget_state(cfg)
    if state["warning"]:
        return text + "\n\n" + state["warning"]
    return text


# ---------------------------------------------------------------------------
# C.1: provider-aware cost estimation
# ---------------------------------------------------------------------------

def _is_mimo(model="", provider="", vendor=""):
    """True when provider/model/vendor resolves to the MiMo vendor."""
    try:
        from . import mimo_worker
        return bool(mimo_worker.is_mimo_target(provider, model, vendor))
    except Exception:
        low = " ".join(str(v or "") for v in (provider, model, vendor)).lower()
        return "mimo" in low or "xiaomi" in low


def _budget_row(entry):
    """Normalise a vendor price row to the budget ``hit``/``miss``/``out`` shape.

    MiMo rows spell the rates ``input``/``cache_hit``/``output``; budget rows
    spell them ``miss``/``hit``/``out``.  Both are USD per 1M tokens.  The
    conversion is the canonical one in :func:`model_usage._norm_prices` so
    both modules agree: a missing cache rate falls back to the input rate
    and a missing, invalid or negative rate yields ``None`` — never a silent
    0 and never another vendor's rate.
    """
    normed = model_usage_mod._norm_prices(entry, cache_default_to_input=True)
    if not normed:
        return None
    return {"hit": normed["hit"], "miss": normed["miss"], "out": normed["out"]}


def _is_codex_target(name, provider="", vendor=""):
    """True when provider/vendor/model indicates a Codex subscription target.

    Codex subscription executions are never priced with openai API rates;
    they keep the subscription handling elsewhere and price as unknown here.
    """
    for value in (provider, vendor):
        text = str(value or "").strip().lower()
        if text == "codex" or text.startswith("codex"):
            return True
    text = str(name or "").strip().lower()
    if text.startswith("codex"):
        return True
    prefix = text.split("/", 1)[0] if "/" in text else ""
    return prefix == "codex"


def _catalog_provider_for(name, provider=None, vendor=None):
    """Exact catalog provider key for ``name``, or ``None``.

    An explicit provider/vendor wins (normalised only for the deepseek
    family); otherwise infer only the exact known vendors: ``deepseek*``
    -> ``deepseek``, ``muse``/``meta`` -> ``muse``, ``openai`` ->
    ``openai``.  MiMo/xiaomi targets are handled by the MiMo path and
    never reach here.
    """
    explicit = str(provider or vendor or "").strip().lower()
    if explicit:
        if explicit.startswith("deepseek"):
            return "deepseek"
        return explicit
    text = str(name or "").strip().lower()
    if not text:
        return None
    prefix = text.split("/", 1)[0] if "/" in text else ""
    bare = text.rsplit("/", 1)[-1]
    if prefix.startswith("deepseek") or bare.startswith("deepseek"):
        return "deepseek"
    if prefix in ("muse", "meta") or bare.startswith("muse"):
        return "muse"
    if prefix == "openai" or bare.startswith("openai"):
        return "openai"
    return None


def _catalog_budget_row(name, provider_key, cfg):
    """Fresh exact catalog row for ``name`` in budget shape, or ``None``."""
    if not provider_key:
        return None
    bare = str(name or "").rsplit("/", 1)[-1]
    try:
        from . import price_catalog
    except Exception:
        return None
    for candidate in (name, bare):
        if not candidate:
            continue
        try:
            row = price_catalog.catalog_row(cfg, provider_key, candidate)
        except Exception:
            return None
        converted = _budget_row(row)
        if converted:
            return converted
    return None


def prices_for_model(model, provider=None, vendor=None, cfg=None):
    """Price row (``hit``/``miss``/``out``, USD per 1M tokens) for ``model``.

    Precedence: operator override > fresh exact catalog row > builtin
    pinned table > unknown (``None``, never a silent 0 for a paid model).
    The table is chosen per provider/vendor (C.1): MiMo models are priced
    from the MiMo table (``mimo_worker._price_table``: cfg ``mimo_prices``
    overrides, then the catalog-aware pinned fallbacks) using exact keys
    only (full name, then bare id) -- no substring/prefix guessing.  Every
    other target tries the fresh exact catalog row first (provider from
    the explicit provider/vendor, else only the exact known vendors),
    then ``api.HARNESS_PRICES``.  A MiMo job must never be estimated with
    DeepSeek/dsh prices, and a Codex subscription target must never be
    priced with openai API rates.  Returns ``None`` when unpriced.
    """
    name = str(model or "")
    if _is_mimo(name, provider or "", vendor or ""):
        table = {}
        try:
            from . import mimo_worker
            table = mimo_worker._price_table(cfg) or {}
        except Exception:
            try:
                from . import api
                table = dict(getattr(api, "MIMO_PRICES", None) or {})
            except Exception:
                table = {}
        bare_name = name.rsplit("/", 1)[-1]
        candidates = dict.fromkeys((
            name, bare_name, "mimo-" + bare_name,
            "xiaomi/" + name, "xiaomi/" + bare_name,
            "xiaomi/mimo-" + bare_name)) if bare_name else (name,)
        for key in candidates:
            if not key:
                continue
            row = _budget_row(table.get(key))
            if row:
                return row
        return None
    if _is_codex_target(name, provider or "", vendor or ""):
        return None
    catalog_row = _catalog_budget_row(
        name, _catalog_provider_for(name, provider, vendor), cfg)
    if catalog_row:
        return catalog_row
    try:
        from . import api
        from . import budget as budget_mod
        row, _resolved = budget_mod._prices_for(
            name, getattr(api, "HARNESS_PRICES", None))
        return row if row else None
    except Exception:
        return None


def estimate_phase_cost(model, phase, agent_count=1, max_seconds=None,
                        provider=None, vendor=None, cfg=None, prices=None):
    """Provider-aware pre-phase cost estimate (C.1).

    Mirrors the conservative token basis of
    :func:`budget.estimate_phase_cost` (20k tokens/min in, half of that as
    cache reads, 4k tokens/min out, 60s minimum, per-phase factor) but prices
    the model from its own vendor's table, so a tiny MiMo flash job lands near
    its real ~$0.0014 cost instead of a ~450x DeepSeek-priced overestimate.
    Returns ``{"cost_usd", "cost_known", "basis", "model", "phase",
    "agents"}``; unknown prices are never reported as $0.
    """
    from . import budget as budget_mod
    phase_key = str(phase or "builder").strip().lower()
    factor = float(budget_mod._PHASE_FACTOR.get(phase_key, 1.0))
    try:
        agents = max(1, int(agent_count or 1))
    except (TypeError, ValueError):
        agents = 1
    try:
        seconds = float(max_seconds) if max_seconds is not None else 600.0
    except (TypeError, ValueError):
        seconds = 600.0
    seconds = max(60.0, seconds)
    row = prices
    if row is None:
        row = prices_for_model(model, provider=provider, vendor=vendor,
                               cfg=cfg)
    basis = {
        "minutes": round(seconds / 60.0, 3),
        "agents": agents,
        "input_tokens_per_agent": int(
            budget_mod._TOKENS_IN_PER_MINUTE * seconds / 60.0),
        "cache_read_tokens_per_agent": int(
            budget_mod._TOKENS_IN_PER_MINUTE * seconds / 60.0 * 0.5),
        "output_tokens_per_agent": int(
            budget_mod._TOKENS_OUT_PER_MINUTE * seconds / 60.0),
        "phase_factor": factor,
        "prices": row,
    }
    row = _budget_row(row)
    if not row:
        return {
            "cost_usd": None,
            "cost_known": False,
            "basis": basis,
            "model": str(model or "unknown"),
            "phase": phase_key,
            "agents": agents,
        }
    per_agent_in = budget_mod._TOKENS_IN_PER_MINUTE * seconds / 60.0
    per_agent_cache = per_agent_in * 0.5
    per_agent_out = budget_mod._TOKENS_OUT_PER_MINUTE * seconds / 60.0
    cost = (per_agent_in * row["miss"] + per_agent_cache * row["hit"]
            + per_agent_out * row["out"]) / 1000000.0 * agents * factor
    return {
        "cost_usd": round(cost, 6),
        "cost_known": True,
        "basis": basis,
        "model": str(model or "unknown"),
        "phase": phase_key,
        "agents": agents,
    }
