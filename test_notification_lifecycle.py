"""Exercise notification SQL against an isolated in-memory database."""

import sqlite3

import pytest

from agent_memory import SupabaseAgentMemory


class SQLiteCursor:
    def __init__(self, connection):
        self.cursor = connection.cursor()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cursor.close()

    def execute(self, query, params=()):
        query = query.replace("%s", "?")
        query = query.replace("metric.activity_date::date", "date(metric.activity_date)")
        query = query.replace("m.activity_date::text", "m.activity_date")
        query = query.replace("CURRENT_DATE - ?", "date('now', '-' || ? || ' days')")
        query = query.replace("now() - interval '5 minutes'", "datetime('now', '-5 minutes')")
        query = query.replace("now() - interval '5 days'", "datetime('now', '-5 days')")
        query = query.replace("now() + (? * interval '1 second')", "datetime('now', '+' || ? || ' seconds')")
        query = query.replace("now()", "datetime('now')")
        query = query.replace("FOR UPDATE SKIP LOCKED", "")
        query = query.replace("RETURNING event.activity_id, event.attempts", "RETURNING activity_id, attempts")
        return self.cursor.execute(query, params)

    def fetchone(self):
        return self.cursor.fetchone()

    def fetchall(self):
        return self.cursor.fetchall()

    @property
    def rowcount(self):
        return self.cursor.rowcount

    @property
    def description(self):
        return self.cursor.description


@pytest.fixture
def ledger():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE training_metrics (
            activity_id TEXT PRIMARY KEY, is_deleted BOOLEAN NOT NULL DEFAULT false,
            activity_date TEXT DEFAULT CURRENT_TIMESTAMP, activity_name TEXT, activity_type TEXT,
            distance_meters REAL, moving_time_seconds INTEGER DEFAULT 600,
            elapsed_time_seconds INTEGER, elevation_gain_meters REAL,
            total_elevation_loss_meters REAL, average_speed_mps REAL, max_hr_bpm REAL,
            recording_device TEXT, calories REAL, rpe INTEGER, icu_load REAL,
            fitness_ctl REAL, fatigue_atl REAL, form_tsb REAL
        );
        CREATE TABLE activity_coaching_metrics (
            activity_id TEXT, average_power_watts REAL, weighted_average_power_watts REAL,
            average_cadence REAL, cadence_unit TEXT, average_stride_meters REAL,
            lthr_bpm REAL, activity_source TEXT, power_meter_name TEXT,
            intensity_pct REAL, trimp REAL, hr_recovery_60s_bpm REAL,
            zone_context TEXT, derived_metric_version TEXT, provenance TEXT, quality_flags TEXT
        );
        CREATE TABLE activity_events (
            activity_id TEXT PRIMARY KEY, status TEXT DEFAULT 'queued',
            attempts INTEGER DEFAULT 0, scheduled_at TEXT DEFAULT CURRENT_TIMESTAMP,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            last_error TEXT, summary TEXT, tg_chat_id INTEGER, tg_message_id INTEGER
        );
    """)
    memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
    memory.conn = conn
    memory._cursor = lambda: SQLiteCursor(conn)
    yield memory, conn
    conn.close()


def insert_activity(conn, activity_id, deleted=False):
    conn.execute(
        "INSERT INTO training_metrics (activity_id, is_deleted) VALUES (?, ?)",
        (activity_id, deleted),
    )


def insert_event(conn, activity_id, status, attempts=0, stale=True, due=True):
    conn.execute(
        """INSERT INTO activity_events (activity_id, status, attempts, updated_at, scheduled_at)
           VALUES (?, ?, ?, datetime('now', ?), datetime('now', ?))""",
        (activity_id, status, attempts, '-10 minutes' if stale else '0 minutes',
         '-1 minute' if due else '+1 hour'),
    )


def test_lookup_discovery_and_enqueue_exclude_deleted(ledger):
    memory, conn = ledger
    insert_activity(conn, "active")
    insert_activity(conn, "deleted", deleted=True)
    assert memory.get_activity_by_id("active")["activity_id"] == "active"
    assert memory.get_activity_by_id("deleted") is None
    assert memory.get_activities_without_events() == ["active"]
    assert memory.enqueue_activity_event("deleted") is False
    assert memory.enqueue_activity_event("active") is True
    assert memory.enqueue_activity_event("active") is False
    assert memory.enqueue_activity_event("not-yet-synced") is True
    assert memory.get_activities_without_events() == []


def test_webhook_enqueue_excludes_deleted_but_accepts_unsynced(ledger, monkeypatch):
    import intervals_webhook

    _, conn = ledger
    insert_activity(conn, "deleted", deleted=True)
    insert_activity(conn, "active")

    class Connection:
        def cursor(self):
            return SQLiteCursor(conn)

        def commit(self):
            conn.commit()

        def rollback(self):
            conn.rollback()

        def close(self):
            pass

    monkeypatch.delenv("SUPABASE_POOLER_DB_URI", raising=False)
    monkeypatch.setenv("SUPABASE_DB_URI", "postgresql://test.invalid/isolated")
    monkeypatch.setattr(intervals_webhook.psycopg2, "connect", lambda *a, **kw: Connection())
    assert intervals_webhook._enqueue_activity_ids(
        ["deleted", "active", "active", "not-yet-synced"]
    ) == (2, 1, 1)
    assert [row[0] for row in conn.execute(
        "SELECT activity_id FROM activity_events ORDER BY activity_id"
    )] == ["active", "not-yet-synced"]


@pytest.mark.parametrize("attempts,expected", [(7, 8), (8, None), (9, None)])
def test_stale_claim_respects_attempt_limit(ledger, attempts, expected):
    memory, conn = ledger
    insert_activity(conn, "activity")
    insert_event(conn, "activity", "processing", attempts)
    result = memory.claim_next_activity_event()
    assert (result["attempts"] if result else None) == expected
    assert conn.execute("SELECT attempts FROM activity_events").fetchone()[0] == (
        expected if expected is not None else attempts
    )


@pytest.mark.parametrize("status", ["queued", "failed", "processing"])
def test_deleted_activity_is_never_claimed(ledger, status):
    memory, conn = ledger
    insert_activity(conn, "deleted", deleted=True)
    insert_event(conn, "deleted", status)
    assert memory.claim_next_activity_event() is None
    assert tuple(conn.execute("SELECT status, attempts FROM activity_events").fetchone()) == (status, 0)


def test_due_claim_retry_exhaustion_and_no_duplicate_claim(ledger):
    memory, conn = ledger
    insert_event(conn, "unsynced", "queued", attempts=6)
    assert memory.claim_next_activity_event() == {"activity_id": "unsynced", "attempts": 7}
    assert memory.claim_next_activity_event() is None
    assert memory.retry_activity_event("unsynced", "synthetic failure", 60)
    assert memory.claim_next_activity_event() is None
    conn.execute("UPDATE activity_events SET scheduled_at = datetime('now', '-1 minute')")
    assert memory.claim_next_activity_event() == {"activity_id": "unsynced", "attempts": 8}
    assert memory.retry_activity_event("unsynced", "synthetic failure", 60)
    conn.execute("UPDATE activity_events SET scheduled_at = datetime('now', '-1 minute')")
    assert memory.claim_next_activity_event() is None
    assert tuple(conn.execute("SELECT status, attempts FROM activity_events").fetchone()) == ("failed", 8)


def test_future_and_fresh_processing_events_are_not_claimed(ledger):
    memory, conn = ledger
    insert_event(conn, "future", "failed", due=False)
    insert_event(conn, "fresh", "processing", stale=False)
    assert memory.claim_next_activity_event() is None
