CREATE TABLE branchlab_g0.logical_transactions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner name NOT NULL DEFAULT session_user,
    backend integer NOT NULL DEFAULT pg_backend_pid(),
    backend_start timestamptz NOT NULL,
    active_graph text NOT NULL REFERENCES branchlab_g0.graphs,
    generation integer NOT NULL DEFAULT 0 CHECK (generation >= 0),
    max_repairs integer NOT NULL CHECK (max_repairs BETWEEN 1 AND 10),
    attempts_started integer NOT NULL DEFAULT 0 CHECK (attempts_started BETWEEN 0 AND max_repairs),
    task jsonb NOT NULL,
    eager boolean NOT NULL DEFAULT false,
    last_round_xid xid8
);
CREATE TABLE branchlab_g0.transaction_generations (
    transaction_id uuid NOT NULL REFERENCES branchlab_g0.logical_transactions ON DELETE CASCADE,
    graph text PRIMARY KEY REFERENCES branchlab_g0.graphs,
    generation integer NOT NULL CHECK (generation >= 0),
    parent text,
    attempt uuid UNIQUE REFERENCES branchlab_g0.repair_attempts,
    state text NOT NULL CHECK (state IN ('BUILDING','READY','ACTIVE','RETIRED')),
    stage text NOT NULL CHECK (stage IN ('REPLAYING','G0_READY','G1_READY','G2_READY')),
    g0_digest text,
    derived_digest text,
    core_plan jsonb,
    semantic_plan jsonb,
    UNIQUE(transaction_id,graph),
    FOREIGN KEY(transaction_id,parent) REFERENCES branchlab_g0.transaction_generations(transaction_id,graph),
    CHECK ((generation=0)=(parent IS NULL AND attempt IS NULL)),
    CHECK (generation=0 OR parent IS NOT NULL AND attempt IS NOT NULL),
    CHECK ((state='BUILDING')=(stage<>'G2_READY'))
);
ALTER TABLE branchlab_g0.logical_transactions ADD FOREIGN KEY (id,active_graph)
    REFERENCES branchlab_g0.transaction_generations(transaction_id,graph) DEFERRABLE INITIALLY DEFERRED;
CREATE UNIQUE INDEX one_active_generation ON branchlab_g0.transaction_generations(transaction_id) WHERE state='ACTIVE';
CREATE UNIQUE INDEX one_pending_generation ON branchlab_g0.transaction_generations(transaction_id) WHERE state IN ('BUILDING','READY');
CREATE UNIQUE INDEX one_published_generation ON branchlab_g0.transaction_generations(transaction_id,generation) WHERE state IN ('ACTIVE','RETIRED');
REVOKE ALL ON branchlab_g0.logical_transactions, branchlab_g0.transaction_generations FROM PUBLIC;
