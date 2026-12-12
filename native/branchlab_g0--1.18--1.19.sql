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
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,branchlab_g0,pg_temp AS $$
DECLARE names jsonb; answer jsonb;
BEGIN
    SELECT jsonb_object_agg(id,event) INTO names FROM nodes WHERE graph=g AND kind<>'Data';
    IF (SELECT count(*) FROM edges WHERE graph=g AND type='READ') > 100000 OR
       (SELECT count(*) FROM nodes WHERE graph=g AND kind<>'Data') > 1000 THEN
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

-- Build handles from the completed attempt, never from names or an ID delta.
CREATE FUNCTION branchlab_g0.plan_mapping(parent_id text, g text, a uuid) RETURNS jsonb
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,branchlab_g0,pg_temp AS $$
DECLARE ids jsonb; links jsonb; roles jsonb; n integer;
BEGIN
    SELECT count(*),jsonb_object_agg(s.original,s.candidate) INTO n,ids
    FROM repair_steps s JOIN nodes old ON old.id=s.original AND old.graph=parent_id
    JOIN nodes cur ON cur.id=s.candidate AND cur.graph=g
    WHERE s.attempt=a AND old.kind=cur.kind AND old.kind IN ('SQL','LLM')
      AND old.event COLLATE "C"=cur.event AND s.decision IS NOT NULL;
    IF n<>(SELECT count(*) FROM repair_steps WHERE attempt=a)
       OR n<>(SELECT count(*) FROM nodes WHERE graph=g AND kind<>'Data')
       OR n<>(SELECT count(*) FROM nodes WHERE graph=parent_id AND kind<>'Data')
       OR NOT EXISTS(SELECT 1 FROM repair_attempts WHERE id=a AND finished AND source=parent_id AND scratch=g)
    THEN RAISE EXCEPTION 'invalid plan execution mapping'; END IF;
    -- The graph-local (src,dst,type) constraint makes this a unique lookup.
    -- Avoid scanning all source READ edges once per candidate READ edge.
    SELECT jsonb_object_agg(src||':'||dst||':'||type,id) INTO roles FROM edges
        WHERE graph=g AND type IN ('DATA_FLOW','OUTPUT','CONTROL');
    SELECT count(mapped),jsonb_object_agg(id,mapped) INTO n,links FROM (
        SELECT e.id,roles->((ids->>e.src::text)||':'||(ids->>e.dst::text)||':'||e.type) mapped
        FROM edges e WHERE e.graph=parent_id AND e.type IN ('DATA_FLOW','OUTPUT','CONTROL')
    ) m;
    IF n<>(SELECT count(*) FROM edges WHERE graph=parent_id AND type IN ('DATA_FLOW','OUTPUT','CONTROL'))
       OR n<>(SELECT count(*) FROM edges WHERE graph=g AND type IN ('DATA_FLOW','OUTPUT','CONTROL'))
    THEN RAISE EXCEPTION 'invalid plan edge mapping'; END IF;
    RETURN jsonb_build_object('nodes',ids,'edges',links);
END $$;
REVOKE ALL ON FUNCTION branchlab_g0.plan_mapping(text,text,uuid) FROM PUBLIC;

CREATE FUNCTION branchlab_g0.plan_remap(f text, p jsonb, mapping jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    ids jsonb := mapping->'nodes';
    key_list text := CASE WHEN f='reuse' THEN 'contracts' ELSE 'rules' END;
    target text := CASE f WHEN 'pruning' THEN 'target_llm_id' WHEN 'svn' THEN 'protected_result' ELSE 'protected_result_id' END;
    r jsonb; b jsonb; binds jsonb; parts jsonb; rules jsonb := '[]';
BEGIN
    FOR r IN SELECT value FROM jsonb_array_elements(p->key_list) LOOP
        r := r || jsonb_build_object(target,ids->(r->>target));
        IF f='pruning' THEN
            r := r || jsonb_build_object('source_sql_id',ids->(r->>'source_sql_id'));
        ELSE
            binds := '[]';
            FOR b IN SELECT value FROM jsonb_array_elements(r->'bindings') LOOP
                b := b || jsonb_build_object('source_sql_id',ids->(b->>'source_sql_id'));
                IF f='reuse' THEN
                    SELECT jsonb_object_agg(k,CASE WHEN v->>'kind'='upstream_output'
                        THEN v||jsonb_build_object('node_id',ids->(v->>'node_id')) ELSE v END)
                    INTO parts FROM jsonb_each(b->'row_key') x(k,v);
                    b := b || jsonb_build_object('row_key',parts);
                END IF;
                binds := binds || jsonb_build_array(b);
            END LOOP;
            r := r || jsonb_build_object('bindings',binds);
            IF f='reuse' THEN
                r := r || jsonb_build_object('covered_input_edge_ids',ARRAY(
                    SELECT mapping->'edges'->e FROM jsonb_array_elements_text(r->'covered_input_edge_ids')
                    WITH ORDINALITY x(e,i) ORDER BY i));
            END IF;
        END IF;
        rules := rules || jsonb_build_array(r);
    END LOOP;
    RETURN jsonb_set(p,ARRAY[key_list],rules);
END $$;
REVOKE ALL ON FUNCTION branchlab_g0.plan_remap(text,jsonb,jsonb) FROM PUBLIC;

-- A semantics record seals the previous phase. Each record is tied to the
-- graph's start xid and the exact committed revision produced by installation.
CREATE FUNCTION branchlab_g0.plan_check(g text, phase_name text) RETURNS void
LANGUAGE plpgsql SET search_path=pg_catalog,branchlab_g0,pg_temp AS $$
DECLARE rev uuid;
BEGIN
    SELECT revision INTO STRICT rev FROM frozen_graph_revisions WHERE graph=g FOR SHARE;
    IF NOT EXISTS(SELECT 1 FROM plan_reuse_records r JOIN graphs t ON t.id=r.graph
        WHERE r.graph=g AND r.creation=t.start_xid AND r.revision=rev
        AND r.family=CASE WHEN phase_name='core' THEN 'pruning' ELSE 'svn' END)
    THEN RAISE EXCEPTION 'stale installed plan revision'; END IF;
    IF phase_name='semantics' AND (SELECT count(*) FROM plan_reuse_records r
        JOIN graphs t ON t.id=r.graph JOIN plan_requests q ON q.graph=r.graph AND q.phase='semantics'
        WHERE r.graph=g AND r.creation=t.start_xid AND r.revision=CASE WHEN r.family='pruning' THEN q.revision ELSE rev END
          AND (r.family='pruning' OR r.plan::text COLLATE "C"=CASE WHEN r.family='svn'
            THEN (SELECT plan::text FROM semantic_plans WHERE graph=g)
            ELSE (SELECT plan::text FROM reuse_plans WHERE graph=g) END))<>3
    THEN RAISE EXCEPTION 'incomplete installed plan evidence'; END IF;
END $$;
REVOKE ALL ON FUNCTION branchlab_g0.plan_check(text,text) FROM PUBLIC;


-- A branch is closed in BOTH directions, including other users of the same
-- relation. The provider must additionally declare semantic independence.
CREATE FUNCTION branchlab_g0.plan_scope(v jsonb, targets jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE STRICT AS $$
WITH RECURSIVE
items AS MATERIALIZED (SELECT n,ord,n->>'event' ev FROM jsonb_array_elements(v->'nodes') WITH ORDINALITY a(n,ord)),
rels AS MATERIALIZED (SELECT DISTINCT ev,l->>'table_id' rel FROM items CROSS JOIN LATERAL
    jsonb_array_elements(nullif(n->'logical','null')) l),
links AS MATERIALIZED (
    SELECT e->>0 a,e->>1 b FROM jsonb_array_elements(v->'edges') e
    UNION SELECT ev,ref FROM items CROSS JOIN LATERAL jsonb_array_elements_text(n->'prior') ref
    UNION SELECT ev,min(ev) OVER (PARTITION BY rel) FROM rels),
closed(ev) AS (
    SELECT jsonb_array_elements_text(targets)
    UNION SELECT CASE WHEN a=c.ev THEN b ELSE a END FROM closed c JOIN links ON a=c.ev OR b=c.ev)
SELECT jsonb_build_object('version',v->'version','task',v->'task','tables',v->'tables',
    'nodes',ARRAY(SELECT n FROM items JOIN closed USING(ev) ORDER BY ord),
    'edges',ARRAY(SELECT e FROM jsonb_array_elements(v->'edges') WITH ORDINALITY z(e,i)
        WHERE e->>0 IN (SELECT ev FROM closed) ORDER BY i))
$$;
REVOKE ALL ON FUNCTION branchlab_g0.plan_scope(jsonb,jsonb) FROM PUBLIC;

CREATE FUNCTION branchlab_g0.plan_decide(g text, f text, v jsonb, cfg jsonb, prev text, mapping jsonb, validate boolean)
RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path=pg_catalog,branchlab_g0,pg_temp AS $$
DECLARE
    old plan_reuse_records%ROWTYPE;
    all_targets jsonb; kept jsonb := '[]'; needed jsonb := '[]'; t jsonb;
    why text; decision_name text; remapped jsonb; ctx jsonb; handles jsonb;
    scoped boolean := cfg->>'scope'='independent_branch_v1';
    key_list text := CASE WHEN f='reuse' THEN 'contracts' ELSE 'rules' END;
    target text := CASE f WHEN 'pruning' THEN 'target_llm_id' WHEN 'svn' THEN 'protected_result' ELSE 'protected_result_id' END;
BEGIN
    SELECT to_jsonb(ARRAY(SELECT n->>'event' FROM jsonb_array_elements(v->'nodes') WITH ORDINALITY z(n,i)
        WHERE n->>'kind'='LLM' ORDER BY i)) INTO all_targets;
    IF cfg IS NULL OR cfg='null' THEN
        RETURN jsonb_build_object('decision','CONSERVATIVE_EMPTY','reason','no_callback',
            'kept',kept,'needed',needed,'retained',jsonb_build_object('version',1,key_list,'[]'::jsonb));
    END IF;
    IF (cfg->>'version'='semantic_view_v1' AND jsonb_typeof(cfg->'config_id')='string'
        AND length(cfg->>'config_id') BETWEEN 1 AND 256 AND cfg->>'scope' IN ('whole_transaction','independent_branch_v1')
        AND cfg-ARRAY['version','config_id','scope']='{}') IS NOT TRUE
    THEN RAISE EXCEPTION 'unsupported plan protocol'; END IF;
    SELECT * INTO old FROM plan_reuse_records WHERE graph=prev AND family=f;
    IF NOT validate THEN why:='full_requested';
    ELSIF NOT FOUND OR old.decision='CONSERVATIVE_EMPTY' THEN why:='missing_record';
    ELSIF EXISTS(SELECT 1 FROM jsonb_array_elements(v->'tables') tbl,
        jsonb_array_elements(tbl->'signature') col WHERE col->>2 NOT IN ('20','21','23','1700','16','25','1043'))
        OR EXISTS(SELECT 1 FROM jsonb_array_elements(v->'nodes') n,jsonb_array_elements(n->'reads') cell
          WHERE cell->>3 IN ('NaN','Infinity','-Infinity'))
    THEN why:='unsupported';
    ELSIF old.task::text COLLATE "C"<>(v->'task')::text THEN why:='task_changed';
    ELSIF old.protocol::text COLLATE "C"<>cfg::text THEN why:='config_changed';
    ELSIF old.view_data::text COLLATE "C"=v::text THEN
        kept:=all_targets; why:='exact_view';
    ELSIF scoped AND jsonb_array_length(all_targets)>0 THEN
        FOR t IN SELECT value FROM jsonb_array_elements(all_targets) LOOP
            IF plan_scope(old.view_data,jsonb_build_array(t))::text COLLATE "C" =
               plan_scope(v,jsonb_build_array(t))::text THEN
                kept:=kept||jsonb_build_array(t);
            ELSE needed:=needed||jsonb_build_array(t); END IF;
        END LOOP;
        why:='scope_changed';
    ELSE why:='full_view_changed'; END IF;

    IF why='exact_view' OR kept<>'[]' THEN
        remapped:=plan_remap(f,old.plan,mapping);
        IF needed<>'[]' THEN
            remapped:=jsonb_set(remapped,ARRAY[key_list],to_jsonb(ARRAY(
                SELECT r FROM jsonb_array_elements(remapped->key_list) WITH ORDINALITY a(r,i)
                JOIN nodes n ON n.id=(r->>target)::bigint AND n.graph=g
                WHERE kept ? n.event ORDER BY i)));
            decision_name:='REGENERATE_GROUPS';
        ELSE decision_name:=CASE WHEN why='exact_view' THEN 'REUSE_EXACT_VIEW' ELSE 'REUSE_SCOPED_GROUP' END;
        END IF;
    ELSE
        needed:=all_targets; decision_name:='REGENERATE_FULL';
        remapped:=jsonb_build_object('version',1,key_list,'[]'::jsonb);
    END IF;
    IF decision_name LIKE 'REGENERATE%' THEN
        ctx:=CASE WHEN decision_name='REGENERATE_GROUPS' THEN plan_scope(v,needed) ELSE v END;
        WITH selected AS (SELECT id,event FROM nodes WHERE graph=g AND event IN
            (SELECT n->>'event' FROM jsonb_array_elements(ctx->'nodes') n))
        SELECT jsonb_build_object('nodes',coalesce((SELECT jsonb_object_agg(event,id) FROM selected),'{}'),
            'edges',ARRAY(SELECT jsonb_build_object('id',e.id,'src',e.src,'dst',e.dst,'type',e.type)
            FROM edges e JOIN selected s ON s.id=e.src JOIN selected d ON d.id=e.dst
            WHERE e.graph=g ORDER BY e.id)) INTO handles;
        ctx:=ctx||jsonb_build_object('handles',handles,'family',f,'needed',needed,'kept',kept,'protocol',cfg);
        IF octet_length(ctx::text)>1048576 THEN RAISE EXCEPTION 'semantic context exceeds 1 MiB'; END IF;
    END IF;
    RETURN jsonb_build_object('decision',decision_name,'reason',why,'kept',kept,'needed',needed,
        'retained',remapped,'context',ctx,'mapped_rules',jsonb_array_length(remapped->key_list),
        'source_available',old.graph IS NOT NULL);
END $$;
REVOKE ALL ON FUNCTION branchlab_g0.plan_decide(text,text,jsonb,jsonb,text,jsonb,boolean) FROM PUBLIC;

CREATE FUNCTION branchlab_g0.plan_merge(g text,f text,d jsonb,reply jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,branchlab_g0,pg_temp AS $$
DECLARE
    key_list text := CASE WHEN f='reuse' THEN 'contracts' ELSE 'rules' END;
    target text := CASE f WHEN 'pruning' THEN 'target_llm_id' WHEN 'svn' THEN 'protected_result' ELSE 'protected_result_id' END;
    p jsonb := reply->'plan'; entries jsonb; r jsonb; name text;
BEGIN
    IF d->>'decision' NOT LIKE 'REGENERATE%' THEN
        IF reply IS NOT NULL THEN RAISE EXCEPTION 'cannot override retained plan'; END IF;
        RETURN d->'retained';
    END IF;
    IF (reply-ARRAY['scope','groups','plan']='{}' AND reply->'scope'=d#>'{context,protocol,scope}'
        AND reply->'groups'=d->'needed' AND jsonb_typeof(p->key_list)='array'
        AND octet_length(reply::text)<=1048576) IS NOT TRUE THEN
        RAISE EXCEPTION 'invalid plan scope coverage or size';
    END IF;
    FOR r IN SELECT value FROM jsonb_array_elements(p->key_list) LOOP
        SELECT event INTO STRICT name FROM nodes WHERE graph=g AND id=(r->>target)::bigint AND kind='LLM';
        IF NOT (d->'needed' ? name) THEN RAISE EXCEPTION 'rule outside requested group'; END IF;
    END LOOP;
    entries:=(d->'retained'->key_list)||(p->key_list);
    IF f<>'pruning' AND EXISTS(SELECT 1 FROM jsonb_array_elements(entries) x
        GROUP BY coalesce(x->>'rule_id',x->>'contract_id') HAVING count(*)>1)
    THEN RAISE EXCEPTION 'plan group identifier collision' USING ERRCODE='P1190'; END IF;
    p:=jsonb_set(p,ARRAY[key_list],entries);
    IF octet_length(p::text)>1048576 THEN RAISE EXCEPTION 'combined plan exceeds 1 MiB'; END IF;
    RETURN p;
END $$;
REVOKE ALL ON FUNCTION branchlab_g0.plan_merge(text,text,jsonb,jsonb) FROM PUBLIC;


CREATE FUNCTION branchlab_g0.plan_stage(p jsonb, action text) RETURNS jsonb
LANGUAGE plpgsql SET search_path=pg_catalog,branchlab_g0,pg_temp AS $$
DECLARE
    initial boolean := NOT (p ? 'scratch');
    g text := coalesce(p->>'scratch',p->>'graph');
    prev text := CASE WHEN NOT initial THEN p->>'graph' END;
    phase_name text := p->>'phase';
    core boolean := phase_name='core';
    families text[] := CASE WHEN core THEN ARRAY['pruning'] ELSE ARRAY['svn','reuse'] END;
    pr plan_requests%ROWTYPE;
    rev uuid; parent_rev uuid; mapping jsonb; v jsonb; settings_value jsonb; f text;
    decisions jsonb := '{}'; model_data jsonb := '{}'; plans jsonb := '{}'; item jsonb;
    tick timestamptz := clock_timestamp(); view_ms float8; map_ms float8;
    attempt_id uuid := (p->>'attempt_id')::uuid;
    identity_data jsonb; saved jsonb;
    retry boolean := coalesce((p->>'regenerate')::boolean,false);
BEGIN
    IF phase_name IS NULL OR phase_name NOT IN ('core','semantics') OR
       jsonb_typeof(p->'task') NOT IN ('object','string') OR NOT (p ? 'task') OR
       NOT EXISTS(SELECT 1 FROM graphs WHERE id=g AND sealed AND execution_mode='staged')
    THEN RAISE EXCEPTION 'invalid plan phase, task or graph'; END IF;
    IF prev IS NOT NULL THEN
        SELECT revision INTO STRICT parent_rev FROM frozen_graph_revisions WHERE graph=prev FOR SHARE;
        IF EXISTS(SELECT 1 FROM plan_reuse_records WHERE graph=prev) THEN
            PERFORM plan_check(prev,'semantics');
        END IF;
    END IF;
    IF retry AND (initial OR core) THEN RAISE EXCEPTION 'invalid fallback phase'; END IF;
    IF action='prepare' AND core THEN
        INSERT INTO frozen_graph_revisions(graph) SELECT g WHERE NOT EXISTS(SELECT 1 FROM frozen_graph_revisions WHERE graph=g);
    END IF;
    SELECT revision INTO STRICT rev FROM frozen_graph_revisions WHERE graph=g FOR SHARE;
    SELECT * INTO pr FROM plan_requests WHERE graph=g AND phase=phase_name FOR SHARE;
    identity_data:=jsonb_build_object('graph',g,'parent',prev,'attempt',attempt_id,'task',p->'task',
        'generation',coalesce((p->>'generation')::int+1,0),'phase',phase_name);
    IF action='prepare' THEN
        IF (jsonb_typeof(p->'protocol')='object' AND (p->'protocol')-ARRAY['pruning','svn','reuse']='{}'
            AND p->>'mode' IN ('full','validated') AND p->>'origin' IN ('model','stub')) IS NOT TRUE
        THEN RAISE EXCEPTION 'invalid plan configuration'; END IF;
        settings_value:=identity_data||jsonb_build_object('protocol',p->'protocol','mode',p->'mode',
            'origin',p->'origin','internal',p->'internal_sql_ids');
        IF retry AND pr.graph IS NULL THEN RAISE EXCEPTION 'no partial proposal'; END IF;
        IF pr.graph IS NULL THEN
            IF core THEN
                IF EXISTS(SELECT 1 FROM shared_sets WHERE graph=g) OR EXISTS(SELECT 1 FROM core_graphs WHERE graph=g)
                 OR EXISTS(SELECT 1 FROM edge_effective_sets WHERE graph=g)
                THEN RAISE EXCEPTION 'initial capture requires pristine sealed G0'; END IF;
            ELSE
                PERFORM plan_check(g,'core');
                IF NOT EXISTS(SELECT 1 FROM plan_requests WHERE graph=g AND phase='core'
                    AND (settings-'phase'-'internal')::text COLLATE "C"=(settings_value-'phase'-'internal')::text)
                   OR EXISTS(SELECT 1 FROM semantic_plans WHERE graph=g)
                THEN RAISE EXCEPTION 'plan configuration or stage changed'; END IF;
            END IF;
            IF prev IS NOT NULL THEN mapping:=plan_mapping(prev,g,attempt_id); END IF;
            map_ms:=1000*extract(epoch FROM clock_timestamp()-tick);
            tick:=clock_timestamp();
            v:=plan_view(g,p->'task',NOT core);
            view_ms:=1000*extract(epoch FROM clock_timestamp()-tick);
            tick:=clock_timestamp();
            FOREACH f IN ARRAY families LOOP
                item:=plan_decide(g,f,v,p->'protocol'->f,prev,mapping,
                    prev IS NOT NULL AND p->>'mode'='validated');
                decisions:=decisions||jsonb_build_object(f,item);
            END LOOP;
            INSERT INTO plan_requests(graph,phase,revision,parent_revision,settings,proposal)
                VALUES(g,phase_name,rev,parent_rev,settings_value,jsonb_build_object(
                    'view',v,'families',decisions,'map_ms',map_ms,'view_ms',view_ms,
                    'compare_ms',1000*extract(epoch FROM clock_timestamp()-tick)))
                RETURNING * INTO pr;
        ELSIF pr.settings::text COLLATE "C"<>settings_value::text THEN
            RAISE EXCEPTION 'different plan preparation already exists';
        END IF;
    ELSE
        IF pr.graph IS NULL OR (p->>'nonce')::uuid IS DISTINCT FROM pr.nonce OR
           (pr.settings-ARRAY['protocol','mode','origin','internal'])::text COLLATE "C"<>identity_data::text OR
           (jsonb_typeof(p->'responses')='object' AND (p->'responses')-families='{}') IS NOT TRUE
        THEN RAISE EXCEPTION 'invalid plan proposal or responses'; END IF;
        SELECT request INTO saved FROM plan_reuse_records WHERE graph=g AND family=families[1];
        IF saved IS NOT NULL THEN
            IF saved::text COLLATE "C"<>jsonb_build_array(retry,p->'responses')::text THEN RAISE EXCEPTION 'different plan already installed'; END IF;
            RETURN jsonb_build_object('duplicate',true);
        END IF;
    END IF;
    IF pr.revision<>rev OR pr.parent_revision IS DISTINCT FROM parent_rev THEN
        RAISE EXCEPTION 'stale plan proposal';
    END IF;
    IF retry AND NOT EXISTS(SELECT 1 FROM jsonb_each(pr.proposal->'families') x
            WHERE x.value->>'decision'='REGENERATE_GROUPS') THEN
        RAISE EXCEPTION 'fallback requires partial proposal';
    END IF;
    FOREACH f IN ARRAY families LOOP
        item:=pr.proposal->'families'->f;
        IF retry THEN
            item:=plan_decide(g,f,pr.proposal->'view',pr.settings->'protocol'->f,prev,NULL,false)
                ||jsonb_build_object('reason','identifier_collision');
        END IF;
        IF action='prepare' THEN
            model_data:=model_data||jsonb_build_object(f,item-'retained');
        ELSE
            plans:=plans||jsonb_build_object(CASE f WHEN 'pruning' THEN 'plan' ELSE f||'_plan' END,
                plan_merge(g,f,item,p->'responses'->f));
        END IF;
    END LOOP;
    IF action='prepare' THEN
        RETURN (pr.proposal-'view'-'families')||jsonb_build_object('nonce',pr.nonce,'families',model_data,
            'view_bytes',octet_length((pr.proposal->'view')::text),'graph',g,'parent',prev,
            'request_bytes',(SELECT pg_column_size(q.proposal) FROM plan_requests q WHERE q.graph=g AND q.phase=phase_name));
    END IF;
    RETURN plans||jsonb_build_object('origin',pr.settings->'origin','internal_sql_ids',pr.settings->'internal');
END $$;
REVOKE ALL ON FUNCTION branchlab_g0.plan_stage(jsonb,text) FROM PUBLIC;

CREATE FUNCTION branchlab_g0.plan_seal(p jsonb) RETURNS integer
LANGUAGE plpgsql SET search_path=pg_catalog,branchlab_g0,pg_temp AS $$
DECLARE g text := coalesce(p->>'scratch',p->>'graph'); storage integer;
BEGIN
    INSERT INTO plan_reuse_records
    SELECT g,f,t.start_xid,r.revision,q.settings->>'parent',q.parent_revision,
        (q.settings->>'attempt')::uuid,(q.settings->>'generation')::int,q.settings->'task',
        coalesce(q.settings->'protocol'->f,'null'),q.proposal->'view',
        p->(CASE WHEN f='pruning' THEN 'plan' ELSE f||'_plan' END),
        CASE WHEN (p->>'regenerate')::boolean AND d->>'decision'<>'CONSERVATIVE_EMPTY'
             THEN 'REGENERATE_FULL' ELSE d->>'decision' END,
        jsonb_build_array(coalesce((p->>'regenerate')::boolean,false),p->'responses')
    FROM plan_requests q JOIN graphs t ON t.id=q.graph JOIN frozen_graph_revisions r ON r.graph=q.graph,
         jsonb_each(q.proposal->'families') a(f,d)
    WHERE q.graph=g AND q.phase=p->>'phase';
    PERFORM plan_check(g,p->>'phase');
    SELECT sum(pg_column_size(x)) INTO storage FROM plan_reuse_records x WHERE graph=g;
    RETURN storage;
END $$;
REVOKE ALL ON FUNCTION branchlab_g0.plan_seal(jsonb) FROM PUBLIC;

