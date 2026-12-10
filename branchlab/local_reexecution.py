"""Drive the native repair state machine inside the caller-owned RR transaction."""
from time import perf_counter


def repair_once(graph, model_for_event, *, eager=False):
    """Run callbacks on current complete inputs. On failure roll back the RR.

    The callback receives (event, context) and returns a Python JSON value, with
    Decimal for exact fractional numbers. Use exact_json.loads for raw responses.
    """
    start = perf_counter()
    begin = graph.call_exact("begin_eager_repair" if eager else "begin_repair")
    begin_ms = (perf_counter() - start) * 1000
    attempt = {"attempt_id": begin["attempt_id"]}
    calls = []
    api_calls = []

    def call(operation, **fields):
        started = perf_counter()
        result = graph.call_exact(operation, **attempt, **fields)
        api_calls.append({"operation": operation, "status": result["status"],
                          "decision": result.get("decision"), "ms": (perf_counter() - started) * 1000})
        return result

    try:
        while True:
            step = call("advance_repair")
            if step["status"] == "READY_TO_FINISH":
                break
            if step["status"] == "NEED_MODEL":
                model_start = perf_counter()
                output = model_for_event(step["event"], step["model_request"])
                calls.append({"event": step["event"], "ms": (perf_counter() - model_start) * 1000})
                call("record_repair_output", step_token=step["step_token"], output=output)
        result = call("finish_repair")
    except Exception:
        if graph.db.info.transaction_status.name == "INTRANS":
            graph.call_exact("discard_repair", **attempt)
        raise
    result.update(validation=begin["report"], model_calls=calls, api_calls=api_calls, begin_ms=begin_ms,
                  total_ms=(perf_counter() - start) * 1000)
    return result
