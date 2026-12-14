"""Batch-level on-time goodput and tail latency in fixed retail arrival windows."""
import argparse
import json
from math import ceil
from pathlib import Path
from statistics import median


def p95(values):
    return sorted(values)[ceil(.95*len(values))-1] if values else None


def summarize(root):
    results = []
    for path in sorted(root.glob("steady-*.jsonl")):
        for line in path.read_text().splitlines():
            b = json.loads(line)
            warm, duration = b["warmup"], b["measured_seconds"]
            start = b["epoch_ns"] + warm*10**9
            stop = start + duration*10**9
            arrivals = [j for j in b["rows"] if start <= j["arrival_ns"] < stop]
            successful = [j for j in arrivals if j["acknowledged_by_deadline"]]
            writers = [w for w in b["writers"] if warm*1000 <= w["offset_ms"] < (warm+duration)*1000]
            if (not all(j["oracle_pass"] for j in b["rows"]) or duration != 300 or len(writers) != 60
                    or len(arrivals) != duration*1000//b["interval"]):
                raise ValueError("invalid measured window")
            results.append(dict(trial=b["trial"], interval=b["interval"], mode=b["mode"], arrivals=len(arrivals),
                                on_time=len(successful), arrival_goodput=len(successful)/duration,
                                ack_goodput=sum(start <= j["end_ns"] < stop and j["acknowledged_by_deadline"]
                                                for j in b["rows"])/duration,
                                p95_committed_ms=p95([j["arrival_to_ack_ms"] for j in arrivals if j["outcome"]=="COMMITTED"]),
                                writer_p95_ms=p95([w["latency_ms"] for w in writers]),
                                writers_on_time=sum(w["latency_ms"] <= b["deadline"]*1000 for w in writers)))
    keys = {(r["trial"], r["interval"], r["mode"]) for r in results}
    expected = {(i, n, m) for i in range(5) for n in (10000, 4000, 2000) for m in ("T-2PL", "T-OCC", "focused")}
    if keys != expected or len(keys) != len(results):
        raise ValueError("incomplete or duplicate steady batches")
    return dict(batches=results, median_goodput=[
        dict(interval=n, mode=m, orders_per_s=median(r["arrival_goodput"] for r in results
             if r["interval"]==n and r["mode"]==m)) for n,m in sorted({(r["interval"],r["mode"]) for r in results})])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    a.out.write_text(json.dumps(summarize(a.archive), indent=2)+"\n")
