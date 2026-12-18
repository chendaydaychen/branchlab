"""Controlled full-ledger conflicts using the 17E reservation and payment path."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier, Lock

import psycopg
from . import tau_wallet as w


def batch(mode, n, k, delay, trial):
    with w.connections(True) as (db, _, _):
        s = w.create_ledger(db)
        hit = {(i+trial) % n for i in range(k)}
        def update():
            # One atomic external writer, always n positive redemptions.
            with db.transaction():
                for i in range(n):
                    db.execute(f"INSERT INTO {s}.claims VALUES (%s,%s,%s,1,100)",
                               (1000+i, 100+i, 1+i if i in hit else 101+i))
        start = Barrier(n, timeout=40)
        gate = Barrier(n, action=update, timeout=40)

        def agent(i):
            task = w.Reservation(s, i, [1], 100, {i+1: 100})
            auto = mode == "BL-Auto"
            if auto:
                task.enable_set_validation()
                task.auto_repair = task.compact_open = True
            def decide(event, ctx):
                result = task.provider(event, ctx)
                if event == "approve" and len(task.confirmations) == 1:
                    if result["supply"] != 1:
                        raise ValueError("unexpected initial decision")
                    gate.wait()
                return result
            with psycopg.connect(db.info.dsn, autocommit=True) as client:
                w.configure_graph_plans(client, "compact")
                j = w.run(client, None, task, "BL-Semantic" if auto else mode,
                          provider=decide, model_delay=delay, barrier=start, verify=False,
                          recoveries=9, deadline_s=150)
            if j["outcome"] != "COMMITTED" or task.confirmations[-1]["supply"] != int(i not in hit):
                raise ValueError((mode, i, j["outcome"], j["reason"]))
            return {key: j[key] for key in ("start_ns","end_ns","model_calls","whole_restarts","local_repairs")}

        with ThreadPoolExecutor(n) as pool:
            jobs = list(pool.map(agent, range(n)))
        rows = db.execute(f"""SELECT a.id,a.supply,p.cents,c.resource,c.units,c.supply,
             a.xmin=p.xmin AND a.xmin=c.xmin FROM {s}.allocations a
             JOIN {s}.payments p USING(id) JOIN {s}.claims c ON c.job=a.id ORDER BY a.id""").fetchall()
        expected = [(i, ok, 100*ok, i+1, 100*ok, ok, True)
                    for i in range(n) for ok in [int(i not in hit)]]
        if rows != expected or db.execute(f"SELECT count(*) FROM {s}.claims").fetchone()[0] != 2*n:
            raise ValueError("ledger mismatch")
        span = (max(j["end_ns"] for j in jobs)-min(j["start_ns"] for j in jobs))/1e9
        return dict(n=n,k=k,delay=delay,trial=trial,mode=mode,span_s=span,jobs=jobs,oracle_pass=True)


def points():
    return ([(4,k,3000) for k in range(5)] + [(n,0,3000) for n in (1,2,8)] +
            [(4,1,d) for d in (0,500,1000,5000)])


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("out", type=Path)
    p.add_argument("--smoke", action="store_true")
    args = p.parse_args()
    lock = Lock()
    def series(item):
        n,k,d = item
        for t in range(1 if args.smoke else 3):
            modes = ("BL-Auto","T-OCC")
            for m in modes if (t+k)%2 else reversed(modes):
                r = batch(m,n,k,d,t)
                with lock:
                    print(json.dumps(r), file=out, flush=True)
                    print(item,t,m,r["span_s"],flush=True)
    with args.out.open("x") as out, ThreadPoolExecutor(8) as pool:
        list(pool.map(series, [(4,1,50),(8,0,50)] if args.smoke else sorted(points(),reverse=True)))
