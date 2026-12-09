"""Real G0/C1 -> frozen G1/ERS, with explicit test-runtime use declarations."""
import json
import os

import psycopg

from branchlab.pruning import generate_and_apply_pruning
from examples.pruning_rules import TASK, example_model
from examples.physical_dependency_graph import run as run_g0


def run(db, *, declare_internal=True):
    result = {}
    def inspect(g):
        original = g.snapshot()
        events = {n["event"]: n["id"] for n in original["nodes"] if n["event"]}
        g.init_effective_sets()
        result["pruning"] = generate_and_apply_pruning(g,TASK,example_model)
        masks = {e["id"]:g.effective_set(e["id"]) for e in original["edges"] if e["type"]=="DATA_FLOW"}
        # This is the controlled runtime's assertion, NOT a model rule. Here
        # Q1/Q2 are tentative read-only computations with all consumers tracked.
        internal = [events["Q1"],events["Q2"]] if declare_internal else []
        result["status"] = g.build_core_graph(internal)
        result["g1"] = g.core_graph()
        result["ers"] = g.effective_read_set()
        labels = {str(n["record"]["row_id"]["id"])+"."+n["record"]["column_id"]:n["id"]
                  for n in original["nodes"] if n["kind"]=="Data"}
        selected = ["A.price","A.memory","A.weight","A.brand","B.price","X.max_weight"]
        routes = g.affected_routes([labels[name] for name in selected])
        result["routes"] = {name:[r for r in routes if r["data_node_id"]==labels[name]] for name in selected}
        result["events"] = events
        result["data_labels"] = labels
        result["logical_routes"] = g.logical_routes([events["Q1"],events["Q2"],events["Q3"]])
        result["g0_unchanged"] = g.snapshot()==original
        result["masks_unchanged_by_build"] = all(g.effective_set(e)==m for e,m in masks.items())
        assert result["g0_unchanged"] and result["masks_unchanged_by_build"]
    run_g0(db,on_sealed=inspect)
    return result


if __name__ == "__main__":
    dsn = os.environ.get("BRANCHLAB_G0_DSN")
    if not dsn:
        raise SystemExit("Set BRANCHLAB_G0_DSN to a disposable PostgreSQL 16 extension-1.2 DB.")
    with psycopg.connect(dsn) as db:
        print(json.dumps(run(db),ensure_ascii=False,indent=2))
