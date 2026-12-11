/* Call-local metrics and bounded, graph-owned materialization. */
#include "postgres.h"
#include "executor/spi.h"
#include "lib/stringinfo.h"
#include "miscadmin.h"
#include "utils/builtins.h"
#include "utils/json.h"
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
        "\"peak_input_bytes_proxy\":" UINT64_FORMAT "}",
        s->mode,s->mode,s->rows,s->cells,s->bytes,s->batches,s->transferred,s->fresh,s->hits,
        s->inserts[0],s->inserts[2],s->inserts[3],s->calls[0],s->calls[1],s->calls[2],s->calls[3],s->calls[4],
        s->ms[0],s->ms[1],s->ms[2],s->ms[3],s->ms[4],s->total_ms,s->peak_bytes);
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

/* All inputs originate in the controlled SELECT/overlay, never in an API
 * payload. The per-batch context owns JSON expansion and compact ID mappings.
 * SQL statements are separate: resolution must see conflicts AND new rows. */
char *
bl_capture_read_batch(Jsonb *p, const char *sqlnode, const char *oid,
                      CapturedRow *rows, uint64 count, Jsonb *attempt,
                      BlMaterializationStats *s)
{
    uint64 offset=0;
    TimestampTz started=GetCurrentTimestamp();
    const char *cells="WITH cells AS (SELECT body,ord FROM jsonb_array_elements($1->'cells') WITH ORDINALITY c(body,ord)) ";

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
            if (!JB_ROOT_IS_OBJECT(v) || !cols || cols>4096 || budget>4*1024*1024)
                elog(ERROR,"READ materialization row exceeds bounded batch capacity");
            if (nrows && (ncells+cols>4096 || estimate+budget>4*1024*1024)) break;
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
        if (strlen(expanded)>4*1024*1024) elog(ERROR,"expanded READ batch exceeds 4 MiB");
        args=bl_repair_merge(args,psprintf("{\"cells\":%s}",expanded));
        bl_materialization_query(psprintf("%s INSERT INTO branchlab_g0.nodes(graph,kind,body) "
            "SELECT $1->>'graph','Data',body FROM cells ORDER BY ord ON CONFLICT DO NOTHING",cells),args,s,BL_MAT_NODE);
        bl_materialization_query(psprintf("%s SELECT jsonb_build_object('valid',count(*)=jsonb_array_length($1->'cells') "
            "AND coalesce(bool_and(" BL_EXACT_JSON("n.body") "=" BL_EXACT_JSON("c.body") "),false),"
            "'resolved',jsonb_agg(jsonb_build_object('id',n.id,'producer',n.body->'producer') ORDER BY n.id),"
            "'existing_reads',count(e.id)) FROM cells c "
            "JOIN branchlab_g0.nodes n ON n.graph=$1->>'graph' AND n.kind='Data' "
            "AND n.body->>'table_id'=$1->>'table' AND n.body->'row_id'=c.body->'row_id' "
            "AND n.body->>'column_id'=c.body->>'column_id' AND n.body->>'version_ref'=c.body->>'version_ref' "
            "LEFT JOIN branchlab_g0.edges e ON e.graph=n.graph AND e.src=n.id AND e.dst=($1->>'sql')::bigint AND e.type='READ'",cells),args,s,BL_MAT_RESOLVE);
        resolved=bl_repair_cell(0,1);
        args=bl_repair_merge(args,resolved);
        bl_repair_require("SELECT ($1->>'valid')::bool",args,"candidate DataNode identity or exact body mismatch");
        s->inserts[BL_MAT_READ]-=pg_strtoint64(bl_repair_one("SELECT $1->>'existing_reads'",args));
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
        s->batches++; s->cells+=ncells; s->bytes+=bytes;
        s->peak_bytes=Max(s->peak_bytes,MemoryContextMemAllocated(batch,true));
        offset+=nrows;
        MemoryContextSwitchTo(previous);
        MemoryContextDelete(batch);
    }
    s->fresh=s->cells;
    s->hits=s->cells-s->inserts[BL_MAT_NODE];
    s->total_ms=(GetCurrentTimestamp()-started)/1000.0;
    return NULL;
}
