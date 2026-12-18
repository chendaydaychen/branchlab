"""Concurrent reservation of one flight itinerary or a five-item warehouse basket."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg

from . import tau_airline
from .warehouse_order import MODES, QTY, PRICE, Relation, configure_graph_plans, connections, dumps, run


class Reservation:
    append_only = False
    execution = "post_activation"
    read_events = ("ledger",)
    pure_events = ("choose",)
    providers = ()
    description = {"workflow": "reserve the first feasible supply, or decline without charging"}

    def __init__(self, schema, job, capacities, amount, demand):
        self.schema, self.job = schema, job
        self.capacities, self.amount = capacities, amount
        self.demand = demand
        self.semantic_workflow = self
        self.relations = (Relation(schema, "allocations", True), Relation(schema, "payments", True, job),
                          Relation(schema, "claims", True))
        self.confirmations = []

    def enable_set_validation(self):
        self.execution = "certify_first"
        self.append_only = True
        choices = []
        for supply, limit in enumerate(self.capacities, 1):
            choices.append([dict(agg="sum", column="units", op="le", limit=(limit-1)*qty,
                                 where=dict(supply=supply, resource=key))
                            for key, qty in self.demand.items()])
        self.set_guards = {"ledger": dict(consumer="choose", output="supply", choices=choices)}

    def protect_commit(self, db, values):
        # All competing writers read and append to the ledger inside SERIALIZABLE.
        # Its predicate read participates in SSI even when the ledger starts empty.
        pass

    def valid_reservation(self, db, values):
        # A new claim changes the range membership but may leave the first
        # feasible supply unchanged. Recheck all legs/items, including fallbacks.
        used = {(s, k): n for s, k, n in db.execute(
            f"SELECT supply,resource,sum(units) FROM {self.schema}.claims GROUP BY supply,resource")}
        selected = 0
        for supply, limit in enumerate(self.capacities, 1):
            if all(used.get((supply, key), 0) <= (limit-1)*qty for key, qty in self.demand.items()):
                selected = supply
                break
        return (values["choose"]["supply"] == selected and values["approve"]["supply"] == selected
                and values["approve"]["cents"] == (self.amount if selected else 0)
                and all(values["approve"][f"qty{k}"] == (q if selected else 0) for k, q in self.demand.items()))

    def provider(self, event, context):
        value = context["inputs"][0]["value"]
        if event == "choose":
            used = Counter()
            for r in value:
                used[r["supply"], r["resource"]] += r["units"]
            for i, count in enumerate(self.capacities, 1):
                if all(used[i, key] + qty <= count*qty for key, qty in self.demand.items()):
                    return {"supply": i}
            return {"supply": 0}
        supply = value["supply"]
        result = dict(supply=supply, cents=self.amount if supply else 0)
        result.update({f"qty{k}": qty if supply else 0 for k, qty in self.demand.items()})
        self.confirmations.append(result)
        return result

    def execute(self, engine, hook):
        allocations, payments, claims = self.relations
        ledger = engine.read("ledger", claims)
        choice = engine.invoke("choose", "check remaining capacity", inputs=[ledger])
        confirm = engine.invoke("approve", "confirm source and charge", inputs=[choice])
        for event, relation, field in (("reserve", allocations, "supply"), ("debit", payments, "cents")):
            engine.insert(event, relation, {"id": self.job},
                          bindings=[dict(node=confirm, key=field, column=field)])
        for key in self.demand:
            engine.insert(f"claim{key}", claims, dict(id=10*self.job+key, job=self.job, resource=key),
                          bindings=[dict(node=confirm, key="supply", column="supply"),
                                    dict(node=confirm, key=f"qty{key}", column="units")])


def audit(db, schema, rows, capacities, amount, demand):
    stored = db.execute(f"""SELECT a.id,p.id,a.supply,p.cents,a.xmin::text,p.xmin::text,
                                   pg_xact_commit_timestamp(a.xmin)
                            FROM {schema}.allocations a FULL JOIN {schema}.payments p USING(id)
                            ORDER BY 7""").fetchall()
    committed = {i for i, row in enumerate(rows) if row["outcome"] == "COMMITTED"}
    if {r[0] for r in stored} != committed or any(j["outcome"].startswith("COMMIT_") for j in rows):
        raise ValueError("unexpected durable reservation or unknown commit")
    remaining = list(capacities)
    previous = None
    expected_claims = []
    for i, payment, supply, cents, xid, payment_xid, stamp in stored:
        expected = next((k+1 for k, count in enumerate(remaining) if count > 0), 0)
        if (stamp is None or stamp == previous or i != payment or xid != payment_xid
                or supply != expected or cents != (amount if supply else 0)
                or rows[i]["confirmations"][-1]["supply"] != supply or rows[i]["confirmations"][-1]["cents"] != cents):
            raise ValueError(f"capacity, ordering or debit audit failed for {i}")
        if supply:
            remaining[supply-1] -= 1
        for key, qty in demand.items():
            expected_claims.append((i, key, supply, qty if supply else 0, xid))
        rows[i].update(supply=supply, commit_timestamp=stamp.isoformat(), cents=cents)
        previous = stamp
    claims = db.execute(f"SELECT job,resource,supply,units,xmin::text FROM {schema}.claims ORDER BY job,resource").fetchall()
    if claims != sorted(expected_claims):
        raise ValueError("orphaned, partial or incorrect stock/seat claim")
    return remaining


def create_ledger(db):
    schema = "capacity_" + uuid4().hex
    db.execute(f"CREATE SCHEMA {schema}")
    db.execute(f"CREATE TABLE {schema}.allocations(id int PRIMARY KEY,supply int)")
    db.execute(f"CREATE TABLE {schema}.payments(id int PRIMARY KEY,cents int)")
    db.execute(f"CREATE TABLE {schema}.claims(id int PRIMARY KEY,job int,resource int,supply int,units int)")
    db.execute(f"CREATE TABLE {schema}.receipts(logical_id uuid PRIMARY KEY,attempt int,writes jsonb)")
    return schema


def race(db, mode, size, delay, capacities, amount, demand):
    schema = create_ledger(db)
    barrier = Barrier(size)

    def agent(i):
        spec = Reservation(schema, i, capacities, amount, demand)
        if mode in ("BL-Set", "BL-Append", "BL-Auto"):
            spec.enable_set_validation()
            if mode == "BL-Auto":
                spec.compact_open = spec.auto_repair = True
            if mode == "BL-Append":
                spec.set_guards = {}
        with psycopg.connect(db.info.dsn, autocommit=True) as client:
            configure_graph_plans(client, "compact")
            strategy = "T-2PL" if mode == "T-2PL-Wait" else mode
            job = run(client, None, spec, "BL-Semantic" if spec.append_only else strategy,
                      wait_for_locks=mode == "T-2PL-Wait",
                      provider=spec.provider, model_delay=delay,
                      deadline_s=45, barrier=barrier, verify=False)
        return dict(job, job=i, confirmations=spec.confirmations)

    with ThreadPoolExecutor(max_workers=size) as pool:
        rows = list(pool.map(agent, range(size)))
    remaining = audit(db, schema, rows, capacities, amount, demand)
    return dict(mode=mode, size=size, delay=delay, capacities=capacities, remaining=remaining,
                amount=amount, demand={str(k): v for k,v in demand.items()}, rows=rows, oracle_pass=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--upstream", type=Path, required=True)
    p.add_argument("--delay", type=int, default=3000)
    p.add_argument("--sizes", nargs="+", type=int, choices=(2, 4, 8, 16), default=[4])
    p.add_argument("--levels", nargs="+", choices=("full", "partial", "last"), default=["partial"])
    modes = (*MODES, "T-Predicate", "BL-Set")
    p.add_argument("--modes", nargs="+", choices=(*modes, "BL-Append", "T-2PL-Wait", "T-Repair"), default=modes)
    args = p.parse_args()
    tasks, data, book = tau_airline.source(args.upstream)
    flight = tau_airline.Booking(tasks[0]["actions"][-1]["arguments"], data, book)
    quote = json.loads(flight.oracle(flight.seats))
    amounts = dict(airline=sum(p["amount"] for p in quote["payment_history"])*100,
                   warehouse=sum(PRICE[i]*q for i, q in QTY.items()))
    args.out.mkdir(exist_ok=True)
    summary = []
    for size in args.sizes:
        for level in args.levels:
            for domain, amount in amounts.items():
                capacity = {"full": size, "partial": size//2, "last": 1}[level]
                caps = [capacity]
                if domain == "warehouse":
                    caps.append(size-capacity if level == "partial" else 0)
                for mode in args.modes:
                    path = args.out / f"{domain}-{size}-{level}-{mode}.json"
                    if not path.exists():
                        with connections(True) as (db, _, _):
                            demand = QTY if domain == "warehouse" else {i+1: flight.count for i in range(len(flight.seats))}
                            b = race(db, mode, size, args.delay, caps, amount, demand)
                        b.update(domain=domain, level=level)
                        tmp = path.with_suffix(".tmp")
                        tmp.write_text(dumps(b)+"\n")
                        tmp.replace(path)
                    b = json.loads(path.read_text())
                    rows = b["rows"]
                    if (not b["oracle_pass"] or "demand" not in b or b["delay"] != args.delay or b["capacities"] != caps
                            or b["domain"] != domain or b["level"] != level or b["size"] != size
                            or len(rows) != size or b["mode"] != mode or b["amount"] != amount):
                        raise ValueError(f"incompatible result {path}")
                    counts = Counter(j.get("supply", -1) for j in rows)
                    span = (max(j["end_ns"] for j in rows)-min(j["start_ns"] for j in rows))/1e9
                    delivered = sum(j["acknowledged_by_deadline"] and j.get("supply", 0) > 0 for j in rows)
                    item = dict(domain=domain, mode=mode, level=level, size=size, primary=counts[1],
                                alternative=counts[2], rejected=counts[0], failed=counts[-1],
                                span_s=span, fulfilled_per_second=delivered/span,
                                repairs=sum(j["local_repairs"] for j in rows),
                                restarts=sum(j["whole_restarts"] for j in rows),
                                outcomes=Counter(j["outcome"] for j in rows),
                                calls=sum(j["model_calls"] for j in rows),
                                on_time=sum(j["acknowledged_by_deadline"] for j in rows))
                    print(domain, size, level, mode, counts, item["outcomes"], flush=True)
                    summary.append(item)
    (args.out/"summary.json").write_text(json.dumps(summary, indent=2)+"\n")


if __name__ == "__main__":
    main()
