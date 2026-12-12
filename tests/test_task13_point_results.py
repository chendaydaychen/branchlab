"""Point-mode safety on real shared relations."""
from dataclasses import replace
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from benchmarks.task13.concurrent_agents import setup
from benchmarks.task13.engines.branchlab import BranchLab
from benchmarks.task13.engines.occ import OCC
from benchmarks.task13.oracle import configure
from benchmarks.task13.workloads import Calls, Relation, Stop, cleanup, now
from branchlab.final_commit import repair_to_commit

from test_conflict_validation import concurrent
from test_effective_data_sets import db


def engine(db, task, cls):
    configure(db)
    trace = dict(attempt=1, calls=[], reads=[], publication=[], local_repairs=0)
    return cls(db, task, Calls(trace, now()+30*10**9), trace,
               logical_id=str(uuid4()), semantic=True, remaining=3, activated=None)


@pytest.mark.parametrize("cls", [BranchLab, OCC])
@pytest.mark.parametrize("external_key,status", [(1, "WRITE_BLOCKED"), (2, "COMMITTED")])
def test_shared_results(db, concurrent, cls, external_key, status):
    task = replace(setup(db, 2, False, True), job_id=1)
    actor = engine(db, task, cls)
    try:
        actor.begin()
        task.execute(actor, lambda _: None)
        concurrency_sql = sql.SQL("INSERT INTO {} VALUES (%s, 99)").format(task.destination(0).ident)
        concurrent.execute(concurrency_sql, (external_key,))
        try:
            actual = actor.finish()
        except Stop as error:
            actual = error.status
        assert actual == status
        if status != "COMMITTED":
            actor.cancel()
        rows = [concurrent.execute(sql.SQL("SELECT job_id,item_id FROM {} ORDER BY job_id")
                                  .format(task.destination(i).ident)).fetchall() for i in range(4)]
        assert rows == ([[(1, 99)], [], [], []] if external_key == 1
                        else [[(1, 1), (2, 99)], [(1, 1)], [(1, 1)], [(1, 1)]])
        assert actor.trace.get("local_repairs", 0) == 0
    finally:
        cleanup(db, task)


@pytest.mark.parametrize("cls", [BranchLab, OCC])
def test_point_contract_rejects_wider_or_other_keys(db, cls):
    task = replace(setup(db, 2, False, True), job_id=1)
    actor = engine(db, task, cls)
    try:
        actor.begin()
        table = task.destination(0)
        for args in ({}, {"filter": {"job_id": 2}}):
            with pytest.raises((Stop, psycopg.DatabaseError), match="registered complete point key"):
                actor.read("read", table, **args)
        with pytest.raises((Stop, psycopg.DatabaseError), match="registered complete point key"):
            actor.insert("write", table, {"job_id": 2, "item_id": 1})
        actor.cancel()
    finally:
        cleanup(db, task)


@pytest.mark.parametrize("replay", ["full", "frame"])
def test_native_repair_copies_scope(db, concurrent, replay):
    task = replace(setup(db, 2, False, True), job_id=1)
    actor = engine(db, task, BranchLab)
    try:
        actor.begin()
        task.execute(actor, lambda _: None)
        rel = Relation(task.schema, "items0")
        concurrent.execute(sql.SQL("UPDATE {} SET id=2 WHERE id=1").format(rel.ident))
        options = actor.freeze()
        result = repair_to_commit(actor.tx, actor.calls.model, mode="semantic_commit",
                                  observation_mode="incremental", sql_replay=replay,
                                  graph_materialization="batch", plan_update="validated", **options)
        assert result["status"] == "COMMITTED", result["preparations"][0].get("error")
        rounds = result["preparations"][0]["rounds"]
        assert sum("finish" in item for item in rounds) == 1
        assert concurrent.execute(sql.SQL("SELECT job_id,item_id FROM {}")
                                  .format(task.destination(0).ident)).fetchall() == [(1, 2)]
    finally:
        cleanup(db, task)
