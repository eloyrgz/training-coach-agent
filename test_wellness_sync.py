import sys
import types
from datetime import date

import pytest


intervals_module = types.ModuleType("intervals_icu_client")


class IntervalsClient:
    pass


class IntervalsAPIError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


intervals_module.IntervalsClient = IntervalsClient
intervals_module.IntervalsAPIError = IntervalsAPIError
sys.modules.setdefault("intervals_icu_client", intervals_module)

dotenv_module = types.ModuleType("dotenv")
dotenv_module.load_dotenv = lambda **_kwargs: None
sys.modules.setdefault("dotenv", dotenv_module)

psycopg2_module = types.ModuleType("psycopg2")
psycopg2_module.OperationalError = Exception
psycopg2_module.connect = lambda *_args, **_kwargs: None
sys.modules.setdefault("psycopg2", psycopg2_module)

from sync_pipeline import TrainingDataPipeline


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self.next_row = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=()):
        self.connection.clock += 1
        if "FROM injury_logs" in query:
            return
        if query.startswith("UPDATE daily_wellness SET synced_at"):
            self.connection.synced_at[params[0]] = self.connection.clock
            return

        assert "IS DISTINCT FROM" in query
        assert "RETURNING last_metric_change_at IS NOT NULL" in query
        wellness_date = params[0]
        incoming = params[1:7]
        existing = self.connection.state.get(wellness_date)
        effective = tuple(
            incoming_value if incoming_value is not None else existing_value
            for incoming_value, existing_value in zip(incoming, existing or (None,) * 6)
        )
        changed = effective != (existing or (None,) * 6)
        if existing is not None and not changed:
            self.next_row = None
            return
        self.connection.state[wellness_date] = effective
        self.connection.synced_at[wellness_date] = self.connection.clock
        if changed:
            self.connection.last_metric_change_at[wellness_date] = self.connection.clock
        self.next_row = (changed,)

    def fetchone(self):
        return self.next_row

    def fetchall(self):
        return []


class FakeConnection:
    def __init__(self):
        self.state = {}
        self.synced_at = {}
        self.last_metric_change_at = {}
        self.clock = 0
        self.cursor_instance = FakeCursor(self)
        self.commits = 0

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        self.commits += 1


def make_pipeline(records):
    pipeline = TrainingDataPipeline.__new__(TrainingDataPipeline)
    pipeline.athlete_id = "athlete"
    pipeline.db_conn = FakeConnection()
    pipeline.icu_client = types.SimpleNamespace(_get=lambda *_args, **_kwargs: records)
    pipeline.encoder = None
    return pipeline


class FakeActivityCursor:
    def __init__(self, connection):
        self.connection = connection
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=()):
        if "INSERT INTO training_metrics" in query:
            activity_id = params[0]
            row = self.connection.activities.setdefault(activity_id, {})
            row.update(activity_date=params[1], is_deleted=False)
        elif "SELECT activity_id" in query and "FROM training_metrics" in query:
            self.rows = [
                (activity_id,)
                for activity_id, row in self.connection.activities.items()
                if not row.get("is_deleted", False)
            ]
        elif "UPDATE training_metrics" in query:
            for activity_id in params[0]:
                self.connection.activities[activity_id]["is_deleted"] = True
        elif "UPDATE activity_events" in query:
            self.connection.deleted_events.update(params[0])
        elif "DELETE FROM pending_input" in query:
            self.connection.deleted_pending.update(params[0])
        elif "FROM injury_logs" in query:
            self.rows = []

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class FakeActivityConnection:
    def __init__(self, activities):
        self.activities = activities
        self.deleted_events = set()
        self.deleted_pending = set()
        self.cursor_instance = FakeActivityCursor(self)
        self.commits = 0

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        self.commits += 1


def make_activity_pipeline(remote_activities, local_activities):
    pipeline = TrainingDataPipeline.__new__(TrainingDataPipeline)
    pipeline.athlete_id = "athlete"
    pipeline.db_conn = FakeActivityConnection(local_activities)
    pipeline.icu_client = types.SimpleNamespace(
        get_activities=lambda **_kwargs: remote_activities,
        get_activity=lambda _activity_id: None,
    )
    pipeline.encoder = None
    pipeline.generate_embeddings = False
    pipeline.sync_daily_wellness = lambda *_args: None
    return pipeline


def activity(activity_id):
    return {
        "id": activity_id,
        "start_date_local": date.today().isoformat(),
        "name": f"Activity {activity_id}",
    }


def test_activity_sync_upserts_normal_records_without_reconciliation_lookup():
    pipeline = make_activity_pipeline(
        [activity("active")],
        {"active": {"activity_date": date.today(), "is_deleted": False}},
    )
    looked_up = []
    pipeline.icu_client.get_activity = lambda activity_id: looked_up.append(activity_id)

    pipeline.sync_activities(days_back=1)

    assert pipeline.db_conn.activities["active"]["is_deleted"] is False
    assert looked_up == []


def test_confirmed_activity_deletion_is_soft_and_closes_pending_notifications():
    pipeline = make_activity_pipeline(
        [activity("other")],
        {"deleted": {"activity_date": date.today(), "is_deleted": False}},
    )
    pipeline.db_conn.deleted_events = set()
    pipeline.db_conn.deleted_pending = set()

    looked_up = []

    def lookup(activity_id):
        assert activity_id == "deleted"
        looked_up.append(activity_id)
        raise IntervalsAPIError("not found", status_code=404)

    pipeline.icu_client.get_activity = lookup
    pipeline.sync_activities(days_back=1)
    pipeline.sync_activities(days_back=1)

    assert pipeline.db_conn.activities["deleted"]["is_deleted"] is True
    assert pipeline.db_conn.deleted_events == {"deleted"}
    assert pipeline.db_conn.deleted_pending == {"deleted"}
    assert looked_up == ["deleted"]


def test_restored_activity_upsert_reactivates_soft_deleted_record():
    pipeline = make_activity_pipeline(
        [activity("restored")],
        {"restored": {"activity_date": date.today(), "is_deleted": True}},
    )

    pipeline.sync_activities(days_back=1)

    assert pipeline.db_conn.activities["restored"]["is_deleted"] is False


def test_empty_or_failed_remote_responses_never_delete_local_records():
    local = {"kept": {"activity_date": date.today(), "is_deleted": False}}
    pipeline = make_activity_pipeline([], local)
    pipeline.sync_activities(days_back=1)
    assert pipeline.db_conn.activities["kept"]["is_deleted"] is False

    pipeline.icu_client.get_activities = lambda **_kwargs: (_ for _ in ()).throw(
        IntervalsAPIError("service unavailable", status_code=503)
    )
    with pytest.raises(IntervalsAPIError):
        pipeline.sync_activities(days_back=1)
    assert pipeline.db_conn.activities["kept"]["is_deleted"] is False


def test_failed_per_id_lookup_aborts_deletion_reconciliation():
    pipeline = make_activity_pipeline(
        [activity("other")],
        {"kept": {"activity_date": date.today(), "is_deleted": False}},
    )
    pipeline.icu_client.get_activity = lambda _activity_id: (_ for _ in ()).throw(
        IntervalsAPIError("service unavailable", status_code=503)
    )

    pipeline.sync_activities(days_back=1)

    assert pipeline.db_conn.activities["kept"]["is_deleted"] is False


def test_missing_empty_partial_and_late_arriving_records(capsys):
    day = date(2026, 12, 14)
    pipeline = make_pipeline([
        {"id": "2026-12-14", "steps": None},
        {"id": "2026-12-15", "steps": 100, "restingHR": None,
         "sleepSecs": 27000, "sleepScore": 80, "avgSleepingHR": 48},
    ])

    assert pipeline.sync_daily_wellness(date(2026, 12, 13), date(2026, 12, 15)) == 2
    output = capsys.readouterr().out
    assert "2026-12-13: missing" in output
    assert "2026-12-14: empty" in output
    assert "2026-12-15: partial" in output
    assert "Requesting daily wellness range 2026-12-13 to 2026-12-15" in output
    assert "synced=2, changed=1, unchanged=1" in output
    assert day not in pipeline.db_conn.last_metric_change_at
    assert date(2026, 12, 13) not in pipeline.db_conn.state

    pipeline.icu_client._get = lambda *_args, **_kwargs: [
        {"id": "2026-12-14", "steps": 5000, "restingHR": 52,
         "sleepSecs": 28000, "sleepScore": 85, "avgSleepingHR": 47},
    ]
    assert pipeline.sync_daily_wellness(date(2026, 12, 13), date(2026, 12, 14)) == 1
    output = capsys.readouterr().out
    assert "2026-12-13: missing" in output
    assert "2026-12-14: populated" in output
    assert "metrics=changed" in output
    assert pipeline.db_conn.state[day] == (None, 5000, 52, 28000, 85, 47)
    assert day in pipeline.db_conn.last_metric_change_at


def test_null_values_preserve_existing_metrics_and_optional_weight(capsys):
    day = date(2026, 12, 15)
    pipeline = make_pipeline([
        {"id": "2026-12-15", "steps": 100, "restingHR": 50,
         "sleepSecs": 28000, "sleepScore": 85, "avgSleepingHR": 47,
         "weight": None},
    ])
    pipeline.sync_daily_wellness(day, day)
    first_change = pipeline.db_conn.last_metric_change_at[day]
    first_sync = pipeline.db_conn.synced_at[day]
    assert "2026-12-15: populated" in capsys.readouterr().out

    pipeline.icu_client._get = lambda *_args, **_kwargs: [
        {"id": "2026-12-15", "steps": 100, "restingHR": None,
         "sleepSecs": 28000, "sleepScore": 85, "avgSleepingHR": 47,
         "weight": None},
    ]
    pipeline.sync_daily_wellness(day, day)
    output = capsys.readouterr().out

    assert "2026-12-15: partial" in output
    assert "present_fields=steps,sleep_seconds,sleep_score,avg_sleep_hr" in output
    assert "metrics=unchanged" in output
    assert pipeline.db_conn.state[day] == (None, 100, 50, 28000, 85, 47)
    assert pipeline.db_conn.last_metric_change_at[day] == first_change
    assert pipeline.db_conn.synced_at[day] > first_sync


def test_empty_record_is_unchanged(capsys):
    pipeline = make_pipeline([{"id": "2026-12-15"}])
    pipeline.sync_daily_wellness(date(2026, 12, 15), date(2026, 12, 15))
    pipeline.icu_client._get = lambda *_args, **_kwargs: [{"id": "2026-12-15"}]
    pipeline.sync_daily_wellness(date(2026, 12, 15), date(2026, 12, 15))
    output = capsys.readouterr().out
    assert "2026-12-15: empty" in output
    assert "metrics=unchanged" in output
    assert date(2026, 12, 15) not in pipeline.db_conn.last_metric_change_at


def test_weight_only_record_is_partial(capsys):
    pipeline = make_pipeline([
        {"id": "2026-12-15", "weight": 75.5},
    ])
    pipeline.sync_daily_wellness(date(2026, 12, 15), date(2026, 12, 15))
    output = capsys.readouterr().out
    assert "2026-12-15: partial" in output
    assert "present_fields=weight_kg" in output


def test_zero_values_are_present_and_diagnostics_do_not_log_values(capsys):
    pipeline = make_pipeline([{"id": "2026-12-15", "steps": 0, "weight": 98765.4321}])
    pipeline.sync_daily_wellness(date(2026, 12, 15), date(2026, 12, 15))
    output = capsys.readouterr().out
    assert "present_fields=weight_kg,steps" in output
    assert "98765.4321" not in output
    assert pipeline.db_conn.state[date(2026, 12, 15)][:2] == (98765.4321, 0)


def test_bad_response_and_duplicate_dates_fail_without_syncing(capsys):
    day = date(2026, 12, 15)
    pipeline = make_pipeline({"unexpected": "response"})
    with pytest.raises(ValueError, match="invalid wellness list"):
        pipeline.sync_daily_wellness(day, day)
    assert "Requesting daily wellness range 2026-12-15 to 2026-12-15" in capsys.readouterr().out
    pipeline.icu_client._get = lambda *_args, **_kwargs: [{"id": str(day)}, {"id": str(day)}]
    with pytest.raises(ValueError, match="duplicate wellness date"):
        pipeline.sync_daily_wellness(day, day)
    assert pipeline.db_conn.state == {}
    assert pipeline.db_conn.commits == 0


def test_invalid_records_are_counted_without_logging_payload(capsys):
    day = date(2026, 12, 15)
    pipeline = make_pipeline([None, {"id": "secret-value"}])
    assert pipeline.sync_daily_wellness(day, day) == 0
    output = capsys.readouterr().out
    assert "invalid=2" in output
    assert "2026-12-15: missing; present_fields=none" in output
    assert "secret-value" not in output


def test_failed_commit_does_not_log_success(capsys):
    day = date(2026, 12, 15)
    pipeline = make_pipeline([{"id": str(day), "steps": 500}])

    def fail_commit():
        raise RuntimeError("commit failed")

    pipeline.db_conn.commit = fail_commit
    with pytest.raises(RuntimeError, match="commit failed"):
        pipeline.sync_daily_wellness(day, day)
    output = capsys.readouterr().out
    assert "Requesting daily wellness range" in output
    assert "metrics=changed" not in output
    assert "synced=" not in output


def test_sync_does_not_load_embedding_model_without_pending_rows(capsys):
    pipeline = TrainingDataPipeline.__new__(TrainingDataPipeline)
    pipeline.db_conn = FakeConnection()
    pipeline.encoder = None

    pipeline._generate_pending_embeddings()

    output = capsys.readouterr().out
    assert "No pending embeddings to compute." in output
    assert "Loading local embedding model" not in output


def test_pipeline_construction_defers_embedding_model(monkeypatch):
    monkeypatch.setattr("sync_pipeline.IntervalsClient", lambda **kwargs: object())
    monkeypatch.setattr(TrainingDataPipeline, "_connect_with_fallback", lambda *args: FakeConnection())

    def fail_if_loaded(name):
        raise AssertionError("Embedding model loaded during initialization")

    monkeypatch.setitem(sys.modules, "sentence_transformers", types.SimpleNamespace(SentenceTransformer=fail_if_loaded))
    pipeline = TrainingDataPipeline("athlete", "key", "db")
    assert pipeline.generate_embeddings is True
    assert pipeline.encoder is None


def test_pending_embeddings_load_model_once(monkeypatch):
    pipeline = TrainingDataPipeline.__new__(TrainingDataPipeline)
    pipeline.db_conn = FakeConnection()
    pipeline.encoder = None
    cursor = pipeline.db_conn.cursor_instance
    cursor.fetchall = lambda: [(1, "note")]
    updates = []
    cursor.execute = lambda query, params=(): updates.append((query, params))
    models = []

    class Encoder:
        def __init__(self, name):
            models.append(name)

        def encode(self, text):
            return types.SimpleNamespace(tolist=lambda: [0.25])

    monkeypatch.setitem(sys.modules, "sentence_transformers", types.SimpleNamespace(SentenceTransformer=Encoder))
    pipeline._generate_pending_embeddings()
    pipeline._generate_pending_embeddings()

    assert models == ["all-MiniLM-L6-v2"]
    assert [params for query, params in updates if query.startswith("UPDATE")] == [
        ("[0.25]", 1), ("[0.25]", 1),
    ]


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("single_activity", [True, False])
def test_sync_respects_embedding_setting(enabled, single_activity):
    pipeline = make_activity_pipeline([activity("123")], {})
    pipeline.generate_embeddings = enabled
    pipeline.icu_client.get_activity = lambda _: activity("123")
    calls = []
    pipeline._generate_pending_embeddings = lambda: calls.append(True)

    if single_activity:
        pipeline.sync_activity("123")
    else:
        pipeline.sync_activities(days_back=1)

    assert calls == ([True] if enabled else [])
