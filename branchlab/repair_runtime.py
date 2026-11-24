"""Evidence-driven repair publication with transactional OLD/NEW journaling.

Row writers acquire the scope in a BEFORE STATEMENT trigger. Verification and
intent recompilation retain this protection until atomic publication. This is
registered relational repair, not arbitrary SQL/agent program synthesis.
"""
from branchlab.branch_workspace import Workspace,Branch,TABLES,digest,canonical,qualify
from branchlab.workflow_contracts import Contract
from branchlab.repair_model import RepairTask,RepairPlan,compile_plan,METRICS
from branchlab.repair_query import read_index,RepairIndex,evidence,oracle,choose_execution
from branchlab import workflow_publication as legacy
from branchlab.relational_decision import select as relational_select

def setup(db):
    legacy.setup(db)
    db.execute('CREATE TABLE IF NOT EXISTS wf_control.repair_heads(scope text PRIMARY KEY,pruned_before bigint NOT NULL DEFAULT 0)')
    db.execute('''CREATE TABLE IF NOT EXISTS wf_control.repair_changes(id bigserial PRIMARY KEY,scope text NOT NULL,
       relation text NOT NULL,old_row jsonb,new_row jsonb,columns text[] NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS repair_changes_scope_id ON wf_control.repair_changes(scope,id)')
    db.execute('''CREATE TABLE IF NOT EXISTS wf_control.repair_checkpoints(task text PRIMARY KEY,scope text NOT NULL,
       revision int NOT NULL,document jsonb NOT NULL,active boolean NOT NULL DEFAULT true)''')
    db.execute('''CREATE TABLE IF NOT EXISTS wf_control.repair_history(task text,revision int,document jsonb NOT NULL,
       PRIMARY KEY(task,revision))''')
    db.execute('CREATE TABLE IF NOT EXISTS wf_control.repair_receipts(task text PRIMARY KEY,winner text NOT NULL,document jsonb NOT NULL)')
    db.execute('''CREATE OR REPLACE FUNCTION wf_control.repair_lock() RETURNS trigger LANGUAGE plpgsql AS $$
       BEGIN PERFORM version FROM wf_control.scopes WHERE scope=TG_ARGV[0] FOR UPDATE;
       IF NOT FOUND THEN RAISE EXCEPTION 'unregistered repair scope'; END IF; RETURN NULL; END $$''')
    db.execute('''CREATE OR REPLACE FUNCTION wf_control.repair_log() RETURNS trigger LANGUAGE plpgsql AS $$
       DECLARE a jsonb; b jsonb; changed text[];
       BEGIN
       a=CASE WHEN TG_OP='INSERT' THEN NULL ELSE to_jsonb(OLD) END;
       b=CASE WHEN TG_OP='DELETE' THEN NULL ELSE to_jsonb(NEW) END;
       SELECT coalesce(array_agg(key ORDER BY key),'{}'::text[]) INTO changed
         FROM jsonb_object_keys(coalesce(a,'{}') || coalesce(b,'{}')) key
         WHERE a->key IS DISTINCT FROM b->key;
       INSERT INTO wf_control.repair_changes(scope,relation,old_row,new_row,columns)
         VALUES(TG_ARGV[0],TG_ARGV[1],a,b,changed);
       UPDATE wf_control.scopes SET version=version+1 WHERE scope=TG_ARGV[0]; RETURN NULL; END $$''')
    db.execute('''CREATE OR REPLACE FUNCTION wf_control.repair_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
       BEGIN INSERT INTO wf_control.repair_changes(scope,relation,columns) VALUES(TG_ARGV[0],TG_ARGV[1],ARRAY['__truncate__']);
       UPDATE wf_control.scopes SET version=version+1 WHERE scope=TG_ARGV[0]; RETURN NULL; END $$''')

def install_tracking(db,scope,refs):
    from psycopg.sql import Literal
    db.execute('INSERT INTO wf_control.repair_heads(scope) VALUES(%s)',(scope,))
    for table in ('customer','orders'):
        args=Literal(scope).as_string(db)+','+Literal(table).as_string(db)
        db.execute(f'CREATE TRIGGER repair_scope_lock BEFORE INSERT OR UPDATE OR DELETE ON {refs[table]} FOR EACH STATEMENT EXECUTE FUNCTION wf_control.repair_lock({args})')
        db.execute(f'CREATE TRIGGER repair_row_log AFTER INSERT OR UPDATE OR DELETE ON {refs[table]} FOR EACH ROW EXECUTE FUNCTION wf_control.repair_log({args})')
        db.execute(f'CREATE TRIGGER repair_truncate_lock BEFORE TRUNCATE ON {refs[table]} FOR EACH STATEMENT EXECUTE FUNCTION wf_control.repair_lock({args})')
        db.execute(f'CREATE TRIGGER repair_truncate_log AFTER TRUNCATE ON {refs[table]} FOR EACH STATEMENT EXECUTE FUNCTION wf_control.repair_truncate({args})')

def schema_signature(db,refs):
    return digest({t:db.execute('SELECT attname,format_type(atttypid,atttypmod) FROM pg_attribute WHERE attrelid=%s::regclass AND attnum>0 AND NOT attisdropped ORDER BY attnum',(refs[t],)).fetchall() for t in ('customer','orders')})

def required_schema(db,refs):
    from branchlab.repair_query import CUSTOMER_COLS,ORDER_COLS
    return {t:[row for row in db.execute('SELECT attname,format_type(atttypid,atttypmod) FROM pg_attribute WHERE attrelid=%s::regclass AND attnum>0 AND NOT attisdropped ORDER BY attnum',(refs[t],)).fetchall() if row[0] in cols]
            for t,cols in (('customer',CUSTOMER_COLS),('orders',ORDER_COLS))}

def source_relations(db,refs):
    return {t:dict(name=refs[t],oid=db.execute('SELECT %s::regclass::oid',(refs[t],)).fetchone()[0]) for t in ('customer','orders')}

def cursor(db,scope):
    return db.execute('SELECT coalesce(max(id),0) FROM wf_control.repair_changes WHERE scope=%s',(scope,)).fetchone()[0]

def changes(db,scope,since):
    return [dict(id=i,table=t,old=a,new=b,columns=cols) for i,t,a,b,cols in db.execute('SELECT id,relation,old_row,new_row,columns FROM wf_control.repair_changes WHERE scope=%s AND id>%s ORDER BY id',(scope,since)).fetchall()]

def prune(db,scope,through):
    db.execute('SELECT version FROM wf_control.scopes WHERE scope=%s FOR UPDATE',(scope,)).fetchone()
    db.execute('DELETE FROM wf_control.repair_changes WHERE scope=%s AND id<=%s',(scope,through))
    db.execute('UPDATE wf_control.repair_heads SET pruned_before=greatest(pruned_before,%s) WHERE scope=%s',(through,scope))

def prepare(db,task_id,scope,refs,task,plans,contract,schema,mode='auto',expected_winner=None,workflow_state=None,isolation='snapshot',snapshot_hook=None,execution_policy=None,evaluation_backend='legacy'):
    if mode not in ('auto','shared','independent'):raise ValueError(mode)
    if evaluation_backend not in ('legacy','logical'):raise ValueError(evaluation_backend)
    if not plans or len({p.name for p in plans})!=len(plans):raise ValueError('candidate names must be unique')
    from psycopg.pq import TransactionStatus
    if isolation not in ('snapshot','serializable','locked'):raise ValueError(isolation)
    if db.info.transaction_status!=TransactionStatus.IDLE:raise ValueError('prepare requires a fresh transaction')
    if isolation in ('snapshot','serializable'):
        db.execute('SET TRANSACTION ISOLATION LEVEL '+('SERIALIZABLE' if isolation=='serializable' else 'REPEATABLE READ'))
        db.execute(f'LOCK TABLE {refs["customer"]},{refs["orders"]} IN ROW SHARE MODE')
        version=db.execute('SELECT version FROM wf_control.scopes WHERE scope=%s',(scope,)).fetchone()[0]
    else:
        version=db.execute('SELECT version FROM wf_control.scopes WHERE scope=%s FOR UPDATE',(scope,)).fetchone()[0]
        db.execute(f'LOCK TABLE {refs["customer"]},{refs["orders"]} IN ROW SHARE MODE')
    index=read_index(db,refs,task);at=cursor(db,scope)
    if snapshot_hook is not None:snapshot_hook()
    if execution_policy is not None or evaluation_backend=='logical':
        from branchlab.registered_evaluation import RepairMetrics,RepairMetricsLogical,evaluate_in_transaction
        operator=RepairMetricsLogical if evaluation_backend=='logical' else RepairMetrics
        if execution_policy is not None and execution_policy.get('operator')!=operator.name:raise ValueError('policy calibrated for another operator')
        from branchlab.registered_evaluation import LinearPolicy
        policy=LinearPolicy(execution_policy['coefficients']) if execution_policy is not None else None
        observed,costs=evaluate_in_transaction(db,operator(refs,task,index),plans,
            'sql' if mode=='independent' else mode,policy,version)
        costs['selected']='independent' if costs['path']=='sql' else 'shared'
    else:costs=choose_execution(db,refs,task,plans,index) if mode=='auto' else dict(selected=mode)
    execution=costs['selected'];programs={};bindings={}
    for plan in plans:programs[plan.name],bindings[plan.name]=compile_plan(task,plan,index)
    ws=None
    if execution_policy is not None or evaluation_backend=='logical':pass  # Already evaluated in the same protected transaction.
    elif execution=='independent':
        ws=Workspace(db,schema,refs,'cow',False)
        for plan in plans:ws.fork(plan.name,statements=programs[plan.name])
        observed=oracle(ws,[p.name for p in plans],task)
    else:observed={p.name:index.evaluate(p) for p in plans}
    winner=relational_select(db,observed,contract)
    if winner!=contract.select(observed):raise AssertionError('relational candidate selection mismatch')
    if ws:ws.close()
    if winner is None:return dict(prepared=False,reason='task_constraints_failed',metrics=observed)
    if expected_winner is not None and winner!=expected_winner:return dict(prepared=False,reason='selection_changed',metrics=observed)
    from branchlab.repair_session import RepairSession
    session=RepairSession(index,version,at)
    for plan in plans:
        session.propose(plan);session.record_evaluation(plan.name,observed[plan.name])
    workflow=session.freeze(contract)
    workflow['evidence'][workflow['decision']]['backend']='postgresql_metric_relation'
    if workflow_state is not None:
        from copy import deepcopy
        if workflow_state['version']!=version or workflow_state['cursor']!=at:raise ValueError('workflow base version is stale')
        states=workflow_state['states'];active=workflow_state['active']
        archived={name:states[node]['plan'] for name,node in active.items()}
        if archived!={p.name:p.record() for p in plans}:raise ValueError('workflow candidate membership changed')
        if any(states[node]['metrics']!=observed[name] for name,node in active.items()):raise ValueError('workflow evaluation stale')
        if workflow_state['selected']!=winner:raise ValueError('workflow decision stale')
        old_nodes=deepcopy(workflow_state['evidence'])
        old_nodes.update({key:node for key,node in workflow['evidence'].items() if 'dependencies' in node})
        workflow=deepcopy(workflow_state);workflow['evidence']=old_nodes
        # The frozen decision node remains connected to its exact versioned
        # evaluations; authoritative data dependencies are rebuilt from the
        # registered operator, never accepted from external metadata.
    workflow['evidence'][workflow['decision']]['backend']='postgresql_metric_relation'
    nodes=workflow['evidence']
    previous=db.execute('SELECT revision FROM wf_control.repair_checkpoints WHERE task=%s',(task_id,)).fetchone()
    revision=previous[0]+1 if previous else 0
    document=dict(task=task_id,scope=scope,version=version,cursor=at,revision=revision,goal=task.record(),
        contract=contract.record(),confirmation=digest([task.record(),contract.record(),[p.record() for p in plans]]),
        plans=[p.record() for p in plans],programs=programs,bindings=bindings,selected=winner,observed=observed,
        index=index.record(),evidence=nodes,workflow=workflow,schema=schema_signature(db,refs),required_schema=required_schema(db,refs),execution=execution,costs=costs,snapshot_isolation=isolation,
        snapshot_transaction=db.execute('SELECT pg_current_xact_id()::text').fetchone()[0] if isolation=='serializable' else None,
        source_relations=source_relations(db,refs))
    document['binding']=digest(document)
    # Send and parse one canonical checkpoint payload, preserving both durable
    # history and current head in the same transaction.
    db.execute('''WITH saved AS (
        INSERT INTO wf_control.repair_history VALUES(%s,%s,%s::jsonb) RETURNING document)
        INSERT INTO wf_control.repair_checkpoints(task,scope,revision,document)
        SELECT %s,%s,%s,document FROM saved
        ON CONFLICT(task) DO UPDATE SET revision=EXCLUDED.revision,document=EXCLUDED.document''',
        (task_id,revision,canonical(document),task_id,scope,revision))
    return dict(prepared=True,checkpoint=document)

def publish(db,task_id,method,refs,schema,profile=None,audit_mode='fused'):
    """Publish with optional wall-time diagnostics; auditing is never skipped.

    Transaction commit is the caller's responsibility and is not timed here.
    Rejected and exceptional paths also expose their completed phases.
    """
    import time
    if audit_mode not in ('relations','values','fused'):raise ValueError(audit_mode)
    started=last=time.perf_counter()
    if profile is not None:profile.clear()
    def mark(name):
        nonlocal last
        now=time.perf_counter()
        if profile is not None:profile[name]=profile.get(name,0)+(now-last)*1000
        last=now
    try:
        return _publish(db,task_id,method,refs,schema,mark,audit_mode)
    finally:
        mark('return_or_rejection')
        if profile is not None:profile['total_ms']=(time.perf_counter()-started)*1000


def _publish(db,task_id,method,refs,schema,mark,audit_mode):
    if method not in ('occ','projection_occ','ssi','2pl','full_revalidation','shared_full_revalidation','branchlab'):raise ValueError(method)
    row=db.execute('SELECT document,active FROM wf_control.repair_checkpoints WHERE task=%s FOR UPDATE',(task_id,)).fetchone()
    if row is None:return dict(published=False,reason='checkpoint_missing')
    cp,active=row
    mark('checkpoint_fetch_decode')
    if method=='ssi':
        if db.execute('SHOW transaction_isolation').fetchone()[0]!='serializable':raise ValueError('SSI requires a continuous serializable transaction')
        if cp.get('snapshot_isolation')!='serializable' or cp.get('snapshot_transaction')!=db.execute('SELECT pg_current_xact_id()::text').fetchone()[0]:
            return dict(published=False,reason='ssi_transaction_ended')
        # Native SSI experiment uses untracked mainline relations: no coarse
        # journal/version trigger is imposed on this baseline. Its correctness
        # comes from the continuous PG transaction, not post-snapshot tolerance.
        version=db.execute('SELECT version FROM wf_control.scopes WHERE scope=%s',(cp['scope'],)).fetchone()[0]
    else:
        version=db.execute('SELECT version FROM wf_control.scopes WHERE scope=%s FOR UPDATE',(cp['scope'],)).fetchone()[0]
    mark('scope_lock')
    prior=db.execute('SELECT winner FROM wf_control.repair_receipts WHERE task=%s',(task_id,)).fetchone()
    if prior:return dict(published=False,reason='already_published',winner=prior[0])
    if not active:return dict(published=False,reason='confirmation_revoked')
    if cp['binding']!=digest({k:v for k,v in cp.items() if k!='binding'}):return dict(published=False,reason='evidence_tampered')
    task=RepairTask.parse(cp['goal']);contract=Contract.parse(cp['contract']);plans=[RepairPlan.parse(p) for p in cp['plans']]
    if cp['confirmation']!=digest([task.record(),contract.record(),[p.record() for p in plans]]):return dict(published=False,reason='unconfirmed_intent')
    if {t:refs[t] for t in ('customer','orders')}!={t:v['name'] for t,v in cp['source_relations'].items()}:return dict(published=False,reason='wrong_database_scope')
    if source_relations(db,refs)!=cp['source_relations']:return dict(published=False,reason='source_relation_replaced')
    # Hold relation locks as well as the scope so DDL cannot race validation.
    db.execute(f'LOCK TABLE {refs["customer"]},{refs["orders"]} IN ROW SHARE MODE')
    schema_changed=schema_signature(db,refs)!=cp['schema'];changed=version!=cp['version'] or schema_changed
    if changed and method=='occ':return dict(published=False,reason='occ_version_changed')
    if changed and method=='2pl':raise AssertionError('2PL continuity broken')
    if digest(required_schema(db,refs))!=digest(cp['required_schema']):return dict(published=False,reason='schema_requires_replan')
    mark('binding_catalog_guards')
    if changed and method=='projection_occ':
        # Exact equality of the registered query's projected inputs, including
        # membership/phantoms. No task-predicate tolerance or delta replay.
        from branchlab.repair_query import dependency_projection
        before=RepairIndex.parse(cp['index'],task)
        fresh=read_index(db,refs,task)
        if dependency_projection(before)!=dependency_projection(fresh):
            return dict(published=False,reason='occ_dependency_changed',base_join_reads=1)
    mark('projection_check')
    dirty=set();stats=dict(journal_events=0,applied_events=0,ignored_events=0);base_reads=0
    index=None;current={n:dict(v) for n,v in cp['observed'].items()}
    mark('index_restore')
    full=False
    if changed:
        if method=='branchlab':
            floor=db.execute('SELECT pruned_before FROM wf_control.repair_heads WHERE scope=%s',(cp['scope'],)).fetchone()[0]
            events=changes(db,cp['scope'],cp['cursor'])
            full=schema_changed or floor>cp['cursor'] or not events or any('__truncate__' in e['columns'] for e in events)
            if not full:
                deps=cp['evidence']['shared_customer_order_join']['dependencies']
                from branchlab.repair_query import relevant_event
                if any(relevant_event(e,task,deps) for e in events):
                    index=RepairIndex.parse(cp['index'],task)
                    dirty,stats=index.patch(events,deps)
                else:stats=dict(journal_events=len(events),applied_events=0,ignored_events=len(events))
        elif method=='projection_occ':
            # Equality already established; the old evaluation is reusable.
            pass
        else:full=True
        if full:index=read_index(db,refs,task);dirty=set(METRICS);base_reads=1
    mark('refresh_or_delta')
    ws=None;invalid={};new_bindings={};programs={}
    unchanged_inputs=index is None
    if unchanged_inputs:
        # Reuse only integrity-bound compiler output from this checkpoint,
        # after proving the registered input footprint unchanged. Current
        # relation/catalog/confirmation guards and final SQL audit still run.
        programs=cp['programs'];new_bindings=cp['bindings']
    else:
        for plan in plans:
            try:programs[plan.name],new_bindings[plan.name]=compile_plan(task,plan,index)
            except ValueError as error:invalid[plan.name]=str(error);current[plan.name]={m:None for m in METRICS}
    valid=[p for p in plans if p.name not in invalid]
    mark('compile_intents')
    if dirty:
        if method=='shared_full_revalidation' or (method=='branchlab' and full):
            for plan in valid:current[plan.name]=index.evaluate(plan)
        elif method=='full_revalidation' or full:
            ws=Workspace(db,schema,refs,'cow',False)
            for plan in valid:ws.fork(plan.name,statements=programs[plan.name])
            checked=oracle(ws,[p.name for p in valid],task)
            current.update(checked)
        else:
            for plan in valid:current[plan.name].update(index.evaluate(plan,dirty))
    mark('reevaluate')
    selected=relational_select(db,current,contract)
    if selected!=contract.select(current):raise AssertionError('relational current selection mismatch')
    count=len(valid)*len(dirty)
    diagnostics=dict(base_join_reads=base_reads,recomputed_metrics=count,reused_metrics=len(plans)*len(METRICS)-count,
                     full_fallback=full,invalid_candidates=invalid,version_changed=changed,
                     reused_compiled_intents=len(plans) if unchanged_inputs else 0,**stats)
    if ws:ws.close()
    if selected is None:return dict(published=False,reason='task_constraints_failed',metrics=current,**diagnostics)
    if selected!=cp['selected']:return dict(published=False,reason='selection_changed',metrics=current,current_winner=selected,**diagnostics)
    mark('select_and_cleanup')
    # Same authorised merge policy, recompiled against current order keys.
    # No new customer ID may be deleted without a new confirmation.
    for sql in programs[selected]:db.execute(qualify(sql,refs))
    mark('apply_writes')
    actual=Workspace.__new__(Workspace);actual.db=db;actual.reuse=False;actual.cache={}
    actual.metrics=dict(logical_queries=0,physical_queries=0,cache_hits=0,query_ms=0)
    actual.branches={selected:Branch(selected,refs,tuple(programs[selected]))}
    if audit_mode=='fused':
        from branchlab.repair_query import audit_fused
        verified=audit_fused(db,refs,task)
    elif audit_mode=='relations':
        from branchlab.repair_query import audit_with_relational_references
        verified=audit_with_relational_references(actual,selected,task)
    else:verified=oracle(actual,[selected],task)[selected]
    if verified!=current[selected] or not contract.accepts(verified):raise AssertionError('actual publication differs from current validated result')
    mark('independent_actual_audit')
    added=sorted(set(new_bindings[selected]['order_keys'])-set(cp['bindings'][selected]['order_keys']))
    receipt=dict(winner=selected,metrics=verified,selected_metrics=current,revision=cp['revision'],
        intent=new_bindings[selected]['intent'],program_before=cp['bindings'][selected]['program'],
        program_after=new_bindings[selected]['program'],new_order_keys=added,
        snapshot_version=cp['version'],validation_version=version,**diagnostics)
    db.execute('INSERT INTO wf_control.repair_receipts VALUES(%s,%s,%s::jsonb)',(task_id,selected,canonical(receipt)))
    mark('receipt')
    return dict(published=True,reason='committed',**receipt)
