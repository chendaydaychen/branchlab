"""Real external commits and fresh RR rounds on independent order histories.

The example owns transaction boundaries. G0's INSERT is already real, and its
write obligations remain unresolved. Nothing here authorizes publication.
"""
import json
import os

import psycopg

from examples.semantic_nodes import run as run_svn


SCENARIOS=[
    ("noncore brand",[("servers","brand='Changed'","id='A'")]),
    ("price within budget",[("servers","price=9000","id='A'")]),
    ("price over budget",[("servers","price=12000","id='A'")]),
    ("price boundary",[("servers","price=10000","id='A'")]),
    ("memory too small",[("servers","memory=32","id='A'")]),
    ("memory boundary",[("servers","memory=64","id='A'")]),
    ("two inputs S3 true",[("servers","weight=20","id='A'"),("logistics","max_weight=25","id='X'")]),
    ("two inputs S3 false",[("servers","weight=35","id='A'"),("logistics","max_weight=25","id='X'")]),
    ("unchanged capacity still read",[("servers","weight=20","id='A'")]),
    ("S3 true with residual",[("servers","weight=20","id='A'"),("logistics","max_weight=25","id='Y'")]),
    ("A deleted",[("servers",None,"id='A'")]),
    ("same value update",[("servers","price=price","id='A'")]),
]


def run(db, *, propagate=False, scenarios=None, unfiltered=False):
    if not db.autocommit or db.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        raise ValueError("example requires its own idle autocommit connection")
    cases=[]
    for label,changes in SCENARIOS if scenarios is None else scenarios:
        def inspect(g):
            g.build_semantic_graph(); db.commit()
            before=(g.snapshot(),g.core_graph(),g.effective_read_set(),g.semantic_nodes(),g.semantic_graph())
            records={n["event"]:n["record"] for n in before[0]["nodes"] if n["event"]}
            oids={"servers":records["Q1"]["logical_dependencies"][0]["table_id"],
                  "logistics":records["Q2"]["logical_dependencies"][0]["table_id"],
                  "orders":records["Q3"]["logical_dependencies"][0]["table_id"]}
            tables={k:db.execute("SELECT %s::oid::regclass::text",(oid,)).fetchone()[0] for k,oid in oids.items()}
            def business_rows():
                return {k:db.execute(f"SELECT to_jsonb(t) FROM {table} t ORDER BY to_jsonb(t)::text").fetchall() for k,table in tables.items()}
            with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as other:
                with other.transaction():
                    for table,assignment,predicate in changes:
                        if assignment is None: other.execute(f"DELETE FROM {tables[table]} WHERE {predicate}")
                        else: other.execute(f"UPDATE {tables[table]} SET {assignment} WHERE {predicate}")
            updated=business_rows()
            db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
            try: report=g.propagate_invalidations() if propagate else g.validate_conflicts()
            finally: db.execute("ROLLBACK")
            unchanged=before==(g.snapshot(),g.core_graph(),g.effective_read_set(),g.semantic_nodes(),g.semantic_graph())
            assert unchanged and business_rows()==updated
            cases.append(dict(scenario=label,external_changes=changes,report=report,
                              historical_graphs_unchanged=unchanged,validation_business_data_unchanged=True))
        run_svn(db,on_installed=inspect,server_predicates=[] if unfiltered else None)
    return dict(method="independent real order graph per scenario; external committed changes then fresh read-write RR; no commit authority",cases=cases)


if __name__=="__main__":
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db:
        print(json.dumps(run(db),ensure_ascii=False,indent=2))
