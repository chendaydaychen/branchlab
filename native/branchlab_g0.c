/*
 * G0: C event handling and controlled SPI execution. Tables provide durable
 * maps, adjacency indexes and transaction-safe record ownership. No executor
 * hook, semantic pruning or concurrency-control protocol is installed.
 */
#include "postgres.h"
#include "fmgr.h"
#include "executor/spi.h"
#include "lib/stringinfo.h"
#include "miscadmin.h"
#include "nodes/parsenodes.h"
#include "utils/guc.h"
#include "utils/builtins.h"
#include "utils/jsonb.h"
#include "utils/json.h"
#include "utils/lsyscache.h"
#include "utils/snapmgr.h"
#include "catalog/pg_type_d.h"
#include "effective_sets.h"
#include "pruning_rules.h"
#include "core_graph.h"
#include "semantic_nodes.h"
#include "semantic_graph.h"
#include "execution_helpers.h"
#include "conflict_validation.h"
#include "invalidation_propagation.h"
#include "private_write_set.h"
#include "repair_internal.h"
#include "repair_read_frame.h"
#include "graph_generations.h"
#include "frozen_graph_runtime.h"

PG_MODULE_MAGIC;
PG_FUNCTION_INFO_V1(branchlab_g0_call);

bool bl_reuse_history_plans = false;
bool bl_reuse_graph_plans = false;
static bool reuse_catalog_plan = false;
static bool compact_initial_recording = false;
static bool batch_initial_reads = false;

void
_PG_init(void)
{
    DefineCustomBoolVariable("branchlab_g0.batch_initial_reads",
        "Materialize eligible staged READ cells in batches.",
        NULL, &batch_initial_reads, false, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("branchlab_g0.compact_initial_recording",
        "Combine staged branch history checks and SQL node updates.",
        NULL, &compact_initial_recording, false, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("branchlab_g0.reuse_graph_plans",
        "Reuse session ownership and staged target validation plans.",
        NULL, &bl_reuse_graph_plans, false, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("branchlab_g0.reuse_history_plans",
        "Reuse fixed staged history validation plans, never their results.",
        NULL, &bl_reuse_history_plans, false, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("branchlab_g0.reuse_catalog_plan",
        "Reuse the parameterized relation validation plan, never its results.",
        NULL, &reuse_catalog_plan, false, PGC_USERSET, 0, NULL, NULL, NULL);
}

#include "graph_materialization.h"

static void
run(const char *sql, Jsonb *p)
{
    Oid types[1] = {JSONBOID};
    Datum values[1] = {JsonbPGetDatum(p)};
    int rc = SPI_execute_with_args(sql, 1, types, values, NULL, false, 0);
    if (rc < 0)
        elog(ERROR, "BranchLab SPI failure: %d", rc);
}

/* Source SQL always runs with the login's privileges, even though graph
 * storage is protected behind a SECURITY DEFINER API. Restore on errors too. */
void
bl_g0_run_source(const char *sql, Jsonb *p,bool read_only)
{
    Oid saved;
    int security;
    GetUserIdAndSecContext(&saved, &security);
    PG_TRY();
    {
        Oid type=JSONBOID;
        Datum value=JsonbPGetDatum(p);
        SetUserIdAndSecContext(GetSessionUserId(), security | SECURITY_LOCAL_USERID_CHANGE);
        if (SPI_execute_with_args(sql,1,&type,&value,NULL,read_only,0)<0)
            elog(ERROR,"BranchLab source SPI failure");
    }
    PG_FINALLY();
    {
        SetUserIdAndSecContext(saved, security);
    }
    PG_END_TRY();
}

static void
run_source(const char *sql,Jsonb *p)
{
    bl_g0_run_source(sql,p,false);
}

static char *
cell(uint64 row, int col)
{
    char *v = SPI_getvalue(SPI_tuptable->vals[row], SPI_tuptable->tupdesc, col);
    return v ? pstrdup(v) : NULL;
}

static char *
scalar(const char *sql, Jsonb *p)
{
    char *value;
    run(sql, p);
    if (SPI_processed != 1)
        elog(ERROR, "BranchLab expected one record");
    value = cell(0, 1);
    if (!value)
        elog(ERROR, "required value evaluated to NULL");
    return value;
}

static char *
field(Jsonb *p, const char *key, bool required)
{
    JsonbValue k;
    JsonbValue *v;
    k.type = jbvString;
    k.val.string.val = (char *) key;
    k.val.string.len = strlen(key);
    v = findJsonbValueFromContainer(&p->root, JB_FOBJECT, &k);
    if (!v || v->type == jbvNull)
    {
        if (required)
            ereport(ERROR, (errmsg("missing field: %s", key)));
        return NULL;
    }
    if (v->type != jbvString || v->val.string.len == 0)
        ereport(ERROR, (errmsg("%s must be a nonempty string", key)));
    return pnstrdup(v->val.string.val, v->val.string.len);
}

/* One backend-local slot per fixed SQL statement and parameter type.
 * Never retain values, results, permissions or snapshots between calls. */
void
bl_run_graph_plan(SPIPlanPtr *slot,const char *sql,Oid type,Datum value,bool latest)
{
    int rc;
    if (!*slot)
    {
        SPIPlanPtr plan=SPI_prepare_cursor(sql,1,&type,CURSOR_OPT_GENERIC_PLAN);
        if (!plan || SPI_keepplan(plan)!=0)
            elog(ERROR,"could not prepare graph validation");
        *slot=plan;
    }
    rc=latest ? SPI_execute_snapshot(*slot,&value,NULL,GetLatestSnapshot(),InvalidSnapshot,true,false,0)
              : SPI_execute_plan(*slot,&value,NULL,false,0);
    if (rc<0)
        elog(ERROR,"graph validation query failed");
}

static void
check_graph(Jsonb *p, bool mutable)
{
    static SPIPlanPtr plans[2];
    char *sealed;
    const char *sql = psprintf("SELECT sealed FROM branchlab_g0.graphs WHERE id=$1->>'graph' "
        "AND owner=session_user AND backend=pg_backend_pid() "
        "AND backend_start=(SELECT backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()) "
        "AND (%s OR pg_current_xact_id()::text::numeric-start_xid::text::numeric < 1000000000) "
        "FOR UPDATE", mutable ? "false" : "true");
    field(p, "graph", true);
    if (bl_reuse_graph_plans)
        bl_run_graph_plan(&plans[mutable],sql,JSONBOID,JsonbPGetDatum(p),false);
    else
        run(sql,p);
    if (SPI_processed != 1)
        elog(ERROR, "graph missing or belongs to another session");
    sealed = cell(0, 1);
    if (mutable && strcmp(sealed, "t") == 0)
        elog(ERROR, "G0 is sealed");
}

static char *
node_json(Jsonb *p)
{
    run("SELECT jsonb_build_object('id',id,'kind',kind,'event',event,'record',body) "
        "FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND id=($1->>'node')::bigint", p);
    if (SPI_processed != 1)
        elog(ERROR, "node does not belong to graph");
    return cell(0, 1);
}

/* A delivery ID identifies the complete request, not SQL text. */
static char *
existing_event(Jsonb *p, const char *op)
{
    char *event = field(p, "event", true);
    char *same;
    (void) event;
    run(psprintf("SELECT id, request = to_jsonb(encode(sha256(convert_to(jsonb_build_object('operation',%s,'payload',$1)::text,'UTF8')),'hex')) "
                 "FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND event=$1->>'event'",
                 quote_literal_cstr(op)), p);
    if (!SPI_processed)
        return NULL;
    same = cell(0, 2);
    if (strcmp(same, "t") != 0)
        elog(ERROR, "event ID reused with a different request");
    return cell(0, 1);
}

static char *
new_execution(Jsonb *p, const char *op, const char *kind, const char *body)
{
    return scalar(psprintf(
        "INSERT INTO branchlab_g0.nodes(graph,kind,event,request,body) "
        "VALUES($1->>'graph',%s,$1->>'event',to_jsonb(encode(sha256(convert_to(jsonb_build_object('operation',%s,'payload',$1)::text,'UTF8')),'hex')),%s::jsonb) RETURNING id",
        quote_literal_cstr(kind), quote_literal_cstr(op), quote_literal_cstr(body)), p);
}

static char *
dataset(Jsonb *p, const char *node)
{
    return scalar(psprintf(
        "SELECT jsonb_build_object('data_nodes',coalesce(jsonb_agg(src ORDER BY src),'[]'::jsonb),"
        "'logical_reads',jsonb_build_array(%s::bigint)) FROM branchlab_g0.edges "
        "WHERE graph=$1->>'graph' AND dst=%s AND type='READ'", node, node), p);
}

static char *
edge(Jsonb *p, const char *src, const char *dst, const char *type, const char *set)
{
    /* Composite FKs additionally guarantee graph membership for both ends. */
    return scalar(psprintf(
        "INSERT INTO branchlab_g0.edges(graph,src,dst,type,data_set) "
        "VALUES($1->>'graph',%s::bigint,%s::bigint,%s,%s::jsonb) "
        "ON CONFLICT(graph,src,dst,type) DO UPDATE SET data_set=branchlab_g0.edges.data_set "
        "RETURNING id", src, dst, quote_literal_cstr(type),
        quote_literal_cstr(set ? set : "{\"data_nodes\":[],\"logical_reads\":[]}")), p);
}

static void
relation_catalog(const char *sql,Jsonb *p,bool latest)
{
    if (!latest) run(sql,p);
    else
    {
        Oid type=JSONBOID;
        Datum value=JsonbPGetDatum(p);
        SPIPlanPtr plan=SPI_prepare(sql,1,&type);
        if (!plan || SPI_execute_snapshot(plan,&value,NULL,GetLatestSnapshot(),InvalidSnapshot,true,false,0)<0)
            elog(ERROR,"current relation catalog validation failed");
        SPI_freeplan(plan);
    }
}

void
bl_g0_run_current_catalog(const char *sql,Jsonb *p)
{
    relation_catalog(sql,p,true);
}

/* Only this constant, parameterized catalog query is cacheable. PostgreSQL
 * manages invalidation of the retained plan. Keep the original snapshot
 * selection, including fresh catalog checks inside RR replay. */
static void
validate_catalog(Jsonb *p, bool latest)
{
    static SPIPlanPtr plan = NULL;
    static const char sql[] =
        "SELECT c.oid, format('%I.%I',n.nspname,c.relname),"
        " c.relkind='r' AND NOT c.relispartition AND NOT c.relhassubclass "
        " AND NOT c.relrowsecurity AND NOT c.relhasrules "
        " AND n.nspname NOT IN ('pg_catalog','information_schema','branchlab_g0') "
        " AND n.nspname !~ '^pg_' "
        " AND NOT EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid=c.oid AND NOT tgisinternal) "
        " AND NOT EXISTS(SELECT 1 FROM pg_constraint WHERE conrelid=c.oid AND contype='f') "
        " AND NOT EXISTS(SELECT 1 FROM pg_attribute a JOIN pg_type t ON t.oid=a.atttypid "
        " WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped "
        " AND (t.typnamespace<>'pg_catalog'::regnamespace OR t.typtype<>'b')) "
        " AND NOT EXISTS(SELECT 1 FROM pg_index i CROSS JOIN LATERAL unnest(i.indclass) op(oid) "
        " JOIN pg_opclass o ON o.oid=op.oid WHERE i.indrelid=c.oid "
        " AND o.opcnamespace<>'pg_catalog'::regnamespace) "
        " AND has_table_privilege(session_user,c.oid,'SELECT'),"
        " (SELECT array_agg(a.attname::text ORDER BY k.ord) FROM pg_index i "
        " CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(num,ord) "
        " JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.num "
        " WHERE i.indrelid=c.oid AND i.indisprimary AND i.indisvalid AND i.indimmediate "
        " AND k.ord<=i.indnkeyatts),"
        " (SELECT jsonb_agg(jsonb_build_array(attnum,attname,atttypid,atttypmod,"
        " attnotnull,attgenerated,attidentity) ORDER BY attnum) FROM pg_attribute "
        " WHERE attrelid=c.oid AND attnum>0 AND NOT attisdropped) "
        " FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        " WHERE c.oid=($1->>'relation')::regclass";
    Datum value = JsonbPGetDatum(p);
    int rc;

    if (!reuse_catalog_plan)
    {
        relation_catalog(sql,p,latest);
        return;
    }
    if (!plan)
    {
        Oid type = JSONBOID;
        SPIPlanPtr prepared = SPI_prepare_cursor(sql,1,&type,CURSOR_OPT_GENERIC_PLAN);

        if (!prepared || SPI_keepplan(prepared)!=0)
            elog(ERROR,"could not prepare relation validation");
        plan = prepared;
    }
    rc = latest ? SPI_execute_snapshot(plan,&value,NULL,GetLatestSnapshot(),InvalidSnapshot,true,false,0)
                : SPI_execute_plan(plan,&value,NULL,false,0);
    if (rc<0)
        elog(ERROR,"relation validation failed");
}

/* Reject features whose hidden reads/writes this first adapter cannot trace. */
static char *
validate_relation(Jsonb *p, bool registering, bool writing, char **pk, char **oid,bool current_catalog)
{
    char *name;
    char *valid;
    char *signature;
    char *stored;
    name = scalar("SELECT format('%I.%I',n.nspname,c.relname) FROM pg_class c "
                  "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.oid=($1->>'relation')::regclass", p);
    run_source(psprintf("LOCK TABLE ONLY %s IN ACCESS SHARE MODE", name), p);
    validate_catalog(p,current_catalog);
    if (SPI_processed != 1)
        elog(ERROR, "relation missing");
    *oid = cell(0, 1);
    name = cell(0, 2);
    valid = cell(0, 3);
    *pk = cell(0, 4);
    signature = cell(0, 5);
    if (strcmp(valid, "t") || !*pk)
        elog(ERROR, "unsupported relation: require plain table, immediate primary key, built-in base types/opclasses, SELECT privilege, no RLS, rules, inheritance, user triggers or foreign keys");
    if (current_catalog)
    {
        relation_catalog(psprintf("SELECT NOT EXISTS(SELECT 1 FROM pg_attribute a LEFT JOIN pg_collation c ON c.oid=a.attcollation "
            "WHERE a.attrelid=%s::oid AND a.attname=ANY(%s::text[]) AND (a.atttypid NOT IN (20,21,23,1700,16,25,1043) "
            "OR (a.attcollation<>0 AND NOT c.collisdeterministic)))",*oid,quote_literal_cstr(*pk)),p,true);
        if (SPI_processed!=1 || strcmp(cell(0,1),"t")) elog(ERROR,"unsupported primary-key type or nondeterministic collation");
    }
    /* The lock acquired before catalog validation excludes concurrent DDL. */
    if (!registering)
    {
        run(psprintf("SELECT signature=%s::jsonb AND pk=%s::text[] FROM branchlab_g0.relations "
                     "WHERE graph=$1->>'graph' AND relid=%s::oid",
                     quote_literal_cstr(signature), quote_literal_cstr(*pk), *oid), p);
        if (SPI_processed != 1)
            elog(ERROR, "relation is not registered in this graph");
        stored = cell(0, 1);
        if (strcmp(stored, "t"))
            elog(ERROR, "registered schema changed; start a new graph");
    }
    if (writing)
    {
        valid = scalar(psprintf(
            "SELECT has_table_privilege(session_user,%s::oid,'INSERT') "
            "AND NOT EXISTS(SELECT 1 FROM pg_attrdef WHERE adrelid=%s::oid) "
            "AND NOT EXISTS(SELECT 1 FROM pg_attribute WHERE attrelid=%s::oid "
            "AND (attgenerated<>'' OR attidentity<>'')) "
            "AND NOT EXISTS(SELECT 1 FROM pg_constraint WHERE confrelid=%s::oid AND contype='f') "
            "AND NOT EXISTS(SELECT 1 FROM pg_constraint WHERE conrelid=%s::oid AND contype='c') "
            "AND NOT EXISTS(SELECT 1 FROM pg_index WHERE indrelid=%s::oid AND (indexprs IS NOT NULL OR indpred IS NOT NULL))",
            *oid, *oid, *oid, *oid, *oid, *oid), p);
        if (strcmp(valid, "t"))
            elog(ERROR, "insert requires INSERT privilege and no defaults, generated columns, foreign keys, CHECK constraints or expression/partial indexes");
    }
    if (registering)
        run(psprintf("INSERT INTO branchlab_g0.relations(graph,relid,pk,signature) VALUES($1->>'graph',%s::oid,%s::text[],%s::jsonb) "
                     "ON CONFLICT DO NOTHING", *oid, quote_literal_cstr(*pk), quote_literal_cstr(signature)), p);
    return name;
}

char *
bl_g0_validate_relation(Jsonb *p,bool registering,bool writing,char **pk,char **oid)
{
    return validate_relation(p,registering,writing,pk,oid,false);
}

char *
bl_g0_validate_current_relation(Jsonb *p,char **pk,char **oid)
{
    /* Catalog freshness is separate from the unchanged RR business snapshot. */
    return validate_relation(p,false,false,pk,oid,true);
}

static CapturedRow *
copy_rows(uint64 *n, char **snapshot)
{
    uint64 i;
    CapturedRow *rows;
    *n = SPI_processed;
    if (*n)
    {
        *snapshot = cell(0,5);
        /* The range scan returns one sentinel for an empty relation so the
         * actual source-statement snapshot is still captured atomically. */
        if (!cell(0,1))
            *n = 0;
    }
    if (*n > 10000)
        elog(ERROR, "controlled adapter supports at most 10000 visible rows; no graph recorded");
    rows = palloc0(sizeof(CapturedRow) * Max(*n, 1));
    for (i = 0; i < *n; i++)
    {
        rows[i].value = cell(i, 1);
        rows[i].version = cell(i, 2);
        rows[i].matches = strcmp(cell(i, 3), "t") == 0;
        rows[i].key = cell(i, 4);
    }
    return rows;
}

static void
capture_row(Jsonb *p, const char *sqlnode, const char *oid,
            CapturedRow *r, bool write, BlMaterializationStats *metrics)
{
    char *data_ids;
    /* Real row identity = relation OID + explicit PK; version = xmin:ctid.
     * Every column references that same genuine row-level version. */
    bl_materialization_query(psprintf(
        "INSERT INTO branchlab_g0.nodes(graph,kind,body) "
        "SELECT $1->>'graph','Data',jsonb_build_object('table_id',%s::bigint,'row_id',%s::jsonb,"
        "'column_id',key,'version_ref',%s,'version_granularity','row','value_ref',value,'producer',%s) %s "
        "FROM jsonb_each(%s::jsonb) ORDER BY key "
        "ON CONFLICT DO NOTHING", oid, quote_literal_cstr(r->key),
        quote_literal_cstr(r->version), write ? sqlnode : r->producer ? r->producer : "NULL::bigint",
        r->intent ? psprintf("|| jsonb_build_object('version_source','private_intent','intent_id',%s)",quote_literal_cstr(r->intent)) : "",
        quote_literal_cstr(r->value)), p,metrics,BL_MAT_NODE);
    /* Each READ still gets an edge in DataNode ID order. Preserve the
     * existing statement boundaries of staged WRITE edges. */
    if (write)
    {
        uint64 count,i;
        char **ids;

        run(psprintf("SELECT id FROM branchlab_g0.nodes WHERE graph=$1->>'graph' "
                     "AND kind='Data' AND body->>'table_id'=%s AND body->'row_id'=%s::jsonb "
                     "AND body->>'version_ref'=%s ORDER BY id",quote_literal_cstr(oid),
                     quote_literal_cstr(r->key),quote_literal_cstr(r->version)),p);
        count=SPI_processed;
        ids=palloc(sizeof(char *)*Max(count,1));
        for (i=0;i<count;i++)
            ids[i]=cell(i,1);
        for (i=0;i<count;i++)
            edge(p,sqlnode,ids[i],"WRITE",NULL);
        return;
    }
    bl_materialization_query(psprintf("INSERT INTO branchlab_g0.edges(graph,src,dst,type) "
                 "SELECT $1->>'graph',id,%s,'READ' FROM branchlab_g0.nodes WHERE graph=$1->>'graph' "
                 "AND kind='Data' AND body->>'table_id'=%s AND body->'row_id'=%s::jsonb "
                 "AND body->>'version_ref'=%s ORDER BY id "
                 "ON CONFLICT(graph,src,dst,type) DO UPDATE SET data_set=branchlab_g0.edges.data_set",
                 sqlnode,quote_literal_cstr(oid),
                 quote_literal_cstr(r->key), quote_literal_cstr(r->version)), p,metrics,BL_MAT_READ);
    if (metrics) metrics->inserts[BL_MAT_READ]+=SPI_processed;
    if (!write)
    {
        {
        TimestampTz started=GetCurrentTimestamp();
        data_ids = scalar(psprintf(
            "SELECT coalesce(jsonb_agg(DISTINCT body->'producer'),'[]'::jsonb) "
            "FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND kind='Data' "
            "AND body->>'table_id'=%s AND body->'row_id'=%s::jsonb "
            "AND body->>'version_ref'=%s AND body->>'producer' IS NOT NULL",
            quote_literal_cstr(oid), quote_literal_cstr(r->key), quote_literal_cstr(r->version)), p);
        if (metrics) { metrics->calls[BL_MAT_RESOLVE]++; metrics->ms[BL_MAT_RESOLVE]+=(GetCurrentTimestamp()-started)/1000.0; }
        }
        bl_materialization_query(psprintf("INSERT INTO branchlab_g0.edges(graph,src,dst,type) "
                     "SELECT $1->>'graph',value::bigint,%s,'READ_OWN_WRITE' "
                     "FROM jsonb_array_elements_text(%s::jsonb) ON CONFLICT DO NOTHING",
                     sqlnode, quote_literal_cstr(data_ids)), p,metrics,BL_MAT_RAW);
    }
}

static void
link_inputs(Jsonb *p, const char *node, bool llm)
{
    char **ids, **kinds;
    uint64 i, count;
    const char *lists[2] = {"inputs", "controls"};
    int list;
    for (list = 0; list < 2; list++)
    {
        char *ok = scalar(psprintf("SELECT jsonb_typeof(coalesce($1->%s,'[]'::jsonb))='array'",
                                   quote_literal_cstr(lists[list])), p);
        if (strcmp(ok, "t"))
            elog(ERROR, "inputs and controls must be arrays of execution node IDs");
        run(psprintf(
            "SELECT r.value,n.kind FROM jsonb_array_elements_text(coalesce($1->%s,'[]'::jsonb)) r "
            "LEFT JOIN branchlab_g0.nodes n ON n.graph=$1->>'graph' AND n.id=r.value::bigint",
            quote_literal_cstr(lists[list])), p);
        count = SPI_processed;
        ids = palloc(sizeof(char *) * Max(count, 1));
        kinds = palloc(sizeof(char *) * Max(count, 1));
        for (i = 0; i < count; i++)
        {
            ids[i] = cell(i, 1);
            kinds[i] = cell(i, 2);
        }
        for (i = 0; i < count; i++)
        {
            char *set = NULL;
            const char *type;
            if (!kinds[i] || (!strcmp(kinds[i], "Data")) || !strcmp(ids[i], node))
                elog(ERROR, "input must reference an earlier SQL/LLM node in this graph");
            if (list == 1 && strcmp(kinds[i], "LLM"))
                elog(ERROR, "control source must be an LLM node");
            if (!llm && list == 0 && strcmp(kinds[i], "LLM"))
                elog(ERROR, "SQL parameters may reference LLM outputs only");
            type = list == 1 ? "CONTROL" : !strcmp(kinds[i], "SQL") ? "DATA_FLOW" : "OUTPUT";
            if (!strcmp(type, "DATA_FLOW"))
                set = dataset(p, ids[i]);
            edge(p, ids[i], node, type, set);
        }
    }
}

static char *
resolve_bindings(Jsonb *p, bool insert)
{
    char *out;
    char *target = insert ? "values" : "filter";
    char *ok = scalar("SELECT jsonb_typeof(coalesce($1->'bindings','[]'::jsonb))='array'", p);
    if (strcmp(ok,"t"))
        elog(ERROR,"bindings must be an array");
    ok = scalar(
        "SELECT NOT EXISTS(SELECT 1 FROM jsonb_array_elements(coalesce($1->'bindings','[]'::jsonb)) b "
        "LEFT JOIN branchlab_g0.nodes n ON n.graph=$1->>'graph' AND n.id=(b->>'node')::bigint "
        "WHERE n.kind IS DISTINCT FROM 'LLM' OR jsonb_typeof(b->'column') IS DISTINCT FROM 'string' "
        "OR jsonb_typeof(b->'key') IS DISTINCT FROM 'string' OR NOT (n.body->'output_ref' ? (b->>'key'))) "
        "AND (SELECT count(*)=count(DISTINCT b->>'column') "
        "FROM jsonb_array_elements(coalesce($1->'bindings','[]'::jsonb)) b)", p);
    if (strcmp(ok,"t"))
        elog(ERROR,"invalid binding: require unique column and an existing LLM output field in this graph");
    out = scalar(psprintf(
        "SELECT $1 || jsonb_build_object(%s,coalesce($1->%s,'{}'::jsonb) || "
        "coalesce(jsonb_object_agg(b->>'column',n.body->'output_ref'->(b->>'key')),'{}'::jsonb),"
        "'inputs',coalesce(jsonb_agg(DISTINCT n.id) FILTER(WHERE n.id IS NOT NULL),'[]'::jsonb)) "
        "FROM jsonb_array_elements(coalesce($1->'bindings','[]'::jsonb)) b "
        "JOIN branchlab_g0.nodes n ON n.graph=$1->>'graph' AND n.id=(b->>'node')::bigint",
        quote_literal_cstr(target), quote_literal_cstr(target)), p);
    /* Inputs are derived from values actually bound, never just asserted. */
    if (strcmp(scalar(psprintf(
        "SELECT NOT ($1 ? 'inputs') OR $1->'inputs'=(%s::jsonb)->'inputs'",
        quote_literal_cstr(out)),p),"t"))
        elog(ERROR,"SQL inputs must match the LLM outputs used by bindings");
    return out;
}

char *
bl_g0_match_expression(const char *row,const char *filter,const char *predicates)
{
    /* G0's exact JSONB containment, numeric-type guard and comparison semantics. */
    return psprintf("(%s @> coalesce(%s,'{}'::jsonb) AND "
        "(SELECT coalesce(bool_and(coalesce(CASE range_item.value->>'op' "
        "WHEN 'eq' THEN (%s->(range_item.value->>'column')) = range_item.value->'value' "
        "WHEN 'le' THEN (%s->(range_item.value->>'column')) <= range_item.value->'value' "
        "WHEN 'lt' THEN (%s->(range_item.value->>'column')) < range_item.value->'value' "
        "WHEN 'ge' THEN (%s->(range_item.value->>'column')) >= range_item.value->'value' "
        "WHEN 'gt' THEN (%s->(range_item.value->>'column')) > range_item.value->'value' END,false) "
        "AND jsonb_typeof(%s->(range_item.value->>'column'))='number'),true) "
        "FROM jsonb_array_elements(coalesce(%s,'[]'::jsonb)) range_item(value)))",
        row,filter,row,row,row,row,row,row,predicates);
}

static JsonbValue *
row_field(Jsonb *j,const char *name)
{
    JsonbValue k,*v;
    k.type=jbvString; k.val.string.val=(char *)name; k.val.string.len=strlen(name);
    v=findJsonbValueFromContainer(&j->root,JB_FOBJECT,&k);
    if (!v) elog(ERROR,"missing staged row frame field");
    return v;
}

static char *
row_json(Jsonb *j,const char *name)
{
    return JsonbToCString(NULL,&JsonbValueToJsonb(row_field(j,name))->root,0);
}

static char *
external_rows(CapturedRow *rows,uint64 n)
{
    StringInfoData out;
    uint64 i;
    initStringInfo(&out); appendStringInfoChar(&out,'[');
    for (i=0;i<n;i++)
    {
        appendStringInfo(&out,"%s{\"value\":%s,\"key\":%s,\"version\":\"%s\"}",i ? "," : "",rows[i].value,rows[i].key,rows[i].version);
        if (out.len>64*1024*1024) elog(ERROR,"staged external frame exceeds 64 MiB");
    }
    appendStringInfoChar(&out,']'); return out.data;
}

static CapturedRow *
overlay_rows(Jsonb *overlay,uint64 *n)
{
    Jsonb *a=JsonbValueToJsonb(row_field(overlay,"rows"));
    CapturedRow *rows;
    uint64 i;
    *n=JB_ROOT_COUNT(a); rows=palloc0(sizeof(CapturedRow)*Max(*n,1));
    for (i=0;i<*n;i++)
    {
        Jsonb *r=JsonbValueToJsonb(getIthJsonbValueFromContainer(&a->root,i));
        rows[i].value=row_json(r,"value"); rows[i].key=row_json(r,"key");
        rows[i].version=field(r,"version",true); rows[i].intent=field(r,"intent_id",false);
        rows[i].matches=row_field(r,"matches")->val.boolean;
        if (row_field(r,"producer")->type!=jbvNull)
            rows[i].producer=psprintf(INT64_FORMAT,pg_strtoint64(row_json(r,"producer")));
    }
    return rows;
}

char *
bl_point_predicate(Jsonb *p, const char *oid, bool where)
{
    char *condition = bl_repair_one(psprintf(
        "SELECT CASE WHEN to_jsonb(r)->>'point_key' IS NULL THEN '' ELSE "
        "format('t.%%I = %%L::integer',pk[1],to_jsonb(r)->>'point_key') END "
        "FROM branchlab_g0.relations r WHERE graph=$1->>'graph' AND relid=%s::oid "
        "UNION ALL SELECT '' WHERE NOT EXISTS(SELECT 1 FROM branchlab_g0.relations "
        "WHERE graph=$1->>'graph' AND relid=%s::oid)",oid,oid),p);

    return *condition ? psprintf("%s%s",where ? " WHERE " : " AND ",condition) : "";
}

static char *
execute_sql(Jsonb *p, bool insert,bool stage,Jsonb *attempt,bool history_checked)
{
    Jsonb *original = p;
    BlMaterializationStats metrics={0};
    bool frame=attempt && !strcmp(bl_repair_one("SELECT coalesce(($1->>'frame_replay')::bool,false)",attempt),"t");
    char *prior;
    char *name, *pk, *oid, *sql, *node, *body, *result;
    char *snapshot = NULL;
    char *write_snapshot = NULL;
    CapturedRow *rows;
    bool staged=bl_pws_is_staged(p);
    bool replayable=staged && bl_repair_available(p);
    char *normalized=NULL,*visible_refs=NULL,*visible_rows=NULL,*intent_id=NULL;
    char *reused_result=NULL,*point_where="";
    uint64 n, i;
    StringInfoData outputs;
    if (insert && staged!=stage) elog(ERROR,"execution mode mismatch: staged graphs require stage_insert; legacy graphs require insert");
    if (staged) bl_pws_keys(p,insert ? ",graph,event,relation,values,bindings,inputs,controls,ordering_controls,append_only," : ",graph,event,relation,filter,predicates,bindings,inputs,controls,ordering_controls,set_guard,");
    if (staged && strcmp(scalar("SELECT NOT($1 ? 'ordering_controls') OR jsonb_typeof($1->'ordering_controls')='boolean'",p),"t"))
        elog(ERROR,"ordering_controls must be boolean");
    p = DatumGetJsonbP(DirectFunctionCall1(jsonb_in,CStringGetDatum(resolve_bindings(p,insert))));
    prior = existing_event(p, stage ? "stage_insert" : insert ? "insert" : "read");
    if (prior)
    {
        if (replayable && strcmp(scalar(psprintf("SELECT NOT(body ? 'original_request') OR body->'original_request'=$1 "
            "FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND id=%s",prior),original),"t"))
            elog(ERROR,"event ID reused with a different request template");
        if (stage) return scalar(psprintf("SELECT jsonb_build_object('node',producer_sql_id,'intent_id',intent_id,'staged',true,'duplicate',true) "
            "FROM branchlab_g0.private_write_set WHERE graph=$1->>'graph' AND producer_sql_id=%s",prior),p);
        return psprintf("{\"node\":%s,\"duplicate\":true}", prior);
    }
    if (staged && !history_checked) bl_pws_validate_history(p);
    field(p, "relation", true);
    name = staged ? bl_g0_validate_current_relation(p,&pk,&oid) : bl_g0_validate_relation(p, false, insert, &pk, &oid);
    if (staged && (stage || bl_pws_has_table(p,(Oid)pg_strtoint64(oid)))) bl_pws_validate_target(oid);
    if (stage) normalized=bl_pws_normalize(p,name,oid);
    if (staged)
    {
        point_where=bl_point_predicate(p,oid,true);
        if (*point_where)
        {
            Jsonb *bound = normalized ? bl_repair_merge(p,psprintf("{\"values\":%s}",normalized)) : p;

            bl_repair_require(psprintf(
                "SELECT (($1->'%s'->pk[1])=to_jsonb(r)->'point_key') IS TRUE "
                "FROM branchlab_g0.relations r WHERE graph=$1->>'graph' AND relid=%s::oid",
                stage ? "values" : "filter",oid),bound,"operation requires the registered complete point key");
        }
    }
    if (!insert && strcmp(scalar("SELECT jsonb_typeof(coalesce($1->'filter','{}'::jsonb))='object'", p), "t"))
        elog(ERROR, "filter must be a JSON object (equality containment only)");
    if (!insert && strcmp(scalar(psprintf(
        "SELECT NOT EXISTS(SELECT 1 FROM jsonb_object_keys(coalesce($1->'filter','{}'::jsonb)) k "
        "WHERE NOT EXISTS(SELECT 1 FROM pg_attribute WHERE attrelid=%s::oid AND attnum>0 "
        "AND NOT attisdropped AND attname=k))", oid), p), "t"))
        elog(ERROR, "unknown filter column");
    if (!insert && strcmp(scalar("SELECT jsonb_typeof(coalesce($1->'predicates','[]'::jsonb))='array'",p),"t"))
        elog(ERROR,"predicates must be an array");
    if (!insert && strcmp(scalar(psprintf(
        "SELECT NOT EXISTS(SELECT 1 FROM jsonb_array_elements(coalesce($1->'predicates','[]'::jsonb)) b "
        "WHERE (b->>'op') IS NULL OR (b->>'op') NOT IN ('eq','lt','le','gt','ge') "
        "OR jsonb_typeof(b->'value') IS DISTINCT FROM 'number' "
        "OR NOT EXISTS(SELECT 1 FROM pg_attribute WHERE attrelid=%s::oid AND attnum>0 "
        "AND NOT attisdropped AND attname=b->>'column' AND atttypid IN (20,21,23,700,701,1700)))",oid),p),"t"))
        elog(ERROR,"range predicates require known numeric columns, numeric constants and eq/lt/le/gt/ge");
    sql = psprintf(
        "SELECT to_jsonb(t.*),pg_relation_filenode(t.tableoid)::text || ':' || t.xmin::text || ':' || t.ctid::text,%s,"
        "(SELECT jsonb_object_agg(key_item.value,to_jsonb(t.*)->key_item.value) FROM unnest(%s::text[]) key_item(value)) "
        "FROM ONLY %s t%s ORDER BY %s",
        insert ? "true" : bl_g0_match_expression("to_jsonb(t.*)","$1->'filter'","$1->'predicates'"),
        quote_literal_cstr(pk), name, point_where,
        scalar(psprintf("SELECT string_agg(format('%%I',k),',') FROM unnest(%s::text[]) k",
                        quote_literal_cstr(pk)), p));
    sql = psprintf("SELECT scanned.*,pg_current_snapshot()::text FROM (%s) "
                   "AS scanned(value,version,matches,key) RIGHT JOIN (SELECT 1) anchor ON true "
                   "ORDER BY scanned.key",sql);
    body = scalar(psprintf(
        "SELECT jsonb_build_object('statement',%s,'parameters',$1,"
        "'logical_dependencies',jsonb_build_array(jsonb_build_object('kind','visible_relation_range',"
        "'table_id',%s::bigint,'filter',coalesce($1->'filter','{}'::jsonb),"
        "'predicates',coalesce($1->'predicates','[]'::jsonb),'empty_results_retained',true)),"
        "'coverage','explicit full visible-row scan, not executor physical access set',"
        "'physical_xid',pg_current_xact_id()::text)",
        quote_literal_cstr(sql), oid), p);
    if (*point_where)
        body = scalar(psprintf("SELECT %s::jsonb || jsonb_build_object('point_key',to_jsonb(r)->'point_key') "
            "FROM branchlab_g0.relations r WHERE graph=$1->>'graph' AND relid=%s::oid",
            quote_literal_cstr(body),oid),p);
    if (insert)
        body = scalar(psprintf(
            "SELECT %s::jsonb || jsonb_build_object('logical_dependencies',"
            "(%s::jsonb->'logical_dependencies') || jsonb_build_array(jsonb_build_object("
            "'kind','insert_constraint_existence','table_id',%s::bigint,"
            "'coverage','logical relation scope; executor index probes are not enumerated')))",
            quote_literal_cstr(body),quote_literal_cstr(body),oid),p);
    node = new_execution(p, stage ? "stage_insert" : insert ? "insert" : "read", "SQL", body);
    link_inputs(p, node, false);
    if (frame)
    {
        Jsonb *slice=bl_repair_frame_load(attempt,oid);
        char *external=row_json(slice,"external");
        Jsonb *overlay;

        snapshot=field(slice,"snapshot",true);
        if (!insert)
            reused_result=bl_repair_frame_exact(attempt,p,slice,oid);
        overlay=bl_repair_parse(bl_pws_overlay(p,oid,external,insert || reused_result!=NULL));
        visible_refs=row_json(overlay,"visible_intent_refs"); visible_rows=row_json(overlay,"rows");
        rows=overlay_rows(overlay,&n);
#ifdef BRANCHLAB_COMPARE_REPAIR_FRAME
        {
            uint64 reference_count;
            char *reference_snapshot;
            CapturedRow *reference;
            const char *reference_overlay;
            Jsonb *reference_json,*comparison;

            bl_g0_run_source(sql,p,true);
            reference=copy_rows(&reference_count,&reference_snapshot);
            reference_overlay=bl_pws_overlay(p,oid,external_rows(reference,reference_count),insert);
            reference_json=bl_repair_parse(reference_overlay);
            if (strcmp(snapshot,reference_snapshot) ||
                strcmp(visible_refs,row_json(reference_json,"visible_intent_refs")))
                elog(ERROR,"repair frame snapshot or private prefix differs from full replay");
            comparison=bl_repair_parse(psprintf("{\"candidate\":%s,\"reference\":%s,\"result\":%s}",
                visible_rows,row_json(reference_json,"rows"),reused_result ? reused_result : "null"));
            bl_repair_require(
                "SELECT (SELECT coalesce(jsonb_agg(x - 'matches' ORDER BY ord),'[]')::text COLLATE \"C\" "
                "FROM jsonb_array_elements($1->'candidate') WITH ORDINALITY a(x,ord)) = "
                "(SELECT coalesce(jsonb_agg(x - 'matches' ORDER BY ord),'[]')::text COLLATE \"C\" "
                "FROM jsonb_array_elements($1->'reference') WITH ORDINALITY a(x,ord)) "
                "AND CASE WHEN $1->'result'='null' THEN ($1->'candidate')::text COLLATE \"C\"=($1->'reference')::text COLLATE \"C\" "
                "ELSE ($1->'result')::text COLLATE \"C\"=(SELECT coalesce(jsonb_agg(x->'value' ORDER BY ord),'[]')::text COLLATE \"C\" "
                "FROM jsonb_array_elements($1->'reference') WITH ORDINALITY a(x,ord) WHERE (x->>'matches')::bool) END",
                comparison,"repair frame rows or result differ from full replay");
        }
#endif
    }
    else
    if (staged)
    {
        Jsonb *overlay;

        run_source(sql, p);
        rows = copy_rows(&n,&snapshot);
        overlay=bl_repair_parse(bl_pws_overlay(p,oid,external_rows(rows,n),insert));
        visible_refs=row_json(overlay,"visible_intent_refs"); visible_rows=row_json(overlay,"rows");
        rows=overlay_rows(overlay,&n);
    }
    else
    {
        run_source(sql,p);
        rows=copy_rows(&n,&snapshot);
    }
    initStringInfo(&outputs);
    appendStringInfoChar(&outputs, '[');
    metrics.mode=attempt ? bl_repair_one("SELECT coalesce($1->>'graph_materialization','row')",attempt):"row";
    if (!attempt && batch_initial_reads && staged && !insert && n>=8)
    {
        /* Leave wide or large individual rows on the normal recording path.
         * The batch writer applies its own independent size bounds. */
        bool eligible=true;
        for (i=0;i<n;i++)
        {
            if (strlen(rows[i].value)>8192 || strlen(rows[i].key)>256 ||
                JB_ROOT_COUNT(bl_repair_parse(rows[i].value))>64)
            {
                eligible=false;
                break;
            }
        }
        if (eligible) metrics.mode="batch";
    }
    metrics.rows=n;
    if (strcmp(metrics.mode,"row"))
        bl_capture_read_batch(p,node,oid,rows,n,attempt,&metrics);
    for (i = 0; i < n; i++)
    {
        TimestampTz started=GetCurrentTimestamp();
        if (!strcmp(metrics.mode,"row"))
        {
        Jsonb *value=bl_repair_parse(rows[i].value);
        metrics.cells+=JB_ROOT_COUNT(value);
        metrics.bytes+=strlen(rows[i].value)+strlen(rows[i].key)+strlen(rows[i].version);
        capture_row(p, node, oid, &rows[i], false,attempt ? &metrics : NULL);
        metrics.total_ms+=(GetCurrentTimestamp()-started)/1000.0;
        }
        if (!reused_result && rows[i].matches)
        {
            if (outputs.len > 1)
                appendStringInfoChar(&outputs, ',');
            appendStringInfoString(&outputs, rows[i].value);
        }
    }
    appendStringInfoChar(&outputs, ']');
    result = reused_result ? reused_result : outputs.data;
    if (stage)
    {
        Jsonb *intent=DatumGetJsonbP(DirectFunctionCall1(jsonb_in,CStringGetDatum(bl_pws_add(p,node,oid,normalized,pk,snapshot,visible_rows))));
        CapturedRow row;
        memset(&row,0,sizeof(row));
        row.value=row_json(intent,"value"); row.key=row_json(intent,"key"); row.version=field(intent,"version",true);
        row.intent=field(intent,"intent_id",true); row.producer=node; row.matches=true; intent_id=row.intent;
        capture_row(p,node,oid,&row,true,NULL); result=psprintf("[%s]",row.value);
    }
    else if (insert)
    {
        char *cols;
        char *select_cols;
        if (strcmp(scalar("SELECT jsonb_typeof($1->'values')='object' AND $1->'values'<>'{}'::jsonb", p), "t"))
            elog(ERROR, "values must be a nonempty JSON object");
        if (strcmp(scalar(psprintf(
            "SELECT NOT EXISTS(SELECT 1 FROM jsonb_object_keys($1->'values') k "
            "WHERE NOT EXISTS(SELECT 1 FROM pg_attribute WHERE attrelid=%s::oid "
            "AND attnum>0 AND NOT attisdropped AND attname=k))", oid), p), "t"))
            elog(ERROR, "unknown insert column");
        cols = scalar("SELECT string_agg(format('%I',k),',' ORDER BY k) FROM jsonb_object_keys($1->'values') k", p);
        select_cols = scalar("SELECT string_agg(format('v.%I',k),',' ORDER BY k) FROM jsonb_object_keys($1->'values') k", p);
        sql = psprintf(
            "INSERT INTO %s AS t (%s) SELECT %s FROM jsonb_populate_record(NULL::%s,$1->'values') v "
            "RETURNING to_jsonb(t.*),pg_relation_filenode(t.tableoid)::text || ':' || t.xmin::text || ':' || t.ctid::text,true,"
            "(SELECT jsonb_object_agg(key_item.value,to_jsonb(t.*)->key_item.value) FROM unnest(%s::text[]) key_item(value)),pg_current_snapshot()::text",
            name, cols, select_cols, name, quote_literal_cstr(pk));
        run_source(sql, p);
        rows = copy_rows(&n,&write_snapshot);
        if (n != 1)
            elog(ERROR, "controlled insert must write exactly one row");
        capture_row(p, node, oid, rows, true,NULL);
        result = psprintf("[%s]", rows[0].value);
    }
    {
        bool combine_updates=compact_initial_recording && staged && !attempt;
        const char *details="";

        if (combine_updates)
        {
            details=psprintf(
                " || jsonb_build_object('execution_mode','staged','visible_intent_refs',%s::jsonb,"
                "'pre_read_keys',(SELECT coalesce(jsonb_agg(x->'key' ORDER BY x->'key'),'[]'::jsonb)"
                " FROM jsonb_array_elements(%s::jsonb) x))",quote_literal_cstr(visible_refs),quote_literal_cstr(visible_rows));

            if (stage)
                details=psprintf("%s || jsonb_build_object('write_mode','staged','intent_id',%s,'staging_snapshot',%s)",
                                details,quote_literal_cstr(intent_id),quote_literal_cstr(snapshot));
            if (replayable)
                details=psprintf("%s || jsonb_build_object('original_request',$1)",details);
        }
        run(psprintf(
            "UPDATE branchlab_g0.nodes SET body=body || jsonb_build_object('statement',%s,"
            "'result_ref',%s::jsonb,'read_dependencies',%s::jsonb,'snapshot',%s,'write_snapshot',%s,"
            "'write_set_ref',(SELECT coalesce(jsonb_agg(dst ORDER BY dst),'[]'::jsonb) "
            "FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND src=%s AND type='WRITE')) "
            "%s WHERE graph=$1->>'graph' AND id=%s", quote_literal_cstr(sql), quote_literal_cstr(result),
            quote_literal_cstr(dataset(p, node)), quote_literal_cstr(snapshot),
            write_snapshot ? quote_literal_cstr(write_snapshot) : "NULL::text",node,details,node),combine_updates ? original : p);
        if (!combine_updates)
        {
            if (staged)
                run(psprintf("UPDATE branchlab_g0.nodes SET body=body || jsonb_build_object('execution_mode','staged','visible_intent_refs',%s::jsonb,"
                    "'pre_read_keys',(SELECT coalesce(jsonb_agg(x->'key' ORDER BY x->'key'),'[]'::jsonb) FROM jsonb_array_elements(%s::jsonb) x)) %s "
                    "WHERE graph=$1->>'graph' AND id=%s",quote_literal_cstr(visible_refs),quote_literal_cstr(visible_rows),
                    stage ? psprintf("|| jsonb_build_object('write_mode','staged','intent_id',%s,'staging_snapshot',%s)",quote_literal_cstr(intent_id),quote_literal_cstr(snapshot)) : "",node),p);
            if (replayable)
                run(psprintf("UPDATE branchlab_g0.nodes SET body=body || jsonb_build_object('original_request',$1) "
                    "WHERE graph=$1->>'graph' AND id=%s",node),original);
        }
    }
    metrics.fresh=metrics.cells-metrics.transferred;
    metrics.hits=metrics.cells-metrics.inserts[BL_MAT_NODE];
    if (attempt)
    {
        char *stats=bl_materialization_stats(&metrics);
        run(psprintf("UPDATE branchlab_g0.nodes SET body=body || jsonb_build_object('graph_materialization_stats',%s::jsonb) WHERE graph=$1->>'graph' AND id=%s",quote_literal_cstr(stats),node),p);
        if (!frame)
            return psprintf("{\"node\":%s,\"sql_evidence\":{\"graph_materialization_stats\":%s}}",node,stats);
    }
    if (frame)
    {
        const char *decision=stage ? "SQL_STAGE_REFRESH" : reused_result ? "SQL_REUSE_EXACT" : "SQL_FRAME_REFRESH";
        const char *origin=stage ? "sql_frame_stage" : reused_result ? "sql_reused_exact" : "sql_frame_recomputed";
        Jsonb *identity=bl_repair_merge(attempt,psprintf("{\"candidate\":%s,\"table_id\":%s}",node,oid));

        return bl_repair_one(psprintf(
            "WITH details AS (SELECT jsonb_build_object("
            "'execution_origin','%s','source_graph',$1->'graph','source_node',$1->'original',"
            "'source_validation_id',$1->'validation_id','repair_attempt_id',$1->'attempt_id',"
            "'frame_ref',jsonb_build_array($1->'attempt_id',$1->'table_id'),"
            "'observation_source','repair_read_frame','source_scan_performed',false,"
            "'coverage','complete external observation plus current staged intents',"
            "'predicate_recomputed',%s,'historical_result_verified',%s,'visible_rows'," UINT64_FORMAT ") evidence),"
            "saved AS (UPDATE branchlab_g0.nodes n SET body=n.body || details.evidence FROM details "
            "WHERE n.graph=$1->>'scratch' AND n.id=($1->>'candidate')::bigint RETURNING details.evidence) "
            "SELECT jsonb_build_object('node',$1->'candidate','sql_decision','%s','sql_evidence',evidence || jsonb_build_object('graph_materialization_stats',(SELECT body->'graph_materialization_stats' FROM branchlab_g0.nodes WHERE id=($1->>'candidate')::bigint))) FROM saved",
            origin,!stage && !reused_result ? "true" : "false",reused_result ? "true" : "false",n,decision),identity);
    }
    if (stage) return psprintf("{\"node\":%s,\"intent_id\":\"%s\",\"staged\":true,\"duplicate\":false}",node,intent_id);
    return psprintf("{\"node\":%s,\"duplicate\":false}", node);
}

static char *
execute_llm(Jsonb *p)
{
    char *prior = existing_event(p, "llm");
    char *body;
    char *node;
    if (prior)
        return psprintf("{\"node\":%s,\"duplicate\":true}", prior);
    if (strcmp(scalar("SELECT $1 ? 'context' AND $1 ? 'output'", p), "t"))
        elog(ERROR, "LLM event requires context and actual output");
    body = scalar("SELECT jsonb_build_object('input_context_ref',jsonb_build_object("
                  "'context',$1->'context','inputs',coalesce($1->'inputs','[]'::jsonb),"
                  "'controls',coalesce($1->'controls','[]'::jsonb)),"
                  "'output_ref',$1->'output','provider','client-recorded; no inference about model internals')", p);
    if (bl_pws_is_staged(p) && bl_repair_available(p))
    {
        bl_pws_keys(p,",graph,event,context,output,inputs,controls,ordering_controls,");
        if (strcmp(scalar("SELECT (NOT($1 ? 'ordering_controls') OR jsonb_typeof($1->'ordering_controls')='boolean')",p),"t"))
            elog(ERROR,"ordering_controls must be boolean");
        body = scalar("SELECT $1->'body' || jsonb_build_object('original_request',$1->'request',"
                      "'execution_origin','executed')",
                      bl_repair_parse(psprintf("{\"body\":%s,\"request\":%s}",body,
                      JsonbToCString(NULL,&p->root,0))));
    }
    node = new_execution(p, "llm", "LLM", body);
    link_inputs(p, node, true);
    return psprintf("{\"node\":%s,\"duplicate\":false}", node);
}

/* Instantiate the staged branch using the same requests, evidence and
 * validation as the individual operations. The model runs between calls. */
static char *
read_model_input(Jsonb *p)
{
    Jsonb *read;
    char *result;

    bl_pws_keys(p,",graph,read,model_event,");
    field(p,"model_event",true);
    if (!bl_pws_is_staged(p))
        elog(ERROR,"model input requires a staged graph");
    read=bl_repair_parse(scalar("SELECT $1->'read' || jsonb_build_object('graph',$1->'graph') "
                              "WHERE jsonb_typeof($1->'read')='object' AND NOT ($1->'read' ? 'graph')",p));
    result=execute_sql(read,false,false,NULL,false);
    p=bl_repair_merge(p,result);
    return scalar("SELECT jsonb_build_object('node',q.id,'value',q.body->'result_ref',"
                  "'previous',(SELECT jsonb_build_object('output',m.body->'output_ref') FROM branchlab_g0.nodes m "
                  "WHERE m.graph=q.graph AND m.event=$1->>'model_event')) "
                  "FROM branchlab_g0.nodes q WHERE q.graph=$1->>'graph' AND q.id=($1->>'node')::bigint",p);
}

static char *
record_model_branch(Jsonb *p)
{
    Jsonb *model,*write,*own;
    char *selection,*staged,*observed;

    bl_pws_keys(p,",graph,model,write,own,key,column,");
    field(p,"key",true);
    field(p,"column",true);
    if (!bl_pws_is_staged(p))
        elog(ERROR,"model branch requires a staged graph");
    bl_repair_require("SELECT bool_and(coalesce(jsonb_typeof(s)='object' AND NOT(s ? 'graph'),false)) "
                      "FROM (VALUES ($1->'model'),($1->'write'),($1->'own')) v(s)",p,
                      "branch requests must be objects scoped to the outer graph");
    model=bl_repair_parse(scalar("SELECT $1->'model' || jsonb_build_object('graph',$1->'graph')",p));
    bl_pws_keys(model,",graph,event,context,output,inputs,controls,ordering_controls,");
    write=bl_repair_parse(scalar("SELECT $1->'write' || jsonb_build_object('graph',$1->'graph')",p));
    bl_pws_keys(write,",graph,event,relation,values,");
    own=bl_repair_parse(scalar("SELECT $1->'own' || jsonb_build_object('graph',$1->'graph')",p));
    bl_pws_keys(own,",graph,event,relation,filter,predicates,bindings,controls,");

    bl_repair_require("SELECT coalesce(($1->'write'->>'relation')=($1->'own'->>'relation'),false)",
                      p,"branch must read the staged target");
    selection=execute_llm(model);
    p=bl_repair_merge(p,selection);
    write=bl_repair_merge(write,scalar("SELECT jsonb_build_object('bindings',jsonb_build_array("
                                      "jsonb_build_object('node',$1->'node','key',$1->'key','column',$1->'column')),'controls','[]'::jsonb)",p));
    /* No client operation can enter between these steps. The first
     * scan checks the prefix, and only the validated INSERT extends it. */
    if (compact_initial_recording)
        bl_pws_validate_history(write);
    staged=execute_sql(write,true,true,NULL,compact_initial_recording);
    observed=execute_sql(own,false,false,NULL,compact_initial_recording);
    return psprintf("{\"model\":%s,\"write\":%s,\"own\":%s}",selection,staged,observed);
}

char *
bl_repair_resolve_template(Jsonb *p, bool writing)
{
    return resolve_bindings(p,writing);
}

/* Private dispatcher. Only the workspace can reach it, after transaction
 * identity, step ordering and payload reconstruction have been checked. */
char *
bl_repair_execute(const char *op, Jsonb *p)
{
    if (!strcmp(op,"llm"))
        return execute_llm(p);
    if (!strcmp(op,"read"))
        return execute_sql(p,false,false,NULL,false);
    if (!strcmp(op,"stage_insert"))
        return execute_sql(p,true,true,NULL,false);
    elog(ERROR,"unsupported repair execution operation");
    return NULL;
}

char *
bl_repair_execute_frame(const char *op, Jsonb *p, Jsonb *attempt)
{
    bool stage=!strcmp(op,"stage_insert");

    if (!stage && strcmp(op,"read"))
        elog(ERROR,"unsupported frame replay operation");
    return execute_sql(p,stage,stage,attempt,false);
}

static void
create_staged_graph(Jsonb *p)
{
    field(p,"graph",true);
    if (strcmp(scalar("SELECT to_regclass('branchlab_g0.private_write_set') IS NOT NULL",p),"t")) elog(ERROR,"staged graphs require extension 1.7");
    run("INSERT INTO branchlab_g0.graphs(id,backend_start,execution_mode) VALUES($1->>'graph',"
        "(SELECT backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()),'staged')",p);
}

static char *
register_relation(Jsonb *p,bool point,const char **registered_name)
{
    char *pk, *oid;
    const char *name;
    field(p, "relation", true);
    if (point)
    {
        bl_pws_keys(p,",graph,relation,point_key,");
        if (!bl_pws_is_staged(p)) elog(ERROR,"point registration requires a staged graph");
        bl_repair_require("SELECT jsonb_typeof($1->'point_key')='number' "
            "AND ($1->>'point_key') ~ '^-?[0-9]+$' AND NOT EXISTS(SELECT 1 "
            "FROM branchlab_g0.relations WHERE graph=$1->>'graph' AND relid=to_regclass($1->>'relation'))",
            p,"point registration requires an integer and a new relation registration");
    }
    name=bl_g0_validate_relation(p, true, false, &pk, &oid);
    if (point)
    {
        bl_pws_validate_target(oid);
        bl_repair_query(psprintf("UPDATE branchlab_g0.relations r SET point_key=($1->>'point_key')::integer "
            "WHERE graph=$1->>'graph' AND relid=%s::oid AND cardinality(pk)=1 "
            "AND EXISTS(SELECT 1 FROM jsonb_array_elements(r.signature) a WHERE a->>1=pk[1] AND a->>2='23')",oid),p);
        if (SPI_processed!=1) elog(ERROR,"point registration requires a single int4 primary key");
    }
    if (registered_name) *registered_name=name;
    return psprintf("{\"registered\":%s}", oid);
}

static char *
open_staged_graph(Jsonb *p)
{
    JsonbValue *relations;
    JsonbIterator *iter;
    JsonbValue value;
    char *graph;
    int count=0;
    StringInfoData out;

    bl_pws_keys(p,",graph,relations,");
    graph=bl_repair_json(bl_repair_field(p,"graph"));
    relations=bl_repair_field(p,"relations");
    if (!relations || relations->type!=jbvBinary || !JsonContainerIsArray(relations->val.binary.data))
        elog(ERROR,"relations must be an array");
    create_staged_graph(p);

    /* Registration takes the same locks and catalog checks as each ordinary
     * request. The graph and all registrations share one transaction. */
    initStringInfo(&out);
    appendStringInfoString(&out,"{\"relations\":[");
    iter=JsonbIteratorInit(relations->val.binary.data);
    (void) JsonbIteratorNext(&iter,&value,true);
    while (JsonbIteratorNext(&iter,&value,true)==WJB_ELEM)
    {
        Jsonb *relation=JsonbValueToJsonb(&value);
        Jsonb *request;
        const char *name;
        if (++count>128 || !JB_ROOT_IS_OBJECT(relation))
            elog(ERROR,"expected at most 128 relation objects");
        bl_pws_keys(relation,",relation,point_key,");
        request=bl_repair_merge(relation,psprintf("{\"graph\":%s}",graph));
        register_relation(request,bl_repair_field(request,"point_key")!=NULL,&name);
        if (count>1) appendStringInfoChar(&out,',');
        escape_json(&out,name);
    }
    appendStringInfoString(&out,"]}");
    return out.data;
}

Datum
branchlab_g0_call(PG_FUNCTION_ARGS)
{
    char *op = text_to_cstring(PG_GETARG_TEXT_PP(0));
    Jsonb *p = PG_GETARG_JSONB_P(1);
    char *out = NULL;
    Datum result;
    if (!JB_ROOT_IS_OBJECT(p))
        elog(ERROR, "payload must be an object");
    SPI_connect();
    if (bl_generation_operation(op))
        out=bl_generation_call(op,p);
    else if (!strcmp(op,"create_staged_graph"))
    {
        bl_pws_keys(p,",graph,");
        create_staged_graph(p);
        out="{\"created\":true,\"execution_mode\":\"staged\"}";
    }
    else if (!strcmp(op,"open_staged_graph"))
        out=open_staged_graph(p);
    else if (!strcmp(op, "create_graph"))
    {
        bl_pws_keys(p,",graph,");
        field(p, "graph", true);
        run("INSERT INTO branchlab_g0.graphs(id,backend_start) VALUES($1->>'graph',"
            "(SELECT backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()))", p);
        out = "{\"created\":true}";
    }
    else
    {
        bool mutate = !strcmp(op,"register") || !strcmp(op,"register_point") || !strcmp(op,"read") || !strcmp(op,"insert") || !strcmp(op,"stage_insert") ||
                      !strcmp(op,"llm") || !strcmp(op,"read_model_input") ||
                      !strcmp(op,"record_model_branch") || !strcmp(op,"add_edge");
        check_graph(p, mutate);
        bl_generation_guard(op,p);
        bl_repair_guard(op,p);
        if (bl_repair_operation(op))
            out=bl_repair_call(op,p);
        else if (!strcmp(op,"get_private_write_set"))
            out=bl_pws_get(p);
        else if (!strcmp(op,"propagate_invalidations"))
            out = bl_propagate_invalidations(p);
        else if (!strcmp(op,"propagate_invalidations_incremental"))
            out = bl_propagate_invalidations_mode(p,NULL,true);
        else if (!strcmp(op,"validate_conflicts"))
            out = bl_validate_conflicts(p);
        else if (!strcmp(op,"validate_conflicts_incremental"))
            out = bl_validate_conflicts_mode(p,NULL,true);
        else if (bl_semantic_graph_operation(op))
            out = bl_semantic_graph_call(op,p);
        else if (bl_semantic_operation(op))
            out = bl_semantic_call(op,p);
        else if (bl_core_operation(op))
            out = bl_core_call(op,p);
        else if (bl_pruning_operation(op))
            out = bl_pruning_call(op,p);
        else if (bl_sets_operation(op))
            out = bl_sets_call(op,p);
        else if (!strcmp(op,"register") || !strcmp(op,"register_point"))
            out = register_relation(p,!strcmp(op,"register_point"),NULL);
        else if (!strcmp(op,"read") || !strcmp(op,"insert") || !strcmp(op,"stage_insert"))
            out = execute_sql(p, strcmp(op,"read")!=0,!strcmp(op,"stage_insert"),NULL,false);
        else if (!strcmp(op,"read_model_input"))
            out = read_model_input(p);
        else if (!strcmp(op,"record_model_branch"))
            out = record_model_branch(p);
        else if (!strcmp(op,"llm"))
            out = execute_llm(p);
        else if (!strcmp(op,"seal"))
        {
            bl_pws_validate_history(p);
            run("UPDATE branchlab_g0.graphs SET sealed=true WHERE id=$1->>'graph'", p);
            out = "{\"sealed\":true}";
        }
        else if (!strcmp(op,"release"))
        {
            run("DELETE FROM branchlab_g0.graphs WHERE id=$1->>'graph'", p);
            bl_frozen_invalidate();
            out = "{\"released\":true}";
        }
        else if (!strcmp(op,"get_node") || !strcmp(op,"get_execution_record"))
            out = node_json(p);
        else if (!strcmp(op,"get_event"))
        {
            field(p,"event",true);
            out = scalar("SELECT coalesce((SELECT jsonb_build_object('id',id,'kind',kind,'event',event,'record',body) "
                "FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND event=$1->>'event'),'null'::jsonb)",p);
        }
        else if (!strcmp(op,"get_edge") || !strcmp(op,"get_edge_data_set") || !strcmp(op,"create_independent_data_set_view"))
        {
            run(psprintf("SELECT %s FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND id=($1->>'edge')::bigint",
                !strcmp(op,"get_edge") ? "to_jsonb(edges)" : "data_set"), p);
            if (SPI_processed != 1)
                elog(ERROR, "edge does not belong to graph");
            out = cell(0,1);
        }
        else if (!strcmp(op,"incoming") || !strcmp(op,"outgoing"))
        {
            node_json(p);
            out = scalar(psprintf("SELECT coalesce(jsonb_agg(to_jsonb(e) ORDER BY id),'[]'::jsonb) "
                "FROM branchlab_g0.edges e WHERE graph=$1->>'graph' AND %s=($1->>'node')::bigint",
                !strcmp(op,"incoming") ? "dst" : "src"), p);
        }
        else if (!strcmp(op,"find_data"))
            out = scalar("SELECT coalesce(jsonb_agg(id ORDER BY id),'[]'::jsonb) FROM branchlab_g0.nodes "
                "WHERE graph=$1->>'graph' AND kind='Data' AND body->>'table_id'=$1->>'table_id' "
                "AND body->'row_id'=$1->'row_id' AND body->>'column_id'=$1->>'column_id'", p);
        else if (!strcmp(op,"add_edge"))
        {
            char *type = field(p,"type",true);
            char *src, *dst, *sk, *dk, *set = NULL;
            run("SELECT s.id,d.id,s.kind,d.kind FROM branchlab_g0.nodes s,branchlab_g0.nodes d "
                "WHERE s.graph=$1->>'graph' AND d.graph=s.graph "
                "AND s.id=($1->>'src')::bigint AND d.id=($1->>'dst')::bigint AND s.id<d.id", p);
            if (SPI_processed != 1)
                elog(ERROR,"edge endpoints must be earlier source and later consumer in the same graph");
            src=cell(0,1); dst=cell(0,2); sk=cell(0,3); dk=cell(0,4);
            if (!strcmp(type,"DATA_FLOW") && !strcmp(sk,"SQL") && !strcmp(dk,"LLM"))
                set=dataset(p,src);
            else if (!((!strcmp(type,"OUTPUT") || !strcmp(type,"CONTROL")) &&
                       !strcmp(sk,"LLM") && ( !strcmp(dk,"SQL") || !strcmp(dk,"LLM"))))
                elog(ERROR,"unsupported edge type or endpoint kinds; READ/WRITE edges originate in controlled execution only");
            /* A second edge type between the same endpoints remains distinct. */
            out=psprintf("{\"edge\":%s}",edge(p,src,dst,type,set));
        }
        else if (!strcmp(op,"snapshot"))
            out=scalar("SELECT jsonb_build_object('transaction_id',g.id,'sealed',g.sealed,"
                "'nodes',(SELECT coalesce(jsonb_agg(jsonb_build_object('id',id,'kind',kind,'event',event,'record',body) ORDER BY id),'[]'::jsonb) "
                "FROM branchlab_g0.nodes WHERE graph=g.id),"
                "'edges',(SELECT coalesce(jsonb_agg(to_jsonb(e)-'graph' ORDER BY id),'[]'::jsonb) "
                "FROM branchlab_g0.edges e WHERE graph=g.id)) FROM branchlab_g0.graphs g WHERE id=$1->>'graph'",p);
        else
            elog(ERROR,"unknown BranchLab operation: %s",op);
    }
    /* Copy the varlena out of SPI's transient memory before finishing. */
    {
        Datum parsed=DirectFunctionCall1(jsonb_in,CStringGetDatum(out));
        result=PointerGetDatum(SPI_palloc(VARSIZE(DatumGetPointer(parsed))));
        memcpy(DatumGetPointer(result),DatumGetPointer(parsed),VARSIZE(DatumGetPointer(parsed)));
    }
    SPI_finish();
    PG_RETURN_DATUM(result);
}
