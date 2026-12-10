CREATE TABLE branchlab_g0.reuse_plans (
    graph text PRIMARY KEY REFERENCES branchlab_g0.graphs ON DELETE CASCADE,
    plan jsonb NOT NULL,
    compiled jsonb NOT NULL
);
CREATE TABLE branchlab_g0.repair_attempts (
    id uuid PRIMARY KEY,
    source text NOT NULL REFERENCES branchlab_g0.graphs ON DELETE CASCADE,
    scratch text NOT NULL UNIQUE REFERENCES branchlab_g0.graphs ON DELETE CASCADE,
    xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    report jsonb NOT NULL,
    eager boolean NOT NULL,
    finished boolean NOT NULL DEFAULT false
);
CREATE UNIQUE INDEX one_active_repair ON branchlab_g0.repair_attempts(source) WHERE NOT finished;
CREATE TABLE branchlab_g0.repair_steps (
    attempt uuid NOT NULL REFERENCES branchlab_g0.repair_attempts ON DELETE CASCADE,
    original bigint NOT NULL,
    initial jsonb NOT NULL,
    candidate bigint UNIQUE,
    decision text,
    evidence jsonb,
    step_token uuid,
    model_request jsonb,
    model_output jsonb,
    PRIMARY KEY (attempt,original)
);
REVOKE ALL ON branchlab_g0.reuse_plans, branchlab_g0.repair_attempts, branchlab_g0.repair_steps FROM PUBLIC;
