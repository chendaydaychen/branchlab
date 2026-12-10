"""Sparse G2 overhead on real histories; no concurrency or throughput claims."""
import argparse
import json
import os
import platform
import time
from uuid import uuid4

import psycopg

from benchmarks.effective_data_sets import sample
from branchlab.physical_graph import PhysicalGraph


def observation(start):
    return dict(repetitions=1,samples_ms=[(time.perf_counter_ns()-start)/1e6],note="single actual setup observation")


def allocated(admin):
    return {name:dict(heap=heap,indexes=indexes,total=total) for name,heap,indexes,total in admin.execute(
        "SELECT relname,pg_relation_size(c.oid),pg_indexes_size(c.oid),pg_total_relation_size(c.oid) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='branchlab_g0' AND relname IN ('semantic_graphs','semantic_route_coverage')").fetchall()}


def run_case(db,admin,n,k,svn_count,bindings,overlap,repetitions):
    schema="g2_bench_"+uuid4().hex; table=schema+".source"
    db.execute(f"CREATE SCHEMA {schema}")
    db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,c1 int,c2 int,c3 int,c4 int)")
    db.execute(f"INSERT INTO {table} SELECT v,v,v,v,v FROM generate_series(1,{n//5}) v")
    g=PhysicalGraph(db,uuid4().hex)
    try:
        start=time.perf_counter_ns()
        oid=g.register(table)["registered"]; q=g.read("q",table)
        targets=[g.invoke_llm(f"l{i}",lambda _: {},"controlled",inputs=[q]) for i in range(k)]
        g.seal(); g0=observation(start)
        start=time.perf_counter_ns()
        g.init_effective_sets(); g.build_core_graph([q]); g1=observation(start)
        def location(index):
            return dict(table_id=oid,row_id={"id":index//5+1},column_id=["id","c1","c2","c3","c4"][index%5])
        rules=[]
        for i in range(svn_count):
            target=targets[0 if overlap else i%k]
            start_index=0 if overlap else (i//k*bindings)%(n-bindings+1)
            specs=[]; ast=None
            for b in range(bindings):
                name=f"b{b}"; specs.append(dict(name=name,source_sql_id=q,**location(start_index+b)))
                compare=dict(op="le",args=[{"ref":name},{"const":{"type":"numeric","value":"1000000"}}])
                ast=compare if ast is None else dict(op="and",args=[ast,compare])
            rules.append(dict(rule_id=f"R{i}",protected_result=target,bindings=specs,predicate=ast))
        p=dict(version=1,rules=rules)
        start=time.perf_counter_ns(); g.compile_semantic_plan(p); compile_time=observation(start)
        start=time.perf_counter_ns(); g.install_semantic_nodes(p); install_time=observation(start)
        before=allocated(admin)
        first_build,status=sample(db,g.build_semantic_graph,repetitions,rollback=True)
        assert admin.execute("SELECT count(*) FROM branchlab_g0.semantic_graphs WHERE graph=%s",(g.transaction_id,)).fetchone()[0]==0
        assert g.build_semantic_graph()==status
        data=g.shared_data_set(q)["data_nodes"]
        dense=[g.call("find_data",**location(i))[0] for i in range(min(n,bindings*4))]
        batches=dict(single=[dense[0]],multi_binding=dense,batch=data[::max(1,len(data)//32)][:32],uncovered=[data[-1]])
        routing={}
        for name,ids in batches.items():
            baseline,original=sample(db,lambda:g.affected_routes(ids),repetitions)
            overlay,actual=sample(db,lambda:g.semantic_affected_routes(ids),repetitions)
            reverse,nodes=sample(db,lambda:g.affected_semantic_nodes(ids),repetitions)
            frame=[dict(svn_id=i,result="TRUE") for i in actual["affected_svn_ids"]]
            gates,resolved=sample(db,lambda:g.resolve_semantic_gates(ids,frame),repetitions)
            assert len(original)==len(actual["direct_routes"])+len(actual["guarded_routes"])
            assert [s["svn_id"] for s in nodes]==actual["affected_svn_ids"]
            routing[name]=dict(input_count=len(ids),g1_route_count=len(original),direct_count=len(actual["direct_routes"]),
                guarded_count=len(actual["guarded_routes"]),affected_svn_count=len(nodes),g1=baseline,g2=overlay,reverse=reverse,gates=gates)
        live=admin.execute("SELECT count(*),coalesce(sum(pg_column_size(c)),0) FROM branchlab_g0.semantic_route_coverage c WHERE graph=%s",(g.transaction_id,)).fetchone()
        marker=admin.execute("SELECT pg_column_size(g) FROM branchlab_g0.semantic_graphs g WHERE graph=%s",(g.transaction_id,)).fetchone()[0]
        after=allocated(admin)
        print(f"N={n} K={k} SVN={svn_count} B={bindings} overlap={overlap} build={first_build['median_ms']:.2f} ms",flush=True)
        return dict(N=n,K=k,svn_count=svn_count,bindings_per_svn=bindings,overlap=overlap,
            g0=g0,g1=g1,svn_compile=compile_time,svn_install=install_time,first_g2_build=first_build,
            routing=routing,stats=status["stats"],live_coverage_rows=live[0],live_coverage_tuple_bytes=live[1],
            live_marker_tuple_bytes=marker,allocated_before=before,allocated_after=after)
    finally:
        g.release(); db.execute(f"DROP SCHEMA {schema} CASCADE")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--repetitions",type=int,default=5)
    parser.add_argument("--output",required=True)
    args=parser.parse_args()
    if args.repetitions<5: parser.error("at least five samples required")
    cases=[(100,2,0,1,False),(100,2,1,1,False),(100,2,8,2,False),
           (100,10,32,4,True),(1000,10,8,4,False),(1000,30,32,4,False),
           (1000,30,256,1,True)]
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db, \
         psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"],autocommit=True) as admin:
        assert not db.execute("SELECT rolsuper FROM pg_roles WHERE rolname=session_user").fetchone()[0]
        result=dict(environment=dict(platform=platform.platform(),python=platform.python_version(),
            postgresql=db.execute("SELECT version()").fetchone()[0],extension="1.4"),cases=[],failures=[],
            notes=["N is distinct historical DataNodes including five columns per row; K consumers share one universe.",
                   "No C1 pruning in these controlled scale cases: all N*K masked routes remain before G2; internal SQL explicitly declared.",
                   "Setup G0/G1/SVN compile/install are separate single observations; table creation/load excluded.",
                   "One warmup and five samples; first G2 build rolled back each sample, never the idempotent return.",
                   "Every query sample includes ownership checks, SPI, client Unix-socket round-trip and serialization.",
                   "G1/G2 use the same graph and inputs but have different output semantics; not a throughput comparison.",
                   "No model/evaluator/current read/conflict/scheduling/commit experiment. Pure supplied TRUE results only.",
                   "Relation allocations include indexes, TOAST, rollback dead tuples and previous cases; live tuple payload is graph-scoped.",
                   "p95 is nearest rank on five samples, a preliminary small-sample statistic."])
        for case in cases:
            result["cases"].append(run_case(db,admin,*case,args.repetitions))
            with open(args.output,"w",encoding="utf8") as f: json.dump(result,f,ensure_ascii=False,indent=2)


if __name__=="__main__": main()
