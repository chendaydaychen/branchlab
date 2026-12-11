/* Call-local metrics and bounded, graph-owned materialization. */
#include "postgres.h"
#include "executor/spi.h"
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
