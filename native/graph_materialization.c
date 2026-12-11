/* Call-local metrics and bounded, graph-owned materialization. */
#include "postgres.h"
#include "executor/spi.h"
#include "lib/stringinfo.h"
#include "miscadmin.h"
#include "utils/builtins.h"
#include "utils/json.h"
#include "utils/numeric.h"
#include "utils/memutils.h"
#include "exact_observation.h"
#include "repair_internal.h"
#include "graph_materialization.h"

void
bl_materialization_query(const char *sql, Jsonb *p, BlMaterializationStats *s, int kind)
{
    TimestampTz start=GetCurrentTimestamp();
    bl_repair_query(sql,p);
    if (s)
    {
        s->calls[kind]++;
        s->ms[kind]+=(GetCurrentTimestamp()-start)/1000.0;
        if (kind==BL_MAT_NODE || kind==BL_MAT_RAW)
            s->inserts[kind]+=SPI_processed;
    }
}

char *
bl_materialization_stats(BlMaterializationStats *s)
{
    return psprintf("{\"requested_mode\":\"%s\",\"actual_mode\":\"%s\","
        "\"input_rows\":" UINT64_FORMAT ",\"input_cells\":" UINT64_FORMAT ","
        "\"input_bytes\":" UINT64_FORMAT ",\"batch_count\":" UINT64_FORMAT ","
        "\"parent_transfer_cells\":" UINT64_FORMAT ",\"fresh_body_cells\":" UINT64_FORMAT ","
        "\"current_graph_hits\":" UINT64_FORMAT ",\"actual_node_inserts\":" UINT64_FORMAT ","
        "\"actual_read_edge_inserts\":" UINT64_FORMAT ",\"actual_raw_edge_inserts\":" UINT64_FORMAT ","
        "\"metadata_spi_by_kind\":{\"node\":" UINT64_FORMAT ",\"resolve\":" UINT64_FORMAT ","
        "\"read\":" UINT64_FORMAT ",\"raw\":" UINT64_FORMAT ",\"transfer\":" UINT64_FORMAT "},"
        "\"node_insert_ms\":%.3f,\"identity_resolve_ms\":%.3f,\"read_insert_ms\":%.3f,"
        "\"raw_insert_ms\":%.3f,\"transfer_proof_ms\":%.3f,\"total_materialize_ms\":%.3f,"
        "\"peak_batch_context_bytes\":" UINT64_FORMAT ",\"transfer_witness\":%s}",
        s->mode,s->mode,s->rows,s->cells,s->bytes,s->batches,s->transferred,s->fresh,s->hits,
        s->inserts[0],s->inserts[2],s->inserts[3],s->calls[0],s->calls[1],s->calls[2],s->calls[3],s->calls[4],
        s->ms[0],s->ms[1],s->ms[2],s->ms[3],s->ms[4],s->total_ms,s->peak_bytes,s->witness ? s->witness:"null");
}

static char *
json_string(const char *value)
{
    StringInfoData result;
    if (!value) return "null";
    initStringInfo(&result);
    escape_json(&result,value);
    return result.data;
}

/* Sorted, full JSONB identity lookup. Sorting is internal to resolution;
 * allocation order remains the original row/locale-column order in SQL. */
typedef struct CellRef
{
    Jsonb *body,*key;
    char *column,*version;
    uint64 ordinal;
    int64 id;
    char *producer;
} CellRef;

static JsonbValue *
member(Jsonb *j,const char *name)
{
    JsonbValue k={.type=jbvString,.val.string={.val=(char *)name,.len=strlen(name)}};
    JsonbValue *v=findJsonbValueFromContainer(&j->root,JB_FOBJECT,&k);
    if (!v) elog(ERROR,"missing materialization cell field: %s",name);
    return v;
}

static char *
string_member(Jsonb *j,const char *name)
{
    JsonbValue *v=member(j,name);
    if (v->type!=jbvString) elog(ERROR,"invalid materialization identity string");
    return pnstrdup(v->val.string.val,v->val.string.len);
}

static CellRef
cell_ref(Jsonb *body)
{
    CellRef r={0};
    r.body=body;
    r.key=JsonbValueToJsonb(member(body,"row_id"));
    r.column=string_member(body,"column_id");
    r.version=string_member(body,"version_ref");
    return r;
}

static int
identity_compare(const void *a,const void *b)
{
    const CellRef *x=a,*y=b;
    int c=compareJsonbContainers(&x->key->root,&y->key->root);
    if (!c) c=strcmp(x->column,y->column);
    if (!c) c=strcmp(x->version,y->version);
    return c;
}

static char *
resolve_cells(Jsonb *args,BlMaterializationStats *s,uint64 count)
{
    Jsonb *cells=JsonbValueToJsonb(bl_repair_field(args,"cells"));
    JsonbValue *parents=bl_repair_field(args,"parent_ids");
    Jsonb *parent_ids=parents ? JsonbValueToJsonb(parents):NULL;
    CellRef *refs=palloc0(sizeof(CellRef)*count);
    uint64 i,found=0;
    StringInfoData out;
    TimestampTz start=GetCurrentTimestamp();
    MemoryContext workspace=CurrentMemoryContext;
    MemoryContext temporary=AllocSetContextCreate(workspace,"BranchLab identity probe",ALLOCSET_SMALL_SIZES);
    double prior_ms=s->ms[BL_MAT_RESOLVE];
    for (i=0;i<count;i++)
    {
        JsonbValue *value=getIthJsonbValueFromContainer(&cells->root,i);
        refs[i]=cell_ref(JsonbValueToJsonb(value)); refs[i].ordinal=i;
    }
    qsort(refs,count,sizeof(CellRef),identity_compare);
    for (i=1;i<count;i++)
        if (!identity_compare(&refs[i-1],&refs[i])) elog(ERROR,"duplicate requested cell identity");
    /* One graph/table scan, no graph-only join multiplied by input cells.
     * Native merge lookup is independent of the planner's new-graph estimate
     * (which can be one row even immediately after 5000 INSERTs). */
    bl_materialization_query("SELECT id,body FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND kind='Data' "
        "AND body->>'table_id'=$1->>'table'",args,s,BL_MAT_RESOLVE);
    MemoryContextSwitchTo(workspace);
    for (i=0;i<SPI_processed;i++)
    {
        Jsonb *body;
        CellRef needle,*match;
        MemoryContextSwitchTo(temporary);
        body=bl_repair_parse(bl_repair_cell(i,2));
        needle=cell_ref(body);
        match=bsearch(&needle,refs,count,sizeof(CellRef),identity_compare);
        CHECK_FOR_INTERRUPTS();
        if (!match) { MemoryContextSwitchTo(workspace); MemoryContextReset(temporary); continue; }
        if (match->id || strcmp(JsonbToCString(NULL,&match->body->root,0),JsonbToCString(NULL,&body->root,0)))
            elog(ERROR,"candidate DataNode identity or exact body mismatch");
        match->id=pg_strtoint64(bl_repair_cell(i,1));
        MemoryContextSwitchTo(workspace);
        match->producer=bl_repair_json(member(body,"producer"));
        MemoryContextReset(temporary);
        found++;
        if (MemoryContextMemAllocated(CurrentMemoryContext,true)>64*1024*1024)
            elog(ERROR,"READ batch memory exceeds 64 MiB capacity in %s (%zu bytes)",CurrentMemoryContext->name,MemoryContextMemAllocated(CurrentMemoryContext,true));
    }
    MemoryContextDelete(temporary);
    if (found!=count) elog(ERROR,"READ batch identity resolution is incomplete");
    initStringInfo(&out); appendStringInfoString(&out,"{\"resolved\":[");
    for (i=0;i<count;i++)
    {
        JsonbValue *parent=parent_ids ? getIthJsonbValueFromContainer(&parent_ids->root,refs[i].ordinal):NULL;
        appendStringInfo(&out,"%s{\"id\":" INT64_FORMAT ",\"producer\":%s,\"source_data_id\":%s}",
            i ? ",":"",refs[i].id,refs[i].producer,parent ? bl_repair_json(parent):"null");
    }
    appendStringInfoString(&out,"]}");
    /* Include native lookup/representation checking in resolution timing. */
    s->ms[BL_MAT_RESOLVE]=prior_ms+(GetCurrentTimestamp()-start)/1000.0;
    return out.data;
}

/* All inputs originate in the controlled SELECT/overlay, never in an API
 * payload. The per-batch context owns JSON expansion and compact ID mappings.
 * SQL statements are separate: resolution must see conflicts AND new rows. */
char *
bl_capture_read_batch(Jsonb *p, const char *sqlnode, const char *oid,
                      CapturedRow *rows, uint64 count, Jsonb *attempt,
                      BlMaterializationStats *s)
{
    uint64 offset=0;
    uint64 column_count,pk_count=0;
    char **columns;
    bool *primary;
    TimestampTz started=GetCurrentTimestamp();
    StringInfoData witness;
    const char *cells="WITH cells AS (SELECT body,ord FROM jsonb_array_elements($1->'cells') WITH ORDINALITY c(body,ord)) ";
    initStringInfo(&witness);
    appendStringInfoChar(&witness,'[');
    /* Independently enforce the complete registered row/PK schema. This also
     * rejects malformed internal frame metadata instead of manufacturing a
     * self-consistent but incomplete candidate from it. */
    bl_materialization_query(psprintf(
        "SELECT a.attname,a.attname=ANY(r.pk) FROM pg_attribute a JOIN branchlab_g0.relations r "
        "ON r.graph=$1->>'graph' AND r.relid=a.attrelid WHERE a.attrelid=%s::oid "
        "AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum",oid),p,s,BL_MAT_RESOLVE);
    column_count=SPI_processed;
    if (!column_count) elog(ERROR,"READ materialization has no registered row schema");
    columns=palloc(sizeof(char *)*column_count);
    primary=palloc(sizeof(bool)*column_count);
    for (uint64 i=0;i<column_count;i++)
    {
        columns[i]=bl_repair_cell(i,1);
        primary[i]=!strcmp(bl_repair_cell(i,2),"t");
        pk_count+=primary[i];
    }

    while (offset<count)
    {
        MemoryContext batch=AllocSetContextCreate(CurrentMemoryContext,"BranchLab READ batch",ALLOCSET_DEFAULT_SIZES);
        MemoryContext previous=MemoryContextSwitchTo(batch);
        StringInfoData wire;
        uint64 nrows=0,ncells=0,estimate=0,bytes=0;
        char *expanded,*resolved;
        Jsonb *args;
        CHECK_FOR_INTERRUPTS();
        initStringInfo(&wire);
        appendStringInfoChar(&wire,'[');
        while (offset+nrows<count && nrows<256)
        {
            CapturedRow *r=&rows[offset+nrows];
            Jsonb *v=bl_repair_parse(r->value);
            uint64 cols=JB_ROOT_COUNT(v);
            uint64 size=strlen(r->value)+strlen(r->key)+strlen(r->version);
            uint64 budget=size+cols*(strlen(r->key)+strlen(r->version)+256);
            Jsonb *key=bl_repair_parse(r->key);
            if (!JB_ROOT_IS_OBJECT(v) || cols!=column_count || !JB_ROOT_IS_OBJECT(key) || JB_ROOT_COUNT(key)!=pk_count)
                elog(ERROR,"READ materialization full row schema or primary key mismatch");
            for (uint64 c=0;c<column_count;c++)
            {
                JsonbValue *value=member(v,columns[c]);
                if (primary[c])
                {
                    Jsonb *actual=JsonbValueToJsonb(value);
                    Jsonb *identity=JsonbValueToJsonb(member(key,columns[c]));
                    if (value->type==jbvNull || compareJsonbContainers(&actual->root,&identity->root))
                        elog(ERROR,"READ materialization primary key differs from the observed row");
                }
            }
            if ((r->producer==NULL)!=(r->intent==NULL) ||
                (r->intent && strcmp(r->version,psprintf("staged:%s",r->intent))))
                elog(ERROR,"READ materialization private provenance mismatch");
            if (!JB_ROOT_IS_OBJECT(v) || !cols || cols>2048 || budget>1024*1024)
                elog(ERROR,"READ materialization row exceeds bounded batch capacity");
            if (nrows && (ncells+cols>2048 || estimate+budget>1024*1024)) break;
            appendStringInfo(&wire,"%s{\"v\":%s,\"k\":%s,\"t\":%s,\"p\":%s,\"i\":%s}",
                nrows ? ",":"",r->value,r->key,
                json_string(r->version),
                r->producer ? r->producer:"null",json_string(r->intent));
            nrows++; ncells+=cols; bytes+=size; estimate+=budget;
        }
        appendStringInfoChar(&wire,']');
        args=bl_repair_merge(p,psprintf("{\"table\":%s,\"sql\":%s,\"rows\":%s}",oid,sqlnode,wire.data));
        bl_materialization_query(
            "WITH rows AS (SELECT x,ord FROM jsonb_array_elements($1->'rows') WITH ORDINALITY r(x,ord)),"
            "cells AS (SELECT ord,c.key col,jsonb_build_object('table_id',$1->'table','row_id',x->'k',"
            "'column_id',c.key,'version_ref',x->'t','version_granularity','row','value_ref',c.value,'producer',x->'p') || "
            "CASE WHEN x->>'i' IS NULL THEN '{}'::jsonb ELSE jsonb_build_object('version_source','private_intent','intent_id',x->'i') END body "
            "FROM rows CROSS JOIN LATERAL jsonb_each(x->'v') c) "
            "SELECT coalesce(jsonb_agg(body ORDER BY ord,col),'[]') FROM cells",args,s,BL_MAT_RESOLVE);
        expanded=bl_repair_cell(0,1);
        if (strlen(expanded)>1024*1024) elog(ERROR,"expanded READ batch exceeds 1 MiB");
        args=bl_repair_merge(args,psprintf("{\"cells\":%s}",expanded));
        if (!strcmp(s->mode,"transfer"))
        {
            char *proof;
            args=bl_repair_merge(args,psprintf("{\"parent\":%s,\"source_sql\":%s}",
                bl_repair_json(bl_repair_field(attempt,"graph")),bl_repair_json(bl_repair_field(attempt,"original"))));
            /* Drive history from this source SQL's incoming READs, then node
             * primary keys. Never join entire source and candidate graphs. */
            bl_materialization_query(psprintf(
                "%s, history AS MATERIALIZED (SELECT d.id,d.body FROM branchlab_g0.relations r "
                "JOIN branchlab_g0.relations cur ON cur.graph=$1->>'graph' AND cur.relid=r.relid "
                "AND cur.signature=r.signature AND cur.pk=r.pk "
                "CROSS JOIN LATERAL (SELECT src FROM branchlab_g0.edges e WHERE e.graph=r.graph "
                "AND e.dst=($1->>'source_sql')::bigint AND e.type='READ' OFFSET 0) e "
                "CROSS JOIN LATERAL (SELECT id,graph,kind,body FROM branchlab_g0.nodes d WHERE d.id=e.src OFFSET 0) d "
                "WHERE d.graph=r.graph AND d.kind='Data' AND r.graph=$1->>'parent' AND r.relid=($1->>'table')::oid "
                "AND EXISTS(SELECT 1 FROM jsonb_array_elements(r.signature) a WHERE a->>1=d.body->>'column_id' "
                "AND (a->>2)::int IN (20,21,23,1700,16,25,1043) AND (d.body->'value_ref'='null'::jsonb OR "
                "jsonb_typeof(d.body->'value_ref')=CASE WHEN (a->>2)::int IN (20,21,23,1700) THEN 'number' "
                "WHEN (a->>2)::int=16 THEN 'boolean' ELSE 'string' END))),"
                "matched AS (SELECT c.ord,c.body,h.id,h.body parent_body FROM cells c LEFT JOIN history h "
                "ON h.body->'table_id'=c.body->'table_id' AND h.body->'row_id'=c.body->'row_id' "
                "AND h.body->>'column_id'=c.body->>'column_id' AND h.body->>'version_ref'=c.body->>'version_ref' "
                "AND c.body->>'producer' IS NULL AND h.body->>'producer' IS NULL "
                "AND c.body->>'version_ref' ~ '^[0-9]+:[0-9]+:\\([0-9]+,[0-9]+\\)$') "
                "SELECT jsonb_build_object('cells',jsonb_agg(CASE WHEN id IS NULL THEN body ELSE parent_body END ORDER BY ord),"
                "'parent_ids',jsonb_agg(id ORDER BY ord),'transfer_count',count(id),"
                "'transfer_valid',count(*)=jsonb_array_length($1->'cells') AND "
                "bool_and(id IS NULL OR " BL_EXACT_JSON("body") "=" BL_EXACT_JSON("parent_body") ")) FROM matched",cells),args,s,BL_MAT_TRANSFER);
            proof=bl_repair_cell(0,1);
            args=bl_repair_merge(args,proof);
            bl_repair_require("SELECT ($1->>'transfer_valid')::bool",args,
                "parent transfer has ambiguous identity or same version with different exact body");
            s->transferred+=pg_strtoint64(bl_repair_one("SELECT $1->>'transfer_count'",args));
        }
        bl_materialization_query(psprintf("%s INSERT INTO branchlab_g0.nodes(graph,kind,body) "
            "SELECT $1->>'graph','Data',body FROM cells ORDER BY ord ON CONFLICT DO NOTHING",cells),args,s,BL_MAT_NODE);
        resolved=resolve_cells(args,s,ncells);
        args=bl_repair_merge(args,resolved);
        if (!strcmp(s->mode,"transfer"))
        {
            char *digest;
            /* Compact call-local map witness binds source creation identity,
             * source SQL and the validated source -> NEW candidate IDs. The
             * SQL body and repair-step evidence are covered by fingerprint. */
            bl_materialization_query("SELECT jsonb_build_object('source_graph',$1->'parent',"
                "'source_start_xid',g.start_xid::text,'source_sql',$1->'source_sql',"
                "'table',$1->'table','cells',$1->'transfer_count',"
                "'mapping_sha256',encode(sha256(convert_to(($1->'resolved')::text,'UTF8')),'hex')) "
                "FROM branchlab_g0.graphs g WHERE g.id=$1->>'parent'",args,s,BL_MAT_TRANSFER);
            if (SPI_processed!=1) elog(ERROR,"parent transfer source disappeared");
            digest=bl_repair_cell(0,1);
            appendStringInfo(&witness,"%s%s",s->batches ? ",":"",digest);
        }
        bl_materialization_query("SELECT count(*) FROM branchlab_g0.edges WHERE graph=$1->>'graph' "
            "AND dst=($1->>'sql')::bigint AND type='READ' AND src=ANY(ARRAY(SELECT (x->>'id')::bigint "
            "FROM jsonb_array_elements($1->'resolved') x))",args,s,BL_MAT_RESOLVE);
        s->inserts[BL_MAT_READ]-=pg_strtoint64(bl_repair_cell(0,1));
        bl_materialization_query("INSERT INTO branchlab_g0.edges(graph,src,dst,type) "
            "SELECT $1->>'graph',(x->>'id')::bigint,($1->>'sql')::bigint,'READ' "
            "FROM jsonb_array_elements($1->'resolved') x ORDER BY (x->>'id')::bigint "
            "ON CONFLICT(graph,src,dst,type) DO UPDATE SET data_set=branchlab_g0.edges.data_set",args,s,BL_MAT_READ);
        if (SPI_processed!=ncells) elog(ERROR,"READ batch lost or duplicated cell identities");
        s->inserts[BL_MAT_READ]+=SPI_processed;
        bl_materialization_query("INSERT INTO branchlab_g0.edges(graph,src,dst,type) "
            "SELECT DISTINCT $1->>'graph',(x->>'producer')::bigint,($1->>'sql')::bigint,'READ_OWN_WRITE' "
            "FROM jsonb_array_elements($1->'resolved') x WHERE x->>'producer' IS NOT NULL "
            "ORDER BY 2 ON CONFLICT DO NOTHING",args,s,BL_MAT_RAW);
        if (MemoryContextMemAllocated(batch,true)>64*1024*1024)
            elog(ERROR,"READ batch memory exceeds 64 MiB capacity");
        s->batches++; s->cells+=ncells; s->bytes+=bytes;
        s->peak_bytes=Max(s->peak_bytes,MemoryContextMemAllocated(batch,true));
        offset+=nrows;
        MemoryContextSwitchTo(previous);
        MemoryContextDelete(batch);
    }
    appendStringInfoChar(&witness,']');
    s->witness=witness.data;
    s->fresh=s->cells-s->transferred;
    s->hits=s->cells-s->inserts[BL_MAT_NODE];
    s->total_ms=(GetCurrentTimestamp()-started)/1000.0;
    return NULL;
}
