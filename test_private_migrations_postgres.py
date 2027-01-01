"""Opt-in integration test for an explicitly disposable local PostgreSQL cluster."""

import os
from pathlib import Path

import psycopg2
import pytest
from psycopg2.extensions import parse_dsn
from psycopg2.extras import RealDictCursor


ROOT = Path(__file__).parent
MIGRATIONS = [
    "activity_coaching_metrics.sql",
    "adaptive_training_proposals.sql",
    "sports_equipment.sql",
    "sports_goals.sql",
    "note_embeddings.sql",
]
TABLES = [
    "activity_coaching_metrics",
    "adaptive_training_proposals",
    "sports_equipment",
    "activity_equipment",
    "activity_equipment_feedback",
    "sports_goals",
    "sports_goal_activities",
    "sports_goal_plans",
    "note_embeddings",
]


@pytest.fixture
def disposable_postgres():
    dsn = os.getenv("TRAINING_COACH_DISPOSABLE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set TRAINING_COACH_DISPOSABLE_POSTGRES_DSN for isolated PostgreSQL tests.")
    parsed = parse_dsn(dsn)
    if (
        os.getenv("TRAINING_COACH_DISPOSABLE_POSTGRES_CONFIRMED") != "1"
        or parsed.get("host") not in {"127.0.0.1", "::1", "localhost"}
        or parsed.get("hostaddr") not in {None, "127.0.0.1", "::1"}
        or parsed.get("dbname") != "training_coach_acl_test"
    ):
        pytest.fail("A confirmed disposable local training_coach_acl_test database is required.")
    hostaddr = "::1" if parsed["host"] == "::1" else "127.0.0.1"
    conn = psycopg2.connect(dsn, hostaddr=hostaddr, cursor_factory=RealDictCursor)
    conn.autocommit = True
    try:
        yield conn
    finally:
        conn.close()


def _apply(cursor, filename):
    cursor.execute((ROOT / "sql" / filename).read_text())


def _assert_client_access_denied(cursor):
    privileges = ["SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"]
    cursor.execute("SHOW server_version_num")
    if int(next(iter(cursor.fetchone().values()))) >= 170000:
        privileges.append("MAINTAIN")
    for table in TABLES:
        cursor.execute(
            "SELECT relrowsecurity FROM pg_class WHERE oid = %s::regclass",
            (f"public.{table}",),
        )
        assert cursor.fetchone()["relrowsecurity"], table
        for role in ("anon", "authenticated"):
            for privilege in privileges:
                cursor.execute(
                    "SELECT has_table_privilege(%s, %s, %s) AS permitted",
                    (role, f"public.{table}", privilege),
                )
                assert not cursor.fetchone()["permitted"], (role, table, privilege)
            for privilege in ("SELECT", "INSERT", "UPDATE", "REFERENCES"):
                cursor.execute(
                    "SELECT has_any_column_privilege(%s, %s, %s) AS permitted",
                    (role, f"public.{table}", privilege),
                )
                assert not cursor.fetchone()["permitted"], (role, table, privilege)
    for table in ("sports_equipment", "sports_goals"):
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id') AS name", (f"public.{table}",))
        sequence = cursor.fetchone()["name"]
        assert sequence
        for role in ("anon", "authenticated"):
            for privilege in ("USAGE", "SELECT", "UPDATE"):
                cursor.execute(
                    "SELECT has_sequence_privilege(%s, %s, %s) AS permitted",
                    (role, sequence, privilege),
                )
                assert not cursor.fetchone()["permitted"], (role, sequence, privilege)


def test_private_migrations_against_inherited_defaults(disposable_postgres):
    from agent_memory import SupabaseAgentMemory
    from sync_pipeline import TrainingDataPipeline
    from test_training_schedule import Calendar, Memory, TODAY, propose
    from training_schedule import apply_approved_schedule_proposal

    conn = disposable_postgres
    with conn.cursor() as cur:
        cur.execute("CREATE EXTENSION vector")
        cur.execute("CREATE ROLE anon NOLOGIN")
        cur.execute("CREATE ROLE authenticated NOLOGIN")
        cur.execute("CREATE ROLE coach_runtime NOLOGIN BYPASSRLS")
        cur.execute("GRANT USAGE ON SCHEMA public TO PUBLIC, anon, authenticated")
        cur.execute("GRANT USAGE, CREATE ON SCHEMA public TO coach_runtime")
        cur.execute(
            "ALTER DEFAULT PRIVILEGES FOR ROLE coach_runtime IN SCHEMA public "
            "GRANT ALL ON TABLES TO PUBLIC, anon, authenticated"
        )
        cur.execute(
            "ALTER DEFAULT PRIVILEGES FOR ROLE coach_runtime IN SCHEMA public "
            "GRANT ALL ON SEQUENCES TO PUBLIC, anon, authenticated"
        )
        cur.execute("SET ROLE coach_runtime")
        cur.execute("CREATE TABLE public.training_metrics (activity_id varchar PRIMARY KEY, is_deleted boolean NOT NULL DEFAULT false)")
        cur.execute("INSERT INTO public.training_metrics (activity_id) VALUES ('fixture')")
        for migration in MIGRATIONS:
            _apply(cur, migration)
        _assert_client_access_denied(cur)

        for table in TABLES:
            cur.execute(f"GRANT ALL ON TABLE public.{table} TO PUBLIC, anon, authenticated")
            cur.execute(f"ALTER TABLE public.{table} DISABLE ROW LEVEL SECURITY")
        cur.execute("GRANT SELECT (name) ON public.sports_equipment TO anon")
        cur.execute("GRANT ALL ON SEQUENCE public.sports_equipment_id_seq TO PUBLIC, anon, authenticated")
        cur.execute("GRANT ALL ON SEQUENCE public.sports_goals_id_seq TO PUBLIC, anon, authenticated")
        for migration in MIGRATIONS:
            _apply(cur, migration)
        _assert_client_access_denied(cur)

        for role in ("anon", "authenticated"):
            cur.execute("RESET ROLE")
            cur.execute(f"SET ROLE {role}")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cur.execute("SELECT * FROM public.sports_equipment")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cur.execute("INSERT INTO public.sports_equipment (name) VALUES ('blocked')")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cur.execute("TRUNCATE public.adaptive_training_proposals")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cur.execute("SELECT nextval('public.sports_equipment_id_seq')")
            cur.execute("RESET ROLE")
            cur.execute("SET ROLE coach_runtime")

        TrainingDataPipeline._store_coaching_metrics(
            cur, {"id": "fixture", "type": "Run", "average_cadence": 80}
        )
        cur.execute("SELECT average_cadence FROM activity_coaching_metrics WHERE activity_id = 'fixture'")
        assert cur.fetchone()["average_cadence"] == 160

    db = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
    db.conn = conn
    equipment = db.create_equipment("Synthetic shoes")
    assert equipment["name"] == "Synthetic shoes"
    goal = db.create_sports_goal({
        "title": "Synthetic goal", "goal_type": "distance", "priority": "secondary",
        "target_date": None, "target_metrics": {}, "notes": None,
    })
    assert goal["title"] == "Synthetic goal"

    class PostgresMemory(Memory):
        create_schedule_proposal = lambda self, *args: db.create_schedule_proposal(*args)
        get_open_schedule_proposal = lambda self, *args: db.get_open_schedule_proposal(*args)
        claim_schedule_proposal = lambda self, *args: db.claim_schedule_proposal(*args)
        get_schedule_proposal = lambda self, *args: db.get_schedule_proposal(*args)
        finish_schedule_proposal = lambda self, *args: db.finish_schedule_proposal(*args)

    memory, calendar = PostgresMemory(), Calendar([])
    calendar.fail_on_write_number = 2
    changes = [
        {
            "operation": "create",
            "change_type": "add",
            "event": {
                "start_date_local": f"2027-01-0{day}T08:00:00",
                "name": f"Synthetic run {day}",
                "type": "Run",
                "moving_time": 1800,
            },
            "rationale": "Synthetic fixture.",
        }
        for day in (6, 7)
    ]
    proposal = propose(memory, calendar, changes)
    arguments = dict(
        memory=memory, client=calendar, proposal_id=proposal["proposal_id"],
        actor_id=101, today=TODAY,
    )
    assert apply_approved_schedule_proposal(**arguments)["status"] == "partial_failure"
    calendar.fail_on_write_number = None
    applied = apply_approved_schedule_proposal(**arguments)
    assert applied["status"] == "applied"
    assert apply_approved_schedule_proposal(**arguments) == applied
    assert len(calendar.events) == 2

    with conn.cursor() as cur:
        cur.execute("RESET ROLE")
        cur.execute("CREATE ROLE inherited_client NOLOGIN")
        cur.execute("GRANT inherited_client TO anon")
        cur.execute("SET ROLE coach_runtime")
        cur.execute("GRANT SELECT ON adaptive_training_proposals TO inherited_client")
        cur.execute("GRANT TRUNCATE ON adaptive_training_proposals TO PUBLIC")
        with pytest.raises(psycopg2.errors.RaiseException, match="retains inherited"):
            _apply(cur, "adaptive_training_proposals.sql")
        cur.execute("ROLLBACK")
        cur.execute(
            "SELECT has_table_privilege('authenticated', 'adaptive_training_proposals', 'TRUNCATE') AS permitted"
        )
        assert cur.fetchone()["permitted"]
        cur.execute("RESET ROLE")
        cur.execute("REVOKE inherited_client FROM anon")
        cur.execute("SET ROLE coach_runtime")
        cur.execute("REVOKE ALL ON adaptive_training_proposals FROM inherited_client")
        _apply(cur, "adaptive_training_proposals.sql")
        _assert_client_access_denied(cur)
