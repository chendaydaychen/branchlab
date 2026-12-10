"""I01--I12: actual G0 DAGs, external commits and one trusted native RR round."""
from copy import deepcopy
import os
import random
from pathlib import Path
import subprocess
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
import pytest

from branchlab.physical_graph import PhysicalGraph
from examples.invalidation_propagation import run as order_example
from test_effective_data_sets import db, factory, flows
from test_semantic_nodes import op, ref, const, state
from test_conflict_validation import concurrent, prepared


def propagate(g):
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    try: return g.propagate_invalidations()
    finally: g.db.execute("ROLLBACK")


def complete(g,internal=(),rules=()):
    g.seal(); g.init_effective_sets(); g.build_core_graph(internal)
    g.install_semantic_nodes(dict(version=1,rules=list(rules))); g.build_semantic_graph(); g.db.commit()


def partition(r):
    nodes={n["node_id"]:n for n in r["node_states"]}
    for s,key in [("INVALID","invalid_node_ids"),("PENDING","pending_node_ids"),("VALID","valid_node_ids")]:
        assert r[key]==sorted(i for i,n in nodes.items() if n["state"]==s)
    assert len(nodes)==sum(len(r[k]) for k in ["invalid_node_ids","pending_node_ids","valid_node_ids"])
    assert sorted(r["ready_invalid_node_ids"]+r["blocked_invalid_node_ids"])==r["invalid_node_ids"]
    assert not set(r["ready_invalid_node_ids"]) & set(r["blocked_invalid_node_ids"])
    for i,node in nodes.items():
        if node["state"]=="INVALID": assert node["direct_reasons"]
        assert node["blocked_by_predecessor_ids"]==sorted(set(node["blocked_by_predecessor_ids"]))
        wanted={e["src_node_id"] for e in r["execution_dependencies"] if e["target_node_id"]==i and nodes[e["src_node_id"]]["state"]!="VALID"}
        assert set(node["blocked_by_predecessor_ids"])==wanted
        assert (i in r["ready_invalid_node_ids"])==(node["state"]=="INVALID" and not wanted)
    assert r["validation_id"]==r["validation_report"]["validation_id"]
    assert r["snapshot"]==r["validation_report"]["snapshot"]
    assert r["stats"]["validation_call_count"]==1 and r["authoritative_for_commit"] is False
    return nodes


def test_i01_contract_inherits_validation(factory):
    g,_,_,_=prepared(factory)
    with pytest.raises(psycopg.Error,match="REPEATABLE READ"): g.propagate_invalidations()
    for begin in ["BEGIN", "BEGIN ISOLATION LEVEL SERIALIZABLE", "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"]:
        g.db.execute(begin)
        try:
            with pytest.raises(psycopg.Error): g.propagate_invalidations()
        finally: g.db.execute("ROLLBACK")
    for field,value in [("report",{}),("validation_id","fake"),("node_states",[]),("validation_results",[]),("repair_candidates",[])]:
        g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        try:
            with pytest.raises(psycopg.Error): g.call("propagate_invalidations",**{field:value})
        finally: g.db.execute("ROLLBACK")
    assert propagate(g)["validation_report"]["semantic_results"]==[]


def test_i01_committed_g2_and_owner(factory,concurrent):
    g,_,_,q=factory()
    g.seal(); g.init_effective_sets(); g.build_core_graph([q]); g.install_semantic_nodes(dict(version=1,rules=[]))
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ; SAVEPOINT g2")
    g.build_semantic_graph(); g.db.execute("RELEASE SAVEPOINT g2")
    with pytest.raises(psycopg.Error,match="committed G2"): g.propagate_invalidations()
    g.db.execute("ROLLBACK"); g.build_semantic_graph()
    concurrent.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    try:
        with pytest.raises(psycopg.Error,match="another session"):
            PhysicalGraph(concurrent,g.transaction_id,create=False).propagate_invalidations()
    finally: concurrent.execute("ROLLBACK")


def test_i02_i03_real_order_frontiers(db):
    r=order_example(db)
    cases={c["scenario"]:c for c in r["cases"]}
    for name,case in cases.items():
        report=case["report"]; partition(report)
        ns={n["event"]:n for n in report["node_states"]}
        assert report["unresolved_obligations"]["writes"]["count"]==1
        assert len(report["unresolved_obligations"]["logical"])==2
        assert case["historical_graphs_unchanged"] and case["validation_business_data_unchanged"]
        if name in ["no update","noncore brand","same value update","price within budget","price boundary","memory boundary",
                    "two inputs S3 true","unchanged capacity still read"]:
            assert all(n["state"]=="VALID" for n in ns.values())
        if name in ["price over budget","memory too small"]:
            assert [ns[k]["state"] for k in ["Q1","L1","Q2","L2","Q3"]]==["INVALID","INVALID","PENDING","PENDING","PENDING"]
            assert report["ready_invalid_node_ids"]==[ns["Q1"]["node_id"]]
        if name in ["two inputs S3 false","S3 true with residual"]:
            assert [ns[k]["state"] for k in ["Q1","L1","Q2","L2","Q3"]]==["VALID","VALID","VALID","INVALID","PENDING"]
        if name=="unfiltered L1 false and S3 true":
            assert [ns[k]["state"] for k in ["Q1","L1","Q2","L2","Q3"]]==["VALID","INVALID","PENDING","PENDING","PENDING"]
            assert ns["L2"]["blocked_physical_evidence_refs"]
            assert ns["L1"]["node_id"] in ns["L2"]["blocked_by_predecessor_ids"]
        if name=="unfiltered two independent failures":
            assert ns["L1"]["state"]==ns["L2"]["state"]=="INVALID"
            assert ns["L2"]["node_id"] in report["blocked_invalid_node_ids"]
            assert report["ready_invalid_node_ids"]==[ns["L1"]["node_id"]]
        if name=="A deleted":
            assert [ns[k]["state"] for k in ["Q1","L1","Q2","L2","Q3"]]==["INVALID","INVALID","PENDING","INVALID","PENDING"]
            assert report["validation_report"]["effective_unverifiable_data_node_ids"]
            assert any(reason.get("unverifiable") for reason in ns["L1"]["direct_reasons"])


@pytest.mark.parametrize("new_value,expected",[(9,"VALID"),(11,"INVALID"),(None,"INVALID")])
def test_i04_overlap_unknown_and_independent_reasons(factory,concurrent,new_value,expected):
    g,table,node,rules=prepared(factory,overlap=2)
    concurrent.execute(f"UPDATE {table} SET c1=%s,c2=100 WHERE id=1",(new_value,))
    r=propagate(g); nodes=partition(r)
    target=rules[0]["protected_result"]
    # A second direct c2 path to the same target remains even when both SVNs pass.
    assert nodes[target]["state"]=="INVALID"
    if expected=="INVALID": assert len(nodes[target]["direct_reasons"])==2
    else: assert nodes[target]["blocked_physical_evidence_refs"]
    assert r["validation_report"]["effective_changed_data_node_ids"]


def test_i05_diamond_parallel_edges_and_invalid_precedence(factory,concurrent):
    g,table,_,q=factory(consumers=0)
    a=g.invoke_llm("a",lambda _: {},"root",inputs=[q])
    b=g.invoke_llm("b",lambda _: {},"left",inputs=[a],controls=[a])
    c=g.invoke_llm("c",lambda _: {},"right",inputs=[a])
    d=g.invoke_llm("d",lambda _: {},"diamond and own physical evidence",inputs=[b,c,q])
    independent=g.invoke_llm("independent",lambda _: {},"independent")
    complete(g,[q])
    concurrent.execute(f"UPDATE {table} SET c1=9 WHERE id=1")
    r=propagate(g); ns=partition(r)
    assert ns[a]["state"]==ns[d]["state"]=="INVALID"
    assert ns[b]["state"]==ns[c]["state"]=="PENDING" and ns[independent]["state"]=="VALID"
    assert ns[b]["blocked_by_predecessor_ids"]==[a]
    assert len(ns[b]["pending_reasons"])==2  # OUTPUT and CONTROL, one blocked predecessor.
    assert ns[d]["blocked_by_predecessor_ids"]==sorted([b,c])
    assert r["ready_invalid_node_ids"]==[a] and r["blocked_invalid_node_ids"]==[d]
    assert set(r["eager_closure_node_ids"])=={a,b,c,d}
    assert r["stats"]["visited_pair_count"]<r["stats"]["visited_dependency_count"]


def test_i04_required_read_is_an_independent_sql_seed(factory,concurrent):
    for value in [9,11]:
        g,table,_,rules=prepared(factory,internal=False)
        source=rules[0]["bindings"][0]["source_sql_id"]; target=rules[0]["protected_result"]
        concurrent.execute(f"UPDATE {table} SET c1=%s WHERE id=1",(value,))
        r=propagate(g); ns=partition(r)
        assert ns[source]["state"]=="INVALID"
        assert any(x["route_type"]=="REQUIRED_READ" and x["target_id"]==source for x in r["validation_report"]["physical_routes"]["direct_routes"])
        assert ns[target]["state"]==("PENDING" if value==9 else "INVALID")
        assert source in ns[target]["blocked_by_predecessor_ids"]
        if value==9: assert ns[target]["blocked_physical_evidence_refs"]


def test_i06_empty_mask_and_new_range_member(factory,concurrent):
    g,table,_,q=factory(rows=0,consumers=1)
    target=flows(g)[0]["dst"]
    complete(g,[q])
    concurrent.execute(f"INSERT INTO {table} VALUES(1,1,1,1,1)")
    r=propagate(g); ns=partition(r)
    assert not r["validation_report"]["changed_data_node_ids"]
    assert ns[q]["state"]=="INVALID" and ns[target]["state"]=="PENDING"
    assert r["stats"]["physical_invalid_reason_count"]==0 and r["stats"]["logical_invalid_reason_count"]==1
    assert ns[target]["pending_reasons"][0]["logical_check_refs"]


def test_i06_nonwrite_unverifiable_logical_and_mask_zero(factory,db):
    g,base,_,_=factory(consumers=0)
    table=base.rsplit(".",1)[0]+".float_source"
    db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,f float8); INSERT INTO {table} VALUES(1,1.5)")
    oid=g.register(table)["registered"]; q=g.read("float_query",table,filter={"f":1.5})
    target=g.invoke_llm("float_consumer",lambda _: {},"unknown filter",inputs=[q])
    g.seal(); g.init_effective_sets()
    g.remove_from_edge(flows(g,q)[0]["id"],selector=dict(kind="all"))
    g.build_core_graph([q]); g.install_semantic_nodes(dict(version=1,rules=[])); g.build_semantic_graph()
    r=propagate(g); ns=partition(r)
    assert ns[q]["state"]=="INVALID" and ns[target]["state"]=="PENDING"
    assert any(c["reason"]=="LOGICAL_UNVERIFIABLE" for c in ns[q]["direct_reasons"])


@pytest.mark.parametrize("zero_mask",[False,True])
@pytest.mark.parametrize("internal_reader",[False,True])
def test_i07_real_own_producer_dependency(factory,concurrent,db,zero_mask,internal_reader):
    g,table,oid,q=factory(consumers=0)
    first=g.invoke_llm("first",lambda _: {},"root",inputs=[q])
    own_table=table.rsplit(".",1)[0]+".own_source"
    db.execute(f"CREATE TABLE {own_table}(id int PRIMARY KEY,c1 int,c2 int,c3 int,c4 int)")
    g.register(own_table)
    writer=g.insert("writer",own_table,{"id":3,"c1":42},controls=[first])
    reader=g.read("reader",own_table,filter={"id":3})
    consumer=g.invoke_llm("own_consumer",lambda _: {},"self-produced",inputs=[reader])
    g.seal(); g.init_effective_sets()
    # Separate tables avoid treating the real G0 INSERT as an external phantom
    # in the earlier read. Changes reach this branch via producer uncertainty.
    if zero_mask: g.remove_from_edge(flows(g,reader)[0]["id"],selector=dict(kind="all"))
    g.build_core_graph([q,reader] if internal_reader else [q]); g.install_semantic_nodes(dict(version=1,rules=[])); g.build_semantic_graph()
    initial=propagate(g)
    assert initial["invalid_node_ids"]==initial["pending_node_ids"]==[]
    assert initial["unresolved_obligations"]["own_reads"]["count"]==(0 if zero_mask and internal_reader else 5)
    concurrent.execute(f"UPDATE {table} SET c1=9 WHERE id=1")
    r=propagate(g); ns=partition(r)
    assert [ns[n]["state"] for n in [first,writer,reader,consumer]]==["INVALID","PENDING","PENDING","PENDING"]
    types={e["dependency_type"] for e in r["execution_dependencies"]}
    assert "OWN_READ_OWN_WRITE" in types
    if not zero_mask: assert "OWN_G2_MASKED_DATA_FLOW" in types
    if not internal_reader: assert "OWN_G2_REQUIRED_READ" in types
    for e in r["execution_dependencies"]:
        if e["dependency_type"].startswith("OWN_"):
            assert all(e[k]>0 for k in ["data_node_id","write_edge_id","read_own_write_edge_id","read_edge_id"])


def test_i09_snapshot_and_round_recomputation(factory,concurrent):
    g,table,_,_=prepared(factory)
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    fixed=g.db.execute("SELECT pg_current_snapshot()::text").fetchone()[0]
    concurrent.execute(f"UPDATE {table} SET c1=11 WHERE id=1")
    try:
        old=g.propagate_invalidations(); assert old["snapshot"]==fixed and not old["invalid_node_ids"]
    finally: g.db.execute("ROLLBACK")
    fresh=propagate(g); assert fresh["invalid_node_ids"] and fresh["validation_id"]!=old["validation_id"]
    concurrent.execute(f"UPDATE {table} SET c1=1 WHERE id=1")
    restored=propagate(g)
    assert not restored["invalid_node_ids"] and restored["validation_report"]["version_changes"]


def test_i10_immutable_transaction_errors_and_release(factory,concurrent):
    g,table,_,_=prepared(factory)
    before=(state(g),g.semantic_nodes(),g.semantic_graph())
    concurrent.execute(f"UPDATE {table} SET c1=11 WHERE id=1")
    rows=g.db.execute(f"TABLE {table}").fetchall()
    r=propagate(g); partition(r)
    assert (state(g),g.semantic_nodes(),g.semantic_graph())==before
    assert g.db.execute(f"TABLE {table}").fetchall()==rows
    concurrent.execute("BEGIN"); concurrent.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ; SET LOCAL statement_timeout='100ms'; SAVEPOINT validation")
    try:
        with pytest.raises(psycopg.errors.QueryCanceled): g.propagate_invalidations()
        g.db.execute("ROLLBACK TO SAVEPOINT validation")
    finally: g.db.execute("ROLLBACK"); concurrent.execute("ROLLBACK")
    assert (state(g),g.semantic_nodes(),g.semantic_graph())==before
    g.release()
    with pytest.raises(psycopg.Error,match="graph missing"): propagate(g)


@pytest.mark.parametrize("fault",["cycle","bad_endpoint","own_provenance"])
def test_i11_corrupt_dag_fails_closed(factory,fault):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for isolated DAG corruption")
    g,table,_,q=factory(consumers=0)
    a=g.invoke_llm("a",lambda _: {},"root",inputs=[q])
    b=g.invoke_llm("b",lambda _: {},"later",inputs=[a])
    g.insert("writer",table,{"id":3,"c1":42})
    reader=g.read("reader",table)
    g.invoke_llm("own_consumer",lambda _: {},"own",inputs=[reader])
    complete(g)
    with psycopg.connect(dsn,autocommit=True) as admin:
        if fault=="own_provenance":
            e=admin.execute("SELECT id,src FROM branchlab_g0.edges WHERE graph=%s AND type='READ_OWN_WRITE'",(g.transaction_id,)).fetchone()
            admin.execute("UPDATE branchlab_g0.edges SET src=%s WHERE graph=%s AND id=%s",(q,g.transaction_id,e[0]))
        else:
            e=admin.execute("SELECT id,src FROM branchlab_g0.edges WHERE graph=%s AND type='OUTPUT' AND src=%s AND dst=%s",(g.transaction_id,a,b)).fetchone()
            if fault=="cycle":
                # Existing a->b plus a new b->a: impossible through normal add_edge.
                added=admin.execute("INSERT INTO branchlab_g0.edges(graph,src,dst,type) VALUES(%s,%s,%s,'CONTROL') RETURNING id",(g.transaction_id,b,a)).fetchone()[0]
            else: admin.execute("UPDATE branchlab_g0.edges SET src=%s WHERE graph=%s AND id=%s",(q,g.transaction_id,e[0]))
        try:
            with pytest.raises(psycopg.Error): propagate(g)
        finally:
            if fault=="cycle": admin.execute("DELETE FROM branchlab_g0.edges WHERE graph=%s AND id=%s",(g.transaction_id,added))
            else: admin.execute("UPDATE branchlab_g0.edges SET src=%s WHERE graph=%s AND id=%s",(e[1],g.transaction_id,e[0]))
    partition(propagate(g))


def test_i11_seeded_real_dag_reference(factory,concurrent):
    rng=random.Random(20261211)
    for _ in range(6):
        g,table,_,q=factory(consumers=0)
        llms=[]
        for i in range(16):
            parents=rng.sample(llms,min(len(llms),rng.randint(0,3)))
            inputs=parents+([q] if i%5==0 else [])
            llms.append(g.invoke_llm(f"l{i}",lambda _: {},"random DAG",inputs=inputs,
                controls=parents[:1] if rng.random()<.5 else []))
        original=[e for e in g.snapshot()["edges"] if e["type"] in ("DATA_FLOW","OUTPUT","CONTROL")]
        complete(g,[q])
        concurrent.execute(f"UPDATE {table} SET c1=9 WHERE id=1")
        r=propagate(g); ns=partition(r)
        expected={i:("INVALID" if i in llms[::5] else "VALID") for i in ns}
        predecessors={i:set() for i in ns}
        assert {(e["src_node_id"],e["target_node_id"],e["dependency_type"],e["edge_id"]) for e in r["execution_dependencies"]}=={
            (e["src"],e["dst"],e["type"],e["id"]) for e in original}
        for e in original: predecessors[e["dst"]].add(e["src"])
        for i in sorted(ns):
            if expected[i]=="VALID" and any(expected[p]!="VALID" for p in predecessors[i]): expected[i]="PENDING"
        assert {i:n["state"] for i,n in ns.items()}==expected
        assert set(r["eager_closure_node_ids"])=={i for i,s in expected.items() if s!="VALID"}
        assert r["stats"]["visited_dependency_count"]<=r["stats"]["dag_dependency_count"]


@pytest.mark.parametrize("count",[0,3])
def test_i05_empty_and_independent_nodes(db,count):
    g=PhysicalGraph(db,uuid4().hex)
    try:
        for i in range(count): g.invoke_llm(f"independent{i}",lambda _: {},"independent")
        complete(g)
        r=propagate(g); partition(r)
        assert r["stats"]["valid_count"]==count and not r["execution_dependencies"]
    finally: g.release()


def test_i08_private_c_walk_pending_only_seed(tmp_path):
    """Synthetic private-kernel unit case, not a DB/evidence/performance claim."""
    source=tmp_path/"walk.c"; binary=tmp_path/"walk"
    source.write_text(r'''
#include <assert.h>
#include "propagation_walk.h"
static int callbacks=0;
static void record(void *unused,int pair,int state) { (void)unused; (void)pair; assert(state>0); callbacks++; }
int main(void) {
    BlWalkNode nodes[8]={{1,0,0},{2,3,0},{0,4,0},{0,5,0},{0,6,0},{0,-1,0},{2,7,0},{0,-1,0}};
    BlWalkPair pairs[8]={{1,1},{2,2},{5,-1},{3,-1},{3,-1},{4,-1},{6,-1},{7,-1}};
    int expected[8]={1,2,1,1,1,1,2,1};
    int eager[8]={0,1,0,1,1,0,1,1};
    BlWalkCounts counts=bl_propagation_walk(8,nodes,pairs,record,0);
    int i;
    for(i=0;i<8;i++) { assert(nodes[i].state==expected[i]); assert(nodes[i].eager==eager[i]); }
    assert(counts.conditional_pairs==8 && counts.eager_pairs==4 && callbacks==8);
    return 0;
}
''',encoding="utf8")
    native=Path(__file__).resolve().parents[1]/"native"
    subprocess.run(["cc","-std=c99","-Wall","-Werror","-I",str(native),str(source),"-o",str(binary)],check=True,capture_output=True)
    subprocess.run([str(binary)],check=True,capture_output=True)


def test_i12_upgrade_15_preserves_graph_and_legacy_validation(db):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for isolated upgrade")
    name="propagation_upgrade_"+uuid4().hex; login=db.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(dsn,autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(sql.Identifier(name)))
        try:
            control.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(sql.Identifier(name),sql.Identifier(login)))
            with psycopg.connect(make_conninfo(dsn,dbname=name),autocommit=True) as admin, \
                 psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"],dbname=name),autocommit=True) as normal:
                admin.execute("CREATE EXTENSION branchlab_g0 VERSION '1.5'")
                normal.execute("CREATE SCHEMA demo; CREATE TABLE demo.t(id int PRIMARY KEY,n int); INSERT INTO demo.t VALUES(1,1)")
                g=PhysicalGraph(normal,uuid4().hex); g.register("demo.t"); q=g.read("q","demo.t")
                g.invoke_llm("l",lambda _: {},"task",inputs=[q]); complete(g,[q])
                before=(state(g),g.semantic_nodes(),g.semantic_graph()); partition(propagate(g))
                admin.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.6'")
                partition(propagate(g)); assert (state(g),g.semantic_nodes(),g.semantic_graph())==before
                normal.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                try: assert g.validate_conflicts()["input_source"]=="current_database_snapshot"
                finally: normal.execute("ROLLBACK")
                g.release()
        finally: control.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
