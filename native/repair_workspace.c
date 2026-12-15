/* One RR transaction owns the complete replay and its private staged graph. */
#include "postgres.h"
#include "access/xact.h"
#include "catalog/pg_type_d.h"
#include "executor/spi.h"
#include "utils/builtins.h"
#include "execution_helpers.h"
#include "invalidation_propagation.h"
#include "conflict_validation.h"
#include "repair_read_frame.h"
#include "private_write_set.h"
#include "repair_internal.h"
#include "semantic_commit.h"
#include "exact_observation.h"

#define REPAIR_MAX_BYTES (64 * 1024 * 1024)

void
bl_repair_query(const char *sql, Jsonb *p)
{
    Oid type = JSONBOID;
    Datum value = JsonbPGetDatum(p);
    MemoryContext caller = CurrentMemoryContext;

    if (SPI_execute_with_args(sql,1,&type,&value,NULL,false,0)<0)
        elog(ERROR,"repair SPI failure");
    /* SPI restores the context saved at SPI_connect, not a subsequently
     * created batch context. Preserve the actual C caller's allocation scope. */
    MemoryContextSwitchTo(caller);
}

char *
bl_repair_cell(uint64 row, int col)
{
    char *value = SPI_getvalue(SPI_tuptable->vals[row],SPI_tuptable->tupdesc,col);

    return value ? pstrdup(value) : NULL;
}

char *
bl_repair_one(const char *sql, Jsonb *p)
{
    char *value;

    bl_repair_query(sql,p);
    if (SPI_processed!=1 || !(value=bl_repair_cell(0,1)))
        elog(ERROR,"missing or ambiguous repair metadata");
    if (strlen(value)>REPAIR_MAX_BYTES)
        elog(ERROR,"repair JSON exceeds 64 MiB");
    return value;
}

void
bl_repair_require(const char *sql, Jsonb *p, const char *message)
{
    if (strcmp(bl_repair_one(sql,p),"t"))
        elog(ERROR,"%s",message);
}

Jsonb *
bl_repair_parse(const char *s)
{
    if (strlen(s)>REPAIR_MAX_BYTES)
        elog(ERROR,"repair JSON exceeds 64 MiB");
    return DatumGetJsonbP(DirectFunctionCall1(jsonb_in,CStringGetDatum(s)));
}

Jsonb *
bl_repair_merge(Jsonb *p, const char *object)
{
    return bl_repair_parse(bl_repair_one(psprintf("SELECT $1 || %s::jsonb",
                                                 quote_literal_cstr(object)),p));
}

JsonbValue *
bl_repair_field(Jsonb *p, const char *key)
{
    JsonbValue k = {.type=jbvString,.val.string={.val=(char *)key,.len=strlen(key)}};

    return findJsonbValueFromContainer(&p->root,JB_FOBJECT,&k);
}

char *
bl_repair_json(JsonbValue *value)
{
    if (!value)
        elog(ERROR,"missing repair JSON field");
    return JsonbToCString(NULL,&JsonbValueToJsonb(value)->root,0);
}

bool
bl_repair_available(Jsonb *p)
{
    return !strcmp(bl_repair_one("SELECT to_regclass('branchlab_g0.repair_attempts') IS NOT NULL",p),"t");
}

bool
bl_repair_operation(const char *op)
{
    return !strcmp(op,"compile_reuse_plan") || !strcmp(op,"install_reuse_plan") ||
           !strcmp(op,"begin_repair") || !strcmp(op,"begin_eager_repair") ||
           !strcmp(op,"advance_repair") || !strcmp(op,"record_repair_output") ||
           !strcmp(op,"finish_repair") || !strcmp(op,"get_repair_attempt") || !strcmp(op,"discard_repair");
}

void
bl_repair_guard(const char *op, Jsonb *p)
{
    const char *diagnostics[] = {"snapshot","get_private_write_set","get_node",
        "get_execution_record","get_event","get_edge","incoming","outgoing","find_data"};
    int i;

    for (i=0;i<lengthof(diagnostics);i++)
        if (!strcmp(op,diagnostics[i]))
            return;
    if (!bl_repair_available(p))
        return;
    bl_repair_require("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.repair_attempts "
                      "WHERE scratch=$1->>'graph')",p,"candidate graph is managed by its repair attempt");
    if (!strcmp(op,"release"))
        bl_repair_require("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.repair_attempts "
                          "WHERE source=$1->>'graph')",p,"discard source repair attempts before release");
}

static void
require_rr(void)
{
    if (!IsTransactionBlock() || XactIsoLevel!=XACT_REPEATABLE_READ || XactReadOnly)
        elog(ERROR,"repair requires explicit read-write REPEATABLE READ transaction");
}

/* Original requests are captured before resolve_bindings. Audit the entire
 * trace before replay, including hand-added edges absent from its templates. */
void
bl_repair_check_templates(Jsonb *p)
{
    char **templates;
    uint64 count, i;

    bl_repair_require(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.nodes n WHERE n.graph=$1->>'graph' AND n.kind IN ('SQL','LLM') AND ("
        "jsonb_typeof(n.body->'original_request') IS DISTINCT FROM 'object' OR "
        "n.body->'original_request'->>'graph' IS DISTINCT FROM n.graph OR "
        "n.body->'original_request'->>'event' IS DISTINCT FROM n.event OR "
        "n.kind='SQL' AND n.body->>'execution_mode' IS DISTINCT FROM 'staged' OR "
        "n.kind='LLM' AND (" BL_EXACT_JSON("n.body->'original_request'->'context'") " IS DISTINCT FROM "
        BL_EXACT_JSON("n.body->'input_context_ref'->'context'") " "
        "OR " BL_EXACT_JSON("n.body->'original_request'->'output'") " IS DISTINCT FROM " BL_EXACT_JSON("n.body->'output_ref'") " "
        "OR coalesce(n.body->'original_request'->'inputs','[]') IS DISTINCT FROM n.body->'input_context_ref'->'inputs' "
        "OR coalesce(n.body->'original_request'->'controls','[]') IS DISTINCT FROM n.body->'input_context_ref'->'controls'))) ",
        p,"missing or inconsistent original request template");
    bl_repair_require(
        "WITH expected AS ("
        "SELECT n.id dst,s.id src,CASE WHEN s.kind='SQL' THEN 'DATA_FLOW' ELSE 'OUTPUT' END type "
        "FROM branchlab_g0.nodes n CROSS JOIN LATERAL jsonb_array_elements_text(n.body->'original_request'->'inputs') i "
        "JOIN branchlab_g0.nodes s ON s.graph=n.graph AND s.id=i::bigint WHERE n.graph=$1->>'graph' AND n.kind='LLM' "
        "UNION SELECT n.id,(b->>'node')::bigint,'OUTPUT' FROM branchlab_g0.nodes n "
        "CROSS JOIN LATERAL jsonb_array_elements(n.body->'original_request'->'bindings') b WHERE n.graph=$1->>'graph' AND n.kind='SQL' "
        "UNION SELECT n.id,i::bigint,'CONTROL' FROM branchlab_g0.nodes n "
        "CROSS JOIN LATERAL jsonb_array_elements_text(n.body->'original_request'->'controls') i WHERE n.graph=$1->>'graph'),"
        "actual AS (SELECT dst,src,type FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND type IN ('DATA_FLOW','OUTPUT','CONTROL')) "
        "SELECT NOT EXISTS((SELECT * FROM expected EXCEPT SELECT * FROM actual) "
        "UNION ALL (SELECT * FROM actual EXCEPT SELECT * FROM expected))",
        p,"execution edges are not completely traced by original requests");
    bl_repair_query(
        "SELECT jsonb_build_object('original',body->'original_request','resolved',body->'parameters',"
        "'writing',coalesce(body->>'write_mode'='staged',false)) FROM branchlab_g0.nodes "
        "WHERE graph=$1->>'graph' AND kind='SQL' ORDER BY id",p);
    count = SPI_processed;
    templates = palloc(sizeof(char *)*Max(count,1));
    for (i=0;i<count;i++)
        templates[i] = bl_repair_cell(i,1);
    for (i=0;i<count;i++)
    {
        Jsonb *step = bl_repair_parse(templates[i]);
        Jsonb *original = JsonbValueToJsonb(bl_repair_field(step,"original"));
        char *resolved = bl_repair_resolve_template(original,bl_repair_field(step,"writing")->val.boolean);

        step = bl_repair_merge(step,psprintf("{\"rebuilt\":%s}",resolved));
        bl_repair_require("SELECT " BL_EXACT_JSON("$1->'rebuilt'") " IS NOT DISTINCT FROM " BL_EXACT_JSON("$1->'resolved'"),
                          step,"original SQL template does not reproduce traced parameters");
    }
}

static void
check_relations(Jsonb *p)
{
    uint64 count, i;
    char **relations;

    bl_repair_query(
        "SELECT jsonb_build_object('relation',format('%I.%I',ns.nspname,c.relname),'oid',r.relid::bigint) "
        "FROM branchlab_g0.relations r JOIN pg_class c ON c.oid=r.relid JOIN pg_namespace ns ON ns.oid=c.relnamespace "
        "WHERE r.graph=$1->>'graph' ORDER BY r.relid",p);
    count = SPI_processed;
    relations = palloc(sizeof(char *)*Max(count,1));
    for (i=0;i<count;i++)
        relations[i] = bl_repair_cell(i,1);
    bl_repair_require(psprintf("SELECT count(*)=" UINT64_FORMAT " FROM branchlab_g0.relations "
                              "WHERE graph=$1->>'graph'",count),p,"registered repair source relation is missing");
    for (i=0;i<count;i++)
    {
        Jsonb *relation = bl_repair_merge(p,relations[i]);
        char *pk, *oid;

        bl_g0_validate_current_relation(relation,&pk,&oid);
        if (strcmp(oid,bl_repair_json(bl_repair_field(relation,"oid"))))
            elog(ERROR,"registered repair source relation was replaced");
    }
}

void
bl_repair_check_source(Jsonb *p)
{
    if (!bl_pws_is_staged(p))
        elog(ERROR,"repair requires a staged source graph");
    bl_repair_require("SELECT count(*) BETWEEN 1 AND 1000 FROM branchlab_g0.nodes "
                      "WHERE graph=$1->>'graph' AND kind IN ('SQL','LLM')",p,"repair supports 1 to 1000 execution steps");
    bl_repair_check_templates(p);
    check_relations(p);
}

char *
bl_repair_observe_mode(Jsonb *p, char **frame, bool incremental)
{
    char *result;

    require_rr();
    bl_repair_check_source(p);
    result=bl_propagate_invalidations_mode(p,frame,incremental);
#ifdef BRANCHLAB_COMPARE_OBSERVATION
    if (incremental)
    {
        char *reference=bl_propagate_invalidations_frame(p,NULL);
        Jsonb *pair=bl_repair_parse(psprintf("{\"reference\":%s,\"incremental\":%s}",reference,result));

        bl_repair_require(
            "WITH compared AS (SELECT document - ARRAY['validation_id','validation_report','stats','timings_ms'] propagation,"
            "(SELECT jsonb_object_agg(k,v) FROM jsonb_each(document->'validation_report') f(k,v) WHERE k IN ("
            "'snapshot','effective_changed_data_node_ids','effective_unverifiable_data_node_ids','trigger_ids','affected_svn_ids',"
            "'semantic_results','physical_routes','logical_checks','logical_routes','own_read_obligations',"
            "'private_write_observations','write_obligations','execution_dependencies')) validation "
            "FROM jsonb_each($1) a(mode,document)) "
            "SELECT count(DISTINCT (propagation,validation))=1 FROM compared",pair,
            "incremental managed observation disagrees with full propagation on the same snapshot");
    }
#endif
    return result;
}

char *
bl_repair_observe_frame(Jsonb *p, char **frame)
{
    return bl_repair_observe_mode(p,frame,false);
}

char *
bl_repair_observe(Jsonb *p)
{
    return bl_repair_observe_frame(p,NULL);
}

char *
bl_repair_start_mode(Jsonb *p, bool eager, const char *report,
                     bool frame_replay, const char *full_observation)
{
    Jsonb *setup = bl_repair_merge(p,psprintf("{\"report\":%s,\"eager\":%s}",report,eager?"true":"false"));
    const char *frame=full_observation;
    char *started;
    bool supplements=false;

    if (frame_replay && !frame)
        frame=bl_collect_repair_frame(p);
    if (!strcmp(bl_repair_one("SELECT ($1->'report'->'validation_report'->>'observation_mode'='ers_incremental') IS TRUE",setup),"t"))
    {
        /* Task 09B's reuse decision consumes unverified inputs even when C1
         * pruned them. Keep that evidence private and acquire it only if a
         * repair actually starts, while the observation snapshot still holds. */
        char *unverifiable=bl_repair_one("SELECT CASE WHEN "
            "($1->'report'->'validation_report'->'observation_stats'->>'skipped_pruned_external_node_count')::int=0 "
            "THEN $1->'report'->'validation_report'->'effective_unverifiable_observations' ELSE 'null' END",setup);

        if (!strcmp(unverifiable,"null"))
        {
            supplements=true;
            unverifiable=frame_replay ? bl_replay_unverifiable_from_frame(p,frame) : bl_observe_replay_unverifiable(p);
        }
        if (strlen(report)+strlen(unverifiable)>REPAIR_MAX_BYTES)
            elog(ERROR,"repair report exceeds 64 MiB");
        setup=bl_repair_merge(setup,psprintf("{\"replay_unverifiable_observations\":%s}",unverifiable));
    }

    {
        const char *point = !strcmp(bl_repair_one("SELECT EXISTS(SELECT 1 FROM pg_attribute "
            "WHERE attrelid='branchlab_g0.relations'::regclass AND attname='point_key' AND NOT attisdropped)",setup),"t")
            ? ",point_key" : "";
        started=bl_repair_one(psprintf(
        "WITH scratch AS (INSERT INTO branchlab_g0.graphs(id,backend_start,execution_mode) "
        "SELECT 'repair_'||gen_random_uuid()::text,backend_start,'staged' FROM branchlab_g0.graphs WHERE id=$1->>'graph' RETURNING id),"
        "a AS (INSERT INTO branchlab_g0.repair_attempts(id,source,scratch,report,eager) "
        "SELECT gen_random_uuid(),$1->>'graph',id,$1->'report' || "
        "CASE WHEN $1 ? 'replay_unverifiable_observations' THEN jsonb_build_object("
        "'replay_unverifiable_observations',$1->'replay_unverifiable_observations') ELSE '{}' END,"
        "($1->>'eager')::boolean FROM scratch RETURNING id,scratch),"
        "steps AS (INSERT INTO branchlab_g0.repair_steps(attempt,original,initial) "
        "SELECT a.id,(n->>'node_id')::bigint,n FROM a,jsonb_array_elements($1->'report'->'node_states') n RETURNING original),"
        "rels AS (INSERT INTO branchlab_g0.relations(graph,relid,pk,signature%s) "
        "SELECT a.scratch,r.relid,r.pk,r.signature%s FROM a,branchlab_g0.relations r WHERE r.graph=$1->>'graph' RETURNING relid) "
        "SELECT jsonb_build_object('attempt_id',id,'scratch_graph',scratch,'status','STARTED',"
        "'report',$1->'report','authoritative_for_commit',false) FROM a",point,point),setup);
    }
    {
        Jsonb *attempt=bl_repair_merge(p,started);
        char *frame_stats=frame_replay ? bl_repair_frame_store(attempt,frame,!full_observation) : "{}";
        char *stats=bl_repair_one(psprintf(
            "SELECT jsonb_build_object('actual_mode','full','requested_mode','full',"
            "'full_acquisition_scans',0,'initial_full_scans',CASE WHEN v->>'observation_mode'='ers_incremental' "
            "THEN 0 ELSE (v->'stats'->>'observed_table_count')::int END,"
            "'incremental_observation',v->'observation_stats','unverifiable_supplement',%s,"
            "'supplement_full_scans',CASE WHEN %s THEN (v->'stats'->>'observed_table_count')::int ELSE 0 END) "
            "|| %s::jsonb FROM (SELECT $1->'report'->'validation_report' v) s",
            supplements ? "true" : "false",supplements && !frame_replay ? "true" : "false",
            quote_literal_cstr(frame_stats)),attempt);

        bl_repair_query("UPDATE branchlab_g0.repair_attempts SET report=report || "
            "jsonb_build_object('sql_replay_stats',$1->'sql_replay_stats','graph_materialization',coalesce($1->>'graph_materialization','row')) "
            "WHERE id=($1->>'attempt_id')::uuid",
            bl_repair_merge(attempt,psprintf("{\"sql_replay_stats\":%s}",stats)));
        return bl_repair_one("SELECT ($1->'started') || jsonb_build_object('sql_replay_stats',$1->'stats')",
            bl_repair_merge(p,psprintf("{\"started\":%s,\"stats\":%s}",started,stats)));
    }
}

char *
bl_repair_start(Jsonb *p, bool eager, const char *report)
{
    return bl_repair_start_mode(p,eager,report,false,NULL);
}

static char *
begin_repair(Jsonb *p, bool eager)
{
    bl_pws_keys(p,",graph,");
    require_rr();
    bl_repair_require("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.repair_attempts "
                      "WHERE source=$1->>'graph' AND NOT finished)",p,"source has an active repair attempt");
    return bl_repair_start(p,eager,bl_repair_observe(p));
}

static Jsonb *
load_attempt(Jsonb *p, bool active)
{
    if (active)
        require_rr();
    return bl_repair_merge(p,bl_repair_one(
        "SELECT jsonb_build_object('scratch',scratch,'finished',finished,'same_xid',xid=pg_current_xact_id(),"
        "'within_time',clock_timestamp()-started_at<=interval '5 minutes','eager',eager,"
        "'eager_closure',report->'eager_closure_node_ids',"
        "'validation_id',report->'validation_id','snapshot',report->'snapshot',"
        "'frame_replay',report->'sql_replay_stats'->>'actual_mode'='frame','graph_materialization',coalesce(report->>'graph_materialization','row')) "
        "FROM branchlab_g0.repair_attempts WHERE source=$1->>'graph' AND id=($1->>'attempt_id')::uuid FOR UPDATE",p));
}

/* Remap the stored ordered references. Each missing mapping is rejected
 * before extracting a result, and SQL bindings are resolved by G0 itself. */
static const char *remap_request =
    "WITH n AS (SELECT * FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND id=($1->>'original')::bigint),"
    "m AS (SELECT original,candidate FROM branchlab_g0.repair_steps WHERE attempt=($1->>'attempt_id')::uuid),"
    "r AS (SELECT body->'original_request' t,kind FROM n) "
    "SELECT (t-'inputs'-'controls'-'bindings') || jsonb_build_object('graph',$1->'scratch','controls',"
    "(SELECT coalesce(jsonb_agg(m.candidate ORDER BY ord),'[]') FROM "
    "jsonb_array_elements_text(t->'controls') WITH ORDINALITY a(id,ord) JOIN m ON m.original=a.id::bigint)) || "
    "CASE WHEN kind='LLM' THEN jsonb_build_object('inputs', "
    "(SELECT coalesce(jsonb_agg(m.candidate ORDER BY ord),'[]') FROM "
    "jsonb_array_elements_text(t->'inputs') WITH ORDINALITY a(id,ord) JOIN m ON m.original=a.id::bigint)) "
    "ELSE jsonb_build_object('bindings',(SELECT coalesce(jsonb_agg(b || jsonb_build_object('node',m.candidate) ORDER BY ord),'[]') "
    "FROM jsonb_array_elements(t->'bindings') WITH ORDINALITY a(b,ord) JOIN m ON m.original=(b->>'node')::bigint)) END FROM r";

static const char *edge_changes =
    "WITH pairs AS (SELECT e.id,e.type,e.src,old.kind,old.body,cur.body current_body,"
    "coalesce(old.body->'result_ref',old.body->'output_ref') old_value,"
    "coalesce(cur.body->'result_ref',cur.body->'output_ref') current_value "
    "FROM branchlab_g0.edges e JOIN branchlab_g0.nodes old ON old.graph=e.graph AND old.id=e.src "
    "JOIN branchlab_g0.repair_steps rs ON rs.attempt=($1->>'attempt_id')::uuid AND rs.original=e.src "
    "JOIN branchlab_g0.nodes cur ON cur.graph=$1->>'scratch' AND cur.id=rs.candidate "
    "WHERE e.graph=$1->>'graph' AND e.dst=($1->>'original')::bigint AND e.type IN ('DATA_FLOW','OUTPUT','CONTROL')),"
    "compared AS (SELECT *," BL_EXACT_JSON("old_value") " IS DISTINCT FROM " BL_EXACT_JSON("current_value") " changed,"
    "(old_value IS NULL OR current_value IS NULL OR (kind='SQL' AND (body ? 'intent_id' OR "
    "EXISTS(SELECT 1 FROM branchlab_g0.repair_attempts a,"
    "jsonb_array_elements(coalesce(a.report->'replay_unverifiable_observations',"
    "a.report->'validation_report'->'unverifiable_observations')) u "
    "WHERE a.id=($1->>'attempt_id')::uuid AND u->'read_sql_ids' @> jsonb_build_array(src))))) unknown FROM pairs) "
    "SELECT jsonb_build_object('changed_input_edges',coalesce(jsonb_agg(id ORDER BY id) FILTER(WHERE changed AND type<>'CONTROL'),'[]'),"
    "'unverifiable_input_edges',coalesce(jsonb_agg(id ORDER BY id) FILTER(WHERE unknown),'[]'),"
    "'controls_changed',coalesce(bool_or((changed OR unknown) AND type='CONTROL'),false),"
    "'edges',coalesce(jsonb_agg(jsonb_build_object('edge_id',id,'source_id',src,'type',type,'changed',changed,'unverifiable',unknown) ORDER BY id),'[]')) FROM compared";

static const char *model_context =
    "SELECT jsonb_build_object('context',$1->'request'->'context','inputs',"
    "(SELECT coalesce(jsonb_agg(jsonb_build_object('node',n.id,'value',coalesce(n.body->'result_ref',n.body->'output_ref')) ORDER BY ord),'[]') "
    "FROM jsonb_array_elements_text($1->'request'->'inputs') WITH ORDINALITY a(id,ord) "
    "JOIN branchlab_g0.nodes n ON n.graph=$1->>'scratch' AND n.id=a.id::bigint),"
    "'controls',(SELECT coalesce(jsonb_agg(jsonb_build_object('node',n.id,'value',n.body->'output_ref') ORDER BY ord),'[]') "
    "FROM jsonb_array_elements_text($1->'request'->'controls') WITH ORDINALITY a(id,ord) "
    "JOIN branchlab_g0.nodes n ON n.graph=$1->>'scratch' AND n.id=a.id::bigint))";

static char *
record_step(Jsonb *p, Jsonb *request, const char *op, const char *decision)
{
    bool frame=!strcmp(decision,"SQL_REFRESH") &&
        !strcmp(bl_repair_one("SELECT coalesce(($1->>'frame_replay')::bool,false)",p),"t");
    char *execution = !strcmp(decision,"SQL_REFRESH") ? bl_repair_execute_frame(op,request,p) : bl_repair_execute(op,request);
    const char *origin = !strcmp(decision,"REEXECUTE") ? "executed" :
                         !strcmp(decision,"REUSE_EXACT") ? "reused_exact" : "reused_semantic";

    if (frame)
        decision=bl_repair_one("SELECT $1->>'sql_decision'",bl_repair_parse(execution));
    p = bl_repair_merge(p,psprintf("{\"execution\":%s,\"decision\":\"%s\",\"origin\":\"%s\"}",
                                   execution,decision,origin));
    if (!strcmp(op,"llm"))
        bl_repair_query("UPDATE branchlab_g0.nodes SET body=body || jsonb_build_object("
            "'execution_origin',$1->'origin','source_graph',$1->'graph','source_node',$1->'original',"
            "'source_validation_id',$1->'validation_id','repair_evidence',$1->'evidence',"
            "'provider',CASE WHEN $1->>'origin'='executed' THEN 'client-recorded repair model output' "
            "ELSE 'historical output reused by repair' END) WHERE graph=$1->>'scratch' "
            "AND id=($1->'execution'->>'node')::bigint",p);
    bl_repair_query("UPDATE branchlab_g0.repair_steps SET candidate=($1->'execution'->>'node')::bigint,"
        "decision=$1->>'decision',evidence=($1->'evidence') || coalesce($1->'execution'->'sql_evidence','{}'),model_output=$1->'output' "
        "WHERE attempt=($1->>'attempt_id')::uuid AND original=($1->>'original')::bigint AND candidate IS NULL",p);
    if (SPI_processed!=1)
        elog(ERROR,"repair step already completed");
    return bl_repair_one("SELECT jsonb_build_object('status','STEP_DONE','decision',$1->'decision',"
                         "'candidate_node',$1->'execution'->'node','original',$1->'original')",p);
}

static char *
next_step(Jsonb *p)
{
    Jsonb *request;
    Jsonb *evidence;
    char *step;
    char *decision;

    step = bl_repair_one(
        "SELECT coalesce((SELECT jsonb_build_object('original',s.original,'initial',s.initial,'step_token',s.step_token,"
        "'model_request',s.model_request,'event',n.event,'kind',n.kind,'body',n.body) "
        "FROM branchlab_g0.repair_steps s JOIN branchlab_g0.nodes n ON n.graph=$1->>'graph' AND n.id=s.original "
        "WHERE s.attempt=($1->>'attempt_id')::uuid AND s.candidate IS NULL ORDER BY s.original LIMIT 1),'{}')",p);
    if (!strcmp(step,"{}"))
        return "{\"status\":\"READY_TO_FINISH\"}";
    p = bl_repair_merge(p,step);
    bl_repair_require(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e WHERE e.graph=$1->>'graph' "
        "AND e.dst=($1->>'original')::bigint AND e.type IN ('DATA_FLOW','OUTPUT','CONTROL','READ_OWN_WRITE') "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.repair_steps s WHERE s.attempt=($1->>'attempt_id')::uuid "
        "AND s.original=e.src AND s.candidate IS NOT NULL))",p,"repair predecessor mapping is incomplete");
    request = bl_repair_parse(bl_repair_one(remap_request,p));
    evidence = bl_repair_parse(bl_repair_one(edge_changes,p));
    p = bl_repair_merge(p,psprintf("{\"request\":%s,\"evidence\":%s}",
                                   JsonbToCString(NULL,&request->root,0),JsonbToCString(NULL,&evidence->root,0)));
    bl_repair_require("SELECT NOT ($1->'evidence'->>'controls_changed')::boolean "
        "OR coalesce(($1->'body'->'original_request'->>'ordering_controls')::boolean,false)",
        p,"unsupported control change: declare ordering-only controls when recording the workflow");
    if (!strcmp(bl_repair_one("SELECT $1->>'kind'",p),"SQL"))
    {
        /* Use the original registered OID, not a possibly rebound name. */
        request = bl_repair_merge(request,bl_repair_one(
            "SELECT jsonb_build_object('relation',format('%I.%I',ns.nspname,c.relname)) "
            "FROM pg_class c JOIN pg_namespace ns ON ns.oid=c.relnamespace "
            "WHERE c.oid=($1->'body'->'logical_dependencies'->0->>'table_id')::oid",p));
        return record_step(p,request,
            !strcmp(bl_repair_one("SELECT coalesce($1->'body'->>'write_mode','read')",p),"staged") ?
            "stage_insert":"read","SQL_REFRESH");
    }

    decision = bl_repair_one(
        "SELECT CASE WHEN $1->'initial'->>'state'='INVALID' OR "
        "($1->>'eager')::boolean AND ($1->'eager_closure' @> jsonb_build_array($1->'original')) OR "
        "($1->'evidence'->>'controls_changed')::boolean OR $1->'evidence'->'unverifiable_input_edges'<>'[]' OR "
        "EXISTS(SELECT 1 FROM jsonb_array_elements($1->'initial'->'pending_reasons') r WHERE r->>'reason'='GATE_PENDING') "
        "THEN 'REEXECUTE' WHEN $1->'evidence'->'changed_input_edges'='[]' THEN 'REUSE_EXACT' "
        "ELSE 'CHECK_CONTRACT' END",p);
    if (strcmp(decision,"REUSE_EXACT") && !strcmp(bl_repair_one(
        "SELECT NOT coalesce(($1->>'eager')::boolean,false) AND $1->'model_request'='null' "
        "AND $1->'evidence'->'unverifiable_input_edges'='[]' AND $1->'evidence'->'controls_changed'='false' "
        "AND jsonb_array_length($1->'request'->'inputs')=1 AND $1->'request'->'controls'='[]' "
        "AND EXISTS(SELECT FROM jsonb_array_elements($1->'evidence'->'edges') e WHERE e->>'type'='DATA_FLOW' "
        "AND (e->>'changed')::boolean)",p),"t"))
    {
        Jsonb *validated = bl_repair_set_guard(p);

        if (validated)
            return record_step(validated,request,"llm","REUSE_SEMANTIC");
    }
    if (!strcmp(decision,"CHECK_CONTRACT"))
    {
        Jsonb *semantic = bl_reuse_evidence(p);

        p = bl_repair_merge(p,psprintf("{\"evidence\":%s}",JsonbToCString(NULL,&semantic->root,0)));
        decision = !strcmp(bl_repair_one("SELECT coalesce($1->'evidence'->>'reuse','false')",p),"true")
                   ? "REUSE_SEMANTIC" : "REEXECUTE";
    }
    if (strcmp(decision,"REEXECUTE"))
        return record_step(p,request,"llm",decision);

    return bl_repair_one(psprintf(
        "UPDATE branchlab_g0.repair_steps SET step_token=coalesce(step_token,gen_random_uuid()),"
        "model_request=coalesce(model_request,%s::jsonb),evidence=$1->'evidence',decision='REEXECUTE' "
        "WHERE attempt=($1->>'attempt_id')::uuid AND original=($1->>'original')::bigint "
        "RETURNING jsonb_build_object('status','NEED_MODEL','step_token',step_token,'event',$1->'event','model_request',model_request)",
        quote_literal_cstr(bl_repair_one(model_context,p))),p);
}

static char *
record_output(Jsonb *p)
{
    Jsonb *request;

    bl_repair_require("SELECT $1 ? 'output'",p,"model output is required");
    p = bl_repair_merge(p,bl_repair_one(
        "SELECT jsonb_build_object('original',s.original,'candidate',s.candidate,'evidence',s.evidence,"
        "'is_same'," BL_EXACT_JSON("s.model_output") "=" BL_EXACT_JSON("$1->'output'") ") FROM branchlab_g0.repair_steps s "
        "WHERE s.attempt=($1->>'attempt_id')::uuid AND s.step_token=($1->>'step_token')::uuid AND s.decision='REEXECUTE'",p));
    if (!strcmp(bl_repair_one("SELECT ($1->'candidate'<>'null'::jsonb)::text",p),"true"))
    {
        bl_repair_require("SELECT ($1->>'is_same')::boolean IS TRUE",p,"different model result for completed step");
        return bl_repair_one("SELECT jsonb_build_object('status','STEP_DONE','duplicate',true,'candidate_node',$1->'candidate')",p);
    }
    bl_repair_require("SELECT ($1->>'original')::bigint=min(original) FROM branchlab_g0.repair_steps "
        "WHERE attempt=($1->>'attempt_id')::uuid AND candidate IS NULL",p,"model step is not current");
    request = bl_repair_parse(bl_repair_one(psprintf("SELECT %s::jsonb || jsonb_build_object('output',$1->'output')",
                                         quote_literal_cstr(bl_repair_one(remap_request,p))),p));
    return record_step(p,request,"llm","REEXECUTE");
}

static char *
diagnostic(Jsonb *p)
{
    return bl_repair_one(
        "SELECT jsonb_build_object('status',CASE WHEN a.finished THEN 'CANDIDATE_READY' "
        "WHEN a.xid<>pg_current_xact_id() OR clock_timestamp()-a.started_at>interval '5 minutes' THEN 'EXPIRED' ELSE 'IN_PROGRESS' END,"
        "'attempt_id',a.id,'source_graph',a.source,'scratch_graph',a.scratch,'validation_id',a.report->'validation_id',"
        "'snapshot',a.report->'snapshot','strategy',CASE WHEN a.eager THEN 'eager' ELSE 'conditional' END,"
        "'graph_materialization',coalesce(a.report->>'graph_materialization','row'),'sql_replay_stats',(a.report->'sql_replay_stats') || (SELECT jsonb_build_object("
        "'sql_steps',count(*) FILTER(WHERE decision LIKE 'SQL_%'),"
        "'real_scan_steps',count(*) FILTER(WHERE decision='SQL_REFRESH'),"
        "'exact_reuse_steps',count(*) FILTER(WHERE decision='SQL_REUSE_EXACT'),"
        "'frame_refresh_steps',count(*) FILTER(WHERE decision='SQL_FRAME_REFRESH'),"
        "'stage_refresh_steps',count(*) FILTER(WHERE decision='SQL_STAGE_REFRESH')) "
        "FROM branchlab_g0.repair_steps s WHERE s.attempt=a.id),"
        "'authoritative_for_commit',false,'steps',(SELECT jsonb_agg(jsonb_build_object('original',s.original,"
        "'candidate',s.candidate,'event',s.initial->'event','initial_state',s.initial->'state',"
        "'decision',s.decision,'evidence',s.evidence) ORDER BY s.original) FROM branchlab_g0.repair_steps s WHERE s.attempt=a.id),"
        "'counts',(SELECT coalesce(jsonb_object_agg(decision,n),'{}') FROM (SELECT decision,count(*) n FROM "
        "branchlab_g0.repair_steps WHERE attempt=a.id AND candidate IS NOT NULL GROUP BY decision) x)) "
        "FROM branchlab_g0.repair_attempts a WHERE id=($1->>'attempt_id')::uuid",p);
}

char *
bl_repair_call(const char *op, Jsonb *p)
{
    bool get = !strcmp(op,"get_repair_attempt");
    bool discard = !strcmp(op,"discard_repair");
    bool record = !strcmp(op,"record_repair_output");

    if (!bl_repair_available(p))
        elog(ERROR,"repair requires extension 1.8");
    if (!strcmp(op,"compile_reuse_plan") || !strcmp(op,"install_reuse_plan"))
        return bl_reuse_plan(p,!strcmp(op,"install_reuse_plan"));
    if (!strcmp(op,"begin_repair") || !strcmp(op,"begin_eager_repair"))
        return begin_repair(p,!strcmp(op,"begin_eager_repair"));
    bl_pws_keys(p,record?",graph,attempt_id,step_token,output,":",graph,attempt_id,");
    p = load_attempt(p,!get && !discard);
    if (get)
        return diagnostic(p);
    if (discard)
    {
        bl_repair_query("DELETE FROM branchlab_g0.graphs WHERE id=$1->>'scratch'",p);
        return "{\"discarded\":true}";
    }
    bl_repair_require("SELECT ($1->>'same_xid')::boolean AND ($1->>'within_time')::boolean",
        p,"repair attempt expired: discard and begin a new RR transaction");
    if (record)
        return record_output(p);
    if (!strcmp(op,"advance_repair"))
    {
        bl_repair_require("SELECT NOT ($1->>'finished')::boolean",p,"repair already finished");
        return next_step(p);
    }
    bl_repair_require(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.repair_steps s LEFT JOIN branchlab_g0.nodes n "
        "ON n.graph=$1->>'scratch' AND n.id=s.candidate "
        "WHERE s.attempt=($1->>'attempt_id')::uuid AND (s.candidate IS NULL OR n.id IS NULL OR "
        "n.event IS DISTINCT FROM s.initial->>'event' OR n.kind IS DISTINCT FROM s.initial->>'kind' OR "
        "n.kind='SQL' AND n.body->'snapshot' IS DISTINCT FROM $1->'snapshot' OR "
        "n.kind='LLM' AND (n.body->'source_node' IS DISTINCT FROM to_jsonb(s.original) OR "
        "n.body->'source_validation_id' IS DISTINCT FROM $1->'validation_id')))",
        p,"cannot finish incomplete repair");
    bl_pws_validate_history(bl_repair_parse(bl_repair_one("SELECT jsonb_build_object('graph',$1->'scratch')",p)));
    if (!strcmp(bl_repair_one("SELECT coalesce(($1->>'frame_replay')::bool,false)",p),"t"))
        bl_repair_frame_finish(p);
    bl_repair_query("UPDATE branchlab_g0.graphs SET sealed=true WHERE id=$1->>'scratch'",p);
    bl_repair_query("UPDATE branchlab_g0.repair_attempts SET finished=true WHERE id=($1->>'attempt_id')::uuid",p);
    return bl_repair_one("SELECT $1->'diagnostic' || jsonb_build_object('private_write_set',$1->'pws')",
        bl_repair_merge(p,psprintf("{\"diagnostic\":%s,\"pws\":%s}",diagnostic(p),
            bl_pws_get(bl_repair_parse(bl_repair_one("SELECT jsonb_build_object('graph',$1->'scratch')",p))))));
}
