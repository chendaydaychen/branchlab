/* Repair-only frame slices. The workspace supplies the checked attempt identity. */
#include "postgres.h"
#include "access/xact.h"
#include "executor/spi.h"
#include "miscadmin.h"
#include "pgstat.h"
#include "utils/builtins.h"
#include "exact_observation.h"
#include "execution_helpers.h"
#include "repair_internal.h"
#include "repair_read_frame.h"

static void
check_local_writes(Oid relid)
{
    PgStat_TableStatus *stat=find_tabstat_entry(relid);
    PgStat_TableXactStatus *txn;

    /* SQL pg_stat_get_xact_tuples_* also includes pending statistics
     * from transactions that have already committed in this backend. */
    for (txn=stat ? stat->trans : NULL; txn; txn=txn->upper)
        if (txn->tuples_inserted || txn->tuples_updated || txn->tuples_deleted || txn->truncdropped)
            elog(ERROR,"frame replay cannot follow local business writes");
}

void
bl_repair_frame_check_transaction(Jsonb *p)
{
    if (IsSubTransaction())
        elog(ERROR,"frame replay requires the top-level repair transaction");
    bl_repair_require("SELECT current_setting('track_counts')='on' AND "
        "to_regclass('branchlab_g0.repair_read_frames') IS NOT NULL",p,
        "frame replay requires extension 1.17 and track_counts");
}

char *
bl_repair_frame_store(Jsonb *p, const char *frame, bool acquired)
{
    Jsonb *args=bl_repair_merge(p,psprintf("{\"frame\":%s}",frame));
    char *stats;

    bl_repair_frame_check_transaction(p);
    bl_repair_require("SELECT a.xid=pg_current_xact_id() AND a.report->>'snapshot'=pg_current_snapshot()::text "
        "FROM branchlab_g0.repair_attempts a WHERE id=($1->>'attempt_id')::uuid",p,
        "repair frame capture does not match the attempt transaction snapshot");
    stats=bl_repair_one(psprintf(
        "WITH required AS (SELECT DISTINCT (n.body->'logical_dependencies'->0->>'table_id')::oid relid "
        "FROM branchlab_g0.nodes n WHERE n.graph=$1->>'graph' AND n.kind='SQL'),"
        "external AS (SELECT (e->>'table_id')::oid relid,"
        "jsonb_agg(jsonb_build_object('key',e->'row_id','value',e->'value','version',e->'version_ref') "
        "ORDER BY e->'row_id') rows FROM jsonb_array_elements($1->'frame') e GROUP BY 1),"
        "stored AS (INSERT INTO branchlab_g0.repair_read_frames "
        "SELECT a.id,k.relid,%u,t.id,t.generation,g.start_xid,s.start_xid,g.backend,g.backend_start,"
        "a.xid,(a.report->>'validation_id')::uuid,a.report->>'snapshot',pg_relation_filenode(k.relid),"
        "r.pk,r.signature,coalesce(e.rows,'[]') FROM branchlab_g0.repair_attempts a "
        "JOIN branchlab_g0.graphs g ON g.id=a.source JOIN branchlab_g0.graphs s ON s.id=a.scratch "
        "JOIN branchlab_g0.logical_transactions t ON t.active_graph=a.source AND t.owner=session_user "
        "CROSS JOIN required k JOIN branchlab_g0.relations r ON r.graph=g.id AND r.relid=k.relid "
        "LEFT JOIN external e ON e.relid=k.relid WHERE a.source=$1->>'graph' AND a.id=($1->>'attempt_id')::uuid "
        "AND a.xid=pg_current_xact_id() AND a.report->>'snapshot'=pg_current_snapshot()::text "
        "RETURNING relation,external_rows,signature) "
        "SELECT jsonb_build_object('actual_mode','frame','requested_mode','frame',"
        "'full_acquisition_scans',%s,'reused_full_observation',%s,"
        "'relations',coalesce(jsonb_agg(jsonb_build_object('table_id',relation::bigint,"
        "'rows',jsonb_array_length(external_rows),'columns',jsonb_array_length(signature),"
        "'bytes',pg_column_size(external_rows)) ORDER BY relation),'[]'),"
        "'storage_bytes',coalesce(sum(pg_column_size(external_rows)),0),"
        "'complete',count(*)=(SELECT count(*) FROM required)) FROM stored",MyDatabaseId,
        acquired ? "count(*)" : "0",acquired ? "false" : "true"),args);
    /* A missing scope or a local business write aborts the whole attempt. */
    bl_repair_require("SELECT ($1->>'complete')::bool",bl_repair_parse(stats),
        "could not bind complete repair frame to this transaction or business source");
    bl_repair_query("SELECT relation::bigint FROM branchlab_g0.repair_read_frames "
                    "WHERE attempt=($1->>'attempt_id')::uuid",p);
    for (uint64 row=0; row<SPI_processed; row++)
        check_local_writes((Oid)pg_strtoint64(bl_repair_cell(row,1)));
    return stats;
}

static const char frame_identity[] =
    "FROM branchlab_g0.repair_read_frames f JOIN branchlab_g0.repair_attempts a ON a.id=f.attempt "
    "JOIN branchlab_g0.graphs g ON g.id=a.source AND g.start_xid=f.source_start "
    "JOIN branchlab_g0.graphs s ON s.id=a.scratch AND s.start_xid=f.scratch_start "
    "JOIN branchlab_g0.logical_transactions t ON t.id=f.transaction_id "
    "AND t.active_graph=a.source AND t.generation=f.generation AND t.owner=session_user "
    "JOIN branchlab_g0.relations r ON r.graph=a.scratch AND r.relid=f.relation "
    "WHERE a.id=($1->>'attempt_id')::uuid AND a.source=$1->>'graph' AND a.scratch=$1->>'scratch' "
    "AND NOT a.finished AND a.xid=f.physical_xid AND f.physical_xid=pg_current_xact_id() "
    "AND f.backend=pg_backend_pid() AND f.backend_start=g.backend_start "
    "AND g.owner=session_user AND f.validation_id::text=$1->>'validation_id' "
    "AND f.snapshot=$1->>'snapshot' AND f.snapshot=pg_current_snapshot()::text "
    "AND f.pk=r.pk AND f.signature=r.signature AND f.filenode=pg_relation_filenode(f.relation)";

Jsonb *
bl_repair_frame_load(Jsonb *attempt, const char *oid)
{
    bl_repair_frame_check_transaction(attempt);
    check_local_writes((Oid)pg_strtoint64(oid));
    return bl_repair_parse(bl_repair_one(psprintf(
        "SELECT jsonb_build_object('snapshot',f.snapshot,'external',f.external_rows) %s "
        "AND f.database_id=%u AND f.relation=%s::oid",frame_identity,MyDatabaseId,oid),attempt));
}

char *
bl_repair_frame_exact(Jsonb *attempt, Jsonb *request, Jsonb *slice, const char *oid)
{
    char *result;
    Jsonb *args=bl_repair_merge(attempt,psprintf("{\"current_request\":%s,\"slice\":%s}",
        JsonbToCString(NULL,&request->root,0),JsonbToCString(NULL,&slice->root,0)));
    char *match=bl_g0_match_expression("h.value","q.body->'logical_dependencies'->0->'filter'",
        "q.body->'logical_dependencies'->0->'predicates'");

    /* Reconstruct full historical rows from this SQL's actual READ edges.
     * Audit historical membership only after the current rows compare equal. */
    result=bl_repair_one(psprintf(
        "WITH q AS MATERIALIZED (SELECT n.id,n.body,r.pk,r.signature "
        "FROM branchlab_g0.nodes n JOIN branchlab_g0.relations r ON r.graph=n.graph AND r.relid=%s "
        "WHERE n.graph=$1->>'graph' AND n.id=($1->>'original')::bigint "
        "AND n.body->'visible_intent_refs'='[]' AND n.body->'write_set_ref'='[]' "
        "AND n.body->'logical_dependencies'=jsonb_build_array(jsonb_build_object("
        "'kind','visible_relation_range','table_id',r.relid::bigint,'empty_results_retained',true,"
        "'filter',coalesce(n.body->'parameters'->'filter','{}'),'predicates',coalesce(n.body->'parameters'->'predicates','[]'))) "
        "AND " BL_EXACT_JSON("coalesce(n.body->'parameters'->'filter','{}')") " = "
        BL_EXACT_JSON("coalesce($1->'current_request'->'filter','{}')") " AND "
        BL_EXACT_JSON("coalesce(n.body->'parameters'->'predicates','[]')") " = "
        BL_EXACT_JSON("coalesce($1->'current_request'->'predicates','[]')") " "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.private_write_set w WHERE w.graph=$1->>'scratch' AND w.relid=r.relid) "
        "AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(r.signature) a WHERE (a->>2)::int NOT IN (20,21,23,1700,16,25,1043)) "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.repair_attempts t "
        "CROSS JOIN LATERAL jsonb_array_elements(coalesce(t.report->'replay_unverifiable_observations',"
        "t.report->'validation_report'->'unverifiable_observations')) u "
        "WHERE t.id=($1->>'attempt_id')::uuid AND u->'read_sql_ids' @> jsonb_build_array(n.id))),"
        "cells AS MATERIALIZED (SELECT d.id,d.kind,d.body FROM q "
        "CROSS JOIN LATERAL (SELECT e.src,e.graph FROM branchlab_g0.edges e "
        "WHERE e.graph=$1->>'graph' AND e.dst=q.id AND e.type='READ' OFFSET 0) e "
        "CROSS JOIN LATERAL (SELECT d.id,d.graph,d.kind,d.body FROM branchlab_g0.nodes d "
        "WHERE d.id=e.src OFFSET 0) d WHERE d.graph=e.graph),"
        "h AS MATERIALIZED (SELECT body->'row_id' key,body->>'version_ref' version,"
        "jsonb_object_agg(body->>'column_id',body->'value_ref') value,count(*) n "
        "FROM cells GROUP BY 1,2),"
        "f AS MATERIALIZED (SELECT * FROM jsonb_to_recordset($1->'slice'->'external') f(key jsonb,value jsonb,version text)),"
        "equal_rows AS MATERIALIZED (SELECT q.* FROM q WHERE "
        "q.body->'read_dependencies'->'data_nodes'=(SELECT coalesce(jsonb_agg(id ORDER BY id),'[]') FROM cells) "
        "AND q.body->'pre_read_keys'=(SELECT coalesce(jsonb_agg(key ORDER BY key),'[]') FROM h) "
        "AND NOT EXISTS(SELECT 1 FROM cells WHERE kind<>'Data' OR body->>'producer' IS NOT NULL "
        "OR body->>'table_id' IS DISTINCT FROM '%s' OR NOT(body ? 'value_ref')) "
        "AND NOT EXISTS(SELECT 1 FROM h FULL JOIN f USING(key) WHERE h.key IS NULL OR f.key IS NULL "
        "OR h.n<>jsonb_array_length(q.signature) OR "
        BL_EXACT_JSON("h.value") " IS DISTINCT FROM " BL_EXACT_JSON("f.value") " "
        "OR h.version IS NULL OR h.version !~ '^[0-9]+:[0-9]+:\\([0-9]+,[0-9]+\\)$') "
        "AND NOT EXISTS(SELECT 1 FROM h GROUP BY key HAVING count(*)<>1)) "
        "SELECT coalesce((SELECT body->'result_ref' FROM equal_rows q WHERE "
        BL_EXACT_JSON("q.body->'result_ref'") " = "
        "(SELECT coalesce(jsonb_agg(h.value ORDER BY h.key),'[]') FROM h WHERE %s)::text COLLATE \"C\"),'null')",
        oid,oid,match),args);
    return strcmp(result,"null") ? result : NULL;
}

void
bl_repair_frame_finish(Jsonb *attempt)
{
    bl_repair_frame_check_transaction(attempt);
    bl_repair_require(psprintf(
        "SELECT (SELECT count(*) %s AND f.database_id=%u)="
        "(SELECT count(*) FROM branchlab_g0.repair_read_frames WHERE attempt=($1->>'attempt_id')::uuid)",
        frame_identity,MyDatabaseId),attempt,"repair frame identity or business source changed");
    /* Verify every candidate SQL's READ set before releasing the frame.
     * The expected set includes unmatched rows and this SQL's actual prior
     * scratch intents. Compare tokens and values separately. */
    bl_repair_require(
        "WITH steps AS MATERIALIZED (SELECT n.id,n.body,f.external_rows,f.relation,s.original "
        "FROM branchlab_g0.repair_steps s JOIN branchlab_g0.nodes n ON n.id=s.candidate AND n.graph=$1->>'scratch' "
        "LEFT JOIN branchlab_g0.repair_read_frames f ON f.attempt=s.attempt "
        "AND f.relation=(n.body->'logical_dependencies'->0->>'table_id')::oid "
        "WHERE s.attempt=($1->>'attempt_id')::uuid AND n.kind='SQL'),"
        "expected_rows AS (SELECT s.id,s.relation,x->'key' key,x->>'version' token,x->'value' value,"
        "NULL::text intent,NULL::bigint producer FROM steps s CROSS JOIN LATERAL jsonb_array_elements(s.external_rows) x "
        "UNION ALL SELECT s.id,s.relation,w.row_id,w.intent_version_ref,w.row_value,w.intent_id::text,w.producer_sql_id "
        "FROM steps s JOIN branchlab_g0.private_write_set w ON w.graph=$1->>'scratch' AND w.relid=s.relation "
        "AND w.producer_sql_id<s.id),"
        "expected AS (SELECT r.id,r.relation,r.key,r.token,v.key col,v.value::text COLLATE \"C\" val,r.intent,r.producer "
        "FROM expected_rows r CROSS JOIN LATERAL jsonb_each(r.value) v),"
        "actual AS (SELECT s.id,(n.body->>'table_id')::oid,n.body->'row_id',n.body->>'version_ref',n.body->>'column_id',"
        "(n.body->'value_ref')::text COLLATE \"C\",n.body->>'intent_id',(n.body->>'producer')::bigint "
        "FROM steps s CROSS JOIN LATERAL (SELECT e.graph,e.src FROM branchlab_g0.edges e "
        "WHERE e.graph=$1->>'scratch' AND e.dst=s.id AND e.type='READ' OFFSET 0) e "
        "CROSS JOIN LATERAL (SELECT n.graph,n.body FROM branchlab_g0.nodes n "
        "WHERE n.id=e.src OFFSET 0) n WHERE n.graph=e.graph) "
        "SELECT NOT EXISTS(SELECT 1 FROM steps s WHERE s.relation IS NULL "
        "OR s.body->>'repair_attempt_id' IS DISTINCT FROM $1->>'attempt_id' "
        "OR s.body->>'source_graph' IS DISTINCT FROM $1->>'graph' "
        "OR s.body->'source_node' IS DISTINCT FROM to_jsonb(s.original) "
        "OR s.body->>'source_validation_id' IS DISTINCT FROM $1->>'validation_id' "
        "OR s.body->'frame_ref' IS DISTINCT FROM jsonb_build_array($1->'attempt_id',s.relation::bigint) "
        "OR s.body->'source_scan_performed' IS DISTINCT FROM 'false'::jsonb) "
        "AND NOT EXISTS((SELECT * FROM expected EXCEPT ALL SELECT * FROM actual) "
        "UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected))",
        attempt,"candidate SQL READ set or provenance differs from the repair frame");
    bl_repair_query("SELECT relation::bigint FROM branchlab_g0.repair_read_frames "
                    "WHERE attempt=($1->>'attempt_id')::uuid",attempt);
    for (uint64 row=0; row<SPI_processed; row++)
        check_local_writes((Oid)pg_strtoint64(bl_repair_cell(row,1)));
    bl_repair_query("DELETE FROM branchlab_g0.repair_read_frames WHERE attempt=($1->>'attempt_id')::uuid",attempt);
}
