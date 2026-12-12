-- Sealed server-side views. No backfill: old masks do not describe model intent.
CREATE TABLE branchlab_g0.plan_requests (
    graph text REFERENCES branchlab_g0.graphs ON DELETE CASCADE,
    phase text CHECK (phase IN ('core','semantics')),
    nonce uuid NOT NULL DEFAULT gen_random_uuid(),
    revision uuid NOT NULL,
    parent_revision uuid,
    settings jsonb NOT NULL,
    proposal jsonb NOT NULL,
    PRIMARY KEY(graph,phase)
);
CREATE TABLE branchlab_g0.plan_reuse_records (
    graph text REFERENCES branchlab_g0.graphs ON DELETE CASCADE,
    family text CHECK (family IN ('pruning','svn','reuse')),
    creation xid8 NOT NULL,
    revision uuid NOT NULL,
    parent_graph text,
    parent_revision uuid,
    attempt uuid,
    generation integer NOT NULL,
    task jsonb NOT NULL,
    protocol jsonb NOT NULL,
    view_data jsonb NOT NULL,
    plan jsonb NOT NULL,
    decision text NOT NULL,
    request jsonb NOT NULL,
    PRIMARY KEY(graph,family)
);
REVOKE ALL ON branchlab_g0.plan_requests,branchlab_g0.plan_reuse_records FROM PUBLIC;

-- Records are append-only. DELETE and TRUNCATE invalidate the graph marker.
CREATE FUNCTION branchlab_g0.plan_no_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'immutable plan evidence';
END $$;
REVOKE ALL ON FUNCTION branchlab_g0.plan_no_update() FROM PUBLIC;
CREATE TRIGGER immutable_record BEFORE UPDATE ON branchlab_g0.plan_reuse_records
FOR EACH ROW EXECUTE FUNCTION branchlab_g0.plan_no_update();
CREATE TRIGGER immutable_request BEFORE UPDATE ON branchlab_g0.plan_requests
FOR EACH ROW EXECUTE FUNCTION branchlab_g0.plan_no_update();
DO $$
DECLARE tab text;
BEGIN
    FOREACH tab IN ARRAY ARRAY['plan_reuse_records','plan_requests','reuse_plans','private_write_set'] LOOP
        EXECUTE format('CREATE TRIGGER plan_delete AFTER DELETE ON branchlab_g0.%I REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION branchlab_g0.revise_frozen_graphs()',tab);
        EXECUTE format('CREATE TRIGGER plan_truncate AFTER TRUNCATE ON branchlab_g0.%I FOR EACH STATEMENT EXECUTE FUNCTION branchlab_g0.revise_frozen_graphs()',tab);
        IF tab IN ('reuse_plans','private_write_set') THEN
            EXECUTE format('CREATE TRIGGER plan_update AFTER UPDATE ON branchlab_g0.%I REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION branchlab_g0.revise_frozen_graphs()',tab);
            EXECUTE format('CREATE TRIGGER plan_insert AFTER INSERT ON branchlab_g0.%I REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION branchlab_g0.revise_frozen_graphs()',tab);
        END IF;
    END LOOP;
END $$;

-- Only typed request references are normalized. Never walk arbitrary business JSON.
CREATE FUNCTION branchlab_g0.plan_request_view(req jsonb, names jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE k text; result jsonb := req - 'graph';
BEGIN
    FOREACH k IN ARRAY ARRAY['inputs','controls'] LOOP
        result := result || jsonb_build_object(k,ARRAY(
            SELECT names->x FROM jsonb_array_elements_text(req->k) WITH ORDINALITY r(x,i) ORDER BY i));
    END LOOP;
    IF req ? 'bindings' THEN
        result := result || jsonb_build_object('bindings',ARRAY(
            SELECT b || jsonb_build_object('node',names->(b->>'node'))
            FROM jsonb_array_elements(req->'bindings') WITH ORDINALITY r(b,i) ORDER BY i));
    END IF;
    RETURN result;
END $$;
REVOKE ALL ON FUNCTION branchlab_g0.plan_request_view(jsonb,jsonb) FROM PUBLIC;

-- Data version identity is opaque. Dense ranks distinguish observations of
-- different versions of one logical cell without exposing physical tokens.
CREATE FUNCTION branchlab_g0.plan_view(g text, task_value jsonb, derived boolean) RETURNS jsonb
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,branchlab_g0 AS $$
DECLARE names jsonb; answer jsonb;
BEGIN
    SELECT jsonb_object_agg(id,event) INTO names FROM nodes WHERE graph=g AND kind<>'Data';
    IF (SELECT count(*) FROM edges WHERE graph=g AND type='READ') > 100000 THEN
        RAISE EXCEPTION 'plan read capacity exceeded';
    END IF;
    WITH execs AS MATERIALIZED (SELECT id,kind,event,body FROM nodes WHERE graph=g AND kind<>'Data'),
    cells AS MATERIALIZED (
        SELECT e.dst sql_id,e.src data_id,b,
            dense_rank() OVER (PARTITION BY b->'table_id',b->'row_id',b->'column_id' ORDER BY e.src) occurrence
        FROM edges e CROSS JOIN LATERAL
        (SELECT body b,graph,kind FROM nodes WHERE id=e.src OFFSET 0) d
        WHERE e.graph=g AND e.type='READ' AND d.graph=g AND d.kind='Data'),
    reads AS (
        SELECT sql_id,jsonb_agg(jsonb_build_array(b->'table_id',b->'row_id',b->'column_id',
            b->'value_ref',names->(b->>'producer'),occurrence) ORDER BY data_id) data
        FROM cells GROUP BY sql_id),
    paths AS (
        SELECT x.edge_id,jsonb_agg(p.position ORDER BY p.position) positions
        FROM edge_effective_sets x JOIN set_positions p ON p.graph=x.graph AND p.universe_id=x.universe_id
        WHERE derived AND x.graph=g AND get_bit(x.mask,p.position)=1 GROUP BY x.edge_id)
    SELECT jsonb_build_object('version','semantic_view_v1','task',task_value,
        'tables',ARRAY(SELECT to_jsonb(r)-'graph' FROM relations r WHERE graph=g ORDER BY relid),
        'nodes',ARRAY(SELECT jsonb_build_object('event',n.event,'kind',n.kind,
            'request',plan_request_view(n.body->'original_request',names),
            'parameters',plan_request_view(n.body->'parameters',names),
            'result',n.body->'result_ref','output',n.body->'output_ref',
            'logical',n.body->'logical_dependencies','keys',n.body->'pre_read_keys',
            'reads',coalesce(r.data,'[]'),
            'prior',ARRAY(SELECT names->w.producer_sql_id::text FROM
                jsonb_array_elements_text(n.body->'visible_intent_refs') WITH ORDINALITY a(ref,i)
                JOIN private_write_set w ON w.graph=g AND w.intent_id=ref::uuid ORDER BY i),
            'write',(SELECT jsonb_build_array(w.relid,w.operation,w.row_id,w.row_value)
                FROM private_write_set w WHERE w.graph=g AND w.producer_sql_id=n.id),
            'internal',derived AND EXISTS(SELECT 1 FROM core_graphs c WHERE c.graph=g AND n.id=ANY(c.internal_sql_ids)))
            FROM execs n LEFT JOIN reads r ON n.id=r.sql_id ORDER BY n.id),
        'edges',ARRAY(SELECT jsonb_build_array(names->e.src::text,names->e.dst::text,e.type,
            CASE WHEN derived AND e.type='DATA_FLOW' THEN coalesce(p.positions,'[]') END)
            FROM edges e LEFT JOIN paths p ON p.edge_id=e.id WHERE e.graph=g AND e.type NOT IN ('READ','WRITE')
            ORDER BY e.src,e.dst,e.type COLLATE "C")) INTO answer;
    IF octet_length(answer::text)>1048576 THEN RAISE EXCEPTION 'semantic view exceeds 1 MiB'; END IF;
    RETURN answer;
END $$;
REVOKE ALL ON FUNCTION branchlab_g0.plan_view(text,jsonb,boolean) FROM PUBLIC;
