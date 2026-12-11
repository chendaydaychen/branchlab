/* One trusted validation, followed by a transient execution-result DAG.
 * Direct evidence => INVALID; downstream uncertainty => PENDING, never INVALID.
 * No business execution, persistent states, history edits or commit authority.
 */
#include "postgres.h"
#include "catalog/pg_type_d.h"
#include "executor/spi.h"
#include "lib/stringinfo.h"
#include "nodes/pg_list.h"
#include "portability/instr_time.h"
#include "utils/builtins.h"
#include "utils/hsearch.h"
#include "utils/jsonb.h"
#include "utils/memutils.h"
#include "utils/numeric.h"
#include "conflict_validation.h"
#include "semantic_graph.h"
#include "invalidation_propagation.h"
#include "propagation_walk.h"

#define MAX_NODES 100000
#define MAX_DEPS 100000
#define MAX_BYTES (64*1024*1024)
enum { VALID=0,PENDING=1,INVALID=2 };
static const char *states[]={"VALID","PENDING","INVALID"};

typedef struct ExecNode
{
    int64 id;
    bool sql,eager;
    int state,head,nblocked,indegree;
    int64 *blocked;
    char *event;
    Jsonb *logical_routes;
    List *direct,*pending,*passed;
} ExecNode;

typedef struct Dependency
{
    int src,dst,kind;
    int64 edge,data,write,raw,read,via;
    List *logical_refs;
} Dependency;

typedef struct Pair
{
    int src,dst,first,end,next;
} Pair;

typedef struct IdIndex { int64 id; int index; } IdIndex;
typedef struct EffectiveTrigger { int64 id; bool u,seen; } EffectiveTrigger;
typedef struct OwnKey { int64 data,reader; } OwnKey;
typedef struct OwnRef
{
    OwnKey key;
    int64 producer,write,raw,read;
} OwnRef;

typedef struct Graph
{
    ExecNode *nodes;
    Dependency *edges;
    Pair *pairs;
    HTAB *ids,*edge_ids,*own;
    int n,ne,capacity,np;
} Graph;

static void
query(const char *sql,Jsonb *p)
{
    Oid type=JSONBOID;
    Datum value=JsonbPGetDatum(p);
    if (SPI_execute_with_args(sql,1,&type,&value,NULL,true,0)<0) elog(ERROR,"propagation SPI failure");
}

static char *
cell(uint64 row,int col)
{
    char *s=SPI_getvalue(SPI_tuptable->vals[row],SPI_tuptable->tupdesc,col);
    if (!s) elog(ERROR,"NULL propagation metadata");
    return pstrdup(s);
}

static void
require_true(const char *sql,Jsonb *p,const char *message)
{
    query(sql,p);
    if (SPI_processed!=1 || strcmp(cell(0,1),"t")) elog(ERROR,"%s",message);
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
    if (!v) elog(ERROR,"missing propagation metadata: %s",key);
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
    if (v->type!=jbvString) elog(ERROR,"propagation string required");
    return pnstrdup(v->val.string.val,v->val.string.len);
}

static int64
id(JsonbValue *v)
{
    int64 n;
    if (v->type!=jbvNumeric) elog(ERROR,"propagation integer ID required");
    n=pg_strtoint64(DatumGetCString(DirectFunctionCall1(numeric_out,NumericGetDatum(v->val.numeric))));
    if (n<=0) elog(ERROR,"propagation positive ID required");
    return n;
}

static Jsonb *
object(JsonbValue *v)
{
    Jsonb *j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_OBJECT(j)) elog(ERROR,"propagation object required");
    return j;
}

static Jsonb *
array(JsonbValue *v)
{
    Jsonb *j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_ARRAY(j) || JB_ROOT_IS_SCALAR(j)) elog(ERROR,"propagation array required");
    return j;
}

static Jsonb *
at(Jsonb *a,int i)
{
    if (i<0 || i>=JB_ROOT_COUNT(a)) elog(ERROR,"propagation array index out of range");
    return object(getIthJsonbValueFromContainer(&a->root,i));
}

static void
bounded(Size n)
{
    if (n>MAX_BYTES) elog(ERROR,"propagation report exceeds 64 MiB; no truncation");
}

static Jsonb *
payload(Jsonb *p,const char *fields)
{
    return parse(psprintf("{\"graph\":%s,%s}",json(get(p,"graph")),fields));
}

static HTAB *
map(const char *name,Size key,Size entry)
{
    HASHCTL ctl;
    memset(&ctl,0,sizeof(ctl));
    ctl.keysize=key; ctl.entrysize=entry; ctl.hcxt=CurrentMemoryContext;
    return hash_create(name,128,&ctl,HASH_ELEM|HASH_BLOBS|HASH_CONTEXT);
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

static int
node_index(Graph *g,int64 key)
{
    IdIndex *v=hash_search(g->ids,&key,HASH_FIND,NULL);
    if (!v) elog(ERROR,"unknown or non-execution DAG endpoint");
    return v->index;
}

static void
add_edge(Graph *g,int64 src,int64 dst,int kind,int64 edge,int64 data,int64 write,int64 raw,int64 read,int64 via)
{
    Dependency *e;
    int s=node_index(g,src),d=node_index(g,dst);
    if (src>=dst) elog(ERROR,"cycle or nonchronological execution dependency");
    if (g->ne==MAX_DEPS) elog(ERROR,"propagation supports at most 100000 projected dependencies");
    if (g->ne==g->capacity)
    {
        g->capacity=Min(g->capacity*2,MAX_DEPS);
        g->edges=repalloc(g->edges,sizeof(Dependency)*g->capacity);
    }
    e=&g->edges[g->ne++]; memset(e,0,sizeof(*e));
    e->src=s; e->dst=d; e->kind=kind; e->edge=edge; e->data=data;
    e->write=write; e->raw=raw; e->read=read; e->via=via;
}

static Graph *
load_graph(Jsonb *p)
{
    Graph *g=palloc0(sizeof(Graph));
    uint64 i;
    StringInfoData own_ids;
    Jsonb *own_routes,*direct;
    g->ids=map("execution node IDs",sizeof(int64),sizeof(IdIndex));
    g->own=map("own read provenance",sizeof(OwnKey),sizeof(OwnRef));
    g->capacity=128; g->edges=palloc(sizeof(Dependency)*g->capacity);
    query("SELECT id,kind,coalesce(to_jsonb(event),'null'::jsonb) FROM branchlab_g0.nodes "
          "WHERE graph=$1->>'graph' AND kind IN ('SQL','LLM') ORDER BY id",p);
    if (SPI_processed>MAX_NODES) elog(ERROR,"propagation supports at most 100000 execution nodes");
    g->n=(int)SPI_processed; g->nodes=palloc0(sizeof(ExecNode)*Max(g->n,1));
    for (i=0;i<g->n;i++)
    {
        bool found;
        IdIndex *v;
        g->nodes[i].id=pg_strtoint64(cell(i,1)); g->nodes[i].sql=!strcmp(cell(i,2),"SQL");
        if (g->nodes[i].id<=0) elog(ERROR,"execution node IDs must be positive");
        g->nodes[i].event=cell(i,3); g->nodes[i].head=-1;
        v=hash_search(g->ids,&g->nodes[i].id,HASH_ENTER,&found);
        if (found) elog(ERROR,"duplicate execution node");
        v->index=i;
    }
    require_true("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.edges e "
        "JOIN LATERAL (SELECT kind FROM branchlab_g0.nodes WHERE id=e.src AND graph=e.graph OFFSET 0) s ON true "
        "JOIN LATERAL (SELECT kind FROM branchlab_g0.nodes WHERE id=e.dst AND graph=e.graph OFFSET 0) d ON true "
        "WHERE e.graph=$1->>'graph' AND NOT ("
        "(e.type='READ' AND s.kind='Data' AND d.kind='SQL') OR (e.type='WRITE' AND s.kind='SQL' AND d.kind='Data') OR "
        "(e.type='DATA_FLOW' AND s.kind='SQL' AND d.kind='LLM') OR "
        "(e.type IN ('OUTPUT','CONTROL') AND s.kind='LLM' AND d.kind IN ('SQL','LLM')) OR "
        "(e.type='READ_OWN_WRITE' AND s.kind='SQL' AND d.kind='SQL')))",p,"inconsistent execution edge endpoint kinds");
    query("SELECT id,src,dst,type FROM branchlab_g0.edges WHERE graph=$1->>'graph' "
          "AND type IN ('OUTPUT','CONTROL','DATA_FLOW','READ_OWN_WRITE') ORDER BY id",p);
    for (i=0;i<SPI_processed;i++)
    {
        char *type=cell(i,4);
        int64 src=pg_strtoint64(cell(i,2)),dst=pg_strtoint64(cell(i,3));
        (void)node_index(g,src); (void)node_index(g,dst);
        if (src>=dst) elog(ERROR,"cycle or nonchronological execution edge");
        /* Actual G0 represents READ_OWN_WRITE as SQL->SQL, not Data->SQL.
         * Below we expand its precise Data/WRITE/READ witnesses for audit. */
        if (strcmp(type,"READ_OWN_WRITE"))
            add_edge(g,src,dst,!strcmp(type,"DATA_FLOW") ? 0 : !strcmp(type,"OUTPUT") ? 1 : 2,
                pg_strtoint64(cell(i,1)),0,0,0,0,0);
    }
    require_true("SELECT NOT EXISTS(SELECT 1 FROM branchlab_g0.edges r WHERE r.graph=$1->>'graph' AND r.type='READ_OWN_WRITE' "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.edges rd JOIN branchlab_g0.nodes d ON d.graph=rd.graph AND d.id=rd.src "
        "JOIN branchlab_g0.edges w ON w.graph=d.graph AND w.type='WRITE' AND w.src=r.src AND w.dst=d.id "
        "WHERE rd.graph=r.graph AND rd.type='READ' AND rd.dst=r.dst AND d.kind='Data' AND (d.body->>'producer')::bigint=r.src)) "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.edges rd JOIN branchlab_g0.nodes d ON d.graph=rd.graph AND d.id=rd.src "
        "WHERE rd.graph=$1->>'graph' AND rd.type='READ' AND d.body->>'producer' IS NOT NULL AND ("
        "NOT EXISTS(SELECT 1 FROM branchlab_g0.edges w WHERE w.graph=d.graph AND w.type='WRITE' AND w.dst=d.id AND w.src=(d.body->>'producer')::bigint) OR "
        "NOT EXISTS(SELECT 1 FROM branchlab_g0.edges r WHERE r.graph=d.graph AND r.type='READ_OWN_WRITE' AND r.src=(d.body->>'producer')::bigint AND r.dst=rd.dst))) "
        "AND NOT EXISTS(SELECT 1 FROM branchlab_g0.edges w JOIN branchlab_g0.nodes d ON d.graph=w.graph AND d.id=w.dst "
        "WHERE w.graph=$1->>'graph' AND w.type='WRITE' AND (d.body->>'producer')::bigint IS DISTINCT FROM w.src)",p,
        "inconsistent self-produced WRITE/READ/READ_OWN_WRITE provenance");
    query("WITH raw AS MATERIALIZED (SELECT src,dst,id,graph FROM branchlab_g0.edges WHERE graph=$1->>'graph' AND type='READ_OWN_WRITE') "
        "SELECT r.src,r.dst,r.id,d.id,w.id,rd.id FROM raw r "
        "CROSS JOIN LATERAL (SELECT id,dst FROM branchlab_g0.edges WHERE graph=r.graph AND src=r.src "
        "AND type='WRITE' ORDER BY id OFFSET 0) w "
        "CROSS JOIN LATERAL (SELECT id,graph,kind,body FROM branchlab_g0.nodes WHERE id=w.dst OFFSET 0) d "
        "CROSS JOIN LATERAL (SELECT id,dst FROM branchlab_g0.edges WHERE graph=r.graph AND src=d.id "
        "AND type='READ' ORDER BY id OFFSET 0) rd "
        "WHERE d.graph=r.graph AND d.kind='Data' AND (d.body->>'producer')::bigint=r.src AND rd.dst=r.dst ORDER BY r.id,d.id",p);
    for (i=0;i<SPI_processed;i++)
    {
        OwnKey key={pg_strtoint64(cell(i,4)),pg_strtoint64(cell(i,2))};
        OwnRef *v;
        bool found;
        int64 producer=pg_strtoint64(cell(i,1)),raw=pg_strtoint64(cell(i,3)),write=pg_strtoint64(cell(i,5)),read=pg_strtoint64(cell(i,6));
        v=hash_search(g->own,&key,HASH_ENTER,&found);
        if (found) elog(ERROR,"ambiguous self-produced read provenance");
        v->producer=producer; v->write=write; v->raw=raw; v->read=read;
        add_edge(g,producer,key.reader,3,raw,key.data,write,raw,read,key.reader);
    }
    query("SELECT d.id FROM branchlab_g0.nodes d JOIN branchlab_g0.core_graphs c ON c.graph=d.graph "
        "WHERE d.graph=$1->>'graph' AND d.kind='Data' AND d.body->>'producer' IS NOT NULL "
        "AND d.id=ANY(c.physical_data_nodes) ORDER BY d.id",p);
    if (SPI_processed>100000) elog(ERROR,"own G2 route input exceeds existing G1 limit");
    initStringInfo(&own_ids); appendStringInfoChar(&own_ids,'[');
    for (i=0;i<SPI_processed;i++) appendStringInfo(&own_ids,"%s%s",i ? "," : "",cell(i,1));
    appendStringInfoChar(&own_ids,']');
    own_routes=parse(bl_semantic_graph_call("get_semantic_affected_routes",payload(p,psprintf("\"data_node_ids\":%s",own_ids.data))));
    if (JB_ROOT_COUNT(array(get(own_routes,"guarded_routes")))) elog(ERROR,"self-produced data cannot be guarded by a fixed SVN");
    direct=array(get(own_routes,"direct_routes"));
    for (i=0;i<JB_ROOT_COUNT(direct);i++)
    {
        Jsonb *r=at(direct,i);
        OwnKey key={id(get(r,"data_node_id")),id(get(r,"via_sql_id"))};
        OwnRef *v=hash_search(g->own,&key,HASH_FIND,NULL);
        char *type=string(get(r,"route_type"));
        int64 target=id(get(r,"target_id"));
        if (!v || id(get(r,"producer_sql_id"))!=v->producer) elog(ERROR,"effective own route lacks exact historical provenance");
        if (strcmp(type,"MASKED_DATA_FLOW") && strcmp(type,"REQUIRED_READ")) elog(ERROR,"unknown own route type");
        add_edge(g,v->producer,target,!strcmp(type,"MASKED_DATA_FLOW") ? 4 : 5,
            id(get(r,"edge_id")),key.data,v->write,v->raw,v->read,key.reader);
    }
    return g;
}

static int
edge_compare(const void *a,const void *b)
{
    const Dependency *x=a,*y=b;
#define CMP(field) if (x->field!=y->field) return (x->field>y->field)-(x->field<y->field)
    CMP(src); CMP(dst); CMP(edge); CMP(kind); CMP(data); CMP(write); CMP(raw); CMP(read); CMP(via);
#undef CMP
    return 0;
}

static void
build_pairs(Graph *g)
{
    int i,n=0;
    qsort(g->edges,g->ne,sizeof(Dependency),edge_compare);
    for (i=0;i<g->ne;i++) if (!n || edge_compare(&g->edges[n-1],&g->edges[i])) g->edges[n++]=g->edges[i];
    g->ne=n; g->pairs=palloc0(sizeof(Pair)*Max(n,1));
    g->edge_ids=map("base DATA_FLOW edge IDs",sizeof(int64),sizeof(IdIndex));
    for (i=0;i<n;i++)
    {
        Dependency *e=&g->edges[i];
        if (e->kind==0)
        {
            bool found;
            IdIndex *v=hash_search(g->edge_ids,&e->edge,HASH_ENTER,&found);
            if (found) elog(ERROR,"duplicate base DATA_FLOW edge");
            v->index=i;
        }
        if (!g->np || g->pairs[g->np-1].src!=e->src || g->pairs[g->np-1].dst!=e->dst)
        {
            Pair *pair=&g->pairs[g->np++];
            pair->src=e->src; pair->dst=e->dst; pair->first=i;
            g->nodes[e->dst].indegree++;
        }
        g->pairs[g->np-1].end=i+1;
    }
    for (i=g->np-1;i>=0;i--)
    {
        Pair *pair=&g->pairs[i];
        pair->next=g->nodes[pair->src].head; g->nodes[pair->src].head=i;
    }
    for (i=0;i<g->n;i++) g->nodes[i].blocked=palloc(sizeof(int64)*Max(g->nodes[i].indegree,1));
    /* All accepted execution edges strictly increase original node IDs. The
     * sorted node array is therefore a certified deterministic topo order. */
}

static void
mark(Graph *g,int target,int state,char *reason)
{
    ExecNode *n=&g->nodes[target];
    n->state=Max(n->state,state);
    if (state==INVALID) n->direct=lappend(n->direct,reason);
    else n->pending=lappend(n->pending,reason);
}

static EffectiveTrigger *
trigger_entry(HTAB *triggers,int64 key,bool insert)
{
    bool found;
    EffectiveTrigger *v=hash_search(triggers,&key,insert ? HASH_ENTER : HASH_FIND,&found);
    if (insert && !found) { v->u=false; v->seen=false; }
    if (!v) elog(ERROR,"physical route is not in this round's effective trigger set");
    return v;
}

static void
seed_physical(Jsonb *p,Jsonb *report,Graph *g,int *blocked_paths,int *physical_reasons,int *pending_gates)
{
    HTAB *triggers=map("effective triggers",sizeof(int64),sizeof(EffectiveTrigger));
    const char *fields[]={"effective_changed_data_node_ids","effective_unverifiable_data_node_ids"};
    Jsonb *ids=array(get(report,"trigger_ids")),*actual,*physical=object(get(report,"physical_routes"));
    int f,i;
    for (f=0;f<2;f++)
    {
        Jsonb *a=array(get(report,fields[f]));
        for (i=0;i<JB_ROOT_COUNT(a);i++)
        {
            EffectiveTrigger *v=trigger_entry(triggers,id(getIthJsonbValueFromContainer(&a->root,i)),true);
            if (f) v->u=true;
        }
    }
    if (JB_ROOT_COUNT(ids)!=hash_get_num_entries(triggers)) elog(ERROR,"incomplete effective trigger union");
    for (i=0;i<JB_ROOT_COUNT(ids);i++) (void)trigger_entry(triggers,id(getIthJsonbValueFromContainer(&ids->root,i)),false);
    actual=parse(bl_semantic_graph_call("get_semantic_affected_routes",payload(p,psprintf("\"data_node_ids\":%s",json(get(report,"trigger_ids"))))));
    for (f=0;f<2;f++)
    {
        const char *field=f ? "guarded_routes" : "direct_routes";
        Jsonb *a=array(get(actual,field)),*b=array(get(physical,field));
        if (JB_ROOT_COUNT(a)!=JB_ROOT_COUNT(b)) elog(ERROR,"incomplete trusted G2 physical route partition");
        for (i=0;i<JB_ROOT_COUNT(b);i++)
        {
            Jsonb *entry=at(b,i),*expected=at(a,i),*r=f ? object(get(entry,"route")) : entry;
            int target=node_index(g,id(get(r,"target_id"))),source=node_index(g,id(get(r,"via_sql_id")));
            int64 data=id(get(r,"data_node_id"));
            EffectiveTrigger *v=trigger_entry(triggers,data,false);
            char *type=string(get(r,"route_type"));
            char *ref=psprintf("/validation_report/physical_routes/%s/%d",field,i);
            char *gate=f ? string(get(entry,"gate_state")) : "DIRECT";
            char *reason;
            v->seen=true;
            if ((!f && strcmp(JsonbToCString(NULL,&entry->root,0),JsonbToCString(NULL,&expected->root,0))) ||
                (f && (strcmp(json(get(entry,"route")),json(get(expected,"route"))) ||
                       strcmp(json(get(entry,"required_svn_ids")),json(get(expected,"required_svn_ids"))))))
                elog(ERROR,"trusted validation path differs from authoritative G2");
            if (!g->nodes[source].sql || (!strcmp(type,"REQUIRED_READ") && (source!=target || !g->nodes[target].sql)) ||
                (!strcmp(type,"MASKED_DATA_FLOW") && g->nodes[target].sql)) elog(ERROR,"physical route endpoint mismatch");
            if (strcmp(type,"REQUIRED_READ") && strcmp(type,"MASKED_DATA_FLOW")) elog(ERROR,"unknown physical route type");
            if (f && !strcmp(gate,"BLOCKED"))
            {
                if (v->u) elog(ERROR,"effective unverifiable physical path cannot be BLOCKED");
                g->nodes[target].passed=lappend(g->nodes[target].passed,psprintf("\"%s\"",ref));
                (*blocked_paths)++; continue;
            }
            if (f && strcmp(gate,"OPEN_FALSE") && strcmp(gate,"OPEN_UNKNOWN") && strcmp(gate,"PENDING")) elog(ERROR,"unknown gate state");
            reason=psprintf("{\"reason\":\"%s\",\"evidence_ref\":\"%s\",\"data_node_id\":" INT64_FORMAT
                ",\"via_sql_id\":%s,\"edge_id\":%s,\"target_id\":%s,\"gate_state\":\"%s\",\"unverifiable\":%s%s%s}",
                f ? !strcmp(gate,"PENDING") ? "GATE_PENDING" : !strcmp(gate,"OPEN_FALSE") ? "GATE_OPEN_FALSE" : "GATE_OPEN_UNKNOWN" :
                    v->u ? "UNVERIFIABLE_PHYSICAL" : "DIRECT_PHYSICAL",ref,data,json(get(r,"via_sql_id")),json(get(r,"edge_id")),
                json(get(r,"target_id")),gate,v->u ? "true" : "false",f ? ",\"required_svn_ids\":" : "",f ? json(get(entry,"required_svn_ids")) : "");
            mark(g,target,f && !strcmp(gate,"PENDING") ? PENDING : INVALID,reason);
            if (f && !strcmp(gate,"PENDING")) (*pending_gates)++; else (*physical_reasons)++;
        }
    }
    for (i=0;i<JB_ROOT_COUNT(ids);i++)
        if (!trigger_entry(triggers,id(getIthJsonbValueFromContainer(&ids->root,i)),false)->seen) elog(ERROR,"effective trigger has no physical route");
    hash_destroy(triggers);
}

static void
seed_logical(Jsonb *report,Graph *g,int *logical_reasons,StringInfo unresolved)
{
    Jsonb *groups=array(get(report,"logical_routes")),*checks=array(get(report,"logical_checks"));
    int i,j;
    for (i=0;i<JB_ROOT_COUNT(groups);i++)
    {
        Jsonb *group=at(groups,i);
        int source=node_index(g,id(get(group,"sql_node_id")));
        Jsonb *routes=array(get(group,"routes"));
        bool self=false;
        if (!g->nodes[source].sql || g->nodes[source].logical_routes) elog(ERROR,"ambiguous logical SQL routing group");
        g->nodes[source].logical_routes=group;
        for (j=0;j<JB_ROOT_COUNT(routes);j++)
        {
            Jsonb *r=at(routes,j);
            char *type=string(get(r,"route_type"));
            if (!strcmp(type,"LOGICAL_READ_SQL"))
            {
                if (id(get(r,"target_id"))!=g->nodes[source].id || id(get(r,"via_sql_id"))!=g->nodes[source].id ||
                    get(r,"edge_id")->type!=jbvNull || self) elog(ERROR,"inconsistent logical source route");
                self=true;
            }
            else if (!strcmp(type,"LOGICAL_DATA_FLOW"))
            {
                int64 edge=id(get(r,"edge_id"));
                IdIndex *v=hash_search(g->edge_ids,&edge,HASH_FIND,NULL);
                if (!v || g->edges[v->index].src!=source || id(get(r,"via_sql_id"))!=g->nodes[source].id ||
                    id(get(r,"target_id"))!=g->nodes[g->edges[v->index].dst].id)
                    elog(ERROR,"logical DATA_FLOW is not an exact controlled SQL result dependency");
            }
            else elog(ERROR,"unknown logical route type");
        }
        if (!self) elog(ERROR,"missing logical SQL first hop");
    }
    for (i=0;i<JB_ROOT_COUNT(checks);i++)
    {
        Jsonb *c=at(checks,i);
        char *status=string(get(c,"status"));
        int source=node_index(g,id(get(c,"sql_id")));
        int index;
        Jsonb *group,*deps,*routes;
        JsonbValue *iv=get(c,"logical_dependency_index");
        if (iv->type!=jbvNumeric) elog(ERROR,"logical dependency index must be integer");
        index=pg_strtoint32(DatumGetCString(DirectFunctionCall1(numeric_out,NumericGetDatum(iv->val.numeric))));
        if (!strcmp(status,"MEMBERSHIP_UNCHANGED")) continue;
        group=g->nodes[source].logical_routes;
        if (!g->nodes[source].sql || !group) elog(ERROR,"logical check has no authoritative first hops");
        deps=array(get(group,"dependencies")); routes=array(get(group,"routes"));
        if (index<0 || index>=JB_ROOT_COUNT(deps) || strcmp(json(get(c,"dependency")),json(getIthJsonbValueFromContainer(&deps->root,index))))
            elog(ERROR,"logical check and frozen dependency disagree");
        if (!strcmp(status,"UNRESOLVED_WRITE_DEPENDENCY") || !strcmp(status,"UNVERIFIABLE"))
        {
            appendStringInfo(unresolved,"%s{\"check_index\":%d,\"status\":\"%s\",\"evidence_ref\":\"/validation_report/logical_checks/%d\"}",
                unresolved->len>1 ? "," : "",i,status,i);
        }
        if (!strcmp(status,"UNRESOLVED_WRITE_DEPENDENCY")) continue;
        if (strcmp(status,"MEMBERSHIP_CHANGED") && strcmp(status,"UNVERIFIABLE")) elog(ERROR,"unknown logical validation state");
        mark(g,source,INVALID,psprintf("{\"reason\":\"%s\",\"sql_id\":" INT64_FORMAT
            ",\"logical_dependency_index\":%d,\"evidence_ref\":\"/validation_report/logical_checks/%d\"}",
            !strcmp(status,"MEMBERSHIP_CHANGED") ? "LOGICAL_MEMBERSHIP_CHANGED" : "LOGICAL_UNVERIFIABLE",g->nodes[source].id,index,i));
        (*logical_reasons)++;
        for (j=0;j<JB_ROOT_COUNT(routes);j++)
        {
            Jsonb *r=at(routes,j);
            if (!strcmp(string(get(r,"route_type")),"LOGICAL_DATA_FLOW"))
            {
                int64 edge=id(get(r,"edge_id"));
                IdIndex *v=hash_search(g->edge_ids,&edge,HASH_FIND,NULL);
                if (!v) elog(ERROR,"logical result dependency absent from DAG");
                g->edges[v->index].logical_refs=lappend_int(g->edges[v->index].logical_refs,i);
            }
        }
    }
}

static char *
list_json(List *items)
{
    StringInfoData out;
    ListCell *v;
    initStringInfo(&out); appendStringInfoChar(&out,'[');
    foreach(v,items)
    {
        appendStringInfo(&out,"%s%s",out.len>1 ? "," : "",(char *)lfirst(v)); bounded(out.len);
    }
    appendStringInfoChar(&out,']');
    return out.data;
}

static char *
logical_refs_json(List *items)
{
    StringInfoData out;
    ListCell *v;
    initStringInfo(&out); appendStringInfoChar(&out,'[');
    foreach(v,items) appendStringInfo(&out,"%s\"/validation_report/logical_checks/%d\"",out.len>1 ? "," : "",lfirst_int(v));
    appendStringInfoChar(&out,']'); return out.data;
}

typedef struct WalkContext { Graph *graph; int *visited; } WalkContext;

static void
record_pending(void *context,int p,int predecessor_state)
{
    WalkContext *ctx=context;
    Graph *g=ctx->graph;
    Pair *pair=&g->pairs[p];
    ExecNode *src=&g->nodes[pair->src],*dst=&g->nodes[pair->dst];
    int e;
    dst->blocked[dst->nblocked++]=src->id;
    for (e=pair->first;e<pair->end;e++)
    {
        (*ctx->visited)++;
        dst->pending=lappend(dst->pending,psprintf("{\"reason\":\"UPSTREAM_RESULT_UNCERTAIN\",\"predecessor_id\":" INT64_FORMAT
            ",\"predecessor_state\":\"%s\",\"dependency_index\":%d,\"dependency_ref\":\"/execution_dependencies/%d\",\"logical_check_refs\":%s}",
            src->id,states[predecessor_state],e,e,logical_refs_json(g->edges[e].logical_refs)));
    }
}

static void
propagate(Graph *g,int *visited,int *visited_pairs,int *eager_pairs)
{
    BlWalkNode *nodes=palloc(sizeof(BlWalkNode)*Max(g->n,1));
    BlWalkPair *pairs=palloc(sizeof(BlWalkPair)*Max(g->np,1));
    WalkContext ctx={g,visited};
    BlWalkCounts counts;
    int i;
    for (i=0;i<g->n;i++) { nodes[i].state=g->nodes[i].state; nodes[i].head=g->nodes[i].head; }
    for (i=0;i<g->np;i++) { pairs[i].dst=g->pairs[i].dst; pairs[i].next=g->pairs[i].next; }
    counts=bl_propagation_walk(g->n,nodes,pairs,record_pending,&ctx);
    for (i=0;i<g->n;i++) { g->nodes[i].state=nodes[i].state; g->nodes[i].eager=nodes[i].eager; }
    *visited_pairs=counts.conditional_pairs; *eager_pairs=counts.eager_pairs;
}

static void
append_id(StringInfo out,int64 value)
{
    appendStringInfo(out,"%s" INT64_FORMAT,out->len>1 ? "," : "",value);
}

char *
bl_propagate_invalidations_mode(Jsonb *p, char **observed_frame, bool incremental)
{
    char *validation;
    Jsonb *report;
    Graph *g;
    StringInfoData out,nodes,dependencies,invalid,pending,valid,ready,blocked,independent,eager,candidates,unresolved,topo;
    instr_time phase,total;
    double validation_ms,dag_ms,seeds_ms,propagation_ms,assembly_ms,total_ms;
    int i,j,blocked_paths=0,physical_reasons=0,logical_reasons=0,pending_gates=0,visited=0,visited_pairs=0,eager_pairs=0;
    int invalid_n=0,pending_n=0,valid_n=0,ready_n=0,blocked_n=0,independent_n=0,eager_n=0,direct_pending_n=0;
    int sql[3]={0},llm[3]={0};
    Size memory_bytes;
    /* bl_validate_conflicts enforces graph-only input, RR, committed G2 and
     * all current-source protections. Exactly one invocation, never supplied. */
    INSTR_TIME_SET_CURRENT(total); INSTR_TIME_SET_CURRENT(phase);
    validation=bl_validate_conflicts_mode(p,observed_frame,incremental); report=parse(validation); validation_ms=elapsed(&phase);
    g=load_graph(p); build_pairs(g); dag_ms=elapsed(&phase);
    initStringInfo(&unresolved); appendStringInfoChar(&unresolved,'[');
    seed_physical(p,report,g,&blocked_paths,&physical_reasons,&pending_gates);
    seed_logical(report,g,&logical_reasons,&unresolved); appendStringInfoChar(&unresolved,']');
    for (i=0;i<g->n;i++) if (g->nodes[i].state==PENDING) direct_pending_n++;
    seeds_ms=elapsed(&phase);
    propagate(g,&visited,&visited_pairs,&eager_pairs); propagation_ms=elapsed(&phase);
#define INIT(name) initStringInfo(&name); appendStringInfoChar(&name,'[')
    INIT(nodes); INIT(dependencies); INIT(invalid); INIT(pending); INIT(valid); INIT(ready); INIT(blocked); INIT(independent); INIT(eager); INIT(candidates); INIT(topo);
#undef INIT
    for (i=0;i<g->ne;i++)
    {
        static const char *types[]={"DATA_FLOW","OUTPUT","CONTROL","OWN_READ_OWN_WRITE","OWN_G2_MASKED_DATA_FLOW","OWN_G2_REQUIRED_READ"};
        Dependency *e=&g->edges[i];
        appendStringInfo(&dependencies,"%s{\"src_node_id\":" INT64_FORMAT ",\"target_node_id\":" INT64_FORMAT
            ",\"dependency_type\":\"%s\",\"edge_id\":" INT64_FORMAT,
            i ? "," : "",g->nodes[e->src].id,g->nodes[e->dst].id,types[e->kind],e->edge);
        if (e->kind>=3) appendStringInfo(&dependencies,",\"data_node_id\":" INT64_FORMAT ",\"write_edge_id\":" INT64_FORMAT
            ",\"read_own_write_edge_id\":" INT64_FORMAT ",\"read_edge_id\":" INT64_FORMAT ",\"via_sql_id\":" INT64_FORMAT,
            e->data,e->write,e->raw,e->read,e->via);
        appendStringInfoChar(&dependencies,'}'); bounded(dependencies.len);
    }
    for (i=0;i<g->n;i++)
    {
        ExecNode *n=&g->nodes[i];
        StringInfoData parents;
        initStringInfo(&parents); appendStringInfoChar(&parents,'[');
        /* Sources are visited in increasing node ID; each unique pair once. */
        for (j=0;j<n->nblocked;j++) append_id(&parents,n->blocked[j]);
        appendStringInfoChar(&parents,']');
        if (n->state==INVALID && n->direct==NIL) elog(ERROR,"INVALID execution has no direct evidence");
        if (n->sql) sql[n->state]++; else llm[n->state]++;
        append_id(&topo,n->id);
        appendStringInfo(&nodes,"%s{\"node_id\":" INT64_FORMAT ",\"kind\":\"%s\",\"event\":%s,\"state\":\"%s\","
            "\"direct_reasons\":%s,\"pending_reasons\":%s,\"blocked_by_predecessor_ids\":%s,\"blocked_physical_evidence_refs\":%s}",
            i ? "," : "",n->id,n->sql ? "SQL" : "LLM",n->event,states[n->state],list_json(n->direct),list_json(n->pending),parents.data,list_json(n->passed));
        bounded(nodes.len);
        if (n->state==INVALID)
        {
            append_id(&invalid,n->id); invalid_n++;
            if (n->nblocked) { append_id(&blocked,n->id); blocked_n++; }
            else { append_id(&ready,n->id); ready_n++; }
            appendStringInfo(&candidates,"%s{\"node_id\":" INT64_FORMAT ",\"kind\":\"%s\",\"dependency_frontier_ready\":%s,\"blocked_by_predecessor_ids\":%s}",
                candidates.len>1 ? "," : "",n->id,n->sql ? "SQL" : "LLM",n->nblocked ? "false" : "true",parents.data);
        }
        else if (n->state==PENDING)
        {
            append_id(&pending,n->id); pending_n++;
            if (!n->nblocked) { append_id(&independent,n->id); independent_n++; }
        }
        else { append_id(&valid,n->id); valid_n++; }
        if (n->eager) { append_id(&eager,n->id); eager_n++; }
    }
#define CLOSE(name) appendStringInfoChar(&name,']')
    CLOSE(nodes); CLOSE(dependencies); CLOSE(invalid); CLOSE(pending); CLOSE(valid); CLOSE(ready); CLOSE(blocked); CLOSE(independent); CLOSE(eager); CLOSE(candidates); CLOSE(topo);
#undef CLOSE
    assembly_ms=elapsed(&phase); total_ms=elapsed(&total);
    memory_bytes=MemoryContextMemAllocated(CurrentMemoryContext,true);
    initStringInfo(&out);
    appendStringInfo(&out,"{\"graph\":%s,\"validation_id\":%s,\"snapshot\":%s,\"snapshot_scope\":%s,"
        "\"input_source\":\"current_database_snapshot\",\"authoritative_for_commit\":false,\"validation_report\":%s,"
        "\"node_states\":%s,\"execution_dependencies\":%s,\"topological_node_ids\":%s,\"invalid_node_ids\":%s,\"pending_node_ids\":%s,\"valid_node_ids\":%s,"
        "\"ready_invalid_node_ids\":%s,\"blocked_invalid_node_ids\":%s,\"pending_without_execution_predecessor_ids\":%s,"
        "\"repair_candidates\":%s,\"frontier_semantics\":\"dependency_order_only; no business execution authorization\","
        "\"eager_closure_node_ids\":%s,\"eager_pending_seed_policy\":\"pending-only gate seeds excluded and separately counted\","
        "\"unresolved_obligations\":{\"own_reads\":{\"evidence_ref\":\"/validation_report/own_read_obligations\",\"count\":%u},"
        "\"writes\":{\"evidence_ref\":\"/validation_report/write_obligations\",\"count\":%u},\"logical\":%s,"
        "\"private_writes\":{\"evidence_ref\":\"/validation_report/private_write_observations\",\"count\":%s,\"key_collision_count\":%s}},"
        "\"stats\":{\"validation_call_count\":1,\"execution_node_count\":%d,\"dag_dependency_count\":%d,\"dag_unique_pair_count\":%d,"
        "\"visited_dependency_count\":%d,\"visited_pair_count\":%d,\"physical_invalid_reason_count\":%d,\"logical_invalid_reason_count\":%d,"
        "\"direct_invalid_seed_count\":%d,\"direct_pending_seed_count\":%d,\"pending_gate_reason_count\":%d,\"blocked_physical_path_count\":%d,"
        "\"invalid_count\":%d,\"pending_count\":%d,\"valid_count\":%d,\"ready_invalid_count\":%d,\"blocked_invalid_count\":%d,"
        "\"pending_without_execution_predecessor_count\":%d,\"eager_immediate_invalid_count\":%d,\"eager_visited_pair_count\":%d,"
        "\"sql_state_counts\":{\"VALID\":%d,\"PENDING\":%d,\"INVALID\":%d},\"llm_state_counts\":{\"VALID\":%d,\"PENDING\":%d,\"INVALID\":%d},"
        "\"memory_context_allocated_bytes_at_assembly\":%zu},"
        "\"timings_ms\":{\"validation_ms\":%.6f,\"dag_load_and_topology_ms\":%.6f,\"seed_validation_ms\":%.6f,"
        "\"propagation_and_eager_ms\":%.6f,\"candidate_assembly_ms\":%.6f,\"native_stages_ms\":%.6f}}",
        json(get(report,"graph")),json(get(report,"validation_id")),json(get(report,"snapshot")),json(get(report,"snapshot_scope")),validation,
        nodes.data,dependencies.data,topo.data,invalid.data,pending.data,valid.data,ready.data,blocked.data,independent.data,candidates.data,eager.data,
        JB_ROOT_COUNT(array(get(report,"own_read_obligations"))),JB_ROOT_COUNT(array(get(report,"write_obligations"))),unresolved.data,
        json(get(object(get(report,"stats")),"private_intent_count")),json(get(object(get(report,"stats")),"private_key_collision_count")),
        g->n,g->ne,g->np,visited,visited_pairs,physical_reasons,logical_reasons,invalid_n,direct_pending_n,pending_gates,blocked_paths,
        invalid_n,pending_n,valid_n,ready_n,blocked_n,independent_n,eager_n,eager_pairs,
        sql[VALID],sql[PENDING],sql[INVALID],llm[VALID],llm[PENDING],llm[INVALID],memory_bytes,
        validation_ms,dag_ms,seeds_ms,propagation_ms,assembly_ms,total_ms);
    bounded(out.len);
    return out.data;
}

char *
bl_propagate_invalidations_frame(Jsonb *p, char **observed_frame)
{
    return bl_propagate_invalidations_mode(p,observed_frame,false);
}

char *
bl_propagate_invalidations(Jsonb *p)
{
    return bl_propagate_invalidations_frame(p,NULL);
}
