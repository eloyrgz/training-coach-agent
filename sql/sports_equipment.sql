BEGIN;

-- Apply before deploying the equipment-aware activity sync and coach tools.
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS intervals_gear_id text;

CREATE TABLE IF NOT EXISTS sports_equipment (
    id bigserial PRIMARY KEY,
    name text NOT NULL CHECK (length(trim(name)) > 0),
    model text,
    usage_type text,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retired')),
    intervals_gear_id text UNIQUE
);

-- A manual assignment takes precedence over, but does not erase, the imported ID.
CREATE TABLE IF NOT EXISTS activity_equipment (
    activity_id text PRIMARY KEY REFERENCES training_metrics(activity_id),
    equipment_id bigint REFERENCES sports_equipment(id)
);

CREATE TABLE IF NOT EXISTS activity_equipment_feedback (
    activity_id text PRIMARY KEY REFERENCES training_metrics(activity_id),
    discomfort integer CHECK (discomfort BETWEEN 0 AND 10),
    location text,
    context text,
    terrain text,
    intensity text
);

ALTER TABLE sports_equipment ENABLE ROW LEVEL SECURITY;
ALTER TABLE activity_equipment ENABLE ROW LEVEL SECURITY;
ALTER TABLE activity_equipment_feedback ENABLE ROW LEVEL SECURITY;

DO $private_acl$
DECLARE
    target regclass;
    sequence_name regclass;
    grantee text;
    grantee_sql text;
    columns_sql text;
    privilege_name text;
BEGIN
    FOR target IN SELECT unnest(ARRAY['public.sports_equipment'::regclass, 'public.activity_equipment'::regclass, 'public.activity_equipment_feedback'::regclass]) LOOP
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
