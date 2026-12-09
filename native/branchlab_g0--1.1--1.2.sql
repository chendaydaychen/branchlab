-- A row is the finalization marker. Existing G0/masks are not rewritten.
-- Routing descriptors reuse immutable G0 + frozen masks; no cell/consumer edges.
CREATE TABLE branchlab_g0.core_graphs (
    graph text PRIMARY KEY REFERENCES branchlab_g0.graphs(id) ON DELETE CASCADE,
    internal_sql_ids bigint[] NOT NULL,
    physical_data_nodes bigint[] NOT NULL,
    logical_reads jsonb NOT NULL CHECK (jsonb_typeof(logical_reads)='array'),
    write_set jsonb NOT NULL CHECK (jsonb_typeof(write_set)='array'),
    stats jsonb NOT NULL CHECK (jsonb_typeof(stats)='object'),
    CHECK (array_position(internal_sql_ids,NULL) IS NULL),
    CHECK (array_position(physical_data_nodes,NULL) IS NULL)
);
REVOKE ALL ON branchlab_g0.core_graphs FROM PUBLIC;
