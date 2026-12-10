/* Parameterized sufficient conditions over actual, matched SQL results. */
#include "postgres.h"
#include "portability/instr_time.h"
#include "utils/builtins.h"
#include "private_write_set.h"
#include "repair_internal.h"

static Jsonb *
object(JsonbValue *value)
{
    Jsonb *result;

    if (!value)
        elog(ERROR,"missing reuse contract object");
    result = JsonbValueToJsonb(value);
    if (!JB_ROOT_IS_OBJECT(result))
        elog(ERROR,"reuse contract object required");
    return result;
}

static Jsonb *
array(JsonbValue *value, int limit)
{
    Jsonb *result;

    if (!value)
        elog(ERROR,"missing reuse contract array");
    result = JsonbValueToJsonb(value);
    if (!JB_ROOT_IS_ARRAY(result) || JB_ROOT_IS_SCALAR(result) || JB_ROOT_COUNT(result)>limit)
        elog(ERROR,"reuse contract array type/limit error");
    return result;
}

static const char *binding_evidence =
    "WITH spec AS (SELECT ($1->'binding'->>'source_sql_id')::bigint src,"
    "($1->'binding'->>'table_id')::oid relid,$1->'binding'->>'column_id' col,"
    "($1->'contract'->>'protected_result_id')::bigint target),"
    "source AS (SELECT s.*,r.pk,q.body,e.id edge_id FROM spec s "
    "JOIN branchlab_g0.relations r ON r.graph=$1->>'graph' AND r.relid=s.relid "
    "JOIN branchlab_g0.nodes q ON q.graph=r.graph AND q.id=s.src AND q.kind='SQL' "
    "AND (q.body->'logical_dependencies'->0->>'table_id')::oid=s.relid "
    "JOIN branchlab_g0.edges e ON e.graph=q.graph AND e.src=q.id AND e.dst=s.target AND e.type='DATA_FLOW' "
    "WHERE EXISTS(SELECT 1 FROM jsonb_array_elements(r.signature) a WHERE a->>1=s.col AND (a->>2)::int IN (20,21,23,1700))),"
    "component AS (SELECT k.key,k.value rule,a->>2 AS oid, "
    "CASE k.value->>'kind' WHEN 'fixed' THEN k.value->'value' "
    "WHEN 'protected_output' THEN protected.body->'output_ref'->(k.value->>'key') "
    "WHEN 'upstream_output' THEN upstream.body->'output_ref'->(k.value->>'key') END value "
    "FROM source s JOIN branchlab_g0.relations r ON r.graph=$1->>'graph' AND r.relid=s.relid "
    "CROSS JOIN LATERAL jsonb_each($1->'binding'->'row_key') k "
    "JOIN LATERAL jsonb_array_elements(r.signature) a ON a->>1=k.key AND k.key=ANY(s.pk) "
    "JOIN branchlab_g0.nodes protected ON protected.graph=r.graph AND protected.id=s.target "
    "LEFT JOIN branchlab_g0.edges ue ON ue.graph=r.graph AND ue.dst=s.target AND ue.type='OUTPUT' "
    "AND to_jsonb(ue.src)=k.value->'node_id' "
    "LEFT JOIN branchlab_g0.repair_steps mapped ON mapped.attempt=($1->>'attempt_id')::uuid AND mapped.original=ue.src "
    "LEFT JOIN branchlab_g0.nodes upstream ON upstream.graph=coalesce($1->>'scratch',r.graph) "
    "AND upstream.id=CASE WHEN $1 ? 'scratch' THEN mapped.candidate ELSE ue.src END),"
    "key AS (SELECT jsonb_object_agg(key,value) row_id FROM component HAVING count(*)=(SELECT cardinality(pk) FROM source) "
    "AND count(*)=(SELECT count(*) FROM jsonb_object_keys($1->'binding'->'row_key')) "
    "AND bool_and(coalesce(jsonb_typeof(value)=CASE WHEN oid::int IN (20,21,23,1700) THEN 'number' "
    "WHEN oid::int=16 THEN 'boolean' WHEN oid::int IN (25,1043) THEN 'string' END,false))),"
    "input AS (SELECT s.*,q.graph,q.id,q.body actual FROM source s "
    "LEFT JOIN branchlab_g0.repair_steps m ON m.attempt=($1->>'attempt_id')::uuid AND m.original=s.src "
    "JOIN branchlab_g0.nodes q ON q.graph=coalesce($1->>'scratch',$1->>'graph') "
    "AND q.id=CASE WHEN $1 ? 'scratch' THEN m.candidate ELSE s.src END WHERE NOT(q.body ? 'intent_id')),"
    "matched AS (SELECT q.*,k.row_id,v->q.col value FROM input q CROSS JOIN key k "
    "CROSS JOIN LATERAL jsonb_array_elements(q.actual->'result_ref') v "
    "WHERE (SELECT jsonb_object_agg(c,v->c) FROM unnest(q.pk) c)=k.row_id),"
    "witness AS (SELECT jsonb_build_object('value',m.value,'row_id',m.row_id,'data_node_id',d.id,"
    "'version_ref',d.body->'version_ref','source_sql_id',m.src,'candidate_sql_id',m.id,"
    "'original_edge_id',m.edge_id,'read_edge_id',rd.id,'table_id',m.relid::bigint,'column_id',m.col,"
    "'key_sources',$1->'binding'->'row_key') evidence FROM matched m JOIN branchlab_g0.edges rd "
    "ON rd.graph=m.graph AND rd.dst=m.id AND rd.type='READ' JOIN branchlab_g0.nodes d ON d.graph=rd.graph AND d.id=rd.src "
    "WHERE d.kind='Data' AND d.body->'table_id'=to_jsonb(m.relid::bigint) AND d.body->'row_id'=m.row_id "
    "AND d.body->>'column_id'=m.col AND d.body->'value_ref'=m.value AND d.body->>'producer' IS NULL "
    "AND d.body->>'version_ref' ~ '^[0-9]+:[0-9]+:' AND jsonb_typeof(m.value)='number') "
    "SELECT CASE WHEN (SELECT count(*) FROM matched)=1 AND (SELECT count(*) FROM witness)=1 "
    "THEN (SELECT evidence FROM witness) ELSE jsonb_build_object('status','UNVERIFIABLE_BINDING',"
    "'row_id',(SELECT row_id FROM key),'matched_rows',(SELECT count(*) FROM matched)) END";

static Jsonb *
evaluate_contract(Jsonb *p, Jsonb *contract, bool historical)
{
    Jsonb *bindings = array(bl_repair_field(contract,"bindings"),16);
    Jsonb *values = bl_repair_parse("{}");
    Jsonb *evidence = bl_repair_parse("{}");
    bool protected_key = false;
    const char *result;
    int i;

    for (i=0;i<JB_ROOT_COUNT(bindings);i++)
    {
        Jsonb *binding = object(getIthJsonbValueFromContainer(&bindings->root,i));
        Jsonb *key = object(bl_repair_field(binding,"row_key"));
        JsonbIterator *iter = JsonbIteratorInit(&key->root);
        JsonbIteratorToken token;
        JsonbValue value;
        Jsonb *request;
        char *witness;

        bl_pws_keys(binding,",name,source_sql_id,table_id,column_id,row_key,");
        while ((token=JsonbIteratorNext(&iter,&value,true))!=WJB_DONE)
        {
            Jsonb *component;
            char *kind;

            if (token!=WJB_VALUE)
                continue;
            component = object(&value);
            kind = bl_repair_one("SELECT coalesce($1->>'kind','')",component);
            if (!strcmp(kind,"fixed"))
                bl_pws_keys(component,",kind,value,");
            else if (!strcmp(kind,"protected_output"))
            {
                bl_pws_keys(component,",kind,key,");
                bl_repair_require("SELECT $1->'component'->'key'=$1->'contract'->'output_field'",
                    bl_repair_merge(p,psprintf("{\"component\":%s}",bl_repair_json(&value))),
                    "protected output key must be the declared output field");
                protected_key = true;
            }
            else if (!strcmp(kind,"upstream_output"))
            {
                bl_pws_keys(component,",kind,key,node_id,");
                bl_repair_require("SELECT jsonb_typeof($1->'node_id')='number' AND jsonb_typeof($1->'key')='string'",
                    component,"upstream output requires node_id and key");
            }
            else
                elog(ERROR,"unsupported reuse row-key component");
        }
        request = bl_repair_merge(p,psprintf("{\"binding\":%s}",JsonbToCString(NULL,&binding->root,0)));
        bl_repair_require("SELECT coalesce(jsonb_typeof($1->'binding'->'name')='string' AND "
                          "jsonb_typeof($1->'binding'->'source_sql_id')='number' AND "
                          "jsonb_typeof($1->'binding'->'table_id')='number' AND "
                          "jsonb_typeof($1->'binding'->'column_id')='string',false)",request,"invalid reuse binding fields");
        witness = bl_repair_one(binding_evidence,request);
        request = bl_repair_merge(request,psprintf("{\"witness\":%s}",witness));
        evidence = bl_repair_merge(evidence,bl_repair_one(
            "SELECT jsonb_build_object($1->'binding'->>'name',$1->'witness')",request));
        values = bl_repair_merge(values,bl_repair_one(
            "SELECT jsonb_build_object($1->'binding'->>'name',$1->'witness'->'value')",request));
    }
    if (!protected_key)
        elog(ERROR,"reuse contract must bind its protected output ID");
    result = bl_reuse_predicate(contract,values);
    if (historical && strcmp(result,"TRUE"))
        elog(ERROR,"reuse historical predicate must be TRUE with verified matching inputs");
    return bl_repair_parse(psprintf("{\"predicate_result\":\"%s\",\"bindings\":%s}",
        result,JsonbToCString(NULL,&evidence->root,0)));
}

char *
bl_reuse_plan(Jsonb *p, bool install)
{
    Jsonb *plan = object(bl_repair_field(p,"plan"));
    Jsonb *contracts = array(bl_repair_field(plan,"contracts"),128);
    StringInfoData compiled;
    int i;

    bl_pws_keys(p,",graph,plan,");
    bl_pws_keys(plan,",version,contracts,");
    if (!bl_pws_is_staged(p))
        elog(ERROR,"reuse plans require a staged graph");
    bl_repair_require(
        "SELECT ($1->'plan'->'version'='1'::jsonb) IS TRUE AND EXISTS(SELECT 1 FROM branchlab_g0.graphs "
        "WHERE id=$1->>'graph' AND sealed) AND EXISTS(SELECT 1 FROM branchlab_g0.semantic_graphs WHERE graph=$1->>'graph') "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.repair_attempts WHERE source=$1->>'graph' AND NOT finished)",
        p,"reuse requires version 1, sealed staged G2 and no active attempt");
    bl_repair_require(
        "SELECT count(*)=count(DISTINCT c->'protected_result_id') AND count(*)=count(DISTINCT c->>'contract_id') "
        "FROM jsonb_array_elements($1->'plan'->'contracts') c",p,"duplicate reuse target or contract ID");
    initStringInfo(&compiled);
    appendStringInfoChar(&compiled,'[');
    for (i=0;i<JB_ROOT_COUNT(contracts);i++)
    {
        Jsonb *contract = object(getIthJsonbValueFromContainer(&contracts->root,i));
        Jsonb *args = bl_repair_merge(p,psprintf("{\"contract\":%s}",JsonbToCString(NULL,&contract->root,0)));
        Jsonb *result;

        bl_pws_keys(contract,",contract_id,protected_result_id,output_field,covered_input_edge_ids,bindings,predicate,");
        array(bl_repair_field(contract,"covered_input_edge_ids"),1000);
        bl_repair_require(
            "WITH c AS (SELECT $1->'contract' d) SELECT EXISTS(SELECT 1 FROM c "
            "JOIN branchlab_g0.nodes n ON n.graph=$1->>'graph' AND to_jsonb(n.id)=d->'protected_result_id' "
            "WHERE n.kind='LLM' AND jsonb_typeof(d->'output_field')='string' AND jsonb_typeof(d->'contract_id')='string' "
            "AND length(d->>'contract_id') BETWEEN 1 AND 100 "
            "AND jsonb_typeof(n.body->'output_ref')='object' AND n.body->'output_ref'=jsonb_build_object("
            "d->>'output_field', n.body->'output_ref'->(d->>'output_field')) "
            "AND jsonb_typeof(n.body->'output_ref'->(d->>'output_field')) IN ('string','number','boolean') "
            "AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(d->'covered_input_edge_ids') i "
            "WHERE NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e WHERE e.graph=n.graph AND e.dst=n.id "
            "AND to_jsonb(e.id)=i AND e.type IN ('DATA_FLOW','OUTPUT'))) AND "
            "(SELECT count(*)=count(DISTINCT i) AND count(*)>0 FROM jsonb_array_elements(d->'covered_input_edge_ids') i))",
            args,"reuse contract requires an ID-only output and exact distinct input edges");
        result = evaluate_contract(args,contract,true);
        appendStringInfo(&compiled,"%s%s",i?",":"",JsonbToCString(NULL,&result->root,0));
    }
    appendStringInfoChar(&compiled,']');
    p = bl_repair_merge(p,psprintf("{\"compiled\":%s}",compiled.data));
    if (install)
    {
        bl_repair_require("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.reuse_plans WHERE graph=$1->>'graph' "
                          "AND plan IS DISTINCT FROM $1->'plan')",p,"different reuse plan already installed");
        bl_repair_query("INSERT INTO branchlab_g0.reuse_plans SELECT $1->>'graph',$1->'plan',$1->'compiled' "
                        "ON CONFLICT(graph) DO NOTHING",p);
    }
    return bl_repair_one("SELECT jsonb_build_object('plan',$1->'plan','historical_evidence',$1->'compiled')",p);
}

Jsonb *
bl_reuse_evidence(Jsonb *p)
{
    char *contract = bl_repair_one(
        "SELECT coalesce((SELECT c FROM branchlab_g0.reuse_plans r,jsonb_array_elements(r.plan->'contracts') c "
        "WHERE r.graph=$1->>'graph' AND c->'protected_result_id'=$1->'original'),'null')",p);
    Jsonb *result;
    instr_time started, elapsed;

    if (!strcmp(contract,"null"))
        return bl_repair_parse(bl_repair_one("SELECT $1->'evidence' || '{\"reuse\":false,\"contract_reason\":\"no_contract\"}'",p));
    p = bl_repair_merge(p,psprintf("{\"contract\":%s}",contract));
    if (strcmp(bl_repair_one("SELECT ($1->'contract'->'covered_input_edge_ids') @> ($1->'evidence'->'changed_input_edges')",p),"t"))
        return bl_repair_parse(bl_repair_one("SELECT $1->'evidence' || '{\"reuse\":false,\"contract_reason\":\"uncovered_change\"}'",p));
    /* A changed OUTPUT cannot be justified by continuing to inspect a fixed
     * old row. Its current value must take part in at least one binding. */
    if (strcmp(bl_repair_one(
            "SELECT NOT EXISTS(SELECT 1 FROM jsonb_array_elements($1->'evidence'->'edges') e "
            "WHERE e->>'type'='OUTPUT' AND (e->>'changed')::boolean "
            "AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements($1->'contract'->'bindings') b,"
            "jsonb_each(b->'row_key') k WHERE k.value->>'kind'='upstream_output' "
            "AND k.value->'node_id'=e->'source_id'))",p),"t"))
        return bl_repair_parse(bl_repair_one("SELECT $1->'evidence' || '{\"reuse\":false,\"contract_reason\":\"changed_output_has_no_dynamic_binding\"}'",p));
    INSTR_TIME_SET_CURRENT(started);
    result = evaluate_contract(p,bl_repair_parse(contract),false);
    INSTR_TIME_SET_CURRENT(elapsed);
    INSTR_TIME_SUBTRACT(elapsed,started);
    p = bl_repair_merge(p,psprintf("{\"evaluation\":%s,\"binding_and_ast_ms\":%.6f}",
        JsonbToCString(NULL,&result->root,0),INSTR_TIME_GET_MILLISEC(elapsed)));
    return bl_repair_parse(bl_repair_one("SELECT $1->'evidence' || $1->'evaluation' || jsonb_build_object("
        "'contract_id',$1->'contract'->'contract_id','binding_and_ast_ms',$1->'binding_and_ast_ms',"
        "'reuse',$1->'evaluation'->>'predicate_result'='TRUE')",p));
}
