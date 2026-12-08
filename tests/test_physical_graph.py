"""Real server integration, T01--T11. No simulated SQL access records."""
import os
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest

from branchlab.physical_graph import PhysicalGraph


@pytest.fixture
def db():
    dsn = os.environ.get("BRANCHLAB_G0_DSN")
    if not dsn:
        pytest.skip("BRANCHLAB_G0_DSN required for native PostgreSQL integration")
    with psycopg.connect(dsn, autocommit=True) as connection:
        assert connection.info.server_version // 10000 == 16
        assert connection.execute("SELECT extversion FROM pg_extension WHERE extname='branchlab_g0'").fetchone()
        yield connection


@pytest.fixture
def world(db):
    schema = "g0_test_" + uuid4().hex
    db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    relation = schema + ".items"
    db.execute(f"CREATE TABLE {relation}(id int PRIMARY KEY, price numeric, brand text)")
    db.execute(f"INSERT INTO {relation} VALUES (1,8000,'A'),(2,7000,'B')")
    graph = PhysicalGraph(db, uuid4().hex)
    oid = graph.register(relation)["registered"]
    yield graph, relation, oid
    graph.release()
    db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def links(snapshot, kind):
    return [e for e in snapshot["edges"] if e["type"] == kind]


def test_visible_rows_versions_and_range(world):
    g, table, oid = world
    q = g.read("q", table, predicates=[{"column": "price", "op": "lt", "value": 7500}])
    assert g.record(q)["result_ref"] == [{"id": 2, "price": 7000, "brand": "B"}]
    snap = g.snapshot()
    data = [n for n in snap["nodes"] if n["kind"] == "Data"]
    assert len(data) == len(links(snap, "READ")) == 6
    assert all(n["record"]["table_id"] == oid for n in data)
    assert all(n["record"]["version_granularity"] == "row" for n in data)
    assert len({n["record"]["version_ref"] for n in data}) == 2
    assert g.record(q)["logical_dependencies"][0]["predicates"][0]["op"] == "lt"


def test_history_flow_and_independent_views(world):
    g, table, _ = world
    q = g.read("q", table)
    l1 = g.invoke_llm("l1", lambda ctx: {"id": ctx["inputs"][0]["value"][0]["id"]}, "task", inputs=[q])
    l2 = g.invoke_llm("l2", lambda ctx: {"ok": len(ctx["inputs"])}, "history", inputs=[q, l1], controls=[l1])
    snap = g.snapshot()
    flow = links(snap, "DATA_FLOW")
    g.seal()
    assert {(e["src"], e["dst"]) for e in flow} == {(q, l1), (q, l2)}
    assert flow[0]["data_set"] == flow[1]["data_set"]
    view = g.call("create_independent_data_set_view", edge=flow[0]["id"])
    view["data_nodes"].clear()
    assert len(g.call("get_edge_data_set", edge=flow[0]["id"])["data_nodes"]) == 6
    assert len(g.call("get_edge_data_set", edge=flow[1]["id"])["data_nodes"]) == 6
    assert {(e["src"], e["dst"]) for e in links(snap, "OUTPUT")} == {(l1, l2)}
    assert {(e["src"], e["dst"]) for e in links(snap, "CONTROL")} == {(l1, l2)}


def test_deduplication_and_version_changes(world, db):
    g, table, oid = world
    q1 = g.read("q1", table)
    before = g.snapshot()
    assert g.read("q1", table) == q1
    assert g.snapshot() == before
    q2 = g.read("q2", table)
    assert q2 != q1
    assert len([n for n in g.snapshot()["nodes"] if n["kind"] == "Data"]) == 6
    db.execute(f"UPDATE {table} SET price=6000 WHERE id=1")
    g.read("q3", table)
    ids = g.call("find_data", table_id=oid, row_id={"id": 1}, column_id="price")
    assert len(ids) == 2
    assert len({g.record(n)["version_ref"] for n in ids}) == 2
    with pytest.raises(psycopg.Error, match="event ID reused"):
        g.read("q1", table, filter={"id": 1})


def test_staged_write_binding_own_read_and_rollback(world, db):
    g, table, _ = world
    l = g.invoke_llm("l", lambda _: {"price": 5000}, "fill")
    q = g.insert("insert", table, {"id": 3, "brand": "C"},
                 bindings=[{"column": "price", "node": l, "key": "price"}], controls=[l])
    assert g.record(q)["result_ref"] == [{"id": 3, "price": 5000, "brand": "C"}]
    read = g.read("own", table, filter={"id": 3})
    snap = g.snapshot()
    assert len(links(snap, "WRITE")) == 3
    assert any(e["src"] == q and e["dst"] == read for e in links(snap, "READ_OWN_WRITE"))
    assert any(e["src"] == l and e["dst"] == q for e in links(snap, "OUTPUT"))
    before = g.snapshot()
    with pytest.raises(psycopg.Error):
        with db.transaction():
            g.insert("rollback", table, {"id": 4, "price": 1, "brand": "D"})
            raise psycopg.ProgrammingError("abort")
    assert g.snapshot() == before
    assert db.execute(f"SELECT count(*) FROM {table} WHERE id=4").fetchone()[0] == 0


def test_seal_commit_isolation_and_adjacency(world, db):
    g, table, _ = world
    q = g.read("q", table)
    other = PhysicalGraph(db, uuid4().hex)
    other.register(table)
    l = other.invoke_llm("other_l", lambda _: {"x": 1}, "other")
    before = g.snapshot()
    with pytest.raises(psycopg.Error, match="same graph"):
        g.call("add_edge", src=l, dst=q, type="CONTROL")
    with pytest.raises(psycopg.Error, match="same graph"):
        g.call("add_edge", src=987654321, dst=q, type="READ")
    assert g.snapshot() == before
    for e in before["edges"]:
        assert any(x["id"] == e["id"] for x in g.call("outgoing", node=e["src"]))
        assert any(x["id"] == e["id"] for x in g.call("incoming", node=e["dst"]))
    g.seal()
    with db.transaction():
        assert g.record(q)["result_ref"]
    with pytest.raises(psycopg.Error, match="sealed"):
        g.read("blocked", table)
    other.release()
    assert g.snapshot()["sealed"]


def test_empty_result_keeps_logical_dependencies(world, db):
    g, table, _ = world
    q = g.read("empty", table, filter={"id": 999})
    assert g.record(q)["result_ref"] == []
    assert len(g.record(q)["read_dependencies"]["data_nodes"]) == 6
    assert g.record(q)["read_dependencies"]["logical_reads"] == [q]
    db.execute(f"DELETE FROM {table}")
    q2 = g.read("empty_table", table)
    l = g.invoke_llm("empty_llm", lambda _: {}, "task", inputs=[q2])
    e = next(e for e in links(g.snapshot(), "DATA_FLOW") if e["dst"] == l)
    assert e["data_set"] == {"data_nodes": [], "logical_reads": [q2]}
    assert g.record(q2)["logical_dependencies"][0]["empty_results_retained"]


def test_reject_unsupported_and_schema_changes(world, db):
    g, table, _ = world
    before = g.snapshot()
    for operation, args in [
        ("read", {"event": "bad", "relation": table, "filter": {"typo": 1}}),
        ("read", {"event": "bad", "relation": table, "predicates": [{"column": "brand", "op": "lt", "value": 1}]}),
        ("insert", {"event": "bad", "relation": table}),
        ("read", {"event": "bad", "relation": table, "predicates": None}),
        ("insert", {"event": "bad", "relation": table, "values": []}),
        ("llm", {"event": "bad", "context": "x", "output": {}, "inputs": [999999]}),
    ]:
        with pytest.raises(psycopg.Error):
            g.call(operation, **args)
        assert g.snapshot() == before
    db.execute(f"ALTER TABLE {table} ADD COLUMN extra text")
    with pytest.raises(psycopg.Error, match="schema changed"):
        g.read("changed", table)


def test_unregistered_views_rls_and_defaults(world, db):
    g, table, _ = world
    schema = table.rsplit(".", 1)[0]
    db.execute(f"CREATE VIEW {schema}.v AS SELECT * FROM {table}")
    with pytest.raises(psycopg.Error, match="unsupported relation"):
        g.register(schema + ".v")
    db.execute(f"CREATE TABLE {schema}.fresh(id int PRIMARY KEY, v int DEFAULT 1)")
    with pytest.raises(psycopg.Error, match="not registered"):
        g.read("unregistered", schema + ".fresh")
    g.register(schema + ".fresh")
    with pytest.raises(psycopg.Error, match="defaults"):
        g.insert("defaults", schema + ".fresh", {"id": 1})
    db.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    with pytest.raises(psycopg.Error, match="unsupported relation"):
        g.read("rls", table)


def test_endpoint_types_edge_deduplication_and_binding_validation(world):
    g, table, _ = world
    q = g.read("q", table)
    l = g.invoke_llm("l", lambda _: {"id": 1}, "task", inputs=[q])
    flow = links(g.snapshot(), "DATA_FLOW")[0]
    assert g.call("add_edge", src=q, dst=l, type="DATA_FLOW")["edge"] == flow["id"]
    assert g.call("get_edge", edge=flow["id"])["src"] == q
    with pytest.raises(psycopg.Error, match="endpoint kinds"):
        g.call("add_edge", src=q, dst=l, type="CONTROL")
    with pytest.raises(psycopg.Error, match="invalid binding"):
        g.insert("bad_bind", table, {"id": 3}, bindings=[{"column": "price", "node": l, "key": "absent"}])
    with pytest.raises(psycopg.Error, match="must match"):
        g.call("read", event="invented", relation=table, inputs=[l])


def test_same_transaction_multiple_versions_and_savepoint_abort(world, db):
    g, table, oid = world
    with db.transaction():
        g.read("v1", table)
        db.execute(f"UPDATE {table} SET price=1 WHERE id=1")
        g.read("v2", table)
        db.execute(f"UPDATE {table} SET price=2 WHERE id=1")
        g.read("v3", table)
    ids = g.call("find_data", table_id=oid, row_id={"id": 1}, column_id="price")
    versions = [g.record(n)["version_ref"] for n in ids]
    assert len(set(versions)) == 3
    # xmin alone cannot distinguish the two updates in one physical transaction.
    assert versions[1].split(":")[1] == versions[2].split(":")[1]
    assert versions[1] != versions[2]
    before = g.snapshot()
    with db.transaction():
        with pytest.raises(psycopg.Error):
            with db.transaction():
                g.insert("duplicate_pk", table, {"id": 1, "price": 4})
        assert g.snapshot() == before


def test_graph_creation_abort_and_failed_llm_does_not_record(world, db):
    g, _, _ = world
    graph_id = uuid4().hex
    with pytest.raises(RuntimeError):
        with db.transaction():
            PhysicalGraph(db, graph_id)
            raise RuntimeError("cancel")
    with pytest.raises(psycopg.Error, match="graph missing"):
        PhysicalGraph(db, graph_id, create=False).snapshot()
    before = g.snapshot()
    def fail(_):
        raise RuntimeError("model failed")
    with pytest.raises(RuntimeError, match="model failed"):
        g.invoke_llm("failed", fail, "task")
    assert g.snapshot() == before


def test_storage_is_not_writable_by_regular_role(world, db):
    if db.execute("SELECT rolsuper FROM pg_roles WHERE rolname=session_user").fetchone()[0]:
        pytest.skip("run suite using a non-superuser to exercise storage ACLs")
    g, _, _ = world
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute("UPDATE branchlab_g0.graphs SET sealed=false WHERE id=%s", (g.transaction_id,))


def test_source_privileges_are_not_elevated(world, db):
    if db.execute("SELECT rolsuper FROM pg_roles WHERE rolname=session_user").fetchone()[0]:
        pytest.skip("requires non-superuser")
    g, table, _ = world
    login = db.execute("SELECT session_user").fetchone()[0]
    db.execute(sql.SQL("REVOKE INSERT ON {} FROM {}").format(
        sql.Identifier(*table.split(".")), sql.Identifier(login)))
    with pytest.raises(psycopg.Error, match="INSERT privilege"):
        g.insert("no_privilege", table, {"id": 3})
    db.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(
        sql.Identifier(*table.split(".")), sql.Identifier(login)))
    with pytest.raises(psycopg.Error, match="permission denied|SELECT privilege"):
        g.read("no_read", table)


def test_composite_primary_key_excludes_include_columns(world, db):
    g, table, _ = world
    relation = table.rsplit(".", 1)[0] + ".composite"
    db.execute(f"CREATE TABLE {relation}(a int,b text,payload text,t text,k text,PRIMARY KEY(a,b) INCLUDE(payload))")
    db.execute(f"INSERT INTO {relation} VALUES (1,'x','kept','alias_t','alias_k')")
    oid = g.register(relation)["registered"]
    q = g.read("composite", relation)
    assert g.record(q)["result_ref"][0]["t"] == "alias_t"
    g.insert("composite_insert", relation, {"a": 2, "b": "y", "t": "inserted"})
    ids = g.call("find_data", table_id=oid, row_id={"a": 1, "b": "x"}, column_id="payload")
    assert len(ids) == 1
    assert g.record(ids[0])["row_id"] == {"a": 1, "b": "x"}


def test_session_boundary(world):
    g, _, _ = world
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True) as other_db:
        other = PhysicalGraph(other_db, g.transaction_id, create=False)
        with pytest.raises(psycopg.Error, match="another session"):
            other.snapshot()
        independent = PhysicalGraph(other_db, uuid4().hex)
        independent.invoke_llm("independent", lambda _: {}, "separate session")
        independent.release()
    assert g.snapshot()["nodes"] == []


def test_llm_redelivery_does_not_reinvoke(world):
    g, _, _ = world
    calls = []
    def model(ctx):
        calls.append(ctx)
        return {"ok": True}
    l = g.invoke_llm("l", model, "task")
    assert g.invoke_llm("l", model, "task") == l
    assert len(calls) == 1
    with pytest.raises(psycopg.Error, match="event ID reused"):
        g.invoke_llm("l", model, "different")


def test_end_to_end_order_example(db):
    from examples.physical_dependency_graph import run
    snap = run(db)
    nodes = {n["event"]: n["id"] for n in snap["nodes"] if n["event"]}
    actual = {(e["src"], e["dst"], e["type"]) for e in snap["edges"]}
    for a, b, kind in [("Q1", "L1", "DATA_FLOW"), ("Q1", "L2", "DATA_FLOW"),
                       ("L1", "L2", "OUTPUT"), ("L1", "Q2", "CONTROL"),
                       ("Q2", "L2", "DATA_FLOW"), ("L1", "Q3", "OUTPUT"),
                       ("L2", "Q3", "OUTPUT"), ("L2", "Q3", "CONTROL")]:
        assert (nodes[a], nodes[b], kind) in actual
    assert snap["sealed"]
