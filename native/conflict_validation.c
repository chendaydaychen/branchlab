/* A single explicit RR transaction is the observation boundary. All business
 * tables are read once as session_user; every later stage reads this ephemeral
 * frame. No supplied evidence, state cache, graph writes or commit authority.
 */
#include "postgres.h"
#include "access/xact.h"
#include "catalog/pg_type_d.h"
#include "executor/spi.h"
#include "lib/stringinfo.h"
#include "miscadmin.h"
#include "portability/instr_time.h"
#include "utils/builtins.h"
#include "utils/jsonb.h"
#include "utils/numeric.h"
#include "conflict_validation.h"
#include "execution_helpers.h"
#include "core_graph.h"
#include "semantic_nodes.h"
#include "semantic_graph.h"
#include "private_write_set.h"
#include "frozen_graph_runtime.h"

#define MAX_ROWS 10000
#define MAX_READS 100000
#define MAX_BYTES (64*1024*1024)
#define FETCH_BATCH 256
#define ROW_TOKEN "pg_relation_filenode(t.tableoid)::text || ':' || t.xmin::text || ':' || t.ctid::text"

typedef struct Source
{
    char *name,*pk,*point_where;
    Oid oid;
} Source;

typedef struct IncrementalObservation
{
    char *frame;
    char *inventory;
    char *matches;
    char *static_counts;
    const char *fallback;
    int requested, found, cells, physical_queries, logical_queries, matching_rows;
    int projected_bytes, key_scans;
    double plan_ms, key_scan_ms, fetch_ms, range_ms;
} IncrementalObservation;

typedef struct Observation
{
    int64 id;
    Jsonb *value;
} Observation;

static void
query(const char *sql,Jsonb *p)
{
    Oid type=JSONBOID;
    Datum value=JsonbPGetDatum(p);
    if (SPI_execute_with_args(sql,1,&type,&value,NULL,true,0)<0) elog(ERROR,"conflict validation SPI failure");
}

static char *
cell(uint64 row,int col)
{
    char *s=SPI_getvalue(SPI_tuptable->vals[row],SPI_tuptable->tupdesc,col);
    if (!s) elog(ERROR,"NULL validation metadata");
    return pstrdup(s);
}

static char *
one(const char *sql,Jsonb *p)
{
    query(sql,p);
    if (SPI_processed!=1) elog(ERROR,"validation metadata missing");
    return cell(0,1);
}

static void
require_true(const char *sql,Jsonb *p,const char *message)
{
    if (strcmp(one(sql,p),"t")) elog(ERROR,"%s",message);
}

static Jsonb *
parse(const char *s)
{
    return DatumGetJsonbP(DirectFunctionCall1(jsonb_in,CStringGetDatum(s)));
}

static JsonbValue *
get(Jsonb *j,const char *key)
{
    JsonbValue k,*v;
    k.type=jbvString; k.val.string.val=(char *)key; k.val.string.len=strlen(key);
    v=findJsonbValueFromContainer(&j->root,JB_FOBJECT,&k);
    if (!v) elog(ERROR,"missing validation metadata field: %s",key);
    return v;
}

static char *
json(JsonbValue *v)
{
    return JsonbToCString(NULL,&JsonbValueToJsonb(v)->root,0);
}

static char *
string(JsonbValue *v)
{
    if (v->type!=jbvString) elog(ERROR,"validation string required");
    return pnstrdup(v->val.string.val,v->val.string.len);
}

static int64
integer(JsonbValue *v)
{
    if (v->type!=jbvNumeric) elog(ERROR,"validation integer required");
    return pg_strtoint64(DatumGetCString(DirectFunctionCall1(numeric_out,NumericGetDatum(v->val.numeric))));
}

static Jsonb *
object(JsonbValue *v)
{
    Jsonb *j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_OBJECT(j)) elog(ERROR,"validation object required");
    return j;
}

static Jsonb *
payload(Jsonb *p,const char *fields)
{
    return parse(psprintf("{\"graph\":%s,%s}",json(get(p,"graph")),fields));
}

static void
bounded(Size size)
{
    if (size>MAX_BYTES) elog(ERROR,"validation frame/report exceeds 64 MiB; no truncation");
}

static double
elapsed(instr_time *start)
{
    instr_time end;
    double ms;
    INSTR_TIME_SET_CURRENT(end); INSTR_TIME_SUBTRACT(end,*start);
    ms=INSTR_TIME_GET_MILLISEC(end); INSTR_TIME_SET_CURRENT(*start);
    return ms;
}

static Source *
lock_sources(Jsonb *p, bool staged, bool incremental, int *table_count)
{
    Source *sources;
    uint64 i,n;
    query(psprintf("SELECT r.relid::bigint FROM branchlab_g0.relations r WHERE r.graph=$1->>'graph' AND ("
        "EXISTS(SELECT 1 FROM branchlab_g0.nodes q CROSS JOIN LATERAL jsonb_array_elements(q.body->'logical_dependencies') d "
        "WHERE q.graph=r.graph AND q.kind='SQL' AND (d->>'table_id')::oid=r.relid) OR EXISTS("
        "SELECT 1 FROM branchlab_g0.nodes d JOIN branchlab_g0.edges e ON e.graph=d.graph AND e.src=d.id AND e.type='READ' "
        "WHERE d.graph=r.graph AND d.kind='Data' AND (d.body->>'table_id')::oid=r.relid) %s) ORDER BY r.relid",
        incremental ? "OR EXISTS(SELECT 1 FROM branchlab_g0.private_write_set w WHERE w.graph=r.graph AND w.relid=r.relid)" : ""),p);
    n=SPI_processed; *table_count=(int)n;
    sources=palloc0(sizeof(Source)*Max(n,1));
    for (i=0;i<n;i++) sources[i].oid=(Oid)pg_strtoint64(cell(i,1));
    /* Lock every relevant table first, in OID order, then read any business row. */
    for (i=0;i<n;i++)
    {
        char *oid,*name=one(psprintf("SELECT format('%%I.%%I',n.nspname,c.relname) FROM pg_class c "
            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.oid=%u::oid",sources[i].oid),p);
        Jsonb *q=payload(p,psprintf("\"relation\":%s",json(&(JsonbValue){.type=jbvString,.val.string={.val=name,.len=(int)strlen(name)}})));
        sources[i].name=bl_g0_validate_current_relation(q,&sources[i].pk,&oid);
        if ((Oid)pg_strtoint64(oid)!=sources[i].oid) elog(ERROR,"registered relation was replaced");
        sources[i].point_where=bl_point_predicate(p,oid,true);
        if (staged && bl_pws_has_table(p,sources[i].oid)) bl_pws_validate_target(p,oid);
    }
    return sources;
}

static void
check_keys(Jsonb *p, const char *frame)
{
    require_true("WITH f AS (SELECT x FROM jsonb_array_elements($1->'frame') x) SELECT "
        "(SELECT count(*) FROM f)=(SELECT count(*) FROM (SELECT DISTINCT x->'table_id',x->'row_id' FROM f) s) AND NOT EXISTS("
        "SELECT 1 FROM f JOIN branchlab_g0.relations r ON r.graph=$1->>'graph' AND r.relid=(x->>'table_id')::oid "
        "CROSS JOIN LATERAL jsonb_each(x->'row_id') k CROSS JOIN LATERAL jsonb_array_elements(r.signature) a "
        "WHERE a->>1=k.key AND (k.value='null'::jsonb OR (a->>2)::int IN (20,21,23,1700) AND jsonb_typeof(k.value)<>'number'))",
        payload(p,psprintf("\"frame\":%s",frame)),"ambiguous or unsupported current primary key");
}

static char *
collect_frame(Jsonb *p, Source *sources, int n, int *row_count)
{
    int i;
    StringInfoData out;
    *row_count=0;
    initStringInfo(&out); appendStringInfoChar(&out,'[');
    for (i=0;i<n;i++)
    {
        uint64 row;
        bl_g0_run_source(psprintf("SELECT (SELECT jsonb_object_agg(k,to_jsonb(t.*)->k) FROM unnest(%s::text[]) k),"
            "to_jsonb(t.*),pg_relation_filenode(t.tableoid)::text || ':' || t.xmin::text || ':' || t.ctid::text "
            "FROM ONLY %s t%s ORDER BY 1 LIMIT %d",quote_literal_cstr(sources[i].pk),sources[i].name,
            sources[i].point_where,MAX_ROWS+1),p,true);
        if (SPI_processed>MAX_ROWS) elog(ERROR,"validation supports at most 10000 visible rows per table; no truncation");
        *row_count+=(int)SPI_processed;
        for (row=0;row<SPI_processed;row++)
        {
            char *version=cell(row,3);
            appendStringInfo(&out,"%s{\"table_id\":%u,\"row_id\":%s,\"value\":%s,\"version_ref\":%s}",
                out.len>1 ? "," : "",sources[i].oid,cell(row,1),cell(row,2),
                json(&(JsonbValue){.type=jbvString,.val.string={.val=version,.len=(int)strlen(version)}}));
            bounded(out.len);
        }
    }
    appendStringInfoChar(&out,']');
    check_keys(p,out.data);
    return out.data;
}

/* Audit the sparse selector against frozen routes and against the actual READ
 * identities. Count the raw set independently of the projected values. */
static char *
incremental_counts(Jsonb *p)
{
    return one(
        "WITH c AS (SELECT * FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph'),"
        "effective AS MATERIALIZED (SELECT unnest(c.physical_data_nodes) id FROM c),"
        "read_ids AS MATERIALIZED (SELECT DISTINCT src FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND type='READ'),"
        "r AS MATERIALIZED (SELECT n.id,n.body->'table_id' rel,n.body->'row_id' pk,"
        "n.body->'version_ref' version,n.body->>'column_id' col,n.body->>'producer' IS NOT NULL own,"
        "e.id IS NOT NULL effective,a.v IS NOT NULL valid "
        "FROM c CROSS JOIN read_ids rd CROSS JOIN LATERAL (SELECT id,graph,kind,body FROM branchlab_g0.nodes WHERE id=rd.src OFFSET 0) n "
        "LEFT JOIN effective e ON e.id=n.id "
        "LEFT JOIN branchlab_g0.relations t ON t.graph=c.graph AND t.relid=(n.body->>'table_id')::oid "
        "LEFT JOIN LATERAL (SELECT v FROM jsonb_array_elements(t.signature) v WHERE v->>1=n.body->>'column_id') a ON true "
        "WHERE n.graph=c.graph AND n.kind='Data' "
        "LIMIT 100001),"
        "expected AS (SELECT e.src id FROM c JOIN branchlab_g0.edges e ON e.graph=c.graph AND e.type='READ' "
        "WHERE NOT(e.dst=ANY(c.internal_sql_ids)) UNION "
        "SELECT s.data_node_id FROM c JOIN branchlab_g0.edge_effective_sets e ON e.graph=c.graph "
        "JOIN branchlab_g0.set_positions s ON s.graph=e.graph AND s.universe_id=e.universe_id "
        "WHERE get_bit(e.mask,s.position)=1),"
        "counts AS (SELECT count(*) n,count(*) FILTER(WHERE own) own,count(*) FILTER(WHERE NOT own) ext,"
        "count(*) FILTER(WHERE effective AND NOT own) retained,"
        "count(DISTINCT (rel,pk,version)) versions,count(DISTINCT (rel,pk,version)) FILTER(WHERE NOT own) ext_versions,"
        "count(*) FILTER(WHERE effective AND valid) verified FROM r) "
        "SELECT jsonb_build_object('original_read_data_node_count',n,'external_read_data_node_count',ext,"
        "'own_read_data_node_count',own,'effective_external_read_count',retained,"
        "'historical_row_version_count',versions,'external_historical_row_version_count',ext_versions) "
        "FROM counts,c WHERE n<=100000 AND verified=cardinality(c.physical_data_nodes) "
        "AND c.physical_data_nodes=ARRAY(SELECT id FROM expected ORDER BY id) "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.semantic_nodes s "
        "CROSS JOIN LATERAL jsonb_array_elements(s.definition->'bindings') b "
        "LEFT JOIN r ON r.id=(b->>'data_node_id')::bigint "
        "WHERE s.graph=c.graph AND (r.effective IS DISTINCT FROM true OR r.own "
        "OR r.rel IS DISTINCT FROM b->'table_id' OR r.pk IS DISTINCT FROM b->'row_id' "
        "OR r.col IS DISTINCT FROM b->>'column_id' OR r.version IS DISTINCT FROM b->'historical_version_ref')) "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.semantic_route_coverage v WHERE v.graph=c.graph "
        "AND NOT(v.data_node_id=ANY(c.physical_data_nodes)))",p);
}

/* Identifier lists come from locked catalog columns. Values are bound as JSONB. */
static char *
projection(Jsonb *columns)
{
    StringInfoData out;
    int i;

    if (!JB_ROOT_COUNT(columns))
        return "'{}'::jsonb";
    initStringInfo(&out);
    appendStringInfoString(&out,"(SELECT jsonb_object_agg(c.name,c.value) FROM (VALUES ");
    for (i=0;i<JB_ROOT_COUNT(columns);i++)
    {
        char *col=string(getIthJsonbValueFromContainer(&columns->root,i));
        appendStringInfo(&out,"%s(%s::text,to_jsonb(t.%s))",i ? "," : "",
                         quote_literal_cstr(col),quote_identifier(col));
    }
    appendStringInfoString(&out,") c(name,value))");
    return out.data;
}

static const char *
pk_type(int64 oid)
{
    switch (oid)
    {
        case INT2OID: return "pg_catalog.int2";
        case INT4OID: return "pg_catalog.int4";
        case INT8OID: return "pg_catalog.int8";
        case NUMERICOID: return "pg_catalog.numeric";
        case BOOLOID: return "pg_catalog.bool";
        case TEXTOID: return "pg_catalog.text";
        case VARCHAROID: return "pg_catalog.varchar";
        default: elog(ERROR,"unsupported incremental primary-key type");
    }
    return NULL;
}

static Jsonb *
typed_source(Jsonb *p, const Source *source)
{
    bl_g0_run_current_catalog(psprintf(
        "SELECT jsonb_agg(jsonb_build_array(a.attname,a.atttypid::bigint) ORDER BY k.ord) "
        "FROM pg_index i JOIN pg_class x ON x.oid=i.indexrelid JOIN pg_am m ON m.oid=x.relam "
        "CROSS JOIN LATERAL unnest(i.indkey,i.indclass,i.indcollation) WITH ORDINALITY k(num,opc,coll,ord) "
        "JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.num "
        "JOIN pg_opclass o ON o.oid=k.opc "
        "WHERE i.indrelid=%u AND i.indisprimary AND i.indisvalid AND i.indisready AND i.indimmediate "
        "AND m.amname='btree' AND k.ord<=i.indnkeyatts "
        "HAVING bool_and(o.opcdefault AND k.coll=a.attcollation) "
        "AND count(*)=cardinality(%s::text[])",source->oid,quote_literal_cstr(source->pk)),p);
    return SPI_processed==1 ? parse(cell(0,1)) : NULL;
}

static void
append_observed_row(StringInfo out, Oid oid, const char *key,
                    const char *value, const char *version)
{
    appendStringInfo(out,"%s{\"table_id\":%u,\"row_id\":%s",
                     out->len>1 ? "," : "",oid,key);
    if (version)
        appendStringInfo(out,",\"value\":%s,\"version_ref\":%s",value,version);
    appendStringInfoChar(out,'}');
    bounded(out->len);
}

static const char *
static_selector(FrozenUse *frozen, unsigned slot, Oid relid, const char *sql, Jsonb *p)
{
    const char *saved=bl_frozen_static(frozen,slot,relid,NULL);
    const char *result;

    if (saved)
    {
#ifdef BRANCHLAB_FROZEN_COMPARE
        if (strcmp(saved,one(sql,p)))
            elog(ERROR,"frozen selector differs from reference");
#endif
        return saved;
    }
    result=one(sql,p);
    bounded(strlen(result));
    frozen->selectors++;
    return bl_frozen_static(frozen,slot,relid,result);
}

static void
fetch_effective(Jsonb *p, const Source *source, Jsonb *types, const char *key_sql,
                StringInfo frame, IncrementalObservation *obs, FrozenUse *frozen)
{
    Jsonb *plan,*keys,*columns;
    StringInfoData definitions, equality, converted;
    char *projected;
    int i, start, nkeys, ncols;

    const char *selector=static_selector(frozen,2,source->oid,psprintf(
        "WITH reads AS MATERIALIZED (SELECT n.body->'row_id' key,n.body->>'column_id' col "
        "FROM branchlab_g0.core_graphs c CROSS JOIN LATERAL unnest(c.physical_data_nodes) e(id) "
        "JOIN branchlab_g0.nodes n ON n.graph=c.graph AND n.id=e.id "
        "WHERE c.graph=$1->>'graph' AND (n.body->>'table_id')::oid=%u AND n.body->>'producer' IS NULL) "
        "SELECT jsonb_build_object('keys',(SELECT coalesce(jsonb_agg(DISTINCT key ORDER BY key),'[]') FROM reads),"
        "'columns',(SELECT coalesce(jsonb_agg(DISTINCT col ORDER BY col),'[]') FROM reads))",source->oid),p);

    plan=parse(one(psprintf(
        "WITH wanted AS (SELECT key,true body FROM jsonb_array_elements($1->'selector'->'keys') key UNION ALL "
        "SELECT row_id,false FROM branchlab_g0.private_write_set WHERE graph=$1->>'graph' AND relid=%u),"
        "unique_keys AS (SELECT key,bool_or(body) body FROM wanted GROUP BY key) "
        "SELECT jsonb_build_object('keys',(SELECT coalesce(jsonb_agg(jsonb_build_object('key',key,'body',body) ORDER BY key),'[]') FROM unique_keys),"
        "'columns',$1->'selector'->'columns')",
        source->oid),payload(p,psprintf("\"selector\":%s",selector))));
    bounded(VARSIZE_ANY(plan));
    keys=JsonbValueToJsonb(get(plan,"keys"));
    columns=JsonbValueToJsonb(get(plan,"columns"));
    nkeys=JB_ROOT_COUNT(keys);
    ncols=JB_ROOT_COUNT(columns);
    obs->requested+=nkeys;
    if (!nkeys)
        return;
    projected=projection(columns);
    initStringInfo(&definitions);
    initStringInfo(&equality);
    initStringInfo(&converted);
    for (i=0;i<JB_ROOT_COUNT(types);i++)
    {
        Jsonb *entry=JsonbValueToJsonb(getIthJsonbValueFromContainer(&types->root,i));
        char *col=string(getIthJsonbValueFromContainer(&entry->root,0));
        const char *ident=quote_identifier(col);
        appendStringInfo(&definitions,"%s%s %s",i ? "," : "",ident,
            pk_type(integer(getIthJsonbValueFromContainer(&entry->root,1))));
        appendStringInfo(&equality,"%st.%s=k.%s",i ? " AND " : "",ident,ident);
        appendStringInfo(&converted,"%s(%s::text,to_jsonb(k.%s))",i ? "," : "",quote_literal_cstr(col),ident);
    }
    for (start=0;start<nkeys;start+=FETCH_BATCH)
    {
        StringInfoData batch;
        uint64 row;
        int end=Min(nkeys,start+FETCH_BATCH);

        CHECK_FOR_INTERRUPTS();
        initStringInfo(&batch);
        appendStringInfoChar(&batch,'[');
        for (i=start;i<end;i++)
        {
            appendStringInfo(&batch,"%s%s",i>start ? "," : "",json(getIthJsonbValueFromContainer(&keys->root,i)));
            bounded(batch.len);
        }
        appendStringInfoChar(&batch,']');
        bl_g0_run_source(psprintf(
            "SELECT (req->'key')=(SELECT jsonb_object_agg(c.name,c.value) FROM (VALUES %s) c(name,value)),"
            "t.tableoid IS NOT NULL, CASE WHEN t.tableoid IS NOT NULL THEN (req->'key')=%s ELSE true END,"
            "CASE WHEN t.tableoid IS NOT NULL THEN %s::text ELSE 'null' END,"
            "CASE WHEN t.tableoid IS NOT NULL AND (req->>'body')::bool THEN %s ELSE '{}'::jsonb END,"
            "coalesce(to_jsonb(" ROW_TOKEN ")::text,'null'), (req->>'body')::bool "
            "FROM jsonb_array_elements($1->'batch') WITH ORDINALITY j(req,ord) "
            "CROSS JOIN LATERAL jsonb_to_record(req->'key') AS k(%s) "
            "LEFT JOIN ONLY %s t ON %s ORDER BY ord",
            converted.data,key_sql,key_sql,projected,definitions.data,source->name,equality.data),
            payload(p,psprintf("\"batch\":%s",batch.data)),true);
        obs->physical_queries++;
        if (SPI_processed!=end-start)
            elog(ERROR,"ambiguous incremental primary-key lookup");
        for (row=0;row<SPI_processed;row++)
        {
            char *value,*key;
            bool body;

            if (strcmp(cell(row,1),"t") || strcmp(cell(row,3),"t"))
                elog(ERROR,"incremental key does not round trip through its PostgreSQL type");
            if (strcmp(cell(row,2),"t"))
                continue;
            key=cell(row,4);
            value=cell(row,5);
            body=!strcmp(cell(row,7),"t");
            obs->found++;
            obs->cells+=JB_ROOT_COUNT(types)+(body ? ncols : 0);
            obs->projected_bytes+=strlen(key)+strlen(value);
            append_observed_row(frame,source->oid,key,value,cell(row,6));
        }
        SPI_freetuptable(SPI_tuptable);
    }
}

static void
collect_ranges(Jsonb *p, const Source *source, const char *key_sql,
               StringInfo matches, IncrementalObservation *obs, FrozenUse *frozen)
{
    Jsonb *ranges=parse(static_selector(frozen,3,source->oid,psprintf(
        "WITH r AS (SELECT signature FROM branchlab_g0.relations WHERE graph=$1->>'graph' AND relid=%u),"
        "d AS (SELECT DISTINCT coalesce(dep->'filter','{}') AS filter,coalesce(dep->'predicates','[]') AS predicates "
        "FROM branchlab_g0.nodes q CROSS JOIN LATERAL jsonb_array_elements(q.body->'logical_dependencies') dep "
        "WHERE q.graph=$1->>'graph' AND q.kind='SQL' AND dep->>'kind'='visible_relation_range' "
        "AND (dep->>'table_id')::oid=%u AND jsonb_array_length(q.body->'write_set_ref')=0) "
        "SELECT coalesce(jsonb_agg(jsonb_build_object('filter',filter,'predicates',predicates,'columns',cols) "
        "ORDER BY filter,predicates),'[]') FROM d,r CROSS JOIN LATERAL (SELECT "
        "coalesce(jsonb_agg(a->1 ORDER BY a->>1),'[]') cols,bool_and((a->>2)::int IN (20,21,23,1700,16,25,1043)) supported "
        "FROM jsonb_array_elements(r.signature) a WHERE filter ? (a->>1) OR EXISTS("
        "SELECT 1 FROM jsonb_array_elements(predicates) v WHERE v->>'column'=a->>1)) c "
        "WHERE (filter<>'{}' OR predicates<>'[]') AND coalesce(supported,true)",source->oid,source->oid),p));
    int i;
    bounded(VARSIZE_ANY(ranges));
    for (i=0;i<JB_ROOT_COUNT(ranges);i++)
    {
        Jsonb *range=object(getIthJsonbValueFromContainer(&ranges->root,i));
        char *match=bl_g0_match_expression(projection(JsonbValueToJsonb(get(range,"columns"))),
                                           "$1->'filter'","$1->'predicates'");
        StringInfoData keys;
        uint64 row;

        CHECK_FOR_INTERRUPTS();
        initStringInfo(&keys);
        appendStringInfoChar(&keys,'[');
        bl_g0_run_source(psprintf("SELECT %s FROM ONLY %s t WHERE %s ORDER BY 1 LIMIT %d",
                                  key_sql,source->name,match,MAX_ROWS+1),range,true);
        if (SPI_processed>MAX_ROWS)
            elog(ERROR,"logical range exceeds 10000 visible rows");
        obs->logical_queries++;
        obs->matching_rows+=SPI_processed;
        for (row=0;row<SPI_processed;row++)
        {
            appendStringInfo(&keys,"%s%s",row ? "," : "",cell(row,1));
            bounded(keys.len);
        }
        SPI_freetuptable(SPI_tuptable);
        appendStringInfoChar(&keys,']');
        appendStringInfo(matches,"%s{\"table_id\":%u,\"filter\":%s,\"predicates\":%s,\"keys\":%s}",
                         matches->len>1 ? "," : "",source->oid,json(get(range,"filter")),
                         json(get(range,"predicates")),keys.data);
        bounded(matches->len);
    }
}

static void
observe_incremental(Jsonb *p, Source *sources, int n, int *rows, IncrementalObservation *obs,
                    FrozenUse *frozen)
{
    StringInfoData inventory,frame,matches;
    Jsonb **types=palloc0(sizeof(Jsonb *)*Max(n,1));
    char **keys=palloc0(sizeof(char *)*Max(n,1));
    instr_time phase;
    int i;

    for (i=0;i<n;i++)
        if (*sources[i].point_where)
        {
            /* The complete scoped frame also serves the replay audit. */
            obs->fallback="registered_point_scope";
            return;
        }

    INSTR_TIME_SET_CURRENT(phase);
    {
        const char *counts=bl_frozen_static(frozen,1,InvalidOid,NULL);

        if (!counts)
        {
            counts=incremental_counts(p);
            frozen->selectors++;
            bl_frozen_static(frozen,1,InvalidOid,counts);
        }
#ifdef BRANCHLAB_FROZEN_COMPARE
        else if (strcmp(counts,incremental_counts(p)))
            elog(ERROR,"frozen ERS counts differ from reference");
#endif
        obs->static_counts=(char *)counts;
    }
    {
        Jsonb *counts=parse(obs->static_counts);
        int64 external=integer(get(counts,"external_read_data_node_count"));
        int64 effective=integer(get(counts,"effective_external_read_count"));

        /* Dense large frames were slower in the paired WSL benchmark. Keep
         * smaller dense graphs on the bounded fetch path (including tests). */
        if (external>=1024 && effective==external)
        {
            obs->fallback="dense_effective_external_reads";
            bl_frozen_finish_selectors(frozen);
            return;
        }
    }
    for (i=0;i<n;i++)
    {
        StringInfoData columns;
        int k;

        types[i]=typed_source(p,&sources[i]);
        if (!types[i])
        {
            obs->fallback="primary_key_index_shape";
            return;
        }
        initStringInfo(&columns);
        appendStringInfoChar(&columns,'[');
        for (k=0;k<JB_ROOT_COUNT(types[i]);k++)
        {
            Jsonb *entry=JsonbValueToJsonb(getIthJsonbValueFromContainer(&types[i]->root,k));
            appendStringInfo(&columns,"%s%s",k ? "," : "",json(getIthJsonbValueFromContainer(&entry->root,0)));
        }
        appendStringInfoChar(&columns,']');
        keys[i]=projection(parse(columns.data));
    }
    obs->plan_ms=elapsed(&phase);
    initStringInfo(&inventory);
    initStringInfo(&frame);
    initStringInfo(&matches);
    appendStringInfoChar(&inventory,'[');
    appendStringInfoChar(&frame,'[');
    appendStringInfoChar(&matches,'[');
    *rows=0;
    for (i=0;i<n;i++)
    {
        uint64 row;

        CHECK_FOR_INTERRUPTS();
        bl_g0_run_source(psprintf("SELECT %s FROM ONLY %s t ORDER BY 1 LIMIT %d",
                                  keys[i],sources[i].name,MAX_ROWS+1),p,true);
        if (SPI_processed>MAX_ROWS)
            elog(ERROR,"validation supports at most 10000 visible rows per table; no truncation");
        *rows+=SPI_processed;
        obs->key_scans++;
        for (row=0;row<SPI_processed;row++)
            append_observed_row(&inventory,sources[i].oid,cell(row,1),NULL,NULL);
        SPI_freetuptable(SPI_tuptable);
    }
    appendStringInfoChar(&inventory,']');
    check_keys(p,inventory.data);
    obs->key_scan_ms=elapsed(&phase);
    for (i=0;i<n;i++)
        fetch_effective(p,&sources[i],types[i],keys[i],&frame,obs,frozen);
    appendStringInfoChar(&frame,']');
    require_true(
        "WITH expected AS (SELECT (n.body->>'table_id')::oid rel,n.body->'row_id' key,n.body->>'column_id' col "
        "FROM branchlab_g0.core_graphs c CROSS JOIN LATERAL unnest(c.physical_data_nodes) e(id) "
        "JOIN branchlab_g0.nodes n ON n.graph=c.graph AND n.id=e.id "
        "WHERE c.graph=$1->>'graph' AND n.body->>'producer' IS NULL UNION ALL "
        "SELECT relid,row_id,NULL FROM branchlab_g0.private_write_set WHERE graph=$1->>'graph'), "
        "actual AS MATERIALIZED (SELECT * FROM jsonb_to_recordset($1->'frame') f(table_id oid,row_id jsonb,value jsonb,version_ref text)),"
        "present AS (SELECT e.* FROM expected e JOIN jsonb_to_recordset($1->'keys') k(table_id oid,row_id jsonb) "
        "ON k.table_id=e.rel AND k.row_id=e.key) "
        "SELECT NOT EXISTS(SELECT 1 FROM present e LEFT JOIN actual a ON a.table_id=e.rel AND a.row_id=e.key "
        "WHERE a.version_ref IS NULL OR (e.col IS NOT NULL AND NOT(a.value ? e.col))) "
        "AND NOT EXISTS((SELECT table_id,row_id FROM actual) EXCEPT (SELECT rel,key FROM present))",
        payload(p,psprintf("\"frame\":%s,\"keys\":%s",frame.data,inventory.data)),
        "incremental physical observation coverage mismatch");
    obs->fetch_ms=elapsed(&phase);
    for (i=0;i<n;i++)
        collect_ranges(p,&sources[i],keys[i],&matches,obs,frozen);
    appendStringInfoChar(&matches,']');
    obs->range_ms=elapsed(&phase);
    bounded((Size)inventory.len+frame.len+matches.len);
    obs->inventory=inventory.data;
    obs->frame=frame.data;
    obs->matches=matches.data;
    bl_frozen_finish_selectors(frozen);
}

static char *
physical_observations_sql(Jsonb *p,bool staged,bool incremental,bool by_id)
{
    return one(psprintf(
        "WITH f AS MATERIALIZED (SELECT * FROM jsonb_to_recordset($1->'frame') AS "
        "x(table_id oid,row_id jsonb,value jsonb,version_ref text)), "
        "reads AS MATERIALIZED (SELECT src,jsonb_agg(dst ORDER BY dst) sql_ids FROM branchlab_g0.edges "
        "WHERE graph=$1->>'graph' AND type='READ' GROUP BY src),"
        "h AS MATERIALIZED (SELECT n.id,n.body b,n.body->>'producer' IS NOT NULL own,"
        "n.id=ANY(c.physical_data_nodes) in_ers,(a->>2)::int type_oid,"
        "rd.sql_ids "
        "%s "
        "JOIN branchlab_g0.relations r ON r.graph=n.graph AND r.relid=(n.body->>'table_id')::oid "
        "CROSS JOIN LATERAL jsonb_array_elements(r.signature) a "
        "WHERE n.graph=$1->>'graph' AND n.kind='Data' AND a->>1=n.body->>'column_id' "
        "AND c.graph=n.graph "
        "%s ORDER BY n.id LIMIT 100001), "
        "joined AS (SELECT h.*,%s current_version,%s current_value,"
        "%s missing FROM h LEFT JOIN f ON f.table_id=(b->>'table_id')::oid AND f.row_id=b->'row_id' %s), "
        "typed AS (SELECT *,NOT missing AND current_value IS NOT NULL AND b ? 'value_ref' "
        "AND type_oid IN (20,21,23,1700,16,25,1043) "
        "AND (b->'value_ref'='null'::jsonb OR jsonb_typeof(b->'value_ref')=CASE "
        "WHEN type_oid IN (20,21,23,1700) THEN 'number' WHEN type_oid=16 THEN 'boolean' ELSE 'string' END) "
        "AND (current_value='null'::jsonb OR jsonb_typeof(current_value)=CASE "
        "WHEN type_oid IN (20,21,23,1700) THEN 'number' WHEN type_oid=16 THEN 'boolean' ELSE 'string' END) comparable FROM joined), "
        "observed AS (SELECT *,comparable AND b->'value_ref' IS DISTINCT FROM current_value changed,"
        "(coalesce(b->>'version_source','physical')<>'private_intent' AND (b->>'version_ref' IS NULL OR NOT (b->>'version_ref' ~ '^[0-9]+:[0-9]+:\\([0-9]+,[0-9]+\\)$') OR "
        "comparable AND b->>'version_ref'=current_version AND b->'value_ref' IS DISTINCT FROM current_value)) anomaly FROM typed) "
        "SELECT coalesce(jsonb_agg(jsonb_build_object('data_node_id',id,'table_id',b->'table_id','row_id',b->'row_id',"
        "'column_id',b->'column_id','historical_version_ref',b->'version_ref','current_version_ref',current_version,"
        "'historical_value',b->'value_ref','current_value',current_value,'type_oid',type_oid,'read_sql_ids',sql_ids,"
        "'producer_sql_id',b->'producer','own',own,'in_ers',in_ers,'changed',NOT own AND changed,"
        "'unverifiable',NOT own AND (missing OR NOT comparable OR anomaly),"
        "'version_changed',NOT own AND (missing OR b->>'version_ref' IS DISTINCT FROM current_version),"
        "'anomaly',anomaly,'status',CASE WHEN own THEN 'OWN_READ_UNRESOLVED' WHEN missing THEN 'MISSING' "
        "WHEN NOT comparable OR anomaly THEN 'UNVERIFIABLE' ELSE 'PRESENT' END,"
        "'reason',CASE WHEN own THEN 'self_produced_read' WHEN missing THEN 'current_row_missing' "
        "WHEN anomaly THEN 'version_value_inconsistency' WHEN NOT comparable THEN 'unsupported_or_non_finite_value' ELSE 'comparable' END) %s "
        "ORDER BY id),'[]'::jsonb) FROM observed",
        by_id ? "FROM (SELECT * FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph') c CROSS JOIN LATERAL unnest(c.physical_data_nodes) ids(id) "
        "CROSS JOIN LATERAL (SELECT id,graph,kind,body FROM branchlab_g0.nodes WHERE id=ids.id OFFSET 0) n "
        "JOIN reads rd ON rd.src=n.id" :
        "FROM (SELECT * FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph') c CROSS JOIN reads rd "
        "CROSS JOIN LATERAL (SELECT id,graph,kind,body FROM branchlab_g0.nodes WHERE id=rd.src OFFSET 0) n",
        incremental && !by_id ? "AND n.id=ANY(c.physical_data_nodes)" : "",
        staged ? "CASE WHEN h.own THEN w.intent_version_ref ELSE f.version_ref END" : "f.version_ref",
        staged ? "CASE WHEN h.own THEN w.row_value->(b->>'column_id') ELSE f.value->(b->>'column_id') END" : "f.value->(b->>'column_id')",
        staged ? "CASE WHEN h.own THEN w.intent_id IS NULL ELSE f.table_id IS NULL END" : "f.table_id IS NULL",
        staged ? "LEFT JOIN branchlab_g0.private_write_set w ON w.graph=$1->>'graph' AND w.intent_id::text=b->>'intent_id'" : "",
        staged ? "|| jsonb_build_object('version_source',coalesce(b->>'version_source','physical'),'intent_id',b->'intent_id')" : ""),p);
}

static char *
physical_observations(Jsonb *p,bool staged,bool incremental)
{
    char *result=physical_observations_sql(p,staged,incremental,incremental);

#ifdef BRANCHLAB_FROZEN_COMPARE
    if (incremental && strcmp(result,physical_observations_sql(p,staged,true,false)))
        elog(ERROR,"sparse physical observations differ from the original SQL");
#endif
    return result;
}

static char *
filter_observations(Jsonb *p)
{
    return one(
        "WITH o AS MATERIALIZED (SELECT x,(x->>'data_node_id')::bigint id,(x->>'changed')::bool changed,"
        "(x->>'unverifiable')::bool u,(x->>'in_ers')::bool effective,(x->>'own')::bool own "
        "FROM jsonb_array_elements($1->'observations') x) "
        "SELECT jsonb_build_object('changed_data_node_ids',coalesce(jsonb_agg(id ORDER BY id) FILTER(WHERE changed),'[]'::jsonb),"
        "'unverifiable_data_node_ids',coalesce(jsonb_agg(id ORDER BY id) FILTER(WHERE u),'[]'::jsonb),"
        "'effective_changed_data_node_ids',coalesce(jsonb_agg(id ORDER BY id) FILTER(WHERE changed AND effective),'[]'::jsonb),"
        "'effective_unverifiable_data_node_ids',coalesce(jsonb_agg(id ORDER BY id) FILTER(WHERE u AND effective),'[]'::jsonb),"
        "'pruned_changed_data_node_ids',coalesce(jsonb_agg(id ORDER BY id) FILTER(WHERE changed AND NOT effective),'[]'::jsonb),"
        "'trigger_ids',coalesce(jsonb_agg(id ORDER BY id) FILTER(WHERE (changed OR u) AND effective),'[]'::jsonb),"
        "'own_read_obligations',coalesce(jsonb_agg(x ORDER BY id) FILTER(WHERE own AND effective),'[]'::jsonb),"
        "'unverifiable_observations',coalesce(jsonb_agg(x ORDER BY id) FILTER(WHERE u),'[]'::jsonb),"
        "'physical_stats',jsonb_build_object('original_read_data_node_count',count(*),'external_read_data_node_count',count(*) FILTER(WHERE NOT own),"
        "'own_read_data_node_count',count(*) FILTER(WHERE own),'effective_own_read_count',count(*) FILTER(WHERE own AND effective),"
        "'historical_row_version_count',count(DISTINCT (x->'table_id',x->'row_id',x->'historical_version_ref')),"
        "'external_historical_row_version_count',count(DISTINCT (x->'table_id',x->'row_id',x->'historical_version_ref')) FILTER(WHERE NOT own),"
        "'changed_count',count(*) FILTER(WHERE changed),'unverifiable_count',count(*) FILTER(WHERE u),"
        "'effective_changed_count',count(*) FILTER(WHERE changed AND effective),'effective_unverifiable_count',count(*) FILTER(WHERE u AND effective),"
        "'pruned_changed_count',count(*) FILTER(WHERE changed AND NOT effective))) FROM o",p);
}

char *
bl_collect_repair_frame(Jsonb *p)
{
    int table_count, row_count;
    Source *sources=lock_sources(p,true,true,&table_count);

    return collect_frame(p,sources,table_count,&row_count);
}

char *
bl_replay_unverifiable_from_frame(Jsonb *p, const char *frame)
{
    char *all=physical_observations(payload(p,psprintf("\"frame\":%s",frame)),true,false);

    bounded(strlen(all));
    return one("SELECT coalesce(jsonb_agg(x ORDER BY (x->>'data_node_id')::bigint),'[]') "
        "FROM jsonb_array_elements($1->'observations') x WHERE (x->>'unverifiable')::bool",
        payload(p,psprintf("\"observations\":%s",all)));
}

char *
bl_observe_replay_unverifiable(Jsonb *p)
{
    return bl_replay_unverifiable_from_frame(p,bl_collect_repair_frame(p));
}

static char *
version_changes(Jsonb *p)
{
    return one(
        "WITH grouped AS (SELECT x->'table_id' table_id,x->'row_id' row_id,x->'historical_version_ref' historical,"
        "x->'current_version_ref' current,jsonb_agg(x) observations,"
        "jsonb_agg((x->>'data_node_id')::bigint ORDER BY (x->>'data_node_id')::bigint) ids,"
        "bool_or((x->>'version_changed')::bool) token_changed,bool_or((x->>'anomaly')::bool) anomaly,"
        "bool_or((x->>'unverifiable')::bool) u FROM jsonb_array_elements($1->'observations') x "
        "WHERE NOT (x->>'own')::bool GROUP BY 1,2,3,4 "
        "HAVING bool_or((x->>'version_changed')::bool OR (x->>'unverifiable')::bool)) "
        "SELECT coalesce(jsonb_agg(jsonb_build_object('table_id',table_id,'row_id',row_id,"
        "'historical_version_ref',historical,'current_version_ref',current,'data_node_ids',ids,'token_changed',token_changed,"
        "'status',CASE WHEN current='null'::jsonb THEN 'MISSING' WHEN anomaly THEN 'VERSION_IDENTITY_ANOMALY' "
        "WHEN u THEN 'UNVERIFIABLE' ELSE 'VERSION_CHANGED' END,'read_sql_ids',(SELECT jsonb_agg(DISTINCT q::bigint ORDER BY q::bigint) "
        "FROM jsonb_array_elements(observations) o CROSS JOIN LATERAL jsonb_array_elements_text(o->'read_sql_ids') q)) "
        "ORDER BY table_id,row_id,historical),'[]'::jsonb) FROM grouped",p);
}

static Observation *
load_observations(Jsonb *all,int *count)
{
    JsonbIterator *it=JsonbIteratorInit(&all->root);
    JsonbValue v;
    JsonbIteratorToken t;
    Observation *rows;
    *count=0;
    if (JB_ROOT_COUNT(all)>MAX_READS) elog(ERROR,"validation supports at most 100000 historical read DataNodes");
    rows=palloc(sizeof(Observation)*Max(JB_ROOT_COUNT(all),1));
    while ((t=JsonbIteratorNext(&it,&v,true))!=WJB_DONE)
        if (t==WJB_ELEM)
        {
            rows[*count].value=object(&v);
            rows[*count].id=integer(get(rows[*count].value,"data_node_id"));
            (*count)++;
        }
    return rows;
}

static Jsonb *
find_observation(Observation *rows,int count,int64 id)
{
    int lo=0,hi=count;
    while (lo<hi)
    {
        int mid=lo+(hi-lo)/2;
        if (rows[mid].id<id) lo=mid+1; else hi=mid;
    }
    if (lo==count || rows[lo].id!=id) elog(ERROR,"SVN binding has no original read observation");
    return rows[lo].value;
}

static char *
evaluate_affected(Jsonb *p,Jsonb *nodes,Observation *rows,int count,char **results,int *evaluated,
                  FrozenUse *frozen)
{
    JsonbIterator *it=JsonbIteratorInit(&nodes->root);
    JsonbValue v;
    JsonbIteratorToken t;
    StringInfoData out,gate_results;
    *evaluated=0;
    initStringInfo(&out); initStringInfo(&gate_results);
    appendStringInfoChar(&out,'['); appendStringInfoChar(&gate_results,'[');
    while ((t=JsonbIteratorNext(&it,&v,true))!=WJB_DONE)
        if (t==WJB_ELEM)
        {
            Jsonb *node=object(&v),*bindings=JsonbValueToJsonb(get(node,"bindings")),*evaluation;
            int64 id=integer(get(node,"svn_id"));
            int i;
            bool bad=false;
            StringInfoData values,observed;
            initStringInfo(&values); initStringInfo(&observed);
            appendStringInfoChar(&values,'{'); appendStringInfoChar(&observed,'[');
            for (i=0;i<JB_ROOT_COUNT(bindings);i++)
            {
                Jsonb *b=object(getIthJsonbValueFromContainer(&bindings->root,i));
                Jsonb *o=find_observation(rows,count,integer(get(b,"data_node_id")));
                JsonbValue *value=get(o,"current_value");
                bool reliable=!strcmp(string(get(o,"status")),"PRESENT") &&
                    integer(get(o,"type_oid"))==integer(get(b,"type_oid"));
                bad|=!reliable;
                appendStringInfo(&observed,"%s{\"name\":%s,\"data_node_id\":%s,\"table_id\":%s,\"row_id\":%s,"
                    "\"column_id\":%s,\"historical_version_ref\":%s,\"current_version_ref\":%s,\"status\":%s,\"reason\":%s,\"current_value\":%s}",
                    i ? "," : "",json(get(b,"name")),json(get(b,"data_node_id")),json(get(b,"table_id")),json(get(b,"row_id")),
                    json(get(b,"column_id")),json(get(b,"historical_version_ref")),json(get(o,"current_version_ref")),
                    json(get(o,"status")),json(get(o,"reason")),json(value));
                appendStringInfo(&values,"%s%s:",i ? "," : "",json(get(b,"name")));
                if (!reliable || value->type==jbvNull) appendStringInfoString(&values,"null");
                else if (value->type==jbvNumeric)
                {
                    char *numeric=DatumGetCString(DirectFunctionCall1(numeric_out,NumericGetDatum(value->val.numeric)));
                    appendStringInfo(&values,"{\"type\":\"numeric\",\"value\":\"%s\"}",numeric);
                }
                else elog(ERROR,"non-numeric trusted SVN frame");
            }
            appendStringInfoChar(&values,'}'); appendStringInfoChar(&observed,']');
            evaluation=parse(bl_frozen_evaluate(frozen,id,payload(p,psprintf("\"svn_id\":" INT64_FORMAT
                ",\"mode\":\"supplied\",\"values\":%s",id,values.data))));
            if (bad && strcmp(string(get(evaluation,"result")),"UNKNOWN")) elog(ERROR,"unreliable current binding escaped UNKNOWN");
            appendStringInfo(&out,"%s{\"svn_id\":" INT64_FORMAT ",\"rule_id\":%s,\"result\":%s,\"reason\":%s,"
                "\"evaluator_reason\":%s,\"input_source\":\"current_database_snapshot\",\"binding_observations\":%s}",
                *evaluated ? "," : "",id,json(get(evaluation,"rule_id")),json(get(evaluation,"result")),
                bad ? "\"current_binding_unverifiable\"" : json(get(evaluation,"reason")),json(get(evaluation,"reason")),observed.data);
            appendStringInfo(&gate_results,"%s{\"svn_id\":" INT64_FORMAT ",\"result\":%s}",
                *evaluated ? "," : "",id,json(get(evaluation,"result")));
            (*evaluated)++;
            bounded(out.len);
        }
    appendStringInfoChar(&out,']'); appendStringInfoChar(&gate_results,']');
    *results=gate_results.data;
    return out.data;
}

static char *
logical_checks(Jsonb *p,bool staged,bool incremental)
{
    char *match=bl_g0_match_expression("f.value","d.dep->'filter'","d.dep->'predicates'");
    const char *collision=staged ?
        "EXISTS(SELECT 1 FROM branchlab_g0.private_write_set w JOIN f ON f.table_id=w.relid AND f.row_id=w.row_id "
        "WHERE w.graph=$1->>'graph' AND d.result->'visible_intent_refs' @> jsonb_build_array(w.intent_id::text))" : "false";
    const char *current = incremental ?
        "(SELECT coalesce(jsonb_agg(k ORDER BY k),'[]'::jsonb) FROM ("
        "SELECT f.row_id k FROM f WHERE f.table_id=(d.dep->>'table_id')::oid "
        "AND coalesce(d.dep->'filter','{}')='{}' AND coalesce(d.dep->'predicates','[]')='[]' UNION ALL "
        "SELECT k FROM ranges m CROSS JOIN LATERAL jsonb_array_elements(m.keys) k "
        "WHERE m.table_id=(d.dep->>'table_id')::oid AND m.filter=coalesce(d.dep->'filter','{}') "
        "AND m.predicates=coalesce(d.dep->'predicates','[]') UNION ALL "
        "SELECT w.row_id FROM branchlab_g0.private_write_set w WHERE w.graph=$1->>'graph' "
        "AND w.relid=(d.dep->>'table_id')::oid AND d.result->'visible_intent_refs' @> jsonb_build_array(w.intent_id::text) AND %s) kset)" :
        "(SELECT coalesce(jsonb_agg(f.row_id ORDER BY f.row_id),'[]'::jsonb) "
        "FROM %s f WHERE f.table_id=(d.dep->>'table_id')::oid AND %s)";
    char *current_keys = incremental ?
        psprintf(current,bl_g0_match_expression("w.row_value","d.dep->'filter'","d.dep->'predicates'")) :
        psprintf(current,staged ?
            "(SELECT table_id,row_id,value FROM f UNION ALL SELECT w.relid,w.row_id,w.row_value FROM branchlab_g0.private_write_set w "
            "WHERE w.graph=$1->>'graph' AND d.result->'visible_intent_refs' @> jsonb_build_array(w.intent_id::text))" : "f",match);
    return one(psprintf(
        "WITH f AS MATERIALIZED (SELECT * FROM jsonb_to_recordset($1->'frame') AS x(table_id oid,row_id jsonb,value jsonb,version_ref text)), "
        "%s "
        "d AS MATERIALIZED (SELECT q.id sql_id,q.body result,dep,(ord-1)::int dependency_index,r.pk,r.signature,"
        "jsonb_array_length(q.body->'write_set_ref')>0 writing FROM branchlab_g0.nodes q "
        "CROSS JOIN LATERAL jsonb_array_elements(q.body->'logical_dependencies') WITH ORDINALITY j(dep,ord) "
        "LEFT JOIN branchlab_g0.relations r ON r.graph=q.graph AND r.relid=(dep->>'table_id')::oid "
        "WHERE q.graph=$1->>'graph' AND q.kind='SQL'), "
        "checked AS (SELECT *,%s private_collision,CASE WHEN writing THEN 'UNRESOLVED_WRITE_DEPENDENCY' "
        "WHEN %s THEN 'UNVERIFIABLE' "
        "WHEN dep->>'kind' IS DISTINCT FROM 'visible_relation_range' OR pk IS NULL THEN 'UNVERIFIABLE' "
        "WHEN EXISTS(SELECT 1 FROM jsonb_array_elements(signature) a WHERE (a->>2)::int NOT IN (20,21,23,1700,16,25,1043) "
        "AND ((coalesce(dep->'filter','{}'::jsonb) ? (a->>1)) OR EXISTS("
        "SELECT 1 FROM jsonb_array_elements(coalesce(dep->'predicates','[]'::jsonb)) p WHERE p->>'column'=a->>1))) "
        "THEN 'UNVERIFIABLE' ELSE 'COMPARABLE' END preliminary FROM d), "
        "sets AS (SELECT d.*,CASE WHEN preliminary='COMPARABLE' THEN (SELECT coalesce(jsonb_agg(k ORDER BY k),'[]'::jsonb) FROM "
        "(SELECT DISTINCT (SELECT jsonb_object_agg(col,r->col) FROM unnest(d.pk) col) k "
        "FROM jsonb_array_elements(d.result->'result_ref') r) s) ELSE '[]'::jsonb END historical_keys,"
        "CASE WHEN preliminary='COMPARABLE' THEN %s ELSE '[]'::jsonb END current_keys FROM checked d), "
        "diff AS (SELECT *,ARRAY(SELECT x FROM jsonb_array_elements(current_keys) x EXCEPT SELECT x FROM jsonb_array_elements(historical_keys) x ORDER BY 1) added,"
        "ARRAY(SELECT x FROM jsonb_array_elements(historical_keys) x EXCEPT SELECT x FROM jsonb_array_elements(current_keys) x ORDER BY 1) removed FROM sets) "
        "SELECT coalesce(jsonb_agg(jsonb_build_object('sql_id',sql_id,'logical_dependency_index',dependency_index,'dependency',dep,"
        "'status',CASE WHEN preliminary<>'COMPARABLE' THEN preliminary WHEN cardinality(added)+cardinality(removed)>0 "
        "THEN 'MEMBERSHIP_CHANGED' ELSE 'MEMBERSHIP_UNCHANGED' END,"
        "'reason',CASE WHEN writing THEN %s WHEN private_collision THEN 'historical_private_key_collides_with_external_row' "
        "WHEN preliminary='UNVERIFIABLE' THEN 'unsupported_logical_dependency_or_filter_type' ELSE 'controlled_query_matching_primary_keys_only' END,"
        "'added_keys',to_jsonb(added),'removed_keys',to_jsonb(removed),"
        "'historical_matching_key_count',jsonb_array_length(historical_keys),'current_matching_key_count',jsonb_array_length(current_keys)) %s "
        "ORDER BY sql_id,dependency_index),'[]'::jsonb) FROM diff",
        incremental ? "ranges AS MATERIALIZED (SELECT * FROM jsonb_to_recordset($1->'ranges') m(table_id oid,filter jsonb,predicates jsonb,keys jsonb)), " : "",
        collision,collision,current_keys,
        staged ? "'staged_intent_still_requires_final_constraint_validation'" : "'actual_G0_insert_is_not_a_private_write_set'",
        staged ? "|| jsonb_build_object('visible_intent_refs',result->'visible_intent_refs','private_key_collision',private_collision)" : ""),p);
}

char *
bl_validate_conflicts_mode(Jsonb *p, char **observed_frame, bool incremental)
{
    JsonbIterator *it=JsonbIteratorInit(&p->root);
    JsonbValue v;
    JsonbIteratorToken token;
    char *identity,*frame,*all,*filtered,*versions,*svns,*evaluations,*results,*gates,*logical,*logical_ids,*logical_routes,*report,*write_observations;
    Jsonb *q,*filters;
    Observation *observations;
    int tables,rows=0,count,evaluated;
    bool staged,sparse;
    Source *sources;
    IncrementalObservation observation={0};
    FrozenUse frozen={0};
    Jsonb *scope;
    instr_time phase,total;
    double frame_ms,compare_ms,filter_ms,reverse_ms,evaluate_ms,gate_ms,logical_ms,total_ms;
    double compare_args_ms,write_ms,observations_ms,decode_ms;
    while ((token=JsonbIteratorNext(&it,&v,true))!=WJB_DONE)
        if (token==WJB_KEY && (v.val.string.len!=5 || memcmp(v.val.string.val,"graph",5))) elog(ERROR,"validate_conflicts accepts only graph, never supplied evidence");
    if (!IsTransactionBlock() || XactIsoLevel!=XACT_REPEATABLE_READ || XactReadOnly)
        elog(ERROR,"validate_conflicts requires explicit read-write REPEATABLE READ transaction after committing G2");
    INSTR_TIME_SET_CURRENT(total); INSTR_TIME_SET_CURRENT(phase);
    require_true("SELECT to_regclass('branchlab_g0.semantic_graphs') IS NOT NULL",p,"validation requires G2 catalog (1.4 or newer)");
    query("SELECT s.xmin FROM branchlab_g0.graphs g JOIN branchlab_g0.semantic_graphs s ON s.graph=g.id "
        "WHERE g.id=$1->>'graph' AND g.sealed",p);
    if (SPI_processed!=1) elog(ERROR,"committed G2 required before validation");
    {
        bool isnull;
        Datum xmin=SPI_getbinval(SPI_tuptable->vals[0],SPI_tuptable->tupdesc,1,&isnull);
        /* Also rejects a marker created in a released SAVEPOINT of this tx. */
        if (isnull || TransactionIdIsCurrentTransactionId(DatumGetTransactionId(xmin)))
            elog(ERROR,"committed G2 required before validation");
    }
    staged=bl_pws_is_staged(p);
    if (staged) bl_pws_validate_history(p);
    identity=one("SELECT jsonb_build_object('validation_id',gen_random_uuid(),'snapshot',pg_current_snapshot()::text,"
        "'snapshot_scope','repeatable_read_transaction','input_source','current_database_snapshot','authoritative_for_commit',false,"
        "'snapshot_note','caller must start a fresh RR transaction without business DML; an already fixed RR snapshot is permitted and is not latest/commit evidence')",p);
    if (incremental)
        bl_frozen_prepare(p,false,true,&frozen);
    sources=lock_sources(p,staged,incremental && staged,&tables);
    if (incremental)
    {
        if (staged)
            observe_incremental(p,sources,tables,&rows,&observation,&frozen);
        else
            observation.fallback="legacy_execution";
    }
    sparse=incremental && !observation.fallback;
    frame=sparse ? observation.frame : collect_frame(p,sources,tables,&rows);
    frame_ms=elapsed(&phase);
    /* Supply a frame only when all values and keys came from the full scan.
     * Sparse callers requesting a repair frame must explicitly acquire it. */
    if (observed_frame)
        *observed_frame=sparse ? NULL : frame;
    q=payload(p,psprintf("\"frame\":%s",frame));
    compare_args_ms=elapsed(&phase);
    write_observations=staged ? bl_pws_write_observations(q) : "[]";
    write_ms=elapsed(&phase);
    all=physical_observations(q,staged,sparse); bounded(strlen(all));
    observations_ms=elapsed(&phase);
    observations=load_observations(parse(all),&count);
    decode_ms=elapsed(&phase);
    compare_ms=compare_args_ms+write_ms+observations_ms+decode_ms;
    q=payload(p,psprintf("\"observations\":%s",all));
    filtered=filter_observations(q); filters=parse(filtered); versions=version_changes(q); filter_ms=elapsed(&phase);
    q=payload(p,psprintf("\"data_node_ids\":%s",json(get(filters,"trigger_ids"))));
    svns=bl_semantic_graph_call("get_affected_semantic_nodes",q); reverse_ms=elapsed(&phase);
    evaluations=evaluate_affected(p,parse(svns),observations,count,&results,&evaluated,incremental ? &frozen : NULL); evaluate_ms=elapsed(&phase);
    gates=bl_semantic_graph_resolve_current(payload(p,psprintf("\"data_node_ids\":%s,\"validation_results\":%s",
        json(get(filters,"trigger_ids")),results))); gate_ms=elapsed(&phase);
    logical=logical_checks(payload(p,sparse ?
        psprintf("\"frame\":%s,\"ranges\":%s",observation.inventory,observation.matches) :
        psprintf("\"frame\":%s",frame)),staged,sparse);
    logical_ids=one("SELECT coalesce(jsonb_agg(DISTINCT (x->>'sql_id')::bigint ORDER BY (x->>'sql_id')::bigint),'[]'::jsonb) "
        "FROM jsonb_array_elements($1->'logical') x WHERE x->>'status'<>'MEMBERSHIP_UNCHANGED'",payload(p,psprintf("\"logical\":%s",logical)));
    logical_routes=bl_core_call("get_logical_routes",payload(p,psprintf("\"sql_node_ids\":%s",logical_ids))); logical_ms=elapsed(&phase);
    total_ms=elapsed(&total);
    q=payload(p,psprintf("\"identity\":%s,\"filtered\":%s,\"versions\":%s,\"evaluations\":%s,\"gates\":%s,\"logical\":%s,\"logical_routes\":%s,\"private_writes\":%s,\"mode\":\"%s\","
        "\"timings\":{\"frame_ms\":%.6f,\"physical_compare_ms\":%.6f,\"ers_filter_and_version_group_ms\":%.6f,"
        "\"reverse_lookup_ms\":%.6f,\"semantic_evaluation_ms\":%.6f,\"gating_ms\":%.6f,\"logical_membership_ms\":%.6f,\"native_stages_ms\":%.6f,"
        "\"physical_compare_detail\":{\"frame_argument_ms\":%.6f,\"write_observations_ms\":%.6f,\"physical_observations_ms\":%.6f,\"decode_ms\":%.6f}}",
        identity,filtered,versions,evaluations,gates,logical,logical_routes,write_observations,staged ? "staged" : "legacy",
        frame_ms,compare_ms,filter_ms,reverse_ms,evaluate_ms,gate_ms,logical_ms,total_ms,
        compare_args_ms,write_ms,observations_ms,decode_ms));
    report=one(psprintf("SELECT ($1->'identity') || (($1->'filtered')-'physical_stats') || jsonb_build_object('graph',$1->'graph',"
        "'version_changes',$1->'versions','affected_svn_ids',$1->'gates'->'affected_svn_ids','semantic_results',$1->'evaluations',"
        "'physical_routes',$1->'gates','logical_checks',$1->'logical','logical_routes',$1->'logical_routes','timings_ms',$1->'timings',"
        "'execution_mode',$1->'mode','private_write_observations',$1->'private_writes',"
        "'write_obligations',(SELECT coalesce(jsonb_agg(jsonb_build_object('sql_id',id,'status','UNRESOLVED_WRITE_DEPENDENCY',"
        "'write_set_ref',body->'write_set_ref','logical_dependencies',body->'logical_dependencies') ORDER BY id),'[]'::jsonb) "
        "FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND kind='SQL' AND jsonb_array_length(body->'write_set_ref')>0),"
        "'execution_dependencies',(SELECT coalesce(jsonb_agg(jsonb_build_object('edge_id',id,'src',src,'dst',dst,'type',type) ORDER BY id),'[]'::jsonb) "
        "FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND type IN ('OUTPUT','CONTROL','READ_OWN_WRITE')),"
        "'stats',($1->'filtered'->'physical_stats') || jsonb_build_object('observed_table_count',%d,'current_row_count',%d,"
        "'version_change_count',jsonb_array_length($1->'versions'),'ers_physical_count',cardinality(c.physical_data_nodes),"
        "'affected_svn_count',%d,'evaluated_svn_count',%d,'not_evaluated_svn_count',(s.stats->>'svn_count')::int-%d,"
        "'true_count',(SELECT count(*) FROM jsonb_array_elements($1->'evaluations') e WHERE e->>'result'='TRUE'),"
        "'false_count',(SELECT count(*) FROM jsonb_array_elements($1->'evaluations') e WHERE e->>'result'='FALSE'),"
        "'unknown_count',(SELECT count(*) FROM jsonb_array_elements($1->'evaluations') e WHERE e->>'result'='UNKNOWN'),"
        "'direct_route_count',jsonb_array_length($1->'gates'->'direct_routes'),'guarded_route_count',jsonb_array_length($1->'gates'->'guarded_routes'),"
        "'gate_state_counts',(SELECT coalesce(jsonb_object_agg(state,n),'{}'::jsonb) FROM (SELECT r->>'gate_state' state,count(*) n "
        "FROM jsonb_array_elements($1->'gates'->'guarded_routes') r GROUP BY 1) g),"
        "'logical_membership_change_count',(SELECT count(*) FROM jsonb_array_elements($1->'logical') l WHERE l->>'status'='MEMBERSHIP_CHANGED'),"
        "'unresolved_logical_count',(SELECT count(*) FROM jsonb_array_elements($1->'logical') l WHERE l->>'status' IN ('UNVERIFIABLE','UNRESOLVED_WRITE_DEPENDENCY')),"
        "'private_intent_count',jsonb_array_length($1->'private_writes'),"
        "'private_key_collision_count',(SELECT count(*) FROM jsonb_array_elements($1->'private_writes') w WHERE w->>'key_status'='KEY_COLLISION'),"
        "'write_obligation_count',jsonb_array_length(c.write_set))) "
        "FROM branchlab_g0.core_graphs c JOIN branchlab_g0.semantic_graphs s ON s.graph=c.graph WHERE c.graph=$1->>'graph'",
        tables,rows,evaluated,evaluated,evaluated),q);
    if (incremental)
    {
        Jsonb *static_counts=observation.static_counts ? parse(observation.static_counts) : NULL;
        bool all_external_effective=static_counts &&
            integer(get(static_counts,"external_read_data_node_count")) ==
            integer(get(static_counts,"effective_external_read_count"));
        char *effective_versions=versions;
        char *effective_u;
        if (!sparse && !all_external_effective)
        {
            char *effective=one(
                "SELECT coalesce(jsonb_agg(x ORDER BY (x->>'data_node_id')::bigint),'[]') "
                "FROM jsonb_array_elements($1->'observations') x WHERE (x->>'in_ers')::bool",
                payload(p,psprintf("\"observations\":%s",all)));
            effective_versions=version_changes(payload(p,psprintf("\"observations\":%s",effective)));
        }
        effective_u=one(
            "SELECT coalesce(jsonb_agg(x ORDER BY (x->>'data_node_id')::bigint),'[]') "
            "FROM jsonb_array_elements($1->'observations') x WHERE (x->>'in_ers')::bool",
            payload(p,psprintf("\"observations\":%s",json(get(filters,"unverifiable_observations")))));
        scope=payload(p,psprintf("\"report\":%s,\"effective_versions\":%s,\"effective_u\":%s,\"runtime\":%s,"
            "\"static\":%s,\"fallback\":%s,\"stats\":{"
            "\"physical_requested_keys\":%d,\"physical_found_keys\":%d,\"physical_missing_keys\":%d,"
            "\"physical_projected_cells\":%d,\"physical_projected_bytes\":%d,\"physical_query_count\":%d,"
            "\"key_scan_rows\":%d,\"key_scan_query_count\":%d,\"key_inventory_bytes\":%zu,"
            "\"logical_query_count\":%d,\"logical_matching_key_rows\":%d,"
            "\"plan_ms\":%.6f,\"key_scan_ms\":%.6f,\"physical_fetch_ms\":%.6f,\"logical_query_ms\":%.6f}",
            report,effective_versions,effective_u,bl_frozen_metrics(&frozen),sparse ? observation.static_counts : "null",
            observation.fallback ? json(&(JsonbValue){.type=jbvString,.val.string={.val=(char *)observation.fallback,
                .len=(int)strlen(observation.fallback)}}) : "null",
            observation.requested,observation.found,observation.requested-observation.found,observation.cells,
            observation.projected_bytes,observation.physical_queries,sparse ? rows : 0,observation.key_scans,
            sparse ? strlen(observation.inventory) : (Size)0,
            observation.logical_queries,observation.matching_rows,observation.plan_ms,observation.key_scan_ms,
            observation.fetch_ms,observation.range_ms));
        report=one(
            "SELECT ($1->'report') || jsonb_build_object('requested_mode','ers_incremental',"
            "'effective_version_changes',$1->'effective_versions','effective_unverifiable_observations',$1->'effective_u',"
            "'frozen_runtime',$1->'runtime') || "
            "CASE WHEN $1->'fallback'<>'null' THEN jsonb_build_object('observation_mode','full_diagnostic',"
            "'physical_diagnostic_scope','all_external','full_physical_diagnostics_available',true,'fallback_reason',$1->'fallback') "
            "ELSE jsonb_build_object('observation_mode','ers_incremental','physical_diagnostic_scope','effective_external_only',"
            "'full_physical_diagnostics_available',false,'changed_data_node_ids',NULL,'unverifiable_data_node_ids',NULL,"
            "'pruned_changed_data_node_ids',NULL,'version_changes',NULL,'unverifiable_observations',NULL,"
            "'stats',($1->'report'->'stats') || ($1->'static') || jsonb_build_object('changed_count',NULL,"
            "'unverifiable_count',NULL,'pruned_changed_count',NULL,'version_change_count',NULL,"
            "'effective_version_change_count',jsonb_array_length($1->'effective_versions')),"
            "'observation_stats',($1->'stats') || jsonb_build_object("
            "'raw_external_read_count',$1->'static'->'external_read_data_node_count',"
            "'effective_external_read_count',$1->'static'->'effective_external_read_count',"
            "'compared_external_node_count',$1->'report'->'stats'->'external_read_data_node_count',"
            "'skipped_pruned_external_node_count',($1->'static'->>'external_read_data_node_count')::int-"
            "($1->'report'->'stats'->>'external_read_data_node_count')::int)) END",scope);
    }
    bounded(strlen(report));
    return report;
}

char *
bl_validate_conflicts_frame(Jsonb *p, char **observed_frame)
{
    return bl_validate_conflicts_mode(p,observed_frame,false);
}

char *
bl_validate_conflicts(Jsonb *p)
{
    return bl_validate_conflicts_frame(p,NULL);
}
