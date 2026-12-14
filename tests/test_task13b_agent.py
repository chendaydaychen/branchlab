"""Exercise true conflicts through the common Agent adapters."""
import pytest

from benchmarks.task13.runner import run
from benchmarks.task13.mechanism_benchmark import Procurement
from benchmarks.task13.workloads import cleanup, setup, setup_branches
from test_effective_data_sets import db
from test_conflict_validation import concurrent


def test_direct_certification_refuses_stale_activation(db, concurrent):
    task = Procurement(setup(db, 2).schema, execution="post_activation")
    try:
        result = run(db, concurrent, task, "BL-Semantic", "M", diagnose=True)
        assert result["outcome"] == "COMMITTED" and result["oracle_pass"]
        assert [writer["status"] for writer in result["writers"]] == ["COMMITTED", "COMMITTED"]
        assert result["actual_business_rows"] == [(1001, "B", "Y")]
        trace, = result["trace"]
        assert [c["status"] for c in trace["certificates"]] == ["REFRESH_REQUIRED", "COMMITTED"]
    finally:
        cleanup(db, task)


@pytest.mark.parametrize("scenario,engine,calls,restarts,repairs", [
    ("P", "BL-Raw", 6, 1, 0), ("P", "C1", 3, 0, 0),
    ("G", "C1", 6, 1, 0), ("G", "C1+C2", 3, 0, 0),
    ("F", "C1+C2", 6, 1, 0), ("F", "BL-Semantic", 5, 0, 1),
    ("LATE_F", "T-OCC", 6, 1, 0), ("LATE_F", "BL-Semantic", 5, 0, 1),
])
def test_procurement_ablation(db, concurrent, scenario, engine, calls, restarts, repairs):
    task = setup(db, 4, inventory=True)
    try:
        sample = run(db, concurrent, task, engine, scenario)
        assert sample["outcome"] == "COMMITTED" and sample["oracle_pass"], sample["reason"]
        assert (sample["model_calls"], sample["whole_restarts"], sample["local_repairs"]) == (calls, restarts, repairs)
        assert sample["actual_business_rows"] == [(1001, "B" if scenario.endswith("F") else "A", "X")]
    finally:
        cleanup(db, task)


@pytest.mark.parametrize("engine,calls,new_id", [("T-2PL", 4, 1), ("T-OCC", 8, 2), ("BL-Semantic", 5, 2)])
def test_independent_branch_conflict(db, concurrent, engine, calls, new_id):
    task = setup_branches(db, 4, validated=True, full_range=True)
    try:
        sample = run(db, concurrent, task, engine, "BRANCH_MOVE")
        assert sample["outcome"] == "COMMITTED" and sample["oracle_pass"], sample["reason"]
        assert sample["model_calls"] == calls
        assert sample["actual_business_rows"] == [[(new_id,)], [(1,)], [(1,)], [(1,)]]
    finally:
        cleanup(db, task)


@pytest.mark.parametrize("engine", ["T-2PL", "T-OCC", "BL-Semantic"])
@pytest.mark.parametrize("scenario", ["N", "BUDGET"])
def test_shared_budget(db, concurrent, engine, scenario):
    task = setup_branches(db, 4, validated=True, shared_budget=True)
    try:
        sample = run(db, concurrent, task, engine, scenario)
        expected = "NO_SOLUTION" if scenario == "BUDGET" and engine != "T-2PL" else "COMMITTED"
        assert sample["outcome"] == expected and sample["oracle_pass"], sample["reason"]
        if expected == "NO_SOLUTION":
            assert sample["actual_business_rows"] == [[], [], [], []]
    finally:
        cleanup(db, task)
