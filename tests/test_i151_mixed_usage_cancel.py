"""3.15.1 I.3 + I.4 — usage provenance honesty and cancel-kill of MiMo trees.

Covers (BRIEF_3.15.1 ``## I.`` items 3 and 4; tests that would have caught
the failures observed at commit 92d1945):

I.3  ``usage_by_vendor`` / ``cost_by_vendor`` / ``workers_status`` must come
     from each worker's real execution result (vendor = what ACTUALLY ran,
     per the result's ``transport``/``vendor``), never from the requested
     worker label.  The live bug: a mixed ``mimo`` + ``deepseek`` job ran two
     ``dsh`` processes (``mimo`` never ran) yet reported
     ``usage_by_vendor.mimo = $0.031``.

I.4  Cancelling a mixed job (and the ``mimo serve``/attach lifecycle) must
     kill the whole ``mimo`` process tree, including a grandchild that was
     spawned in its OWN session/process group (what the real node wrapper's
     vendor binary does).  The live bug: a cancelled ``mimo run`` was still
     alive 4h21m later because only the wrapper's process group was killed.

Both tests are ground-truth based: what ran is taken from the fakes' own
evidence (argv capture files, per-vendor usage logs, process tree pidfiles)
cross-checked with the execution results' ``transport``/``vendor`` fields, so
they stay valid regardless of which routing fix (I.1) has landed.

Fake contract (``tests/mimo_fakes.py`` / ``tests/fakes.py``, implemented by a
sibling builder):

* argv capture        -> env ``FAKE_MIMO_ARGV`` (JSONL append or one JSON doc)
* per-vendor usage    -> env ``FAKE_MIMO_USAGE`` (JSONL ``tokens_in``,
  ``tokens_out``, ``cost_usd``; ``FAKE_DSH_USAGE`` on the dsh side).  The
  older ``FAKE_*_USAGE_LOG`` spellings are accepted as aliases.
* tree mode           -> env ``FAKE_MIMO_MODE=tree`` (or ``--tree``): spawn a
  grandchild via ``os.setsid()``/``start_new_session`` — its own process
  group — write its pid to the file named by env
  ``FAKE_MIMO_GRANDCHILD_PIDFILE``, then sleep.

Suite: ``python -m unittest discover -s tests`` and pytest both collect this
file (plain ``unittest.TestCase``).  Everything is offline and deterministic;
blocking waits are bounded and each cancel test runs under a SIGALRM watchdog.
"""

import copy
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from crewforeman_mcp import harness as H
from crewforeman_mcp import platforms
from tests.fakes import base_env as dsh_base_env
from tests.fakes import write_fake_dsh
from tests.mimo_fakes import base_env as mimo_base_env
from tests.mimo_fakes import write_fake_mimo

try:
    from crewforeman_mcp import mimo_worker
except ImportError:  # tests run as top-level modules
    import mimo_worker  # type: ignore


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _load_records(path):
    """Read a fake's capture file: JSONL records OR one legacy JSON document.

    The pre-3.15.1 fakes wrote ``json.dumps(sys.argv)`` (one JSON document);
    the W1 fake contract appends one JSON line per invocation so concurrent
    mixed workers cannot clobber each other.  Accept both.
    """
    path = Path(path)
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    doc = None
    try:
        doc = json.loads(text)
    except ValueError:
        doc = None
    if isinstance(doc, dict):
        return [doc]
    if isinstance(doc, list):
        if doc and all(isinstance(x, str) for x in doc):
            return [{"argv0": doc[0], "argv": list(doc)}]
        return [x for x in doc if isinstance(x, dict)]
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
        elif isinstance(rec, list) and rec and all(isinstance(x, str) for x in rec):
            out.append({"argv0": rec[0], "argv": list(rec)})
    return out


def _unwrap_usage(rec):
    inner = rec.get("usage") if isinstance(rec.get("usage"), dict) else rec
    return inner or {}


def _usage_sum(path):
    """Sum a per-vendor fake usage log (``FAKE_*_USAGE``) into tokens/cost."""
    total = {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
    for rec in _load_records(path):
        u = _unwrap_usage(rec)
        total["tokens_in"] += int(
            u.get("tokens_in") or u.get("inputTokens") or u.get("input") or 0)
        total["tokens_out"] += int(
            u.get("tokens_out") or u.get("outputTokens") or u.get("output") or 0)
        total["cost_usd"] += float(
            u.get("cost_usd") or u.get("cost") or u.get("estimated_cost_usd") or 0.0)
    return total


def _norm_vendor(name):
    """Canonical vendor for comparisons: anything mimo-ish -> 'mimo', else 'dsh'."""
    text = str(name or "").strip().lower()
    return "mimo" if "mimo" in text else "dsh"


def _vendor_from_result(res):
    """Vendor that ACTUALLY ran, from an execution result (I.3 ground truth).

    ``res['transport']`` is hard evidence of what ran (``sdk``/``headless``/
    ``dsh``/``deepseek`` for the dsh side, ``mimo`` for the MiMo worker);
    ``res['vendor']`` is the already-honest label ``merge_vendor_results``
    derives from it.
    """
    if not isinstance(res, dict):
        return ""
    for key in ("transport", "vendor"):
        val = str(res.get(key) or "").strip()
        if val:
            return _norm_vendor(val)
    return ""


def _ps_stat(pid):
    """``ps -p PID -o stat=`` output ('' when the process is gone)."""
    try:
        out = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "stat="],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except Exception:
        return None  # ps unusable; caller falls back
    return (out.stdout or b"").decode("utf-8", "replace").strip()


def _ps_field(pid, field):
    try:
        out = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", field + "="],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except Exception:
        return None
    return (out.stdout or b"").decode("utf-8", "replace").strip() or None


def _pid_dead(pid, birth=None):
    """True when *pid* is absent or a zombie (I.4's 'poll ps for absence').

    *birth* (``ps -o lstart=`` snapshot) guards against pid reuse: a live
    pid whose start time changed is a different process and counts as dead.
    """
    stat = _ps_stat(pid)
    if stat is None:  # ps unavailable: portable liveness probe
        return not platforms.pid_alive(pid)
    if not stat:
        return True
    if stat[:1].upper() == "Z":
        return True
    if birth:
        now = _ps_field(pid, "lstart")
        if now is not None and now != birth:
            return True
    return False


def _wait_until(pred, timeout=15.0, interval=0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(interval)
    try:
        return bool(pred())
    except Exception:
        return False


class _Watchdog:
    """SIGALRM hard bound around a cancel test (POSIX)."""

    def __init__(self, seconds):
        self.seconds = int(seconds)
        self._prev = None

    def __enter__(self):
        if hasattr(signal, "SIGALRM"):
            def _boom(signum, frame):
                raise AssertionError(
                    "watchdog: test exceeded %ds (cancel path hung)" % self.seconds)
            self._prev = signal.signal(signal.SIGALRM, _boom)
            signal.alarm(self.seconds)
        return self

    def __exit__(self, *exc):
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)
            if self._prev is not None:
                signal.signal(signal.SIGALRM, self._prev)
        return False


def _flatten_vendor_map(mapping):
    """Normalize usage/cost maps to ``{vendor: {tokens_in, tokens_out, cost_usd}}``.

    Accepts the flat contract shape ``{vendor: {...}}`` AND the registry
    shape ``{worker_key: {vendor/requested_vendor/executed_vendor, usage}}``
    so a mis-keyed report cannot pass the assertions vacuously.
    """
    out = {}
    for key, val in (mapping or {}).items():
        if isinstance(val, (int, float)):
            rec = out.setdefault(str(key), {"tokens_in": 0, "tokens_out": 0,
                                           "cost_usd": 0.0})
            rec["cost_usd"] += float(val)
            continue
        if not isinstance(val, dict):
            continue
        nested = val.get("usage") if isinstance(val.get("usage"), dict) else val
        vendor = str(val.get("executed_vendor") or val.get("vendor") or key)
        rec = out.setdefault(vendor, {"tokens_in": 0, "tokens_out": 0,
                                      "cost_usd": 0.0})
        rec["tokens_in"] += int(
            nested.get("tokens_in") or nested.get("inputTokens") or 0)
        rec["tokens_out"] += int(
            nested.get("tokens_out") or nested.get("outputTokens") or 0)
        rec["cost_usd"] += float(
            nested.get("cost_usd") or nested.get("estimated_cost_usd")
            or nested.get("cost") or 0.0)
    return out


class _Cfg(dict):
    """Config usable as a mapping AND as an attribute object.

    The dsh launch path reads ``cfg.dsh_bin`` as an attribute
    (``harness.py:2733``, ``:3251``) while other code uses ``cfg.get`` /
    ``_cfg_text``; tests must support both dict and Config configs.
    """

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


class _Spec:
    """Minimal mutable target spec: attribute + mapping access.

    ``_run_one`` flips ``ms.provider`` on a ``copy.copy`` of the spec when the
    spec exposes a mutable ``provider`` attribute (a plain dict silently
    no-ops), so this shape is what makes both vendors really run in one mixed
    dispatch regardless of the I.1 routing state.
    """

    def __init__(self, **kw):
        self.__dict__.update(kw)

    def get(self, name, default=""):
        return self.__dict__.get(name, default)

    def as_dict(self):
        return dict(self.__dict__)


# Pre-dispatch disjoint partition (I.2's contract): a mixed run is only
# dispatched when PLAN.json/slices give disjoint write sets, so every test
# seeds this split and stays offline (no slice-planner call).
DEFAULT_SLICES = [
    {"name": "part-a", "goal": "Write file a.md", "write_set": ["a.md"]},
    {"name": "part-b", "goal": "Write file b.md", "write_set": ["b.md"]},
]


# ---------------------------------------------------------------------------
# fixture root: fake ``mimo`` + fake ``dsh`` wired as real binaries
# ---------------------------------------------------------------------------

def _loopback_bindable():
    """True when this sandbox permits a loopback bind (serve tests need it)."""
    import socket
    sock = None
    try:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        return True
    except OSError:
        return False
    finally:
        try:
            if sock is not None:
                sock.close()
        except Exception:
            pass


class _MixedRoot(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="i151-usage-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.fake_dsh = write_fake_dsh(self.root / "fake-dsh", mode="ok")
        self.dsh_argv = self.root / "dsh-argv.jsonl"
        self.mimo_argv = self.root / "mimo-argv.jsonl"
        self.dsh_usage = self.root / "dsh-usage.jsonl"
        self.mimo_usage = self.root / "mimo-usage.jsonl"
        self.grandchild_pidfile = self.root / "grandchild.pid"
        self._saved_env = dict(os.environ)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self._saved_env)

    def _install_env(self, fake_mimo, extra=None):
        env = dict(os.environ)
        env.update(dsh_base_env(self.root))
        env.update(mimo_base_env(self.root, fake_mimo))
        env["FAKE_DSH_ARGV"] = str(self.dsh_argv)
        env["FAKE_MIMO_ARGV"] = str(self.mimo_argv)
        # Per-vendor usage logs (FAKE_*_USAGE per the fake contract; the
        # *_LOG spellings are kept as aliases for either implementation).
        env["FAKE_MIMO_USAGE"] = str(self.mimo_usage)
        env["FAKE_DSH_USAGE"] = str(self.dsh_usage)
        env["FAKE_MIMO_USAGE_LOG"] = str(self.mimo_usage)
        env["FAKE_DSH_USAGE_LOG"] = str(self.dsh_usage)
        # I.3 ground truth for the dsh side flows through its session log
        # (the --json stream carries no usage); without this the harness
        # result honestly reports zeros while the ledger is nonzero.
        env["FAKE_DSH_SESSIONS"] = str(self.root / "sessions")
        # Tree-mode grandchild pidfile (contract: FAKE_MIMO_GRANDCHILD_PIDFILE).
        env["FAKE_MIMO_GRANDCHILD_PIDFILE"] = str(self.grandchild_pidfile)
        env["FAKE_MIMO_GRANDCHILD_PID"] = str(self.grandchild_pidfile)
        env.update(extra or {})
        os.environ.clear()
        os.environ.update(env)

    def _cfg(self, mimo_bin, **extra):
        cfg = _Cfg({
            "dsh_bin": str(self.fake_dsh),
            "dsh_provider": "deepseek",
            "dsh_model": "deepseek-flash",
            "dsh_sessions_dir": str(self.root / "sessions"),
            "mimo_bin": str(mimo_bin),
            "mimo_default_model": "mimo-default",
            "os_sandbox": "off",
        })
        cfg.update(extra)
        return cfg

    def _workers(self):
        spec = {"workers": [
            {"provider": "mimo", "agents": 1},
            {"provider": "deepseek", "agents": 1},
        ]}
        try:
            return H.parse_workers(spec)
        except Exception:
            return [
                {"provider": "mimo", "vendor": "mimo", "agents": 1},
                {"provider": "deepseek", "vendor": "deepseek", "agents": 1},
            ]

    def _dispatch(self, cfg, run, slices=None, **exec_kwargs):
        return H._dispatch_mixed_workers(
            cfg, str(self.workspace), "Build the thing.",
            self._workers(), run=run,
            slices=[dict(s) for s in (slices if slices is not None
                                      else DEFAULT_SLICES)],
            exec_kwargs=exec_kwargs)

    # -- ground truth helpers ------------------------------------------------

    @staticmethod
    def _exec_launches(records):
        """Launch records that are real executions (drop probes)."""
        out = []
        for rec in records:
            argv = [str(a) for a in (rec.get("argv") or [])]
            if len(argv) > 1 and argv[1] == "debug":
                continue  # e.g. `mimo debug paths` preflight, not the run
            if "Reply with exactly READY" in " ".join(argv):
                continue  # builder quota probe (exact model), not a worker
            out.append(rec)
        return out

    def _mimo_launches(self):
        return self._exec_launches(_load_records(self.mimo_argv))

    def _dsh_launches(self):
        return self._exec_launches(_load_records(self.dsh_argv))

    def _ran_vendors(self):
        """Vendors that REALLY ran: the fakes' own argv captures + usage logs."""
        ran = set()
        if self._mimo_launches() or _usage_sum(self.mimo_usage)["cost_usd"] \
                or _usage_sum(self.mimo_usage)["tokens_in"] \
                or _usage_sum(self.mimo_usage)["tokens_out"]:
            ran.add("mimo")
        if self._dsh_launches() or _usage_sum(self.dsh_usage)["cost_usd"] \
                or _usage_sum(self.dsh_usage)["tokens_in"] \
                or _usage_sum(self.dsh_usage)["tokens_out"]:
            ran.add("dsh")
        return ran

    def _assert_usage_matches_own_log(self, usage, key, log_path,
                                      probe_usage=None):
        """Reported usage for *key* must come from that fake's own usage log.

        Provenance: every log record's ``vendor`` field must name *key*'s
        vendor (the reported vendor equals each fake's own usage log, not the
        requested label).  Amounts: ``tokens_out`` and ``cost_usd`` are exact;
        ``tokens_in`` is bounded because the fake's ledger counts
        ``input + cache.read`` while the execution result reports ``input``
        only (mimo_worker keeps ``cache_read`` separate).

        The fake logs EVERY invocation including the pre-dispatch quota
        probe, while ``usage`` covers worker runs; pass the probe bucket
        (``merged["builder_probe_usage"]``) so worker + probe equals the
        log exactly.
        """
        if probe_usage:
            combined = {k: dict(v) for k, v in usage.items()}
            for vendor, pu in probe_usage.items():
                if not isinstance(pu, dict):
                    continue
                slot = combined.setdefault(
                    vendor, {"tokens_in": 0, "tokens_out": 0,
                             "cost_usd": 0.0})
                try:
                    slot["tokens_in"] += int(pu.get("tokens_in") or 0)
                    slot["tokens_out"] += int(pu.get("tokens_out") or 0)
                    if pu.get("cost_usd") is not None:
                        slot["cost_usd"] = round(
                            float(slot.get("cost_usd") or 0.0)
                            + float(pu.get("cost_usd")), 6)
                except (TypeError, ValueError):
                    pass
            usage = combined
        records = _load_records(log_path)
        self.assertTrue(
            records, "fake never wrote its usage log %s (FAKE_*_USAGE contract)"
            % log_path)
        for rec in records:
            logged_vendor = rec.get("vendor")
            if logged_vendor:
                self.assertEqual(
                    _norm_vendor(logged_vendor), _norm_vendor(key),
                    "usage log %s records vendor %r under reported key %r"
                    % (log_path, logged_vendor, key))
        logged = _usage_sum(log_path)
        reported = usage.get(key)
        self.assertIsNotNone(
            reported,
            "usage_by_vendor has no entry for %r (keys=%r)"
            % (key, sorted(usage)))
        self.assertGreater(
            int(reported.get("tokens_in") or 0), 0,
            "reported tokens_in for %r are zero despite its own log %s"
            % (key, log_path))
        self.assertLessEqual(
            int(reported.get("tokens_in") or 0), logged["tokens_in"],
            "tokens_in for %r exceeds its own usage log %s (%r > %r)"
            % (key, log_path, reported.get("tokens_in"), logged["tokens_in"]))
        self.assertEqual(reported.get("tokens_out"), logged["tokens_out"],
                         "tokens_out for %r != its own usage log %s" % (key, log_path))
        self.assertAlmostEqual(
            float(reported.get("cost_usd") or 0.0), logged["cost_usd"], places=6,
            msg="cost_usd for %r != its own usage log %s" % (key, log_path))


# ---------------------------------------------------------------------------
# I.3 — usage provenance
# ---------------------------------------------------------------------------

class TestI3UsageVendorHonesty(_MixedRoot):
    """I.3 — never report a vendor that did not run; vendor = what ran."""

    def test_vendor_that_did_not_run_is_absent_from_usage(self):
        """Requested-as-``mimo`` worker that executed dsh must not bill mimo.

        Construction (stable across fix states): the ``mimo`` binary does not
        exist.  At 92d1945 the silent ``provider`` flip no-ops for the
        builder model_spec, so the 'mimo'-requested worker ACTUALLY executes
        dsh (transport != mimo) while the registry records the requested
        label; once the I.1 routing fix lands the worker instead fails to
        start.  Either way mimo never runs, and it must be ABSENT from
        ``usage_by_vendor`` / ``cost_by_vendor``.

        Expected at 92d1945 (the live bug): ``usage_by_vendor.mimo`` is
        populated from that dsh run — this is ``usage_by_vendor.mimo=$0.031``
        though mimo never ran.
        """
        missing_mimo = self.root / "no-such-mimo"
        self._install_env(missing_mimo)
        run = {}
        merged = self._dispatch(self._cfg(missing_mimo), run)

        # Ground truth: mimo never launched; dsh did (the deepseek worker,
        # plus at 92d1945 the requested-mimo worker's dsh fall-through).
        self.assertEqual(self._mimo_launches(), [],
                         "mimo must not have launched (binary missing)")
        self.assertTrue(self._dsh_launches(),
                        "dsh must have launched (deepseek worker and/or the "
                        "requested-mimo worker's dsh fall-through): %r" % merged)

        usage = _flatten_vendor_map(run.get("usage_by_vendor"))
        cost = _flatten_vendor_map(run.get("cost_by_vendor"))
        # A vendor that did not run must be absent from usage AND cost
        # (raw contract shape and normalized shape).
        self.assertNotIn(
            "mimo", run.get("usage_by_vendor") or {},
            "mimo did not run yet appears in usage_by_vendor: %r"
            % run.get("usage_by_vendor"))
        self.assertNotIn(
            "mimo", run.get("cost_by_vendor") or {},
            "mimo did not run yet appears in cost_by_vendor: %r"
            % run.get("cost_by_vendor"))
        self.assertNotIn(
            "mimo", usage,
            "mimo did not run yet appears in usage_by_vendor: %r" % usage)
        self.assertNotIn(
            "mimo", cost,
            "mimo did not run yet appears in cost_by_vendor: %r" % cost)
        self.assertEqual(
            [k for k in usage if _norm_vendor(k) == "mimo"], [],
            "no mimo-ish key may be reported when mimo never ran: %r" % usage)

        # The reported vendor must match what ACTUALLY ran (execution
        # result's transport/vendor), not the requested label.
        ran = self._ran_vendors()
        self.assertEqual(ran, {"dsh"},
                         "ground truth: only dsh ran (argv captures %r / %r)"
                         % (self._mimo_launches(), self._dsh_launches()))
        self.assertEqual({_norm_vendor(k) for k in usage}, ran,
                         "usage_by_vendor keys %r != vendors that ran %r"
                         % (sorted(usage), sorted(ran)))
        self.assertEqual({_norm_vendor(k) for k in cost}, ran,
                         "cost_by_vendor keys %r != vendors that ran %r"
                         % (sorted(cost), sorted(ran)))
        # ...and the execution results agree with the launch evidence.
        real = set()
        for r in (merged.get("per_vendor") or []):
            if isinstance(r, dict) and str(r.get("status") or "").lower() == "error":
                continue  # a failed launch executed no vendor
            v = _vendor_from_result(r)
            if v:
                real.add(v)
        self.assertTrue(real <= ran,
                        "execution results claim %r but only %r launched"
                        % (sorted(real), sorted(ran)))

        # Cost is attributed to the vendor that ran: non-zero spend may only
        # sit under a vendor whose own process actually produced it.
        for key, amounts in cost.items():
            self.assertEqual(_norm_vendor(key), "dsh",
                             "cost attributed to %r which never ran" % key)
            self.assertGreaterEqual(float(amounts["cost_usd"]), 0.0, key)

        # workers_status must not claim success for a vendor that never ran.
        for entry in run.get("workers_status") or []:
            vend = str(entry.get("vendor") or "")
            status = str(entry.get("status") or "").lower()
            if _norm_vendor(vend) == "mimo" and status not in (
                    "failed", "error", "cancelled", "canceled"):
                self.fail(
                    "workers_status reports %r as %r but mimo never ran: %r"
                    % (vend, status, run.get("workers_status")))

    def test_reported_vendor_matches_execution_result(self):
        """Positive control: both vendors really run -> both are reported and
        each reported vendor equals its own fake's usage log.

        ``model_spec`` is a mutable spec whose ``provider`` flip DOES take
        effect, so the mimo worker routes to the mimo binary and the deepseek
        worker to dsh in a single mixed dispatch (at 92d1945 and after).
        """
        fake_mimo = write_fake_mimo(self.root / "fake-mimo", mode="ok")
        self._install_env(fake_mimo)
        run = {}
        merged = self._dispatch(
            self._cfg(fake_mimo), run,
            model_spec=_Spec(provider="deepseek", model="deepseek-flash",
                             vendor="deepseek", dsh_bin=str(self.fake_dsh),
                             mimo_bin=str(fake_mimo)))

        # Both vendors really ran (probe invocations like `mimo debug paths`
        # are excluded; argv captures are per-invocation JSONL).
        self.assertEqual(
            len(self._mimo_launches()), 1,
            "expected exactly one mimo execution launch, got %r"
            % self._mimo_launches())
        self.assertGreaterEqual(
            len(self._dsh_launches()), 1,
            "expected at least one dsh execution launch, got %r"
            % self._dsh_launches())
        mimo_run = self._mimo_launches()[0]
        dsh_run = self._dsh_launches()[-1]
        self.assertIn("mimo", str(mimo_run.get("argv0") or ""))
        self.assertIn("dsh", str(dsh_run.get("argv0") or ""))

        usage = _flatten_vendor_map(run.get("usage_by_vendor"))
        cost = _flatten_vendor_map(run.get("cost_by_vendor"))
        ran = self._ran_vendors()
        self.assertEqual(ran, {"mimo", "dsh"}, "both fakes must have run")
        self.assertEqual({_norm_vendor(k) for k in usage}, ran,
                         "usage_by_vendor keys %r != vendors that ran %r"
                         % (sorted(usage), sorted(ran)))
        self.assertEqual({_norm_vendor(k) for k in cost}, ran,
                         "cost_by_vendor keys %r != vendors that ran %r"
                         % (sorted(cost), sorted(ran)))
        self.assertNotEqual([k for k in usage if _norm_vendor(k) == "mimo"], [],
                            "mimo ran but is missing from usage_by_vendor: %r"
                            % usage)

        # Reported vendor comes from the execution result (transport), not
        # the requested label: every per_vendor entry names the transport's
        # vendor and matches the launch evidence.
        per_vendor = merged.get("per_vendor") or []
        self.assertTrue(per_vendor, "merged result lost per_vendor entries")
        executed = []
        for res in per_vendor:
            if isinstance(res, dict) and str(res.get("status") or "").lower() == "error":
                continue
            real = _vendor_from_result(res)
            self.assertIn(real, ran, res)
            executed.append(real)
        self.assertEqual(
            sorted(set(executed)), ["dsh", "mimo"],
            "per_vendor must cover exactly the two executed transports: %r"
            % per_vendor)

        # Each reported vendor equals its own fake's usage log.
        self.assertTrue(self.mimo_usage.exists(),
                        "fake mimo did not write its usage log "
                        "(FAKE_MIMO_USAGE contract)")
        self.assertTrue(self.dsh_usage.exists(),
                        "fake dsh did not write its usage log "
                        "(FAKE_DSH_USAGE contract)")
        self._assert_usage_matches_own_log(
            usage, next(k for k in usage if _norm_vendor(k) == "mimo"),
            self.mimo_usage,
            probe_usage=merged.get("builder_probe_usage"))
        self._assert_usage_matches_own_log(
            usage, next(k for k in usage if _norm_vendor(k) == "dsh"),
            self.dsh_usage,
            probe_usage=merged.get("builder_probe_usage"))


# ---------------------------------------------------------------------------
# I.4 — cancel kills the whole tree, incl. a re-grouped grandchild
# ---------------------------------------------------------------------------

@unittest.skipUnless(os.name == "posix", "process-tree semantics are POSIX")
class TestI4CancelKillsGrandchild(_MixedRoot):
    """I.4 — cancel must walk beyond the wrapper's process group.

    The fake ``mimo`` in tree mode spawns a grandchild in its OWN
    session/process group (``os.setsid()``/``start_new_session`` — like the
    real node wrapper's vendor binary) and writes its pid to
    ``FAKE_MIMO_GRANDCHILD_PIDFILE``.  At 92d1945 cancel only kills the
    wrapper's group, so the re-grouped grandchild survives; these tests fail
    on that commit and pass once the tree-kill fix lands.
    """

    def _tree_env(self):
        return {
            "FAKE_MIMO_MODE": "tree",
            "FAKE_MIMO_SERVE_MODE": "tree",
            "FAKE_MIMO_SLEEP": "30",
            "FAKE_DSH_MODE": "slow",
        }

    def _snapshot_grandchildren(self):
        """All pids the fake ever recorded (guards the two-worker write race)."""
        pids = set()
        path = self.grandchild_pidfile
        if path.exists():
            for rec in _load_records(path):
                for key in ("pid", "grandchild", "grandchild_pid"):
                    if rec.get(key) is not None:
                        try:
                            pids.add(int(rec[key]))
                        except (TypeError, ValueError):
                            pass
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.isdigit():
                    pids.add(int(line))
        return pids

    def _wait_for_grandchild(self, timeout=30.0):
        seen = set()
        def _poll():
            seen.update(self._snapshot_grandchildren())
            return bool(seen)
        self.assertTrue(_wait_until(_poll, timeout=timeout),
                        "fake mimo never spawned a grandchild "
                        "(FAKE_MIMO_MODE=tree / FAKE_MIMO_GRANDCHILD_PIDFILE "
                        "contract missing?)")
        return seen

    def _assert_all_dead(self, pids, who):
        deadline = time.time() + 15.0
        births = {pid: _ps_field(pid, "lstart") for pid in pids}
        alive = set(pids)
        while time.time() < deadline and alive:
            alive = {pid for pid in alive if not _pid_dead(pid, births.get(pid))}
            if alive:
                time.sleep(0.2)
        self.assertEqual(
            alive, set(),
            "%s: grandchild(ren) %s survived cancel (own process group) — "
            "tree kill must walk beyond the wrapper's process group"
            % (who, sorted(alive)))

    def test_mixed_cancel_kills_regrouped_grandchild(self):
        """``_dispatch_mixed_workers`` cancel path (reg.cancel_all)."""
        fake_mimo = write_fake_mimo(self.root / "fake-mimo", mode="tree")
        # Both binary knobs point at the tree fake (named ``mimo``): whichever
        # transport the workers resolve to at 92d1945, the tree fake is what
        # launches, so the grandchild exists in every fix state.
        cfg = self._cfg(fake_mimo, dsh_bin=str(fake_mimo))
        self._install_env(fake_mimo, self._tree_env())
        state = {"cancel": False}

        def cancel_check(*_a, **_k):
            if state["cancel"]:
                return True
            if self._snapshot_grandchildren():
                state["cancel"] = True
                return True
            return False

        run = {}
        done = threading.Event()
        errors = []

        def _go():
            try:
                self._dispatch(cfg, run, cancel_check=cancel_check)
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
            finally:
                done.set()

        with _Watchdog(120):
            thread = threading.Thread(target=_go, daemon=True)
            thread.start()
            pids = self._wait_for_grandchild()
            self.assertTrue(done.wait(90),
                            "dispatch did not finish after cancel")
            # Re-read: a second grandchild may have overwritten the pidfile.
            pids.update(self._snapshot_grandchildren())
            self.assertFalse(errors, "dispatch raised: %r" % errors)
            self.assertTrue(pids, "no grandchild recorded")
            self._assert_all_dead(pids, "mixed _dispatch_mixed_workers cancel")

    def test_serve_cancel_kills_regrouped_grandchild(self):
        """``MimoServer`` serve/attach cancel path (stop/cleanup)."""
        if not _loopback_bindable():
            self.skipTest("loopback bind is blocked by the sandbox")
        fake_mimo = write_fake_mimo(self.root / "fake-mimo", mode="tree")
        cfg = self._cfg(fake_mimo)
        self._install_env(fake_mimo, self._tree_env())
        serve = mimo_worker.MimoServer(cfg, mimo_bin=str(fake_mimo))
        try:
            with _Watchdog(120):
                serve.start()
                pids = self._wait_for_grandchild()
        finally:
            try:
                serve.stop()
            except Exception:
                pass
            try:
                serve.cleanup()
            except Exception:
                pass
        pids.update(self._snapshot_grandchildren())
        self._assert_all_dead(pids, "MimoServer serve/attach cancel")


if __name__ == "__main__":
    unittest.main()
