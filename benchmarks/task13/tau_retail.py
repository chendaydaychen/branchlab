"""Replay the two Yusuf exchange tasks on PostgreSQL with deterministic decisions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import runpy
import subprocess
from time import monotonic, sleep
from types import ModuleType
from unittest.mock import patch
from uuid import uuid4

from branchlab.exact_json import dumps
from .concurrent_agents import configure_graph_plans, connections
from .runner import run
from .workloads import Relation

REVISION = "59a200c6d575d595120f1cb70fea53cef0632f6b"
PRODUCTS = ("1656367028", "4896585277")
PREFERRED = "9025753381"
CHANGES = {"irrelevant": ("9690244451", "cents=cents+100"),
           "price": ("7747408585", "cents=cents+100"),
           "preferred": (PREFERRED, "available=true")}


def load_source(repo, *, indices=(0, 1), include_modify=False):
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    if head != REVISION or subprocess.call(["git", "diff", "--quiet", "HEAD", "--", "tau_bench"], cwd=repo):
        raise ValueError("use a clean checkout of " + REVISION)
    root = repo/"tau_bench/envs/retail"
    definitions = runpy.run_path(str(root/"tasks.py"))["tasks"]
    tasks = [definitions[i] for i in indices]
    data = {k: json.loads((root/"data"/(k+".json")).read_text()) for k in ("products", "orders", "users")}
    # Load the upstream tool without importing the optional model SDKs in tau_bench.__init__.
    base = ModuleType("tau_bench.envs.tool")
    base.Tool = runpy.run_path(str(root.parent/"tool.py"))["Tool"]
    with patch.dict("sys.modules", {"tau_bench.envs.tool": base}):
        exchange = runpy.run_path(str(root/"tools/exchange_delivered_order_items.py"))["ExchangeDeliveredOrderItems"].invoke
        if include_modify:
            modify = runpy.run_path(str(root/"tools/modify_pending_order_items.py"))["ModifyPendingOrderItems"].invoke
            return tasks, data, {"exchange_delivered_order_items": exchange, "modify_pending_order_items": modify}
    return tasks, data, exchange


def cents(value):
    return int(Decimal(str(value))*100)


def rank(event, row, task_index):
    if not row["available"]:
        return None
    options = json.loads(row["options"])
    if event == "thermostat":
        if options["compatibility"] == "Google Assistant":
            return (0, row["id"])
    elif options["switch type"] == "clicky" and options["size"] == "full size":
        if options["backlight"] == "RGB":
            return (0, row["id"])
        if task_index == 0 and options["backlight"] == "none":
            return (1, row["id"])
    return None


class Exchange:
    execution = "contract"
    pure_events = ("keyboard", "thermostat")

    def protect_commit(self, db, values):
        # This matrix changes only quantity or price. Protect the exact accepted
        # prices; positive stock increments cannot invalidate either selection.
        ids = values["proposal"]["replacements"].split(",")
        rows = db.execute(f"SELECT id FROM {self.schema}.prices WHERE id=ANY(%s) FOR SHARE", (ids,))
        if sorted(r[0] for r in rows) != sorted(ids):
            raise ValueError("missing selected price")

    def __init__(self, schema, index, order, payment):
        self.schema, self.index, self.order, self.payment = schema, index, order, payment
        self.relations = (Relation(schema, "variants"), Relation(schema, "exchange", True))
        self.confirmations = []
        self.after_read = None

    def quote(self, inputs):
        ids = [v["id"] for v in inputs[2:]]
        old, new, prices = [], [], []
        for rows, pid, item in zip(inputs[:2], PRODUCTS, ids):
            if item:
                original = next(i for i in self.order["items"] if i["product_id"] == pid)
                price = next(r["cents"] for r in rows if r["id"] == item)
                old.append(original["item_id"])
                new.append(item)
                prices.append((price, cents(original["price"])))
        return dict(order_id=self.order["order_id"], items=','.join(old), replacements=','.join(new),
                    payment=self.payment, prices=','.join(str(p) for p, _ in prices),
                    difference=sum(p-q for p, q in prices))

    def decide(self, event, context):
        inputs = [v["value"] for v in context["inputs"]]
        if event == "proposal":
            return self.quote(inputs)
        ranks = [r for row in inputs[0] if (r := rank(event, row, self.index)) is not None]
        return {"id": min(ranks)[1] if ranks else ""}

    def can_reuse(self, event, context, old):
        inputs = [v["value"] for v in context["inputs"]]
        if event == "proposal":
            return self.quote(inputs) == old
        # A newly available preferred alternative also invalidates a fallback.
        eligible = [r for row in inputs[0] if (r := rank(event, row, self.index)) is not None]
        return old["id"] == (min(eligible)[1] if eligible else "")

    def execute(self, engine, hook):
        catalog, *price_relations, destination = self.relations
        reads = [engine.read("read"+str(i), catalog, filter={"product": p}) for i, p in enumerate(PRODUCTS)]
        prices = [engine.read("price"+str(i), price_relations[0], filter={"product": p})
                  for i, p in enumerate(PRODUCTS)] if price_relations else reads
        if self.after_read:
            notify, self.after_read = self.after_read, None
            notify()
        choices = [engine.invoke(event, event, inputs=[r]) for event, r in zip(("keyboard", "thermostat"), reads)]
        proposal = engine.invoke("proposal", "prepare itemized exchange", inputs=[*prices, *choices])
        # Every engine's provider records consent to the exact quote. A reused proposal
        # is permissible only if its complete value was previously confirmed.
        fields = ("order_id", "items", "replacements", "payment", "prices", "difference")
        keys = {"job": destination.point_key} if destination.point_key is not None else {}
        engine.insert("submit", destination, keys, bindings=[dict(node=proposal, key=k, column=k) for k in fields])

    def provider(self, event, context):
        output = self.decide(event, context)
        if event == "proposal" and output not in self.confirmations:
            self.confirmations.append(dict(output))  # deterministic user answers yes
        return output


def setup_catalog(db, schema, data, workflow, point_orders=False):
    db.execute(f"CREATE SCHEMA {schema}")
    availability_type = "int" if workflow else "bool"
    price_column = "" if workflow else ",cents int"
    db.execute(f"CREATE TABLE {schema}.variants(id text PRIMARY KEY,product text,options text,available {availability_type}{price_column})")
    if workflow:
        db.execute(f"CREATE TABLE {schema}.prices(id text PRIMARY KEY,product text,cents int)")
    for pid in PRODUCTS:
        for key, v in data["products"][pid]["variants"].items():
            fields = (key, pid, json.dumps(v["options"], sort_keys=True))
            if workflow:
                db.execute(f"INSERT INTO {schema}.variants VALUES(%s,%s,%s,%s)", (*fields, int(v["available"])))
                db.execute(f"INSERT INTO {schema}.prices VALUES(%s,%s,%s)", (key, pid, cents(v["price"])))
            else:
                db.execute(f"INSERT INTO {schema}.variants VALUES(%s,%s,%s,%s,%s)", (*fields, v["available"], cents(v["price"])))
    order_key = "job int PRIMARY KEY,order_id text" if point_orders else "order_id text PRIMARY KEY"
    db.execute(f"CREATE TABLE {schema}.exchange({order_key},items text,replacements text,"
               "payment text,prices text,difference int)")
    db.execute(f"CREATE TABLE {schema}.receipts(logical_id uuid PRIMARY KEY,attempt int,writes jsonb)")


def sample(db, writer, index, task, data, exchange, mode, change, delay, *, workflow=None, after_activation=None):
    schema = "tau_" + uuid4().hex
    action = task["actions"][-1]["arguments"]
    order = data["orders"][action["order_id"]]
    spec = Exchange(schema, index, order, action["payment_method_id"])
    if workflow:
        spec.execution = "post_activation"
        spec.semantic_workflow = workflow
        spec.relations = (spec.relations[0], Relation(schema, "prices"), spec.relations[-1])
    setup_catalog(db, schema, data, workflow)
    if after_activation:
        if not workflow or mode != "BL-Semantic" or change != "price":
            raise ValueError("late retail changes require an initial native price repair")
        spec.notify_activation = after_activation(db, writer, schema)
    configure_graph_plans(db, "compact")
    if mode == "T-SSI":
        if not workflow or change not in ("none", "price", "stock") or after_activation:
            raise ValueError("unsupported SSI retail schedule")
        writer.execute("SET default_transaction_isolation='serializable'")
    future = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        def mutate():
            key, update = workflow.changes[change] if workflow else CHANGES[change]
            started = monotonic()
            table = "prices" if workflow and change in ("price", "irrelevant") else "variants"
            xid, = writer.execute(f"UPDATE {schema}.{table} SET {update} WHERE id=%s RETURNING xmin", (key,)).fetchone()
            return xid, (monotonic()-started)*1000

        def notify():
            nonlocal future
            future = pool.submit(mutate)
            if mode != "T-2PL":
                future.result()
            else:
                limit = monotonic()+5
                while not db.execute("SELECT pg_backend_pid()=ANY(pg_blocking_pids(%s))",
                                     (writer.info.backend_pid,)).fetchone()[0]:
                    if future.done() or monotonic() >= limit:
                        raise RuntimeError("expected blocked writer")
                    sleep(.005)

        spec.after_read = notify if change != "none" else None
        result = run(db, None, spec, mode, model_delay=delay, provider=spec.provider, deadline_s=60,
                     verify=False, diagnose=bool(workflow))
        xid, writer_ms = future.result() if future else (None, None)
    if result["outcome"] != "COMMITTED":
        raise RuntimeError((mode, result["outcome"], result["reason"]))
    committed, = db.execute(f"SELECT pg_xact_commit_timestamp(xmin) FROM {schema}.exchange").fetchone()
    changed = db.execute("SELECT pg_xact_commit_timestamp(%s::xid)", (xid,)).fetchone()[0] if xid else None
    if changed and (changed == committed or (changed > committed) != (mode == "T-2PL")):
        raise ValueError("unexpected serialization order")
    post = changed and changed < committed
    fixture = dict(products={p: deepcopy(data["products"][p]) for p in PRODUCTS},
                   orders={order["order_id"]: deepcopy(order)}, users={order["user_id"]: data["users"][order["user_id"]]})
    expected = deepcopy(action)
    if post and change == "price":
        fixture["products"][PRODUCTS[1]]["variants"]["7747408585"]["price"] += 1
    if after_activation:
        after_activation.expected(fixture, expected)
    if post and change == "irrelevant":
        fixture["products"][PRODUCTS[0]]["variants"]["9690244451"]["price"] += 1
    if post and change == "preferred":
        fixture["products"][PRODUCTS[0]]["variants"][PREFERRED]["available"] = True
        expected.update(item_ids=["1151293680", "4983901480"], new_item_ids=[PREFERRED, "7747408585"])
    oracle = json.loads(exchange(fixture, **expected))
    stored, = db.execute(f"SELECT to_jsonb(e)::text FROM {schema}.exchange e").fetchone()
    quote = json.loads(stored)
    materialized = dict(order, status="exchange requested", exchange_items=sorted(quote["items"].split(",")),
                        exchange_new_items=sorted(quote["replacements"].split(",")),
                        exchange_payment_method_id=quote["payment"], exchange_price_difference=quote["difference"]/100)
    if (materialized != oracle or quote != spec.confirmations[-1] or quote["order_id"] != order["order_id"]
            or quote["replacements"].split(",") != expected["new_item_ids"]
            or quote["items"].split(",") != expected["item_ids"]):
        raise ValueError("exchange or confirmation audit failed")
    expected_confirmations = 3 if after_activation else 2 if post and change in ("price", "preferred") else 1
    if len(spec.confirmations) != expected_confirmations:
        raise ValueError("incorrect number of distinct confirmed proposals")
    return dict(result, oracle_pass=True, confirmations=spec.confirmations, writer_ms=writer_ms,
                writer_first=bool(post), task_index=index, change=change, revision=REVISION)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--delay", type=int, default=3000)
    args = parser.parse_args()
    tasks, data, exchange = load_source(args.upstream)
    strategies = ("T-OCC", "BL-Semantic", "T-2PL")
    with args.out.open("x") as out:
        for trial in range(args.trials):
            shift = trial % len(strategies)
            for change in ("none", *CHANGES):
                for index, task in enumerate(tasks):
                    for mode in strategies[shift:] + strategies[:shift]:
                        with connections(True) as (db, writer, _):
                            result = sample(db, writer, index, task, data, exchange, mode, change, args.delay)
                        out.write(dumps(dict(result, trial=trial)) + "\n")
                        out.flush()


if __name__ == "__main__":
    main()
