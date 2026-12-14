"""Atomic multi-order write sets for pinned retail tasks 23 and 29."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from .tau_retail import cents, connections, configure_graph_plans, dumps, load_source, Relation, run


class MultiOrder:
    execution = "post_activation"
    description = {"workflow": "confirm each retail action and publish all orders atomically"}

    def __init__(self, schema, task, data, tools):
        self.schema, self.task, self.data, self.tools = schema, task, data, tools
        self.actions = [a for a in task["actions"] if a["name"] in tools]
        self.parts = []
        for action in self.actions:
            args = action["arguments"]
            order = data["orders"][args["order_id"]]
            old, = [x for x in order["items"] if x["item_id"] in args["item_ids"]]
            self.parts.append((old, order))
        self.relations = (Relation(schema, "variants"), Relation(schema, "requests", True))
        self.read_events = tuple(f"read{i}" for i in range(len(self.parts)))
        self.providers = (("C1", "pruning", self.pruning),)
        self.semantic_workflow = self
        self.after_read = None
        self.confirmations = [[] for _ in self.parts]

    def pruning(self, ctx):
        reads = {n["event"]: n for n in ctx["sql"]}
        models = {n["event"]: n for n in ctx["llm"]}
        rules = []
        for i, event in enumerate(self.read_events):
            node = reads[event]
            rules.append(dict(source_sql_id=node["node_id"], target_llm_id=models[f"action{i}"]["node_id"],
                              table_id=node["record"]["logical_dependencies"][0]["table_id"],
                              remove_rows=dict(mode="except", row_ids=[{"id": r["id"]} for r in node["record"]["result_ref"]]),
                              remove_columns=["product"]))
        return dumps(dict(version=1, rules=rules))

    def accepts(self, old, opts):
        name = old["name"]
        if name == "Cycling Helmet":
            return opts == {"size": "M", "color": "red", "ventilation": "high"}
        if name == "Luggage Set":
            return opts == {"piece count": "2-piece", "color": "black", "material": "softshell"}
        if name == "Skateboard":
            return (opts["deck material"] == "bamboo" and
                    int(opts["length"].split()[0]) < int(old["options"]["length"].split()[0]))
        status = {"Grill": "delivered", "Garden Hose": "pending"}[name]
        references = [x["options"] for oid in self.data["users"][self.task["user_id"]]["orders"]
                      if self.data["orders"][oid]["status"] == status for x in self.data["orders"][oid]["items"]
                      if x["product_id"] == old["product_id"]]
        return opts in references

    def provider(self, event, context):
        i = int(event.removeprefix("action"))
        rows = context["inputs"][0]["value"]
        old, order = self.parts[i]
        candidates = [r for r in rows if r["available"] and self.accepts(old, json.loads(r["options"]))]
        skateboard = old["name"] == "Skateboard"
        chosen = sorted(candidates, key=lambda r: (-r["cents"] if skateboard else 0, r["id"]))[0]
        action = self.actions[i]
        args = dict(action["arguments"], new_item_ids=[chosen["id"]])
        product = deepcopy(self.data["products"][old["product_id"]])
        product["variants"][chosen["id"]]["price"] = chosen["cents"]/100
        fixture = dict(orders={order["order_id"]: deepcopy(order)}, products={old["product_id"]: product},
                       users={order["user_id"]: deepcopy(self.data["users"][order["user_id"]])})
        state = json.loads(self.tools[action["name"]](fixture, **args))
        offer = [dict(id=r["id"], options=json.loads(r["options"]), cents=r["cents"])
                 for r in sorted(candidates, key=lambda r: r["id"])] if skateboard else []
        proposal = dict(item=chosen["id"], cents=chosen["cents"], offer=json.dumps(offer),
                        state=json.dumps(state, sort_keys=True))
        if not self.confirmations[i] or self.confirmations[i][-1] != proposal:
            self.confirmations[i].append(proposal)
        return proposal

    def execute(self, engine, hook):
        catalog, dest = self.relations
        reads = [engine.read(ev, catalog, filter={"product": old["product_id"]})
                 for ev, (old, _) in zip(self.read_events, self.parts)]
        if self.after_read:
            trigger, self.after_read = self.after_read, None
            trigger()
        for i, (_, order) in enumerate(self.parts):
            node = engine.invoke(f"action{i}", self.actions[i]["name"], inputs=[reads[i]])
            engine.insert(f"write{i}", dest, {"id": order["order_id"]},
                          bindings=[dict(node=node, key=k, column=k) for k in ("item", "cents", "state", "offer")])


def sample(db, writer, task, data, tools, mode, change, delay):
    schema = "tau_"+uuid4().hex
    spec = MultiOrder(schema, task, data, tools)
    db.execute(f"CREATE SCHEMA {schema}")
    db.execute(f"CREATE TABLE {schema}.variants(id text PRIMARY KEY,product text,options text,available bool,cents int)")
    db.execute(f"CREATE TABLE {schema}.requests(id text PRIMARY KEY,item text,cents int,state text,offer text)")
    db.execute(f"CREATE TABLE {schema}.receipts(logical_id uuid PRIMARY KEY,attempt int,writes jsonb)")
    for old, _ in spec.parts:
        pid = old["product_id"]
        for k, v in data["products"][pid]["variants"].items():
            db.execute(f"INSERT INTO {schema}.variants VALUES(%s,%s,%s,%s,%s)",
                       (k, pid, json.dumps(v["options"]), v["available"], cents(v["price"])))
    keys = [a["arguments"]["new_item_ids"][0] for a in spec.actions]
    changed = {"none": [], "first": keys[:1], "all": keys, "rollback": []}[change]
    configure_graph_plans(db, "compact")
    future = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        def mutate():
            started = monotonic()
            updates = writer.execute(f"UPDATE {schema}.variants SET cents=cents+100 WHERE id=ANY(%s) RETURNING xmin",
                                     (changed,)).fetchall()
            if len(updates) != len(changed):
                raise ValueError("writer row count")
            return updates[0][0], (monotonic()-started)*1000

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
        spec.after_read = notify if changed else None
        job = run(db, None, spec, mode, model_delay=delay, provider=spec.provider, diagnose=True, verify=False,
                  fault="action1" if change == "rollback" else None)
        writer_xid, writer_ms = future.result() if future else (None, None)
    durable = db.execute(f"SELECT id,item,cents,state,offer,xmin::text,pg_xact_commit_timestamp(xmin) FROM {schema}.requests").fetchall()
    if change == "rollback":
        if durable or job["outcome"] != "MODEL_FAILED" or not spec.confirmations[0]:
            raise ValueError("partial multi-order publication or missed injected failure")
        return dict(job, oracle_pass=True, atomic_orders=0)
    if job["outcome"] != "COMMITTED" or len(durable) != len(spec.parts) or len({r[5] for r in durable}) != 1:
        raise ValueError(("atomic publication", job["outcome"], job["reason"]))
    writer_first = False
    if writer_xid:
        wt, = db.execute("SELECT pg_xact_commit_timestamp(%s::xid)", (writer_xid,)).fetchone()
        writer_first = wt < durable[0][6]
        if wt == durable[0][6] or writer_first != (mode != "T-2PL"):
            raise ValueError("writer order")
    fixture = dict(products={old["product_id"]: deepcopy(data["products"][old["product_id"]]) for old, _ in spec.parts},
                   orders={o["order_id"]: deepcopy(o) for _, o in spec.parts},
                   users={task["user_id"]: deepcopy(data["users"][task["user_id"]])})
    for i, (old, order) in enumerate(spec.parts):
        args = spec.actions[i]["arguments"]
        variant = fixture["products"][old["product_id"]]["variants"][keys[i]]
        if writer_first and keys[i] in changed:
            variant["price"] += 1
        expected = json.loads(tools[spec.actions[i]["name"]](fixture, **args))
        row, = [r for r in durable if r[0] == order["order_id"]]
        offers = [cents(Decimal(x)) for x in task.get("outputs", [])] if old["name"] == "Skateboard" else []
        if offers and writer_first and keys[i] in changed:
            offers[offers.index(max(offers))] += 100
        confirmed = spec.confirmations[i][-1]
        offered = json.loads(row[4])
        catalog = fixture["products"][old["product_id"]]["variants"]
        if any(o["options"] != catalog[o["id"]]["options"] or o["cents"] != cents(catalog[o["id"]]["price"])
               for o in offered) or len({o["id"] for o in offered}) != len(offered):
            raise ValueError("offered item and price mismatch")
        if (row[1:5] != (confirmed["item"], confirmed["cents"], confirmed["state"], confirmed["offer"])
                or json.loads(row[3]) != expected or row[1] != keys[i] or row[2] != cents(variant["price"])
                or sorted(o["cents"] for o in offered) != sorted(offers)):
            raise ValueError("tool output, offered prices or confirmation mismatch")
    return dict(job, oracle_pass=True, writer_ms=writer_ms, writer_first=writer_first,
                confirmations=[len(c) for c in spec.confirmations], atomic_orders=len(durable))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--upstream", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--delay", type=int, default=3000)
    p.add_argument("--trials", type=int, default=1)
    p.add_argument("--cases", nargs="+", choices=("none", "first", "all", "rollback"), default=["none", "first", "all"])
    a = p.parse_args()
    ids = (23, 29)
    tasks, data, tools = load_source(a.upstream, indices=ids, include_modify=True)
    modes = ("T-2PL", "T-OCC", "BL-Semantic")
    with a.out.open("x") as out:
        for trial in range(a.trials):
            for idx, task in zip(ids, tasks):
                for case in a.cases:
                    shift = (trial+idx)%len(modes)
                    for mode in modes[shift:]+modes[:shift]:
                        with connections(True) as (db, writer, _):
                            result = sample(db, writer, task, data, tools, mode, case, a.delay)
                        out.write(dumps(dict(result, task_index=idx, trial=trial, change=case))+"\n")
                        out.flush()
