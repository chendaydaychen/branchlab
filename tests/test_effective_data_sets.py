"""Task 02: actual PostgreSQL/C operations; Python sets are only an oracle."""
import os
import random
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.physical_graph import PhysicalGraph


@pytest.fixture
def db():
    dsn = os.environ.get("BRANCHLAB_G0_DSN")
    if not dsn:
        pytest.skip("BRANCHLAB_G0_DSN required for native integration")
    with psycopg.connect(dsn, autocommit=True) as db:
        assert db.info.server_version // 10000 == 16
        assert db.execute("SELECT extversion FROM pg_extension WHERE extname='branchlab_g0'").fetchone()[0] in ("1.1", "1.2", "1.3", "1.4", "1.5", "1.6", "1.7", "1.8", "1.9", "1.10", "1.11", "1.12", "1.13", "1.14", "1.15", "1.16")
        assert not db.execute("SELECT rolsuper FROM pg_roles WHERE rolname=session_user").fetchone()[0]
        yield db


@pytest.fixture
def factory(db):
    schema = "effective_" + uuid4().hex
    db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    graphs = []
    def create(rows=2, columns=5, consumers=2):
        table = schema + ".t" + str(len(graphs))
        fields = ["id int PRIMARY KEY"] + [f"c{i} int" for i in range(1, columns)]
        db.execute(f"CREATE TABLE {table}({','.join(fields)})")
        if rows:
            db.execute(f"INSERT INTO {table} SELECT " + ",".join(["v"] * columns) + f" FROM generate_series(1,{rows}) v")
        g = PhysicalGraph(db, uuid4().hex)
        graphs.append(g)
        oid = g.register(table)["registered"]
        q = g.read("q", table)
        for i in range(consumers):
            g.invoke_llm(f"l{i}", lambda _: {}, "task", inputs=[q])
        return g, table, oid, q
    yield create
    for g in graphs:
        # Some lifecycle tests explicitly release their graph.
        try:
            g.release()
        except psycopg.Error as e:
            if "graph missing" not in str(e):
                raise
    db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def flows(g, source=None):
    return [e for e in g.snapshot()["edges"] if e["type"] == "DATA_FLOW"
            and (source is None or e["src"] == source)]


def ready(factory, **kwargs):
    g, table, oid, q = factory(**kwargs)
    g.seal()
    g.init_effective_sets()
    return g, table, oid, q, g.shared_data_set(q)


def selected(g, u, **selector):
    return g.select(u, selector)


def materialized(g, mask):
    return g.mask_op("materialize", mask)["data_nodes"]


def test_e01_initialization_and_shared_identity(factory):
    g, table, _, q = factory()
    with pytest.raises(psycopg.Error, match="sealed"):
        g.init_effective_sets()
    q2 = g.read("q2", table)
    g.invoke_llm("l2", lambda _: {}, "same rows, distinct call", inputs=[q2])
    g.seal()
    before = g.snapshot()
    assert g.init_effective_sets() == dict(created_universes=2, created_edges=3, universes=2, edges=3)
    u = g.shared_data_set(q)
    other = g.shared_data_set(q2)
    assert u["universe_id"] != other["universe_id"]
    assert u["data_nodes"] == other["data_nodes"] == sorted(set(u["data_nodes"]))
    assert len(u["data_nodes"]) == 10
    for e in flows(g, q):
        actual = g.effective_set(e["id"])
        assert actual["universe_id"] == u["universe_id"]
        assert actual["data_nodes"] == e["data_set"]["data_nodes"]
        assert actual["logical_reads"] == e["data_set"]["logical_reads"]
    assert g.snapshot() == before


def test_e02_independent_monotone_masks_and_idempotence(factory):
    g, _, oid, q, u = ready(factory)
    e1, e2 = flows(g)
    original = g.snapshot()
    other = g.effective_set(e2["id"])
    rows = selected(g, u["universe_id"], kind="rows", table_id=oid, row_ids=[{"id": 2}])
    cols = selected(g, u["universe_id"], kind="columns", table_id=oid, column_ids=["c3", "c4"])
    removal = g.mask_op("union", rows, cols)
    expected = set(u["data_nodes"]) - set(materialized(g, removal))
    result = g.remove_from_edge(e1["id"], mask=removal)
    assert result["remaining_count"] == len(expected) == 3
    assert g.remove_from_edge(e1["id"], mask=removal)["removed_count"] == 0
    assert g.init_effective_sets()["created_universes"] == 0
    assert set(g.effective_set(e1["id"])["data_nodes"]) == expected
    assert g.effective_set(e2["id"]) == other
    assert g.snapshot() == original
    assert g.call("get_edge_data_set", edge=e1["id"]) == e1["data_set"]
    assert g.call("create_independent_data_set_view", edge=e1["id"]) == e1["data_set"]


def test_e03_composite_rows_columns_and_table_scope(factory, db):
    g, table, oid, q = factory(columns=2)
    other = table.rsplit(".", 1)[0] + ".composite"
    db.execute(f"CREATE TABLE {other}(a int,b text,c1 int,PRIMARY KEY(a,b))")
    db.execute(f"INSERT INTO {other} VALUES(1,'x',10),(1,'y',20)")
    oid2 = g.register(other)["registered"]
    q2 = g.read("q2", other)
    g.invoke_llm("other_llm", lambda _: {}, "other", inputs=[q2])
    g.seal()
    g.init_effective_sets()
    u, u2 = (g.shared_data_set(n)["universe_id"] for n in (q, q2))
    row = selected(g, u2, kind="rows", table_id=oid2, row_ids=[{"a": 1, "b": "x"}] * 2)
    col = selected(g, u2, kind="columns", table_id=oid2, column_ids=["c1", "c1"])
    assert g.mask_op("cardinality", row)["cardinality"] == 3
    assert len(materialized(g, g.mask_op("intersection", row, col))) == 1
    assert materialized(g, selected(g, u2, kind="rows", table_id=oid2, row_ids=[{"a": 1, "b": "unknown"}])) == []
    assert materialized(g, selected(g, u, kind="columns", table_id=oid2, column_ids=["c1"])) == []
    table_mask = selected(g, u2, kind="table", table_id=oid2)
    not_x = g.mask_op("difference", table_mask, row)
    assert len(materialized(g, not_x)) == 3
    # Does not consult current source contents/schema, only registered metadata.
    db.execute(f"DROP TABLE {other}")
    assert g.select(u2, dict(kind="rows", table_id=oid2, row_ids=[{"a": 1, "b": "x"}])) == row


def test_e04_versions_and_cross_universe_rejection(factory, db):
    g, table, oid, q = factory(columns=2)
    db.execute(f"UPDATE {table} SET c1=999 WHERE id=1")
    q2 = g.read("q2", table)
    g.invoke_llm("new_version", lambda _: {}, "later", inputs=[q2])
    g.seal()
    g.init_effective_sets()
    a, b = g.shared_data_set(q), g.shared_data_set(q2)
    assert len(set(a["data_nodes"]) & set(b["data_nodes"])) == 2
    all_a = selected(g, a["universe_id"], kind="all")
    all_b = selected(g, b["universe_id"], kind="all")
    with pytest.raises(psycopg.Error, match="same universe"):
        g.mask_op("intersection", all_a, all_b)
    before = g.effective_set(flows(g, q)[0]["id"])
    with pytest.raises(psycopg.Error, match="same universe"):
        g.remove_from_edge(flows(g, q)[0]["id"], mask=all_b)
    assert g.effective_set(flows(g, q)[0]["id"]) == before


def test_e05_randomized_c_bitmap_algebra(factory):
    g, _, _, _, u = ready(factory, rows=13, columns=5)
    rng = random.Random(20261208)
    universe = u["data_nodes"]
    for _ in range(40):
        a = set(rng.sample(universe, rng.randrange(len(universe)+1)))
        b = set(rng.sample(universe, rng.randrange(len(universe)+1)))
        ma = selected(g, u["universe_id"], kind="nodes", data_node_ids=list(a) * 2)
        mb = selected(g, u["universe_id"], kind="nodes", data_node_ids=list(b))
        assert g.mask_op("cardinality", ma)["cardinality"] == len(a)
        assert materialized(g, ma) == sorted(a)
        for op, expected in [("union", a | b), ("intersection", a & b), ("difference", a-b)]:
            assert materialized(g, g.mask_op(op, ma, mb)) == sorted(expected)
        node = rng.choice(universe)
        assert g.mask_op("contains", ma, node=node)["contains"] == (node in a)


@pytest.mark.parametrize("n", [0, 1, 7, 8, 9, 63, 64, 65])
def test_e06_real_universe_bitmap_boundaries(factory, n):
    g, _, _, _, u = ready(factory, rows=n, columns=1)
    all_m = selected(g, u["universe_id"], kind="all")
    empty = selected(g, u["universe_id"], kind="empty")
    raw = bytes.fromhex(all_m["hex"])
    assert len(raw) == (n+7)//8
    if n % 8:
        assert raw[-1] == (1 << (n % 8))-1
    assert len(materialized(g, all_m)) == n
    assert materialized(g, empty) == []
    assert g.mask_op("difference", all_m, all_m) == empty
    assert g.mask_op("union", all_m, empty) == all_m
    if n:
        last = selected(g, u["universe_id"], kind="positions", positions=[n-1])
        assert materialized(g, last) == u["data_nodes"][-1:]


def test_e07_invalid_selectors_and_masks_are_atomic(factory):
    g, _, oid, _, u = ready(factory, rows=3, columns=3)
    edge = flows(g)[0]["id"]
    before = g.effective_set(edge)
    for selector in [
        dict(kind="positions", positions=[-1]), dict(kind="positions", positions=[9]),
        dict(kind="positions", positions=[0.5]), dict(kind="nodes", data_node_ids=[999999999]),
        dict(kind="rows", table_id=oid, row_ids=[{}]),
        dict(kind="rows", table_id=oid, row_ids=[{"id": "1"}]),
        dict(kind="rows", table_id=oid, row_ids=[{"id": 1, "extra": 2}]),
        dict(kind="rows", table_id=oid, row_ids=[1]),
        dict(kind="columns", table_id=oid, column_ids=["absent"]),
        dict(kind="columns", table_id=1, column_ids=[]),
        dict(kind="all", sql="SELECT 1"),
    ]:
        with pytest.raises(psycopg.Error):
            g.remove_from_edge(edge, selector=selector)
        assert g.effective_set(edge) == before
    for hex_value in ["", "00", "ffff", "0002", "0g00", "000000"]:
        with pytest.raises(psycopg.Error):
            g.remove_from_edge(edge, mask=dict(universe_id=u["universe_id"], hex=hex_value))
        assert g.effective_set(edge) == before
    for kind, field in [("rows", "row_ids"), ("columns", "column_ids")]:
        assert materialized(g, selected(g, u["universe_id"], kind=kind, table_id=oid, **{field: []})) == []


def test_e08_empty_physical_set_keeps_logical_reads(factory):
    g, _, _, q, u = ready(factory, rows=0)
    e = flows(g)[0]
    assert u["size"] == 0 and u["logical_reads"] == [q]
    g.remove_from_edge(e["id"], selector=dict(kind="all"))
    assert g.effective_set(e["id"])["logical_reads"] == [q]
    g2, _, _, _, u2 = ready(factory)
    before = g2.snapshot()
    for e in flows(g2):
        g2.remove_from_edge(e["id"], selector=dict(kind="all"))
        assert g2.effective_set(e["id"])["cardinality"] == 0
        assert g2.effective_set(e["id"])["logical_reads"] == u2["logical_reads"]
    assert g2.snapshot() == before


def test_all_non_data_flow_dependencies_survive_pruning(factory):
    g, table, _, _ = factory()
    l = g.invoke_llm("producer", lambda _: {"value": 42}, "insert parameter")
    g.insert("write", table, {"id": 3},
             bindings=[dict(column="c1",node=l,key="value")],controls=[l])
    q = g.read("own",table)
    g.invoke_llm("consumer",lambda _: {},"read own write and history",inputs=[q,l],controls=[l])
    g.seal()
    g.init_effective_sets()
    before = g.snapshot()
    assert {"READ", "OUTPUT", "CONTROL", "WRITE", "READ_OWN_WRITE"} <= {e["type"] for e in before["edges"]}
    for e in flows(g):
        g.remove_from_edge(e["id"],selector=dict(kind="all"))
    assert g.snapshot() == before


def test_e09_transaction_abort_session_and_acl(factory, db):
    g, _, _, _, u = ready(factory)
    edge = flows(g)[0]["id"]
    original = g.effective_set(edge)
    with pytest.raises(RuntimeError):
        with db.transaction():
            g.remove_from_edge(edge, selector=dict(kind="all"))
            raise RuntimeError("physical abort")
    assert g.effective_set(edge) == original
    with db.transaction():
        with pytest.raises(RuntimeError):
            with db.transaction():
                g.remove_from_edge(edge, selector=dict(kind="all"))
                raise RuntimeError("savepoint abort")
    assert g.effective_set(edge) == original
    with db.transaction():
        g.remove_from_edge(edge, selector=dict(kind="positions", positions=[0]))
    assert g.effective_set(edge)["cardinality"] == u["size"]-1
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True) as db2:
        foreign = PhysicalGraph(db2, g.transaction_id, create=False)
        with pytest.raises(psycopg.Error, match="another session"):
            foreign.effective_set(edge)
    for table in ("shared_sets", "set_positions", "edge_effective_sets"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute(f"DELETE FROM branchlab_g0.{table}")
    other, _, _, _, ou = ready(factory)
    with pytest.raises(psycopg.Error, match="another graph"):
        g.select(ou["universe_id"], dict(kind="all"))
    with pytest.raises(psycopg.Error):
        g.effective_set(flows(other)[0]["id"])


def test_e10_no_consumers_release_and_init_rollback(factory, db):
    g, _, _, _ = factory(consumers=0)
    g.seal()
    assert g.init_effective_sets()["universes"] == 0
    g2, _, _, q2 = factory()
    g2.seal()
    with pytest.raises(RuntimeError):
        with db.transaction():
            g2.init_effective_sets()
            raise RuntimeError("abort init")
    assert g2.init_effective_sets()["created_universes"] == 1
    g2.release()
    # Administrator inspection verifies cascade; the production role cannot
    # bypass graph ownership or inspect private storage directly.
    dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if dsn:
        with psycopg.connect(dsn) as admin:
            for table in ("shared_sets", "set_positions", "edge_effective_sets"):
                assert admin.execute(f"SELECT count(*) FROM branchlab_g0.{table} WHERE graph=%s", (g2.transaction_id,)).fetchone()[0] == 0


def test_e11_real_order_flow_illustrative_selection(db):
    from examples.effective_data_sets import run
    result = run(db)
    assert result["g0_unchanged"]
    assert result["l1_columns"] == ["memory", "price"]
    assert result["l2_columns"] == ["weight"]


def test_original_set_inconsistency_rolls_back_all_initialization(factory):
    dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn:
        pytest.skip("admin DSN required only to inject deliberate storage corruption")
    g, _, _, _ = factory()
    g.seal()
    e = flows(g)[1]
    with psycopg.connect(dsn, autocommit=True) as admin:
        try:
            admin.execute("UPDATE branchlab_g0.edges SET data_set=jsonb_set(data_set,'{data_nodes}','[]') WHERE id=%s", (e["id"],))
            with pytest.raises(psycopg.Error, match="inconsistent original"):
                g.init_effective_sets()
            assert admin.execute("SELECT count(*) FROM branchlab_g0.shared_sets WHERE graph=%s", (g.transaction_id,)).fetchone()[0] == 0
            assert admin.execute("SELECT count(*) FROM branchlab_g0.edge_effective_sets WHERE graph=%s", (g.transaction_id,)).fetchone()[0] == 0
        finally:
            admin.execute("UPDATE branchlab_g0.edges SET data_set=%s WHERE id=%s", (Jsonb(e["data_set"]), e["id"]))
    assert g.init_effective_sets()["created_edges"] == 2


def test_set_comparison_is_order_and_duplicate_independent(factory):
    dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn:
        pytest.skip("admin DSN required for deliberate original-set permutation")
    g, _, _, q = factory()
    g.seal()
    e = flows(g)[1]
    reordered = {"data_nodes": list(reversed(e["data_set"]["data_nodes"])) * 2,
                 "logical_reads": [q, q]}
    with psycopg.connect(dsn, autocommit=True) as admin:
        try:
            admin.execute("UPDATE branchlab_g0.edges SET data_set=%s WHERE id=%s", (Jsonb(reordered), e["id"]))
            assert g.init_effective_sets()["created_edges"] == 2
            assert g.effective_set(e["id"])["data_nodes"] == sorted(set(reordered["data_nodes"]))
            assert g.effective_set(e["id"])["logical_reads"] == [q]
        finally:
            admin.execute("UPDATE branchlab_g0.edges SET data_set=%s WHERE id=%s", (Jsonb(e["data_set"]), e["id"]))


def test_extension_upgrade_preserves_existing_g0(db):
    admin_dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not admin_dsn:
        pytest.skip("admin DSN required to create a dedicated upgrade-test database")
    name = "sets_upgrade_" + uuid4().hex
    login = db.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_dsn, autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(sql.Identifier(name)))
        try:
            control.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(sql.Identifier(name),sql.Identifier(login)))
            with psycopg.connect(make_conninfo(admin_dsn,dbname=name), autocommit=True) as admin, \
                 psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"],dbname=name),autocommit=True) as normal:
                admin.execute("CREATE EXTENSION branchlab_g0 VERSION '1.0'")
                normal.execute("CREATE SCHEMA upgrade_demo; CREATE TABLE upgrade_demo.t(id int PRIMARY KEY); INSERT INTO upgrade_demo.t VALUES(1)")
                g = PhysicalGraph(normal, uuid4().hex)
                g.register("upgrade_demo.t")
                q = g.read("q", "upgrade_demo.t")
                g.invoke_llm("l", lambda _: {}, "upgrade", inputs=[q])
                g.seal()
                original = g.snapshot()
                admin.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.1'")
                assert g.snapshot() == original
                assert g.init_effective_sets()["universes"] == 1
                assert g.shared_data_set(q)["size"] == 1
                g.release()
        finally:
            control.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
