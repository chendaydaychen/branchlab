/* Semantic certification consumes only the checked post-lock observation. */
#include "postgres.h"
#include "access/xact.h"
#include "executor/spi.h"
#include "portability/instr_time.h"
#include "utils/builtins.h"
#include "core_graph.h"
#include "effective_sets.h"
#include "exact_observation.h"
#include "repair_internal.h"
#include "semantic_commit.h"
#include "semantic_nodes.h"
#include "frozen_graph_runtime.h"

static double
milliseconds_since(instr_time start)
{
    instr_time end;

    INSTR_TIME_SET_CURRENT(end);
    INSTR_TIME_SUBTRACT(end,start);
    return INSTR_TIME_GET_MILLISEC(end);
}

/* Audit old exact reuse, including ancestors of reused outputs. Event and
 * kind supply identity across graph generations, never numeric node IDs. */
bool
bl_validate_exact_reuse_lineage(Jsonb *p)
{
    return !strcmp(bl_repair_one(
        "WITH RECURSIVE lineage(graph) AS (SELECT $1->>'graph' UNION "
        "SELECT g.parent FROM lineage l JOIN branchlab_g0.transaction_generations g ON g.graph=l.graph WHERE g.parent IS NOT NULL),"
        "reused AS (SELECT n.graph,n.id,n.body cur,n.event,old.body prev,old.graph old_graph,old.event old_event "
        "FROM lineage l JOIN branchlab_g0.nodes n ON n.graph=l.graph AND n.kind='LLM' "
        "LEFT JOIN branchlab_g0.nodes old ON old.graph=n.body->>'source_graph' "
        "AND old.id=(n.body->>'source_node')::bigint AND old.kind='LLM' "
        "WHERE n.body->>'execution_origin'='reused_exact') "
        "SELECT NOT EXISTS(SELECT 1 FROM reused r WHERE old_graph IS NULL OR event IS DISTINCT FROM old_event "
        "OR " BL_EXACT_JSON("cur->'output_ref'") " IS DISTINCT FROM " BL_EXACT_JSON("prev->'output_ref'") " "
        "OR " BL_EXACT_JSON("cur->'input_context_ref'->'context'") " IS DISTINCT FROM "
        BL_EXACT_JSON("prev->'input_context_ref'->'context'") " "
        "OR NOT EXISTS(SELECT 1 FROM branchlab_g0.repair_attempts a JOIN branchlab_g0.repair_steps s ON s.attempt=a.id "
        "WHERE a.scratch=r.graph AND a.source=r.old_graph AND a.finished AND s.candidate=r.id "
        "AND s.original=(r.cur->>'source_node')::bigint AND s.decision='REUSE_EXACT') "
        "OR EXISTS(SELECT 1 FROM (VALUES('inputs'),('controls')) types(field) WHERE "
        "jsonb_typeof(r.cur->'input_context_ref'->field) IS DISTINCT FROM 'array' OR "
        "jsonb_typeof(r.prev->'input_context_ref'->field) IS DISTINCT FROM 'array' OR "
        "EXISTS(SELECT 1 FROM (VALUES(r.graph,r.cur),(r.old_graph,r.prev)) history(graph,body) "
        "CROSS JOIN LATERAL jsonb_array_elements_text(history.body->'input_context_ref'->field) a(id) "
        "LEFT JOIN branchlab_g0.nodes n ON n.graph=history.graph AND n.id=a.id::bigint "
        "WHERE n.id IS NULL OR (field='controls' AND n.kind<>'LLM') OR "
        "NOT ((n.kind='LLM' AND n.body ? 'output_ref') OR (n.kind='SQL' AND n.body ? 'result_ref'))) OR "
        "(SELECT jsonb_agg(jsonb_build_array(n.event,n.kind,coalesce(n.body->'result_ref',n.body->'output_ref')) ORDER BY ord) "
        "FROM jsonb_array_elements_text(r.cur->'input_context_ref'->field) WITH ORDINALITY a(id,ord) "
        "LEFT JOIN branchlab_g0.nodes n ON n.graph=r.graph AND n.id=a.id::bigint)::text COLLATE \"C\" "
        "IS DISTINCT FROM "
        "(SELECT jsonb_agg(jsonb_build_array(n.event,n.kind,coalesce(n.body->'result_ref',n.body->'output_ref')) ORDER BY ord) "
        "FROM jsonb_array_elements_text(r.prev->'input_context_ref'->field) WITH ORDINALITY a(id,ord) "
        "LEFT JOIN branchlab_g0.nodes n ON n.graph=r.old_graph AND n.id=a.id::bigint)::text COLLATE \"C\"))",p),"t");
}

struct FinalAuthorityWitness
{
    FullTransactionId xid;
    char *identity;
    char *timings;
    Jsonb *source;
    FrozenUse frozen;
    bool consumed;
};

static const char *identity_sql =
    "SELECT jsonb_build_array($1->'transaction_id',$1->'graph',$1->'generation',$1->'mode')::text";

char *
bl_check_frozen_authority(Jsonb *p)
{
    char *compiled;
    Jsonb *plan;
    uint64 i;
    instr_time start;
    double records_ms, positions_ms, masks_ms, ers_ms, compile_ms, coverage_ms;
    uint64 mask_count;

    bl_core_validate_frozen_authority(p,&records_ms,&positions_ms);
    INSTR_TIME_SET_CURRENT(start);
    bl_repair_query("SELECT u.size,encode(x.mask,'hex') FROM branchlab_g0.edge_effective_sets x "
        "JOIN branchlab_g0.shared_sets u ON u.graph=x.graph AND u.id=x.universe_id WHERE x.graph=$1->>'graph'",p);
    mask_count=SPI_processed;
    for (i=0;i<mask_count;i++)
        bl_bitmap_decode(pg_strtoint32(bl_repair_cell(i,1)),bl_repair_cell(i,2));
    masks_ms=milliseconds_since(start);
    INSTR_TIME_SET_CURRENT(start);
    bl_repair_require(
        "WITH c AS (SELECT * FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph'),"
        "effective AS (SELECT p.data_node_id id FROM branchlab_g0.edge_effective_sets x "
        "JOIN branchlab_g0.set_positions p ON p.graph=x.graph AND p.universe_id=x.universe_id "
        "WHERE x.graph=$1->>'graph' AND get_bit(x.mask,p.position)=1 "
        "UNION SELECT e.src FROM c JOIN branchlab_g0.edges e ON e.graph=c.graph AND e.type='READ' "
        "WHERE NOT(e.dst=ANY(c.internal_sql_ids))) "
        "SELECT NOT EXISTS(SELECT 1 FROM c,unnest(c.internal_sql_ids) a(id) "
        "LEFT JOIN branchlab_g0.nodes n ON n.id=a.id AND n.graph=$1->>'graph' WHERE n.kind IS DISTINCT FROM 'SQL' "
        "OR n.body->'write_set_ref' IS DISTINCT FROM '[]' OR n.body ? 'intent_id' "
        "OR NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e WHERE e.graph=n.graph AND e.src=n.id AND e.type='DATA_FLOW') "
        "OR EXISTS(SELECT 1 FROM branchlab_g0.edges e WHERE e.graph=n.graph AND e.src=n.id AND e.type<>'DATA_FLOW')) "
        "AND c.physical_data_nodes=ARRAY(SELECT id FROM effective ORDER BY id) "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e WHERE e.graph=c.graph AND e.type='READ_OWN_WRITE' "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.edges r JOIN branchlab_g0.nodes n ON n.graph=r.graph AND n.id=r.src "
        "WHERE r.graph=e.graph AND r.dst=e.dst AND r.type='READ' AND (n.body->>'producer')::bigint=e.src)) FROM c",
        p,"inconsistent G1 authority, internal SQL declaration or RAW edge");
    ers_ms=milliseconds_since(start);
    INSTR_TIME_SET_CURRENT(start);
    plan = bl_repair_parse(bl_repair_one("SELECT jsonb_build_object('graph',graph,'plan',plan) "
        "FROM branchlab_g0.semantic_plans WHERE graph=$1->>'graph'",p));
    compiled = bl_semantic_call("compile_semantic_plan",plan);
    compile_ms=milliseconds_since(start);
    INSTR_TIME_SET_CURRENT(start);
    p = bl_repair_merge(p,psprintf("{\"compiled\":%s}",compiled));
    bl_repair_require(
        "WITH expected AS (SELECT ord::int svn_id,d definition FROM jsonb_array_elements($1->'compiled'->'rules') "
        "WITH ORDINALITY a(d,ord)),"
        "paths AS (SELECT (r->>'data_node_id')::bigint data_node_id,(r->>'via_sql_id')::bigint via_sql_id,"
        "(r->>'edge_id')::bigint edge_id,(r->>'target_id')::bigint target_id,svn_id "
        "FROM expected CROSS JOIN LATERAL jsonb_array_elements(definition->'covered_routes') r),"
        "actual AS (SELECT data_node_id,via_sql_id,edge_id,target_id,svn_id "
        "FROM branchlab_g0.semantic_route_coverage WHERE graph=$1->>'graph') "
        "SELECT $1->'compiled'->'rules' IS NOT DISTINCT FROM "
        "(SELECT coalesce(jsonb_agg(definition ORDER BY svn_id),'[]') FROM branchlab_g0.semantic_nodes WHERE graph=$1->>'graph') "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.semantic_nodes n WHERE n.graph=$1->>'graph' "
        "AND NOT EXISTS(SELECT 1 FROM expected e WHERE e.svn_id=n.svn_id AND e.definition->>'rule_id'=n.rule_id)) "
        "AND NOT EXISTS((SELECT * FROM paths EXCEPT SELECT * FROM actual) UNION ALL "
        "(SELECT * FROM actual EXCEPT SELECT * FROM paths))",p,"inconsistent installed semantic definition or route coverage");
    coverage_ms=milliseconds_since(start);
    return psprintf("{\"g0_edges_records_ms\":%.6f,\"shared_universe_positions_ms\":%.6f,"
        "\"mask_decode_ms\":%.6f,\"ers_internal_raw_ms\":%.6f,\"svn_compile_ms\":%.6f,"
        "\"coverage_compare_ms\":%.6f,\"compile_calls\":1,\"masks\":" UINT64_FORMAT "}",
        records_ms,positions_ms,masks_ms,ers_ms,compile_ms,coverage_ms,mask_count);
}

/* Replay checks one consumer against its remapped SQL. Final certification
 * requires every outgoing edge to pass against the same locked frame.
 * Staged insert scans are implementation details when the caller opts in:
 * raw certification already checked conflicts, own rows and intent identity. */
static const char *set_sql =
    "WITH requests AS MATERIALIZED ( "
    " SELECT n.id,n.graph,n.body,n.body->'parameters' req "
    " FROM branchlab_g0.nodes n WHERE n.graph=$1->>'graph' AND n.kind='SQL' "
    " AND n.body->'parameters' ?| ARRAY['set_guard','append_only'] "
    "), sources AS ( "
    " SELECT q.id,m.id target,m.body->'output_ref' answer,g.rule,r.signature "
    " FROM requests q JOIN branchlab_g0.core_graphs c ON c.graph=q.graph AND q.id=ANY(c.internal_sql_ids) "
    " JOIN branchlab_g0.relations r ON r.graph=q.graph AND r.relid=(q.body->'logical_dependencies'->0->>'table_id')::oid "
    " JOIN branchlab_g0.edges e ON e.graph=q.graph AND e.src=q.id AND e.type='DATA_FLOW' "
    " JOIN branchlab_g0.nodes m ON m.graph=q.graph AND m.id=e.dst AND m.kind='LLM' "
    " CROSS JOIN LATERAL (SELECT jsonb_agg(item)->0 rule FROM jsonb_array_elements("
    " CASE jsonb_typeof(q.req->'set_guard') WHEN 'array' THEN q.req->'set_guard' "
    " ELSE jsonb_build_array(q.req->'set_guard') END) item "
    " WHERE item->'consumer'=to_jsonb(m.event) HAVING count(*)=1) g "
    " WHERE q.req->'set_guard'=q.body->'original_request'->'set_guard' "
    " AND (NOT ($1 ? 'repair_target') OR to_jsonb(m.id)=$1->'repair_target') "
    " AND m.body->'input_context_ref'->'inputs'=jsonb_build_array(q.id) "
    " AND m.body->'input_context_ref'->'controls'='[]' "
    " AND q.body->'visible_intent_refs'='[]' AND NOT (q.body ? 'point_key') "
    " AND coalesce(q.req->'filter','{}')='{}' AND coalesce(q.req->'predicates','[]')='[]' "
    "), terms AS MATERIALIZED ( "
    " SELECT s.*,pos,t,side,t->>'agg' fn,t->>'column' col "
    " FROM sources s CROSS JOIN LATERAL jsonb_array_elements(rule->'choices') WITH ORDINALITY a(grouping_terms,pos) "
    " CROSS JOIN LATERAL jsonb_array_elements(grouping_terms) t "
    " CROSS JOIN (VALUES ('old_value'),('new_value')) v(side) "
    " WHERE jsonb_array_length(rule->'choices') BETWEEN 1 AND 64 "
    " AND rule=jsonb_build_object('consumer',rule->'consumer','output',rule->'output','choices',rule->'choices') "
    " AND jsonb_typeof(rule->'output')='string' "
    /* Share each (source, filter, column) across consumers and thresholds.
     * Unchanged values contribute once to both sides. Replay emits one-sided
     * records, so the same logic works without assuming stable row order. */
    "), selectors AS ( "
    " SELECT DISTINCT id,t->'where' filter_key,coalesce(col,'') attr FROM terms "
    "), fragments AS MATERIALIZED ( "
    " SELECT s.id,s.filter_key,s.attr,d.side,count(*) n,count(x) known,sum(x) total,min(x) lo,max(x) hi "
    " FROM jsonb_to_recordset($1->'external_row_evidence') p(sql_id bigint,old_value jsonb,new_value jsonb) "
    " JOIN selectors s ON s.id=p.sql_id "
    " CROSS JOIN LATERAL (VALUES "
    " (CASE WHEN p.old_value=p.new_value THEN 'both' ELSE 'old_value' END,p.old_value), "
    " ('new_value',CASE WHEN p.old_value IS DISTINCT FROM p.new_value THEN p.new_value END)) d(side,val) "
    " CROSS JOIN LATERAL (SELECT CASE WHEN jsonb_typeof(val->attr)='number' THEN (val->>attr)::numeric END x) v "
    " WHERE val @> s.filter_key GROUP BY 1,2,3,4 "
    "), totals AS ( "
    " SELECT f.id,f.filter_key,f.attr,v.side,sum(n) n,sum(known) known, "
    " sum(total) total,min(lo) lo,max(hi) hi FROM fragments f "
    " CROSS JOIN (VALUES ('old_value'),('new_value')) v(side) "
    " WHERE f.side IN ('both',v.side) GROUP BY 1,2,3,4 "
    "), measures AS ( "
    " SELECT t.*,coalesce(v.n,0) n,coalesce(v.known,0) known,v.total,v.lo,v.hi FROM terms t "
    " LEFT JOIN totals v ON v.id=t.id AND v.side=t.side AND v.filter_key=t.t->'where' AND v.attr=coalesce(t.col,'') "
    "), predicates AS ( "
    " SELECT *,CASE WHEN jsonb_typeof(t->'where')='object' AND NOT EXISTS( "
    " SELECT FROM jsonb_each(t->'where') f WHERE jsonb_typeof(f.value)<>'number' OR NOT EXISTS( "
    " SELECT FROM jsonb_array_elements(signature) a WHERE a->>1=f.key AND a->>2 IN ('20','21','23','1700'))) "
    " THEN CASE WHEN fn IN ('exists','not_exists') AND t-ARRAY['agg','where']='{}' "
    " THEN (n>0)=(fn='exists') "
    " WHEN jsonb_typeof(t->'limit')='number' AND ( "
    " (fn='count' AND t-ARRAY['agg','where','op','limit']='{}') OR "
    " (fn IN ('sum','min','max') AND n=known AND t-ARRAY['agg','where','op','limit','column']='{}' "
    " AND EXISTS(SELECT FROM jsonb_array_elements(signature) a WHERE a->1=t->'column' AND a->>2 IN ('20','21','23','1700')))) "
    " THEN CASE t->>'op' WHEN 'le' THEN val<=bound WHEN 'ge' THEN val>=bound WHEN 'eq' THEN val=bound "
    " WHEN 'lt' THEN val<bound WHEN 'gt' THEN val>bound END END END ok "
    " FROM measures CROSS JOIN LATERAL (SELECT CASE fn WHEN 'count' THEN n WHEN 'sum' THEN coalesce(total,0) "
    " WHEN 'min' THEN lo WHEN 'max' THEN hi END val, "
    " CASE WHEN jsonb_typeof(t->'limit')='number' THEN (t->>'limit')::numeric END bound) v "
    "), options AS ( "
    " SELECT id,target,side,pos,bool_and(ok) feasible,bool_and(ok IS NOT NULL) valid "
    " FROM predicates GROUP BY id,target,side,pos "
    "), decisions AS ( "
    " SELECT id,target,side,coalesce(min(pos) FILTER(WHERE feasible),0) chosen,count(*) groups_seen "
    " FROM options GROUP BY id,target,side HAVING bool_and(valid) "
    "), passed AS ( "
    " SELECT s.id,s.target,'first_feasible' reason FROM sources s JOIN decisions d USING(id,target) "
    " GROUP BY s.id,s.target,s.rule,s.answer HAVING count(*)=2 "
    " AND bool_and(groups_seen=jsonb_array_length(rule->'choices') AND answer=jsonb_build_object(rule->>'output',chosen)) "
    "), covered AS ( "
    " SELECT p.* FROM passed p WHERE $1 ? 'repair_target' OR NOT EXISTS("
    " SELECT FROM branchlab_g0.edges e WHERE e.graph=$1->>'graph' AND e.src=p.id "
    " AND (e.type<>'DATA_FLOW' OR NOT EXISTS(SELECT FROM passed x WHERE x.id=p.id AND x.target=e.dst))) "
    " UNION ALL "
    " SELECT id,NULL,'checked_insert' FROM requests q WHERE body ? 'intent_id' "
    " AND req->'append_only'='true' AND body->'original_request'->'append_only'='true' "
    " AND EXISTS(SELECT FROM jsonb_array_elements($1->'write_checks') w WHERE w->'producer_sql_id'=to_jsonb(q.id)) "
    ") "
    "SELECT jsonb_build_object('set_checks',coalesce(jsonb_agg(jsonb_build_object( "
    " 'sql_id',id,'target',target,'reason',reason) ORDER BY id),'[]'), "
    " 'covered_sql',coalesce(jsonb_agg(DISTINCT id ORDER BY id),'[]')) FROM covered ";

/* Use complete replay results even when incremental observation fetched
 * only keys. Empty inputs contribute zero rows on their respective side. */
Jsonb *
bl_repair_set_guard(Jsonb *p)
{
    char *frame = bl_repair_one(
        "SELECT coalesce((SELECT jsonb_build_object('graph',q.graph,'repair_target',$1->'original',"
        "'external_row_evidence',(SELECT coalesce(jsonb_agg(jsonb_build_object('sql_id',q.id,side,v)),'[]') "
        "FROM (VALUES ('old_value',q.body->'result_ref'),('new_value',n.body->'result_ref')) t(side,rows_) "
        "CROSS JOIN LATERAL jsonb_array_elements(rows_) v)) "
        "FROM branchlab_g0.nodes q JOIN branchlab_g0.repair_steps s ON s.original=q.id "
        "AND s.attempt=($1->>'attempt_id')::uuid JOIN branchlab_g0.nodes n "
        "ON n.graph=$1->>'scratch' AND n.id=s.candidate AND n.kind='SQL' "
        "WHERE q.graph=$1->>'graph' AND q.kind='SQL' AND q.body->'parameters' ? 'set_guard' "
        "AND q.id=($1->'body'->'input_context_ref'->'inputs'->>0)::bigint "
        "AND $1->'request'->'inputs'=jsonb_build_array(n.id) "
        "AND q.body->'parameters'->'set_guard'=n.body->'parameters'->'set_guard' "
        "AND q.body->'logical_dependencies'=n.body->'logical_dependencies' "
        "AND n.body->'visible_intent_refs'='[]' AND jsonb_typeof(n.body->'result_ref')='array' "
        "AND jsonb_typeof(q.body->'result_ref')='array'),'{}')",p);
    Jsonb *checks;

    if (!strcmp(frame,"{}"))
        return NULL;
    checks = bl_repair_parse(bl_repair_one(set_sql,bl_repair_parse(frame)));
    if (strcmp(bl_repair_one("SELECT jsonb_array_length($1->'set_checks')",checks),"1"))
        return NULL;
    return bl_repair_merge(p,bl_repair_one(
        "SELECT jsonb_build_object('evidence',($1->'evidence') || jsonb_build_object("
        "'reuse',true,'set_checks',$1->'set_checks'))",bl_repair_merge(p,JsonbToCString(NULL,&checks->root,0))));
}

static const char *path_sql =
    "WITH pairs AS (SELECT * FROM jsonb_to_recordset($1->'external_row_evidence') "
    "AS r(sql_id bigint,row_id jsonb,old_token text,new_token text,data_ids jsonb,old_value jsonb,new_value jsonb)),"
    "diff AS MATERIALIZED (SELECT p.*,n.id data_node_id,(n.body->>'table_id')::bigint table_id,n.body->>'column_id' col,"
    "p.old_value->(n.body->>'column_id') old_cell,p.new_value->(n.body->>'column_id') new_cell "
    "FROM pairs p,jsonb_array_elements_text(p.data_ids) d JOIN branchlab_g0.nodes n ON n.graph=$1->>'graph' AND n.id=d::bigint "
    "WHERE NOT ($1->'covered_sql' @> jsonb_build_array(p.sql_id)) AND "
    BL_EXACT_JSON("p.old_value->(n.body->>'column_id')") " IS DISTINCT FROM "
    BL_EXACT_JSON("p.new_value->(n.body->>'column_id')") "),"
    "paths AS (SELECT d.sql_id,d.data_node_id,e.id edge_id,e.dst target_id,x.universe_id,m.position,"
    "CASE WHEN e.id IS NULL THEN 'REQUIRED_READ' WHEN get_bit(x.mask,m.position)=0 THEN 'PRUNED_BY_C1' "
    "WHEN g.guards='[]' THEN 'RETAINED_DIRECT' ELSE 'RETAINED_GUARDED' END classification,g.guards "
    "FROM diff d JOIN branchlab_g0.core_graphs c ON c.graph=$1->>'graph' "
    "LEFT JOIN branchlab_g0.edges e ON e.graph=c.graph AND e.type='DATA_FLOW' AND e.src=d.sql_id AND d.sql_id=ANY(c.internal_sql_ids) "
    "LEFT JOIN branchlab_g0.edge_effective_sets x ON x.graph=e.graph AND x.edge_id=e.id "
    "LEFT JOIN branchlab_g0.set_positions m ON m.graph=x.graph AND m.universe_id=x.universe_id AND m.data_node_id=d.data_node_id "
    "LEFT JOIN LATERAL (SELECT coalesce(jsonb_agg(s.svn_id ORDER BY s.svn_id),'[]') guards "
    "FROM branchlab_g0.semantic_route_coverage s WHERE s.graph=e.graph AND s.edge_id=e.id AND s.data_node_id=d.data_node_id) g ON true) "
    "SELECT jsonb_build_object('changed_occurrences',(SELECT coalesce(jsonb_agg(jsonb_build_object('sql_id',sql_id,"
    "'data_node_id',data_node_id,'table_id',table_id,'row_id',row_id,'column_id',col,'old_token',old_token,'new_token',new_token,"
    "'old_value',old_cell,'new_value',new_cell) ORDER BY sql_id,data_node_id),'[]') FROM diff),"
    "'paths',(SELECT coalesce(jsonb_agg(to_jsonb(paths) ORDER BY sql_id,data_node_id,edge_id),'[]') FROM paths),"
    "'representation_only',EXISTS(SELECT 1 FROM diff WHERE old_cell=new_cell AND jsonb_typeof(old_cell)='number'))";

static char *
evaluate_guards(Jsonb *p, FrozenUse *frozen)
{
    StringInfoData out;
    uint64 i, count;
    char **requests;
    int *ids;

    bl_repair_query(
        "WITH active AS (SELECT DISTINCT (r->>'target_id')::bigint target FROM jsonb_array_elements($1->'paths') r),"
        "rows AS (SELECT * FROM jsonb_to_recordset($1->'external_row_evidence') "
        "AS r(sql_id bigint,row_id jsonb,old_token text,new_token text,new_value jsonb,data_ids jsonb)),"
        "checks AS (SELECT * FROM jsonb_to_recordset($1->'per_sql') AS c(sql_id bigint,matched_keys jsonb)),"
        "bindings AS (SELECT n.svn_id,n.definition,b,ord,r.new_token,r.new_value->(b->>'column_id') current_value,"
        "coalesce(c.matched_keys @> jsonb_build_array(b->'row_id'),false) matched "
        "FROM branchlab_g0.semantic_nodes n JOIN active a ON a.target=(n.definition->>'protected_result_id')::bigint "
        "CROSS JOIN LATERAL jsonb_array_elements(n.definition->'bindings') WITH ORDINALITY it(b,ord) "
        "LEFT JOIN rows r ON r.sql_id=(b->>'source_sql_id')::bigint AND r.row_id=b->'row_id' "
        "AND r.data_ids @> jsonb_build_array(b->'data_node_id') LEFT JOIN checks c ON c.sql_id=(b->>'source_sql_id')::bigint "
        "WHERE n.graph=$1->>'graph') "
        "SELECT jsonb_build_object('graph',$1->'graph','svn_id',svn_id,'mode','supplied','definition',definition,"
        "'values',jsonb_object_agg(b->>'name',CASE WHEN matched AND jsonb_typeof(current_value)='number' "
        "THEN jsonb_build_object('type','numeric','value',current_value::text) ELSE 'null' END),"
        "'binding_observations',jsonb_agg(b || jsonb_build_object('matched',matched,'current_token',new_token,"
        "'current_value',current_value) ORDER BY ord)),svn_id FROM bindings GROUP BY svn_id,definition ORDER BY svn_id",p);
    count = SPI_processed;
    requests = palloc(sizeof(char *)*Max(count,1));
    ids = palloc(sizeof(int)*Max(count,1));
    for (i=0;i<count;i++)
    {
        requests[i] = bl_repair_cell(i,1);
        ids[i] = pg_strtoint32(bl_repair_cell(i,2));
    }
    initStringInfo(&out);
    appendStringInfoChar(&out,'[');
    for (i=0;i<count;i++)
    {
        Jsonb *request = bl_repair_parse(requests[i]);
        Jsonb *args = bl_repair_parse(bl_repair_one("SELECT $1-'definition'-'binding_observations'",request));
        char *evaluation = bl_frozen_evaluate(frozen,ids[i],args);

        request = bl_repair_merge(request,psprintf("{\"evaluation\":%s}",evaluation));
        appendStringInfo(&out,"%s%s",i?",":"",bl_repair_one("SELECT $1-'graph'-'mode'-'values'",request));
        if (out.len>64*1024*1024)
            elog(ERROR,"final semantic evidence exceeds 64 MiB");
    }
    appendStringInfoChar(&out,']');
    return out.data;
}

FinalAuthorityWitness *
bl_prepare_final_authority(Jsonb *identity, Jsonb *source)
{
    FinalAuthorityWitness *witness = palloc0(sizeof(*witness));
    instr_time started;
    const char *details;

    INSTR_TIME_SET_CURRENT(started);
    bl_frozen_prepare(source,true,false,&witness->frozen);
    details=witness->frozen.audit_details;
    if (!witness->frozen.entry)
    {
        details=bl_check_frozen_authority(source);
        witness->frozen.audits++;
    }
    if (!details)
        details="{\"compile_calls\":0}";
    witness->timings=bl_repair_one(psprintf("SELECT %s::jsonb || jsonb_build_object("
        "'authority_ms',%.6f,'audit_version',1,'audit_location','prelock')",
        quote_literal_cstr(details),milliseconds_since(started)),source);
    witness->identity = bl_repair_one(identity_sql,identity);
    witness->xid = GetTopFullTransactionId();
    witness->source=source;
    return witness;
}

int
bl_final_authority_audits(const FinalAuthorityWitness *witness)
{
    return witness ? witness->frozen.audits : 0;
}

char *
bl_final_frozen_metrics(const FinalAuthorityWitness *witness)
{
    return witness ? bl_frozen_metrics(&witness->frozen) : "null";
}

char *
bl_final_authority_timings(const FinalAuthorityWitness *witness)
{
    return witness->timings;
}

Jsonb *
bl_certify_semantic(Jsonb *identity, Jsonb *p, FinalAuthorityWitness *witness)
{
    instr_time phase;
    double route_ms, ast_ms, set_ms;
    char *evidence;
    char *status = bl_repair_one("SELECT $1->>'status'",p);

    if (!witness || witness->consumed ||
        !FullTransactionIdEquals(witness->xid,GetTopFullTransactionId()) ||
        strcmp(witness->identity,bl_repair_one(identity_sql,identity)))
        elog(ERROR,"missing or mismatched final authority witness");
    witness->consumed=true;
    bl_frozen_check_final(witness->source,&witness->frozen);
    p = bl_repair_merge(p,"{\"semantic_contract_version\":\"joint_sufficiency_v1\"}");
    if (!strcmp(status,"WRITE_BLOCKED") || !strcmp(status,"UNVERIFIABLE"))
        return p;
    INSTR_TIME_SET_CURRENT(phase);
    evidence = !strcmp(bl_repair_one("SELECT EXISTS(SELECT FROM branchlab_g0.nodes WHERE graph=$1->>'graph' "
        "AND kind='SQL' AND body->'parameters' ?| ARRAY['set_guard','append_only'])",p),"t")
        ? bl_repair_one(set_sql,p) : "{\"covered_sql\":[],\"set_checks\":[]}";
    set_ms = milliseconds_since(phase);
    p = bl_repair_merge(p,evidence);
    if (!strcmp(bl_repair_one("SELECT EXISTS(SELECT 1 FROM jsonb_array_elements($1->'per_sql') q "
        "WHERE NOT ($1->'covered_sql' @> jsonb_build_array(q->'sql_id')) AND "
        "NOT((q->>'full_key_set_equal')::boolean AND (q->>'matched_keys_equal')::boolean))",p),"t"))
        return bl_repair_merge(p,"{\"status\":\"REFRESH_REQUIRED\",\"certified_under_locks\":false,"
                                 "\"semantic_reason\":\"raw_or_matched_key_sequence_changed\"}");
    INSTR_TIME_SET_CURRENT(phase);
    evidence = bl_repair_one(path_sql,p);
    p = bl_repair_merge(p,evidence);
    route_ms = milliseconds_since(phase);
    INSTR_TIME_SET_CURRENT(phase);
    evidence = evaluate_guards(p,&witness->frozen);
    ast_ms = milliseconds_since(phase);
    p = bl_repair_merge(p,psprintf("{\"guard_evaluations\":%s,\"semantic_timings_ms\":%s}",
        evidence,bl_repair_one(psprintf("SELECT %s::jsonb || jsonb_build_object('routes_ms',%.6f,'bindings_and_ast_ms',%.6f,'set_ms',%.6f)",
            quote_literal_cstr(witness->timings),route_ms,ast_ms,set_ms),p)));
    return bl_repair_parse(bl_repair_one(
        "WITH paths AS (SELECT r FROM jsonb_array_elements($1->'paths') r),"
        "guards AS (SELECT g FROM jsonb_array_elements($1->'guard_evaluations') g),"
        "decision AS (SELECT CASE WHEN ($1->>'representation_only')::boolean THEN 'numeric_representation_changed' "
        "WHEN EXISTS(SELECT 1 FROM paths WHERE r->>'classification' IN ('REQUIRED_READ','RETAINED_DIRECT')) THEN 'unguarded_change' "
        "WHEN EXISTS(SELECT 1 FROM guards WHERE g->'evaluation'->>'result' IS DISTINCT FROM 'TRUE') THEN 'guard_not_true' "
        "ELSE 'joint_dependency_certificate' END reason),"
        "versions AS (SELECT e FROM jsonb_array_elements($1->'external_row_evidence') e "
        "WHERE e->>'old_token' IS DISTINCT FROM e->>'new_token') "
        "SELECT $1 || jsonb_build_object('status',CASE WHEN reason='joint_dependency_certificate' THEN "
        "'CERTIFIED_SEMANTIC' ELSE 'REFRESH_REQUIRED' END,'semantic_reason',reason,"
        "'certified_under_locks',reason='joint_dependency_certificate','version_repair_entries',"
        "CASE WHEN reason='joint_dependency_certificate' THEN (SELECT coalesce(jsonb_agg(e-'old_value'-'new_value' "
        "|| jsonb_build_object('reason',CASE WHEN (e->>'equal_value')::boolean THEN 'exact_full_frame' "
        "ELSE 'semantic_dependency_certificate' END,'path_refs',(SELECT coalesce(jsonb_agg(r ORDER BY r->'data_node_id',r->'edge_id'),'[]') "
        "FROM paths WHERE r->'sql_id'=e->'sql_id' AND e->'data_ids' @> jsonb_build_array(r->'data_node_id'))) "
        "ORDER BY e->'sql_id',e->'row_id'),'[]') FROM versions) ELSE '[]' END,"
        "'logical_llm_outputs',(SELECT coalesce(jsonb_agg(jsonb_build_object('node_id',n.id,'output',n.body->'output_ref',"
        "'ordered_context',n.body->'input_context_ref','disposition',CASE WHEN EXISTS(SELECT FROM jsonb_array_elements($1->'set_checks') s "
        "WHERE s->'target'=to_jsonb(n.id)) THEN 'SET_PRESERVED' WHEN EXISTS(SELECT 1 FROM paths WHERE r->'target_id'=to_jsonb(n.id)) "
        "THEN 'SEMANTIC_PRESERVED' ELSE 'EXACT_INPUTS' END) ORDER BY n.id),'[]') FROM branchlab_g0.nodes n "
        "WHERE n.graph=$1->>'graph' AND n.kind='LLM'),"
        "'semantic_counts',jsonb_build_object('version_rows',(SELECT count(*) FROM versions),"
        "'changed_cells',jsonb_array_length($1->'changed_occurrences'),"
        "'pruned_paths',(SELECT count(*) FROM paths WHERE r->>'classification'='PRUNED_BY_C1'),"
        "'guarded_paths',(SELECT count(*) FROM paths WHERE r->>'classification'='RETAINED_GUARDED'),"
        "'unguarded_paths',(SELECT count(*) FROM paths WHERE r->>'classification' IN ('REQUIRED_READ','RETAINED_DIRECT')),"
        "'evaluated_rules',(SELECT count(*) FROM guards))) FROM decision",p));
}
