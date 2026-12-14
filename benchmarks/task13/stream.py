"""Paired finite open-loop bursts with a serial, independently scheduled input writer."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg import sql

from benchmarks.incremental_graph_materialization import connections
from branchlab.exact_json import dumps
from .concurrent_agents import STRATEGIES, now, sleep_until, trial
from .oracle import configure

CHANGES = {"note": "note=note||'x'", "guard": "n=n+1", "move": "id=id+1"}
PATHS = ("T-OCC", "baseline", "direct", "fast")
CATALOG_PATHS = ("T-OCC", "baseline", "fast", "cached")
TEMPLATE_PATHS = ("T-OCC", "cached", "cold", "warm")
LAZY_PATHS = ("T-OCC", "cold", "warm", "lazy")
GRAPH_PATHS = ("T-OCC", "lazy", "reuse", "batched")
INITIAL_PATHS = ("T-OCC", "batched", "compact")
PARALLEL_PATHS = ("T-OCC", "adaptive", "parallel")
RECOVERY_PATHS = ("T-OCC", "compact", "exact", "adaptive")
PAPER_PATHS = ("T-2PL", "T-OCC", "restart", "compact", "prepared")
TIMING_PATHS = ("T-2PL", "T-OCC", "compact")


def expected(history, timestamp, targets):
    ids = [1] * targets
    for entry in history:
        if entry["status"] != "COMMITTED":
            continue
        if entry["commit_timestamp"] == timestamp:
            raise RuntimeError("ambiguous commit order")
        if entry["commit_timestamp"] < timestamp:
            ids[entry.get("branch", 0)] = entry["id"]
    return ids


@dataclass(frozen=True)
class Stream:
    targets: int
    kind: str
    offsets_ms: tuple
    execution: str = "baseline"
    writers: int = 1

    def write(self, db, task, epoch):
        if self.writers == 1:
            return self._write_branch(db, task, epoch, 0)
        with psycopg.connect(db.info.dsn, autocommit=True) as second, ThreadPoolExecutor(1) as pool:
            configure(second)
            other = pool.submit(self._write_branch, second, task, epoch, 1)
            events = self._write_branch(db, task, epoch, 0) + other.result()
        return sorted(events, key=lambda e: e["arrival_ns"])

    def _write_branch(self, db, task, epoch, branch):
        events = []
        query = sql.SQL("UPDATE {} SET {} RETURNING id,n,note,xmin::text").format(
            sql.Identifier(task.schema, f"items{branch}"), sql.SQL(CHANGES[self.kind]))
        for offset in self.offsets_ms[branch::self.writers]:
            arrival = epoch + offset * 1000000
            sleep_until(arrival)
            event = dict(arrival_ns=arrival, start_ns=now(), branch=branch)
            try:
                rows = db.execute(query).fetchall()
            except psycopg.Error as exc:
                event.update(status="DB_ERROR", end_ns=now(), sqlstate=exc.sqlstate, reason=str(exc))
            else:
                end = now()
                ((key, score, note, xid),) = rows
                stamp = db.execute("SELECT pg_xact_commit_timestamp(%s::xid)", (xid,)).fetchone()[0]
                event.update(status="COMMITTED", end_ns=end, id=key, n=score, note=note,
                             xid=xid, commit_timestamp=stamp.isoformat())
            events.append(event)
        return events

    def audit(self, db, task, jobs, events):
        history = [e for e in events if e["status"] == "COMMITTED"]
        for branch in range(self.writers):
            entries = [e for e in history if e.get("branch", 0) == branch]
            for i, e in enumerate(entries, 1):
                if (e["id"], e["n"], e["note"]) != (1+i*(self.kind == "move"), 1+i*(self.kind == "guard"),
                                                    "available"+"x"*i*(self.kind == "note")):
                    raise RuntimeError("writer history mismatch")
                if i > 1 and e["commit_timestamp"] <= entries[i-2]["commit_timestamp"]:
                    raise RuntimeError("writer order unavailable")
        results = {j["job_id"]: {} for j in jobs}
        for branch in range(task.targets):
            for job, item, xid, stamp in db.execute(sql.SQL(
                    "SELECT job_id,item_id,xmin::text,pg_xact_commit_timestamp(xmin) FROM {}").format(
                        task.destination(branch).ident)):
                results[job][branch] = (item, xid, stamp.isoformat())
        for job in jobs:
            rows = results[job["job_id"]]
            if job["outcome"].startswith("COMMIT_"):
                raise RuntimeError("ambiguous outcome")
            job["oracle_pass"] = not rows
            if job["outcome"] == "COMMITTED":
                ((xid, stamp),) = {(v[1], v[2]) for v in rows.values()}
                actual = [rows[b][0] for b in range(task.targets)]
                job.update(actual=actual, xid=xid, commit_timestamp=stamp,
                           oracle_pass=actual == expected(history, stamp, task.targets))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--cells", nargs="+", default=["4/4/250", "8/4/750", "4/8/1500"])
    parser.add_argument("--kinds", nargs="+", choices=["none", *CHANGES], default=["none", *CHANGES])
    parser.add_argument("--trials", type=int, default=1)
    changes = parser.add_mutually_exclusive_group()
    changes.add_argument("--updates", type=int, default=4)
    changes.add_argument("--offsets-ms", type=int, nargs="+",
                         help="Explicit nonnegative increasing writer offsets for controlled comparisons")
    parser.add_argument("--plan", type=int, default=0)
    compare = parser.add_mutually_exclusive_group()
    compare.add_argument("--compare-paths", action="store_true",
                        help="Rotate OCC and three semantic execution paths instead of the 14A strategies")
    compare.add_argument("--compare-catalog", action="store_true",
                         help="Compare optimized paths with and without generic catalog plan reuse")
    compare.add_argument("--compare-templates", action="store_true",
                         help="Compare transaction-local, shared cold and shared warm plans against OCC")
    compare.add_argument("--compare-lazy", action="store_true",
                         help="Compare strict-first deferred plans with cold and warm semantic templates")
    compare.add_argument("--compare-graph", action="store_true",
                         help="Compare OCC, strict-first, graph plan reuse and batched branch recording")
    compare.add_argument("--compare-initial", action="store_true",
                         help="Compare 14E and compact graph recording against OCC")
    compare.add_argument("--compare-timing", action="store_true",
                         help="Compare compact recording against 2PL and OCC across writer schedules")
    compare.add_argument("--paper", action="store_true",
                         help="Matched graph restart, cold and prepared semantic plans with 2PL and OCC")
    compare.add_argument("--compare-recovery", action="store_true")
    parser.add_argument("--jobs", type=int, help="Number of open-loop arrivals per batch")
    parser.add_argument("--arrival-ms", type=int)
    parser.add_argument("--writers", type=int, choices=(1, 2), default=1)
    compare.add_argument("--compare-parallel", action="store_true")
    args = parser.parse_args()
    if any(v is not None and v < 1 for v in (args.jobs, args.arrival_ms)):
        parser.error("jobs and arrival interval must be positive")
    if min(args.trials, args.updates) < 1 or args.plan < 0:
        parser.error("positive trials and updates required, plan delay must be nonnegative")
    if args.offsets_ms and (min(args.offsets_ms) < 0 or args.offsets_ms != sorted(set(args.offsets_ms))):
        parser.error("offsets must be nonnegative and strictly increasing")
    with args.out.open("x") as out:
        for index in range(args.trials):
            for cell in args.cells:
                workers, targets, delay = map(int, cell.split("/"))
                if min(workers, targets, delay) < 1:
                    parser.error("expected positive workers/branches/model_ms")
                if targets < args.writers:
                    parser.error("one input branch per writer is required")
                duration = targets * delay
                for k, kind in enumerate(args.kinds):
                    offsets = tuple(round(duration*(.3+1.6*i/args.updates))
                                    for i in range(args.updates)) if kind != "none" else ()
                    if offsets and args.offsets_ms:
                        offsets = tuple(args.offsets_ms)
                    paths = CATALOG_PATHS if args.compare_catalog else PATHS if args.compare_paths else STRATEGIES
                    if args.compare_templates:
                        paths = TEMPLATE_PATHS
                    if args.compare_lazy:
                        paths = LAZY_PATHS
                    if args.compare_graph:
                        paths = GRAPH_PATHS
                    if args.compare_initial:
                        paths = INITIAL_PATHS
                    if args.compare_timing:
                        paths = TIMING_PATHS
                    if args.paper:
                        paths = PAPER_PATHS
                    if args.compare_recovery:
                        paths = RECOVERY_PATHS
                    if args.compare_parallel:
                        paths = PARALLEL_PATHS
                    shift = (index+k) % len(paths)
                    order = paths[shift:]+paths[:shift]
                    for engine in order:
                        execution = engine if engine not in STRATEGIES else "baseline"
                        stream = Stream(targets, kind if offsets else "note", offsets, execution, args.writers)
                        strategy = engine if engine in STRATEGIES else "BL-Semantic"
                        with connections(True) as (db, writer, admin):
                            batch = trial(db, writer, admin, db.info.dsn, strategy, workers, args.jobs or workers,
                                          args.arrival_ms or max(1, round(.8*duration/workers)), 2+round(3*duration/1000),
                                          delay, args.plan, bool(offsets), point_results=True, stream=stream,
                                          precondition=args.compare_templates or args.compare_lazy or args.compare_graph or args.compare_initial
                                          or args.compare_timing or args.paper or args.compare_recovery or args.compare_parallel)
                        span = max(j["end_ns"] for j in batch["rows"]) - min(j["arrival_ns"] for j in batch["rows"])
                        batch.update(cell=cell, kind=kind, writer_count=args.writers, offsets_ms=offsets, trial=index, order=order, engine=engine,
                                     goodput=batch["on_time"]*1e9/span)
                        out.write(dumps(batch)+"\n")
                        out.flush()
                        print(index, cell, kind, engine, batch["outcomes"], batch["on_time"])
                        if not all(j["oracle_pass"] for j in batch["rows"]):
                            raise RuntimeError("invalid durable output")


if __name__ == "__main__":
    main()
