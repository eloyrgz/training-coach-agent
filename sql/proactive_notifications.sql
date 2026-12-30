ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS feel smallint;
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS average_hr numeric;
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS calories numeric;
ALTER TABLE training_metrics ADD COLUMN IF NOT EXISTS is_deleted boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS daily_wellness (
    wellness_date date PRIMARY KEY,
    weight_kg numeric,
    steps integer,
    resting_hr numeric,
    sleep_seconds integer,
    sleep_score numeric,
    avg_sleep_hr numeric,
    sleep_quality integer,
    hrv numeric,
    spo2 numeric,
    synced_at timestamptz NOT NULL DEFAULT now(),
    last_metric_change_at timestamptz
);

ALTER TABLE daily_wellness ENABLE ROW LEVEL SECURITY;
ALTER TABLE daily_wellness ADD COLUMN IF NOT EXISTS sleep_seconds integer;
ALTER TABLE daily_wellness ADD COLUMN IF NOT EXISTS sleep_score numeric;
ALTER TABLE daily_wellness ADD COLUMN IF NOT EXISTS avg_sleep_hr numeric;
ALTER TABLE daily_wellness ADD COLUMN IF NOT EXISTS sleep_quality integer;
ALTER TABLE daily_wellness ADD COLUMN IF NOT EXISTS hrv numeric;
ALTER TABLE daily_wellness ADD COLUMN IF NOT EXISTS spo2 numeric;
ALTER TABLE daily_wellness ADD COLUMN IF NOT EXISTS last_metric_change_at timestamptz;

CREATE TABLE IF NOT EXISTS activity_events (
    activity_id text PRIMARY KEY,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'processing', 'awaiting_feedback', 'done', 'failed', 'deleted')),
    summary text,
    note text,
    scheduled_at timestamptz NOT NULL DEFAULT now(),
    tg_chat_id bigint,
    tg_message_id bigint,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE activity_events DROP CONSTRAINT IF EXISTS activity_events_status_check;
ALTER TABLE activity_events ADD CONSTRAINT activity_events_status_check
    CHECK (status IN ('queued', 'processing', 'awaiting_feedback', 'done', 'failed', 'deleted'));

ALTER TABLE activity_events ADD COLUMN IF NOT EXISTS note text;

CREATE INDEX IF NOT EXISTS activity_events_queue_idx
    ON activity_events (scheduled_at, created_at)
    WHERE status IN ('queued', 'failed');

CREATE TABLE IF NOT EXISTS pending_input (
    chat_id bigint PRIMARY KEY,
    activity_id text NOT NULL REFERENCES activity_events(activity_id) ON DELETE CASCADE,
    expecting text NOT NULL DEFAULT 'note' CHECK (expecting = 'note'),
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS weekly_recaps (
    week_start date PRIMARY KEY,
    status text NOT NULL DEFAULT 'processing'
        CHECK (status IN ('processing', 'sent', 'failed')),
    content text,
    provider_message_id text,
    attempts integer NOT NULL DEFAULT 1 CHECK (attempts > 0),
    last_error text,
    claimed_at timestamptz NOT NULL DEFAULT now(),
    sent_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);