/* G1 finalization and ERS. Physical change != SQL output change.
 * Masked first hops target consumers directly, with SQL only as context.
 * G0 and frozen edge masks remain the compact authoritative routing store.
 */
#include "postgres.h"
#include "portability/instr_time.h"
#include "executor/spi.h"
#include "lib/stringinfo.h"
#include "utils/builtins.h"
#include "utils/jsonb.h"
#include "utils/numeric.h"
#include "catalog/pg_type_d.h"
#include "core_graph.h"
#include "effective_sets.h"
#include "private_write_set.h"

#define MAX_ROUTE_INPUTS 100000

static void
query(const char *sql,Jsonb *p)
{
    Oid type=JSONBOID;
    Datum value=JsonbPGetDatum(p);
    if (SPI_execute_with_args(sql,1,&type,&value,NULL,false,0)<0)
        elog(ERROR,"core graph SPI failure");
}

static char *
cell(uint64 row,int col)
{
    char *s=SPI_getvalue(SPI_tuptable->vals[row],SPI_tuptable->tupdesc,col);
    if (!s) elog(ERROR,"invalid NULL core graph metadata");
    return pstrdup(s);
}

static char *
one(const char *sql,Jsonb *p)
{
    query(sql,p);
    if (SPI_processed!=1) elog(ERROR,"core graph record missing");
    return cell(0,1);
}

static void
require_true(const char *sql,Jsonb *p,const char *message)
{
    if (strcmp(one(sql,p),"t")) elog(ERROR,"%s",message);
}

static bool
catalog_exists(Jsonb *p)
{
    return !strcmp(one("SELECT to_regclass('branchlab_g0.core_graphs') IS NOT NULL",p),"t");
}

void
bl_core_require_mutable(Jsonb *p)
{
    /* The new library also serves explicitly installed 1.0/1.1 databases. */
    if (!catalog_exists(p)) return;
    require_true("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph')",
                 p,"G1 is frozen; persistent mask operations are forbidden");
}

static JsonbValue *
get(Jsonb *p,const char *name,bool required)
{
    JsonbValue key,*v;
    key.type=jbvString; key.val.string.val=(char *)name; key.val.string.len=strlen(name);
    v=findJsonbValueFromContainer(&p->root,JB_FOBJECT,&key);
    if (!v && required) elog(ERROR,"missing core graph field: %s",name);
    return v;
}

static void
keys(Jsonb *p,const char *allowed)
{
    JsonbIterator *it=JsonbIteratorInit(&p->root);
    JsonbValue v;
    JsonbIteratorToken t;
    while ((t=JsonbIteratorNext(&it,&v,true))!=WJB_DONE)
        if (t==WJB_KEY && (memchr(v.val.string.val,',',v.val.string.len) ||
            !strstr(allowed,psprintf(",%.*s,",v.val.string.len,v.val.string.val))))
            elog(ERROR,"unknown field in core graph request");
}

static int
compare_ids(const void *a,const void *b)
{
    int64 x=*((const int64 *)a),y=*((const int64 *)b);
    return (x>y)-(x<y);
}

static char *
input_ids(Jsonb *p,const char *name,bool optional,int *count)
{
    JsonbValue *v=get(p,name,!optional),item;
    Jsonb *j;
    JsonbIterator *it;
    JsonbIteratorToken t;
    int64 *ids;
    int n=0,i,out=0;
    StringInfoData s;
    if (!v) { *count=0; return "[]"; }
    j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_ARRAY(j) || JB_ROOT_IS_SCALAR(j) || JB_ROOT_COUNT(j)>MAX_ROUTE_INPUTS)
        elog(ERROR,"core IDs must be an array of at most %d integers",MAX_ROUTE_INPUTS);
    ids=palloc(sizeof(int64)*Max(JB_ROOT_COUNT(j),1));
    it=JsonbIteratorInit(&j->root);
    while ((t=JsonbIteratorNext(&it,&item,true))!=WJB_DONE)
        if (t==WJB_ELEM)
        {
            if (item.type!=jbvNumeric) elog(ERROR,"core ID must be an integer JSON number");
            ids[n]=pg_strtoint64(DatumGetCString(DirectFunctionCall1(numeric_out,NumericGetDatum(item.val.numeric))));
            if (ids[n]<=0) elog(ERROR,"core ID must be positive");
            n++;
        }
    qsort(ids,n,sizeof(int64),compare_ids);
    for (i=0;i<n;i++) if (!i || ids[i]!=ids[i-1]) ids[out++]=ids[i];
    initStringInfo(&s); appendStringInfoChar(&s,'[');
    for (i=0;i<out;i++) appendStringInfo(&s,"%s" INT64_FORMAT,i ? "," : "",ids[i]);
    appendStringInfoChar(&s,']'); *count=out;
    return s.data;
}

static char *
sql_array(const char *json)
{
    return psprintf("ARRAY(SELECT j.value::bigint FROM jsonb_array_elements_text(%s::jsonb) j(value))",quote_literal_cstr(json));
}

static char *
canonical(const char *expr)
{
    return psprintf("coalesce((SELECT jsonb_agg(x.id ORDER BY x.id) FROM (SELECT DISTINCT j.value::bigint id "
                    "FROM jsonb_array_elements_text(%s) j(value)) x),'[]'::jsonb)",expr);
}

static void
validate_ids(Jsonb *p,const char *ids,int count,const char *kind)
{
    char *found=one(psprintf("SELECT count(*) FROM branchlab_g0.nodes WHERE graph=$1->>'graph' "
                   "AND kind=%s AND id=ANY(%s)",quote_literal_cstr(kind),sql_array(ids)),p);
    if (pg_strtoint64(found)!=count) elog(ERROR,"unknown, non-%s or cross-graph node ID",kind);
}

void
bl_core_validate_data_ids(Jsonb *p)
{
    int count;
    char *ids=input_ids(p,"data_node_ids",false,&count);
    validate_ids(p,ids,count,"Data");
}

void
bl_core_validate_frozen_authority(Jsonb *p, double *records_ms, double *positions_ms)
{
    instr_time start, now;

    INSTR_TIME_SET_CURRENT(start);
    require_true(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e "
        "JOIN LATERAL (SELECT graph,kind FROM branchlab_g0.nodes WHERE id=e.src OFFSET 0) s ON s.graph=e.graph "
        "JOIN LATERAL (SELECT graph,kind FROM branchlab_g0.nodes WHERE id=e.dst OFFSET 0) d ON d.graph=e.graph "
        "WHERE e.graph=$1->>'graph' AND NOT ("
        "(e.type='READ' AND s.kind='Data' AND d.kind='SQL') OR (e.type='WRITE' AND s.kind='SQL' AND d.kind='Data') OR "
        "(e.type='DATA_FLOW' AND s.kind='SQL' AND d.kind='LLM') OR (e.type IN ('OUTPUT','CONTROL') AND s.kind='LLM' AND d.kind IN ('SQL','LLM')) OR "
        "(e.type='READ_OWN_WRITE' AND s.kind='SQL' AND d.kind='SQL')))",p,"inconsistent G0 edge endpoint types");
    require_true(psprintf(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.nodes q WHERE q.graph=$1->>'graph' AND q.kind='SQL' AND ("
        "jsonb_typeof(q.body->'read_dependencies'->'data_nodes') IS DISTINCT FROM 'array' OR "
        "jsonb_typeof(q.body->'read_dependencies'->'logical_reads') IS DISTINCT FROM 'array' OR "
        "jsonb_typeof(q.body->'logical_dependencies') IS DISTINCT FROM 'array' OR "
        "jsonb_typeof(q.body->'write_set_ref') IS DISTINCT FROM 'array' OR "
        "%s<>(SELECT coalesce(jsonb_agg(e.src ORDER BY e.src),'[]'::jsonb) FROM branchlab_g0.edges e "
        "WHERE e.graph=q.graph AND e.dst=q.id AND e.type='READ') OR "
        "%s<>(SELECT coalesce(jsonb_agg(e.dst ORDER BY e.dst),'[]'::jsonb) FROM branchlab_g0.edges e "
        "WHERE e.graph=q.graph AND e.src=q.id AND e.type='WRITE')))",
        canonical("q.body->'read_dependencies'->'data_nodes'"),canonical("q.body->'write_set_ref'")),
        p,"inconsistent original SQL read/write records and edges");
    require_true(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.nodes q CROSS JOIN LATERAL "
        "jsonb_array_elements_text(q.body->'read_dependencies'->'logical_reads') j(id) "
        "LEFT JOIN branchlab_g0.nodes n ON n.graph=q.graph AND n.id=j.id::bigint AND n.kind='SQL' "
        "WHERE q.graph=$1->>'graph' AND q.kind='SQL' AND n.id IS NULL) AND NOT EXISTS("
        "SELECT 1 FROM branchlab_g0.nodes q CROSS JOIN LATERAL jsonb_array_elements(q.body->'logical_dependencies') d "
        "WHERE q.graph=$1->>'graph' AND q.kind='SQL' AND jsonb_typeof(d)<>'object')",
        p,"invalid logical read records");
    require_true(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e JOIN branchlab_g0.nodes d ON d.id=e.dst AND d.graph=e.graph "
        "WHERE e.graph=$1->>'graph' AND e.type='WRITE' AND (d.body->>'producer')::bigint IS DISTINCT FROM e.src) "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e JOIN branchlab_g0.nodes d ON d.id=e.src AND d.graph=e.graph "
        "WHERE e.graph=$1->>'graph' AND e.type='READ' AND d.body->>'producer' IS NOT NULL AND ("
        "NOT EXISTS(SELECT 1 FROM branchlab_g0.edges w WHERE w.graph=e.graph AND w.type='WRITE' AND w.dst=d.id AND w.src=(d.body->>'producer')::bigint) OR "
        "NOT EXISTS(SELECT 1 FROM branchlab_g0.edges r WHERE r.graph=e.graph AND r.type='READ_OWN_WRITE' AND r.src=(d.body->>'producer')::bigint AND r.dst=e.dst)))",
        p,"inconsistent write producer/read-own-write provenance");
    INSTR_TIME_SET_CURRENT(now);
    if (records_ms)
    {
        instr_time diff = now;
        INSTR_TIME_SUBTRACT(diff,start);
        *records_ms = INSTR_TIME_GET_MILLISEC(diff);
    }
    start = now;
    require_true(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e LEFT JOIN branchlab_g0.edge_effective_sets x ON x.graph=e.graph AND x.edge_id=e.id "
        "LEFT JOIN branchlab_g0.shared_sets u ON u.graph=e.graph AND u.source_sql_id=e.src "
        "WHERE e.graph=$1->>'graph' AND e.type='DATA_FLOW' AND (x.edge_id IS NULL OR u.id IS NULL OR x.universe_id<>u.id))",
        p,"call init_effective_sets: missing or inconsistent DATA_FLOW universe");
    require_true(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.edge_effective_sets x JOIN branchlab_g0.edges e ON e.id=x.edge_id AND e.graph=x.graph "
        "JOIN branchlab_g0.shared_sets u ON u.id=x.universe_id AND u.graph=x.graph "
        "WHERE x.graph=$1->>'graph' AND (e.type<>'DATA_FLOW' OR u.source_sql_id<>e.src)) AND NOT EXISTS("
        "SELECT 1 FROM branchlab_g0.shared_sets u WHERE u.graph=$1->>'graph' AND NOT EXISTS("
        "SELECT 1 FROM branchlab_g0.edges e WHERE e.graph=u.graph AND e.src=u.source_sql_id AND e.type='DATA_FLOW'))",
        p,"inconsistent effective edge/source ownership");
    require_true(psprintf(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.shared_sets u JOIN branchlab_g0.nodes q ON q.graph=u.graph AND q.id=u.source_sql_id "
        "WHERE u.graph=$1->>'graph' AND (q.kind<>'SQL' OR "
        "%s<>(SELECT coalesce(jsonb_agg(p.data_node_id ORDER BY p.position),'[]'::jsonb) FROM branchlab_g0.set_positions p WHERE p.universe_id=u.id) OR "
        "%s<>u.logical_reads OR u.size<>(SELECT count(*) FROM branchlab_g0.set_positions p WHERE p.universe_id=u.id))) AND "
        "NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e JOIN branchlab_g0.shared_sets u ON u.graph=e.graph AND u.source_sql_id=e.src "
        "JOIN branchlab_g0.nodes q ON q.graph=e.graph AND q.id=e.src WHERE e.graph=$1->>'graph' AND e.type='DATA_FLOW' "
        "AND (%s<>%s OR %s<>u.logical_reads))",
        canonical("q.body->'read_dependencies'->'data_nodes'"),canonical("q.body->'read_dependencies'->'logical_reads'"),
        canonical("e.data_set->'data_nodes'"),canonical("q.body->'read_dependencies'->'data_nodes'"),canonical("e.data_set->'logical_reads'")),
        p,"inconsistent source/universe/original DATA_FLOW sets");
    require_true(
        "SELECT NOT EXISTS(SELECT 1 FROM (SELECT p.*,row_number() OVER(PARTITION BY universe_id ORDER BY data_node_id)-1 expected "
        "FROM branchlab_g0.set_positions p WHERE graph=$1->>'graph') p JOIN branchlab_g0.nodes d ON d.graph=p.graph AND d.id=p.data_node_id "
        "WHERE d.kind<>'Data' OR p.position<>p.expected OR p.table_id IS DISTINCT FROM (d.body->>'table_id')::oid "
        "OR p.row_id IS DISTINCT FROM d.body->'row_id' OR p.column_id IS DISTINCT FROM d.body->>'column_id')",
        p,"inconsistent universe positions or logical data metadata");
    INSTR_TIME_SET_CURRENT(now);
    INSTR_TIME_SUBTRACT(now,start);
    if (positions_ms)
        *positions_ms = INSTR_TIME_GET_MILLISEC(now);
}

void
bl_core_validate_history(Jsonb *p)
{
    bl_pws_validate_history(p);
    bl_core_validate_frozen_authority(p,NULL,NULL);
}

static char *
logical_records(Jsonb *p)
{
    return one(
        "SELECT coalesce(jsonb_agg(jsonb_build_object('sql_node_id',q.id,'dependencies',q.body->'logical_dependencies',"
        "'data_flow_consumers',(SELECT coalesce(jsonb_agg(jsonb_build_object('edge_id',e.id,'via_sql_id',e.src,'target_id',e.dst) ORDER BY e.id),'[]'::jsonb) "
        "FROM branchlab_g0.edges e JOIN branchlab_g0.shared_sets u ON u.graph=e.graph AND u.source_sql_id=e.src "
        "WHERE e.graph=q.graph AND e.type='DATA_FLOW' AND (e.src=q.id OR u.logical_reads @> jsonb_build_array(q.id)))) ORDER BY q.id),'[]'::jsonb) "
        "FROM branchlab_g0.nodes q WHERE q.graph=$1->>'graph' AND q.kind='SQL'",p);
}

static void
append_ids(StringInfo s,const char *ids)
{
    Size n=strlen(ids);
    if (n<=2) return;
    if (s->len>1) appendStringInfoChar(s,',');
    appendBinaryStringInfo(s,ids+1,n-2);
}

static char *
status(Jsonb *p)
{
    return one("SELECT jsonb_build_object('graph',graph,'built',true,'frozen',true,'internal_sql_ids',internal_sql_ids,'stats',stats) "
               "FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph'",p);
}

static char *
build(Jsonb *p)
{
    char *internal,*internal_array,*physical,*logical,*writes,*stats;
    int n;
    int64 *universe_ids,references=0;
    uint64 count,i;
    StringInfoData combined;
    keys(p,",graph,internal_sql_ids,");
    internal=input_ids(p,"internal_sql_ids",true,&n);
    internal_array=sql_array(internal);
    query("SELECT internal_sql_ids FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph'",p);
    if (SPI_processed)
    {
        require_true(psprintf("SELECT internal_sql_ids=%s FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph'",internal_array),
                     p,"G1 already frozen with a different internal SQL declaration");
        return status(p);
    }
    validate_ids(p,internal,n,"SQL");
    bl_core_validate_history(p);
    require_true(psprintf(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.nodes q WHERE q.graph=$1->>'graph' AND q.id=ANY(%s) AND ("
        "q.body->'write_set_ref'<>'[]'::jsonb OR NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e WHERE e.graph=q.graph AND e.src=q.id AND e.type='DATA_FLOW') OR "
        "EXISTS(SELECT 1 FROM branchlab_g0.edges e WHERE e.graph=q.graph AND e.src=q.id AND e.type<>'DATA_FLOW')))",internal_array),
        p,"invalid internal SQL declaration: require read-only SQL with covered DATA_FLOW-only consumers");
    initStringInfo(&combined); appendStringInfoChar(&combined,'[');
    query("SELECT id FROM branchlab_g0.shared_sets WHERE graph=$1->>'graph' ORDER BY id",p);
    count=SPI_processed; universe_ids=palloc(sizeof(int64)*Max(count,1));
    for (i=0;i<count;i++) universe_ids[i]=pg_strtoint64(cell(i,1));
    for (i=0;i<count;i++)
    {
        int64 refs;
        append_ids(&combined,bl_sets_union_materialize(p,universe_ids[i],&refs));
        references+=refs;
    }
    append_ids(&combined,one(psprintf("SELECT coalesce(jsonb_agg(DISTINCT src ORDER BY src),'[]'::jsonb) FROM branchlab_g0.edges "
        "WHERE graph=$1->>'graph' AND type='READ' AND NOT(dst=ANY(%s))",internal_array),p));
    appendStringInfoChar(&combined,']');
    physical=one(psprintf("SELECT coalesce(array_agg(DISTINCT j.value::bigint ORDER BY j.value::bigint),'{}'::bigint[]) "
                         "FROM jsonb_array_elements_text(%s::jsonb) j(value)",quote_literal_cstr(combined.data)),p);
    logical=logical_records(p);
    writes=one("SELECT coalesce(jsonb_agg(jsonb_build_object('edge_id',id,'source_sql_id',src,'data_node_id',dst) ORDER BY id),'[]'::jsonb) "
               "FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND type='WRITE'",p);
    stats=one(psprintf(
        "SELECT jsonb_build_object('original_read_edge_count',(SELECT count(*) FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND type='READ'),"
        "'original_distinct_read_node_count',(SELECT count(DISTINCT src) FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND type='READ'),"
        "'data_flow_edge_count',(SELECT count(*) FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND type='DATA_FLOW'),"
        "'effective_data_flow_data_reference_count'," INT64_FORMAT ","
        "'required_read_edge_count',(SELECT count(*) FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND type='READ' AND NOT(dst=ANY(%s))),"
        "'required_read_sql_count',(SELECT count(*) FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND kind='SQL' AND NOT(id=ANY(%s))),"
        "'internal_sql_count',%d,'ers_physical_node_count',cardinality(%s::bigint[]),"
        "'logical_dependency_count',(SELECT coalesce(sum(jsonb_array_length(q.body->'logical_dependencies')),0) FROM branchlab_g0.nodes q WHERE graph=$1->>'graph' AND kind='SQL'),"
        "'logical_sql_count',(SELECT count(*) FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND kind='SQL'),"
        "'write_edge_count',(SELECT count(*) FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND type='WRITE'),"
        "'distinct_write_node_count',(SELECT count(DISTINCT dst) FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND type='WRITE'),"
        "'self_produced_read_node_count',(SELECT count(*) FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND kind='Data' "
        "AND id=ANY(%s::bigint[]) AND body->>'producer' IS NOT NULL))",
        references,internal_array,internal_array,n,quote_literal_cstr(physical),quote_literal_cstr(physical)),p);
    query(psprintf("INSERT INTO branchlab_g0.core_graphs VALUES($1->>'graph',%s,%s::bigint[],%s::jsonb,%s::jsonb,%s::jsonb)",
        internal_array,quote_literal_cstr(physical),quote_literal_cstr(logical),quote_literal_cstr(writes),quote_literal_cstr(stats)),p);
    return status(p);
}

static char *
effective_reads(Jsonb *p)
{
    return one(
        "SELECT jsonb_build_object('physical_data_nodes',c.physical_data_nodes,'logical_reads',c.logical_reads,"
        "'write_nodes',(SELECT coalesce(jsonb_agg(d.id ORDER BY d.id),'[]'::jsonb) FROM branchlab_g0.nodes d "
        "WHERE d.graph=c.graph AND EXISTS(SELECT 1 FROM branchlab_g0.edges e WHERE e.graph=c.graph AND e.type='WRITE' AND e.dst=d.id)),"
        "'writes',c.write_set,'self_produced_reads',(SELECT coalesce(jsonb_agg(jsonb_build_object('data_node_id',d.id,"
        "'producer_sql_id',(d.body->>'producer')::bigint) ORDER BY d.id),'[]'::jsonb) FROM branchlab_g0.nodes d "
        "WHERE d.graph=c.graph AND d.id=ANY(c.physical_data_nodes) AND d.body->>'producer' IS NOT NULL),'stats',c.stats) "
        "FROM branchlab_g0.core_graphs c WHERE c.graph=$1->>'graph'",p);
}

static char *
descriptor(Jsonb *p)
{
    return one(
        "SELECT jsonb_build_object('graph',c.graph,'projection','G1-effective-first-hop-v1','frozen',true,'internal_sql_ids',c.internal_sql_ids,"
        "'routing_api','get_affected_routes (first hops only; via_sql is context, not automatic SQL invalidation)',"
        "'nodes',jsonb_build_object('sql_llm_ids',(SELECT coalesce(jsonb_agg(id ORDER BY id),'[]'::jsonb) FROM branchlab_g0.nodes WHERE graph=c.graph AND kind IN ('SQL','LLM')),"
        "'data_ids',(SELECT coalesce(jsonb_agg(id ORDER BY id),'[]'::jsonb) FROM branchlab_g0.nodes d WHERE graph=c.graph AND kind='Data' "
        "AND (id=ANY(c.physical_data_nodes) OR EXISTS(SELECT 1 FROM branchlab_g0.edges e WHERE e.graph=c.graph AND e.type='WRITE' AND e.dst=d.id)))),"
        "'masked_data_flow',(SELECT coalesce(jsonb_agg(jsonb_build_object('type','MASKED_DATA_FLOW','edge_id',e.id,'via_sql_id',e.src,'target_id',e.dst,"
        "'universe_id',u.id,'size',u.size,'hex',encode(x.mask,'hex'),'logical_reads',u.logical_reads) ORDER BY e.id),'[]'::jsonb) "
        "FROM branchlab_g0.edges e JOIN branchlab_g0.edge_effective_sets x ON x.graph=e.graph AND x.edge_id=e.id "
        "JOIN branchlab_g0.shared_sets u ON u.id=x.universe_id AND u.graph=x.graph WHERE e.graph=c.graph AND e.type='DATA_FLOW'),"
        "'required_read',(SELECT coalesce(jsonb_agg(jsonb_build_object('type','REQUIRED_READ','sql_node_id',q.id,'original_read_record_ref',q.id,"
        "'read_edge_count',(SELECT count(*) FROM branchlab_g0.edges e WHERE e.graph=q.graph AND e.type='READ' AND e.dst=q.id)) ORDER BY q.id),'[]'::jsonb) "
        "FROM branchlab_g0.nodes q WHERE q.graph=c.graph AND q.kind='SQL' AND NOT(q.id=ANY(c.internal_sql_ids))),"
        "'logical_reads',c.logical_reads,'writes',c.write_set,"
        "'execution_edges',(SELECT coalesce(jsonb_agg(jsonb_build_object('edge_id',id,'src',src,'dst',dst,'type',type) ORDER BY id),'[]'::jsonb) "
        "FROM branchlab_g0.edges WHERE graph=c.graph AND type IN ('OUTPUT','CONTROL','READ_OWN_WRITE')),'stats',c.stats) "
        "FROM branchlab_g0.core_graphs c WHERE c.graph=$1->>'graph'",p);
}

static char *
physical_routes(Jsonb *p)
{
    int count;
    char *ids=input_ids(p,"data_node_ids",false,&count);
    StringInfoData out;
    uint64 i;
    int64 last_edge=-1;
    BlBitmap bitmap;
    bool first=true;
    validate_ids(p,ids,count,"Data");
    query(psprintf(
        "SELECT * FROM (SELECT d.id data_node_id,e.src via_sql_id,e.dst target_id,e.id edge_id,'MASKED_DATA_FLOW'::text route_type,"
        "p.position,u.size,encode(x.mask,'hex') mask,coalesce(d.body->>'producer','null') producer "
        "FROM branchlab_g0.nodes d JOIN branchlab_g0.set_positions p ON p.graph=d.graph AND p.data_node_id=d.id "
        "JOIN branchlab_g0.edge_effective_sets x ON x.graph=p.graph AND x.universe_id=p.universe_id "
        "JOIN branchlab_g0.shared_sets u ON u.graph=x.graph AND u.id=x.universe_id "
        "JOIN branchlab_g0.edges e ON e.graph=x.graph AND e.id=x.edge_id AND e.src=u.source_sql_id AND e.type='DATA_FLOW' "
        "WHERE d.graph=$1->>'graph' AND d.id=ANY(%s) UNION ALL "
        "SELECT d.id,e.dst,e.dst,e.id,'REQUIRED_READ',NULL,NULL,NULL,coalesce(d.body->>'producer','null') "
        "FROM branchlab_g0.nodes d JOIN branchlab_g0.edges e ON e.graph=d.graph AND e.src=d.id AND e.type='READ' "
        "JOIN branchlab_g0.core_graphs c ON c.graph=e.graph WHERE d.graph=$1->>'graph' AND d.id=ANY(%s) AND NOT(e.dst=ANY(c.internal_sql_ids))) r "
        "ORDER BY edge_id,data_node_id",sql_array(ids),sql_array(ids)),p);
    initStringInfo(&out); appendStringInfoChar(&out,'[');
    for (i=0;i<SPI_processed;i++)
    {
        int64 e=pg_strtoint64(cell(i,4));
        char *type=cell(i,5);
        if (!strcmp(type,"MASKED_DATA_FLOW"))
        {
            if (last_edge!=e)
            {
                bitmap=bl_bitmap_decode(pg_strtoint32(cell(i,7)),cell(i,8));
                last_edge=e;
            }
            if (!bl_bitmap_contains(bitmap,pg_strtoint32(cell(i,6)))) continue;
        }
        appendStringInfo(&out,"%s{\"data_node_id\":%s,\"via_sql_id\":%s,\"target_id\":%s,\"edge_id\":%s,\"route_type\":\"%s\",\"producer_sql_id\":%s}",
            first ? "" : ",",cell(i,1),cell(i,2),cell(i,3),cell(i,4),type,cell(i,9));
        first=false;
    }
    appendStringInfoChar(&out,']');
    return out.data;
}

static char *
logical_routes(Jsonb *p)
{
    int count;
    char *ids=input_ids(p,"sql_node_ids",false,&count);
    validate_ids(p,ids,count,"SQL");
    return one(psprintf(
        "SELECT coalesce(jsonb_agg(jsonb_build_object('sql_node_id',(q->>'sql_node_id')::bigint,'dependencies',q->'dependencies',"
        "'routes',jsonb_build_array(jsonb_build_object('target_id',(q->>'sql_node_id')::bigint,'via_sql_id',(q->>'sql_node_id')::bigint,"
        "'edge_id',NULL,'route_type','LOGICAL_READ_SQL')) || (SELECT coalesce(jsonb_agg(v || jsonb_build_object('route_type','LOGICAL_DATA_FLOW') "
        "ORDER BY (v->>'edge_id')::bigint),'[]'::jsonb) FROM jsonb_array_elements(q->'data_flow_consumers') v)) "
        "ORDER BY (q->>'sql_node_id')::bigint),'[]'::jsonb) FROM branchlab_g0.core_graphs c "
        "CROSS JOIN LATERAL jsonb_array_elements(c.logical_reads) q WHERE c.graph=$1->>'graph' AND (q->>'sql_node_id')::bigint=ANY(%s)",sql_array(ids)),p);
}

bool
bl_core_operation(const char *op)
{
    return !strcmp(op,"build_core_graph") || !strcmp(op,"get_core_graph") || !strcmp(op,"get_effective_read_set") ||
           !strcmp(op,"get_affected_routes") || !strcmp(op,"get_logical_routes");
}

char *
bl_core_call(const char *op,Jsonb *p)
{
    if (!catalog_exists(p)) elog(ERROR,"core graph operations require extension upgrade to 1.2");
    require_true("SELECT sealed FROM branchlab_g0.graphs WHERE id=$1->>'graph'",p,"core graph requires sealed G0");
    if (!strcmp(op,"build_core_graph")) return build(p);
    require_true("SELECT EXISTS(SELECT 1 FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph')",p,"build_core_graph required before G1 queries");
    if (!strcmp(op,"get_affected_routes")) { keys(p,",graph,data_node_ids,"); return physical_routes(p); }
    if (!strcmp(op,"get_logical_routes")) { keys(p,",graph,sql_node_ids,"); return logical_routes(p); }
    keys(p,",graph,");
    if (!strcmp(op,"get_core_graph")) return descriptor(p);
    if (!strcmp(op,"get_effective_read_set")) return effective_reads(p);
    elog(ERROR,"unknown core graph operation");
    return NULL;
}
