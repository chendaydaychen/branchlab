"""First-execution RPC breakdown for one fresh connection per sample."""
import argparse
from collections import Counter
from dataclasses import replace
import json
from time import perf_counter_ns
from unittest.mock import patch

from branchlab.physical_graph import PhysicalGraph
from .concurrent_agents import configure_graph_plans, connections, run, setup
from .stream import Stream


def measure(execution):
    times = Counter()

    def timed(method):
        def wrapped(self, operation, **payload):
            key = "own" if payload.get("event", "").startswith("own") else operation
            start = perf_counter_ns()
            result = method(self, operation, **payload)
            times[key] += (perf_counter_ns() - start) / 1e6
            return result
        return wrapped

    with connections(True) as (db, _, _):
        task = replace(setup(db, 1, False, True, Stream(4, "none", (), execution)), job_id=1)
        configure_graph_plans(db, execution)
        with patch.object(PhysicalGraph, "call", timed(PhysicalGraph.call)), \
                patch.object(PhysicalGraph, "call_exact", timed(PhysicalGraph.call_exact)):
            job = run(db, None, task, "BL-Semantic", verify=False)
        assert job["outcome"] == "COMMITTED", job.get("reason")
        trace = job["trace"][0]
        return dict(engine=execution, initial_ms=trace["initial_execution_ms"], rpc_ms=times)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=5)
    args = parser.parse_args()
    modes = ("lazy", "reuse", "batched")
    for trial in range(args.trials):
        for mode in modes[trial % 3:] + modes[:trial % 3]:
            print(json.dumps(measure(mode)))
