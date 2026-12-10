ALTER TABLE branchlab_g0.graphs ADD COLUMN execution_mode text NOT NULL DEFAULT 'legacy'
    CHECK (execution_mode IN ('legacy','staged'));
CREATE TABLE branchlab_g0.private_write_set (
    graph text NOT NULL REFERENCES branchlab_g0.graphs(id) ON DELETE CASCADE,
    intent_id uuid NOT NULL,
    producer_sql_id bigint NOT NULL,
    relid oid NOT NULL,
    operation text NOT NULL CHECK (operation='INSERT'),
    row_id jsonb NOT NULL CHECK (jsonb_typeof(row_id)='object'),
    row_value jsonb NOT NULL CHECK (jsonb_typeof(row_value)='object'),
    intent_version_ref text NOT NULL,
    observation_snapshot text NOT NULL,
    PRIMARY KEY(graph,intent_id),
    UNIQUE(graph,producer_sql_id),
    UNIQUE(graph,relid,row_id),
    CHECK(intent_version_ref='staged:' || intent_id::text),
    FOREIGN KEY(graph,producer_sql_id) REFERENCES branchlab_g0.nodes(graph,id) ON DELETE CASCADE,
    FOREIGN KEY(graph,relid) REFERENCES branchlab_g0.relations(graph,relid) ON DELETE CASCADE
);
REVOKE ALL ON branchlab_g0.private_write_set FROM PUBLIC;
