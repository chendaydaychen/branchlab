"""Paired airline edge pruning and retail batch-read measurements."""
import argparse
from pathlib import Path

from . import tau_airline, tau_retail
from .tau_native import RetailWorkflow
from .tau_retail import connections, dumps


def screen(repo, delay):
    tasks, data, book = tau_airline.source(repo)
    action, = [a for a in tasks[0]["actions"] if a["name"] == "book_reservation"]
    for change in ("enough", "shortage"):
        for variant in ("original", "scoped", "T-Cache"):
            with connections(True) as (db, writer, _):
                spec = tau_airline.Booking(action["arguments"], data, book, scoped=variant == "scoped")
                mode = "T-Cache" if variant == "T-Cache" else "BL-Semantic"
                job = tau_airline.sample(db, writer, spec, mode, change, delay)
            if variant == "scoped":
                trace = job["trace"][0]
                refs = trace["effective_reads"]["stats"]["effective_data_flow_data_reference_count"]
                if refs != 4 or job["model_calls"] != (3 if change == "enough" else 5):
                    raise ValueError("unexpected two-leg dependencies or inference count")
            yield dict(job, domain="airline", task_index=0, variant=variant)

    tasks, data, exchange = tau_retail.load_source(repo)
    for index, task in enumerate(tasks):
        order = ["original", "batch", "T-Cache"]
        for variant in order if index == 0 else reversed(order):
            with connections(True) as (db, writer, _):
                if variant == "batch":
                    db.execute("SET branchlab_g0.batch_initial_reads = on")
                mode = "T-Cache" if variant == "T-Cache" else "BL-Semantic"
                job = tau_retail.sample(db, writer, index, task, data, exchange, mode, "price", delay,
                                        workflow=RetailWorkflow(focused_task=index))
            yield dict(job, domain="retail", variant=variant)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--delay", type=int, default=3000)
    args = parser.parse_args()
    with args.out.open("x") as out:
        for job in screen(args.upstream, args.delay):
            if not job["oracle_pass"] or not job["acknowledged_by_deadline"] or not job["writer_first"]:
                raise ValueError("failed audit, deadline or writer schedule")
            out.write(dumps(job) + "\n")
            out.flush()
            print(job["domain"], job["task_index"], job["change"], job["variant"],
                  job["model_calls"], round(job["logical_total_ms"]), flush=True)
