"""Evaluate a structured contract over the branch-tagged metric relation."""
from decimal import Decimal
from branchlab.workflow_contracts import Contract
from branchlab.branch_workspace import canonical

def select(db,metrics,contract):
    contract=Contract.parse(contract.record())
    operators={'eq':'=','lt':'<','le':'<=','gt':'>','ge':'>='}
    clauses=['(metrics->>%s) IS NOT NULL'];params=[canonical(metrics),contract.objective]
    for metric,op,value in contract.predicates:
        clauses.append('(metrics->>%s)::numeric '+operators[op]+' %s::numeric')
        params.extend((metric,str(Decimal(str(value)))))
    direction='ASC' if contract.direction=='min' else 'DESC'
    sql='''WITH candidates AS (SELECT key AS branch,value AS metrics FROM jsonb_each(%s::jsonb))
       SELECT branch FROM candidates WHERE '''+' AND '.join(clauses)+f''' ORDER BY (metrics->>%s)::numeric {direction},branch COLLATE "C" ASC LIMIT 1'''
    params.append(contract.objective)
    result=db.execute(sql,params).fetchone()
    return result[0] if result else None
