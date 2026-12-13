/* Final certification uses G0's raw observations and a fresh locked frame.
 * The receipt and all INSERTs belong to the caller's physical transaction. */
#include "postgres.h"
#include "access/xact.h"
#include "executor/spi.h"
#include "portability/instr_time.h"
#include "utils/builtins.h"
#include "execution_helpers.h"
#include "private_write_set.h"
#include "repair_internal.h"
#include "final_commit.h"
#include "exact_observation.h"
#include "semantic_commit.h"
#include "frozen_graph_runtime.h"

typedef struct FinalRelation
{
    char *oid;
    char *name;
    char *pk;
    char *point_where;
    bool target;
} FinalRelation;

static double
elapsed(instr_time *start)
{
    instr_time now, diff;

    INSTR_TIME_SET_CURRENT(now);
    diff = now;
    INSTR_TIME_SUBTRACT(diff,*start);
    *start = now;
    return INSTR_TIME_GET_MILLISEC(diff);
}

bool
bl_commit_available(Jsonb *p)
{
    return !strcmp(bl_repair_one("SELECT to_regclass('branchlab_g0.commit_receipts') IS NOT NULL",p),"t");
}

bool
bl_commit_has_receipt(Jsonb *p)
{
    return bl_commit_available(p) && !strcmp(bl_repair_one(
        "SELECT EXISTS(SELECT 1 FROM branchlab_g0.commit_receipts "
        "WHERE transaction_id=($1->>'transaction_id')::uuid)",p),"t");
}

char *
bl_commit_receipt(Jsonb *p)
{
    return bl_repair_one(
        "SELECT coalesce((SELECT (to_jsonb(r)-'certificate') || jsonb_build_object('status',"
        "CASE WHEN r.physical_xid=pg_current_xact_id_if_assigned() THEN 'PUBLISHED_PENDING_COMMIT' ELSE 'COMMITTED' END,"
        "'final_read_certificate',r.certificate,'authoritative_for_commit',false) "
        "FROM branchlab_g0.commit_receipts r WHERE r.transaction_id=($1->>'transaction_id')::uuid),"
        "'{\"status\":\"NO_RECEIPT\"}'::jsonb)",p);
}

static FinalRelation *
lock_relations(Jsonb *source, uint64 *count, double *acquire_ms,
               instr_time *first_request, instr_time *all_acquired)
{
    FinalRelation *relations;
    uint64 i;
    instr_time acquire;

    bl_repair_query(
        "SELECT r.relid::text,format('%I.%I',n.nspname,c.relname),r.pk::text,"
        "EXISTS(SELECT 1 FROM branchlab_g0.private_write_set w WHERE w.graph=r.graph AND w.relid=r.relid) "
        "FROM branchlab_g0.relations r JOIN pg_class c ON c.oid=r.relid "
        "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE r.graph=$1->>'graph' ORDER BY r.relid",source);
    *count = SPI_processed;
    if (*count>128)
        elog(ERROR,"final certification supports at most 128 registered relations");
    relations = palloc0(sizeof(FinalRelation)*Max(*count,1));
    for (i=0;i<*count;i++)
    {
        relations[i].oid = bl_repair_cell(i,1);
        relations[i].name = bl_repair_cell(i,2);
        relations[i].pk = bl_repair_cell(i,3);
        relations[i].target = !strcmp(bl_repair_cell(i,4),"t");
    }
    bl_repair_require(psprintf("SELECT count(*)=" UINT64_FORMAT " FROM branchlab_g0.relations "
        "WHERE graph=$1->>'graph'",*count),source,"registered final relation is missing");
    INSTR_TIME_SET_CURRENT(acquire);
    *first_request=acquire;
    for (i=0;i<*count;i++)
        bl_g0_run_source(psprintf("LOCK TABLE ONLY %s IN %s MODE",relations[i].name,
            relations[i].target ? "SHARE ROW EXCLUSIVE":"SHARE"),source,false);
    *acquire_ms=elapsed(&acquire);
    *all_acquired=acquire;
    for (i=0;i<*count;i++)
    {
        FinalRelation *r = &relations[i];
        char *pk, *oid;
        Jsonb *p = bl_repair_parse(bl_repair_one(psprintf("SELECT $1 || jsonb_build_object('relation',%s)",
            quote_literal_cstr(r->name)),source));

        bl_g0_validate_current_relation(p,&pk,&oid);
        if (strcmp(oid,r->oid) || strcmp(pk,r->pk))
            elog(ERROR,"final relation OID or primary key changed");
        bl_g0_run_current_catalog(psprintf(
            "SELECT c.relpersistence='p' AND NOT EXISTS(SELECT 1 FROM pg_attribute a "
            "LEFT JOIN pg_collation co ON co.oid=a.attcollation WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped "
            "AND (a.atttypid NOT IN (20,21,23,1700,16,25,1043) OR (a.attcollation<>0 AND NOT co.collisdeterministic))) "
            "AND EXISTS(SELECT 1 FROM pg_index i JOIN pg_class ic ON ic.oid=i.indexrelid JOIN pg_am am ON am.oid=ic.relam "
            "WHERE i.indrelid=c.oid AND i.indisprimary AND i.indisvalid AND i.indisready AND i.indimmediate AND am.amname='btree' "
            "AND NOT EXISTS(SELECT 1 FROM unnest(i.indclass) op(oid) JOIN pg_opclass o ON o.oid=op.oid "
            "WHERE o.opcnamespace<>'pg_catalog'::regnamespace OR NOT o.opcdefault)) "
            "FROM pg_class c WHERE c.oid=%s::oid",r->oid),p);
        if (SPI_processed!=1 || strcmp(bl_repair_cell(0,1),"t"))
            elog(ERROR,"final certification requires permanent exact typed relations with default primary key semantics");
        if (r->target)
            bl_pws_validate_target(p,oid);
        r->point_where=bl_point_predicate(source,oid,true);
    }
    return relations;
}

static Jsonb *
scan_locked(Jsonb *source, const FinalRelation *relations, uint64 count)
{
    StringInfoData sql, locks;
    uint64 i;

    initStringInfo(&sql);
    initStringInfo(&locks);
    appendStringInfoString(&sql,"WITH frame(table_id,row_id,value,version_ref) AS (");
    appendStringInfoChar(&locks,'[');
    for (i=0;i<count;i++)
    {
        const FinalRelation *r = &relations[i];

        appendStringInfo(&sql,"%s(SELECT %s::oid,(SELECT jsonb_object_agg(k,to_jsonb(t.*)->k) "
            "FROM unnest(%s::text[]) k),to_jsonb(t.*),"
            "pg_relation_filenode(t.tableoid)::text || ':' || t.xmin::text || ':' || t.ctid::text "
            "FROM ONLY %s t%s LIMIT 10001)",i?" UNION ALL ":"",r->oid,quote_literal_cstr(r->pk),r->name,r->point_where);
        appendStringInfo(&locks,"%s{\"table_id\":%s,\"mode\":\"%s\"}",i?",":"",r->oid,
            r->target?"SHARE ROW EXCLUSIVE":"SHARE");
    }
    if (!count)
        appendStringInfoString(&sql,"SELECT NULL::oid,NULL::jsonb,NULL::jsonb,NULL::text WHERE false");
    appendStringInfoString(&sql,") SELECT jsonb_build_object('snapshot',pg_current_snapshot()::text,"
        "'max_rows',coalesce((SELECT max(n) FROM (SELECT count(*) n FROM frame GROUP BY table_id) g),0),"
        "'frame',coalesce((SELECT jsonb_agg(to_jsonb(f) ORDER BY table_id,row_id) FROM frame f),'[]'))");
    appendStringInfoChar(&locks,']');
    /* A read_only=false SPI execution in RC establishes the post-lock
     * snapshot. All business rows and the empty-frame anchor use this SELECT. */
    bl_g0_run_source(sql.data,source,false);
    if (SPI_processed!=1)
        elog(ERROR,"missing final snapshot");
    return bl_repair_merge(bl_repair_parse(bl_repair_cell(0,1)),psprintf("{\"locks\":%s}",locks.data));
}

/*
 * h reconstructs each SQL's raw rows using actual READ edges. The row
 * cardinality and column checks precede any acceptance of a reconstructed
 * result. cur contains that SQL's exact historical private prefix.
 */
#if defined(BRANCHLAB_COMPARE_CERTIFICATION) || defined(BRANCHLAB_REFERENCE_CERTIFICATION)
static Jsonb *
bl_certify_frame_reference(Jsonb *p, Jsonb *frame)
{
    const char *match = bl_g0_match_expression("v.value","q.dep->'filter'","q.dep->'predicates'");

    p = bl_repair_merge(p,psprintf("{\"frame\":%s}",JsonbToCString(NULL,&frame->root,0)));
    return bl_repair_parse(bl_repair_one(psprintf(
        "WITH f AS MATERIALIZED (SELECT * FROM jsonb_to_recordset($1->'frame') "
        "AS x(table_id oid,row_id jsonb,value jsonb,version_ref text)),"
        "w AS MATERIALIZED (SELECT * FROM branchlab_g0.private_write_set WHERE graph=$1->>'graph'),"
        "q AS MATERIALIZED (SELECT n.id,n.body,n.body->'logical_dependencies'->0 dep,r.relid,r.pk,r.signature,"
        "n.body ? 'intent_id' writing FROM branchlab_g0.nodes n LEFT JOIN branchlab_g0.relations r "
        "ON r.graph=n.graph AND r.relid=(n.body->'logical_dependencies'->0->>'table_id')::oid "
        "WHERE n.graph=$1->>'graph' AND n.kind='SQL'),"
        "raw AS MATERIALIZED (SELECT e.dst sql_id,d.id data_id,d.kind,d.body b FROM branchlab_g0.edges e "
        "JOIN branchlab_g0.nodes d ON d.graph=e.graph AND d.id=e.src "
        "WHERE e.graph=$1->>'graph' AND e.type='READ'),"
        "h AS MATERIALIZED (SELECT sql_id,b->'table_id' table_id,b->'row_id' row_id,b->>'version_ref' version_ref,"
        "b->>'producer' IS NOT NULL own,count(*) cells,count(DISTINCT b->>'column_id') columns,"
        "jsonb_object_agg(coalesce(b->>'column_id',''),b->'value_ref') value,"
        "jsonb_agg(data_id ORDER BY data_id) data_ids "
        "FROM raw GROUP BY 1,2,3,4,5),"
        "cur AS MATERIALIZED (SELECT q.id sql_id,f.row_id,f.value,f.version_ref,false own FROM q JOIN f ON f.table_id=q.relid "
        "UNION ALL SELECT q.id,w.row_id,w.row_value,w.intent_version_ref,true FROM q JOIN w ON w.relid=q.relid "
        "AND q.body->'visible_intent_refs' @> jsonb_build_array(w.intent_id::text)),"
        "pairs AS MATERIALIZED (SELECT coalesce(h.sql_id,c.sql_id) sql_id,coalesce(h.row_id,c.row_id) row_id,"
        "coalesce(h.own,c.own) own,h.version_ref old_token,c.version_ref new_token,h.data_ids,"
        "h.value old_value,c.value new_value," BL_EXACT_JSON("h.value") " IS NOT DISTINCT FROM "
        BL_EXACT_JSON("c.value") " equal_value "
        "FROM h FULL JOIN cur c ON h.sql_id=c.sql_id AND h.row_id=c.row_id AND h.own=c.own),"
        "checks AS MATERIALIZED (SELECT q.id, q.relid, q.body->'visible_intent_refs' refs,"
        "(q.body->'pre_read_keys')::text historical_keys,"
        "(SELECT coalesce(jsonb_agg(v.row_id ORDER BY v.row_id),'[]') FROM cur v WHERE v.sql_id=q.id)::text new_keys,"
        "q.writing OR " BL_EXACT_JSON("q.body->'result_ref'") " IS NOT DISTINCT FROM (SELECT "
        BL_EXACT_JSON("coalesce(jsonb_agg(v.value ORDER BY v.row_id),'[]')") " FROM cur v WHERE v.sql_id=q.id AND %s) result_equal,"
        "CASE WHEN $1->>'mode'='semantic_commit' AND NOT q.writing THEN (SELECT "
        "coalesce(jsonb_agg(v.row_id ORDER BY v.row_id),'[]') FROM cur v WHERE v.sql_id=q.id AND %s) END matched_keys,"
        "CASE WHEN $1->>'mode'='semantic_commit' AND NOT q.writing THEN (SELECT "
        "coalesce(jsonb_agg(v.row_id ORDER BY v.row_id),'[]') FROM h v WHERE v.sql_id=q.id AND %s) END old_matched_keys,"
        "(SELECT count(*) FROM cur v WHERE v.sql_id=q.id) current_rows,"
        "(SELECT coalesce(jsonb_agg(h.row_id ORDER BY h.row_id),'[]') FROM h WHERE h.sql_id=q.id)::text reconstructed_keys,"
        "q.writing OR " BL_EXACT_JSON("q.body->'result_ref'") " IS NOT DISTINCT FROM (SELECT "
        BL_EXACT_JSON("coalesce(jsonb_agg(v.value ORDER BY v.row_id),'[]')") " FROM h v WHERE v.sql_id=q.id AND %s) historical_result_valid "
        "FROM q),"
        "write_checks AS MATERIALIZED (SELECT w.intent_id,w.producer_sql_id,w.relid,w.row_id,f.version_ref "
        "FROM w LEFT JOIN f ON f.table_id=w.relid AND f.row_id=w.row_id),"
        "flags AS (SELECT "
        "EXISTS(SELECT 1 FROM write_checks WHERE version_ref IS NOT NULL) collision,"
        "EXISTS(SELECT 1 FROM q WHERE relid IS NULL OR dep->>'kind' IS DISTINCT FROM 'visible_relation_range' OR "
        "dep->'filter' IS DISTINCT FROM coalesce(body->'parameters'->'filter','{}') OR "
        "dep->'predicates' IS DISTINCT FROM coalesce(body->'parameters'->'predicates','[]') OR "
        "jsonb_typeof(body->'snapshot') IS DISTINCT FROM 'string' OR "
        "body->'read_dependencies'->'logical_reads' IS DISTINCT FROM jsonb_build_array(q.id) OR "
        "body->'read_dependencies'->'data_nodes' IS DISTINCT FROM "
        "(SELECT coalesce(jsonb_agg(raw.data_id ORDER BY raw.data_id),'[]') FROM raw WHERE raw.sql_id=q.id) OR "
        "jsonb_array_length(body->'logical_dependencies')<>CASE WHEN writing THEN 2 ELSE 1 END OR "
        "(writing AND (body->'logical_dependencies'->1->>'kind' IS DISTINCT FROM 'insert_constraint_existence' OR "
        "body->'logical_dependencies'->1->'table_id' IS DISTINCT FROM dep->'table_id'))) OR "
        "EXISTS(SELECT 1 FROM raw LEFT JOIN q ON q.id=raw.sql_id WHERE q.id IS NULL OR raw.kind<>'Data' OR NOT(raw.b ? 'value_ref')) OR "
        "EXISTS(SELECT 1 FROM h LEFT JOIN q ON q.id=h.sql_id WHERE q.relid IS NULL OR h.table_id IS DISTINCT FROM to_jsonb(q.relid::bigint) "
        "OR h.cells<>jsonb_array_length(q.signature) OR h.columns<>h.cells OR "
        "h.row_id IS DISTINCT FROM (SELECT jsonb_object_agg(k,h.value->k) FROM unnest(q.pk) k) "
        "OR (NOT h.own AND (h.version_ref IS NULL OR h.version_ref !~ '^[0-9]+:[0-9]+:[(][0-9]+,[0-9]+[)]$'))) OR "
        "EXISTS(SELECT 1 FROM h GROUP BY sql_id,row_id HAVING count(*)<>1) OR "
        "EXISTS(SELECT 1 FROM checks WHERE historical_keys IS DISTINCT FROM reconstructed_keys OR NOT historical_result_valid "
        "OR current_rows>10000) OR EXISTS(SELECT 1 FROM pairs WHERE own AND "
        "(NOT equal_value OR old_token IS DISTINCT FROM new_token)) OR "
        "EXISTS(SELECT 1 FROM pairs WHERE NOT own AND old_token=new_token AND NOT equal_value) OR "
        "EXISTS(SELECT 1 FROM f GROUP BY table_id,row_id HAVING count(*)>1) OR "
        "EXISTS(SELECT 1 FROM (SELECT q.relid,h.value FROM h JOIN q ON q.id=h.sql_id "
        "UNION ALL SELECT table_id,value FROM f) v LEFT JOIN branchlab_g0.relations r "
        "ON r.graph=$1->>'graph' AND r.relid=v.relid WHERE r.relid IS NULL OR "
        "(SELECT count(*) FROM jsonb_object_keys(v.value))<>jsonb_array_length(r.signature) OR "
        "EXISTS(SELECT 1 FROM jsonb_array_elements(r.signature) a WHERE NOT(v.value ? (a->>1)) OR "
        "(a->>2)::int NOT IN (20,21,23,1700,16,25,1043) OR "
        "(v.value->(a->>1)='null' AND (a->>4)::boolean) OR "
        "(v.value->(a->>1)<>'null' AND jsonb_typeof(v.value->(a->>1))<>CASE WHEN (a->>2)::int=16 THEN 'boolean' "
        "WHEN (a->>2)::int IN (25,1043) THEN 'string' ELSE 'number' END))) malformed,"
        "EXISTS(SELECT 1 FROM checks WHERE historical_keys IS DISTINCT FROM new_keys OR NOT result_equal) OR "
        "EXISTS(SELECT 1 FROM pairs WHERE NOT own AND (NOT equal_value OR "
        "($1->>'mode'='strict_version' AND old_token IS DISTINCT FROM new_token))) changed) "
        "SELECT jsonb_build_object('status',CASE WHEN collision THEN 'WRITE_BLOCKED' WHEN malformed THEN 'UNVERIFIABLE' "
        "WHEN changed THEN 'REFRESH_REQUIRED' ELSE 'CERTIFIED' END,'graph',$1->'graph','mode',$1->'mode',"
        "'generation',$1->'generation','snapshot',$1->'snapshot','locks',$1->'locks','raw_cell_count',(SELECT count(*) FROM raw),"
        "'per_sql',(SELECT coalesce(jsonb_agg(jsonb_build_object('sql_id',id,'table_id',relid::bigint,'own_prefix',refs,"
        "'full_key_set_equal',historical_keys IS NOT DISTINCT FROM new_keys,'query_result_equal',result_equal,"
        "'current_rows',current_rows) || CASE WHEN $1->>'mode'='semantic_commit' THEN jsonb_build_object("
        "'matched_keys',matched_keys,'historical_matched_keys',old_matched_keys,'matched_keys_equal',"
        BL_EXACT_JSON("matched_keys") " IS NOT DISTINCT FROM " BL_EXACT_JSON("old_matched_keys") ") ELSE '{}' END ORDER BY id),'[]') FROM checks),"
        "'write_checks',(SELECT coalesce(jsonb_agg(to_jsonb(wc) ORDER BY producer_sql_id),'[]') FROM write_checks wc),"
        "'external_row_evidence',(SELECT coalesce(jsonb_agg(to_jsonb(e) ORDER BY sql_id,row_id),'[]') FROM pairs e WHERE NOT own),"
        "'version_repair_entries',(SELECT coalesce(jsonb_agg(jsonb_build_object('sql_id',sql_id,'row_id',row_id,"
        "'old_token',old_token,'new_token',new_token,'data_ids',data_ids,'reason','exact_full_frame') ORDER BY sql_id,row_id),'[]') "
        "FROM pairs WHERE NOT own AND old_token IS DISTINCT FROM new_token AND equal_value AND NOT changed AND NOT malformed "
        "AND NOT collision AND $1->>'mode'='exact_refresh'),"
        "'certified_under_locks',NOT(collision OR malformed OR changed) AND ($1 ? 'locks'),"
        "'authoritative_for_commit',false) FROM flags",match,match,match,match),p));
}
#endif

GraphRuntime *
bl_prepare_raw_certification(Jsonb *p)
{
#ifdef BRANCHLAB_REFERENCE_CERTIFICATION
    return NULL;
#else
    return bl_graph_runtime_load(p);
#endif
}

Jsonb *
bl_certify_frame(GraphRuntime *runtime,Jsonb *p,Jsonb *frame,char **metrics)
{
#ifdef BRANCHLAB_REFERENCE_CERTIFICATION
    return bl_certify_frame_reference(p,frame);
#else
    Jsonb *native = bl_graph_runtime_certify(runtime,p,frame,metrics);

#ifdef BRANCHLAB_COMPARE_CERTIFICATION
    Jsonb *reference = bl_certify_frame_reference(p,frame);
    char *left = JsonbToCString(NULL,&native->root,0);
    char *right = JsonbToCString(NULL,&reference->root,0);

    if (strcmp(left,right))
    {
        JsonbIterator *iter=JsonbIteratorInit(&native->root);
        JsonbIteratorToken token;
        JsonbValue item;

        while ((token=JsonbIteratorNext(&iter,&item,true))!=WJB_DONE)
            if (token==WJB_KEY)
            {
                char *key=pnstrdup(item.val.string.val,item.val.string.len);
                char *actual=bl_repair_json(bl_repair_field(native,key));
                char *expected=bl_repair_json(bl_repair_field(reference,key));

                if (strcmp(actual,expected))
                    ereport(ERROR,(errmsg("native/reference certification differs in %s",key),
                        errdetail("Native %.500s; reference %.500s",actual,expected)));
            }
        elog(ERROR,"native/reference certification differs");
    }
#endif
    return native;
#endif
}

static char *
publish(Jsonb *p, const FinalRelation *relations, uint64 relation_count)
{
    StringInfoData out;
    char **intents;
    uint64 count, i;

    bl_repair_query("SELECT to_jsonb(w)-'graph' FROM branchlab_g0.private_write_set w "
                    "WHERE graph=$1->>'graph' ORDER BY producer_sql_id",p);
    count = SPI_processed;
    intents = palloc(sizeof(char *)*Max(count,1));
    for (i=0;i<count;i++)
        intents[i] = bl_repair_cell(i,1);
    initStringInfo(&out);
    appendStringInfoChar(&out,'[');
    for (i=0;i<count;i++)
    {
        Jsonb *w = bl_repair_parse(intents[i]);
        const char *oid = bl_repair_one("SELECT $1->>'relid'",w);
        const char *columns;
        const char *returned;
        uint64 r;

        for (r=0;r<relation_count && strcmp(relations[r].oid,oid);r++);
        if (r==relation_count || !relations[r].target)
            elog(ERROR,"intent target is not locked for publication");
        columns = bl_repair_one("SELECT string_agg(quote_ident(key),',' ORDER BY key) "
                                 "FROM jsonb_object_keys($1->'row_value') key",w);
        bl_g0_run_source(psprintf(
            "INSERT INTO %s AS t (%s) SELECT %s FROM jsonb_populate_record(NULL::%s,$1->'row_value') "
            "RETURNING jsonb_build_object('intent_id',$1->'intent_id','producer_sql_id',$1->'producer_sql_id',"
            "'table_id',t.tableoid::oid,'row_id',(SELECT jsonb_object_agg(k,to_jsonb(t.*)->k) FROM unnest(%s::text[]) k),"
            "'row',to_jsonb(t.*),'version_ref',pg_relation_filenode(t.tableoid)::text || ':' || t.xmin::text || ':' || t.ctid::text)",
            relations[r].name,columns,columns,relations[r].name,quote_literal_cstr(relations[r].pk)),w,false);
        if (SPI_processed!=1)
            elog(ERROR,"publication must return exactly one row");
        returned = bl_repair_cell(0,1);
        w = bl_repair_merge(w,psprintf("{\"returned\":%s}",returned));
        bl_repair_require("SELECT " BL_EXACT_JSON("$1->'row_value'") " IS NOT DISTINCT FROM " BL_EXACT_JSON("$1->'returned'->'row'") " "
            "AND $1->'row_id' IS NOT DISTINCT FROM $1->'returned'->'row_id' "
            "AND $1->'relid'=$1->'returned'->'table_id'",w,"published row differs from certified intent");
        appendStringInfo(&out,"%s%s",i?",":"",returned);
        if (out.len>64*1024*1024)
            elog(ERROR,"publication mapping exceeds 64 MiB");
    }
    appendStringInfoChar(&out,']');
    return out.data;
}

static void
check_intent_values(Jsonb *source, const FinalRelation *relations, uint64 relation_count)
{
    char **intents;
    uint64 count, i;

    bl_repair_query("SELECT jsonb_build_object('graph',w.graph,'oid',w.relid::bigint,'value',w.row_value,"
        "'values',n.body->'parameters'->'values','result',n.body->'result_ref') "
        "FROM branchlab_g0.private_write_set w JOIN branchlab_g0.nodes n ON n.graph=w.graph AND n.id=w.producer_sql_id "
        "WHERE w.graph=$1->>'graph' ORDER BY w.producer_sql_id",source);
    count = SPI_processed;
    intents = palloc(sizeof(char *)*Max(count,1));
    for (i=0;i<count;i++)
        intents[i] = bl_repair_cell(i,1);
    for (i=0;i<count;i++)
    {
        Jsonb *intent = bl_repair_parse(intents[i]);
        const char *oid = bl_repair_one("SELECT $1->>'oid'",intent);
        const char *normalized;
        uint64 r;

        for (r=0;r<relation_count && strcmp(relations[r].oid,oid);r++);
        if (r==relation_count || !relations[r].target)
            elog(ERROR,"intent target is not registered");
        normalized = bl_pws_normalize(intent,relations[r].name,oid);
        intent = bl_repair_merge(intent,psprintf("{\"normalized\":%s}",normalized));
        bl_repair_require("SELECT " BL_EXACT_JSON("$1->'normalized'") "=" BL_EXACT_JSON("$1->'value'") " AND "
            BL_EXACT_JSON("jsonb_build_array($1->'normalized')") "=" BL_EXACT_JSON("$1->'result'"),
            intent,"intent no longer matches normalized historical parameters");
    }
}

char *
bl_final_commit(Jsonb *p, Jsonb *source, bool physical)
{
    instr_time phase, preflight, first_request, all_acquired;
    double committable_ms, exact_reuse_ms, preflight_ms, authority_ms=0;
    double lock_ms, acquire_ms, frame_ms, certify_ms, semantic_ms=0, dml_ms, assembly_ms;
    uint64 relation_count;
    FinalRelation *relations;
    Jsonb *observed, *certificate;
    char *publication;
    Jsonb *timings;
    FinalAuthorityWitness *witness=NULL;
    GraphRuntime *runtime;
    char *runtime_metrics=NULL;
    bool exact_valid;

    if (!IsTransactionBlock() || XactIsoLevel!=XACT_READ_COMMITTED || XactReadOnly || IsSubTransaction())
        elog(ERROR,"publication requires explicit top-level read-write READ COMMITTED transaction");
    if (bl_commit_has_receipt(p))
    {
        bl_repair_require("SELECT mode=$1->>'mode' FROM branchlab_g0.commit_receipts "
            "WHERE transaction_id=($1->>'transaction_id')::uuid",p,"commit receipt mode mismatch");
        return bl_commit_receipt(p);
    }
    if (!strcmp(bl_repair_one("SELECT EXISTS(SELECT 1 FROM branchlab_g0.transaction_generations "
        "WHERE transaction_id=($1->>'transaction_id')::uuid AND state IN ('BUILDING','READY'))",p),"t"))
        return "{\"status\":\"CANDIDATE_PENDING\",\"authoritative_for_commit\":false}";
    INSTR_TIME_SET_CURRENT(phase);
    preflight=phase;
    if (physical)
    {
        bl_repair_check_templates(source);
        bl_pws_validate_history(source);
    }
    else
        bl_generation_check_committable(p,source);
    committable_ms=elapsed(&phase);
    exact_valid=bl_validate_exact_reuse_lineage(source);
    exact_reuse_ms=elapsed(&phase);
    if (!exact_valid)
        return psprintf("{\"status\":\"UNVERIFIABLE\",\"authoritative_for_commit\":false,"
            "\"final_read_certificate\":{\"status\":\"UNVERIFIABLE\","
            "\"semantic_reason\":\"invalid_historical_exact_reuse\",\"certified_under_locks\":false},"
            "\"timings\":{\"committable_ms\":%.6f,\"exact_reuse_audit_ms\":%.6f,\"preflight_ms\":%.6f,"
            "\"authority_audit_count\":0}}",committable_ms,exact_reuse_ms,elapsed(&preflight));
    if (!strcmp(bl_repair_one("SELECT $1->>'mode'",p),"semantic_commit"))
    {
        witness=bl_prepare_final_authority(p,source);
        authority_ms=elapsed(&phase);
    }
    runtime=bl_prepare_raw_certification(p);
    preflight_ms=elapsed(&preflight);
    INSTR_TIME_SET_CURRENT(phase);
    relations = lock_relations(source,&relation_count,&acquire_ms,&first_request,&all_acquired);
    bl_repair_require(
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.nodes n WHERE n.graph=$1->>'graph' AND n.kind='SQL' "
        "AND to_regclass(n.body->'parameters'->>'relation')::oid IS DISTINCT FROM "
        "(n.body->'logical_dependencies'->0->>'table_id')::oid)",source,"historical relation name or OID changed");
    lock_ms = elapsed(&phase);
    observed = scan_locked(source,relations,relation_count);
    bl_repair_require("SELECT ($1->>'max_rows')::int<=10000",observed,"final frame exceeds 10000 rows per relation");
    frame_ms = elapsed(&phase);
    p = bl_repair_merge(p,bl_repair_one("SELECT $1-'frame'-'max_rows'",observed));
    check_intent_values(source,relations,relation_count);
    certificate = bl_certify_frame(runtime,p,JsonbValueToJsonb(bl_repair_field(observed,"frame")),&runtime_metrics);
    certify_ms = elapsed(&phase);
    if (witness)
    {
        certificate = bl_certify_semantic(p,certificate,witness);
        semantic_ms = elapsed(&phase);
    }
    timings=bl_repair_parse(psprintf(
        "{\"preflight_ms\":%.6f,\"committable_ms\":%.6f,\"exact_reuse_audit_ms\":%.6f,"
        "\"authority_prelock_ms\":%.6f,\"authority_locked_ms\":0,\"authority_audit_count\":%d,"
        "\"authority_audit\":%s,\"lock_and_catalog_ms\":%.6f,\"lock_acquisition_ms\":%.6f,"
        "\"frame_ms\":%.6f,\"certification_ms\":%.6f,\"semantic_certification_ms\":%.6f,\"native_runtime\":%s,\"frozen_runtime\":%s}",
        preflight_ms,committable_ms,exact_reuse_ms,authority_ms,bl_final_authority_audits(witness),
        witness ? bl_final_authority_timings(witness):"null",lock_ms,acquire_ms,frame_ms,certify_ms,semantic_ms,
        runtime_metrics ? runtime_metrics:"null",bl_final_frozen_metrics(witness)));
    if (strcmp(bl_repair_one("SELECT ($1->>'status' IN ('CERTIFIED','CERTIFIED_SEMANTIC'))",certificate),"t"))
    {
        Jsonb *refusal;

        timings=bl_repair_merge(timings,psprintf(
            "{\"first_lock_request_to_decision_ms\":%.6f,\"all_locks_acquired_to_decision_ms\":%.6f}",
            elapsed(&first_request),elapsed(&all_acquired)));
        refusal = bl_repair_merge(p,psprintf(
            "{\"certificate\":%s,\"timings\":%s}",JsonbToCString(NULL,&certificate->root,0),
            JsonbToCString(NULL,&timings->root,0)));

        return bl_repair_one("SELECT jsonb_build_object('status',$1->'certificate'->'status',"
            "'final_read_certificate',$1->'certificate','timings',$1->'timings','authoritative_for_commit',false)",refusal);
    }
    /* A refusal must leave the original graph available for normal adoption.
     * Register the terminal generation only after strict locked certification. */
    if (physical)
    {
        bl_repair_query("INSERT INTO branchlab_g0.logical_transactions"
            "(id,active_graph,backend_start,max_repairs,task) "
            "SELECT ($1->>'transaction_id')::uuid,id,backend_start,1,'{}'::jsonb "
            "FROM branchlab_g0.graphs WHERE id=$1->>'graph'",p);
        bl_repair_query("INSERT INTO branchlab_g0.transaction_generations"
            "(transaction_id,graph,generation,state,stage) VALUES "
            "(($1->>'transaction_id')::uuid,$1->>'graph',0,'ACTIVE','G0_COMMITTED')",p);
    }
    publication = publish(p,relations,relation_count);
    dml_ms = elapsed(&phase);
    p = bl_repair_merge(p,psprintf("{\"certificate\":%s,\"publication\":%s}",
        JsonbToCString(NULL,&certificate->root,0),publication));
    assembly_ms = elapsed(&phase);
    timings=bl_repair_merge(timings,psprintf(
        "{\"dml_ms\":%.6f,\"receipt_assembly_ms\":%.6f,\"first_lock_request_to_receipt_ms\":%.6f,"
        "\"all_locks_acquired_to_receipt_ms\":%.6f}",dml_ms,assembly_ms,elapsed(&first_request),elapsed(&all_acquired)));
    p=bl_repair_merge(p,psprintf("{\"timings\":%s}",JsonbToCString(NULL,&timings->root,0)));
    bl_repair_query(
        "INSERT INTO branchlab_g0.commit_receipts(transaction_id,graph,generation,mode,snapshot,certificate,publication,digest,timings) "
        "SELECT ($1->>'transaction_id')::uuid,$1->>'graph',($1->>'generation')::int,$1->>'mode',$1->>'snapshot',"
        "$1->'certificate',$1->'publication',encode(sha256(convert_to(jsonb_build_array($1->'certificate',$1->'publication')::text,'UTF8')),'hex'),"
        "$1->'timings'",p);
    bl_frozen_invalidate();
    return bl_commit_receipt(p);
}
