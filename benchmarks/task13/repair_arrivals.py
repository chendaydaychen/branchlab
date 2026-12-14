"""Open-loop procurement orders sharing a catalog, carrier table and order table."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

import psycopg

from branchlab.exact_json import dumps
from .concurrent_agents import sleep_until
from .mechanism_benchmark import Procurement, configure_graph_plans, connections, run, setup
from .workloads import now


@dataclass(frozen=True)
class SharedOrder(Procurement):
    point_orders: bool = False

    @property
    def relations(self):
        relations = super().relations
        if self.point_orders:
            return (*relations[:-1], replace(relations[-1], point_key=self.order_id))
        return relations


def cohort(db, writer, mode, weight, point_orders):
    task = SharedOrder(setup(db, 2).schema, execution="post_activation", point_orders=point_orders)
    db.execute(f"UPDATE {task.schema}.servers SET weight=%s WHERE id='B'", (weight,))
    delay, interval, jobs = 750, 150, 6
    with ExitStack() as stack:
        clients = [stack.enter_context(psycopg.connect(db.info.dsn, autocommit=True)) for _ in range(jobs)]
        for client in clients:
            configure_graph_plans(client, "cached")
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=jobs+1))
        epoch = now() + 200_000_000

        def mutate():
            sleep_until(epoch + 850_000_000)
            start = now()
            xid, = writer.execute(f"UPDATE {task.schema}.servers SET price=12000 WHERE id='A' "
                                  "RETURNING xmin").fetchone()
            latency = (now()-start)/1e6
            timestamp, = writer.execute("SELECT pg_xact_commit_timestamp(%s::xid)", (xid,)).fetchone()
            return timestamp, latency

        def execute(i):
            arrival = epoch + i*interval*1_000_000
            sleep_until(arrival)
            return run(clients[i], None, replace(task, order_id=i+1), mode, arrival_ns=arrival,
                       model_delay=delay, verify=False, deadline_s=12)

        update = pool.submit(mutate)
        futures = [pool.submit(execute, i) for i in range(jobs)]
        results = [f.result() for f in futures]
        changed, writer_ms = update.result()
    orders = {i: (server, carrier, timestamp) for i, server, carrier, timestamp in db.execute(
        f"SELECT id,server_id,logistics_id,pg_xact_commit_timestamp(xmin) FROM {task.schema}.orders")}
    if set(orders) - set(range(1, jobs+1)):
        raise ValueError("unexpected order")
    for i, job in enumerate(results, 1):
        order = orders.get(i)
        if job["outcome"] == "COMMITTED":
            server, carrier, at = order
            expected_carrier = "Y" if server == "B" and weight > 30 else "X"
            valid = at != changed and server in (("A", "B") if at < changed else ("B",)) and carrier == expected_carrier
        else:
            valid = order is None and not job["outcome"].startswith("COMMIT_")
        if not valid:
            raise ValueError(f"order {i} failed commit-time audit")
        job.update(order_id=i, oracle_pass=valid, order=list(order[:2]) if order else None)
    span = (max(job["end_ns"] for job in results)-epoch)/1e9
    return dict(strategy=mode, weight=weight, point_orders=point_orders, model_delay=delay, interval_ms=interval, rows=results,
                writer_ms=writer_ms, span_s=span, writer_commit=changed.isoformat())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--point-orders", action="store_true", help="Register the declared output order ID for each job")
    args = parser.parse_args()
    modes = ("T-2PL", "T-OCC", "BL-Semantic")
    with args.out.open("x") as out:
        for trial in range(args.trials):
            shift = trial % len(modes)
            for weight in (20, 35):
                for mode in modes[shift:] + modes[:shift]:
                    with connections(True) as (db, writer, _):
                        result = cohort(db, writer, mode, weight, args.point_orders)
                    out.write(dumps(dict(result, trial=trial)) + "\n")
                    out.flush()


if __name__ == "__main__":
    main()
