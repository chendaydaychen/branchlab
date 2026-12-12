"""Protocol-level tests in addition to the paired publication oracle."""
import os

import psycopg
import pytest

from benchmarks.incremental_semantic_plans import providers
from branchlab.final_commit import repair_to_commit
from branchlab.graph_generations import LogicalTransaction
from branchlab.semantic_plans import capture_initial_plans, protocol
from examples.semantic_plans import independent
from test_effective_data_sets import db
from test_conflict_validation import concurrent
from test_incremental_semantic_plans import fresh
from test_private_write_set import freeze


@pytest.mark.parametrize("change", ["config", "legacy", "scale", "nonmatch", "empty", "missing", "after_ready"])
def test_protocol_boundary(db, concurrent, fresh, change):
    g, schema, ids = fresh
    opts = providers(independent)
    if change == "legacy":
        freeze(g)
    else:
        if change == "empty":
            def empty(view):
                result = independent(view)
                result["plan"]["contracts"] = []
                return result
            opts["reuse"] = empty
        capture_initial_plans(g, task="task", internal_sql_ids=ids, **opts)
    tx = LogicalTransaction.adopt(g, task="task")
    concurrent.execute(f"UPDATE {schema}.signal SET v=2")
    if change == "config":
        opts["plan_protocol"]["svn"] = protocol("new", independent=True)
    if change == "scale":
        concurrent.execute(f"UPDATE {schema}.items0 SET n=n::numeric(24,3) WHERE id=1")
    if change == "nonmatch":
        concurrent.execute(f"UPDATE {schema}.items0 SET note='outside result' WHERE id=2")
    if change == "missing":
        opts["reuse"] = None
    if change == "after_ready":
        def late(plan):
            if plan["steps"][0]["event"] == "signal":
                concurrent.execute(f"UPDATE {schema}.signal SET v=3 WHERE v=2")
        opts["after_ready"] = late

    out = repair_to_commit(tx, lambda *_: {"id": 1}, plan_update="validated", **opts)
    prep = out["preparations"][0]
    assert out["status"] == "COMMITTED", prep.get("error")
    phases = prep["rounds"][0]["plan_update_stats"]["phases"]
    result = {k: v for p in phases for k, v in p["families"].items()}
    if change == "config":
        assert result["svn"]["reason"] == "config_changed" and len(prep["rounds"][0]["plan_calls"]) == 1
    elif change == "legacy":
        assert all(x["reason"] == "missing_record" for x in result.values())
    elif change in ("scale", "nonmatch"):
        assert all(x["needed"] == ["m0"] and x["kept"] == ["m1"] for x in result.values())
    elif change == "missing":
        assert result["reuse"]["decision"] == "CONSERVATIVE_EMPTY"
    elif change == "empty":
        assert result["reuse"]["mapped_rules"] == 0 and result["reuse"]["decision"] == "REUSE_SCOPED_GROUP"
    else:
        assert tx.get()["generation"] == 2
    assert concurrent.execute(f"TABLE {schema}.dest0").fetchall() == [(1,)]


def test_refresh_view_is_identical_but_not_reused(db, concurrent, fresh):
    g, schema, ids = fresh
    opts = providers(independent, scoped=False)
    capture_initial_plans(g, task="stable", internal_sql_ids=ids, **opts)
    tx = LogicalTransaction.adopt(g, task="stable")
    concurrent.execute(f"UPDATE {schema}.signal SET v=v")
    out = repair_to_commit(tx, lambda *_: {"id": 1}, plan_update="validated", **opts)
    assert out["status"] == "COMMITTED"
    assert len(out["preparations"][-1]["rounds"][0]["plan_calls"]) == 3
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"]) as admin:
        # Read-only structural oracle on two actual committed generations.
        # This extra diagnostic decision has no role in the strict publication.
        results = admin.execute("""
          SELECT r.family, r.view_data::text=p.view_data::text,
            branchlab_g0.plan_decide(r.graph,r.family,r.view_data,r.protocol,p.graph,
              branchlab_g0.plan_mapping(p.graph,r.graph,r.attempt),true)->>'decision'
          FROM branchlab_g0.plan_reuse_records r JOIN branchlab_g0.plan_reuse_records p
          ON p.graph=r.parent_graph AND r.family=p.family WHERE r.graph=%s
        """, (tx.get()["active_graph"],)).fetchall()
    assert len(results) == 3 and all(same and decision == "REUSE_EXACT_VIEW" for _, same, decision in results)


def test_old_pruning_is_never_reconstructed(db, fresh):
    g, _, _ = fresh
    g.init_effective_sets()
    g.call_exact("apply_pruning_plan", plan={"version": 1, "rules": []})
    with pytest.raises(psycopg.Error, match="pristine"):
        capture_initial_plans(g, task="task", **providers(independent))



def test_missing_callback_protocol_is_never_conservative(db, fresh):
    g, _, ids = fresh
    opts = providers(independent)
    opts["plan_protocol"]["svn"] = None
    with pytest.raises(ValueError, match="every supplied"):
        capture_initial_plans(g, task="stable", internal_sql_ids=ids, **opts)


def test_order_dynamic_key_survives_independent_signal(db, concurrent, monkeypatch):
    """A separate required SQL triggers an ordinary replay of a stable order."""
    from uuid import uuid4
    from branchlab.physical_graph import PhysicalGraph
    from examples.local_reexecution import order_model
    from examples.physical_dependency_graph import run
    from examples.pruning_rules import TASK
    from examples.semantic_plans import order

    seal = PhysicalGraph.seal
    schema = "unrelated_" + uuid4().hex
    signal = schema + ".signal"
    db.execute(f"CREATE SCHEMA {schema}")
    db.execute(f"CREATE TABLE {signal}(id int PRIMARY KEY,n int)")
    db.execute(f"INSERT INTO {signal} VALUES (1,1)")

    def add_required_sql(g):
        g.register(signal)
        g.read("signal", signal)
        return seal(g)

    def observe(g):
        opts = providers(order)
        ids = {n["event"]: n["id"] for n in g.call_exact("snapshot")["nodes"] if n["event"]}
        capture_initial_plans(g, task=TASK, internal_sql_ids=[ids["Q1"], ids["Q2"]], **opts)
        tx = LogicalTransaction.adopt(g, task=TASK)
        concurrent.execute(f"UPDATE {signal} SET n=2")
        outcome = repair_to_commit(tx, order_model, plan_update="validated", **opts)
        assert outcome["status"] == "COMMITTED", outcome["preparations"][0].get("error")
        assert not outcome["preparations"][0]["rounds"][0]["plan_calls"]
        with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"]) as admin:
            upstream, actual = admin.execute("""
                SELECT (r.plan#>>'{contracts,0,bindings,0,row_key,id,node_id}')::bigint,n.id
                FROM branchlab_g0.reuse_plans r JOIN branchlab_g0.nodes n USING(graph)
                WHERE n.event='L1' AND n.graph=%s
            """, (tx.get()["active_graph"],)).fetchone()
            assert upstream == actual and actual != ids["L1"]

    monkeypatch.setattr(PhysicalGraph, "seal", add_required_sql)
    try:
        run(db, staged=True, managed=True, on_sealed=observe, y_capacity=40)
    finally:
        db.execute(f"DROP SCHEMA {schema} CASCADE")
