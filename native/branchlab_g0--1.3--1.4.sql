-- Sparse immutable G2 overlay. Residual routes remain in the frozen G1 store.
CREATE TABLE branchlab_g0.semantic_graphs (
    graph text PRIMARY KEY REFERENCES branchlab_g0.semantic_plans(graph) ON DELETE CASCADE,
    stats jsonb NOT NULL CHECK (jsonb_typeof(stats)='object')
);
CREATE TABLE branchlab_g0.semantic_route_coverage (
    graph text NOT NULL REFERENCES branchlab_g0.semantic_graphs(graph) ON DELETE CASCADE,
    data_node_id bigint NOT NULL,
    via_sql_id bigint NOT NULL,
    edge_id bigint NOT NULL,
    target_id bigint NOT NULL,
    svn_id integer NOT NULL,
    PRIMARY KEY(graph,data_node_id,edge_id,svn_id),
    FOREIGN KEY(graph,svn_id) REFERENCES branchlab_g0.semantic_nodes(graph,svn_id) ON DELETE CASCADE,
    FOREIGN KEY(graph,data_node_id) REFERENCES branchlab_g0.nodes(graph,id) ON DELETE CASCADE,
    FOREIGN KEY(graph,via_sql_id) REFERENCES branchlab_g0.nodes(graph,id) ON DELETE CASCADE,
    FOREIGN KEY(graph,target_id) REFERENCES branchlab_g0.nodes(graph,id) ON DELETE CASCADE
);
CREATE INDEX semantic_coverage_by_svn ON branchlab_g0.semantic_route_coverage(graph,svn_id);
REVOKE ALL ON branchlab_g0.semantic_graphs,branchlab_g0.semantic_route_coverage FROM PUBLIC;
