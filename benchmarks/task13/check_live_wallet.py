"""Verify the live wallet batches and summarize time, throughput and calls."""
import csv
import json
import math
from pathlib import Path
from statistics import median
import sys


def summarize(root):
    for case, n in (("split", 3), ("mixed", 4)):
        for mode in ("T-2PL", "T-OCC", "T-Repair", "BL-Set"):
            path = root / f"{case}-{mode}.json"
            r = json.loads(path.read_text())
            jobs, order = r["jobs"], r["order"]
            if (r["mode"] != mode or r["case"] != case or r["delay"] != 0 or not r["oracle_pass"]
                    or r["model"] != "gpt-6.1-sol" or r["api"] != "codex" or r["guards"] != "fixed"
                    or r["revision"] != "59a200c6d575d595120f1cb70fea53cef0632f6b"
                    or len(jobs) != n or sorted(order) != list(range(n))):
                raise ValueError(path)
            accepted = list(order)
            if n == 4:
                accepted.remove(max((0, 1), key=order.index))
            if accepted != r["accepted"]:
                raise ValueError("unexpected winner")
            for i, j in enumerate(jobs):
                calls = j["calls"]
                if (j["outcome"] != "COMMITTED" or j["confirmation"]["supply"] != int(i in accepted)
                        or j["model_calls"] != len(calls) or len(calls) < 2
                        or [c[0] for c in calls] != ["choose", "approve"] * (len(calls)//2)
                        or not all(ok and math.isfinite(ms) and ms > 0 for _, ms, ok in calls)
                        or j["logical_total_ms"] + .1 < sum(c[1] for c in calls)):
                    raise ValueError((path, i))
            span = (max(j["end_ns"] for j in jobs)-min(j["start_ns"] for j in jobs))/1e9
            if span != r["span_s"]:
                raise ValueError(path)
            times = [c[1] for j in jobs for c in j["calls"]]
            yield [case, mode, n, len(accepted), round(span, 3), round(n*60/span, 3),
                   round(len(accepted)*60/span, 3), len(times), round(median(times)/1000, 3),
                   sum(j["whole_restarts"] for j in jobs), sum(j["local_repairs"] for j in jobs),
                   round(max(j["lock_wait_ms"] for j in jobs), 3)]


if __name__ == "__main__":
    rows = list(summarize(Path(sys.argv[1])))
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow("case mode requests accepted span_s decisions_per_min bookings_per_min calls median_call_s "
                    "restarts repairs max_recorded_lock_ms".split())
    writer.writerows(rows)
