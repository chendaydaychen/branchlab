"""True external updates + fresh RR observation, with native stage timings."""
import argparse
import json
import math
import os
import platform
import statistics
import time
from uuid import uuid4

import psycopg

from branchlab.physical_graph import PhysicalGraph


def summary(samples):
    return dict(repetitions=len(samples),median_ms=statistics.median(samples),
                p95_ms=sorted(samples)[math.ceil(.95*len(samples))-1],samples_ms=samples)


def observed(start):
    return dict(repetitions=1,samples_ms=[(time.perf_counter_ns()-start)/1e6],note="single setup observation")


def run_case(db,other,n,k,svn_count,bindings,retention,change,repetitions):
    schema="validation_bench_"+uuid4().hex; table=schema+".source"; rows=n//5
    db.execute(f"CREATE SCHEMA {schema}; CREATE TABLE {table}(id int PRIMARY KEY,c1 int,c2 int,c3 int,c4 int)")
    db.execute(f"INSERT INTO {table} SELECT v,v,v,v,v FROM generate_series(1,{rows}) v")
    g=PhysicalGraph(db,uuid4().hex)
    try:
        start=time.perf_counter_ns(); oid=g.register(table)["registered"]
        q=g.read("q",table,predicates=[dict(column="c1",op="le",value=100000)])
        targets=[g.invoke_llm(f"l{i}",lambda _: {},"controlled",inputs=[q]) for i in range(k)]
        g.seal(); setup_g0=observed(start)
        start=time.perf_counter_ns(); g.init_effective_sets()
        keep=max(1,int(rows*retention))
        for edge in g.snapshot()["edges"]:
            if edge["type"]=="DATA_FLOW":
                g.remove_from_edge(edge["id"],selector=dict(kind="columns",table_id=oid,column_ids=["c3","c4"]))
                g.remove_from_edge(edge["id"],selector=dict(kind="rows",table_id=oid,row_ids=[{"id":i} for i in range(keep+1,rows+1)]))
        g.build_core_graph([q]); setup_g1=observed(start)
        rules=[]
        for i in range(svn_count):
            specs=[]; ast=None
            for b in range(bindings):
                name=f"b{b}"
                specs.append(dict(name=name,source_sql_id=q,table_id=oid,row_id={"id":(i//k)%keep+1},column_id=["c1","c2"][b]))
                compare=dict(op="le",args=[{"ref":name},{"const":{"type":"numeric","value":"10000"}}])
                ast=compare if ast is None else dict(op="and",args=[ast,compare])
            rules.append(dict(rule_id=f"R{i}",protected_result=targets[i%k],bindings=specs,predicate=ast))
        p=dict(version=1,rules=rules)
        start=time.perf_counter_ns(); g.compile_semantic_plan(p); g.install_semantic_nodes(p); setup_svn=observed(start)
        start=time.perf_counter_ns(); g.build_semantic_graph(); db.commit(); setup_g2=observed(start)
        start=time.perf_counter_ns()
        with other.transaction():
            if change=="pruned": other.execute(f"UPDATE {table} SET c3=c3+1 WHERE id<=%s",(max(1,rows//10),))
            elif change=="one_core": other.execute(f"UPDATE {table} SET c1=c1+1 WHERE id=1")
            elif change=="two_inputs": other.execute(f"UPDATE {table} SET c1=c1+1,c2=c2+2 WHERE id=1")
            elif change=="many_core": other.execute(f"UPDATE {table} SET c1=c1+100 WHERE id<=%s",(rows//2,))
            elif change=="range_insert": other.execute(f"INSERT INTO {table} VALUES(%s,1,1,1,1)",(rows+1,))
            elif change=="null": other.execute(f"UPDATE {table} SET c1=NULL WHERE id=1")
            elif change!="none": raise ValueError("unknown change")
        update=observed(start)
        wall=[]; native={}; stats=None
        for rep in range(repetitions+1):
            db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
            try:
                start=time.perf_counter_ns(); report=g.validate_conflicts(); ms=(time.perf_counter_ns()-start)/1e6
                if rep:
                    wall.append(ms)
                    for stage,value in report["timings_ms"].items(): native.setdefault(stage,[]).append(value)
                if stats is not None: assert report["stats"]==stats
                stats=report["stats"]
            finally: db.execute("ROLLBACK")
        print(f"N={n} K={k} SVN={svn_count} {change}: {statistics.median(wall):.2f} ms; evaluated={stats['evaluated_svn_count']}",flush=True)
        return dict(N=n,K=k,svn_count=svn_count,bindings_per_svn=bindings,retained_row_fraction=retention,change=change,
            g0=setup_g0,g1_c1=setup_g1,svn_compile_install=setup_svn,g2=setup_g2,external_update=update,
            validation=summary(wall),native_stages={key:summary(samples) for key,samples in native.items()},stats=stats)
    finally:
        g.release(); db.execute(f"DROP SCHEMA {schema} CASCADE")


def main():
    parser=argparse.ArgumentParser(); parser.add_argument("--repetitions",type=int,default=5); parser.add_argument("--output",required=True)
    args=parser.parse_args()
    if args.repetitions<5: parser.error("at least five samples")
    cases=[(100,2,0,1,1.0,"none"),(100,2,8,1,.75,"pruned"),(100,2,8,1,.75,"one_core"),
           (100,2,8,2,.75,"two_inputs"),(1000,10,32,2,.25,"none"),(1000,10,32,2,.75,"one_core"),
           (1000,10,32,2,.25,"many_core"),(1000,30,32,2,.75,"range_insert"),(1000,10,32,2,.75,"null")]
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db, \
         psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as other:
        result=dict(environment=dict(platform=platform.platform(),python=platform.python_version(),
            postgresql=db.execute("SELECT version()").fetchone()[0],extension="1.5"),cases=[],failures=[],warmup=1,
            notes=["N is distinct historical cells (five per row); genuine independent external transactions commit once per case.",
                "Each validation uses a separate fresh read-write RR transaction on the graph owner backend. No TRUE cache.",
                "Client wall timing includes C call, graph lock/checks, SPI, serialization/transport and JSON decoding; excludes BEGIN/ROLLBACK.",
                "Native stages measure implementation regions, not pure AST/algorithm instructions. Frame includes permission/schema/lock checks.",
                "native_stages_ms ends before final report assembly/serialization; client wall includes that cost and dispatcher.",
                "ERS/filter stage includes grouping version evidence; reverse stage returns all affected bindings; evaluator includes AST reconstruction and frame serialization.",
                "All source tables scanned once per round. No per-binding source re-read; logic uses the same ephemeral frame.",
                "Setup and external update have one actual observation, validation one warmup plus five samples and nearest-rank small-sample p95.",
                "No full-SVN baseline, fair traditional OCC/throughput/model-quality or commit-rate experiment; sizes restricted to 100/1000."])
        for case in cases:
            result["cases"].append(run_case(db,other,*case,args.repetitions))
            with open(args.output,"w",encoding="utf8") as f: json.dump(result,f,ensure_ascii=False,indent=2)


if __name__=="__main__": main()
