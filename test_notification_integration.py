"""Opt-in SQL-backed webhook/worker tests, with no real provider or service calls."""

import asyncio
import os
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier

import psycopg2
import pytest
from fastapi.testclient import TestClient
from psycopg2 import sql
from psycopg2.extensions import parse_dsn

from agent_memory import SupabaseAgentMemory
from notification_test_harness import isolated_notifications, validate_test_environment
from test_notification_lifecycle import SQLiteCursor, ledger
import test_notification_postgres
from test_notification_postgres import postgres_ledger
from activity_notifications import ActivityNotificationWorker


@pytest.fixture(params=["sqlite", "postgres"])
def harness(request, monkeypatch):
    if os.getenv("TRAINING_COACH_NOTIFICATION_TEST_MODE") != "1":
        pytest.skip("Set TRAINING_COACH_NOTIFICATION_TEST_MODE=1 for isolated integration tests.")
    validate_test_environment()
    if request.param == "sqlite":
        memory, conn = request.getfixturevalue("ledger")

        class Connection:
            def cursor(self):
                return SQLiteCursor(conn)

            def commit(self):
                conn.commit()

            def rollback(self):
                conn.rollback()

            def close(self):
                pass  # The owning ledger fixture closes the shared in-memory connection.

        connect = Connection
    else:
        memory, conn, _ = request.getfixturevalue("postgres_ledger")
        real_connect = psycopg2.connect
        dsn = validate_test_environment(postgres=True)
        with conn.cursor() as cur:
            cur.execute("SELECT current_schema()")
            schema = cur.fetchone()["current_schema"]
        conn.commit()

        def connect():
            connection = real_connect(
                dsn, hostaddr="::1" if parse_dsn(dsn)["host"] == "::1" else "127.0.0.1",
            )
            try:
                with connection.cursor() as cur:
                    cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
                connection.commit()
            except BaseException:
                connection.close()
                raise
            return connection

    with isolated_notifications(monkeypatch, memory, connect) as isolated:
        yield isolated


def add_activity(harness, activity_id, *, deleted=False, duration=600, rpe=None):
    harness.execute(
        """INSERT INTO training_metrics (activity_id, is_deleted, moving_time_seconds, rpe)
           VALUES (%s, %s, %s, %s)""",
        (activity_id, deleted, duration, rpe),
    )


def state(harness, activity_id):
    return harness.execute(
        "SELECT status, attempts, last_error FROM activity_events WHERE activity_id = %s",
        (activity_id,),
    )[0]


def make_due(harness):
    harness.execute("UPDATE activity_events SET scheduled_at = now() - interval '5 minutes'")


def test_webhook_commit_worker_and_duplicate_replay(harness):
    add_activity(harness, "synthetic")
    with TestClient(harness.webhook.app) as client:
        first = harness.ingest(client, "synthetic", "synthetic")
        assert first.status_code == 200
        assert first.json() == {"status": "accepted", "queued": 1, "duplicates": 1, "ignored": 0}
        assert state(harness, "synthetic")["status"] == "queued"
        original_complete = harness.memory.complete_activity_event

        def complete(*args):
            assert state(harness, "synthetic")["status"] == "processing"
            return original_complete(*args)

        harness.memory.complete_activity_event = complete
        assert asyncio.run(harness.worker.process_one())
        assert state(harness, "synthetic") == {
            "status": "awaiting_feedback", "attempts": 1, "last_error": None,
        }
        assert harness.ingest(client, "synthetic").json()["duplicates"] == 1
        assert not asyncio.run(harness.worker.process_one())
    assert len(harness.email_requests) == len(harness.bot.sent) == 1
    metadata = harness.execute("SELECT tg_chat_id, tg_message_id, summary FROM activity_events")[0]
    assert metadata["tg_chat_id"] == 123 and metadata["tg_message_id"] == 73
    assert metadata["summary"]


def test_email_only_and_short_activity_terminal_states(harness):
    add_activity(harness, "email")
    add_activity(harness, "short", duration=299)
    harness.worker.bot = None
    with TestClient(harness.webhook.app) as client:
        assert harness.ingest(client, "email", "short").json()["queued"] == 2
    assert asyncio.run(harness.worker.process_one())
    assert asyncio.run(harness.worker.process_one())
    assert not asyncio.run(harness.worker.process_one())
    assert state(harness, "email")["status"] == state(harness, "short")["status"] == "done"
    assert len(harness.email_requests) == 1
    assert harness.bot.sent == []


def test_retry_schedule_backoff_and_exhaustion(harness):
    add_activity(harness, "failing")
    harness.fail_email = True
    harness.memory.enqueue_activity_event("failing")
    original_retry = harness.memory.retry_activity_event
    delays = []

    def retry(activity_id, error, delay):
        delays.append(delay)
        assert state(harness, activity_id)["status"] == "processing"
        return original_retry(activity_id, error, delay)

    harness.memory.retry_activity_event = retry
    for attempt in range(1, 9):
        assert asyncio.run(harness.worker.process_one())
        event = state(harness, "failing")
        assert event["attempts"] == attempt
        assert event["status"] == ("queued" if attempt < 8 else "failed")
        assert event["last_error"] == "Resend returned HTTP 503"
        assert harness.execute(
            "SELECT activity_id FROM activity_events WHERE scheduled_at > updated_at"
        ) == [{"activity_id": "failing"}]
        times = harness.execute("SELECT scheduled_at, updated_at FROM activity_events")[0]
        scheduled = times["scheduled_at"]
        updated = times["updated_at"]
        if isinstance(scheduled, str):
            scheduled, updated = datetime.fromisoformat(scheduled), datetime.fromisoformat(updated)
        assert (scheduled - updated).total_seconds() == min(60 * 2 ** (attempt - 1), 3600)
        assert not asyncio.run(harness.worker.process_one())
        make_due(harness)
    assert delays == [60, 120, 240, 480, 960, 1920, 3600, 3600]
    assert not asyncio.run(harness.worker.process_one())
    assert len(harness.email_requests) == 8 and harness.bot.sent == []
    assert len({r.headers["Idempotency-Key"] for r in harness.email_requests}) == 1


def test_deleted_ingress_discovery_and_queued_suppression(harness):
    add_activity(harness, "deleted", deleted=True)
    add_activity(harness, "queued")
    harness.memory.enqueue_activity_event("queued")
    harness.execute("UPDATE training_metrics SET is_deleted = true WHERE activity_id = 'queued'")
    with TestClient(harness.webhook.app) as client:
        assert harness.ingest(client, "deleted", "queued").json() == {
            "status": "accepted", "queued": 0, "duplicates": 0, "ignored": 2,
        }
    assert harness.memory.get_activity_by_id("deleted") is None
    assert harness.memory.get_activities_without_events() == []
    assert not asyncio.run(harness.worker.process_one())
    assert state(harness, "queued")["attempts"] == 0
    assert harness.email_requests == harness.bot.sent == []


def test_startup_reconciles_recent_activities_one_per_poll(harness):
    for activity_id in ("existing", "missed", "with-rpe", "short", "deleted", "old"):
        add_activity(harness, activity_id, deleted=activity_id == "deleted",
                     duration=299 if activity_id == "short" else 600,
                     rpe=5 if activity_id == "with-rpe" else None)
    harness.execute(
        "UPDATE training_metrics SET activity_date = now() - interval '5 days' WHERE activity_id = 'old'"
    )
    harness.memory.enqueue_activity_event("existing")

    class StopAfterPoll:
        stopped = False

        def is_set(self):
            return self.stopped

        async def wait(self):
            self.stopped = True

    asyncio.run(harness.worker.run(StopAfterPoll(), poll_seconds=0.01))
    events = harness.execute("SELECT activity_id, status FROM activity_events ORDER BY activity_id")
    assert events == [
        {"activity_id": "existing", "status": "awaiting_feedback"},
        {"activity_id": "missed", "status": "queued"},
    ]
    assert len(harness.bot.sent) == len(harness.email_requests) == 1
    asyncio.run(harness.worker.discover_recent_activities())
    assert harness.execute("SELECT activity_id FROM activity_events ORDER BY activity_id") == [
        {"activity_id": "existing"}, {"activity_id": "missed"},
    ]


def test_invalid_secret_and_commit_failure_never_acknowledge(harness, monkeypatch):
    original_connect = psycopg2.connect

    def failing_connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        original_cursor = connection.cursor

        class FailingCursor:
            def __enter__(self):
                self.cursor = original_cursor()
                return self

            def __exit__(self, *args):
                self.cursor.close()

            def execute(self, query, params=()):
                if params and params[0] == "fail":
                    raise RuntimeError("Synthetic commit-path failure")
                return self.cursor.execute(query, params)

            def fetchone(self):
                return self.cursor.fetchone()

        class Connection:
            cursor = FailingCursor
            commit = connection.commit
            rollback = connection.rollback
            close = connection.close

        return Connection()

    with monkeypatch.context() as patch, TestClient(harness.webhook.app) as client:
        assert harness.ingest(client, "synthetic", secret="wrong").status_code == 401
        patch.setattr(harness.webhook, "INTERVALS_WEBHOOK_SECRET", "")
        assert harness.ingest(client, "synthetic").status_code == 503
        patch.setattr(harness.webhook, "INTERVALS_WEBHOOK_SECRET", "synthetic-secret")
        patch.setattr(psycopg2, "connect", failing_connect)
        # A DB error must roll back the first insert, not acknowledge partial ingestion.
        assert harness.ingest(client, "synthetic", "fail").status_code == 503
    assert harness.execute("SELECT activity_id FROM activity_events") == []


def test_postgres_concurrent_duplicate_ingress_and_claim(postgres_ledger):
    memory, conn, other = postgres_ledger
    competitor = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
    competitor.conn = other
    competitor._cursor = other.cursor
    barrier = Barrier(2)

    def enqueue(ledger):
        barrier.wait(timeout=5)
        return ledger.enqueue_activity_event("concurrent")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(enqueue, [memory, competitor]))
    assert sorted(results) == [False, True]

    def claim(ledger):
        barrier.wait(timeout=5)
        return ledger.claim_next_activity_event()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, [memory, competitor]))
    assert results.count(None) == 1
    assert {"activity_id": "concurrent", "attempts": 1} in results


def test_postgres_crash_restart_stale_recovery_and_final_attempt(postgres_ledger):
    memory, conn, other = postgres_ledger
    assert memory.enqueue_activity_event("crashed")
    crashed = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
    crashed.conn = other
    crashed._cursor = other.cursor
    assert crashed.claim_next_activity_event() == {"activity_id": "crashed", "attempts": 1}
    assert memory.claim_next_activity_event() is None
    # Abandon the claimed worker's actual connection and resume with a new worker.
    other.close()
    with conn.cursor() as cur:
        cur.execute("UPDATE activity_events SET updated_at = now() - interval '6 minutes'")
    conn.commit()
    restarted = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
    restarted.conn = conn
    restarted._cursor = conn.cursor
    assert restarted.claim_next_activity_event() == {"activity_id": "crashed", "attempts": 2}
    assert restarted.complete_activity_event("crashed", "done")
    assert not memory.claim_next_activity_event()
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO activity_events (activity_id, status, attempts, updated_at)
            VALUES ('final-crash', 'processing', 8, now() - interval '6 minutes'),
                   ('exhausted', 'failed', 8, now() - interval '6 minutes')
        """)
    conn.commit()
    assert restarted.claim_next_activity_event() is None
    with conn.cursor() as cur:
        cur.execute("SELECT activity_id, status, attempts FROM activity_events WHERE attempts = 8 ORDER BY activity_id")
        assert cur.fetchall() == [
            {"activity_id": "exhausted", "status": "failed", "attempts": 8},
            {"activity_id": "final-crash", "status": "processing", "attempts": 8},
        ]


@pytest.mark.parametrize("interrupted", [False, True])
def test_postgres_schema_cleanup_even_after_interruption(postgres_ledger, interrupted):
    # Run a nested owned fixture and inspect cleanup from an independent connection.
    _, inspector, _ = postgres_ledger
    disposable = test_notification_postgres.postgres_ledger.__wrapped__()
    _, conn, other = next(disposable)
    with conn.cursor() as cur:
        cur.execute("SELECT current_schema()")
        schema = cur.fetchone()["current_schema"]
        cur.execute("INSERT INTO activity_events (activity_id) VALUES ('cleanup')")
        cur.execute("INSERT INTO pending_input (chat_id, activity_id, expires_at) VALUES (123, 'cleanup', now())")
    conn.commit()
    try:
        if interrupted:
            raise RuntimeError("Synthetic interrupted validation")
    except RuntimeError as error:
        assert str(error) == "Synthetic interrupted validation"
    finally:
        disposable.close()
    assert conn.closed and other.closed
    with inspector.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,))
        assert cur.fetchone() is None


@pytest.mark.parametrize("environ", [
    {},
    {"TRAINING_COACH_NOTIFICATION_TEST_MODE": "0"},
    {"TRAINING_COACH_NOTIFICATION_TEST_MODE": "1", "SUPABASE_DB_URI": "postgresql://live/db"},
    {"TRAINING_COACH_NOTIFICATION_TEST_MODE": "1", "SUPABASE_DB_URI": "host=localhost dbname=live"},
    {"TRAINING_COACH_NOTIFICATION_TEST_MODE": "1", "RESEND_API_URL": "https://api.resend.com"},
    {"TRAINING_COACH_NOTIFICATION_TEST_MODE": "1", "COACH_API_URL": "http://127.0.0.1:8000"},
    {"TRAINING_COACH_NOTIFICATION_TEST_MODE": "1", "INTERVALS_API_URL": "https://intervals.icu"},
])
def test_test_mode_rejects_disabled_or_live_configuration(environ):
    with pytest.raises(ValueError):
        validate_test_environment(environ)


@pytest.mark.parametrize("dsn,confirmed", [
    ("host=127.0.0.1 dbname=training_coach_notification_test", "0"),
    ("host=production.invalid dbname=training_coach_notification_test", "1"),
    ("host=127.0.0.1 hostaddr=192.168.1.1 dbname=training_coach_notification_test", "1"),
    ("host=127.0.0.1 dbname=postgres", "1"),
    ("host=127.0.0.1 dbname=training_coach_notification_test service=live", "1"),
    ("host=127.0.0.1 dbname=training_coach_notification_test options='-c search_path=public'", "1"),
])
def test_postgres_guard_rejects_unconfirmed_or_live_dsn(dsn, confirmed):
    with pytest.raises(ValueError):
        validate_test_environment({
            "TRAINING_COACH_NOTIFICATION_TEST_MODE": "1",
            "TRAINING_COACH_NOTIFICATION_TEST_CONFIRMED": confirmed,
            "TRAINING_COACH_NOTIFICATION_TEST_DSN": dsn,
        })


def test_harness_blocks_network_and_unowned_database(harness):
    with socket.socket() as sock:
        with pytest.raises(AssertionError, match="Network access"):
            sock.connect(("127.0.0.1", 8000))
    with pytest.raises(AssertionError, match="harness-owned"):
        psycopg2.connect("postgresql://production.invalid/live")


@pytest.mark.parametrize("interrupted", [False, True])
def test_harness_restores_environment_and_network_after_cleanup(ledger, monkeypatch, interrupted):
    if os.getenv("TRAINING_COACH_NOTIFICATION_TEST_MODE") != "1":
        pytest.skip("Explicit notification test mode is required.")
    memory, conn = ledger
    original_connect = psycopg2.connect
    original_socket_connect = socket.socket.connect
    original_environment = dict(os.environ)

    def unused_connect():
        raise AssertionError("This cleanup test must not open a database connection.")

    try:
        with isolated_notifications(monkeypatch, memory, unused_connect):
            if interrupted:
                raise RuntimeError("Synthetic interruption")
    except RuntimeError as error:
        assert interrupted and str(error) == "Synthetic interruption"
    assert psycopg2.connect is original_connect
    assert socket.socket.connect is original_socket_connect
    assert dict(os.environ) == original_environment
    # The harness never closes or deletes a caller-owned ledger.
    assert conn.execute("SELECT COUNT(*) FROM activity_events").fetchone()[0] == 0


def test_restarted_worker_recovers_stale_claim_without_replaying_terminal_events(harness):
    for activity_id in ("crashed", "done", "failed", "final-crash", "deleted"):
        add_activity(harness, activity_id)
        assert harness.memory.enqueue_activity_event(activity_id)
    assert harness.memory.claim_next_activity_event() == {"activity_id": "crashed", "attempts": 1}
    harness.execute("UPDATE activity_events SET status = 'done' WHERE activity_id = 'done'")
    harness.execute("UPDATE activity_events SET status = 'failed', attempts = 8 WHERE activity_id = 'failed'")
    harness.execute(
        "UPDATE activity_events SET status = 'processing', attempts = 8 WHERE activity_id = 'final-crash'"
    )
    harness.execute("UPDATE activity_events SET status = 'deleted' WHERE activity_id = 'deleted'")
    restarted = ActivityNotificationWorker(harness.memory, bot=harness.bot, chat_id=123)
    assert not asyncio.run(restarted.process_one())
    harness.execute("UPDATE activity_events SET updated_at = '2000-01-01 00:00:00'")
    assert asyncio.run(restarted.process_one())
    assert state(harness, "crashed")["attempts"] == 2
    assert state(harness, "crashed")["status"] == "awaiting_feedback"
    assert not asyncio.run(restarted.process_one())
    assert state(harness, "final-crash")["attempts"] == 8
    assert state(harness, "final-crash")["status"] == "processing"
    assert len(harness.bot.sent) == 1


def test_persistence_failure_exposes_telegram_at_least_once(harness):
    add_activity(harness, "persist-failure")
    assert harness.memory.enqueue_activity_event("persist-failure")
    complete = harness.memory.complete_activity_event
    harness.memory.complete_activity_event = lambda *args: False
    assert asyncio.run(harness.worker.process_one())
    assert state(harness, "persist-failure")["status"] == "queued"
    assert state(harness, "persist-failure")["last_error"] == (
        "Activity notification was sent but delivery state was not persisted"
    )
    harness.memory.complete_activity_event = complete
    make_due(harness)
    assert asyncio.run(harness.worker.process_one())
    assert state(harness, "persist-failure")["status"] == "awaiting_feedback"
    assert len(harness.bot.sent) == len(harness.email_requests) == 2
    assert len({r.headers["Idempotency-Key"] for r in harness.email_requests}) == 1


def test_postgres_concurrent_webhook_replay(harness, request):
    if request.node.callspec.params["harness"] != "postgres":
        pytest.skip("SQLite does not model PostgreSQL concurrency.")
    barrier = Barrier(2)
    with TestClient(harness.webhook.app) as client:
        def ingest(_):
            barrier.wait(timeout=5)
            return harness.ingest(client, "concurrent-webhook")

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(ingest, range(2)))
    assert all(response.status_code == 200 for response in responses)
    assert sorted(response.json()["queued"] for response in responses) == [0, 1]
    assert sorted(response.json()["duplicates"] for response in responses) == [0, 1]
    assert harness.execute("SELECT activity_id FROM activity_events") == [
        {"activity_id": "concurrent-webhook"}
    ]
