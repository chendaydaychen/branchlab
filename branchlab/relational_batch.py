"""Restricted integer-valued relational batch plans over sealed snapshots.

One public scan/join, grouped signed private contributions, explicit branch
identity. Not arbitrary SQL. No-Evidence is query-only and cannot publish.
"""
import hashlib
import json
import time
from decimal import Decimal


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,default=str).encode()).hexdigest()


def canonical_rows(rows):
    """PostgreSQL SUM(bigint) is Decimal; signed counts can be numeric too.

    All supported plans are integer-valued. Bind semantically equal results
    identically without truncating an unsupported fractional value.
    """
    def value(v):
        if isinstance(v,Decimal):
            if v!=v.to_integral_value():
                raise ValueError('fractional result outside integer plan domain')
            return int(v)
        return v
    return sorted(tuple(value(v) for v in row) for row in rows)


def overlay(c,source='qfact'):
    c=int(c)
    return f'''SELECT key,item,qty,amount FROM {source} f WHERE NOT EXISTS
      (SELECT 1 FROM qdelta d WHERE d.candidate={c} AND d.key=f.key)
      UNION ALL SELECT key,item,qty,amount FROM qdelta WHERE candidate={c} AND present'''


def plan(shape,c,view,threshold=3,joined=False):
    c,threshold=int(c),int(threshold)
    source=f'({view}) f' if joined else f'({view}) f LEFT JOIN qdim d ON f.item=d.item'
    cat='f.cat' if joined else 'd.cat'
    price='f.price' if joined else 'd.price'
    if shape=='filter':
        return f'SELECT {c} candidate,key,qty,amount FROM {source} WHERE qty>={threshold}'
    if shape=='topk':
        return f'SELECT {c} candidate,key,qty,amount FROM {source} WHERE qty>={threshold} ORDER BY amount DESC,key LIMIT 10'
    if shape=='aggregate':
        return f'''SELECT {c} candidate,0 cat,count(*) n,sum(qty) qty,sum(amount) amount,
            sum(amount) value FROM ({view}) f WHERE qty>={threshold}'''
    if shape=='join':
        return f'''SELECT {c} candidate,coalesce({cat},-1) cat,count(*) n,sum(qty) qty,
            sum(amount) amount,sum(qty*coalesce({price},0)) value FROM {source}
            WHERE qty>={threshold} GROUP BY coalesce({cat},-1)'''
    raise ValueError(shape)


def joined_overlay(c):
    return f'''SELECT key,item,qty,amount,cat,price FROM common f WHERE NOT EXISTS
      (SELECT 1 FROM qdelta d WHERE d.candidate={int(c)} AND d.key=f.key)
      UNION ALL SELECT x.key,x.item,x.qty,x.amount,d.cat,d.price FROM qdelta x
      LEFT JOIN qdim d ON x.item=d.item WHERE x.candidate={int(c)} AND x.present'''


def sql(shape,k,variant='branchlab',similar=False):
    k=int(k)
    if variant=='shared_topk':
        if shape!='topk' or k<1:
            raise ValueError('shared_topk requires topk and positive branches')
        # A branch can invalidate at most d base keys. Its best ten unchanged
        # rows therefore occur in the first 10+d eligible base rows. Rank the
        # common prefix once per predicate, remove touched keys, add all new
        # private rows, then take the exact branch top ten (including ties by
        # the unique key). No disjointness or update-only assumption required.
        candidates=','.join(f'({c},{3+c%3 if similar else 3})' for c in range(k))
        cuts=range(3,6) if similar else (3,)
        return f'''WITH candidates(candidate,cut) AS (VALUES {candidates}),
          counts AS MATERIALIZED (SELECT candidate,count(*) touched FROM qdelta GROUP BY candidate),
          bounds AS MATERIALIZED (SELECT c.*,coalesce(n.touched,0)+10 prefix
            FROM candidates c LEFT JOIN counts n USING(candidate)),
          cuts(cut) AS (VALUES {','.join('('+str(i)+')' for i in cuts)}),
          common AS MATERIALIZED (
            SELECT t.cut,f.*,row_number() OVER(PARTITION BY t.cut ORDER BY f.amount DESC,f.key) rank
            FROM cuts t CROSS JOIN LATERAL
              (SELECT key,qty,amount FROM qfact WHERE qty>=t.cut ORDER BY amount DESC,key
               LIMIT (SELECT max(prefix) FROM bounds)) f)
          SELECT b.candidate,r.key,r.qty,r.amount FROM bounds b CROSS JOIN LATERAL
            (SELECT key,qty,amount FROM
              (SELECT f.key,f.qty,f.amount FROM common f
                WHERE f.cut=b.cut AND f.rank<=b.prefix AND NOT EXISTS
                  (SELECT 1 FROM qdelta d WHERE d.candidate=b.candidate AND d.key=f.key)
               UNION ALL SELECT key,qty,amount FROM qdelta
                WHERE candidate=b.candidate AND present AND qty>=b.cut) merged
             ORDER BY amount DESC,key LIMIT 10) r'''
    if variant=='unified_no_share':
        return ' UNION ALL '.join('('+plan(shape,c,overlay(c),3+c%3 if similar else 3)+')' for c in range(k))
    common='SELECT f.*,d.cat,d.price FROM qfact f LEFT JOIN qdim d ON f.item=d.item'
    if variant=='no_shared_join':
        return 'WITH common AS MATERIALIZED (SELECT * FROM qfact) '+' UNION ALL '.join('('+plan(shape,c,overlay(c,'common'),3+c%3 if similar else 3)+')' for c in range(k))
    if variant not in ('branchlab','no_delta','no_evidence'):
        raise ValueError(variant)
    if variant=='no_delta' or shape in ('filter','topk'):
        return 'WITH common AS MATERIALIZED ('+common+') '+' UNION ALL '.join('('+plan(shape,c,joined_overlay(c),3+c%3 if similar else 3,True)+')' for c in range(k))
    # Aggregate common sufficient statistics once; replace touched rows using
    # signed contributions, preserving branch-specific predicate evaluation.
    category='coalesce(cat,-1)' if shape=='join' else '(0+0)'
    value='qty*coalesce(price,0)' if shape=='join' else 'amount'
    cuts=range(3,6) if similar else (3,)
    candidates=','.join(f'({c},{3+c%3 if similar else 3})' for c in range(k))
    final='''SELECT candidate,cat,sum(n),sum(qty),sum(amount),sum(value) FROM contributions
      GROUP BY candidate,cat HAVING sum(n)>0''' if shape=='join' else '''SELECT c.candidate,0,coalesce(sum(n),0),
      CASE WHEN sum(n)>0 THEN sum(qty) END,CASE WHEN sum(n)>0 THEN sum(amount) END,
      CASE WHEN sum(n)>0 THEN sum(value) END FROM candidates c LEFT JOIN contributions x USING(candidate) GROUP BY c.candidate'''
    return f'''WITH common AS MATERIALIZED ({common}),
      candidates(candidate,cut) AS (VALUES {candidates}),
      thresholds(cut) AS (VALUES {','.join('('+str(i)+')' for i in cuts)}),
      totals AS MATERIALIZED (SELECT cut,{category} cat,count(*) n,sum(qty) qty,sum(amount) amount,sum({value}) value
        FROM common CROSS JOIN thresholds WHERE qty>=cut GROUP BY cut,{category}),
      old AS (SELECT d.candidate,f.*,c.cut FROM qdelta d JOIN common f USING(key) JOIN candidates c USING(candidate)),
      new AS (SELECT x.candidate,x.key,x.item,x.qty,x.amount,d.cat,d.price,c.cut FROM qdelta x
        LEFT JOIN qdim d ON x.item=d.item JOIN candidates c USING(candidate) WHERE x.present),
      contributions AS (SELECT c.candidate,t.cat,t.n,t.qty,t.amount,t.value FROM candidates c JOIN totals t USING(cut)
        UNION ALL SELECT candidate,{category},-count(*),-sum(qty),-sum(amount),-sum({value}) FROM old WHERE qty>=cut GROUP BY candidate,{category}
        UNION ALL SELECT candidate,{category},count(*),sum(qty),sum(amount),sum({value}) FROM new WHERE qty>=cut GROUP BY candidate,{category})
      {final}'''


def independent(db,shape,k,similar=False,physical=False):
    rows=[]
    for c in range(k):
        view=f'SELECT * FROM physical_{c}' if physical else overlay(c)
        rows.extend(db.execute(plan(shape,c,view,3+c%3 if similar else 3)).fetchall())
    return canonical_rows(rows)


def evaluate(db,shape,k,variant,similar=False,revision=None):
    if variant=='independent':
        rows=independent(db,shape,k,similar);return rows,None
    query=sql(shape,k,variant,similar)
    rows=canonical_rows(db.execute(query).fetchall())
    proof=None
    if variant!='no_evidence':
        proof=dict(snapshot=revision,query=digest([shape,similar]),range='full qfact/qdim plus absent keys',
            consumers=[dict(branch=c,revision=digest([revision,c]),parents=['public_scan','bounded_topk'] if variant=='shared_topk' else ['public_scan','public_join'],predicate_cut=3+c%3 if similar else 3) for c in range(k)],
            result=digest(rows),publishable=True)
    return rows,proof


def freeze(db):
    db.execute('''CREATE OR REPLACE FUNCTION pg_temp.deny_relational_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
       BEGIN RAISE EXCEPTION 'sealed relational snapshot'; END $$''')
    for t in ('qfact','qdim','qdelta'):
        db.execute(f'CREATE TRIGGER sealed BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON {t} FOR EACH STATEMENT EXECUTE FUNCTION pg_temp.deny_relational_mutation()')


def evaluate_flight_scans(db,tables,requests,shared=True):
    """Typed complete-range flight filter; no Top-K truncation.

    Requests bind consumer, immutable view and predicate identity. Both paths
    overlay deletes/upserts before emitting ordered branch-tagged rows. Shared
    execution retains the predicate's immutable base match relation in SQL.
    """
    import re
    if any(not re.fullmatch(r'[a-z][a-z0-9_]*',t) for t in tables):raise ValueError('unsafe internal table name')
    base,delta,cache=tables
    payload=json.dumps(requests)
    args="""SELECT * FROM jsonb_to_recordset(%s::jsonb) AS r(
      consumer text,version text,query text,date text,origin text,destination text,leave_after text)"""
    predicate="""f.status='available' AND (r.origin IS NULL OR f.origin=r.origin)
      AND (r.destination IS NULL OR f.destination=r.destination)
      AND (r.leave_after IS NULL OR f.departure>=r.leave_after)"""
    common=f'''SELECT r.consumer,r.version,f.key,f.ordinal,f.payload FROM requests r
      JOIN {cache} c ON c.query=r.query JOIN {base} f ON f.date=c.date AND f.key=c.key''' if shared else f'''SELECT r.consumer,r.version,f.key,f.ordinal,f.payload
      FROM requests r JOIN {base} f ON f.date=r.date WHERE {predicate}'''
    query=f'''WITH requests AS MATERIALIZED ({args}),
      common AS MATERIALIZED ({common}),
      results AS (
        SELECT c.consumer,c.key,c.ordinal,c.payload FROM common c WHERE NOT EXISTS
          (SELECT 1 FROM {delta} d WHERE d.version=c.version AND d.key=c.key)
        UNION ALL
        SELECT r.consumer,f.key,f.ordinal,f.payload FROM requests r
          JOIN {delta} f ON f.version=r.version WHERE f.present AND {predicate})
      SELECT consumer,key,payload FROM results ORDER BY consumer,ordinal,key'''
    rows=db.execute(query,(payload,)).fetchall()
    return rows,dict(query='complete-flight-filter-v1',range='date-scoped flights including absent matches',
        consumers=[dict(consumer=r['consumer'],version=r['version'],predicate=r['query']) for r in requests],
        result=digest(rows),publishable=True)
