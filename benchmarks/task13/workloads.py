"""One DAG and one choice function across all engines. No DB setup in execute()."""
from dataclasses import dataclass
from time import perf_counter_ns, sleep
from uuid import uuid4

from psycopg import sql
from branchlab.exact_json import dumps

ENGINES = ("T-2PL", "T-OCC", "BL-Raw", "BL-Semantic")
TASK = {"description": "选择服务器与承重足够的物流，创建订单", "constraints": {
    "max_price": 10000, "min_memory_gb": 64, "logistics_capacity_at_least_server_weight": True}}
now = perf_counter_ns


def ms(start):
    return (now() - start) / 1e6


class Stop(Exception):
    def __init__(self, status, reason=None):
        super().__init__(reason or status)
        self.status = status


@dataclass(frozen=True)
class Relation:
    schema: str
    name: str
    write: bool = False
    point_key: int | None = None

    @property
    def ident(self):
        return sql.Identifier(self.schema, self.name)

    @property
    def label(self):
        return self.ident.as_string()


def choose(event, context):
    inputs = [item["value"] for item in context["inputs"]]
    if event.startswith("m"):
        return {"id": inputs[0][0]["id"]}
    if event == "stock_check":
        if inputs[0] and inputs[0][0]["available"] >= 1:
            return {"available": True}
        raise Stop("NO_SOLUTION", "selected server has no available stock")
    if event == "budget_check":
        limit, *branches = inputs
        if sum(row[0]["n"] for row in branches) <= limit[0]["n"]:
            return {"approved": True}
        raise Stop("NO_SOLUTION", "combined selection exceeds the budget")
    if event == "L1":
        if inputs[0]:
            return {"server": inputs[0][0]["id"]}
    elif event == "L2":
        servers, selection, carriers = inputs
        for row in servers:
            if row["id"] == selection["server"]:
                for carrier in carriers:
                    if carrier["max_weight"] >= row["weight"]:
                        return {"logistics": carrier["id"]}
    else:
        raise ValueError("unknown event")
    raise Stop("NO_SOLUTION")


class Calls:
    retry_cache = None

    def enable_retry_cache(self, cache, pure_events):
        self.retry_cache = cache
        self.pure_events = pure_events

    def __init__(self, trace, deadline, model_delay=0, plan_delay=0, fault=None, provider=choose):
        self.provider = provider
        self.trace, self.deadline, self.fault = trace, deadline, fault
        self.delay = {"model": model_delay, "plan": plan_delay}

    def check(self):
        if now() >= self.deadline:
            raise Stop("DEADLINE")

    def call(self, kind, event, provider, context):
        self.check()
        start = now()
        entry = dict(kind=kind, event=event, requested_ms=self.delay[kind], ok=False,
                     input_bytes=len(dumps(context).encode()))
        if kind == "model":
            entry["context"] = context
        self.trace["calls"].append(entry)
        try:
            if self.delay[kind]:
                sleep(self.delay[kind] / 1000)
            self.check()
            if self.fault == event:
                raise Stop("MODEL_FAILED")
            output = provider(context)
            entry.update(ok=True, output_bytes=len((output if isinstance(output, str) else dumps(output)).encode()))
            if kind == "model":
                entry["output"] = output
            return output
        except Stop as error:
            self.trace["callback_error"] = error.status
            raise
        finally:
            entry["ms"] = ms(start)

    def model(self, event, context):
        if self.retry_cache is not None and event in self.pure_events and self.fault != event:
            self.check()
            key = event, dumps(context)
            if key in self.retry_cache:
                self.trace.setdefault("cache_hits", []).append(event)
                return dict(self.retry_cache[key])
            output = self.call("model", event, lambda c: self.provider(event, c), context)
            self.retry_cache[key] = dict(output)
            return output
        return self.call("model", event, lambda c: self.provider(event, c), context)

    def plan(self, event, provider):
        return lambda c: self.call("plan", event, provider, c)


@dataclass(frozen=True)
class Order:
    schema: str
    order_id: int = 1001
    inventory: bool = False

    @property
    def relations(self):
        names = ("servers", "logistics", "inventory", "orders") if self.inventory else ("servers", "logistics", "orders")
        return tuple(Relation(self.schema, n, n == "orders") for n in names)

    def execute(self, engine, hook):
        servers, logistics, *extra, orders = self.relations
        q1 = engine.read("Q1", servers, predicates=[dict(column="price", op="le", value=10000),
                                                  dict(column="memory", op="ge", value=64)])
        hook("Q1")
        l1 = engine.invoke("L1", "选择符合价格和内存要求的服务器", inputs=[q1])
        q2 = engine.read("Q2", logistics, controls=[l1])
        l2 = engine.invoke("L2", "选择承重足够的物流", inputs=[q1, l1, q2])
        hook("carrier_selected")
        controls = [l2]
        if self.inventory:
            stock = engine.read("stock", extra[0], bindings=[dict(node=l1, column="id", key="server")])
            checked = engine.invoke("stock_check", "核对所选服务器的可用库存", inputs=[stock])
            controls.append(checked)
            hook("stock_checked")
        engine.insert("Q3", orders, {"id": self.order_id}, bindings=[
            dict(node=l1, column="server_id", key="server"),
            dict(node=l2, column="logistics_id", key="logistics")], controls=controls)
        engine.read("Q4", orders, filter={"id": self.order_id})
        hook("Q4")


def setup(db, rows=100, *, seed=0, randomize=False, schema=None, inventory=False):
    if rows < 2:
        raise ValueError("two candidates required")
    schema = schema or ("a13_" + uuid4().hex)
    order = Order(schema, inventory=inventory)
    db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    servers, carriers, *extra, orders = (r.ident for r in order.relations)
    db.execute(sql.SQL("CREATE TABLE {}(id text PRIMARY KEY, price int, memory int, weight int, brand text)").format(servers))
    db.execute(sql.SQL("CREATE TABLE {}(id text PRIMARY KEY,max_weight int)").format(carriers))
    db.execute(sql.SQL("CREATE TABLE {}(id int PRIMARY KEY,server_id text,logistics_id text)").format(orders))
    db.execute(sql.SQL("CREATE TABLE {}(logical_id uuid PRIMARY KEY,attempt int NOT NULL,writes jsonb NOT NULL)").format(
        sql.Identifier(schema, "receipts")))
    from random import Random
    rng = Random(seed)
    db.execute(sql.SQL("INSERT INTO {} VALUES ('A',%s,128,15,'BrandA'),('B',7000,64,20,'BrandB')").format(servers),
               (rng.randint(7000, 9900) if randomize else 8000,))
    db.execute(sql.SQL("INSERT INTO {} SELECT 'Z'||i,25000,32,12,'extra' FROM generate_series(1,%s) i").format(servers),
               (rows-2,))
    db.execute(sql.SQL("INSERT INTO {} VALUES ('X',30),('Y',40)").format(carriers))
    if inventory:
        db.execute(sql.SQL("CREATE TABLE {}(id text PRIMARY KEY,available int NOT NULL)").format(extra[0]))
        db.execute(sql.SQL("INSERT INTO {} VALUES ('A',4),('B',4)").format(extra[0]))
    return order


def cleanup(db, order):
    db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(order.schema)))


@dataclass(frozen=True)
class Branches:
    schema: str
    targets: int
    connected: bool
    validated: bool = False
    full_range: bool = False
    shared_budget: bool = False

    @property
    def relations(self):
        return (Relation(self.schema, "signal"),) + tuple(
            Relation(self.schema, prefix+str(i), prefix == "dest")
            for i in range(self.targets) for prefix in ("items", "dest")) + (
                (Relation(self.schema, "budget"),) if self.shared_budget else ())

    def execute(self, engine, hook):
        signal, *tables = self.relations
        engine.read("signal", signal)
        hook("Q1")
        prev = None
        pending = []
        for i in range(self.targets):
            q = engine.read(f"q{i}", tables[2*i], filter={} if self.full_range else {"id": 1},
                            controls=[prev] if self.connected and prev else [])
            prev = engine.invoke(f"m{i}", "select first", inputs=[q, q])
            if self.shared_budget:
                pending.append((q, prev))
                continue
            engine.insert(f"w{i}", tables[2*i+1], {}, bindings=[dict(node=prev, key="id", column="id")])
            engine.read(f"own{i}", tables[2*i+1])
            hook(f"branch{i}_done")
        if self.shared_budget:
            budget = engine.read("budget", tables[-1])
            approved = engine.invoke("budget_check", "核对所有子任务的合计预算",
                                     inputs=[budget, *(q for q, _ in pending)])
            hook("budget_checked")
            for i, (_, selection) in enumerate(pending):
                engine.insert(f"w{i}", tables[2*i+1], {},
                              bindings=[dict(node=selection, key="id", column="id")], controls=[approved])
                engine.read(f"own{i}", tables[2*i+1])
        hook("Q4")


def setup_branches(db, targets, connected=False, validated=False, full_range=False, shared_budget=False):
    if targets not in (1, 4, 16):
        raise ValueError("unsupported branch count")
    task = Branches("a13_" + uuid4().hex, targets, connected, validated, full_range, shared_budget)
    db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(task.schema)))
    for r in task.relations:
        if r.write:
            db.execute(sql.SQL("CREATE TABLE {}(id int PRIMARY KEY)").format(r.ident))
        else:
            db.execute(sql.SQL("CREATE TABLE {}(id int PRIMARY KEY,n numeric,note text)").format(r.ident))
            db.execute(sql.SQL("INSERT INTO {} VALUES (1,1.00,'雪')").format(r.ident))
            if r.name == "budget":
                db.execute(sql.SQL("UPDATE {} SET n=%s").format(r.ident), (targets,))
    db.execute(sql.SQL("CREATE TABLE {}(logical_id uuid PRIMARY KEY,attempt int NOT NULL,writes jsonb NOT NULL)").format(
        sql.Identifier(task.schema, "receipts")))
    return task
