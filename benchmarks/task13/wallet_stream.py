"""Closed-loop common ledger, four workers, unique full-redemption vouchers."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter
import json
import sys
import psycopg
from . import tau_wallet as w


def stream(mode, trial, seconds=24):
    with w.connections(True) as (db, _, _):
        s = w.create_ledger(db)
        clock = []
        start = Barrier(4, action=lambda: clock.append(perf_counter()), timeout=30)

        def worker(i):
            rows = []
            with psycopg.connect(db.info.dsn, autocommit=True) as client:
                w.configure_graph_plans(client, "compact")
                start.wait()
                while perf_counter()-clock[0] < seconds+4:
                    key = len(rows)*4+i+1
                    spec = w.Reservation(s,key,[1],100,{key:100})
                    auto = mode == "BL-Auto"
                    if auto:
                        spec.enable_set_validation()
                        spec.auto_repair = spec.compact_open = True
                    begin = perf_counter()-clock[0]
                    j = w.run(client,None,spec,"BL-Semantic" if auto else mode,
                              provider=spec.provider, model_delay=250, verify=False,
                              wait_for_locks=mode=="T-2PL", recoveries=9, deadline_s=60)
                    if j["outcome"] not in ("COMMITTED","READ_CONFLICT","RETRYABLE_DB_ERROR","REFRESH_REQUIRED"):
                        raise ValueError((mode,key,j["outcome"],j["reason"]))
                    rows.append(dict(key=key,start=begin,end=perf_counter()-clock[0],
                                     outcome=j["outcome"],calls=j["model_calls"]))
            return rows

        with ThreadPoolExecutor(4) as pool:
            jobs = sum(pool.map(worker,range(4)),[])
        committed = sorted(j["key"] for j in jobs if j["outcome"]=="COMMITTED")
        actual = db.execute(f"""SELECT a.id FROM {s}.allocations a JOIN {s}.payments p USING(id)
            JOIN {s}.claims c ON c.job=a.id WHERE c.resource=a.id AND c.units=100 AND a.supply=1
            AND c.supply=1 AND p.cents=100 AND a.xmin=p.xmin AND a.xmin=c.xmin ORDER BY 1""").fetchall()
        if [r[0] for r in actual]!=committed or any(db.execute(
            f"SELECT count(*) FROM {s}.{table}").fetchone()[0]!=len(committed)
            for table in ("allocations","payments","claims")):
            raise ValueError("publication mismatch")
        return dict(mode=mode,trial=trial,seconds=seconds,jobs=jobs,oracle_pass=True)


if __name__=="__main__":
    modes = ("T-2PL","T-OCC","BL-Auto")
    with open(sys.argv[1],"x") as out, ThreadPoolExecutor(3) as pool:
        for t in range(3):
            for row in pool.map(stream,modes[t:]+modes[:t],[t]*3):
                print(json.dumps(row),file=out,flush=True)
