CREATE SCHEMA branchlab_g0;
REVOKE ALL ON SCHEMA branchlab_g0 FROM PUBLIC;
GRANT USAGE ON SCHEMA branchlab_g0 TO PUBLIC;

-- Persistent logical graphs, independent of PostgreSQL transaction boundaries.
-- Session identity prevents another backend from mutating or reading a graph.
CREATE TABLE branchlab_g0.graphs (
    id text PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 200),
    owner name NOT NULL DEFAULT session_user,
    backend integer NOT NULL DEFAULT pg_backend_pid(),
    backend_start timestamptz NOT NULL,
    start_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
    sealed boolean NOT NULL DEFAULT false
);
CREATE TABLE branchlab_g0.relations (
    graph text REFERENCES branchlab_g0.graphs ON DELETE CASCADE,
    relid oid NOT NULL,
    pk text[] NOT NULL,
    signature jsonb NOT NULL,
    PRIMARY KEY (graph, relid)
);
CREATE TABLE branchlab_g0.nodes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    graph text NOT NULL REFERENCES branchlab_g0.graphs ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('Data','SQL','LLM')),
    event text,
    request jsonb,
    body jsonb NOT NULL,
    UNIQUE (graph, id),
    UNIQUE (graph, event)
);
CREATE UNIQUE INDEX data_version_identity ON branchlab_g0.nodes
    (graph, (body->>'table_id'), (body->'row_id'),
     (body->>'column_id'), (body->>'version_ref'))
    WHERE kind='Data' AND body->>'version_ref' IS NOT NULL;
CREATE INDEX data_logical_identity ON branchlab_g0.nodes
    (graph, (body->>'table_id'), (body->'row_id'), (body->>'column_id'))
    WHERE kind='Data';
CREATE TABLE branchlab_g0.edges (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    graph text NOT NULL REFERENCES branchlab_g0.graphs ON DELETE CASCADE,
    src bigint NOT NULL,
    dst bigint NOT NULL,
    type text NOT NULL CHECK (type IN
        ('READ','DATA_FLOW','OUTPUT','CONTROL','WRITE','READ_OWN_WRITE')),
    data_set jsonb NOT NULL DEFAULT '{"data_nodes":[],"logical_reads":[]}',
    FOREIGN KEY (graph,src) REFERENCES branchlab_g0.nodes(graph,id),
    FOREIGN KEY (graph,dst) REFERENCES branchlab_g0.nodes(graph,id),
    UNIQUE (graph,src,dst,type)
);
-- These indexes are the incoming/outgoing adjacency maps.
CREATE INDEX outgoing_edges ON branchlab_g0.edges(graph,src,id);
CREATE INDEX incoming_edges ON branchlab_g0.edges(graph,dst,id);
REVOKE ALL ON ALL TABLES IN SCHEMA branchlab_g0 FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA branchlab_g0 FROM PUBLIC;

CREATE FUNCTION branchlab_g0.call(operation text, payload jsonb)
RETURNS jsonb
AS 'MODULE_PATHNAME', 'branchlab_g0_call'
LANGUAGE C VOLATILE STRICT SECURITY DEFINER
SET search_path = pg_catalog, branchlab_g0
SET row_security = on;
COMMENT ON FUNCTION branchlab_g0.call(text,jsonb) IS
'G0 controlled execution API. Graphs belong to the creating login and backend session. Explicit release deletes retained history. Full values are returned only through explicit inspection.';
