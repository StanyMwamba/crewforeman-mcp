#!/usr/bin/env python3
"""Live parallel smoke for mixed mimo+dsh jobs (OPT-IN, PAID, NEVER IN CI).

This script runs a REAL mixed job (one ``mimo`` worker + one ``dsh`` worker)
on a tiny 2-part task with disjoint write sets, then PROVES with timestamped
evidence that:

  Proof 1 - OVERLAP:      a live ``mimo`` process and a live ``dsh`` process
                          were alive at the same time (timestamped ``ps``
                          samples taken by a background thread while the job
                          ran), with each pid's first/last-seen timestamps.
  Proof 2 - DISJOINT:     each vendor wrote ONLY its own part's files
                          (marker cross-check, no unexpected files).
  Proof 3 - USAGE:        per-vendor usage in ``run['usage_by_vendor']``
                          matches each vendor's own session/event logs.

OPT-IN / PAID / NEVER IN CI:

* refuses to run unless ``--live`` is passed or ``DSH_LIVE_SMOKE=1`` is set;
* refuses to run at all when any common CI environment variable is set
  (``CI`` / ``GITHUB_ACTIONS`` / ``CONTINUOUS_INTEGRATION`` / ...), even
  with ``--live`` -- non-zero exit either way;
* stdlib-only at import time (the crewforeman_mcp package is imported lazily,
  only AFTER the gate passes) and no network access at import;
* spends real money on the real ``mimo`` + ``dsh`` CLIs, so the lead runs it
  manually on a machine with both CLIs and their credentials installed.

Usage:
    python3 scripts/live_parallel_smoke.py --live [--workspace DIR]
        [--timeout SECONDS] [--sample-interval SECONDS] [--json]

Exit codes:
    0 = all three proofs PASS
    1 = at least one proof FAIL
    2 = refused to run (opt-in gate / usage error)
    3 = refused because a CI environment was detected
"""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CI_ENV_VARS = (
    "CI", "GITHUB_ACTIONS", "CONTINUOUS_INTEGRATION", "GITLAB_CI",
    "JENKINS_URL", "BUILDKITE", "TF_BUILD", "TEAMCITY_VERSION", "CIRCLECI",
)

MIMO_BIN_DEFAULT = "mimo"
PART1_MARKER = "MIMO-SLICE"
PART2_MARKER = "DSH-SLICE"
OUT_DIR = "out"
PART1 = "out/part1.txt"
PART2 = "out/part2.txt"
PLAN_NAME = "PLAN.json"


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def ts():
    return utc_now().strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def say(msg):
    print("[%s] %s" % (ts(), msg), flush=True)


# ---------------------------------------------------------------------------
# Gate: opt-in + never in CI (checked BEFORE any package import or network)
# ---------------------------------------------------------------------------

def ci_detected():
    for name in CI_ENV_VARS:
        val = os.environ.get(name, "").strip().lower()
        if val and val not in ("0", "false", "no"):
            return name
    return None


def gate(args):
    """Return an exit code, or None when the run is allowed to proceed."""
    ci = ci_detected()
    if ci:
        print("REFUSED: CI environment detected (%s=%r). This live smoke "
              "never runs in CI." % (ci, os.environ.get(ci)), file=sys.stderr)
        return 3
    opted_in = (bool(args.live)
                or os.environ.get("DSH_LIVE_SMOKE", "").strip() == "1")
    if not opted_in:
        print("REFUSED: opt-in required. Pass --live or set DSH_LIVE_SMOKE=1. "
              "This is a PAID live run against real mimo + dsh CLIs.",
              file=sys.stderr)
        return 2
    return None


# ---------------------------------------------------------------------------
# ps sampler: timestamped evidence of concurrent mimo + dsh processes
# ---------------------------------------------------------------------------

def _ps_snapshot():
    """Return {pid: cmdline} for visible processes (stdlib + ps only)."""
    if sys.platform == "darwin":
        argv = ["ps", "-axo", "pid=,command="]
    else:
        argv = ["ps", "-eo", "pid=,args="]
    try:
        out = subprocess.run(argv, capture_output=True, text=True,
                             timeout=10).stdout
    except Exception:
        return {}
    procs = {}
    for line in out.splitlines():
        line = line.strip()
        m = re.match(r"^(\d+)\s+(.*)$", line)
        if not m:
            continue
        try:
            pid = int(m.group(1))
        except ValueError:
            continue
        procs[pid] = m.group(2).strip()
    return procs


def _classify(cmdline, mimo_names, dsh_names):
    """Return 'mimo', 'dsh' or None for one ps command line."""
    if "live_parallel_smoke" in cmdline:
        return None  # never count this smoke script itself
    basenames = [os.path.basename(t)
                 for t in re.split(r"\s+", cmdline) if t]
    for name in mimo_names:
        if name and name in basenames:
            return "mimo"
    for name in dsh_names:
        if name and name in basenames:
            return "dsh"
    return None


class ProcessSampler(threading.Thread):
    """Samples `ps` on an interval; records timestamped mimo/dsh sightings."""

    def __init__(self, mimo_bin, dsh_bin, interval):
        super().__init__(daemon=True)
        self.mimo_names = {os.path.basename(mimo_bin), "mimo"}
        self.dsh_names = {os.path.basename(dsh_bin), "dsh", "deepseek"}
        self.interval = max(0.2, float(interval))
        self.samples = []  # [{"ts", "mimo": {pid: cmd}, "dsh": {pid: cmd}}]
        self._stop = threading.Event()

    def run(self):
        while not self._stop.is_set():
            entry = {"ts": utc_now().isoformat(), "mimo": {}, "dsh": {}}
            for pid, cmd in _ps_snapshot().items():
                kind = _classify(cmd, self.mimo_names, self.dsh_names)
                if kind:
                    entry[kind][pid] = cmd
            self.samples.append(entry)
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()


def prove_overlap(samples):
    """Proof 1: a mimo pid and a dsh pid were simultaneously alive."""
    evidence = []
    simultaneous = [s for s in samples if s["mimo"] and s["dsh"]]
    for s in simultaneous[:3]:
        evidence.append(
            "overlap sample %s: mimo pids=%s dsh pids=%s"
            % (s["ts"], sorted(s["mimo"]), sorted(s["dsh"])))

    def window(kind, pid):
        times = [s["ts"] for s in samples if pid in s[kind]]
        return (times[0], times[-1]) if times else None

    best = None  # (lo, hi, mpid, mcmd, dpid, dcmd, mwin, dwin)
    for s in simultaneous:
        for mp, mcmd in sorted(s["mimo"].items()):
            for dp, dcmd in sorted(s["dsh"].items()):
                mw, dw = window("mimo", mp), window("dsh", dp)
                if not mw or not dw:
                    continue
                lo, hi = max(mw[0], dw[0]), min(mw[1], dw[1])
                if lo <= hi:
                    cand = (lo, hi, mp, mcmd, dp, dcmd, mw, dw)
                    if best is None or (hi, -len(mw)) > (best[1], -len(best[6])):
                        best = cand
    if best:
        lo, hi, mp, mcmd, dp, dcmd, mw, dw = best
        evidence.append(
            "mimo pid %d first-seen=%s last-seen=%s (cmdline: %s)"
            % (mp, mw[0], mw[1], mcmd[:160]))
        evidence.append(
            "dsh  pid %d first-seen=%s last-seen=%s (cmdline: %s)"
            % (dp, dw[0], dw[1], dcmd[:160]))
        evidence.append("overlap window: %s .. %s" % (lo, hi))
    ok = bool(simultaneous and best)
    if not ok:
        evidence.append(
            "no timestamped sample shows a live mimo and a live dsh process "
            "together (%d samples taken)" % len(samples))
    return ok, evidence


# ---------------------------------------------------------------------------
# Proof 2: disjoint outputs
# ---------------------------------------------------------------------------

def _worker_write_sets(run):
    """Map vendor -> set of assigned rels from the run's planned slices."""
    from collections import defaultdict
    cover = defaultdict(set)
    try:
        workers = run.get("workers") or []
    except Exception:
        workers = []
    for w in workers:
        if not isinstance(w, dict):
            continue
        vendor = str(w.get("vendor") or w.get("provider") or "").lower()
        for sl in w.get("slices") or []:
            name = (sl.get("name") if isinstance(sl, dict) else None)
            paths = []
            if isinstance(sl, dict):
                paths = list(sl.get("write_set") or [])
            for path in paths:
                text = str(path or "").replace("\\", "/")
                if text:
                    cover[vendor].add(text)
                    if name:
                        cover["slice:" + str(name)].add(text)
    return dict(cover)


def prove_disjoint(workspace, run):
    """Each vendor wrote only its own part: merged files AND private diffs.

    The merged tree is checked for the vendor markers (no cross-write),
    and -- independently -- each worker's recorded private diff
    (``run['worker_diffs']``, captured from its isolated tree before the
    merge) must lie inside its own slice write set, be disjoint across
    workers, and fully applied (no ``merge_failed``).  Either side alone
    is insufficient: merged files cannot show whose tree a byte came
    from, and private diffs cannot show what finally landed.
    """
    evidence = []
    ok = True
    checks = [
        (workspace / PART1, PART1_MARKER, "mimo"),
        (workspace / PART2, PART2_MARKER, "dsh"),
    ]
    for path, marker, vendor in checks:
        if not path.is_file():
            ok = False
            evidence.append("FAIL: %s (vendor %s) was not created"
                            % (path, vendor))
            continue
        text = path.read_text(errors="replace")
        other = PART2_MARKER if marker == PART1_MARKER else PART1_MARKER
        if marker not in text:
            ok = False
            evidence.append("FAIL: %s missing its own %r marker" % (path, marker))
        if other in text:
            ok = False
            evidence.append(
                "FAIL: %s contains the OTHER vendor's %r marker (cross-write)"
                % (path, other))
        if marker in text and other not in text:
            evidence.append("ok: %s has %r and no cross-marker"
                            % (path.name, marker))
    out = workspace / OUT_DIR
    if out.is_dir():
        extras = sorted(p.name for p in out.iterdir()
                        if p.name not in ("part1.txt", "part2.txt"))
        if extras:
            ok = False
            evidence.append(
                "FAIL: unexpected files in %s (outside both write sets): %s"
                % (out, extras))
        else:
            evidence.append("ok: out/ contains only the two declared "
                            "write-set files")
    else:
        ok = False
        evidence.append("FAIL: output dir %s is missing" % out)
    # Private-diff side: each worker's approved files, captured from its
    # isolated tree, must be inside its own write set and fully merged.
    try:
        diffs = run.get("worker_diffs") or []
    except Exception:
        diffs = []
    if not diffs:
        ok = False
        evidence.append(
            "FAIL: run has no worker_diffs (private per-worker diffs); "
            "the merge cannot be attributed to isolated worker trees")
        return ok, evidence
    cover = _worker_write_sets(run)
    seen_approved = {}
    for diff in diffs:
        if not isinstance(diff, dict):
            # R4A5 wave-2 B2: malformed evidence must fail, never pass
            # by skipping every check (a truthy non-dict list would
            # otherwise dodge the no-diffs FAIL above and prove nothing).
            ok = False
            evidence.append(
                "FAIL: worker_diffs entry is not a dict (%r); "
                "malformed evidence cannot prove isolated work"
                % (diff,))
            continue
        vendor = str(diff.get("vendor") or "").lower()
        approved = [str(r).replace("\\", "/") for r in
                    (diff.get("approved") or [])]
        merged = {str(r).replace("\\", "/") for r in
                  (diff.get("merged") or [])}
        failed = [str(r).replace("\\", "/") for r in
                  (diff.get("merge_failed") or [])]
        # R4A5: the full pre-filter private listing is required; the
        # filtered approved list alone cannot prove what the worker did.
        if "complete" not in diff:
            ok = False
            evidence.append(
                "FAIL: worker %s has no complete private diff "
                "(the full pre-filter tree listing is required)"
                % vendor)
        else:
            complete = [str(r).replace("\\", "/") for r in
                        (diff.get("complete") or [])]
            outside = sorted(set(approved) - set(complete))
            if outside:
                ok = False
                evidence.append(
                    "FAIL: worker %s approved paths missing from its "
                    "complete private diff: %s" % (vendor, outside[:4]))
            else:
                evidence.append(
                    "ok: worker %s approved paths are inside its "
                    "complete private diff (%d file(s))"
                    % (vendor, len(complete)))
            for _extra in sorted(set(complete) - set(approved)):
                if (workspace / _extra).exists():
                    ok = False
                    evidence.append(
                        "FAIL: worker %s unapproved private file %r "
                        "landed in the shared workspace"
                        % (vendor, _extra))
                    break
            else:
                evidence.append(
                    "ok: worker %s has no unapproved private files in "
                    "the shared workspace" % vendor)
        if failed:
            ok = False
            evidence.append(
                "FAIL: worker %s left approved change(s) unmerged: %s"
                % (vendor, failed[:4]))
        allowed = cover.get(vendor, set())
        outside = [r for r in approved
                   if r not in allowed and r != "CROSSCHECK.%s.json" % vendor
                   and not r.startswith("CROSSCHECK.")]
        # R12 JF3: an empty cover must fail, not pass.  When the run
        # record carries no workers/slices for this vendor, approvals
        # are unattributable; the old `if outside and allowed:` gate
        # let that shape through (only the union gate backstopped it).
        if outside:
            ok = False
            evidence.append(
                "FAIL: worker %s approved file(s) outside its write set %s: %s"
                % (vendor, sorted(allowed), outside[:4]))
        for rel in approved:
            if rel in seen_approved and not rel.startswith("CROSSCHECK."):
                ok = False
                evidence.append(
                    "FAIL: %r approved by two workers (%s and %s)"
                    % (rel, seen_approved[rel], vendor))
            seen_approved.setdefault(rel, vendor)
        if not failed and set(approved) == merged or (
                not approved and not merged and not failed):
            evidence.append("ok: worker %s private diff fully merged: %s"
                            % (vendor, approved or ["(nothing new)"]))
        elif not failed:
            ok = False
            evidence.append(
                "FAIL: worker %s merged %s but approved %s"
                % (vendor, sorted(merged), approved))
    # The merged tree must equal the union of the private merged diffs
    # (restricted to this task's write sets).
    try:
        merged_now = {p.name for p in (workspace / OUT_DIR).iterdir()
                      if p.is_file()} if (workspace / OUT_DIR).is_dir() else set()
    except Exception:
        merged_now = set()
    union = set()
    for diff in diffs:
        if not isinstance(diff, dict):
            continue
        for rel in (diff.get("merged") or []):
            text = str(rel).replace("\\", "/")
            if "/" in text:
                union.add(text.rsplit("/", 1)[-1])
            else:
                union.add(text)
    declared = {"part1.txt", "part2.txt"}
    if union != (merged_now & declared) and (union or merged_now):
        if union - (merged_now & declared):
            ok = False
            evidence.append(
                "FAIL: private merged diffs %s are not all in the merged tree %s"
                % (sorted(union), sorted(merged_now)))
        else:
            evidence.append(
                "ok: merged tree matches the union of private diffs: %s"
                % sorted(union))
    else:
        evidence.append("ok: merged tree matches the union of private diffs: %s"
                        % sorted(union))
    return ok, evidence


# ---------------------------------------------------------------------------
# Proof 3: per-vendor usage vs each vendor's own logs
# ---------------------------------------------------------------------------

def _iter_json_objects(text):
    """Yield parsed JSON values from JSONL text (never raises)."""
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] not in "[{":
            continue
        try:
            yield json.loads(line)
        except Exception:
            continue


def _walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            for sub in _walk(v):
                yield sub
    elif isinstance(obj, list):
        for v in obj:
            for sub in _walk(v):
                yield sub


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _tokens_from_usage(usage):
    """Map a vendor usage dict to (tokens_in, tokens_out, cost_usd)."""
    if not isinstance(usage, dict):
        return 0, 0, 0.0
    tin = _as_int(usage.get(
        "tokens_in", usage.get("input_tokens", usage.get("prompt_tokens", 0))))
    tout = _as_int(usage.get(
        "tokens_out", usage.get("output_tokens",
                                usage.get("completion_tokens", 0))))
    cost = usage.get("cost_usd",
                     usage.get("estimated_cost_usd", usage.get("cost")))
    try:
        cost = float(cost)
    except (TypeError, ValueError):
        cost = 0.0
    return tin, tout, cost


def _tokens_from_mimo_part(part):
    """Map a mimo step-finish ``part`` to (tokens_in, tokens_out, cost)."""
    if not isinstance(part, dict):
        return 0, 0, 0.0
    tok = part.get("tokens")
    try:
        cost = float(part.get("cost", 0.0))
    except (TypeError, ValueError):
        cost = 0.0
    if not isinstance(tok, dict):
        return 0, 0, cost
    tin = tout = 0
    inp = tok.get("input")
    if isinstance(inp, dict):
        cache = inp.get("cache")
        if isinstance(cache, dict):
            tin += _as_int(cache.get("read")) + _as_int(cache.get("write"))
        tin += _as_int(inp.get("no_cache"))
        if tin == 0:
            tin = _as_int(inp.get("total"))
    else:
        tin = _as_int(inp)
    out = tok.get("output")
    tout = _as_int(out.get("total") if isinstance(out, dict) else out)
    if tin == 0 and tout == 0:
        tin = _as_int(tok.get("tokens_in", tok.get("input_tokens")))
        tout = _as_int(tok.get("tokens_out", tok.get("output_tokens")))
    return tin, tout, cost


def parse_log_usage(path, vendor):
    """Return (tokens_in, tokens_out, cost_usd) parsed from one vendor log."""
    try:
        text = Path(path).read_text(errors="replace")
    except Exception:
        return 0, 0, 0.0
    tin = tout = 0
    cost = 0.0
    for obj in _iter_json_objects(text):
        for node in _walk(obj):
            part = node.get("part")
            if vendor == "mimo" and isinstance(part, dict):
                i, o, c = _tokens_from_mimo_part(part)
                tin, tout, cost = tin + i, tout + o, cost + c
            usage = node.get("usage")
            if isinstance(usage, dict):
                i, o, c = _tokens_from_usage(usage)
                tin, tout, cost = tin + i, tout + o, cost + c
    return tin, tout, round(cost, 6)


def _classify_log_path(path):
    s = str(path).replace("\\", "/").lower()
    if "mimo" in s or ".mimocode" in s:
        return "mimo"
    return "deepseek"


def _collect_log_files(workspace, run):
    """Every session/event log we can find: run record first, then workspace."""
    seen, ordered = set(), []

    def add(p):
        try:
            rp = str(Path(p).resolve())
        except Exception:
            return
        if rp not in seen and Path(p).is_file():
            seen.add(rp)
            ordered.append(Path(p))

    def scan(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if (k in ("session_logs", "logs", "event_stream", "log_path",
                          "session_log") and isinstance(v, (str, list))):
                    for item in (v if isinstance(v, list) else [v]):
                        if isinstance(item, str):
                            add(item)
                else:
                    scan(v)
        elif isinstance(obj, list):
            for v in obj:
                scan(v)

    scan(run)
    for pattern in ("**/*.jsonl", "**/*session*.log", "**/*.events",
                    "**/*mimo*/*.jsonl"):
        for p in sorted(workspace.glob(pattern)):
            add(p)
    return ordered


def prove_usage(workspace, run):
    """usage_by_vendor matches each vendor's own execution results.

    Primary evidence is the run record itself: both vendors must report
    per-vendor usage (tokens + cost) from their real executions, and the
    record totals must equal the sum of the vendor rows.  Vendor log
    files on disk are supplementary (adapters keep sessions in their
    own stores and report ``session_logs: []``): when present they are
    cross-checked, when absent that is noted -- not failed.
    """
    evidence = []
    ok = True
    by_vendor = run.get("usage_by_vendor") or {}
    for vendor in ("mimo", "dsh", "deepseek"):
        rec = by_vendor.get(vendor)
        if not rec:
            continue
        rin = _as_int(rec.get("tokens_in"))
        rout = _as_int(rec.get("tokens_out"))
        try:
            rcost = float(rec.get("cost_usd") or 0.0)
        except (TypeError, ValueError):
            rcost = 0.0
        evidence.append(
            "run usage_by_vendor[%s]: tokens_in=%d tokens_out=%d cost=%.6f"
            % (vendor, rin, rout, rcost))
    missing = [v for v in ("mimo", "deepseek")
               if v not in by_vendor and not (
                   v == "deepseek" and "dsh" in by_vendor)]
    if "deepseek" not in by_vendor and "dsh" in by_vendor:
        evidence.append("note: dsh usage reported under the 'dsh' key")
    if missing:
        ok = False
        evidence.append(
            "FAIL: run['usage_by_vendor'] has no entry for %s "
            "(a vendor that did not really run must never be reported, "
            "and one that did must always be)" % (", ".join(missing)))
        return ok, evidence
    canonical = {}
    for vendor in ("mimo", "deepseek"):
        rec = by_vendor.get(
            vendor, by_vendor.get("dsh") if vendor == "deepseek" else None)
        if rec:
            canonical[vendor] = rec
    # R4A5-lead: every other metered vendor in the report (muse, ...)
    # needs the same per-process backing; codex is subscription-billed.
    for _name, _rec in sorted(by_vendor.items()):
        _norm = str(_name or "").lower()
        if _norm == "dsh":
            _norm = "deepseek"
        if _norm in ("codex", "") or _norm in canonical or not _rec:
            continue
        canonical[_norm] = _rec
    # R4A5: summaries must be backed by per-process records captured
    # from each actual worker process (run['worker_usage']).  A report
    # with no process evidence proves nothing, with or without logs.
    proc_usage = {}
    for _entry in (run.get("worker_usage") or []):
        if not isinstance(_entry, dict):
            continue
        _v = str(_entry.get("vendor") or "").lower()
        if _v == "dsh":
            _v = "deepseek"
        if _v in ("codex", ""):
            continue  # subscription / unknown: no metered tokens to prove
        # R4A5-W2: aggregate across same-vendor workers instead of keeping
        # only the last record, and cover every metered vendor (muse too).
        _agg = proc_usage.get(_v)
        if _agg is None:
            _agg = proc_usage[_v] = {"tokens_in": 0, "tokens_out": 0,
                                     "cost_usd": 0.0}
        _agg["tokens_in"] = (_as_int(_agg.get("tokens_in"))
                             + _as_int(_entry.get("tokens_in")))
        _agg["tokens_out"] = (_as_int(_agg.get("tokens_out"))
                              + _as_int(_entry.get("tokens_out")))
        try:
            _agg["cost_usd"] = (float(_agg.get("cost_usd") or 0.0)
                               + float(_entry.get("cost_usd") or 0.0))
        except (TypeError, ValueError):
            pass
    for _vendor in sorted(set(canonical) | {"mimo", "deepseek"}):
        # R4A5-W2: every metered vendor needs per-process backing, not just
        # mimo/deepseek.  Codex is subscription-billed (no metered tokens).
        # The union keeps the deleted-vendor case failing here too (a
        # vendor missing from the report has no per-process backing).
        if str(_vendor or "").lower() in ("codex", ""):
            continue
        _rec = canonical.get(_vendor) or {}
        _pent = proc_usage.get(_vendor)
        if _pent is None:
            ok = False
            evidence.append(
                "FAIL: no per-process usage record for %s "
                "(usage must be captured from the actual process)"
                % _vendor)
            continue
        if (_as_int(_pent.get("tokens_in"))
                != _as_int(_rec.get("tokens_in"))
                or _as_int(_pent.get("tokens_out"))
                != _as_int(_rec.get("tokens_out"))):
            ok = False
            evidence.append(
                "FAIL: %s per-process tokens %d/%d differ from "
                "reported %d/%d"
                % (_vendor, _as_int(_pent.get("tokens_in")),
                   _as_int(_pent.get("tokens_out")),
                   _as_int(_rec.get("tokens_in")),
                   _as_int(_rec.get("tokens_out"))))
            continue
        try:
            _pcost = float(_pent.get("cost_usd") or 0.0)
            _rcost = float(_rec.get("cost_usd") or 0.0)
        except (TypeError, ValueError):
            _pcost, _rcost = 0.0, 0.0
        if abs(_pcost - _rcost) > 0.01:
            ok = False
            evidence.append(
                "FAIL: %s per-process cost %.6f differs from "
                "reported %.6f" % (_vendor, _pcost, _rcost))
        else:
            evidence.append(
                "ok: %s per-process usage matches the report" % _vendor)
    for vendor, rec in canonical.items():
        if _as_int(rec.get("tokens_in")) + _as_int(
                rec.get("tokens_out")) <= 0:
            evidence.append(
                "note: %s reports zero tokens (no priced usage observed; "
                "the live guard treats unpriced usage as unknown, never $0)"
                % vendor)
        else:
            evidence.append("ok: %s reports priced usage from its execution"
                            % vendor)
    try:
        rec_cost = run.get("estimated_cost_usd")
        vsum = round(sum(float((canonical[v] or {}).get("cost_usd") or 0.0)
                         for v in canonical), 6)
        if rec_cost is not None and abs(float(rec_cost) - vsum) > 0.01:
            ok = False
            evidence.append(
                "FAIL: run total cost %.6f differs from vendor sum %.6f "
                "(every billed phase must be attributed)" % (rec_cost, vsum))
        else:
            evidence.append("ok: run total cost %.6f matches vendor sum %.6f"
                            % (float(rec_cost or 0.0), vsum))
    except (TypeError, ValueError):
        evidence.append("note: run total cost is not a number; skipped")
    logs = _collect_log_files(workspace, run)
    parsed = {"mimo": [0, 0, 0.0], "deepseek": [0, 0, 0.0]}
    used = {"mimo": [], "deepseek": []}
    for log in logs:
        vendor = _classify_log_path(log)
        i, o, c = parse_log_usage(log, vendor)
        if i or o or c:
            parsed[vendor][0] += i
            parsed[vendor][1] += o
            parsed[vendor][2] = round(parsed[vendor][2] + c, 6)
            used[vendor].append(str(log))
    evidence.append("logs parsed: mimo=%s deepseek=%s"
                    % (used["mimo"] or ["(none)"], used["deepseek"] or ["(none)"]))
    # Supplementary log cross-check: adapters keep sessions in their own
    # stores, so absent on-disk logs are noted, never failed.  Present
    # logs must agree with the run record.
    for vendor in ("mimo", "deepseek"):
        rec = canonical.get(vendor) or {}
        rin = _as_int(rec.get("tokens_in"))
        rout = _as_int(rec.get("tokens_out"))
        try:
            rcost = float(rec.get("cost_usd") or 0.0)
        except (TypeError, ValueError):
            rcost = 0.0
        lin, lout, lcost = parsed[vendor]
        evidence.append(
            "%s: run tokens_in=%d tokens_out=%d cost=%.6f | "
            "logs tokens_in=%d tokens_out=%d cost=%.6f"
            % (vendor, rin, rout, rcost, lin, lout, lcost))
        if not used[vendor]:
            evidence.append(
                "note: no on-disk %s session logs found (sessions live in "
                "the vendor's own store); usage stands on the execution "
                "results above" % vendor)
        elif (rin, rout) != (lin, lout):
            ok = False
            evidence.append(
                "FAIL: %s token totals differ (run %d/%d vs logs %d/%d)"
                % (vendor, rin, rout, lin, lout))
        elif abs(rcost - lcost) > 0.01:
            ok = False
            evidence.append("FAIL: %s cost differs (run %.6f vs logs %.6f)"
                            % (vendor, rcost, lcost))
        else:
            evidence.append("ok: %s usage matches its own logs" % vendor)
    return ok, evidence


# ---------------------------------------------------------------------------
# Job launch
# ---------------------------------------------------------------------------

def build_task(workspace):
    """Write PLAN.json (2 slices, disjoint write sets); return the prompt."""
    (workspace / OUT_DIR).mkdir(parents=True, exist_ok=True)
    plan = {
        "slices": [
            {"id": "part1", "vendor_hint": "mimo",
             "goal": "Create %s with exactly one line: %s part one"
                     % (PART1, PART1_MARKER),
             "write_set": [PART1]},
            {"id": "part2", "vendor_hint": "deepseek",
             "goal": "Create %s with exactly one line: %s part two"
                     % (PART2, PART2_MARKER),
             "write_set": [PART2]},
        ]
    }
    (workspace / PLAN_NAME).write_text(json.dumps(plan, indent=2))
    prompt = (
        "Two disjoint slices (do NOT touch the other slice's files):\n"
        "1. Create %s containing exactly one line: %s part one\n"
        "2. Create %s containing exactly one line: %s part two\n"
        "Create no other files under %s/."
        % (PART1, PART1_MARKER, PART2, PART2_MARKER, OUT_DIR)
    )
    return prompt


def run_job(workspace, prompt, timeout, mimo_bin):
    """Launch the real mixed job; return (run_record, run_path, error)."""
    from crewforeman_mcp import harness
    from crewforeman_mcp.config import load_config

    cfg = load_config()
    if mimo_bin:
        os.environ.setdefault("MIMO_BIN", mimo_bin)
    args = {
        "prompt": prompt,
        "workspace": str(workspace),
        "workers": [
            {"provider": "mimo", "agents": 1},
            {"provider": "deepseek", "agents": 1},
        ],
        "subagents": 0,
        "quality": False,
        "independent_review": False,
    }
    result = {}
    done = threading.Event()

    def _target():
        try:
            text, run, path = harness.run_harness(args, cfg)
            result["run"] = run
            result["path"] = str(path)
            result["text"] = text
        except Exception as exc:  # noqa: BLE001 - report any live failure
            result["error"] = "%s: %s" % (type(exc).__name__, exc)
        finally:
            done.set()

    threading.Thread(target=_target, daemon=True).start()
    if not done.wait(timeout):
        return None, None, "job did not finish within %.0fs" % timeout
    return result.get("run"), result.get("path"), result.get("error")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Live parallel smoke: prove a real mimo+dsh mixed job ran "
                    "concurrently with disjoint writes and consistent "
                    "per-vendor usage. OPT-IN, PAID, never runs in CI.")
    parser.add_argument("--live", action="store_true",
                        help="confirm a real paid run (or set DSH_LIVE_SMOKE=1)")
    parser.add_argument("--workspace", default=None,
                        help="workspace dir (default: fresh temp dir)")
    parser.add_argument("--timeout", type=float, default=600.0,
                        help="hard timeout for the mixed job (seconds)")
    parser.add_argument("--sample-interval", type=float, default=0.5,
                        help="ps sampling interval (seconds)")
    parser.add_argument("--mimo-bin", default=MIMO_BIN_DEFAULT,
                        help="mimo binary name/path (default: %(default)s)")
    parser.add_argument("--dsh-bin", default=None,
                        help="dsh binary override (default: config dsh_bin)")
    parser.add_argument("--json", action="store_true",
                        help="also print a machine-readable result object")
    parser.add_argument("--keep", action="store_true",
                        help="keep an auto-created workspace for inspection")
    args = parser.parse_args(argv)

    code = gate(args)
    if code is not None:
        return code

    # Package import happens only here, after the gate (stdlib-only above).
    from crewforeman_mcp.config import load_config

    say("LIVE PARALLEL SMOKE starting (real mimo + dsh, real spend)")
    if args.workspace:
        workspace = Path(args.workspace).expanduser().resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        auto_ws = False
    else:
        base = os.environ.get("TMPDIR") or tempfile.gettempdir()
        workspace = Path(tempfile.mkdtemp(prefix="live-parallel-smoke-",
                                          dir=base))
        auto_ws = True
    say("workspace: %s" % workspace)

    prompt = build_task(workspace)
    say("task: 2 slices with disjoint write sets %s | %s"
        % (PART1, PART2))

    cfg = load_config()
    dsh_bin = args.dsh_bin or str(getattr(cfg, "dsh_bin", "dsh") or "dsh")

    sampler = ProcessSampler(args.mimo_bin, dsh_bin, args.sample_interval)
    sampler.start()
    say("ps sampler started (mimo bin=%r, dsh bin=%r, interval=%.2fs)"
        % (args.mimo_bin, dsh_bin, args.sample_interval))

    t0 = utc_now()
    run, run_path, error = run_job(workspace, prompt, args.timeout,
                                   args.mimo_bin)
    t1 = utc_now()
    sampler.stop()
    sampler.join(timeout=5)
    say("job finished in %.1fs (%s)"
        % ((t1 - t0).total_seconds(), error or "ok"))

    report = {
        "workspace": str(workspace),
        "run_path": run_path,
        "started_utc": t0.isoformat(),
        "finished_utc": t1.isoformat(),
        "samples": len(sampler.samples),
        "error": error,
        "checks": {},
    }

    print("")
    print("==== LIVE PARALLEL SMOKE REPORT ====")
    failures = 0

    def emit(name, ok, evidence):
        nonlocal failures
        status = "PASS" if ok else "FAIL"
        if not ok:
            failures += 1
        print("[%s] %s" % (status, name))
        for line in evidence:
            print("    %s" % line)
        report["checks"][name] = {"ok": ok, "evidence": list(evidence)}

    if error or not isinstance(run, dict):
        emit("job completed", False,
             ["job error: %s" % (error or "no run record returned")])
        emit("Proof 1: overlap (mimo & dsh concurrent)", False,
             ["skipped: job did not produce a run record"])
        emit("Proof 2: disjoint outputs", False,
             ["skipped: job did not produce a run record"])
        emit("Proof 3: usage matches vendor logs", False,
             ["skipped: job did not produce a run record"])
    else:
        ok, ev = prove_overlap(sampler.samples)
        emit("Proof 1: overlap (mimo & dsh concurrent)", ok, ev)
        ok, ev = prove_disjoint(workspace, run)
        emit("Proof 2: disjoint outputs (each vendor wrote only its part)",
             ok, ev)
        ok, ev = prove_usage(workspace, run)
        emit("Proof 3: usage_by_vendor matches each vendor's own logs", ok, ev)

    verdict = "PASS" if failures == 0 else "FAIL"
    print("==== OVERALL: %s (%d failing proofs) ====" % (verdict, failures))
    if run_path:
        say("run record: %s" % run_path)
    if auto_ws and args.keep:
        say("workspace kept for inspection: %s" % workspace)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
