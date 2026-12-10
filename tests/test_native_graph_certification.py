"""Seeded PostgreSQL cases also run under the private same-frame compare build."""
from decimal import Decimal
import os
from random import Random
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.final_commit import commit_once
from branchlab.graph_generations import LogicalTransaction
from branchlab.physical_graph import PhysicalGraph
from test_effective_data_sets import db
from test_conflict_validation import concurrent
from test_private_write_set import freeze


@pytest.mark.parametrize("seed", range(1200, 1308))
def test_seeded_raw_certification(db, concurrent, seed):
    rng = Random(seed)
    schema = "native_" + uuid4().hex
    table, target = f"{schema}.source", f"{schema}.target"
    mode = ("strict_version", "exact_refresh", "semantic_commit")[seed % 3]
    change = ("none", "noop", "update", "delete", "nonmatch", "pws_collision", "pk_move", "scale", "restore")[
        (seed // 3) % 9
    ]
    db.execute(f"CREATE SCHEMA {schema}")
    try:
        db.execute(f"CREATE TABLE {table}(id bigint, tag varchar, value numeric, note text, ready bool, PRIMARY KEY(id,tag))")
        db.execute(f"CREATE TABLE {target}(id bigint PRIMARY KEY, note text)")
        key = 9007199254740993
        note = '🧪汉字 "\\'
        amount = Decimal("1.2345678901234567890123456789")
        db.execute(f"INSERT INTO {table} VALUES(%s,'é',%s,%s,true),(%s,'z',NULL,NULL,false)",
                   (key, amount, note, key + 1))
        graph = PhysicalGraph(db, uuid4().hex, staged=True)
        graph.register(table)
        graph.register(target)
        graph.read("target-before", target)
        graph.stage_insert("first", target, {"id": key, "note": note})
        graph.read("target-between", target)
        graph.stage_insert("second", target, {"id": key + 1, "note": None})
        graph.read("target-after", target)
        for i in range(1 + seed % 4):
            op = ("eq", "lt", "le", "gt", "ge")[(i + seed) % 5]
            graph.call_exact("read", event=f"q{i}", relation=table,
                             filter=rng.choice([{}, {"note": None}, {"ready": True}, {"tag": "é"}]),
                             predicates=[{"column": "value", "op": op, "value": amount},
                                         {"column":"id", "op":"ge", "value":key}])
        freeze(graph)
        txn = LogicalTransaction.adopt(graph)
        if change == "noop":
            concurrent.execute(f"UPDATE {table} SET value=value")
        elif change == "update":
            concurrent.execute(f"UPDATE {table} SET note='changed'")
        elif change == "delete":
            concurrent.execute(f"DELETE FROM {table} WHERE id=%s", (key,))
        elif change == "nonmatch":
            concurrent.execute(f"INSERT INTO {table} VALUES(%s,'new',NULL,NULL,false)", (key + 2,))
        elif change == "pws_collision":
            concurrent.execute(f"INSERT INTO {target} VALUES(%s,'already exists')", (key,))
        elif change == "pk_move":
            concurrent.execute(f"UPDATE {table} SET id=id+100")
        elif change == "scale":
            concurrent.execute(f"UPDATE {table} SET value=%s WHERE id=%s", (Decimal(str(amount)+"0"), key))
        elif change == "restore":
            concurrent.execute(f"UPDATE {table} SET value=2 WHERE id=%s", (key,))
            concurrent.execute(f"UPDATE {table} SET value=%s WHERE id=%s", (amount, key))
        result = commit_once(txn, mode)
        expected = ("COMMITTED" if change=="none" or (change in ("noop","restore") and mode!="strict_version")
                    else "WRITE_BLOCKED" if change=="pws_collision" else "REFRESH_REQUIRED")
        assert result["status"] == expected, (seed, change, mode, result)
        rows = concurrent.execute(f"SELECT count(*) FROM {target}").fetchone()[0]
        assert rows == (2 if expected=="COMMITTED" else int(change=="pws_collision"))
        cert = result["final_read_certificate"]
        assert [x["current_rows"] for x in cert["per_sql"][:5]] == (
            [0,0,1,1,2] if change!="pws_collision" else [1,1,2,2,3])
        assert result["timings"]["native_runtime"]["loader_spi_calls"] == 4
        if expected != "COMMITTED":
            txn.call("cancel_transaction", expected_generation=0)
    finally:
        db.execute(f"DROP SCHEMA {schema} CASCADE")


def test_native_upgrade_preserves_old_receipt(db):
    name = "native_upgrade_" + uuid4().hex
    dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    with psycopg.connect(dsn,autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with psycopg.connect(make_conninfo(dsn,dbname=name),autocommit=True) as owner:
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.12'")
                with psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"],dbname=name),autocommit=True) as user:
                    user.execute("CREATE TABLE public.item(id int PRIMARY KEY)")
                    graph=PhysicalGraph(user,"upgrade",staged=True)
                    graph.register("public.item")
                    graph.stage_insert("insert","public.item",{"id":1})
                    freeze(graph)
                    txn=LogicalTransaction.adopt(graph)
                    before=commit_once(txn)
                    assert before["status"]=="COMMITTED"
                    owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.13'")
                    assert commit_once(txn)["digest"]==before["digest"]
                    assert user.execute("TABLE public.item").fetchall()==[(1,)]
        finally:
            admin.execute(f"DROP DATABASE {name}")
