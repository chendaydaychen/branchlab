"""Time frozen order histories, observation rounds and actual publication."""
import argparse
import os
from pathlib import Path
from statistics import median
from math import ceil
from time import perf_counter

import psycopg

from branchlab.exact_json import dumps
from branchlab.final_commit import commit_once
from branchlab.graph_generations import LogicalTransaction
from benchmarks.ers_incremental_validation import settings
from examples.physical_dependency_graph import run as setup_order
from examples.pruning_rules import TASK
from examples.semantic_commit import build


def describe(values):
    values = sorted(values)
    if not values:
        return None
    return dict(n=len(values), median=median(values), p95=values[ceil(.95 * len(values)) - 1],
                min=values[0], max=values[-1])


def trial(db, writer, rows, rounds):
    result = {"observations": []}
    started = perf_counter()

    def observe(graph):
        result["g0_setup_ms"] = (perf_counter() - started) * 1000
        frozen = perf_counter()
        freeze_phases = {}
        history, events, plans = build(graph, phase_timings=freeze_phases)
        adopted = perf_counter()
        txn = LogicalTransaction.adopt(graph, task=TASK)
        result["freeze_ms"] = (adopted - frozen) * 1000
        result["freeze_phases_ms"] = freeze_phases
        result["adopt_ms"] = (perf_counter() - adopted) * 1000
        result["initial_plan_calls"] = len(plans)
        result["graph_nodes"] = len(history["nodes"])
        result["graph_edges"] = len(history["edges"])
        oids = [graph.record(events[event])["logical_dependencies"][0]["table_id"] for event in ("Q1", "Q3")]
        servers, orders = [db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0] for oid in oids]
        lifecycle = perf_counter()
        for i in range(rounds):
            update_started = perf_counter()
            writer.execute(f"UPDATE {servers} SET price=%s WHERE id='A'", (9000 - i,))
            sampled = perf_counter()
            with db.transaction():
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                rpc_started = perf_counter()
                reply = txn.call("begin_transaction_round_incremental", expected_generation=0)
                rpc_ended = perf_counter()
            committed_at = perf_counter()
            observation = reply["report"]["validation_report"]
            result["observations"].append(dict(
                wall_ms=(committed_at - sampled) * 1000, status=reply["status"],
                writer_update_ms=(sampled - update_started) * 1000,
                begin_ms=(rpc_started - sampled) * 1000, rpc_ms=(rpc_ended - rpc_started) * 1000,
                physical_commit_ms=(committed_at - rpc_ended) * 1000,
                validation_id=observation["validation_id"], generation=reply["generation"],
                propagation=reply["report"]["timings_ms"],
                runtime=observation.get("frozen_runtime"), plan=observation.get("observation_stats"),
                stages=observation["timings_ms"], evaluation_count=len(observation["semantic_results"])))
            if reply["status"] != "NO_REPAIR_NEEDED":
                break
        if not rounds:
            writer.execute(f"UPDATE {servers} SET price=9000 WHERE id='A'")
        committed = commit_once(txn, "semantic_commit", statement_timeout_ms=30000)
        result.update(status=committed["status"], final_ms=committed["client_total_ms"],
                      physical_commit_ms=committed["physical_commit_ms"], timings=committed.get("timings"),
                      lifecycle_ms=(perf_counter() - lifecycle) * 1000,
                      published=writer.execute(f"TABLE {orders}").fetchall())
        result["full_lifecycle_ms"] = (perf_counter() - started) * 1000
        if committed["status"] != "COMMITTED":
            result["failure"] = committed.get("error")
            txn.call("cancel_transaction", expected_generation=0)

    setup_order(db, on_sealed=observe, staged=True, managed=True, y_capacity=40, extra_servers=rows - 2)
    return result


def run(db, writer, sizes, round_counts, count):
    workloads = {}
    for rows in sizes:
        for rounds in round_counts:
            key = f"{rows}_rows_{rounds}_rounds"
            samples = []
            for _ in range(count):
                samples.append(trial(db, writer, rows, rounds))
            summary = {
                name: describe([r[name] for r in samples])
                for name in ("g0_setup_ms", "freeze_ms", "adopt_ms", "final_ms", "lifecycle_ms")
            }
            summary["cold_rr_ms"] = describe([r["observations"][0]["wall_ms"] for r in samples if r["observations"]])
            summary["warm_rr_ms"] = describe([o["wall_ms"] for r in samples for o in r["observations"][1:]])
            summary["statuses"] = [r["status"] for r in samples]
            workloads[key] = dict(samples=samples, summary=summary)
            print(key, summary, flush=True)
    return dict(settings=settings(db), cases=workloads, database=db.info.dbname)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--rows", nargs="+", type=int, default=[100, 1000])
    cli.add_argument("--rounds", nargs="+", type=int, default=[0, 4])
    cli.add_argument("--samples", type=int, default=10)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    dsn = os.environ["BRANCHLAB_G0_DSN"]
    with psycopg.connect(dsn, autocommit=True) as db, psycopg.connect(dsn, autocommit=True) as writer:
        result = run(db, writer, args.rows, args.rounds, args.samples)
    args.output.write_text(dumps(result) + "\n", encoding="utf-8")
