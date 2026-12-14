"""Audit paired procurement runs and summarize observed inference and latency."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
from statistics import median


def summarize(path, recovery=False):
    groups = defaultdict(lambda: defaultdict(dict))
    for sample in map(json.loads, path.read_text().splitlines()):
        pair = groups[sample["scenario"]][sample["trial"]]
        strategy = sample.get("strategy", sample["engine"])
        if strategy in pair or not sample["oracle_pass"] or sample["outcome"] != "COMMITTED":
            raise ValueError("duplicate or unaudited sample")
        if len(sample["inference"]) != sample["model_calls"] or not sample["inference"]:
            raise ValueError("missing inference records")
        if any(r["output"] not in r["options"] for r in sample["inference"]):
            raise ValueError("invalid selection")
        if any(w["status"] != "COMMITTED" for w in sample["writers"]):
            raise ValueError("writer did not commit")
        pair[strategy] = sample
    engines = ("T-2PL", "T-OCC", "BL-Semantic")
    if recovery:
        engines = ("T-OCC", "BL-Semantic", "contract")
    if set(groups) != {"N", "G", "D", "F", "F_B", "CAP_Y"} or len({tuple(sorted(g)) for g in groups.values()}) != 1:
        raise ValueError("incomplete scenarios")
    results = {}
    for scenario, trials in groups.items():
        if any(set(pair) != set(engines) for pair in trials.values()):
            raise ValueError("incomplete pair")
        results[scenario] = {}
        for mode in engines:
            rows = [p[mode] for p in trials.values()]
            calls = [r for j in rows for r in j["inference"]]
            results[scenario][mode] = dict(
                samples=len(rows), model_calls=len(calls),
                single_option=sum(len(c["options"]) == 1 for c in calls),
                first_choice=Counter(j["inference"][0]["output"] for j in rows),
                outputs=Counter(str(j["actual_business_rows"]) for j in rows),
                repairs=sum(j["local_repairs"] for j in rows),
                calls_by_event=Counter(r["event"] for r in calls),
                median_ms=median(j["logical_total_ms"] for j in rows),
                median_model_ms=median(j["model_ms"] for j in rows))
        # Fixed-trace sensitivity only. Changing actual latency can also
        # change the interleaving, so this is not a scheduling threshold.
        pairs = []
        for pair in trials.values():
            occ, semantic = pair["T-OCC"], pair["contract" if recovery else "BL-Semantic"]
            saved = occ["model_calls"] - semantic["model_calls"]
            extra = ((semantic["logical_total_ms"] - semantic["model_ms"])
                     - (occ["logical_total_ms"] - occ["model_ms"]))
            pairs.append((saved, extra, occ["model_ms"] - semantic["model_ms"]))
        results[scenario]["paired_costs"] = dict(
            saved_calls=median(s for s, _, _ in pairs),
            excess_nonmodel_ms=median(e for _, e, _ in pairs),
            saved_inference_ms=median(v for _, _, v in pairs),
            equal_cost_per_call_ms=median(e/s for s, e, _ in pairs) if all(s > 0 for s, _, _ in pairs) else None)
    writers = {mode: median(w["latency_ms"] for trials in groups.values() for pair in trials.values()
                            for w in pair[mode]["writers"]) for mode in engines}
    return dict(writer_median_ms=writers, file=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest(), results=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--recovery", action="store_true")
    args = parser.parse_args()
    args.out.write_text(json.dumps(summarize(args.path, args.recovery), indent=2) + "\n")
