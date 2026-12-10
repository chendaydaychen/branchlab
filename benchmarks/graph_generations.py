"""Time the complete managed lifecycle with actual eager and conditional callbacks."""
import argparse
import os
import platform
from statistics import median
from uuid import uuid4

import psycopg

from branchlab.exact_json import dumps
from branchlab.graph_generations import LogicalTransaction, repair_until_observed_valid
from branchlab.physical_graph import PhysicalGraph
from examples.graph_generations import run_order


def fan(db, strategy):
    schema = "generation_fan_" + uuid4().hex
    table, orders = f"{schema}.servers", f"{schema}.orders"
    db.execute(f"CREATE SCHEMA {schema}")
    graph = PhysicalGraph(db, uuid4().hex, staged=True)
    transaction = None
    try:
        db.execute(f"CREATE TABLE {table}(id text PRIMARY KEY, price int, weight int)")
        db.execute(f"INSERT INTO {table} VALUES ('A',8000,10),('B',7000,20)")
        db.execute(f"CREATE TABLE {orders}(id int PRIMARY KEY, server text)")
        oid = graph.register(table)["registered"]
        graph.register(orders)
        read = graph.read("read", table, predicates=[{"column":"price","op":"le","value":10000}])
        root = graph.invoke_llm("root", lambda _: {"id":"A"}, "Select an affordable server", inputs=[read])
        targets = [graph.invoke_llm(f"limit_{i}", lambda _: {"id":"B"}, "Select a server within the weight limit",
                                    inputs=[read, root]) for i in range(8)]
        graph.stage_insert("stage", orders, {"id": 1}, bindings=[{"column":"server","node":targets[-1],"key":"id"}])
        graph.read("own", orders)
        graph.seal()
        graph.init_effective_sets()
        for node in targets:
            edge = next(e["id"] for e in graph.call("incoming", node=node) if e["src"] == read)
            graph.remove_from_edge(edge, selector={"kind":"columns","table_id":oid,"column_ids":["price"]})
        graph.build_core_graph()
        graph.install_semantic_nodes({"version":1,"rules":[]})
        graph.build_semantic_graph()

        def contracts(edges, read, root, targets):
            return {"version":1,"contracts":[dict(contract_id=f"limit_{i}",protected_result_id=node,output_field="id",
                covered_input_edge_ids=[e["id"] for e in edges if e["dst"] == node],
                bindings=[
                    dict(name="selected",source_sql_id=read,table_id=oid,column_id="weight",
                         row_key={"id":{"kind":"protected_output","key":"id"}}),
                    dict(name="upstream",source_sql_id=read,table_id=oid,column_id="weight",
                         row_key={"id":{"kind":"upstream_output","node_id":root,"key":"id"}})],
                predicate={"op":"le","args":[{"op":"add","args":[{"ref":"selected"},{"ref":"upstream"}]},
                                                {"const":{"type":"numeric","value":"40"}}]})
                for i,node in enumerate(targets)]}

        graph.call_exact("install_reuse_plan", plan=contracts(graph.snapshot()["edges"],read,root,targets))

        def generate_reuse(context):
            e = context["execution"]
            nodes = {n["event"]:n["node_id"] for n in e["sql"]+e["llm"]}
            return contracts(context["input_edges"], nodes["read"], nodes["root"], [nodes[f"limit_{i}"] for i in range(8)])

        transaction = LogicalTransaction.adopt(graph, strategy=strategy)
        with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True) as other:
            other.execute(f"UPDATE {table} SET price=12000 WHERE id='A'")
            result = repair_until_observed_valid(transaction,
                lambda event, ctx: {"id":ctx["inputs"][0]["value"][0]["id"]},
                reuse=generate_reuse, plan_origin="stub")
            assert result["status"] == "NO_REPAIR_NEEDED", result
            assert len(result["rounds"][0]["model_calls"]) == (1 if strategy == "conditional" else 9)
            assert other.execute(f"TABLE {orders}").fetchall() == []
            active = PhysicalGraph(db, result["transaction"]["active_graph"], create=False)
            assert active.private_write_set()["intents"][0]["row_value"]["server"] == "B"
            return dict(loop=result, versions=[{"history":active.snapshot(),"pws":active.private_write_set()}])
    finally:
        if transaction:
            transaction.call("cancel_transaction", expected_generation=transaction.get()["generation"])
        else:
            graph.release()
        db.execute(f"DROP SCHEMA {schema} CASCADE")


def sample(outcome):
    rounds = outcome["loop"]["rounds"]
    api = [call for turn in rounds for call in turn["api_calls"]]
    models = [call for turn in rounds for call in turn["model_calls"]]
    plans = [call for turn in rounds for call in turn["plan_calls"]]
    return dict(status=outcome["loop"]["status"],
        generation=outcome["loop"]["transaction"]["generation"],
        model_count=len(models), model_ms=sum(call["ms"] for call in models),
        plan_counts={k:sum(c["kind"] == k for c in plans) for k in ("pruning","svn","reuse")},
        plan_ms={k:sum(c["ms"] for c in plans if c["kind"] == k) for k in ("pruning","svn","reuse")},
        sql_refresh_ms=sum(c["ms"] for c in api if c["decision"] == "SQL_REFRESH"),
        api_ms={op:sum(c["ms"] for c in api if c["operation"] == op) for op in sorted({c["operation"] for c in api})},
        generation_json_bytes=[len(dumps(v["history"]).encode())+len(dumps(v["pws"]).encode()) for v in outcome["versions"]],
        rounds=[dict(status=r["observation"]["status"],validation_id=r["observation"]["report"]["validation_id"],
                     snapshot=r["observation"]["report"]["snapshot"],total_ms=r["total_ms"],
                     model_calls=r["model_calls"],plan_calls=r["plan_calls"],api_calls=r["api_calls"]) for r in rounds],
        total_ms=sum(r["total_ms"] for r in rounds))


def run(db, reps):
    cases = {}
    for case in ("two_repairs","late_collision","fan_8"):
        samples = {"conditional":[],"eager":[]}
        for i in range(reps + 1):
            for strategy in (("conditional","eager") if i % 2 == 0 else ("eager","conditional")):
                result = fan(db,strategy) if case == "fan_8" else run_order(db,strategy=strategy,scenario=case)
                if i:
                    samples[strategy].append(sample(result))
        cases[case] = dict(samples=samples, summaries={s:dict(
            median_ms=median(x["total_ms"] for x in rows),p95_ms=max(x["total_ms"] for x in rows),
            model_calls=median(x["model_count"] for x in rows)) for s,rows in samples.items()})
    return dict(postgres=db.execute("SELECT version()").fetchone()[0],platform=platform.platform(),
                repetitions=reps,warmup=1,method="Alternating strategy order, independent schemas and real external updates",
                cases=cases)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True) as db:
        result = run(db,args.repetitions)
    with open(args.output,"w",encoding="utf-8") as file:
        file.write(dumps(result) + "\n")
