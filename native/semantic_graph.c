/* Immutable G2 = frozen G1 first hops partitioned by sparse SVN membership.
 * No current reads, evaluator calls, validation cache or commit decision.
 */
#include "postgres.h"
#include "catalog/pg_type_d.h"
#include "executor/spi.h"
#include "lib/stringinfo.h"
#include "utils/builtins.h"
#include "utils/jsonb.h"
#include "utils/numeric.h"
#include "core_graph.h"
#include "semantic_graph.h"

#define MAX_SVNS 256
#define MAX_BINDINGS 32

typedef struct Route
{
    int64 data,source,edge,target;
    int svn;
    bool masked;
    char *json;
} Route;

typedef struct Target
{
    int64 id;
    int rank; /* 1 all blocked, 2 pending, 3 any direct/open path. */
} Target;

static void
query(const char *sql,Jsonb *p)
{
    Oid type=JSONBOID;
    Datum value=JsonbPGetDatum(p);
    if (SPI_execute_with_args(sql,1,&type,&value,NULL,false,0)<0) elog(ERROR,"semantic graph SPI failure");
}

static char *
cell(uint64 row,int col)
{
    char *s=SPI_getvalue(SPI_tuptable->vals[row],SPI_tuptable->tupdesc,col);
    if (!s) elog(ERROR,"NULL semantic graph metadata");
    return pstrdup(s);
}

static char *
one(const char *sql,Jsonb *p)
{
    query(sql,p);
    if (SPI_processed!=1) elog(ERROR,"semantic graph record missing");
    return cell(0,1);
}

static void
require_true(const char *sql,Jsonb *p,const char *reason)
{
    if (strcmp(one(sql,p),"t")) elog(ERROR,"%s",reason);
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
    if (!v) elog(ERROR,"missing semantic graph field: %s",key);
    return v;
}

static char *
json(JsonbValue *v)
{
    return JsonbToCString(NULL,&JsonbValueToJsonb(v)->root,0);
}

static Jsonb *
object(JsonbValue *v)
{
    Jsonb *j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_OBJECT(j)) elog(ERROR,"semantic graph object required");
    return j;
}

static char *
string(JsonbValue *v)
{
    if (v->type!=jbvString) elog(ERROR,"semantic graph string required");
    return pnstrdup(v->val.string.val,v->val.string.len);
}

static int64
integer(JsonbValue *v)
{
    int64 n;
    if (v->type!=jbvNumeric) elog(ERROR,"semantic graph integer required");
    n=pg_strtoint64(DatumGetCString(DirectFunctionCall1(numeric_out,NumericGetDatum(v->val.numeric))));
    if (n<=0) elog(ERROR,"semantic graph IDs must be positive");
    return n;
}

static Jsonb *
array(JsonbValue *v,int limit)
{
    Jsonb *j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_ARRAY(j) || JB_ROOT_IS_SCALAR(j) || JB_ROOT_COUNT(j)>limit)
        elog(ERROR,"semantic graph array type/limit error");
    return j;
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
            elog(ERROR,"unknown semantic graph field");
}

static Jsonb *
payload(Jsonb *p,const char *fields)
{
    return parse(psprintf("{\"graph\":%s%s%s}",json(get(p,"graph")),*fields ? "," : "",fields));
}

static Route
route(Jsonb *j)
{
    Route r;
    char *type=string(get(j,"route_type"));
    r.data=integer(get(j,"data_node_id")); r.source=integer(get(j,"via_sql_id"));
    r.edge=integer(get(j,"edge_id")); r.target=integer(get(j,"target_id"));
    r.svn=0; r.masked=!strcmp(type,"MASKED_DATA_FLOW");
    if (!r.masked && strcmp(type,"REQUIRED_READ")) elog(ERROR,"unsupported semantic graph route type");
    r.json=JsonbToCString(NULL,&j->root,0);
    return r;
}

/* G1 and coverage ordering is edge, data; SVN is the membership tie breaker. */
static int
compare_route(const void *a,const void *b)
{
    const Route *x=a,*y=b;
    if (x->edge!=y->edge) return (x->edge>y->edge)-(x->edge<y->edge);
    if (x->data!=y->data) return (x->data>y->data)-(x->data<y->data);
    return (x->svn>y->svn)-(x->svn<y->svn);
}

static int
compare_path(const Route *a,const Route *b)
{
    Route x=*a,y=*b;
    x.svn=0; y.svn=0;
    return compare_route(&x,&y);
}

static bool
same_path(const Route *a,const Route *b)
{
    return !compare_path(a,b) && a->source==b->source && a->target==b->target && a->masked==b->masked;
}

static Route *
read_routes(Jsonb *j,int *n)
{
    JsonbIterator *it=JsonbIteratorInit(&j->root);
    JsonbValue v;
    JsonbIteratorToken t;
    Route *rows=palloc(sizeof(Route)*Max(JB_ROOT_COUNT(j),1));
    *n=0;
    while ((t=JsonbIteratorNext(&it,&v,true))!=WJB_DONE)
        if (t==WJB_ELEM) rows[(*n)++]=route(object(&v));
    return rows;
}

static char *
status(Jsonb *p)
{
    return one("SELECT jsonb_build_object('graph',graph,'built',true,'frozen',true,'stats',stats) "
               "FROM branchlab_g0.semantic_graphs WHERE graph=$1->>'graph'",p);
}

static char *
build(Jsonb *p)
{
    char *saved,*stats;
    Jsonb *definitions,*q;
    JsonbIterator *it;
    JsonbIteratorToken t;
    JsonbValue item;
    Route *members=palloc(sizeof(Route)*MAX_SVNS*MAX_BINDINGS),*authority;
    int n=0,nsvn=0,nroutes=0,distinct=0,i,a=0;
    StringInfoData ids,mappings;
    keys(p,",graph,");
    query("SELECT 1 FROM branchlab_g0.semantic_graphs WHERE graph=$1->>'graph'",p);
    if (SPI_processed) return status(p);
    saved=one("SELECT coalesce(jsonb_agg(definition || jsonb_build_object('svn_id',svn_id,'stored_rule_id',rule_id) ORDER BY svn_id),'[]'::jsonb) "
              "FROM branchlab_g0.semantic_nodes WHERE graph=$1->>'graph'",p);
    definitions=parse(saved);
    if (JB_ROOT_COUNT(definitions)>MAX_SVNS) elog(ERROR,"invalid stored SVN count");
    q=payload(p,psprintf("\"definitions\":%s",saved));
    /* Check the immutable plan/definition correspondence and every historical
     * binding in one set operation. This never reads a source relation and
     * deliberately does not re-evaluate the historical predicate. */
    require_true(
        "WITH d AS (SELECT x,ord FROM jsonb_array_elements($1->'definitions') WITH ORDINALITY j(x,ord)), "
        "p AS (SELECT plan FROM branchlab_g0.semantic_plans WHERE graph=$1->>'graph') "
        "SELECT (SELECT count(*) FROM d)=jsonb_array_length(p.plan->'rules') AND NOT EXISTS("
        "SELECT 1 FROM d LEFT JOIN branchlab_g0.nodes l ON l.graph=$1->>'graph' AND l.id=(x->>'protected_result_id')::bigint AND l.kind='LLM' "
        "WHERE l.id IS NULL OR (x->>'svn_id')::int<>ord OR x->>'rule_id' IS DISTINCT FROM x->>'stored_rule_id' "
        "OR x->>'rule_id' IS DISTINCT FROM p.plan->'rules'->(ord::int-1)->>'rule_id' "
        "OR x->'protected_result_id' IS DISTINCT FROM p.plan->'rules'->(ord::int-1)->'protected_result' "
        "OR x->>'original_result' IS DISTINCT FROM 'TRUE' "
        "OR jsonb_array_length(x->'bindings')<>jsonb_array_length(p.plan->'rules'->(ord::int-1)->'bindings')) FROM p",q,
        "inconsistent stored semantic plan/definition");
    require_true(
        "WITH d AS (SELECT x,ord FROM jsonb_array_elements($1->'definitions') WITH ORDINALITY j(x,ord)), "
        "b AS (SELECT x,ord,v,bord FROM d CROSS JOIN LATERAL jsonb_array_elements(x->'bindings') WITH ORDINALITY j(v,bord)) "
        "SELECT NOT EXISTS(SELECT 1 FROM b JOIN branchlab_g0.semantic_plans sp ON sp.graph=$1->>'graph' "
        "LEFT JOIN branchlab_g0.nodes n ON n.graph=sp.graph AND n.id=(v->>'data_node_id')::bigint AND n.kind='Data' "
        "LEFT JOIN branchlab_g0.relations r ON r.graph=sp.graph AND r.relid=(v->>'table_id')::oid "
        "WHERE n.id IS NULL OR r.relid IS NULL OR n.body->>'version_ref' IS DISTINCT FROM v->>'historical_version_ref' "
        "OR n.body->'table_id' IS DISTINCT FROM v->'table_id' OR n.body->'row_id' IS DISTINCT FROM v->'row_id' "
        "OR n.body->'column_id' IS DISTINCT FROM v->'column_id' OR n.body->>'producer' IS NOT NULL "
        "OR n.body->'value_ref' IS DISTINCT FROM to_jsonb((v->>'historical_value')::numeric) "
        "OR v->>'type_kind' IS DISTINCT FROM 'numeric' OR (v->>'type_oid')::int NOT IN (20,21,23,1700) "
        "OR NOT EXISTS(SELECT 1 FROM jsonb_array_elements(r.signature) a WHERE a->>1=v->>'column_id' AND (a->>2)::int=(v->>'type_oid')::int) "
        "OR (v-'data_node_id'-'historical_version_ref'-'historical_value'-'type_oid'-'type_kind'-'route_ref') "
        "IS DISTINCT FROM sp.plan->'rules'->(ord::int-1)->'bindings'->(bord::int-1))",q,
        "inconsistent stored historical semantic binding");
    initStringInfo(&ids); appendStringInfoChar(&ids,'[');
    it=JsonbIteratorInit(&definitions->root);
    while ((t=JsonbIteratorNext(&it,&item,true))!=WJB_DONE)
        if (t==WJB_ELEM)
        {
            Jsonb *d=object(&item),*bindings=array(get(d,"bindings"),MAX_BINDINGS),*covered=array(get(d,"covered_routes"),MAX_BINDINGS);
            int svn=(int)integer(get(d,"svn_id")),k;
            int64 target=integer(get(d,"protected_result_id"));
            if (svn!=++nsvn || !JB_ROOT_COUNT(bindings) || JB_ROOT_COUNT(bindings)!=JB_ROOT_COUNT(covered))
                elog(ERROR,"incomplete stored SVN coverage");
            for (k=0;k<JB_ROOT_COUNT(bindings);k++)
            {
                Jsonb *b=object(getIthJsonbValueFromContainer(&bindings->root,k));
                JsonbValue *v=getIthJsonbValueFromContainer(&covered->root,k);
                Jsonb *r=object(get(b,"route_ref"));
                Route m;
                int prior;
                keys(r,",data_node_id,via_sql_id,edge_id,target_id,route_type,");
                if (strcmp(json(v),json(get(b,"route_ref")))) elog(ERROR,"binding/covered route mismatch");
                m=route(r); m.svn=svn;
                if (!m.masked || m.target!=target || m.data!=integer(get(b,"data_node_id")) || m.source!=integer(get(b,"source_sql_id")))
                    elog(ERROR,"inconsistent semantic route identity");
                for (prior=n-k;prior<n;prior++)
                    if (same_path(&members[prior],&m) || !strcmp(string(get(b,"name")),
                        string(get(object(getIthJsonbValueFromContainer(&bindings->root,prior-(n-k))),"name"))))
                        elog(ERROR,"duplicate stored semantic binding/coverage");
                members[n++]=m;
                appendStringInfo(&ids,"%s" INT64_FORMAT,n>1 ? "," : "",m.data);
            }
        }
    appendStringInfoChar(&ids,']');
    /* At most 256*32=8192 input entries: below G1's unchanged 100000 cap. */
    authority=read_routes(parse(bl_core_call("get_affected_routes",payload(p,psprintf("\"data_node_ids\":%s",ids.data)))),&nroutes);
    qsort(members,n,sizeof(Route),compare_route);
    initStringInfo(&mappings); appendStringInfoChar(&mappings,'[');
    for (i=0;i<n;i++)
    {
        while (a<nroutes && compare_path(&authority[a],&members[i])<0) a++;
        if (a==nroutes || !same_path(&authority[a],&members[i])) elog(ERROR,"SVN route is not an authoritative effective G1 route");
        if (!i || compare_path(&members[i-1],&members[i])) distinct++;
        appendStringInfo(&mappings,"%s{\"data_node_id\":" INT64_FORMAT ",\"via_sql_id\":" INT64_FORMAT
            ",\"edge_id\":" INT64_FORMAT ",\"target_id\":" INT64_FORMAT ",\"svn_id\":%d}",
            i ? "," : "",members[i].data,members[i].source,members[i].edge,members[i].target,members[i].svn);
    }
    appendStringInfoChar(&mappings,']');
    stats=one(psprintf("SELECT jsonb_build_object('g1_physical_route_count',total,'covered_route_count',%d,"
        "'residual_route_count',total-%d,'coverage_membership_count',%d,'svn_count',%d,'svn_input_count',%d,"
        "'conditional_output_count',%d,'inherited_g1_stats',stats) FROM (SELECT stats,"
        "(stats->>'effective_data_flow_data_reference_count')::bigint+(stats->>'required_read_edge_count')::bigint total "
        "FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph') c WHERE total>=%d",distinct,distinct,n,nsvn,n,nsvn,distinct),p);
    q=payload(p,psprintf("\"stats\":%s,\"memberships\":%s",stats,mappings.data));
    query("INSERT INTO branchlab_g0.semantic_graphs VALUES($1->>'graph',$1->'stats')",q);
    query("INSERT INTO branchlab_g0.semantic_route_coverage SELECT $1->>'graph',data_node_id,via_sql_id,edge_id,target_id,svn_id "
        "FROM jsonb_to_recordset($1->'memberships') AS m(data_node_id bigint,via_sql_id bigint,edge_id bigint,target_id bigint,svn_id int)",q);
    if (!strcmp(one("SELECT to_regclass('branchlab_g0.frozen_graph_revisions') IS NOT NULL",p),"t"))
        /* 1.19 may already have published the marker before plan capture. */
        query("INSERT INTO branchlab_g0.frozen_graph_revisions(graph) VALUES($1->>'graph') ON CONFLICT DO NOTHING",p);
    return status(p);
}

static char *
descriptor(Jsonb *p)
{
    char *g1=bl_core_call("get_core_graph",payload(p,""));
    return one("SELECT jsonb_build_object('graph',g.graph,'projection','G2-semantic-overlay-v1','frozen',true,'stats',g.stats,"
        "'routing_api','get_semantic_affected_routes; resolve_semantic_gates',"
        "'g1_provenance_only',$1->'g1','residual_representation','G1 authoritative physical routes MINUS sparse coverage; G1 source masks are not G2 direct routes',"
        "'coverage',(SELECT coalesce(jsonb_agg(to_jsonb(c)-'graph' ORDER BY c.edge_id,c.data_node_id,c.svn_id),'[]'::jsonb) "
        "FROM branchlab_g0.semantic_route_coverage c WHERE c.graph=g.graph),"
        "'svn_refs',(SELECT coalesce(jsonb_agg(jsonb_build_object('svn_id',svn_id,'protected_result_id',definition->'protected_result_id') ORDER BY svn_id),'[]'::jsonb) "
        "FROM branchlab_g0.semantic_nodes WHERE graph=g.graph),"
        "'inherited_dependencies',jsonb_build_object('logical_reads',$1->'g1'->'logical_reads','writes',$1->'g1'->'writes',"
        "'execution_edges',$1->'g1'->'execution_edges','required_read',$1->'g1'->'required_read'),"
        "'ers_api','get_effective_read_set (unchanged from G1)') FROM branchlab_g0.semantic_graphs g WHERE graph=$1->>'graph'",
        payload(p,psprintf("\"g1\":%s",g1)));
}

static Route *
coverage(Jsonb *p,int *n)
{
    Route *m;
    uint64 i;
    query("SELECT data_node_id,via_sql_id,edge_id,target_id,svn_id FROM branchlab_g0.semantic_route_coverage "
        "WHERE graph=$1->>'graph' AND data_node_id=ANY(ARRAY(SELECT value::bigint FROM jsonb_array_elements_text($1->'data_node_ids'))) "
        "ORDER BY edge_id,data_node_id,svn_id",p);
    *n=(int)SPI_processed; m=palloc0(sizeof(Route)*Max(*n,1));
    for (i=0;i<SPI_processed;i++)
    {
        m[i].data=pg_strtoint64(cell(i,1)); m[i].source=pg_strtoint64(cell(i,2));
        m[i].edge=pg_strtoint64(cell(i,3)); m[i].target=pg_strtoint64(cell(i,4));
        m[i].svn=pg_strtoint32(cell(i,5)); m[i].masked=true;
        if (m[i].svn<1 || m[i].svn>MAX_SVNS) elog(ERROR,"invalid coverage SVN ID");
    }
    return m;
}

static char *
affected_nodes(Jsonb *p)
{
    bl_core_validate_data_ids(p);
    return one("SELECT coalesce(jsonb_agg(jsonb_build_object('svn_id',s.svn_id,'rule_id',s.rule_id,"
        "'protected_result_id',s.definition->'protected_result_id','bindings',s.definition->'bindings') ORDER BY s.svn_id),'[]'::jsonb) "
        "FROM branchlab_g0.semantic_nodes s WHERE s.graph=$1->>'graph' AND s.svn_id IN (SELECT c.svn_id "
        "FROM branchlab_g0.semantic_route_coverage c WHERE c.graph=s.graph AND c.data_node_id=ANY(ARRAY("
        "SELECT value::bigint FROM jsonb_array_elements_text($1->'data_node_ids'))))",p);
}

static int
compare_targets(const void *a,const void *b)
{
    int64 x=((const Target *)a)->id,y=((const Target *)b)->id;
    return (x>y)-(x<y);
}

static char *
routes(Jsonb *p,bool gates,bool current)
{
    Jsonb *core_payload=payload(p,psprintf("\"data_node_ids\":%s",json(get(p,"data_node_ids"))));
    int nr,nm,i,j=0,nt=0;
    Route *r=read_routes(parse(bl_core_call("get_affected_routes",core_payload)),&nr),*m=coverage(core_payload,&nm);
    bool affected[MAX_SVNS+1]={false};
    int results[MAX_SVNS+1]={0}; /* 0 UNCHECKED, 1 TRUE, 2 UNKNOWN, 3 FALSE */
    const char *names[]={"UNCHECKED","TRUE","UNKNOWN","FALSE"};
    Target *targets=palloc0(sizeof(Target)*Max(nr,1));
    StringInfoData direct,guarded,out;
    if (gates)
    {
        Jsonb *v=array(get(p,"validation_results"),MAX_SVNS);
        JsonbIterator *it=JsonbIteratorInit(&v->root);
        JsonbValue item;
        JsonbIteratorToken t;
        for (i=0;i<nm;i++) affected[m[i].svn]=true;
        while ((t=JsonbIteratorNext(&it,&item,true))!=WJB_DONE)
            if (t==WJB_ELEM)
            {
                Jsonb *entry=object(&item);
                int64 id=integer(get(entry,"svn_id"));
                char *s=string(get(entry,"result"));
                int state=!strcmp(s,"TRUE") ? 1 : !strcmp(s,"UNKNOWN") ? 2 : !strcmp(s,"FALSE") ? 3 : 0;
                keys(entry,",svn_id,result,");
                if (!state || id>MAX_SVNS || !affected[id] || results[id]) elog(ERROR,"invalid, duplicate or unrelated SVN validation result");
                results[id]=state;
            }
        memset(affected,0,sizeof(affected));
    }
    initStringInfo(&direct); initStringInfo(&guarded); initStringInfo(&out);
    appendStringInfoChar(&direct,'['); appendStringInfoChar(&guarded,'[');
    for (i=0;i<nr;i++)
    {
        int k,start,rank=3,highest=1;
        bool missing=false;
        if (j<nm && compare_path(&m[j],&r[i])<0) elog(ERROR,"coverage no longer matches G1");
        start=j;
        while (j<nm && !compare_path(&m[j],&r[i]))
        {
            if (!same_path(&m[j],&r[i])) elog(ERROR,"coverage route endpoint mismatch");
            affected[m[j].svn]=true;
            if (!results[m[j].svn]) missing=true;
            highest=Max(highest,results[m[j].svn]);
            j++;
        }
        if (j==start)
            appendStringInfo(&direct,"%s%s",direct.len>1 ? "," : "",r[i].json);
        else
        {
            const char *state=highest==3 ? "OPEN_FALSE" : highest==2 ? "OPEN_UNKNOWN" : missing ? "PENDING" : "BLOCKED";
            rank=highest>=2 ? 3 : missing ? 2 : 1;
            appendStringInfo(&guarded,"%s{\"route\":%s,\"required_svn_ids\":[",guarded.len>1 ? "," : "",r[i].json);
            for (k=start;k<j;k++) appendStringInfo(&guarded,"%s%d",k>start ? "," : "",m[k].svn);
            appendStringInfoChar(&guarded,']');
            if (gates)
            {
                appendStringInfo(&guarded,",\"gate_state\":\"%s\",\"rule_results\":[",state);
                for (k=start;k<j;k++) appendStringInfo(&guarded,"%s{\"svn_id\":%d,\"result\":\"%s\"}",
                    k>start ? "," : "",m[k].svn,names[results[m[k].svn]]);
                appendStringInfoChar(&guarded,']');
            }
            appendStringInfoChar(&guarded,'}');
        }
        targets[nt].id=r[i].target; targets[nt++].rank=rank;
    }
    if (j!=nm) elog(ERROR,"unmatched semantic coverage");
    appendStringInfoChar(&direct,']'); appendStringInfoChar(&guarded,']');
    appendStringInfo(&out,"{\"direct_routes\":%s,\"guarded_routes\":%s,\"affected_svn_ids\":[",direct.data,guarded.data);
    j=0;
    for (i=1;i<=MAX_SVNS;i++) if (affected[i]) appendStringInfo(&out,"%s%d",j++ ? "," : "",i);
    appendStringInfoChar(&out,']');
    if (gates)
    {
        const char *fields[]={"blocked_physical_target_ids","pending_target_ids","unblocked_target_ids"};
        int rank;
        qsort(targets,nt,sizeof(Target),compare_targets);
        for (i=0,j=0;i<nt;i++)
            if (j && targets[j-1].id==targets[i].id) targets[j-1].rank=Max(targets[j-1].rank,targets[i].rank);
            else targets[j++]=targets[i];
        nt=j;
        appendStringInfo(&out,",\"input_source\":\"%s\",\"authoritative_for_commit\":false",
            current ? "native_results_this_validation" : "supplied_results");
        for (rank=1;rank<=3;rank++)
        {
            appendStringInfo(&out,",\"%s\":[",fields[rank-1]);
            for (i=0,j=0;i<nt;i++) if (targets[i].rank==rank) appendStringInfo(&out,"%s" INT64_FORMAT,j++ ? "," : "",targets[i].id);
            appendStringInfoChar(&out,']');
        }
    }
    appendStringInfoChar(&out,'}');
    return out.data;
}

bool
bl_semantic_graph_operation(const char *op)
{
    return !strcmp(op,"build_semantic_graph") || !strcmp(op,"get_semantic_graph") || !strcmp(op,"get_semantic_affected_routes") ||
           !strcmp(op,"get_affected_semantic_nodes") || !strcmp(op,"resolve_semantic_gates");
}

char *
bl_semantic_graph_resolve_current(Jsonb *p)
{
    return routes(p,true,true);
}

char *
bl_semantic_graph_call(const char *op,Jsonb *p)
{
    require_true("SELECT to_regclass('branchlab_g0.semantic_graphs') IS NOT NULL",p,"semantic graph requires extension upgrade to 1.4");
    require_true("SELECT sealed FROM branchlab_g0.graphs WHERE id=$1->>'graph'",p,"semantic graph requires sealed G0");
    require_true("SELECT EXISTS(SELECT 1 FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph')",p,"semantic graph requires frozen G1");
    require_true("SELECT EXISTS(SELECT 1 FROM branchlab_g0.semantic_plans WHERE graph=$1->>'graph')",p,"semantic graph requires installed plan (empty is distinct from absent)");
    if (!strcmp(op,"build_semantic_graph")) return build(p);
    require_true("SELECT EXISTS(SELECT 1 FROM branchlab_g0.semantic_graphs WHERE graph=$1->>'graph')",p,"build_semantic_graph required before G2 queries");
    if (!strcmp(op,"get_semantic_graph")) { keys(p,",graph,"); return descriptor(p); }
    if (!strcmp(op,"resolve_semantic_gates")) { keys(p,",graph,data_node_ids,validation_results,"); return routes(p,true,false); }
    keys(p,",graph,data_node_ids,");
    if (!strcmp(op,"get_affected_semantic_nodes")) return affected_nodes(p);
    return routes(p,false,false);
}
