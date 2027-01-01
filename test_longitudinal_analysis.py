import importlib.util
import sys
import types
from pathlib import Path

import pytest

from longitudinal_analysis import compare_activity_summaries
from test_adaptive_training_review import coach


ARGS = ("2026-01-01", "2026-01-31", "2026-02-01", "2026-02-28", "Run")


def activity(activity_id, **changes):
    row = {
        "activity_id": activity_id, "activity_date": "2026-01-05",
        "activity_name": "Easy", "activity_type": "Run",
        "distance_meters": 10000, "moving_time_seconds": 3600,
        "elevation_gain_meters": 50, "average_speed_mps": 2.5,
        "average_hr": 140,
    }
    return {**row, **changes}


def test_candidate_pairs_and_exclusions_are_auditable():
    a = [
        activity("a", average_power_watts=180, average_cadence=168,
                 cadence_unit="steps_per_minute", trimp=95,
                 lthr_bpm=165, activity_source="GARMIN_CONNECT",
                 power_meter_name="Meter A",
                 zone_context={"heart_rate": [{"zone": "Z1", "upper_boundary": 120}]}),
        activity("interval", activity_name="Intervals 6x3"),
        activity("missing", average_hr=None),
        activity("terrain", elevation_gain_meters=500),
        activity("wrong_sport", activity_type="TrailRun"),
    ]
    b = [activity("b", average_speed_mps=2.75, average_hr=140,
                  average_power_watts=190, average_cadence=170,
                  cadence_unit="steps_per_minute", trimp=98, lthr_bpm=168,
                  activity_source="GARMIN_CONNECT", power_meter_name="Meter A",
                  zone_context={"heart_rate": [{"zone": "Z1", "upper_boundary": 125}]})]
    result = compare_activity_summaries(a, b, *ARGS)
    assert result["pair_count"] == 1
    pair = result["pairs"][0]
    assert (pair["activity_id_a"], pair["activity_id_b"]) == ("a", "b")
    assert pair["speed_change_pct"] == 10
    assert pair["speed_per_hr_change_pct"] == 10
    assert pair["summary_metrics"]["average_power_watts"] == [180, 190]
    assert pair["summary_metrics"]["cadence_unit"] == ["steps_per_minute", "steps_per_minute"]
    assert pair["summary_metrics"]["lthr_bpm"] == [165, 168]
    assert result["period_a"]["included"][0]["activity_source"] == "GARMIN_CONNECT"
    assert pair["summary_metrics"]["zone_context"][0]["heart_rate"][0]["upper_boundary"] == 120
    assert result["period_a"]["included_count"] == 1
    assert result["period_a"]["excluded_count"] == 4
    excluded = {item["activity_id"]: item["reasons"] for item in result["period_a"]["excluded"]}
    assert "interval" in excluded["interval"][0].lower()
    assert "average_hr" in excluded["missing"][0]
    assert "thresholds" in excluded["terrain"][0]
    assert "Sport" in excluded["wrong_sport"][0]
    assert result["period_a"]["included"][0]["hr_source_quality"] == "unknown"
    assert "not" in result["interpretation"] or "insufficient" in result["interpretation"]


def test_trail_terrain_missing_values_and_one_to_one_matching():
    args = (*ARGS[:4], "TrailRun")
    a = [
        activity("a1", activity_type="TrailRun", elevation_gain_meters=0),
        activity("a2", activity_type="TrailRun", elevation_gain_meters=0),
        activity("missing_elevation", activity_type="TrailRun", elevation_gain_meters=None),
    ]
    b = [activity("b", activity_type="TrailRun", elevation_gain_meters=0)]
    result = compare_activity_summaries(a, b, *args)
    assert result["pair_count"] == 1
    assert result["pairs"][0]["elevation_gain_m_per_km"] == [0, 0]
    assert result["period_a"]["excluded_count"] == 2
    assert any("unknown" in item.lower() for item in result["limitations"])
    empty = compare_activity_summaries([], [], *args)
    assert empty["observed_mean_speed_change_pct"] is None


@pytest.mark.parametrize("changes", [
    {"moving_time_seconds": 2800},
    {"average_hr": 146},
    {"elevation_gain_meters": 151},
])
def test_unmatched_dimensions_do_not_produce_a_comparison(changes):
    result = compare_activity_summaries([activity("a")], [activity("b", **changes)], *ARGS)
    assert result["pair_count"] == 0
    assert result["period_a"]["excluded_count"] == result["period_b"]["excluded_count"] == 1
    assert result["observed_mean_speed_per_hr_change_pct"] is None


@pytest.mark.parametrize("args", [
    ("20260101", *ARGS[1:]),
    ("2026-01-31", "2026-01-01", *ARGS[2:]),
    (ARGS[0], ARGS[1], "2026-01-31", ARGS[3], "Run"),
    ("2024-01-01", "2025-01-02", *ARGS[2:]),
    (*ARGS[:4], "Swim"),
])
def test_invalid_requests_are_rejected(args):
    with pytest.raises(ValueError):
        compare_activity_summaries([], [], *args)


def test_db_query_reads_both_periods_without_a_silent_limit(monkeypatch):
    psycopg2 = types.ModuleType("psycopg2")
    extras = types.ModuleType("psycopg2.extras")
    extras.RealDictCursor = object
    monkeypatch.setitem(sys.modules, "psycopg2", psycopg2)
    monkeypatch.setitem(sys.modules, "psycopg2.extras", extras)
    from agent_memory import SupabaseAgentMemory

    class Cursor:
        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, query, params):
            self.calls.append((query, params))

        def fetchall(self):
            return [activity("a" if len(self.calls) == 1 else "b")]

    cursor = Cursor()
    memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
    monkeypatch.setattr(memory, "_cursor", lambda: cursor)
    result = memory.compare_longitudinal_performance(*ARGS)
    assert result["pair_count"] == 1
    assert [params for _, params in cursor.calls] == [
        (ARGS[0], ARGS[1], "Run"), (ARGS[2], ARGS[3], "Run"),
    ]
    assert all("is_deleted = false" in query and "LIMIT" not in query for query, _ in cursor.calls)
    assert all("activity_coaching_metrics" in query for query, _ in cursor.calls)
    assert all("zone_context" in query and "provenance" in query for query, _ in cursor.calls)
    with pytest.raises(ValueError):
        memory.compare_longitudinal_performance(*ARGS[:2], *ARGS[:2], "Run")
    assert len(cursor.calls) == 2


def test_database_failure_is_not_reported_as_empty_results(monkeypatch):
    psycopg2 = types.ModuleType("psycopg2")
    extras = types.ModuleType("psycopg2.extras")
    extras.RealDictCursor = object
    monkeypatch.setitem(sys.modules, "psycopg2", psycopg2)
    monkeypatch.setitem(sys.modules, "psycopg2.extras", extras)
    from agent_memory import SupabaseAgentMemory

    memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
    def fail():
        raise RuntimeError("Database unavailable")
    monkeypatch.setattr(memory, "_cursor", fail)
    with pytest.raises(RuntimeError, match="Database unavailable"):
        memory.compare_longitudinal_performance(*ARGS)


def test_coach_tool_forwards_and_surfaces_validation(coach):
    called = []
    coach.memory.compare_longitudinal_performance = lambda *args: called.append(args) or {"pair_count": 0}
    params = dict(zip(("start_a", "end_a", "start_b", "end_b", "activity_type"), ARGS))
    assert coach.compare_longitudinal_performance.invoke(params) == {"pair_count": 0}
    assert called == [ARGS]
    assert coach.compare_longitudinal_performance in coach.ALL_TOOLS
    def invalid(*args):
        raise ValueError("Invalid dates")
    coach.memory.compare_longitudinal_performance = invalid
    assert coach.compare_longitudinal_performance.invoke(params) == {"error": "Invalid dates"}


def test_mcp_registration_and_forwarding(monkeypatch):
    class FakeMCP:
        def __init__(self, name):
            self.tools = {}

        def tool(self):
            def register(func):
                self.tools[func.__name__] = func
                return func
            return register

    fastmcp = types.ModuleType("mcp.server.fastmcp")
    fastmcp.FastMCP = FakeMCP
    monkeypatch.setitem(sys.modules, "mcp", types.ModuleType("mcp"))
    monkeypatch.setitem(sys.modules, "mcp.server", types.ModuleType("mcp.server"))
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fastmcp)
    monkeypatch.setitem(sys.modules, "plan_tools", types.ModuleType("plan_tools"))
    calls = []
    coach_module = types.ModuleType("coach_tools")
    coach_module.compare_longitudinal_performance = types.SimpleNamespace(
        invoke=lambda args: calls.append(args) or {"pair_count": 0}
    )
    coach_module.memory = types.SimpleNamespace(
        get_operational_diagnostics_snapshot=lambda: {"activity": {}}
    )
    monkeypatch.setitem(sys.modules, "coach_tools", coach_module)
    spec = importlib.util.spec_from_file_location("performance_mcp_test", Path(__file__).with_name("mcp_server.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    diagnostic_calls = []
    monkeypatch.setattr(
        module.operational_diagnostics, "diagnose_snapshot",
        lambda snapshot: diagnostic_calls.append(snapshot) or {"status": "ok"},
    )
    assert module.server.tools["compare_longitudinal_performance"](*ARGS) == {"pair_count": 0}
    assert calls == [dict(zip(("start_a", "end_a", "start_b", "end_b", "activity_type"), ARGS))]
    assert module.server.tools["get_operational_diagnostics"]() == {"status": "ok"}
    assert diagnostic_calls == [{"activity": {}}]
