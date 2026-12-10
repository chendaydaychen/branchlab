"""V01--V12: real commits in two PostgreSQL connections, not supplied evidence."""
from copy import deepcopy
from decimal import Decimal
import os
import random
import threading
import time
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
import pytest

from branchlab.physical_graph import PhysicalGraph
from test_effective_data_sets import db, factory, flows
from test_semantic_nodes import ready, plan, op, ref, const, state


@pytest.fixture
def concurrent():
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as connection:
        yield connection


def finish(g):
    g.build_semantic_graph()
    g.db.commit()  # Caller explicitly commits the original graph and real writes.


def prepared(factory, *, overlap=1, internal=True):
    g,table,rule=ready(factory,internal=internal)
    rules=[]
    for i in range(overlap):
        r=deepcopy(rule); r["rule_id"]=f"S{i+1}"; rules.append(r)
    g.install_semantic_nodes(dict(version=1,rules=rules)); finish(g)
    node=g.semantic_nodes()["nodes"][0]["bindings"][0]["data_node_id"]
    return g,table,node,rules


def validate(g):
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    try:
        return g.validate_conflicts()
    finally:
        g.db.execute("ROLLBACK")


def test_v01_contract_and_no_external_evidence(factory):
    g,_,_,_=prepared(factory)
    with pytest.raises(psycopg.Error,match="REPEATABLE READ"): g.validate_conflicts()
    for begin in ["BEGIN", "BEGIN ISOLATION LEVEL SERIALIZABLE", "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"]:
        g.db.execute(begin)
        try:
            with pytest.raises(psycopg.Error): g.validate_conflicts()
        finally: g.db.execute("ROLLBACK")
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    try:
        from examples.conflict_validation import run
        with pytest.raises(ValueError,match="idle autocommit"):
            run(g.db)  # Example must never commit this caller-owned transaction.
        for key,value in [("values",{}),("data_node_ids",[]),("validation_results",[]),("snapshot","x")]:
            g.db.execute("SAVEPOINT bad_request")
            with pytest.raises(psycopg.Error): g.call("validate_conflicts",**{key:value})
            g.db.execute("ROLLBACK TO SAVEPOINT bad_request")
    finally: g.db.execute("ROLLBACK")
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as other:
        other.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(psycopg.Error,match="another session"):
            PhysicalGraph(other,g.transaction_id,create=False).validate_conflicts()
        other.execute("ROLLBACK")


def test_v01_requires_committed_g2(factory):
    g,_,rule=ready(factory,internal=True)
    g.install_semantic_nodes(plan(rule))
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    try:
        with pytest.raises(psycopg.Error,match="committed G2"): g.validate_conflicts()
    finally: g.db.execute("ROLLBACK")
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    g.build_semantic_graph()
    with pytest.raises(psycopg.Error,match="committed G2"): g.validate_conflicts()
    g.db.execute("ROLLBACK")
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ; SAVEPOINT build_g2")
    g.build_semantic_graph()
    g.db.execute("RELEASE SAVEPOINT build_g2")
    with pytest.raises(psycopg.Error,match="committed G2"): g.validate_conflicts()
    g.db.execute("ROLLBACK")
    finish(g)
    assert validate(g)["stats"]["evaluated_svn_count"]==0


def test_v02_no_change_and_no_cached_true(factory):
    g,_,_,_=prepared(factory)
    before=(state(g),g.semantic_nodes(),g.semantic_graph())
    first=validate(g); second=validate(g)
    assert first["validation_id"]!=second["validation_id"]
    assert first["input_source"]=="current_database_snapshot" and first["authoritative_for_commit"] is False
    assert first["snapshot_scope"]=="repeatable_read_transaction"
    assert first["version_changes"]==first["changed_data_node_ids"]==first["unverifiable_data_node_ids"]==[]
    assert first["semantic_results"]==[] and first["stats"]["not_evaluated_svn_count"]==1
    assert first["stats"]["original_read_data_node_count"]==10
    assert all(c["status"]=="MEMBERSHIP_UNCHANGED" for c in first["logical_checks"])
    assert (state(g),g.semantic_nodes(),g.semantic_graph())==before


@pytest.mark.parametrize("expression,expected,svns", [("c2=99",1,0),("c1=9",1,1),("c1=11",1,1),
    ("c1=10",1,1),("c1=c1",0,0),("c1=9,c2=99",2,1)])
def test_v03_version_and_cell_deltas(factory,concurrent,expression,expected,svns):
    g,table,_,_=prepared(factory)
    # Entire ERS is active here; c2 changes are residual, not pruned.
    concurrent.execute(f"UPDATE {table} SET {expression} WHERE id=1")
    r=validate(g)
    assert len(r["version_changes"])==1 and r["version_changes"][0]["token_changed"]
    assert len(r["changed_data_node_ids"])==expected
    assert r["stats"]["evaluated_svn_count"]==svns
    if svns:
        assert r["semantic_results"][0]["result"]==("FALSE" if expression=="c1=11" else "TRUE")


def test_v03_pruned_changes_and_same_row_version_evidence(factory,concurrent):
    g,table,oid,q=factory()
    g.seal(); g.init_effective_sets()
    for edge in flows(g):
        g.remove_from_edge(edge["id"],selector=dict(kind="columns",table_id=oid,column_ids=["c2","c3","c4"]))
    g.build_core_graph([q]); g.install_semantic_nodes(dict(version=1,rules=[])); finish(g)
    concurrent.execute(f"UPDATE {table} SET c2=99 WHERE id=1")
    r=validate(g)
    assert len(r["version_changes"])==1 and len(r["pruned_changed_data_node_ids"])==1
    assert r["effective_changed_data_node_ids"]==r["trigger_ids"]==[]
    assert r["stats"]["evaluated_svn_count"]==0


@pytest.fixture
def cross_graph(db,factory):
    g,table,oid,q=factory(consumers=0)
    second=table.rsplit(".",1)[0]+".capacity"
    db.execute(f"CREATE TABLE {second}(id int PRIMARY KEY,n numeric); INSERT INTO {second} VALUES(1,30)")
    oid2=g.register(second)["registered"]; q2=g.read("capacity",second)
    target=g.invoke_llm("both",lambda _: {},"same validation snapshot",inputs=[q,q2])
    g.seal(); g.init_effective_sets(); g.build_core_graph([q,q2])
    rule=dict(rule_id="S3",protected_result=target,bindings=[
        dict(name="weight",source_sql_id=q,table_id=oid,row_id={"id":1},column_id="c1"),
        dict(name="capacity",source_sql_id=q2,table_id=oid2,row_id={"id":1},column_id="n")],
        predicate=op("le",ref("weight"),ref("capacity")))
    g.install_semantic_nodes(plan(rule)); finish(g)
    return g,table,second


@pytest.mark.parametrize("weight,capacity,wanted",[(20,25,"TRUE"),(35,25,"FALSE"),(30,30,"TRUE")])
def test_v04_cross_sql_complete_frame_once(cross_graph,concurrent,weight,capacity,wanted):
    g,table,second=cross_graph
    with concurrent.transaction():
        concurrent.execute(f"UPDATE {table} SET c1=%s WHERE id=1",(weight,))
        concurrent.execute(f"UPDATE {second} SET n=%s WHERE id=1",(capacity,))
    r=validate(g)
    assert r["stats"]["evaluated_svn_count"]==1
    assert r["semantic_results"][0]["result"]==wanted
    bindings=r["semantic_results"][0]["binding_observations"]
    assert [b["current_value"] for b in bindings]==[weight,capacity]
    assert len(r["physical_routes"]["guarded_routes"])==(1 if capacity==30 else 2)


def test_v04_unchanged_binding_still_observed_and_rounds_not_reused(cross_graph,concurrent):
    g,table,second=cross_graph
    concurrent.execute(f"UPDATE {table} SET c1=20 WHERE id=1")
    r=validate(g)
    b=r["semantic_results"][0]["binding_observations"]
    assert b[1]["current_value"]==30 and b[1]["status"]=="PRESENT"
    concurrent.execute(f"UPDATE {second} SET n=10 WHERE id=1")
    second_round=validate(g)
    assert second_round["semantic_results"][0]["result"]=="FALSE"
    assert second_round["validation_id"]!=r["validation_id"]


def test_v05_overlap_residual_and_unrelated_svn(factory,concurrent):
    g,table,rule=ready(factory,internal=True)
    second=deepcopy(rule); second["rule_id"]="S2"; second["predicate"]=op("le",ref(),const(5))
    unrelated=deepcopy(rule); unrelated["rule_id"]="S3"; unrelated["bindings"][0]["column_id"]="c2"
    g.install_semantic_nodes(dict(version=1,rules=[rule,second,unrelated])); finish(g)
    concurrent.execute(f"UPDATE {table} SET c1=9 WHERE id=1")
    r=validate(g)
    assert r["affected_svn_ids"]==[1,2] and r["stats"]["not_evaluated_svn_count"]==1
    assert [s["result"] for s in r["semantic_results"]]==["TRUE","FALSE"]
    assert r["physical_routes"]["guarded_routes"][0]["gate_state"]=="OPEN_FALSE"
    assert len(r["physical_routes"]["direct_routes"])==1


@pytest.mark.parametrize("change",["DELETE FROM {table} WHERE id=1","UPDATE {table} SET id=9 WHERE id=1", "UPDATE {table} SET c1=NULL WHERE id=1"])
def test_v06_missing_pk_and_null(factory,concurrent,change):
    g,table,node,_=prepared(factory)
    concurrent.execute(change.format(table=table))
    r=validate(g)
    assert r["semantic_results"][0]["result"]=="UNKNOWN"
    assert r["physical_routes"]["guarded_routes"][0]["gate_state"]=="OPEN_UNKNOWN"
    if "NULL" not in change:
        assert node in r["effective_unverifiable_data_node_ids"]
        assert r["logical_checks"][0]["status"]=="MEMBERSHIP_CHANGED"
    else: assert node in r["effective_changed_data_node_ids"]


def test_v07_real_history_versions_separate(factory,db,concurrent):
    g,table,oid,q=factory(consumers=0)
    concurrent.execute(f"UPDATE {table} SET c1=7 WHERE id=1")
    newer=g.read("newer",table)
    g.invoke_llm("both",lambda _: {},"two genuine historical versions",inputs=[q,newer])
    g.seal(); g.init_effective_sets(); g.build_core_graph([q,newer]); g.install_semantic_nodes(dict(version=1,rules=[])); finish(g)
    ids=g.call("find_data",table_id=oid,row_id={"id":1},column_id="c1")
    r=validate(g)
    assert len(ids)==2 and len(set(ids)&set(r["changed_data_node_ids"]))==1
    assert r["stats"]["current_row_count"]==2
    assert r["stats"]["historical_row_version_count"]==3
    assert len(r["version_changes"])==1


def test_v08_empty_and_predicate_membership(factory,db,concurrent):
    g,table,_,_=factory(consumers=0)
    q=g.read("empty_range",table,filter={"c2":1},predicates=[dict(column="c1",op="ge",value=5)])
    g.invoke_llm("consumer",lambda _: {},"actual empty result",inputs=[q])
    g.seal(); g.init_effective_sets(); g.build_core_graph([q]); g.install_semantic_nodes(dict(version=1,rules=[])); finish(g)
    base=validate(g)
    assert all(l["status"]=="MEMBERSHIP_UNCHANGED" for l in base["logical_checks"])
    concurrent.execute(f"INSERT INTO {table} VALUES(3,6,1,0,0)")
    r=validate(g)
    changed=next(l for l in r["logical_checks"] if l["sql_id"]==q)
    assert changed["added_keys"]==[{"id":3}] and changed["removed_keys"]==[]
    assert r["changed_data_node_ids"]==[] and r["logical_routes"]
    concurrent.execute(f"UPDATE {table} SET c1=4 WHERE id=3")
    later=validate(g)
    assert next(l for l in later["logical_checks"] if l["sql_id"]==q)["status"]=="MEMBERSHIP_UNCHANGED"


def test_v09_real_insert_and_own_read_obligations(factory):
    g,table,_,_=factory(consumers=0)
    g.insert("actual_insert",table,{"id":3,"c1":42})
    q=g.read("own",table)
    g.invoke_llm("own_consumer",lambda _: {},"own values",inputs=[q])
    g.seal(); g.init_effective_sets(); g.build_core_graph(); g.install_semantic_nodes(dict(version=1,rules=[])); finish(g)
    before=state(g)
    r=validate(g)
    assert r["write_obligations"] and r["own_read_obligations"]
    assert sum(c["status"]=="UNRESOLVED_WRITE_DEPENDENCY" for c in r["logical_checks"])==2
    assert r["stats"]["own_read_data_node_count"]==5
    assert r["stats"]["external_read_data_node_count"]==10
    assert state(g)==before


def test_v10_fixed_snapshot_and_fresh_round(cross_graph,concurrent):
    g,table,second=cross_graph
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    fixed=g.db.execute("SELECT pg_current_snapshot()::text").fetchone()[0]
    with concurrent.transaction():
        concurrent.execute(f"UPDATE {table} SET c1=35 WHERE id=1")
        concurrent.execute(f"UPDATE {second} SET n=25 WHERE id=1")
    try:
        r=g.validate_conflicts()
        assert r["snapshot"]==fixed and r["semantic_results"]==[]
    finally: g.db.execute("ROLLBACK")
    fresh=validate(g)
    assert fresh["semantic_results"][0]["result"]=="FALSE"
    assert [b["current_value"] for b in fresh["semantic_results"][0]["binding_observations"]]==[35,25]


def test_v06_exact_numeric_bool_text_composite_pk(factory,db,concurrent):
    g,base,_,_=factory(consumers=0)
    table=base.rsplit(".",1)[0]+".typed"
    db.execute(f"CREATE TABLE {table}(tenant text,id bigint,n numeric,b boolean,t text,f double precision,PRIMARY KEY(tenant,id)); "
        f"INSERT INTO {table} VALUES('a',9007199254740993,0.1,true,'old',1.5)")
    oid=g.register(table)["registered"]; q=g.read("typed",table)
    target=g.invoke_llm("typed_l",lambda _: {},"exact decimal",inputs=[q])
    g.seal(); g.init_effective_sets(); g.build_core_graph([q])
    rule=dict(rule_id="decimal",protected_result=target,bindings=[dict(name="x",source_sql_id=q,table_id=oid,
        row_id={"tenant":"a","id":9007199254740993},column_id="n")],
        predicate=op("le",op("add",ref(),const("0.2")),const("0.3")))
    g.install_semantic_nodes(plan(rule)); finish(g)
    baseline=validate(g)
    float_id=g.call("find_data",table_id=oid,row_id={"tenant":"a","id":9007199254740993},column_id="f")[0]
    assert baseline["unverifiable_data_node_ids"]==[float_id]
    concurrent.execute(f"UPDATE {table} SET n=0.10000000000000000000000000000001,b=false,t='new'")
    r=validate(g)
    assert r["semantic_results"][0]["result"]=="FALSE"
    assert len(r["changed_data_node_ids"])==3
    assert r["logical_checks"][-1]["status"]=="MEMBERSHIP_UNCHANGED"
    concurrent.execute(f"UPDATE {table} SET n=%s::numeric",("9"*129,))
    assert validate(g)["semantic_results"][0]["result"]=="UNKNOWN"
    concurrent.execute(f"UPDATE {table} SET n='NaN'::numeric")
    nan=validate(g)
    assert nan["semantic_results"][0]["result"]=="UNKNOWN" and nan["effective_unverifiable_data_node_ids"]


@pytest.mark.parametrize("operator,threshold,expected",[("eq",2,[2]),("lt",2,[1]),("le",2,[1,2]),("gt",1,[2]),("ge",1,[1,2])])
def test_v08_exact_predicate_operators(factory,db,concurrent,operator,threshold,expected):
    g,table,_,_=factory(consumers=0)
    q=g.read("predicate",table,predicates=[dict(column="c1",op=operator,value=threshold)])
    g.invoke_llm("consumer",lambda _: {},"range",inputs=[q])
    g.seal(); g.init_effective_sets(); g.build_core_graph([q]); g.install_semantic_nodes(dict(version=1,rules=[])); finish(g)
    before=validate(g)
    assert next(c for c in before["logical_checks"] if c["sql_id"]==q)["historical_matching_key_count"]==len(expected)
    concurrent.execute(f"UPDATE {table} SET c1=NULL WHERE id=1")
    r=validate(g); check=next(c for c in r["logical_checks"] if c["sql_id"]==q)
    assert check["removed_keys"]==([{"id":1}] if 1 in expected else [])


def test_v08_containment_null_nonmatches_and_removed_keys(factory,db,concurrent):
    g,table,_,_=factory(consumers=0)
    db.execute(f"UPDATE {table} SET c2=NULL WHERE id=1")
    q=g.read("null_filter",table,filter={"c2":None},predicates=[dict(column="c1",op="le",value=10)])
    g.invoke_llm("consumer",lambda _: {},"NULL containment",inputs=[q])
    g.seal(); g.init_effective_sets(); g.build_core_graph([q]); g.install_semantic_nodes(dict(version=1,rules=[])); finish(g)
    concurrent.execute(f"UPDATE {table} SET c1=8 WHERE id=2")
    unchanged=validate(g)
    assert next(c for c in unchanged["logical_checks"] if c["sql_id"]==q)["status"]=="MEMBERSHIP_UNCHANGED"
    concurrent.execute(f"UPDATE {table} SET c1=20 WHERE id=1")
    r=validate(g)
    assert next(c for c in r["logical_checks"] if c["sql_id"]==q)["removed_keys"]==[{"id":1}]


@pytest.mark.parametrize("ddl",["ALTER TABLE {table} ADD COLUMN added int", "ALTER TABLE {table} ALTER COLUMN c1 TYPE bigint", "DROP TABLE {table}",
    "DROP TABLE {table}; CREATE TABLE {table}(id int PRIMARY KEY,c1 int,c2 int,c3 int,c4 int)"])
def test_v11_ddl_refused_and_error_leaves_history(factory,concurrent,ddl):
    g,table,_,_=prepared(factory)
    before=(state(g),g.semantic_nodes(),g.semantic_graph())
    concurrent.execute(ddl.format(table=table))
    with pytest.raises(psycopg.Error): validate(g)
    assert (state(g),g.semantic_nodes(),g.semantic_graph())==before


def test_v11_ddl_after_rr_snapshot_is_also_refused(factory,concurrent):
    g,table,_,_=prepared(factory)
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    g.db.execute("SELECT pg_current_snapshot()")
    concurrent.execute(f"ALTER TABLE {table} ADD COLUMN added int")
    try:
        with pytest.raises(psycopg.Error,match="schema changed"): g.validate_conflicts()
    finally: g.db.execute("ROLLBACK")


def test_v11_permissions_checked_as_login(factory,db):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for separately owned source")
    g,base,_,_=factory(consumers=0)
    table=base.rsplit(".",1)[0]+".privileged"
    login=db.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(dsn,autocommit=True) as admin:
        admin.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,n int); INSERT INTO {table} VALUES(1,1)")
        admin.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(sql.Identifier(*table.split(".")),sql.Identifier(login)))
        g.register(table); q=g.read("privileged",table); g.invoke_llm("consumer",lambda _: {},"permission",inputs=[q])
        g.seal(); g.init_effective_sets(); g.build_core_graph([q]); g.install_semantic_nodes(dict(version=1,rules=[])); finish(g)
        assert validate(g)["stats"]["unverifiable_count"]==0
        admin.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(sql.Identifier(*table.split(".")),sql.Identifier(login)))
        with pytest.raises(psycopg.Error): validate(g)
        # The error restores SECURITY DEFINER/session-user contexts correctly.
        assert db.execute("SELECT current_user=session_user").fetchone()[0]


def test_v11_row_limit_and_unsupported_pk(factory,db,concurrent):
    g,table,_,_=prepared(factory)
    concurrent.execute(f"INSERT INTO {table} SELECT v,v,v,v,v FROM generate_series(3,10001) v")
    with pytest.raises(psycopg.Error,match="10000 visible rows"): validate(g)
    other,base,_,_=factory(consumers=0)
    typed=base.rsplit(".",1)[0]+".unsupported_pk"
    db.execute(f"CREATE TABLE {typed}(id date PRIMARY KEY,n int); INSERT INTO {typed} VALUES('2026-12-10',1)")
    other.register(typed); q=other.read("date_key",typed)
    other.invoke_llm("date_consumer",lambda _: {},"unsupported identity",inputs=[q])
    other.seal(); other.init_effective_sets(); other.build_core_graph([q]); other.install_semantic_nodes(dict(version=1,rules=[])); finish(other)
    with pytest.raises(psycopg.Error,match="primary-key type"): validate(other)


def test_v11_same_token_value_anomaly_is_unverifiable(factory):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for isolated historical corruption")
    g,_,node,_=prepared(factory)
    with psycopg.connect(dsn,autocommit=True) as admin:
        original=admin.execute("SELECT body FROM branchlab_g0.nodes WHERE graph=%s AND id=%s",(g.transaction_id,node)).fetchone()[0]
        try:
            admin.execute("UPDATE branchlab_g0.nodes SET body=jsonb_set(body,'{value_ref}','99') WHERE graph=%s AND id=%s",(g.transaction_id,node))
            r=validate(g)
            assert node in r["effective_unverifiable_data_node_ids"]
            assert r["version_changes"][0]["status"]=="VERSION_IDENTITY_ANOMALY"
            assert r["semantic_results"][0]["result"]=="UNKNOWN"
        finally:
            admin.execute("UPDATE branchlab_g0.nodes SET body=%s WHERE graph=%s AND id=%s",(Jsonb(original),g.transaction_id,node))


def test_v10_commit_while_validation_waits_for_table_lock(cross_graph,concurrent):
    """Real barrier: share the owner backend with a worker only during validation."""
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN to observe the native LOCK wait")
    g,table,second=cross_graph
    # A changed input already exists, so the old frame requires an actual S3 evaluation.
    concurrent.execute(f"UPDATE {table} SET c1=20 WHERE id=1")
    concurrent.execute("BEGIN")
    concurrent.execute(f"LOCK TABLE {second} IN ACCESS EXCLUSIVE MODE")
    concurrent.execute(f"UPDATE {table} SET c1=35 WHERE id=1")
    concurrent.execute(f"UPDATE {second} SET n=25 WHERE id=1")
    outcome=[]; errors=[]
    def work():
        try: outcome.append(validate(g))
        except BaseException as error: errors.append(error)
    worker=threading.Thread(target=work)
    worker.start()
    try:
        with psycopg.connect(dsn,autocommit=True) as admin:
            waiting=False
            deadline=time.monotonic()+8
            while time.monotonic()<deadline:
                waiting=admin.execute("SELECT wait_event_type='Lock' FROM pg_stat_activity WHERE pid=%s",(g.db.info.backend_pid,)).fetchone()[0]
                if waiting: break
                time.sleep(.02)
            assert waiting, "validation never reached real table-lock barrier"
        concurrent.execute("COMMIT")
    finally:
        if concurrent.info.transaction_status != psycopg.pq.TransactionStatus.IDLE: concurrent.execute("ROLLBACK")
        worker.join(timeout=10)
    assert not worker.is_alive() and not errors
    assert [b["current_value"] for b in outcome[0]["semantic_results"][0]["binding_observations"]]==[20,30]
    assert [b["current_value"] for b in validate(g)["semantic_results"][0]["binding_observations"]]==[35,25]


def test_v11_statement_cancel_does_not_become_no_conflict(factory,concurrent):
    g,table,_,_=prepared(factory)
    before=(state(g),g.semantic_nodes(),g.semantic_graph())
    concurrent.execute("BEGIN")
    concurrent.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ; SET LOCAL statement_timeout='100ms'")
    try:
        with pytest.raises(psycopg.errors.QueryCanceled): g.validate_conflicts()
    finally:
        g.db.execute("ROLLBACK"); concurrent.execute("ROLLBACK")
    assert (state(g),g.semantic_nodes(),g.semantic_graph())==before
    assert validate(g)["semantic_results"]==[]


def test_v12_catalog_14_upgrade_is_noop_and_validator_compatible(db):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for isolated upgrade")
    name="validation_upgrade_"+uuid4().hex
    login=db.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(dsn,autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(sql.Identifier(name)))
        try:
            control.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(sql.Identifier(name),sql.Identifier(login)))
            with psycopg.connect(make_conninfo(dsn,dbname=name),autocommit=True) as admin, \
                 psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"],dbname=name),autocommit=True) as normal:
                admin.execute("CREATE EXTENSION branchlab_g0 VERSION '1.4'")
                normal.execute("CREATE SCHEMA demo; CREATE TABLE demo.t(id int PRIMARY KEY,n int); INSERT INTO demo.t VALUES(1,1)")
                g=PhysicalGraph(normal,uuid4().hex); g.register("demo.t"); q=g.read("q","demo.t")
                g.invoke_llm("l",lambda _: {},"task",inputs=[q]); g.seal(); g.init_effective_sets(); g.build_core_graph([q])
                g.install_semantic_nodes(dict(version=1,rules=[])); finish(g)
                before=(state(g),g.semantic_nodes(),g.semantic_graph())
                assert validate(g)["stats"]["changed_count"]==0
                admin.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.5'")
                assert (state(g),g.semantic_nodes(),g.semantic_graph())==before
                assert validate(g)["stats"]["changed_count"]==0
                g.release()
        finally: control.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def test_v12_seeded_real_updates_reference(factory,concurrent):
    rng=random.Random(20261210)
    for _ in range(6):
        g,table,oid,q=factory(rows=4,columns=4,consumers=2)
        g.seal(); g.init_effective_sets()
        for edge in flows(g):
            g.remove_from_edge(edge["id"],selector=dict(kind="columns",table_id=oid,column_ids=["c3"]))
        g.build_core_graph([q]); rules=[]
        for index,row in enumerate([1,2,3,4]):
            rules.append(dict(rule_id=f"R{index}",protected_result=flows(g)[index%2]["dst"],bindings=[
                dict(name="x",source_sql_id=q,table_id=oid,row_id={"id":row},column_id="c1")],
                predicate=op("le",ref(),const(10))))
        g.install_semantic_nodes(dict(version=1,rules=rules)); finish(g)
        changed=set(); expected_svns={}; versions=0
        with concurrent.transaction():
            for row in range(1,5):
                if rng.random()<.8:
                    versions+=1; value=rng.randint(-5,20); pruned=rng.randint(20,40)
                    concurrent.execute(f"UPDATE {table} SET c1=%s,c3=%s WHERE id=%s",(value,pruned,row))
                    changed.add(g.call("find_data",table_id=oid,row_id={"id":row},column_id="c3")[0])
                    if value!=row:
                        changed.add(g.call("find_data",table_id=oid,row_id={"id":row},column_id="c1")[0])
                        expected_svns[row]="TRUE" if Decimal(value)<=Decimal(10) else "FALSE"
        r=validate(g)
        assert set(r["changed_data_node_ids"])==changed
        assert len(r["version_changes"])==versions
        assert {s["svn_id"]:s["result"] for s in r["semantic_results"]}==expected_svns
        assert all(i not in r["effective_changed_data_node_ids"] for i in r["pruned_changed_data_node_ids"])


def test_v04_real_order_scenarios_preserve_write_obligations(db):
    from examples.conflict_validation import run
    r=run(db)
    cases={c["scenario"]:c for c in r["cases"]}
    expected={"price within budget":["TRUE"],"price over budget":["FALSE"],"price boundary":["TRUE"],
        "memory too small":["FALSE"],"memory boundary":["TRUE"],"two inputs S3 true":["TRUE"],
        "two inputs S3 false":["FALSE"],"unchanged capacity still read":["TRUE"],
        "S3 true with residual":["TRUE"],"A deleted":["UNKNOWN","UNKNOWN","UNKNOWN"]}
    for name,case in cases.items():
        report=case["report"]
        assert [s["result"] for s in report["semantic_results"]]==expected.get(name,[])
        assert report["stats"]["original_read_data_node_count"]==14 and report["stats"]["ers_physical_count"]==7
        assert report["write_obligations"] and report["stats"]["unresolved_logical_count"]==2
        assert case["historical_graphs_unchanged"] and case["validation_business_data_unchanged"]
    assert cases["noncore brand"]["report"]["pruned_changed_data_node_ids"]
    assert cases["S3 true with residual"]["report"]["physical_routes"]["unblocked_target_ids"]
    assert cases["same value update"]["report"]["version_changes"]
    assert not cases["same value update"]["report"]["changed_data_node_ids"]
