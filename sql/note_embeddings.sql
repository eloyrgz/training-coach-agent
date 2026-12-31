-- Optional, reviewed deployment step; existing injury_logs vectors are untouched.
CREATE TABLE IF NOT EXISTS note_embeddings (
    source text NOT NULL CHECK (source IN ('injury_logs', 'activity_events')),
    source_id text NOT NULL,
    model_id text NOT NULL,
    source_text text NOT NULL,
    embedding vector(384) NOT NULL,
    PRIMARY KEY (source, source_id, model_id)
);
ALTER TABLE note_embeddings ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE note_embeddings FROM PUBLIC;
