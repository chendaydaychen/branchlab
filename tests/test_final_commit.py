"""Real publication, raw certification and final lock ordering in PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
from time import monotonic, sleep
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.final_commit import commit_once, repair_to_commit
from branchlab.graph_generations import LogicalTransaction
from branchlab.physical_graph import PhysicalGraph
from test_conflict_validation import concurrent
from test_effective_data_sets import db
from test_private_write_set import freeze


@pytest.fixture
def history(db):
    schema = "commit_test_" + uuid4().hex
    db.execute(f"CREATE SCHEMA {schema}")
    table, target = f"{schema}.source", f"{schema}.target"
    db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,n numeric, note text)")
    db.execute(f"CREATE TABLE {target}(id int PRIMARY KEY,n numeric)")
    db.execute(f"INSERT INTO {table} VALUES (1,1,'original')")

    def create(*, writes=2, source=table, where=None):
        graph = PhysicalGraph(db, uuid4().hex, staged=True)
        if source is not None:
            graph.register(source)
            graph.read("read", source, filter=where)
        if writes:
            graph.register(target)
            graph.read("before", target)
            for i in range(writes):
                graph.stage_insert(f"write{i}", target, {"id": i+1, "n": i+2})
            graph.read("after", target)
        freeze(graph)
        return graph, LogicalTransaction.adopt(graph)

    yield table, target, create
    db.rollback()
    db.execute(f"DROP SCHEMA {schema} CASCADE")


def publish(txn, mode="strict_version", **fields):
    return txn.call("try_commit_transaction", expected_generation=0, mode=mode, **fields)


def test_t01_protocol_and_session(history, db, concurrent):
    _, _, create = history
    _, txn = create()
    assert txn.call("try_commit_transaction", expected_generation=7)["status"] == "STALE_GENERATION"
    with pytest.raises(psycopg.Error, match="missing"):
        LogicalTransaction(concurrent, txn.id).call("get_commit_receipt")
    with pytest.raises(psycopg.Error, match="unknown field"):
        publish(txn, locks=[])
    with pytest.raises(psycopg.Error, match="top-level"):
        publish(txn)
    for sql in ("BEGIN ISOLATION LEVEL REPEATABLE READ", "BEGIN READ ONLY", "BEGIN; SAVEPOINT nested"):
        db.execute(sql)
        try:
            with pytest.raises(psycopg.Error):
                publish(txn)
        finally:
            db.rollback()


def test_t02_t06_atomic_visibility_rollback_and_terminal_retry(history, db, concurrent):
    _, target, create = history
    graph, txn = create()
    before = graph.snapshot()
    db.execute("BEGIN")
    pending = publish(txn)
    assert pending["status"] == txn.get()["status"] == txn.call("get_commit_receipt")["status"] == "PUBLISHED_PENDING_COMMIT"
    assert publish(txn) == pending
    assert concurrent.execute(f"TABLE {target}").fetchall() == []
    assert db.execute(f"SELECT count(*) FROM {target}").fetchone()[0] == 2
    db.rollback()
    assert txn.call("get_commit_receipt")["status"] == "NO_RECEIPT"
    assert concurrent.execute(f"TABLE {target}").fetchall() == []
    outcome = commit_once(txn)
    assert outcome["status"] == "COMMITTED", outcome
    assert [r["row_id"] for r in outcome["publication"]] == [{"id":1},{"id":2}]
    refs = [row["own_prefix"] for row in outcome["final_read_certificate"]["per_sql"]]
    ids = [row["intent_id"] for row in outcome["publication"]]
    assert refs == [[], [], [], ids[:1], ids]
    assert concurrent.execute(f"SELECT id FROM {target} ORDER BY id").fetchall() == [(1,), (2,)]
    assert graph.snapshot() == before
    assert commit_once(txn)["digest"] == outcome["digest"]
    assert commit_once(txn, "exact_refresh")["status"] == "DB_ERROR"
    for op in ("begin_transaction_round", "begin_transaction_refresh", "cancel_transaction"):
        with pytest.raises(psycopg.Error, match="terminal"):
            txn.call(op, expected_generation=0)


@pytest.mark.parametrize("restore", [False, True])
def test_t03_exact_versions(history, concurrent, restore):
    table, _, create = history
    graph, txn = create(writes=0)
    before = graph.snapshot()
    if restore:
        concurrent.execute(f"UPDATE {table} SET n=100")
    concurrent.execute(f"UPDATE {table} SET n=1")
    assert commit_once(txn)["status"] == "REFRESH_REQUIRED"
    result = commit_once(txn, "exact_refresh")
    assert result["status"] == "COMMITTED" and result["publication"] == []
    repair, = result["final_read_certificate"]["version_repair_entries"]
    assert repair["old_token"] != repair["new_token"]
    assert repair["new_token"] == concurrent.execute(
        f"SELECT pg_relation_filenode(tableoid)||':'||xmin||':'||ctid FROM {table}").fetchone()[0]
    assert before == graph.snapshot()


@pytest.mark.parametrize("change", ["nonmatching", "delete", "key", "filter_entry", "value", "scale"])
def test_t04_full_raw_frame(history, concurrent, change):
    table, target, create = history
    _, txn = create(where={"id": 2} if change == "filter_entry" else {"id": 1})
    statements = {
        "nonmatching": f"INSERT INTO {table} VALUES(9,9,'excluded')",
        "delete": f"DELETE FROM {table}",
        "key": f"UPDATE {table} SET id=2",
        "filter_entry": f"INSERT INTO {table} VALUES(2,2,NULL)",
        "value": f"UPDATE {table} SET note='changed'",
        "scale": f"UPDATE {table} SET n=1.00",
    }
    concurrent.execute(statements[change])
    assert commit_once(txn, "exact_refresh")["status"] == "REFRESH_REQUIRED"
    assert txn.call("get_commit_receipt")["status"] == "NO_RECEIPT"
    assert concurrent.execute(f"TABLE {target}").fetchall() == []


def test_t04_composite_exact_values(history, db):
    table, _, create = history
    composite = table + "_composite"
    db.execute(f"CREATE TABLE {composite}(id bigint, tag varchar, value numeric, optional bool, PRIMARY KEY(id,tag))")
    number = Decimal("9007199254740993.1234567890123456789")
    db.execute(f"INSERT INTO {composite} VALUES (%s,%s,%s,NULL)", (9007199254740993, "a", number))
    _, txn = create(writes=0, source=composite)
    result = commit_once(txn)
    assert result["status"] == "COMMITTED", result
    evidence, = result["final_read_certificate"]["external_row_evidence"]
    assert evidence["new_value"]["value"] == number and evidence["new_value"]["optional"] is None


@pytest.mark.parametrize("action,expected", [("commit","REFRESH_REQUIRED"),("rollback","COMMITTED"),("collision","WRITE_BLOCKED")])
def test_t07_wait_for_writer_then_scan(history, db, concurrent, action, expected):
    source, target, create = history
    _, txn = create()
    relation = target if action == "collision" else source
    oid = db.execute("SELECT %s::regclass::oid",(relation,)).fetchone()[0]
    concurrent.execute("BEGIN")
    if action == "collision":
        concurrent.execute(f"INSERT INTO {target} VALUES (1,200)")
    else:
        concurrent.execute(f"UPDATE {source} SET n=9")
    pid = db.info.backend_pid
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(commit_once,txn,lock_timeout_ms=7000)
        try:
            deadline = monotonic()+4
            while not concurrent.execute("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE pid=%s AND relation=%s AND NOT granted)",
                                         (pid,oid)).fetchone()[0]:
                assert monotonic() < deadline and not future.done()
                sleep(.01)
            concurrent.rollback() if action == "rollback" else concurrent.commit()
        finally:
            concurrent.rollback()
        outcome = future.result(timeout=8)
    assert outcome["status"] == expected, outcome


def test_t08_final_locks_hold_until_physical_commit(history, db, concurrent):
    source, target, create = history
    _, txn = create()
    db.execute("BEGIN")
    try:
        assert publish(txn)["status"] == "PUBLISHED_PENDING_COMMIT"
        assert concurrent.execute(f"TABLE {target}").fetchall() == []
        for statement in (f"UPDATE {source} SET n=4", f"DELETE FROM {source}",
                          f"INSERT INTO {target} VALUES (10,10)"):
            with pytest.raises(psycopg.errors.LockNotAvailable), concurrent.transaction():
                concurrent.execute("SET LOCAL lock_timeout='80ms'")
                concurrent.execute(statement)
        db.commit()
    finally:
        db.rollback()
    concurrent.execute(f"UPDATE {source} SET n=4")
    assert concurrent.execute(f"SELECT count(*) FROM {target}").fetchone()[0] == 2


def test_t09_receipt_failure_rolls_back_all_inserts(history, concurrent):
    _, target, create = history
    graph, txn = create()
    before = graph.snapshot()
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
        admin.execute("""CREATE FUNCTION branchlab_g0.test_receipt_failure() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN RAISE EXCEPTION 'injected receipt failure'; END $$""")
        admin.execute("CREATE TRIGGER test_receipt_failure BEFORE INSERT ON branchlab_g0.commit_receipts "
                      "FOR EACH ROW EXECUTE FUNCTION branchlab_g0.test_receipt_failure()")
        try:
            result = commit_once(txn)
            assert result["status"] == "DB_ERROR" and result["sqlstate"] == "P0001"
            assert txn.call("get_commit_receipt")["status"] == "NO_RECEIPT"
            assert concurrent.execute(f"TABLE {target}").fetchall() == []
            assert graph.snapshot() == before
        finally:
            admin.execute("DROP TRIGGER test_receipt_failure ON branchlab_g0.commit_receipts")
            admin.execute("DROP FUNCTION branchlab_g0.test_receipt_failure()")
    assert commit_once(txn)["status"] == "COMMITTED"


def test_t10_two_managed_transcripts_reject_write_skew(history, db, concurrent):
    left, right, _ = history

    def participant(conn, read, write, key):
        g = PhysicalGraph(conn,uuid4().hex,staged=True)
        g.register(read)
        g.register(write)
        g.read("scan",read)
        values = {"id":key,"n":key}
        if write == left:
            values["note"] = "new"
        g.stage_insert("write",write,values)
        freeze(g)
        return LogicalTransaction.adopt(g)

    first = participant(db,left,right,2)
    second = participant(concurrent,right,left,3)
    assert commit_once(first)["status"] == "COMMITTED"
    assert commit_once(second)["status"] == "REFRESH_REQUIRED"
    assert db.execute(f"SELECT id FROM {left}").fetchall() == [(1,)]
    assert db.execute(f"SELECT id FROM {right}").fetchall() == [(2,)]


def test_t11_acl_and_unsupported_source(history, db):
    table, _, create = history
    floating = table + "_fp"
    db.execute(f"CREATE TABLE {floating}(id int PRIMARY KEY,v double precision)")
    _, txn = create(source=floating,writes=0)
    assert commit_once(txn)["status"] == "DB_ERROR"
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"],autocommit=True) as admin:
        admin.execute(f"ALTER TABLE {table} OWNER TO CURRENT_USER")
        admin.execute(f"GRANT SELECT ON {table} TO {db.info.user}")
        _, second = create(writes=0)
        assert commit_once(second)["sqlstate"] == "42501"


def test_t12_refresh_when_all_valid(history, concurrent):
    source, target, create = history
    _, txn = create()
    concurrent.execute(f"UPDATE {source} SET n=n")
    outcome = repair_to_commit(txn, lambda *_: pytest.fail("no models in this graph"))
    assert outcome["status"] == "COMMITTED", outcome
    assert [r["status"] for r in outcome["final_attempts"]] == ["REFRESH_REQUIRED","COMMITTED"]
    assert outcome["preparations"][0]["status"] == "NO_REPAIR_NEEDED"
    assert outcome["preparations"][1]["rounds"][0]["observation"]["report"]["invalid_node_ids"] == []
    assert outcome["result"]["generation"] == 1
    assert concurrent.execute(f"SELECT count(*) FROM {target}").fetchone()[0] == 2


def test_t01_t11_pending_candidate_and_lock_timeout(history, db, concurrent):
    source, target, create = history
    _, txn = create()
    concurrent.execute("BEGIN")
    try:
        concurrent.execute(f"UPDATE {source} SET n=9")
        wait = commit_once(txn,lock_timeout_ms=60)
        assert wait["status"] == "RETRYABLE_DB_ERROR" and wait["sqlstate"] == "55P03"
        concurrent.commit()
    finally:
        concurrent.rollback()
    db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    candidate = txn.call("begin_transaction_round",expected_generation=0)
    db.commit()
    assert candidate["status"] == "REPAIR_STARTED"
    assert commit_once(txn)["status"] == "CANDIDATE_PENDING"
    assert concurrent.execute(f"TABLE {target}").fetchall() == []
    txn.call("discard_candidate",expected_generation=0,attempt_id=candidate["attempt_id"])


def test_t06_corrupt_pre_read_keys_refused(history, concurrent):
    _, target, create = history
    graph, txn = create()
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"],autocommit=True) as admin:
        admin.execute("""UPDATE branchlab_g0.nodes SET body=jsonb_set(body,'{pre_read_keys}','[]')
                         WHERE graph=%s AND event='after'""", (graph.transaction_id,))
    assert commit_once(txn)["status"] == "UNVERIFIABLE"
    assert concurrent.execute(f"TABLE {target}").fetchall() == []


def test_t12_real_two_generation_publication(db):
    from examples.final_commit import order
    result = order(db)
    assert result["business_rows"] == [(1001,"B","Y")]
    final = result["outcome"]["result"]
    active = result["generations"][-1]
    assert final["generation"] == 2
    assert final["publication"][0]["intent_id"] == active["pws"]["intents"][0]["intent_id"]
    assert final["publication"][0]["intent_id"] != result["original_pws"]["intents"][0]["intent_id"]


def test_t01_upgrade_19_to_110(db):
    dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    name = "commit_upgrade_" + uuid4().hex
    with psycopg.connect(dsn,autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with psycopg.connect(make_conninfo(dsn, dbname=name),autocommit=True) as owner:
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.9'")
                with psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"],dbname=name),autocommit=True) as user:
                    user.execute("CREATE TABLE public.item(id int PRIMARY KEY)")
                    graph = PhysicalGraph(user, "upgrade", staged=True)
                    graph.register("public.item")
                    graph.stage_insert("write","public.item",{"id":7})
                    freeze(graph)
                    txn = LogicalTransaction.adopt(graph)
                    owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.10'")
                    assert commit_once(txn)["status"] == "COMMITTED"
                    assert user.execute("TABLE public.item").fetchall() == [(7,)]
        finally:
            admin.execute(f"DROP DATABASE {name}")
