import os
import re
import sys
import json
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from threading import Lock

import psycopg2
from psycopg2.extras import RealDictCursor
from equipment_analysis import summarize_equipment

WELLNESS_METRICS = {
    "weight_kg": "kg",
    "steps": "steps",
    "resting_hr": "bpm",
    "sleep_seconds": "seconds",
    "sleep_score": "score",
    "avg_sleep_hr": "bpm",
    "sleep_quality": "level",
    "hrv": "ms",
    "spo2": "%",
}

_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SupabaseAgentMemory:
    def __init__(self):
        print("Initializing Agent Memory connected to Supabase Production...")
        self._db_uri = next(
            (
                os.getenv(name)
                for name in ("SUPABASE_POOLER_DB_URI", "SUPABASE_DB_URI")
                if os.getenv(name)
            ),
            None,
        )
        if not self._db_uri:
            print("❌ Error: No database URI found (checked: SUPABASE_POOLER_DB_URI, SUPABASE_DB_URI).")
            sys.exit(1)
        self.conn = self._new_connection()
        self.encoder = None
        self._encoder_lock = Lock()

    def _new_connection(self):
        connection = psycopg2.connect(self._db_uri)
        connection.autocommit = True
        connection.cursor_factory = RealDictCursor
        return connection

    def _cursor(self):
        try:
            self.conn.cursor().execute("SELECT 1")
        except Exception:
            print("⚠️ DB connection lost — reconnecting...")
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = self._new_connection()
        return self.conn.cursor()

    def create_sports_goal(self, values: dict) -> dict:
        from psycopg2.extras import Json

        try:
            with self._cursor() as cur:
                cur.execute(
                    """INSERT INTO sports_goals
                       (title, goal_type, priority, target_date, target_metrics, notes)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       RETURNING *""",
                    (values["title"], values["goal_type"], values["priority"],
                     values["target_date"], Json(values["target_metrics"]), values["notes"]),
                )
                return dict(cur.fetchone())
        except psycopg2.errors.UniqueViolation as error:
            raise ValueError("A goal with this title and date already exists, including closed goals.") from error

    def update_sports_goal(self, goal_id: int, changes: dict) -> dict | None:
        from psycopg2.extras import Json

        allowed = {"title", "goal_type", "priority", "target_date", "target_metrics", "notes", "status"}
        if not changes or not changes.keys() <= allowed:
            raise ValueError("Invalid goal changes.")
        columns = list(changes)
        values = [Json(changes[key]) if key == "target_metrics" else changes[key] for key in columns]
        try:
            with self._cursor() as cur:
                cur.execute(
                    f"UPDATE sports_goals SET {', '.join(key + ' = %s' for key in columns)}, "
                    "updated_at = now() WHERE id = %s RETURNING *",
                    (*values, goal_id),
                )
                row = cur.fetchone()
                return dict(row) if row else None
        except psycopg2.errors.UniqueViolation as error:
            raise ValueError("A goal with this title and date already exists, including closed goals.") from error

    def list_sports_goals(self, include_closed: bool = False) -> list[dict]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM sports_goals WHERE (%s OR status = 'open') "
                "ORDER BY CASE priority WHEN 'principal' THEN 0 ELSE 1 END, "
                "target_date ASC NULLS LAST, id",
                (include_closed,),
            )
            return [dict(row) for row in cur.fetchall()]

    def get_sports_goal(self, goal_id: int) -> dict | None:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM sports_goals WHERE id = %s", (goal_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def link_sports_goal(self, goal_id: int, kind: str, reference: str | int) -> bool:
        schema = os.getenv("PLAN_GEN_SCHEMA", "plan_gen")
        if not _SAFE_IDENTIFIER.fullmatch(schema):
            raise ValueError("Invalid PLAN_GEN_SCHEMA.")
        if kind == "activity":
            query = """INSERT INTO sports_goal_activities (goal_id, activity_id)
                SELECT g.id, a.activity_id FROM sports_goals g
                JOIN training_metrics a ON a.activity_id = %s AND a.is_deleted = false
                WHERE g.id = %s AND g.status = 'open'
                ON CONFLICT DO NOTHING"""
        elif kind == "plan":
            query = f"""INSERT INTO sports_goal_plans (goal_id, plan_id)
                SELECT g.id, p.id FROM sports_goals g
                JOIN "{schema}".plan_instances p ON p.id = %s
                WHERE g.id = %s AND g.status = 'open'
                ON CONFLICT DO NOTHING"""
        else:
            raise ValueError("Invalid link kind.")
        with self._cursor() as cur:
            cur.execute(query, (reference, goal_id))
            if cur.rowcount:
                return True
            table, column = (("sports_goal_activities", "activity_id") if kind == "activity"
                             else ("sports_goal_plans", "plan_id"))
            source = ("training_metrics source ON source.activity_id = l.activity_id AND source.is_deleted = false"
                      if kind == "activity" else f'"{schema}".plan_instances source ON source.id = l.plan_id')
            cur.execute(
                f"SELECT EXISTS (SELECT 1 FROM {table} l JOIN sports_goals g ON g.id = l.goal_id "
                f"JOIN {source} "
                f"WHERE l.goal_id = %s AND l.{column} = %s AND g.status = 'open') AS linked",
                (goal_id, reference),
            )
            return cur.fetchone()["linked"]

    def get_sports_goal_evidence(self, goal_id: int) -> dict:
        schema = os.getenv("PLAN_GEN_SCHEMA", "plan_gen")
        if not _SAFE_IDENTIFIER.fullmatch(schema):
            raise ValueError("Invalid PLAN_GEN_SCHEMA.")
        with self._cursor() as cur:
            cur.execute(
                """SELECT l.activity_id, a.activity_date::text, a.activity_name, a.activity_type,
                          a.distance_meters, a.moving_time_seconds, a.elevation_gain_meters,
                          (a.activity_id IS NOT NULL) AS available
                   FROM sports_goal_activities l
                   LEFT JOIN training_metrics a ON a.activity_id = l.activity_id AND a.is_deleted = false
                   WHERE l.goal_id = %s ORDER BY a.activity_date DESC NULLS LAST, l.activity_id""",
                (goal_id,),
            )
            activities = [dict(row) for row in cur.fetchall()]
            cur.execute("SELECT plan_id FROM sports_goal_plans WHERE goal_id = %s ORDER BY plan_id", (goal_id,))
            ids = [row["plan_id"] for row in cur.fetchall()]
            if not ids:
                return {"activities": activities, "plans": []}
            cur.execute(
                f"""SELECT l.plan_id, p.athlete_label, p.race_distance_km,
                           p.available_weeks, p.target_weekly_hours, (p.id IS NOT NULL) AS available
                    FROM sports_goal_plans l LEFT JOIN "{schema}".plan_instances p ON p.id = l.plan_id
                    WHERE l.goal_id = %s ORDER BY l.plan_id""",
                (goal_id,),
            )
            plans = [dict(row) for row in cur.fetchall()]
        return {"activities": activities, "plans": plans}

    def unlink_sports_goal(self, goal_id: int, kind: str, reference: str | int) -> bool:
        if kind == "activity":
            table, column = "sports_goal_activities", "activity_id"
        elif kind == "plan":
            table, column = "sports_goal_plans", "plan_id"
        else:
            raise ValueError("Invalid link kind.")
        with self._cursor() as cur:
            cur.execute(
                f"DELETE FROM {table} WHERE goal_id = %s AND {column} = %s",
                (goal_id, reference),
            )
            return cur.rowcount > 0

    def encode(self, text: str) -> list[float]:
        if self.encoder is None:
            with self._encoder_lock:
                if self.encoder is None:
                    from sentence_transformers import SentenceTransformer

                    self.encoder = SentenceTransformer("all-MiniLM-L6-v2")
        return self.encoder.encode(text).tolist()

    def search_notes(self, query, start_date=None, end_date=None, note_type=None,
                     activity_id=None, limit=10, *, active_only=False):
        from note_search import search

        return search(self.conn, query, start_date, end_date, note_type, activity_id, limit,
                      active_only=active_only)

    def semantic_search(
        self,
        table: str,
        embedding_column: str,
        text_query: str,
        select_columns: str,
        threshold: float = 0.3,
        limit: int = 3,
        extra_where: str | None = None,
    ) -> list[dict]:
        for identifier in (table, embedding_column):
            if not _SAFE_IDENTIFIER.match(identifier):
                raise ValueError(f"Unsafe SQL identifier: {identifier!r}")

        query_vector = self.encode(text_query)
        where_extra = f" AND {extra_where}" if extra_where else ""
        query = f"""
        SELECT
            {select_columns},
            (1 - ({embedding_column} <=> %s::vector)) as similarity
        FROM {table}
        WHERE (1 - ({embedding_column} <=> %s::vector)) >= %s{where_extra}
        ORDER BY similarity DESC
        LIMIT %s;
        """
        try:
            with self._cursor() as cur:
                cur.execute(query, (str(query_vector), str(query_vector), threshold, limit))
                return [dict(row) for row in cur.fetchall()]
        except Exception as error:
            print(f"⚠️ Error during vector search on Supabase: {error}")
            return []

    def get_injury_context(self, user_query: str, threshold: float = 0.3, limit: int = 3):
        """Return note context without loading an embedding model in the agent."""
        rows = self.search_notes(user_query, limit=limit, active_only=True)["results"]
        return [
            {
                "date": row["note_date"] or "N/A",
                "text": row["text"],
                **({"similarity": round(float(row["similarity"]), 3)}
                   if "similarity" in row else {}),
            }
            for row in rows
            if "similarity" not in row or float(row["similarity"]) >= threshold
        ]

    def get_latest_metrics(self):
        """Returns the most recent physiological training metrics from production DB"""
        query = """
        SELECT 
            m.activity_name, m.activity_type, m.distance_meters,
            m.moving_time_seconds, m.elapsed_time_seconds, m.elevation_gain_meters,
            m.total_elevation_loss_meters, m.average_speed_mps, m.max_hr_bpm,
            m.recording_device, m.rpe, m.icu_load, m.fitness_ctl, m.fatigue_atl, m.form_tsb,
            coaching.average_power_watts, coaching.weighted_average_power_watts,
            coaching.average_cadence, coaching.cadence_unit, coaching.average_stride_meters,
            coaching.lthr_bpm, coaching.activity_source, coaching.power_meter_name,
            coaching.intensity_pct, coaching.trimp, coaching.hr_recovery_60s_bpm,
            coaching.zone_context, coaching.derived_metric_version,
            coaching.provenance, coaching.quality_flags
        FROM training_metrics m
        LEFT JOIN activity_coaching_metrics coaching ON coaching.activity_id = m.activity_id
        WHERE m.is_deleted = false
        ORDER BY m.activity_date DESC
        LIMIT 1;
        """
        try:
            with self._cursor() as cur:
                cur.execute(query)
                row = cur.fetchone()
                return dict(row) if row else None
        except Exception as e:
            print(f"⚠️ Error fetching latest metrics from Supabase: {e}")
            return None

    def claim_weekly_recap(self, week_start: date) -> bool:
        """Claim one recap, allowing failed or abandoned work to be retried."""
        try:
            with self._cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO weekly_recaps (week_start, status, attempts, claimed_at)
                    VALUES (%s, 'processing', 1, now())
                    ON CONFLICT (week_start) DO NOTHING
                    RETURNING week_start;
                    """,
                    (week_start,),
                )
                claimed = cursor.fetchone() is not None
                if not claimed:
                    cursor.execute(
                        """
                        UPDATE weekly_recaps
                        SET status = 'processing', attempts = attempts + 1,
                            claimed_at = now(), updated_at = now(), last_error = NULL
                        WHERE week_start = %s
                            AND status <> 'sent'
                            AND (status = 'failed' OR claimed_at < now() - interval '20 minutes')
                        RETURNING week_start;
                        """,
                        (week_start,),
                    )
                    claimed = cursor.fetchone() is not None
                self.conn.commit()
                return claimed
        except Exception:
            self.conn.rollback()
            raise

    def set_weekly_recap_content(self, week_start: date, content: str) -> None:
        try:
            with self._cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE weekly_recaps
                    SET content = %s, updated_at = now()
                    WHERE week_start = %s AND status = 'processing';
                    """,
                    (content, week_start),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("Weekly recap claim was lost before content was saved")
                self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def complete_weekly_recap(self, week_start: date, provider_message_id: str) -> bool:
        try:
            with self._cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE weekly_recaps
                    SET status = 'sent', provider_message_id = %s, sent_at = now(),
                        updated_at = now(), last_error = NULL
                    WHERE week_start = %s AND status = 'processing';
                    """,
                    (provider_message_id, week_start),
                )
                completed = cursor.rowcount == 1
                self.conn.commit()
                return completed
        except Exception:
            self.conn.rollback()
            raise

    def fail_weekly_recap(self, week_start: date, error: str) -> None:
        try:
            with self._cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE weekly_recaps
                    SET status = 'failed', last_error = %s, updated_at = now()
                    WHERE week_start = %s AND status = 'processing';
                    """,
                    (error[:2000], week_start),
                )
                self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def get_activity_by_id(self, activity_id: str):
        """Return one synced activity using its Intervals.icu ID."""
        query = """
        SELECT
            m.activity_id, m.activity_date::text, m.activity_name, m.activity_type,
            m.distance_meters, m.moving_time_seconds, m.elapsed_time_seconds,
            m.elevation_gain_meters, m.total_elevation_loss_meters, m.average_speed_mps,
            m.max_hr_bpm, m.recording_device, m.calories, m.rpe, m.icu_load,
            m.fitness_ctl, m.fatigue_atl, m.form_tsb,
            coaching.average_power_watts, coaching.weighted_average_power_watts,
            coaching.average_cadence, coaching.cadence_unit, coaching.average_stride_meters,
            coaching.lthr_bpm, coaching.activity_source, coaching.power_meter_name,
            coaching.intensity_pct, coaching.trimp, coaching.hr_recovery_60s_bpm,
            coaching.zone_context, coaching.derived_metric_version,
            coaching.provenance, coaching.quality_flags
        FROM training_metrics m
        LEFT JOIN activity_coaching_metrics coaching ON coaching.activity_id = m.activity_id
        WHERE m.activity_id = %s AND m.is_deleted = false
        LIMIT 1;
        """
        try:
            with self._cursor() as cursor:
                cursor.execute(query, (activity_id,))
                row = cursor.fetchone()
                return dict(row) if row else None
        except Exception as e:
            print(f"⚠️ Error fetching activity {activity_id}: {e}")
            return None

    def create_schedule_proposal(self, proposal: dict) -> dict:
        with self._cursor() as cursor:
            cursor.execute(
                """
                UPDATE adaptive_training_proposals
                SET status = 'expired', updated_at = now()
                WHERE actor_id = %s AND status = 'pending' AND expires_at <= now();
                """,
                (proposal["actor_id"],),
            )
            cursor.execute(
                """
                INSERT INTO adaptive_training_proposals (
                    proposal_id, actor_id, start_date, end_date, snapshot_hash,
                    snapshot_events, changes, context, review_context, expires_at
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb,
                    %s::jsonb, %s::jsonb, %s::timestamptz
                )
                RETURNING proposal_id, actor_id, start_date, end_date, status, created_at, expires_at;
                """,
                (
                    proposal["proposal_id"], proposal["actor_id"], proposal["start_date"],
                    proposal["end_date"], proposal["snapshot_hash"],
                    json.dumps(proposal["snapshot_events"]), json.dumps(proposal["changes"]),
                    json.dumps(proposal["context"]), json.dumps(proposal["review_context"]),
                    proposal["expires_at"],
                ),
            )
            return dict(cursor.fetchone())

    def get_pending_schedule_proposal(self, actor_id: int, since: datetime):
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT proposal_id, actor_id, start_date, end_date, status,
                       snapshot_events, changes, context, review_context,
                       created_at, expires_at
                FROM adaptive_training_proposals
                WHERE actor_id = %s AND status = 'pending'
                    AND expires_at > now() AND created_at >= %s
                ORDER BY created_at DESC
                LIMIT 1;
                """,
                (actor_id, since),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_open_schedule_proposal(self, actor_id: int):
        with self._cursor() as cursor:
            cursor.execute(
                """
                UPDATE adaptive_training_proposals
                SET status = 'expired', updated_at = now()
                WHERE actor_id = %s AND status = 'pending' AND expires_at <= now();
                """,
                (actor_id,),
            )
            cursor.execute(
                """
                SELECT proposal_id, status
                FROM adaptive_training_proposals
                WHERE actor_id = %s
                    AND status IN ('pending', 'applying', 'partial_failure')
                ORDER BY created_at DESC
                LIMIT 1;
                """,
                (actor_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_schedule_proposal(self, proposal_id: str, actor_id: int):
        with self._cursor() as cursor:
            cursor.execute(
                """
                UPDATE adaptive_training_proposals
                SET status = 'expired', updated_at = now()
                WHERE proposal_id = %s AND actor_id = %s
                    AND status = 'pending' AND expires_at <= now();
                """,
                (proposal_id, actor_id),
            )
            cursor.execute(
                """
                SELECT proposal_id, actor_id, start_date, end_date, status,
                       snapshot_hash, snapshot_events, changes, context,
                       review_context, result, created_at, expires_at
                FROM adaptive_training_proposals
                WHERE proposal_id = %s AND actor_id = %s;
                """,
                (proposal_id, actor_id),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def claim_schedule_proposal(self, proposal_id: str, actor_id: int):
        with self._cursor() as cursor:
            cursor.execute(
                """
                UPDATE adaptive_training_proposals
                SET status = 'applying', approved_at = COALESCE(approved_at, now()),
                    updated_at = now()
                WHERE proposal_id = %s AND actor_id = %s
                    AND status IN ('pending', 'partial_failure')
                    AND (status = 'partial_failure' OR expires_at > now())
                RETURNING proposal_id, actor_id, start_date, end_date, status,
                          snapshot_hash, snapshot_events, changes, context,
                          review_context, result, created_at, expires_at;
                """,
                (proposal_id, actor_id),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def finish_schedule_proposal(
        self, proposal_id: str, actor_id: int, status: str, result: dict
    ) -> bool:
        allowed = {"applied", "partial_failure", "conflict", "expired"}
        if status not in allowed:
            raise ValueError("Invalid adaptive proposal status.")
        with self._cursor() as cursor:
            cursor.execute(
                """
                UPDATE adaptive_training_proposals
                SET status = %s, result = %s::jsonb, updated_at = now()
                WHERE proposal_id = %s AND actor_id = %s AND status = 'applying'
                RETURNING proposal_id;
                """,
                (status, json.dumps(result), proposal_id, actor_id),
            )
            return cursor.fetchone() is not None

    def get_activities_without_events(self, days_back: int = 2) -> list[str]:
        """Return recent qualifying activities that have not been notified yet."""
        query = """
        SELECT metric.activity_id
        FROM training_metrics AS metric
        WHERE metric.activity_date::date >= CURRENT_DATE - %s
            AND metric.is_deleted = false
            AND metric.moving_time_seconds >= 300
            AND metric.rpe IS NULL
            AND NOT EXISTS (
                SELECT 1
                FROM activity_events AS event
                WHERE event.activity_id = metric.activity_id
            )
        ORDER BY metric.activity_date DESC;
        """
        try:
            with self._cursor() as cursor:
                cursor.execute(query, (max(1, days_back),))
                return [row["activity_id"] for row in cursor.fetchall()]
        except Exception as e:
            print(f"⚠️ Error finding unnotified activities: {e}")
            return []

    def enqueue_activity_event(self, activity_id: str) -> bool | None:
        """Insert a notification event; return False for duplicates and None on DB errors."""
        try:
            with self._cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO activity_events (activity_id)
                    SELECT %s
                    WHERE NOT EXISTS (
                        SELECT 1 FROM training_metrics
                        WHERE activity_id = %s AND is_deleted = true
                    )
                    ON CONFLICT (activity_id) DO NOTHING
                    RETURNING activity_id;
                    """,
                    (activity_id, activity_id),
                )
                inserted = cursor.fetchone() is not None
                self.conn.commit()
                return inserted
        except Exception as e:
            print(f"⚠️ Error enqueueing activity {activity_id}: {e}")
            self.conn.rollback()
            return None

    def claim_next_activity_event(self):
        """Atomically claim one due event, recovering work left processing after a crash."""
        query = """
        WITH next_event AS (
            SELECT event.activity_id
            FROM activity_events AS event
            WHERE event.attempts < 8
              AND NOT EXISTS (
                  SELECT 1 FROM training_metrics AS metric
                  WHERE metric.activity_id = event.activity_id
                    AND metric.is_deleted = true
              )
              AND ((
                status IN ('queued', 'failed')
                AND scheduled_at <= now()
            ) OR (
                status = 'processing'
                AND updated_at < now() - interval '5 minutes'
            ))
            ORDER BY scheduled_at, created_at
            FOR UPDATE SKIP LOCKED
            LIMIT 1
        )
        UPDATE activity_events AS event
        SET status = 'processing', attempts = event.attempts + 1, updated_at = now()
        FROM next_event
        WHERE event.activity_id = next_event.activity_id
        RETURNING event.activity_id, event.attempts;
        """
        try:
            with self._cursor() as cursor:
                cursor.execute(query)
                row = cursor.fetchone()
                self.conn.commit()
                return dict(row) if row else None
        except Exception as e:
            print(f"⚠️ Error claiming activity notification: {e}")
            self.conn.rollback()
            return None

    def complete_activity_event(
        self,
        activity_id: str,
        status: str,
        summary: str | None = None,
        chat_id: int | None = None,
        message_id: int | None = None,
    ) -> bool:
        """Persist a terminal or delivered state for a claimed event."""
        if status not in ("awaiting_feedback", "done"):
            raise ValueError("Invalid completed activity event status")
        try:
            with self._cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE activity_events
                    SET status = %s, summary = %s, tg_chat_id = %s,
                        tg_message_id = %s, last_error = NULL, updated_at = now()
                    WHERE activity_id = %s AND status = 'processing';
                    """,
                    (status, summary, chat_id, message_id, activity_id),
                )
                updated = cursor.rowcount == 1
                self.conn.commit()
                return updated
        except Exception as e:
            print(f"⚠️ Error completing activity notification {activity_id}: {e}")
            self.conn.rollback()
            return False

    def retry_activity_event(self, activity_id: str, error: str, delay_seconds: int = 60) -> bool:
        """Schedule another attempt, stopping after eight total claims."""
        try:
            with self._cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE activity_events
                    SET status = CASE WHEN attempts < 8 THEN 'queued' ELSE 'failed' END,
                        scheduled_at = now() + (%s * interval '1 second'),
                        last_error = %s, updated_at = now()
                    WHERE activity_id = %s AND status = 'processing';
                    """,
                    (max(1, delay_seconds), error[:1000], activity_id),
                )
                updated = cursor.rowcount == 1
                self.conn.commit()
                return updated
        except Exception as e:
            print(f"⚠️ Error scheduling retry for activity {activity_id}: {e}")
            self.conn.rollback()
            return False

    def set_pending_input(self, chat_id: int, activity_id: str, expires_at) -> bool:
        """Set the activity that the chat's next text message should annotate."""
        try:
            with self._cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO pending_input (chat_id, activity_id, expires_at)
                    SELECT %s, %s, %s
                    WHERE EXISTS (
                        SELECT 1
                        FROM activity_events
                        WHERE activity_id = %s AND status = 'awaiting_feedback'
                    )
                    ON CONFLICT (chat_id) DO UPDATE SET
                        activity_id = EXCLUDED.activity_id,
                        expires_at = EXCLUDED.expires_at,
                        created_at = now();
                    """,
                    (chat_id, activity_id, expires_at, activity_id),
                )
                if cursor.rowcount != 1:
                    return False
                self.conn.commit()
                return True
        except Exception as e:
            print(f"⚠️ Error setting pending input for chat {chat_id}: {e}")
            self.conn.rollback()
            return False

    def get_pending_input(self, chat_id: int):
        """Return an unexpired pending activity for a chat, removing expired state."""
        try:
            with self._cursor() as cursor:
                cursor.execute(
                    "DELETE FROM pending_input WHERE chat_id = %s AND expires_at <= now();",
                    (chat_id,),
                )
                cursor.execute(
                    """
                    SELECT activity_id, expecting
                    FROM pending_input
                    WHERE chat_id = %s AND expires_at > now();
                    """,
                    (chat_id,),
                )
                row = cursor.fetchone()
                self.conn.commit()
                return dict(row) if row else None
        except Exception as e:
            print(f"⚠️ Error fetching pending input for chat {chat_id}: {e}")
            self.conn.rollback()
            return None

    def clear_pending_input(self, chat_id: int) -> bool:
        """Clear pending note state for one chat."""
        try:
            with self._cursor() as cursor:
                cursor.execute("DELETE FROM pending_input WHERE chat_id = %s;", (chat_id,))
                self.conn.commit()
                return True
        except Exception as e:
            print(f"⚠️ Error clearing pending input for chat {chat_id}: {e}")
            self.conn.rollback()
            return False

    def save_activity_note(self, activity_id: str, note: str) -> bool:
        """Save a note on the notification event for an exact activity ID."""
        try:
            with self._cursor() as cursor:
                cursor.execute(
                    "UPDATE activity_events SET note = %s, updated_at = now() WHERE activity_id = %s AND status = 'awaiting_feedback';",
                    (note, activity_id),
                )
                saved = cursor.rowcount == 1
                self.conn.commit()
                return saved
        except Exception as e:
            print(f"⚠️ Error saving note for activity {activity_id}: {e}")
            self.conn.rollback()
            return False

    _SORT_COLUMNS = {
        "date": "activity_date",
        "distance": "distance_meters",
        "duration": "moving_time_seconds",
        "elevation": "elevation_gain_meters",
        "load": "icu_load",
    }

    def get_recent_activities(self, limit: int = 10, sort_by: str = "date"):
        """Returns the N most recent training activities with full metrics"""
        sort_column = self._SORT_COLUMNS.get(sort_by, "activity_date")
        query = f"""
        SELECT
            m.activity_id, m.activity_date::text, m.activity_name, m.activity_type,
            m.distance_meters, m.moving_time_seconds, m.elapsed_time_seconds,
            m.elevation_gain_meters, m.total_elevation_loss_meters, m.average_speed_mps,
            m.max_hr_bpm, m.recording_device, m.intervals_gear_id, m.calories,
            m.rpe, m.feel, m.icu_load, m.average_hr, m.fitness_ctl, m.fatigue_atl, m.form_tsb,
            coaching.average_power_watts, coaching.weighted_average_power_watts,
            coaching.average_cadence, coaching.cadence_unit, coaching.average_stride_meters,
            coaching.lthr_bpm, coaching.activity_source, coaching.power_meter_name,
            coaching.intensity_pct, coaching.trimp, coaching.hr_recovery_60s_bpm,
            coaching.zone_context, coaching.derived_metric_version,
            coaching.provenance, coaching.quality_flags
        FROM training_metrics m
        LEFT JOIN activity_coaching_metrics coaching ON coaching.activity_id = m.activity_id
        WHERE m.is_deleted = false
        ORDER BY {sort_column} DESC NULLS LAST
        LIMIT %s;
        """
        try:
            with self._cursor() as cur:
                cur.execute(query, (limit,))
                rows = cur.fetchall()
                return [dict(row) for row in rows]
        except Exception as e:
            print(f"⚠️ Error fetching recent activities from Supabase: {e}")
            return []

    def get_activities_in_range(self, start_date: str, end_date: str, activity_type: str | None = None, limit: int = 50, sort_by: str = "date"):
        """Returns activities within a date range, optionally filtered by sport type"""
        sort_column = self._SORT_COLUMNS.get(sort_by, "activity_date")
        base_query = f"""
        SELECT
            m.activity_id, m.activity_date::text, m.activity_name, m.activity_type,
            m.distance_meters, m.moving_time_seconds, m.elapsed_time_seconds,
            m.elevation_gain_meters, m.total_elevation_loss_meters, m.average_speed_mps,
            m.max_hr_bpm, m.recording_device, m.intervals_gear_id, m.calories,
            m.rpe, m.feel, m.icu_load, m.average_hr, m.fitness_ctl, m.fatigue_atl, m.form_tsb,
            coaching.average_power_watts, coaching.weighted_average_power_watts,
            coaching.average_cadence, coaching.cadence_unit, coaching.average_stride_meters,
            coaching.lthr_bpm, coaching.activity_source, coaching.power_meter_name,
            coaching.intensity_pct, coaching.trimp, coaching.hr_recovery_60s_bpm,
            coaching.zone_context, coaching.derived_metric_version,
            coaching.provenance, coaching.quality_flags
        FROM training_metrics m
        LEFT JOIN activity_coaching_metrics coaching ON coaching.activity_id = m.activity_id
        WHERE m.activity_date::date BETWEEN %s AND %s
            AND m.is_deleted = false
        """
        params: list = [start_date, end_date]
        if activity_type:
            base_query += " AND LOWER(activity_type) = LOWER(%s)"
            params.append(activity_type)
        base_query += f" ORDER BY {sort_column} DESC NULLS LAST LIMIT %s;"
        params.append(limit)
        try:
            with self._cursor() as cur:
                cur.execute(base_query, params)
                rows = cur.fetchall()
                return [dict(row) for row in rows]
        except Exception as e:
            print(f"⚠️ Error fetching activities in range from Supabase: {e}")
            return []

    def compare_longitudinal_performance(self, start_a: str, end_a: str, start_b: str, end_b: str, activity_type: str) -> dict:
        """Compare all stored, non-deleted activity summaries in two periods."""
        from longitudinal_analysis import compare_activity_summaries, validate_request

        validate_request(start_a, end_a, start_b, end_b, activity_type)
        query = """
        SELECT m.activity_id, m.activity_date::text, m.activity_name, m.activity_type,
               m.distance_meters, m.moving_time_seconds, m.elevation_gain_meters,
               m.average_speed_mps, m.average_hr,
               m.total_elevation_loss_meters, m.max_hr_bpm, m.icu_load,
               coaching.average_power_watts, coaching.weighted_average_power_watts,
               coaching.average_cadence, coaching.cadence_unit, coaching.average_stride_meters,
               coaching.lthr_bpm, coaching.activity_source, coaching.power_meter_name,
               coaching.intensity_pct, coaching.trimp, coaching.hr_recovery_60s_bpm,
               coaching.zone_context, coaching.derived_metric_version,
               coaching.provenance, coaching.quality_flags
        FROM training_metrics m
        LEFT JOIN activity_coaching_metrics coaching ON coaching.activity_id = m.activity_id
        WHERE m.activity_date::date BETWEEN %s AND %s
          AND m.activity_type = %s AND m.is_deleted = false
        ORDER BY m.activity_date, m.activity_id;
        """
        with self._cursor() as cur:
            cur.execute(query, (start_a, end_a, activity_type))
            rows_a = [dict(row) for row in cur.fetchall()]
            cur.execute(query, (start_b, end_b, activity_type))
            rows_b = [dict(row) for row in cur.fetchall()]
        return compare_activity_summaries(rows_a, rows_b, start_a, end_a, start_b, end_b, activity_type)

    def create_equipment(self, name, model=None, usage_type=None, intervals_gear_id=None):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Equipment name is required")
        for value in (model, usage_type, intervals_gear_id):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError("Optional equipment fields must be non-empty text")
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO sports_equipment (name, model, usage_type, intervals_gear_id)
                   VALUES (%s, %s, %s, %s) ON CONFLICT (intervals_gear_id) DO NOTHING
                   RETURNING id, name, model, usage_type, status, intervals_gear_id""",
                (name.strip(), model, usage_type, intervals_gear_id),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError("Intervals gear ID already belongs to another item")
            return dict(row)

    def update_equipment(self, equipment_id, name=None, model=None, usage_type=None, intervals_gear_id=None):
        fields = (name, model, usage_type, intervals_gear_id)
        if all(value is None for value in fields):
            raise ValueError("At least one equipment field is required")
        if any(value is not None and (not isinstance(value, str) or not value.strip()) for value in fields):
            raise ValueError("Equipment fields must be non-empty text")
        with self._cursor() as cur:
            cur.execute(
                """UPDATE sports_equipment SET
                   name = COALESCE(%s, name), model = COALESCE(%s, model),
                   usage_type = COALESCE(%s, usage_type),
                   intervals_gear_id = COALESCE(%s, intervals_gear_id)
                   WHERE id = %s
                   RETURNING id, name, model, usage_type, status, intervals_gear_id""",
                (*fields, equipment_id),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError("Equipment not found")
            return dict(row)

    def set_equipment_status(self, equipment_id, status):
        if status not in ("active", "retired"):
            raise ValueError("Status must be active or retired")
        with self._cursor() as cur:
            cur.execute(
                "UPDATE sports_equipment SET status = %s WHERE id = %s RETURNING id, name, status",
                (status, equipment_id),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError("Equipment not found")
            return dict(row)

    def assign_equipment(self, activity_id, equipment_id):
        if not isinstance(activity_id, str) or not activity_id.strip():
            raise ValueError("An activity ID is required")
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO activity_equipment (activity_id, equipment_id)
                   SELECT m.activity_id, e.id FROM training_metrics m
                   CROSS JOIN sports_equipment e
                   WHERE m.activity_id = %s AND m.is_deleted = false AND e.id = %s
                   ON CONFLICT (activity_id) DO UPDATE SET equipment_id = EXCLUDED.equipment_id
                   RETURNING activity_id, equipment_id""",
                (activity_id, equipment_id),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError("Activity or equipment not found")
            return dict(row)

    def clear_equipment_assignment(self, activity_id):
        if not isinstance(activity_id, str) or not activity_id.strip():
            raise ValueError("An activity ID is required")
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO activity_equipment (activity_id, equipment_id)
                   SELECT activity_id, NULL FROM training_metrics
                   WHERE activity_id = %s AND is_deleted = false
                   ON CONFLICT (activity_id) DO UPDATE SET equipment_id = NULL
                   RETURNING activity_id, equipment_id""",
                (activity_id,),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError("Activity not found")
            return dict(row)

    def save_equipment_feedback(self, activity_id, discomfort=None, location=None,
                                context=None, terrain=None, intensity=None):
        if not isinstance(activity_id, str) or not activity_id.strip():
            raise ValueError("An activity ID is required")
        if discomfort is not None and (type(discomfort) is not int or not 0 <= discomfort <= 10):
            raise ValueError("Discomfort must be an integer from 0 to 10")
        fields = (location, context, terrain, intensity)
        if any(value is not None and (not isinstance(value, str) or not value.strip()) for value in fields):
            raise ValueError("Feedback text fields must be non-empty")
        if discomfort is None and all(value is None for value in fields):
            raise ValueError("At least one feedback field is required")
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO activity_equipment_feedback
                   (activity_id, discomfort, location, context, terrain, intensity)
                   SELECT activity_id, %s, %s, %s, %s, %s FROM training_metrics
                   WHERE activity_id = %s AND is_deleted = false
                   ON CONFLICT (activity_id) DO UPDATE SET
                     discomfort = COALESCE(EXCLUDED.discomfort, activity_equipment_feedback.discomfort),
                     location = COALESCE(EXCLUDED.location, activity_equipment_feedback.location),
                     context = COALESCE(EXCLUDED.context, activity_equipment_feedback.context),
                     terrain = COALESCE(EXCLUDED.terrain, activity_equipment_feedback.terrain),
                     intensity = COALESCE(EXCLUDED.intensity, activity_equipment_feedback.intensity)
                   RETURNING activity_id, discomfort, location, context, terrain, intensity""",
                (discomfort, location, context, terrain, intensity, activity_id),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError("Activity not found")
            return dict(row)

    def equipment_report(self, equipment_ids=None):
        if equipment_ids is not None and (not equipment_ids or len(equipment_ids) > 50
                or any(type(value) is not int or value <= 0 for value in equipment_ids)):
            raise ValueError("Provide 1 to 50 equipment IDs")
        with self._cursor() as cur:
            query = "SELECT id, name, model, usage_type, status, intervals_gear_id FROM sports_equipment"
            params = ()
            if equipment_ids is not None:
                query += " WHERE id IN (" + ", ".join(["%s"] * len(equipment_ids)) + ")"
                params = tuple(equipment_ids)
            cur.execute(query + " ORDER BY id", params)
            equipment = [dict(row) for row in cur.fetchall()]
            if equipment_ids is not None and {row["id"] for row in equipment} != set(equipment_ids):
                raise ValueError("Equipment not found")
            if not equipment:
                return summarize_equipment([], [])
            ids = [row["id"] for row in equipment]
            placeholders = ", ".join(["%s"] * len(ids))
            cur.execute(
                """SELECT e.id AS equipment_id, m.activity_id, m.activity_date, m.activity_name,
                          m.activity_type, m.distance_meters, m.moving_time_seconds, m.rpe, m.feel,
                          m.intervals_gear_id, f.discomfort, f.location, f.context, f.terrain, f.intensity,
                          CASE WHEN a.activity_id IS NULL THEN 'intervals' ELSE 'manual' END AS assignment_source
                   FROM training_metrics m
                   LEFT JOIN activity_equipment a ON a.activity_id = m.activity_id
                   JOIN sports_equipment e ON e.id = a.equipment_id
                     OR (a.activity_id IS NULL AND e.intervals_gear_id = m.intervals_gear_id)
                   LEFT JOIN activity_equipment_feedback f ON f.activity_id = m.activity_id
                   WHERE m.is_deleted = false AND e.id IN (""" + placeholders + """)
                   ORDER BY m.activity_date DESC, m.activity_id""",
                tuple(ids),
            )
            activities = [dict(row) for row in cur.fetchall()]
            activity_ids = [row["activity_id"] for row in activities]
            notes = {}
            if activity_ids:
                placeholders = ", ".join(["%s"] * len(activity_ids))
                cur.execute(
                    "SELECT activity_id, original_text FROM injury_logs WHERE activity_id IN ("
                    + placeholders + ") ORDER BY id", tuple(activity_ids),
                )
                for note in cur.fetchall():
                    notes.setdefault(note["activity_id"], []).append(note["original_text"])
            for row in activities:
                row["notes"] = notes.get(row["activity_id"], [])
                for key, value in row.items():
                    if isinstance(value, Decimal):
                        row[key] = float(value)
                    elif isinstance(value, (date,)):
                        row[key] = value.isoformat()
            return summarize_equipment(equipment, activities)

    def get_weekly_load_trend(self, week_start: date, week_end: date, lookback_weeks: int = 5):
        """Return weekly activity volume and training-load trends through week_end."""
        trend_start = week_start - timedelta(weeks=max(1, lookback_weeks) - 1)
        query = """
        SELECT
            DATE_TRUNC('week', activity_date)::date::text AS week_start,
            COUNT(*) AS sessions,
            ROUND(COALESCE(SUM(moving_time_seconds), 0)::numeric / 3600.0, 2) AS hours,
            ROUND(SUM(distance_meters)::numeric / 1000.0, 1) AS distance_km,
            ROUND(SUM(icu_load)::numeric, 1) AS training_load,
            ROUND(AVG(fitness_ctl)::numeric, 1) AS avg_ctl,
            ROUND(AVG(fatigue_atl)::numeric, 1) AS avg_atl,
            ROUND(AVG(form_tsb)::numeric, 1) AS avg_tsb,
            ROUND(AVG(rpe)::numeric, 1) AS avg_rpe,
            (ARRAY_AGG(fitness_ctl ORDER BY activity_date DESC NULLS LAST)
                FILTER (WHERE fitness_ctl IS NOT NULL))[1] AS last_ctl,
            (ARRAY_AGG(fatigue_atl ORDER BY activity_date DESC NULLS LAST)
                FILTER (WHERE fatigue_atl IS NOT NULL))[1] AS last_atl,
            (ARRAY_AGG(form_tsb ORDER BY activity_date DESC NULLS LAST)
                FILTER (WHERE form_tsb IS NOT NULL))[1] AS last_tsb
        FROM training_metrics
        WHERE activity_date::date BETWEEN %s AND %s
            AND is_deleted = false
        GROUP BY 1
        ORDER BY 1;
        """
        try:
            with self._cursor() as cursor:
                cursor.execute(query, (trend_start, week_end))
                return [dict(row) for row in cursor.fetchall()]
        except Exception as error:
            print(f"⚠️ Error fetching weekly load trend: {error}")
            return []

    def get_operational_diagnostics_snapshot(self) -> dict:
        """Read bounded local database freshness and notification state without upstream calls."""
        snapshot = {
            "activity": {},
            "wellness": {},
            "notifications": {},
            "recaps": {},
            "webhook": {},
        }
        try:
            with self._cursor() as cursor:
                cursor.execute(
                    """
                    SELECT
                        (SELECT max(activity_date)
                         FROM training_metrics
                         WHERE is_deleted = false) AS latest_activity_date,
                        (SELECT count(*)
                         FROM activity_events
                         WHERE status = 'failed') AS notification_failed,
                        (SELECT count(*)
                         FROM activity_events
                         WHERE status = 'queued') AS notification_queued,
                        (SELECT count(*)
                         FROM activity_events
                         WHERE status = 'processing'
                           AND updated_at < now() - (%s * interval '1 minute')
                           ) AS notification_stale_processing,
                        (SELECT count(*)
                         FROM activity_events
                         WHERE status = 'processing') AS notification_processing,
                        (SELECT count(*)
                         FROM activity_events
                         WHERE tg_message_id IS NOT NULL
                            OR status = 'done') AS notification_sent_confirmations,
                        (SELECT last_error
                         FROM activity_events
                         WHERE last_error IS NOT NULL
                         ORDER BY updated_at DESC
                         LIMIT 1) AS notification_last_error,
                        (SELECT count(*)
                         FROM weekly_recaps
                         WHERE status = 'failed') AS recap_failed,
                        (SELECT count(*)
                         FROM weekly_recaps
                         WHERE status = 'sent') AS recap_sent,
                        (SELECT last_error
                         FROM weekly_recaps
                         WHERE last_error IS NOT NULL
                         ORDER BY updated_at DESC
                         LIMIT 1) AS recap_last_error;
                    """,
                    (
                        max(
                            1,
                            int(os.getenv("OPERATIONAL_STALE_PROCESSING_MINUTES", "10")),
                        ),
                    ),
                )
                row = cursor.fetchone()
                if row:
                    snapshot["notifications"] = {
                        "failed": row["notification_failed"],
                        "queued": row["notification_queued"],
                        "processing": row["notification_processing"],
                        "stale_processing": row["notification_stale_processing"],
                        "sent_confirmations": row["notification_sent_confirmations"],
                        "last_error": row["notification_last_error"],
                    }
                    snapshot["recaps"] = {
                        "failed": row["recap_failed"],
                        "sent": row["recap_sent"],
                        "last_error": row["recap_last_error"],
                    }
                    latest_activity_date = row["latest_activity_date"]
                    snapshot["activity"]["latest_activity_date"] = (
                        latest_activity_date.isoformat()
                        if isinstance(latest_activity_date, (date, datetime))
                        else latest_activity_date
                    )
                    if isinstance(latest_activity_date, datetime):
                        snapshot["activity"]["latest_synced_at"] = latest_activity_date
                    elif isinstance(latest_activity_date, date):
                        snapshot["activity"]["latest_synced_at"] = datetime.combine(
                            latest_activity_date, time.min, tzinfo=timezone.utc
                        )

                cursor.execute(
                    """
                    SELECT wellness_date, synced_at, last_metric_change_at,
                           weight_kg, steps, resting_hr, sleep_seconds, sleep_score,
                           avg_sleep_hr, sleep_quality, hrv, spo2
                    FROM daily_wellness
                    ORDER BY wellness_date DESC
                    LIMIT 1;
                    """
                )
                wellness_row = cursor.fetchone()
                if wellness_row:
                    field_names = (
                        "weight_kg", "steps", "resting_hr", "sleep_seconds",
                        "sleep_score", "avg_sleep_hr", "sleep_quality", "hrv", "spo2",
                    )
                    snapshot["wellness"] = {
                        "latest_wellness_date": wellness_row["wellness_date"].isoformat(),
                        "latest_synced_at": wellness_row["synced_at"],
                        "last_metric_change_at": wellness_row["last_metric_change_at"],
                        "present_fields": [
                            name for name in field_names
                            if wellness_row[name] is not None
                        ],
                    }
        except Exception as error:
            snapshot["activity"]["technical_error"] = str(error)
            snapshot["wellness"]["technical_error"] = str(error)
            snapshot["notifications"]["technical_error"] = str(error)
        snapshot["webhook"] = {
            "duplicates": 0,
            "ignored": 0,
        }
        return snapshot

    def get_daily_wellness(self, start_date: date, end_date: date) -> dict[str, dict]:
        """Return available daily wellness values keyed by their local date."""
        try:
            return self._fetch_daily_wellness(start_date, end_date)
        except Exception as error:
            print(f"⚠️ Error fetching daily wellness: {error}")
            return {}

    def _fetch_daily_wellness(self, start_date: date, end_date: date) -> dict[str, dict]:
        query = """
        SELECT
            wellness_date::text AS wellness_date, weight_kg, steps, resting_hr,
            sleep_seconds, sleep_score, avg_sleep_hr, sleep_quality, hrv, spo2
        FROM daily_wellness
        WHERE wellness_date BETWEEN %s AND %s
        ORDER BY wellness_date;
        """
        with self._cursor() as cursor:
            cursor.execute(query, (start_date, end_date))
            return {
                row["wellness_date"]: dict(row)
                for row in cursor.fetchall()
            }

    def query_wellness(
        self,
        start_date: str,
        end_date: str,
        metrics: list[str] | None = None,
        group_by: str = "day",
    ) -> dict:
        """Return raw wellness records and null-aware statistics without inference."""
        try:
            start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        except ValueError:
            raise ValueError("start_date and end_date must be valid YYYY-MM-DD dates.") from None
        if start.isoformat() != start_date or end.isoformat() != end_date:
            raise ValueError("start_date and end_date must use YYYY-MM-DD format.")
        if start > end:
            raise ValueError("start_date must be on or before end_date.")
        if group_by not in ("day", "week", "month"):
            raise ValueError("group_by must be day, week or month.")
        selected = list(WELLNESS_METRICS) if metrics is None else list(dict.fromkeys(metrics))
        if not selected or any(metric not in WELLNESS_METRICS for metric in selected):
            raise ValueError(f"metrics must be a non-empty list from: {', '.join(WELLNESS_METRICS)}.")

        rows = self._fetch_daily_wellness(start, end)
        records = [
            {
                "wellness_date": day,
                **{
                    metric: float(row[metric]) if isinstance(row[metric], Decimal) else row[metric]
                    for metric in selected
                },
            }
            for day, row in sorted(rows.items())
        ]

        def summarize(items: list[dict]) -> dict:
            summary = {}
            for metric in selected:
                values = [row[metric] for row in items if row[metric] is not None]
                summary[metric] = {
                    "avg": sum(values) / len(values) if values else None,
                    "min": min(values) if values else None,
                    "max": max(values) if values else None,
                    "days_with_data": len(values),
                }
            return summary

        grouped: dict[date, list[dict]] = {}
        for record in records:
            day = date.fromisoformat(record["wellness_date"])
            if group_by == "week":
                period = day - timedelta(days=day.weekday())
            elif group_by == "month":
                period = day.replace(day=1)
            else:
                period = day
            grouped.setdefault(period, []).append(record)

        return {
            "start_date": start_date,
            "end_date": end_date,
            "group_by": group_by,
            "units": {metric: WELLNESS_METRICS[metric] for metric in selected},
            "records": records,
            "summary": summarize(records),
            "groups": [
                {"period_start": period.isoformat(), "metrics": summarize(items)}
                for period, items in grouped.items()
            ],
        }

    def get_personal_bests(self, activity_type: str | None = None):
        """Returns personal bests and lifetime stats, optionally filtered by sport type"""
        base_query = """
        SELECT
            MAX(distance_meters)        AS max_distance_m,
            MAX(moving_time_seconds)    AS max_duration_s,
            MAX(elevation_gain_meters)  AS max_elevation_m,
            MAX(fitness_ctl)            AS max_ctl,
            MAX(icu_load)               AS max_load,
            MIN(form_tsb)               AS lowest_tsb,
            COUNT(*)                    AS total_activities
        FROM training_metrics
        WHERE is_deleted = false
        """
        params: list = []
        if activity_type:
            base_query += " AND LOWER(activity_type) = LOWER(%s)"
            params.append(activity_type)
        base_query += ";"
        try:
            with self._cursor() as cur:
                cur.execute(base_query, params)
                row = cur.fetchone()
                return dict(row) if row else {}
        except Exception as e:
            print(f"⚠️ Error fetching personal bests from Supabase: {e}")
            return {}

    def get_volume_summary(self, group_by: str, start_date: str, end_date: str, activity_type: str | None = None):
        """Returns aggregated weekly or monthly volume stats from the DB"""
        if group_by not in ("week", "month"):
            return []
        query = f"""
        SELECT
            DATE_TRUNC('{group_by}', activity_date)::date::text  AS period,
            COUNT(*)                                              AS num_activities,
            ROUND(SUM(distance_meters)::numeric / 1000.0, 1)              AS total_km,
            ROUND(SUM(moving_time_seconds)::numeric / 3600.0, 2)          AS total_hours,
            ROUND(SUM(elevation_gain_meters)::numeric)                     AS total_elevation_m,
            ROUND(AVG(fitness_ctl)::numeric, 1)                            AS avg_ctl,
            ROUND(AVG(fatigue_atl)::numeric, 1)                            AS avg_atl,
            ROUND(AVG(form_tsb)::numeric, 1)                               AS avg_tsb
        FROM training_metrics
        WHERE activity_date::date BETWEEN %s AND %s
            AND is_deleted = false
        {"AND LOWER(activity_type) = LOWER(%s)" if activity_type else ""}
        GROUP BY 1
        ORDER BY 1 DESC;
        """
        params: list = [start_date, end_date]
        if activity_type:
            params.append(activity_type)
        try:
            with self._cursor() as cur:
                cur.execute(query, params)
                rows = cur.fetchall()
                return [dict(row) for row in rows]
        except Exception as e:
            print(f"⚠️ Error fetching volume summary from Supabase: {e}")
            return []

    def get_ctl_trend(self, start_date: str, end_date: str):
        """Returns weekly CTL/ATL/TSB evolution for fitness trend analysis"""
        query = """
        SELECT
            DATE_TRUNC('week', activity_date)::date::text AS week,
            ROUND(AVG(fitness_ctl)::numeric, 1)  AS avg_ctl,
            ROUND(MAX(fitness_ctl)::numeric, 1)  AS peak_ctl,
            ROUND(AVG(fatigue_atl)::numeric, 1)  AS avg_atl,
            ROUND(AVG(form_tsb)::numeric, 1)     AS avg_tsb,
            MIN(form_tsb)               AS lowest_tsb
        FROM training_metrics
        WHERE activity_date::date BETWEEN %s AND %s
            AND is_deleted = false
            AND fitness_ctl IS NOT NULL
        GROUP BY 1
        ORDER BY 1 ASC;
        """
        try:
            with self._cursor() as cur:
                cur.execute(query, (start_date, end_date))
                return [dict(row) for row in cur.fetchall()]
        except Exception as e:
            print(f"⚠️ Error fetching CTL trend: {e}")
            return []

    def get_sport_breakdown(self, start_date: str, end_date: str):
        """Returns km, hours and activity count per sport type"""
        query = """
        SELECT
            activity_type,
            COUNT(*)                                    AS num_activities,
            ROUND(SUM(distance_meters)::numeric / 1000.0, 1)    AS total_km,
            ROUND(SUM(moving_time_seconds)::numeric / 3600.0, 2) AS total_hours,
            ROUND(SUM(elevation_gain_meters)::numeric)           AS total_elevation_m
        FROM training_metrics
        WHERE activity_date::date BETWEEN %s AND %s
            AND is_deleted = false
        GROUP BY activity_type
        ORDER BY total_hours DESC;
        """
        try:
            with self._cursor() as cur:
                cur.execute(query, (start_date, end_date))
                return [dict(row) for row in cur.fetchall()]
        except Exception as e:
            print(f"⚠️ Error fetching sport breakdown: {e}")
            return []

    def get_rest_days(self, start_date: str, end_date: str):
        """Returns total days in range, active days and rest days"""
        query = """
        WITH date_series AS (
            SELECT generate_series(%s::date, %s::date, '1 day'::interval)::date AS day
        ),
        active_days AS (
            SELECT DISTINCT activity_date::date AS day
            FROM training_metrics
            WHERE activity_date::date BETWEEN %s AND %s
                AND is_deleted = false
        )
        SELECT
            COUNT(*)                                            AS total_days,
            COUNT(active_days.day)                              AS active_days,
            COUNT(*) - COUNT(active_days.day)                   AS rest_days,
            ROUND((100.0 * COUNT(active_days.day) / COUNT(*))::numeric, 1) AS active_pct
        FROM date_series
        LEFT JOIN active_days ON date_series.day = active_days.day;
        """
        try:
            with self._cursor() as cur:
                cur.execute(query, (start_date, end_date, start_date, end_date))
                row = cur.fetchone()
                return dict(row) if row else {}
        except Exception as e:
            print(f"⚠️ Error fetching rest days: {e}")
            return {}

    def compare_periods(self, start_a: str, end_a: str, start_b: str, end_b: str, activity_type: str | None = None):
        """Returns aggregated stats for two periods side by side for comparison"""
        period_query = """
        SELECT
            COUNT(*)                                        AS num_activities,
            ROUND(SUM(distance_meters)::numeric / 1000.0, 1)        AS total_km,
            ROUND(SUM(moving_time_seconds)::numeric / 3600.0, 2)    AS total_hours,
            ROUND(SUM(elevation_gain_meters)::numeric)               AS total_elevation_m,
            ROUND(AVG(fitness_ctl)::numeric, 1)                      AS avg_ctl,
            ROUND(AVG(fatigue_atl)::numeric, 1)                      AS avg_atl,
            ROUND(AVG(form_tsb)::numeric, 1)                         AS avg_tsb,
            ROUND(AVG(rpe)::numeric, 1)                              AS avg_rpe
        FROM training_metrics
        WHERE activity_date::date BETWEEN %s AND %s
            AND is_deleted = false
        {sport_filter};
        """
        sport_filter = "AND LOWER(activity_type) = LOWER(%s)" if activity_type else ""
        q = period_query.format(sport_filter=sport_filter)

        def fetch(start, end):
            params = [start, end]
            if activity_type:
                params.append(activity_type)
            with self._cursor() as cur:
                cur.execute(q, params)
                row = cur.fetchone()
                return dict(row) if row else {}

        try:
            return {
                f"period_a ({start_a} to {end_a})": fetch(start_a, end_a),
                f"period_b ({start_b} to {end_b})": fetch(start_b, end_b),
            }
        except Exception as e:
            print(f"⚠️ Error comparing periods: {e}")
            return {}

    def get_streak(self):
        """Returns current training streak and longest historical streak in days"""
        query = """
        WITH active_days AS (
            SELECT DISTINCT activity_date::date AS day
            FROM training_metrics
            WHERE is_deleted = false
            ORDER BY day
        ),
        groups AS (
            SELECT day,
                   day - (ROW_NUMBER() OVER (ORDER BY day) * INTERVAL '1 day')::date AS grp
            FROM active_days
        ),
        streaks AS (
            SELECT MIN(day) AS start_date, MAX(day) AS end_date,
                   COUNT(*) AS streak_days
            FROM groups
            GROUP BY grp
        )
        SELECT
            streak_days                     AS longest_streak_days,
            start_date::text                AS longest_streak_start,
            end_date::text                  AS longest_streak_end,
            (SELECT streak_days FROM streaks ORDER BY end_date DESC LIMIT 1)
                                            AS current_streak_days,
            (SELECT end_date::text FROM streaks ORDER BY end_date DESC LIMIT 1)
                                            AS current_streak_last_day
        FROM streaks
        ORDER BY streak_days DESC
        LIMIT 1;
        """
        try:
            with self._cursor() as cur:
                cur.execute(query)
                row = cur.fetchone()
                return dict(row) if row else {}
        except Exception as e:
            print(f"⚠️ Error fetching streak: {e}")
            return {}

    def get_activity_ids_for_date(self, target_date: str) -> list:
        """Returns activity_id and name for all activities on a given date"""
        try:
            with self._cursor() as cur:
                cur.execute(
                    """
                    SELECT activity_id, activity_name, activity_type
                    FROM training_metrics
                    WHERE activity_date::date = %s AND is_deleted = false
                    ORDER BY activity_date;
                    """,
                    (target_date,),
                )
                return [dict(r) for r in cur.fetchall()]
        except Exception as e:
            print(f"⚠️ Error fetching activity ids for {target_date}: {e}")
            return []

    def update_rpe_local(self, activity_id: str, rpe: int) -> bool:
        """Updates RPE in the local training_metrics table"""
        try:
            with self._cursor() as cur:
                cur.execute(
                    "UPDATE training_metrics SET rpe = %s WHERE activity_id = %s AND is_deleted = false;",
                    (rpe, activity_id),
                )
                self.conn.commit()
                return True
        except Exception as e:
            print(f"⚠️ Error updating local RPE: {e}")
            self.conn.rollback()
            return False

    def add_training_note(self, note: str, note_date: str, *, generate_embedding: bool = True):
        """Insert a subjective training note, optionally computing its embedding."""
        try:
            vector = str(self.encode(note)) if generate_embedding else None
            with self._cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO injury_logs (log_date, log_type, original_text, embedding)
                    VALUES (%s, 'chat_note', %s, %s::vector)
                    RETURNING id;
                    """,
                    (note_date, note, vector),
                )
                new_id = cur.fetchone()["id"]
                self.conn.commit()
            return {"status": "saved", "id": new_id, "date": note_date}
        except Exception as e:
            print(f"⚠️ Error saving training note: {e}")
            self.conn.rollback()
            return {"status": "error", "detail": str(e)}

    def link_training_note(self, note_id, activity_id: str) -> bool:
        """Record the exact activity receiving a saved chat note."""
        try:
            with self._cursor() as cur:
                cur.execute(
                    """UPDATE injury_logs SET activity_id = %s
                       WHERE id = %s AND log_type = 'chat_note' AND activity_id IS NULL""",
                    (activity_id, note_id),
                )
                return cur.rowcount == 1
        except Exception as error:
            print(f"⚠️ Error linking training note to activity: {error}")
            self.conn.rollback()
            return False

    def add_medical_background(self, text: str, *, generate_embedding: bool = False):
        """Insert a medical background entry into injury_logs with log_type='medical_background'."""
        try:
            vector = str(self.encode(text)) if generate_embedding else None
            with self._cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO injury_logs (log_date, log_type, original_text, embedding)
                    VALUES (NOW()::date, 'medical_background', %s, %s::vector)
                    RETURNING id;
                    """,
                    (text, vector),
                )
                new_id = cur.fetchone()["id"]
                self.conn.commit()
            return {"status": "saved", "id": new_id}
        except Exception as e:
            print(f"⚠️ Error saving medical background: {e}")
            self.conn.rollback()
            return {"status": "error", "detail": str(e)}

    def get_medical_background(self) -> list:
        """Return all medical_background entries from injury_logs."""
        try:
            with self._cursor() as cur:
                cur.execute(
                    """
                    SELECT id, log_date::text as date, original_text as text
                    FROM injury_logs
                    WHERE log_type = 'medical_background'
                    ORDER BY log_date DESC;
                    """
                )
                return [dict(row) for row in cur.fetchall()]
        except Exception as e:
            print(f"⚠️ Error reading medical background: {e}")
            return []

    def clear_medical_background(self) -> dict:
        """Delete all medical_background entries from injury_logs."""
        try:
            with self._cursor() as cur:
                cur.execute("DELETE FROM injury_logs WHERE log_type = 'medical_background';")
                self.conn.commit()
            return {"status": "cleared"}
        except Exception as e:
            print(f"⚠️ Error clearing medical background: {e}")
            self.conn.rollback()
            return {"status": "error", "detail": str(e)}

    def close(self):
        self.conn.close()