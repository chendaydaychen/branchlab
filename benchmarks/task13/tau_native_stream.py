"""Scheduled retail arrivals, a shared catalog, and commit-order exchange audits."""
import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from random import Random
from time import sleep
from uuid import uuid4

import psycopg

from .tau_native import RetailWorkflow
from .tau_retail import (Exchange, PRODUCTS, PREFERRED, Relation, configure_graph_plans,
                         connections, dumps, load_source, run, setup_catalog)
from .workloads import Calls, now


class RetailSelectionCalls(Calls):
    """Reuse a pure catalog selection within one deterministic exchange attempt."""

    def __init__(self, *args):
        super().__init__(*args)
        self.selections = {}

    def model(self, event, context):
        if event not in ("keyboard", "thermostat") or self.fault == event:
            return super().model(event, context)
        self.check()
        key = event, json.dumps([i["value"] for i in context["inputs"]], sort_keys=True)
        if key in self.selections:
            self.trace.setdefault("reused_selections", []).append(event)
            return dict(self.selections[key])
        selected = super().model(event, context)
        self.selections[key] = dict(selected)
        return selected


def wait(at):
    sleep(max(0, (at-now())/1e9))


class StreamExchange(Exchange):
    def protect_commit(self, db, values):
        super().protect_commit(db, values)
        # A restock can invalidate even a choice that omitted the keyboard.
        db.execute(f"SELECT id FROM {self.schema}.variants WHERE id=%s FOR SHARE", (PREFERRED,)).fetchone()


UPDATES = {
    "price": ("prices", "cents=cents+100", "7747408585"),
    "preferred": ("variants", "available=1-available", PREFERRED),
    "stock": ("variants", "available=available+1", "7747408585"),
    "irrelevant": ("prices", "cents=cents+100", "9690244451"),
}


def batch(db, writer, tasks, data, exchange, mode, interval, jobs, delay, deadline, *,
          writer_interval=None, warmup=0, measured_seconds=None, jitter_seed=None, schedule=None, workers=4):
    if not interval and schedule is None:
        raise ValueError("simultaneous arrivals require an explicit update schedule")
    schema = "tau_" + uuid4().hex
    workflow = RetailWorkflow()
    setup_catalog(db, schema, data, workflow, point_orders=True)
    if mode == "T-SSI":
        writer.execute("SET default_transaction_isolation='serializable'")
    epoch = now()+300_000_000

    def agent(i):
        arrival = epoch + i*interval*1_000_000
        action = tasks[i%2]["actions"][-1]["arguments"]
        order = dict(data["orders"][action["order_id"]], order_id=f"exchange-{i}")
        spec = StreamExchange(schema, i%2, order, action["payment_method_id"])
        spec.execution = "post_activation"
        locked_retry = mode in ("locked-retry", "point-retry")
        spec.defer_point_insert = mode == "point-retry"
        focused = locked_retry or mode in ("focused", "focused-history", "history-batch")
        spec.semantic_workflow = RetailWorkflow(focused_task=i%2) if focused else workflow
        spec.relations = (spec.relations[0], Relation(schema, "prices"), Relation(schema, "exchange", True, i))
        budget = 3
        selections = {}

        def history_calls(*args):
            calls = RetailSelectionCalls(*args)
            calls.selections = selections
            return calls

        calls_factory = RetailSelectionCalls if mode == "focused-history" else Calls
        with psycopg.connect(db.info.dsn, autocommit=True) as client:
            configure_graph_plans(client, "compact")
            if locked_retry or mode == "history-batch":
                client.execute("SET branchlab_g0.batch_initial_reads = on")
                calls_factory = history_calls
            job = run(client, None, spec, "BL-Semantic" if focused else mode, provider=spec.provider, model_delay=delay,
                      calls_class=calls_factory,
                      deadline_s=deadline, arrival_ns=arrival, verify=False, recoveries=budget,
                      locked_last_retry=locked_retry)
        return dict(job, job=i, confirmations=spec.confirmations)

    def updates():
        history = []
        period = writer_interval or interval
        rng = Random(jitter_seed)
        writes = schedule
        if writes is None:
            writes = []
            for i, offset in enumerate(range(period//2, jobs*interval, period)):
                if jitter_seed is not None:
                    offset += rng.randint(-(period//2-1), period//2-1)
                writes.append((offset, "price" if i%2 == 0 else "preferred"))
        for offset, change in writes:
            arrival = epoch + offset*1_000_000
            wait(arrival)
            table, field, key = UPDATES[change]
            xid, = writer.execute(f"UPDATE {schema}.{table} SET {field} WHERE id=%s RETURNING xmin", (key,)).fetchone()
            ack = now()
            timestamp, = writer.execute("SELECT pg_xact_commit_timestamp(%s::xid)", (xid,)).fetchone()
            history.append(dict(table=table, change=change, timestamp=timestamp.isoformat(),
                                offset_ms=offset, latency_ms=(ack-arrival)/1e6))
        return history

    with ThreadPoolExecutor(max_workers=1) as writers, ThreadPoolExecutor(max_workers=workers) as agents:
        update = writers.submit(updates)
        futures = []
        for i in range(jobs):
            wait(epoch+i*interval*1_000_000)
            futures.append(agents.submit(agent, i))
        rows = [f.result() for f in futures]
        history = update.result()
    stored = {i: (q, at.isoformat()) for i, q, at in db.execute(
        f"SELECT job,to_jsonb(e)-'job',pg_xact_commit_timestamp(xmin) FROM {schema}.exchange e")}
    if set(stored)-set(range(jobs)):
        raise ValueError("unexpected durable order")
    for i, row in enumerate(rows):
        if row["outcome"] != "COMMITTED":
            if i in stored or row["outcome"].startswith("COMMIT_"):
                raise ValueError("unconfirmed durable order")
            row["oracle_pass"] = True
            continue
        quote, at = stored[i]
        if any(w["timestamp"] == at for w in history):
            raise ValueError("ambiguous timestamp")
        prior = [w for w in history if w["timestamp"] < at]
        price_changes = sum(w["change"] == "price" for w in prior)
        available = sum(w["change"] == "preferred" for w in prior)%2 == 1
        action = deepcopy(tasks[i%2]["actions"][-1]["arguments"])
        order = dict(data["orders"][action["order_id"]], order_id=f"exchange-{i}")
        action["order_id"] = order["order_id"]
        products = {p: deepcopy(data["products"][p]) for p in PRODUCTS}
        products[PRODUCTS[1]]["variants"]["7747408585"]["price"] += price_changes
        products[PRODUCTS[0]]["variants"]["9690244451"]["price"] += sum(
            w["change"] == "irrelevant" for w in prior)
        products[PRODUCTS[0]]["variants"][PREFERRED]["available"] = available
        if available:
            action.update(item_ids=["1151293680", "4983901480"], new_item_ids=[PREFERRED, "7747408585"])
        expected = json.loads(exchange(dict(products=products, orders={order["order_id"]: order},
                                            users=data["users"]), **action))
        if (quote != row["confirmations"][-1] or quote["order_id"] != action["order_id"]
                or quote["items"].split(",") != action["item_ids"] or quote["replacements"].split(",") != action["new_item_ids"]
                or quote["payment"] != expected["exchange_payment_method_id"]
                or quote["difference"]/100 != expected["exchange_price_difference"]):
            raise ValueError(f"invalid durable exchange {i}")
        row.update(oracle_pass=True, commit_timestamp=at)
    return dict(mode=mode, interval=interval, delay=delay, deadline=deadline, rows=rows, writers=history,
                epoch_ns=epoch, writer_interval=writer_interval or interval, warmup=warmup, measured_seconds=measured_seconds,
                span_s=(max(j["end_ns"] for j in rows)-epoch)/1e9)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--upstream", type=Path, required=True)
    p.add_argument("--jobs", type=int, default=12)
    p.add_argument("--interval", nargs="+", type=int, default=[4000, 1500])
    p.add_argument("--delay", type=int, default=3000)
    p.add_argument("--deadline", type=int, default=45)
    p.add_argument("--steady", action="store_true", help="60 s warmup, 300 s measurement, one write every 5 s")
    p.add_argument("--writer-jitter", action="store_true", help="Randomize the write offset within each period using the paired trial seed")
    p.add_argument("--writer-interval", type=int, help="Writer period in milliseconds for a short batch")
    p.add_argument("--trial", type=int, default=0, help="Rotate strategy order across paired batches")
    p.add_argument("--modes", nargs="+", default=["T-2PL", "T-OCC", "BL-Semantic"])
    args = p.parse_args()
    tasks, data, exchange = load_source(args.upstream)
    with args.out.open("x") as out:
        for interval in args.interval:
            shift = args.trial % len(args.modes)
            for mode in args.modes[shift:] + args.modes[:shift]:
                with connections(True) as (db, writer, _):
                    jobs = 360_000//interval if args.steady else args.jobs
                    result = batch(db, writer, tasks, data, exchange, mode, interval, jobs, args.delay, args.deadline,
                                   writer_interval=5000 if args.steady else args.writer_interval, warmup=60 if args.steady else 0,
                                   measured_seconds=300 if args.steady else None,
                                   jitter_seed=args.trial if args.writer_jitter else None)
                result["trial"] = args.trial
                result["writer_jitter"] = args.writer_jitter
                out.write(dumps(result)+"\n")
                out.flush()
                print(interval, mode, [j["outcome"] for j in result["rows"]], flush=True)


if __name__ == "__main__":
    main()
