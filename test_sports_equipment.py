import importlib.util
import sqlite3
import sys
import types
from pathlib import Path

import pytest

from test_wellness_sync import TrainingDataPipeline


class Cursor:
    def __init__(self, db):
        self.cursor = db.cursor()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.cursor.close()

    def execute(self, query, params=()):
        if "INSERT INTO activity_coaching_metrics" in query:
            return
        self.cursor.execute(query.replace("%s", "?"), params)

    def fetchone(self):
        return self.cursor.fetchone()

    def fetchall(self):
        return self.cursor.fetchall()


class Connection:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE training_metrics (
                activity_id TEXT PRIMARY KEY, activity_date TEXT, activity_name TEXT,
                activity_type TEXT, distance_meters REAL, moving_time_seconds REAL,
                elevation_gain_meters REAL, calories REAL, rpe REAL, feel REAL,
                icu_load REAL, average_hr REAL, fitness_ctl REAL, fatigue_atl REAL,
                form_tsb REAL, elapsed_time_seconds REAL, total_elevation_loss_meters REAL,
                average_speed_mps REAL, max_hr_bpm INTEGER, recording_device TEXT,
                intervals_gear_id TEXT, is_deleted BOOLEAN
            );
            CREATE TABLE injury_logs (
                id INTEGER PRIMARY KEY, activity_id TEXT, log_date TEXT,
                log_type TEXT, original_text TEXT
            );
            CREATE TABLE sports_equipment (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, model TEXT, usage_type TEXT,
                status TEXT NOT NULL DEFAULT 'active', intervals_gear_id TEXT UNIQUE
            );
            CREATE TABLE activity_equipment (
                activity_id TEXT PRIMARY KEY REFERENCES training_metrics(activity_id),
                equipment_id INTEGER REFERENCES sports_equipment(id)
            );
            CREATE TABLE activity_equipment_feedback (
                activity_id TEXT PRIMARY KEY REFERENCES training_metrics(activity_id),
                discomfort INTEGER, location TEXT, context TEXT, terrain TEXT, intensity TEXT
            );
        """)

    def cursor(self):
        return Cursor(self.db)

    def commit(self):
        self.db.commit()


@pytest.fixture
def store(monkeypatch):
    extras = types.ModuleType("psycopg2.extras")
    extras.RealDictCursor = object
    monkeypatch.setitem(sys.modules, "psycopg2.extras", extras)
    spec = importlib.util.spec_from_file_location("equipment_memory_test", Path(__file__).with_name("agent_memory.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    connection = Connection()
    memory = module.SupabaseAgentMemory.__new__(module.SupabaseAgentMemory)
    memory._cursor = connection.cursor
    pipeline = TrainingDataPipeline.__new__(TrainingDataPipeline)
    pipeline.db_conn = connection
    return memory, pipeline, connection.db


def activity(identifier, **extra):
    return {"id": identifier, "start_date_local": "2026-01-02", "name": identifier, **extra}


def test_sync_and_manual_corrections_preserve_imported_ids_and_notes(store):
    memory, pipeline, db = store
    pipeline._store_activities([activity("a", gear={"id": "upstream-1"}, distance=5000,
                                         moving_time=1800, description="existing note")])
    first = memory.create_equipment("Pair A", "Model A", "road", "upstream-1")
    second = memory.create_equipment("Pair B")
    assert memory.equipment_report([first["id"]])["equipment"][0]["distance_meters"] == 5000

    memory.assign_equipment("a", second["id"])
    memory.assign_equipment("a", second["id"])
    pipeline._store_activities([activity("a", gear=None)])
    pipeline._store_activities([activity("a", gear={"id": "upstream-2"})])
    assert db.execute("SELECT COUNT(*) FROM activity_equipment").fetchone()[0] == 1
    assert db.execute("SELECT intervals_gear_id FROM training_metrics").fetchone()[0] == "upstream-2"
    result = memory.equipment_report([first["id"], second["id"]])["equipment"]
    assert result[0]["activities"] == 0
    assert result[1]["activities"] == 1
    assert result[1]["activities_detail"][0]["notes"] == ["existing note"]
    assert result[1]["activities_detail"][0]["assignment_source"] == "manual"
    assert memory.set_equipment_status(second["id"], "retired")["status"] == "retired"
    assert memory.equipment_report([second["id"]])["equipment"][0]["distance_meters"] == 5000
    memory.update_equipment(first["id"], model="Revised", intervals_gear_id="upstream-2")
    memory.clear_equipment_assignment("a")
    assert all(item["activities"] == 0 for item in memory.equipment_report()["equipment"])
    pipeline._store_activities([activity("a", gear={"id": "upstream-2"})])
    assert all(item["activities"] == 0 for item in memory.equipment_report()["equipment"])
    memory.assign_equipment("a", first["id"])
    assert memory.equipment_report([first["id"]])["equipment"][0]["activities"] == 1


def test_feedback_zero_missing_partial_updates_and_group_samples(store):
    memory, pipeline, db = store
    pipeline._store_activities([
        activity("a", distance=5000, moving_time=1200),
        activity("b", distance=10000, moving_time=3600),
        activity("c"),
    ])
    pair = memory.create_equipment("Pair")["id"]
    for identifier in ("a", "b", "c"):
        memory.assign_equipment(identifier, pair)
    memory.save_equipment_feedback("a", discomfort=0, terrain="road", intensity="easy")
    memory.save_equipment_feedback("a", location="foot")
    memory.save_equipment_feedback("b", discomfort=6, terrain="trail", intensity="hard")
    result = memory.equipment_report([pair])["equipment"][0]
    assert (result["activities"], result["distance_meters"], result["distance_observations"]) == (3, 15000, 2)
    assert (result["discomfort_observations"], result["no_discomfort_observations"], result["mean_discomfort"]) == (2, 1, 3)
    assert {group["group"]: group["discomfort_observations"] for group in result["breakdowns"]["duration"]} == {
        "<30 min": 1, ">=60 min": 1, "unknown": 0,
    }
    assert next(row for row in result["activities_detail"] if row["activity_id"] == "a")["location"] == "foot"
    db.execute("UPDATE training_metrics SET is_deleted = true WHERE activity_id = 'b'")
    assert memory.equipment_report([pair])["equipment"][0]["activities"] == 2


def test_unknown_ids_invalid_feedback_and_unknown_gear_are_not_guessed(store):
    memory, pipeline, _db = store
    pipeline._store_activities([activity("a", gear={"id": "unknown"})])
    pair = memory.create_equipment("Pair")["id"]
    assert memory.equipment_report([pair])["equipment"][0]["activities"] == 0
    with pytest.raises(ValueError):
        memory.assign_equipment("missing", pair)
    with pytest.raises(ValueError):
        memory.assign_equipment("a", 999)
    for value in (-1, 11, True):
        with pytest.raises(ValueError):
            memory.save_equipment_feedback("a", discomfort=value)
    with pytest.raises(ValueError):
        memory.save_equipment_feedback("a")
    with pytest.raises(ValueError):
        memory.equipment_report([999])
    memory.create_equipment("Other", intervals_gear_id="duplicate")
    with pytest.raises(ValueError):
        memory.create_equipment("Duplicate", intervals_gear_id="duplicate")
