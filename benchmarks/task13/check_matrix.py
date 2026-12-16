"""Verify the three 17D trials and emit a small CSV with one row per cell."""
import argparse
import csv
import json
import math
from itertools import product
from pathlib import Path
from statistics import median
import sys


def require(ok, context):
    if not ok:
        raise ValueError(context)


def lines(path):
    with path.open() as f:
        for line in f:
            yield json.loads(line)


def summarize(root):
    data = {}
    strategies = ("T-2PL", "T-OCC", "T-SSI", "T-Repair")
    tasks = {"music": "07b42fd_1", "music2": "07b42fd_2", "phone": "771d8fc_1", "phone2": "771d8fc_2"}

    def add(task, change, mode, trial, ms, calls, restarts, repairs, **extras):
        key = (task, change, mode, trial)
        require(key not in data and math.isfinite(ms) and ms > 0 and calls > 0, key)
        data[key] = dict(ms=ms, calls=calls, restarts=restarts, repairs=repairs, **extras)

    for trial in range(3):
        folder = root / f"run{trial+1}"
        for s in json.loads((folder / "summary.json").read_text()):
            task, mode = s["domain"], s["mode"]
            path = folder / f"{task}-4-partial-{mode}.json"
            b = json.loads(path.read_text())
            rows = b["rows"]
            require(b["domain"] == task and b["mode"] == mode and b["oracle_pass"] and b["delay"] == 3000
                    and len(rows) == 4 and all(r["outcome"] == "COMMITTED" for r in rows), path)
            require((s["primary"], s["alternative"], s["rejected"]) ==
                    ((2, 0, 2) if task == "airline" else (2, 2, 0)), path)
            span = (max(r["end_ns"] for r in rows)-min(r["start_ns"] for r in rows))/1e6
            require(math.isclose(span, s["span_s"]*1000), path)
            add(task, "partial", mode, trial, span, sum(r["model_calls"] for r in rows),
                sum(r["whole_restarts"] for r in rows), sum(r["local_repairs"] for r in rows))

    files = [root / f"retail-{i}-{c}.jsonl" for i, c in product(range(2), ("stock", "price"))]
    for path in [*files, root / "batch.jsonl"]:
        for r in lines(path):
            i, change = r["task_index"], r["change"]
            mode = r["strategy"]
            expected_file = "batch.jsonl" if mode == "focused-batch" else f"retail-{i}-{change}.jsonl"
            require(r["oracle_pass"] and path.name == expected_file and
                    r["writer_first"] == (mode != "T-2PL") and r["config"]["model_delay"] == 3000
                    and r["outcome"] == "COMMITTED", (i, change, mode))
            add(f"retail{i}", change, mode, r["trial"], r["logical_total_ms"], r["model_calls"],
                r["whole_restarts"], r["local_repairs"], writer_ms=r["writer_ms"],
                other_ms=r["logical_total_ms"]-r["model_ms"], plan_ms=r["initial_plan_ms"],
                validation_ms=r["validation_ms"])

    for name, task in tasks.items():
        evaluated = 0
        for r in lines(root / f"{name}.jsonl"):
            mode, change = r["mode"], r["change"]
            require(r["task"] == task and r["delay"] == 3000 and r["sql_pass"]
                    and r["ms"] >= 3000*r["calls"] and r["fast"] == (mode == "BL-Semantic")
                    and r["current"] == (change == "stable" or mode not in ("T-SSI", "T-2PL")), task)
            if change == "stable":
                require(r["official"] in ("evaluated", "identical"), task)
                evaluated += r["official"] == "evaluated"
            else:
                require(r["official"] is None, task)
            add(task, change, mode, r["trial"], **{k: r[k] for k in (
                "ms", "calls", "restarts", "repairs", "writer_ms", "other_ms", "plan_ms", "validation_ms")})
        require(evaluated == 1, task)

    matrix = [
        (("airline", "warehouse"), ("partial",), ("T-2PL-Wait", *strategies[1:], "BL-Set")),
        (("retail0", "retail1"), ("stock", "price"), (*strategies, "focused")),
        (("retail0", "retail1"), ("price",), ("focused-batch",)),
        (tasks.values(), ("stable", "crossing"), (*strategies, "BL-Semantic", "original")),
    ]
    result = []
    for workloads, changes, modes in matrix:
        for key in product(workloads, changes, modes):
            samples = [data.pop((*key, i)) for i in range(3)]
            times = [s["ms"] for s in samples]
            row = [*key, *times, min(times), max(times)]
            for metric in ("ms", "calls", "restarts", "repairs", "writer_ms", "other_ms", "plan_ms", "validation_ms"):
                values = [s.get(metric) for s in samples]
                row.append(None if None in values else median(values))
            result.append([round(x, 3) if isinstance(x, float) else x for x in row])
    require(not data, list(data))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    rows = summarize(parser.parse_args().root)
    output = csv.writer(sys.stdout, lineterminator="\n")
    output.writerow("task change mode run1_ms run2_ms run3_ms min_ms max_ms median_ms calls restarts repairs writer_ms other_ms plan_ms validation_ms".split())
    output.writerows(rows)
