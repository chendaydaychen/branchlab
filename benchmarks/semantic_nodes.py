"""Lightweight native SVN timing. No conflicts, current-value reads or gating."""
import argparse
import json
import os
import platform
import time
from uuid import uuid4

import psycopg

from benchmarks.effective_data_sets import sample
from branchlab.physical_graph import PhysicalGraph
from branchlab.semantic import build_semantic_context, generate_semantic_plan


def observation(start):
    return dict(repetitions=1,samples_ms=[(time.perf_counter_ns()-start)/1e6],note="single setup observation")


def run_case(db, bindings, depth, rules, repetitions):
    schema="svn_bench_"+uuid4().hex
    table=schema+".source"
    db.execute(f"CREATE SCHEMA {schema}")
    db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,"+",".join(f"c{i} numeric" for i in range(bindings))+")")
    db.execute(f"INSERT INTO {table} VALUES(1,"+",".join(["0.1"]*bindings)+")")
    g=PhysicalGraph(db,uuid4().hex)
    try:
        start=time.perf_counter_ns()
        oid=g.register(table)["registered"]
        q=g.read("q",table)
        target=g.invoke_llm("l",lambda _: {},"controlled benchmark",inputs=[q])
        g.seal(); g0=observation(start)
        start=time.perf_counter_ns()
        g.init_effective_sets(); g.build_core_graph([q]); g1=observation(start)
        specs=[dict(name=f"b{i}",source_sql_id=q,table_id=oid,row_id={"id":1},column_id=f"c{i}") for i in range(bindings)]
        level=[dict(op="le",args=[{"ref":f"b{i}"},{"const":{"type":"numeric","value":"1"}}]) for i in range(bindings)]
        actual_depth=2
        while len(level)>1:
            level=[dict(op="and",args=level[i:i+2]) if i+1<len(level) else level[i] for i in range(0,len(level),2)]
            actual_depth+=1
        ast=level[0]
        while actual_depth<depth:
            # NOT pairs preserve historical truth; requested depths are even offsets.
            ast=dict(op="not",args=[dict(op="not",args=[ast])]); actual_depth+=2
        p=dict(version=1,rules=[dict(rule_id=f"S{i}",protected_result=target,bindings=specs,predicate=ast) for i in range(rules)])
        context_timing,ctx=sample(db,lambda:build_semantic_context(g,"each source value at most 1"),repetitions)
        model_timing,_=sample(db,lambda:generate_semantic_plan(lambda _:p,ctx),repetitions)
        compile_timing,_=sample(db,lambda:g.compile_semantic_plan(p),repetitions)
        first_install,_=sample(db,lambda:g.install_semantic_nodes(p),repetitions,rollback=True)
        assert not g.semantic_nodes()["installed"]
        g.install_semantic_nodes(p)
        historical,_=sample(db,lambda:g.evaluate_semantic_node(1),repetitions)
        frame={f"b{i}":dict(type="numeric",value="0.2") for i in range(bindings)}
        supplied,result=sample(db,lambda:g.evaluate_semantic_node(1,mode="supplied",values=frame),repetitions)
        assert result["result"]=="TRUE"
        return dict(bindings=bindings,ast_depth=actual_depth,rules=rules,
                    setup_g0=g0,setup_sets_g1=g1,context=context_timing,model_stub=model_timing,
                    compile_bind=compile_timing,first_install=first_install,
                    historical=historical,supplied=supplied)
    finally:
        g.release(); db.execute(f"DROP SCHEMA {schema} CASCADE")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--repetitions",type=int,default=5)
    parser.add_argument("--output",required=True)
    args=parser.parse_args()
    if args.repetitions<5: parser.error("at least five samples required")
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db:
        result=dict(environment=dict(platform=platform.platform(),python=platform.python_version(),
            postgresql=db.execute("SELECT version()").fetchone()[0],extension=db.execute(
                "SELECT extversion FROM pg_extension WHERE extname='branchlab_g0'").fetchone()[0]),
            method="one warmup; client round-trip wall time in ms; first-install samples rolled back; no idempotent timing; no real model or conflicts",
            failures=[],cases=[])
        for b,d,r in [(1,2,1),(1,8,1),(1,16,1),(4,4,1),(16,6,1),(32,7,1),(1,2,8),(1,2,32),(1,2,256)]:
            result["cases"].append(run_case(db,b,d,r,args.repetitions))
        with open(args.output,"w",encoding="utf8") as f:
            json.dump(result,f,ensure_ascii=False,indent=2)


if __name__=="__main__": main()
