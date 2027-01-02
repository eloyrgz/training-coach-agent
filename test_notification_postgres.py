"""Opt-in tests against an explicitly disposable local PostgreSQL database."""

import os
import uuid

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import parse_dsn
from psycopg2.extras import RealDictCursor

from agent_memory import SupabaseAgentMemory


@pytest.fixture
def postgres_ledger():
    dsn = os.getenv("TRAINING_COACH_NOTIFICATION_TEST_DSN")
    if not dsn:
        pytest.skip("An explicitly disposable local PostgreSQL database is required.")
    parsed = parse_dsn(dsn)
    if (
        os.getenv("TRAINING_COACH_NOTIFICATION_TEST_CONFIRMED") != "1"
        or parsed.get("host") not in {"127.0.0.1", "::1", "localhost"}
        or parsed.get("hostaddr") not in {None, "127.0.0.1", "::1"}
        or parsed.get("dbname") != "training_coach_notification_test"
    ):
        pytest.fail("A confirmed disposable local notification test database is required.")
    hostaddr = "::1" if parsed["host"] == "::1" else "127.0.0.1"
    conn = psycopg2.connect(dsn, hostaddr=hostaddr, cursor_factory=RealDictCursor)
    other = psycopg2.connect(dsn, hostaddr=hostaddr, cursor_factory=RealDictCursor)
    schema = "notification_test_" + uuid.uuid4().hex
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            cur.execute("""
                CREATE TABLE training_metrics (
                    activity_id text PRIMARY KEY, is_deleted boolean NOT NULL DEFAULT false
                );
                CREATE TABLE activity_events (
                    activity_id text PRIMARY KEY, status text NOT NULL DEFAULT 'queued',
                    attempts integer NOT NULL DEFAULT 0, scheduled_at timestamptz NOT NULL DEFAULT now(),
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(), last_error text
                );
            """)
        conn.commit()
        with other.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        other.commit()
        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.conn = conn
        yield memory, conn, other
    finally:
        other.rollback()
        other.close()
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        conn.commit()
        conn.close()


def test_postgres_claim_bounds_and_skip_locked(postgres_ledger):
    memory, conn, other = postgres_ledger
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO training_metrics VALUES ('deleted', true);
            INSERT INTO activity_events (activity_id, status, attempts, updated_at, scheduled_at)
            VALUES
                ('deleted', 'queued', 0, now(), now() - interval '20 minutes'),
                ('locked', 'queued', 0, now(), now() - interval '19 minutes'),
                ('stale7', 'processing', 7, now() - interval '10 minutes', now() - interval '18 minutes'),
                ('stale8', 'processing', 8, now() - interval '10 minutes', now() - interval '17 minutes'),
                ('stale9', 'processing', 9, now() - interval '10 minutes', now() - interval '16 minutes');
        """)
    conn.commit()
    with other.cursor() as cur:
        cur.execute("SELECT activity_id FROM activity_events WHERE activity_id = 'locked' FOR UPDATE")
    assert memory.claim_next_activity_event() == {"activity_id": "stale7", "attempts": 8}
    assert memory.claim_next_activity_event() is None
    other.rollback()
    assert memory.claim_next_activity_event() == {"activity_id": "locked", "attempts": 1}
    assert memory.claim_next_activity_event() is None
    assert memory.retry_activity_event("locked", "synthetic failure", 1)
    with conn.cursor() as cur:
        cur.execute("UPDATE activity_events SET scheduled_at = now() - interval '1 second' WHERE activity_id = 'locked'")
    conn.commit()
    assert memory.claim_next_activity_event() == {"activity_id": "locked", "attempts": 2}
    assert memory.retry_activity_event("stale7", "synthetic failure", 1)
    with conn.cursor() as cur:
        cur.execute("SELECT status, attempts FROM activity_events WHERE activity_id = 'stale7'")
        assert cur.fetchone() == {"status": "failed", "attempts": 8}
    conn.commit()
    assert memory.enqueue_activity_event("deleted") is False
    assert memory.enqueue_activity_event("new") is True
    assert memory.enqueue_activity_event("new") is False
