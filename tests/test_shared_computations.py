from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock

import pytest

from branchlab.shared_computations import SharedReadCache, SourceDependency


def dependency(content="[]", snapshot="v0"):
    return SourceDependency("search", '{"origin":"NYC"}', content, snapshot)


@pytest.mark.parametrize("namespace,key,context", [
    ("v0", 'search:{"origin":"EWR"}', "ctx"),
    ("v1", 'search:{"origin":"NYC"}', "ctx"),
    ("v0", 'search:{"origin":"NYC"}', "other-policy"),
])
def test_c1_rejects_incompatible_scope_snapshot_context(namespace, key, context):
    cache = SharedReadCache()
    cache.put("v0", dependency().key, "[]", context="ctx")
    assert cache.get_record(namespace, key, context) is None


def test_c2_transitive_closure_and_descendant_invalidation():
    cache = SharedReadCache()
    first = cache.put("v0", dependency().key, "[]", context="ctx")
    second = cache.put("v0", "filter:{}", "[]", context="ctx", dependencies=(), parents=(first.computation_id,))
    third = cache.put("v0", "sort:{}", "[]", context="ctx", dependencies=(), parents=(second.computation_id,))
    assert third.dependencies == first.dependencies
    cache.register_consumer(third, "candidate-B", "cache_hit")
    assert cache.invalidate_computation(first.computation_id) == 3
    assert cache.get("v0", "sort:{}", "ctx") is None
    assert any(r["consumers"] for r in cache.audit())
    with pytest.raises(ValueError, match="invalidated parent"):
        cache.put("v0", "new:{}", "[]", context="ctx", dependencies=(), parents=(first.computation_id,))


def test_derived_cross_snapshot_and_missing_sources_rejected():
    cache = SharedReadCache()
    parent = cache.put("v0", dependency().key, "[]", context="ctx")
    with pytest.raises(ValueError, match="same snapshot"):
        cache.put("v1", "filter:{}", "[]", context="ctx", dependencies=(), parents=(parent.computation_id,))
    with pytest.raises(ValueError, match="requires source"):
        cache.put("v0", "untracked:{}", "[]", dependencies=())
    with pytest.raises(ValueError, match="dependency snapshot"):
        cache.put("v1", "mixed:{}", "[]", dependencies=(dependency(),))


def test_concurrent_same_key_has_one_producer_and_complete_consumers():
    cache, start, lock = SharedReadCache(), Barrier(8), Lock()
    executions = []
    def producer():
        with lock:
            executions.append(1)
        return "[]", (dependency(),)
    def consumer(i):
        start.wait(timeout=10)
        record, reused, waited = cache.resolve("v0", dependency().key, "ctx", producer)
        cache.register_consumer(record, str(i), "reuse" if reused else "read")
        return record, reused
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(consumer, range(8)))
    assert len(executions) == 1
    assert sum(reused for _, reused in results) == 7
    assert len({r.computation_id for r, _ in results}) == 1
    assert len(cache.audit()[0]["consumers"]) == 8


def test_waiting_consumer_failure_and_retry():
    cache, entered, release, waiting = SharedReadCache(), Event(), Event(), Event()
    def failing():
        entered.set()
        assert release.wait(10)
        raise RuntimeError("tool failure")
    with ThreadPoolExecutor(2) as pool:
        owner = pool.submit(cache.resolve, "v0", dependency().key, "ctx", failing)
        assert entered.wait(10)
        # Exercise the Future failure path with an explicit existing waiter.
        with cache._lock:
            future = next(iter(cache._pending.values()))
        original_result = future.result
        def await_result():
            waiting.set()
            return original_result()
        future.result = await_result
        waiter = pool.submit(cache.resolve, "v0", dependency().key, "ctx", failing)
        assert waiting.wait(10)
        release.set()
        for task in (owner, waiter):
            with pytest.raises(RuntimeError, match="tool failure"):
                task.result(timeout=10)
    assert cache.get("v0", dependency().key, "ctx") is None
    record, reused, _ = cache.resolve("v0", dependency().key, "ctx", lambda: ("[]", (dependency(),)))
    assert not reused and record.content == "[]"


def test_waiting_consumer_gets_provenance_without_running_its_producer():
    cache, entered, release, waiting = SharedReadCache(), Event(), Event(), Event()
    def producer():
        entered.set()
        assert release.wait(10)
        return "[]", (dependency(),)
    def forbidden():
        raise AssertionError("waiter executed duplicate read")
    with ThreadPoolExecutor(2) as pool:
        owner = pool.submit(cache.resolve, "v0", dependency().key, "ctx", producer)
        assert entered.wait(10)
        with cache._lock:
            future = next(iter(cache._pending.values()))
        original_result = future.result
        def await_result():
            waiting.set()
            return original_result()
        future.result = await_result
        waiter = pool.submit(cache.resolve, "v0", dependency().key, "ctx", forbidden)
        assert waiting.wait(10)
        release.set()
        first, _, _ = owner.result(timeout=10)
        second, reused, waited = waiter.result(timeout=10)
    assert first == second and second.dependencies == (dependency(),)
    assert reused and waited


def test_invalidation_during_flight_does_not_overwrite_fresh_result():
    cache, entered, release = SharedReadCache(), Event(), Event()
    def old():
        entered.set()
        assert release.wait(10)
        return "old", (dependency("old"),)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(cache.resolve, "v0", dependency().key, "ctx", old)
        assert entered.wait(10)
        cache.invalidate_namespace("v0")
        fresh, _, _ = cache.resolve("v0", dependency().key, "ctx", lambda: ("new", (dependency("new"),)))
        release.set()
        assert task.result(timeout=10)[0].content == "old"
    assert cache.get_record("v0", dependency().key, "ctx") == fresh


def test_replacing_parent_evicts_existing_derived_result():
    cache = SharedReadCache()
    parent = cache.put("v0", dependency().key, "old")
    cache.put("v0", "filter:{}", "old", dependencies=(), parents=(parent.computation_id,))
    cache.put("v0", dependency().key, "new")
    assert cache.get("v0", "filter:{}") is None
