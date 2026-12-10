"""Backend cache lifetime, revision revocation and same-snapshot SVN tests."""
import os
from random import Random
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.final_commit import commit_once
from branchlab.graph_generations import LogicalTransaction
from branchlab.physical_graph import PhysicalGraph
from test_conflict_validation import concurrent
from test_effective_data_sets import db


def freeze_case(db, seed):
    rng = Random(seed)
    graph = PhysicalGraph(db, uuid4().hex, staged=True)
    table = "public.frozen_" + uuid4().hex
    db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,n numeric,m numeric,tag text)")
    db.execute(f"INSERT INTO {table} VALUES(1,10,20,'one'),(2,10,20,'two')")
    oid = graph.register(table)["registered"]
    reader = graph.read("read", table, predicates=[{"column": "id", "op": "ge", "value": 1}] if seed % 2 else [])
    targets = [graph.invoke_llm(f"target{i}", lambda _: {}, "check numeric bounds", inputs=[reader])
               for i in range(1 + seed % 3)]
    graph.seal()
    graph.init_effective_sets()
    for i, target in enumerate(targets):
        graph.apply_pruning_plan({"version": 1, "rules": [{
            "source_sql_id": reader, "target_llm_id": target, "table_id": oid,
            "remove_columns": ["tag"] if i % 2 else ["id", "tag"],
        }]})
    graph.build_core_graph([reader])
    rules = []
    for i, target in enumerate(targets):
        for j in range(1 + rng.randrange(2)):
            binding = dict(name="n", source_sql_id=reader, table_id=oid, row_id={"id": 1}, column_id="n")
            other = dict(binding, name="m", row_id={"id": 2}, column_id="m")
            comparison = ["le", "lt", "ne"][rng.randrange(3)]
            value = {"op": comparison, "args": [{"ref": "n"}, {"ref": "m"}]}
            if j:
                value = {"op": "and", "args": [value, {"op": "not", "args": [
                    {"op": "lt", "args": [{"ref": "n"}, {"const": {"type": "numeric", "value": "0"}}]}
                ]}]}
            rules.append(dict(rule_id=f"r{i}_{j}", protected_result=target, bindings=[binding, other], predicate=value))
    graph.install_semantic_nodes({"version": 1, "rules": rules})
    graph.build_semantic_graph()
    return graph, table, LogicalTransaction.adopt(graph), len(rules)


def observe(tx, rollback=False):
    db = tx.db
    db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    try:
        result = tx.call("begin_transaction_round_incremental", expected_generation=0)
        db.execute("ROLLBACK" if rollback else "COMMIT")
        return result
    except BaseException:
        db.execute("ROLLBACK")
        raise


@pytest.mark.parametrize("seed", range(2500, 2600))
def test_frozen_current_guards_in_real_rounds(db, concurrent, seed):
    graph, table, tx, count = freeze_case(db, seed)
    try:
        revisions = set()
        allocated = set()
        for value, decision, state in [("11.000000000000000001", "TRUE", "MISS"), ("NULL", "UNKNOWN", "HIT"),
                                       ("20", "FALSE", "HIT"), ("12", "TRUE", "HIT")]:
            # At 20, lt and ne are FALSE but le remains TRUE.
            concurrent.execute(f"UPDATE {table} SET n={value} WHERE id=1")
            reply = observe(tx, rollback=decision != "TRUE")
            report = reply["report"]["validation_report"]
            metrics = report["frozen_runtime"]
            assert metrics["cache_state"] == state
            assert metrics["compiled_eval_count"] == count
            revisions.add(metrics["static_revision"])
            allocated.add(metrics["cache_bytes"])
            assert metrics["selector_build_count"] == (3 if state == "MISS" else 0)
            evaluations = report["semantic_results"]
            if decision == "FALSE":
                assert {r["result"] for r in evaluations} <= {"TRUE", "FALSE"}
            else:
                assert {r["result"] for r in evaluations} == {decision}
        assert len(revisions) == len(allocated) == 1
        receipt = commit_once(tx, "semantic_commit")
        assert receipt["status"] == "COMMITTED", receipt
        assert receipt["timings"]["frozen_runtime"]["cache_state"] == "HIT"
        assert receipt["timings"]["frozen_runtime"]["compiled_eval_count"] == count
        assert commit_once(tx, "semantic_commit")["digest"] == receipt["digest"]
    finally:
        if tx.get()["status"] != "COMMITTED":
            tx.call("cancel_transaction", expected_generation=0)
        db.execute(f"DROP TABLE {table}")


def test_frozen_rollback_and_metadata_revocation(db):
    graph, table, tx, _ = freeze_case(db, 3)
    try:
        def metrics(rollback=False):
            return observe(tx, rollback)["report"]["validation_report"]["frozen_runtime"]

        assert metrics(True)["cache_state"] == "MISS"
        first = metrics()
        assert first["cache_state"] == "MISS"
        with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db.execute("DELETE FROM branchlab_g0.frozen_graph_revisions")
            for catalog, column in (
                ("nodes", "body"), ("edges", "type"), ("shared_sets", "size"), ("set_positions", "position"),
                ("edge_effective_sets", "mask"), ("core_graphs", "physical_data_nodes"),
                ("semantic_plans", "plan"), ("semantic_nodes", "definition"), ("semantic_graphs", "stats"),
                ("semantic_route_coverage", "svn_id"), ("relations", "signature"),
            ):
                with admin.transaction(force_rollback=True):
                    admin.execute(f"UPDATE branchlab_g0.{catalog} SET {column}={column} WHERE graph=%s",
                                  (graph.transaction_id,))
                assert metrics()["static_revision"] == first["static_revision"]
                admin.execute(f"UPDATE branchlab_g0.{catalog} SET {column}={column} WHERE graph=%s",
                              (graph.transaction_id,))
                second = metrics()
                assert second["cache_state"] == "MISS", catalog
                assert second["static_revision"] != first["static_revision"], catalog
                first = second
            admin.execute("UPDATE branchlab_g0.core_graphs SET physical_data_nodes='{}' WHERE graph=%s",
                          (graph.transaction_id,))
            with pytest.raises(psycopg.Error):
                observe(tx)
    finally:
        tx.call("cancel_transaction", expected_generation=0)
        db.execute(f"DROP TABLE {table}")


def test_upgrade_backfills_existing_frozen_graph(db):
    name = "frozen_upgrade_" + uuid4().hex
    admin_dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with (psycopg.connect(make_conninfo(admin_dsn, dbname=name), autocommit=True) as owner,
                  psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"], dbname=name),
                                  autocommit=True) as user):
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.14'")
                graph, _, tx, _ = freeze_case(user, 1)
                assert observe(tx)["report"]["validation_report"]["frozen_runtime"]["cache_state"] == "FALLBACK"
                with owner.transaction(force_rollback=True):
                    owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.15'")
                assert owner.execute("SELECT to_regclass('branchlab_g0.frozen_graph_revisions')").fetchone()[0] is None
                owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.15'")
                assert observe(tx)["report"]["validation_report"]["frozen_runtime"]["cache_state"] == "MISS"
                assert observe(tx)["report"]["validation_report"]["frozen_runtime"]["cache_state"] == "HIT"
                tx.call("cancel_transaction", expected_generation=0)
                assert not owner.execute("SELECT 1 FROM branchlab_g0.frozen_graph_revisions WHERE graph=%s",
                                         (graph.transaction_id,)).fetchall()
        finally:
            admin.execute(f"DROP DATABASE {name}")


def test_final_pins_revision_until_completion(db):
    graph, table, tx, _ = freeze_case(db, 3)
    original = observe(tx)["report"]["validation_report"]["frozen_runtime"]["static_revision"]
    try:
        db.execute("BEGIN")
        result = tx.call("try_commit_transaction", expected_generation=0, mode="semantic_commit")
        assert result["status"] == "PUBLISHED_PENDING_COMMIT", result
        assert result["timings"]["frozen_runtime"]["cache_state"] == "HIT"
        with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
            admin.execute("SET lock_timeout='150ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                admin.execute("UPDATE branchlab_g0.semantic_nodes SET definition=definition WHERE graph=%s",
                              (graph.transaction_id,))
            db.execute("ROLLBACK")
            admin.execute("UPDATE branchlab_g0.semantic_nodes SET definition=definition WHERE graph=%s",
                          (graph.transaction_id,))
        new = observe(tx)["report"]["validation_report"]["frozen_runtime"]
        assert new["cache_state"] == "MISS"
        assert new["static_revision"] != original
    finally:
        db.rollback()
        tx.call("cancel_transaction", expected_generation=0)
        db.execute(f"DROP TABLE {table}")
