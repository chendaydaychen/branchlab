"""Reproduce the 16A five-strategy comparison with isolated, sequential runs."""
import argparse
import csv
import json
from pathlib import Path
import subprocess
import sys


STRATEGIES = {
    "BL-Set": "Semantic", "T-OCC": "OCC", "T-2PL-Wait": "2PL",
    "T-SSI": "SSI", "T-Cache": "OCC+Cache",
}
ORDERS = ((0, 1, 2, 3, 4), (2, 3, 4, 0, 1), (4, 1, 3, 2, 0))
RETAIL = {"BL-Set": "BL-Semantic", "T-2PL-Wait": "T-2PL"}


def collect(root, upstream):
    from .tau_native import RetailWorkflow
    from .tau_retail import connections, dumps, load_source, sample

    root.mkdir(exist_ok=True)
    modes = list(STRATEGIES)
    for trial, order in enumerate(ORDERS, 1):
        subprocess.run([sys.executable, "-m", "benchmarks.task13.shared_capacity",
                        "--upstream", upstream, "--out", root/f"r{trial}", "--modes",
                        *(modes[i] for i in order)], check=True)
    tasks, data, exchange = load_source(upstream)
    for change in ("stock", "price"):
        for key in modes if change == "stock" else reversed(modes):
            mode = RETAIL.get(key, key)
            path = root/f"retail-{change}-{mode}.json"
            if path.exists():
                continue
            with connections(True) as (db, writer, _):
                result = sample(db, writer, 0, tasks[0], data, exchange, mode, change, 3000,
                                workflow=RetailWorkflow(focused_task=0))
            tmp = path.with_suffix(".tmp")
            tmp.write_text(dumps(result)+"\n")
            tmp.replace(path)
            print(change, mode, result["outcome"], flush=True)


def metrics(workload, trial, mode, rows, writer_ms=None, *, delay=3000):
    elapsed = (max(j["end_ns"] for j in rows) - min(j["start_ns"] for j in rows))/1e9
    completed = sum(j["acknowledged_by_deadline"] for j in rows)
    if any(j["config"]["model_delay"] != delay or j["config"]["recoveries"] != 3 for j in rows):
        raise ValueError(f"inconsistent budget for {workload} {trial} {mode}")
    return dict(workload=workload, trial=trial, strategy=STRATEGIES[mode], requests=len(rows),
                on_time=completed, committed=sum(j["outcome"] == "COMMITTED" for j in rows),
                fulfilled=sum(j.get("supply", 1) > 0 and j["acknowledged_by_deadline"] for j in rows),
                batch_s=round(elapsed, 6), on_time_per_s=round(completed/elapsed, 6),
                mean_response_s=round(sum(j["arrival_to_ack_ms"] for j in rows)/len(rows)/1000, 6),
                calls=sum(j["model_calls"] for j in rows), restarts=sum(j["whole_restarts"] for j in rows),
                repairs=sum(j["local_repairs"] for j in rows),
                cache_hits=sum(len(t.get("cache_hits", [])) for j in rows for t in j["trace"]),
                writer_ms=round(writer_ms, 4) if writer_ms is not None else None)


def summarize(root):
    for trial in range(1, len(ORDERS)+1):
        for domain, caps in (("airline", [2]), ("warehouse", [2, 2])):
            for mode in STRATEGIES:
                path = root/f"r{trial}"/f"{domain}-4-partial-{mode}.json"
                b = json.loads(path.read_text())
                rows = b["rows"]
                if (b["mode"] != mode or not b["oracle_pass"] or b["domain"] != domain
                        or b["capacities"] != caps or len(rows) != 4 or b["delay"] != 3000
                        or any(j["config"]["deadline_s"] != 45 for j in rows)):
                    raise ValueError(path)
                yield metrics(domain, trial, mode, rows)
    for change in ("stock", "price"):
        for key in STRATEGIES:
            mode = RETAIL.get(key, key)
            path = root/f"retail-{change}-{mode}.json"
            job = json.loads(path.read_text())
            if (job["engine"] != mode or not job["oracle_pass"] or job["task_index"] != 0
                    or job["change"] != change or job["writer_first"] != (mode != "T-2PL")):
                raise ValueError(path)
            yield metrics("retail-"+change, 1, key, [job], job["writer_ms"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--upstream", type=Path, help="collect missing trials before summarizing")
    args = parser.parse_args()
    if args.upstream:
        collect(args.out, args.upstream)
    rows = list(summarize(args.out))
    with (args.out/"comparison.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
