"""Interleaved real repair-to-commit, with fresh or growing metadata catalogs."""
import argparse
from contextlib import contextmanager
import os
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from random import Random

import psycopg
from psycopg.conninfo import make_conninfo

from benchmarks.ers_incremental_validation import settings
from benchmarks.repair_read_frame import trial, summarize
from branchlab.exact_json import dumps
from branchlab.final_commit import repair_to_commit
from branchlab.graph_generations import LogicalTransaction
from branchlab.physical_graph import PhysicalGraph


STRATEGIES = {"A": ("full", "row"), "B": ("frame", "row"), "C": ("full", "batch"),
              "D": ("frame", "batch"), "E": ("frame", "transfer")}


def catalog(admin):
    return dict(admin.execute("SELECT 'nodes',count(*) FROM branchlab_g0.nodes UNION ALL "
                              "SELECT 'edges',count(*) FROM branchlab_g0.edges").fetchall())


def repeated_trial(db, writer, *, rows, columns, reads, changed=0, same_value=False, writes=1, fanout=1, rounds=1, collision=False, change_seed=0, full_results=False, dual_svn=False):
    schema = "mat_bench_" + uuid4().hex
    table, trigger, target = [f"{schema}.{t}" for t in ("items", "trigger", "target")]
    setup = perf_counter()
    db.execute(f"CREATE SCHEMA {schema}")
    try:
        db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,n numeric," +
                   ",".join(f"c{i} text" for i in range(columns-2)) + ")")
        db.execute(f"CREATE TABLE {trigger}(id int PRIMARY KEY,n int)")
        db.execute(f"CREATE TABLE {target}(id int PRIMARY KEY,n int)")
        db.execute(f"INSERT INTO {trigger} VALUES(1,1)")
        db.execute(f"INSERT INTO {table} SELECT i,1.00," + ",".join("'payload'" for _ in range(columns-2)) +
                   f" FROM generate_series(1,{rows}) i")
        g = PhysicalGraph(db, uuid4().hex, staged=True)
        g.register(table)
        trigger_oid = g.register(trigger)["registered"]
        g.register(target)
        q = g.read("changing", trigger)
        models = []
        for i in range(fanout):
            models.append(g.invoke_llm(f"model{i}", lambda context: {"n": context["inputs"][0]["value"][0]["n"]}, "actual repair", inputs=[q]))
        for i in range(reads):
            g.read(f"read{i}", table, filter={} if full_results else {"id": 1})
        for i in range(writes):
            g.stage_insert(f"insert{i}", target, {"id": i+1}, bindings=[dict(node=models[0], column="n", key="n")])
            g.read(f"own{i}", target)
        g.seal()
        g.init_effective_sets()
        rules = []
        if dual_svn:
            # Both guards hold initially. The writer invalidates the upper bound.
            rules = [dict(
                rule_id=f"guard{j}", protected_result=models[0],
                bindings=[dict(name="n", source_sql_id=q, table_id=trigger_oid,
                               row_id={"id": 1}, column_id="n")],
                predicate=dict(op=op, args=[{"ref": "n"}, {"const": {"type": "numeric", "value": value}}]),
            ) for j, (op, value) in enumerate([("le", "1"), ("ge", "0")])]
        g.build_core_graph([q] if dual_svn else [])
        g.install_semantic_nodes(dict(version=1, rules=rules))
        g.build_semantic_graph()
        tx = LogicalTransaction.adopt(g)
        writer.execute(f"UPDATE {trigger} SET n=2")
        updated_ids = sorted(Random(change_seed).sample(range(1, rows+1), changed))
        if updated_ids:
            count = writer.execute(f"UPDATE {table} SET n={'n' if same_value else '2'} WHERE id=ANY(%s::int[])", (updated_ids,)).rowcount
            assert count == changed
        if collision:
            writer.execute(f"INSERT INTO {target} VALUES(1,999)")
        result = dict(setup_ms=(perf_counter()-setup)*1000, change_seed=change_seed, updated_ids=updated_ids)
        return tx, result, schema, target
    except BaseException:
        db.execute(f"DROP SCHEMA {schema} CASCADE")
        raise


def run_repeated(db, writer, replay, mode, workload):
    tx, result, schema, target = repeated_trial(db, writer, **workload)
    try:
        start = perf_counter()
        def after_activate(state):
            if workload.get("rounds", 1) == 2 and state["generation"] == 1:
                writer.execute(f"UPDATE {schema}.trigger SET n=3")
        outcome = repair_to_commit(tx, lambda _, request: {"n": request["inputs"][0]["value"][0]["n"]}, observation_mode="incremental",
                                   sql_replay=replay, graph_materialization=mode, after_activate=after_activate)
        r = outcome["preparations"][0]
        first = r["rounds"][0]
        result.update(status=outcome["status"], failure=r.get("error"), lifecycle_ms=(perf_counter()-start)*1000,
                      rr_through_finish_ms=sum(x.get("rr_through_finish_ms", 0) for x in r["rounds"] if "finish" in x), steps=first.get("finish", {}).get("steps"),
                      repair_rounds=[dict(rr_through_finish_ms=x.get("rr_through_finish_ms"), steps=x["finish"].get("steps"),
                                          snapshot=x["finish"].get("snapshot"), validation_id=x["finish"].get("validation_id"),
                                          scan_stats=x["finish"].get("sql_replay_stats"), api_calls=x.get("api_calls"))
                                     for x in r["rounds"] if "finish" in x],
                      scan_stats=first.get("finish", {}).get("sql_replay_stats"), api_calls=first.get("api_calls"),
                      model_calls=[len(x["model_calls"]) for x in r["rounds"]],
                      plan_calls=[len(x["plan_calls"]) for x in r["rounds"]],
                      physical_commit_ms=[x.get("physical_commit_ms") for x in outcome["final_attempts"]],
                      published=writer.execute(f"TABLE {target}").fetchall())
        if outcome["status"] != "COMMITTED":
            tx.call("cancel_transaction", expected_generation=tx.get()["generation"])
        return result
    finally:
        db.execute(f"DROP SCHEMA {schema} CASCADE")


@contextmanager
def connections(fresh, reference117=None):
    runner = os.environ["BRANCHLAB_G0_DSN"]
    owner = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    name = "mat_sample_" + uuid4().hex if fresh else None
    with psycopg.connect(owner, autocommit=True) as control:
        if name:
            user = psycopg.conninfo.conninfo_to_dict(runner)["user"]
            control.execute(f"CREATE DATABASE {name} OWNER {user} TEMPLATE template0 ENCODING 'UTF8'")
            owner = make_conninfo(owner, dbname=name)
            runner = make_conninfo(runner, dbname=name)
        try:
            with psycopg.connect(owner, autocommit=True) as admin:
                if name:
                    admin.execute("CREATE EXTENSION branchlab_g0" + (" VERSION '1.17'" if reference117 else ""))
                if reference117:
                    assert admin.execute("SELECT extversion FROM pg_extension WHERE extname='branchlab_g0'").fetchone()[0] == "1.17"
                    admin.execute("UPDATE pg_proc SET probin=%s WHERE pronamespace='branchlab_g0'::regnamespace AND probin IS NOT NULL", (reference117,))
                with psycopg.connect(runner, autocommit=True) as db, psycopg.connect(runner, autocommit=True) as writer:
                    yield db, writer, admin
        finally:
            if name:
                control.execute(f"DROP DATABASE {name}")


def enrich(sample, admin):
    steps = [s for r in sample["repair_rounds"] for s in r["steps"]] if sample.get("repair_rounds") else sample.get("steps") or []
    stats = [s["evidence"]["graph_materialization_stats"] for s in steps
             if "graph_materialization_stats" in s["evidence"]]
    sample["materialization_ms"] = sum(s["total_materialize_ms"] for s in stats) if stats else None
    sample["metadata_spi"] = sum(sum(s["metadata_spi_by_kind"].values()) for s in stats) if stats else None
    if sample.get("steps"):
        candidate = sample["repair_rounds"][-1]["steps"][0]["candidate"] if sample.get("repair_rounds") else sample["steps"][0]["candidate"]
        row = admin.execute("SELECT graph FROM branchlab_g0.nodes WHERE id=%s", (candidate,)).fetchone()
        if row is None:
            sample["persisted_candidate"] = None
            sample["audit_unavailable_reason"] = "candidate canceled after failed repair"
            sample["catalog_after"] = catalog(admin)
            return
        graph = row[0]
        sample["persisted_candidate"] = dict(zip(
            ("nodes", "data_nodes", "body_bytes", "edges", "read_edges", "raw_edges"), admin.execute(
                "SELECT count(*),count(*) FILTER(WHERE kind='Data'),sum(pg_column_size(body)),"
                "(SELECT count(*) FROM branchlab_g0.edges WHERE graph=%s),"
                "(SELECT count(*) FROM branchlab_g0.edges WHERE graph=%s AND type='READ'),"
                "(SELECT count(*) FROM branchlab_g0.edges WHERE graph=%s AND type='READ_OWN_WRITE') "
                "FROM branchlab_g0.nodes WHERE graph=%s", (graph,)*4).fetchone()))
    sample["catalog_after"] = catalog(admin)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", nargs="+", type=int, default=[100, 1000])
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--catalog", nargs="+", choices=["fresh", "growing"], default=["fresh", "growing"])
    parser.add_argument("--strategies", nargs="+", choices=STRATEGIES, default=list(STRATEGIES))
    parser.add_argument("--repeated", action="store_true")
    parser.add_argument("--reads", nargs="+", type=int, default=[1, 4, 16])
    parser.add_argument("--columns", nargs="+", type=int, default=[5])
    parser.add_argument("--change-ratios", nargs="+", type=float, default=[0])
    parser.add_argument("--writes", nargs="+", type=int, default=[1])
    parser.add_argument("--same-value", action="store_true")
    parser.add_argument("--fanout", type=int, default=1)
    parser.add_argument("--dual-svn", action="store_true", help="Protect model0 with two source guards")
    parser.add_argument("--rounds", type=int, choices=[1, 2], default=1)
    parser.add_argument("--collision", action="store_true")
    parser.add_argument("--full-results", action="store_true")
    parser.add_argument("--reference-117-library")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.reference_117_library and any(STRATEGIES[s][1] != "row" for s in args.strategies):
        raise ValueError("1.17 reference only supports row materialization")
    report = dict(reference_117_library=args.reference_117_library, storage="Ubuntu ext4 VHDX on Z; source remains C; diagnostic logging disabled", cases={})
    cases = [(dict(rows=r, columns=c, reads=n, changed=min(r, round(r*f)), same_value=args.same_value, writes=w, fanout=args.fanout, rounds=args.rounds, collision=args.collision, full_results=args.full_results))
             for r in args.rows for c in args.columns for n in args.reads for f in args.change_ratios for w in args.writes] if args.repeated else [dict(rows=r) for r in args.rows]
    for size in cases:
        if args.dual_svn and args.repeated:
            size["dual_svn"] = True
        for kind in args.catalog:
            key = dumps(size) + "/" + kind
            samples = {s: [] for s in args.strategies}
            report["cases"][key] = dict(workload=size, catalog=kind, strategies={})
            for index in range(args.samples+1):
                strategies = args.strategies[index % len(samples):] + args.strategies[:index % len(samples)]
                if index % 2:
                    strategies = strategies[::-1]
                for strategy in strategies:
                    replay, mode = STRATEGIES[strategy]
                    with connections(kind == "fresh", args.reference_117_library) as (db, writer, admin):
                        report["settings"] = settings(db)
                        before = catalog(admin)
                        started = perf_counter()
                        sample = None
                        try:
                            sample = run_repeated(db, writer, replay, mode, dict(size, change_seed=12000+index)) if args.repeated else trial(db, writer, size["rows"], "incremental", replay, mode)
                            enrich(sample, admin)
                        except Exception as error:
                            if sample is None:
                                sample = dict(status="EXCEPTION", failure=str(error), elapsed_ms=(perf_counter()-started)*1000)
                            else:
                                sample["audit_error"] = str(error)
                        sample.update(warmup=index == 0, index=index, order=strategies, strategy=strategy, replay=replay,
                                      materialization=mode, catalog_before=before)
                        samples[strategy].append(sample)
                    report["cases"][key]["strategies"] = {
                        s: dict(samples=v, summary=summarize([x for x in v if "lifecycle_ms" in x]), all_statuses=[x["status"] for x in v if not x["warmup"]]) for s, v in samples.items()}
                    args.output.write_text(dumps(report) + "\n", encoding="utf-8")
                    print(size, kind, index, strategy, sample["status"], round(sample.get("lifecycle_ms", 0)), flush=True)
    return report


if __name__ == "__main__":
    main()
