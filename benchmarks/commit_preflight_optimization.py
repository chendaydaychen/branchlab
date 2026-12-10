"""Matched semantic commits across independent graphs, with retained history growth."""
import argparse
import os
import platform
from math import ceil
from statistics import median
from time import perf_counter

import psycopg

from benchmarks.semantic_commit import sample
from branchlab.exact_json import dumps
from examples.semantic_commit import run


def describe(rows):
    wall = sorted(r["wall_ms"] for r in rows)
    held = []
    for row in rows:
        final = row["final_attempts"][-1]
        t = final["timings"] or {}
        if "all_locks_acquired_to_receipt_ms" in t:
            held.append(float(t["all_locks_acquired_to_receipt_ms"]) + final["physical_commit_ms"])
    return dict(count=len(rows),median_ms=median(wall),p95_ms=wall[ceil(.95*len(wall))-1],
                min_ms=wall[0],max_ms=wall[-1],commits=sum(r["status"]=="COMMITTED" for r in rows),
                locked_proxy_median_ms=median(held) if held else None)


def run_suite(db, repetitions):
    settings = {key:db.execute("SELECT current_setting(%s,true)",(key,)).fetchone()[0]
                for key in ("jit","work_mem","shared_buffers","effective_cache_size","autovacuum","server_version")}
    cases = {}
    workloads = [("guarded",10,False),("guarded",100,False),("guarded",1000,False),
                 ("baseline",2,False),("pruned",2,False),("false",2,False),("two_rounds",2,True)]
    for scenario,size,repair in workloads:
        key = f"{scenario}_{size}"
        rows = []
        for i in range(repetitions+1):
            start = perf_counter()
            result = run(db,scenario,"semantic_commit",repair=repair,extra_servers=size-2)
            expected = "REFRESH_REQUIRED" if scenario=="false" else "COMMITTED"
            assert result["outcome"]["status"]==expected, result["outcome"]
            row = sample(result,(perf_counter()-start)*1000)
            row["warmup"] = i==0
            row["certificate_bytes"] = len(dumps(result["outcome"].get("final_read_certificate",{})).encode())
            row["catalog_stats_estimate"] = db.execute(
                "SELECT coalesce(jsonb_object_agg(relname,jsonb_build_object('live',n_live_tup,'dead',n_dead_tup,"
                "'autoanalyze_count',autoanalyze_count)),'{}') FROM pg_stat_user_tables "
                "WHERE schemaname='branchlab_g0' AND relname IN ('nodes','edges','set_positions','private_write_set')").fetchone()[0]
            rows.append(row)
            print(key,i,round(row["wall_ms"],2),flush=True)
        cases[key] = dict(samples=rows,summary=describe(rows[1:]))
    return dict(platform=platform.platform(),settings=settings,cases=cases)


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repetitions",type=int,default=5)
    parser.add_argument("--output",required=True)
    args = parser.parse_args()
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db:
        result = run_suite(db,args.repetitions)
    with open(args.output,"w",encoding="utf-8") as file:
        file.write(dumps(result)+"\n")
