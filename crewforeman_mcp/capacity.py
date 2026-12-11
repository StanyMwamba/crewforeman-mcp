"""Shared effective-capacity calculation for automatic team sizing.

Consumers (harness sizing, authority/admission, and the ``--capacity``
probe) must not re-derive these numbers themselves; they call
:func:`effective_capacity` so every layer agrees on the same resolved
``concurrency``, ``total_capacity``, ``default_subagents``,
``subagent_soft_cap``, and ``max_explicit_subagents``.
Omitting ``resources`` auto-detects host resources (or honours
``cfg["capacity_resources"]``); passing ``None``/garbage/``{}``
explicitly means "unknown" and yields the fallback values.

Heuristic (hardware-derived, conservative)
------------------------------------------
From a resources dict as returned by
``resources.detect_resources()`` (``effective_cpus`` and
``total_ram_bytes``; either may be ``None``/unknown):

* CPU bound: ``max(1, effective_cpus - CPU_RESERVE)`` with
  ``CPU_RESERVE = 2`` CPUs kept free for the parent process and OS
  (1 CPU -> 1, 2 -> 1, 3 -> 1, 4 -> 2, 8 -> 6, 32 -> 30).
* RAM bound: ``max(1, (total_ram_bytes - RAM_RESERVE_BYTES) //
  RAM_PER_AGENT_BYTES)`` with a 1 GiB reserve and 768 MiB budgeted per
  concurrent agent (<= 1 GiB usable -> 1; 2 GiB -> 1, 4 GiB -> 4,
  8 GiB -> 9, 16 GiB -> 20, 64 GiB -> 84).
* ``concurrency`` is the minimum of the known bounds, clamped to
  ``[1, MAX_CONCURRENCY]``.
* ``total_capacity = min(MAX_TOTAL_CAPACITY, concurrency *
  TOTAL_WAVES)`` (4 sequential waves), ``subagent_soft_cap`` and
  ``max_explicit_subagents`` both equal ``total_capacity``, and
  ``default_subagents = min(total_capacity, max(1, 2 * concurrency))``.

Inferred vs. measured
---------------------
``detect_resources()`` may *measure* CPUs/RAM from the OS (affinity,
cgroups, ``cpu_count``, meminfo, sysctl, ...; see its
``cpu_measured``/``ram_measured`` flags).  The arithmetic above is
nevertheless only ever **inferred**: ``basis`` is ``"inferred"`` when
at least one bound was known and ``"fallback"`` otherwise, never
``"measured"``.  Explicit config caps are labelled ``"config"`` in
``sources``; a caller-supplied vendor limit is labelled with the
caller's ``vendor_source`` (config/documented/probe), because this
module cannot know how the caller obtained it.

Fallback and ceilings
---------------------
When neither dimension is usable, ``concurrency`` falls back to
``FALLBACK_CONCURRENCY`` (2) and ``total_capacity`` to
``FALLBACK_TOTAL_CAPACITY`` (8).  ``MAX_CONCURRENCY`` (64) and
``MAX_TOTAL_CAPACITY`` (256) are hard safety ceilings, **not**
defaults or targets: they only clamp absurd hardware-derived values.

Explicit caps and vendor limits
-------------------------------
Explicit positive config caps only *tighten* (``min``) the derived
values.  ``0`` disables ``default_subagents``/``subagent_soft_cap``
(preserved semantics; auto sizing off) while ``0``/``"auto"`` for
``max_explicit_subagents`` means "auto".  A vendor concurrency limit
tightens only ``concurrency`` and deliberately does **not** reduce
``total_capacity``: waves run sequentially, so a per-wave limit does
not shrink the total work.  ``concurrency`` is finally capped by the
resolved total so a wave can never exceed the total budget.

Every public function here never raises: ``None``/non-dict/garbage
resources are "unknown", ``bool`` is not an int anywhere, and garbage
caps normalise to ``"auto"``.  Only the standard library is used.
"""

try:
    from collections.abc import Mapping
except Exception:  # pragma: no cover - very old/odd interpreters
    Mapping = dict  # type: ignore

from typing import Dict, Optional

__all__ = [
    "CPU_RESERVE",
    "RAM_RESERVE_BYTES",
    "RAM_PER_AGENT_BYTES",
    "TOTAL_WAVES",
    "MAX_CONCURRENCY",
    "MAX_TOTAL_CAPACITY",
    "FALLBACK_CONCURRENCY",
    "FALLBACK_TOTAL_CAPACITY",
    "AUTO_KEYS",
    "derive_capacity",
    "normalised_cap",
    "effective_capacity",
    "effective_max_explicit",
    "effective_soft_cap",
    "effective_default_subagents",
    "fallback_concurrency",
    "capacity_report",
]

CPU_RESERVE = 2
RAM_RESERVE_BYTES = 1 << 30
RAM_PER_AGENT_BYTES = 768 << 20
TOTAL_WAVES = 4
MAX_CONCURRENCY = 64
MAX_TOTAL_CAPACITY = 256
FALLBACK_CONCURRENCY = 2
FALLBACK_TOTAL_CAPACITY = 8
AUTO_KEYS = ("default_subagents", "subagent_soft_cap", "max_explicit_subagents")

# Sentinel for "resources argument not supplied" (auto-detect), distinct
# from an explicitly supplied None/garbage resources value (unknown ->
# fallback).  Omitting the argument keeps the historical behaviour of
# detecting host resources / honouring cfg["capacity_resources"].
_UNSET = object()

_RESOURCE_KEYS = (
    "effective_cpus",
    "total_ram_bytes",
    "cpu_source",
    "ram_source",
    "cpu_measured",
    "ram_measured",
    "platform",
)


def _is_int(value):
    # type: (object) -> bool
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_cpus(value):
    # type: (object) -> Optional[int]
    if _is_int(value) and value >= 1:
        return int(value)
    return None


def _valid_ram(value):
    # type: (object) -> Optional[int]
    if _is_int(value) and value > 0:
        return int(value)
    return None


def _dict_get(mapping, key):
    # type: (object, str) -> object
    try:
        if isinstance(mapping, Mapping):
            return mapping.get(key)
    except Exception:
        return None
    return None


def _clean_text(value):
    # type: (object) -> str
    # Labels only (e.g. "sysctl", "cpu_count"): never echo paths, secrets
    # or arbitrary caller text into reports.
    if isinstance(value, str) and value and len(value) <= 32:
        if not any(ch in value for ch in ("/", "\\")) and not any(
                ch.isspace() for ch in value):
            return value
    return "unknown"


def _sanitise_resources(resources):
    # type: (object) -> Dict[str, object]
    """Keep only the seven public resource keys, with valid values."""
    cpus = _valid_cpus(_dict_get(resources, "effective_cpus"))
    ram = _valid_ram(_dict_get(resources, "total_ram_bytes"))
    cpu_measured = _dict_get(resources, "cpu_measured")
    ram_measured = _dict_get(resources, "ram_measured")
    return {
        "effective_cpus": cpus,
        "total_ram_bytes": ram,
        "cpu_source": _clean_text(_dict_get(resources, "cpu_source")),
        "ram_source": _clean_text(_dict_get(resources, "ram_source")),
        "cpu_measured": (
            cpu_measured if isinstance(cpu_measured, bool) and cpus is not None
            else cpus is not None
        ),
        "ram_measured": (
            ram_measured if isinstance(ram_measured, bool) and ram is not None
            else ram is not None
        ),
        "platform": _clean_text(_dict_get(resources, "platform")),
    }


def normalised_cap(value):
    # type: (object) -> object
    """Normalise a cap value to ``"auto"``, ``0``, or a positive int.

    Positive ints and digit strings (``"6"``, ``" 6 "``, ``"+6"``)
    become ints; ``0``/``"0"`` become ``0``.  ``None``, ``""``,
    ``"auto"`` (any case), negatives, bools, floats, and any other
    garbage become ``"auto"``.  Never raises.
    """
    try:
        if isinstance(value, bool):
            return "auto"
        if isinstance(value, int):
            return int(value) if value >= 0 else "auto"
        if isinstance(value, str):
            text = value.strip()
            if not text or text.lower() == "auto":
                return "auto"
            digits = text[1:] if text.startswith("+") else text
            if digits and digits.isascii() and digits.isdigit():
                return int(digits)
            return "auto"
        return "auto"
    except Exception:
        return "auto"


def _cfg_get(cfg, name, default=None):
    # type: (object, str, object) -> object
    """``dict.get`` or ``getattr`` access that never raises."""
    try:
        if cfg is None:
            return default
        if isinstance(cfg, Mapping):
            return cfg.get(name, default)
        return getattr(cfg, name, default)
    except Exception:
        return default


def _explicit_cap(cfg, key):
    # type: (object, str) -> object
    """Normalised explicit cap for ``key``; missing key -> ``"auto"``."""
    return normalised_cap(_cfg_get(cfg, key, None))


def derive_capacity(resources):
    # type: (object) -> Dict[str, object]
    """Derive capacity purely from a resources dict. Never raises.

    ``resources`` is a ``detect_resources()``-shaped dict (or ``None`` /
    garbage, meaning "unknown").  Returns ``concurrency``,
    ``total_capacity``, ``default_subagents``, ``subagent_soft_cap``,
    ``max_explicit_subagents``, ``basis`` (``"inferred"`` when at
    least one hardware bound was known, else ``"fallback"``), and
    human-readable ``reasons`` naming each bound.
    """
    try:
        cpus = _valid_cpus(_dict_get(resources, "effective_cpus"))
        ram = _valid_ram(_dict_get(resources, "total_ram_bytes"))
        reasons = []  # type: list
        cpu_bound = None  # type: Optional[int]
        ram_bound = None  # type: Optional[int]

        if cpus is not None:
            cpu_bound = max(1, cpus - CPU_RESERVE)
            reasons.append(
                "cpu bound {} ({} effective CPUs minus {} reserved)".format(
                    cpu_bound, cpus, CPU_RESERVE
                )
            )
        if ram is not None:
            usable = ram - RAM_RESERVE_BYTES
            if usable <= 0:
                ram_bound = 1
            else:
                ram_bound = max(1, usable // RAM_PER_AGENT_BYTES)
            # Absurd RAM values must not overflow float() and discard a
            # valid CPU bound: fall back to whole-GiB integer arithmetic.
            if ram < (1 << 62):
                ram_text = "{:.1f}".format(ram / float(1 << 30))
            else:
                ram_text = "{}".format(ram >> 30)
            reasons.append(
                "ram bound {} ({} GiB total, {:.1f} GiB reserve, "
                "{} MiB per concurrent agent)".format(
                    ram_bound,
                    ram_text,
                    RAM_RESERVE_BYTES / float(1 << 30),
                    RAM_PER_AGENT_BYTES >> 20,
                )
            )

        bounds = [b for b in (cpu_bound, ram_bound) if b is not None]
        if not bounds:
            concurrency = FALLBACK_CONCURRENCY
            basis = "fallback"
            reasons.append(
                "concurrency {} (fallback; no usable cpu or ram bound "
                "known, hardware resources unknown)".format(concurrency)
            )
        else:
            raw = min(bounds)
            concurrency = max(1, min(MAX_CONCURRENCY, raw))
            basis = "inferred"
            if cpu_bound is not None and ram_bound is not None:
                reasons.append(
                    "concurrency {} = min(cpu, ram) "
                    "[inferred from hardware]".format(concurrency)
                )
            elif cpu_bound is not None:
                reasons.append(
                    "concurrency {} = cpu bound "
                    "[inferred from hardware]".format(concurrency)
                )
            else:
                reasons.append(
                    "concurrency {} = ram bound "
                    "[inferred from hardware]".format(concurrency)
                )
            if raw > MAX_CONCURRENCY:
                reasons.append(
                    "concurrency clamped to ceiling {} "
                    "(MAX_CONCURRENCY safety bound, not a default)".format(
                        MAX_CONCURRENCY
                    )
                )

        total_capacity = min(MAX_TOTAL_CAPACITY, concurrency * TOTAL_WAVES)
        if total_capacity < concurrency:
            total_capacity = concurrency
        default_subagents = min(total_capacity, max(1, concurrency * 2))
        return {
            "concurrency": int(concurrency),
            "total_capacity": int(total_capacity),
            "default_subagents": int(default_subagents),
            "subagent_soft_cap": int(total_capacity),
            "max_explicit_subagents": int(total_capacity),
            "basis": basis,
            "reasons": reasons,
        }
    except Exception:
        total_capacity = FALLBACK_TOTAL_CAPACITY
        return {
            "concurrency": int(FALLBACK_CONCURRENCY),
            "total_capacity": int(total_capacity),
            "default_subagents": int(
                min(total_capacity, max(1, FALLBACK_CONCURRENCY * 2))
            ),
            "subagent_soft_cap": int(total_capacity),
            "max_explicit_subagents": int(total_capacity),
            "basis": "fallback",
            "reasons": [
                "concurrency {} (fallback; hardware resources unknown)".format(
                    FALLBACK_CONCURRENCY
                )
            ],
        }


def _resolve_resources(cfg, resources):
    # type: (object, object) -> object
    """Resolve the resources mapping to derive from. Never raises.

    An explicitly supplied mapping is used as-is (``{}`` means
    unknown).  An explicitly supplied ``None``/garbage value means
    "unknown" and yields the fallback derivation (empty mapping),
    never a host probe.  Only when the argument is omitted entirely
    (the ``_UNSET`` sentinel) do we honour
    ``cfg["capacity_resources"]`` or detect host resources.
    """
    if resources is _UNSET:
        injected = _cfg_get(cfg, "capacity_resources", None)
        if isinstance(injected, Mapping):
            return injected
        try:
            try:
                from . import resources as resources_mod
            except Exception:
                from crewforeman_mcp import resources as resources_mod  # type: ignore
            detected = resources_mod.detect_resources()
            return detected if isinstance(detected, Mapping) else {}
        except Exception:
            return {}
    if isinstance(resources, Mapping):
        return resources
    return {}


def effective_capacity(cfg=None, resources=_UNSET, vendor_limit=None, vendor_source=None):
    # type: (object, object, object, object) -> Dict[str, object]
    """Derived capacity tightened by explicit caps and a vendor limit.

    Returns the :func:`derive_capacity` dict with resolved values,
    plus sanitised ``resources``, per-key ``sources`` (``derived``,
    ``max_explicit``, ``subagent_soft_cap``, ``default_subagents``,
    ``concurrency``), and ``explicit`` normalised caps.  Explicit
    positive caps and a positive ``vendor_limit`` only tighten via
    ``min``; a vendor limit never reduces ``total_capacity`` (waves
    run sequentially).  Never raises.
    """
    try:
        raw_resources = _resolve_resources(cfg, resources)
        sanitised = _sanitise_resources(raw_resources)
        derived = derive_capacity(raw_resources)
        basis = derived["basis"]
        d_conc = int(derived["concurrency"])
        d_total = int(derived["total_capacity"])
        d_default = int(derived["default_subagents"])
        reasons = list(derived["reasons"])
        explicit = dict(
            (key, _explicit_cap(cfg, key)) for key in AUTO_KEYS
        )

        # -- max_explicit_subagents / total_capacity -------------------
        exp_max = explicit.get("max_explicit_subagents", "auto")
        if _is_int(exp_max) and exp_max > 0:
            total_resolved = min(d_total, int(exp_max))
            max_source = "config"
            if total_resolved < d_total:
                reasons.append(
                    "explicit max_explicit_subagents={} tightens total "
                    "{} -> {}".format(exp_max, d_total, total_resolved)
                )
        else:
            total_resolved = d_total
            max_source = basis

        # -- subagent_soft_cap -----------------------------------------
        # Soft cap may never exceed the resolved total (which already
        # reflects a positive max_explicit_subagents), so the auto
        # soft cap follows total_resolved, not the raw derived total.
        exp_soft = explicit.get("subagent_soft_cap", "auto")
        if _is_int(exp_soft) and exp_soft > 0:
            soft_resolved = min(total_resolved, int(exp_soft))
            soft_source = "config"
            if soft_resolved < d_total:
                reasons.append(
                    "explicit subagent_soft_cap={} tightens subagent_soft_cap "
                    "{} -> {}".format(exp_soft, d_total, soft_resolved)
                )
        elif _is_int(exp_soft) and exp_soft == 0:
            soft_resolved = 0
            soft_source = "config"
            reasons.append(
                "explicit subagent_soft_cap=0 tightens subagent_soft_cap "
                "{} -> 0 (automatic sizing disabled)".format(d_total)
            )
        else:
            soft_resolved = total_resolved
            soft_source = basis
            if soft_resolved < d_total:
                reasons.append(
                    "max_explicit_subagents={} tightens subagent_soft_cap "
                    "{} -> {}".format(total_resolved, d_total, soft_resolved)
                )

        # -- default_subagents ------------------------------------------
        # Default may never exceed the resolved soft cap (hence never
        # the resolved total); soft=0 disables automatic sizing, so
        # the default is 0 whether it was explicit-positive or auto.
        exp_def = explicit.get("default_subagents", "auto")
        if soft_resolved == 0:
            default_resolved = 0
            if _is_int(exp_def) and exp_def == 0:
                default_source = "config"
            elif _is_int(exp_def) and exp_def > 0:
                default_source = "config"
            else:
                default_source = soft_source
            reasons.append(
                "subagent_soft_cap=0 disables automatic sizing; "
                "default_subagents {} -> 0".format(d_default)
            )
        elif _is_int(exp_def) and exp_def > 0:
            default_source = "config"
            default_resolved = min(d_default, int(exp_def), soft_resolved)
            if default_resolved < d_default:
                reasons.append(
                    "explicit default_subagents={} tightens default "
                    "{} -> {}".format(exp_def, d_default, default_resolved)
                )
        elif _is_int(exp_def) and exp_def == 0:
            default_resolved = 0
            default_source = "config"
            reasons.append(
                "explicit default_subagents=0 tightens default {} -> 0 "
                "(automatic sizing disabled)".format(d_default)
            )
        else:
            default_resolved = d_default
            default_source = basis
            if soft_resolved < default_resolved:
                reasons.append(
                    "subagent_soft_cap={} tightens default {} -> {}".format(
                        soft_resolved, default_resolved, soft_resolved
                    )
                )
                default_resolved = soft_resolved

        # -- concurrency (vendor limit tightens only this) --------------
        vendor_norm = normalised_cap(vendor_limit)
        if _is_int(vendor_norm) and vendor_norm > 0:
            conc_after_vendor = min(d_conc, int(vendor_norm))
            if conc_after_vendor < d_conc:
                # Credit the vendor source only when it actually tightens.
                if isinstance(vendor_source, str) and vendor_source:
                    conc_source = vendor_source
                else:
                    conc_source = "config"
                reasons.append(
                    "vendor limit {} ({}) tightens concurrency {} -> {}".format(
                        vendor_norm, conc_source, d_conc, conc_after_vendor
                    )
                )
            else:
                conc_source = basis
        else:
            conc_after_vendor = d_conc
            conc_source = basis

        concurrency = conc_after_vendor
        if total_resolved >= 1:
            concurrency = min(concurrency, max(1, total_resolved))
        if concurrency < conc_after_vendor:
            reasons.append(
                "max_explicit_subagents={} tightens concurrency {} -> {}".format(
                    total_resolved, conc_after_vendor, concurrency
                )
            )
        if concurrency < 1:
            concurrency = 1

        sources = {
            "derived": basis,
            "max_explicit": max_source,
            "subagent_soft_cap": soft_source,
            "default_subagents": default_source,
            "concurrency": conc_source,
        }
        return {
            "concurrency": int(concurrency),
            "total_capacity": int(total_resolved),
            "default_subagents": int(max(0, default_resolved)),
            "subagent_soft_cap": int(max(0, soft_resolved)),
            "max_explicit_subagents": int(total_resolved),
            "basis": basis,
            "reasons": reasons,
            "resources": sanitised,
            "sources": sources,
            "explicit": explicit,
        }
    except Exception:
        derived = derive_capacity(None)
        return {
            "concurrency": int(derived["concurrency"]),
            "total_capacity": int(derived["total_capacity"]),
            "default_subagents": int(derived["default_subagents"]),
            "subagent_soft_cap": int(derived["subagent_soft_cap"]),
            "max_explicit_subagents": int(derived["max_explicit_subagents"]),
            "basis": derived["basis"],
            "reasons": list(derived["reasons"]),
            "resources": _sanitise_resources(None),
            "sources": {
                "derived": derived["basis"],
                "max_explicit": derived["basis"],
                "subagent_soft_cap": derived["basis"],
                "default_subagents": derived["basis"],
                "concurrency": derived["basis"],
            },
            "explicit": dict((key, "auto") for key in AUTO_KEYS),
        }


def _resolved_int(cfg, resources, key):
    # type: (object, object, str) -> int
    try:
        value = effective_capacity(cfg=cfg, resources=resources).get(key)
        if _is_int(value) and value >= 0:
            return int(value)
    except Exception:
        pass
    return int(FALLBACK_TOTAL_CAPACITY)


def effective_max_explicit(cfg=None, resources=_UNSET):
    # type: (object, object) -> int
    """Resolved ``max_explicit_subagents`` (int). Never raises."""
    return _resolved_int(cfg, resources, "max_explicit_subagents")


def effective_soft_cap(cfg=None, resources=_UNSET):
    # type: (object, object) -> int
    """Resolved ``subagent_soft_cap`` (int; 0 means disabled)."""
    return _resolved_int(cfg, resources, "subagent_soft_cap")


def effective_default_subagents(cfg=None, resources=_UNSET):
    # type: (object, object) -> int
    """Resolved ``default_subagents`` (int; 0 means disabled)."""
    return _resolved_int(cfg, resources, "default_subagents")


def fallback_concurrency(cfg=None, resources=_UNSET):
    # type: (object, object) -> int
    """Effective concurrency from :func:`effective_capacity` (int >= 1)."""
    try:
        value = effective_capacity(cfg=cfg, resources=resources).get("concurrency")
        if _is_int(value) and value >= 1:
            return int(value)
    except Exception:
        pass
    return int(FALLBACK_CONCURRENCY)


def capacity_report(cfg=None, vendor_limits=None):
    # type: (object, object) -> Dict[str, object]
    """JSON-ready, probe-free capacity report. Never raises.

    ``vendor_limits`` is only echoed (shallow-copied when a dict):
    this call performs **no** vendor detection and applies no vendor
    limit, so it can never trigger a paid probe.  Callers that have
    already probed pass limits in and read the labelled ``sources``.
    The report contains no paths or secrets; ``resources`` is the
    sanitised seven-key dict.
    """
    try:
        effective = effective_capacity(cfg=cfg)
        derived = derive_capacity(effective.get("resources"))
        if isinstance(vendor_limits, dict):
            vendor_copy = dict(vendor_limits)
        else:
            vendor_copy = {}
        return {
            "resources": effective.get("resources"),
            "derived": {
                "concurrency": derived["concurrency"],
                "total_capacity": derived["total_capacity"],
                "default_subagents": derived["default_subagents"],
                "subagent_soft_cap": derived["subagent_soft_cap"],
                "max_explicit_subagents": derived["max_explicit_subagents"],
                "basis": derived["basis"],
            },
            "effective": {
                "concurrency": effective["concurrency"],
                "total_capacity": effective["total_capacity"],
                "default_subagents": effective["default_subagents"],
                "subagent_soft_cap": effective["subagent_soft_cap"],
                "max_explicit_subagents": effective["max_explicit_subagents"],
                "basis": effective["basis"],
                "sources": dict(effective.get("sources") or {}),
            },
            "explicit": dict(effective.get("explicit") or {}),
            "vendor_limits": vendor_copy,
            "reasons": list(effective.get("reasons") or []),
            "basis_note": (
                "hardware-derived values are inferred; "
                "config/documented/probe vendor limits are labelled in sources"
            ),
        }
    except Exception:
        derived = derive_capacity(None)
        return {
            "resources": _sanitise_resources(None),
            "derived": {
                "concurrency": derived["concurrency"],
                "total_capacity": derived["total_capacity"],
                "default_subagents": derived["default_subagents"],
                "subagent_soft_cap": derived["subagent_soft_cap"],
                "max_explicit_subagents": derived["max_explicit_subagents"],
                "basis": derived["basis"],
            },
            "effective": {
                "concurrency": derived["concurrency"],
                "total_capacity": derived["total_capacity"],
                "default_subagents": derived["default_subagents"],
                "subagent_soft_cap": derived["subagent_soft_cap"],
                "max_explicit_subagents": derived["max_explicit_subagents"],
                "basis": derived["basis"],
                "sources": {
                    "derived": derived["basis"],
                    "max_explicit": derived["basis"],
                    "subagent_soft_cap": derived["basis"],
                    "default_subagents": derived["basis"],
                    "concurrency": derived["basis"],
                },
            },
            "explicit": dict((key, "auto") for key in AUTO_KEYS),
            "vendor_limits": {},
            "reasons": list(derived["reasons"]),
            "basis_note": (
                "hardware-derived values are inferred; "
                "config/documented/probe vendor limits are labelled in sources"
            ),
        }
