-- Definitions only: no G1 path is changed or gated by these nodes.
CREATE TABLE branchlab_g0.semantic_plans (
    graph text PRIMARY KEY REFERENCES branchlab_g0.core_graphs(graph) ON DELETE CASCADE,
    plan jsonb NOT NULL CHECK (jsonb_typeof(plan)='object')
);
CREATE TABLE branchlab_g0.semantic_nodes (
    graph text NOT NULL REFERENCES branchlab_g0.semantic_plans(graph) ON DELETE CASCADE,
    svn_id integer NOT NULL CHECK (svn_id>0),
    rule_id text NOT NULL,
    definition jsonb NOT NULL CHECK (jsonb_typeof(definition)='object'),
    PRIMARY KEY(graph,svn_id),
    UNIQUE(graph,rule_id)
);
REVOKE ALL ON branchlab_g0.semantic_plans,branchlab_g0.semantic_nodes FROM PUBLIC;
