"""Compare matched successful submissions using independently frozen graphs."""
import argparse
import os
import platform
from math import ceil
from statistics import median
from time import perf_counter
from uuid import uuid4

import psycopg

from benchmarks.semantic_commit import sample
from branchlab.exact_json import dumps
from branchlab.final_commit import commit_once
from branchlab.graph_generations import LogicalTransaction
from branchlab.physical_graph import PhysicalGraph
from examples.semantic_commit import run


def summary(rows):
    wall = sorted(r["wall_ms"] for r in rows)
    held, raw, native_total = [], [], []
    for row in rows:
        final = row["final_attempts"][-1]
        timing = final["timings"]
        if timing and "certification_ms" in timing:
            raw.append(float(timing["certification_ms"]))
        if timing and "all_locks_acquired_to_receipt_ms" in timing:
            held.append(float(timing["all_locks_acquired_to_receipt_ms"]) + final["physical_commit_ms"])
        if timing and timing.get("native_runtime"):
            rt = timing["native_runtime"]
            native_total.append(sum(float(rt[k]) for k in ("load_ms","history_ms","current_index_ms","match_ms","assembly_ms")))
    return dict(count=len(rows),median_ms=median(wall),p95_ms=wall[ceil(.95*len(wall))-1],
                max_ms=wall[-1],commits=sum(r["status"]=="COMMITTED" for r in rows),
                locked_raw_median_ms=median(raw) if raw else None,
                locked_proxy_median_ms=median(held) if held else None,
                native_including_history_median_ms=median(native_total) if native_total else None)


def suite(db, sizes, smoke=False):
    settings = {k:db.execute("SELECT current_setting(%s)",(k,)).fetchone()[0]
                for k in ("server_version","jit","work_mem","shared_buffers","autovacuum")}
    cases = {}
    workloads = [("guarded",n) for n in sizes]
    if not smoke:
        workloads.extend((scenario,2) for scenario in ("baseline","pruned","false","two_rounds"))
    for scenario,size in workloads:
        rows = []
        reps = 10 if size>=1000 else 5
        for i in range(reps+1):
            started = perf_counter()
            trial = run(db,scenario,"semantic_commit",repair=scenario=="two_rounds",extra_servers=size-2)
            row = sample(trial,(perf_counter()-started)*1000)
            expected = "REFRESH_REQUIRED" if scenario=="false" else "COMMITTED"
            assert row["status"]==expected, trial["outcome"]
            row["warmup"] = i==0
            row["certificate_bytes"] = len(dumps(trial["outcome"].get("final_read_certificate",{})).encode())
            rows.append(row)
            print(scenario,size,i,round(row["wall_ms"],2),flush=True)
        cases[f"{scenario}_{size}"] = dict(samples=rows,summary=summary(rows[1:]))
    return dict(platform=platform.platform(),settings=settings,cases=cases)


def repeated_read(db, reads, writes):
    schema = "native_bench_" + uuid4().hex
    table, target = f"{schema}.source", f"{schema}.target"
    db.execute(f"CREATE SCHEMA {schema}")
    try:
        db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,value numeric)")
        db.execute(f"CREATE TABLE {target}(id int PRIMARY KEY)")
        db.execute(f"INSERT INTO {table} SELECT i,i FROM generate_series(1,100) i")
        graph = PhysicalGraph(db, uuid4().hex, staged=True)
        graph.register(table)
        graph.register(target)
        for i in range(reads):
            graph.read(f"read{i}",table,predicates=[dict(column="id",op="ge",value=i)])
        for i in range(writes):
            graph.stage_insert(f"write{i}",target,{"id":i+1})
        graph.seal()
        graph.init_effective_sets()
        graph.build_core_graph()
        graph.install_semantic_nodes({"version":1,"rules":[]})
        graph.build_semantic_graph()
        transaction = LogicalTransaction.adopt(graph)
        started = perf_counter()
        result = commit_once(transaction,"semantic_commit")
        elapsed = (perf_counter()-started)*1000
        assert result["status"]=="COMMITTED", result
        with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as observer:
            assert observer.execute(f"SELECT count(*) FROM {target}").fetchone()[0]==writes
        return dict(status=result["status"],wall_ms=elapsed,
                    final_attempts=[dict(timings=result["timings"],physical_commit_ms=result["physical_commit_ms"])],
                    publication_count=len(result["publication"]),
                    certificate_bytes=len(dumps(result["final_read_certificate"]).encode()))
    finally:
        db.execute(f"DROP SCHEMA {schema} CASCADE")


def repeated_suite(db):
    cases = {}
    for reads,writes in ((1,0),(4,1),(16,10)):
        rows = [repeated_read(db,reads,writes) for _ in range(6)]
        cases[f"reads_{reads}_writes_{writes}"] = dict(samples=rows,summary=summary(rows[1:]))
    return cases


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output",required=True)
    parser.add_argument("--sizes",type=int,nargs="+",default=[10,100,1000])
    parser.add_argument("--guarded-only",action="store_true")
    parser.add_argument("--repeated-reads",action="store_true")
    args = parser.parse_args()
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db:
        result = repeated_suite(db) if args.repeated_reads else suite(db,args.sizes,args.guarded_only)
    with open(args.output,"w",encoding="utf-8") as file:
        file.write(dumps(result)+"\n")
