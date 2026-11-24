"""Finite relational evidence -> contract -> protected multi-table publication.

Scope: enumerated inventory dispatch plans, integer units/cents, complete task
scope dependencies. This is not a general SQL compiler. All supported writers
acquire the scope guard before touching child rows; triggers also advance the
dependency epochs for insert/delete/update, including empty-range phantoms.
"""
from dataclasses import asdict, dataclass, replace
import json
import time
import uuid

from . import relational_batch as q


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), default=str)


@dataclass(frozen=True)
class WriteIntent:
    branch: str
    # (fact primary key, units to dispatch); relative effect on current state.
    deductions: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class TaskContract:
    minimum_remaining: int = 3
    maximum_payment: int = 100000
    authorization: str = 'budget'
    owner: str = 'u1'
    selection_scope: str = 'enumerated_candidates'


@dataclass(frozen=True)
class BranchView:
    branch_id: str
    base_revision: tuple[int, int]
    private_revision: str


@dataclass(frozen=True)
class QueryEvidence:
    evidence_id: str
    task: str
    scope: str
    version: int
    dependencies: tuple[tuple[str, int, str], ...]
    branches: tuple[BranchView, ...]
    winner: str
    confirmation: int
    payload_json: str


@dataclass(frozen=True)
class PublicationReceipt:
    accepted: bool
    reason: str
    winner: str | None = None
    payment: int | None = None
    validation: str = 'none'
    validation_ms: float = 0
    lock_wait_ms: float = 0
    protected_ms: float = 0
    observed_version: int = -1


def setup(db):
    db.execute('CREATE SCHEMA proto; SET search_path TO proto')
    db.execute('''CREATE TABLE scopes(scope text PRIMARY KEY,version bigint NOT NULL DEFAULT 0,
      fact_epoch bigint NOT NULL DEFAULT 0,dim_epoch bigint NOT NULL DEFAULT 0,
      owner text NOT NULL DEFAULT 'u1',active bool NOT NULL DEFAULT true,
      confirmation bigint NOT NULL DEFAULT 1)''')
    db.execute('''CREATE TABLE facts(scope text REFERENCES scopes,key bigint,item int,qty bigint CHECK(qty>=0),
      amount bigint,note text DEFAULT 'original',PRIMARY KEY(scope,key))''')
    db.execute('''CREATE TABLE dims(scope text REFERENCES scopes,item int,cat int,price bigint CHECK(price>=0),PRIMARY KEY(scope,item))''')
    db.execute('''CREATE TABLE evidence(id text PRIMARY KEY,task text,scope text,payload jsonb NOT NULL,
      seal text NOT NULL,revoked bool NOT NULL DEFAULT false)''')
    db.execute('''CREATE TABLE orders(task text PRIMARY KEY,scope text,winner text,payment bigint,confirmation bigint)''')
    db.execute('''CREATE TABLE order_lines(task text REFERENCES orders,key bigint,units bigint,price bigint,PRIMARY KEY(task,key))''')
    db.execute('''CREATE TABLE receipts(task text PRIMARY KEY REFERENCES orders,scope text,winner text,payment bigint,
      evidence_id text REFERENCES evidence,validation text)''')
    # Epochs are invalidation tokens, not row-change counters. Transition
    # tables let a bulk statement advance each affected scope once, avoiding
    # N updates to the same guard for N inserted facts. All supported writers
    # still acquire the scope guard *before* touching child rows.
    db.execute('''CREATE FUNCTION reject_scope_migration() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF OLD.scope IS DISTINCT FROM NEW.scope THEN RAISE EXCEPTION 'scope migration unsupported'; END IF;
        RETURN NEW;
      END $$''')
    db.execute('''CREATE FUNCTION track_dependency_statement() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF TG_TABLE_NAME='facts' AND TG_OP='UPDATE' THEN
          UPDATE scopes s SET version=s.version+1,fact_epoch=s.fact_epoch+x.changed::int
          FROM (SELECT coalesce(n.scope,o.scope) scope,
            bool_or(n.key IS NULL OR o.key IS NULL OR
              (n.item,n.qty,n.amount) IS DISTINCT FROM (o.item,o.qty,o.amount)) changed
            FROM new_rows n FULL JOIN old_rows o USING(scope,key)
            GROUP BY coalesce(n.scope,o.scope)) x WHERE s.scope=x.scope;
        ELSIF TG_TABLE_NAME='facts' AND TG_OP='INSERT' THEN
          UPDATE scopes s SET version=s.version+1,fact_epoch=s.fact_epoch+1
          FROM (SELECT DISTINCT scope FROM new_rows) x WHERE s.scope=x.scope;
        ELSIF TG_TABLE_NAME='facts' THEN
          UPDATE scopes s SET version=s.version+1,fact_epoch=s.fact_epoch+1
          FROM (SELECT DISTINCT scope FROM old_rows) x WHERE s.scope=x.scope;
        ELSIF TG_OP='DELETE' THEN
          UPDATE scopes s SET version=s.version+1,dim_epoch=s.dim_epoch+1
          FROM (SELECT DISTINCT scope FROM old_rows) x WHERE s.scope=x.scope;
        ELSE
          UPDATE scopes s SET version=s.version+1,dim_epoch=s.dim_epoch+1
          FROM (SELECT DISTINCT scope FROM new_rows) x WHERE s.scope=x.scope;
        END IF;
        RETURN NULL;
      END $$''')
    for table in ('facts', 'dims'):
        db.execute(f'CREATE TRIGGER scope_identity BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION reject_scope_migration()')
        for operation,transition in (('INSERT','NEW TABLE AS new_rows'),('DELETE','OLD TABLE AS old_rows'),
                                    ('UPDATE','OLD TABLE AS old_rows NEW TABLE AS new_rows')):
            db.execute(f'CREATE TRIGGER epoch_{operation.lower()} AFTER {operation} ON {table} REFERENCING {transition} FOR EACH STATEMENT EXECUTE FUNCTION track_dependency_statement()')


def read_guard(db, scope, lock=False):
    suffix=' FOR SHARE' if lock=='share' else ' FOR UPDATE' if lock else ''
    row=db.execute('SELECT version,fact_epoch,dim_epoch,owner,active,confirmation FROM proto.scopes WHERE scope=%s'+suffix,(scope,)).fetchone()
    if row is None:
        raise ValueError('missing scope')
    return row


def _validate_input(contract, intents):
    if contract.authorization not in ('quote', 'budget') or contract.selection_scope!='enumerated_candidates':
        raise ValueError('unsupported contract')
    if contract.minimum_remaining<3 or contract.maximum_payment<0 or not intents:
        raise ValueError('invalid contract')
    if len({p.branch for p in intents})!=len(intents):
        raise ValueError('duplicate branch')
    for p in intents:
        if not p.deductions or len({key for key,_ in p.deductions})!=len(p.deductions) or any(units<=0 for _,units in p.deductions):
            raise ValueError('invalid write intent')


def private_dispatch_checks(facts, prices, contract, intents):
    """Exact private feasibility/score checks in O(base + private deductions).

    Supported intents only reduce existing quantities. They cannot repair a
    missing dimension or a base quantity already below the required minimum.
    Scores use the query's qty>=3 cut, independently of the task's minimum.
    Keep this reference algebra separate from the SQL sharing executor.
    """
    common_valid=all(row[2]>=contract.minimum_remaining and row[1] in prices for row in facts.values())
    common_score=sum(row[2]*prices.get(row[1],0) for row in facts.values() if row[2]>=3)
    feasible={};payments={};scores={};deltas=[]
    for c,intent in enumerate(intents):
        ok=common_valid;pay=0;score=common_score
        for key,units in intent.deductions:
            if key not in facts or facts[key][1] not in prices:
                ok=False;continue
            old=facts[key];row=list(old);row[2]-=units;price=prices[row[1]]
            pay+=units*price;ok=ok and row[2]>=contract.minimum_remaining
            score-=(old[2]*price if old[2]>=3 else 0)
            score+=(row[2]*price if row[2]>=3 else 0)
            deltas.append((c,*row))
        feasible[intent.branch]=ok and pay<=contract.maximum_payment
        payments[intent.branch]=pay;scores[c]=score
    return feasible,payments,scores,deltas


def evaluate(db, scope, contract, intents, engine='branchlab'):
    """One fixed input image; caller holds scope lock or repeatable-read snapshot.

    Shared q executor produces scores. Independent Python delta algebra
    checks feasibility and payment, not the measured P1 SQL benchmark path.
    """
    _validate_input(contract,intents)
    for t in ('qdelta','qdim','qfact'):
        db.execute(f'DROP TABLE IF EXISTS pg_temp.{t}')
    db.execute('CREATE TEMP TABLE qfact ON COMMIT DROP AS SELECT key,item,qty,amount FROM proto.facts WHERE scope=%s',(scope,))
    db.execute('ALTER TABLE qfact ADD PRIMARY KEY(key)')
    db.execute('CREATE TEMP TABLE qdim ON COMMIT DROP AS SELECT item,cat,price FROM proto.dims WHERE scope=%s',(scope,))
    db.execute('ALTER TABLE qdim ADD PRIMARY KEY(item)')
    db.execute('CREATE TEMP TABLE qdelta(candidate int,key bigint,item int,qty bigint,amount bigint,present bool,PRIMARY KEY(candidate,key)) ON COMMIT DROP')
    facts={r[0]:r for r in db.execute('SELECT key,item,qty,amount FROM qfact')}
    prices={r[0]:r[1] for r in db.execute('SELECT item,price FROM qdim')}
    feasible,payments,oracle_scores,deltas=private_dispatch_checks(facts,prices,contract,intents)
    for row in deltas:
        db.execute('INSERT INTO qdelta VALUES(%s,%s,%s,%s,%s,true)',row)
    for t in ('qfact','qdim','qdelta'):
        db.execute('ANALYZE '+t)
    q.freeze(db)
    rows,proof=q.evaluate(db,'join',len(intents),engine,revision=str(read_guard(db,scope)[:3]))
    scores={c:0 for c in range(len(intents))}
    for row in rows:
        scores[row[0]]+=row[5]
    if scores!=oracle_scores:
        raise AssertionError('relational/independent decision mismatch')
    eligible=[c for c,p in enumerate(intents) if feasible[p.branch]]
    winner=min(eligible,key=lambda c:(scores[c],intents[c].branch)) if eligible else None
    return dict(winner=None if winner is None else intents[winner].branch,
                values=[dict(branch=p.branch,score=scores[c],eligible=feasible[p.branch],payment=payments[p.branch]) for c,p in enumerate(intents)],
                result_digest=q.digest(rows),query_proof=proof)


def read_projection(db, scope):
    """Complete actual SELECT projections, including relation membership.

    A value-based OCC control, not semantic validation: any changed projected
    value or added/deleted row rejects. Notes are not read by this query.
    Publication holds the cooperative writer guard while comparing and writing.
    """
    return q.digest(dict(
        facts=list(db.execute('SELECT key,item,qty,amount FROM proto.facts WHERE scope=%s ORDER BY key',(scope,))),
        dims=list(db.execute('SELECT item,cat,price FROM proto.dims WHERE scope=%s ORDER BY item',(scope,)))))


def capture(db, scope, task, contract, intents, engine='branchlab', *, optimistic=False, hook=None, timings=None,
            lock_mode='exclusive',optimistic_isolation='repeatable_read',projection_validation=False):
    """Capture can commit before publication; proof is trusted-store bound."""
    if lock_mode not in ('exclusive','share','row_shared') or optimistic_isolation not in ('repeatable_read','serializable'):
        raise ValueError('unsupported capture protection')
    if optimistic and lock_mode=='row_shared':
        raise ValueError('row locks require a retained transaction')
    if optimistic:
        # Must be called before the transaction's first data read. Temp DDL
        # and evidence insertion are allowed, source reads share one MVCC image.
        db.execute('SET TRANSACTION ISOLATION LEVEL '+('SERIALIZABLE' if optimistic_isolation=='serializable' else 'REPEATABLE READ'))
    guard_tick=time.perf_counter()
    if lock_mode=='row_shared':
        from .row_2pl import snapshot_guard
        guard=snapshot_guard(db,scope,[key for intent in intents for key,_ in intent.deductions])
    else:
        guard=read_guard(db,scope,False if optimistic else 'share' if lock_mode=='share' else True)
    guard_end=time.perf_counter()
    if timings is not None:
        timings['capture_guard_acquired_at']=guard_end
        timings['capture_guard_ms']=(guard_end-guard_tick)*1000
    if hook:
        hook()
    if not guard[4] or guard[3]!=contract.owner:
        raise ValueError('invalid initial authorization')
    # Same supported dispatch semantics, without temporary relational views.
    # The legacy executor remains available for differential verification.
    result=fused_current(db,scope,contract,intents) if engine=='dispatch_fused' else evaluate(db,scope,contract,intents,engine)
    if result['winner'] is None:
        raise ValueError('no feasible candidate')
    dependencies=(('facts',guard[1],'complete scope including absent keys'),('dims',guard[2],'complete scope including absent items'))
    branches=tuple(BranchView(p.branch,(guard[1],guard[2]),q.digest(asdict(p))) for p in intents)
    payload=dict(protocol=1,task=task,scope=scope,version=guard[0],dependencies=dependencies,
                 branches=[asdict(b) for b in branches],contract=asdict(contract),intents=[asdict(p) for p in intents],
                 confirmation=guard[5],capture_xid=db.execute('SELECT txid_current()').fetchone()[0],capture_locked=not optimistic,
                 capture_lock_mode=None if optimistic else lock_mode,
                 capture_isolation=optimistic_isolation if optimistic else None,result=result)
    if projection_validation:
        payload['read_projection']=read_projection(db,scope)
    identifier=uuid.uuid4().hex;encoded=canonical(payload)
    db.execute('INSERT INTO proto.evidence(id,task,scope,payload,seal) VALUES(%s,%s,%s,%s::jsonb,%s)',(identifier,task,scope,encoded,q.digest(payload)))
    if timings is not None:
        timings.update(capture_guard_ms=(guard_end-guard_tick)*1000,
                       capture_protected_ms=0 if optimistic else (time.perf_counter()-guard_end)*1000)
    return QueryEvidence(identifier,task,scope,guard[0],dependencies,branches,result['winner'],guard[5],encoded)


def fused_current(db, scope, contract, intents):
    """Equivalent dispatch validation without rebuilding every private view.

    For feasible plans all quantities are >=3, so the full-view score is the
    common current valuation minus dispatch payment. The common term cancels
    in ranking. Check the whole-scope invariant once, then aggregate only the
    requested keys for every plan in one SQL statement. No general SQL claim.
    """
    _validate_input(contract,intents)
    params=[];parts=[]
    for intent in intents:
        for key,units in intent.deductions:
            parts.append('(%s::text,%s::bigint,%s::bigint)');params.extend((intent.branch,key,units))
    params.extend((contract.minimum_remaining,scope,scope,scope,contract.minimum_remaining,contract.maximum_payment))
    rows=db.execute('''WITH requested(branch,key,units) AS (VALUES '''+','.join(parts)+'''),
      common AS (SELECT coalesce(bool_and(f.qty IS NOT NULL AND f.qty>=%s AND d.item IS NOT NULL AND d.price IS NOT NULL),true) valid,
        coalesce(sum(CASE WHEN f.qty>=3 THEN f.qty*coalesce(d.price,0) ELSE 0 END),0) value
        FROM proto.facts f LEFT JOIN proto.dims d ON d.scope=f.scope AND d.item=f.item WHERE f.scope=%s),
      per_branch AS (SELECT r.branch,count(*) expected,count(f.key) found,min(f.qty-r.units) remaining,
        coalesce(sum(r.units*d.price),0) payment,
        coalesce(sum((CASE WHEN f.qty-r.units>=3 THEN (f.qty-r.units)*coalesce(d.price,0) ELSE 0 END)
          -(CASE WHEN f.qty>=3 THEN f.qty*coalesce(d.price,0) ELSE 0 END)),0) score_delta FROM requested r
        LEFT JOIN proto.facts f ON f.scope=%s AND f.key=r.key
        LEFT JOIN proto.dims d ON d.scope=%s AND d.item=f.item GROUP BY r.branch)
      SELECT branch,payment,common.value+score_delta score,
        common.valid AND found=expected AND remaining>=%s AND payment<=%s eligible
      FROM per_branch CROSS JOIN common ORDER BY branch''',params).fetchall()
    values=[dict(branch=b,payment=int(pay),score=int(score),eligible=bool(ok)) for b,pay,score,ok in rows]
    eligible=[v for v in values if v['eligible']]
    winner=min(eligible,key=lambda v:(v['score'],v['branch']))['branch'] if eligible else None
    return dict(winner=winner,values=values,result_digest=q.digest(rows),query_proof={'operator':'shared-invariant-and-intent-aggregation'})


def publish(db, evidence, method='branchlab', fail_after=None, hook=None, timings=None):
    """Return inside caller transaction; caller must COMMIT/ROLLBACK.

    Scope guard is retained from validation through all table effects. Unique
    task receipt means retries cannot replace an already published winner.
    """
    if method not in ('occ','projection_occ','query_result_occ','query_repair','2pl','2pl_shared','row_2pl','ssi','full','full_fused','branchlab','branchlab_fused'):
        raise ValueError(method)
    tick=time.perf_counter();cp=evidence;guard=read_guard(db,cp.scope,True)
    protected_start=time.perf_counter();wait_ms=(protected_start-tick)*1000
    if timings is not None:
        timings['publish_guard_acquired_at']=protected_start
        timings['publish_guard_wait_ms']=wait_ms
    def finish(receipt):
        return replace(receipt,lock_wait_ms=wait_ms,protected_ms=(time.perf_counter()-protected_start)*1000,
                       observed_version=guard[0])
    # Scope serialization alone does not protect a globally unique task ID
    # submitted concurrently against two different scopes.
    db.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,731))',(cp.task,))
    old=db.execute('SELECT winner,payment,scope FROM proto.receipts WHERE task=%s',(cp.task,)).fetchone()
    if old:
        return finish(PublicationReceipt(False,'already_published' if old[2]==cp.scope else 'task_scope_conflict',old[0],old[1]))
    stored=db.execute('SELECT payload,seal,revoked FROM proto.evidence WHERE id=%s FOR SHARE',(cp.evidence_id,)).fetchone()
    if stored is None:
        return finish(PublicationReceipt(False,'evidence_missing'))
    payload=json.loads(cp.payload_json)
    if stored[2]:
        return finish(PublicationReceipt(False,'confirmation_revoked'))
    if (canonical(stored[0])!=canonical(payload) or q.digest(payload)!=stored[1] or
        cp.task!=payload['task'] or cp.scope!=payload['scope'] or cp.version!=payload['version'] or
        cp.winner!=payload['result']['winner'] or cp.confirmation!=payload['confirmation'] or
        canonical(cp.dependencies)!=canonical(payload['dependencies']) or
        canonical([asdict(b) for b in cp.branches])!=canonical(payload['branches'])):
        return finish(PublicationReceipt(False,'evidence_binding_invalid'))
    contract=TaskContract(**payload['contract'])
    if not guard[4] or guard[3]!=contract.owner or guard[5]!=cp.confirmation:
        return finish(PublicationReceipt(False,'authorization_changed'))
    if method=='occ' and guard[0]!=cp.version:
        return finish(PublicationReceipt(False,'version_changed'))
    if method=='projection_occ':
        if not payload.get('read_projection'):
            return finish(PublicationReceipt(False,'projection_evidence_missing'))
        if read_projection(db,cp.scope)!=payload['read_projection']:
            return finish(PublicationReceipt(False,'read_projection_changed'))
    if method in ('2pl','2pl_shared','row_2pl') and (not payload['capture_locked'] or guard[0]!=cp.version
        or payload.get('capture_lock_mode','exclusive')!=({'2pl':'exclusive','2pl_shared':'share','row_2pl':'row_shared'}[method])
        or db.execute('SELECT txid_current()').fetchone()[0]!=payload['capture_xid']):
        return finish(PublicationReceipt(False,'2pl_lock_not_retained'))
    if method=='ssi' and (payload.get('capture_isolation')!='serializable'
        or db.execute('SHOW transaction_isolation').fetchone()[0]!='serializable'
        or db.execute('SELECT txid_current()').fetchone()[0]!=payload['capture_xid']):
        return finish(PublicationReceipt(False,'serializable_transaction_not_retained'))
    # Dependency names/ranges originate from this supported query adapter.
    expected=(('facts',guard[1],'complete scope including absent keys'),('dims',guard[2],'complete scope including absent items'))
    semantic_reuse=method in ('branchlab','branchlab_fused') and cp.dependencies==expected
    # OCC's unchanged version and strict 2PL's retained transaction already
    # establish freshness. Do not charge them redundant semantic SQL replay.
    repair_reuse=method=='query_repair' and cp.dependencies==expected
    reuse=semantic_reuse or repair_reuse or method in ('occ','projection_occ','2pl','2pl_shared','row_2pl','ssi')
    result=payload['result']
    if not reuse:
        intents=tuple(WriteIntent(p['branch'],tuple(tuple(x) for x in p['deductions'])) for p in payload['intents'])
        result=fused_current(db,cp.scope,contract,intents) if method in ('branchlab_fused','full_fused','query_result_occ') else evaluate(db,cp.scope,contract,intents)
    basis='dependency_reuse' if semantic_reuse else 'unchanged_query_closure' if repair_reuse else 'query_closure_reexecution' if method=='query_repair' else 'projection_equality' if method=='projection_occ' else 'version_proof_reuse' if method=='occ' else 'held_lock_reuse' if method=='2pl' else 'held_shared_lock_reuse' if method=='2pl_shared' else 'serializable_transaction_reuse' if method=='ssi' else 'fused_current_validation' if method in ('branchlab_fused','full_fused') else 'full_current_validation'
    if method=='row_2pl':
        basis='held_row_locks_reuse'
    if method=='query_result_occ':
        basis='query_result_equality'
        if canonical(result['values'])!=canonical(payload['result']['values']):
            return finish(PublicationReceipt(False,'query_result_changed',validation=basis))
    if result['winner']!=cp.winner:
        return finish(PublicationReceipt(False,'selection_or_goal_changed',validation=basis))
    current=next(v for v in result['values'] if v['branch']==cp.winner)
    original=next(v for v in payload['result']['values'] if v['branch']==cp.winner)
    if contract.authorization=='quote' and current['payment']!=original['payment']:
        return finish(PublicationReceipt(False,'quote_changed',validation=basis))
    if hook:
        hook()
    db.execute('INSERT INTO proto.orders VALUES(%s,%s,%s,%s,%s)',(cp.task,cp.scope,cp.winner,current['payment'],cp.confirmation))
    chosen=next(p for p in payload['intents'] if p['branch']==cp.winner)
    for i,(key,units) in enumerate(chosen['deductions']):
        row=db.execute('UPDATE proto.facts SET qty=qty-%s WHERE scope=%s AND key=%s AND qty-%s>=%s RETURNING item',
                       (units,cp.scope,key,units,contract.minimum_remaining)).fetchone()
        if row is None:
            raise RuntimeError('protected write precondition failed')
        price=db.execute('SELECT price FROM proto.dims WHERE scope=%s AND item=%s',(cp.scope,row[0])).fetchone()[0]
        db.execute('INSERT INTO proto.order_lines VALUES(%s,%s,%s,%s)',(cp.task,key,units,price))
        if fail_after==i:
            raise RuntimeError('injected partial publication failure')
    db.execute('INSERT INTO proto.receipts VALUES(%s,%s,%s,%s,%s,%s)',(cp.task,cp.scope,cp.winner,current['payment'],cp.evidence_id,basis))
    return finish(PublicationReceipt(True,'committed',cp.winner,current['payment'],basis,(time.perf_counter()-tick)*1000))


def execution_choice(shape, k, ratio):
    """Predeclared conservative rule, not fitted to the new evaluation set."""
    shared=shape in ('join','aggregate') and k>=8 and ratio<=.10
    return dict(algorithm='branchlab' if shared else 'independent',
                rule='v1: additive aggregate, K>=8, delta<=10%; otherwise independent',
                reason='amortized_sparse_aggregation' if shared else 'conservative_fallback')
