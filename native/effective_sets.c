/* Immutable per-SQL universes and independently prunable edge bitmaps.
 * SPI only locates batches of positions; bitmap algorithms execute in C.
 */
#include "postgres.h"
#include "executor/spi.h"
#include "lib/stringinfo.h"
#include "utils/builtins.h"
#include "utils/jsonb.h"
#include "utils/numeric.h"
#include "catalog/pg_type_d.h"
#include "effective_sets.h"
#include "core_graph.h"

#define MAX_UNIVERSE_SIZE 1000000

typedef struct Universe
{
    int64 id;
    int size;
    char *logical;
} Universe;

typedef struct Mask
{
    Universe u;
    unsigned char *bits;
} Mask;

static void
query(const char *sql, Jsonb *p)
{
    Oid type = JSONBOID;
    Datum value = JsonbPGetDatum(p);
    if (SPI_execute_with_args(sql,1,&type,&value,NULL,false,0)<0)
        elog(ERROR,"effective set SPI failure");
}

static char *
value_at(uint64 row, int col)
{
    char *s=SPI_getvalue(SPI_tuptable->vals[row],SPI_tuptable->tupdesc,col);
    if (!s)
        elog(ERROR,"invalid NULL in effective set metadata");
    return pstrdup(s);
}

static char *
one(const char *sql, Jsonb *p)
{
    query(sql,p);
    if (SPI_processed!=1)
        elog(ERROR,"effective set record missing or belongs to another graph");
    return value_at(0,1);
}

static Jsonb *
parse(const char *s)
{
    return DatumGetJsonbP(DirectFunctionCall1(jsonb_in,CStringGetDatum(s)));
}

static JsonbValue *
get(Jsonb *p, const char *name, bool required)
{
    JsonbValue k;
    JsonbValue *v;
    k.type=jbvString;
    k.val.string.val=(char *)name;
    k.val.string.len=strlen(name);
    v=findJsonbValueFromContainer(&p->root,JB_FOBJECT,&k);
    if (!v && required)
        elog(ERROR,"missing effective set field: %s",name);
    return v;
}

static int64
integer(JsonbValue *v)
{
    char *s;
    if (!v || v->type!=jbvNumeric)
        elog(ERROR,"expected an integer JSON number");
    s=DatumGetCString(DirectFunctionCall1(numeric_out,NumericGetDatum(v->val.numeric)));
    return pg_strtoint64(s); /* Reject fractions, overflow, strings and NULL. */
}

static char *
string(JsonbValue *v)
{
    if (!v || v->type!=jbvString)
        elog(ERROR,"expected a JSON string");
    return pnstrdup(v->val.string.val,v->val.string.len);
}

static Jsonb *
object(JsonbValue *v)
{
    Jsonb *j;
    if (!v)
        elog(ERROR,"missing JSON object");
    j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_OBJECT(j))
        elog(ERROR,"expected a JSON object");
    return j;
}

static void
only_keys(Jsonb *j,const char *allowed)
{
    JsonbIterator *it=JsonbIteratorInit(&j->root);
    JsonbValue v;
    JsonbIteratorToken token;
    while ((token=JsonbIteratorNext(&it,&v,true))!=WJB_DONE)
        if (token==WJB_KEY && (memchr(v.val.string.val,',',v.val.string.len) ||
            !strstr(allowed,psprintf(",%.*s,",v.val.string.len,v.val.string.val))))
            elog(ERROR,"unknown field in structured selector/mask");
}

static int
compare_ids(const void *a,const void *b)
{
    int64 x=*((const int64 *)a), y=*((const int64 *)b);
    return (x>y)-(x<y);
}

/* Canonical numeric ID arrays: never JSON-text ordering or global-ID offsets. */
static int64 *
ids(JsonbValue *v, int *count)
{
    Jsonb *j;
    JsonbIterator *it;
    JsonbValue item;
    JsonbIteratorToken token;
    int64 *a;
    int n=0,i,out=0;
    if (!v)
        elog(ERROR,"missing ID array");
    j=JsonbValueToJsonb(v);
    if (!JB_ROOT_IS_ARRAY(j) || JB_ROOT_IS_SCALAR(j) || JB_ROOT_COUNT(j)>MAX_UNIVERSE_SIZE)
        elog(ERROR,"expected a bounded ID array");
    a=palloc(sizeof(int64)*Max(JB_ROOT_COUNT(j),1));
    it=JsonbIteratorInit(&j->root);
    while ((token=JsonbIteratorNext(&it,&item,true))!=WJB_DONE)
        if (token==WJB_ELEM)
            a[n++]=integer(&item);
    qsort(a,n,sizeof(int64),compare_ids);
    for (i=0;i<n;i++)
        if (!i || a[i]!=a[i-1])
            a[out++]=a[i];
    *count=out;
    return a;
}

static char *
id_json(const int64 *a,int n)
{
    StringInfoData s;
    int i;
    initStringInfo(&s);
    appendStringInfoChar(&s,'[');
    for (i=0;i<n;i++)
        appendStringInfo(&s,"%s" INT64_FORMAT,i ? "," : "",a[i]);
    appendStringInfoChar(&s,']');
    return s.data;
}

static char *
canonical_set(const char *raw)
{
    Jsonb *j=parse(raw);
    int n,l;
    int64 *a=ids(get(j,"data_nodes",true),&n);
    int64 *b=ids(get(j,"logical_reads",true),&l);
    return psprintf("{\"data_nodes\":%s,\"logical_reads\":%s}",id_json(a,n),id_json(b,l));
}

static Size
bytes(Universe u)
{
    if (u.size<0 || u.size>MAX_UNIVERSE_SIZE)
        elog(ERROR,"invalid universe size");
    return ((Size)u.size+7)/8;
}

static Mask
new_mask(Universe u,bool all)
{
    Mask m;
    Size n=bytes(u);
    m.u=u;
    m.bits=palloc0(Max(n,1));
    if (all && n)
    {
        memset(m.bits,255,n);
        if (u.size%8)
            m.bits[n-1]=(1u<<(u.size%8))-1;
    }
    return m;
}

static int
nibble(char c)
{
    if (c>='0' && c<='9') return c-'0';
    if (c>='a' && c<='f') return c-'a'+10;
    if (c>='A' && c<='F') return c-'A'+10;
    elog(ERROR,"invalid bitmap hex");
    return 0;
}

static Mask
decode(Universe u,const char *hex)
{
    Mask m=new_mask(u,false);
    Size n=bytes(u),i;
    if (strlen(hex)!=n*2)
        elog(ERROR,"bitmap length does not match universe");
    for (i=0;i<n;i++)
        m.bits[i]=(nibble(hex[2*i])<<4)|nibble(hex[2*i+1]);
    if (n && u.size%8 && (m.bits[n-1] & ~((1u<<(u.size%8))-1)))
        elog(ERROR,"unused bitmap tail bits must be zero");
    return m;
}

static char *
encode(Mask m)
{
    const char *digits="0123456789abcdef";
    Size n=bytes(m.u),i;
    char *s=palloc(n*2+1);
    for (i=0;i<n;i++)
    {
        s[2*i]=digits[m.bits[i]>>4];
        s[2*i+1]=digits[m.bits[i]&15];
    }
    s[n*2]=0;
    return s;
}

static void
set_bit(Mask m,int64 pos)
{
    if (pos<0 || pos>=m.u.size)
        elog(ERROR,"bitmap position out of range");
    m.bits[pos/8]|=1u<<(pos%8);
}

static bool
has_bit(Mask m,int pos)
{
    if (pos<0 || pos>=m.u.size)
        elog(ERROR,"bitmap position out of range");
    return (m.bits[pos/8] & (1u<<(pos%8)))!=0;
}

static int
cardinality(Mask m)
{
    Size i,n=bytes(m.u);
    int count=0;
    for (i=0;i<n;i++)
    {
        unsigned char v=m.bits[i];
        while (v) { v &= v-1; count++; }
    }
    return count;
}

static Mask
binary(Mask a,Mask b,const char *op)
{
    Mask out=new_mask(a.u,false);
    Size i,n=bytes(a.u);
    if (a.u.id!=b.u.id || a.u.size!=b.u.size)
        elog(ERROR,"bitmap operations require the same universe");
    if (strcmp(op,"union") && strcmp(op,"intersection") && strcmp(op,"difference"))
        elog(ERROR,"unknown bitmap operator");
    for (i=0;i<n;i++)
        out.bits[i]=!strcmp(op,"union") ? a.bits[i]|b.bits[i] :
                    !strcmp(op,"intersection") ? a.bits[i]&b.bits[i] :
                    a.bits[i]&~b.bits[i];
    return out;
}

static Universe
load_universe(Jsonb *p,int64 id)
{
    Universe u;
    query(psprintf("SELECT id,size,logical_reads FROM branchlab_g0.shared_sets "
                   "WHERE graph=$1->>'graph' AND id=" INT64_FORMAT,id),p);
    if (SPI_processed!=1)
        elog(ERROR,"universe missing or belongs to another graph");
    u.id=pg_strtoint64(value_at(0,1));
    u.size=pg_strtoint32(value_at(0,2));
    u.logical=value_at(0,3);
    (void)bytes(u);
    return u;
}

static Mask
input_mask(Jsonb *p,JsonbValue *v)
{
    Jsonb *j=object(v);
    Universe u=load_universe(p,integer(get(j,"universe_id",true)));
    only_keys(j,",universe_id,hex,");
    return decode(u,string(get(j,"hex",true)));
}

static Universe
target_universe(Jsonb *p)
{
    JsonbValue *uv=get(p,"universe",false), *ev=get(p,"edge",false);
    int64 id;
    if ((!uv && !ev) || (uv && ev))
        elog(ERROR,"specify exactly one universe or edge");
    if (uv)
        return load_universe(p,integer(uv));
    id=pg_strtoint64(one(psprintf("SELECT x.universe_id FROM branchlab_g0.edge_effective_sets x "
        "JOIN branchlab_g0.edges e ON e.id=x.edge_id AND e.graph=x.graph "
        "JOIN branchlab_g0.shared_sets u ON u.id=x.universe_id AND u.graph=x.graph AND u.source_sql_id=e.src "
        "WHERE x.graph=$1->>'graph' AND x.edge_id=" INT64_FORMAT " AND e.type='DATA_FLOW'",integer(ev)),p));
    return load_universe(p,id);
}

static char *
mask_json(Mask m)
{
    return psprintf("{\"universe_id\":" INT64_FORMAT ",\"hex\":\"%s\"}",m.u.id,encode(m));
}

static char *
materialize(Jsonb *p,Mask m)
{
    int64 *a=palloc(sizeof(int64)*Max(m.u.size,1));
    int i,n=0;
    query(psprintf("SELECT position,data_node_id FROM branchlab_g0.set_positions "
                   "WHERE universe_id=" INT64_FORMAT " ORDER BY position",m.u.id),p);
    if (SPI_processed!=(uint64)m.u.size)
        elog(ERROR,"incomplete universe position mapping");
    for (i=0;i<m.u.size;i++)
    {
        if (pg_strtoint32(value_at(i,1))!=i)
            elog(ERROR,"non-contiguous universe mapping");
        if (has_bit(m,i))
            a[n++]=pg_strtoint64(value_at(i,2));
    }
    return id_json(a,n);
}

static char *
describe(Jsonb *p,Mask m)
{
    return psprintf("{\"universe_id\":" INT64_FORMAT ",\"size\":%d,\"cardinality\":%d,"
                    "\"hex\":\"%s\",\"data_nodes\":%s,\"logical_reads\":%s}",
                    m.u.id,m.u.size,cardinality(m),encode(m),materialize(p,m),m.u.logical);
}

BlBitmap
bl_bitmap_decode(int size,const char *hex)
{
    Universe u;
    Mask m;
    BlBitmap out;
    u.id=0; u.size=size; u.logical=NULL;
    m=decode(u,hex);
    out.size=size; out.bits=m.bits;
    return out;
}

bool
bl_bitmap_contains(BlBitmap bitmap,int position)
{
    Mask m;
    m.u.id=0; m.u.size=bitmap.size; m.u.logical=NULL;
    m.bits=bitmap.bits;
    return has_bit(m,position);
}

char *
bl_sets_union_materialize(Jsonb *p,int64 universe_id,int64 *references)
{
    Universe u=load_universe(p,universe_id);
    Mask merged=new_mask(u,false);
    char **hex;
    uint64 n,i;
    query(psprintf("SELECT encode(mask,'hex') FROM branchlab_g0.edge_effective_sets "
                   "WHERE graph=$1->>'graph' AND universe_id=" INT64_FORMAT " ORDER BY edge_id",universe_id),p);
    n=SPI_processed;
    hex=palloc(sizeof(char *)*Max(n,1));
    for (i=0;i<n;i++) hex[i]=value_at(i,1);
    *references=0;
    for (i=0;i<n;i++)
    {
        Mask m=decode(u,hex[i]);
        *references+=cardinality(m);
        merged=binary(merged,m,"union");
    }
    return materialize(p,merged);
}

static char *
initialize(Jsonb *p)
{
    char **edge_ids,**sources,**raw;
    uint64 count,i;
    int universes=0,edges=0;
    char *source=NULL,*data=NULL,*logical=NULL,*uid=NULL;
    Universe u;
    query("SELECT id,src,data_set FROM branchlab_g0.edges WHERE graph=$1->>'graph' "
          "AND type='DATA_FLOW' ORDER BY src,id",p);
    count=SPI_processed;
    edge_ids=palloc(sizeof(char *)*Max(count,1));
    sources=palloc(sizeof(char *)*Max(count,1));
    raw=palloc(sizeof(char *)*Max(count,1));
    for (i=0;i<count;i++)
    {
        edge_ids[i]=value_at(i,1);
        sources[i]=value_at(i,2);
        raw[i]=value_at(i,3);
    }
    for (i=0;i<count;i++)
    {
        char *current=canonical_set(raw[i]);
        if (i==0 || strcmp(sources[i],sources[i-1]))
        {
        Jsonb *j;
        int n;
        int64 *a;
        source=canonical_set(one(psprintf("SELECT body->'read_dependencies' FROM branchlab_g0.nodes "
            "WHERE graph=$1->>'graph' AND id=%s AND kind='SQL'",sources[i]),p));
        j=parse(source);
        a=ids(get(j,"data_nodes",true),&n);
        data=id_json(a,n);
        logical=one(psprintf("SELECT %s::jsonb->'logical_reads'",quote_literal_cstr(source)),p);
        if (strcmp(one(psprintf(
            "SELECT NOT EXISTS(SELECT 1 FROM jsonb_array_elements_text(%s::jsonb) j(id) "
            "LEFT JOIN branchlab_g0.nodes n ON n.graph=$1->>'graph' AND n.id=j.id::bigint "
            "WHERE n.kind IS DISTINCT FROM 'Data' OR jsonb_typeof(n.body->'row_id') IS DISTINCT FROM 'object' "
            "OR NOT EXISTS(SELECT 1 FROM branchlab_g0.relations r WHERE r.graph=n.graph AND r.relid=(n.body->>'table_id')::oid "
            "AND EXISTS(SELECT 1 FROM jsonb_array_elements(r.signature) c WHERE c->>1=n.body->>'column_id'))) "
            "AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements_text(%s::jsonb) j(id) "
            "LEFT JOIN branchlab_g0.nodes n ON n.graph=$1->>'graph' AND n.id=j.id::bigint "
            "WHERE n.kind IS DISTINCT FROM 'SQL')",quote_literal_cstr(data),quote_literal_cstr(logical)),p),"t"))
            elog(ERROR,"invalid original data nodes or logical read references");
        query(psprintf("INSERT INTO branchlab_g0.shared_sets(graph,source_sql_id,size,logical_reads) "
            "VALUES($1->>'graph',%s,%d,%s::jsonb) ON CONFLICT DO NOTHING RETURNING id",sources[i],n,quote_literal_cstr(logical)),p);
        if (SPI_processed)
        {
            uid=value_at(0,1);
            query(psprintf("INSERT INTO branchlab_g0.set_positions(graph,universe_id,position,data_node_id,table_id,row_id,column_id) "
                "SELECT $1->>'graph',%s,j.ord-1,n.id,(n.body->>'table_id')::oid,n.body->'row_id',n.body->>'column_id' "
                "FROM jsonb_array_elements_text(%s::jsonb) WITH ORDINALITY j(id,ord) "
                "JOIN branchlab_g0.nodes n ON n.id=j.id::bigint AND n.graph=$1->>'graph' ORDER BY j.ord",uid,quote_literal_cstr(data)),p);
            universes++;
        }
        else
            uid=one(psprintf("SELECT id FROM branchlab_g0.shared_sets WHERE graph=$1->>'graph' AND source_sql_id=%s",sources[i]),p);
        u=load_universe(p,pg_strtoint64(uid));
        if (u.size!=n || strcmp(u.logical,logical))
        {
            /* jsonb text whitespace is canonical on both sides. */
            if (strcmp(one(psprintf("SELECT %s::jsonb=%s::jsonb",quote_literal_cstr(u.logical),quote_literal_cstr(logical)),p),"t") || u.size!=n)
                elog(ERROR,"inconsistent existing universe");
        }
        }
        if (strcmp(source,current))
            elog(ERROR,"inconsistent original DATA_FLOW/source sets; initialization rolled back");
        query(psprintf("INSERT INTO branchlab_g0.edge_effective_sets(graph,edge_id,universe_id,mask) "
            "VALUES($1->>'graph',%s,%s,decode(%s,'hex')) ON CONFLICT DO NOTHING",
            edge_ids[i],uid,quote_literal_cstr(encode(new_mask(u,true)))),p);
        edges+=SPI_processed;
    }
    return one(psprintf("SELECT jsonb_build_object('created_universes',%d,'created_edges',%d,"
        "'universes',(SELECT count(*) FROM branchlab_g0.shared_sets WHERE graph=$1->>'graph'),"
        "'edges',(SELECT count(*) FROM branchlab_g0.edge_effective_sets WHERE graph=$1->>'graph'))",universes,edges),p);
}

static Mask
select_mask(Jsonb *p,Universe u)
{
    Jsonb *s=object(get(p,"selector",true));
    char *kind=string(get(s,"kind",true));
    Mask m=new_mask(u,false);
    char *where=NULL;
    int expected=-1;
    uint64 i;
    if (!strcmp(kind,"all") || !strcmp(kind,"empty")) only_keys(s,",kind,");
    else if (!strcmp(kind,"positions")) only_keys(s,",kind,positions,");
    else if (!strcmp(kind,"nodes")) only_keys(s,",kind,data_node_ids,");
    else if (!strcmp(kind,"table")) only_keys(s,",kind,table_id,");
    else if (!strcmp(kind,"rows")) only_keys(s,",kind,table_id,row_ids,");
    else if (!strcmp(kind,"columns")) only_keys(s,",kind,table_id,column_ids,");
    if (!strcmp(kind,"all")) return new_mask(u,true);
    if (!strcmp(kind,"empty")) return m;
    if (!strcmp(kind,"positions") || !strcmp(kind,"nodes"))
    {
        int n,k;
        int64 *a=ids(get(s,!strcmp(kind,"positions") ? "positions" : "data_node_ids",true),&n);
        if (!strcmp(kind,"positions"))
        {
            for (k=0;k<n;k++) set_bit(m,a[k]);
            return m;
        }
        expected=n;
        where=psprintf("p.data_node_id IN (SELECT value::bigint FROM jsonb_array_elements_text(%s::jsonb))",quote_literal_cstr(id_json(a,n)));
    }
    else
    {
        int64 table=integer(get(s,"table_id",true));
        char *pk,*signature;
        query(psprintf("SELECT pk,signature FROM branchlab_g0.relations WHERE graph=$1->>'graph' AND relid=" INT64_FORMAT "::oid",table),p);
        if (table<=0 || table>PG_UINT32_MAX || SPI_processed!=1)
            elog(ERROR,"unknown registered table in selector");
        pk=value_at(0,1); signature=value_at(0,2);
        if (!strcmp(kind,"table"))
            where=psprintf("p.table_id=" INT64_FORMAT "::oid",table);
        else if (!strcmp(kind,"rows"))
        {
            JsonbValue *v=get(s,"row_ids",true);
            Jsonb *rows=JsonbValueToJsonb(v);
            if (!JB_ROOT_IS_ARRAY(rows) || JB_ROOT_IS_SCALAR(rows))
                elog(ERROR,"row_ids must be an array");
            if (strcmp(one(
                "SELECT NOT EXISTS(SELECT 1 FROM jsonb_array_elements($1->'selector'->'row_ids') r(key) "
                "WHERE jsonb_typeof(r.key)<>'object')",p),"t"))
                elog(ERROR,"invalid primary key structure");
            if (strcmp(one(psprintf(
                "SELECT NOT EXISTS(SELECT 1 FROM jsonb_array_elements($1->'selector'->'row_ids') r(key) "
                "WHERE (SELECT array_agg(k ORDER BY k) FROM jsonb_object_keys(r.key) k) IS DISTINCT FROM "
                "(SELECT array_agg(k ORDER BY k) FROM unnest(%s::text[]) k) OR EXISTS ("
                "SELECT 1 FROM jsonb_array_elements(%s::jsonb) a JOIN pg_type t ON t.oid=(a->>2)::oid "
                "WHERE a->>1=ANY(%s::text[]) AND (NOT(r.key ? (a->>1)) OR "
                "jsonb_typeof(r.key->(a->>1)) IS DISTINCT FROM CASE "
                "WHEN t.oid IN (114,3802) THEN jsonb_typeof(r.key->(a->>1)) "
                "WHEN t.oid IN (20,21,23,700,701,1700) THEN CASE "
                "WHEN t.oid IN (700,701,1700) AND r.key->>(a->>1) IN ('NaN','Infinity','-Infinity') THEN 'string' ELSE 'number' END "
                "WHEN t.oid=16 THEN 'boolean' WHEN t.typcategory='A' THEN 'array' ELSE 'string' END)))",
                quote_literal_cstr(pk),quote_literal_cstr(signature),quote_literal_cstr(pk)),p),"t"))
                elog(ERROR,"invalid primary key structure or value type");
            where=psprintf("p.table_id=" INT64_FORMAT "::oid AND p.row_id IN "
                "(SELECT value FROM jsonb_array_elements($1->'selector'->'row_ids'))",table);
        }
        else if (!strcmp(kind,"columns"))
        {
            Jsonb *cols=JsonbValueToJsonb(get(s,"column_ids",true));
            if (!JB_ROOT_IS_ARRAY(cols) || JB_ROOT_IS_SCALAR(cols))
                elog(ERROR,"column_ids must be an array");
            if (strcmp(one(psprintf(
                "SELECT NOT EXISTS(SELECT 1 FROM jsonb_array_elements($1->'selector'->'column_ids') c(key) "
                "WHERE jsonb_typeof(c.key)<>'string' OR NOT EXISTS(SELECT 1 FROM jsonb_array_elements(%s::jsonb) a "
                "WHERE a->1=c.key))",quote_literal_cstr(signature)),p),"t"))
                elog(ERROR,"unknown column in selector");
            where=psprintf("p.table_id=" INT64_FORMAT "::oid AND p.column_id IN "
                "(SELECT value FROM jsonb_array_elements_text($1->'selector'->'column_ids'))",table);
        }
        else
            elog(ERROR,"unknown structured selector kind");
    }
    query(psprintf("SELECT position FROM branchlab_g0.set_positions p WHERE universe_id=" INT64_FORMAT " AND %s ORDER BY position",u.id,where),p);
    if (expected>=0 && SPI_processed!=(uint64)expected)
        elog(ERROR,"DataNode is not in this universe");
    for (i=0;i<SPI_processed;i++)
        set_bit(m,pg_strtoint64(value_at(i,1)));
    return m;
}

bool
bl_sets_operation(const char *op)
{
    return !strcmp(op,"init_effective_sets") || !strcmp(op,"get_shared_data_set") ||
           !strcmp(op,"get_effective_set") || !strcmp(op,"select_positions") ||
           !strcmp(op,"mask_op") || !strcmp(op,"remove_from_edge") || !strcmp(op,"effective_storage");
}

char *
bl_sets_call(const char *op,Jsonb *p)
{
    Universe u;
    Mask m;
    if (strcmp(one("SELECT sealed FROM branchlab_g0.graphs WHERE id=$1->>'graph'",p),"t"))
        elog(ERROR,"effective sets require sealed G0");
    if (!strcmp(op,"init_effective_sets") || !strcmp(op,"remove_from_edge"))
        bl_core_require_mutable(p);
    if (!strcmp(op,"init_effective_sets")) return initialize(p);
    if (!strcmp(op,"get_shared_data_set"))
    {
        int64 source=integer(get(p,"source_sql_id",true));
        int64 id=pg_strtoint64(one(psprintf("SELECT id FROM branchlab_g0.shared_sets WHERE graph=$1->>'graph' "
            "AND source_sql_id=" INT64_FORMAT,source),p));
        u=load_universe(p,id);
        return describe(p,new_mask(u,true));
    }
    if (!strcmp(op,"mask_op"))
    {
        char *action=string(get(p,"op",true));
        m=input_mask(p,get(p,"a",true));
        if (!strcmp(action,"cardinality")) return psprintf("{\"cardinality\":%d}",cardinality(m));
        if (!strcmp(action,"materialize")) return psprintf("{\"data_nodes\":%s}",materialize(p,m));
        if (!strcmp(action,"contains"))
        {
            int64 node=integer(get(p,"node",true));
            int pos=pg_strtoint32(one(psprintf("SELECT position FROM branchlab_g0.set_positions "
                "WHERE universe_id=" INT64_FORMAT " AND data_node_id=" INT64_FORMAT,m.u.id,node),p));
            return psprintf("{\"contains\":%s}",has_bit(m,pos) ? "true" : "false");
        }
        return mask_json(binary(m,input_mask(p,get(p,"b",true)),action));
    }
    if (!strcmp(op,"effective_storage"))
        return one("SELECT jsonb_build_object('mask_payload_bytes',coalesce((SELECT sum(octet_length(mask)) "
            "FROM branchlab_g0.edge_effective_sets WHERE graph=$1->>'graph'),0),"
            "'graph_rows_bytes',jsonb_build_object("
            "'shared_sets',coalesce((SELECT sum(pg_column_size(s)) FROM branchlab_g0.shared_sets s WHERE graph=$1->>'graph'),0),"
            "'positions',coalesce((SELECT sum(pg_column_size(s)) FROM branchlab_g0.set_positions s WHERE graph=$1->>'graph'),0),"
            "'effective_sets',coalesce((SELECT sum(pg_column_size(s)) FROM branchlab_g0.edge_effective_sets s WHERE graph=$1->>'graph'),0)),"
            "'allocated_relations',(SELECT jsonb_object_agg(relname,jsonb_build_object('heap',pg_relation_size(c.oid),"
            "'indexes',pg_indexes_size(c.oid),'total',pg_total_relation_size(c.oid))) FROM pg_class c "
            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='branchlab_g0' AND c.relkind='r'))",p);
    u=target_universe(p);
    if (!strcmp(op,"select_positions")) return mask_json(select_mask(p,u));
    if (!get(p,"edge",false)) elog(ERROR,"edge required");
    m=decode(u,one("SELECT encode(mask,'hex') FROM branchlab_g0.edge_effective_sets "
                  "WHERE graph=$1->>'graph' AND edge_id=($1->>'edge')::bigint",p));
    if (!strcmp(op,"get_effective_set")) return describe(p,m);
    if (!strcmp(op,"remove_from_edge"))
    {
        if ((get(p,"mask",false)!=NULL)==(get(p,"selector",false)!=NULL))
            elog(ERROR,"provide exactly one mask or selector");
        {
        Mask selection=get(p,"mask",false) ? input_mask(p,get(p,"mask",true)) : select_mask(p,u);
        Mask remaining=binary(m,selection,"difference");
        int after=cardinality(remaining),removed=cardinality(m)-after;
        query(psprintf("UPDATE branchlab_g0.edge_effective_sets SET mask=decode(%s,'hex') "
            "WHERE graph=$1->>'graph' AND edge_id=($1->>'edge')::bigint",quote_literal_cstr(encode(remaining))),p);
        return psprintf("{\"removed_count\":%d,\"remaining_count\":%d}",removed,after);
        }
    }
    elog(ERROR,"unknown effective set operation");
    return NULL;
}
