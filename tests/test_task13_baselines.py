"""Paired real transactions. Traces go to the configured external artifact root."""
import os
from decimal import Decimal
from pathlib import Path
from random import Random
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from branchlab.exact_json import dumps
from benchmarks.task13.engines.occ import OCC
from benchmarks.task13.engines.branchlab import BranchLab
from benchmarks.task13.engines.two_pl import TwoPL
from benchmarks.task13.runner import run
from benchmarks.task13.workloads import (ENGINES, Calls, Relation, Stop, cleanup, now, setup, setup_branches)
from test_effective_data_sets import db
from test_conflict_validation import concurrent


def save(name, data):
    if path := os.environ.get("TASK13_TRACE"):
        with (Path(path) / (name+".jsonl")).open("a") as f:
            f.write(dumps(data)+"\n")


@pytest.mark.parametrize("seed", range(13000, 13100))
def test_paired(db, concurrent, seed):
    rng = Random(seed)
    modes = list(ENGINES)
    rng.shuffle(modes)
    scenario = ("N", "P", "G", "F", "D", "J", "V", "W", "R", "U", "MOVE", "DELETE", "M",
                "NONE", "Z")[seed % 15]
    rows = rng.randint(2, 8)
    inputs = []
    for mode in modes:
        task = setup(db, rows, seed=seed, randomize=True)
        try:
            result = run(db, concurrent, task, mode, scenario, seed=seed, audit=True)
            save("paired", result)
            status = "MODEL_FAILED" if scenario == "Z" else "COMMITTED"
            if mode != "T-2PL":
                status = {"W": "WRITE_BLOCKED", "NONE": "NO_SOLUTION"}.get(scenario, status)
            assert result["oracle_pass"] and result["outcome"] == status, (mode, result.get("reason"))
            first = result["trace"][0]
            if status == "COMMITTED":
                assert result["trace"][-1]["receipt"] and result["commit_ms"] is not None
            if result["writers"]:
                w = result["writers"][0]
                if mode == "T-2PL":
                    assert w["blocked"] and w["acquired_ns"] > w["waiting_ns"]
                    assert w["status"] == ("DB_ERROR" if scenario == "W" else "COMMITTED")
                else:
                    assert w["status"] == "COMMITTED"
            calls = [c for c in first["calls"] if c["kind"] == "model"]
            inputs.append([[i["value"] for i in c["context"]["inputs"]] for c in calls[:2]])
            assert len(inputs[-1]) == 2
            if mode != "BL-Semantic":
                assert result["plan_calls"] == 0 and result["local_repairs"] == 0
            if mode == "BL-Raw" and scenario != "Z":
                plan = first["initial_plan"]
                assert plan["internal"] == plan["svn"]["rules"] == plan["pruning"]["rules"] == plan["reuse"]["contracts"] == []
            if mode in ("T-OCC", "BL-Raw") and scenario not in ("N", "Z", "W"):
                assert result["whole_restarts"] == (2 if scenario == "M" else 1)
                if scenario != "NONE":
                    assert result["model_calls"] == 2*result["attempts"]
            if mode == "BL-Semantic" and scenario in ("F", "D", "P", "G", "M"):
                assert result["local_repairs"] == {"F": 1, "D": 1, "M": 2}.get(scenario, 0)
                assert result["model_calls"] == {"F": 3, "D": 4, "M": 5}.get(scenario, 2)
        finally:
            cleanup(db, task)
    assert all(x == inputs[0] for x in inputs)


@pytest.mark.parametrize("targets,connected", [(1, False), (4, False), (4, True), (16, False), (16, True)])
def test_branches(db, concurrent, targets, connected):
    for mode in ENGINES:
        task = setup_branches(db, targets, connected)
        try:
            row = run(db, concurrent, task, mode, "SIGNAL")
            save("branches", row)
            assert row["outcome"] == "COMMITTED" and row["oracle_pass"], (mode, row["reason"])
            assert row["actual_business_rows"] == [[(1,)]]*targets
            assert all(len(c["context"]["inputs"]) == 2 for t in row["trace"] for c in t["calls"] if c["kind"] == "model")
        finally:
            cleanup(db, task)


@pytest.fixture
def fixture(db):
    task = setup(db, 3)
    try:
        yield task
    finally:
        if db.info.transaction_status.name != "IDLE":
            db.execute("ROLLBACK")
        cleanup(db, task)


def begin(db, task, cls=OCC, fault=None):
    t = dict(attempt=1, reads=[], publication=[], calls=[])
    engine = cls(db, task, Calls(t, now()+60*10**9, fault=fault), t, logical_id=str(uuid4()))
    engine.begin()
    return engine


@pytest.mark.parametrize("cls", [OCC, TwoPL])
def test_private_prefix_and_atomicity(db, concurrent, fixture, cls):
    rel = fixture.relations[-1]
    e = begin(db, fixture, cls, "insert2")
    e.read("empty", rel)
    e.insert("a", rel, dict(id=1, server_id="A", logistics_id="X"))
    e.read("own", rel)
    assert e.values["empty"] == [] and [x["id"] for x in e.values["own"]] == [1]
    assert not concurrent.execute(sql.SQL("TABLE {}").format(rel.ident)).fetchall()
    with pytest.raises(psycopg.errors.DivisionByZero):
        e.insert("b", rel, dict(id=2, server_id="B", logistics_id="X"))
        e.finish()
    e.cancel()
    assert not concurrent.execute(sql.SQL("TABLE {}").format(rel.ident)).fetchall()


@pytest.mark.parametrize("cls", [OCC, TwoPL])
def test_duplicate_key(db, fixture, cls):
    r = fixture.relations[-1]
    e = begin(db, fixture, cls)
    row = dict(id=1, server_id="A", logistics_id="X")
    e.insert("a", r, row)
    with pytest.raises(Stop, match="WRITE_BLOCKED"):
        e.insert("b", r, row)
    e.cancel()


@pytest.mark.parametrize("change", ["empty", "same", "nonmember", "delete", "move", "earlier"])
def test_occ_read_set(db, concurrent, fixture, change):
    e = begin(db, fixture)
    r, _, dst = fixture.relations
    if change == "empty":
        e.read("empty", dst)
        concurrent.execute(sql.SQL("INSERT INTO {} VALUES(9,'x','y')").format(dst.ident))
    else:
        e.read("old", r, filter={"id":"A"})
        query = {"same":"UPDATE {} SET price=price WHERE id='A'", "nonmember":"UPDATE {} SET weight=13 WHERE id='Z1'",
                 "delete":"DELETE FROM {} WHERE id='B'", "move":"UPDATE {} SET id='C' WHERE id='B'",
                 "earlier":"UPDATE {} SET price=9000 WHERE id='A'"}[change]
        concurrent.execute(sql.SQL(query).format(r.ident))
        if change == "earlier":
            e.read("new", r, filter={"id":"A"})
    with pytest.raises(Stop, match="READ_CONFLICT"):
        e.finish()
    e.cancel()
    assert e.trace["conflict_event"] == ("empty" if change == "empty" else "old")


@pytest.mark.parametrize("cls", [OCC, TwoPL, BranchLab])
def test_composite_order_and_decimal(db, fixture, cls):
    rel = Relation(fixture.schema, "typed")
    db.execute(sql.SQL("CREATE TABLE {}(a int,b text,n numeric, note text,PRIMARY KEY(a,b))").format(rel.ident))
    db.execute(sql.SQL("INSERT INTO {} VALUES(10,'雪',9007199254740993.010,NULL),"
                       "(2,'é',1.020,'x'),(2,'z',1.030,NULL)").format(rel.ident))
    from types import SimpleNamespace
    task = SimpleNamespace(schema=fixture.schema, relations=(rel,))
    trace = dict(attempt=1, reads=[], publication=[], calls=[])
    engine = cls(db, task, Calls(trace, now()+60*10**9), trace,
                 logical_id=str(uuid4()), semantic=False, remaining=0, activated=None)
    engine.begin()
    try:
        ref = engine.read("typed", rel)
        if cls is BranchLab:
            result = engine.graph.call_exact("get_execution_record", node=ref)["record"]["result_ref"]
        else:
            result = engine.values[ref]
        assert [(r["a"], r["b"]) for r in result] == [(2, "z"), (2, "é"), (10, "雪")]
        assert str(result[-1]["n"]) == str(Decimal("9007199254740993.010"))
        assert result[-1]["note"] is None
    finally:
        engine.cancel()
