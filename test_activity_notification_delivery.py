import asyncio
import hashlib
import importlib.util
import sys
import types
from pathlib import Path

import pytest

import activity_notifications


@pytest.fixture
def webhook(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "dotenv",
        types.SimpleNamespace(load_dotenv=lambda **kwargs: None),
    )
    spec = importlib.util.spec_from_file_location(
        "intervals_webhook_delivery_test",
        Path(__file__).with_name("intervals_webhook.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeLedger:
    def __init__(self):
        self.events = {}
        self.activities = {}
        self.retry_delays = []

    def enqueue(self, activity_id):
        if activity_id in self.events:
            return False
        self.events[activity_id] = {
            "status": "queued",
            "attempts": 0,
            "transitions": ["queued"],
        }
        return True

    def claim_next_activity_event(self):
        for activity_id, event in self.events.items():
            if event["status"] in ("queued", "failed") and event["attempts"] < 8:
                event["status"] = "processing"
                event["attempts"] += 1
                event["transitions"].append("processing")
                return {"activity_id": activity_id, "attempts": event["attempts"]}
        return None

    def get_activity_by_id(self, activity_id):
        return self.activities.get(activity_id)

    def complete_activity_event(
        self,
        activity_id,
        status,
        summary=None,
        chat_id=None,
        message_id=None,
    ):
        event = self.events[activity_id]
        if event["status"] != "processing":
            return False
        event.update(
            status=status,
            summary=summary,
            chat_id=chat_id,
            message_id=message_id,
        )
        event["transitions"].append(status)
        return True

    def retry_activity_event(self, activity_id, error, delay_seconds):
        event = self.events[activity_id]
        if event["status"] != "processing":
            return False
        event["status"] = "queued" if event["attempts"] < 8 else "failed"
        event["error"] = error
        event["transitions"].append(event["status"])
        self.retry_delays.append(delay_seconds)
        return True

    def get_activities_without_events(self, days_back):
        return []


class FakeBot:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    async def send_message(self, **kwargs):
        if self.fail:
            raise RuntimeError("synthetic Telegram failure")
        self.sent.append(kwargs)
        return types.SimpleNamespace(message_id=73)


class FakeCursor:
    def __init__(self, ledger):
        self.ledger = ledger
        self.result = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, query, params):
        if "SELECT EXISTS" in query:
            self.result = (self.ledger.activities.get(params[0], {}).get("is_deleted", False),)
            return
        assert "ON CONFLICT (activity_id) DO NOTHING" in query
        deleted = self.ledger.activities.get(params[0], {}).get("is_deleted", False)
        self.result = (params[0],) if not deleted and self.ledger.enqueue(params[0]) else None

    def fetchone(self):
        return self.result


class FakeConnection:
    def __init__(self, ledger):
        self.ledger = ledger

    def cursor(self):
        return FakeCursor(self.ledger)

    def commit(self):
        return None

    def rollback(self):
        return None

    def close(self):
        return None


def _install_test_database(webhook, monkeypatch, ledger):
    monkeypatch.delenv("SUPABASE_POOLER_DB_URI", raising=False)
    monkeypatch.setenv("SUPABASE_DB_URI", "postgresql://test.invalid/isolated")
    monkeypatch.setattr(
        webhook.psycopg2,
        "connect",
        lambda *args, **kwargs: FakeConnection(ledger),
    )


def test_webhook_deduplicates_synthetic_events_before_delivery(
    webhook, monkeypatch
):
    ledger = FakeLedger()
    _install_test_database(webhook, monkeypatch, ledger)
    monkeypatch.setattr(webhook, "INTERVALS_WEBHOOK_SECRET", "synthetic-secret")
    monkeypatch.setenv("INTERVALS_WEBHOOK_ATHLETE_ID", "synthetic-athlete")
    payload = webhook.IntervalsWebhookPayload(
        secret="synthetic-secret",
        events=[
            {
                "athlete_id": "synthetic-athlete",
                "type": "ACTIVITY_ANALYZED",
                "activity": {"id": "synthetic-activity-001"},
            },
            {
                "athlete_id": "synthetic-athlete",
                "type": "ACTIVITY_ANALYZED",
                "activity": {"id": "synthetic-activity-001"},
            },
            {
                "athlete_id": "other-athlete",
                "type": "ACTIVITY_ANALYZED",
                "activity": {"id": "synthetic-activity-002"},
            },
            {
                "athlete_id": "synthetic-athlete",
                "type": "ACTIVITY_DELETED",
                "activity": {"id": "synthetic-activity-003"},
            },
        ],
    )

    first = webhook.receive_activity_webhook(payload)
    duplicate = webhook.receive_activity_webhook(payload)

    assert (first.queued, first.duplicates, first.ignored) == (1, 1, 2)
    assert (duplicate.queued, duplicate.duplicates, duplicate.ignored) == (0, 2, 2)
    assert list(ledger.events) == ["synthetic-activity-001"]


def test_webhook_counts_deleted_activity_as_ignored(webhook, monkeypatch):
    ledger = FakeLedger()
    ledger.activities["deleted"] = {"is_deleted": True}
    _install_test_database(webhook, monkeypatch, ledger)
    monkeypatch.setattr(webhook, "INTERVALS_WEBHOOK_SECRET", "synthetic-secret")
    monkeypatch.setenv("INTERVALS_WEBHOOK_ATHLETE_ID", "synthetic-athlete")
    payload = webhook.IntervalsWebhookPayload(
        secret="synthetic-secret",
        events=[
            {
                "athlete_id": "synthetic-athlete",
                "type": "ACTIVITY_ANALYZED",
                "activity": {"id": activity_id},
            }
            for activity_id in ("deleted", "new", "new")
        ],
    )

    response = webhook.receive_activity_webhook(payload)
    assert (response.queued, response.duplicates, response.ignored) == (1, 1, 1)
    assert list(ledger.events) == ["new"]


def test_synthetic_webhook_event_is_delivered_once_to_fake_channels(
    webhook, monkeypatch
):
    ledger = FakeLedger()
    ledger.activities["synthetic-activity-001"] = {
        "activity_name": "Synthetic run",
        "activity_type": "Run",
        "activity_date": "2026-01-01T10:00:00",
        "moving_time_seconds": 1800,
        "distance_meters": 5000,
    }
    _install_test_database(webhook, monkeypatch, ledger)
    monkeypatch.setattr(webhook, "INTERVALS_WEBHOOK_SECRET", "synthetic-secret")
    monkeypatch.setenv("INTERVALS_WEBHOOK_ATHLETE_ID", "synthetic-athlete")
    email_calls = []
    monkeypatch.setattr(
        activity_notifications,
        "send_activity_email",
        lambda **kwargs: asyncio.sleep(0, result=email_calls.append(kwargs)),
    )
    bot = FakeBot()
    worker = activity_notifications.ActivityNotificationWorker(
        ledger,
        bot=bot,
        chat_id=987654321,
        email_config={
            "api_key": "not-a-real-key",
            "sender": "coach@example.invalid",
            "recipient": "test@example.invalid",
        },
    )
    payload = webhook.IntervalsWebhookPayload(
        secret="synthetic-secret",
        events=[
            {
                "athlete_id": "synthetic-athlete",
                "type": "ACTIVITY_ANALYZED",
                "activity": {"id": "synthetic-activity-001"},
            }
        ],
    )

    assert webhook.receive_activity_webhook(payload).queued == 1
    assert asyncio.run(worker.process_one()) is True
    assert asyncio.run(worker.process_one()) is False
    assert webhook.receive_activity_webhook(payload).duplicates == 1

    event = ledger.events["synthetic-activity-001"]
    assert event["status"] == "awaiting_feedback"
    assert event["attempts"] == 1
    assert event["chat_id"] == 987654321
    assert event["message_id"] == 73
    assert event["transitions"] == [
        "queued",
        "processing",
        "awaiting_feedback",
    ]
    assert len(email_calls) == 1
    assert email_calls[0]["recipient"] == "test@example.invalid"
    assert len(bot.sent) == 1
    assert bot.sent[0]["chat_id"] == 987654321


def test_short_synthetic_activity_completes_without_notifications():
    ledger = FakeLedger()
    ledger.enqueue("synthetic-activity-short")
    ledger.activities["synthetic-activity-short"] = {
        "activity_name": "Synthetic short session",
        "moving_time_seconds": 120,
    }
    bot = FakeBot()
    worker = activity_notifications.ActivityNotificationWorker(
        ledger, bot=bot, chat_id=987654321
    )

    assert asyncio.run(worker.process_one()) is True

    event = ledger.events["synthetic-activity-short"]
    assert event["status"] == "done"
    assert event["transitions"] == ["queued", "processing", "done"]
    assert bot.sent == []


@pytest.mark.parametrize(
    ("attempts_before_claim", "expected_status", "expected_delay"),
    [(0, "queued", 60), (7, "failed", 3600)],
)
def test_worker_retries_with_capped_backoff_and_exhausts_after_eight_claims(
    attempts_before_claim, expected_status, expected_delay
):
    ledger = FakeLedger()
    ledger.activities["synthetic-activity-001"] = {
        "activity_name": "Synthetic run",
        "moving_time_seconds": 1800,
    }
    ledger.enqueue("synthetic-activity-001")
    ledger.events["synthetic-activity-001"]["attempts"] = attempts_before_claim
    bot = FakeBot(fail=True)
    worker = activity_notifications.ActivityNotificationWorker(
        ledger, bot=bot, chat_id=987654321
    )

    assert asyncio.run(worker.process_one()) is True

    event = ledger.events["synthetic-activity-001"]
    assert event["status"] == expected_status
    assert event["attempts"] == attempts_before_claim + 1
    assert event["transitions"][-1] == expected_status
    assert ledger.retry_delays == [expected_delay]
    if expected_status == "failed":
        assert asyncio.run(worker.process_one()) is False


def test_email_delivery_uses_stable_resend_idempotency_key(monkeypatch):
    requests = []

    class FakeResponse:
        is_error = False

        @staticmethod
        def json():
            return {"id": "synthetic-provider-id"}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            requests.append((url, kwargs))
            return FakeResponse()

    monkeypatch.setattr(
        activity_notifications.httpx, "AsyncClient", lambda **kwargs: FakeClient()
    )

    async def send_twice():
        for _ in range(2):
            await activity_notifications.send_activity_email(
                api_key="not-a-real-key",
                sender="coach@example.invalid",
                recipient="test@example.invalid",
                activity_id="synthetic-activity-001",
                summary="Synthetic activity only",
            )

    asyncio.run(send_twice())

    expected_key = (
        "training-coach-activity-"
        + hashlib.sha256(b"synthetic-activity-001").hexdigest()
    )
    assert len(requests) == 2
    assert all(url == "https://api.resend.com/emails" for url, _ in requests)
    assert all(
        request["headers"]["Idempotency-Key"] == expected_key
        for _, request in requests
    )
    assert all(
        request["json"]["to"] == ["test@example.invalid"]
        for _, request in requests
    )


def test_startup_worker_processes_only_one_event_per_poll_cycle():
    ledger = FakeLedger()
    for activity_id in (
        "synthetic-activity-001",
        "synthetic-activity-002",
        "synthetic-activity-003",
    ):
        ledger.enqueue(activity_id)
        ledger.activities[activity_id] = {
            "activity_name": "Synthetic run",
            "moving_time_seconds": 1800,
        }
    bot = FakeBot()
    worker = activity_notifications.ActivityNotificationWorker(
        ledger, bot=bot, chat_id=987654321
    )

    class StopAfterFirstPoll:
        def __init__(self):
            self.waited = False

        def is_set(self):
            return self.waited

        async def wait(self):
            self.waited = True

    asyncio.run(worker.run(StopAfterFirstPoll(), poll_seconds=0.01))

    assert len(bot.sent) == 1
    statuses = [event["status"] for event in ledger.events.values()]
    assert statuses.count("awaiting_feedback") == 1
    assert statuses.count("queued") == 2
