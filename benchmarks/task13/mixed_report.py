"""Verify the two mixed procurement runs and aggregate within each scenario."""
import csv
import json
from pathlib import Path
from statistics import median
import sys
from .mixed_procurement import MODES, CASES


def summary(root):
    modes = MODES+("Escrow-point",)
    remaining = {(case,mode,t) for case in CASES for mode in modes for t in range(3)}
    data = {}
    for name in ("main","point"):
        for r in map(json.loads,(root/(name+".jsonl")).read_text().splitlines()):
            c,m,t = key = r["case"],r["mode"],r["trial"]
            remaining.remove(key)
            jobs = r["jobs"]
            span = (max(j["end_ns"] for j in jobs)-min(j["start_ns"] for j in jobs))/1e9
            if (not r["audit"] or len(jobs)!=4 or span!=r["span"] or r["delay"]!=3000
                    or sorted(x[0] for x in r["decisions"])!=list("AABB")
                    or (name=="point")!=(m=="Escrow-point")
                    or (c=="weight" and "AX" in r["decisions"][r["before_update"]:])):
                raise ValueError(key)
            data[key] = (span,*(sum(j[k] for j in jobs) for k in
                          ("model_calls","whole_restarts","local_repairs")),r["writer_s"]*1000)
    if remaining:
        raise ValueError(remaining)
    for c in CASES:
        for m in modes:
            times,*metrics = zip(*(data[c,m,t] for t in range(3)))
            yield [c,m,*(round(x,4) for x in (*times,median(times),*map(median,metrics)))]


if __name__=="__main__":
    root = Path(sys.argv[1])
    rows = list(summary(root))
    with (root/"summary.csv").open("x",newline="") as out:
        writer = csv.writer(out,lineterminator="\n")
        writer.writerow("case mode t0_s t1_s t2_s median_s calls restarts repairs writer_ms".split())
        writer.writerows(rows)
