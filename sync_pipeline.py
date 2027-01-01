import os
import sys
import socket
import json
import psycopg2
from datetime import date, datetime, timedelta
from dotenv import load_dotenv
from urllib.parse import urlparse

from intervals_icu_client import IntervalsClient, IntervalsAPIError
from coaching_metrics import extract_coaching_metrics

# Load environment variables from the .env file
load_dotenv(override=True)

class TrainingDataPipeline:
    def __init__(self, athlete_id: str, icu_api_key: str, db_uri: str, fallback_db_uri: str | None = None, generate_embeddings: bool = True):
        self.athlete_id = athlete_id
        self.icu_client = IntervalsClient(athlete_id=athlete_id, api_key=icu_api_key)
        self.db_conn = self._connect_with_fallback(db_uri, fallback_db_uri)

        self.generate_embeddings = generate_embeddings
        self.encoder = None

    def _connect_with_fallback(self, primary_uri: str, fallback_uri: str | None):
        try:
            return psycopg2.connect(primary_uri)
        except psycopg2.OperationalError as primary_error:
            host = self._extract_host(primary_uri)
            self._print_dns_hint(host, primary_error)

            if fallback_uri:
                fallback_host = self._extract_host(fallback_uri)
                if fallback_host and host and fallback_host == host:
                    print(
                        "Hint: SUPABASE_POOLER_DB_URI is using the same host as SUPABASE_DB_URI. "
                        "Use the pooler host from Supabase -> Database -> Connection pooling."
                    )
                print("Primary DB connection failed. Retrying with SUPABASE_POOLER_DB_URI...")
                return psycopg2.connect(fallback_uri)

            raise

    @staticmethod
    def _extract_host(db_uri: str) -> str | None:
        try:
            return urlparse(db_uri).hostname
        except Exception:
            return None

    @staticmethod
    def _print_dns_hint(host: str | None, error: Exception):
        message = str(error)
        if "could not translate host name" not in message:
            return

        if not host:
            print("Hint: Verify SUPABASE_DB_URI is a valid postgres URI.")
            return

        try:
            infos = socket.getaddrinfo(host, None)
            has_ipv4 = any(info[0] == socket.AF_INET for info in infos)
            has_ipv6 = any(info[0] == socket.AF_INET6 for info in infos)

            if has_ipv6 and not has_ipv4:
                print(
                    "Hint: This DB host resolves to IPv6 only from your network. "
                    "Use a Supabase pooler URI (IPv4) in SUPABASE_POOLER_DB_URI."
                )
            else:
                print("Hint: Check DNS, firewall, or VPN/proxy restrictions for this host.")
        except socket.gaierror:
            print("Hint: Hostname cannot be resolved in this network. Check DNS/VPN/firewall policies.")

    def sync_activities(self, days_back: int = 90):
        end_date = datetime.now().date()
        start_date = end_date - timedelta(days=days_back)
        
        print(f"Fetching activities from Intervals.icu since {start_date}...")
        activities = self.icu_client.get_activities(
            oldest=start_date.isoformat(),
            newest=end_date.isoformat(),
        )
        if not isinstance(activities, list):
            raise ValueError("Intervals.icu returned an invalid activity list")
        self._store_activities(activities)
        self._reconcile_deleted_activities(start_date, end_date, activities)
        if self.generate_embeddings:
            print("Metrics synced successfully. Processing vector embeddings...")
            self._generate_pending_embeddings()
        self.sync_daily_wellness(start_date, end_date)

    def sync_activity(self, activity_id: str):
        activity = self.icu_client.get_activity(activity_id)
        if str(activity.get("id")) != activity_id:
            raise ValueError(f"Intervals.icu returned an unexpected activity for {activity_id}")
        activity_date = date.fromisoformat(str(activity["start_date_local"])[:10])
        self._store_activities([activity])
        if self.generate_embeddings:
            self._generate_pending_embeddings()
        self.sync_daily_wellness(activity_date, activity_date)

    def backfill_activity_coaching_metrics(
        self, start_date: date, end_date: date, *, include_detail: bool = False
    ) -> int:
        """Refresh summary fields; fetch full details only when explicitly requested."""
        if start_date > end_date:
            raise ValueError("Activity backfill start date must not be after end date")

        activities = self.icu_client.get_activities(
            oldest=start_date.isoformat(),
            newest=end_date.isoformat(),
        )
        if not isinstance(activities, list):
            raise ValueError("Intervals.icu returned an invalid activity list")

        activity_ids = set()
        for activity in activities:
            if not isinstance(activity, dict) or activity.get("id") is None:
                raise ValueError("Intervals.icu returned an activity without an ID")
            activity_id = str(activity["id"])
            if not activity_id or activity_id in activity_ids:
                raise ValueError("Intervals.icu returned an empty or duplicate activity ID")
            activity_ids.add(activity_id)

        query = """
            UPDATE training_metrics
            SET elapsed_time_seconds = COALESCE(elapsed_time_seconds, %s),
                total_elevation_loss_meters = COALESCE(total_elevation_loss_meters, %s),
                average_speed_mps = COALESCE(average_speed_mps, %s),
                max_hr_bpm = COALESCE(max_hr_bpm, %s),
                recording_device = COALESCE(recording_device, %s)
            WHERE activity_id = %s AND is_deleted = false
                AND (
                    (elapsed_time_seconds IS NULL AND %s IS NOT NULL)
                    OR (total_elevation_loss_meters IS NULL AND %s IS NOT NULL)
                    OR (average_speed_mps IS NULL AND %s IS NOT NULL)
                    OR (max_hr_bpm IS NULL AND %s IS NOT NULL)
                    OR (recording_device IS NULL AND %s IS NOT NULL)
                );
        """
        updated = 0
        with self.db_conn.cursor() as cur:
            for activity in activities:
                metrics = (
                    activity.get("elapsed_time"),
                    activity.get("total_elevation_loss"),
                    activity.get("average_speed"),
                    activity.get("max_heartrate"),
                    activity.get("device_name"),
                )
                activity_updated = False
                if any(value is not None for value in metrics):
                    cur.execute(query, (*metrics, str(activity["id"]), *metrics))
                    activity_updated = cur.rowcount > 0
                metric_record = activity
                source = "activity_summary"
                if include_detail:
                    metric_record = self.icu_client.get_activity(activity["id"])
                    if (
                        not isinstance(metric_record, dict)
                        or str(metric_record.get("id")) != str(activity["id"])
                    ):
                        raise ValueError(
                            f"Intervals.icu returned invalid detail for activity {activity['id']}"
                        )
                    source = "activity_detail"
                metrics_updated = self._store_coaching_metrics(cur, metric_record, source)
                updated += int(activity_updated or metrics_updated)
            self.db_conn.commit()
        return updated

    @staticmethod
    def _store_coaching_metrics(cursor, activity, source="activity_summary"):
        metrics = extract_coaching_metrics(activity, source=source)
        cursor.execute(
            """
            INSERT INTO activity_coaching_metrics (
                activity_id, average_power_watts, weighted_average_power_watts,
                average_cadence, cadence_unit, average_stride_meters,
                lthr_bpm, activity_source, power_meter_name,
                intensity_pct, trimp, hr_recovery_60s_bpm, zone_context, derived_metric_version,
                provenance, quality_flags
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s::jsonb, %s, %s::jsonb, %s::jsonb
            )
            ON CONFLICT (activity_id) DO UPDATE SET
                average_power_watts = COALESCE(EXCLUDED.average_power_watts, activity_coaching_metrics.average_power_watts),
                weighted_average_power_watts = COALESCE(EXCLUDED.weighted_average_power_watts, activity_coaching_metrics.weighted_average_power_watts),
                average_cadence = COALESCE(EXCLUDED.average_cadence, activity_coaching_metrics.average_cadence),
                cadence_unit = COALESCE(EXCLUDED.cadence_unit, activity_coaching_metrics.cadence_unit),
                average_stride_meters = COALESCE(EXCLUDED.average_stride_meters, activity_coaching_metrics.average_stride_meters),
                lthr_bpm = COALESCE(EXCLUDED.lthr_bpm, activity_coaching_metrics.lthr_bpm),
                activity_source = COALESCE(EXCLUDED.activity_source, activity_coaching_metrics.activity_source),
                power_meter_name = COALESCE(EXCLUDED.power_meter_name, activity_coaching_metrics.power_meter_name),
                intensity_pct = COALESCE(EXCLUDED.intensity_pct, activity_coaching_metrics.intensity_pct),
                trimp = COALESCE(EXCLUDED.trimp, activity_coaching_metrics.trimp),
                hr_recovery_60s_bpm = COALESCE(EXCLUDED.hr_recovery_60s_bpm, activity_coaching_metrics.hr_recovery_60s_bpm),
                zone_context = CASE
                    WHEN EXCLUDED.provenance->>'endpoint' = 'activity_detail'
                        OR EXCLUDED.provenance->'source_fields' ?| ARRAY[
                            'icu_hr_zones', 'icu_hr_zone_times', 'pace_zones',
                            'pace_zone_times', 'icu_power_zones'
                        ]
                    THEN EXCLUDED.zone_context
                    ELSE activity_coaching_metrics.zone_context
                END,
                derived_metric_version = CASE
                    WHEN EXCLUDED.provenance->>'endpoint' = 'activity_detail'
                        OR activity_coaching_metrics.average_cadence IS NULL
                        OR EXCLUDED.average_cadence IS NOT NULL
                    THEN EXCLUDED.derived_metric_version
                    ELSE activity_coaching_metrics.derived_metric_version
                END,
                provenance = CASE
                    WHEN EXCLUDED.provenance->>'endpoint' = 'activity_detail'
                        OR activity_coaching_metrics.provenance->>'endpoint' IS DISTINCT FROM 'activity_detail'
                    THEN EXCLUDED.provenance ELSE activity_coaching_metrics.provenance
                END,
                quality_flags = CASE
                    WHEN EXCLUDED.provenance->>'endpoint' = 'activity_detail'
                        OR activity_coaching_metrics.provenance->>'endpoint' IS DISTINCT FROM 'activity_detail'
                    THEN EXCLUDED.quality_flags ELSE activity_coaching_metrics.quality_flags
                END,
                updated_at = now()
            WHERE
                (EXCLUDED.average_power_watts IS NOT NULL
                    AND activity_coaching_metrics.average_power_watts IS DISTINCT FROM EXCLUDED.average_power_watts)
                OR (EXCLUDED.weighted_average_power_watts IS NOT NULL
                    AND activity_coaching_metrics.weighted_average_power_watts IS DISTINCT FROM EXCLUDED.weighted_average_power_watts)
                OR (EXCLUDED.average_cadence IS NOT NULL
                    AND activity_coaching_metrics.average_cadence IS DISTINCT FROM EXCLUDED.average_cadence)
                OR (EXCLUDED.cadence_unit IS NOT NULL
                    AND activity_coaching_metrics.cadence_unit IS DISTINCT FROM EXCLUDED.cadence_unit)
                OR (EXCLUDED.average_stride_meters IS NOT NULL
                    AND activity_coaching_metrics.average_stride_meters IS DISTINCT FROM EXCLUDED.average_stride_meters)
                OR (EXCLUDED.lthr_bpm IS NOT NULL
                AND activity_coaching_metrics.lthr_bpm IS DISTINCT FROM EXCLUDED.lthr_bpm)
                OR (EXCLUDED.activity_source IS NOT NULL
                AND activity_coaching_metrics.activity_source IS DISTINCT FROM EXCLUDED.activity_source)
                OR (EXCLUDED.power_meter_name IS NOT NULL
                AND activity_coaching_metrics.power_meter_name IS DISTINCT FROM EXCLUDED.power_meter_name)
                OR (EXCLUDED.intensity_pct IS NOT NULL
                    AND activity_coaching_metrics.intensity_pct IS DISTINCT FROM EXCLUDED.intensity_pct)
                OR (EXCLUDED.trimp IS NOT NULL
                    AND activity_coaching_metrics.trimp IS DISTINCT FROM EXCLUDED.trimp)
                OR (EXCLUDED.hr_recovery_60s_bpm IS NOT NULL
                    AND activity_coaching_metrics.hr_recovery_60s_bpm IS DISTINCT FROM EXCLUDED.hr_recovery_60s_bpm)
                OR (
                    (EXCLUDED.provenance->>'endpoint' = 'activity_detail'
                    OR EXCLUDED.provenance->'source_fields' ?| ARRAY[
                        'icu_hr_zones', 'icu_hr_zone_times', 'pace_zones',
                        'pace_zone_times', 'icu_power_zones'
                    ])
                    AND activity_coaching_metrics.zone_context IS DISTINCT FROM EXCLUDED.zone_context
                )
                OR (
                    (EXCLUDED.provenance->>'endpoint' = 'activity_detail'
                    OR activity_coaching_metrics.average_cadence IS NULL
                    OR EXCLUDED.average_cadence IS NOT NULL)
                    AND activity_coaching_metrics.derived_metric_version IS DISTINCT FROM EXCLUDED.derived_metric_version
                )
                OR (
                    (EXCLUDED.provenance->>'endpoint' = 'activity_detail'
                    OR activity_coaching_metrics.provenance->>'endpoint' IS DISTINCT FROM 'activity_detail')
                    AND activity_coaching_metrics.provenance IS DISTINCT FROM EXCLUDED.provenance
                )
                OR (
                    (EXCLUDED.provenance->>'endpoint' = 'activity_detail'
                    OR activity_coaching_metrics.provenance->>'endpoint' IS DISTINCT FROM 'activity_detail')
                    AND activity_coaching_metrics.quality_flags IS DISTINCT FROM EXCLUDED.quality_flags
                );
            """,
            (
                str(activity["id"]),
                metrics["average_power_watts"],
                metrics["weighted_average_power_watts"],
                metrics["average_cadence"],
                metrics["cadence_unit"],
                metrics["average_stride_meters"],
                metrics["lthr_bpm"],
                metrics["activity_source"],
                metrics["power_meter_name"],
                metrics["intensity_pct"],
                metrics["trimp"],
                metrics["hr_recovery_60s_bpm"],
                json.dumps(metrics["zone_context"]),
                metrics["derived_metric_version"],
                json.dumps(metrics["provenance"]),
                json.dumps(metrics["quality_flags"]),
            ),
        )
        return getattr(cursor, "rowcount", 1) > 0

    def _store_activities(self, activities):
        for act in activities:
            if not isinstance(act, dict) or not act.get("id") or not act.get("start_date_local"):
                raise ValueError("Intervals.icu returned an activity without an ID or local start date")

        def aliased_value(activity, *keys):
            return next((activity[key] for key in keys if activity.get(key) is not None), None)

        with self.db_conn.cursor() as cur:
            for act in activities:
                activity_id = str(act["id"])
                act_date = act.get('start_date_local')
                name = act.get('name')
                act_type = act.get('type')
                distance = act.get('distance')
                duration = act.get('moving_time')
                elapsed_time = act.get('elapsed_time')
                elevation = act.get('total_elevation_gain')
                elevation_loss = act.get('total_elevation_loss')
                average_speed = act.get('average_speed')
                max_hr = act.get('max_heartrate')
                recording_device = act.get('device_name')
                rpe = aliased_value(act, 'icu_rpe', 'rpe')
                feel = act.get('feel')
                average_hr = aliased_value(act, 'average_hr', 'average_heartrate')
                load = act.get('icu_training_load')
                calories = act.get('calories')
                ctl = aliased_value(act, 'icu_ctl', 'ctl')
                atl = aliased_value(act, 'icu_atl', 'atl')
                gear = act.get('gear')
                gear_id = gear.get('id') if isinstance(gear, dict) else None
                if not isinstance(gear_id, str) or not gear_id.strip():
                    gear_id = None
                # TSB is not returned by the API — compute it from CTL and ATL
                tsb = round(ctl - atl, 6) if (ctl is not None and atl is not None) else None

                has_ctl = ctl is not None
                has_atl = atl is not None
                # 1. Upsert quantitative metrics
                upsert_query = """
                INSERT INTO training_metrics 
                (activity_id, activity_date, activity_name, activity_type, distance_meters, moving_time_seconds, elevation_gain_meters, calories, rpe, feel, icu_load, average_hr, fitness_ctl, fatigue_atl, form_tsb, elapsed_time_seconds, total_elevation_loss_meters, average_speed_mps, max_hr_bpm, recording_device, intervals_gear_id, is_deleted)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, false)
                ON CONFLICT (activity_id) DO UPDATE SET
                    activity_date = EXCLUDED.activity_date,
                    activity_name = CASE WHEN %s THEN EXCLUDED.activity_name ELSE training_metrics.activity_name END,
                    activity_type = CASE WHEN %s THEN EXCLUDED.activity_type ELSE training_metrics.activity_type END,
                    distance_meters = CASE WHEN %s THEN EXCLUDED.distance_meters ELSE training_metrics.distance_meters END,
                    moving_time_seconds = CASE WHEN %s THEN EXCLUDED.moving_time_seconds ELSE training_metrics.moving_time_seconds END,
                    elevation_gain_meters = CASE WHEN %s THEN EXCLUDED.elevation_gain_meters ELSE training_metrics.elevation_gain_meters END,
                    calories      = CASE WHEN %s THEN EXCLUDED.calories ELSE training_metrics.calories END,
                    rpe           = CASE WHEN %s THEN EXCLUDED.rpe ELSE training_metrics.rpe END,
                    feel          = CASE WHEN %s THEN EXCLUDED.feel ELSE training_metrics.feel END,
                    icu_load      = CASE WHEN %s THEN EXCLUDED.icu_load ELSE training_metrics.icu_load END,
                    average_hr    = CASE WHEN %s THEN EXCLUDED.average_hr ELSE training_metrics.average_hr END,
                    fitness_ctl   = CASE WHEN %s THEN EXCLUDED.fitness_ctl ELSE training_metrics.fitness_ctl END,
                    fatigue_atl   = CASE WHEN %s THEN EXCLUDED.fatigue_atl ELSE training_metrics.fatigue_atl END,
                    form_tsb      = CASE WHEN (%s OR %s)
                        AND (CASE WHEN %s THEN EXCLUDED.fitness_ctl ELSE training_metrics.fitness_ctl END) IS NOT NULL
                        AND (CASE WHEN %s THEN EXCLUDED.fatigue_atl ELSE training_metrics.fatigue_atl END) IS NOT NULL
                        THEN ROUND(CAST(
                        (CASE WHEN %s THEN EXCLUDED.fitness_ctl ELSE training_metrics.fitness_ctl END) -
                        (CASE WHEN %s THEN EXCLUDED.fatigue_atl ELSE training_metrics.fatigue_atl END) AS NUMERIC), 6)
                        ELSE training_metrics.form_tsb END,
                    elapsed_time_seconds = CASE WHEN %s THEN EXCLUDED.elapsed_time_seconds ELSE training_metrics.elapsed_time_seconds END,
                    total_elevation_loss_meters = CASE WHEN %s THEN EXCLUDED.total_elevation_loss_meters ELSE training_metrics.total_elevation_loss_meters END,
                    average_speed_mps = CASE WHEN %s THEN EXCLUDED.average_speed_mps ELSE training_metrics.average_speed_mps END,
                    max_hr_bpm = CASE WHEN %s THEN EXCLUDED.max_hr_bpm ELSE training_metrics.max_hr_bpm END,
                    recording_device = CASE WHEN %s THEN EXCLUDED.recording_device ELSE training_metrics.recording_device END,
                    intervals_gear_id = COALESCE(EXCLUDED.intervals_gear_id, training_metrics.intervals_gear_id),
                    is_deleted    = false;
                """
                cur.execute(upsert_query, (
                    activity_id, act_date, name, act_type, distance, duration, elevation,
                    calories, rpe, feel, load, average_hr, ctl, atl, tsb,
                    elapsed_time, elevation_loss, average_speed, max_hr, recording_device, gear_id,
                    'name' in act, act_type is not None, distance is not None, duration is not None,
                    elevation is not None, calories is not None, rpe is not None, feel is not None,
                    load is not None, average_hr is not None,
                    has_ctl, has_atl, has_ctl, has_atl, has_ctl, has_atl, has_ctl, has_atl,
                    elapsed_time is not None, elevation_loss is not None,
                    average_speed is not None, max_hr is not None,
                    recording_device is not None,
                ))
                self._store_coaching_metrics(cur, act)
                
                # 2. Extract subjective logs for context
                notes = act.get('developer_text') or act.get('description')
                extra_description = act.get('description') if act.get('developer_text') else None
                for log_type, text in (('workout_note', notes), ('workout_description', extra_description)):
                    if not text:
                        continue
                    cur.execute(
                        "SELECT id, original_text FROM injury_logs WHERE activity_id = %s AND log_type = %s ORDER BY id LIMIT 1",
                        (activity_id, log_type),
                    )
                    existing = cur.fetchone()
                    if existing:
                        cur.execute(
                            """UPDATE injury_logs SET
                               embedding = CASE WHEN original_text IS DISTINCT FROM %s THEN NULL ELSE embedding END,
                               original_text = %s, log_date = %s
                               WHERE id = %s AND (original_text IS DISTINCT FROM %s OR log_date IS DISTINCT FROM %s::date)""",
                            (text, text, act_date, existing[0], text, act_date),
                        )
                    else:
                        cur.execute(
                            "INSERT INTO injury_logs (activity_id, log_date, log_type, original_text) VALUES (%s, %s, %s, %s);",
                            (activity_id, act_date, log_type, text),
                        )
            
            self.db_conn.commit()

    def _reconcile_deleted_activities(self, start_date: date, end_date: date, activities):
        """Soft-delete only IDs individually confirmed absent by Intervals.icu."""
        if not activities:
            print("Skipping activity deletion reconciliation for an empty remote response.")
            return

        remote_ids = set()
        for activity in activities:
            if not isinstance(activity, dict) or not activity.get("id"):
                print("Skipping activity deletion reconciliation for an incomplete remote response.")
                return
            remote_ids.add(str(activity["id"]))

        with self.db_conn.cursor() as cur:
            cur.execute(
                """
                SELECT activity_id
                FROM training_metrics
                WHERE activity_date::date BETWEEN %s AND %s
                    AND is_deleted = false;
                """,
                (start_date, end_date),
            )
            local_ids = {str(row[0]) for row in cur.fetchall()}

        missing_ids = local_ids - remote_ids
        if not missing_ids:
            return

        confirmed_deleted = []
        recovered_activities = []
        for activity_id in sorted(missing_ids):
            try:
                activity = self.icu_client.get_activity(activity_id)
            except IntervalsAPIError as error:
                if error.status_code == 404:
                    confirmed_deleted.append(activity_id)
                    continue
                print(
                    "Skipping activity deletion reconciliation because lookup "
                    f"for {activity_id} failed with HTTP {error.status_code}."
                )
                return

            if not isinstance(activity, dict) or str(activity.get("id")) != activity_id:
                print(
                    "Skipping activity deletion reconciliation because lookup "
                    f"for {activity_id} returned an invalid activity."
                )
                return
            recovered_activities.append(activity)

        if recovered_activities:
            self._store_activities(recovered_activities)

        if confirmed_deleted:
            with self.db_conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE training_metrics
                    SET is_deleted = true
                    WHERE activity_id = ANY(%s) AND is_deleted = false;
                    """,
                    (confirmed_deleted,),
                )
                cur.execute(
                    """
                    UPDATE activity_events
                    SET status = 'deleted', last_error = NULL, updated_at = now()
                    WHERE activity_id = ANY(%s)
                        AND status IN ('queued', 'processing', 'awaiting_feedback', 'failed');
                    """,
                    (confirmed_deleted,),
                )
                cur.execute(
                    "DELETE FROM pending_input WHERE activity_id = ANY(%s);",
                    (confirmed_deleted,),
                )
                self.db_conn.commit()
            print(f"Marked {len(confirmed_deleted)} confirmed deleted activity/activities.")
        
    def sync_daily_wellness(self, start_date: date, end_date: date) -> int:
        """Upsert daily wellness records and log response and metric-change diagnostics."""
        if start_date > end_date:
            raise ValueError("Wellness start date must not be after end date")
        print(f"Requesting daily wellness range {start_date} to {end_date}")
        records = self.icu_client._get(
            f"/api/v1/athlete/{self.athlete_id}/wellness",
            params={"oldest": start_date.isoformat(), "newest": end_date.isoformat()},
        )
        if not isinstance(records, list):
            raise ValueError("Intervals.icu returned an invalid wellness list")
        upsert_query = """
            INSERT INTO daily_wellness (
                wellness_date, weight_kg, steps, resting_hr, sleep_seconds,
                sleep_score, avg_sleep_hr, sleep_quality, hrv, spo2, synced_at, last_metric_change_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp(),
                    CASE WHEN %s THEN clock_timestamp() ELSE NULL END)
            ON CONFLICT (wellness_date) DO UPDATE SET
                weight_kg = COALESCE(EXCLUDED.weight_kg, daily_wellness.weight_kg),
                steps = COALESCE(EXCLUDED.steps, daily_wellness.steps),
                resting_hr = COALESCE(EXCLUDED.resting_hr, daily_wellness.resting_hr),
                sleep_seconds = COALESCE(EXCLUDED.sleep_seconds, daily_wellness.sleep_seconds),
                sleep_score = COALESCE(EXCLUDED.sleep_score, daily_wellness.sleep_score),
                avg_sleep_hr = COALESCE(EXCLUDED.avg_sleep_hr, daily_wellness.avg_sleep_hr),
                sleep_quality = COALESCE(EXCLUDED.sleep_quality, daily_wellness.sleep_quality),
                hrv = COALESCE(EXCLUDED.hrv, daily_wellness.hrv),
                spo2 = COALESCE(EXCLUDED.spo2, daily_wellness.spo2),
                synced_at = clock_timestamp(),
                last_metric_change_at = clock_timestamp()
            WHERE (daily_wellness.weight_kg, daily_wellness.steps, daily_wellness.resting_hr,
                   daily_wellness.sleep_seconds, daily_wellness.sleep_score, daily_wellness.avg_sleep_hr,
                   daily_wellness.sleep_quality, daily_wellness.hrv, daily_wellness.spo2)
                IS DISTINCT FROM
                  (COALESCE(EXCLUDED.weight_kg, daily_wellness.weight_kg),
                   COALESCE(EXCLUDED.steps, daily_wellness.steps),
                   COALESCE(EXCLUDED.resting_hr, daily_wellness.resting_hr),
                   COALESCE(EXCLUDED.sleep_seconds, daily_wellness.sleep_seconds),
                   COALESCE(EXCLUDED.sleep_score, daily_wellness.sleep_score),
                   COALESCE(EXCLUDED.avg_sleep_hr, daily_wellness.avg_sleep_hr),
                   COALESCE(EXCLUDED.sleep_quality, daily_wellness.sleep_quality),
                   COALESCE(EXCLUDED.hrv, daily_wellness.hrv),
                   COALESCE(EXCLUDED.spo2, daily_wellness.spo2))
            RETURNING last_metric_change_at IS NOT NULL;
        """
        upserted = 0
        changed = 0
        unchanged = 0
        invalid_records = 0
        records_by_date = {}
        diagnostics = []

        for record in records:
            if not isinstance(record, dict):
                invalid_records += 1
                continue
            wellness_id = record.get("id")
            if not wellness_id:
                invalid_records += 1
                continue
            try:
                wellness_date = datetime.strptime(str(wellness_id), "%Y-%m-%d").date()
            except (TypeError, ValueError):
                invalid_records += 1
                continue
            if not start_date <= wellness_date <= end_date:
                continue
            if wellness_date in records_by_date:
                raise ValueError(f"Intervals.icu returned duplicate wellness date {wellness_date}")
            records_by_date[wellness_date] = record

        with self.db_conn.cursor() as cursor:
            for offset in range((end_date - start_date).days + 1):
                wellness_date = start_date + timedelta(days=offset)
                record = records_by_date.get(wellness_date)
                if record is None:
                    diagnostics.append(f"Daily wellness diagnostic {wellness_date}: missing; present_fields=none")
                    continue

                weight = record.get("weight")
                if isinstance(weight, bool):
                    weight = None
                incoming = (
                    weight,
                    record.get("steps"),
                    record.get("restingHR"),
                    record.get("sleepSecs"),
                    record.get("sleepScore"),
                    record.get("avgSleepingHR"),
                    record.get("sleepQuality"),
                    record.get("hrv"),
                    record.get("spO2"),
                )
                field_names = (
                    "weight_kg",
                    "steps",
                    "resting_hr",
                    "sleep_seconds",
                    "sleep_score",
                    "avg_sleep_hr",
                    "sleep_quality",
                    "hrv",
                    "spo2",
                )
                present_fields = [
                    name for name, value in zip(field_names, incoming) if value is not None
                ]
                core_fields = (
                    "steps",
                    "resting_hr",
                    "sleep_seconds",
                    "sleep_score",
                    "avg_sleep_hr",
                )
                present_core_fields = sum(
                    1 for name in core_fields if name in present_fields
                )

                if not present_fields:
                    category = "empty"
                elif present_core_fields == len(core_fields):
                    category = "populated"
                else:
                    category = "partial"

                cursor.execute(
                    upsert_query,
                    (
                        wellness_date,
                        *incoming,
                        bool(present_fields),
                    ),
                )
                result = cursor.fetchone()
                if result is None:
                    cursor.execute(
                        "UPDATE daily_wellness SET synced_at = clock_timestamp() WHERE wellness_date = %s",
                        (wellness_date,),
                    )
                    metric_changed = False
                else:
                    metric_changed = result[0]
                upserted += 1
                if metric_changed:
                    changed += 1
                else:
                    unchanged += 1
                present = ",".join(present_fields) if present_fields else "none"
                change_state = "changed" if metric_changed else "unchanged"
                diagnostics.append(
                    f"Daily wellness diagnostic {wellness_date}: {category}; "
                    f"present_fields={present}; metrics={change_state}"
                )
        self.db_conn.commit()
        for diagnostic in diagnostics:
            print(diagnostic)
        print(
            f"Daily wellness range {start_date} to {end_date}: "
            f"synced={upserted}, changed={changed}, unchanged={unchanged}, "
            f"invalid={invalid_records}"
        )
        return upserted

    def _generate_pending_embeddings(self):
        with self.db_conn.cursor() as cur:
            cur.execute("SELECT id, original_text FROM injury_logs WHERE embedding IS NULL;")
            pending_rows = cur.fetchall()
            
            if not pending_rows:
                print("No pending embeddings to compute.")
                return

            if self.encoder is None:
                from sentence_transformers import SentenceTransformer

                print("Loading local embedding model (all-MiniLM-L6-v2)...")
                self.encoder = SentenceTransformer('all-MiniLM-L6-v2')

            print(f"Computing embeddings for {len(pending_rows)} records...")
            for row_id, text in pending_rows:
                vector = self.encoder.encode(text).tolist()
                cur.execute(
                    "UPDATE injury_logs SET embedding = %s WHERE id = %s AND embedding IS NULL AND original_text = %s;",
                    (str(vector), row_id, text)
                )
            self.db_conn.commit()
            print("All vector embeddings updated in Supabase.")

    def close(self):
        self.db_conn.close()


def build_pipeline_from_env(*, generate_embeddings: bool = True) -> TrainingDataPipeline:
    """Construct a TrainingDataPipeline from INTERVALS_*/SUPABASE_* env vars."""
    athlete_id = os.getenv("INTERVALS_ATHLETE_ID")
    icu_api_key = os.getenv("INTERVALS_API_KEY")
    supabase_uri = os.getenv("SUPABASE_DB_URI") or os.getenv("SUPABASE_POOLER_DB_URI")
    supabase_pooler_uri = os.getenv("SUPABASE_POOLER_DB_URI")

    if not all([athlete_id, icu_api_key, supabase_uri]):
        raise ValueError("Required: INTERVALS_ATHLETE_ID, INTERVALS_API_KEY, and a Supabase database URI.")

    return TrainingDataPipeline(
        athlete_id=athlete_id,
        icu_api_key=icu_api_key,
        db_uri=supabase_uri,
        fallback_db_uri=supabase_pooler_uri if supabase_pooler_uri != supabase_uri else None,
        generate_embeddings=generate_embeddings,
    )


# --- ENTRY POINT: CONFIGURATION LOADED FROM ENVIRONMENT ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Sync training data from Intervals.icu to Supabase.")
    parser.add_argument(
        "--days",
        type=int,
        default=90,
        help="Number of days back to sync (default: 90). Use a large value e.g. 3650 for a full backfill.",
    )
    args = parser.parse_args()

    print(f"Starting pipeline — syncing last {args.days} days...")

    try:
        pipeline = build_pipeline_from_env()
        pipeline.sync_activities(days_back=args.days)
        pipeline.close()
        print("🏁 Execution finished successfully.")

    except ValueError as e:
        print(f"❌ Error: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"❌ Execution failed with error: {e}")