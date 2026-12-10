"""Real G0 execution DAGs and external commits; conditional/eager same-round comparison."""
import argparse
import json
import os
import platform
import random
import time
from uuid import uuid4

import psycopg

from benchmarks.conflict_validation import summary, observed
from branchlab.physical_graph import PhysicalGraph


def run_case(db,other,size,shape,root_count,coverage,change,repetitions):
    schema="propagation_bench_"+uuid4().hex; table=schema+".source"
    db.execute(f"CREATE SCHEMA {schema}; CREATE TABLE {table}(id int PRIMARY KEY,n int,noise text); INSERT INTO {table} VALUES(1,1,'old')")
    g=PhysicalGraph(db,uuid4().hex)
    try:
        start=time.perf_counter_ns(); oid=g.register(table)["registered"]; q=g.read("q",table)
        llms=[]; roots=[]; rng=random.Random(20261211)
        for i in range(size):
            if shape=="chain": parents=llms[-1:]
            elif shape=="fan": parents=llms[:1]
            elif shape=="diamond":
                parents=llms[-2:] if i%3==0 else llms[-1:] if i%3==1 else llms[-2:-1]
            elif shape=="random": parents=rng.sample(llms,min(len(llms),rng.randint(1,3)))
            else: raise ValueError("unknown shape")
            inputs=parents+([q] if i<root_count else [])
            node=g.invoke_llm(f"l{i}",lambda _: {},"controlled topology",inputs=inputs,
                              controls=parents[:1] if i%7==0 else [])
            llms.append(node)
            if i<root_count: roots.append(node)
        g.seal(); g0=observed(start)
        start=time.perf_counter_ns(); g.init_effective_sets()
        for edge in g.snapshot()["edges"]:
            if edge["type"]=="DATA_FLOW":
                g.remove_from_edge(edge["id"],selector=dict(kind="columns",table_id=oid,column_ids=["id","noise"]))
        g.build_core_graph([q]); g1=observed(start)
        rules=[dict(rule_id=f"S{i}",protected_result=target,bindings=[dict(name="x",source_sql_id=q,table_id=oid,
            row_id={"id":1},column_id="n")],predicate=dict(op="le",args=[{"ref":"x"},{"const":{"type":"numeric","value":"10"}}]))
            for i,target in enumerate(roots[:int(root_count*coverage)])]
        start=time.perf_counter_ns(); g.install_semantic_nodes(dict(version=1,rules=rules)); g.build_semantic_graph(); db.commit(); g2=observed(start)
        start=time.perf_counter_ns()
        with other.transaction():
            if change=="open": other.execute(f"UPDATE {table} SET n=11")
            elif change=="blocked": other.execute(f"UPDATE {table} SET n=2")
            elif change=="pruned": other.execute(f"UPDATE {table} SET noise='changed'")
            else: raise ValueError("unknown change")
        update=observed(start)
        samples=[]; stages={}; report_sizes=[]; memory=[]; stats=None; validation_stats=None
        for i in range(repetitions+1):
            db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
            try:
                start=time.perf_counter_ns(); report=g.propagate_invalidations(); ms=(time.perf_counter_ns()-start)/1e6
                # Memory sample is an observation, not a stable topology counter.
                stable={key:value for key,value in report["stats"].items() if key!="memory_context_allocated_bytes_at_assembly"}
                if stats is not None: assert stable==stats
                stats=stable; validation_stats=report["validation_report"]["stats"]
                if i:
                    samples.append(ms); memory.append(report["stats"]["memory_context_allocated_bytes_at_assembly"])
                    report_sizes.append(len(json.dumps(report,separators=(",",":"),ensure_ascii=False).encode("utf8")))
                    for stage,ms in report["timings_ms"].items(): stages.setdefault(stage,[]).append(ms)
            finally: db.execute("ROLLBACK")
        print(f"{shape} LLM={size} roots={root_count} coverage={coverage} {change}: Invalid={stats['invalid_count']} Pending={stats['pending_count']} eager={stats['eager_immediate_invalid_count']}",flush=True)
        return dict(llm_nodes=size,shape=shape,physical_roots=root_count,svn_coverage=coverage,change=change,
            setup_g0=g0,setup_c1_g1=g1,setup_svn_g2=g2,external_update=update,client=summary(samples),
            stages={key:summary(values) for key,values in stages.items()},stats=stats,validation_stats=validation_stats,
            memory_context_allocated_bytes_samples=memory,report_bytes_samples=report_sizes)
    finally:
        g.release(); db.execute(f"DROP SCHEMA {schema} CASCADE")


def main():
    parser=argparse.ArgumentParser(); parser.add_argument("--repetitions",type=int,default=5); parser.add_argument("--output",required=True)
    args=parser.parse_args()
    if args.repetitions<5: parser.error("at least five samples")
    cases=[(32,"chain",1,0,"open"),(128,"chain",1,0,"open"),(512,"chain",1,0,"open"),
           (128,"fan",1,0,"open"),(128,"diamond",1,0,"open"),(128,"random",4,.5,"open"),
           (128,"random",16,1,"blocked"),(256,"diamond",16,.5,"blocked"),(128,"fan",1,1,"pruned")]
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db, \
         psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as other:
        result=dict(environment=dict(platform=platform.platform(),python=platform.python_version(),
            postgresql=db.execute("SELECT version()").fetchone()[0],extension="1.6"),warmup=1,failures=[],cases=[],notes=[
            "All G0 nodes/edges are produced through real controlled SQL/LLM invocation; model outputs are fixed stubs.",
            "One real external commit per independent graph, then a fresh explicit RR transaction for every sample; no cached state.",
            "The same native validation evidence and DAG feed conditional Pending propagation and eager Invalid closure within one call.",
            "Eager closure is an unconditional graph policy, not OCC/2PL or actual repair count. Pending is not permission to reuse.",
            "Client timing includes validation, metadata/SPI, serialization/transport and JSON decoding; excludes BEGIN/ROLLBACK and setup.",
            "Native regions separate task07 validation, DAG/hash/topology, seed routing checks, propagation+eager and candidate assembly.",
            "Native stages stop before final outer report formatting; not pure algorithm instructions or complete server timing.",
            "Memory is sampled allocated SPI context memory including task07 temporaries, not peak/RSS; report size is compact client JSON bytes.",
            "One warmup plus five observations, nearest-rank small-sample p95. No business replay or commit/throughput/model-quality claim."])
        for case in cases:
            result["cases"].append(run_case(db,other,*case,args.repetitions))
            with open(args.output,"w",encoding="utf8") as f: json.dump(result,f,ensure_ascii=False,indent=2)


if __name__=="__main__": main()
