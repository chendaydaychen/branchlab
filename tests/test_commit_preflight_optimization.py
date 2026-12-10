"""Verify the publication preflight under real PostgreSQL locking."""
from concurrent.futures import ThreadPoolExecutor
import os
from time import monotonic, sleep
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.final_commit import commit_once
from branchlab.graph_generations import LogicalTransaction, repair_until_observed_valid
from branchlab.physical_graph import PhysicalGraph
from examples.physical_dependency_graph import run as run_g0
from examples.semantic_commit import build
from test_conflict_validation import concurrent
from test_effective_data_sets import db
from test_final_commit import history
from test_private_write_set import freeze


@pytest.mark.parametrize("mode", ["strict_version", "exact_refresh", "semantic_commit"])
@pytest.mark.parametrize("weak", [True, False])
def test_a01_exact_reuse_audited_in_each_mode(history, db, concurrent, mode, weak):
    source, _, _ = history
    graph = PhysicalGraph(db, uuid4().hex, staged=True)
    graph.register(source)
    query = graph.read("read", source)
    graph.invoke_llm("consumer", lambda _: {"ok": True}, "", inputs=[query, query])
    freeze(graph)
    txn = LogicalTransaction.adopt(graph)
    concurrent.execute(f"UPDATE {source} SET n=n")
    repair = repair_until_observed_valid(txn, lambda *_: pytest.fail("unchanged input"), refresh=True)
    assert repair["rounds"][0]["finish"]["counts"]["REUSE_EXACT"] == 1
    if weak:
        with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
            admin.execute("""UPDATE branchlab_g0.nodes SET body=jsonb_set(body,'{result_ref,0,n}','1.00')
                          WHERE graph=%s AND id=%s""", (graph.transaction_id, query))
    result = commit_once(txn, mode)
    if weak:
        assert result["status"] == "UNVERIFIABLE"
        assert result["final_read_certificate"]["semantic_reason"] == "invalid_historical_exact_reuse"
        assert "lock_acquisition_ms" not in result["timings"]
        txn.call("cancel_transaction", expected_generation=1)
    else:
        assert result["status"] == "COMMITTED", result
        assert result["timings"]["authority_audit_count"] == int(mode == "semantic_commit")
        assert "exact_reuse_audit_ms" in result["timings"]
        assert commit_once(txn, mode)["digest"] == result["digest"]


@pytest.mark.parametrize("action,expected", [("pass", "COMMITTED"), ("fail", "REFRESH_REQUIRED"),
                                             ("ddl", "DB_ERROR")])
def test_a05_a06_a08_static_audit_wait_has_no_business_locks(db, concurrent, action, expected):
    def inspect(graph):
        _, events, _ = build(graph)
        oid = graph.record(events["Q1"])["logical_dependencies"][0]["table_id"]
        table = db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0]
        txn = LogicalTransaction.adopt(graph)
        pid = db.info.backend_pid
        with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as blocker:
            blocker.execute("BEGIN")
            blocker.execute("LOCK TABLE branchlab_g0.set_positions IN ACCESS EXCLUSIVE MODE")
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(commit_once, txn, "semantic_commit", statement_timeout_ms=12000)
                try:
                    deadline = monotonic()+4
                    while not concurrent.execute("""SELECT EXISTS(SELECT 1 FROM pg_locks WHERE pid=%s AND NOT granted
                        AND relation='branchlab_g0.set_positions'::regclass)""", (pid,)).fetchone()[0]:
                        assert monotonic() < deadline and not future.done()
                        sleep(.01)
                    assert not concurrent.execute("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE pid=%s AND relation=%s)",
                                                  (pid, oid)).fetchone()[0]
                    with concurrent.transaction():
                        concurrent.execute("SET LOCAL lock_timeout='500ms'")
                        if action == "ddl":
                            concurrent.execute(f"ALTER TABLE {table} ADD COLUMN added int")
                        else:
                            concurrent.execute(f"UPDATE {table} SET price=%s WHERE id='A'",
                                               (9000 if action == "pass" else 12000,))
                finally:
                    blocker.rollback()
                result = future.result(timeout=10)
        assert result["status"] == expected, result
        if action != "ddl":
            assert result["timings"]["authority_audit_count"] == 1
            assert result["timings"]["authority_locked_ms"] == 0
        if expected != "COMMITTED":
            assert txn.call("get_commit_receipt")["status"] == "NO_RECEIPT"
            txn.call("cancel_transaction", expected_generation=0)
    run_g0(db, on_sealed=inspect, staged=True, managed=True)


def test_a02_upgrade_keeps_receipt(db):
    dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    name = "preflight_upgrade_"+uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with psycopg.connect(make_conninfo(dsn, dbname=name), autocommit=True) as owner:
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.11'")
                with psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"], dbname=name), autocommit=True) as user:
                    user.execute("CREATE TABLE public.item(id int PRIMARY KEY)")
                    graph = PhysicalGraph(user, uuid4().hex, staged=True)
                    graph.register("public.item")
                    graph.stage_insert("insert", "public.item", {"id": 1})
                    freeze(graph)
                    txn = LogicalTransaction.adopt(graph)
                    assert commit_once(txn, "semantic_commit")["status"] == "COMMITTED"
                    old = txn.call("get_commit_receipt")
                    owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.12'")
                    assert txn.call("get_commit_receipt") == old
                    assert commit_once(txn, "semantic_commit")["digest"] == old["digest"]
                    assert user.execute("SELECT id FROM public.item").fetchall() == [(1,)]
        finally:
            admin.execute(f"DROP DATABASE {name}")
