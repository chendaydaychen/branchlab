"""14B: retain locked authority and repair budgets on the direct path."""
from dataclasses import replace

import pytest
from psycopg import sql

from benchmarks.task13.concurrent_agents import setup
from benchmarks.task13.engines.branchlab import BranchLab
from benchmarks.task13.stream import Stream
from benchmarks.task13.workloads import cleanup, now
from branchlab.final_commit import repair_to_commit
from test_conflict_validation import concurrent
from test_effective_data_sets import db
from test_task13_point_results import engine


@pytest.mark.parametrize("mode", ["direct", "fast"])
@pytest.mark.parametrize("change", ["none", "note", "guard", "move", "collision"])
def test_authority(db, concurrent, mode, change):
    stream = Stream(4, change, (0,), mode)
    task = replace(setup(db, 1, False, True, stream), job_id=1)
    actor = engine(db, task, BranchLab)
    try:
        actor.begin()
        task.execute(actor, lambda _: None)
        if change == "collision":
            concurrent.execute(sql.SQL("INSERT INTO {} VALUES (1,99)").format(task.destination(0).ident))
        elif change != "none":
            concurrent.execute(sql.SQL("UPDATE {} SET " + {
                "move": "id=2", "guard": "n=2", "note": "note='changed'"}[change]).format(
                    sql.Identifier(task.schema, "items0")))
        status = actor.finish()
        statuses = [c["status"] for c in actor.trace["certificates"]]
        rows = [concurrent.execute(sql.SQL("SELECT item_id FROM {}").format(
            task.destination(i).ident)).fetchall() for i in range(4)]
        if change == "collision":
            assert status == "WRITE_BLOCKED" and statuses == [status]
            assert rows == [[(99,)], [], [], []]
            actor.cancel()
            return
        assert status == "COMMITTED", actor.trace["reason"]
        assert rows == [[(2 if change == "move" else 1,)], [(1,)], [(1,)], [(1,)]]
        assert actor.trace["local_repairs"] == int(change == "move")
        if change != "move":
            assert not actor.trace["rounds"] and statuses == ["COMMITTED"]
        else:
            assert statuses == ["REFRESH_REQUIRED", "COMMITTED"]
            if mode == "fast":
                assert len(actor.trace["template_hits"]) == 3
                assert len(actor.trace["rounds"]) == 1
                decisions = dict(actor.trace["rounds"][0]["decisions"])
                assert decisions["q0"] == "SQL_FRAME_REFRESH"
                assert decisions["q1"] == "SQL_REUSE_EXACT"
    finally:
        cleanup(db, task)


@pytest.mark.parametrize("continual", [False, True])
def test_recheck_after_activation(db, concurrent, continual):
    # Nine branches cross the native 32-step boundary after m0.
    stream = Stream(9, "move", (0,), "fast")
    task = replace(setup(db, 1, False, True, stream), job_id=1)
    actor = engine(db, task, BranchLab)
    moved = []
    def update(_):
        if continual or len(moved) < 2:
            moved.append(concurrent.execute(sql.SQL("UPDATE {} SET id=id+1 RETURNING id").format(
                sql.Identifier(task.schema, "items0"))).fetchone()[0])
    actor.activated = update
    try:
        actor.begin()
        task.execute(actor, lambda _: None)
        update(None)
        status = actor.finish()
        assert status == ("REPAIR_LIMIT" if continual else "COMMITTED"), actor.trace["reason"]
        assert actor.trace["local_repairs"] == (3 if continual else 2)
        for r in actor.trace["rounds"]:
            if r["decisions"]:
                assert len(r["decisions"]) == 36
                assert sum(a["operation"] == "advance_transaction_batch" for a in r["api"]) == 3
        rows = [concurrent.execute(sql.SQL("SELECT item_id FROM {}").format(
            task.destination(i).ident)).fetchall() for i in range(9)]
        assert rows == ([[]]*9 if continual else [[(3,)]] + [[(1,)]]*8)
        if continual:
            actor.cancel()
    finally:
        cleanup(db, task)


def test_require_managed_semantics():
    with pytest.raises(ValueError, match="managed"):
        repair_to_commit(None, None, certify_first=True)
    with pytest.raises(ValueError, match="managed"):
        repair_to_commit(None, None, mode="semantic_commit", prepare=False, certify_first=True)
