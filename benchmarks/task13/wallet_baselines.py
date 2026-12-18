"""17E replay. Each batch owns its schema and has no outside writers."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
from threading import Barrier, Event, Lock
from time import perf_counter_ns, sleep
from uuid import uuid4

import psycopg

from . import tau_wallet as wallet
from .escrow_compare import escrow

MODES = wallet.MODES + ("T-Predicate", "Escrow", "Calvin-full", "Aria-full",
                        "Calvin-key", "Aria-key")


EXTENDED = MODES + ("BL-Batch", "BL-Chain")


def evaluate(client, spec, keyed, delay):
    sql = f"SELECT supply,resource,units FROM {spec.schema}.claims"
    rows = (client.execute(sql + " WHERE resource=ANY(%s)", (list(spec.demand),))
            if keyed else client.execute(sql))
    ledger = [dict(supply=a, resource=b, units=n) for a, b, n in rows]
    sleep(delay / 1000)
    choice = spec.provider("choose", {"inputs": [{"value": ledger}]})
    sleep(delay / 1000)
    return spec.provider("approve", {"inputs": [{"value": choice}]})


def publish(client, spec, result, attempt):
    s, i, supply = spec.schema, spec.job, result["supply"]
    with client.transaction():
        client.execute(f"INSERT INTO {s}.allocations VALUES (%s,%s)", (i, supply))
        client.execute(f"INSERT INTO {s}.payments VALUES (%s,%s)", (i, result["cents"]))
        for b in spec.demand:
            client.execute(f"INSERT INTO {s}.claims VALUES (%s,%s,%s,%s,%s)",
                           (10*i+b, i, b, supply, result[f"qty{b}"]))
        client.execute(f"INSERT INTO {s}.receipts VALUES (%s,%s,%s::jsonb)",
                       (uuid4(), attempt, json.dumps(result)))
    return dict(end_ns=perf_counter_ns(), outcome="COMMITTED", model_calls=2*attempt,
                local_repairs=0, whole_restarts=attempt-1, confirmation=result)


def certify(batch, reads, writes):
    # Basic Aria, without reordering. Include reservations of aborting writers.
    first = {}
    for rank, i in enumerate(batch):
        for key in writes[i]:
            first.setdefault(key, rank)
    return [i for rank, i in enumerate(batch)
            if all(first.get(key, rank) >= rank for key in reads[i] | writes[i])]


def scheduled(db, orders, delay, mode, trial, *, capacities=None):
    schema = wallet.create_ledger(db)
    limits = [1] if capacities is None else capacities
    specs = [wallet.Reservation(schema, i, limits, *order) for i, order in enumerate(orders)]
    n = len(specs)
    priority = [(trial+j) % n for j in range(n)]
    jobs = [None]*n
    keyed = mode.endswith("-key")
    with ExitStack() as stack:
        clients = [stack.enter_context(psycopg.connect(db.info.dsn, autocommit=True)) for _ in specs]
        pool = stack.enter_context(ThreadPoolExecutor(n))
        start = perf_counter_ns()
        # One predicate range per resource, including absent claims. Inserts
        # (even for declines) change range membership. All other keys are private.
        writes = [set(spec.demand) for spec in specs]
        universe = set.union(*writes)
        reads = writes if keyed else [universe]*n

        def compute(i):
            return evaluate(clients[i], specs[i], keyed, delay)

        if mode.startswith("Calvin"):
            done = [Event() for _ in specs]
            ready = Barrier(n, timeout=30)

            def worker(i):
                ready.wait()
                for j in priority[:priority.index(i)]:
                    if writes[j] & (reads[i] | writes[i]) or reads[j] & writes[i]:
                        if not done[j].wait(60):
                            raise TimeoutError("predecessor did not commit")
                jobs[i] = publish(clients[i], specs[i], compute(i), 1)
                done[i].set()

            list(pool.map(worker, priority))
        else:
            pending = priority
            epoch = 0
            while pending:
                epoch += 1
                # Phase barrier: no writes to the private ledger during evaluation.
                results = dict(zip(pending, pool.map(compute, pending)))
                winners = certify(pending, reads, writes)

                def commit(i):
                    jobs[i] = publish(clients[i], specs[i], results[i], epoch)

                list(pool.map(commit, winners))
                pending = [i for i in pending if i not in winners]
    for job, spec in zip(jobs, specs):
        job["start_ns"] = start
        if capacities is not None:
            job["confirmations"] = spec.confirmations
    return schema, jobs, priority


def replay(db, mode, delay, trial, actions, orders, data, book):
    if mode in wallet.MODES or mode in ("T-Predicate", "BL-Batch", "BL-Chain", "BL-Auto"):
        return wallet.race(db, mode, delay, actions, orders, data, book)
    if mode not in MODES:
        raise ValueError(mode)
    if mode == "Escrow":
        limits = {(1, b): n for _, demand in orders for b, n in demand.items()}
        schema, jobs = escrow(db, orders, limits, delay)
        priority = None
    else:
        schema, jobs, priority = scheduled(db, orders, delay, mode, trial)
    order, accepted = wallet.audit(db, schema, jobs, orders, actions, data, book)
    span = (max(j["end_ns"] for j in jobs)-min(j["start_ns"] for j in jobs))/1e9
    return dict(mode=mode, delay=delay, revision=wallet.REVISION, jobs=jobs, order=order,
                priority=priority, accepted=accepted, oracle_pass=True, span_s=span)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--delay", type=int, default=3000)
    parser.add_argument("--batch", action="store_true")
    parser.add_argument("--auto", action="store_true")
    args = parser.parse_args()
    modes = EXTENDED if args.batch else MODES
    if args.auto:
        modes = modes + ("BL-Auto",)
    tasks, data, book = wallet.source(args.upstream)
    lock = Lock()

    def queue(pair):
        case, trial = pair
        actions, orders = wallet.extract(tasks, data, case == "mixed")
        offset = 3*trial + (case == "mixed")
        for mode in modes[offset:] + modes[:offset]:
            with wallet.connections(True) as (db, _, _):
                row = replay(db, mode, args.delay, trial, actions, orders, data, book)
            with lock:
                print(json.dumps(dict(row, case=case, trial=trial)), file=out, flush=True)
                print(case, trial, mode, round(row["span_s"], 3), flush=True)

    with args.out.open("x") as out, ThreadPoolExecutor(6) as pool:
        list(pool.map(queue, [(c, t) for c in ("split", "mixed") for t in range(3)]))


if __name__ == "__main__":
    main()
