/* Native SVN definitions and exact Numeric typed trees, not G2 path gating.
 * Only supplied/historical frames are evaluated. No current source reads.
 */
#include "postgres.h"
#include "repair_internal.h"
#include "executor/spi.h"
#include "lib/stringinfo.h"
#include "utils/builtins.h"
#include "utils/jsonb.h"
#include "utils/memutils.h"
#include "utils/numeric.h"
#include "catalog/pg_type_d.h"
#include "semantic_nodes.h"
#include "effective_sets.h"
#include "core_graph.h"
#include "pruning_rules.h"

#define MAX_RULES 256
#define MAX_BINDINGS 32
#define MAX_DEPTH 16
#define MAX_AST 256
#define MAX_BYTES (1024*1024)

typedef struct Binding
{
    char *name,*descriptor;
    Oid oid;
    int64 node,edge;
    Numeric historical;
    bool used;
} Binding;

typedef enum Op
{
    REF,CONST,ADD,SUB,LE,LT,GE,GT,EQ,NE,AND,OR,NOT
} Op;

typedef struct SemExpr
{
    Op op;
    bool boolean;
    int ref;
    Numeric constant;
    struct SemExpr *a,*b;
    char *normalized;
} SemExpr;

typedef struct Compiled
{
    char *rule_id,*definition;
    int nbindings,nodes;
    Binding bindings[MAX_BINDINGS];
    SemExpr *root;
} Compiled;

struct FrozenSvnSet
{
    Compiled *rules[MAX_RULES];
};

typedef struct Value
{
    bool known,boolean;
    Numeric numeric;
    const char *reason;
} Value;

static void
query(const char *sql,Jsonb *p)
{
    Oid type=JSONBOID;
    Datum value=JsonbPGetDatum(p);
    if (SPI_execute_with_args(sql,1,&type,&value,NULL,false,0)<0) elog(ERROR,"semantic SPI failure");
}

static char *
cell(uint64 row,int col)
{
    char *s=SPI_getvalue(SPI_tuptable->vals[row],SPI_tuptable->tupdesc,col);
    if (!s) elog(ERROR,"missing semantic metadata");
    return pstrdup(s);
}

static char *
one(const char *sql,Jsonb *p)
{
    query(sql,p);
    if (SPI_processed!=1) elog(ERROR,"unknown or ambiguous semantic binding/node");
    return cell(0,1);
}

static Jsonb *
parse(const char *s)
{
    return DatumGetJsonbP(DirectFunctionCall1(jsonb_in,CStringGetDatum(s)));
}

static JsonbValue *
get(Jsonb *p,const char *name,bool required)
{
    JsonbValue key,*v;
    key.type=jbvString; key.val.string.val=(char *)name; key.val.string.len=strlen(name);
    v=findJsonbValueFromContainer(&p->root,JB_FOBJECT,&key);
    if (!v && required) elog(ERROR,"missing semantic field: %s",name);
    return v;
}

static char *
json(JsonbValue *v)
{
    if (!v) elog(ERROR,"missing semantic JSON value");
    return JsonbToCString(NULL,&JsonbValueToJsonb(v)->root,0);
}

static Jsonb *
object(JsonbValue *v)
{
    Jsonb *j;
    if (!v) elog(ERROR,"missing semantic object");
    j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_OBJECT(j)) elog(ERROR,"semantic JSON object required");
    return j;
}

static Jsonb *
array(JsonbValue *v,int limit)
{
    Jsonb *j;
    if (!v) elog(ERROR,"missing semantic array");
    j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_ARRAY(j) || JB_ROOT_IS_SCALAR(j) || JB_ROOT_COUNT(j)>limit)
        elog(ERROR,"semantic array limit/type error (%d)",limit);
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
            elog(ERROR,"unknown field in semantic protocol");
}

static char *
string(JsonbValue *v)
{
    if (!v || v->type!=jbvString) elog(ERROR,"semantic string required");
    return pnstrdup(v->val.string.val,v->val.string.len);
}

static int64
integer(JsonbValue *v)
{
    if (!v || v->type!=jbvNumeric) elog(ERROR,"semantic ID/version must be an integer JSON number");
    return pg_strtoint64(DatumGetCString(DirectFunctionCall1(numeric_out,NumericGetDatum(v->val.numeric))));
}

static bool
identifier(const char *s)
{
    int i,n=strlen(s);
    if (n<1 || n>64) return false;
    for (i=0;i<n;i++)
        if (!((s[i]>='a' && s[i]<='z') || (s[i]>='A' && s[i]<='Z') || s[i]=='_' || (i && s[i]>='0' && s[i]<='9')))
            return false;
    return true;
}

/* Restricted decimal strings. No exponent, whitespace, double or SQL casts. */
static bool
decimal_lex(const char *s)
{
    int i=0,digits=0,scale=0,before=0;
    if (s[i]=='-') i++;
    while (s[i]>='0' && s[i]<='9') { i++; digits++; before++; }
    if (!before) return false;
    if (s[i]=='.')
    {
        i++;
        while (s[i]>='0' && s[i]<='9') { i++; digits++; scale++; }
        if (!scale) return false;
    }
    return !s[i] && digits<=128 && scale<=32;
}

static Numeric
number(const char *s)
{
    return DatumGetNumeric(DirectFunctionCall3(numeric_in,CStringGetDatum(s),ObjectIdGetDatum(InvalidOid),Int32GetDatum(-1)));
}

static char *
number_text(Numeric n)
{
    return DatumGetCString(DirectFunctionCall1(numeric_out,NumericGetDatum(n)));
}

static int
compare(Numeric a,Numeric b)
{
    return DatumGetInt32(DirectFunctionCall2(numeric_cmp,NumericGetDatum(a),NumericGetDatum(b)));
}

static bool
supported(Oid oid)
{
    return oid==20 || oid==21 || oid==23 || oid==1700;
}

static bool
in_type_range(Numeric n,Oid oid)
{
    int64 low,high;
    char *canonical;
    if (oid==1700) return true; /* typmod is a future trusted-reader obligation. */
    if (!supported(oid)) return false;
    canonical=numeric_normalize(n);
    if (strchr(canonical,'.')) return false; /* Equal decimal integers accepted. */
    low=oid==21 ? -32768 : oid==23 ? INT64CONST(-2147483648) : PG_INT64_MIN;
    high=oid==21 ? 32767 : oid==23 ? INT64CONST(2147483647) : PG_INT64_MAX;
    return compare(n,int64_to_numeric(low))>=0 && compare(n,int64_to_numeric(high))<=0;
}

static SemExpr *
compile_expr(JsonbValue *v,Compiled *r,int depth)
{
    Jsonb *j=object(v);
    JsonbValue *ref=get(j,"ref",false),*constant=get(j,"const",false);
    SemExpr *e=palloc0(sizeof(SemExpr));
    if (depth>MAX_DEPTH || ++r->nodes>MAX_AST) elog(ERROR,"semantic AST depth/node limit exceeded");
    if (ref)
    {
        char *name=string(ref);
        int i;
        keys(j,",ref,");
        if (!identifier(name)) elog(ERROR,"invalid semantic reference name");
        for (i=0;i<r->nbindings && strcmp(name,r->bindings[i].name);i++);
        if (i==r->nbindings) elog(ERROR,"undeclared semantic reference");
        e->op=REF; e->ref=i; r->bindings[i].used=true;
        e->normalized=psprintf("{\"ref\":\"%s\"}",name);
    }
    else if (constant)
    {
        Jsonb *c=object(constant);
        char *s;
        keys(j,",const,"); keys(c,",type,value,");
        if (strcmp(string(get(c,"type",true)),"numeric")) elog(ERROR,"only numeric constants are supported");
        s=string(get(c,"value",true));
        if (!decimal_lex(s)) elog(ERROR,"constant must be a bounded finite decimal string");
        e->op=CONST; e->constant=number(s);
        e->normalized=psprintf("{\"const\":{\"type\":\"numeric\",\"value\":\"%s\"}}",numeric_normalize(e->constant));
    }
    else
    {
        const char *names[]={"add","sub","le","lt","ge","gt","eq","ne","and","or","not"};
        Op ops[]={ADD,SUB,LE,LT,GE,GT,EQ,NE,AND,OR,NOT};
        Jsonb *args;
        JsonbIterator *it;
        JsonbValue arg;
        JsonbIteratorToken token;
        char *op=string(get(j,"op",true));
        int i,k=0,arity;
        keys(j,",op,args,");
        for (i=0;i<lengthof(ops) && strcmp(op,names[i]);i++);
        if (i==lengthof(ops)) elog(ERROR,"unknown semantic AST operator");
        e->op=ops[i]; arity=e->op==NOT ? 1 : 2;
        args=array(get(j,"args",true),2);
        if (JB_ROOT_COUNT(args)!=arity) elog(ERROR,"semantic AST arity mismatch");
        it=JsonbIteratorInit(&args->root);
        while ((token=JsonbIteratorNext(&it,&arg,true))!=WJB_DONE)
            if (token==WJB_ELEM)
            {
                SemExpr *child=compile_expr(&arg,r,depth+1);
                if (k++==0) e->a=child; else e->b=child;
            }
        if (e->op==AND || e->op==OR || e->op==NOT)
        {
            if (!e->a->boolean || (e->b && !e->b->boolean)) elog(ERROR,"semantic boolean operands required");
            e->boolean=true;
        }
        else
        {
            if (e->a->boolean || e->b->boolean) elog(ERROR,"semantic numeric operands required");
            e->boolean=e->op!=ADD && e->op!=SUB;
        }
        e->normalized=psprintf("{\"op\":\"%s\",\"args\":[%s%s%s]}",op,e->a->normalized,e->b ? "," : "",e->b ? e->b->normalized : "");
    }
    return e;
}

static Value
evaluate(SemExpr *e,Numeric *frame)
{
    Value out={true,false,NULL,NULL},a,b;
    int cmp;
    if (e->op==REF) { out.numeric=frame[e->ref]; return out; }
    if (e->op==CONST) { out.numeric=e->constant; return out; }
    a=evaluate(e->a,frame);
    if (e->b) b=evaluate(e->b,frame); else b=a;
    if (!a.known) return a;
    if (!b.known) return b;
    if (e->op==ADD || e->op==SUB)
    {
        out.numeric=DatumGetNumeric(DirectFunctionCall2(e->op==ADD ? numeric_add : numeric_sub,NumericGetDatum(a.numeric),NumericGetDatum(b.numeric)));
        if (!decimal_lex(number_text(out.numeric))) { out.known=false; out.reason="intermediate_out_of_range"; }
    }
    else if (e->op==AND) out.boolean=a.boolean && b.boolean;
    else if (e->op==OR) out.boolean=a.boolean || b.boolean;
    else if (e->op==NOT) out.boolean=!a.boolean;
    else
    {
        cmp=compare(a.numeric,b.numeric);
        out.boolean=e->op==LE ? cmp<=0 : e->op==LT ? cmp<0 : e->op==GE ? cmp>=0 : e->op==GT ? cmp>0 : e->op==EQ ? cmp==0 : cmp!=0;
    }
    return out;
}

static char *
with_graph(Jsonb *p,const char *fields)
{
    return psprintf("{\"graph\":%s,%s}",json(get(p,"graph",true)),fields);
}

/* Share the Task 05 compiler, exact Numeric AST and expression limits.
 * The repair module supplies only values resolved from actual G0 results. */
const char *
bl_reuse_predicate(Jsonb *spec, Jsonb *values)
{
    Compiled *r = palloc0(sizeof(Compiled));
    Jsonb *bindings = array(get(spec,"bindings",true),MAX_BINDINGS);
    Numeric frame[MAX_BINDINGS];
    bool unknown = false;
    Value result;
    int i, j;

    r->nbindings = JB_ROOT_COUNT(bindings);
    if (!r->nbindings)
        elog(ERROR,"reuse contract needs at least one binding");
    for (i=0;i<r->nbindings;i++)
    {
        Jsonb *binding = object(getIthJsonbValueFromContainer(&bindings->root,i));
        char *name = string(get(binding,"name",true));
        JsonbValue *value = get(values,name,false);

        if (!identifier(name))
            elog(ERROR,"invalid reuse binding name");
        for (j=0;j<i;j++)
            if (!strcmp(r->bindings[j].name,name))
                elog(ERROR,"duplicate reuse binding name");
        r->bindings[i].name = name;
        if (!value || value->type!=jbvNumeric)
            unknown = true;
        else
            frame[i] = value->val.numeric;
    }
    r->root = compile_expr(get(spec,"predicate",true),r,1);
    if (!r->root->boolean)
        elog(ERROR,"reuse predicate root must be Bool");
    for (i=0;i<r->nbindings;i++)
        if (!r->bindings[i].used)
            elog(ERROR,"unused reuse binding");
    if (unknown)
        return "UNKNOWN";
    result = evaluate(r->root,frame);
    return !result.known ? "UNKNOWN" : result.boolean ? "TRUE" : "FALSE";
}

static Binding
resolve_binding(Jsonb *p,Jsonb *spec,int64 target)
{
    Binding b;
    int64 source=integer(get(spec,"source_sql_id",true)),table=integer(get(spec,"table_id",true)),uid;
    char *column=string(get(spec,"column_id",true)),*row=json(get(spec,"row_id",true));
    char *version,*raw,*hex,*producer;
    int size,pos;
    Jsonb *historical,*routes;
    JsonbValue scalar,item;
    JsonbIterator *it;
    JsonbIteratorToken token;
    bool matched=false;
    char *route;
    memset(&b,0,sizeof(b));
    keys(spec,",name,source_sql_id,table_id,row_id,column_id,");
    b.name=string(get(spec,"name",true));
    if (!identifier(b.name) || source<=0 || table<=0 || table>PG_UINT32_MAX) elog(ERROR,"invalid semantic binding name or ID");
    query(psprintf("SELECT e.id,u.id FROM branchlab_g0.edges e JOIN branchlab_g0.shared_sets u ON u.graph=e.graph AND u.source_sql_id=e.src "
        "JOIN branchlab_g0.edge_effective_sets x ON x.graph=e.graph AND x.edge_id=e.id AND x.universe_id=u.id "
        "JOIN branchlab_g0.nodes s ON s.graph=e.graph AND s.id=e.src AND s.kind='SQL' "
        "WHERE e.graph=$1->>'graph' AND e.type='DATA_FLOW' AND e.src=" INT64_FORMAT " AND e.dst=" INT64_FORMAT,source,target),p);
    if (SPI_processed!=1) elog(ERROR,"semantic binding requires an exact source/target DATA_FLOW");
    b.edge=pg_strtoint64(cell(0,1)); uid=pg_strtoint64(cell(0,2));
    /* Reuse primary-key/table validation without reading the source relation. */
    (void)bl_sets_call("select_positions",parse(with_graph(p,psprintf("\"universe\":" INT64_FORMAT
        ",\"selector\":{\"kind\":\"rows\",\"table_id\":" INT64_FORMAT ",\"row_ids\":[%s]}",uid,table,row))));
    query(psprintf("SELECT d.id,u.size,p.position,encode(x.mask,'hex'),d.body->'value_ref',"
        "coalesce(d.body->>'version_ref',''),coalesce(d.body->>'producer','null'),(a->>2)::oid "
        "FROM branchlab_g0.set_positions p JOIN branchlab_g0.shared_sets u ON u.graph=p.graph AND u.id=p.universe_id "
        "JOIN branchlab_g0.nodes d ON d.graph=p.graph AND d.id=p.data_node_id AND d.kind='Data' "
        "JOIN branchlab_g0.edge_effective_sets x ON x.graph=p.graph AND x.universe_id=u.id AND x.edge_id=" INT64_FORMAT
        " JOIN branchlab_g0.relations r ON r.graph=p.graph AND r.relid=p.table_id "
        "CROSS JOIN LATERAL jsonb_array_elements(r.signature) a "
        "WHERE p.graph=$1->>'graph' AND p.universe_id=" INT64_FORMAT " AND p.table_id=" INT64_FORMAT "::oid "
        "AND p.row_id=%s::jsonb AND p.column_id=%s AND a->>1=p.column_id",b.edge,uid,table,quote_literal_cstr(row),quote_literal_cstr(column)),p);
    if (SPI_processed!=1) elog(ERROR,"unknown/ambiguous historical semantic position");
    b.node=pg_strtoint64(cell(0,1)); size=pg_strtoint32(cell(0,2)); pos=pg_strtoint32(cell(0,3));
    hex=cell(0,4); raw=cell(0,5); version=cell(0,6); producer=cell(0,7); b.oid=(Oid)pg_strtoint64(cell(0,8));
    if (!bl_bitmap_contains(bl_bitmap_decode(size,hex),pos)) elog(ERROR,"semantic binding was pruned from its target route");
    if (strcmp(producer,"null")) elog(ERROR,"self-produced semantic bindings are unsupported");
    if (!supported(b.oid)) elog(ERROR,"semantic binding type is not exact numeric");
    historical=parse(raw);
    if (!*version || !JsonbExtractScalar(&historical->root,&scalar) || scalar.type!=jbvNumeric)
        elog(ERROR,"semantic history requires a finite non-NULL numeric value and version");
    b.historical=scalar.val.numeric;
    if (!decimal_lex(number_text(b.historical)) || !in_type_range(b.historical,b.oid))
        elog(ERROR,"semantic historical number outside supported bounds");
    routes=parse(bl_core_call("get_affected_routes",parse(with_graph(p,psprintf("\"data_node_ids\":[" INT64_FORMAT "]",b.node)))));
    it=JsonbIteratorInit(&routes->root);
    while ((token=JsonbIteratorNext(&it,&item,true))!=WJB_DONE)
        if (token==WJB_ELEM)
        {
            Jsonb *r=object(&item);
            if (!strcmp(string(get(r,"route_type",true)),"MASKED_DATA_FLOW") && integer(get(r,"edge_id",true))==b.edge &&
                integer(get(r,"via_sql_id",true))==source && integer(get(r,"target_id",true))==target) matched=true;
        }
    if (!matched) elog(ERROR,"semantic binding lacks an authoritative G1 masked route");
    route=psprintf("{\"data_node_id\":" INT64_FORMAT ",\"via_sql_id\":" INT64_FORMAT ",\"edge_id\":" INT64_FORMAT
                   ",\"target_id\":" INT64_FORMAT ",\"route_type\":\"MASKED_DATA_FLOW\"}",b.node,source,b.edge,target);
    b.descriptor=one(psprintf("SELECT jsonb_build_object('name',%s,'source_sql_id'," INT64_FORMAT ",'table_id'," INT64_FORMAT
        ",'row_id',%s::jsonb,'column_id',%s,'data_node_id'," INT64_FORMAT ",'historical_version_ref',%s,"
        "'type_oid',%u,'type_kind','numeric','historical_value',%s,'route_ref',%s::jsonb)",quote_literal_cstr(b.name),source,table,
        quote_literal_cstr(row),quote_literal_cstr(column),b.node,quote_literal_cstr(version),b.oid,
        quote_literal_cstr(numeric_normalize(b.historical)),quote_literal_cstr(route)),p);
    return b;
}

static Compiled *
compile_rule(Jsonb *p,Jsonb *spec)
{
    Compiled *r=palloc0(sizeof(Compiled));
    Jsonb *bindings;
    JsonbIterator *it;
    JsonbIteratorToken token;
    JsonbValue item;
    int64 target=integer(get(spec,"protected_result",true));
    int i;
    Numeric frame[MAX_BINDINGS];
    Value original;
    StringInfoData desc,covered;
    keys(spec,",rule_id,protected_result,bindings,predicate,");
    r->rule_id=string(get(spec,"rule_id",true));
    if (!identifier(r->rule_id) || target<=0) elog(ERROR,"invalid semantic rule ID/protected result");
    (void)one(psprintf("SELECT id FROM branchlab_g0.nodes WHERE graph=$1->>'graph' AND id=" INT64_FORMAT " AND kind='LLM'",target),p);
    bindings=array(get(spec,"bindings",true),MAX_BINDINGS);
    if (!JB_ROOT_COUNT(bindings)) elog(ERROR,"semantic rule needs at least one binding");
    it=JsonbIteratorInit(&bindings->root);
    while ((token=JsonbIteratorNext(&it,&item,true))!=WJB_DONE)
        if (token==WJB_ELEM)
        {
            Binding b=resolve_binding(p,object(&item),target);
            for (i=0;i<r->nbindings;i++)
                if (!strcmp(b.name,r->bindings[i].name) || (b.node==r->bindings[i].node && b.edge==r->bindings[i].edge))
                    elog(ERROR,"duplicate semantic binding name or route");
            r->bindings[r->nbindings++]=b;
        }
    r->root=compile_expr(get(spec,"predicate",true),r,1);
    if (!r->root->boolean) elog(ERROR,"semantic predicate root must be Bool");
    initStringInfo(&desc); initStringInfo(&covered);
    appendStringInfoChar(&desc,'['); appendStringInfoChar(&covered,'[');
    for (i=0;i<r->nbindings;i++)
    {
        if (!r->bindings[i].used) elog(ERROR,"unused declared semantic binding");
        frame[i]=r->bindings[i].historical;
        appendStringInfo(&desc,"%s%s",i ? "," : "",r->bindings[i].descriptor);
        appendStringInfo(&covered,"%s%s",i ? "," : "",json(get(parse(r->bindings[i].descriptor),"route_ref",true)));
    }
    appendStringInfoChar(&desc,']'); appendStringInfoChar(&covered,']');
    original=evaluate(r->root,frame);
    if (!original.known || !original.boolean) elog(ERROR,"semantic historical predicate must be TRUE");
    r->definition=psprintf("{\"rule_id\":\"%s\",\"protected_result_id\":" INT64_FORMAT
        ",\"bindings\":%s,\"predicate\":%s,\"covered_routes\":%s,\"original_result\":\"TRUE\"}",
        r->rule_id,target,desc.data,r->root->normalized,covered.data);
    return r;
}

static char *
nodes(Jsonb *p)
{
    return one("SELECT jsonb_build_object('installed',EXISTS(SELECT 1 FROM branchlab_g0.semantic_plans WHERE graph=$1->>'graph'),"
        "'rule_count',count(*),'nodes',coalesce(jsonb_agg(definition || jsonb_build_object('svn_id',svn_id) ORDER BY svn_id),'[]'::jsonb)) "
        "FROM branchlab_g0.semantic_nodes WHERE graph=$1->>'graph'",p);
}

static char *
compile_plan(Jsonb *p,bool install)
{
    Jsonb *plan=object(get(p,"plan",true)),*rules;
    JsonbIterator *it;
    JsonbIteratorToken token;
    JsonbValue item;
    Compiled *compiled[MAX_RULES];
    int n=0,i;
    StringInfoData out;
    keys(p,",graph,plan,"); keys(plan,",version,rules,");
    if (integer(get(plan,"version",true))!=1) elog(ERROR,"unsupported semantic protocol version");
    if (strlen(json(get(p,"plan",true)))>MAX_BYTES) elog(ERROR,"semantic plan exceeds 1 MiB");
    rules=array(get(plan,"rules",true),MAX_RULES);
    it=JsonbIteratorInit(&rules->root);
    while ((token=JsonbIteratorNext(&it,&item,true))!=WJB_DONE)
        if (token==WJB_ELEM)
        {
            Compiled *r=compile_rule(p,object(&item));
            for (i=0;i<n;i++) if (!strcmp(r->rule_id,compiled[i]->rule_id)) elog(ERROR,"duplicate semantic rule_id");
            compiled[n++]=r;
        }
    if (install)
    {
        query("SELECT plan=$1->'plan' FROM branchlab_g0.semantic_plans WHERE graph=$1->>'graph'",p);
        if (SPI_processed)
        {
            if (strcmp(cell(0,1),"t")) elog(ERROR,"one immutable semantic plan per graph; alternatives forbidden");
            return nodes(p);
        }
        query("INSERT INTO branchlab_g0.semantic_plans VALUES($1->>'graph',$1->'plan')",p);
        for (i=0;i<n;i++)
            query(psprintf("INSERT INTO branchlab_g0.semantic_nodes VALUES($1->>'graph',%d,%s,%s::jsonb)",i+1,
                           quote_literal_cstr(compiled[i]->rule_id),quote_literal_cstr(compiled[i]->definition)),p);
        return nodes(p);
    }
    initStringInfo(&out); appendStringInfo(&out,"{\"version\":1,\"rule_count\":%d,\"rules\":[",n);
    for (i=0;i<n;i++) appendStringInfo(&out,"%s%s",i ? "," : "",compiled[i]->definition);
    appendStringInfoString(&out,"]}"); return out.data;
}

static Compiled *
decode_definition(Jsonb *definition)
{
    Jsonb *bindings=array(get(definition,"bindings",true),MAX_BINDINGS);
    JsonbIterator *it=JsonbIteratorInit(&bindings->root);
    JsonbIteratorToken token;
    JsonbValue item;
    Compiled *r=palloc0(sizeof(Compiled));

    r->rule_id=string(get(definition,"rule_id",true));
    while ((token=JsonbIteratorNext(&it,&item,true))!=WJB_DONE)
        if (token==WJB_ELEM)
        {
            Jsonb *b=object(&item);
            Binding *slot=&r->bindings[r->nbindings++];
            slot->name=string(get(b,"name",true)); slot->oid=(Oid)integer(get(b,"type_oid",true));
            slot->historical=number(string(get(b,"historical_value",true)));
        }
    r->root=compile_expr(get(definition,"predicate",true),r,1);
    if (!r->root->boolean) elog(ERROR,"invalid stored semantic AST");
    return r;
}

static char *
evaluate_node(Jsonb *p,bool current,const Compiled *r)
{
    int64 id=integer(get(p,"svn_id",true));
    char *mode=string(get(p,"mode",true));
    bool historical=!strcmp(mode,"historical");
    Jsonb *values=NULL;
    JsonbIterator *it;
    JsonbIteratorToken token;
    JsonbValue item;
    Numeric frame[MAX_BINDINGS];
    const char *reason=NULL;
    Value result;
    int i;
    if (historical) keys(p,",graph,svn_id,mode,");
    else
    {
        keys(p,",graph,svn_id,mode,values,");
        if (strcmp(mode,"supplied")) elog(ERROR,"unknown semantic evaluation mode");
        values=object(get(p,"values",true));
        if (strlen(json(get(p,"values",true)))>MAX_BYTES) elog(ERROR,"semantic frame exceeds 1 MiB");
    }
    if (id<=0 || id>MAX_RULES) elog(ERROR,"invalid SVN ID");
    if (!r)
        r=decode_definition(parse(one(psprintf("SELECT definition FROM branchlab_g0.semantic_nodes WHERE graph=$1->>'graph' AND svn_id=" INT64_FORMAT,id),p)));
    if (values)
    {
        it=JsonbIteratorInit(&values->root);
        while ((token=JsonbIteratorNext(&it,&item,true))!=WJB_DONE)
            if (token==WJB_KEY)
            {
                char *name=pnstrdup(item.val.string.val,item.val.string.len);
                for (i=0;i<r->nbindings && strcmp(name,r->bindings[i].name);i++);
                if (i==r->nbindings) elog(ERROR,"extra semantic supplied binding");
            }
    }
    for (i=0;i<r->nbindings;i++)
    {
        const char *bad=NULL;
        if (!r->bindings[i].used) elog(ERROR,"invalid unused stored semantic binding");
        if (historical) frame[i]=r->bindings[i].historical;
        else
        {
            JsonbValue *entry=get(values,r->bindings[i].name,false);
            if (!entry) bad="missing_input";
            else if (entry->type==jbvNull) bad="null_input";
            else
            {
                Jsonb *v=object(entry);
                JsonbValue *type,*value;
                keys(v,",type,value,");
                type=get(v,"type",false); value=get(v,"value",false);
                if (!type || !value) bad="missing_value_field";
                else if (value->type==jbvNull) bad="null_input";
                else if (type->type!=jbvString || strcmp(string(type),"numeric")) bad="unsupported_input_type";
                else if (value->type!=jbvString) bad="invalid_decimal_type";
                else if (!decimal_lex(string(value))) bad="invalid_decimal";
                else
                {
                    frame[i]=number(string(value));
                    if (!in_type_range(frame[i],r->bindings[i].oid)) bad="input_out_of_range";
                }
            }
        }
        if (bad && !reason) reason=bad;
    }
    if (reason) { result.known=false; result.reason=reason; result.boolean=false; }
    else result=evaluate(r->root,frame);
    return psprintf("{\"svn_id\":" INT64_FORMAT ",\"rule_id\":\"%s\",\"input_source\":\"%s\",\"result\":\"%s\",\"reason\":\"%s\"}",
        id,r->rule_id,current ? "current_database_snapshot" : mode,!result.known ? "UNKNOWN" : result.boolean ? "TRUE" : "FALSE",
        !result.known ? result.reason : result.boolean ? "predicate_true" : "predicate_false");
}

FrozenSvnSet *
bl_compile_frozen_svns(Jsonb *p, int *compiled_count)
{
    MemoryContext destination=CurrentMemoryContext;
    FrozenSvnSet *set=palloc0(sizeof(*set));
    uint64 row;

    query("SELECT svn_id,definition FROM branchlab_g0.semantic_nodes WHERE graph=$1->>'graph' ORDER BY svn_id",p);
    /* SPI restores its procedure context. Decode every owned pointer in the
     * caller's explicitly selected long-lived context. */
    MemoryContextSwitchTo(destination);
    if (SPI_processed>MAX_RULES)
        elog(ERROR,"too many frozen semantic rules");
    for (row=0;row<SPI_processed;row++)
    {
        int id=pg_strtoint32(cell(row,1));

        if (id!=row+1)
            elog(ERROR,"invalid frozen SVN order");
        set->rules[id-1]=decode_definition(parse(cell(row,2)));
        (*compiled_count)++;
    }
    return set;
}

char *
bl_eval_frozen_svn(const FrozenSvnSet *set, int64 id, Jsonb *p)
{
    if (id<1 || id>MAX_RULES || !set->rules[id-1] || integer(get(p,"svn_id",true))!=id ||
        strcmp(string(get(p,"mode",true)),"supplied"))
        elog(ERROR,"invalid frozen SVN evaluation identity");
    return evaluate_node(p,true,set->rules[id-1]);
}

static char *
context(Jsonb *p)
{
    char *execution,*summary;
    StringInfoData out;
    uint64 i;
    int64 last=-1;
    BlBitmap mask;
    bool first=true;
    keys(p,",graph,");
    execution=bl_pruning_call("get_pruning_context",p);
    summary=one("SELECT jsonb_build_object('stats',stats,'internal_sql_ids',internal_sql_ids,'logical_reads',logical_reads) "
                "FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph'",p);
    if (strlen(execution)+strlen(summary)>MAX_BYTES) elog(ERROR,"semantic context exceeds 1 MiB; no truncation");
    query(
        "WITH paths AS MATERIALIZED (SELECT e.graph,e.id,e.src,e.dst,u.id universe_id,u.size,encode(x.mask,'hex') mask "
        "FROM branchlab_g0.edges e JOIN branchlab_g0.edge_effective_sets x ON x.graph=e.graph AND x.edge_id=e.id "
        "JOIN branchlab_g0.shared_sets u ON u.graph=x.graph AND u.id=x.universe_id AND u.source_sql_id=e.src "
        "WHERE e.graph=$1->>'graph' AND e.type='DATA_FLOW'), "
        "positions AS MATERIALIZED (SELECT e.*,p.table_id,p.row_id,p.column_id,p.position,p.data_node_id "
        "FROM paths e CROSS JOIN LATERAL (SELECT table_id,row_id,column_id,position,data_node_id "
        "FROM branchlab_g0.set_positions p WHERE p.universe_id=e.universe_id AND p.graph=e.graph OFFSET 0) p) "
        "SELECT p.id,p.src,p.dst,p.table_id::bigint,p.row_id,p.column_id,p.position,p.size,p.mask,"
        "d.body->'value_ref',(a->>2)::int,coalesce(d.body->>'producer','null'),"
        "count(*) OVER(PARTITION BY p.id,p.table_id,p.row_id,p.column_id) "
        "FROM positions p CROSS JOIN LATERAL (SELECT body FROM branchlab_g0.nodes d "
        "WHERE d.id=p.data_node_id AND d.graph=p.graph OFFSET 0) d "
        "JOIN branchlab_g0.relations r ON r.graph=p.graph AND r.relid=p.table_id CROSS JOIN LATERAL jsonb_array_elements(r.signature) a "
        "WHERE a->>1=p.column_id ORDER BY p.id,p.position",p);
    initStringInfo(&out); appendStringInfo(&out,"{\"execution\":%s,\"g1_summary\":%s,\"binding_candidates\":[",execution,summary);
    for (i=0;i<SPI_processed;i++)
    {
        int64 edge=pg_strtoint64(cell(i,1));
        Oid oid=(Oid)pg_strtoint64(cell(i,11));
        Jsonb *val;
        JsonbValue v;
        bool numeric;
        char *historical;
        if (last!=edge) { mask=bl_bitmap_decode(pg_strtoint32(cell(i,8)),cell(i,9)); last=edge; }
        if (!bl_bitmap_contains(mask,pg_strtoint32(cell(i,7)))) continue;
        val=parse(cell(i,10)); numeric=JsonbExtractScalar(&val->root,&v) && v.type==jbvNumeric;
        historical=numeric ? psprintf("\"%s\"",number_text(v.val.numeric)) : "null";
        appendStringInfo(&out,"%s{\"source_sql_id\":%s,\"protected_result\":%s,\"table_id\":%s,\"row_id\":%s,"
            "\"column_id\":%s,\"type_oid\":%u,\"historical_numeric\":%s,\"version_ambiguity\":%s,\"self_produced\":%s,\"supported_type\":%s}",
            first ? "" : ",",cell(i,2),cell(i,3),cell(i,4),cell(i,5),
            json(&(JsonbValue){.type=jbvString,.val.string={.len=(int)strlen(cell(i,6)),.val=cell(i,6)}}),
            oid,historical,pg_strtoint64(cell(i,13))>1 ? "true" : "false",strcmp(cell(i,12),"null") ? "true" : "false",supported(oid) ? "true" : "false");
        first=false;
        if (out.len>MAX_BYTES) elog(ERROR,"semantic context exceeds 1 MiB; no truncation");
    }
    appendStringInfoString(&out,"]}");
    if (out.len>MAX_BYTES) elog(ERROR,"semantic context exceeds 1 MiB; no truncation");
    return out.data;
}

bool
bl_semantic_operation(const char *op)
{
    return !strcmp(op,"get_semantic_context") || !strcmp(op,"compile_semantic_plan") || !strcmp(op,"install_semantic_nodes") ||
           !strcmp(op,"get_semantic_nodes") || !strcmp(op,"evaluate_semantic_node");
}

char *
bl_semantic_evaluate_current(Jsonb *p)
{
    if (strcmp(string(get(p,"mode",true)),"supplied")) elog(ERROR,"internal current frame required");
    return evaluate_node(p,true,NULL);
}

char *
bl_semantic_call(const char *op,Jsonb *p)
{
    if (strcmp(one("SELECT to_regclass('branchlab_g0.semantic_plans') IS NOT NULL",p),"t"))
        elog(ERROR,"semantic nodes require extension upgrade to 1.3");
    if (strcmp(one("SELECT sealed FROM branchlab_g0.graphs WHERE id=$1->>'graph'",p),"t")) elog(ERROR,"semantic nodes require sealed G0");
    if (strcmp(one("SELECT EXISTS(SELECT 1 FROM branchlab_g0.core_graphs WHERE graph=$1->>'graph')",p),"t"))
        elog(ERROR,"semantic nodes require frozen G1");
    if (!strcmp(op,"get_semantic_context")) return context(p);
    if (!strcmp(op,"compile_semantic_plan") || !strcmp(op,"install_semantic_nodes")) return compile_plan(p,!strcmp(op,"install_semantic_nodes"));
    if (!strcmp(op,"evaluate_semantic_node")) return evaluate_node(p,false,NULL);
    keys(p,",graph,");
    return nodes(p);
}
