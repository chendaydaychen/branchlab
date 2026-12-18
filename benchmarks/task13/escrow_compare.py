"""O'Neil-style decrement-only escrow on the fixed-demand 17D/E workloads."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier
from time import perf_counter_ns, sleep
from uuid import uuid4

import psycopg

from . import shared_capacity as cap, tau_wallet as wallet


def reserve(db, spec):
    """Return None while the decision depends on outstanding reservations."""
    s = spec.schema
    with db.transaction():
        rows = db.execute(f"""SELECT supply,resource,balance FROM {s}.balances
            WHERE resource=ANY(%s) ORDER BY supply,resource FOR UPDATE""", (list(spec.demand),)).fetchall()
        held = dict(((a, b), n) for a, b, n in db.execute(
            f"SELECT supply,resource,sum(units) FROM {s}.pending GROUP BY 1,2"))
        upper = {(a, b): n for a, b, n in rows}
        for a in range(1, len(spec.capacities)+1):
            if any(upper[a, b] < n for b, n in spec.demand.items()):
                continue
            if any(upper[a, b]-held.get((a, b), 0) < n for b, n in spec.demand.items()):
                return None
            for b, n in spec.demand.items():
                db.execute(f"INSERT INTO {s}.pending VALUES (%s,%s,%s,%s)", (spec.job, a, b, n))
            return a
        return 0


def execute(db, spec, delay, barrier, *, reserved=None):
    s, i = spec.schema, spec.job
    barrier.wait(timeout=20)
    start = perf_counter_ns()
    try:
        allocation = reserved
        while allocation is None:
            allocation = reserve(db, spec)
            if allocation is not None:
                break
            if perf_counter_ns()-start > 45e9:
                raise TimeoutError("unresolved reservation")
            sleep(.02)
        wait_ms = (perf_counter_ns()-start)/1e6
        ledger = [dict(supply=a, resource=b, units=n) for a, b, n in db.execute(
            f"SELECT supply,resource,units FROM {s}.claims")]
        sleep(delay/1000)
        choice = spec.provider("choose", {"inputs": [{"value": ledger}]})
        if choice["supply"] != allocation:
            raise ValueError("reservation contradicts model")
        sleep(delay/1000)
        confirmation = spec.provider("approve", {"inputs": [{"value": choice}]})
        with db.transaction():
            pending = db.execute(f"DELETE FROM {s}.pending WHERE job=%s RETURNING resource,units", (i,)).fetchall()
            if dict(pending) != (spec.demand if allocation else {}):
                raise ValueError("lost reservation")
            for b, n in sorted(pending):
                if db.execute(f"UPDATE {s}.balances SET balance=balance-%s WHERE supply=%s AND resource=%s",
                              (n, allocation, b)).rowcount != 1:
                    raise ValueError("missing balance")
            db.execute(f"INSERT INTO {s}.allocations VALUES (%s,%s)", (i, allocation))
            db.execute(f"INSERT INTO {s}.payments VALUES (%s,%s)", (i, confirmation["cents"]))
            for b in spec.demand:
                db.execute(f"INSERT INTO {s}.claims VALUES (%s,%s,%s,%s,%s)",
                           (10*i+b, i, b, allocation, confirmation[f"qty{b}"]))
            db.execute(f"INSERT INTO {s}.receipts VALUES (%s,1,%s::jsonb)", (uuid4(), json.dumps(confirmation)))
        return dict(start_ns=start, end_ns=perf_counter_ns(), outcome="COMMITTED", model_calls=2,
                    local_repairs=0, whole_restarts=0, reservation_ms=wait_ms,
                    confirmation=confirmation, confirmations=spec.confirmations)
    except BaseException:
        db.execute(f"DELETE FROM {s}.pending WHERE job=%s", (i,))
        raise


def escrow(db, orders, limits, delay):
    s = cap.create_ledger(db)
    db.execute(f"""CREATE TABLE {s}.balances(supply int,resource int,balance int NOT NULL
                   CHECK(balance>=0),PRIMARY KEY(supply,resource))""")
    db.execute(f"CREATE TABLE {s}.pending(job int,supply int,resource int,units int,PRIMARY KEY(job,resource))")
    for (a, b), n in limits.items():
        db.execute(f"INSERT INTO {s}.balances VALUES (%s,%s,%s)", (a, b, n))
    barrier = Barrier(len(orders))

    def agent(i):
        amount, demand = orders[i]
        capacities = [limits[a, next(iter(demand))] // next(iter(demand.values()))
                      for a in sorted({k[0] for k in limits})]
        if any(limits[a, b] != count*n for a, count in enumerate(capacities, 1)
               for b, n in demand.items()):
            raise ValueError("incompatible resource quantities")
        spec = cap.Reservation(s, i, capacities, amount, demand)
        with psycopg.connect(db.info.dsn, autocommit=True) as client:
            return execute(client, spec, delay, barrier)

    with ThreadPoolExecutor(len(orders)) as pool:
        jobs = list(pool.map(agent, range(len(orders))))
    if db.execute(f"SELECT count(*) FROM {s}.pending").fetchone()[0]:
        raise ValueError("unreleased reservation")
    for a, b, n in db.execute(f"""SELECT supply,resource,balance+coalesce(
        (SELECT sum(units) FROM {s}.claims c WHERE c.supply=b.supply AND c.resource=b.resource),0)
        FROM {s}.balances b"""):
        if n != limits[a, b]:
            raise ValueError("balance mismatch")
    return s, jobs


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--upstream", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--delay", type=int, default=3000)
    p.add_argument("--trials", type=int, default=3)
    args = p.parse_args()
    tasks, data, book = wallet.source(args.upstream)

    def series(case):
        is_wallet = case in ("split", "mixed")
        if is_wallet:
            actions, orders = wallet.extract(tasks, data, case == "mixed")
            limits = {(1, b): n for _, demand in orders for b, n in demand.items()}
        else:
            caps = [2, 2] if case == "partial" else [4, 0]
            amount = sum(cap.PRICE[k]*n for k, n in cap.QTY.items())
            orders = [(amount, cap.QTY)]*4
            limits = {(a, k): c*n for a, c in enumerate(caps, 1) for k, n in cap.QTY.items()}
        for trial in range(args.trials):
            modes = ("Escrow", "BL-Set")
            for mode in modes[::-1] if trial % 2 else modes:
                with cap.connections(True) as (db, _, _):
                    if mode == "Escrow":
                        schema, jobs = escrow(db, orders, limits, args.delay)
                        if is_wallet:
                            wallet.audit(db, schema, jobs, orders, actions, data, book)
                        else:
                            cap.audit(db, schema, jobs, caps, amount, cap.QTY)
                    elif is_wallet:
                        jobs = wallet.race(db, mode, args.delay, actions, orders, data, book)["jobs"]
                    else:
                        jobs = cap.race(db, mode, 4, args.delay, caps, amount, cap.QTY)["rows"]
                    if not all(j["outcome"] == "COMMITTED" for j in jobs):
                        raise ValueError("incomplete batch")
                    span = (max(j["end_ns"] for j in jobs)-min(j["start_ns"] for j in jobs))/1e9
                    result = dict(case=case, trial=trial, mode=mode, delay=args.delay, span=span,
                                  calls=sum(j["model_calls"] for j in jobs), size=len(jobs),
                                  repairs=sum(j["local_repairs"] for j in jobs),
                                  reserve_ms=max(j.get("reservation_ms", 0) for j in jobs), audit=True)
                    print(json.dumps(result), file=out, flush=True)

    with args.out.open("x") as out, ThreadPoolExecutor(4) as pool:
        list(pool.map(series, ("split", "mixed", "partial", "full")))


if __name__ == "__main__":
    main()
