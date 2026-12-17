"""Client for managed transactions, with caller-visible physical boundaries."""
from time import perf_counter

from branchlab.exact_json import dumps, loads


class LogicalTransaction:
    def __init__(self, db, transaction_id):
        self.db = db
        self.id = transaction_id

    @classmethod
    def adopt(cls, graph, *, task=None, max_repairs=3, strategy="conditional"):
        config = dict(max_repairs=max_repairs, strategy=strategy)
        if task is not None:
            config["task"] = task
        return cls(graph.db, graph.call_exact("adopt_transaction", **config)["transaction_id"])

    def call(self, operation, **payload):
        result = self.db.execute(
            "SELECT branchlab_g0.call(%s,%s::jsonb)::text",
            (operation, dumps(dict(payload, transaction_id=self.id))),
        ).fetchone()[0]
        return loads(result)

    def get(self):
        return self.call("get_transaction")


def repair_until_observed_valid(transaction, model, *, pruning=None, svn=None, reuse=None,
                                plan_origin="model", after_finish=None, after_ready=None, after_activate=None,
                                refresh=False, observation_mode="full", sql_replay="full", graph_materialization="row",
                                plan_update="full", plan_protocol=None, batch_steps=False, _one_activation=False):
    """Own short transactions on an idle autocommit connection.

    Plan callbacks receive server-produced contexts and return a plan or raw JSON.
    Hooks are called after the corresponding database commit.
    """
    if plan_update not in ("full", "validated") or (plan_update == "validated" and not plan_protocol):
        raise ValueError("validated plan_update requires explicit plan_protocol")
    if observation_mode not in ("full", "incremental"):
        raise ValueError("observation_mode must be 'full' or 'incremental'")
    if sql_replay not in ("full", "frame"):
        raise ValueError("sql_replay must be 'full' or 'frame'")
    if graph_materialization not in ("row", "batch", "transfer"):
        raise ValueError("graph_materialization must be row, batch or transfer")
    if refresh:
        round_operation = "begin_transaction_refresh"
    elif observation_mode == "incremental":
        round_operation = "begin_transaction_round_incremental"
    else:
        round_operation = "begin_transaction_round"
    db = transaction.db
    if not db.autocommit or db.info.transaction_status.name != "IDLE":
        raise ValueError("the managed loop requires an idle autocommit connection")
    rounds = []
    initial = transaction.get()
    for _ in range(initial["max_repairs"] + 1):
        source = transaction.get()
        args = {"expected_generation": source["generation"]}
        entry = {"api_calls": [], "model_calls": [], "plan_calls": [], "source": source}
        entry["graph_materialization"] = dict(
            requested_mode=graph_materialization,
            actual_mode="row" if refresh else graph_materialization,
            fallback_reason="strict_refresh_legacy_full_row" if refresh and graph_materialization != "row" else None,
        )
        force_full = refresh or source["strategy"] == "eager"
        entry["plan_update_stats"] = dict(requested_mode=plan_update,
            actual_mode="full" if force_full else plan_update, phases=[],
            fallback_reason=("strict_refresh" if refresh else "eager") if force_full else None)
        rounds.append(entry)
        started = perf_counter()
        candidate = None

        def call(operation, **fields):
            start = perf_counter()
            reply = transaction.call(operation, **args, **fields)
            entry["api_calls"].append(dict(operation=operation, decision=reply.get("decision"),
                                           ms=(perf_counter() - start) * 1000))
            return reply

        def plan(callback, context, kind, array):
            if callback is None:
                return {"version": 1, array: []}
            start = perf_counter()
            try:
                proposal = callback(context)
                return loads(proposal) if isinstance(proposal, str) else proposal
            finally:
                entry["plan_calls"].append(dict(kind=kind, ms=(perf_counter() - start) * 1000))

        try:
            with db.transaction():
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                round_options = {}
                if not refresh:
                    round_options["sql_replay"] = sql_replay
                    if graph_materialization != "row":
                        round_options["graph_materialization"] = graph_materialization
                observation = call(round_operation, **round_options)
                entry["observation_mode"] = observation["report"]["validation_report"].get(
                    "observation_mode", "full_diagnostic")
                entry["observation"] = observation
                if observation["status"] == "REPAIR_STARTED":
                    candidate = {"attempt_id": observation["attempt_id"]}
                    while True:
                        step = call("advance_transaction_batch" if batch_steps else "advance_transaction_repair",
                                    **candidate)
                        if step["status"] == "READY_TO_FINISH":
                            break
                        if step["status"] == "NEED_MODEL":
                            start = perf_counter()
                            try:
                                output = model(step["event"], step["model_request"])
                            finally:
                                entry["model_calls"].append(dict(event=step["event"],
                                                               ms=(perf_counter() - start) * 1000))
                            call("record_transaction_output", **candidate, step_token=step["step_token"], output=output)
                    entry["finish"] = call("finish_transaction_repair", **candidate)
            entry["rr_through_finish_ms"] = (perf_counter() - started) * 1000
            if candidate is None:
                entry["total_ms"] = (perf_counter() - started) * 1000
                return dict(status=observation["status"], rounds=rounds, transaction=transaction.get())
            if after_finish:
                after_finish(entry["finish"])
            if plan_protocol is not None:
                from .semantic_plans import run_plans
                run_plans(call, entry, dict(pruning=pruning, svn=svn, reuse=reuse),
                          plan_protocol, entry["plan_update_stats"]["actual_mode"], plan_origin, **candidate)
            else:
                # Empty conservative plans need no exported graph context.
                inputs = (call("get_candidate_context", **candidate, phase="core")
                          if not batch_steps or pruning is not None else None)
                pruning_plan = plan(pruning, inputs, "pruning", "rules")
                call("build_candidate_core", **candidate, plan=pruning_plan,
                     origin=plan_origin if pruning else "conservative")
                inputs = (call("get_candidate_context", **candidate, phase="semantics")
                          if not batch_steps or svn is not None or reuse is not None else None)
                svn_plan = plan(svn, inputs, "svn", "rules")
                reuse_plan = plan(reuse, inputs, "reuse", "contracts")
                call("build_candidate_semantics", **candidate, svn_plan=svn_plan, reuse_plan=reuse_plan,
                     origin=plan_origin if svn or reuse else "conservative")
            if after_ready:
                after_ready(entry["finish"])
            entry["activation"] = call("activate_candidate", **candidate)
            entry["total_ms"] = (perf_counter() - started) * 1000
            if after_activate:
                after_activate(entry["activation"])
            if _one_activation:
                return dict(status="ACTIVATED", rounds=rounds, transaction=transaction.get())
        except Exception as error:
            entry["total_ms"] = (perf_counter() - started) * 1000
            return dict(status="FAILED", error=str(error), rounds=rounds, transaction=transaction.get())
    return dict(status="REPAIR_LIMIT", rounds=rounds, transaction=transaction.get())
