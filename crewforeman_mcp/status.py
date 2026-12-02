"""Run status vocabulary and the review-aware final status.

Backward compatibility: ``status`` remains a string, and ``quality_score``,
``review_status``, ``review_rounds`` and every existing field are unchanged.
What changed in 3.6.0 is that a completed build whose independent review is
below the gate (or still has blocking defects) is no longer reported as plain
``ok``.

Python 3.9 compatible; standard library only.
"""

from . import model_usage as model_usage_mod
from . import progress as progress_mod
from . import transport as transport_mod

STATUSES = (
    "ok",
    "ok_below_gate",
    "ok_unreviewed",
    "ok_rescued",
    "error",
    "no_balance",
    "cancelled",
    "deadline_exceeded",
    "budget_exceeded",
    "gate_failed",
    "stopped",
    "needs_input",
    "crosscheck_below_threshold",
)

# Convenience groupings for clients and dashboards.  A successful status means
# the run produced usable output, even when the review gate was not reached;
# failure statuses mean the run stopped without a usable result.
SUCCESS_STATUSES = frozenset(("ok", "ok_rescued", "ok_unreviewed",
                              "ok_below_gate"))
FAILURE_STATUSES = frozenset(("error", "no_balance", "cancelled",
                              "deadline_exceeded", "budget_exceeded",
                              "gate_failed", "stopped",
                              "crosscheck_below_threshold"))

STATUS_MEANING = {
    "ok": "finished and, when a review ran, accepted at or above the gate with zero blocking defects.",
    "ok_below_gate": "finished, but the independent review scored below the gate or left blocking defects; read REVIEW.md and the fix list.",
    "ok_unreviewed": "the builder finished but the independent review failed; deliverables were not verified.",
    "ok_rescued": "a stalled/time-limited builder was completed by the short finisher and the review passed (or was disabled).",
    "error": "the run failed; the builder or a required phase did not complete.",
    "no_balance": "the provider account has no credit; top up and retry.",
    "cancelled": "the client cancelled the request; partial files may remain.",
    "deadline_exceeded": "the whole-job deadline stopped the run before it finished.",
    "budget_exceeded": "the whole-job estimated-cost budget stopped the run before it finished.",
    "gate_failed": "the deterministic gate exhausted its revision budget; the paid reviewer was not called.",
    "stopped": "the loop guard stopped the attempt after repeated work and a re-plan did not recover; the review was skipped.",
    "needs_input": "the job paused on one validated question and is waiting for a client answer; resume it.",
    "crosscheck_below_threshold": "the crew cross-check score stayed below crosscheck_threshold after the configured rounds; the audit was skipped and the report lists the unmet conditions.",
}


def final_status(builder_status="ok", review_status="disabled", score=None,
                 blocking_defects=0, target=8.5, rescued=False, cancelled=False,
                 stop_reason=None, review_recorded=True, gate_status=None):
    """Return ``(status, detail, review_passed)``.

    ``review_passed`` is ``True`` for an accepted review, ``False`` for a
    stopped/failed one, and ``None`` when no independent review ran.

    ``review_recorded=False`` means a requested review never produced a
    durable round: that must not become a plain ``ok`` even when the builder
    itself succeeded.  It defaults to ``True`` so existing callers are
    unchanged.

    ``gate_status="gate_failed"`` returns that status before any review
    mapping, but only after the builder has succeeded.
    """
    if cancelled or stop_reason == "cancelled":
        return "cancelled", STATUS_MEANING["cancelled"], None
    if stop_reason in ("deadline", "time_budget_exceeded"):
        return "deadline_exceeded", STATUS_MEANING["deadline_exceeded"], None
    if stop_reason in ("budget", "cost_budget_exceeded"):
        return "budget_exceeded", STATUS_MEANING["budget_exceeded"], None
    if builder_status == "no_balance":
        return "no_balance", STATUS_MEANING["no_balance"], None
    if builder_status == "stopped":
        return "stopped", STATUS_MEANING["stopped"], None
    if builder_status not in ("ok", "ok_rescued"):
        return "error", STATUS_MEANING["error"], None
    if gate_status == "gate_failed":
        return "gate_failed", STATUS_MEANING["gate_failed"], None
    if gate_status == "gate_error":
        return ("ok_unreviewed",
                "deterministic gate could not run; the independent review "
                "was skipped and deliverables were not verified.", False)
    if gate_status == "crosscheck_below_threshold":
        return ("crosscheck_below_threshold",
                STATUS_MEANING["crosscheck_below_threshold"], False)
    if review_status == "declined":
        return ("ok_unreviewed", "review declined by user", False)
    if review_status == "error":
        # An attempted review that failed before a round could be recorded
        # (reviewer pre-flight killed by the whole-job deadline, closed
        # handle, stall) is a *recorded* reviewer failure: the builder's work
        # is kept and plainly marked unverified.  It is not a run error.
        return "ok_unreviewed", STATUS_MEANING["ok_unreviewed"], False
    if review_recorded is False and review_status != "disabled":
        return ("error",
                "review was requested but no review round was recorded",
                None)

    try:
        blocking = int(blocking_defects or 0)
    except (TypeError, ValueError):
        blocking = 0
    reviewed = review_status in ("accepted", "stopped", "error")
    passed = None
    if review_status == "accepted" and score is not None and blocking == 0:
        try:
            passed = float(score) >= float(target)
        except (TypeError, ValueError):
            passed = False
    elif reviewed:
        passed = False

    if reviewed and not passed:
        return "ok_below_gate", STATUS_MEANING["ok_below_gate"], False
    if rescued:
        return "ok_rescued", STATUS_MEANING["ok_rescued"], passed
    return "ok", STATUS_MEANING["ok"], passed


def usage_status(model_usage=None):
    """Job-status usage payload: per-model split plus the per-vendor rollup.

    ``model_usage`` is the finished aggregate from
    :mod:`crewforeman_mcp.model_usage` (the dict run records serialise).  The
    payload is additive: every key that job status already showed is
    unchanged and ``by_vendor`` carries the vendor → tokens/cost/models
    rollup (3.15.0).
    """
    usage = model_usage if isinstance(model_usage, dict) else {}
    models = usage.get("models")
    totals = usage.get("totals")
    return {
        "models": models if isinstance(models, dict) else {},
        "totals": totals if isinstance(totals, dict) else {},
        "unpriced_models": list(usage.get("unpriced_models") or []),
        "by_vendor": model_usage_mod.by_vendor_of(usage),
    }


# --- Live per-worker status and per-vendor usage (3.15.1, A.3 + C.4) -----


def run_transport(record):
    """Honest transport label for a run record (``mimo`` for MiMo runs)."""
    return transport_mod.record_transport(record)


def worker_status_line(state):
    """One live status line: vendor, agents, last tool (never 'step step')."""
    return progress_mod.format_worker_progress(state)


def live_status_lines(workers):
    """Render every worker's live line; non-dict entries are skipped."""
    lines = []
    for item in (workers or []):
        if isinstance(item, dict):
            lines.append(worker_status_line(item))
    return lines


def vendor_usage(record):
    """Per-vendor usage/cost plus per-vendor concurrency limits.

    ``record`` is a run record or job-status dict.  Fields other slices add
    (``usage_by_vendor``/``by_vendor``, ``vendor_limits``, ``concurrency``)
    are read with ``.get()`` so their absence is not an error.
    """
    if not isinstance(record, dict):
        record = {}
    usage = record.get("usage_by_vendor") or record.get("by_vendor")
    if not isinstance(usage, dict):
        usage = {}
    nested = record.get("usage")
    if not usage and isinstance(nested, dict):
        usage = nested.get("by_vendor") or {}
    limits = record.get("vendor_limits") or record.get("concurrency_limits")
    if not isinstance(limits, dict):
        limits = {}
    concurrency = record.get("concurrency")
    if not isinstance(concurrency, dict):
        concurrency = {}
    out = {}
    vendors = set(list(usage.keys()) + list(limits.keys())
                  + list(concurrency.keys()))
    for vendor in sorted(vendors):
        entry = usage.get(vendor) or {}
        if not isinstance(entry, dict):
            entry = {}
        limit = limits.get(vendor)
        if limit is None:
            limit = concurrency.get(vendor)
        out[vendor] = {
            "input_tokens": entry.get("input_tokens", 0),
            "output_tokens": entry.get("output_tokens", 0),
            "cost_usd": entry.get("cost_usd", entry.get("cost", 0)),
            "models": entry.get("models", {}),
            "limit": limit,
        }
    return out
