-- Derived layer only: original G0 tables, records and API semantics unchanged.
ALTER TABLE branchlab_g0.edges ADD CONSTRAINT edges_graph_id_key UNIQUE(graph,id);
CREATE TABLE branchlab_g0.shared_sets (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    graph text NOT NULL REFERENCES branchlab_g0.graphs(id) ON DELETE CASCADE,
    source_sql_id bigint NOT NULL,
    size integer NOT NULL CHECK (size BETWEEN 0 AND 1000000),
    logical_reads jsonb NOT NULL CHECK (jsonb_typeof(logical_reads)='array'),
    UNIQUE(graph,source_sql_id),
    UNIQUE(graph,id),
    FOREIGN KEY(graph,source_sql_id) REFERENCES branchlab_g0.nodes(graph,id) ON DELETE CASCADE
);
CREATE TABLE branchlab_g0.set_positions (
    graph text NOT NULL,
    universe_id bigint NOT NULL,
    position integer NOT NULL CHECK (position>=0),
    data_node_id bigint NOT NULL,
    table_id oid NOT NULL,
    row_id jsonb NOT NULL CHECK (jsonb_typeof(row_id)='object'),
    column_id text NOT NULL,
    PRIMARY KEY(universe_id,position),
    UNIQUE(universe_id,data_node_id),
    FOREIGN KEY(graph,universe_id) REFERENCES branchlab_g0.shared_sets(graph,id) ON DELETE CASCADE,
    FOREIGN KEY(graph,data_node_id) REFERENCES branchlab_g0.nodes(graph,id) ON DELETE CASCADE
);
-- Sparse postings: each hit is a position, never a row-sized dense bitmap.
-- Oversized JSONB keys explicitly fail the B-tree insert and roll back init.
CREATE INDEX set_row_positions ON branchlab_g0.set_positions(universe_id,table_id,row_id,position);
CREATE INDEX set_column_positions ON branchlab_g0.set_positions(universe_id,table_id,column_id,position);
-- Reverse FK lookup is essential when release deletes many G0 Data nodes.
CREATE INDEX set_data_owner ON branchlab_g0.set_positions(graph,data_node_id);
CREATE TABLE branchlab_g0.edge_effective_sets (
    graph text NOT NULL,
    edge_id bigint PRIMARY KEY,
    universe_id bigint NOT NULL,
    mask bytea NOT NULL,
    FOREIGN KEY(graph,edge_id) REFERENCES branchlab_g0.edges(graph,id) ON DELETE CASCADE,
    FOREIGN KEY(graph,universe_id) REFERENCES branchlab_g0.shared_sets(graph,id) ON DELETE CASCADE
);
CREATE INDEX effective_universe_owner ON branchlab_g0.edge_effective_sets(graph,universe_id);
REVOKE ALL ON branchlab_g0.shared_sets,branchlab_g0.set_positions,branchlab_g0.edge_effective_sets FROM PUBLIC;
REVOKE ALL ON SEQUENCE branchlab_g0.shared_sets_id_seq FROM PUBLIC;
