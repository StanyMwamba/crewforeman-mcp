"""Portable host resource detection (effective CPUs and total RAM).

This module reports how much CPU and memory are effectively available to
this process so callers can size themselves (for example team sizing)
without over-subscribing the host.  Sources are tried in order of
specificity: cgroup limits and CPU affinity first, then host-wide values,
then generic fallbacks.

Measured vs. fallback: ``cpu_measured`` / ``ram_measured`` are ``True``
when a real value was obtained from the operating system (affinity,
cgroup limit, ``cpu_count``, meminfo, sysctl, the Windows API, or
``sysconf``) and ``False`` only when no value could be determined at all
(the corresponding ``*_source`` is then ``"unknown"`` and the value is
``None``).  ``cpu_count`` counts as measured-ish: it is a real OS-reported
number, just less precise than affinity/cgroup limits.

Privacy: the returned dict contains only numeric capacities, coarse
source labels, booleans, and the platform family.  No identifiers (host
name, user, paths beyond the well-known system defaults, or anything
similar) are included, and nothing is logged or sent anywhere by this
module.  Reads of cgroup/meminfo files are bounded (~64 KiB).
"""

import math
import os
import subprocess
import sys
from typing import Dict, Optional, Union

__all__ = [
    "detect_resources",
    "parse_cgroup_cpu_max",
    "parse_cgroup_memory_max",
    "parse_meminfo",
    "linux_cgroup_cpu",
    "linux_cgroup_memory",
]

_DEFAULT_CGROUP_ROOT = "/sys/fs/cgroup"
_DEFAULT_MEMINFO_PATH = "/proc/meminfo"

_MAX_CPUS = 4096
_READ_LIMIT = 64 * 1024
_MEMORY_SENTINEL = 1 << 60
_DETECT_CACHE = {}


def _valid_cpu(value):
    # type: (object) -> Optional[int]
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 1 or value > _MAX_CPUS:
        return None
    return value


def _as_text(text):
    # type: (object) -> Optional[str]
    if text is None:
        return None
    if isinstance(text, bytes):
        try:
            return text.decode("utf-8", "ignore")
        except Exception:
            return None
    if isinstance(text, str):
        return text
    return None


def _read_bounded(path):
    # type: (object) -> Optional[str]
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            return handle.read(_READ_LIMIT)
    except Exception:
        return None


def parse_cgroup_cpu_max(text):
    # type: (object) -> Optional[int]
    """Parse cgroup v2 ``cpu.max`` content into effective CPUs (ceil).

    ``"200000 100000"`` -> 2, ``"150000 100000"`` -> 2 (ceiling),
    ``"max 100000"`` -> None.  Garbage input -> None.  Never raises.
    """
    try:
        text = _as_text(text)
        if not text:
            return None
        parts = text.split()
        if len(parts) < 2:
            return None
        if parts[0].lower() == "max":
            return None
        quota = int(parts[0])
        period = int(parts[1])
        if quota <= 0 or period <= 0:
            return None
        return int(math.ceil(quota / float(period)))
    except Exception:
        return None


def parse_cgroup_memory_max(text):
    # type: (object) -> Optional[int]
    """Parse cgroup ``memory.max`` / v1 limit content into bytes.

    ``"max"`` -> None, a plain integer byte count -> that int,
    garbage/non-positive -> None.  Never raises.
    """
    try:
        text = _as_text(text)
        if text is None:
            return None
        stripped = text.strip()
        if not stripped or stripped.lower() == "max":
            return None
        first_field = stripped.split()[0]
        if first_field.lower() == "max":
            return None
        value = int(first_field)
        if value <= 0:
            return None
        return value
    except Exception:
        return None


def parse_meminfo(text):
    # type: (object) -> Optional[int]
    """Parse ``/proc/meminfo`` content, returning MemTotal in bytes."""
    try:
        text = _as_text(text)
        if not text:
            return None
        for line in text.splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) < 2:
                    return None
                value = int(parts[1])
                if value <= 0:
                    return None
                return value * 1024
        return None
    except Exception:
        return None


def linux_cgroup_cpu(root=_DEFAULT_CGROUP_ROOT):
    # type: (Union[str, os.PathLike]) -> Optional[int]
    """Effective CPUs from cgroup v2 (``cpu.max``) or v1 (CFS quota).

    Returns None when unlimited/unavailable/out of bounded range.
    Never raises.
    """
    try:
        v2_text = _read_bounded(os.path.join(root, "cpu.max"))
        if v2_text is not None:
            value = parse_cgroup_cpu_max(v2_text)
            if value is not None:
                valid = _valid_cpu(value)
                if valid is not None:
                    return valid
        quota_text = _read_bounded(
            os.path.join(root, "cpu", "cpu.cfs_quota_us")
        )
        period_text = _read_bounded(
            os.path.join(root, "cpu", "cpu.cfs_period_us")
        )
        if quota_text is None or period_text is None:
            return None
        quota = int(quota_text.strip())
        period = int(period_text.strip())
        if quota <= 0 or period <= 0:
            return None
        return _valid_cpu(int(math.ceil(quota / float(period))))
    except Exception:
        return None


def linux_cgroup_memory(root=_DEFAULT_CGROUP_ROOT):
    # type: (Union[str, os.PathLike]) -> Optional[int]
    """Memory limit in bytes from cgroup v2 (``memory.max``) or v1.

    The v1 sentinel (>= 2**60, effectively unlimited) is ignored.
    Never raises.
    """
    try:
        v2_text = _read_bounded(os.path.join(root, "memory.max"))
        if v2_text is not None:
            value = parse_cgroup_memory_max(v2_text)
            if value is not None and value < _MEMORY_SENTINEL:
                return value
        v1_text = _read_bounded(
            os.path.join(root, "memory", "memory.limit_in_bytes")
        )
        if v1_text is None:
            return None
        value = parse_cgroup_memory_max(v1_text)
        if value is None or value >= _MEMORY_SENTINEL:
            return None
        return value
    except Exception:
        return None


def _platform_name():
    # type: () -> str
    try:
        value = sys.platform
    except Exception:
        return "other"
    if value.startswith("linux"):
        return "linux"
    if value == "darwin":
        return "darwin"
    if value.startswith("win"):
        return "windows"
    return "other"


def _affinity_cpus():
    # type: () -> Optional[int]
    try:
        getter = getattr(os, "sched_getaffinity", None)
        if getter is None:
            return None
        return _valid_cpu(len(getter(0)))
    except Exception:
        return None


def _cpu_count_fallback():
    # type: () -> Optional[int]
    try:
        return _valid_cpu(os.cpu_count())
    except Exception:
        return None


class _CtypesRamFallback(Exception):
    pass


def _macos_ram_bytes():
    # type: () -> Optional[int]
    # Prefer ctypes sysctlbyname("hw.memsize") to avoid spawning a
    # subprocess (which inflates Popen counts in dedupe tests).
    # Fall back to the old subprocess path only if ctypes fails.
    try:
        import ctypes

        libc = None
        for _libname in (None, "libc.dylib"):
            try:
                libc = ctypes.CDLL(_libname)
                break
            except Exception:
                libc = None
        if libc is not None:
            func = getattr(libc, "sysctlbyname", None)
            if func is not None:
                func.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_size_t),
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                ]
                func.restype = ctypes.c_int
                # Two-call pattern: size query, then fetch into buffer.
                size = ctypes.c_size_t(0)
                rc = func(
                    b"hw.memsize", None, ctypes.byref(size), None, 0
                )
                # hw.memsize is one 8-byte word; cap the reported size
                # so a bogus huge value can never drive a huge allocation.
                if rc == 0 and 0 < size.value <= 64:
                    buf = (ctypes.c_size_t * 1)()
                    if size.value >= ctypes.sizeof(ctypes.c_size_t):
                        buf = (ctypes.c_size_t * (size.value // ctypes.sizeof(ctypes.c_size_t)))()
                    else:
                        raw = ctypes.create_string_buffer(size.value)
                        rc2 = func(
                            b"hw.memsize",
                            raw,
                            ctypes.byref(size),
                            None,
                            0,
                        )
                        if rc2 == 0:
                            value = int.from_bytes(
                                raw.raw[: ctypes.sizeof(ctypes.c_size_t)],
                                "little" if sys.byteorder == "little" else "big",
                            )
                            if value > 0:
                                return value
                        # fall through to fallback on failure below
                        raise _CtypesRamFallback()
                    size2 = ctypes.c_size_t(
                        ctypes.sizeof(buf)
                    )
                    rc2 = func(
                        b"hw.memsize",
                        buf,
                        ctypes.byref(size2),
                        None,
                        0,
                    )
                    if rc2 == 0:
                        value = int(buf[0])
                        if value > 0:
                            return value
                # ctypes path failed or invalid; fall through to subprocess
                raise _CtypesRamFallback()
    except _CtypesRamFallback:
        pass
    except Exception:
        pass
    try:
        result = subprocess.run(
            ["sysctl", "-n", "hw.memsize"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        output = getattr(result, "stdout", None)
        if output is None:
            return None
        if isinstance(output, bytes):
            output = output.decode("utf-8", "ignore")
        value = int(str(output).strip())
        return value if value > 0 else None
    except Exception:
        return None


def _windows_ram_bytes(available=False):
    # type: (bool) -> Optional[int]
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        kernel32 = windll.kernel32

        class MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(MemoryStatusEx)
        if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        if available:
            return int(status.ullAvailPhys)
        value = int(status.ullTotalPhys)
        return value if value > 0 else None
    except Exception:
        return None


def _sysconf_ram_bytes():
    # type: () -> Optional[int]
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        value = int(pages) * int(page_size)
        return value if value > 0 else None
    except Exception:
        return None


def detect_resources(
    cgroup_root=_DEFAULT_CGROUP_ROOT, meminfo_path=_DEFAULT_MEMINFO_PATH
):
    # type: (Union[str, os.PathLike], Union[str, os.PathLike]) -> Dict[str, object]
    """Detect effective CPUs and total RAM for this process/host.

    ``cgroup_root`` / ``meminfo_path`` exist so tests can point the
    Linux readers at fixture directories/files.
    """
    # Host resources do not change during a process; memoize per
    # (cgroup_root, meminfo_path) so repeated capacity resolution does
    # not re-spawn sysctl / re-read counters on every lookup. Fixture
    # roots used by tests are distinct keys and stay uncached-sharing.
    cache_key = (str(cgroup_root), str(meminfo_path))
    cached = _DETECT_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)
    platform = _platform_name()

    # --- CPUs -----------------------------------------------------------
    affinity = _affinity_cpus()
    # Explicitly supplied (non-default) roots are honoured on any
    # platform so tests can use fixtures; defaults are Linux-only.
    use_cgroup = platform == "linux" or cgroup_root != _DEFAULT_CGROUP_ROOT
    cgroup_cpu = linux_cgroup_cpu(cgroup_root) if use_cgroup else None

    if affinity is not None and cgroup_cpu is not None:
        effective_cpus = min(affinity, cgroup_cpu)
        cpu_source = "affinity_and_cgroup"
    elif affinity is not None:
        effective_cpus = affinity
        cpu_source = "sched_affinity"
    elif cgroup_cpu is not None:
        effective_cpus = cgroup_cpu
        cpu_source = "cgroup_cpu"
    else:
        fallback = _cpu_count_fallback()
        if fallback is not None:
            effective_cpus = fallback
            cpu_source = "cpu_count"
        else:
            effective_cpus = None
            cpu_source = "unknown"

    # --- RAM ------------------------------------------------------------
    host_ram = None
    host_source = None

    use_meminfo = (
        platform == "linux" or meminfo_path != _DEFAULT_MEMINFO_PATH
    )
    if use_meminfo:
        meminfo_text = _read_bounded(meminfo_path)
        if meminfo_text is not None:
            parsed = parse_meminfo(meminfo_text)
            if parsed is not None:
                host_ram = parsed
                host_source = "meminfo"

    if host_ram is None and platform == "darwin":
        value = _macos_ram_bytes()
        if value is not None:
            host_ram = value
            host_source = "sysctl"

    if host_ram is None and platform == "windows":
        value = _windows_ram_bytes()
        if value is not None:
            host_ram = value
            host_source = "windows"

    if host_ram is None:
        value = _sysconf_ram_bytes()
        if value is not None:
            host_ram = value
            host_source = "sysconf"

    cgroup_ram = linux_cgroup_memory(cgroup_root) if use_cgroup else None

    if cgroup_ram is not None and (host_ram is None or cgroup_ram < host_ram):
        total_ram = cgroup_ram
        if host_ram is not None and host_source is not None:
            ram_source = host_source + "_and_cgroup"
        else:
            ram_source = "cgroup_memory"
    elif host_ram is not None:
        total_ram = host_ram
        ram_source = host_source if host_source is not None else "unknown"
    elif cgroup_ram is not None:
        total_ram = cgroup_ram
        ram_source = "cgroup_memory"
    else:
        total_ram = None
        ram_source = "unknown"

    result = {
        "effective_cpus": effective_cpus,
        "total_ram_bytes": total_ram,
        "cpu_source": cpu_source,
        "ram_source": ram_source,
        "cpu_measured": effective_cpus is not None,
        "ram_measured": total_ram is not None,
        "platform": platform,
    }
    _DETECT_CACHE[cache_key] = dict(result)
    return result
