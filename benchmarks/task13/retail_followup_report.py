"""Audit the matched 3-second repair and writer-timing experiments."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import median

from .tau_steady_report import p95


def records(path):
    with path.open() as source:
        for line in source:
            yield json.loads(line)


def summarize(fixed, followup):
    carrier = defaultdict(dict)
    modes = ("direct", "unconditional", "T-OCC", "T-2PL")
    for row in records(followup / "carrier.jsonl"):
        key = row["weight"], row["strategy"]
        trial = row["trial"]
        if (trial in carrier[key] or row["outcome"] != "COMMITTED" or not row["oracle_pass"]
                or len(row["writers"]) != 1):
            raise ValueError(f"invalid carrier result {key} {trial}")
        writer = row["writers"][0]
        lock_timeout = (row["strategy"] == "T-2PL" and writer["status"] == "DB_ERROR"
                        and writer.get("blocked") and writer.get("sqlstate") == "55P03")
        if writer["status"] != "COMMITTED" and not lock_timeout:
            raise ValueError(f"unexpected writer outcome {key} {writer}")
        carrier[key][trial] = row
    expected = {(w, m) for w in (20, 35) for m in modes}
    if set(carrier) != expected or any(set(v) != {0} for v in carrier.values()):
        raise ValueError("incomplete carrier experiment")
    repair = []
    for (weight, mode), trials in sorted(carrier.items()):
        repair.append(dict(weight=weight, mode=mode,
                           writer_outcomes=dict(Counter(r["writers"][0].get("sqlstate") or r["writers"][0]["status"]
                                                        for r in trials.values())),
                           latency_ms=median(r["logical_total_ms"] for r in trials.values()),
                           model_calls=dict(Counter(r["model_calls"] for r in trials.values())),
                           paired_ms_saved_vs_unconditional=median(
                               carrier[weight, "unconditional"][i]["logical_total_ms"] - r["logical_total_ms"]
                               for i, r in trials.items())))
    batches = []
    for label, root, prefix in (("fixed", fixed, "steady"), ("jitter", followup, "jitter")):
        for trial in (0,):
            offsets = None
            seen = set()
            for b in records(root / f"{prefix}-{trial}.jsonl"):
                if b["interval"] != 10000:
                    continue
                mode = b["mode"]
                schedule = [w["offset_ms"] for w in b["writers"]]
                if (b["trial"] != trial or mode in seen or b["warmup"] != 60
                        or b["measured_seconds"] != 300 or b["delay"] != 3000
                        or b["deadline"] != 45 or bool(b.get("writer_jitter")) != (label == "jitter")
                        or (offsets is not None and offsets != schedule)
                        or [s//5000 for s in schedule] != list(range(72))):
                    raise ValueError(f"invalid paired schedule {label} {trial} {mode}")
                offsets = schedule
                seen.add(mode)
                start = b["epoch_ns"] + 60 * 10**9
                stop = start + 300 * 10**9
                arrivals = [j for j in b["rows"] if start <= j["arrival_ns"] < stop]
                if len(arrivals) != 30 or not all(j["oracle_pass"] for j in b["rows"]):
                    raise ValueError("invalid arrival window or failed order audit")
                good = sum(j["acknowledged_by_deadline"] and j["outcome"] == "COMMITTED" for j in arrivals)
                batches.append(dict(timing=label, trial=trial, mode=mode, on_time=good,
                                    on_time_per_s=good / 300, outcomes=dict(Counter(j["outcome"] for j in arrivals)),
                                    committed_p95_ms=p95([j["arrival_to_ack_ms"] for j in arrivals
                                                          if j["outcome"] == "COMMITTED"]),
                                    writer_p95_ms=p95([w["latency_ms"] for w in b["writers"]
                                                       if 60000 <= w["offset_ms"] < 360000])))
            if seen != {"T-OCC", "T-2PL", "focused"}:
                raise ValueError(f"incomplete {label} trial {trial}")
    return dict(repair=repair, arrivals=batches)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixed", type=Path)
    parser.add_argument("followup", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.write_text(json.dumps(summarize(args.fixed, args.followup), indent=2) + "\n")
