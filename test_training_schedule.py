from copy import deepcopy
from datetime import date

import pytest

from training_schedule import (
    _update_event_by_id,
    apply_approved_schedule_proposal,
    create_schedule_proposal,
    format_proposal_preview,
)


TODAY = date(2027, 1, 1)
RANGE = ("2027-01-02", "2027-01-10")
USER_CONTEXT = {
    "availability": "Only 45 minutes on Wednesday",
    "goals": "Prepare for a spring trail race",
    "sport_preferences": "Running and strength",
}


def event(event_id, day, name, **changes):
    return {
        "id": event_id,
        "external_id": f"plan-{event_id}",
        "start_date_local": f"{day}T08:00:00",
        "category": "WORKOUT",
        "name": name,
        "type": "Run",
        "moving_time": 3600,
        "distance": 10000,
        **changes,
    }


class Memory:
    def __init__(self, *, complete=True, notes=None):
        self.activities = [{
            "activity_date": "2026-12-31", "activity_type": "Run", "rpe": 4, "feel": 4,
        }] if complete else []
        self.load = [{"week_start": "2026-12-28"}] if complete else []
        self.wellness = {"records": [{
            "date": "2027-01-01", "sleep_score": 80,
        }]} if complete else {"records": []}
        self.notes = [{"text": "Recovery feels normal."}] if notes is None else notes
        self.proposals = {}

    def get_activities_in_range(self, *_args):
        return self.activities

    def get_weekly_load_trend(self, *_args, **_kwargs):
        return self.load

    def query_wellness(self, *_args, **_kwargs):
        return self.wellness

    def get_injury_context(self, *_args, **_kwargs):
        return self.notes

    def create_schedule_proposal(self, proposal):
        self.proposals[proposal["proposal_id"]] = deepcopy(proposal)
        self.proposals[proposal["proposal_id"]]["status"] = "pending"

    def get_open_schedule_proposal(self, actor_id):
        return next(
            (
                {"status": item["status"]}
                for item in self.proposals.values()
                if item["actor_id"] == actor_id
                and item["status"] in {"pending", "applying", "partial_failure"}
            ),
            None,
        )

    def claim_schedule_proposal(self, proposal_id, actor_id):
        proposal = self.proposals.get(proposal_id)
        if proposal and proposal["actor_id"] == actor_id and proposal["status"] in {"pending", "partial_failure"}:
            proposal["status"] = "applying"
            return deepcopy(proposal)
        return None

    def get_schedule_proposal(self, proposal_id, actor_id):
        proposal = self.proposals.get(proposal_id)
        return deepcopy(proposal) if proposal and proposal["actor_id"] == actor_id else None

    def finish_schedule_proposal(self, proposal_id, actor_id, status, result):
        proposal = self.proposals[proposal_id]
        assert proposal["actor_id"] == actor_id
        proposal["status"] = status
        proposal["result"] = deepcopy(result)
        return True


class Calendar:
    def __init__(self, events):
        self.events = deepcopy(events)
        self.write_calls = 0
        self.fail_on_write_number = None

    def get_events(self, *, oldest, newest):
        return [
            deepcopy(item) for item in self.events
            if oldest <= item["start_date_local"][:10] <= newest
        ]

    def create_events_bulk(self, events, *, upsert=True):
        assert upsert is True
        self.write_calls += 1
        if self.write_calls == self.fail_on_write_number:
            raise RuntimeError("simulated network interruption")
        for index, proposed in enumerate(events):
            match = next(
                (item for item in self.events if item.get("external_id") == proposed["external_id"]),
                None,
            )
            if match:
                match.update(deepcopy(proposed))
            else:
                self.events.append({**deepcopy(proposed), "id": f"new-{self.write_calls}-{index}"})

    def update_event(self, event_id, proposed):
        self.write_calls += 1
        if self.write_calls == self.fail_on_write_number:
            raise RuntimeError("simulated network interruption")
        match = next((item for item in self.events if str(item["id"]) == str(event_id)), None)
        if match is None:
            raise RuntimeError("event not found")
        match.update(deepcopy(proposed))


def propose(memory, client, changes, **context):
    today = context.pop("today", TODAY)
    start_date = context.pop("start_date", RANGE[0])
    end_date = context.pop("end_date", RANGE[1])
    return create_schedule_proposal(
        memory=memory,
        client=client,
        actor_id=101,
        start_date=start_date,
        end_date=end_date,
        changes=changes,
        today=today,
        **{**USER_CONTEXT, **context},
    )


def update(event_id, name, **fields):
    return {
        "operation": "update",
        "change_type": "reprogram",
        "event_id": event_id,
        "event": {"start_date_local": "2027-01-06T08:00:00", "name": name, **fields},
        "rationale": "Move the session to the stated availability.",
    }


def test_preview_is_persisted_and_never_writes_calendar():
    original = event("1", "2027-01-05", "Easy run")
    memory, calendar = Memory(), Calendar([original])
    result = propose(memory, calendar, [update("1", "Easy run", moving_time=3600)])

    assert result["status"] == "pending_user_approval"
    assert calendar.write_calls == 0
    stored = memory.proposals[result["proposal_id"]]
    assert stored["context"] == USER_CONTEXT
    preview = format_proposal_preview(stored)
    assert "Antes: 2027-01-05T08:00:00" in preview
    assert "2027-01-06T08:00:00" in preview
    assert "Only 45 minutes on Wednesday" in preview


def test_an_actor_cannot_open_a_second_proposal_while_one_is_pending():
    memory, calendar = Memory(), Calendar([event("1", "2027-01-05", "Easy run")])
    propose(memory, calendar, [update("1", "Easy run")])

    with pytest.raises(ValueError, match="existing schedule proposal"):
        propose(memory, calendar, [update("1", "Easy run")])

    assert calendar.write_calls == 0


def test_incomplete_recovery_or_discomfort_blocks_increased_training():
    memory, calendar = Memory(complete=False), Calendar([])
    add = {
        "operation": "create",
        "change_type": "add",
        "event": {
            "start_date_local": "2027-01-06T08:00:00",
            "name": "Easy run",
            "type": "Run",
            "moving_time": 1800,
        },
        "rationale": "Add a short recovery run.",
    }
    with pytest.raises(ValueError, match="incomplete"):
        propose(memory, calendar, [add])
    with pytest.raises(ValueError, match="discomfort"):
        propose(
            Memory(notes=[{"text": "Dolor importante en la rodilla"}]),
            Calendar([]),
            [add],
        )
    assert calendar.write_calls == 0


def test_multiple_daily_sessions_are_not_guessed_and_exact_event_is_updated():
    first = event("1", "2027-01-05", "Morning run")
    second = event("2", "2027-01-05", "Strength", type="WeightTraining")
    memory, calendar = Memory(), Calendar([first, second])
    result = propose(memory, calendar, [update("1", "Morning run")])

    applied = apply_approved_schedule_proposal(
        memory=memory, client=calendar, proposal_id=result["proposal_id"],
        actor_id=101, today=TODAY,
    )
    assert applied["status"] == "applied"
    assert calendar.write_calls == 1
    assert calendar.events[0]["start_date_local"] == "2027-01-06T08:00:00"
    assert calendar.events[1] == second


def test_update_targets_exact_event_id_without_relying_on_external_id():
    original = event("1", "2027-01-05", "Easy run")
    original.pop("external_id")
    memory, calendar = Memory(), Calendar([original])
    result = propose(memory, calendar, [update("1", "Easy run")])

    applied = apply_approved_schedule_proposal(
        memory=memory, client=calendar, proposal_id=result["proposal_id"],
        actor_id=101, today=TODAY,
    )

    assert applied["status"] == "applied"
    assert calendar.events[0]["start_date_local"] == "2027-01-06T08:00:00"
    assert "external_id" not in calendar.events[0]


def test_pinned_client_fallback_uses_the_documented_event_id_put_route():
    class PutOnlyClient:
        athlete_id = "athlete-7"

        def __init__(self):
            self.request = None

        def _put(self, path, *, json):
            self.request = (path, json)

    client = PutOnlyClient()
    proposed = {"name": "Updated run"}
    _update_event_by_id(client, "event-42", proposed)

    assert client.request == (
        "/api/v1/athlete/athlete-7/events/event-42",
        proposed,
    )



def test_changed_calendar_rejects_stale_proposal_without_writing():
    original = event("1", "2027-01-05", "Easy run")
    memory, calendar = Memory(), Calendar([original])
    result = propose(memory, calendar, [update("1", "Easy run")])
    calendar.events[0]["name"] = "Changed outside the proposal"

    applied = apply_approved_schedule_proposal(
        memory=memory, client=calendar, proposal_id=result["proposal_id"],
        actor_id=101, today=TODAY,
    )
    assert applied["status"] == "conflict"
    assert calendar.write_calls == 0


def test_other_user_cannot_approve_and_duplicate_approval_is_idempotent():
    memory, calendar = Memory(), Calendar([])
    result = propose(memory, calendar, [{
        "operation": "create",
        "change_type": "add",
        "event": {
            "start_date_local": "2027-01-06T08:00:00",
            "name": "Easy run",
            "type": "Run",
            "moving_time": 1800,
        },
        "rationale": "Fit the stated availability.",
    }])

    denied = apply_approved_schedule_proposal(
        memory=memory, client=calendar, proposal_id=result["proposal_id"],
        actor_id=202, today=TODAY,
    )
    assert denied["status"] == "not_found"
    assert calendar.write_calls == 0

    first = apply_approved_schedule_proposal(
        memory=memory, client=calendar, proposal_id=result["proposal_id"],
        actor_id=101, today=TODAY,
    )
    retry = apply_approved_schedule_proposal(
        memory=memory, client=calendar, proposal_id=result["proposal_id"],
        actor_id=101, today=TODAY,
    )
    assert first == retry
    assert calendar.write_calls == 1


def test_partial_write_can_retry_the_same_approved_idempotent_changes():
    memory, calendar = Memory(), Calendar([])
    calendar.fail_on_write_number = 2
    creates = [
        {
            "operation": "create",
            "change_type": "add",
            "event": {
                "start_date_local": f"2027-01-0{day}T08:00:00",
                "name": f"Easy run {day}",
                "type": "Run",
                "moving_time": 1800,
            },
            "rationale": "Fit the stated availability.",
        }
        for day in (6, 7)
    ]
    proposal = propose(memory, calendar, creates)
    partial = apply_approved_schedule_proposal(
        memory=memory, client=calendar, proposal_id=proposal["proposal_id"],
        actor_id=101, today=TODAY,
    )
    assert partial["status"] == "partial_failure"
    assert calendar.write_calls == 2

    calendar.fail_on_write_number = None
    applied = apply_approved_schedule_proposal(
        memory=memory, client=calendar, proposal_id=proposal["proposal_id"],
        actor_id=101, today=TODAY,
    )
    assert applied["status"] == "applied"
    assert calendar.write_calls == 4
    assert len(calendar.events) == 2


def test_completed_workout_and_duplicate_create_are_rejected():
    existing = event("1", "2027-01-06", "Completed")
    completed = event("2", "2027-01-05", "Completed today")
    memory, calendar = Memory(), Calendar([existing, completed])
    with pytest.raises(ValueError, match="already scheduled"):
        propose(memory, calendar, [{
            "operation": "create",
            "change_type": "add",
            "event": {
                "start_date_local": "2027-01-06T08:00:00",
                "name": "Completed",
                "type": "Run",
                "moving_time": 1800,
            },
            "rationale": "Duplicate.",
        }], today=date(2027, 1, 5), start_date="2027-01-05")
    with pytest.raises(ValueError, match="completed"):
        propose(
            memory, calendar, [update("2", "Completed today")],
            start_date="2027-01-05", today=date(2027, 1, 5),
        )
    assert calendar.write_calls == 0
