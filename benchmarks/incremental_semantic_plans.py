"""Paired 1.19 staged transactions. Run in a dedicated UTF8 performance DB."""
import argparse
import math
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter, sleep
from uuid import uuid4

from benchmarks.incremental_graph_materialization import connections, catalog, settings
from branchlab.exact_json import dumps
from branchlab.final_commit import repair_to_commit
from branchlab.graph_generations import LogicalTransaction
from branchlab.physical_graph import PhysicalGraph
from branchlab.semantic_plans import capture_initial_plans, protocol
from examples.local_reexecution import order_model
from examples.physical_dependency_graph import run as setup_order
from examples.pruning_rules import TASK
from examples.semantic_plans import independent, order


def elapsed(start):
    return (perf_counter() - start) * 1000


def providers(fn, *, scoped=True, mixed=False, delay=0):
    def generate(ctx):
        if delay:
            sleep(delay / 1000)
        return fn(ctx)
    config = {k: protocol("deterministic/v1", independent=scoped and not (mixed and k == "svn"))
              for k in ("pruning", "svn", "reuse")}
    return dict(pruning=generate, svn=generate, reuse=generate, plan_protocol=config, plan_origin="stub")


def build_branches(db, schema, targets, rows, seed, connected=False, prefix=False):
    graph = PhysicalGraph(db, uuid4().hex, staged=True)
    db.execute(f"CREATE SCHEMA {schema}")
    db.execute(f"CREATE TABLE {schema}.signal(id int PRIMARY KEY, v int)")
    db.execute(f"INSERT INTO {schema}.signal VALUES (1,0)")
    graph.register(f"{schema}.signal")
    graph.read("signal", f"{schema}.signal")
    internal = []
    previous = None
    for i in range(targets):
        table, dest = f"{schema}.items{i}", f"{schema}.dest{i}"
        db.execute(f"CREATE TABLE {table}(id bigint,tag text,n numeric,note text,PRIMARY KEY(id,tag))")
        db.execute(f"INSERT INTO {table} SELECT j,'雪',%s::numeric,'é' FROM generate_series(1,%s) j",
                   (f"900719925474099{3 + seed % 5}.00", rows))
        db.execute(f"CREATE TABLE {dest}(id bigint PRIMARY KEY)")
        graph.register(table)
        graph.register(dest)
        q = graph.read(f"q{i}", table, filter={"id": 1}, controls=[previous] if connected and previous else [])
        internal.append(q)
        previous = graph.invoke_llm(f"m{i}", lambda ctx: {"id": ctx["inputs"][0]["value"][0]["id"]},
                                    "select first", inputs=[q, q])
        graph.stage_insert(f"w{i}", dest, {}, bindings=[dict(node=previous, key="id", column="id")])
        if prefix:
            graph.read(f"own{i}", dest)
    graph.seal()
    return graph, internal


def measure(tx, writer, model, opts, mode, read, commit, after=None):
    start = perf_counter()
    out = repair_to_commit(tx, model, plan_update=mode, observation_mode="incremental",
                           graph_materialization="batch", sql_replay=read, mode=commit, after_activate=after, **opts)
    duration = elapsed(start)
    rounds = [r for p in out["preparations"] for r in p["rounds"]]
    return dict(status=out["status"], lifecycle_ms=duration, mode=mode,
                failure=[p.get("error") for p in out["preparations"] if p.get("error")],
                plan_calls=sum(len(r["plan_calls"]) for r in rounds),
                model_calls=sum(len(r["model_calls"]) for r in rounds),
                rounds=[dict(stats=r["plan_update_stats"], api=r["api_calls"], calls=r["plan_calls"],
                             rr_ms=r.get("rr_through_finish_ms"), status=r["observation"]["status"],
                             choices=[(s["event"], s["decision"]) for s in r.get("finish", {}).get("steps", [])])
                        for r in rounds],
                final=[dict(status=f["status"], timings=f.get("timings"), commit_ms=f.get("physical_commit_ms"))
                       for f in out["final_attempts"]])


def branches(db, writer, mode, seed, *, rows=1, targets=2, changed=1, rounds=1, delay=0, mixed=False,
             read="full", commit="strict_version", scenario="normal", connected=False, prefix=False, audit=None):
    schema = "plan_" + uuid4().hex
    start = perf_counter()
    graph, internal = build_branches(db, schema, targets, rows, seed, connected, prefix)
    try:
        setup_ms = elapsed(start)
        task = {"node": seed, "version": "1", "graph": "business", "id": 9007199254740993}
        opts = providers(independent, mixed=mixed)
        start = perf_counter()
        initial = capture_initial_plans(graph, task=task, internal_sql_ids=internal, **opts)
        tx = LogicalTransaction.adopt(graph, task=task, max_repairs=4)
        freeze_ms = elapsed(start)
        indices = Random(seed).sample(range(targets), changed)

        def update(value):
            writer.execute(f"UPDATE {schema}.signal SET v=%s", (value,))
            for i in indices:
                writer.execute(f"UPDATE {schema}.items{i} SET n=%s WHERE id=1", (value,))

        def after(state):
            if state["generation"] < rounds:
                update(state["generation"]+1)

        if scenario == "collision":
            writer.execute(f"INSERT INTO {schema}.dest0 VALUES (1)")
        elif scenario == "refresh":
            writer.execute(f"UPDATE {schema}.signal SET v=v")
        elif scenario != "no_repair":
            update(1)
        opts = providers(independent, mixed=mixed, delay=delay)
        if scenario == "failure":
            def fail(_):
                raise ValueError("injected plan failure")
            opts["pruning"] = fail
            opts["plan_protocol"]["pruning"] = protocol("failure")
        result = measure(tx, writer, lambda _, ctx: {"id": ctx["inputs"][0]["value"][0]["id"]},
                         opts, mode, read, commit, after)
        published = [writer.execute(f"TABLE {schema}.dest{i}").fetchall() for i in range(targets)]
        result.update(setup_ms=setup_ms, freeze_ms=freeze_ms, initial=initial, updated=indices, published=published)
        if audit:
            result["audit"] = audit(tx, schema)
        if result["status"] != "COMMITTED":
            tx.call("cancel_transaction", expected_generation=tx.get()["generation"])
        return result
    finally:
        db.execute(f"DROP SCHEMA {schema} CASCADE")


def orders(db, writer, mode, rows, read="full"):
    start = perf_counter()
    result = {}

    def observe(g):
        setup_ms = elapsed(start)
        opts = providers(order, scoped=False)
        begin = perf_counter()
        events = {n["event"]: n["id"] for n in g.call_exact("snapshot")["nodes"] if n["event"]}
        initial = capture_initial_plans(g, task=TASK, internal_sql_ids=[events["Q1"], events["Q2"]], **opts)
        tx = LogicalTransaction.adopt(g, task=TASK)
        freeze_ms = elapsed(begin)
        tables = [db.execute("SELECT %s::oid::regclass::text",
                             (g.record(events[name])["logical_dependencies"][0]["table_id"],)).fetchone()[0]
                  for name in ("Q1", "Q3")]
        writer.execute(f"UPDATE {tables[0]} SET price=12000 WHERE id='A'")
        result.update(measure(tx, writer, order_model, opts, mode, read, "strict_version"),
                      setup_ms=setup_ms, freeze_ms=freeze_ms, initial=initial,
                      published=writer.execute(f"SELECT id,server_id,logistics_id FROM {tables[1]}").fetchall())

    setup_order(db, on_sealed=observe, staged=True, managed=True, y_capacity=40, extra_servers=rows-2)
    return result



def cases():
    for rows in (100, 1000):
        for replay in ("full", "frame"):
            yield f"orders-{rows}-{replay}", "fresh", dict(rows=rows, read=replay)
    for count in (0, 1, 2, 3, 4):
        yield f"changed-{count}", "growing", dict(targets=4, changed=count)
    yield "single", "growing", dict(targets=1, changed=0)
    yield "hit-100", "growing", dict(rows=100, targets=1, changed=0)
    yield "hit-1000", "growing", dict(rows=1000, targets=1, changed=0)
    yield "sixteen", "growing", dict(targets=16, changed=4)
    yield "two", "growing", dict(rounds=2)
    yield "three", "growing", dict(rounds=3)
    yield "families", "growing", dict(changed=0, mixed=True)
    yield "semantic", "growing", dict(changed=0, commit="semantic_commit")
    yield "exact", "growing", dict(changed=0, commit="exact_refresh")
    for scenario in ("no_repair", "refresh", "collision", "failure"):
        yield scenario, "growing", dict(scenario=scenario)
    for delay in (100, 300, 1000):
        yield f"delay-{delay}", "growing", dict(changed=0, delay=delay)


def stats(values):
    values = sorted(values)
    return dict(n=len(values), median=median(values), p95=values[math.ceil(.95*len(values))-1],
                min=values[0], max=values[-1])


def run(args):
    from benchmarks.repair_read_frame import trial
    if args.output.exists():
        raise FileExistsError(args.output)
    with args.output.open("x", encoding="utf-8") as file:
        for name, catalog_type, params in cases():
            if args.only and name not in args.only:
                continue
            is_order = name.startswith("orders-")
            modes = ["full", "validated"] + (["legacy"] if is_order else [])
            for index in range(args.samples+1):
                sequence = modes[index % len(modes):] + modes[:index % len(modes)]
                if len(modes) > 2 and index % 2:
                    sequence.reverse()
                for mode in sequence:
                    with connections(catalog_type == "fresh") as (db, writer, admin):
                        sample = dict(name=name, catalog=catalog_type, params=params, mode=mode,
                                      seed=51000+index, warmup=index == 0, sequence=sequence,
                                      index=index, settings=settings(db), before=catalog(admin))
                        start = perf_counter()
                        try:
                            if mode == "legacy":
                                result = trial(db, writer, params["rows"], "incremental", params["read"], "batch")
                                result["plan_calls"] = sum(result["plan_calls"])
                                result["model_calls"] = sum(result["model_calls"])
                                result["freeze_ms"] = result["freeze_adopt_ms"]
                            elif is_order:
                                result = orders(db, writer, mode, **params)
                            else:
                                result = branches(db, writer, mode, sample["seed"], **params)
                        except Exception as exc:
                            result = dict(status="EXCEPTION", failure=str(exc), elapsed_ms=elapsed(start))
                        sample.update(after=catalog(admin), result=result)
                        file.write(dumps(sample)+"\n")
                        file.flush()
                        print(name, index, mode, result["status"], result.get("plan_calls"),
                              round(result.get("lifecycle_ms", 0)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--only", nargs="+")
    run(parser.parse_args())
