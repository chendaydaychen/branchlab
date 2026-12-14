"""Controlled native procurement ablations with deterministic model and rule providers."""
import argparse
from dataclasses import dataclass
from pathlib import Path

from branchlab.exact_json import dumps
from .concurrent_agents import configure_graph_plans, connections
from .runner import run
from .workloads import Order, setup


@dataclass(frozen=True)
class Procurement(Order):
    execution: str = "baseline"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--trials", type=int, default=10)
    parser.add_argument("--model-delay", type=int, default=250)
    args = parser.parse_args()
    cases = (
        ("pruning", "P", 20, 32, ("BL-Raw", "C1", "C1-batch")),
        ("pruning", "P", 20, 128, ("BL-Raw", "C1", "C1-batch")),
        ("at-limit", "AT_LIMIT", 20, 2, ("C1", "C1+C2")),
        ("over-limit", "OVER_LIMIT", 20, 2, ("C1", "C1+C2")),
        ("carrier-valid", "F", 20, 2, ("T-2PL", "T-OCC", "BL-Unconditional", "BL-Semantic", "batch")),
        ("carrier-invalid", "F", 35, 2, ("T-2PL", "T-OCC", "BL-Unconditional", "BL-Semantic", "batch")),
    )
    with args.out.open("x") as out:
        for i in range(args.trials):
            for case, scenario, weight, rows, modes in cases:
                shift = i % len(modes)
                for mode in modes[shift:] + modes[:shift]:
                    with connections(True) as (db, writer, _):
                        task = Procurement(setup(db, rows).schema, execution="fast" if mode == "batch" else "baseline")
                        db.execute(f"UPDATE {task.schema}.servers SET weight=%s WHERE id='B'", (weight,))
                        # The pruning cases expose all candidates to both consumers.
                        if case == "pruning":
                            db.execute(f"UPDATE {task.schema}.servers SET price=9000,memory=64 WHERE id LIKE 'Z%'")
                        configure_graph_plans(db, "cached")
                        if mode == "C1-batch":
                            db.execute("SET branchlab_g0.batch_initial_reads = on")
                        engine = {"batch": "BL-Semantic", "C1-batch": "C1"}.get(mode, mode)
                        result = run(db, writer, task, engine, scenario,
                                     model_delay=args.model_delay if mode.startswith("T-") or case.startswith("carrier") else 0,
                                     diagnose=True)
                        result.update(case=case, rows=rows, strategy=mode, trial=i)
                        out.write(dumps(result) + "\n")
                        out.flush()
                        print(i, case, rows, mode, result["outcome"], result["model_calls"], flush=True)
                        if not result["oracle_pass"] or result["outcome"] != "COMMITTED":
                            raise RuntimeError(result["reason"] or "failed audit")


if __name__ == "__main__":
    main()
