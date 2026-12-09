"""Real G0/C1 -> first G1 build and frozen historical-ID routing; no conflicts."""
import argparse
import json
import os
import time
from uuid import uuid4

import psycopg
from psycopg import sql

from benchmarks.effective_data_sets import sample
from branchlab.physical_graph import PhysicalGraph


def observation(ms):
    return dict(repetitions=1,median_ms=ms,samples_ms=[ms],note="one actual setup observation")


def run_case(db,admin,n,k,sql_count,coverage,retention,repetitions):
    if n%5 or not 100<=n<=10000 or not 1<=sql_count<=k<=30:
        raise ValueError("N divisible by 5 in 100..10000, 1<=SQL count<=K<=30 required")
    rows=n//5
    retained=max(1,min(rows-2,int(rows*retention)))
    schema="core_bench_"+uuid4().hex
    table=schema+".source"
    db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,c1 int,c2 int,c3 int,c4 int)")
    db.execute(f"INSERT INTO {table} SELECT v,v,v,v,v FROM generate_series(1,{rows}) v")
    g=PhysicalGraph(db,uuid4().hex)
    try:
        start=time.perf_counter_ns()
        oid=g.register(table)["registered"]
        queries=[g.read(f"q{i}",table) for i in range(sql_count)]
        for i in range(k):
            g.call("llm",event=f"l{i}",context="controlled internal benchmark",inputs=[queries[i%sql_count]],output={"selected":1})
        g.seal()
        build_g0=observation((time.perf_counter_ns()-start)/1e6)
        init,_=sample(db,g.init_effective_sets,repetitions,rollback=True)
        g.init_effective_sets()
        context=g.call("get_pruning_context")
        rules=[]
        for i,e in enumerate(context["data_flow_edges"]):
            # One edge has an exclusive extra row; row 1 hits every edge.
            keep=[1,rows] if i==0 else list(range(1,retained+1))
            rules.append(dict(source_sql_id=e["source_sql_id"],target_llm_id=e["target_llm_id"],table_id=oid,
                              remove_rows=dict(mode="except",row_ids=[{"id":v} for v in keep]),remove_columns=[]))
        plan=dict(version=1,rules=rules)
        pruning,_=sample(db,lambda:g.apply_pruning_plan(plan),repetitions,rollback=True)
        g.apply_pruning_plan(plan)
        declared=queries[:int(sql_count*coverage)]
        before=g.call("effective_storage")
        core_timing,status=sample(db,lambda:g.build_core_graph(declared),repetitions,rollback=True)
        # Each sample rolled back the finalization row; this is NOT idempotent timing.
        final=g.build_core_graph(declared)
        assert final==status
        data=g.shared_data_set(queries[0])["data_nodes"]
        def cell(row):
            found=g.call("find_data",table_id=oid,row_id={"id":row},column_id="c1")
            assert len(found)==1
            return found[0]
        batches={"single_flow_hit":[cell(rows)],"no_masked_flow_hit":[cell(retained+1)],
                 "multi_flow_hit":[cell(1)],"batch":data[::max(1,len(data)//32)][:32]}
        routing={}
        for name,ids in batches.items():
            timing,routes=sample(db,lambda:g.affected_routes(ids),repetitions)
            masked=sum(r["route_type"]=="MASKED_DATA_FLOW" for r in routes)
            required=sum(r["route_type"]=="REQUIRED_READ" for r in routes)
            routing[name]=dict(timing=timing,input_nodes=len(ids),route_count=len(routes),
                               masked_route_count=masked,required_route_count=required,
                               original_READ_edge_candidates=len(ids)*sql_count,
                               uncut_DATA_FLOW_reference_candidates=len(ids)*k)
        assert routing["single_flow_hit"]["masked_route_count"]==1
        assert routing["multi_flow_hit"]["masked_route_count"]==k
        assert routing["no_masked_flow_hit"]["masked_route_count"]==0
        expected_required=sql_count-len(declared)
        assert all(routing[name]["required_route_count"]==expected_required for name in batches if name!="batch")
        after=g.call("effective_storage")
        live=admin.execute("SELECT pg_column_size(c),pg_column_size(physical_data_nodes),cardinality(physical_data_nodes) "
                           "FROM branchlab_g0.core_graphs c WHERE graph=%s",(g.transaction_id,)).fetchone()
        allocated_before=before["allocated_relations"]["core_graphs"]
        allocated_after=after["allocated_relations"]["core_graphs"]
        print(f"N={n} K={k} SQL={sql_count} coverage={coverage} G1={core_timing['median_ms']:.2f}ms ERS={final['stats']['ers_physical_node_count']}",flush=True)
        return dict(N=n,K=k,sql_count=sql_count,declared_sql_count=len(declared),declared_coverage=coverage,
                    requested_retention=retention,common_retained_rows=retained,source_rows=rows,
                    g0=build_g0,initialization=init,pruning=pruning,first_core_build=core_timing,
                    routes=routing,stats=final["stats"],core_row_bytes=live[0],physical_array_column_bytes=live[1],
                    core_relation_before=allocated_before,core_relation_after=allocated_after,
                    core_relation_increment_bytes=allocated_after["total"]-allocated_before["total"],
                    mapping_rows_payload=after["graph_rows_bytes"],extension_relation_allocations=after["allocated_relations"])
    finally:
        g.release()
        db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sizes",nargs="+",type=int,default=[100,1000,10000])
    p.add_argument("--edges",nargs="+",type=int,default=[2,10,30])
    p.add_argument("--repetitions",type=int,default=5)
    p.add_argument("--include-contrasts",action="store_true")
    p.add_argument("--output",required=True)
    args=p.parse_args()
    if args.repetitions<1: p.error("positive repetitions required")
    result=dict(cases=[],method="first G1/ERS construction and frozen first-hop lookup on genuine historical IDs",
        notes=["All primitive samples include C/SPI, validation, serialization and Unix socket round-trip.",
               "One warmup, five default observations; G0 setup has one separately identified actual observation.",
               "Init, C1 apply and first G1 build samples BEGIN/ROLLBACK outside timing; repeated build is never the idempotent fast path.",
               "Routing is measured only after committed finalization; no frozen masks are modified.",
               "N includes 5 columns and PK; multiple SQL scans share actual unchanged DataNodes, but have separate universes.",
               "Retained row 1 hits all DATA_FLOW consumers; the last row hits only the first; a pruned row has no masked route.",
               "Undeclared SQL retains REQUIRED_READ even for the nominal pruned lookup; this is intentional conservative coverage.",
               "Original READ candidate counts, uncut DATA_FLOW candidates, actual routes and distinct ERS have different denominators.",
               "Space includes rollback-sample/prior-case pages: relation increment is not an exact live-graph footprint; live tuple/array sizes reported separately.",
               "No model service, conflict detection, transitive invalidation or transaction-success experiment; cleanup excluded."])
    cases=[(n,k,2,1.0,.25) for n in args.sizes for k in args.edges]
    if args.include_contrasts:
        cases += [(1000,10,1,0.0,.25),(1000,10,2,.5,.25),(1000,10,3,1.0,.5)]
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db, \
         psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"],autocommit=True) as admin:
        assert not db.execute("SELECT rolsuper FROM pg_roles WHERE rolname=session_user").fetchone()[0]
        result["server_version"]=db.execute("SELECT version()").fetchone()[0]
        for n,k,s,c,r in cases:
            result["cases"].append(run_case(db,admin,n,k,s,c,r,args.repetitions))
            with open(args.output,"w",encoding="utf-8") as f: json.dump(result,f,indent=2)


if __name__=="__main__": main()
