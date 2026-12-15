"""Paired simultaneous arrivals against the first 20 seconds of the 14T mixed schedule."""
import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import median

from .tau_mix import MODES, REVISION, connections, dumps, load_source, schedule
from .tau_native_stream import batch


STRATEGIES = MODES + ("locked-retry",)
WRITES = schedule(50, 0)[:4]


def summarize(b, size, mode):
    rows = b["rows"]
    epoch = b["epoch_ns"]
    writers = b["writers"]
    if (b["mode"] != mode or b["revision"] != REVISION or b["workers"] != size
            or b["delay"] != 3000 or b["deadline"] != 45 or b["interval"] != 0
            or [j["job"] for j in rows] != list(range(size))
            or [(w["offset_ms"], w["change"]) for w in writers] != WRITES):
        raise ValueError(f"mismatched batch {size} {mode}")
    for j in rows:
        if (not j["oracle_pass"] or j["arrival_ns"] != epoch or j["config"]["recoveries"] != 3
                or j["local_repairs"] + j["whole_restarts"] > 3
                or j["engine"] != (mode if mode.startswith("T-") else "BL-Semantic")):
            raise ValueError(f"invalid task {size} {mode} {j['job']}")
    latest = max(j["start_ns"] for j in rows)
    if latest >= min(j["end_ns"] for j in rows) or latest >= epoch + WRITES[0][0]*10**6:
        raise ValueError("agents did not overlap before first scheduled write")
    good = [j for j in rows if j["outcome"] == "COMMITTED" and j["acknowledged_by_deadline"]]
    return dict(size=size, mode=mode, on_time=len(good), goodput=len(good)/b["span_s"],
                outcomes=Counter(j["outcome"] for j in rows), last_start_ms=(latest-epoch)/1e6,
                span_s=b["span_s"], calls=sum(j["model_calls"] for j in rows),
                successful_median_s=median(j["arrival_to_ack_ms"]/1000 for j in good) if good else None,
                writer_max_ms=max(w["latency_ms"] for w in writers),
                writer_median_ms=median(w["latency_ms"] for w in writers),
                repairs=sum(j["local_repairs"] for j in rows),
                locked=sum(t.get("locked_retry", False) for j in rows for t in j["trace"]),
                restarts=sum(j["whole_restarts"] for j in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--upstream", type=Path, required=True)
    args = parser.parse_args()
    tasks, data, exchange = load_source(args.upstream)
    args.out.mkdir(exist_ok=True)
    report = []
    for shift, size in enumerate((1, 4, 8, 16)):
        for mode in STRATEGIES[shift:] + STRATEGIES[:shift]:
            path = args.out / f"burst-{size}-{mode}.json"
            if not path.exists():
                with connections(True) as (db, writer, _):
                    result = batch(db, writer, tasks, data, exchange, mode, 0, size, 3000, 45,
                                   writer_interval=5000, schedule=WRITES, workers=size)
                result.update(workers=size, revision=REVISION)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(dumps(result)+"\n")
                tmp.replace(path)
            item = summarize(json.loads(path.read_text()), size, mode)
            report.append(item)
            print(size, mode, item["on_time"], round(item["goodput"], 3), item["calls"],
                  item["locked"], round(item["writer_max_ms"]), item["outcomes"], flush=True)
    (args.out / "summary.json").write_text(json.dumps(report, indent=2)+"\n")


if __name__ == "__main__":
    main()
