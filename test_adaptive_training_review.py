import importlib.util
import sys
import types
from pathlib import Path

import pytest


class _Tool:
    def __init__(self, func):
        self.invoke = lambda args: func(**args)


@pytest.fixture
def coach(monkeypatch):
    tools = types.ModuleType("langchain_core.tools")
    def tool(value):
        return (lambda func: _Tool(func)) if isinstance(value, str) else _Tool(value)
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
    class IntervalsAPIError(Exception):
        pass
    client.IntervalsClient = type("IntervalsClient", (), {})
    client.IntervalsAPIError = IntervalsAPIError
    monkeypatch.setitem(sys.modules, "intervals_icu_client", client)

    activity = types.ModuleType("activity_analysis")
    activity.STREAM_TYPES = []
    activity.fetch_activity_data = lambda *args: ({}, {}, {})
    activity.is_valid_activity_id = lambda value: True
    activity.summarize_activity = lambda *args: {}
    monkeypatch.setitem(sys.modules, "activity_analysis", activity)
    comparison = types.ModuleType("workout_comparison")
    comparison.compare_steps = lambda *args: {}
    monkeypatch.setitem(sys.modules, "workout_comparison", comparison)

    spec = importlib.util.spec_from_file_location(
        "adaptive_review_coach_test", Path(__file__).with_name("coach_tools.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _install_sources(coach, monkeypatch, events, activities):
    class Client:
        def get_events(self, **kwargs):
            return events

        def create_events_bulk(self, *args, **kwargs):
            raise AssertionError("A schedule review must not write calendar events.")

    monkeypatch.setattr(coach.IntervalsClient, "from_env", lambda: Client(), raising=False)
    coach.memory.get_activities_in_range = lambda *args: activities
    coach.memory.get_weekly_load_trend = lambda *args, **kwargs: [{"week_start": "2026-01-05"}]
    coach.memory.query_wellness = lambda *args, **kwargs: {"records": []}
    coach.memory.get_injury_context = lambda *args, **kwargs: []


def test_unapproved_calendar_delete_is_not_exposed_as_a_model_tool(coach):
    assert coach.propose_training_schedule in coach.ALL_TOOLS
    assert coach.delete_scheduled_workout not in coach.ALL_TOOLS


def test_chat_note_preserves_text_and_posted_activity_reference(coach, monkeypatch):
    seen = []
    coach.memory.add_training_note = lambda text, day, **kwargs: (
        seen.append((text, day, kwargs)) or {"status": "saved", "id": 7}
    )
    coach.memory.get_activity_ids_for_date = lambda _day: [{"activity_id": "42", "activity_name": "Run"}]
    coach.memory.link_training_note = lambda note_id, activity_id: (
        seen.append((note_id, activity_id)) or True
    )
    client = types.SimpleNamespace(post_activity_message=lambda activity_id, text: seen.append((activity_id, text)))
    monkeypatch.setattr(coach.IntervalsClient, "from_env", lambda: client, raising=False)
    result = coach._add_training_note("  note  ", "2026-01-01", generate_embedding=False)
    assert result["activity_id"] == "42"
    assert seen == [("  note  ", "2026-01-01", {"generate_embedding": False}),
                    ("42", "  note  "), (7, "42")]


def test_chat_note_reports_reference_failure(coach, monkeypatch):
    coach.memory.add_training_note = lambda *_args, **_kwargs: {"status": "saved", "id": 7}
    coach.memory.get_activity_ids_for_date = lambda _day: [{"activity_id": "42", "activity_name": "Run"}]
    coach.memory.link_training_note = lambda *_args: False
    monkeypatch.setattr(coach.IntervalsClient, "from_env", lambda: types.SimpleNamespace(
        post_activity_message=lambda *_args: None), raising=False)
    assert "local_reference_error" in coach._add_training_note("note", "2026-01-01", generate_embedding=False)


def test_review_keeps_multiple_daily_sessions_unmatched(coach, monkeypatch):
    events = [
        {"id": 1, "start_date_local": "2026-01-06T08:00:00", "category": "WORKOUT",
         "type": "Run", "name": "Intervals"},
        {"id": 2, "start_date_local": "2026-01-06T18:00:00", "category": "WORKOUT",
         "type": "WeightTraining", "name": "Strength"},
    ]
    activities = [
        {"activity_date": "2026-01-06T08:00:00", "activity_name": "Morning run",
         "activity_type": "Run", "rpe": 8, "feel": 2},
        {"activity_date": "2026-01-06T18:00:00", "activity_name": "Gym",
         "activity_type": "WeightTraining", "rpe": 5},
    ]
    _install_sources(coach, monkeypatch, events, activities)

    result = coach.review_training_schedule.invoke({
        "start_date": "2026-01-06",
        "end_date": "2026-01-06",
        "availability": "Only 45 minutes on Wednesday",
    })

    assert len(result["planned_workouts"]) == 2
    assert len(result["recorded_activities"]) == 2
    assert result["daily_alignment"] == [{
        "date": "2026-01-06",
        "planned_count": 2,
        "actual_count": 2,
        "unique_same_type_match": False,
        "status": "ambiguous_multiple_sessions",
    }]
    assert result["missing_context"] == ["goals", "sport_preferences"]
    assert result["status"] == "read_only_review_context"


def test_review_identifies_single_match_and_marks_missing_recovery_data(coach, monkeypatch):
    _install_sources(
        coach,
        monkeypatch,
        [{"id": 1, "start_date_local": "2026-01-06T08:00:00",
          "category": "WORKOUT", "type": "Run", "name": "Easy run"}],
        [{"activity_date": "2026-01-06", "activity_name": "Run", "activity_type": "Run",
          "icu_load": 30, "rpe": None, "feel": None}],
    )
    coach.memory.query_wellness = lambda *args, **kwargs: {"records": [], "summary": {}}
    coach.memory.get_injury_context = lambda *args, **kwargs: []

    result = coach.review_training_schedule.invoke({
        "start_date": "2026-01-06",
        "end_date": "2026-01-06",
        "goals": "Trail race in spring",
        "sport_preferences": "Running and strength",
    })

    assert result["daily_alignment"][0]["unique_same_type_match"] is True
    assert result["recorded_activities"][0]["rpe"] is None
    assert result["wellness"]["records"] == []
    assert result["wellness_date_range"] == {"start": "2025-12-24", "end": "2026-01-06"}
    assert "No wellness records were returned for the review window or its preceding baseline." in result["data_gaps"]
    assert "No relevant subjective notes were returned." in result["data_gaps"]
    assert "availability" in result["missing_context"]
    assert any(item.startswith("No schedule changes were made.") for item in result["review_limits"])
    assert any("not proof that no training occurred" in item for item in result["review_limits"])


def test_review_rejects_ranges_over_fourteen_days_before_fetching(coach, monkeypatch):
    called = False

    class Client:
        def get_events(self, **kwargs):
            nonlocal called
            called = True
            return []

    monkeypatch.setattr(coach.IntervalsClient, "from_env", lambda: Client(), raising=False)
    result = coach.review_training_schedule.invoke({
        "start_date": "2026-01-01",
        "end_date": "2026-01-15",
    })

    assert "error" in result
    assert called is False


def test_review_surfaces_calendar_fetch_failure(coach, monkeypatch):
    class Client:
        def get_events(self, **kwargs):
            raise coach.IntervalsAPIError("calendar unavailable")

    monkeypatch.setattr(coach.IntervalsClient, "from_env", lambda: Client(), raising=False)
    result = coach.review_training_schedule.invoke({
        "start_date": "2026-01-06",
        "end_date": "2026-01-06",
    })

    assert result == {"error": "Failed to fetch planned workouts: calendar unavailable"}
