"""Audit Agent samples and write paired summaries with links to raw evidence."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from .report import distribution, manifest

FIELDS = ("logical_total_ms", "writer_latency_ms", "model_calls", "plan_calls",
          "whole_restarts", "local_repairs", "initial_execution_ms",
          "initial_plan_ms", "validation_ms", "lock_wait_ms", "lock_hold_ms")


def summarize(paths, count):
    groups = defaultdict(list)
    for path in paths:
        with path.open(encoding="utf-8") as source:
            for line in source:
                sample = json.loads(line)
                if sample["oracle_pass"] is not True:
                    raise ValueError(f"invalid durable result for {sample['logical_id']}")
                key = (sample["workload"], sample["scenario"], sample["config"]["model_delay"],
                       sample["config"]["plan_delay"])
                groups[key].append(sample)
    outcome_counts = Counter()
    cases = []
    for (workload, scenario, delay, plan_delay), samples in groups.items():
        modes = defaultdict(dict)
        for sample in samples:
            mode, index = sample["strategy"], sample["index"]
            if index in modes[mode]:
                raise ValueError(f"duplicate sample {workload}/{scenario}/{delay}/{mode}/{index}")
            modes[mode][index] = sample
        expected = {"T-OCC", "T-2PL", "Semantic", "Raw"}
        if workload == "procurement":
            expected.update(("C1", "C1+C2"))
        if set(modes) != expected or any(set(x) != set(range(count+1)) for x in modes.values()):
            raise ValueError(f"incomplete group {workload}/{scenario}/{delay}")
        for index in range(count+1):
            trials = [values[index] for values in modes.values()]
            if len({s["seed"] for s in trials}) != 1 or len({tuple(s["order"]) for s in trials}) != 1:
                raise ValueError("unmatched trials")
        summaries, paired = {}, {}
        for mode, by_index in modes.items():
            observations = [by_index[i] for i in range(1, count+1)]
            outcomes = Counter(o["outcome"] for o in observations)
            outcome_counts.update(outcomes)
            summaries[mode] = dict(outcomes=outcomes, all={f: distribution(s[f] for s in observations)
                                                           for f in FIELDS},
                committed_ms=distribution(s["logical_total_ms"] for s in observations
                                          if s["outcome"] == "COMMITTED"),
                writer_outcomes=Counter(w["status"] for s in observations for w in s["writers"]),
                writer_blocked=sum(w["blocked"] for s in observations for w in s["writers"]))
            if mode != "Semantic":
                a, b = by_index, modes["Semantic"]
                pairs = [(a[i], b[i]) for i in range(1, count+1)
                         if a[i]["outcome"] == b[i]["outcome"] == "COMMITTED"]
                paired[mode] = dict(commit_delta_ms=distribution(y["logical_total_ms"]-x["logical_total_ms"]
                                                                  for x,y in pairs),
                                    commit_ratio=distribution(y["logical_total_ms"]/x["logical_total_ms"]
                                                               for x,y in pairs))
        keys = ("logical_id", "strategy", "index", "seed", "warmup", "order", "outcome",
                "actual_business_rows", "oracle_pass", "writer_commit_order", *FIELDS)
        cases.append(dict(workload=workload, scenario=scenario, model_delay_ms=delay,
                          settings=samples[0]["settings"], plan_delay_ms=plan_delay,
                          summary=summaries, semantic_pairs=paired,
                          samples=[{key: sample[key] for key in keys} for sample in samples]))
    return dict(sources=[manifest(path) for path in paths],
                revision=sorted({s["revision"] for g in groups.values() for s in g}),
                outcomes=outcome_counts, cases=cases)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=10)
    args = parser.parse_args()
    result = summarize(args.raw, args.samples)
    args.out.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")).replace(
        '{"logical_id":', '\n{"logical_id":') + "\n", encoding="utf-8")
    print(result["outcomes"])
