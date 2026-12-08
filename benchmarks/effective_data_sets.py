"""Repeatable C/SPI bitmap vs server JSONB-copy benchmark (not a C1 proof).

Use a disposable extension-1.1 DB. ADMIN DSN installs a benchmark-only SQL
baseline; the timed client and all production G0 calls use the ordinary role.
Raw result JSON records timings and allocated relation sizes, including bloat.
"""
import argparse
import json
import math
import os
import statistics
import time
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from branchlab.physical_graph import PhysicalGraph


BASELINE = r"""
CREATE TABLE {schema}.copies(graph text,edge bigint,ids jsonb,PRIMARY KEY(graph,edge));
CREATE FUNCTION {schema}.baseline(op text,p jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $fn$
DECLARE answer jsonb;
BEGIN
  PERFORM 1 FROM branchlab_g0.graphs g WHERE g.id=p->>'graph'
    AND g.owner=session_user AND g.backend=pg_backend_pid() AND g.sealed
    AND g.backend_start=(SELECT backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()) FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'benchmark graph ownership mismatch'; END IF;
  IF op='init' THEN
    INSERT INTO {schema}.copies SELECT graph,id,data_set->'data_nodes'
      FROM branchlab_g0.edges WHERE graph=p->>'graph' AND type='DATA_FLOW';
    RETURN jsonb_build_object('edges',(SELECT count(*) FROM {schema}.copies WHERE graph=p->>'graph'));
  ELSIF op IN ('rows','columns') THEN
    SELECT coalesce(jsonb_agg(n.id ORDER BY n.id),'[]'::jsonb) INTO answer
    FROM {schema}.copies c CROSS JOIN LATERAL jsonb_array_elements_text(c.ids) j(id)
    JOIN branchlab_g0.nodes n ON n.id=j.id::bigint AND n.graph=c.graph
    WHERE c.graph=p->>'graph' AND c.edge=(p->>'edge')::bigint
      AND n.body->>'table_id'=p->>'table_id'
      AND CASE WHEN op='rows' THEN n.body->'row_id'=p->'row_id'
               ELSE n.body->>'column_id'=p->>'column_id' END;
    RETURN jsonb_build_object('data_nodes',answer);
  ELSIF op='prune' THEN
    UPDATE {schema}.copies c SET ids=(
      SELECT coalesce(jsonb_agg(j.id::bigint ORDER BY j.ord),'[]'::jsonb)
      FROM jsonb_array_elements_text(c.ids) WITH ORDINALITY j(id,ord)
      WHERE j.id::bigint NOT IN (SELECT value::bigint FROM jsonb_array_elements_text(p->'remove')))
    WHERE c.graph=p->>'graph' AND c.edge=(p->>'edge')::bigint RETURNING ids INTO answer;
    RETURN jsonb_build_object('remaining_count',jsonb_array_length(answer));
  ELSIF op='get' THEN
    RETURN (SELECT jsonb_build_object('data_nodes',ids) FROM {schema}.copies WHERE graph=p->>'graph' AND edge=(p->>'edge')::bigint);
  END IF;
  RAISE EXCEPTION 'unknown baseline op';
END $fn$;
REVOKE ALL ON {schema}.copies FROM PUBLIC;
GRANT USAGE ON SCHEMA {schema} TO PUBLIC;
"""


def sample(db, action, repetitions, *, rollback=False, warmup=1):
    observations = []
    for i in range(warmup + repetitions):
        if rollback:
            db.execute("BEGIN")
        try:
            start = time.perf_counter_ns()
            result = action()
            elapsed = (time.perf_counter_ns()-start)/1e6
            if i >= warmup:
                observations.append(elapsed)
        finally:
            if rollback:
                db.execute("ROLLBACK")
    ordered = sorted(observations)
    return dict(repetitions=repetitions, warmup=warmup,
                median_ms=statistics.median(observations),
                p95_ms=ordered[math.ceil(.95*len(ordered))-1], samples_ms=observations), result


def relations(admin, schema):
    return admin.execute("""SELECT coalesce(jsonb_object_agg(c.relname,jsonb_build_object(
        'heap',pg_relation_size(c.oid),'indexes',pg_indexes_size(c.oid),
        'total',pg_total_relation_size(c.oid))),'{}') FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relkind='r'""", (schema,)).fetchone()[0]


def run_case(db, admin, n, k, repetitions, compact_storage=False):
    # Ten actual user columns, including the PK: at most 10000 source rows.
    if n % 10 or not 10 <= n <= 100000:
        raise ValueError("N must be a multiple of 10 between 10 and 100000")
    schema = "sets_bench_" + uuid4().hex
    admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    admin.execute(BASELINE.format(schema=schema))
    source = schema + ".source"
    admin.execute(f"CREATE TABLE {source}(id int PRIMARY KEY," + ",".join(f"c{i} int" for i in range(1, 10)) + ")")
    admin.execute(f"INSERT INTO {source} SELECT " + ",".join(["v"]*10) + f" FROM generate_series(1,{n//10}) v")
    login = db.execute("SELECT session_user").fetchone()[0]
    admin.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(sql.Identifier(schema, "source"), sql.Identifier(login)))
    g = PhysicalGraph(db, "bench_"+uuid4().hex)
    result = None
    try:
        start = time.perf_counter()
        # Empty-table statistics can make repeated metadata lookups inside the
        # legacy G0 builder choose sequential scans of its growing node table.
        # Prefer existing indexes during setup; restore before ANY timing.
        db.execute("SET enable_seqscan=off")
        try:
            oid = g.register(source)["registered"]
            q = g.read("q", source)
            for i in range(k):
                # Record deterministic client outputs; no remote model cost.
                g.call("llm", event=f"l{i}", context="benchmark", output={}, inputs=[q])
            g.seal()
        finally:
            db.execute("RESET enable_seqscan")
        build_ms = (time.perf_counter()-start)*1000
        edge = admin.execute("SELECT id FROM branchlab_g0.edges WHERE graph=%s AND src=%s AND type='DATA_FLOW' ORDER BY id LIMIT 1",
                             (g.transaction_id, q)).fetchone()[0]
        def baseline(op, **payload):
            return db.execute(f"SELECT {schema}.baseline(%s,%s)", (op, Jsonb(dict(payload,graph=g.transaction_id)))).fetchone()[0]
        before = g.call("effective_storage")
        metrics = {}
        metrics["bitmap_init"], _ = sample(db, g.init_effective_sets, repetitions, rollback=True)
        metrics["jsonb_init"], _ = sample(db, lambda: baseline("init"), repetitions, rollback=True)
        g.init_effective_sets()
        baseline("init")
        u = g.shared_data_set(q)
        assert u["size"] == n
        rows = dict(kind="rows", table_id=oid, row_ids=[{"id": 1}])
        cols = dict(kind="columns", table_id=oid, column_ids=["c1"])
        metrics["bitmap_rows"], row_mask = sample(db, lambda: g.select(u["universe_id"], rows), repetitions)
        metrics["jsonb_rows"], row_ids = sample(db, lambda: baseline("rows",edge=edge,table_id=oid,row_id={"id": 1}), repetitions)
        metrics["bitmap_columns"], col_mask = sample(db, lambda: g.select(u["universe_id"], cols), repetitions)
        metrics["jsonb_columns"], col_ids = sample(db, lambda: baseline("columns",edge=edge,table_id=oid,column_id="c1"), repetitions)
        assert g.mask_op("materialize",row_mask)["data_nodes"] == row_ids["data_nodes"]
        assert g.mask_op("materialize",col_mask)["data_nodes"] == col_ids["data_nodes"]
        removal = g.mask_op("union",row_mask,col_mask)
        remove_ids = g.mask_op("materialize",removal)["data_nodes"]
        metrics["bitmap_prune"], new = sample(db,lambda: g.remove_from_edge(edge,mask=removal),repetitions,rollback=True)
        metrics["jsonb_prune"], reference = sample(db,lambda: baseline("prune",edge=edge,remove=remove_ids),repetitions,rollback=True)
        assert new["remaining_count"] == reference["remaining_count"]
        # Measure equal materialized response bodies, including JSON transport.
        full_mask = g.select(u["universe_id"],dict(kind="all"))
        metrics["bitmap_materialize"], a = sample(db,lambda: g.mask_op("materialize",full_mask),repetitions)
        metrics["jsonb_materialize"], b = sample(db,lambda: baseline("get",edge=edge),repetitions)
        assert a == b
        if compact_storage:
            active = admin.execute("SELECT count(*) FROM branchlab_g0.graphs").fetchone()[0]
            if active != 1:
                raise RuntimeError("--compact-storage requires a dedicated benchmark DB with only the current graph")
            # Untimed compaction removes aborted-sample/prior-case dead tuples,
            # making relation-level footprint attributable to this one graph.
            names = admin.execute("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                                  "WHERE n.nspname='branchlab_g0' AND c.relkind='r'").fetchall()
            for (name,) in names:
                admin.execute(sql.SQL("VACUUM (FULL, ANALYZE) {}").format(sql.Identifier("branchlab_g0",name)))
            admin.execute(sql.SQL("VACUUM (FULL, ANALYZE) {}").format(sql.Identifier(schema,"copies")))
        after = g.call("effective_storage")
        allocated = after["allocated_relations"]
        derived = sum(allocated[t]["total"] for t in ("shared_sets","set_positions","edge_effective_sets"))
        g0 = sum(v["total"] for t,v in allocated.items() if t not in ("shared_sets","set_positions","edge_effective_sets"))
        baseline_size = relations(admin,schema)["copies"]
        result = dict(N=n,K=k,source_rows=n//10,g0_build_excluded_ms=build_ms,timing=metrics,storage_compacted=compact_storage,
                      theoretical_id_payload_bytes=8*n*k,theoretical_shared_id_plus_masks_bytes=8*n+k*((n+7)//8),
                      storage_before=before,storage_after=after,
                      allocated_mapping_and_indexes=allocated["set_positions"],
                      allocated_derived_total=derived,allocated_g0_plus_derived_total=g0+derived,
                      allocated_jsonb_copies=baseline_size)
        print(f"N={n} K={k}: init={metrics['bitmap_init']['median_ms']:.2f}ms prune={metrics['bitmap_prune']['median_ms']:.2f}ms",flush=True)
        return result
    finally:
        start = time.perf_counter_ns()
        g.release()
        if result is not None:
            result["release_excluded_ms"] = (time.perf_counter_ns()-start)/1e6
        admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes",nargs="+",type=int,default=[1000,10000,100000])
    parser.add_argument("--edges",nargs="+",type=int,default=[1,10,30])
    parser.add_argument("--repetitions",type=int,default=5)
    parser.add_argument("--output",required=True)
    parser.add_argument("--compact-storage",action="store_true",
                        help="untimed VACUUM FULL on a dedicated benchmark DB for per-case physical footprints")
    args = parser.parse_args()
    if args.repetitions < 1 or any(k<1 or k>30 for k in args.edges):
        parser.error("positive repetitions and K between 1 and 30 required")
    results = dict(method="C/SPI bytea vs benchmark-only server JSONB per-edge copies",cases=[],
        notes=["Timed client is a non-superuser; baseline SQL is SECURITY DEFINER with graph/session check.",
               "All times include SPI, ownership checking, client serialization, Unix socket round-trip and JSON decoding.",
               "BEGIN/ROLLBACK outside timed region; init/prune rolled back after every sample so each sample starts identically.",
               "One warmup per primitive; source/G0 construction and external models excluded.",
               "Only G0 setup uses enable_seqscan=off to prefer existing metadata indexes; RESET before all measured operations.",
               "Row/column responses differ: bitmap hex vs ordered ID list. Materialize returns equal JSON bodies.",
               "Relation totals include TOAST, indexes, free pages and prior-case/dead tuples; graph_rows_bytes is scoped live tuple payload.",
               "With --compact-storage, untimed VACUUM FULL removes dead tuples after timing and requires only the current graph in a dedicated DB.",
               "Physical space is allocated at relation level. The compacted single-graph DB provides per-case totals with normal fixed page/index overhead.",
               "p95 uses nearest-rank; five samples are preliminary, not a stable tail-latency estimate."])
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"],autocommit=True) as db, \
         psycopg.connect(os.environ["BRANCHLAB_G0_ADMIN_DSN"],autocommit=True) as admin:
        results["server_version"] = db.execute("SELECT version()").fetchone()[0]
        for n in args.sizes:
            for k in args.edges:
                results["cases"].append(run_case(db,admin,n,k,args.repetitions,args.compact_storage))
                with open(args.output,"w",encoding="utf-8") as f:
                    json.dump(results,f,indent=2)


if __name__ == "__main__":
    main()
