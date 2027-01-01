"""Immutable adaptive schedule proposals with an explicit Telegram approval boundary."""

import hashlib
import json
import re
import uuid
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone


_ACTOR_ID = ContextVar("training_schedule_actor_id", default=None)
_CHANGE_TYPES = {"add", "move", "substitute", "reduce", "reprogram"}
_EVENT_FIELDS = {
    "start_date_local", "name", "type", "category", "distance", "moving_time",
    "description", "athlete_comment",
}
_PAIN_TERMS = re.compile(
    r"\b(pain|injur(?:y|ies)|hurt|sore|dolor|molestia|lesi[oó]n|inflamaci[oó]n)\b",
    re.IGNORECASE,
)


def set_actor_id(actor_id):
    return _ACTOR_ID.set(actor_id)


def restore_actor_id(previous):
    _ACTOR_ID.reset(previous)


def current_actor_id():
    return _ACTOR_ID.get()


def _date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        raise ValueError("Calendar events must have a valid YYYY-MM-DD local date.") from None


def _strict_date(value):
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("Proposal dates must use YYYY-MM-DD.") from None
    if parsed.isoformat() != value:
        raise ValueError("Proposal dates must use YYYY-MM-DD.")
    return parsed


def _event_id(event):
    return str(event.get("id")) if event.get("id") is not None else None


def _serialize(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _fingerprint(events):
    ordered = sorted(events, key=lambda event: (_event_id(event) or "", str(event.get("external_id") or "")))
    return hashlib.sha256(_serialize(ordered).encode("utf-8")).hexdigest()


def _decode(value):
    if isinstance(value, str):
        return json.loads(value)
    return value


def _field_matches(actual, expected):
    return all(actual.get(field) == value for field, value in expected.items())


def _validate_event_payload(event, *, creating):
    if not isinstance(event, dict) or not event.keys() <= _EVENT_FIELDS:
        raise ValueError("Each event may contain only supported calendar fields.")
    if event.get("category", "WORKOUT") != "WORKOUT":
        raise ValueError("Adaptive proposals may change workout events only.")
    if not isinstance(event.get("name"), str) or not event["name"].strip():
        raise ValueError("Each proposed workout needs a non-empty name.")
    if not isinstance(event.get("type"), str) or not event["type"].strip():
        raise ValueError("Each proposed workout needs a sport type.")
    if len(event["name"].strip()) > 120 or len(event["type"].strip()) > 40:
        raise ValueError("Workout names and sport types must fit the calendar preview.")
    for field in ("description", "athlete_comment"):
        if field in event and event[field] is not None and (
            not isinstance(event[field], str) or len(event[field]) > 1000
        ):
            raise ValueError("Workout descriptions and comments must be text up to 1000 characters.")
    if "start_date_local" not in event:
        raise ValueError("Each proposed workout needs a local start date.")
    target_day = _date(event["start_date_local"])
    if "moving_time" in event:
        duration = event["moving_time"]
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not 0 < duration <= 86400:
            raise ValueError("Workout duration must be between 1 second and 24 hours.")
    if "distance" in event:
        distance = event["distance"]
        if isinstance(distance, bool) or not isinstance(distance, (int, float)) or distance <= 0:
            raise ValueError("Workout distance must be positive.")
    normalized = dict(event)
    normalized["category"] = "WORKOUT"
    normalized["name"] = normalized["name"].strip()
    normalized["type"] = normalized["type"].strip()
    return normalized, target_day


def _activity_context(memory, today):
    start = (today - timedelta(days=27)).isoformat()
    end = today.isoformat()
    try:
        activities = memory.get_activities_in_range(start, end, None, 500, "date")
        load = memory.get_weekly_load_trend(today - timedelta(days=today.weekday()), today, lookback_weeks=6)
        wellness = memory.query_wellness(
            (today - timedelta(days=13)).isoformat(), today.isoformat(),
            metrics=["sleep_seconds", "sleep_score", "hrv", "resting_hr"], group_by="day",
        )
        notes = memory.get_injury_context(
            "recent training pain, injury, discomfort, soreness or recovery",
            threshold=0.2,
            limit=10,
        )
    except Exception as error:
        raise RuntimeError(f"Training history could not be verified: {error}") from error
    gaps = []
    if not activities:
        gaps.append("No recent recorded activities were returned.")
    elif not any(item.get("rpe") is not None for item in activities):
        gaps.append("No recent recorded activity has an RPE value.")
    if activities and not any(item.get("feel") is not None for item in activities):
        gaps.append("No recent recorded activity has a subjective feel value.")
    if not load:
        gaps.append("No weekly training-load history was returned.")
    wellness_records = wellness.get("records") if isinstance(wellness, dict) else []
    if not wellness_records:
        gaps.append("No recent wellness records were returned.")
    elif not any(
        record.get(field) is not None
        for record in wellness_records
        for field in ("sleep_seconds", "sleep_score", "hrv", "resting_hr")
    ):
        gaps.append("Recent wellness records contain no usable recovery measurements.")
    if not notes:
        gaps.append("No relevant subjective notes were returned.")
    pain_notes = [
        note for note in (notes or [])
        if _PAIN_TERMS.search(str(note.get("text") or ""))
    ]
    return {
        "recent_activity_count": len(activities or []),
        "load_weeks_available": len(load or []),
        "wellness_days_available": len(wellness_records or []),
        "subjective_notes_available": bool(notes),
        "data_gaps": gaps,
        "important_discomfort_reported": bool(pain_notes),
    }


def _is_volume_increase(before, after, creating):
    if creating:
        return True
    comparisons = []
    for field in ("moving_time", "distance"):
        old, new = before.get(field), after.get(field)
        if old is not None and new is not None:
            comparisons.append(new > old)
    return any(comparisons) if comparisons else True


def create_schedule_proposal(
    *,
    memory,
    client,
    actor_id,
    start_date,
    end_date,
    changes,
    availability,
    goals,
    sport_preferences,
    today=None,
    ttl_minutes=30,
):
    """Validate and persist exact future calendar edits without applying them."""
    if not isinstance(actor_id, int) or actor_id <= 0:
        raise ValueError("A verified Telegram user is required to propose schedule changes.")
    today = today or date.today()
    start, end = _strict_date(start_date), _strict_date(end_date)
    if end < start or (end - start).days > 13 or start < today:
        raise ValueError("Proposal dates must be future dates within a maximum 14-day range.")
    context = {
        "availability": availability,
        "goals": goals,
        "sport_preferences": sport_preferences,
    }
    for key, value in context.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Explicit user-stated {key.replace('_', ' ')} is required.")
        context[key] = value.strip()[:500]
    if not isinstance(changes, list) or not 1 <= len(changes) <= 10:
        raise ValueError("Propose between 1 and 10 exact workout changes.")
    if memory.get_open_schedule_proposal(actor_id):
        raise ValueError("Resolve or let the existing schedule proposal expire before creating another.")

    events = client.get_events(oldest=start.isoformat(), newest=end.isoformat())
    if not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
        raise RuntimeError("Intervals.icu returned an invalid calendar; no proposal was saved.")
    current_by_id = {_event_id(event): event for event in events if _event_id(event)}

    review_context = _activity_context(memory, today)
    proposal_id = str(uuid.uuid4())
    proposed_changes = []
    used_event_ids = set()
    new_event_keys = set()
    for index, change in enumerate(changes):
        if not isinstance(change, dict):
            raise ValueError("Each proposed change must be an object.")
        change_type = change.get("change_type")
        operation = change.get("operation")
        rationale = change.get("rationale")
        if change_type not in _CHANGE_TYPES or operation not in {"create", "update"}:
            raise ValueError("Each change needs a supported change_type and create/update operation.")
        if operation == "update" and change_type == "add":
            raise ValueError("An existing workout cannot use change_type='add'.")
        if not isinstance(rationale, str) or not rationale.strip():
            raise ValueError("Each proposed change needs a concise evidence-based rationale.")
        requested_event = change.get("event")
        if operation == "create":
            event, target_day = _validate_event_payload(requested_event, creating=True)
            if change_type != "add":
                raise ValueError("A new calendar event must use change_type='add'.")
            before = None
            event["external_id"] = f"training-coach-{proposal_id}-{index}"
            event_id = None
            volume_increase = True
        else:
            event_id = str(change.get("event_id", ""))
            before = current_by_id.get(event_id)
            if not before or before.get("category") != "WORKOUT":
                raise ValueError("An update must target one existing WORKOUT event by exact event ID.")
            if event_id in used_event_ids:
                raise ValueError("A calendar event may be changed only once per proposal.")
            used_event_ids.add(event_id)
            old_day = _date(before.get("start_date_local"))
            if old_day <= today:
                raise ValueError("Today's and completed workout sessions cannot be changed.")
            if any(before.get(flag) is True for flag in ("completed", "is_completed", "done")):
                raise ValueError("Completed workout sessions cannot be changed.")
            if not isinstance(requested_event, dict) or not requested_event:
                raise ValueError("An update must include the exact replacement event fields.")
            if not requested_event.keys() <= _EVENT_FIELDS:
                raise ValueError("Each event may contain only supported calendar fields.")
            current_values = {
                field: value for field, value in before.items() if field in _EVENT_FIELDS
            }
            event, target_day = _validate_event_payload(
                {**current_values, **requested_event}, creating=False,
            )
            if before.get("external_id") is not None:
                event["external_id"] = before["external_id"]
            original_date = str(before.get("start_date_local") or "")
            if change_type == "move" and event["start_date_local"] == original_date:
                raise ValueError("A move must change the scheduled local date or time.")
            if change_type == "reduce":
                reduced = any(
                    before.get(field) is not None and event.get(field) is not None
                    and event[field] < before[field]
                    for field in ("moving_time", "distance")
                )
                if not reduced:
                    raise ValueError("A reduce action must lower duration or distance.")
            if change_type == "substitute" and (
                event["name"] == before.get("name") and event["type"] == before.get("type")
            ):
                raise ValueError("A substitute action must change the workout name or sport.")
            volume_increase = _is_volume_increase(before, event, False)
        if target_day <= today or not start <= target_day <= end:
            raise ValueError("Proposed workout dates must remain in the requested future date range.")
        event_key = (target_day.isoformat(), event["type"].casefold(), event["name"].casefold())
        if event_key in new_event_keys:
            raise ValueError("The proposal contains duplicate same-day workouts.")
        new_event_keys.add(event_key)
        for current in events:
            if _event_id(current) == event_id or current.get("category") != "WORKOUT":
                continue
            if (
                str(current.get("start_date_local", ""))[:10] == target_day.isoformat()
                and str(current.get("type") or "").casefold() == event["type"].casefold()
                and str(current.get("name") or "").strip().casefold() == event["name"].casefold()
            ):
                raise ValueError("An identical workout is already scheduled on the proposed date.")
        if volume_increase and review_context["data_gaps"]:
            raise ValueError(
                "Cannot propose increased training with incomplete recent activity, load, recovery or note data."
            )
        if volume_increase and review_context["important_discomfort_reported"]:
            raise ValueError("Increased training is blocked while recent discomfort or injury is reported.")
        proposed_changes.append({
            "operation": operation,
            "change_type": change_type,
            "event_id": event_id,
            "before_event": before,
            "event": event,
            "rationale": rationale.strip()[:500],
            "volume_increase": volume_increase,
        })
    record = {
        "proposal_id": proposal_id,
        "actor_id": actor_id,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "snapshot_hash": _fingerprint(events),
        "snapshot_events": events,
        "changes": proposed_changes,
        "context": context,
        "review_context": review_context,
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)).isoformat(),
    }
    memory.create_schedule_proposal(record)
    return {
        "status": "pending_user_approval",
        "proposal_id": proposal_id,
        "expires_in_minutes": ttl_minutes,
        "changes": [
            {
                "operation": item["operation"],
                "change_type": item["change_type"],
                "event_id": item["event_id"],
                "previous": (
                    {
                        key: item["before_event"].get(key)
                        for key in ("start_date_local", "name", "type", "moving_time", "distance")
                    }
                    if item["before_event"] else None
                ),
                "date": item["event"]["start_date_local"],
                "name": item["event"]["name"],
                "type": item["event"]["type"],
                "moving_time": item["event"].get("moving_time"),
                "distance": item["event"].get("distance"),
                "description": item["event"].get("description"),
                "athlete_comment": item["event"].get("athlete_comment"),
                "rationale": item["rationale"],
            }
            for item in proposed_changes
        ],
        "preserved_user_context": context,
        "data_gaps": review_context["data_gaps"],
    }


def _matches_expected_event(actual, proposed):
    return bool(actual) and _field_matches(actual, proposed)


def _update_event_by_id(client, event_id, event):
    """Use the official event-ID update endpoint missing from the pinned client wrapper."""
    update = getattr(client, "update_event", None)
    if callable(update):
        return update(event_id, event)
    athlete_id = getattr(client, "athlete_id", None)
    put = getattr(client, "_put", None)
    if not athlete_id or not callable(put):
        raise RuntimeError("The Intervals client cannot update an event by its exact ID.")
    return put(
        f"/api/v1/athlete/{athlete_id}/events/{event_id}",
        json=event,
    )


def _snapshot_is_compatible(proposal, current_events):
    changes = _decode(proposal["changes"])
    baseline_events = _decode(proposal["snapshot_events"])
    changed_ids = {
        str(item["event_id"])
        for item in changes if item["operation"] == "update"
    }
    created_external_ids = {
        item["event"]["external_id"]
        for item in changes if item["operation"] == "create"
    }
    baseline_by_id = {
        _event_id(event): event for event in baseline_events if _event_id(event)
    }
    current_by_id = {
        _event_id(event): event for event in current_events if _event_id(event)
    }
    current_by_external_id = {
        event.get("external_id"): event
        for event in current_events if event.get("external_id")
    }

    for event_id, baseline in baseline_by_id.items():
        current = current_by_id.get(event_id)
        if event_id in changed_ids:
            item = next(change for change in changes if str(change["event_id"]) == event_id)
            if current != item["before_event"] and not _matches_expected_event(current, item["event"]):
                return False
        elif current != baseline:
            return False
    for event in current_events:
        event_id = _event_id(event)
        external_id = event.get("external_id")
        if event_id in baseline_by_id:
            continue
        if external_id in created_external_ids:
            item = next(
                change for change in changes
                if change["operation"] == "create" and change["event"]["external_id"] == external_id
            )
            if not _matches_expected_event(event, item["event"]):
                return False
        else:
            return False
    return True


def apply_approved_schedule_proposal(*, memory, client, proposal_id, actor_id, today=None):
    """Apply one callback-approved proposal after revalidating its exact snapshot."""
    if not isinstance(actor_id, int) or actor_id <= 0:
        return {"status": "rejected", "error": "Verified Telegram identity is required."}
    proposal = memory.claim_schedule_proposal(proposal_id, actor_id)
    if not proposal:
        proposal = memory.get_schedule_proposal(proposal_id, actor_id)
        if proposal and proposal.get("status") == "applied":
            return _decode(proposal.get("result"))
        return {
            "status": proposal.get("status") if proposal else "not_found",
            "error": "This proposal is expired, already being applied, or unavailable.",
        }
    start, end = _date(proposal["start_date"]), _date(proposal["end_date"])
    today = today or date.today()
    changes = _decode(proposal["changes"])

    def finish(status, result):
        if not memory.finish_schedule_proposal(proposal_id, actor_id, status, result):
            raise RuntimeError("Could not persist the schedule proposal outcome.")
        return result

    if any(_date(change["event"]["start_date_local"]) <= today for change in changes):
        return finish("conflict", {
            "status": "conflict",
            "error": "The proposal includes a workout date that has passed; no changes were applied.",
        })
    try:
        current_events = client.get_events(oldest=start.isoformat(), newest=end.isoformat())
    except Exception as error:
        return finish("partial_failure", {
            "status": "partial_failure",
            "error": f"Could not revalidate the calendar before writing: {error}",
        })
    if not isinstance(current_events, list) or any(not isinstance(event, dict) for event in current_events):
        return finish("conflict", {
            "status": "conflict",
            "error": "Intervals.icu returned an invalid calendar; no changes were applied.",
        })
    if not _snapshot_is_compatible(proposal, current_events):
        return finish("conflict", {
            "status": "conflict",
            "error": "The calendar changed after preview; no changes were applied. Review it again.",
        })
    current_by_id = {_event_id(event): event for event in current_events if _event_id(event)}
    for change in changes:
        if change["operation"] != "update":
            continue
        current = current_by_id.get(str(change["event_id"]))
        if (
            not current
            or _date(current.get("start_date_local")) <= today
            or any(current.get(flag) is True for flag in ("completed", "is_completed", "done"))
        ):
            return finish("conflict", {
                "status": "conflict",
                "error": "A target workout is now completed or no longer in the future; no changes were applied.",
            })

    write_error = None
    for change in changes:
        try:
            if change["operation"] == "update":
                _update_event_by_id(client, change["event_id"], change["event"])
            else:
                client.create_events_bulk([change["event"]], upsert=True)
        except Exception as error:
            write_error = str(error)
            break

    try:
        verified_events = client.get_events(oldest=start.isoformat(), newest=end.isoformat())
    except Exception as error:
        return finish("partial_failure", {
            "status": "partial_failure",
            "error": f"Calendar writes may have partially succeeded; verification failed: {error}",
            "write_error": write_error,
        })
    def find_written_event(change):
        if change["operation"] == "update":
            event_id = str(change["event_id"])
            return next(
                (event for event in verified_events if _event_id(event) == event_id),
                None,
            )
        external_id = change["event"]["external_id"]
        return next(
            (event for event in verified_events if event.get("external_id") == external_id),
            None,
        )

    verified = isinstance(verified_events, list) and all(
        _matches_expected_event(find_written_event(change), change["event"])
        for change in changes
    )
    if not verified:
        return finish("partial_failure", {
            "status": "partial_failure",
            "error": "Some approved events could not be verified in Intervals.icu.",
            "write_error": write_error,
        })
    return finish("applied", {
        "status": "applied",
        "proposal_id": proposal_id,
        "verified_changes": len(changes),
        "retry_safe": True,
    })


def format_proposal_preview(proposal):
    """Render stored proposal facts for the Telegram approval card."""
    changes = _decode(proposal["changes"])
    context = _decode(proposal["context"])
    lines = ["Vista previa exacta de cambios al calendario:"]
    for index, change in enumerate(changes, start=1):
        event = change["event"]
        before = change.get("before_event")
        lines.append(
            f"{index}. {change['change_type'].capitalize()}: "
            f"{event['start_date_local']} · {event['type']} · {event['name']}"
        )
        if before:
            lines.append(
                f"   Antes: {before.get('start_date_local')} · {before.get('type')} · {before.get('name')}"
            )
            if before.get("moving_time") is not None:
                lines.append(f"   Duración anterior: {before['moving_time']} s")
            if before.get("distance") is not None:
                lines.append(f"   Distancia anterior: {before['distance']} m")
        if event.get("moving_time") is not None:
            lines.append(f"   Duración: {event['moving_time']} s")
        if event.get("distance") is not None:
            lines.append(f"   Distancia: {event['distance']} m")
        if event.get("description") is not None:
            lines.append(f"   Descripción: {event['description']}")
        if event.get("athlete_comment") is not None:
            lines.append(f"   Comentario: {event['athlete_comment']}")
        lines.append(f"   Motivo: {change['rationale']}")
    lines.extend([
        f"Disponibilidad indicada: {context['availability']}",
        f"Objetivos indicados: {context['goals']}",
        f"Preferencias deportivas: {context['sport_preferences']}",
        "No se han cambiado objetivos ni sesiones completadas.",
        "Pulsa el botón para aprobar exactamente todos los cambios anteriores.",
    ])
    expires_at = proposal.get("expires_at")
    if expires_at:
        lines.insert(1, f"Válida hasta: {expires_at} (UTC)")
    return "\n".join(lines)
