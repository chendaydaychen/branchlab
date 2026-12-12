"""Run paired Agent workload and ablation experiments in fresh PostgreSQL databases."""
import argparse
from pathlib import Path
from random import Random
import subprocess

from benchmarks.incremental_graph_materialization import connections
from benchmarks.ers_incremental_validation import settings
from branchlab.exact_json import dumps

from .runner import ABLATIONS, run
from .workloads import ENGINES, cleanup, setup, setup_branches


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--model-delay", nargs="+", type=int, default=[0, 250])
    parser.add_argument("--plan-delay", type=int, default=0)
    parser.add_argument("--scenario", nargs="+", help="Run selected named conflict scenarios")
    args = parser.parse_args()
    if args.samples < 1 or min(*args.model_delay, args.plan_delay) < 0:
        parser.error("sample count must be positive and delays nonnegative")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    cases = [("procurement", scenario) for scenario in ("N", "P", "G", "F", "LATE_F", "D", "STOCK")]
    cases.extend([("independent", "BRANCH_MOVE"), ("shared-budget", "BUDGET")])
    if args.scenario:
        if unknown := set(args.scenario) - {scenario for _, scenario in cases}:
            parser.error(f"unknown scenarios: {', '.join(sorted(unknown))}")
        cases = [case for case in cases if case[1] in args.scenario]
    labels = {"BL-Raw": "Raw", "BL-Semantic": "Semantic"}
    with args.out.open("x", encoding="utf-8") as output:
        for workload, scenario in cases:
            for delay in args.model_delay:
                for index in range(args.samples + 1):
                    seed = 13500 + index
                    order = list((*ENGINES, *ABLATIONS) if workload == "procurement" else ENGINES)
                    Random(seed).shuffle(order)
                    for engine in order:
                        with connections(True) as (db, writer, admin):
                            config = settings(db)
                            config["extension"] = admin.execute(
                                "SELECT extversion FROM pg_extension WHERE extname='branchlab_g0'").fetchone()[0]
                            if config["extension"] != "1.19" or db.info.server_version != 160006:
                                raise RuntimeError("expected PostgreSQL 16.6 and extension 1.19")
                            if workload == "procurement":
                                task = setup(db, 100, inventory=True, seed=seed)
                            else:
                                task = setup_branches(db, 4, full_range=True, validated=True,
                                                      shared_budget=workload == "shared-budget")
                            try:
                                result = run(db, writer, task, engine, scenario, seed=seed, model_delay=delay,
                                             plan_delay=args.plan_delay)
                            finally:
                                cleanup(db, task)
                        result.update(workload=workload, strategy=labels.get(engine, engine), revision=revision,
                                      scope_protocol="validated" if workload != "procurement" and engine == "BL-Semantic" else None,
                                      settings=config, index=index, warmup=index == 0,
                                      order=[labels.get(mode, mode) for mode in order])
                        output.write(dumps(result) + "\n")
                        output.flush()
                        print(workload, scenario, delay, index, result["strategy"], result["outcome"], flush=True)
                        expected = ("NO_SOLUTION" if scenario in ("STOCK", "BUDGET") and engine != "T-2PL"
                                    else "COMMITTED")
                        if result["oracle_pass"] is not True or result["outcome"] != expected:
                            raise RuntimeError(f"unexpected result for {engine}: {result['outcome']} {result['reason']}")


if __name__ == "__main__":
    main()
