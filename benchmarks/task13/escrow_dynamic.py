"""Two immutable candidate packages. The selected resource set is disclosed after inference."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier, Lock
from time import perf_counter_ns, sleep
from pathlib import Path
import sys
import psycopg
from . import shared_capacity as cap
from .escrow_compare import execute


def hold_candidates(db,s,i):
    # Hold a full package on each still feasible candidate, or wait for pending claims.
    with db.transaction():
        rows = db.execute(f"""SELECT resource,balance FROM {s}.balances
                            ORDER BY resource FOR UPDATE""").fetchall()
        held = dict(db.execute(f"SELECT resource,sum(units) FROM {s}.pending GROUP BY resource"))
        need = dict(db.execute(f"SELECT resource,qty FROM {s}.catalog"))
        if any(b>=need[k] and b-held.get(k,0)<need[k] for k,b in rows):
            return False
        for k,b in rows:
            if b>=need[k]:
                db.execute(f"INSERT INTO {s}.pending VALUES (%s,1,%s,%s)",(i,k,need[k]))
        return True


def batch(db,domain,demand,amount,skew,trial,mode,delay):
    s = cap.create_ledger(db)
    packages = [{k+p*len(demand):q for k,q in demand.items()} for p in (0,1)]
    db.execute(f"CREATE TABLE {s}.catalog(package int,resource int PRIMARY KEY,qty int)")
    db.execute(f"CREATE TABLE {s}.balances(supply int,resource int PRIMARY KEY,balance int CHECK(balance>=0))")
    db.execute(f"CREATE TABLE {s}.pending(job int,supply int,resource int,units int,PRIMARY KEY(job,resource))")
    for p,items in enumerate(packages):
        for k,q in items.items():
            db.execute(f"INSERT INTO {s}.catalog VALUES (%s,%s,%s)",(p,k,q))
            db.execute(f"INSERT INTO {s}.balances VALUES (1,%s,%s)",(k,2*q))
    gate = Barrier(4,timeout=30)

    def agent(i):
        with psycopg.connect(db.info.dsn,autocommit=True) as c:
            cap.configure_graph_plans(c,"compact")
            gate.wait()
            start = perf_counter_ns()
            candidates = c.execute(f"SELECT package,resource,qty FROM {s}.catalog").fetchall()
            if mode=="early":
                while not hold_candidates(c,s,i):
                    if perf_counter_ns()-start>45e9:
                        raise TimeoutError("candidate wait")
                    sleep(.02)
            ready = perf_counter_ns()
            sleep(delay/1000)
            p = int((i+trial)%4 >= (3 if skew else 2))
            items = {k:q for pkg,k,q in candidates if pkg==p}
            spec = cap.Reservation(s,i,[2],amount,items)
            if mode=="auto":
                spec.enable_set_validation()
                spec.compact_open = spec.auto_repair = True
                job = cap.run(c,None,spec,"BL-Semantic",provider=spec.provider,model_delay=delay,
                              deadline_s=60,verify=False)
            else:
                allocation = None
                if mode=="early":
                    with c.transaction():
                        c.execute(f"DELETE FROM {s}.pending WHERE job=%s AND NOT(resource=ANY(%s))",
                                  (i,list(items)))
                        allocation = int(bool(c.execute(f"SELECT 1 FROM {s}.pending WHERE job=%s",(i,)).fetchone()))
                job = execute(c,spec,delay,Barrier(1),reserved=allocation)
            if job["outcome"]!="COMMITTED":
                raise ValueError((mode,job["outcome"],job.get("reason")))
            return dict(package=p,start=start,end=job["end_ns"],calls=1+job["model_calls"],
                        wait_ms=(ready-start)/1e6+job.get("reservation_ms",0),
                        confirmation=spec.confirmations[-1])

    with ThreadPoolExecutor(4) as pool:
        jobs = list(pool.map(agent,range(4)))
    remaining = [2,2]
    expected = []
    results = db.execute(f"""SELECT a.id,a.supply,p.cents,a.xmin::text,p.xmin::text,
        pg_xact_commit_timestamp(a.xmin) FROM {s}.allocations a JOIN {s}.payments p USING(id)
        ORDER BY 6""").fetchall()
    if sorted(r[0] for r in results)!=list(range(4)) or len({r[-1] for r in results})!=4:
        raise ValueError("commit history")
    for i,a,cents,x,y,stamp in results:
        p = jobs[i]["package"]
        ok = int(remaining[p]>0)
        remaining[p]-=ok
        if not stamp or x!=y or a!=ok or cents!=ok*amount or jobs[i]["confirmation"]["supply"]!=a:
            raise ValueError("inconsistent decision")
        expected.extend((i,k,a,q*a,x) for k,q in packages[p].items())
    if sorted(expected)!=sorted(db.execute(f"SELECT job,resource,supply,units,xmin::text FROM {s}.claims")):
        raise ValueError("claim audit")
    if mode!="auto":
        if db.execute(f"SELECT count(*) FROM {s}.pending").fetchone()[0]:
            raise ValueError("unreleased")
        if dict(db.execute(f"SELECT resource,balance FROM {s}.balances"))!={k:q*remaining[p] for p in (0,1) for k,q in packages[p].items()}:
            raise ValueError("balance audit")
    return dict(case=domain+("-skew" if skew else "-even"),mode=mode,trial=trial,delay=delay,
                jobs=jobs,seconds=(max(j["end"] for j in jobs)-min(j["start"] for j in jobs))/1e9,
                calls=sum(j["calls"] for j in jobs),accepted=4-sum(remaining),oracle_pass=True)


if __name__=="__main__":
    delay = int(sys.argv[2])
    tasks,data,book = cap.tau_airline.source(Path(sys.argv[3]))
    f = cap.tau_airline.Booking(tasks[0]["actions"][-1]["arguments"],data,book)
    quote = json.loads(f.oracle(f.seats))
    inputs = dict(airline=({i+1:f.count for i in range(len(f.seats))},sum(p["amount"] for p in quote["payment_history"])*100),
                  warehouse=(cap.QTY,sum(cap.PRICE[k]*n for k,n in cap.QTY.items())))
    modes = ("early","late","auto")
    lock = Lock()
    def series(pair):
        d,skew = pair
        for t in range(3 if delay==3000 else 1):
            for m in modes[t:]+modes[:t]:
                with cap.connections(True) as (db,_,_):
                    r = batch(db,d,*inputs[d],skew,t,m,delay)
                with lock:
                    print(json.dumps(r),file=out,flush=True)
    with open(sys.argv[1],"x") as out, ThreadPoolExecutor(4) as pool:
        list(pool.map(series,[(d,s) for d in inputs for s in (False,True)]))
