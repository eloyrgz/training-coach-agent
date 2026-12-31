import importlib.util
import sys
import types
from pathlib import Path

import pytest

from goal_tracking import goal_conflicts, goal_progress, validate_goal_changes
from test_adaptive_training_review import coach


class GoalMemory:
    def __init__(self):
        self.goals = {}
        self.links = set()

    def create_sports_goal(self, values):
        if any((g["title"].casefold(), g["target_date"]) ==
               (values["title"].casefold(), values["target_date"]) for g in self.goals.values()):
            raise ValueError("A goal with this title and date already exists, including closed goals.")
        goal = {"id": len(self.goals) + 1, **values, "status": "open"}
        self.goals[goal["id"]] = goal
        return goal.copy()

    def update_sports_goal(self, goal_id, changes):
        if goal_id not in self.goals:
            return None
        self.goals[goal_id].update(changes)
        return self.goals[goal_id].copy()

    def list_sports_goals(self, include_closed=False):
        return [g.copy() for g in self.goals.values() if include_closed or g["status"] == "open"]

    def get_sports_goal(self, goal_id):
        return self.goals.get(goal_id)

    def link_sports_goal(self, goal_id, kind, reference):
        if goal_id not in self.goals or self.goals[goal_id]["status"] != "open":
            return False
        if (kind, reference) not in {("activity", "a1"), ("plan", 7)}:
            return False
        self.links.add((goal_id, kind, reference))
        return True

    def unlink_sports_goal(self, goal_id, kind, reference):
        link = (goal_id, kind, reference)
        if link not in self.links:
            return False
        self.links.remove(link)
        return True

    def get_sports_goal_evidence(self, goal_id):
        return {
            "activities": [{"activity_id": ref, "available": True, "distance_meters": None}
                           for gid, kind, ref in self.links if gid == goal_id and kind == "activity"],
            "plans": [{"plan_id": ref, "available": True}
                      for gid, kind, ref in self.links if gid == goal_id and kind == "plan"],
        }


def test_goal_lifecycle_no_date_or_plan_and_duplicate(coach):
    coach.memory = GoalMemory()
    goal = coach.create_sports_goal.invoke({"title": " Mountain challenge ", "goal_type": "hiking"})
    assert goal["target_date"] is None
    assert goal["priority"] == "secondary"
    assert "error" in coach.create_sports_goal.invoke({"title": "mountain challenge", "goal_type": "hiking"})
    progress = coach.get_sports_goal_progress.invoke({"goal_id": goal["id"]})
    assert progress["linked_plans"] == []
    assert progress["observed_activities"] == []
    assert progress["estimates"] == []
    assert any("No target date" in gap for gap in progress["data_gaps"])
    edited = coach.edit_sports_goal.invoke({
        "goal_id": goal["id"], "changes": {"priority": "principal", "notes": "Flexible schedule"},
    })
    assert edited["priority"] == "principal" and edited["target_date"] is None
    assert coach.close_sports_goal.invoke({"goal_id": goal["id"]})["status"] == "closed"
    assert coach.list_sports_goals.invoke({})["goals"] == []
    assert len(coach.list_sports_goals.invoke({"include_closed": True})["goals"]) == 1
    assert "error" in coach.create_sports_goal.invoke({"title": "mountain challenge", "goal_type": "hiking"})


def test_explicit_links_are_idempotent_and_show_only_observed_data(coach):
    coach.memory = GoalMemory()
    goal = coach.create_sports_goal.invoke({"title": "Run", "goal_type": "fitness"})
    args = {"goal_id": goal["id"], "kind": "activity", "reference": "a1"}
    assert coach.link_sports_goal.invoke(args)["linked"]
    assert coach.link_sports_goal.invoke(args)["linked"]
    assert "error" in coach.link_sports_goal.invoke({**args, "reference": "missing"})
    assert coach.link_sports_goal.invoke({"goal_id": goal["id"], "kind": "plan", "reference": "7"})["linked"]
    progress = coach.get_sports_goal_progress.invoke({"goal_id": goal["id"]})
    assert progress["observed_activities"] == [{"activity_id": "a1", "available": True, "distance_meters": None}]
    assert progress["linked_plans"] == [{"plan_id": 7, "available": True}]
    assert progress["estimates"] == []
    assert coach.unlink_sports_goal.invoke(args)["linked"] is False
    assert "error" in coach.unlink_sports_goal.invoke(args)
    coach.close_sports_goal.invoke({"goal_id": goal["id"]})
    assert "error" in coach.link_sports_goal.invoke(args)


@pytest.mark.parametrize("changes", [
    {"target_date": "2026-02-30"}, {"target_date": "20260101"}, {"priority": "high"},
    {"target_metrics": {"distance": {"value": float("nan"), "unit": "km"}}},
    {"target_metrics": {"distance": {"value": True, "unit": "km"}}},
    {"target_metrics": {"distance": {"value": 10**1000, "unit": "km"}}},
    {"target_metrics": {"distance": {"value": 10}}}, {"status": "closed"},
])
def test_invalid_goal_changes_are_rejected(changes):
    with pytest.raises(ValueError):
        validate_goal_changes(changes)


def test_optional_fields_and_potential_conflicts():
    assert validate_goal_changes({"target_date": None, "notes": None, "target_metrics": {}})
    goals = [
        {"id": 1, "status": "open", "priority": "principal", "target_date": "2027-01-01"},
        {"id": 2, "status": "open", "priority": "secondary", "target_date": "2027-01-01"},
        {"id": 3, "status": "open", "priority": "secondary", "target_date": None},
        {"id": 4, "status": "closed", "priority": "principal", "target_date": "2027-01-01"},
    ]
    assert goal_conflicts(goals) == [{
        "goal_ids": [1, 2], "date": "2027-01-01",
        "explanation": "Same target date; priorities and actual commitments need review.",
    }]
    result = goal_progress(goals[0], {
        "activities": [{"activity_id": "removed", "available": False}],
        "plans": [{"plan_id": 2, "available": False}],
    })
    assert len(result["data_gaps"]) == 2
    assert result["estimates"] == []


def test_evidence_without_plan_never_queries_plan_schema(monkeypatch):
    psycopg = types.ModuleType("psycopg2")
    extras = types.ModuleType("psycopg2.extras")
    extras.RealDictCursor = object
    psycopg.extras = extras
    monkeypatch.setitem(sys.modules, "psycopg2", psycopg)
    monkeypatch.setitem(sys.modules, "psycopg2.extras", extras)
    spec = importlib.util.spec_from_file_location("goal_memory_test", Path(__file__).with_name("agent_memory.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, query, params):
            assert "plan_instances" not in query
            assert params == (42,)

        def fetchall(self):
            return []

    memory = module.SupabaseAgentMemory.__new__(module.SupabaseAgentMemory)
    memory._cursor = Cursor
    assert memory.get_sports_goal_evidence(42) == {"activities": [], "plans": []}


def test_database_duplicate_is_reported_but_other_failures_propagate(monkeypatch):
    class UniqueViolation(Exception):
        pass

    psycopg = types.ModuleType("psycopg2")
    psycopg.errors = types.SimpleNamespace(UniqueViolation=UniqueViolation)
    extras = types.ModuleType("psycopg2.extras")
    extras.RealDictCursor = object
    extras.Json = lambda value: value
    monkeypatch.setitem(sys.modules, "psycopg2", psycopg)
    monkeypatch.setitem(sys.modules, "psycopg2.extras", extras)
    spec = importlib.util.spec_from_file_location("goal_memory_duplicate_test", Path(__file__).with_name("agent_memory.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    memory = module.SupabaseAgentMemory.__new__(module.SupabaseAgentMemory)

    class Cursor:
        failure = UniqueViolation

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, query, params):
            raise self.failure("database error")

    cursor = Cursor()
    memory._cursor = lambda: cursor
    values = {"title": "Race", "goal_type": "race", "priority": "principal",
              "target_date": None, "target_metrics": {}, "notes": None}
    with pytest.raises(ValueError, match="already exists"):
        memory.create_sports_goal(values)
    cursor.failure = RuntimeError
    with pytest.raises(RuntimeError, match="database error"):
        memory.create_sports_goal(values)
