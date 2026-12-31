ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS elapsed_time_seconds integer;
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS total_elevation_loss_meters numeric;
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS average_speed_mps numeric;
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS max_hr_bpm integer;
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS recording_device text;
