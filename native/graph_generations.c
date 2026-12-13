/* Managed lifecycle. The transaction row is locked before its active graph,
 * candidate and attempt, and only this module authorizes managed operations. */
#include "postgres.h"
#include "access/xact.h"
#include "executor/spi.h"
#include "miscadmin.h"
#include "core_graph.h"
#include "effective_sets.h"
#include "graph_generations.h"
#include "final_commit.h"
#include "frozen_graph_runtime.h"
#include "repair_read_frame.h"
#include "private_write_set.h"
#include "pruning_rules.h"
#include "repair_internal.h"
#include "semantic_graph.h"
#include "semantic_nodes.h"

static bool
available(Jsonb *p)
{
    return !strcmp(bl_repair_one("SELECT to_regclass('branchlab_g0.logical_transactions') IS NOT NULL",p),"t");
}

bool
bl_generation_operation(const char *op)
{
    const char *names[] = {"prepare_initial_plans","install_initial_plans",
        "prepare_candidate_plans","install_candidate_plans",
        "adopt_transaction","get_transaction","begin_transaction_round",
        "advance_transaction_repair","advance_transaction_batch","record_transaction_output","finish_transaction_repair",
        "get_candidate_context","build_candidate_core","build_candidate_semantics",
        "activate_candidate","discard_candidate","cancel_transaction","try_commit_transaction",
        "get_commit_receipt","begin_transaction_refresh","begin_transaction_round_incremental",
        "try_commit_physical"};
    int i;

    for (i=0;i<lengthof(names);i++)
        if (!strcmp(op,names[i]))
            return true;
    return false;
}

void
bl_generation_guard(const char *op, Jsonb *p)
{
    const char *diagnostics[] = {"snapshot","get_private_write_set","get_node",
        "get_execution_record","get_event","get_edge","incoming","outgoing","find_data"};
    int i;

    for (i=0;i<lengthof(diagnostics);i++)
        if (!strcmp(op,diagnostics[i]))
            return;
    if (available(p))
        bl_repair_require("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.transaction_generations "
                          "WHERE graph=$1->>'graph')",p,"managed graph requires logical transaction API");
}

static Jsonb *
graph_payload(Jsonb *p, const char *field)
{
    return bl_repair_parse(psprintf("{\"graph\":%s}",bl_repair_json(bl_repair_field(p,field))));
}

static void
lock_graph(Jsonb *p)
{
    bl_repair_query("SELECT 1 FROM branchlab_g0.graphs WHERE id=$1->>'graph' AND owner=session_user "
        "AND backend=pg_backend_pid() AND backend_start=(SELECT backend_start FROM pg_stat_activity "
        "WHERE pid=pg_backend_pid()) FOR UPDATE",p);
    if (SPI_processed!=1)
        elog(ERROR,"graph missing or belongs to another session");
}

static void
require_committed(const char *sql, Jsonb *p, const char *message)
{
    bool is_null;
    Datum xmin;

    bl_repair_query(sql,p);
    if (SPI_processed!=1)
        elog(ERROR,"%s",message);
    xmin = SPI_getbinval(SPI_tuptable->vals[0],SPI_tuptable->tupdesc,1,&is_null);
    if (is_null || TransactionIdIsCurrentTransactionId(DatumGetTransactionId(xmin)))
        elog(ERROR,"%s",message);
}

static char *
status(Jsonb *p)
{
    return bl_repair_one(
        "SELECT jsonb_build_object('transaction_id',t.id,'active_graph',t.active_graph,'generation',t.generation,"
        "'authoritative_for_commit',false,'attempts_started',t.attempts_started,'max_repairs',t.max_repairs,"
        "'strategy',CASE WHEN t.eager THEN 'eager' ELSE 'conditional' END,"
        "'active_pws',jsonb_build_object('graph',t.active_graph,'intent_count',"
        "(SELECT count(*) FROM branchlab_g0.private_write_set WHERE graph=t.active_graph)),"
        "'generations',(SELECT jsonb_agg(jsonb_build_object('graph',g.graph,'generation',g.generation,"
        "'state',g.state,'stage',g.stage,'parent_graph',g.parent,'attempt_id',g.attempt,"
        "'validation_id',a.report->'validation_id','snapshot',a.report->'snapshot') ORDER BY g.generation) "
        "FROM branchlab_g0.transaction_generations g LEFT JOIN branchlab_g0.repair_attempts a ON a.id=g.attempt "
        "WHERE g.transaction_id=t.id)) FROM branchlab_g0.logical_transactions t WHERE t.id=($1->>'transaction_id')::uuid",p);
}

static void
check_plan_seal(Jsonb *p, bool candidate_graph)
{
    if (!strcmp(bl_repair_one("SELECT to_regclass('branchlab_g0.plan_requests') IS NOT NULL",p),"t"))
        bl_repair_query(candidate_graph ?
            "SELECT branchlab_g0.plan_check($1->>'scratch','semantics') WHERE "
            "EXISTS(SELECT 1 FROM branchlab_g0.plan_requests WHERE graph=$1->>'scratch') OR "
            "EXISTS(SELECT 1 FROM branchlab_g0.plan_reuse_records WHERE graph=$1->>'scratch')" :
            "SELECT branchlab_g0.plan_check($1->>'graph','semantics') WHERE "
            "EXISTS(SELECT 1 FROM branchlab_g0.plan_requests WHERE graph=$1->>'graph') OR "
            "EXISTS(SELECT 1 FROM branchlab_g0.plan_reuse_records WHERE graph=$1->>'graph')",p);
}

static char *
adopt(Jsonb *p)
{
    bl_pws_keys(p,",graph,max_repairs,task,strategy,");
    lock_graph(p);
    bl_repair_require("SELECT (NOT($1 ? 'max_repairs') OR jsonb_typeof($1->'max_repairs')='number' "
        "AND ($1->>'max_repairs') ~ '^(10|[1-9])$') AND (NOT($1 ? 'strategy') OR "
        "$1->>'strategy' IN ('eager','conditional')) AND (NOT($1 ? 'task') OR jsonb_typeof($1->'task') IN ('object','string'))",
        p,"invalid transaction configuration");
    bl_generation_guard("adopt_transaction",p);
    bl_repair_require("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.repair_attempts "
        "WHERE source=$1->>'graph' OR scratch=$1->>'graph')",p,"resolve standalone attempts before adoption");
    require_committed("SELECT s.xmin FROM branchlab_g0.semantic_graphs s JOIN branchlab_g0.graphs g ON g.id=s.graph "
        "JOIN branchlab_g0.core_graphs c ON c.graph=g.id JOIN branchlab_g0.semantic_plans n ON n.graph=g.id "
        "WHERE g.id=$1->>'graph' AND g.sealed",p,"adoption requires committed complete G2");
    bl_repair_check_source(p);
    bl_pws_validate_history(p);
    check_plan_seal(p,false);
    if (!strcmp(bl_repair_one("SELECT to_regclass('branchlab_g0.plan_requests') IS NOT NULL",p),"t"))
        bl_repair_require("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.plan_requests WHERE graph=$1->>'graph' "
            "AND (settings->'task')::text COLLATE \"C\"<>coalesce($1->'task','{}')::text)",p,"plan task changed");
    p = bl_repair_merge(p,bl_repair_one(
        "INSERT INTO branchlab_g0.logical_transactions(active_graph,backend_start,max_repairs,task,eager) "
        "SELECT id,backend_start,coalesce(($1->>'max_repairs')::int,3),coalesce($1->'task','{}'),"
        "coalesce($1->>'strategy'='eager',false) FROM branchlab_g0.graphs WHERE id=$1->>'graph' "
        "RETURNING jsonb_build_object('transaction_id',id)",p));
    bl_repair_query("INSERT INTO branchlab_g0.transaction_generations(transaction_id,graph,generation,state,stage) "
        "VALUES(($1->>'transaction_id')::uuid,$1->>'graph',0,'ACTIVE','G2_READY')",p);
    return status(p);
}

static Jsonb *
load_transaction(Jsonb *p)
{
    return bl_repair_merge(p,bl_repair_one(
        "SELECT jsonb_build_object('graph',t.active_graph,'generation',t.generation,'task',t.task,'eager',t.eager,"
        "'budget',t.attempts_started<t.max_repairs) FROM branchlab_g0.logical_transactions t "
        "JOIN branchlab_g0.transaction_generations g ON g.transaction_id=t.id AND g.graph=t.active_graph "
        "AND g.generation=t.generation AND g.state='ACTIVE' "
        "WHERE t.id=($1->>'transaction_id')::uuid AND t.owner=session_user AND t.backend=pg_backend_pid() "
        "AND t.backend_start=(SELECT backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()) FOR UPDATE OF t",p));
}

static char *
begin_round(Jsonb *p, bool refresh, bool incremental)
{
    char *result;
    char *frame = NULL;
    Jsonb *source = graph_payload(p,"graph");
    bool frame_replay=!refresh && !strcmp(bl_repair_one("SELECT coalesce($1->>'sql_replay','full')",p),"frame");

    if (frame_replay)
        bl_repair_frame_check_transaction(p);

    require_committed("SELECT xmin FROM branchlab_g0.transaction_generations WHERE graph=$1->>'graph'",
                      p,"round requires committed active generation");
    bl_repair_require("SELECT last_round_xid IS DISTINCT FROM pg_current_xact_id() "
        "FROM branchlab_g0.logical_transactions WHERE id=($1->>'transaction_id')::uuid",
        p,"round already observed in this transaction");
    bl_repair_require("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.transaction_generations "
        "WHERE transaction_id=($1->>'transaction_id')::uuid AND state IN ('BUILDING','READY'))",
        p,"discard or activate the pending candidate first");
    result = bl_repair_observe_mode(source,refresh || frame_replay ? &frame : NULL,incremental);
    bl_repair_query("UPDATE branchlab_g0.logical_transactions SET last_round_xid=pg_current_xact_id() "
        "WHERE id=($1->>'transaction_id')::uuid",p);
    p = bl_repair_merge(p,psprintf("{\"report\":%s}",result));
    if (refresh)
    {
        Jsonb *check = bl_repair_merge(p,"{\"mode\":\"strict_version\"}");
        GraphRuntime *runtime = bl_prepare_raw_certification(check);
        Jsonb *certificate = bl_certify_frame(runtime,check,bl_repair_parse(frame),NULL);

        p = bl_repair_merge(p,psprintf("{\"raw_check\":%s}",JsonbToCString(NULL,&certificate->root,0)));
    }
    bl_repair_require("SELECT $1->'report'->'invalid_node_ids'<>'[]' OR "
        "$1->'report'->'pending_node_ids'<>'[]' OR "
        "$1->'report'->'validation_report'->'effective_unverifiable_data_node_ids'='[]'",
        p,"all-valid report contains effective unverifiable observations");
    if (!strcmp(bl_repair_one(
        "SELECT EXISTS(SELECT 1 FROM jsonb_array_elements($1->'report'->'validation_report'->'private_write_observations') o "
        "WHERE o->>'key_status'='KEY_COLLISION') OR "
        "coalesce($1->'raw_check'->>'status' IN ('WRITE_BLOCKED','UNVERIFIABLE'),false) OR "
        "($1->'report'->'invalid_node_ids'='[]' AND $1->'report'->'pending_node_ids'='[]' "
        "AND coalesce($1->'raw_check'->>'status','CERTIFIED')='CERTIFIED') OR NOT ($1->>'budget')::boolean",p),"t"))
        return bl_repair_one(
            "SELECT jsonb_build_object('status',CASE WHEN EXISTS(SELECT 1 FROM "
            "jsonb_array_elements($1->'report'->'validation_report'->'private_write_observations') o "
            "WHERE o->>'key_status'='KEY_COLLISION') THEN 'WRITE_BLOCKED' "
            "WHEN $1->'raw_check'->>'status' IN ('WRITE_BLOCKED','UNVERIFIABLE') THEN $1->'raw_check'->>'status' "
            "WHEN $1->'report'->'invalid_node_ids'='[]' AND $1->'report'->'pending_node_ids'='[]' "
            "AND coalesce($1->'raw_check'->>'status','CERTIFIED')='CERTIFIED' "
            "THEN CASE WHEN $1 ? 'raw_check' THEN 'NO_REFRESH_NEEDED' ELSE 'NO_REPAIR_NEEDED' END "
            "ELSE 'REPAIR_LIMIT' END,'report',$1->'report','raw_check',$1->'raw_check',"
            "'active_graph',$1->'graph','generation',$1->'generation','authoritative_for_commit',false)",p);
    source=bl_repair_merge(source,bl_repair_one("SELECT jsonb_build_object('graph_materialization',coalesce($1->>'graph_materialization','row'))",p));
    p = bl_repair_merge(p,bl_repair_start_mode(source,bl_repair_field(p,"eager")->val.boolean,
        result,frame_replay,frame_replay ? frame : NULL));
    bl_repair_query("INSERT INTO branchlab_g0.transaction_generations(transaction_id,graph,generation,parent,attempt,state,stage) "
        "VALUES(($1->>'transaction_id')::uuid,$1->>'scratch_graph',($1->>'generation')::int+1,$1->>'graph',"
        "($1->>'attempt_id')::uuid,'BUILDING','REPLAYING')",p);
    bl_repair_query("UPDATE branchlab_g0.logical_transactions SET attempts_started=attempts_started+1 "
        "WHERE id=($1->>'transaction_id')::uuid",p);
    return bl_repair_one("SELECT jsonb_build_object('status','REPAIR_STARTED','attempt_id',$1->'attempt_id',"
        "'report',$1->'report','raw_check',$1->'raw_check','active_graph',$1->'graph','scratch_graph',$1->'scratch_graph',"
        "'generation',$1->'generation','sql_replay_stats',$1->'sql_replay_stats','authoritative_for_commit',false)",p);
}

/* Hash each row before aggregating to keep the canonical G0 witness compact. */
static char *
fingerprint(Jsonb *p)
{
    return bl_repair_one(
        "WITH hashes AS ("
        "SELECT 'node:'||n.id k,sha256(convert_to(to_jsonb(n)::text,'UTF8')) v FROM branchlab_g0.nodes n WHERE n.graph=$1->>'scratch' UNION ALL "
        "SELECT 'edge:'||e.id,sha256(convert_to(to_jsonb(e)::text,'UTF8')) FROM branchlab_g0.edges e WHERE e.graph=$1->>'scratch' UNION ALL "
        "SELECT 'intent:'||w.intent_id,sha256(convert_to(to_jsonb(w)::text,'UTF8')) FROM branchlab_g0.private_write_set w WHERE w.graph=$1->>'scratch' UNION ALL "
        "SELECT 'relation:'||r.relid,sha256(convert_to((CASE WHEN to_jsonb(r)->>'point_key' IS NULL "
        "THEN to_jsonb(r)-'point_key' ELSE to_jsonb(r) END)::text,'UTF8')) "
        "FROM branchlab_g0.relations r WHERE r.graph=$1->>'scratch' UNION ALL "
        "SELECT 'step:'||s.original,sha256(convert_to(to_jsonb(s)::text,'UTF8')) FROM branchlab_g0.repair_steps s WHERE s.attempt=($1->>'attempt_id')::uuid) "
        "SELECT encode(sha256(convert_to(coalesce(string_agg(encode(v,'hex'),'' ORDER BY k COLLATE \"C\"),''),'UTF8')),'hex') FROM hashes",p);
}

static Jsonb *
candidate(Jsonb *p)
{
    Jsonb *args = bl_repair_merge(p,bl_repair_one(
        "SELECT jsonb_build_object('scratch',g.graph,'stage',g.stage,'state',g.state,'digest',g.g0_digest,"
        "'old_core_plan',g.core_plan,'old_semantic_plan',g.semantic_plan) "
        "FROM branchlab_g0.transaction_generations g JOIN branchlab_g0.repair_attempts a ON a.id=g.attempt "
        "WHERE g.transaction_id=($1->>'transaction_id')::uuid AND g.parent=$1->>'graph' "
        "AND g.generation=($1->>'generation')::int+1 AND g.state IN ('BUILDING','READY') "
        "AND a.id=($1->>'attempt_id')::uuid AND a.source=g.parent AND a.scratch=g.graph FOR UPDATE OF g",p));

    lock_graph(graph_payload(args,"scratch"));
    bl_repair_query("SELECT 1 FROM branchlab_g0.repair_attempts WHERE id=($1->>'attempt_id')::uuid FOR UPDATE",args);
    return args;
}

static void
check_frozen(Jsonb *p, Jsonb *scratch)
{
    char *expected = bl_repair_one("SELECT coalesce($1->>'digest','')",p);

    require_committed("SELECT a.xmin FROM branchlab_g0.repair_attempts a JOIN branchlab_g0.graphs g ON g.id=a.scratch "
        "WHERE a.id=($1->>'attempt_id')::uuid AND a.finished AND g.sealed",p,"candidate requires committed finished G0");
    if (strcmp(expected,fingerprint(p)))
        elog(ERROR,"candidate G0 or replay mapping changed after finish");
    bl_pws_validate_history(scratch);
    bl_repair_require("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.repair_attempts a,"
        "jsonb_array_elements(a.report->'validation_report'->'private_write_observations') o "
        "WHERE a.id=($1->>'attempt_id')::uuid AND o->>'key_status'='KEY_COLLISION')",
        p,"candidate has write collision evidence");
}

/* The caller holds the managed transaction, candidate and attempt locks.
 * Use a nested SPI context per step to release intermediate result tables.
 * Keep the usual attempt expiry, identity and predecessor checks on each step. */
static char *
advance_batch(Jsonb *source)
{
    MemoryContext outer = CurrentMemoryContext;
    int i;

    for (i=0; i<32; i++)
    {
        char *reply;
        JsonbValue *status;
        bool done;

        CHECK_FOR_INTERRUPTS();
        if (SPI_connect()!=SPI_OK_CONNECT)
            elog(ERROR,"could not start repair step");
        reply = bl_repair_call("advance_repair",source);
        status = bl_repair_field(bl_repair_parse(reply),"status");
        if (!status || status->type!=jbvString)
            elog(ERROR,"missing repair status");
        done = i==31 || status->val.string.len!=9 ||
               memcmp(status->val.string.val,"STEP_DONE",9)!=0;
        if (done)
            reply = MemoryContextStrdup(outer,reply);
        if (SPI_finish()!=SPI_OK_FINISH)
            elog(ERROR,"could not release repair step");
        if (done)
            return reply;
    }
    elog(ERROR,"unexpected repair batch termination");
    return NULL;
}

static char *
replay(const char *op, Jsonb *p, Jsonb *source)
{
    bool record = !strcmp(op,"record_transaction_output");
    bool finish = !strcmp(op,"finish_transaction_repair");
    char *result;

    bl_repair_require("SELECT $1->>'stage'='REPLAYING'",p,"candidate replay already finished");
    source = bl_repair_merge(source,bl_repair_one(record ?
        "SELECT jsonb_build_object('attempt_id',$1->'attempt_id','step_token',$1->'step_token','output',$1->'output')" :
        "SELECT jsonb_build_object('attempt_id',$1->'attempt_id')",p));
    if (!strcmp(op,"advance_transaction_batch"))
        return advance_batch(source);
    result = bl_repair_call(record ? "record_repair_output" : finish ? "finish_repair" : "advance_repair",source);
    if (finish)
    {
        p = bl_repair_merge(p,psprintf("{\"fingerprint\":\"%s\"}",fingerprint(p)));
        bl_repair_query("UPDATE branchlab_g0.transaction_generations SET stage='G0_READY',g0_digest=$1->>'fingerprint' "
            "WHERE graph=$1->>'scratch'",p);
    }
    return result;
}

static char *
context(Jsonb *p, Jsonb *scratch)
{
    bool core = !strcmp(bl_repair_one("SELECT coalesce($1->>'phase','')",p),"core");
    char *base;

    bl_repair_require(core ? "SELECT $1->>'stage'='G0_READY'" :
        "SELECT $1->>'phase'='semantics' AND $1->>'stage'='G1_READY'",p,"invalid candidate context phase");
    base = core ? bl_pruning_call("get_pruning_context",scratch) : bl_semantic_call("get_semantic_context",scratch);
    p = bl_repair_merge(p,psprintf("{\"context\":%s,\"pws\":%s}",base,bl_pws_get(scratch)));
    return bl_repair_one(
        "SELECT $1->'context' || jsonb_build_object('task',$1->'task','private_write_set',$1->'pws',"
        "'input_edges',(SELECT coalesce(jsonb_agg(to_jsonb(e)-'graph' ORDER BY e.id),'[]') FROM branchlab_g0.edges e "
        "WHERE e.graph=$1->>'scratch' AND type IN ('DATA_FLOW','OUTPUT','CONTROL')))",p);
}

static char *
build_core(Jsonb *p, Jsonb *scratch)
{
    char *request = bl_repair_one("SELECT jsonb_build_object('plan',$1->'plan','origin',$1->'origin')",p);
    Jsonb *args = bl_repair_merge(p,psprintf("{\"requested\":%s}",request));

    if (strcmp(bl_repair_one("SELECT $1->>'stage'",p),"G0_READY"))
    {
        bl_repair_require("SELECT ($1->'requested')::text COLLATE \"C\"=($1->'old_core_plan')::text",args,"different candidate core plan already installed");
        return "{\"status\":\"G1_READY\",\"duplicate\":true}";
    }
    bl_sets_call("init_effective_sets",scratch);
    bl_pruning_call("apply_pruning_plan",bl_repair_merge(scratch,bl_repair_one(
        "SELECT jsonb_build_object('plan',$1->'plan')",p)));
    bl_core_call("build_core_graph",bl_repair_merge(scratch,bl_repair_one(
        "SELECT jsonb_build_object('internal_sql_ids',coalesce(jsonb_agg(s.candidate ORDER BY s.candidate),'[]')) "
        "FROM branchlab_g0.core_graphs c JOIN branchlab_g0.repair_steps s "
        "ON s.original=ANY(c.internal_sql_ids) AND s.attempt=($1->>'attempt_id')::uuid "
        "WHERE c.graph=$1->>'graph'",p)));
    bl_repair_query("UPDATE branchlab_g0.transaction_generations SET stage='G1_READY',core_plan=$1->'requested' "
        "WHERE graph=$1->>'scratch'",args);
    return "{\"status\":\"G1_READY\"}";
}

static char *
derived_fingerprint(Jsonb *p)
{
    return bl_repair_one(
        "WITH rows AS ("
        "SELECT 'core' k,to_jsonb(c) v FROM branchlab_g0.core_graphs c WHERE c.graph=$1->>'scratch' UNION ALL "
        "SELECT 'sets:'||e.edge_id,to_jsonb(e) FROM branchlab_g0.edge_effective_sets e WHERE e.graph=$1->>'scratch' UNION ALL "
        "SELECT 'svn_plan',to_jsonb(s) FROM branchlab_g0.semantic_plans s WHERE s.graph=$1->>'scratch' UNION ALL "
        "SELECT 'svn:'||s.svn_id,to_jsonb(s) FROM branchlab_g0.semantic_nodes s WHERE s.graph=$1->>'scratch' UNION ALL "
        "SELECT 'overlay',to_jsonb(s) FROM branchlab_g0.semantic_graphs s WHERE s.graph=$1->>'scratch' UNION ALL "
        "SELECT 'coverage:'||s.data_node_id||':'||s.edge_id||':'||s.svn_id,to_jsonb(s) "
        "FROM branchlab_g0.semantic_route_coverage s WHERE s.graph=$1->>'scratch' UNION ALL "
        "SELECT 'reuse',to_jsonb(r) FROM branchlab_g0.reuse_plans r WHERE r.graph=$1->>'scratch') "
        "SELECT encode(sha256(convert_to(coalesce(string_agg(encode(sha256(convert_to(v::text,'UTF8')),'hex'),"
        "'' ORDER BY k COLLATE \"C\"),''),'UTF8')),'hex') FROM rows",p);
}

static char *
build_semantics(Jsonb *p, Jsonb *scratch)
{
    Jsonb *args = bl_repair_merge(p,bl_repair_one(
        "SELECT jsonb_build_object('requested',jsonb_build_object('svn_plan',$1->'svn_plan',"
        "'reuse_plan',$1->'reuse_plan','origin',$1->'origin'))",p));

    if (!strcmp(bl_repair_one("SELECT $1->>'stage'",p),"G2_READY"))
    {
        bl_repair_require("SELECT ($1->'requested')::text COLLATE \"C\"=($1->'old_semantic_plan')::text",args,"different candidate semantic plan already installed");
        return "{\"status\":\"READY\",\"duplicate\":true}";
    }
    bl_repair_require("SELECT $1->>'stage'='G1_READY'",p,"candidate requires frozen G1");
    bl_semantic_call("install_semantic_nodes",bl_repair_merge(scratch,bl_repair_one(
        "SELECT jsonb_build_object('plan',$1->'svn_plan')",p)));
    bl_semantic_graph_call("build_semantic_graph",scratch);
    bl_reuse_plan(bl_repair_merge(scratch,bl_repair_one("SELECT jsonb_build_object('plan',$1->'reuse_plan')",p)),true);
    args = bl_repair_merge(args,psprintf("{\"derived\":\"%s\"}",derived_fingerprint(p)));
    bl_repair_query("UPDATE branchlab_g0.transaction_generations SET stage='G2_READY',state='READY',semantic_plan=$1->'requested',"
        "derived_digest=$1->>'derived' "
        "WHERE graph=$1->>'scratch'",args);
    return "{\"status\":\"READY\"}";
}

/* The proposal remains private. No client-provided plan reaches a compiler
 * until the ticket, revision, stage, complete scope and merge have passed. */
static char *
plan_stage(Jsonb *p, Jsonb *graph, bool initial, bool prepare)
{
    Jsonb *args;
    bool core;
    char *reply;

    if (prepare)
        return bl_repair_one("SELECT branchlab_g0.plan_stage($1,'prepare')",p);
    args=bl_repair_merge(p,bl_repair_one("SELECT branchlab_g0.plan_stage($1,'install')",p));
    if (bl_repair_field(args,"duplicate"))
        return "{\"duplicate\":true}";
    core=!strcmp(bl_repair_one("SELECT $1->>'phase'",args),"core");
    if (!initial)
        reply=core ? build_core(args,graph) : build_semantics(args,graph);
    else if (core)
    {
        bl_sets_call("init_effective_sets",graph);
        bl_pruning_call("apply_pruning_plan",bl_repair_merge(graph,bl_repair_one(
            "SELECT jsonb_build_object('plan',$1->'plan')",args)));
        bl_core_call("build_core_graph",bl_repair_merge(graph,bl_repair_one(
            "SELECT jsonb_build_object('internal_sql_ids',$1->'internal_sql_ids')",args)));
        reply="{\"status\":\"G1_READY\"}";
    }
    else
    {
        bl_semantic_call("install_semantic_nodes",bl_repair_merge(graph,bl_repair_one(
            "SELECT jsonb_build_object('plan',$1->'svn_plan')",args)));
        bl_semantic_graph_call("build_semantic_graph",graph);
        bl_reuse_plan(bl_repair_merge(graph,bl_repair_one(
            "SELECT jsonb_build_object('plan',$1->'reuse_plan')",args)),true);
        reply="{\"status\":\"READY\"}";
    }
    return bl_repair_one("SELECT $1->'reply'||jsonb_build_object('record_bytes',branchlab_g0.plan_seal($1))",
        bl_repair_merge(args,psprintf("{\"reply\":%s}",reply)));
}

static char *
activate(Jsonb *p)
{
    char *digest;

    bl_repair_require("SELECT $1->>'state'='READY' AND $1->>'stage'='G2_READY' AND EXISTS("
        "SELECT 1 FROM branchlab_g0.core_graphs c JOIN branchlab_g0.semantic_graphs g USING(graph) "
        "JOIN branchlab_g0.semantic_plans s USING(graph) JOIN branchlab_g0.reuse_plans r USING(graph) "
        "WHERE c.graph=$1->>'scratch' AND r.plan=$1->'old_semantic_plan'->'reuse_plan')",
        p,"candidate activation requires complete G2 and reuse plan");
    require_committed("SELECT xmin FROM branchlab_g0.semantic_graphs WHERE graph=$1->>'scratch'",
                      p,"activation requires committed candidate G2");
    check_plan_seal(p,true);
    digest = bl_repair_one("SELECT derived_digest FROM branchlab_g0.transaction_generations "
                           "WHERE graph=$1->>'scratch'",p);
    if (strcmp(digest,derived_fingerprint(p)))
        elog(ERROR,"candidate derived evidence changed after build");
    bl_repair_query("UPDATE branchlab_g0.transaction_generations SET state='RETIRED' WHERE graph=$1->>'graph'",p);
    bl_repair_query("UPDATE branchlab_g0.transaction_generations SET state='ACTIVE' WHERE graph=$1->>'scratch'",p);
    bl_repair_query("UPDATE branchlab_g0.logical_transactions SET active_graph=$1->>'scratch',generation=generation+1 "
        "WHERE id=($1->>'transaction_id')::uuid",p);
    return status(p);
}

void
bl_generation_check_committable(Jsonb *p, Jsonb *source)
{
    require_committed(
        "SELECT s.xmin FROM branchlab_g0.semantic_graphs s JOIN branchlab_g0.graphs g ON g.id=s.graph "
        "JOIN branchlab_g0.core_graphs c ON c.graph=g.id JOIN branchlab_g0.semantic_plans n ON n.graph=g.id "
        "WHERE g.id=$1->>'graph' AND g.sealed AND g.execution_mode='staged'",p,
        "commit requires committed frozen staged G2");
    require_committed("SELECT xmin FROM branchlab_g0.transaction_generations WHERE graph=$1->>'graph'",p,
        "commit requires committed active generation");
    bl_repair_check_templates(source);
    bl_pws_validate_history(source);
    if (strcmp(bl_repair_one("SELECT ($1->>'generation')::int=0",p),"t"))
    {
        p = bl_repair_merge(p,bl_repair_one(
            "SELECT jsonb_build_object('scratch',g.graph,'attempt_id',g.attempt,'digest',g.g0_digest,"
            "'derived_digest',g.derived_digest) FROM branchlab_g0.transaction_generations g "
            "JOIN branchlab_g0.repair_attempts a ON a.id=g.attempt AND a.scratch=g.graph AND a.source=g.parent "
            "JOIN branchlab_g0.transaction_generations parent ON parent.graph=g.parent "
            "AND parent.transaction_id=g.transaction_id AND parent.generation=g.generation-1 AND parent.state='RETIRED' "
            "WHERE g.graph=$1->>'graph'",p));
        check_frozen(p,source);
        if (strcmp(bl_repair_one("SELECT $1->>'derived_digest'",p),derived_fingerprint(p)))
            elog(ERROR,"active derived evidence changed after activation");
    }
}

char *
bl_generation_call(const char *op, Jsonb *p)
{
    const char *fields = ",transaction_id,expected_generation,attempt_id,";
    Jsonb *source, *scratch;

    if (!available(p))
        elog(ERROR,"logical transactions require extension 1.9");
    if (!strcmp(op,"adopt_transaction"))
        return adopt(p);
    if (!strcmp(op,"try_commit_physical"))
    {
        bl_pws_keys(p,",graph,");
        lock_graph(p);
        bl_generation_guard(op,p);
        require_committed("SELECT xmin FROM branchlab_g0.graphs WHERE id=$1->>'graph' "
                          "AND sealed AND execution_mode='staged'",p,
                          "physical commit requires a committed sealed staged graph");
        bl_repair_require("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.repair_attempts "
            "WHERE source=$1->>'graph' OR scratch=$1->>'graph') AND "
            "NOT EXISTS(SELECT 1 FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph') AND "
            "NOT EXISTS(SELECT 1 FROM branchlab_g0.plan_requests WHERE graph=$1->>'graph') AND "
            "(SELECT count(*) BETWEEN 1 AND 1000 FROM branchlab_g0.nodes "
            "WHERE graph=$1->>'graph' AND kind IN ('SQL','LLM'))",p,
            "physical commit requires a fresh unmanaged G0 history");
        source = p;
        p = bl_repair_merge(p,bl_repair_one("SELECT jsonb_build_object('transaction_id',gen_random_uuid(),"
                            "'generation',0,'mode','strict_version')",source));
        return bl_final_commit(p,source,true);
    }
    if (!strcmp(op,"prepare_initial_plans") || !strcmp(op,"install_initial_plans"))
    {
        bool prepare=!strcmp(op,"prepare_initial_plans");
        bl_pws_keys(p,prepare ? ",graph,phase,task,mode,origin,protocol,internal_sql_ids," :
                                ",graph,phase,task,nonce,responses,");
        lock_graph(p);
        bl_generation_guard(op,p);
        bl_repair_guard(op,p);
        return plan_stage(p,graph_payload(p,"graph"),true,prepare);
    }
    if (!strcmp(op,"get_transaction") || !strcmp(op,"get_commit_receipt"))
        fields = ",transaction_id,";
    else if (!strcmp(op,"try_commit_transaction"))
        fields = ",transaction_id,expected_generation,mode,";
    else if (!strcmp(op,"begin_transaction_round") || !strcmp(op,"begin_transaction_round_incremental"))
        fields = ",transaction_id,expected_generation,sql_replay,graph_materialization,";
    else if (!strcmp(op,"begin_transaction_refresh") || !strcmp(op,"cancel_transaction"))
        fields = ",transaction_id,expected_generation,";
    else if (!strcmp(op,"record_transaction_output"))
        fields = ",transaction_id,expected_generation,attempt_id,step_token,output,";
    else if (!strcmp(op,"prepare_candidate_plans"))
        fields = ",transaction_id,expected_generation,attempt_id,phase,mode,origin,protocol,regenerate,";
    else if (!strcmp(op,"install_candidate_plans"))
        fields = ",transaction_id,expected_generation,attempt_id,phase,nonce,responses,regenerate,";
    else if (!strcmp(op,"get_candidate_context"))
        fields = ",transaction_id,expected_generation,attempt_id,phase,";
    else if (!strcmp(op,"build_candidate_core"))
        fields = ",transaction_id,expected_generation,attempt_id,plan,origin,";
    else if (!strcmp(op,"build_candidate_semantics"))
        fields = ",transaction_id,expected_generation,attempt_id,svn_plan,reuse_plan,origin,";
    bl_pws_keys(p,fields);
    bl_repair_require("SELECT NOT($1 ? 'sql_replay') OR ($1->>'sql_replay' IN ('full','frame')) IS TRUE",
        p,"sql_replay must be full or frame");
    bl_repair_require("SELECT NOT($1 ? 'graph_materialization') OR ($1->>'graph_materialization' IN ('row','batch','transfer')) IS TRUE",p,"graph_materialization must be row, batch or transfer");
    p = load_transaction(p);
    if (!strcmp(op,"get_transaction"))
    {
        char *current = status(p);

        if (!bl_commit_available(p))
            return current;
        p = bl_repair_merge(p,psprintf("{\"state\":%s}",current));
        return bl_repair_one(
            "SELECT $1->'state' || jsonb_build_object('status',coalesce((SELECT CASE WHEN "
            "physical_xid=pg_current_xact_id_if_assigned() THEN 'PUBLISHED_PENDING_COMMIT' ELSE 'COMMITTED' END "
            "FROM branchlab_g0.commit_receipts WHERE transaction_id=($1->>'transaction_id')::uuid),'ACTIVE'))",p);
    }
    if (!strcmp(op,"get_commit_receipt") || !strcmp(op,"try_commit_transaction") || !strcmp(op,"begin_transaction_refresh"))
        if (!bl_commit_available(p))
            elog(ERROR,"final commit requires extension 1.10");
    if (!strcmp(op,"get_commit_receipt"))
        return bl_commit_receipt(p);
    if (!strcmp(op,"try_commit_transaction"))
    {
        if (strcmp(bl_repair_one("SELECT ($1->'expected_generation'=$1->'generation') IS TRUE",p),"t"))
            return "{\"status\":\"STALE_GENERATION\",\"authoritative_for_commit\":false}";
        p = bl_repair_merge(p,bl_repair_one("SELECT jsonb_build_object('mode',coalesce($1->>'mode','strict_version'))",p));
        bl_repair_require("SELECT $1->>'mode' IN ('strict_version','exact_refresh','semantic_commit')",p,"unsupported final certification mode");
        source = graph_payload(p,"graph");
        lock_graph(source);
        return bl_final_commit(p,source,false);
    }
    if (bl_commit_has_receipt(p))
        elog(ERROR,"committed logical transaction is terminal");
    bl_repair_require("SELECT $1->'expected_generation'=$1->'generation'",p,"stale expected generation");
    source = graph_payload(p,"graph");
    lock_graph(source);
    if (!strcmp(op,"begin_transaction_round") || !strcmp(op,"begin_transaction_round_incremental") ||
        !strcmp(op,"begin_transaction_refresh"))
        return begin_round(p,!strcmp(op,"begin_transaction_refresh"),!strcmp(op,"begin_transaction_round_incremental"));
    if (!strcmp(op,"cancel_transaction"))
    {
        p = bl_repair_merge(p,bl_repair_one(
            "SELECT jsonb_build_object('members',jsonb_agg(graph)) FROM branchlab_g0.transaction_generations "
            "WHERE transaction_id=($1->>'transaction_id')::uuid",p));
        bl_repair_query("DELETE FROM branchlab_g0.logical_transactions WHERE id=($1->>'transaction_id')::uuid",p);
        bl_repair_query("DELETE FROM branchlab_g0.graphs WHERE id IN (SELECT jsonb_array_elements_text($1->'members'))",p);
        bl_frozen_invalidate();
        return "{\"status\":\"CANCELLED\"}";
    }
    p = candidate(p);
    if (!strcmp(op,"discard_candidate"))
    {
        bl_repair_query("DELETE FROM branchlab_g0.transaction_generations WHERE graph=$1->>'scratch'",p);
        bl_repair_query("DELETE FROM branchlab_g0.graphs WHERE id=$1->>'scratch'",p);
        return "{\"status\":\"DISCARDED\"}";
    }
    if (!strcmp(op,"advance_transaction_repair") || !strcmp(op,"advance_transaction_batch") ||
        !strcmp(op,"record_transaction_output") ||
        !strcmp(op,"finish_transaction_repair"))
    {
        if (!strcmp(op,"record_transaction_output"))
            bl_repair_require("SELECT $1 ? 'output' AND jsonb_typeof($1->'step_token')='string'",p,"missing model output or step token");
        return replay(op,p,source);
    }
    scratch = graph_payload(p,"scratch");
    check_frozen(p,scratch);
    if (!strcmp(op,"prepare_candidate_plans") || !strcmp(op,"install_candidate_plans"))
    {
        bool prepare=!strcmp(op,"prepare_candidate_plans");
        if (prepare)
            bl_repair_require("SELECT ($1->>'phase'='core' AND $1->>'stage'='G0_READY') OR "
                "($1->>'phase'='semantics' AND $1->>'stage'='G1_READY')",p,"invalid plan preparation stage");
        return plan_stage(p,scratch,false,prepare);
    }
    if (!strcmp(op,"get_candidate_context"))
        return context(p,scratch);
    if (!strcmp(op,"activate_candidate"))
    {
        char *result=activate(p);

        bl_frozen_invalidate();
        return result;
    }
    if (!strcmp(bl_repair_one("SELECT to_regclass('branchlab_g0.plan_requests') IS NOT NULL",p),"t"))
        bl_repair_require("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.plan_requests WHERE graph=$1->>'scratch')",
            p,"use the prepared plan installation API");
    bl_repair_require("SELECT $1->>'origin' IN ('model','stub','conservative')",p,"provide candidate plan origin");
    if (!strcmp(op,"build_candidate_core"))
        return build_core(p,scratch);
    return build_semantics(p,scratch);
}
