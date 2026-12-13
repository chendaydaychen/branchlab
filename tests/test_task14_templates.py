"""14C independent workflow template lifecycle, binding and database authority."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from psycopg import sql

from benchmarks.task13.branch_templates import WorkflowTemplates, reuse_template
from benchmarks.task13.concurrent_agents import setup
from benchmarks.task13.engines.branchlab import BranchLab, branch_plans
from benchmarks.task13.stream import Stream
from benchmarks.task13.workloads import cleanup
from test_conflict_validation import concurrent
from test_effective_data_sets import db
from test_task13_point_results import engine


def test_single_producer_and_isolated_copies():
    cache = WorkflowTemplates()
    barrier = Barrier(8)

    def worker(index):
        trace = {}
        barrier.wait(timeout=5)
        with cache.acquire("v1", trace) as plans:
            if trace["template_source"] == "cold":
                for plan in plans.values():
                    plan["m0"] = [index]
            value = plans["svn"]["m0"][0]
        plans["svn"]["m0"].clear()
        return trace["template_source"], value

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(worker, range(8)))
    assert [s for s, _ in results].count("cold") == 1
    assert len({v for _, v in results}) == 1


def test_incomplete_or_failed_capture_not_published():
    cache = WorkflowTemplates()
    trace = {}
    with pytest.raises(RuntimeError):
        with cache.acquire("first", trace) as plans:
            for plan in plans.values():
                plan["m0"] = True
            raise RuntimeError("failed adoption")
    with cache.acquire("first", trace) as plans:
        assert trace["template_source"] == "cold"
        plans["svn"]["m0"] = True
    with cache.acquire("first", trace) as plans:
        assert trace["template_source"] == "cold"
        for plan in plans.values():
            plan["m0"] = True
    for key, expected in [("first", "shared"), ("second", "cold"), ("first", "cold")]:
        with cache.acquire(key, trace) as plans:
            assert trace["template_source"] == expected
            for plan in plans.values():
                plan["m0"] = True


@pytest.mark.parametrize("family", ["pruning", "svn", "reuse"])
def test_rebind_matches_fresh_generation(family):
    def view(base, table=100):
        return dict(protocol=dict(scope="independent_branch_v1"), family=family, needed=["m0"],
                    handles=dict(nodes=dict(q0=base, m0=base+1),
                                 edges=[dict(id=base+2, dst=base+1, type="DATA_FLOW")]),
                    nodes=[dict(event="q0", result=[dict(id=base+3, n=4, note="private")],
                                logical=[dict(table_id=table)])])

    def independent(v):
        return branch_plans(v, nonnegative=True)

    calls = []
    def provider(v):
        calls.append(v)
        return independent(v)

    plans, trace = {}, {}
    original = reuse_template(family, provider, trace, plans)(view(10))
    assert original == independent(view(10))
    assert "private" not in str(plans) and "row_id" not in str(plans)
    second = reuse_template(family, provider, trace, plans)
    assert second(view(50)) == independent(view(50))
    assert len(calls) == 1
    assert second(view(90, 101)) == independent(view(90, 101))
    assert len(calls) == 2
    if family == "svn":
        # The exact-score provider emits two rules per node. Never cache it
        # as a single-rule nonnegative template.
        fallback = {}
        generate = reuse_template(family, lambda v: branch_plans(v, nonnegative=False), {}, fallback)
        for base in (10, 50):
            assert len(generate(view(base))["plan"]["rules"]) == 2
            assert not fallback


@pytest.mark.parametrize("update", ["move", "collision", "guard"])
def test_cross_session_rebinding(db, concurrent, update):
    task = setup(db, 2, False, True, Stream(4, "move", (), "cold"))
    try:
        first = engine(db, replace(task, job_id=1), BranchLab)
        first.begin()
        first.task.execute(first, lambda _: None)
        assert first.finish() == "COMMITTED"
        assert first.trace["template_source"] == "cold"
        source = sql.Identifier(task.schema, "items0")
        db.execute(sql.SQL("UPDATE {} SET id=7, n=5, note='other'").format(source))
        second = engine(concurrent, replace(task, job_id=2), BranchLab)
        second.begin()
        second.task.execute(second, lambda _: None)
        if update == "collision":
            db.execute(sql.SQL("INSERT INTO {} VALUES (2,99)").format(task.destination(0).ident))
        elif update == "move":
            db.execute(sql.SQL("UPDATE {} SET id=8").format(source))
        else:
            db.execute(sql.SQL("UPDATE {} SET n=6").format(source))
        assert second.finish() == ("WRITE_BLOCKED" if update == "collision" else "COMMITTED")
        assert second.trace["template_source"] == "shared"
        assert not any(c["kind"] == "plan" for c in second.trace["calls"])
        assert second.trace["local_repairs"] == int(update == "move")
        if update == "collision":
            second.cancel()
        rows = [db.execute(sql.SQL("SELECT job_id,item_id FROM {} ORDER BY job_id").format(
            task.destination(i).ident)).fetchall() for i in range(4)]
        assert rows[0] == [(1, 1), (2, {"move": 8, "collision": 99, "guard": 7}[update])]
        assert rows[1:] == ([[(1, 1)]]*3 if update == "collision" else [[(1, 1), (2, 1)]]*3)
    finally:
        cleanup(db, task)
