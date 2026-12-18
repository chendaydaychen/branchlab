"""Paired live procurement comparisons on isolated schemas, one writer per order."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import getpass
import json
import os
from pathlib import Path

from .live_procurement import (Provider, GeneratedRules, Procurement, UNIFIED_CASES,
                               configure_graph_plans, connections, run, setup)

MODES = ("T-OCC", "T-2PL", "T-Repair", "BL-Semantic")


def sample(args, key, case, engine):
    name, scenario, weight = case
    provider = Provider(args.base, key, args.model, "codex")
    if engine == "BL-Semantic":
        provider.rules = GeneratedRules()
    with connections(True) as (db, writer, _):
        task = Procurement(setup(db, 2).schema, semantic_workflow=provider.rules)
        db.execute(f"UPDATE {task.schema}.servers SET weight=%s WHERE id='B'", (weight,))
        configure_graph_plans(db, "cached")
        job = run(db, writer, task, engine, scenario, provider=provider, live_timeouts=True,
                  model_delay=0, plan_delay=0, deadline_s=400)
        result = {k: job[k] for k in ("engine", "outcome", "oracle_pass", "logical_total_ms",
                  "model_calls", "local_repairs", "whole_restarts", "writer_commit_order",
                  "writer_outcome", "writer_latency_ms", "actual_business_rows")}
        result.update(case=name, model=args.model, calls=[
            (c["event"], round(c["ms"], 2), c["ok"])
            for t in job["trace"] for c in t["calls"] if c["kind"] == "model"])
        if provider.rules:
            result.update(evidence=provider.rules.history,
                          plans=[{k: len(t["initial_plan"][k]["rules"]) for k in ("pruning", "svn")}
                                 for t in job["trace"] if "initial_plan" in t])
        if job["writers"]:
            w, = job["writers"]
            result["blocked"] = w["blocked"]
            if "acquired_ns" in w:
                result["writer_lock_ms"] = (w["acquired_ns"]-w["lock_requested_ns"])/1e6
            if w["status"] == "COMMITTED" and job["outcome"] == "COMMITTED":
                first, = db.execute(f"""SELECT pg_xact_commit_timestamp(o.xmin) <
                    pg_xact_commit_timestamp(s.xmin) FROM {task.schema}.orders o,
                    {task.schema}.servers s WHERE s.id='A'""").fetchone()
                if first is None or first != (engine == "T-2PL"):
                    raise ValueError("unexpected durable commit order")
        return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--cases", nargs="+", choices=[c[0] for c in UNIFIED_CASES])
    p.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    args = p.parse_args()
    key = os.environ.get("SEMCC_MODEL_KEY") or getpass.getpass("Model key: ")
    with args.out.open("x") as out, ThreadPoolExecutor(4) as pool:
        for case in UNIFIED_CASES:
            if args.cases and case[0] not in args.cases:
                continue
            jobs = [pool.submit(sample, args, key, case, m) for m in args.modes]
            for future in as_completed(jobs):
                row = future.result()
                print(json.dumps(row), file=out, flush=True)
                print(row["case"], row["engine"], row["outcome"], row["model_calls"],
                      round(row["logical_total_ms"]), row["writer_outcome"], flush=True)


if __name__ == "__main__":
    main()
