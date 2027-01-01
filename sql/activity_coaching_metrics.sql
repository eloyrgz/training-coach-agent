BEGIN;

ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS elapsed_time_seconds integer;
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS total_elevation_loss_meters numeric;
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS average_speed_mps numeric;
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS max_hr_bpm integer;
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS recording_device text;

-- Compact upstream summary/detail fields used in historical coaching queries.
-- Zone entries retain upstream boundaries rather than assuming current zones.
CREATE TABLE IF NOT EXISTS activity_coaching_metrics (
    activity_id text PRIMARY KEY REFERENCES training_metrics(activity_id) ON DELETE CASCADE,
    average_power_watts numeric,
    weighted_average_power_watts numeric,
    average_cadence numeric,
    cadence_unit text,
    average_stride_meters numeric,
    lthr_bpm numeric,
    activity_source text,
    power_meter_name text,
    intensity_pct numeric,
    trimp numeric,
    hr_recovery_60s_bpm numeric,
    zone_context jsonb NOT NULL DEFAULT '{}'::jsonb,
    derived_metric_version integer NOT NULL,
    provenance jsonb NOT NULL DEFAULT '{}'::jsonb,
    quality_flags jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE activity_coaching_metrics ADD COLUMN IF NOT EXISTS cadence_unit text;
ALTER TABLE activity_coaching_metrics ADD COLUMN IF NOT EXISTS lthr_bpm numeric;
ALTER TABLE activity_coaching_metrics ADD COLUMN IF NOT EXISTS activity_source text;
ALTER TABLE activity_coaching_metrics ADD COLUMN IF NOT EXISTS power_meter_name text;
ALTER TABLE activity_coaching_metrics ENABLE ROW LEVEL SECURITY;

DO $private_acl$
DECLARE
    target regclass;
    sequence_name regclass;
    grantee text;
    grantee_sql text;
    columns_sql text;
    privilege_name text;
BEGIN
    FOR target IN SELECT 'public.activity_coaching_metrics'::regclass LOOP
        SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum) INTO columns_sql
        FROM pg_attribute WHERE attrelid = target AND attnum > 0 AND NOT attisdropped;
        FOR grantee IN
            SELECT name FROM (
                SELECT 'PUBLIC'::text AS name, 0 AS priority
                UNION ALL SELECT rolname, 1 FROM pg_roles WHERE rolname IN ('anon', 'authenticated')
            ) AS roles ORDER BY priority
        LOOP
            grantee_sql := CASE WHEN grantee = 'PUBLIC' THEN 'PUBLIC' ELSE quote_ident(grantee) END;
            EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE %s FROM %s', target, grantee_sql);
            IF columns_sql IS NOT NULL THEN
                EXECUTE format('REVOKE ALL PRIVILEGES (%s) ON TABLE %s FROM %s', columns_sql, target, grantee_sql);
            END IF;
            FOR sequence_name IN
                SELECT s.oid::regclass FROM pg_depend d
                JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S'
                WHERE d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass
                  AND d.refobjid = target AND d.deptype IN ('a', 'i')
            LOOP
                EXECUTE format('REVOKE ALL PRIVILEGES ON SEQUENCE %s FROM %s', sequence_name, grantee_sql);
                IF grantee <> 'PUBLIC' AND (
                    has_sequence_privilege(grantee, sequence_name, 'USAGE')
                    OR has_sequence_privilege(grantee, sequence_name, 'SELECT')
                    OR has_sequence_privilege(grantee, sequence_name, 'UPDATE')
                ) THEN
                    RAISE EXCEPTION 'Role % retains inherited privileges on sequence %', grantee, sequence_name;
                END IF;
            END LOOP;
            IF grantee <> 'PUBLIC' THEN
                FOREACH privilege_name IN ARRAY (
                    ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']
                    || CASE WHEN current_setting('server_version_num')::integer >= 170000
                            THEN ARRAY['MAINTAIN'] ELSE ARRAY[]::text[] END
                ) LOOP
                    IF has_table_privilege(grantee, target, privilege_name) THEN
                        RAISE EXCEPTION 'Role % retains inherited % on table %', grantee, privilege_name, target;
                    END IF;
                END LOOP;
                FOREACH privilege_name IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES'] LOOP
                    IF has_any_column_privilege(grantee, target, privilege_name) THEN
                        RAISE EXCEPTION 'Role % retains inherited column % on table %', grantee, privilege_name, target;
                    END IF;
                END LOOP;
            END IF;
        END LOOP;
    END LOOP;
END
$private_acl$;

COMMIT;
