from dataclasses import replace
import json
import random
import pytest
from branchlab.branch_queries import Branch, BranchQueryEngine, Delta, Query, QueryResult, independent_query


@pytest.mark.parametrize('seed',range(5))
def test_dispatch_reference_delta_algebra_matches_private_materialization(seed):
    from copy import deepcopy
    from branchlab.transaction_protocol import private_dispatch_checks,TaskContract,WriteIntent
    rng=random.Random(seed)
    for case in range(40):
        facts={i:(i,rng.randrange(4),rng.randrange(13),rng.randrange(100)) for i in range(rng.randrange(1,20))}
        prices={i:rng.randrange(101) for i in range(4) if rng.random()>.2}
        contract=TaskContract(minimum_remaining=rng.randrange(3,8),maximum_payment=rng.randrange(1000))
        intents=tuple(WriteIntent(str(c),tuple((key,rng.randrange(1,9)) for key in rng.sample(list(facts)+[100],rng.randrange(1,min(4,len(facts)+1)+1)))) for c in range(5))
        original=deepcopy(facts);actual=private_dispatch_checks(facts,prices,contract,intents)
        feasible={};payments={};scores={};deltas=[]
        for c,intent in enumerate(intents):
            private={key:list(row) for key,row in facts.items()};ok=True;pay=0
            for key,units in intent.deductions:
                if key not in facts or facts[key][1] not in prices:
                    ok=False;continue
                private[key][2]-=units;pay+=units*prices[private[key][1]]
                deltas.append((c,*private[key]))
            feasible[intent.branch]=ok and all(r[2]>=contract.minimum_remaining and r[1] in prices for r in private.values()) and pay<=contract.maximum_payment
            payments[intent.branch]=pay
            scores[c]=sum(r[2]*prices.get(r[1],0) for r in private.values() if r[2]>=3)
        assert actual==(feasible,payments,scores,deltas),(seed,case)
        assert facts==original


@pytest.mark.parametrize("aggregate", ["rows", "count", "sum", "min"])
@pytest.mark.parametrize("keys", [None, (), ("0", "1", "new")])
def test_private_corrections_match_full_view(aggregate, keys):
    rows = {str(i): {"quantity": i + 10, "group": i % 2} for i in range(40)}
    branches = [Branch("plain"), Branch("change", (
        Delta.make("a", "0", "adjust", field="quantity", amount=-9),
        Delta.make("b", "0", "adjust", field="quantity", amount=3),
        Delta.make("c", "1", "delete"),
        Delta.make("d", "new", "insert", row={"quantity": 12, "group": 1}),
        Delta.make("e", "2", "replace", row={"quantity": 100, "group": 1})))]
    query = Query(keys=keys, predicates=(("quantity", "ge", 10), ("group", "eq", 1)),
                  aggregate=aggregate, field="quantity", order_by="quantity", projection=("quantity",))
    engine = BranchQueryEngine(rows)
    for branch in branches:
        result = engine.execute(branch, query)
        assert result.value == independent_query(rows, branch, query)
        assert engine.verify_result(branch, query, result)
        kinds = {d["kind"] for d in result.evidence["dependencies"]}
        assert kinds == {"complete_query_range", "branch_private_operations"}
        tampered = result.evidence
        tampered["dependencies"] = []
        assert not engine.verify_result(branch, query, QueryResult(result.value_json, json.dumps(tampered)))
        assert not engine.verify_result(replace(branch, branch_id="other"), query, result)
        assert not BranchQueryEngine(rows).verify_result(branch, query, result)
    assert engine.metrics["public_scan_executions"] == 1
    assert engine.metrics["public_filter_executions"] == 1
    assert rows["0"]["quantity"] == 10


def test_order_minimum_insert_delete_and_immutable_results():
    rows = {"a": {"price": 10}, "b": {"price": 20}}
    branch = Branch("b", (Delta.make("1", "a", "delete"), Delta.make("2", "c", "insert", row={"price": 1})))
    engine = BranchQueryEngine(rows)
    assert engine.execute(branch, Query(aggregate="min", field="price")).value == 1
    result = engine.execute(branch, Query(order_by="price"))
    value = result.value
    value[0]["row"]["price"] = 99
    assert result.value[0]["row"]["price"] == 1
    assert engine.metrics["public_filter_executions"] == 1
    engine.cache.invalidate_namespace(engine.snapshot_id)
    assert not engine.verify_result(branch, Query(order_by="price"), result)


def test_varied_plans_against_independent_materialization():
    rng = random.Random(101)
    rows = {str(i): {"v": rng.randint(1, 100)} for i in range(100)}
    engine = BranchQueryEngine(rows)
    for index in range(30):
        keys = rng.sample(list(rows), 3)
        branch = Branch(str(index), tuple(Delta.make(str(j), key, "adjust", field="v", amount=rng.randint(-20, 20)) for j, key in enumerate(keys)))
        query = Query(predicates=(("v", "le", 60),), aggregate=["rows", "count", "sum", "min"][index % 4], field="v")
        assert engine.execute(branch, query).value == independent_query(rows, branch, query)
    assert engine.metrics["public_scan_executions"] == 1
    assert engine.metrics["public_filter_executions"] == 1


@pytest.mark.parametrize("operations", [
    (Delta.make("1", "missing", "delete"),),
    (Delta.make("1", "a", "insert", row={}),),
    (Delta.make("1", "a", "replace", row=3),),
    (Delta.make("1", "a", "adjust", field="v", amount=True),),
    (Delta.make("1", "a", "delete"), Delta.make("1", "a", "insert", row={})),
    (Delta.make("1", "a", "unknown"),)])
def test_invalid_operations_fail_closed(operations):
    with pytest.raises(ValueError):
        BranchQueryEngine({"a": {"v": 1}}).execute(Branch("x", operations), Query(keys=()))


def test_unsupported_plan_and_duplicate_branch():
    with pytest.raises(ValueError):
        Query(aggregate="median")
    with pytest.raises(ValueError):
        Query(predicates=(("v", "regex", "a"),))
    with pytest.raises(ValueError):
        BranchQueryEngine({}).execute_many([Branch("x"), Branch("x")], Query())


@pytest.mark.parametrize("sharing", [False, True])
@pytest.mark.parametrize("correction", [False, True])
def test_optimization_controls_preserve_results_and_evidence(sharing, correction):
    rows = {str(i): {"v": i} for i in range(20)}
    branches = [Branch("a", (Delta.make("1", "0", "delete"),)),
                Branch("b", (Delta.make("1", "new", "insert", row={"v": 100}),))]
    engine = BranchQueryEngine(rows, share_public=sharing, private_correction=correction, profile=True)
    saved = []
    for branch in branches:
        for query in (Query(aggregate="sum", field="v"), Query(order_by="v")):
            result = engine.execute(branch, query)
            saved.append((branch, query, result))
    for branch, query, result in saved:
        assert engine.verify_result(branch, query, result)
        assert result.value == independent_query(rows, branch, query)
    assert engine.metrics["public_scan_executions"] == (1 if sharing else 4)
    assert engine.metrics["private_rows_materialized"] == (4 if correction else 80)
    assert engine.metrics["full_private_filter_rows"] == (0 if correction else 80)
    assert engine.metrics["public_filter_executions"] == ((1 if sharing else 4) if correction else 0)
    assert all(v["cpu_ns"] >= 0 and v["wall_ns"] >= 0 for v in engine.phase_costs.values())
    assert not engine._phase_stack


def test_profile_default_is_disabled():
    engine = BranchQueryEngine({"a": {"v": 1}})
    engine.execute(Branch("a"), Query())
    assert engine.phase_costs == {}
