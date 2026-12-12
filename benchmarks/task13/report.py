"""Audit JSONL coverage and generate compact, reproducible per-sample summaries."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
from statistics import median

from .benchmark import matrix
from .workloads import ENGINES


def manifest(path):
    raw = path.read_bytes()
    return dict(path=str(path), sha256=sha256(raw).hexdigest(), bytes=len(raw))


def distribution(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    return dict(n=len(values), median=median(values), p95=values[ceil(.95 * len(values))-1],
                min=values[0], max=values[-1])


def summarize(paths):
    groups = defaultdict(list)
    result = dict(files=[manifest(p) for p in paths], counts=Counter(), groups={})
    retain = ("repo_sha", "engine", "build_mode", "config", "pg", "workload", "scenario", "rows", "targets",
              "seed", "index", "variant", "warmup", "catalog_mode", "logical_id", "fixture_signature",
              "randomized_order", "outcome", "reason", "sqlstate", "oracle_pass", "actual_business_rows",
              "logical_total_ms", "initial_execution_ms", "initial_plan_ms", "repair_to_commit_ms",
              "validation_ms", "lock_wait_ms", "lock_hold_ms", "commit_ms", "receipt_ms", "cleanup_ms",
              "schedule_wait_ms", "verification_ms", "fixture_ms", "connection_ms",
              "attempts", "whole_restarts", "local_repairs", "validation_attempts", "final_attempts",
              "model_calls", "plan_calls", "model_input_bytes", "plan_input_bytes", "read_refusals",
              "actual_read_rows", "actual_read_cells", "business_scan_count", "writer_outcome",
              "writer_latency_ms", "writer_commit_order", "catalog_before", "catalog_after")
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            raw = json.loads(line)
            assert raw["oracle_pass"] is True, raw["logical_id"]
            name = "/".join(map(str, (raw["matrix"], raw["rows"] or raw["targets"],
                                      raw["scenario"], raw["config"]["model_delay"],
                                      raw["config"]["plan_delay"])))
            item = {key: raw.get(key) for key in retain}
            item["attempt_outcomes"] = [t["status"] for t in raw["trace"]]
            item["writers"] = [{k: w.get(k) for k in ("change", "blocked", "sqlstate", "latency_ms")}
                               for w in raw["writers"]]
            item["actual_modes"] = [r["actual"] for t in raw["trace"] for r in t.get("rounds", [])]
            groups[name].append(item)
            if not item["warmup"]:
                result["counts"][item["outcome"]] += 1
    for name, items in groups.items():
        by_mode, measured = defaultdict(dict), defaultdict(dict)
        for item in items:
            assert item["index"] not in by_mode[item["engine"]]
            by_mode[item["engine"]][item["index"]] = item
            if not item["warmup"]:
                measured[item["engine"]][item["index"]] = item
        count = 0 if name.startswith("capacity/") else 10
        assert set(by_mode) == set(ENGINES), name
        for index in range(count+1):
            pair = [by_mode[mode][index] for mode in ENGINES]
            assert len({p["fixture_signature"] for p in pair}) == 1
        assert len(items) == len(ENGINES)*(count+1)
        summary = {}
        for mode, samples in measured.items():
            items_for_mode = list(samples.values())
            successes = [p for p in items_for_mode if p["outcome"] == "COMMITTED"]
            summary[mode] = dict(outcomes=Counter(p["outcome"] for p in items_for_mode),
                success_ms=distribution(p["logical_total_ms"] for p in successes),
                failure_ms=distribution(p["logical_total_ms"] for p in items_for_mode if p["outcome"] != "COMMITTED"),
                writer_ms=distribution(p["writer_latency_ms"] for p in items_for_mode),
                model_calls=distribution(p["model_calls"] for p in items_for_mode),
                plan_calls=distribution(p["plan_calls"] for p in items_for_mode))
        paired = {}
        for mode in ENGINES[:-1]:
            a, b = measured[mode], measured["BL-Semantic"]
            pairs = [(p["logical_total_ms"], b[i]["logical_total_ms"]) for i, p in a.items()
                     if p["outcome"] == b[i]["outcome"] == "COMMITTED"]
            paired[mode] = dict(delta_ms=distribution(y-x for x,y in pairs),
                paired_ratio=distribution(y/x for x,y in pairs),
                ratio_of_medians=median(y for _,y in pairs)/median(x for x,_ in pairs) if pairs else None)
        result["groups"][name] = dict(summary=summary, paired_semantic=paired, samples=items)
    for name in {s.split("/")[0] for s in groups}:
        assert sum(k.startswith(name + "/") for k in groups) == len(list(matrix(name)))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    report = summarize(args.paths)
    args.out.write_text(json.dumps(report, ensure_ascii=False, separators=(",", ":")).replace(
        '{"repo_sha":', '\n{"repo_sha":')+"\n", encoding="utf-8")
    print(report["counts"])
