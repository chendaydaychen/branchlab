"""Use real PostgreSQL observations and real repaired order publication."""
from decimal import Decimal
import os
from random import Random
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
from branchlab.final_commit import commit_once
from branchlab.graph_generations import LogicalTransaction, repair_until_observed_valid
from branchlab.physical_graph import PhysicalGraph
from examples.graph_generations import candidate_contract
from examples.local_reexecution import order_model
from examples.physical_dependency_graph import run
from examples.pruning_rules import TASK, example_model as pruning_model
from examples.semantic_commit import build
from examples.semantic_nodes import example_model as svn_model
import pytest

from test_conflict_validation import concurrent
from test_effective_data_sets import db
from test_private_write_set import freeze
from test_private_write_set import staged


@pytest.mark.parametrize("graph_materialization", ["row", "batch", "transfer"])
@pytest.mark.parametrize("observation", ["full", "incremental"])
def test_order_frame_replays_each_sql_and_publishes(db, concurrent, observation, graph_materialization):
    def check(graph):
        baseline, events, _ = build(graph)
        txn = LogicalTransaction.adopt(graph, task=TASK)
        oid = graph.record(events["Q1"])["logical_dependencies"][0]["table_id"]
        servers = db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0]
        concurrent.execute(f"UPDATE {servers} SET price=12000 WHERE id='A'")
        result = repair_until_observed_valid(
            txn, order_model, pruning=pruning_model, svn=svn_model, reuse=candidate_contract,
            plan_origin="stub", observation_mode=observation, sql_replay="frame", graph_materialization=graph_materialization,
        )
        assert result["status"] == "NO_REPAIR_NEEDED", result.get("error", result["status"])
        prepared = result["rounds"][0]
        finished = prepared["finish"]
        assert finished["counts"]["SQL_REUSE_EXACT"] == 1
        assert finished["counts"]["SQL_FRAME_REFRESH"] == 2
        assert finished["counts"]["SQL_STAGE_REFRESH"] == 1
        stats = finished["sql_replay_stats"]
        assert stats["full_acquisition_scans"] == (3 if observation == "incremental" else 0)
        assert stats["reused_full_observation"] == (observation == "full")
        assert graph.call_exact("snapshot") == baseline
        receipt = commit_once(txn)
        assert receipt["status"] == "COMMITTED", receipt
        assert receipt["publication"][0]["row"]["server_id"] == "B"

    run(db, on_sealed=check, staged=True, managed=True, y_capacity=40)


@pytest.mark.parametrize("seed", range(3200, 3300))
def test_seeded_frame_result_and_prefix(db, concurrent, seed):
    rng = Random(seed)
    graph = PhysicalGraph(db, uuid4().hex, staged=True)
    schema = "rrf_" + uuid4().hex
    change, stable = f"{schema}.changing", f"{schema}.stable"
    key = 9007199254740993
    unchanged = seed % 4 == 0
    tag = rng.choice(["é", "汉字", "🧪"])
    db.execute(f"CREATE SCHEMA {schema}")
    try:
        db.execute(f"CREATE TABLE {change}(id int primary key,n int)")
        db.execute(f"CREATE TABLE {stable}(id bigint, tag text, n numeric, PRIMARY KEY(id,tag))")
        db.execute(f"INSERT INTO {change} VALUES(1,1)")
        db.execute(f"INSERT INTO {stable} VALUES(%s,%s,1.00),(%s,'z',NULL)", (key, tag, key))
        graph.register(change)
        graph.register(stable)
        read = graph.read("read", change)
        graph.invoke_llm("choose", lambda _: {"id": 1}, "echo", inputs=[read])
        for i in range(1 + seed % 3):
            graph.read(f"stable{i}", stable, filter=rng.choice([{}, {"tag": tag}, {"n": None}]))
        graph.stage_insert("insert", stable, {"id": key + 1, "tag": tag, "n": None})
        graph.read("overlay", stable)
        freeze(graph)
        txn = LogicalTransaction.adopt(graph)
        concurrent.execute(f"UPDATE {change} SET n=2")
        if unchanged:
            concurrent.execute(f"UPDATE {stable} SET n=n")
        elif seed % 4 == 1:
            concurrent.execute(f"UPDATE {stable} SET n=1.000 WHERE tag=%s", (tag,))
        elif seed % 4 == 2:
            concurrent.execute(f"DELETE FROM {stable} WHERE tag=%s", (tag,))
        else:
            concurrent.execute(f"INSERT INTO {stable} VALUES(%s,%s,4)", (key + 2, tag))
        result = repair_until_observed_valid(
            txn, lambda *_: {"id": 1}, observation_mode=("full", "incremental")[seed % 2],
            sql_replay="frame",
        )
        assert result["status"] == "NO_REPAIR_NEEDED", result.get("error")
        finish = result["rounds"][0]["finish"]
        counts = finish["counts"]
        assert counts.get("SQL_REUSE_EXACT", 0) == ((1 + seed % 3) if unchanged else 0)
        assert counts["SQL_STAGE_REFRESH"] == 1
        assert finish["sql_replay_stats"]["real_scan_steps"] == 0
        active = PhysicalGraph(db, txn.get()["active_graph"], create=False)
        overlay = next(n["record"] for n in active.call_exact("snapshot")["nodes"] if n.get("event") == "overlay")
        staged_values = [r for r in overlay["result_ref"] if r["id"] == key + 1]
        assert staged_values == [{"id": key + 1, "tag": tag, "n": None}]
        assert len(overlay["visible_intent_refs"]) == 1
        if seed % 4 == 1:
            value = next(r["n"] for r in overlay["result_ref"] if r["tag"] == tag)
            assert value.as_tuple() == Decimal("1.000").as_tuple()
        txn.call("cancel_transaction", expected_generation=1)
    finally:
        db.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.mark.parametrize("graph_materialization", ["row", "batch", "transfer"])
@pytest.mark.parametrize("local_write", [False, True])
def test_frame_snapshot_and_local_write_guard(db, concurrent, local_write, graph_materialization):
    def check(graph):
        _, events, _ = build(graph)
        txn = LogicalTransaction.adopt(graph, task=TASK)
        oid = graph.record(events["Q1"])["logical_dependencies"][0]["table_id"]
        servers = db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0]
        concurrent.execute(f"UPDATE {servers} SET price=12000 WHERE id='A'")
        db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        try:
            reply = txn.call("begin_transaction_round_incremental", expected_generation=0, sql_replay="frame", graph_materialization=graph_materialization)
            args = dict(expected_generation=0, attempt_id=reply["attempt_id"])
            writer = db if local_write else concurrent
            writer.execute(f"UPDATE {servers} SET price=7000 WHERE id='A'")
            if local_write:
                with pytest.raises(psycopg.Error, match="local business writes"):
                    txn.call("advance_transaction_repair", **args)
            else:
                assert txn.call("advance_transaction_repair", **args)["decision"] == "SQL_FRAME_REFRESH"
                step = txn.call("advance_transaction_repair", **args)
                assert step["status"] == "NEED_MODEL"
                assert [r["id"] for r in step["model_request"]["inputs"][0]["value"]] == ["B"]
        finally:
            db.execute("ROLLBACK")
        txn.call("cancel_transaction", expected_generation=0)

    run(db, on_sealed=check, staged=True, managed=True, y_capacity=40)


def test_frame_opt_in_no_storage_until_repair_and_no_payload_injection(staged, db):
    graph, table = staged()
    with pytest.raises(psycopg.Error):
        graph.call_exact("read", event="fake", relation=table, frame=[])
    graph.read("read", table)
    freeze(graph)
    txn = LogicalTransaction.adopt(graph)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute("SELECT external_rows FROM branchlab_g0.repair_read_frames")
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
        before = admin.execute("SELECT count(*) FROM branchlab_g0.repair_read_frames").fetchone()[0]
        result = repair_until_observed_valid(txn, None, observation_mode="incremental", sql_replay="frame")
        assert result["status"] == "NO_REPAIR_NEEDED"
        assert admin.execute("SELECT count(*) FROM branchlab_g0.repair_read_frames").fetchone()[0] == before
    with pytest.raises(psycopg.Error, match="sql_replay"):
        txn.call("begin_transaction_round", expected_generation=0, sql_replay="synthetic")
    txn.call("cancel_transaction", expected_generation=0)


def test_frame_upgrade_and_rollback_preserve_old_receipt(db):
    database = "rrf_upgrade_" + uuid4().hex
    admin_dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    runner_dsn = os.environ["BRANCHLAB_G0_DSN"]
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {database} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with (psycopg.connect(make_conninfo(admin_dsn, dbname=database), autocommit=True) as owner,
                  psycopg.connect(make_conninfo(runner_dsn, dbname=database), autocommit=True) as runner):
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.16'")
                graph = PhysicalGraph(runner, "publication", staged=True)
                runner.execute("CREATE TABLE public.item(id int PRIMARY KEY)")
                graph.register("public.item")
                graph.stage_insert("insert", "public.item", {"id": 1})
                freeze(graph)
                txn = LogicalTransaction.adopt(graph)
                before = commit_once(txn)
                assert before["status"] == "COMMITTED"
                with owner.transaction(force_rollback=True):
                    owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.17'")
                assert owner.execute("SELECT to_regclass('branchlab_g0.repair_read_frames')").fetchone()[0] is None
                owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.17'")
                assert commit_once(txn)["digest"] == before["digest"]
        finally:
            admin.execute(f"DROP DATABASE {database}")
