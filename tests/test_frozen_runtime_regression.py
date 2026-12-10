"""Verify revision synchronization on an administrator's older RR snapshot."""
import os
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.physical_graph import PhysicalGraph
from test_effective_data_sets import db
from test_frozen_graph_runtime import freeze_case, observe
from test_private_write_set import freeze


def test_old_rr_writer_cannot_miss_first_marker(db):
    graph = PhysicalGraph(db, uuid4().hex, staged=True)
    table = "public.revision_source_" + uuid4().hex
    try:
        db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY)")
        graph.register(table)
        node = graph.read("read", table)
        with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
            with pytest.raises(psycopg.errors.SerializationFailure), admin.transaction():
                admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                assert admin.execute("SELECT id FROM branchlab_g0.graphs WHERE id=%s",
                                     (graph.transaction_id,)).fetchone()
                freeze(graph)
                admin.execute("UPDATE branchlab_g0.nodes SET body=body WHERE graph=%s AND id=%s",
                              (graph.transaction_id, node))
    finally:
        graph.release()
        db.execute(f"DROP TABLE {table}")


def test_revision_upgrade_rolls_back_and_revokes_warm_identity(db):
    database = "revision_upgrade_" + uuid4().hex
    admin_dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    runner_dsn = os.environ["BRANCHLAB_G0_DSN"]
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {database} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with (psycopg.connect(make_conninfo(admin_dsn, dbname=database), autocommit=True) as owner,
                  psycopg.connect(make_conninfo(runner_dsn, dbname=database), autocommit=True) as runner):
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.15'")
                graph, _, tx, _ = freeze_case(runner, 3)
                before = observe(tx)["report"]["validation_report"]["frozen_runtime"]
                with owner.transaction(force_rollback=True):
                    owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.16'")
                unchanged = observe(tx)["report"]["validation_report"]["frozen_runtime"]
                assert unchanged["cache_state"] == "HIT"
                assert unchanged["static_revision"] == before["static_revision"]
                owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.16'")
                updated = observe(tx)["report"]["validation_report"]["frozen_runtime"]
                assert updated["cache_state"] == "MISS"
                assert updated["static_revision"] != before["static_revision"]
                tx.call("cancel_transaction", expected_generation=0)
                assert not owner.execute("SELECT FROM branchlab_g0.frozen_graph_revisions WHERE graph=%s",
                                         (graph.transaction_id,)).fetchall()
        finally:
            admin.execute(f"DROP DATABASE {database}")
