"""Validate matched native ablations and summarize costs."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
from statistics import median

from .stream_report import ratio_interval


def summarize(path):
    groups = defaultdict(lambda: defaultdict(dict))
    for job in map(json.loads, path.read_text().splitlines()):
        pair = groups[job["case"], job["rows"]][job["trial"]]
        mode = job["strategy"]
        if mode in pair or not job["oracle_pass"] or job["outcome"] != "COMMITTED":
            raise ValueError("unaudited or duplicate task")
        if len(job["writers"]) != 1 or job["writers"][0]["status"] != "COMMITTED":
            raise ValueError("missing committed update")
        pair[mode] = job
    output = []
    for (case, rows), trials in groups.items():
        modes = tuple(next(iter(trials.values())))
        if any(set(pair) != set(modes) for pair in trials.values()):
            raise ValueError("unmatched modes")
        stats = {}
        for mode in modes:
            jobs = [pair[mode] for pair in trials.values()]
            reads = [j["trace"][0].get("effective_reads", {}).get("stats") for j in jobs]
            calls = Counter(c["event"] for j in jobs for t in j["trace"] for c in t["calls"]
                            if c["kind"] == "model")
            stats[mode] = dict(
                jobs=len(jobs), total_ms=median(j["logical_total_ms"] for j in jobs),
                initial_ms=median(j["initial_execution_ms"] for j in jobs),
                plan_ms=median(j["initial_plan_ms"] or 0 for j in jobs),
                validation_ms=median(j["validation_ms"] or 0 for j in jobs),
                model_calls=calls, whole_restarts=sum(j["whole_restarts"] for j in jobs),
                final_orders=Counter(str(j["actual_business_rows"]) for j in jobs),
                decisions=Counter(event + ":" + decision for j in jobs for t in j["trace"]
                                  for r in t.get("rounds", []) for event, decision in r["decisions"]),
                effective_reads={k: median(r[k] for r in reads) for k in reads[0]} if all(reads) else None)
        if case == "pruning":
            comparison = {phase: ratio_interval([
                p["C1-batch"][field]/p["C1"][field] for p in trials.values()])
                          for phase, field in (("initial", "initial_execution_ms"), ("total", "logical_total_ms"))}
            if stats["C1"]["effective_reads"] != stats["C1-batch"]["effective_reads"]:
                raise ValueError("batch changed effective read counts")
        else:
            comparison = {}
        output.append(dict(case=case, rows=rows, trials=len(trials), stats=stats, batch_ratio=comparison))
    return dict(file=path.name, sha256=sha256(path.read_bytes()).hexdigest(), groups=output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.write_text(json.dumps(summarize(args.path), indent=2)+"\n")
