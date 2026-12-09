"""G01--G12: genuine G0/masks, PostgreSQL/C finalization and first-hop routes."""
from copy import deepcopy
import os
import random
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
import pytest

from branchlab.physical_graph import PhysicalGraph
from test_effective_data_sets import db, factory


def flows(g):
    return [e for e in g.snapshot()["edges"] if e["type"]=="DATA_FLOW"]


def ready(factory, **kwargs):
    g, table, oid, q = factory(**kwargs)
    g.seal(); g.init_effective_sets()
    return g, table, oid, q


def active(g):
    return {e["id"]:g.effective_set(e["id"]) for e in flows(g)}


def test_g01_requirements_no_consumers_and_unbuilt_queries(factory):
    g, _, _, q = factory()
    with pytest.raises(psycopg.Error,match="sealed"): g.build_core_graph([q])
    g.seal()
    with pytest.raises(psycopg.Error,match="init_effective_sets"): g.build_core_graph([q])
    with pytest.raises(psycopg.Error,match="build_core_graph"): g.core_graph()
    with pytest.raises(psycopg.Error): g.effective_read_set()
    other, _, _, oq = factory(consumers=0)
    other.seal()
    with pytest.raises(psycopg.Error,match="internal SQL"): other.build_core_graph([oq])
    s = other.build_core_graph()
    ers = other.effective_read_set()
    assert s["stats"]["ers_physical_node_count"] == 10
    assert s["stats"]["required_read_edge_count"] == 10
    assert s["stats"]["data_flow_edge_count"] == 0
    assert {r["target_id"] for r in other.affected_routes(ers["physical_data_nodes"])} == {oq}


def test_empty_graph_is_frozen_without_creating_a_universe(db):
    g=PhysicalGraph(db,uuid4().hex)
    try:
        g.seal()
        s=g.build_core_graph()
        assert s["stats"]["ers_physical_node_count"]==0
        assert g.effective_read_set()["logical_reads"]==[]
        assert g.core_graph()["nodes"]==dict(sql_llm_ids=[],data_ids=[])
        assert g.affected_routes([])==g.logical_routes([])==[]
        with pytest.raises(psycopg.Error,match="frozen"): g.init_effective_sets()
        with pytest.raises(psycopg.Error,match="frozen"): g.apply_pruning_plan(dict(version=1,rules=[]))
    finally:
        g.release()


def test_g02_g03_real_server_ers_and_no_original_read_bypass(db):
    from examples.core_graph import run
    r = run(db)
    s = r["status"]["stats"]
    assert (s["original_read_edge_count"],s["original_distinct_read_node_count"],s["ers_physical_node_count"],s["distinct_write_node_count"]) == (14,14,7,3)
    assert s["effective_data_flow_data_reference_count"] == 7
    assert s["data_flow_edge_count"] == 3 and s["logical_dependency_count"] == 4
    assert r["g0_unchanged"] and r["masks_unchanged_by_build"]
    for label in ["A.price","A.memory"]:
        assert [x["target_id"] for x in r["routes"][label]] == [r["events"]["L1"]]
    assert [x["target_id"] for x in r["routes"]["A.weight"]] == [r["events"]["L2"]]
    assert r["routes"]["A.brand"] == r["routes"]["B.price"] == []
    assert [x["target_id"] for x in r["routes"]["X.max_weight"]] == [r["events"]["L2"]]
    assert all(x["route_type"]=="MASKED_DATA_FLOW" for routes in r["routes"].values() for x in routes)
    wanted = ["A.price","A.memory","A.weight","X.id","X.max_weight","Y.id","Y.max_weight"]
    assert r["ers"]["physical_data_nodes"] == sorted(r["data_labels"][n] for n in wanted)
    assert len(r["g1"]["nodes"]["data_ids"]) == 10  # ERS + independent writes.
    assert r["data_labels"]["A.brand"] not in r["g1"]["nodes"]["data_ids"]
    assert {e["type"] for e in r["g1"]["execution_edges"]} == {"OUTPUT","CONTROL"}


def test_g04_multiple_universes_dedup_and_real_versions(factory,db):
    g, table, _, q = factory(columns=2)
    q2 = g.read("q2",table)
    l2 = g.invoke_llm("second",lambda _: {},"same version",inputs=[q2])
    db.execute(f"UPDATE {table} SET c1=100 WHERE id=1")
    q3 = g.read("q3",table)
    l3 = g.invoke_llm("third",lambda _: {},"new version",inputs=[q3])
    g.seal(); g.init_effective_sets()
    e1,e2 = [e for e in flows(g) if e["src"]==q]
    oid = g.record(g.shared_data_set(q)["data_nodes"][0])["table_id"]
    g.remove_from_edge(e1["id"],selector=dict(kind="columns",table_id=oid,column_ids=["c1"]))
    old = g.call("find_data",table_id=oid,row_id={"id":1},column_id="c1")
    assert len(old)==2 and g.record(old[0])["version_ref"]!=g.record(old[1])["version_ref"]
    s = g.build_core_graph([q,q2,q3])["stats"]
    assert s["original_read_edge_count"]==12 and s["original_distinct_read_node_count"]==6
    assert s["ers_physical_node_count"]==6 and s["effective_data_flow_data_reference_count"]==14
    assert g.effective_read_set()["physical_data_nodes"] == sorted({n for e in active(g).values() for n in e["data_nodes"]})
    assert {x["target_id"] for x in g.affected_routes([old[0]])} == {e2["dst"],l2}
    assert {x["target_id"] for x in g.affected_routes([old[1]])} == {l3}


def test_g05_default_and_uncovered_use_preserve_required_reads(factory,db):
    from examples.core_graph import run
    default = run(db,declare_internal=False)
    assert default["status"]["stats"]["ers_physical_node_count"]==14
    assert default["routes"]["A.brand"][0]["route_type"]=="REQUIRED_READ"
    assert default["routes"]["A.brand"][0]["target_id"]==default["events"]["Q1"]
    g, table, _, q = factory(columns=3)
    uncovered = g.read("uncovered",table)
    g.seal(); g.init_effective_sets()
    for e in flows(g): g.remove_from_edge(e["id"],selector=dict(kind="all"))
    g.build_core_graph([q])
    ids = g.effective_read_set()["physical_data_nodes"]
    assert len(ids)==6
    routes = g.affected_routes(ids)
    assert len(routes)==6 and {x["target_id"] for x in routes}=={uncovered}
    assert all(x["route_type"]=="REQUIRED_READ" for x in routes)


@pytest.mark.parametrize("bad",["unknown","llm","cross_graph","write","no_consumer","extra_outgoing"])
def test_g05_invalid_declarations_do_not_finalize(factory,db,bad):
    g, table, _, q = factory()
    other, _, _, foreign = factory()
    q2 = g.read("no_consumer",table)
    writer = g.insert("writer",table,{"id":3,"c1":1})
    g.invoke_llm("writer_result",lambda _: {},"write output",inputs=[writer])
    g.seal(); g.init_effective_sets()
    candidate = dict(unknown=999999999,llm=flows(g)[0]["dst"],cross_graph=foreign,write=writer,no_consumer=q2,extra_outgoing=q)[bad]
    admin_dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    injected = None
    if bad=="extra_outgoing":
        if not admin_dsn: pytest.skip("admin DSN required for unsupported-path fault injection")
        with psycopg.connect(admin_dsn,autocommit=True) as admin:
            injected = admin.execute("INSERT INTO branchlab_g0.edges(graph,src,dst,type) VALUES(%s,%s,%s,'READ_OWN_WRITE') RETURNING id",
                                     (g.transaction_id,q,q2)).fetchone()[0]
    try:
        with pytest.raises(psycopg.Error): g.build_core_graph([candidate])
        with pytest.raises(psycopg.Error,match="build_core_graph"): g.core_graph()
        g.remove_from_edge(flows(g)[0]["id"],selector=dict(kind="empty"))
    finally:
        if injected:
            with psycopg.connect(admin_dsn,autocommit=True) as admin:
                admin.execute("DELETE FROM branchlab_g0.edges WHERE id=%s",(injected,))


def test_g06_empty_physical_set_preserves_independent_logical_routes(factory):
    g, table, _, q = factory(rows=0)
    q2 = g.read("other_empty_range",table,filter={"id":123})
    g.invoke_llm("range_consumer",lambda _: {},"empty",inputs=[q2])
    g.seal(); g.init_effective_sets()
    g.build_core_graph([q,q2])
    ers = g.effective_read_set()
    assert ers["physical_data_nodes"] == [] and ers["stats"]["logical_dependency_count"]==2
    logical = g.logical_routes([q2,q,q])
    assert [r["sql_node_id"] for r in logical] == sorted([q,q2])
    assert len(logical[0]["routes"])==3  # SQL + two consumers even with empty masks.
    assert logical[0]["dependencies"] != logical[1]["dependencies"]
    assert g.logical_routes([]) == g.affected_routes([]) == []
    other, _, _, oq = ready(factory)
    for e in flows(other): other.remove_from_edge(e["id"],selector=dict(kind="all"))
    other.build_core_graph([oq])
    assert other.effective_read_set()["physical_data_nodes"] == []
    assert len(other.logical_routes([oq])[0]["routes"]) == 3


def test_g07_write_set_is_not_an_unconditional_external_root(factory):
    g, table, _, q = factory(rows=0,consumers=0)
    writer = g.insert("writer",table,{"id":1,"c1":2})
    g.seal()
    g.build_core_graph()
    ers = g.effective_read_set()
    assert ers["physical_data_nodes"] == [] and len(ers["write_nodes"])==5
    assert g.affected_routes(ers["write_nodes"]) == []
    assert len(g.logical_routes([writer])[0]["dependencies"])==2


def test_g05_nonempty_writer_preread_is_required_even_when_all_flow_bits_are_removed(factory):
    g,table,_,q=factory()
    writer=g.insert("writer",table,{"id":3,"c1":1})
    g.seal(); g.init_effective_sets()
    for e in flows(g): g.remove_from_edge(e["id"],selector=dict(kind="all"))
    s=g.build_core_graph([q])["stats"]
    ers=g.effective_read_set()
    assert s["effective_data_flow_data_reference_count"]==0
    assert s["required_read_edge_count"]==s["ers_physical_node_count"]==10
    routes=g.affected_routes(ers["physical_data_nodes"])
    assert len(routes)==10 and {r["target_id"] for r in routes}=={writer}
    assert all(r["route_type"]=="REQUIRED_READ" for r in routes)
    assert g.affected_routes(ers["write_nodes"])==[]


def test_g07_self_producer_and_execution_relations_survive(factory):
    g, table, oid, _ = factory(rows=0,consumers=0)
    writer = g.insert("writer",table,{"id":1,"c1":2})
    own = g.read("own",table)
    target = g.invoke_llm("own_consumer",lambda _: {},"own",inputs=[own])
    g.seal(); g.init_effective_sets()
    e = flows(g)[0]
    g.remove_from_edge(e["id"],selector=dict(kind="columns",table_id=oid,column_ids=["id","c2","c3","c4"]))
    before = g.snapshot()
    g.build_core_graph([own])
    ers = g.effective_read_set()
    assert len(ers["physical_data_nodes"])==1 and len(ers["write_nodes"])==5
    assert ers["stats"]["self_produced_read_node_count"]==1
    assert ers["self_produced_reads"][0]["producer_sql_id"]==writer
    route = g.affected_routes(ers["physical_data_nodes"])[0]
    assert route["producer_sql_id"]==writer and route["target_id"]==target
    assert any(e["type"]=="READ_OWN_WRITE" and e["src"]==writer and e["dst"]==own for e in g.core_graph()["execution_edges"])
    assert g.snapshot()==before


def test_g08_finalization_guard_noop_and_pure_queries(factory):
    g, _, oid, q = ready(factory)
    edge = flows(g)[0]["id"]
    s = g.build_core_graph([q])
    assert g.build_core_graph([q,q]) == s
    with pytest.raises(psycopg.Error,match="different"): g.build_core_graph([])
    before = g.effective_read_set()
    for op,payload in [("remove_from_edge",dict(edge=edge,selector=dict(kind="empty"))),
                       ("remove_from_edge",dict(edge=999999,selector=dict(kind="all"))),
                       ("apply_pruning_plan",dict(plan=dict(version=1,rules=[]))),
                       ("init_effective_sets",{})]:
        with pytest.raises(psycopg.Error,match="frozen"): g.call(op,**payload)
    p = dict(version=1,rules=[dict(source_sql_id=q,target_llm_id=flows(g)[0]["dst"],table_id=oid,remove_columns=["c1"])])
    assert g.compile_pruning_plan(p)["summary"]["planned_removal_count"]==2
    u = g.effective_set(edge)["universe_id"]
    a = g.select(u,dict(kind="all"))
    assert g.mask_op("difference",a,a)==g.select(u,dict(kind="empty"))
    assert g.effective_read_set()==before


def test_g09_build_root_and_savepoint_abort_and_commit(factory,db):
    g, _, _, q = ready(factory)
    with pytest.raises(RuntimeError):
        with db.transaction():
            g.build_core_graph([q])
            raise RuntimeError("rollback")
    with pytest.raises(psycopg.Error): g.effective_read_set()
    g.init_effective_sets()  # Freeze did not survive the rollback.
    with db.transaction():
        with pytest.raises(RuntimeError):
            with db.transaction():
                g.build_core_graph([q])
                raise RuntimeError("savepoint")
        g.init_effective_sets()
    with db.transaction(): s=g.build_core_graph([q])
    assert g.build_core_graph([q])==s
    with pytest.raises(psycopg.Error,match="frozen"): g.init_effective_sets()


def test_g09_runtime_publication_failure_rolls_back_marker_and_ers(factory):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN required for a scoped publication fault trigger")
    g, _, _, q=ready(factory)
    before=active(g)
    name="core_fault_"+uuid4().hex
    with psycopg.connect(dsn,autocommit=True) as admin:
        try:
            admin.execute(sql.SQL("CREATE FUNCTION branchlab_g0.{}() RETURNS trigger LANGUAGE plpgsql AS {}").format(
                sql.Identifier(name),sql.Literal("BEGIN RAISE EXCEPTION 'core publication fault'; END;")))
            admin.execute(sql.SQL("CREATE TRIGGER {} AFTER INSERT ON branchlab_g0.core_graphs FOR EACH ROW WHEN (NEW.graph={}) "
                                  "EXECUTE FUNCTION branchlab_g0.{}()").format(sql.Identifier(name),sql.Literal(g.transaction_id),sql.Identifier(name)))
            with pytest.raises(psycopg.Error,match="publication fault"): g.build_core_graph([q])
            assert admin.execute("SELECT count(*) FROM branchlab_g0.core_graphs WHERE graph=%s",(g.transaction_id,)).fetchone()[0]==0
            assert active(g)==before
        finally:
            admin.execute(sql.SQL("DROP TRIGGER IF EXISTS {} ON branchlab_g0.core_graphs").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP FUNCTION IF EXISTS branchlab_g0.{}()").format(sql.Identifier(name)))
    g.init_effective_sets()  # Failed publication did not freeze the graph.
    assert g.build_core_graph([q])["frozen"]


@pytest.mark.parametrize("fault",["read_record","position","mask","source_edge"])
def test_g09_metadata_failure_has_no_half_published_graph(factory,fault):
    dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN required for metadata fault injection")
    g, _, _, q = ready(factory)
    e = flows(g)[0]
    before = active(g)
    with psycopg.connect(dsn,autocommit=True) as admin:
        if fault=="read_record":
            saved = g.record(q)
            admin.execute("UPDATE branchlab_g0.nodes SET body=jsonb_set(body,'{read_dependencies,data_nodes}','[]') WHERE id=%s",(q,))
        elif fault=="position":
            uid = before[e["id"]]["universe_id"]
            saved = admin.execute("SELECT column_id FROM branchlab_g0.set_positions WHERE universe_id=%s AND position=0",(uid,)).fetchone()[0]
            admin.execute("UPDATE branchlab_g0.set_positions SET column_id='bogus' WHERE universe_id=%s AND position=0",(uid,))
        elif fault=="mask":
            saved = before[e["id"]]["hex"]
            admin.execute("UPDATE branchlab_g0.edge_effective_sets SET mask=decode('ff','hex') WHERE edge_id=%s",(e["id"],))
        else:
            saved = e["data_set"]
            admin.execute("UPDATE branchlab_g0.edges SET data_set=jsonb_set(data_set,'{data_nodes}','[]') WHERE id=%s",(e["id"],))
        try:
            with pytest.raises(psycopg.Error): g.build_core_graph([q])
            assert admin.execute("SELECT count(*) FROM branchlab_g0.core_graphs WHERE graph=%s",(g.transaction_id,)).fetchone()[0]==0
        finally:
            if fault=="read_record": admin.execute("UPDATE branchlab_g0.nodes SET body=%s WHERE id=%s",(Jsonb(saved),q))
            elif fault=="position": admin.execute("UPDATE branchlab_g0.set_positions SET column_id=%s WHERE universe_id=%s AND position=0",(saved,uid))
            elif fault=="mask": admin.execute("UPDATE branchlab_g0.edge_effective_sets SET mask=decode(%s,'hex') WHERE edge_id=%s",(saved,e["id"]))
            else: admin.execute("UPDATE branchlab_g0.edges SET data_set=%s WHERE id=%s",(Jsonb(saved),e["id"]))
    assert active(g)==before
    assert g.build_core_graph([q])["frozen"]


@pytest.mark.parametrize("ids",[[None],[True],[-1],[1.5],[999999999],"not an array"])
def test_g10_invalid_ids(factory,ids):
    g, _, _, q = ready(factory)
    g.build_core_graph([q])
    with pytest.raises(psycopg.Error): g.call("get_affected_routes",data_node_ids=ids)
    with pytest.raises(psycopg.Error): g.call("get_logical_routes",sql_node_ids=ids)


def test_g10_cross_scope_duplicates_and_release(factory,db):
    g, _, _, q = ready(factory)
    g.build_core_graph([q])
    ids = g.effective_read_set()["physical_data_nodes"]
    assert g.affected_routes(ids+ids)==g.affected_routes(ids)
    assert g.logical_routes([q,q])==g.logical_routes([q])
    with pytest.raises(psycopg.Error): g.affected_routes([q])
    with pytest.raises(psycopg.Error): g.logical_routes(ids[:1])
    other, _, _, oq = ready(factory)
    foreign = other.shared_data_set(oq)["data_nodes"][0]
    with pytest.raises(psycopg.Error): g.affected_routes([foreign])
    with pytest.raises(psycopg.Error): g.call("get_affected_routes",data_node_ids=ids,new_version="x")
    with pytest.raises(psycopg.Error,match="100000"):
        g.logical_routes([q]*100001)
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db2:
        clone = PhysicalGraph(db2,g.transaction_id,create=False)
        with pytest.raises(psycopg.Error,match="another session"): clone.core_graph()
    with pytest.raises(psycopg.errors.InsufficientPrivilege): db.execute("DELETE FROM branchlab_g0.core_graphs")
    g.release()
    dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if dsn:
        with psycopg.connect(dsn) as admin:
            assert admin.execute("SELECT count(*) FROM branchlab_g0.core_graphs WHERE graph=%s",(g.transaction_id,)).fetchone()[0]==0


def test_g11_seeded_ers_and_routes_reference(factory):
    rng = random.Random(20261209)
    for case in range(8):
        g, table, _, q = factory(rows=3,columns=3,consumers=3)
        q2 = g.read("other_read",table)
        g.invoke_llm("other_consumer",lambda _: {},"other",inputs=[q2])
        g.seal(); g.init_effective_sets()
        for e in flows(g):
            nodes = g.effective_set(e["id"])["data_nodes"]
            remove = rng.sample(nodes,rng.randrange(len(nodes)+1))
            g.remove_from_edge(e["id"],selector=dict(kind="nodes",data_node_ids=remove))
        declared = [q,q2] if case%2 else [q]
        snapshot = g.snapshot()
        masks = active(g)
        required = [e for e in snapshot["edges"] if e["type"]=="READ" and e["dst"] not in declared]
        expected = {n for m in masks.values() for n in m["data_nodes"]}|{e["src"] for e in required}
        g.build_core_graph(declared)
        assert g.effective_read_set()["physical_data_nodes"]==sorted(expected)
        data = sorted(n["id"] for n in snapshot["nodes"] if n["kind"]=="Data")
        wanted = {(e["src"],e["dst"],e["dst"],e["id"],"REQUIRED_READ") for e in required}
        wanted |= {(n,e["src"],e["dst"],e["id"],"MASKED_DATA_FLOW") for e in flows(g) for n in masks[e["id"]]["data_nodes"]}
        got = {(r["data_node_id"],r["via_sql_id"],r["target_id"],r["edge_id"],r["route_type"]) for r in g.affected_routes(data)}
        assert got==wanted


def test_g12_upgrade_11_keeps_history_and_masks_unfrozen(db):
    admin_dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not admin_dsn: pytest.skip("admin DSN required for isolated upgrade DB")
    name = "core_upgrade_"+uuid4().hex
    login = db.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_dsn,autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(sql.Identifier(name)))
        try:
            control.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(sql.Identifier(name),sql.Identifier(login)))
            with psycopg.connect(make_conninfo(admin_dsn,dbname=name),autocommit=True) as admin, \
                 psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"],dbname=name),autocommit=True) as normal:
                admin.execute("CREATE EXTENSION branchlab_g0 VERSION '1.1'")
                normal.execute("CREATE SCHEMA demo; CREATE TABLE demo.t(id int PRIMARY KEY); INSERT INTO demo.t VALUES(1),(2)")
                g = PhysicalGraph(normal,uuid4().hex)
                g.register("demo.t"); q=g.read("q","demo.t")
                g.invoke_llm("l",lambda _: {},"task",inputs=[q]); g.seal(); g.init_effective_sets()
                e=flows(g)[0]["id"]
                g.remove_from_edge(e,selector=dict(kind="positions",positions=[0]))
                original=g.snapshot(); before=g.effective_set(e)
                admin.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.2'")
                assert g.snapshot()==original and g.effective_set(e)==before
                g.remove_from_edge(e,selector=dict(kind="empty"))  # Upgrade did not freeze.
                assert g.build_core_graph([q])["stats"]["ers_physical_node_count"]==1
                with pytest.raises(psycopg.Error,match="frozen"): g.init_effective_sets()
                g.release()
        finally:
            control.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
