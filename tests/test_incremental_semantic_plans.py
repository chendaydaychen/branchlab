"""Real staged repairs. Full and validated use the same deterministic provider."""
import os
from random import Random
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from benchmarks.incremental_semantic_plans import branches, orders, providers, build_branches
from branchlab.exact_json import dumps, loads
from branchlab.final_commit import commit_once, repair_to_commit
from branchlab.graph_generations import LogicalTransaction
from branchlab.physical_graph import PhysicalGraph
from branchlab.semantic_plans import capture_initial_plans, protocol
from examples.semantic_plans import independent as oracle
from test_effective_data_sets import db
from test_conflict_validation import concurrent
from test_private_write_set import freeze


def test_independent(db, concurrent):
    schema = "p_" + uuid4().hex
    db.execute(f"CREATE SCHEMA {schema}")
    config = {k: protocol("test", independent=True) for k in ("pruning", "svn", "reuse")}
    opts = dict(pruning=oracle, svn=oracle, reuse=oracle, plan_protocol=config, plan_origin="stub")
    try:
        g = PhysicalGraph(db, uuid4().hex, staged=True)
        internal = []
        for i in range(2):
            table = f"{schema}.t{i}"
            db.execute(f"CREATE TABLE {table}(id int primary key,n numeric,note text)")
            db.execute(f"INSERT INTO {table} VALUES (1,1.00,'é')")
            g.register(table)
            q = g.read(f"q{i}", table)
            internal.append(q)
            g.invoke_llm(f"m{i}", lambda _: {"id": 1}, "project", inputs=[q, q])
        g.seal()
        capture_initial_plans(g, task="project", internal_sql_ids=internal, **opts)
        tx = LogicalTransaction.adopt(g, task="project")
        concurrent.execute(f"UPDATE {schema}.t0 SET n=2")
        out = repair_to_commit(tx, lambda _, ctx: {"id": 1},
                               plan_update="validated", **opts)
        prep = out["preparations"][0]
        assert out["status"] == "COMMITTED", prep.get("error")
        phases = prep["rounds"][0]["plan_update_stats"]["phases"]
        assert len(phases) == 2
        for phase in phases:
            for item in phase["families"].values():
                assert item["kept"] == ["m1"] and item["needed"] == ["m0"], item
    finally:
        db.execute(f"DROP SCHEMA {schema} CASCADE")


def audit(admin, tx, schema):
    """Check each real external token. Use actual edges and original rule IDs for the oracle."""
    state = tx.get()
    assert state["status"] == "COMMITTED"
    graph = state["active_graph"]
    plans = {}
    for family, text, raw in admin.execute(
            "SELECT family,view_data::text,plan::text FROM branchlab_g0.plan_reuse_records WHERE graph=%s", (graph,)):
        view = loads(text)
        nodes = dict(admin.execute("SELECT event,id FROM branchlab_g0.nodes WHERE graph=%s AND kind<>'Data'", (graph,)))
        edges = [dict(id=i, src=s, dst=d, type=t) for i, s, d, t in admin.execute(
            "SELECT id,src,dst,type FROM branchlab_g0.edges WHERE graph=%s AND type IN ('DATA_FLOW','OUTPUT','CONTROL') "
            "ORDER BY id", (graph,))]
        view.update(family=family, handles=dict(nodes=nodes, edges=edges),
                    needed=[n["event"] for n in view["nodes"] if n["kind"] == "LLM"],
                    protocol=protocol("deterministic/v1", independent=True))
        key = "contracts" if family == "reuse" else "rules"
        expected = oracle(view)["plan"]
        canonical = admin.execute("SELECT %s::jsonb::text", (dumps(expected),)).fetchone()[0]
        assert sorted(map(dumps, loads(canonical)[key])) == sorted(map(dumps, loads(raw)[key]))
        plans[family] = len(expected[key])
    assert len(plans) == 3
    values = admin.execute("""
        SELECT DISTINCT (body->>'table_id')::oid::regclass::text,body->'row_id'->>'id',body->>'version_ref'
        FROM branchlab_g0.nodes WHERE graph=%s AND kind='Data' AND body->>'producer' IS NULL
    """, (graph,)).fetchall()
    assert values
    for name in {r[0] for r in values}:
        assert name.startswith(schema + ".")
        tokens = dict(admin.execute(f"SELECT id::text,pg_relation_filenode(tableoid)::text||':'||xmin||':'||ctid FROM {name}"))
        assert all(tokens[pk] == token for rel, pk, token in values if rel == name)
    return (plans, admin.execute("""
        SELECT s.event,d.event,encode(x.mask,'hex') FROM branchlab_g0.edge_effective_sets x
        JOIN branchlab_g0.edges e ON e.id=x.edge_id JOIN branchlab_g0.nodes s ON s.id=e.src
        JOIN branchlab_g0.nodes d ON d.id=e.dst WHERE x.graph=%s ORDER BY 1,2
    """, (graph,)).fetchall(), admin.execute("""
        SELECT t.event,n.rule_id,d.body->>'column_id',d.body->>'value_ref'
        FROM branchlab_g0.semantic_route_coverage c JOIN branchlab_g0.semantic_nodes n USING(graph,svn_id)
        JOIN branchlab_g0.nodes t ON t.id=c.target_id JOIN branchlab_g0.nodes d ON d.id=c.data_node_id
        WHERE c.graph=%s ORDER BY 1,2,3,4
    """, (graph,)).fetchall(), admin.execute("""
        SELECT c.stats,s.stats,cardinality(c.physical_data_nodes)
        FROM branchlab_g0.core_graphs c JOIN branchlab_g0.semantic_graphs s USING(graph) WHERE c.graph=%s
    """, (graph,)).fetchone())


@pytest.mark.parametrize("seed", range(5300, 5400))
def test_paired(seed, db, concurrent):
    rng = Random(seed)
    changed = [0, 1, 2, 1][seed % 4]
    connected = seed % 4 == 3
    args = dict(changed=changed, rows=rng.randint(1, 5), connected=connected, prefix=bool(rng.randrange(2)),
                read=rng.choice(["frame", "full"]), commit=rng.choice(["strict_version", "semantic_commit", "exact_refresh"]))
    modes = ["full", "validated"]
    rng.shuffle(modes)
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
        result = {mode: branches(db, concurrent, mode, seed, **args,
                                 audit=lambda tx, schema: audit(admin, tx, schema)) for mode in modes}
    full, validated = result["full"], result["validated"]
    for key in ("published", "audit", "model_calls", "status", "updated"):
        assert full[key] == validated[key]
    assert full["published"] == [[(1,)], [(1,)]]
    assert full["rounds"][0]["choices"] == validated["rounds"][0]["choices"]
    assert full["plan_calls"] == 3
    assert validated["plan_calls"] == (3 if changed else 0)
    for phase in validated["rounds"][0]["stats"]["phases"]:
        for item in phase["families"].values():
            assert len(item["kept"]) == (0 if connected else 2 - changed)


def test_real_order(db, concurrent):
    result = orders(db, concurrent, "validated", 10)
    assert result["published"] == [(1001, "B", "X")]
    assert result["plan_calls"] == 3 and result["status"] == "COMMITTED"


@pytest.mark.parametrize("scenario,calls,status", [
    ("no_repair", 0, "COMMITTED"), ("refresh", 3, "COMMITTED"), ("collision", 0, "WRITE_BLOCKED"),
    ("failure", 1, "FAILED")])
def test_boundaries(db, concurrent, scenario, calls, status):
    result = branches(db, concurrent, "validated", 7, scenario=scenario)
    assert (result["status"], result["plan_calls"]) == (status, calls)
    if scenario == "failure":
        assert result["published"] == [[], []]


@pytest.mark.parametrize("rounds", [2, 3])
def test_lineage(db, concurrent, rounds):
    result = branches(db, concurrent, "validated", 91, rounds=rounds)
    assert result["status"] == "COMMITTED" and result["plan_calls"] == rounds * 3
    phases = [r["stats"]["phases"][0] for r in result["rounds"] if r["stats"]["phases"]]
    for previous, current in zip(phases, phases[1:]):
        assert previous["graph"] == current["parent"]
    assert all(len(s["families"]["pruning"]["kept"]) == 1 for s in phases)



@pytest.fixture
def fresh(db):
    schema = "plans_" + uuid4().hex
    g, ids = build_branches(db, schema, 2, 2, 3)
    try:
        yield g, schema, ids
    finally:
        db.execute(f"DROP SCHEMA {schema} CASCADE")


def test_nonce_acl_exact_retry_and_task(db, fresh):
    g, schema, ids = fresh
    opts = providers(oracle)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute("SELECT * FROM branchlab_g0.plan_requests")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute("SELECT branchlab_g0.plan_view('x','{}',false)")
    args = dict(task="project", phase="core", mode="full", origin="stub", internal_sql_ids=ids,
                protocol=opts["plan_protocol"])
    ticket = g.call_exact("prepare_initial_plans", **args)
    assert ticket == g.call_exact("prepare_initial_plans", **args)
    response = oracle(ticket["families"]["pruning"]["context"])
    kwargs = dict(task="project", phase="core", responses=dict(pruning=response))
    with pytest.raises(psycopg.Error, match="invalid plan proposal"):
        g.call_exact("install_initial_plans", **kwargs, nonce=str(uuid4()))
    kwargs["nonce"] = ticket["nonce"]
    assert g.call_exact("install_initial_plans", **kwargs)["status"] == "G1_READY"
    assert g.call_exact("install_initial_plans", **kwargs)["duplicate"]
    response["groups"].reverse()
    with pytest.raises(psycopg.Error, match="different plan"):
        g.call_exact("install_initial_plans", **kwargs)
    with pytest.raises(psycopg.Error):
        LogicalTransaction.adopt(g, task="different")


@pytest.mark.parametrize("kind", ["nonce", "position", "record", "task", "mask"])
def test_seal_and_staleness(db, fresh, kind):
    g, schema, ids = fresh
    opts = providers(oracle)
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"], autocommit=True) as admin:
        if kind == "nonce":
            def mutate(view):
                admin.execute("UPDATE branchlab_g0.frozen_graph_revisions SET revision=revision WHERE graph=%s",
                              (g.transaction_id,))
                return oracle(view)
            opts["pruning"] = mutate
            with pytest.raises(psycopg.Error, match="stale plan proposal"):
                capture_initial_plans(g, task="project", internal_sql_ids=ids, **opts)
            return
        capture_initial_plans(g, task="project", internal_sql_ids=ids, **opts)
        if kind == "record":
            with pytest.raises(psycopg.Error, match="immutable"):
                admin.execute("UPDATE branchlab_g0.plan_reuse_records SET plan='{}' WHERE graph=%s", (g.transaction_id,))
            admin.execute("DELETE FROM branchlab_g0.plan_reuse_records WHERE graph=%s AND family='svn'", (g.transaction_id,))
        elif kind == "position":
            admin.execute("UPDATE branchlab_g0.set_positions SET column_id='other' WHERE graph=%s", (g.transaction_id,))
        elif kind == "mask":
            admin.execute("UPDATE branchlab_g0.edge_effective_sets SET mask=mask WHERE graph=%s", (g.transaction_id,))
        with pytest.raises(psycopg.Error):
            LogicalTransaction.adopt(g, task="different" if kind == "task" else "project")


@pytest.mark.parametrize("violation", ["scope", "omission", "retained", "collision", "overlimit", "guard"])
def test_proposal_rollback(db, concurrent, fresh, violation):
    g, schema, ids = fresh
    opts = providers(oracle)
    capture_initial_plans(g, task="project", internal_sql_ids=ids, **opts)
    tx = LogicalTransaction.adopt(g, task="project")
    concurrent.execute(f"UPDATE {schema}.items0 SET n=5 WHERE id=1")

    def inject(view):
        answer = oracle(view)
        if view["kept"]:
            if violation == "scope":
                answer["scope"] = "unknown"
            elif violation == "omission":
                answer["groups"] = []
            elif violation == "retained":
                answer["plan"]["rules"][0]["protected_result"] = db.execute(
                    "SELECT 1").fetchone()[0]
            elif violation == "collision":
                answer["plan"]["rules"][0]["rule_id"] = "m1le"
            elif violation == "guard":
                answer["plan"]["rules"][0]["predicate"]["args"][1]["const"]["value"] = "-1"
            else:
                answer["plan"]["rules"][0]["rule_id"] = "x" * (1024 * 1024)
        return answer

    opts["svn"] = inject
    out = repair_to_commit(tx, lambda *_: {"id": 1}, plan_update="validated", **opts)
    if violation == "collision":
        assert out["status"] == "COMMITTED", out["preparations"][0].get("error")
        assert any("fallback" in s for s in out["preparations"][0]["rounds"][0]["plan_update_stats"]["phases"])
        return
    assert out["status"] == "FAILED"
    assert tx.get()["generation"] == 0
    assert tx.get()["generations"][-1]["stage"] == "G1_READY"
    assert not concurrent.execute(f"TABLE {schema}.dest0").fetchall()
    tx.call("cancel_transaction", expected_generation=0)
    with psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"]) as admin:
        assert not admin.execute("SELECT 1 FROM branchlab_g0.plan_reuse_records WHERE graph=%s",
                                 (g.transaction_id,)).fetchall()


def test_upgrade_from_118(db):
    database = "plan_upgrade_" + uuid4().hex
    admin_dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"]
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {database} OWNER {db.info.user} TEMPLATE template0 ENCODING 'UTF8'")
        try:
            with (psycopg.connect(make_conninfo(admin_dsn, dbname=database), autocommit=True) as owner,
                  psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"], dbname=database), autocommit=True) as runner):
                owner.execute("CREATE EXTENSION branchlab_g0 VERSION '1.18'")
                runner.execute("CREATE TABLE public.sink(id int PRIMARY KEY)")
                graph = PhysicalGraph(runner, uuid4().hex, staged=True)
                graph.register("public.sink")
                graph.stage_insert("insert", "public.sink", {"id": 1})
                freeze(graph)
                tx = LogicalTransaction.adopt(graph)
                receipt = commit_once(tx)
                with owner.transaction(force_rollback=True):
                    owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.19'")
                assert owner.execute("SELECT to_regclass('branchlab_g0.plan_requests')").fetchone()[0] is None
                owner.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.19'")
                assert not owner.execute("TABLE branchlab_g0.plan_reuse_records").fetchall()
                assert commit_once(tx)["digest"] == receipt["digest"]
                assert runner.execute("TABLE public.sink").fetchall() == [(1,)]
        finally:
            admin.execute(f"DROP DATABASE {database}")

