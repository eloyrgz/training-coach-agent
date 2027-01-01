import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session


@pytest.fixture
def tools(monkeypatch):
    intervals = types.ModuleType("intervals_icu_client")

    class IntervalsAPIError(Exception):
        def __init__(self, message, status_code=None):
            super().__init__(message)
            self.status_code = status_code

    class IntervalsClient:
        @classmethod
        def from_env(cls):
            return None

    intervals.IntervalsClient = IntervalsClient
    intervals.IntervalsAPIError = IntervalsAPIError
    monkeypatch.setitem(sys.modules, "intervals_icu_client", intervals)

    package = types.ModuleType("plan_generator")
    package.__path__ = []
    modules = {
        "plan_generator": package,
        "plan_generator.db": types.ModuleType("plan_generator.db"),
        "plan_generator.config": types.ModuleType("plan_generator.config"),
        "plan_generator.intervals_push": types.ModuleType("plan_generator.intervals_push"),
        "plan_generator.plan_engine": types.ModuleType("plan_generator.plan_engine"),
    }
    modules["plan_generator.db"].PlanGeneratorDB = object
    modules["plan_generator.config"].get_db_uri = lambda: ""
    modules["plan_generator.config"].get_plan_schema = lambda: "plan_gen"
    push = modules["plan_generator.intervals_push"]
    push.build_intervals_lookup = lambda workouts: workouts
    push.build_plan_events = lambda *args: []
    push.match_workout = lambda name, workouts: any(w["name"] == name for w in workouts)
    push.normalize_description_repeats = lambda value: value
    push.normalize_workout_doc = lambda value: value
    modules["plan_generator.plan_engine"].generate_plan = lambda **kwargs: None
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    spec = importlib.util.spec_from_file_location("running_plan_tools_test", Path(__file__).with_name("plan_tools.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def workout(steps, duration, **fields):
    return {
        "id": 123, "name": "RT7", "type": "Run", "description": "Threshold",
        "moving_time": duration, "workout_doc": {"duration": duration, "steps": steps},
        **fields,
    }


def client_for(tools, monkeypatch, response):
    client = types.SimpleNamespace(get_workout=lambda workout_id: response)
    monkeypatch.setattr(tools.IntervalsClient, "from_env", lambda: client)
    return client


def details(tools, workout_id=123):
    return tools.get_running_workout_details.invoke({"intervals_workout_id": workout_id})


def test_search_id_flows_to_steady_workout_details(tools, monkeypatch):
    remote = workout([{"text": "Easy", "duration": 1800, "pace": {"start": 70, "end": 80, "units": "percent"}}], 1800, folder_id=42)
    client = client_for(tools, monkeypatch, remote)
    client.get_workouts = lambda: [remote]

    class DB:
        def fetchall(self, query, params):
            return [("local-uid", "RT7", "Tempo", 30, "easy", "aerobic")]

        def close(self):
            pass

    monkeypatch.setenv("INTERVALS_WORKOUT_FOLDER_ID", "42")
    monkeypatch.setattr(tools, "_get_db", DB)
    result = tools.search_running_workouts.invoke({})[0]
    response = details(tools, result["intervals_workout_id"])
    assert response["intervals_workout_id"] == 123
    assert response["name"] == "RT7"
    assert response["type"] == "Run"
    assert response["description"] == "Threshold"
    assert response["source"] == "Intervals.icu"
    assert response["total_duration_seconds"] == response["fixed_steps_duration_seconds"] == 1800
    assert response["steps"][0]["pace"] == remote["workout_doc"]["steps"][0]["pace"]
    assert response["steps"][0]["intensity_target_status"] == "provided"
    assert tools.get_running_workout_details in tools.PLAN_TOOLS


@pytest.mark.parametrize("invalid_id", [None, 0, "../1", "01", True])
def test_search_excludes_invalid_workout_ids(tools, monkeypatch, invalid_id):
    remote = workout([], 1800, id=invalid_id, folder_id=42)
    client = client_for(tools, monkeypatch, remote)
    client.get_workouts = lambda: [remote]

    class DB:
        def fetchall(self, query, params):
            return [("local-uid", "RT7", "Tempo", 30, "easy", "aerobic")]

        def close(self):
            pass

    monkeypatch.setenv("INTERVALS_WORKOUT_FOLDER_ID", "42")
    monkeypatch.setattr(tools, "_get_db", DB)
    assert tools.search_running_workouts.invoke({}) == []


def test_repeats_and_discrepant_duration(tools, monkeypatch):
    steps = [
        {"text": "Warm-up", "duration": 900, "hr": {"units": "hr_zone", "value": 2}},
        {"text": "Intervals", "reps": 3, "steps": [
            {"text": "Work", "duration": 480, "rpe": {"start": 7, "end": 8}},
            {"text": "Recovery", "duration": 120, "power": {"units": "w", "value": 100}},
        ]},
        {"text": "Cool-down", "duration": 600, "intensity": "cooldown"},
    ]
    remote = workout(steps, 3200)
    client_for(tools, monkeypatch, remote)
    result = details(tools)
    assert result["steps"][1]["reps"] == 3
    assert [s["text"] for s in result["steps"][1]["steps"]] == ["Work", "Recovery"]
    assert result["fixed_steps_duration_seconds"] == 3300
    assert result["duration_discrepancy"] is True
    assert result["steps"][2]["intensity_target_status"] == "not_provided"
    assert result["workout_doc"] == remote["workout_doc"]


def test_nested_repeats_freeform_distance_and_missing_targets(tools, monkeypatch):
    steps = [{"text": "Outer", "reps": 2, "steps": [
        {"text": "Inner", "reps": 3, "steps": [
            {"text": "Fast", "distance": 400, "pace": {"units": "pace", "start": 240, "end": 250}},
            {"text": "Easy by feel", "duration": 60, "optional": True},
        ]},
    ]}]
    client_for(tools, monkeypatch, workout(steps, 3600))
    result = details(tools, "123")
    inner = result["steps"][0]["steps"][0]
    assert inner["reps"] == 3
    assert inner["steps"][0]["distance"] == 400
    assert inner["steps"][0]["pace"]["end"] == 250
    assert inner["steps"][1]["optional"] is True
    assert inner["steps"][1]["intensity_target_status"] == "not_provided"
    assert result["fixed_steps_duration_seconds"] is None


def test_missing_structure_is_explicit(tools, monkeypatch):
    client_for(tools, monkeypatch, workout([], 1200, workout_doc=None))
    result = details(tools)
    assert result["structure_status"] == "not_available"
    assert result["steps"] is None
    assert result["total_duration_seconds"] == 1200


def test_lap_press_duration_is_not_treated_as_fixed(tools, monkeypatch):
    client_for(tools, monkeypatch, workout([{"duration": 300, "until_lap_press": True}], 300))
    result = details(tools)
    assert result["fixed_steps_duration_seconds"] is None


def test_distance_step_with_estimated_duration_is_not_fixed(tools, monkeypatch):
    client_for(tools, monkeypatch, workout([{"distance": 400, "duration": 120}], 120))
    assert details(tools)["fixed_steps_duration_seconds"] is None


def test_invalid_id_and_upstream_errors(tools, monkeypatch):
    assert "search_running_workouts" in details(tools, "../1")["error"]
    assert "credentials" in details(tools)["error"]

    def fail(workout_id):
        raise tools.IntervalsAPIError("service unavailable", status_code=503)

    client = client_for(tools, monkeypatch, None)
    client.get_workout = fail
    assert "service unavailable" in details(tools)["error"]

    def not_found(workout_id):
        raise tools.IntervalsAPIError("not found", status_code=404)

    client.get_workout = not_found
    assert "Search again" in details(tools)["error"]


def test_mcp_search_to_details(tools, monkeypatch):
    remote = workout([{"text": "Easy", "duration": 1200}], 1200, folder_id=42)
    client = client_for(tools, monkeypatch, remote)
    client.get_workouts = lambda: [remote]

    class DB:
        def fetchall(self, query, params):
            return [("local-uid", "RT7", "Tempo", 20, "easy", "aerobic")]

        def close(self):
            pass

    monkeypatch.setenv("INTERVALS_WORKOUT_FOLDER_ID", "42")
    monkeypatch.setattr(tools, "_get_db", DB)
    monkeypatch.setitem(sys.modules, "plan_tools", tools)
    coach_tools = types.ModuleType("coach_tools")
    coach_tools.memory = types.SimpleNamespace(
        get_operational_diagnostics_snapshot=lambda: {}
    )
    monkeypatch.setitem(sys.modules, "coach_tools", coach_tools)
    spec = importlib.util.spec_from_file_location("running_mcp_test", Path(__file__).with_name("mcp_server.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    async def exercise():
        async with create_connected_server_and_client_session(module.server) as session:
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert {"search_running_workouts", "get_running_workout_details"} <= names
            search = await session.call_tool("search_running_workouts", {"query": "RT7"})
            assert not search.isError
            found = json.loads(search.content[0].text)
            result = await session.call_tool(
                "get_running_workout_details",
                {"intervals_workout_id": found["intervals_workout_id"]},
            )
            assert not result.isError
            detail = json.loads(result.content[0].text)
            assert detail["steps"][0]["intensity_target_status"] == "not_provided"
            assert detail["total_duration_seconds"] == 1200
            invalid = await session.call_tool("get_running_workout_details", {"intervals_workout_id": "../1"})
            assert "Invalid Intervals workout ID" in invalid.content[0].text

    asyncio.run(exercise())
