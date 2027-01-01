from datetime import date, timedelta
from typing import Optional
from langchain_core.tools import tool
from dotenv import load_dotenv

from agent_memory import SupabaseAgentMemory
from activity_analysis import STREAM_TYPES, fetch_activity_data, is_valid_activity_id, summarize_activity
from intervals_icu_client import IntervalsClient, IntervalsAPIError
from workout_comparison import compare_steps
from goal_tracking import goal_conflicts, goal_progress, validate_goal_changes
from training_schedule import create_schedule_proposal, current_actor_id

load_dotenv(override=True)

memory = SupabaseAgentMemory()


@tool
def create_sports_goal(
    title: str, goal_type: str, priority: str = "secondary",
    target_date: Optional[str] = None, target_metrics: Optional[dict] = None,
    notes: Optional[str] = None,
) -> dict:
    """Create an explicitly requested sports goal. Date and plan are optional.

    priority is principal or secondary; target_metrics maps metric names to
    objects with numeric value and unit, e.g. {"distance": {"value": 42, "unit": "km"}}.
    Same case-insensitive title and date, including no date and closed goals, is a duplicate.
    """
    try:
        values = validate_goal_changes({
            "title": title, "goal_type": goal_type, "priority": priority,
            "target_date": target_date, "target_metrics": target_metrics if target_metrics is not None else {},
            "notes": notes,
        })
        return memory.create_sports_goal(values)
    except ValueError as error:
        return {"error": str(error)}


@tool
def edit_sports_goal(goal_id: int, changes: dict) -> dict:
    """Edit specified goal fields only. Use null to clear target_date or notes.

    Supported fields: title, goal_type, priority, target_date, target_metrics,
    notes. target_metrics replaces the existing metric object. Closing uses close_sports_goal.
    """
    try:
        values = validate_goal_changes(changes)
        return memory.update_sports_goal(goal_id, values) or {"error": "Goal not found."}
    except ValueError as error:
        return {"error": str(error)}


@tool
def close_sports_goal(goal_id: int) -> dict:
    """Close the requested goal without deleting its details or associations."""
    return memory.update_sports_goal(goal_id, {"status": "closed"}) or {"error": "Goal not found."}


@tool
def list_sports_goals(include_closed: bool = False) -> dict:
    """List goals and possible same-date conflicts; closed goals are optional."""
    goals = memory.list_sports_goals(include_closed)
    return {"goals": goals, "possible_conflicts": goal_conflicts(goals)}


@tool
def link_sports_goal(goal_id: int, kind: str, reference: str) -> dict:
    """Explicitly link an open goal to an existing local activity or generated plan.

    kind is activity or plan; reference is an activity ID or numeric plan ID.
    Repeated links are idempotent. No calendar or external account is modified.
    """
    if kind not in ("activity", "plan") or not isinstance(reference, str) or not reference.strip():
        return {"error": "Supply kind activity or plan and a reference ID."}
    reference = reference.strip()
    if kind == "plan":
        if not reference.isascii() or not reference.isdigit() or int(reference) < 1:
            return {"error": "Plan ID must be a positive integer."}
        reference = int(reference)
    if not memory.link_sports_goal(goal_id, kind, reference):
        return {"error": "Open goal or referenced local record not found."}
    return {"goal_id": goal_id, "kind": kind, "reference": reference, "linked": True}


@tool
def unlink_sports_goal(goal_id: int, kind: str, reference: str) -> dict:
    """Remove an explicitly requested activity or plan association, not the underlying record."""
    if kind not in ("activity", "plan") or not isinstance(reference, str) or not reference.strip():
        return {"error": "Supply kind activity or plan and a reference ID."}
    reference = reference.strip()
    if kind == "plan":
        if not reference.isascii() or not reference.isdigit() or int(reference) < 1:
            return {"error": "Plan ID must be a positive integer."}
        reference = int(reference)
    if not memory.unlink_sports_goal(goal_id, kind, reference):
        return {"error": "Goal association not found."}
    return {"goal_id": goal_id, "kind": kind, "reference": reference, "linked": False}


@tool
def get_sports_goal_progress(goal_id: int) -> dict:
    """Show explicitly linked observed activities, plans, gaps and limitations; no readiness estimate."""
    goal = memory.get_sports_goal(goal_id)
    if not goal:
        return {"error": "Goal not found."}
    return goal_progress(goal, memory.get_sports_goal_evidence(goal_id))


@tool
def get_latest_metrics() -> dict:
    """Get the most recent activity with current CTL/ATL/TSB fitness metrics."""
    result = memory.get_latest_metrics()
    return result or {"error": "No metrics found."}


@tool
def query_activities(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    activity_type: Optional[str] = None,
    sort_by: str = "date",
    limit: int = 10,
) -> list:
    """
    Query a list of activities. Params: start_date/end_date (YYYY-MM-DD),
    activity_type: Run | TrailRun | Ride | MountainBikeRide | Swim | Walk | Hike | WeightTraining | Yoga | StandUpPaddling | RockClimbing,
    sort_by (date/distance/duration/elevation/load), limit (default 10).
    USE THIS for 'top N' questions: e.g. '4 longest runs' → sort_by='distance', activity_type='Run', limit=4.
    IMPORTANT: always pass activity_type when the question is sport-specific.
    WeightTraining, Yoga and similar have null distance — always filter by activity_type to avoid mixing them in distance/duration queries.
    Returns synced activity details, including recording device, elapsed time (seconds),
    elevation loss (meters), average speed (m/s), maximum heart rate (bpm), and CTL/ATL/TSB.
    Compare speed within the same sport; trail and variable-terrain pace can mislead.
    """
    if start_date or end_date:
        start = start_date or "2000-01-01"
        end = end_date or "2099-12-31"
        return memory.get_activities_in_range(start, end, activity_type, min(limit, 100), sort_by)
    return memory.get_recent_activities(min(limit, 100), sort_by)


@tool
def query_wellness(
    start_date: str,
    end_date: str,
    metrics: Optional[list[str]] = None,
    group_by: str = "day",
) -> dict:
    """Query daily_wellness directly from Supabase, without LLM interpretation.
    start_date/end_date: inclusive YYYY-MM-DD dates. metrics: optional non-empty
    list of weight_kg, steps, resting_hr, sleep_seconds, sleep_score, avg_sleep_hr,
    sleep_quality, hrv (rMSSD in ms), spo2 (percent)
    (default: all). group_by: day (default), week (Monday start), or month.
    Returns original daily records, units, overall summary and grouped statistics:
    avg, min, max and days_with_data per metric, excluding nulls but retaining zeros.
    Empty metrics have null statistics and zero days; periods without rows are omitted.
    Weeks/months include only records within the requested range.
    Cross-reference training tools for load/recovery questions; no causality is inferred.
    """
    try:
        return memory.query_wellness(start_date, end_date, metrics, group_by)
    except ValueError as error:
        return {"error": str(error)}


@tool
def search_training_logs(query: str) -> list:
    """Search workout notes and injury logs for subjective information."""
    return memory.get_injury_context(query, threshold=0.2, limit=5)


@tool
def get_personal_bests(activity_type: Optional[str] = None) -> dict:
    """Lifetime SINGLE best values: max distance ever, longest duration ever, highest elevation ever, peak CTL ever.
    Returns ONE aggregate row — NOT a list of activities.
    Do NOT use this for 'top N' questions. Use query_activities with sort_by for those.
    """
    return memory.get_personal_bests(activity_type)


@tool
def get_volume_summary(group_by: str, start_date: str, end_date: str, activity_type: Optional[str] = None) -> list:
    """Aggregated volume by 'week' or 'month': total km, hours, elevation, avg CTL/ATL/TSB."""
    return memory.get_volume_summary(group_by, start_date, end_date, activity_type)


@tool
def get_ctl_trend(start_date: str, end_date: str) -> list:
    """Weekly CTL/ATL/TSB evolution over a date range. Use for fitness progression questions."""
    return memory.get_ctl_trend(start_date, end_date)


@tool
def get_sport_breakdown(start_date: str, end_date: str) -> list:
    """Total km, hours and activity count per sport type in a date range."""
    return memory.get_sport_breakdown(start_date, end_date)


@tool
def get_rest_days(start_date: str, end_date: str) -> dict:
    """Active vs rest days in a date range with activity percentage."""
    return memory.get_rest_days(start_date, end_date)


@tool
def compare_periods(start_a: str, end_a: str, start_b: str, end_b: str, activity_type: Optional[str] = None) -> dict:
    """Compare two training periods side by side: volume, CTL/ATL/TSB, RPE."""
    return memory.compare_periods(start_a, end_a, start_b, end_b, activity_type)


@tool
def compare_longitudinal_performance(start_a: str, end_a: str, start_b: str, end_b: str, activity_type: str) -> dict:
    """Compare candidate sessions in two non-overlapping date periods (YYYY-MM-DD).

    activity_type is Run, TrailRun, Ride or MountainBikeRide. Returns matched
    observations, exclusions and limitations; HR quality and workout type are
    unknown, so matches and speed/HR are not proof of fitness improvement.
    """
    try:
        return memory.compare_longitudinal_performance(start_a, end_a, start_b, end_b, activity_type)
    except ValueError as error:
        return {"error": str(error)}


@tool
def get_streak() -> dict:
    """Current training streak and longest historical streak in consecutive days."""
    return memory.get_streak()


@tool
def add_training_note(note: str, note_date: Optional[str] = None) -> dict:
    """
    Save a subjective training note (pain, feelings, sensations) for a workout.
    Saves without an embedding and posts as a comment on the Intervals.icu activity.
    Use for: 'sentí dolor en la rodilla', 'me sentí muy bien', 'tuve molestias', 'añade una nota'.
    note_date: YYYY-MM-DD (defaults to today).
    """
    return _add_training_note(note, note_date, generate_embedding=False)


@tool("add_training_note")
def add_training_note_without_embedding(note: str, note_date: Optional[str] = None) -> dict:
    """Save a subjective training note and post it as an Intervals.icu activity comment when available.
    The note is saved without an embedding and will not be searchable semantically until one is generated.
    note_date: YYYY-MM-DD (defaults to today).
    """
    return _add_training_note(note, note_date, generate_embedding=False)


def _add_training_note(note: str, note_date: Optional[str], *, generate_embedding: bool) -> dict:
    target_date = note_date or date.today().isoformat()

    local_result = memory.add_training_note(note, target_date, generate_embedding=generate_embedding)
    if local_result.get("status") != "saved":
        return local_result

    icu_result = {"intervals_icu_comment": False}
    client = IntervalsClient.from_env()

    if client:
        activities = memory.get_activity_ids_for_date(target_date)
        if activities:
            act_id = activities[0]["activity_id"]
            try:
                client.post_activity_message(act_id, note)
                icu_result = {"intervals_icu_comment": True, "activity": activities[0]["activity_name"],
                              "activity_id": act_id}
                if not memory.link_training_note(local_result["id"], act_id):
                    icu_result["local_reference_error"] = "Could not link the saved note to its activity."
            except IntervalsAPIError as e:
                icu_result = {"intervals_icu_comment": False, "intervals_icu_error": str(e)}

    return {**local_result, **icu_result}


@tool
def get_scheduled_workouts(start_date: Optional[str] = None, end_date: Optional[str] = None) -> list:
    """
    Fetch FUTURE or PLANNED workouts from Intervals.icu schedule.
    Use for: 'workout del día', 'qué tengo programado', 'plan de esta semana', 'próximos entrenamientos'.
    start_date/end_date: YYYY-MM-DD. Defaults to today when not provided.
    Returns planned workout name, type, date, planned distance, duration, and description.
    """
    client = IntervalsClient.from_env()
    if not client:
        return [{"error": "Missing INTERVALS_ATHLETE_ID or INTERVALS_API_KEY in environment."}]

    today = date.today().isoformat()
    oldest = start_date or today
    newest = end_date or today

    try:
        events = client.get_events(oldest=oldest, newest=newest)
    except IntervalsAPIError as e:
        return [{"error": f"Failed to fetch scheduled workouts: {e}"}]

    results = []
    for ev in events:
        category = ev.get("category", "")
        # Skip non-workout entries (notes, races without plan, etc.) but include all scheduled events
        results.append({
            "event_id": ev.get("id"),
            "date": (ev.get("start_date_local") or "")[:10],
            "name": ev.get("name"),
            "type": ev.get("type"),
            "category": category,
            "planned_distance_m": ev.get("distance"),
            "planned_duration_s": ev.get("moving_time"),
            "description": ev.get("description") or ev.get("athlete_comment"),
        })

    return results if results else [{"message": f"No workouts scheduled between {oldest} and {newest}."}]


@tool
def review_training_schedule(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    availability: Optional[str] = None,
    goals: Optional[str] = None,
    sport_preferences: Optional[str] = None,
) -> dict:
    """Gather read-only evidence for an adaptive training-plan review.

    Defaults to the next seven calendar days. Returns every planned session,
    recorded activities (including RPE and feel), weekly load trends, wellness
    records and relevant subjective notes without proposing or applying changes.
    Pass user-stated availability, goals and sport preferences as separate
    fields; these details are not stored. Review date ranges are limited to 14 days.
    """
    try:
        start = date.fromisoformat(start_date) if start_date else date.today()
        end = date.fromisoformat(end_date) if end_date else start + timedelta(days=6)
        if start.isoformat() != (start_date or start.isoformat()):
            raise ValueError
        if end.isoformat() != (end_date or end.isoformat()):
            raise ValueError
        if end < start or (end - start).days > 13:
            raise ValueError
    except ValueError:
        return {"error": "Use valid YYYY-MM-DD dates with end_date on or after start_date and a maximum 14-day range."}

    client = IntervalsClient.from_env()
    if not client:
        return {"error": "Missing INTERVALS_ATHLETE_ID or INTERVALS_API_KEY."}
    try:
        events = client.get_events(oldest=start.isoformat(), newest=end.isoformat())
    except IntervalsAPIError as error:
        return {"error": f"Failed to fetch planned workouts: {error}"}
    if not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
        return {"error": "Intervals.icu returned an invalid calendar response; no review was generated."}

    planned = [
        {
            "event_id": event.get("id"),
            "date": (event.get("start_date_local") or "")[:10],
            "name": event.get("name"),
            "type": event.get("type"),
            "category": event.get("category"),
            "planned_distance_m": event.get("distance"),
            "planned_duration_s": event.get("moving_time"),
            "description": event.get("description") or event.get("athlete_comment"),
            "external_id": event.get("external_id"),
        }
        for event in events
        if event.get("category") == "WORKOUT" or event.get("type")
    ]

    start_week = start - timedelta(days=start.weekday())
    wellness_start = start - timedelta(days=13)
    activities = memory.get_activities_in_range(
        start.isoformat(), end.isoformat(), None, 100, "date"
    )
    load_trend = memory.get_weekly_load_trend(start_week, end, lookback_weeks=6)
    wellness = memory.query_wellness(
        wellness_start.isoformat(),
        end.isoformat(),
        metrics=["sleep_seconds", "sleep_score", "sleep_quality", "hrv", "resting_hr"],
        group_by="day",
    )
    subjective_notes = memory.get_injury_context(
        "recent training sensations, effort, fatigue, recovery, pain or discomfort",
        threshold=0.2,
        limit=10,
    )

    actuals = [
        {
            "date": (activity.get("activity_date") or "")[:10],
            "name": activity.get("activity_name"),
            "type": activity.get("activity_type"),
            "duration_s": activity.get("moving_time_seconds"),
            "distance_m": activity.get("distance_meters"),
            "load": activity.get("icu_load"),
            "rpe": activity.get("rpe"),
            "feel": activity.get("feel"),
            "ctl": activity.get("fitness_ctl"),
            "atl": activity.get("fatigue_atl"),
            "tsb": activity.get("form_tsb"),
        }
        for activity in (activities or [])
    ]

    planned_by_day = {}
    actual_by_day = {}
    for item in planned:
        planned_by_day.setdefault(item["date"], []).append(item)
    for item in actuals:
        actual_by_day.setdefault(item["date"], []).append(item)
    days = sorted(set(planned_by_day) | set(actual_by_day))
    daily_alignment = []
    for day in days:
        day_planned = planned_by_day.get(day, [])
        day_actual = actual_by_day.get(day, [])
        candidate = (
            len(day_planned) == len(day_actual) == 1
            and (day_planned[0].get("type") or "").casefold()
            == (day_actual[0].get("type") or "").casefold()
        )
        daily_alignment.append({
            "date": day,
            "planned_count": len(day_planned),
            "actual_count": len(day_actual),
            "unique_same_type_match": candidate,
            "status": (
                "unique_candidate" if candidate else
                "ambiguous_multiple_sessions" if len(day_planned) > 1 or len(day_actual) > 1 else
                "different_or_missing_sport_match"
            ),
        })

    data_gaps = []
    if not planned:
        data_gaps.append("No planned workouts were returned for the requested dates.")
    if not actuals:
        data_gaps.append("No recorded activities were returned for the requested dates.")
    if actuals and not any(item.get("rpe") is not None for item in actuals):
        data_gaps.append("No recorded activity has an RPE value.")
    if actuals and not any(item.get("feel") is not None for item in actuals):
        data_gaps.append("No recorded activity has a subjective feel value.")
    if not wellness.get("records"):
        data_gaps.append("No wellness records were returned for the review window or its preceding baseline.")
    if not load_trend:
        data_gaps.append("No weekly load trend was returned.")
    if not subjective_notes:
        data_gaps.append("No relevant subjective notes were returned.")

    stated_context = {
        key: value.strip()[:500] if value and value.strip() else None
        for key, value in (
            ("availability", availability),
            ("goals", goals),
            ("sport_preferences", sport_preferences),
        )
    }
    return {
        "status": "read_only_review_context",
        "date_range": {"start": start.isoformat(), "end": end.isoformat()},
        "planned_workouts": planned,
        "recorded_activities": actuals,
        "daily_alignment": daily_alignment,
        "weekly_load_trend": load_trend,
        "wellness_date_range": {
            "start": wellness_start.isoformat(),
            "end": end.isoformat(),
        },
        "wellness": wellness,
        "subjective_notes": subjective_notes,
        "data_gaps": data_gaps,
        "athlete_context": stated_context,
        "missing_context": [
            key for key, value in stated_context.items() if not value
        ],
        "review_limits": [
            "A unique date-and-sport match is only a candidate; compare step details only through compare_planned_vs_actual.",
            "Multiple sessions on a date are left unmatched to avoid guessing.",
            "No schedule changes were made. Empty source results may mean missing data.",
            "Some activity and load accessors suppress database errors; empty history is not proof that no training occurred.",
        ],
    }


@tool
def propose_training_schedule(
    start_date: str,
    end_date: str,
    changes: list[dict],
    availability: str,
    goals: str,
    sport_preferences: str,
) -> dict:
    """Create an exact, read-only preview of future workout calendar changes.

    The user must have explicitly provided availability, goals and sport preferences.
    This tool never writes the calendar; only the authorized Telegram approval button
    can apply the complete proposal after live-state revalidation.
    """
    actor_id = current_actor_id()
    if actor_id is None:
        return {"error": "Schedule changes can only be proposed in an authorized private Telegram chat."}
    client = IntervalsClient.from_env()
    if not client:
        return {"error": "Missing INTERVALS_ATHLETE_ID or INTERVALS_API_KEY."}
    try:
        return create_schedule_proposal(
            memory=memory,
            client=client,
            actor_id=actor_id,
            start_date=start_date,
            end_date=end_date,
            changes=changes,
            availability=availability,
            goals=goals,
            sport_preferences=sport_preferences,
        )
    except (ValueError, RuntimeError, IntervalsAPIError) as error:
        return {"error": str(error)}


@tool
def delete_scheduled_workout(target_date: str, event_name: str) -> dict:
    """Delete one Intervals.icu calendar entry by its exact date and name.
    First list scheduled entries for that date and confirm the exact name with
    the user if it is unclear. Refuses to delete if the name matches zero or
    multiple entries. target_date must be YYYY-MM-DD.
    """
    client = IntervalsClient.from_env()
    if not client:
        return {"error": "Missing INTERVALS_ATHLETE_ID or INTERVALS_API_KEY."}

    try:
        events = client.get_events(oldest=target_date, newest=target_date)
    except IntervalsAPIError as e:
        return {"error": f"Failed to fetch calendar entries: {e}"}

    matches = [
        ev for ev in events
        if (ev.get("name") or "").strip().casefold() == event_name.strip().casefold()
    ]
    if not matches:
        return {"error": f"No calendar entry named '{event_name}' found on {target_date}."}
    if len(matches) > 1:
        return {
            "error": "Multiple entries have that name on this date; deletion was not performed.",
            "matches": [{"event_id": ev.get("id"), "name": ev.get("name"), "type": ev.get("type")} for ev in matches],
        }

    event = matches[0]
    if event.get("id") is None:
        return {"error": "The matching calendar entry has no event ID; deletion was not performed."}
    try:
        result = client.delete_event(event["id"])
    except IntervalsAPIError as e:
        return {"error": f"Failed to delete calendar entry: {e}"}
    return {
        "status": "deleted",
        "event_id": event["id"],
        "date": target_date,
        "name": event.get("name"),
        "result": result,
    }


def save_activity_rpe(activity_id: str, rpe: int, client=None) -> dict:
    """Save RPE to Intervals.icu and local storage for one exact activity ID."""
    if not 1 <= rpe <= 10:
        return {"error": "RPE must be between 1 and 10."}

    activity = memory.get_activity_by_id(activity_id)
    if not activity:
        return {"error": f"No activity found in local DB for ID {activity_id}. Run sync first."}

    client = client or IntervalsClient.from_env()
    if not client:
        return {"error": "Missing INTERVALS_ATHLETE_ID or INTERVALS_API_KEY."}

    try:
        client.update_activity(activity_id, {"icu_rpe": rpe})
        icu_ok = True
    except IntervalsAPIError as e:
        icu_ok = False
        icu_error = str(e)

    local_ok = memory.update_rpe_local(activity_id, rpe)
    result = {
        "activity": activity.get("activity_name"),
        "activity_id": activity_id,
        "rpe_saved": rpe,
        "intervals_icu_updated": icu_ok,
        "local_db_updated": local_ok,
    }
    if not icu_ok:
        result["intervals_icu_error"] = icu_error
    return result


def save_activity_note(activity_id: str, note: str, client=None) -> dict:
    """Save a note locally and post it to the exact Intervals.icu activity."""
    if not note.strip():
        return {"error": "Note cannot be empty."}

    local_ok = memory.save_activity_note(activity_id, note)
    if not local_ok:
        return {"error": f"Could not save note for activity {activity_id} locally."}

    client = client or IntervalsClient.from_env()
    if not client:
        return {"local_saved": True, "intervals_icu_updated": False}

    try:
        client.post_activity_message(activity_id, note)
        return {"local_saved": True, "intervals_icu_updated": True}
    except IntervalsAPIError as e:
        return {
            "local_saved": True,
            "intervals_icu_updated": False,
            "intervals_icu_error": str(e),
        }


@tool
def log_rpe(rpe: int, target_date: Optional[str] = None, activity_name: Optional[str] = None) -> dict:
    """
    Save RPE (Rate of Perceived Exertion, 1-10) for a workout directly to Intervals.icu AND local DB.
    Use for: 'el entrenamiento fue un 7 de esfuerzo', 'registra mi RPE', 'fue muy duro/fácil'.
    rpe: integer 1-10. target_date: YYYY-MM-DD (defaults to today).
    activity_name: optional hint to pick the right activity if multiple exist that day.
    Returns confirmation with activity name and updated RPE.
    """
    if not 1 <= rpe <= 10:
        return {"error": "RPE must be between 1 and 10."}

    client = IntervalsClient.from_env()
    if not client:
        return {"error": "Missing INTERVALS_ATHLETE_ID or INTERVALS_API_KEY."}

    target = target_date or date.today().isoformat()

    activities = memory.get_activity_ids_for_date(target)
    if not activities:
        return {"error": f"No activities found in local DB for {target}. Run sync first."}

    # Pick the best match if activity_name hint is provided
    act = activities[0]
    if activity_name and len(activities) > 1:
        hint = activity_name.lower()
        for a in activities:
            if hint in (a.get("activity_name") or "").lower():
                act = a
                break

    activity_id = act["activity_id"]
    name = act["activity_name"]

    result = save_activity_rpe(activity_id, rpe, client)
    result["date"] = target
    result["activity"] = name
    return result


@tool
def compare_planned_vs_actual(target_date: Optional[str] = None) -> dict:
    """
    Compare the PLANNED workout against the ACTUAL activity logged for a given date.
    Use for: 'cómo fue vs el plan', 'cumplí el entrenamiento', 'planned vs actual', 'hice lo que tocaba'.
    target_date: YYYY-MM-DD (defaults to today).
    Returns the existing summaries and, when a unique activity can be identified,
    a heuristic ordered step comparison with explicit uncertainty. Segment indices
    are zero-based. Zone time is reported only with sufficient stream coverage;
    no pass/fail compliance threshold is assumed.
    """
    target = target_date or date.today().isoformat()

    # --- Planned ---
    client = IntervalsClient.from_env()
    if not client:
        return {"error": "Missing INTERVALS_ATHLETE_ID or INTERVALS_API_KEY."}
    try:
        events = client.get_events(oldest=target, newest=target)
    except IntervalsAPIError as error:
        return {"error": f"Failed to fetch planned workouts: {error}"}
    planned_events = [ev for ev in events if ev.get("category") == "WORKOUT" or ev.get("type")]
    planned_list = [
        {
            "name": ev.get("name"),
            "type": ev.get("type"),
            "planned_distance_m": ev.get("distance"),
            "planned_duration_s": ev.get("moving_time"),
            "description": ev.get("description") or ev.get("athlete_comment"),
        }
        for ev in planned_events
    ]

    # --- Actual ---
    actual_list = memory.get_activities_in_range(target, target, None, 10, "date")
    actual_summary = [
        {
            "name": a.get("activity_name"),
            "type": a.get("activity_type"),
            "actual_distance_m": a.get("distance_meters"),
            "actual_duration_s": a.get("moving_time_seconds"),
            "elevation_m": a.get("elevation_gain_meters"),
            "rpe": a.get("rpe"),
            "load": a.get("icu_load"),
        }
        for a in (actual_list or [])
    ]

    if not planned_list and not actual_summary:
        return {"message": f"No planned or actual workouts found for {target}."}

    comparison = {"date": target, "planned": planned_list, "actual": actual_summary}
    if len(planned_list) != 1 or not actual_summary:
        comparison["step_comparison"] = {
            "status": "unavailable",
            "reason": "A single planned workout and a recorded activity are required.",
        }
        return comparison

    candidates = memory.get_activity_ids_for_date(target)
    plan_type = (planned_list[0].get("type") or "").casefold()
    if plan_type:
        candidates = [a for a in candidates if (a.get("activity_type") or "").casefold() == plan_type]
    if len(candidates) != 1:
        comparison["step_comparison"] = {
            "status": "ambiguous" if len(candidates) > 1 else "unavailable",
            "reason": "No unique recorded activity matches the planned workout type.",
            "candidate_activities": candidates,
        }
        return comparison

    candidate = candidates[0]
    summary_matches = [
        a for a in actual_summary
        if a["name"] == candidate.get("activity_name") and a["type"] == candidate.get("activity_type")
    ]
    if len(summary_matches) == 1:
        p = planned_list[0]
        a = summary_matches[0]
        pd_ = p.get("planned_distance_m")
        ad_ = a.get("actual_distance_m")
        pt_ = p.get("planned_duration_s")
        at_ = a.get("actual_duration_s")
        comparison["delta"] = {
            "distance_m": round(ad_ - pd_, 1) if pd_ and ad_ else None,
            "distance_pct": round((ad_ / pd_ - 1) * 100, 1) if pd_ and ad_ else None,
            "duration_s": round(at_ - pt_, 0) if pt_ and at_ else None,
            "duration_pct": round((at_ / pt_ - 1) * 100, 1) if pt_ and at_ else None,
        }
    activity_id = str(candidate.get("activity_id") or "")
    if not is_valid_activity_id(activity_id):
        comparison["step_comparison"] = {"status": "unavailable", "reason": "The selected activity has an invalid ID."}
        return comparison
    try:
        detail, streams, intervals = fetch_activity_data(client, activity_id, STREAM_TYPES + ["watts"])
    except IntervalsAPIError as error:
        comparison["step_comparison"] = {"status": "unavailable", "reason": f"Failed to fetch activity data: {error}"}
        return comparison
    comparison["step_comparison"] = compare_steps(planned_events[0].get("workout_doc"), intervals, streams, detail)
    comparison["step_comparison"]["activity_id"] = activity_id
    return comparison


@tool
def analyze_activity(
    target_date: Optional[str] = None,
    activity_name: Optional[str] = None,
    activity_id: Optional[str] = None,
) -> dict:
    """
    Detailed analysis of ONE recorded workout from its second-by-second watch data (HR, pace, cadence, altitude).
    Use for: 'analiza mi carrera de hoy', 'cómo fue el ritmo/pulso', 'deriva cardiaca', 'cómo fueron las series/intervalos',
    'parciales por km', 'zonas de pulso', 'cadencia', 'cómo subí las cuestas'.
    target_date: YYYY-MM-DD (defaults to today). activity_name: hint when several activities share a date.
    activity_id: exact Intervals.icu ID if known (overrides date/name).
    Returns overview, HR/pace zone distribution, first-vs-second-half drift and aerobic decoupling,
    per-km (or per-time) splits with HR/cadence/elevation, and auto-detected intervals.
    """
    client = IntervalsClient.from_env()
    if not client:
        return {"error": "Missing INTERVALS_ATHLETE_ID or INTERVALS_API_KEY."}

    others = []
    hint_note = None
    if not activity_id:
        target = target_date or date.today().isoformat()
        try:
            activities = client.get_activities(oldest=target, newest=target)
        except IntervalsAPIError as e:
            return {"error": f"Failed to fetch activities: {e}"}
        if not activities:
            return {"error": f"No recorded activities found on {target}."}
        hint = (activity_name or "").casefold()
        matches = [
            a for a in activities
            if hint and (hint in (a.get("name") or "").casefold() or hint == (a.get("type") or "").casefold())
        ]
        if hint and not matches:
            hint_note = f"No activity matched '{activity_name}'; analyzed the longest activity of the day instead."
        matches = matches or activities
        chosen = max(matches, key=lambda a: a.get("moving_time") or 0)
        activity_id = str(chosen.get("id"))
        others = [
            {"activity_id": a.get("id"), "name": a.get("name"), "type": a.get("type")}
            for a in activities if str(a.get("id")) != activity_id
        ]

    if not is_valid_activity_id(activity_id):
        return {"error": f"Invalid activity ID: {activity_id}"}
    try:
        detail, streams, intervals = fetch_activity_data(client, activity_id)
    except IntervalsAPIError as e:
        return {"error": f"Failed to fetch activity data: {e}"}

    analysis = summarize_activity(detail, streams, intervals)
    if others:
        analysis["other_activities_same_day"] = others
    if hint_note:
        analysis["note"] = " ".join(filter(None, [hint_note, analysis.get("note")]))
    return analysis


@tool
def create_sports_equipment(
    name: str, model: Optional[str] = None, usage_type: Optional[str] = None,
    intervals_gear_id: Optional[str] = None,
) -> dict:
    """Create one individual item or shoe pair. Only use an Intervals gear ID explicitly provided
    by the user or returned by a tool; never guess one. Model and intended use are optional."""
    try:
        return memory.create_equipment(name, model, usage_type, intervals_gear_id)
    except ValueError as error:
        return {"error": str(error)}


@tool
def update_sports_equipment(
    equipment_id: int, name: Optional[str] = None, model: Optional[str] = None,
    usage_type: Optional[str] = None, intervals_gear_id: Optional[str] = None,
) -> dict:
    """Update an identified item's name, model, usage type or known Intervals gear ID.
    Omitted fields are preserved. Never guess a gear ID."""
    try:
        return memory.update_equipment(equipment_id, name, model, usage_type, intervals_gear_id)
    except ValueError as error:
        return {"error": str(error)}


@tool
def set_sports_equipment_status(equipment_id: int, status: str) -> dict:
    """Set an identified equipment item to active or retired. Retirement preserves its history."""
    try:
        return memory.set_equipment_status(equipment_id, status)
    except ValueError as error:
        return {"error": str(error)}


@tool
def assign_sports_equipment(activity_id: str, equipment_id: int) -> dict:
    """Assign or correct one item for an identified activity. Only call after explicit user request.
    The manual assignment overrides the Intervals gear ID locally without changing it upstream."""
    try:
        return memory.assign_equipment(activity_id, equipment_id)
    except ValueError as error:
        return {"error": str(error)}


@tool
def clear_sports_equipment_assignment(activity_id: str) -> dict:
    """Mark the equipment for an identified activity as unknown on explicit user request.
    This locally overrides even an imported ID without deleting that upstream observation."""
    try:
        return memory.clear_equipment_assignment(activity_id)
    except ValueError as error:
        return {"error": str(error)}


@tool
def record_equipment_feedback(
    activity_id: str, discomfort: Optional[int] = None, location: Optional[str] = None,
    context: Optional[str] = None, terrain: Optional[str] = None,
    intensity: Optional[str] = None,
) -> dict:
    """Record user-provided feedback for an identified activity. Discomfort is 0-10: zero means
    explicitly no discomfort, null means unknown. Only supply fields the user stated; omitted
    fields preserve prior feedback. Existing activity notes are not modified."""
    try:
        return memory.save_equipment_feedback(activity_id, discomfort, location, context, terrain, intensity)
    except ValueError as error:
        return {"error": str(error)}


@tool
def compare_sports_equipment(equipment_ids: Optional[list[int]] = None) -> dict:
    """List equipment and compare assigned activities, mileage, time and user-reported feedback.
    Optional equipment IDs select items; omit for all. Includes activity notes and sample sizes.
    Associations are not diagnoses or proof of causation; unknown discomfort is not zero."""
    try:
        return memory.equipment_report(equipment_ids)
    except ValueError as error:
        return {"error": str(error)}


@tool
def get_medical_background() -> list:
    """Get the athlete's stored medical background (prior injuries, surgeries, chronic conditions).
    Use when the user asks about their injury history, medical conditions, or when providing injury advice."""
    entries = memory.get_medical_background()
    if not entries:
        return [{"message": "No medical background stored."}]
    return entries


ALL_TOOLS = [
    create_sports_goal,
    edit_sports_goal,
    close_sports_goal,
    list_sports_goals,
    link_sports_goal,
    unlink_sports_goal,
    get_sports_goal_progress,
    get_latest_metrics,
    query_activities,
    query_wellness,
    search_training_logs,
    get_personal_bests,
    get_volume_summary,
    get_ctl_trend,
    get_sport_breakdown,
    get_rest_days,
    compare_periods,
    compare_longitudinal_performance,
    get_streak,
    add_training_note,
    get_scheduled_workouts,
    review_training_schedule,
    propose_training_schedule,
    compare_planned_vs_actual,
    analyze_activity,
    log_rpe,
    create_sports_equipment,
    update_sports_equipment,
    set_sports_equipment_status,
    assign_sports_equipment,
    clear_sports_equipment_assignment,
    record_equipment_feedback,
    compare_sports_equipment,
    get_medical_background,
]
