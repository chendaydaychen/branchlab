"""Seeded commit-order checks for capacity reservations and retail exchanges."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from random import Random
from threading import Barrier
from time import sleep

import psycopg

from .shared_capacity import Reservation, configure_graph_plans, create_ledger, run
from .tau_mix import REVISION, connections, dumps, load_source
from .tau_native_stream import UPDATES, batch


def replay(history):
    demand = {int(k): v for k, v in history["demand"].items()}
    free = [{k: q * capacity for k, q in demand.items()} for capacity in history["capacities"]]
    jobs = history["rows"]
    expected = {i for i, job in enumerate(jobs) if job["outcome"] == "COMMITTED"}
    if any(job["outcome"].startswith("COMMIT_") for job in jobs):
        raise ValueError("unresolved commit")
    events = history["events"]
    if len({event["stamp"] for event in events}) != len(events):
        raise ValueError("ambiguous commit order")
    claims = []
    held = 0
    for event in sorted(events, key=lambda e: e["stamp"]):
        if "hold" in event:
            free[0][history["resource"]] += held - event["hold"]
            held = event["hold"]
            if min(free[0].values()) < 0:
                raise ValueError("external hold exceeded remaining capacity")
            continue
        job = event["job"]
        if job not in expected or event["payment"] != job or event["xid"] != event["paid_xid"]:
            raise ValueError(f"unmatched allocation or debit {event}")
        expected.remove(job)
        supply = next((i for i, stock in enumerate(free, 1)
                       if all(stock[k] >= q for k, q in demand.items())), 0)
        cents = history["amount"] if supply else 0
        approval = dict(supply=supply, cents=cents)
        for key, qty in demand.items():
            units = qty if supply else 0
            approval[f"qty{key}"] = units
            if supply:
                free[supply-1][key] -= units
            claims.append([10*job+key, job, key, supply, units, event["xid"]])
        if (event["supply"], event["cents"]) != (supply, cents) or jobs[job]["confirmations"][-1] != approval:
            raise ValueError(f"decision mismatch for {job}, expected {approval}")
    if expected or held or sorted(claims) != history["claims"]:
        raise ValueError("missing order, residual hold or partial claim")


def capacity(db, seed):
    rng = Random(seed)
    schema = create_ledger(db)
    size = 4
    demand = {k: rng.randint(2, 5) for k in range(1, rng.randint(2, 5)+1)}
    resource = rng.choice(list(demand))
    capacities = [rng.randint(1, 3), rng.randint(0, 2)]
    amount = rng.randrange(100, 100000)
    initial = capacities[0]*demand[resource]
    plan = [(0, initial), (rng.randint(90, 350), rng.randrange(1, initial)), (rng.randint(80, 450), 0)]
    delays = [rng.randint(5, 65) for _ in range(size)]
    ready = Barrier(size+1, timeout=15)
    inserted = Barrier(size+1, timeout=15)

    def agent(i):
        task = Reservation(schema, i, capacities, amount, demand)
        task.enable_set_validation()
        first = True

        def decide(event, context):
            nonlocal first
            if first:
                first = False
                ready.wait()
                inserted.wait()
            return task.provider(event, context)

        with psycopg.connect(db.info.dsn, autocommit=True) as client:
            configure_graph_plans(client, "compact")
            job = run(client, None, task, "BL-Semantic", provider=decide, model_delay=delays[i],
                      deadline_s=45, verify=False)
        return dict(job, confirmations=task.confirmations)

    events = []
    with ThreadPoolExecutor(max_workers=size) as pool:
        futures = [pool.submit(agent, i) for i in range(size)]
        ready.wait()
        for index, (pause, units) in enumerate(plan):
            sleep(pause/1000)
            if index == 0:
                stmt = f"INSERT INTO {schema}.claims VALUES(-1,-1,{resource},1,{units})"
            elif units:
                stmt = f"UPDATE {schema}.claims SET units={units} WHERE id=-1"
            else:
                stmt = f"DELETE FROM {schema}.claims WHERE id=-1"
            xid, = db.execute(stmt+" RETURNING pg_current_xact_id()::text").fetchone()
            stamp, = db.execute("SELECT pg_xact_commit_timestamp(%s::xid)", (xid,)).fetchone()
            events.append(dict(hold=units, xid=xid, stamp=stamp.isoformat()))
            if index == 0:
                inserted.wait()
        rows = [f.result() for f in futures]
    stored = db.execute(f"""SELECT a.id,p.id,a.supply,p.cents,a.xmin::text,p.xmin::text,
                            pg_xact_commit_timestamp(a.xmin) FROM {schema}.allocations a
                            FULL JOIN {schema}.payments p USING(id)""")
    for job, payment, supply, cents, xid, paid_xid, stamp in stored:
        events.append(dict(job=job, payment=payment, supply=supply, cents=cents,
                           xid=xid, paid_xid=paid_xid, stamp=stamp.isoformat() if stamp else None))
    claims = db.execute(f"SELECT id,job,resource,supply,units,xmin::text FROM {schema}.claims ORDER BY id")
    return dict(seed=seed, demand={str(k): q for k, q in demand.items()}, capacities=capacities,
                amount=amount, resource=resource, plan=plan, delays=delays, events=events,
                claims=[list(row) for row in claims], rows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--seeds", nargs="+", type=int, default=list(range(6)))
    args = parser.parse_args()
    args.out.mkdir(exist_ok=False)
    tasks, data, exchange = load_source(args.upstream)
    summary = []
    for seed in args.seeds:
        rng = Random(seed)
        changes = list(UPDATES)*2
        rng.shuffle(changes)
        schedule = [(i*90+rng.randint(35, 85), change) for i, change in enumerate(changes)]
        for workload in ("capacity", "retail"):
            path = args.out / f"{workload}-{seed}.json"
            with connections(True) as (db, writer, _):
                if workload == "capacity":
                    result = capacity(db, seed)
                else:
                    result = batch(db, writer, tasks, data, exchange, "focused", 55, 4, 50, 45,
                                   schedule=schedule)
                    result.update(seed=seed, revision=REVISION)
            path.write_text(dumps(result)+"\n")
            if workload == "capacity":
                replay(result)
            rows = result["rows"]
            item = dict(workload=workload, seed=seed, outcomes=Counter(j["outcome"] for j in rows),
                        repairs=sum(j["local_repairs"] for j in rows))
            print(item, flush=True)
            summary.append(item)
    (args.out/"summary.json").write_text(json.dumps(summary, indent=2)+"\n")


if __name__ == "__main__":
    main()
