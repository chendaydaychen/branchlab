"""W01--W12: native private intents, real source reads/normal roles/commits."""
from copy import deepcopy
import json
import os
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
import pytest

from branchlab.physical_graph import PhysicalGraph
from test_effective_data_sets import db
from test_conflict_validation import concurrent


@pytest.fixture
def staged(db):
    schema="pws_"+uuid4().hex
    db.execute(f"CREATE SCHEMA {schema}")
    graphs=[]
    def create(definition="id int PRIMARY KEY,n numeric,t text", *, rows=()):
        table=schema+".t"+str(len(graphs))
        db.execute(f"CREATE TABLE {table}({definition})")
        g=PhysicalGraph(db,uuid4().hex,staged=True); graphs.append(g)
        g.register(table)
        return g,table
    yield create
    for g in graphs:
        try: g.release()
        except psycopg.Error as e:
            if "graph missing" not in str(e): raise
    db.execute(f"DROP SCHEMA {schema} CASCADE")


def freeze(g,internal=(),rules=()):
    g.seal(); g.init_effective_sets(); g.build_core_graph(internal)
    g.install_semantic_nodes(dict(version=1,rules=list(rules))); g.build_semantic_graph(); g.db.commit()


def rr(g,propagate=False):
    g.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    try: return g.propagate_invalidations() if propagate else g.validate_conflicts()
    finally: g.db.execute("ROLLBACK")


def test_w02_w09_w11_real_order_example(db):
    from examples.private_write_set import run
    result = run(db)
    assert len(result["cases"]) == 3
    assert all(c["release_preserved_external_rows"] for c in result["cases"])


def test_w04_native_exact_numeric(staged,db):
    g,table=staged("id numeric PRIMARY KEY,n numeric,t text")
    # Pass exact JSON text through native JSONB, avoiding client float decoding.
    request=json.dumps(dict(graph=g.transaction_id,event="exact",relation=table))[:-1]+',"values":{"id":9007199254740993,"n":12345678901234567890.1234567890123456789,"t":null}}'
    db.execute("SELECT branchlab_g0.call('stage_insert',%s::jsonb)",(request,))
    value=db.execute("SELECT branchlab_g0.call('get_private_write_set',%s::jsonb)->'intents'->0->'row_value'->>'n'",(json.dumps(dict(graph=g.transaction_id)),)).fetchone()[0]
    assert value=="12345678901234567890.1234567890123456789"
    assert db.execute(f"TABLE {table}").fetchall()==[]


@pytest.mark.parametrize("ddl",[
    "CREATE INDEX extra ON {table}(n) WHERE n>0",
    "CREATE INDEX extra ON {table}((n+1))",
    "ALTER TABLE {table} ADD CONSTRAINT excluded EXCLUDE USING btree(id WITH =)",
    "ALTER TABLE {table} ADD CONSTRAINT fk FOREIGN KEY(id) REFERENCES {table}(id)",
])
def test_w04_additional_constraints_rejected(staged,db,ddl):
    g,table=staged()
    db.execute(ddl.format(table=table))
    with pytest.raises(psycopg.Error): g.stage_insert("bad",table,dict(id=1,n=2,t=None))
    assert g.private_write_set()["intent_count"]==0 and not g.snapshot()["nodes"]


def test_w01_modes_and_private_commit(staged,db,concurrent):
    g,table=staged()
    with pytest.raises(psycopg.Error,match="mode mismatch"): g.insert("bad",table,dict(id=1,n=2,t="a"))
    assert g.private_write_set()["execution_mode"]=="staged"
    writer=g.stage_insert("write",table,dict(id=1,n=2,t="a"))
    assert g.record(writer)["result_ref"]==[dict(id=1,n=2,t="a")]
    assert db.execute(f"TABLE {table}").fetchall()==concurrent.execute(f"TABLE {table}").fetchall()==[]
    assert g.private_write_set()["intent_count"]==1
    legacy=PhysicalGraph(db,uuid4().hex)
    try:
        legacy.register(table)
        with pytest.raises(psycopg.Error,match="mode mismatch"): legacy.stage_insert("bad",table,dict(id=2,n=2,t="a"))
        legacy.insert("real",table,dict(id=2,n=3,t="legacy"))
        assert concurrent.execute(f"SELECT id FROM {table}").fetchall()==[(2,)]
        assert legacy.private_write_set()["execution_mode"]=="legacy"
    finally: legacy.release()


def test_w03_overlay_provenance_and_filters(staged,db):
    g,table=staged()
    db.execute(f"INSERT INTO {table} VALUES(1,1,'external')")
    w=g.stage_insert("write",table,dict(id=2,n=5,t=None))
    q=g.read("own",table,filter={"t":None},predicates=[dict(column="n",op="ge",value=4)])
    assert g.record(q)["result_ref"]==[dict(id=2,n=5,t=None)]
    assert len(g.record(q)["visible_intent_refs"])==1
    q2=g.read("not_matching",table,filter={"id":99})
    assert g.record(q2)["result_ref"]==[] and g.record(q2)["visible_intent_refs"]==g.record(q)["visible_intent_refs"]
    snap=g.snapshot(); own=[n for n in snap["nodes"] if n["kind"]=="Data" and n["record"].get("producer")==w]
    assert len(own)==3 and all(n["record"]["version_ref"].startswith("staged:") for n in own)
    assert {n["record"]["version_source"] for n in own}=={"private_intent"}
    assert len({n["record"]["version_ref"] for n in own})==1
    assert any(e["type"]=="READ_OWN_WRITE" and e["src"]==w and e["dst"]==q for e in snap["edges"])


def test_w10_private_current_and_historical_refs(staged,concurrent):
    g,table=staged()
    early=g.read("before",table)
    writer=g.stage_insert("write",table,dict(id=1,n=5,t="private"))
    reader=g.read("after",table)
    target=g.invoke_llm("consumer",lambda _: {},"own input",inputs=[reader])
    freeze(g,[reader])
    before=(g.snapshot(),g.core_graph(),g.private_write_set())
    r=rr(g)
    assert not r["version_changes"] and not r["unverifiable_data_node_ids"]
    assert r["stats"]["own_read_data_node_count"]==3 and r["stats"]["private_intent_count"]==1
    assert r["private_write_observations"][0]["key_status"]=="OBSERVED_KEY_ABSENT"
    checks={c["sql_id"]:c for c in r["logical_checks"] if c["dependency"]["kind"]=="visible_relation_range"}
    assert checks[early]["status"]==checks[reader]["status"]=="MEMBERSHIP_UNCHANGED"
    assert checks[early]["visible_intent_refs"]==[]
    assert all(x["version_source"]=="private_intent" and x["current_value"] is not None for x in r["own_read_obligations"])
    p=rr(g,True)
    assert p["invalid_node_ids"]==p["pending_node_ids"]==[]
    concurrent.execute(f"INSERT INTO {table} VALUES(1,99,'real')")
    collision=rr(g)
    assert collision["private_write_observations"][0]["key_status"]=="KEY_COLLISION"
    assert collision["private_write_observations"][0]["commit_candidate_blocked"] is True
    check=next(c for c in collision["logical_checks"] if c["sql_id"]==reader)
    assert check["status"]=="UNVERIFIABLE" and check["private_key_collision"]
    p=rr(g,True); nodes={n["node_id"]:n for n in p["node_states"]}
    assert nodes[reader]["state"]=="INVALID" and nodes[target]["state"]=="PENDING"
    assert (g.snapshot(),g.core_graph(),g.private_write_set())==before


@pytest.mark.parametrize("values",[dict(id=1,n=2),dict(id=1,n=2,t="a",extra=1),dict(id=None,n=2,t="a"),
    dict(id="1",n=2,t="a"),dict(id=1,n="2",t="a"),dict(id=1,n=2,t=True),dict(id=1,n="NaN",t="a"),
    dict(id=2147483648,n=2,t="a")])
def test_w04_bad_values_atomic(staged,db,values):
    g,table=staged()
    before=g.snapshot()
    with pytest.raises(psycopg.Error): g.stage_insert("bad",table,values)
    assert g.snapshot()==before and g.private_write_set()["intent_count"]==0
    assert db.execute(f"TABLE {table}").fetchall()==[]


def test_w04_composite_normalization_and_binding(staged,db):
    g,table=staged("tenant varchar(12),id bigint,n numeric(8,2),b boolean,t text NOT NULL,PRIMARY KEY(tenant,id)")
    source=g.invoke_llm("bound",lambda _: {"name":"from model"},"actual output")
    raw='{"tenant":"a","id":9007199254740993,"n":1.235,"b":true}'
    values=json.loads(raw)
    w=g.stage_insert("typed",table,values,bindings=[dict(column="t",node=source,key="name")])
    result=g.record(w)["result_ref"][0]
    assert result["id"]==9007199254740993 and result["n"]==1.24 and result["b"] is True
    assert result["t"]=="from model"
    assert g.private_write_set()["intents"][0]["row_id"]==dict(tenant="a",id=9007199254740993)
    assert any(e["type"]=="OUTPUT" and e["src"]==source and e["dst"]==w for e in g.snapshot()["edges"])


@pytest.mark.parametrize("definition",["id int PRIMARY KEY,n int UNIQUE,t text", "id int PRIMARY KEY,n int CHECK(n>0),t text",
    "id int PRIMARY KEY,n int DEFAULT 1,t text", "id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,n int,t text",
    "id int PRIMARY KEY,n int,t text GENERATED ALWAYS AS (n::text) STORED", "id date PRIMARY KEY,n int,t text"])
def test_w04_unsupported_target(staged,db,definition):
    g,table=staged(definition)
    before=g.snapshot()
    with pytest.raises(psycopg.Error): g.stage_insert("bad",table,dict(id=1,n=2,t="a"))
    assert g.snapshot()==before and g.private_write_set()["intent_count"]==0


def test_w04_unique_index_and_trigger_rejected(staged,db):
    g,table=staged()
    db.execute(f"CREATE UNIQUE INDEX other_unique ON {table}(t)")
    with pytest.raises(psycopg.Error): g.stage_insert("bad",table,dict(id=1,n=2,t="a"))
    db.execute(f"DROP INDEX {table.rsplit('.',1)[0]}.other_unique")
    schema=table.rsplit('.',1)[0]
    db.execute(f"CREATE FUNCTION {schema}.fail() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'business trigger executed'; END $$")
    db.execute(f"CREATE TRIGGER forbidden BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {schema}.fail()")
    with pytest.raises(psycopg.Error,match="unsupported relation"): g.stage_insert("bad",table,dict(id=1,n=2,t="a"))
    assert db.execute(f"TABLE {table}").fetchall()==[]


def test_w05_duplicates_scope_and_overlap(staged,db,concurrent):
    g,table=staged()
    db.execute(f"INSERT INTO {table} VALUES(1,1,'external')")
    with pytest.raises(psycopg.Error,match="already exists"): g.stage_insert("exists",table,dict(id=1,n=2,t="a"))
    g.stage_insert("first",table,dict(id=2,n=2,t="private"))
    with pytest.raises(psycopg.Error): g.stage_insert("second",table,dict(id=2,n=3,t="replacement"))
    other=PhysicalGraph(db,uuid4().hex,staged=True)
    try:
        other.register(table)
        assert other.record(other.read("before",table))["result_ref"]==[dict(id=1,n=1,t="external")]
        other.stage_insert("independent",table,dict(id=2,n=5,t="other graph"))
        assert other.private_write_set()["intent_count"]==1
    finally: other.release()
    concurrent.execute(f"INSERT INTO {table} VALUES(2,99,'committed')")
    with pytest.raises(psycopg.Error,match="overlaps"): g.read("new_read",table)
    assert g.private_write_set()["intent_count"]==1


def test_w06_event_retry_and_no_replace(staged,concurrent):
    g,table=staged()
    values=dict(id=1,n=2,t="private")
    first=g.stage_insert("event",table,values)
    before=g.snapshot()
    concurrent.execute(f"INSERT INTO {table} VALUES(1,99,'external')")
    assert g.stage_insert("event",table,values)==first
    assert g.snapshot()==before and g.private_write_set()["intent_count"]==1
    with pytest.raises(psycopg.Error,match="different request"): g.stage_insert("event",table,dict(id=1,n=3,t="different"))
    for op in ["publish","replace_intent","delete_intent"]:
        with pytest.raises(psycopg.Error,match="unknown"): g.call(op)


def test_w01_forgery_and_frozen_reject(staged):
    g,table=staged()
    for key in ["producer","intent_id","version_ref","visible_intent_refs","scope","row_id"]:
        with pytest.raises(psycopg.Error,match="unknown field"):
            g.call("stage_insert",event="bad",relation=table,values=dict(id=1,n=2,t="a"),**{key:"fake"})
    g.stage_insert("first",table,dict(id=1,n=2,t="a")); g.seal()
    with pytest.raises(psycopg.Error,match="sealed"): g.stage_insert("later",table,dict(id=2,n=2,t="a"))


def test_w07_transactions_and_write_fault(staged,db):
    g,table=staged(); before=g.snapshot()
    db.execute("BEGIN"); g.stage_insert("rolled_back",table,dict(id=1,n=2,t="a")); db.execute("ROLLBACK")
    assert g.snapshot()==before and g.private_write_set()["intent_count"]==0
    db.execute("BEGIN; SAVEPOINT intent")
    g.stage_insert("savepoint",table,dict(id=1,n=2,t="a")); db.execute("ROLLBACK TO SAVEPOINT intent; COMMIT")
    assert g.snapshot()==before and g.private_write_set()["intent_count"]==0
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for controlled WRITE-edge fault")
    schema=table.rsplit('.',1)[0]
    with psycopg.connect(dsn,autocommit=True) as admin:
        admin.execute(f"CREATE FUNCTION {schema}.edge_fail() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            f"IF NEW.graph='{g.transaction_id}' AND NEW.type='WRITE' AND (SELECT count(*) FROM branchlab_g0.edges WHERE graph=NEW.graph AND src=NEW.src AND type='WRITE')=2 "
            "THEN RAISE EXCEPTION 'second write edge fault'; END IF; RETURN NEW; END $$")
        admin.execute(f"CREATE TRIGGER pws_fault AFTER INSERT ON branchlab_g0.edges FOR EACH ROW EXECUTE FUNCTION {schema}.edge_fail()")
        try:
            with pytest.raises(psycopg.Error,match="second write"): g.stage_insert("fault",table,dict(id=1,n=2,t="a"))
            assert g.snapshot()==before and g.private_write_set()["intent_count"]==0
        finally: admin.execute(f"DROP TRIGGER pws_fault ON branchlab_g0.edges; DROP FUNCTION {schema}.edge_fail()")
    assert db.execute(f"TABLE {table}").fetchall()==[]


def test_w08_acl_cross_session_release_and_no_compensation(staged,db,concurrent):
    g,table=staged(); g.stage_insert("write",table,dict(id=1,n=2,t="private"))
    with pytest.raises(psycopg.errors.InsufficientPrivilege): db.execute("SELECT * FROM branchlab_g0.private_write_set")
    with pytest.raises(psycopg.errors.InsufficientPrivilege): db.execute("DELETE FROM branchlab_g0.private_write_set")
    clone=PhysicalGraph(concurrent,g.transaction_id,create=False)
    with pytest.raises(psycopg.Error,match="another session"): clone.private_write_set()
    concurrent.execute(f"INSERT INTO {table} VALUES(1,99,'external')")
    g.release()
    assert concurrent.execute(f"TABLE {table}").fetchall()==[(1,99,"external")]
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if dsn:
        with psycopg.connect(dsn) as admin:
            assert admin.execute("SELECT count(*) FROM branchlab_g0.private_write_set WHERE graph=%s",(g.transaction_id,)).fetchone()[0]==0


@pytest.mark.parametrize("change",["ALTER TABLE {table} ADD COLUMN added int", "CREATE UNIQUE INDEX new_unique ON {table}(t)"])
def test_w08_post_stage_ddl_refused(staged,db,concurrent,change):
    g,table=staged(); g.stage_insert("write",table,dict(id=1,n=2,t="private")); q=g.read("own",table)
    freeze(g)
    before=g.snapshot(); concurrent.execute(change.format(table=table))
    with pytest.raises(psycopg.Error): rr(g)
    assert g.snapshot()==before and g.private_write_set()["intent_count"]==1


def test_w08_separately_owned_target_privileges(staged,db):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for separately owned target")
    g,base=staged(); table=base.rsplit('.',1)[0]+".admin_target"
    login=db.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(dsn,autocommit=True) as admin:
        admin.execute(f"CREATE TABLE {table}(id int PRIMARY KEY,n int,t text)")
        target=sql.Identifier(*table.split('.')); role=sql.Identifier(login)
        admin.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(target,role)); g.register(table)
        with pytest.raises(psycopg.Error): g.stage_insert("no_insert",table,dict(id=1,n=2,t="a"))
        admin.execute(sql.SQL("GRANT INSERT ON {} TO {}").format(target,role))
        g.stage_insert("write",table,dict(id=1,n=2,t="a")); g.read("own",table); freeze(g)
        admin.execute(sql.SQL("REVOKE INSERT ON {} FROM {}").format(target,role))
        with pytest.raises(psycopg.Error): rr(g)
        admin.execute(sql.SQL("GRANT INSERT ON {} TO {}").format(target,role))
        admin.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(target,role))
        with pytest.raises(psycopg.Error): rr(g)
        assert admin.execute(f"TABLE {table}").fetchall()==[]


@pytest.mark.parametrize("fault",["value","token","refs","write_set"])
def test_w09_frozen_provenance_corruption_refused(staged,fault):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for isolated PWS corruption")
    g,table=staged(); writer=g.stage_insert("write",table,dict(id=1,n=2,t="a")); reader=g.read("own",table); freeze(g)
    with psycopg.connect(dsn,autocommit=True) as admin:
        if fault in ("value","token"):
            node=admin.execute("SELECT id FROM branchlab_g0.nodes WHERE graph=%s AND kind='Data' AND body->>'column_id'='n'",(g.transaction_id,)).fetchone()[0]
            saved=admin.execute("SELECT body FROM branchlab_g0.nodes WHERE id=%s",(node,)).fetchone()[0]
            changed=deepcopy(saved); changed["value_ref" if fault=="value" else "version_ref"]=99 if fault=="value" else "fake"
        else:
            node=reader if fault=="refs" else writer
            saved=admin.execute("SELECT body FROM branchlab_g0.nodes WHERE id=%s",(node,)).fetchone()[0]
            changed=deepcopy(saved); changed["visible_intent_refs" if fault=="refs" else "write_set_ref"]=[]
        try:
            admin.execute("UPDATE branchlab_g0.nodes SET body=%s WHERE id=%s",(Jsonb(changed),node))
            with pytest.raises(psycopg.Error,match="inconsistent"): rr(g)
        finally: admin.execute("UPDATE branchlab_g0.nodes SET body=%s WHERE id=%s",(Jsonb(saved),node))
    assert rr(g)["stats"]["private_intent_count"]==1


def test_w09_own_svn_rejected(staged):
    g,table=staged(); g.stage_insert("write",table,dict(id=1,n=2,t="a")); q=g.read("own",table)
    target=g.invoke_llm("consumer",lambda _: {},"own",inputs=[q]); g.seal(); g.init_effective_sets(); g.build_core_graph([q])
    oid=g.snapshot()["nodes"][0]["record"]["logical_dependencies"][0]["table_id"]
    rule=dict(rule_id="forbidden",protected_result=target,bindings=[dict(name="x",source_sql_id=q,table_id=oid,row_id={"id":1},column_id="n")],
        predicate=dict(op="le",args=[{"ref":"x"},{"const":{"type":"numeric","value":"10"}}]))
    with pytest.raises(psycopg.Error,match="self-produced"): g.install_semantic_nodes(dict(version=1,rules=[rule]))


def test_w07_cancel_has_no_partial_intent(staged,db,concurrent):
    g,table=staged(); before=g.snapshot()
    concurrent.execute("BEGIN"); concurrent.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    db.execute("BEGIN; SET LOCAL statement_timeout='100ms'")
    try:
        with pytest.raises(psycopg.errors.QueryCanceled): g.stage_insert("cancelled",table,dict(id=1,n=2,t="a"))
    finally: db.execute("ROLLBACK"); concurrent.execute("ROLLBACK")
    assert g.snapshot()==before and not g.private_write_set()["intents"]


def test_w12_upgrade_16_keeps_legacy_and_allows_new_staged(db):
    dsn=os.environ.get("BRANCHLAB_G0_ADMIN_DSN")
    if not dsn: pytest.skip("admin DSN for isolated upgrade")
    name="pws_upgrade_"+uuid4().hex; login=db.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(dsn,autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(sql.Identifier(name)))
        try:
            control.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(sql.Identifier(name),sql.Identifier(login)))
            with psycopg.connect(make_conninfo(dsn,dbname=name),autocommit=True) as admin, \
                 psycopg.connect(make_conninfo(os.environ["BRANCHLAB_G0_DSN"],dbname=name),autocommit=True) as normal:
                admin.execute("CREATE EXTENSION branchlab_g0 VERSION '1.6'")
                normal.execute("CREATE SCHEMA demo; CREATE TABLE demo.t(id int PRIMARY KEY,n int,t text)")
                old=PhysicalGraph(normal,uuid4().hex); old.register("demo.t"); old.insert("real","demo.t",dict(id=1,n=1,t="legacy")); old.seal()
                before=old.snapshot(); admin.execute("ALTER EXTENSION branchlab_g0 UPDATE TO '1.7'")
                assert old.snapshot()==before and old.private_write_set()["execution_mode"]=="legacy"
                new=PhysicalGraph(normal,uuid4().hex,staged=True)
                new.register("demo.t"); new.stage_insert("private","demo.t",dict(id=2,n=2,t="staged"))
                assert normal.execute("SELECT id FROM demo.t ORDER BY id").fetchall()==[(1,)]
                new.release(); old.release()
        finally: control.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
