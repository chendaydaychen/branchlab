"""Run the stage 21 baseline matrix on the two shared-capacity workloads."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Lock

from . import shared_capacity as cap
from .wallet_baselines import MODES, escrow, scheduled

STRATEGIES = MODES + ("BL-Auto",)


def batch(db, domain, mode, trial, delay, params):
    caps, amount, demand = params
    priority = None
    if mode.startswith(("Calvin-", "Aria-")) or mode == "Escrow":
        orders = [(amount, demand)]*4
        if mode == "Escrow":
            limits = {(a,b): n*q for a,n in enumerate(caps,1) for b,q in demand.items()}
            schema, jobs = escrow(db, orders, limits, delay)
        else:
            schema, jobs, priority = scheduled(db, orders, delay, mode, trial, capacities=caps)
        remaining = cap.audit(db, schema, jobs, caps, amount, demand)
    else:
        run = cap.race(db, "T-2PL-Wait" if mode == "T-2PL" else mode, 4, delay, caps, amount, demand)
        jobs, remaining = run["rows"], run["remaining"]
    if any(j["outcome"] != "COMMITTED" for j in jobs) or any(remaining):
        raise ValueError((domain, mode, remaining, [j["outcome"] for j in jobs]))
    order = sorted(range(4),key=lambda i: jobs[i]["commit_timestamp"])
    if priority is not None and priority != order:
        raise ValueError("unexpected serialization order")
    fields = ("start_ns","end_ns","model_calls","local_repairs","whole_restarts",
              "outcome","supply","cents","commit_timestamp")
    span = (max(j["end_ns"] for j in jobs)-min(j["start_ns"] for j in jobs))/1e9
    return dict(domain=domain,mode=mode,trial=trial,delay=delay,priority=priority,
                capacities=caps,demand=demand,amount=amount,order=order,span_s=span,
                jobs=[{k:j[k] for k in fields} for j in jobs],oracle_pass=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--upstream",type=Path,required=True)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--delay",type=int,default=3000)
    p.add_argument("--smoke",action="store_true")
    args = p.parse_args()
    tasks,data,book = cap.tau_airline.source(args.upstream)
    f = cap.tau_airline.Booking(tasks[0]["actions"][-1]["arguments"],data,book)
    quote = json.loads(f.oracle(f.seats))
    inputs = dict(airline=([2],sum(p["amount"] for p in quote["payment_history"])*100,
                           {i+1:f.count for i in range(len(f.seats))}),
                  warehouse=([2,2],sum(cap.PRICE[k]*n for k,n in cap.QTY.items()),cap.QTY))
    lock = Lock()

    def queue(pair):
        domain,trial = pair
        offset = 4*trial + 2*(domain=="warehouse")
        for mode in STRATEGIES[offset:]+STRATEGIES[:offset]:
            with cap.connections(True) as (db,_,_):
                r = batch(db,domain,mode,trial,args.delay,inputs[domain])
            with lock:
                print(json.dumps(r),file=out,flush=True)
                print(domain,trial,mode,round(r["span_s"],3),flush=True)

    with args.out.open("x") as out, ThreadPoolExecutor(6) as pool:
        list(pool.map(queue,[(d,t) for d in inputs for t in range(1 if args.smoke else 3)]))


if __name__=="__main__":
    main()
