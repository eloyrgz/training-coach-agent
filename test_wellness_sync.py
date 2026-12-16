import sys
import types
from datetime import date


intervals_module = types.ModuleType("intervals_icu_client")


class IntervalsClient:
    pass


class IntervalsAPIError(Exception):
    pass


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
    def __init__(self, state):
        self.state = state
        self.next_row = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=()):
        if "FROM injury_logs" in query:
            return
        if "FROM daily_wellness" in query:
            self.next_row = self.state.get(params[0])
            return

        wellness_date = params[0]
        incoming = params[1:7]
        existing = self.state.get(wellness_date)
        effective = tuple(
            incoming_value if incoming_value is not None else existing_value
            for incoming_value, existing_value in zip(incoming, existing or (None,) * 6)
        )
        self.state[wellness_date] = effective

    def fetchone(self):
        return self.next_row

    def fetchall(self):
        return []


class FakeConnection:
    def __init__(self):
        self.state = {}
        self.cursor_instance = FakeCursor(self.state)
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


def test_missing_empty_partial_and_late_arriving_records(capsys):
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

    pipeline.icu_client._get = lambda *_args, **_kwargs: [
        {"id": "2026-12-14", "steps": 5000, "restingHR": 52,
         "sleepSecs": 28000, "sleepScore": 85, "avgSleepingHR": 47},
    ]
    assert pipeline.sync_daily_wellness(date(2026, 12, 13), date(2026, 12, 14)) == 1
    output = capsys.readouterr().out
    assert "2026-12-13: missing" in output
    assert "2026-12-14: populated" in output
    assert "metrics=changed" in output


def test_null_values_preserve_existing_metrics_and_optional_weight(capsys):
    pipeline = make_pipeline([
        {"id": "2026-12-15", "steps": 100, "restingHR": 50,
         "sleepSecs": 28000, "sleepScore": 85, "avgSleepingHR": 47,
         "weight": None},
    ])
    pipeline.sync_daily_wellness(date(2026, 12, 15), date(2026, 12, 15))

    pipeline.icu_client._get = lambda *_args, **_kwargs: [
        {"id": "2026-12-15", "steps": 100, "restingHR": None,
         "sleepSecs": 28000, "sleepScore": 85, "avgSleepingHR": 47,
         "weight": None},
    ]
    pipeline.sync_daily_wellness(date(2026, 12, 15), date(2026, 12, 15))
    output = capsys.readouterr().out

    assert "2026-12-15: populated" in output
    assert "present_fields=steps,resting_hr,sleep_seconds,sleep_score,avg_sleep_hr" in output
    assert "metrics=unchanged" in output


def test_empty_record_is_unchanged(capsys):
    pipeline = make_pipeline([{"id": "2026-12-15"}])
    pipeline.sync_daily_wellness(date(2026, 12, 15), date(2026, 12, 15))
    pipeline.icu_client._get = lambda *_args, **_kwargs: [{"id": "2026-12-15"}]
    pipeline.sync_daily_wellness(date(2026, 12, 15), date(2026, 12, 15))
    output = capsys.readouterr().out
    assert "2026-12-15: empty" in output
    assert "metrics=unchanged" in output


def test_weight_only_record_is_partial(capsys):
    pipeline = make_pipeline([
        {"id": "2026-12-15", "weight": 75.5},
    ])
    pipeline.sync_daily_wellness(date(2026, 12, 15), date(2026, 12, 15))
    output = capsys.readouterr().out
    assert "2026-12-15: partial" in output
    assert "present_fields=weight_kg" in output


def test_sync_does_not_load_embedding_model_without_pending_rows(capsys):
    pipeline = TrainingDataPipeline.__new__(TrainingDataPipeline)
    pipeline.db_conn = FakeConnection()
    pipeline.encoder = None

    pipeline._generate_pending_embeddings()

    output = capsys.readouterr().out
    assert "No pending embeddings to compute." in output
    assert "Loading local embedding model" not in output
