"""3.15.1 slice W1-S6: transport/progress/status labels + MiMo key policy.

Covers the verified C.4 bugs (MiMo runs labelled ``headless``, progress
labelled ``builder: step step``) and the A.3 live-status requirement, plus
the documented ``MIMO_API_KEY`` fallback decision.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from crewforeman_mcp import model_policy as mp
from crewforeman_mcp import progress as pg
from crewforeman_mcp import status as st
from crewforeman_mcp import transport as tp


def test_mimo_run_record_transport_is_mimo():
    # A MiMo record mislabelled "headless" (the verified C.4 bug) must
    # surface as "mimo" wherever we build/validate the label.
    buggy = {"transport": "headless", "vendor": "Xiaomi (MiMo)"}
    assert tp.record_transport(buggy) == "mimo"
    assert tp.transport_label("headless", vendor="mimo") == "mimo"
    assert tp.transport_label("headless", vendor="xiaomi") == "mimo"
    assert tp.transport_label("mimo") == "mimo"
    assert st.run_transport(buggy) == "mimo"
    # DSH transports are unchanged.
    assert tp.transport_label("headless") == "headless"
    assert tp.transport_label("sdk", vendor="DeepSeek") == "sdk"
    assert tp.transport_label("auto", vendor="DeepSeek") == "auto"
    assert tp.record_transport({"transport": "sdk"}) == "sdk"
    assert tp.record_transport({}) == "headless"


def test_mimo_progress_label_shows_tools_not_step_step():
    line = pg.format_tool_progress(worker="builder", tool_calls=5,
                                   last_tool="Read", elapsed=12, agents=2,
                                   vendor="mimo")
    assert "step step" not in line
    assert "mimo:builder" in line
    assert "5 tool call(s)" in line
    assert "2 agent(s)" in line
    assert "last: Read" in line
    # Dict-driven path used by live status.
    line2 = pg.format_worker_progress(
        {"vendor": "mimo", "worker": "builder", "agents": 1,
         "tool_calls": 3, "last_tool": "Bash"})
    assert "step step" not in line2
    assert "3 tool call(s)" in line2
    assert "1 agent(s)" in line2


def test_status_line_includes_vendor_agents_last_tool():
    line = st.worker_status_line(
        {"vendor": "mimo", "worker": "builder", "agents": 2,
         "tool_calls": 7, "last_tool": "Write", "elapsed": 30})
    assert "mimo" in line
    assert "2 agent(s)" in line
    assert "last: Write" in line
    assert "step step" not in line
    lines = st.live_status_lines([
        {"vendor": "mimo", "worker": "builder", "agents": 1,
         "tool_calls": 2, "last_tool": "Grep"},
        "not-a-dict",
    ])
    assert len(lines) == 1
    assert "Grep" in lines[0]


def test_api_key_env_mimo_kept_as_fallback():
    # Decision: KEEP api_key_env=MIMO_API_KEY as a documented FALLBACK —
    # docs/INSTALL.md:202-203 says it is read when the credential is not
    # already stored by `mimo providers login`.  Primary auth is the login
    # store, so api_key_env_explicit must stay False.
    entry = mp._builtin_mimo({})
    assert entry["api_key_env"] == "MIMO_API_KEY"
    assert entry["api_key_env_explicit"] is False
    assert entry["vendor"] == mp.MIMO_VENDOR


def test_vendor_usage_and_limits_tolerant():
    record = {
        "usage_by_vendor": {
            "mimo": {"input_tokens": 10, "output_tokens": 5,
                     "cost_usd": 0.01, "models": {"xiaomi/mimo-v2.6-pro": 1}},
        },
        "vendor_limits": {"mimo": 4, "dsh": 8},
    }
    out = st.vendor_usage(record)
    assert out["mimo"]["cost_usd"] == 0.01
    assert out["mimo"]["input_tokens"] == 10
    assert out["mimo"]["limit"] == 4
    assert out["dsh"]["limit"] == 8
    # Absent fields are tolerated.
    assert st.vendor_usage({}) == {}
    assert st.vendor_usage(None) == {}
    empty = st.vendor_usage({"usage": {}, "concurrency": {"mimo": 2}})
    assert empty["mimo"]["limit"] == 2
