"""Pair real full and incremental observations on a single RR snapshot."""
from decimal import Decimal
import os
from random import Random
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.graph_generations import LogicalTransaction, repair_until_observed_valid
from branchlab.final_commit import commit_once
from branchlab.physical_graph import PhysicalGraph
from test_conflict_validation import concurrent
from test_effective_data_sets import db
from test_private_write_set import freeze, staged


DECISION_FIELDS = (
    "effective_changed_data_node_ids", "effective_unverifiable_data_node_ids",
    "trigger_ids", "affected_svn_ids", "semantic_results", "physical_routes",
    "logical_checks", "logical_routes", "own_read_obligations",
    "private_write_observations", "write_obligations", "execution_dependencies",
)
PROPAGATION_FIELDS = (
    "node_states", "invalid_node_ids", "pending_node_ids", "valid_node_ids",
    "ready_invalid_node_ids", "blocked_invalid_node_ids", "repair_candidates",
    "eager_closure_node_ids", "unresolved_obligations",
)


def assert_equivalent(full, partial):
    assert full["snapshot"] == partial["snapshot"]
    assert partial["observation_mode"] == "ers_incremental"
    assert partial["full_physical_diagnostics_available"] is False
    for field in DECISION_FIELDS:
        assert partial[field] == full[field], field
    for field in ("changed_data_node_ids", "unverifiable_data_node_ids",
                  "pruned_changed_data_node_ids", "version_changes", "unverifiable_observations"):
        assert partial[field] is None
    stats = partial["observation_stats"]
    assert stats["compared_external_node_count"] == stats["effective_external_read_count"]
    assert stats["raw_external_read_count"] == (
        stats["compared_external_node_count"] + stats["skipped_pruned_external_node_count"])
    assert stats["raw_external_read_count"] == full["stats"]["external_read_data_node_count"]
    assert partial["authoritative_for_commit"] is False


@pytest.mark.parametrize("seed", range(1400, 1508))
def test_seeded_same_snapshot(db, concurrent, seed):
    rng = Random(seed)
    schema = "ers_" + uuid4().hex
    source, target = f"{schema}.src", f"{schema}.dst"
    db.execute(f"CREATE SCHEMA {schema}")
    graph = PhysicalGraph(db, uuid4().hex, staged=True)
    try:
        db.execute(f"CREATE TABLE {source}(id numeric, big bigint, tag varchar, flag bool, n numeric, note text, "
                   "PRIMARY KEY(id,big,tag,flag))")
        db.execute(f"CREATE TABLE {target}(id bigint PRIMARY KEY, note text)")
        key = 9007199254740993
        db.execute(f"INSERT INTO {source} VALUES(1.00,%s,'é',true,1.00,NULL),(2,%s,'汉字',false,2,'other')",
                   (key, key))
        graph.register(source)
        graph.register(target)
        if seed % 2:
            graph.read("before", target)
        graph.stage_insert("first", target, {"id": key, "note": "🧪"})
        graph.read("between", target)
        graph.stage_insert("second", target, {"id": key + 1, "note": None})
        if seed % 3:
            graph.read("after", target, filter={"note": None})
        for i in range(seed % 4 + 1):
            graph.call_exact("read", event=f"q{i}", relation=source,
                             filter=rng.choice([{}, {"note": None}, {"flag": True}]),
                             predicates=rng.choice([[], [{"column": "n", "op": "ge", "value": Decimal("1.0")}]]))
        freeze(graph)
        change = seed % 9
        statements = [
            None,
            f"UPDATE {source} SET n=n",
            f"UPDATE {source} SET n=-1 WHERE id=1",
            f"DELETE FROM {source} WHERE id=1",
            f"UPDATE {source} SET id=3 WHERE id=1",
            f"INSERT INTO {source} VALUES(9,{key},'new',true,9,NULL)",
            f"INSERT INTO {target} VALUES({key},'collision')",
            f"INSERT INTO {target} VALUES({key + 1},'later collision')",
            f"UPDATE {source} SET id=1.0000,n=1.0000 WHERE id=1",
        ]
        if statements[change]:
            concurrent.execute(statements[change])
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            full = graph.propagate_invalidations()
            partial = graph.propagate_invalidations_incremental()
            assert_equivalent(full["validation_report"], partial["validation_report"])
            assert partial["validation_report"]["effective_version_changes"] == full["validation_report"]["version_changes"]
            for field in PROPAGATION_FIELDS:
                assert partial[field] == full[field], field
    finally:
        graph.release()
        db.execute(f"DROP SCHEMA {schema} CASCADE")


def test_incremental_snapshot_and_new_writer(staged, db, concurrent):
    graph, table = staged()
    graph.read("empty", table, filter={"t": "yes"})
    freeze(graph)
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        first = graph.validate_conflicts()
        concurrent.execute(f"INSERT INTO {table} VALUES(1,1,'yes')")
        assert_equivalent(first, graph.validate_conflicts_incremental())
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        actual = graph.validate_conflicts_incremental()
        assert actual["logical_checks"][0]["added_keys"] == [{"id": 1}]
        assert actual["observation_stats"]["compared_external_node_count"] == 0


def test_incremental_managed_round_and_full_refresh(staged, db):
    graph, table = staged()
    graph.read("empty", table)
    freeze(graph)
    tx = LogicalTransaction.adopt(graph)
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(psycopg.Error), db.transaction():
            graph.validate_conflicts_incremental()
    run = repair_until_observed_valid(tx, None, observation_mode="incremental")
    assert run["status"] == "NO_REPAIR_NEEDED", run
    assert run["rounds"][0]["observation_mode"] == "ers_incremental"
    refresh = repair_until_observed_valid(tx, None, refresh=True, observation_mode="incremental")
    assert refresh["status"] == "NO_REFRESH_NEEDED", refresh
    assert refresh["rounds"][0]["observation_mode"] == "full_diagnostic"
    tx.call("cancel_transaction", expected_generation=0)


@pytest.mark.parametrize("assignment,guard", [
    ("brand='external'", None), ("price=9000", "TRUE"), ("weight=35", "FALSE"),
])
def test_pruned_order_and_complete_guard_bindings(db, concurrent, assignment, guard):
    from examples.physical_dependency_graph import run
    from examples.semantic_commit import build

    def check(graph):
        _, events, _ = build(graph)
        oid = graph.record(events["Q1"])["logical_dependencies"][0]["table_id"]
        table = db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0]
        concurrent.execute(f"UPDATE {table} SET {assignment} WHERE id='A'")
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            full = graph.propagate_invalidations()
            partial = graph.propagate_invalidations_incremental()
            f, s = full["validation_report"], partial["validation_report"]
            assert_equivalent(f, s)
            for field in PROPAGATION_FIELDS:
                assert partial[field] == full[field], field
            raw, effective = s["observation_stats"]["raw_external_read_count"], s["observation_stats"]["effective_external_read_count"]
            assert 0 < effective < raw
            assert s["effective_version_changes"][0]["data_node_ids"]
            if guard is None:
                assert f["pruned_changed_data_node_ids"]
                assert not s["trigger_ids"]
            else:
                assert guard in {r["result"] for r in s["semantic_results"]}
                if guard == "FALSE":
                    bindings = next(r["binding_observations"] for r in s["semantic_results"] if r["result"] == "FALSE")
                    assert len({b["table_id"] for b in bindings}) == 2
                    assert all(b["status"] == "PRESENT" for b in bindings)

    run(db, on_sealed=check, staged=True)


def test_batches_and_key_inventory_limit(staged, db, concurrent):
    graph, table = staged("id int PRIMARY KEY")
    db.execute(f"INSERT INTO {table} SELECT generate_series(1,257)")
    graph.read("read", table)
    freeze(graph)
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        report = graph.validate_conflicts_incremental()
        assert report["observation_stats"]["physical_query_count"] == 2
        assert report["observation_stats"]["physical_found_keys"] == 257
    concurrent.execute(f"INSERT INTO {table} SELECT generate_series(258,10001)")
    with pytest.raises(psycopg.Error, match="10000 visible rows"), db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        graph.validate_conflicts_incremental()
    concurrent.execute(f"DELETE FROM {table} WHERE id>257")
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        assert graph.validate_conflicts_incremental()["trigger_ids"] == []


def test_legacy_fallback_keeps_global_diagnostics(db, concurrent):
    graph = PhysicalGraph(db, uuid4().hex)
    table = "public.legacy_ers_" + uuid4().hex
    try:
        db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,n int)")
        db.execute(f"INSERT INTO {table} VALUES(1,1)")
        graph.register(table)
        graph.read("legacy", table)
        freeze(graph)
        concurrent.execute(f"UPDATE {table} SET n=2")
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            full = graph.validate_conflicts()
            fallback = graph.validate_conflicts_incremental()
            assert fallback["observation_mode"] == "full_diagnostic"
            assert fallback["fallback_reason"] == "legacy_execution"
            assert fallback["changed_data_node_ids"] == full["changed_data_node_ids"]
            assert fallback["effective_version_changes"] == full["version_changes"]
    finally:
        graph.release()
        db.execute(f"DROP TABLE {table}")


def test_ers_upgrade_preserves_receipt_and_validates_existing_graph(db):
    name = "ers_upgrade_" + uuid4().hex
    admin_dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    runner_dsn = os.environ["BRANCHLAB_G0_DSN"]
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with (psycopg.connect(make_conninfo(admin_dsn, dbname=name), autocommit=True) as owner,
                  psycopg.connect(make_conninfo(runner_dsn, dbname=name), autocommit=True) as runner):
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.13'")
                runner.execute("CREATE TABLE public.item(id int PRIMARY KEY)")
                published = PhysicalGraph(runner, "published", staged=True)
                published.register("public.item")
                published.stage_insert("insert", "public.item", {"id": 1})
                freeze(published)
                tx = LogicalTransaction.adopt(published)
                receipt = commit_once(tx)
                assert receipt["status"] == "COMMITTED"
                pending = PhysicalGraph(runner, "pending", staged=True)
                pending.register("public.item")
                pending.read("existing", "public.item")
                freeze(pending)
                owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.14'")
                assert commit_once(tx)["digest"] == receipt["digest"]
                with runner.transaction():
                    runner.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    assert_equivalent(pending.validate_conflicts(), pending.validate_conflicts_incremental())
        finally:
            admin.execute(f"DROP DATABASE {name}")


def test_incremental_repair_rebuilds_effective_plan_and_publishes(db, concurrent):
    from examples.graph_generations import candidate_contract
    from examples.local_reexecution import order_model
    from examples.physical_dependency_graph import run
    from examples.pruning_rules import example_model as pruning_model, TASK
    from examples.semantic_commit import build
    from examples.semantic_nodes import example_model as svn_model

    def check(graph):
        history, events, _ = build(graph)
        pws = graph.private_write_set()
        source_oid = graph.record(events["Q1"])["logical_dependencies"][0]["table_id"]
        target_oid = graph.record(events["Q3"])["logical_dependencies"][0]["table_id"]
        servers, orders = [db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0]
                           for oid in (source_oid, target_oid)]
        tx = LogicalTransaction.adopt(graph, task=TASK)
        concurrent.execute(f"UPDATE {servers} SET price=12000 WHERE id='A'")
        activations = []

        def after_activate(state):
            activations.append(state["generation"])
            if state["generation"] == 1:
                concurrent.execute(f"UPDATE {servers} SET weight=35 WHERE id='B'")

        result = repair_until_observed_valid(
            tx, order_model, pruning=pruning_model, svn=svn_model, reuse=candidate_contract,
            plan_origin="stub", after_activate=after_activate, observation_mode="incremental")
        assert result["status"] == "NO_REPAIR_NEEDED", result
        assert activations == [1, 2]
        assert [r["source"]["generation"] for r in result["rounds"]] == [0, 1, 2]
        assert all(r["observation_mode"] == "ers_incremental" for r in result["rounds"])
        assert all(r["model_calls"] for r in result["rounds"][:2])
        assert not result["rounds"][2]["model_calls"]
        assert graph.call_exact("snapshot") == history and graph.private_write_set() == pws
        assert commit_once(tx)["status"] == "COMMITTED"
        assert concurrent.execute(f"SELECT * FROM {orders}").fetchall() == [(1001, "B", "Y")]

    run(db, on_sealed=check, staged=True, managed=True, y_capacity=40)


def test_incremental_rejects_schema_change_and_untrusted_evidence(staged, db, concurrent):
    graph, table = staged()
    graph.read("read", table)
    freeze(graph)
    for mode in ("READ COMMITTED", "REPEATABLE READ READ ONLY"):
        with pytest.raises(psycopg.Error, match="read-write REPEATABLE READ|read-only transaction"), db.transaction():
            db.execute(f"SET TRANSACTION ISOLATION LEVEL {mode}")
            graph.validate_conflicts_incremental()
    with pytest.raises(psycopg.Error, match="never supplied evidence"), db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        graph.call_exact("validate_conflicts_incremental", frame=[])
    with pytest.raises(psycopg.Error, match="registered schema changed"), db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        db.execute("SELECT pg_current_snapshot()")
        concurrent.execute(f"ALTER TABLE {table} ADD COLUMN newer int")
        graph.validate_conflicts_incremental()


def test_required_read_cannot_disappear_from_frozen_ers(staged, db):
    graph, table = staged()
    db.execute(f"INSERT INTO {table} VALUES(1,1,'original')")
    graph.read("read", table)
    freeze(graph)
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
        admin.execute("UPDATE branchlab_g0.core_graphs SET physical_data_nodes='{}' WHERE graph=%s",
                      (graph.transaction_id,))
    with pytest.raises(psycopg.Error), db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        graph.validate_conflicts_incremental()
