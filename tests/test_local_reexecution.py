"""Task 09B against PostgreSQL, with real committed external changes."""
from copy import deepcopy
from decimal import Decimal
import os
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.exact_json import dumps, loads
from branchlab.local_reexecution import repair_once
from branchlab.physical_graph import PhysicalGraph
from examples.local_reexecution import order_plan, run_order, build_order
from examples.physical_dependency_graph import run as run_g0
from test_effective_data_sets import db
from test_conflict_validation import concurrent
from test_private_write_set import staged, freeze


def begin(db):
    db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")


def scratch_graph(g, receipt):
    return PhysicalGraph(g.db, receipt["scratch_graph"], create=False)


@pytest.mark.parametrize("scenario,models,last,carrier", [
    ("true", ["L1"], "REUSE_SEMANTIC", "X"),
    ("false", ["L1", "L2"], "REEXECUTE", "Y"),
    ("uncovered", ["L1", "L2"], "REEXECUTE", "X"),
    ("no_plan", ["L1", "L2"], "REEXECUTE", "X"),
    ("missing", ["L1", "L2"], "REEXECUTE", "Y"),
    ("unchanged", [], "REUSE_EXACT", "X"),
    ("pruned", ["L1"], "REUSE_SEMANTIC", "X"),
])
def test_b03_b04_b05_b07_b11_real_orders(db, scenario, models, last, carrier):
    conditional, eager = run_order(db, scenario)
    repair = conditional["repair"]
    steps = {s["event"]: s for s in repair["steps"]}
    assert repair["status"] == "CANDIDATE_READY" and not repair["authoritative_for_commit"]
    assert steps["L2"]["decision"] == last
    assert [c["event"] for c in repair["model_calls"]] == models
    assert repair["counts"]["SQL_REFRESH"] == eager["repair"]["counts"]["SQL_REFRESH"] == 4
    assert conditional["own_read"][0]["logistics_id"] == carrier
    assert conditional["original_pws"]["intents"][0]["row_value"]["server_id"] == "A"
    nodes = {n["event"]: n for n in conditional["candidate_history"]["nodes"] if n["event"]}
    assert nodes["L2"]["record"]["execution_origin"] == {
        "REUSE_EXACT": "reused_exact", "REUSE_SEMANTIC": "reused_semantic", "REEXECUTE": "executed"}[last]
    assert any(e["type"] == "READ_OWN_WRITE" and e["src"] == nodes["Q3"]["id"] and e["dst"] == nodes["Q4"]["id"]
               for e in conditional["candidate_history"]["edges"])
    if scenario == "true":
        assert [c["event"] for c in eager["repair"]["model_calls"]] == ["L1", "L2"]
        assert [r["id"] for r in nodes["Q1"]["record"]["result_ref"]] == ["B"]
        w = steps["L2"]["evidence"]["bindings"]["weight"]
        assert w["row_id"] == {"id": "B"} and w["value"] == 20
        assert w["candidate_sql_id"] == nodes["Q1"]["id"]
        data = next(n["record"] for n in conditional["candidate_history"]["nodes"] if n["id"] == w["data_node_id"])
        assert data["version_ref"] == w["version_ref"] and data["producer"] is None


def test_b01_b10_round_identity_and_candidate_access(staged, db, concurrent):
    g, table = staged()
    g.read("query", table)
    with pytest.raises(psycopg.Error, match="REPEATABLE READ"):
        g.call("begin_repair")
    begin(db)
    with pytest.raises(psycopg.Error, match="built|G2"):
        g.call("begin_repair")
    db.rollback()
    freeze(g)
    begin(db)
    with pytest.raises(psycopg.Error, match="unknown field"):
        g.call("begin_repair", report={"result": "TRUE"})
    db.rollback()
    begin(db)
    db.execute("SAVEPOINT before_begin")
    b = g.call("begin_repair")
    a = {"attempt_id": b["attempt_id"]}
    scratch = scratch_graph(g, b)
    db.execute("SAVEPOINT after_begin")
    g.call("advance_repair", **a)
    db.execute("ROLLBACK TO after_begin")
    assert scratch.snapshot()["nodes"] == []
    for op in ("seal", "release", "llm", "stage_insert", "read", "build_semantic_graph", "init_effective_sets"):
        with pytest.raises(psycopg.Error, match="managed by its repair attempt"), db.transaction():
            scratch.call(op)
    with pytest.raises(psycopg.Error, match="incomplete"), db.transaction():
        g.call("finish_repair", **a)
    clone = PhysicalGraph(concurrent, g.transaction_id, create=False)
    with pytest.raises(psycopg.Error, match="another session"):
        clone.call("get_repair_attempt", **a)
    db.execute("ROLLBACK TO before_begin")
    with pytest.raises(psycopg.Error, match="missing"), db.transaction():
        g.call("get_repair_attempt", **a)
    b = g.call("begin_repair")
    a = {"attempt_id": b["attempt_id"]}
    db.commit()
    assert g.call("get_repair_attempt", **a)["status"] == "EXPIRED"
    begin(db)
    with pytest.raises(psycopg.Error, match="expired"):
        g.call("advance_repair", **a)
    db.rollback()
    assert g.call("discard_repair", **a)["discarded"]


def test_b02_untraced_manual_edge(staged, db):
    g, table = staged()
    query = g.read("query", table)
    llm = g.invoke_llm("llm", lambda _: {}, "")
    g.call("add_edge", src=query, dst=llm, type="DATA_FLOW")
    freeze(g)
    begin(db)
    try:
        with pytest.raises(psycopg.Error, match="not completely traced"):
            g.call("begin_repair")
    finally:
        db.rollback()


def test_b02_b05_dynamic_filters_order_and_duplicates(staged, db, concurrent):
    g, table = staged()
    db.execute(f"INSERT INTO {table} VALUES (1,1,'first'),(2,2,'other')")
    q = g.read("root", table)
    l = g.invoke_llm("choose", lambda _: {"id": 1}, "", inputs=[q])
    q2 = g.read("parameter", table, filter={"id": 999}, bindings=[dict(column="id", node=l, key="id")])
    g.invoke_llm("consumer", lambda _: {}, "", inputs=[q2, l, q2])
    assert g.record(q2)["original_request"]["filter"] == {"id": 999}
    freeze(g)
    concurrent.execute(f"UPDATE {table} SET n=10 WHERE id=1")
    called = []

    def model(event, ctx):
        called.append(event)
        if event == "choose":
            return {"id": 2}
        assert [i["value"] for i in ctx["inputs"]] == [[{"id": 2, "n": 2, "t": "other"}],
                                                       {"id": 2}, [{"id": 2, "n": 2, "t": "other"}]]
        return {}

    begin(db)
    try:
        result = repair_once(g, model)
        record = scratch_graph(g, result).call("get_event", event="parameter")["record"]
        assert record["parameters"]["filter"] == {"id": 2}
        assert record["original_request"]["filter"] == {"id": 999}
        assert called == ["choose", "consumer"]
    finally:
        db.rollback()


def test_b04_control_change_requires_fixed_topology_declaration(staged, db, concurrent):
    g, table = staged()
    db.execute(f"INSERT INTO {table} VALUES (1,1,'first')")
    q = g.read("root", table)
    l = g.invoke_llm("choose", lambda _: {"when": True}, "", inputs=[q])
    g.read("controlled", table, controls=[l])
    freeze(g)
    concurrent.execute(f"UPDATE {table} SET n=2")
    begin(db)
    try:
        with pytest.raises(psycopg.Error, match="unsupported control change"):
            repair_once(g, lambda *_: {"when": False})
    finally:
        db.rollback()


def test_b05_invalid_equal_input_reexecutes_but_pending_equal_output_reuses(staged, db, concurrent):
    g, table = staged()
    db.execute(f"INSERT INTO {table} VALUES (1,1,'outside filter'),(2,2,'selected')")
    q = g.read("query", table, filter={"id": 2})
    l = g.invoke_llm("root", lambda _: {"id": 2}, "", inputs=[q])
    g.invoke_llm("consumer", lambda _: {"same": True}, "", inputs=[l])
    freeze(g)
    concurrent.execute(f"UPDATE {table} SET n=10 WHERE id=1")
    begin(db)
    try:
        result = repair_once(g, lambda *_: {"id": 2})
        _, root, consumer = result["steps"]
        assert root["initial_state"] == "INVALID" and root["decision"] == "REEXECUTE"
        assert not root["evidence"]["changed_input_edges"]
        assert consumer["initial_state"] == "PENDING" and consumer["decision"] == "REUSE_EXACT"
    finally:
        db.rollback()


def test_b06_reuse_plan_validation(db):
    def inspect(g):
        history, events = build_order(g)
        plan = order_plan(g, history, events)
        for edit in ("ast", "edge", "key", "field", "target", "false"):
            bad = deepcopy(plan)
            c = bad["contracts"][0]
            if edit == "ast":
                c["predicate"]["op"] = "run_sql"
            elif edit == "edge":
                c["covered_input_edge_ids"] = [99999999]
            elif edit == "key":
                c["bindings"][0]["row_key"]["extra"] = dict(kind="fixed", value=1)
            elif edit == "field":
                c["output_field"] = "absent"
            elif edit == "target":
                c["protected_result_id"] = 99999999
            else:
                c["predicate"]["op"] = "gt"
            with pytest.raises(psycopg.Error):
                g.call("compile_reuse_plan", plan=bad)
        expected = g.call("install_reuse_plan", plan=plan)
        assert expected == g.call("install_reuse_plan", plan=plan)
        with pytest.raises(psycopg.Error, match="different reuse plan"):
            g.call("install_reuse_plan", plan={"version": 1, "contracts": []})
    run_g0(db, on_sealed=inspect, staged=True)


@pytest.mark.parametrize("reason", ["exact_numeric", "missing_match", "null", "old_fixed_key"])
def test_b04_b06_real_binding_witnesses(staged, db, concurrent, reason):
    g, servers = staged("id text PRIMARY KEY,price int,weight numeric")
    carriers = servers + "_carriers"
    limit = Decimal("9007199254740993.0000000000000001")
    db.execute(f"INSERT INTO {servers} VALUES ('A',8,1),('B',7,%s)", (None if reason == "null" else limit,))
    db.execute(f"CREATE TABLE {carriers}(id text,region text, capacity numeric, visible bool, PRIMARY KEY(id,region))")
    db.execute(f"INSERT INTO {carriers} VALUES ('X','west',%s,true),('Y','west',%s,true)", (limit, limit + 1))
    q = g.read("servers", servers, predicates=[dict(column="price",op="le",value=10)])
    srv = g.record(q)["logical_dependencies"][0]["table_id"]
    car = g.register(carriers)["registered"]
    l = g.invoke_llm("choose", lambda _: {"id":"A"}, "server", inputs=[q])
    c = g.read("carriers",carriers,filter={"visible":True})
    t = g.invoke_llm("ship",lambda _: {"id":"X"},"logistics",inputs=[q,l,c])
    g.seal()
    g.init_effective_sets()
    edges = g.call("incoming",node=t)
    for source, table, column in ((q,srv,"price"),(c,car,"visible")):
        edge = next(e["id"] for e in edges if e["src"] == source)
        g.remove_from_edge(edge,selector=dict(kind="columns", table_id=table,column_ids=[column]))
    g.build_core_graph()
    g.install_semantic_nodes({"version":1,"rules":[]}); g.build_semantic_graph()
    plan = dict(version=1,contracts=[dict(contract_id="ship",protected_result_id=t,output_field="id",
        covered_input_edge_ids=[e["id"] for e in edges],bindings=[
            dict(name="w", source_sql_id=q, table_id=srv,column_id="weight",
                 row_key={"id":dict(kind="fixed",value="A") if reason == "old_fixed_key" else
                                dict(kind="upstream_output",node_id=l,key="id")}),
            dict(name="c",source_sql_id=c,table_id=car,column_id="capacity",
                 row_key={"id":dict(kind="protected_output",key="id"),"region":dict(kind="fixed",value="west")})],
        predicate=dict(op="le",args=[{"ref":"w"},{"ref":"c"}]))])
    g.call_exact("install_reuse_plan",plan=plan)
    concurrent.execute(f"UPDATE {servers} SET price=12 WHERE id='A'")
    if reason == "missing_match":
        concurrent.execute(f"UPDATE {carriers} SET visible=false WHERE id='X'")
    begin(db)
    try:
        r = repair_once(g,lambda event,_: {"id":"B" if event == "choose" else "Y"})
        step = next(s for s in r["steps"] if s["event"] == "ship")
        assert step["initial_state"] == "PENDING"
        if reason == "exact_numeric":
            assert step["decision"] == "REUSE_SEMANTIC"
            assert step["evidence"]["bindings"]["w"]["value"] == limit
        elif reason == "old_fixed_key":
            assert step["decision"] == "REEXECUTE"
            assert step["evidence"]["contract_reason"] == "changed_output_has_no_dynamic_binding"
        else:
            assert step["decision"] == "REEXECUTE" and step["evidence"]["predicate_result"] == "UNKNOWN"
            witness = step["evidence"]["bindings"]["c" if reason == "missing_match" else "w"]
            assert witness["status"] == "UNVERIFIABLE_BINDING"
    finally:
        db.rollback()


def test_b08_same_snapshot_through_model_boundary(staged, db, concurrent):
    g, t1 = staged()
    t2 = t1 + "_other"
    db.execute(f"CREATE TABLE {t2}(id int PRIMARY KEY,n numeric)")
    db.execute(f"INSERT INTO {t1} VALUES(1,1,'a')")
    db.execute(f"INSERT INTO {t2} VALUES(1,2)")
    g.register(t2)
    a = g.read("first", t1)
    g.invoke_llm("model", lambda _: {}, "", inputs=[a])
    g.read("second", t2)
    freeze(g)
    concurrent.execute(f"UPDATE {t1} SET n=5")

    def model(_, ctx):
        assert ctx["inputs"][0]["value"][0]["n"] == 5
        with concurrent.transaction():
            concurrent.execute(f"UPDATE {t1} SET n=6")
            concurrent.execute(f"UPDATE {t2} SET n=7")
        return {}

    begin(db)
    try:
        one = repair_once(g, model)
        s = scratch_graph(g, one)
        assert s.call("get_event", event="second")["record"]["result_ref"] == [{"id": 1, "n": 2}]
    finally:
        db.rollback()
    begin(db)
    try:
        two = repair_once(g, lambda *_: {})
        assert two["validation_id"] != one["validation_id"]
        assert scratch_graph(g, two).call("get_event", event="second")["record"]["result_ref"] == [{"id": 1, "n": 7}]
    finally:
        db.rollback()


def test_b09_staged_prefix_and_external_collision(staged, db, concurrent):
    g, table = staged()
    g.stage_insert("first", table, dict(id=1, n=2, t=None))
    g.stage_insert("second", table, dict(id=2, n=3, t=None))
    g.read("own", table)
    freeze(g)
    begin(db)
    try:
        r = repair_once(g, lambda *_: pytest.fail("unexpected model"))
        pws = r["private_write_set"]["intents"]
        s = scratch_graph(g, r)
        assert s.call("get_event", event="second")["record"]["visible_intent_refs"] == [pws[0]["intent_id"]]
        assert s.call("get_event", event="own")["record"]["visible_intent_refs"] == [x["intent_id"] for x in pws]
        assert set(x["intent_id"] for x in pws).isdisjoint(x["intent_id"] for x in g.private_write_set()["intents"])
        db.commit()
        a = dict(attempt_id=r["attempt_id"])
        assert g.call("get_repair_attempt", **a)["status"] == "CANDIDATE_READY"
        assert g.call("discard_repair", **a)["discarded"]
    finally:
        db.rollback()
    concurrent.execute(f"INSERT INTO {table} VALUES(1,99,'external')")
    begin(db)
    try:
        with pytest.raises(psycopg.Error, match="already exists"):
            repair_once(g, lambda *_: None)
    finally:
        db.rollback()
    assert concurrent.execute(f"SELECT n FROM {table}").fetchall() == [(99,)]


def test_b10_model_failure_idempotence_and_exact_transport(staged, db, concurrent):
    g, table = staged()
    db.execute(f"INSERT INTO {table} VALUES(1,1,NULL)")
    q = g.read("query", table)
    g.invoke_llm("model", lambda _: {"id": 1}, "", inputs=[q])
    freeze(g)
    concurrent.execute(f"UPDATE {table} SET n=2")
    begin(db)
    try:
        def fail(*_):
            raise TimeoutError("model timed out")
        with pytest.raises(TimeoutError):
            repair_once(g, fail)
        b = g.call_exact("begin_repair")
        a = {"attempt_id": b["attempt_id"]}
        g.call_exact("advance_repair", **a)
        step = g.call_exact("advance_repair", **a)
        assert step == g.call_exact("advance_repair", **a)
        assert step["status"] == "NEED_MODEL"
        with pytest.raises(psycopg.Error), db.transaction():
            g.call_exact("record_repair_output", **a, step_token=str(uuid4()), output={})
        args = dict(a, step_token=step["step_token"])
        exact = Decimal("9007199254740993.0000000000000001")
        g.call_exact("record_repair_output", **args, output={"n": exact})
        assert g.call_exact("record_repair_output", **args, output={"n": exact})["duplicate"]
        with pytest.raises(psycopg.Error, match="different model result"), db.transaction():
            g.call_exact("record_repair_output", **args, output={"n": 2})
        s = scratch_graph(g, b)
        assert s.call_exact("get_event", event="model")["record"]["output_ref"]["n"] == exact
        r = g.call_exact("finish_repair", **a)
        assert r["counts"] == {"SQL_REFRESH": 1, "REEXECUTE": 1}
    finally:
        db.rollback()


@pytest.mark.parametrize("payload", ['{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}', '{"x":}'])
def test_b10_invalid_model_json(payload):
    with pytest.raises(ValueError):
        loads(payload)
    with pytest.raises(ValueError):
        dumps({"x": Decimal("Infinity")})


def test_b12_upgrade_preserves_old_graph_and_rejects_missing_template(db):
    dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn:
        pytest.skip("isolated upgrade requires admin connection")
    name = "repair_upgrade_" + uuid4().hex
    login = db.info.user
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with psycopg.connect(make_conninfo(dsn, dbname=name), autocommit=True) as owner:
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.7'")
                owner.execute(f"GRANT CREATE ON SCHEMA public TO {login}")
                with psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"], dbname=name), autocommit=True) as user:
                    user.execute("CREATE TABLE public.t(id int PRIMARY KEY)")
                    legacy = PhysicalGraph(user, "legacy")
                    legacy.register("public.t"); legacy.insert("old_write", "public.t", {"id": 1})
                    g = PhysicalGraph(user, "staged", staged=True)
                    g.register("public.t"); g.read("old", "public.t")
                    freeze(g)
                    before = g.snapshot()
                    owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.8'")
                    assert before == g.snapshot()
                    assert user.execute("TABLE public.t").fetchall() == [(1,)]
                    for target, reason in ((g, "original request template"), (legacy, "staged source")):
                        begin(user)
                        try:
                            with pytest.raises(psycopg.Error, match=reason):
                                target.call("begin_repair")
                        finally:
                            user.rollback()
        finally:
            admin.execute(f"DROP DATABASE {name}")
