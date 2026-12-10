CREATE TABLE branchlab_g0.commit_receipts (
    transaction_id uuid PRIMARY KEY REFERENCES branchlab_g0.logical_transactions,
    graph text NOT NULL,
    generation integer NOT NULL,
    attempt_id uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    mode text NOT NULL CHECK (mode IN ('strict_version','exact_refresh')),
    physical_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    snapshot text NOT NULL,
    certificate jsonb NOT NULL,
    publication jsonb NOT NULL,
    digest text NOT NULL,
    timings jsonb NOT NULL,
    FOREIGN KEY (transaction_id,graph) REFERENCES branchlab_g0.transaction_generations(transaction_id,graph)
);
REVOKE ALL ON branchlab_g0.commit_receipts FROM PUBLIC;
