"""Illustrative structured selectors on a real sealed G0; no LLM rules/ERS."""
import json
import os

import psycopg

from examples.physical_dependency_graph import run as run_g0


def run(db):
    result = {}
    def inspect(g):
        before = g.snapshot()
        events = {n["event"]: n["id"] for n in before["nodes"] if n["event"]}
        data = {n["id"]: n["record"] for n in before["nodes"] if n["kind"] == "Data"}
        g.init_effective_sets()
        shared = g.shared_data_set(events["Q1"])
        u = shared["universe_id"]
        table = data[shared["data_nodes"][0]]["table_id"]
        row_a = g.select(u, dict(kind="rows", table_id=table, row_ids=[{"id": "A"}]))
        all_m = g.select(u, dict(kind="all"))
        for consumer, columns, label in [("L1", ["price", "memory"], "l1"), ("L2", ["weight"], "l2")]:
            edge = next(e["id"] for e in before["edges"] if e["src"] == events["Q1"]
                        and e["dst"] == events[consumer] and e["type"] == "DATA_FLOW")
            col = g.select(u, dict(kind="columns", table_id=table, column_ids=columns))
            keep = g.mask_op("intersection", row_a, col)
            g.remove_from_edge(edge, mask=g.mask_op("difference", all_m, keep))
            effective = g.effective_set(edge)
            result[label + "_columns"] = sorted(data[n]["column_id"] for n in effective["data_nodes"])
            result[label + "_effective"] = effective
        result["shared_size"] = shared["size"]
        result["g0_unchanged"] = before == g.snapshot()
        assert result["g0_unchanged"]
    run_g0(db, on_sealed=inspect)
    return result


if __name__ == "__main__":
    dsn = os.environ.get("BRANCHLAB_G0_DSN")
    if not dsn:
        raise SystemExit("Set BRANCHLAB_G0_DSN to a disposable PostgreSQL 16 database with extension 1.1.")
    with psycopg.connect(dsn) as db:
        print(json.dumps(run(db), ensure_ascii=False, indent=2))
