"""Actual PostgreSQL waits. Barriers never wait for a lock-blocked commit."""
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from time import sleep

import psycopg
import pytest
from psycopg import sql

from benchmarks.task13.engines.occ import OCC
from benchmarks.task13.engines.two_pl import TwoPL
from benchmarks.task13.oracle import waiting
from benchmarks.task13.runner import run
from benchmarks.task13.workloads import ENGINES, Stop, now, ms
from test_effective_data_sets import db
from test_conflict_validation import concurrent
from test_task13_baselines import begin, fixture, save


def blocked(observer, actor, blocker):
    start = now()
    while ms(start) < 2000:
        if waiting(observer, actor.info.backend_pid, blocker.info.backend_pid):
            return
        sleep(.002)
    pytest.fail("pg_locks did not confirm blocking")


def connect():
    return psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True)


def test_occ_wait_uses_post_lock_snapshot(db, concurrent, fixture):
    r = fixture.relations[0]
    e = begin(db, fixture)
    e.read("q", r)
    with connect() as observer, ThreadPoolExecutor(1) as pool:
        with concurrent.transaction():
            concurrent.execute(sql.SQL("UPDATE {} SET price=price").format(r.ident))
            future = pool.submit(e.finish)
            blocked(observer, db, concurrent)
        with pytest.raises(Stop, match="READ_CONFLICT"):
            future.result(timeout=4)
        e.cancel()
    assert e.trace["locked_snapshot"]


@pytest.mark.parametrize("cls", [TwoPL, OCC])
@pytest.mark.parametrize("rollback", [True, False])
def test_held_until_end(db, concurrent, fixture, cls, rollback):
    e = begin(db, fixture, cls)
    r = fixture.relations[0]
    e.read("q", r)
    if cls is OCC:
        e.lock()
        e.certify()
    with connect() as observer, ThreadPoolExecutor(1) as pool:
        with observer.transaction():
            observer.execute(sql.SQL("LOCK TABLE {} IN SHARE MODE NOWAIT").format(r.ident))
        job = pool.submit(concurrent.execute, sql.SQL("UPDATE {} SET price=9000 WHERE id='A'").format(r.ident))
        try:
            blocked(observer, concurrent, db)
            assert not job.done()
            if cls is TwoPL:
                def inside(event, request):
                    assert waiting(observer, concurrent.info.backend_pid, db.info.backend_pid)
                    return {"id": 1}
                e.calls.model = inside
                e.invoke("m", "locked", inputs=["q"])
        finally:
            if rollback:
                e.cancel()
            else:
                e.commit()
        assert job.result(timeout=4).rowcount == 1
    assert db.info.transaction_status.name == "IDLE"


@pytest.mark.parametrize("cls", [OCC, TwoPL])
def test_write_skew_and_phantom(db, concurrent, fixture, cls):
    # Both transactions may add a distinct ID iff the shared set is empty.
    dest = fixture.relations[-1]
    left = begin(db, fixture, cls)
    left.read("first", dest)
    with connect() as observer, ThreadPoolExecutor(1) as pool:
        future = pool.submit(begin, concurrent, fixture, cls)
        if cls is TwoPL:
            blocked(observer, concurrent, db)
        else:
            right = future.result(timeout=2)
            right.read("first", dest)
            assert not right.values["first"]
            right.insert("add", dest, dict(id=2, server_id="A", logistics_id="X"))
        left.insert("add", dest, dict(id=1, server_id="A", logistics_id="X"))
        assert left.finish() == "COMMITTED"
        if cls is TwoPL:
            right = future.result(timeout=3)
            right.read("first", dest)
            assert right.values["first"]
            assert right.finish() == "COMMITTED"
        else:
            with pytest.raises(Stop, match="READ_CONFLICT"):
                right.finish()
            right.cancel()
    assert db.execute(sql.SQL("SELECT id FROM {}").format(dest.ident)).fetchall() == [(1,)]


def test_lock_timeout_cancel_and_recovery(db, concurrent, fixture):
    r = fixture.relations[0]
    with connect() as observer, ThreadPoolExecutor(1) as pool, concurrent.transaction():
        concurrent.execute(sql.SQL("LOCK TABLE {} IN ROW EXCLUSIVE MODE").format(r.ident))
        db.execute("SET lock_timeout='80ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            begin(db, fixture, TwoPL)
        db.execute("ROLLBACK")
        db.execute("SET lock_timeout='3s'")
        future = pool.submit(begin, db, fixture, TwoPL)
        blocked(observer, db, concurrent)
        db.cancel()
        with pytest.raises(psycopg.errors.QueryCanceled):
            future.result(timeout=3)
        db.execute("ROLLBACK")
    assert db.execute("SELECT 1").fetchone() == (1,)


def test_database_deadlock_releases_victim(db, concurrent, fixture):
    a, b, _ = fixture.relations
    barrier = Barrier(2)
    def opposite(conn, first, second):
        try:
            with conn.transaction():
                for r in (first, second):
                    conn.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(r.ident))
                    if r == first:
                        barrier.wait(timeout=3)
            return "done"
        except psycopg.errors.DeadlockDetected as err:
            return err.sqlstate
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(opposite, db, a, b), pool.submit(opposite, concurrent, b, a)]
        assert sorted(job.result(timeout=6) for job in jobs) == ["40P01", "done"]


@pytest.mark.parametrize("change", ["ddl", "recreate", "privilege"])
def test_catalog_recheck(db, concurrent, fixture, change):
    rel = fixture.relations[0]
    if change == "privilege":
        with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as owner:
            owner.execute(sql.SQL("ALTER TABLE {} OWNER TO CURRENT_USER").format(rel.ident))
            owner.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(rel.ident, sql.Identifier(db.info.user)))
    e = begin(db, fixture)
    e.read("q", rel)
    if change == "ddl":
        concurrent.execute(sql.SQL("ALTER TABLE {} ADD COLUMN k int").format(rel.ident))
    elif change == "recreate":
        concurrent.execute(sql.SQL("DROP TABLE {}").format(rel.ident))
        concurrent.execute(sql.SQL("CREATE TABLE {}(id text PRIMARY KEY,price int,memory int,weight int,brand text)").format(rel.ident))
    else:
        with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as owner:
            owner.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(rel.ident, sql.Identifier(db.info.user)))
    with pytest.raises((Stop, psycopg.errors.InsufficientPrivilege)):
        e.finish()
    e.cancel()


@pytest.mark.parametrize("mode", ENGINES)
def test_shared_agents(db, fixture, mode):
    barrier = Barrier(2)
    def worker(key):
        with connect() as actor, connect() as observer:
            return run(actor, observer, replace(fixture, order_id=key), mode, barrier=barrier)
    with ThreadPoolExecutor(2) as pool:
        rows = list(pool.map(worker, [1001, 1002]))
    window = (max(s["end_ns"] for s in rows)-min(s["start_ns"] for s in rows))/1e9
    save("shared", dict(engine=mode, rows=rows, window_s=window, throughput=2/window,
                        successful_per_s=sum(s["outcome"] == "COMMITTED" for s in rows)/window))
    assert all(s["oracle_pass"] and s["outcome"] == "COMMITTED" for s in rows), [s["reason"] for s in rows]
    assert db.execute(sql.SQL("SELECT count(*) FROM {}").format(fixture.relations[-1].ident)).fetchone()[0] == 2
