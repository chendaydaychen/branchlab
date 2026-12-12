"""Check attempt accounting, real receipts and bounded retry decisions."""
import pytest
from psycopg import sql

from benchmarks.task13.runner import run
from test_task13_baselines import fixture
from test_effective_data_sets import db
from test_conflict_validation import concurrent


@pytest.mark.parametrize("engine", ["T-OCC", "BL-Raw"])
def test_restart_budget(db, concurrent, fixture, engine):
    result = run(db, concurrent, fixture, engine, "F", recoveries=0)
    assert result["outcome"] in ("READ_CONFLICT", "REFRESH_REQUIRED")
    assert result["oracle_pass"]
    assert (result["attempts"], result["whole_restarts"], result["model_calls"]) == (1, 0, 2)


@pytest.mark.parametrize("engine", ["T-2PL", "T-OCC"])
@pytest.mark.parametrize("fault", ["receipt", "lost_ack"])
def test_atomic_receipt_and_ack_recovery(db, concurrent, fixture, engine, fault):
    result = run(db, concurrent, fixture, engine, fault=fault)
    receipts = concurrent.execute(sql.SQL("SELECT count(*) FROM {}").format(
        sql.Identifier(fixture.schema, "receipts"))).fetchone()[0]
    assert result["oracle_pass"] and result["attempts"] == 1
    assert (result["outcome"], receipts) == (
        ("COMMITTED", 1) if fault == "lost_ack" else ("DB_ERROR", 0))
    if fault == "lost_ack":
        assert result["trace"][0]["ack_recovered"]


@pytest.mark.parametrize("engine", ["T-2PL", "T-OCC", "BL-Raw", "BL-Semantic"])
def test_model_wait_in_end_to_end_time(db, concurrent, fixture, engine):
    result = run(db, concurrent, fixture, engine, model_delay=20)
    assert result["oracle_pass"]
    assert result["model_calls"] == 2 and result["model_ms"] >= 40
    assert result["logical_total_ms"] >= result["initial_execution_ms"] >= result["model_ms"]
    assert result["plan_calls"] == (3 if engine == "BL-Semantic" else 0)
    if engine == "T-2PL":
        assert result["lock_hold_ms"] >= result["model_ms"]
