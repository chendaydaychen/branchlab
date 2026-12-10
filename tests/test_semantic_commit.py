"""Semantic certification under real PostgreSQL locks and exact replay."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
from threading import Barrier
from time import monotonic, sleep
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.final_commit import commit_once
from branchlab.graph_generations import LogicalTransaction, repair_until_observed_valid
from branchlab.physical_graph import PhysicalGraph
from examples.physical_dependency_graph import run as run_g0
from examples.semantic_commit import build, run
from test_effective_data_sets import db
from test_conflict_validation import concurrent
from test_final_commit import history
from test_private_write_set import freeze


@pytest.mark.parametrize("scenario,status,reason", [
    ("baseline","COMMITTED","joint_dependency_certificate"),
    ("same_value","COMMITTED","joint_dependency_certificate"),
    ("pruned","COMMITTED","joint_dependency_certificate"),
    ("guarded","COMMITTED","joint_dependency_certificate"),
    ("joint","COMMITTED","joint_dependency_certificate"),
    ("false","REFRESH_REQUIRED","guard_not_true"),
    ("stable_false","REFRESH_REQUIRED","guard_not_true"),
    ("residual","REFRESH_REQUIRED","unguarded_change"),
    ("phantom","REFRESH_REQUIRED","raw_or_matched_key_sequence_changed"),
    ("collision","WRITE_BLOCKED",None),
])
def test_s03_s04_s05_s06_locked_order(db, scenario, status, reason):
    observed = run(db,scenario)
    assert observed["outcome"]["status"] == status, observed["outcome"]
    assert observed["state"]["generation"] == observed["state"]["attempts_started"] == 0
    assert observed["model_calls"] == observed["activations"] == []
    cert = observed["outcome"]["final_read_certificate"]
    assert cert.get("semantic_reason") == reason
    if scenario == "pruned":
        assert cert["semantic_counts"]["pruned_paths"] == 2
        assert cert["version_repair_entries"][0]["reason"] == "semantic_dependency_certificate"
    if scenario == "guarded":
        assert cert["semantic_counts"]["guarded_paths"] == 1
        assert all(g["evaluation"]["result"]=="TRUE" for g in cert["guard_evaluations"])
        s3 = next(g for g in cert["guard_evaluations"] if g["evaluation"]["rule_id"]=="S3")
        assert sorted(b["current_value"] for b in s3["binding_observations"]) == [15,30]
    if scenario == "joint":
        assert cert["semantic_counts"]["guarded_paths"] == cert["semantic_counts"]["evaluated_rules"] == 3
    if scenario == "same_value":
        assert cert["version_repair_entries"][0]["reason"] == "exact_full_frame"
    if status != "COMMITTED":
        assert cert["version_repair_entries"] == []


def test_s05_overlapping_guards_are_conjunctive(db):
    result = run(db,"guarded",duplicate_guard=True)["outcome"]
    assert result["status"] == "REFRESH_REQUIRED"
    certificate = result["final_read_certificate"]
    assert any(len(p["guards"]) == 2 for p in certificate["paths"])
    assert any(g["evaluation"]["result"] == "FALSE" for g in certificate["guard_evaluations"])


@pytest.mark.parametrize("fault", ["position", "mask", "coverage", "internal", "untraced"])
def test_s07_malformed_route_authority_is_rejected(db, fault):
    def inspect(graph):
        _, events, _ = build(graph)
        txn = LogicalTransaction.adopt(graph)
        with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"],autocommit=True) as admin:
            args = (graph.transaction_id,)
            if fault == "position":
                admin.execute("DELETE FROM branchlab_g0.set_positions WHERE graph=%s AND position=0",args)
            elif fault == "mask":
                admin.execute("UPDATE branchlab_g0.edge_effective_sets SET mask=decode('','hex') WHERE graph=%s",args)
            elif fault == "coverage":
                admin.execute("DELETE FROM branchlab_g0.semantic_route_coverage WHERE graph=%s",args)
            elif fault == "internal":
                admin.execute("UPDATE branchlab_g0.core_graphs SET internal_sql_ids=array_append(internal_sql_ids,%s) WHERE graph=%s",
                              (events["Q3"],graph.transaction_id))
            else:
                admin.execute("INSERT INTO branchlab_g0.edges(graph,src,dst,type) VALUES (%s,%s,%s,'CONTROL')",
                              (graph.transaction_id,events["L1"],events["Q4"]))
        result = commit_once(txn,"semantic_commit")
        assert result["status"] == "DB_ERROR"
        assert txn.call("get_commit_receipt")["status"] == "NO_RECEIPT"
        txn.call("cancel_transaction",expected_generation=0)
    run_g0(db,on_sealed=inspect,staged=True,managed=True)


@pytest.mark.parametrize("dependency", ["data", "output", "control", "unchanged"])
def test_s01_exact_transport_and_model_replay(history, db, concurrent, dependency):
    table, _, _ = history
    graph = PhysicalGraph(db,uuid4().hex,staged=True)
    graph.register(table)
    root = graph.read("root",table)
    producer = None
    if dependency in ("output","control"):
        producer = graph.invoke_llm("producer",lambda _: {"nested":[{"v":Decimal("1")},None]}, "",inputs=[root])
    if dependency == "control":
        graph.call_exact("llm",event="consumer",context="",inputs=[],controls=[producer],
                         ordering_controls=True,output={"ok":True})
    else:
        nodes = [producer,producer] if producer else [root,root]
        graph.invoke_llm("consumer",lambda _: {"ok":True},"",inputs=nodes)
    freeze(graph)
    txn = LogicalTransaction.adopt(graph)
    calls = []
    concurrent.execute(f"UPDATE {table} SET n={'1.00' if dependency=='data' else 'n' if dependency=='unchanged' else '2'}")

    def model(event, ctx):
        calls.append(event)
        if event == "producer":
            return {"nested":[{"v":Decimal("1.00")},None]}
        if dependency == "data":
            assert ctx["inputs"][0]["value"] == ctx["inputs"][1]["value"]
            assert ctx["inputs"][0]["value"][0]["n"].as_tuple().exponent == -2
        elif dependency == "output":
            assert len(ctx["inputs"]) == 2
            assert ctx["inputs"][0]["value"]["nested"][0]["v"].as_tuple().exponent == -2
        elif dependency == "control":
            assert ctx["controls"][0]["value"]["nested"][0]["v"].as_tuple().exponent == -2
        return {"ok":True}

    try:
        if dependency == "data":
            r = commit_once(txn,"semantic_commit")
            assert r["final_read_certificate"]["semantic_reason"] == "numeric_representation_changed"
        refreshed = repair_until_observed_valid(txn,model,refresh=True)
        assert refreshed["status"] == "NO_REFRESH_NEEDED", refreshed
        expected = [] if dependency == "unchanged" else ["consumer"] if dependency == "data" else ["producer","consumer"]
        assert calls == expected
        assert refreshed["rounds"][0]["finish"]["counts"].get("REUSE_EXACT",0) == int(dependency=="unchanged")
        assert commit_once(txn,"semantic_commit")["status"] == "COMMITTED"
    finally:
        if txn.get()["status"] == "ACTIVE":
            txn.call("cancel_transaction",expected_generation=txn.get()["generation"])


@pytest.mark.parametrize("action,expected", [("pass","COMMITTED"),("fail","REFRESH_REQUIRED"),("rollback","COMMITTED")])
def test_s08_final_snapshot_after_wait(db, action, expected):
    def inspect(graph):
        _, events, _ = build(graph)
        oid = graph.record(events["Q1"])["logical_dependencies"][0]["table_id"]
        table = db.execute("SELECT %s::oid::regclass::text",(oid,)).fetchone()[0]
        txn = LogicalTransaction.adopt(graph)
        pid = db.info.backend_pid
        with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as writer:
            writer.execute("BEGIN")
            writer.execute(f"UPDATE {table} SET price=%s WHERE id='A'",(9000 if action=="pass" else 12000,))
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(commit_once,txn,"semantic_commit",lock_timeout_ms=7000)
                try:
                    deadline = monotonic()+4
                    while not writer.execute("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE pid=%s AND relation=%s AND NOT granted)",
                                              (pid,oid)).fetchone()[0]:
                        assert monotonic()<deadline and not future.done()
                        sleep(.01)
                    writer.rollback() if action=="rollback" else writer.commit()
                finally:
                    writer.rollback()
                result = future.result(timeout=8)
        assert result["status"] == expected, result
        if action=="pass":
            cert = result["final_read_certificate"]
            assert cert["version_repair_entries"][0]["reason"] == "semantic_dependency_certificate"
        if expected != "COMMITTED":
            txn.call("cancel_transaction",expected_generation=0)
    run_g0(db,on_sealed=inspect,staged=True,managed=True)


def test_s02_s09_receipt_rollback_and_competing_ddl(history,db,concurrent):
    source,target,create = history
    _,txn = create()
    with pytest.raises(psycopg.Error,match="unknown field"):
        txn.call("try_commit_transaction",expected_generation=0,mode="semantic_commit",frame=[])
    db.execute("BEGIN")
    try:
        pending = txn.call("try_commit_transaction",expected_generation=0,mode="semantic_commit")
        assert pending["status"] == "PUBLISHED_PENDING_COMMIT"
        assert concurrent.execute(f"TABLE {target}").fetchall() == []
        with pytest.raises(psycopg.errors.LockNotAvailable), concurrent.transaction():
            concurrent.execute("SET LOCAL lock_timeout='50ms'")
            concurrent.execute(f"ALTER TABLE {source} ADD COLUMN late text")
    finally:
        db.rollback()
    result = commit_once(txn,"semantic_commit")
    assert result["status"] == "COMMITTED"
    assert commit_once(txn,"semantic_commit")["digest"] == result["digest"]


def test_s10_concurrent_managed_publishers(history,db,concurrent):
    left,right,_ = history
    txns = []
    for i,(conn,source,target) in enumerate(((db,left,right),(concurrent,right,left))):
        g = PhysicalGraph(conn,uuid4().hex,staged=True)
        g.register(source)
        g.register(target)
        g.read("scan",source)
        values = {"id":10+i,"n":1}
        if target==left:
            values["note"] = "new"
        g.stage_insert("write",target,values)
        freeze(g)
        txns.append(LogicalTransaction.adopt(g))
    barrier = Barrier(2)

    def finish(txn):
        barrier.wait(timeout=5)
        return commit_once(txn,"semantic_commit")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(finish,txns))
    assert sorted(r["status"] for r in results) == ["COMMITTED","REFRESH_REQUIRED"]
    assert sum(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in (left,right)) == 2


def test_s11_two_round_semantic_commit(db):
    result = run(db,"two_rounds",repair=True)
    assert result["outcome"]["status"] == "COMMITTED"
    assert result["state"]["generation"] == 2
    assert result["business_rows"] == [(1001,"B","Y")]


def test_s01_old_weak_exact_reuse_is_reaudited(history,db,concurrent):
    source,_,_ = history
    graph = PhysicalGraph(db,uuid4().hex,staged=True)
    graph.register(source)
    query = graph.read("read",source)
    graph.invoke_llm("consumer",lambda _: {"valid":True},"",inputs=[query])
    freeze(graph)
    txn = LogicalTransaction.adopt(graph)
    concurrent.execute(f"UPDATE {source} SET n=n")
    try:
        result = repair_until_observed_valid(txn,lambda *_: pytest.fail("unchanged input"),refresh=True)
        assert result["rounds"][0]["finish"]["counts"]["REUSE_EXACT"] == 1
        # Emulate historical records left by the old comparator. Change the
        # retired input representation while keeping active digests intact.
        with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"],autocommit=True) as admin:
            admin.execute("""UPDATE branchlab_g0.nodes SET body=jsonb_set(body,'{result_ref,0,n}','1.00')
                             WHERE graph=%s AND id=%s""",(graph.transaction_id,query))
        refused = commit_once(txn,"semantic_commit")
        assert refused["status"] == "UNVERIFIABLE"
        assert refused["final_read_certificate"]["semantic_reason"] == "invalid_historical_exact_reuse"
        assert txn.call("get_commit_receipt")["status"] == "NO_RECEIPT"
    finally:
        txn.call("cancel_transaction",expected_generation=txn.get()["generation"])


def test_s09_semantic_receipt_failure_is_atomic(history,db,concurrent):
    _,target,create = history
    graph,txn = create()
    before = graph.snapshot()
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"],autocommit=True) as admin:
        admin.execute("""CREATE FUNCTION branchlab_g0.test_semantic_receipt_failure() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN RAISE EXCEPTION 'injected semantic receipt failure'; END $$""")
        admin.execute("CREATE TRIGGER test_semantic_receipt_failure BEFORE INSERT ON branchlab_g0.commit_receipts "
                      "FOR EACH ROW EXECUTE FUNCTION branchlab_g0.test_semantic_receipt_failure()")
        try:
            error = commit_once(txn,"semantic_commit")
            assert error["sqlstate"] == "P0001"
            assert txn.call("get_commit_receipt")["status"] == "NO_RECEIPT"
            assert concurrent.execute(f"TABLE {target}").fetchall() == []
            assert graph.snapshot() == before
        finally:
            admin.execute("DROP TRIGGER test_semantic_receipt_failure ON branchlab_g0.commit_receipts")
            admin.execute("DROP FUNCTION branchlab_g0.test_semantic_receipt_failure()")
    assert commit_once(txn,"semantic_commit")["status"] == "COMMITTED"
    assert concurrent.execute(f"SELECT count(*) FROM {target}").fetchone()[0] == 2


def test_s12_upgrade_preserves_existing_receipt(db):
    dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    name = "semantic_upgrade_"+uuid4().hex
    with psycopg.connect(dsn,autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with psycopg.connect(make_conninfo(dsn,dbname=name),autocommit=True) as owner:
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.10'")
                with psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"],dbname=name),autocommit=True) as user:
                    user.execute("CREATE TABLE public.item(id int PRIMARY KEY)")

                    def stage(key):
                        graph=PhysicalGraph(user,uuid4().hex,staged=True)
                        graph.register("public.item")
                        graph.stage_insert("insert","public.item",{"id":key})
                        freeze(graph)
                        return LogicalTransaction.adopt(graph)

                    original = stage(1)
                    old = commit_once(original)
                    assert old["status"]=="COMMITTED"
                    owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.11'")
                    assert commit_once(original)["digest"]==old["digest"]
                    assert commit_once(stage(2),"semantic_commit")["status"]=="COMMITTED"
                    assert user.execute("SELECT id FROM public.item ORDER BY id").fetchall()==[(1,), (2,)]
        finally:
            admin.execute(f"DROP DATABASE {name}")
