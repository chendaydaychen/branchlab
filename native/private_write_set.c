/* Private INSERT intents only. No business INSERT/UPDATE/DELETE exists here. */
#include "postgres.h"
#include "catalog/pg_type_d.h"
#include "executor/spi.h"
#include "utils/builtins.h"
#include "utils/jsonb.h"
#include "utils/snapmgr.h"
#include "execution_helpers.h"
#include "private_write_set.h"

static void
query(const char *sql,Jsonb *p)
{
    Oid type=JSONBOID;
    Datum value=JsonbPGetDatum(p);
    if (SPI_execute_with_args(sql,1,&type,&value,NULL,false,0)<0) elog(ERROR,"private write set SPI failure");
}

static char *
cell(int col)
{
    char *v=SPI_getvalue(SPI_tuptable->vals[0],SPI_tuptable->tupdesc,col);
    if (!v) elog(ERROR,"missing PWS metadata");
    return pstrdup(v);
}

static char *
one(const char *sql,Jsonb *p)
{
    query(sql,p);
    if (SPI_processed!=1) elog(ERROR,"missing private write set record");
    return cell(1);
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

static Jsonb *
fields(Jsonb *p,const char *f)
{
    return parse(one(psprintf("SELECT $1 || %s::jsonb",quote_literal_cstr(f)),p));
}

void
bl_pws_keys(Jsonb *p,const char *allowed)
{
    JsonbIterator *it=JsonbIteratorInit(&p->root);
    JsonbValue v;
    JsonbIteratorToken t;
    while ((t=JsonbIteratorNext(&it,&v,true))!=WJB_DONE)
        if (t==WJB_KEY && (memchr(v.val.string.val,',',v.val.string.len) ||
            !strstr(allowed,psprintf(",%.*s,",v.val.string.len,v.val.string.val))))
            elog(ERROR,"unknown field in staged execution protocol");
}

bool
bl_pws_is_staged(Jsonb *p)
{
    if (strcmp(one("SELECT to_regclass('branchlab_g0.private_write_set') IS NOT NULL",p),"t")) return false;
    return !strcmp(one("SELECT execution_mode FROM branchlab_g0.graphs WHERE id=$1->>'graph'",p),"staged");
}

bool
bl_pws_has_table(Jsonb *p,Oid oid)
{
    return !strcmp(one(psprintf("SELECT EXISTS(SELECT 1 FROM branchlab_g0.private_write_set WHERE graph=$1->>'graph' AND relid=%u::oid)",oid),p),"t");
}

void
bl_pws_validate_target(const char *oid)
{
    /* Latest catalog only; business snapshots remain the source statement / RR. */
    static SPIPlanPtr target;
    static const char sql[] =
        "SELECT has_table_privilege(session_user,$1::oid,'SELECT') AND has_table_privilege(session_user,$1::oid,'INSERT') "
        "AND NOT EXISTS(SELECT 1 FROM pg_attrdef WHERE adrelid=$1::oid) "
        "AND NOT EXISTS(SELECT 1 FROM pg_attribute a LEFT JOIN pg_collation co ON co.oid=a.attcollation "
        "WHERE a.attrelid=$1::oid AND a.attnum>0 AND NOT a.attisdropped AND (a.attgenerated<>'' OR a.attidentity<>'' "
        "OR a.atttypid NOT IN (20,21,23,1700,16,25,1043) OR (a.attcollation<>0 AND NOT co.collisdeterministic))) "
        "AND NOT EXISTS(SELECT 1 FROM pg_constraint WHERE (conrelid=$1::oid AND contype IN ('f','c','u','x')) OR (confrelid=$1::oid AND contype='f')) "
        "AND NOT EXISTS(SELECT 1 FROM pg_index WHERE indrelid=$1::oid AND (indexprs IS NOT NULL OR indpred IS NOT NULL OR "
        "indisexclusion OR indisunique AND NOT indisprimary)) "
        "AND EXISTS(SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_am am ON am.oid=c.relam "
        "WHERE i.indrelid=$1::oid AND i.indisprimary AND i.indisvalid AND i.indisready AND i.indimmediate AND am.amname='btree' "
        "AND NOT EXISTS(SELECT 1 FROM unnest(i.indclass) o(oid) JOIN pg_opclass op ON op.oid=o.oid "
        "WHERE op.opcnamespace<>'pg_catalog'::regnamespace OR NOT op.opcdefault OR op.opcname NOT IN "
        "('int2_ops','int4_ops','int8_ops','numeric_ops','bool_ops','text_ops','varchar_ops')))";
    if (bl_reuse_graph_plans)
        bl_run_graph_plan(&target,sql,OIDOID,ObjectIdGetDatum(atooid(oid)),true);
    else
    {
        Oid type=OIDOID;
        Datum value=ObjectIdGetDatum(atooid(oid));
        SPIPlanPtr plan=SPI_prepare(sql,1,&type);
        if (!plan || SPI_execute_snapshot(plan,&value,NULL,GetLatestSnapshot(),InvalidSnapshot,true,false,0)<0)
            elog(ERROR,"current staged target validation failed");
        SPI_freeplan(plan);
    }
    if (SPI_processed!=1 || strcmp(cell(1),"t"))
        elog(ERROR,"unsupported staged target: require SELECT/INSERT, exact supported columns, default B-tree PK only, no defaults/generated/FK/CHECK/other unique/exclusion/partial/expression indexes");
}

char *
bl_pws_normalize(Jsonb *p,const char *name,const char *oid)
{
    char *row;
    Jsonb *q;
    require_true(psprintf("SELECT jsonb_typeof($1->'values')='object' AND "
        "(SELECT count(*) FROM jsonb_object_keys($1->'values'))=(SELECT count(*) FROM pg_attribute WHERE attrelid=%s::oid AND attnum>0 AND NOT attisdropped) "
        "AND NOT EXISTS(SELECT 1 FROM jsonb_each($1->'values') v LEFT JOIN pg_attribute a ON a.attrelid=%s::oid AND a.attnum>0 AND NOT a.attisdropped AND a.attname=v.key "
        "WHERE a.attname IS NULL OR v.value='null'::jsonb AND a.attnotnull OR v.value<>'null'::jsonb AND jsonb_typeof(v.value)<>CASE "
        "WHEN a.atttypid IN (20,21,23,1700) THEN 'number' WHEN a.atttypid=16 THEN 'boolean' ELSE 'string' END)",oid,oid),p,
        "stage_insert requires every column explicitly, correct JSON types and NOT NULL values");
    bl_g0_run_source(psprintf("SELECT to_jsonb(v) FROM jsonb_populate_record(NULL::%s,$1->'values') v",name),p,false);
    if (SPI_processed!=1) elog(ERROR,"staged row normalization failed");
    row=cell(1);
    if (strlen(row)>64*1024*1024) elog(ERROR,"normalized staged row exceeds 64 MiB");
    q=fields(p,psprintf("{\"normalized\":%s}",row));
    require_true(psprintf("SELECT NOT EXISTS(SELECT 1 FROM jsonb_each($1->'normalized') v JOIN pg_attribute a ON a.attrelid=%s::oid AND a.attname=v.key "
        "WHERE a.attnum>0 AND NOT a.attisdropped AND (a.attnotnull AND v.value='null'::jsonb OR "
        "a.atttypid IN (20,21,23,1700) AND v.value<>'null'::jsonb AND jsonb_typeof(v.value)<>'number'))",oid),q,
        "normalized staged row contains NULL or non-finite numeric");
    return row;
}

char *
bl_pws_overlay(Jsonb *p,const char *oid,const char *external,bool skip_predicate)
{
    char *out,*match=skip_predicate ? "true" : bl_g0_match_expression("v.value","$1->'filter'","$1->'predicates'");
    Jsonb *q=fields(p,psprintf("{\"external\":%s,\"relid\":%s}",external,oid));
    require_true("SELECT NOT EXISTS(SELECT 1 FROM jsonb_array_elements($1->'external') e JOIN branchlab_g0.private_write_set w "
        "ON w.graph=$1->>'graph' AND w.relid=($1->>'relid')::oid AND w.row_id=e->'key')",q,
        "external row overlaps private intent; no overlay overwrite is permitted");
    out=one(psprintf("WITH v AS (SELECT e->'value' value,e->'key' key,e->>'version' version,NULL::bigint producer,NULL::text intent_id "
        "FROM jsonb_array_elements($1->'external') e UNION ALL SELECT row_value,row_id,intent_version_ref,producer_sql_id,intent_id::text "
        "FROM branchlab_g0.private_write_set WHERE graph=$1->>'graph' AND relid=($1->>'relid')::oid) "
        "SELECT jsonb_build_object('rows',coalesce(jsonb_agg(jsonb_build_object('value',value,'key',key,'version',version,'producer',producer,"
        "'intent_id',intent_id,'matches',%s) ORDER BY key),'[]'::jsonb),"
        "'visible_intent_refs',(SELECT coalesce(jsonb_agg(intent_id::text ORDER BY producer_sql_id,intent_id),'[]'::jsonb) "
        "FROM branchlab_g0.private_write_set WHERE graph=$1->>'graph' AND relid=($1->>'relid')::oid),'row_count',count(*)) FROM v",match),q);
    if (strlen(out)>64*1024*1024) elog(ERROR,"staged overlay exceeds 64 MiB; no truncation");
    q=fields(p,psprintf("{\"overlay\":%s}",out));
    require_true("SELECT ($1->'overlay'->>'row_count')::int<=10000",q,"staged overlay exceeds 10000 visible rows; no truncation");
    return out;
}

char *
bl_pws_add(Jsonb *p,const char *node,const char *oid,const char *row,const char *pk,const char *snapshot,const char *visible)
{
    Jsonb *q=fields(p,psprintf("{\"normalized\":%s,\"visible_rows\":%s}",row,visible));
    char *key=one(psprintf("SELECT jsonb_object_agg(k,$1->'normalized'->k) FROM unnest(%s::text[]) k",quote_literal_cstr(pk)),q);
    char *uuid=one("SELECT gen_random_uuid()::text",p);
    q=fields(q,psprintf("{\"key\":%s}",key));
    require_true("SELECT NOT EXISTS(SELECT 1 FROM jsonb_array_elements($1->'visible_rows') r WHERE r->'key'=$1->'key')",q,
        "staged INSERT key already exists in observed external/private view");
    query(psprintf("INSERT INTO branchlab_g0.private_write_set VALUES($1->>'graph',%s::uuid,%s::bigint,%s::oid,'INSERT',$1->'key',$1->'normalized',%s,%s)",
        quote_literal_cstr(uuid),node,oid,quote_literal_cstr(psprintf("staged:%s",uuid)),quote_literal_cstr(snapshot)),q);
    return one(psprintf("SELECT jsonb_build_object('intent_id',%s,'key',$1->'key','value',$1->'normalized','version',%s)",
        quote_literal_cstr(uuid),quote_literal_cstr(psprintf("staged:%s",uuid))),q);
}

/* Each slot belongs to one fixed statement below. PostgreSQL owns plan
 * invalidation. Re-execute with the current graph and normal SPI snapshots. */
static void
check_history(SPIPlanPtr *slot,const char *sql,Jsonb *p,const char *message)
{
    Datum value=JsonbPGetDatum(p);

    if (!bl_reuse_history_plans)
    {
        require_true(sql,p,message);
        return;
    }
    bl_run_graph_plan(slot,sql,JSONBOID,value,false);
    if (SPI_processed!=1 || strcmp(cell(1),"t"))
        elog(ERROR,"%s",message);
}

void
bl_pws_validate_history(Jsonb *p)
{
    static SPIPlanPtr scope, intents, provenance;

    if (!bl_pws_is_staged(p)) return;
    check_history(&scope,
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.nodes q "
        "JOIN branchlab_g0.relations r ON r.graph=q.graph AND r.relid=(q.body->'logical_dependencies'->0->>'table_id')::oid "
        "LEFT JOIN branchlab_g0.private_write_set w ON w.graph=q.graph AND w.producer_sql_id=q.id "
        "WHERE q.graph=$1->>'graph' AND q.kind='SQL' AND ("
        "q.body->'point_key' IS DISTINCT FROM nullif(to_jsonb(r)->'point_key','null'::jsonb) OR "
        "(q.body ? 'point_key' AND (CASE WHEN q.body->>'write_mode'='staged' THEN w.row_id "
        "ELSE q.body->'logical_dependencies'->0->'filter' END)->pk[1] IS DISTINCT FROM q.body->'point_key')))",
        p,"inconsistent point key scope in SQL or write history");
    check_history(&intents,
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.nodes q LEFT JOIN branchlab_g0.private_write_set w ON w.graph=q.graph AND w.producer_sql_id=q.id "
        "WHERE q.graph=$1->>'graph' AND q.kind='SQL' AND ("
        "jsonb_typeof(q.body->'visible_intent_refs') IS DISTINCT FROM 'array' OR "
        "q.body->'visible_intent_refs' IS DISTINCT FROM (SELECT coalesce(jsonb_agg(v.intent_id::text ORDER BY v.producer_sql_id,v.intent_id),'[]'::jsonb) "
        "FROM branchlab_g0.private_write_set v WHERE v.graph=q.graph AND v.relid=(q.body->'logical_dependencies'->0->>'table_id')::oid AND v.producer_sql_id<q.id) OR "
        "(jsonb_array_length(q.body->'write_set_ref')>0 AND (w.intent_id IS NULL OR q.body->>'write_mode' IS DISTINCT FROM 'staged')) OR "
        "(q.body->>'write_mode'='staged' AND w.intent_id IS NULL))) "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.private_write_set w JOIN branchlab_g0.nodes q ON q.graph=w.graph AND q.id=w.producer_sql_id "
        "JOIN branchlab_g0.relations r ON r.graph=w.graph AND r.relid=w.relid WHERE w.graph=$1->>'graph' AND (q.kind<>'SQL' OR "
        "q.body->>'intent_id' IS DISTINCT FROM w.intent_id::text OR q.body->'result_ref' IS DISTINCT FROM jsonb_build_array(w.row_value) OR "
        "q.body->'write_snapshot' IS DISTINCT FROM 'null'::jsonb OR q.body->>'staging_snapshot' IS DISTINCT FROM w.observation_snapshot OR "
        "q.body->>'write_mode' IS DISTINCT FROM 'staged' OR q.body->'write_set_ref' IS DISTINCT FROM "
        "(SELECT coalesce(jsonb_agg(e.dst ORDER BY e.dst),'[]'::jsonb) FROM branchlab_g0.edges e WHERE e.graph=w.graph AND e.src=w.producer_sql_id AND e.type='WRITE') OR "
        "w.row_id IS DISTINCT FROM (SELECT jsonb_object_agg(k,w.row_value->k) FROM unnest(r.pk) k) OR "
        "(SELECT count(*) FROM jsonb_object_keys(w.row_value))<>jsonb_array_length(r.signature) OR "
        "EXISTS(SELECT 1 FROM jsonb_each(w.row_value) v WHERE NOT EXISTS(SELECT 1 FROM jsonb_array_elements(r.signature) a WHERE a->>1=v.key)) OR "
        "(SELECT count(*) FROM branchlab_g0.edges e WHERE e.graph=w.graph AND e.src=w.producer_sql_id AND e.type='WRITE')<>jsonb_array_length(r.signature)))",
        p,"inconsistent staged SQL/intent/visible refs/write-set history");
    check_history(&provenance,
        "WITH private_nodes AS MATERIALIZED (SELECT graph,id,kind,body FROM branchlab_g0.nodes "
        "WHERE graph=$1->>'graph' AND (body->>'version_source'='private_intent' OR "
        "(kind='Data' AND (body->>'producer' IS NOT NULL OR body->>'version_ref' LIKE 'staged:%')))) "
        "SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e JOIN branchlab_g0.nodes d ON d.graph=e.graph AND d.id=e.dst "
        "LEFT JOIN branchlab_g0.private_write_set w ON w.graph=e.graph AND w.producer_sql_id=e.src "
        "WHERE e.graph=$1->>'graph' AND e.type='WRITE' AND (w.intent_id IS NULL OR d.kind<>'Data' OR "
        "d.body->>'version_source' IS DISTINCT FROM 'private_intent' OR d.body->>'intent_id' IS DISTINCT FROM w.intent_id::text OR "
        "d.body->>'version_ref' IS DISTINCT FROM w.intent_version_ref OR (d.body->>'producer')::bigint IS DISTINCT FROM w.producer_sql_id OR "
        "d.body->'table_id' IS DISTINCT FROM to_jsonb(w.relid::bigint) OR d.body->'row_id' IS DISTINCT FROM w.row_id OR "
        "NOT(w.row_value ? (d.body->>'column_id')) OR d.body->'value_ref' IS DISTINCT FROM w.row_value->(d.body->>'column_id'))) "
        "AND NOT EXISTS(SELECT 1 FROM private_nodes d LEFT JOIN branchlab_g0.private_write_set w ON w.graph=d.graph AND w.intent_id::text=d.body->>'intent_id' "
        "WHERE d.graph=$1->>'graph' AND d.kind='Data' AND (d.body->>'producer' IS NOT NULL OR d.body->>'version_ref' LIKE 'staged:%' OR d.body->>'version_source'='private_intent') "
        "AND (w.intent_id IS NULL OR NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e WHERE e.graph=d.graph AND e.src=w.producer_sql_id AND e.dst=d.id AND e.type='WRITE'))) "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.nodes q CROSS JOIN LATERAL jsonb_array_elements_text(q.body->'visible_intent_refs') ref "
        "JOIN branchlab_g0.private_write_set w ON w.graph=q.graph AND w.intent_id::text=ref "
        "JOIN branchlab_g0.edges wr ON wr.graph=w.graph AND wr.src=w.producer_sql_id AND wr.type='WRITE' "
        "WHERE q.graph=$1->>'graph' AND q.kind='SQL' AND (NOT EXISTS(SELECT 1 FROM branchlab_g0.edges rd WHERE rd.graph=q.graph AND rd.src=wr.dst AND rd.dst=q.id AND rd.type='READ') "
        "OR NOT EXISTS(SELECT 1 FROM branchlab_g0.edges rw WHERE rw.graph=q.graph AND rw.src=w.producer_sql_id AND rw.dst=q.id AND rw.type='READ_OWN_WRITE'))) "
        "AND NOT EXISTS(SELECT 1 FROM private_nodes d JOIN LATERAL (SELECT e.dst FROM branchlab_g0.edges e "
        "WHERE e.graph=d.graph AND e.src=d.id AND e.type='READ' OFFSET 0) rd ON true "
        "JOIN branchlab_g0.nodes q ON q.graph=d.graph AND q.id=rd.dst "
        "WHERE d.body->>'version_source'='private_intent' AND NOT (q.body->'visible_intent_refs' @> jsonb_build_array(d.body->>'intent_id')))",p,
        "inconsistent private Data/WRITE/READ/RAW provenance");
}

char *
bl_pws_get(Jsonb *p)
{
    bl_pws_keys(p,",graph,");
    if (!bl_pws_is_staged(p)) return "{\"execution_mode\":\"legacy\",\"intents\":[],\"intent_count\":0}";
    bl_pws_validate_history(p);
    return one("SELECT jsonb_build_object('execution_mode','staged','frozen',g.sealed,'intent_count',count(w.intent_id),"
        "'intents',coalesce(jsonb_agg((to_jsonb(w)-'graph') || jsonb_build_object('write_set_ref',"
        "(SELECT body->'write_set_ref' FROM branchlab_g0.nodes WHERE graph=w.graph AND id=w.producer_sql_id)) "
        "ORDER BY w.producer_sql_id,w.intent_id) FILTER(WHERE w.intent_id IS NOT NULL),'[]'::jsonb)) "
        "FROM branchlab_g0.graphs g LEFT JOIN branchlab_g0.private_write_set w ON w.graph=g.id WHERE g.id=$1->>'graph' GROUP BY g.sealed",p);
}

char *
bl_pws_write_observations(Jsonb *p)
{
    return one("WITH f AS (SELECT * FROM jsonb_to_recordset($1->'frame') AS x(table_id oid,row_id jsonb,value jsonb,version_ref text)) "
        "SELECT coalesce(jsonb_agg(jsonb_build_object('intent_id',w.intent_id,'producer_sql_id',w.producer_sql_id,'table_id',w.relid::bigint,"
        "'row_id',w.row_id,'intent_version_ref',w.intent_version_ref,'status','UNRESOLVED_WRITE_DEPENDENCY',"
        "'key_status',CASE WHEN f.table_id IS NULL THEN 'OBSERVED_KEY_ABSENT' ELSE 'KEY_COLLISION' END,"
        "'external_version_ref',f.version_ref,'commit_candidate_blocked',f.table_id IS NOT NULL,'final_constraint_validation_required',true) "
        "ORDER BY w.producer_sql_id,w.intent_id),'[]'::jsonb) FROM branchlab_g0.private_write_set w "
        "LEFT JOIN f ON f.table_id=w.relid AND f.row_id=w.row_id WHERE w.graph=$1->>'graph'",p);
}
