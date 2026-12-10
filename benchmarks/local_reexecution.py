"""Compare actual callbacks under conditional and eager execution on PostgreSQL."""
import argparse
import os
import platform
from statistics import median
from time import perf_counter
from uuid import uuid4

import psycopg

from branchlab.exact_json import dumps
from branchlab.local_reexecution import repair_once
from branchlab.physical_graph import PhysicalGraph
from examples.local_reexecution import run_order


def metrics(result):
    calls = result["api_calls"]
    return dict(
        strategy=result["strategy"], counts=result["counts"], total_ms=result["total_ms"],
        validation_ms=result["validation"]["timings_ms"]["validation_ms"],
        begin_with_validation_ms=result["begin_ms"],
        binding_and_ast_ms=sum(s["evidence"].get("binding_and_ast_ms", 0) for s in result["steps"]),
        sql_refresh_ms=sum(c["ms"] for c in calls if c["decision"] == "SQL_REFRESH"),
        finish_ms=sum(c["ms"] for c in calls if c["operation"] == "finish_repair"),
        record_model_ms=sum(c["ms"] for c in calls if c["operation"] == "record_repair_output"),
        model_callback_ms=sum(c["ms"] for c in result["model_calls"]),
        model_callback_count=len(result["model_calls"]), viable=True,
        private_intents=result["private_write_set"]["intent_count"],
    )


def fan(db, consumers, pass_ratio, reps):
    schema = "repair_bench_" + uuid4().hex
    servers, carriers, orders = (f"{schema}.{t}" for t in ("servers","carriers","orders"))
    db.execute(f"CREATE SCHEMA {schema}")
    g = PhysicalGraph(db, uuid4().hex, staged=True)
    try:
        db.execute(f"CREATE TABLE {servers}(id text PRIMARY KEY, price int, weight int)")
        db.execute(f"INSERT INTO {servers} VALUES ('A',8000,10),('B',7000,20)")
        db.execute(f"CREATE TABLE {carriers}(id text PRIMARY KEY, capacity int)")
        db.execute(f"INSERT INTO {carriers} SELECT 'X'||i,CASE WHEN i<%s THEN 30 ELSE 15 END FROM generate_series(0,%s) i",
                   (int(consumers * pass_ratio), consumers - 1))
        db.execute(f"INSERT INTO {carriers} VALUES ('fallback',100)")
        db.execute(f"CREATE TABLE {orders}(id int PRIMARY KEY, carrier text)")
        srv, car, _ = [g.register(t)["registered"] for t in (servers, carriers, orders)]
        q = g.read("servers", servers, predicates=[dict(column="price", op="le", value=10000)])
        l = g.invoke_llm("root", lambda _: {"id": "A"}, "Select any affordable server", inputs=[q])
        c = g.read("carriers", carriers)
        targets = []
        for i in range(consumers):
            targets.append(g.invoke_llm(f"carrier_{i}", lambda _, i=i: {"id": f"X{i}"},
                                       "Select a carrier with sufficient capacity", inputs=[q,l,c]))
        g.stage_insert("stage",orders,{"id": 1},bindings=[dict(column="carrier",node=targets[-1],key="id")])
        g.read("own",orders)
        g.seal()
        g.init_effective_sets()
        for target in targets:
            edge = next(e["id"] for e in g.call("incoming", node=target) if e["src"] == q)
            g.remove_from_edge(edge, selector=dict(kind="columns", table_id=srv, column_ids=["price"]))
        g.build_core_graph()
        g.install_semantic_nodes({"version": 1, "rules": []}); g.build_semantic_graph()
        gen = perf_counter()
        contracts = []
        for target in targets:
            contracts.append(dict(contract_id=f"carrier_{target}", protected_result_id=target, output_field="id",
                covered_input_edge_ids=[e["id"] for e in g.call("incoming",node=target)],
                bindings=[
                    dict(name="w", source_sql_id=q, table_id=srv, column_id="weight",
                         row_key={"id": dict(kind="upstream_output",node_id=l,key="id")}),
                    dict(name="c", source_sql_id=c, table_id=car, column_id="capacity",
                         row_key={"id": dict(kind="protected_output",key="id")})],
                predicate=dict(op="le",args=[{"ref":"w"},{"ref":"c"}])))
        generated_ms=(perf_counter()-gen)*1000
        install=perf_counter()
        g.call_exact("install_reuse_plan", plan=dict(version=1,contracts=contracts))
        install_ms=(perf_counter()-install)*1000
        with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as other:
            other.execute(f"UPDATE {servers} SET price=12000 WHERE id='A'")

            def model(event, ctx):
                values = [i["value"] for i in ctx["inputs"]]
                if event == "root":
                    return {"id": values[0][0]["id"]}
                identifier = "X" + event.split("_")[-1]
                eligible = {r["id"] for r in values[2] if r["capacity"] >= values[0][0]["weight"]}
                return {"id": identifier if identifier in eligible else "fallback"}

            samples = []
            for i in range(reps + 1):
                for eager in ((False, True) if i % 2 == 0 else (True, False)):
                    db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                    try:
                        result = repair_once(g, model, eager=eager)
                        expected_calls = 1 + (consumers if eager else consumers - int(consumers * pass_ratio))
                        assert len(result["model_calls"]) == expected_calls, (result["counts"], expected_calls)
                        assert other.execute(f"TABLE {orders}").fetchall() == []
                        scratch=PhysicalGraph(db,result["scratch_graph"],create=False)
                        snapshot=scratch.snapshot()
                        for n in snapshot["nodes"]:
                            if n["event"] and n["event"].startswith("carrier_"):
                                identifier=n["record"]["output_ref"]["id"]
                                assert identifier == "fallback" or int(identifier[1:]) < int(consumers * pass_ratio)
                        if i:
                            samples.append(metrics(result))
                    finally:
                        db.rollback()
        return summarize(f"fan_{consumers}_{pass_ratio}",samples,generated_ms,install_ms)
    finally:
        g.release()
        db.execute(f"DROP SCHEMA {schema} CASCADE")


def summarize(case, samples, generation_ms, install_ms=None):
    grouped = {s: [x for x in samples if x["strategy"] == s] for s in ("conditional","eager")}
    medians = {s: {k: median(x[k] for x in group) for k in group[0] if k.endswith(("_ms","_count"))}
               for s, group in grouped.items()}
    return dict(case=case, warmup=1, plan_generation_calls=1, plan_generation_ms=generation_ms,
                plan_install_ms=install_ms, samples=grouped, medians=medians)


def run(db, reps):
    cases = []
    for scenario in ("true", "false"):
        rounds = run_order(db, scenario, repetitions=reps+1, export=False)
        samples = [metrics(x["repair"]) for i,x in enumerate(rounds) if i % (reps+1)]
        cases.append(summarize("order_"+scenario,samples,rounds[0]["plan_generation_ms"],
                               rounds[0]["plan_install_ms"]))
    for size, ratio in ((8,0),(8,1),(32,.5)):
        cases.append(fan(db,size,ratio,reps))
    return dict(postgres=db.execute("SELECT version()").fetchone()[0],platform=platform.platform(),
                method="same committed business state; independent RR per attempt; deterministic callbacks; 1 warmup per strategy",
                cases=cases)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db:
        result = run(db,args.repetitions)
    with open(args.output,"w",encoding="utf-8") as file:
        file.write(dumps(result) + "\n")
