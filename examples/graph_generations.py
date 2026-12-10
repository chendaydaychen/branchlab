"""Real changes across two activated order generations."""
import os

import psycopg

from branchlab.exact_json import dumps
from branchlab.graph_generations import LogicalTransaction, repair_until_observed_valid
from branchlab.physical_graph import PhysicalGraph
from examples.local_reexecution import build_order, order_contract, order_model, order_plan
from examples.physical_dependency_graph import run as run_g0
from examples.pruning_rules import TASK, example_model as pruning_model
from examples.semantic_nodes import example_model as svn_model


def candidate_contract(context):
    execution = context["execution"]
    events = {n["event"]: n["node_id"] for n in execution["sql"] + execution["llm"]}
    records = {n["event"]: n["record"] for n in execution["sql"]}
    return order_contract(context["input_edges"], events, records)


def run_order(db, *, strategy="conditional", scenario="two_repairs"):
    result = {}

    def inspect(graph):
        history, events = build_order(graph)
        graph.call_exact("install_reuse_plan", plan=order_plan(graph, history, events))
        tables = {}
        for event in ("Q1", "Q3"):
            oid = graph.record(events[event])["logical_dependencies"][0]["table_id"]
            tables[event] = db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0]
        transaction = LogicalTransaction.adopt(graph, task=TASK, strategy=strategy)
        original_pws = graph.private_write_set()
        versions = []
        with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True) as other:
            assert db.execute(f"TABLE {tables['Q3']}").fetchall() == []
            assert other.execute(f"TABLE {tables['Q3']}").fetchall() == []
            other.execute(f"UPDATE {tables['Q1']} SET price=12000 WHERE id='A'")

            def after_activate(state):
                active = PhysicalGraph(db, state["active_graph"], create=False)
                versions.append(dict(state=state, history=active.snapshot(), pws=active.private_write_set()))
                if state["generation"] == 1 and scenario == "two_repairs":
                    other.execute(f"UPDATE {tables['Q1']} SET brand='retired row changed' WHERE id='A'")
                    with db.transaction():
                        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                        noncore = transaction.call("begin_transaction_round", expected_generation=1)
                    assert noncore["status"] == "NO_REPAIR_NEEDED"
                    versions[-1]["noncore_observation"] = noncore
                    other.execute(f"UPDATE {tables['Q1']} SET price=8000 WHERE id='A'")
                    try:
                        with db.transaction():
                            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                            reentry = transaction.call("begin_transaction_round", expected_generation=1)
                            assert reentry["status"] == "REPAIR_STARTED"
                            assert any(c["status"] == "MEMBERSHIP_CHANGED" for c in
                                       reentry["report"]["validation_report"]["logical_checks"])
                            versions[-1]["membership_observation"] = reentry
                            raise _RollbackObservation
                    except _RollbackObservation:
                        pass
                    other.execute(f"UPDATE {tables['Q1']} SET price=12000 WHERE id='A'")
                    other.execute(f"UPDATE {tables['Q1']} SET weight=35 WHERE id='B'")

            def after_ready(_):
                if scenario == "late_collision":
                    other.execute(f"INSERT INTO {tables['Q3']} VALUES (1001,'external','external')")

            loop = repair_until_observed_valid(transaction, order_model, pruning=pruning_model,
                                               svn=svn_model, reuse=candidate_contract, plan_origin="stub",
                                               after_ready=after_ready, after_activate=after_activate)
            assert loop["status"] == ("WRITE_BLOCKED" if scenario == "late_collision" else "NO_REPAIR_NEEDED"), loop
            assert graph.snapshot() == history and graph.private_write_set() == original_pws
            business = other.execute(f"TABLE {tables['Q3']}").fetchall()
            assert business == ([(1001, "external", "external")] if scenario == "late_collision" else [])
            result.update(loop=loop, versions=versions, original_pws=original_pws, business_rows=business)
            transaction.call("cancel_transaction", expected_generation=loop["transaction"]["generation"])
            assert other.execute(f"TABLE {tables['Q3']}").fetchall() == business

    run_g0(db, on_sealed=inspect, staged=True, y_capacity=40, managed=True)
    return result


class _RollbackObservation(Exception):
    """Release the unneeded range-change candidate before the second repair."""


if __name__ == "__main__":
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True) as db:
        print(dumps({scenario: run_order(db, scenario=scenario)
                     for scenario in ("two_repairs", "late_collision")}))
