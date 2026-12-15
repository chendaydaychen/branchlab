"""TPC-C-derived order entry with two sourcing decisions and append-only reservations."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from branchlab.exact_json import dumps
from .concurrent_agents import configure_graph_plans, connections
from .runner import run
from .workloads import Relation, Stop


MODES = ("T-OCC", "T-2PL", "T-SSI", "T-Cache", "BL-Semantic")
# Each requested item must leave three units in the chosen warehouse.
GROUPS = ((1, 2, 3), (4, 5))
QTY = {1: 4, 2: 2, 3: 1, 4: 4, 5: 3}
PRICE = {1: 1250, 2: 750, 3: 400, 4: 1850, 5: 900}
CHANGES = {"none": (), "irrelevant": (16,), "boundary": (11,), "switch": (11,),
           "both": (11, 14), "rollback": ()}


class NewOrder:
    execution = "post_activation"
    description = {"workflow": "source each group locally if feasible, then confirm"}
    read_events = ("read0", "read1")
    pure_events = ("source0", "source1")

    def __init__(self, db, *, abort_after_line=False):
        self.abort_after_line = abort_after_line
        self.schema = s = "warehouse_" + uuid4().hex
        self.semantic_workflow = self
        self.providers = (("C1", "pruning", self.prune), ("C2", "svn", self.guards))
        self.after_read = None
        self.confirmations = []
        self.relations = (Relation(s, "stock"), Relation(s, "orders", True),
                          Relation(s, "new_order", True), Relation(s, "order_line", True))
        db.execute(f"CREATE SCHEMA {s}")
        db.execute(f"CREATE TABLE {s}.stock(id int PRIMARY KEY, warehouse int, item int, batch int, units int)")
        db.execute(f"CREATE TABLE {s}.orders(id int PRIMARY KEY, district int, customer int, total int, routing text)")
        db.execute(f"CREATE TABLE {s}.new_order(id int PRIMARY KEY)")
        db.execute(f"CREATE TABLE {s}.order_line(id int PRIMARY KEY, order_id int, item int, supply int, qty int, amount int)")
        db.execute(f"CREATE TABLE {s}.receipts(logical_id uuid PRIMARY KEY,attempt int,writes jsonb)")
        db.execute(f"""INSERT INTO {s}.stock
                       SELECT 10*w+i,w,i,CASE WHEN i<=3 OR i=6 THEN 0 ELSE 1 END,10
                       FROM generate_series(1,2) w CROSS JOIN generate_series(1,6) i""")
        db.execute(f"""CREATE VIEW {s}.balance AS SELECT s.id,s.units-coalesce(sum(l.qty),0) AS remaining
                       FROM {s}.stock s LEFT JOIN {s}.order_line l ON l.item=s.item AND l.supply=s.warehouse
                       GROUP BY s.id""")

    def edges(self, execution):
        reads = {n["event"]: n for n in execution["sql"]}
        models = {n["event"]: n for n in execution["llm"]}
        for i, items in enumerate(GROUPS):
            node = reads[self.read_events[i]]
            rows = [r for r in node["record"]["result_ref"] if r["item"] in items]
            yield (node["node_id"], models[self.pure_events[i]]["node_id"],
                   node["record"]["logical_dependencies"][0]["table_id"], rows)

    def prune(self, execution):
        rules = [dict(source_sql_id=src, target_llm_id=dest, table_id=table,
                      remove_rows=dict(mode="except", row_ids=[{"id": r["id"]} for r in rows]))
                 for src, dest, table, rows in self.edges(execution)]
        return dumps(dict(version=1, rules=rules))

    def guards(self, context):
        rules = []
        for src, dest, table, rows in self.edges(context["execution"]):
            for row in rows:
                minimum = QTY[row["item"]] + 3
                binding = dict(name="units", source_sql_id=src, table_id=table,
                               row_id={"id": row["id"]}, column_id="units")
                predicate = dict(op="gt" if row["units"] >= minimum else "le",
                                 args=[{"ref": "units"}, {"const": {"type": "numeric", "value": str(minimum-1)}}])
                rules.append(dict(rule_id="capacity"+str(row["id"]), protected_result=dest,
                                  bindings=[binding], predicate=predicate))
        return dumps(dict(version=1, rules=rules))

    def provider(self, event, context):
        inputs = [i["value"] for i in context["inputs"]]
        if event in self.pure_events:
            items = GROUPS[self.pure_events.index(event)]
            stock = {(r["warehouse"], r["item"]): r["units"] for r in inputs[0]}
            for warehouse in (1, 2):
                if all(stock[warehouse, item] >= QTY[item]+3 for item in items):
                    return {"supply": warehouse}
            raise ValueError("fixture requires a feasible warehouse")
        proposal = dict(total=sum(QTY[i]*PRICE[i] for i in QTY),
                        routing=",".join(str(x["supply"]) for x in inputs))
        self.confirmations.append(proposal)
        return proposal

    def execute(self, engine, hook):
        stock, orders, pending, lines = self.relations
        reads = [engine.read(name, stock, filter={"batch": i}) for i, name in enumerate(self.read_events)]
        if self.after_read:
            notify, self.after_read = self.after_read, None
            notify()
        sources = [engine.invoke(event, "select supply warehouse", inputs=[r])
                   for event, r in zip(self.pure_events, reads)]
        approval = engine.invoke("approval", "confirm amount and routing", inputs=sources)
        engine.insert("header", orders, dict(id=1, district=1, customer=101),
                      bindings=[dict(node=approval, key=k, column=k) for k in ("total", "routing")])
        engine.insert("pending", pending, dict(id=1), controls=[approval])
        for source, items in zip(sources, GROUPS):
            for item in items:
                engine.insert(f"line{item}", lines, dict(id=item, order_id=1, item=item,
                              qty=QTY[item], amount=PRICE[item]*QTY[item]),
                              bindings=[dict(node=source, key="supply", column="supply")])
                if self.abort_after_line and item == 1:
                    raise Stop("INJECTED_ABORT")

    def protect_commit(self, db, values):
        db.execute(f"SELECT id FROM {self.schema}.stock WHERE item<=5 FOR SHARE").fetchall()


def sample(db, writer, mode, case, delay):
    task = NewOrder(db, abort_after_line=case == "rollback")
    s = task.schema
    configure_graph_plans(db, "compact")
    if mode == "T-SSI":
        writer.execute("SET default_transaction_isolation='serializable'")
    keys = CHANGES[case]
    units = 7 if case == "boundary" else 6
    future = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        def mutate():
            start = monotonic()
            rows = writer.execute(f"UPDATE {s}.stock SET units=%s WHERE id=ANY(%s) RETURNING xmin",
                                  (units, list(keys))).fetchall()
            if len(rows) != len(keys):
                raise ValueError("missing external update")
            return rows[0][0], (monotonic()-start)*1000

        def notify():
            nonlocal future
            future = pool.submit(mutate)
            if mode != "T-2PL":
                future.result()
                return
            until = monotonic()+5
            while not db.execute("SELECT pg_backend_pid()=ANY(pg_blocking_pids(%s))",
                                 (writer.info.backend_pid,)).fetchone()[0]:
                if future.done() or monotonic() > until:
                    raise ValueError("expected blocked writer")
                sleep(.005)

        task.after_read = notify if keys else None
        job = run(db, None, task, mode, model_delay=delay, provider=task.provider, deadline_s=45,
                  verify=False, diagnose=True)
        xid, elapsed = future.result() if future else (None, None)
    header = db.execute(f"SELECT id,district,customer,total,routing,xmin::text,pg_xact_commit_timestamp(xmin) FROM {s}.orders").fetchall()
    pending = db.execute(f"SELECT id,xmin::text FROM {s}.new_order").fetchall()
    lines = db.execute(f"SELECT id,order_id,item,supply,qty,amount,xmin::text FROM {s}.order_line ORDER BY id").fetchall()
    balance = dict(db.execute(f"SELECT id,remaining FROM {s}.balance").fetchall())
    expected = {10*w+i: (units if 10*w+i in keys else 10) for w in (1, 2) for i in range(1, 7)}
    if case == "rollback":
        if header or pending or lines or balance != expected or job["outcome"] != "INJECTED_ABORT":
            raise ValueError("rollback failed")
        return dict(job, case=case, oracle_pass=True)
    if not job["acknowledged_by_deadline"] or len(header) != 1:
        raise ValueError((mode, case, job["outcome"], job["reason"]))
    order_xid, at = header[0][-2:]
    first = False
    if xid:
        changed, = db.execute("SELECT pg_xact_commit_timestamp(%s::xid)", (xid,)).fetchone()
        first = changed < at
        if changed == at or first != (mode != "T-2PL"):
            raise ValueError("unexpected writer order")
    route = (2 if first and case in ("switch", "both") else 1, 2 if first and case == "both" else 1)
    routing = f"{route[0]},{route[1]}"
    total = sum(PRICE[i]*q for i, q in QTY.items())
    if (header[0][:5] != (1, 1, 101, total, routing) or pending != [(1, order_xid)]
            or task.confirmations[-1] != dict(total=total, routing=routing)):
        raise ValueError("header, pending order or confirmation mismatch")
    expected_lines = []
    for i, q in QTY.items():
        warehouse = route[int(i > 3)]
        expected[10*warehouse+i] -= q
        expected_lines.append((i, 1, i, warehouse, q, q*PRICE[i], order_xid))
    if lines != expected_lines or balance != expected or min(balance.values()) < 0:
        raise ValueError("line, atomicity or stock mismatch")
    return dict(job, case=case, oracle_pass=True, writer_first=first, writer_ms=elapsed,
                routing=routing, order_xid=order_xid, remaining={str(k): v for k, v in balance.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--delay", type=int, default=3000)
    parser.add_argument("--cases", nargs="+", choices=CHANGES, default=list(CHANGES)[:-1])
    args = parser.parse_args()
    with args.out.open("x") as out:
        for i, case in enumerate(args.cases):
            shift = i % len(MODES)
            for mode in MODES[shift:] + MODES[:shift]:
                with connections(True) as (db, writer, _):
                    job = sample(db, writer, mode, case, args.delay)
                out.write(dumps(job)+"\n")
                out.flush()
                print(case, mode, job["outcome"], job["model_calls"], round(job["logical_total_ms"]), flush=True)


if __name__ == "__main__":
    main()
