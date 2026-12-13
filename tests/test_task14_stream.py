"""Deterministic mid-workflow changes and independent audit checks for 14A."""
from dataclasses import replace

import pytest
from psycopg import sql

from benchmarks.task13.concurrent_agents import setup
from benchmarks.task13.engines.branchlab import BranchLab
from benchmarks.task13.engines.occ import OCC
from benchmarks.task13.stream import Stream, expected
from benchmarks.task13.stream_report import exposed, ratio_interval
from benchmarks.task13.workloads import Stop, cleanup, now
from test_conflict_validation import concurrent
from test_effective_data_sets import db
from test_task13_point_results import engine


def test_serial_order():
    events = [dict(status="COMMITTED", id=2, commit_timestamp="03"),
              dict(status="DB_ERROR"), dict(status="COMMITTED", id=3, commit_timestamp="05")]
    assert expected(events, "02", 2) == [1, 1]
    assert expected(events, "04", 2) == [2, 1]
    assert expected(events, "06", 2) == [3, 1]
    with pytest.raises(RuntimeError, match="ambiguous"):
        expected(events, "03", 2)


def test_overlap_and_pairing():
    job = dict(trace=[dict(input_windows=[[0, 2], [9, 11]])])
    assert exposed(job, [dict(start_ns=3, end_ns=8)])
    assert not exposed(job, [dict(start_ns=1, end_ns=8), dict(start_ns=3, end_ns=10)])
    assert ratio_interval([1.3]*10)["bootstrap95"] == [1.3, 1.3]
    assert "bootstrap95" not in ratio_interval([1.2])


@pytest.mark.parametrize("cls", [BranchLab, OCC])
@pytest.mark.parametrize("kind", ["note", "guard", "move"])
def test_two_changes(db, concurrent, cls, kind):
    if db.execute("SHOW track_commit_timestamp").fetchone()[0] != "on":
        pytest.skip("requires commit timestamps")
    stream = Stream(4, kind, (0, 1))
    task = replace(setup(db, 1, False, True, stream), job_id=1)
    actor = engine(db, task, cls)
    try:
        actor.begin()
        task.execute(actor, lambda _: None)
        events = stream.write(concurrent, task, now())
        assert all(w["status"] == "COMMITTED" for w in events)
        if cls is OCC:
            with pytest.raises(Stop, match="READ_CONFLICT"):
                actor.finish()
            actor.cancel()
            job = dict(job_id=1, outcome="READ_CONFLICT")
        else:
            job = dict(job_id=1, outcome=actor.finish())
            assert job["outcome"] == "COMMITTED"
            assert actor.trace["local_repairs"] == int(kind == "move")
            calls = [c["event"] for c in actor.trace["calls"] if c["kind"] == "model"]
            assert calls == ["m0", "m1", "m2", "m3"] + (["m0"] if kind == "move" else [])
        stream.audit(concurrent, task, [job], events)
        assert job["oracle_pass"]
        if cls is OCC:
            concurrent.execute(sql.SQL("INSERT INTO {} VALUES (1,1)").format(task.destination(0).ident))
            stream.audit(concurrent, task, [job], events)
            assert not job["oracle_pass"]
    finally:
        cleanup(db, task)
