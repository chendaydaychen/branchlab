"""Native graph plans and repair for two tau-bench retail exchange tasks."""
import argparse
from pathlib import Path

from branchlab.exact_json import dumps
from .tau_retail import CHANGES, PREFERRED, connections, load_source, rank, sample


class RetailWorkflow:
    read_events = ("read0", "read1", "price0", "price1")
    description = {"workflow": "retail exchange", "availability": "quantity > 0"}
    changes = dict(CHANGES, preferred=(PREFERRED, "available=1"), stock=("7747408585", "available=2"))

    def __init__(self, *, focused_task=None, batch_repair=False):
        self.focused_task = focused_task
        self.batch_repair = batch_repair

    @property
    def providers(self):
        return (("C1", "pruning", self.prune), ("C2", "svn", self.guards))

    def prune(self, execution):
        models = {n["event"]: n for n in execution["llm"]}
        reads = {n["event"]: n for n in execution["sql"]}
        rules = []
        for i, event in enumerate(("keyboard", "thermostat")):
            read = f"read{i}"
            node = reads[read]
            base = dict(source_sql_id=node["node_id"], table_id=node["record"]["logical_dependencies"][0]["table_id"])
            rules.append(dict(base, target_llm_id=models[event]["node_id"], remove_columns=["product"],
                              remove_rows=dict(mode="except", row_ids=[{"id": r["id"]} for r in node["record"]["result_ref"]])))
            chosen = models[event]["record"]["output_ref"]["id"]
            price = reads[f"price{i}"]
            rule = dict(source_sql_id=price["node_id"], table_id=price["record"]["logical_dependencies"][0]["table_id"],
                        target_llm_id=models["proposal"]["node_id"], remove_columns=["product"])
            if chosen:
                rule["remove_rows"] = dict(mode="except", row_ids=[{"id": chosen}])
            else:
                rule["remove_columns"] += ["id", "cents"]
            rules.append(rule)
        return dumps(dict(version=1, rules=rules))

    def guards(self, context):
        execution = context["execution"]
        models = {n["event"]: n for n in execution["llm"]}
        reads = {n["event"]: n for n in execution["sql"]}
        rules = []
        for event, read in zip(("keyboard", "thermostat"), self.read_events):
            node = reads[read]
            for row in node["record"]["result_ref"]:
                # Only compatible options benefit from relaxing quantity changes.
                # Others retain strict physical dependencies, including their options.
                if self.focused_task is not None and rank(event, dict(row, available=True), self.focused_task) is None:
                    continue
                binding = dict(name="qty", source_sql_id=node["node_id"],
                               table_id=node["record"]["logical_dependencies"][0]["table_id"],
                               row_id={"id": row["id"]}, column_id="available")
                rules.append(dict(rule_id="qty"+row["id"], protected_result=models[event]["node_id"],
                                  bindings=[binding], predicate=dict(op="gt" if row["available"] else "le",
                                  args=[{"ref": "qty"}, {"const": {"type": "numeric", "value": "0"}}])))
        return dumps(dict(version=1, rules=rules))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--delay", type=int, default=3000)
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--task-index", type=int, choices=(0, 1))
    parser.add_argument("--modes", nargs="+", default=["T-OCC", "T-2PL", "C1", "C1+C2", "BL-Semantic"])
    parser.add_argument("--cases", nargs="+", default=["none", "irrelevant", "stock", "price", "preferred"])
    args = parser.parse_args()
    tasks, data, exchange = load_source(args.upstream)
    workflow = RetailWorkflow()
    with args.out.open("x") as out:
        for trial in range(args.trials):
            for case in args.cases:
                for index, task in enumerate(tasks):
                    if args.task_index is not None and index != args.task_index:
                        continue
                    offset = (trial + index) % len(args.modes)
                    for mode in args.modes[offset:] + args.modes[:offset]:
                        focused = mode in ("focused", "focused-batch")
                        selected = RetailWorkflow(focused_task=index, batch_repair=mode == "focused-batch") if focused else workflow
                        with connections(True) as (db, writer, _):
                            job = sample(db, writer, index, task, data, exchange, "BL-Semantic" if focused else mode,
                                         case, args.delay, workflow=selected)
                        out.write(dumps(dict(job, trial=trial, strategy=mode))+"\n")
                        out.flush()
                        print(index, case, mode, job["model_calls"], flush=True)


if __name__ == "__main__":
    main()
