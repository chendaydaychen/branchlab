"""Paired procurement latency sweep with full native final certification."""
import argparse
from pathlib import Path

from branchlab.exact_json import dumps
from .mechanism_benchmark import Procurement, configure_graph_plans, connections, run, setup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=6)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--carrier-ablation", action="store_true", help="Paired 3-second conditional propagation experiment")
    parser.add_argument("--depth-and-race", action="store_true",
                        help="Add an inventory decision, or inject a second update after activation")
    args = parser.parse_args()
    with args.out.open("x") as out:
        for trial in range(args.trials):
            sweep = (0, 250, 500, 750, 1000)
            cases = [(weight, "F", False, sweep) for weight in (20, 35)] + [(20, "N", False, (250,))]
            if args.depth_and_race:
                cases = [(weight, "F", inventory, (750,)) for inventory in (False, True) for weight in (20, 35)]
                cases.append((20, "M", False, (0,)))
            if args.carrier_ablation:
                cases = [(weight, "F", False, (3000,)) for weight in (20, 35)]
            for weight, scenario, inventory, delays in cases:
                strategies = ("baseline", "direct", "T-OCC")
                if args.depth_and_race and scenario == "F":
                    strategies += ("unconditional",)
                if args.carrier_ablation:
                    strategies = ("direct", "unconditional", "T-OCC", "T-2PL")
                for delay in delays:
                    shift = trial % len(strategies)
                    for mode in strategies[shift:] + strategies[:shift]:
                        with connections(True) as (db, writer, _):
                            execution = "post_activation" if mode in ("direct", "unconditional") else "baseline"
                            task = Procurement(setup(db, 2, inventory=inventory).schema,
                                               inventory=inventory, execution=execution)
                            db.execute(f"UPDATE {task.schema}.servers SET weight=%s WHERE id='B'", (weight,))
                            configure_graph_plans(db, "cached")
                            engine = mode if mode.startswith("T-") else "BL-Semantic"
                            if mode == "unconditional":
                                engine = "BL-Unconditional"
                            job = run(db, writer, task, engine, scenario, model_delay=delay, diagnose=True)
                            job.update(trial=trial, strategy=mode, weight=weight, inventory=inventory)
                            out.write(dumps(job) + "\n")
                            out.flush()
                            if job["outcome"] != "COMMITTED" or not job["oracle_pass"]:
                                raise RuntimeError(job["reason"] or "failed audit")
                            if scenario == "M" and (len(job["writers"]) != 2 or
                                                   job["actual_business_rows"] != [(1001, "B", "Y")]):
                                raise RuntimeError("missed update at activation")


if __name__ == "__main__":
    main()
