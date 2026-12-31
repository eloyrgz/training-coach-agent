"""Validation and evidence presentation for explicitly linked sports goals."""

import math
from datetime import date


def validate_goal_changes(changes: dict) -> dict:
    allowed = {"title", "goal_type", "priority", "target_date", "target_metrics", "notes"}
    if not isinstance(changes, dict) or not changes or changes.keys() - allowed:
        raise ValueError("Provide at least one supported goal field.")
    result = dict(changes)
    for field in ("title", "goal_type"):
        if field in result:
            value = result[field]
            if not isinstance(value, str) or not value.strip() or len(value.strip()) > 200:
                raise ValueError(f"{field} must be non-empty text of at most 200 characters.")
            result[field] = value.strip()
    if "priority" in result and result["priority"] not in ("principal", "secondary"):
        raise ValueError("priority must be principal or secondary.")
    if "target_date" in result and result["target_date"] is not None:
        value = result["target_date"]
        try:
            if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
                raise ValueError
        except ValueError:
            raise ValueError("target_date must be YYYY-MM-DD or null.") from None
    if "notes" in result:
        value = result["notes"]
        if value is not None and (not isinstance(value, str) or len(value) > 2000):
            raise ValueError("notes must be text of at most 2000 characters or null.")
    if "target_metrics" in result:
        metrics = result["target_metrics"]
        if not isinstance(metrics, dict) or len(metrics) > 20:
            raise ValueError("target_metrics must be an object with at most 20 metrics.")
        for name, metric in metrics.items():
            if (not isinstance(name, str) or not name.strip() or len(name) > 100
                    or not isinstance(metric, dict) or set(metric) != {"value", "unit"}
                    or isinstance(metric["value"], bool)
                    or not isinstance(metric["value"], (int, float))
                    or metric["value"] < 0 or metric["value"] > 10**15
                    or not math.isfinite(metric["value"])
                    or not isinstance(metric["unit"], str) or not metric["unit"].strip()
                    or len(metric["unit"]) > 50):
                raise ValueError("Each metric needs a name, non-negative finite value and unit.")
    return result


def goal_conflicts(goals: list[dict]) -> list[dict]:
    """Report same-date priorities as possible conflicts, never as proven overlaps."""
    open_goals = [g for g in goals if g["status"] == "open" and g["target_date"]]
    return [
        {"goal_ids": [left["id"], right["id"]], "date": str(left["target_date"]),
         "explanation": "Same target date; priorities and actual commitments need review."}
        for index, left in enumerate(open_goals)
        for right in open_goals[index + 1:]
        if left["target_date"] == right["target_date"]
    ]


def goal_progress(goal: dict, evidence: dict) -> dict:
    activities = evidence["activities"]
    plans = evidence["plans"]
    gaps = []
    if not activities:
        gaps.append("No activities have been explicitly linked; this does not prove no training occurred.")
    if any(not item["available"] for item in activities):
        gaps.append("Some linked activities are deleted or unavailable and are not observed evidence.")
    if not plans:
        gaps.append("No plan is linked; a plan is not required for a goal.")
    if any(not item["available"] for item in plans):
        gaps.append("Some linked plans no longer exist.")
    if not goal["target_date"]:
        gaps.append("No target date was provided.")
    return {
        "goal": goal,
        "observed_activities": activities,
        "linked_plans": plans,
        "estimates": [],
        "data_gaps": gaps,
        "limitations": [
            "Links are explicit associations, not proof of goal completion or plan adherence.",
            "No readiness, outcome prediction or inferred metric is calculated.",
        ],
    }
