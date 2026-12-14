"""Verify the paired retail replay matrix and summarize measured task costs."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
from statistics import median

MODES = ("BL-Semantic", "T-OCC", "T-2PL")
CASES = ("none", "irrelevant", "price", "preferred")


def summarize(path, trials, delay):
    rows = list(map(json.loads, path.read_text().splitlines()))
    groups = defaultdict(dict)
    for row in rows:
        key = (row["trial"], row["task_index"], row["change"])
        mode = row["engine"]
        if (mode in groups[key] or row["outcome"] != "COMMITTED" or not row["oracle_pass"]
                or not row["acknowledged_by_deadline"] or row["config"]["model_delay"] != delay):
            raise ValueError(f"duplicate, unaudited, late or mismatched run {key} {mode}")
        if row["change"] != "none" and (row["writer_ms"] is None or row["writer_first"] != (mode != "T-2PL")):
            raise ValueError(f"writer order {key} {mode}")
        groups[key][mode] = row
    expected = {(i, task, case) for i in range(trials) for task in range(2) for case in CASES}
    if set(groups) != expected or any(set(g) != set(MODES) for g in groups.values()):
        raise ValueError("incomplete matrix")
    summary = {}
    for case in CASES:
        pairs = [p for (_, _, name), p in groups.items() if name == case]
        stats = {}
        for mode in MODES:
            jobs = [p[mode] for p in pairs]
            stats[mode] = dict(jobs=len(jobs), latency_ms=median(j["logical_total_ms"] for j in jobs),
                               model_calls=sorted({j["model_calls"] for j in jobs}),
                               confirmations=sorted({len(j["confirmations"]) for j in jobs}),
                               writer_ms=median(j["writer_ms"] for j in jobs) if case != "none" else None)
        reductions = [1-p["BL-Semantic"]["logical_total_ms"]/p["T-OCC"]["logical_total_ms"] for p in pairs]
        summary[case] = dict(stats=stats, paired_reduction=median(reductions),
                             paired_range=[min(reductions), max(reductions)])
    return dict(samples=len(rows), trials=trials, model_delay_ms=delay, upstream=rows[0]["revision"],
                raw_sha256=sha256(path.read_bytes()).hexdigest(), cases=summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--delay", type=int, default=3000)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.write_text(json.dumps(summarize(args.path, args.trials, args.delay), indent=2)+"\n")
