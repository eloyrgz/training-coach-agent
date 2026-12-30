"""Plan generation tools exposed to the LLM agent.

Wraps plan_generator submodule functionality as LangChain @tool functions
so the chat agent can generate, list, and manage training plans conversationally.
"""
from __future__ import annotations

import os
import re
from datetime import date, time
from pathlib import Path
from typing import Optional
from langchain_core.tools import tool
from dotenv import load_dotenv

from intervals_icu_client import IntervalsClient, IntervalsAPIError

from import_utils import ensure_submodule_importable

ensure_submodule_importable("plan_generator")

from plan_generator.db import PlanGeneratorDB
from plan_generator.config import get_db_uri, get_plan_schema
from plan_generator.intervals_push import (
    build_intervals_lookup, build_plan_events, match_workout,
    normalize_description_repeats, normalize_workout_doc,
)
from plan_generator.plan_engine import generate_plan as _engine_generate_plan

load_dotenv(override=True)


def _get_db() -> PlanGeneratorDB:
    return PlanGeneratorDB(get_db_uri())


def _running_library_index(remote_workouts: list) -> list:
    # One lookup per workout so duplicate code/name matches stay detectable.
    return [
        (remote, build_intervals_lookup([remote]))
        for remote in remote_workouts
        if remote.get("type") in ("Run", "TrailRun")
    ]


def _running_library_matches(workout_name: str, index: list) -> list:
    return [remote for remote, lookup in index if match_workout(workout_name, lookup)]


def _like_pattern(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@tool
def search_running_workouts(
    query: str = "",
    workout_type: Optional[str] = None,
    duration_max: Optional[float] = None,
    limit: int = 10,
) -> list:
    """Find running workouts in Supabase that match the configured Intervals library folder.
    query searches workout names/codes (e.g. RF5); workout_type filters the local
    classification (e.g. Foundation, Long Run). duration_max is in minutes.
    Returns workout_uid for scheduling and intervals_workout_id for
    get_running_workout_details, plus duration, intensity and purpose.
    """
    try:
        folder_id = int(os.environ["INTERVALS_WORKOUT_FOLDER_ID"])
    except (KeyError, ValueError):
        return [{"error": "Set INTERVALS_WORKOUT_FOLDER_ID to a valid folder ID."}]
    client = IntervalsClient.from_env()
    if not client:
        return [{"error": "Intervals.icu credentials not configured."}]
    conditions = ["source_zip <> 'ntc-catalog'", "workout_name ILIKE %s"]
    params = [_like_pattern(query)]
    if workout_type:
        conditions.append("workout_type ILIKE %s")
        params.append(_like_pattern(workout_type))
    if duration_max is not None:
        conditions.append("duration_minutes <= %s")
        params.append(duration_max)
    db = _get_db()
    try:
        rows = db.fetchall(
            f"""
            SELECT workout_uid, workout_name, workout_type, duration_minutes, intensity, purpose
            FROM {get_plan_schema()}.workout_library
            WHERE {' AND '.join(conditions)}
            ORDER BY workout_name, workout_uid
            """,
            tuple(params),
        )
    finally:
        db.close()
    try:
        remote_workouts = [
            remote for remote in client.get_workouts()
            if remote.get("folder_id") == folder_id
        ]
    except IntervalsAPIError as error:
        return [{"error": f"Failed to fetch workout library: {error}"}]
    index = _running_library_index(remote_workouts)
    results = []
    for row in rows:
        matches = _running_library_matches(row[1], index)
        if len(matches) != 1 or not re.fullmatch(r"[1-9][0-9]*", str(matches[0].get("id", ""))):
            continue
        results.append({
            "workout_uid": row[0], "name": row[1], "workout_type": row[2],
            "duration_min": float(row[3]) if row[3] is not None else None,
            "intensity": row[4], "purpose": row[5],
            "intervals_workout_id": matches[0].get("id"),
        })
        if len(results) >= max(1, min(limit, 50)):
            break
    return results


def _annotate_workout_steps(steps: list) -> list:
    annotated = []
    for step in steps:
        if not isinstance(step, dict):
            annotated.append(step)
            continue
        item = dict(step)
        if isinstance(step.get("steps"), list):
            item["steps"] = _annotate_workout_steps(step["steps"])
        else:
            target_fields = ("pace", "power", "hr", "heart_rate", "effort", "rpe", "maxeffort")
            item["intensity_target_status"] = (
                "provided" if any(step.get(field) for field in target_fields) else "not_provided"
            )
        annotated.append(item)
    return annotated


def _fixed_steps_duration(steps: list) -> Optional[float]:
    """Sum fixed-duration steps only; distance, optional and open-ended steps are unknown."""
    total = 0
    for step in steps:
        if not isinstance(step, dict) or step.get("optional") or step.get("until_lap_press"):
            return None
        if "press lap" in str(step.get("text", "")).lower():
            return None
        if "steps" in step:
            children, reps = step["steps"], step.get("reps")
            if not isinstance(children, list) or not children or isinstance(reps, bool) or not isinstance(reps, int) or reps < 1:
                return None
            duration = _fixed_steps_duration(children)
            if duration is None:
                return None
            total += duration * reps
        else:
            duration = step.get("duration")
            if step.get("distance") is not None or isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration < 0:
                return None
            total += duration
    return total


@tool
def get_running_workout_details(intervals_workout_id: int | str) -> dict:
    """Retrieve a running workout's complete structure from Intervals.icu.

    Pass intervals_workout_id directly from search_running_workouts. Durations
    are seconds; steps and targets retain their original Intervals.icu fields.
    Missing intensity targets are explicitly marked, not inferred from text.
    """
    workout_id = str(intervals_workout_id)
    if not re.fullmatch(r"[1-9][0-9]*", workout_id):
        return {"error": "Invalid Intervals workout ID. Use intervals_workout_id from search_running_workouts."}
    client = IntervalsClient.from_env()
    if not client:
        return {"error": "Intervals.icu credentials not configured. Set INTERVALS_ATHLETE_ID and INTERVALS_API_KEY."}
    try:
        remote = client.get_workout(workout_id)
    except IntervalsAPIError as error:
        if error.status_code == 404:
            return {"error": f"Workout {workout_id} was not found on Intervals.icu. Search again for a current ID."}
        return {"error": f"Failed to fetch workout {workout_id} from Intervals.icu: {error}"}
    if not isinstance(remote, dict) or str(remote.get("id")) != workout_id:
        return {"error": "Intervals.icu returned an invalid workout response. Search again or retry later."}
    if remote.get("type") not in ("Run", "TrailRun"):
        return {"error": f"Workout {workout_id} is not a running workout. Search for a running workout ID."}

    doc = remote.get("workout_doc")
    if doc is not None and not isinstance(doc, dict):
        return {"error": "Intervals.icu returned an invalid workout structure. Retry or inspect it on Intervals.icu."}
    steps = doc.get("steps") if doc else None
    if steps is not None and not isinstance(steps, list):
        return {"error": "Intervals.icu returned invalid workout steps. Retry or inspect them on Intervals.icu."}
    calculated = _fixed_steps_duration(steps) if steps else None
    reported = remote.get("moving_time")
    doc_duration = doc.get("duration") if doc else None
    durations = [value for value in (reported, doc_duration, calculated)
                 if isinstance(value, (int, float)) and not isinstance(value, bool)]
    return {
        "intervals_workout_id": remote["id"],
        "name": remote.get("name"),
        "type": remote.get("type"),
        "description": remote.get("description"),
        "source": "Intervals.icu",
        "total_duration_seconds": reported if reported is not None else doc_duration,
        "workout_doc_duration_seconds": doc_duration,
        "fixed_steps_duration_seconds": calculated,
        "duration_discrepancy": len(set(durations)) > 1 if len(durations) >= 2 else None,
        "steps": _annotate_workout_steps(steps) if steps is not None else None,
        "structure_status": "available" if steps else "not_available",
        "workout_doc": doc,
    }


@tool
def schedule_running_workout(
    workout_uid: str,
    target_date: str,
    time_of_day: str = "00:00",
) -> dict:
    """Schedule one running library workout on Intervals.icu, preserving structured steps.
    Use an exact workout_uid returned by search_running_workouts, a target_date
    (YYYY-MM-DD), and optional time_of_day (HH:MM). Never generates a full plan.
    Only schedules a unique running match in INTERVALS_WORKOUT_FOLDER_ID.
    """
    try:
        scheduled_date = date.fromisoformat(target_date)
        scheduled_time = time.fromisoformat(time_of_day)
        folder_id = int(os.environ["INTERVALS_WORKOUT_FOLDER_ID"])
        if scheduled_time.tzinfo is not None:
            raise ValueError("time zone offsets are not supported")
    except (KeyError, ValueError):
        return {"error": "Provide a valid date, time (HH:MM), and INTERVALS_WORKOUT_FOLDER_ID."}
    client = IntervalsClient.from_env()
    if not client:
        return {"error": "Intervals.icu credentials not configured."}
    db = _get_db()
    try:
        rows = db.fetchall(
            f"""
            SELECT workout_uid, workout_name, workout_type, duration_minutes, intensity, purpose
            FROM {get_plan_schema()}.workout_library
            WHERE workout_uid = %s AND source_zip <> 'ntc-catalog'
            """,
            (workout_uid,),
        )
    finally:
        db.close()
    if not rows:
        return {"error": f"Running workout not found: {workout_uid}"}
    try:
        remote_workouts = [
            remote for remote in client.get_workouts()
            if remote.get("folder_id") == folder_id
        ]
        matches = _running_library_matches(rows[0][1], _running_library_index(remote_workouts))
        if len(matches) != 1:
            return {"error": "No unique running workout match in the configured folder; nothing scheduled."}
        remote = matches[0]
        event = {
            "start_date_local": f"{scheduled_date.isoformat()}T{scheduled_time.isoformat()}",
            "category": "WORKOUT", "type": remote["type"], "name": remote["name"],
            "description": normalize_description_repeats(remote.get("description") or ""),
            "external_id": f"running_{workout_uid}_{scheduled_date.isoformat()}",
        }
        if remote.get("moving_time") is not None:
            event["moving_time"] = remote["moving_time"]
        elif rows[0][3] is not None:
            event["moving_time"] = int(rows[0][3] * 60)
        if remote.get("distance") is not None:
            event["distance"] = remote["distance"]
        if remote.get("workout_doc"):
            event["workout_doc"] = normalize_workout_doc(remote["workout_doc"])
        client.create_events_bulk([event], upsert=True)
    except IntervalsAPIError as error:
        return {"error": f"Failed to schedule running workout: {error}"}
    return {
        "status": "scheduled", "workout_uid": workout_uid, "name": remote["name"],
        "date": scheduled_date.isoformat(), "time": scheduled_time.isoformat(),
        "intervals_workout_id": remote.get("id"),
    }


@tool
def list_blueprints() -> list:
    """List available training plan blueprints (source templates like Level 1, Level 2).
    Returns blueprint id, name, race distance, and number of weeks."""
    schema = get_plan_schema()
    db = _get_db()
    try:
        rows = db.fetchall(
            f"""
            SELECT id, blueprint_name, race_distance_km, total_weeks
            FROM {schema}.plan_blueprints
            ORDER BY id
            """
        )
        return [
            {"id": r[0], "name": r[1], "race_distance_km": r[2], "total_weeks": r[3]}
            for r in rows
        ]
    finally:
        db.close()


@tool
def generate_training_plan(
    blueprint_id: int,
    label: str,
    target_weekly_hours: Optional[float] = None,
    available_weeks: int = 18,
    current_ctl: float = 0.0,
    max_long_run_hours: float = 4.0,
    preferred_long_run_day: str = "Sun",
    max_sessions: Optional[int] = None,
    unavailable_days: Optional[list[str]] = None,
    race_distance_km: float = 50.0,
) -> dict:
    """Generate a personalized training plan based on a blueprint template.

    Args:
        blueprint_id: Which source blueprint to use (get from list_blueprints).
        label: Free-text label for this plan, e.g. "Eloy 2027 Ultra 50K".
        target_weekly_hours: Average training hours per week. Omit to use the
            blueprint's native average (L1≈5.7h, L2≈6.9h) which is recommended.
        available_weeks: Plan length in weeks (10–22, default 18).
        current_ctl: Athlete's current CTL/fitness; high values skip early base weeks.
        max_long_run_hours: Cap on longest single run in hours (default 4.0).
        preferred_long_run_day: Day for the long run (Mon/Tue/Wed/Thu/Fri/Sat/Sun).
        max_sessions: Max sessions per week (drops lowest-priority slots if set).
        unavailable_days: Days to skip entirely, e.g. ["Wed", "Fri"].
        race_distance_km: Target race distance (default 50).

    Returns plan instance id, week summaries, and validation results.
    """
    schema = get_plan_schema()
    db = _get_db()
    try:
        result = _engine_generate_plan(
            db=db,
            schema=schema,
            blueprint_id=blueprint_id,
            athlete_label=label,
            available_weeks=available_weeks,
            target_hours=target_weekly_hours,
            current_ctl=current_ctl,
            max_long_run_h=max_long_run_hours,
            preferred_long_run_day=preferred_long_run_day,
            max_sessions=max_sessions,
            unavailable_days=unavailable_days,
            race_distance_km=race_distance_km,
        )
        return result
    finally:
        db.close()


@tool
def list_plans(limit: int = 5) -> list:
    """List existing generated training plan instances (most recent first).
    Returns plan id, label, race distance, weeks, target hours, and creation date."""
    schema = get_plan_schema()
    db = _get_db()
    try:
        rows = db.fetchall(
            f"""
            SELECT id, athlete_label, race_distance_km,
                   available_weeks, target_weekly_hours, created_at
            FROM {schema}.plan_instances
            ORDER BY id DESC
            LIMIT %s
            """,
            (limit,),
        )
        return [
            {
                "id": r[0],
                "label": r[1],
                "race_distance_km": r[2],
                "available_weeks": r[3],
                "target_weekly_hours": float(r[4]) if r[4] else None,
                "created_at": str(r[5]),
            }
            for r in rows
        ]
    finally:
        db.close()


@tool
def get_plan_summary(instance_id: Optional[int] = None) -> dict:
    """Get a week-by-week summary of a generated plan.
    If instance_id is omitted, returns the most recent plan.
    Shows each week's phase, workouts, types, and durations."""
    schema = get_plan_schema()
    db = _get_db()
    try:
        # Get instance info
        if instance_id is None:
            inst_rows = db.fetchall(
                f"""
                SELECT id, athlete_label, race_distance_km,
                       available_weeks, target_weekly_hours, created_at
                FROM {schema}.plan_instances
                ORDER BY id DESC LIMIT 1
                """
            )
        else:
            inst_rows = db.fetchall(
                f"""
                SELECT id, athlete_label, race_distance_km,
                       available_weeks, target_weekly_hours, created_at
                FROM {schema}.plan_instances
                WHERE id = %s LIMIT 1
                """,
                (instance_id,),
            )

        if not inst_rows:
            return {"error": f"No plan instance found{f' with id={instance_id}' if instance_id else ''}"}

        inst = inst_rows[0]
        plan_id = inst[0]

        # Get week metadata
        weeks = db.fetchall(
            f"""
            SELECT week_number, phase_name, target_hours, is_recovery
            FROM {schema}.plan_instance_weeks
            WHERE plan_instance_id = %s
            ORDER BY week_number
            """,
            (plan_id,),
        )

        # Get workouts
        workouts = db.fetchall(
            f"""
            SELECT w.week_number, w.day_name, w.workout_uid, w.notes,
                   l.workout_name, l.workout_type, l.duration_minutes, l.intensity
            FROM {schema}.plan_instance_workouts w
            LEFT JOIN {schema}.workout_library l ON l.workout_uid = w.workout_uid
            WHERE w.plan_instance_id = %s
            ORDER BY w.week_number, w.day_name
            """,
            (plan_id,),
        )

        # Group workouts by week
        weeks_data = {}
        for wk in weeks:
            weeks_data[wk[0]] = {
                "week": wk[0],
                "phase": wk[1],
                "target_hours": float(wk[2]) if wk[2] else None,
                "is_recovery": wk[3],
                "workouts": [],
            }

        for wo in workouts:
            wk_num = wo[0]
            if wk_num not in weeks_data:
                weeks_data[wk_num] = {"week": wk_num, "workouts": []}
            weeks_data[wk_num]["workouts"].append({
                "day": wo[1],
                "name": wo[4],
                "type": wo[5],
                "duration_min": wo[6],
                "intensity": wo[7],
            })

        return {
            "plan_id": plan_id,
            "label": inst[1],
            "race_distance_km": inst[2],
            "available_weeks": inst[3],
            "target_weekly_hours": float(inst[4]) if inst[4] else None,
            "created_at": str(inst[5]),
            "weeks": list(weeks_data.values()),
        }
    finally:
        db.close()


@tool
def push_plan_to_intervals(
    instance_id: Optional[int] = None,
    start_date: Optional[str] = None,
    folder_id: Optional[int] = None,
) -> dict:
    """Push a generated plan to the Intervals.icu calendar as scheduled events.
    If instance_id is omitted, pushes the most recent plan.
    start_date (YYYY-MM-DD) sets when the plan begins; defaults to next Monday.
    folder_id restricts workout library matching to a specific Intervals.icu folder.

    Requires INTERVALS_API_KEY and INTERVALS_ATHLETE_ID in environment.
    """
    from datetime import date, timedelta

    athlete_id = os.getenv("INTERVALS_ATHLETE_ID")
    api_key = os.getenv("INTERVALS_API_KEY")
    if not api_key or not athlete_id:
        return {"error": "INTERVALS_API_KEY and INTERVALS_ATHLETE_ID must be set in .env"}

    if folder_id is None:
        env_folder = os.getenv("INTERVALS_WORKOUT_FOLDER_ID")
        if env_folder:
            folder_id = int(env_folder)

    client = IntervalsClient(athlete_id=athlete_id, api_key=api_key)

    schema = get_plan_schema()
    db = _get_db()
    try:
        # Resolve instance
        if instance_id is None:
            rows = db.fetchall(
                f"SELECT id FROM {schema}.plan_instances ORDER BY id DESC LIMIT 1"
            )
            if not rows:
                return {"error": "No plan instances found"}
            instance_id = rows[0][0]

        # Compute start date (default: next Monday)
        if start_date:
            plan_start = date.fromisoformat(start_date)
        else:
            today = date.today()
            days_until_monday = (7 - today.weekday()) % 7 or 7
            plan_start = today + timedelta(days=days_until_monday)

        # Fetch Intervals.icu workout library and build lookup
        remote_workouts = client.get_workouts()
        lookup = build_intervals_lookup(remote_workouts, folder_id=folder_id)

        # Build all events using shared logic
        notes_path = Path(__file__).parent / "plan_generator" / "data" / "weekly_notes.csv"
        result = build_plan_events(
            db=db,
            schema=schema,
            instance_id=instance_id,
            plan_start=plan_start,
            lookup=lookup,
            weekly_notes_csv_path=notes_path,
        )

        if result.get("error"):
            return {"error": result["error"]}

        events = result["events"]
        note_events = result["note_events"]
        matched = result["matched_count"]
        all_events = events + note_events

        # Push in batches of 50
        created = []
        batch_size = 50
        for i in range(0, len(all_events), batch_size):
            batch = all_events[i:i + batch_size]
            resp = client.create_events_bulk(batch)
            created.extend(resp if isinstance(resp, list) else [resp])

        return {
            "status": "ok",
            "plan_instance_id": instance_id,
            "start_date": plan_start.isoformat(),
            "events_created": len(created),
            "workout_events": len(events),
            "weekly_notes": len(note_events),
            "events_linked_to_library": matched,
            "weeks_covered": len(note_events),
        }
    finally:
        db.close()


@tool
def delete_plan(instance_id: Optional[int] = None) -> dict:
    """Delete a generated training plan and all its associated data.
    If instance_id is omitted, deletes the most recent plan.
    Also removes the corresponding events from Intervals.icu if they were pushed.

    Returns the deleted plan's id and label.
    """
    schema = get_plan_schema()
    db = _get_db()
    try:
        # Resolve instance
        if instance_id is None:
            rows = db.fetchall(
                f"SELECT id, athlete_label FROM {schema}.plan_instances ORDER BY id DESC LIMIT 1"
            )
        else:
            rows = db.fetchall(
                f"SELECT id, athlete_label FROM {schema}.plan_instances WHERE id = %s",
                (instance_id,),
            )

        if not rows:
            return {"error": f"No plan instance found{f' with id={instance_id}' if instance_id else ''}"}

        plan_id, label = rows[0]

        workout_count = db.fetchall(
            f"SELECT count(*) FROM {schema}.plan_instance_workouts WHERE plan_instance_id = %s",
            (plan_id,),
        )[0][0]

        # Delete from DB (cascade: workouts and weeks)
        db.execute(
            f"DELETE FROM {schema}.plan_instance_workouts WHERE plan_instance_id = %s",
            (plan_id,),
        )
        db.execute(
            f"DELETE FROM {schema}.plan_instance_weeks WHERE plan_instance_id = %s",
            (plan_id,),
        )
        db.execute(
            f"DELETE FROM {schema}.plan_instances WHERE id = %s",
            (plan_id,),
        )

        # Remove from Intervals.icu by querying actual events with matching prefix
        icu_deleted = 0
        athlete_id = os.getenv("INTERVALS_ATHLETE_ID")
        api_key = os.getenv("INTERVALS_API_KEY")
        if athlete_id and api_key:
            try:
                from datetime import date, timedelta
                client = IntervalsClient(athlete_id=athlete_id, api_key=api_key)
                today = date.today()
                events = client.get_events(
                    (today - timedelta(days=30)).isoformat(),
                    (today + timedelta(days=365)).isoformat(),
                )
                # Match both CLI (plan-{id}-) and tool (plan_{id}_) external_id formats
                prefixes = (f"plan-{plan_id}-", f"plan_{plan_id}_")
                ext_ids = [
                    e["external_id"] for e in events
                    if e.get("external_id", "").startswith(prefixes)
                ]
                if ext_ids:
                    client.delete_events_bulk(ext_ids)
                    icu_deleted = len(ext_ids)
            except IntervalsAPIError:
                pass  # Best-effort cleanup

        return {
            "status": "ok",
            "deleted_plan_id": plan_id,
            "label": label,
            "workouts_removed": workout_count,
            "intervals_events_removed": icu_deleted,
        }
    finally:
        db.close()


PLAN_TOOLS = [
    search_running_workouts,
    get_running_workout_details,
    schedule_running_workout,
    list_blueprints,
    generate_training_plan,
    list_plans,
    get_plan_summary,
    push_plan_to_intervals,
    delete_plan,
]
