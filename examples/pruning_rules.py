"""Real G0 + deterministic model stub for v1 collection-level C1 rules.

Illustrative semantics only: no semantic-quality evaluation, ERS or publishing.
"""
import json
import os

import psycopg

from branchlab.pruning import generate_and_apply_pruning, encoded_size
from examples.physical_dependency_graph import run as run_g0


TASK = {"description": "选择服务器与承重足够的物流，创建订单", "constraints": {
    "max_price": 10000, "min_memory_gb": 64, "logistics_capacity_at_least_server_weight": True}}


def example_model(context):
    """A fixed semantic test stub, reading real context, not a real LLM."""
    sql = {n["event"]: n for n in context["sql"]}
    llm = {n["event"]: n for n in context["llm"]}
    selected_server = context["writes"][-1]["actual_rows"][0]["server_id"]
    table = sql["Q1"]["record"]["logical_dependencies"][0]["table_id"]
    rules = []
    for event, columns in [("L1", ["id", "weight", "brand"]),
                           ("L2", ["id", "price", "memory", "brand"])]:
        rules.append(dict(source_sql_id=sql["Q1"]["node_id"], target_llm_id=llm[event]["node_id"],
                          table_id=table, remove_rows=dict(mode="except", row_ids=[{"id": selected_server}]),
                          remove_columns=columns))
    return json.dumps(dict(version=1, rules=rules))


def run(db, model=example_model):
    result = {}
    def inspect(g):
        before = g.snapshot()
        g.init_effective_sets()
        original = {e["id"]: g.effective_set(e["id"]) for e in before["edges"] if e["type"] == "DATA_FLOW"}
        seen = []
        def record_model(context):
            seen.append(context)
            return model(context)
        result.update(generate_and_apply_pruning(g, TASK, record_model))
        context = seen[0]
        result["context"] = context
        result["context_bytes"] = encoded_size(context)
        result["plan_bytes"] = encoded_size(result["plan"])
        result["effective_edges"] = [dict(edge_id=e["edge_id"], **g.effective_set(e["edge_id"]))
                                     for e in result["applied"]["edges"]]
        data = {n["id"]: n["record"] for n in before["nodes"] if n["kind"] == "Data"}
        result["retained_columns"] = [sorted(data[n]["column_id"] for n in e["data_nodes"])
                                      for e in result["effective_edges"]]
        changed = {e["edge_id"] for e in result["applied"]["edges"]}
        result["uncovered_edges_unchanged"] = all(g.effective_set(e) == saved for e, saved in original.items() if e not in changed)
        result["g0_unchanged"] = g.snapshot() == before
        assert result["g0_unchanged"] and result["uncovered_edges_unchanged"]
    run_g0(db, on_sealed=inspect)
    return result


if __name__ == "__main__":
    dsn = os.environ.get("BRANCHLAB_G0_DSN")
    if not dsn:
        raise SystemExit("Set BRANCHLAB_G0_DSN to a disposable PostgreSQL 16 extension-1.1 DB with current C library.")
    with psycopg.connect(dsn) as db:
        print(json.dumps(run(db), ensure_ascii=False, indent=2))
