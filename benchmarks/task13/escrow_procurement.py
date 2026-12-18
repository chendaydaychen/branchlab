"""Inventory escrow + full OCC versus semantic procurement, one buyer and one updater."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Lock
import sys

from .engines.occ import OCC
from .mechanism_benchmark import (UNIFIED_CASES, Procurement, ProcurementWorkflow,
                                  configure_graph_plans, connections, run, setup)
from .workloads import Stop


class StockOCC(OCC):
    held = None

    def invoke(self, event, context, **options):
        token = super().invoke(event, context, **options)
        if event == "L1":
            key = self.values[event]["server"]
            if self.db.execute(f"""UPDATE {self.task.schema}.stock SET owner=%s
                        WHERE id=%s AND owner IS NULL AND units>0""",
                        (self.logical_id,key)).rowcount != 1:
                raise Stop("READ_CONFLICT")
            self.held = key
        return token

    def commit(self):
        # Called inside the same transaction that inserted the validated order.
        if self.db.execute(f"""UPDATE {self.task.schema}.stock SET units=units-1,owner=NULL
                    WHERE id=%s AND owner=%s""",(self.held,self.logical_id)).rowcount != 1:
            raise Stop("READ_CONFLICT")
        return super().commit()

    def cancel(self):
        super().cancel()
        if self.held is not None:
            self.db.execute(f"UPDATE {self.task.schema}.stock SET owner=NULL WHERE owner=%s",
                            (self.logical_id,))


def measure(case, mode, delay, trial):
    name,scenario,weight = case
    with connections(True) as (db, writer, _):
        s = setup(db,32).schema
        task = Procurement(s,semantic_workflow=ProcurementWorkflow())
        db.execute(f"UPDATE {s}.servers SET weight=%s WHERE id='B'",(weight,))
        db.execute(f"UPDATE {s}.servers SET price=9000,memory=64 WHERE id LIKE 'Z%'")
        db.execute(f"CREATE TABLE {s}.stock(id text PRIMARY KEY,units int CHECK(units>=0),owner uuid)")
        db.execute(f"INSERT INTO {s}.stock SELECT id,1,NULL FROM {s}.servers")
        configure_graph_plans(db,"cached")
        result = run(db,writer,task,"T-OCC" if mode=="StockOCC" else mode,scenario,
                     model_delay=delay,occ_class=StockOCC if mode=="StockOCC" else OCC)
        if not result["oracle_pass"] or result["outcome"]!="COMMITTED":
            raise ValueError((name,mode,result["outcome"],result["reason"]))
        orders = db.execute(f"SELECT server_id,logistics_id,xmin::text FROM {s}.orders").fetchall()
        [(server,carrier,xid)] = orders
        if mode=="StockOCC":
            used = db.execute(f"SELECT id,units,owner,xmin::text FROM {s}.stock WHERE units<>1 OR owner IS NOT NULL").fetchall()
            if used != [(server,0,None,xid)]:
                raise ValueError(used)
        return dict(case=name,trial=trial,mode=mode,delay=delay,server=server,carrier=carrier,
                    seconds=result["logical_total_ms"]/1000,calls=result["model_calls"],
                    retries=result["whole_restarts"],repairs=result["local_repairs"],
                    oracle_pass=True)


if __name__=="__main__":
    delay = int(sys.argv[2])
    modes = ("StockOCC","BL-Semantic","T-OCC")
    lock = Lock()
    def series(case):
        for t in range(3 if delay==3000 else 1):
            for m in modes[t:]+modes[:t]:
                row = measure(case,m,delay,t)
                with lock:
                    print(json.dumps(row),file=out,flush=True)
    with open(sys.argv[1],"x") as out, ThreadPoolExecutor(6) as pool:
        list(pool.map(series,UNIFIED_CASES))
