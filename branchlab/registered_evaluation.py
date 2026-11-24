"""Costed batch evaluation for explicitly registered hypothetical operators.

The policy is calibrated off-line, never runs both paths to choose a winner.
It is not a general SQL optimizer and does not change publication semantics.
"""
import time
from decimal import Decimal


class LinearPolicy:
    def __init__(self, coefficients):
        self.coefficients=coefficients

    @staticmethod
    def features(stats,k):
        n=stats['rows']/1000
        return [1.0,n,float(k),n*k,stats.get('touched',0)*k/1000]

    def choose(self,stats,k):
        x=self.features(stats,k)
        estimates={m:sum(a*b for a,b in zip(c,x)) for m,c in self.coefficients.items()}
        # Require a clear predicted saving to pay for shared-state construction.
        return ('shared' if estimates['shared']*1.5<estimates['sql'] else 'sql'),estimates

    @classmethod
    def fit(cls,rows):
        # Nonnegative coordinate descent: no numerical/scientific dependency.
        result={}
        for method in ('sql','shared'):
            points=[r for r in rows if r['path']==method]
            xs=[cls.features(r['stats'],r['k']) for r in points]
            ys=[r['ms'] for r in points];c=[0.0]*5
            pred=[0.0]*len(ys)
            for _ in range(1500):
                for j in range(5):
                    denom=sum(x[j]**2 for x in xs)
                    if not denom:continue
                    updated=max(0,sum(x[j]*(y-p+c[j]*x[j]) for x,y,p in zip(xs,ys,pred))/denom)
                    change=updated-c[j];c[j]=updated
                    pred=[p+change*x[j] for p,x in zip(pred,xs)]
            result[method]=c
        return cls(result)


def evaluate_batch(db,operator,plans,mode='auto',policy=None):
    if mode not in ('sql','shared','auto'):raise ValueError(mode)
    if mode=='auto' and policy is None:raise ValueError('auto needs a frozen calibration policy')
    from psycopg.pq import TransactionStatus
    if db.info.transaction_status!=TransactionStatus.IDLE:
        raise ValueError('batch evaluation requires a fresh transaction')
    if not plans:raise ValueError('empty candidate batch')
    started=time.perf_counter();estimates=None;stats=None
    db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
    snapshot=db.execute('SELECT pg_current_snapshot()::text').fetchone()[0]
    values,info=evaluate_in_transaction(db,operator,plans,mode,policy,snapshot)
    info['total_ms']=(time.perf_counter()-started)*1000
    return values,info


def evaluate_in_transaction(db,operator,plans,mode='auto',policy=None,snapshot=None):
    """Use an enclosing runtime's already protected snapshot, without committing."""
    if mode not in ('sql','shared','auto'):raise ValueError(mode)
    if mode=='auto' and policy is None:raise ValueError('auto needs a frozen calibration policy')
    if not plans:raise ValueError('empty candidate batch')
    started=time.perf_counter();estimates=None;stats=None
    if mode=='auto':
        stats=operator.statistics(db,plans)
        path,estimates=policy.choose(stats,len(plans))
    else:path=mode
    planning_ms=(time.perf_counter()-started)*1000
    values=operator.shared(db,plans) if path=='shared' else operator.sql(db,plans)
    return values,dict(path=path,planning_ms=planning_ms,total_ms=(time.perf_counter()-started)*1000,
                       estimated_ms=estimates,stats=stats,operator=operator.name,
                       evidence=operator.evidence(snapshot,plans))


class RepairGrouped:
    name='registered_customer_merge_grouped_join'
    def __init__(self,refs,task):self.refs=refs;self.task=task
    def evidence(self,snapshot,plans):
        from branchlab.repair_query import evidence
        return dict(snapshot=snapshot,relations=self.refs,
                    candidates={p.name:evidence(p,self.task,None) for p in plans},publish_certificate=False)
    def statistics(self,db,plans):
        w=int(self.task.warehouse);d=int(self.task.district)
        n=db.execute(f'SELECT count(*) FROM {self.refs["orders"]} WHERE o_w_id={w} AND o_d_id={d}').fetchone()[0]
        # Registered disjoint merges affect a fraction of customer associations.
        touched=n*max(len(p.merges) for p in plans)/100
        return dict(rows=n,touched=touched)
    def statements(self,plan):
        w=int(self.task.warehouse);d=int(self.task.district);c=self.refs['customer'];o=self.refs['orders']
        for m in plan.merges:
            if m.preserve:
                yield f"UPDATE {c} k SET c_email=coalesce(nullif(k.c_email,''),nullif(r.c_email,'')),c_phone=coalesce(nullif(k.c_phone,''),nullif(r.c_phone,'')) FROM {c} r WHERE k.c_w_id={w} AND k.c_d_id={d} AND k.c_id={int(m.keep)} AND r.c_w_id={w} AND r.c_d_id={d} AND r.c_id={int(m.remove)}"
            yield f'UPDATE {o} SET o_c_id={int(m.keep)} WHERE o_w_id={w} AND o_d_id={d} AND o_c_id={int(m.remove)}'
            yield f'DELETE FROM {c} WHERE c_w_id={w} AND c_d_id={d} AND c_id={int(m.remove)}'
    def sql(self,db,plans):
        c=self.refs['customer'];o=self.refs['orders'];w=int(self.task.warehouse);d=int(self.task.district)
        query=f'''SELECT c.c_id,c.c_entity,count(o.o_id) FROM {c} c JOIN {o} o
          ON c.c_w_id=o.o_w_id AND c.c_d_id=o.o_d_id AND c.c_id=o.o_c_id
          WHERE c.c_w_id={w} AND c.c_d_id={d} GROUP BY c.c_id,c.c_entity ORDER BY c.c_id'''
        values={}
        for plan in plans:
            db.execute('SAVEPOINT evaluation_candidate')
            try:
                for statement in self.statements(plan):db.execute(statement)
                values[plan.name]=db.execute(query).fetchall()
            finally:
                db.execute('ROLLBACK TO SAVEPOINT evaluation_candidate');db.execute('RELEASE SAVEPOINT evaluation_candidate')
        return values
    def shared(self,db,plans):
        from branchlab.repair_query import read_index
        index=read_index(db,self.refs,self.task)
        return {p.name:[(r['c_id'],r['c_entity'],r['order_count']) for r in index.grouped(p) if r['order_count']>0] for p in plans}


class RepairMetrics(RepairGrouped):
    """Full six-metric adapter; runtime already needs the index as evidence.

    Its policy must be calibrated for these six metrics, not grouped COUNT.
    Index construction remains a common checkpoint cost in both paths.
    """
    name='registered_customer_merge_six_metrics'
    def __init__(self,refs,task,index):
        super().__init__(refs,task);self.index=index
    def statistics(self,db,plans):
        return dict(rows=len(self.index.orders),touched=max(sum(len(self.index.by_customer[m.remove]) for m in p.merges) for p in plans))
    def shared(self,db,plans):return {p.name:self.index.evaluate(p) for p in plans}
    def sql(self,db,plans):
        from branchlab.branch_workspace import Workspace,Branch
        from branchlab.repair_query import audit_with_relational_references
        ws=Workspace.__new__(Workspace);ws.db=db;ws.reuse=False;ws.cache={}
        ws.metrics=dict(logical_queries=0,physical_queries=0,cache_hits=0,query_ms=0)
        values={}
        for p in plans:
            db.execute('SAVEPOINT evaluation_candidate')
            try:
                for statement in self.statements(p):db.execute(statement)
                ws.branches={p.name:Branch(p.name,self.refs,())}
                values[p.name]=audit_with_relational_references(ws,p.name,self.task)
            finally:
                db.execute('ROLLBACK TO SAVEPOINT evaluation_candidate');db.execute('RELEASE SAVEPOINT evaluation_candidate')
        return values


class RepairMetricsLogical(RepairMetrics):
    """Six-metric SQL baseline on logical candidate views, without trial DML."""
    name='registered_customer_merge_six_metrics_logical'
    def sql(self,db,plans):
        from branchlab.repair_query import audit_fused
        values={}
        for p in plans:
            self.task.validate(p,self.index)
            values[p.name]=audit_fused(db,self.refs,self.task,p)
        return values


class GroupedCleaning:
    """NULL imputation, customer/orders join, order-weighted district metrics.

    Plan: (name, {district: exact decimal fill}). Fill affects NULLs only.
    Shared sufficient statistics retain the NULL partition's join multiplicity.
    Snapshot membership and c_balance/o_c_id are read dependencies; evaluation
    evidence alone is not a publication certificate.
    """
    name='registered_grouped_imputation_join'
    def __init__(self,refs,warehouse=1):self.refs=refs;self.warehouse=int(warehouse)
    def statistics(self,db,plans):
        n=db.execute(f'SELECT count(*) FROM {self.refs["orders"]} WHERE o_w_id={self.warehouse}').fetchone()[0]
        # Conservative estimate: NULL fraction among customers, one SQL query.
        f=db.execute(f'SELECT count(*) FILTER(WHERE c_balance IS NULL)::float/greatest(count(*),1) FROM {self.refs["customer"]} WHERE c_w_id={self.warehouse}').fetchone()[0]
        return dict(rows=n,touched=n*f)
    def aggregate(self):
        return f'''SELECT c.c_d_id,count(o.o_id),count(o.o_id) FILTER(WHERE c.c_balance IS NULL),
          coalesce(sum(c.c_balance) FILTER(WHERE c.c_balance IS NOT NULL),0)
          FROM {self.refs['customer']} c JOIN {self.refs['orders']} o
          ON c.c_w_id=o.o_w_id AND c.c_d_id=o.o_d_id AND c.c_id=o.o_c_id
          WHERE c.c_w_id={self.warehouse} GROUP BY c.c_d_id ORDER BY c.c_d_id'''
    def sql(self,db,plans):
        values={}
        for name,fills in plans:
            self.validate(fills)
            db.execute('SAVEPOINT evaluation_candidate')
            try:
                for district,value in fills.items():
                    db.execute(f'UPDATE {self.refs["customer"]} SET c_balance=%s WHERE c_w_id=%s AND c_d_id=%s AND c_balance IS NULL',(Decimal(value),self.warehouse,int(district)))
                values[name]=db.execute(self.aggregate()).fetchall()
            finally:
                db.execute('ROLLBACK TO SAVEPOINT evaluation_candidate');db.execute('RELEASE SAVEPOINT evaluation_candidate')
        return values
    def shared(self,db,plans):
        parts=db.execute(self.aggregate()).fetchall();values={}
        for name,fills in plans:
            self.validate(fills)
            values[name]=[(d,n,0 if d in fills else missing,total+Decimal(fills[d])*missing if d in fills else total) for d,n,missing,total in parts]
        return values
    @staticmethod
    def validate(fills):
        for district,value in fills.items():
            if not isinstance(district,int) or district<1:raise ValueError('invalid district')
            number=Decimal(value)
            if not number.is_finite() or abs(number)>=Decimal('10000000000') or number!=number.quantize(Decimal('.01')):
                raise ValueError('fill must fit exact numeric(12,2) without rounding')
    def evidence(self,snapshot,plans):
        return dict(operator=self.name,snapshot=snapshot,branches=[name for name,_ in plans],
                    dependencies=dict(customer=['c_w_id','c_d_id','c_id','c_balance'],orders=['o_w_id','o_d_id','o_c_id','o_id']),
                    membership='all warehouse rows including inserts',publish_certificate=False)
