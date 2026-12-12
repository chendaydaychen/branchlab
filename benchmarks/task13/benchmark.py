"""Interleaved independent trials with durable traces and post-commit business checks."""
import argparse
import hashlib
import platform
import subprocess
from pathlib import Path
from random import Random

from benchmarks.incremental_graph_materialization import connections, catalog
from benchmarks.ers_incremental_validation import settings
from branchlab.exact_json import dumps

from .runner import run
from .workloads import ENGINES, cleanup, ms, now, setup, setup_branches


def matrix(kind):
    if kind == "main":
        for rows in (100, 1000):
            for delay in (0, 100):
                for scenario in "NPGFDW":
                    yield rows, delay, 0, scenario, None, False
    elif kind in ("plans", "hits"):
        for delay in (0, 100, 300):
            for scenario in (("SIGNAL",) if kind == "hits" else ("N", "P", "F", "SIGNAL")):
                yield 100, 0, delay, scenario, 4 if scenario == "SIGNAL" else None, scenario == "SIGNAL"
    else:
        for rows in (5000, 10000):
            yield rows, 0, 0, "F", None, False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--matrix", choices=("main", "plans", "hits", "capacity"), default="main")
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--catalog", choices=("fresh", "growing"), default="fresh")
    args = parser.parse_args()
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    with args.out.open("x", encoding="utf-8") as file:
        for rows, model, plan, scenario, targets, validated in matrix(args.matrix):
            for index in range(args.samples+1):
                seed = 13400 + index
                order = list(ENGINES)
                Random(seed).shuffle(order)
                for engine in order:
                    start = now()
                    with connections(args.catalog == "fresh") as (db, writer, admin):
                        connect_ms = ms(start)
                        cfg = settings(db)
                        cfg["extension"] = admin.execute(
                            "SELECT extversion FROM pg_extension WHERE extname='branchlab_g0'").fetchone()[0]
                        assert cfg["extension"] == "1.19" and db.info.server_version == 160006
                        before = catalog(admin)
                        start = now()
                        task = setup_branches(db, targets, validated=validated) if targets else setup(db, rows, seed=seed)
                        fixture_ms = ms(start)
                        result = run(db, writer, task, engine, scenario, seed=seed, model_delay=model, plan_delay=plan)
                        result.update(repo_sha=sha, build_mode="native", pg=cfg, kernel=platform.release(),
                                      workload="independent" if targets else "order", rows=rows if not targets else None,
                                      targets=targets, variant="Validated" if validated and engine=="BL-Semantic" else None,
                                      index=index, warmup=index==0, randomized_order=order, catalog_mode=args.catalog,
                                      catalog_before=before, catalog_after=catalog(admin),
                                      fixture_ms=fixture_ms, connection_ms=connect_ms, matrix=args.matrix,
                                      fixture_signature=hashlib.sha256(dumps([rows, targets, scenario, seed]).encode()).hexdigest())
                        start = now()
                        cleanup(db, task)
                        result.update(cleanup_ms=ms(start))
                        file.write(dumps(result)+"\n")
                        file.flush()
                        print(rows, targets, model, plan, scenario, index, engine, result["outcome"],
                              round(result["logical_total_ms"]), flush=True)
                        expected = "WRITE_BLOCKED" if scenario == "W" and engine != "T-2PL" else "COMMITTED"
                        allowed = {expected, "CAPACITY", "DEADLINE", "RETRYABLE_DB_ERROR"} if args.matrix == "capacity" else {expected}
                        if not result["oracle_pass"] or result["outcome"] not in allowed:
                            raise RuntimeError(f"unexpected outcome; sample retained: {result['reason']}")
                        if args.matrix == "hits" and engine == "BL-Semantic":
                            assert result["local_repairs"] == 1 and result["plan_calls"] == 3


if __name__ == "__main__":
    main()
