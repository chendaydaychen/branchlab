"""Controlled native procurement ablations with deterministic model and rule providers."""
import argparse
from dataclasses import dataclass
from pathlib import Path

from branchlab.exact_json import dumps
from examples.graph_generations import candidate_contract
from examples.pruning_rules import example_model as prune
from examples.semantic_nodes import example_model as guards
from .concurrent_agents import configure_graph_plans, connections
from .runner import run
from .workloads import Order, TASK, setup


@dataclass(frozen=True)
class Procurement(Order):
    execution: str = "baseline"
    semantic_workflow: object = None


def procurement_contract(context):
    plan = candidate_contract(context)
    execution = context["execution"]
    query = next(n for n in execution["sql"] if n["event"] == "Q1")
    target = next(n["node_id"] for n in execution["llm"] if n["event"] == "L1")
    edges = [e["id"] for e in context["input_edges"] if e["dst"] == target and e["type"] == "DATA_FLOW"]
    bindings = []
    tests = []
    for column, op, limit in (("price", "le", "10000"), ("memory", "ge", "64")):
        bindings.append(dict(name=column, source_sql_id=query["node_id"],
                             table_id=query["record"]["logical_dependencies"][0]["table_id"],
                             column_id=column, row_key={"id": dict(kind="protected_output", key="server")}))
        tests.append(dict(op=op, args=[{"ref": column}, {"const": dict(type="numeric", value=limit)}]))
    plan["contracts"].append(dict(contract_id="server", protected_result_id=target, output_field="server",
                                  covered_input_edge_ids=edges, bindings=bindings, predicate=dict(op="and", args=tests)))
    return plan


class ProcurementWorkflow:
    description = TASK
    read_events = ("Q1", "Q2")
    providers = (("C1", "pruning", prune), ("C2", "svn", guards), ("C3", "reuse", procurement_contract))


UNIFIED_MODES = ("BL-Raw", "C1", "C1+C2", "BL-Unconditional", "BL-Semantic")
UNIFIED_CASES = (
    ("unchanged", "N", 20),
    ("irrelevant", "P", 20),
    ("budget", "G", 20),
    ("overweight", "D", 20),
    ("carrier-valid", "F", 20),
    ("carrier-invalid", "F", 35),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--trials", type=int, default=10)
    parser.add_argument("--model-delay", type=int, default=250)
    parser.add_argument("--unified", action="store_true", help="matched 32-candidate procurement matrix")
    parser.add_argument("--case", choices=[c[0] for c in UNIFIED_CASES])
    args = parser.parse_args()
    cases = (
        ("pruning", "P", 20, 32, ("BL-Raw", "C1", "C1-batch")),
        ("pruning", "P", 20, 128, ("BL-Raw", "C1", "C1-batch")),
        ("at-limit", "AT_LIMIT", 20, 2, ("C1", "C1+C2")),
        ("over-limit", "OVER_LIMIT", 20, 2, ("C1", "C1+C2")),
        ("carrier-valid", "F", 20, 2, ("T-2PL", "T-OCC", "BL-Unconditional", "BL-Semantic", "batch")),
        ("carrier-invalid", "F", 35, 2, ("T-2PL", "T-OCC", "BL-Unconditional", "BL-Semantic", "batch")),
    )
    if args.unified:
        cases = [(case, scenario, weight, 32, UNIFIED_MODES)
                 for case, scenario, weight in UNIFIED_CASES]
    with args.out.open("x") as out:
        for i in range(args.trials):
            for case, scenario, weight, rows, modes in cases:
                if args.case and case != args.case:
                    continue
                shift = i % len(modes)
                for mode in modes[shift:] + modes[:shift]:
                    with connections(True) as (db, writer, _):
                        task = Procurement(setup(db, rows).schema, execution="fast" if mode == "batch" else "baseline",
                                           semantic_workflow=ProcurementWorkflow() if args.unified else None)
                        db.execute(f"UPDATE {task.schema}.servers SET weight=%s WHERE id='B'", (weight,))
                        # The pruning cases expose all candidates to both consumers.
                        if args.unified or case == "pruning":
                            db.execute(f"UPDATE {task.schema}.servers SET price=9000,memory=64 WHERE id LIKE 'Z%'")
                        configure_graph_plans(db, "cached")
                        if mode == "C1-batch":
                            db.execute("SET branchlab_g0.batch_initial_reads = on")
                        engine = {"batch": "BL-Semantic", "C1-batch": "C1"}.get(mode, mode)
                        result = run(db, writer, task, engine, scenario,
                                     model_delay=args.model_delay if args.unified or mode.startswith("T-") or case.startswith("carrier") else 0,
                                     diagnose=True)
                        result.update(case=case, rows=rows, strategy=mode, trial=i)
                        out.write(dumps(result) + "\n")
                        out.flush()
                        print(i, case, rows, mode, result["outcome"], result["model_calls"], flush=True)
                        if not result["oracle_pass"] or result["outcome"] != "COMMITTED":
                            raise RuntimeError(result["reason"] or "failed audit")


if __name__ == "__main__":
    main()
