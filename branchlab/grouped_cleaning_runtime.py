"""Confirmed grouped NULL-imputation with current-state validation/publication.

Registered operation only. No arbitrary SQL or model-supplied executable code.
Initial valid order-weighted district means define the immutable reference.
All scoped writers must participate in repair_runtime's scope-lock/journal.
"""
from decimal import Decimal
from branchlab.branch_workspace import canonical,digest
from branchlab.workflow_contracts import Contract
from branchlab.registered_evaluation import GroupedCleaning,evaluate_in_transaction
from branchlab.relational_decision import select
from branchlab import repair_runtime as r


def setup(db):
    r.setup(db)
    db.execute('''CREATE TABLE IF NOT EXISTS wf_control.cleaning_checkpoints(
        task text PRIMARY KEY,scope text NOT NULL,document jsonb NOT NULL,active boolean NOT NULL DEFAULT true)''')
    db.execute('''CREATE TABLE IF NOT EXISTS wf_control.cleaning_receipts(
        task text PRIMARY KEY,winner text NOT NULL,document jsonb NOT NULL)''')


def intent(warehouse,plans,contract,revision=0):
    if type(warehouse) is not int or warehouse<1:raise ValueError('invalid warehouse')
    if type(revision) is not int or revision<0:raise ValueError('invalid confirmation revision')
    names=[p[0] for p in plans]
    if not names or len(set(names))!=len(names) or any(not isinstance(n,str) or not n for n in names):raise ValueError('candidate names')
    for name,fills in plans:GroupedCleaning.validate(fills)
    if contract.workload!='grouped_cleaning':raise ValueError('wrong contract workload')
    allowed={'nulls','retained_orders','mean_deviation'}
    if contract.objective not in allowed or any(m not in allowed for m,o,v in contract.predicates):raise ValueError('unsupported cleaning metric')
    return dict(warehouse=warehouse,revision=revision,plans=[dict(name=n,fills={str(d):str(Decimal(v)) for d,v in f.items()}) for n,f in plans],
        contract=contract.record(),reference='initial_valid_order_weighted_district_mean',write_scope='fill current NULLs only')


def decode_plans(cp):
    return [(p['name'],{int(d):v for d,v in p['fills'].items()}) for p in cp['intent']['plans']]


def encode_rows(rows):return [[d,n,missing,str(total)] for d,n,missing,total in rows]
def decode_rows(rows):return [(int(d),int(n),int(m),Decimal(total)) for d,n,m,total in rows]


def metrics(rows,reference):
    deviations=[]
    for district,count,missing,total in rows:
        if count==0:continue
        ref=reference.get(str(district))
        if ref is None:return dict(nulls=sum(x[2] for x in rows),retained_orders=sum(x[1] for x in rows),mean_deviation=None)
        original=Decimal(ref)
        deviations.append(abs(total/Decimal(count)-original)/max(abs(original),Decimal(1)))
    return dict(nulls=sum(x[2] for x in rows),retained_orders=sum(x[1] for x in rows),
                mean_deviation=float(max(deviations,default=Decimal(0))))


def corrected(base,plans):
    return {name:[(d,n,0 if d in fills else missing,total+Decimal(fills[d])*missing if d in fills else total)
                  for d,n,missing,total in base] for name,fills in plans}


def prepare(db,task_id,scope,refs,warehouse,plans,contract,confirmed_intent,mode='shared',policy=None,locked=False):
    from psycopg.pq import TransactionStatus
    if db.info.transaction_status!=TransactionStatus.IDLE:raise ValueError('fresh transaction required')
    revision=confirmed_intent.get('revision',0) if isinstance(confirmed_intent,dict) else 0
    proposal=intent(warehouse,plans,contract,revision)
    if canonical(confirmed_intent)!=canonical(proposal):return dict(prepared=False,reason='confirmation_required')
    if not locked:db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
    version=db.execute('SELECT version FROM wf_control.scopes WHERE scope=%s'+(' FOR UPDATE' if locked else ''),(scope,)).fetchone()[0]
    db.execute(f'LOCK TABLE {refs["customer"]},{refs["orders"]} IN ROW SHARE MODE')
    op=GroupedCleaning(refs,warehouse);base=db.execute(op.aggregate()).fetchall()
    reference={str(d):str(total/Decimal(n-missing)) for d,n,missing,total in base if n>missing}
    previous=db.execute('SELECT document FROM wf_control.cleaning_checkpoints WHERE task=%s',(task_id,)).fetchone()
    if previous:
        old=previous[0]
        if old['scope']!=scope or old['intent']['warehouse']!=warehouse or old['relations']!=r.source_relations(db,refs):
            raise ValueError('logical task scope changed')
        # Reconfirmation/replanning must not silently redefine "initial mean".
        reference=old['reference']
        if revision!=old['intent']['revision']+1:return dict(prepared=False,reason='fresh_confirmation_required')
    elif revision!=0:return dict(prepared=False,reason='invalid_confirmation_revision')
    observed,execution=evaluate_in_transaction(db,op,plans,mode,policy,version)
    evaluated={n:metrics(rows,reference) for n,rows in observed.items()}
    winner=select(db,evaluated,contract)
    if winner!=contract.select(evaluated):raise AssertionError('selection mismatch')
    if winner is None:return dict(prepared=False,reason='task_constraints_failed',metrics=evaluated)
    cp=dict(scope=scope,intent=proposal,version=version,cursor=r.cursor(db,scope),reference=reference,
        base=encode_rows(base),observed=evaluated,selected=winner,execution=execution,
        relations=r.source_relations(db,refs),schema=r.schema_signature(db,refs),
        transaction=db.execute('SELECT pg_current_xact_id()::text').fetchone()[0] if locked else None)
    cp['binding']=digest(cp)
    if db.execute('SELECT 1 FROM wf_control.cleaning_receipts WHERE task=%s',(task_id,)).fetchone():
        return dict(prepared=False,reason='already_published')
    db.execute('''INSERT INTO wf_control.cleaning_checkpoints VALUES(%s,%s,%s::jsonb,true)
       ON CONFLICT(task) DO UPDATE SET scope=EXCLUDED.scope,document=EXCLUDED.document,active=true''',(task_id,scope,canonical(cp)))
    return dict(prepared=True,checkpoint=cp)


def publish(db,task_id,refs,method='branchlab',admission_gate=None):
    if method not in ('branchlab','full_revalidation','occ','2pl'):raise ValueError(method)
    row=db.execute('SELECT document,active FROM wf_control.cleaning_checkpoints WHERE task=%s FOR UPDATE',(task_id,)).fetchone()
    if row is None:return dict(published=False,reason='checkpoint_missing')
    cp,active=row
    if digest({k:v for k,v in cp.items() if k!='binding'})!=cp['binding']:return dict(published=False,reason='evidence_tampered')
    if r.source_relations(db,refs)!=cp['relations']:return dict(published=False,reason='wrong_database_scope')
    if db.execute('SHOW transaction_isolation').fetchone()[0]!='read committed':
        return dict(published=False,reason='current_state_transaction_required')
    version=db.execute('SELECT version FROM wf_control.scopes WHERE scope=%s FOR UPDATE',(cp['scope'],)).fetchone()[0]
    prior=db.execute('SELECT winner FROM wf_control.cleaning_receipts WHERE task=%s',(task_id,)).fetchone()
    if prior:return dict(published=False,reason='already_published',winner=prior[0])
    if not active:return dict(published=False,reason='confirmation_revoked')
    db.execute(f'LOCK TABLE {refs["customer"]},{refs["orders"]} IN ROW SHARE MODE')
    if r.source_relations(db,refs)!=cp['relations']:return dict(published=False,reason='source_relation_replaced')
    if r.schema_signature(db,refs)!=cp['schema']:return dict(published=False,reason='schema_requires_replan')
    changed=version!=cp['version']
    if method=='2pl' and (cp['transaction']!=db.execute('SELECT pg_current_xact_id()::text').fetchone()[0] or changed):
        return dict(published=False,reason='2pl_transaction_ended')
    if method=='occ' and changed:return dict(published=False,reason='occ_version_changed')
    warehouse=cp['intent']['warehouse'];op=GroupedCleaning(refs,warehouse);plans=decode_plans(cp)
    contract=Contract.parse(cp['intent']['contract']);base=decode_rows(cp['base'])
    dirty=set();ignored=0;fallback=False
    if changed:
        events=r.changes(db,cp['scope'],cp['cursor'])
        floor=db.execute('SELECT pruned_before FROM wf_control.repair_heads WHERE scope=%s',(cp['scope'],)).fetchone()[0]
        fallback=not events or floor>cp['cursor'] or any('__truncate__' in e['columns'] for e in events)
        deps={'customer':{'c_w_id','c_d_id','c_id','c_balance'},'orders':{'o_w_id','o_d_id','o_id','o_c_id'}}
        for event in events:
            if not set(event['columns'])&deps.get(event['table'],set()):ignored+=1;continue
            prefix='c' if event['table']=='customer' else 'o'
            for value in (event['old'],event['new']):
                if value and value.get(prefix+'_w_id')==warehouse:dirty.add(value[prefix+'_d_id'])
        if method=='full_revalidation' or fallback:
            values=op.sql(db,plans)
        elif dirty:
            sql=op.aggregate().replace(' GROUP BY',' AND c.c_d_id=ANY(%s) GROUP BY',1)
            replacement=db.execute(sql,(sorted(dirty),)).fetchall()
            base=[row for row in base if row[0] not in dirty]+replacement
            values=corrected(base,plans)
        else:values=None
        current=cp['observed'] if values is None else {n:metrics(rows,cp['reference']) for n,rows in values.items()}
    else:current=cp['observed']
    selected=select(db,current,contract)
    if selected!=contract.select(current):raise AssertionError('current selection mismatch')
    diagnostics=dict(version_changed=changed,dirty_districts=sorted(dirty),ignored_events=ignored,full_fallback=fallback)
    # Optional trusted admission framework. It observes the same protected
    # current evaluation, and cannot bypass the common publication checks.
    # No external side effect or independent store commit belongs in this hook.
    if admission_gate is not None:
        verdict=admission_gate(dict(task=task_id,contract=contract.record(),metrics=current,
            selected=selected,expected=cp['selected'],validation_version=version))
        if not isinstance(verdict,dict) or type(verdict.get('ok')) is not bool:
            raise ValueError('admission gate must return a boolean ok verdict')
        diagnostics['admission']=verdict
        if not verdict['ok']:return dict(published=False,reason='admission_rejected',metrics=current,**diagnostics)
    if selected is None:return dict(published=False,reason='task_constraints_failed',metrics=current,**diagnostics)
    if selected!=cp['selected']:return dict(published=False,reason='selection_changed',current_winner=selected,metrics=current,**diagnostics)
    fills=dict(plans)[selected]
    for district,value in fills.items():
        db.execute(f'UPDATE {refs["customer"]} SET c_balance=%s WHERE c_w_id=%s AND c_d_id=%s AND c_balance IS NULL',
                   (Decimal(value),warehouse,district))
    # Independent actual SQL aggregate; never declare success from cached data.
    actual=metrics(db.execute(op.aggregate()).fetchall(),cp['reference'])
    if actual!=current[selected] or not contract.accepts(actual):raise AssertionError('actual cleaning audit failed')
    receipt=dict(winner=selected,metrics=actual,snapshot_version=cp['version'],validation_version=version,**diagnostics)
    db.execute('INSERT INTO wf_control.cleaning_receipts VALUES(%s,%s,%s::jsonb)',(task_id,selected,canonical(receipt)))
    return dict(published=True,reason='committed',**receipt)
