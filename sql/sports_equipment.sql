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
