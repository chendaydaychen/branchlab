"""Task 03: real PostgreSQL/C compiler; model stubs, not semantic evaluation."""
from copy import deepcopy
import json
import os
import random

import psycopg
from psycopg.types.json import Jsonb
import pytest

from branchlab.physical_graph import PhysicalGraph
from branchlab.pruning import build_pruning_context, generate_pruning_plan, generate_and_apply_pruning
from test_effective_data_sets import db, factory  # Reuse real non-superuser fixtures.


def flows(g):
    return [e for e in g.snapshot()["edges"] if e["type"] == "DATA_FLOW"]


def ready(factory, **kwargs):
    g, table, oid, q = factory(**kwargs)
    g.seal()
    g.init_effective_sets()
    return g, table, oid, q


def rule(g, q, oid, *, target=None, **deletions):
    target = flows(g)[0]["dst"] if target is None else target
    return dict(source_sql_id=q, target_llm_id=target, table_id=oid, **deletions)


def plan(*rules):
    return dict(version=1, rules=list(rules))


def masks(g):
    return {e["id"]: g.effective_set(e["id"]) for e in flows(g)}


def test_p01_p02_real_context_model_and_order_example(db):
    from examples.pruning_rules import run, example_model, TASK
    seen = []
    def model(context):
        seen.append(deepcopy(context))
        assert context["task"] == TASK
        queries = {s["event"]: s for s in context["sql"]}
        assert [r["id"] for r in queries["Q1"]["record"]["result_ref"]] == ["A", "B"]
        assert queries["Q1"]["operation"] == "read"
        assert queries["Q3"]["operation"] == "insert"
        assert len(context["writes"][-1]["binding_sources"]) == 2
        assert context["writes"][-1]["actual_rows"] == [{"id": 1, "server_id": "A", "logistics_id": "X"}]
        assert context["tables"][0]["primary_key"] == ["id"]
        assert all(c["type"] and c["type_oid"] for t in context["tables"] for c in t["columns"])
        assert "nodes" not in context
        assert all("read_dependencies" not in q["record"] for q in context["sql"])
        q1 = queries["Q1"]["node_id"]
        assert any(q1 in n["record"]["input_context_ref"]["inputs"] for n in context["llm"])
        return example_model(context)
    result = run(db, model)
    assert len(seen) == 1
    assert result["retained_columns"] == [["memory", "price"], ["weight"]]
    assert result["g0_unchanged"] and result["uncovered_edges_unchanged"]
    assert result["compiled"]["summary"]["planned_removal_count"] == 17
    assert result["applied"]["summary"]["removed_count"] == 17


def test_p03_union_multiple_rules_and_noop(factory):
    g, _, oid, q = ready(factory, rows=3, columns=3)
    e1, e2 = flows(g)
    original = g.snapshot()
    untouched = g.effective_set(e2["id"])
    r1 = rule(g,q,oid,remove_rows=dict(mode="listed",row_ids=[{"id": 2}]))
    r2 = rule(g,q,oid,remove_columns=["c1"])
    p = plan(r1,r2,deepcopy(r1),rule(g,q,oid,remove_columns=[]))
    preview = g.compile_pruning_plan(p)
    assert preview["rule_count"] == 4 and preview["edge_count"] == 1
    data = {n["id"]: n["record"] for n in original["nodes"] if n["kind"] == "Data"}
    expected = sorted(n for n in e1["data_set"]["data_nodes"]
                      if data[n]["row_id"] != {"id": 2} and data[n]["column_id"] != "c1")
    actual = g.apply_pruning_plan(p)
    assert actual["edges"][0]["removed_count"] == 5
    assert g.effective_set(e1["id"])["data_nodes"] == expected
    assert g.effective_set(e2["id"]) == untouched
    assert g.snapshot() == original
    assert g.apply_pruning_plan(p)["summary"]["removed_count"] == 0
    assert g.compile_pruning_plan(p)["summary"]["planned_removal_count"] == 5


def test_p04_composite_keys_source_scope_and_unknown_rows(factory, db):
    g, table, oid, q = factory(columns=2)
    other = table.rsplit(".",1)[0] + ".other"
    db.execute(f"CREATE TABLE {other}(a int,b text,c1 int,PRIMARY KEY(a,b)); INSERT INTO {other} VALUES(1,'x',10),(1,'y',20)")
    oid2 = g.register(other)["registered"]
    q2 = g.read("q2",other)
    llm = g.invoke_llm("l_other",lambda _: {},"other",inputs=[q2])
    g.seal(); g.init_effective_sets()
    before = masks(g)
    wrong_scope = plan(rule(g,q,oid2,remove_columns=["c1"]))
    with pytest.raises(psycopg.Error,match="scope"):
        g.apply_pruning_plan(wrong_scope)
    assert masks(g) == before
    p = plan(rule(g,q2,oid2,target=llm,remove_rows=dict(mode="except",row_ids=[{"a":1,"b":"x"}]),remove_columns=["c1"]))
    e = g.compile_pruning_plan(p)["edges"][0]["edge_id"]
    g.apply_pruning_plan(p)
    assert g.effective_set(e)["cardinality"] == 2
    db.execute(f"DROP TABLE {other}")
    assert g.compile_pruning_plan(p)["edges"][0]["removal_count"] == 4
    listed_unknown = plan(rule(g,q,oid,remove_rows=dict(mode="listed",row_ids=[{"id":999}])))
    assert g.apply_pruning_plan(listed_unknown)["summary"]["removed_count"] == 0
    for keys in [[{"id":999}], [{"id":1},{"id":999}]]:
        with pytest.raises(psycopg.Error,match="except row"):
            g.apply_pruning_plan(plan(rule(g,q,oid,remove_rows=dict(mode="except",row_ids=keys))))


@pytest.mark.parametrize("change", [
    "version", "bool_version", "root_extra", "rules_type", "rule_scalar", "no_deletion",
    "unknown_field", "sql", "edge", "universe", "columns_type", "unknown_column", "unknown_table",
    "empty_except", "mode", "row_key", "row_type", "row_extra", "rows_null", "negative_id",
    "fraction_id", "reverse", "non_data_flow", "too_many_rules", "too_many_rows", "too_many_columns",
])
def test_p05_invalid_protocol_is_atomic(factory, change):
    g, _, oid, q = ready(factory)
    r = rule(g,q,oid,remove_columns=["c1"])
    p = plan(r)
    if change == "version": p["version"] = 2
    elif change == "bool_version": p["version"] = True
    elif change == "root_extra": p["graph"] = "other"
    elif change == "rules_type": p["rules"] = {}
    elif change == "rule_scalar": p["rules"] = [None]
    elif change == "no_deletion": r.pop("remove_columns")
    elif change in ("unknown_field","sql","edge","universe"): r[change] = "arbitrary"
    elif change == "columns_type": r["remove_columns"] = "c1"
    elif change == "unknown_column": r["remove_columns"] = ["absent"]
    elif change == "unknown_table": r["table_id"] = 1
    elif change == "empty_except": r["remove_rows"] = dict(mode="except",row_ids=[])
    elif change == "mode": r["remove_rows"] = dict(mode="regex",row_ids=[{"id":1}])
    elif change == "row_key": r["remove_rows"] = dict(mode="listed",row_ids=[{}])
    elif change == "row_type": r["remove_rows"] = dict(mode="listed",row_ids=[{"id":"1"}])
    elif change == "row_extra": r["remove_rows"] = dict(mode="listed",row_ids=[{"id":1,"x":2}])
    elif change == "rows_null": r["remove_rows"] = None
    elif change == "negative_id": r["source_sql_id"] = -1
    elif change == "fraction_id": r["source_sql_id"] = 1.5
    elif change == "reverse": r["source_sql_id"],r["target_llm_id"] = r["target_llm_id"],r["source_sql_id"]
    elif change == "non_data_flow": r["target_llm_id"] = q
    elif change == "too_many_rules": p["rules"] = [deepcopy(r)] * 257
    elif change == "too_many_rows": r["remove_rows"] = dict(mode="listed",row_ids=[{"id":1}]*1025)
    elif change == "too_many_columns": r["remove_columns"] = ["c1"]*1601
    before = masks(g)
    with pytest.raises(psycopg.Error): g.compile_pruning_plan(p)
    with pytest.raises(psycopg.Error): g.apply_pruning_plan(p)
    assert masks(g) == before


def test_p06_readonly_compile_and_no_trust_in_compiled_masks(factory):
    g, _, oid, q = ready(factory)
    before = masks(g)
    p = plan(rule(g,q,oid,remove_columns=["c1"]))
    compiled = g.compile_pruning_plan(p)
    assert masks(g) == before
    with pytest.raises(psycopg.Error): g.apply_pruning_plan(compiled)
    with pytest.raises(psycopg.Error): g.call("apply_pruning_plan",plan=p,compiled=compiled)
    assert masks(g) == before
    assert g.apply_pruning_plan(p)["summary"]["removed_count"] == 2


def test_p07_batch_validation_and_transaction_abort(factory,db):
    g, _, oid, q = ready(factory)
    good = rule(g,q,oid,remove_columns=["c1"])
    bad = rule(g,q,oid,remove_columns=["unknown"])
    original = masks(g)
    with pytest.raises(psycopg.Error): g.apply_pruning_plan(plan(good,bad))
    assert masks(g) == original
    with pytest.raises(RuntimeError):
        with db.transaction():
            g.apply_pruning_plan(plan(good))
            raise RuntimeError("abort")
    assert masks(g) == original
    with db.transaction():
        with pytest.raises(RuntimeError):
            with db.transaction():
                g.apply_pruning_plan(plan(good))
                raise RuntimeError("savepoint")
        assert masks(g) == original


def test_p07_runtime_error_after_first_update_rolls_back_batch(factory):
    dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn:
        pytest.skip("admin DSN required to inject a deliberately malformed stored mask")
    g, _, oid, q = ready(factory)
    edges = flows(g)
    original = masks(g)
    p = plan(*[rule(g,q,oid,target=e["dst"],remove_columns=["c1"]) for e in edges])
    with psycopg.connect(dsn,autocommit=True) as admin:
        try:
            admin.execute("UPDATE branchlab_g0.edge_effective_sets SET mask=decode('ff','hex') WHERE edge_id=%s",(edges[1]["id"],))
            # Compilation does not inspect current bits. Application writes the
            # first edge, then fails when decoding the second stored bitmap.
            assert g.compile_pruning_plan(p)["edge_count"] == 2
            with pytest.raises(psycopg.Error,match="bitmap length"):
                g.apply_pruning_plan(p)
            assert g.effective_set(edges[0]["id"]) == original[edges[0]["id"]]
        finally:
            admin.execute("UPDATE branchlab_g0.edge_effective_sets SET mask=decode(%s,'hex') WHERE edge_id=%s",
                          (original[edges[1]["id"]]["hex"],edges[1]["id"]))
    assert masks(g) == original


def test_p08_p09_empty_plan_and_empty_result(factory):
    g, _, oid, q = ready(factory, rows=0)
    before = g.snapshot()
    assert g.apply_pruning_plan(plan())["edge_count"] == 0
    p = plan(rule(g,q,oid,remove_columns=["id"]))
    assert g.apply_pruning_plan(p)["summary"]["removed_count"] == 0
    for e in flows(g):
        assert g.effective_set(e["id"])["logical_reads"] == [q]
    with pytest.raises(psycopg.Error,match="except row"):
        g.apply_pruning_plan(plan(rule(g,q,oid,remove_rows=dict(mode="except",row_ids=[{"id":1}]))))
    assert g.snapshot() == before


def test_p09_protect_write_read_own_write_and_sources(factory,db):
    g, table, oid, q = factory()
    l = g.invoke_llm("producer",lambda _: {"value":42},"value")
    g.insert("write",table,{"id":3},bindings=[dict(column="c1",node=l,key="value")],controls=[l])
    own = g.read("own",table)
    g.invoke_llm("own_llm",lambda _: {},"history",inputs=[own,l],controls=[l])
    g.seal(); g.init_effective_sets()
    original = g.snapshot()
    source = db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
    p = plan(*[dict(source_sql_id=e["src"],target_llm_id=e["dst"],table_id=oid,
                   remove_columns=["id","c1","c2","c3","c4"]) for e in flows(g)])
    g.apply_pruning_plan(p)
    assert all(e["cardinality"] == 0 and e["logical_reads"] for e in masks(g).values())
    assert g.snapshot() == original
    assert db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall() == source
    assert {"READ","CONTROL","OUTPUT","WRITE","READ_OWN_WRITE"} <= {e["type"] for e in original["edges"]}


def test_p10_lifecycle_cross_graph_and_cross_session(factory):
    g, _, oid, q = factory()
    p = plan(rule(g,q,oid,remove_columns=["id"]))
    with pytest.raises(psycopg.Error,match="sealed"): g.compile_pruning_plan(p)
    g.seal()
    assert g.apply_pruning_plan(plan())["rule_count"] == 0
    with pytest.raises(psycopg.Error,match="init_effective_sets"): g.compile_pruning_plan(p)
    with pytest.raises(psycopg.Error,match="init_effective_sets"): g.apply_pruning_plan(p)
    g.init_effective_sets()
    other, _, oo, oq = ready(factory)
    foreign_rule = rule(other,oq,oo,remove_columns=["id"])
    with pytest.raises(psycopg.Error): g.apply_pruning_plan(plan(foreign_rule))
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db2:
        foreign = PhysicalGraph(db2,g.transaction_id,create=False)
        with pytest.raises(psycopg.Error,match="another session"): foreign.apply_pruning_plan(p)


@pytest.mark.parametrize("output", [None, [], "not JSON", "```json\n{}\n```", '{"version":1,"version":2,"rules":[]}',
                                  '{"version":1,"rules":[],"x":NaN}', {"version":True,"rules":[]},
                                  {"version":1,"rules":[{"sql":"DROP TABLE t"}]}])
def test_p11_bad_model_output_never_applies(factory, output):
    g, _, _, _ = ready(factory)
    original = masks(g)
    calls = []
    real_call = g.call
    def observed(op, **payload):
        calls.append(op)
        return real_call(op,**payload)
    g.call = observed
    with pytest.raises((ValueError,TypeError,psycopg.Error)):
        generate_and_apply_pruning(g,"task",lambda _: output)
    assert "apply_pruning_plan" not in calls
    assert masks(g) == original


def test_p11_failure_preserves_previous_state_and_context_limit(factory,db):
    g, table, oid, q = ready(factory)
    p = plan(rule(g,q,oid,remove_columns=["c1"]))
    g.apply_pruning_plan(p)
    before = masks(g)
    def fail(_): raise RuntimeError("model failed")
    with pytest.raises(RuntimeError): generate_and_apply_pruning(g,"task",fail)
    assert masks(g) == before  # Not falsely restored to full.
    with pytest.raises(ValueError,match="limit"): build_pruning_context(g,"task",max_bytes=5)
    db.execute(f"UPDATE {table} SET c1=123456 WHERE id=1")
    saved = build_pruning_context(g,"actual constraints")
    assert saved["sql"][0]["record"]["result_ref"][0]["c1"] == 1
    result = generate_and_apply_pruning(g,"task",lambda _: p)
    assert result["applied"]["summary"]["removed_count"] == 0
    with pytest.raises(ValueError,match="one accepted"):
        generate_and_apply_pruning(g,"task",lambda _: plan())


def test_randomized_batches_match_collection_reference(factory):
    g, _, oid, q = ready(factory,rows=7,columns=4)
    data = {n["id"]:n["record"] for n in g.snapshot()["nodes"] if n["kind"] == "Data"}
    rng = random.Random(20261209)
    edges = flows(g)
    expected = {e["id"]:set(e["data_set"]["data_nodes"]) for e in edges}
    for _ in range(20):
        rules = []
        for _ in range(3):
            e = rng.choice(edges)
            rows = rng.sample(range(1,8),rng.randrange(1,4))
            cols = rng.sample(["id","c1","c2","c3"],rng.randrange(5))
            mode = rng.choice(["listed","except"])
            rules.append(rule(g,q,oid,target=e["dst"],remove_rows=dict(mode=mode,row_ids=[{"id":i} for i in rows]),remove_columns=cols))
            expected[e["id"]] -= {n for n in e["data_set"]["data_nodes"] if
                                  ((data[n]["row_id"]["id"] in rows) if mode=="listed" else (data[n]["row_id"]["id"] not in rows))
                                  or data[n]["column_id"] in cols}
        g.apply_pruning_plan(plan(*rules))
        assert {k:set(v["data_nodes"]) for k,v in masks(g).items()} == expected


def test_size_limits_do_not_apply_or_truncate(factory):
    g, _, oid, q = ready(factory)
    before = masks(g)
    with pytest.raises(ValueError,match="limit"):
        generate_and_apply_pruning(g,"task",lambda _: " "*(1024*1024+1))
    oversized = plan(rule(g,q,oid,remove_rows=dict(mode="listed",row_ids=[{"id":"x"*(1024*1024)}])))
    with pytest.raises(psycopg.Error,match="exceeds"):
        g.apply_pruning_plan(oversized)
    assert masks(g) == before
