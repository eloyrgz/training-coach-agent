CREATE TABLE IF NOT EXISTS adaptive_training_proposals (
    proposal_id uuid PRIMARY KEY,
    actor_id bigint NOT NULL,
    start_date date NOT NULL,
    end_date date NOT NULL,
    snapshot_hash text NOT NULL,
    snapshot_events jsonb NOT NULL,
    changes jsonb NOT NULL,
    context jsonb NOT NULL,
    review_context jsonb NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'applying', 'applied', 'partial_failure', 'conflict', 'expired')),
    result jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    approved_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (end_date >= start_date)
);

CREATE INDEX IF NOT EXISTS adaptive_training_proposals_actor_status_created
    ON adaptive_training_proposals (actor_id, status, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS adaptive_training_one_open_proposal
    ON adaptive_training_proposals (actor_id)
    WHERE status IN ('pending', 'applying', 'partial_failure');

ALTER TABLE adaptive_training_proposals ENABLE ROW LEVEL SECURITY;
