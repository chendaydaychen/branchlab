"""Explicit semantic_view_v1 callbacks. Handles name current objects only."""
from time import perf_counter

import psycopg

from .exact_json import dumps, loads


def protocol(config_id, *, independent=False):
    """Opt in to value-only semantics. Independent providers attest joint sufficiency."""
    if not isinstance(config_id, str) or not config_id:
        raise ValueError("a stable provider/config identifier is required")
    return dict(version="semantic_view_v1", config_id=config_id,
                scope="independent_branch_v1" if independent else "whole_transaction")


def _bytes(x):
    return len(dumps(x).encode("utf-8"))


def run_plans(call, entry, callbacks, config, mode, origin, *, initial=False, internal=None, **identity):
    protocols = {k: config[k] for k, cb in callbacks.items() if cb is not None}
    if any(not isinstance(value, dict) for value in protocols.values()):
        raise ValueError("every supplied plan callback needs an explicit provider configuration")
    for phase in ("core", "semantics"):
        for retry in (False, True):
            try:
                _phase(call, entry, callbacks, protocols, mode, origin, initial, internal, identity, phase, retry)
                break
            except psycopg.Error as error:
                if (error.sqlstate != "P1190" or retry or phase != "semantics" or initial or
                        not any(f["decision"] == "REGENERATE_GROUPS" for f in
                                entry["plan_update_stats"]["phases"][-1]["families"].values())):
                    raise
                entry["plan_update_stats"]["phases"][-1]["fallback"] = "identifier_collision"
    stats = entry["plan_update_stats"]
    active = [item for phase in stats["phases"] for item in phase["families"].values()
              if item["decision"] != "CONSERVATIVE_EMPTY"]
    if mode == "validated" and active and all(item["reason"] == "missing_record" for item in active):
        stats.update(actual_mode="full", fallback_reason="missing_record")


def _phase(call, entry, callbacks, protocols, mode, origin, initial, internal, identity, phase, retry):
    stage = "initial" if initial else "candidate"
    fields = dict(identity, phase=phase)
    if retry:
        fields["regenerate"] = True
    options = dict(mode=mode, origin=origin, protocol=protocols)
    if initial:
        options["internal_sql_ids"] = internal
    start = perf_counter()
    ticket = call("prepare_" + stage + "_plans", **fields, **options)
    record = {k: v for k, v in ticket.items() if k not in ("nonce", "families")}
    record.update(phase=phase, families={}, prepare_ms=(perf_counter()-start)*1000)
    entry["plan_update_stats"]["phases"].append(record)
    responses = {}
    for family, item in ticket["families"].items():
        context = item.pop("context", None)
        item.update(requested_mode=entry["plan_update_stats"]["requested_mode"],
                    actual_mode={"REGENERATE_FULL": "full", "CONSERVATIVE_EMPTY": "conservative"}.get(
                        item["decision"], "validated"))
        item.update(callbacks_attempted=0, callbacks_succeeded=0, callbacks_failed=0,
                    input_bytes=0, output_bytes=0, protocol=protocols.get(family))
        record["families"][family] = item
        if context is None:
            continue
        item.update(callbacks_attempted=1, input_bytes=_bytes(context))
        start = perf_counter()
        try:
            response = callbacks[family](context)
            if isinstance(response, str):
                response = loads(response)
            item.update(callbacks_succeeded=1, output_bytes=_bytes(response))
            responses[family] = response
        except Exception:
            item["callbacks_failed"] = 1
            raise
        finally:
            entry["plan_calls"].append(dict(kind=family, ms=(perf_counter()-start)*1000))
    start = perf_counter()
    result = call("install_" + stage + "_plans", **fields, nonce=ticket["nonce"], responses=responses)
    record.update(compile_install_ms=(perf_counter()-start)*1000, record_bytes=result["record_bytes"])


def capture_initial_plans(graph, *, task, plan_protocol, internal_sql_ids=(), pruning=None,
                          svn=None, reuse=None, plan_origin="model"):
    """Start after seal, before init_effective_sets. Adoption must use the same task."""
    if not graph.db.autocommit or graph.db.info.transaction_status.name != "IDLE":
        raise ValueError("initial plan capture requires idle autocommit")
    entry = dict(plan_calls=[], plan_update_stats=dict(requested_mode="full", actual_mode="full", phases=[]))
    run_plans(graph.call_exact, entry, dict(pruning=pruning, svn=svn, reuse=reuse),
              plan_protocol, "full", plan_origin, initial=True, task=task, internal=list(internal_sql_ids))
    return entry
