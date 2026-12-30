ALTER TABLE daily_wellness ADD COLUMN IF NOT EXISTS sleep_quality integer;
ALTER TABLE daily_wellness ADD COLUMN IF NOT EXISTS hrv numeric;
ALTER TABLE daily_wellness ADD COLUMN IF NOT EXISTS spo2 numeric;
