import sys
import sqlite3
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
        assert query.count("%s") == len(params)
        for field in ("sleep_quality", "hrv", "spo2"):
            assert f"COALESCE(EXCLUDED.{field}, daily_wellness.{field})" in query
        wellness_date = params[0]
        incoming = params[1:10]
        existing = self.connection.state.get(wellness_date)
        effective = tuple(
            incoming_value if incoming_value is not None else existing_value
            for incoming_value, existing_value in zip(incoming, existing or (None,) * 9)
        )
        changed = effective != (existing or (None,) * 9)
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


def test_activity_sync_preserves_both_note_fields_and_invalidates_only_edits():
    pipeline = make_activity_pipeline([], {})
    notes = {}

    class NoteCursor(FakeActivityCursor):
        def execute(self, query, params=()):
            if "SELECT id, original_text FROM injury_logs" in query:
                row = notes.get(tuple(params))
                self.rows = [(row["id"], row["text"])] if row else []
            elif "INSERT INTO injury_logs" in query:
                activity_id, note_date, log_type, text = params
                notes[(activity_id, log_type)] = {
                    "id": len(notes) + 1, "date": note_date, "text": text, "embedding": "vector",
                }
            elif "UPDATE injury_logs" in query:
                text, _, note_date, row_id, _, _ = params
                row = next(item for item in notes.values() if item["id"] == row_id)
                if row["text"] != text:
                    row["embedding"] = None
                row.update(text=text, date=note_date)
            else:
                super().execute(query, params)

    pipeline.db_conn.cursor_instance = NoteCursor(pipeline.db_conn)
    record = {**activity("123"), "developer_text": "  original  ", "description": "separate description"}
    pipeline._store_activities([record])
    assert notes[("123", "workout_note")]["text"] == "  original  "
    assert notes[("123", "workout_description")]["text"] == "separate description"
    pipeline._store_activities([record])
    assert notes[("123", "workout_note")]["embedding"] == "vector"
    pipeline._store_activities([{**record, "developer_text": "edited"}])
    assert notes[("123", "workout_note")]["embedding"] is None
    assert notes[("123", "workout_description")]["embedding"] == "vector"


class SqliteActivityCursor:
    def __init__(self, connection, owner):
        self.owner = owner
        self.cursor = connection.cursor()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.cursor.close()

    def execute(self, query, params=()):
        if "INSERT INTO activity_coaching_metrics" in query:
            import json

            (
                activity_id, *values,
            ) = params
            existing = self.owner.coaching_metrics.setdefault(activity_id, {})
            fields = {
                "average_power_watts": 0,
                "weighted_average_power_watts": 1,
                "average_cadence": 2,
                "average_stride_meters": 4,
                "lthr_bpm": 5,
                "intensity_pct": 8,
                "trimp": 9,
                "hr_recovery_60s_bpm": 10,
            }
            is_new = not existing
            original = dict(existing)
            for field, index in fields.items():
                value = values[index]
                if value is not None:
                    existing[field] = value
            existing["cadence_unit"] = values[3]
            existing["activity_source"] = values[6]
            existing["power_meter_name"] = values[7]
            provenance = json.loads(values[13])
            zones = json.loads(values[11])
            if is_new or provenance["endpoint"] == "activity_detail":
                existing["zone_context"] = zones
            existing["derived_metric_version"] = values[12]
            existing["provenance"] = provenance
            existing["quality_flags"] = json.loads(values[14])
            self._rowcount = int(is_new or existing != original)
            return
        self.cursor.execute(query.replace("%s", "?"), params)

    def fetchone(self):
        return self.cursor.fetchone()

    @property
    def rowcount(self):
        return getattr(self, "_rowcount", self.cursor.rowcount)


class SqliteActivityConnection:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("""
            CREATE TABLE training_metrics (
                activity_id TEXT PRIMARY KEY, activity_date TEXT, activity_name TEXT,
                activity_type TEXT, distance_meters REAL, moving_time_seconds REAL,
                elapsed_time_seconds INTEGER, elevation_gain_meters REAL,
                total_elevation_loss_meters REAL, average_speed_mps REAL,
                max_hr_bpm INTEGER, recording_device TEXT, calories REAL, rpe REAL, feel REAL,
                icu_load REAL, average_hr REAL, fitness_ctl REAL, fatigue_atl REAL,
                form_tsb REAL, intervals_gear_id TEXT, is_deleted BOOLEAN, unrelated TEXT
            )
        """)
        self.coaching_metrics = {}
        self.db.row_factory = sqlite3.Row

    def cursor(self):
        return SqliteActivityCursor(self.db, self)

    def commit(self):
        self.db.commit()


def stored_activity(pipeline):
    return dict(pipeline.db_conn.db.execute("SELECT * FROM training_metrics").fetchone())


def test_activity_upsert_preserves_omitted_values_and_refreshes_edits():
    pipeline = make_activity_pipeline([], {})
    pipeline.db_conn = SqliteActivityConnection()
    initial = {
        **activity("123"), "type": "Run", "distance": 10000, "moving_time": 3000,
        "elapsed_time": 3300, "total_elevation_gain": 100,
        "total_elevation_loss": 85, "average_speed": 3.2, "max_heartrate": 185,
        "device_name": "Device A",
        "calories": 500, "icu_rpe": 7, "feel": 2,
        "icu_training_load": 80, "average_hr": 140, "icu_ctl": 50, "icu_atl": 40,
    }
    pipeline._store_activities([initial])
    pipeline.db_conn.db.execute("UPDATE training_metrics SET unrelated = 'keep'")

    edited = {
        "id": "123", "start_date_local": "2026-01-02", "type": "Ride",
        "distance": 20000, "moving_time": 3600, "total_elevation_gain": 250,
        "icu_ctl": 55,
    }
    pipeline._store_activities([edited])
    result = stored_activity(pipeline)
    assert tuple(result[key] for key in (
        "activity_date", "activity_type", "distance_meters", "moving_time_seconds",
        "elapsed_time_seconds", "elevation_gain_meters", "total_elevation_loss_meters",
        "average_speed_mps", "max_hr_bpm", "recording_device",
        "fitness_ctl", "fatigue_atl", "form_tsb",
    )) == ("2026-01-02", "Ride", 20000, 3600, 3300, 250, 85, 3.2, 185, "Device A", 55, 40, 15)
    assert tuple(result[key] for key in (
        "activity_name", "calories", "rpe", "feel", "icu_load", "average_hr", "unrelated",
    )) == ("Activity 123", 500, 7, 2, 80, 140, "keep")

    pipeline._store_activities([edited])
    assert stored_activity(pipeline) == result
    assert pipeline.db_conn.db.execute("SELECT COUNT(*) FROM training_metrics").fetchone()[0] == 1


def test_activity_upsert_distinguishes_zero_null_and_missing_aliases():
    pipeline = make_activity_pipeline([], {})
    pipeline.db_conn = SqliteActivityConnection()
    pipeline._store_activities([{
        **activity("123"), "distance": 100, "moving_time": 20,
        "total_elevation_gain": 10, "icu_rpe": 7, "feel": 3,
        "average_hr": 130, "icu_ctl": 50, "icu_atl": 40,
        "elapsed_time": 30, "total_elevation_loss": 9,
        "average_speed": 5, "max_heartrate": 160, "device_name": "Device A",
    }])
    pipeline._store_activities([{
        **activity("123"), "distance": 0, "moving_time": 0,
        "total_elevation_gain": 0, "icu_rpe": 0, "rpe": 8, "feel": None,
        "average_hr": 0, "average_heartrate": 150, "icu_ctl": 0,
        "elapsed_time": 0, "total_elevation_loss": 0, "average_speed": 0,
        "max_heartrate": 0, "device_name": "",
    }])
    result = stored_activity(pipeline)
    assert tuple(result[key] for key in (
        "distance_meters", "moving_time_seconds", "elevation_gain_meters", "rpe",
        "feel", "average_hr", "fitness_ctl", "fatigue_atl", "form_tsb",
        "elapsed_time_seconds", "total_elevation_loss_meters", "average_speed_mps",
        "max_hr_bpm", "recording_device",
    )) == (0, 0, 0, 0, 3, 0, 0, 40, -40, 0, 0, 0, 0, "")

    pipeline._store_activities([{
        **activity("123"), "name": None, "icu_rpe": None, "icu_atl": None,
        "distance": None, "elapsed_time": None, "total_elevation_loss": None,
        "average_speed": None, "max_heartrate": None, "device_name": None,
    }])
    result = stored_activity(pipeline)
    assert result["activity_name"] is None
    assert result["rpe"] == 0
    assert result["fatigue_atl"] == 40
    assert result["form_tsb"] == -40
    assert result["distance_meters"] == 0
    assert tuple(result[key] for key in (
        "elapsed_time_seconds", "total_elevation_loss_meters",
        "average_speed_mps", "max_hr_bpm", "recording_device",
    )) == (0, 0, 0, 0, "")

    pipeline._store_activities([{
        **activity("123"), "icu_rpe": None, "rpe": 5,
        "average_hr": None, "average_heartrate": 120,
    }])
    result = stored_activity(pipeline)
    assert result["rpe"] == 5
    assert result["average_hr"] == 120


def test_activity_insert_does_not_invent_missing_metrics():
    pipeline = make_activity_pipeline([], {})
    pipeline.db_conn = SqliteActivityConnection()
    pipeline._store_activities([activity("123")])
    result = stored_activity(pipeline)
    assert result["distance_meters"] is None
    assert result["moving_time_seconds"] is None
    assert result["elevation_gain_meters"] is None
    assert result["elapsed_time_seconds"] is None
    assert result["total_elevation_loss_meters"] is None
    assert result["average_speed_mps"] is None
    assert result["max_hr_bpm"] is None
    assert result["recording_device"] is None


def test_activity_metric_backfill_only_fills_missing_columns():
    pipeline = make_activity_pipeline([], {})
    pipeline.db_conn = SqliteActivityConnection()
    pipeline.db_conn.db.execute("""
        INSERT INTO training_metrics (
            activity_id, activity_date, activity_name, activity_type,
            distance_meters, moving_time_seconds, elevation_gain_meters,
            total_elevation_loss_meters, max_hr_bpm, recording_device, is_deleted
        ) VALUES ('123', '2026-01-02', 'Keep name', 'Run', 5000, 1800, 20, 0, 170, 'Saved device', false)
    """)
    response = {
        "id": "123", "elapsed_time": 1900, "total_elevation_loss": 55,
        "average_speed": 2.8, "max_heartrate": 185, "device_name": "New device",
    }
    ranges = []
    pipeline.icu_client.get_activities = lambda **kwargs: (ranges.append(kwargs) or [response])

    assert pipeline.backfill_activity_coaching_metrics(date(2026, 1, 1), date(2026, 1, 31)) == 1
    row = stored_activity(pipeline)
    assert tuple(row[key] for key in (
        "activity_name", "distance_meters", "total_elevation_loss_meters",
        "elapsed_time_seconds", "average_speed_mps", "max_hr_bpm", "recording_device",
    )) == ("Keep name", 5000, 0, 1900, 2.8, 170, "Saved device")
    assert ranges == [{"oldest": "2026-01-01", "newest": "2026-01-31"}]

    response.update(elapsed_time=2000, total_elevation_loss=60, average_speed=3.0)
    assert pipeline.backfill_activity_coaching_metrics(date(2026, 1, 1), date(2026, 1, 31)) == 0
    assert stored_activity(pipeline) == row
    assert pipeline.db_conn.db.execute(
        "SELECT COUNT(*) FROM training_metrics"
    ).fetchone()[0] == 1


def test_activity_metric_sync_stores_provenance_zones_and_is_idempotent():
    pipeline = make_activity_pipeline([], {})
    pipeline.db_conn = SqliteActivityConnection()
    source = {
        **activity("123"),
        "type": "Run",
        "average_cadence": 82,
        "icu_average_watts": 210,
        "icu_weighted_avg_watts": 225,
        "lthr": 165,
        "source": "GARMIN_CONNECT",
        "power_meter": "Example meter",
        "has_heartrate": True,
        "device_watts": True,
        "icu_hrr": {"hrr": 18},
        "icu_hr_zones": [120, 140],
        "icu_hr_zone_times": [600, 400],
    }

    pipeline._store_activities([source])
    first = dict(pipeline.db_conn.coaching_metrics["123"])
    assert first["average_cadence"] == 164
    assert first["average_power_watts"] == 210
    assert first["weighted_average_power_watts"] == 225
    assert first["lthr_bpm"] == 165
    assert first["activity_source"] == "GARMIN_CONNECT"
    assert first["power_meter_name"] == "Example meter"
    assert first["cadence_unit"] == "steps_per_minute"
    assert first["hr_recovery_60s_bpm"] == 18
    assert first["zone_context"]["heart_rate"][1]["upper_boundary"] == 140
    assert first["quality_flags"]["heart_rate_sensor_reliability"] == "unknown"
    assert first["quality_flags"]["heart_rate_available"] is True

    pipeline._store_activities([source])
    assert pipeline.db_conn.coaching_metrics["123"] == first


def test_detail_backfill_is_opt_in_and_does_not_fetch_streams_by_default():
    pipeline = make_activity_pipeline([], {})
    pipeline.db_conn = SqliteActivityConnection()
    source = {"id": "123", "elapsed_time": 1900}
    pipeline.icu_client.get_activities = lambda **_kwargs: [source]
    detail_calls = []
    pipeline.icu_client.get_activity = lambda activity_id: (
        detail_calls.append(activity_id)
        or {"id": activity_id, "type": "Run", "icu_hrr": {"hrr": 20},
            "icu_hr_zones": [130], "icu_hr_zone_times": [300]}
    )

    pipeline.backfill_activity_coaching_metrics(date(2026, 1, 1), date(2026, 1, 2))
    assert detail_calls == []
    pipeline.backfill_activity_coaching_metrics(
        date(2026, 1, 1), date(2026, 1, 2), include_detail=True
    )
    assert detail_calls == ["123"]
    assert pipeline.db_conn.coaching_metrics["123"]["zone_context"]["heart_rate"][0]["upper_boundary"] == 130


def test_activity_upsert_preserves_null_metrics_and_form_without_both_inputs():
    pipeline = make_activity_pipeline([], {})
    pipeline.db_conn = SqliteActivityConnection()
    pipeline._store_activities([{
        **activity("123"), "type": "Run", "distance": 100, "moving_time": 50,
        "total_elevation_gain": 10, "calories": 20, "icu_rpe": 7, "feel": 2,
        "icu_training_load": 30, "average_hr": 130, "icu_ctl": 40,
    }])
    pipeline.db_conn.db.execute("UPDATE training_metrics SET form_tsb = 8")
    pipeline._store_activities([{
        **activity("123"), "type": None, "distance": None, "moving_time": None,
        "total_elevation_gain": None, "calories": None, "icu_rpe": None,
        "feel": None, "icu_training_load": None, "average_hr": None, "icu_ctl": 45,
    }])
    result = stored_activity(pipeline)
    assert tuple(result[key] for key in (
        "activity_type", "distance_meters", "moving_time_seconds", "elevation_gain_meters",
        "calories", "rpe", "feel", "icu_load", "average_hr", "fitness_ctl", "form_tsb",
    )) == ("Run", 100, 50, 10, 20, 7, 2, 30, 130, 45, 8)

    pipeline._store_activities([{**activity("123"), "icu_atl": 35}])
    assert stored_activity(pipeline)["form_tsb"] == 10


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
    assert pipeline.db_conn.state[day] == (None, 5000, 52, 28000, 85, 47, None, None, None)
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
    assert pipeline.db_conn.state[day] == (None, 100, 50, 28000, 85, 47, None, None, None)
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


def test_suunto_metrics_sync_null_zero_and_repeat(capsys):
    day = date(2026, 12, 15)
    pipeline = make_pipeline([{
        "id": str(day), "sleepQuality": 2, "hrv": 42.5, "spO2": 97.2,
    }])
    assert pipeline.sync_daily_wellness(day, day) == 1
    assert pipeline.db_conn.state[day][6:] == (2, 42.5, 97.2)
    first_change = pipeline.db_conn.last_metric_change_at[day]
    pipeline.icu_client._get = lambda *_args, **_kwargs: [{
        "id": str(day), "sleepQuality": None, "spO2": None,
    }]
    pipeline.sync_daily_wellness(day, day)
    assert pipeline.db_conn.state[day][6:] == (2, 42.5, 97.2)
    assert pipeline.db_conn.last_metric_change_at[day] == first_change
    pipeline.icu_client._get = lambda *_args, **_kwargs: [{
        "id": str(day), "sleepQuality": 0, "hrv": 0, "spO2": 0,
    }]
    pipeline.sync_daily_wellness(day, day)
    change = pipeline.db_conn.last_metric_change_at[day]
    pipeline.sync_daily_wellness(day, day)
    assert pipeline.db_conn.state[day][6:] == (0, 0, 0)
    assert pipeline.db_conn.last_metric_change_at[day] == change
    assert len(pipeline.db_conn.state) == 1
    assert "present_fields=sleep_quality,hrv,spo2" in capsys.readouterr().out
    missing_day = date(2026, 12, 16)
    pipeline.icu_client._get = lambda *_args, **_kwargs: [{"id": str(missing_day), "hrv": None}]
    pipeline.sync_daily_wellness(missing_day, missing_day)
    assert pipeline.db_conn.state[missing_day][6:] == (None, None, None)


@pytest.mark.parametrize("group_by,expected_groups", [
    ("day", 3), ("week", 2), ("month", 2),
])
def test_query_wellness_new_metrics_and_null_aware_aggregates(monkeypatch, group_by, expected_groups):
    from decimal import Decimal

    extras = types.ModuleType("psycopg2.extras")
    extras.RealDictCursor = object
    monkeypatch.setitem(sys.modules, "psycopg2.extras", extras)
    from agent_memory import SupabaseAgentMemory

    memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
    rows = {
        "2026-01-31": {"sleep_quality": 2, "hrv": Decimal("42.5"), "spo2": None, "steps": 500},
        "2026-02-01": {"sleep_quality": 0, "hrv": None, "spo2": Decimal("97.5"), "steps": 0},
        "2026-02-02": {"sleep_quality": None, "hrv": Decimal("0"), "spo2": None, "steps": None},
    }
    monkeypatch.setattr(memory, "_fetch_daily_wellness", lambda *_args: rows)
    result = memory.query_wellness("2026-01-31", "2026-02-02", ["sleep_quality", "hrv", "spo2", "steps"], group_by)
    assert result["units"] == {"sleep_quality": "level", "hrv": "ms", "spo2": "%", "steps": "steps"}
    assert result["records"][0]["hrv"] == 42.5
    assert result["records"][1]["sleep_quality"] == 0
    assert result["summary"]["hrv"] == {"avg": 21.25, "min": 0.0, "max": 42.5, "days_with_data": 2}
    assert result["summary"]["spo2"] == {"avg": 97.5, "min": 97.5, "max": 97.5, "days_with_data": 1}
    assert result["summary"]["steps"]["avg"] == 250
    assert len(result["groups"]) == expected_groups
    empty_group = result["groups"][0 if group_by == "month" else -1]["metrics"]["spo2"]
    assert empty_group["days_with_data"] == 0
    assert empty_group["avg"] is None
    for row in rows.values():
        row.update(weight_kg=None, resting_hr=None, sleep_seconds=None, sleep_score=None, avg_sleep_hr=None)
    all_metrics = memory.query_wellness("2026-01-31", "2026-02-02")
    assert all_metrics["records"][0]["steps"] == 500
    assert all_metrics["records"][0]["sleep_seconds"] is None
    assert all_metrics["records"][0]["sleep_quality"] == 2


def test_weekly_recap_displays_new_metrics_without_fabricating_values():
    from weekly_recap_email import build_weekly_recap_email, summarize_activities

    start = date(2026, 12, 14)
    html, text = build_weekly_recap_email(start, date(2026, 12, 20), [], summarize_activities([]), {}, {
        "2026-12-14": {"sleep_quality": 0, "hrv": 42.5, "spo2": None},
        "2026-12-15": {"spo2": 97.5},
    })
    assert "calidad del sueño 0 · HRV (rMSSD) 42.5 ms · SpO2 — %" in text
    assert "Lunes · Calidad del sueño: 0 · HRV (rMSSD): 42,5 ms" in html
    assert "Martes · SpO2: 97,5 %" in html
    assert "Lunes · SpO2" not in html


def test_mcp_query_wellness_registers_and_forwards(monkeypatch):
    import importlib.util
    from pathlib import Path

    class FakeMCP:
        def __init__(self, _name):
            self.tools = {}

        def tool(self):
            def register(func):
                self.tools[func.__name__] = func
                return func
            return register

    fastmcp = types.ModuleType("mcp.server.fastmcp")
    fastmcp.FastMCP = FakeMCP
    monkeypatch.setitem(sys.modules, "mcp", types.ModuleType("mcp"))
    monkeypatch.setitem(sys.modules, "mcp.server", types.ModuleType("mcp.server"))
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fastmcp)
    monkeypatch.setitem(sys.modules, "plan_tools", types.ModuleType("plan_tools"))
    forwarded = []
    coach = types.ModuleType("coach_tools")
    coach.query_wellness = types.SimpleNamespace(invoke=lambda args: forwarded.append(args) or {"records": []})
    coach.memory = types.SimpleNamespace()
    monkeypatch.setitem(sys.modules, "coach_tools", coach)
    spec = importlib.util.spec_from_file_location("wellness_mcp_test", Path(__file__).with_name("mcp_server.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.server.tools["query_wellness"]("2026-01-01", "2026-01-31", ["hrv", "spo2"], "week") == {"records": []}
    assert forwarded == [{
        "start_date": "2026-01-01", "end_date": "2026-01-31",
        "metrics": ["hrv", "spo2"], "group_by": "week",
    }]
    assert {"search_running_workouts", "get_running_workout_details"} <= module.server.tools.keys()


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
        ("[0.25]", 1, "note"), ("[0.25]", 1, "note"),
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
