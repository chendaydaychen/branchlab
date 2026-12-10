"""R01--R12: ordinary-role native G2; Python reference is assertion-only."""
from copy import deepcopy
import itertools
import os
import random
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
import pytest

from branchlab.physical_graph import PhysicalGraph
from examples.semantic_graph import run as order_example
from test_effective_data_sets import db, factory, flows
from test_semantic_nodes import ready, plan, op, ref, const, values, state


def installed(factory, *, overlap=1, internal=True):
    g,table,rule=ready(factory,internal=internal)
    rules=[]
    for i in range(overlap):
        r=deepcopy(rule); r["rule_id"]=f"R{i+1}"; rules.append(r)
    g.install_semantic_nodes(dict(version=1,rules=rules))
    node=g.semantic_nodes()["nodes"][0]["bindings"][0]["data_node_id"]
    return g,table,node,rules


def identity(r):
    return tuple(r[k] for k in ["data_node_id","via_sql_id","edge_id","target_id","route_type"])


def results(*states):
    return [dict(svn_id=i,result=s) for i,s in enumerate(states,1) if s is not None]


def test_r01_requirements_and_empty_plan(factory):
    g,_,_,q=factory()
    with pytest.raises(psycopg.Error,match="sealed"): g.build_semantic_graph()
    g.seal()
    with pytest.raises(psycopg.Error,match="frozen G1"): g.build_semantic_graph()
    g.init_effective_sets(); g.build_core_graph([q])
    with pytest.raises(psycopg.Error,match="installed plan"): g.build_semantic_graph()
    g.install_semantic_nodes(dict(version=1,rules=[]))
    for f in [g.semantic_graph,lambda:g.semantic_affected_routes([]),lambda:g.affected_semantic_nodes([]),
              lambda:g.resolve_semantic_gates([],[])]:
        with pytest.raises(psycopg.Error,match="build_semantic_graph"): f()
    before=state(g)
    status=g.build_semantic_graph()
    assert status["stats"]["covered_route_count"]==0
    assert status["stats"]["g1_physical_route_count"]==status["stats"]["residual_route_count"]==20
    ids=g.effective_read_set()["physical_data_nodes"]
    routes=g.semantic_affected_routes(ids)
    assert routes==dict(direct_routes=g.affected_routes(ids),guarded_routes=[],affected_svn_ids=[])
    assert g.affected_semantic_nodes(ids)==[]
    assert state(g)==before


def test_r02_r04_real_order_and_pure_evaluator_gates(db):
    r=order_example(db)
    assert r["unchanged"]
    stats=r["status"]["stats"]
    assert [stats[k] for k in ["g1_physical_route_count","covered_route_count","coverage_membership_count",
                              "residual_route_count","svn_count","svn_input_count","conditional_output_count"]]==[7,4,4,3,3,4,3]
    assert stats["inherited_g1_stats"]["ers_physical_node_count"]==7
    paths=r["all_effective_routes"]
    assert len(paths["direct_routes"])==3 and len(paths["guarded_routes"])==4
    cases=r["scenarios"]
    assert [c["gates"]["guarded_routes"][0]["gate_state"] for c in cases[:6]]==[
        "BLOCKED","OPEN_FALSE","PENDING","BLOCKED","OPEN_FALSE","OPEN_UNKNOWN"]
    assert cases[3]["gates"]["affected_svn_ids"]==[3]
    assert len(cases[3]["gates"]["guarded_routes"])==2
    assert len(cases[3]["affected_nodes"])==1 and len(cases[3]["affected_nodes"][0]["bindings"])==2
    assert cases[6]["gates"]["direct_routes"]==cases[6]["gates"]["guarded_routes"]==[]
    assert cases[7]["gates"]["blocked_physical_target_ids"]==[]
    assert len(cases[7]["gates"]["unblocked_target_ids"])==1
    g2=r["g2"]; g1=g2["g1_provenance_only"]
    for key in ["logical_reads","writes","execution_edges","required_read"]:
        assert g2["inherited_dependencies"][key]==g1[key]


def test_r03_exact_sql_consumer_and_historical_version(factory,db):
    g,table,oid,q=factory()
    same=g.read("same",table)
    db.execute(f"UPDATE {table} SET c1=7 WHERE id=1")
    newer=g.read("newer",table)
    target=g.invoke_llm("both",lambda _: {},"three SQLs",inputs=[q,same,newer])
    g.seal(); g.init_effective_sets(); g.build_core_graph([q,same,newer])
    rule=dict(rule_id="S",protected_result=target,bindings=[dict(name="x",source_sql_id=q,table_id=oid,
        row_id={"id":1},column_id="c1")],predicate=op("le",ref(),const(10)))
    g.install_semantic_nodes(plan(rule)); g.build_semantic_graph()
    versions=g.call("find_data",table_id=oid,row_id={"id":1},column_id="c1")
    assert len(versions)==2
    old=g.semantic_nodes()["nodes"][0]["bindings"][0]["data_node_id"]
    routes=g.semantic_affected_routes(versions)
    assert len(routes["guarded_routes"])==1
    guarded=routes["guarded_routes"][0]["route"]
    assert guarded["via_sql_id"]==q and guarded["target_id"]==target and guarded["data_node_id"]==old
    assert len(routes["direct_routes"])==4
    assert identity(guarded) not in {identity(r) for r in routes["direct_routes"]}
    assert {identity(r) for r in g.affected_routes(versions)}=={
        identity(r) for r in routes["direct_routes"]+[guarded]}
    assert g.affected_semantic_nodes([old,old])==g.affected_semantic_nodes([old])


@pytest.mark.parametrize("states",list(itertools.product(["TRUE","FALSE","UNKNOWN",None],repeat=2)))
def test_r05_conjunctive_priority(factory,states):
    g,_,node,_=installed(factory,overlap=2)
    stats=g.build_semantic_graph()["stats"]
    assert stats["coverage_membership_count"]==2 and stats["covered_route_count"]==1
    actual=g.resolve_semantic_gates([node],results(*states))
    wanted="OPEN_FALSE" if "FALSE" in states else "OPEN_UNKNOWN" if "UNKNOWN" in states else "PENDING" if None in states else "BLOCKED"
    assert actual["guarded_routes"][0]["gate_state"]==wanted
    assert actual["input_source"]=="supplied_results" and actual["authoritative_for_commit"] is False
    assert actual["guarded_routes"][0]["required_svn_ids"]==[1,2]
    target=actual["guarded_routes"][0]["route"]["target_id"]
    # The same data also has an uncovered second consumer, always unblocked.
    assert len(actual["direct_routes"])==1
    assert (target in actual["blocked_physical_target_ids"])==(wanted=="BLOCKED")
    assert (target in actual["pending_target_ids"])==(wanted=="PENDING")
    assert (target in actual["unblocked_target_ids"])==(wanted.startswith("OPEN"))


def test_r06_target_aggregation_and_no_historical_fill(factory):
    g,_,node,rules=installed(factory)
    g.build_semantic_graph()
    second=rules[0]["bindings"][0]
    other=g.call("find_data",table_id=second["table_id"],row_id={"id":1},column_id="c2")[0]
    alone=g.resolve_semantic_gates([node],[])
    assert alone["guarded_routes"][0]["gate_state"]=="PENDING"
    mixed=g.resolve_semantic_gates([node,other],results("TRUE"))
    assert mixed["blocked_physical_target_ids"]==mixed["pending_target_ids"]==[]
    assert len(mixed["unblocked_target_ids"])==2
    assert g.resolve_semantic_gates([],[])==dict(direct_routes=[],guarded_routes=[],affected_svn_ids=[],
        input_source="supplied_results",authoritative_for_commit=False,blocked_physical_target_ids=[],pending_target_ids=[],unblocked_target_ids=[])


def test_r07_all_nonphysical_dependencies_and_required_read(factory):
    g,table,oid,q=factory(consumers=1)
    first=flows(g)[0]["dst"]
    g.insert("writer",table,{"id":3,"c1":42},controls=[first])
    own=g.read("own",table,filter={"id":3})
    g.invoke_llm("later",lambda _: {},"own and earlier output",inputs=[own,first],controls=[first])
    g.seal(); g.init_effective_sets(); g.build_core_graph()
    rule=dict(rule_id="S",protected_result=first,bindings=[dict(name="x",source_sql_id=q,table_id=oid,
        row_id={"id":1},column_id="c1")],predicate=op("le",ref(),const(10)))
    g.install_semantic_nodes(plan(rule)); before=state(g)
    node=g.semantic_nodes()["nodes"][0]["bindings"][0]["data_node_id"]
    old=g.affected_routes([node]); logical=g.logical_routes([q,own])
    g.build_semantic_graph(); d=g.semantic_graph()
    assert state(g)==before and g.affected_routes([node])==old and g.logical_routes([q,own])==logical
    inherited=d["inherited_dependencies"]
    assert {e["type"] for e in inherited["execution_edges"]}=={"OUTPUT","CONTROL","READ_OWN_WRITE"}
    assert inherited["writes"] and inherited["logical_reads"] and inherited["required_read"]
    routes=g.semantic_affected_routes([node])
    assert any(r["route_type"]=="REQUIRED_READ" for r in routes["direct_routes"])
    assert not any(r["route_type"]=="MASKED_DATA_FLOW" and r["target_id"]==first for r in routes["direct_routes"])
    assert routes["direct_routes"] and len(routes["guarded_routes"])==1
    own_id=g.call("find_data",table_id=oid,row_id={"id":3},column_id="c1")[0]
    assert all(r["producer_sql_id"] is not None for r in g.semantic_affected_routes([own_id])["direct_routes"])


@pytest.mark.parametrize("ids",[[None],[True],[-1],[1.5],[999999999],"wrong",[1]*100001])
def test_r08_bad_data_inputs(factory,ids):
    g,_,_,_=installed(factory); g.build_semantic_graph()
    for operation in ["get_semantic_affected_routes","get_affected_semantic_nodes","resolve_semantic_gates"]:
        extra=dict(validation_results=[]) if operation=="resolve_semantic_gates" else {}
        with pytest.raises(psycopg.Error): g.call(operation,data_node_ids=ids,**extra)


@pytest.mark.parametrize("provided",[
    [{"svn_id":1,"result":"TRUE"}]*2,[{"svn_id":999,"result":"TRUE"}],
    [{"svn_id":True,"result":"TRUE"}],[{"svn_id":-1,"result":"TRUE"}],
    [{"svn_id":1,"result":"UNCHECKED"}],[{"svn_id":1,"result":True}],
    [{"svn_id":1,"result":"TRUE","epoch":1}],[{"svn_id":1}], [None],
    [{"svn_id":1.5,"result":"TRUE"}], [{"svn_id":1,"result":"TRUE"}]*257])
def test_r08_bad_validation_results(factory,provided):
    g,_,node,_=installed(factory); g.build_semantic_graph(); before=g.semantic_graph()
    with pytest.raises(psycopg.Error): g.resolve_semantic_gates([node],provided)
    assert g.semantic_graph()==before


def test_r08_cross_scope_extra_fields_and_dedup(factory):
    g,_,node,rules=installed(factory); g.build_semantic_graph()
    other,_,foreign,_=installed(factory); other.build_semantic_graph()
    for ids in [[foreign],[rules[0]["bindings"][0]["source_sql_id"]]]:
        with pytest.raises(psycopg.Error): g.semantic_affected_routes(ids)
        with pytest.raises(psycopg.Error): g.affected_semantic_nodes(ids)
    for operation in ["get_semantic_graph","build_semantic_graph","get_semantic_affected_routes","resolve_semantic_gates"]:
        with pytest.raises(psycopg.Error): g.call(operation,data_node_ids=[node],validation_results=[],coverage=[])
    with pytest.raises(psycopg.Error): g.resolve_semantic_gates([],results("TRUE"))
    assert g.semantic_affected_routes([node,node])==g.semantic_affected_routes([node])
    assert g.resolve_semantic_gates([node,node],results("TRUE"))==g.resolve_semantic_gates([node],results("TRUE"))


def test_r06_multiple_guarded_paths_one_target_and_unrelated_result(factory):
    g,_,rule=ready(factory,internal=True)
    other=deepcopy(rule); other["rule_id"]="S2"; other["bindings"][0]["column_id"]="c2"
    g.install_semantic_nodes(dict(version=1,rules=[rule,other])); g.build_semantic_graph()
    nodes=[n["bindings"][0]["data_node_id"] for n in g.semantic_nodes()["nodes"]]
    target=rule["protected_result"]
    partial=g.resolve_semantic_gates(nodes,results("TRUE",None))
    assert target in partial["pending_target_ids"] and target not in partial["blocked_physical_target_ids"]
    all_true=g.resolve_semantic_gates(nodes,results("TRUE","TRUE"))
    assert target in all_true["blocked_physical_target_ids"]
    with pytest.raises(psycopg.Error): g.resolve_semantic_gates(nodes[:1],results("TRUE","TRUE"))


def test_r09_r10_rollback_commit_session_acl_release(factory,db):
    g,_,node,_=installed(factory)
    before=state(g)
    db.execute("BEGIN"); first=g.build_semantic_graph(); db.execute("ROLLBACK")
    with pytest.raises(psycopg.Error,match="build_semantic_graph"): g.semantic_graph()
    db.execute("BEGIN; SAVEPOINT g2"); assert g.build_semantic_graph()==first
    db.execute("ROLLBACK TO SAVEPOINT g2; COMMIT")
    with pytest.raises(psycopg.Error,match="build_semantic_graph"): g.semantic_graph()
    db.execute("BEGIN"); assert g.build_semantic_graph()==first; db.execute("COMMIT")
    assert g.build_semantic_graph()==first and state(g)==before
    for name in ["semantic_graphs","semantic_route_coverage"]:
        with pytest.raises(psycopg.errors.InsufficientPrivilege): db.execute(f"SELECT * FROM branchlab_g0.{name}")
        with pytest.raises(psycopg.errors.InsufficientPrivilege): db.execute(f"DELETE FROM branchlab_g0.{name}")
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db2:
        foreign=PhysicalGraph(db2,g.transaction_id,create=False)
        with pytest.raises(psycopg.Error,match="another session"): foreign.semantic_graph()
    admin_dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not admin_dsn: pytest.skip("admin DSN for cascade inspection")
    g.release()
    with psycopg.connect(admin_dsn) as admin:
        for name in ["semantic_graphs","semantic_route_coverage"]:
            assert admin.execute(f"SELECT count(*) FROM branchlab_g0.{name} WHERE graph=%s",(g.transaction_id,)).fetchone()[0]==0


def test_r09_atomic_fault_injection(factory):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for controlled fault injection")
    g,_,_,_=installed(factory,overlap=2)
    schema="g2_fault_"+uuid4().hex
    with psycopg.connect(dsn,autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        admin.execute(f"CREATE FUNCTION {schema}.fail() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            f"IF NEW.graph='{g.transaction_id}' AND NEW.svn_id=2 THEN RAISE EXCEPTION 'G2 injected failure'; END IF; RETURN NEW; END $$")
        admin.execute(f"CREATE TRIGGER {schema} AFTER INSERT ON branchlab_g0.semantic_route_coverage FOR EACH ROW EXECUTE FUNCTION {schema}.fail()")
        try:
            with pytest.raises(psycopg.Error,match="injected"): g.build_semantic_graph()
            for name in ["semantic_graphs","semantic_route_coverage"]:
                assert admin.execute(f"SELECT count(*) FROM branchlab_g0.{name} WHERE graph=%s",(g.transaction_id,)).fetchone()[0]==0
        finally:
            admin.execute(f"DROP TRIGGER {schema} ON branchlab_g0.semantic_route_coverage; DROP SCHEMA {schema} CASCADE")
    assert g.build_semantic_graph()["stats"]["coverage_membership_count"]==2


@pytest.mark.parametrize("fault",["version","data","target","route","covered","empty","duplicate","marker","type","source","pruned"])
def test_r09_corrupt_definitions_fail_closed(factory,fault):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for scoped metadata corruption")
    g,_,node,_=installed(factory)
    original=g.semantic_nodes()["nodes"][0]; altered=deepcopy(original); altered.pop("svn_id")
    if fault=="version": altered["bindings"][0]["historical_version_ref"]="wrong"
    elif fault=="data": altered["bindings"][0]["data_node_id"]=999999999
    elif fault=="target": altered["protected_result_id"]=999999999
    elif fault=="route":
        altered["bindings"][0]["route_ref"]["edge_id"]=flows(g)[1]["id"]
        altered["covered_routes"][0]["edge_id"]=flows(g)[1]["id"]
    elif fault=="covered": altered["covered_routes"][0]["target_id"]=999999999
    elif fault=="empty": altered["covered_routes"]=[]
    elif fault=="duplicate": altered["covered_routes"]*=2
    elif fault=="marker": altered["original_result"]="FALSE"
    elif fault=="type": altered["bindings"][0]["type_oid"]=20
    elif fault=="source": altered["bindings"][0]["source_sql_id"]=999999999
    with psycopg.connect(dsn,autocommit=True) as admin:
        saved=admin.execute("SELECT definition FROM branchlab_g0.semantic_nodes WHERE graph=%s AND svn_id=1",(g.transaction_id,)).fetchone()[0]
        edge=flows(g)[0]["id"]
        mask=admin.execute("SELECT mask FROM branchlab_g0.edge_effective_sets WHERE graph=%s AND edge_id=%s",(g.transaction_id,edge)).fetchone()[0]
        try:
            if fault=="pruned":
                admin.execute("UPDATE branchlab_g0.edge_effective_sets SET mask=decode(repeat('00',octet_length(mask)),'hex') WHERE graph=%s AND edge_id=%s",(g.transaction_id,edge))
            else: admin.execute("UPDATE branchlab_g0.semantic_nodes SET definition=%s WHERE graph=%s AND svn_id=1",(Jsonb(altered),g.transaction_id))
            with pytest.raises(psycopg.Error): g.build_semantic_graph()
            assert admin.execute("SELECT count(*) FROM branchlab_g0.semantic_graphs WHERE graph=%s",(g.transaction_id,)).fetchone()[0]==0
            assert admin.execute("SELECT count(*) FROM branchlab_g0.semantic_route_coverage WHERE graph=%s",(g.transaction_id,)).fetchone()[0]==0
        finally:
            admin.execute("UPDATE branchlab_g0.semantic_nodes SET definition=%s WHERE graph=%s AND svn_id=1",(Jsonb(saved),g.transaction_id))
            admin.execute("UPDATE branchlab_g0.edge_effective_sets SET mask=%s WHERE graph=%s AND edge_id=%s",(mask,g.transaction_id,edge))
    assert g.build_semantic_graph()["stats"]["covered_route_count"]==1


def test_r11_seeded_partition_reverse_and_gates(factory):
    rng=random.Random(20261210)
    for _ in range(8):
        g,_,oid,q=factory(rows=3,columns=4,consumers=3)
        g.seal(); g.init_effective_sets()
        for e in flows(g):
            data=g.effective_set(e["id"])["data_nodes"]
            g.remove_from_edge(e["id"],selector=dict(kind="nodes",data_node_ids=rng.sample(data,3)))
        g.build_core_graph([q] if rng.choice([True,False]) else [])
        rules=[]; expected={}
        for i in range(8):
            e=rng.choice(flows(g)); nodes=g.effective_set(e["id"])["data_nodes"]
            chosen=rng.sample(nodes,rng.randint(1,3)); bindings=[]; exprs=[]
            for j,node in enumerate(chosen):
                record=g.record(node); name=f"b{j}"
                bindings.append(dict(name=name,source_sql_id=q,table_id=oid,row_id=record["row_id"],column_id=record["column_id"]))
                exprs.append(op("le",ref(name),const(10)))
                route=next(r for r in g.affected_routes([node]) if r["edge_id"]==e["id"])
                expected.setdefault(identity(route),set()).add(i+1)
            ast=exprs[0]
            for expr in exprs[1:]: ast=op("and",ast,expr)
            rules.append(dict(rule_id=f"R{i}",protected_result=e["dst"],bindings=bindings,predicate=ast))
        g.install_semantic_nodes(dict(version=1,rules=rules)); before=state(g)
        status=g.build_semantic_graph()
        all_ids=[n["id"] for n in g.snapshot()["nodes"] if n["kind"]=="Data"]
        ids=rng.sample(all_ids,6)
        g1=g.affected_routes(ids); actual=g.semantic_affected_routes(ids)
        direct={identity(r) for r in actual["direct_routes"]}
        guarded={identity(r["route"]):set(r["required_svn_ids"]) for r in actual["guarded_routes"]}
        assert not direct & guarded.keys()
        assert direct | guarded.keys()=={identity(r) for r in g1}
        assert direct=={identity(r) for r in g1 if identity(r) not in expected}
        assert guarded=={identity(r):expected[identity(r)] for r in g1 if identity(r) in expected}
        affected=set().union(*guarded.values()) if guarded else set()
        assert actual["affected_svn_ids"]==sorted(affected)
        assert [n["svn_id"] for n in g.affected_semantic_nodes(ids)]==sorted(affected)
        states={i:rng.choice(["TRUE","FALSE","UNKNOWN",None]) for i in affected}
        gated=g.resolve_semantic_gates(ids,[dict(svn_id=i,result=s) for i,s in states.items() if s])
        for route in gated["guarded_routes"]:
            ss=[states[i] for i in route["required_svn_ids"]]
            wanted="OPEN_FALSE" if "FALSE" in ss else "OPEN_UNKNOWN" if "UNKNOWN" in ss else "PENDING" if None in ss else "BLOCKED"
            assert route["gate_state"]==wanted
        assert status["stats"]["covered_route_count"]==len(expected)
        assert status["stats"]["coverage_membership_count"]==sum(map(len,expected.values()))
        assert state(g)==before


def test_r12_upgrade_13_keeps_installed_svn_and_g1(db):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for isolated upgrade DB")
    name="g2_upgrade_"+uuid4().hex
    login=db.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(dsn,autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(sql.Identifier(name)))
        try:
            control.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(sql.Identifier(name),sql.Identifier(login)))
            with psycopg.connect(make_conninfo(dsn,dbname=name),autocommit=True) as admin, \
                 psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"],dbname=name),autocommit=True) as normal:
                admin.execute("CREATE EXTENSION branchlab_g0 VERSION '1.3'")
                normal.execute("CREATE SCHEMA demo; CREATE TABLE demo.t(id int PRIMARY KEY,c1 int); INSERT INTO demo.t VALUES(1,1)")
                g=PhysicalGraph(normal,uuid4().hex); oid=g.register("demo.t")["registered"]
                q=g.read("q","demo.t"); target=g.invoke_llm("l",lambda _: {},"task",inputs=[q])
                g.seal(); g.init_effective_sets(); g.build_core_graph([q])
                rule=dict(rule_id="S",protected_result=target,bindings=[dict(name="x",source_sql_id=q,table_id=oid,
                    row_id={"id":1},column_id="c1")],predicate=op("le",ref(),const(10)))
                g.install_semantic_nodes(plan(rule)); before=(state(g),g.semantic_nodes())
                with pytest.raises(psycopg.Error,match="upgrade"): g.build_semantic_graph()
                admin.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.4'")
                assert (state(g),g.semantic_nodes())==before
                with pytest.raises(psycopg.Error,match="build_semantic_graph"): g.semantic_graph()
                assert g.build_semantic_graph()["stats"]["covered_route_count"]==1
                assert (state(g),g.semantic_nodes())==before
                g.release()
        finally:
            control.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
