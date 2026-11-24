"""Shared scoped customer/order join, sparse merge corrections and evidence."""
from collections import Counter,defaultdict
from dataclasses import dataclass,asdict
import time
from branchlab.branch_workspace import digest
from branchlab.repair_model import FIELDS,METRICS,compile_plan

CUSTOMER_COLS={'c_id','c_w_id','c_d_id','c_entity',*FIELDS}
ORDER_COLS={'o_id','o_w_id','o_d_id','o_c_id'}

def scoped(row,task,prefix):
    return row is not None and row.get(prefix+'_w_id')==task.warehouse and row.get(prefix+'_d_id')==task.district


def relevant_event(event,task,dependencies=None):
    table=event['table'];old=event.get('old');new=event.get('new')
    prefix='c' if table=='customer' else 'o'
    if not (scoped(old,task,prefix) or scoped(new,task,prefix)):return False
    relevant=set(dependencies[table]) if dependencies is not None else CUSTOMER_COLS if table=='customer' else ORDER_COLS
    return old is None or new is None or bool(set(event['columns'])&relevant)

@dataclass(frozen=True)
class QueryEvidence:
    node:str
    branch:str
    cursor:int
    dependencies:dict
    metrics:tuple
    intent:str
    parents:tuple=()

    def record(self):return asdict(self)

class RepairIndex:
    def __init__(self,customers,orders,task):
        self.customers={int(k):dict(v) for k,v in customers.items()}
        for row in self.customers.values():
            if isinstance(row.get('c_phone'),str):row['c_phone']=row['c_phone'].rstrip(' ')
        self.orders={int(k):None if v is None else int(v) for k,v in orders.items()}
        self.task=task;self.by_customer=defaultdict(set);self.entities=Counter();self.info=Counter()
        self._metrics_cache=None
        self.expected=dict(task.required_orders);self.required=set(task.required_info)
        for row in self.customers.values():self._contribute(row,1)
        for oid,cid in self.orders.items():self.by_customer[cid].add(oid)
        self.bad={oid for oid in self.orders if self._bad(oid)}

    def _contribute(self,row,sign):
        entity=row['c_entity'];self.entities[entity]+=sign
        for field in FIELDS:
            value=row.get(field)
            if value is not None and value!='':self.info[(entity,field,value)]+=sign

    def _bad(self,oid):
        row=self.customers.get(self.orders[oid])
        return row is None or (oid in self.expected and row['c_entity']!=self.expected[oid])

    def _recheck(self,oid):
        if self._bad(oid):self.bad.add(oid)
        else:self.bad.discard(oid)

    def record(self):return dict(customers=list(self.customers.items()),orders=list(self.orders.items()))

    @classmethod
    def parse(cls,p,task):return cls(dict(p['customers']),dict(p['orders']),task)

    def base_metrics(self):
        if self._metrics_cache is None:self._metrics_cache=dict(invalid_links=len(self.bad),duplicates=sum(max(self.entities[e]-1,0) for e in self.task.entities),
                    missing_info=sum(self.info[x]<=0 for x in self.required),lost_orders=len(set(self.expected)-self.orders.keys()),
                    retained_customers=len(self.customers),retained_orders=len(self.orders))
        return dict(self._metrics_cache)

    def patch(self,events,dependencies=None):
        """Apply committed OLD/NEW rows to the very index used for sharing."""
        dirty=set();applied=0;ignored=0
        for event in events:
            table=event['table'];old=event.get('old');new=event.get('new');cols=set(event['columns'])
            if not relevant_event(event,self.task,dependencies):
                ignored+=1;continue
            applied+=1
            if table=='customer':
                if old is not None and scoped(old,self.task,'c'):
                    cid=old['c_id'];previous=self.customers.pop(cid,None)
                    if previous:self._contribute(previous,-1)
                    for oid in self.by_customer[cid]:self._recheck(oid)
                if new is not None and scoped(new,self.task,'c'):
                    cid=new['c_id'];row={f:new.get(f) for f in ('c_id','c_entity',*FIELDS)}
                    if isinstance(row.get('c_phone'),str):row['c_phone']=row['c_phone'].rstrip(' ')
                    self.customers[cid]=row;self._contribute(row,1)
                    for oid in self.by_customer[cid]:self._recheck(oid)
                if old is None or new is None or cols&{'c_id','c_w_id','c_d_id','c_entity'}:
                    dirty.update(('invalid_links','duplicates','missing_info','retained_customers'))
                elif cols&set(FIELDS):dirty.add('missing_info')
            else:
                if old is not None and scoped(old,self.task,'o'):
                    oid=old['o_id'];previous=self.orders.pop(oid,None)
                    self.by_customer[previous].discard(oid);self.bad.discard(oid)
                if new is not None and scoped(new,self.task,'o'):
                    oid=new['o_id'];cid=new.get('o_c_id');self.orders[oid]=cid
                    self.by_customer[cid].add(oid);self._recheck(oid)
                dirty.add('invalid_links')
                if old is None or new is None or cols&{'o_id','o_w_id','o_d_id'}:dirty.update(('lost_orders','retained_orders'))
        if applied:self._metrics_cache=None
        return dirty,dict(journal_events=len(events),applied_events=applied,ignored_events=ignored)

    def evaluate(self,plan,only=None):
        self.task.validate(plan,self);wanted=set(METRICS if only is None else only)
        base=self.base_metrics();out={m:base[m] for m in wanted}
        if 'retained_customers' in wanted:out['retained_customers']-=len(plan.merges)
        counts=Counter();info=Counter()
        for merge in plan.merges:
            a=self.customers[merge.keep];b=self.customers[merge.remove];entity=a['c_entity']
            if 'duplicates' in wanted:counts[entity]-=1
            if 'missing_info' in wanted:
                merged={f:(a.get(f) or b.get(f)) if merge.preserve else a.get(f) for f in FIELDS}
                for field in FIELDS:
                    for row in (a,b):
                        if row.get(field):info[(entity,field,row[field])]-=1
                    if merged[field]:info[(entity,field,merged[field])]+=1
        if 'duplicates' in wanted:
            out['duplicates']+=sum(max(self.entities[e]+d-1,0)-max(self.entities[e]-1,0) for e,d in counts.items())
        if 'missing_info' in wanted:
            out['missing_info']+=sum(int(self.info[x]+d<=0)-int(self.info[x]<=0) for x,d in info.items() if x in self.required)
        return out

    def grouped(self,plan):
        self.task.validate(plan,self)
        changes={};removed=set()
        for m in plan.merges:
            a=self.customers[m.keep];b=self.customers[m.remove]
            changes[m.keep]=dict(a,**{f:(a.get(f) or b.get(f)) if m.preserve else a.get(f) for f in FIELDS},
                                order_count=len(self.by_customer[m.keep])+len(self.by_customer[m.remove]))
            removed.add(m.remove)
        return sorted([dict(c_id=cid,c_entity=row['c_entity'],c_email=row.get('c_email'),c_phone=row.get('c_phone'),
                            order_count=row.get('order_count',len(self.by_customer[cid])))
                       for cid,original in self.customers.items() if cid not in removed for row in [changes.get(cid,original)]],key=lambda r:r['c_id'])

def join_sql(refs,task):
    w=int(task.warehouse);d=int(task.district)
    return f'''SELECT c.c_id,c.c_entity,c.c_email,c.c_phone::text AS c_phone,
      coalesce(jsonb_agg(jsonb_build_array(o.o_id,o.o_c_id)) FILTER(WHERE o.o_id IS NOT NULL),'[]'::jsonb) AS orders
      FROM (SELECT * FROM {refs['customer']} WHERE c_w_id={w} AND c_d_id={d}) c
      FULL OUTER JOIN (SELECT * FROM {refs['orders']} WHERE o_w_id={w} AND o_d_id={d}) o ON c.c_id=o.o_c_id
      GROUP BY c.c_id,c.c_entity,c.c_email,c.c_phone'''

def read_index(db,refs,task):
    customers={};orders={}
    for cid,entity,email,phone,keys in db.execute(join_sql(refs,task)).fetchall():
        if cid is not None:customers[cid]=dict(c_id=cid,c_entity=entity,c_email=email,c_phone=phone)
        for oid,target in keys:orders[oid]=target
    return RepairIndex(customers,orders,task)

def evidence(plan,task,cursor):
    dep=dict(customer=sorted(CUSTOMER_COLS),orders=sorted(ORDER_COLS),scope=dict(warehouse=task.warehouse,district=task.district),
             predicates='all scoped customers and orders, including future inserts')
    shared=QueryEvidence('shared_customer_order_join','shared',cursor,dep,tuple(METRICS),'base')
    candidate=QueryEvidence('candidate_'+plan.name+'_'+digest(plan.record())[:12],plan.name,cursor,dep,tuple(METRICS),digest(plan.record()),(shared.node,))
    return [shared.record(),candidate.record()]

def choose_execution(db,refs,task,plans,index):
    began=time.perf_counter()
    shared=float(db.execute('EXPLAIN (FORMAT JSON) '+join_sql(refs,task)).fetchone()[0][0]['Plan']['Total Cost'])
    touched=sum(sum(len(index.by_customer[m.remove])+2 for m in p.merges) for p in plans)
    # PG planner units plus explicit delta volume. A coarse registered model;
    # estimates and planner time are always exposed, never a performance oracle.
    delta_unit=float(db.execute("SELECT current_setting('cpu_tuple_cost')::float").fetchone()[0])
    return dict(shared_cost=shared+touched*delta_unit,independent_cost=shared*len(plans),
                touched_rows=touched,planning_ms=(time.perf_counter()-began)*1000,
                selected='shared' if len(plans)>1 and shared+touched*delta_unit<shared*len(plans) else 'independent')


def dependency_projection(index):
    """Exact registered read footprint, excluding unused scalar fields.

    Customer keys/entity labels determine counts and order identities. Email
    and phone matter only in confirmed entities/members. All scoped order
    keys and associations matter, including new/deleted keys (range reads).
    This is a field/range OCC baseline, not a minimal semantic certificate.
    """
    task=index.task
    customers=[]
    for cid,row in sorted(index.customers.items()):
        scalar=tuple(row.get(f) for f in FIELDS) if row['c_entity'] in task.entities or cid in task.members else ()
        customers.append((cid,row['c_entity'],scalar))
    return customers,sorted(index.orders.items())

def queries(db,task,reference_tables=None):
    from psycopg.sql import Literal
    w=int(task.warehouse);d=int(task.district);cs=f'c_w_id={w} AND c_d_id={d}';os=f'o_w_id={w} AND o_d_id={d}'
    lit=lambda v:Literal(v).as_string(db)
    entities=','.join(lit(e) for e in task.entities)
    if reference_tables is None:
        info=','.join('('+','.join(lit(v) for v in x)+')' for x in task.required_info)
        orders=','.join('('+str(int(k))+','+lit(e)+')' for k,e in task.required_orders)
        expected=f'(VALUES {orders})' if orders else '(SELECT NULL::int,NULL::text WHERE false)'
        reference=f'(VALUES {info})' if info else '(SELECT NULL::text,NULL::text,NULL::text WHERE false)'
    else:
        from psycopg.sql import Identifier
        expected='(SELECT oid,entity FROM '+Identifier('pg_temp',reference_tables['orders']).as_string(db)+')'
        reference='(SELECT entity,field,val FROM '+Identifier('pg_temp',reference_tables['info']).as_string(db)+')'
    return dict(
        invalid_links=f'''SELECT count(*) AS value FROM orders o LEFT JOIN customer c
           ON c.c_w_id=o.o_w_id AND c.c_d_id=o.o_d_id AND c.c_id=o.o_c_id
           LEFT JOIN {expected} e(oid,entity) ON e.oid=o.o_id
           WHERE o.o_w_id={w} AND o.o_d_id={d} AND (c.c_id IS NULL OR (e.oid IS NOT NULL AND c.c_entity IS DISTINCT FROM e.entity))''',
        duplicates=f"SELECT coalesce(sum(n-1),0)::bigint AS value FROM (SELECT count(*) n FROM customer WHERE {cs} AND c_entity IN ({entities}) GROUP BY c_entity HAVING count(*)>1) q",
        missing_info=f'''SELECT count(*) AS value FROM {reference} v(entity,field,val) WHERE NOT EXISTS
           (SELECT 1 FROM customer c WHERE {cs} AND c.c_entity=v.entity AND
            CASE WHEN v.field='c_email' THEN c.c_email ELSE c.c_phone END=v.val)''',
        lost_orders=f'SELECT count(*) AS value FROM {expected} e(oid,entity) WHERE NOT EXISTS(SELECT 1 FROM orders WHERE {os} AND o_id=e.oid)',
        retained_customers=f'SELECT count(*) AS value FROM customer WHERE {cs}',
        retained_orders=f'SELECT count(*) AS value FROM orders WHERE {os}')

def oracle(ws,names,task,only=None,reference_tables=None):
    qs=queries(ws.db,task,reference_tables);wanted=METRICS if only is None else tuple(only)
    requests=[(n,qs[m]) for n in names for m in wanted];values=ws.evaluate_many(requests)
    out={n:{} for n in names}
    for (n,m),value in zip([(n,m) for n in names for m in wanted],values):out[n][m]=value[0]['value']
    return out


def audit_with_relational_references(ws,name,task):
    """Same six independent SQL checks, with COPY-loaded immutable anchors.

    Creation, COPY, ANALYZE and cleanup run in the publication transaction.
    No predicted metrics or shared index are used to establish actual success.
    """
    import uuid
    suffix=uuid.uuid4().hex
    orders='audit_orders_'+suffix;info='audit_info_'+suffix
    db=ws.db
    db.execute(f'CREATE TEMP TABLE {orders}(oid bigint,entity text) ON COMMIT DROP')
    db.execute(f'CREATE TEMP TABLE {info}(entity text,field text,val text) ON COMMIT DROP')
    with db.cursor() as cur:
        with cur.copy(f'COPY {orders}(oid,entity) FROM STDIN') as copy:
            for row in task.required_orders:copy.write_row(row)
        with cur.copy(f'COPY {info}(entity,field,val) FROM STDIN') as copy:
            for row in task.required_info:copy.write_row(row)
    db.execute(f'ANALYZE {orders}');db.execute(f'ANALYZE {info}')
    result=oracle(ws,[name],task,reference_tables=dict(orders=orders,info=info))[name]
    db.execute(f'DROP TABLE {orders},{info}')
    return result


def audit_fused(db,refs,task,plan=None):
    """The same six actual-state checks in one parameterised SQL statement.

    Reference arrays contain the immutable confirmed anchors, not predicted
    metrics. Materialised scoped relations avoid six repeated scans and temp
    relation DDL. This remains an independent post-write database audit.
    """
    from psycopg.sql import SQL,Identifier
    def relation(name):return Identifier(*name.split('.'))
    params=[];prefix=SQL('');customer_sql=SQL('''SELECT c_id,c_entity,c_email,c_phone::text AS c_phone FROM {customers}
        WHERE c_w_id=%s AND c_d_id=%s''').format(customers=relation(refs['customer']))
    order_sql=SQL('''SELECT o_id,o_c_id FROM {orders} WHERE o_w_id=%s AND o_d_id=%s''').format(orders=relation(refs['orders']))
    if plan is not None:
        # Independent reference evaluator: each candidate gets a separate SQL
        # statement over its own logical overlay. No trial writes, row logs,
        # branch copies or shared cached aggregate are required by the baseline.
        from branchlab.repair_model import RepairPlan
        RepairPlan.parse(plan.record())
        prefix=SQL('''merge_map AS MATERIALIZED (SELECT * FROM
            unnest(%s::int[],%s::int[],%s::boolean[]) AS m(keep,remove,preserve)),''')
        params=[[m.keep for m in plan.merges],[m.remove for m in plan.merges],[m.preserve for m in plan.merges]]
        customer_sql=SQL('''SELECT c.c_id,c.c_entity,
          CASE WHEN m.preserve THEN coalesce(nullif(c.c_email,''),nullif(r.c_email,'')) ELSE c.c_email END AS c_email,
          CASE WHEN m.preserve THEN coalesce(nullif(c.c_phone,''),nullif(r.c_phone,'')) ELSE c.c_phone END::text AS c_phone
          FROM {customers} c LEFT JOIN merge_map m ON m.keep=c.c_id
          LEFT JOIN {customers} r ON r.c_w_id=c.c_w_id AND r.c_d_id=c.c_d_id AND r.c_id=m.remove
          WHERE c.c_w_id=%s AND c.c_d_id=%s AND NOT EXISTS(SELECT 1 FROM merge_map z WHERE z.remove=c.c_id)
          ''').format(customers=relation(refs['customer']))
        order_sql=SQL('''SELECT o.o_id,coalesce(m.keep,o.o_c_id) AS o_c_id FROM {orders} o
          LEFT JOIN merge_map m ON m.remove=o.o_c_id WHERE o.o_w_id=%s AND o.o_d_id=%s
          ''').format(orders=relation(refs['orders']))
    statement=SQL('''WITH {prefix}
      expected AS MATERIALIZED (
        SELECT * FROM unnest(%s::bigint[],%s::text[]) AS e(oid,entity)),
      required_info AS MATERIALIZED (
        SELECT * FROM unnest(%s::text[],%s::text[],%s::text[]) AS i(entity,field,val)),
      customers AS MATERIALIZED ({customer_sql}),
      orders AS MATERIALIZED ({order_sql}),
      order_audit AS (
        SELECT count(*) FILTER (WHERE c.c_id IS NULL OR
          (e.oid IS NOT NULL AND c.c_entity IS DISTINCT FROM e.entity))::bigint AS invalid_links,
          (SELECT count(*) FROM orders)::bigint AS retained_orders
        FROM orders o LEFT JOIN customers c ON c.c_id=o.o_c_id
        LEFT JOIN expected e ON e.oid=o.o_id),
      entity_counts AS (SELECT c_entity,count(*) AS n FROM customers
        WHERE c_entity=ANY(%s::text[]) GROUP BY c_entity)
      SELECT a.invalid_links,
        (SELECT coalesce(sum(greatest(n-1,0)),0)::bigint FROM entity_counts),
        (SELECT count(*) FROM required_info i WHERE NOT EXISTS
          (SELECT 1 FROM customers c WHERE c.c_entity=i.entity AND
           CASE WHEN i.field='c_email' THEN c.c_email ELSE c.c_phone END=i.val)),
        (SELECT count(*) FROM expected e WHERE NOT EXISTS
          (SELECT 1 FROM orders o WHERE o.o_id=e.oid)),
        (SELECT count(*) FROM customers),a.retained_orders FROM order_audit a
      ''').format(prefix=prefix,customer_sql=customer_sql,order_sql=order_sql)
    anchors=task.required_orders;info=task.required_info
    args=params+[[k for k,e in anchors],[e for k,e in anchors],
          [e for e,f,v in info],[f for e,f,v in info],[v for e,f,v in info],
          task.warehouse,task.district,task.warehouse,task.district,list(task.entities)]
    return dict(zip(METRICS,db.execute(statement,args).fetchone()))

def group_query(task):
    w=int(task.warehouse);d=int(task.district)
    return f'''SELECT c.c_id,c.c_entity,c.c_email,c.c_phone::text AS c_phone,count(o.o_id) AS order_count
      FROM customer c LEFT JOIN orders o ON c.c_w_id=o.o_w_id AND c.c_d_id=o.o_d_id AND c.c_id=o.o_c_id
      WHERE c.c_w_id={w} AND c.c_d_id={d} GROUP BY c.c_id,c.c_entity,c.c_email,c.c_phone ORDER BY c.c_id'''
