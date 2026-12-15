"""Verify paired update schedules and summarize finite retail batches."""
import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import median

from .tau_mix import MODES, PATTERNS, REPAIR_MODES, REVISION, schedule


def summarize(batch, share, mode, seed):
    rows = batch["rows"]
    writers = batch["writers"]
    expected = schedule(share, seed)
    if (batch["revision"] != REVISION or batch["seed"] != seed or batch["mode"] != mode
            or batch["share"] != share or batch["interval"] != 10000 or batch["delay"] != 3000
            or batch["deadline"] != 45 or [j["job"] for j in rows] != list(range(6))
            or [(w["offset_ms"], w["change"]) for w in writers] != expected):
        raise ValueError(f"mismatched batch {share} {mode}")
    epoch = batch["epoch_ns"]
    for j in rows:
        if (not j["oracle_pass"] or j["arrival_ns"] != epoch + j["job"] * 10**10
                or j["engine"] != (mode if mode.startswith("T-") else "BL-Semantic")
                or j["config"]["recoveries"] != 3):
            raise ValueError(f"invalid order {share} {mode} {j['job']}")
        if mode == "T-SSI" and any(t.get("isolation") != "serializable" for t in j["trace"] if t["reads"]):
            raise ValueError("unexpected transaction isolation")
    success = [j for j in rows if j["outcome"] == "COMMITTED" and j["acknowledged_by_deadline"]]
    last_write = epoch + expected[-1][0] * 10**6
    before = sum(j["end_ns"] < last_write for j in success)
    last_ack = epoch + (writers[-1]["offset_ms"] + writers[-1]["latency_ms"]) * 10**6
    latencies = [w["latency_ms"] for w in writers]
    return dict(share=share, mode=mode, seed=seed, on_time=len(success), before_last_write=before,
                locked_retries=sum(t.get("locked_retry", False) for j in rows for t in j["trace"]),
                history_hits=sum(len(t.get("reused_selections", [])) for j in rows for t in j["trace"]),
                before_last_writer_ack=sum(j["end_ns"] < last_ack for j in success),
                serialization_errors=sum(t.get("sqlstate") == "40001" for j in rows for t in j["trace"]),
                outcomes=Counter(j["outcome"] for j in rows), span_s=batch["span_s"],
                goodput=len(success)/batch["span_s"],
                on_time_median_ms=median(j["arrival_to_ack_ms"] for j in success) if success else None,
                writer_median_ms=median(latencies), writer_max_ms=max(latencies),
                model_calls=sum(j["model_calls"] for j in rows),
                repeated_calls=sum(max(0, j["model_calls"]-3) for j in rows),
                whole_restarts=sum(j["whole_restarts"] for j in rows),
                repairs=sum(j["local_repairs"] for j in rows),
                cache_hits=sum(len(t.get("cache_hits", [])) for j in rows for t in j["trace"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--repair-study", action="store_true")
    parser.add_argument("--shares", nargs="+", type=int, choices=PATTERNS)
    args = parser.parse_args()
    report = []
    for share in args.shares or ((100, 50) if args.repair_study else PATTERNS):
        for mode in REPAIR_MODES if args.repair_study else MODES:
            path = args.archive / f"mix-{args.seed}-{share}-{mode}.jsonl"
            item = summarize(json.loads(path.read_text()), share, mode, args.seed)
            report.append(item)
            print(share, mode, item["on_time"], item["before_last_write"], round(item["goodput"], 4),
                  round(item["writer_median_ms"], 2), round(item["writer_max_ms"], 2),
                  item["model_calls"], item["whole_restarts"], item["repairs"], item["outcomes"])
    (args.archive / f"summary-{args.seed}.json").write_text(json.dumps(report, indent=2)+"\n")


if __name__ == "__main__":
    main()
