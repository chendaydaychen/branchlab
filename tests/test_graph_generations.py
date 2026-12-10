"""Managed 09C lifecycle on PostgreSQL with independently committed changes."""
import os
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.graph_generations import LogicalTransaction, repair_until_observed_valid
from branchlab.physical_graph import PhysicalGraph
from examples.graph_generations import run_order
from test_conflict_validation import concurrent
from test_effective_data_sets import db
from test_private_write_set import freeze, staged


EMPTY = {"version": 1, "rules": []}
EMPTY_REUSE = {"version": 1, "contracts": []}


def rr(db):
    db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")


def adopt_graph(staged, db):
    graph, table = staged()
    db.execute(f"INSERT INTO {table} VALUES (1,1,'outside')")
    graph.read("read", table)
    graph.stage_insert("write", table, {"id": 2, "n": 2, "t": None})
    graph.read("own", table)
    freeze(graph)
    return graph, table


def start(transaction):
    generation = transaction.get()["generation"]
    rr(transaction.db)
    result = transaction.call("begin_transaction_round", expected_generation=generation)
    assert result["status"] == "REPAIR_STARTED"
    return result, dict(expected_generation=generation, attempt_id=result["attempt_id"])


def finish(transaction, args):
    while transaction.call("advance_transaction_repair", **args)["status"] != "READY_TO_FINISH":
        pass
    result = transaction.call("finish_transaction_repair", **args)
    transaction.db.commit()
    return result


def core(transaction, args, plan=EMPTY):
    return transaction.call("build_candidate_core", **args, plan=plan, origin="stub")


def semantics(transaction, args, reuse=EMPTY_REUSE):
    return transaction.call("build_candidate_semantics", **args, svn_plan=EMPTY, reuse_plan=reuse, origin="stub")


@pytest.fixture
def managed(staged, db):
    graph, table = adopt_graph(staged, db)
    transaction = LogicalTransaction.adopt(graph, task={"purpose": "test generation"}, max_repairs=1)
    yield graph, table, transaction
    db.rollback()
    try:
        generation = transaction.get()["generation"]
    except psycopg.Error as error:
        assert "missing or ambiguous repair metadata" in str(error)
    else:
        transaction.call("cancel_transaction", expected_generation=generation)


def test_g01_g02_adopt_isolation_no_change(managed, db, concurrent):
    graph, table, txn = managed
    initial = txn.get()
    with pytest.raises(psycopg.Error, match="managed"):
        LogicalTransaction.adopt(graph)
    with pytest.raises(psycopg.Error, match="missing"):
        LogicalTransaction(concurrent, txn.id).get()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute("SELECT * FROM branchlab_g0.logical_transactions")
    concurrent.execute(f"UPDATE {table} SET n=n WHERE id=1")
    rr(db)
    result = txn.call("begin_transaction_round", expected_generation=0)
    assert result["status"] == "NO_REPAIR_NEEDED"
    assert not result["authoritative_for_commit"]
    assert result["report"]["stats"]["validation_call_count"] == 1
    assert result["report"]["validation_report"]["version_changes"]
    assert result["report"]["validation_report"]["private_write_observations"]
    with pytest.raises(psycopg.Error, match="already observed"), db.transaction():
        txn.call("begin_transaction_round", expected_generation=0)
    db.commit()
    assert txn.get() == initial


def test_g01_adopt_rejects_unbuilt_and_legacy(staged, db):
    graph, table = staged()
    graph.read("q", table)
    with pytest.raises(psycopg.Error, match="committed complete G2"):
        LogicalTransaction.adopt(graph)
    legacy = PhysicalGraph(db, uuid4().hex)
    try:
        legacy.register(table)
        legacy.read("q", table)
        freeze(legacy)
        with pytest.raises(psycopg.Error, match="staged source"):
            LogicalTransaction.adopt(legacy)
    finally:
        legacy.release()


@pytest.mark.parametrize("scenario", ["two_repairs", "late_collision"])
def test_g03_g04_g05_g09_real_order(db, scenario):
    result = run_order(db, scenario=scenario)
    versions = result["versions"]
    assert versions[0]["pws"]["intents"][0]["row_value"]["server_id"] == "B"
    assert versions[0]["pws"]["intents"][0]["row_value"]["logistics_id"] == "X"
    assert result["original_pws"]["intents"][0]["row_value"]["server_id"] == "A"
    first = result["loop"]["rounds"][0]
    assert [r["event"] for r in first["model_calls"]] == ["L1"]
    assert first["finish"]["counts"]["REUSE_SEMANTIC"] == 1
    if scenario == "late_collision":
        assert result["loop"]["status"] == "WRITE_BLOCKED" and result["business_rows"][0][1] == "external"
        return
    assert versions[1]["pws"]["intents"][0]["row_value"]["logistics_id"] == "Y"
    assert result["loop"]["transaction"]["generation"] == 2
    assert result["loop"]["rounds"][1]["observation"]["active_graph"] == versions[0]["state"]["active_graph"]
    assert result["loop"]["rounds"][2]["observation"]["active_graph"] == versions[1]["state"]["active_graph"]
    assert "L2" in [r["event"] for r in result["loop"]["rounds"][1]["model_calls"]]
    assert not result["business_rows"]


def test_g04_g06_g07_g08_build_and_activation_atomic(managed, db, concurrent):
    original, table, txn = managed
    concurrent.execute(f"UPDATE {table} SET n=10 WHERE id=1")
    result, args = start(txn)
    scratch = PhysicalGraph(db, result["scratch_graph"], create=False)
    with pytest.raises(psycopg.Error, match="committed finished"), db.transaction():
        core(txn, args)
    finish(txn, args)
    with pytest.raises(psycopg.Error, match="frozen G1"):
        semantics(txn, args)
    ctx = txn.call("get_candidate_context", **args, phase="core")
    assert ctx["graph"] == scratch.transaction_id
    assert ctx["task"] == {"purpose": "test generation"}
    with pytest.raises(psycopg.Error):
        core(txn, args, {"version": 2, "rules": []})
    assert txn.get()["generations"][-1]["stage"] == "G0_READY"
    assert core(txn, args)["status"] == "G1_READY"
    assert core(txn, args)["duplicate"]
    with pytest.raises(psycopg.Error, match="different candidate core"):
        txn.call("build_candidate_core", **args, plan=EMPTY, origin="model")
    with pytest.raises(psycopg.Error, match="version"):
        semantics(txn, args, {"version": 2, "contracts": []})
    assert txn.get()["generations"][-1]["stage"] == "G1_READY"
    assert semantics(txn, args)["status"] == "READY"
    assert semantics(txn, args)["duplicate"]
    db.execute("BEGIN; SAVEPOINT before_activation")
    txn.call("activate_candidate", **args)
    assert txn.get()["generation"] == 1
    db.execute("ROLLBACK TO before_activation; COMMIT")
    assert txn.get()["active_graph"] == original.transaction_id
    assert txn.call("activate_candidate", **args)["generation"] == 1
    for op in ("discard_repair", "release", "propagate_invalidations", "begin_repair", "build_semantic_graph"):
        for graph in (original, scratch):
            with pytest.raises(psycopg.Error, match="managed"):
                graph.call(op)
    with pytest.raises(psycopg.Error, match="stale"):
        txn.call("activate_candidate", **args)
    with pytest.raises(psycopg.Error, match="missing"):
        txn.call("discard_candidate", **dict(args, expected_generation=1))
    states = [g["state"] for g in txn.get()["generations"]]
    assert states == ["RETIRED", "ACTIVE"]


def test_g07_injected_activation_failure(managed, db, concurrent):
    graph, table, txn = managed
    concurrent.execute(f"UPDATE {table} SET n=10 WHERE id=1")
    _, args = start(txn)
    finish(txn, args)
    core(txn, args)
    semantics(txn, args)
    dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn:
        pytest.skip("fault injection requires admin")
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute("""CREATE FUNCTION branchlab_g0.test_activation_fail() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN IF NEW.generation > OLD.generation THEN RAISE EXCEPTION 'injected activation fault'; END IF;
            RETURN NEW; END $$""")
        admin.execute("""CREATE TRIGGER test_activation_fail BEFORE UPDATE ON branchlab_g0.logical_transactions
            FOR EACH ROW EXECUTE FUNCTION branchlab_g0.test_activation_fail()""")
        try:
            with pytest.raises(psycopg.Error, match="injected activation fault"):
                txn.call("activate_candidate", **args)
            assert txn.get()["active_graph"] == graph.transaction_id
            assert txn.get()["generations"][-1]["state"] == "READY"
        finally:
            admin.execute("DROP TRIGGER test_activation_fail ON branchlab_g0.logical_transactions")
            admin.execute("DROP FUNCTION branchlab_g0.test_activation_fail()")


def test_g10_g11_partial_commit_discard_budget_cancel(managed, db, concurrent):
    graph, table, txn = managed
    concurrent.execute(f"UPDATE {table} SET n=10 WHERE id=1")
    _, args = start(txn)
    txn.call("advance_transaction_repair", **args)
    db.commit()
    rr(db)
    with pytest.raises(psycopg.Error, match="expired"):
        txn.call("advance_transaction_repair", **args)
    db.rollback()
    txn.call("discard_candidate", **args)
    result = repair_until_observed_valid(txn, lambda *_: pytest.fail("unexpected model call"))
    assert result["status"] == "REPAIR_LIMIT"
    assert txn.get()["attempts_started"] == 1
    db.execute("BEGIN")
    txn.call("cancel_transaction", expected_generation=0)
    db.rollback()
    assert txn.get()["active_graph"] == graph.transaction_id
    txn.call("cancel_transaction", expected_generation=0)
    with pytest.raises(psycopg.Error, match="missing"):
        graph.snapshot()
    assert concurrent.execute(f"SELECT id,n FROM {table}").fetchall() == [(1,10)]


def test_g10_model_failure_rolls_back_managed_replay(staged, db, concurrent):
    graph, table = staged()
    db.execute(f"INSERT INTO {table} VALUES (1,1,'original')")
    read = graph.read("read", table)
    graph.invoke_llm("choose", lambda _: {"id": 1}, "choose", inputs=[read])
    freeze(graph)
    txn = LogicalTransaction.adopt(graph)
    try:
        concurrent.execute(f"UPDATE {table} SET n=10")

        def fail(*_):
            raise TimeoutError("test model timeout")

        outcome = repair_until_observed_valid(txn, fail)
        assert outcome["status"] == "FAILED"
        assert outcome["error"] == "test model timeout"
        assert len(outcome["rounds"]) == len(outcome["rounds"][0]["model_calls"]) == 1
        state = txn.get()
        assert state["generation"] == state["attempts_started"] == 0
        assert len(state["generations"]) == 1
        assert state["active_graph"] == graph.transaction_id
    finally:
        txn.call("cancel_transaction", expected_generation=0)


def test_g12_upgrade_preserves_standalone(db):
    dsn = os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn:
        pytest.skip("isolated upgrade requires admin")
    name = "generation_upgrade_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with psycopg.connect(make_conninfo(dsn, dbname=name), autocommit=True) as owner:
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.8'")
                with psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"], dbname=name), autocommit=True) as user:
                    user.execute("CREATE TABLE public.item(id int PRIMARY KEY)")
                    graph = PhysicalGraph(user, "legacy")
                    graph.register("public.item")
                    graph.insert("real", "public.item", {"id":1})
                    history = graph.snapshot()
                    owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.9'")
                    assert graph.snapshot() == history
                    assert user.execute("TABLE public.item").fetchall() == [(1,)]
        finally:
            admin.execute(f"DROP DATABASE {name}")
