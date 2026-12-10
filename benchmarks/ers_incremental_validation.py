"""Time matched real RR observations and profile their business SELECTs."""
import argparse
from contextlib import contextmanager
import os
from pathlib import Path
from statistics import median
from math import ceil
from time import perf_counter
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from branchlab.exact_json import dumps
from branchlab.final_commit import commit_once
from branchlab.graph_generations import LogicalTransaction, repair_until_observed_valid
from branchlab.physical_graph import PhysicalGraph
from examples.graph_generations import candidate_contract
from examples.local_reexecution import order_model
from examples.physical_dependency_graph import run as run_orders
from examples.pruning_rules import TASK, example_model as pruning_model
from examples.semantic_commit import build as freeze_order
from examples.semantic_nodes import example_model as svn_model


FIELDS = ("trigger_ids", "semantic_results", "physical_routes", "logical_checks",
          "logical_routes", "private_write_observations", "own_read_obligations",
          "write_obligations", "effective_changed_data_node_ids", "effective_unverifiable_data_node_ids")


@contextmanager
def fixture(db, writer, rows, columns, keep, filtered):
    schema = "ers_bench_" + uuid4().hex
    table = schema + ".items"
    payload_columns = [f"payload_{i}" for i in range(columns - 2)]
    start = perf_counter()
    db.execute(f"CREATE SCHEMA {schema}")
    graph = PhysicalGraph(db, uuid4().hex, staged=True)
    try:
        db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,n int,"
                   + ",".join(f"{col} text" for col in payload_columns) + ")")
        db.execute(f"INSERT INTO {table} SELECT i,i," + ",".join(
            f"repeat(md5(i::text || '{col}'),8)" for col in payload_columns)
            + f" FROM generate_series(1,{rows}) i")
        db.execute(f"ANALYZE {table}")
        oid = graph.register(table)["registered"]
        reader = graph.read("read", table, predicates=[{"column": "n", "op": "ge", "value": 0}] if filtered else [])
        target = graph.invoke_llm("sum", lambda context: {"sum": keep * (keep + 1) // 2},
                                  f"Sum n for ids 1 through {keep}.", inputs=[reader])
        graph.seal()
        graph.init_effective_sets()
        if keep:
            if keep != rows:
                graph.call_exact("apply_pruning_plan", plan={"version": 1, "rules": [{
                    "source_sql_id": reader, "target_llm_id": target, "table_id": oid,
                    "remove_columns": ["id", *payload_columns],
                    "remove_rows": {"mode": "except", "row_ids": [{"id": i} for i in range(1, keep + 1)]},
                }]})
        graph.build_core_graph([reader])
        graph.install_semantic_nodes({"version": 1, "rules": []})
        graph.build_semantic_graph()
        setup_ms = (perf_counter() - start) * 1000
        writer.execute(f"UPDATE {table} SET payload_0='external' WHERE id=1")
        payload_bytes = db.execute(f"SELECT sum(octet_length(to_jsonb(t)::text)+"
                                   f"octet_length(jsonb_build_object('id',id)::text)) FROM {table} t").fetchone()[0]
        yield graph, table, setup_ms, payload_bytes
    finally:
        graph.release()
        db.execute(f"DROP SCHEMA {schema} CASCADE")


def observe(graph, mode):
    start = perf_counter()
    with graph.db.transaction():
        graph.db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        report = graph.call_exact("validate_conflicts" + ("_incremental" if mode == "incremental" else ""))
    return report, {
        "wall_ms": (perf_counter() - start) * 1000,
        "timings_ms": report["timings_ms"],
        "observation_stats": report.get("observation_stats"),
        "stats": report["stats"],
        "report_bytes": len(dumps(report).encode()),
        "actual_mode": report.get("observation_mode", "full_diagnostic"),
        "fallback_reason": report.get("fallback_reason"),
    }


def sample(graph, modes, trial, setup_ms, payload_bytes):
    reports = {}
    entries = {}
    for mode in modes:
        reports[mode], entries[mode] = observe(graph, mode)
    if "incremental" in reports:
        assert all(reports["full"][field] == reports["incremental"][field] for field in FIELDS)
    return dict(warmup=trial == 0, order=list(modes), setup_ms=setup_ms,
                full_physical_projected_bytes=payload_bytes, observations=entries)


def summarize(trials, mode):
    observations = [x["observations"][mode] for x in trials if not x["warmup"]]
    wall = sorted(x["wall_ms"] for x in observations)
    return dict(count=len(wall), median_ms=median(wall), min_ms=wall[0],
                p95_ms=wall[ceil(.95 * len(wall)) - 1], max_ms=wall[-1],
                fallback_count=sum(bool(x["fallback_reason"]) for x in observations))


def profile(db, table, keep):
    # Same SELECT shapes as the extension, on the benchmark table with its
    # real index and parameter values. Profiling is outside official timings.
    key = "(SELECT jsonb_object_agg(c.name,c.value) FROM (VALUES ('id'::text,to_jsonb(t.id))) c(name,value))"
    rows = dumps([{"key": {"id": i}, "body": True} for i in range(1, keep + 1)])
    wanted = "(SELECT jsonb_object_agg(c.name,c.value) FROM (VALUES ('id'::text,to_jsonb(k.id))) c(name,value))"
    payload = "(SELECT jsonb_object_agg(c.name,c.value) FROM (VALUES ('n'::text,to_jsonb(t.n))) c(name,value))"
    token = "pg_relation_filenode(t.tableoid)::text || ':' || t.xmin::text || ':' || t.ctid::text"
    queries = {
        "full": (f"SELECT (SELECT jsonb_object_agg(k,to_jsonb(t.*)->k) FROM unnest('{{id}}'::text[]) k),"
                 f"to_jsonb(t.*), {token} FROM ONLY {table} t ORDER BY 1 LIMIT 10001", ()),
        "key_inventory": (f"SELECT {key} FROM ONLY {table} t ORDER BY 1 LIMIT 10001", ()),
        "projected_batch": (f"SELECT req->'key'={wanted},t.tableoid IS NOT NULL,"
                            f"CASE WHEN t.tableoid IS NOT NULL THEN req->'key'={key} ELSE true END,"
                            f"CASE WHEN t.tableoid IS NOT NULL THEN {key}::text ELSE 'null' END,"
                            f"CASE WHEN t.tableoid IS NOT NULL AND (req->>'body')::bool THEN {payload} ELSE '{{}}' END,"
                            f"coalesce(to_jsonb({token})::text,'null'), (req->>'body')::bool "
                            f"FROM jsonb_array_elements(%s::jsonb) WITH ORDINALITY j(req,ord) "
                            f"CROSS JOIN LATERAL jsonb_to_record(req->'key') k(id pg_catalog.int4) "
                            f"LEFT JOIN ONLY {table} t ON t.id=k.id ORDER BY ord", (rows,)),
    }
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        return {name: {"sql": sql, "params": params, "plan": db.execute(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params).fetchone()[0]}
                for name, (sql, params) in queries.items()}


def settings(db):
    return {k: db.execute("SELECT current_setting(%s)", (k,)).fetchone()[0]
            for k in ("server_version", "jit", "work_mem", "shared_buffers", "autovacuum")}


@contextmanager
def fresh_catalog(user):
    name = "ers_sample_" + uuid4().hex
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
        start = perf_counter()
        admin.execute(sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0 ENCODING 'UTF8'").format(
            sql.Identifier(name), sql.Identifier(user)))
        try:
            with psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_ADMIN_DSN"], dbname=name),
                                 autocommit=True) as owner:
                owner.execute("CREATE EXTENSION branchlab_g0")
            dsn = make_conninfo(os.environ["BRANCHLAB_G0_DSN"], dbname=name)
            with psycopg.connect(dsn, autocommit=True) as db, psycopg.connect(dsn, autocommit=True) as writer:
                yield db, writer, (perf_counter() - start) * 1000
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def suite(db, writer, args):
    modes = ("full",) if args.reference else ("full", "incremental")
    trials = {}
    for size, columns, keep, filtered in [(100, 5, 5, False), (1000, 5, 10, False),
                                          (1000, 5, 100, True), (1000, 5, 1000, False),
                                          (1000, 20, 10, False)]:
        if args.fresh and size != 100:
            continue
        label = f"{size}_rows_{columns}_columns_{keep}_keys_{'filtered' if filtered else 'unfiltered'}"
        samples = []
        if args.fresh:
            for i in range(args.samples + 1):
                with fresh_catalog(db.info.user) as (fresh_db, fresh_writer, catalog_setup_ms):
                    with fixture(fresh_db, fresh_writer, size, columns, keep, filtered) as (
                        graph, table, setup_ms, payload_bytes,
                    ):
                        row = sample(graph, modes[::1 if i % 2 == 0 else -1], i, setup_ms, payload_bytes)
                        row["catalog_setup_ms"] = catalog_setup_ms
                        samples.append(row)
        else:
            with fixture(db, writer, size, columns, keep, filtered) as (graph, table, setup_ms, payload_bytes):
                for i in range(args.samples + 1):
                    samples.append(sample(graph, modes[::1 if i % 2 == 0 else -1], i, setup_ms if i == 0 else None, payload_bytes))
        trials[label] = dict(samples=samples, summary={mode: summarize(samples, mode) for mode in modes})
        print(label, trials[label]["summary"], flush=True)

    return dict(settings=settings(db), sample_policy="fresh database and extension per pair" if args.fresh else "same frozen graph per workload",
                cases=trials)


def order_case(db, writer, args):
    trials = []
    modes = ("full",) if args.reference else ("full", "incremental")

    def observe_order(graph):
        freeze_order(graph)
        table_oid = next(n["record"]["logical_dependencies"][0]["table_id"]
                         for n in graph.snapshot()["nodes"] if n["event"] == "Q1")
        table = db.execute("SELECT %s::oid::regclass::text", (table_oid,)).fetchone()[0]
        writer.execute(f"UPDATE {table} SET price=9000 WHERE id='A'")
        for i in range(args.samples + 1):
            trials.append(sample(graph, modes[::1 if i % 2 == 0 else -1], i,
                                 (perf_counter() - start) * 1000 if i == 0 else None, None))

    start = perf_counter()
    run_orders(db, on_sealed=observe_order, staged=True, managed=True, y_capacity=40, extra_servers=998)
    return dict(settings=settings(db), cases={"order_guarded_1000": {
        "samples": trials, "summary": {mode: summarize(trials, mode) for mode in modes}}})


def managed_case(db, writer, args):
    trials = []
    for i in range(args.samples + 1):
        observations = {}
        modes = ("full", "incremental") if i % 2 == 0 else ("incremental", "full")
        for mode in modes:
            started = perf_counter()

            def observe_order(graph):
                _, events, initial_plans = freeze_order(graph)
                txn = LogicalTransaction.adopt(graph, task=TASK)
                oids = [graph.record(events[event])["logical_dependencies"][0]["table_id"] for event in ("Q1", "Q3")]
                servers, orders = [db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0] for oid in oids]
                writer.execute(f"UPDATE {servers} SET price=12000 WHERE id='A'")

                def after_activate(state):
                    if state["generation"] == 1:
                        writer.execute(f"UPDATE {servers} SET weight=35 WHERE id='B'")

                setup_ms = (perf_counter() - started) * 1000
                observation_start = perf_counter()
                run = repair_until_observed_valid(
                    txn, order_model, pruning=pruning_model, svn=svn_model, reuse=candidate_contract,
                    plan_origin="stub", observation_mode=mode, after_activate=after_activate)
                wall_ms = (perf_counter() - observation_start) * 1000
                assert run["status"] == "NO_REPAIR_NEEDED", run
                assert commit_once(txn)["status"] == "COMMITTED"
                rows = writer.execute(f"SELECT * FROM {orders}").fetchall()
                assert rows == [(1001, "B", "Y")]
                observations[mode] = dict(
                    wall_ms=wall_ms, setup_ms=setup_ms, initial_plan_calls=len(initial_plans),
                    model_calls=[len(r["model_calls"]) for r in run["rounds"]],
                    plan_calls=[len(r["plan_calls"]) for r in run["rounds"]],
                    actual_modes=[r["observation_mode"] for r in run["rounds"]],
                    fallback_reason=None, status=run["status"], published_rows=rows)

            run_orders(db, on_sealed=observe_order, staged=True, managed=True, y_capacity=40)
        for key in ("model_calls", "plan_calls", "status", "published_rows"):
            assert observations["full"][key] == observations["incremental"][key]
        trials.append(dict(warmup=i == 0, order=modes, observations=observations))
    return dict(settings=settings(db), cases={"two_round_order": {
        "samples": trials, "summary": {mode: summarize(trials, mode) for mode in modes}}})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--samples", type=int, default=10)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--profile", action="store_true")
    group.add_argument("--fresh", action="store_true")
    group.add_argument("--order", action="store_true")
    group.add_argument("--managed", action="store_true")
    parser.add_argument("--reference", action="store_true")
    args = parser.parse_args()
    if args.fresh and args.reference:
        parser.error("--fresh uses the installed extension release")
    dsn = os.environ["BRANCHLAB_G0_DSN"]
    with psycopg.connect(dsn, autocommit=True) as db, psycopg.connect(dsn, autocommit=True) as writer:
        if args.profile:
            with fixture(db, writer, 1000, 5, 10, False) as (_, table, _, _):
                result = dict(settings=settings(db), explains=profile(db, table, 10))
        elif args.managed:
            result = managed_case(db, writer, args)
        else:
            result = order_case(db, writer, args) if args.order else suite(db, writer, args)
    args.output.write_text(dumps(result) + "\n", encoding="utf-8")
