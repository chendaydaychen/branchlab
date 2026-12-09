/* C1 v1: strict collection-level rules, compiled before any persistent write.
 * Semantic truth is supplied by the caller/model, not proved by this module.
 * No G0 mutation, ERS construction, source SQL execution or plan persistence.
 */
#include "postgres.h"
#include "executor/spi.h"
#include "lib/stringinfo.h"
#include "utils/builtins.h"
#include "utils/jsonb.h"
#include "utils/numeric.h"
#include "catalog/pg_type_d.h"
#include "effective_sets.h"
#include "pruning_rules.h"
#include "core_graph.h"

#define MAX_RULES 256
#define MAX_RULE_ROWS 1024
#define MAX_RULE_COLUMNS 1600
#define MAX_PLAN_BYTES (1024*1024)

typedef struct PendingEdge
{
    int64 edge,source,target,universe;
    char *mask;
} PendingEdge;

static void
query(const char *sql,Jsonb *p)
{
    Oid type=JSONBOID;
    Datum value=JsonbPGetDatum(p);
    if (SPI_execute_with_args(sql,1,&type,&value,NULL,false,0)<0)
        elog(ERROR,"pruning SPI failure");
}

static char *
cell(int col)
{
    char *s;
    if (SPI_processed!=1)
        elog(ERROR,"pruning record missing or invalid DATA_FLOW endpoints");
    s=SPI_getvalue(SPI_tuptable->vals[0],SPI_tuptable->tupdesc,col);
    if (!s) elog(ERROR,"invalid NULL in pruning metadata");
    return pstrdup(s);
}

static char *
one(const char *sql,Jsonb *p)
{
    query(sql,p);
    return cell(1);
}

static Jsonb *
parse(const char *s)
{
    return DatumGetJsonbP(DirectFunctionCall1(jsonb_in,CStringGetDatum(s)));
}

static JsonbValue *
get(Jsonb *j,const char *name,bool required)
{
    JsonbValue key,*v;
    key.type=jbvString;
    key.val.string.val=(char *)name;
    key.val.string.len=strlen(name);
    v=findJsonbValueFromContainer(&j->root,JB_FOBJECT,&key);
    if (!v && required) elog(ERROR,"missing pruning field: %s",name);
    return v;
}

static char *
json(JsonbValue *v)
{
    if (!v) elog(ERROR,"missing JSON value");
    return JsonbToCString(NULL,&JsonbValueToJsonb(v)->root,0);
}

static Jsonb *
object(JsonbValue *v)
{
    Jsonb *j;
    if (!v) elog(ERROR,"missing pruning object");
    j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_OBJECT(j)) elog(ERROR,"pruning object required");
    return j;
}

static Jsonb *
array(JsonbValue *v,int limit)
{
    Jsonb *j;
    if (!v) elog(ERROR,"missing pruning array");
    j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_ARRAY(j) || JB_ROOT_IS_SCALAR(j) || JB_ROOT_COUNT(j)>limit)
        elog(ERROR,"invalid pruning array or array limit exceeded (%d)",limit);
    return j;
}

static int64
integer(JsonbValue *v)
{
    if (!v || v->type!=jbvNumeric) elog(ERROR,"pruning ID/version must be an integer JSON number");
    return pg_strtoint64(DatumGetCString(DirectFunctionCall1(numeric_out,NumericGetDatum(v->val.numeric))));
}

static char *
string(JsonbValue *v)
{
    if (!v || v->type!=jbvString) elog(ERROR,"pruning mode must be a string");
    return pnstrdup(v->val.string.val,v->val.string.len);
}

static void
keys(Jsonb *j,const char *allowed)
{
    JsonbIterator *it=JsonbIteratorInit(&j->root);
    JsonbValue v;
    JsonbIteratorToken token;
    while ((token=JsonbIteratorNext(&it,&v,true))!=WJB_DONE)
        if (token==WJB_KEY && (memchr(v.val.string.val,',',v.val.string.len) ||
            !strstr(allowed,psprintf(",%.*s,",v.val.string.len,v.val.string.val))))
            elog(ERROR,"unknown field in pruning protocol");
}

/* Reuse the C bitmap/selector dispatcher, never implement bitmaps in Python.
 * fields is JSON assembled from validated values, not model executable text. */
static char *
sets(Jsonb *p,const char *op,const char *fields)
{
    return bl_sets_call(op,parse(psprintf("{\"graph\":%s,%s}",json(get(p,"graph",true)),fields)));
}

static char *
selector(Jsonb *p,int64 u,const char *spec)
{
    return sets(p,"select_positions",psprintf("\"universe\":" INT64_FORMAT ",\"selector\":%s",u,spec));
}

static char *
binary(Jsonb *p,const char *op,const char *a,const char *b)
{
    return sets(p,"mask_op",psprintf("\"op\":\"%s\",\"a\":%s,\"b\":%s",op,a,b));
}

static int
mask_count(Jsonb *p,const char *m)
{
    Jsonb *j=parse(sets(p,"mask_op",psprintf("\"op\":\"cardinality\",\"a\":%s",m)));
    return (int)integer(get(j,"cardinality",true));
}

/* Saved records only. No DataNode enumeration and no source table rescan. */
static char *
context(Jsonb *p)
{
    keys(p,",graph,");
    return one(
        "SELECT jsonb_build_object('graph',g.id,'sealed',g.sealed,"
        "'tables',(SELECT coalesce(jsonb_agg(jsonb_build_object('table_id',r.relid::bigint,"
        "'primary_key',r.pk,'columns',(SELECT jsonb_agg(jsonb_build_object('name',a->>1,"
        "'type_oid',(a->>2)::bigint,'type',format_type((a->>2)::oid,(a->>3)::int)) ORDER BY (a->>0)::int) "
        "FROM jsonb_array_elements(r.signature) a)) ORDER BY r.relid),'[]'::jsonb) "
        "FROM branchlab_g0.relations r WHERE r.graph=g.id),"
        "'sql',(SELECT coalesce(jsonb_agg(jsonb_build_object('node_id',id,'event',event,"
        "'operation',CASE WHEN body->'write_set_ref'<>'[]'::jsonb THEN 'insert' ELSE 'read' END,"
        "'record',body-'read_dependencies'-'write_set_ref') ORDER BY id),'[]'::jsonb) "
        "FROM branchlab_g0.nodes WHERE graph=g.id AND kind='SQL'),"
        "'llm',(SELECT coalesce(jsonb_agg(jsonb_build_object('node_id',id,'event',event,'record',body) ORDER BY id),'[]'::jsonb) "
        "FROM branchlab_g0.nodes WHERE graph=g.id AND kind='LLM'),"
        "'writes',(SELECT coalesce(jsonb_agg(jsonb_build_object('source_sql_id',id,'actual_rows',body->'result_ref',"
        "'parameters',body->'parameters','binding_sources',coalesce(body->'parameters'->'bindings','[]'::jsonb)) ORDER BY id),'[]'::jsonb) "
        "FROM branchlab_g0.nodes WHERE graph=g.id AND kind='SQL' AND body->'write_set_ref'<>'[]'::jsonb),"
        "'data_flow_edges',(SELECT coalesce(jsonb_agg(jsonb_build_object('edge_id',id,'source_sql_id',src,"
        "'target_llm_id',dst) ORDER BY id),'[]'::jsonb) FROM branchlab_g0.edges WHERE graph=g.id AND type='DATA_FLOW')) "
        "FROM branchlab_g0.graphs g WHERE id=$1->>'graph'",p);
}

static PendingEdge
lookup(Jsonb *p,Jsonb *rule)
{
    PendingEdge e;
    int64 effective_u;
    e.source=integer(get(rule,"source_sql_id",true));
    e.target=integer(get(rule,"target_llm_id",true));
    if (e.source<=0 || e.target<=0) elog(ERROR,"invalid pruning node ID");
    query(psprintf(
        "SELECT e.id,coalesce(u.id,0),coalesce(x.universe_id,0) FROM branchlab_g0.edges e "
        "JOIN branchlab_g0.nodes s ON s.graph=e.graph AND s.id=e.src AND s.kind='SQL' "
        "JOIN branchlab_g0.nodes l ON l.graph=e.graph AND l.id=e.dst AND l.kind='LLM' "
        "LEFT JOIN branchlab_g0.shared_sets u ON u.graph=e.graph AND u.source_sql_id=e.src "
        "LEFT JOIN branchlab_g0.edge_effective_sets x ON x.graph=e.graph AND x.edge_id=e.id "
        "WHERE e.graph=$1->>'graph' AND e.type='DATA_FLOW' AND e.src=" INT64_FORMAT " AND e.dst=" INT64_FORMAT,
        e.source,e.target),p);
    e.edge=pg_strtoint64(cell(1));
    e.universe=pg_strtoint64(cell(2));
    effective_u=pg_strtoint64(cell(3));
    if (!e.universe || !effective_u)
        elog(ERROR,"call init_effective_sets before compiling/applying pruning rules");
    if (effective_u!=e.universe) elog(ERROR,"edge/source universe mismatch");
    e.mask=NULL;
    return e;
}

static char *
compile_rule(Jsonb *p,Jsonb *r,PendingEdge *edge)
{
    JsonbValue *row=get(r,"remove_rows",false),*col=get(r,"remove_columns",false);
    int64 table=integer(get(r,"table_id",true));
    char *remove,*table_mask;
    keys(r,",source_sql_id,target_llm_id,table_id,remove_rows,remove_columns,");
    if (!row && !col) elog(ERROR,"rule requires remove_rows or remove_columns");
    if (table<=0 || table>PG_UINT32_MAX) elog(ERROR,"invalid pruning table ID");
    if (strcmp(one(psprintf(
        "SELECT EXISTS(SELECT 1 FROM branchlab_g0.relations WHERE graph=$1->>'graph' AND relid=" INT64_FORMAT "::oid) AND ("
        "EXISTS(SELECT 1 FROM branchlab_g0.nodes s CROSS JOIN LATERAL jsonb_array_elements(s.body->'logical_dependencies') d "
        "WHERE s.graph=$1->>'graph' AND s.id=" INT64_FORMAT " AND (d->>'table_id')::oid=" INT64_FORMAT "::oid) OR "
        "EXISTS(SELECT 1 FROM branchlab_g0.set_positions WHERE universe_id=" INT64_FORMAT " AND table_id=" INT64_FORMAT "::oid))",
        table,edge->source,table,edge->universe,table),p),"t"))
        elog(ERROR,"pruning table is outside source SQL logical/universe scope");
    remove=selector(p,edge->universe,"{\"kind\":\"empty\"}");
    table_mask=selector(p,edge->universe,psprintf("{\"kind\":\"table\",\"table_id\":" INT64_FORMAT "}",table));
    if (row)
    {
        Jsonb *rows=object(row),*row_ids;
        char *mode=string(get(rows,"mode",true));
        char *selected;
        keys(rows,",mode,row_ids,");
        row_ids=array(get(rows,"row_ids",true),MAX_RULE_ROWS);
        if (strcmp(mode,"listed") && strcmp(mode,"except")) elog(ERROR,"invalid remove_rows mode");
        if (!strcmp(mode,"except") && !JB_ROOT_COUNT(row_ids)) elog(ERROR,"empty except is forbidden");
        selected=selector(p,edge->universe,psprintf("{\"kind\":\"rows\",\"table_id\":" INT64_FORMAT ",\"row_ids\":%s}",
            table,json(get(rows,"row_ids",true))));
        if (!strcmp(mode,"except"))
        {
            /* Every exception must match ORIGINAL positions, not current bits.
             * One indexed batch query; never one SPI request per row/node. */
            if (strcmp(one(psprintf(
                "SELECT NOT EXISTS(SELECT 1 FROM jsonb_array_elements(%s::jsonb) r(key) WHERE NOT EXISTS("
                "SELECT 1 FROM branchlab_g0.set_positions WHERE universe_id=" INT64_FORMAT
                " AND table_id=" INT64_FORMAT "::oid AND row_id=r.key))",
                quote_literal_cstr(json(get(rows,"row_ids",true))),edge->universe,table),p),"t"))
                elog(ERROR,"each except row must match the original universe");
            remove=binary(p,"difference",table_mask,selected);
        }
        else remove=selected;
    }
    if (col)
    {
        char *selected;
        (void)array(col,MAX_RULE_COLUMNS);
        selected=selector(p,edge->universe,psprintf("{\"kind\":\"columns\",\"table_id\":" INT64_FORMAT ",\"column_ids\":%s}",table,json(col)));
        remove=binary(p,"union",remove,selected);
    }
    return remove;
}

bool
bl_pruning_operation(const char *op)
{
    return !strcmp(op,"get_pruning_context") || !strcmp(op,"compile_pruning_plan") || !strcmp(op,"apply_pruning_plan");
}

char *
bl_pruning_call(const char *op,Jsonb *p)
{
    Jsonb *plan,*rules;
    JsonbIterator *it;
    JsonbValue v;
    JsonbIteratorToken token;
    PendingEdge pending[MAX_RULES];
    int count=0,rule_count=0,i,changed=0;
    int64 total=0,remaining=0;
    bool apply=!strcmp(op,"apply_pruning_plan");
    StringInfoData output;
    if (strcmp(one("SELECT sealed FROM branchlab_g0.graphs WHERE id=$1->>'graph'",p),"t"))
        elog(ERROR,"pruning requires sealed G0");
    if (apply) bl_core_require_mutable(p);
    if (!strcmp(op,"get_pruning_context")) return context(p);
    keys(p,",graph,plan,");
    plan=object(get(p,"plan",true));
    keys(plan,",version,rules,");
    if (integer(get(plan,"version",true))!=1) elog(ERROR,"unsupported pruning protocol version");
    if (strlen(json(get(p,"plan",true)))>MAX_PLAN_BYTES) elog(ERROR,"pruning plan exceeds 1 MiB");
    rules=array(get(plan,"rules",true),MAX_RULES);
    it=JsonbIteratorInit(&rules->root);
    while ((token=JsonbIteratorNext(&it,&v,true))!=WJB_DONE)
        if (token==WJB_ELEM)
        {
            Jsonb *r=object(&v);
            PendingEdge e=lookup(p,r);
            e.mask=compile_rule(p,r,&e);
            for (i=0;i<count && pending[i].edge!=e.edge;i++);
            if (i==count) pending[count++]=e;
            else pending[i].mask=binary(p,"union",pending[i].mask,e.mask);
            rule_count++;
        }
    /* All rules have compiled successfully. Only this second pass can write. */
    initStringInfo(&output);
    appendStringInfo(&output,"{\"rule_count\":%d,\"edge_count\":%d,\"edges\":[",rule_count,count);
    for (i=0;i<count;i++)
    {
        PendingEdge e=pending[i];
        appendStringInfo(&output,"%s{\"edge_id\":" INT64_FORMAT ",\"source_sql_id\":" INT64_FORMAT
            ",\"target_llm_id\":" INT64_FORMAT ",\"universe_id\":" INT64_FORMAT,
            i ? "," : "",e.edge,e.source,e.target,e.universe);
        if (apply)
        {
            Jsonb *result=parse(sets(p,"remove_from_edge",psprintf("\"edge\":" INT64_FORMAT ",\"mask\":%s",e.edge,e.mask)));
            int64 removed=integer(get(result,"removed_count",true));
            int64 kept=integer(get(result,"remaining_count",true));
            appendStringInfo(&output,",\"removed_count\":" INT64_FORMAT ",\"remaining_count\":" INT64_FORMAT "}",removed,kept);
            total+=removed; remaining+=kept;
            if (removed) changed++;
        }
        else
        {
            int n=mask_count(p,e.mask);
            appendStringInfo(&output,",\"removal_mask\":%s,\"removal_count\":%d}",e.mask,n);
            total+=n;
        }
    }
    if (apply)
        appendStringInfo(&output,"],\"summary\":{\"removed_count\":" INT64_FORMAT ",\"remaining_count\":" INT64_FORMAT ",\"changed_edge_count\":%d}}",total,remaining,changed);
    else
        appendStringInfo(&output,"],\"summary\":{\"planned_removal_count\":" INT64_FORMAT "}}",total);
    return output.data;
}
