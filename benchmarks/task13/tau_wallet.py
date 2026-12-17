"""Concurrent booking actions with the payment methods in tau-bench tasks 8 and 9."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
from threading import Barrier

import psycopg

from .shared_capacity import Reservation, configure_graph_plans, connections, create_ledger, run
from .tau_airline import REVISION, source


MODES = ("T-2PL", "T-OCC", "T-SSI", "T-Repair", "BL-Set")


def extract(tasks, data, mixed):
    actions = [a["arguments"] for i in ((8, 9) if mixed else (9,))
               for a in tasks[i]["actions"] if a["name"] == "book_reservation"]
    if len(actions) != 3 + mixed or len({a["user_id"] for a in actions}) != 1:
        raise ValueError("unexpected upstream actions")
    methods = data["users"][actions[0]["user_id"]]["payment_methods"]
    keys, orders = {}, []
    for action in actions:
        demand = {}
        total = 0
        for payment in action["payment_methods"]:
            key = payment["payment_id"]
            method = methods[key]
            total += payment["amount"] * 100
            if method["source"] == "credit_card":
                continue
            if method["source"] not in ("certificate", "gift_card") or method["amount"] != payment["amount"]:
                raise ValueError("requires full redemption")
            demand[keys.setdefault(key, len(keys)+1)] = payment["amount"] * 100
        if not demand or len(keys) >= 10:
            raise ValueError("unsupported wallet")
        orders.append((total, demand))
    return actions, orders


def audit(db, schema, jobs, orders, actions, data, book):
    rows = db.execute(f"""SELECT a.id,p.id,a.supply,p.cents,a.xmin::text,p.xmin::text,
                           pg_xact_commit_timestamp(a.xmin)
                           FROM {schema}.allocations a FULL JOIN {schema}.payments p USING(id)
                           ORDER BY 7""").fetchall()
    if sorted(r[0] for r in rows) != list(range(len(jobs))):
        raise ValueError("missing decisions")
    state = deepcopy(data)
    claims, previous, accepted = [], None, []
    for i, debit, supply, cents, xid, payment_xid, stamp in rows:
        reply = book(state, **deepcopy(actions[i]))
        ok = not reply.startswith("Error:")
        if not ok and not reply.startswith(("Error: payment method", "Error: not enough balance")):
            raise ValueError("unexpected rejection")
        total, demand = orders[i]
        if ok:
            if json.loads(reply)["payment_history"] != actions[i]["payment_methods"]:
                raise ValueError("upstream payment mismatch")
            accepted.append(i)
        if (stamp is None or stamp == previous or debit != i or xid != payment_xid or supply != int(ok)
                or cents != total * ok or jobs[i]["outcome"] != "COMMITTED"
                or jobs[i]["confirmation"]["supply"] != supply or jobs[i]["confirmation"]["cents"] != cents):
            raise ValueError("booking order or payment mismatch")
        previous = stamp
        claims.extend((i, k, supply, qty * ok, xid) for k, qty in demand.items())
    actual = db.execute(f"SELECT job,resource,supply,units,xmin::text FROM {schema}.claims").fetchall()
    if sorted(actual) != sorted(claims) or len(accepted) != 3:
        raise ValueError("incorrect redemption")
    return [r[0] for r in rows], accepted


def race(db, mode, delay, actions, orders, data, book, *, live=None, start_gate=None):
    schema = create_ledger(db)
    barrier = start_gate or Barrier(len(actions), timeout=30)

    def agent(i):
        spec = Reservation(schema, i, [1], *orders[i])
        if mode in ("BL-Set", "BL-Batch", "BL-Chain", "BL-Auto"):
            spec.enable_set_validation()
            if mode == "BL-Auto":
                spec.compact_open = spec.auto_repair = True
            if mode == "BL-Batch":
                spec.compact_open = spec.batch_repair = True
            elif mode == "BL-Chain":
                # The only decision chain is choose -> approve. A changed
                # supply invalidates both outputs, so no inference can survive.
                spec.compact_open = spec.single_decision = True
        with psycopg.connect(db.info.dsn, autocommit=True) as client:
            configure_graph_plans(client, "compact")
            j = run(client, None, spec, "BL-Semantic" if spec.append_only else mode,
                    provider=live(spec) if live else spec.provider, model_delay=delay, wait_for_locks=mode == "T-2PL",
                    deadline_s=800 if live else 60, live_timeouts=bool(live), barrier=barrier, verify=False)
        if j["outcome"] != "COMMITTED":
            raise ValueError((mode, i, j["outcome"], j["reason"]))
        metrics = {k: j.get(k) for k in ("initial_execution_ms", "initial_plan_ms",
                   "model_wait_ms", "validation_ms", "commit_ms", "lock_wait_ms", "lock_hold_ms")}
        metrics["phases"] = [dict(finish_ms=t.get("finish_ms"),
                                 initial_callback_ms=t.get("initial_callback_ms"),
                                 repair_api=[r["api"] for r in t.get("rounds", [])])
                             for t in j["trace"]]
        metrics = json.loads(json.dumps(metrics, default=float))
        if mode == "BL-Auto":
            metrics["routing"] = [t["routing"] for t in j["trace"] if "routing" in t]
        if live:
            metrics.update(lock_wait_ms=float(j["lock_wait_ms"] or 0),
                           calls=[(c["event"], round(c["ms"], 2), c["ok"])
                                  for t in j["trace"] for c in t["calls"] if c["kind"] == "model"])
        return dict({k: j[k] for k in ("outcome", "model_calls", "whole_restarts", "local_repairs",
                                       "start_ns", "end_ns", "logical_total_ms")},
                    confirmation=spec.confirmations[-1], **metrics)

    with ThreadPoolExecutor(len(actions)) as pool:
        jobs = list(pool.map(agent, range(len(actions))))
    order, accepted = audit(db, schema, jobs, orders, actions, data, book)
    span = (max(j["end_ns"] for j in jobs)-min(j["start_ns"] for j in jobs))/1e9
    return dict(mode=mode, delay=delay, revision=REVISION, jobs=jobs, order=order,
                accepted=accepted, oracle_pass=True, span_s=span)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--upstream", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--case", choices=["split", "mixed"], required=True)
    p.add_argument("--trial", type=int, choices=range(3), required=True)
    p.add_argument("--delay", type=int, default=3000)
    args = p.parse_args()
    tasks, data, book = source(args.upstream)
    actions, orders = extract(tasks, data, args.case == "mixed")
    offset = (args.trial*2 + (args.case == "mixed")) % len(MODES)
    with args.out.open("x") as out:
        for mode in MODES[offset:] + MODES[:offset]:
            with connections(True) as (db, _, _):
                result = race(db, mode, args.delay, actions, orders, data, book)
            result.update(case=args.case, trial=args.trial)
            print(json.dumps(result), file=out, flush=True)
            print(args.case, args.trial, mode, result["span_s"], result["accepted"], flush=True)


if __name__ == "__main__":
    main()
