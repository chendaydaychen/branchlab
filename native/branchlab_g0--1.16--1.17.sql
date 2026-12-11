CREATE TABLE branchlab_g0.repair_read_frames (
    attempt uuid NOT NULL REFERENCES branchlab_g0.repair_attempts ON DELETE CASCADE,
    relation oid NOT NULL,
    database_id oid NOT NULL,
    transaction_id uuid NOT NULL,
    generation int NOT NULL,
    source_start xid8 NOT NULL,
    scratch_start xid8 NOT NULL,
    backend int NOT NULL,
    backend_start timestamptz NOT NULL,
    physical_xid xid8 NOT NULL,
    validation_id uuid NOT NULL,
    snapshot text NOT NULL,
    filenode oid NOT NULL,
    pk text[] NOT NULL,
    signature jsonb NOT NULL,
    external_rows jsonb NOT NULL CHECK (jsonb_array_length(external_rows) <= 10000),
    PRIMARY KEY (attempt, relation)
);
REVOKE ALL ON branchlab_g0.repair_read_frames FROM PUBLIC;
