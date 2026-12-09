"""Lightweight real-PostgreSQL C1 compilation benchmark; no model-quality claim."""
import argparse
import json
import os
import time
from uuid import uuid4

import psycopg
from psycopg import sql

from benchmarks.effective_data_sets import sample
from branchlab.physical_graph import PhysicalGraph
from branchlab.pruning import build_pruning_context, generate_pruning_plan, encoded_size


def fixed_model(context):
    # Constant two-rule protocol at every N and K; no DataNode enumeration.
    q = context["sql"][0]
    table = q["record"]["logical_dependencies"][0]["table_id"]
    rules = []
    for edge, columns in zip(context["data_flow_edges"][:2], [["c3","c4"],["id","c1","c2","c4"]]):
        rules.append(dict(source_sql_id=q["node_id"],target_llm_id=edge["target_llm_id"],table_id=table,
                          remove_rows=dict(mode="except",row_ids=[{"id":1}]),remove_columns=columns))
    return dict(version=1,rules=rules)


def run_case(db, n, k, repetitions):
    if n%5 or not 5 <= n <= 10000 or not 2 <= k <= 30:
        raise ValueError("N must be divisible by 5, 5..10000; K must be 2..30")
    schema = "pruning_bench_"+uuid4().hex
    source = schema+".source"
    db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    db.execute(f"CREATE TABLE {source}(id int PRIMARY KEY,c1 int,c2 int,c3 int,c4 int)")
    db.execute(f"INSERT INTO {source} SELECT v,v,v,v,v FROM generate_series(1,{n//5}) v")
    g = PhysicalGraph(db,uuid4().hex)
    try:
        start = time.perf_counter_ns()
        oid = g.register(source)["registered"]
        q = g.read("q",source)
        for i in range(k):
            g.call("llm",event=f"l{i}",context="benchmark",inputs=[q],output={"selected":1})
        g.seal()
        g0_ms = (time.perf_counter_ns()-start)/1e6
        start = time.perf_counter_ns()
        g.init_effective_sets()
        initialization_ms = (time.perf_counter_ns()-start)/1e6
        task = {"description":"测试桩选择行 1，用集合级规则保留两种列组合", "constraints":{"selected_id":1}}
        context_timing, context = sample(db,lambda:build_pruning_context(g,task),repetitions)
        start = time.perf_counter_ns()
        plan = generate_pruning_plan(fixed_model,context)
        adapter_ms = (time.perf_counter_ns()-start)/1e6
        compile_timing, compiled = sample(db,lambda:g.compile_pruning_plan(plan),repetitions)
        apply_timing, applied = sample(db,lambda:g.apply_pruning_plan(plan),repetitions,rollback=True)
        assert compiled["rule_count"] == applied["rule_count"] == 2
        assert compiled["edge_count"] == applied["edge_count"] == 2
        assert compiled["summary"]["planned_removal_count"] == applied["summary"]["removed_count"] == 2*n-4
        assert sorted(e["remaining_count"] for e in applied["edges"]) == [1,3]
        result = dict(N=n,K=k,source_rows=n//5,columns_including_pk=5,rule_count=2,affected_edges=2,
                      context_bytes=encoded_size(context),plan_bytes=encoded_size(plan),
                      context=context_timing,compile=compile_timing,apply_including_recompile=apply_timing,
                      per_edge=applied["edges"],g0_build_excluded_ms=g0_ms,initialization_excluded_ms=initialization_ms,
                      one_stub_adapter_excluded_ms=adapter_ms)
        print(f"N={n} K={k} context={result['context_bytes']}B compile={compile_timing['median_ms']:.3f}ms apply={apply_timing['median_ms']:.3f}ms",flush=True)
        return result
    finally:
        g.release()
        db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes",nargs="+",type=int,default=[100,1000,10000])
    parser.add_argument("--edges",nargs="+",type=int,default=[2,10,30])
    parser.add_argument("--repetitions",type=int,default=5)
    parser.add_argument("--output",required=True)
    args = parser.parse_args()
    if args.repetitions<1: parser.error("positive repetitions required")
    result = dict(cases=[],method="fixed two collection-level rules, real saved G0 and C compiler",
        notes=["Every timing includes SPI, validation, JSON encoding/decoding and Unix socket round-trip.",
               "Context timing includes full actual results and budget checks; no truncation and no source rescan.",
               "Apply includes server revalidation and recompilation, one SQL call, at most one update per targeted edge.",
               "Apply warmup/samples each BEGIN/ROLLBACK outside timing, so each starts with full masks.",
               "One warmup and five default samples; p95 is nearest-rank and not a stable tail estimate.",
               "G0 build, shared-set initialization and one fixed model stub call are timed separately; cleanup is excluded and not timed.",
               "No external model service, no LLM token measurement, no semantic-quality or end-to-end speed claim.",
               "K counts all existing DATA_FLOW edges; exactly two are covered by the same-size rule batch at every K."])
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db:
        assert not db.execute("SELECT rolsuper FROM pg_roles WHERE rolname=session_user").fetchone()[0]
        result["server_version"] = db.execute("SELECT version()").fetchone()[0]
        for n in args.sizes:
            for k in args.edges:
                result["cases"].append(run_case(db,n,k,args.repetitions))
                with open(args.output,"w",encoding="utf-8") as f:
                    json.dump(result,f,ensure_ascii=False,indent=2)


if __name__ == "__main__":
    main()
