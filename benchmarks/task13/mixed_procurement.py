"""Four buyers, two interchangeable SKUs, two units each, one attribute updater."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier, Event, Lock
from time import perf_counter, sleep
import sys
import psycopg
from .mechanism_benchmark import connections, configure_graph_plans, setup, run, prune, guards
from .engines.occ import OCC
from .workloads import Relation, TASK, choose, Stop
from examples.graph_generations import candidate_contract

MODES = ("T-2PL","T-OCC","T-SSI","T-Repair","Escrow-OCC","BL-Semantic")
CASES = {"stock":None,"budget":"price=9000","weight":"weight=35"}


class Reserved(OCC):
    held = None

    def begin(self):
        super().begin()
        s = self.task.schema
        # Reserve one of four interchangeable units. Both models always
        # satisfy the procurement constraints across the allowed mutations.
        with self.db.transaction():
            self.db.execute(f"LOCK TABLE {s}.tokens IN EXCLUSIVE MODE")
            row = self.db.execute(f"SELECT id FROM {s}.tokens WHERE owner IS NULL ORDER BY id LIMIT 1").fetchone()
            if not row:
                raise Stop("READ_CONFLICT")
            self.held = row[0]
            self.db.execute(f"UPDATE {s}.tokens SET owner=%s WHERE id=%s",(self.logical_id,self.held))
        self.task.reserved = 1+self.held//2

    def commit(self):
        if self.db.execute(f"""UPDATE {self.task.schema}.tokens SET consumed=true
            WHERE id=%s AND owner=%s AND NOT consumed""",(self.held,self.logical_id)).rowcount!=1:
            raise Stop("READ_CONFLICT")
        return super().commit()

    def cancel(self):
        super().cancel()
        if self.held is not None:
            self.db.execute(f"UPDATE {self.task.schema}.tokens SET owner=NULL WHERE owner=%s AND NOT consumed",
                            (self.logical_id,))


class ReservedPoint(Reserved):
    def read_changed(self, read, rows):
        # OCC.certify already checks destination keys under the publication
        # locks. An unrelated insert cannot change a private insert's intent.
        return "values" not in read["parameters"] and super().read_changed(read, rows)


class Buyer:
    execution = "certify_first"
    append_only = True
    description = TASK
    read_events = ("Q1","Q2","stock")
    providers = (("C1","pruning",prune),("C2","svn",guards),("C3","reuse",candidate_contract))
    set_guards = {"stock":dict(consumer="L1",output="supply",choices=[
        [dict(agg="count",where={"supply":i},op="le",limit=1)] for i in (1,2)])}

    def __init__(self,s,i,signal):
        self.semantic_workflow = self
        self.schema,self.i,self.signal = s,i,signal
        self.reserved = None
        self.relations = tuple(Relation(s,k,k in ("claims","orders"))
                               for k in ("servers","logistics","claims","orders"))

    def decide(self,event,view):
        if event=="L2":
            return choose(event,view)
        servers = view["inputs"][0]["value"]
        claims = [] if self.reserved else view["inputs"][1]["value"]
        for n in (1,2):
            key = "AB"[n-1]
            if ((not self.reserved or n==self.reserved) and sum(r["supply"]==n for r in claims)<2
                    and any(r["id"]==key and r["price"]<=10000 and r["memory"]>=64 for r in servers)):
                return dict(server=key,supply=n)
        raise Stop("NO_SOLUTION")

    def execute(self,e,hook):
        a,b,c,d = self.relations
        q = e.read("Q1",a)
        inputs = [q] if self.reserved else [q,e.read("stock",c)]
        self.signal.set()
        x = e.invoke("L1","choose in-stock server",inputs=inputs)
        y = e.invoke("L2","choose carrier",inputs=[q,x,e.read("Q2",b,controls=[x])])
        e.insert("debit",c,{"id":self.i},bindings=[dict(node=x,key="supply",column="supply")])
        e.insert("Q3",d,{"id":self.i},bindings=[dict(node=x,key="server",column="server_id"),
                                              dict(node=y,key="logistics",column="logistics_id")])

    def protect_commit(self,db,values):
        pass  # SSI covers the claims predicate and the updater reads orders.


def batch(db,mode,case,trial,delay):
    s = setup(db,2).schema
    db.execute(f"CREATE TABLE {s}.claims(id int PRIMARY KEY,supply int)")
    db.execute(f"CREATE TABLE {s}.tokens(id int PRIMARY KEY,owner uuid,consumed bool DEFAULT false)")
    db.execute(f"INSERT INTO {s}.tokens(id) SELECT generate_series(0,3)")
    gate,signal = Barrier(4),Event()
    def update():
        if CASES[case] is None:
            return 0
        if not signal.wait(30):
            raise TimeoutError("no read")
        sleep(delay/2000)
        start = perf_counter()
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
            db.execute(f"SELECT count(*) FROM {s}.orders").fetchone()
            db.execute(f"UPDATE {s}.servers SET {CASES[case]} WHERE id='A'")
        return perf_counter()-start

    def agent(i):
        task = Buyer(s,i,signal)
        with psycopg.connect(db.info.dsn,autocommit=True) as c:
            configure_graph_plans(c,"compact")
            esc = mode in ("Escrow-OCC","Escrow-point")
            r = run(c,None,task,"T-OCC" if esc else mode,provider=task.decide,model_delay=delay,
                    wait_for_locks=mode=="T-2PL",occ_class=ReservedPoint if mode=="Escrow-point" else Reserved if esc else OCC,
                    barrier=gate,verify=False,deadline_s=100,recoveries=6)
        if r["outcome"]!="COMMITTED":
            raise ValueError((mode,case,i,r["outcome"],r["reason"]))
        return {k:r[k] for k in ("model_calls","local_repairs","whole_restarts","start_ns","end_ns")}
    with ThreadPoolExecutor(5) as pool:
        writer = pool.submit(update)
        jobs = list(pool.map(agent,range(4)))
        write_s = writer.result()
    stamp = db.execute(f"SELECT pg_xact_commit_timestamp(xmin) FROM {s}.servers WHERE id='A'").fetchone()[0]
    rows = db.execute(f"""SELECT o.id,o.server_id,o.logistics_id,c.supply,o.xmin=c.xmin,
        pg_xact_commit_timestamp(o.xmin) FROM {s}.orders o JOIN {s}.claims c USING(id) ORDER BY 6""").fetchall()
    if sorted(r[0] for r in rows)!=list(range(4)) or sorted(r[3] for r in rows)!=[1,1,2,2]:
        raise ValueError(("inventory",rows))
    for i,server,carrier,n,atomic,ts in rows:
        heavy = case=="weight" and server=="A" and ts>stamp
        if not atomic or server!="AB"[n-1] or carrier not in ("X","Y") or (heavy and carrier!="Y"):
            raise ValueError((case,mode,rows,stamp))
    if mode in ("Escrow-OCC","Escrow-point"):
        if db.execute(f"""SELECT count(*) FROM {s}.tokens t JOIN {s}.claims c
             ON c.xmin=t.xmin AND c.supply=1+t.id/2 WHERE consumed""").fetchone()[0]!=4:
            raise ValueError("token audit")
    return dict(case=case,mode=mode,trial=trial,delay=delay,writer_s=write_s,jobs=jobs,
                before_update=sum(r[-1]<stamp for r in rows) if CASES[case] else None,
                span=(max(j["end_ns"] for j in jobs)-min(j["start_ns"] for j in jobs))/1e9,
                decisions=[r[1]+r[2] for r in rows],audit=True)


if __name__=="__main__":
    delay = int(sys.argv[2])
    lock = Lock()
    def series(pair):
        case,t = pair
        offset = 2*t+list(CASES).index(case)
        for mode in (("Escrow-point",) if "--point" in sys.argv else MODES[offset:]+MODES[:offset]):
            with connections(True) as (db,_,_):
                r = batch(db,mode,case,t,delay)
            with lock:
                print(json.dumps(r),file=out,flush=True)
                print(case,t,mode,round(r["span"],2),flush=True)
    with open(sys.argv[1],"x") as out, ThreadPoolExecutor(6) as pool:
        list(pool.map(series,[(c,t) for t in range(3 if delay==3000 else 1) for c in CASES]))
