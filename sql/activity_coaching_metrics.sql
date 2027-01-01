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
