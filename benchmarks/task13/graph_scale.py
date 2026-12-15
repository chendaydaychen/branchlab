"""16D native graph cost with independent consumers of one catalog query."""
import argparse
import csv
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from branchlab.physical_graph import PhysicalGraph
from .concurrent_agents import configure_graph_plans, connections


def cases():
    for rows in (32, 128, 512, 2048):
        for keep in (rows, 1):
            yield "size", rows, 2, keep, 0, 1
    for consumers in (1, 2, 4, 8):
        yield "sharing", 256, consumers, 1, 0, 1
    for keep in (1, 10, 50, 100):
        yield "density", 100, 1, keep, 0, 1
    for guards in (1, 4, 16, 64):
        yield "guards", 128, 1, 64, guards, 1
    for depth in (2, 4, 8):
        yield "depth", 128, 1, 1, 1, depth


def elapsed(start):
    return round(1000*(perf_counter()-start), 4)


def measure(db, writer, case, trial):
    axis, rows, consumers, keep, guards, depth = case
    configure_graph_plans(db, "compact")
    db.execute("SET branchlab_g0.batch_initial_reads = on")
    db.execute("CREATE TABLE catalog(id int PRIMARY KEY, price int NOT NULL)")
    db.execute("INSERT INTO catalog SELECT i,8000 FROM generate_series(1,%s) i", (rows,))
    start = perf_counter()
    graph = PhysicalGraph(db, uuid4().hex, staged=True)
    graph.register("public.catalog")
    source = graph.read("catalog", "public.catalog")
    targets = []
    for i in range(consumers):
        ids = {i+1} if axis == "size" else set(range(i+1, i+keep+1))
        target = graph.invoke_llm(f"pick{i}", lambda view: {"ok": all(
            r["price"] <= 10000 for r in view["inputs"][0]["value"] if r["id"] in ids)},
            "within budget", inputs=[source])
        targets.append(target)
    chain = [targets[0]]
    for i in range(1, depth):
        chain.append(graph.invoke_llm(f"step{i}", lambda v: v["inputs"][0]["value"],
                                     "relay", inputs=[chain[-1]]))
    graph.seal()
    record_ms = elapsed(start)
    table = graph.record(source)["logical_dependencies"][0]["table_id"]
    rules = []
    for i, target in enumerate(targets):
        if axis == "size" and keep == rows:
            continue
        rules.append(dict(source_sql_id=source, target_llm_id=target, table_id=table,
                          remove_rows=dict(mode="except", row_ids=[{"id": k} for k in range(i+1, i+keep+1)]),
                          remove_columns=["id"]))
    nodes = [dict(rule_id=f"price{k}", protected_result=targets[0],
                  bindings=[dict(name="price", source_sql_id=source, table_id=table,
                                 row_id={"id": k}, column_id="price")],
                  predicate=dict(op="le", args=[{"ref": "price"}, {"const": {"type": "numeric", "value": "10000"}}]))
             for k in range(1, guards+1)]
    start = perf_counter()
    shared = graph.init_effective_sets()
    shared_ms = elapsed(start)
    start = perf_counter()
    graph.apply_pruning_plan(dict(version=1, rules=rules))
    graph.build_core_graph([source])
    core_ms = elapsed(start)
    start = perf_counter()
    graph.install_semantic_nodes(dict(version=1, rules=nodes))
    graph.build_semantic_graph()
    rewrite_ms = elapsed(start)
    storage = graph.call("effective_storage")
    stats = graph.effective_read_set()["stats"]
    effective = stats["ers_physical_node_count"]
    expected = keep+consumers-1 if rules else 2*rows
    if (shared["universes"] != 1 or shared["edges"] != consumers or effective != expected
            or storage["mask_payload_bytes"] != consumers*((2*rows+7)//8)):
        raise ValueError((case, shared, effective, storage["mask_payload_bytes"]))
    changes = [("one", 1, 9000)]
    if axis == "guards":
        changes.append(("all", guards, 9500))
        if trial % 2:
            changes.reverse()
    if axis == "depth":
        changes = [("fail", 1, 12000)]
    for change, count, price in changes:
        if changes[0][0] == "all" and change == "one":
            writer.execute("UPDATE catalog SET price=8000 WHERE id<=%s", (guards,))
        writer.execute("UPDATE catalog SET price=%s WHERE id<=%s", (price, count))
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            start = perf_counter()
            result = graph.propagate_invalidations_incremental()
            observation_ms = elapsed(start)
        report = result["validation_report"]
        counts = report["stats"]
        tested = min(guards, count)
        invalid = [] if guards and price <= 10000 else [targets[0]]
        if not rules:
            invalid = targets
        if (counts["evaluated_svn_count"] != tested or counts["true_count"] != (tested if price <= 10000 else 0)
                or counts["false_count"] != (tested if price > 10000 else 0)
                or result["invalid_node_ids"] != invalid or result["pending_node_ids"] != chain[1:]):
            raise ValueError((case, counts, result["invalid_node_ids"], result["pending_node_ids"]))
        yield dict(axis=axis, trial=trial, rows=rows, consumers=consumers, keep=keep, guards=guards,
                   depth=depth, change=change, effective=effective, mask_bytes=storage["mask_payload_bytes"],
                   position_bytes=storage["graph_rows_bytes"]["positions"],
                   edge_bytes=storage["graph_rows_bytes"]["effective_sets"],
                   mode=report["observation_mode"], fallback=report.get("fallback_reason"),
                   fetched=report.get("observation_stats", {}).get("physical_projected_cells"),
                   evaluated=counts["evaluated_svn_count"], pending=len(result["pending_node_ids"]), record_ms=record_ms,
                   shared_ms=shared_ms, core_ms=core_ms, rewrite_ms=rewrite_ms,
                   observation_ms=observation_ms, validation_ms=result["timings_ms"]["validation_ms"],
                   predicate_ms=report["timings_ms"]["semantic_evaluation_ms"],
                   propagation_ms=result["timings_ms"]["propagation_and_eager_ms"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--trials", type=int, default=3)
    args = parser.parse_args()
    table = None
    with args.out.open("x", newline="") as stream:
        for trial in range(args.trials):
            matrix = list(cases())
            for case in reversed(matrix) if trial % 2 else matrix:
                with connections(True) as (db, writer, _):
                    for row in measure(db, writer, case, trial):
                        if table is None:
                            table = csv.DictWriter(stream, fieldnames=row, lineterminator="\n")
                            table.writeheader()
                        table.writerow(row)
                        stream.flush()
                        print(trial, case, row["change"], row["observation_ms"], flush=True)


if __name__ == "__main__":
    main()
