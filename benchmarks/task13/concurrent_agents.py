"""Run the same open-loop arrivals against three real database strategies."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import platform
from pathlib import Path
from time import sleep
from uuid import uuid4

import psycopg
from psycopg import sql

from benchmarks.incremental_graph_materialization import connections
from benchmarks.ers_incremental_validation import settings
from branchlab.exact_json import dumps

from .oracle import configure
from .report import distribution
from .runner import run
from .branch_templates import WorkflowTemplates
from .workloads import Branches, Relation, cleanup, now

STRATEGIES = ("T-2PL", "T-OCC", "BL-Semantic")


@dataclass(frozen=True)
class SharedBranches(Branches):
    job_id: int = 0
    separate_results: bool = False
    point_results: bool = False
    nonnegative: bool = False
    execution: str = "baseline"
    templates: WorkflowTemplates | None = None
    workflow: tuple = ()

    def destination(self, branch):
        name = f"dest{branch}"
        if self.separate_results:
            name += f"_job{self.job_id}"
        return Relation(self.schema, name, True, self.job_id if self.point_results else None)

    @property
    def relations(self):
        return tuple(self.destination(int(rel.name[4:])) if rel.write else rel for rel in super().relations)

    def execute(self, engine, hook):
        branches = self.workflow or tuple((i, Relation(self.schema, f"items{i}")) for i in range(self.targets))
        if getattr(engine, "parallel_retry", False):
            predicates = [dict(column="n", op="ge", value=0)] if self.nonnegative else []
            engine.retry_independent_branches(((i, source, self.destination(i)) for i, source in branches),
                                              self.job_id, predicates)
            return
        for i, source in branches:
            dest = self.destination(i)
            if getattr(engine, "batch_branch", False):
                predicates = [dict(column="n", op="ge", value=0)] if self.nonnegative else []
                engine.independent_branch(i, source, dest, self.job_id, predicates)
                continue
            if self.nonnegative:
                before = now()
                choice = engine.read(f"q{i}", source, predicates=[dict(column="n", op="ge", value=0)])
                engine.trace.setdefault("input_windows", []).append([before, now()])
            else:
                choice = engine.read(f"q{i}", source)
            selection = engine.invoke(f"m{i}", "select first", inputs=[choice, choice])
            engine.insert(f"w{i}", dest, {"job_id": self.job_id},
                          bindings=[dict(node=selection, key="id", column="item_id")])
            engine.read(f"own{i}", dest, filter={"job_id": self.job_id})


def configure_graph_plans(db, execution):
    if execution in ("prepared", "restart", "exact", "adaptive", "parallel"):
        execution = "compact"
    if execution in ("cached", "cold", "warm", "lazy", "reuse", "batched", "compact"):
        db.execute("SET branchlab_g0.reuse_catalog_plan = on")
    if execution in ("reuse", "batched", "compact"):
        db.execute("SET branchlab_g0.reuse_history_plans = on")
        db.execute("SET branchlab_g0.reuse_graph_plans = on")
    if execution == "compact":
        db.execute("SET branchlab_g0.compact_initial_recording = on")


def setup(db, jobs, separate_results, point_results=False, stream=None):
    task = SharedBranches("c13_" + uuid4().hex, stream.targets if stream else 4, False,
                          nonnegative=bool(stream), execution=stream.execution if stream else "baseline",
                          validated=True, separate_results=separate_results,
                          point_results=point_results)
    if task.execution in ("cold", "warm", "lazy", "reuse", "batched", "compact", "prepared", "restart", "exact", "adaptive", "parallel"):
        task = replace(task, templates=WorkflowTemplates(),
                       workflow=tuple((i, Relation(task.schema, f"items{i}")) for i in range(task.targets)))
    db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(task.schema)))
    relations = dict.fromkeys(replace(rel, point_key=None) for job in range(1, jobs+1)
                              for rel in replace(task, job_id=job).relations)
    for rel in relations:
        if rel.write:
            db.execute(sql.SQL("CREATE TABLE {}(job_id int PRIMARY KEY,item_id int NOT NULL)").format(rel.ident))
        else:
            db.execute(sql.SQL("CREATE TABLE {}(id int PRIMARY KEY,n numeric,note text)").format(rel.ident))
            db.execute(sql.SQL("INSERT INTO {} VALUES(1,1.00,'available')").format(rel.ident))
    db.execute(sql.SQL("CREATE TABLE {}(logical_id uuid PRIMARY KEY,attempt int NOT NULL,writes jsonb NOT NULL)").format(
        sql.Identifier(task.schema, "receipts")))
    return task


def sleep_until(deadline):
    remaining = (deadline - now()) / 1e9
    if remaining > 0:
        sleep(remaining)


def write_at(db, task, at):
    sleep_until(at)
    start = now()
    try:
        table = sql.Identifier(task.schema, "items0")
        row = db.execute(sql.SQL("UPDATE {} SET id=2 WHERE id=1 RETURNING xmin::text").format(table)).fetchone()
        if row is None:
            raise RuntimeError("expected one writer update")
    except psycopg.Error as error:
        return dict(status="DB_ERROR", reason=str(error), sqlstate=error.sqlstate,
                    arrival_ns=at, start_ns=start, end_ns=now())
    end = now()
    committed = db.execute("SELECT pg_xact_commit_timestamp(%s::xid)", (row[0],)).fetchone()[0]
    return dict(status="COMMITTED", xid=row[0], commit_timestamp=committed.isoformat(),
                arrival_ns=at, start_ns=start, end_ns=end)


def audit(db, task, jobs, writer):
    """Check all four physical outputs against commit order from the server."""
    outputs = {}
    destinations = {(i, replace(replace(task, job_id=job["job_id"]).destination(i), point_key=None))
                    for job in jobs for i in range(task.targets)}
    for i, rel in destinations:
        for job, item, committed in db.execute(sql.SQL(
            "SELECT job_id,item_id,pg_xact_commit_timestamp(xmin) FROM {}").format(rel.ident)):
            if i in outputs.get(job, {}):
                raise RuntimeError(f"duplicate durable branch for job {job}")
            outputs.setdefault(job, {})[i] = (item, committed.isoformat())
    writer_time = writer.get("commit_timestamp") if writer else None
    if set(outputs) - {job["job_id"] for job in jobs}:
        raise RuntimeError("unexpected durable job")
    for job in jobs:
        writes = outputs.get(job["job_id"], {})
        if job["outcome"] in ("COMMIT_OUTCOME_UNKNOWN", "COMMIT_CONFIRMED_RECEIPT_UNAVAILABLE"):
            raise RuntimeError("ambiguous acknowledgement, see raw cohort")
        if job["outcome"] == "COMMITTED":
            times = {time for _, time in writes.values()}
            expected = {i: 1 for i in range(task.targets)}
            if len(times) != 1 or writer_time in times:
                raise RuntimeError(f"unverifiable commit order for job {job['job_id']}")
            if writer_time and next(iter(times)) > writer_time:
                expected[0] = 2
            actual = {i: item for i, (item, _) in writes.items()}
            job.update(actual=[actual.get(i) for i in range(task.targets)],
                       oracle_pass=actual == expected, commit_timestamp=next(iter(times)))
        else:
            job.update(oracle_pass=not writes, actual=[writes.get(i) for i in range(task.targets)])


def trial(db, writer, admin, dsn, strategy, concurrency, jobs, arrival_ms, deadline_s, model, plan, conflict,
          diagnose=False, separate_results=False, point_results=False, stream=None, precondition=False):
    if admin.execute("SHOW track_commit_timestamp").fetchone()[0] != "on":
        raise RuntimeError("start the dedicated instance with track_commit_timestamp=on")
    task = setup(db, jobs, separate_results, point_results, stream)
    try:
        configure(writer)
        warmup = None
        if precondition:
            # A distinct session and job. Only the template slot survives into the measured pool.
            with psycopg.connect(dsn, autocommit=True) as seed:
                configure_graph_plans(seed, task.execution)
                seed_task = task if task.execution == "warm" else replace(task, templates=None)
                if task.execution == "prepared":
                    # Build on a separate audited job. Its graph and output are
                    # never used by a measured transaction.
                    seed_task = replace(task, execution="warm")
                row = run(seed, None, seed_task, strategy, model_delay=model, plan_delay=plan,
                          deadline_s=deadline_s, verify=False)
                row["job_id"] = task.job_id
                stream.audit(db, task, [row], [])
                if not row["oracle_pass"] or row["outcome"] != "COMMITTED":
                    raise RuntimeError("template warmup failed")
                warmup = {k: row[k] for k in ("logical_total_ms", "model_calls", "plan_calls", "oracle_pass")}
            for i in range(task.targets):
                db.execute(sql.SQL("DELETE FROM {} WHERE job_id=%s").format(task.destination(i).ident),
                           (task.job_id,))
        # Consume setup outside the arrival window. One dedicated writer and a
        # fixed thread pool admit work at the same offsets in every strategy.
        from contextlib import ExitStack
        from queue import SimpleQueue
        with ExitStack() as stack:
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=concurrency))
            writer_pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
            clients = SimpleQueue()
            for _ in range(concurrency):
                client = stack.enter_context(psycopg.connect(dsn, autocommit=True))
                configure_graph_plans(client, task.execution)
                clients.put(client)
            epoch = now() + 200_000_000

            def execute(job_id, arrival):
                client = clients.get()
                try:
                    spec = replace(task, job_id=job_id)
                    result = run(client, None, spec, strategy, model_delay=model, plan_delay=plan,
                                 deadline_s=deadline_s, arrival_ns=arrival, verify=False, diagnose=diagnose)
                    return dict(result, job_id=job_id)
                finally:
                    clients.put(client)

            if stream:
                mutation = writer_pool.submit(stream.write, writer, task, epoch)
            else:
                mutation = writer_pool.submit(write_at, writer, task, epoch + 400_000_000) if conflict else None
            futures = []
            for index in range(jobs):
                arrival = epoch + index * arrival_ms * 1_000_000
                sleep_until(arrival)
                futures.append(pool.submit(execute, index+1, arrival))
            completed = [future.result() for future in futures]
            update = mutation.result() if mutation else None
        if stream:
            stream.audit(db, task, completed, update)
        else:
            audit(db, task, completed, update)
        relation_oids = dict(admin.execute(
            "SELECT c.oid::bigint,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=%s AND c.relkind='r'", (task.schema,)).fetchall()) if diagnose else {}
        end = max(row["end_ns"] for row in completed)
        span = (end - epoch) / 1e9
        return dict(engine=strategy, concurrency=concurrency, jobs=jobs, arrival_interval_ms=arrival_ms,
                    deadline_s=deadline_s, model_delay_ms=model, plan_delay_ms=plan, conflict=conflict, warmup=warmup,
                    outcomes=Counter(r["outcome"] for r in completed), writer=update, rows=completed,
                    committed_per_s=sum(r["outcome"] == "COMMITTED" and r["oracle_pass"] for r in completed)/span,
                    on_time=sum(r["acknowledged_by_deadline"] and r["oracle_pass"] for r in completed),
                    committed_latency_ms=distribution(r["arrival_to_ack_ms"] for r in completed
                                                      if r["outcome"] == "COMMITTED"),
                    host=platform.node(), kernel=platform.release(), settings=settings(db),
                    relation_names={str(oid): name for oid, name in relation_oids.items()},
                    separate_results=separate_results, point_results=point_results,
                    extension=admin.execute("SELECT extversion FROM pg_extension "
                                            "WHERE extname='branchlab_g0'").fetchone()[0])
    finally:
        cleanup(db, task)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", nargs="+", type=int, default=[1, 4, 8])
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--arrival-ms", type=int, default=250)
    parser.add_argument("--deadline-s", type=int, default=12)
    parser.add_argument("--model-delay", type=int, default=250)
    parser.add_argument("--plan-delay", nargs="+", type=int, default=[0])
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--scenario", choices=("both", "none", "move"), default="both")
    parser.add_argument("--diagnose", action="store_true", help="Retain observation and certification evidence")
    parser.add_argument("--separate-results", action="store_true",
                        help="Allocate result tables per job to isolate result-table interference")
    parser.add_argument("--point-results", action="store_true",
                        help="Register one complete job_id per shared result table")
    args = parser.parse_args()
    if min(*args.workers, args.jobs, args.arrival_ms, args.deadline_s, args.trials) < 1:
        parser.error("workers, jobs, interval, deadline and trials must be positive")
    if min(args.model_delay, *args.plan_delay, 0) < 0:
        parser.error("model and plan delays must be nonnegative")
    if args.point_results and args.separate_results:
        parser.error("point-results applies to shared tables")
    with args.out.open("x", encoding="utf-8") as file:
        for conflict in (False, True) if args.scenario == "both" else (args.scenario == "move",):
            for workers in args.workers:
                for plan in args.plan_delay:
                    for index in range(args.trials):
                        shift = index % len(STRATEGIES)
                        order = STRATEGIES[shift:] + STRATEGIES[:shift]
                        for strategy in order:
                            with connections(True) as (db, writer, admin):
                                result = trial(db, writer, admin, db.info.dsn, strategy, workers, args.jobs,
                                               args.arrival_ms, args.deadline_s, args.model_delay, plan, conflict,
                                               diagnose=args.diagnose, separate_results=args.separate_results,
                                               point_results=args.point_results)
                            result.update(trial=index, order=order)
                            file.write(dumps(result) + "\n")
                            file.flush()
                            print(strategy, workers, conflict, plan, index,
                                  result["outcomes"], result["on_time"], flush=True)
                            if not all(row["oracle_pass"] for row in result["rows"]):
                                raise RuntimeError("durable result failed verification")


if __name__ == "__main__":
    main()
