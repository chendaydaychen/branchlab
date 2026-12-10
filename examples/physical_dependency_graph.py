"""Real PostgreSQL G0: server selection -> logistics -> order (LLM stubs)."""
import json
import os
from uuid import uuid4

import psycopg
from psycopg import sql

from branchlab.physical_graph import PhysicalGraph


def run(db, *, on_sealed=None, on_released=None, server_predicates=None, staged=False,
        b_weight=20, y_capacity=10, logistics_filter=None, managed=False, extra_servers=0):
    schema = "g0_demo_" + uuid4().hex
    db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    servers, logistics, orders = (f"{schema}.{name}" for name in ("servers", "logistics", "orders"))
    db.execute(f"CREATE TABLE {servers}(id text PRIMARY KEY, price int, memory int, weight int, brand text)")
    db.execute(f"CREATE TABLE {logistics}(id text PRIMARY KEY, max_weight int)")
    db.execute(f"CREATE TABLE {orders}(id int PRIMARY KEY, server_id text, logistics_id text)")
    db.execute(f"INSERT INTO {servers} VALUES ('A',8000,128,15,'BrandA'),('B',7000,64,%s,'BrandB')", (b_weight,))
    if extra_servers:
        db.execute(f"INSERT INTO {servers} SELECT 'Z'||i,25000,32,12,'extra' FROM generate_series(1,%s) i",
                   (extra_servers,))
    db.execute(f"INSERT INTO {logistics} VALUES ('X',30),('Y',%s)", (y_capacity,))
    graph = PhysicalGraph(db, "order_" + uuid4().hex, staged=staged)
    for relation in (servers, logistics, orders):
        graph.register(relation)
    q1 = graph.read("Q1", servers, predicates=[
        {"column": "price", "op": "le", "value": 10000},
        {"column": "memory", "op": "ge", "value": 64},
    ] if server_predicates is None else server_predicates)
    l1 = graph.invoke_llm("L1", lambda ctx: {"server": ctx["inputs"][0]["value"][0]["id"]},
                          "选择符合价格和内存要求的服务器", inputs=[q1])
    q2 = graph.read("Q2", logistics, controls=[l1], ordering_controls=staged, filter=logistics_filter)

    def choose_logistics(ctx):
        server = next(row for row in ctx["inputs"][0]["value"]
                      if row["id"] == ctx["inputs"][1]["value"]["server"])
        carrier = next(row for row in ctx["inputs"][2]["value"]
                       if row["max_weight"] >= server["weight"])
        return {"logistics": carrier["id"]}

    l2 = graph.invoke_llm("L2", choose_logistics, "选择承重足够的物流", inputs=[q1, l1, q2])
    order_id = 1001 if staged else 1
    write = graph.stage_insert if staged else graph.insert
    q3 = write("Q3", orders, {"id": order_id}, bindings=[
        {"column": "server_id", "node": l1, "key": "server"},
        {"column": "logistics_id", "node": l2, "key": "logistics"},
    ], controls=[l2], **({"ordering_controls": True} if staged else {}))
    if staged:
        q4 = graph.read("Q4", orders, filter={"id": order_id})
        assert graph.record(q4)["result_ref"] == [{"id": order_id, "server_id": "A", "logistics_id": "X"}]
    graph.seal()
    snapshot = graph.snapshot()
    assert graph.record(q3)["result_ref"] == [{"id": order_id, "server_id": "A", "logistics_id": "X"}]
    if on_sealed is not None:
        on_sealed(graph)
    # Caller can export this history before releasing it. The example leaves
    # neither source tables nor retained graph records in the database.
    if not managed:
        graph.release()
    if on_released is not None:
        on_released()
    db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
    return snapshot


def main():
    dsn = os.environ.get("BRANCHLAB_G0_DSN")
    if not dsn:
        raise SystemExit("Set BRANCHLAB_G0_DSN to a disposable PostgreSQL 16 database with branchlab_g0 installed.")
    with psycopg.connect(dsn) as db:
        snapshot = run(db)
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
