"""Real PG graph differential; external tokens are checked, never stripped."""
import os
from random import Random
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from branchlab.exact_json import dumps
from branchlab.graph_generations import LogicalTransaction, repair_until_observed_valid
from branchlab.physical_graph import PhysicalGraph
from branchlab.final_commit import commit_once
from test_effective_data_sets import db
from test_conflict_validation import concurrent
from test_private_write_set import freeze, staged


def canonical(graph, source, tokens):
    snapshot = graph.call_exact("snapshot")
    nodes = snapshot["nodes"]
    source_events = {n["id"]: n.get("event") for n in source["nodes"] if n.get("event")}
    events = {n["id"]: n["event"] for n in nodes if n.get("event")}
    pws = graph.call_exact("get_private_write_set")
    intents = {w["intent_id"]: events[w["producer_sql_id"]] for w in pws["intents"]}
    ids = {i: ["execution", event] for i, event in events.items()}
    for n in nodes:
        if n["kind"] != "Data":
            continue
        b = n["record"]
        own = b.get("producer") is not None
        version = ["own", events[b["producer"]]] if own else b["version_ref"]
        if not own:
            assert tokens[dumps(b["row_id"])] == version
        ids[n["id"]] = ["data", b["table_id"], b["row_id"], b["column_id"], version]

    edge_ids = {e["id"]: [ids[e["src"]], ids[e["dst"]], e["type"]] for e in snapshot["edges"]}
    ephemeral = {"snapshot", "physical_xid", "write_snapshot", "staging_snapshot",
                 "source_validation_id", "repair_attempt_id", "frame_ref", "graph_materialization_stats",
                 "repair_evidence"}
    opaque = {"value_ref", "result_ref", "output_ref", "context", "filter", "predicates", "values", "row_id"}
    refs = {"data_nodes", "logical_reads", "inputs", "controls", "write_set_ref"}

    def clean(v, key=""):
        if key in opaque:
            return ordered(v)
        if key in {"graph", "source_graph"}:
            return "graph"
        if key == "source_node":
            return ["execution", source_events[v]]
        if key == "edge_id":
            return edge_ids[v]
        if key in {"producer", "node", "sql_node_id", "via_sql_id", "target_id"} and v is not None:
            return ids[v]
        if key == "intent_id" and v is not None:
            return ["intent", intents[v]]
        if key == "visible_intent_refs":
            return [["intent", intents[x]] for x in v]
        if key == "version_ref" and isinstance(v, str) and v.startswith("staged:"):
            return ["own", intents[v.split(":", 1)[1]]]
        if key in refs and isinstance(v, list):
            return [ids[x] for x in v]
        if isinstance(v, dict):
            return {k: clean(x, k) for k, x in sorted(v.items()) if k not in ephemeral}
        if isinstance(v, list):
            return [clean(x) for x in v]
        return v

    def ordered(v):
        if isinstance(v, dict):
            return {k: ordered(x) for k, x in sorted(v.items())}
        if isinstance(v, list):
            return [ordered(x) for x in v]
        return v

    result_nodes = [[ids[n["id"]], n["kind"], clean(n["record"])] for n in nodes]
    result_edges = [[ids[e["src"]], ids[e["dst"]], e["type"], clean(e["data_set"])]
                    for e in snapshot["edges"]]
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
        core = admin.execute("SELECT physical_data_nodes,logical_reads,internal_sql_ids,stats FROM branchlab_g0.core_graphs WHERE graph=%s",
                             (graph.transaction_id,)).fetchone()
        memberships = []
        for src, dst, logical, universe, retained in admin.execute(
            "SELECT e.src,e.dst,u.logical_reads,ARRAY(SELECT p.data_node_id FROM branchlab_g0.set_positions p "
            "WHERE p.universe_id=u.id ORDER BY p.position),ARRAY(SELECT p.data_node_id FROM branchlab_g0.set_positions p "
            "WHERE p.universe_id=u.id AND get_bit(x.mask,p.position)=1 ORDER BY p.position) "
            "FROM branchlab_g0.edge_effective_sets x JOIN branchlab_g0.edges e ON e.id=x.edge_id AND e.graph=x.graph "
            "JOIN branchlab_g0.shared_sets u ON u.id=x.universe_id AND u.graph=x.graph WHERE x.graph=%s", (graph.transaction_id,)):
            memberships.append([ids[src], ids[dst], [ids[x] for x in universe], [ids[x] for x in retained], [ids[x] for x in logical]])
        semantic_stats = admin.execute("SELECT stats FROM branchlab_g0.semantic_graphs WHERE graph=%s", (graph.transaction_id,)).fetchone()[0]
    derived = dict(ers=[ids[x] for x in core[0]], logical=clean(core[1]),
                   core_internal=[ids[x] for x in core[2]], core_stats=core[3],
                   masks=sorted(memberships, key=dumps), semantic_stats=semantic_stats)
    return dumps(dict(nodes=sorted(result_nodes, key=dumps), edges=sorted(result_edges, key=dumps), derived=derived)), snapshot


@pytest.mark.parametrize("seed", range(4100, 4200))
def test_seeded_complete_graph_three_modes(db, concurrent, seed):
    rng = Random(seed)
    schema = "mat_" + uuid4().hex
    table, trigger = f"{schema}.data", f"{schema}.trigger"
    transactions = []
    closed = set()
    db.execute(f"CREATE SCHEMA {schema}")
    try:
        db.execute(f"CREATE TABLE {table}(id bigint,tag text,n numeric,note text,PRIMARY KEY(id,tag))")
        db.execute(f"CREATE TABLE {trigger}(id int PRIMARY KEY,n int)")
        db.execute(f"INSERT INTO {trigger} VALUES(1,1)")
        size = rng.choice([0, 1, 3, 7]) if seed % 20 else 257
        db.execute(f"INSERT INTO {table} SELECT i,'汉字',1.00,CASE WHEN i%%2=0 THEN NULL ELSE 'é🧪' END "
                   "FROM generate_series(1,%s) i", (size,))
        original = []
        repeats = 16 if seed == 4100 else rng.choice([2, 4])
        for _ in range(3):
            g = PhysicalGraph(db, uuid4().hex, staged=True)
            g.register(table); trigger_oid = g.register(trigger)["registered"]
            t = g.read("trigger", trigger)
            chosen = g.invoke_llm("choose", lambda _: {"id": 1}, "choice", inputs=[t, t])
            for i in range(repeats):
                q = g.read(f"read{i}", table, filter={"tag": "汉字"} if i % 2 else {},
                           bindings=[dict(node=chosen, column="id", key="id")] if seed % 10 == 0 and i == 0 else [])
                if i == 0:
                    g.invoke_llm("fanout", lambda _: {"ok": True}, "consumer", inputs=[q, q])
            for i in range(seed % 3):
                g.stage_insert(f"write{i}", table, {"id": size + i + 1000, "tag": "own", "n": None, "note": "私有"})
                g.read(f"own{i}", table)
            if seed % 10 == 0:
                g.seal(); g.init_effective_sets()
                g.call_exact("apply_pruning_plan", plan=dict(version=1, rules=[dict(
                    source_sql_id=t, target_llm_id=chosen, table_id=trigger_oid, remove_columns=["id"])]))
                g.build_core_graph([t])
                g.install_semantic_nodes(dict(version=1, rules=[dict(
                    rule_id=f"guard{j}", protected_result=chosen,
                    bindings=[dict(name="n", source_sql_id=t, table_id=trigger_oid, row_id={"id": 1}, column_id="n")],
                    predicate=dict(op=op, args=[{"ref": "n"}, {"const": {"type": "numeric", "value": threshold}}]),
                ) for j, (op, threshold) in enumerate([("le", "1"), ("ge", "0")])]))
                g.build_semantic_graph()
            else:
                freeze(g)
            transactions.append(LogicalTransaction.adopt(g))
            original.append((g, g.call_exact("snapshot")))
        concurrent.execute(f"UPDATE {trigger} SET n=2")
        if size:
            change = seed % 6
            if change in (0, 1):
                concurrent.execute(f"UPDATE {table} SET n={'n' if change == 0 else '1.000'} WHERE id=1")
            elif change == 2:
                concurrent.execute(f"UPDATE {table} SET n=2 WHERE id=1")
            elif change == 3:
                concurrent.execute(f"DELETE FROM {table} WHERE id=1")
            elif change == 4:
                concurrent.execute(f"UPDATE {table} SET id=999 WHERE id=1")
        tokens = {dumps(dict(id=row[0], tag=row[1])): row[2] for row in db.execute(
            f"SELECT id,tag,pg_relation_filenode(tableoid)::text||':'||xmin::text||':'||ctid::text FROM {table}")}
        tokens.update({dumps(dict(id=row[0])): row[1] for row in db.execute(
            f"SELECT id,pg_relation_filenode(tableoid)::text||':'||xmin::text||':'||ctid::text FROM {trigger}")})
        normalized = []
        mode_order = list(zip(("row", "batch", "transfer"), transactions, original))
        rng.shuffle(mode_order)
        for mode, txn, (parent, history) in mode_order:
            result = repair_until_observed_valid(
                txn, lambda event, _: {"id": 1} if event == "choose" else {"ok": True},
                observation_mode=("full", "incremental")[seed % 2],
                sql_replay=("full", "frame")[seed % 2], graph_materialization=mode,
            )
            assert result["status"] == "NO_REPAIR_NEEDED", result.get("error")
            finished = result["rounds"][0]["finish"]
            active = PhysicalGraph(db, txn.get()["active_graph"], create=False)
            value, snapshot = canonical(active, history, tokens)
            normalized.append(value)
            assert parent.call_exact("snapshot") == history
            stats = [s["evidence"]["graph_materialization_stats"] for s in finished["steps"]
                     if "graph_materialization_stats" in s["evidence"]]
            assert all(s["actual_mode"] == mode for s in stats)
            assert sum(s["actual_node_inserts"] for s in stats) + 4 * (seed % 3) == sum(n["kind"] == "Data" for n in snapshot["nodes"])
            assert sum(s["actual_read_edge_inserts"] for s in stats) == sum(e["type"] == "READ" for e in snapshot["edges"])
            if mode == "transfer":
                assert any(s["parent_transfer_cells"] for s in stats) == (size > (0 if seed % 6 == 5 else 1))
                assert all(s["fresh_body_cells"] + s["parent_transfer_cells"] == s["input_cells"] for s in stats)
            if seed % 10 == 0:
                assert commit_once(txn)["status"] == "COMMITTED"
                # Restore actual publication before checking another mode.
                concurrent.execute(f"DELETE FROM {table} WHERE tag='own'")
            else:
                txn.call("cancel_transaction", expected_generation=txn.get()["generation"])
            closed.add(txn.id)
        assert normalized[0] == normalized[1] == normalized[2]
    finally:
        for txn in transactions:
            if txn.id not in closed:
                txn.call("cancel_transaction", expected_generation=txn.get()["generation"])
        db.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.mark.parametrize("mode", ["batch", "transfer"])
@pytest.mark.parametrize("replay", ["full", "frame"])
def test_order_publication_native_counters(db, concurrent, mode, replay):
    from benchmarks.repair_read_frame import trial
    sample = trial(db, concurrent, 1000, "incremental", replay, mode)
    assert sample["status"] == "COMMITTED", sample["failure"]
    q = sample["steps"][0]["evidence"]["graph_materialization_stats"]
    assert q["input_cells"] == q["actual_node_inserts"] == q["actual_read_edge_inserts"] == 5000
    assert q["batch_count"] > 1
    assert sum(q["metadata_spi_by_kind"].values()) < 400  # >90% reduction from 4000
    assert q["parent_transfer_cells"] == (4995 if mode == "transfer" else 0)
    assert q["fresh_body_cells"] == (5 if mode == "transfer" else 5000)


@pytest.mark.parametrize("mode", [None, "unknown", [], 1, "BATCH"])
def test_reject_materialization_parameter(staged, db, mode):
    g, table = staged(); g.read("read", table); freeze(g)
    txn = LogicalTransaction.adopt(g)
    try:
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            with pytest.raises(psycopg.Error):
                txn.call("begin_transaction_round", expected_generation=0, graph_materialization=mode)
    finally:
        txn.call("cancel_transaction", expected_generation=0)


def test_upgrade_117_118_transactional(db):
    admin_dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    database = "mat_upgrade_" + uuid4().hex
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {database} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with (psycopg.connect(make_conninfo(admin_dsn, dbname=database), autocommit=True) as owner,
                  psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"], dbname=database), autocommit=True) as runner):
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.17'")
                runner.execute("CREATE TABLE public.upgrade_target(id int PRIMARY KEY,n int)")
                graph = PhysicalGraph(runner, uuid4().hex, staged=True)
                graph.register("public.upgrade_target")
                graph.stage_insert("write", "public.upgrade_target", {"id": 1, "n": 2})
                freeze(graph)
                tx = LogicalTransaction.adopt(graph)
                receipt = commit_once(tx)
                assert receipt["status"] == "COMMITTED"
                with owner.transaction(force_rollback=True):
                    owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.18'")
                assert owner.execute("SELECT extversion FROM pg_extension WHERE extname='branchlab_g0'").fetchone()[0] == "1.17"
                assert commit_once(tx)["digest"] == receipt["digest"]
                owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.18'")
                assert owner.execute("SELECT extversion FROM pg_extension WHERE extname='branchlab_g0'").fetchone()[0] == "1.18"
                assert commit_once(tx)["digest"] == receipt["digest"]
                assert runner.execute("TABLE public.upgrade_target").fetchall() == [(1, 2)]
        finally:
            admin.execute(f"DROP DATABASE {database}")


@pytest.mark.parametrize("mode", ["batch", "transfer"])
@pytest.mark.parametrize("operation", ["update", "insert", "delete", "truncate", "release", "rollback", "ddl"])
def test_frame_local_transaction_boundaries(staged, db, concurrent, mode, operation):
    g, table = staged()
    db.execute(f"INSERT INTO {table} VALUES(1,1,'before')")
    q = g.read("read", table)
    g.invoke_llm("model", lambda _: {}, "check", inputs=[q])
    freeze(g)
    tx = LogicalTransaction.adopt(g)
    concurrent.execute(f"UPDATE {table} SET n=2")
    try:
        with db.transaction(force_rollback=True):
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            start = tx.call("begin_transaction_round", expected_generation=0, sql_replay="frame", graph_materialization=mode)
            if operation in ("release", "rollback"):
                db.execute("SAVEPOINT local")
                db.execute(f"UPDATE {table} SET n=3")
                db.execute("RELEASE SAVEPOINT local" if operation == "release" else "ROLLBACK TO SAVEPOINT local")
                if operation == "rollback":
                    db.execute("RELEASE SAVEPOINT local")
            else:
                db.execute({"update": f"UPDATE {table} SET n=3", "insert": f"INSERT INTO {table} VALUES(2,3,'local')",
                            "delete": f"DELETE FROM {table}", "truncate": f"TRUNCATE {table}",
                            "ddl": f"ALTER TABLE {table} ADD COLUMN added int"}[operation])
            if operation == "rollback":
                step = tx.call("advance_transaction_repair", expected_generation=0, attempt_id=start["attempt_id"])
                scratch = PhysicalGraph(db, start["scratch_graph"], create=False)
                assert scratch.record(step["candidate_node"])["result_ref"][0]["n"] == 2
            else:
                with pytest.raises(psycopg.Error, match="local business writes|schema changed|business source changed"):
                    tx.call("advance_transaction_repair", expected_generation=0, attempt_id=start["attempt_id"])
    finally:
        tx.call("cancel_transaction", expected_generation=0)


@pytest.mark.parametrize("mode", ["batch", "transfer"])
@pytest.mark.parametrize("failure", ["Data", "READ", "READ_OWN_WRITE", "WRITE", "finish"])
def test_native_failure_rolls_back_whole_candidate(staged, db, concurrent, mode, failure):
    g, table = staged()
    db.execute(f"INSERT INTO {table} VALUES(1,1,'before')")
    q = g.read("read", table)
    g.invoke_llm("model", lambda _: {}, "check", inputs=[q])
    g.stage_insert("write", table, {"id": 2, "n": 4, "t": "own"})
    g.read("after", table)
    freeze(g)
    before = g.call_exact("snapshot")
    tx = LogicalTransaction.adopt(g)
    concurrent.execute(f"UPDATE {table} SET n=2")
    name = "mat_fail_" + uuid4().hex
    target = "nodes" if failure == "Data" else "graphs" if failure == "finish" else "edges"
    condition = ("NEW.kind='Data'" if failure == "Data" else "NEW.sealed" if failure == "finish" else f"NEW.type='{failure}'")
    graph_field = "NEW.id" if failure == "finish" else "NEW.graph"
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
        admin.execute(f"CREATE FUNCTION public.{name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                      f"IF {graph_field} LIKE 'repair_%' AND {condition} THEN RAISE EXCEPTION 'injected materialization failure'; "
                      "END IF; RETURN NEW; END $$")
        admin.execute(f"CREATE TRIGGER {name} BEFORE {'UPDATE' if failure == 'finish' else 'INSERT'} ON branchlab_g0.{target} "
                      f"FOR EACH ROW EXECUTE FUNCTION public.{name}()")
        try:
            result = repair_until_observed_valid(tx, lambda *_: {}, sql_replay="frame", graph_materialization=mode)
            assert result["status"] == "FAILED" and "injected materialization failure" in result["error"]
            assert g.call_exact("snapshot") == before
            assert admin.execute("SELECT count(*) FROM branchlab_g0.repair_attempts WHERE source=%s", (g.transaction_id,)).fetchone()[0] == 0
            assert db.execute(f"SELECT count(*) FROM {table} WHERE id=2").fetchone()[0] == 0
        finally:
            admin.execute(f"DROP TRIGGER {name} ON branchlab_g0.{target}")
            admin.execute(f"DROP FUNCTION public.{name}()")
            tx.call("cancel_transaction", expected_generation=0)


@pytest.mark.parametrize("mode", ["batch", "transfer"])
@pytest.mark.parametrize("failure", ["Data", "READ"])
def test_later_batch_failure_is_atomic(staged, db, concurrent, mode, failure):
    g, table = staged()
    db.execute(f"INSERT INTO {table} SELECT i,1,'v' FROM generate_series(1,257) i")
    q = g.read("read", table)
    g.invoke_llm("model", lambda _: {}, "check", inputs=[q])
    freeze(g)
    before = g.call_exact("snapshot")
    tx = LogicalTransaction.adopt(g)
    concurrent.execute(f"UPDATE {table} SET n=2 WHERE id=1")
    name = "mat_fail_" + uuid4().hex
    target = "nodes" if failure == "Data" else "edges"
    condition = ("NEW.kind='Data' AND NEW.body->'row_id'='{" + '"id":257' + "}'::jsonb" if failure == "Data" else
                 "NEW.type='READ' AND EXISTS(SELECT 1 FROM branchlab_g0.nodes WHERE id=NEW.src AND body->'row_id'='{" + '"id":257' + "}'::jsonb)")
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
        admin.execute(f"CREATE FUNCTION public.{name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                      f"IF NEW.graph LIKE 'repair_%' AND {condition} THEN RAISE EXCEPTION 'late batch failure'; "
                      "END IF; RETURN NEW; END $$")
        admin.execute(f"CREATE TRIGGER {name} BEFORE INSERT ON branchlab_g0.{target} "
                      f"FOR EACH ROW EXECUTE FUNCTION public.{name}()")
        try:
            result = repair_until_observed_valid(tx, lambda *_: {}, sql_replay="frame", graph_materialization=mode)
            assert result["status"] == "FAILED" and "late batch failure" in result["error"]
            assert g.call_exact("snapshot") == before
            assert admin.execute("SELECT count(*) FROM branchlab_g0.repair_attempts WHERE source=%s", (g.transaction_id,)).fetchone()[0] == 0
        finally:
            admin.execute(f"DROP TRIGGER {name} ON branchlab_g0.{target}")
            admin.execute(f"DROP FUNCTION public.{name}()")
            tx.call("cancel_transaction", expected_generation=0)


@pytest.mark.parametrize("mode", ["batch", "transfer"])
def test_batch_bytes_capacity_rejects_without_truncation(staged, db, concurrent, mode):
    g, table = staged()
    db.execute(f"INSERT INTO {table} VALUES(1,1,repeat('x',1100000))")
    q = g.read("read", table)
    g.invoke_llm("model", lambda _: {}, "check", inputs=[q])
    freeze(g)
    tx = LogicalTransaction.adopt(g)
    concurrent.execute(f"UPDATE {table} SET n=2")
    try:
        result = repair_until_observed_valid(tx, lambda *_: {}, sql_replay="frame", graph_materialization=mode)
        assert result["status"] == "FAILED" and "batch capacity" in result["error"]
        assert db.execute(f"SELECT length(t) FROM {table}").fetchone()[0] == 1100000
    finally:
        tx.call("cancel_transaction", expected_generation=0)


@pytest.mark.parametrize("mode", ["batch", "transfer"])
def test_frame_rejects_track_counts_off(db, concurrent, mode):
    table = "public.mat_stats_" + uuid4().hex
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as session:
        session.execute("SET track_counts=off")
        session.execute(f"SET SESSION AUTHORIZATION {db.info.user}")
        session.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,n int)")
        tx = None
        try:
            session.execute(f"INSERT INTO {table} VALUES(1,1)")
            graph = PhysicalGraph(session, uuid4().hex, staged=True)
            graph.register(table)
            q = graph.read("read", table)
            graph.invoke_llm("model", lambda _: {}, "check", inputs=[q])
            freeze(graph)
            tx = LogicalTransaction.adopt(graph)
            concurrent.execute(f"UPDATE {table} SET n=2")
            result = repair_until_observed_valid(tx, lambda *_: {}, sql_replay="frame", graph_materialization=mode)
            assert result["status"] == "FAILED" and "track_counts" in result["error"]
        finally:
            if tx is not None:
                tx.call("cancel_transaction", expected_generation=0)
            session.execute(f"DROP TABLE {table}")


@pytest.mark.parametrize("mode", ["batch", "transfer"])
@pytest.mark.parametrize("fault", ["missing_column", "extra_column", "wrong_pk", "duplicate_row"])
def test_malformed_internal_frame_rejected(db, mode, fault):
    """Deliberate administrator fault; ordinary callers cannot edit frames."""
    table = "public.mat_frame_fault_" + uuid4().hex
    dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    with psycopg.connect(dsn, autocommit=True) as session, psycopg.connect(dsn, autocommit=True) as writer:
        session.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,n int)")
        tx = None
        try:
            session.execute(f"INSERT INTO {table} VALUES(1,1)")
            graph = PhysicalGraph(session, uuid4().hex, staged=True)
            graph.register(table)
            q = graph.read("read", table)
            graph.invoke_llm("model", lambda _: {}, "check", inputs=[q])
            freeze(graph)
            before = graph.call_exact("snapshot")
            tx = LogicalTransaction.adopt(graph)
            writer.execute(f"UPDATE {table} SET n=2")
            with session.transaction(force_rollback=True):
                session.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                start = tx.call("begin_transaction_round", expected_generation=0, sql_replay="frame", graph_materialization=mode)
                replacement = {
                    "missing_column": "jsonb_set(external_rows,'{0,value}',(external_rows->0->'value')-'n')",
                    "extra_column": "jsonb_set(external_rows,'{0,value}',(external_rows->0->'value')||'{\"extra\":1}'::jsonb)",
                    "wrong_pk": "jsonb_set(external_rows,'{0,key}','{\"id\":999}'::jsonb)",
                    "duplicate_row": "external_rows||external_rows",
                }[fault]
                session.execute(f"UPDATE branchlab_g0.repair_read_frames SET external_rows={replacement} WHERE attempt=%s", (start["attempt_id"],))
                with pytest.raises(psycopg.Error, match="schema|primary key|duplicate|collision|frame rows or result differ"):
                    tx.call("advance_transaction_repair", expected_generation=0, attempt_id=start["attempt_id"])
            assert graph.call_exact("snapshot") == before
        finally:
            if tx is not None:
                tx.call("cancel_transaction", expected_generation=0)
            session.execute(f"DROP TABLE {table}")


def test_transfer_excludes_unsupported_types_and_nonfinite_values(db, concurrent):
    schema = "mat_unsupported_" + uuid4().hex
    changing, stable = f"{schema}.changing", f"{schema}.stable"
    db.execute(f"CREATE SCHEMA {schema}")
    tx = None
    try:
        db.execute(f"CREATE TABLE {changing}(id int PRIMARY KEY,n int)")
        db.execute(f"CREATE TABLE {stable}(id int PRIMARY KEY,d date,n numeric)")
        db.execute(f"INSERT INTO {changing} VALUES(1,1)")
        db.execute(f"INSERT INTO {stable} VALUES(1,'2024-01-01','NaN')")
        graph = PhysicalGraph(db, uuid4().hex, staged=True)
        graph.register(changing); graph.register(stable)
        q = graph.read("changing", changing)
        graph.invoke_llm("model", lambda _: {}, "check", inputs=[q])
        graph.read("stable", stable)
        freeze(graph)
        tx = LogicalTransaction.adopt(graph)
        concurrent.execute(f"UPDATE {changing} SET n=2")
        with db.transaction(force_rollback=True):
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            start = tx.call("begin_transaction_round", expected_generation=0, sql_replay="frame", graph_materialization="transfer")
            args = dict(expected_generation=0, attempt_id=start["attempt_id"])
            tx.call("advance_transaction_repair", **args)
            model = tx.call("advance_transaction_repair", **args)
            tx.call("record_transaction_output", **args, step_token=model["step_token"], output={})
            step = tx.call("advance_transaction_repair", **args)
            scratch = PhysicalGraph(db, start["scratch_graph"], create=False)
            stats = scratch.record(step["candidate_node"])["graph_materialization_stats"]
            assert stats["input_cells"] == stats["actual_node_inserts"] == 3
            assert stats["parent_transfer_cells"] == 1  # only the supported finite integer ID
            assert stats["fresh_body_cells"] == 2  # date and Numeric NaN are never migrated
    finally:
        if tx is not None:
            tx.call("cancel_transaction", expected_generation=0)
        db.execute(f"DROP SCHEMA {schema} CASCADE")
