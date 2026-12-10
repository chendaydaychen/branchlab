"""Real staged order repair, with a second session committing the conflict."""
import os
from time import perf_counter

import psycopg

from branchlab.exact_json import dumps
from branchlab.local_reexecution import repair_once
from branchlab.physical_graph import PhysicalGraph
from branchlab.pruning import generate_and_apply_pruning
from branchlab.semantic import generate_and_install_semantic_nodes
from examples.physical_dependency_graph import run as run_g0
from examples.pruning_rules import TASK, example_model as pruning_model
from examples.semantic_nodes import example_model as svn_model


def build_order(g):
    history = g.snapshot()
    events = {n["event"]: n["id"] for n in history["nodes"] if n["event"]}
    g.init_effective_sets()
    generate_and_apply_pruning(g, TASK, pruning_model)
    g.build_core_graph([events["Q1"], events["Q2"]])
    generate_and_install_semantic_nodes(g, TASK, svn_model)
    g.build_semantic_graph()
    return history, events


def order_plan(g, history, events, *, omit_output=False):
    records = {event: g.record(node) for event, node in events.items() if event in ("Q1", "Q2")}
    return order_contract(history["edges"], events, records, omit_output=omit_output)


def order_contract(input_edges, events, records, *, omit_output=False):
    q1, q2, l1, l2 = (events[e] for e in ("Q1", "Q2", "L1", "L2"))

    def binding(name, source, column, component):
        record = records["Q1" if source == q1 else "Q2"]
        table = record["logical_dependencies"][0]["table_id"]
        return dict(name=name, source_sql_id=source, table_id=table,
                    column_id=column, row_key={"id": component})

    edges = [e["id"] for e in input_edges if e["dst"] == l2 and
             e["type"] in ("DATA_FLOW", "OUTPUT") and not (omit_output and e["type"] == "OUTPUT")]
    return dict(version=1, contracts=[
        dict(contract_id="logistics", protected_result_id=l2, output_field="logistics",
             covered_input_edge_ids=edges, bindings=[
                 binding("weight", q1, "weight", dict(kind="upstream_output", node_id=l1, key="server")),
                 binding("capacity", q2, "max_weight", dict(kind="protected_output", key="logistics")),
             ], predicate=dict(op="le", args=[{"ref": "weight"}, {"ref": "capacity"}]))
    ])


def order_model(event, context):
    values = [i["value"] for i in context["inputs"]]
    if event == "L1":
        return {"server": values[0][0]["id"]}
    if event == "L2":
        servers, choice, carriers = values
        server = next(s for s in servers if s["id"] == choice["server"])
        return {"logistics": next(c["id"] for c in carriers if c["max_weight"] >= server["weight"])}
    raise ValueError(f"unrecognized model event {event}")


def run_order(db, scenario="true", *, strategies=(False, True), repetitions=1, export=True):
    results = []

    def inspect(g):
        history, events = build_order(g)
        start = perf_counter()
        plan = dict(version=1, contracts=[]) if scenario == "no_plan" else order_plan(
            g, history, events, omit_output=scenario == "uncovered")
        generated_ms = (perf_counter() - start) * 1000
        start = perf_counter()
        installed = g.call_exact("install_reuse_plan", plan=plan)
        install_ms = (perf_counter() - start) * 1000
        before = (g.snapshot(), g.core_graph(), g.effective_read_set(), g.semantic_nodes(),
                  g.semantic_graph(), g.private_write_set())
        tables = {}
        for event in ("Q1", "Q2", "Q3"):
            oid = g.record(events[event])["logical_dependencies"][0]["table_id"]
            tables[event] = db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0]
        with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True) as other:
            if scenario != "unchanged":
                mutation = "brand='changed'" if scenario == "pruned" else "price=12000"
                other.execute(f"UPDATE {tables['Q1']} SET {mutation} WHERE id='A'")
            if scenario == "missing":
                other.execute(f"DELETE FROM {tables['Q2']} WHERE id='X'")
            for eager in strategies:
                for _ in range(repetitions):
                    db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                    try:
                        repair = repair_once(g, order_model, eager=eager)
                        scratch = PhysicalGraph(db, repair["scratch_graph"], create=False)
                        pws = scratch.private_write_set()
                        own_read = scratch.call("get_event", event="Q4")["record"]["result_ref"]
                        assert own_read == [pws["intents"][0]["row_value"]]
                        assert pws["intents"][0]["intent_id"] != before[-1]["intents"][0]["intent_id"]
                        assert other.execute(f"TABLE {tables['Q3']}").fetchall() == []
                        assert before == (g.snapshot(), g.core_graph(), g.effective_read_set(),
                                          g.semantic_nodes(), g.semantic_graph(), g.private_write_set())
                        result = dict(repair=repair, candidate_pws=pws, original_pws=before[-1],
                                      own_read=own_read, business_rows=[], plan_generation_ms=generated_ms,
                                      plan_generation_calls=1, plan_install_ms=install_ms, viable=True)
                        if export:
                            result.update(candidate_history=scratch.snapshot(), original_history=history,
                                          installed_plan=installed)
                        results.append(result)
                    finally:
                        db.execute("ROLLBACK")

    run_g0(db, on_sealed=inspect, staged=True, b_weight=35 if scenario == "false" else 20,
           y_capacity=40 if scenario in ("false", "missing") else 10)
    return results


if __name__ == "__main__":
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True) as db:
        print(dumps({scenario: run_order(db, scenario) for scenario in ("true", "false")}))
