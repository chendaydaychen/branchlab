from dataclasses import replace
import pytest
from branchlab.branch_queries import Branch, BranchQueryEngine, Delta, Query, QueryResult, canonical
from branchlab.evaluation_batches import EvaluationBatch, branch_local_join
from branchlab.candidate_commit import compare, make_contract


def world():
    return {"A": {"price": 760, "seats": 5, "departure": 10, "baggage": 20},
            "B": {"price": 730, "seats": 5, "departure": 11, "baggage": 20},
            "C": {"price": 850, "seats": 5, "departure": 9, "baggage": 20},
            "order": {"owner": "u1", "status": "active", "authorized": True,
                      "confirmation_version": 1, "note": "original", "flight": "old", "price": 0}}


def test_sealed_inputs_and_manifest():
    rows = {"x": {"price": 2}}
    branches = [Branch("a"), Branch("b", (Delta.make("d", "x", "adjust", field="price", amount=-1),))]
    batch = EvaluationBatch(rows, branches, Query(aggregate="min", field="price"))
    rows["x"]["price"] = 999
    branches.clear()
    manifest = batch.manifest
    manifest["members"].clear()
    assert batch.compare_min(batch.evaluate())["winner"] == "b"
    assert len(batch.manifest["members"]) == 2


def test_membership_and_tamper_fail_closed():
    batch = EvaluationBatch({"x": {"v": 1}}, [Branch("a"), Branch("b")], Query(aggregate="min", field="v"))
    results = batch.evaluate()
    with pytest.raises(ValueError):
        batch.compare_min({"a": results["a"]})
    results["a"] = QueryResult("0", results["a"].evidence_json)
    with pytest.raises(ValueError):
        batch.compare_min(results)


def test_reference_invalidation_and_bundle():
    from branchlab.shared_computations import verify_bundle_integrity
    engine = BranchQueryEngine({"x": {"v": 1}}, evidence_format="reference")
    branch, query = Branch("a"), Query(aggregate="sum", field="v")
    result = engine.execute(branch, query)
    cid = result.evidence["computation_id"]
    bundle = engine.cache.evidence_bundle([cid])
    assert len(bundle["dependencies"]) == 2
    assert verify_bundle_integrity(bundle)
    import copy
    tampered = copy.deepcopy(bundle)
    next(iter(tampered["dependencies"].values()))["content"] = "forged"
    assert not verify_bundle_integrity(tampered)
    assert engine.verify_result(branch, query, result)
    engine.cache.invalidate_computation(result.evidence["public_parent"])
    assert not engine.verify_result(branch, query, result)
    assert engine.cache.active_record(cid) is None
    with pytest.raises(ValueError):
        engine.cache.evidence_bundle([cid])


def test_join_does_not_mix_private_states():
    engine = BranchQueryEngine({"x": {"fk": "p", "v": 1}, "p": {"fk": "p", "v": 9}})
    branches = [Branch("a", (Delta.make("d", "x", "adjust", field="v", amount=10),)),
                Branch("b", (Delta.make("d", "x", "adjust", field="v", amount=20),))]
    left = engine.execute_many(branches, Query(keys=("x",)))
    right = engine.execute_many(branches, Query(keys=("p",)))
    joined = branch_local_join(left, right, "fk", "fk")
    assert [joined[b][0]["left"]["row"]["v"] for b in ("a", "b")] == [11, 21]
    with pytest.raises(ValueError):
        branch_local_join(left, {"a": right["b"], "b": right["a"]}, "fk", "fk")


@pytest.mark.parametrize("price,expected", [(800, None), (700, "C"), (801, None)])
def test_previously_ineligible_members_remain_in_comparison(price, expected):
    initial = world()
    initial["A"]["price"] = initial["B"]["price"] = 900
    initial["C"]["price"] = price
    comparison, _ = compare(initial, (("A", "A"), ("B", "B"), ("C", "C")))
    assert comparison["winner"] == ("C" if price <= 800 else None)
    assert set(comparison["values"]) == {"A", "B", "C"}


def test_original_winner_and_ranking_change():
    initial = world()
    contract = make_contract(initial, (("A", "A"), ("B", "B"), ("C", "C")))
    assert contract.confirmed_winner == "B"
    initial["A"]["price"] = 690
    comparison, _ = compare(initial, contract.templates)
    assert comparison["winner"] == "A"


def test_contract_tamper_rejected_before_publication():
    import os
    from uuid import uuid4

    dsn = os.environ.get("BRANCHLAB_TASK_DSN")
    if not dsn:
        pytest.skip("PostgreSQL fixture required")
    import psycopg
    from branchlab.candidate_commit import setup, publish, SCHEMA
    initial = world()
    contract = make_contract(initial, (("A", "A"), ("B", "B"), ("C", "C")))
    test_id = uuid4().hex
    with psycopg.connect(dsn) as db:
        setup(db)
        db.execute(f"INSERT INTO {SCHEMA}.world VALUES (%s,0,%s::jsonb)", (test_id, canonical(initial)))
        result = publish(db, test_id, 0, replace(contract, confirmed_winner="A"), "branchlab")
        assert result["reason"] == "original_evidence_invalid"
        assert db.execute(f"SELECT count(*) FROM {SCHEMA}.publication WHERE id=%s", (test_id,)).fetchone()[0] == 0
        db.rollback()
