import importlib.util
import sys
import types
from pathlib import Path

import pytest

from workout_comparison import compare_steps


ZONES = [120, 140, 155, 175, 190]


def step(name, seconds, zone):
    return {"text": name, "duration": seconds, "hr": {"units": "hr_zone", "value": zone}}


def recording(parts):
    intervals, times, heart_rates = [], [], []
    elapsed = 0
    for seconds, hr in parts:
        start = elapsed
        times.extend(range(elapsed, elapsed + seconds))
        heart_rates.extend([hr] * seconds)
        elapsed += seconds
        intervals.append({"type": "WORK", "moving_time": seconds, "average_heartrate": hr,
                          "start_index": start, "end_index": elapsed})
    times.append(elapsed)
    heart_rates.append(heart_rates[-1])
    return {"icu_intervals": intervals}, {"time": times, "heartrate": heart_rates}


def test_rli7_split_blocks_and_work_label():
    doc = {"steps": [step("Warm-up", 600, 1),
                     {"reps": 5, "steps": [step("Work", 300, 4), step("Recovery", 180, 1)]},
                     step("Cool-down", 300, 1)]}
    parts = [(650, 110)] + [(s, hr) for _ in range(5) for s, hr in
                            [(150, 165), (150, 165), (180, 110)]] + [(482, 110)]
    intervals, streams = recording(parts)
    result = compare_steps(doc, intervals, streams, {"icu_hr_zones": ZONES})
    work = [row for row in result["steps"] if row["name"] == "Work"]
    assert len(work) == 5
    assert [row["segment_indices"] for row in work] == [[1, 2], [4, 5], [7, 8], [10, 11], [13, 14]]
    assert all(row["actual_duration_seconds"] == 300 for row in work)
    assert all(row["zone_boundaries"] == {"lower_bpm": 155, "upper_bpm": 175} for row in work)
    assert all(row["observed"]["time_in_zone_seconds"] == 300 for row in work)
    assert sum(s["moving_time"] for s in intervals["icu_intervals"]) == 58 * 60 + 52
    assert result["steps"][-1]["actual_duration_seconds"] == 482
    assert not result["extra_segments"]


def test_missing_step_and_extra_segment():
    doc = {"steps": [step("Warm-up", 600, 1), step("Work", 300, 4),
                     step("Recovery", 180, 1), step("Work", 300, 4),
                     step("Cool-down", 600, 1)]}
    intervals, streams = recording([(600, 110), (300, 165), (300, 165), (600, 110)])
    result = compare_steps(doc, intervals, streams, {"icu_hr_zones": ZONES})
    assert result["steps"][2]["match_status"] == "missing"
    assert result["steps"][2]["actual_duration_seconds"] is None

    intervals, streams = recording([(600, 110), (300, 165), (180, 110),
                                     (300, 165), (2000, 110), (600, 110)])
    result = compare_steps(doc, intervals, streams, {"icu_hr_zones": ZONES})
    assert [item["index"] for item in result["extra_segments"]] == [4]


def test_ambiguous_alignment_and_missing_coverage():
    doc = {"steps": [step("One", 300, 4), step("Two", 300, 4)]}
    intervals, streams = recording([(300, 165)])
    result = compare_steps(doc, intervals, streams, {"icu_hr_zones": ZONES})
    assert all(row["match_status"] == "ambiguous" for row in result["steps"])
    assert all(row["evaluation"] == "uncertain" for row in result["steps"])
    intervals, streams = recording([(300, 165)])
    result = compare_steps({"steps": [step("Work", 300, 4)]}, intervals, {}, {"icu_hr_zones": ZONES})
    assert result["steps"][0]["observed"]["source"] == "interval_averages"
    assert result["steps"][0]["observed"]["time_in_zone_seconds"] is None
    result = compare_steps({"steps": [step("Work", 300, 4)]}, intervals, streams, {})
    assert result["steps"][0]["zone_boundaries"] is None
    assert result["steps"][0]["observed"]["time_in_zone_seconds"] is None


def test_stream_zone_time_and_other_metrics():
    intervals, streams = recording([(10, 155)])
    streams["heartrate"][5:10] = [175] * 5
    result = compare_steps({"steps": [step("Work", 10, 4)]}, intervals, streams, {"icu_hr_zones": ZONES})
    assert result["steps"][0]["observed"]["time_in_zone_seconds"] == 5
    streams["time"][5:] = [t + 20 for t in streams["time"][5:]]
    streams["time"][9:] = [t + 20 for t in streams["time"][9:]]
    result = compare_steps({"steps": [step("Work", 10, 4)]}, intervals, streams, {"icu_hr_zones": ZONES})
    assert result["steps"][0]["observed"]["source"] == "interval_averages"
    assert result["steps"][0]["observed"]["time_in_zone_seconds"] is None

    intervals, streams = recording([(10, 155)])
    intervals["icu_intervals"][0]["average_speed"] = 3.2
    intervals["icu_intervals"][0]["average_watts"] = 220
    for target, metric, value in [("pace", "speed_mps", 3.2), ("power", "power_watts", 220)]:
        result = compare_steps({"steps": [{"duration": 10, target: {"value": 1}}]},
                               intervals, streams, {})
        assert result["steps"][0]["observed"]["metric"] == metric
        assert result["steps"][0]["observed"]["average"] == value


def test_unavailable_structures_are_explicit():
    assert compare_steps(None, {}, {}, {})["status"] == "unavailable"
    assert compare_steps({"steps": [{"reps": 0, "steps": [step("Work", 300, 4)]}]},
                         {}, {}, {})["status"] == "unavailable"
    assert compare_steps({"steps": [step("Work", 300, 4)]}, {}, {}, {})["status"] == "unavailable"


@pytest.fixture
def coach(monkeypatch):
    tools = types.ModuleType("langchain_core.tools")
    class Tool:
        def __init__(self, func):
            self.invoke = lambda args: func(**args)
    def tool(value):
        return (lambda func: Tool(func)) if isinstance(value, str) else Tool(value)
    tools.tool = tool
    langchain = types.ModuleType("langchain_core")
    langchain.tools = tools
    monkeypatch.setitem(sys.modules, "langchain_core", langchain)
    monkeypatch.setitem(sys.modules, "langchain_core.tools", tools)
    dotenv = types.ModuleType("dotenv")
    dotenv.load_dotenv = lambda **kwargs: None
    monkeypatch.setitem(sys.modules, "dotenv", dotenv)
    memory = types.ModuleType("agent_memory")
    memory.SupabaseAgentMemory = lambda: types.SimpleNamespace()
    monkeypatch.setitem(sys.modules, "agent_memory", memory)
    client = types.ModuleType("intervals_icu_client")
    client.IntervalsClient = type("IntervalsClient", (), {})
    client.IntervalsAPIError = type("IntervalsAPIError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "intervals_icu_client", client)
    monkeypatch.delitem(sys.modules, "activity_analysis", raising=False)
    spec = importlib.util.spec_from_file_location("comparison_coach_test", Path(__file__).with_name("coach_tools.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tool_preserves_summary_and_selects_unique_type(coach, monkeypatch):
    event = {"category": "WORKOUT", "name": "Run", "type": "Run", "moving_time": 300,
             "workout_doc": {"steps": [step("Work", 300, 4)]}}
    intervals, streams = recording([(300, 165)])
    client = types.SimpleNamespace(get_events=lambda **kwargs: [event])
    monkeypatch.setattr(coach.IntervalsClient, "from_env", lambda: client, raising=False)
    coach.memory.get_activities_in_range = lambda *args: [
        {"activity_name": "Yoga", "activity_type": "Yoga", "moving_time_seconds": 200},
        {"activity_name": "Run", "activity_type": "Run", "moving_time_seconds": 300}]
    coach.memory.get_activity_ids_for_date = lambda date: [
        {"activity_id": "1", "activity_name": "Yoga", "activity_type": "Yoga"},
        {"activity_id": "2", "activity_name": "Run", "activity_type": "Run"}]
    monkeypatch.setattr(coach, "fetch_activity_data", lambda client, activity_id, stream_types:
                        ({"icu_hr_zones": ZONES}, streams, intervals))
    result = coach.compare_planned_vs_actual.invoke({"target_date": "2026-01-01"})
    assert len(result["actual"]) == 2
    assert result["delta"]["duration_s"] == 0
    assert result["step_comparison"]["activity_id"] == "2"
    assert result["step_comparison"]["steps"][0]["segment_indices"] == [0]
    coach.memory.get_activity_ids_for_date = lambda date: [
        {"activity_id": "2", "activity_name": "Run", "activity_type": "Run"},
        {"activity_id": "3", "activity_name": "Run 2", "activity_type": "Run"}]
    result = coach.compare_planned_vs_actual.invoke({"target_date": "2026-01-01"})
    assert result["step_comparison"]["status"] == "ambiguous"
    assert "delta" not in result
