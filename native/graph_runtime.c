/* Call-local G0 projection and raw certification. All source rows arrive
 * from the caller's trusted observation. Four SPI queries load metadata. */
#include "postgres.h"
#include "access/xact.h"
#include "catalog/pg_type_d.h"
#include "executor/spi.h"
#include "miscadmin.h"
#include "portability/instr_time.h"
#include "utils/builtins.h"
#include "utils/fmgrprotos.h"
#include "utils/hsearch.h"
#include "utils/memutils.h"
#include "utils/numeric.h"
#include "utils/json.h"
#include "graph_runtime.h"
#include "repair_internal.h"

#define RUNTIME_BYTES (256 * 1024 * 1024)
#define CERTIFICATE_BYTES (64 * 1024 * 1024)
#define MAX_VIEW_ROWS 10000

typedef struct Row
{
    Jsonb *key;
    Jsonb *value;
    char *key_text;
    char *value_text;
    char *token;
    char *ids;
    bool own;
} Row;

typedef struct Column
{
    char *name;
    Oid type;
    bool not_null;
} Column;

typedef struct RuntimeRelation
{
    Oid oid;
    Jsonb *pk;
    Column *columns;
    int ncolumns;
    Row **external;
    int nexternal;
} RuntimeRelation;

typedef struct Intent
{
    int64 producer;
    char *id;
    RuntimeRelation *relation;
    Row row;
} Intent;

typedef struct Predicate
{
    char *column;
    Numeric limit;
    char op[3];
} Predicate;

typedef struct RuntimeNode RuntimeNode;
typedef struct RuntimeQuery
{
    RuntimeNode *node;
    RuntimeRelation *relation;
    Jsonb *filter;
    Predicate *predicates;
    int npredicates;
    Jsonb *refs;
    Jsonb *result;
    Jsonb *keys;
    bool writing;
    int nreads;
    int offset;
    Row *history;
    int nhistory;
    Row **own;
    int nown;
    char *old_matched;
} RuntimeQuery;

struct RuntimeNode
{
    int64 id;
    char kind;
    Jsonb *body;
    RuntimeQuery *query;
    Jsonb *key;
    JsonbValue *cell;
    char *column;
    char *token;
    bool own;
    Oid oid;
};

typedef struct NodeIndex
{
    int64 id;
    RuntimeNode *node;
} NodeIndex;

typedef struct Key
{
    Oid oid;
    Jsonb *key;
} Key;

typedef struct CurrentEntry
{
    Key key;
    Row *row;
} CurrentEntry;

typedef struct Read
{
    RuntimeNode *data;
    int64 edge;
} Read;

struct GraphRuntime
{
    MemoryContext context;
    FullTransactionId xid;
    char *identity;
    bool consumed;
    bool malformed;
    bool semantic;
    bool strict;
    RuntimeRelation *relations;
    int nrelations;
    RuntimeNode *nodes;
    int nnodes;
    RuntimeQuery *queries;
    int nqueries;
    Intent *intents;
    int nintents;
    Read *reads;
    int nreads;
    int nedges;
    uint64 occurrences;
    HTAB *node_index;
    double load_ms;
    double history_ms;
};

static double
elapsed_ms(instr_time start)
{
    instr_time end;

    INSTR_TIME_SET_CURRENT(end);
    INSTR_TIME_SUBTRACT(end,start);
    return INSTR_TIME_GET_MILLISEC(end);
}

static void
check_memory(GraphRuntime *rt)
{
    CHECK_FOR_INTERRUPTS();
    if (MemoryContextMemAllocated(rt->context,true)>RUNTIME_BYTES)
        elog(ERROR,"native graph runtime exceeds 256 MiB");
}

static void
limit_buffer(StringInfo buffer)
{
    if (buffer->len>CERTIFICATE_BYTES)
        elog(ERROR,"native raw certificate exceeds 64 MiB");
}

static JsonbValue *
field(Jsonb *j,const char *name)
{
    return j && JB_ROOT_IS_OBJECT(j) ? bl_repair_field(j,name) : NULL;
}

static Jsonb *
jsonb(JsonbValue *v)
{
    return v ? JsonbValueToJsonb(v) : NULL;
}

static Jsonb *
object_field(Jsonb *j,const char *name)
{
    return jsonb(field(j,name));
}

static char *
text_field(Jsonb *j,const char *name)
{
    JsonbValue *v = field(j,name);

    return v && v->type==jbvString ? pnstrdup(v->val.string.val,v->val.string.len) : NULL;
}

static const char *
canonical(Jsonb *value)
{
    return value ? JsonbToCString(NULL,&value->root,0) : "null";
}

static bool
exact(Jsonb *value,const char *expected)
{
    return value && !strcmp(canonical(value),expected);
}

static bool
array(Jsonb *j)
{
    return j && JB_ROOT_IS_ARRAY(j) && !JB_ROOT_IS_SCALAR(j);
}

static int
length(Jsonb *j)
{
    return array(j) ? JB_ROOT_COUNT(j) : -1;
}

static Jsonb *
element(Jsonb *j,int i)
{
    return i>=0 && i<length(j) ? jsonb(getIthJsonbValueFromContainer(&j->root,i)) : NULL;
}

static int64
number(JsonbValue *v)
{
    if (!v || v->type!=jbvNumeric)
        elog(ERROR,"invalid native graph identifier");
    return DatumGetInt64(DirectFunctionCall1(numeric_int8,NumericGetDatum(v->val.numeric)));
}

static Oid
oid_field(Jsonb *j,const char *name)
{
    JsonbValue *v = field(j,name);
    int64 n;

    /* PostgreSQL emits OID as a string in scan_locked, and RR emits a number. */
    if (v && v->type==jbvString)
        return DatumGetObjectId(DirectFunctionCall1(oidin,CStringGetDatum(text_field(j,name))));
    n = number(v);
    if (n<=0 || n>PG_UINT32_MAX)
        elog(ERROR,"invalid relation identifier");
    return (Oid)n;
}

static int
key_compare(Jsonb *a,Jsonb *b)
{
    return compareJsonbContainers(&a->root,&b->root);
}

static int
row_pointer_compare(const void *a,const void *b)
{
    const Row *left = *(Row *const *)a;
    const Row *right = *(Row *const *)b;
    int cmp = key_compare(left->key,right->key);

    return cmp ? cmp : (int)left->own-(int)right->own;
}

static int
read_compare(const void *a,const void *b)
{
    const RuntimeNode *left = ((const Read *)a)->data;
    const RuntimeNode *right = ((const Read *)b)->data;
    int cmp = key_compare(left->key,right->key);

    return cmp ? cmp : left->id<right->id ? -1 : left->id>right->id;
}

static uint32
current_hash(const void *key,Size width)
{
    const Key *entry = key;
    uint32 hash = DatumGetUInt32(DirectFunctionCall1(jsonb_hash,JsonbPGetDatum(entry->key)));

    return hash ^ entry->oid;
}

static int
current_equal(const void *a,const void *b,Size width)
{
    const Key *left = a;
    const Key *right = b;

    return left->oid!=right->oid || key_compare(left->key,right->key)!=0;
}

static RuntimeRelation *
find_relation(GraphRuntime *rt,Oid oid)
{
    int lo=0, hi=rt->nrelations;

    while (lo<hi)
    {
        int mid=(lo+hi)/2;

        if (rt->relations[mid].oid<oid)
            lo=mid+1;
        else
            hi=mid;
    }
    return lo<rt->nrelations && rt->relations[lo].oid==oid ? &rt->relations[lo] : NULL;
}

static RuntimeNode *
find_node(GraphRuntime *rt,int64 id)
{
    NodeIndex *entry = hash_search(rt->node_index,&id,HASH_FIND,NULL);

    return entry ? entry->node : NULL;
}

static Datum
attribute(int row,int column)
{
    bool is_null;
    Datum value=SPI_getbinval(SPI_tuptable->vals[row],SPI_tuptable->tupdesc,column,&is_null);

    if (is_null)
        elog(ERROR,"missing native graph metadata");
    return value;
}

static void
object_start(JsonbParseState **state)
{
    pushJsonbValue(state,WJB_BEGIN_OBJECT,NULL);
}

static void
add_cell(JsonbParseState **state,const char *name,JsonbValue *value)
{
    JsonbValue key={.type=jbvString,.val.string={.val=(char *)name,.len=strlen(name)}};

    pushJsonbValue(state,WJB_KEY,&key);
    pushJsonbValue(state,WJB_VALUE,value);
}

static bool
supported_cell(const Column *column,JsonbValue *cell)
{
    if (column->type!=INT2OID && column->type!=INT4OID && column->type!=INT8OID &&
        column->type!=NUMERICOID && column->type!=BOOLOID && column->type!=TEXTOID &&
        column->type!=VARCHAROID)
        return false;
    if (!cell)
        return false;
    if (cell->type==jbvNull)
        return !column->not_null;
    if (column->type==BOOLOID)
        return cell->type==jbvBool;
    if (column->type==TEXTOID || column->type==VARCHAROID)
        return cell->type==jbvString;
    return cell->type==jbvNumeric;
}

static bool
row_valid(RuntimeRelation *relation,Jsonb *key,Jsonb *value)
{
    JsonbParseState *state=NULL;
    int i;

    if (!key || !JB_ROOT_IS_OBJECT(key) || !value || !JB_ROOT_IS_OBJECT(value) ||
        JB_ROOT_COUNT(value)!=relation->ncolumns || JB_ROOT_COUNT(key)!=length(relation->pk))
        return false;
    for (i=0;i<relation->ncolumns;i++)
        if (!supported_cell(&relation->columns[i],field(value,relation->columns[i].name)))
            return false;
    object_start(&state);
    for (i=0;i<length(relation->pk);i++)
    {
        JsonbValue *part=getIthJsonbValueFromContainer(&relation->pk->root,i);
        char *name;
        JsonbValue *cell;

        if (part->type!=jbvString)
            return false;
        name=pnstrdup(part->val.string.val,part->val.string.len);
        cell=field(value,name);
        if (!cell || cell->type==jbvNull)
            return false;
        add_cell(&state,name,cell);
    }
    return key_compare(key,jsonb(pushJsonbValue(&state,WJB_END_OBJECT,NULL)))==0;
}

static bool
physical_token(const char *token)
{
    const unsigned char *p=(const unsigned char *)token;
    const char *separator="::(,)";
    int i;

    if (!p)
        return false;
    /* filenode:xmin:(block,offset) */
    for (i=0;i<4;i++)
    {
        if (i==2 && *p++!='(')
            return false;
        if (*p<'0' || *p>'9')
            return false;
        while (*p>='0' && *p<='9')
            p++;
        if (*p++!=separator[i+(i>=2)])
            return false;
    }
    return *p=='\0';
}

static void
append_item(StringInfo out,const char *value)
{
    if (out->len>1)
        appendStringInfoString(out,", ");
    appendStringInfoString(out,value);
    limit_buffer(out);
}

static bool
match(RuntimeQuery *query,Row *row)
{
    int i;

    if (query->writing)
        return false;
    if (query->filter &&
        !DatumGetBool(DirectFunctionCall2(jsonb_contains,JsonbPGetDatum(row->value),JsonbPGetDatum(query->filter))))
        return false;
    for (i=0;i<query->npredicates;i++)
    {
        Predicate *pred=&query->predicates[i];
        JsonbValue *value=field(row->value,pred->column);
        int cmp;

        if (!value || value->type!=jbvNumeric)
            return false;
        cmp=DatumGetInt32(DirectFunctionCall2(numeric_cmp,NumericGetDatum(value->val.numeric),NumericGetDatum(pred->limit)));
        if (!(strcmp(pred->op,"eq")==0 ? cmp==0 :
              strcmp(pred->op,"le")==0 ? cmp<=0 :
              strcmp(pred->op,"lt")==0 ? cmp<0 :
              strcmp(pred->op,"ge")==0 ? cmp>=0 : cmp>0))
            return false;
    }
    return true;
}

static void
prepare_query(GraphRuntime *rt,RuntimeQuery *query)
{
    Jsonb *body=query->node->body;
    Jsonb *deps=object_field(body,"logical_dependencies");
    Jsonb *dep=element(deps,0);
    Jsonb *params=object_field(body,"parameters");
    Jsonb *predicates;
    Jsonb *filter;
    char *kind=text_field(dep,"kind");
    int i;

    query->writing=field(body,"intent_id")!=NULL;
    if (!kind || strcmp(kind,"visible_relation_range") || !field(dep,"table_id"))
        elog(ERROR,"invalid SQL dependency for native history");
    query->relation=find_relation(rt,oid_field(dep,"table_id"));
    if (!query->relation)
        elog(ERROR,"native history relation is unregistered");
    query->filter=object_field(dep,"filter");
    predicates=object_field(dep,"predicates");
    filter=object_field(params,"filter");
    if (!query->filter || !JB_ROOT_IS_OBJECT(query->filter) || !array(predicates) ||
        strcmp(canonical(query->filter),filter ? canonical(filter) : "{}") ||
        !exact(predicates,field(params,"predicates") ? canonical(object_field(params,"predicates")) : "[]") ||
        !text_field(body,"snapshot") || length(deps)!=(query->writing ? 2 : 1))
        rt->malformed=true;
    if (!query->filter || !array(predicates))
        elog(ERROR,"missing native predicate metadata");
    if (query->writing)
    {
        Jsonb *constraint=element(deps,1);
        char *type=text_field(constraint,"kind");

        if (!type || strcmp(type,"insert_constraint_existence") || !field(constraint,"table_id") ||
            oid_field(constraint,"table_id")!=query->relation->oid)
            rt->malformed=true;
    }
    query->npredicates=length(predicates);
    query->predicates=palloc0(sizeof(Predicate)*Max(query->npredicates,1));
    for (i=0;i<query->npredicates;i++)
    {
        Jsonb *item=element(predicates,i);
        Predicate *pred=&query->predicates[i];
        JsonbValue *value=field(item,"value");
        char *op=text_field(item,"op");

        pred->column=text_field(item,"column");
        if (!pred->column || !value || value->type!=jbvNumeric || !op ||
            (strcmp(op,"eq") && strcmp(op,"le") && strcmp(op,"lt") && strcmp(op,"ge") && strcmp(op,"gt")))
            elog(ERROR,"invalid native numeric predicate");
        strcpy(pred->op,op);
        pred->limit=value->val.numeric;
    }
    query->refs=object_field(body,"visible_intent_refs");
    query->result=object_field(body,"result_ref");
    query->keys=object_field(body,"pre_read_keys");
}

static void
build_history(GraphRuntime *rt,RuntimeQuery *query)
{
    Read *reads=rt->reads+query->offset;
    int start=0, i;
    StringInfoData keys, matched, results, refs, ids;
    Jsonb *deps=object_field(query->node->body,"read_dependencies");

    initStringInfo(&ids);
    appendStringInfoChar(&ids,'[');
    for (i=0;i<query->nreads;i++)
        append_item(&ids,psprintf(INT64_FORMAT,reads[i].data->id));
    appendStringInfoChar(&ids,']');
    if (!exact(object_field(deps,"data_nodes"),ids.data) ||
        !exact(object_field(deps,"logical_reads"),psprintf("[" INT64_FORMAT "]",query->node->id)))
        rt->malformed=true;
    pfree(ids.data);
    qsort(reads,query->nreads,sizeof(Read),read_compare);
    query->history=palloc0(sizeof(Row)*Max(query->nreads,1));
    query->own=palloc(sizeof(Row *)*Max(rt->nintents,1));
    initStringInfo(&refs);
    appendStringInfoChar(&refs,'[');
    for (i=0;i<rt->nintents && rt->intents[i].producer<query->node->id;i++)
        if (rt->intents[i].relation==query->relation)
        {
            query->own[query->nown++]=&rt->intents[i].row;
            if (refs.len>1)
                appendStringInfoString(&refs,", ");
            escape_json(&refs,rt->intents[i].id);
        }
    appendStringInfoChar(&refs,']');
    if (!exact(query->refs,refs.data))
        rt->malformed=true;
    pfree(refs.data);
    qsort(query->own,query->nown,sizeof(Row *),row_pointer_compare);
    initStringInfo(&keys);
    initStringInfo(&matched);
    initStringInfo(&results);
    appendStringInfoChar(&keys,'[');
    appendStringInfoChar(&matched,'[');
    appendStringInfoChar(&results,'[');
    while (start<query->nreads)
    {
        RuntimeNode *first=reads[start].data;
        JsonbParseState *object=NULL;
        Row *row=&query->history[query->nhistory++];
        int end=start;

        object_start(&object);
        initStringInfo(&ids);
        appendStringInfoChar(&ids,'[');
        do
        {
            RuntimeNode *cell=reads[end].data;

            if (cell->oid!=query->relation->oid || cell->own!=first->own ||
                strcmp(cell->token,first->token))
                rt->malformed=true;
            add_cell(&object,cell->column,cell->cell);
            append_item(&ids,psprintf(INT64_FORMAT,cell->id));
            end++;
        } while (end<query->nreads && !key_compare(first->key,reads[end].data->key));
        appendStringInfoChar(&ids,']');
        row->key=first->key;
        row->key_text=(char *)canonical(first->key);
        row->value=jsonb(pushJsonbValue(&object,WJB_END_OBJECT,NULL));
        row->value_text=(char *)canonical(row->value);
        row->own=first->own;
        row->token=first->token;
        row->ids=ids.data;
        if (end-start!=query->relation->ncolumns || !row_valid(query->relation,row->key,row->value) ||
            (!row->own && !physical_token(row->token)))
            rt->malformed=true;
        append_item(&keys,row->key_text);
        if (match(query,row))
        {
            append_item(&matched,row->key_text);
            append_item(&results,row->value_text);
        }
        start=end;
        if ((query->nhistory & 255)==0)
            check_memory(rt);
    }
    appendStringInfoChar(&keys,']');
    appendStringInfoChar(&matched,']');
    appendStringInfoChar(&results,']');
    if (!exact(query->keys,keys.data) || (!query->writing && !exact(query->result,results.data)))
        rt->malformed=true;
    query->old_matched=matched.data;
    pfree(keys.data);
    pfree(results.data);
}

static char *
identity(Jsonb *p)
{
    return psprintf("%s/%s/%s/%s",canonical(object_field(p,"transaction_id")),canonical(object_field(p,"graph")),
                    canonical(object_field(p,"generation")),canonical(object_field(p,"mode")));
}

GraphRuntime *
bl_graph_runtime_load(Jsonb *p)
{
    MemoryContext parent=CurrentMemoryContext;
    MemoryContext owned=AllocSetContextCreate(parent,"BranchLab graph runtime",ALLOCSET_DEFAULT_SIZES);
    GraphRuntime *rt=MemoryContextAllocZero(owned,sizeof(*rt));
    HASHCTL control={.keysize=sizeof(int64),.entrysize=sizeof(NodeIndex),.hcxt=owned};
    instr_time start;
    int i, q=0;
    char *mode;

    rt->context=owned;
    rt->xid=GetTopFullTransactionId();
    INSTR_TIME_SET_CURRENT(start);
    bl_repair_query("SELECT relid,to_jsonb(pk),signature FROM branchlab_g0.relations "
                    "WHERE graph=$1->>'graph' ORDER BY relid",p);
    MemoryContextSwitchTo(owned);
    rt->identity=identity(p);
    mode=text_field(p,"mode");
    rt->semantic=mode && strcmp(mode,"semantic_commit")==0;
    rt->strict=mode && strcmp(mode,"strict_version")==0;
    if (SPI_processed>128)
        elog(ERROR,"native graph exceeds 128 relations");
    rt->nrelations=SPI_processed;
    rt->relations=palloc0(sizeof(RuntimeRelation)*Max(rt->nrelations,1));
    for (i=0;i<rt->nrelations;i++)
    {
        RuntimeRelation *relation=&rt->relations[i];
        Jsonb *signature=DatumGetJsonbPCopy(attribute(i,3));
        int j;

        relation->oid=DatumGetObjectId(attribute(i,1));
        relation->pk=DatumGetJsonbPCopy(attribute(i,2));
        relation->ncolumns=length(signature);
        if (relation->ncolumns<1 || relation->ncolumns>1600)
            elog(ERROR,"invalid native graph signature");
        relation->columns=palloc0(sizeof(Column)*relation->ncolumns);
        for (j=0;j<relation->ncolumns;j++)
        {
            Jsonb *entry=element(signature,j);
            JsonbValue *name, *type, *required;

            if (length(entry)<5)
                elog(ERROR,"invalid native graph column signature");
            name=getIthJsonbValueFromContainer(&entry->root,1);
            type=getIthJsonbValueFromContainer(&entry->root,2);
            required=getIthJsonbValueFromContainer(&entry->root,4);
            if (!name || name->type!=jbvString || !required || required->type!=jbvBool)
                elog(ERROR,"invalid native graph column signature");
            relation->columns[j].name=pnstrdup(name->val.string.val,name->val.string.len);
            relation->columns[j].type=type && type->type==jbvString
                ? DatumGetObjectId(DirectFunctionCall1(oidin,CStringGetDatum(pnstrdup(type->val.string.val,type->val.string.len))))
                : (Oid)number(type);
            relation->columns[j].not_null=required->val.boolean;
        }
    }
    MemoryContextSwitchTo(parent);
    bl_repair_query("SELECT id,kind,body FROM branchlab_g0.nodes WHERE graph=$1->>'graph' ORDER BY id",p);
    MemoryContextSwitchTo(owned);
    if (SPI_processed>200000)
        elog(ERROR,"native graph exceeds 200000 nodes");
    rt->nnodes=SPI_processed;
    rt->nodes=palloc0(sizeof(RuntimeNode)*Max(rt->nnodes,1));
    rt->node_index=hash_create("BranchLab node index",Max(rt->nnodes,16),&control,HASH_ELEM|HASH_BLOBS|HASH_CONTEXT);
    for (i=0;i<rt->nnodes;i++)
    {
        RuntimeNode *node=&rt->nodes[i];
        bool found;
        NodeIndex *entry;
        char *kind=TextDatumGetCString(attribute(i,2));

        node->id=DatumGetInt64(attribute(i,1));
        node->kind=kind[0];
        if (node->kind!='S' && node->kind!='D' && node->kind!='L')
            elog(ERROR,"unsupported node kind");
        node->body=DatumGetJsonbPCopy(attribute(i,3));
        entry=hash_search(rt->node_index,&node->id,HASH_ENTER,&found);
        if (found)
            elog(ERROR,"duplicate native graph node");
        entry->node=node;
        if (node->kind=='S')
            rt->nqueries++;
        if (node->kind=='D')
        {
            JsonbValue *producer=field(node->body,"producer");

            node->key=object_field(node->body,"row_id");
            node->cell=field(node->body,"value_ref");
            node->column=text_field(node->body,"column_id");
            node->token=text_field(node->body,"version_ref");
            node->own=producer && producer->type!=jbvNull;
            node->oid=oid_field(node->body,"table_id");
        }
        if ((i & 255)==0)
            check_memory(rt);
    }
    rt->queries=palloc0(sizeof(RuntimeQuery)*Max(rt->nqueries,1));
    for (i=0;i<rt->nnodes;i++)
        if (rt->nodes[i].kind=='S')
        {
            RuntimeQuery *query=&rt->queries[q++];

            rt->nodes[i].query=query;
            query->node=&rt->nodes[i];
            prepare_query(rt,query);
        }
    MemoryContextSwitchTo(parent);
    bl_repair_query("SELECT id,src,dst,type FROM branchlab_g0.edges WHERE graph=$1->>'graph' ORDER BY dst,src,id",p);
    MemoryContextSwitchTo(owned);
    if (SPI_processed>1000000)
        elog(ERROR,"native graph exceeds 1000000 edges");
    rt->nedges=SPI_processed;
    rt->reads=palloc0(sizeof(Read)*Max(rt->nedges,1));
    for (i=0;i<rt->nedges;i++)
    {
        char *type=TextDatumGetCString(attribute(i,4));
        RuntimeNode *src=find_node(rt,DatumGetInt64(attribute(i,2)));
        RuntimeNode *dst=find_node(rt,DatumGetInt64(attribute(i,3)));

        if (!src || !dst)
            elog(ERROR,"native graph edge endpoint is missing");
        if (!strcmp(type,"READ"))
        {
            RuntimeQuery *query=dst->query;

            if (!query || src->kind!='D' || !src->key || !JB_ROOT_IS_OBJECT(src->key) ||
                !src->cell || !src->column || !src->token)
                elog(ERROR,"invalid native READ edge");
            if (!query->nreads)
                query->offset=rt->nreads;
            rt->reads[rt->nreads++]=(Read){src,DatumGetInt64(attribute(i,1))};
            query->nreads++;
        }
        if ((i & 255)==0)
            check_memory(rt);
    }
    MemoryContextSwitchTo(parent);
    bl_repair_query("SELECT producer_sql_id,intent_id::text,relid,row_id,row_value,intent_version_ref "
                    "FROM branchlab_g0.private_write_set WHERE graph=$1->>'graph' ORDER BY producer_sql_id",p);
    MemoryContextSwitchTo(owned);
    if (SPI_processed>(uint64)rt->nqueries)
        elog(ERROR,"native graph has excess write intents");
    rt->nintents=SPI_processed;
    rt->intents=palloc0(sizeof(Intent)*Max(rt->nintents,1));
    for (i=0;i<rt->nintents;i++)
    {
        Intent *intent=&rt->intents[i];
        Row *row=&intent->row;

        intent->producer=DatumGetInt64(attribute(i,1));
        intent->id=TextDatumGetCString(attribute(i,2));
        intent->relation=find_relation(rt,DatumGetObjectId(attribute(i,3)));
        row->key=DatumGetJsonbPCopy(attribute(i,4));
        row->value=DatumGetJsonbPCopy(attribute(i,5));
        row->key_text=(char *)canonical(row->key);
        row->value_text=(char *)canonical(row->value);
        row->token=TextDatumGetCString(attribute(i,6));
        row->own=true;
        if (!intent->relation || !row_valid(intent->relation,row->key,row->value))
            elog(ERROR,"invalid native write intent");
    }
    rt->load_ms=elapsed_ms(start);
    INSTR_TIME_SET_CURRENT(start);
    for (i=0;i<rt->nqueries;i++)
    {
        build_history(rt,&rt->queries[i]);
        check_memory(rt);
    }
    rt->history_ms=elapsed_ms(start);
    MemoryContextSwitchTo(parent);
    return rt;
}

static HTAB *
load_current(GraphRuntime *rt,Jsonb *frame)
{
    HASHCTL control={.keysize=sizeof(Key),.entrysize=sizeof(CurrentEntry),.hcxt=rt->context,
                     .hash=current_hash,.match=current_equal};
    HTAB *index;
    Row *rows;
    RuntimeRelation **owners;
    int count=length(frame),i;

    if (count<0 || count>128*MAX_VIEW_ROWS)
        elog(ERROR,"native current frame exceeds row limit");
    index=hash_create("BranchLab current key index",Max(count,16),&control,
                      HASH_ELEM|HASH_FUNCTION|HASH_COMPARE|HASH_CONTEXT);
    rows=palloc0(sizeof(Row)*Max(count,1));
    owners=palloc(sizeof(RuntimeRelation *)*Max(count,1));
    for (i=0;i<count;i++)
    {
        Jsonb *entry=element(frame,i);
        RuntimeRelation *relation=find_relation(rt,oid_field(entry,"table_id"));
        Row *row=&rows[i];
        CurrentEntry *slot;
        Key key;
        bool found;

        if (!relation || ++relation->nexternal>MAX_VIEW_ROWS)
            elog(ERROR,"invalid or oversized native current relation frame");
        row->key=object_field(entry,"row_id");
        row->value=object_field(entry,"value");
        row->token=text_field(entry,"version_ref");
        if (!row->key || !row->value || !row->token)
            elog(ERROR,"incomplete native current row");
        row->key_text=(char *)canonical(row->key);
        row->value_text=(char *)canonical(row->value);
        if (!row_valid(relation,row->key,row->value) || !physical_token(row->token))
            rt->malformed=true;
        owners[i]=relation;
        key=(Key){relation->oid,row->key};
        slot=hash_search(index,&key,HASH_ENTER,&found);
        if (found)
            elog(ERROR,"duplicate native current row key");
        slot->row=row;
        if ((i & 255)==0)
            check_memory(rt);
    }
    for (i=0;i<rt->nrelations;i++)
    {
        RuntimeRelation *relation=&rt->relations[i];

        relation->external=palloc(sizeof(Row *)*Max(relation->nexternal,1));
        relation->nexternal=0;
    }
    for (i=0;i<count;i++)
        owners[i]->external[owners[i]->nexternal++]=&rows[i];
    for (i=0;i<rt->nrelations;i++)
        qsort(rt->relations[i].external,rt->relations[i].nexternal,sizeof(Row *),row_pointer_compare);
    return index;
}

static const char *
boolean(bool value)
{
    return value ? "true" : "false";
}

static void
quoted_or_null(StringInfo out,const char *value)
{
    if (value)
        escape_json(out,value);
    else
        appendStringInfoString(out,"null");
}

static void
certify_query(GraphRuntime *rt,RuntimeQuery *query,StringInfo per_sql,StringInfo pairs,
              StringInfo versions,bool *changed,bool collect_versions)
{
    RuntimeRelation *relation=query->relation;
    int h=0, e=0, w=0;
    int current_rows=relation->nexternal+query->nown;
    StringInfoData keys, results, matched;
    bool keys_equal, results_equal;
    Row *current=NULL;

    rt->occurrences+=current_rows;
    if (current_rows>MAX_VIEW_ROWS)
        rt->malformed=true;
    initStringInfo(&keys);
    initStringInfo(&results);
    initStringInfo(&matched);
    appendStringInfoChar(&keys,'[');
    appendStringInfoChar(&results,'[');
    appendStringInfoChar(&matched,'[');
    while (h<query->nhistory || current || e<relation->nexternal || w<query->nown)
    {
        Row *old=h<query->nhistory ? &query->history[h] : NULL;
        Row *left;
        Row *right;
        int order;
        bool equal, version_equal;

        if (!current && (e<relation->nexternal || w<query->nown))
        {
            if (w==query->nown || (e<relation->nexternal &&
                key_compare(relation->external[e]->key,query->own[w]->key)<=0))
                current=relation->external[e++];
            else
                current=query->own[w++];
            append_item(&keys,current->key_text);
            if (match(query,current))
            {
                append_item(&results,current->value_text);
                append_item(&matched,current->key_text);
            }
        }
        order=!old ? 1 : !current ? -1 : key_compare(old->key,current->key);
        if (!order)
            order=(int)old->own-(int)current->own;
        left=order<=0 ? old : NULL;
        right=order>=0 ? current : NULL;
        if (left)
            h++;
        if (right)
            current=NULL;
        equal=left && right && !strcmp(left->value_text,right->value_text);
        version_equal=left && right && !strcmp(left->token,right->token);
        if ((left ? left : right)->own)
        {
            if (!equal || !version_equal)
                rt->malformed=true;
            continue;
        }
        if ((pairs->len & 255)==0)
            check_memory(rt);
        if (!equal && version_equal)
            rt->malformed=true;
        if (!equal || (rt->strict && !version_equal))
            *changed=true;
        if (pairs->len>1)
            appendStringInfoChar(pairs,',');
        appendStringInfo(pairs,"{\"sql_id\":" INT64_FORMAT ",\"row_id\":%s,\"own\":false,\"old_token\":",
                         query->node->id,(left ? left : right)->key_text);
        quoted_or_null(pairs,left ? left->token : NULL);
        appendStringInfoString(pairs,",\"new_token\":");
        quoted_or_null(pairs,right ? right->token : NULL);
        appendStringInfo(pairs,",\"data_ids\":%s,\"old_value\":%s,\"new_value\":%s,\"equal_value\":%s}",
                         left ? left->ids:"null",left ? left->value_text:"null",
                         right ? right->value_text:"null",boolean(equal));
        limit_buffer(pairs);
        if (collect_versions && equal && !version_equal)
        {
            if (versions->len>1)
                appendStringInfoChar(versions,',');
            appendStringInfo(versions,"{\"sql_id\":" INT64_FORMAT ",\"row_id\":%s,\"old_token\":",
                             query->node->id,left->key_text);
            escape_json(versions,left->token);
            appendStringInfoString(versions,",\"new_token\":");
            escape_json(versions,right->token);
            appendStringInfo(versions,",\"data_ids\":%s,\"reason\":\"exact_full_frame\"}",left->ids);
            limit_buffer(versions);
        }
    }
    appendStringInfoChar(&keys,']');
    appendStringInfoChar(&results,']');
    appendStringInfoChar(&matched,']');
    keys_equal=exact(query->keys,keys.data);
    results_equal=query->writing || exact(query->result,results.data);
    *changed |= !keys_equal || !results_equal;
    if (per_sql->len>1)
        appendStringInfoChar(per_sql,',');
    appendStringInfo(per_sql,"{\"sql_id\":" INT64_FORMAT ",\"table_id\":%u,\"own_prefix\":%s,"
                     "\"full_key_set_equal\":%s,\"query_result_equal\":%s,\"current_rows\":%d",
                     query->node->id,relation->oid,canonical(query->refs),boolean(keys_equal),
                     boolean(results_equal),current_rows);
    if (rt->semantic)
        appendStringInfo(per_sql,",\"matched_keys\":%s,\"historical_matched_keys\":%s,\"matched_keys_equal\":%s",
                         query->writing ? "null":matched.data,query->writing ? "null":query->old_matched,
                         boolean(query->writing || !strcmp(matched.data,query->old_matched)));
    appendStringInfoChar(per_sql,'}');
    limit_buffer(per_sql);
    pfree(keys.data);
    pfree(results.data);
    pfree(matched.data);
}

Jsonb *
bl_graph_runtime_certify(GraphRuntime *rt,Jsonb *p,Jsonb *frame,char **metrics)
{
    MemoryContext parent=CurrentMemoryContext;
    HTAB *index;
    StringInfoData per_sql,pairs,writes,versions,out;
    bool changed=false,collision=false;
    int i;
    Jsonb *result;
    instr_time stage;
    double index_ms, match_ms, output_ms;

    if (!rt || rt->consumed || !FullTransactionIdEquals(rt->xid,GetTopFullTransactionId()) ||
        strcmp(rt->identity,identity(p)))
        elog(ERROR,"native graph runtime identity mismatch");
    rt->consumed=true;
    MemoryContextSwitchTo(rt->context);
    INSTR_TIME_SET_CURRENT(stage);
    index=load_current(rt,frame);
    index_ms=elapsed_ms(stage);
    INSTR_TIME_SET_CURRENT(stage);
    initStringInfo(&per_sql);
    initStringInfo(&pairs);
    initStringInfo(&writes);
    initStringInfo(&versions);
    appendStringInfoChar(&per_sql,'[');
    appendStringInfoChar(&pairs,'[');
    appendStringInfoChar(&writes,'[');
    appendStringInfoChar(&versions,'[');
    for (i=0;i<rt->nintents;i++)
    {
        Intent *intent=&rt->intents[i];
        Key key={intent->relation->oid,intent->row.key};
        CurrentEntry *observed=hash_search(index,&key,HASH_FIND,NULL);

        collision |= observed!=NULL;
        appendStringInfo(&writes,"%s{\"intent_id\":",i?",":"");
        escape_json(&writes,intent->id);
        appendStringInfo(&writes,",\"producer_sql_id\":" INT64_FORMAT ",\"relid\":\"%u\",\"row_id\":%s,\"version_ref\":",
                         intent->producer,intent->relation->oid,intent->row.key_text);
        quoted_or_null(&writes,observed ? observed->row->token:NULL);
        appendStringInfoChar(&writes,'}');
        limit_buffer(&writes);
    }
    for (i=0;i<rt->nqueries;i++)
    {
        certify_query(rt,&rt->queries[i],&per_sql,&pairs,&versions,&changed,
                      !rt->strict && !rt->semantic);
        check_memory(rt);
    }
    appendStringInfoChar(&per_sql,']');
    appendStringInfoChar(&pairs,']');
    appendStringInfoChar(&writes,']');
    appendStringInfoChar(&versions,']');
    match_ms=elapsed_ms(stage);
    INSTR_TIME_SET_CURRENT(stage);
    initStringInfo(&out);
    appendStringInfo(&out,"{\"status\":\"%s\",\"graph\":%s,\"mode\":%s,\"generation\":%s,"
                     "\"snapshot\":%s,\"locks\":%s,\"raw_cell_count\":%d,\"per_sql\":%s,\"write_checks\":%s,"
                     "\"external_row_evidence\":%s,\"version_repair_entries\":%s,"
                     "\"certified_under_locks\":%s,\"authoritative_for_commit\":false}",
                     collision?"WRITE_BLOCKED":rt->malformed?"UNVERIFIABLE":changed?"REFRESH_REQUIRED":"CERTIFIED",
                     canonical(object_field(p,"graph")),canonical(object_field(p,"mode")),
                     canonical(object_field(p,"generation")),canonical(object_field(p,"snapshot")),
                     canonical(object_field(p,"locks")),rt->nreads,per_sql.data,writes.data,pairs.data,
                     collision || rt->malformed || changed ? "[]":versions.data,
                     boolean(!collision && !rt->malformed && !changed && field(p,"locks")!=NULL));
    limit_buffer(&out);
    check_memory(rt);
    MemoryContextSwitchTo(parent);
    result=bl_repair_parse(out.data);
    output_ms=elapsed_ms(stage);
    if (metrics)
        *metrics=psprintf("{\"loader_spi_calls\":4,\"nodes\":%d,\"edges\":%d,\"relations\":%d,\"intents\":%d,"
                          "\"raw_cells\":%d,\"current_occurrences\":" UINT64_FORMAT ",\"frame_rows\":%d,"
                          "\"runtime_allocated_bytes\":%zu,\"certificate_bytes\":%d,\"load_ms\":%.6f,"
                          "\"history_ms\":%.6f,\"current_index_ms\":%.6f,\"match_ms\":%.6f,\"assembly_ms\":%.6f}",
                          rt->nnodes,rt->nedges,rt->nrelations,rt->nintents,rt->nreads,rt->occurrences,length(frame),
                          MemoryContextMemAllocated(rt->context,true),out.len,rt->load_ms,rt->history_ms,index_ms,match_ms,output_ms);
    MemoryContextDelete(rt->context);
    return result;
}
