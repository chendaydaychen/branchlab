"""One logical budget, four execution strategies, measured through acknowledgement."""
from time import sleep
from uuid import uuid4

import psycopg
from psycopg import sql

from branchlab.exact_json import loads
from .engines.branchlab import BranchLab
from .engines.occ import OCC, PredicateOCC
from .engines.predicate_repair import PredicateRepair
from .engines.serializable import Serializable
from .engines.two_pl import TwoPL
from .oracle import Schedule, check, configure, witness
from .workloads import Calls, ENGINES, Stop, choose, ms, now

RETRY = ("55P03", "40P01", "40001", "57014")
UNKNOWN = ("COMMIT_OUTCOME_UNKNOWN", "COMMIT_CONFIRMED_RECEIPT_UNAVAILABLE")


def metrics(s):
    traces = s["trace"]
    calls = [c for t in traces for c in t["calls"]]
    s.update(attempts=len(traces), whole_restarts=len(traces)-1,
             read_refusals=sum(t["status"] in ("READ_CONFLICT", "REFRESH_REQUIRED") for t in traces),
             db_transient=sum(t["status"] == "RETRYABLE_DB_ERROR" for t in traces),
             model_wait_ms=sum(c["ms"] for c in calls if c["requested_ms"]),
             capacity_reject=s["outcome"] == "CAPACITY",
             writer_latency_ms=sum(w["latency_ms"] for w in s["writers"]) if s["writers"] else None,
             writer_outcome=[w["status"] for w in s["writers"]])
    for kind in ("model", "plan"):
        group = [c for c in calls if c["kind"] == kind]
        s[kind+"_calls"] = len(group)
        s[kind+"_failed"] = sum(not c["ok"] for c in group)
        for metric in ("input_bytes", "output_bytes", "ms"):
            s[kind+"_"+metric] = sum(c.get(metric, 0) for c in group)
    for field in ("initial_execution_ms", "initial_plan_ms", "lock_wait_ms", "lock_hold_ms", "commit_ms",
                  "receipt_ms", "validation_ms", "validation_attempts", "final_attempts", "local_repairs"):
        values = [t[field] for t in traces if t.get(field) is not None]
        s[field] = sum(values) if values else None
    if s["engine"].startswith("T-"):
        s["actual_read_rows"] = sum(len(r["rows"]) for t in traces for r in t["reads"])
        s["actual_read_cells"] = sum(len(r["rows"])*len(t["relations"][r["relation"]]["columns"])
                                     for t in traces for r in t["reads"])
        s["logical_checks"] = sum(len(t["reads"]) for t in traces)
        s["business_scan_count"] = s["logical_checks"] + sum(
            len(t["relations"]) for t in traces if "locked_snapshot" in t)
    else:
        timings = [f["timings"] for t in traces for f in t.get("certificates", []) if f.get("timings")]
        if timings:
            s["lock_wait_ms"] = sum(t["lock_acquisition_ms"] for t in timings)
            s["validation_ms"] = sum(t["frame_ms"] + t["certification_ms"] +
                                     t["semantic_certification_ms"] for t in timings)
            s["lock_hold_ms"] = sum(float(t.get("all_locks_acquired_to_receipt_ms",
                                                t.get("all_locks_acquired_to_decision_ms", 0)))
                                    for t in timings) + (s["commit_ms"] or 0)
        s.update(actual_read_rows=None, actual_read_cells=None, logical_checks=None, business_scan_count=None)
    s.update(metadata_spi=None, memory_proxy=None)
    return s


def outcome_error(exc):
    if isinstance(exc, Stop):
        return exc.status
    if exc.sqlstate == "57014" and "statement timeout" not in str(exc):
        return "CANCELLED"
    if exc.sqlstate in RETRY:
        return "RETRYABLE_DB_ERROR"
    if exc.sqlstate == "23505":
        return "WRITE_BLOCKED"
    if any(k in str(exc).lower() for k in ("capacity", "exceeds", "too many")):
        return "CAPACITY"
    return "DB_ERROR"


def resolve_unknown(db, task, sample, trace):
    """A matching durable receipt AND each complete typed write. Never retry ambiguity."""
    if sample["engine"].startswith("BL-"):
        return False
    row = db.execute(sql.SQL("SELECT attempt,writes::text FROM {} WHERE logical_id=%s").format(
        sql.Identifier(task.schema, "receipts")), (sample["logical_id"],)).fetchone()
    if not row or row[0] != trace["attempt"] or loads(row[1]) != trace["publication"]:
        return False
    for w in trace["publication"]:
        if not db.execute(sql.SQL("SELECT EXISTS(SELECT FROM {} t WHERE to_jsonb(t)::text=%s)").format(
                sql.Identifier(task.schema, w["relation"])), (w["row"],)).fetchone()[0]:
            return False
    return True


ABLATIONS = {"C1": frozenset(("C1",)), "C1+C2": frozenset(("C1", "C2")),
             "BL-Unconditional": frozenset(("C1", "C2", "repair"))}


def run(db, writer, task, engine, scenario="N", *, seed=0, model_delay=0, plan_delay=0,
        recoveries=3, deadline_s=90, fault=None, barrier=None, audit=False, logical_id=None,
        arrival_ns=None, verify=True, diagnose=False, provider=choose, calls_class=Calls,
        locked_last_retry=False, wait_for_locks=False, live_timeouts=False, occ_class=OCC):
    if engine not in (*ENGINES, *ABLATIONS, "T-SSI", "T-Cache", "T-Predicate", "T-Repair") or not 0 <= recoveries <= 9:
        raise ValueError("invalid strategy or budget")
    if engine == "T-Predicate" and not hasattr(task, "valid_reservation"):
        raise ValueError("missing reservation contract")
    if engine == "T-SSI" and not hasattr(task, "protect_commit"):
        raise ValueError("missing serializable commit contract")
    if engine == "T-Cache" and not getattr(task, "pure_events", None):
        raise ValueError("missing pure decision allowlist")
    if locked_last_retry and (engine != "BL-Semantic" or recoveries < 2 or writer is not None or verify):
        raise ValueError("locked last retry requires a separately audited semantic stream")
    setup_start = now()
    configure(db)
    if wait_for_locks:
        if engine != "T-2PL":
            raise ValueError("extended lock wait is only supported for T-2PL")
        for setting in ("lock_timeout", "statement_timeout"):
            db.execute("SELECT set_config(%s,%s,false)", (setting, f"{deadline_s}s"))
    if writer is not None:
        configure(writer)
    if live_timeouts:
        # A real model call can exceed the simulator's 15-second idle limit.
        for connection in (db, writer):
            if connection is not None:
                for setting in ("idle_in_transaction_session_timeout", "lock_timeout", "statement_timeout"):
                    connection.execute("SELECT set_config(%s,%s,false)", (setting, f"{deadline_s}s"))
    if writer is None and (verify or scenario not in ("N", "Z")):
        raise ValueError("the standalone writer schedule and verifier require a connection")
    before = witness(writer, task) if verify else None
    sample = dict(schema_version=1, engine=engine, scenario=scenario, seed=seed, logical_id=logical_id or str(uuid4()),
                  config=dict(model_delay=model_delay, plan_delay=plan_delay, deadline_s=deadline_s,
                              recoveries=recoveries, lock_timeout_ms=deadline_s*1000 if wait_for_locks or live_timeouts else 3000,
                              statement_timeout_ms=deadline_s*1000 if wait_for_locks or live_timeouts else 15000),
                  schema=task.schema, writers=[], trace=[], schedule_wait_ms=0, setup_ms=ms(setup_start))
    schedule = Schedule(db, writer, task, scenario, engine, sample)
    if barrier:
        barrier.wait(timeout=20)
    start = now()
    arrival_ns = start if arrival_ns is None else arrival_ns
    deadline_ns = arrival_ns + deadline_s * 10**9
    sample["start_ns"] = start
    remaining = recoveries
    # Only a rejected strict attempt may supply choices to the next attempt.
    previous_choices = {}
    cache = {}
    locked = False
    while True:
        attempt = len(sample["trace"])+1
        t = dict(attempt=attempt, calls=[], reads=[], publication=[], local_repairs=0, validation_attempts=0,
                 final_attempts=0, start_ns=now())
        sample["trace"].append(t)
        calls = calls_class(t, deadline_ns, model_delay, plan_delay, fault or ("L2" if scenario == "Z" else None), provider)
        if engine == "T-Cache":
            calls.enable_retry_cache(cache, task.pure_events)
        cls = {"T-OCC": occ_class, "T-Cache": OCC, "T-2PL": TwoPL, "T-SSI": Serializable,
               "T-Predicate": PredicateOCC, "T-Repair": PredicateRepair}.get(engine, BranchLab)
        if locked:
            cls = TwoPL
            t["locked_retry"] = True
        e = cls(db, task, calls, t, logical_id=sample["logical_id"], semantic=engine == "BL-Semantic",
                components=ABLATIONS.get(engine),
                diagnose=diagnose, previous_choices=previous_choices,
                remaining=remaining-1 if locked_last_retry and not locked and remaining > 1 else remaining,
                activated=getattr(task, "notify_activation", None)
                or (lambda state: schedule.notify("activated", attempt)))
        try:
            calls.check()
            if locked and getattr(task, "defer_point_insert", False):
                e.defer_point_insert = True
            e.begin()
            task.execute(e, lambda ev: schedule.notify(ev, attempt))
            t["initial_execution_ms"] = ms(t["start_ns"])
            t["initial_callback_ms"] = sum(c["ms"] for c in t["calls"])
            status = e.finish()
        except (Stop, psycopg.Error) as exc:
            status = outcome_error(exc)
            t.update(reason=str(exc), sqlstate=getattr(exc, "sqlstate", None))
        except BaseException:
            e.cancel()
            schedule.join()
            raise
        finally:
            t.setdefault("initial_execution_ms", ms(t["start_ns"]))
        t.update(status=status, end_ns=now())
        if status in UNKNOWN:
            if writer is not None and resolve_unknown(writer, task, sample, t):
                t["ack_recovered"] = True
                status = "COMMITTED"
            break
        if audit and isinstance(e, BranchLab) and e.graph:
            t["history"] = e.graph.call_exact("snapshot")
        if status == "COMMITTED":
            break
        previous_choices = (e.recorded_choices if isinstance(e, BranchLab)
                            and status == "REFRESH_REQUIRED" and t.get("physical_status") == status else {})
        cancel = now()
        e.cancel()
        t["rollback_ms"] = ms(cancel)
        remaining -= t["local_repairs"]
        # A lock timeout can consume the retry reserved for the last
        # publication. Avoid starting another graph with no repair budget.
        point_timeout = (getattr(task, "defer_point_insert", False)
                         and status == "RETRYABLE_DB_ERROR" and t.get("sqlstate") == "55P03"
                         and 1 <= remaining <= 2)
        if locked_last_retry and not locked and (point_timeout or (status == "REPAIR_LIMIT" and remaining == 1)):
            locked = True
            remaining = 0
            continue
        if status not in ("READ_CONFLICT", "REFRESH_REQUIRED", "RETRYABLE_DB_ERROR") or remaining <= 0:
            break
        remaining -= 1
        if engine == "BL-Semantic" and not remaining:
            break
        sleep(.002)
    end = now()
    sample.update(outcome=status, reason=t.get("reason"), sqlstate=t.get("sqlstate"),
                  logical_total_ms=(end-start)/1e6, end_ns=end,
                  arrival_ns=arrival_ns, arrival_to_ack_ms=(end-arrival_ns)/1e6,
                  acknowledged_by_deadline=status == "COMMITTED" and end <= deadline_ns,
                  repair_to_commit_ms=(end-schedule.first)/1e6 if schedule.first is not None else None)
    schedule.join()
    sample["oracle_pass"] = check(writer, task, sample, before) if verify else None
    sample["verification_ms"] = ms(end)
    return metrics(sample)
