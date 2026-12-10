"""Matched order histories with real external writers and real final commits."""
import os
from time import perf_counter

import psycopg

from branchlab.exact_json import dumps, loads
from branchlab.final_commit import commit_once, repair_to_commit
from branchlab.graph_generations import LogicalTransaction
from examples.graph_generations import candidate_contract
from examples.local_reexecution import order_model, order_plan
from examples.physical_dependency_graph import run as run_g0
from examples.pruning_rules import TASK, example_model as pruning_model
from examples.semantic_nodes import example_model as svn_model

MODES = ("strict_version", "exact_refresh", "semantic_commit")
SCENARIOS = ("baseline", "same_value", "pruned", "guarded", "joint", "false",
             "stable_false", "residual", "phantom", "collision", "two_rounds")


def build(graph, *, residual=False, duplicate_guard=False, phase_timings=None):
    def measure(name, operation, *args, **kwargs):
        started = perf_counter()
        result = operation(*args, **kwargs)
        if phase_timings is not None:
            phase_timings[name] = (perf_counter() - started) * 1000
        return result

    history = measure("snapshot", graph.call_exact, "snapshot")
    events = {n["event"]:n["id"] for n in history["nodes"] if n["event"]}
    measure("init_effective_sets", graph.init_effective_sets)

    def generate(name, model, context):
        started = perf_counter()
        plan = model(context)
        calls.append({"name":name,"ms":(perf_counter()-started)*1000})
        return loads(plan) if isinstance(plan,str) else plan

    calls = []
    pruning = generate("pruning", pruning_model, measure("get_pruning_context", graph.call_exact, "get_pruning_context"))
    if residual:
        # Leave brand in L2's universe while pruning it on L1's path.
        l2 = next(r for r in pruning["rules"] if r["target_llm_id"] == events["L2"])
        l2["remove_columns"].remove("brand")
    measure("apply_pruning_plan", graph.call_exact, "apply_pruning_plan", plan=pruning)
    measure("build_core_graph", graph.build_core_graph, [events["Q1"], events["Q2"]])
    svns = generate("svn", svn_model, measure("get_semantic_context", graph.call_exact, "get_semantic_context"))
    if duplicate_guard:
        import copy
        stricter = copy.deepcopy(svns["rules"][0])
        stricter["rule_id"] = "stricter_price"
        stricter["predicate"]["args"][1]["const"]["value"] = "8500"
        svns["rules"].append(stricter)
    measure("install_semantic_nodes", graph.call_exact, "install_semantic_nodes", plan=svns)
    measure("build_semantic_graph", graph.build_semantic_graph)
    reuse = generate("reuse",lambda _: order_plan(graph,history,events),None)
    measure("install_reuse_plan", graph.call_exact, "install_reuse_plan", plan=reuse)
    return history, events, calls


def run(db, scenario, mode="semantic_commit", *, repair=False, before_final=None, duplicate_guard=False,
        extra_servers=0):
    result = {}

    def inspect(graph):
        history, events, initial_plans = build(graph,residual=scenario=="residual",duplicate_guard=duplicate_guard)
        oids = {event:graph.record(events[event])["logical_dependencies"][0]["table_id"] for event in ("Q1","Q2","Q3")}
        servers, carriers, orders = (
            db.execute("SELECT %s::oid::regclass::text",(oids[event],)).fetchone()[0] for event in ("Q1","Q2","Q3")
        )
        txn = LogicalTransaction.adopt(graph,task=TASK)
        original_pws = graph.private_write_set()
        model_calls, generations = [], []
        with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as other:
            updates = {
                "same_value":f"UPDATE {servers} SET price=price WHERE id='A'",
                "pruned":f"UPDATE {servers} SET brand='new' WHERE id='A'",
                "guarded":f"UPDATE {servers} SET price=9000 WHERE id='A'",
                "joint":f"UPDATE {servers} SET price=9000,memory=64,weight=25,brand='new' WHERE id='A'",
                "false":f"UPDATE {servers} SET weight=35 WHERE id='A'",
                "stable_false":f"UPDATE {servers} SET price=12000 WHERE id='A'",
                "residual":f"UPDATE {servers} SET brand='new' WHERE id='A'",
                "phantom":f"INSERT INTO {servers} VALUES('Z',25000,32,12,'off-range')",
                "collision":f"INSERT INTO {orders} VALUES(1001,'external','external')",
                "two_rounds":f"UPDATE {servers} SET price=12000 WHERE id='A'",
            }
            if scenario in updates:
                other.execute(updates[scenario])

            def model(event, context):
                model_calls.append(event)
                return order_model(event,context)

            def after_activate(state):
                generations.append(state)
                if scenario=="two_rounds" and state["generation"]==1:
                    other.execute(f"UPDATE {servers} SET weight=35 WHERE id='B'")

            start = perf_counter()
            outcome = (repair_to_commit(txn,model,mode=mode,pruning=pruning_model,svn=svn_model,
                       reuse=candidate_contract,plan_origin="stub",after_activate=after_activate,
                       before_final=before_final) if repair else commit_once(txn,mode))
            wall_ms = (perf_counter()-start)*1000
            state = txn.get()
            business = other.execute(f"TABLE {orders}").fetchall()
            assert graph.call_exact("snapshot")==history and graph.private_write_set()==original_pws
            if outcome["status"]=="COMMITTED":
                receipt = txn.call("get_commit_receipt")
                assert len(business)==len(receipt["publication"])==1
                assert other.execute(f"SELECT pg_relation_filenode(tableoid)||':'||xmin||':'||ctid FROM {orders}").fetchone()[0] == receipt["publication"][0]["version_ref"]
            else:
                receipt = txn.call("get_commit_receipt")
                assert receipt["status"]=="NO_RECEIPT"
                assert business==([(1001,"external","external")] if scenario=="collision" else [])
                txn.call("cancel_transaction",expected_generation=state["generation"])
            result.update(outcome=outcome,state=state,business_rows=business,model_calls=model_calls,
                          initial_model_calls=["L1","L2"],initial_plan_calls=initial_plans,activations=generations,
                          history_json_bytes=len(dumps(history).encode()),original_pws=original_pws,wall_ms=wall_ms)

    run_g0(db,on_sealed=inspect,staged=True,y_capacity=40,managed=True,extra_servers=extra_servers,
           server_predicates=[] if scenario=="stable_false" else None)
    return result


if __name__=="__main__":
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db:
        result = {scenario:run(db,scenario,repair=scenario=="two_rounds") for scenario in SCENARIOS}
        print(dumps(result))
