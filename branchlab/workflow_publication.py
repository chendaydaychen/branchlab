"""OCC then semantic revalidation and atomic intent replay for registered SQL.

The trusted DB stores the candidate histories and confirmed contract. All
registered mainline writers take the same scope row; current reevaluation,
selection, replay, verification and receipt insertion retain that protection.
This is a conservative full supported-query revalidation fallback, not a claim
that changed aggregates can be proven valid without recomputation.
"""
from branchlab.branch_workspace import Workspace,TABLES,qualify,digest,canonical
from branchlab.workflow_contracts import Contract


def setup(db):
    db.execute('CREATE SCHEMA IF NOT EXISTS wf_control')
    db.execute('CREATE TABLE IF NOT EXISTS wf_control.scopes(scope text PRIMARY KEY,version bigint NOT NULL DEFAULT 0)')
    db.execute('CREATE TABLE IF NOT EXISTS wf_control.checkpoints(task text PRIMARY KEY,scope text NOT NULL,document jsonb NOT NULL,active boolean NOT NULL DEFAULT true)')
    db.execute('CREATE TABLE IF NOT EXISTS wf_control.receipts(task text PRIMARY KEY,winner text NOT NULL,document jsonb NOT NULL)')


def seal(db,task,scope,version,contract,histories,selected,evidence,observed,dependency_guard=None,metric_guards=None):
    document=dict(task=task,scope=scope,version=version,contract=contract.record(),
        histories=histories,selected=selected,evidence=evidence,
        confirmation=digest(contract.record()),observed_metrics=observed)
    if dependency_guard is not None:document['dependency_guard']=dependency_guard
    if metric_guards is not None:document['metric_guards']=metric_guards
    document['binding']=digest(document)
    db.execute('INSERT INTO wf_control.checkpoints(task,scope,document) VALUES(%s,%s,%s::jsonb)',(task,scope,canonical(document)))
    return document


def publish(db,task,method,current_refs,metric_function,workload,schema):
    if method not in ('occ','2pl','branchlab','full_revalidation','shared_occ','shared_2pl'):raise ValueError(method)
    cp=db.execute('SELECT document,active FROM wf_control.checkpoints WHERE task=%s FOR UPDATE',(task,)).fetchone()
    if cp is None:return dict(published=False,reason='checkpoint_missing')
    cp,active=cp
    scope=cp['scope']
    version=db.execute('SELECT version FROM wf_control.scopes WHERE scope=%s FOR UPDATE',(scope,)).fetchone()[0]
    prior=db.execute('SELECT winner,document FROM wf_control.receipts WHERE task=%s',(task,)).fetchone()
    if prior:return dict(published=False,reason='already_published',winner=prior[0])
    if not active:return dict(published=False,reason='confirmation_revoked')
    if cp['binding']!=digest({k:v for k,v in cp.items() if k!='binding'}):return dict(published=False,reason='evidence_tampered')
    c=Contract.parse(cp['contract'])
    if cp['confirmation']!=digest(c.record()):return dict(published=False,reason='contract_unconfirmed')
    changed=version!=cp['version']
    if changed and method in ('occ','shared_occ'):return dict(published=False,reason='occ_version_changed')
    if changed and method in ('2pl','shared_2pl'):raise AssertionError('2PL lock continuity broken')
    # Explicit conservative candidate replay. Private replay NEVER produces a
    # public receipt or mainline success. Read from current under scope lock.
    ws=None
    guard_reused=False
    dirty=None
    validation_queries=0
    if changed and method=='branchlab' and cp.get('metric_guards'):
        from branchlab.workflow_dependencies import capture
        dirty=[];checks={};capture_cache={}
        for name,metrics in cp['metric_guards'].items():
            for metric,record in metrics.items():
                guard=record['guard'];key=digest(guard['manifest'])
                if key not in checks:checks[key]=capture(db,current_refs,(),guard['manifest'],cache=capture_cache)
                if checks[key]!=guard:dirty.append((name,metric,record['query']))
        guard_reused=not dirty
    elif changed and method=='branchlab' and cp.get('dependency_guard'):
        from branchlab.workflow_dependencies import capture
        guard=cp['dependency_guard']
        guard_reused=capture(db,current_refs,(),guard['manifest'])==guard
    if changed and not guard_reused:
        ws=Workspace(db,schema,current_refs,'cow',True)
        names=list(cp['histories']) if dirty is None else sorted({n for n,_,_ in dirty})
        for name in names:ws.fork(name,statements=cp['histories'][name])
        if dirty is None:
            current=metric_function(ws,names,workload)
            validation_queries=ws.metrics['physical_queries']
        else:
            current={n:dict(v) for n,v in cp['observed_metrics'].items()}
            values=ws.evaluate_many([(n,q) for n,m,q in dirty])
            for (n,m,q),value in zip(dirty,values):current[n][m]=value[0]['value']
            validation_queries=ws.metrics['physical_queries']
    else:current=cp['observed_metrics']
    diagnostics=dict(reevaluated_candidates=len(ws.branches)-1 if ws else 0,
        reevaluated_metrics=len(dirty) if dirty is not None else sum(len(v) for v in current.values()) if ws else 0,
        validation_queries=validation_queries,
        reused_metrics=sum(len(v) for v in current.values())-(len(dirty) if dirty is not None else sum(len(v) for v in current.values()) if ws else 0))
    selected=c.select(current)
    if selected is None:
        if ws:ws.close()
        return dict(published=False,reason='task_constraints_failed',current_metrics=current,version_changed=changed,**diagnostics)
    if selected!=cp['selected']:
        if ws:ws.close()
        return dict(published=False,reason='selection_changed',current_winner=selected,current_metrics=current,version_changed=changed,**diagnostics)
    # Replay only the confirmed winner's authorized program, not stale rows.
    for stmt in cp['histories'][selected]:db.execute(qualify(stmt,current_refs))
    actual=Workspace.__new__(Workspace)
    # Metric evaluator expects a sealed branch mapping; use the actual schema.
    from branchlab.branch_workspace import Branch
    actual.db=db;actual.reuse=False;actual.cache={};actual.metrics=dict(logical_queries=0,cache_hits=0,physical_queries=0,query_ms=0)
    actual.branches={selected:Branch(selected,current_refs,tuple(cp['histories'][selected]))}
    verified=metric_function(actual,[selected],workload)[selected]
    if verified!=current[selected] or not c.accepts(verified):raise AssertionError('published state differs from validated private replay')
    receipt=dict(winner=selected,metrics=verified,version_changed=changed,
        contract=c.record(),binding=cp['binding'],validation=('dependency_guard_reuse' if guard_reused else 'selective_revalidation' if dirty is not None else 'semantic_revalidation') if changed else 'version_match_evidence_reuse',**diagnostics)
    db.execute('INSERT INTO wf_control.receipts VALUES(%s,%s,%s::jsonb)',(task,selected,canonical(receipt)))
    db.execute('UPDATE wf_control.scopes SET version=version+1 WHERE scope=%s',(scope,))
    if ws:ws.close()
    return dict(published=True,reason='committed',current_metrics=current,**receipt)
