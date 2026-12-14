"""Summarize paired retail transactions and their measured repair costs."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median


def summarize(path, trials, modes, cases):
    pairs = defaultdict(dict)
    for line in path.read_text().splitlines():
        j = json.loads(line)
        key = (j["change"], j["task_index"], j["trial"])
        mode = j.get("strategy", j["engine"])
        if not j["oracle_pass"] or not j["acknowledged_by_deadline"] or mode in pairs[key]:
            raise ValueError(f"duplicate or failed sample {key} {mode}")
        pairs[key][mode] = j
    expected = {(c, task, trial) for c in cases for task in range(2) for trial in range(trials)}
    if set(pairs) != expected or any(set(p) != set(modes) for p in pairs.values()):
        raise ValueError("incomplete paired matrix")
    results = {}
    for case in cases:
        group = [p for k,p in pairs.items() if k[0] == case]
        stats = {}
        for mode in modes:
            rows = [p[mode] for p in group]
            costs = defaultdict(list)
            for j in rows:
                calls = defaultdict(float)
                for t in j["trace"]:
                    for r in t.get("rounds", []):
                        for a in r["api"]:
                            calls[a["operation"]] += a["ms"]
                if calls:
                    for op, value in calls.items():
                        costs[op].append(value)
            stats[mode] = dict(total_ms=median(j["logical_total_ms"] for j in rows),
                               model_ms=median(j["model_ms"] for j in rows),
                               initial_plan_ms=median(j["initial_plan_ms"] or 0 for j in rows),
                               final_lock_ms=median(j["lock_hold_ms"] or 0 for j in rows),
                               api_ms_when_called={k: median(v) for k,v in costs.items()},
                               calls=sorted({j["model_calls"] for j in rows}))
            if "T-OCC" in modes:
                gains = [1-p[mode]["logical_total_ms"]/p["T-OCC"]["logical_total_ms"] for p in group]
                stats[mode]["paired_reduction"] = median(gains)
        results[case] = stats
    return results


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("path", type=Path)
    p.add_argument("--trials", type=int, required=True)
    p.add_argument("--modes", nargs="+", required=True)
    p.add_argument("--cases", nargs="+", required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    a.out.write_text(json.dumps(summarize(a.path, a.trials, a.modes, a.cases), indent=2)+"\n")
