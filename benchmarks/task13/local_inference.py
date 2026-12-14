"""Run the procurement dependency chain with a local llama.cpp completion server."""
import argparse
from dataclasses import dataclass
import json
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from branchlab.exact_json import dumps
from .concurrent_agents import configure_graph_plans, connections
from .runner import run
from .workloads import Order, Stop, setup


@dataclass(frozen=True)
class Procurement(Order):
    execution: str = "compact"

    @staticmethod
    def can_reuse(event, view, output):
        """Hard feasibility only. Read the new selection, including after L1 changed."""
        values = [i["value"] for i in view["inputs"]]
        if event == "L1":
            return any(row["id"] == output["server"] and row["price"] <= 10000 and row["memory"] >= 64
                       for row in values[0])
        if event == "L2":
            servers, selection, carriers = values
            return any(server["id"] == selection["server"] and carrier["id"] == output["logistics"]
                       and server["weight"] <= carrier["max_weight"]
                       for server in servers for carrier in carriers)
        return False


class LocalChoices:
    """Constrain IDs to feasible options. Database certification still checks drift."""

    def __init__(self, port):
        self.url = f"http://127.0.0.1:{port}/completion"
        self.http = build_opener(ProxyHandler({}))
        self.records = []

    def __call__(self, event, context):
        values = [i["value"] for i in context["inputs"]]
        if event == "L1":
            options = values[0]
            field = "server"
            instruction = "Prefer more memory. Pick one server ID."
        elif event == "L2":
            servers, choice, carriers = values
            weight = next(s["weight"] for s in servers if s["id"] == choice["server"])
            options = [c for c in carriers if c["max_weight"] >= weight]
            field = "logistics"
            instruction = "Prefer the smallest sufficient capacity. Pick one carrier ID."
        else:
            raise ValueError(event)
        if not options:
            raise Stop("NO_SOLUTION")
        ids = [row["id"] for row in options]
        prompt = ("<|im_start|>user\n" + instruction + " Return only the ID. Options: "
                  + dumps(options) + "<|im_end|>\n<|im_start|>assistant\n")
        body = dict(prompt=prompt, temperature=0, n_predict=1, seed=1407, cache_prompt=False,
                    grammar="root ::= " + " | ".join(json.dumps(i) for i in ids))
        request = Request(self.url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with self.http.open(request, timeout=10) as response:
            data = json.load(response)
        output = data["content"].strip()
        self.records.append(dict(event=event, options=ids, output=output, timings=data.get("timings")))
        if output not in ids:
            raise Stop("MODEL_FAILED")
        return {field: output}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--port", type=int, default=57415)
    parser.add_argument("--trials", type=int, default=5)
    parser.add_argument("--scenarios", nargs="+", choices=("N", "G", "F", "D", "F_B", "CAP_Y"),
                        default=("N", "G", "F", "D", "F_B", "CAP_Y"))
    parser.add_argument("--recovery", action="store_true")
    args = parser.parse_args()
    modes = ("T-2PL", "T-OCC", "BL-Semantic")
    if args.recovery:
        modes = ("T-OCC", "BL-Semantic", "contract")
    with args.out.open("x") as out:
        for trial in range(args.trials):
            for index, scenario in enumerate(args.scenarios):
                start = (index + trial) % len(modes)
                for mode in modes[start:] + modes[:start]:
                    provider = LocalChoices(args.port)
                    with connections(True) as (db, writer, _):
                        task = Procurement(setup(db, 2).schema, execution="contract" if mode == "contract" else "compact")
                        engine = "BL-Semantic" if mode == "contract" else mode
                        if engine == "BL-Semantic":
                            configure_graph_plans(db, "compact")
                        sample = run(db, writer, task, engine, scenario, provider=provider)
                        sample.update(inference=provider.records, trial=trial, strategy=mode)
                        out.write(dumps(sample) + "\n")
                        out.flush()
                        print(trial, scenario, mode, sample["outcome"], sample["model_calls"],
                              round(sample["logical_total_ms"]), sample["actual_business_rows"])
                        if not sample["oracle_pass"] or sample["outcome"] != "COMMITTED":
                            raise RuntimeError(sample["reason"] or "failed audit")


if __name__ == "__main__":
    main()
