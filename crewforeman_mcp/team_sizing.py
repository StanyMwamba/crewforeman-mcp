"""Operator-owned sizing for new MCP jobs. Resume retains the saved plan."""

import os
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from . import capacity


def prepare(args, cfg):
    clean = {k: v for k, v in args.items()
             if not k.startswith("_") and k != "team_sizing_policy"}
    policy = cfg.get("team_sizing_policy", "automatic")
    if policy == "manual" and any(clean.get(k) is not None for k in
                                  ("subagents", "workers", "crosscheck_crews", "crosscheck_crew_size")):
        return clean
    hint = clean.pop("subagents", None)
    clean.pop("crosscheck_crew_size", None)
    clean.pop("crosscheck_crews", None)
    if isinstance(clean.get("workers"), list):
        clean["workers"] = [{k: v for k, v in w.items() if k != "agents"}
                            if isinstance(w, dict) else w for w in clean["workers"]]
    clean["_team_sizing"] = {"policy": policy}
    if policy == "advisory" and type(hint) is int and hint >= 0:
        clean["_team_sizing"]["suggestion"] = hint
    return clean


def _read(*command):
    try:
        return subprocess.check_output(command, timeout=2, stderr=subprocess.DEVNULL,
                                       text=True, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""


@lru_cache(maxsize=1)
def accelerators():
    """Report evidence only. Remote CLI sessions cannot use local tensor cores."""
    found = {}
    if sys.platform == "darwin":
        gpu = _read("/usr/sbin/ioreg", "-r", "-c", "AGXAccelerator", "-d", "1")
        cores = re.search(r'"gpu-core-count"\s*=\s*(\d+)', gpu)
        if cores:
            found["gpu_cores"] = int(cores[1])
        if "ane@" in _read("/usr/sbin/ioreg", "-r", "-c", "AppleARMIODevice", "-d", "1"):
            found["neural_engine"] = True
    elif sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DEVICEMAP\VIDEO") as key:
                if winreg.QueryInfoKey(key)[1]:
                    found["display_adapter"] = True
        except (ImportError, OSError):
            pass
    elif sys.platform.startswith("linux"):
        for key, pattern in (("gpu", "/sys/class/drm/card[0-9]*"),
                             ("accelerator", "/sys/class/accel/accel*"),
                             ("edge_tpu", "/dev/apex*")):
            if any(Path("/").glob(pattern[1:])):
                found[key] = True
    return found


def available_memory():
    try:
        if sys.platform == "win32":
            from . import resources
            return resources._windows_ram_bytes(available=True)
        if sys.platform.startswith("linux"):
            info = Path("/proc/meminfo").read_text()
            free = int(re.search(r"MemAvailable:\s+(\d+)", info)[1]) * 1024
            cg = Path("/sys/fs/cgroup")
            if (cg / "memory.max").exists():
                limit = (cg / "memory.max").read_text().strip()
                if limit.isdecimal():
                    free = min(free, int(limit) - int((cg / "memory.current").read_text()))
            return max(0, free)
        if sys.platform == "darwin":
            stats = _read("/usr/bin/vm_stat")
            page = re.search(r"page size of (\d+)", stats)
            pages = re.findall(r"Pages (?:free|inactive):\s+(\d+)", stats)
            if page and len(pages) == 2:
                return int(page[1]) * sum(map(int, pages))
        if hasattr(os, "sysconf"):
            pages = os.sysconf("SC_AVPHYS_PAGES")
            size = os.sysconf("SC_PAGE_SIZE")
            if pages >= 0 and size > 0:
                return pages * size
    except (OSError, ValueError, TypeError):
        pass
    return None


def snapshot(cfg, run=None):
    bounds = capacity.effective_capacity(cfg)
    slots = bounds["concurrency"]
    memory = available_memory()
    if memory is not None:
        slots = min(slots, max(1, (memory - capacity.RAM_RESERVE_BYTES)
                               // capacity.RAM_PER_AGENT_BYTES))
    others = 0
    if run and run.get("work_id"):
        from . import jobs, admission
        try:
            others = sum(item.get("work_id") != run["work_id"]
                         for item in jobs._admission_store_for(cfg).active())
        except (OSError, admission.AdmissionError):
            pass
    return {"host_slots": bounds["concurrency"], "available_memory_bytes": memory,
            "other_jobs": others, "accelerators": dict(accelerators()),
            "slots": min(max(1, slots // (1 + others)), bounds["default_subagents"],
                         bounds["subagent_soft_cap"], bounds["max_explicit_subagents"]),
            "total_limit": bounds["max_explicit_subagents"],
            "max_waves": bounds.get("max_waves", 4),
            "max_explicit_subagents_ceiling": bounds.get("max_explicit_subagents_ceiling")}


def allocate(plan, workers, limits, vendor, crosscheck):
    """Fill a wave round-robin, sharing a vendor limit across its entries."""
    slots = plan["slots"]
    if len(workers) < 2:
        count = min(slots, limits[vendor])
        if workers:
            workers[0]["agents"] = count
    else:
        remaining = dict(limits)
        for worker in workers:
            worker["agents"] = 0
        count = 0
        while count < slots:
            before = count
            for worker in workers:
                key = worker["vendor"]
                if remaining[key] and count < slots:
                    worker["agents"] += 1
                    remaining[key] -= 1
                    count += 1
            if count == before:
                break
        if any(not w["agents"] for w in workers):
            raise ValueError("Insufficient simultaneous slots for all requested workers")
    if crosscheck and not count:  # total_limit is derived recording only; it must not reject a manual explicit N
        raise ValueError("Crosscheck needs two subagents across one or more waves")
    plan.update(vendor_limits=limits, concurrency=count,
                chosen=max(2, count) if crosscheck else count)
    return plan
