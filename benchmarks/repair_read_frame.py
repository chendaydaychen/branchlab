"""Compare full replay with repair read frames on independently repaired orders."""
import argparse
import os
from pathlib import Path
from statistics import median
from math import ceil
from time import perf_counter

import psycopg

from benchmarks.ers_incremental_validation import settings
from branchlab.exact_json import dumps
from branchlab.final_commit import repair_to_commit
from branchlab.graph_generations import LogicalTransaction
from examples.graph_generations import candidate_contract
from examples.local_reexecution import order_model
from examples.physical_dependency_graph import run as setup_order
from examples.pruning_rules import TASK, example_model as pruning_model
from examples.semantic_commit import build
from examples.semantic_nodes import example_model as svn_model


def trial(db, writer, rows, observation, replay, materialization="row"):
    result = {}
    started = perf_counter()

    def observe(graph):
        freeze_started = perf_counter()
        history, events, plans = build(graph)
        txn = LogicalTransaction.adopt(graph, task=TASK)
        oids = [graph.record(events[event])["logical_dependencies"][0]["table_id"] for event in ("Q1", "Q3")]
        servers, orders = [
            db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0] for oid in oids
        ]
        writer.execute(f"UPDATE {servers} SET price=12000 WHERE id='A'")
        repair_started = perf_counter()
        outcome = repair_to_commit(
            txn, order_model, pruning=pruning_model, svn=svn_model, reuse=candidate_contract,
            observation_mode=observation, sql_replay=replay, plan_origin="stub",
            **({"graph_materialization": materialization} if materialization != "row" else {}),
        )
        finished_at = perf_counter()
        preparation = outcome["preparations"][0]
        round_one = preparation["rounds"][0]
        finished = round_one.get("finish", {})
        values = writer.execute(f"SELECT id,server_id,logistics_id FROM {orders} ORDER BY id").fetchall()
        result.update(
            status=outcome["status"], published=values, lifecycle_ms=(finished_at - repair_started) * 1000,
            setup_ms=(freeze_started - started) * 1000, freeze_adopt_ms=(repair_started - freeze_started) * 1000,
            initial_nodes=len(history["nodes"]), initial_plan_calls=len(plans),
            rr_through_finish_ms=round_one.get("rr_through_finish_ms"),
            steps=finished.get("steps"), scan_stats=finished.get("sql_replay_stats"),
            model_calls=[len(r["model_calls"]) for r in preparation["rounds"]],
            plan_calls=[len(r["plan_calls"]) for r in preparation["rounds"]],
            final_timings=[r.get("timings") for r in outcome["final_attempts"]],
            physical_commit_ms=[r.get("physical_commit_ms") for r in outcome["final_attempts"]],
            failure=preparation.get("error"),
            api_calls=round_one.get("api_calls"),
        )
        if outcome["status"] != "COMMITTED":
            txn.call("cancel_transaction", expected_generation=txn.get()["generation"])

    setup_order(db, on_sealed=observe, staged=True, managed=True, y_capacity=40, extra_servers=rows - 2)
    return result


def summarize(samples):
    def quantiles(values):
        data = sorted(values)
        return dict(n=len(data), median_ms=median(data), p95_ms=data[ceil(.95 * len(data)) - 1],
                    min_ms=data[0], max_ms=data[-1]) if data else None

    measured = [s for s in samples if not s["warmup"]]
    return dict(
        statuses=[s["status"] for s in measured],
        lifecycle=quantiles([s["lifecycle_ms"] for s in measured]),
        rr=quantiles([s["rr_through_finish_ms"] for s in measured if s["rr_through_finish_ms"] is not None]),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", nargs="+", type=int, default=[100, 1000])
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--observation", choices=("incremental", "full"), default="incremental")
    parser.add_argument("--replay", choices=("both", "full", "frame"), default="both")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    dsn = os.environ["BRANCHLAB_G0_DSN"]
    with psycopg.connect(dsn, autocommit=True) as db, psycopg.connect(dsn, autocommit=True) as writer:
        cases = {}
        config = settings(db)
        for rows in args.rows:
            samples = {"full": [], "frame": []} if args.replay == "both" else {args.replay: []}
            for index in range(args.samples + 1):
                order = list(samples)[::1 if index % 2 == 0 else -1]
                pair = {}
                for replay in order:
                    item = trial(db, writer, rows, args.observation, replay)
                    item.update(index=index, warmup=index == 0, order=order)
                    samples[replay].append(item)
                    pair[replay] = item
                    print(rows, index, replay, item["status"], round(item["lifecycle_ms"], 2), flush=True)
                if len(pair) == 2:
                    for field in ("status", "published", "model_calls", "plan_calls"):
                        assert pair["full"][field] == pair["frame"][field], (field, pair)
                cases[str(rows)] = {name: dict(samples=values, summary=summarize(values))
                                    for name, values in samples.items()}
                args.output.write_text(dumps(dict(
                    settings=config, database=db.info.dbname, observation=args.observation, cases=cases,
                )) + "\n", encoding="utf-8")
