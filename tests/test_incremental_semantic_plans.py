"""Real staged repairs. Full and validated use the same deterministic provider."""
from uuid import uuid4

from branchlab.final_commit import repair_to_commit
from branchlab.graph_generations import LogicalTransaction
from branchlab.physical_graph import PhysicalGraph
from branchlab.semantic_plans import capture_initial_plans, protocol
from test_effective_data_sets import db
from test_conflict_validation import concurrent


from examples.semantic_plans import independent as oracle


def test_independent(db, concurrent):
    schema = "p_" + uuid4().hex
    db.execute(f"CREATE SCHEMA {schema}")
    config = {k: protocol("test", independent=True) for k in ("pruning", "svn", "reuse")}
    opts = dict(pruning=oracle, svn=oracle, reuse=oracle, plan_protocol=config, plan_origin="stub")
    try:
        g = PhysicalGraph(db, uuid4().hex, staged=True)
        internal = []
        for i in range(2):
            table = f"{schema}.t{i}"
            db.execute(f"CREATE TABLE {table}(id int primary key,n numeric,note text)")
            db.execute(f"INSERT INTO {table} VALUES (1,1.00,'é')")
            g.register(table)
            q = g.read(f"q{i}", table)
            internal.append(q)
            g.invoke_llm(f"m{i}", lambda _: {"id": 1}, "project", inputs=[q, q])
        g.seal()
        capture_initial_plans(g, task="project", internal_sql_ids=internal, **opts)
        tx = LogicalTransaction.adopt(g, task="project")
        concurrent.execute(f"UPDATE {schema}.t0 SET n=2")
        out = repair_to_commit(tx, lambda _, ctx: {"id": 1},
                               plan_update="validated", **opts)
        prep = out["preparations"][0]
        assert out["status"] == "COMMITTED", prep.get("error")
        phases = prep["rounds"][0]["plan_update_stats"]["phases"]
        assert len(phases) == 2
        for phase in phases:
            for item in phase["families"].values():
                assert item["kept"] == ["m1"] and item["needed"] == ["m0"], item
    finally:
        db.execute(f"DROP SCHEMA {schema} CASCADE")

