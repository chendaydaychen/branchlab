"""Task 05: ordinary-role real C integration; Decimal is only a test oracle."""
from copy import deepcopy
from decimal import Decimal, localcontext
import json
import os
import random
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.physical_graph import PhysicalGraph
from branchlab.semantic import build_semantic_context, generate_semantic_plan, generate_and_install_semantic_nodes
from examples.semantic_nodes import run as order_example
from test_effective_data_sets import db, factory, flows


def ref(name="x"):
    return {"ref": name}


def const(value):
    return {"const": {"type": "numeric", "value": str(value)}}


def op(name, *args):
    return {"op": name, "args": list(args)}


def plan(rule):
    return dict(version=1, rules=[rule])


def values(**kwargs):
    return {k: {"type": "numeric", "value": str(v)} for k, v in kwargs.items()}


def ready(factory, *, internal=False, columns=5):
    g, table, oid, q = factory(columns=columns)
    g.seal(); g.init_effective_sets(); g.build_core_graph([q] if internal else [])
    target = flows(g, q)[0]["dst"]
    rule = dict(rule_id="S1", protected_result=target, bindings=[dict(
        name="x", source_sql_id=q, table_id=oid, row_id={"id": 1}, column_id="c1")],
        predicate=op("le", ref(), const(10)))
    return g, table, rule


def state(g):
    return (g.snapshot(), g.core_graph(), g.effective_read_set(),
            [g.effective_set(e["id"]) for e in flows(g)])


def evaluate(g, **inputs):
    return g.evaluate_semantic_node(1, mode="supplied", values=values(**inputs))


def test_s01_context_lifecycle_and_saved_evidence(factory, db):
    g, table, _, q = factory()
    with pytest.raises(psycopg.Error, match="sealed"): g.call("get_semantic_context")
    g.seal()
    with pytest.raises(psycopg.Error, match="frozen G1"): g.call("get_semantic_context")
    g.init_effective_sets(); g.build_core_graph([q])
    context = build_semantic_context(g, "actual constraints")
    assert context["execution"]["sql"][0]["record"]["result_ref"]
    assert context["binding_candidates"]
    assert all("data_node_id" not in c for c in context["binding_candidates"])
    db.execute(f"UPDATE {table} SET c1=999")
    assert build_semantic_context(g, "actual constraints") == context
    db.execute(f"DROP TABLE {table}")
    assert build_semantic_context(g, "actual constraints") == context
    c=next(c for c in context["binding_candidates"] if c["column_id"]=="c1" and c["row_id"]=={"id":1})
    binding={k:c[k] for k in ["source_sql_id","table_id","row_id","column_id"]}
    binding["name"]="x"
    rule=dict(rule_id="S1",protected_result=c["protected_result"],bindings=[binding],predicate=op("le",ref(),const(10)))
    assert g.install_semantic_nodes(plan(rule))["rule_count"]==1
    assert g.evaluate_semantic_node(1)["result"]=="TRUE"
    with pytest.raises(ValueError, match="no truncation"):
        build_semantic_context(g, "actual constraints", max_bytes=5)
    with pytest.raises(psycopg.Error): g.call("get_semantic_context", extra=True)


def test_s01_native_context_size_limit(factory):
    g, _, _, q=factory(consumers=0)
    g.call("llm",event="large",context="actual output",inputs=[q],output={"evidence":"x"*(1024*1024)})
    g.seal(); g.init_effective_sets(); g.build_core_graph([q])
    with pytest.raises(psycopg.Error,match="exceeds"): g.call("get_semantic_context")


def test_s02_s03_real_order(db):
    result = order_example(db)
    assert result["unchanged"]
    assert [r["result"] for r in result["historical"]] == ["TRUE"] * 3
    assert [r["result"] for r in result["supplied"]] == ["TRUE", "FALSE", "TRUE", "FALSE", "TRUE", "FALSE", "UNKNOWN"]
    nodes = result["installed"]["nodes"]
    assert [len(n["covered_routes"]) for n in nodes] == [1, 1, 2]
    assert len({b["source_sql_id"] for b in nodes[2]["bindings"]}) == 2
    assert [b["historical_value"] for n in nodes for b in n["bindings"]] == ["8000", "128", "15", "30"]
    assert all(b["historical_version_ref"] for n in nodes for b in n["bindings"])
    for n in nodes:
        for r in n["covered_routes"]:
            assert any(all(actual[k] == v for k, v in r.items()) for actual in result["original_routes_after_install"])


@pytest.mark.parametrize("value,expected", [(0,"TRUE"),(10,"TRUE"),(11,"FALSE"),(-3,"TRUE"),
    ("1.0","TRUE"),("2147483647","FALSE"),("-2147483648","TRUE"),
    ("2147483648","UNKNOWN"),("-2147483649","UNKNOWN"),("1.1","UNKNOWN")])
def test_s03_integer_frames(factory, value, expected):
    g, _, rule = ready(factory)
    g.install_semantic_nodes(plan(rule))
    assert evaluate(g, x=value)["result"] == expected


@pytest.fixture
def typed(db, factory):
    # Use the fixture's owned schema and graph cleanup, but genuine typed traces.
    g, table, _, _ = factory(consumers=0)
    db.execute(f"DROP TABLE {table}")
    db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,s smallint,i int,b bigint,n numeric,f double precision,z numeric)")
    db.execute(f"INSERT INTO {table} VALUES(1,1,1,9007199254740993,0.1,1.5,NULL)")
    # Existing registered signature must not be reused for a replaced relation.
    oid = g.register(table)["registered"]
    q = g.read("typed", table)
    target = g.invoke_llm("typed_llm", lambda _: {}, "numeric", inputs=[q])
    g.seal(); g.init_effective_sets(); g.build_core_graph([q])
    def rule(column="n", predicate=None):
        return dict(rule_id="S1", protected_result=target, bindings=[dict(name="x", source_sql_id=q,
            table_id=oid, row_id={"id": 1}, column_id=column)],
            predicate=predicate or op("le", ref(), const("10000000000000000")))
    return g, table, rule


def test_s04_exact_decimal_and_big_integer(typed):
    g, table, rule = typed
    r = rule("b", op("eq", ref(), const("9007199254740993")))
    compiled = g.compile_semantic_plan(plan(r))
    assert compiled["rules"][0]["bindings"][0]["historical_value"] == "9007199254740993"
    candidates = g.call("get_semantic_context")["binding_candidates"]
    assert next(c for c in candidates if c["column_id"] == "b")["historical_numeric"] == "9007199254740993"
    r["rule_id"] = "S2"
    n = rule("n", op("eq", op("add", ref(), const("0.2")), const("0.3")))
    n["rule_id"] = "S1"
    g.install_semantic_nodes(dict(version=1, rules=[r, n]))
    assert evaluate(g, x="9007199254740992")["result"] == "FALSE"
    assert evaluate(g, x="9223372036854775807")["result"] == "FALSE"
    assert evaluate(g, x="9223372036854775808")["result"] == "UNKNOWN"
    assert g.evaluate_semantic_node(2)["result"] == "TRUE"
    assert g.evaluate_semantic_node(2, mode="supplied", values=values(x="0.10000000000000000000000000000001"))["result"] == "FALSE"


@pytest.mark.parametrize("column,good,bad", [("s", "-32768", "32768"), ("s", "32767", "-32769"),
    ("b", "-9223372036854775808", "-9223372036854775809")])
def test_s04_type_bounds(typed, column, good, bad):
    g, _, rule = typed
    g.install_semantic_nodes(plan(rule(column)))
    assert evaluate(g, x=good)["result"] != "UNKNOWN"
    assert evaluate(g, x=bad)["result"] == "UNKNOWN"


@pytest.mark.parametrize("entry", [None, {}, {"type":"numeric"}, {"type":"numeric","value":None},
    {"type":"float","value":"1"}, {"type":"numeric","value":1},
    *[{"type":"numeric","value":s} for s in ["NaN","Infinity","1e2","+1"," 1","1.",".1","9"*129,"0."+"1"*33]]])
def test_s05_unknown_inputs(factory, entry):
    g, _, rule = ready(factory)
    g.install_semantic_nodes(plan(rule))
    assert g.evaluate_semantic_node(1, mode="supplied", values={"x": entry})["result"] == "UNKNOWN"
    assert g.evaluate_semantic_node(1, mode="supplied", values={})["reason"] == "missing_input"


def test_s05_full_input_policy_and_protocol_errors(factory):
    g, _, rule = ready(factory)
    b = deepcopy(rule["bindings"][0]); b.update(name="y", column_id="c2")
    rule["bindings"].append(b)
    rule["predicate"] = op("or", op("lt", ref(), const(10)), op("lt", ref("y"), const(10)))
    g.install_semantic_nodes(plan(rule))
    assert evaluate(g, x=1)["result"] == "UNKNOWN"
    assert evaluate(g, x=1, y=100)["result"] == "TRUE"
    for frame in [dict(x=1), dict(x={"type":"numeric","value":"1","extra":1}), values(x=1,y=1,z=1), []]:
        with pytest.raises(psycopg.Error): g.evaluate_semantic_node(1, mode="supplied", values=frame)
    for kwargs in [dict(svn_id=999), dict(svn_id=1,mode="current"), dict(svn_id=1,mode="historical",values={})]:
        with pytest.raises(psycopg.Error): g.evaluate_semantic_node(**kwargs)


def test_s05_intermediate_bounds(typed):
    g, _, rule = typed
    r = rule("n", op("eq", op("add", ref(), ref()), op("add", ref(), ref())))
    g.install_semantic_nodes(plan(r))
    assert evaluate(g, x="9"*128)["reason"] == "intermediate_out_of_range"


@pytest.mark.parametrize("predicate", [ref(), const(1), {"ref":"missing"}, {"ref":"x","op":"le"},
    op("div",ref(),const(2)), op("le",ref()), op("le",ref(),const(2),const(3)),
    op("and",ref(),const(1)), op("not",ref()), {"op":"le","args":[ref(),const(1)],"sql":"DROP TABLE x"},
    op("eq",ref(),{"const":{"type":"float","value":"1"}}),
    *[op("eq",ref(),const(s)) for s in ["NaN","1e0","9"*129,"0."+"1"*33]]])
def test_s06_invalid_ast(factory, predicate):
    g, _, rule = ready(factory)
    rule["predicate"] = predicate
    with pytest.raises(psycopg.Error): g.install_semantic_nodes(plan(rule))
    assert not g.semantic_nodes()["installed"]


def test_s06_limits_names_and_unused(factory):
    g, _, rule = ready(factory)
    bad = []
    for name in ["", "a"*65, "1a", "a,b", "中文"]:
        r=deepcopy(rule); r["rule_id"]=name; bad.append(plan(r))
    r=deepcopy(rule); r["bindings"]*=2; bad.append(plan(r))
    r=deepcopy(rule); b=deepcopy(r["bindings"][0]); b.update(name="alias"); r["bindings"].append(b); bad.append(plan(r))
    r=deepcopy(rule); b=deepcopy(r["bindings"][0]); b.update(name="unused",column_id="c2"); r["bindings"].append(b); bad.append(plan(r))
    r=deepcopy(rule); r["bindings"]*=33; bad.append(plan(r))
    bad.extend([dict(version=1,rules=[rule]*2), dict(version=1,rules=[rule]*257), dict(version=2,rules=[]),
                dict(version=1,rules=[],extra=True)])
    r=deepcopy(rule)
    for _ in range(15): r["predicate"]=op("not",r["predicate"])
    bad.append(plan(r))
    r=deepcopy(rule)
    for _ in range(7): r["predicate"]=op("and",r["predicate"],deepcopy(r["predicate"]))
    bad.append(plan(r))
    r=deepcopy(rule); r["bindings"][0]["column_id"]="x"*(1024*1024); bad.append(plan(r))
    for p in bad:
        with pytest.raises(psycopg.Error): g.compile_semantic_plan(p)
    assert not g.semantic_nodes()["installed"]


def test_s06_accepted_limit_boundaries(factory):
    g, _, rule=ready(factory, columns=33)
    r=deepcopy(rule)
    for _ in range(14): r["predicate"]=op("not",r["predicate"])
    assert g.compile_semantic_plan(plan(r))["rule_count"]==1  # depth 16
    level=[op("gt",ref(),const(10)) for _ in range(64)]
    while len(level)>1: level=[op("and",level[i],level[i+1]) for i in range(0,len(level),2)]
    r["predicate"]=op("not",level[0])  # exactly 256 typed AST nodes
    assert g.compile_semantic_plan(plan(r))["rule_count"]==1
    r["bindings"]=[]; level=[]
    for i in range(1,33):
        b=deepcopy(rule["bindings"][0]); b.update(name=f"b{i}",column_id=f"c{i}"); r["bindings"].append(b)
        level.append(op("le",ref(f"b{i}"),const(10)))
    while len(level)>1: level=[op("and",level[i],level[i+1]) for i in range(0,len(level),2)]
    r["predicate"]=level[0]
    assert len(g.compile_semantic_plan(plan(r))["rules"][0]["bindings"])==32
    all_rules=[]
    for i in range(256):
        r=deepcopy(rule); r["rule_id"]=f"R{i}"; all_rules.append(r)
    assert g.install_semantic_nodes(dict(version=1,rules=all_rules))["rule_count"]==256


@pytest.mark.parametrize("raw", ['{"version":1,"version":1,"rules":[]}', '{"version":1,"rules":NaN}',
    '```json\n{"version":1,"rules":[]}\n```', '{"version":1,"rules":[],"extra":1}', [],
    {"version":True,"rules":[]}])
def test_s06_strict_model_transport(raw):
    calls=[]
    def model(c): calls.append(c); return raw
    with pytest.raises((ValueError, TypeError)): generate_semantic_plan(model,{"task":"real"})
    assert len(calls)==1


@pytest.mark.parametrize("field,value", [("row_id",{"id":999}), ("row_id",{}), ("row_id",{"id":"1"}),
    ("row_id",{"id":1,"extra":2}), ("column_id","missing"), ("source_sql_id",999999999),
    ("table_id",999999999), ("data_node_id",1)])
def test_s07_binding_scope(factory, field, value):
    g, _, rule = ready(factory)
    rule["bindings"][0][field]=value
    with pytest.raises(psycopg.Error): g.compile_semantic_plan(plan(rule))


@pytest.mark.parametrize("column", ["f","z"])
def test_s07_unsupported_history(typed,column):
    g, _, rule=typed
    with pytest.raises(psycopg.Error): g.install_semantic_nodes(plan(rule(column)))


def test_s07_real_versions_and_composite_key(factory,db):
    g, table, oid, q= factory(consumers=0)
    db.execute(f"UPDATE {table} SET c1=7 WHERE id=1")
    newer=g.read("newer",table)
    target=g.invoke_llm("both",lambda _: {},"both snapshots",inputs=[q,newer])
    compound=table.rsplit(".",1)[0]+".compound"
    db.execute(f"CREATE TABLE {compound}(tenant text,id int,v numeric,PRIMARY KEY(tenant,id)); INSERT INTO {compound} VALUES('a',1,0.1)")
    coid=g.register(compound)["registered"]; cq=g.read("composite",compound)
    ct=g.invoke_llm("composite_llm",lambda _: {},"composite",inputs=[cq])
    g.seal(); g.init_effective_sets(); g.build_core_graph([q,newer,cq])
    def r(name,source,table_id,key,column,target_id):
        return dict(rule_id=name,protected_result=target_id,bindings=[dict(name="x",source_sql_id=source,
            table_id=table_id,row_id=key,column_id=column)],predicate=op("le",ref(),const(10)))
    old=r("old",q,oid,{"id":1},"c1",target)
    new=r("new",newer,oid,{"id":1},"c1",target)
    comp=r("compound",cq,coid,{"tenant":"a","id":1},"v",ct)
    installed=g.install_semantic_nodes(dict(version=1,rules=[old,new,comp]))
    a,b=[n["bindings"][0] for n in installed["nodes"][:2]]
    assert a["data_node_id"]!=b["data_node_id"] and a["historical_version_ref"]!=b["historical_version_ref"]
    assert (a["historical_value"],b["historical_value"])==("1","7")
    comp["bindings"][0]["row_id"]={"id":1}
    with pytest.raises(psycopg.Error): g.compile_semantic_plan(plan(comp))


def test_s07_self_produced_rejected(factory):
    g, table, oid, _=factory(consumers=0)
    writer=g.insert("writer",table,{"id":3,"c1":42})
    q=g.read("read_own",table,filter={"id":3})
    target=g.invoke_llm("own_llm",lambda _: {},"own",inputs=[q])
    g.seal(); g.init_effective_sets(); g.build_core_graph()
    rule=dict(rule_id="S1",protected_result=target,bindings=[dict(name="x",source_sql_id=q,
        table_id=oid,row_id={"id":3},column_id="c1")],predicate=op("le",ref(),const(100)))
    with pytest.raises(psycopg.Error,match="self-produced"): g.compile_semantic_plan(plan(rule))


def test_s08_historical_unknown_rejects_entire_batch(typed):
    g, _, rule=typed
    unknown=rule("n",op("eq",op("add",ref(),const("9"*128)),const(1)))
    unknown["rule_id"]="unknown"
    # Historical 0.1 + a 128-digit integer needs 129 digits including scale.
    with pytest.raises(psycopg.Error,match="historical predicate"):
        g.install_semantic_nodes(dict(version=1,rules=[rule(),unknown]))
    assert not g.semantic_nodes()["installed"]


def test_s07_pruned_consumer_and_cross_graph(factory):
    g, _, oid, q = factory()
    g.seal(); g.init_effective_sets()
    edges=flows(g,q)
    g.remove_from_edge(edges[0]["id"],selector=dict(kind="columns",table_id=oid,column_ids=["c1"]))
    g.build_core_graph()  # Required direct reads remain, but do not authorize binding.
    rule=dict(rule_id="S1",protected_result=edges[0]["dst"],bindings=[dict(name="x",source_sql_id=q,
        table_id=oid,row_id={"id":1},column_id="c1")],predicate=op("le",ref(),const(10)))
    with pytest.raises(psycopg.Error,match="pruned"): g.compile_semantic_plan(plan(rule))
    rule["protected_result"]=edges[1]["dst"]
    assert g.compile_semantic_plan(plan(rule))["rule_count"]==1
    other, _, foreign=ready(factory)
    rule["bindings"][0]["source_sql_id"]=foreign["bindings"][0]["source_sql_id"]
    with pytest.raises(psycopg.Error): g.compile_semantic_plan(plan(rule))
    rule["protected_result"]=q
    with pytest.raises(psycopg.Error): g.compile_semantic_plan(plan(rule))


def test_s08_overlap_required_routes_false_history_and_no_side_effects(factory,db):
    g, table, rule=ready(factory)
    before=state(g); rows=db.execute(f"TABLE {table}").fetchall()
    false=deepcopy(rule); false["predicate"]=op("gt",ref(),const(10))
    with pytest.raises(psycopg.Error,match="historical predicate"): g.install_semantic_nodes(plan(false))
    second=deepcopy(rule); second["rule_id"]="S2"
    p=dict(version=1,rules=[rule,second])
    installed=g.install_semantic_nodes(p)
    assert installed["nodes"][0]["covered_routes"]==installed["nodes"][1]["covered_routes"]
    node=installed["nodes"][0]["bindings"][0]["data_node_id"]
    routes=g.affected_routes([node])
    assert {r["route_type"] for r in routes}=={"MASKED_DATA_FLOW","REQUIRED_READ"}
    assert len([r for r in routes if r["route_type"]=="MASKED_DATA_FLOW"])==2
    for v in [0,11]: evaluate(g,x=v)
    assert state(g)==before and db.execute(f"TABLE {table}").fetchall()==rows
    assert g.affected_routes([node])==routes


def test_s09_immutability_and_empty_plan(factory):
    g, _, rule=ready(factory)
    p=plan(rule)
    compiled=g.compile_semantic_plan(p)
    assert "svn_id" not in compiled["rules"][0]
    assert not g.semantic_nodes()["installed"]
    first=g.install_semantic_nodes(p)
    assert g.install_semantic_nodes(deepcopy(p))==first==g.semantic_nodes()
    r=deepcopy(rule); r["rule_id"]="replacement"
    with pytest.raises(psycopg.Error,match="immutable"): g.install_semantic_nodes(plan(r))
    with pytest.raises(psycopg.Error): g.call("install_semantic_nodes",plan=p,compiled=compiled)
    empty, _, _=ready(factory)
    assert empty.install_semantic_nodes(dict(version=1,rules=[]))==dict(installed=True,rule_count=0,nodes=[])
    assert empty.install_semantic_nodes(dict(version=1,rules=[]))["installed"]
    with pytest.raises(psycopg.Error): empty.install_semantic_nodes(p)


def test_s10_atomicity_transactions_acl_and_session(factory,db):
    g, _, rule=ready(factory)
    bad=deepcopy(rule); bad["rule_id"]="bad"; bad["predicate"]=op("div",ref(),const(1))
    with pytest.raises(psycopg.Error): g.install_semantic_nodes(dict(version=1,rules=[rule,bad]))
    assert not g.semantic_nodes()["installed"]
    db.execute("BEGIN")
    g.install_semantic_nodes(plan(rule))
    db.execute("ROLLBACK")
    assert not g.semantic_nodes()["installed"]
    db.execute("BEGIN; SAVEPOINT semantic_install")
    g.install_semantic_nodes(plan(rule))
    db.execute("ROLLBACK TO SAVEPOINT semantic_install; COMMIT")
    assert not g.semantic_nodes()["installed"]
    db.execute("BEGIN"); g.install_semantic_nodes(plan(rule)); db.execute("COMMIT")
    assert g.evaluate_semantic_node(1)["result"]=="TRUE"
    for name in ["semantic_plans","semantic_nodes"]:
        with pytest.raises(psycopg.errors.InsufficientPrivilege): db.execute(f"SELECT * FROM branchlab_g0.{name}")
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db2:
        clone=PhysicalGraph(db2,g.transaction_id,create=False)
        with pytest.raises(psycopg.Error,match="another session"): clone.evaluate_semantic_node(1)


def test_s10_failure_injection_and_release(factory):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for scoped fault injection")
    g, _, rule=ready(factory)
    r=deepcopy(rule); r["rule_id"]="S2"
    schema="svn_fault_"+uuid4().hex
    with psycopg.connect(dsn,autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        admin.execute(f"CREATE FUNCTION {schema}.fail() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                      f"IF NEW.graph='{g.transaction_id}' AND NEW.svn_id=2 THEN RAISE EXCEPTION 'svn injected failure'; END IF; RETURN NEW; END $$")
        admin.execute(f"CREATE TRIGGER {schema} AFTER INSERT ON branchlab_g0.semantic_nodes FOR EACH ROW EXECUTE FUNCTION {schema}.fail()")
        try:
            with pytest.raises(psycopg.Error,match="injected"): g.install_semantic_nodes(dict(version=1,rules=[rule,r]))
            assert not g.semantic_nodes()["installed"]
            for name in ["semantic_nodes","semantic_plans"]:
                assert admin.execute(f"SELECT count(*) FROM branchlab_g0.{name} WHERE graph=%s",(g.transaction_id,)).fetchone()[0]==0
        finally:
            admin.execute(f"DROP TRIGGER {schema} ON branchlab_g0.semantic_nodes; DROP SCHEMA {schema} CASCADE")
        g.install_semantic_nodes(plan(rule)); g.release()
        for name in ["semantic_nodes","semantic_plans"]:
            assert admin.execute(f"SELECT count(*) FROM branchlab_g0.{name} WHERE graph=%s",(g.transaction_id,)).fetchone()[0]==0


def test_s12_seeded_decimal_ast_oracle(typed):
    g, _, rule=typed
    rng=random.Random(20261210)
    def numeric(depth):
        if depth==0 or rng.random()<.35:
            return (ref(),lambda x:x) if rng.random()<.5 else literal()
        a,fa=numeric(depth-1); b,fb=numeric(depth-1); add=rng.choice([True,False])
        return op("add" if add else "sub",a,b),lambda x:fa(x)+fb(x) if add else fa(x)-fb(x)
    def literal():
        v=Decimal(rng.randint(-50,50))/10
        return const(v),lambda _:v
    def boolean(depth):
        if depth==0:
            a,fa=numeric(2); b,fb=numeric(2); name=rng.choice(["le","lt","ge","gt","eq","ne"])
            return op(name,a,b),lambda x: {"le":fa(x)<=fb(x),"lt":fa(x)<fb(x),"ge":fa(x)>=fb(x),
                "gt":fa(x)>fb(x),"eq":fa(x)==fb(x),"ne":fa(x)!=fb(x)}[name]
        a,fa=boolean(depth-1)
        if rng.random()<.3: return op("not",a),lambda x:not fa(x)
        b,fb=boolean(depth-1); is_and=rng.choice([True,False])
        return op("and" if is_and else "or",a,b),lambda x:fa(x) and fb(x) if is_and else fa(x) or fb(x)
    rules=[]; oracles=[]
    for i in range(24):
        ast,oracle=boolean(2)
        # Force a reference and historical truth without hiding input validation.
        ast=op("and",op("eq",ref(),ref()),ast)
        if not oracle(Decimal("0.1")):
            ast=op("not",ast); original=oracle; oracle=lambda x,f=original:not f(x)
        r=rule("n",ast); r["rule_id"]=f"R{i}"; rules.append(r); oracles.append(oracle)
    g.install_semantic_nodes(dict(version=1,rules=rules))
    with localcontext() as ctx:
        ctx.prec=160
        for _ in range(12):
            value=Decimal(rng.randint(-10000,10000))/100
            for i,oracle in enumerate(oracles,1):
                actual=g.evaluate_semantic_node(i,mode="supplied",values=values(x=value))
                assert actual["result"]==("TRUE" if oracle(value) else "FALSE")


def test_s12_upgrade_12_preserves_frozen_graph(db):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for isolated upgrade")
    name="svn_upgrade_"+uuid4().hex
    login=db.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(dsn,autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(sql.Identifier(name)))
        try:
            control.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(sql.Identifier(name),sql.Identifier(login)))
            with psycopg.connect(make_conninfo(dsn,dbname=name),autocommit=True) as admin, \
                 psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"],dbname=name),autocommit=True) as normal:
                admin.execute("CREATE EXTENSION branchlab_g0 VERSION '1.2'")
                normal.execute("CREATE SCHEMA demo; CREATE TABLE demo.t(id int PRIMARY KEY,c1 int); INSERT INTO demo.t VALUES(1,1)")
                g=PhysicalGraph(normal,uuid4().hex); oid=g.register("demo.t")["registered"]
                q=g.read("q","demo.t"); target=g.invoke_llm("l",lambda _: {},"task",inputs=[q])
                g.seal(); g.init_effective_sets(); g.build_core_graph([q]); before=state(g)
                with pytest.raises(psycopg.Error,match="upgrade"): g.semantic_nodes()
                admin.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.3'")
                assert state(g)==before and not g.semantic_nodes()["installed"]
                rule=dict(rule_id="S1",protected_result=target,bindings=[dict(name="x",source_sql_id=q,
                    table_id=oid,row_id={"id":1},column_id="c1")],predicate=op("le",ref(),const(10)))
                g.install_semantic_nodes(plan(rule))
                assert state(g)==before and g.evaluate_semantic_node(1)["result"]=="TRUE"
                g.release()
        finally:
            control.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
