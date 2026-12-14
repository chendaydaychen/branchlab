"""Strict sealed-G0 publication, post-lock snapshots and lossless semantic fallback."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from time import monotonic, sleep
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

from benchmarks.task13.concurrent_agents import configure_graph_plans, setup
from benchmarks.task13.engines.branchlab import BranchLab
from benchmarks.task13.stream import Stream
from benchmarks.task13.workloads import cleanup
from branchlab.final_commit import commit_once, commit_physical
from branchlab.graph_generations import LogicalTransaction
from branchlab.physical_graph import PhysicalGraph
from test_conflict_validation import concurrent
from test_effective_data_sets import db
from test_final_commit import history
from test_private_write_set import freeze
from test_task13_point_results import engine


def staged(db, source, target, seal=True):
    g = PhysicalGraph(db, uuid4().hex, staged=True)
    g.register(source)
    g.register(target)
    g.read("q", source, filter={"id": 1})
    g.read("absence", target, filter={"id": 1})
    g.stage_insert("w", target, {"id": 1, "n": 5})
    g.read("own", target)
    if seal:
        g.seal()
    return g


def test_atomic_receipt_and_rollback(db, concurrent, history):
    source, target, _ = history
    g = staged(db, source, target)
    db.execute("BEGIN")
    try:
        pending = g.call_exact("try_commit_physical")
        assert pending["status"] == "PUBLISHED_PENDING_COMMIT"
        assert concurrent.execute(f"TABLE {target}").fetchall() == []
    finally:
        db.rollback()
    assert not concurrent.execute(f"TABLE {target}").fetchall()
    receipt = commit_physical(g)
    assert receipt["status"] == "COMMITTED" and receipt["mode"] == "strict_version"
    assert receipt["final_read_certificate"]["status"] == "CERTIFIED"
    tx = LogicalTransaction(db, receipt["transaction_id"])
    assert tx.get()["generations"][0]["stage"] == "G0_COMMITTED"
    assert commit_once(tx)["digest"] == receipt["digest"]
    assert commit_once(tx, "semantic_commit")["status"] == "DB_ERROR"
    assert commit_physical(g)["status"] == "DB_ERROR"
    assert concurrent.execute(f"TABLE {target}").fetchall() == [(1, 5)]
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
        for table in ("shared_sets", "core_graphs", "semantic_graphs", "plan_requests", "plan_reuse_records"):
            assert admin.execute(f"SELECT count(*) FROM branchlab_g0.{table} WHERE graph=%s",
                                 (g.transaction_id,)).fetchone() == (0,)


def test_protocol_rejects_wrong_identity_stage_and_isolation(db, concurrent, history):
    source, target, _ = history
    g = staged(db, source, target, False)
    assert commit_physical(g)["status"] == "DB_ERROR"
    with db.transaction():
        g.seal()
        with pytest.raises(psycopg.Error, match="committed sealed"):
            with db.transaction():
                g.call_exact("try_commit_physical")
    with pytest.raises(psycopg.Error, match="unknown field"):
        g.call_exact("try_commit_physical", mode="semantic_commit")
    with pytest.raises(psycopg.Error, match="top-level"):
        g.call_exact("try_commit_physical")
    with pytest.raises(psycopg.Error, match="top-level"):
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            g.call_exact("try_commit_physical")
    foreign = PhysicalGraph(concurrent, g.transaction_id, create=False)
    assert commit_physical(foreign)["status"] == "DB_ERROR"
    g.init_effective_sets()
    g.build_core_graph([])
    assert commit_physical(g)["status"] == "DB_ERROR"
    assert not concurrent.execute(f"TABLE {target}").fetchall()


@pytest.mark.parametrize("mutation", ["same", "phantom", "delete", "ddl"])
def test_physical_drift_is_never_accepted(db, concurrent, history, mutation):
    source, target, _ = history
    g = staged(db, source, target)
    concurrent.execute({"same": f"UPDATE {source} SET n=n",
                        "phantom": f"INSERT INTO {source} VALUES (2,2,'other')",
                        "delete": f"DELETE FROM {source}",
                        "ddl": f"ALTER TABLE {source} ADD COLUMN extra int"}[mutation])
    result = commit_physical(g)
    assert result["status"] == ("DB_ERROR" if mutation == "ddl" else "REFRESH_REQUIRED"), result
    assert not concurrent.execute(f"TABLE {target}").fetchall()
    g.release()


@pytest.mark.parametrize("action,expected", [("commit", "REFRESH_REQUIRED"), ("rollback", "COMMITTED"),
                                               ("collision", "WRITE_BLOCKED")])
def test_lock_wait_then_fresh_frame(db, concurrent, history, action, expected):
    source, target, _ = history
    g = staged(db, source, target)
    rel = target if action == "collision" else source
    pid = db.info.backend_pid
    concurrent.execute("BEGIN")
    concurrent.execute(f"INSERT INTO {target} VALUES(1,99)" if action == "collision"
                       else f"UPDATE {source} SET n=9")
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(commit_physical, g, lock_timeout_ms=7000)
        try:
            deadline = monotonic()+4
            while not concurrent.execute("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE pid=%s AND "
                                         "relation=%s::regclass AND NOT granted)", (pid, rel)).fetchone()[0]:
                assert monotonic() < deadline and not future.done()
                sleep(.01)
            if action != "rollback":
                concurrent.commit()
        finally:
            concurrent.rollback()
        assert future.result(timeout=8)["status"] == expected
    rows = concurrent.execute(f"TABLE {target}").fetchall()
    assert rows == {"collision": [(1, 99)], "commit": [], "rollback": [(1, 5)]}[action]


@pytest.mark.parametrize("change", ["none", "unrelated", "note", "guard", "move", "collision"])
@pytest.mark.parametrize("execution", ["lazy", "batched", "compact", "prepared"])
def test_delayed_materialization(db, concurrent, change, execution):
    configure_graph_plans(db, execution)
    task = replace(setup(db, 1, False, True, Stream(4, "move", (), execution)), job_id=1)
    actor = engine(db, task, BranchLab)
    try:
        actor.begin()
        task.execute(actor, lambda _: None)
        if change in ("collision", "unrelated"):
            concurrent.execute(sql.SQL("INSERT INTO {} VALUES (%s,99)").format(task.destination(0).ident),
                               (1 if change == "collision" else 2,))
        elif change != "none":
            clause = {"note": "note='new'", "guard": "n=2", "move": "id=2"}[change]
            concurrent.execute(sql.SQL("UPDATE {} SET "+clause).format(sql.Identifier(task.schema, "items0")))
        result = actor.finish()
        trace = actor.trace
        assert result == ("WRITE_BLOCKED" if change == "collision" else "COMMITTED"), trace.get("reason")
        fallback = change in ("note", "guard", "move")
        assert trace["physical_status"] == ("REFRESH_REQUIRED" if fallback else result)
        assert ("initial_plan" in trace) == fallback
        assert sum(c["kind"] == "plan" for c in trace["calls"]) == 3*int(fallback)
        assert sum(c["kind"] == "model" for c in trace["calls"]) == 4+int(change == "move")
        assert trace["local_repairs"] == int(change == "move")
        for i in range(4):
            rows = concurrent.execute(sql.SQL("SELECT item_id FROM {} WHERE job_id=1")
                                      .format(task.destination(i).ident)).fetchall()
            if change == "collision":
                assert rows == ([(99,)] if i == 0 else [])
            else:
                assert rows == [(2 if change == "move" and i == 0 else 1,)]
    finally:
        cleanup(db, task)


@pytest.mark.parametrize("execution", ["batched", "compact"])
def test_batched_branch_rollback_and_redelivery(db, concurrent, history, execution):
    source, target, _ = history
    configure_graph_plans(db, execution)
    g = PhysicalGraph(db, uuid4().hex, staged=True)
    g.register(source)
    g.call_exact("register_point", relation=target, point_key=1)
    read = dict(event="q", relation=source, filter={"id": 1})
    args = dict(write=dict(event="w", relation=target, values={"id": 1}),
                own=dict(event="own", relation=target, filter={"id": 1}),
                key="n", column="n")
    calls = []

    def model(context):
        calls.append(context)
        return {"n": context["inputs"][0]["value"][0]["n"]}

    observed = g.call_exact("read_model_input", read=read, model_event="m")
    assert observed["previous"] is None
    with pytest.raises(psycopg.Error, match="registered complete point key"):
        g.record_branch(observed, "m", model, "choose", **dict(
            args, own=dict(args["own"], filter={"id": 2})))
    assert g.call_exact("get_event", event="m") is None
    assert g.call_exact("get_event", event="w") is None
    assert g.private_write_set()["intent_count"] == 0

    result = g.record_branch(observed, "m", model, "choose", **args)
    assert len(calls) == 2
    assert calls[-1]["inputs"][0] == calls[-1]["inputs"][1]
    readback = g.call_exact("get_execution_record", node=result["own"]["node"])["record"]
    assert readback["result_ref"] == [{"id": 1, "n": 1}]
    assert len(readback["visible_intent_refs"]) == 1

    observed = g.call_exact("read_model_input", read=read, model_event="m")
    assert observed["previous"] == {"output": {"n": 1}}
    duplicate = g.record_branch(observed, "m", model, "choose", **args)
    assert len(calls) == 2
    assert all(r["duplicate"] and r["node"] == result[k]["node"] for k, r in duplicate.items())
    with pytest.raises(psycopg.Error, match="different request"):
        g.record_branch(observed, "m", model, "changed", **args)

    assert concurrent.execute(f"TABLE {target}").fetchall() == []
    g.seal()
    with pytest.raises(psycopg.Error, match="sealed"):
        g.call_exact("read_model_input", read=read, model_event="m")
    assert commit_physical(g)["status"] == "COMMITTED"
    assert concurrent.execute(f"TABLE {target}").fetchall() == [(1, 1)]


def test_reused_target_plan_rechecks_ddl(db, concurrent, history):
    source, target, _ = history
    configure_graph_plans(db, "batched")
    g = PhysicalGraph(db, uuid4().hex, staged=True)
    g.register(source)
    g.call_exact("register_point", relation=target, point_key=1)
    observed = g.call_exact("read_model_input", model_event="m", read=dict(event="q", relation=source))
    concurrent.execute(f"ALTER TABLE {target} ADD CHECK (n > 0)")
    with pytest.raises(psycopg.Error, match="unsupported staged target"):
        g.record_branch(observed, "m", lambda _: {"n": 1}, "choose",
                        write=dict(event="w", relation=target, values={"id": 1}),
                        own=dict(event="own", relation=target, filter={"id": 1}),
                        key="n", column="n")
    assert g.call_exact("get_event", event="m") is None
    assert concurrent.execute(f"TABLE {target}").fetchall() == []


def test_open_staged_graph_is_atomic(db, concurrent, history):
    source, target, _ = history
    configure_graph_plans(db, "compact")
    g = PhysicalGraph(db, uuid4().hex, create=False)
    registrations = [dict(relation=source), dict(relation=target, point_key=1)]
    with pytest.raises(psycopg.Error, match="requires an integer"):
        g.call_exact("open_staged_graph", relations=[registrations[0], dict(relation=target, point_key=None)])
    with pytest.raises(psycopg.Error, match="graph missing"):
        g.snapshot()
    assert g.call_exact("open_staged_graph", relations=registrations)["relations"] == [source, target]
    with pytest.raises(psycopg.Error, match="belongs to another session"):
        PhysicalGraph(concurrent, g.transaction_id, create=False).snapshot()
    with pytest.raises(psycopg.Error, match="registered complete point key"):
        g.read("outside", target, filter={"id": 2})
    g.read("inside", target, filter={"id": 1})
    g.release()


def test_upgrade_from_120(db):
    name = "upgrade_14d_"+uuid4().hex
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with psycopg.connect(make_conninfo(admin.info.dsn, dbname=name), autocommit=True) as owner, \
                 psycopg.connect(make_conninfo(db.info.dsn, dbname=name), autocommit=True) as user:
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.20'")
                user.execute("CREATE TABLE src(id int PRIMARY KEY)")
                user.execute("CREATE TABLE dest(id int PRIMARY KEY,n numeric)")
                old = PhysicalGraph(user, uuid4().hex, staged=True)
                old.register("public.src")
                old.read("q", "public.src")
                freeze(old)
                tx = LogicalTransaction.adopt(old)
                original = commit_once(tx)
                assert original["status"] == "COMMITTED"
                owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.21'")
                assert commit_once(tx)["digest"] == original["digest"]
                assert commit_physical(staged(user, "public.src", "public.dest"))["status"] == "COMMITTED"
        finally:
            admin.execute(f"DROP DATABASE {name}")


def test_batch_initial_read_preserves_provenance(db, history):
    source, target, _ = history
    db.execute(f"INSERT INTO {source} SELECT i, i, 'extra' FROM generate_series(2, 128) i")
    records = []
    for mode in ("off", "on"):
        db.execute(f"SET branchlab_g0.batch_initial_reads = {mode}")
        g = PhysicalGraph(db, uuid4().hex, staged=True)
        try:
            for relation in (source, target):
                g.register(relation)
            q = g.read("query", source, filter={"id": 1})
            g.invoke_llm("consumer", lambda context: {"size": len(context["inputs"][0]["value"])},
                         "count", inputs=[q])
            sig = g.snapshot()
            nodes = {n["id"]: n for n in sig["nodes"]}
            reads = sorted((str(nodes[e["src"]]["record"]) for e in sig["edges"]
                            if e["type"] == "READ" and e["dst"] == q))
            records.append((g.record(q)["result_ref"], reads))
            assert len(reads) == 128 * 3
            g.seal()
        finally:
            g.release()
    assert records[0] == records[1]
