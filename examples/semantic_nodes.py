"""Real order history -> immutable native SVN; supplied frames are experiments."""
import json
import os

import psycopg

from branchlab.pruning import generate_and_apply_pruning
from branchlab.semantic import build_semantic_context, generate_and_install_semantic_nodes
from examples.pruning_rules import TASK, example_model as pruning_model
from examples.physical_dependency_graph import run as run_g0


def example_model(context):
    execution = context["execution"]
    sql = {n["event"]: n["node_id"] for n in execution["sql"]}
    llm = {n["event"]: n["node_id"] for n in execution["llm"]}
    row = execution["writes"][-1]["actual_rows"][0]
    def binding(name, event, target, key, column):
        candidates = [c for c in context["binding_candidates"]
                      if c["source_sql_id"] == sql[event] and c["protected_result"] == llm[target]
                      and c["row_id"] == {"id": key} and c["column_id"] == column]
        assert len(candidates) == 1
        c = candidates[0]
        return dict(name=name, source_sql_id=c["source_sql_id"], table_id=c["table_id"],
                    row_id=c["row_id"], column_id=column)
    def const(value):
        return {"const": {"type": "numeric", "value": value}}
    rules = []
    for rule, name, column, op, threshold in [
            ("S1", "price", "price", "le", "10000"),
            ("S2", "memory", "memory", "ge", "64")]:
        rules.append(dict(rule_id=rule, protected_result=llm["L1"],
                          bindings=[binding(name, "Q1", "L1", row["server_id"], column)],
                          predicate=dict(op=op, args=[{"ref": name}, const(threshold)])))
    rules.append(dict(rule_id="S3", protected_result=llm["L2"], bindings=[
        binding("weight", "Q1", "L2", row["server_id"], "weight"),
        binding("capacity", "Q2", "L2", row["logistics_id"], "max_weight")],
        predicate=dict(op="le", args=[{"ref": "weight"}, {"ref": "capacity"}])))
    return json.dumps(dict(version=1, rules=rules))


def run(db, *, on_installed=None, server_predicates=None):
    result = {}
    def inspect(g):
        g.init_effective_sets()
        generate_and_apply_pruning(g, TASK, pruning_model)
        events = {n["event"]: n["id"] for n in g.snapshot()["nodes"] if n["event"]}
        g.build_core_graph([events["Q1"], events["Q2"]])
        before = (g.snapshot(), g.core_graph(), g.effective_read_set())
        masks = {e["id"]: g.effective_set(e["id"]) for e in before[0]["edges"] if e["type"] == "DATA_FLOW"}
        result["context"] = build_semantic_context(g, TASK)
        result.update(generate_and_install_semantic_nodes(g, TASK, example_model))
        nodes = result["installed"]["nodes"]
        if on_installed is not None:
            on_installed(g)
        result["historical"] = [g.evaluate_semantic_node(n["svn_id"]) for n in nodes]
        scenarios = [(1, {"price": "9000"}), (1, {"price": "12000"}), (1, {"price": "10000"}),
                     (2, {"memory": "32"}), (3, {"weight": "20", "capacity": "30"}),
                     (3, {"weight": "35", "capacity": "30"}), (3, {"weight": "20"})]
        result["supplied"] = [g.evaluate_semantic_node(i, mode="supplied", values={
            k: {"type": "numeric", "value": v} for k, v in values.items()}) for i, values in scenarios]
        ids = [b["data_node_id"] for n in nodes for b in n["bindings"]]
        result["original_routes_after_install"] = g.affected_routes(ids)
        result["unchanged"] = before == (g.snapshot(), g.core_graph(), g.effective_read_set()) and all(
            g.effective_set(e) == mask for e, mask in masks.items())
        assert result["unchanged"]
    run_g0(db, on_sealed=inspect, server_predicates=server_predicates)
    return result


if __name__ == "__main__":
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"]) as db:
        print(json.dumps(run(db), ensure_ascii=False, indent=2))
