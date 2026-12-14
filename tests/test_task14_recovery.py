"""A retry may reuse pure decisions, never a prior graph or its publication."""
from dataclasses import replace

import pytest
from psycopg import sql

from benchmarks.task13.concurrent_agents import configure_graph_plans, setup
from benchmarks.task13.engines.branchlab import BranchLab
from benchmarks.task13.local_inference import Procurement
from benchmarks.task13.stream import Stream, expected
from benchmarks.task13.workloads import cleanup
from test_conflict_validation import concurrent
from test_effective_data_sets import db
from test_task13_point_results import engine


@pytest.mark.parametrize("mode,change,decision", [
    ("exact", "n=2", "recompute"), ("adaptive", "n=2", "guard"),
    ("adaptive", "id=7", "recompute"), ("adaptive", "note='new'", "guard"),
])
def test_replay_recertifies_new_graph(db, concurrent, mode, change, decision):
    task = replace(setup(db, 1, False, True, Stream(2, "move", (), mode)), job_id=1)
    configure_graph_plans(db, mode)
    try:
        first = engine(db, task, BranchLab)
        first.calls.delay["model"] = 5
        first.begin()
        task.execute(first, lambda _: None)
        concurrent.execute(sql.SQL("UPDATE {} SET " + change).format(sql.Identifier(task.schema, "items0")))
        assert first.finish() == "REFRESH_REQUIRED"
        first.cancel()
        second = engine(db, task, BranchLab)
        second.previous_choices = first.recorded_choices
        second.begin()
        task.execute(second, lambda _: None)
        decisions = second.trace["choice_decisions"]
        assert [x["decision"] for x in decisions] == [decision, "exact"]
        assert len(second.trace["calls"]) == int(decision == "recompute")
        assert first.graph.transaction_id != second.graph.transaction_id
        assert second.finish() == "COMMITTED"
        assert db.execute(sql.SQL("TABLE {}").format(task.destination(0).ident)).fetchall() == [
            (1, 7 if change == "id=7" else 1)]
    finally:
        cleanup(db, task)


def test_cheap_model_and_collision(db, concurrent):
    task = replace(setup(db, 1, False, True, Stream(1, "guard", (), "adaptive")), job_id=1)
    configure_graph_plans(db, task.execution)
    try:
        actor = engine(db, task, BranchLab)
        actor.begin()
        source = task.workflow[0][1]
        actor.previous_choices = {"m0": dict(source=source, graph="old", node=1, model_ms=.001, check_ms=.01)}
        task.execute(actor, lambda _: None)
        assert actor.trace["choice_decisions"][0]["decision"] == "cheap_restart"
        concurrent.execute(sql.SQL("INSERT INTO {} VALUES (1,99)").format(task.destination(0).ident))
        assert actor.finish() == "WRITE_BLOCKED"
        actor.cancel()
        assert db.execute(sql.SQL("TABLE {}").format(task.destination(0).ident)).fetchall() == [(1, 99)]
    finally:
        cleanup(db, task)


def test_contract_uses_current_upstream_choice():
    view = dict(inputs=[dict(value=[dict(id="A", weight=35), dict(id="B", weight=20)]),
                        dict(value=dict(server="B")), dict(value=[dict(id="X", max_weight=30)])])
    assert Procurement.can_reuse("L2", view, dict(logistics="X"))
    view["inputs"][1]["value"]["server"] = "A"
    assert not Procurement.can_reuse("L2", view, dict(logistics="X"))


def test_two_writers_commit_order():
    history = [dict(branch=b, id=2, status="COMMITTED", commit_timestamp=t)
               for b, t in [(0, "03"), (1, "01")]]
    assert expected(history, "02", 4) == [1, 2, 1, 1]
    assert expected(history, "04", 4) == [2, 2, 1, 1]
    with pytest.raises(RuntimeError, match="ambiguous"):
        expected(history, "03", 4)


def test_report_rejects_choice_from_unrelated_graph():
    from benchmarks.task13.stream_report import audit_choices
    job = dict(actual=[1], trace=[
        dict(graph="old", status="REFRESH_REQUIRED", physical_status="REFRESH_REQUIRED",
             calls=[dict(kind="model", ok=True, event="m0", output=dict(id=1))],
             choice_decisions=[dict(event="m0", decision="initial", selected_id=1,
                                    observed_node=1, model_ms=10, check_ms=.1)]),
        dict(graph="new", status="COMMITTED", calls=[],
             choice_decisions=[dict(event="m0", decision="guard", source_node=1,
                                    source_graph="old", selected_id=1, row_count=1)])])
    assert audit_choices(job, "adaptive")["guard"] == 1
    job["trace"][1]["choice_decisions"][0]["source_graph"] = "unrelated"
    with pytest.raises(ValueError, match="lineage"):
        audit_choices(job, "adaptive")


def test_parallel_retry_overlaps_models_and_recertifies(db, concurrent, monkeypatch):
    from threading import Barrier
    from benchmarks.task13.workloads import Calls

    task = replace(setup(db, 1, False, True, Stream(2, "move", (), "parallel")), job_id=1)
    configure_graph_plans(db, task.execution)
    sources = [sql.Identifier(task.schema, f"items{i}") for i in range(2)]
    try:
        first = engine(db, task, BranchLab)
        first.calls.delay["model"] = 5
        first.begin()
        task.execute(first, lambda _: None)
        for table in sources:
            concurrent.execute(sql.SQL("UPDATE {} SET id=2").format(table))
        assert first.finish() == "REFRESH_REQUIRED"
        first.cancel()

        barrier = Barrier(2, timeout=5)
        model = Calls.model
        def overlapping(self, event, context):
            barrier.wait()
            return model(self, event, context)
        monkeypatch.setattr(Calls, "model", overlapping)
        second = engine(db, task, BranchLab)
        second.previous_choices = first.recorded_choices
        second.parallel_retry = True
        second.begin()
        task.execute(second, lambda _: None)
        assert [c["event"] for c in second.trace["calls"]] == ["m0", "m1"]
        concurrent.execute(sql.SQL("UPDATE {} SET id=3").format(sources[0]))
        assert second.finish() == "REFRESH_REQUIRED"
        for i in range(2):
            assert db.execute(sql.SQL("TABLE {}").format(task.destination(i).ident)).fetchall() == []
        second.cancel()
    finally:
        cleanup(db, task)
