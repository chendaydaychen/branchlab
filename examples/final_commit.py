"""Publish the active staged order after actual concurrent changes."""
import os
from uuid import uuid4

import psycopg

from branchlab.exact_json import dumps
from branchlab.final_commit import commit_once, repair_to_commit
from branchlab.graph_generations import LogicalTransaction
from branchlab.physical_graph import PhysicalGraph
from examples.graph_generations import candidate_contract
from examples.local_reexecution import build_order, order_model, order_plan
from examples.physical_dependency_graph import run as run_g0
from examples.pruning_rules import TASK, example_model as pruning_model
from examples.semantic_nodes import example_model as svn_model


def order(db, scenario="two_rounds", strategy="conditional"):
    result = {}

    def inspect(graph):
        history, events = build_order(graph)
        graph.call_exact("install_reuse_plan", plan=order_plan(graph, history, events))

        def relation(event):
            oid = graph.record(events[event])["logical_dependencies"][0]["table_id"]
            return db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0]

        servers, orders = relation("Q1"), relation("Q3")
        txn = LogicalTransaction.adopt(graph, task=TASK, strategy=strategy)
        original_pws = graph.private_write_set()
        generations = []
        with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True) as other:
            assert other.execute(f"TABLE {orders}").fetchall() == []
            if scenario != "late_noncore":
                price = 12000 if scenario == "two_rounds" else 9000
                other.execute(f"UPDATE {servers} SET price=%s WHERE id='A'", (price,))

            def after_activate(state):
                active = PhysicalGraph(db, state["active_graph"], create=False)
                generations.append(dict(state=state, pws=active.private_write_set()))
                if scenario == "two_rounds" and state["generation"] == 1:
                    other.execute(f"UPDATE {servers} SET weight=35 WHERE id='B'")

            def before_final(attempt):
                if scenario == "late_noncore" and attempt == 0:
                    other.execute(f"UPDATE {servers} SET brand='new brand' WHERE id='A'")

            outcome = repair_to_commit(txn, order_model, pruning=pruning_model, svn=svn_model,
                                       reuse=candidate_contract, plan_origin="stub", after_activate=after_activate,
                                       before_final=before_final)
            assert outcome["status"] == "COMMITTED", str(outcome)[-5000:]
            rows = other.execute(f"SELECT id,server_id,logistics_id FROM {orders}").fetchall()
            expected = (1001,"B","Y") if scenario == "two_rounds" else (1001,"A","X")
            assert rows == [expected]
            assert outcome["result"]["generation"] == (2 if scenario == "two_rounds" else 1)
            assert graph.snapshot() == history and graph.private_write_set() == original_pws
            result.update(outcome=outcome, business_rows=rows, original_pws=original_pws, generations=generations)

    run_g0(db, on_sealed=inspect, staged=True, y_capacity=40, managed=True)
    return result


def raw_trial(db, rows, writes, change, mode):
    schema = "publication_" + uuid4().hex
    src, dst = f"{schema}.source", f"{schema}.orders"
    db.execute(f"CREATE SCHEMA {schema}")
    try:
        db.execute(f"CREATE TABLE {src}(id int PRIMARY KEY,n numeric,note text)")
        db.execute(f"CREATE TABLE {dst}(id int PRIMARY KEY,n numeric)")
        db.execute(f"INSERT INTO {src} SELECT i,i,'tag' FROM generate_series(1,%s) i", (rows,))
        graph = PhysicalGraph(db,uuid4().hex,staged=True)
        graph.register(src)
        graph.register(dst)
        graph.read("read",src,filter={"id":1})
        for i in range(writes):
            graph.stage_insert(f"write{i}",dst,{"id":i+1,"n":i})
        graph.seal()
        graph.init_effective_sets()
        graph.build_core_graph()
        graph.install_semantic_nodes({"version":1,"rules":[]})
        graph.build_semantic_graph()
        txn = LogicalTransaction.adopt(graph)
        with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as other:
            if change == "same_value":
                other.execute(f"UPDATE {src} SET n=n WHERE id=1")
            elif change == "noncore":
                other.execute(f"UPDATE {src} SET note='new' WHERE id=1")
            elif change == "collision":
                other.execute(f"INSERT INTO {dst} VALUES (1,999)")
            outcome = commit_once(txn, mode)
            actual = other.execute(f"SELECT count(*) FROM {dst}").fetchone()[0]
            expected = ("WRITE_BLOCKED" if change=="collision" else "REFRESH_REQUIRED" if change=="noncore"
                        or change=="same_value" and mode=="strict_version" else "COMMITTED")
            assert outcome["status"] == expected, outcome
            assert actual == (writes if expected=="COMMITTED" else int(change=="collision"))
            history_bytes = len(dumps(graph.snapshot()).encode()) + len(dumps(graph.private_write_set()).encode())
            if outcome["status"] != "COMMITTED":
                txn.call("cancel_transaction",expected_generation=0)
            return dict(outcome=outcome,business_row_count=actual,history_json_bytes=history_bytes)
    finally:
        db.execute(f"DROP SCHEMA {schema} CASCADE")


if __name__ == "__main__":
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db:
        print(dumps(dict(
            two_rounds=order(db), semantic_true=order(db,"semantic_true"), late_noncore=order(db,"late_noncore"),
            exact=raw_trial(db,10,2,"same_value","exact_refresh"))))
