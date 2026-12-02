"""3.15.1 A.1/A.2/A.3: workers schema, per-vendor limits, per-vendor usage.

A.2     job ``workers`` field [{"provider": "mimo", "agents": 8}, ...],
        validated by plan_contract.normalize_workers; absent = backward
        compatible (single-vendor behaviour unchanged).
A.1/A.3 per-vendor concurrency limits (mimo/dsh) normalise through
        config.vendor_agent_limits; job records carry usage_by_vendor /
        cost_by_vendor and tolerate their absence.
"""
import json
import tempfile
from pathlib import Path

from crewforeman_mcp import config as config_mod
from crewforeman_mcp import jobs as jobs_mod
from crewforeman_mcp.plan_contract import normalize_workers


def test_workers_absent_is_backward_compatible():
    norm, errors = normalize_workers(None)
    assert norm is None
    assert errors == []


def test_workers_good_shapes():
    good = [{"provider": "mimo", "agents": 8},
            {"provider": "deepseek", "agents": 8}]
    norm, errors = normalize_workers(good)
    assert errors == []
    assert norm == good

    # alias providers normalise to canonical names
    norm, errors = normalize_workers(
        [{"provider": "xiaomi", "agents": 3}, {"provider": "dsh", "agents": 2}])
    assert errors == []
    assert norm == [{"provider": "mimo", "agents": 3},
                    {"provider": "deepseek", "agents": 2}]

    # empty / "harness" / "deepseek" all mean the Harness vendor
    for alias in ("", "harness", "deepseek", "DSH"):
        norm, errors = normalize_workers([{"provider": alias, "agents": 1}])
        assert errors == []
        assert norm == [{"provider": "deepseek", "agents": 1}]

    # zero agents is a valid (muted) slot
    norm, errors = normalize_workers([{"provider": "mimo", "agents": 0}])
    assert errors == []
    assert norm == [{"provider": "mimo", "agents": 0}]

    # empty list is accepted and round-trips
    norm, errors = normalize_workers([])
    assert errors == []
    assert norm == []


def test_workers_json_roundtrip():
    raw = [{"provider": "mimo", "agents": 8},
           {"provider": "deepseek", "agents": 2}]
    norm, errors = normalize_workers(json.loads(json.dumps(raw)))
    assert errors == []
    assert norm == raw
    # idempotent on already-normalised input
    again, errors = normalize_workers(norm)
    assert errors == []
    assert again == norm


def test_workers_bad_shapes_rejected():
    for bad in ("nope", 5, {"provider": "mimo"}, True):
        norm, errors = normalize_workers(bad)
        assert norm is None
        assert errors and all(isinstance(e, str) and e for e in errors), bad

    cases = [
        [{"provider": "gpt", "agents": 1}],                 # unknown provider
        [{"provider": "mimo", "agents": -1}],               # negative count
        [{"provider": "mimo", "agents": 1.5}],              # non-int count
        [{"provider": "mimo", "agents": True}],             # bool is not a count
        [{"provider": "mimo"}],                             # missing agents
        [{"agents": 1}],                                    # missing provider
        [{"provider": None, "agents": 1}],                  # null provider
        [{"provider": "mimo", "agents": 1},
         {"provider": "xiaomi", "agents": 2}],              # duplicate vendor
        [1, 2],                                             # non-object entries
        [{"provider": "mimo", "agents": 1, "model": "x"}],  # unknown key
    ]
    for bad in cases:
        norm, errors = normalize_workers(bad)
        assert norm is None, bad
        assert errors, bad


def test_vendor_agent_limits_normalise():
    assert config_mod.vendor_agent_limits({}) == {"mimo": 0, "deepseek": 0}
    assert config_mod.vendor_agent_limits(
        {"mimo_max_concurrent_agents": 6, "dsh_max_concurrent_agents": 3}
    ) == {"mimo": 6, "deepseek": 3}
    # junk values coerce or fall back to 0 (auto-detect)
    assert config_mod.vendor_agent_limits(
        {"mimo_max_concurrent_agents": "4", "dsh_max_concurrent_agents": "x"}
    ) == {"mimo": 4, "deepseek": 0}
    assert config_mod.vendor_agent_limits(
        {"mimo_max_concurrent_agents": -2}
    ) == {"mimo": 0, "deepseek": 0}


def test_per_vendor_limit_keys_declared():
    assert "dsh_max_concurrent_agents" in config_mod.INT_KEYS
    assert "mimo_max_concurrent_agents" in config_mod.INT_KEYS
    maps = [getattr(config_mod, name) for name in dir(config_mod)
            if isinstance(getattr(config_mod, name, None), dict)]
    assert any("dsh_max_concurrent_agents" in m for m in maps), \
        "dsh_max_concurrent_agents missing from the config defaults map"
    assert any("dsh_max_concurrent_agents" in list(m.values()) for m in maps), \
        "dsh_max_concurrent_agents missing from the env map"


def test_job_record_roundtrip_workers_and_vendor_usage():
    tmp_path = Path(tempfile.mkdtemp())
    workers = [{"provider": "mimo", "agents": 8},
               {"provider": "deepseek", "agents": 4}]
    path = tmp_path / "run1.status.json"
    jobs_mod.write_status(path, status="queued", workers=workers,
                          usage_by_vendor={"mimo": {"input": 10, "output": 2}},
                          cost_by_vendor={"mimo": 0.5, "deepseek": 0.25})
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["workers"] == workers
    assert data["usage_by_vendor"] == {"mimo": {"input": 10, "output": 2}}
    assert data["cost_by_vendor"] == {"mimo": 0.5, "deepseek": 0.25}


def test_job_record_tolerates_absent_workers_and_usage():
    tmp_path = Path(tempfile.mkdtemp())
    path = tmp_path / "run2.status.json"
    jobs_mod.write_status(path, status="queued")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "workers" not in data
    assert "usage_by_vendor" not in data
    assert "cost_by_vendor" not in data
    # reader-side payload also tolerates absence (no KeyError on old runs)
    payload = {"usage_by_vendor": data.get("usage_by_vendor") or {},
               "cost_by_vendor": data.get("cost_by_vendor") or {}}
    assert payload == {"usage_by_vendor": {}, "cost_by_vendor": {}}
