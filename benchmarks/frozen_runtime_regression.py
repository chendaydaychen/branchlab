"""Profile unchanged order trials with optional PostgreSQL nested EXPLAIN."""
import argparse
import os
from pathlib import Path
import platform
import re

import psycopg
from psycopg import sql

from benchmarks.frozen_graph_runtime_reuse import trial
from benchmarks.ers_incremental_validation import settings
from branchlab.exact_json import dumps, loads


def catalog(db):
    return db.execute("""
        SELECT jsonb_object_agg(c.relname, jsonb_build_object(
            'rows_estimate', c.reltuples, 'live', s.n_live_tup, 'dead', s.n_dead_tup,
            'bytes', pg_total_relation_size(c.oid), 'index_bytes', pg_indexes_size(c.oid),
            'last_analyze', s.last_analyze, 'last_autoanalyze', s.last_autoanalyze))
        FROM pg_class c JOIN pg_stat_all_tables s ON s.relid=c.oid
        WHERE s.schemaname='branchlab_g0'
    """).fetchone()[0]


def run(args):
    runner_dsn = os.environ["BRANCHLAB_G0_DSN"]
    source_dsn = os.environ["BRANCHLAB_G0_ADMIN_DSN"] if args.auto_explain else runner_dsn
    with (psycopg.connect(source_dsn, autocommit=True) as db,
          psycopg.connect(runner_dsn, autocommit=True) as writer):
        plans = []

        def capture(diag):
            payload = diag.message_primary or ""
            match = re.match(r"duration: ([\d.]+) ms  plan:\n(.*)", payload, re.S)
            if match:
                plans.append(dict(duration_ms=float(match[1]), explain=loads(match[2])))

        if args.auto_explain:
            db.execute(sql.SQL("LOAD {}").format(sql.Literal(args.auto_explain)))
            for name, value in {
                "auto_explain.log_min_duration": args.explain_ms, "auto_explain.log_analyze": "on",
                "auto_explain.log_nested_statements": "on", "auto_explain.log_buffers": "on",
                "auto_explain.log_triggers": "on", "auto_explain.log_timing": "on",
                "auto_explain.log_format": "json", "client_min_messages": "log",
            }.items():
                db.execute("SELECT set_config(%s,%s,false)", (name, str(value)))
            db.execute(sql.SQL("SET SESSION AUTHORIZATION {}").format(sql.Identifier(writer.info.user)))
            db.add_notice_handler(capture)
        if args.jit != "default":
            db.execute("SELECT set_config('jit',%s,false)", (args.jit,))
        configuration = settings(db)
        for key in ("server_encoding", "default_statistics_target", "plan_cache_mode"):
            configuration[key] = db.execute("SELECT current_setting(%s)", (key,)).fetchone()[0]
        configuration["lc_collate"], configuration["lc_ctype"] = db.execute(
            "SELECT datcollate,datctype FROM pg_database WHERE datname=current_database()").fetchone()
        configuration["server_build"] = db.execute("SELECT version()").fetchone()[0]
        library, version = db.execute("""
            SELECT probin, extversion FROM pg_proc,pg_extension
            WHERE pg_proc.oid='branchlab_g0.call(text,jsonb)'::regprocedure AND extname='branchlab_g0'
        """).fetchone()
        samples = []
        initial = catalog(db)
        for rounds in args.rounds:
            for index in range(args.samples):
                plans.clear()
                sample = trial(db, writer, args.rows, rounds)
                sample.update(rounds=rounds, sample_index=index, backend_pid=db.info.backend_pid, plans=list(plans))
                samples.append(sample)
                print(rounds, index, sample["status"], round(sample["lifecycle_ms"], 2), len(plans), flush=True)
                args.output.write_text(dumps(dict(
                    database=db.info.dbname, library=library, extension=version, platform=platform.platform(),
                    cpu_count=os.cpu_count(), settings=configuration, initial_catalog=initial,
                    final_catalog=catalog(db), rows=args.rows, samples=samples,
                )) + "\n", encoding="utf-8")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--rows", type=int, default=1000)
    cli.add_argument("--rounds", nargs="+", type=int, default=[0, 4])
    cli.add_argument("--samples", type=int, default=10)
    cli.add_argument("--jit", choices=("default", "on", "off"), default="default")
    cli.add_argument("--auto-explain")
    cli.add_argument("--explain-ms", type=int, default=100)
    cli.add_argument("--output", type=Path, required=True)
    run(cli.parse_args())
