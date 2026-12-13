"""Validate matched batches, summarize costs and bootstrap paired batch ratios."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from math import ceil
from pathlib import Path
from random import Random
from statistics import median

from .concurrent_agents import STRATEGIES
from .stream import CATALOG_PATHS, PATHS


def ratio_interval(ratios):
    result = {"median": median(ratios), "pairs": len(ratios)}
    if len(ratios) >= 10:
        rng = Random(1401)
        draws = sorted(median(rng.choices(ratios, k=len(ratios))) for _ in range(10000))
        result["bootstrap95"] = [draws[249], draws[9749]]
    return result


def exposed(job, writers):
    # Conservative lower bound: writer statement entirely between two reads.
    windows = job["trace"][0].get("input_windows", [])
    return len(windows) >= 2 and any(
        windows[0][1] < w["start_ns"] <= w["end_ns"] < windows[-1][0] for w in writers)


def summary(batches):
    jobs = [j for b in batches for j in b["rows"]]
    writers = [w for b in batches for w in b["writer"]]
    committed = [w for w in writers if w["status"] == "COMMITTED"]
    latencies = sorted((w["end_ns"]-w["arrival_ns"])/1e6 for w in committed)
    on_time = sum(b["on_time"] for b in batches)
    rounds = [r for j in jobs for t in j["trace"] for r in t.get("rounds", [])]
    api = defaultdict(float)
    for r in rounds:
        for a in r["api"]:
            api[a["operation"]] += a["ms"]
    totals = {name: sum(j[name] or 0 for j in jobs) for name in (
        "model_calls", "plan_calls", "whole_restarts", "local_repairs", "read_refusals")}
    totals["template_hits"] = sum(len(t.get("template_hits", ())) for j in jobs for t in j["trace"])
    totals["observations"] = len(rounds)
    totals["final_attempts"] = sum(j["final_attempts"] or 0 for j in jobs)
    costs = {name: median(j[name] or 0 for j in jobs) for name in (
        "arrival_to_ack_ms", "logical_total_ms", "model_ms", "plan_ms", "initial_plan_ms",
        "validation_ms", "lock_wait_ms")}
    costs["residual_ms"] = median(j["logical_total_ms"]-j["model_ms"]-j["plan_ms"] for j in jobs)
    for field in ("preflight_ms", "lock_and_catalog_ms"):
        costs[field] = median(sum((f.get("timings") or {}).get(field, 0)
                                  for t in j["trace"] for f in t.get("certificates", [])) for j in jobs)
    return dict(batches=len(batches), jobs=len(jobs), on_time=on_time,
                goodput=median(b["goodput"] for b in batches),
                outcomes=Counter(j["outcome"] for j in jobs), totals=totals, median=costs,
                calls_per_on_time=totals["model_calls"]/on_time if on_time else None,
                writer_requests=len(writers), writer_commits=len(committed),
                writer_errors=Counter(w["sqlstate"] for w in writers if w["status"] != "COMMITTED"),
                writer_ack_ms=median(latencies) if latencies else None,
                writer_p95_ms=latencies[ceil(.95*len(latencies))-1] if len(latencies) >= 20 else None,
                confirmed_overlap=sum(exposed(j, [w for w in b["writer"] if w["status"] == "COMMITTED"])
                                      for b in batches for j in b["rows"]),
                api_ms_per_job={name: value/len(jobs) for name, value in api.items()},
                decisions=Counter(d for r in rounds for _, d in r["decisions"]),
                plan_reasons=Counter(f["reason"] for r in rounds for p in (r["plans"] or {}).get("phases", [])
                                     for f in p["families"].values()))


def report(path, compare_paths=False, compare_catalog=False):
    strategies = CATALOG_PATHS if compare_catalog else PATHS if compare_paths else STRATEGIES
    groups = defaultdict(lambda: defaultdict(dict))
    with path.open() as stream:
        for line in stream:
            b = json.loads(line)
            rows = b["rows"]
            passed = sum(j["acknowledged_by_deadline"] for j in rows)
            if len(rows) != b["jobs"] or passed != b["on_time"] or not all(j["oracle_pass"] for j in rows):
                raise ValueError("failed audit or missing jobs")
            pair = groups[b["cell"], b["kind"]][b["trial"]]
            if b["engine"] in pair:
                raise ValueError("duplicate batch")
            pair[b["engine"]] = b
    output = []
    for (cell, kind), trials in groups.items():
        signatures = set()
        for pair in trials.values():
            if set(pair) != set(strategies):
                raise ValueError("missing baseline")
            for b in pair.values():
                epoch = min(j["arrival_ns"] for j in b["rows"])
                schedule = tuple((w["arrival_ns"]-epoch) for w in b["writer"])
                if schedule != tuple(t*1000000 for t in b["offsets_ms"]):
                    raise ValueError("unexpected writer schedule")
                signatures.add((b["jobs"], b["concurrency"], b["arrival_interval_ms"], b["deadline_s"],
                                b["model_delay_ms"], b["plan_delay_ms"], b["extension"], schedule,
                                tuple(j["arrival_ns"]-epoch for j in b["rows"])))
        if len(signatures) != 1:
            raise ValueError("unmatched schedules")
        stats = {e: summary([p[e] for p in trials.values()]) for e in strategies}
        ratios = {}
        for engine in strategies[:-1]:
            if all(p[engine]["goodput"] for p in trials.values()):
                ratios[engine] = ratio_interval([p[strategies[-1]]["goodput"]/p[engine]["goodput"]
                                                 for p in trials.values()])
        output.append(dict(cell=cell, kind=kind, plan_delay_ms=pair[strategies[-1]]["plan_delay_ms"],
                           numerator=strategies[-1], stats=stats, semantic_goodput_ratio=ratios))
    if not output:
        raise ValueError("empty experiment")
    return dict(file=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest(), groups=output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    compare = parser.add_mutually_exclusive_group()
    compare.add_argument("--compare-paths", action="store_true")
    compare.add_argument("--compare-catalog", action="store_true")
    args = parser.parse_args()
    args.out.write_text(json.dumps([report(p, args.compare_paths, args.compare_catalog)
                                    for p in args.files], indent=2)+"\n")
